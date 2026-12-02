#!/usr/bin/env python3
"""external-research-feeder.py — Stage 8: ingest external research scan into ideas queue.

Reads cache/research/external-research-scan-latest.json, gates items, and appends
qualifying rows onto cs-ideas-queue.json (deduped by title).

Usage:
  python3 external-research-feeder.py [--dry-run] [--self-test]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

CACHE_DIR = _hermes_root / "cache" / "research"
SCAN_PATH = CACHE_DIR / "external-research-scan-latest.json"
IDEAS_PATH = CACHE_DIR / "cs-ideas-queue.json"

AVG_SCORE_MIN = 4.0


def _atomic_write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(str(tmp), str(path))


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return None


def _nonempty(val) -> bool:
    return bool(str(val or "").strip())


def _avg_score(raw: dict) -> float:
    v = raw.get("avg_score")
    if v in (None, ""):
        # fall back to mean of component scores if present
        parts = []
        for k in ("score_value", "score_feasibility", "score_attach"):
            if raw.get(k) not in (None, ""):
                try:
                    parts.append(float(raw[k]))
                except (TypeError, ValueError):
                    pass
        if parts:
            v = sum(parts) / len(parts)
        else:
            return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _slot(raw: dict) -> str:
    for key in ("hermes_slot", "component_target", "artifact_name", "hermes_artifact"):
        v = str(raw.get(key) or "").strip()
        if v:
            return v
    return ""


def _title(raw: dict) -> str:
    return str(raw.get("title") or raw.get("source_title") or "").strip()


def _scan_items(data) -> list:
    if data is None:
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        seq = data.get("items") or data.get("ideas") or []
        if isinstance(seq, list):
            return [x for x in seq if isinstance(x, dict)]
    return []


def _passes_gate(raw: dict) -> bool:
    if _avg_score(raw) < AVG_SCORE_MIN:
        return False
    if not _nonempty(raw.get("given_when_then")):
        return False
    if not _slot(raw):
        return False
    if not _title(raw):
        return False
    return True


def _idea_from_scan(raw: dict) -> dict:
    avg = _avg_score(raw)
    conf = avg / 5.0 if avg > 1.0 else avg
    if conf < 0.0:
        conf = 0.0
    if conf > 1.0:
        conf = 1.0
    slot = _slot(raw)
    title = _title(raw)
    artifact = str(raw.get("artifact_name") or raw.get("hermes_artifact") or slot).strip()
    return {
        "math_structure": str(raw.get("theory_basis") or "").strip(),
        "hermes_artifact": artifact,
        "artifact_type": str(raw.get("source_type") or "skill").strip() or "skill",
        "implementation_sketch": str(raw.get("implementation_sketch") or "").strip(),
        "hermes_benefit": str(raw.get("theory_basis") or "").strip(),
        "null_reason": "",
        "source_title": title,
        "source_category": str(raw.get("source_type") or "external").strip(),
        "source_url": str(raw.get("source_url") or "").strip(),
        "given_when_then": str(raw.get("given_when_then") or "").strip(),
        "hermes_slot": str(raw.get("hermes_slot") or slot).strip(),
        "component_target": str(raw.get("component_target") or raw.get("hermes_slot") or slot).strip(),
        "artifact_name": artifact,
        "confidence": conf,
        "avg_score": avg,
    }


def _existing_ideas(path: Path) -> dict:
    data = _load_json(path)
    if isinstance(data, dict) and isinstance(data.get("ideas"), list):
        ideas = [x for x in data["ideas"] if isinstance(x, dict)]
        return {
            "last_updated": data.get("last_updated") or "",
            "total_ideas": data.get("total_ideas", len(ideas)),
            "ideas": ideas,
        }
    if isinstance(data, list):
        ideas = [x for x in data if isinstance(x, dict)]
        return {"last_updated": "", "total_ideas": len(ideas), "ideas": ideas}
    return {"last_updated": "", "total_ideas": 0, "ideas": []}


def _title_key(idea: dict) -> str:
    t = str(idea.get("source_title") or idea.get("title") or "").strip().lower()
    return t


def feed(scan_path: Path, ideas_path: Path, dry_run: bool = False) -> tuple[int, int]:
    data = _load_json(scan_path)
    items = _scan_items(data)
    existing = _existing_ideas(ideas_path)
    known = {_title_key(i) for i in existing["ideas"] if _title_key(i)}
    ingested = 0
    skipped = 0
    new_ideas = list(existing["ideas"])

    for raw in items:
        title = _title(raw)
        key = title.strip().lower()
        if key and key in known:
            skipped += 1
            continue
        if not _passes_gate(raw):
            skipped += 1
            continue
        idea = _idea_from_scan(raw)
        new_ideas.append(idea)
        if key:
            known.add(key)
        ingested += 1

    if not dry_run and ingested:
        payload = {
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "total_ideas": len(new_ideas),
            "ideas": new_ideas,
        }
        _atomic_write(ideas_path, payload)
    elif not dry_run and not ideas_path.exists():
        payload = {
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "total_ideas": len(new_ideas),
            "ideas": new_ideas,
        }
        _atomic_write(ideas_path, payload)

    return ingested, skipped


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix=f"erf-{uuid.uuid4().hex[:8]}-"))
    try:
        scan = td / "external-research-scan-latest.json"
        ideas = td / "cs-ideas-queue.json"

        # Missing scan: 0/0
        n, m = feed(scan, ideas)
        assert (n, m) == (0, 0)

        # Malformed scan
        scan.write_text("not-json", encoding="utf-8")
        n, m = feed(scan, ideas)
        assert (n, m) == (0, 0)

        good = {
            "title": "Queryable graph security",
            "source_url": "https://example.test/paper",
            "source_type": "academic",
            "theory_basis": "graph reachability",
            "hermes_slot": "security analyzer",
            "artifact_name": "graph_security_analyzer.py",
            "implementation_sketch": "Build a DAG and query it.",
            "score_value": 4,
            "score_feasibility": 4,
            "score_attach": 4,
            "avg_score": 4.0,
            "given_when_then": "Given a component graph When queried Then return threat paths.",
        }
        skip_score = {**good, "title": "Low score", "avg_score": 3.1}
        skip_gwt = {**good, "title": "No gwt", "given_when_then": ""}
        skip_slot = {**good, "title": "No slot", "hermes_slot": "", "artifact_name": "", "component_target": ""}
        _atomic_write(scan, [good, skip_score, skip_gwt, skip_slot])

        # Pre-existing idea with same title → skip as dup
        _atomic_write(ideas, {
            "last_updated": "",
            "total_ideas": 1,
            "ideas": [{"source_title": "Queryable graph security", "hermes_artifact": "old.py"}],
        })
        n, m = feed(scan, ideas)
        assert n == 0, (n, m)
        assert m == 4

        # Fresh ideas file: one ingest, three skips
        ideas.unlink()
        n, m = feed(scan, ideas)
        assert n == 1, (n, m)
        assert m == 3
        loaded = json.loads(ideas.read_text())
        assert loaded["total_ideas"] == 1
        idea = loaded["ideas"][0]
        assert idea["source_title"] == "Queryable graph security"
        assert idea["given_when_then"]
        assert idea["hermes_slot"]
        assert 0.0 <= float(idea["confidence"]) <= 1.0

        # Second run: duplicate skip
        n2, m2 = feed(scan, ideas)
        assert n2 == 0
        assert m2 == 4

        # Empty list
        _atomic_write(scan, [])
        n, m = feed(scan, ideas)
        assert (n, m) == (0, 0)

        print("[external-research-feeder] --self-test PASS")
        return 0
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main() -> None:
    pa = argparse.ArgumentParser(description="Ingest external research scan into cs-ideas-queue")
    pa.add_argument("--self-test", action="store_true")
    pa.add_argument("--dry-run", action="store_true")
    args = pa.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print(f"[external-research-feeder] --self-test FAIL: {exc}", file=sys.stderr)
            sys.exit(1)

    if not _hermes_base.is_dir():
        print(f"ERROR: HERMES_HOME={_hermes_base} does not exist", file=sys.stderr)
        sys.exit(2)

    n, m = feed(SCAN_PATH, IDEAS_PATH, dry_run=args.dry_run)
    print(f"[external-research-feeder] {n} items ingested, {m} skipped")


if __name__ == "__main__":
    main()
