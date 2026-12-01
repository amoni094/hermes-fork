#!/usr/bin/env python3
"""
tool-constraint-miner.py — Symbolic Constraint Agent
Mine tool-call preconditions from API patterns in calibration-log.jsonl.
"""
import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

CALIBRATION_LOG = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/calibration-log.jsonl"
)
OUTPUT_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/tool-constraints.json"
)


def load_entries(path: str) -> list[dict]:
    entries = []
    if not os.path.exists(path):
        return entries
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if "tool_name" in obj:
                    entries.append(obj)
            except json.JSONDecodeError:
                pass
    return entries


def _as_success(e: dict):
    success = e.get("success")
    if success is True or success is False:
        return success
    ao = e.get("actual_outcome")
    if ao in (0, 1):
        return bool(ao)
    if isinstance(ao, bool):
        return ao
    return None


def _as_float(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def mine_constraints(entries: list[dict]) -> list[dict]:
    grouped: dict[str, dict] = defaultdict(
        lambda: {"success_tokens": [], "fail_tokens": [], "n_calls": 0}
    )
    for e in entries:
        tool = e.get("tool_name")
        if not isinstance(tool, str) or not tool.strip():
            continue
        tokens = _as_float(e.get("context_tokens"))
        success = _as_success(e)
        grouped[tool]["n_calls"] += 1
        if tokens is not None and success is not None:
            if success:
                grouped[tool]["success_tokens"].append(tokens)
            else:
                grouped[tool]["fail_tokens"].append(tokens)

    constraints = []
    for tool, data in sorted((k, v) for k, v in grouped.items() if isinstance(k, str)):
        n = data["n_calls"]
        s_tokens = data["success_tokens"]
        f_tokens = data["fail_tokens"]
        n_fail = len(f_tokens)
        failure_rate = n_fail / n if n > 0 else 0.0

        if s_tokens:
            min_ctx = min(s_tokens)
            max_ctx = max(s_tokens)
            mean_ctx = sum(s_tokens) / len(s_tokens)
        else:
            min_ctx = max_ctx = mean_ctx = None

        if min_ctx is not None:
            precond = f"Ensure context_tokens > {int(min_ctx)} before calling {tool}"
        else:
            precond = f"No successful calls recorded for {tool}; use with caution"

        constraints.append(
            {
                "tool_name": tool,
                "min_context_for_success": min_ctx,
                "max_context_for_success": max_ctx,
                "mean_context_for_success": round(mean_ctx, 2) if mean_ctx is not None else None,
                "failure_rate": round(failure_rate, 4),
                "n_calls": n,
                "suggested_precondition": precond,
            }
        )
    return constraints


def run(log_path: str = CALIBRATION_LOG, output_path: str = OUTPUT_FILE) -> dict:
    entries = load_entries(log_path)
    constraints = mine_constraints(entries)
    result = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "n_entries": len(entries),
        "constraints": constraints,
    }
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    tmp = output_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, output_path)
    print(f"[tool-constraint-miner] wrote {len(constraints)} constraints to {output_path}")
    return result


def self_test() -> None:
    import tempfile

    synthetic = [
        {"tool_name": "read_file", "success": True, "context_tokens": 1000},
        {"tool_name": "read_file", "success": True, "context_tokens": 1500},
        {"tool_name": "read_file", "success": False, "context_tokens": 500},
        {"tool_name": "terminal", "success": True, "context_tokens": 2000},
        {"tool_name": "terminal", "success": False, "context_tokens": 100},
        {"tool_name": "terminal", "success": False, "context_tokens": 200},
        {"tool_name": "web_search", "success": True, "context_tokens": 800},
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        log_path = os.path.join(tmpdir, "calibration-log.jsonl")
        out_path = os.path.join(tmpdir, "tool-constraints.json")
        with open(log_path, "w") as f:
            for entry in synthetic:
                f.write(json.dumps(entry) + "\n")

        result = run(log_path=log_path, output_path=out_path)
        constraints = {c["tool_name"]: c for c in result["constraints"]}

        # Verify read_file constraints
        rf = constraints["read_file"]
        assert rf["n_calls"] == 3, f"Expected 3 calls, got {rf['n_calls']}"
        assert rf["failure_rate"] == round(1 / 3, 4), f"Bad failure rate: {rf['failure_rate']}"
        assert rf["min_context_for_success"] == 1000, f"Bad min: {rf['min_context_for_success']}"

        # Verify terminal constraints
        tm = constraints["terminal"]
        assert tm["failure_rate"] == round(2 / 3, 4), f"Bad terminal failure rate: {tm['failure_rate']}"
        assert "terminal" in tm["suggested_precondition"]

        # Verify web_search constraints
        ws = constraints["web_search"]
        assert ws["failure_rate"] == 0.0
        assert ws["min_context_for_success"] == 800

        print("[tool-constraint-miner] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Mine tool-call preconditions from calibration log.")
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--log", default=CALIBRATION_LOG, help="Path to calibration-log.jsonl")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to output tool-constraints.json")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(log_path=args.log, output_path=args.output)
    print("DONE")
