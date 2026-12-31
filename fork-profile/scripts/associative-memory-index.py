#!/usr/bin/env python3
"""TF-IDF associative memory index over fact_lifecycle.fact_text + skill descriptions.

Stdlib only. Query does not rebuild a missing index (returns []).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone, UTC
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

LIFECYCLE_DB = _hermes_root / "memory-facts" / "lifecycle.db"
SKILLS_DIR = _hermes_root / "skills"
INDEX_PATH = _hermes_root / "cache" / "associative-memory-index.json"

TOKEN_RE = re.compile(r"[^a-z0-9]+")
STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "if", "then", "else", "when",
        "at", "by", "for", "from", "in", "into", "of", "on", "to", "with",
        "is", "are", "was", "were", "be", "been", "being", "as", "it", "its",
        "this", "that", "these", "those", "not", "no", "yes", "do", "does",
        "did", "so", "than", "too", "very", "can", "will", "just", "about",
    }
)


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def tokenize(text: str) -> list[str]:
    parts = TOKEN_RE.split((text or "").lower())
    return [p for p in parts if len(p) >= 2 and p not in STOPWORDS]


def _first_paragraph_after_frontmatter(raw: str) -> str:
    body = raw
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) >= 3:
            body = parts[2]
    body = body.strip()
    chunks = re.split(r"\n\s*\n", body, maxsplit=1)
    para = (chunks[0] if chunks else body).strip()
    para = re.sub(r"^#+\s*", "", para)
    return para


def load_facts(db_path: Path | None = None) -> list[dict]:
    path = Path(db_path) if db_path else LIFECYCLE_DB
    if not path.exists():
        return []
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(fact_lifecycle)")]
        if "fact_text" not in cols:
            return []
        id_col = "memory_id" if "memory_id" in cols else "rowid"
        rows = conn.execute(
            "SELECT %s, fact_text FROM fact_lifecycle" % id_col  # noqa: UP031
        ).fetchall()
        out = []
        for rid, text in rows:
            text = (text or "").strip()
            if not text:
                continue
            out.append({"id": str(rid), "text": text, "source": "fact"})
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def load_skills(skills_dir: Path | None = None) -> list[dict]:
    root = Path(skills_dir) if skills_dir else SKILLS_DIR
    if not root.is_dir():
        return []
    out = []
    for md in root.rglob("*.md"):
        try:
            raw = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        para = _first_paragraph_after_frontmatter(raw)
        if not para:
            continue
        out.append({"id": "skill:%s" % md.as_posix(), "text": para, "source": "skill"})  # noqa: UP031
    return out


def _tf(tokens: list[str]) -> dict[str, float]:
    if not tokens:
        return {}
    n = float(len(tokens))
    c = Counter(tokens)
    return {t: cnt / n for t, cnt in c.items()}


def _idf(df: dict[str, int], n_docs: int) -> dict[str, float]:
    n = max(int(n_docs), 1)
    out = {}
    for term, d in df.items():
        # smooth IDF; math.log as specified
        out[term] = math.log((n + 1) / (max(int(d), 1) + 0.0))
    return out


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    keys = set(a) & set(b)
    if not keys:
        return 0.0
    dot = sum(a[k] * b[k] for k in keys)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _tfidf_vec(tf: dict[str, float], idf: dict[str, float]) -> dict[str, float]:
    return {t: w * float(idf.get(t, 0.0)) for t, w in tf.items()}


def build_index_from_docs(docs: list[dict]) -> dict:
    prepared = []
    df: dict[str, int] = defaultdict(int)
    for doc in docs:
        tokens = tokenize(doc.get("text") or "")
        tf = _tf(tokens)
        for t in tf:
            df[t] += 1
        snippet = (doc.get("text") or "")[:240]
        prepared.append(
            {
                "id": doc.get("id"),
                "text_snippet": snippet,
                "tf": tf,
                "source": doc.get("source") or "unknown",
            }
        )
    n_docs = len(prepared)
    idf = _idf(dict(df), n_docs)
    facts_n = sum(1 for d in prepared if d.get("source") == "fact")
    skills_n = sum(1 for d in prepared if d.get("source") == "skill")
    return {
        "ts": datetime.now(UTC).isoformat(),
        "n_facts": facts_n,
        "n_skills": skills_n,
        "idf": idf,
        "docs": prepared,
    }


def rebuild_index(
    db_path: Path | None = None,
    skills_dir: Path | None = None,
    index_path: Path | None = None,
) -> dict:
    facts = load_facts(db_path)
    skills = load_skills(skills_dir)
    idx = build_index_from_docs(facts + skills)
    dest = Path(index_path) if index_path else INDEX_PATH
    _atomic_write_json(dest, idx)
    return idx


def load_index(index_path: Path | None = None) -> dict | None:
    path = Path(index_path) if index_path else INDEX_PATH
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict) or "docs" not in obj or "idf" not in obj:
        return None
    return obj


def query_index(query: str, top: int = 10, index_path: Path | None = None) -> list[dict]:
    idx = load_index(index_path)
    if idx is None:
        return []
    q_tokens = tokenize(query or "")
    if not q_tokens:
        return []
    q_tf = _tf(q_tokens)
    idf = idx.get("idf") or {}
    q_vec = _tfidf_vec(q_tf, idf)
    scored = []
    for doc in idx.get("docs") or []:
        d_vec = _tfidf_vec(doc.get("tf") or {}, idf)
        score = _cosine(q_vec, d_vec)
        if score <= 0.0:
            continue
        scored.append(
            {
                "id": doc.get("id"),
                "source": doc.get("source"),
                "text_snippet": doc.get("text_snippet"),
                "score": round(float(score), 8),
            }
        )
    scored.sort(key=lambda r: r["score"], reverse=True)
    k = max(0, int(top))
    return scored[:k]


def _self_test() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ami-"))
    idx_path = tmp / "associative-memory-index.json"
    docs = [
        {"id": "d1", "text": "unique zebra astronomy catalog of southern sky objects", "source": "fact"},
        {"id": "d2", "text": "ordinary grocery list milk eggs bread", "source": "fact"},
        {"id": "d3", "text": "unrelated kubernetes pod restart backoff", "source": "skill"},
    ]
    idx = build_index_from_docs(docs)
    _atomic_write_json(idx_path, idx)
    loaded = json.loads(idx_path.read_text(encoding="utf-8"))
    assert "idf" in loaded and "docs" in loaded, loaded.keys()
    assert loaded["n_facts"] == 2 and loaded["n_skills"] == 1
    hits = query_index("unique zebra astronomy catalog", top=3, index_path=idx_path)
    assert hits, "expected hits"
    assert hits[0]["id"] == "d1", hits
    missing = query_index("anything", top=5, index_path=tmp / "no-such.json")
    assert missing == [], missing
    empty = query_index("", top=5, index_path=idx_path)
    assert empty == [], empty
    print(json.dumps({"ok": True, "top": hits[0]["id"], "score": hits[0]["score"]}))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="TF-IDF associative memory index")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--query", default=None)
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.rebuild:
        idx = rebuild_index()
        print(json.dumps({"rebuild": True, "n_facts": idx["n_facts"], "n_skills": idx["n_skills"]}))
        if args.query is None:
            return 0
    if args.query is not None:
        hits = query_index(args.query, top=args.top)
        print(json.dumps(hits, indent=2))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
