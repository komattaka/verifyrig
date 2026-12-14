---
type: playbook
id: refactor
read_when: "Restructuring code with zero intended behavior change"
title: "Refactor Playbook (refactor)"
audience: [execution, verifier]
---

# Playbook: Refactor (`refactor`)

## When to Use
De-duplicating logic, extracting shared helpers, decomposing oversized modules, or cleaning legacy code with **zero intended behavior change**.

## Roles
- Survey: `researcher`
- Execution: `execution`
- Verification: `verifier`

## Pre-Flight Lease
- Declare `Write Scope` and assert `Frozen Contracts` (all public APIs, CLI flags, schemas, and tests remain backward compatible).
- Optional routing telemetry: save the brief (with its `Scope` and, if known, `task_class`) and run `vr routing assign --brief FILE --role execution` to get the model, effort and `change_id` to dispatch with (see [verify](../skills/verify/SKILL.md)). It never blocks.

## Steps
1. Verify existing test coverage on the target module; if shallow or missing, add characterization/property tests *before* moving code ([mutation-backed-tests.md](../principles/mutation-backed-tests.md)).
2. Apply structural refactor in small, reviewable steps without mixing feature changes or metric tuning.
3. Run [clean-diff](../skills/clean-diff/SKILL.md) to eliminate leftover dead paths and confirm test and revert-check parity does not drop.
4. Re-run the full Layer 1 test/type/lint suite and Layer 2 Contract verification.

## Exit Gate
- All pre-existing and characterization tests pass with zero weakened assertions ([no-test-weakening.md](../principles/no-test-weakening.md)), diff strictly within `Write Scope`.

## Stop Conditions
- Behavior unexpectedly changes or breaks downstream callers -> stop and split behavior change into [bugfix.md](bugfix.md) or [feature-planned.md](feature-planned.md).
