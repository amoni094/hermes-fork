#!/usr/bin/env python3
"""cusum-gain-freeze.py — Liberzon: freeze PID gains after CUSUM.

If Page CUSUM alarms a mean shift, continuing to integrate with the old
gains is unsafe. Recommend freeze (no Ki update) until retune.

A CUSUM alarm with n_seen < MIN_N_SEEN, or with n_new==0 (no new PID
error/reward samples since the last CUSUM tick), is not a plant change —
the full-ring replay would otherwise freeze gains forever. Skip the
CUSUM-driven freeze in those cases; passivity/circle alarms still freeze Ki.

Usage:
  python3 cusum-gain-freeze.py --self-test
  python3 cusum-gain-freeze.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', 'fork')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base
CACHE = _hermes_root / 'cache'
OUT = CACHE / 'cusum-gain-freeze.json'
MIN_N_SEEN = 50  # same baseline window as loop-cusum-changepoint


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def decide(cusum_alarm: bool, passivity_alarm: bool, circle_alarm: bool,
           n_seen: int | None = None, n_new: int | None = None) -> dict:
    # Liberzon freeze is a response to a LIVE mean-shift in error/reward
    # feedback. If the PID ring is not producing new samples (n_new==0),
    # CUSUM would re-detect a historical crossing on every cron tick.
    # That is not a plant change — skip the CUSUM-driven freeze.
    cusum_live = bool(cusum_alarm)
    suppress = None
    if n_seen is not None and int(n_seen) < MIN_N_SEEN:
        cusum_live = False
        suppress = 'insufficient_samples'
    elif n_new is not None and int(n_new) <= 0:
        cusum_live = False
        suppress = 'no_new_samples'
    freeze = bool(cusum_live or passivity_alarm or circle_alarm)
    return {
        'cusum_alarm': cusum_live,
        'cusum_alarm_raw': bool(cusum_alarm),
        'passivity_alarm': passivity_alarm,
        'circle_alarm': circle_alarm,
        'freeze_ki': freeze,
        'freeze_kp': cusum_live,
        'recommendation': 'freeze_gains' if freeze else 'gains_live',
        'alarm': freeze,
        'suppress_reason': suppress,
        'suppressed_reason': suppress,
        'n_seen': n_seen,
        'n_new': n_new,
        'theorem': 'Liberzon optimal control: freeze integrator after detected plant change',
    }


def _load(name: str) -> dict:
    try:
        obj = json.loads((CACHE / name).read_text())
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _alarm(name: str) -> bool:
    return bool(_load(name).get('alarm'))


def run() -> dict:
    report = _load('loop-cusum-changepoint.json')
    prev = _load(OUT.name)
    n_seen = int(report.get('n') or 0)
    n_new_raw = report.get('n_new')
    n_new = int(n_new_raw) if n_new_raw is not None else None
    out = decide(
        bool(report.get('alarm')),
        _alarm('pid-passivity-index.json'),
        _alarm('pid-circle-criterion.json'),
        n_seen=n_seen,
        n_new=n_new,
    )
    if n_new is not None and int(n_new) <= 0:
        idle = int(prev.get('idle_runs') or 0) + 1
        out['idle_runs'] = idle
        out['suppressed_reason'] = 'no_new_data_since_last_run'
        out['suppress_reason'] = out['suppressed_reason']
        if idle >= 3:
            out['warning'] = 'data_stale'
            out['suppressed_reason'] = 'data_stale'
            out['suppress_reason'] = 'data_stale'
        out['alarm'] = False
    else:
        out['idle_runs'] = 0
    out['ts'] = datetime.now(UTC).isoformat()
    try:
        _atomic_write(OUT, out)
        out['output'] = str(OUT)
    except OSError as exc:
        out['write_error'] = str(exc)
    return out


def self_test() -> int:
    failures = []
    r = decide(False, False, False)
    if r['alarm'] or r['freeze_ki']:
        failures.append('quiet')
    r2 = decide(True, False, False)
    if not r2['freeze_ki'] or not r2['freeze_kp']:
        failures.append('cusum freeze')
    r3 = decide(False, True, False)
    if not r3['freeze_ki'] or r3['freeze_kp']:
        failures.append('passivity freezes Ki only')
    r4 = decide(True, False, False, n_seen=10)
    if r4['alarm'] or r4['freeze_ki'] or r4['suppress_reason'] != 'insufficient_samples':
        failures.append('min samples must skip CUSUM freeze')
    r5 = decide(True, False, False, n_seen=100, n_new=0)
    if r5['alarm'] or r5['freeze_ki'] or r5['suppress_reason'] != 'no_new_samples':
        failures.append('no new samples must skip CUSUM freeze')
    if r5.get('suppressed_reason') != 'no_new_samples':
        failures.append('suppressed_reason alias must match suppress_reason')
    r6 = decide(True, False, False, n_seen=100, n_new=3)
    if not r6['freeze_ki'] or not r6['freeze_kp'] or r6['suppress_reason'] is not None:
        failures.append('live CUSUM with new samples must freeze')
    r7 = decide(True, True, False, n_seen=10)
    if not r7['freeze_ki'] or r7['freeze_kp']:
        failures.append('passivity still freezes Ki when CUSUM suppressed')
    if failures:
        print(json.dumps({'self_test': 'FAIL', 'failures': failures}))
        return 1
    print(json.dumps({'self_test': 'PASS'}))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument('--self-test', action='store_true')
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    out = run()
    print(json.dumps({k: out.get(k) for k in ('recommendation', 'freeze_ki', 'freeze_kp', 'alarm', 'output')}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
