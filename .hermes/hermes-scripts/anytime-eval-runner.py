#!/usr/bin/env python3
"""Populate anytime eval quality probes in lifecycle.db.

Picks 3 random skills from skill-beta-state.json and records how many have
alpha > 1.5 (received a positive signal). Writes anytime_eval_log.

Usage:
  python3 anytime-eval-runner.py
  python3 anytime-eval-runner.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

STATE_PATH = _hermes_root / "cache" / "skill-beta-state.json"
LIFECYCLE_DB = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
ALPHA_THRESH = 1.5
N_PICK = 3
PROBE_TYPE = "skill_alpha_probe"

DDL = (
    "CREATE TABLE IF NOT EXISTS anytime_eval_log ("
    "id INTEGER PRIMARY KEY, "
    "ts TEXT, "
    "probe_type TEXT, "
    "n_skills INTEGER, "
    "n_above_threshold INTEGER, "
    "quality_score REAL)"
)
NEEDED_COLS = {
    "probe_type": "TEXT",
    "n_skills": "INTEGER",
    "n_above_threshold": "INTEGER",
    "quality_score": "REAL",
    "ts": "TEXT",
}


def load_beta_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def probe_skills(state: dict, n_pick: int = N_PICK, rng: random.Random | None = None) -> dict:
    rng = rng or random.Random()
    names = [k for k, v in state.items() if isinstance(v, dict)]
    n_skills = min(n_pick, len(names))
    picked = rng.sample(names, n_skills) if n_skills else []
    n_above = 0
    for name in picked:
        try:
            alpha = float(state[name].get("alpha", 0.0))
        except (TypeError, ValueError):
            alpha = 0.0
        if alpha > ALPHA_THRESH:
            n_above += 1
    quality = (n_above / n_skills) if n_skills else 0.0
    if quality != quality:
        quality = 0.0
    quality = max(0.0, min(1.0, quality))
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "probe_type": PROBE_TYPE,
        "n_skills": n_skills,
        "n_above_threshold": n_above,
        "quality_score": quality,
    }


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(anytime_eval_log)").fetchall()}
    for name, typ in NEEDED_COLS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE anytime_eval_log ADD COLUMN {name} {typ}")


def insert_row(db_path: Path, row: dict) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        _ensure_schema(conn)
        threshold_ts = (datetime.now(timezone.utc) - timedelta(seconds=1500)).isoformat()
        existing = conn.execute(
            "SELECT id FROM anytime_eval_log WHERE probe_type=? AND ts > ? "
            "ORDER BY id DESC LIMIT 1",
            (row.get("probe_type"), threshold_ts),
        ).fetchone()
        if existing:
            return int(existing[0])
        cur = conn.execute(
            "INSERT INTO anytime_eval_log "
            "(ts, probe_type, n_skills, n_above_threshold, quality_score) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                row["ts"],
                row["probe_type"],
                int(row["n_skills"]),
                int(row["n_above_threshold"]),
                float(row["quality_score"]),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def run(
    state_path: Path = STATE_PATH,
    db_path: Path = LIFECYCLE_DB,
    rng: random.Random | None = None,
) -> dict:
    row = probe_skills(load_beta_state(state_path), rng=rng)
    row_id = insert_row(db_path, row)
    row["id"] = row_id
    return row


def self_test() -> dict:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        db = td_path / "lifecycle.db"
        state = td_path / "skill-beta-state.json"
        payload = {
            "a": {"alpha": 2.0, "beta": 1.0},
            "b": {"alpha": 1.0, "beta": 1.0},
            "c": {"alpha": 3.0, "beta": 1.0},
        }
        state.write_text(json.dumps(payload), encoding="utf-8")
        rng = random.Random(0)
        row = run(state, db, rng=rng)
        if not (0.0 <= row["quality_score"] <= 1.0):
            failures.append(f"quality_score {row['quality_score']}")
        if row["n_skills"] != 3:
            failures.append(f"n_skills={row['n_skills']}")
        conn = sqlite3.connect(str(db))
        try:
            got = conn.execute(
                "SELECT ts, probe_type, n_skills, n_above_threshold, quality_score "
                "FROM anytime_eval_log"
            ).fetchall()
        finally:
            conn.close()
        if len(got) != 1:
            failures.append(f"row count {len(got)}")
        else:
            qs = got[0][4]
            if not (0.0 <= qs <= 1.0):
                failures.append(f"db quality_score {qs}")
        # empty state
        empty = td_path / "empty.json"
        empty.write_text("{}", encoding="utf-8")
        r2 = run(empty, db, rng=random.Random(1))
        if r2["n_skills"] != 0 or r2["quality_score"] != 0.0:
            failures.append(f"empty state {r2}")
        # missing state
        r3 = run(td_path / "nope.json", db, rng=random.Random(2))
        if r3["n_skills"] != 0:
            failures.append(f"missing state {r3}")
        # all above threshold
        only = {"x": {"alpha": 9.0, "beta": 1.0}}
        p = probe_skills(only, n_pick=3, rng=random.Random(3))
        if p["n_skills"] != 1 or p["n_above_threshold"] != 1 or p["quality_score"] != 1.0:
            failures.append(f"all-above {p}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Anytime eval quality probe")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        row = run()
        print(json.dumps(row))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
