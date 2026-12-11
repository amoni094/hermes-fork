"""tool-output-index — intercept large tool outputs via transform_tool_result.

Stores full text in a session-scoped SQLite FTS5 index (Porter + trigram) and
returns only BM25+RRF top chunks plus a retrieval hint. Wyner-Ziv / rate-
distortion: the agent rarely needs the verbatim dump, only the query-relevant
parts.

Fail-open: exceptions never propagate. Skip returns None so first-string-wins
does not shadow later transform_tool_result plugins (billion-context CCR).
Replacement returns a str.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

try:
    from hermes_constants import get_hermes_home
except ImportError:

    def get_hermes_home() -> Path:
        hh = os.environ.get("HERMES_HOME", "").strip()
        if hh:
            return Path(hh).expanduser()
        return Path.home() / ".hermes"  # health: allow HX001 -- standalone plugin fallback

logger = logging.getLogger("tool-output-index")

ISS_GAIN = 0.05

REPLACE_TRIGGER = 4096
READ_FILE_SKIP_BELOW = 8192
SNIPPET_MAX = 800
MAX_CHUNKS_RETURNED = 3
RRF_K = 60
ADVISORY_ONLY = False
SKIP_CODE_SESSIONS = True

_MAX_INDEX_CHARS = 512 * 1024
_MAX_CHUNKS_STORED = 128
_CHUNK_MAX = 4096
_FTS_TOKEN_LIMIT = 32
_JSON_ERROR_PARSE_CAP = 256 * 1024

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]{2,}")
_TOP_ERROR_RE = re.compile(r'^\s*\{\s*(?:"error"\s*:|\'error\'\s*:)')

_conns: dict[str, sqlite3.Connection] = {}
_locks: dict[str, threading.Lock] = {}
_trigram_ok: dict[str, bool] = {}
_schema_ready: dict[str, bool] = {}
_meta_lock = threading.Lock()

_READ_FILE_TOOLS = frozenset({"read_file"})


def _profile_root() -> Path:
    base = get_hermes_home()
    if base.parent.name == "profiles":
        return base
    profile = os.environ.get("HERMES_PROFILE", "fork").strip() or "fork"
    return base / "profiles" / profile


def _db_path() -> Path:
    return _profile_root() / "cache" / "tool-index.db"


def _session_type(session_id: str) -> str:
    """Return 'code' | 'research' | 'mixed' | 'unknown'."""
    p = _profile_root() / "cache" / "last-session-type.json"
    if not p.exists():
        return "unknown"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if session_id and data.get("session_id") == session_id:
            return str(data.get("label") or "unknown")
    except Exception:  # health: allow BLE001 -- fail-open session-type read
        logger.debug("tool-output-index: session-type read failed", exc_info=True)
        return "unknown"
    return "unknown"


def _coerce_text(result: Any) -> str | None:
    """UTF-8 text for indexing, or None if binary / unusable."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, memoryview):
        result = result.tobytes()
    if isinstance(result, bytearray):
        result = bytes(result)
    if isinstance(result, bytes):
        sample = result[:4096]
        if b"\x00" in sample:
            return None
        return result.decode("utf-8", errors="replace")
    if isinstance(result, dict):
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception:  # health: allow BLE001 -- fail-open json.dumps
            logger.debug("tool-output-index: dict coerce failed", exc_info=True)
            return str(result)
    try:
        return str(result)
    except Exception:  # health: allow BLE001 -- fail-open str()
        logger.debug("tool-output-index: str coerce failed", exc_info=True)
        return None


def _has_top_level_error(result: Any, text: str) -> bool:
    if isinstance(result, dict) and "error" in result:
        return True
    stripped = text.lstrip() if text else ""
    if not stripped.startswith("{"):
        return False
    if _TOP_ERROR_RE.match(stripped):
        return True
    sample = stripped if len(stripped) <= _JSON_ERROR_PARSE_CAP else stripped[:_JSON_ERROR_PARSE_CAP]
    try:
        obj, _end = json.JSONDecoder().raw_decode(sample)
    except Exception:  # health: allow BLE001 -- non-JSON tool output is not an error payload
        logger.debug("tool-output-index: error-key parse skipped", exc_info=True)
        return False
    return isinstance(obj, dict) and "error" in obj


def _chunk_text(text: str) -> list[str]:
    if not text:
        return []
    body = text[:_MAX_INDEX_CHARS]
    parts: list[str] = []
    for para in body.split("\n\n"):
        if not para:
            continue
        if len(para) <= _CHUNK_MAX:
            parts.append(para)
            continue
        for i in range(0, len(para), _CHUNK_MAX):
            parts.append(para[i : i + _CHUNK_MAX])
        if len(parts) >= _MAX_CHUNKS_STORED:
            break
    return parts[:_MAX_CHUNKS_STORED]


def _args_summary(args: Any) -> str:
    if args is None:
        return ""
    try:
        if isinstance(args, dict):
            return json.dumps(args, ensure_ascii=False, default=str)[:200]
        return str(args)[:200]
    except Exception:  # health: allow BLE001 -- fail-open args summary
        logger.debug("tool-output-index: args summary failed", exc_info=True)
        return ""


def _derive_query(tool_name: str, text: str, args: Any) -> str:
    return f"{tool_name} {_args_summary(args)} {text[:200]}"


def _fts_match_query(raw: str) -> str:
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in _TOKEN_RE.findall(raw or ""):
        cleaned = tok.replace('"', "")
        if len(cleaned) < 2 or cleaned in seen:
            continue
        seen.add(cleaned)
        tokens.append(cleaned)
        if len(tokens) >= _FTS_TOKEN_LIMIT:
            break
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens)


def _rrf_fuse(
    porter_ids: list[int], trigram_ids: list[int], k: int
) -> list[int]:
    scores: dict[int, float] = {}
    for rank, cid in enumerate(porter_ids, 1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    for rank, cid in enumerate(trigram_ids, 1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    return [cid for cid, _s in sorted(scores.items(), key=lambda kv: -kv[1])]


def _ensure_schema(conn: sqlite3.Connection, sid_key: str) -> None:
    if _schema_ready.get(sid_key):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY,
            session_id TEXT,
            tool_name TEXT,
            tool_call_id TEXT,
            chunk_idx INTEGER,
            content TEXT,
            ts REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS chunks_session_idx ON chunks(session_id)"
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
        USING fts5(
            content,
            content=chunks,
            content_rowid=id,
            tokenize='porter unicode61'
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS chunks_ai_fts AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, content) VALUES (new.id, new.content);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS chunks_ad_fts AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, content)
            VALUES ('delete', old.id, old.content);
        END
        """
    )
    trigram = False
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_trigram
            USING fts5(
                content,
                content=chunks,
                content_rowid=id,
                tokenize='trigram'
            )
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS chunks_ai_tri AFTER INSERT ON chunks BEGIN
                INSERT INTO chunks_trigram(rowid, content)
                VALUES (new.id, new.content);
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS chunks_ad_tri AFTER DELETE ON chunks BEGIN
                INSERT INTO chunks_trigram(chunks_trigram, rowid, content)
                VALUES ('delete', old.id, old.content);
            END
            """
        )
        trigram = True
    except sqlite3.OperationalError as exc:
        logger.debug("tool-output-index: trigram tokenizer unavailable: %s", exc)
        trigram = False
    conn.commit()
    _trigram_ok[sid_key] = trigram
    _schema_ready[sid_key] = True


def _get_conn(session_id: str) -> sqlite3.Connection | None:
    sid = session_id or "unknown"
    with _meta_lock:
        conn = _conns.get(sid)
        if conn is not None:
            return conn
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = None
        try:
            conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA wal_autocheckpoint=100")
            _ensure_schema(conn, sid)
            try:
                os.chmod(path, 0o600)
            except OSError:
                logger.debug("tool-output-index: chmod 0o600 failed", exc_info=True)
            _conns[sid] = conn
            _locks.setdefault(sid, threading.Lock())
            return conn
        except Exception:  # health: allow BLE001 -- fail-open DB open; caller skips
            logger.debug("tool-output-index: db open failed", exc_info=True)
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # health: allow BLE001 S110 -- close during open-failure
                    logger.debug("tool-output-index: close after open fail", exc_info=True)
            raise


def _close_session(session_id: str, *, purge: bool = True) -> None:
    sid = session_id or "unknown"
    with _meta_lock:
        conn = _conns.pop(sid, None)
        lock = _locks.pop(sid, None)
        _trigram_ok.pop(sid, None)
        _schema_ready.pop(sid, None)
    if conn is None:
        return
    try:
        if lock is not None:
            lock.acquire()
        if purge:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM chunks WHERE session_id = ?", (sid,))
                conn.commit()
            except Exception as exc:  # health: allow BLE001 -- fail-open session purge
                logger.debug("tool-output-index: session purge failed: %s", exc, exc_info=True)
                try:
                    conn.rollback()
                except Exception:  # health: allow BLE001 S110 -- rollback after purge fail
                    logger.debug("tool-output-index: rollback after purge fail", exc_info=True)
        conn.close()
    except Exception as exc:  # health: allow BLE001 -- fail-open session close
        logger.debug("tool-output-index: close failed: %s", exc, exc_info=True)
    finally:
        if lock is not None:
            try:
                lock.release()
            except RuntimeError:
                logger.debug("tool-output-index: lock release skipped", exc_info=True)


def _store_chunks(
    conn: sqlite3.Connection,
    lock: threading.Lock,
    session_id: str,
    tool_name: str,
    tool_call_id: str,
    chunks: list[str],
) -> int:
    ts = time.time()
    with lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for idx, content in enumerate(chunks):
                conn.execute(
                    """
                    INSERT INTO chunks
                    (session_id, tool_name, tool_call_id, chunk_idx, content, ts)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, tool_name, tool_call_id, idx, content, ts),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return len(chunks)


def _search_ids(
    conn: sqlite3.Connection,
    table: str,
    match: str,
    session_id: str,
    limit: int,
) -> list[int]:
    if table not in ("chunks_fts", "chunks_trigram"):
        return []
    sql = (
        f"SELECT chunks.id FROM {table} "
        f"JOIN chunks ON chunks.id = {table}.rowid "
        f"WHERE {table} MATCH ? AND chunks.session_id = ? "
        f"ORDER BY bm25({table}) LIMIT ?"
    )
    try:
        rows = conn.execute(sql, (match, session_id, limit)).fetchall()
    except sqlite3.OperationalError as exc:
        logger.debug("tool-output-index: MATCH failed on %s: %s", table, exc)
        return []
    return [int(r[0]) for r in rows]


def _load_contents(
    conn: sqlite3.Connection, session_id: str, ids: list[int]
) -> list[str]:
    if not ids:
        return []
    out: list[str] = []
    seen: set[int] = set()
    for cid in ids:
        if cid in seen:
            continue
        seen.add(cid)
        row = conn.execute(
            "SELECT content FROM chunks WHERE id = ? AND session_id = ?",
            (cid, session_id),
        ).fetchone()
        if row and row[0]:
            out.append(str(row[0]))
        if len(out) >= MAX_CHUNKS_RETURNED:
            break
    return out


def _fallback_chunks(
    conn: sqlite3.Connection, session_id: str, tool_call_id: str, n: int
) -> list[str]:
    rows = conn.execute(
        """
        SELECT content FROM chunks
        WHERE session_id = ? AND tool_call_id = ?
        ORDER BY chunk_idx ASC LIMIT ?
        """,
        (session_id, tool_call_id, n),
    ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def _format_return(chunks: list[str], stored: int) -> str:
    snippets = []
    for i, ch in enumerate(chunks[:MAX_CHUNKS_RETURNED], 1):
        body = ch if len(ch) <= SNIPPET_MAX else ch[: SNIPPET_MAX - 1] + "…"
        snippets.append(f"[{i}] {body}")
    hint = (
        f"[tool-output-index: {stored} chunks stored in session index. "
        "Use ctx_search(query) or hermes search to retrieve more.]"
    )
    return "\n\n".join(snippets + [hint])


def on_transform_tool_result(
    *,
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    session_id: str = "",
    tool_call_id: str = "",
    **_kwargs: Any,
) -> str | None:
    """Replace oversized tool output with BM25 snippets, or None to pass through."""
    try:
        sid = session_id or "unknown"
        if SKIP_CODE_SESSIONS and _session_type(sid) == "code":
            return None

        text = _coerce_text(result)
        if text is None:
            return None

        if _has_top_level_error(result, text):
            return None

        n = len(text)
        if tool_name in _READ_FILE_TOOLS and n < READ_FILE_SKIP_BELOW:
            return None
        if n < REPLACE_TRIGGER:
            return None

        chunks = _chunk_text(text)
        if not chunks:
            return None

        conn = _get_conn(sid)
        if conn is None:
            return None
        lock = _locks.get(sid) or threading.Lock()

        stored = _store_chunks(conn, lock, sid, tool_name or "", tool_call_id or "", chunks)

        match = _fts_match_query(_derive_query(tool_name or "", text, args))
        selected: list[str] = []
        with lock:
            if match:
                porter_ids = _search_ids(conn, "chunks_fts", match, sid, 20)
                tri_ids: list[int] = []
                if _trigram_ok.get(sid, False):
                    tri_ids = _search_ids(conn, "chunks_trigram", match, sid, 20)
                fused = _rrf_fuse(porter_ids, tri_ids, RRF_K)
                selected = _load_contents(conn, sid, fused)
            if len(selected) < MAX_CHUNKS_RETURNED:
                extra = _fallback_chunks(conn, sid, tool_call_id or "", MAX_CHUNKS_RETURNED)
                seen_txt = set(selected)
                for ch in extra:
                    if ch not in seen_txt:
                        selected.append(ch)
                        seen_txt.add(ch)
                    if len(selected) >= MAX_CHUNKS_RETURNED:
                        break

        if ADVISORY_ONLY:
            return None
        return _format_return(selected, stored)
    except Exception as exc:  # health: allow BLE001 -- fail-open transform_tool_result
        logger.debug("tool-output-index: transform_tool_result fail-open: %s", exc, exc_info=True)
        return None


def on_session_end(*, session_id: str = "", **_kwargs: Any) -> None:
    try:
        _close_session(session_id or "unknown", purge=True)
    except Exception as exc:  # health: allow BLE001 -- fail-open session end
        logger.debug("tool-output-index: on_session_end fail-open: %s", exc, exc_info=True)


def register(ctx: Any) -> None:
    """Plugin loader entry. Skip hook registration when disabled."""
    global REPLACE_TRIGGER, SNIPPET_MAX, MAX_CHUNKS_RETURNED, RRF_K, ADVISORY_ONLY
    global SKIP_CODE_SESSIONS
    try:
        if not ctx.get_config("enabled", True):
            return
        REPLACE_TRIGGER = int(ctx.get_config("replace_trigger_bytes", REPLACE_TRIGGER))
        SNIPPET_MAX = int(ctx.get_config("snippet_max_bytes", SNIPPET_MAX))
        MAX_CHUNKS_RETURNED = int(ctx.get_config("max_chunks_returned", MAX_CHUNKS_RETURNED))
        RRF_K = int(ctx.get_config("rrf_k", RRF_K))
        ADVISORY_ONLY = bool(ctx.get_config("advisory_only", ADVISORY_ONLY))
        SKIP_CODE_SESSIONS = bool(ctx.get_config("skip_code_sessions", SKIP_CODE_SESSIONS))
    except Exception as exc:  # health: allow BLE001 -- fail-open config read, keep defaults
        logger.debug("tool-output-index: config read failed, using defaults: %s", exc, exc_info=True)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
    ctx.register_hook("on_session_end", on_session_end)
    try:
        ctx.register_hook("on_session_finalize", on_session_end)
    except Exception:  # health: allow BLE001 S110 -- optional hook may be unknown to host
        logger.debug("tool-output-index: on_session_finalize not registered", exc_info=True)
