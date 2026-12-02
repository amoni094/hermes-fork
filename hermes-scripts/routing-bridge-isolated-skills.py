#!/usr/bin/env python3
"""routing-bridge-isolated-skills.py — add sub-threshold bridges for isolated skills.

Skills with no incident edge at Jaccard/weight threshold 0.15 are isolated at
the operating cutoff. For each, find k=3 nearest neighbors by TF-IDF cosine on
skill-router-index descriptions and add synthetic edges of weight 0.14
(just below threshold) so walks can reach them without flipping the cutoff.

Writes:
  cache/skill-graph-bridged.json
  cache/skill-graph-bridge-report.json

Does not overwrite skill-graph.json.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

THRESHOLD = 0.15
BRIDGE_WEIGHT = 0.14
K_NN = 3
TOKEN_RE = re.compile(r"[a-z0-9]+")
STOP = frozenset(
    {
        "the", "and", "for", "with", "when", "use", "using", "from", "that",
        "this", "into", "over", "via", "not", "are", "was", "were", "has",
        "have", "been", "its", "their", "than", "then", "also", "only",
    }
)


def _cache_dir() -> Path:
    override = os.environ.get("HERMES_CACHE_DIR", "").strip()
    p = Path(override) if override else (_hermes_root / "cache")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, FileNotFoundError, json.JSONDecodeError):
        return default


def tokenize(text: str) -> list[str]:
    return [t for t in TOKEN_RE.findall((text or "").lower()) if len(t) > 2 and t not in STOP]


def edge_ends(e: dict) -> tuple[str, str, float] | None:
    if not isinstance(e, dict):
        return None
    a = e.get("src") or e.get("source") or e.get("u") or e.get("from")
    b = e.get("dst") or e.get("target") or e.get("v") or e.get("to")
    if not a or not b:
        return None
    try:
        w = float(e.get("weight", e.get("jaccard", 1.0)) or 0.0)
    except (TypeError, ValueError):
        w = 0.0
    return str(a), str(b), w


def node_id(n) -> str | None:
    if isinstance(n, str):
        return n
    if isinstance(n, dict):
        v = n.get("id") or n.get("name") or n.get("skill")
        return str(v) if v else None
    return None


def load_descriptions(index: dict) -> dict[str, str]:
    out = {}
    skills = index.get("skills") if isinstance(index, dict) else None
    if isinstance(skills, list):
        for s in skills:
            if not isinstance(s, dict) or not s.get("name"):
                continue
            name = str(s["name"])
            desc = str(s.get("description") or "")
            trig = s.get("triggers") or []
            if isinstance(trig, list):
                desc = desc + " " + " ".join(str(t) for t in trig)
            toks = s.get("tokens") or []
            if isinstance(toks, list) and not desc.strip():
                desc = " ".join(str(t) for t in toks)
            out[name] = desc
    elif isinstance(skills, dict):
        for name, s in skills.items():
            if isinstance(s, dict):
                out[str(name)] = str(s.get("description") or "")
            else:
                out[str(name)] = str(s)
    return out


def tfidf_vectors(docs: dict[str, str]) -> dict[str, dict[str, float]]:
    toks = {k: tokenize(v) for k, v in docs.items()}
    df: dict[str, int] = defaultdict(int)
    n = max(len(toks), 1)
    for ts in toks.values():
        for t in set(ts):
            df[t] += 1
    vecs: dict[str, dict[str, float]] = {}
    for name, ts in toks.items():
        tf: dict[str, int] = defaultdict(int)
        for t in ts:
            tf[t] += 1
        vec = {}
        for t, c in tf.items():
            idf = math.log((n + 1) / (df[t] + 1)) + 1.0
            # BM25-ish TF saturation
            tf_hat = (c * 2.5) / (c + 1.5)
            vec[t] = tf_hat * idf
        vecs[name] = vec
    return vecs


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    keys = set(a) & set(b)
    if not keys:
        return 0.0
    dot = sum(a[k] * b[k] for k in keys)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def jaccard(a: dict[str, float], b: dict[str, float]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union if union else 0.0


def nearest(name: str, vecs: dict[str, dict[str, float]], k: int, exclude: set[str]) -> list[tuple[str, float]]:
    """Always return up to k others so isolated skills still get bridges."""
    v = vecs.get(name) or {}
    scored = []
    for other, ov in vecs.items():
        if other == name or other in exclude:
            continue
        sc = cosine(v, ov)
        if sc <= 0:
            sc = 0.5 * jaccard(v, ov)
        scored.append((other, sc))
    scored.sort(key=lambda x: -x[1])
    return scored[:k]


def run(
    cache: Path | None = None,
    dry_run: bool = False,
    threshold: float = THRESHOLD,
    bridge_weight: float = BRIDGE_WEIGHT,
    k: int = K_NN,
) -> dict:
    cache = cache or _cache_dir()
    graph = _load_json(cache / "skill-graph.json", {})
    if not isinstance(graph, dict):
        graph = {}
    index = _load_json(cache / "skill-router-index.json", {})
    docs = load_descriptions(index if isinstance(index, dict) else {})
    nodes_in = list(graph.get("nodes") or [])
    edges_in = list(graph.get("edges") or [])
    node_ids = []
    seen_nodes = set()
    for n in nodes_in:
        nid = node_id(n)
        if nid and nid not in seen_nodes:
            seen_nodes.add(nid)
            node_ids.append(nid)
    adj = defaultdict(set)
    existing_pairs = set()
    for e in edges_in:
        ends = edge_ends(e)
        if not ends:
            continue
        a, b, w = ends
        existing_pairs.add((a, b))
        if w >= threshold:
            adj[a].add(b)
            adj[b].add(a)
    skills = list(docs.keys()) or list(node_ids)
    isolated = [s for s in skills if not adj.get(s)]
    vecs = tfidf_vectors(docs) if docs else {}
    new_edges = []
    bridged = []
    for iso in isolated:
        nns = nearest(iso, vecs, k, exclude=adj.get(iso, set()))
        added = []
        for nb, sc in nns:
            pair = (iso, nb)
            if pair in existing_pairs:
                added.append({"neighbor": nb, "sim": round(sc, 6), "existing": True})
                continue
            edge = {
                "src": iso,
                "dst": nb,
                "weight": bridge_weight,
                "synthetic": True,
                "bridge": True,
                "sim": round(sc, 6),
            }
            new_edges.append(edge)
            existing_pairs.add(pair)
            # undirected reverse for walk-based consumers
            rev = (nb, iso)
            if rev not in existing_pairs:
                new_edges.append(
                    {
                        "src": nb,
                        "dst": iso,
                        "weight": bridge_weight,
                        "synthetic": True,
                        "bridge": True,
                        "sim": round(sc, 6),
                    }
                )
                existing_pairs.add(rev)
            added.append({"neighbor": nb, "sim": round(sc, 6)})
        if added:
            bridged.append({"skill": iso, "neighbors": added})
            if iso not in seen_nodes:
                seen_nodes.add(iso)
                node_ids.append(iso)
            for item in added:
                nb = item["neighbor"]
                if nb not in seen_nodes:
                    seen_nodes.add(nb)
                    node_ids.append(nb)
    out_nodes = []
    for nid in node_ids:
        # preserve original node objects when possible
        found = None
        for n in nodes_in:
            if node_id(n) == nid:
                found = n
                break
        out_nodes.append(found if found is not None else {"id": nid, "degree": 0})
    out_edges = list(edges_in) + new_edges
    out_graph = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "routing-bridge-isolated-skills",
        "threshold": threshold,
        "bridge_weight": bridge_weight,
        "nodes": out_nodes,
        "edges": out_edges,
        "n_nodes": len(out_nodes),
        "n_edges": len(out_edges),
        "n_synthetic": len(new_edges),
    }
    report = {
        "ts": time.time(),
        "threshold": threshold,
        "bridge_weight": bridge_weight,
        "k": k,
        "n_isolated": len(isolated),
        "n_bridged": len(bridged),
        "n_synthetic_edges": len(new_edges),
        "bridged": bridged,
        "isolated": isolated,
    }
    if not dry_run:
        _atomic_write_json(cache / "skill-graph-bridged.json", out_graph)
        _atomic_write_json(cache / "skill-graph-bridge-report.json", report)
    return {
        "ok": True,
        "dry_run": dry_run,
        "n_isolated": len(isolated),
        "n_bridged": len(bridged),
        "n_synthetic_edges": len(new_edges),
        "n_nodes": out_graph["n_nodes"],
        "n_edges": out_graph["n_edges"],
        "bridged_preview": bridged[:8],
    }


def self_test() -> dict:
    failures = []
    try:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "skill-graph.json").write_text(
                json.dumps(
                    {
                        "nodes": [{"id": "alpha"}, {"id": "beta"}, {"id": "gamma"}],
                        "edges": [{"src": "alpha", "dst": "beta", "weight": 0.4}],
                    }
                )
            )
            (d / "skill-router-index.json").write_text(
                json.dumps(
                    {
                        "skills": [
                            {"name": "alpha", "description": "bandit routing reward update exp3 weights"},
                            {"name": "beta", "description": "bandit routing mixed strategy exp3"},
                            {"name": "gamma", "description": "queueing theory latency sojourn time"},
                            {"name": "delta", "description": "queueing sojourn waiting time latency model"},
                        ]
                    }
                )
            )
            dry = run(cache=d, dry_run=True)
            assert dry["n_isolated"] >= 2
            assert not (d / "skill-graph-bridged.json").exists()
            live = run(cache=d, dry_run=False)
            assert live["n_synthetic_edges"] >= 2
            g = json.loads((d / "skill-graph-bridged.json").read_text())
            syn = [e for e in g["edges"] if e.get("synthetic")]
            assert syn
            assert all(abs(e["weight"] - 0.14) < 1e-9 for e in syn)
            orig = json.loads((d / "skill-graph.json").read_text())
            assert len(orig["edges"]) == 1
            rpt = json.loads((d / "skill-graph-bridge-report.json").read_text())
            assert "bridged" in rpt
    except Exception as e:
        failures.append(f"bridge: {e}")
    try:
        with tempfile.TemporaryDirectory() as td:
            r = run(cache=Path(td), dry_run=False)
            assert r["ok"] is True
    except Exception as e:
        failures.append(f"missing: {e}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Bridge isolated skills with sub-threshold edges")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--threshold", type=float, default=THRESHOLD)
    ap.add_argument("--k", type=int, default=K_NN)
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r, indent=2))
        sys.exit(0 if r["self_test"] == "PASS" else 1)
    try:
        r = run(dry_run=args.dry_run, threshold=args.threshold, k=max(1, args.k))
        print(json.dumps(r, indent=2))
        sys.exit(0 if r.get("ok") else 1)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
