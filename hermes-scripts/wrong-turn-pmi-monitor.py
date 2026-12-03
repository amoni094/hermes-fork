#!/usr/bin/env python3
"""Wrong-turn PMI proxy monitor (Cover-Thomas information destruction).

A reasoning step Z_t has negative PMI with goal Y when it destroys
information: i(y*; z_t | z_<t) = log P(y*|z_t)/P(y*|z_<t) < 0.

Practical proxy: zlib CCR on consecutive tool fingerprints
  CCR = len(zlib.compress(a+b)) / (len(zlib.compress(a)) + len(zlib.compress(b)))
High CCR (near 1.0) = little new information; low CCR (near 0.5) = novel.

Scored destruction uses null_result / redundant / skill_entropy_drop
from turn-behavior.jsonl. Writes cache/wrong-turn-pmi.json for the
most-recently-active session.

Usage:
  python3 wrong-turn-pmi-monitor.py
  python3 wrong-turn-pmi-monitor.py --self-test
"""
from __future__ import annotations

import json
import zlib
import os
import sys
import time
import hashlib
import math
from collections import defaultdict, deque
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

JSONL_TAIL = 100
SESSION_CALLS = 10
ALARM_THRESH = 0.3
WARN_THRESH = 0.15
PIPE_BUF = 4096


def _cache_dir() -> Path:
    return _hermes_root / 'cache'


def _jsonl_path() -> Path:
    return _cache_dir() / 'turn-behavior.jsonl'


def _out_path() -> Path:
    return _cache_dir() / 'wrong-turn-pmi.json'


def _clip01(x: float) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v == float('inf') or v == float('-inf'):
        return 0.0
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _row_ts(row: dict) -> float:
    v = row.get('ts')
    if isinstance(v, (int, float)):
        try:
            fv = float(v)
            if fv != fv:
                return 0.0
            return fv
        except (TypeError, ValueError):
            return 0.0
    if isinstance(v, str) and v.strip():
        s = v.strip()
        try:
            return float(s)
        except (TypeError, ValueError):
            pass
        try:
            from datetime import datetime, timezone
            if s.endswith('Z'):
                s = s[:-1] + '+00:00'
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return 0.0
    return 0.0


def _truthy(v) -> bool:
    if v is True:
        return True
    if v is False or v is None:
        return False
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in ('1', 'true', 'yes', 'y')
    return False


def _fingerprint(row: dict) -> str:
    name = str(row.get('tool_name') or '')
    ah = row.get('args_hash')
    if ah is None:
        ah = ''
    rl = row.get('result_len')
    if rl is None:
        rl = row.get('token_estimate')
    blob = '%s\x1f%s\x1f%s' % (name, ah, rl)
    try:
        return hashlib.sha256(blob.encode('utf-8', 'replace')).hexdigest()[:16]
    except Exception:
        return blob[:16]


def ccr(a: str, b: str) -> float:
    """Cover-Thomas zlib CCR proxy in [0, 1]. High = low mutual information."""
    try:
        aa = (a or '').encode('utf-8', 'replace')
        bb = (b or '').encode('utf-8', 'replace')
        if not aa and not bb:
            return 1.0
        if not aa:
            aa = b'\x00'
        if not bb:
            bb = b'\x00'
        ca = max(1, len(zlib.compress(aa, 9)))
        cb = max(1, len(zlib.compress(bb, 9)))
        cj = max(1, len(zlib.compress(aa + bb, 9)))
        return _clip01(cj / float(ca + cb))
    except Exception:
        return 1.0


def mean_ccr(rows: list) -> float:
    if len(rows) < 2:
        return 1.0
    acc = 0.0
    n = 0
    prev = _fingerprint(rows[0])
    for row in rows[1:]:
        cur = _fingerprint(row)
        acc += ccr(prev, cur)
        n += 1
        prev = cur
    if n <= 0:
        return 1.0
    return _clip01(acc / float(n))


def skill_entropy_drop(rows: list) -> bool:
    """True when skill_entropy falls consistently (narrowing / spinning)."""
    vals = []
    for row in rows:
        v = row.get('skill_entropy')
        if isinstance(v, (int, float)):
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if fv == fv and math.isfinite(fv):
                vals.append(fv)
    if len(vals) < 3:
        return False
    diffs = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
    n_down = sum(1 for d in diffs if d < -1e-12)
    n_up = sum(1 for d in diffs if d > 1e-12)
    return n_down >= 2 and n_up == 0


def score_session(rows: list) -> dict:
    n_calls = len(rows)
    n = max(1, n_calls)
    n_null = 0
    n_red = 0
    tok_sum = 0.0
    for row in rows:
        if str(row.get('error_class') or '') == 'null_result':
            n_null += 1
        if _truthy(row.get('redundant')):
            n_red += 1
        te = row.get('token_estimate')
        if isinstance(te, (int, float)):
            try:
                fv = float(te)
                if fv == fv and math.isfinite(fv) and fv > 0:
                    tok_sum += fv
            except (TypeError, ValueError):
                pass
    token_ratio = tok_sum / float(n)
    drop = skill_entropy_drop(rows)
    raw = (0.4 * (n_null / float(n))
           + 0.4 * (n_red / float(n))
           + 0.2 * (1.0 if drop else 0.0))
    pmi = _clip01(raw)
    alarm = pmi > ALARM_THRESH
    if alarm:
        status = 'alarm'
    elif pmi > WARN_THRESH:
        status = 'warn'
    else:
        status = 'ok'
    # mean_ccr is computed as the Cover-Thomas MI proxy (not in score mix)
    _ = mean_ccr(rows)
    _ = token_ratio
    sid = ''
    ts = 0.0
    if rows:
        sid = str(rows[-1].get('session_id') or '')
        ts = max(_row_ts(r) for r in rows)
    return {
        'n_calls': int(n_calls),
        'n_null_result': int(n_null),
        'n_redundant': int(n_red),
        'token_ratio': float(token_ratio),
        'skill_entropy_drop': bool(drop),
        'pmi_proxy_score': float(pmi),
        'pmi_alarm': bool(alarm),
        'status': status,
        'session_id': sid,
        'ts': float(ts),
    }


def remedy_for(stats: dict) -> str:
    status = stats.get('status') or 'ok'
    n_null = int(stats.get('n_null_result') or 0)
    n_red = int(stats.get('n_redundant') or 0)
    drop = bool(stats.get('skill_entropy_drop'))
    if status == 'alarm':
        bits = []
        if n_null:
            bits.append('null results')
        if n_red:
            bits.append('redundant calls')
        if drop:
            bits.append('narrowing skill entropy')
        detail = ', '.join(bits) if bits else 'information-destroying steps'
        return 'Abort the current tool loop (%s); last steps have negative PMI with the goal.' % detail
    if status == 'warn':
        return 'Tool results are repeating or empty; change the query or answer from evidence.'
    return 'Recent tool calls still add information; no PMI destruction alarm.'


def empty_payload(session_id: str = '', ts: float | None = None) -> dict:
    now = time.time() if ts is None else float(ts)
    return {
        'ts': float(now),
        'session_id': str(session_id or ''),
        'n_calls': 0,
        'n_null_result': 0,
        'n_redundant': 0,
        'pmi_proxy_score': 0.0,
        'pmi_alarm': False,
        'skill_entropy_drop': False,
        'remedy': 'No recent tool-call telemetry; PMI monitor idle.',
        'status': 'ok',
    }


def payload_from_stats(stats: dict) -> dict:
    ts = float(stats.get('ts') or 0.0) or time.time()
    body = {
        'ts': float(ts),
        'session_id': str(stats.get('session_id') or ''),
        'n_calls': int(stats.get('n_calls') or 0),
        'n_null_result': int(stats.get('n_null_result') or 0),
        'n_redundant': int(stats.get('n_redundant') or 0),
        'pmi_proxy_score': float(_clip01(stats.get('pmi_proxy_score') or 0.0)),
        'pmi_alarm': bool(stats.get('pmi_alarm')),
        'skill_entropy_drop': bool(stats.get('skill_entropy_drop')),
        'remedy': remedy_for(stats),
        'status': str(stats.get('status') or 'ok'),
    }
    if body['status'] not in ('alarm', 'warn', 'ok'):
        body['status'] = 'alarm' if body['pmi_alarm'] else 'ok'
    return body


def tail_jsonl(path: Path, n: int = JSONL_TAIL) -> list:
    if n <= 0:
        return []
    try:
        if not path.is_file():
            return []
    except OSError:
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
    out = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def group_sessions(rows: list) -> dict:
    groups = defaultdict(list)
    for row in rows:
        sid = str(row.get('session_id') or '')
        if not sid:
            continue
        groups[sid].append(row)
    return groups


def pick_latest_session(groups: dict) -> str:
    best_sid = ''
    best_ts = -1.0
    for sid, rows in groups.items():
        if not rows:
            continue
        ts = max(_row_ts(r) for r in rows)
        if ts > best_ts or (ts == best_ts and sid > best_sid):
            best_ts = ts
            best_sid = sid
    return best_sid


def last_n_calls(rows: list, n: int = SESSION_CALLS) -> list:
    if n <= 0:
        return []
    ordered = sorted(rows, key=_row_ts)
    return ordered[-n:]


def analyze_rows(rows: list) -> dict:
    groups = group_sessions(rows)
    if not groups:
        return empty_payload()
    sid = pick_latest_session(groups)
    window = last_n_calls(groups.get(sid) or [], SESSION_CALLS)
    if not window:
        return empty_payload(session_id=sid)
    stats = score_session(window)
    stats['session_id'] = sid
    return payload_from_stats(stats)


def _posix_write_json(path: Path, payload: dict) -> None:
    """Write JSON via os.write (never json.dump to an open file).

    Snapshot uses tmp + os.replace. A one-line JSONL sibling is written
    with O_APPEND (atomic on Linux for payloads < PIPE_BUF).
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    try:
        body = (json.dumps(payload, indent=2, default=str) + '\n').encode('utf-8')
    except (TypeError, ValueError):
        return
    tmp = path.with_name(path.name + '.tmp')
    fd = -1
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        os.write(fd, body)
        try:
            os.fsync(fd)
        except OSError:
            pass
    except OSError:
        return
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        os.replace(str(tmp), str(path))
    except OSError:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        return
    # POSIX O_APPEND sibling (atomic if line < PIPE_BUF)
    try:
        line = (json.dumps(payload, default=str, separators=(',', ':')) + '\n').encode('utf-8')
        if len(line) > PIPE_BUF:
            line = line[: PIPE_BUF - 1] + b'\n'
        afd = os.open(str(path) + 'l', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(afd, line)
            try:
                os.fsync(afd)
            except OSError:
                pass
        finally:
            os.close(afd)
    except OSError:
        pass


def run(cache: Path | None = None) -> dict:
    try:
        cache = cache or _cache_dir()
        src = (cache / 'turn-behavior.jsonl') if cache is not None else _jsonl_path()
        dest = (cache / 'wrong-turn-pmi.json') if cache is not None else _out_path()
        rows = tail_jsonl(src, JSONL_TAIL)
        payload = analyze_rows(rows)
        _posix_write_json(dest, payload)
        return payload
    except Exception:
        payload = empty_payload()
        payload['remedy'] = 'PMI monitor failed open; treating as idle.'
        try:
            dest = (cache / 'wrong-turn-pmi.json') if cache is not None else _out_path()
            _posix_write_json(dest, payload)
        except Exception:
            pass
        return payload


def _synthetic_rows() -> list:
    """5 redundant + 2 null_result calls (7 rows so last-10 window alarms)."""
    sid = 'self-test-pmi-' + hashlib.sha256(b'wrong-turn-pmi').hexdigest()[:8]
    base = time.time()
    rows = []
    for i in range(2):
        rows.append({
            'ts': base + i,
            'session_id': sid,
            'turn_id': 'n%d' % i,
            'tool_name': 'web_search',
            'skill_entropy': 0.8,
            'success': False,
            'token_estimate': 40,
            'args_hash': 'null%02d' % i,
            'result_len': 0,
            'redundant': False,
            'error_class': 'null_result',
        })
    for i in range(5):
        rows.append({
            'ts': base + 10 + i,
            'session_id': sid,
            'turn_id': 'r%d' % i,
            'tool_name': 'read_file',
            'skill_entropy': 0.8,
            'success': True,
            'token_estimate': 200,
            'args_hash': 'samehash',
            'result_len': 800,
            'redundant': True,
            'error_class': '',
        })
    return rows


def self_test() -> int:
    try:
        rows = _synthetic_rows()
        payload = analyze_rows(rows)
        score = float(payload.get('pmi_proxy_score') or 0.0)
        alarm = bool(payload.get('pmi_alarm'))
        n_red = int(payload.get('n_redundant') or 0)
        n_null = int(payload.get('n_null_result') or 0)
        ok = alarm is True and score > ALARM_THRESH and n_red == 5 and n_null == 2
        # Isolated write must not touch the live cache.
        scratch = Path(os.environ.get('TMPDIR') or '/tmp') / 'wrong-turn-pmi-self-test'
        try:
            scratch.mkdir(parents=True, exist_ok=True)
            _posix_write_json(scratch / 'wrong-turn-pmi.json', payload)
        except Exception:
            pass
        if not ok:
            print('FAIL pmi_alarm=%s pmi_proxy_score=%s n_red=%s n_null=%s payload=%s'
                  % (alarm, score, n_red, n_null, payload), file=sys.stderr)
            return 1
        print('PASS')
        return 0
    except Exception as exc:
        print('FAIL %s' % exc, file=sys.stderr)
        return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--self-test' in argv:
        try:
            return int(self_test())
        except Exception:
            try:
                print('FAIL', file=sys.stderr)
            except Exception:
                pass
            return 1
    try:
        payload = run()
        try:
            sys.stdout.write(json.dumps(payload, default=str) + '\n')
        except Exception:
            pass
        return 0
    except Exception:
        try:
            print('wrong-turn-pmi-monitor: live path failed', file=sys.stderr)
        except Exception:
            pass
        return 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        try:
            sys.exit(1)
        except Exception:
            pass
