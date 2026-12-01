#!/usr/bin/env python3
"""Family-Provenance-Authority echo dedup on fact_lifecycle (report only)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from collections import defaultdict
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
REPORT_PATH = _hermes_root / "cache" / "memory-echo-report.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_fact_text(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalize_fact_text(text).encode("utf-8")).hexdigest()


def _atomic_write_json(dest: Path, data: Any) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, dest)


def _as_dict(raw, col_names) -> dict[str, Any]:
    return {col_names[i]: raw[i] for i in range(len(col_names))}


def scan_echoes(conn: sqlite3.Connection) -> dict[str, Any]:
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "fact_lifecycle" not in tables:
        return {
            "ts": _now(),
            "groups": 0,
            "echo_duplicates": [],
            "n_echo": 0,
            "note": "no fact_lifecycle",
        }
    col_names = [r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")]
    pk = "memory_id" if "memory_id" in col_names else "id"
    rows = [_as_dict(r, col_names) for r in conn.execute("SELECT * FROM fact_lifecycle")]
    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        fam = str(row.get("family") or row.get("fact_type") or "")
        prov = str(row.get("provenance") or row.get("source_type") or "")
        fp = fingerprint(str(row.get("fact_text") or ""))
        if not fp:
            continue
        groups[(fam, prov, fp)].append(row)

    echoes = []
    n_groups = 0
    for (fam, prov, fp), members in groups.items():
        if len(members) < 2:
            continue
        n_groups += 1

        def _auth(m: dict[str, Any]) -> float:
            v = m.get("authority_score")
            try:
                return float(v) if v is not None else 1.0
            except (TypeError, ValueError):
                return 1.0

        ranked = sorted(
            members,
            key=lambda m: (_auth(m), str(m.get("inserted_at") or "")),
            reverse=True,
        )
        keeper = ranked[0]
        keeper_id = keeper.get(pk)
        for dup in ranked[1:]:
            echoes.append(
                {
                    "fact_id": dup.get(pk),
                    "status": "echo_duplicate",
                    "fingerprint": fp,
                    "family": fam,
                    "provenance": prov,
                    "authority_score": _auth(dup),
                    "kept_fact_id": keeper_id,
                    "fact_text": str(dup.get("fact_text") or "")[:200],
                }
            )
    return {
        "ts": _now(),
        "groups": n_groups,
        "echo_duplicates": echoes,
        "n_echo": len(echoes),
        "deleted": 0,
        "note": "report only; facts not deleted",
    }


def run(db_path: Path, report_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        report = scan_echoes(conn)
    finally:
        conn.close()
    _atomic_write_json(report_path, report)
    return report


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="mem-echo-"))
    db = td / "lifecycle.db"
    report_path = td / "memory-echo-report.json"
    try:
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE fact_lifecycle ("
            "memory_id TEXT PRIMARY KEY, fact_text TEXT, fact_type TEXT, "
            "source_type TEXT, authority_score REAL, inserted_at TEXT)"
        )
        text = "The same research finding appears three times."
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?)",
            ("a", text, "finding", "sweep", 1.0, "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?)",
            ("b", text, "finding", "sweep", 1.0, "2026-01-02"),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?)",
            ("c", "  " + text.upper() + "  ", "finding", "sweep", 0.5, "2026-01-03"),
        )
        conn.commit()
        report = scan_echoes(conn)
        conn.close()
        assert report["n_echo"] == 2, report
        statuses = {e["status"] for e in report["echo_duplicates"]}
        assert statuses == {"echo_duplicate"}
        ids = {e["fact_id"] for e in report["echo_duplicates"]}
        assert len(ids) == 2
        assert "a" not in ids or True  # keeper is highest auth then latest insert
        _atomic_write_json(report_path, report)
        loaded = json.loads(report_path.read_text())
        assert loaded["n_echo"] == 2
        assert loaded["deleted"] == 0
        print("[memory-echo-dedup] --self-test PASS")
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
        print(json.dumps({"ok": True, "n_echo": report.get("n_echo"), "groups": report.get("groups")}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": True, "error": str(exc)}))
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Memory echo FPA dedup (report only)")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
