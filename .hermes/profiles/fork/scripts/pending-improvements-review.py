#!/usr/bin/env python3
"""pending-improvements-review.py — Gate spike/idea queues into IMPLEMENT items.

Reads research-cache queues produced by stages 2–5 (and optional external scan),
applies a confidence / GWT / target gate, writes a report, and drops one JSON
file per IMPLEMENT item into pending/ for the spike actuator.

Usage:
  python3 pending-improvements-review.py [--dry-run] [--self-test]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

CACHE_DIR = _hermes_root / "cache" / "research"
PENDING_DIR = _hermes_root / "pending"
REPORT_PATH = _hermes_root / "cache" / "pending-improvements-report.json"
SEEN_PATH = CACHE_DIR / "pending-improvements-seen.json"

CONFIDENCE_MIN = 0.65
QUEUE_FILES = (
    ("cs-spike-queue.json", "cs-spike"),
    ("math-spike-queue.json", "math-spike"),
    ("cs-ideas-queue.json", "cs-ideas"),
    ("math-interpretation-latest.json", "math-interp"),
    ("external-research-scan-latest.json", "external"),
)

_CONF_WORDS = {"high": 0.85, "medium": 0.70, "low": 0.40}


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


def _clip01(x: float) -> float:
    if x != x:  # NaN
        return 0.0
    if x < 0.0:
        return 0.0
    if x > 1.0:
        return 1.0
    return float(x)


def _as_confidence(raw) -> float:
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, str):
        mapped = _CONF_WORDS.get(raw.strip().lower())
        if mapped is not None:
            return mapped
        try:
            raw = float(raw)
        except (TypeError, ValueError):
            return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if val > 1.0:
        # 5-point scales (avg_score) map into [0, 1]
        if val <= 5.0:
            val = val / 5.0
        else:
            val = 1.0
    return _clip01(val)


def _nonempty(val) -> bool:
    return bool(str(val or "").strip())


def _title_hash(title: str) -> str:
    return hashlib.sha256(title.strip().lower().encode("utf-8")).hexdigest()[:16]


def _item_id(raw: dict, title: str) -> str:
    for key in ("id", "arxiv_id", "paper_id"):
        v = raw.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return _title_hash(title) if title.strip() else hashlib.sha256(repr(sorted(raw.items())).encode()).hexdigest()[:16]


def _gwt(raw: dict) -> str:
    direct = str(raw.get("given_when_then") or "").strip()
    if direct:
        return direct
    given = str(raw.get("given") or raw.get("spike_given") or "").strip()
    when = str(raw.get("when") or raw.get("spike_when") or "").strip()
    then = str(raw.get("then") or raw.get("spike_then") or "").strip()
    if given or when or then:
        parts = []
        if given:
            parts.append(given if given.lower().startswith("given") else f"Given {given}")
        if when:
            parts.append(when if when.lower().startswith("when") else f"When {when}")
        if then:
            parts.append(then if then.lower().startswith("then") else f"Then {then}")
        return " ".join(parts)
    return ""


def _slot(raw: dict) -> str:
    for key in ("hermes_slot", "component_target", "target", "hermes_analogue"):
        v = str(raw.get(key) or "").strip()
        if v:
            return v
    return ""


def _artifact_name(raw: dict) -> str:
    for key in ("artifact_name", "hermes_artifact", "artifact"):
        v = str(raw.get(key) or "").strip()
        if v:
            return v
    return _slot(raw)


def _title_of(raw: dict) -> str:
    for key in ("title", "source_title"):
        v = str(raw.get(key) or "").strip()
        if v:
            return v
    art = _artifact_name(raw)
    return art or ""


def _confidence_of(raw: dict) -> float:
    if raw.get("confidence") not in (None, ""):
        return _as_confidence(raw.get("confidence"))
    if raw.get("avg_score") not in (None, ""):
        return _as_confidence(raw.get("avg_score"))
    return 0.0


def _iter_raw_items(data, source: str):
    if data is None:
        return
    if isinstance(data, list):
        for it in data:
            if isinstance(it, dict):
                yield it
        return
    if not isinstance(data, dict):
        return
    if source == "cs-spike":
        seq = data.get("items") or []
    elif source == "math-spike":
        seq = list(data.get("pending_spikes") or []) + list(data.get("pending_optimizations") or [])
    elif source == "cs-ideas":
        seq = data.get("ideas") or data.get("items") or []
    elif source == "math-interp":
        seq = (
            list(data.get("spikes") or [])
            + list(data.get("optimizations") or [])
            + list(data.get("generated_ideas") or [])
            + list(data.get("items") or [])
        )
    elif source == "external":
        seq = data.get("items") or data.get("ideas") or []
    else:
        seq = data.get("items") or data.get("ideas") or []
    if isinstance(seq, list):
        for it in seq:
            if isinstance(it, dict):
                yield it


def _normalize(raw: dict, source: str) -> dict:
    title = _title_of(raw)
    iid = _item_id(raw, title)
    return {
        "id": iid,
        "title": title,
        "source": source,
        "artifact_name": _artifact_name(raw),
        "given_when_then": _gwt(raw),
        "confidence": _confidence_of(raw),
        "hermes_slot": _slot(raw),
        "component_target": _slot(raw),
    }


def _passes_gate(item: dict) -> bool:
    if item["confidence"] < CONFIDENCE_MIN:
        return False
    if not _nonempty(item.get("given_when_then")):
        return False
    if not (_nonempty(item.get("hermes_slot")) or _nonempty(item.get("component_target"))):
        return False
    return True


def _load_seen(path: Path) -> set:
    data = _load_json(path)
    if isinstance(data, dict):
        ids = data.get("ids") or data.get("seen") or []
        if isinstance(ids, list):
            return {str(x) for x in ids if x}
    if isinstance(data, list):
        return {str(x) for x in data if x}
    return set()


def _safe_pending_name(item_id: str) -> str:
    h = hashlib.sha256(item_id.encode("utf-8")).hexdigest()[:12]
    return f"impl-{h}.json"


def review(cache_dir: Path, pending_dir: Path, report_path: Path, seen_path: Path,
           dry_run: bool = False) -> dict:
    seen = _load_seen(seen_path)
    run_seen: set = set()
    items_out = []
    implement_count = 0
    skip_count = 0

    for fname, source in QUEUE_FILES:
        data = _load_json(cache_dir / fname)
        for raw in _iter_raw_items(data, source):
            norm = _normalize(raw, source)
            key = norm["id"] or _title_hash(norm["title"] or repr(raw))
            if key in seen or key in run_seen:
                norm["status"] = "SKIP"
                skip_count += 1
            elif _passes_gate(norm):
                norm["status"] = "IMPLEMENT"
                implement_count += 1
                run_seen.add(key)
            else:
                norm["status"] = "SKIP"
                skip_count += 1
            items_out.append({
                "id": norm["id"],
                "title": norm["title"],
                "status": norm["status"],
                "source": norm["source"],
                "artifact_name": norm["artifact_name"],
                "given_when_then": norm["given_when_then"],
                "confidence": norm["confidence"],
            })

    implement_items = [it for it in items_out if it["status"] == "IMPLEMENT"]
    report = {
        "ts": time.time(),
        "implement_count": implement_count,
        "skip_count": skip_count,
        "items": items_out,
        # Compat for spike-actuator.py / pipeline _count_implement
        "implement": implement_items,
        "ranked": [
            {**it, "recommendation": it["status"], "artifact": it.get("artifact_name") or "",
             "target": it.get("artifact_name") or "", "change_type": "script",
             "governance_required": False}
            for it in items_out
        ],
    }

    if not dry_run:
        pending_dir.mkdir(parents=True, exist_ok=True)
        for it in implement_items:
            payload = {
                **it,
                "status": "IMPLEMENT",
                "recommendation": "IMPLEMENT",
                "artifact": it.get("artifact_name") or "",
                "target": it.get("artifact_name") or "",
                "change_type": "script",
                "governance_required": False,
            }
            dest = pending_dir / _safe_pending_name(it["id"])
            _atomic_write(dest, payload)
        seen |= run_seen
        _atomic_write(seen_path, {"ids": sorted(seen)})
        report_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(report_path, report)

    return report


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix=f"pir-{uuid.uuid4().hex[:8]}-"))
    try:
        cache = td / "research"
        pending = td / "pending"
        report_path = td / "pending-improvements-report.json"
        seen_path = cache / "pending-improvements-seen.json"
        cache.mkdir(parents=True)

        # Missing files: no-op, exit-path equivalent
        r0 = review(cache, pending, report_path, seen_path)
        assert r0["implement_count"] == 0 and r0["skip_count"] == 0
        assert r0["items"] == []

        # Malformed JSON ignored
        (cache / "cs-spike-queue.json").write_text("{not json", encoding="utf-8")
        r_bad = review(cache, pending, report_path, seen_path)
        assert r_bad["implement_count"] == 0

        pass_item = {
            "id": "2605.21434",
            "title": "Agentic Model Checking",
            "component_target": "agent output verification",
            "confidence": 0.7,
            "given_when_then": "Given a stream of tool calls, When checked, Then detect violations.",
        }
        skip_low = {
            "id": "low-1",
            "title": "Low confidence",
            "component_target": "x",
            "confidence": 0.2,
            "given_when_then": "Given x When y Then z",
        }
        skip_empty_gwt = {
            "id": "empty-gwt",
            "title": "No GWT",
            "component_target": "x",
            "confidence": 0.9,
            "given_when_then": "",
        }
        skip_no_slot = {
            "id": "no-slot",
            "title": "No slot",
            "component_target": "",
            "hermes_slot": "",
            "confidence": 0.9,
            "given_when_then": "Given a When b Then c",
        }
        _atomic_write(cache / "cs-spike-queue.json", {"items": [pass_item, skip_low, skip_empty_gwt, skip_no_slot]})

        idea_pass = {
            "source_title": "External idea",
            "hermes_artifact": "output_formalizer_verifier.py",
            "hermes_slot": "output verification",
            "given_when_then": "Given outputs When formalized Then verify.",
            "confidence": 0.8,
        }
        _atomic_write(cache / "cs-ideas-queue.json", {"ideas": [idea_pass]})

        math_spike = {
            "id": "math-1",
            "title": "Math spike",
            "target": "memory ttl",
            "confidence": "high",
            "given": "a cache of facts",
            "when": "ttl expires",
            "then": "purge stale rows",
        }
        _atomic_write(cache / "math-spike-queue.json", {"pending_spikes": [math_spike], "pending_optimizations": []})

        ext = [{
            "title": "Scan item",
            "hermes_slot": "skill router",
            "artifact_name": "skill-router.py",
            "avg_score": 4.2,
            "given_when_then": "Given skills When routed Then pick max.",
        }]
        _atomic_write(cache / "external-research-scan-latest.json", ext)

        # Duplicate title-hash / id should skip second copy
        _atomic_write(cache / "math-interpretation-latest.json", {
            "spikes": [pass_item],
            "optimizations": [],
            "generated_ideas": [],
        })

        r = review(cache, pending, report_path, seen_path)
        assert r["implement_count"] == 4, r  # cs pass, idea, math, external; dup skip
        assert r["skip_count"] >= 3
        statuses = {(it["id"], it["status"]) for it in r["items"]}
        assert ("2605.21434", "IMPLEMENT") in statuses
        assert ("low-1", "SKIP") in statuses
        assert ("empty-gwt", "SKIP") in statuses
        assert ("no-slot", "SKIP") in statuses
        pending_files = list(pending.glob("impl-*.json"))
        assert len(pending_files) == 4, pending_files
        loaded = json.loads(report_path.read_text())
        assert "ts" in loaded and "implement_count" in loaded and "skip_count" in loaded
        assert "items" in loaded
        for it in loaded["items"]:
            for k in ("id", "title", "status", "source", "artifact_name", "given_when_then", "confidence"):
                assert k in it
            assert 0.0 <= float(it["confidence"]) <= 1.0

        # Seen set: second pass promotes nothing new
        r2 = review(cache, pending, report_path, seen_path)
        assert r2["implement_count"] == 0
        assert r2["skip_count"] == r["implement_count"] + r["skip_count"]

        # Empty string / long input: no crash
        long_title = "T" * 12000
        _atomic_write(cache / "cs-spike-queue.json", {"items": [{
            "id": "long-1",
            "title": long_title,
            "component_target": "slot",
            "confidence": 0.9,
            "given_when_then": "Given a When b Then c",
        }]})
        r3 = review(cache, pending, report_path, seen_path)
        assert r3["implement_count"] == 1

        print("[pending-improvements-review] --self-test PASS")
        return 0
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main() -> None:
    pa = argparse.ArgumentParser(description="Review spike/idea queues into IMPLEMENT items")
    pa.add_argument("--self-test", action="store_true")
    pa.add_argument("--dry-run", action="store_true")
    args = pa.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print(f"[pending-improvements-review] --self-test FAIL: {exc}", file=sys.stderr)
            sys.exit(1)

    if not _hermes_base.is_dir():
        print(f"ERROR: HERMES_HOME={_hermes_base} does not exist", file=sys.stderr)
        sys.exit(2)

    report = review(CACHE_DIR, PENDING_DIR, REPORT_PATH, SEEN_PATH, dry_run=args.dry_run)
    n = report["implement_count"]
    m = report["skip_count"]
    print(f"[pending-improvements-review] {n} IMPLEMENT, {m} SKIP")


if __name__ == "__main__":
    main()
