#!/usr/bin/env python3
"""Gated harness evolution: block self-modification if failure rate > 5%.

Reads cache/test-results-latest.json when present; otherwise runs the research
sweep fetch pytest file and parses pass/fail counts.

Usage:
  python3 harness-evolution-gate.py
  python3 harness-evolution-gate.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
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
PYTEST_FILE = Path("/var/home/rainbow/.hermes/profiles/fork/scripts/test_research_sweep_fetch.py")
FAIL_LIMIT = 0.05
PYTHON = "/usr/bin/python3"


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
            "ts": datetime.now(timezone.utc).isoformat(),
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
        "ts": datetime.now(timezone.utc).isoformat(),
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
        # PYTEST_FILE likely exists in prod; don't assert gate from live pytest here.
        # Instead call load_results_file directly.
        if load_results_file(results) is not None:
            failures.append("malformed results should be None")
        missing = load_results_file(td_path / "nope.json")
        if missing is not None:
            failures.append("missing results should be None")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Harness evolution regression gate")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        d = run()
        print(json.dumps(d))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
