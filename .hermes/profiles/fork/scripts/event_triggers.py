#!/usr/bin/env python3
"""ZooKeeper-style watch + Einstein-McDaniel event-triggered cron dispatch.

Reads jobs.json and evaluates trigger conditions (file_exists, file_fresh,
db_count). When a condition is met and cooldown has elapsed, logs that the
named job should run next cycle. Does not execute jobs.

Theory:
  Hunt et al. 2010 (ZooKeeper watches): one-shot fire, then re-register.
  Einstein & McDaniel 1990: event-based prospective memory (cue -> action).
"""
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

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

JOBS_JSON = _hermes_root / "cron" / "jobs.json"
CACHE_DIR = _hermes_root / "cache"
STATE_PATH = CACHE_DIR / "event-trigger-state.json"
RULES_PATH = CACHE_DIR / "event-trigger-rules.json"
LIFECYCLE_DB = _hermes_root / "memory-facts" / "lifecycle.db"
SHARED_EXEC_DB = Path.home() / ".hermes" / "cron" / "executions.db"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now_utc()).isoformat()


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def default_triggers() -> list[dict]:
    return [
        {
            "name": "jobs-json-present",
            "condition_type": "file_exists",
            "condition_path": str(JOBS_JSON),
            "threshold": 1,
            "job_name_to_fire": "event-triggers",
            "cooldown_minutes": 60,
        },
        {
            "name": "lifecycle-facts-ready",
            "condition_type": "db_count",
            "condition_path": str(LIFECYCLE_DB),
            "table": "fact_lifecycle",
            "threshold": 1,
            "job_name_to_fire": "associative-memory-index-rebuild",
            "cooldown_minutes": 240,
        },
        {
            "name": "jobs-json-fresh",
            "condition_type": "file_fresh",
            "condition_path": str(JOBS_JSON),
            "threshold": 15,
            "job_name_to_fire": "event-triggers",
            "cooldown_minutes": 15,
        },
    ]


def load_jobs(path: Path | None = None) -> tuple[list, str | None]:
    """Load jobs.json. Missing/malformed → ([], error) with no exception."""
    p = path or JOBS_JSON
    if not p.exists():
        msg = f"jobs.json missing: {p}"
        print(f"ERROR: {msg}", file=sys.stderr)
        return [], msg
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        msg = f"jobs.json malformed: {p}: {exc}"
        print(f"ERROR: {msg}", file=sys.stderr)
        return [], msg
    jobs = raw.get("jobs") if isinstance(raw, dict) else None
    if not isinstance(jobs, list):
        msg = f"jobs.json malformed (no jobs list): {p}"
        print(f"ERROR: {msg}", file=sys.stderr)
        return [], msg
    return jobs, None


def load_triggers() -> list[dict]:
    if RULES_PATH.exists():
        try:
            raw = json.loads(RULES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw = raw.get("triggers") or raw.get("rules") or []
            if isinstance(raw, list) and raw:
                return raw
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass
    return default_triggers()


def load_state(path: Path | None = None) -> dict:
    p = path or STATE_PATH
    if not p.exists():
        return {"last_fired": {}, "triggers_checked": 0, "triggers_fired": []}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            return {"last_fired": {}, "triggers_checked": 0, "triggers_fired": []}
        obj.setdefault("last_fired", {})
        return obj
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {"last_fired": {}, "triggers_checked": 0, "triggers_fired": []}


def _safe_int(v, default=0) -> int:
    try:
        n = int(v)
        if n < 0:
            return 0
        return n
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_ts(s) -> datetime | None:
    if not s:
        return None
    try:
        t = str(s).replace("Z", "+00:00")
        dt = datetime.fromisoformat(t)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def cooldown_elapsed(state: dict, name: str, cooldown_minutes: int, now: datetime | None = None) -> bool:
    now = now or _now_utc()
    last = _parse_ts((state.get("last_fired") or {}).get(name))
    if last is None:
        return True
    elapsed = (now - last).total_seconds() / 60.0
    return elapsed >= float(max(_safe_int(cooldown_minutes, 0), 0))


def eval_file_exists(path: Path) -> bool:
    return path.exists()


def eval_file_fresh(path: Path, minutes: float) -> bool:
    if not path.exists():
        return False
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return False
    age_min = (_now_utc() - mtime).total_seconds() / 60.0
    return age_min <= float(minutes)


def eval_db_count(db_path: Path, table: str, threshold: int, query: str | None = None) -> bool:
    if not db_path.exists():
        return False
    ident = re.sub(r"[^A-Za-z0-9_]", "", table or "")
    if not ident:
        return False
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        if query:
            q = query.strip()
            upper = q.upper()
            if not upper.startswith("SELECT"):
                return False
            if ";" in q or "--" in q or "\n" in q:
                return False
            row = conn.execute(q).fetchone()
        else:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if ident not in tables:
                return False
            row = conn.execute('SELECT COUNT(*) FROM "%s"' % ident.replace('"', '""')).fetchone()
        n = _safe_int(row[0] if row else 0, 0)
        return n >= int(threshold)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def condition_met(rule: dict) -> bool:
    ctype = str(rule.get("condition_type") or "").strip()
    path = Path(str(rule.get("condition_path") or rule.get("path") or ""))
    threshold = _safe_int(rule.get("threshold"), 0)
    if ctype == "file_exists":
        return eval_file_exists(path)
    if ctype == "file_fresh":
        return eval_file_fresh(path, threshold if threshold else 1)
    if ctype == "db_count":
        table = str(rule.get("table") or rule.get("condition_table") or "")
        query = rule.get("query") or rule.get("condition_query")
        query = str(query) if query else None
        return eval_db_count(path, table, threshold, query)
    return False


def check_triggers(
    triggers: list[dict] | None = None,
    state: dict | None = None,
    state_path: Path | None = None,
) -> dict:
    triggers = triggers if triggers is not None else load_triggers()
    state = state if state is not None else load_state(state_path)
    last_fired = dict(state.get("last_fired") or {})
    fired: list[dict] = []
    checked = 0
    now = _now_utc()
    for rule in triggers:
        if not isinstance(rule, dict):
            continue
        checked += 1
        name = str(rule.get("name") or "unnamed")
        job = str(rule.get("job_name_to_fire") or "")
        cooldown = _safe_int(rule.get("cooldown_minutes"), 0)
        met = condition_met(rule)
        ready = cooldown_elapsed({"last_fired": last_fired}, name, cooldown, now=now)
        if met and ready:
            last_fired[name] = _iso(now)
            fired.append(
                {
                    "trigger": name,
                    "job_name_to_fire": job,
                    "reason": "condition_met_and_cooldown_elapsed",
                    "condition_type": rule.get("condition_type"),
                }
            )
            print(
                "event-trigger FIRE next-cycle job=%s trigger=%s" % (job, name),
                file=sys.stderr,
            )
    out = {
        "triggers_checked": checked,
        "triggers_fired": fired,
        "ts": _iso(now),
        "last_fired": last_fired,
        "should_run": [f["job_name_to_fire"] for f in fired if f.get("job_name_to_fire")],
    }
    dest = state_path or STATE_PATH
    _atomic_write_json(dest, out)
    return out


def _self_test() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="event-trig-"))
    state_path = tmp / "event-trigger-state.json"
    marker = tmp / "marker.txt"
    marker.write_text("ok", encoding="utf-8")
    db_path = tmp / "synth.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (name) VALUES ('a'), ('b'), ('c')")
    conn.commit()
    conn.close()

    rules = [
        {
            "name": "file-exists-fires",
            "condition_type": "file_exists",
            "condition_path": str(marker),
            "threshold": 1,
            "job_name_to_fire": "job-exists",
            "cooldown_minutes": 0,
        },
        {
            "name": "db-count-fires",
            "condition_type": "db_count",
            "condition_path": str(db_path),
            "table": "items",
            "threshold": 3,
            "job_name_to_fire": "job-db",
            "cooldown_minutes": 0,
        },
        {
            "name": "db-count-below",
            "condition_type": "db_count",
            "condition_path": str(db_path),
            "table": "items",
            "threshold": 99,
            "job_name_to_fire": "job-db-skip",
            "cooldown_minutes": 0,
        },
        {
            "name": "missing-file",
            "condition_type": "file_exists",
            "condition_path": str(tmp / "nope"),
            "threshold": 1,
            "job_name_to_fire": "job-missing",
            "cooldown_minutes": 0,
        },
    ]
    result = check_triggers(rules, state={"last_fired": {}}, state_path=state_path)
    assert state_path.exists(), "state file not written"
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    assert loaded["triggers_checked"] == 4, loaded
    names = {f["trigger"] for f in loaded["triggers_fired"]}
    assert "file-exists-fires" in names, loaded
    assert "db-count-fires" in names, loaded
    assert "db-count-below" not in names, loaded
    assert "missing-file" not in names, loaded
    assert "job-exists" in loaded["should_run"]
    assert "job-db" in loaded["should_run"]
    assert result["triggers_checked"] == 4
    jobs_ok, err_ok = load_jobs(tmp / "no-jobs.json")
    assert jobs_ok == [] and err_ok
    bad_jobs = tmp / "jobs.json"
    bad_jobs.write_text("{not json", encoding="utf-8")
    jobs_bad, err_bad = load_jobs(bad_jobs)
    assert jobs_bad == [] and err_bad
    good_jobs = tmp / "jobs-good.json"
    good_jobs.write_text(json.dumps({"jobs": [{"name": "x"}]}), encoding="utf-8")
    jobs_g, err_g = load_jobs(good_jobs)
    assert err_g is None and jobs_g[0]["name"] == "x"
    # cooldown: immediate re-check with long cooldown should not re-fire
    rules[0]["cooldown_minutes"] = 10_000
    rules[1]["cooldown_minutes"] = 10_000
    second = check_triggers(rules, state=loaded, state_path=state_path)
    fired2 = {f["trigger"] for f in second["triggers_fired"]}
    assert "file-exists-fires" not in fired2, second
    print(json.dumps({"ok": True, "triggers_fired": loaded["triggers_fired"]}, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Event-triggered cron watch (log-only)")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    _, jobs_err = load_jobs()
    result = check_triggers()
    if jobs_err:
        result["jobs_error"] = jobs_err
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
