"""reasoning-budget-gate — pre_llm_call complexity budget hint.

Classifies user_message via reasoning-complexity-classifier.py (classify)
and injects reasoning guidance per complexity level:
  L0/L1 → "stop-thinking" cap (Gema et al. arXiv:2507.14417: extra tokens hurt
            simple tasks; 3.16%/1k accuracy DROP on o1-mini)
  L2/L3 → budget hint + F-CoT fact-extraction prefix (DFKI arXiv:2511.22176:
            dump <info> facts first, CoT only over that block; 2-3x fewer tokens)

Fail-open (never raises into host). Stdlib only.

pre_llm_call fires on every LLM call in a turn: classify only on
is_first_turn=True or when session+turn fingerprint changes. Cache by
session_id + user_message_hash.

ISS_GAIN = 0.3 (Sontag small-gain; must stay <= 0.5).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("reasoning-budget-gate")

ISS_GAIN = 0.3
EPS_DP = 0.0

HINT_MAX = 200          # raised from 50: F-CoT prefix needs more room
CLASSIFY_TIMEOUT_CAP = 2.0
MAX_TASK_CHARS = 4000

# L0/L1: inverse-scaling stop hint (Gema et al. arXiv:2507.14417)
# Adding thinking tokens to simple tasks causes accuracy drops of ~3.16%/1k tokens.
_STOP_HINT = (
    "This is a simple task. Answer directly without extended reasoning "
    "— extra thinking degrades accuracy on straightforward questions."
)

# L2/L3: F-CoT fact-extraction prefix (DFKI/TU Darmstadt arXiv:2511.22176)
# Extract structured facts first, then reason only over that block; 2-3x fewer tokens.
_FCOT_PREFIX = (
    "Before reasoning, list key facts as: <info>fact1</info><info>fact2</info>... "
    "then reason only over those facts."
)

# Tool-call turns: FR-CoT hard cap (arXiv:2604.02155). d=16 tokens, 2-phase protocol.
_TOOL_COT_HINT = (
    "For this tool call: keep reasoning to 16 tokens max (d=16 optimum, "
    "arXiv:2604.02155). Format: 'Function: [name] / Key args: [k=v]' then call."
)

_TOOL_PHRASES = ("tool_call", "function_call", "call the", "use the")
_TOOL_WORDS = (
    "search", "read", "write", "fetch", "execute", "run", "create", "update", "list",
)

_TIMEOUT = CLASSIFY_TIMEOUT_CAP
_CACHE: dict[str, dict[str, Any]] = {}
_LAST_FP: dict[str, str] = {}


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


def _classifier_script() -> Path | None:
    root = _hermes_root()
    prof = _profile_root()
    for p in (
        root / "hermes-scripts" / "reasoning-complexity-classifier.py",
        prof / "scripts" / "reasoning-complexity-classifier.py",
        root / "scripts" / "reasoning-complexity-classifier.py",
    ):
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _log_path() -> Path:
    return _profile_root() / "cache" / "reasoning-budget-gate.jsonl"


def _append_jsonl(rec: dict[str, Any]) -> None:
    """POSIX O_APPEND of a short line is atomic (< PIPE_BUF)."""
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def _msg_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _norm_level(val: Any) -> str:
    s = str(val or "").strip().upper()
    if s in {"0", "L0"}:
        return "L0"
    if s in {"1", "L1"}:
        return "L1"
    if s in {"2", "L2"}:
        return "L2"
    if s in {"3", "L3"}:
        return "L3"
    return ""


def _is_tool_call_turn(user_message: str, kwargs: dict) -> bool:
    """True if this turn is a tool-call turn. Fail-open (False on any exception)."""
    try:
        tools = kwargs.get("tools") if isinstance(kwargs, dict) else None
        if tools is not None and len(tools) > 0:
            return True
        text = str(user_message or "").lower()
        has_phrase = any(p in text for p in _TOOL_PHRASES)
        has_word = any(w in text for w in _TOOL_WORDS)
        return bool(has_phrase and has_word)
    except Exception:
        return False


def _check_truncation(response_text, max_tokens) -> bool:
    """Natural-stop truncation oracle (arXiv:2605.07686).

    |y| < 0.95b => completed chain (PPV=99.0%). True means truncation suspected.
    Logging note only — never a gate action.
    """
    try:
        return len(response_text) >= 0.95 * max_tokens
    except Exception:
        return False


def _truncation_suspected(kwargs: dict) -> bool:
    """Check current and previous-turn response lengths against 0.95 * max_tokens."""
    try:
        if not isinstance(kwargs, dict):
            return False
        resp = kwargs.get("response_text")
        if resp is None:
            resp = kwargs.get("text")
        max_tok = kwargs.get("max_tokens")
        if resp is not None and max_tok is not None and _check_truncation(resp, max_tok):
            return True
        prev_resp = kwargs.get("prev_response_text")
        prev_max = kwargs.get("prev_max_tokens")
        if prev_resp is not None and prev_max is not None:
            return _check_truncation(prev_resp, prev_max)
        return False
    except Exception:
        return False


def _build_hint(level: str, budget: Any, strategy: Any) -> str:
    """Build injection hint per level.

    L0/L1: stop-thinking note (Gema inverse scaling).
    L2/L3: budget token count + F-CoT fact-extraction prefix (DFKI arXiv:2511.22176).
    """
    if level in {"L0", "L1"}:
        return _STOP_HINT[:HINT_MAX]
    # L2/L3
    try:
        b = int(budget)
    except (TypeError, ValueError):
        b = 1200 if level == "L2" else 3000
    strat = str(strategy or ("reflect" if level == "L2" else "deliberate")).strip()
    core = f"[{level} {b}tok {strat}] {_FCOT_PREFIX}"
    return core[:HINT_MAX]


def _parse_json(stdout: str) -> dict[str, Any] | None:
    s = (stdout or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        start, end = s.find("{"), s.rfind("}")
        if start >= 0 and end > start:
            obj = json.loads(s[start : end + 1])
            return obj if isinstance(obj, dict) else None
    return None


def _run_classifier(task: str) -> dict[str, Any] | None:
    script = _classifier_script()
    if script is None:
        return None
    clipped = task if len(task) <= MAX_TASK_CHARS else task[:MAX_TASK_CHARS]
    timeout = min(CLASSIFY_TIMEOUT_CAP, max(0.1, float(_TIMEOUT)))
    proc = subprocess.run(
        [sys.executable, str(script), "classify", "--task", clipped],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return _parse_json(proc.stdout)


def _should_classify(session_id: str, is_first_turn: bool, turn_id: str, msg_hash: str) -> bool:
    fp = turn_id if turn_id else msg_hash
    last = _LAST_FP.get(session_id)
    if last == fp:
        return False
    if is_first_turn:
        return True
    # Later turns: classify only when turn_id (or message) changed.
    return bool(fp) and fp != last


def on_pre_llm_call(
    user_message: str = "",
    session_id: str = "",
    is_first_turn: bool = False,
    model: str = "",
    **kwargs: Any,
) -> dict:
    """Inject a <=50-char L2/L3 reasoning-budget hint. Fail-open."""
    try:
        if not isinstance(user_message, str):
            user_message = str(user_message or "")
        text = user_message.strip()
        if not text:
            return {}
        sid = str(session_id or "")
        turn_id = str(kwargs.get("turn_id") or "")
        h = _msg_hash(text)
        if not _should_classify(sid, bool(is_first_turn), turn_id, h):
            return {}

        cache_key = f"{sid}:{h}"
        cached = cache_key in _CACHE
        result: dict[str, Any] | None
        if cached:
            result = _CACHE[cache_key]
        else:
            result = _run_classifier(text)
            if result is None:
                if sid:
                    _LAST_FP[sid] = turn_id if turn_id else h
                _append_jsonl({
                    "ts": time.time(),
                    "session_id": sid,
                    "turn_id": turn_id,
                    "msg_hash": h,
                    "level": "",
                    "injected": False,
                    "cached": False,
                    "error": "classify_failed",
                })
                return {}
            _CACHE[cache_key] = result

        fp = turn_id if turn_id else h
        if sid:
            _LAST_FP[sid] = fp

        level = _norm_level(result.get("level"))
        budget = result.get("budget_tokens")
        strategy = result.get("strategy")
        inject = level in {"L0", "L1", "L2", "L3"}  # all levels now get hints
        hint = _build_hint(level, budget, strategy) if inject else ""
        tool_call_turn = _is_tool_call_turn(text, kwargs)
        if tool_call_turn:
            hint = _TOOL_COT_HINT
            inject = True
        rec: dict[str, Any] = {
            "ts": time.time(),
            "session_id": sid,
            "turn_id": turn_id,
            "msg_hash": h,
            "level": level,
            "budget_tokens": budget,
            "strategy": strategy,
            "injected": inject,
            "hint": hint,
            "cached": cached,
            "model": str(model or ""),
            "iss_gain": ISS_GAIN,
            "error": None,
            "tool_call_turn": tool_call_turn,
        }
        # Natural-stop truncation oracle (arXiv:2605.07686) — log only, not a gate.
        if _truncation_suspected(kwargs):
            rec["truncation_suspected"] = True
        _append_jsonl(rec)
        if not inject:
            return {}
        return {"context": hint}
    except subprocess.TimeoutExpired:
        try:
            sid = str(session_id or "")
            turn_id = str(kwargs.get("turn_id") or "")
            if sid:
                _LAST_FP[sid] = turn_id or _msg_hash(str(user_message or ""))
            _append_jsonl({
                "ts": time.time(),
                "session_id": sid,
                "injected": False,
                "error": "timeout",
            })
        except Exception:
            pass
        return {}
    except Exception as exc:
        logger.debug("reasoning-budget-gate: suppressed: %s", exc)
        return {}


def register(ctx: Any) -> None:
    """Register pre_llm_call. Fail-open on registration error."""
    try:
        global _TIMEOUT
        if not ctx.get_config("enabled", True):
            logger.info("reasoning-budget-gate: disabled via config; not registering")
            return
        try:
            _TIMEOUT = min(
                CLASSIFY_TIMEOUT_CAP,
                max(0.1, float(ctx.get_config("timeout_seconds", CLASSIFY_TIMEOUT_CAP) or CLASSIFY_TIMEOUT_CAP)),
            )
        except Exception:
            _TIMEOUT = CLASSIFY_TIMEOUT_CAP
        ctx.register_hook("pre_llm_call", on_pre_llm_call)
        logger.debug("reasoning-budget-gate: registered pre_llm_call hook")
    except Exception as exc:
        logger.warning("reasoning-budget-gate: failed to register: %s", exc)
