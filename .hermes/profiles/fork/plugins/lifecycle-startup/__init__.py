"""lifecycle-startup — populate episode DAG edges on session start.

Fail-open. Calls lifecycle-db-extender.populate_edges_from_live.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger("lifecycle-startup")

_EXTENDER = Path("/var/home/rainbow/.hermes/hermes-scripts/lifecycle-db-extender.py")
_LIVE_DIR = Path(
    "/var/home/rainbow/.hermes/profiles/fork/cache/delegation/live"
)


def on_session_start(**_kwargs):
    try:
        if not _EXTENDER.exists():
            return None
        spec = importlib.util.spec_from_file_location("_lde", str(_EXTENDER))
        if spec is None or spec.loader is None:
            return None
        lde_mod = importlib.util.module_from_spec(spec)
        sys.modules["_lde"] = lde_mod
        spec.loader.exec_module(lde_mod)
        db_path = getattr(lde_mod, "LIFECYCLE_DB", None)
        lde_mod.populate_edges_from_live(db_path=db_path, live_dir=str(_LIVE_DIR))
    except Exception as exc:
        logger.debug("lifecycle-startup fail-open: %s", exc)
    return None


def register(ctx):
    try:
        if not ctx.get_config("enabled", True):
            return
        ctx.register_hook("on_session_start", on_session_start)
    except Exception as exc:
        logger.debug("lifecycle-startup register fail-open: %s", exc)
