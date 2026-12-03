#!/usr/bin/env python3
"""ontrack-kl-detector.py — KL(P_current || P_on) as SPRT log-likelihood drift.

KL(P_off || P_on) is the expected SPRT LLR drift. A session whose tool-name
distribution diverges from successful historical sessions is likely off-track.

Stdlib only. Never raises. Cron-safe.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

JSONL_NAME = 'turn-behavior.jsonl'
OUT_NAME = 'ontrack-kl-alarm.json'
LAPLACE = 0.5
WINDOW = 20
MIN_ON_TRACK_SESSIONS = 3
MIN_ON_TRACK_CALLS = 4
MIN_SUCCESS_RATE = 0.7
KL_OK = 0.5
KL_WARN = 1.5
UNIFORM_KL_MAX = 0.1  # KL(P_on || Uniform) below this → uninformative
EPS = 1e-15


def _cache_dir() -> Path:
    override = os.environ.get('HERMES_CACHE_DIR', '').strip()
    p = Path(override) if override else (_hermes_root / 'cache')
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _truthy_success(v) -> bool:
    if v is True or v == 1:
        return True
    if v is False or v == 0 or v is None:
        return False
    if isinstance(v, str):
        return v.strip().lower() in ('true', '1', 'yes')
    try:
        return float(v) >= 0.5
    except (TypeError, ValueError):
        return bool(v)


def _safe_ts(v, fallback: float) -> float:
    try:
        if v is None:
            return fallback
        return float(v)
    except (TypeError, ValueError):
        return fallback


def _read_jsonl(path: Path) -> list:
    rows = []
    try:
        if not path.is_file():
            return rows
        with path.open('r', encoding='utf-8', errors='replace') as fh:
            for i, line in enumerate(fh):
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                tool = rec.get('tool_name')
                sid = rec.get('session_id')
                if not tool or not sid:
                    continue
                rec['_ord'] = i
                rec['ts'] = _safe_ts(rec.get('ts'), float(i))
                rec['success'] = _truthy_success(rec.get('success'))
                rec.setdefault('args_hash', '')
                rec.setdefault('redundant', False)
                rec.setdefault('error_class', '')
                rec.setdefault('skill_entropy', 0.0)
                rec.setdefault('token_estimate', 0)
                rec.setdefault('turn_id', rec.get('turn_id', i))
                rec['tool_name'] = str(tool)
                rec['session_id'] = str(sid)
                rows.append(rec)
    except OSError:
        return []
    return rows


def _atomic_write_json(path: Path, obj: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / (path.name + '.tmp')
        data = (json.dumps(obj, indent=2, default=str) + '\n').encode('utf-8')
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))
    except OSError:
        pass


def _append_jsonl(path: Path, obj: dict) -> None:
    """POSIX O_APPEND sidecar (best-effort; never raises)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(obj, default=str, separators=(',', ':')) + '\n').encode('utf-8')
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError:
        pass


def _laplace(counts: Counter, vocab: list, total: int) -> dict:
    n_v = max(1, len(vocab))
    den = float(total) + LAPLACE * n_v
    if den <= 0:
        u = 1.0 / n_v
        return {t: u for t in vocab}
    out = {}
    for t in vocab:
        out[t] = (float(counts.get(t, 0)) + LAPLACE) / den
    return out


def _kl(p: dict, q: dict) -> float:
    s = 0.0
    for t, pt in p.items():
        if pt <= 0:
            continue
        qt = q.get(t, 0.0)
        if qt <= 0:
            continue
        s += pt * math.log(pt / qt)
    return s


def _kl_to_uniform(p: dict) -> float:
    n = max(1, len(p))
    u = 1.0 / n
    s = 0.0
    for pt in p.values():
        if pt <= 0:
            continue
        s += pt * math.log(pt / u)
    return s


def _payload(ts, session_id, kl, status, n_on, n_cur, top, remedy):
    return {
        'ts': float(ts),
        'session_id': str(session_id or ''),
        'kl_nats': (None if kl is None else float(kl)),
        'status': status,
        'n_on_track_sessions': int(n_on),
        'n_current_calls': int(n_cur),
        'top_diverging_tools': top,
        'remedy': str(remedy),
    }


def _remedy(status: str) -> str:
    return {
        'ok': 'on-track tool mix; no action',
        'warn': 'tool mix drifting from successful sessions; review recent tools',
        'alarm': 'session tool distribution diverges from on-track; expected SPRT LLR drift is high — replan or halt',
        'insufficient_data': 'need >=3 on-track sessions (success_rate>=0.7, n_calls>=4)',
        'uninformative': 'on-track prior near-uniform; KL not used as SPRT signal',
    }.get(status, '')


def _status_from_kl(kl: float) -> str:
    if kl < KL_OK:
        return 'ok'
    if kl < KL_WARN:
        return 'warn'
    return 'alarm'


def compute(rows: list, min_on_track: int = MIN_ON_TRACK_SESSIONS) -> dict:
    now = time.time()
    empty = _payload(now, '', None, 'insufficient_data', 0, 0, [], _remedy('insufficient_data'))
    if not rows:
        return empty

    by_sid = defaultdict(list)
    max_ts = -1e300
    current_sid = ''
    for rec in rows:
        sid = rec['session_id']
        by_sid[sid].append(rec)
        ts = rec['ts']
        if ts > max_ts:
            max_ts = ts
            current_sid = sid
        elif ts == max_ts and sid != current_sid:
            # stable: prefer the session whose last row is later in file
            if rec.get('_ord', 0) >= 0:
                current_sid = sid

    if not current_sid:
        return empty

    cur_rows = by_sid.get(current_sid, [])
    cur_rows.sort(key=lambda r: (r.get('ts', 0.0), r.get('_ord', 0)))
    window = cur_rows[-WINDOW:]
    n_cur = len(window)
    cur_counts = Counter(r['tool_name'] for r in window)

    on_counts = Counter()
    n_on_sess = 0
    n_on_calls = 0
    for sid, srows in by_sid.items():
        if sid == current_sid:
            continue
        n = len(srows)
        if n < MIN_ON_TRACK_CALLS:
            continue
        n_ok = sum(1 for r in srows if r.get('success'))
        if (n_ok / n) < MIN_SUCCESS_RATE:
            continue
        n_on_sess += 1
        n_on_calls += n
        on_counts.update(r['tool_name'] for r in srows)

    if n_on_sess < min_on_track:
        return _payload(now, current_sid, None, 'insufficient_data', n_on_sess, n_cur, [], _remedy('insufficient_data'))

    vocab = sorted(set(on_counts) | set(cur_counts))
    if not vocab:
        return _payload(now, current_sid, None, 'insufficient_data', n_on_sess, n_cur, [], _remedy('insufficient_data'))

    p_on = _laplace(on_counts, vocab, n_on_calls)
    # last-20 window; Laplace over the same vocabulary
    p_cur = _laplace(cur_counts, vocab, n_cur)

    unif_kl = _kl_to_uniform(p_on)
    kl = _kl(p_cur, p_on)

    contrib = []
    for t in vocab:
        pt = p_cur[t]
        qt = p_on[t]
        if pt <= 0 or qt <= 0:
            c = 0.0
        else:
            c = pt * math.log(pt / qt)
        contrib.append((c, t, pt, qt))
    contrib.sort(reverse=True)
    top = [[t, p, q] for _, t, p, q in contrib[:3]]

    if unif_kl < UNIFORM_KL_MAX:
        status = 'uninformative'
        return _payload(now, current_sid, kl, status, n_on_sess, n_cur, top, _remedy(status))

    status = _status_from_kl(kl)
    return _payload(now, current_sid, kl, status, n_on_sess, n_cur, top, _remedy(status))


def run_live() -> int:
    cache = _cache_dir()
    jsonl = cache / JSONL_NAME
    out = cache / OUT_NAME
    try:
        rows = _read_jsonl(jsonl)
        result = compute(rows, min_on_track=MIN_ON_TRACK_SESSIONS)
        _atomic_write_json(out, result)
        _append_jsonl(cache / 'ontrack-kl-history.jsonl', result)
        print(json.dumps(result, default=str))
        return 0
    except Exception as exc:
        try:
            fail = _payload(time.time(), '', None, 'insufficient_data', 0, 0, [], 'error: ' + str(exc)[:200])
            _atomic_write_json(out, fail)
            print(json.dumps(fail, default=str))
        except Exception:
            pass
        return 1


def _synth_row(ts, sid, turn, tool, success=True):
    return {
        'ts': float(ts),
        'session_id': sid,
        'turn_id': turn,
        'tool_name': tool,
        'skill_entropy': 0.2,
        'success': success,
        'token_estimate': 100,
        'args_hash': '',
        'redundant': False,
        'error_class': '',
    }


def self_test() -> int:
    """Synthetic: 2 on-track mixed-tool sessions + current execute_code-only."""
    try:
        mix = ('web_search', 'read_file', 'terminal')
        rows = []
        t0 = 1_700_000_000.0
        # two on-track sessions, 6 successful mixed calls each (n>=4, rate=1.0)
        for si, sid in enumerate(('onA', 'onB')):
            for i, tool in enumerate(mix * 2):  # 6 calls
                rows.append(_synth_row(t0 + si * 100 + i, sid, i, tool, True))
        # current: 20 execute_code calls, later timestamps
        for i in range(WINDOW):
            rows.append(_synth_row(t0 + 10_000 + i, 'curOff', i, 'execute_code', True))
        for i, rec in enumerate(rows):
            rec['_ord'] = i

        result = compute(rows, min_on_track=2)
        kl = result.get('kl_nats')
        status = result.get('status')
        if kl is None or float(kl) < KL_WARN or status != 'alarm':
            print('FAIL: expected kl>=1.5 status=alarm got kl=%s status=%s' % (kl, status))
            print(json.dumps(result, default=str, indent=2))
            return 1

        # I/O: missing file, malformed jsonl, empty — never raise
        scratch = _cache_dir() / 'scratch'
        try:
            scratch.mkdir(parents=True, exist_ok=True)
        except Exception:
            scratch = Path(os.environ.get('TMPDIR', '/tmp'))
        probe = scratch / ('ontrack-kl-probe-%s.jsonl' % int(time.time()))
        missing = _read_jsonl(scratch / 'no-such-turn-behavior.jsonl')
        if missing != []:
            print('FAIL: missing jsonl should yield []')
            return 1
        try:
            fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                os.write(fd, b'{not json\n{"session_id":"x","tool_name":"t","ts":1,"success":true}\n')
            finally:
                os.close(fd)
            malformed = _read_jsonl(probe)
            if not (len(malformed) == 1 and malformed[0]['session_id'] == 'x'):
                print('FAIL: malformed skip')
                return 1
        finally:
            try:
                os.unlink(str(probe))
            except OSError:
                pass

        empty = compute([], min_on_track=3)
        if empty.get('status') != 'insufficient_data' or empty.get('kl_nats') is not None:
            print('FAIL: empty rows')
            return 1

        # uninformative: near-uniform on-track prior (many tools, equal counts)
        uni_rows = []
        tools = ['t%d' % i for i in range(12)]
        for si, sid in enumerate(('u0', 'u1', 'u2')):
            for i, tool in enumerate(tools):
                uni_rows.append(_synth_row(1000 + si * 50 + i, sid, i, tool, True))
        for i, tool in enumerate(tools):
            uni_rows.append(_synth_row(9000 + i, 'uCur', i, tool, True))
        for i, rec in enumerate(uni_rows):
            rec['_ord'] = i
        uni = compute(uni_rows, min_on_track=3)
        if uni.get('status') != 'uninformative':
            print('FAIL: expected uninformative got %s kl=%s' % (uni.get('status'), uni.get('kl_nats')))
            return 1

        print('PASS')
        return 0
    except Exception as exc:
        print('FAIL: exception %s' % exc)
        return 1


def main() -> int:
    try:
        if '--self-test' in sys.argv:
            return self_test()
        return run_live()
    except Exception:
        return 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        sys.exit(1)
