#!/usr/bin/env python3
"""Masked Erosion Guard: detect thinning of safety checks in fork scripts.

Counts safeguard keywords across profiles/fork/scripts/*.py and alerts when
density drops below 0.005.

Usage:
  python3 safeguard-redundancy-auditor.py
  python3 safeguard-redundancy-auditor.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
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
_KW_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in KEYWORDS) + r")\b"
)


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


def scan_files(scripts_dir: Path) -> dict:
    keyword_counts = {k: 0 for k in KEYWORDS}
    total_lines = 0
    files_scanned = 0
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
            for k, v in local.items():
                keyword_counts[k] += v
    kw_total = sum(keyword_counts.values())
    density = (kw_total / total_lines) if total_lines > 0 else 0.0
    if density != density or density < 0.0:
        density = 0.0
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "density": density,
        "keyword_counts": keyword_counts,
        "total_lines": total_lines,
        "files_scanned": files_scanned,
        "alert": bool(density < ALERT_DENSITY),
    }


def run(scripts_dir: Path = SCRIPTS_DIR, out_path: Path = OUT_PATH) -> dict:
    report = scan_files(scripts_dir)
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
        report = run(td_path, out)
        if report["files_scanned"] != 2:
            failures.append(f"files_scanned={report['files_scanned']}")
        if report["keyword_counts"]["assert"] != 1:
            failures.append(f"assert count {report['keyword_counts']}")
        if report["total_lines"] <= 0:
            failures.append("total_lines")
        if not out.exists():
            failures.append("audit file missing")
        loaded = json.loads(out.read_text(encoding="utf-8"))
        for k in ("ts", "density", "keyword_counts", "total_lines", "files_scanned", "alert"):
            if k not in loaded:
                failures.append(f"missing key {k}")
        # empty dir → density 0, alert True
        empty = td_path / "empty"
        empty.mkdir()
        r2 = scan_files(empty)
        if r2["files_scanned"] != 0 or r2["alert"] is not True:
            failures.append(f"empty dir: {r2}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Masked Erosion Guard")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        report = run()
        slim = {k: report[k] for k in ("ts", "density", "total_lines", "files_scanned", "alert")}
        print(json.dumps(slim))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
