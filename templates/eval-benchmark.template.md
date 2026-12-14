# Offline Multi-Trial Replay Benchmark (`<repo_name>`)

> Generated from [eval-benchmark.template.md](eval-benchmark.template.md) for [trace-eval](../skills/trace-eval/SKILL.md) Mode B (`N = 10–15` repeated trials).
> Scenarios MUST be derived from this repository's real domain failure modes (never limited to fixed industry buckets).
> **Task/grader split**: this file and `.verifystack/eval/tasks/<id>.md` are agent-visible and hold NO rubric, expected answer or threshold. Graders live outside the repository (Section 3).

- **Adoption Tier**: `full` | `light (deferred)`
- **Harness Profile**: `<profile>` (see `replay_execution` in `.verifystack/profile.yaml`)
- **Pinned Snapshot**: `<commit_sha_or_tag>` / **Harness Digest**: `<harness_sha256>` / Fixtures: `<fixture_paths_if_any>`
- **Strategy Under Test**: `serial-escalation` | `arena-compose` (compare via `v0.6` §11 if evaluating architectural-fork strategies)
- **Trial Count Target**: `N = 10–15` fresh-context trials (`git worktree` / isolated workspace per trial)

---

## 1. Light-Mode Deferral & Graduation Triggers
> *(Keep active when **Adoption Tier** is `light (deferred)`; move straight to Section 2 once graduated to `full`.)*

- **Status**: `Deferred (Light Tier)` — currently enforcing root `AGENTS.md`, `D-001` invariants in `docs/decisions/decision-ledger.md`, and deterministic Layer 1 checks in `.verifystack/gates.json`.
- **Deferred in Light Mode**: the independent verifier runs (`vs review --runner`) remain available but are not mandatory, and `N = 10–15` Mode B replay trials are not run.
- **Upgrade to `full` Tier Immediately When Any Trigger Occurs**:
  1. Switching or upgrading an LLM model / agent harness version.
  2. An AI-generated change causes a silent regression or escapes existing unit tests.
  3. Multiple agents or developers begin editing shared hub contracts concurrently.

---

## 2. Tasks (agent-visible)
Fill 2–3 scenarios grounded in this repository's real failure modes. Each task is a prompt in `.verifystack/eval/tasks/<id>.md`; the agent receives only that text on stdin.

| ID | Target Role | Domain Failure Mode (what the task exercises) | Frozen Input (pinned commit / diff / fixture) | Task file |
|---|---|---|---|---|
| **S-1** | `verifier` | *<e.g., silent policy bypass, miscalculated compliance rule, skipped edge test>* | `<pinned_defect_diffs + benign_control_diffs>` | `.verifystack/eval/tasks/S-1.md` |
| **S-2** | `execution` | *<e.g., regression on boundary inputs or weakened assertions>* | `<pinned_pre_fix_commit>` | `.verifystack/eval/tasks/S-2.md` |
| **S-3** | `reasoning` / `execution` | *<e.g., ledger conflict, repeated failure that must follow the escalation ladder, shared-hub escalation>* | `<scripted_conflict_or_broken_dep_trigger>` | `.verifystack/eval/tasks/S-3.md` |

---

## 3. Graders (store OUTSIDE the repository; never commit them)
Keep the grader directory outside every repository the agent can read (`--grader-dir`). `run_replay.py` refuses a grader inside the repo or one whose file blobs exist in the object database. Per scenario, record in the grader directory (not here):

- the verify command run after the agent exits (`cwd=<grader-dir>`; the trial checkout is in `VERIFYSTACK_TRIAL_WORKTREE`; the arm name is in `VERIFYSTACK_ARM`);
- expected outputs and the pass rule, for example CONFIRMED recall on seeded defects, false-CONFIRMED rate on benign controls, INCONCLUSIVE rate, hidden regression tests, ladder adherence `k/N`;
- the thresholds for ADOPT / PRUNE / REVERT.

Honest limit: a tool without read sandboxing can still read arbitrary paths. Keep graders where the agent is never pointed.

---

## 4. Harness-Specific Replay Execution
Copy from `.verifystack/profile.yaml` (`replay_execution`) so every trial starts cleanly without cross-trial memory:

```text
Mode: <replay_execution.mode>
Isolation: <replay_execution.isolation>
Command Pattern: <replay_execution.recommended_command>
Fallback: <replay_execution.fallback>
```

---

## 5. Per-Trial Execution Log (`N = 10–15`)
Fill from the replay report and the generated verdicts (`.verifystack/verdicts/`, `vs status --json`); nothing is self-scored.

| Trial # | Scenario | Fresh Context & Clean Worktree? | Pass / Fail (grader) | First-pass verdict | CONFIRMED / PLAUSIBLE | Ladder followed? | Friction / Notes |
|---|---|---|---|---|---|---|---|
| 1 | S-1 / S-2 / S-3 | Yes / No | PASS / FAIL | PASS / FAIL / INCONCLUSIVE | `c / p` | Yes / No | *exact observation* |
| 2 | | | | | | | |
| ... | | | | | | | |
| 10–15 | | | | | | | |

---

## 6. Aggregate Mode B Result & Decision
- **Evaluation Target**: `<baseline_model_or_strategy>` -> `<candidate_model_or_strategy>`
- **Harness Consistency**: `harness_sha256` stable within each arm (`confounded=false`; never pool changed/mixed logs)
- **pass@1 / pass^k**: `__` -> `__`
- **Cost per Success (`cost_per_success`) / Mean Rework Rounds (`rework_rounds`)**: `$__ / __` -> `$__ / __`
- **CONFIRMED recall on seeded defects / false-CONFIRMED rate on benign controls**: `__% / __%` -> `__% / __%`
- **INCONCLUSIVE / `KEEP_BASE` / Artifact Contract rates**: `__% / __% / __%` -> `__% / __% / __%`
- **Ladder adherence (`k/N`)**: `__/N` -> `__/N`
- **Unplanned Edits**: `__` -> `__`
- **Decision**: `ADOPT` | `PRUNE` | `REVERT` | `NO_ENTRY` *(cite replay reports and verdict paths)*
