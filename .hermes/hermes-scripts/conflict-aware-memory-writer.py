#!/usr/bin/env python3
"""CALM conflict-aware memory writer: symbolic antonym checker on fact_lifecycle.

Groups active facts by the first 5 lowercased words and flags antonym
pairs within a group.

Usage:
  python3 conflict-aware-memory-writer.py
  python3 conflict-aware-memory-writer.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

OUT_PATH = _hermes_root / "cache" / "memory-conflicts.json"
ANTONYM_PAIRS = [
    ("not", "is"),
    ("never", "always"),
    ("disabled", "enabled"),
    ("blocked", "open"),
    ("failed", "succeeded"),
]
WORD_RE = re.compile(r"[a-z0-9]+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _lifecycle_db() -> Path | None:
    cands = [
        Path.home() / ".hermes" / "memory-facts" / "lifecycle.db",
        _hermes_base / "memory-facts" / "lifecycle.db",
        _hermes_root / "memory-facts" / "lifecycle.db",
    ]
    for p in cands:
        if p.exists():
            return p
    return None


def _words(text: str) -> list[str]:
    return WORD_RE.findall((text or "").lower())


def key_group(text: str) -> str:
    w = _words(text)[:5]
    return " ".join(w)


def find_conflicts(facts: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for f in facts:
        k = key_group(f.get("fact_text") or "")
        if not k:
            continue
        groups.setdefault(k, []).append(f)
    conflicts: list[dict] = []
    seen: set[tuple] = set()
    for k, rows in groups.items():
        if len(rows) < 2:
            continue
        for i in range(len(rows)):
            wi = set(_words(rows[i].get("fact_text") or ""))
            for j in range(i + 1, len(rows)):
                wj = set(_words(rows[j].get("fact_text") or ""))
                for a, b in ANTONYM_PAIRS:
                    if (a in wi and b in wj) or (b in wi and a in wj):
                        ida = str(rows[i].get("fact_id") or rows[i].get("memory_id") or "")
                        idb = str(rows[j].get("fact_id") or rows[j].get("memory_id") or "")
                        pair_key = tuple(sorted((ida, idb)) + [f"{a}/{b}"])
                        if pair_key in seen:
                            continue
                        seen.add(pair_key)
                        conflicts.append({
                            "fact_id_a": ida,
                            "fact_id_b": idb,
                            "key_group": k,
                            "antonym_pair": f"{a}/{b}",
                        })
    return conflicts


def load_active_facts(db_path: Path | None = None) -> list[dict]:
    path = db_path or _lifecycle_db()
    if path is None or not path.exists():
        return []
    try:
        con = sqlite3.connect(str(path), timeout=30)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        cols = {r[1] for r in cur.execute("PRAGMA table_info(fact_lifecycle)")}
        status_col = "memory_status" if "memory_status" in cols else ("status" if "status" in cols else None)
        id_col = "memory_id" if "memory_id" in cols else ("fact_id" if "fact_id" in cols else None)
        if not id_col or "fact_text" not in cols:
            con.close()
            return []
        where = ""
        if status_col:
            where = f"WHERE {status_col} = 'active'"
        q = f"SELECT {id_col} AS fact_id, fact_text FROM fact_lifecycle {where} LIMIT 20000"
        rows = [{"fact_id": r["fact_id"], "fact_text": r["fact_text"]} for r in cur.execute(q)]
        con.close()
        return rows
    except Exception:
        return []


def run_check(facts: list[dict] | None = None) -> dict:
    rows = facts if facts is not None else load_active_facts()
    conflicts = find_conflicts(rows)
    return {
        "ts": _now(),
        "n_checked": len(rows),
        "n_conflicts": len(conflicts),
        "conflicts": conflicts,
    }


def _self_test() -> int:
    facts = [
        {"fact_id": "a1", "fact_text": "skill beta state is currently enabled in production"},
        {"fact_id": "b2", "fact_text": "skill beta state is currently disabled in production"},
    ]
    assert key_group(facts[0]["fact_text"]) == key_group(facts[1]["fact_text"])
    r = run_check(facts)
    assert r["n_checked"] == 2
    assert r["n_conflicts"] >= 1, r
    pairs = {c["antonym_pair"] for c in r["conflicts"]}
    assert "disabled/enabled" in pairs or "enabled/disabled" in pairs
    none = run_check([])
    assert none["n_conflicts"] == 0
    print(json.dumps({"self_test": "ok", "n_conflicts": r["n_conflicts"], "conflicts": r["conflicts"]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CALM conflict-aware memory writer")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--output", type=str, default="")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        result = run_check()
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps({k: result[k] for k in ("ts", "n_checked", "n_conflicts")}))
    except Exception as e:
        print(json.dumps({"ts": _now(), "error": str(e), "n_conflicts": 0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
