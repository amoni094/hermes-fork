#!/usr/bin/env python3
"""Gated harness evolution: block self-modification if failure rate > 5%.

Reads cache/test-results-latest.json when present; otherwise runs the research
sweep fetch pytest file and parses pass/fail counts.

Self-Harness (arXiv:2606.09498) three-stage loop:
  (1) weakness_mining from execution traces
  (2) diverse but minimal model-specific harness edits tied to those failures
  (3) accept only after regression_gate (no previously-passing case now fails)

Usage:
  python3 harness-evolution-gate.py
  python3 harness-evolution-gate.py --self-test
  python3 harness-evolution-gate.py --three-stage [--model-id ID]
  python3 harness-evolution-gate.py --no-regression-gate
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone, UTC
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

RESULTS_PATH = _hermes_root / "cache" / "test-results-latest.json"
GATE_PATH = _hermes_root / "cache" / "harness-gate-latest.json"
PATCHES_PATH = _hermes_root / "cache" / "harness-patches.json"
PYTEST_FILE = Path("/var/home/rainbow/.hermes/profiles/fork/scripts/test_research_sweep_fetch.py")
FAIL_LIMIT = 0.05
PYTHON = "/usr/bin/python3"

_EXC_RE = re.compile(r"\b([A-Z][A-Za-z0-9]+(?:Error|Exception|Failure|Timeout))\b")
_FAIL_HINT_RE = re.compile(r"(?i)\b(error|exception|failed|failure|traceback|timeout)\b")
_TRACE_GLOBS = (
    "turn-behavior.jsonl",
    "*error*.log",
    "*error*.jsonl",
    "*errors*.log",
    "*errors*.jsonl",
    "error.log",
    "*.err",
)


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def gate_decision(passed: int, failed: int, total: int | None = None) -> dict:
    passed = max(0, int(passed))
    failed = max(0, int(failed))
    if total is None:
        total = passed + failed
    total = max(0, int(total))
    if total <= 0:
        return {
            "ts": datetime.now(UTC).isoformat(),
            "passed": passed,
            "failed": failed,
            "total": 0,
            "failure_rate": 1.0,
            "gate_open": False,
            "reason": "no_results",
        }
    rate = failed / total
    if rate != rate:
        rate = 1.0
    rate = max(0.0, min(1.0, rate))
    return {
        "ts": datetime.now(UTC).isoformat(),
        "passed": passed,
        "failed": failed,
        "total": total,
        "failure_rate": rate,
        "gate_open": rate <= FAIL_LIMIT,
    }


def load_results_file(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        passed = int(data.get("passed", 0))
        failed = int(data.get("failed", 0))
        total = data.get("total")
        total_i = int(total) if total is not None else passed + failed
    except (TypeError, ValueError):
        return None
    return gate_decision(passed, failed, total_i)


def parse_pytest_output(text: str) -> tuple[int, int]:
    passed = failed = 0
    m = re.search(r"(\d+)\s+passed", text)
    if m:
        passed = int(m.group(1))
    m = re.search(r"(\d+)\s+failed", text)
    if m:
        failed = int(m.group(1))
    m = re.search(r"(\d+)\s+error", text)
    if m:
        failed += int(m.group(1))
    return passed, failed


def run_pytest(test_file: Path = PYTEST_FILE) -> dict:
    if not test_file.exists():
        return gate_decision(0, 0, 0)
    try:
        proc = subprocess.run(
            [PYTHON, "-m", "pytest", str(test_file), "-q", "--tb=no"],
            capture_output=True,
            check=False,
            text=True,
            timeout=120,
        )
    except FileNotFoundError:
        return gate_decision(0, 0, 0)
    except subprocess.TimeoutExpired:
        return gate_decision(0, 1, 1)
    except Exception:
        return gate_decision(0, 0, 0)
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    passed, failed = parse_pytest_output(text)
    if passed == 0 and failed == 0:
        if proc.returncode == 0:
            return gate_decision(0, 0, 0)
        return gate_decision(0, 1, 1)
    return gate_decision(passed, failed)


def run(results_path: Path = RESULTS_PATH, gate_path: Path = GATE_PATH) -> dict:
    decision = load_results_file(results_path)
    if decision is None:
        decision = run_pytest()
    _atomic_write_json(gate_path, decision)
    return decision


def _normalize_pattern(text: str) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = re.sub(r"(?:[A-Za-z]:)?(?:/[^\s:]+)+", "<path>", s)
    s = re.sub(r"\b\d+\b", "N", s)
    return s[:200]


def _pattern_from_record(obj: dict) -> str | None:
    err = obj.get("error") or obj.get("exception") or obj.get("error_type") or obj.get("failure")
    tool = obj.get("tool_name") or obj.get("tool") or obj.get("name") or ""
    status = str(obj.get("status") or obj.get("outcome") or obj.get("result") or "").lower()
    if err:
        if isinstance(err, dict):
            msg = str(err.get("type") or err.get("message") or err.get("name") or err)[:200]
        else:
            msg = str(err)[:200]
        body = f"{tool}:{msg}" if tool else msg
        return _normalize_pattern(body)
    if status in ("fail", "failed", "error", "exception", "timeout"):
        body = f"{tool}:{status}" if tool else status
        return _normalize_pattern(body)
    return None


def _patterns_from_text(text: str) -> list[str]:
    found: list[str] = []
    for m in _EXC_RE.finditer(text):
        found.append(m.group(1))
    if found:
        return found
    out: list[str] = []
    for line in text.splitlines():
        if _FAIL_HINT_RE.search(line):
            n = _normalize_pattern(line)
            if n:
                out.append(n)
    return out


def _trace_files(cache: Path, max_files: int = 32) -> list[Path]:
    seen: set[str] = set()
    files: list[Path] = []

    def _add(p: Path) -> None:
        if len(files) >= max_files:
            return
        try:
            if not p.is_file():
                return
            key = str(p.resolve())
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        files.append(p)

    for name in _TRACE_GLOBS:
        if "*" in name or "?" in name:
            try:
                for p in cache.glob(name):
                    _add(p)
            except OSError:
                continue
        else:
            _add(cache / name)
    logs = cache / "logs"
    if logs.is_dir():
        for name in _TRACE_GLOBS:
            try:
                for p in logs.glob(name):
                    _add(p)
            except OSError:
                continue
    return files


def weakness_mining(
    cache_dir: Path | None = None,
    max_files: int = 32,
    max_bytes: int = 2_000_000,
) -> list[tuple[str, int]]:
    """Scan recent execution traces and return (failure_pattern, frequency) tuples.

    Looks for error logs and turn-behavior.jsonl under cache/.
    Missing or malformed sources are skipped; never raises to the caller.
    """
    counts: Counter[str] = Counter()
    cache = Path(cache_dir) if cache_dir is not None else (_hermes_root / "cache")
    try:
        if not cache.exists():
            return []
        for path in _trace_files(cache, max_files=max_files):
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(raw) > max_bytes:
                raw = raw[-max_bytes:]
            if path.suffix == ".jsonl" or path.name.endswith(".jsonl"):
                for line in raw.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        for p in _patterns_from_text(line):
                            counts[p] += 1
                        continue
                    if isinstance(obj, dict):
                        pat = _pattern_from_record(obj)
                        if pat:
                            counts[pat] += 1
                    else:
                        for p in _patterns_from_text(line):
                            counts[p] += 1
            else:
                for p in _patterns_from_text(raw):
                    counts[p] += 1
    except Exception:
        return list(counts.most_common())
    return list(counts.most_common())


def record_harness_change(
    edit: str,
    model_id: str,
    failure_pattern: str = "",
    extra: dict | None = None,
) -> dict:
    """Record a harness edit tagged with the model that generated the failure."""
    rec = {
        "ts": datetime.now(UTC).isoformat(),
        "model_id": str(model_id or ""),
        "failure_pattern": failure_pattern,
        "edit": edit,
        "kind": "model_specific",
    }
    if extra:
        rec.update(extra)
        rec["model_id"] = str(model_id or "")
    return rec


def propose_minimal_patches(
    patterns: list[tuple[str, int]],
    model_id: str = "",
) -> list[dict]:
    """Diverse but minimal harness edits, one per distinct failure, model-tagged."""
    patches: list[dict] = []
    seen: set[str] = set()
    mid = str(model_id or "")
    for pattern, freq in patterns:
        key = str(pattern)
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            n = int(freq)
        except (TypeError, ValueError, OverflowError):
            n = 1
        patches.append(
            record_harness_change(
                edit=f"minimal harness guard for {key}",
                model_id=mid,
                failure_pattern=key,
                extra={"frequency": max(0, n)},
            )
        )
    return patches


def filter_patches_for_model(patches: list, model_id: str) -> list[dict]:
    """Patches from one model must not auto-apply to another."""
    mid = str(model_id or "")
    if not mid:
        return []
    out: list[dict] = []
    for p in patches or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("model_id") or "")
        if pid and pid == mid:
            out.append(p)
    return out


def save_patches(patches: list[dict], path: Path = PATCHES_PATH) -> None:
    _atomic_write_json(path, {"patches": patches})


def _coerce_status(value) -> str | None:
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("pass", "passed", "ok", "true", "1", "success"):
        return "pass"
    if s in ("fail", "failed", "error", "false", "0", "failure", "exception"):
        return "fail"
    return None


def _case_statuses(results) -> dict[str, str]:
    """Map test case id -> 'pass' | 'fail' from several result shapes."""
    out: dict[str, str] = {}
    if results is None:
        return out
    if isinstance(results, dict):
        cases = results.get("cases") if isinstance(results.get("cases"), (dict, list)) else None
        if isinstance(cases, dict):
            return _case_statuses(cases)
        if isinstance(cases, list):
            return _case_statuses(cases)
        nested = results.get("results")
        if isinstance(nested, (dict, list)) and "passed" not in results and "failed" not in results:
            return _case_statuses(nested)
        for key, val in results.items():
            if key in ("passed", "failed", "total", "ts", "gate_open", "failure_rate", "reason", "cases", "results"):
                if not isinstance(val, (bool, str)):
                    continue
            if isinstance(val, dict):
                st = _coerce_status(val.get("status") or val.get("outcome") or val.get("result") or val.get("passed"))
                cid = str(val.get("id") or val.get("name") or key)
            else:
                st = _coerce_status(val)
                cid = str(key)
            if st and cid:
                out[cid] = st
        passed_list = results.get("passed")
        failed_list = results.get("failed")
        if isinstance(passed_list, list):
            for item in passed_list:
                if isinstance(item, dict):
                    cid = str(item.get("id") or item.get("name") or "")
                else:
                    cid = str(item)
                if cid:
                    out[cid] = "pass"
        if isinstance(failed_list, list):
            for item in failed_list:
                if isinstance(item, dict):
                    cid = str(item.get("id") or item.get("name") or "")
                else:
                    cid = str(item)
                if cid:
                    out[cid] = "fail"
        return out
    if isinstance(results, list):
        for i, item in enumerate(results):
            if isinstance(item, dict):
                cid = str(item.get("id") or item.get("name") or i)
                st = _coerce_status(item.get("status") or item.get("outcome") or item.get("result") or item.get("passed"))
                if st:
                    out[cid] = st
            else:
                st = _coerce_status(item)
                if st:
                    out[str(i)] = st
        return out
    return out


def regression_count(before_results, after_results) -> int:
    before = _case_statuses(before_results)
    after = _case_statuses(after_results)
    n = 0
    for cid, st in before.items():
        if st == "pass" and after.get(cid) == "fail":
            n += 1
    return n


def regression_gate(before_results, after_results) -> bool:
    """Accept a harness edit only if no previously-passing case now fails."""
    return regression_count(before_results, after_results) == 0


def three_stage_loop(
    cache_dir: Path | None = None,
    model_id: str = "",
    before_results=None,
    after_results=None,
    regression_gate_enabled: bool = True,
    persist: bool = False,
    patches_path: Path | None = None,
) -> dict:
    """(1) mine weaknesses (2) propose model-specific minimal edits (3) regression gate."""
    patterns = weakness_mining(cache_dir)
    patches = propose_minimal_patches(patterns, model_id=model_id)
    patches = filter_patches_for_model(patches, model_id)
    accepted = True
    n_reg = 0
    if regression_gate_enabled:
        n_reg = regression_count(before_results or {}, after_results or {})
        accepted = n_reg == 0
        if not accepted:
            patches = []
    if persist and accepted and patches:
        dest = patches_path if patches_path is not None else PATCHES_PATH
        save_patches(patches, dest)
    return {
        "ts": datetime.now(UTC).isoformat(),
        "model_id": str(model_id or ""),
        "patterns": [{"pattern": p, "frequency": n} for p, n in patterns],
        "patches": patches,
        "accepted": accepted,
        "regression_count": n_reg,
        "regression_gate": bool(regression_gate_enabled),
        "stages": ["weakness_mining", "minimal_edits", "regression_gate"],
    }


def self_test() -> dict:
    failures: list[str] = []
    d = gate_decision(95, 5, 100)
    if d["gate_open"] is not True or abs(d["failure_rate"] - 0.05) > 1e-12:
        failures.append(f"boundary 5% should open: {d}")
    d2 = gate_decision(94, 6, 100)
    if d2["gate_open"] is not False:
        failures.append(f"6% should close: {d2}")
    d3 = gate_decision(10, 0, 10)
    if not d3["gate_open"] or d3["failure_rate"] != 0.0:
        failures.append(f"all pass: {d3}")
    d4 = gate_decision(0, 0, 0)
    if d4["gate_open"] is not False:
        failures.append(f"empty must fail closed: {d4}")
    p, f = parse_pytest_output(".....F\n=== 1 failed, 5 passed in 0.12s ===")
    if (p, f) != (5, 1):
        failures.append(f"pytest parse {(p, f)}")
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        results = td_path / "test-results-latest.json"
        gate = td_path / "harness-gate-latest.json"
        results.write_text(json.dumps({"passed": 19, "failed": 1, "total": 20}), encoding="utf-8")
        out = run(results, gate)
        if out["gate_open"] is not True:
            failures.append(f"synthetic 5% open: {out}")
        if not gate.exists():
            failures.append("gate file missing")
        loaded = json.loads(gate.read_text(encoding="utf-8"))
        for k in ("ts", "passed", "failed", "total", "gate_open", "failure_rate"):
            if k not in loaded:
                failures.append(f"missing key {k}")
        results.write_text("{not json", encoding="utf-8")
        # malformed results → fall through to pytest; missing pytest file → empty open
        out2 = run(results, gate)
        del out2  # existing path; live pytest not asserted here
        # Instead call load_results_file directly.
        if load_results_file(results) is not None:
            failures.append("malformed results should be None")
        missing = load_results_file(td_path / "nope.json")
        if missing is not None:
            failures.append("missing results should be None")

        empty_mine = weakness_mining(td_path / "no-cache")
        if empty_mine != []:
            failures.append(f"missing cache should be []: {empty_mine}")
        cache = td_path / "cache"
        cache.mkdir()
        (cache / "turn-behavior.jsonl").write_text(
            json.dumps({"tool_name": "web_search", "error": "TimeoutError: timed out"})
            + "\n{not json\n"
            + json.dumps({"tool_name": "web_search", "error": "TimeoutError: timed out"})
            + "\n"
            + json.dumps({"tool_name": "ok_tool", "status": "ok"})
            + "\n",
            encoding="utf-8",
        )
        (cache / "agent-error.log").write_text("ValueError: bad harness knob\nValueError: bad harness knob\n", encoding="utf-8")
        mined = weakness_mining(cache)
        if not mined or not all(isinstance(t, tuple) and len(t) == 2 for t in mined):
            failures.append(f"weakness_mining shape: {mined}")
        else:
            freqs = {pat: n for pat, n in mined}
            if not any("TimeoutError" in pat or "timeout" in pat.lower() for pat in freqs):
                failures.append(f"expected timeout pattern: {mined}")
            if not any(n >= 2 for n in freqs.values()):
                failures.append(f"expected frequency >= 2: {mined}")

        before = {"a": "pass", "b": "pass", "c": "fail"}
        after_ok = {"a": "pass", "b": "pass", "c": "pass"}
        after_reg = {"a": "fail", "b": "pass", "c": "fail"}
        if regression_gate(before, after_ok) is not True:
            failures.append("regression_gate should accept zero regressions")
        if regression_gate(before, after_reg) is not False:
            failures.append("regression_gate should reject newly failing a")
        if regression_count(before, after_reg) != 1:
            failures.append(f"regression_count expected 1: {regression_count(before, after_reg)}")

        rec = record_harness_change("tighten timeout", "grok-4.6", "TimeoutError")
        if rec.get("model_id") != "grok-4.6":
            failures.append(f"patch missing model_id: {rec}")
        other = filter_patches_for_model([rec], "other-model")
        same = filter_patches_for_model([rec], "grok-4.6")
        if other:
            failures.append("cross-model auto-apply must be empty")
        if len(same) != 1:
            failures.append("same-model filter should keep patch")

        loop = three_stage_loop(
            cache_dir=cache,
            model_id="grok-4.6",
            before_results=before,
            after_results=after_ok,
            regression_gate_enabled=True,
        )
        if not loop.get("accepted"):
            failures.append(f"three_stage should accept: {loop}")
        if not loop.get("patches"):
            failures.append("three_stage should propose patches for mined failures")
        if any(p.get("model_id") != "grok-4.6" for p in loop.get("patches") or []):
            failures.append("three_stage patches must be model-specific")
        loop_rej = three_stage_loop(
            cache_dir=cache,
            model_id="grok-4.6",
            before_results=before,
            after_results=after_reg,
            regression_gate_enabled=True,
        )
        if loop_rej.get("accepted") is not False or loop_rej.get("patches"):
            failures.append(f"three_stage must drop patches on regression: {loop_rej}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Harness evolution regression gate")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument(
        "--regression-gate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="After harness edits, accept only if previously-passing cases still pass (default: True)",
    )
    ap.add_argument("--three-stage", action="store_true", help="Run Self-Harness mine/edit/gate loop")
    ap.add_argument("--model-id", default="", help="Model that generated the failure; patches are not cross-applied")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        if args.three_stage:
            d = three_stage_loop(
                model_id=args.model_id,
                regression_gate_enabled=bool(args.regression_gate),
            )
            print(json.dumps(d, default=str))
            return 0
        d = run()
        d = dict(d)
        d["regression_gate"] = bool(args.regression_gate)
        print(json.dumps(d))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
