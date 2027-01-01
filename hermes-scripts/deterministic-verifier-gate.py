#!/usr/bin/env python3
"""LDV-RSI deterministic verifier gate: sign-flip permutation test.

Gating harness self-improvement on a Monte Carlo sign-flip test of
pass/fail labels (H0: pass rate = 0.5). Significant if p_value < 0.05.

Frozen-fixture keep/rollback uses a paired sign-flip permutation test
on per-fixture deltas (new_score - baseline_score), not a t-test
(arXiv:2611.40944). Accept keep only if permutation_p_value < 0.05.

Usage:
  python3 deterministic-verifier-gate.py
  python3 deterministic-verifier-gate.py --self-test
  python3 deterministic-verifier-gate.py --verbose-evidence
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
from datetime import datetime, timezone, UTC
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

PERMUTATION_N = 1000
N_PERM = PERMUTATION_N
ALPHA = 0.05
EVIDENCE_SUMMARY_MAX = 400
CACHE = _hermes_root / "cache"
IN_PATH = CACHE / "test-results-latest.json"
OUT_PATH = CACHE / "deterministic-verifier-result.json"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def is_llm_judge_used() -> bool:
    """Do not use LLM of same capacity class as proposer to validate (arXiv:2611.40944 Table 2)"""
    return False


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


def _as_float(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            x = float(v)
        except (TypeError, ValueError, OverflowError):
            return None
        if x != x or x in (float("inf"), float("-inf")):
            return None
        return x
    if isinstance(v, str):
        try:
            x = float(v.strip())
        except (TypeError, ValueError, OverflowError):
            return None
        if x != x or x in (float("inf"), float("-inf")):
            return None
        return x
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
            check=False,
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


def load_payload(path: Path | None = None):
    p = path or IN_PATH
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _iter_fixture_dicts(obj) -> list[dict]:
    if obj is None:
        return []
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if not isinstance(obj, dict):
        return []
    for key in ("fixtures", "frozen_fixtures", "results", "tests", "cases", "items"):
        val = obj.get(key)
        if isinstance(val, list):
            found = [x for x in val if isinstance(x, dict)]
            if found:
                return found
        if isinstance(val, dict):
            nested = _iter_fixture_dicts(val)
            if nested:
                return nested
    return []


def fixtures_from_obj(obj) -> list[tuple[float, float, dict]]:
    """Extract (baseline_score, new_score, item) from frozen fixture records."""
    out: list[tuple[float, float, dict]] = []
    for item in _iter_fixture_dicts(obj):
        baseline = None
        new = None
        for k in ("baseline_score", "baseline", "old_score", "before"):
            if k in item:
                baseline = _as_float(item[k])
                if baseline is not None:
                    break
        for k in ("new_score", "score", "after", "candidate_score"):
            if k in item:
                new = _as_float(item[k])
                if new is not None:
                    break
        if baseline is None or new is None:
            continue
        out.append((baseline, new, item))
    return out


def _raw_trace_text(item: dict) -> str:
    """Prefer raw trace text over summarized (summaries noise floor 0.3-0.4)."""
    for k in (
        "trace",
        "traceback",
        "failure_text",
        "failure_trace",
        "raw_trace",
        "raw",
        "stdout",
        "stderr",
        "full_text",
        "log",
    ):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def collect_evidence(obj, verbose: bool = False) -> list[dict]:
    """In any evidence collection, prefer raw trace text over summarized."""
    evidence: list[dict] = []
    for baseline, new, item in fixtures_from_obj(obj):
        raw = _raw_trace_text(item)
        summary = item.get("summary") if isinstance(item.get("summary"), str) else ""
        text = raw if raw else (summary or "")
        failed = (new < baseline) or (_as_bool(item.get("passed")) is False) or (
            _as_bool(item.get("ok")) is False
        )
        if not text and not failed:
            continue
        if not verbose and len(text) > EVIDENCE_SUMMARY_MAX:
            text = text[:EVIDENCE_SUMMARY_MAX] + "…"
        evidence.append(
            {
                "fixture": item.get("name") or item.get("id") or item.get("fixture"),
                "baseline_score": baseline,
                "new_score": new,
                "source": "raw_trace" if raw else ("summary" if summary else "none"),
                "failure_text": text,
            }
        )
    if not evidence and isinstance(obj, dict):
        raw_blob = obj.get("trace") or obj.get("failure_text") or obj.get("raw_trace")
        summary_blob = obj.get("summary")
        if isinstance(summary_blob, dict):
            summary_blob = ""
        text = raw_blob if isinstance(raw_blob, str) and raw_blob.strip() else (
            summary_blob if isinstance(summary_blob, str) else ""
        )
        if text:
            if not verbose and len(text) > EVIDENCE_SUMMARY_MAX:
                text = text[:EVIDENCE_SUMMARY_MAX] + "…"
            evidence.append(
                {
                    "fixture": None,
                    "source": "raw_trace" if isinstance(raw_blob, str) and raw_blob.strip() else "summary",
                    "failure_text": text,
                }
            )
    return evidence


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


def permutation_test(deltas: list[float], n_perm: int = PERMUTATION_N, seed: int = 0) -> float:
    """Paired sign-flip permutation test on frozen-fixture deltas.

    Shuffle signs of deltas N times; p_value = count(shuffled mean >= observed mean) / N.
    Keep/rollback: accept only if p_value < 0.05 (not a t-test; arXiv:2611.40944).
    """
    n = len(deltas)
    if n == 0:
        return 1.0
    obs_mean = sum(deltas) / n
    rng = random.Random(seed)
    count = 0
    for _ in range(n_perm):
        shuffled = [d * rng.choice((-1, 1)) for d in deltas]
        if (sum(shuffled) / n) >= obs_mean - 1e-15:
            count += 1
    return count / n_perm


def run_gate(
    labels: list[int],
    n_perm: int = N_PERM,
    seed: int = 0,
    fixtures: list[tuple[float, float, dict]] | None = None,
    evidence: list[dict] | None = None,
) -> dict:
    p_value, observed = sign_flip_p(labels, n_perm=n_perm, seed=seed)
    fixtures = fixtures or []
    deltas = [new - baseline for baseline, new, _ in fixtures]
    improvement_score = (sum(deltas) / len(deltas)) if deltas else 0.0
    permutation_p_value = permutation_test(deltas, n_perm=n_perm, seed=seed)
    keep = bool(deltas) and permutation_p_value < ALPHA
    result = {
        "ts": _now(),
        "observed_pass_rate": observed,
        "p_value": p_value,
        "significant": bool(p_value < ALPHA),
        "n_permutations": n_perm,
        "n_labels": len(labels),
        "n_pass": int(sum(labels)),
        "n_fail": int(len(labels) - sum(labels)),
        "improvement_score": improvement_score,
        "permutation_p_value": permutation_p_value,
        "n_fixtures": len(deltas),
        "keep": keep,
    }
    if evidence:
        result["evidence"] = evidence
    if is_llm_judge_used():
        result["LLM_JUDGE_WARNING"] = (
            "Do not use LLM of same capacity class as proposer to validate "
            "(arXiv:2611.40944 Table 2); LLM-judge kept 8/11 planted grader-hacks"
        )
    return result


def _self_test() -> int:
    labels = [1] * 20 + [0] * 2
    result = run_gate(labels, n_perm=N_PERM, seed=0)
    assert result["observed_pass_rate"] == 20 / 22
    assert result["p_value"] < 0.05, result
    assert result["significant"] is True
    empty = run_gate([], n_perm=100, seed=1)
    assert empty["p_value"] == 1.0
    assert empty["observed_pass_rate"] == 0.0
    assert empty["permutation_p_value"] == 1.0
    assert empty["keep"] is False
    malformed = labels_from_obj("not-json")
    assert malformed == []
    long_labels = [1] * 200 + [0] * 10
    import time as _t
    t0 = _t.time()
    _ = sign_flip_p(long_labels, n_perm=200, seed=2)
    assert (_t.time() - t0) < 5.0

    pos_fix = [(0.1, 0.9, {}) for _ in range(12)]
    pos = run_gate([1] * 12, n_perm=PERMUTATION_N, seed=0, fixtures=pos_fix)
    assert pos["improvement_score"] > 0
    assert pos["permutation_p_value"] < 0.05, pos
    assert pos["keep"] is True
    zero_fix = [(0.5, 0.5, {}) for _ in range(8)]
    zed = run_gate([1] * 8, n_perm=PERMUTATION_N, seed=3, fixtures=zero_fix)
    assert zed["permutation_p_value"] == 1.0
    assert zed["keep"] is False
    assert PERMUTATION_N == 1000
    assert is_llm_judge_used() is False
    assert "same capacity class" in (is_llm_judge_used.__doc__ or "")

    long_trace = "TRACE " + ("x" * 800)
    payload = {
        "fixtures": [
            {
                "name": "f1",
                "baseline_score": 0.2,
                "new_score": 0.1,
                "trace": long_trace,
                "summary": "short summary that should lose to raw trace",
            }
        ]
    }
    ev_trunc = collect_evidence(payload, verbose=False)
    ev_full = collect_evidence(payload, verbose=True)
    assert ev_trunc and ev_trunc[0]["source"] == "raw_trace"
    assert "short summary" not in (ev_trunc[0]["failure_text"] or "")
    assert len(ev_trunc[0]["failure_text"]) <= EVIDENCE_SUMMARY_MAX + 1
    assert ev_full[0]["failure_text"] == long_trace

    print(json.dumps({"self_test": "ok", **{k: result[k] for k in ("p_value", "observed_pass_rate", "significant", "permutation_p_value")}}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LDV-RSI deterministic verifier gate")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--input", type=str, default="")
    ap.add_argument("--output", type=str, default="")
    ap.add_argument(
        "--verbose-evidence",
        action="store_true",
        help="include full failure text rather than truncated summary",
    )
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        src = Path(args.input) if args.input else IN_PATH
        payload = load_payload(src if src.exists() else None)
        labels = load_labels(src if src.exists() else None)
        fixtures = fixtures_from_obj(payload) if payload is not None else []
        evidence = collect_evidence(payload, verbose=bool(args.verbose_evidence)) if payload is not None else []
        result = run_gate(labels, fixtures=fixtures, evidence=evidence)
        dest = Path(args.output) if args.output else OUT_PATH
        _atomic_write(dest, result)
        print(json.dumps(result))
    except Exception as e:
        print(json.dumps({"ts": _now(), "error": str(e), "significant": False, "p_value": 1.0, "permutation_p_value": 1.0}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
