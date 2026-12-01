#!/usr/bin/env python3
"""lifecycle-db-extender.py — episode DAG + step snapshots + stuck-job detector."""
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
import time
from datetime import datetime, timezone

LIFECYCLE_DB = Path.home() / '.hermes' / 'memory-facts' / 'lifecycle.db'
if 'profiles' not in str(_hermes_base):
    LIFECYCLE_DB = _hermes_base / 'memory-facts' / 'lifecycle.db'

LIVE_DIR = _hermes_root / 'cache' / 'delegation' / 'live'
STUCK_PATH = _hermes_root / 'cache' / 'stuck-jobs.json'
STUCK_AGE_S = 2 * 3600
TASK_RE = re.compile(r'^task-(\d+)\.log$')

DDL_EDGES = """
CREATE TABLE IF NOT EXISTS episode_dag_edges (
  id INTEGER PRIMARY KEY,
  ts TEXT,
  parent_episode_id TEXT,
  child_episode_id TEXT,
  edge_type TEXT,
  weight REAL
)
"""
DDL_SNAPS = """
CREATE TABLE IF NOT EXISTS step_state_snapshots (
  id INTEGER PRIMARY KEY,
  ts TEXT,
  episode_id TEXT,
  step_index INTEGER,
  state_json TEXT,
  vector_clock TEXT
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    return conn


def _cols(conn: sqlite3.Connection, table: str) -> set:
    return {r[1] for r in conn.execute('PRAGMA table_info(%s)' % table).fetchall()}


def ensure_schema(db_path) -> None:
    conn = _connect(Path(db_path))
    try:
        conn.execute(DDL_EDGES)
        conn.execute(DDL_SNAPS)
        edge_need = [('ts', 'TEXT'), ('parent_episode_id', 'TEXT'),
                     ('child_episode_id', 'TEXT'), ('edge_type', 'TEXT'),
                     ('weight', 'REAL')]
        snap_need = [('ts', 'TEXT'), ('episode_id', 'TEXT'),
                     ('step_index', 'INTEGER'), ('state_json', 'TEXT'),
                     ('vector_clock', 'TEXT')]
        ecols = _cols(conn, 'episode_dag_edges')
        for name, typ in edge_need:
            if name not in ecols:
                conn.execute('ALTER TABLE episode_dag_edges ADD COLUMN %s %s' % (name, typ))
        scols = _cols(conn, 'step_state_snapshots')
        for name, typ in snap_need:
            if name not in scols:
                conn.execute('ALTER TABLE step_state_snapshots ADD COLUMN %s %s' % (name, typ))
        conn.commit()
    finally:
        conn.close()


def insert_edge(db_path, parent, child, edge_type='delegation', weight=1.0, ts=None) -> bool:
    """Insert DAG edge if missing. Returns True if a row was inserted."""
    ensure_schema(db_path)
    ts = ts or _now()
    conn = _connect(Path(db_path))
    try:
        cols = _cols(conn, 'episode_dag_edges')
        exists = conn.execute(
            'SELECT 1 FROM episode_dag_edges '
            'WHERE parent_episode_id = ? AND child_episode_id = ? LIMIT 1',
            (parent, child),
        ).fetchone()
        if exists:
            return False
        fields = ['parent_episode_id', 'child_episode_id']
        values = [parent, child]
        if 'ts' in cols:
            fields.append('ts'); values.append(ts)
        if 'edge_type' in cols:
            fields.append('edge_type'); values.append(edge_type)
        if 'weight' in cols:
            fields.append('weight'); values.append(float(weight))
        placeholders = ','.join('?' * len(fields))
        conn.execute(
            'INSERT INTO episode_dag_edges (%s) VALUES (%s)' % (','.join(fields), placeholders),
            values,
        )
        conn.commit()
        return True
    finally:
        conn.close()


def insert_snapshot(db_path, episode_id, step_index, state_json, vector_clock='', ts=None) -> None:
    ensure_schema(db_path)
    ts = ts or _now()
    if not isinstance(state_json, str):
        state_json = json.dumps(state_json, default=str)
    conn = _connect(Path(db_path))
    try:
        cols = _cols(conn, 'step_state_snapshots')
        fields = ['episode_id']
        values = [episode_id]
        if 'ts' in cols:
            fields.append('ts'); values.append(ts)
        if 'step_index' in cols:
            fields.append('step_index'); values.append(int(step_index))
        if 'step_num' in cols:
            fields.append('step_num'); values.append(int(step_index))
        if 'state_json' in cols:
            fields.append('state_json'); values.append(state_json)
        if 'vector_clock' in cols:
            fields.append('vector_clock'); values.append(vector_clock or '')
        if 'timestamp' in cols and 'ts' not in cols:
            fields.append('timestamp'); values.append(ts)
        placeholders = ','.join('?' * len(fields))
        conn.execute(
            'INSERT INTO step_state_snapshots (%s) VALUES (%s)' % (','.join(fields), placeholders),
            values,
        )
        conn.commit()
    finally:
        conn.close()


def populate_edges_from_live(db_path, live_dir) -> int:
    live_dir = Path(live_dir)
    if not live_dir.exists():
        return 0
    n = 0
    try:
        dirs = list(live_dir.iterdir())
    except OSError:
        return 0
    for d in dirs:
        try:
            if not d.is_dir():
                continue
        except OSError:
            continue
        parent = d.name
        try:
            logs = list(d.glob('task-*.log'))
        except OSError:
            continue
        for log in logs:
            m = TASK_RE.match(log.name)
            if not m:
                continue
            child = 'task-%s' % m.group(1)
            if insert_edge(db_path, parent, child, 'delegation', 1.0):
                n += 1
    return n


def detect_stuck_jobs(live_dir, now=None):
    live_dir = Path(live_dir)
    now = time.time() if now is None else float(now)
    stuck = []
    if not live_dir.exists():
        return stuck
    try:
        dirs = list(live_dir.iterdir())
    except OSError:
        return stuck
    for d in dirs:
        try:
            if not d.is_dir():
                continue
            logs = list(d.glob('task-*.log'))
        except OSError:
            continue
        for log in logs:
            try:
                mtime = log.stat().st_mtime
            except OSError:
                continue
            if (now - mtime) <= STUCK_AGE_S:
                continue
            try:
                text = log.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            terminal = False
            for line in text.splitlines():
                low = line.lower()
                if 'completed' in low or 'failed' in low:
                    terminal = True
                    break
            if terminal:
                continue
            stuck.append({
                'delegation': d.name,
                'task': log.name,
                'path': str(log),
                'mtime': mtime,
                'age_hours': round((now - mtime) / 3600.0, 3),
                'status': 'STUCK',
            })
    return stuck


def _atomic_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2) + '\n', encoding='utf-8')
    os.replace(str(tmp), str(path))


def write_stuck_jobs(stuck, dest=None) -> Path:
    dest = Path(dest) if dest is not None else STUCK_PATH
    payload = {
        'ts': _now(),
        'count': len(stuck),
        'jobs': stuck,
    }
    _atomic_write(dest, payload)
    return dest


def _self_test() -> int:
    import shutil
    import tempfile
    import uuid
    td = Path(tempfile.mkdtemp(prefix='lc-ext-' + uuid.uuid4().hex[:8] + '-'))
    try:
        db = td / 'lifecycle.db'
        ensure_schema(db)
        conn = sqlite3.connect(str(db))
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()
        assert 'episode_dag_edges' in names, names
        assert 'step_state_snapshots' in names, names
        insert_edge(db, 'deleg_a', 'task-0', 'delegation', 1.0)
        insert_edge(db, 'deleg_a', 'task-1', 'delegation', 0.5)
        insert_snapshot(db, 'deleg_a', 0, {'k': 'v'}, vector_clock='1')
        conn = sqlite3.connect(str(db))
        n_edges = conn.execute('SELECT COUNT(*) FROM episode_dag_edges').fetchone()[0]
        n_snaps = conn.execute('SELECT COUNT(*) FROM step_state_snapshots').fetchone()[0]
        conn.close()
        assert n_edges == 2, n_edges
        assert n_snaps == 1, n_snaps

        live = td / 'live'
        d = live / 'deleg_synth'
        d.mkdir(parents=True)
        old = d / 'task-0.log'
        old.write_text('still running, no terminal status\n', encoding='utf-8')
        done = d / 'task-1.log'
        done.write_text('final | status=completed\n', encoding='utf-8')
        now = time.time()
        os.utime(old, (now - 3 * 3600, now - 3 * 3600))
        os.utime(done, (now - 3 * 3600, now - 3 * 3600))
        stuck = detect_stuck_jobs(live, now=now)
        ids = {s['task'] for s in stuck}
        assert 'task-0.log' in ids, stuck
        assert 'task-1.log' not in ids, stuck
        dest = td / 'stuck-jobs.json'
        write_stuck_jobs(stuck, dest)
        parsed = json.loads(dest.read_text(encoding='utf-8'))
        assert parsed['count'] == 1, parsed
        assert parsed['jobs'][0]['status'] == 'STUCK'
        print('[lifecycle-db-extender] --self-test PASS')
        return 0
    finally:
        shutil.rmtree(td, ignore_errors=True)


def run(db_path=None, live_dir=None, stuck_path=None) -> dict:
    db_path = Path(db_path) if db_path is not None else LIFECYCLE_DB
    live_dir = Path(live_dir) if live_dir is not None else LIVE_DIR
    stuck_path = Path(stuck_path) if stuck_path is not None else STUCK_PATH
    try:
        ensure_schema(db_path)
    except Exception as exc:
        return {'status': 'error', 'reason': 'schema: %s' % exc}
    added = 0
    try:
        added = populate_edges_from_live(db_path, live_dir)
    except Exception:
        added = 0
    stuck = []
    try:
        stuck = detect_stuck_jobs(live_dir)
    except Exception:
        stuck = []
    try:
        write_stuck_jobs(stuck, stuck_path)
    except Exception:
        pass
    return {
        'status': 'ok',
        'edges_added': added,
        'stuck_count': len(stuck),
        'stuck_path': str(stuck_path),
        'db': str(db_path),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    ap.add_argument('--db', default=None)
    ap.add_argument('--live-dir', default=None)
    ap.add_argument('--stuck-path', default=None)
    args = ap.parse_args(argv)
    if args.self_test:
        try:
            return _self_test()
        except Exception as exc:
            print('[lifecycle-db-extender] --self-test FAIL: %s' % exc)
            return 1
    out = run(db_path=args.db, live_dir=args.live_dir, stuck_path=args.stuck_path)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
