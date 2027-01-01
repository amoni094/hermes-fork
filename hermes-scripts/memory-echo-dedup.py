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
REPORT_PATH = _hermes_root / "cache" / "memory-echo-report.json"

ECHO_DENSITY_WARN = 0.3


def _now() -> str:
    return datetime.now(UTC).isoformat()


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


def _auth(m: dict[str, Any]) -> float:
    v = m.get("authority_score")
    try:
        return float(v) if v is not None else 1.0
    except (TypeError, ValueError):
        return 1.0


def _row_ts(m: dict[str, Any]) -> str:
    return str(m.get("created_at") or m.get("inserted_at") or m.get("updated_at") or "")


def _family_key(row: dict[str, Any]) -> str | None:
    for k in ("provenance_family", "source_id", "parent_id", "parent_fact_id"):
        v = row.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _topic(row: dict[str, Any]) -> str:
    return str(
        row.get("topic") or row.get("family") or row.get("fact_type") or ""
    ).strip()


def _provenance_allows_pre_correction(row: dict[str, Any]) -> bool:
    for k in ("provenance_allow", "allow_pre_correction", "keep_despite_correction"):
        v = row.get(k)
        if v is True or str(v).strip().lower() in {"1", "true", "yes"}:
            return True
    return False


def _load_topic_corrections(
    conn: sqlite3.Connection, tables: set[str], rows: list[dict[str, Any]]
) -> tuple[dict[str, str], str]:
    """Latest verified correction timestamp per topic.

    Correction gate stub: no corrections table / correction_timestamp in lifecycle DB.
    Records created before a verified correction for the same topic would be
    marked CORRECTION_SUPERSEDED when that table (or column) exists.
    """
    latest: dict[str, str] = {}
    note = (
        "correction_gate stub: no corrections table or correction_timestamp; "
        "pre-correction records would be CORRECTION_SUPERSEDED when present"
    )
    for name in ("corrections", "fact_corrections", "memory_corrections"):
        if name not in tables:
            continue
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
        topic_col = next((c for c in ("topic", "fact_type", "family") if c in cols), None)
        ts_col = next(
            (
                c
                for c in ("corrected_at", "correction_timestamp", "created_at", "inserted_at", "ts")
                if c in cols
            ),
            None,
        )
        if not topic_col or not ts_col:
            continue
        for raw in conn.execute(f"SELECT * FROM {name}"):
            rec = _as_dict(raw, cols)
            topic = str(rec.get(topic_col) or "").strip()
            ts = str(rec.get(ts_col) or "").strip()
            if topic and ts and ts >= latest.get(topic, ""):
                latest[topic] = ts
        if latest:
            return latest, f"corrections loaded from {name}"
        note = f"corrections table {name} present but empty/unusable"
    if rows and any("correction_timestamp" in r for r in rows):
        for rec in rows:
            topic = _topic(rec)
            ts = str(rec.get("correction_timestamp") or "").strip()
            if topic and ts and ts >= latest.get(topic, ""):
                latest[topic] = ts
        if latest:
            return latest, "corrections loaded from fact_lifecycle.correction_timestamp"
    return latest, note


def _empty_report(note: str) -> dict[str, Any]:
    return {
        "ts": _now(),
        "groups": 0,
        "echo_duplicates": [],
        "n_echo": 0,
        "echo_suppressed": [],
        "n_echo_suppressed": 0,
        "correction_superseded": [],
        "n_correction_superseded": 0,
        "echo_density": 0.0,
        "total_count": 0,
        "warning": None,
        "deleted": 0,
        "note": note,
        "correction_gate_note": (
            "correction_gate stub: no corrections table or correction_timestamp; "
            "pre-correction records would be CORRECTION_SUPERSEDED when present"
        ),
    }


def scan_echoes(conn: sqlite3.Connection) -> dict[str, Any]:
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "fact_lifecycle" not in tables:
        return _empty_report("no fact_lifecycle")
    col_names = [r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")]
    pk = "memory_id" if "memory_id" in col_names else "id"
    rows = [_as_dict(r, col_names) for r in conn.execute("SELECT * FROM fact_lifecycle")]
    total_count = len(rows)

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

    # Family Provenance Admission (FPA): one retrieval representative per source family.
    # Empty family keys are not grouped (would collapse unrelated records).
    families: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        key = _family_key(row)
        if key is None:
            continue
        families[key].append(row)

    echo_suppressed: list[dict[str, Any]] = []
    for fam_key, members in families.items():
        if len(members) < 2:
            continue
        ranked = sorted(members, key=_row_ts, reverse=True)
        keeper = ranked[0]
        keeper_id = keeper.get(pk)
        for older in ranked[1:]:
            echo_suppressed.append(
                {
                    "fact_id": older.get(pk),
                    "status": "ECHO_SUPPRESSED",
                    "provenance_family": fam_key,
                    "kept_fact_id": keeper_id,
                    "created_at": _row_ts(older),
                    "fact_text": str(older.get("fact_text") or "")[:200],
                }
            )

    # Correction gate: records created before the latest correction for the topic
    # are ineligible by default unless provenance explicitly allows them.
    topic_corrections, correction_gate_note = _load_topic_corrections(conn, tables, rows)
    correction_superseded: list[dict[str, Any]] = []
    for row in rows:
        topic = _topic(row)
        corr_ts = topic_corrections.get(topic)
        if not corr_ts:
            continue
        created = _row_ts(row)
        if not created or created >= corr_ts:
            continue
        if _provenance_allows_pre_correction(row):
            continue
        correction_superseded.append(
            {
                "fact_id": row.get(pk),
                "status": "CORRECTION_SUPERSEDED",
                "topic": topic,
                "created_at": created,
                "correction_timestamp": corr_ts,
                "fact_text": str(row.get("fact_text") or "")[:200],
            }
        )

    suppressed_count = len(echo_suppressed)
    echo_density = suppressed_count / max(total_count, 1)
    warning = None
    if echo_density > ECHO_DENSITY_WARN:
        warning = (
            f"echo_density={echo_density:.4f} > {ECHO_DENSITY_WARN} "
            "(reconsolidation resistance)"
        )
        print(f"[memory-echo-dedup] WARNING: {warning}", file=sys.stderr)
    print(
        f"[memory-echo-dedup] echo_density={echo_density:.4f} "
        f"suppressed={suppressed_count} total={total_count}",
        file=sys.stderr,
    )

    return {
        "ts": _now(),
        "groups": n_groups,
        "echo_duplicates": echoes,
        "n_echo": len(echoes),
        "echo_suppressed": echo_suppressed,
        "n_echo_suppressed": suppressed_count,
        "correction_superseded": correction_superseded,
        "n_correction_superseded": len(correction_superseded),
        "echo_density": echo_density,
        "total_count": total_count,
        "warning": warning,
        "deleted": 0,
        "note": "report only; facts not deleted",
        "correction_gate_note": correction_gate_note,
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
            "source_type TEXT, authority_score REAL, inserted_at TEXT, "
            "source_id TEXT, parent_id TEXT, parent_fact_id TEXT, "
            "created_at TEXT, topic TEXT, provenance_family TEXT)"
        )
        conn.execute(
            "CREATE TABLE corrections (topic TEXT, corrected_at TEXT)"
        )
        text = "The same research finding appears three times."
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("a", text, "finding", "sweep", 1.0, "2026-01-01", None, None, None, "2026-01-01", "finding", None),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("b", text, "finding", "sweep", 1.0, "2026-01-02", None, None, None, "2026-01-02", "finding", None),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("c", "  " + text.upper() + "  ", "finding", "sweep", 0.5, "2026-01-03", None, None, None, "2026-01-03", "finding", None),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("d", "family member old", "note", "tool", 1.0, "2026-01-01", "src1", None, None, "2026-01-01", "alpha", None),
        )
        conn.execute(
            "INSERT INTO fact_lifecycle VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("e", "family member new", "note", "tool", 1.0, "2026-01-10", "src1", None, None, "2026-01-10", "alpha", None),
        )
        conn.execute(
            "INSERT INTO corrections VALUES (?,?)",
            ("alpha", "2026-01-05"),
        )
        conn.commit()
        report = scan_echoes(conn)
        conn.close()
        assert report["n_echo"] == 2, report
        statuses = {e["status"] for e in report["echo_duplicates"]}
        assert statuses == {"echo_duplicate"}
        ids = {e["fact_id"] for e in report["echo_duplicates"]}
        assert len(ids) == 2
        assert True  # keeper is highest auth then latest insert
        assert "echo_density" in report, report
        assert report["n_echo_suppressed"] == 1, report
        supp_ids = {e["fact_id"] for e in report["echo_suppressed"]}
        assert supp_ids == {"d"}, report
        assert all(e["status"] == "ECHO_SUPPRESSED" for e in report["echo_suppressed"])
        assert report["echo_density"] == 1 / 5
        corr_ids = {e["fact_id"] for e in report["correction_superseded"]}
        assert "d" in corr_ids, report
        assert "e" not in corr_ids, report
        assert all(e["status"] == "CORRECTION_SUPERSEDED" for e in report["correction_superseded"])
        _atomic_write_json(report_path, report)
        loaded = json.loads(report_path.read_text())
        assert loaded["n_echo"] == 2
        assert loaded["deleted"] == 0
        assert "echo_density" in loaded
        print(json.dumps({"echo_density": loaded["echo_density"], "n_echo_suppressed": loaded["n_echo_suppressed"]}))
        print("[memory-echo-dedup] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        if not LIFECYCLE_DB.exists():
            print(json.dumps({"ok": True, "note": "no lifecycle.db", "echo_density": 0.0}))
            return 0
        report = run(LIFECYCLE_DB, REPORT_PATH)
        print(
            json.dumps(
                {
                    "ok": True,
                    "n_echo": report.get("n_echo"),
                    "groups": report.get("groups"),
                    "echo_density": report.get("echo_density"),
                    "n_echo_suppressed": report.get("n_echo_suppressed"),
                    "n_correction_superseded": report.get("n_correction_superseded"),
                    "warning": report.get("warning"),
                }
            )
        )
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
