#!/usr/bin/env python3
"""Harel statechart for a single Hermes agent turn.

Theory: Harel (1987) Statecharts — hierarchy (OR + AND), deep history (H*),
and broadcast events. Applied to one agent turn: exclusive phases under
ACTIVE, concurrent MEMORY_RECALL || SKILL_LOAD under RETRIEVAL, and a deep
history connector so a soft interrupt can resume the last ACTIVE leaf.

Usage:
  python3 turn_state_machine.py --self-test
  python3 turn_state_machine.py --demo
  python3 turn_state_machine.py --audit
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone, UTC
from enum import Enum
from pathlib import Path
from typing import Any

# Profile-awareness boilerplate (hermes-fork-script-development)
def _get_hermes_root() -> Path:  # health: allow HX001 -- script lives outside the profile by design
    base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))  # health: allow HX001 -- must resolve at call time
    profile = os.environ.get("HERMES_PROFILE", "")
    return (
        (base / "profiles" / profile)
        if profile and "profiles" not in str(base)
        else base
    )


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("turn-state-machine")

REGISTRY_ENV = "HERMES_TURN_STATE_REGISTRY"

AND_REGIONS: dict[str, tuple[str, ...]] = {
    "RETRIEVAL": ("MEMORY_RECALL", "SKILL_LOAD"),
}
REGION_DONE = "DONE"
REGION_RUNNING = "RUNNING"

ACTIVE_LEAVES = frozenset(
    {
        "PARSING",
        "SKILL_ROUTING",
        "TOOL_FILTER",
        "RETRIEVAL",
        "PROMPT_ASSEMBLY",
        "MODEL_CALL",
        "RESPONSE_PARSE",
        "TOOL_QUEUED",
        "TOOL_RUNNING",
        "TOOL_RESULT_PARSE",
        "RESPONSE_FORMAT",
        "EMIT",
    }
)
TERMINAL_LEAVES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT"})
INTAKE_LEAVES = frozenset({"PARSING", "SKILL_ROUTING", "TOOL_FILTER"})
INFERENCE_LEAVES = frozenset({"PROMPT_ASSEMBLY", "MODEL_CALL", "RESPONSE_PARSE"})
TOOL_LEAVES = frozenset({"TOOL_QUEUED", "TOOL_RUNNING", "TOOL_RESULT_PARSE"})
OUTPUT_LEAVES = frozenset({"RESPONSE_FORMAT", "EMIT"})


class Event(str, Enum):
    PARSING_DONE = "PARSING_DONE"
    ROUTING_DONE = "ROUTING_DONE"
    FILTER_DONE = "FILTER_DONE"
    INTAKE_COMPLETE = "INTAKE_COMPLETE"
    MEMORY_RECALL_DONE = "MEMORY_RECALL_DONE"
    SKILL_LOAD_DONE = "SKILL_LOAD_DONE"
    RETRIEVAL_DONE = "RETRIEVAL_DONE"
    PROMPT_ASSEMBLED = "PROMPT_ASSEMBLED"
    MODEL_RESPONDED = "MODEL_RESPONDED"
    RESPONSE_PARSED = "RESPONSE_PARSED"
    INFERENCE_COMPLETE = "INFERENCE_COMPLETE"
    TOOL_QUEUED_EVENT = "TOOL_QUEUED_EVENT"
    TOOL_STARTED = "TOOL_STARTED"
    TOOL_FINISHED = "TOOL_FINISHED"
    MORE_TOOLS = "MORE_TOOLS"
    ALL_TOOLS_DONE = "ALL_TOOLS_DONE"
    RESPONSE_FORMATTED = "RESPONSE_FORMATTED"
    EMITTED = "EMITTED"
    ERROR = "ERROR"
    CANCEL = "CANCEL"
    TIMEOUT_EVENT = "TIMEOUT_EVENT"


# (state, event) → (next_state, side_effects)
# RETRIEVAL region events and TERMINAL-bound events are handled in transition().
TRANSITION_TABLE: dict[tuple[str, str], tuple[str, list[str]]] = {
    ("PARSING", Event.PARSING_DONE.value): ("SKILL_ROUTING", ["advance intake"]),
    ("SKILL_ROUTING", Event.ROUTING_DONE.value): ("TOOL_FILTER", ["advance intake"]),
    ("TOOL_FILTER", Event.FILTER_DONE.value): ("TOOL_FILTER", ["intake filter complete"]),
    ("TOOL_FILTER", Event.INTAKE_COMPLETE.value): (
        "RETRIEVAL",
        ["enter AND-state RETRIEVAL", "start MEMORY_RECALL", "start SKILL_LOAD"],
    ),
    ("RETRIEVAL", Event.RETRIEVAL_DONE.value): (
        "PROMPT_ASSEMBLY",
        ["AND-state sync", "broadcast RETRIEVAL_DONE"],
    ),
    ("PROMPT_ASSEMBLY", Event.PROMPT_ASSEMBLED.value): ("MODEL_CALL", ["prompt ready"]),
    ("MODEL_CALL", Event.MODEL_RESPONDED.value): ("RESPONSE_PARSE", ["model returned"]),
    ("RESPONSE_PARSE", Event.RESPONSE_PARSED.value): (
        "RESPONSE_PARSE",
        ["response tokens parsed"],
    ),
    ("RESPONSE_PARSE", Event.INFERENCE_COMPLETE.value): (
        "RESPONSE_FORMAT",
        ["no tools; enter OUTPUT"],
    ),
    ("RESPONSE_PARSE", Event.TOOL_QUEUED_EVENT.value): (
        "TOOL_QUEUED",
        ["enter TOOL_DISPATCH"],
    ),
    ("TOOL_QUEUED", Event.TOOL_STARTED.value): ("TOOL_RUNNING", ["tool process start"]),
    ("TOOL_RUNNING", Event.TOOL_FINISHED.value): (
        "TOOL_RESULT_PARSE",
        ["tool returned"],
    ),
    ("TOOL_RESULT_PARSE", Event.MORE_TOOLS.value): (
        "TOOL_QUEUED",
        ["TOOL_DISPATCH self-loop", "increment tool_iterations"],
    ),
    ("TOOL_RESULT_PARSE", Event.ALL_TOOLS_DONE.value): (
        "PROMPT_ASSEMBLY",
        ["re-enter INFERENCE"],
    ),
    ("TOOL_QUEUED", Event.ALL_TOOLS_DONE.value): (
        "PROMPT_ASSEMBLY",
        ["re-enter INFERENCE"],
    ),
    ("RESPONSE_FORMAT", Event.RESPONSE_FORMATTED.value): ("EMIT", ["format ready"]),
    ("EMIT", Event.EMITTED.value): (
        "COMPLETED",
        ["write history connector", "enter TERMINAL"],
    ),
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def registry_path() -> Path:
    override = os.environ.get(REGISTRY_ENV, "").strip()
    if override:
        return Path(override)
    base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))  # health: allow HX001 -- registry path resolved at call time
    profile = os.environ.get("HERMES_PROFILE", "")
    root = (
        (base / "profiles" / profile)
        if profile and "profiles" not in str(base)
        else base
    )
    return root / "cache" / "turn-state-registry.json"


def _atomic_write_json(dest: Path, data: Any) -> None:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / (dest.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, dest)


def _superstate_of(leaf: str) -> str:
    return "TERMINAL" if leaf in TERMINAL_LEAVES else "ACTIVE"


def _normalize_event(event: str | Event) -> str:
    if isinstance(event, Event):
        return event.value
    return str(event)


@dataclass
class TurnStateMachine:
    turn_id: str
    max_tool_iterations: int = 50
    state: str = "PARSING"
    superstate: str = "ACTIVE"
    region_states: dict[str, str] = field(default_factory=dict)
    history: str | None = None
    history_regions: dict[str, str] = field(default_factory=dict)
    tool_iterations: int = 0
    transitions: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.superstate = _superstate_of(self.state)
        if self.state == "RETRIEVAL" and not self.region_states:
            self._reset_retrieval_regions()

    def _reset_retrieval_regions(self) -> None:
        self.region_states = {name: REGION_RUNNING for name in AND_REGIONS["RETRIEVAL"]}

    def _snapshot_history(self) -> None:
        if self.state in ACTIVE_LEAVES:
            self.history = self.state
            self.history_regions = dict(self.region_states)

    def _log(
        self,
        event: str,
        from_state: str,
        to_state: str,
        side_effects: list[str],
        taken: bool,
    ) -> None:
        rec = {
            "ts": _now_iso(),
            "turn_id": self.turn_id,
            "event": event,
            "from": from_state,
            "to": to_state,
            "side_effects": list(side_effects),
            "taken": taken,
            "superstate": self.superstate,
            "region_states": dict(self.region_states),
            "tool_iterations": self.tool_iterations,
        }
        self.transitions.append(rec)
        logger.debug(
            "turn=%s %s --%s--> %s taken=%s effects=%s",
            self.turn_id,
            from_state,
            event,
            to_state,
            taken,
            side_effects,
        )

    def _enter(self, next_state: str, side_effects: list[str]) -> None:
        if next_state == "RETRIEVAL":
            self._reset_retrieval_regions()
        if next_state in TERMINAL_LEAVES:
            self._snapshot_history()
            if "write history connector" not in side_effects:
                side_effects.append("write history connector")
        self.state = next_state
        self.superstate = _superstate_of(next_state)

    def sync(self) -> bool:
        """True iff every AND-region of the current AND-state is at its sync point."""
        regions = AND_REGIONS.get(self.state)
        if not regions:
            return False
        return all(self.region_states.get(r) == REGION_DONE for r in regions)

    def _apply_terminal_event(self, event: str) -> str | None:
        if event == Event.ERROR.value:
            return "FAILED"
        if event == Event.CANCEL.value:
            return "CANCELLED"
        if event == Event.TIMEOUT_EVENT.value:
            return "TIMEOUT"
        return None

    def transition(self, event: str | Event) -> bool:
        """Apply event. True if a transition was taken.

        Transitions from TERMINAL raise ValueError (absorbing superstate).
        TOOL_DISPATCH self-loop increments tool_iterations and forces ERROR
        once max_tool_iterations is reached.
        """
        event_s = _normalize_event(event)
        from_state = self.state

        if self.superstate == "TERMINAL" or from_state in TERMINAL_LEAVES:
            raise ValueError(
                f"Illegal transition from TERMINAL state {from_state!r} "
                f"on event {event_s!r} (absorbing superstate; use resume_from_history)"
            )

        forced = self._apply_terminal_event(event_s)
        if forced is not None:
            effects = ["write history connector", "enter TERMINAL", f"event {event_s}"]
            self._enter(forced, effects)
            self._log(event_s, from_state, forced, effects, True)
            return True

        # AND-state region completion (broadcast RETRIEVAL_DONE when both done)
        if from_state == "RETRIEVAL" and event_s in (
            Event.MEMORY_RECALL_DONE.value,
            Event.SKILL_LOAD_DONE.value,
        ):
            region = (
                "MEMORY_RECALL"
                if event_s == Event.MEMORY_RECALL_DONE.value
                else "SKILL_LOAD"
            )
            self.region_states[region] = REGION_DONE
            effects = [f"region {region} → DONE"]
            if self.sync():
                effects.append("broadcast RETRIEVAL_DONE")
                self._enter("PROMPT_ASSEMBLY", effects)
                self._log(event_s, from_state, self.state, effects, True)
                # Also record the broadcast event in the audit log.
                self._log(
                    Event.RETRIEVAL_DONE.value,
                    "RETRIEVAL",
                    self.state,
                    ["AND-state sync", "broadcast RETRIEVAL_DONE"],
                    True,
                )
            else:
                self._log(event_s, from_state, from_state, effects, True)
            return True

        key = (from_state, event_s)
        if key not in TRANSITION_TABLE:
            self._log(event_s, from_state, from_state, ["no matching arc"], False)
            return False

        next_state, effects = TRANSITION_TABLE[key]
        effects = list(effects)

        if event_s == Event.RETRIEVAL_DONE.value:
            if not self.sync():
                self._log(
                    event_s,
                    from_state,
                    from_state,
                    ["RETRIEVAL_DONE rejected: regions not synced"],
                    False,
                )
                return False

        if event_s == Event.MORE_TOOLS.value:
            self.tool_iterations += 1
            if self.tool_iterations >= self.max_tool_iterations:
                fail_effects = [
                    "tool_iterations exceeded max_tool_iterations",
                    "force ERROR",
                    "write history connector",
                    "enter TERMINAL",
                ]
                self._enter("FAILED", fail_effects)
                self._log(event_s, from_state, "FAILED", fail_effects, True)
                return True

        self._enter(next_state, effects)
        self._log(event_s, from_state, next_state, effects, True)
        return True

    def resume_from_history(self) -> bool:
        """Deep history (H*): re-enter ACTIVE at the last ACTIVE leaf."""
        if self.superstate != "TERMINAL" and self.state not in TERMINAL_LEAVES:
            return False
        if not self.history:
            return False
        from_state = self.state
        target = self.history
        self.state = target
        self.superstate = "ACTIVE"
        if target == "RETRIEVAL":
            self.region_states = dict(self.history_regions) or {
                name: REGION_RUNNING for name in AND_REGIONS["RETRIEVAL"]
            }
        effects = ["deep history H* restore", f"resume {target}"]
        self._log("RESUME_FROM_HISTORY", from_state, target, effects, True)
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "max_tool_iterations": self.max_tool_iterations,
            "state": self.state,
            "superstate": self.superstate,
            "region_states": dict(self.region_states),
            "history": self.history,
            "history_regions": dict(self.history_regions),
            "tool_iterations": self.tool_iterations,
            "transitions": list(self.transitions),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TurnStateMachine:
        try:
            cap = int(d.get("max_tool_iterations") or 50)
            if cap < 1:
                cap = 50
        except (TypeError, ValueError, OverflowError):
            cap = 50
        m = cls(turn_id=str(d.get("turn_id") or ""), max_tool_iterations=cap)
        m.state = str(d.get("state") or "PARSING")
        m.superstate = str(d.get("superstate") or _superstate_of(m.state))
        m.region_states = dict(d.get("region_states") or {})
        hist = d.get("history")
        m.history = str(hist) if hist is not None else None
        m.history_regions = dict(d.get("history_regions") or {})
        try:
            m.tool_iterations = int(d.get("tool_iterations") or 0)
        except (TypeError, ValueError, OverflowError):
            m.tool_iterations = 0
        trans = d.get("transitions") or []
        m.transitions = list(trans) if isinstance(trans, list) else []
        return m


class TurnStateMachineRegistry:
    """Concurrent turns: turn_id → TurnStateMachine, with atomic JSON snapshot."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else registry_path()
        self._machines: dict[str, TurnStateMachine] = {}

    def register(self, turn_id: str) -> TurnStateMachine:
        existing = self._machines.get(turn_id)
        if existing is not None:
            return existing
        machine = TurnStateMachine(turn_id)
        self._machines[turn_id] = machine
        return machine

    def get(self, turn_id: str) -> TurnStateMachine | None:
        return self._machines.get(turn_id)

    def snapshot_all(self) -> dict[str, Any]:
        return {tid: m.to_dict() for tid, m in self._machines.items()}

    def save(self) -> None:
        payload = {
            "saved_at": _now_iso(),
            "turns": self.snapshot_all(),
        }
        _atomic_write_json(self.path, payload)

    def load_from_disk(self) -> None:
        path = self.path
        if not path.exists():
            logger.info("registry missing: %s", path)
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("failed to load registry %s: %s", path, exc)
            return
        turns = raw.get("turns") if isinstance(raw, dict) else None
        if not isinstance(turns, dict):
            logger.error("registry malformed (no turns object): %s", path)
            return
        loaded: dict[str, TurnStateMachine] = {}
        for tid, snap in turns.items():
            if not isinstance(snap, dict):
                continue
            loaded[str(tid)] = TurnStateMachine.from_dict(snap)
        self._machines = loaded


def _walk_happy_path(machine: TurnStateMachine, tool_loops: int = 3) -> None:
    assert machine.transition(Event.PARSING_DONE)
    assert machine.state == "SKILL_ROUTING"
    assert machine.transition(Event.ROUTING_DONE)
    assert machine.state == "TOOL_FILTER"
    assert machine.transition(Event.FILTER_DONE)
    assert machine.state == "TOOL_FILTER"
    assert machine.transition(Event.INTAKE_COMPLETE)
    assert machine.state == "RETRIEVAL"
    assert machine.superstate == "ACTIVE"
    # One region only — must stay in RETRIEVAL
    assert machine.transition(Event.MEMORY_RECALL_DONE)
    assert machine.state == "RETRIEVAL"
    assert machine.region_states["MEMORY_RECALL"] == REGION_DONE
    assert machine.region_states["SKILL_LOAD"] == REGION_RUNNING
    assert not machine.sync()
    assert machine.transition(Event.SKILL_LOAD_DONE)
    assert machine.state == "PROMPT_ASSEMBLY"
    assert machine.sync() is False  # no longer in AND-state
    assert machine.transition(Event.PROMPT_ASSEMBLED)
    assert machine.state == "MODEL_CALL"
    assert machine.transition(Event.MODEL_RESPONDED)
    assert machine.state == "RESPONSE_PARSE"
    assert machine.transition(Event.RESPONSE_PARSED)
    assert machine.transition(Event.TOOL_QUEUED_EVENT)
    assert machine.state == "TOOL_QUEUED"
    for i in range(tool_loops):
        assert machine.transition(Event.TOOL_STARTED)
        assert machine.state == "TOOL_RUNNING"
        assert machine.transition(Event.TOOL_FINISHED)
        assert machine.state == "TOOL_RESULT_PARSE"
        assert machine.transition(Event.MORE_TOOLS)
        assert machine.state == "TOOL_QUEUED"
        assert machine.tool_iterations == i + 1
    assert machine.transition(Event.ALL_TOOLS_DONE)
    assert machine.state == "PROMPT_ASSEMBLY"
    # Re-enter inference then OUTPUT
    assert machine.transition(Event.PROMPT_ASSEMBLED)
    assert machine.transition(Event.MODEL_RESPONDED)
    assert machine.transition(Event.RESPONSE_PARSED)
    assert machine.transition(Event.INFERENCE_COMPLETE)
    assert machine.state == "RESPONSE_FORMAT"
    assert machine.transition(Event.RESPONSE_FORMATTED)
    assert machine.state == "EMIT"
    assert machine.transition(Event.EMITTED)
    assert machine.state == "COMPLETED"
    assert machine.superstate == "TERMINAL"
    assert machine.history == "EMIT"


def self_test() -> int:
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)

    m = TurnStateMachine(turn_id="st-" + uuid.uuid4().hex[:12])
    try:
        _walk_happy_path(m, tool_loops=3)
    except AssertionError as exc:
        failures.append(f"happy path: {exc}")
    check(m.state == "COMPLETED", f"expected COMPLETED, got {m.state}")
    taken = [t for t in m.transitions if t.get("taken")]
    check(len(taken) > 0, "no taken transitions logged")

    # ERROR from INFERENCE → FAILED
    err_m = TurnStateMachine(turn_id="err-" + uuid.uuid4().hex[:12])
    err_m.transition(Event.PARSING_DONE)
    err_m.transition(Event.ROUTING_DONE)
    err_m.transition(Event.INTAKE_COMPLETE)
    err_m.transition(Event.MEMORY_RECALL_DONE)
    err_m.transition(Event.SKILL_LOAD_DONE)
    err_m.transition(Event.PROMPT_ASSEMBLED)  # MODEL_CALL
    check(err_m.state == "MODEL_CALL", f"pre-error state {err_m.state}")
    check(err_m.transition(Event.ERROR) is True, "ERROR transition not taken")
    check(err_m.state == "FAILED", f"ERROR from INFERENCE → {err_m.state}, want FAILED")
    check(err_m.superstate == "TERMINAL", "ERROR did not enter TERMINAL")
    check(err_m.history == "MODEL_CALL", f"history={err_m.history}, want MODEL_CALL")

    # Guard: transition from TERMINAL raises
    raised = False
    try:
        err_m.transition(Event.PARSING_DONE)
    except ValueError:
        raised = True
    check(raised, "TERMINAL transition did not raise ValueError")

    # resume_from_history
    check(err_m.resume_from_history() is True, "resume_from_history failed")
    check(err_m.state == "MODEL_CALL", f"resumed to {err_m.state}, want MODEL_CALL")
    check(err_m.superstate == "ACTIVE", "resume did not restore ACTIVE")

    # AND-state: RETRIEVAL_DONE before both regions complete is rejected
    and_m = TurnStateMachine(turn_id="and-" + uuid.uuid4().hex[:12])
    and_m.transition(Event.PARSING_DONE)
    and_m.transition(Event.ROUTING_DONE)
    and_m.transition(Event.INTAKE_COMPLETE)
    check(and_m.transition(Event.RETRIEVAL_DONE) is False, "premature RETRIEVAL_DONE taken")
    check(and_m.state == "RETRIEVAL", "left RETRIEVAL after one-sided sync")
    and_m.transition(Event.SKILL_LOAD_DONE)
    check(and_m.state == "RETRIEVAL", "one region DONE should stay in RETRIEVAL")
    and_m.transition(Event.MEMORY_RECALL_DONE)
    check(and_m.state == "PROMPT_ASSEMBLY", "both regions DONE did not leave RETRIEVAL")

    # max_tool_iterations guard
    cap = TurnStateMachine(turn_id="cap-" + uuid.uuid4().hex[:12], max_tool_iterations=2)
    for ev in (
        Event.PARSING_DONE,
        Event.ROUTING_DONE,
        Event.INTAKE_COMPLETE,
        Event.MEMORY_RECALL_DONE,
        Event.SKILL_LOAD_DONE,
        Event.PROMPT_ASSEMBLED,
        Event.MODEL_RESPONDED,
        Event.TOOL_QUEUED_EVENT,
        Event.TOOL_STARTED,
        Event.TOOL_FINISHED,
        Event.MORE_TOOLS,  # iter=1
        Event.TOOL_STARTED,
        Event.TOOL_FINISHED,
        Event.MORE_TOOLS,  # iter=2 → force ERROR
    ):
        cap.transition(ev)
    check(cap.state == "FAILED", f"iteration cap → {cap.state}, want FAILED")
    check(cap.tool_iterations >= 2, f"tool_iterations={cap.tool_iterations}")

    # Registry serialize/deserialize round-trip (isolated path)
    scratch = Path(
        os.environ.get(
            "TMPDIR",
            str(Path.home() / ".hermes" / "profiles" / "fork" / "cache" / "scratch"),  # health: allow HX001 -- self-test fallback, never used in production
        )
    )
    scratch.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="turn-state-", suffix=".json", dir=str(scratch))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        reg = TurnStateMachineRegistry(path=tmp_path)
        a = reg.register("t-a")
        b = reg.register("t-b")
        a.transition(Event.PARSING_DONE)
        b.transition(Event.PARSING_DONE)
        b.transition(Event.ROUTING_DONE)
        snap = reg.snapshot_all()
        check("t-a" in snap and "t-b" in snap, "snapshot_all missing turns")
        reg.save()
        check(tmp_path.exists(), "registry file not written")
        # leftover .tmp must not remain
        check(not (tmp_path.parent / (tmp_path.name + ".tmp")).exists(), "atomic .tmp leftover")
        reg2 = TurnStateMachineRegistry(path=tmp_path)
        reg2.load_from_disk()
        ga = reg2.get("t-a")
        gb = reg2.get("t-b")
        check(ga is not None and ga.state == "SKILL_ROUTING", "round-trip t-a")
        check(gb is not None and gb.state == "TOOL_FILTER", "round-trip t-b")
        # missing registry is fail-open
        missing = TurnStateMachineRegistry(path=tmp_path.parent / "no-such-registry.json")
        missing.load_from_disk()
        check(missing.get("x") is None, "missing registry should stay empty")
        # malformed JSON is fail-open
        bad = tmp_path.parent / "bad-registry.json"
        bad.write_text("{not json", encoding="utf-8")
        bad_reg = TurnStateMachineRegistry(path=bad)
        bad_reg.load_from_disk()
        check(bad_reg.get("x") is None, "malformed registry should stay empty")
        try:
            bad.unlink()
        except OSError:
            pass
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass

    if failures:
        for f in failures:
            print(f"FAIL: {f}", file=sys.stderr)
        print(f"self-test: {len(failures)} failure(s)", file=sys.stderr)
        return 1
    print("self-test: PASS")
    return 0


def demo() -> int:
    machine = TurnStateMachine(turn_id="demo-" + uuid.uuid4().hex[:8])
    print(f"turn_id={machine.turn_id} initial={machine.state}/{machine.superstate}")
    steps = [
        Event.PARSING_DONE,
        Event.ROUTING_DONE,
        Event.FILTER_DONE,
        Event.INTAKE_COMPLETE,
        Event.MEMORY_RECALL_DONE,
        Event.SKILL_LOAD_DONE,
        Event.PROMPT_ASSEMBLED,
        Event.MODEL_RESPONDED,
        Event.RESPONSE_PARSED,
        Event.TOOL_QUEUED_EVENT,
        Event.TOOL_STARTED,
        Event.TOOL_FINISHED,
        Event.MORE_TOOLS,
        Event.TOOL_STARTED,
        Event.TOOL_FINISHED,
        Event.ALL_TOOLS_DONE,
        Event.PROMPT_ASSEMBLED,
        Event.MODEL_RESPONDED,
        Event.RESPONSE_PARSED,
        Event.INFERENCE_COMPLETE,
        Event.RESPONSE_FORMATTED,
        Event.EMITTED,
    ]
    for ev in steps:
        before = machine.state
        taken = machine.transition(ev)
        print(
            f"  {before:20} --{ev.value:22}--> {machine.state:20} "
            f"taken={taken} super={machine.superstate} "
            f"regions={machine.region_states} iter={machine.tool_iterations}"
        )
        time.sleep(0)  # keep `time` used; demo is synchronous
    print(f"final={machine.state}/{machine.superstate} history={machine.history}")
    return 0


def audit() -> int:
    reg = TurnStateMachineRegistry()
    reg.load_from_disk()
    snap = reg.snapshot_all()
    print(f"registry={reg.path}")
    print(f"turns={len(snap)}")
    if not snap:
        print("no turns recorded")
        return 0
    for tid, d in snap.items():
        print(
            f"  {tid}: state={d.get('state')} super={d.get('superstate')} "
            f"history={d.get('history')} tool_iterations={d.get('tool_iterations')} "
            f"transitions={len(d.get('transitions') or [])}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harel statechart for a Hermes agent turn")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--audit", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.demo:
        return demo()
    if args.audit:
        return audit()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
