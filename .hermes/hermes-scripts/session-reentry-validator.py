#!/usr/bin/env python3
"""TRACE session re-entry validator: eligibility after a session gap.

Facts that are archived or idle >7 days are scored
reentry_score = retention_score * authority_score. Candidates with
score > 0.5 whose topic matches the latest session handoff are marked
REENTRY_CANDIDATE.

Usage:
  python3 session-reentry-validator.py
  python3 session-reentry-validator.py --self-test
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

OUT_PATH = _hermes_root / "cache" / "reentry-candidates.json"
HANDOFF = _hermes_root / "cache" / "session-handoff-latest.md"
IDLE_DAYS = 7
SCORE_CUT = 0.5
WORD_RE = re.compile(r"[a-z0-9]+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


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


def _parse_dt(raw) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _words(text: str) -> list[str]:
    return WORD_RE.findall((text or "").lower())


def topic(text: str) -> str:
    return " ".join(_words(text)[:3])


def authority_score(row: dict) -> float:
    ac = int(row.get("access_count") or 0)
    st = str(row.get("source_type") or "").lower()
    base = 0.7 if st in ("user", "explicit", "external") else 0.5
    if "authority_score" in row and row["authority_score"] is not None:
        try:
            return max(0.0, min(1.0, float(row["authority_score"])))
        except (TypeError, ValueError):
            pass
    return max(0.0, min(1.0, base + 0.1 * math.log1p(ac)))


def retention_score(row: dict, now: datetime | None = None) -> float:
    if row.get("retention_score") is not None:
        try:
            return max(0.0, min(1.0, float(row["retention_score"])))
        except (TypeError, ValueError):
            pass
    now = now or _now()
    dt = _parse_dt(row.get("last_accessed") or row.get("valid_from") or row.get("inserted_at"))
    if dt is None:
        return 0.5
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return max(0.0, min(1.0, math.exp(-age_days / 7.0)))


def idle_enough(row: dict, now: datetime | None = None) -> bool:
    status = str(row.get("memory_status") or row.get("status") or "").lower()
    if status in ("archived", "purged"):
        return True
    now = now or _now()
    dt = _parse_dt(row.get("last_accessed"))
    if dt is None:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt) > timedelta(days=IDLE_DAYS)


def handoff_words(text: str) -> set[str]:
    return set(_words(text))


def topic_matches(fact_text: str, handoff: str) -> bool:
    hw = handoff_words(handoff)
    if not hw:
        return False
    return any(w in hw for w in _words(topic(fact_text)))


def evaluate(facts: list[dict], handoff: str, now: datetime | None = None) -> dict:
    now = now or _now()
    cands = []
    n_checked = 0
    for row in facts:
        if not idle_enough(row, now):
            continue
        n_checked += 1
        r = retention_score(row, now)
        a = authority_score(row)
        score = r * a
        if score > SCORE_CUT and topic_matches(row.get("fact_text") or "", handoff):
            cands.append({
                "fact_id": str(row.get("fact_id") or row.get("memory_id") or ""),
                "reentry_score": round(score, 6),
                "retention_score": round(r, 6),
                "authority_score": round(a, 6),
                "topic": topic(row.get("fact_text") or ""),
                "reason": "REENTRY_CANDIDATE",
            })
    return {
        "ts": _now_iso(),
        "n_checked": n_checked,
        "n_candidates": len(cands),
        "candidates": cands,
    }


def load_facts(db_path: Path | None = None) -> list[dict]:
    path = db_path or _lifecycle_db()
    if path is None or not path.exists():
        return []
    try:
        con = sqlite3.connect(str(path), timeout=30)
        con.row_factory = sqlite3.Row
        cur = con.cursor()
        cols = {r[1] for r in cur.execute("PRAGMA table_info(fact_lifecycle)")}
        if "fact_text" not in cols:
            con.close()
            return []
        want = ["fact_text", "retention_score", "access_count", "last_accessed",
                "source_type", "memory_status", "valid_from", "inserted_at"]
        id_col = "memory_id" if "memory_id" in cols else ("fact_id" if "fact_id" in cols else None)
        select = []
        if id_col:
            select.append(f"{id_col} AS fact_id")
        for c in want:
            if c in cols:
                select.append(c)
        rows = [dict(r) for r in cur.execute(f"SELECT {', '.join(select)} FROM fact_lifecycle LIMIT 20000")]
        con.close()
        return rows
    except Exception:
        return []


def _self_test() -> int:
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old = (now - timedelta(days=10)).isoformat()
    facts = [
        {
            "fact_id": "f-reentry",
            "fact_text": "routing bandit weights need refresh after gap",
            "retention_score": 0.9,
            "authority_score": 0.8,
            "access_count": 4,
            "last_accessed": old,
            "memory_status": "archived",
            "source_type": "user",
        },
        {
            "fact_id": "f-skip",
            "fact_text": "unrelated weather note for melbourne",
            "retention_score": 0.9,
            "authority_score": 0.8,
            "last_accessed": old,
            "memory_status": "archived",
        },
    ]
    handoff = "# session handoff\nContinue routing bandit calibration and skill weights.\n"
    r = evaluate(facts, handoff, now=now)
    assert r["n_candidates"] >= 1, r
    ids = {c["fact_id"] for c in r["candidates"]}
    assert "f-reentry" in ids
    assert all(c["reason"] == "REENTRY_CANDIDATE" for c in r["candidates"])
    none = evaluate([], "", now=now)
    assert none["n_candidates"] == 0
    print(json.dumps({"self_test": "ok", "n_candidates": r["n_candidates"]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TRACE session re-entry validator")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--output", type=str, default="")
    ap.add_argument("--handoff", type=str, default="")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        hp = Path(args.handoff) if args.handoff else HANDOFF
        handoff = ""
        if hp.exists():
            try:
                handoff = hp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                handoff = ""
        result = evaluate(load_facts(), handoff)
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps({k: result[k] for k in ("ts", "n_checked", "n_candidates")}))
    except Exception as e:
        print(json.dumps({"ts": _now_iso(), "error": str(e), "n_candidates": 0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
