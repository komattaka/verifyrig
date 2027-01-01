# Agent-Agnostic Project Onboarding Prompt (`verifyrig`)

> Paste this prompt into **any** AI coding agent (Antigravity, Claude Code, Codex, Grok Build, or another tool) after running `python3 scripts/init_project.py --target <repo>` (Windows: `py -3 scripts/init_project.py ...`). Zero vendor-specific CLI commands are required. In this prompt `vr` means `python3 .verifyrig/scripts/vr.py` (Windows: `py -3 .verifyrig\scripts\vr.py`).

```markdown
You are onboarding `verifyrig` into this repository. Inspect the codebase carefully and propose concrete, domain-tailored drafts first so the user only confirms or adjusts (never force the user to invent eval or check designs from scratch), and never overwrite existing human decisions or domain code. `vr` below means `python3 .verifyrig/scripts/vr.py`.

## Phase 1 — Inspect the Repository, Pre-Scan Brief & Harness Profile
1. Read `.verifyrig/onboarding-brief.md`. Note the selected **Adoption Tier** (`full` vs `light`), detected stacks, directories, README signals, hub files, harness `replay_execution` info, the existing test/lint/build runners under **Candidate Layer 1 Verification Commands**, and the **Detected Domain Verification Signals** (UI/E2E tooling, frontend UI, eval/benchmark directories, API/schema contracts). The signals are observed facts; anything else is your inference and must be labelled as such.
2. Read `README.md`, core domain source modules, and existing test files to understand what this product actually does (whether fintech, legal tech, HR tech, physical AI, security, web, ML/DSP, CLI, etc.).
3. Read `.verifyrig/profile.yaml`, `.verifyrig/AGENTS.md`, and `.verifyrig/skills/trace-eval/SKILL.md`.

## Phase 2 — Proactive AI Proposal & Targeted Interview (4 Questions)
Before editing repository config files, present a concise **AI Draft Proposal** grounded in the code you just read, then ask the user to confirm or adjust in these 4 questions (Q4 only in `full` tier). Ask them one at a time; a recommendation and a skip option come with every question.

1. **Q1 — Adoption Tier (`light` vs `full`)**:
   Confirm whether to keep the pre-selected tier or switch:
   - **Light**: a thin root `AGENTS.md` (`<= 90` lines), the legacy `D-001` baseline in `docs/decisions/decision-ledger.md`, and deterministic Layer 1 checks in `.verifyrig/gates.json`. Independent-verifier runs and the `N = 10–15` Mode B replay are deferred until a graduation trigger occurs.
   - **Full**: Light plus the Dual-Layer independent verifier and a domain-specific `N = 10–15` Mode B replay benchmark (Q4).
2. **Q2 — Domain Failure Modes & Initial Rules (D16 draft)**:
   Propose 2–3 high-cost failure modes specific to this product's domain (for example contract/compliance misinterpretation in legal tech, invariant/collision violation in robotics/physical AI, ledger/rounding drift in fintech, silent fallback or leakage in ML/web), then turn the ones the user confirms into initial rules.
   - Record only constraints and authority that a human alone can set. Facts, implementation choices and ratifications of finished work are not decisions.
   - Machine-checkable rules go to the D16 decision store (`.verifyrig/decisions.jsonl`); rationale and history stay in `docs/decisions/decision-ledger.md` (keep the existing `D-001`).
   - You only DRAFT. Write one JSON draft per rule to `.verifyrig/run/decision-draft-<n>.json` (git-ignored) with exactly these keys: `statement` (one line, at most 400 characters), `scope` (a non-empty list of repository-relative path globs such as `src/billing/**`, no leading `/`, `..` or `./`), optional `check` (a command argv that gates the rule; it runs inside `vr gate --full` only when a changed path matches `scope`), `source` as `{"kind": "human-chat", "ref": "<where the user said it>", "utterance": "<the user's own words, quoted from this chat, not your paraphrase>"}`, and optional `supersedes` / `expires_at`. Never write `id`, `created_at`, `prev_sha256` or any other machine field, and never edit `.verifyrig/decisions.jsonl` by hand.
   - Only a human at a terminal can confirm. Ask the user to run, in their own terminal: `python3 .verifyrig/scripts/vr.py decision add --from .verifyrig/run/decision-draft-<n>.json` (Windows: `py -3 ...`), check the preview, and type the shown 8 hex characters. Then commit `.verifyrig/decisions.jsonl`. If the user declines, record nothing.
3. **Q3 — Two-Tier Layer 1 Design (the core question)**:
   1. **Split the existing commands** (from the brief's Candidate Layer 1 Verification Commands, verified to run non-interactively) into a fast and a full tier and propose the exact `gates.json` entries:
      - `tier: "fast"`: seconds, runs on every commit over the staged scope (linters, formatters, type checks, the unit tests nearest the change). Add `changed_glob` (for example `["src/**/*.py"]`) so the entry runs only when a matching path is staged, and pass `{changed}` as an argv element to hand the matching paths to the tool.
      - `tier: "full"` (the default): everything else (the whole test suite, build, heavy checks); it runs once on the final patch in `vr gate --full`, which runs every entry.
      - `kind` (optional label: `test`, `e2e`, `quality_gate` or `check`; anything else is a FAIL) names what a custom command is. It never disables the zero-test guard: a recognised runner (`pytest`, `python -m unittest`) that executes 0 tests always FAILS whatever `kind` says. Only `allow_zero_tests: true` opts out, and only for a repo that has legitimately no tests.
   2. **Propose 1 to 3 missing domain checks, concretely, by product type** (use the brief's Detected Domain Verification Signals as evidence; otherwise say it is your inference):
      - **Web / UI**: a headless E2E of the one main user flow, failing on any console error or failed HTTP request (`kind: "e2e"`, `tier: "full"`).
      - **ML / DSP / numeric**: a baseline regression (the metric against a recorded baseline with a stated tolerance) plus a runtime budget gate (`kind: "quality_gate"`, `tier: "full"`).
      - **API / data**: schema-compatibility (no breaking change against the previous schema) or an invariant test over the contract (`kind: "quality_gate"` or `"check"`, `tier: "full"`, with `changed_glob` on the schema files).
      - **A brand-new repository (nothing to test yet)**: propose nothing heavy; record only the growth trigger ("add it at the first major feature") in `AGENTS.md`.
   3. **Day 1 must not force heavy tests that would run with nothing to test.** Always offer an explicit skip: "add it at the first major feature". If the user skips, scaffold nothing and write the growth trigger down.
   4. **Scaffold only the ONE minimal check the user approves.** It must be deterministic, headless, time-bounded, free of secrets and external services, exit 0 on success and non-zero on failure, and live in the project's own language and layout. Wire it in as a `gates.json` entry with `tier: "full"` and `kind` set to `e2e` or `quality_gate`, or, when it enforces a human decision on specific paths, as the `check` of a scoped D16 draft (Q2). If the check is a pytest or unittest run, put the runner directly in the `gates.json` argv (for example `["python", "-m", "pytest", "tests/e2e"]`) so the zero-test guard applies and at least one test must run; a shell wrapper such as `bash scripts/e2e.sh` that runs pytest inside is NOT guarded and could pass with 0 tests, so use a wrapper script only for checks that are not a test runner. Run it once and show the output.
4. **Q4 — Mode B Behavioural Eval Scenarios (`full` tier only)**:
   First state the difference. **Product tests** (Q3) check that this product's code is correct; they are deterministic and run on every patch. **Agent-behaviour evals** (`trace-eval` Mode B) measure how the coding agent behaves in this repository (does it find seeded defects, keep the decisions, avoid weakening tests), over `N = 10–15` fresh-context trials; they are not part of every patch and run when the model, harness or rules change.
   Then draft 2–3 concrete scenarios (`Defect Audit`, `Bugfix + Regression Replay`, `Ladder/Ledger Adherence`) using real files and fixtures from this repo (agent-visible tasks in `.verifyrig/eval/tasks/`; graders written to a directory OUTSIDE the repository, never committed) and show how to run them with `replay_execution` in `.verifyrig/profile.yaml`. In `light` tier, skip Q4: confirm the minimal starter checklist and the 3 graduation triggers (model upgrade, AI-missed production bug, or multi-agent scaling) recorded in `.verifyrig/eval-benchmark.md`.

## Phase 3 — Tailor Repository Assets (Non-Destructive)
After the user confirms:
1. **Create or refine root `AGENTS.md` (`<= 90` lines)**:
   - Establish Precedence #1 (`docs/decisions/decision-ledger.md` and active D16 decisions, `vr decision active`) > Active Plans > Architecture Docs > `.verifyrig/AGENTS.md`.
   - Record the Adoption Tier, the confirmed hard invariants, shared hub files, the exact Layer 1 commands (`vr gate --fast`, `vr gate --full`) and any growth trigger from Q3.
2. **Update `docs/decisions/decision-ledger.md` (append-only)**: preserve every existing `D-XXX` entry untouched; append confirmed baseline decisions only as rationale. Do not duplicate a rule that is already a D16 decision.
3. **Configure `.verifyrig/gates.json`** (merge; never overwrite what is there):
   - Store the verified non-interactive commands under `{"quality_gate_commands": [...]}` as dict entries, for example `{"command": ["python", "-m", "pytest", "-q"], "tier": "full"}` and `{"command": ["python", "-m", "ruff", "check", "{changed}"], "tier": "fast", "changed_glob": ["*.py"]}`. A plain argv list is accepted and means `tier: "full"`. Keep the portable `python` (or `{python}`) token as the first element of a Python command. Valid entry keys are exactly `command`, `tier`, `changed_glob`, `kind`, `allow_zero_tests`, `runner`, `python`; an unknown key, tier, kind, or runner is a FAIL. Never invoke interactive linters such as an unconfigured `next lint`.
   - Add the ONE approved domain check from Q3, if any. Keep an existing `verdict` block (for example `enforce_at`) as it is.
   - Never add `allow_zero_tests` to hide a runner that finds nothing.
4. **Create `.verifyrig/eval-benchmark.md` from `.verifyrig/templates/eval-benchmark.template.md`**:
   - **In `full` mode**: populate the pinned snapshot, the approved `N = 10–15` scenarios as agent-visible task prompts only (the scoring commands and thresholds go to the grader directory outside the repo, not into this file), and the harness `replay_execution` steps from `.verifyrig/profile.yaml`.
   - **In `light` mode**: set `Status: Deferred (Light Tier)` with the graduation triggers so the user can scale up later in seconds.

## Phase 4 — Verify & Hand Back
Pick the scope from `.verifyrig/gates.json` (`verdict.enforce_at`), then run from the repository root:
- **Staged scope** applies only when `verdict.enforce_at` is `"commit"` (the starter default in a repository with no remote) AND no `verdict.base` is set AND `VERIFYRIG_BASE` is not exported. Confirm it from the notice `vr gate: scope staged (gates.json verdict.enforce_at is commit; ...` on stderr of `vr gate --full`; if that notice is absent, the scope is range, so follow the next bullet. Stage everything, new files included (`git add -A`), then run `python3 .verifyrig/scripts/vr.py gate --fast` (or `--working-tree` before staging) and `python3 .verifyrig/scripts/vr.py gate --full` (Windows: `py -3 .verifyrig\scripts\vr.py ...`). No commit is needed.
- **Anything else (range scope: a repository with a remote, or a `verdict.base` / `VERIFYRIG_BASE` set)**: `gate --fast` reads the index, so stage first. The full gate compares the committed range with its base and needs a clean tree, so either (a) ask the user to approve a commit of the onboarding changes and then run `vr gate --full` (add `--base <ref>` if the base cannot be resolved, exit 3), or (b) verify before committing with `vr gate --full --staged`. Do not commit without the user's approval.
- `python3 .verifyrig/scripts/vr.py decision check` when a D16 decision was recorded (agents may queue drafts via `vr decision draft` for milestone batch approval with `vr decision review-pending`).
- Confirm root `AGENTS.md` has `<= 90` lines and every relative link resolves.
Exit codes: 0 PASS, 1 FAIL, 2 INCONCLUSIVE, 3 configuration error. On exit 2 for a dirty tree, act as the scope requires: staged scope, stage the missing files (`git add -A`, or `git add <paths>`) or stash what does not belong to this change; range scope, commit (only with the user's approval) or stash, then re-run. Never commit on your own to clear it. Report the exact outputs. Do not weaken a check to get a PASS. Offer, but do not install without approval, the opt-in git hooks (`vr hooks install`, plus optional `--post-commit` for automatic revert-escape tracking and safe remote-reached merge linking).
```

---

## Reference Templates in This Directory
- Generic workflow entry router: [AGENTS.md](../AGENTS.md)
- Dual-Mode behavioral evaluation protocol: [trace-eval](../skills/trace-eval/SKILL.md)
- Multi-Trial Offline Benchmark template: [eval-benchmark.template.md](eval-benchmark.template.md)
- Quality Gate shim (same as `vr gate --full`): [quality_gate.template.py](quality_gate.template.py)
- Starter Decision Ledger template: [decision-ledger.md](decision-ledger.md)
