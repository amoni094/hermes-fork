#!/usr/bin/env python3
"""LYNX-style analytical synthesis of skill dependency graph."""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import random
import sys
from collections import defaultdict, deque
from datetime import datetime, timezone

GRAPH_PATH = _hermes_root / 'cache' / 'skill-graph.json'
BETA_PATH = _hermes_root / 'cache' / 'skill-beta-state.json'
OUT_PATH = _hermes_root / 'cache' / 'skill-dependency-analysis.json'
BETWEENNESS_FLAG = 0.3
N_SAMPLE_PAIRS = 50


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def _load_json(path: Path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None


def _node_id(n) -> str | None:
    if isinstance(n, str):
        return n.strip() or None
    if isinstance(n, dict):
        for k in ('id', 'name', 'skill'):
            v = n.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _edge_pair(e) -> tuple[str, str] | None:
    if not isinstance(e, dict):
        return None
    src = e.get('src') or e.get('source') or e.get('from') or e.get('u')
    dst = e.get('dst') or e.get('target') or e.get('to') or e.get('v')
    if isinstance(src, str) and isinstance(dst, str) and src.strip() and dst.strip():
        return src.strip(), dst.strip()
    return None


def _bfs_interior(undirected: dict[str, set[str]], s: str, t: str) -> list[str]:
    if s == t:
        return []
    parent: dict[str, str | None] = {s: None}
    q: deque[str] = deque([s])
    found = False
    while q:
        u = q.popleft()
        if u == t:
            found = True
            break
        for v in undirected.get(u, ()):
            if v not in parent:
                parent[v] = u
                q.append(v)
    if not found or t not in parent:
        return []
    path = []
    cur: str | None = t
    while cur is not None:
        path.append(cur)
        cur = parent.get(cur)
    path.reverse()
    return path[1:-1]


def analyze(graph: dict, beta: dict | None, rng: random.Random | None = None,
            n_samples: int = N_SAMPLE_PAIRS) -> dict:
    rng = rng if rng is not None else random.Random()
    names: set[str] = set()
    for n in graph.get('nodes') or []:
        nid = _node_id(n)
        if nid:
            names.add(nid)
    if isinstance(beta, dict):
        for k in beta.keys():
            if isinstance(k, str) and k.strip():
                names.add(k.strip())
    out_adj: dict[str, set[str]] = defaultdict(set)
    in_adj: dict[str, set[str]] = defaultdict(set)
    undirected: dict[str, set[str]] = defaultdict(set)
    for e in graph.get('edges') or []:
        pair = _edge_pair(e)
        if not pair:
            continue
        src, dst = pair
        names.add(src)
        names.add(dst)
        out_adj[src].add(dst)
        in_adj[dst].add(src)
        undirected[src].add(dst)
        undirected[dst].add(src)
    skills = sorted(names)
    n = len(skills)
    in_degree = {s: len(in_adj.get(s, ())) for s in skills}
    out_degree = {s: len(out_adj.get(s, ())) for s in skills}
    hits = {s: 0 for s in skills}
    sampled = 0
    if n >= 2:
        for _ in range(max(0, n_samples)):
            a, b = rng.sample(skills, 2)
            interior = _bfs_interior(undirected, a, b)
            sampled += 1
            for v in interior:
                hits[v] += 1
    betweenness = {s: (hits[s] / sampled if sampled else 0.0) for s in skills}
    critical = []
    isolated = []
    for s in skills:
        btw = betweenness[s]
        if btw > BETWEENNESS_FLAG:
            critical.append({
                'name': s,
                'betweenness': round(btw, 6),
                'in_degree': in_degree[s],
                'out_degree': out_degree[s],
            })
        if in_degree[s] == 0 and out_degree[s] == 0:
            isolated.append(s)
    critical.sort(key=lambda r: r['betweenness'], reverse=True)
    return {
        'ts': _now_iso(),
        'n_skills': n,
        'critical_skills': critical,
        'isolated_skills': isolated,
    }


def _self_test() -> int:
    # Star: hub is the unique SPOF. 4 leaves + hub = 5 nodes.
    graph = {
        'nodes': [{'id': x} for x in ('hub', 'a', 'b', 'c', 'd')],
        'edges': [
            {'src': 'hub', 'dst': 'a'},
            {'src': 'hub', 'dst': 'b'},
            {'src': 'hub', 'dst': 'c'},
            {'src': 'hub', 'dst': 'd'},
        ],
    }
    beta = {'hub': {'alpha': 1.0, 'beta': 1.0}}
    out = analyze(graph, beta, rng=random.Random(0), n_samples=50)
    names = [c['name'] for c in out['critical_skills']]
    assert out['n_skills'] == 5, out
    assert 'hub' in names, out
    assert all(c['name'] != 'a' for c in out['critical_skills']), out
    hub = next(c for c in out['critical_skills'] if c['name'] == 'hub')
    assert hub['betweenness'] > 0.3, hub
    assert hub['out_degree'] == 4
    empty = analyze({'nodes': [], 'edges': []}, {}, rng=random.Random(0))
    assert empty['n_skills'] == 0 and empty['critical_skills'] == []
    print(json.dumps({'self_test': 'ok', 'critical': out['critical_skills']}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Skill dependency analyzer (LYNX)')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        graph = _load_json(GRAPH_PATH)
        if not isinstance(graph, dict):
            graph = {'nodes': [], 'edges': []}
        beta = _load_json(BETA_PATH)
        if not isinstance(beta, dict):
            beta = {}
        out = analyze(graph, beta)
        _atomic_write(OUT_PATH, out)
        print(json.dumps({
            'ts': out['ts'],
            'n_skills': out['n_skills'],
            'n_critical': len(out['critical_skills']),
            'n_isolated': len(out['isolated_skills']),
        }))
    except Exception as exc:
        print(json.dumps({'ts': _now_iso(), 'error': str(exc), 'n_skills': 0}), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
