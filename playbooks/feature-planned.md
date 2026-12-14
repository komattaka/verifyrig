---
type: playbook
id: feature-planned
read_when: "Planning a multi-module feature, shared hub contract edit or architectural change"
title: "Planned Feature Playbook (feature-planned)"
audience: [reasoning, execution, researcher, verifier]
---

# Playbook: Planned Feature (`feature-planned`)

## When to Use
Multi-module features, shared hub contract edits (schemas, global types, API contracts, dependencies), architectural changes, or anything requiring coordinated parallel execution.

## Roles
- Planning & Tradeoffs: `reasoning` (optionally [arena](../skills/arena/SKILL.md) when design forks diverge)
- Impact Audit: `researcher`
- Implementation: `execution`
- Verifier Audit: `verifier`

## Pre-Flight Lease
- Inspect [blast-radius](../skills/blast-radius/SKILL.md) first.
- Freeze shared hub contract *before* fanning out parallel workers into separate `git worktree` instances.
- Optional routing telemetry: save the brief (with its `Scope` and, if known, `task_class`) and run `vs routing assign --brief FILE --role execution` to get the model, effort and `change_id` to dispatch with (see [verify](../skills/verify/SKILL.md)). It never blocks.

## Steps
1. Read `docs/decisions/decision-ledger.md` and existing architecture specs.
2. Write a concise 1-page plan with explicit **Completion Gates** and **Stop Conditions** (list exact Verification commands).
3. If 2+ viable architectures exist without clear precedence, either present the fork to the user or run a bounded [arena](../skills/arena/SKILL.md) explore-and-compose pass (or `KEEP_BASE`) in isolated workspaces.
4. Implement step-by-step, keeping diffs surgical and updating contract tests alongside each boundary change.
5. Run [clean-diff](../skills/clean-diff/SKILL.md) and full [verify](../skills/verify/SKILL.md) (Layer 1, verifier findings, code-computed verdict).

## Exit Gate
- All plan Completion Gates verified **Measured**, Decision Ledger updated if a new human decision (`D-XXX`) was made, and [ship.md](ship.md) passes.
- When the change introduces a new major user flow, an external contract, or a quantitative quality metric, confirm the matching E2E or domain Quality Gate (`tier: "full"`, `kind: "e2e"` or `"quality_gate"` in `.verifystack/gates.json`) or a D16 scoped check was added or updated.

## Stop Conditions
- Any plan Stop Condition triggers, 2 consecutive gate failures occur, or new design decisions outside the plan arise.
