#!/usr/bin/env python3
"""
cue-tag-content-indexer.py — MRAgent Graph Memory
Cue-Tag-Content graph for multi-hop fact retrieval from lifecycle.db.
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone

LIFECYCLE_DB = os.path.expanduser(
    "~/.hermes/profiles/fork/memory-facts/lifecycle.db"
)
OUTPUT_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/cue-tag-index.json"
)


def extract_cues(fact_text: str) -> list[str]:
    """First 3 words of fact_text, lowercased."""
    words = fact_text.split()
    return [w.lower().strip(".,;:!?\"'") for w in words[:3] if w.strip(".,;:!?\"'")]


def extract_tags(fact_text: str) -> list[str]:
    """All words > 5 chars, lowercased, deduplicated."""
    words = fact_text.split()
    seen: set[str] = set()
    tags = []
    for w in words:
        clean = w.lower().strip(".,;:!?\"'()[]{}#@")
        if len(clean) > 5 and clean not in seen:
            seen.add(clean)
            tags.append(clean)
    return tags


def build_index(facts: list[dict]) -> dict:
    """
    Build cue_index and tag_index mapping cue/tag -> list of fact_ids.
    Returns dict with n_facts, n_cues, n_tags, cue_index, tag_index.
    """
    cue_index: dict[str, list[str]] = defaultdict(list)
    tag_index: dict[str, list[str]] = defaultdict(list)

    for f in facts:
        fid = f.get("memory_id", "")
        text = f.get("fact_text") or ""
        for cue in extract_cues(text):
            if fid not in cue_index[cue]:
                cue_index[cue].append(fid)
        for tag in extract_tags(text):
            if fid not in tag_index[tag]:
                tag_index[tag].append(fid)

    return {
        "n_facts": len(facts),
        "n_cues": len(cue_index),
        "n_tags": len(tag_index),
        "cue_index": dict(cue_index),
        "tag_index": dict(tag_index),
    }


def query(cue_or_tag: str, index: dict) -> list[str]:
    """
    Look up a cue or tag in both indices.
    Returns deduplicated list of matching fact_ids.
    """
    key = cue_or_tag.lower().strip()
    seen: set[str] = set()
    result = []
    for fid in index.get("cue_index", {}).get(key, []):
        if fid not in seen:
            seen.add(fid)
            result.append(fid)
    for fid in index.get("tag_index", {}).get(key, []):
        if fid not in seen:
            seen.add(fid)
            result.append(fid)
    return result


def run(db_path: str = LIFECYCLE_DB, output_path: str = OUTPUT_FILE) -> dict:
    if not os.path.exists(db_path):
        print(f"[cue-tag-content-indexer] DB not found: {db_path}, writing empty index.")
        facts = []
    else:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT memory_id, fact_text FROM fact_lifecycle LIMIT 50000"
        ).fetchall()
        conn.close()
        facts = [dict(r) for r in rows]

    index = build_index(facts)
    result = {
        "ts": datetime.now(timezone.utc).isoformat(),
        **index,
    }
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(
        f"[cue-tag-content-indexer] {index['n_facts']} facts, "
        f"{index['n_cues']} cues, {index['n_tags']} tags → {output_path}"
    )
    return result


def self_test() -> None:
    synthetic = [
        {"memory_id": "f1", "fact_text": "Hermes is a good autonomous agent"},
        {"memory_id": "f2", "fact_text": "Hermes upgraded recently to version twenty"},
        {"memory_id": "f3", "fact_text": "Python standard library provides useful utilities"},
        {"memory_id": "f4", "fact_text": "Memory consolidation happens during epistemic filtering"},
        {"memory_id": "f5", "fact_text": "Graph memory enables multi-hop retrieval across facts"},
    ]

    index = build_index(synthetic)

    # Cue extraction: first 3 words lowercase
    assert "hermes" in index["cue_index"], "cue 'hermes' missing"
    assert "python" in index["cue_index"], "cue 'python' missing"
    assert "graph" in index["cue_index"], "cue 'graph' missing"

    # f1 and f2 share 'hermes' as first cue word
    hermes_cue = index["cue_index"]["hermes"]
    assert "f1" in hermes_cue, f"f1 not in hermes cue: {hermes_cue}"
    assert "f2" in hermes_cue, f"f2 not in hermes cue: {hermes_cue}"

    # Tag extraction: words > 5 chars
    assert "autonomous" in index["tag_index"], "tag 'autonomous' missing"
    assert "library" in index["tag_index"], "tag 'library' missing"
    assert "retrieval" in index["tag_index"], "tag 'retrieval' missing"
    # 'is', 'a', 'good' are too short, 'agent' is 5 chars — not > 5
    assert "is" not in index["tag_index"], "'is' should not be a tag"
    assert "agent" not in index["tag_index"], "'agent' (5 chars) should not be a tag"

    # query() function
    hits = query("hermes", index)
    assert "f1" in hits and "f2" in hits, f"query('hermes') missed: {hits}"

    hits2 = query("autonomous", index)
    assert "f1" in hits2, f"query('autonomous') missed f1: {hits2}"

    # Tag shared between f1 and f5: 'enables', 'across', 'retrieval' in f5
    hits3 = query("retrieval", index)
    assert "f5" in hits3, f"query('retrieval') missed f5: {hits3}"

    # Non-existent key returns empty
    assert query("zzznomatch", index) == [], "non-existent key should return []"

    print("[cue-tag-content-indexer] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MRAgent: Cue-Tag-Content index for multi-hop retrieval.")
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--db", default=LIFECYCLE_DB, help="Path to lifecycle.db")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to cue-tag-index.json")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(db_path=args.db, output_path=args.output)
    print("DONE")
