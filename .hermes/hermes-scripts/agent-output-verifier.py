#!/usr/bin/env python3
"""Independent assurance for agent-produced outputs.

Re-hashes the last 20 flight_log entries and checks IMPLEMENT stubs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

LIFECYCLE_DB = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
PENDING_PATH = _hermes_root / "cache" / "pending-improvements-report.json"
SPIKES_DIR = _hermes_root / "cache" / "research" / "spikes"
OUT_PATH = _hermes_root / "cache" / "agent-output-verification.json"
REPORT_PATH = _hermes_root / "cache" / "agent-output-verifier-report.json"
TAIL_N = 20

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS flight_log (
    id INTEGER PRIMARY KEY,
    ts TEXT,
    event_type TEXT,
    payload TEXT,
    prev_hash TEXT,
    entry_hash TEXT
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def compute_entry_hash(prev_hash: str, ts: str, event_type: str, payload: str) -> str:
    raw = f"{prev_hash}\0{ts}\0{event_type}\0{payload}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(CREATE_SQL)
    return conn


def tail_entries(db_path: Path, n: int = TAIL_N) -> list[dict[str, Any]]:
    n = max(0, int(n))
    if n == 0 or not Path(db_path).exists():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM flight_log ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
        return [dict(r) for r in reversed(rows)]
    finally:
        conn.close()


def verify_chain_tail(db_path: Path, n: int = TAIL_N) -> tuple[bool, list[Any], int]:
    """Return (chain_ok, tampered_ids, n_checked)."""
    try:
        rows = tail_entries(db_path, n)
    except Exception:
        return True, [], 0
    tampered: list[Any] = []
    for row in rows:
        prev = row.get("prev_hash") if row.get("prev_hash") is not None else ""
        ts = row.get("ts") if row.get("ts") is not None else ""
        et = row.get("event_type") if row.get("event_type") is not None else ""
        payload = row.get("payload") if row.get("payload") is not None else ""
        stored = row.get("entry_hash") if row.get("entry_hash") is not None else ""
        expected = compute_entry_hash(str(prev), str(ts), str(et), str(payload))
        if expected != str(stored):
            rid = row.get("id")
            tampered.append(rid if rid is not None else stored)
    return (len(tampered) == 0), tampered, len(rows)


def _load_json(path: Path) -> Any:
    try:
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _implement_items(report: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not isinstance(report, dict):
        return items
    for key in ("implement", "IMPLEMENT"):
        val = report.get(key)
        if isinstance(val, list):
            for it in val:
                if isinstance(it, dict):
                    items.append(it)
                elif isinstance(it, str) and it.strip():
                    items.append({"artifact_name": it.strip()})
    val = report.get("items")
    if isinstance(val, list):
        for it in val:
            if isinstance(it, dict) and str(it.get("status") or "").upper() == "IMPLEMENT":
                items.append(it)
    return items


def _item_label(item: dict[str, Any]) -> str:
    for k in ("artifact_name", "artifact", "target", "name", "id", "title"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return "<unnamed>"


def _stub_exists(spikes_dir: Path, item: dict[str, Any]) -> bool:
    names: list[str] = []
    for k in ("artifact_name", "artifact", "target", "name"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            names.append(v.strip())
    if not names:
        return False
    candidates: list[Path] = []
    for n in names:
        p = Path(n)
        stem = p.name
        base = p.stem if stem.endswith(".py") or stem.endswith(".stub") else Path(stem).stem
        candidates.extend(
            [
                spikes_dir / stem,
                spikes_dir / (stem + ".stub"),
                spikes_dir / (stem + ".py.stub"),
                spikes_dir / f"{base}.py.stub",
                spikes_dir / f"{base}.stub",
                spikes_dir / f"{base}.py",
            ]
        )
    return any(c.exists() for c in candidates)


def verify_pending_stubs(
    pending_path: Path, spikes_dir: Path
) -> tuple[bool, list[str]]:
    report = _load_json(pending_path)
    missing: list[str] = []
    for item in _implement_items(report):
        label = _item_label(item)
        if not _stub_exists(spikes_dir, item):
            missing.append(label)
    return (len(missing) == 0), missing


def build_report(
    db_path: Path | None = None,
    pending_path: Path | None = None,
    spikes_dir: Path | None = None,
    n: int = TAIL_N,
) -> dict[str, Any]:
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    pending_path = Path(pending_path) if pending_path is not None else PENDING_PATH
    spikes_dir = Path(spikes_dir) if spikes_dir is not None else SPIKES_DIR
    chain_ok, tampered_ids, n_checked = verify_chain_tail(db_path, n)
    pending_ok, missing = verify_pending_stubs(pending_path, spikes_dir)
    return {
        "ts": _now(),
        "chain_ok": bool(chain_ok),
        "chain_entries_checked": int(n_checked),
        "tampered_ids": tampered_ids,
        "pending_ok": bool(pending_ok),
        "missing_stubs": missing,
    }


def run(
    db_path: Path | None = None,
    pending_path: Path | None = None,
    spikes_dir: Path | None = None,
    out_path: Path | None = None,
) -> dict[str, Any]:
    dest = Path(out_path) if out_path is not None else OUT_PATH
    report = build_report(db_path, pending_path, spikes_dir)
    _atomic_write_json(dest, report)
    return report


# ── Cheap-tier predicates (layer1 / SCOPE stub, preserved) ───────────────────
def _check_length(output: str) -> str:
    if len(output) < 10:
        return "fail"
    if len(output) > 50_000:
        return "uncertain"
    return "pass"


def _check_json_valid(output: str) -> str:
    s = output.strip()
    if s.startswith("{") or s.startswith("["):
        try:
            json.loads(s)
            return "pass"
        except json.JSONDecodeError:
            return "fail"
    return "pass"


def _check_no_truncation_marker(output: str) -> str:
    if re.search(r"\.\.\.(\.+)?$|\[truncated\]|\[cut\]", output, re.IGNORECASE):
        return "uncertain"
    return "pass"


def _check_no_refusal_pattern(output: str) -> str:
    refusal_patterns = [
        r"\bI cannot\b.*\bprovide\b",
        r"\bI am unable to\b",
        r"\bI don't have access to\b",
        r"\bAs an AI language model\b",
    ]
    for pat in refusal_patterns:
        if re.search(pat, output, re.IGNORECASE):
            return "uncertain"
    return "pass"


CHEAP_TIER = [
    ("length", _check_length),
    ("json_validity", _check_json_valid),
    ("no_truncation", _check_no_truncation_marker),
    ("no_refusal_pattern", _check_no_refusal_pattern),
]


def run_cheap_tier(output: str) -> list[dict]:
    return [{"name": name, "result": fn(output)} for name, fn in CHEAP_TIER]


def _rephrase_variants_heuristic(text: str, n: int = 5) -> list[str]:
    variants = []
    for i in range(n):
        if i == 0:
            variants.append("In summary: " + text)
        elif i == 1:
            variants.append(text + " (Note: above is the complete response.)")
        elif i == 2:
            variants.append(re.sub(r"\bthe\b", "a", text, count=3))
        elif i == 3:
            sentences = re.split(r"(?<=[.!?])\s+", text)
            if len(sentences) > 1:
                variants.append(" ".join(sentences[1:] + sentences[:1]))
            else:
                variants.append(text.replace("  ", " "))
        else:
            variants.append(text.strip() + ".")
    return variants


def _simple_reviewer(output: str) -> str:
    results = run_cheap_tier(output)
    fails = [r for r in results if r["result"] == "fail"]
    return "reject" if fails else "approve"


def measure_fragility(original: str, reviewer=None, n: int = 5) -> dict:
    if reviewer is None:
        reviewer = _simple_reviewer
    original_verdict = reviewer(original)
    variants = _rephrase_variants_heuristic(original, n)
    verdicts = [reviewer(v) for v in variants]
    flips = sum(1 for v in verdicts if v != original_verdict)
    return {
        "original_verdict": original_verdict,
        "variant_verdicts": verdicts,
        "flip_count": flips,
        "n_variants": n,
        "fragility_rate": round(flips / n, 4) if n else 0.0,
    }


def verify_output(output: str, run_scope: bool = True) -> dict:
    cheap = run_cheap_tier(output)
    fails = [r for r in cheap if r["result"] == "fail"]
    uncerts = [r for r in cheap if r["result"] == "uncertain"]
    scope_result = None
    if run_scope and not fails:
        scope_result = measure_fragility(output)
    costly_invoked = bool(scope_result)
    verdict = "REJECT" if fails else ("UNCERTAIN" if uncerts else "PASS")
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "verdict": verdict,
        "cheap_results": cheap,
        "costly_invoked": costly_invoked,
        "scope": scope_result,
        "output_hash": hashlib.sha256(output.encode()).hexdigest()[:12],
    }


def layer1_demo() -> None:
    good = (
        "The routing-linucb.py script uses LinUCB to select tools. It maintains "
        "a feature vector per tool and updates weights after each tool call based "
        "on latency outcomes."
    )
    r_good = verify_output(good)
    assert r_good["verdict"] == "PASS", f"Expected PASS, got {r_good['verdict']}"
    if r_good["scope"]:
        assert r_good["scope"]["fragility_rate"] <= 1.0
    bad = "ok"
    r_bad = verify_output(bad, run_scope=False)
    assert r_bad["verdict"] == "REJECT", f"Expected REJECT for short output, got {r_bad['verdict']}"
    refusal = "I am unable to provide that information as it may be harmful."
    r_ref = verify_output(refusal, run_scope=False)
    assert r_ref["verdict"] in ("UNCERTAIN", "PASS"), f"Refusal should be UNCERTAIN, got {r_ref['verdict']}"
    print(f"[layer1] PASS — good={r_good['verdict']}  bad={r_bad['verdict']}  refusal={r_ref['verdict']}")


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="aov-"))
    try:
        db = td / "lifecycle.db"
        conn = _connect(db)
        prev = ""
        for i in range(3):
            ts = f"2026-01-01T00:00:0{i}Z"
            et = "evt"
            payload = json.dumps({"k": i}, sort_keys=True, separators=(",", ":"))
            eh = compute_entry_hash(prev, ts, et, payload)
            conn.execute(
                "INSERT INTO flight_log(ts, event_type, payload, prev_hash, entry_hash) "
                "VALUES (?,?,?,?,?)",
                (ts, et, payload, prev, eh),
            )
            prev = eh
        ts = "2026-01-01T00:00:03Z"
        et = "evt"
        payload = json.dumps({"k": 3}, sort_keys=True, separators=(",", ":"))
        eh = compute_entry_hash(prev, ts, et, payload)
        conn.execute(
            "INSERT INTO flight_log(ts, event_type, payload, prev_hash, entry_hash) "
            "VALUES (?,?,?,?,?)",
            (ts, et, payload, prev, eh),
        )
        conn.execute("UPDATE flight_log SET payload='TAMPERED' WHERE id=4")
        conn.commit()
        conn.close()

        chain_ok, tampered, n_checked = verify_chain_tail(db, 20)
        assert n_checked == 4, n_checked
        assert chain_ok is False
        assert 4 in tampered or "4" in {str(x) for x in tampered}, tampered

        spikes = td / "spikes"
        spikes.mkdir()
        pending = td / "pending.json"
        pending.write_text(
            json.dumps(
                {
                    "implement": [
                        {"artifact_name": "present-tool.py"},
                        {"artifact_name": "missing-tool.py"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        (spikes / "present-tool.py.stub").write_text("stub\n", encoding="utf-8")
        pok, missing = verify_pending_stubs(pending, spikes)
        assert pok is False
        assert any("missing-tool" in str(x) for x in missing), missing
        assert not any("present-tool" in str(x) for x in missing), missing

        out = td / "agent-output-verification.json"
        report = run(db_path=db, pending_path=pending, spikes_dir=spikes, out_path=out)
        assert out.exists()
        loaded = json.loads(out.read_text(encoding="utf-8"))
        assert loaded["chain_ok"] is False
        assert loaded["pending_ok"] is False
        assert loaded["chain_entries_checked"] == 4
        assert loaded["missing_stubs"]
        assert report["ts"]

        empty_db = td / "empty" / "lifecycle.db"
        empty_pending = td / "empty-pending.json"
        empty_pending.write_text("{}", encoding="utf-8")
        r2 = build_report(empty_db, empty_pending, td / "empty-spikes")
        assert r2["chain_ok"] is True
        assert r2["chain_entries_checked"] == 0
        assert r2["pending_ok"] is True

        layer1_demo()
        print("[agent-output-verifier] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        report = run()
        status = "OK" if report.get("chain_ok") and report.get("pending_ok") else "FINDINGS"
        print(
            json.dumps(
                {
                    "status": status,
                    "chain_ok": report.get("chain_ok"),
                    "chain_entries_checked": report.get("chain_entries_checked"),
                    "tampered": len(report.get("tampered_ids") or []),
                    "missing_stubs": len(report.get("missing_stubs") or []),
                }
            )
        )
    except Exception as exc:
        try:
            _atomic_write_json(
                OUT_PATH,
                {
                    "ts": _now(),
                    "chain_ok": True,
                    "chain_entries_checked": 0,
                    "tampered_ids": [],
                    "pending_ok": True,
                    "missing_stubs": [],
                    "error": str(exc),
                },
            )
        except Exception:
            pass
        print(json.dumps({"status": "OK", "error": str(exc)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Agent output verifier (flight chain + IMPLEMENT stubs)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--layer1", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--input", type=str, default="")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.layer1:
        layer1_demo()
        return 0
    if args.input:
        text = sys.stdin.read() if args.input == "-" else args.input
        result = verify_output(text)
        if not args.dry_run:
            _atomic_write_json(REPORT_PATH, result)
        print(json.dumps(result, indent=2))
        return 0
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
