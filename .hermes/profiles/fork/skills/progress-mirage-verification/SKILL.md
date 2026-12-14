---
name: progress-mirage-verification
description: "Use when verifying fixes. Grounded evidence required."
tags: [verification, adversarial, wave16]
---

# Progress Mirage Grounded Verification Gate

Based on arXiv:2604.28831. Self-reported success fails on 62% of tasks.

## Rule (extends H-I3)
Never accept self-report without ONE of:
- File existence check
- SHA256 hash match
- Python compile success
- Command exit code 0 **with the expected non-empty output**
- Test output with PASS / 0 errors

Exit code alone is not evidence. A wrong interpreter, an unactivated environment, or an in-line
`bash -c 'source ...'` chain can exit 0 while producing nothing, and the check records a pass
without having run. If a verification command prints no output, treat it as failed and re-run with
an explicit interpreter (`<repo>/.venv/bin/python -c ...`) before recording anything.
Build systems obey the same rule: a cached task reporting `UP-TO-DATE` / `NO-SOURCE`
prints success while executing nothing. Force `--rerun-tasks` (or clean that task) and
quote the executed-task count before recording a test pass.

A revert is verified the same way: `git diff HEAD -- <file>` empty, `git status --short` clean for
the scope, and the covering tests green. An empty diff with no test run is a claim, not a
verification.

## Script
```bash
python3 ~/.hermes/hermes-scripts/progress-mirage-gate.py --verify-compile script.py
python3 ~/.hermes/hermes-scripts/progress-mirage-gate.py --verify-exit-zero "CMD"
python3 ~/.hermes/hermes-scripts/progress-mirage-gate.py --verify-file /path
python3 ~/.hermes/hermes-scripts/progress-mirage-gate.py --audit
```

## Chain for code fixes
write -> verify-file -> verify-compile -> verify-exit-zero

## Cron: daily 6:30am (wave16-progress-mirage-audit)

## Lessons
- Gate log: cache/progress-mirage-gate.jsonl
- Always run at minimum compile check after any code fix
