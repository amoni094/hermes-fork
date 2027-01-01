#!/usr/bin/env python3
"""Laptop cron governor: daily run budgets, battery, load and measured WCET.

Single-user Fedora laptop. Fail-open everywhere.
  [--run]  publish cache/governor-suppressed.json and laptop-cron-policy.json
  --check SCRIPT   legacy wrapper check for battery/load only (0 = run, 75 = skip)
  --self-test

Policy (Liu-Layland C_i = p95 from cron-measured-utilisation.json):
  AC + load1 <= nproc:        no skip
  AC + load1 > nproc:         skip jobs with p95 > 60s
  AC + load1 > 2*nproc:       skip jobs with p95 > 20s
  battery capacity >= 50:     skip p95 > 60s
  battery 20-50:              skip p95 > 20s
  battery 10-20:              skip p95 > 8s
  battery < 10:               skip all except never_skip
Unknown C_i => run (fail-open). Missing sysfs => run.
An optional non-negative max_daily_runs takes precedence over battery/load.
The governor publishes recommendations; it does not rewrite jobs.json.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

SKIP_EXIT = 75
NEVER_SKIP = frozenset({
    "laptop-cron-governor.py",
    "cron-measured-wcet.py",
    "cron-admission-control.py",
    "hermes-platform-watchdog.py",
    "cron-sandbox-wrapper.sh",
    "cron-sandbox-runner.py",
})


def _hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME", "").strip()
    p = Path(env) if env else Path.home() / ".hermes"
    if p.name != ".hermes" and p.parent.name == "profiles":
        return p.parent.parent
    return p


def _profile_name() -> str:
    profile = os.environ.get("HERMES_PROFILE", "").strip()
    if profile:
        return profile
    raw = os.environ.get("HERMES_HOME", "").strip()
    if raw:
        p = Path(raw)
        if p.parent.name == "profiles":
            return p.name
    if (_hermes_home() / "profiles" / "fork").exists():
        return "fork"
    return ""


def _hermes_root() -> Path:
    base = _hermes_home()
    profile = _profile_name()
    return (base / "profiles" / profile) if profile else base


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _replace_json(path: Path, obj: dict) -> None:
    """Replace a cache file while holding its sibling .lock."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    with lock.open("a", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        _replace_json(path, obj)


def _read_sysfs(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_power(sys_root: Path | None = None) -> dict:
    root = sys_root or Path("/sys/class/power_supply")
    bat_status = None
    capacity = None
    ac_online = None
    if not root.exists():
        return {
            "on_battery": None,
            "capacity": None,
            "ac_online": None,
            "bat_status": None,
            "reason": "no_sysfs",
        }
    for child in sorted(root.iterdir()):
        typ = (_read_sysfs(child / "type") or "").lower()
        if typ == "battery":
            bat_status = _read_sysfs(child / "status")
            cap_raw = _read_sysfs(child / "capacity")
            try:
                capacity = int(cap_raw) if cap_raw is not None else None
            except ValueError:
                capacity = None
        elif typ in ("mains", "line"):
            online = _read_sysfs(child / "online")
            if online is not None:
                ac_online = online == "1"
    on_battery = None
    if ac_online is True:
        on_battery = False
    elif ac_online is False:
        on_battery = True
    elif bat_status:
        on_battery = bat_status.lower() not in ("charging", "full", "not charging")
        if bat_status.lower() == "discharging":
            on_battery = True
    return {
        "on_battery": on_battery,
        "capacity": capacity,
        "ac_online": ac_online,
        "bat_status": bat_status,
        "reason": None,
    }


def read_load(proc_loadavg: Path | None = None, cpuinfo: Path | None = None) -> dict:
    nproc = 1
    try:
        text = (cpuinfo or Path("/proc/cpuinfo")).read_text(encoding="utf-8")
        n = text.count("processor")
        if n > 0:
            nproc = n
    except OSError:
        nproc = os.cpu_count() or 1
    load1 = None
    try:
        parts = (proc_loadavg or Path("/proc/loadavg")).read_text(encoding="utf-8").split()
        load1 = float(parts[0])
    except (OSError, ValueError, IndexError):
        load1 = None
    return {"load1": load1, "nproc": nproc}


def max_job_seconds(power: dict, load: dict) -> float | None:
    """None means no skip. 0 means skip all except never_skip."""
    cap = power.get("capacity")
    on_bat = power.get("on_battery")
    load1 = load.get("load1")
    nproc = max(int(load.get("nproc") or 1), 1)

    limit = None  # no skip
    if on_bat is True:
        if cap is None:
            limit = 60.0
        elif cap < 10:
            limit = 0.0
        elif cap < 20:
            limit = 8.0
        elif cap < 50:
            limit = 20.0
        else:
            limit = 60.0
    if load1 is not None:
        if load1 > 2 * nproc:
            cand = 20.0
            limit = cand if limit is None else min(limit, cand)
        elif load1 > nproc:
            cand = 60.0
            limit = cand if limit is None else min(limit, cand)
    return limit


def load_wcet(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    by_base = data.get("by_basename") if isinstance(data, dict) else None
    if isinstance(by_base, dict):
        out = {}
        for k, v in by_base.items():
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        return out
    return {}


def decide_skip(script: str, limit: float | None, wcet: dict) -> tuple[bool, str]:
    base = Path(script).name
    if not base:
        return False, "empty_script"
    if base in NEVER_SKIP:
        return False, "never_skip"
    if limit is None:
        return False, "no_limit"
    p95 = wcet.get(base)
    if limit == 0.0:
        return True, "battery_critical"
    if p95 is None:
        return False, "unknown_C_fail_open"
    if p95 > limit:
        return True, "p95_gt_limit"
    return False, "under_limit"


# Limit battery/load recommendations to the existing list of deferrable monitors.
DEFERABLE = frozenset({
    "prompt-cache-hit-monitor.py",
    "compression-quality-monitor.py",
    "cron-missed-runs-monitor.py",
    "tool-output-loss-monitor.py",
    "iteration-budget-efficiency.py",
    "session-hygiene-dashboard.py",
    "skill-routing-accuracy.py",
    "reasoning-effort-calibration.py",
    "circadian-skill-prewarm.py",
    "conformal-martingale-calibration.py",
    "skill-latency-collector.py",
    "turn-behavior-collector.py",
    "skill-info-cost.py",
    "skill-compliance-covariance.py",
    "llm-autoscaler.py",
    "memory-bottleneck-monitor.py",
})


def _count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _read_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return data


def _budget_gates(path: Path, jobs: dict, today: str) -> dict:
    """Read producer-owned run counts and record each over-budget evaluation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    with lock.open("a", encoding="utf-8") as lf:
        # Lock the full read/modify/write, not just the rename. Run-count writers
        # must use the same lock so our skip updates don't replace newer counts.
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            ledger = _read_object(path)
        except FileNotFoundError:
            ledger = {}
        if ledger.get("date") != today:
            ledger.update(date=today, runs={}, skipped={})
        runs = ledger.setdefault("runs", {})
        skipped = ledger.setdefault("skipped", {})
        if not isinstance(runs, dict) or not isinstance(skipped, dict):
            raise ValueError("cron-run-ledger.json: runs and skipped must be objects")

        reasons = {}
        for jid, job in jobs.items():
            cap = job.get("max_daily_runs")
            if type(cap) is not int or cap < 0 or _count(runs.get(jid)) < cap:
                continue
            reasons[jid] = "budget_exceeded"
            entry = skipped.get(jid)
            entry = dict(entry) if isinstance(entry, dict) else {}
            entry.update(reason="budget_exceeded", count=_count(entry.get("count")) + 1)
            skipped[jid] = entry

        _replace_json(path, ledger)
    return reasons


def apply_job_gates(root: Path, power: dict, load: dict, wcet: dict) -> dict:
    """Publish job ID suppressions without changing the cron job store."""
    errors = []
    jobs = {}
    try:
        records = _read_object(root / "cron" / "jobs.json").get("jobs")
        if not isinstance(records, list):
            raise ValueError("jobs.json: jobs must be a list")
        jobs = {
            job["id"]: job for job in records
            if isinstance(job, dict) and isinstance(job.get("id"), str)
            and job["id"] and job.get("enabled") is not False
        }
    except (OSError, ValueError) as exc:
        errors.append(str(exc))

    cache = root / "cache"
    now = datetime.now().astimezone()
    try:
        reasons = _budget_gates(cache / "cron-run-ledger.json", jobs, now.date().isoformat())
    except (OSError, ValueError) as exc:
        reasons = {}
        errors.append(str(exc))

    battery_limit = max_job_seconds(power, {})
    load_limit = max_job_seconds({}, load)
    for jid, job in jobs.items():
        if jid in reasons:
            continue
        script = str(job.get("script") or "")
        if Path(script).name not in DEFERABLE:
            continue
        if decide_skip(script, battery_limit, wcet)[0]:
            reasons[jid] = "battery_low"
        elif decide_skip(script, load_limit, wcet)[0]:
            reasons[jid] = "load_high"

    result = {"ts": now.isoformat(), "suppressed": sorted(reasons), "reasons": reasons}
    _atomic_write(cache / "governor-suppressed.json", result)
    return {**result, "error": "; ".join(errors) or None}


def build_policy(power: dict, load: dict, wcet: dict) -> dict:
    limit = max_job_seconds(power, load)
    skip = limit == 0.0
    if limit is None:
        reason = "no_limit"
    elif skip:
        reason = "battery_critical"
    else:
        reason = "limited"
    return {
        "ts": _now(),
        "status": "ok",
        "skip": skip,
        "reason": reason,
        "on_battery": power.get("on_battery"),
        "capacity": power.get("capacity"),
        "ac_online": power.get("ac_online"),
        "bat_status": power.get("bat_status"),
        "load1": load.get("load1"),
        "nproc": load.get("nproc"),
        "max_job_seconds": limit,
        "n_wcet": len(wcet),
        "never_skip": sorted(NEVER_SKIP),
        "theory": "Liu-Layland C_i + laptop energy/load governor",
    }


def run(root: Path | None = None) -> dict:
    root = root or _hermes_root()
    power = read_power()
    load = read_load()
    wcet = load_wcet(root / "cache" / "cron-measured-utilisation.json")
    policy = build_policy(power, load, wcet)
    policy["gates"] = apply_job_gates(root, power, load, wcet)
    _atomic_write(root / "cache" / "laptop-cron-policy.json", policy)
    return policy


def check_script(script: str, root: Path | None = None) -> int:
    """0 = run, 75 = skip. Never raises to caller."""
    try:
        root = root or _hermes_root()
        power = read_power()
        load = read_load()
        wcet = load_wcet(root / "cache" / "cron-measured-utilisation.json")
        limit = max_job_seconds(power, load)
        skip, reason = decide_skip(script, limit, wcet)
        rec = {
            "ts": _now(),
            "script": script,
            "basename": Path(script).name,
            "skip": skip,
            "reason": reason,
            "max_job_seconds": limit,
            "p95_s": wcet.get(Path(script).name),
            "on_battery": power.get("on_battery"),
            "capacity": power.get("capacity"),
            "load1": load.get("load1"),
        }
        if skip:
            logp = root / "cache" / "laptop-cron-skips.jsonl"
            try:
                logp.parent.mkdir(parents=True, exist_ok=True)
                with open(str(logp), "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")
            except OSError:
                pass
            print(json.dumps(rec))
            return SKIP_EXIT
        return 0
    except Exception:
        return 0


def _self_test() -> int:
    os.environ["HERMES_HOME"] = str(Path.home() / ".hermes" / "profiles" / "fork")
    os.environ.pop("HERMES_PROFILE", None)
    assert _hermes_home() == Path.home() / ".hermes", _hermes_home()

    skip, reason = decide_skip("/x/laptop-cron-governor.py", 0.0, {})
    assert skip is False and reason == "never_skip"
    skip, reason = decide_skip("/x/heavy.py", None, {"heavy.py": 999})
    assert skip is False and reason == "no_limit"
    skip, reason = decide_skip("/x/heavy.py", 20.0, {})
    assert skip is False and reason == "unknown_C_fail_open"
    skip, reason = decide_skip("/x/heavy.py", 20.0, {"heavy.py": 40.0})
    assert skip is True and reason == "p95_gt_limit"
    skip, reason = decide_skip("/x/light.py", 20.0, {"light.py": 4.0})
    assert skip is False and reason == "under_limit"
    skip, reason = decide_skip("/x/any.py", 0.0, {"any.py": 1.0})
    assert skip is True and reason == "battery_critical"

    lim = max_job_seconds(
        {"on_battery": False, "capacity": 90},
        {"load1": 0.2, "nproc": 8},
    )
    assert lim is None, lim
    lim = max_job_seconds(
        {"on_battery": True, "capacity": 15},
        {"load1": 0.2, "nproc": 8},
    )
    assert lim == 8.0, lim
    lim = max_job_seconds(
        {"on_battery": False, "capacity": 90},
        {"load1": 20.0, "nproc": 8},
    )
    assert lim == 20.0, lim

    from tempfile import TemporaryDirectory

    with TemporaryDirectory(prefix="lcg-") as temp_dir:
        root = Path(temp_dir)
        jobs_path = root / "cron" / "jobs.json"
        ledger_path = root / "cache" / "cron-run-ledger.json"
        output_path = root / "cache" / "governor-suppressed.json"
        jobs = {"jobs": [
            {"id": "over", "script": "/x/prompt-cache-hit-monitor.py", "max_daily_runs": 2},
            {"id": "under", "script": "/x/other.py", "max_daily_runs": 2},
        ]}
        today = datetime.now().astimezone().date().isoformat()
        runs = {"over": 2, "under": 1}
        _atomic_write(jobs_path, jobs)
        _atomic_write(ledger_path, {"date": today, "runs": runs, "producer_meta": "keep"})
        original_jobs = jobs_path.read_bytes()

        assert apply_job_gates(root, {}, {}, {})["error"] is None
        output = _read_object(output_path)
        assert output["suppressed"] == ["over"], output
        assert output["reasons"] == {"over": "budget_exceeded"}, output
        ledger = _read_object(ledger_path)
        assert ledger["runs"] == runs and ledger["producer_meta"] == "keep", ledger
        assert ledger["skipped"] == {"over": {"reason": "budget_exceeded", "count": 1}}, ledger
        assert jobs_path.read_bytes() == original_jobs

        wcet = {"prompt-cache-hit-monitor.py": 70}
        power = {"on_battery": True, "capacity": 5}
        load = {"nproc": 1, "load1": 3}
        assert apply_job_gates(root, power, load, wcet)["reasons"] == {"over": "budget_exceeded"}
        assert _read_object(ledger_path)["skipped"]["over"]["count"] == 2

        _atomic_write(ledger_path, {**ledger, "date": "2000-01-01"})
        assert apply_job_gates(root, power, {}, wcet)["reasons"] == {"over": "battery_low"}
        assert _read_object(ledger_path) == {
            "date": today, "runs": {}, "skipped": {}, "producer_meta": "keep",
        }
        assert apply_job_gates(root, {}, load, wcet)["reasons"] == {"over": "load_high"}
        assert apply_job_gates(root, {}, {}, wcet)["suppressed"] == []

    print(json.dumps({"status": "ok", "self_test": True}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Laptop battery/load and run-budget cron governor")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--check", metavar="SCRIPT", default="")
    args = ap.parse_args()
    if args.self_test:
        try:
            return _self_test()
        except Exception as exc:
            print(f"[laptop-cron-governor] --self-test FAIL: {exc}")
            return 1
    if args.check:
        return check_script(args.check)
    try:
        policy = run()
        print(json.dumps({
            k: policy.get(k)
            for k in (
                "status", "on_battery", "capacity", "ac_online",
                "load1", "nproc", "max_job_seconds", "n_wcet", "gates",
            )
        }, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
