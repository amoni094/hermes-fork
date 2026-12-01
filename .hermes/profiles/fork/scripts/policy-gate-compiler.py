#!/usr/bin/env python3
"""
policy-gate-compiler.py — NOMOS
Compile natural-language policy rules to a deterministic tool-call gate.
Reads ~/.hermes/profiles/fork/cache/policies.json
Writes ~/.hermes/profiles/fork/cache/policy-gate-compiled.json
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

POLICIES_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/policies.json"
)
OUTPUT_FILE = os.path.expanduser(
    "~/.hermes/profiles/fork/cache/policy-gate-compiled.json"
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
    """
    combined = f"{tool_name} {context}"
    for rule in policies:
        if re.search(rule["pattern"], combined):
            allowed = rule["action"] == "allow"
            return allowed, rule["rule_text"]
    return True, "default: allow (no matching rule)"


def run(policies_path: str = POLICIES_FILE, output_path: str = OUTPUT_FILE) -> dict:
    policies, errors = load_policies(policies_path)
    n_allow = sum(1 for r in policies if r["action"] == "allow")
    n_deny = sum(1 for r in policies if r["action"] == "deny")

    result = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "n_rules": len(policies),
        "n_allow": n_allow,
        "n_deny": n_deny,
        "compile_errors": errors,
        "gate_active": len(policies) > 0,
    }
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    tmp = output_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, output_path)
    print(
        f"[policy-gate-compiler] compiled {len(policies)} rules "
        f"({n_allow} allow, {n_deny} deny), {len(errors)} errors → {output_path}"
    )
    return result


def self_test() -> None:
    import tempfile

    rules = [
        {"rule_text": "Allow read tools", "action": "allow", "pattern": "^read_"},
        {"rule_text": "Deny terminal calls", "action": "deny", "pattern": "^terminal"},
        {"rule_text": "BAD regex rule", "action": "allow", "pattern": "[invalid("},
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        pol_path = os.path.join(tmpdir, "policies.json")
        out_path = os.path.join(tmpdir, "policy-gate-compiled.json")
        with open(pol_path, "w") as f:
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
        assert allowed, f"Expected read_file to be allowed"
        assert "read" in rule_text.lower()

        # 'terminal' should be denied
        allowed, rule_text = check("terminal", "ls -la", valid_policies)
        assert not allowed, f"Expected terminal to be denied"
        assert "terminal" in rule_text.lower() or "Deny" in rule_text

        # Unknown tool should default to allow
        allowed, rule_text = check("web_search", "query", valid_policies)
        assert allowed, f"Expected web_search to be allowed by default"
        assert "default" in rule_text.lower()

        print("[policy-gate-compiler] --self-test PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compile policy rules to a deterministic gate.")
    parser.add_argument("--self-test", action="store_true", help="Run self-test and exit")
    parser.add_argument("--policies", default=POLICIES_FILE, help="Path to policies.json")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Path to compiled gate report")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        sys.exit(0)

    run(policies_path=args.policies, output_path=args.output)
    print("DONE")
