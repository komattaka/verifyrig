---
type: principle
id: mutation-backed-tests
read_when: "When writing new test suites or modifying core algorithms / UI workflows"
enforcement: soft
title: "Tests Must Be Able to Fail (Soft Guideline)"
audience: [execution, verifier]
---

# Principle: Tests Must Be Able to Fail (Soft Guideline)

AI agents easily write tautological or over-mocked tests that pass even when production logic is broken.

- **Definition of a Valid Test**: A test only counts if reverting or breaking the target invariant makes it **fail cleanly**.
- **What the kit does**: `vr revert-check --test-cmd <argv>` runs the changed test files against the pre-change (base) code in a disposable worktree and requires a failing run with tests actually executed. It is a cheap deterministic check of one "mutant", the code before the change. It is not mutation testing.
- **What the kit does not do**: it does not run or enforce mutation testing. Real mutation tools (mutmut, Stryker, cargo-mutants, go-mutesting) are slow and uneven across platforms; add yours as a `full`-tier entry in `.verifyrig/gates.json` if you want it enforced.
- **Cleanup Protection**: Re-run the tests (and `vr revert-check` for new tests) after any pruning ([clean-diff](../skills/clean-diff/SKILL.md)); never trade a test away to make a diff smaller.
