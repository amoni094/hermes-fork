#!/usr/bin/env python3
"""merkle-evidence-chain.py — Merkle-linked tamper-evident tool-call log.

chain_hash = sha256(parent_hash + call_id + call_hash + evidence_blob)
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
import sqlite3
import sys
from datetime import datetime, timezone

LIFECYCLE_DB = Path.home() / '.hermes' / 'memory-facts' / 'lifecycle.db'
# Prefer explicit HERMES_HOME base when it is the hermes root (not a profile path).
if 'profiles' not in str(_hermes_base):
    LIFECYCLE_DB = _hermes_base / 'memory-facts' / 'lifecycle.db'

DDL = """
CREATE TABLE IF NOT EXISTS merkle_chain (
  id INTEGER PRIMARY KEY,
  ts TEXT,
  call_id TEXT UNIQUE,
  parent_hash TEXT,
  call_hash TEXT,
  org_id TEXT,
  evidence_blob TEXT,
  chain_hash TEXT
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(s: str) -> str:
    return hashlib.sha256((s or '').encode('utf-8')).hexdigest()


def _blob(evidence_dict) -> str:
    if evidence_dict is None:
        evidence_dict = {}
    if not isinstance(evidence_dict, dict):
        evidence_dict = {'value': evidence_dict}
    return json.dumps(evidence_dict, sort_keys=True, separators=(',', ':'), default=str)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute(DDL)
    conn.commit()
    return conn


def append(call_id, evidence_dict, org_id='local', db_path=None) -> str:
    """Append a Merkle-linked evidence row. Returns chain_hash."""
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    call_id = str(call_id or '')
    if not call_id:
        raise ValueError('call_id required')
    org_id = str(org_id or 'local')
    evidence_blob = _blob(evidence_dict)
    call_hash = _sha256(evidence_blob)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            'SELECT chain_hash FROM merkle_chain ORDER BY id DESC LIMIT 1'
        ).fetchone()
        parent_hash = (row[0] if row and row[0] is not None else '') or ''
        chain_hash = _sha256("\n".join((parent_hash, call_id, call_hash, evidence_blob)))
        ts = _now()
        conn.execute(
            'INSERT INTO merkle_chain '
            '(ts, call_id, parent_hash, call_hash, org_id, evidence_blob, chain_hash) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (ts, call_id, parent_hash, call_hash, org_id, evidence_blob, chain_hash),
        )
        conn.commit()
        return chain_hash
    finally:
        conn.close()


def verify_chain(db_path=None):
    """Return (ok, n_checked, broken_ids)."""
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    if not db_path.exists():
        return True, 0, []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            'SELECT id, call_id, parent_hash, call_hash, evidence_blob, chain_hash '
            'FROM merkle_chain ORDER BY id ASC'
        ).fetchall()
    except sqlite3.OperationalError:
        conn.close()
        return True, 0, []
    conn.close()
    prev = ''
    broken = []
    for _id, call_id, parent_hash, call_hash, evidence_blob, chain_hash in rows:
        parent_hash = parent_hash or ''
        call_id = call_id or ''
        call_hash = call_hash or ''
        evidence_blob = evidence_blob or ''
        chain_hash = chain_hash or ''
        expected = _sha256("\n".join((parent_hash, call_id, call_hash, evidence_blob)))
        if parent_hash != prev or chain_hash != expected:
            broken.append(call_id)
        prev = chain_hash
    return (len(broken) == 0), len(rows), broken


def _self_test() -> int:
    import shutil
    import tempfile
    import uuid
    td = Path(tempfile.mkdtemp(prefix='merkle-chain-' + uuid.uuid4().hex[:8] + '-'))
    db = td / 'lifecycle.db'
    try:
        hashes = []
        for i in range(4):
            h = append('c%d' % i, {'n': i, 'msg': 'ev-%d' % i}, org_id='test', db_path=db)
            hashes.append(h)
            assert isinstance(h, str) and len(h) == 64
        ok, n, broken = verify_chain(db)
        assert ok is True, (ok, n, broken)
        assert n == 4, n
        assert broken == [], broken
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE merkle_chain SET evidence_blob = 'TAMPER' WHERE call_id = 'c1'")
        conn.commit()
        conn.close()
        ok, n, broken = verify_chain(db)
        assert ok is False, (ok, n, broken)
        assert n == 4, n
        assert 'c1' in broken, broken
        print('[merkle-evidence-chain] --self-test PASS')
        return 0
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Merkle-linked tamper-evident tool-call log')
    ap.add_argument('--self-test', action='store_true')
    ap.add_argument('--db', default=None)
    args = ap.parse_args(argv)
    if args.self_test:
        try:
            return _self_test()
        except Exception as exc:
            print('[merkle-evidence-chain] --self-test FAIL: %s' % exc)
            return 1
    db = Path(args.db) if args.db else LIFECYCLE_DB
    try:
        _connect(db).close()
        ok, n, broken = verify_chain(db)
    except Exception as exc:
        print('BROKEN 0 error=%s' % exc)
        return 0
    status = 'OK' if ok else 'BROKEN'
    if ok:
        print('%s %d' % (status, n))
    else:
        print('%s %d broken_ids=%s' % (status, n, json.dumps(broken)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
