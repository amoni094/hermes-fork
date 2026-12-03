"""prm-gate — post_tool_call advisory process-reward scorer.

Scores each tool step via step-level-prm-scorer.py (ToolPRMBench-style PRM).
Advisory only: never blocks, never raises into the host.

Writes cache/prm-gate.json every 30s per session. On alarm (mean_prm < 0.0)
also writes cache/prm-gate-alarm.json for wrong-turn-gate to read.

ISS_GAIN = 0.1 (Sontag small-gain remainder; fail-open). Stdlib only.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sqlite3
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

logger = logging.getLogger("prm-gate")

ISS_GAIN = 0.1
WINDOW = 20
WRITE_COOLDOWN_SECS = 30
ALARM_MEAN_PRM = 0.0  # net negative: more backtracks+redundancy than completions

_STEPS: dict[str, deque] = {}
_SEEN: dict[str, set] = {}
_LAST_WRITE: dict[str, float] = {}
_SCORER: Any = None
_SCORER_TRIED = False


def _hermes_root() -> Path:
    hh = os.environ.get("HERMES_HOME", "").strip()
    base = Path(hh).expanduser() if hh else Path.home() / ".hermes"
    if base.parent.name == "profiles":
        return base.parent.parent
    return base


def _profile_root() -> Path:
    hh = os.environ.get("HERMES_HOME", "").strip()
    base = Path(hh).expanduser() if hh else Path.home() / ".hermes"
    if base.parent.name == "profiles":
        return base
    profile = os.environ.get("HERMES_PROFILE", "fork").strip() or "fork"
    return base / "profiles" / profile


def _cache() -> Path:
    return _profile_root() / "cache"


def _scorer_path() -> Path:
    return _hermes_root() / "hermes-scripts" / "step-level-prm-scorer.py"


def _load_scorer() -> Any:
    """Import step-level-prm-scorer.py. Returns module or None. Fail-open."""
    global _SCORER, _SCORER_TRIED
    if _SCORER is not None:
        return _SCORER
    if _SCORER_TRIED:
        return None
    _SCORER_TRIED = True
    try:
        path = _scorer_path()
        if not path.is_file():
            logger.debug("prm-gate: scorer not found at %s", path)
            return None
        spec = importlib.util.spec_from_file_location("step_level_prm_scorer", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["step_level_prm_scorer"] = mod  # required before exec_module (Py3.14)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        if not callable(getattr(mod, "score_step", None)):
            sys.modules.pop("step_level_prm_scorer", None)
            return None
        _SCORER = mod
        return mod
    except ImportError as exc:
        logger.debug("prm-gate: scorer ImportError (skip scoring): %s", exc)
        sys.modules.pop("step_level_prm_scorer", None)
        return None
    except Exception as exc:
        logger.debug("prm-gate: failed to import scorer: %s", exc)
        sys.modules.pop("step_level_prm_scorer", None)
        return None


def _atomic_write(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _write_trajectory_audit(sid: str, step_count: int, quality_score: float) -> None:
    """INSERT trajectory_audits row on PRM alarm. Fail-open. Never raises."""
    if not (quality_score < 0.0):
        return
    try:
        db = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            conn.execute(
                "INSERT INTO trajectory_audits "
                "(ts, episode_id, step_count, quality_score) VALUES (?, ?, ?, ?)",
                (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    sid,
                    step_count,
                    quality_score,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _infer_success(result: Any, kwargs: dict) -> bool:
    status = str(kwargs.get("status") or "").strip().lower()
    if status in {"error", "failed", "fail", "timeout"}:
        return False
    if kwargs.get("error_type") or kwargs.get("error_message"):
        return False
    if isinstance(result, dict):
        if result.get("success") is False or result.get("ok") is False:
            return False
        if result.get("error"):
            return False
        exit_code = result.get("exit_code")
        if exit_code not in (None, 0, "0"):
            return False
        if result.get("success") is True or result.get("ok") is True or result.get("achieved"):
            return True
    if result is None:
        return status in {"ok", "success", "completed"}
    return True


def _session_steps(session_id: str) -> deque:
    sid = session_id or "_default"
    dq = _STEPS.get(sid)
    if dq is None:
        dq = deque(maxlen=WINDOW)
        _STEPS[sid] = dq
        _SEEN[sid] = set()
    return dq


def _prune_sessions() -> None:
    if len(_STEPS) <= 64:
        return
    oldest = sorted(_LAST_WRITE.items(), key=lambda kv: kv[1]) if _LAST_WRITE else []
    drop = [k for k, _ in oldest[:16]] if oldest else list(_STEPS.keys())[:16]
    for k in drop:
        _STEPS.pop(k, None)
        _SEEN.pop(k, None)
        _LAST_WRITE.pop(k, None)


def _maybe_write(sid: str, payload: dict, alarm: bool) -> None:
    now = time.time()
    if (now - _LAST_WRITE.get(sid, 0.0)) < WRITE_COOLDOWN_SECS:
        return
    cache = _cache()
    alarm_path = cache / "prm-gate-alarm.json"
    try:
        _atomic_write(cache / "prm-gate.json", payload)
        if alarm:
            _atomic_write(alarm_path, payload)
    except Exception:
        return
    _LAST_WRITE[sid] = now
    if not alarm:
        try:
            if alarm_path.is_file():
                prev = json.loads(alarm_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(prev, dict) and prev.get("session_id") == sid:
                    alarm_path.unlink()
        except Exception:
            pass
    if alarm:
        try:
            _write_trajectory_audit(sid, payload["n_steps"], payload["mean_prm"])
        except Exception:
            pass
    _prune_sessions()


def on_post_tool_call(
    *,
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    session_id: str = "",
    turn_id: str = "",
    **kwargs: Any,
) -> None:
    """Score this tool step; write advisory JSON. Never blocks. Fail-open."""
    try:
        mod = _load_scorer()
        if mod is None:
            return
        score_step = getattr(mod, "score_step", None)
        if not callable(score_step):
            return

        sid = str(session_id or "")
        step = {
            "tool": tool_name,
            "action": tool_name,
            "args": args if isinstance(args, dict) else {},
            "success": _infer_success(result, kwargs),
            "turn_id": str(turn_id or ""),
        }
        dq = _session_steps(sid)
        seen = _SEEN.setdefault(sid or "_default", set())
        row = score_step(step, seen)
        if not isinstance(row, dict):
            return
        dq.append(row)

        scores = [float(r.get("prm_score") or 0.0) for r in dq]
        n = len(scores)
        if n == 0:
            return
        mean_prm = round(sum(scores) / float(n), 6)
        min_prm = round(min(scores), 6)
        alarm = bool(mean_prm < ALARM_MEAN_PRM)

        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "session_id": sid,
            "mean_prm": mean_prm,
            "min_prm": min_prm,
            "alarm": alarm,
            "n_steps": n,
        }
        if alarm:
            logger.info(
                "prm-gate: ALARM mean_prm=%s min_prm=%s n=%s session=%s",
                mean_prm,
                min_prm,
                n,
                sid[:16] if sid else "?",
            )
        _maybe_write(sid or "_default", payload, alarm)
    except Exception as exc:
        logger.debug("prm-gate: on_post_tool_call suppressed: %s", exc)


def register(ctx: Any) -> None:
    """Register post_tool_call. Fail-open. Never blocks."""
    try:
        if not ctx.get_config("enabled", True):
            return
        ctx.register_hook("post_tool_call", on_post_tool_call)
        logger.debug("prm-gate: registered post_tool_call hook")
    except Exception as exc:
        logger.warning("prm-gate: failed to register: %s", exc)
