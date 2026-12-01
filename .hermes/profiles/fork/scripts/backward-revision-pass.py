#!/usr/bin/env python3
"""
backward-revision-pass.py — ReHarness
Post-turn reflection update on retrieved skill records.
Reads last 50 calibration-log.jsonl entries, finds overconfident skills
(alpha/(alpha+beta) > 0.7) with actual failures, writes revision candidates.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

CALIBRATION_LOG = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/calibration-log.jsonl"
)
SKILL_BETA_STATE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/skill-beta-state.json"
)
OUTPUT_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/backward-revision-report.json"
)


def load_last_n_entries(path: str, n: int = 50) -> list[dict]:
    """Load last N lines from a JSONL file."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]
    entries = []
    for line in lines[-n:]:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return entries


def load_skill_beta_state(path: str) -> dict:
    """Load skill-beta-state.json: {skill_name: {alpha: float, beta: float, ...}}"""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def predicted_success_rate(skill_data: dict) -> float:
    """alpha / (alpha + beta) — Beta distribution mean."""
    alpha = skill_data.get("alpha", 1.0)
    beta = skill_data.get("beta", 1.0)
    total = alpha + beta
    if total <= 0:
        return 0.5
    return alpha / total


def run(
    log_path: str = CALIBRATION_LOG,
    beta_path: str = SKILL_BETA_STATE,
    output_path: str = OUTPUT_FILE,
) -> dict:
    entries = load_last_n_entries(log_path, 50)
    beta_state = load_skill_beta_state(beta_path)

    candidates = []
    n_checked = 0

    for entry in entries:
        # Only consider failed entries where scope is known
        success = entry.get("success")
        actual_outcome = entry.get("actual_outcome")

        # Accept explicit success=False or actual_outcome=0
        is_failure = (success is False) or (actual_outcome == 0 and success is None)
        if not is_failure:
            continue

        scope = entry.get("scope") or entry.get("tool_name") or entry.get("skill") or entry.get("skill_name")
        if not scope or scope in ("MISSING", "ue_blackbox"):
            continue

        n_checked += 1

        # Look up skill in beta state
        skill_data = beta_state.get(scope)
        if skill_data is None:
            continue

        psr = predicted_success_rate(skill_data)
        if psr > 0.7:
            candidates.append({
                "skill": scope,
                "predicted_success_rate": round(psr, 4),
                "actual_success": False,
                "session_id": entry.get("session_id", ""),
                "ts": entry.get("ts", ""),
            })

    result = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "n_checked": n_checked,
        "n_candidates": len(candidates),
        "candidates": candidates,
    }
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    tmp = output_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, output_path)
    print(
        f"[backward-revision-pass] checked {n_checked} failures, "
        f"{len(candidates)} overconfident candidates → {output_path}"
    )
    return result


def self_test() -> None:
    import tempfile

    # Synthetic log: 3 failures, 2 successes
    # 'skill-alpha' is overconfident (psr=0.9) → should be a candidate
    # 'skill-beta' is not overconfident (psr=0.4) → not a candidate
    # 'skill-gamma' scope=MISSING → skipped
    log_entries = [
        {"ts": "2026-01-01T00:00:00Z", "success": False, "scope": "skill-alpha",
         "session_id": "sess001"},
        {"ts": "2026-01-01T00:01:00Z", "success": False, "scope": "skill-beta",
         "session_id": "sess002"},
        {"ts": "2026-01-01T00:02:00Z", "success": False, "scope": "MISSING",
         "session_id": "sess003"},
        {"ts": "2026-01-01T00:03:00Z", "success": True, "scope": "skill-alpha",
         "session_id": "sess004"},
        # actual_outcome=0 without explicit success field
        {"ts": "2026-01-01T00:04:00Z", "actual_outcome": 0, "scope": "skill-alpha",
         "session_id": "sess005"},
    ]
    beta_state = {
        "skill-alpha": {"alpha": 9.0, "beta": 1.0},   # psr=0.9 → overconfident
        "skill-beta": {"alpha": 2.0, "beta": 3.0},    # psr=0.4 → not overconfident
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        log_path = os.path.join(tmpdir, "calibration-log.jsonl")
        beta_path = os.path.join(tmpdir, "skill-beta-state.json")
        out_path = os.path.join(tmpdir, "backward-revision-report.json")

        with open(log_path, "w") as f:
            for e in log_entries:
                f.write(json.dumps(e) + "\n")
        with open(beta_path, "w") as f:
            json.dump(beta_state, f)

        result = run(log_path=log_path, beta_path=beta_path, output_path=out_path)

        # 3 failures with known scope (MISSING excluded), 1 success skipped
        # skill-alpha appears twice as failures (line 1 + line 5 via actual_outcome=0)
        assert result["n_checked"] >= 2, f"Expected >=2 checked, got {result['n_checked']}"
        assert result["n_candidates"] >= 1, f"Expected >=1 candidate, got {result['n_candidates']}"

        skills_found = [c["skill"] for c in result["candidates"]]
        assert "skill-alpha" in skills_found, f"skill-alpha not in candidates: {skills_found}"
        assert "skill-beta" not in skills_found, f"skill-beta should not be a candidate"

        # Verify predicted_success_rate
        alpha_cand = next(c for c in result["candidates"] if c["skill"] == "skill-alpha")
        assert alpha_cand["predicted_success_rate"] > 0.7, \
            f"skill-alpha psr should be >0.7: {alpha_cand['predicted_success_rate']}"
        assert alpha_cand["actual_success"] is False

        print("[backward-revision-pass] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="ReHarness: post-turn reflection update on overconfident skills."
    )
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--log", default=CALIBRATION_LOG, help="Path to calibration-log.jsonl")
    parser.add_argument("--beta-state", default=SKILL_BETA_STATE, help="Path to skill-beta-state.json")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to backward-revision-report.json")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(log_path=args.log, beta_path=args.beta_state, output_path=args.output)
    print("DONE")
