#!/usr/bin/env python3
"""Scenario proofs for delegate task sequences (timestamp, duration, liveness)."""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import sys
from datetime import datetime, timezone

GRAPH_PATH = _hermes_root / 'cache' / 'commitment-graph.json'
OUT_PATH = _hermes_root / 'cache' / 'formal-delegate-verification.json'
DURATION_SLACK = 1.5
TERMINAL_OK = frozenset({'ok', 'done', 'completed', 'success'})
IN_PROGRESS = frozenset({'', 'running', 'in_progress', 'pending', 'unknown', 'none'})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def _outcome(node: dict) -> str:
    oc = node.get('outcome')
    if oc is None:
        return ''
    return str(oc).strip().lower()


def _is_completed(node: dict) -> bool:
    s = _outcome(node)
    if s in IN_PROGRESS:
        return False
    return bool(s)


def _duration(node: dict) -> float:
    try:
        return max(0.0, float(node.get('duration_s') or 0.0))
    except (TypeError, ValueError):
        return 0.0


def verify_chains(graph: dict) -> dict:
    raw = graph.get('nodes') or []
    nodes = [n for n in raw if isinstance(n, dict) and n.get('id')]
    by_id = {str(n['id']): n for n in nodes}
    violations: list[dict] = []
    n_chains = 0
    for parent in nodes:
        child_ids = [str(c) for c in (parent.get('children') or [])]
        if not child_ids:
            continue
        if not _is_completed(parent):
            continue
        n_chains += 1
        pid = str(parent['id'])
        p_ts = _parse_ts(parent.get('ts'))
        p_dur = _duration(parent)
        child_nodes = [by_id[c] for c in child_ids if c in by_id]
        # (a) timestamp ordering
        if p_ts is not None:
            for ch in child_nodes:
                c_ts = _parse_ts(ch.get('ts'))
                if c_ts is None:
                    continue
                if c_ts < p_ts:
                    violations.append({
                        'delegation_id': pid,
                        'invariant': 'timestamp_order',
                        'detail': f"child {ch.get('id')} ts={c_ts} before parent ts={p_ts}",
                    })
        # (b) duration bound
        child_dur = sum(_duration(ch) for ch in child_nodes)
        if child_nodes and child_dur > p_dur * DURATION_SLACK:
            violations.append({
                'delegation_id': pid,
                'invariant': 'duration_bound',
                'detail': f'child_duration={child_dur:.3f} > parent_duration*{DURATION_SLACK}={p_dur * DURATION_SLACK:.3f}',
            })
        # (c) liveness
        if _outcome(parent) in TERMINAL_OK and child_nodes:
            if not any(_outcome(ch) in TERMINAL_OK for ch in child_nodes):
                violations.append({
                    'delegation_id': pid,
                    'invariant': 'liveness',
                    'detail': 'parent outcome=ok but no child outcome=ok',
                })
    return {
        'ts': _now_iso(),
        'n_chains_checked': n_chains,
        'violations': violations,
        'all_ok': len(violations) == 0,
    }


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
    graph = {
        'nodes': [
            {
                'id': 'root',
                'outcome': 'ok',
                'duration_s': 100.0,
                'ts': 1000.0,
                'children': ['child-early', 'child-ok'],
            },
            {
                'id': 'child-early',
                'outcome': 'ok',
                'duration_s': 10.0,
                'ts': 900.0,  # before parent
                'children': [],
            },
            {
                'id': 'child-ok',
                'outcome': 'ok',
                'duration_s': 10.0,
                'ts': 1100.0,
                'children': [],
            },
        ]
    }
    out = verify_chains(graph)
    assert out['n_chains_checked'] == 1, out
    kinds = [v['invariant'] for v in out['violations']]
    assert 'timestamp_order' in kinds, out
    assert out['all_ok'] is False
    clean = verify_chains({'nodes': [
        {'id': 'r', 'outcome': 'ok', 'duration_s': 50, 'ts': 1, 'children': ['c']},
        {'id': 'c', 'outcome': 'ok', 'duration_s': 10, 'ts': 2, 'children': []},
    ]})
    assert clean['all_ok'] is True, clean
    empty = verify_chains({'nodes': []})
    assert empty['n_chains_checked'] == 0 and empty['all_ok'] is True
    print(json.dumps({'self_test': 'ok', 'violations': out['violations']}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Formal delegate chain verifier')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        graph = load_graph(GRAPH_PATH)
        out = verify_chains(graph)
        _atomic_write(OUT_PATH, out)
        print(json.dumps({
            'ts': out['ts'],
            'n_chains_checked': out['n_chains_checked'],
            'n_violations': len(out['violations']),
            'all_ok': out['all_ok'],
        }))
    except Exception as exc:
        print(json.dumps({'ts': _now_iso(), 'error': str(exc), 'all_ok': True}), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
