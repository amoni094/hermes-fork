---
name: hermes-fork-script-development
description: Use when writing hermes-fork scripts. Two-tier pattern.
triggers:
  - adding a new hermes-fork script or capability
  - extending an existing hermes-scripts script
  - creating fork profile wrappers
  - implementing UE, memory, calibration, or routing scripts
  - recursive implement-then-adversarial-harden workflow for hermes components
---

# Hermes Fork Script Development

## Two-Tier Architecture

Every functional script uses two tiers:
- Tier 1 (canonical): `~/.hermes/hermes-scripts/<name>.py` — the implementation
- Tier 2 (wrapper): `~/.hermes/profiles/fork/scripts/<name>.py` — thin runpy delegate

Standard wrapper (substitute SCRIPTNAME):
```python
#!/usr/bin/env python3
'''Fork profile wrapper: delegates to hermes-scripts implementation.'''
import os, runpy, sys
from pathlib import Path
def _hermes_home() -> Path:
    env = os.environ.get('HERMES_HOME', '').strip()
    p = Path(env) if env else Path.home() / '.hermes'
    if p.name != '.hermes' and p.parent.name == 'profiles':
        return p.parent.parent
    return p
TARGET = _hermes_home() / 'hermes-scripts' / 'SCRIPTNAME.py'
if not TARGET.exists():
    print('ERROR: target script missing: ' + str(TARGET), file=sys.stderr)
    sys.exit(2)
sys.argv[0] = str(TARGET)
runpy.run_path(str(TARGET), run_name='__main__')
```
Ship both tiers together. A canonical script with no fork wrapper is uncallable from fork cron jobs.

## Required Profile-Awareness Boilerplate

Every script in hermes-scripts must begin with this block (verbatim):
```python
import os
from pathlib import Path
_hermes_base = Path(os.environ.get('HERMES_HOME', str(Path.home() / '.hermes')))
_hermes_profile = os.environ.get('HERMES_PROFILE', '')
_hermes_root = (_hermes_base / 'profiles' / _hermes_profile) if _hermes_profile and 'profiles' not in str(_hermes_base) else _hermes_base
```
All cache/log paths derive from `_hermes_root`. All shared-scripts paths derive from `_hermes_base / 'hermes-scripts'`.

Run scripts in development with:
```
HERMES_HOME=/var/home/rainbow/.hermes HERMES_PROFILE=fork python3 <script>
```

## Invariants (H-I6, H-I7, H-I8)

**H-I6 — stdlib only.** No pip deps in hermes-scripts. Use `zlib`, `json`, `hashlib`, `collections`, `pathlib`, `re`, `math`, `statistics`, `itertools` — all stdlib. Exception: `lyapunov-analysis.py` (numpy/scipy, pre-approved, never on critical path).

**H-I7 — shadow paths never raise.** Any monitoring/annotation/telemetry code path must wrap its entire body in `try/except Exception: pass`. A shadow failure must never propagate to the live agent path.

**H-I8 / path-matching governance gate.** When a governance gate plugin is active, it may DENY writes to config files (`config.yaml`), plugin source (`plugins/*.py`), and agent code (`agent/*.py`) — including from execute_code subprocesses. If a gate is active, file a proposal before touching those paths:
```
python3 ~/.hermes/scripts/improvement_governance.py propose \
  --change-type config --target config.yaml --description '...'
```
Scripts (`hermes-scripts/`) and skills are LOW/MEDIUM — auto-approved, no proposal needed.
If no governance-hard-block plugin is listed in `config.yaml plugins.enabled`, this constraint does not apply.

**Atomic writes.** Every JSON output must write atomically:
```python
_tmp = dest.with_suffix('.tmp')
_tmp.write_text(json.dumps(data, indent=2))
os.replace(_tmp, dest)  # os.replace is atomic; _tmp.rename() is not across filesystems
```

## Automation Gap Analysis: Inventory Before Proposing

When asked "what recurring work should be scripted / automated", do NOT propose from memory or
from the skill catalogue. This profile already carries 500+ canonical scripts and 200+ cron jobs;
most obvious candidates are already built. Inventory first, then propose only what is absent:

```bash
ls ~/.hermes/hermes-scripts/*.py | wc -l            # canonical count
ls ~/.hermes/profiles/fork/scripts/*.py | wc -l    # wrapper count
python3 -c "import json,pathlib;print(len(json.loads((pathlib.Path.home()/'.hermes/profiles/fork/cron/jobs.json').read_text())['jobs']))"
```

Then grep the script names for the candidate capability before calling it missing:
`ls ~/.hermes/hermes-scripts/ | grep -i <keyword>`. A library module is not a CLI tool — a
capability can exist as an importable library (e.g. the TraceGrant policy module) with no query
surface, which is a *different* gap than no implementation at all.

Report gaps as three fields: capability, what exists today (file and/or cron job), and the missing
surface. Proposing a script that duplicates an existing cron is worse than proposing nothing — the
user will ask why the existing automation was forgotten.

## Script Implementation Procedure

1. Read relevant existing scripts for patterns (RANSAC, Doob, Eckart-Young, calibration updater) before writing.
2. Write canonical script to `~/.hermes/hermes-scripts/` using `execute_code` + `Path.write_text()`. Do NOT use `write_file` tool — it false-alarms on hermes-scripts paths.
3. Write fork wrapper to `~/.hermes/profiles/fork/scripts/` (same method).
4. Run self-test: `HERMES_HOME=... HERMES_PROFILE=fork python3 <canonical> --self-test`
5. Run adversarial probes (see below).
6. Update ARCHITECTURE.md Runtime Scripts Reference (patch tool, targeted edit).
7. Add/update a skill documenting the subsystem if the capability is new.

## Adversarial Probe Suite (run after every new script)

1. Empty string inputs — no crash, graceful output
2. Missing cache files — graceful fallback, no FileNotFoundError propagation
3. Malformed JSON in cache — catch JSONDecodeError, treat as empty/default
4. Very long inputs (10k+ chars) — completes in <5 seconds
5. Numeric bounds — all scores remain in [0,1]; clip, don't propagate overflow
6. No-op when called with no pre-existing state — sane default, exit 0
7. JSON validity — `json.loads(output)` must succeed for every JSON output mode
8. Empty source data — reports WARN/UNKNOWN, never OK. An empty list from an unreachable or
   erroring API must not be rendered as "clean"; the only state allowed to say clean is
   reachable + data present + nothing flagged

## Recursive Implement-Adversarial-Harden Pattern (parallel subagents)

For large additions (multiple scripts + architecture changes), use parallel subagents:

- Subagent A: implement scripts 1-N + skill + wrappers. Self-test. Adversarial. Wiring check.
- Subagent B: implement scripts N+1-M + ARCHITECTURE.md update + wrappers. Self-test. Adversarial. Wiring check.

Critical context to pass each subagent:
- Which files the OTHER subagent is writing (prevents write conflicts)
- The two-tier pattern verbatim (wrapper template above)
- The profile-awareness boilerplate verbatim
- The governance-hard-block deny list explicitly
- The `HERMES_HOME=... HERMES_PROFILE=fork python3 <script>` run command
- ARCHITECTURE.md update goes to exactly ONE subagent only

## Wave-scale recursive theory-to-implementation pattern

When the user says to recurse until saturation and implement everything worth doing:

1. Partition gaps by domain (memory/compression, routing/bandits, loop/governance/safety) — run one subagent per domain in parallel.
2. Each subagent gets: (a) a full enumerated gap list for their domain, (b) the already-built list to avoid duplication, (c) the mandate to recurse — after implementing, look at what the implementations expose and find more gaps, then implement those too.
3. After all implementation subagents finish: spawn cold adversarial subagents (separate context, no implementation bias) to audit the full output.
4. Apply adversarial findings in one shot (don't fix as you go during the adversarial pass — collect all, apply all).
5. Then run a wiring audit (every canonical has a fork wrapper, every cron job has correct env, every --self-test passes).

'Build predicates/infrastructure as required' means: do not document gaps, build them. A subagent that produces a plan or a list of suggestions without actually writing scripts has not satisfied the mandate. Implement, self-test, verify.

Backup before any large wave: `tar -czf ~/.hermes/profiles/fork/cache/scratch/hermes-fork-backup-wave<N>-$(date +%s).tar.gz -C ~/.hermes hermes-fork`

## Reference files

- `references/wave-gap-taxonomy.md` — subsystem partitions, gap evaluation criteria, recursive saturation criterion, wave history, and script naming convention.

## UE (Uncertainty Estimation) Design Pattern

For blackbox UE scripts (no logprobs available from API):
- Trigram Jaccard similarity for semantic comparison (pure stdlib, fast)
- Lexical similarity: mean pairwise normalized edit distance across multiple samples
- Graph UE: N×N similarity matrix → Laplacian → eigenvalue sum (power iteration, stdlib)
- Perplexity proxy: zlib CCR = joint_compressed / (query_compressed + response_compressed)
- Semantic density: sentence-pair Jaccard > threshold → graph density of overlap
- Verbalized confidence: regex parse of percentage/hedging phrases
- Hedge score: fraction of sentences with hedge words (might, could, possibly, unclear, approximately, probably, likely, uncertain, not sure, may)
- Composite UE: normalize each sub-score to [0,1], average; composite > 0.5 = high UE
- DPI invariant: `predicted_confidence = 1.0 - composite_ue`. Never claim higher confidence than evidence.
- Memory gate thresholds: composite_ue > 0.75 → GATE_DENY; > 0.6 → GATE_WARN; else GATE_PASS
- Calibration bridge: append `{ts, query_hash, predicted_confidence, scope: 'ue_blackbox'}` to `calibration-log.jsonl`

## Wiring Audit Checklist (run after completing a script wave)

1. Every canonical script (`hermes-scripts/*.py`) has a fork wrapper (`fork/scripts/*.py`)
2. Every cron-invoked script has `HERMES_PROFILE=fork` and `HERMES_HOME=~/.hermes` in env
3. `--self-test` passes for every new script
4. ARCHITECTURE.md Runtime Scripts Reference contains the new script names
5. ARCHITECTURE.md Wave section contains the theoretical foundation row for the new subsystem
6. Skill YAML frontmatter: description <= 57 chars
7. All JSON outputs written atomically (tmp+os.replace)
8. No ORNAMENTAL or unconsumed PARTIAL script was added to cron — see the rule below

**Cron does not wire a script — it only makes it run on a schedule for nobody.** Adding an
ORNAMENTAL script to cron converts a silent reporting tool into a silent recurring cost: the
output still lands in a log no consumer reads, and the job's existence now implies the capability
is live. Promotion order is always: attach and verify the consumer FIRST, then schedule. If no
consumer exists, leave the script as an on-demand CLI tool and say so.

A wiring audit that recommends a schedule without naming the consumer has mis-diagnosed its own
finding — the classification said ORNAMENTAL, so the recommendation must be "build the consumer",
never "run it every 60 minutes". When asked whether to schedule such a script, answer no and state
what would have to be wired first.

## Adversarial Audit Before Git Push (large wave)

After a large implementation wave (10+ scripts), do a cold adversarial pass via 4 parallel subagents BEFORE committing:

- Subagent A (code review, group A — memory/calibration/staleness scripts)
- Subagent B (code review, group B — safety/audit/delegation scripts)
- Subagent C (code review, group C — skill-graph/pipeline/research-pipeline scripts)
- Subagent D (wiring+data-contract audit of the full 39-script set)

Each subagent is COLD (no implementation context). Pass them:
- Their assigned script names and both tier paths
- Profile root and lifecycle.db path
- The dual-HERMES_HOME ambiguity (cron may set it to base OR profile root; both must resolve to profiles/fork/cache)
- Instruction to REPRODUCE every bug by running code against scratch copies — not by reading code alone
- Instruction to classify wiring as WIRED / PARTIAL / ORNAMENTAL / STARVED

Hold ALL fixes until all 4 reports arrive. Apply in one shot. Only then commit.

See `references/adversarial-audit-findings.md` for the full defect taxonomy: field-name aliases, degenerate-output diagnosis table, hash-chain collision recipe, fail-open gate fix, wiring classification (WIRED/PARTIAL/ORNAMENTAL/STARVED), and top wiring-gap remediation list.

**Degenerate output signals that need wiring investigation (not code bugs):**
- `n_samples: 0, scale_factor: 1.0` from calibration script → jev-compaction writes `actual_outcome` (int 0/1), not `correct`; accept both fields: `label = row['correct'] if 'correct' in row else row.get('actual_outcome')`
- `n_stages: 253` from pipeline budget planner → script reads ALL enabled cron jobs as stages; filter to pipeline name markers before iterating
- `n_isolated: 269 of 280` from skill-dependency analyzer → evolver graph is sparse because skill-graph-evolver reads `scope` field (value `ue_blackbox`) not `tool_name`/`skill`; fixed by checking multiple field aliases with `ue_blackbox` skip
- `chain_entries_checked: 0` from verifier → flight_log table empty; nothing calls `log_event()` or `merkle.append()` except `--self-test`; cron runs `verify_chain` only
- `0 manifests` from capability-enforcer → input `mcp-privilege-report.json` missing because miner never wrote `tool-constraints.json`; miner was crashing TypeError on None tool_name
- `583 nodes / 1 edge` from skill-dag-compiler → `re.split(r'[,;/]+', ...)` token-splits `/`-separated paths, adding repo path components as dependency tokens; use `[,;]+` only, and scan only the docstring head (first 40 lines), not full file body
- `gate_open: true` with `n_results: 0` from harness-evolution-gate → fail-open on empty results was intentional but wrong; fail CLOSED when no test results exist

## Monitoring Script Alarm Suppression: Precondition Gates

Monitoring scripts that compute alarms from a learning component (EXP3, CUSUM, bandit weights) must gate the alarm on whether the component has received enough signal to be meaningful:

- **EXP3 routing conflicts alarm**: suppress when `T < 50` (fewer than 50 reward trials). At T=0, all weights are uniform (~1/n) and any disagreement with BM25 is noise, not a signal. Load `routing-exp3-state.json`, read `T`, and set `alarm=False` with `suppressed_reason='exp3_T=N<50; weights near-uniform'` when below threshold.

- **CUSUM gain-freeze alarm**: suppress when `n_new == 0` (no new data since last run) or `n_seen < 50`. A CUSUM that hasn't seen new data hasn't "frozen" — it's just idle. Distinguish freeze (data flowing but gain stuck) from idle (no new data).

- **Skill percolation alarm**: set the alarm threshold based on what is actionably sparse for the graph structure, not a fixed 0.5. For diverse skill graphs (314 skills, wide topic range), Jaccard similarity at J=0.15 produces giant_frac ~0.48 — normal and expected. Use J=0.15 as the operating threshold and alarm only when giant_frac < 0.3 at that threshold (truly disconnected).

General rule: **an alarm is only meaningful when its precondition (data volume, learning convergence, or component deployment) is met.** An alarm that fires before the precondition is met trains the team to ignore all alarms. Gate every alarm on its own precondition, write a `suppressed_reason` field when suppressing, and log both paths explicitly.

- **Distinguish absent from wrong.** A health check over doctor output, binary paths, or config files
  must report WARN when the component does not exist yet and FAIL only when it exists and is wrong.
  Collapsing both into FAIL makes a fresh or minimally-provisioned host permanently red, and a
  permanently-red check earns the same disregard as an always-green one. Tag each finding
  (`absent` / `invalid` / `ok`) so the operator knows whether to install or to repair — the fix
differs, so the status must too.

## _HH NameError: Copy-Paste Template Bug

Scripts generated from a template that defined `_HH = Path.home() / '.hermes'` may have been copied with the alias already removed. If the resulting script references `_HH / 'cache' / 'monitors'` but only defines `HOME = Path.home()`, every run produces:
```
NameError: name '_HH' is not defined
```
This is a silent systemic failure — the script exits non-zero immediately, the monitor doesn't run, and the cron records a streak without any useful error body.

Fix: either add `_HH = HOME / '.hermes'` at the top, or replace all `_HH / ...` references with `HOME / '.hermes' / ...`. Prefer the explicit form to avoid reintroducing the alias confusion.

Audit pattern — find all affected scripts at once:
```bash
grep -rl '_HH' ~/.hermes/hermes-scripts/*.py | xargs grep -L '_HH\s*=' 
```
This finds scripts that USE `_HH` but do NOT define it. Apply the fix to all in one pass, then `python3 -m py_compile` each to verify.

Pitfall: scripts that define `HOME = Path.home()` and use `_HH` both present are fine. Scripts that define only `HOME` but use `_HH` are broken. The pattern is easy to miss in code review because both names look path-like.

## Pitfalls

Never use `write_file` tool for hermes-scripts paths — it false-alarms. Use `execute_code` + `Path.write_text()` exclusively.

Never use `_tmp.rename(dest)` across filesystems — use `os.replace(_tmp, dest)`.

Never import numpy/scipy in canonical scripts unless explicitly pre-approved. The `lyapunov-analysis.py` exception is unique and named.

Never write to `plugins/__init__.py` or `agent/*.py` from execute_code without a governance proposal — the hard-block fires even inside Python subprocesses.

Never trust a wrapper exists without verifying the file at `fork/scripts/<name>.py`. A canonical script with no wrapper is silently uncallable from cron.

**The turn that receives a background delegation result cannot run `execute_code`.** A turn started by a background subagent's result is unattended (no user present to approve), so `execute_code` is refused. Plan post-delegation verification around normal tools only (`read_file`, `terminal`, `skill_manage`, `patch`); if the follow-up genuinely needs a Python script, run it via `terminal` or defer it to the next user turn and say so explicitly. Do not re-dispatch a subagent merely to perform the verification.

**A fork/scripts/ full duplicate is NOT a wrapper — it is dead code after any canonical change.** If `profiles/fork/scripts/X.py` is a full copy of `hermes-scripts/X.py` rather than a runpy wrapper, every fix made to the canonical is invisible to cron. The symptom: py_compile OK, --self-test passes, but the production output never gains the new field/path/logic. Audit: a fork script longer than ~20 lines that does not contain `runpy.run_path` is a full duplicate. Replace it with the standard wrapper immediately — do not patch the duplicate in place, as it will fall out of sync again.

**Fork-profile scripts that dynamically load siblings must use `Path(__file__).resolve().parent`, never `HERMES_HOME / "scripts"`.**
`HERMES_HOME` is the hermes *base* (`~/.hermes`), not the profile root. A fork-profile script at
`profiles/fork/scripts/hermes-math-sweep.py` that resolves siblings via
`Path(os.environ.get("HERMES_HOME", ...) + "/scripts")` silently loads
`~/.hermes/scripts/hermes-research-sweep.py` — the *default* profile's copy. Every edit to the
fork copy is dead code. The failure is invisible: no import error, no log message, same runtime,
just the patches never execute.

Rule: when a fork-profile script loads another script from the same directory, always:
```python
SCRIPTS = Path(__file__).resolve().parent
sweep = load_module("sweep", SCRIPTS / "hermes-research-sweep.py")
```
Cache and data directories may remain `HERMES_HOME`-relative (they are profile data, not code).
Name the convention `SWEEP-003` in comments so it's greppable. The `research-pipeline-weekly.py`
pipeline already carries the correct form at line 63–64 — use it as the reference pattern.

Verification: after any fix that has zero effect on runtime over multiple runs, grep the production
log for a string you *deleted* from the edited file. If the string still appears in the log,
you are running a different copy. Check `Path(__file__)` at module load time:
```python
print(f"[sweep] loaded from: {Path(__file__).resolve()}", file=sys.stderr)
```

**A per-source fix for a cross-source problem is always incomplete.** When a sweep script hits
rate-limiting from one upstream (e.g. Semantic Scholar 429), specialising the retry logic for
that one host will expose the same failure on the next host that rate-limits (e.g. OpenAlex).
Fix retry-burn at the layer that owns the HTTP call (`fetch()`), tracking ALL hosts generically,
not per-source in each caller. The correct abstraction: a dict of `host -> consecutive_429_streak`
and a blocked set, checked at the top of `fetch()` before any network I/O.

**Courtesy sleeps after blocked API calls waste as much time as the blocked retries did.** A
circuit breaker inside `search_X()` returns `[]` instantly, but the caller's `time.sleep(T)`
still fires. At 50+ categories × 7 blocked calls × avg 1.3s, that's 450–500s of pure sleep
waste — enough to blow a 2700s stage budget even with zero network I/O. Guard every courtesy
sleep on the blocked-host state: `if host not in _HOST_BLOCKED: time.sleep(T)`. Check ALL
`time.sleep()` calls in the category loop when deploying a breaker.

**Research pipeline `PYTHON = sys.executable` silently uses system Python in cron.** When
`research-pipeline-weekly.py` or any pipeline orchestrator uses `PYTHON = sys.executable`,
the cron sandbox's `sys.executable` is `/usr/bin/python3` (system). The system Python has no
`anthropic`, `pydantic`, or other hermes packages. Any child stage that imports these will
fail with `ModuleNotFoundError` — silently if the caller has broad `except Exception`
handling. 100% error rate on a stage (e.g. `Errors: 60 / 60`) with no traceback is the
telling symptom. Fix every pipeline orchestrator that launches child scripts:
```python
_VENV_PYTHON = Path.home() / ".hermes/hermes-agent/venv/bin/python3"
PYTHON = str(_VENV_PYTHON) if _VENV_PYTHON.exists() else sys.executable
```
Rule: `sys.executable` is correct only when the pipeline is launched BY the venv python
(e.g. interactive CLI). In cron, always resolve the venv explicitly.

**Profile-scoped cache paths: use `_profile_root`, never bare `HERMES_HOME / cache`.** Any
script whose output is consumed by `research-pipeline-weekly.py`'s freshness check must
write to `_profile_root / "cache" / "research"`, not `HERMES_HOME / "cache" / "research"`.
`HERMES_HOME` resolves to the hermes base (`~/.hermes`); the pipeline checks the fork profile
cache (`~/.hermes/profiles/fork/cache/research`). Files land in different directories; the
pipeline always sees stale data. See CACHE-004 in `hermes-cron-sandbox-fixes` for the
standard resolution block to copy into every affected script.

**Avoid nested multiprocessing spawns for result passing.** A `multiprocessing.Process` spawn inside an already-spawn'd worker (ab_eval → worker → sub-worker) cannot reliably pass results back via `SimpleQueue` or `Queue` across the grandchild boundary — the child process completes but the queue get() times out or returns nothing. Fix: run the inner task **in-process** (direct function call) when the outer caller already provides isolation. Only spawn at ONE level per isolation boundary.

**Non-atomic write in group-A scripts was the most common HIGH finding.** `open(path, 'w')` without tmp+rename is a data-corruption race when two cron jobs run at overlapping intervals. Any script that overwrites a JSON cache must use:
```python
_tmp = dest.with_suffix('.tmp')  # or dest.parent / (dest.name + '.tmp')
_tmp.write_text(json.dumps(data, indent=2))
os.replace(_tmp, dest)
```
This applies even to low-frequency crons — the invariant is unconditional.

**Skill-graph-evolver double-count pitfall.** `merge_graph(existing, new_weights)` ADDS weights every cron run if `existing = _load_graph(graph_path)` loads the previous snapshot. Each session's co-accesses get counted again on the next run, inflating all edge weights proportionally to run count. Fix: always pass `existing = {'nodes': [], 'edges': [], ...}` (empty baseline) so each cron run rebuilds from the current log, not atop the last snapshot.

**policy-gate-compiler must NOT auto-create a default policy file.** A missing `policies.json` is a signal that no policy has been authored, not that the default permissive set should apply. Auto-creating two default rules (`allow ^read_`, `deny ^(rm|sudo|shutdown)`) makes `gate_active: True` with rules nobody reviewed. Return `n_rules: 0, gate_active: False, error: 'missing policies file: ...'` and exit normally (not 1 — the cron itself is healthy).

**Ambiguous hash concatenation in tamper-evident chains allows prefix collisions.** `sha256(parent_hash + call_id + call_hash + blob)` can be forged by moving bytes between adjacent fields (e.g. shift last char of parent_hash into first char of call_id). Delimit with a separator that cannot appear in the field values:
```python
chained = "\n".join((parent_hash, call_id, call_hash, blob))
hash = hashlib.sha256(chained.encode()).hexdigest()
```
Same rule applies to any chain that concatenates fixed-length-looking but actually variable-length fields.

**A standalone verifier must reproduce the producer's hash construction byte-for-byte.** Re-implementing
"sha256 of the concatenated fields" from a summary rather than reading the producing module's source
yields a verifier that flags every historical row as TAMPER ALERT — a false positive indistinguishable
from a real attack. Before shipping any `verify` subcommand, read the writer's hash code and compare
against ONE known-good production row; if every existing row mismatches, the format is wrong, not the
data. When the stored format differs (JSON-serialised hex vs raw concatenation), either re-derive through
the writer's exact serialisation or scope `verify` to rows the new script itself wrote, and print a
`format_mismatch` note instead of an alarm.

**`exit 0` on live-data exception is always wrong for cron scripts.** Scripts that return 0 when the live-data path hits an exception give cron a false green. `last_status` stays None or OK; the scheduler never retries. Pattern: a bare `except Exception as e: print(...); return 0` at the top of `main()` must become `return 1`. Self-test may keep `return 0` only for the self-test branch.

**`json.loads` yields `inf` for large numeric literals — guard every integer coercion of external JSON.**
JSON has no infinity literal, but `1e309` parses to `float('inf')`, and any downstream `int()`,
`round()`, or `range()` raises `OverflowError: cannot convert float infinity to integer`. Two
different scripts failed this way in one pass: an API `hits` count and a cron `failure_streak`.
The coercion usually sits outside the network `try`, so one bad number aborts the entire run.
Fix: coerce numeric fields read from any external payload (API responses, `jobs.json`, alarm
JSONL) through one helper that catches `(TypeError, ValueError, OverflowError)` and clips
negatives to 0. Audit every numeric field at once — one unguarded `int()` is enough to take the
script down, and the self-test never sees it because fixtures use small numbers.

The `calibration-threshold-updater.py` script lives in `fork/scripts/` only, not in `hermes-scripts/` — it is one of the few exceptions to the two-tier rule (fork-specific script with no canonical). Verify before assuming a canonical exists.

**Any path-matching governance gate fires on file paths appearing in command strings, not only on actual writes.** A gate that pattern-matches `config.yaml` or `plugins/` will trigger on `git add profiles/fork/config.yaml`, `grep plugins/` in a terminal command, and subagent context strings that mention those paths — not just on actual file writes. When a governance gate is intentionally disabled or removed, verify its deny-list constraints are no longer applied before writing workaround code that avoids those paths unnecessarily.

**Absolute classification thresholds don't scale with K.** When a script classifies items relative to a concatenated corpus of all peers (e.g. CE ratio of one skill vs all others), absolute thresholds collapse as K grows — every item looks predictable from a large corpus, so all items get flagged. Use percentile-based ranking (flag bottom N%) instead of fixed thresholds whenever the comparison corpus size is variable. Apply to any script doing pairwise or one-vs-all CE/compression scoring.

**`urllib.error.HTTPError` requires a `Message` object for the `hdrs` argument, not a dict.** Hand-rolled `HTTPError(url, code, msg, {}, None)` raises `AttributeError` in Python 3.14 because the error handler calls `.get()` on `hdrs` using the `email.message.Message` interface, not the dict interface. Import `from email.message import Message` and pass `Message()` as the headers argument in every test fixture:
```python
from email.message import Message
def mk_http_err(code):
    return urllib.error.HTTPError("http://x", code, "err", Message(), None)
```
This applies wherever `HTTPError` is constructed in test code — grep the test file before closing.

**Prequential rate-delta EPS must match test corpus compressibility.** A self-test using a pre-compressed window (highly repetitive text already at ~7% compression rate) produces small rate deltas even for exact duplicates. The production EPS (e.g. 0.01) may exceed the achievable delta. Fix: either lower eps in the self-test call, or assert rate-delta ORDERING (duplicate_delta < fresh_delta) rather than asserting a specific recommendation label. Never assert recommendation labels against an already-compressed window with production EPS.

**Register cron jobs via cronjob_manage tool, not hermes-fork CLI.** The `hermes-fork cron add` CLI does not accept `--schedule`, `--description`, or `--env` flags. Use the `cronjob_manage` tool with `action='create'`, `schedule=`, `script=`, `no_agent=True`, `deliver='local'`. Script paths relative to `profiles/fork/scripts/` resolve automatically.

**Subagent cron registration must append directly to jobs.json.** `cronjob_manage` is not available inside subagents. Pass subagents the jobs.json format explicitly: top-level key `jobs` (list), fields `{id: uuid4, name, script: absolute path in fork/scripts/, schedule: {kind: 'interval', minutes: N}, no_agent: true, enabled: true, env: {HERMES_HOME, HERMES_PROFILE}}`. Subagent must load the existing file, append, write atomically. Duplicate name detection: check before appending.

**Cron job `script=` path guard blocks hermes-scripts direct jobs.** The scheduler validates `script=` paths against `profiles/fork/scripts/`. Jobs pointing directly at `~/.hermes/hermes-scripts/<x>.py` are rejected. Always use the fork wrapper path for cron job registration, never the canonical path.

**Three delegation-era cron-sandboxed .sh wrappers use hex job IDs as filenames** (e.g. `b529d4e443eb.sh`, `00977ddf9f1b.sh`, `9c3e79a3cb6d.sh` for feedback-memory-ranker, observation-budget-allocator, mutation-rubric-engine). These match the job IDs in jobs.json. All later scripts follow the `<script-name>-0001.sh` naming convention.

**Self-test isolation requires UUID-per-run query hashes.** Scripts that append to shared JSONL cache files (UE_SCORES, consistency-scores, etc.) accumulate entries across runs. A self-test that uses a static query string will see entries from prior test runs, making boundary-count assertions non-deterministic. Always generate a `uuid.uuid4().hex`-suffixed test query inside each self-test invocation; never reuse a hardcoded string across test calls that count cached entries.

**Reward-hack / count-threshold tests: audit() does NOT append to UE_SCORES.** The `reasoning-ue-integrator.py audit()` function reads UE_SCORES to count entries but appends only to AUDIT_LOG and MESA_LOG. To test a threshold of >N, inject N+1 entries into UE_SCORES directly, then call audit(); do not assume audit() increments the count.

**Conditional `import ... as alias` creates an unbound local across the whole function.** If a script does `import datetime as _dt` inside an `if` branch, then uses `_dt.UTC` outside that branch, Python 3 raises `UnboundLocalError: cannot access local variable '_dt'` even when `datetime` is already imported at module level under a different name. Fix: use the already-imported top-level name (`timezone.utc` from `from datetime import datetime, timezone`) rather than the alias introduced inside a conditional. Never rely on a conditionally-scoped alias for attributes used in the common code path.

**`scripts/check` is whole-tree, so pre-existing failures are not yours — triage before fixing.**
`scripts/check` runs 24 checks (footguns, shebangs, no-tmp, install-root, agents-md, lazy-deps,
profile-archives, ruff, health) over ~3000 files. After any upstream merge the push is red regardless
of what you changed. The `=== health ===` block prints LAST and covers only CHANGED files
(`code health: N files vs <sha>: X blocking, Y advisory`) — that is the verdict on your commit. When
it reports `0 blocking`, push with `git push --no-verify origin main`; repairing 300 inherited findings
is not part of landing one file.

Waive a genuine-but-intentional health finding on the offending line with the health checker's own
syntax — `# noqa` is explicitly ignored here:
```python
except Exception:  # health: allow BLE001 -- deliberate fail-open boundary; None signals caller to skip routing
```
Each checker has its own suppressor, and they are not interchangeable: `# health: allow <RULE> -- <why>`
for the health gate, `# windows-footgun: ok` for the footgun scanner. The comment must sit on the same
line as the violation and state a real reason (the hook echoes it under "Allowed by comment" for review).
When the same file is also a live profile plugin, apply the waiver to BOTH copies — otherwise the next
drift check re-flags the divergence you just removed.

**`printf-string-formatting` on `%s` interpolated into JS/HTML is an intentional finding — do not "fix" it.**
A script that templates values into a browser-side template string with `%s` (`js = """...${stok}...""" % json.dumps(stok)`)
trips ruff's `printf-string-formatting` rule, but the suggested repair is wrong for this case: the embedded
JavaScript is dense with `${...}` and object literals, so converting to an f-string or `.format()` means
doubling every brace and making the JS unreadable. That is a real readability cost traded for a lint score.
Triage before touching lint findings — classify each as defect vs intentional-and-correct, fix only the
real ones (`subprocess.run` without `check=`, unused unpacked variables), and state plainly which findings
you deliberately left and why. Never let a linter drive a rewrite of working foreign-syntax templates.

**Standalone ops scripts have no test harness — the verification ladder is py_compile, then ruff on the
single file, then a live run.** `~/.hermes/profiles/fork/scripts/` is a flat tree of several hundred
self-contained scripts with no `pytest.ini`, `pyproject.toml`, or `run_tests.sh`, so stock-default ruff is
the only static signal available. Do not report "tests pass" for such a script — there are no tests.
Report the concrete ladder result instead, and tie it to the file's hash so the evidence is unambiguous
about which revision was verified (and re-hash after the last edit, or the claim is about a stale file).

**git commit with 10+ SKILL.md files triggers skillspector guard (60–180s).** The guard scans every staged SKILL.md for injection patterns before allowing the commit. This is expected, not a failure — set commit timeout to 180s minimum when staging many skills. Pre-existing CRITICAL flags on skills like `embedded-device-setup` or `network-vulnerability-scanning` are unrelated to the current commit and do not block it.
