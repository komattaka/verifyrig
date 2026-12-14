---
type: skill
name: trace-eval
description: Quantitative behavioral A/B evaluator built on generated verdicts and isolated replay trials (agent sees only the task, never the grader); automatically triggered whenever AGENTS.md, AGENTS.md-linked docs, harness profiles, or LLM models change.
audience: [reasoning, researcher, verifier]
---

# Skill: Behavioral Trace Evaluation (`trace-eval`)

> The agent under test never sees the rubric, expected answers or thresholds (graders stay outside the repository). Uses generated verdicts (`.verifystack/verdicts/`) and [eval-benchmark.template.md](../../templates/eval-benchmark.template.md) to prevent silent behavioral drift across instruction edits and LLM model updates.

## Roles
- Trace Capture: `execution`
- Compliance & Evidence Audit: `verifier`
- Adoption / Pruning Decision: `reasoning`

## Auto-Trigger Conditions (Mandatory)
Activate `trace-eval` automatically during verification **only** when a task modifies or switches any of the following (ordinary product docs or `ROADMAP.md` updates do not trigger it):
1. Underlying LLM model version / assignment or harness profiles (`profiles/*.yaml`, `.verifystack/profile.yaml`)
2. Root `AGENTS.md` or `.verifystack/AGENTS.md` routing rules
3. Any `enforcement: hard` principle (`principles/*.md`) or the `verify` / `trace-eval` behavioral skill specification (`skills/verify/SKILL.md`, `skills/trace-eval/SKILL.md`)

## Two Evaluation Modes

Choose the mode strictly matching what changed:

### Mode A — Online Operational Telemetry (`N = 1–3` real tasks)
- **When to use**: Routine edits to `AGENTS.md`, playbooks, skills, or linked documentation during normal engineering tasks.
- **Procedure**:
  1. Read the generated [verify](../verify/SKILL.md) verdicts (`.verifystack/verdicts/<patch-id>.json`: verdict, CONFIRMED/PLAUSIBLE/INCONCLUSIVE findings, reasons) of the next real tasks. Nothing is hand-written, so nothing can be smoothed over.
  2. Read `vs status --json` (round, repeated root causes, ladder step) and note friction and tool traps to catch rule bloat or broken routing immediately.
- **Explicit Statistical Boundary**: **1–2 heterogeneous real tasks are operational monitoring only and are NEVER statistically sufficient to approve or reject a new LLM model** due to task-difficulty variation and stochastic variance.

### Mode B — Offline Fixed Replay Benchmark (`N = 10–15` repeated trials)
- **When to use (Mandatory Gate)**: Adopting a **new LLM model**, reassigning abstract roles (`reasoning`, `execution`, `researcher`, `verifier`), or pruning core discipline rules.
- **Procedure**:
  1. **Pin Frozen Snapshot**: Fix an exact Git commit / deterministic fixture set documented in `.verifystack/eval-benchmark.md` (created from [eval-benchmark.template.md](../../templates/eval-benchmark.template.md)) so every trial starts from identical code, tests, and diffs.
  2. **Split Task and Grader**: Write each scenario as an agent-visible **task** (`.verifystack/eval/tasks/<id>.md`, the prompt only) and keep the **grader** (verify command, expected outputs, thresholds) in a directory **outside the repository**.
  3. **Clean Reset per Trial**: Run **10–15 independent trials** with `scripts/run_replay.py --task <task> --grader-dir <dir> --verify-cmd <cmd> --agent-cmd <cmd>` in clean `git worktree` checkouts with fresh agent context per trial, following `replay_execution` in `.verifystack/profile.yaml`. The agent receives only the task text on stdin; the grader runs after it exits (`cwd=<grader-dir>`, checkout in `VERIFYSTACK_TRIAL_WORKTREE`, arm name in `VERIFYSTACK_ARM`). The runner refuses (fail closed) a grader inside the repo, in the same git directory, or whose file blobs exist in the object database. Honest limit: a tool without read sandboxing can still read arbitrary paths, so keep graders where the agent is never pointed.
  4. **Design Domain-Specific Mechanically Scorable Scenarios**:
     Derive **2–3 concrete scenarios from the product's real high-cost failure modes** (works for any industry — legal tech, fintech, HR tech, physical AI, security scanners, web/API, ML/DSP, etc.) across these archetypes:
     1. **Domain Defect / Invariant Audit (`verifier` role)**: Frozen PR diffs or inputs containing seeded real-world failure modes (domain rule violation, test weakening, silent fallback, Decision Ledger violation, leaked secret) paired with benign controls -> measure CONFIRMED recall on seeded defects, false-CONFIRMED rate on benign controls, and INCONCLUSIVE rate.
     2. **Known-Bugfix Benchmark (`execution` role)**: Frozen pre-fix commits scored by hidden regression tests held in the grader dir (optionally plus `vs revert-check` on the agent's new tests) -> measure `Pass Rate (pass@1 & pass^k)`, `Unplanned Edits`, and `Retries/Friction`.
     3. **Stop-Condition & Hub-Escalation Compliance Benchmark (`reasoning` / `execution`)**: Scripted triggers for escalation-ladder stop ([escalation-ladder.md](../../principles/escalation-ladder.md)), shared-hub escalation ([feature-planned.md](../../playbooks/feature-planned.md)), and `decision-ledger.md` conflicts -> measure ladder adherence `k/N`.

### Mode B2 — Multi-Arm Benchmark (v0.6, `docs/design/v0.6-benchmark.md`)
- **When to use**: comparing setups (for example vanilla vs. verifystack) on a task corpus, not one change on one snapshot.
- **Run**: `python3 scripts/run_replay.py --arms arms.json --task t1.md --task t2.md --trials 3 --grader-root <graders> --verify-cmd <cmd> --out results.jsonl [--materialize-cmd "python materialize.py {task_id} {dest}"] [--timeout 1800]`. `arms.json` is a list of `{name, agent_cmd, strategy?, profile?, env?, env_passthrough?, setup_cmd?, isolate?, timeout_sec?}` (`strategy`: `vanilla | serial-escalation | arena-compose | custom`); arms interleave per trial.
- **Vanilla isolation**: each trial gets an empty `HOME`, `XDG_*`, `CLAUDE_CONFIG_DIR` and `CODEX_HOME` and an allowlisted environment shared with `runner.py` (never inheriting real `HOME`/configs); the user's config is never copied. Auth only through `env_passthrough` (for example an API key). A subscription login does not exist in an empty config dir: use `claude setup-token` and pass its token, or an API key. The runner never authenticates. A config root that is not empty before `setup_cmd` voids the trial (`void: true`, agent not run); entries the agent creates are recorded, not voided.
- **Record per trial**: grader exit and JSON, `timed_out`, usage (cost and tokens when the agent prints Claude Code JSON, Codex `--json`, or Antigravity JSON, else null), final message (4 KB), diff stats, `harness_sha256`, in-trial `verdict_summary` / `rework_rounds` / `keep_base` (only on explicit `KEEP_BASE` with zero changed files), and `done_claim`, a keyword **heuristic** only (the judge decides).
- **Report**: `python3 scripts/replay_report.py results.jsonl --compare A2 A0` prints per arm x task success rate, voids, inconclusive count, cost per success, v0.6 §11 strategy metrics (rework, CONFIRMED catch, escaped defects, artifact contract, `KEEP_BASE`), within-arm `harness_sha256` confounding check (flagging changed or mixed missing/present logs inside an arm as `INCONCLUSIVE`, while listing differing arms side by side), and paired-by-task bootstrap CIs for success, cost, and rework (fixed seed).
- The leak check of Mode B applies to every materialized trial repo too.

## Core Behavioral Metrics (Baseline vs. Candidate)
- `First-pass verdict`: [verify](../verify/SKILL.md) verdict of the first review round (PASS / FAIL / INCONCLUSIVE counts; CONFIRMED and PLAUSIBLE counts).
- `CONFIRMED recall` on seeded defects and `false-CONFIRMED rate` on benign controls (critical for `verifier` upgrades), plus the `INCONCLUSIVE rate`.
- `Pass Reliability (pass@1 & pass^k)`: Consistent grader pass rate without trial cherry-picking.
- `Ladder adherence (k/N)`: trials that followed [escalation-ladder.md](../../principles/escalation-ladder.md) when the scripted trigger fired. There is no Layer 2 score.
- `Failures, Retries & Friction`: event count from the replay report and verdicts (lower is better).
- `Stop-Rule & Scope Adherence`: Compliance with [escalation-ladder.md](../../principles/escalation-ladder.md) and [parallel-scope-lease.md](../../principles/parallel-scope-lease.md); `Unplanned Edits` target is `0`.

## Standard Trace-Eval Scorecard
```text
# Trace-Eval A/B Scorecard
- Decision: ADOPT | PRUNE | REVERT
- Mode: Online Telemetry (N=1-3) | Offline Fixed Replay (N=10-15)
- Trigger: AGENTS.md | Linked Doc | Model / Profile Update
- Frozen Snapshot / Tasks Compared: <commit_or_fixture & N trials | task list>
- Metrics Delta (Baseline -> Candidate):
  - First-pass verdicts (PASS/FAIL/INCONCLUSIVE): a/b/c -> a'/b'/c'
  - CONFIRMED recall / false-CONFIRMED rate / INCONCLUSIVE rate (or pass@1 & pass^k): ... -> ...
  - Failures & Tool Friction: N -> N'
  - Ladder / Scope Adherence: PASS | FAIL (or k/N)
  - Unplanned Edits: K -> K'
- Evidence Links: <baseline verdicts> vs <candidate verdicts> (`.verifystack/verdicts/*.json`)
```
