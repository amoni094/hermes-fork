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
from datetime import datetime, timezone, UTC

JOBS_PATH = _hermes_root / 'cron' / 'jobs.json'
CACHE = _hermes_root / 'cache'
FORECAST_PATH = CACHE / 'pipeline-budget-forecast.json'
N_SIM = 1000
DEFAULT_MEAN_S = 60.0
DEFAULT_CV = 0.25
P_SUCCESS_TARGET = 0.80
COST_PER_TASK_ESTIMATE = 1.0
TIME_PER_TASK_ESTIMATE = DEFAULT_MEAN_S


def _now() -> str:
    return datetime.now(UTC).isoformat()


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


def _task_id(task) -> str:
    if isinstance(task, dict):
        return str(task.get('id') or task.get('name') or task.get('task_id') or '')
    return str(task) if task is not None else ''


def _task_description(task) -> str:
    if isinstance(task, dict):
        return str(task.get('description') or task.get('name') or task.get('id') or '')
    return str(task) if task is not None else ''


def _is_blocked(task) -> bool:
    if not isinstance(task, dict):
        return False
    if task.get('blocked'):
        return True
    deps = task.get('dependencies') or task.get('blocked_by') or []
    try:
        return len(deps) > 0
    except TypeError:
        return bool(deps)


def estimate_success_probability(budget_remaining, deadline_remaining, pending_tasks) -> float:
    """P(workflow succeeds | remaining budget B, deadline D) proxy (MCPP)."""
    try:
        budget = float(budget_remaining)
    except (TypeError, ValueError):
        budget = 0.0
    try:
        deadline = float(deadline_remaining)
    except (TypeError, ValueError):
        deadline = 0.0
    if pending_tasks is None:
        n = 0
    else:
        try:
            n = len(pending_tasks)
        except TypeError:
            n = 1
    if n <= 0:
        return 0.9
    cost = COST_PER_TASK_ESTIMATE if COST_PER_TASK_ESTIMATE > 0 else 1.0
    time_est = TIME_PER_TASK_ESTIMATE if TIME_PER_TASK_ESTIMATE > 0 else 1.0
    if (budget / cost >= n) and (deadline / time_est >= n):
        return 0.9
    denom = n * cost
    if denom <= 0:
        return 0.9
    p = min(budget / denom, 1.0) * 0.9
    if p < 0.0:
        return 0.0
    if p > 1.0:
        return 1.0
    return p


def replan_after_subtask(completed_task_id, outcomes, current_plan) -> dict:
    """Recompute P(success) after a finished subtask; shrink fan-out / cheaper tier if below target."""
    outcomes = outcomes if isinstance(outcomes, dict) else {}
    current_plan = dict(current_plan) if isinstance(current_plan, dict) else {}
    pending = outcomes.get('pending_tasks', current_plan.get('pending_tasks', []))
    if pending is None:
        pending = []
    elif not isinstance(pending, list):
        try:
            pending = list(pending)
        except TypeError:
            pending = []
    cid = str(completed_task_id) if completed_task_id is not None else ''
    if cid:
        pending = [t for t in pending if _task_id(t) != cid]
    if 'budget_remaining' in outcomes:
        budget = outcomes.get('budget_remaining')
    else:
        budget = current_plan.get('budget_remaining', 0)
        spent = outcomes.get('cost', outcomes.get('spent', COST_PER_TASK_ESTIMATE))
        try:
            budget = float(budget) - float(spent)
        except (TypeError, ValueError):
            pass
    if 'deadline_remaining' in outcomes:
        deadline = outcomes.get('deadline_remaining')
    else:
        deadline = current_plan.get('deadline_remaining', 0)
        spent_t = outcomes.get('duration_s', outcomes.get('time', TIME_PER_TASK_ESTIMATE))
        try:
            deadline = float(deadline) - float(spent_t)
        except (TypeError, ValueError):
            pass
    p = estimate_success_probability(budget, deadline, pending)
    try:
        parallel = int(current_plan.get('parallel_count_recommendation') or current_plan.get('parallel_count') or 1)
    except (TypeError, ValueError):
        parallel = 1
    parallel = max(1, parallel)
    tier = str(current_plan.get('model_tier_recommendation') or current_plan.get('model_tier') or 'default')
    replan_triggered = p < P_SUCCESS_TARGET
    if replan_triggered:
        parallel = max(1, parallel // 2)
        cheaper = {
            'opus': 'sonnet',
            'sonnet': 'haiku',
            'haiku': 'haiku',
            'default': 'cheap',
            'expensive': 'cheap',
        }
        tier = cheaper.get(tier, 'cheap')
    return {
        'model_tier_recommendation': tier,
        'parallel_count_recommendation': parallel,
        'success_probability': p,
        'replan_triggered': replan_triggered,
        'completed_task_id': cid,
        'pending_tasks': pending,
        'budget_remaining': budget,
        'deadline_remaining': deadline,
    }


def allocate_ready_set(ready_tasks, budget_per_task) -> list:
    """Allocate budget on the ready set (unblocked tasks); complexity from description length."""
    try:
        base = float(budget_per_task)
    except (TypeError, ValueError):
        base = 0.0
    out = []
    for task in ready_tasks or []:
        if _is_blocked(task):
            continue
        desc = _task_description(task)
        tokens_proxy = len(desc)
        if tokens_proxy > 1000:
            factor = 2.0
            complexity = 'complex'
        else:
            factor = 0.5
            complexity = 'simple'
        out.append({
            'task_id': _task_id(task) or desc[:80],
            'complexity': complexity,
            'estimated_tokens': tokens_proxy,
            'allocated_budget': base * factor,
            'allocation_factor': factor,
        })
    return out


def plan(jobs_path: Path | None = None, out_path: Path | None = None, n: int = N_SIM, seed: int | None = None, stages=None) -> dict:
    jobs_path = Path(jobs_path) if jobs_path is not None else JOBS_PATH
    out_path = Path(out_path) if out_path is not None else FORECAST_PATH
    if stages is None:
        stages = load_stages(jobs_path)
    stats = monte_carlo(stages, n=n, seed=seed)
    pending_tasks = [{'id': name, 'name': name, 'description': name} for name, _m, _s in stages]
    n_pending = len(pending_tasks)
    budget_remaining = n_pending * COST_PER_TASK_ESTIMATE
    deadline_remaining = 3600.0
    success_probability = estimate_success_probability(
        budget_remaining, deadline_remaining, pending_tasks
    )
    ready_set_allocation = allocate_ready_set(pending_tasks, COST_PER_TASK_ESTIMATE)
    current_plan = {
        'budget_remaining': budget_remaining,
        'deadline_remaining': deadline_remaining,
        'pending_tasks': pending_tasks,
        'model_tier_recommendation': 'default',
        'parallel_count_recommendation': 1,
    }
    replan = replan_after_subtask(
        None,
        {
            'budget_remaining': budget_remaining,
            'deadline_remaining': deadline_remaining,
            'pending_tasks': pending_tasks,
        },
        current_plan,
    )
    result = {
        'ts': _now(),
        'n_simulations': stats['n_simulations'],
        'p_under_1h': stats['p_under_1h'],
        'p_under_2h': stats['p_under_2h'],
        'stage_means': stats['stage_means'],
        'stage_stds': stats['stage_stds'],
        'success_probability': success_probability,
        'p_success_target': P_SUCCESS_TARGET,
        'replan': replan,
        'ready_set_allocation': ready_set_allocation,
    }
    _atomic_write(out_path, result)
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix=f'pbp-{uuid.uuid4().hex[:8]}-'))
    try:
        stages = [
            ('a', 1000.0, 200.0),
            ('b', 1000.0, 200.0),
            ('c', 1000.0, 200.0),
        ]
        out = td / 'pipeline-budget-forecast.json'
        r = plan(out_path=out, n=1000, seed=42, stages=stages)
        p = r['p_under_1h']
        assert 0.0 < p < 1.0, f'p_under_1h={p} not in (0,1)'
        assert 0.0 <= r['p_under_2h'] <= 1.0
        assert out.exists()
        loaded = json.loads(out.read_text(encoding='utf-8'))
        assert 'stage_means' in loaded and 'stage_stds' in loaded
        assert 'success_probability' in loaded
        assert loaded['p_success_target'] == P_SUCCESS_TARGET
        p_ok = estimate_success_probability(10, 600, ['a', 'b'])
        assert p_ok == 0.9, p_ok
        p_low = estimate_success_probability(1, 600, ['a', 'b', 'c'])
        assert 0.0 <= p_low < P_SUCCESS_TARGET
        rp = replan_after_subtask(
            'a',
            {
                'budget_remaining': 0.5,
                'deadline_remaining': 30,
                'pending_tasks': [{'id': 'a'}, {'id': 'b'}, {'id': 'c'}],
            },
            {'model_tier_recommendation': 'opus', 'parallel_count_recommendation': 4},
        )
        assert rp['replan_triggered'] is True
        assert rp['parallel_count_recommendation'] == 2
        assert rp['model_tier_recommendation'] == 'sonnet'
        alloc = allocate_ready_set(
            [
                {'id': 'simple', 'description': 'short'},
                {'id': 'blocked', 'description': 'x', 'dependencies': ['simple']},
                {'id': 'complex', 'description': 't' * 1001},
            ],
            10.0,
        )
        by_id = {row['task_id']: row for row in alloc}
        assert 'blocked' not in by_id
        assert by_id['simple']['allocated_budget'] == 5.0
        assert by_id['complex']['allocated_budget'] == 20.0
        print(f'[pipeline-budget-planner] --self-test PASS p_under_1h={p:.3f}')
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
            print(f'[pipeline-budget-planner] --self-test FAIL: {exc}')
            sys.exit(1)
    try:
        r = plan()
        print(json.dumps({
            'ts': r['ts'],
            'n_simulations': r['n_simulations'],
            'p_under_1h': r['p_under_1h'],
            'p_under_2h': r['p_under_2h'],
            'n_stages': len(r['stage_means']),
            'success_probability': r['success_probability'],
            'p_success_target': r['p_success_target'],
            'replan': r['replan'],
            'ready_set_allocation': r['ready_set_allocation'],
        }))
    except Exception as exc:
        print(f'[pipeline-budget-planner] error: {exc}')
        sys.exit(1)


if __name__ == '__main__':
    main()
