#!/usr/bin/env python3
"""Monte Carlo Portfolio Planning for deadline-constrained pipeline stages.

Requires: jobs.json
Produces: pipeline-budget-forecast.json
"""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import math
import random
import sys
import tempfile
import uuid
from datetime import datetime, timezone

JOBS_PATH = _hermes_root / 'cron' / 'jobs.json'
CACHE = _hermes_root / 'cache'
FORECAST_PATH = CACHE / 'pipeline-budget-forecast.json'
N_SIM = 1000
DEFAULT_MEAN_S = 60.0
DEFAULT_CV = 0.25


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def _stage_mean_std(job: dict) -> tuple[str, float, float]:
    name = str(job.get('name') or job.get('id') or 'stage')
    mean = None
    if job.get('last_duration_s') is not None:
        try:
            mean = float(job['last_duration_s'])
        except (TypeError, ValueError):
            mean = None
    if mean is None and job.get('last_duration_ms') is not None:
        try:
            mean = float(job['last_duration_ms']) / 1000.0
        except (TypeError, ValueError):
            mean = None
    if mean is None:
        try:
            to = float(job.get('timeout_seconds') or 0)
        except (TypeError, ValueError):
            to = 0.0
        mean = (to * 0.1) if to > 0 else DEFAULT_MEAN_S
    mean = max(0.01, float(mean))
    std = None
    if job.get('last_duration_std_s') is not None:
        try:
            std = float(job['last_duration_std_s'])
        except (TypeError, ValueError):
            std = None
    if std is None:
        std = max(0.01, mean * DEFAULT_CV)
    return name, mean, std


_PIPELINE_NAME_MARKERS = (
    'research-pipeline', 'hermes-research-sweep', 'hermes-math-sweep',
    'cs-research-sweep', 'pending-improvements', 'spike-actuator',
    'external-research', 'math-paper-interpreter', 'cs-paper-interpreter',
    'pipeline-budget',
)


def load_stages(jobs_path: Path) -> list[tuple[str, float, float]]:
    if not jobs_path.exists():
        return []
    try:
        data = json.loads(jobs_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return []
    jobs = data.get('jobs', data) if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return []
    stages = []
    for j in jobs:
        if not isinstance(j, dict):
            continue
        if j.get('enabled') is False:
            continue
        name = str(j.get('name') or j.get('id') or '')
        if not any(m in name for m in _PIPELINE_NAME_MARKERS):
            continue
        stages.append(_stage_mean_std(j))
    return stages


def monte_carlo(stages: list[tuple[str, float, float]], n: int = N_SIM, seed: int | None = None) -> dict:
    rng = random.Random(seed)
    if not stages:
        return {
            'p_under_1h': 1.0,
            'p_under_2h': 1.0,
            'stage_means': {},
            'stage_stds': {},
            'n_simulations': n,
        }
    hits_1h = 0
    hits_2h = 0
    for _ in range(n):
        total = 0.0
        for _name, mean, std in stages:
            dur = rng.gauss(mean, std)
            if dur < 0:
                dur = 0.0
            total += dur
        if total < 3600:
            hits_1h += 1
        if total < 7200:
            hits_2h += 1
    return {
        'p_under_1h': hits_1h / n,
        'p_under_2h': hits_2h / n,
        'stage_means': {name: mean for name, mean, _std in stages},
        'stage_stds': {name: std for name, _mean, std in stages},
        'n_simulations': n,
    }


def plan(jobs_path: Path | None = None, out_path: Path | None = None, n: int = N_SIM, seed: int | None = None, stages=None) -> dict:
    jobs_path = Path(jobs_path) if jobs_path is not None else JOBS_PATH
    out_path = Path(out_path) if out_path is not None else FORECAST_PATH
    if stages is None:
        stages = load_stages(jobs_path)
    stats = monte_carlo(stages, n=n, seed=seed)
    result = {
        'ts': _now(),
        'n_simulations': stats['n_simulations'],
        'p_under_1h': stats['p_under_1h'],
        'p_under_2h': stats['p_under_2h'],
        'stage_means': stats['stage_means'],
        'stage_stds': stats['stage_stds'],
    }
    _atomic_write(out_path, result)
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='pbp-%s-' % uuid.uuid4().hex[:8]))
    try:
        stages = [
            ('a', 1000.0, 200.0),
            ('b', 1000.0, 200.0),
            ('c', 1000.0, 200.0),
        ]
        out = td / 'pipeline-budget-forecast.json'
        r = plan(out_path=out, n=1000, seed=42, stages=stages)
        p = r['p_under_1h']
        assert 0.0 < p < 1.0, 'p_under_1h=%s not in (0,1)' % p
        assert 0.0 <= r['p_under_2h'] <= 1.0
        assert out.exists()
        loaded = json.loads(out.read_text(encoding='utf-8'))
        assert 'stage_means' in loaded and 'stage_stds' in loaded
        print('[pipeline-budget-planner] --self-test PASS p_under_1h=%.3f' % p)
        return 0
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print('[pipeline-budget-planner] --self-test FAIL: %s' % exc)
            sys.exit(1)
    try:
        r = plan()
        print(json.dumps({
            'ts': r['ts'],
            'n_simulations': r['n_simulations'],
            'p_under_1h': r['p_under_1h'],
            'p_under_2h': r['p_under_2h'],
            'n_stages': len(r['stage_means']),
        }))
    except Exception as exc:
        print('[pipeline-budget-planner] error: %s' % exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
