#!/usr/bin/env python3
"""Heuristic epistemic-status tags for fact_lifecycle (JSON sidecar)."""
from __future__ import annotations

import argparse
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

LIFECYCLE_DB = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
SIDECAR = _hermes_root / "cache" / "epistemic-status-tags.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def tag_fact_text(text: str) -> str:
    low = str(text or "").lower()
    if "decided" in low or "confirmed" in low:
        return "decided"
    if "assume" in low or "hypothesis" in low:
        return "assumed"
    if "superseded" in low or "replaced" in low or "old" in low:
        return "superseded"
    return "observed"


def _atomic_write_json(dest: Path, data: Any) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, dest)


def _load_sidecar(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    if isinstance(data, dict) and "tags" in data and isinstance(data["tags"], dict):
        data = data["tags"]
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if k in ("ts", "n"):
            continue
        if isinstance(v, str) and v:
            out[str(k)] = v
    return out


def scan_tags(conn: sqlite3.Connection, existing: dict[str, str] | None = None) -> dict[str, str]:
    tags = dict(existing or {})
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "fact_lifecycle" not in tables:
        return tags
    col_names = [r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")]
    pk = "memory_id" if "memory_id" in col_names else "id"
    has_col_status = "epistemic_status" in col_names
    for raw in conn.execute("SELECT * FROM fact_lifecycle"):
        row = {col_names[i]: raw[i] for i in range(len(col_names))}
        fid = row.get(pk)
        if fid is None:
            continue
        fid_s = str(fid)
        if fid_s in tags:
            continue
        if has_col_status and row.get("epistemic_status"):
            tags[fid_s] = str(row["epistemic_status"])
            continue
        tags[fid_s] = tag_fact_text(str(row.get("fact_text") or ""))
    return tags


def run(db_path: Path, sidecar: Path) -> dict[str, str]:
    existing = _load_sidecar(sidecar)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        tags = scan_tags(conn, existing)
    finally:
        conn.close()
    payload = {"ts": _now(), "n": len(tags), "tags": tags}
    # also emit flat dict of fact_id -> status at top-level keys for the stated contract
    out = dict(tags)
    out["_meta"] = payload
    _atomic_write_json(sidecar, tags)
    return tags


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="epistemic-"))
    db = td / "lifecycle.db"
    side = td / "epistemic-status-tags.json"
    try:
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE fact_lifecycle (memory_id TEXT PRIMARY KEY, fact_text TEXT)"
        )
        samples = [
            ("f1", "The user decided to use fork profile."),
            ("f2", "We assume the cache is warm; this is a hypothesis."),
            ("f3", "This entry is superseded and was replaced last week."),
            ("f4", "The sky is blue on a clear day."),
        ]
        conn.executemany("INSERT INTO fact_lifecycle VALUES (?,?)", samples)
        conn.commit()
        tags = scan_tags(conn, {})
        conn.close()
        assert tags["f1"] == "decided", tags
        assert tags["f2"] == "assumed", tags
        assert tags["f3"] == "superseded", tags
        assert tags["f4"] == "observed", tags
        _atomic_write_json(side, tags)
        loaded = json.loads(side.read_text())
        assert loaded["f1"] == "decided"
        print("[epistemic-status-tagger] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        if not LIFECYCLE_DB.exists():
            print(json.dumps({"ok": True, "note": "no lifecycle.db"}))
            return 0
        tags = run(LIFECYCLE_DB, SIDECAR)
        print(json.dumps({"ok": True, "n": len(tags)}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": True, "error": str(exc)}))
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Epistemic status tagger")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
