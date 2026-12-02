#!/usr/bin/env python3
"""UCB bandit on episode replay — ranks tools/skills from calibration-log."""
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
from collections import defaultdict
from datetime import datetime, timezone

CACHE = _hermes_root / 'cache'
LOG_PATH = CACHE / 'calibration-log.jsonl'
OUT_PATH = CACHE / 'feedback-memory-ranks.json'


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


def ucb1(success_count: float, trial_count: float, total_trials: float) -> float:
    sc = max(float(success_count), 0.0)
    n = max(float(trial_count), 0.0)
    tot = max(float(total_trials), 0.0)
    mean = (sc + 1.0) / (n + 2.0)
    bonus = math.sqrt(2.0 * math.log(tot + 1.0) / (n + 2.0))
    return mean + bonus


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


def rank_entries(entries: list) -> dict:
    stats = defaultdict(lambda: {'success': 0, 'trials': 0})
    for rec in entries or []:
        if not isinstance(rec, dict):
            continue
        name = _entry_name(rec)
        if not name:
            continue
        stats[name]['trials'] += 1
        if _is_success(rec):
            stats[name]['success'] += 1
    total_trials = sum(v['trials'] for v in stats.values())
    rankings = []
    for name, st in stats.items():
        n = st['trials']
        s = st['success']
        rate = (s / n) if n else 0.0
        rankings.append({
            'name': name,
            'ucb_score': round(ucb1(s, n, total_trials), 6),
            'success_rate': round(rate, 6),
            'n_trials': n,
        })
    rankings.sort(key=lambda x: (-x['ucb_score'], -x['success_rate'], x['name']))
    for i, row in enumerate(rankings):
        if i < 5:
            row['flag'] = 'PREFERRED'
            row['preferred'] = True
        else:
            row['flag'] = None
            row['preferred'] = False
    return {
        'ts': _now_iso(),
        'total_trials': total_trials,
        'rankings': rankings,
    }


def run(log_path: Path | None = None, out_path: Path | None = None) -> dict:
    log_path = log_path or LOG_PATH
    out_path = out_path or OUT_PATH
    entries = load_log(log_path)
    report = rank_entries(entries)
    _atomic_json(out_path, report)
    return report


def self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='fmr-selftest-'))
    log = td / 'calibration-log.jsonl'
    out = td / 'feedback-memory-ranks.json'
    entries = [
        {'tool_name': 'high', 'actual_outcome': 1},
        {'tool_name': 'high', 'actual_outcome': 1},
        {'tool_name': 'low', 'actual_outcome': 0},
    ]
    log.write_text(''.join(json.dumps(e) + '\n' for e in entries), encoding='utf-8')
    report = run(log_path=log, out_path=out)
    loaded = json.loads(out.read_text(encoding='utf-8'))
    ranks = loaded['rankings']
    assert loaded['total_trials'] == 3, loaded['total_trials']
    assert len(ranks) == 2, ranks
    names = [r['name'] for r in ranks]
    assert names[0] == 'high', names
    assert names[1] == 'low', names
    assert ranks[0]['ucb_score'] > ranks[1]['ucb_score']
    high_ucb = ucb1(2, 2, 3)
    low_ucb = ucb1(0, 1, 3)
    assert abs(ranks[0]['ucb_score'] - high_ucb) < 1e-5, (ranks[0]['ucb_score'], high_ucb)
    assert abs(ranks[1]['ucb_score'] - low_ucb) < 1e-5
    assert ranks[0]['flag'] == 'PREFERRED'
    assert ranks[0]['preferred'] is True
    assert all(r.get('flag') == 'PREFERRED' for r in ranks)  # n=2 < 5
    # empty / missing / malformed
    empty = rank_entries([])
    assert empty['total_trials'] == 0 and empty['rankings'] == []
    missing = load_log(td / 'nope.jsonl')
    assert missing == []
    bad = td / 'bad.jsonl'
    bad.write_text('{not json\n{"tool_name":"ok","actual_outcome":1}\n', encoding='utf-8')
    recs = load_log(bad)
    assert len(recs) == 1
    print(json.dumps({'self_test': 'PASS', 'top': ranks[0]['name'],
                      'ucb': ranks[0]['ucb_score'], 'preferred': True}))
    return 0


def main(argv=None) -> int:
    pa = argparse.ArgumentParser()
    pa.add_argument('--self-test', action='store_true')
    args = pa.parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        report = run()
        print(json.dumps({'ok': True, 'n': len(report.get('rankings') or []),
                          'total_trials': report.get('total_trials', 0)}))
    except Exception:
        try:
            _atomic_json(OUT_PATH, {'ts': _now_iso(), 'total_trials': 0, 'rankings': []})
        except Exception:
            pass
        print(json.dumps({'ok': True, 'n': 0, 'total_trials': 0, 'status': 'fallback'}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
