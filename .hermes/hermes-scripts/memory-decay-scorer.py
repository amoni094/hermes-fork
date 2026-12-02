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
from datetime import datetime, timezone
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
DECAY_THRESHOLD = 0.2
BASE_STABILITY = 1.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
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


def score_facts(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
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
            "note": "no fact_lifecycle",
        }
    ensure_retention_column(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")}
    pk = "memory_id" if "memory_id" in cols else "id"
    rows = conn.execute(f"SELECT * FROM fact_lifecycle").fetchall()
    col_names = [r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")]
    candidates = []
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
        if score < DECAY_THRESHOLD:
            candidates.append(
                {
                    "fact_id": fid,
                    "retention_score": score,
                    "elapsed_days": days,
                    "access_count": retrievals,
                    "fact_text": str(row.get("fact_text") or "")[:200],
                }
            )
            low_retention_scores[str(fid)] = float(score)
    conn.commit()
    return {
        "ts": now.isoformat(),
        "scored": scored,
        "decay_threshold": DECAY_THRESHOLD,
        "decay_candidates": candidates,
        "low_retention_scores": low_retention_scores,
        "n_decay": len(candidates),
    }


def run(db_path: Path, report_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        report = score_facts(conn)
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
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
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
        _atomic_write_json(report, r)
        loaded = json.loads(report.read_text())
        assert loaded["scored"] == 3
        print("[memory-decay-scorer] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        if not LIFECYCLE_DB.exists():
            print(json.dumps({"ok": True, "note": "no lifecycle.db"}))
            return 0
        report = run(LIFECYCLE_DB, REPORT_PATH)
        print(json.dumps({"ok": True, "scored": report.get("scored"), "n_decay": report.get("n_decay")}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": True, "error": str(exc)}))
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ebbinghaus memory decay scorer")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
