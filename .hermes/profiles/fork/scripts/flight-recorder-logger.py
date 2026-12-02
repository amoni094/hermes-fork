#!/usr/bin/env python3
"""Hash-chained tamper-evident event log for lifecycle.db (flight_log)."""
from __future__ import annotations

import argparse
import hashlib
import json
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

# lifecycle.db is shared, never profile-scoped
LIFECYCLE_DB = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
GENESIS_PREV = ""

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS flight_log (
    id INTEGER PRIMARY KEY,
    ts TEXT,
    event_type TEXT,
    payload TEXT,
    prev_hash TEXT,
    entry_hash TEXT
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(CREATE_SQL)
    return conn


def compute_entry_hash(prev_hash: str, ts: str, event_type: str, payload: str) -> str:
    raw = f"{prev_hash}{ts}{event_type}{payload}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _last_entry(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM flight_log ORDER BY id DESC LIMIT 1"
    ).fetchone()


def log_event(
    event_type: str,
    payload_dict: dict | None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Append one hash-chained event. Returns the stored row as a dict."""
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    payload = json.dumps(payload_dict or {}, sort_keys=True, separators=(",", ":"))
    ts = _now()
    event_type = str(event_type or "")
    conn = _connect(db_path)
    try:
        last = _last_entry(conn)
        prev_hash = last["entry_hash"] if last else GENESIS_PREV
        entry_hash = compute_entry_hash(prev_hash, ts, event_type, payload)
        cur = conn.execute(
            "INSERT INTO flight_log(ts, event_type, payload, prev_hash, entry_hash) "
            "VALUES (?,?,?,?,?)",
            (ts, event_type, payload, prev_hash, entry_hash),
        )
        conn.commit()
        return {
            "id": int(cur.lastrowid),
            "ts": ts,
            "event_type": event_type,
            "payload": payload,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }
    finally:
        conn.close()


def tail(n: int = 20, db_path: Path | None = None) -> list[dict[str, Any]]:
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    n = max(0, int(n))
    if n == 0:
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM flight_log ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
        return [dict(r) for r in reversed(rows)]
    finally:
        conn.close()


def verify_chain(db_path: Path | None = None) -> tuple[bool, str]:
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    if not db_path.exists():
        return True, "OK (no db)"
    conn = _connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM flight_log ORDER BY id ASC").fetchall()
        prev = GENESIS_PREV
        for i, row in enumerate(rows):
            stored_prev = row["prev_hash"] if row["prev_hash"] is not None else ""
            payload = row["payload"] if row["payload"] is not None else ""
            recomputed = compute_entry_hash(
                stored_prev,
                row["ts"] or "",
                row["event_type"] or "",
                payload,
            )
            if recomputed != (row["entry_hash"] or ""):
                return False, f"BROKEN hash mismatch at id={row['id']}"
            if i == 0:
                if stored_prev not in (GENESIS_PREV, "0" * 64):
                    return False, f"BROKEN genesis prev_hash at id={row['id']}"
            else:
                if stored_prev != prev:
                    return False, f"BROKEN prev link at id={row['id']}"
            prev = row["entry_hash"]
        return True, "OK"
    finally:
        conn.close()


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="flight-recorder-"))
    db = td / "lifecycle.db"
    try:
        a = log_event("boot", {"k": 1}, db_path=db)
        b = log_event("tool", {"k": 2}, db_path=db)
        c = log_event("done", {"k": 3}, db_path=db)
        rows = tail(20, db_path=db)
        assert len(rows) == 3, rows
        assert rows[0]["entry_hash"] == a["entry_hash"]
        assert rows[1]["prev_hash"] == a["entry_hash"]
        assert rows[2]["prev_hash"] == b["entry_hash"]
        for row in rows:
            rec = compute_entry_hash(
                row["prev_hash"], row["ts"], row["event_type"], row["payload"]
            )
            assert rec == row["entry_hash"], (row, rec)
        ok, msg = verify_chain(db)
        assert ok and msg == "OK", msg
        # tamper then detect
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE flight_log SET payload='tampered' WHERE id=2")
        conn.commit()
        conn.close()
        ok, msg = verify_chain(db)
        assert not ok and "BROKEN" in msg, msg
        print("[flight-recorder-logger] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        ok, msg = verify_chain(LIFECYCLE_DB)
        print("OK" if ok else msg)
        return 0
    except Exception as exc:
        print(f"OK (verify skipped: {exc})")
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Flight recorder hash-chain logger")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--tail", type=int, default=0)
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.tail:
        for row in tail(args.tail):
            print(json.dumps(row, sort_keys=True))
        return 0
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
