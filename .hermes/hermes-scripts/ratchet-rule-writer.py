#!/usr/bin/env python3
"""Ratchet Doctrine: failure-triggered rule creation with provenance.

Requires: cron/output
Produces: ratchet-rules.json
"""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import hashlib
import json
import re
import sys
import tempfile
import uuid
from datetime import datetime, timezone, timedelta

OUTPUT_DIR = _hermes_root / 'cron' / 'output'
CACHE = _hermes_root / 'cache'
RULES_PATH = CACHE / 'ratchet-rules.json'
LOOKBACK_DAYS = 7
_ERR_RE = re.compile(r'(ERROR|FAIL|FAILED|Exception|Traceback|exit(?:ed)? with code\s+[1-9])')
_WS_RE = re.compile(r'\s+')
_HEX_RE = re.compile(r'\b[0-9a-f]{8,}\b', re.IGNORECASE)
_TS_RE = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[^\s]*')


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def normalize_error(text: str) -> str:
    s = text.strip()
    s = _TS_RE.sub('<ts>', s)
    s = _HEX_RE.sub('<id>', s)
    s = _WS_RE.sub(' ', s)
    return s.lower()[:400]


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalize_error(text).encode('utf-8')).hexdigest()


def suggest_rule(error_pattern: str) -> str:
    m = re.search(r"ModuleNotFoundError: No module named ['\"]([^'\"]+)['\"]", error_pattern)
    if m:
        return "Never call %s without installing the module" % m.group(1)
    m = re.search(r"FileNotFoundError:.*?['\"]([^'\"]+)['\"]", error_pattern)
    if m:
        return "Never call a script without ensuring %s exists" % m.group(1)
    m = re.search(r"NameError: name ['\"]([^'\"]+)['\"]", error_pattern)
    if m:
        return "Never call %s without defining it first" % m.group(1)
    m = re.search(r"exit(?:ed)? with code\s+(\d+)", error_pattern, re.IGNORECASE)
    if m:
        return "Never ignore non-zero exit code %s without a matching guard" % m.group(1)
    token = re.search(r'\b([a-zA-Z][\w.-]{3,})\b', error_pattern)
    x = token.group(1) if token else 'this step'
    snippet = _WS_RE.sub(' ', error_pattern).strip()[:80]
    return "Never call %s without handling: %s" % (x, snippet)


def _parse_exit_code(text: str) -> int | None:
    m = re.search(r'exit(?:ed)? with code\s+(\d+)', text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r'\*\*Status:\*\*\s*(\w+)', text)
    if m and m.group(1).lower() in ('error', 'fail', 'failed'):
        return 1
    return None


def _first_error_line(text: str) -> str | None:
    for line in text.splitlines():
        if _ERR_RE.search(line):
            return line.strip()
    return None


def iter_recent_logs(output_dir: Path, now: datetime | None = None) -> list[Path]:
    now = now or _now()
    cutoff = now - timedelta(days=LOOKBACK_DAYS)
    found: list[Path] = []
    if not output_dir.exists():
        return found
    try:
        for p in output_dir.rglob('*'):
            if not p.is_file():
                continue
            if p.suffix.lower() not in ('.md', '.txt', '.log', ''):
                continue
            try:
                mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if mtime >= cutoff:
                found.append(p)
    except OSError:
        return found
    return found


def extract_failures(output_dir: Path, now: datetime | None = None) -> list[dict]:
    events = []
    for p in iter_recent_logs(output_dir, now=now):
        try:
            text = p.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        exit_code = _parse_exit_code(text)
        err_line = _first_error_line(text)
        failed = (exit_code is not None and exit_code != 0) or err_line is not None
        if not failed:
            continue
        pattern = err_line or ('exited with code %s' % exit_code)
        events.append({
            'path': str(p),
            'error_pattern': pattern,
            'fingerprint': fingerprint(pattern),
            'suggested_rule': suggest_rule(pattern),
        })
    return events


def load_rules(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        rules = data.get('rules', data) if isinstance(data, dict) else data
        if isinstance(rules, list):
            return [r for r in rules if isinstance(r, dict)]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def merge_rules(existing: list[dict], events: list[dict], now_iso: str) -> list[dict]:
    by_fp: dict[str, dict] = {}
    for r in existing:
        fp = r.get('fingerprint')
        if fp:
            by_fp[fp] = dict(r)
    for ev in events:
        fp = ev['fingerprint']
        if fp in by_fp:
            rec = by_fp[fp]
            rec['occurrence_count'] = int(rec.get('occurrence_count') or 0) + 1
            rec['error_pattern'] = ev['error_pattern']
            rec['suggested_rule'] = ev['suggested_rule']
        else:
            by_fp[fp] = {
                'fingerprint': fp,
                'error_pattern': ev['error_pattern'],
                'first_seen': now_iso,
                'occurrence_count': 1,
                'suggested_rule': ev['suggested_rule'],
            }
    return sorted(by_fp.values(), key=lambda r: (-int(r.get('occurrence_count') or 0), r.get('fingerprint', '')))


def write_rules(output_dir: Path | None = None, out_path: Path | None = None) -> dict:
    output_dir = Path(output_dir) if output_dir is not None else OUTPUT_DIR
    out_path = Path(out_path) if out_path is not None else RULES_PATH
    events = extract_failures(output_dir)
    existing = load_rules(out_path)
    rules = merge_rules(existing, events, _now_iso())
    result = {'ts': _now_iso(), 'rules': rules}
    _atomic_write(out_path, result)
    return result


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='rrw-%s-' % uuid.uuid4().hex[:8]))
    try:
        logdir = td / 'output' / 'job1'
        logdir.mkdir(parents=True)
        (logdir / 'fail.md').write_text(
            '# Cron Job\n**Status:** error\nERROR: ModuleNotFoundError: No module named \'anthropic\'\n'
            'Script exited with code 1\n',
            encoding='utf-8',
        )
        out = td / 'ratchet-rules.json'
        r = write_rules(output_dir=td / 'output', out_path=out)
        assert r['rules'], 'no rules extracted'
        rule = r['rules'][0]
        assert rule['fingerprint']
        assert 'ERROR' in rule['error_pattern'] or 'ModuleNotFound' in rule['error_pattern']
        assert rule['occurrence_count'] >= 1
        assert rule['suggested_rule'].startswith('Never ')
        assert out.exists()
        print('[ratchet-rule-writer] --self-test PASS')
        return 0
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        try:
            sys.exit(_self_test())
        except Exception as exc:
            print('[ratchet-rule-writer] --self-test FAIL: %s' % exc)
            sys.exit(1)
    try:
        r = write_rules()
        print(json.dumps({'ts': r['ts'], 'n_rules': len(r['rules'])}))
    except Exception as exc:
        print('[ratchet-rule-writer] error: %s' % exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
