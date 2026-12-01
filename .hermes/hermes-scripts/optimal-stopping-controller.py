#!/usr/bin/env python3
"""When to stop waiting for subagents and commit (1-1/e rule)."""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import math
import statistics
import sys
from datetime import datetime, timezone

GRAPH_PATH = _hermes_root / 'cache' / 'commitment-graph.json'
OUT_PATH = _hermes_root / 'cache' / 'optimal-stopping-signals.json'
THRESHOLD = 1.0 - 1.0 / math.e  # ≈ 0.6321205588285577
IN_PROGRESS = frozenset({'', 'running', 'in_progress', 'pending', 'unknown', 'none'})
TERMINAL = frozenset({
    'ok', 'done', 'completed', 'success', 'failed', 'error',
    'cancelled', 'canceled', 'timeout',
})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def _parse_ts(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
        except Exception:
            return None
    return None


def _is_in_progress(node: dict) -> bool:
    oc = node.get('outcome')
    if oc is None:
        return True
    s = str(oc).strip().lower()
    if s in IN_PROGRESS:
        return True
    if s in TERMINAL:
        return False
    return False


def _elapsed(node: dict, now: float) -> float:
    ts = _parse_ts(node.get('ts'))
    if ts is not None:
        return max(0.0, now - ts)
    try:
        return max(0.0, float(node.get('duration_s') or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _parent_map(nodes: list[dict]) -> dict[str, str | None]:
    parent: dict[str, str | None] = {str(n.get('id')): None for n in nodes if n.get('id')}
    for n in nodes:
        pid = n.get('id')
        if not pid:
            continue
        for ch in n.get('children') or []:
            parent[str(ch)] = str(pid)
    return parent


def compute_signals(graph: dict, now: float | None = None) -> dict:
    now_ts = _now_ts() if now is None else now
    raw_nodes = graph.get('nodes') or []
    nodes = [n for n in raw_nodes if isinstance(n, dict) and n.get('id')]
    parent = _parent_map(nodes)
    completed = [n for n in nodes if not _is_in_progress(n)]
    durs: list[float] = []
    for n in completed:
        try:
            durs.append(float(n.get('duration_s') or 0.0))
        except (TypeError, ValueError):
            pass
    global_mean = statistics.mean(durs) if durs else 0.0

    signals = []
    for n in nodes:
        if not _is_in_progress(n):
            continue
        nid = str(n['id'])
        par = parent.get(nid)
        sibling_durs: list[float] = []
        for other in completed:
            oid = str(other['id'])
            if oid == nid:
                continue
            if parent.get(oid) == par:
                try:
                    sibling_durs.append(float(other.get('duration_s') or 0.0))
                except (TypeError, ValueError):
                    pass
        if sibling_durs:
            expected = statistics.mean(sibling_durs)
        else:
            expected = global_mean
        elapsed = _elapsed(n, now_ts)
        if expected <= 0:
            ratio = 0.0
            decision = 'WAIT'
        else:
            ratio = elapsed / expected
            decision = 'COMMIT' if ratio > THRESHOLD else 'WAIT'
        signals.append({
            'delegation_id': nid,
            'elapsed_s': round(elapsed, 3),
            'expected_s': round(expected, 3),
            'ratio': round(ratio, 6),
            'decision': decision,
        })
    return {'ts': _now_iso(), 'signals': signals}


def load_graph(path: Path) -> dict:
    if not path.exists():
        return {'nodes': []}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError, UnicodeError):
        pass
    return {'nodes': []}


def _self_test() -> int:
    now = 1_000_000.0
    graph = {
        'nodes': [
            {'id': 'sib-a', 'outcome': 'ok', 'duration_s': 100.0, 'ts': now - 200, 'children': []},
            {'id': 'sib-b', 'outcome': 'ok', 'duration_s': 100.0, 'ts': now - 200, 'children': []},
            {'id': 'past', 'outcome': 'running', 'duration_s': 70.0, 'ts': now - 70, 'children': []},
            {'id': 'early', 'outcome': None, 'duration_s': 30.0, 'ts': now - 30, 'children': []},
        ]
    }
    out = compute_signals(graph, now=now)
    by = {s['delegation_id']: s for s in out['signals']}
    assert set(by) == {'past', 'early'}, by
    assert by['past']['decision'] == 'COMMIT', by['past']
    assert by['early']['decision'] == 'WAIT', by['early']
    assert by['past']['ratio'] > THRESHOLD
    assert by['early']['ratio'] <= THRESHOLD
    empty = compute_signals({'nodes': []}, now=now)
    assert empty['signals'] == []
    print(json.dumps({'self_test': 'ok', 'threshold': THRESHOLD, 'past': by['past'], 'early': by['early']}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Optimal stopping controller (1-1/e)')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        graph = load_graph(GRAPH_PATH)
        out = compute_signals(graph)
        _atomic_write(OUT_PATH, out)
        n_commit = sum(1 for s in out['signals'] if s['decision'] == 'COMMIT')
        print(json.dumps({'ts': out['ts'], 'n_signals': len(out['signals']), 'n_commit': n_commit}))
    except Exception as exc:
        print(json.dumps({'ts': _now_iso(), 'error': str(exc), 'signals': []}), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
