---
type: playbook
id: feature-light
read_when: "Adding an isolated UI or single-module feature that does not touch a shared hub contract"
title: "Lightweight Feature Playbook (feature-light)"
audience: [execution, verifier]
---

# Playbook: Lightweight Feature (`feature-light`)

## When to Use
UI polish, isolated component additions, or bounded single-module features that do **not** alter shared hub contracts or experiment metrics. (Skips heavyweight planning docs for speed.)

## Roles
- Implementation: `execution`
- Verifier check: `verifier` (before ship; report per [R6](../principles/independent-verifier.md))

## Pre-Flight Lease
- Auto-declare 2-line `Write Scope` and `Frozen Contracts` ([parallel-scope-lease.md](../principles/parallel-scope-lease.md)).
- Concurrent sessions MUST run in `git worktree` / isolated workspace (`share`/`branch`).
- **Hub Escalation Trigger**: If [blast-radius](../skills/blast-radius/SKILL.md) detects edits to shared types, DB/API schemas, router entries, or dependency manifests -> immediately escalate to [feature-planned.md](feature-planned.md).
- Optional routing telemetry: run `vr routing assign --brief FILE --role execution` (or `--goal TEXT --area PATH`) to get the model, effort and `change_id` to dispatch with (see [verify](../skills/verify/SKILL.md)). It never blocks.

## Steps
1. Confirm compatibility with `docs/decisions/decision-ledger.md` and `vr decision active` (queue emerging decisions during fast iteration with `vr decision draft`, then batch-approve at milestones with `vr decision review-pending`).
2. Build the smallest clean implementation directly inside the declared `Write Scope`.
3. Add deterministic tests covering edge cases and non-trivial invariants ([mutation-backed-tests.md](../principles/mutation-backed-tests.md)).
4. Verify runtime behavior cleanly (E2E/DOM/API smoke check with 0 console/network errors).
5. Run a low-friction fresh-context spot audit before shipping (no `layer1.json` or Mode B overhead):
   - Brief only: `vr review --prepare --spot --lens security --lens state-integrity`
   - Headless runner: `vr review --runner --spot --lens security --lens state-integrity --author-tool <tool> --author-model <model> --author-tier standard`
   - Add `--lens product-contract` or project-owned `.verifyrig/review-lenses/<name>.md` as needed.
6. Run [ship.md](ship.md).

## Exit Gate
- Passing Layer 1 tests + Layer 2 `verify` pass on diff hygiene and contract non-conflict.

## Stop Conditions
- Hub contract escalation triggers, 2+ divergent UX/architecture choices require human input, or 2 consecutive failures occur.
