---
type: playbook
id: bugfix
read_when: "Fixing or reproducing a defect with a clear expected behavior and localized scope"
title: "Bugfix Playbook (bugfix)"
audience: [reasoning, execution, verifier]
---

# Playbook: Bugfix (`bugfix`)

## When to Use
Fixing a reproducible defect with a clear expected behavior and localized scope.

## Roles
- Diagnosis: `researcher` (output contract in [brief.md](../templates/brief.md)) -> `reasoning`
- Implementation: `execution`
- Verification: `verifier` (if shared contracts or non-trivial logic changed)

## Pre-Flight Lease
- Declare 2-line `Write Scope` and `Frozen Contracts` per [parallel-scope-lease.md](../principles/parallel-scope-lease.md).
- If fix requires altering shared hub contracts, escalate to [feature-planned.md](feature-planned.md).
- Optional routing telemetry: save the brief (with its `Scope` and, if known, `task_class`) and run `vr routing assign --brief FILE --role execution` to get the model, effort and `change_id` to dispatch with (see [verify](../skills/verify/SKILL.md)). It never blocks.

## Steps
1. Check `docs/decisions/decision-ledger.md` ([ledger-precedence.md](../principles/ledger-precedence.md)) to confirm the behavior isn't an intentional constraint.
2. **Write a failing reproduction test first** (`unit`, `property`, or E2E) that fails on the current bug ([mutation-backed-tests.md](../principles/mutation-backed-tests.md)).
   Recommended: after committing the fix, run `python3 .verifyrig/scripts/vr.py revert-check --test-cmd <your test command>`; it must exit 0 (the new tests fail on the base code and tests actually ran). It can also be an optional `full`-tier gate.
3. Implement the minimal surgical fix ([minimal-surgical-diff.md](../principles/minimal-surgical-diff.md)).
4. Confirm the new test and full relevant test suite pass after the final edit ([prove-it-works.md](../principles/prove-it-works.md)).
5. Hand off to [ship.md](ship.md).

## Exit Gate
- Failing-before / passing-after reproduction evidence (**Measured**), zero weakened assertions ([no-test-weakening.md](../principles/no-test-weakening.md)).

## Stop Conditions
- A failed round follows the ladder: fresh implementer, then a higher tier, then stop ([escalation-ladder.md](../principles/escalation-ladder.md)).
