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
import sqlite3
from collections import defaultdict, deque
from datetime import datetime, timezone, UTC

SCRIPTS_DIR = _hermes_root / 'scripts'
CACHE = _hermes_root / 'cache'
DAG_PATH = CACHE / 'skill-dag.json'
LIFECYCLE_DBS = (
    _hermes_root / 'cache' / 'lifecycle.db',
    _hermes_root / 'memory-facts' / 'lifecycle.db',
    _hermes_base / 'memory-facts' / 'lifecycle.db',
)
GRAPHITI_DBS = (
    _hermes_root / 'memory-facts' / 'graphiti-state.db',
    _hermes_base / 'memory-facts' / 'graphiti-state.db',
)

_REQ_RE = re.compile(r'Requires:\s*(.+)', re.IGNORECASE)
_PROD_RE = re.compile(r'Produces:\s*(.+)', re.IGNORECASE)
_FM_KEY_RE = re.compile(r'^(requires|preconditions)\s*:\s*(.*)$', re.IGNORECASE)
_STATE_RE = re.compile(r'(state|cache|mutable|shared|lock|\.db\b|memory|session)', re.IGNORECASE)
_ORDER_RE = re.compile(r'^(order|seq|sequence|after|before|start|then|next|precede)$', re.IGNORECASE)
_EDGE_TYPES = ('state', 'data', 'order', 'unknown')
REPAIR_H = 2


def _now() -> str:
    return datetime.now(UTC).isoformat()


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
                edges.append({
                    'src': src,
                    'dst': n['name'],
                    'via': item,
                    'edge_type': infer_edge_type(item),
                })
    return edges


def infer_edge_type(via: str, src_desc: str = '', dst_desc: str = '') -> str:
    """GraSP typed edges: state | data | order | unknown."""
    blob = ' '.join(x for x in (via, src_desc, dst_desc) if x).strip()
    token = (via or '').strip()
    if not token and not blob:
        return 'unknown'
    if token and _STATE_RE.search(token):
        return 'state'
    if blob and _STATE_RE.search(blob) and not token:
        return 'state'
    if token and _ORDER_RE.match(token):
        return 'order'
    if token:
        return 'data'
    return 'unknown'


def repair_scope(failed_node: str, edges: list[dict], h: int = REPAIR_H) -> list[str]:
    """Locality-bounded repair: BFS subtree from failed node, depth <= h (default 2)."""
    if not failed_node:
        return []
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges or []:
        src = e.get('src')
        dst = e.get('dst')
        if src and dst:
            adj[str(src)].append(str(dst))
    out: list[str] = []
    seen: set[str] = set()
    q: deque[tuple[str, int]] = deque([(str(failed_node), 0)])
    seen.add(str(failed_node))
    while q:
        u, d = q.popleft()
        out.append(u)
        if d >= h:
            continue
        for v in adj.get(u, []):
            if v not in seen:
                seen.add(v)
                q.append((v, d + 1))
    return out


def parse_skill_preconditions(text: str) -> list[str]:
    """Pull requires:/preconditions: from skill frontmatter or docstring head."""
    items: list[str] = []
    if not text:
        return items
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _FM_KEY_RE.match(lines[i].strip())
        if not m:
            i += 1
            continue
        rest = (m.group(2) or '').strip()
        if rest and rest not in ('|', '>', '[]'):
            items.extend(_split_items(rest.strip('[]')))
        j = i + 1
        while j < len(lines):
            raw = lines[j]
            stripped = raw.strip()
            lm = re.match(r'^-\s+(.+)$', stripped)
            if lm and (raw.startswith(' ') or raw.startswith('\t') or stripped.startswith('-')):
                items.append(lm.group(1).strip().strip('"').strip("'"))
                j += 1
                continue
            break
        i = j
    seen: set[str] = set()
    uniq: list[str] = []
    for x in items:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def verify_node(node: dict, context: dict | None = None) -> dict:
    """Check skill node preconditions against current context."""
    node = node or {}
    reqs: list[str] = []
    for key in ('requires', 'preconditions'):
        val = node.get(key) or []
        if isinstance(val, str):
            reqs.extend(_split_items(val))
        elif isinstance(val, (list, tuple)):
            reqs.extend(str(x).strip() for x in val if str(x).strip())
    fm = node.get('frontmatter') or node.get('text') or ''
    if isinstance(fm, str) and fm:
        reqs.extend(parse_skill_preconditions(fm))
    seen: set[str] = set()
    uniq: list[str] = []
    for x in reqs:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    reqs = uniq
    name = node.get('name')
    if context is None:
        status = 'ok' if not reqs else 'unchecked'
        return {
            'name': name,
            'verification_status': status,
            'missing': [],
            'requires': reqs,
        }
    available: set[str] = set()
    if isinstance(context, dict):
        available.update(str(k) for k in context.keys())
        for ck in ('produced', 'available', 'satisfied'):
            extra = context.get(ck) or []
            if isinstance(extra, (list, tuple, set)):
                available.update(str(x) for x in extra)
            elif extra:
                available.add(str(extra))
    missing = [r for r in reqs if r not in available]
    status = 'ok' if not missing else 'unsatisfied'
    return {
        'name': name,
        'verification_status': status,
        'missing': missing,
        'requires': reqs,
    }


def _sqlite_tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _cooccur_from_skill_kl(conn) -> dict[str, int]:
    boosts: dict[str, int] = {}
    rows = conn.execute('SELECT ts, skill_name FROM skill_kl_history').fetchall()
    by_min: dict[str, set[str]] = defaultdict(set)
    for ts, skill in rows:
        if skill:
            by_min[str(ts or '')[:16]].add(str(skill))
    for group in by_min.values():
        if len(group) < 2:
            continue
        for s in group:
            boosts[s] = boosts.get(s, 0) + (len(group) - 1)
    return boosts


def _generic_name_counts(conn) -> dict[str, int]:
    boosts: dict[str, int] = {}
    try:
        tabs = _sqlite_tables(conn)
    except Exception:
        return boosts
    for tab in tabs:
        if not tab or str(tab).startswith('sqlite_'):
            continue
        try:
            cols = [str(r[1]).lower() for r in conn.execute('PRAGMA table_info("{}")'.format(str(tab).replace('"', '')))]
        except Exception:
            continue
        name_col = None
        for c in ('skill_name', 'skill', 'name', 'node_name', 'source', 'src'):
            if c in cols:
                name_col = c
                break
        if not name_col:
            continue
        try:
            rows = conn.execute('SELECT "{}" FROM "{}"'.format(name_col.replace('"', ''), str(tab).replace('"', ''))).fetchall()
        except Exception:
            continue
        for row in rows:
            nm = row[0] if row else None
            if nm:
                s = str(nm)
                boosts[s] = boosts.get(s, 0) + 1
    return boosts


def load_episodic_cooccurrence() -> tuple[dict[str, int], str]:
    """Co-occurrence boosts from lifecycle or graphiti DB. Empty + 'none' if unavailable."""
    try:
        for path in LIFECYCLE_DBS:
            if not path.exists():
                continue
            try:
                conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
                try:
                    tabs = _sqlite_tables(conn)
                    if 'skill_kl_history' in tabs:
                        boosts = _cooccur_from_skill_kl(conn)
                        if boosts:
                            return boosts, 'lifecycle'
                    boosts = _generic_name_counts(conn)
                    if boosts:
                        return boosts, 'lifecycle'
                finally:
                    conn.close()
            except Exception:
                continue
        for path in GRAPHITI_DBS:
            if not path.exists():
                continue
            try:
                conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
                try:
                    boosts = _generic_name_counts(conn)
                    if boosts:
                        return boosts, 'graphiti'
                finally:
                    conn.close()
            except Exception:
                continue
    except Exception:
        return {}, 'none'
    return {}, 'none'


def apply_episodic_hint(nodes: list[dict], boosts: dict[str, int]) -> list[dict]:
    """Boost nodes with co-occurrence history; preserve relative order among ties."""
    def _score(n: dict) -> int:
        name = str(n.get('name') or '')
        stem = Path(name).stem
        return int(boosts.get(name, 0)) + int(boosts.get(stem, 0))

    for n in nodes:
        n['episodic_boost'] = _score(n)
    # stable: high boost first, original order otherwise
    indexed = list(enumerate(nodes))
    indexed.sort(key=lambda it: (-int(it[1].get('episodic_boost') or 0), it[0]))
    return [n for _, n in indexed]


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


def compile_dag(scripts_dir: Path | None = None, out_path: Path | None = None, episodic_hint: bool = False, context: dict | None = None) -> dict:
    scripts_dir = Path(scripts_dir) if scripts_dir is not None else SCRIPTS_DIR
    out_path = Path(out_path) if out_path is not None else DAG_PATH
    nodes = scan_scripts(scripts_dir)
    episodic_source = 'none'
    if episodic_hint:
        try:
            boosts, episodic_source = load_episodic_cooccurrence()
        except Exception:
            boosts, episodic_source = {}, 'none'
        if boosts:
            nodes = apply_episodic_hint(nodes, boosts)
        else:
            for n in nodes:
                n['episodic_boost'] = 0
    edges = build_edges(nodes)
    cycles = detect_cycles(nodes, edges)
    verified_nodes = []
    failures: list[dict] = []
    for n in nodes:
        vr = verify_node(n, context)
        nn = dict(n)
        nn['verification_status'] = vr['verification_status']
        verified_nodes.append(nn)
        if vr['verification_status'] == 'unsatisfied':
            failures.append({
                'node': n.get('name'),
                'missing': vr.get('missing') or [],
                'repair_scope': repair_scope(str(n.get('name') or ''), edges, h=REPAIR_H),
            })
    for cyc in cycles:
        if cyc:
            failures.append({
                'node': cyc[0],
                'missing': [],
                'repair_scope': repair_scope(str(cyc[0]), edges, h=REPAIR_H),
            })
    result = {
        'ts': _now(),
        'nodes': verified_nodes,
        'edges': [{'src': e['src'], 'dst': e['dst'], 'edge_type': e.get('edge_type') or infer_edge_type(e.get('via') or '')} for e in edges],
        'cycles': cycles,
        'episodic_hint': bool(episodic_hint),
        'episodic_source': episodic_source if episodic_hint else 'none',
        'failures': failures,
        'repair_scope': {str(f['node']): f['repair_scope'] for f in failures if f.get('node')},
    }
    _atomic_write(out_path, result)
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix=f'sdc-{uuid.uuid4().hex[:8]}-'))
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
        for e in r['edges']:
            assert e.get('edge_type') in _EDGE_TYPES, e
        # produce/require tokens are data edges
        by_pair = {(e['src'], e['dst']): e['edge_type'] for e in r['edges']}
        assert by_pair[('a.py', 'b.py')] == 'data'
        scope = repair_scope('a.py', r['edges'], h=2)
        assert 'a.py' in scope and 'b.py' in scope and 'c.py' in scope, scope
        scope1 = repair_scope('a.py', r['edges'], h=1)
        assert 'a.py' in scope1 and 'b.py' in scope1 and 'c.py' not in scope1, scope1
        ok = verify_node({'name': 'b.py', 'requires': ['mid']}, context={'available': ['mid']})
        assert ok['verification_status'] == 'ok', ok
        bad = verify_node({'name': 'b.py', 'requires': ['mid']}, context={})
        assert bad['verification_status'] == 'unsatisfied', bad
        fm = verify_node({'name': 's', 'frontmatter': '---\nrequires:\n  - foo\n---'}, context={'available': ['foo']})
        assert fm['verification_status'] == 'ok', fm
        # episodic-hint: missing DB must not raise (semantic-only fallback)
        r2 = compile_dag(scripts_dir=td, out_path=td / 'skill-dag-hint.json', episodic_hint=True)
        assert r2.get('episodic_hint') is True
        assert r2.get('episodic_source') in ('lifecycle', 'graphiti', 'none')
        # state vs order inference
        assert infer_edge_type('cache/state.db') == 'state'
        assert infer_edge_type('order') == 'order'
        assert infer_edge_type('') == 'unknown'
        # no false cycle from a self-produce/require-free extra
        print('[skill-dag-compiler] --self-test PASS')
        return 0
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    ap.add_argument('--episodic-hint', action='store_true', help='boost skills with co-occurrence history')
    args = ap.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print(f'[skill-dag-compiler] --self-test FAIL: {exc}')
            sys.exit(1)
    try:
        r = compile_dag(episodic_hint=bool(args.episodic_hint))
        print(json.dumps({
            'ts': r['ts'],
            'n_nodes': len(r['nodes']),
            'n_edges': len(r['edges']),
            'n_cycles': len(r['cycles']),
            'episodic_hint': r.get('episodic_hint'),
            'episodic_source': r.get('episodic_source'),
            'n_failures': len(r.get('failures') or []),
        }))
    except Exception as exc:
        print(f'[skill-dag-compiler] error: {exc}')
        sys.exit(1)


if __name__ == '__main__':
    main()
