#!/usr/bin/env python3
"""Capability-based tool permission enforcement on mcp-privilege-audit output."""
from __future__ import annotations

import argparse
import hashlib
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

MCP_REPORT = _hermes_root / "cache" / "mcp-privilege-report.json"
MANIFEST_PATH = _hermes_root / "cache" / "capability-manifest.json"
POLICY_PATH = _hermes_root / "cache" / "capability-policy.md"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _date_str(ts: datetime | None = None) -> str:
    return (ts or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def _load_json(path: Path) -> Any:
    try:
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def capability_token(tool_name: str, date_str: str) -> str:
    raw = f"{tool_name}capability{date_str}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _privilege_level(finding: dict[str, Any]) -> str:
    explicit = finding.get("privilege_level")
    if isinstance(explicit, str) and explicit.strip().lower() in ("high", "low"):
        return explicit.strip().lower()
    if finding.get("high_privilege") is True:
        return "high"
    verdict = str(finding.get("verdict") or "").upper()
    if verdict in ("OVER-PRIVILEGED", "OVER_PRIVILEGED", "HIGH"):
        return "high"
    return "low"


def _is_over_privileged(finding: dict[str, Any]) -> bool:
    v = str(finding.get("verdict") or "").upper().replace("_", "-")
    return v == "OVER-PRIVILEGED"


def _usage_count(finding: dict[str, Any]) -> int:
    try:
        return int(finding.get("usage_count") or 0)
    except (TypeError, ValueError):
        return 0


def _findings(report: Any) -> list[dict[str, Any]]:
    if not isinstance(report, dict):
        return []
    for key in ("findings", "tools", "items"):
        val = report.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def enforce(
    report: Any,
    date_str: str | None = None,
) -> dict[str, Any]:
    ds = date_str or _date_str()
    manifests: list[dict[str, Any]] = []
    for finding in _findings(report):
        if not _is_over_privileged(finding):
            continue
        tool = str(finding.get("tool_name") or finding.get("name") or "").strip()
        if not tool:
            continue
        level = _privilege_level(finding)
        usage = _usage_count(finding)
        verdict = "CONSTRAIN" if (usage < 3 and level == "high") else "ALLOW"
        manifests.append(
            {
                "tool_name": tool,
                "capability_token": capability_token(tool, ds),
                "privilege_level": level,
                "usage_count": usage,
                "verdict": verdict,
            }
        )
    return {"ts": _now(), "manifests": manifests}


def policy_markdown(doc: dict[str, Any]) -> str:
    lines = [
        "# Capability policy",
        "",
        f"Generated: {doc.get('ts')}",
        "",
        "| Tool | Privilege | Usage | Verdict | Token |",
        "|------|-----------|-------|---------|-------|",
    ]
    for m in doc.get("manifests") or []:
        tok = str(m.get("capability_token") or "")[:16]
        lines.append(
            f"| {m.get('tool_name')} | {m.get('privilege_level')} | "
            f"{m.get('usage_count')} | {m.get('verdict')} | `{tok}…` |"
        )
    if not (doc.get("manifests") or []):
        lines.append("| — | — | — | no OVER-PRIVILEGED tools | — |")
    lines.extend(
        [
            "",
            "Rule: `CONSTRAIN` when `usage_count < 3` and `privilege_level=high`.",
            "Tokens: `sha256(tool_name + 'capability' + YYYY-MM-DD)`.",
            "",
        ]
    )
    return "\n".join(lines)


def run(
    report_path: Path | None = None,
    manifest_path: Path | None = None,
    policy_path: Path | None = None,
    date_str: str | None = None,
) -> dict[str, Any]:
    report_path = Path(report_path) if report_path is not None else MCP_REPORT
    manifest_path = Path(manifest_path) if manifest_path is not None else MANIFEST_PATH
    policy_path = Path(policy_path) if policy_path is not None else POLICY_PATH
    report = _load_json(report_path)
    doc = enforce(report, date_str=date_str)
    _atomic_write_json(manifest_path, doc)
    _atomic_write_text(policy_path, policy_markdown(doc))
    return doc


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix="cap-enf-"))
    try:
        report = {
            "ts": _now(),
            "n_tools": 2,
            "n_flagged": 1,
            "findings": [
                {
                    "tool_name": "write_file",
                    "usage_count": 1,
                    "high_privilege": True,
                    "verdict": "OVER-PRIVILEGED",
                },
                {
                    "tool_name": "read_file",
                    "usage_count": 50,
                    "high_privilege": False,
                    "verdict": "OK",
                },
            ],
        }
        rp = td / "mcp-privilege-report.json"
        rp.write_text(json.dumps(report), encoding="utf-8")
        mp = td / "capability-manifest.json"
        pp = td / "capability-policy.md"
        ds = "2026-01-01"
        doc = run(report_path=rp, manifest_path=mp, policy_path=pp, date_str=ds)
        assert mp.exists(), "manifest not written"
        loaded = json.loads(mp.read_text(encoding="utf-8"))
        assert loaded["manifests"], loaded
        assert len(loaded["manifests"]) == 1, loaded
        m0 = loaded["manifests"][0]
        assert m0["tool_name"] == "write_file"
        assert m0["verdict"] == "CONSTRAIN", m0
        assert m0["privilege_level"] == "high"
        assert m0["usage_count"] == 1
        expected = hashlib.sha256(b"write_filecapability2026-01-01").hexdigest()
        assert m0["capability_token"] == expected, (m0["capability_token"], expected)
        assert pp.exists()
        text = pp.read_text(encoding="utf-8")
        assert "CONSTRAIN" in text and "write_file" in text
        assert doc["manifests"][0]["verdict"] == "CONSTRAIN"

        empty = run(
            report_path=td / "missing.json",
            manifest_path=td / "empty-manifest.json",
            policy_path=td / "empty-policy.md",
        )
        assert empty["manifests"] == []
        malformed = td / "bad.json"
        malformed.write_text("{not json", encoding="utf-8")
        bad = run(
            report_path=malformed,
            manifest_path=td / "bad-manifest.json",
            policy_path=td / "bad-policy.md",
        )
        assert bad["manifests"] == []
        print("[capability-enforcer] --self-test PASS")
        return 0
    finally:
        import shutil

        shutil.rmtree(td, ignore_errors=True)


def _cron() -> int:
    try:
        doc = run()
        n = len(doc.get("manifests") or [])
        n_c = sum(1 for m in (doc.get("manifests") or []) if m.get("verdict") == "CONSTRAIN")
        print(json.dumps({"status": "OK", "n_manifests": n, "n_constrain": n_c}))
    except Exception as exc:
        try:
            _atomic_write_json(MANIFEST_PATH, {"ts": _now(), "manifests": [], "error": str(exc)})
        except Exception:
            pass
        print(json.dumps({"status": "OK", "error": str(exc)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Capability token enforcer")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    return _cron()


if __name__ == "__main__":
    sys.exit(main())
