#!/usr/bin/env python3
"""
epistemic-governance-filter.py — HELM
Status+Freshness+Consistency filtering on lifecycle.db facts.
Reads fact_lifecycle table, scores each fact, writes top-50 and bottom-20.
"""
import argparse
import json
import math
import os
import sqlite3
import sys
from datetime import datetime, timezone

LIFECYCLE_DB = os.path.expanduser(
    "~/.hermes/profiles/fork/memory-facts/lifecycle.db"
)
OUTPUT_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/epistemic-governance-scores.json"
)


def compute_age_days(inserted_at: str | None) -> float:
    """Compute age in days from inserted_at timestamp string."""
    if not inserted_at:
        return 0.0
    try:
        # Try ISO-8601 with Z or offset
        ts_str = inserted_at.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts_str)
        now = datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = now - dt
        return max(0.0, delta.total_seconds() / 86400.0)
    except (ValueError, TypeError):
        return 0.0


def score_facts(facts: list[dict]) -> list[dict]:
    """
    Score each fact with HELM composite:
      status_score   = 1.0 if memory_status='active' else 0.5
      freshness_score = exp(-age_days/30)
      consistency_score = 0.3 if conflicting (same fact_text key, different value) else 1.0
      composite = geometric_mean(status, freshness, consistency)
    """
    # Build conflict map: group by fact_type+first-5-words to detect key collisions
    # Two facts conflict if they share the same "key" (fact_type + first 5 words of fact_text)
    # but have different full fact_text.
    key_to_facts: dict[str, list[int]] = {}
    for i, f in enumerate(facts):
        words = (f.get("fact_text") or "").split()[:5]
        key = f"{f.get('fact_type', '')}::{' '.join(words)}"
        key_to_facts.setdefault(key, []).append(i)

    # A fact is conflicted if it shares a key with another fact that has different full text
    conflicted: set[int] = set()
    for key, indices in key_to_facts.items():
        if len(indices) > 1:
            texts = {facts[i].get("fact_text", "") for i in indices}
            if len(texts) > 1:  # genuinely different values
                for i in indices:
                    conflicted.add(i)

    scored = []
    for i, f in enumerate(facts):
        status = f.get("memory_status") or f.get("fact_track") or "active"
        status_score = 1.0 if status == "active" else 0.5
        age_days = compute_age_days(f.get("inserted_at"))
        freshness_score = math.exp(-age_days / 30.0)
        consistency_score = 0.3 if i in conflicted else 1.0
        composite = (status_score * freshness_score * consistency_score) ** (1.0 / 3.0)

        scored.append({
            "memory_id": f.get("memory_id"),
            "fact_text": (f.get("fact_text") or "")[:200],
            "fact_type": f.get("fact_type"),
            "memory_status": status,
            "age_days": round(age_days, 2),
            "status_score": round(status_score, 4),
            "freshness_score": round(freshness_score, 6),
            "consistency_score": round(consistency_score, 4),
            "composite_score": round(composite, 6),
        })
    return scored


def run(db_path: str = LIFECYCLE_DB, output_path: str = OUTPUT_FILE) -> dict:
    if not os.path.exists(db_path):
        print(f"[epistemic-governance-filter] DB not found: {db_path}")
        scored = []
    else:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT memory_id, fact_text, fact_type, memory_status, fact_track, inserted_at "
            "FROM fact_lifecycle LIMIT 10000"
        ).fetchall()
        conn.close()
        facts = [dict(r) for r in rows]
        scored = score_facts(facts)

    scored.sort(key=lambda x: x["composite_score"], reverse=True)
    top50 = scored[:50]
    bottom20 = scored[-20:]

    result = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "n_facts": len(scored),
        "top_50": top50,
        "bottom_20": bottom20,
    }
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(
        f"[epistemic-governance-filter] scored {len(scored)} facts, "
        f"top-50 / bottom-20 → {output_path}"
    )
    return result


def self_test() -> None:
    from datetime import timedelta

    now = datetime.now(timezone.utc)

    def ts(days_ago: float) -> str:
        return (now - timedelta(days=days_ago)).isoformat()

    synthetic = [
        # active, fresh, no conflict → high score
        {"memory_id": "A", "fact_text": "Hermes is a good agent", "fact_type": "observation",
         "memory_status": "active", "fact_track": "active", "inserted_at": ts(1)},
        # purged, old, no conflict → low score
        {"memory_id": "B", "fact_text": "Some old fact about weather", "fact_type": "observation",
         "memory_status": "purged", "fact_track": "purged", "inserted_at": ts(90)},
        # active, medium age, conflicted (same key as D) → medium score
        {"memory_id": "C", "fact_text": "conflict key fact text version 1", "fact_type": "claim",
         "memory_status": "active", "fact_track": "active", "inserted_at": ts(10)},
        # active, medium age, conflicted (same key as C) → medium score
        {"memory_id": "D", "fact_text": "conflict key fact text version 2", "fact_type": "claim",
         "memory_status": "active", "fact_track": "active", "inserted_at": ts(10)},
        # active, very fresh, no conflict → very high score
        {"memory_id": "E", "fact_text": "Brand new fresh fact", "fact_type": "observation",
         "memory_status": "active", "fact_track": "active", "inserted_at": ts(0.1)},
    ]

    scored = score_facts(synthetic)
    by_id = {s["memory_id"]: s for s in scored}

    # E should have highest composite (fresh, active, no conflict)
    scores = sorted(scored, key=lambda x: x["composite_score"], reverse=True)
    assert scores[0]["memory_id"] == "E", f"Expected E at top, got {scores[0]['memory_id']}"

    # B should have lowest (purged, old)
    assert scores[-1]["memory_id"] == "B", f"Expected B at bottom, got {scores[-1]['memory_id']}"

    # C and D should be conflicted (consistency_score = 0.3)
    assert by_id["C"]["consistency_score"] == 0.3, f"C not conflicted: {by_id['C']}"
    assert by_id["D"]["consistency_score"] == 0.3, f"D not conflicted: {by_id['D']}"

    # A should not be conflicted
    assert by_id["A"]["consistency_score"] == 1.0, f"A wrongly conflicted"

    # Score ordering: E > A > (C,D) > B
    score_e = by_id["E"]["composite_score"]
    score_a = by_id["A"]["composite_score"]
    score_b = by_id["B"]["composite_score"]
    assert score_e > score_a > score_b, f"Ordering wrong: E={score_e}, A={score_a}, B={score_b}"

    print("[epistemic-governance-filter] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HELM: epistemic governance filtering on lifecycle.db facts.")
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--db", default=LIFECYCLE_DB, help="Path to lifecycle.db")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to output JSON")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(db_path=args.db, output_path=args.output)
    print("DONE")
