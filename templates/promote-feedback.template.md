# Feedback Promotion & Evaluation Record

Use this record when running `promote-feedback` so workspace-specific quirks are separated from reusable policy, and confounded changes fail closed (`NO_ENTRY` / `KEEP_BASE`).

## 1. Evaluation Verdict
- **Outcome** (pick exactly one): `helped | hurt | no_observed_effect | confounded`
- **Decision**: `PROMOTE | NO_ENTRY | KEEP_BASE`
  - `NO_ENTRY` / `KEEP_BASE` is a valid, expected conclusion whenever outcome is `no_observed_effect` or `confounded`.
- **Confounding Check**:
  - Were multiple rules, skills, prompts, or model/effort settings changed simultaneously without isolation? (`yes | no`)
  - Is there only a single-run observation rather than repeated / controlled evidence? (`yes | no`)
  - If **either** is `yes`, classify outcome as **`confounded`** and record **`NO_ENTRY` / `KEEP_BASE`** (do NOT promote).

## 2. Implementation Surface & Budget Check
- **Chosen surface** (strict priority order): `Skill (On-demand) -> Script (deterministic) -> Subagent -> Adapter/Hook -> Always-on text`
- **Always-on budget offset** (required if touching `AGENTS.md` or always-loaded rules): list exact lines/sections removed so net Always-on context shrinks or stays flat.

## 3. Separated Knowledge Record

### A. Workspace-Specific Facts (Hypotheses — re-verify on other tasks)
- **Observation**: `<repository paths, local tooling behavior, or task-specific conditions>`
- **Why not universal**: `<what might differ in another repo or task>`

### B. Reusable General Procedure (Eligible only when outcome == helped)
- **cue**: `<exact condition or signal that should trigger this rule/check>`
- **operation**: `<deterministic check or concrete instruction to apply>`
- **evidence**: `<measured before/after comparison (runs, verdict outcomes, or test failures prevented)>`
