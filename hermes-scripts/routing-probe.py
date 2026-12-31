#!/usr/bin/env python3
from __future__ import annotations

import os
from pathlib import Path


def _hermes_home() -> Path:
    default = Path.home() / ".hermes"  # health: allow HX001 -- canonical ~/.hermes when HERMES_HOME unset
    env = os.environ.get("HERMES_HOME", "").strip()
    if not env:
        try:
            return default.resolve(strict=False)
        except OSError:
            return default
    p = Path(env).expanduser()
    try:
        p = p.resolve(strict=False)
    except OSError:
        try:
            return default.resolve(strict=False)
        except OSError:
            return default
    if p.name == ".hermes" or (p / "hermes-scripts").is_dir():
        return p
    if p.parent.name == "profiles":
        cand = p.parent.parent
        if cand.name == ".hermes" or (cand / "hermes-scripts").is_dir():
            return cand
    try:
        return default.resolve(strict=False)
    except OSError:
        return default


def _safe_profile(raw: str) -> str:
    p = (raw or "").strip() or "fork"
    if "/" in p or "\\" in p or p in {".", ".."} or ".." in p:
        return "fork"
    allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
    if any(ch not in allowed for ch in p):
        return "fork"
    return p


_hermes_base = _hermes_home()  # health: allow HX005 -- two-tier launch-profile capture
_hermes_profile = _safe_profile(os.environ.get("HERMES_PROFILE", "") or "fork")  # health: allow HX005 -- two-tier launch-profile capture
_hermes_root = (
    (_hermes_base / "profiles" / _hermes_profile)
    if _hermes_profile and "profiles" not in str(_hermes_base)
    else _hermes_base
)

"""Dry-run routing probe: classify a query without calling any model."""

import argparse
import importlib.util
import json
import math
import sys
from typing import Any

_KNOWN_TIERS = frozenset({"fast", "math", "longctx", "tooluse", "reason", "elite"})
_PROVIDER_ENV = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "xai": ("XAI_API_KEY", "GROK_API_KEY"),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY",),
    "groq": ("GROQ_API_KEY",),
}

# Self-test fixtures: expected tier must be a concrete non-empty label.
SELF_TEST_CASES = (
    ("did all cron jobs run overnight", "fast"),
    ("why should I evaluate the tradeoff between these two designs?", "reason"),
    ("do a recursive adversarial pass and wiring audit", "elite"),
)


def _load(name: str, path: Path):
    resolved = path.expanduser()
    try:
        resolved = resolved.resolve(strict=False)
    except OSError as exc:
        raise FileNotFoundError(str(path)) from exc
    if resolved.name != path.name:
        raise FileNotFoundError(f"refusing path mismatch: {path}")
    if not resolved.is_file():
        raise FileNotFoundError(str(resolved))
    spec = importlib.util.spec_from_file_location(name, resolved)
    if spec is None or spec.loader is None:
        raise FileNotFoundError(str(resolved))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _classifier_path() -> Path:
    sibling = Path(__file__).resolve().parent / "model-tier-classifier.py"
    if sibling.is_file():
        return sibling
    return _hermes_base / "hermes-scripts" / "model-tier-classifier.py"


def _config_path() -> Path:
    return _hermes_root / "config.yaml"


def _load_yaml_mapping(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else None
    except Exception:  # health: allow BLE001 -- fail-open boundary
        return _manual_yaml_mapping(text)


def _manual_yaml_mapping(text: str) -> dict[str, Any]:
    """Minimal key: value parser for smart_model_routing scalars."""
    out: dict[str, Any] = {"smart_model_routing": {}}
    in_block = False
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith("smart_model_routing:"):
            in_block = True
            continue
        if in_block and raw and not raw[0].isspace():
            break
        if not in_block:
            continue
        stripped = raw.strip()
        if ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key = key.strip()
        val = val.strip().strip("'").strip('"')
        if key and val and not val.startswith("{") and not val.startswith("["):
            out["smart_model_routing"][key] = val
    return out


def _split_spec(spec: str) -> tuple[str, str]:
    spec = spec.strip()
    if not spec:
        return "", ""
    if "/" in spec:
        provider, _, _rest = spec.partition("/")
        return provider.strip(), spec
    return "", spec


def _resolve_model(tier: str, cfg: dict[str, Any] | None) -> tuple[str, str]:
    """Return (model_display, provider) for tier. Empty model -> not loaded."""
    if not isinstance(cfg, dict):
        return "", ""
    smr = cfg.get("smart_model_routing")
    if not isinstance(smr, dict):
        return "", ""
    tiers = smr.get("tiers")
    entry: Any = None
    if isinstance(tiers, dict):
        entry = tiers.get(tier)
    if isinstance(entry, str) and entry.strip():
        provider, model = _split_spec(entry)
        return model or entry.strip(), provider
    if isinstance(entry, dict):
        model = str(entry.get("model") or "").strip()
        provider = str(entry.get("provider") or "").strip()
        if model and "/" in model and not provider:
            provider = model.split("/", 1)[0]
        if model and provider and "/" not in model:
            model = f"{provider}/{model}"
        return model, provider
    flat = smr.get(f"{tier}_model")
    if isinstance(flat, str) and flat.strip():
        provider, model = _split_spec(flat)
        return model or flat.strip(), provider
    return "", ""


def _env_key_set(names: tuple[str, ...]) -> bool:
    for name in names:
        val = os.environ.get(name, "")
        if isinstance(val, str) and val.strip():
            return True
    return False


def _dotenv_key_set(names: tuple[str, ...]) -> bool:
    env_path = _hermes_base / ".env"
    if not env_path.is_file():
        return False
    wanted = set(names)
    try:
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, rest = line.partition("=")
            if key.strip() in wanted and rest.strip().strip("'").strip('"'):
                return True
    except OSError:
        return False
    return False


def _api_key_present(provider: str) -> bool:
    p = (provider or "").strip().lower()
    names = _PROVIDER_ENV.get(p)
    if not names:
        generic = f"{p.upper()}_API_KEY" if p else ""
        names = (generic,) if generic else ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    if _env_key_set(names):
        return True
    return _dotenv_key_set(names)


def _sanitize_query(query: str, limit: int = 8000) -> str:
    if not isinstance(query, str):
        query = str(query or "")
    query = query.replace("\x00", "")
    if len(query) > limit:
        query = query[:limit]
    return query


def probe(query: str, turn_index: int = 0, prior_tier: str | None = None) -> dict[str, Any]:
    query = _sanitize_query(query)
    try:
        turn_index = int(turn_index)
    except (TypeError, ValueError, OverflowError):
        turn_index = 0
    turn_index = max(turn_index, 0)
    prior: str | None = None
    if prior_tier is not None:
        pt = str(prior_tier).strip().lower()
        if pt in _KNOWN_TIERS:
            prior = pt
    clf = _load("model_tier_classifier_probe", _classifier_path())
    try:
        decision = clf.classify(
            {"query": query, "turn_index": turn_index, "prior_tier": prior}
        )
    except Exception:  # health: allow BLE001 -- fail-open boundary
        decision = {}
    if not isinstance(decision, dict):
        decision = {}
    tier = str(decision.get("tier") or "").strip().lower()
    reason = str(decision.get("reason") or "").strip()
    try:
        conf = float(decision.get("confidence") or 0.0)
    except (TypeError, ValueError, OverflowError):
        conf = 0.0
    if not math.isfinite(conf):
        conf = 0.0
    cfg = None
    try:
        cfg = _load_yaml_mapping(_config_path())
    except Exception:  # health: allow BLE001 -- fail-open boundary
        cfg = None
    model, provider = _resolve_model(tier, cfg)
    if not model:
        model = "(config not loaded)"
        provider = provider or ""
    return {
        "query": query,
        "tier": tier,
        "reason": reason,
        "confidence": conf,
        "model": model,
        "provider": provider,
        "api_key_present": bool(_api_key_present(provider)),
    }


def _print_plain(result: dict[str, Any]) -> None:
    q = str(result.get("query") or "").replace("\n", " ").replace("\r", " ")
    print(f'QUERY: "{q}"')
    print(f"TIER: {result.get('tier') or ''}")
    print(f"REASON: {result.get('reason') or ''}")
    try:
        conf = float(result.get("confidence") or 0.0)
    except (TypeError, ValueError, OverflowError):
        conf = 0.0
    print(f"CONFIDENCE: {conf:.2f}")
    print(f"MODEL: {result.get('model') or '(config not loaded)'}")
    print(f"PROVIDER: {result.get('provider') or ''}")


def self_test() -> int:
    failed = 0
    for query, expected in SELF_TEST_CASES:
        if not expected:
            print(f"FAIL {query!r}: expected tier is empty (trivial assertion)")
            failed += 1
            continue
        try:
            result = probe(query, turn_index=0, prior_tier=None)
            got = str(result.get("tier") or "")
        except Exception as exc:  # health: allow BLE001 -- fail-open boundary
            print(f"FAIL {query!r}: {type(exc).__name__}: {exc}")
            failed += 1
            continue
        ok = got == expected and bool(got)
        print(f"{'PASS' if ok else 'FAIL'} query={query!r} expected={expected} got={got or '(empty)'}")
        if not ok:
            failed += 1
    # Guard: empty-tier must not match empty expected.
    empty = probe("", turn_index=0, prior_tier=None)
    empty_tier = str(empty.get("tier") or "")
    if not empty_tier:
        print("FAIL empty-query: classifier returned empty tier")
        failed += 1
    else:
        print(f"PASS empty-query returned non-empty tier={empty_tier}")
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Dry-run model-tier routing probe")
    ap.add_argument("query", nargs="?", default=None, help="Query string to classify")
    ap.add_argument("--turn-index", type=int, default=0)
    ap.add_argument("--prior-tier", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.query is None:
        ap.error("query is required unless --self-test")
    try:
        result = probe(args.query, turn_index=args.turn_index, prior_tier=args.prior_tier)
    except FileNotFoundError as exc:
        print(f"ERROR: classifier unavailable: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # health: allow BLE001 -- fail-open boundary
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_plain(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
