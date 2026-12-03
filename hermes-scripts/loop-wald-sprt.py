#!/usr/bin/env python3
"""loop-wald-sprt.py — Wald SPRT wrong-turn halter for spinning tool sequences.

H0: p_redundant = P0 = 0.1 (acceptable) vs H1: p_redundant = P1 = 0.4 (alarming).
Observation X=1 is redundant/wrong-turn; X=0 is productive.
LLR >= A → ABANDON (spinning alarm); LLR <= B → EXPLOIT (clear alarm); else CONTINUE.

Source: Wald (1945) Sequential Analysis. Truncation policy: sprt-truncation-gate.py
(same directory) — open-ended CONTINUE is bounded by the 50-call window, not N_max promote.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

# Redundancy rate hypotheses (not routing success). Distinct from routing-wald-sprt.
P0 = 0.1
P1 = 0.4
ALPHA = 0.05
BETA = 0.10
EPS = 1e-12
JSONL_TAIL = 400
SESSION_CALLS = 50
DUP_WINDOW = 20
OUT_NAME = 'loop-wald-sprt-alarm.json'


def _cache_dir() -> Path:
    override = os.environ.get('HERMES_CACHE_DIR', '').strip()
    p = Path(override) if override else (_hermes_root / 'cache')
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2, default=str) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def _clip_p(p: float) -> float:
    return min(1.0 - EPS, max(EPS, float(p)))


def thresholds(alpha: float = ALPHA, beta: float = BETA) -> tuple[float, float]:
    A = math.log((1.0 - beta) / max(alpha, EPS))
    B = math.log(beta / max(1.0 - alpha, EPS))
    return A, B


def bernoulli_loglr(redundant: float, productive: float, p0: float = P0, p1: float = P1) -> float:
    """LLR for H0: p=p0 vs H1: p=p1 where p = P(redundant=1)."""
    r = max(0.0, float(redundant))
    s = max(0.0, float(productive))
    p0, p1 = _clip_p(p0), _clip_p(p1)
    return r * math.log(p1 / p0) + s * math.log((1.0 - p1) / (1.0 - p0))


def _truthy_redundant(v) -> bool:
    if v is True or v == 1:
        return True
    if v is False or v == 0 or v is None:
        return False
    if isinstance(v, str):
        return v.strip().lower() in ('true', '1', 'yes')
    return bool(v)


def _tail_jsonl(path: Path, n: int) -> list[dict]:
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


def _redundant_flags(rows: list[dict]) -> list[bool]:
    """Per-row redundant observation. Prefer `redundant`; else last-20 tool(+args) dup."""
    recent: deque[tuple[str, str]] = deque(maxlen=DUP_WINDOW)
    flags: list[bool] = []
    for rec in rows:
        name = str(rec.get('tool_name') or rec.get('name') or '')
        ah = str(rec.get('args_hash') or '')
        if 'redundant' in rec:
            flag = _truthy_redundant(rec.get('redundant'))
        elif ah:
            flag = (name, ah) in recent
        else:
            flag = bool(name) and any(k[0] == name for k in recent)
        flags.append(bool(flag))
        recent.append((name, ah))
    return flags


def decide_from_flags(flags: list[bool], session_id: str = '') -> dict:
    A, B = thresholds()
    n_red = sum(1 for x in flags if x)
    n_prod = sum(1 for x in flags if not x)
    n = len(flags)
    llr = bernoulli_loglr(n_red, n_prod) if n else 0.0
    if n == 0:
        decision = 'CONTINUE'
    elif llr >= A:
        decision = 'ABANDON'
    elif llr <= B:
        decision = 'EXPLOIT'
    else:
        decision = 'CONTINUE'
    return {
        'ts': _now_iso(),
        'session_id': session_id,
        'llr': round(llr, 6),
        'A': round(A, 6),
        'B': round(B, 6),
        'decision': decision,
        'n_calls': n,
        'redundant_count': n_red,
        'productive_count': n_prod,
        'alarm': decision == 'ABANDON',
        'p0': P0,
        'p1': P1,
        'alpha': ALPHA,
        'beta_err': BETA,
    }


def analyze(cache: Path) -> dict:
    rows = _tail_jsonl(cache / 'turn-behavior.jsonl', JSONL_TAIL)
    session_id = ''
    for rec in reversed(rows):
        sid = rec.get('session_id')
        if sid:
            session_id = str(sid)
            break
    if not session_id:
        return decide_from_flags([], '')
    sess = [r for r in rows if str(r.get('session_id') or '') == session_id][-SESSION_CALLS:]
    return decide_from_flags(_redundant_flags(sess), session_id)


def run(cache: Path | None = None) -> dict:
    cache = cache or _cache_dir()
    try:
        result = analyze(cache)
    except Exception:
        result = decide_from_flags([], '')
        result['error'] = 'shadow_path_failed'
    try:
        _atomic_write_json(cache / OUT_NAME, result)
    except Exception:
        pass
    return result


def self_test() -> dict:
    failures: list[str] = []
    A, B = thresholds()
    try:
        assert A > 0 and B < 0, (A, B)
        # ~log(18) and log(0.10/0.95)
        assert abs(A - math.log(0.90 / 0.05)) < 1e-9
        assert abs(B - math.log(0.10 / 0.95)) < 1e-9
    except Exception as e:
        failures.append(f'thresholds: {e}')

    try:
        # Known 2-cycle without `redundant` field → fallback dups → ABANDON
        cycle_rows = []
        for i in range(24):
            cycle_rows.append({
                'session_id': 'cycle-sess',
                'tool_name': 'web_search' if i % 2 == 0 else 'web_extract',
                'args_hash': 'same-query',
            })
        flags = _redundant_flags(cycle_rows)
        d = decide_from_flags(flags, 'cycle-sess')
        assert d['decision'] == 'ABANDON', d
        assert d['redundant_count'] >= 20, d
        assert d['alarm'] is True
    except Exception as e:
        failures.append(f'cycle_abandon: {e}')

    try:
        # Explicit redundant=True stream
        red = [{'session_id': 'r', 'tool_name': 't', 'redundant': True} for _ in range(12)]
        d = decide_from_flags(_redundant_flags(red), 'r')
        assert d['decision'] == 'ABANDON', d
    except Exception as e:
        failures.append(f'explicit_redundant: {e}')

    try:
        # Productive stream → EXPLOIT
        prod = [{'session_id': 'p', 'tool_name': 't', 'redundant': False} for _ in range(20)]
        d = decide_from_flags(_redundant_flags(prod), 'p')
        assert d['decision'] == 'EXPLOIT', d
        assert d['alarm'] is False
    except Exception as e:
        failures.append(f'productive_exploit: {e}')

    try:
        d = decide_from_flags([], '')
        assert d['decision'] == 'CONTINUE', d
        assert d['n_calls'] == 0
    except Exception as e:
        failures.append(f'empty: {e}')

    try:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            lines = []
            lines.append('{not json')
            lines.append(json.dumps({'session_id': 'old', 'tool_name': 'a', 'redundant': False}))
            for i in range(16):
                lines.append(json.dumps({
                    'session_id': 'spin',
                    'tool_name': 'search' if i % 2 == 0 else 'extract',
                    'args_hash': 'q',
                }))
            (cache / 'turn-behavior.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')
            r = run(cache=cache)
            assert r['session_id'] == 'spin', r
            assert r['decision'] == 'ABANDON', r
            outp = cache / OUT_NAME
            assert outp.is_file()
            loaded = json.loads(outp.read_text(encoding='utf-8'))
            assert loaded['decision'] == 'ABANDON'
            assert 'llr' in loaded and 'A' in loaded and 'B' in loaded
            assert loaded['n_calls'] == 16
    except Exception as e:
        failures.append(f'io_cycle: {e}')

    try:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            r = run(cache=cache)
            assert r['decision'] == 'CONTINUE', r
            assert (cache / OUT_NAME).is_file()
            json.loads((cache / OUT_NAME).read_text(encoding='utf-8'))
    except Exception as e:
        failures.append(f'missing_jsonl: {e}')

    try:
        long_name = 't' * 12000
        rows = [{'session_id': 'L', 'tool_name': long_name, 'redundant': False} for _ in range(8)]
        d = decide_from_flags(_redundant_flags(rows), 'L')
        assert d['decision'] in ('CONTINUE', 'EXPLOIT', 'ABANDON')
        assert d['n_calls'] == 8
    except Exception as e:
        failures.append(f'long_input: {e}')

    return {
        'self_test': 'PASS' if not failures else 'FAIL',
        'n_failures': len(failures),
        'failures': failures,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description='Wald SPRT wrong-turn halter')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r, indent=2))
        sys.exit(0 if r['self_test'] == 'PASS' else 1)
    try:
        print(json.dumps(run(), indent=2))
    except Exception:
        # Fail-open: never break cron / live agent path.
        fallback = decide_from_flags([], '')
        fallback['error'] = 'shadow_path_failed'
        try:
            print(json.dumps(fallback, indent=2))
        except Exception:
            print('{"decision":"CONTINUE","error":"shadow_path_failed"}')
        sys.exit(0)


if __name__ == '__main__':
    main()
