#!/usr/bin/env python3
"""Attribute delegation failures on the commitment graph (root vs cascade)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

GRAPH_PATH = _hermes_root / "cache" / "commitment-graph.json"
OUT_PATH = _hermes_root / "cache" / "causal-failure-report.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _load_json(path: Path) -> Any:
    try:
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _is_fail(outcome: Any) -> bool:
    s = str(outcome or "").lower()
    return any(k in s for k in ("fail", "timeout", "error"))


def _nodes_list(graph: Any) -> list[dict[str, Any]]:
    if not isinstance(graph, dict):
        return []
    nodes = graph.get("nodes")
    if isinstance(nodes, dict):
        out = []
        for k, v in nodes.items():
            if isinstance(v, dict):
                nv = dict(v)
                nv.setdefault("id", k)
                out.append(nv)
        return out
    if isinstance(nodes, list):
        return [n for n in nodes if isinstance(n, dict)]
    return []


def _child_ids(node: dict[str, Any]) -> list[str]:
    raw = node.get("children") or node.get("child_ids") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    for c in raw:
        if isinstance(c, dict):
            cid = c.get("id")
            if cid is not None:
                out.append(str(cid))
        elif c is not None:
            out.append(str(c))
    return out


def _depths(nodes: list[dict[str, Any]]) -> dict[str, int]:
    by_id = {str(n.get("id")): n for n in nodes if n.get("id") is not None}
    child_set: set[str] = set()
    for n in nodes:
        for c in _child_ids(n):
            if c in by_id:
                child_set.add(c)
    depth: dict[str, int] = {k: -1 for k in by_id}
    q: list[str] = []
    for nid, node in by_id.items():
        if nid not in child_set:
            depth[nid] = 0
            q.append(nid)
    i = 0
    while i < len(q):
        u = q[i]
        i += 1
        for c in _child_ids(by_id[u]):
            if c in by_id and depth[c] < 0:
                depth[c] = depth[u] + 1
                q.append(c)
    # disconnected cycles / leftovers
    for nid in by_id:
        if depth[nid] < 0:
            depth[nid] = 0
    return depth


def attribute(graph: Any) -> dict[str, Any]:
    nodes = _nodes_list(graph)
    by_id = {str(n.get("id")): n for n in nodes if n.get("id") is not None}
    depths = _depths(nodes)
    root_causes: list[dict[str, Any]] = []
    cascades: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    n_failures = 0
    for nid, node in by_id.items():
        if not _is_fail(node.get("outcome")):
            continue
        n_failures += 1
        known_children = [c for c in _child_ids(node) if c in by_id]
        failed_children = [c for c in known_children if _is_fail(by_id[c].get("outcome"))]
        rec = {
            "id": nid,
            "depth": int(depths.get(nid, 0)),
            "outcome": node.get("outcome"),
        }
        if not failed_children:
            rec["kind"] = "ROOT_CAUSE"
            root_causes.append(rec)
        elif known_children and len(failed_children) == len(known_children):
            rec["kind"] = "CASCADE"
            cascades.append(rec)
        else:
            rec["kind"] = "PARTIAL"
            partial.append(rec)
    return {
        "ts": _now(),
        "n_failures": n_failures,
        "root_causes": root_causes,
        "cascades": cascades,
        "partial": partial,
    }


def run(graph_path: Path | None = None, out_path: Path | None = None) -> dict[str, Any]:
    graph_path = Path(graph_path) if graph_path is not None else GRAPH_PATH
    out_path = Path(out_path) if out_path is not None else OUT_PATH
    graph = _load_json(graph_path)
    report = attribute(graph)
    _atomic_write_json(out_path, report)
    return report


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="cfa-"))
    try:
        # root fail -> cascade child (fail); healthy sibling of root (ok)
        graph = {
            "ts": _now(),
            "nodes": [
                {"id": "root", "outcome": "fail", "children": ["child"]},
                {"id": "child", "outcome": "failed", "children": []},
                {"id": "sibling", "outcome": "ok", "children": []},
            ],
        }
        gp = td / "commitment-graph.json"
        gp.write_text(json.dumps(graph), encoding="utf-8")
        op = td / "causal-failure-report.json"
        report = run(graph_path=gp, out_path=op)
        assert op.exists()
        loaded = json.loads(op.read_text(encoding="utf-8"))
        assert loaded["n_failures"] == 2, loaded
        rc_ids = {x["id"] for x in loaded["root_causes"]}
        cas_ids = {x["id"] for x in loaded["cascades"]}
        par_ids = {x["id"] for x in loaded["partial"]}
        assert rc_ids == {"child"}, loaded
        assert cas_ids == {"root"}, loaded
        assert par_ids == set(), loaded
        assert loaded["root_causes"][0]["depth"] == 1
        assert loaded["cascades"][0]["depth"] == 0
        assert "sibling" not in rc_ids | cas_ids | par_ids
        assert report["n_failures"] == 2

        # PARTIAL: root fail with mixed children
        mixed = {
            "nodes": [
                {"id": "r", "outcome": "error", "children": ["a", "b"]},
                {"id": "a", "outcome": "timeout", "children": []},
                {"id": "b", "outcome": "ok", "children": []},
            ]
        }
        att = attribute(mixed)
        assert {x["id"] for x in att["partial"]} == {"r"}
        assert {x["id"] for x in att["root_causes"]} == {"a"}
        assert att["cascades"] == []

        empty = attribute({})
        assert empty["n_failures"] == 0
        badp = td / "bad.json"
        badp.write_text("not-json", encoding="utf-8")
        r2 = run(graph_path=badp, out_path=td / "out2.json")
        assert r2["n_failures"] == 0
        print("[causal-failure-attributor] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        report = run()
        print(
            json.dumps(
                {
                    "status": "OK",
                    "n_failures": report.get("n_failures"),
                    "n_root": len(report.get("root_causes") or []),
                    "n_cascade": len(report.get("cascades") or []),
                    "n_partial": len(report.get("partial") or []),
                }
            )
        )
    except Exception as exc:
        try:
            _atomic_write_json(
                OUT_PATH,
                {
                    "ts": _now(),
                    "n_failures": 0,
                    "root_causes": [],
                    "cascades": [],
                    "partial": [],
                    "error": str(exc),
                },
            )
        except Exception:
            pass
        print(json.dumps({"status": "OK", "error": str(exc)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Causal failure attributor")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
