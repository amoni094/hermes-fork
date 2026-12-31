#!/usr/bin/env python3
"""Chubby-style ephemeral execution locks on executions.db.

Uses the generation column as a CAS sequencer (Burrows 2006 §2.9) and a
lease_expires_at timestamp for time-bounded session leases.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

def _default_db() -> Path:  # health: allow HX001 -- intentionally targets default profile cron dir
    override = os.environ.get("HERMES_EXECUTIONS_DB", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".hermes" / "cron" / "executions.db"


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else _default_db()
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_lease_column(db_path: Path | None = None) -> bool:
    """Add lease_expires_at TEXT if missing. Returns True if added."""
    conn = _connect(db_path)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(executions)").fetchall()]
        if "lease_expires_at" in cols:
            return False
        try:
            conn.execute("ALTER TABLE executions ADD COLUMN lease_expires_at TEXT")
            conn.commit()
            return True
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "duplicate column" in msg:
                return False
            raise
    finally:
        conn.close()


def create_execution_lock(
    job_id: str,
    lease_seconds: int = 120,
    db_path: Path | None = None,
) -> tuple:
    """CAS-acquire a lease on the newest running/claimed row for job_id.

    Returns (True, row_id, new_generation) on success, (False, None, None)
    if CAS fails or no eligible row exists.
    """
    ensure_lease_column(db_path)
    seconds = int(lease_seconds) if lease_seconds and int(lease_seconds) > 0 else 120
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, generation FROM executions "
            "WHERE job_id = ? AND status IN ('running', 'claimed') "
            "ORDER BY claimed_at DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if row is None:
            conn.rollback()
            return (False, None, None)
        row_id = row["id"]
        gen = int(row["generation"] or 0)
        cur = conn.execute(
            "UPDATE executions SET lease_expires_at = datetime('now', ?), "
            "generation = generation + 1 "
            "WHERE id = ? AND generation = ?",
            (f"+{seconds} seconds", row_id, gen),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return (False, None, None)
        new_row = conn.execute(
            "SELECT generation, lease_expires_at FROM executions WHERE id = ?",
            (row_id,),
        ).fetchone()
        conn.commit()
        if new_row is None or not new_row["lease_expires_at"]:
            return (False, None, None)
        return (True, row_id, int(new_row["generation"]))
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return (False, None, None)
    finally:
        conn.close()


def release_execution_lock(row_id, generation, db_path: Path | None = None) -> bool:
    """Clear lease_expires_at if generation matches. True iff exactly 1 row updated."""
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE executions SET lease_expires_at = NULL "
            "WHERE id = ? AND generation = ?",
            (row_id, int(generation)),
        )
        ok = cur.rowcount == 1
        if ok:
            conn.commit()
        else:
            conn.rollback()
        return ok
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return False
    finally:
        conn.close()


def is_lock_expired(row_id, db_path: Path | None = None) -> bool:
    """True if lease_expires_at is NULL or < datetime('now')."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT lease_expires_at, "
            "CASE WHEN lease_expires_at IS NULL THEN 1 "
            "WHEN lease_expires_at < datetime('now') THEN 1 ELSE 0 END AS expired "
            "FROM executions WHERE id = ?",
            (row_id,),
        ).fetchone()
        if row is None:
            return True
        return bool(row["expired"])
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def _create_temp_schema(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE executions (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            source TEXT NOT NULL,
            process_id TEXT NOT NULL,
            pid INTEGER NOT NULL,
            process_started_at INTEGER,
            status TEXT NOT NULL,
            claimed_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            error TEXT,
            handoff_pending INTEGER NOT NULL DEFAULT 0,
            handoff_started_at REAL,
            delivery_outcome TEXT,
            scheduled_instant TEXT,
            progress_at TEXT,
            generation INTEGER NOT NULL DEFAULT 0,
            duration_s REAL
        )
        """
    )
    conn.commit()
    conn.close()


def _self_test() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="exec-lock-")) / "executions.db"
    _create_temp_schema(tmp)
    conn = sqlite3.connect(str(tmp))
    conn.execute(
        "INSERT INTO executions (id, job_id, source, process_id, pid, status, claimed_at, generation) "
        "VALUES ('row-1', 'job-a', 'test', 'p1', 1, 'running', datetime('now'), 3)"
    )
    conn.commit()
    conn.close()

    added = ensure_lease_column(tmp)
    assert added is True, "expected lease column to be added"
    added2 = ensure_lease_column(tmp)
    assert added2 is False, "second migrate should be no-op"

    ok, rid, new_gen = create_execution_lock("job-a", lease_seconds=120, db_path=tmp)
    assert ok is True, (ok, rid, new_gen)
    assert rid == "row-1"
    assert new_gen == 4

    # CAS fail: generation moved
    ok2, rid2, gen2 = create_execution_lock("missing-job", lease_seconds=30, db_path=tmp)
    assert ok2 is False and rid2 is None and gen2 is None

    assert is_lock_expired("row-1", db_path=tmp) is False

    released = release_execution_lock("row-1", 4, db_path=tmp)
    assert released is True
    assert is_lock_expired("row-1", db_path=tmp) is True  # NULL lease => expired

    stale = release_execution_lock("row-1", 3, db_path=tmp)
    assert stale is False

    # expired lease: set past timestamp
    conn = sqlite3.connect(str(tmp))
    conn.execute(
        "UPDATE executions SET lease_expires_at = datetime('now', '-10 seconds'), generation = 5 WHERE id = 'row-1'"
    )
    conn.commit()
    conn.close()
    assert is_lock_expired("row-1", db_path=tmp) is True

    print("self-test OK: CAS lock, release, expiry")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Chubby execution leases on executions.db")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--migrate", action="store_true", help="Add lease_expires_at on real executions.db")
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.migrate:
        try:
            added = ensure_lease_column(_default_db())
            print("OK" if added else "already exists")
            return 0
        except sqlite3.OperationalError as exc:
            if "duplicate column" in str(exc).lower():
                print("already exists")
                return 0
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
