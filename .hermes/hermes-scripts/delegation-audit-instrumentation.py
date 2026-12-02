#!/usr/bin/env python3
"""Ingest completed delegation transcripts into lifecycle.db delegation_audit."""
from __future__ import annotations

import argparse
import json
import os
import re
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
LIVE_DIR = _hermes_root / "cache" / "delegation" / "live"

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS delegation_audit (
    id INTEGER PRIMARY KEY,
    ts TEXT,
    delegation_id TEXT UNIQUE,
    duration_s REAL,
    outcome TEXT,
    subagent_count INTEGER,
    task_summary TEXT
)
"""

NEW_COLS = {
    "delegation_id": "TEXT",
    "duration_s": "REAL",
    "outcome": "TEXT",
    "subagent_count": "INTEGER",
    "task_summary": "TEXT",
    "ts": "TEXT",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    # "2026-12-01 22:49:33" naive local
    try:
        return datetime.fromisoformat(s)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            continue
    return None


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(CREATE_SQL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(delegation_audit)")}
    for name, decl in NEW_COLS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE delegation_audit ADD COLUMN {name} {decl}")
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_delegation_audit_delegation_id "
            "ON delegation_audit(delegation_id)"
        )
    except sqlite3.OperationalError:
        pass
    conn.commit()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    ensure_schema(conn)
    return conn


def upsert_audit(conn: sqlite3.Connection, row: dict[str, Any]) -> bool:
    """Insert if delegation_id is new. Returns True if inserted."""
    did = str(row.get("delegation_id") or "").strip()
    if not did:
        return False
    existing = conn.execute(
        "SELECT id FROM delegation_audit WHERE delegation_id = ?", (did,)
    ).fetchone()
    if existing:
        return False
    conn.execute(
        "INSERT INTO delegation_audit(ts, delegation_id, duration_s, outcome, "
        "subagent_count, task_summary) VALUES (?,?,?,?,?,?)",
        (
            row.get("ts") or _now(),
            did,
            float(row.get("duration_s") or 0.0),
            str(row.get("outcome") or "completed"),
            int(row.get("subagent_count") or 0),
            str(row.get("task_summary") or "")[:500],
        ),
    )
    return True


def _outcome_from_statuses(statuses: list[str]) -> str | None:
    if not statuses:
        return None
    joined = " ".join(statuses)
    if any("timeout" in s for s in statuses):
        return "timeout"
    if any(s in ("failed", "fail", "error") or "fail" in s for s in statuses):
        return "failed"
    if any(s in ("running", "pending", "in_progress") for s in statuses):
        return None
    if all(s in ("completed", "ok", "success", "done", "") for s in statuses):
        return "completed"
    if "completed" in joined:
        return "completed"
    return "completed"


def parse_delegation_dir(path: Path) -> dict[str, Any] | None:
    if not path.is_dir():
        return None
    did = path.name
    outcome = "completed"
    subagent_count = 0
    task_summary = ""
    duration_s = 0.0
    started_dt = None
    finished_dt = None
    in_progress = False

    manifest = path / "manifest.json"
    if manifest.exists():
        try:
            m = json.loads(manifest.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            m = {}
        if isinstance(m, dict):
            did = str(m.get("delegation_id") or did)
            subagent_count = int(m.get("task_count") or 0)
            started_dt = _parse_ts(m.get("started") or m.get("started_at"))
            finished_dt = _parse_ts(
                m.get("finished") or m.get("ended") or m.get("completed_at")
            )
            tasks = m.get("tasks") or []
            if tasks and isinstance(tasks[0], dict):
                task_summary = str(tasks[0].get("goal") or "")[:240]
            statuses = [
                str(t.get("status") or "").lower()
                for t in tasks
                if isinstance(t, dict)
            ]
            parsed = _outcome_from_statuses(statuses)
            if parsed is None:
                in_progress = True
            else:
                outcome = parsed

    logs = sorted(p for p in path.iterdir() if p.is_file() and p.suffix == ".log")
    if not subagent_count:
        subagent_count = len(logs)
    text_blob = ""
    mtimes = []
    for lp in logs:
        try:
            st = lp.stat()
            mtimes.append(st.st_mtime)
            chunk = lp.read_text(encoding="utf-8", errors="replace")[-8000:]
            text_blob += "\n" + chunk
        except OSError:
            continue
    low = text_blob.lower()
    if "timeout" in low or "timed out" in low:
        outcome = "timeout"
    elif "traceback" in low or re.search(r"\bfailed\b", low):
        if outcome != "timeout":
            outcome = "failed"
    if in_progress and outcome == "completed":
        return None
    if mtimes:
        duration_s = max(0.0, max(mtimes) - min(mtimes))
    if started_dt and finished_dt:
        duration_s = max(0.0, (finished_dt - started_dt).total_seconds())
    elif started_dt and mtimes:
        end = datetime.fromtimestamp(max(mtimes), tz=started_dt.tzinfo)
        try:
            duration_s = max(duration_s, (end - started_dt).total_seconds())
        except Exception:
            pass
    if not task_summary and text_blob:
        m = re.search(r"goal:\s*(.+)", text_blob, re.I)
        if m:
            task_summary = m.group(1).strip()[:240]
    return {
        "ts": _now(),
        "delegation_id": did,
        "duration_s": float(duration_s or 0.0),
        "outcome": outcome,
        "subagent_count": int(subagent_count or 0),
        "task_summary": task_summary,
    }


def ingest(live_dir: Path, db_path: Path) -> dict[str, int]:
    stats = {"seen": 0, "inserted": 0, "skipped": 0}
    if not live_dir.exists():
        return stats
    conn = _connect(db_path)
    try:
        for child in sorted(live_dir.iterdir()):
            if not child.is_dir():
                continue
            stats["seen"] += 1
            row = parse_delegation_dir(child)
            if not row:
                stats["skipped"] += 1
                continue
            if upsert_audit(conn, row):
                stats["inserted"] += 1
            else:
                stats["skipped"] += 1
        conn.commit()
    finally:
        conn.close()
    return stats


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="deleg-audit-"))
    db = td / "lifecycle.db"
    try:
        conn = _connect(db)
        row = {
            "ts": _now(),
            "delegation_id": "deleg_test_aaa",
            "duration_s": 1.5,
            "outcome": "completed",
            "subagent_count": 2,
            "task_summary": "hello",
        }
        assert upsert_audit(conn, row) is True
        assert upsert_audit(conn, dict(row, duration_s=9.0)) is False
        conn.commit()
        n = conn.execute(
            "SELECT COUNT(*) FROM delegation_audit WHERE delegation_id=?",
            ("deleg_test_aaa",),
        ).fetchone()[0]
        assert n == 1, n
        # second distinct id
        row2 = dict(row, delegation_id="deleg_test_bbb", outcome="failed")
        assert upsert_audit(conn, row2) is True
        conn.commit()
        n2 = conn.execute("SELECT COUNT(*) FROM delegation_audit").fetchone()[0]
        assert n2 == 2, n2
        conn.close()
        print("[delegation-audit-instrumentation] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        stats = ingest(LIVE_DIR, LIFECYCLE_DB)
        print(json.dumps({"ok": True, **stats}, sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": True, "error": str(exc)}))
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Delegation audit instrumentation")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
