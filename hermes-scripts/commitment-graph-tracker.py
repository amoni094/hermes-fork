#!/usr/bin/env python3
"""RCM commitment graph: recursive delegation with explicit lifecycle.

Reads delegation transcript logs, builds a parent/child graph from
task-N.log filenames within each deleg_* directory.

Usage:
  python3 commitment-graph-tracker.py
  python3 commitment-graph-tracker.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone, UTC
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

LIVE_DIR = _hermes_root / "cache" / "delegation" / "live"
OUT_PATH = _hermes_root / "cache" / "commitment-graph.json"
TASK_RE = re.compile(r"^task-(\d+)\.log$")

# RCP (Responsibility Control Protocol) phases — arXiv:2610.21243
ESTABLISH = "ESTABLISH"
MANAGE = "MANAGE"
TERMINATE = "TERMINATE"
RCP_PHASES = (ESTABLISH, MANAGE, TERMINATE)

_DONE = frozenset(("ok", "done", "completed", "success"))
_FAIL = frozenset(("failed", "error"))
_ACTIVE = frozenset(("running", "pending"))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _parse_started(text: str) -> float | None:
    m = re.search(r'"started"\s*:\s*"([^"]+)"', text)
    if not m:
        m = re.search(r"started:\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})", text)
    if not m:
        return None
    raw = m.group(1).replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(raw[:26], fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return None


def _outcome_from_manifest(man: dict) -> str:
    tasks = man.get("tasks") or []
    statuses = [str(t.get("status") or "").lower() for t in tasks if isinstance(t, dict)]
    if not statuses:
        return str(man.get("status") or "unknown")
    if any(s in ("failed", "error") for s in statuses):
        return "failed"
    if any(s in ("running", "pending") for s in statuses):
        return "running"
    if all(s in ("ok", "done", "completed", "success") for s in statuses):
        return "ok"
    return statuses[0] or "unknown"


def _duration_s(dpath: Path, man: dict) -> float:
    logs = list(dpath.glob("task-*.log"))
    if not logs:
        return 0.0
    mtimes = [p.stat().st_mtime for p in logs]
    started = None
    if man:
        raw = man.get("started")
        if isinstance(raw, str):
            started = _parse_started(json.dumps({"started": raw}))
    if started is None:
        started = min(p.stat().st_ctime for p in logs)
    return max(0.0, max(mtimes) - float(started))


def _task_status(task: dict) -> str:
    return str(task.get("status") or "").lower()


def _obligation_id(task: dict, index: int) -> str:
    for key in ("obligation", "obligation_id", "id", "name"):
        val = task.get(key)
        if val:
            return str(val)
    return f"task-{index}"


def rcp_phase_for(outcome: str, task_statuses: list[str]) -> str:
    """Default ESTABLISH; MANAGE when a child has started; TERMINATE when done."""
    oc = (outcome or "").lower()
    if oc in _DONE or oc in _FAIL:
        return TERMINATE
    started = any(s in _ACTIVE or s in _DONE or s in _FAIL for s in task_statuses)
    if started or oc in _ACTIVE:
        if task_statuses and all(s in _DONE or s in _FAIL for s in task_statuses):
            return TERMINATE
        return MANAGE
    return ESTABLISH


def _index_parent_of(graph: dict) -> dict[str, str]:
    parent_of: dict[str, str] = {}
    for mapping in (graph.get("parent_of") or {},):
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if k and v:
                    parent_of[str(k)] = str(v)
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id") or "")
        for child in node.get("children") or []:
            parent_of[str(child)] = nid
        for edge in node.get("edges") or []:
            if isinstance(edge, dict) and edge.get("child_id"):
                parent_of[str(edge["child_id"])] = nid
    return parent_of


def _node_by_id(graph: dict, nid: str) -> dict | None:
    for node in graph.get("nodes") or []:
        if isinstance(node, dict) and str(node.get("id") or "") == nid:
            return node
    return None


def propagate_obligation_update(graph: dict, child_id: str, status: str) -> dict:
    """Walk the commitment graph upward; mark each ancestor's pending_obligations updated.

    Invariant (RCM): when A delegates to B, A retains upstream responsibility even
    though B locally orchestrates. Child completion/failure updates the parent.
    """
    parent_of = _index_parent_of(graph)
    seen: set[str] = set()
    current = str(child_id)
    while current in parent_of and current not in seen:
        seen.add(current)
        parent_id = parent_of[current]
        parent = _node_by_id(graph, parent_id)
        if parent is None:
            break
        pending = parent.setdefault("pending_obligations", [])
        if not isinstance(pending, list):
            pending = []
            parent["pending_obligations"] = pending
        marked = False
        for ob in pending:
            if isinstance(ob, dict) and str(ob.get("child_id") or "") == str(child_id):
                ob["status"] = status
                ob["updated"] = True
                marked = True
        if not marked:
            pending.append({
                "child_id": str(child_id),
                "status": status,
                "updated": True,
            })
        parent["obligation_updated"] = True
        current = parent_id
    return graph


def merge_obligation_sets(sets: list[set[str]]) -> tuple[set[str], bool]:
    """Merge independent parallel obligation sets; overlap is a conflict."""
    merged: set[str] = set()
    conflict = False
    seen: set[str] = set()
    for s in sets:
        overlap = seen & s
        if overlap:
            conflict = True
        seen |= s
        merged |= s
    return merged, conflict


def build_graph(live_dir: Path) -> dict:
    nodes: list[dict] = []
    n_edges = 0
    if not live_dir.exists():
        return {"ts": _now(), "n_delegations": 0, "n_edges": 0, "nodes": []}
    for dpath in sorted(p for p in live_dir.iterdir() if p.is_dir() and p.name.startswith("deleg_")):
        deleg_id = dpath.name
        man: dict = {}
        mp = dpath / "manifest.json"
        if mp.exists():
            try:
                man = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                man = {}
        tasks: list[tuple[int, Path]] = []
        for p in dpath.iterdir():
            m = TASK_RE.match(p.name)
            if m:
                tasks.append((int(m.group(1)), p))
        tasks.sort()
        children = [f"{deleg_id}/task-{n}" for n, _ in tasks if n > 0]
        n_edges += len(children)
        man_tasks = [t for t in (man.get("tasks") or []) if isinstance(t, dict)]
        status_by_index: dict[int, str] = {}
        obl_by_index: dict[int, str] = {}
        for t in man_tasks:
            try:
                idx = int(t.get("index"))
            except (TypeError, ValueError):
                continue
            status_by_index[idx] = _task_status(t)
            obl_by_index[idx] = _obligation_id(t, idx)
        child_statuses = [status_by_index.get(n, "") for n, _ in tasks if n > 0]
        n_active = sum(1 for s in child_statuses if s in _ACTIVE)
        parallel = n_active > 1
        edges: list[dict] = []
        obl_sets: list[set[str]] = []
        pending: list[dict] = []
        for n, _ in tasks:
            if n <= 0:
                continue
            cid = f"{deleg_id}/task-{n}"
            st = status_by_index.get(n, "")
            oid = obl_by_index.get(n, f"task-{n}")
            independent = {oid}
            obl_sets.append(independent)
            edges.append({
                "child_id": cid,
                "PARALLEL": parallel,
                "obligations": sorted(independent),
                "status": st,
                "upstream_responsible": deleg_id,
            })
            pending.append({
                "child_id": cid,
                "obligation": oid,
                "status": st,
                "updated": False,
            })
        _, conflict = merge_obligation_sets(obl_sets)
        outcome = _outcome_from_manifest(man)
        phase = rcp_phase_for(outcome, child_statuses)
        nodes.append({
            "id": deleg_id,
            "outcome": outcome,
            "duration_s": round(_duration_s(dpath, man), 3),
            "children": children,
            "upstream_responsible": deleg_id,
            "pending_obligations": pending,
            "phase": phase,
            "edges": edges,
            "obligation_conflict": conflict,
            "obligation_updated": False,
        })
    parent_of: dict[str, str] = {}
    for node in nodes:
        for child in node.get("children") or []:
            parent_of[str(child)] = str(node["id"])
    graph = {
        "ts": _now(),
        "n_delegations": len(nodes),
        "n_edges": n_edges,
        "nodes": nodes,
        "parent_of": parent_of,
    }
    for node in nodes:
        for edge in node.get("edges") or []:
            st = str(edge.get("status") or "").lower()
            if st in _DONE or st in _FAIL:
                propagate_obligation_update(graph, str(edge.get("child_id") or ""), st)
    return graph


def _self_test() -> int:
    import tempfile
    import time as _t
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        d = root / "deleg_testhash"
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps({
            "delegation_id": "deleg_testhash",
            "started": "2026-01-01 00:00:00",
            "tasks": [
                {"index": 0, "status": "ok"},
                {"index": 1, "status": "ok"},
                {"index": 2, "status": "ok"},
            ],
        }), encoding="utf-8")
        for i in range(3):
            p = d / f"task-{i}.log"
            p.write_text(f"supervisor line {i}\nworker body {i}\n", encoding="utf-8")
            _t.sleep(0.01)
        g = build_graph(root)
        assert g["n_delegations"] == 1, g
        assert g["n_edges"] == 2, g
        node = g["nodes"][0]
        assert node["id"] == "deleg_testhash"
        assert node["outcome"] == "ok"
        assert node["children"] == ["deleg_testhash/task-1", "deleg_testhash/task-2"]
        assert node["upstream_responsible"] == "deleg_testhash"
        assert node["phase"] == TERMINATE
        assert ESTABLISH and MANAGE and TERMINATE
        empty = build_graph(root / "missing")
        assert empty["n_delegations"] == 0
        d2 = root / "deleg_parallel"
        d2.mkdir()
        (d2 / "manifest.json").write_text(json.dumps({
            "delegation_id": "deleg_parallel",
            "tasks": [
                {"index": 0, "status": "ok"},
                {"index": 1, "status": "running", "obligation": "obl-a"},
                {"index": 2, "status": "running", "obligation": "obl-b"},
            ],
        }), encoding="utf-8")
        for i in range(3):
            (d2 / f"task-{i}.log").write_text(f"body {i}\n", encoding="utf-8")
        g2 = build_graph(root)
        par = next(n for n in g2["nodes"] if n["id"] == "deleg_parallel")
        assert par["phase"] == MANAGE
        assert par["upstream_responsible"] == "deleg_parallel"
        assert all(e["PARALLEL"] is True for e in par["edges"])
        assert par["obligation_conflict"] is False
        nested = {
            "nodes": [
                {"id": "A", "children": ["B"], "pending_obligations": [], "upstream_responsible": "A"},
                {"id": "B", "children": ["C"], "pending_obligations": [], "upstream_responsible": "A"},
            ],
            "parent_of": {"B": "A", "C": "B"},
        }
        propagate_obligation_update(nested, "C", "failed")
        a_node = next(n for n in nested["nodes"] if n["id"] == "A")
        b_node = next(n for n in nested["nodes"] if n["id"] == "B")
        assert a_node["obligation_updated"] is True
        assert b_node["obligation_updated"] is True
        assert any(o.get("updated") for o in a_node["pending_obligations"])
        _merged, conflict = merge_obligation_sets([{"x"}, {"x"}])
        assert conflict is True
        print(json.dumps({"self_test": "ok", "n_delegations": g["n_delegations"], "n_edges": g["n_edges"]}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RCM commitment graph tracker")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--live-dir", type=str, default="")
    ap.add_argument("--output", type=str, default="")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        live = Path(args.live_dir) if args.live_dir else LIVE_DIR
        g = build_graph(live)
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, g)
        print(json.dumps({"ts": g["ts"], "n_delegations": g["n_delegations"], "n_edges": g["n_edges"]}))
    except Exception as e:
        print(json.dumps({"ts": _now(), "error": str(e), "n_delegations": 0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
