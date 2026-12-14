---
type: skill
name: arena
description: Controlled multi-approach explore-and-compose skill for genuine architectural forks; evaluates isolated implementations with Layer 1 results, failure logs, and verdict comparison and selectively composes proven elements while preserving the artifact contract.
audience: [reasoning, execution, verifier]
---

# Skill: Bounded Explore & Selective Compose (`arena`)

> Triggered only at genuine architectural forks under [feature-planned.md](../../playbooks/feature-planned.md) or [experiment.md](../../playbooks/experiment.md) — never for routine edits.

## Roles
- Competing Builders: 2+ `execution` workers in isolated workspaces (`git worktree` / `share` / `branch`) with complementary scopes (e.g., process/safety/test-integrity focus vs domain-spec/edge-case focus)
- Arbiter: `reasoning` (the `verifier` role only produces findings; the verdict is computed by `vr`)

## When to Use
- 2+ fundamentally distinct designs exist and speculation cannot settle correctness, ergonomics, or accuracy cleanly.
- Your harness profile supports parallel isolated workspaces ([parallel-scope-lease.md](../../principles/parallel-scope-lease.md)).

## Procedure
1. **Freeze Shared Artifact & Acceptance Contract**: Define identical input fixtures, requested output specifications, API contracts, file structure, Layer 1 tests/metrics, and `Write Scope` boundary before branching competitors.
2. **Explore Competing Prototypes in Isolation**: Launch up to 2–3 isolated runs with distinct review/design scopes (keep implementations minimal and cleanly scoped).
3. **Compare Diffs, Failure Logs & Verdicts ([verify](../verify/SKILL.md))**:
   - Inspect each candidate's diff, Layer 1 metrics (**Measured** accuracy, latency/RTF, test and revert-check pass), and exact failure logs / traces.
   - Compare the verdicts ([verify](../verify/SKILL.md)) by their CONFIRMED and PLAUSIBLE finding counts (a candidate with any CONFIRMED finding loses to one without). There are no scores.
4. **Selective Compose (or `KEEP_BASE`)**:
   - **Select & Compose**: Instead of winner-only selection, selectively compose verified tests, constraints, and implementation elements across candidates when the combined patch beats any single candidate.
   - **Artifact Contract**: NEVER alter requested output specifications, API contracts, or file structure merely to make review or verification easier.
   - **No ungrounded merge from failing candidates**: Importing any test, constraint, or element from a gate-failing or incomplete candidate requires explicit trace / failure-log evidence justifying why that isolated element is valid.
   - **`KEEP_BASE` allowed**: If no candidate or composition demonstrably improves over the baseline with measured evidence, retain the baseline (`KEEP_BASE`) rather than forcing a merge.
5. **Finalize via [ship.md](../../playbooks/ship.md)**: Clean up candidate workspaces (`worktree remove` / kill isolated shares), run [clean-diff](../clean-diff/SKILL.md), and re-run full Layer 1 + independent verifier on the final composed patch end-to-end.
