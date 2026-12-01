#!/usr/bin/env python3
"""Structured handoff doc with negative-result logging.

Requires: cron/output
Produces: session-handoff-latest.md
"""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import re
import sys
import tempfile
import uuid
from datetime import datetime, timezone

OUTPUT_DIR = _hermes_root / 'cron' / 'output'
PENDING_DIR = _hermes_root / 'cache' / 'research' / 'pending'
CACHE = _hermes_root / 'cache'
HANDOFF_PATH = CACHE / 'session-handoff-latest.md'
SECTIONS = ('## Status', '## What worked', '## What failed', '## Next steps', '## Negative results')


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(str(tmp), str(path))


def newest_log(output_dir: Path) -> Path | None:
    if not output_dir.exists():
        return None
    newest = None
    newest_mtime = -1.0
    try:
        for p in output_dir.rglob('*'):
            if not p.is_file():
                continue
            if p.suffix.lower() not in ('.md', '.txt', '.log', ''):
                continue
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt > newest_mtime:
                newest_mtime = mt
                newest = p
    except OSError:
        return None
    return newest


def _lines_matching(text: str, pattern: re.Pattern) -> list[str]:
    out = []
    for line in text.splitlines():
        if pattern.search(line):
            s = line.strip()
            if s:
                out.append(s)
    return out


def load_pending(pending_dir: Path) -> list[str]:
    items = []
    if not pending_dir.exists():
        return items
    try:
        paths = sorted(pending_dir.glob('*.json'))[:40]
    except OSError:
        return items
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        title = data.get('title') or data.get('artifact_name') or data.get('target') or p.name
        status = data.get('status') or data.get('recommendation') or ''
        items.append('- %s (%s)' % (title, status) if status else '- %s' % title)
    return items


def parse_log(text: str) -> dict:
    worked = _lines_matching(text, re.compile(r'(PASS|\u2713|ok\b|success)', re.IGNORECASE))
    failed = _lines_matching(text, re.compile(r'(ERROR|FAIL|Traceback|exit(?:ed)? with code\s+[1-9])', re.IGNORECASE))
    skipped = _lines_matching(text, re.compile(r'\bSKIP(?:ped)?\b', re.IGNORECASE))
    status = 'unknown'
    m = re.search(r'\*\*Status:\*\*\s*(\S+)', text)
    if m:
        status = m.group(1)
    elif failed:
        status = 'failed'
    elif worked:
        status = 'ok'
    return {
        'status': status,
        'worked': worked[:30],
        'failed': failed[:30],
        'skipped': skipped[:30],
    }


def render_handoff(parsed: dict, pending: list[str], source: str) -> str:
    def _bullets(xs, empty):
        if not xs:
            return empty
        return '\n'.join('- %s' % x for x in xs)

    parts = [
        '# Session handoff',
        '',
        'Source: `%s`' % source,
        'Written: %s' % _now_iso(),
        '',
        '## Status',
        parsed.get('status') or 'unknown',
        '',
        '## What worked',
        _bullets(parsed.get('worked') or [], '- (none recorded)'),
        '',
        '## What failed',
        _bullets(parsed.get('failed') or [], '- (none recorded)'),
        '',
        '## Next steps',
        _bullets(pending, '- (no pending items)'),
        '',
        '## Negative results',
        _bullets(parsed.get('skipped') or [], '- (none recorded)'),
        '',
    ]
    return '\n'.join(parts)


def write_handoff(
    output_dir: Path | None = None,
    pending_dir: Path | None = None,
    out_path: Path | None = None,
    log_text: str | None = None,
    source: str = '',
) -> Path:
    output_dir = Path(output_dir) if output_dir is not None else OUTPUT_DIR
    pending_dir = Path(pending_dir) if pending_dir is not None else PENDING_DIR
    out_path = Path(out_path) if out_path is not None else HANDOFF_PATH
    src = source
    text = log_text
    if text is None:
        log = newest_log(output_dir)
        if log is None:
            text = ''
            src = src or '(no cron output log found)'
        else:
            try:
                text = log.read_text(encoding='utf-8', errors='replace')
            except OSError:
                text = ''
            src = src or str(log)
    parsed = parse_log(text or '')
    pending = load_pending(pending_dir)
    md = render_handoff(parsed, pending, src)
    _atomic_write_text(out_path, md)
    return out_path


def _self_test() -> int:
    td = Path(tempfile.mkdtemp(prefix='shw-%s-' % uuid.uuid4().hex[:8]))
    try:
        logdir = td / 'output' / 'job1'
        logdir.mkdir(parents=True)
        pend = td / 'pending'
        pend.mkdir()
        (logdir / 'run.md').write_text(
            '# Cron Job\n**Status:** error\nPASS stage-a\nERROR boom failed\nSKIP stage-c reason: budget\n',
            encoding='utf-8',
        )
        (pend / 'item.json').write_text(json.dumps({'title': 'do-next', 'status': 'pending'}), encoding='utf-8')
        out = td / 'session-handoff-latest.md'
        path = write_handoff(output_dir=td / 'output', pending_dir=pend, out_path=out)
        body = path.read_text(encoding='utf-8')
        for sec in SECTIONS:
            assert sec in body, 'missing section %s' % sec
        assert 'ERROR boom failed' in body
        assert 'do-next' in body
        assert 'SKIP' in body
        print('[session-handoff-writer] --self-test PASS')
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
            print('[session-handoff-writer] --self-test FAIL: %s' % exc)
            sys.exit(1)
    try:
        path = write_handoff()
        print('[session-handoff-writer] wrote %s' % path)
    except Exception as exc:
        print('[session-handoff-writer] error: %s' % exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
