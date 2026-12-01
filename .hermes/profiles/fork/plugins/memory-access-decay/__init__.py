"""memory-access-decay — surface memory-decay-report.json at session end.

Fail-open. Observation-only; does not write lifecycle.db.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger("memory-access-decay")

_REPORT = Path(
    "/var/home/rainbow/.hermes/profiles/fork/cache/memory-decay-report.json"
)


def on_session_finalize(**_kwargs):
    try:
        if not _REPORT.is_file():
            return None
        data = json.loads(_REPORT.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        n_cand = len(data.get("decay_candidates") or [])
        n_low = len(data.get("low_retention_scores") or {})
        logger.info(
            "memory-access-decay: decay_candidates=%s low_retention_scores=%s",
            n_cand,
            n_low,
        )
    except Exception as exc:
        logger.debug("memory-access-decay fail-open: %s", exc)
    return None


def register(ctx):
    try:
        if not ctx.get_config("enabled", True):
            return
        ctx.register_hook("on_session_finalize", on_session_finalize)
    except Exception as exc:
        logger.debug("memory-access-decay register fail-open: %s", exc)
