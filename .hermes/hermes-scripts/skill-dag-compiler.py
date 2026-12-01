#!/usr/bin/env python3
"""GraSP: compile skill precondition-effect DAG for cron pipeline ordering.

Requires: fork/scripts
Produces: skill-dag.json
"""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import re
import sys
import tempfile
import uuid
from collections import defaultdict
from datetime import datetime, timezone

SCRIPTS_DIR = _hermes_root / 'scripts'
CACHE = _hermes_root / 'cache'
DAG_PATH = CACHE / 'skill-dag.json'

_REQ_RE = re.compile(r'Requires:\s*(.+)', re.IGNORECASE)
_PROD_RE = re.compile(r'Produces:\s*(.+)', re.IGNORECASE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def _split_items(raw: str) -> list[str]:
    parts = re.split(r'[,;]+', raw.strip())
    out = []
    for p in parts:
        p = p.strip().strip('`').strip().strip('"').strip("'")
        if p:
            out.append(p)
    return out


def extract_markers(text: str) -> tuple[list[str], list[str]]:
    reqs: list[str] = []
    prods: list[str] = []
    for m in _REQ_RE.finditer(text):
        reqs.extend(_split_items(m.group(1)))
    for m in _PROD_RE.finditer(text):
        prods.extend(_split_items(m.group(1)))
    # unique preserve order
    def _uniq(xs):
        seen = set()
        out = []
        for x in xs:
            if x not in seen:
                seen.add(x)
                out.append(x)
        return out
    return _uniq(reqs), _uniq(prods)


def scan_scripts(scripts_dir: Path) -> list[dict]:
    nodes = []
    if not scripts_dir.exists():
        return nodes
    try:
        paths = sorted(scripts_dir.glob('*.py'))
    except OSError:
        return nodes
    for p in paths:
        try:
            text = p.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        head = '\n'.join(text.splitlines()[:40])
        reqs, prods = extract_markers(head)
        nodes.append({'name': p.name, 'requires': reqs, 'produces': prods})
    return nodes


def build_edges(nodes: list[dict]) -> list[dict]:
    producers: dict[str, list[str]] = defaultdict(list)
    for n in nodes:
        for item in n.get('produces') or []:
            producers[item].append(n['name'])
    edges = []
    seen = set()
    for n in nodes:
        for item in n.get('requires') or []:
            for src in producers.get(item, []):
                if src == n['name']:
                    continue
                key = (src, n['name'])
                if key in seen:
                    continue
                seen.add(key)
                edges.append({'src': src, 'dst': n['name'], 'via': item})
    return edges


def detect_cycles(nodes: list[dict], edges: list[dict]) -> list[list[str]]:
    adj: dict[str, list[str]] = defaultdict(list)
    names = [n['name'] for n in nodes]
    for e in edges:
        adj[e['src']].append(e['dst'])
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in names}
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(u: str) -> None:
        color[u] = GRAY
        stack.append(u)
        for v in adj.get(u, []):
            if v not in color:
                color[v] = WHITE
            if color.get(v, WHITE) == GRAY:
                if v in stack:
                    idx = stack.index(v)
                    cycles.append(stack[idx:] + [v])
            elif color.get(v, WHITE) == WHITE:
                dfs(v)
        stack.pop()
        color[u] = BLACK

    for n in names:
        if color.get(n, WHITE) == WHITE:
            dfs(n)
    return cycles


def compile_dag(scripts_dir: Path | None = None, out_path: Path | None = None) -> dict:
    scripts_dir = Path(scripts_dir) if scripts_dir is not None else SCRIPTS_DIR
    out_path = Path(out_path) if out_path is not None else DAG_PATH
    nodes = scan_scripts(scripts_dir)
    edges = build_edges(nodes)
    cycles = detect_cycles(nodes, edges)
    result = {
        'ts': _now(),
        'nodes': nodes,
        'edges': [{'src': e['src'], 'dst': e['dst']} for e in edges],
        'cycles': cycles,
    }
    _atomic_write(out_path, result)
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='sdc-%s-' % uuid.uuid4().hex[:8]))
    try:
        (td / 'a.py').write_text('"""\nRequires: start\nProduces: mid\n"""\n', encoding='utf-8')
        (td / 'b.py').write_text('"""\nRequires: mid\nProduces: end\n"""\n', encoding='utf-8')
        (td / 'c.py').write_text('"""\nRequires: end\nProduces: done\n"""\n', encoding='utf-8')
        out = td / 'skill-dag.json'
        r = compile_dag(scripts_dir=td, out_path=out)
        names = {n['name'] for n in r['nodes']}
        assert names == {'a.py', 'b.py', 'c.py'}, names
        edge_set = {(e['src'], e['dst']) for e in r['edges']}
        assert ('a.py', 'b.py') in edge_set
        assert ('b.py', 'c.py') in edge_set
        assert r['cycles'] == [], r['cycles']
        assert out.exists()
        # no false cycle from a self-produce/require-free extra
        print('[skill-dag-compiler] --self-test PASS')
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
            print('[skill-dag-compiler] --self-test FAIL: %s' % exc)
            sys.exit(1)
    try:
        r = compile_dag()
        print(json.dumps({
            'ts': r['ts'],
            'n_nodes': len(r['nodes']),
            'n_edges': len(r['edges']),
            'n_cycles': len(r['cycles']),
        }))
    except Exception as exc:
        print('[skill-dag-compiler] error: %s' % exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
