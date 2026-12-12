#!/usr/bin/env python3
from __future__ import annotations

import os
from pathlib import Path


def _hermes_home() -> Path:
    default = Path.home() / ".hermes"  # health: allow HX001 -- canonical ~/.hermes when HERMES_HOME unset
    env = os.environ.get("HERMES_HOME", "").strip()
    if not env:
        try:
            return default.resolve(strict=False)
        except OSError:
            return default
    p = Path(env).expanduser()
    try:
        p = p.resolve(strict=False)
    except OSError:
        try:
            return default.resolve(strict=False)
        except OSError:
            return default
    if p.name == ".hermes" or (p / "hermes-scripts").is_dir():
        return p
    if p.parent.name == "profiles":
        cand = p.parent.parent
        if cand.name == ".hermes" or (cand / "hermes-scripts").is_dir():
            return cand
    try:
        return default.resolve(strict=False)
    except OSError:
        return default


def _safe_profile(raw: str) -> str:
    p = (raw or "").strip() or "fork"
    if "/" in p or "\\" in p or p in {".", ".."} or ".." in p:
        return "fork"
    allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
    if any(ch not in allowed for ch in p):
        return "fork"
    return p


_hermes_base = _hermes_home()  # health: allow HX005 -- two-tier launch-profile capture
_hermes_profile = _safe_profile(os.environ.get("HERMES_PROFILE", "") or "fork")  # health: allow HX005 -- two-tier launch-profile capture
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

"""Detect no-progress / spiral sessions from state.db + routing_metrics."""

import argparse
import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime
from typing import Any

_SPIN_TIERS = frozenset({"reason", "elite"})
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_TS_EXPR = (
    "CASE WHEN typeof(timestamp)='text' THEN CAST(strftime('%s', timestamp) AS REAL) "
    "WHEN timestamp > 1e12 THEN timestamp/1000.0 ELSE timestamp END"
)


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load(name: str, path: Path):
    resolved = path.expanduser()
    try:
        resolved = resolved.resolve(strict=False)
    except OSError as exc:
        raise FileNotFoundError(str(path)) from exc
    if resolved.name != path.name:
        raise FileNotFoundError(f"refusing path mismatch: {path}")
    if not resolved.is_file():
        raise FileNotFoundError(str(resolved))
    spec = importlib.util.spec_from_file_location(name, resolved)
    if spec is None or spec.loader is None:
        raise FileNotFoundError(str(resolved))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _db() -> Path:
    env = os.environ.get("ROUTING_METRICS_DB", "").strip()
    if env:
        return Path(env).expanduser()
    return _hermes_root / "state.db"


def _classifier_path() -> Path:
    sibling = Path(__file__).resolve().parent / "model-tier-classifier.py"
    if sibling.is_file():
        return sibling
    return _hermes_base / "hermes-scripts" / "model-tier-classifier.py"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    if not name.isidentifier():
        return False
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _norm_ts(value: Any) -> float:
    try:
        ts = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if ts != ts or ts in (float("inf"), float("-inf")):
        return 0.0
    if ts > 1e12:
        ts = ts / 1000.0
    return ts


def _safe_sid(sid: Any) -> str:
    s = str(sid or "")[:128]
    s = s.replace("\n", " ").replace("\r", " ").replace("\x00", "")
    return _SAFE_ID_RE.sub("_", s) or "(unknown)"


def _iso_from_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return "unknown"


def _load_classify():
    try:
        clf = _load("model_tier_classifier_np", _classifier_path())
        return clf.classify
    except Exception:  # health: allow BLE001 -- fail-open boundary
        return None


def _session_candidates(conn: sqlite3.Connection, now: float, classify) -> tuple[int, list[dict[str, Any]]]:
    if not _table_exists(conn, "messages"):
        print("WARN: messages table absent", file=sys.stderr)
        return 0, []
    cutoff_24h = now - 86400
    cutoff_2h = now - 7200
    try:
        rows = conn.execute(
            "SELECT session_id, COUNT(*) AS n, "
            f"MAX({_TS_EXPR}) AS last_ts "
            "FROM messages "
            "WHERE role = ? AND COALESCE(active, 1) = 1 "
            "AND content IS NOT NULL AND content != '' "
            f"AND ({_TS_EXPR}) >= ? "
            "GROUP BY session_id HAVING COUNT(*) >= 5",
            ("user", cutoff_24h),
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"WARN: messages query failed: {type(exc).__name__}", file=sys.stderr)
        return 0, []
    spinning: list[dict[str, Any]] = []
    checked = 0
    for sid, n, last_ts in rows:
        checked += 1
        last_f = _norm_ts(last_ts)
        try:
            turns = int(n or 0)
        except (TypeError, ValueError, OverflowError):
            turns = 0
        if turns < 5 or last_f < cutoff_2h:
            continue
        first_q = ""
        try:
            prow = conn.execute(
                "SELECT content FROM messages "
                "WHERE session_id = ? AND role = ? AND COALESCE(active, 1) = 1 "
                "AND content IS NOT NULL AND content != '' "
                "ORDER BY timestamp ASC, id ASC LIMIT 1",
                (sid, "user"),
            ).fetchone()
            if prow:
                first_q = str(prow[0] or "")[:500]
        except sqlite3.Error:
            continue
        tier = "unknown"
        if classify is not None and first_q:
            try:
                d = classify({"query": first_q, "turn_index": 0})
            except Exception:  # health: allow BLE001 -- fail-open boundary
                d = {}
            if isinstance(d, dict):
                tier = str(d.get("tier") or "unknown").strip().lower() or "unknown"
        if tier in _SPIN_TIERS:
            spinning.append(
                {
                    "session_id": _safe_sid(sid),
                    "turns": turns,
                    "last_seen": _iso_from_ts(last_f),
                    "tier": tier,
                }
            )
    return checked, spinning


def _high_escalation(conn: sqlite3.Connection, now: float) -> list[float]:
    if not _table_exists(conn, "routing_metrics"):
        return []
    since = datetime.fromtimestamp(now - 86400, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rates: list[float] = []
    try:
        rows = conn.execute(
            "SELECT ts, value_json FROM routing_metrics "
            "WHERE metric = ? AND ts >= ? ORDER BY id DESC LIMIT 50",
            ("outcome_signals", since),
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"WARN: routing_metrics query failed: {type(exc).__name__}", file=sys.stderr)
        return []
    for _ts, raw in rows:
        try:
            payload = json.loads(raw) if raw else {}
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        try:
            rate = float(payload.get("escalation_rate") or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        if rate != rate or rate in (float("inf"), float("-inf")):
            continue
        if rate > 0.3:
            rates.append(rate)
    return rates


def _write_metric(payload: dict[str, Any]) -> None:
    try:
        sibling = Path(__file__).resolve().parent / "routing-metrics-db.py"
        path = sibling if sibling.is_file() else (_hermes_base / "hermes-scripts" / "routing-metrics-db.py")
        mdb = _load("routing_metrics_db", path)
        mdb.write_metric("noprogress_check", payload, source="cron")
    except Exception as exc:  # health: allow BLE001 -- fail-open boundary
        print(f"WARN: routing_metrics write failed: {type(exc).__name__}", file=sys.stderr)


def run_check(db_path: Path | None = None) -> dict[str, Any]:
    ts = _now_iso()
    now = time.time()
    path = db_path or _db()
    checked = 0
    spinning: list[dict[str, Any]] = []
    esc_rates: list[float] = []
    classify = None
    classifier_ok = False
    if not path.exists():
        print(f"WARN: state.db missing: {path}", file=sys.stderr)
    else:
        conn = sqlite3.connect(str(path), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            classify = _load_classify()
            classifier_ok = classify is not None
            if not classifier_ok:
                print("WARN: classifier unavailable", file=sys.stderr)
            checked, spinning = _session_candidates(conn, now, classify)
            esc_rates = _high_escalation(conn, now)
        finally:
            conn.close()
    m = len(spinning)
    print(f"NOPROGRESS_CHECK ts={ts} checked_sessions={checked} spinning_candidates={m}")
    for item in spinning:
        print(
            f"SPINNING session_id={item['session_id']} turns={item['turns']} "
            f"last_seen={item['last_seen']} tier={item['tier']}"
        )
    if esc_rates:
        top = max(esc_rates)
        print(f"SPIRAL_ESCALATION escalation_rate={top:.3f} n_rows={len(esc_rates)}")
    if m > 0:
        print(f"ALERT: {m} sessions show no-progress spiral pattern")
    elif esc_rates:
        print("ALERT: sustained high escalation_rate (>0.3) in last 24h")
    payload = {
        "ts": ts,
        "spinning_candidates": m,
        "checked_sessions": checked,
        "high_escalation": bool(esc_rates),
        "classifier_loaded": classifier_ok,
    }
    _write_metric(payload)
    if path.exists() and not classifier_ok:
        raise RuntimeError("classifier unavailable")
    return payload


def self_test() -> int:
    failed = 0

    def _fail(msg: str) -> None:
        nonlocal failed
        failed += 1
        print(f"FAIL {msg}")

    tmp = Path(tempfile.mkdtemp(prefix="np-selftest-")) / "selftest.sqlite"
    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute(
            "CREATE TABLE messages ("
            "id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
            "timestamp REAL, active INTEGER DEFAULT 1)"
        )
        conn.execute(
            "CREATE TABLE routing_metrics ("
            "id INTEGER PRIMARY KEY, ts TEXT, metric TEXT, value_json TEXT, source TEXT)"
        )
        now = time.time()
        # spinning: 5 recent reason-tier user turns
        for i in range(5):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                ("spin-1", "user", "why should I evaluate the tradeoff between these two designs?", now - i),
            )
        # not spinning: 5 fast turns
        for i in range(5):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                ("fast-1", "user", "did all cron jobs run overnight", now - i),
            )
        # stale: 5 reason turns but last seen 5h ago
        for i in range(5):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                ("stale-1", "user", "why should I evaluate the tradeoff between these two designs?", now - 20000 - i),
            )
        conn.execute(
            "INSERT INTO routing_metrics (ts, metric, value_json, source) VALUES (?,?,?,?)",
            (
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "outcome_signals",
                json.dumps({"escalation_rate": 0.05}),
                "test",
            ),
        )
        evil = "spin'; DROP TABLE messages;--"
        for i in range(5):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                (evil, "user", "why should I evaluate the tradeoff between these two designs?", now - i),
            )
        conn.commit()
    finally:
        conn.close()

    old_db = os.environ.get("ROUTING_METRICS_DB")
    os.environ["ROUTING_METRICS_DB"] = str(tmp)
    try:
        classify = _load_classify()
        conn = sqlite3.connect(str(tmp))
        try:
            checked, spinning = _session_candidates(conn, time.time(), classify)
            rates = _high_escalation(conn, time.time())
            still = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='messages'"
            ).fetchone()
        finally:
            conn.close()
    finally:
        if old_db is None:
            os.environ.pop("ROUTING_METRICS_DB", None)
        else:
            os.environ["ROUTING_METRICS_DB"] = old_db
    sids = {s["session_id"] for s in spinning}
    if "spin-1" not in sids:
        _fail("expected spin-1 to be flagged")
    else:
        print("PASS spin-1 flagged")
    if "fast-1" in sids:
        _fail("fast-1 false positive")
    else:
        print("PASS fast-1 not flagged")
    if "stale-1" in sids:
        _fail("stale-1 false positive (last_seen > 2h)")
    else:
        print("PASS stale-1 not flagged")
    if rates:
        _fail("low escalation_rate should not trip")
    else:
        print("PASS low escalation ignored")
    if checked < 2:
        _fail(f"checked_sessions too low: {checked}")
    else:
        print(f"PASS checked_sessions={checked}")
    if still is None:
        _fail("injected session_id dropped messages table")
    else:
        print("PASS parameterized SQL (injection session_id did not drop table)")
    evil_safe = _safe_sid(evil)
    if evil_safe in sids:
        print(f"PASS injection session sanitized and classified as spinning sid={evil_safe}")
    elif "spin-1" in sids:
        print("PASS injection session_id did not break query")
    else:
        _fail("injection session_id broke candidate query")

    # high escalation must trip
    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute(
            "INSERT INTO routing_metrics (ts, metric, value_json, source) VALUES (?,?,?,?)",
            (
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "outcome_signals",
                json.dumps({"escalation_rate": 0.91}),
                "test",
            ),
        )
        conn.commit()
        hi = _high_escalation(conn, time.time())
    finally:
        conn.close()
    if not hi or max(hi) <= 0.3:
        _fail("high escalation_rate should trip")
    else:
        print(f"PASS high escalation detected rate={max(hi):.2f}")

    # missing tables must not raise
    empty = Path(tempfile.mkdtemp(prefix="np-empty-")) / "empty.db"
    sqlite3.connect(str(empty)).close()
    try:
        conn = sqlite3.connect(str(empty))
        try:
            n, sp = _session_candidates(conn, time.time(), classify)
            er = _high_escalation(conn, time.time())
        finally:
            conn.close()
        if n != 0 or sp or er:
            _fail("empty db should yield zero candidates")
        else:
            print("PASS missing tables fail-open")
    except Exception as exc:  # health: allow BLE001 -- fail-open boundary
        _fail(f"missing tables raised {type(exc).__name__}")
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="No-progress / spiral detector")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        try:
            return self_test()
        except Exception as exc:  # health: allow BLE001 -- fail-open boundary
            print(f"self-test ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    try:
        run_check()
        return 0
    except Exception as exc:  # health: allow BLE001 -- fail-open boundary
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
