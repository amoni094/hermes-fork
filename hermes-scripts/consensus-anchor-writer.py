#!/usr/bin/env python3
"""consensus-anchor-writer.py — cross-session centroid skill prior.

Reads the last N session transcripts (and optional session-summary*.json)
plus skill-access.log, builds a centroid skill distribution, and writes
cache/consensus-anchor.json for skill-routing-nudge as a soft prior.

Addresses FRAGMENTED consensus (mean JS > 0.5) by anchoring on skills
that recur across sessions rather than any single session's mass.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

_hermes_base = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
_hermes_profile = os.environ.get("HERMES_PROFILE", "")
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

DEFAULT_N = 12
TOP_K = 20
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,80}$")


def _cache_dir() -> Path:
    override = os.environ.get("HERMES_CACHE_DIR", "").strip()
    p = Path(override) if override else (_hermes_root / "cache")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, FileNotFoundError, json.JSONDecodeError):
        return default


def normalize_skill(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return ""
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    name = name.strip()
    if name.endswith(".py"):
        return ""
    if not SKILL_NAME_RE.match(name):
        return ""
    return name


def _tool_name(tc) -> str:
    if not isinstance(tc, dict):
        return ""
    fn = tc.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "")
    return str(tc.get("name") or tc.get("tool_name") or "")


def _tool_args(tc) -> dict:
    if not isinstance(tc, dict):
        return {}
    fn = tc.get("function")
    args = None
    if isinstance(fn, dict):
        args = fn.get("arguments")
    if args is None:
        args = tc.get("arguments") or tc.get("args") or tc.get("input")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return {}
    return args if isinstance(args, dict) else {}


def skills_from_obj(obj, into: Counter) -> None:
    if isinstance(obj, dict):
        # session-summary style
        for key in ("skills", "top_skills", "skill_distribution", "loaded_skills"):
            val = obj.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        n = normalize_skill(item)
                        if n:
                            into[n] += 1
                    elif isinstance(item, dict):
                        n = normalize_skill(str(item.get("name") or item.get("skill") or ""))
                        w = item.get("count") or item.get("mass") or item.get("weight") or 1
                        if n:
                            try:
                                into[n] += float(w)
                            except (TypeError, ValueError):
                                into[n] += 1
            elif isinstance(val, dict):
                for k, v in val.items():
                    n = normalize_skill(str(k))
                    if n:
                        try:
                            into[n] += float(v)
                        except (TypeError, ValueError):
                            into[n] += 1
        for tc in obj.get("tool_calls") or []:
            if _tool_name(tc) in {"skill_view", "skill_manage"}:
                args = _tool_args(tc)
                n = normalize_skill(str(args.get("name") or args.get("skill") or ""))
                if n:
                    into[n] += 1
        if obj.get("tool_name") in {"skill_view", "skill_manage"}:
            n = normalize_skill(str(obj.get("skill") or ""))
            if not n:
                content = obj.get("content")
                if isinstance(content, str) and "name" in content[:200]:
                    try:
                        parsed = json.loads(content)
                        n = normalize_skill(str(parsed.get("name") or ""))
                    except Exception:
                        n = ""
            if n:
                into[n] += 1
    elif isinstance(obj, list):
        for item in obj:
            skills_from_obj(item, into)


def skills_from_file(path: Path) -> Counter:
    counts: Counter = Counter()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return counts
    name = path.name
    if name.endswith(".jsonl"):
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            skills_from_obj(rec, counts)
        return counts
    if name.endswith(".json"):
        try:
            rec = json.loads(text)
        except json.JSONDecodeError:
            return counts
        skills_from_obj(rec, counts)
    return counts


def session_dirs() -> list[Path]:
    dirs = []
    env = os.environ.get("HERMES_SESSIONS_DIR", "").strip()
    if env:
        dirs.append(Path(env))
        # Explicit override: do not mix in live session dirs (self-test isolation).
        return [d for d in dirs if d.exists()]
    dirs.append(Path.home() / ".hermes" / "sessions")
    dirs.append(_hermes_root / "sessions")
    dirs.append(_hermes_base / "sessions")
    out = []
    seen = set()
    for d in dirs:
        try:
            rp = d.resolve()
        except Exception:
            rp = d
        if rp in seen or not d.exists() or not d.is_dir():
            continue
        seen.add(rp)
        out.append(d)
    return out


def list_session_files(dirs: list[Path], n: int) -> list[Path]:
    files = []
    for d in dirs:
        try:
            for p in d.iterdir():
                if not p.is_file():
                    continue
                name = p.name
                if name.startswith("session-summary") and name.endswith(".json"):
                    files.append(p)
                    continue
                if name.endswith(".jsonl") and not name.startswith("request_dump"):
                    files.append(p)
                    continue
                if "summary" in name and name.endswith(".json") and "alarm" not in name:
                    files.append(p)
        except OSError:
            continue
    files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    return files[: max(n, 0)]


def distributions_from_access(path: Path) -> dict[str, Counter]:
    by_sess: dict[str, Counter] = defaultdict(Counter)
    if not path.exists():
        return by_sess
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                skill = normalize_skill(str(rec.get("skill") or rec.get("name") or ""))
                sess = str(rec.get("session") or rec.get("session_id") or "") or "_unknown"
                if skill:
                    by_sess[sess][skill] += 1
    except OSError:
        return by_sess
    return by_sess


def to_simplex(counter: Counter) -> dict[str, float]:
    total = sum(counter.values()) or 1.0
    return {k: float(v) / total for k, v in counter.items()}


def centroid(dists: list[dict[str, float]]) -> dict[str, float]:
    if not dists:
        return {}
    acc: dict[str, float] = defaultdict(float)
    for d in dists:
        for k, v in d.items():
            acc[k] += v
    n = float(len(dists))
    out = {k: v / n for k, v in acc.items()}
    s = sum(out.values()) or 1.0
    return {k: v / s for k, v in out.items()}


def run(cache: Path | None = None, n: int = DEFAULT_N, dry_run: bool = False) -> dict:
    cache = cache or _cache_dir()
    dirs = session_dirs()
    files = list_session_files(dirs, n)
    session_dists = []
    used_files = []
    for p in files:
        c = skills_from_file(p)
        if not c:
            continue
        session_dists.append(to_simplex(c))
        used_files.append(p.name)
    access = distributions_from_access(cache / "skill-access.log")
    access_used = 0
    for _sess, c in access.items():
        if not c:
            continue
        session_dists.append(to_simplex(c))
        access_used += 1
    cen = centroid(session_dists)
    ranked = sorted(cen.items(), key=lambda kv: -kv[1])
    top = [{"name": k, "mass": round(v, 6)} for k, v in ranked[:TOP_K]]
    payload = {
        "ts": time.time(),
        "n_sessions": len(session_dists),
        "n_transcript_files": len(used_files),
        "n_access_sessions": access_used,
        "top_k": TOP_K,
        "top_skills": top,
        "centroid": {k: round(v, 8) for k, v in ranked},
        "source": "consensus-anchor-writer",
        "soft_prior": True,
        "transcripts": used_files[:n],
    }
    if not dry_run:
        _atomic_write_json(cache / "consensus-anchor.json", payload)
    return {
        "ok": True,
        "dry_run": dry_run,
        "n_sessions": payload["n_sessions"],
        "n_transcript_files": payload["n_transcript_files"],
        "n_access_sessions": payload["n_access_sessions"],
        "top_skills": top[:8],
        "path": str(cache / "consensus-anchor.json"),
    }


def self_test() -> dict:
    failures = []
    try:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            sess = d / "sessions"
            sess.mkdir()
            os.environ["HERMES_SESSIONS_DIR"] = str(sess)
            (sess / "session-summary-1.json").write_text(
                json.dumps({"skills": ["alpha-skill", "beta-skill", "alpha-skill"]})
            )
            (sess / "20260101_000000_aaaaaa.jsonl").write_text(
                json.dumps(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "skill_view",
                                    "arguments": json.dumps({"name": "alpha-skill"}),
                                }
                            }
                        ],
                    }
                )
                + "\n"
            )
            (d / "skill-access.log").write_text(
                json.dumps({"session": "s1", "skill": "gamma-skill"}) + "\n"
                + json.dumps({"session": "s1", "skill": "alpha-skill"}) + "\n"
                + json.dumps({"session": "s2", "skill": "gamma-skill"}) + "\n"
            )
            dry = run(cache=d, n=5, dry_run=True)
            assert dry["n_sessions"] >= 2
            assert not (d / "consensus-anchor.json").exists()
            live = run(cache=d, n=5, dry_run=False)
            assert live["ok"]
            doc = json.loads((d / "consensus-anchor.json").read_text())
            assert doc["top_skills"]
            names = [x["name"] for x in doc["top_skills"]]
            assert "alpha-skill" in names
            mass = sum(x["mass"] for x in doc["top_skills"])
            assert 0.99 <= mass <= 1.01 or mass <= 1.0
            assert doc.get("soft_prior") is True
    except Exception as e:
        failures.append(f"anchor: {e}")
    finally:
        os.environ.pop("HERMES_SESSIONS_DIR", None)
    try:
        with tempfile.TemporaryDirectory() as td:
            r = run(cache=Path(td), n=3, dry_run=False)
            assert r["ok"] is True
            assert (Path(td) / "consensus-anchor.json").exists()
    except Exception as e:
        failures.append(f"missing: {e}")
    return {
        "self_test": "PASS" if not failures else "FAIL",
        "n_failures": len(failures),
        "failures": failures,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Write cross-session consensus skill anchor")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-n", type=int, default=DEFAULT_N, help="last N session files")
    args = ap.parse_args()
    if args.self_test:
        r = self_test()
        print(json.dumps(r, indent=2))
        sys.exit(0 if r["self_test"] == "PASS" else 1)
    try:
        r = run(n=max(1, args.n), dry_run=args.dry_run)
        print(json.dumps(r, indent=2))
        sys.exit(0 if r.get("ok") else 1)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
