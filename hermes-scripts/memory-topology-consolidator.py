#!/usr/bin/env python3
"""Consolidate co-accessed Graphiti entities (Jaccard + shared-neighbor). Report-only by default.

CATD (Contextually-Aware Temporal Decay) + SUPERSEDES DAG from EngramRAG (arXiv:2609.32049).
"""
from __future__ import annotations
import argparse, json, math, os, sqlite3, sys, tempfile, uuid
from collections import defaultdict
from datetime import datetime, timezone, UTC
from pathlib import Path

_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', 'fork')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base
CACHE = _hermes_root / 'cache'
GRAPHITI_DB = _hermes_root / 'graphiti' / 'graphiti.db'

# Cold-start grace: identity facts are not decay-penalized until NGRACE accesses.
NGRACE = 4
# Base retention half-life (same units as node['age'] when present); hubs get a longer half-life.
_BASE_HALF_LIFE = 1.0


def _now() -> str:
    return datetime.now(UTC).isoformat()

def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))

def _lifecycle_db() -> Path:
    return _hermes_root / 'memory-facts' / 'lifecycle.db'

def _temp_out(prefix: str) -> Path:
    return Path(tempfile.gettempdir()) / (f'{prefix}-{uuid.uuid4().hex}.json')

OUT_PATH = CACHE / 'memory-topology-consolidator.json'


def jaccard(a, b):
    sa, sb = set(a or []), set(b or [])
    if not sa and not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union if union else 0.0


def attach_topo_weights(nodes):
    """In-degree in the co-access graph: how many other nodes co-access with each node."""
    partners = defaultdict(set)
    name_set = {n.get('name') for n in nodes}
    for n in nodes:
        a = n.get('name')
        for nb in n.get('neighbors') or []:
            if nb != a:
                partners[a].add(nb)
                if nb in name_set:
                    partners[nb].add(a)
    for i, a in enumerate(nodes):
        na = set(a.get('neighbors') or [])
        an = a.get('name')
        for b in nodes[i + 1:]:
            if na & set(b.get('neighbors') or []):
                bn = b.get('name')
                if an != bn:
                    partners[an].add(bn)
                    partners[bn].add(an)
    for n in nodes:
        n['topo_weight'] = len(partners.get(n.get('name'), set()))
    return nodes


def catd_decay_and_score(node, base_score=1.0, catd=True):
    """CATD: skip decay while accesses < NGRACE; hubs score higher via log1p(topo_weight)."""
    tw = float(node.get('topo_weight') or 0)
    hub = 1.0 + 0.5 * math.log1p(tw)
    try:
        accesses = int(node.get('accesses') or 0)
    except (TypeError, ValueError, OverflowError):
        accesses = 0
    if not catd:
        node['decay_factor'] = 1.0
        node['catd_score'] = base_score
        return base_score
    # NGRACE cold-start: new identity facts are not decay-penalized.
    if accesses < NGRACE:
        decay_factor = 1.0
    else:
        try:
            age = float(node.get('age') or 0)
        except (TypeError, ValueError, OverflowError):
            age = 0.0
        half_life = _BASE_HALF_LIFE * hub
        if age <= 0 or half_life <= 0:
            decay_factor = 1.0
        else:
            decay_factor = 0.5 ** (age / half_life)
    node['decay_factor'] = decay_factor
    score = base_score * decay_factor * hub
    node['catd_score'] = score
    return score


def _pick_col(cols, candidates):
    for c in candidates:
        if c in cols:
            return c
    return None


def _load_nodes(db_path=None):
    db = Path(db_path) if db_path else GRAPHITI_DB
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'nodes' not in tables:
                return []
            cols = {r[1] for r in conn.execute('PRAGMA table_info(nodes)')}
            name_col = 'name' if 'name' in cols else ('id' if 'id' in cols else None)
            type_col = 'entity_type' if 'entity_type' in cols else ('type' if 'type' in cols else None)
            if not name_col:
                return []
            id_col = _pick_col(cols, ('uuid', 'id', 'node_id'))
            access_col = _pick_col(cols, ('accesses', 'access_count', 'n_accesses', 'hit_count', 'mention_count'))
            extra = []
            if id_col and id_col != name_col:
                extra.append(id_col)
            if type_col:
                extra.append(type_col)
            if access_col:
                extra.append(access_col)
            sel = name_col + ((', ' + ', '.join(extra)) if extra else '')
            rows = conn.execute(f'SELECT {sel} FROM nodes LIMIT 400').fetchall()
            idx_id = extra.index(id_col) + 1 if id_col and id_col != name_col else None
            idx_type = extra.index(type_col) + 1 if type_col else None
            idx_acc = extra.index(access_col) + 1 if access_col else None
            out = []
            name_by_id = {}
            for row in rows:
                name = row[0]
                et = row[idx_type] if idx_type is not None else 'Entity'
                nid = row[idx_id] if idx_id is not None else name
                try:
                    acc = int(row[idx_acc] or 0) if idx_acc is not None else 0
                except (TypeError, ValueError, OverflowError):
                    acc = 0
                rec = {'name': name, 'entity_type': et, 'neighbors': [], 'accesses': acc, 'node_id': nid, 'superseded': False}
                out.append(rec)
                if nid is not None:
                    name_by_id[nid] = name
                name_by_id[name] = name

            # SUPERSEDES DAG (EngramRAG arXiv:2609.32049): when the schema adds a
            # nodes.supersedes / nodes.replaces column or an edges relationship of
            # type 'supersedes'/'replaces' (new→old), mark the old node superseded
            # and exclude it from CANDIDATE output. Filter key: supersedes_newer pointer.
            superseded = set()
            for col in ('supersedes', 'replaces'):
                if col in cols:
                    q = f'SELECT {col} FROM nodes WHERE {col} IS NOT NULL'
                    for r in conn.execute(q):
                        superseded.add(r[0])
            for col in ('superseded_by', 'supersedes_newer', 'replaced_by'):
                if col in cols:
                    q = f'SELECT {name_col} FROM nodes WHERE {col} IS NOT NULL'
                    for r in conn.execute(q):
                        superseded.add(r[0])
                    if id_col:
                        q = f'SELECT {id_col} FROM nodes WHERE {col} IS NOT NULL'
                        for r in conn.execute(q):
                            superseded.add(r[0])

            if 'edges' in tables:
                ecols = {r[1] for r in conn.execute('PRAGMA table_info(edges)')}
                src = _pick_col(ecols, ('source_node_name', 'source_name', 'source', 'src', 'from_node', 'source_uuid', 'source_node_uuid'))
                dst = _pick_col(ecols, ('target_node_name', 'target_name', 'target', 'dst', 'to_node', 'target_uuid', 'target_node_uuid'))
                rel = _pick_col(ecols, ('name', 'relation', 'rel', 'type', 'edge_type', 'fact_type'))
                if src and dst:
                    sel_e = src + ', ' + dst + ((', ' + rel) if rel else '')
                    try:
                        erows = conn.execute(f'SELECT {sel_e} FROM edges LIMIT 4000').fetchall()
                    except sqlite3.Error:
                        erows = []
                    neigh = defaultdict(set)
                    for er in erows:
                        s, t = er[0], er[1]
                        rname = (er[2] if rel else '') or ''
                        rlow = str(rname).lower()
                        # new→old supersedes/replaces: old is obsolete
                        if rlow in ('supersedes', 'replaces'):
                            superseded.add(t)
                        sn = name_by_id.get(s, s)
                        tn = name_by_id.get(t, t)
                        if sn and tn and sn != tn:
                            neigh[sn].add(tn)
                            neigh[tn].add(sn)
                    for rec in out:
                        rec['neighbors'] = sorted(neigh.get(rec['name'], set()))

            for rec in out:
                nid = rec.get('node_id')
                rec['superseded'] = rec['name'] in superseded or nid in superseded
            return out
        finally:
            conn.close()
    except Exception:
        return []


def propose(nodes, require_coaccess=True, catd=True):
    n = len(nodes)
    if n == 0:
        return {'status': 'insufficient_data', 'n_nodes': 0, 'n_pairs': 0, 'proposals': [], 'ts': _now()}
    proposals = []
    for i in range(n):
        for j in range(i + 1, n):
            a, b = nodes[i], nodes[j]
            if (a.get('entity_type') or 'Entity') != (b.get('entity_type') or 'Entity'):
                continue
            na, nb = set(a.get('neighbors') or []), set(b.get('neighbors') or [])
            shared = na & nb
            jac = jaccard(na, nb)
            if require_coaccess and not shared and jac <= 0:
                continue
            if jac < 0.3 and len(shared) < 2:
                continue
            proposals.append({
                'a': a.get('name'),
                'b': b.get('name'),
                'jaccard': round(jac, 4),
                'shared_neighbors': len(shared),
                'entity_type': a.get('entity_type') or 'Entity',
            })
    result = {
        'status': 'ok',
        'n_nodes': n,
        'n_pairs': len(proposals),
        'proposals': proposals[:50],
        'dry_run': True,
        'ts': _now(),
    }
    if catd:
        attach_topo_weights(nodes)
        candidates = []
        for node in nodes:
            if node.get('superseded'):
                continue
            catd_decay_and_score(node, base_score=1.0, catd=True)
            candidates.append({
                'name': node.get('name'),
                'entity_type': node.get('entity_type') or 'Entity',
                'topo_weight': node.get('topo_weight', 0),
                'accesses': int(node.get('accesses') or 0),
                'decay_factor': node.get('decay_factor', 1.0),
                'catd_score': node.get('catd_score'),
            })
        result['catd'] = True
        result['n_grace'] = NGRACE
        result['candidates'] = candidates
    else:
        result['catd'] = False
    return result


def _self_test() -> int:
    assert jaccard([], []) == 0.0
    assert NGRACE == 4
    nodes = [
        {'name': 'Alpha', 'entity_type': 'Person', 'neighbors': ['x', 'y', 'z']},
        {'name': 'A.', 'entity_type': 'Person', 'neighbors': ['x', 'y']},
        {'name': 'Tool', 'entity_type': 'Thing', 'neighbors': ['q']},
    ]
    r = propose(nodes)
    assert r['n_pairs'] >= 1
    empty = propose([])
    assert empty['status'] == 'insufficient_data'
    tmp = _temp_out('mtc')
    _atomic_write(tmp, r)
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass

    hub = {'name': 'Hub', 'entity_type': 'Person', 'neighbors': ['x', 'y', 'z'], 'accesses': 10, 'age': 2.0}
    leaf = {'name': 'Leaf', 'entity_type': 'Person', 'neighbors': ['x'], 'accesses': 10, 'age': 2.0}
    newborn = {'name': 'New', 'entity_type': 'Person', 'neighbors': ['x', 'y', 'z'], 'accesses': 2, 'age': 2.0}
    obsolete = {'name': 'Old', 'entity_type': 'Person', 'neighbors': ['x', 'y'], 'accesses': 10, 'superseded': True}
    sample = [hub, leaf, newborn, obsolete]
    catd_r = propose(sample, catd=True)
    names = {c['name'] for c in catd_r['candidates']}
    assert 'Old' not in names
    assert 'Hub' in names and 'New' in names
    by_name = {c['name']: c for c in catd_r['candidates']}
    assert 'topo_weight' in by_name['Hub']
    assert by_name['Hub']['topo_weight'] >= by_name['Leaf']['topo_weight']
    assert by_name['New']['decay_factor'] == 1.0
    assert by_name['New']['accesses'] < NGRACE
    assert by_name['Hub']['catd_score'] > by_name['Leaf']['catd_score']
    off = propose(sample, catd=False)
    assert off.get('catd') is False
    assert 'candidates' not in off
    print('[memory-topology-consolidator] --self-test PASS pairs={}'.format(r['n_pairs']))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--catd', dest='catd', action='store_true', default=True)
    ap.add_argument('--no-catd', dest='catd', action='store_false', help='disable CATD / SUPERSEDES filter')
    args = ap.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print(f'[memory-topology-consolidator] --self-test FAIL: {exc}')
            sys.exit(1)
    try:
        nodes = _load_nodes()
        r = propose(nodes, catd=bool(args.catd))
        r['apply'] = bool(args.apply)
        r['dry_run'] = not args.apply
        if r.get('status') != 'insufficient_data':
            _atomic_write(OUT_PATH, r)
        print(json.dumps({'n_nodes': r.get('n_nodes'), 'n_pairs': r.get('n_pairs'), 'status': r.get('status'), 'catd': r.get('catd')}))
    except Exception:
        pass


if __name__ == '__main__':
    main()
