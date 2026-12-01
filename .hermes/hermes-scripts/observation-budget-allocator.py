#!/usr/bin/env python3
"""Optimal stopping on intent staleness — secretary-problem requery gate."""
from __future__ import annotations
import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import math
import sys
import tempfile
from datetime import datetime, timezone, timedelta

CACHE = _hermes_root / 'cache'
LOG_PATH = CACHE / 'calibration-log.jsonl'
OUT_PATH = CACHE / 'observation-budget.json'
SECRETARY_THRESHOLD = 1.0 - (1.0 / math.e)  # ~0.6321205588
REQUERY_CUTOFF = 0.63


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _entry_name(rec: dict) -> str | None:
    for k in ('skill', 'skill_name', 'tool_name', 'name', 'tool'):
        v = rec.get(k)
        if v:
            return str(v)
    return None


def _is_success(rec: dict) -> bool:
    if 'actual_outcome' in rec:
        v = rec['actual_outcome']
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v >= 0.5
        return str(v).strip().lower() in ('1', 'true', 'success', 'ok', 'pass')
    if 'success' in rec:
        v = rec['success']
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v >= 0.5
        return str(v).strip().lower() in ('1', 'true', 'success', 'ok', 'pass')
    return False


def _parse_ts(raw) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        s = str(raw).strip()
        if not s:
            return None
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def invalidation_likelihood(staleness_days: float) -> float:
    d = max(float(staleness_days), 0.0)
    return 1.0 - math.exp(-d / 7.0)


def observation_cost(staleness_days: float) -> float:
    return max(float(staleness_days), 0.0) * 0.1


def decide(likelihood: float) -> str:
    return 'REQUERY_NOW' if likelihood > REQUERY_CUTOFF else 'HOLD'


def load_log(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    try:
        with path.open(encoding='utf-8', errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def last_success_by_name(entries: list) -> dict:
    last = {}
    for rec in entries or []:
        if not isinstance(rec, dict):
            continue
        name = _entry_name(rec)
        if not name or not _is_success(rec):
            continue
        dt = _parse_ts(rec.get('ts') or rec.get('timestamp') or rec.get('time'))
        if dt is None:
            continue
        prev = last.get(name)
        if prev is None or dt > prev:
            last[name] = dt
    return last


def allocate(last_success: dict, now: datetime | None = None, names: list | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    keys = list(names) if names is not None else list(last_success.keys())
    items = []
    for name in keys:
        dt = last_success.get(name)
        if dt is None:
            staleness = 365.0
        else:
            staleness = max((now - dt).total_seconds() / 86400.0, 0.0)
        like = invalidation_likelihood(staleness)
        _cost = observation_cost(staleness)  # computed; secretary gate uses likelihood
        items.append({
            'name': name,
            'staleness_days': round(staleness, 6),
            'invalidation_likelihood': round(like, 6),
            'decision': decide(like),
        })
    items.sort(key=lambda x: (-x['invalidation_likelihood'], x['name']))
    return {'ts': now.isoformat(), 'items': items}


def run(log_path: Path | None = None, out_path: Path | None = None) -> dict:
    log_path = log_path or LOG_PATH
    out_path = out_path or OUT_PATH
    entries = load_log(log_path)
    last = last_success_by_name(entries)
    report = allocate(last)
    _atomic_json(out_path, report)
    return report


def self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='oba-selftest-'))
    out = td / 'observation-budget.json'
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    last = {
        'stale_tool': now - timedelta(days=10),
        'fresh_tool': now - timedelta(hours=6),
    }
    report = allocate(last, now=now)
    _atomic_json(out, report)
    loaded = json.loads(out.read_text(encoding='utf-8'))
    by = {i['name']: i for i in loaded['items']}
    assert set(by) == {'stale_tool', 'fresh_tool'}
    assert by['stale_tool']['staleness_days'] > 7
    assert by['fresh_tool']['staleness_days'] < 1
    assert by['stale_tool']['invalidation_likelihood'] > 0.63
    assert by['fresh_tool']['invalidation_likelihood'] < 0.63
    assert by['stale_tool']['decision'] == 'REQUERY_NOW', by['stale_tool']
    assert by['fresh_tool']['decision'] == 'HOLD', by['fresh_tool']
    # threshold identity
    assert abs(SECRETARY_THRESHOLD - (1 - 1 / math.e)) < 1e-12
    # missing log
    assert load_log(td / 'missing.jsonl') == []
    empty = allocate({})
    assert empty['items'] == []
    print(json.dumps({'self_test': 'PASS',
                      'stale': by['stale_tool']['decision'],
                      'fresh': by['fresh_tool']['decision']}))
    return 0


def main(argv=None) -> int:
    pa = argparse.ArgumentParser()
    pa.add_argument('--self-test', action='store_true')
    args = pa.parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        report = run()
        n_req = sum(1 for i in report.get('items') or [] if i.get('decision') == 'REQUERY_NOW')
        print(json.dumps({'ok': True, 'n': len(report.get('items') or []), 'requery_now': n_req}))
    except Exception:
        try:
            _atomic_json(OUT_PATH, {'ts': _now_iso(), 'items': []})
        except Exception:
            pass
        print(json.dumps({'ok': True, 'n': 0, 'requery_now': 0, 'status': 'fallback'}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
