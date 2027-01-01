#!/usr/bin/env python3
"""CALM conflict-aware memory writer: symbolic antonym checker on fact_lifecycle.

Groups active facts by the first 5 lowercased words and flags antonym
pairs within a group.

Persistent lifecycle (support/conflict/dependency -> validity states) is
decoupled from query-time admission (training-free temporal gate).
Superseded cells are marked, never deleted, so earlier world-state can
be reconstructed.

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
from datetime import datetime, timezone, UTC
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

# Persistent lifecycle validity states (CALM: never delete superseded cells).
ACTIVE = "ACTIVE"
SUPERSEDED = "SUPERSEDED"
CONFLICTED = "CONFLICTED"
DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
VALIDITY_STATES = (ACTIVE, SUPERSEDED, CONFLICTED, DEPENDENCY_MISSING)

# Explicit transition table (Harel-style verifiable contract).
# ACTIVE -> SUPERSEDED: newer fact with same key
# ACTIVE -> CONFLICTED: contradicting fact written
# CONFLICTED -> ACTIVE: conflict resolved (one side marked SUPERSEDED)
# SUPERSEDED is absorbing for deletion: mark only, keep value.
LIFECYCLE_TRANSITIONS = {
    None: frozenset({ACTIVE}),
    ACTIVE: frozenset({SUPERSEDED, CONFLICTED, DEPENDENCY_MISSING}),
    CONFLICTED: frozenset({ACTIVE, SUPERSEDED, DEPENDENCY_MISSING}),
    SUPERSEDED: frozenset(),
    DEPENDENCY_MISSING: frozenset({ACTIVE, SUPERSEDED, CONFLICTED}),
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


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


def is_legal_transition(from_s: str | None, to_s: str) -> bool:
    if from_s == to_s:
        return True
    return to_s in LIFECYCLE_TRANSITIONS.get(from_s, frozenset())


def _parse_ts(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _cell_id(fact: dict) -> str:
    return str(fact.get("fact_id") or fact.get("memory_id") or "")


def _cell_key(fact: dict) -> str:
    return fact.get("key") or key_group(fact.get("fact_text") or "")


def make_memory_cell(fact: dict) -> dict:
    """Normalize a written record; always includes validity_state."""
    written_at = fact.get("written_at") or _now()
    return {
        "fact_id": _cell_id(fact),
        "fact_text": fact.get("fact_text") or "",
        "key": _cell_key(fact),
        "validity_state": fact.get("validity_state") or ACTIVE,
        "written_at": written_at,
        "supersession_timestamp": fact.get("supersession_timestamp"),
        "conflict_timestamp": fact.get("conflict_timestamp"),
        "dependency_ids": list(fact.get("dependency_ids") or []),
    }


def apply_lifecycle_transition(cell: dict, to_state: str, ts: str | None = None) -> bool:
    from_s = cell.get("validity_state") or ACTIVE
    if not is_legal_transition(from_s, to_state):
        return False
    now = ts or _now()
    cell["validity_state"] = to_state
    if to_state == SUPERSEDED:
        cell["supersession_timestamp"] = now
    if to_state == CONFLICTED:
        cell["conflict_timestamp"] = now
    return True


def _flag_dependents_missing(store: list[dict], superseded_id: str, ts: str | None = None) -> None:
    """If Y is superseded, automatically flag dependents X as DEPENDENCY_MISSING."""
    sid = str(superseded_id)
    now = ts or _now()
    for cell in store:
        deps = [str(d) for d in (cell.get("dependency_ids") or [])]
        if sid not in deps:
            continue
        state = cell.get("validity_state") or ACTIVE
        if state == SUPERSEDED:
            continue
        if state == DEPENDENCY_MISSING:
            continue
        apply_lifecycle_transition(cell, DEPENDENCY_MISSING, now)


def write_fact(
    store: list[dict],
    fact: dict,
    *,
    lifecycle_states: bool = True,
    contradicting: bool | None = None,
) -> dict:
    """Append a cell. Never deletes superseded cells (mark-only)."""
    cell = make_memory_cell(fact)
    if not lifecycle_states:
        store.append(cell)
        return cell

    key = cell["key"]
    if contradicting is None:
        contradicting = False
        peers = [c for c in store if c.get("key") == key and (c.get("validity_state") or ACTIVE) == ACTIVE]
        if peers and find_conflicts(peers + [cell]):
            contradicting = True

    ts = cell["written_at"]
    if contradicting:
        for existing in store:
            if existing.get("key") == key and (existing.get("validity_state") or ACTIVE) == ACTIVE:
                apply_lifecycle_transition(existing, CONFLICTED, ts)
        cell["validity_state"] = CONFLICTED
        cell["conflict_timestamp"] = ts
    else:
        for existing in store:
            if existing.get("key") == key and (existing.get("validity_state") or ACTIVE) == ACTIVE:
                apply_lifecycle_transition(existing, SUPERSEDED, ts)
                _flag_dependents_missing(store, _cell_id(existing), ts)

    for dep_id in cell["dependency_ids"]:
        dep = next((c for c in store if _cell_id(c) == str(dep_id)), None)
        if dep is None:
            cell["validity_state"] = DEPENDENCY_MISSING
            break
        if (dep.get("validity_state") or ACTIVE) in (SUPERSEDED, DEPENDENCY_MISSING):
            cell["validity_state"] = DEPENDENCY_MISSING
            break

    store.append(cell)
    return cell


def resolve_conflict(store: list[dict], keep_id: str, drop_id: str, ts: str | None = None) -> None:
    """CONFLICTED -> ACTIVE when one side is marked SUPERSEDED."""
    now = ts or _now()
    drop = next((c for c in store if _cell_id(c) == str(drop_id)), None)
    keep = next((c for c in store if _cell_id(c) == str(keep_id)), None)
    if drop is not None:
        apply_lifecycle_transition(drop, SUPERSEDED, now)
        _flag_dependents_missing(store, str(drop_id), now)
    if keep is not None and (keep.get("validity_state") or ACTIVE) == CONFLICTED:
        apply_lifecycle_transition(keep, ACTIVE, now)


def query_admission_gate(candidate_facts, query_timestamp=None):
    """Training-free query-time gate on temporal applicability.

    Filter SUPERSEDED facts if a newer ACTIVE fact covers the same key.
    If query_timestamp < supersession_timestamp, the SUPERSEDED fact is
    valid for that time (temporal world-state reconstruction).

    Returns admitted_facts list plus excluded_reasons dict.
    """
    temporal_query_mode = query_timestamp is not None
    qts = _parse_ts(query_timestamp) if temporal_query_mode else None
    excluded_reasons: dict[str, str] = {}
    admitted_facts: list = []

    newest_active: dict[str, dict] = {}
    for f in candidate_facts:
        if (f.get("validity_state") or ACTIVE) != ACTIVE:
            continue
        k = _cell_key(f)
        prev = newest_active.get(k)
        if prev is None:
            newest_active[k] = f
            continue
        ft = _parse_ts(f.get("written_at")) or 0.0
        pt = _parse_ts(prev.get("written_at")) or 0.0
        if ft >= pt:
            newest_active[k] = f

    for f in candidate_facts:
        fid = _cell_id(f) or str(id(f))
        state = f.get("validity_state") or ACTIVE
        k = _cell_key(f)
        written = _parse_ts(f.get("written_at"))
        supersession = _parse_ts(f.get("supersession_timestamp"))

        if temporal_query_mode:
            if written is not None and qts is not None and written > qts:
                excluded_reasons[fid] = "not_yet_written"
                continue
            if state == SUPERSEDED:
                if supersession is not None and qts is not None and qts < supersession:
                    admitted_facts.append(f)
                    continue
                excluded_reasons[fid] = "superseded_before_query"
                continue
            if state == CONFLICTED:
                cts = _parse_ts(f.get("conflict_timestamp"))
                if cts is not None and qts is not None and qts < cts:
                    admitted_facts.append(f)
                    continue
                excluded_reasons[fid] = "conflicted_at_query"
                continue
            if state == DEPENDENCY_MISSING:
                excluded_reasons[fid] = "dependency_missing"
                continue
            admitted_facts.append(f)
            continue

        if state == SUPERSEDED:
            newer = newest_active.get(k)
            if newer is not None:
                excluded_reasons[fid] = "superseded_by_newer_active"
                continue
            admitted_facts.append(f)
            continue
        if state == CONFLICTED:
            excluded_reasons[fid] = "conflicted"
            continue
        if state == DEPENDENCY_MISSING:
            excluded_reasons[fid] = "dependency_missing"
            continue
        admitted_facts.append(f)

    return {
        "admitted_facts": admitted_facts,
        "excluded_reasons": excluded_reasons,
        "temporal_query_mode": temporal_query_mode,
    }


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

    store: list[dict] = []
    first = write_fact(store, {"fact_id": "y1", "fact_text": "user location is sydney nsw", "key": "user_location"})
    assert first["validity_state"] == ACTIVE
    second = write_fact(store, {"fact_id": "y2", "fact_text": "user location is melbourne vic", "key": "user_location"})
    assert second["validity_state"] == ACTIVE
    assert store[0]["validity_state"] == SUPERSEDED
    assert store[0]["supersession_timestamp"]
    assert len(store) == 2  # never delete superseded

    dep = write_fact(
        store,
        {
            "fact_id": "x1",
            "fact_text": "office commute is long because location",
            "dependency_ids": ["y2"],
            "key": "commute",
        },
    )
    assert dep["validity_state"] == ACTIVE
    write_fact(store, {"fact_id": "y3", "fact_text": "user location is hobart tas", "key": "user_location"})
    assert any(c["fact_id"] == "x1" and c["validity_state"] == DEPENDENCY_MISSING for c in store)

    cstore: list[dict] = []
    write_fact(cstore, {"fact_id": "c1", "fact_text": "skill beta state is currently enabled in production"})
    write_fact(cstore, {"fact_id": "c2", "fact_text": "skill beta state is currently disabled in production"})
    assert all(c["validity_state"] == CONFLICTED for c in cstore)
    resolve_conflict(cstore, keep_id="c1", drop_id="c2")
    by_id = {c["fact_id"]: c for c in cstore}
    assert by_id["c2"]["validity_state"] == SUPERSEDED
    assert by_id["c1"]["validity_state"] == ACTIVE

    gate = query_admission_gate(store)
    admitted_ids = { _cell_id(f) for f in gate["admitted_facts"] }
    assert "y3" in admitted_ids
    assert "y1" not in admitted_ids or "y1" in gate["excluded_reasons"]
    assert gate["excluded_reasons"].get("y1") == "superseded_by_newer_active"
    assert gate["temporal_query_mode"] is False

    t0 = store[0]["written_at"]
    temporal = query_admission_gate(store, query_timestamp=t0)
    assert temporal["temporal_query_mode"] is True
    temporal_ids = { _cell_id(f) for f in temporal["admitted_facts"] }
    assert "y1" in temporal_ids

    print(json.dumps({"self_test": "ok", "n_conflicts": r["n_conflicts"], "conflicts": r["conflicts"]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CALM conflict-aware memory writer")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--output", type=str, default="")
    ap.add_argument(
        "--lifecycle-states",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable persistent lifecycle validity states (default: True)",
    )
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        result = run_check()
        if args.lifecycle_states:
            result["lifecycle_states"] = True
            result["validity_states"] = list(VALIDITY_STATES)
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps({k: result[k] for k in ("ts", "n_checked", "n_conflicts")}))
    except Exception as e:
        print(json.dumps({"ts": _now(), "error": str(e), "n_conflicts": 0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
