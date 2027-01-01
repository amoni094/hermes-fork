#!/usr/bin/env python3
"""PILOT supervisor-worker isolator: Jaccard shingle overlap on delegation logs.

High overlap (>0.3) between task-0 (supervisor) and task-N (worker)
5-word shingles is treated as context leakage.

Usage:
  python3 supervisor-worker-isolator.py
  python3 supervisor-worker-isolator.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import warnings
from datetime import datetime, timezone, UTC
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

LIVE_DIR = _hermes_root / "cache" / "delegation" / "live"
OUT_PATH = _hermes_root / "cache" / "supervisor-isolation-report.json"
INFLIGHT_LEARNINGS_PATH = _hermes_root / "cache" / "inflight-learnings.md"
OVERLAP_CUT = 0.3
SHINGLE_N = 5
WORD_RE = re.compile(r"[A-Za-z0-9_]+")
TASK_RE = re.compile(r"^task-(\d+)\.log$")

# PILOT live steering (arXiv:2608.26530 S3): mid-run redirect needs streaming.
REDIRECT_SUPPORTED = False
_redirected_workers: set[str] = set()

INFLIGHT_PATTERNS = (
    "I realized",
    "corrected to",
    "better approach is",
    "mistake was",
)
_INFLIGHT_RE = re.compile(
    "|".join(re.escape(p) for p in INFLIGHT_PATTERNS),
    re.IGNORECASE,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _atomic_append_text(path: Path, chunk: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = ""
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(existing + chunk, encoding="utf-8")
    os.replace(str(tmp), str(path))


def redirect_worker(worker_id, new_instruction):
    """Redirect or abort a worker WHILE it is still running.

    Requires a streaming/interrupt-capable subagent API. Hermes subagents
    currently do not support mid-run interrupt, so this is a stub.

    PILOT live steering requires streaming; current implementation is
    completion-gated only (arXiv:2608.26530 S3). Wire REDIRECT_SUPPORTED=True
    when streaming API available.
    """
    warnings.warn(
        "PILOT live steering requires streaming; current implementation is "
        "completion-gated only (arXiv:2608.26530 S3). Wire REDIRECT_SUPPORTED=True "
        "when streaming API available."
    )
    if not REDIRECT_SUPPORTED:
        return {
            "ok": False,
            "redirected": False,
            "worker_id": worker_id,
            "new_instruction": new_instruction,
            "reason": "REDIRECT_SUPPORTED=False",
        }
    _redirected_workers.add(str(worker_id))
    return {
        "ok": True,
        "redirected": True,
        "worker_id": worker_id,
        "new_instruction": new_instruction,
    }


def extract_inflight_learnings(trace_text: str) -> list[str]:
    """Pull decision/correction lines from in-flight worker traces."""
    text = trace_text or ""
    found: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and _INFLIGHT_RE.search(line):
            found.append(line)
    return found


def write_inflight_learning(trace_text, skill_path=None):
    """Extract in-flight decisions/corrections and append to cache learnings.

    Looks for patterns: 'I realized', 'corrected to', 'better approach is',
    'mistake was'. Appends to inflight-learnings.md under cache/ (or skill_path
    if given) so the producing run can use them immediately. Atomic write.
    """
    learnings = extract_inflight_learnings(trace_text or "")
    dest = Path(skill_path) if skill_path else INFLIGHT_LEARNINGS_PATH
    if not learnings:
        return {"path": str(dest), "inflight_learnings_count": 0, "wrote": False}
    block = ["", f"## {_now()} {dest.name}", ""]
    for item in learnings:
        block.append(f"- {item}")
    block.append("")
    _atomic_append_text(dest, "\n".join(block))
    return {
        "path": str(dest),
        "inflight_learnings_count": len(learnings),
        "wrote": True,
        "learnings": learnings,
    }


def _file_times(path: Path) -> tuple[str, str]:
    try:
        st = path.stat()
        start = datetime.fromtimestamp(st.st_ctime, UTC).isoformat()
        end = datetime.fromtimestamp(st.st_mtime, UTC).isoformat()
        return start, end
    except OSError:
        n = _now()
        return n, n


def shingles(text: str, n: int = SHINGLE_N) -> set[str]:
    words = WORD_RE.findall(text or "")
    words = [w.lower() for w in words]
    if not words:
        return set()
    if len(words) < n:
        return {" ".join(words)}
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def scan_live(live_dir: Path, cut: float = OVERLAP_CUT) -> dict:
    cases: list[dict] = []
    supervisor_log: list[dict] = []
    n_checked = 0
    if not live_dir.exists():
        return {
            "ts": _now(),
            "n_delegations_checked": 0,
            "n_leakage_detected": 0,
            "cases": [],
            "supervisor_log": [],
        }
    persist_inflight = False
    try:
        persist_inflight = live_dir.resolve() == LIVE_DIR.resolve()
    except OSError:
        persist_inflight = False
    for dpath in sorted(p for p in live_dir.iterdir() if p.is_dir() and p.name.startswith("deleg_")):
        logs: dict[int, Path] = {}
        for p in dpath.iterdir():
            m = TASK_RE.match(p.name)
            if m:
                logs[int(m.group(1))] = p
        if 0 not in logs:
            continue
        n_checked += 1
        try:
            sup_text = logs[0].read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sup = shingles(sup_text)
        for n, wp in logs.items():
            if n == 0:
                continue
            try:
                wtext = wp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            score = jaccard(sup, shingles(wtext))
            if score > cut:
                cases.append({
                    "delegation_id": dpath.name,
                    "overlap_score": round(score, 6),
                    "supervisor_log": str(logs[0]),
                    "worker_log": str(wp),
                })
            worker_id = f"{dpath.name}:task-{n}"
            learnings = extract_inflight_learnings(wtext)
            if persist_inflight and learnings:
                try:
                    write_inflight_learning(wtext, INFLIGHT_LEARNINGS_PATH)
                except Exception:
                    pass
            start_time, end_time = _file_times(wp)
            supervisor_log.append({
                "worker_id": worker_id,
                "start_time": start_time,
                "end_time": end_time,
                "redirected": str(worker_id) in _redirected_workers or str(n) in _redirected_workers,
                "inflight_learnings_count": len(learnings),
            })
    return {
        "ts": _now(),
        "n_delegations_checked": n_checked,
        "n_leakage_detected": len(cases),
        "cases": cases,
        "supervisor_log": supervisor_log,
    }


def _self_test() -> int:
    import tempfile
    shared = (
        "alpha bravo charlie delta echo foxtrot golf hotel india juliet "
        "kilo lima mike november oscar papa"
    )
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        leak = root / "deleg_leaktest"
        leak.mkdir()
        (leak / "task-0.log").write_text("supervisor " + shared + " extra unique supervisor tail\n", encoding="utf-8")
        (leak / "task-1.log").write_text("worker " + shared + " extra unique worker tail\n", encoding="utf-8")
        clean = root / "deleg_cleantest"
        clean.mkdir()
        (clean / "task-0.log").write_text(
            "parent context stays bounded and focused on routing decisions only\n", encoding="utf-8"
        )
        (clean / "task-1.log").write_text(
            "child implements jaccard shingle overlap detector without copying parent notes\n", encoding="utf-8"
        )
        r = scan_live(root)
        assert r["n_delegations_checked"] == 2, r
        assert r["n_leakage_detected"] >= 1, r
        ids = {c["delegation_id"] for c in r["cases"]}
        assert "deleg_leaktest" in ids
        assert "supervisor_log" in r
        assert isinstance(r["supervisor_log"], list)
        empty = scan_live(root / "nope")
        assert empty["n_delegations_checked"] == 0
        assert empty.get("supervisor_log") == []
        md = root / "inflight-learnings.md"
        wr = write_inflight_learning(
            "I realized the gate was too late.\n"
            "The mistake was waiting for join.\n"
            "A better approach is mid-run redirect.\n"
            "Then we corrected to streaming.\n"
            "unrelated line\n",
            md,
        )
        assert wr["inflight_learnings_count"] >= 1, wr
        body = md.read_text(encoding="utf-8")
        assert "I realized" in body
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = redirect_worker("w1", "abort and retry with bound")
        assert REDIRECT_SUPPORTED is False
        assert out["redirected"] is False
        assert caught, "expected REDIRECT_SUPPORTED warning"
        print(json.dumps({"self_test": "ok", "n_leakage_detected": r["n_leakage_detected"]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PILOT supervisor-worker isolator")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--live-dir", type=str, default="")
    ap.add_argument("--output", type=str, default="")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        live = Path(args.live_dir) if args.live_dir else LIVE_DIR
        result = scan_live(live)
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps({k: result[k] for k in ("ts", "n_delegations_checked", "n_leakage_detected")}))
    except Exception as e:
        print(json.dumps({"ts": _now(), "error": str(e), "n_leakage_detected": 0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
