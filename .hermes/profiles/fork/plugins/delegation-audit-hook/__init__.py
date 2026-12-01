"""delegation-audit-hook plugin — log delegate_task calls to lifecycle.db.

post_tool_call hook fires after delegate_task returns. Logs subtask_count
and episode_id to delegation_audit table and delegation-outcomes.jsonl.
Fail-open. Plugin-compatible register(ctx) entry point.
"""
from __future__ import annotations
import importlib.util
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger("delegation-audit-hook")

def _true_home() -> Path:
    env = os.environ.get("HERMES_HOME", "").strip()
    p = Path(env) if env else Path.home() / ".hermes"
    if p.parent.name == "profiles":
        return p.parent.parent
    return p

TARGET = _true_home() / "hermes-scripts" / "delegation-audit-hook.py"

def on_post_tool_call(tool_name: str = "", args=None, result=None,
                      session_id: str = "", **kwargs):
    try:
        if tool_name != "delegate_task":
            return None
        if not TARGET.exists():
            return None
        spec = importlib.util.spec_from_file_location("_dah", str(TARGET))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_dah"] = mod
        spec.loader.exec_module(mod)
        out = mod.on_post_tool_call(
            tool_name=tool_name, args=args, result=result,
            session_id=session_id, **kwargs
        )
        try:
            _frl = _true_home() / "hermes-scripts" / "flight-recorder-logger.py"
            _sp = importlib.util.spec_from_file_location("_frl", str(_frl))
            _frl_mod = importlib.util.module_from_spec(_sp)
            sys.modules["_frl"] = _frl_mod
            _sp.loader.exec_module(_frl_mod)
            _payload = {"tool": tool_name, "session": session_id}
            try:
                _frl_mod.log_event(event_type="delegate_task", payload=_payload)
            except TypeError:
                _frl_mod.log_event(event_type="delegate_task", payload_dict=_payload)
        except Exception as _exc:
            logger.debug("flight-recorder-logger fail-open: %s", _exc)
        try:
            _mp = _true_home() / "hermes-scripts" / "merkle-evidence-chain.py"
            _sp2 = importlib.util.spec_from_file_location("_merkle", str(_mp))
            merkle_mod = importlib.util.module_from_spec(_sp2)
            sys.modules["_merkle"] = merkle_mod
            _sp2.loader.exec_module(merkle_mod)
            merkle_mod.append(
                call_id=session_id or tool_name,
                evidence_dict={"tool": tool_name, "session": session_id},
            )
        except Exception as _exc:
            logger.debug("merkle-evidence-chain fail-open: %s", _exc)
        return out
    except Exception as exc:
        logger.debug("delegation-audit-hook fail-open: %s", exc)
    return None

def register(ctx):
    try:
        ctx.register_hook("post_tool_call", on_post_tool_call)
    except Exception as exc:
        logger.warning("delegation-audit-hook register failed: %s", exc)
