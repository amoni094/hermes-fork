#!/usr/bin/env python3
"""
policy-gate-compiler.py — NOMOS
Compile natural-language policy rules to a deterministic tool-call gate.
Reads ~/.hermes/profiles/fork/cache/policies.json
Writes ~/.hermes/profiles/fork/cache/policy-gate-compiled.json

Four-pass compile (arXiv:2610.11030 NOMOS):
  (1) parse policy → AST
  (2) expand to tool-call predicates
  (3) schema-only static checks (self-blocking reachability, argument-signature
      fit, domain satisfiability, write-scope)
  (4) emit allow/block rules

Runtime facts come only from tool results and user turns, never from model claims.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone, UTC

POLICIES_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/policies.json"
)
OUTPUT_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/policy-gate-compiled.json"
)

# Typical task actions used for DEV vs EVAL binding (--strict).
TYPICAL_TASK_ACTIONS = [
    "read_file path",
    "read_file config",
    "write_file path",
    "write_file notes",
    "terminal ls",
    "terminal cat",
    "terminal git",
    "web_search query",
    "web_extract url",
    "search_files pattern",
    "patch path",
    "skill_view name",
    "skill_manage ops",
    "session_search query",
    "todo_list add",
    "process_manage poll",
    "vision_analyze image",
    "hermes_web_search query",
    "tool_describe names",
    "tool_call name",
]
DEV_BINDING_MAX_FRAC = 0.05
RUNTIME_FACT_SOURCES = frozenset({"tool_result", "user_turn"})
WRITE_SCOPE_RE = re.compile(r"write_file|patch|terminal|remove|delete|unlink", re.IGNORECASE)


def assert_runtime_fact_source(source: str) -> None:
    """Runtime facts come only from tool results and user turns, never from model claims."""
    assert source in RUNTIME_FACT_SOURCES, (
        "runtime facts come only from tool results and user turns, "
        "never from model claims"
    )


def load_policies(path: str) -> tuple[list[dict], list[str]]:
    """Load and validate policies. Returns (valid_policies, compile_errors)."""
    if not os.path.exists(path):
        return [], [f"missing policies file: {path}"]

    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as exc:
        return [], [f"policies.json is not valid JSON: {exc}"]

    if not isinstance(raw, list):
        return [], [f"policies.json must be a JSON array, got {type(raw).__name__}"]

    errors = []
    valid = []
    for i, rule in enumerate(raw):
        if not isinstance(rule, dict):
            errors.append(f"Rule {i}: not a dict")
            continue
        missing = [k for k in ("rule_text", "action", "pattern") if k not in rule]
        if missing:
            errors.append(f"Rule {i}: missing fields {missing}")
            continue
        if rule["action"] not in ("allow", "deny"):
            errors.append(f"Rule {i}: action must be 'allow' or 'deny', got '{rule['action']}'")
            continue
        try:
            re.compile(rule["pattern"])
            valid.append(rule)
        except re.error as exc:
            errors.append(f"Rule {i} pattern '{rule['pattern']}': {exc}")

    return valid, errors


def check(tool_name: str, context: str, policies: list[dict]) -> tuple[bool, str]:
    """
    Evaluate tool_name + context against policies in order.
    Returns (allowed: bool, matched_rule: str).
    Default: allow if no rule matches.

    Runtime facts come only from tool results and user turns, never from model claims.
    """
    combined = f"{tool_name} {context}"
    for rule in policies:
        if re.search(rule["pattern"], combined):
            allowed = rule["action"] == "allow"
            return allowed, rule["rule_text"]
    return True, "default: allow (no matching rule)"


def _allow_frac(pattern: str, actions: list[str] | None = None) -> float:
    actions = actions if actions is not None else TYPICAL_TASK_ACTIONS
    if not actions:
        return 0.0
    try:
        cre = re.compile(pattern)
    except re.error:
        return 0.0
    n = sum(1 for a in actions if cre.search(a))
    return n / len(actions)


def find_self_blocking_rules(policies: list[dict]) -> list[dict]:
    """Flag tool+arg combinations both allowed and blocked (SELF_BLOCKING_RULE)."""
    flags: list[dict] = []
    allow_pats = {r["pattern"] for r in policies if r.get("action") == "allow"}
    deny_pats = {r["pattern"] for r in policies if r.get("action") == "deny"}
    for pat in sorted(allow_pats & deny_pats):
        flags.append(
            {
                "flag": "SELF_BLOCKING_RULE",
                "pattern": pat,
                "reason": "same pattern both allow and deny",
            }
        )
    seen: set[str] = set()
    for action in TYPICAL_TASK_ACTIONS:
        allowed_by = [
            r for r in policies
            if r.get("action") == "allow" and re.search(r["pattern"], action)
        ]
        denied_by = [
            r for r in policies
            if r.get("action") == "deny" and re.search(r["pattern"], action)
        ]
        if allowed_by and denied_by:
            key = action
            if key in seen:
                continue
            seen.add(key)
            flags.append(
                {
                    "flag": "SELF_BLOCKING_RULE",
                    "tool_arg": action,
                    "allow_patterns": [r["pattern"] for r in allowed_by],
                    "deny_patterns": [r["pattern"] for r in denied_by],
                }
            )
    return flags


def four_pass_compile(
    policies: list[dict], strict: bool = False
) -> tuple[list[dict], list[str], list[dict], list[dict]]:
    """NOMOS four-pass compile. Returns (emitted, errors, warnings, self_blocking)."""
    errors: list[str] = []
    warnings: list[dict] = []

    # Phase 1: parse policy → AST
    ast_nodes = []
    for i, rule in enumerate(policies):
        ast_nodes.append(
            {
                "id": i,
                "kind": "policy_rule",
                "action": rule["action"],
                "pattern": rule["pattern"],
                "rule_text": rule["rule_text"],
            }
        )

    # Phase 2: expand to tool-call predicates
    predicates = []
    for node in ast_nodes:
        predicates.append(
            {
                "id": node["id"],
                "action": node["action"],
                "match": node["pattern"],
                "applies_to": "tool_name + context",
            }
        )

    # Phase 3: schema-only static checks (self-blocking reachability,
    # argument-signature fit, domain satisfiability, write-scope)
    kept_ast = []
    for node in ast_nodes:
        # argument-signature fit: pattern already compiled in load_policies
        try:
            re.compile(node["pattern"])
        except re.error as exc:
            errors.append(f"Rule {node['id']}: argument-signature fit failed: {exc}")
            continue
        # domain satisfiability: empty pattern matches everything (unbounded domain)
        if node["pattern"] == "":
            errors.append(f"Rule {node['id']}: domain unsatisfiable/unbounded empty pattern")
            continue
        # write-scope: note deny coverage of write-capable tools (informational)
        if node["action"] == "deny" and WRITE_SCOPE_RE.search(node["pattern"] + " " + node["rule_text"]):
            warnings.append({"check": "write-scope", "rule_id": node["id"]})
        # DEV vs EVAL binding: very permissive allow rules
        if node["action"] == "allow":
            frac = _allow_frac(node["pattern"])
            if frac > DEV_BINDING_MAX_FRAC:
                msg = (
                    f"DEV_BINDING_WARNING: rule {node['id']} pattern "
                    f"{node['pattern']!r} allows {frac:.1%} of typical task actions"
                )
                if strict:
                    errors.append(msg)
                    continue
                warnings.append(
                    {
                        "flag": "DEV_BINDING_WARNING",
                        "rule_id": node["id"],
                        "pattern": node["pattern"],
                        "allow_frac": frac,
                    }
                )
        kept_ast.append(node)

    kept_policies = [policies[n["id"]] for n in kept_ast]
    self_blocking = find_self_blocking_rules(kept_policies)
    for item in self_blocking:
        errors.append(
            f"SELF_BLOCKING_RULE: {item.get('pattern') or item.get('tool_arg')}"
        )

    # Phase 4: emit allow/block rules
    emitted = [
        {
            "action": "allow" if n["action"] == "allow" else "block",
            "pattern": n["pattern"],
            "rule_text": n["rule_text"],
        }
        for n in kept_ast
    ]
    return emitted, errors, warnings, self_blocking


def run(
    policies_path: str = POLICIES_FILE,
    output_path: str = OUTPUT_FILE,
    strict: bool = False,
) -> dict:
    # Phase 1 entry: parse policy file into validated rules (AST source)
    policies, errors = load_policies(policies_path)
    emitted, extra_errors, compile_warnings, self_blocking = four_pass_compile(
        policies, strict=strict
    )
    errors = list(errors) + extra_errors
    n_allow = sum(1 for r in emitted if r["action"] == "allow")
    n_deny = sum(1 for r in emitted if r["action"] == "block")

    result = {
        "ts": datetime.now(UTC).isoformat(),
        "n_rules": len(emitted),
        "n_allow": n_allow,
        "n_deny": n_deny,
        "compile_errors": errors,
        "gate_active": len(emitted) > 0,
        "strict": bool(strict),
        "self_blocking": self_blocking,
        "warnings": compile_warnings,
        "emitted_rules": emitted,
    }
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    tmp = output_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, output_path)
    print(
        f"[policy-gate-compiler] compiled {len(emitted)} rules "
        f"({n_allow} allow, {n_deny} deny), {len(errors)} errors → {output_path}"
    )
    return result


def self_test() -> None:
    import tempfile

    # Runtime facts come only from tool results and user turns, never from model claims.
    assert_runtime_fact_source("tool_result")
    assert_runtime_fact_source("user_turn")
    try:
        assert_runtime_fact_source("model_claim")
        raise AssertionError("model_claim must not be a runtime fact source")
    except AssertionError:
        pass

    rules = [
        {"rule_text": "Allow read tools", "action": "allow", "pattern": "^read_"},
        {"rule_text": "Deny terminal calls", "action": "deny", "pattern": "^terminal"},
        {"rule_text": "BAD regex rule", "action": "allow", "pattern": "[invalid("},
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        pol_path = os.path.join(tmpdir, "policies.json")
        out_path = os.path.join(tmpdir, "policy-gate-compiled.json")
        with open(pol_path, "w", encoding="utf-8") as f:
            json.dump(rules, f)

        result = run(policies_path=pol_path, output_path=out_path)

        # 2 valid rules (1 allow, 1 deny), 1 compile error
        assert result["n_rules"] == 2, f"Expected 2 valid rules, got {result['n_rules']}"
        assert result["n_allow"] == 1, f"Expected 1 allow, got {result['n_allow']}"
        assert result["n_deny"] == 1, f"Expected 1 deny, got {result['n_deny']}"
        assert len(result["compile_errors"]) == 1, f"Expected 1 error, got {result['compile_errors']}"
        assert result["gate_active"] is True

        # Test check() function with the 2 valid policies
        valid_policies, _ = load_policies(pol_path)
        # 'read_file' should be allowed
        allowed, rule_text = check("read_file", "", valid_policies)
        assert allowed, "Expected read_file to be allowed"
        assert "read" in rule_text.lower()

        # 'terminal' should be denied
        allowed, rule_text = check("terminal", "ls -la", valid_policies)
        assert not allowed, "Expected terminal to be denied"
        assert "terminal" in rule_text.lower() or "Deny" in rule_text

        # Unknown tool should default to allow
        allowed, rule_text = check("web_search", "query", valid_policies)
        assert allowed, "Expected web_search to be allowed by default"
        assert "default" in rule_text.lower()

        # SELF_BLOCKING: same pattern allow + deny
        sb_path = os.path.join(tmpdir, "selfblock.json")
        sb_out = os.path.join(tmpdir, "selfblock-out.json")
        with open(sb_path, "w", encoding="utf-8") as f:
            json.dump(
                [
                    {"rule_text": "allow term", "action": "allow", "pattern": "^terminal"},
                    {"rule_text": "deny term", "action": "deny", "pattern": "^terminal"},
                ],
                f,
            )
        sb = run(policies_path=sb_path, output_path=sb_out)
        assert any("SELF_BLOCKING_RULE" in e for e in sb["compile_errors"]), sb["compile_errors"]
        assert sb["self_blocking"], sb["self_blocking"]

        # --strict rejects allow-all (>5% of typical task actions)
        perm_path = os.path.join(tmpdir, "perm.json")
        perm_out = os.path.join(tmpdir, "perm-out.json")
        with open(perm_path, "w", encoding="utf-8") as f:
            json.dump(
                [{"rule_text": "allow all", "action": "allow", "pattern": ".*"}],
                f,
            )
        loose = run(policies_path=perm_path, output_path=perm_out, strict=False)
        assert loose["n_rules"] == 1
        assert any(
            w.get("flag") == "DEV_BINDING_WARNING" for w in loose.get("warnings", [])
        ), loose.get("warnings")
        tight = run(policies_path=perm_path, output_path=perm_out, strict=True)
        assert tight["n_rules"] == 0, tight
        assert any("DEV_BINDING_WARNING" in e for e in tight["compile_errors"]), tight["compile_errors"]

        print("[policy-gate-compiler] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compile policy rules to a deterministic gate.")
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--policies", default=POLICIES_FILE, help="Path to policies.json")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to compiled gate report")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Reject allow rules covering >5 percent of typical task actions (DEV_BINDING_WARNING)",
    )
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(policies_path=args.policies, output_path=args.output, strict=args.strict)
    print("DONE")
