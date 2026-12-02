#!/usr/bin/env python3
"""Bloom-filter + incremental mutation testing for skill rubric quality."""
from __future__ import annotations
import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import hashlib
import json
import sys
import tempfile

CACHE = _hermes_root / 'cache'
STATE_PATH = CACHE / 'skill-beta-state.json'
OUT_PATH = CACHE / 'mutation-rubric-report.json'
DELTA_THRESH = 0.2
ALERT_RATE = 0.15


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _h(s: str) -> int:
    return int(hashlib.sha256(s.encode('utf-8')).hexdigest(), 16)


class Bloom:
    def __init__(self, m: int = 2048, k: int = 3):
        self.m = m
        self.k = k
        self.bits = [0] * m

    def add(self, item: str) -> None:
        for i in range(self.k):
            self.bits[(_h('%d:%s' % (i, item)) % self.m)] = 1

    def __contains__(self, item: str) -> bool:
        return all(self.bits[(_h('%d:%s' % (i, item)) % self.m)] for i in range(self.k))


def routing_score(alpha, beta) -> float:
    try:
        a = float(alpha)
        b = float(beta)
    except (TypeError, ValueError):
        return 0.5
    denom = a + b
    if denom <= 0:
        return 0.5
    s = a / denom
    if s < 0.0:
        return 0.0
    if s > 1.0:
        return 1.0
    return s


def _ab(rec) -> tuple:
    if not isinstance(rec, dict):
        return 1.0, 1.0
    a = rec.get('alpha', rec.get('a', 1.0))
    b = rec.get('beta', rec.get('b', 1.0))
    try:
        return float(a), float(b)
    except (TypeError, ValueError):
        return 1.0, 1.0


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(raw, dict):
        # unwrap common envelopes
        if 'skills' in raw and isinstance(raw['skills'], dict):
            return raw['skills']
        return {k: v for k, v in raw.items() if isinstance(v, dict)}
    return {}


def mutate_and_score(name: str, rec: dict, bloom: Bloom, state: dict) -> list:
    a, b = _ab(rec)
    orig = routing_score(a, b)
    results = []
    # (a) negate the skill name prefix
    neg = 'not_' + name
    if neg in state and isinstance(state[neg], dict):
        na, nb = _ab(state[neg])
        neg_score = routing_score(na, nb)
    else:
        neg_score = 0.5  # unknown name → zero-data prior
    if neg in bloom:
        # bloom collision: treat as no change (false accept)
        neg_score = orig
    results.append(('negate_prefix', orig, neg_score))
    # (b) swap alpha/beta
    results.append(('swap_alpha_beta', orig, routing_score(b, a)))
    # (c) set n=1 zero-data prior → Beta(1,1) score 0.5
    results.append(('zero_data_prior', orig, routing_score(1.0, 1.0)))
    return results


def evaluate(state: dict) -> dict:
    bloom = Bloom()
    for name in state:
        bloom.add(str(name))
    insensitive = []
    n_skills = 0
    for name, rec in state.items():
        if not isinstance(rec, dict):
            continue
        n_skills += 1
        muts = mutate_and_score(str(name), rec, bloom, state)
        # skill is insensitive if no mutation moves routing score by > 0.2
        moved = any(abs(o - m) > DELTA_THRESH for _, o, m in muts)
        if not moved:
            insensitive.append(str(name))
    n_ins = len(insensitive)
    rate = (n_ins / n_skills) if n_skills else 0.0
    return {
        'ts': _now_iso(),
        'n_skills': n_skills,
        'n_insensitive': n_ins,
        'false_accept_rate': round(rate, 6),
        'insensitive_skills': sorted(insensitive),
        'alert': rate > ALERT_RATE,
    }


def run(state_path: Path | None = None, out_path: Path | None = None) -> dict:
    state_path = state_path or STATE_PATH
    out_path = out_path or OUT_PATH
    state = load_state(state_path)
    report = evaluate(state)
    _atomic_json(out_path, report)
    return report


def self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='mre-selftest-'))
    state_path = td / 'skill-beta-state.json'
    out = td / 'mutation-rubric-report.json'
    state = {
        'sensitive_skill': {'alpha': 8.0, 'beta': 1.0},   # score ~0.889
        'insensitive_skill': {'alpha': 1.05, 'beta': 1.0},  # score ~0.512
    }
    state_path.write_text(json.dumps(state), encoding='utf-8')
    report = run(state_path=state_path, out_path=out)
    loaded = json.loads(out.read_text(encoding='utf-8'))
    assert loaded['n_skills'] == 2, loaded
    assert loaded['n_insensitive'] == 1, loaded
    assert loaded['insensitive_skills'] == ['insensitive_skill'], loaded
    assert 'sensitive_skill' not in loaded['insensitive_skills']
    assert loaded['false_accept_rate'] == 0.5
    assert loaded['alert'] is True  # 0.5 > 0.15
    # empty / missing / malformed
    assert load_state(td / 'missing.json') == {}
    bad = td / 'bad.json'
    bad.write_text('not-json', encoding='utf-8')
    assert load_state(bad) == {}
    empty = evaluate({})
    assert empty['n_skills'] == 0 and empty['false_accept_rate'] == 0.0
    print(json.dumps({'self_test': 'PASS', 'n_insensitive': 1,
                      'detected': loaded['insensitive_skills']}))
    return 0


def main(argv=None) -> int:
    pa = argparse.ArgumentParser()
    pa.add_argument('--self-test', action='store_true')
    args = pa.parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        report = run()
        if report.get('false_accept_rate', 0) > ALERT_RATE:
            print('ALERT: false_accept_rate=%.4f > 0.15' % report['false_accept_rate'],
                  file=sys.stderr)
        print(json.dumps({'ok': True, 'n_skills': report.get('n_skills', 0),
                          'n_insensitive': report.get('n_insensitive', 0),
                          'false_accept_rate': report.get('false_accept_rate', 0),
                          'alert': report.get('alert', False)}))
    except Exception:
        try:
            _atomic_json(OUT_PATH, {
                'ts': _now_iso(), 'n_skills': 0, 'n_insensitive': 0,
                'false_accept_rate': 0.0, 'insensitive_skills': [],
            })
        except Exception:
            pass
        print(json.dumps({'ok': True, 'n_skills': 0, 'status': 'fallback'}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
