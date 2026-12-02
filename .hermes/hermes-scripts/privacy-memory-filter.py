#!/usr/bin/env python3
"""PII detection and redaction report for memory facts (report only)."""
from __future__ import annotations

import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone

OUT_PATH = _hermes_root / 'cache' / 'privacy-pii-report.json'
DB_CANDIDATES = [
    Path.home() / '.hermes' / 'memory-facts' / 'lifecycle.db',
    _hermes_base / 'memory-facts' / 'lifecycle.db',
    _hermes_root / 'memory-facts' / 'lifecycle.db',
]

PATTERNS = [
    ('email', re.compile(r'\b[\w.]+@[\w.]+\b')),
    ('phone', re.compile(r'\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b')),
    ('ip', re.compile(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b')),
    ('credit_card', re.compile(r'\b\d{4}[-.\s]?\d{4}[-.\s]?\d{4}[-.\s]?\d{4}\b')),
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def detect_pii(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for name, rx in PATTERNS:
        if rx.search(text):
            found.append(name)
    return found


def scan_facts(rows: list[tuple]) -> dict:
    pii_facts = []
    for fact_id, fact_text in rows:
        types = detect_pii(str(fact_text or ''))
        if types:
            pii_facts.append({'fact_id': str(fact_id), 'pii_types': types})
    return {
        'ts': _now_iso(),
        'n_facts_checked': len(rows),
        'n_pii_detected': len(pii_facts),
        'pii_facts': pii_facts,
    }


def _resolve_db() -> Path | None:
    for p in DB_CANDIDATES:
        try:
            if p.exists():
                return p
        except OSError:
            continue
    return None


def load_rows(db_path: Path | None = None) -> list[tuple]:
    path = db_path if db_path is not None else _resolve_db()
    if path is None:
        return []
    try:
        conn = sqlite3.connect(str(path), timeout=30)
        try:
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='fact_lifecycle'"
            )
            if cur.fetchone() is None:
                return []
            rows = conn.execute(
                'SELECT memory_id, fact_text FROM fact_lifecycle'
            ).fetchall()
            return [(r[0], r[1]) for r in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _self_test() -> int:
    rows = [
        ('f-email', 'Contact alice.smith@example.com for follow-up'),
        ('f-phone', 'Call 555-123-4567 during business hours'),
        ('f-clean', 'The sky is blue and the ocean is wide'),
    ]
    out = scan_facts(rows)
    by = {p['fact_id']: p['pii_types'] for p in out['pii_facts']}
    assert out['n_facts_checked'] == 3, out
    assert out['n_pii_detected'] == 2, out
    assert 'email' in by['f-email'], by
    assert 'phone' in by['f-phone'], by
    assert 'f-clean' not in by, by
    assert detect_pii('') == []
    assert detect_pii('no pii here') == []
    print(json.dumps({'self_test': 'ok', 'pii_facts': out['pii_facts']}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='PII detection report for memory facts')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    try:
        rows = load_rows()
        out = scan_facts(rows)
        _atomic_write(OUT_PATH, out)
        print(json.dumps({
            'ts': out['ts'],
            'n_facts_checked': out['n_facts_checked'],
            'n_pii_detected': out['n_pii_detected'],
        }))
    except Exception as exc:
        print(json.dumps({'ts': _now_iso(), 'error': str(exc), 'n_facts_checked': 0}), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
