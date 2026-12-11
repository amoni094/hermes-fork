"""tool-output-index — intercept large tool outputs via transform_tool_result.

Stores full text in a session-scoped SQLite FTS5 index (Porter + trigram) and
returns only BM25+RRF top chunks plus a retrieval hint. Wyner-Ziv / rate-
distortion: the agent rarely needs the verbatim dump, only the query-relevant
parts.

Anchored Context Distillation: never index/compress outputs whose n-grams
overlap recent assistant citations (anchors). Floatsam may be indexed.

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
from collections import deque
from pathlib import Path
from typing import Any

try:
    from hermes_constants import get_hermes_home
except ImportError:

    def get_hermes_home() -> Path:
        hh = os.environ.get("HERMES_HOME", "").strip()
        if hh:
            return Path(hh).expanduser()
        return (
            Path.home() / ".hermes"
        )  # health: allow HX001 -- standalone plugin fallback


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

_NGRAM_N = 5
_ANCHOR_HIT_RATIO = 0.03
_WZ_JACCARD = 0.40
_RIF_ACCESS_WEIGHT = 0.1
_ASSISTANT_CACHE_CHARS = 3000

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]{2,}")
_TOP_ERROR_RE = re.compile(r'^\s*\{\s*(?:"error"\s*:|\'error\'\s*:)')

_conns: dict[str, sqlite3.Connection] = {}
_locks: dict[str, threading.Lock] = {}
_trigram_ok: dict[str, bool] = {}
_schema_ready: dict[str, bool] = {}
_meta_lock = threading.Lock()

# Last 2 assistant messages per session (ACD anchors + Wyner-Ziv side info).
_session_messages: dict[str, list[str]] = {}
_cache_lock = threading.Lock()

# StateComp span readiness: last 5 result lengths per session_id.
_recent_result_sizes: dict[str, deque] = {}
_indexed_tool_calls: dict[str, list[dict[str, Any]]] = {}
_total_bytes_saved: dict[str, int] = {}

_SPAN_WINDOW = 5
_SPAN_BULK_CHARS = 4096
_SPAN_BULK_MIN = 2
_Q1_BYTES = 8 * 1024
_Q2_BYTES = 32 * 1024
_TF_WORD_RE = re.compile(r"[A-Za-z]{3,15}")
_TF_SCAN_CHARS = 65536
_EN_STOPLIST = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "and",
        "or",
        "but",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "from",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "as",
        "not",
        "no",
        "so",
        "we",
        "you",
        "he",
        "she",
        "they",
        "which",
        "who",
        "what",
        "when",
        "where",
        "how",
        "than",
        "then",
        "if",
        "into",
        "about",
        "after",
        "before",
        "between",
        "through",
        "during",
        "each",
        "any",
        "all",
        "both",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "can",
        "just",
        "very",
        "too",
        "also",
        "only",
        "over",
        "under",
        "out",
        "up",
        "down",
        "again",
        "further",
        "once",
        "here",
        "there",
        "their",
        "our",
        "your",
        "my",
        "his",
        "her",
        "am",
        "i",
    }
)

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
    sample = (
        stripped
        if len(stripped) <= _JSON_ERROR_PARSE_CAP
        else stripped[:_JSON_ERROR_PARSE_CAP]
    )
    try:
        obj, _end = json.JSONDecoder().raw_decode(sample)
    except (
        Exception
    ):  # health: allow BLE001 -- non-JSON tool output is not an error payload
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


def _args_summary(args: Any, maxlen: int = 200) -> str:
    if args is None:
        return ""
    try:
        if isinstance(args, (dict, list)):
            return json.dumps(args, ensure_ascii=False, default=str)[:maxlen]
        return str(args)[:maxlen]
    except Exception:  # health: allow BLE001 -- fail-open args summary
        logger.debug("tool-output-index: args summary failed", exc_info=True)
        return ""


def _tf_top_tokens(result_text: str, k: int = 10) -> str:
    """Top-k TF tokens: [A-Za-z]{3,15}, stoplist-filtered, TF = count / n_words."""
    sample = (result_text or "")[:_TF_SCAN_CHARS]
    words = _TF_WORD_RE.findall(sample)
    if not words:
        return ""
    total = len(words)
    counts: dict[str, int] = {}
    for w in words:
        lw = w.lower()
        if lw in _EN_STOPLIST:
            continue
        counts[lw] = counts.get(lw, 0) + 1
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda kv: (-(kv[1] / total), kv[0]))
    return " ".join(tok for tok, _n in ranked[:k])


def _query_tier_from_size(n: int) -> int:
    """<8KB → Q1, 8–32KB → Q2, >32KB → Q3."""
    if n < _Q1_BYTES:
        return 1
    if n <= _Q2_BYTES:
        return 2
    return 3


def _derive_query(
    tool_name: str, result_text: str, args: Any, tier: int | None = None
) -> str:
    """Anytime Q0–Q3 query: valid at every stage, quality rises with tier.

    Q0: tool_name
    Q1: tool_name + first 200 chars of result
    Q2: Q1 + top-10 TF tokens
    Q3: Q2 + first 100 chars of JSON-serialized args
    """
    try:
        t = _query_tier_from_size(len(result_text or "")) if tier is None else int(tier)
    except Exception:  # health: allow BLE001 -- fail-open tier parse
        logger.debug("tool-output-index: query tier parse failed", exc_info=True)
        t = 1
    t = max(t, 0)
    t = min(t, 3)
    q0 = tool_name or ""
    if t <= 0:
        return q0
    q1 = f"{q0} {(result_text or '')[:200]}".strip()
    if t == 1:
        return q1
    tf = _tf_top_tokens(result_text or "")
    q2 = f"{q1} {tf}".strip() if tf else q1
    if t == 2:
        return q2
    args_s = _args_summary(args, 100)
    if args_s:
        return f"{q2} {args_s}".strip()
    return q2


def _clip_assistant(text: str) -> str:
    if not text:
        return ""
    if len(text) <= _ASSISTANT_CACHE_CHARS:
        return text
    return text[-_ASSISTANT_CACHE_CHARS:]


def _recent_assistant_text(session_id: str) -> str:
    sid = session_id or "unknown"
    with _cache_lock:
        msgs = list(_session_messages.get(sid) or [])
    blob = "\n".join(m for m in msgs[-2:] if isinstance(m, str) and m)
    return _clip_assistant(blob)


def _update_session_cache(session_id: str, text: str | None) -> None:
    """Keep last 2 assistant snippets for this session_id."""
    try:
        sid = session_id or "unknown"
        clipped = _clip_assistant(text or "")
        with _cache_lock:
            buf = _session_messages.setdefault(sid, [])
            if clipped:
                buf.append(clipped)
            del buf[:-2]
    except Exception:  # health: allow BLE001 -- fail-open session cache write
        logger.debug("tool-output-index: session cache update failed", exc_info=True)


def _clear_session_cache(session_id: str) -> None:
    try:
        sid = session_id or "unknown"
        with _cache_lock:
            _session_messages.pop(sid, None)
            _recent_result_sizes.pop(sid, None)
            _indexed_tool_calls.pop(sid, None)
            _total_bytes_saved.pop(sid, None)
    except Exception:  # health: allow BLE001 -- fail-open session cache clear
        logger.debug("tool-output-index: session cache clear failed", exc_info=True)


def _record_result_size(session_id: str, n: int) -> None:
    """Track last 5 result lengths for StateComp span readiness."""
    sid = session_id or "unknown"
    try:
        with _cache_lock:
            buf = _recent_result_sizes.get(sid)
            if buf is None:
                buf = deque(maxlen=_SPAN_WINDOW)
                _recent_result_sizes[sid] = buf
            buf.append(int(n))
    except Exception:  # health: allow BLE001 -- fail-open size track
        logger.debug("tool-output-index: result size track failed", exc_info=True)


def _span_ready(session_id: str) -> bool:
    """True when >=2 of last 5 results are >= 4096 chars (bulk-read, not exploration)."""
    sid = session_id or "unknown"
    try:
        with _cache_lock:
            buf = _recent_result_sizes.get(sid)
            if not buf:
                return False
            large = sum(1 for x in buf if x >= _SPAN_BULK_CHARS)
        return large >= _SPAN_BULK_MIN
    except Exception:  # health: allow BLE001 -- fail-open: skip indexing
        logger.debug("tool-output-index: span readiness failed", exc_info=True)
        return False


def _index_state_path() -> Path:
    return _profile_root() / "cache" / "tool-index-state.json"


def _write_index_state(session_id: str) -> None:
    """Atomic pre_compress signal. Written on first index and on session end."""
    sid = session_id or "unknown"
    try:
        with _cache_lock:
            payload = {
                "session_id": sid,
                "indexed_tool_calls": list(_indexed_tool_calls.get(sid, [])),
                "total_bytes_saved": int(_total_bytes_saved.get(sid, 0)),
                "ts": time.time(),
            }
        path = _index_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # health: allow BLE001 -- fail-open state write
        logger.debug("tool-output-index: index state write failed", exc_info=True)


def _note_indexed(
    session_id: str,
    tool_name: str,
    tool_call_id: str,
    chunks_stored: int,
    bytes_saved: int,
) -> None:
    sid = session_id or "unknown"
    try:
        with _cache_lock:
            _indexed_tool_calls.setdefault(sid, []).append(
                {
                    "tool_name": tool_name or "",
                    "tool_call_id": tool_call_id or "",
                    "chunks_stored": int(chunks_stored),
                }
            )
            _total_bytes_saved[sid] = _total_bytes_saved.get(sid, 0) + max(
                0, int(bytes_saved)
            )
        _write_index_state(sid)
    except Exception:  # health: allow BLE001 -- fail-open index note
        logger.debug("tool-output-index: note indexed failed", exc_info=True)


def _message_text(msg: Any) -> str:
    if isinstance(msg, str):
        return msg
    if not isinstance(msg, dict):
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            return content
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(parts)
    return ""


def _ingest_hook_messages(session_id: str, kwargs: dict[str, Any]) -> None:
    """Overwrite cache from hook-provided history when the host supplies it."""
    try:
        msgs = kwargs.get("messages") or kwargs.get("session_messages")
        if not isinstance(msgs, list) or not msgs:
            _update_session_cache(session_id, None)
            return
        texts: list[str] = []
        for msg in msgs:
            role = ""
            if isinstance(msg, dict):
                role = str(msg.get("role") or "")
            else:
                role = str(getattr(msg, "role", "") or "")
            if role not in ("assistant", "model"):
                continue
            text = _message_text(msg)
            if text.strip():
                texts.append(_clip_assistant(text))
        sid = session_id or "unknown"
        with _cache_lock:
            _session_messages[sid] = texts[-2:]
    except Exception:  # health: allow BLE001 -- fail-open message ingest
        logger.debug("tool-output-index: ingest messages failed", exc_info=True)


def build_query_ngrams(text: str, n: int = _NGRAM_N) -> set[str]:
    """Extract whitespace 5-word grams from recent assistant text."""
    try:
        words = (text or "").lower().split()
        if n <= 0 or len(words) < n:
            return set()
        return {" ".join(words[i : i + n]) for i in range(len(words) - n + 1)}
    except Exception:  # health: allow BLE001 -- fail-open ngram extract
        logger.debug("tool-output-index: ngram extract failed", exc_info=True)
        return set()


def _is_anchor(session_id: str, result_text: str) -> bool:
    """True when assistant n-grams cite this result (hit_ratio >= 3%)."""
    try:
        grams = build_query_ngrams(_recent_assistant_text(session_id), _NGRAM_N)
        if not grams:
            return False
        hay = (result_text or "").lower()
        if not hay:
            return False
        hits = sum(1 for gram in grams if gram in hay)
        return (hits / len(grams)) >= _ANCHOR_HIT_RATIO
    except Exception:  # health: allow BLE001 -- fail-open: treat as floatsam
        logger.debug("tool-output-index: anchor check failed", exc_info=True)
        return False


def _char_bigrams(text: str) -> set[str]:
    s = text or ""
    if len(s) < 2:
        return set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _redundancy_score(session_id: str, result_text: str) -> float:
    """Character-bigram Jaccard vs last 3000 chars of assistant side info."""
    try:
        prior = _recent_assistant_text(session_id)
        left = _char_bigrams(result_text or "")
        right = _char_bigrams(prior)
        if not left or not right:
            return 0.0
        inter = len(left & right)
        union = len(left | right)
        if union <= 0:
            return 0.0
        return inter / union
    except Exception:  # health: allow BLE001 -- fail-open: not redundant
        logger.debug("tool-output-index: wyner-ziv score failed", exc_info=True)
        return 0.0


def _response_text(response: Any) -> str:
    if response is None:
        return ""
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        for key in ("content", "text", "message", "response"):
            val = response.get(key)
            if isinstance(val, str) and val.strip():
                return val
        try:
            return json.dumps(response, ensure_ascii=False, default=str)
        except Exception:  # health: allow BLE001 -- fail-open response coerce
            logger.debug("tool-output-index: response json failed", exc_info=True)
            try:
                return str(response)
            except Exception:  # health: allow BLE001 S110 -- str() of response
                return ""
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    try:
        return str(response)
    except Exception:  # health: allow BLE001 -- fail-open response str
        logger.debug("tool-output-index: response str failed", exc_info=True)
        return ""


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


def _rrf_fuse(porter_ids: list[int], trigram_ids: list[int], k: int) -> list[int]:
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
            ts REAL,
            access_count INTEGER DEFAULT 0
        )
        """
    )
    try:
        conn.execute("ALTER TABLE chunks ADD COLUMN access_count INTEGER DEFAULT 0")
    except sqlite3.OperationalError as exc:
        if "duplicate" not in str(exc).lower():
            raise
    conn.execute("CREATE INDEX IF NOT EXISTS chunks_session_idx ON chunks(session_id)")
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
                except (
                    Exception
                ):  # health: allow BLE001 S110 -- close during open-failure
                    logger.debug(
                        "tool-output-index: close after open fail", exc_info=True
                    )
            raise


def _close_session(session_id: str, *, purge: bool = True) -> None:
    sid = session_id or "unknown"
    _clear_session_cache(sid)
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
                logger.debug(
                    "tool-output-index: session purge failed: %s", exc, exc_info=True
                )
                try:
                    conn.rollback()
                except (
                    Exception
                ):  # health: allow BLE001 S110 -- rollback after purge fail
                    logger.debug(
                        "tool-output-index: rollback after purge fail", exc_info=True
                    )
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
        except Exception:  # health: allow BLE001 -- rollback then re-raise to caller fail-open
            conn.rollback()
            raise
    return len(chunks)


def _fts_search(
    conn: sqlite3.Connection,
    table: str,
    match: str,
    session_id: str,
    limit: int,
) -> list[int]:
    """BM25 retrieve, then RIF-adjust: raw / (1 + 0.1 * access_count)."""
    if table not in ("chunks_fts", "chunks_trigram"):
        return []
    sql = (
        f"SELECT chunks.id, bm25({table}) FROM {table} "
        f"JOIN chunks ON chunks.id = {table}.rowid "
        f"WHERE {table} MATCH ? AND chunks.session_id = ? "
        f"ORDER BY bm25({table}) LIMIT ?"
    )
    try:
        rows = conn.execute(sql, (match, session_id, limit)).fetchall()
    except sqlite3.OperationalError as exc:
        logger.debug("tool-output-index: MATCH failed on %s: %s", table, exc)
        return []
    if not rows:
        return []
    ids = [int(r[0]) for r in rows]
    scores = {int(r[0]): float(r[1] if r[1] is not None else 0.0) for r in rows}
    counts: dict[int, int] = {}
    try:
        placeholders = ",".join("?" * len(ids))
        count_rows = conn.execute(
            f"SELECT id, access_count FROM chunks WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        counts = {int(r[0]): int(r[1] or 0) for r in count_rows}
    except sqlite3.OperationalError as exc:
        logger.debug("tool-output-index: access_count lookup failed: %s", exc)
        counts = {}
    ranked: list[tuple[int, float]] = []
    for cid in ids:
        raw = scores.get(cid, 0.0)
        adj = raw / (1.0 + _RIF_ACCESS_WEIGHT * counts.get(cid, 0))
        ranked.append((cid, adj))
    ranked.sort(key=lambda kv: kv[1])
    return [cid for cid, _adj in ranked]


def _search_ids(
    conn: sqlite3.Connection,
    table: str,
    match: str,
    session_id: str,
    limit: int,
) -> list[int]:
    return _fts_search(conn, table, match, session_id, limit)


def _load_contents(
    conn: sqlite3.Connection, session_id: str, ids: list[int]
) -> list[tuple[int, str]]:
    if not ids:
        return []
    out: list[tuple[int, str]] = []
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
            out.append((cid, str(row[0])))
        if len(out) >= MAX_CHUNKS_RETURNED:
            break
    return out


def _fallback_chunks(
    conn: sqlite3.Connection, session_id: str, tool_call_id: str, n: int
) -> list[tuple[int, str]]:
    rows = conn.execute(
        """
        SELECT id, content FROM chunks
        WHERE session_id = ? AND tool_call_id = ?
        ORDER BY chunk_idx ASC LIMIT ?
        """,
        (session_id, tool_call_id, n),
    ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows if r and r[1]]


def _increment_access(
    conn: sqlite3.Connection, session_id: str, ids: list[int]
) -> None:
    if not ids:
        return
    uniq = list(dict.fromkeys(int(i) for i in ids if i is not None))
    if not uniq:
        return
    placeholders = ",".join("?" * len(uniq))
    conn.execute(
        f"UPDATE chunks SET access_count = COALESCE(access_count, 0) + 1 "
        f"WHERE id IN ({placeholders}) AND session_id = ?",
        [*uniq, session_id],
    )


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


def _build_reply(
    conn: sqlite3.Connection,
    session_id: str,
    rows: list[tuple[int, str]],
    stored: int,
) -> str:
    """Format top-N chunks and increment RIF access_count for those rows."""
    used = rows[:MAX_CHUNKS_RETURNED]
    try:
        _increment_access(conn, session_id, [cid for cid, _content in used])
        conn.commit()
    except Exception:  # health: allow BLE001 -- fail-open access increment
        logger.debug("tool-output-index: access_count increment failed", exc_info=True)
        try:
            conn.rollback()
        except Exception:  # health: allow BLE001 S110 -- rollback after increment fail
            logger.debug(
                "tool-output-index: rollback after access bump fail", exc_info=True
            )
    return _format_return([content for _cid, content in used], stored)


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

        n = len(text)
        _record_result_size(sid, n)

        if _has_top_level_error(result, text):
            return None

        if tool_name in _READ_FILE_TOOLS and n < READ_FILE_SKIP_BELOW:
            return None
        if n < REPLACE_TRIGGER:
            return None

        # StateComp: skip indexing during exploration (few large results).
        if not _span_ready(sid):
            return None

        _ingest_hook_messages(sid, _kwargs)

        # ACD: cited outputs are anchors — never index/compress them.
        if _is_anchor(sid, text):
            return None

        # Wyner-Ziv: high redundancy with recent assistant side information.
        jaccard = _redundancy_score(sid, text)
        if jaccard > _WZ_JACCARD:
            pct = round(jaccard * 100)
            return (
                f"[tool-output-index: result is {pct}% redundant "
                "with recent context — suppressed]"
            )

        chunks = _chunk_text(text)
        if not chunks:
            return None

        conn = _get_conn(sid)
        if conn is None:
            return None
        lock = _locks.get(sid) or threading.Lock()

        stored = _store_chunks(
            conn, lock, sid, tool_name or "", tool_call_id or "", chunks
        )

        match = _fts_match_query(
            _derive_query(tool_name or "", text, args, _query_tier_from_size(n))
        )
        selected_rows: list[tuple[int, str]] = []
        with lock:
            if match:
                porter_ids = _fts_search(conn, "chunks_fts", match, sid, 20)
                tri_ids: list[int] = []
                if _trigram_ok.get(sid, False):
                    tri_ids = _fts_search(conn, "chunks_trigram", match, sid, 20)
                fused = _rrf_fuse(porter_ids, tri_ids, RRF_K)
                selected_rows = _load_contents(conn, sid, fused)
            if len(selected_rows) < MAX_CHUNKS_RETURNED:
                extra = _fallback_chunks(
                    conn, sid, tool_call_id or "", MAX_CHUNKS_RETURNED
                )
                seen_ids = {cid for cid, _ch in selected_rows}
                for cid, ch in extra:
                    if cid not in seen_ids:
                        selected_rows.append((cid, ch))
                        seen_ids.add(cid)
                    if len(selected_rows) >= MAX_CHUNKS_RETURNED:
                        break
            reply = _build_reply(conn, sid, selected_rows, stored)

        if ADVISORY_ONLY:
            return None
        _note_indexed(sid, tool_name or "", tool_call_id or "", stored, n - len(reply))
        return reply
    except Exception as exc:  # health: allow BLE001 -- fail-open transform_tool_result
        logger.debug(
            "tool-output-index: transform_tool_result fail-open: %s", exc, exc_info=True
        )
        return None


def on_post_llm_call(
    *, response: Any = None, session_id: str = "", **_kwargs: Any
) -> None:
    """Cache last assistant turns as ACD/Wyner-Ziv side information."""
    try:
        text = _response_text(response)
        if not text:
            text = _message_text(_kwargs.get("message"))
        _update_session_cache(session_id or "unknown", text)
    except Exception as exc:  # health: allow BLE001 -- fail-open post_llm_call
        logger.debug(
            "tool-output-index: on_post_llm_call fail-open: %s", exc, exc_info=True
        )


def on_session_end(*, session_id: str = "", **_kwargs: Any) -> None:
    try:
        sid = session_id or "unknown"
        _write_index_state(sid)
        _close_session(sid, purge=True)
    except Exception as exc:  # health: allow BLE001 -- fail-open session end
        logger.debug(
            "tool-output-index: on_session_end fail-open: %s", exc, exc_info=True
        )


def register(ctx: Any) -> None:
    """Plugin loader entry. Skip hook registration when disabled."""
    global REPLACE_TRIGGER, SNIPPET_MAX, MAX_CHUNKS_RETURNED, RRF_K, ADVISORY_ONLY
    global SKIP_CODE_SESSIONS
    try:
        if not ctx.get_config("enabled", True):
            return
        REPLACE_TRIGGER = int(ctx.get_config("replace_trigger_bytes", REPLACE_TRIGGER))
        SNIPPET_MAX = int(ctx.get_config("snippet_max_bytes", SNIPPET_MAX))
        MAX_CHUNKS_RETURNED = int(
            ctx.get_config("max_chunks_returned", MAX_CHUNKS_RETURNED)
        )
        RRF_K = int(ctx.get_config("rrf_k", RRF_K))
        ADVISORY_ONLY = bool(ctx.get_config("advisory_only", ADVISORY_ONLY))
        SKIP_CODE_SESSIONS = bool(
            ctx.get_config("skip_code_sessions", SKIP_CODE_SESSIONS)
        )
    except (
        Exception
    ) as exc:  # health: allow BLE001 -- fail-open config read, keep defaults
        logger.debug(
            "tool-output-index: config read failed, using defaults: %s",
            exc,
            exc_info=True,
        )
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
    ctx.register_hook("on_session_end", on_session_end)
    try:
        ctx.register_hook("on_session_finalize", on_session_end)
    except (
        Exception
    ):  # health: allow BLE001 S110 -- optional hook may be unknown to host
        logger.debug(
            "tool-output-index: on_session_finalize not registered", exc_info=True
        )
    try:
        ctx.register_hook("post_llm_call", on_post_llm_call)
    except (
        Exception
    ):  # health: allow BLE001 S110 -- optional hook may be unknown to host
        logger.debug("tool-output-index: post_llm_call not registered", exc_info=True)
