#!/usr/bin/env python3
"""Ebbinghaus retention scoring on fact_lifecycle (spaced-repetition stability)."""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

LIFECYCLE_DB = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
REPORT_PATH = _hermes_root / "cache" / "memory-decay-report.json"
RECENT_CONTEXT_PATH = _hermes_root / "cache" / "last-response-context.json"
DECAY_THRESHOLD = 0.2
BASE_STABILITY = 1.0
DEFAULT_STABILITY_DAYS = 14.0
REINFORCED_STABILITY_DAYS = 30.0
UTILITY_ACCESS_CAP = 10.0
HIGH_ACCESS_FLOOR = 0.1
L3_INTERVAL_SCALE = 2.0
L3_VALUE_CHARS = 200
_L3_KEYWORDS = (
    "procedure",
    "procedures",
    "steps",
    "step 1",
    "episode",
    "episodes",
    "first,",
    "then ",
    "finally",
    "how to",
    "instructions",
    "workflow",
    "protocol",
    "list:",
    "1.",
    "2.",
)

# R = e^(-t/S): accessibility reduction, not deletion (arXiv:2604.00131 OBLIVION).
EBBINGHAUS_DECAY = lambda t, s: math.exp(-t / max(s, 1))


def ebbinghaus_decay(t: float, s: float) -> float:
    """Ebbinghaus accessibility R = e^(-t/S); t=elapsed time, S=stability."""
    t = max(0.0, float(t))
    s = max(float(s), 1.0)
    val = float(EBBINGHAUS_DECAY(t, s))
    if val < 0.0:
        return 0.0
    if val > 1.0:
        return 1.0
    return val


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except Exception:
        return None


def retention(elapsed_days: float, retrievals: int) -> float:
    """retention = exp(-elapsed_days / stability); stability doubles per retrieval."""
    elapsed_days = max(0.0, float(elapsed_days))
    retrievals = max(0, int(retrievals))
    stability = BASE_STABILITY * (2 ** retrievals)
    if stability <= 0:
        return 0.0
    val = math.exp(-elapsed_days / stability)
    if val < 0.0:
        return 0.0
    if val > 1.0:
        return 1.0
    return float(val)


def _elapsed_days(row: dict[str, Any], now: datetime) -> float:
    for key in ("last_accessed", "inserted_at", "valid_from", "updated_at"):
        dt = _parse_ts(row.get(key))
        if dt is None:
            continue
        try:
            delta = (now - dt).total_seconds() / 86400.0
            return max(0.0, delta)
        except Exception:
            continue
    return 0.0


def classify_tier(value: str) -> str:
    """L2 timestamped facts vs L3 episode/procedure transforms (OBLIVION)."""
    text = str(value or "")
    if len(text) > L3_VALUE_CHARS:
        return "L3"
    low = text.lower()
    for kw in _L3_KEYWORDS:
        if kw in low:
            return "L3"
    return "L2"


def _load_recent_context(path: Path | None = None) -> set[str]:
    """Activator input: fact ids/text that appeared in the last response context."""
    p = path or RECENT_CONTEXT_PATH
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return set()
    ids: set[str] = set()
    if isinstance(data, list):
        ids.update(str(x) for x in data if x is not None and str(x).strip())
        return ids
    if not isinstance(data, dict):
        return ids
    for key in ("fact_ids", "ids", "memory_ids", "context", "facts"):
        v = data.get(key)
        if isinstance(v, list):
            ids.update(str(x) for x in v if x is not None and str(x).strip())
        elif isinstance(v, str) and v.strip():
            ids.add(v.strip())
    for key in ("text", "response", "context_text"):
        v = data.get(key)
        if isinstance(v, str) and v.strip():
            ids.add(v.strip().lower())
    return ids


def _in_recent_context(fid: Any, text: str, ctx: set[str]) -> bool:
    if not ctx:
        return False
    sid = str(fid)
    if sid in ctx:
        return True
    t = str(text or "").strip()
    if not t:
        return False
    if t in ctx or t.lower() in ctx:
        return True
    tl = t.lower()
    for item in ctx:
        low = str(item).lower()
        if not low:
            continue
        if tl in low or low in tl:
            return True
    return False


def _fact_value(row: dict[str, Any]) -> str:
    for key in ("fact_text", "value", "text", "content", "body"):
        v = row.get(key)
        if v:
            return str(v)
    return ""


def apply_oblivion(
    score: float,
    days: float,
    access_count: int,
    value: str,
    fact_id: Any,
    recent_context: set[str],
) -> dict[str, Any]:
    """Decayer + activator: reduce retrieval_weight; never delete the record.

    Activator: only facts in the last response context get stability reinforced
    (14 -> 30 days). Others keep reduced accessibility.
    L3 episodes use 2x the normal decay interval.
    Cluster utility: min(access_count/10, 1); 10+ accesses floor at 0.1.
    """
    tier = classify_tier(value)
    activated = _in_recent_context(fact_id, value, recent_context)
    stability_days = (
        REINFORCED_STABILITY_DAYS if activated else DEFAULT_STABILITY_DAYS
    )
    interval_scale = L3_INTERVAL_SCALE if tier == "L3" else 1.0
    accessibility = ebbinghaus_decay(days, stability_days * interval_scale)
    utility = min(float(access_count) / UTILITY_ACCESS_CAP, 1.0)
    retrieval_weight = float(score) * accessibility * utility
    if access_count >= int(UTILITY_ACCESS_CAP):
        retrieval_weight = max(retrieval_weight, HIGH_ACCESS_FLOOR)
    retrieval_weight = max(retrieval_weight, 0.0)
    retrieval_weight = min(retrieval_weight, 1.0)
    return {
        "tier": tier,
        "stability_days": float(stability_days),
        "accessibility": float(accessibility),
        "retrieval_weight": float(retrieval_weight),
        "activated": bool(activated),
        "utility": float(utility),
    }


def ensure_retention_column(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")}
    if not cols:
        return
    if "retention_score" not in cols:
        conn.execute("ALTER TABLE fact_lifecycle ADD COLUMN retention_score REAL")
        conn.commit()


def _atomic_write_json(dest: Path, data: Any) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, dest)


def score_facts(
    conn: sqlite3.Connection,
    now: datetime | None = None,
    oblivion: bool = True,
    recent_context: set[str] | None = None,
) -> dict[str, Any]:
    now = now or _now()
    ctx = recent_context if recent_context is not None else set()
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "fact_lifecycle" not in tables:
        return {
            "scored": 0,
            "decay_candidates": [],
            "low_retention_scores": {},
            "records": [],
            "oblivion": bool(oblivion),
            "note": "no fact_lifecycle",
        }
    ensure_retention_column(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")}
    pk = "memory_id" if "memory_id" in cols else "id"
    rows = conn.execute("SELECT * FROM fact_lifecycle").fetchall()
    col_names = [r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")]
    candidates = []
    records: list[dict[str, Any]] = []
    low_retention_scores: dict[str, float] = {}
    scored = 0
    has_updated = "updated_at" in cols
    for raw in rows:
        row = {col_names[i]: raw[i] for i in range(len(col_names))}
        retrievals = int(row.get("access_count") or 0)
        days = _elapsed_days(row, now)
        score = retention(days, retrievals)
        fid = row.get(pk)
        if fid is None:
            continue
        value = _fact_value(row)
        ov: dict[str, Any] = {}
        if oblivion:
            ov = apply_oblivion(score, days, retrievals, value, fid, ctx)
        else:
            ov = {
                "tier": classify_tier(value),
                "stability_days": DEFAULT_STABILITY_DAYS,
                "accessibility": 1.0,
                "retrieval_weight": float(score),
                "activated": False,
                "utility": min(float(retrievals) / UTILITY_ACCESS_CAP, 1.0),
            }
        if has_updated:
            conn.execute(
                f"UPDATE fact_lifecycle SET retention_score=?, updated_at=? WHERE {pk}=?",
                (score, now.isoformat(), fid),
            )
        else:
            conn.execute(
                f"UPDATE fact_lifecycle SET retention_score=? WHERE {pk}=?",
                (score, fid),
            )
        scored += 1
        rec = {
            "fact_id": fid,
            "retention_score": score,
            "elapsed_days": days,
            "access_count": retrievals,
            "fact_text": value[:200],
            "tier": ov["tier"],
            "stability_days": ov["stability_days"],
            "accessibility": ov["accessibility"],
            "retrieval_weight": ov["retrieval_weight"],
            "activated": ov["activated"],
        }
        records.append(rec)
        if score < DECAY_THRESHOLD:
            candidates.append(rec)
            low_retention_scores[str(fid)] = float(score)
    conn.commit()
    return {
        "ts": now.isoformat(),
        "scored": scored,
        "decay_threshold": DECAY_THRESHOLD,
        "decay_candidates": candidates,
        "low_retention_scores": low_retention_scores,
        "n_decay": len(candidates),
        "records": records,
        "oblivion": bool(oblivion),
    }


def run(
    db_path: Path,
    report_path: Path,
    oblivion: bool = True,
    recent_context_path: Path | None = None,
) -> dict[str, Any]:
    ctx = _load_recent_context(recent_context_path) if oblivion else set()
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        report = score_facts(conn, oblivion=oblivion, recent_context=ctx)
    finally:
        conn.close()
    _atomic_write_json(report_path, report)
    return report


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="mem-decay-"))
    db = td / "lifecycle.db"
    report = td / "memory-decay-report.json"
    try:
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE fact_lifecycle ("
            "memory_id TEXT PRIMARY KEY, fact_text TEXT, access_count INTEGER, "
            "last_accessed TEXT, inserted_at TEXT, retention_score REAL, updated_at TEXT)"
        )
        now = datetime(2026, 12, 1, tzinfo=UTC)
        old = "2026-01-01T00:00:00+00:00"
        recent = "2026-11-30T00:00:00+00:00"
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?)",
            ("f_old", "old fact", 0, old, old, None, old),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?)",
            ("f_new", "new fact", 0, recent, recent, None, recent),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?)",
            ("f_used", "retrieved fact", 4, old, old, None, old),
        )
        conn.commit()
        r = score_facts(conn, now=now)
        conn.close()
        scores = {
            row[0]: row[1]
            for row in sqlite3.connect(str(db)).execute(
                "SELECT memory_id, retention_score FROM fact_lifecycle"
            )
        }
        assert scores["f_old"] < scores["f_new"], scores
        assert 0.0 <= scores["f_old"] <= 1.0
        assert scores["f_used"] > scores["f_old"], scores  # stability doubling
        assert r["scored"] == 3
        # older = lower for equal retrievals
        assert retention(10, 0) < retention(1, 0)
        assert callable(EBBINGHAUS_DECAY)
        assert callable(ebbinghaus_decay)
        acc = ebbinghaus_decay(14.0, 14.0)
        assert 0.0 < acc < 1.0
        assert classify_tier("short fact") == "L2"
        assert classify_tier("how to run the procedure with steps") == "L3"
        assert classify_tier("x" * 201) == "L3"
        by_id = {rec["fact_id"]: rec for rec in r["records"]}
        assert all("tier" in rec for rec in r["records"])
        assert by_id["f_old"]["tier"] == "L2"
        assert by_id["f_old"]["stability_days"] == DEFAULT_STABILITY_DAYS
        assert by_id["f_old"]["activated"] is False
        r_act = score_facts(
            sqlite3.connect(str(db)),
            now=now,
            oblivion=True,
            recent_context={"f_old"},
        )
        act_map = {rec["fact_id"]: rec for rec in r_act["records"]}
        assert act_map["f_old"]["stability_days"] == REINFORCED_STABILITY_DAYS
        assert act_map["f_old"]["activated"] is True
        assert act_map["f_new"]["stability_days"] == DEFAULT_STABILITY_DAYS
        ov_high = apply_oblivion(0.01, 1000.0, 10, "hot", "f_hot", set())
        assert ov_high["retrieval_weight"] >= HIGH_ACCESS_FLOOR
        ov_l2 = apply_oblivion(1.0, 28.0, 1, "short", "a", set())
        ov_l3 = apply_oblivion(1.0, 28.0, 1, "x" * 201, "b", set())
        assert ov_l3["accessibility"] > ov_l2["accessibility"]
        _atomic_write_json(report, r)
        loaded = json.loads(report.read_text())
        assert loaded["scored"] == 3
        assert "tier" in loaded["records"][0]
        print("[memory-decay-scorer] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron(oblivion: bool = True, recent_context: Path | None = None) -> int:
    try:
        if not LIFECYCLE_DB.exists():
            print(json.dumps({"ok": True, "note": "no lifecycle.db"}))
            return 0
        report = run(
            LIFECYCLE_DB,
            REPORT_PATH,
            oblivion=oblivion,
            recent_context_path=recent_context,
        )
        print(json.dumps({"ok": True, "scored": report.get("scored"), "n_decay": report.get("n_decay")}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": True, "error": str(exc)}))
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ebbinghaus memory decay scorer")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument(
        "--oblivion",
        dest="oblivion",
        action="store_true",
        default=True,
        help="OBLIVION accessibility decay (default: on)",
    )
    ap.add_argument(
        "--no-oblivion",
        dest="oblivion",
        action="store_false",
        help="Disable OBLIVION read/write decoupling",
    )
    ap.add_argument(
        "--recent-context",
        type=Path,
        default=None,
        help="JSON file of fact ids from the last response (activator gate)",
    )
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron(oblivion=args.oblivion, recent_context=args.recent_context)


if __name__ == "__main__":
    sys.exit(main())
