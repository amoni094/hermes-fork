"""tool-loop-guard — pre_tool_call duplicate / circular tool-call detector.

Soft guard only: never skips a tool call. Tracks per-session (tool, args_hash)
pairs in memory; logs WARN/ALARM off the hot path.

ASSUME: pre_tool_call cannot inject LLM context; skip is too risky.
GUARANTEE: never raises; never returns skip=True; stdlib only.
# inner_objective == outer_objective: True
# inner_objective: detect duplicate/circular tool calls
# outer_objective: interrupt wrong-turn loops without blocking dispatch
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any

logger = logging.getLogger("tool-loop-guard")

ISS_GAIN = 0.2
EPS_DP = 0.0

WINDOW = 20
FLUSH_EVERY = 10
THRASH_TOOL_N = 5

_LOCK = threading.Lock()
# session_id -> {recent, tools, pair_counts, n, warns, alarms, thrash_hits}
_SESSION_STATE: dict[str, dict[str, Any]] = {}


def _cache_dir() -> Path:
    base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    profile = os.environ.get("HERMES_PROFILE", "")
    if profile and "profiles" not in str(base):
        return base / "profiles" / profile / "cache"
    return base / "cache"


def _normalize_args(args: Any) -> str:
    if args is None:
        return "{}"
    if isinstance(args, str):
        return args
    if isinstance(args, dict):
        try:
            return json.dumps(args, sort_keys=True, default=str, separators=(",", ":"))
        except Exception:
            return str(args)
    try:
        return json.dumps(args, sort_keys=True, default=str, separators=(",", ":"))
    except Exception:
        return str(args)


def _args_hash(args: Any) -> str:
    blob = _normalize_args(args).encode("utf-8", "replace")
    return hashlib.sha256(blob).hexdigest()[:16]


def _session_entry(session_id: str) -> dict[str, Any]:
    sid = session_id or "_default"
    entry = _SESSION_STATE.get(sid)
    if entry is None:
        entry = {
            "recent": deque(maxlen=WINDOW),  # (tool_name, args_hash)
            "tools": deque(maxlen=WINDOW),
            "pair_counts": Counter(),
            "n": 0,
            "warns": 0,
            "alarms": 0,
            "thrash_hits": 0,
        }
        _SESSION_STATE[sid] = entry
    return entry


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, default=str) + "\n"
    with open(str(path), "a", encoding="utf-8") as fh:
        try:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX)
        except Exception:
            pass
        fh.write(line)


def _flush_state() -> None:
    """Amortized snapshot. Not on the per-call hot path except every FLUSH_EVERY."""
    try:
        sessions: dict[str, Any] = {}
        for sid, entry in _SESSION_STATE.items():
            sessions[sid] = {
                "n": int(entry.get("n", 0)),
                "warns": int(entry.get("warns", 0)),
                "alarms": int(entry.get("alarms", 0)),
                "thrash_hits": int(entry.get("thrash_hits", 0)),
                "recent": [list(p) for p in list(entry.get("recent") or ())],
                "pair_counts": {
                    f"{k[0]}|{k[1]}": int(v)
                    for k, v in dict(entry.get("pair_counts") or {}).items()
                },
            }
        _atomic_write_json(
            _cache_dir() / "tool-loop-guard-state.json",
            {"ts": datetime.now(UTC).isoformat(), "sessions": sessions},
        )
    except Exception as exc:
        logger.debug("tool-loop-guard: state flush failed: %s", exc)


def _emit_event(level: str, record: dict[str, Any]) -> None:
    try:
        rec = dict(record)
        rec["ts"] = datetime.now(UTC).isoformat()
        rec["level"] = level
        _append_jsonl(_cache_dir() / "tool-loop-guard.jsonl", rec)
        if level == "ALARM":
            logger.warning("tool-loop-guard ALARM: %s", rec.get("message", rec))
        else:
            logger.warning("tool-loop-guard WARN: %s", rec.get("message", rec))
    except Exception as exc:
        logger.debug("tool-loop-guard: event write failed: %s", exc)


def on_pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Detect duplicate/circular calls. Soft guard: never skip."""
    try:
        if not session_id:
            session_id = str(kwargs.get("session_id") or "")
        if not tool_name:
            return None
        ahash = _args_hash(args)
        pair = (str(tool_name), ahash)
        now = time.time()
        warn = False
        level = ""
        kind = ""
        window_pair = 0
        session_pair = 0
        window_tool = 0

        with _LOCK:
            entry = _session_entry(session_id)
            entry["recent"].append(pair)
            entry["tools"].append(str(tool_name))
            entry["n"] = int(entry["n"]) + 1
            entry["pair_counts"][pair] += 1
            entry["last_ts"] = now
            window_pair = sum(1 for p in entry["recent"] if p == pair)
            session_pair = int(entry["pair_counts"][pair])
            window_tool = sum(1 for t in entry["tools"] if t == str(tool_name))
            n = int(entry["n"])

            if window_pair >= 2:
                warn = True
                kind = "duplicate"
                if session_pair >= 3:
                    level = "ALARM"
                    entry["alarms"] = int(entry["alarms"]) + 1
                else:
                    level = "WARN"
                    entry["warns"] = int(entry["warns"]) + 1

            if window_tool >= THRASH_TOOL_N:
                warn = True
                entry["thrash_hits"] = int(entry["thrash_hits"]) + 1
                if not kind:
                    kind = "thrash"
                else:
                    kind = f"{kind}+thrash"
                if int(entry["thrash_hits"]) >= 2:
                    if level != "ALARM":
                        entry["alarms"] = int(entry["alarms"]) + 1
                    level = "ALARM"
                elif not level:
                    level = "WARN"
                    entry["warns"] = int(entry["warns"]) + 1

            should_flush = n % FLUSH_EVERY == 0

        if level:
            _emit_event(
                level,
                {
                    "session_id": session_id or "_default",
                    "tool_name": str(tool_name),
                    "args_hash": ahash,
                    "window_pair": window_pair,
                    "session_pair": session_pair,
                    "window_tool": window_tool,
                    "kind": kind,
                    "message": (
                        f"{kind} {tool_name} hash={ahash} "
                        f"window={window_pair}/{WINDOW} session={session_pair}"
                    ),
                },
            )

        if should_flush:
            _flush_state()

        if warn:
            return {
                "skip": False,
                "warn": True,
                "message": (
                    f"tool-loop-guard: repeated {tool_name} "
                    f"(window_pair={window_pair}, session_pair={session_pair})"
                ),
            }
        return None
    except Exception as exc:
        logger.debug("tool-loop-guard: fail-open: %s", exc)
        return None


def register(ctx: Any) -> None:
    """Register with Hermes plugin context. Fail-open."""
    try:
        enabled = True
        try:
            enabled = bool(ctx.get_config("enabled", True))
        except Exception:
            enabled = True
        if not enabled:
            return
        ctx.register_hook("pre_tool_call", on_pre_tool_call)
        logger.debug("tool-loop-guard: registered pre_tool_call")
    except Exception as exc:
        logger.warning("tool-loop-guard: failed to register: %s", exc)
