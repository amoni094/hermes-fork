#!/usr/bin/env python3
"""Snell optimal stopping for the agent reasoning loop.

Synthesizes spinning / SPRT / PMI / KL / failure-rate into a single
RESTART | MONITOR | CONTINUE decision (Snell 1952 envelope).

Usage:
  python3 reasoning-restart-stop.py
  python3 reasoning-restart-stop.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

JSONL_TAIL = 200
FAIL_WINDOW = 10
OUT_NAME = "reasoning-restart-stop.json"
JSONL_NAME = "turn-behavior.jsonl"

W_SPIN = 0.30
W_SPRT = 0.25
W_PMI = 0.20
W_KL = 0.15
W_FAIL = 0.10
KL_SCALE = 3.0
RESTART_THR = 0.6
MONITOR_THR = 0.35


def _cache_dir() -> Path:
    override = os.environ.get("HERMES_CACHE_DIR", "").strip()
    p = Path(override) if override else (_hermes_root / "cache")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _clip01(x: float) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v == float("inf") or v == float("-inf"):
        return 0.0
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _as_float(v, default: float = 0.0) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x or x == float("inf") or x == float("-inf"):
        return default
    return x


def _success_ok(v) -> bool:
    if v is False or v == 0:
        return False
    if v is True or v == 1:
        return True
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("false", "0", "no", "fail", "failed"):
            return False
        if s in ("true", "1", "yes", "ok", "success"):
            return True
    if v is None:
        return True
    return bool(v)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    data = json.dumps(payload, indent=2, default=str) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, data.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _load_json_obj(path: Path) -> dict:
    try:
        if not path.is_file():
            return {}
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeError, TypeError, ValueError):
        return {}


def _tail_jsonl(path: Path, n: int = JSONL_TAIL) -> list[dict]:
    if n <= 0 or not path.is_file():
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return []
            block = 65536
            buf = b""
            pos = size
            while pos > 0 and buf.count(b"\n") <= n:
                step = min(block, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                if pos == 0:
                    break
        text = buf.decode("utf-8", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()][-n:]
    except OSError:
        return []
    out: list[dict] = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _row_ts(rec: dict, fallback: float = 0.0) -> float:
    return _as_float(rec.get("ts"), fallback)


def _session_rows(rows: list[dict]) -> tuple[str, list[dict]]:
    """Most-recent session among tailed rows, preserving order."""
    if not rows:
        return "", []
    best_i = len(rows) - 1
    best_ts = _row_ts(rows[best_i], float(best_i))
    for i, rec in enumerate(rows):
        ts = _row_ts(rec, float(i))
        if ts >= best_ts:
            best_ts = ts
            best_i = i
    sid = str(rows[best_i].get("session_id") or "")
    grouped: dict[str, list[dict]] = defaultdict(list)
    for rec in rows:
        grouped[str(rec.get("session_id") or "")].append(rec)
    sess = grouped.get(sid, [])
    return sid, sess


def session_metrics(sess: list[dict]) -> dict:
    n = len(sess)
    first_error_step = None
    for i, rec in enumerate(sess):
        if not _success_ok(rec.get("success")):
            first_error_step = i
            break
    window = sess[-FAIL_WINDOW:] if sess else []
    wlen = len(window)
    n_fail = sum(1 for rec in window if not _success_ok(rec.get("success")))
    failure_rate_window = (n_fail / wlen) if wlen else 0.0
    tokens = [_as_float(rec.get("token_estimate"), 0.0) for rec in window]
    token_burn_rate = (sum(tokens) / len(tokens)) if tokens else 0.0
    return {
        "step_count": n,
        "first_error_step": first_error_step,
        "failure_rate_window": failure_rate_window,
        "token_burn_rate": token_burn_rate,
    }


def load_signals(cache: Path) -> dict:
    advisor = _load_json_obj(cache / "wrong-turn-advisor.json")
    sprt = _load_json_obj(cache / "loop-wald-sprt-alarm.json")
    pmi = _load_json_obj(cache / "wrong-turn-pmi.json")
    kl = _load_json_obj(cache / "ontrack-kl-alarm.json")
    spinning = _clip01(advisor.get("spinning_score", 0.0))
    sprt_decision = str(sprt.get("decision") or "CONTINUE")
    if sprt_decision not in ("ABANDON", "CONTINUE", "EXPLOIT"):
        sprt_decision = "CONTINUE"
    pmi_alarm = bool(pmi.get("pmi_alarm", False))
    pmi_proxy = _clip01(pmi.get("pmi_proxy_score", 0.0))
    kl_status = str(kl.get("status") or "ok")
    if kl_status not in ("alarm", "warn", "ok"):
        kl_status = "ok"
    kl_nats = max(_as_float(kl.get("kl_nats"), 0.0), 0.0)
    return {
        "spinning_score": spinning,
        "sprt_decision": sprt_decision,
        "pmi_alarm": pmi_alarm,
        "pmi_proxy_score": pmi_proxy,
        "kl_status": kl_status,
        "kl_nats": kl_nats,
    }


def snell_score(
    spinning_score: float,
    sprt_decision: str,
    pmi_proxy_score: float,
    kl_nats: float,
    failure_rate_window: float,
) -> float:
    kl_term = _clip01(_as_float(kl_nats, 0.0) / KL_SCALE)
    sprt_term = 1.0 if sprt_decision == "ABANDON" else 0.0
    score = (
        W_SPIN * _clip01(spinning_score)
        + W_SPRT * sprt_term
        + W_PMI * _clip01(pmi_proxy_score)
        + W_KL * kl_term
        + W_FAIL * _clip01(failure_rate_window)
    )
    return _clip01(score)


def decide(score: float) -> str:
    if score >= RESTART_THR:
        return "RESTART"
    if score >= MONITOR_THR:
        return "MONITOR"
    return "CONTINUE"


def remedy_for(decision: str, score: float) -> str:
    if decision == "RESTART":
        return (
            f"Snell envelope crossed (score={score:.3f}): expected cost of "
            "continuing exceeds restart cost; abandon this reasoning trajectory."
        )
    if decision == "MONITOR":
        return (
            f"Approaching Snell stopping boundary (score={score:.3f}); "
            "watch spinning/SPRT/PMI/KL before committing more steps."
        )
    return ""


def build_payload(session_id: str, metrics: dict, signals: dict) -> dict:
    score = snell_score(
        signals["spinning_score"],
        signals["sprt_decision"],
        signals["pmi_proxy_score"],
        signals["kl_nats"],
        metrics["failure_rate_window"],
    )
    decision = decide(score)
    return {
        "ts": time.time(),
        "session_id": session_id,
        "snell_score": score,
        "decision": decision,
        "step_count": int(metrics["step_count"]),
        "first_error_step": metrics["first_error_step"],
        "failure_rate_window": metrics["failure_rate_window"],
        "spinning_score": signals["spinning_score"],
        "sprt_decision": signals["sprt_decision"],
        "pmi_proxy_score": signals["pmi_proxy_score"],
        "kl_nats": signals["kl_nats"],
        "token_burn_rate": metrics["token_burn_rate"],
        "remedy": remedy_for(decision, score),
    }


def empty_metrics() -> dict:
    return {
        "step_count": 0,
        "first_error_step": None,
        "failure_rate_window": 0.0,
        "token_burn_rate": 0.0,
    }


def run(cache: Path | None = None) -> dict:
    cache = cache if cache is not None else _cache_dir()
    try:
        rows = _tail_jsonl(cache / JSONL_NAME, JSONL_TAIL)
        sid, sess = _session_rows(rows)
        metrics = session_metrics(sess)
        signals = load_signals(cache)
        payload = build_payload(sid, metrics, signals)
    except Exception:
        payload = build_payload("", empty_metrics(), load_signals(Path("/nonexistent")))
        payload["error"] = "shadow_path_failed"
    try:
        _atomic_write_json(cache / OUT_NAME, payload)
    except Exception:
        pass
    return payload


def self_test() -> int:
    failures: list[str] = []

    try:
        score = snell_score(0.9, "ABANDON", 0.7, 0.0, 0.0)
        decision = decide(score)
        assert decision == "RESTART", (decision, score)
        assert score >= 0.6, score
        # 0.30*0.9 + 0.25 + 0.20*0.7 = 0.66
        assert abs(score - 0.66) < 1e-9, score
    except Exception as e:
        failures.append(f"required_restart: {e}")

    try:
        score = snell_score(0.0, "CONTINUE", 0.0, 0.0, 0.0)
        assert decide(score) == "CONTINUE", score
        assert score == 0.0
    except Exception as e:
        failures.append(f"continue: {e}")

    try:
        score = snell_score(0.9, "CONTINUE", 0.4, 0.0, 0.0)
        assert abs(score - 0.35) < 1e-9, score
        assert decide(score) == "MONITOR", score
    except Exception as e:
        failures.append(f"monitor: {e}")

    try:
        score = snell_score(2.0, "ABANDON", 9.0, 100.0, 2.0)
        assert 0.0 <= score <= 1.0
        assert decide(score) == "RESTART"
    except Exception as e:
        failures.append(f"clip_bounds: {e}")

    try:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            r = run(cache=cache)
            assert r["decision"] == "CONTINUE", r
            outp = cache / OUT_NAME
            assert outp.is_file()
            loaded = json.loads(outp.read_text(encoding="utf-8"))
            assert loaded["decision"] == "CONTINUE"
            assert loaded["session_id"] == ""
            assert loaded["first_error_step"] is None
            assert loaded["step_count"] == 0
    except Exception as e:
        failures.append(f"missing_files: {e}")

    try:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            (cache / "wrong-turn-advisor.json").write_text("{not json", encoding="utf-8")
            (cache / "loop-wald-sprt-alarm.json").write_text("[]", encoding="utf-8")
            lines = ["{bad"]
            now = time.time()
            for i in range(12):
                lines.append(
                    json.dumps(
                        {
                            "ts": now + i,
                            "session_id": "s1",
                            "turn_id": i,
                            "tool_name": "t",
                            "skill_entropy": 0.0,
                            "success": i != 2,
                            "token_estimate": 100 + i,
                        }
                    )
                )
            (cache / JSONL_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")
            (cache / "wrong-turn-advisor.json").write_text(
                json.dumps({"spinning_score": 0.9}), encoding="utf-8"
            )
            (cache / "loop-wald-sprt-alarm.json").write_text(
                json.dumps({"decision": "ABANDON"}), encoding="utf-8"
            )
            (cache / "wrong-turn-pmi.json").write_text(
                json.dumps({"pmi_alarm": True, "pmi_proxy_score": 0.7}),
                encoding="utf-8",
            )
            (cache / "ontrack-kl-alarm.json").write_text(
                json.dumps({"status": "ok", "kl_nats": 0.0}), encoding="utf-8"
            )
            r = run(cache=cache)
            assert r["decision"] == "RESTART", r
            assert r["snell_score"] >= 0.6, r
            assert r["session_id"] == "s1", r
            assert r["step_count"] == 12, r
            assert r["first_error_step"] == 2, r
            assert r["token_burn_rate"] > 0, r
            loaded = json.loads((cache / OUT_NAME).read_text(encoding="utf-8"))
            assert loaded["decision"] == "RESTART"
            assert isinstance(loaded["ts"], (int, float))
            assert loaded["remedy"]
    except Exception as e:
        failures.append(f"io_restart: {e}")

    try:
        long_sid = "s" * 12000
        rows = [
            {
                "ts": i,
                "session_id": long_sid,
                "success": True,
                "token_estimate": 1,
            }
            for i in range(8)
        ]
        sid, sess = _session_rows(rows)
        assert sid == long_sid
        m = session_metrics(sess)
        assert m["step_count"] == 8
        assert m["first_error_step"] is None
    except Exception as e:
        failures.append(f"long_input: {e}")

    if failures:
        print("FAIL")
        for f in failures:
            print(f)
        return 1
    print("PASS")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Snell optimal stopping for reasoning loop")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        sys.exit(self_test())
    try:
        print(json.dumps(run(), indent=2))
    except Exception:
        fallback = build_payload("", empty_metrics(), {
            "spinning_score": 0.0,
            "sprt_decision": "CONTINUE",
            "pmi_proxy_score": 0.0,
            "kl_nats": 0.0,
        })
        fallback["error"] = "shadow_path_failed"
        try:
            print(json.dumps(fallback, indent=2))
        except Exception:
            print('{"decision":"CONTINUE","error":"shadow_path_failed"}')
        sys.exit(0)


if __name__ == "__main__":
    main()
