"""Laptop cron governor skip check. Fail-open.

The governor writes ``<profile>/cache/governor-suppressed.json``. The scheduler
calls :func:`suppression_reason` before executing a job. Missing, unreadable,
malformed, or stale (>20 minutes) files never skip a job.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MAX_AGE_SECONDS = 20 * 60
SUPPRESSED_NAME = "governor-suppressed.json"


def suppressed_path(home: Path) -> Path:
    return Path(home) / "cache" / SUPPRESSED_NAME


def suppression_reason(
    job_id: str,
    *,
    home: Path,
    now: Optional[float] = None,
    max_age: float = MAX_AGE_SECONDS,
) -> Optional[str]:
    """Return a skip reason if *job_id* is currently suppressed, else None.

    Fail-open on every error path. Never raises.
    """
    try:
        jid = str(job_id or "").strip()
        if not jid:
            return None
        path = suppressed_path(home)
        if not path.is_file():
            return None
        stamp = time.time() if now is None else float(now)
        try:
            age = stamp - path.stat().st_mtime
        except OSError:
            return None
        if age > max_age:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError, TypeError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        ids: set[str] = set()
        suppressed = data.get("suppressed")
        if isinstance(suppressed, list):
            ids.update(x for x in suppressed if isinstance(x, str) and x)
        elif isinstance(suppressed, dict):
            ids.update(str(k) for k in suppressed if k)
        reasons = data.get("reasons")
        if isinstance(reasons, dict):
            ids.update(str(k) for k in reasons if k)
        if jid not in ids:
            return None
        if isinstance(reasons, dict):
            raw = reasons.get(jid)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return "governor_suppressed"
    except Exception:
        logger.debug("governor-suppressed.json check failed (fail-open)", exc_info=True)
        return None
