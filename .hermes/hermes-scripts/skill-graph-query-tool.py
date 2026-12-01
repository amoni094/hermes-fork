#!/usr/bin/env python3
"""SkillDAG: expose skill-graph.json as a queryable tool.

Requires: skill-graph.json
Produces: skill-graph-snapshot.json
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
from collections import defaultdict, deque
from datetime import datetime, timezone

CACHE = _hermes_root / 'cache'
GRAPH_PATH = CACHE / 'skill-graph.json'
SNAPSHOT_PATH = CACHE / 'skill-graph-snapshot.json'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def load_graph(path: Path | None = None) -> dict:
    path = Path(path) if path is not None else GRAPH_PATH
    if not path.exists():
        return {'nodes': [], 'edges': []}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {'nodes': [], 'edges': []}


def _adj(graph: dict) -> dict[str, dict[str, float]]:
    adj: dict[str, dict[str, float]] = defaultdict(dict)
    for n in graph.get('nodes') or []:
        if isinstance(n, dict) and n.get('id'):
            adj.setdefault(str(n['id']), {})
        elif isinstance(n, str):
            adj.setdefault(n, {})
    for e in graph.get('edges') or []:
        if not isinstance(e, dict):
            continue
        a, b = str(e.get('src') or ''), str(e.get('dst') or '')
        if not a or not b:
            continue
        try:
            w = float(e.get('weight') or 1)
        except (TypeError, ValueError):
            w = 1.0
        adj[a][b] = adj[a].get(b, 0.0) + w
        adj[b][a] = adj[b].get(a, 0.0) + w
    return adj


def neighbors(graph: dict, skill_name: str) -> list[tuple[str, float]]:
    adj = _adj(graph)
    items = [(k, v) for k, v in adj.get(skill_name, {}).items()]
    items.sort(key=lambda kv: (-kv[1], kv[0]))
    return items


def top_k_connected(graph: dict, k: int = 10) -> list[tuple[str, int]]:
    adj = _adj(graph)
    deg = [(n, len(nbrs)) for n, nbrs in adj.items()]
    deg.sort(key=lambda kv: (-kv[1], kv[0]))
    return deg[: max(0, int(k))]


def find_path(graph: dict, src: str, dst: str) -> list[str] | None:
    if src == dst:
        return [src]
    adj = _adj(graph)
    if src not in adj or dst not in adj:
        return None
    q = deque([src])
    prev = {src: None}
    while q:
        cur = q.popleft()
        if cur == dst:
            break
        for nxt in adj.get(cur, {}):
            if nxt not in prev:
                prev[nxt] = cur
                q.append(nxt)
    if dst not in prev:
        return None
    path = []
    node = dst
    while node is not None:
        path.append(node)
        node = prev[node]
    path.reverse()
    return path


def snapshot(graph: dict, out_path: Path | None = None) -> dict:
    adj = _adj(graph)
    n_nodes = len(adj)
    n_edges = 0
    seen = set()
    for a, nbrs in adj.items():
        for b in nbrs:
            key = (a, b) if a < b else (b, a)
            if key not in seen:
                seen.add(key)
                n_edges += 1
    top = [{'skill': n, 'degree': d} for n, d in top_k_connected(graph, 10)]
    isolated = sorted(n for n, nbrs in adj.items() if not nbrs)
    report = {
        'ts': _now(),
        'n_nodes': n_nodes,
        'n_edges': n_edges,
        'top_connected': top,
        'isolated_nodes': isolated,
    }
    dest = Path(out_path) if out_path is not None else SNAPSHOT_PATH
    _atomic_write(dest, report)
    return report


def run(graph_path: Path | None = None, snap_path: Path | None = None) -> dict:
    g = load_graph(graph_path)
    return snapshot(g, snap_path)


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='sgq-%s-' % uuid.uuid4().hex[:8]))
    try:
        g = {
            'nodes': [{'id': 'a'}, {'id': 'b'}, {'id': 'c'}, {'id': 'd'}],
            'edges': [
                {'src': 'a', 'dst': 'b', 'weight': 3},
                {'src': 'b', 'dst': 'c', 'weight': 1},
            ],
        }
        gp = td / 'skill-graph.json'
        sp = td / 'skill-graph-snapshot.json'
        gp.write_text(json.dumps(g), encoding='utf-8')
        loaded = load_graph(gp)
        nbrs = neighbors(loaded, 'b')
        assert [n for n, _w in nbrs] == ['a', 'c'], nbrs
        path = find_path(loaded, 'a', 'c')
        assert path == ['a', 'b', 'c'], path
        assert find_path(loaded, 'a', 'd') is None
        rep = snapshot(loaded, sp)
        assert sp.exists()
        assert rep['n_nodes'] == 4
        assert rep['n_edges'] == 2
        assert 'd' in rep['isolated_nodes']
        print('[skill-graph-query-tool] --self-test PASS')
        return 0
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    ap.add_argument('--neighbors', default='')
    ap.add_argument('--path-src', default='')
    ap.add_argument('--path-dst', default='')
    ap.add_argument('--top-k', type=int, default=0)
    args = ap.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print('[skill-graph-query-tool] --self-test FAIL: %s' % exc)
            sys.exit(1)
    try:
        g = load_graph()
        if args.neighbors:
            print(json.dumps(neighbors(g, args.neighbors)))
        if args.path_src and args.path_dst:
            print(json.dumps(find_path(g, args.path_src, args.path_dst)))
        if args.top_k:
            print(json.dumps(top_k_connected(g, args.top_k)))
        rep = snapshot(g)
        print(json.dumps({'ts': rep['ts'], 'n_nodes': rep['n_nodes'], 'n_edges': rep['n_edges']}))
    except Exception as exc:
        print('[skill-graph-query-tool] error: %s' % exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
