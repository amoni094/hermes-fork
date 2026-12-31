"""wrong-turn-gate — pre_llm_call plugin that injects a spinning/wrong-turn
advisory into the LLM context when cache/wrong-turn-advisor.json reports
an elevated advisory level.

Closes the loop:
  wrong-turn-advisor.py (cron, every 5m) → cache/wrong-turn-advisor.json
  → this plugin (pre_llm_call) → injects hint into user message → LLM adjusts

Advisory levels and hints:
  watch  → mild hint: "Consider narrowing tool use."
  warn   → medium hint with remedy from advisory
  alarm  → strong hint: "[SPINNING ALARM] <remedy>"

ISS_GAIN = 0.25 (Sontag small-gain; fail-open).
Stdlib only. Never raises into host.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from datetime import UTC

logger = logging.getLogger("wrong-turn-gate")

ISS_GAIN = 0.25
EPS_DP = 0.0

# Advisory freshness: ignore advisories older than this many seconds (10 minutes)
ADVISORY_MAX_AGE_SECS = 600

# Advisory levels that trigger injection
ADVISORY_INJECT_LEVELS = frozenset({"warn", "alarm"})
ADVISORY_WATCH_LEVEL   = "watch"

# Max hint chars to avoid bloating context
HINT_MAX = 200

# Per-session: don't inject more than once per turn to avoid alert fatigue
# Keyed by session_id; value = last injection timestamp
_LAST_INJECT: dict[str, float] = {}
_INJECT_COOLDOWN_SECS = 300  # 5 minutes cooldown per session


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


def _advisory_path() -> Path:
    return _profile_root() / "cache" / "wrong-turn-advisor.json"


def _sprt_alarm_path() -> Path:
    """Secondary SPRT signal from loop-wald-sprt.py (cron, every 3m)."""
    return _profile_root() / "cache" / "loop-wald-sprt-alarm.json"


def _overthink_path() -> Path:
    """Overthinking signal from overthink-gate.py (post_llm_call)."""
    return _profile_root() / "cache" / "overthink-gate.json"


def _pmi_path() -> Path:
    """PMI proxy signal from wrong-turn-pmi-monitor.py (cron)."""
    return _profile_root() / "cache" / "wrong-turn-pmi.json"


def _kl_path() -> Path:
    """On-track KL divergence signal from ontrack-kl-detector.py (cron)."""
    return _profile_root() / "cache" / "ontrack-kl-alarm.json"


def _restart_path() -> Path:
    """Snell optimal stopping signal from reasoning-restart-stop.py (cron)."""
    return _profile_root() / "cache" / "reasoning-restart-stop.json"


def _prm_alarm_path() -> Path:
    """PRM alarm signal from prm-gate (per tool call)."""
    return _profile_root() / "cache" / "prm-gate-alarm.json"


def _load_advisory() -> dict:
    """Load the advisory JSON, merging in SPRT alarm signal if present. Returns empty dict on any failure."""
    try:
        path = _advisory_path()
        if not path.is_file():
            advisory = {}
        else:
            raw = path.read_text(encoding="utf-8", errors="replace")
            obj = json.loads(raw)
            advisory = obj if isinstance(obj, dict) else {}

        # Merge SPRT alarm if available and fresh
        try:
            sprt_path = _sprt_alarm_path()
            if sprt_path.is_file():
                sprt = json.loads(sprt_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(sprt, dict) and sprt.get("decision") == "ABANDON":
                    # SPRT declares spinning — upgrade advisory level
                    if advisory.get("advisory") not in ("alarm", "warn"):
                        advisory["advisory"] = "warn"
                        advisory["remedy"] = advisory.get("remedy") or (
                            "[SPRT] Wald test detected unproductive tool sequence (LLR→B). "
                            "Change approach or answer from current evidence."
                        )
                        advisory.setdefault("spinning_score", 0.35)
                    # Even if already alarm, record sprt signal
                    advisory["sprt_decision"] = "ABANDON"
                    advisory["sprt_llr"] = sprt.get("llr", 0.0)
        except Exception:
            pass

                # Merge overthinking alarm if available and from this session
        try:
            ot_path = _overthink_path()
            if ot_path.is_file():
                ot = json.loads(ot_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(ot, dict):
                    ot_triggered = ot.get("overthinking_detected") or ot.get("low_certainty")
                    if ot_triggered:
                        # Overthinking or low-certainty detected — inject verification hint
                        if advisory.get("advisory") not in ("alarm",):
                            advisory["advisory"] = advisory.get("advisory") or "warn"
                        advisory["overthinking"] = bool(ot.get("overthinking_detected"))
                        advisory["low_certainty"] = bool(ot.get("low_certainty"))
                        advisory["overthink_reversals"] = ot.get("reversals", 0)
                        # Build note from available signals
                        notes = []
                        if ot.get("overthinking_detected"):
                            notes.append(f"[OVERTHINKING] {ot.get('recommendation', 'Answer was revised without new evidence. Verify before accepting.')}")
                        if ot.get("low_certainty"):
                            notes.append(f"[LOW-CERTAINTY] certainty_score={ot.get('certainty_score', 0.0):.2f} — trace reached budget without commitment. Abstain or escalate.")
                        ot_note = " ".join(notes) + " "
                        existing_remedy = advisory.get("remedy", "")
                        if ot_note not in existing_remedy:
                            advisory["remedy"] = ot_note + existing_remedy
        except Exception:
            pass

        # Merge PMI proxy alarm (wrong-turn-pmi-monitor.py)
        try:
            pmi_p = _pmi_path()
            if pmi_p.is_file():
                pmi = json.loads(pmi_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pmi, dict) and pmi.get("pmi_alarm"):
                    if advisory.get("advisory") not in ("alarm", "warn"):
                        advisory["advisory"] = "warn"
                    score = pmi.get("pmi_proxy_score", 0.0)
                    pmi_note = f"[INFO-LOSS pmi={score:.2f}] Steps destroying information (null results/redundant). "
                    advisory["remedy"] = pmi_note + advisory.get("remedy", "")
                    advisory["pmi_alarm"] = True
                    advisory.setdefault("spinning_score", score)
        except Exception:
            pass

        # Merge on-track KL divergence alarm (ontrack-kl-detector.py)
        try:
            kl_p = _kl_path()
            if kl_p.is_file():
                kl = json.loads(kl_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(kl, dict) and kl.get("status") == "alarm":
                    if advisory.get("advisory") not in ("alarm",):
                        advisory["advisory"] = "warn"
                    kl_val = kl.get("kl_nats", 0.0)
                    kl_note = f"[OFF-TRACK KL={kl_val:.2f}nats] Tool distribution diverges from productive sessions. "
                    advisory["remedy"] = kl_note + advisory.get("remedy", "")
                    advisory["kl_alarm"] = True
        except Exception:
            pass

        # Merge PRM alarm signal (prm-gate plugin)
        try:
            prm_p = _prm_alarm_path()
            if prm_p.is_file():
                prm_d = json.loads(prm_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(prm_d, dict) and prm_d.get("alarm"):
                    if advisory.get("advisory") not in ("alarm",):
                        advisory["advisory"] = "warn"
                    mean_prm = prm_d.get("mean_prm", 0.0)
                    prm_note = f"[PRM-ALARM mean={mean_prm:.2f}] Step reward below threshold. "
                    advisory["remedy"] = prm_note + advisory.get("remedy", "")
                    advisory["prm_alarm"] = True
        except Exception:
            pass

        # Merge Snell optimal stopping signal (reasoning-restart-stop.py)
        try:
            rs_p = _restart_path()
            if rs_p.is_file():
                rs = json.loads(rs_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(rs, dict) and rs.get("decision") in ("RESTART", "MONITOR"):
                    decision = rs.get("decision")
                    snell = rs.get("snell_score", 0.0)
                    if decision == "RESTART":
                        advisory["advisory"] = "alarm"
                        rs_note = f"[SNELL-RESTART score={snell:.2f}] Optimal stopping boundary reached; continuing is counterproductive. "
                    else:
                        if advisory.get("advisory") not in ("alarm",):
                            advisory["advisory"] = "warn"
                        rs_note = f"[SNELL-MONITOR score={snell:.2f}] Approaching stopping boundary. "
                    advisory["remedy"] = rs_note + advisory.get("remedy", "")
                    advisory["snell_alarm"] = True
                    advisory["snell_score"] = snell
        except Exception:
            pass

        return advisory
    except Exception as exc:
        logger.debug("wrong-turn-gate: advisory load failed: %s", exc)
        return {}


def _is_fresh(advisory: dict) -> bool:
    """True if the advisory was written recently enough to be relevant."""
    ts_str = advisory.get("ts", "")
    if not ts_str:
        return False
    try:
        from datetime import datetime, timezone, timedelta
        ts = datetime.fromisoformat(str(ts_str))
        age = (datetime.now(UTC) - ts).total_seconds()
        return age <= ADVISORY_MAX_AGE_SECS
    except Exception:
        return False


def _build_hint(advisory: dict) -> str:
    level = str(advisory.get("advisory", "nominal")).lower()
    remedy = str(advisory.get("remedy", "")).strip()
    score = advisory.get("spinning_score", 0.0)
    cycle = advisory.get("cycle_period")

    if level == "alarm":
        prefix = "[SPINNING ALARM]"
        if remedy:
            hint = f"{prefix} {remedy}"
        elif cycle:
            hint = f"{prefix} Circular tool pattern (period {cycle}). Restart approach."
        else:
            hint = f"{prefix} Spinning detected. Answer from current evidence."
    elif level == "warn":
        prefix = "[WRONG TURN WARNING]"
        if remedy:
            hint = f"{prefix} {remedy}"
        else:
            hint = f"{prefix} Repeated tool pattern (score {score:.2f}). Narrow scope."
    elif level == "watch":
        hint = "[Note] Mild tool repetition. Prefer fewer probes."
    else:
        return ""

    return hint[:HINT_MAX]


def _in_cooldown(session_id: str) -> bool:
    last = _LAST_INJECT.get(session_id, 0.0)
    return (time.time() - last) < _INJECT_COOLDOWN_SECS


def _record_inject(session_id: str) -> None:
    _LAST_INJECT[session_id] = time.time()
    # Prune stale entries (keep at most 100 sessions)
    if len(_LAST_INJECT) > 100:
        oldest = sorted(_LAST_INJECT.items(), key=lambda kv: kv[1])
        for k, _ in oldest[:20]:
            _LAST_INJECT.pop(k, None)


def on_pre_llm_call(
    *,
    session_id: str = "",
    is_first_turn: bool = False,
    agent: Any = None,
    **_kwargs: Any,
) -> dict | None:
    """Inject a wrong-turn hint if the advisory is elevated. Fail-open."""
    try:
        sid = str(session_id or "")

        # Skip if in cooldown (avoid alert fatigue)
        if sid and _in_cooldown(sid):
            return None

        advisory = _load_advisory()
        if not advisory:
            return None

        # Check if advisory is for this session (or any session if no session_id)
        adv_session = str(advisory.get("session_id", ""))
        if sid and adv_session and adv_session != sid:
            # Advisory is for a different session — only inject if alarm level
            level = str(advisory.get("advisory", "nominal")).lower()
            if level != "alarm":
                return None

        # Check freshness
        if not _is_fresh(advisory):
            return None

        # Check advisory level
        level = str(advisory.get("advisory", "nominal")).lower()
        if level not in ADVISORY_INJECT_LEVELS and level != ADVISORY_WATCH_LEVEL:
            return None

        # Only inject warn/alarm (watch is too noisy)
        if level not in ADVISORY_INJECT_LEVELS:
            return None

        hint = _build_hint(advisory)
        if not hint:
            return None

        if sid:
            _record_inject(sid)

        logger.info(
            "wrong-turn-gate: injecting %s hint (score=%.2f, session=%s)",
            level, advisory.get("spinning_score", 0.0), sid[:16] if sid else "?",
        )
        return {"context": hint}

    except Exception as exc:
        logger.debug("wrong-turn-gate: on_pre_llm_call suppressed: %s", exc)
        return None


def register(ctx: Any) -> None:
    """Register pre_llm_call. Fail-open."""
    try:
        if not ctx.get_config("enabled", True):
            logger.info("wrong-turn-gate: disabled via config; not registering")
            return
        ctx.register_hook("pre_llm_call", on_pre_llm_call)
        logger.debug("wrong-turn-gate: registered pre_llm_call hook")
    except Exception as exc:
        logger.warning("wrong-turn-gate: failed to register: %s", exc)
