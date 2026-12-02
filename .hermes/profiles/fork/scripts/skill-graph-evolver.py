#!/usr/bin/env python3
"""SE-GoS: Self-Evolving Graph-of-Skills for co-access edge population.

Requires: calibration-log.jsonl
Produces: skill-graph.json
"""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import sys
import tempfile
import uuid
from collections import defaultdict
from datetime import datetime, timezone

CACHE = _hermes_root / 'cache'
CALIB_LOG = CACHE / 'calibration-log.jsonl'
GRAPH_PATH = CACHE / 'skill-graph.json'
_NON_SKILLS = frozenset({
    '', 'MISSING', 'ue_blackbox', 'L1', 'L2', 'L3', 'unknown', 'None', 'null',
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def _skill_from_entry(rec: dict) -> str | None:
    if not isinstance(rec, dict):
        return None
    scope = rec.get('scope')
    if scope == 'MISSING':
        return None
    for key in ('skill', 'skill_name', 'tool_name', 'scope'):
        val = rec.get(key)
        if isinstance(val, str):
            name = val.strip()
            if name and name not in _NON_SKILLS and name not in ('MISSING', 'ue_blackbox'):
                return name
        elif val is not None and key != 'scope':
            name = str(val).strip()
            if name and name not in _NON_SKILLS:
                return name
    return None


def load_session_skills(calib_path: Path) -> dict[str, set[str]]:
    by_sess: dict[str, set[str]] = defaultdict(set)
    if not calib_path.exists():
        return by_sess
    try:
        with open(calib_path, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                sid = rec.get('session_id')
                if not sid:
                    continue
                skill = _skill_from_entry(rec)
                if not skill:
                    continue
                by_sess[str(sid)].add(skill)
    except OSError:
        return by_sess
    return by_sess


def coaccess_weights(by_sess: dict[str, set[str]]) -> dict[tuple[str, str], int]:
    weights: dict[tuple[str, str], int] = {}
    for nodes in by_sess.values():
        ns = sorted(nodes)
        for i in range(len(ns)):
            for j in range(i + 1, len(ns)):
                key = (ns[i], ns[j])
                weights[key] = weights.get(key, 0) + 1
    return weights


def _load_graph(path: Path) -> dict:
    if not path.exists():
        return {'nodes': [], 'edges': [], 'n_nodes': 0, 'n_edges': 0}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            data.setdefault('nodes', [])
            data.setdefault('edges', [])
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {'nodes': [], 'edges': [], 'n_nodes': 0, 'n_edges': 0}


def merge_graph(existing: dict, new_weights: dict[tuple[str, str], int]) -> tuple[dict, int]:
    edge_map: dict[tuple[str, str], int] = {}
    nodes = set()
    for e in existing.get('edges') or []:
        if not isinstance(e, dict):
            continue
        a, b = str(e.get('src') or ''), str(e.get('dst') or '')
        if not a or not b or a == b:
            continue
        key = (a, b) if a < b else (b, a)
        try:
            w = int(e.get('weight') or 1)
        except (TypeError, ValueError):
            w = 1
        edge_map[key] = edge_map.get(key, 0) + w
        nodes.add(a)
        nodes.add(b)
    for n in existing.get('nodes') or []:
        if isinstance(n, dict) and n.get('id'):
            nodes.add(str(n['id']))
        elif isinstance(n, str):
            nodes.add(n)

    updated = 0
    for key, w in new_weights.items():
        a, b = key
        if a == b:
            continue
        canon = (a, b) if a < b else (b, a)
        prev = edge_map.get(canon, 0)
        edge_map[canon] = prev + int(w)
        nodes.add(a)
        nodes.add(b)
        updated += 1

    degree = {n: 0 for n in nodes}
    edges = []
    for (a, b), w in sorted(edge_map.items()):
        degree[a] = degree.get(a, 0) + 1
        degree[b] = degree.get(b, 0) + 1
        edges.append({'src': a, 'dst': b, 'weight': int(w)})
    node_list = [{'id': n, 'degree': int(degree.get(n, 0))} for n in sorted(nodes)]
    result = {
        'generated_at': _now(),
        'nodes': node_list,
        'edges': edges,
        'n_nodes': len(node_list),
        'n_edges': len(edges),
    }
    return result, updated


def evolve(calib_path: Path | None = None, graph_path: Path | None = None) -> dict:
    calib_path = Path(calib_path) if calib_path is not None else CALIB_LOG
    graph_path = Path(graph_path) if graph_path is not None else GRAPH_PATH
    by_sess = load_session_skills(calib_path)
    weights = coaccess_weights(by_sess)
    # Rebuild from the current log; do not add weights onto a previous snapshot
    # (cron would otherwise double-count every session each run).
    existing = {'nodes': [], 'edges': [], 'n_nodes': 0, 'n_edges': 0}
    result, n_updated = merge_graph(existing, weights)
    _atomic_write(graph_path, result)
    n_sessions = len(by_sess)
    print('[skill-graph-evolver] %d sessions processed, %d edges updated/added' % (n_sessions, n_updated))
    result['_sessions'] = n_sessions
    result['_edges_updated'] = n_updated
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='sge-%s-' % uuid.uuid4().hex[:8]))
    try:
        calib = td / 'calibration-log.jsonl'
        graph = td / 'skill-graph.json'
        rows = [
            {'session_id': 's1', 'scope': 'alpha', 'skill': 'alpha'},
            {'session_id': 's1', 'scope': 'beta', 'skill': 'beta'},
            {'session_id': 's2', 'scope': 'beta', 'skill': 'beta'},
            {'session_id': 's2', 'scope': 'gamma', 'skill': 'gamma'},
            {'session_id': 's3', 'scope': 'delta', 'skill': 'delta'},
            {'session_id': 's3', 'scope': 'MISSING', 'skill': 'epsilon'},
        ]
        calib.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
        graph.write_text(json.dumps({'nodes': [], 'edges': []}), encoding='utf-8')
        r = evolve(calib_path=calib, graph_path=graph)
        pairs = {(e['src'], e['dst']) for e in r['edges']}
        undirected = {tuple(sorted(p)) for p in pairs}
        assert len(undirected) == 2, 'expected 2 edges, got %s' % undirected
        assert tuple(sorted(('alpha', 'beta'))) in undirected
        assert tuple(sorted(('beta', 'gamma'))) in undirected
        assert r['_sessions'] == 3
        g = json.loads(graph.read_text(encoding='utf-8'))
        assert g['n_edges'] == 2
        print('[skill-graph-evolver] --self-test PASS')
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
            print('[skill-graph-evolver] --self-test FAIL: %s' % exc)
            sys.exit(1)
    try:
        evolve()
    except Exception as exc:
        print('[skill-graph-evolver] error: %s' % exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
