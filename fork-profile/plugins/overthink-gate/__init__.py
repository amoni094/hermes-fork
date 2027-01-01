"""overthink-gate — post_llm_call plugin that checks reasoning traces for
overthinking (reversal of a correct committed answer without new evidence).

Wires token-budget-controller.py's cmd_overthink_check into the agent loop.

Theory: arXiv:2604.10739 — overthinking patterns reverse correct answers without
tool-grounded evidence. By detecting this mid-trace (via post_llm_call), we can
inject a "verify before reverting" note into the NEXT turn's context via
cache/overthink-gate.json (read by wrong-turn-gate on the subsequent pre_llm_call).

ISS_GAIN = 0.15. Fail-open. Stdlib only. Never raises into host.

Design:
  post_llm_call: receives the reasoning trace (thinking_content, text, etc.)
  → runs cmd_overthink_check → writes cache/overthink-gate.json
  → wrong-turn-gate pre_llm_call reads this on next turn and injects hint if needed
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("overthink-gate")

ISS_GAIN = 0.15

# Cache age threshold: ignore signals older than 2 minutes
SIGNAL_MAX_AGE = 120
# Min trace length to bother checking (avoid false positives on short outputs)
MIN_TRACE_LEN = 200
# Cooldown: don't check the same session more than once per 90 seconds
_LAST_CHECK: dict[str, float] = {}
_CHECK_COOLDOWN = 90

# Transition markers for answer-oscillation counting (Wait/actually/reconsider/…).
COMMITMENT_SIGNALS = re.compile(
    r"\b(?:wait|actually|let me reconsider|on second thought|I was wrong|reconsider|hmm)\b",
    re.IGNORECASE,
)


def _profile_root() -> Path:
    hh = os.environ.get("HERMES_HOME", "").strip()
    base = Path(hh).expanduser() if hh else Path.home() / ".hermes"
    if base.parent.name == "profiles":
        return base
    profile = os.environ.get("HERMES_PROFILE", "fork").strip() or "fork"
    return base / "profiles" / profile


def _cache() -> Path:
    return _profile_root() / "cache"


def _tbc_path() -> Path:
    hh = os.environ.get("HERMES_HOME", "").strip()
    base = Path(hh).expanduser() if hh else Path.home() / ".hermes"
    if base.parent.name == "profiles":
        base = base.parent.parent
    return base / "hermes-scripts" / "token-budget-controller.py"


def _load_tbc():
    """Import token-budget-controller module. Returns module or None."""
    try:
        path = _tbc_path()
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("token_budget_controller", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod
    except Exception as exc:
        logger.debug("overthink-gate: failed to import tbc: %s", exc)
        return None


def _atomic_write(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _extract_trace(kwargs: dict) -> str:
    """Extract reasoning trace from post_llm_call kwargs."""
    # Try multiple slots where reasoning may be
    for key in ("thinking_content", "reasoning_trace", "extended_thinking", "trace"):
        val = kwargs.get(key)
        if isinstance(val, str) and len(val.strip()) > 0:
            return val.strip()
        if isinstance(val, list):
            combined = "\n".join(str(v) for v in val if v)
            if combined.strip():
                return combined.strip()

    # Fallback: check model_response
    resp = kwargs.get("model_response") or kwargs.get("response") or kwargs.get("text")
    if isinstance(resp, str) and len(resp) > MIN_TRACE_LEN:
        return resp[:8000]  # Cap to avoid huge traces

    return ""


def _count_oscillations(trace: str) -> int:
    """arXiv:2604.10739 Fig 5: oscillation count r=0.78 with negative flips, P@80R=71.5%"""
    if not isinstance(trace, str) or not trace:
        return 0
    parts = COMMITMENT_SIGNALS.split(trace)
    count = 0
    for seg in parts[1:]:
        if len(seg.strip()) >= 50:
            count += 1
    return int(count)


def _fused_overthink_score(reversals, oscillations, certainty_score) -> float:
    """arXiv:2604.10739 Table 4: fused signal r=0.82, P@80R=76.3%"""
    try:
        r = float(reversals or 0)
        o = float(oscillations or 0)
        c = float(certainty_score or 0.0)
    except (TypeError, ValueError):
        return 0.0
    score = (
        0.4 * min(r / 3.0, 1.0)
        + 0.4 * min(o / 4.0, 1.0)
        + 0.2 * max(0.0, 1.0 - c)
    )
    return max(0.0, min(1.0, float(score)))


def on_post_llm_call(
    *,
    session_id: str = "",
    turn_id: str = "",
    **kwargs: Any,
) -> None:
    """Check reasoning trace for overthinking. Write alarm to cache. Fail-open."""
    try:
        sid = str(session_id or "")

        # Cooldown
        if sid and (time.time() - _LAST_CHECK.get(sid, 0.0)) < _CHECK_COOLDOWN:
            return

        trace = _extract_trace(kwargs)
        if len(trace) < MIN_TRACE_LEN:
            return

        mod = _load_tbc()
        if mod is None:
            return

        check_fn = getattr(mod, "cmd_overthink_check", None)
        if check_fn is None:
            return

        result = check_fn(trace)
        if not isinstance(result, dict):
            return

        if sid:
            _LAST_CHECK[sid] = time.time()
            # Prune stale entries
            if len(_LAST_CHECK) > 100:
                oldest = sorted(_LAST_CHECK.items(), key=lambda kv: kv[1])
                for k, _ in oldest[:20]:
                    _LAST_CHECK.pop(k, None)

        overthinking = result.get("overthinking_detected", False)
        reversals = result.get("reversals_after_commitment", 0)

        # Also run certainty probe (arXiv:2509.07820)
        certainty_decision = ""
        certainty_score = 0.0
        try:
            probe_fn = getattr(mod, "cmd_certainty_probe", None)
            if probe_fn is not None:
                probe_result = probe_fn(trace)
                if isinstance(probe_result, dict):
                    certainty_decision = str(probe_result.get("decision", ""))
                    certainty_score = float(probe_result.get("certainty_score", 0.0))
        except Exception:
            pass

        reversals_i = int(reversals or 0)
        oscillation_count = _count_oscillations(trace)
        fused_score = _fused_overthink_score(reversals_i, oscillation_count, certainty_score)
        overthinking = bool(overthinking) or oscillation_count >= 3 or fused_score >= 0.65

        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "session_id": sid,
            "turn_id": str(turn_id or ""),
            "overthinking_detected": bool(overthinking),
            "reversals": reversals_i,
            "oscillation_count": int(oscillation_count),
            "fused_overthink_score": float(fused_score),
            "has_commitment": bool(result.get("has_commitment", False)),
            "has_new_evidence": bool(result.get("has_new_evidence_after_commitment", False)),
            "recommendation": str(result.get("recommendation", "")),
            # Certainty probe fields
            "certainty_decision": certainty_decision,
            "certainty_score": certainty_score,
            "low_certainty": certainty_decision == "ABSTAIN",
        }

        if overthinking:
            logger.info(
                "overthink-gate: OVERTHINKING detected (session=%s, reversals=%d, oscillation_count=%d, fused_score=%.3f)",
                sid[:16] if sid else "?", reversals_i, oscillation_count, fused_score,
            )

        # Always write cache (even nominal) so wrong-turn-gate can read it
        _atomic_write(_cache() / "overthink-gate.json", payload)

    except Exception as exc:
        logger.debug("overthink-gate: on_post_llm_call suppressed: %s", exc)


def register(ctx: Any) -> None:
    """Register post_llm_call. Fail-open."""
    try:
        if not ctx.get_config("enabled", True):
            return
        ctx.register_hook("post_llm_call", on_post_llm_call)
        logger.debug("overthink-gate: registered post_llm_call hook")
    except Exception as exc:
        logger.warning("overthink-gate: failed to register: %s", exc)
