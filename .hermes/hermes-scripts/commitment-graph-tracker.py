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
from datetime import datetime, timezone
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

LIVE_DIR = _hermes_root / "cache" / "delegation" / "live"
OUT_PATH = _hermes_root / "cache" / "commitment-graph.json"
TASK_RE = re.compile(r"^task-(\d+)\.log$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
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
        nodes.append({
            "id": deleg_id,
            "outcome": _outcome_from_manifest(man),
            "duration_s": round(_duration_s(dpath, man), 3),
            "children": children,
        })
    return {
        "ts": _now(),
        "n_delegations": len(nodes),
        "n_edges": n_edges,
        "nodes": nodes,
    }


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
        empty = build_graph(root / "missing")
        assert empty["n_delegations"] == 0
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
