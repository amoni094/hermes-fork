#!/usr/bin/env python3
"""TRACE session re-entry validator: eligibility after a session gap.

Facts that are archived or idle >7 days are scored
reentry_score = retention_score * authority_score. Candidates with
score > 0.5 whose topic matches the latest session handoff pass Axis 1
(still valid). Axis 2 checks the handoff for absence-period updates that
touch the same topic; a conflict downgrades REENTRY_CANDIDATE to
REENTRY_REVIEW. Only both axes passing yields REENTRY_CANDIDATE.

Re-entry requires reconciliation (TRACE / arXiv:2609.33517): compare the
departing checkpoint against updates made during absence, and emit a
bounded Return View covering the returning role's open obligations.

Usage:
  python3 session-reentry-validator.py
  python3 session-reentry-validator.py --reconcile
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
from datetime import datetime, timedelta, timezone, UTC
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
TS_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?)"
)
_OBLIGATION_HEAD = re.compile(
    r"^(?:#+)?\s*(?:open(?:\s+(?:questions|obligations))?|in-flight|"
    r"blocked|todo|next\s+step|obligations)\b",
    re.IGNORECASE,
)


def _now() -> datetime:
    return datetime.now(UTC)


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
    if isinstance(raw, datetime):
        dt = raw
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        try:
            dt = datetime.fromisoformat(s[:10])
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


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
        dt = dt.replace(tzinfo=UTC)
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
        dt = dt.replace(tzinfo=UTC)
    return (now - dt) > timedelta(days=IDLE_DAYS)


def handoff_words(text: str) -> set[str]:
    return set(_words(text))


def topic_matches(fact_text: str, handoff: str) -> bool:
    hw = handoff_words(handoff)
    if not hw:
        return False
    return any(w in hw for w in _words(topic(fact_text)))


def _update_touches_topic(summary: str, topic_str: str) -> bool:
    tw = set(_words(topic_str))
    if not tw:
        return False
    return bool(tw & set(_words(summary)))


def _open_obligations(handoff: str) -> list[str]:
    """Extract open-obligation lines from a session handoff (Return View bound)."""
    out: list[str] = []
    in_sec = False
    for raw in (handoff or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _OBLIGATION_HEAD.match(line):
            in_sec = True
            rest = line.split(":", 1)
            if len(rest) == 2 and rest[1].strip():
                out.append(rest[1].strip())
            continue
        if in_sec:
            if line.startswith("#"):
                in_sec = False
                continue
            cleaned = line.lstrip("-*0123456789. ").strip()
            if cleaned:
                out.append(cleaned)
    return out


def reconcile(handoff: str, last_seen=None) -> list[str]:
    """Return summaries of handoff updates timestamped after last_seen.

    TRACE reconciliation: compare the departing agent's checkpoint against
    updates made during its absence. Undated lines are ignored (no timestamp
    to place them in the absence window). Missing last_seen yields [].
    """
    summaries: list[str] = []
    if not handoff:
        return summaries
    cutoff = _parse_dt(last_seen)
    if cutoff is None:
        return summaries
    for raw_line in handoff.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = TS_RE.search(line)
        if not m:
            continue
        dt = _parse_dt(m.group(1))
        if dt is None:
            continue
        if dt <= cutoff:
            continue
        summary = TS_RE.sub("", line).strip(" -:|#*")
        summaries.append(summary or line)
    return summaries


def _return_view(
    eligible: bool,
    reconciliation_required: list[str],
    open_obligations: list[str],
    absence_updates: list[str],
) -> dict:
    return {
        "eligible": bool(eligible),
        "reconciliation_required": list(reconciliation_required),
        "open_obligations": list(open_obligations),
        "absence_updates": list(absence_updates),
    }


def evaluate(facts: list[dict], handoff: str, now: datetime | None = None) -> dict:
    """Score idle facts (Axis 1) then filter on absence-period conflicts (Axis 2)."""
    now = now or _now()
    cands = []
    n_checked = 0
    obligations = _open_obligations(handoff)
    for row in facts:
        if not idle_enough(row, now):
            continue
        n_checked += 1
        r = retention_score(row, now)
        a = authority_score(row)
        score = r * a
        # Axis 1: is the re-entry candidate still valid? (retention*authority > cut + topic)
        axis1_valid = score > SCORE_CUT and topic_matches(row.get("fact_text") or "", handoff)
        if not axis1_valid:
            continue
        last_seen = row.get("last_accessed") or row.get("valid_from") or row.get("inserted_at")
        absence_updates = reconcile(handoff, last_seen)
        topic_str = topic(row.get("fact_text") or "")
        conflicting = [u for u in absence_updates if _update_touches_topic(u, topic_str)]
        # Axis 2: do absence-period updates invalidate it? (same-topic handoff updates)
        axis2_valid = not conflicting
        # Dual-axis gate: Restore (admit all) fails reject-stale; Reset (discard all)
        # fails retain-valid. Only REENTRY_CANDIDATE if BOTH axes pass.
        both_axes = axis1_valid and axis2_valid
        reason = "REENTRY_CANDIDATE" if both_axes else "REENTRY_REVIEW"
        cands.append({
            "fact_id": str(row.get("fact_id") or row.get("memory_id") or ""),
            "reentry_score": round(score, 6),
            "retention_score": round(r, 6),
            "authority_score": round(a, 6),
            "topic": topic_str,
            "reason": reason,
            "axis1_valid": axis1_valid,
            "axis2_valid": axis2_valid,
            "return_view": _return_view(
                eligible=both_axes,
                reconciliation_required=conflicting,
                open_obligations=obligations,
                absence_updates=absence_updates,
            ),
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
    now = datetime(2026, 12, 1, tzinfo=UTC)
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
    assert all("return_view" in c for c in r["candidates"])
    rv0 = next(c["return_view"] for c in r["candidates"] if c["fact_id"] == "f-reentry")
    assert rv0["eligible"] is True
    assert rv0["reconciliation_required"] == []
    assert isinstance(rv0["open_obligations"], list)
    assert isinstance(rv0["absence_updates"], list)
    none = evaluate([], "", now=now)
    assert none["n_candidates"] == 0

    # Axis 2: dated absence update touching the same topic -> REENTRY_REVIEW
    handoff_conflict = (
        "# session handoff\n"
        "Continue routing bandit calibration and skill weights.\n"
        "## Open obligations\n"
        "- finish dual-axis gate wiring\n"
        "- 2026-11-25T00:00:00Z: routing bandit weights rewritten after gap\n"
    )
    r2 = evaluate(facts, handoff_conflict, now=now)
    review = [c for c in r2["candidates"] if c["fact_id"] == "f-reentry"]
    assert review, r2
    assert review[0]["reason"] == "REENTRY_REVIEW", review[0]
    assert review[0]["axis1_valid"] is True
    assert review[0]["axis2_valid"] is False
    rv = review[0]["return_view"]
    assert rv["eligible"] is False
    assert rv["reconciliation_required"], rv
    assert rv["absence_updates"], rv
    assert any("dual-axis" in x for x in rv["open_obligations"]), rv

    us = reconcile(handoff_conflict, old)
    assert us, us
    assert reconcile("", old) == []
    assert reconcile(handoff_conflict, None) == []

    # Axis 1+2 both pass: dated update on an unrelated topic
    handoff_ok = (
        "# session handoff\nContinue routing bandit calibration and skill weights.\n"
        "- 2026-11-25T00:00:00Z: weather station melbourne firmware bump\n"
    )
    r3 = evaluate(facts, handoff_ok, now=now)
    ok = [c for c in r3["candidates"] if c["fact_id"] == "f-reentry"]
    assert ok and ok[0]["reason"] == "REENTRY_CANDIDATE", ok
    assert ok[0]["axis1_valid"] and ok[0]["axis2_valid"]
    assert ok[0]["return_view"]["eligible"] is True

    print(json.dumps({"self_test": "ok", "n_candidates": r["n_candidates"]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TRACE session re-entry validator")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--output", type=str, default="")
    ap.add_argument("--handoff", type=str, default="")
    ap.add_argument(
        "--reconcile",
        action="store_true",
        help="TRACE reconciliation: attach return_view vs handoff updates since last_seen",
    )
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
        if args.reconcile:
            result["reconcile"] = True
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps({k: result[k] for k in ("ts", "n_checked", "n_candidates")}))
    except Exception as e:
        print(json.dumps({"ts": _now_iso(), "error": str(e), "n_candidates": 0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
