# AGENTS.md — verifyrig Entry Router

> Thin router (< 90 lines). Load files progressively via the routing table below instead of pre-loading everything.

## 1. Precedence (Highest Wins)
1. **Human Decision Trace Ledger** (`docs/decisions/decision-ledger.md`) — append-only, never overridden by playbooks or agent improvisation. See [ledger-precedence.md](principles/ledger-precedence.md).
2. **Active Task Plan** (required for `feature-planned` and `experiment` tasks).
3. **Repository Contracts & Architecture Specs**.
4. **This Router (`AGENTS.md`)** and [principles/](principles/ledger-precedence.md).

## 2. Hard Stop Conditions
Stop immediately, report exact facts/logs, and ask the user or re-plan when any condition fires:
- Review or gate failures follow the **escalation ladder**: round 3 (or round 2 at the top tier) is a STOP ([escalation-ladder.md](principles/escalation-ladder.md)); `vr status` shows the round.
- **2+ divergent design approaches** require product/human judgment.
- Modifying a **shared hub contract** (types, DB/API schema, dependency manifest, core router) during a `feature-light` task -> escalate to [feature-planned.md](playbooks/feature-planned.md).
- Any instruction conflicts with `decision-ledger.md`.

## 3. Automatic Pre-Flight Parallel Lease
Before editing in concurrent worker (`worktree`/`share`/multi-session) or hub-adjacent sessions ([parallel-scope-lease.md](principles/parallel-scope-lease.md); optional for isolated serial single-session edits):
- Run `scripts/preflight.py` (when installed) and declare a brief 2-line **Write Scope** and **Frozen Contracts**.
- Multi-agent / parallel sessions MUST use `git worktree` or isolated workspaces (`share`/`branch`). Never share one mutable working tree across concurrent writers.

## 4. Capability Role Routing
Playbooks and skills reference abstract roles (`reasoning`, `execution`, `researcher`, `verifier`) and tiers (`light`, `standard`, `high`). Resolve concrete models strictly from your harness profile; use the tool's native orchestration, the kit defines only the verifier ([native-orchestrator-first.md](principles/native-orchestrator-first.md)):
- Generic (any agent): [generic.yaml](profiles/generic.yaml)
- Antigravity: [antigravity.yaml](profiles/antigravity.yaml)
- Claude Code: [claude-code.yaml](profiles/claude-code.yaml)
- Codex: [codex.yaml](profiles/codex.yaml)
- Grok Build: [grok-build.yaml](profiles/grok-build.yaml)

## 5. Playbook & Skill Routing Table

| Intent | Load Playbook | Core Skills & Hard Principles |
|---|---|---|
| Understand bug / codebase behavior | [investigate.md](playbooks/investigate.md) | [how-why](skills/how-why/SKILL.md), [blast-radius](skills/blast-radius/SKILL.md) |
| Reproduce and fix defect | [bugfix.md](playbooks/bugfix.md) | [prove-it-works.md](principles/prove-it-works.md), [mutation-backed-tests.md](principles/mutation-backed-tests.md) |
| Isolated UI / small feature (non-hub) | [feature-light.md](playbooks/feature-light.md) | [parallel-scope-lease.md](principles/parallel-scope-lease.md), [minimal-surgical-diff.md](principles/minimal-surgical-diff.md) |
| Shared hub contract / multi-module feature | [feature-planned.md](playbooks/feature-planned.md) | [blast-radius](skills/blast-radius/SKILL.md), [arena](skills/arena/SKILL.md) |
| Behavior-preserving cleanup | [refactor.md](playbooks/refactor.md) | [clean-diff](skills/clean-diff/SKILL.md), [no-test-weakening.md](principles/no-test-weakening.md) |
| ML / DSP / numeric metric tuning | [experiment.md](playbooks/experiment.md) | [explain-the-number.md](principles/explain-the-number.md), [no-silent-fallback.md](principles/no-silent-fallback.md) |
| Final verification, diff hygiene & push | [ship.md](playbooks/ship.md) | [clean-diff](skills/clean-diff/SKILL.md), [verify](skills/verify/SKILL.md) |
| Update `AGENTS.md`, `profile.yaml`, or hard principles | [ship.md](playbooks/ship.md) | [trace-eval](skills/trace-eval/SKILL.md) (auto-triggered) |

## 6. Verification Invariant (`vr` = `python3 .verifyrig/scripts/vr.py`)
1. **Layer 1**: `vr gate --full` (real tests, static scans; every check PASS or FAIL). Pass no scope flag: `.verifyrig/gates.json` sets it (`enforce_at: commit` = staged: stage first including new files, then gate, then review, then commit; "not clean" means `git add -A` or stash, not commit). Never weaken assertions ([no-test-weakening.md](principles/no-test-weakening.md)).
2. **Verdict**: a verifier ([independent-verifier.md](principles/independent-verifier.md)) returns findings per [verify](skills/verify/SKILL.md); `vr review --runner` (attested) or `vr verdict record` computes PASS/FAIL/INCONCLUSIVE for the patch-id, `vr verdict check` must exit 0 before shipping. The LLM never decides pass or fail. Report the verification by its recorded `attested_by`; only `vr` is independent (R6 in [independent-verifier.md](principles/independent-verifier.md)). Opt-in git hooks (`vr hooks install`) and `vr ci` enforce it.
3. **Meta-Change Auto-Trigger (`trace-eval`)**: Automatically run [trace-eval](skills/trace-eval/SKILL.md) when modifying LLM models, `profiles/*.yaml`, `AGENTS.md`, `enforcement: hard` principles, or `verify`/`trace-eval` specs.
4. **Human decisions (D16)**: read `vr decision active` before design choices (same precedence as the ledger). An agent drafts (`vr decision add --from FILE`); only a human at a terminal confirms. Never hand-edit `.verifyrig/decisions.jsonl`; `vr decision check` and `vr gate --full` catch it.
5. **Traceability**: Label unexecuted hypotheses as *Inferred*, observed outputs as *Measured*, and cite 1-line `Principle / Decision ID` only at real design forks ([decision-trace-citation.md](principles/decision-trace-citation.md)).
