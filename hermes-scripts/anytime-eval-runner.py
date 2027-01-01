#!/usr/bin/env python3
"""Populate anytime eval quality probes in lifecycle.db.

Picks 3 random skills from skill-beta-state.json and records how many have
alpha > 1.5 (received a positive signal). Writes anytime_eval_log.

Exo (arXiv:2611.00463) harness layer: a protected mechanism layer preserves
execution history and governs policy activation, separate from the mutable
harness. Self-edits must not erase unprotected state; candidate edits are
inspectable unified diffs; fate-sharing with the repair path is warned.

Usage:
  python3 anytime-eval-runner.py
  python3 anytime-eval-runner.py --self-test
  python3 anytime-eval-runner.py --diff --edit-before OLD --edit-after NEW
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import random
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

STATE_PATH = _hermes_root / "cache" / "skill-beta-state.json"
LIFECYCLE_DB = Path.home() / ".hermes" / "memory-facts" / "lifecycle.db"
ALPHA_THRESH = 1.5
N_PICK = 3
PROBE_TYPE = "skill_alpha_probe"

# Protected mechanism layer: these fields must never be modified by
# self-improvement / harness-edit passes.
PROTECTED_KEYS = ("baseline_score", "original_fixture_hash", "execution_history")
PROTECTED_STATE_VIOLATION = "PROTECTED_STATE_VIOLATION"
FATE_SHARING_WARNING = "FATE_SHARING_WARNING"

DDL = (
    "CREATE TABLE IF NOT EXISTS anytime_eval_log ("
    "id INTEGER PRIMARY KEY, "
    "ts TEXT, "
    "probe_type TEXT, "
    "n_skills INTEGER, "
    "n_above_threshold INTEGER, "
    "quality_score REAL)"
)
NEEDED_COLS = {
    "probe_type": "TEXT",
    "n_skills": "INTEGER",
    "n_above_threshold": "INTEGER",
    "quality_score": "REAL",
    "ts": "TEXT",
}


def validate_edit_safety(before_state, after_state):
    """Return (safe, violated_keys) for protected-layer fields.

    Self-edits must not change PROTECTED_KEYS. Missing keys compare as None.
    """
    before = before_state if isinstance(before_state, dict) else {}
    after = after_state if isinstance(after_state, dict) else {}
    violated_keys = [k for k in PROTECTED_KEYS if before.get(k) != after.get(k)]
    return (len(violated_keys) == 0, violated_keys)


def fate_sharing_check(proposed_paths=None, generating_candidates=False, generator_pid=None):
    """True if this runner's scoring logic is modified by the candidate generator.

    A bad self-edit can disable both the agent and the repair path (fate sharing).
    """
    runner = Path(__file__).resolve()
    targeting_self = False
    for raw in proposed_paths or ():
        s = str(raw)
        try:
            rp = Path(raw).expanduser().resolve()
        except Exception:
            rp = None
        if rp is not None and rp == runner:
            targeting_self = True
            break
        if runner.name in s or "anytime-eval-runner" in s:
            targeting_self = True
            break
    if not targeting_self:
        return False
    same_process = generator_pid is None or generator_pid == os.getpid()
    return bool(generating_candidates or same_process)


def inspectable_edit_diff(before_text, after_text, fromfile="a/harness", tofile="b/harness"):
    """Unified diff of a candidate harness edit (inspectable, not opaque)."""
    before_lines = str(before_text).splitlines(keepends=True)
    after_lines = str(after_text).splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(before_lines, after_lines, fromfile=fromfile, tofile=tofile)
    )


def _atomic_write_text(dest: Path, text: str) -> None:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, dest)


def apply_harness_edit(
    before_state,
    after_state,
    before_text="",
    after_text="",
    dest=None,
    proposed_paths=None,
    generating_candidates=False,
    show_diff=False,
    fromfile="a/harness",
    tofile="b/harness",
):
    """Validate protected keys, warn on fate-sharing, log inspectable diff.

    If protected keys change, reject and emit PROTECTED_STATE_VIOLATION.
    When show_diff is True, return the diff without applying.
    """
    out = {}
    safe, violated_keys = validate_edit_safety(before_state, after_state)
    diff = inspectable_edit_diff(before_text, after_text, fromfile=fromfile, tofile=tofile)
    out["diff"] = diff
    if fate_sharing_check(
        proposed_paths,
        generating_candidates=generating_candidates,
        generator_pid=os.getpid(),
    ):
        out[FATE_SHARING_WARNING] = True
    if not safe:
        out[PROTECTED_STATE_VIOLATION] = True
        out["violated_keys"] = violated_keys
        out["rejected"] = True
        out["applied"] = False
        return out
    if show_diff:
        out["applied"] = False
        out["deferred"] = True
        return out
    if dest is not None:
        _atomic_write_text(Path(dest), after_text)
        out["applied"] = True
    else:
        out["applied"] = False
    out["rejected"] = False
    return out


def load_beta_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def probe_skills(state: dict, n_pick: int = N_PICK, rng: random.Random | None = None) -> dict:
    rng = rng or random.Random()
    names = [k for k, v in state.items() if isinstance(v, dict)]
    n_skills = min(n_pick, len(names))
    picked = rng.sample(names, n_skills) if n_skills else []
    n_above = 0
    for name in picked:
        try:
            alpha = float(state[name].get("alpha", 0.0))
        except (TypeError, ValueError):
            alpha = 0.0
        if alpha > ALPHA_THRESH:
            n_above += 1
    quality = (n_above / n_skills) if n_skills else 0.0
    if quality != quality:
        quality = 0.0
    quality = max(0.0, min(1.0, quality))
    return {
        "ts": datetime.now(UTC).isoformat(),
        "probe_type": PROBE_TYPE,
        "n_skills": n_skills,
        "n_above_threshold": n_above,
        "quality_score": quality,
    }


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(anytime_eval_log)").fetchall()}
    for name, typ in NEEDED_COLS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE anytime_eval_log ADD COLUMN {name} {typ}")


def insert_row(db_path: Path, row: dict) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        _ensure_schema(conn)
        threshold_ts = (datetime.now(UTC) - timedelta(seconds=1500)).isoformat()
        existing = conn.execute(
            "SELECT id FROM anytime_eval_log WHERE probe_type=? AND ts > ? "
            "ORDER BY id DESC LIMIT 1",
            (row.get("probe_type"), threshold_ts),
        ).fetchone()
        if existing:
            return int(existing[0])
        cur = conn.execute(
            "INSERT INTO anytime_eval_log "
            "(ts, probe_type, n_skills, n_above_threshold, quality_score) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                row["ts"],
                row["probe_type"],
                int(row["n_skills"]),
                int(row["n_above_threshold"]),
                float(row["quality_score"]),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def run(
    state_path: Path = STATE_PATH,
    db_path: Path = LIFECYCLE_DB,
    rng: random.Random | None = None,
) -> dict:
    row = probe_skills(load_beta_state(state_path), rng=rng)
    row_id = insert_row(db_path, row)
    row["id"] = row_id
    return row


def self_test() -> dict:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        db = td_path / "lifecycle.db"
        state = td_path / "skill-beta-state.json"
        payload = {
            "a": {"alpha": 2.0, "beta": 1.0},
            "b": {"alpha": 1.0, "beta": 1.0},
            "c": {"alpha": 3.0, "beta": 1.0},
        }
        state.write_text(json.dumps(payload), encoding="utf-8")
        rng = random.Random(0)
        row = run(state, db, rng=rng)
        if not (0.0 <= row["quality_score"] <= 1.0):
            failures.append(f"quality_score {row['quality_score']}")
        if row["n_skills"] != 3:
            failures.append(f"n_skills={row['n_skills']}")
        conn = sqlite3.connect(str(db))
        try:
            got = conn.execute(
                "SELECT ts, probe_type, n_skills, n_above_threshold, quality_score "
                "FROM anytime_eval_log"
            ).fetchall()
        finally:
            conn.close()
        if len(got) != 1:
            failures.append(f"row count {len(got)}")
        else:
            qs = got[0][4]
            if not (0.0 <= qs <= 1.0):
                failures.append(f"db quality_score {qs}")
        # empty state
        empty = td_path / "empty.json"
        empty.write_text("{}", encoding="utf-8")
        r2 = run(empty, db, rng=random.Random(1))
        if r2["n_skills"] != 0 or r2["quality_score"] != 0.0:
            failures.append(f"empty state {r2}")
        # missing state
        r3 = run(td_path / "nope.json", db, rng=random.Random(2))
        if r3["n_skills"] != 0:
            failures.append(f"missing state {r3}")
        # all above threshold
        only = {"x": {"alpha": 9.0, "beta": 1.0}}
        p = probe_skills(only, n_pick=3, rng=random.Random(3))
        if p["n_skills"] != 1 or p["n_above_threshold"] != 1 or p["quality_score"] != 1.0:
            failures.append(f"all-above {p}")

        protected = {
            "baseline_score": 0.5,
            "original_fixture_hash": "abc",
            "execution_history": ["h1"],
        }
        ok, viol = validate_edit_safety(protected, dict(protected))
        if not ok or viol:
            failures.append(f"protected same {viol}")
        bad = dict(protected)
        bad["baseline_score"] = 0.9
        ok, viol = validate_edit_safety(protected, bad)
        if ok or "baseline_score" not in viol:
            failures.append(f"protected viol {ok} {viol}")
        rejected = apply_harness_edit(protected, bad, "x\n", "y\n")
        if not rejected.get(PROTECTED_STATE_VIOLATION) or not rejected.get("rejected"):
            failures.append(f"reject missing {rejected}")

        if not fate_sharing_check([str(Path(__file__).resolve())], generating_candidates=True):
            failures.append("fate sharing self not detected")
        if fate_sharing_check(["/tmp/unrelated-harness.py"], generating_candidates=True):
            failures.append("fate sharing false positive")
        fs = apply_harness_edit(
            protected,
            dict(protected),
            "a\n",
            "b\n",
            proposed_paths=[str(Path(__file__).resolve())],
            generating_candidates=True,
        )
        if not fs.get(FATE_SHARING_WARNING):
            failures.append(f"fate warning missing {fs}")

        d = inspectable_edit_diff("foo\n", "bar\n")
        if "---" not in d or "+++" not in d or "-foo" not in d or "+bar" not in d:
            failures.append(f"unified diff {d!r}")
        deferred = apply_harness_edit(
            protected, dict(protected), "foo\n", "bar\n", dest=td_path / "harness.py", show_diff=True
        )
        if not deferred.get("deferred") or deferred.get("applied") or "diff" not in deferred:
            failures.append(f"show_diff {deferred}")
        if (td_path / "harness.py").exists():
            failures.append("diff applied before inspect")
        applied = apply_harness_edit(
            protected, dict(protected), "foo\n", "bar\n", dest=td_path / "harness.py", show_diff=False
        )
        if not applied.get("applied"):
            failures.append(f"apply failed {applied}")
        if (td_path / "harness.py").read_text(encoding="utf-8") != "bar\n":
            failures.append("atomic dest content")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def _load_json_file(path: Path | None):
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_text(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="Anytime eval quality probe")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument(
        "--diff",
        action="store_true",
        help="output unified diff of any proposed harness change before applying",
    )
    ap.add_argument("--edit-before", type=Path, default=None, help="harness source before edit")
    ap.add_argument("--edit-after", type=Path, default=None, help="harness source after edit")
    ap.add_argument("--state-before", type=Path, default=None, help="JSON state before edit")
    ap.add_argument("--state-after", type=Path, default=None, help="JSON state after edit")
    ap.add_argument("--apply-dest", type=Path, default=None, help="atomic dest for accepted edit")
    ap.add_argument(
        "--proposed-path",
        action="append",
        default=[],
        help="path a candidate edit targets (repeatable); used for fate-sharing",
    )
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r))
        return 0 if r["self_test"] == "PASS" else 1
    edit_requested = any(
        x is not None for x in (args.edit_before, args.edit_after, args.state_before, args.state_after, args.apply_dest)
    ) or bool(args.proposed_path) or args.diff
    try:
        payload = {}
        if edit_requested and (args.edit_before or args.edit_after or args.state_before or args.state_after or args.apply_dest or args.proposed_path):
            payload = apply_harness_edit(
                _load_json_file(args.state_before),
                _load_json_file(args.state_after),
                _load_text(args.edit_before),
                _load_text(args.edit_after),
                dest=args.apply_dest,
                proposed_paths=list(args.proposed_path)
                + ([str(args.apply_dest)] if args.apply_dest else []),
                generating_candidates=True,
                show_diff=args.diff,
                fromfile=str(args.edit_before or "a/harness"),
                tofile=str(args.edit_after or "b/harness"),
            )
            if payload.get("rejected"):
                print(json.dumps(payload))
                return 1
            if args.diff:
                print(json.dumps(payload))
                return 0
        row = run()
        if payload:
            row.update(payload)
        elif args.diff:
            row["diff"] = ""
        print(json.dumps(row))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
