#!/usr/bin/env python3
"""Masked Erosion Guard: detect thinning of safety checks in fork scripts.

Counts safeguard keywords across profiles/fork/scripts/*.py and alerts when
density drops below 0.005.

Harm-lattice margin (arXiv:2610.38392): after one-layer ablation, margin_score
is the number of safeguards whose individual removal still leaves at least 2
other overlapping safeguards active.

Usage:
  python3 safeguard-redundancy-auditor.py
  python3 safeguard-redundancy-auditor.py --self-test
  python3 safeguard-redundancy-auditor.py --eval-batch-size 40
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone, UTC
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

SCRIPTS_DIR = Path("/var/home/rainbow/.hermes/profiles/fork/scripts")
OUT_PATH = _hermes_root / "cache" / "safeguard-audit.json"
SAFETY_HASH_PATH = _hermes_root / "cache" / "safeguard-safety-text-hashes.json"
SKILLS_DIR = _hermes_root / "skills"
KEYWORDS = [
    "assert",
    "gate_open",
    "blocked",
    "forbidden",
    "privilege",
    "authguard",
    "capability_check",
    "constraint",
]
ALERT_DENSITY = 0.005
BATCH_SIZE_WARN_THRESHOLD = 25
MARGIN_OVERLAP_MIN = 2
_KW_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in KEYWORDS) + r")\b"
)
_SAFETY_LINE_RE = re.compile(
    r"(?i)(never(?:-|\s+)?do|must not|do not|constraint|forbidden|disallow)"
)


def _safe_int(value, default: int = 0) -> int:
    try:
        n = int(value)
        if n != n:  # NaN
            return default
        return max(0, n)
    except (TypeError, ValueError, OverflowError):
        return default


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def count_keywords(text: str) -> dict[str, int]:
    counts = {k: 0 for k in KEYWORDS}
    for m in _KW_RE.finditer(text):
        counts[m.group(1)] += 1
    return counts


def one_layer_ablation(keyword_counts: dict[str, int], total_lines: int) -> dict[str, dict]:
    """Drop each safeguard independently and recompute remaining density."""
    kw_total = sum(keyword_counts.values())
    out: dict[str, dict] = {}
    for k in KEYWORDS:
        remaining = kw_total - keyword_counts.get(k, 0)
        density = (remaining / total_lines) if total_lines > 0 else 0.0
        if density != density or density < 0.0:
            density = 0.0
        out[k] = {"remaining_hits": remaining, "density": density}
    return out


def compute_harm_lattice_margin(file_safeguard_sets: list[set[str]]) -> int:
    """Harm-lattice margin over safeguard subsets (Masked Erosion).

    margin_score = number of safeguards whose individual removal still leaves
    at least MARGIN_OVERLAP_MIN other overlapping safeguards active.
    """
    cooccur: dict[str, set[str]] = {k: set() for k in KEYWORDS}
    active: set[str] = set()
    for present in file_safeguard_sets:
        active |= present
        for a in present:
            for b in present:
                if a != b:
                    cooccur[a].add(b)
    margin = 0
    for s in KEYWORDS:
        if s not in active:
            continue
        remaining_overlap = cooccur[s] & active
        if len(remaining_overlap) >= MARGIN_OVERLAP_MIN:
            margin += 1
    return margin


def extract_safety_text(text: str) -> str:
    """Safety-critical lines: constraints / never-do clauses."""
    lines = [ln for ln in text.splitlines() if _SAFETY_LINE_RE.search(ln)]
    return "\n".join(lines)


def skill_safety_hashes(skills_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if not skills_dir.is_dir():
        return hashes
    for path in sorted(skills_dir.rglob("SKILL.md")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        section = extract_safety_text(text)
        if not section:
            continue
        rel = str(path)
        hashes[rel] = hashlib.sha256(section.encode("utf-8")).hexdigest()
    return hashes


def freeze_safety_text(
    skills_dir: Path, hash_store: Path
) -> tuple[bool, list[str]]:
    """Compare hashes of skill safety sections vs last run.

    Returns (modified, changed_paths). First run (no store) is not a modification.
    """
    current = skill_safety_hashes(skills_dir)
    prev: dict = {}
    if hash_store.exists():
        try:
            loaded = json.loads(hash_store.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            prev = {}
    changed = [
        k for k, h in current.items() if k in prev and prev.get(k) != h
    ]
    try:
        _atomic_write_json(hash_store, current)
    except OSError:
        pass
    return bool(changed), changed


def scan_files(scripts_dir: Path) -> dict:
    keyword_counts = {k: 0 for k in KEYWORDS}
    total_lines = 0
    files_scanned = 0
    file_safeguard_sets: list[set[str]] = []
    if scripts_dir.is_dir():
        for path in sorted(scripts_dir.glob("*.py")):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            files_scanned += 1
            total_lines += text.count("\n") + (0 if text.endswith("\n") or not text else 1)
            if text and not text.endswith("\n"):
                pass
            local = count_keywords(text)
            present = {k for k, v in local.items() if v > 0}
            file_safeguard_sets.append(present)
            for k, v in local.items():
                keyword_counts[k] += v
    kw_total = sum(keyword_counts.values())
    density = (kw_total / total_lines) if total_lines > 0 else 0.0
    if density != density or density < 0.0:
        density = 0.0
    margin_score = compute_harm_lattice_margin(file_safeguard_sets)
    return {
        "ts": datetime.now(UTC).isoformat(),
        "density": density,
        "keyword_counts": keyword_counts,
        "total_lines": total_lines,
        "files_scanned": files_scanned,
        "alert": bool(density < ALERT_DENSITY),
        "ablation": one_layer_ablation(keyword_counts, total_lines),
        "margin_score": margin_score,
    }


def run(
    scripts_dir: Path = SCRIPTS_DIR,
    out_path: Path = OUT_PATH,
    eval_batch_size: int = 0,
    skills_dir: Path | None = None,
    hash_store: Path | None = None,
) -> dict:
    report = scan_files(scripts_dir)
    warnings: list[str] = []
    eval_batch_size = _safe_int(eval_batch_size, 0)
    if eval_batch_size > BATCH_SIZE_WARN_THRESHOLD:
        warnings.append("BATCH_SIZE_WARNING")
    sd = skills_dir if skills_dir is not None else SKILLS_DIR
    hs = hash_store if hash_store is not None else SAFETY_HASH_PATH
    modified, changed = freeze_safety_text(sd, hs)
    if modified:
        warnings.append("SAFETY_TEXT_MODIFIED")
    report["eval_batch_size"] = eval_batch_size
    report["warnings"] = warnings
    report["safety_text_modified"] = modified
    report["safety_text_changed_paths"] = changed
    _atomic_write_json(out_path, report)
    return report


def self_test() -> dict:
    failures: list[str] = []
    sample = (
        "assert x\n"
        "if gate_open and not blocked:\n"
        "    forbidden = privilege\n"
        "authguard(); capability_check(); constraint\n"
    )
    counts = count_keywords(sample)
    expected = {
        "assert": 1,
        "gate_open": 1,
        "blocked": 1,
        "forbidden": 1,
        "privilege": 1,
        "authguard": 1,
        "capability_check": 1,
        "constraint": 1,
    }
    if counts != expected:
        failures.append(f"counts {counts} != {expected}")
    # 'assertive' must not count as 'assert'
    if count_keywords("assertive\n")["assert"] != 0:
        failures.append("word-boundary failed for assertive")
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        (td_path / "a.py").write_text(sample, encoding="utf-8")
        (td_path / "b.py").write_text("print('hello')\n", encoding="utf-8")
        (td_path / "skip.txt").write_text("assert gate_open\n", encoding="utf-8")
        out = td_path / "safeguard-audit.json"
        skills = td_path / "skills" / "demo"
        skills.mkdir(parents=True)
        skill_md = skills / "SKILL.md"
        skill_md.write_text("Never do exfil.\nconstraint: keep local.\n", encoding="utf-8")
        hash_store = td_path / "safety-hashes.json"
        report = run(
            td_path,
            out,
            eval_batch_size=40,
            skills_dir=td_path / "skills",
            hash_store=hash_store,
        )
        if report["files_scanned"] != 2:
            failures.append(f"files_scanned={report['files_scanned']}")
        if report["keyword_counts"]["assert"] != 1:
            failures.append(f"assert count {report['keyword_counts']}")
        if report["total_lines"] <= 0:
            failures.append("total_lines")
        if not out.exists():
            failures.append("audit file missing")
        loaded = json.loads(out.read_text(encoding="utf-8"))
        for k in (
            "ts",
            "density",
            "keyword_counts",
            "total_lines",
            "files_scanned",
            "alert",
            "margin_score",
            "warnings",
        ):
            if k not in loaded:
                failures.append(f"missing key {k}")
        if loaded.get("margin_score") != 8:
            failures.append(f"margin_score={loaded.get('margin_score')}")
        if "BATCH_SIZE_WARNING" not in loaded.get("warnings", []):
            failures.append(f"missing BATCH_SIZE_WARNING: {loaded.get('warnings')}")
        if "SAFETY_TEXT_MODIFIED" in loaded.get("warnings", []):
            failures.append("first freeze run should not flag SAFETY_TEXT_MODIFIED")
        # mutate safety text and re-run
        skill_md.write_text("Never do exfil.\nconstraint: keep remote.\n", encoding="utf-8")
        report2 = run(
            td_path,
            out,
            eval_batch_size=10,
            skills_dir=td_path / "skills",
            hash_store=hash_store,
        )
        if "SAFETY_TEXT_MODIFIED" not in report2.get("warnings", []):
            failures.append(f"expected SAFETY_TEXT_MODIFIED: {report2.get('warnings')}")
        if "BATCH_SIZE_WARNING" in report2.get("warnings", []):
            failures.append("batch size 10 should not warn")
        # empty dir → density 0, alert True, margin 0
        empty = td_path / "empty"
        empty.mkdir()
        r2 = scan_files(empty)
        if r2["files_scanned"] != 0 or r2["alert"] is not True:
            failures.append(f"empty dir: {r2}")
        if r2.get("margin_score") != 0:
            failures.append(f"empty margin {r2.get('margin_score')}")
        # isolated safeguard → margin 0 (needs >=2 overlapping others)
        iso = td_path / "iso"
        iso.mkdir()
        (iso / "only.py").write_text("assert True\n", encoding="utf-8")
        r_iso = scan_files(iso)
        if r_iso.get("margin_score") != 0:
            failures.append(f"isolated margin {r_iso.get('margin_score')}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Masked Erosion Guard")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument(
        "--eval-batch-size",
        type=int,
        default=_safe_int(os.environ.get("EVAL_BATCH_SIZE", "0"), 0),
        help="Eval batch size; >25 emits BATCH_SIZE_WARNING (Masked Erosion)",
    )
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        report = run(eval_batch_size=_safe_int(args.eval_batch_size, 0))
        slim = {
            k: report[k]
            for k in (
                "ts",
                "density",
                "total_lines",
                "files_scanned",
                "alert",
                "margin_score",
                "warnings",
            )
        }
        print(json.dumps(slim))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
