#!/usr/bin/env python3
"""routing-exp3-reward-collector.py — feed session skill-access rewards into EXP3.

Reads skill-access.log, joins a [0,1] proxy reward from compliance-scores.jsonl
(fallback: turn-behavior success, else 0.5), then applies the EXP3 update:

    p_i = (1-gamma) w_i/sum(w) + gamma/n
    w[s] *= exp(gamma * r / (n * p_s))
    normalize weights to sum to 1
    T += 1

Idempotent via a processed-key cursor. --dry-run computes but does not write.
Bare invocation (cron) runs for real.

Source: Auer et al. EXP3; existing routing-exp3-adversarial.py mixed strategy.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

GAMMA = 0.1
EPS = 1e-15
NEUTRAL = 0.5
MAX_PROCESSED_KEYS = 20000


def _cache_dir() -> Path:
    override = os.environ.get("HERMES_CACHE_DIR", "").strip()
    p = Path(override) if override else (_hermes_root / "cache")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, FileNotFoundError, json.JSONDecodeError):
        return default


def _clip01(x: float) -> float:
    if x < 0.0:
        return 0.0
    if x > 1.0:
        return 1.0
    return float(x)


def _parse_ts(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("Z", "+00:00")
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        try:
            return float(s)
        except Exception:
            return None


def normalize_skill(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return ""
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    return name.strip()


def event_key(rec: dict) -> str:
    return "|".join(
        (
            str(rec.get("ts") or ""),
            str(rec.get("session") or rec.get("session_id") or ""),
            normalize_skill(str(rec.get("skill") or rec.get("name") or "")),
        )
    )


def row_compliance_score(rec: dict) -> float | None:
    if not isinstance(rec, dict):
        return None
    raw = rec.get("compliance_score")
    if raw is not None:
        try:
            return _clip01(float(raw))
        except (TypeError, ValueError):
            pass
    parts = []
    for k in ("accuracy", "explainability", "robustness"):
        v = rec.get(k)
        if v is None:
            continue
        try:
            parts.append(_clip01(float(v)))
        except (TypeError, ValueError):
            continue
    if parts:
        return sum(parts) / len(parts)
    return None


def mixed_strategy(weights: list[float], gamma: float = GAMMA) -> list[float]:
    n = len(weights)
    if n == 0:
        return []
    s = sum(max(EPS, w) for w in weights) or float(n)
    return [(1.0 - gamma) * (max(EPS, w) / s) + gamma / n for w in weights]


def exp3_update_named(
    wmap: dict[str, float], skill: str, reward: float, gamma: float = GAMMA
) -> dict[str, float]:
    """Multiplicative EXP3 update then L1-normalize. Adds skill if missing."""
    r = _clip01(reward)
    if skill not in wmap:
        n0 = max(len(wmap), 1)
        wmap = dict(wmap)
        wmap[skill] = 1.0 / n0
    names = list(wmap.keys())
    weights = [max(EPS, float(wmap[n])) for n in names]
    n = len(names)
    p = mixed_strategy(weights, gamma)
    try:
        idx = names.index(skill)
    except ValueError:
        return wmap
    pi = max(p[idx], EPS)
    scale = math.exp(gamma * r / (n * pi))
    weights[idx] = max(EPS, weights[idx] * scale)
    total = sum(weights) or 1.0
    return {names[i]: weights[i] / total for i in range(n)}


def _iter_jsonl(path: Path):
    if not path.exists():
        return
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def load_access_events(path: Path) -> list[dict]:
    events = []
    if not path.exists():
        return events
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                skill = normalize_skill(str(rec.get("skill") or rec.get("name") or ""))
                if not skill:
                    continue
                events.append(
                    {
                        "ts": rec.get("ts"),
                        "session": str(rec.get("session") or rec.get("session_id") or ""),
                        "skill": skill,
                    }
                )
    except OSError:
        return events
    return events


def index_scores(path: Path, scorer) -> dict[str, list[float]]:
    by_sid: dict[str, list[float]] = defaultdict(list)
    for rec in _iter_jsonl(path):
        sid = rec.get("session_id") or rec.get("session")
        if not sid:
            continue
        sc = scorer(rec)
        if sc is None:
            continue
        by_sid[str(sid)].append(sc)
    return by_sid


def turn_success_score(rec: dict) -> float | None:
    if "success" not in rec:
        return None
    v = rec.get("success")
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    try:
        return _clip01(float(v))
    except (TypeError, ValueError):
        return None


def reward_for_session(
    session: str,
    compliance: dict[str, list[float]],
    turns: dict[str, list[float]],
) -> tuple[float, str]:
    if session and session in compliance and compliance[session]:
        vals = compliance[session]
        return _clip01(sum(vals) / len(vals)), "compliance_score"
    if session and session in turns and turns[session]:
        vals = turns[session]
        return _clip01(sum(vals) / len(vals)), "task_completion"
    return NEUTRAL, "neutral"


def load_exp3_state(cache: Path) -> dict:
    state = _load_json(cache / "routing-exp3-state.json", {})
    if not isinstance(state, dict) or not state.get("weights"):
        alt = _load_json(cache / "routing-exp3-skill-weights.json", {})
        if isinstance(alt, dict) and alt.get("weights"):
            state = alt
    if not isinstance(state, dict):
        state = {}
    w = state.get("weights") if isinstance(state.get("weights"), dict) else {}
    weights = {str(k): max(EPS, float(v)) for k, v in w.items() if v is not None}
    if not weights:
        index = _load_json(cache / "skill-router-index.json", {})
        names = []
        skills = index.get("skills") if isinstance(index, dict) else None
        if isinstance(skills, list):
            names = [s.get("name") for s in skills if isinstance(s, dict) and s.get("name")]
        if names:
            u = 1.0 / len(names)
            weights = {str(n): u for n in names}
    T = int(state.get("T", 0) or 0)
    gamma = float(state.get("gamma", GAMMA) or GAMMA)
    return {
        "ts": state.get("ts"),
        "T": T,
        "n": len(weights),
        "gamma": gamma,
        "weights": weights,
        "p": state.get("p") if isinstance(state.get("p"), dict) else {},
    }


def apply_events(
    state: dict,
    events: list[dict],
    compliance: dict[str, list[float]],
    turns: dict[str, list[float]],
    processed: set[str],
    gamma: float,
) -> tuple[dict, list[dict], list[str]]:
    wmap = dict(state.get("weights") or {})
    T = int(state.get("T", 0) or 0)
    audit = []
    new_keys = []
    for ev in events:
        key = event_key(ev)
        if key in processed:
            continue
        skill = ev["skill"]
        r, source = reward_for_session(ev.get("session") or "", compliance, turns)
        if skill not in wmap:
            n0 = max(len(wmap), 1)
            wmap[skill] = 1.0 / n0
        names = list(wmap.keys())
        weights = [wmap[n] for n in names]
        probs = mixed_strategy(weights, gamma)
        p_t = probs[names.index(skill)] if skill in names else None
        wmap = exp3_update_named(wmap, skill, r, gamma)
        T += 1
        processed.add(key)
        new_keys.append(key)
        audit.append(
            {
                "ts": time.time(),
                "event_ts": ev.get("ts"),
                "session": ev.get("session"),
                "skill": skill,
                "reward": r,
                "reward_source": source,
                "p": p_t,
                "T": T,
            }
        )
    n = len(wmap)
    names = list(wmap.keys())
    weights = [wmap[n_] for n_ in names]
    p = mixed_strategy(weights, gamma) if names else []
    new_state = {
        "ts": time.time(),
        "T": T,
        "n": n,
        "gamma": gamma,
        "weights": wmap,
        "p": {names[i]: p[i] for i in range(n)},
        "source": "routing-exp3-reward-collector",
    }
    return new_state, audit, new_keys


def _lock_path(cache: Path) -> Path:
    return cache / "routing-exp3-reward-collector.lock"


def run(cache: Path | None = None, dry_run: bool = False) -> dict:
    cache = cache or _cache_dir()
    lock_f = None
    if not dry_run:
        try:
            lock_f = open(_lock_path(cache), "a+", encoding="utf-8")
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if lock_f is not None:
                try:
                    lock_f.close()
                except Exception:
                    pass
            return {"ok": False, "error": "lock_held", "updates": 0}
    try:
        events = load_access_events(cache / "skill-access.log")
        compliance = index_scores(cache / "compliance-scores.jsonl", row_compliance_score)
        turns = index_scores(cache / "turn-behavior.jsonl", turn_success_score)
        cursor = _load_json(cache / "routing-exp3-reward-cursor.json", {})
        processed = set(cursor.get("processed") or []) if isinstance(cursor, dict) else set()
        state = load_exp3_state(cache)
        gamma = float(state.get("gamma") or GAMMA)
        new_state, audit, _new_keys = apply_events(
            state, events, compliance, turns, processed, gamma
        )
        result = {
            "ok": True,
            "dry_run": dry_run,
            "access_events": len(events),
            "updates": len(audit),
            "T": new_state["T"],
            "n": new_state["n"],
            "skipped_already_processed": max(0, len(events) - len(audit)),
        }
        if dry_run:
            result["preview"] = audit[:10]
            return result
        _atomic_write_json(cache / "routing-exp3-state.json", new_state)
        _atomic_write_json(cache / "routing-exp3-skill-weights.json", new_state)
        if audit:
            rewards_path = cache / "routing-exp3-rewards.jsonl"
            with rewards_path.open("a", encoding="utf-8") as fh:
                for row in audit:
                    fh.write(json.dumps(row) + "\n")
        keep = list(processed)
        if len(keep) > MAX_PROCESSED_KEYS:
            keep = keep[-MAX_PROCESSED_KEYS:]
        _atomic_write_json(
            cache / "routing-exp3-reward-cursor.json",
            {"processed": keep, "last_T": new_state["T"], "ts": time.time()},
        )
        return result
    finally:
        if lock_f is not None:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                lock_f.close()
            except Exception:
                pass


def self_test() -> dict:
    failures = []
    try:
        w = {"a": 0.5, "b": 0.5}
        w2 = exp3_update_named(w, "a", 1.0)
        assert abs(sum(w2.values()) - 1.0) < 1e-9
        assert w2["a"] > w2["b"]
        assert all(0.0 < v <= 1.0 for v in w2.values())
    except Exception as e:
        failures.append(f"update: {e}")
    try:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "skill-access.log").write_text(
                json.dumps({"ts": "2026-01-01T00:00:00+00:00", "skill": "alpha", "session": "s1"})
                + "\n"
                + json.dumps({"ts": "2026-01-01T00:01:00+00:00", "skill": "beta", "session": "s2"})
                + "\n"
                + "not-json\n"
            )
            (d / "compliance-scores.jsonl").write_text(
                json.dumps({"session_id": "s1", "compliance_score": 1.0}) + "\n"
            )
            (d / "turn-behavior.jsonl").write_text(
                json.dumps({"session_id": "s2", "success": False}) + "\n"
            )
            (d / "routing-exp3-state.json").write_text(
                json.dumps({"T": 0, "gamma": 0.1, "weights": {"alpha": 0.5, "beta": 0.5}})
            )
            dry = run(cache=d, dry_run=True)
            assert dry["updates"] == 2
            assert not (d / "routing-exp3-rewards.jsonl").exists()
            live = run(cache=d, dry_run=False)
            assert live["updates"] == 2
            assert (d / "routing-exp3-rewards.jsonl").exists()
            st = json.loads((d / "routing-exp3-state.json").read_text())
            assert st["T"] == 2
            assert abs(sum(st["weights"].values()) - 1.0) < 1e-8
            assert st["weights"]["alpha"] > st["weights"]["beta"]
            again = run(cache=d, dry_run=False)
            assert again["updates"] == 0
            st2 = json.loads((d / "routing-exp3-state.json").read_text())
            assert st2["T"] == 2
    except Exception as e:
        failures.append(f"io: {e}")
    try:
        with tempfile.TemporaryDirectory() as td:
            r = run(cache=Path(td), dry_run=False)
            assert r["ok"] is True
            assert r["updates"] == 0
    except Exception as e:
        failures.append(f"missing: {e}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Collect proxy rewards and update EXP3 weights")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r, indent=2))
        sys.exit(0 if r["self_test"] == "PASS" else 1)
    try:
        r = run(dry_run=args.dry_run)
        print(json.dumps(r, indent=2))
        sys.exit(0 if r.get("ok") else 1)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
