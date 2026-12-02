#!/usr/bin/env python3
"""ACSE: cluster-based uncertainty scoring for skill retrieval.

Beta variance per skill from skill-beta-state.json; writes the top-20 most
uncertain skills and flags mean variance in uniform-prior territory (>0.08).

Usage:
  python3 semantic-retrieval-uncertainty.py
  python3 semantic-retrieval-uncertainty.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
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

STATE_PATH = _hermes_root / "cache" / "skill-beta-state.json"
OUT_PATH = _hermes_root / "cache" / "skill-retrieval-uncertainty.json"
TOP_K = 20
UNIFORM_FLAG = 0.08


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def beta_variance(alpha: float, beta: float) -> float:
    """Var(Beta(α,β)) = αβ / ((α+β)^2 (α+β+1))."""
    try:
        a = float(alpha)
        b = float(beta)
    except (TypeError, ValueError):
        return 0.0
    if a <= 0.0 or b <= 0.0:
        return 0.0
    s = a + b
    denom = (s * s) * (s + 1.0)
    if denom <= 0.0:
        return 0.0
    v = (a * b) / denom
    if v != v or v < 0.0:
        return 0.0
    return min(v, 1.0)


def load_beta_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def score_skills(state: dict) -> list[dict]:
    scored: list[dict] = []
    for name, rec in state.items():
        if not isinstance(rec, dict):
            continue
        try:
            a = float(rec.get("alpha", 1.0))
            b = float(rec.get("beta", 1.0))
        except (TypeError, ValueError):
            continue
        u = beta_variance(a, b)
        scored.append(
            {
                "skill": str(name),
                "alpha": a,
                "beta": b,
                "uncertainty": u,
            }
        )
    scored.sort(key=lambda r: r["uncertainty"], reverse=True)
    return scored


def build_report(scored: list[dict], top_k: int = TOP_K) -> dict:
    n = len(scored)
    mean_u = sum(r["uncertainty"] for r in scored) / n if n else 0.0
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "mean_uncertainty": mean_u,
        "flag_uniform_prior": bool(mean_u > UNIFORM_FLAG),
        "n_skills": n,
        "top_uncertain": scored[:top_k],
    }


def run(state_path: Path = STATE_PATH, out_path: Path = OUT_PATH) -> dict:
    scored = score_skills(load_beta_state(state_path))
    report = build_report(scored)
    _atomic_write_json(out_path, report)
    return report


def self_test() -> dict:
    failures: list[str] = []
    # Beta(1,1) variance = 1/12
    v11 = beta_variance(1.0, 1.0)
    if abs(v11 - (1.0 / 12.0)) > 1e-12:
        failures.append(f"Beta(1,1) var={v11} != {1/12}")
    # Beta(2,2) = 2*2 / (16 * 5) = 4/80 = 0.05
    v22 = beta_variance(2.0, 2.0)
    if abs(v22 - 0.05) > 1e-12:
        failures.append(f"Beta(2,2) var={v22}")
    if beta_variance(0, 1) != 0.0:
        failures.append("non-positive alpha should be 0")
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        state = td_path / "skill-beta-state.json"
        out = td_path / "out.json"
        payload = {
            "high": {"alpha": 1.0, "beta": 1.0},
            "low": {"alpha": 50.0, "beta": 50.0},
            "mid": {"alpha": 2.0, "beta": 2.0},
        }
        state.write_text(json.dumps(payload), encoding="utf-8")
        report = run(state, out)
        names = [r["skill"] for r in report["top_uncertain"]]
        if names[:3] != ["high", "mid", "low"]:
            failures.append(f"sort order {names}")
        if not out.exists():
            failures.append("output missing")
        # missing file
        r2 = run(td_path / "missing.json", td_path / "out2.json")
        if r2["n_skills"] != 0:
            failures.append(f"missing state: {r2}")
        # malformed
        bad = td_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        r3 = run(bad, td_path / "out3.json")
        if r3["n_skills"] != 0:
            failures.append(f"malformed: {r3}")
        # uniform-prior flag
        only_uniform = {"a": {"alpha": 1.0, "beta": 1.0}}
        flag_report = build_report(score_skills(only_uniform))
        if not flag_report["flag_uniform_prior"]:
            failures.append("expected uniform-prior flag")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="ACSE skill retrieval uncertainty")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    try:
        report = run()
        print(json.dumps({k: report[k] for k in ("ts", "mean_uncertainty", "flag_uniform_prior", "n_skills")}))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
