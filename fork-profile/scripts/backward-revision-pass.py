#!/usr/bin/env python3
"""
backward-revision-pass.py — ReHarness
Post-turn reflection update on retrieved skill records.
Reads last 50 calibration-log.jsonl entries, finds overconfident skills
(alpha/(alpha+beta) > 0.7) with actual failures, writes revision candidates.

Source-grounded revision (arXiv:2610.12668): after each online instance,
revise retrieved reflections using the new trajectory, then carry the
revised textual harness forward. Targets overgeneralized/stale experience
under distribution shift — not a generic second pass.
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone, UTC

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


def source_grounded_revise(reflection_text, new_trajectory, retrieved_reflection_ids):
    """Revise a retrieved reflection using the new trajectory (source-grounded).

    Grounds the rewrite to the specific retrieved-reflection source rather
    than a generic second pass. Format:
      Previously: X. After trajectory Y: corrected to Z.

    Returns dict with revised_text and source_ids (original retrieved IDs).
    """
    x = (reflection_text or "").strip() or "(empty)"
    if isinstance(new_trajectory, dict):
        y = json.dumps(new_trajectory, sort_keys=True)
        z = new_trajectory.get("corrected") or new_trajectory.get("outcome") or y
        if not isinstance(z, str):
            z = json.dumps(z, sort_keys=True)
    else:
        y = str(new_trajectory or "").strip() or "(empty)"
        z = y
    source_ids = [str(i) for i in (retrieved_reflection_ids or [])]
    revised_text = f"Previously: {x}. After trajectory {y}: corrected to {z}."
    return {"revised_text": revised_text, "source_ids": source_ids}


def _outcome_to_bit(o) -> int | None:
    if isinstance(o, dict):
        success = o.get("success")
        actual_outcome = o.get("actual_outcome")
        if success is True or actual_outcome == 1:
            return 1
        if success is False or actual_outcome == 0:
            return 0
        return None
    if o in (True, 1, "1"):
        return 1
    if o in (False, 0, "0"):
        return 0
    return None


def detect_distribution_shift(recent_outcomes, window=10) -> float:
    """Rolling accuracy over last `window` outcomes vs earlier baseline.

    If rolling accuracy drops more than 20% relative to baseline, return
    shift_score > 0 (stale-reflection signal). Otherwise 0.0.
    """
    bits = []
    for o in recent_outcomes or []:
        b = _outcome_to_bit(o)
        if b is not None:
            bits.append(b)
    if not bits:
        return 0.0
    try:
        w = int(window)
    except (TypeError, ValueError):
        w = 10
    if w <= 0:
        w = 10
    if len(bits) <= w:
        return 0.0
    baseline_slice = bits[:-w]
    recent = bits[-w:]
    baseline = sum(baseline_slice) / len(baseline_slice)
    rolling = sum(recent) / len(recent)
    if baseline <= 0:
        return 0.0
    relative_drop = (baseline - rolling) / baseline
    if relative_drop > 0.20:
        return float(relative_drop)
    return 0.0


def carry_revised_harness(revised_reflections, harness_path):
    """Append revised reflections to the harness file (atomic write).

    Marks old reflections whose ids appear in new source_ids as
    SUPERSEDED_BY the new revision id so they are not retrieved again.
    """
    dest = os.path.expanduser(str(harness_path))
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)

    existing = []
    wrapper_is_dict = True
    extra = {}
    if os.path.exists(dest):
        try:
            with open(dest, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                existing = data
                wrapper_is_dict = False
            elif isinstance(data, dict):
                extra = {k: v for k, v in data.items() if k != "reflections"}
                raw = data.get("reflections")
                if isinstance(raw, list):
                    existing = raw
                elif raw is None:
                    existing = []
                else:
                    existing = [raw]
        except (json.JSONDecodeError, OSError, TypeError):
            existing = []

    new_items = []
    for i, rev in enumerate(revised_reflections or []):
        if isinstance(rev, str):
            text = rev
            source_ids = []
            rid = None
        elif isinstance(rev, dict):
            text = rev.get("revised_text") or rev.get("text") or ""
            source_ids = [str(s) for s in (rev.get("source_ids") or [])]
            rid = rev.get("id")
        else:
            continue
        if not rid:
            digest = hashlib.sha256(
                (text + "|" + ",".join(source_ids)).encode("utf-8")
            ).hexdigest()[:12]
            rid = f"rev-{digest}"
        new_items.append({
            "id": rid,
            "text": text,
            "source_ids": source_ids,
            "retrievable": True,
        })

    superseded_map = {}
    for item in new_items:
        sids = item.get("source_ids") or []
        if not isinstance(sids, list):
            sids = [sids]
        for sid in sids:
            superseded_map[str(sid)] = item["id"]

    for old in existing:
        if not isinstance(old, dict):
            continue
        oid = str(old.get("id", ""))
        if oid and oid in superseded_map:
            old["SUPERSEDED_BY"] = superseded_map[oid]
            old["retrievable"] = False

    combined = existing + new_items
    payload = extra
    if wrapper_is_dict:
        payload["reflections"] = combined
        out = payload
    else:
        out = combined

    tmp = dest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    os.replace(tmp, dest)
    return out


def run(
    log_path: str = CALIBRATION_LOG,
    beta_path: str = SKILL_BETA_STATE,
    output_path: str = OUTPUT_FILE,
    harness_path: str | None = None,
) -> dict:
    entries = load_last_n_entries(log_path, 50)
    beta_state = load_skill_beta_state(beta_path)

    candidates = []
    n_checked = 0
    revisions = []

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

        reflection_text = (
            entry.get("reflection")
            or entry.get("retrieved_reflection")
            or entry.get("reflection_text")
            or ""
        )
        retrieved_ids = (
            entry.get("retrieved_reflection_ids")
            or entry.get("source_ids")
            or []
        )
        trajectory = entry.get("trajectory") or entry.get("new_trajectory") or entry
        if reflection_text or retrieved_ids:
            revisions.append(
                source_grounded_revise(reflection_text, trajectory, retrieved_ids)
            )

    shift_score = detect_distribution_shift(entries, window=10)

    if harness_path and revisions:
        carry_revised_harness(revisions, harness_path)

    result = {
        "ts": datetime.now(UTC).isoformat(),
        "n_checked": n_checked,
        "n_candidates": len(candidates),
        "candidates": candidates,
        "shift_score": shift_score,
        "n_revisions": len(revisions),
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

        with open(log_path, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e) + "\n" for e in log_entries)
        with open(beta_path, "w", encoding="utf-8") as f:
            json.dump(beta_state, f)

        result = run(log_path=log_path, beta_path=beta_path, output_path=out_path)

        # 3 failures with known scope (MISSING excluded), 1 success skipped
        # skill-alpha appears twice as failures (line 1 + line 5 via actual_outcome=0)
        assert result["n_checked"] >= 2, f"Expected >=2 checked, got {result['n_checked']}"
        assert result["n_candidates"] >= 1, f"Expected >=1 candidate, got {result['n_candidates']}"

        skills_found = [c["skill"] for c in result["candidates"]]
        assert "skill-alpha" in skills_found, f"skill-alpha not in candidates: {skills_found}"
        assert "skill-beta" not in skills_found, "skill-beta should not be a candidate"

        # Verify predicted_success_rate
        alpha_cand = next(c for c in result["candidates"] if c["skill"] == "skill-alpha")
        assert alpha_cand["predicted_success_rate"] > 0.7, \
            f"skill-alpha psr should be >0.7: {alpha_cand['predicted_success_rate']}"
        assert alpha_cand["actual_success"] is False

        assert "shift_score" in result, "shift_score missing from report"
        assert result["shift_score"] == 0.0

        rev = source_grounded_revise("do X first", "failed then did Z", ["r1", "r2"])
        assert "Previously: do X first" in rev["revised_text"]
        assert "After trajectory failed then did Z" in rev["revised_text"]
        assert "corrected to" in rev["revised_text"]
        assert rev["source_ids"] == ["r1", "r2"]

        # Baseline high accuracy, then a window of failures → shift
        high_then_fail = [1] * 12 + [0] * 10
        score = detect_distribution_shift(high_then_fail, window=10)
        assert score > 0, f"expected shift_score > 0, got {score}"
        stable = [1] * 20
        assert detect_distribution_shift(stable, window=10) == 0.0
        assert detect_distribution_shift([], window=10) == 0.0

        harness = os.path.join(tmpdir, "harness.json")
        with open(harness, "w", encoding="utf-8") as f:
            json.dump({"reflections": [{"id": "r1", "text": "old", "retrievable": True}]}, f)
        carried = carry_revised_harness([rev], harness)
        old = next(x for x in carried["reflections"] if x.get("id") == "r1")
        assert old.get("SUPERSEDED_BY")
        assert old.get("retrievable") is False
        assert any(x.get("source_ids") == ["r1", "r2"] for x in carried["reflections"])

        print("[backward-revision-pass] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="ReHarness: post-turn reflection update on overconfident skills."
    )
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--log", default=CALIBRATION_LOG, help="Path to calibration-log.jsonl")
    parser.add_argument("--beta-state", default=SKILL_BETA_STATE, help="Path to skill-beta-state.json")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to backward-revision-report.json")
    parser.add_argument("--harness", default=None, help="Optional harness JSON to carry revised reflections")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(log_path=args.log, beta_path=args.beta_state, output_path=args.output, harness_path=args.harness)
    print("DONE")
