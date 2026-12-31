#!/usr/bin/env python3
"""ORCA: online sliding-window conformal calibration coverage monitor (Vovk 2005).

Reads calibration-log.jsonl, estimates empirical coverage of predicted_confidence
against an adaptive threshold over a rolling window, and recalibrates the
threshold when coverage drifts from the nominal 1-alpha guarantee.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

WINDOW = 500
ALPHA = 0.10
NOMINAL = 1.0 - ALPHA  # 0.90
OVER_MARGIN = 0.05
INIT_THRESHOLD = 0.5
DOWN_STEP = 0.02
UP_STEP = 0.01
THRESH_LO = 0.1
THRESH_HI = 0.9
MIN_ALARM_N = 50  # suppress UNDER/OVER until enough signal (precondition gate)


def _hermes_root() -> Path:
    """Resolve hermes base from HERMES_HOME or ~/.hermes.

    Cron may set HERMES_HOME to either ~/.hermes or ~/.hermes/profiles/fork.
    Always walk up to the .hermes directory so CAL_LOG lands on
    profiles/fork/cache/ regardless of which form is used.
    """
    env = os.environ.get("HERMES_HOME", "").strip()
    p = Path(env).expanduser() if env else Path.home() / ".hermes"  # health: allow HX001 -- must resolve at call time; this is the .hermes root by design
    if p.name != ".hermes" and p.parent.name == "profiles":
        p = p.parent.parent
    return p


def _paths():
    root = _hermes_root()
    cal = root / "profiles" / "fork" / "cache" / "calibration-log.jsonl"
    state = root / "profiles" / "fork" / "cache" / "online-calibration-state.json"
    return cal, state


CAL_LOG, STATE_PATH = _paths()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clamp(x: float, lo: float = THRESH_LO, hi: float = THRESH_HI) -> float:
    if not math.isfinite(x):
        return INIT_THRESHOLD
    return max(lo, min(hi, float(x)))


def _safe_float(x):
    try:
        v = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(v):
        return None
    return min(1.0, max(0.0, v))


def _atomic_write_json(dest: Path, data: dict) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(dest))


def _tail_lines(path: Path, n: int) -> list:
    """Read the last n lines by seeking from EOF. Missing/empty -> []."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0 or n <= 0:
        return []
    block = 8192
    data = b""
    try:
        with open(path, "rb") as f:
            pos = size
            # need at least n newlines; extra one covers a trailing partial line
            needed = n + 1
            while pos > 0 and data.count(b"\n") < needed:
                step = min(block, pos)
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
                if pos == 0:
                    break
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    return lines[-n:]


def _parse_entries(lines) -> list:
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        conf = _safe_float(row.get("predicted_confidence"))
        if conf is None:
            continue
        out.append(row)
    return out


def _load_state(path: Path) -> dict:
    default = {
        "adaptive_threshold": INIT_THRESHOLD,
        "last_coverage": None,
        "last_ts": None,
        "alarm": None,
        "window_size": WINDOW,
        "n_entries_seen": 0,
    }
    if not path.exists():
        return dict(default)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return dict(default)
    if not isinstance(raw, dict):
        return dict(default)
    thr = _safe_float(raw.get("adaptive_threshold"))
    default["adaptive_threshold"] = _clamp(thr if thr is not None else INIT_THRESHOLD)
    cov = raw.get("last_coverage")
    if cov is not None:
        cf = _safe_float(cov)
        default["last_coverage"] = cf
    default["last_ts"] = raw.get("last_ts")
    default["alarm"] = raw.get("alarm")
    try:
        n = int(raw.get("n_entries_seen") or 0)
        if n < 0 or n > 10**12:
            n = 0
        default["n_entries_seen"] = n
    except (TypeError, ValueError, OverflowError):
        default["n_entries_seen"] = 0
    return default


def _coverage(entries, threshold: float):
    n = 0
    hits = 0
    for row in entries:
        conf = _safe_float(row.get("predicted_confidence"))
        if conf is None:
            continue
        n += 1
        if conf >= threshold:
            hits += 1
    if n == 0:
        return None, 0
    return hits / float(n), n


def _adapt(coverage, threshold: float, n: int):
    """Return (new_threshold, alarm)."""
    if coverage is None or n < MIN_ALARM_N:
        return threshold, "WARN" if n == 0 or coverage is None else None
    if coverage < NOMINAL:
        return _clamp(threshold - DOWN_STEP), "UNDER_COVERAGE"
    if coverage > NOMINAL + OVER_MARGIN:
        return _clamp(threshold + UP_STEP), "OVER_COVERAGE"
    return threshold, None


def _window_digest(entries) -> str:
    h = hashlib.sha256()
    for row in entries:
        ts = str(row.get("ts", ""))
        conf = str(row.get("predicted_confidence", ""))
        h.update((ts + "\n" + conf + "\n").encode("utf-8"))
    return h.hexdigest()[:16]


def run(cal_log: Path, state_path: Path, update: bool = True) -> dict:
    state = _load_state(state_path)
    threshold = float(state["adaptive_threshold"])
    lines = _tail_lines(cal_log, WINDOW)
    entries = _parse_entries(lines)
    # keep only last WINDOW parsed entries (deque documents the sliding window)
    window = list(deque(entries, maxlen=WINDOW))
    coverage, n = _coverage(window, threshold)
    last_ts = None
    if window:
        last_ts = window[-1].get("ts") or _now_iso()
    else:
        last_ts = _now_iso()

    if not update:
        return {
            "adaptive_threshold": threshold,
            "last_coverage": coverage,
            "last_ts": state.get("last_ts") or last_ts,
            "alarm": state.get("alarm"),
            "window_size": WINDOW,
            "n_entries_seen": n if n else int(state.get("n_entries_seen") or 0),
            "status_only": True,
            "state_exists": state_path.exists(),
        }

    new_thr, alarm = _adapt(coverage, threshold, n)
    out = {
        "adaptive_threshold": new_thr,
        "last_coverage": coverage,
        "last_ts": last_ts,
        "alarm": alarm,
        "window_size": WINDOW,
        "n_entries_seen": n,
    }
    _atomic_write_json(state_path, out)
    out["window_digest"] = _window_digest(window)
    out["prior_threshold"] = threshold
    return out


def _print_summary(result: dict) -> None:
    cov = result.get("last_coverage")
    cov_s = "n/a" if cov is None else f"{cov:.4f}"
    alarm = result.get("alarm")
    print("ORCA sliding-window conformal coverage monitor")
    print(f"  n_entries_seen={result.get('n_entries_seen')}")
    print(f"  window_size={result.get('window_size')}")
    print(f"  coverage={cov_s}  nominal={NOMINAL:.2f}")
    print(f"  adaptive_threshold={result.get('adaptive_threshold')}")
    if "prior_threshold" in result:
        print(f"  prior_threshold={result.get('prior_threshold')}")
    print(f"  alarm={alarm}")
    print(f"  last_ts={result.get('last_ts')}")
    if result.get("status_only"):
        print("  mode=status (no update)")
        if not result.get("state_exists"):
            print("  WARN: state file missing")


def _write_synth(path: Path, confidences) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for i, c in enumerate(confidences):
        rec = {
            "ts": f"2026-01-01T00:00:{i % 60:02d}.{i:06d}Z",
            "query_hash": hashlib.sha256(str(i).encode()).hexdigest()[:16],
            "predicted_confidence": c,
            "scope": "ue_blackbox",
        }
        lines.append(json.dumps(rec))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def self_test() -> int:
    errors = []
    scratch = Path(tempfile.mkdtemp(prefix="orca-selftest-"))
    cal = scratch / "calibration-log.jsonl"
    st = scratch / "online-calibration-state.json"

    def check(cond, msg):
        if not cond:
            errors.append(msg)

    # 1) UNDER_COVERAGE: 80% of 500 above 0.5
    confs = [0.7] * 400 + [0.3] * 100
    _write_synth(cal, confs)
    if st.exists():
        st.unlink()
    r = run(cal, st, update=True)
    check(r["alarm"] == "UNDER_COVERAGE", f"expected UNDER_COVERAGE got {r['alarm']}")
    check(abs((r["last_coverage"] or -1) - 0.80) < 1e-9, f"coverage {r['last_coverage']} != 0.80")
    check(abs(r["adaptive_threshold"] - (INIT_THRESHOLD - DOWN_STEP)) < 1e-9,
          f"threshold not stepped down: {r['adaptive_threshold']}")
    check(r["n_entries_seen"] == 500, f"n={r['n_entries_seen']}")

    # 2) OVER_COVERAGE from fresh 0.5: 98% above
    confs = [0.7] * 490 + [0.3] * 10
    _write_synth(cal, confs)
    if st.exists():
        st.unlink()
    r = run(cal, st, update=True)
    check(r["alarm"] == "OVER_COVERAGE", f"expected OVER_COVERAGE got {r['alarm']}")
    check(abs((r["last_coverage"] or -1) - 0.98) < 1e-9, f"coverage {r['last_coverage']} != 0.98")
    check(abs(r["adaptive_threshold"] - (INIT_THRESHOLD + UP_STEP)) < 1e-9,
          f"threshold not stepped up: {r['adaptive_threshold']}")

    # 3) nominal band: exactly 90% — no alarm, threshold unchanged
    confs = [0.7] * 450 + [0.3] * 50
    _write_synth(cal, confs)
    if st.exists():
        st.unlink()
    r = run(cal, st, update=True)
    check(r["alarm"] is None, f"expected no alarm at 0.90 got {r['alarm']}")
    check(abs((r["last_coverage"] or -1) - 0.90) < 1e-9, f"coverage {r['last_coverage']} != 0.90")
    check(abs(r["adaptive_threshold"] - INIT_THRESHOLD) < 1e-9,
          f"threshold moved on nominal: {r['adaptive_threshold']}")

    # 4) empty log → WARN, no crash, state written
    cal.write_text("", encoding="utf-8")
    if st.exists():
        st.unlink()
    r = run(cal, st, update=True)
    check(r["alarm"] == "WARN", f"empty log alarm={r['alarm']}")
    check(r["n_entries_seen"] == 0, f"empty n={r['n_entries_seen']}")
    check(st.exists(), "state not written on empty log")

    # 5) missing log → WARN
    missing = scratch / "no-such.jsonl"
    r = run(missing, st, update=True)
    check(r["alarm"] == "WARN", f"missing log alarm={r['alarm']}")

    # 6) malformed JSON skipped
    cal.write_text("{not json\n" + json.dumps({
        "ts": "t", "query_hash": "x", "predicted_confidence": 0.9, "scope": "ue_blackbox"
    }) + "\n", encoding="utf-8")
    if st.exists():
        st.unlink()
    r = run(cal, st, update=True)
    check(r["n_entries_seen"] == 1, f"malformed skip n={r['n_entries_seen']}")

    # 7) clamp down at 0.1
    confs = [0.01] * 500
    _write_synth(cal, confs)
    _atomic_write_json(st, {
        "adaptive_threshold": 0.11,
        "last_coverage": None,
        "last_ts": None,
        "alarm": None,
        "window_size": WINDOW,
        "n_entries_seen": 0,
    })
    r = run(cal, st, update=True)
    check(r["alarm"] == "UNDER_COVERAGE", f"clamp-down alarm={r['alarm']}")
    check(abs(r["adaptive_threshold"] - THRESH_LO) < 1e-9,
          f"not clamped to 0.1: {r['adaptive_threshold']}")

    # 8) --status does not rewrite threshold
    before = json.loads(st.read_text(encoding="utf-8"))
    r = run(cal, st, update=False)
    after = json.loads(st.read_text(encoding="utf-8"))
    check(before == after, "status mutated state")
    check(r.get("status_only") is True, "status_only missing")

    # 9) inf / nan skipped
    cal.write_text(
        json.dumps({"ts": "t", "predicted_confidence": 1e309, "scope": "x"}) + "\n"
        + json.dumps({"ts": "t", "predicted_confidence": 0.8, "scope": "x"}) + "\n",
        encoding="utf-8",
    )
    if st.exists():
        st.unlink()
    r = run(cal, st, update=True)
    check(r["n_entries_seen"] == 1, f"inf not skipped n={r['n_entries_seen']}")

    # cleanup (stdlib only)
    for p in (cal, st, st.with_name(st.name + ".tmp")):
        try:
            p.unlink()
        except OSError:
            pass
    try:
        scratch.rmdir()
    except OSError:
        pass

    if errors:
        print("SELF-TEST FAIL")
        for e in errors:
            print("  -", e)
        return 1
    print("SELF-TEST PASS")
    print(f"  cases=9  WINDOW={WINDOW} ALPHA={ALPHA} NOMINAL={NOMINAL}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ORCA sliding-window conformal coverage monitor")
    parser.add_argument("--self-test", action="store_true", help="run synthetic coverage assertions")
    parser.add_argument("--status", action="store_true", help="print state without updating")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    cal_log, state_path = _paths()
    try:
        result = run(cal_log, state_path, update=not args.status)
    except Exception as e:  # health: allow BLE001 -- top-level main guard; prints and exits
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    _print_summary(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
