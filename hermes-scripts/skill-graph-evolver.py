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
from datetime import datetime, timezone, UTC

CACHE = _hermes_root / 'cache'
CALIB_LOG = CACHE / 'calibration-log.jsonl'
GRAPH_PATH = CACHE / 'skill-graph.json'
_NON_SKILLS = frozenset({
    '', 'MISSING', 'ue_blackbox', 'L1', 'L2', 'L3', 'unknown', 'None', 'null',
})

MAX_EVOLUTION_ROUNDS = 1
"""arXiv:2609.08228: evolution beyond round 1 plateaus then reverses; do not loop the evolver across sessions without held-out transfer eval."""
# Retract an avoid-edge ONLY after repeated successful co-use (not just one success).
CO_USE_RETRACT_THRESHOLD = 3
EDGE_WEIGHT_ATTENUATION = 0.1
UNDER_RANK_CUTOFF = 3  # top-3; ranks strictly below this are UNDER_RANKED


def _now() -> str:
    return datetime.now(UTC).isoformat()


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


def _canon_pair(a: str, b: str) -> tuple[str, str]:
    a, b = str(a), str(b)
    return (a, b) if a < b else (b, a)


def _safe_int(val, default: int = 0) -> int:
    try:
        n = int(val)
        if n != n:  # NaN
            return default
        return n
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(val, default: float = 1.0) -> float:
    try:
        x = float(val)
        if x != x or x in (float('inf'), float('-inf')):
            return default
        return x
    except (TypeError, ValueError, OverflowError):
        return default


def _is_avoid_edge(e: dict) -> bool:
    if e.get('avoid') is True:
        return True
    rel = str(e.get('relation') or e.get('type') or e.get('kind') or '').lower()
    return rel in ('avoid', 'avoid-edge', 'avoid_edge')


def _is_predicted_edge(e: dict) -> bool:
    if e.get('predicted') is True:
        return True
    rel = str(e.get('relation') or e.get('type') or e.get('kind') or '').lower()
    return rel in ('semantic', 'predicted')


def _record_success(rec: dict) -> bool:
    if rec.get('success') is True or rec.get('correct') is True or rec.get('used') is True:
        return True
    ao = rec.get('actual_outcome')
    return ao in (1, True, '1', 'success')


def _record_rank(rec: dict, skill: str) -> int | None:
    for key in ('rank', 'retrieval_rank', 'skill_rank', 'position'):
        if rec.get(key) is None:
            continue
        r = _safe_int(rec.get(key), default=0)
        if r > 0:
            return r
    ranked = rec.get('ranked') or rec.get('retrieved') or rec.get('skills')
    if isinstance(ranked, list) and skill:
        names = []
        for item in ranked:
            if isinstance(item, str):
                names.append(item.strip())
            elif isinstance(item, dict):
                nm = item.get('skill') or item.get('name') or item.get('id')
                if isinstance(nm, str):
                    names.append(nm.strip())
        if skill in names:
            return names.index(skill) + 1
    return None


def load_skill_usage_stats(calib_path: Path) -> dict[str, dict]:
    """Per-skill retrieval rank + successful-use flags for node-description updates."""
    stats: dict[str, dict] = {}
    if not calib_path.exists():
        return stats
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
                skill = _skill_from_entry(rec)
                if not skill:
                    continue
                st = stats.setdefault(skill, {
                    'retrieved': False,
                    'used_success': False,
                    'best_rank': None,
                })
                st['retrieved'] = True
                if _record_success(rec):
                    st['used_success'] = True
                rank = _record_rank(rec, skill)
                if rank is not None:
                    prev = st['best_rank']
                    st['best_rank'] = rank if prev is None else min(prev, rank)
    except OSError:
        return stats
    return stats


def apply_frozen_retriever_updates(
    existing: dict,
    result: dict,
    co_use: dict[tuple[str, str], int],
    usage: dict[str, dict],
) -> dict:
    """SE-GoS frozen-retriever updates (arXiv:2609.08228): topology, edge-weight, node-description."""
    avoid_map: dict[tuple[str, str], dict] = {}
    predicted_map: dict[tuple[str, str], dict] = {}
    prev_edge_weight: dict[tuple[str, str], float] = {}
    for e in existing.get('edges') or []:
        if not isinstance(e, dict):
            continue
        a, b = str(e.get('src') or ''), str(e.get('dst') or '')
        if not a or not b or a == b:
            continue
        key = _canon_pair(a, b)
        if e.get('edge_weight') is not None:
            prev_edge_weight[key] = max(0.0, _safe_float(e.get('edge_weight'), 1.0))
        if _is_avoid_edge(e):
            avoid_map[key] = e
        if _is_predicted_edge(e):
            predicted_map[key] = e
            if key not in prev_edge_weight:
                prev_edge_weight[key] = max(0.0, _safe_float(e.get('edge_weight'), 1.0))

    new_edges: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for e in result.get('edges') or []:
        if not isinstance(e, dict):
            continue
        a, b = str(e.get('src') or ''), str(e.get('dst') or '')
        if not a or not b or a == b:
            continue
        key = _canon_pair(a, b)
        seen.add(key)
        cuc = _safe_int(co_use.get(key, e.get('weight') or 0), 0)
        ew = prev_edge_weight.get(key, 1.0)
        out = dict(e)
        out['src'], out['dst'] = key
        out['co_use_count'] = cuc
        out['edge_weight'] = max(0.0, float(ew))
        if key in avoid_map:
            if cuc >= CO_USE_RETRACT_THRESHOLD:
                out['avoid'] = False
                out['avoid_retracted'] = True
                if out.get('relation') in ('avoid', 'avoid-edge', 'avoid_edge'):
                    out['relation'] = 'co_use'
            else:
                out['relation'] = 'avoid'
                out['avoid'] = True
        new_edges.append(out)

    # Soft-attenuate unsupported semantic/predicted edges (not hard-delete).
    for key, e in predicted_map.items():
        cuc = _safe_int(co_use.get(key, 0), 0)
        ew = prev_edge_weight.get(key, max(0.0, _safe_float(e.get('edge_weight'), 1.0)))
        if cuc == 0:
            ew = max(0.0, ew - EDGE_WEIGHT_ATTENUATION)
        if key in seen:
            for out in new_edges:
                ok = _canon_pair(out.get('src') or '', out.get('dst') or '')
                if ok == key:
                    out['predicted'] = True
                    out['co_use_count'] = cuc
                    out['edge_weight'] = ew
                    break
            continue
        a, b = key
        new_edges.append({
            'src': a,
            'dst': b,
            'weight': _safe_int(e.get('weight'), 0),
            'co_use_count': cuc,
            'edge_weight': ew,
            'predicted': True,
            'relation': str(e.get('relation') or 'semantic'),
        })
        seen.add(key)

    # Carry unretracted avoid-edges that had no co-use this cycle.
    for key, e in avoid_map.items():
        cuc = _safe_int(co_use.get(key, 0), 0)
        if cuc >= CO_USE_RETRACT_THRESHOLD:
            continue
        if key in seen:
            continue
        a, b = key
        new_edges.append({
            'src': a,
            'dst': b,
            'weight': _safe_int(e.get('weight'), 0),
            'co_use_count': cuc,
            'edge_weight': prev_edge_weight.get(key, max(0.0, _safe_float(e.get('edge_weight'), 1.0))),
            'relation': 'avoid',
            'avoid': True,
        })
        seen.add(key)

    nodes: list[dict] = []
    for n in result.get('nodes') or []:
        item: dict = {}
        if isinstance(n, dict):
            nid = str(n.get('id') or '')
            item.update(n)
        elif isinstance(n, str):
            nid = n
            item['id'] = n
        else:
            continue
        st = usage.get(nid) or {}
        rank = st.get('best_rank')
        used_ok = bool(st.get('used_success'))
        retrieved = bool(st.get('retrieved')) or used_ok
        if retrieved and used_ok and rank is not None and rank > UNDER_RANK_CUTOFF:
            item['rank_status'] = 'UNDER_RANKED'
            item['description_update_candidate'] = True
        else:
            item['description_update_candidate'] = False
        nodes.append(item)

    out_graph = dict(result)
    out_graph['edges'] = new_edges
    out_graph['nodes'] = nodes
    out_graph['n_nodes'] = len(nodes)
    out_graph['n_edges'] = len(new_edges)
    prev_round = _safe_int(existing.get('evolution_round'), 0)
    out_graph['evolution_round'] = min(prev_round + 1, MAX_EVOLUTION_ROUNDS)
    out_graph['max_evolution_rounds'] = MAX_EVOLUTION_ROUNDS
    return out_graph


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
        edges.append({
            'src': a,
            'dst': b,
            'weight': int(w),
            'co_use_count': int(w),
            'edge_weight': 1.0,
        })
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
    prev = _load_graph(graph_path)
    usage = load_skill_usage_stats(calib_path)
    result = apply_frozen_retriever_updates(prev, result, weights, usage)
    _atomic_write(graph_path, result)
    n_sessions = len(by_sess)
    print(f'[skill-graph-evolver] {n_sessions} sessions processed, {n_updated} edges updated/added')
    result['_sessions'] = n_sessions
    result['_edges_updated'] = n_updated
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix=f'sge-{uuid.uuid4().hex[:8]}-'))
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
        assert len(undirected) == 2, f'expected 2 edges, got {undirected}'
        assert tuple(sorted(('alpha', 'beta'))) in undirected
        assert tuple(sorted(('beta', 'gamma'))) in undirected
        assert r['_sessions'] == 3
        g = json.loads(graph.read_text(encoding='utf-8'))
        assert g['n_edges'] == 2
        for e in r['edges']:
            assert 'edge_weight' in e
            assert 'co_use_count' in e
        assert MAX_EVOLUTION_ROUNDS == 1
        assert CO_USE_RETRACT_THRESHOLD == 3
        # Topology: avoid-edge retracts only after co_use_count >= 3
        avoid_prev = {
            'nodes': [{'id': 'alpha'}, {'id': 'beta'}],
            'edges': [{
                'src': 'alpha', 'dst': 'beta', 'relation': 'avoid', 'avoid': True,
                'edge_weight': 1.0, 'weight': 0,
            }],
            'evolution_round': 0,
        }
        one = apply_frozen_retriever_updates(
            avoid_prev,
            {'nodes': [{'id': 'alpha', 'degree': 1}, {'id': 'beta', 'degree': 1}],
             'edges': [{'src': 'alpha', 'dst': 'beta', 'weight': 1}]},
            {('alpha', 'beta'): 1},
            {},
        )
        avoid_edges = [e for e in one['edges'] if e.get('avoid')]
        assert avoid_edges, 'avoid-edge must survive a single co-use'
        three = apply_frozen_retriever_updates(
            avoid_prev,
            {'nodes': [{'id': 'alpha', 'degree': 1}, {'id': 'beta', 'degree': 1}],
             'edges': [{'src': 'alpha', 'dst': 'beta', 'weight': 3}]},
            {('alpha', 'beta'): 3},
            {},
        )
        assert any(e.get('avoid_retracted') for e in three['edges'])
        assert not any(e.get('avoid') for e in three['edges'])
        # Edge-weight: predicted unused edge attenuates by 0.1, not deleted
        pred_prev = {
            'nodes': [{'id': 'x'}, {'id': 'y'}],
            'edges': [{
                'src': 'x', 'dst': 'y', 'predicted': True, 'relation': 'semantic',
                'edge_weight': 0.8, 'weight': 0,
            }],
        }
        att = apply_frozen_retriever_updates(
            pred_prev, {'nodes': [], 'edges': []}, {}, {},
        )
        pred = [e for e in att['edges'] if e.get('predicted')]
        assert len(pred) == 1
        assert abs(pred[0]['edge_weight'] - 0.7) < 1e-9
        # Node-description: used successfully but ranked below top-3
        desc = apply_frozen_retriever_updates(
            {'nodes': [], 'edges': []},
            {'nodes': [{'id': 'delta', 'degree': 0}], 'edges': []},
            {},
            {'delta': {'retrieved': True, 'used_success': True, 'best_rank': 5}},
        )
        delta = next(n for n in desc['nodes'] if n['id'] == 'delta')
        assert delta.get('rank_status') == 'UNDER_RANKED'
        assert delta.get('description_update_candidate') is True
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
            print(f'[skill-graph-evolver] --self-test FAIL: {exc}')
            sys.exit(1)
    try:
        evolve()
    except Exception as exc:
        print(f'[skill-graph-evolver] error: {exc}')
        sys.exit(1)


if __name__ == '__main__':
    main()
