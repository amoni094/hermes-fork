#!/usr/bin/env python3
"""Live wrong-turn advisor: scan tool-call patterns, write cache/wrong-turn-advisor.json.

Reads last 100 turn-behavior.jsonl rows plus optional loop-guard / spinning /
iteration-budget snapshots. Scores duplicate ratio + cycle period + spinning
flags, then writes an advisory (nominal|watch|warn|alarm) for pre_llm_call
plugins.

Usage:
  python3 wrong-turn-advisor.py
  python3 wrong-turn-advisor.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections import Counter, deque
from datetime import datetime, timezone, UTC
from itertools import pairwise
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

JSONL_TAIL = 100
SESSION_CALLS = 50
JSONL_LOG_MAX = 1000
ADVISORY_LEVELS = ('nominal', 'watch', 'warn', 'alarm')


def _cache_dir() -> Path:
    return _hermes_root / 'cache'


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clip01(x: float) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if v != v:  # NaN
        return 0.0
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + '.tmp')
    data = json.dumps(payload, indent=2, default=str) + '\n'
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, data.encode('utf-8'))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _load_json(path: Path):
    try:
        if not path.is_file():
            return None
        obj = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(obj, (dict, list)):
            return obj
    except (OSError, json.JSONDecodeError, UnicodeError, TypeError, ValueError):
        return None
    return None


def _tail_jsonl(path: Path, n: int = JSONL_TAIL) -> list[dict]:
    if n <= 0 or not path.is_file():
        return []
    try:
        with path.open('rb') as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return []
            block = 65536
            buf = b''
            pos = size
            # Need n complete lines; keep reading until n+1 newlines or BOF.
            while pos > 0 and buf.count(b'\n') <= n:
                step = min(block, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                if pos == 0:
                    break
        text = buf.decode('utf-8', errors='replace')
        lines = [ln for ln in text.splitlines() if ln.strip()][-n:]
    except OSError:
        return []
    out: list[dict] = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _call_key(rec: dict) -> str:
    name = str(rec.get('tool_name') or rec.get('name') or '')
    args = rec.get('args')
    if args is None:
        args = rec.get('arguments')
    if args is None:
        args = rec.get('tool_args')
    if args is None:
        args = rec.get('args_hash')
    if args is None:
        args = rec.get('input_hash')
    if args is None:
        extra = ''
    elif isinstance(args, str):
        extra = args
    else:
        try:
            extra = json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError):
            extra = str(args)
    if len(extra) > 4096:
        extra = extra[:4096]
    return name + '\x1f' + extra


def _detect_cycle_period(names: list[str]) -> int | None:
    """Return 2 or 3 if the tail of names is a repeating cycle; else None."""
    if len(names) < 6:
        return None
    for period in (2, 3):
        need = period * 3
        if len(names) < need:
            continue
        window = names[-need:]
        base = window[:period]
        if len(set(base)) < 2:
            continue  # constant run is duplication, not a 2/3-cycle
        ok = True
        for i, name in enumerate(window):
            if name != base[i % period]:
                ok = False
                break
        if ok:
            return period
    return None


def _convergence_state(tool_names: list[str], success_flags: list[bool]) -> dict:
    """LoopGain-style Aβ = E(n)/E(n-1) from tool success/failure.

    OSCILLATING is checked before STALLING: an alternating success/failure
    window has Aβ ≈ 1.0 and would otherwise be labelled STALLING.
    Never raises.
    """
    default = {'state': 'CONVERGING', 'gain_ratio': 1.0, 'convergence_score': 0.0}
    try:
        names = list(tool_names or [])
        flags = [bool(x) for x in (success_flags or [])]
        n = min(len(names), len(flags)) if names else len(flags)
        if n < 6:
            return default
        flags = flags[-n:]
        last6 = flags[-6:]
        alternations = sum(1 for a, b in pairwise(last6) if a != b)
        recent = last6[-3:]
        prev = last6[-6:-3]
        e_n = sum(1 for x in recent if not x) / 3.0
        e_nm1 = sum(1 for x in prev if not x) / 3.0
        gain_ratio = e_n / max(e_nm1, 0.01)
        # OSCILLATING first: Aβ≈1.0 plus alternation is not STALLING.
        if alternations >= 3:
            state = 'OSCILLATING'
        elif e_n < 0.1:
            state = 'FAST_CONVERGE'
        elif 0.9 < gain_ratio < 1.1 and e_n > 0.3:
            state = 'STALLING'
        elif gain_ratio > 1.3:
            state = 'DIVERGING'
        else:
            state = 'CONVERGING'
        scores = {
            'FAST_CONVERGE': 0.0,
            'CONVERGING': 0.0,
            'STALLING': 0.5,
            'OSCILLATING': 0.7,
            'DIVERGING': 0.9,
        }
        return {
            'state': state,
            'gain_ratio': round(float(gain_ratio), 4),
            'convergence_score': float(scores.get(state, 0.0)),
        }
    except Exception:
        return default


def _advisory(score: float) -> str:
    if score < 0.1:
        return 'nominal'
    if score < 0.3:
        return 'watch'
    if score <= 0.5:
        return 'warn'
    return 'alarm'


def _remedy(advisory: str, cycle_period: int | None, duplicate_ratio: float) -> str:
    if advisory == 'alarm':
        if cycle_period in (2, 3):
            return 'Circular dependency detected. Restart approach.'
        if duplicate_ratio >= 0.5:
            return 'Reduce tool call depth. Try direct answer.'
        return 'Spinning detected. Stop repeating tools and answer from evidence.'
    if advisory == 'warn':
        if cycle_period in (2, 3):
            return 'Circular dependency detected. Restart approach.'
        return 'Repeated tool pattern. Narrow the next call or answer from evidence.'
    if advisory == 'watch':
        return 'Mild repetition. Prefer fewer probes.'
    return 'No spinning pattern detected.'


def _as_session_list(val) -> list[str]:
    if isinstance(val, list):
        out = []
        for item in val:
            if isinstance(item, str) and item:
                out.append(item)
            elif isinstance(item, dict):
                sid = item.get('session_id') or item.get('sid')
                if sid:
                    out.append(str(sid))
        return out
    if isinstance(val, dict):
        return [str(k) for k in val.keys() if k]
    if isinstance(val, str) and val:
        return [val]
    return []


def _loop_guard_signal(state, session_id: str) -> tuple[float, int]:
    """Return (score_boost, duplicate_hint) from tool-loop-guard-state.json."""
    if not isinstance(state, dict) or not session_id:
        return 0.0, 0
    boost = 0.0
    dup_hint = 0
    alarms = _as_session_list(
        state.get('alarm_sessions') or state.get('alarms') or state.get('alarm_session_ids')
    )
    if session_id in alarms:
        boost = max(boost, 0.25)
    sessions = state.get('sessions')
    if isinstance(sessions, dict):
        slot = sessions.get(session_id)
        if isinstance(slot, dict):
            try:
                dup_hint = int(slot.get('duplicate_count') or slot.get('duplicates') or 0)
            except (TypeError, ValueError):
                dup_hint = 0
            if slot.get('alarm') or str(slot.get('severity') or '').lower() in ('high', 'alarm'):
                boost = max(boost, 0.25)
    dups = state.get('duplicate_counts') or state.get('duplicates')
    if isinstance(dups, dict) and session_id in dups:
        try:
            dup_hint = max(dup_hint, int(dups.get(session_id) or 0))
        except (TypeError, ValueError):
            pass
        if dup_hint > 0:
            boost = max(boost, 0.1)
    return boost, dup_hint


def _spinning_flag(alarm, ibe, session_id: str) -> bool:
    if session_id and isinstance(alarm, dict):
        sid = alarm.get('session_id') or alarm.get('sid')
        spinning = bool(
            alarm.get('spinning')
            or alarm.get('alarm')
            or str(alarm.get('status') or '').lower() in ('alarm', 'warn', 'spinning')
        )
        if spinning and (not sid or str(sid) == session_id):
            return True
        for key in ('sessions', 'spinning_sessions', 'alarm_sessions'):
            if session_id in _as_session_list(alarm.get(key)):
                return True
    if session_id and isinstance(ibe, dict):
        if session_id in _as_session_list(ibe.get('spinning_sessions')):
            return True
        hottest = ibe.get('hottest') or ibe.get('spinning') or []
        if isinstance(hottest, list):
            for row in hottest:
                if not isinstance(row, dict):
                    continue
                if str(row.get('session_id') or '') != session_id:
                    continue
                try:
                    spin_turns = int(row.get('spin_turns') or 0)
                except (TypeError, ValueError):
                    spin_turns = 0
                if spin_turns >= 30:
                    return True
    return False


def analyze(cache: Path) -> dict:
    """Compute the advisory payload from a cache directory. Never raises."""
    ts = _now_iso()
    empty = {
        'ts': ts,
        'session_id': '',
        'advisory': 'nominal',
        'spinning_score': 0.0,
        'cycle_period': None,
        'duplicate_ratio': 0.0,
        'redundant_ratio': 0.0,
        'remedy': 'No spinning pattern detected.',
        'tool_sequence_last_10': [],
        'duplicate_count': 0,
        'total_tokens_in_session': 0,
        'avg_tokens_per_tool': 0.0,
        'n_calls': 0,
        'spinning_flag': False,
        'convergence_state': 'CONVERGING',
        'convergence_score': 0.0,
        'gain_ratio': 1.0,
        'combined_score': 0.0,
    }
    try:
        rows = _tail_jsonl(cache / 'turn-behavior.jsonl', JSONL_TAIL)
        loop_state = _load_json(cache / 'tool-loop-guard-state.json')
        spin_alarm = _load_json(cache / 'spinning-alarm.json')
        ibe = _load_json(cache / 'iteration-budget-efficiency.json')

        session_id = ''
        for rec in reversed(rows):
            sid = rec.get('session_id')
            if sid:
                session_id = str(sid)
                break
        if not session_id:
            return empty

        sess_rows = [r for r in rows if str(r.get('session_id') or '') == session_id]
        sess_rows = sess_rows[-SESSION_CALLS:]
        tool_names = [str(r.get('tool_name') or r.get('name') or '') for r in sess_rows]
        n_calls = len(sess_rows)
        keys = [_call_key(r) for r in sess_rows]
        n_unique = len(set(keys)) if keys else 0
        duplicate_count = max(0, n_calls - n_unique)
        duplicate_ratio = (duplicate_count / n_calls) if n_calls else 0.0
        duplicate_ratio = _clip01(duplicate_ratio)

        # Also check the new 'redundant' field if present (from enhanced turn-behavior-collector)
        # This is more accurate than duplicate_ratio computed from call keys
        redundant_flagged = sum(1 for r in sess_rows if r.get('redundant') is True)
        redundant_ratio = 0.0
        if redundant_flagged > 0 and n_calls > 0:
            redundant_ratio = redundant_flagged / n_calls
            # Take the max of both signals
            if redundant_ratio > duplicate_ratio:
                duplicate_ratio = _clip01(redundant_ratio)
                duplicate_count = redundant_flagged

        tokens = 0
        for r in sess_rows:
            try:
                tokens += int(r.get('token_estimate') or 0)
            except (TypeError, ValueError):
                continue
        avg_tokens = (tokens / n_calls) if n_calls else 0.0

        cycle_period = _detect_cycle_period(tool_names)
        lg_boost, lg_dups = _loop_guard_signal(loop_state if isinstance(loop_state, dict) else {}, session_id)
        if lg_dups > duplicate_count:
            duplicate_count = lg_dups
            if n_calls:
                duplicate_ratio = _clip01(duplicate_count / max(n_calls, duplicate_count))

        spinning_flag = _spinning_flag(
            spin_alarm if isinstance(spin_alarm, dict) else {},
            ibe if isinstance(ibe, dict) else {},
            session_id,
        )

        score = duplicate_ratio * 0.5
        if cycle_period == 2:
            score += 0.25
        elif cycle_period == 3:
            score += 0.35
        if spinning_flag:
            score += 0.3
        score += lg_boost
        score = _clip01(score)

        # Precondition: too few calls → alarm is noise.
        suppressed = ''
        if n_calls < 4 and score >= 0.1 and not spinning_flag and not lg_boost:
            suppressed = f'n_calls={n_calls}<4; score not yet meaningful'
            score = 0.0

        success_flags = []
        for r in sess_rows:
            if 'success' in r:
                success_flags.append(r.get('success') is True)
            else:
                success_flags.append(r.get('result') is not None)
        conv = _convergence_state(tool_names, success_flags)
        conv_state = str(conv.get('state') or 'CONVERGING')
        try:
            conv_score = _clip01(float(conv.get('convergence_score') or 0.0))
        except (TypeError, ValueError):
            conv_score = 0.0
        try:
            gain_ratio = float(conv.get('gain_ratio') if conv.get('gain_ratio') is not None else 1.0)
        except (TypeError, ValueError):
            gain_ratio = 1.0
        combined_score = _clip01(max(score, conv_score * 0.8))

        advisory = _advisory(combined_score)
        remedy = _remedy(advisory, cycle_period, duplicate_ratio)
        if conv_state in ('OSCILLATING', 'DIVERGING'):
            remedy = '[CONVERGENCE:' + conv_state + '] ' + remedy
        return {
            'ts': ts,
            'session_id': session_id,
            'advisory': advisory,
            'spinning_score': round(score, 4),
            'cycle_period': cycle_period,
            'duplicate_ratio': round(duplicate_ratio, 4),
            'redundant_ratio': round(redundant_ratio, 4),
            'remedy': remedy,
            'tool_sequence_last_10': tool_names[-10:],
            'duplicate_count': int(duplicate_count),
            'total_tokens_in_session': int(tokens),
            'avg_tokens_per_tool': round(avg_tokens, 2),
            'n_calls': n_calls,
            'spinning_flag': bool(spinning_flag),
            'suppressed_reason': suppressed or None,
            'convergence_state': conv_state,
            'convergence_score': round(conv_score, 4),
            'gain_ratio': round(gain_ratio, 4),
            'combined_score': round(combined_score, 4),
        }
    except Exception:
        return empty


def _append_jsonl(path: Path, rec: dict, maxlen: int = JSONL_LOG_MAX) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    if path.is_file():
        try:
            for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
        except OSError:
            rows = []
    rows.append(rec)
    if len(rows) > maxlen:
        rows = rows[-maxlen:]
    tmp = path.parent / (path.name + '.tmp')
    body = ''.join(json.dumps(r, default=str) + '\n' for r in rows)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, body.encode('utf-8'))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def write_advisory(cache: Path, payload: dict) -> Path:
    dest = cache / 'wrong-turn-advisor.json'
    _atomic_write_json(dest, payload)
    try:
        _append_jsonl(cache / 'wrong-turn-advisor.jsonl', payload, JSONL_LOG_MAX)
    except Exception:
        pass
    return dest


def run(cache: Path | None = None) -> dict:
    cache = cache or _cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    payload = analyze(cache)
    write_advisory(cache, payload)
    return payload


def _self_test() -> int:
    scratch_root = Path(os.environ.get('TMPDIR') or (_hermes_root / 'cache' / 'scratch'))
    scratch = scratch_root / ('wta-selftest-' + uuid.uuid4().hex)
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        sid = 'selftest-' + uuid.uuid4().hex[:12]
        ts = _now_iso()
        cycle = ['terminal', 'read_file', 'execute_code']
        rows = []
        for i in range(18):
            name = cycle[i % 3]
            rows.append({
                'ts': ts,
                'session_id': sid,
                'tool_name': name,
                'success': True,
                'token_estimate': 40 + i,
                'args': {'cmd': 'repeat', 'i': i % 3},
            })
        (scratch / 'turn-behavior.jsonl').write_text(
            ''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8'
        )
        (scratch / 'spinning-alarm.json').write_text(
            json.dumps({'session_id': sid, 'spinning': True, 'alarm': True}), encoding='utf-8'
        )
        (scratch / 'tool-loop-guard-state.json').write_text(
            json.dumps({'alarm_sessions': [sid], 'duplicate_counts': {sid: 12}}),
            encoding='utf-8',
        )
        (scratch / 'iteration-budget-efficiency.json').write_text(
            json.dumps({
                'spinning_sessions': [sid],
                'hottest': [{'session_id': sid, 'spin_turns': 40}],
            }),
            encoding='utf-8',
        )
        payload = analyze(scratch)
        assert payload.get('advisory') is not None, 'advisory is None'
        assert payload['advisory'] in ADVISORY_LEVELS
        assert 0.0 <= float(payload['spinning_score']) <= 1.0
        assert payload['session_id'] == sid
        assert payload['cycle_period'] == 3
        assert payload['advisory'] == 'alarm'
        dest = write_advisory(scratch, payload)
        loaded = json.loads(dest.read_text(encoding='utf-8'))
        assert loaded['advisory'] == payload['advisory']
        log_lines = (scratch / 'wrong-turn-advisor.jsonl').read_text(encoding='utf-8').strip().splitlines()
        assert log_lines, 'jsonl log empty'

        # Empty / missing cache
        empty_dir = scratch / 'empty'
        empty_dir.mkdir()
        empty = analyze(empty_dir)
        assert empty['advisory'] is not None
        assert empty['advisory'] == 'nominal'
        assert empty['spinning_score'] == 0.0

        # Malformed JSON companions
        bad = scratch / 'bad'
        bad.mkdir()
        (bad / 'turn-behavior.jsonl').write_text('{not json\n{"session_id":"x","tool_name":"t"}\n', encoding='utf-8')
        (bad / 'spinning-alarm.json').write_text('{nope', encoding='utf-8')
        (bad / 'tool-loop-guard-state.json').write_text('[]', encoding='utf-8')
        malformed = analyze(bad)
        assert malformed['advisory'] is not None
        json.dumps(malformed)

        # Long sequence completes quickly; scores clipped
        long_dir = scratch / 'long'
        long_dir.mkdir()
        long_rows = []
        blob = 'x' * 200
        for i in range(120):
            long_rows.append({
                'ts': ts,
                'session_id': 'long-' + sid,
                'tool_name': 'terminal' if i % 2 == 0 else 'read_file',
                'success': True,
                'token_estimate': 10,
                'args': blob,
            })
        (long_dir / 'turn-behavior.jsonl').write_text(
            ''.join(json.dumps(r) + '\n' for r in long_rows), encoding='utf-8'
        )
        long_payload = analyze(long_dir)
        assert 0.0 <= float(long_payload['spinning_score']) <= 1.0
        assert long_payload['advisory'] in ADVISORY_LEVELS
        json.loads(json.dumps(long_payload))

        osc = _convergence_state(
            ['t'] * 6,
            [True, False, True, False, True, False],
        )
        assert osc['state'] == 'OSCILLATING', osc
        print('convergence OSCILLATING: PASS')

        stall = _convergence_state(['t'] * 6, [False] * 6)
        assert stall['state'] in ('STALLING', 'DIVERGING'), stall
        print('convergence STALLING/DIVERGING: PASS')

        fast = _convergence_state(['t'] * 6, [True] * 6)
        assert fast['state'] == 'FAST_CONVERGE', fast
        print('convergence FAST_CONVERGE: PASS')

        print(json.dumps({
            'status': 'ok',
            'self_test': True,
            'advisory': payload['advisory'],
            'spinning_score': payload['spinning_score'],
            'cycle_period': payload['cycle_period'],
            'convergence': {
                'OSCILLATING': osc['state'],
                'STALLING_OR_DIVERGING': stall['state'],
                'FAST_CONVERGE': fast['state'],
            },
        }))
        return 0
    finally:
        try:
            for p in scratch.rglob('*'):
                if p.is_file():
                    p.unlink()
            for p in sorted(scratch.rglob('*'), reverse=True):
                if p.is_dir():
                    p.rmdir()
            scratch.rmdir()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--self-test', action='store_true')
    args = p.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        payload = run()
        print(json.dumps({
            'status': payload.get('advisory'),
            'session_id': payload.get('session_id'),
            'spinning_score': payload.get('spinning_score'),
            'out': str(_cache_dir() / 'wrong-turn-advisor.json'),
        }, default=str))
        return 0
    except Exception as exc:
        print(f'wrong-turn-advisor failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
