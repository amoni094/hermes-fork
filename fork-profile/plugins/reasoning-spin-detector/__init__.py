"""reasoning-spin-detector — post_tool_call tool-sequence cycle detector.

Tracks last 30 tool names per session. Period-2 / period-3 n-gram cycles plus
an Erdos-Szekeres concentration check. Observer only: never mutates results.

ASSUME: post_tool_call cannot inject LLM context.
GUARANTEE: never raises; stdlib only; hot path is in-memory.
# inner_objective == outer_objective: True
# inner_objective: detect spinning tool-name cycles
# outer_objective: surface wrong-turn loops without blocking tools
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
from bisect import bisect_left
from collections import deque
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any

logger = logging.getLogger("reasoning-spin-detector")

ISS_GAIN = 0.2
EPS_DP = 0.0

SEQ_MAX = 30
K_MIN = 6
K_MAX = 12

_LOCK = threading.Lock()
# session_id -> deque of tool_names (maxlen 30)
_SESSION_STATE: dict[str, deque] = {}
_SPIN_HITS: dict[str, int] = {}


def _cache_dir() -> Path:
    base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    profile = os.environ.get("HERMES_PROFILE", "")
    if profile and "profiles" not in str(base):
        return base / "profiles" / profile / "cache"
    return base / "cache"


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


def _lis_len(seq: list[int]) -> int:
    """Patience-sorting LIS length (Erdos-Szekeres monotone run)."""
    piles: list[int] = []
    for x in seq:
        i = bisect_left(piles, x)
        if i == len(piles):
            piles.append(x)
        else:
            piles[i] = x
    return len(piles)


def _erdos_szekeres_run(names: list[str]) -> bool:
    """True when the recent window is a small-alphabet oscillation / run.

    Any sequence longer than (a-1)(b-1) has an increasing subsequence of
    length a or a decreasing one of length b. A long window whose LIS and
    LDS are both tiny is forced into a tight cycle (spinning).
    """
    if len(names) < 6:
        return False
    window = names[-12:] if len(names) >= 12 else names
    uniq = list(dict.fromkeys(window))
    if len(uniq) <= 3 and len(window) >= 9:
        return True
    rank = {name: i for i, name in enumerate(uniq)}
    ranks = [rank[n] for n in window]
    lis = _lis_len(ranks)
    lds = _lis_len([-r for r in ranks])
    if len(window) >= 8 and max(lis, lds) <= 2 and len(uniq) >= 2:
        return True
    longest = 1
    run = 1
    for i in range(1, len(window)):
        if window[i] == window[i - 1]:
            run += 1
            longest = max(longest, run)
        else:
            run = 1
    return longest >= 5


def _period2(names: list[str]) -> bool:
    if len(names) < 6:
        return False
    c = names[-6:]
    return c[-1] == c[-3] == c[-5] and c[-2] == c[-4] == c[-6]


def _period3(names: list[str]) -> bool:
    if len(names) < 9:
        return False
    c = names[-9:]
    return (
        c[-1] == c[-4] == c[-7]
        and c[-2] == c[-5] == c[-8]
        and c[-3] == c[-6] == c[-9]
    )


def _ngram_cycle(names: list[str]) -> tuple[int, int] | None:
    """Return (period, k) if last k in [6,12] repeats with period 2 or 3."""
    n = len(names)
    for k in range(K_MIN, K_MAX + 1):
        if n < k:
            continue
        window = names[-k:]
        for period in (2, 3):
            if k % period != 0:
                continue
            if all(window[i] == window[i % period] for i in range(k)):
                return period, k
    return None


def _detect(names: list[str]) -> dict[str, Any] | None:
    if _period2(names):
        return {"kind": "period-2", "period": 2, "k": 6}
    if _period3(names):
        return {"kind": "period-3", "period": 3, "k": 9}
    ngram = _ngram_cycle(names)
    if ngram is not None:
        period, k = ngram
        return {"kind": "ngram-cycle", "period": period, "k": k}
    if _erdos_szekeres_run(names):
        return {"kind": "erdos-szekeres-run", "period": 0, "k": min(12, len(names))}
    return None


def _emit_spin(session_id: str, tool_name: str, names: list[str], hit: dict[str, Any]) -> None:
    ts = datetime.now(UTC).isoformat()
    record = {
        "ts": ts,
        "session_id": session_id or "_default",
        "tool_name": tool_name,
        "kind": hit["kind"],
        "period": hit["period"],
        "k": hit["k"],
        "tail": names[-12:],
        "alarm": True,
        "severity": "MEDIUM",
        "alarm_type": "spinning",
        "reason": f"tool sequence cycle kind={hit['kind']} period={hit['period']} k={hit['k']}",
        "message": (
            f"reasoning-spin-detector: {hit['kind']} "
            f"period={hit['period']} last={names[-6:]}"
        ),
    }
    try:
        _append_jsonl(_cache_dir() / "spinning-detector.jsonl", record)
    except Exception as exc:
        logger.debug("reasoning-spin-detector: jsonl write failed: %s", exc)
    try:
        _atomic_write_json(_cache_dir() / "spinning-alarm.json", record)
    except Exception as exc:
        logger.debug("reasoning-spin-detector: alarm write failed: %s", exc)
    msg = record["message"]
    try:
        sys.stderr.write(f"[reasoning-spin-detector] WARN: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass
    logger.warning("%s", msg)


def on_post_tool_call(
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    session_id: str = "",
    **kwargs: Any,
) -> None:
    """Append tool_name to the session sequence; alarm on cycles. Fail-open."""
    try:
        if not session_id:
            session_id = str(kwargs.get("session_id") or "")
        if not tool_name:
            return
        sid = session_id or "_default"
        with _LOCK:
            seq = _SESSION_STATE.get(sid)
            if seq is None:
                seq = deque(maxlen=SEQ_MAX)
                _SESSION_STATE[sid] = seq
            seq.append(str(tool_name))
            names = list(seq)
        hit = _detect(names)
        if hit is None:
            return
        with _LOCK:
            _SPIN_HITS[sid] = int(_SPIN_HITS.get(sid, 0)) + 1
        _emit_spin(sid, str(tool_name), names, hit)
    except Exception as exc:
        logger.debug("reasoning-spin-detector: fail-open: %s", exc)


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
        ctx.register_hook("post_tool_call", on_post_tool_call)
        logger.debug("reasoning-spin-detector: registered post_tool_call")
    except Exception as exc:
        logger.warning("reasoning-spin-detector: failed to register: %s", exc)
