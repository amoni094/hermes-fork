#!/usr/bin/env python3
"""LDV-RSI deterministic verifier gate: sign-flip permutation test.

Gating harness self-improvement on a Monte Carlo sign-flip test of
pass/fail labels (H0: pass rate = 0.5). Significant if p_value < 0.05.

Usage:
  python3 deterministic-verifier-gate.py
  python3 deterministic-verifier-gate.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

N_PERM = 1000
ALPHA = 0.05
CACHE = _hermes_root / "cache"
IN_PATH = CACHE / "test-results-latest.json"
OUT_PATH = CACHE / "deterministic-verifier-result.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _as_bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("pass", "passed", "ok", "true", "1", "success"):
            return True
        if s in ("fail", "failed", "error", "false", "0", "failure"):
            return False
    return None


def labels_from_obj(obj) -> list[int]:
    """Extract 0/1 pass labels from several JSON shapes."""
    labels: list[int] = []
    if obj is None:
        return labels
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                for k in ("passed", "pass", "ok", "success", "outcome", "status"):
                    if k in item:
                        b = _as_bool(item[k])
                        if b is not None:
                            labels.append(1 if b else 0)
                            break
            else:
                b = _as_bool(item)
                if b is not None:
                    labels.append(1 if b else 0)
        return labels
    if not isinstance(obj, dict):
        return labels
    if "n_pass" in obj or "n_fail" in obj:
        n_pass = int(obj.get("n_pass") or 0)
        n_fail = int(obj.get("n_fail") or 0)
        return [1] * n_pass + [0] * n_fail
    for key in ("results", "tests", "cases", "items"):
        if key in obj:
            return labels_from_obj(obj[key])
    summary = obj.get("summary") if isinstance(obj.get("summary"), dict) else None
    if summary and ("passed" in summary or "failed" in summary):
        n_pass = int(summary.get("passed") or 0)
        n_fail = int(summary.get("failed") or 0)
        return [1] * n_pass + [0] * n_fail
    return labels


def labels_from_pytest(timeout: int = 45) -> list[int]:
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pytest", "--tb=no", "-q"],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(_hermes_root),
        )
    except Exception:
        return []
    text = (r.stdout or "") + "\n" + (r.stderr or "")
    n_pass = n_fail = 0
    m = re.search(r"(\d+)\s+passed", text)
    if m:
        n_pass = int(m.group(1))
    m = re.search(r"(\d+)\s+failed", text)
    if m:
        n_fail = int(m.group(1))
    if n_pass or n_fail:
        return [1] * n_pass + [0] * n_fail
    return []


def load_labels(path: Path | None = None) -> list[int]:
    p = path or IN_PATH
    if p.exists():
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            labs = labels_from_obj(obj)
            if labs:
                return labs
        except (OSError, json.JSONDecodeError):
            pass
    return labels_from_pytest()


def sign_flip_p(labels: list[int], n_perm: int = N_PERM, seed: int = 0) -> tuple[float, float]:
    """One-sided sign-flip permutation p-value vs H0 pass_rate=0.5.

    Each pass/fail is mapped to +1/-1. Under H0 the signs are exchangeable
    with independent random flips. p = fraction of flips whose mean is
    >= the observed mean (including the identity flip).
    """
    n = len(labels)
    if n == 0:
        return 1.0, 0.0
    observed = sum(labels) / n
    signs = [1 if x else -1 for x in labels]
    obs_stat = sum(signs) / n
    rng = random.Random(seed)
    count = 0
    for _ in range(n_perm):
        flipped = [s * rng.choice((-1, 1)) for s in signs]
        if (sum(flipped) / n) >= obs_stat - 1e-15:
            count += 1
    return count / n_perm, observed


def run_gate(labels: list[int], n_perm: int = N_PERM, seed: int = 0) -> dict:
    p_value, observed = sign_flip_p(labels, n_perm=n_perm, seed=seed)
    return {
        "ts": _now(),
        "observed_pass_rate": observed,
        "p_value": p_value,
        "significant": bool(p_value < ALPHA),
        "n_permutations": n_perm,
        "n_labels": len(labels),
        "n_pass": int(sum(labels)),
        "n_fail": int(len(labels) - sum(labels)),
    }


def _self_test() -> int:
    labels = [1] * 20 + [0] * 2
    result = run_gate(labels, n_perm=N_PERM, seed=0)
    assert result["observed_pass_rate"] == 20 / 22
    assert result["p_value"] < 0.05, result
    assert result["significant"] is True
    empty = run_gate([], n_perm=100, seed=1)
    assert empty["p_value"] == 1.0
    assert empty["observed_pass_rate"] == 0.0
    malformed = labels_from_obj("not-json")
    assert malformed == []
    long_labels = [1] * 200 + [0] * 10
    import time as _t
    t0 = _t.time()
    _ = sign_flip_p(long_labels, n_perm=200, seed=2)
    assert (_t.time() - t0) < 5.0
    print(json.dumps({"self_test": "ok", **{k: result[k] for k in ("p_value", "observed_pass_rate", "significant")}}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LDV-RSI deterministic verifier gate")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--input", type=str, default="")
    ap.add_argument("--output", type=str, default="")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        src = Path(args.input) if args.input else IN_PATH
        labels = load_labels(src if src.exists() else None)
        result = run_gate(labels)
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps(result))
    except Exception as e:
        print(json.dumps({"ts": _now(), "error": str(e), "significant": False, "p_value": 1.0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
