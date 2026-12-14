---
type: playbook
id: ship
read_when: "Preparing a completed change for commit and push"
title: "Ship Playbook (ship)"
audience: [execution, verifier]
---

# Playbook: Ship (`ship`)

## When to Use
Final preparation, verification, cleanup, commit, and push for any completed task.

## Roles
- Cleanup & Gate Run: `execution`
- Final Audit (for non-trivial / multi-file changes): `verifier`

## Pre-Flight Lease
- Confirm `git status` contains zero unrelated scratch files, secrets, or cross-session leaks.

## Steps
1. Run [clean-diff](../skills/clean-diff/SKILL.md) to prune unused imports, dead helpers, debug logs, and AI boilerplate — with automatic test re-verification (and `vs revert-check` for new tests).
2. Run [verify](../skills/verify/SKILL.md) (`vs gate --full`, then `vs review --runner ...`; pass no scope flag, the scope comes from `.verifystack/gates.json`: with `enforce_at: "commit"` stage the task files first (new files included), then gate, then review, then commit; an INCONCLUSIVE "not clean" means stage or stash, not commit, with `"push"` commit first):
   - **Layer 1 (Deterministic)**: unit/property tests (plus any mutation tool you added as a `full` entry), typecheck/build, E2E checks, and [quality_gate.template.py](../templates/quality_gate.template.py).
   - **Layer 2 (Multi-Criteria LLM Verifier)**: 5-criteria pass for non-trivial changes; report it by its recorded `attested_by` ([R6](../principles/independent-verifier.md)).
   - **Meta-Change Auto-Trigger**: if an LLM model, `profiles/*.yaml`, `AGENTS.md`, an `enforcement: hard` principle, or `verify`/`trace-eval` spec changed, also run [trace-eval](../skills/trace-eval/SKILL.md) automatically.
3. Inspect `git diff --cached` / `git status` and stage **only** files belonging to the active task (with `enforce_at: "commit"`, do this before step 2).
4. Create granular conventional commit(s) and push without ever bypassing hooks (`--no-verify` is forbidden per [no-test-weakening.md](../principles/no-test-weakening.md)).
5. If a recurring correction or escaped defect surfaced during the task, run [promote-feedback](../skills/promote-feedback/SKILL.md) instead of leaving prose notes in tool memory.

## Exit Gate
- Both Layer 1 and Layer 2 gates PASS after the *final* edit; working tree clean of task leftovers; commit & push verified.

## Stop Conditions
- Pre-commit, pre-push, or Quality Gate keeps failing for the same root cause -> follow the ladder ([escalation-ladder.md](../principles/escalation-ladder.md)).
