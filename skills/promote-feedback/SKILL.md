---
type: skill
name: promote-feedback
description: Use when the human gives the same correction a second time, or says "always" or "never". Evaluates whether a rule helped or was confounded, and promotes proven procedures into a check, principle, or D-XXX decision instead of tool memory.
audience: [reasoning, human]
---

# Skill: Promote Feedback to Policy (`promote-feedback`)

> Memory is per tool and per person; proven policy is shared. Unproven or confounded rules stay out (`NO_ENTRY` / `KEEP_BASE`).

## Evaluation & Fail-Closed Guard
- **Outcome (4 values)**: `helped | hurt | no_observed_effect | confounded`.
- Simultaneous rule/skill/prompt edits or a single-run observation MUST be judged **`confounded`**.
- On `confounded` or `no_observed_effect`, record **`NO_ENTRY` / `KEEP_BASE`**; never auto-promote on hunch.
- Separate **workspace-specific facts** (hypotheses to re-verify) from **reusable procedures** (`cue / operation / evidence`) using [promote-feedback.template.md](../../templates/promote-feedback.template.md).

## Procedure
1. **Search first.** Inspect `principles/` and `docs/decisions/decision-ledger.md`; sharpen an existing rule before adding one.
2. **Surface priority.** Implement in order: **Skill (On-demand) -> Script (deterministic) -> Subagent -> Adapter/Hook -> Always-on text**.
3. **Budget offset.** Any Always-on text addition MUST remove equal or greater redundant text.
4. **Target.** Mechanical check (`gates.json` / scan, [no-test-weakening.md](../../principles/no-test-weakening.md)) > single principle (`read_when`, `enforcement`) > `D-XXX` decision ([ledger-precedence.md](../../principles/ledger-precedence.md)).
5. **Human approves.** Show exact diff, link from tool memory, and keep no correction log (memory tools: `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`).
