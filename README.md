# verifyrig

**Dual-Layer Verification & Discipline Starter Kit for AI Coding Agents**  
*SRE / Platform Hard Constraints × Disciplined Agent Workflows × Multi-Criteria `LLM-as-a-Verifier` (arXiv:2607.05391)*

[![CI](https://github.com/komattaka/verifyrig/actions/workflows/ci.yml/badge.svg)](https://github.com/komattaka/verifyrig/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Current version: **v0.9.0** (SemVer — v0.5 core + v0.6 benchmark harness + v0.7 measured routing steps 1–3 + v0.9 official kit manifest & verified upgrade flow; see [CHANGELOG.md](CHANGELOG.md)).
Design docs: [v0.5 fusion](docs/design/v0.5-fusion.md) | [v0.6 benchmark](docs/design/v0.6-benchmark.md) | [v0.7 measured routing](docs/design/v0.7-measured-routing.md) | [v0.9 kit manifest](docs/design/v0.9-kit-manifest.md).
One-page design overview: [English](docs/design-overview.md) / [日本語](docs/design-overview.ja.md).

---

## Why `verifyrig`?

Built and refined across real ML, audio DSP, and full-stack product engineering (while taking minimalist inspiration such as *"Less, but better"* and runtime-proof thinking from workflows like `pstack`), **`verifyrig`** goes beyond prompt-only or fixed PR-centric agent rules by pairing disciplined workflows with **SRE / Platform hard constraints and quantitative verification**:

1. **Hard Constraints alongside Soft Guidelines**: Hard Layer 1 gates (every check PASS or FAIL), opt-in Git hooks and CI, a zero-tests guard, anti-tampering checks, and `vr revert-check` (new tests must fail on the base code) make shallow or weakened tests fail loudly. The kit does not run or enforce mutation testing; add your own tool as a `full` gate entry if you want it.
2. **Dual-Layer Verification**:
   - **Layer 1 — Deterministic Verifier**: Unit tests, property tests, end-to-end assertions, static diff/secret checks.
   - **Layer 2 — Evidence-bound findings, code-computed verdict**: an independent verifier checks 5 categories (`correctness`, `contract`, `decision`, `test_integrity`, `hygiene_security`) and emits CONFIRMED (traced to `path:line`) or PLAUSIBLE findings; `vr verdict` computes `PASS | FAIL | INCONCLUSIVE` from them and binds it to the patch-id. The LLM never scores the change.
3. **Human Decisions Never Get Overwritten**: An append-only Decision Trace Ledger outranks playbooks, principles, and agent improvisation.
4. **Parallel-Safe by Construction**: Risk-tiered playbooks + automatic 10-line Write Scope Leases + automatic escalation when touching shared hub contracts (`types`, `schema`, `package.json`), paired with `git worktree` / isolated workspaces.
5. **Harness & Model Portable**: Playbooks and skills reference 4 abstract roles (`reasoning`, `execution`, `researcher`, `verifier`) mapped cleanly per environment in [profiles/](profiles/generic.yaml).

```mermaid
flowchart LR
  Req["Task Request"] --> Router["AGENTS.md (Thin Router <90 lines)"]
  Router --> Ledger["Decision Trace Ledger (Precedence #1)"]
  Router --> Playbook["Playbook (7 Risk-Tiered Workflows)"]
  Playbook --> Lease["Pre-Flight Lease (Write Scope + Hub Check)"]
  Lease --> Work["Execution (Abstract Role -> Harness Profile)"]
  Work --> L1["Layer 1: Deterministic Gate (Tests / Static Scans / Hooks)"]
  Work --> L2["Layer 2: Multi-Criteria LLM Verifier (5 Orthogonal Criteria)"]
  L1 --> Ship["clean-diff + Atomic Commit / Push"]
  L2 --> Ship
```

---

## Architecture

| Directory | Contents | Design Rule |
|---|---|---|
| [AGENTS.md](AGENTS.md) | Ultra-thin router (< 90 lines) | Precedence, Hard Stops, Parallel Lease, Playbook table |
| [profiles/](profiles/generic.yaml) | Harness role mappings (`generic`, `antigravity`, `claude-code`, `codex`, `grok-build`) | Only place concrete model names live |
| [adapters/](adapters/README.md) | Per-tool convenience files (Claude Code, Codex, Grok Build, Antigravity): runner argv, the `verifyrig-verifier` definition, a non-blocking end-of-turn hook | Same file set per tool; never a guarantee |
| [principles/](principles/ledger-precedence.md) | 12 atomic engineering principles (`1 file = 1 rule`) | Frontmatter `id`, `read_when`, `enforcement: soft\|hard` (playbooks: `id`, `read_when`) |
| [playbooks/](playbooks/bugfix.md) | 7 risk-tiered workflows | `investigate`, `bugfix`, `feature-light`, `feature-planned`, `refactor`, `experiment`, `ship` |
| [skills/](skills/verify/SKILL.md) | 8 portable agent skills (`SKILL.md`) | `verify`, `clean-diff`, `how-why`, `blast-radius`, `arena`, `trace-eval` (2-mode behavioral eval, grader isolated from the agent), `promote-feedback`, `calibrate-routing` |
| [templates/](templates/onboarding-prompt.md) | Ready-to-adopt Gate, Onboarding, Eval & Ledger templates | `onboarding-prompt.md`, `eval-benchmark.template.md`, `decision-ledger.md`, `verifier-brief.md`, `quality_gate`, non-destructive installer |
| [schemas/](schemas/findings.schema.json) | `verifyrig/findings@1` (verifier output) and `verifyrig/verdict@1` (code output) | JSON Schema subset checked by `jsonschema_lite.py`; verdicts stay local and git-ignored by default |
| [scripts/init_project.py](scripts/init_project.py) | Harness-agnostic project onboarding CLI | Auto-detects stack/commands/hubs & emits tailored onboarding brief |
| [scripts/validate_kit.py](scripts/validate_kit.py) | Self-integrity validator (zero third-party deps) | Checks line budget, broken links, profile parity, zero leaked model IDs |
| [scripts/vr.py](scripts/vr.py) | Portable core (installed to `.verifyrig/scripts/`) | `vr patch-id`, `vr diff` (pinned diff, `git patch-id --verbatim`), `vr gate --fast\|--full`, `vr review --prepare\|--runner`, `vr verdict record [--kit-upgrade]\|check`, `vr kit verify\|manifest`, `vr status`, `vr hooks install\|uninstall\|status`, `vr hook pre-commit\|pre-push`, `vr ci [--kit-manifest FILE]`, `vr revert-check --test-cmd ARGV` (new tests must fail on the base code), `vr decision add\|list\|show\|active\|check` (human decisions as data in `.verifyrig/decisions.jsonl`: an agent drafts with `--from FILE`, only a human at a terminal confirms; hash-chained, so a hand edit is INCONCLUSIVE; `vr gate --full` runs each active decision's scoped `check`), `vr routing assign\|link\|escape\|check\|report\|propose` (measured-routing telemetry in `.verifyrig/telemetry/routing.jsonl`, hash-chained, ids and counts only; recording never changes a verdict; `report` is read-only and states each metric's n and denominator; design [v0.7](docs/design/v0.7-measured-routing.md), [v0.9](docs/design/v0.9-kit-manifest.md)); exit 0 PASS, 1 FAIL, 2 INCONCLUSIVE, 3 config error |

---

## Quick Start

**Prerequisites**: Python 3.12+ (stdlib only for the kit itself; on macOS use Homebrew, `uv`, or `pyenv` rather than Apple's stock `/usr/bin/python3`). The test commands in your project's `.verifyrig/gates.json` (e.g. `pytest`) run in the interpreter that runs `quality_gate.py`, so install your project's test dependencies there.

> Commands below use `python3` (macOS/Linux). On Windows, use `py -3` (or `python`) instead, e.g. `py -3 scripts/validate_kit.py`.

### 1. Validate the Kit Yourself
```bash
python3 scripts/validate_kit.py
python3 -m unittest discover -s tests -v   # takes a few minutes
```

### 2. Two-Step Harness-Agnostic Onboarding
Works identically with **Antigravity, Claude Code, Codex, Grok Build, or any AI coding agent** (zero vendor CLI lock-in).

1. **Pre-scan & Install `.verifyrig/` Non-Destructively**:
```bash
python3 scripts/init_project.py --target /path/to/your-repo --profile generic --dry-run
python3 scripts/init_project.py --target /path/to/your-repo --profile generic --write-gates
# Want a minimal starter first? Use the Light escape hatch:
python3 scripts/init_project.py --target /path/to/your-repo --profile generic --tier light --write-gates
```
   - The gate fails closed when a recognised test runner (`python -m unittest|pytest`, `pytest`) executes 0 tests; a project with legitimately no tests can opt out per gate with `{"command": ["python", "-m", "unittest"], "allow_zero_tests": true}` in `.verifyrig/gates.json`. A custom domain check (headless E2E, baseline regression) can set `"kind": "e2e"` (or `quality_gate`, `check`); the label never disables the guard on a recognised runner and an unknown kind fails.
   - Supported `--profile` tools (works with both `scripts/init_project.py` and [install_into_repo.py](templates/install_into_repo.py)):

     | `--profile` value | Target Tool / Harness | Typical `--skills-dir` | Adapter File |
     |---|---|---|---|
     | `generic` *(default)* | Any AI coding agent / CLI / custom setup | *(optional)* | [profiles/generic.yaml](profiles/generic.yaml) |
     | `antigravity` | Google Antigravity | `.agents/skills` | [profiles/antigravity.yaml](profiles/antigravity.yaml) |
     | `claude-code` | Anthropic Claude Code | `.claude/skills` | [profiles/claude-code.yaml](profiles/claude-code.yaml) |
     | `codex` | OpenAI Codex CLI / IDE | `.agents/skills` | [profiles/codex.yaml](profiles/codex.yaml) |
     | `grok-build` (alias `cursor`) | Grok Build (formerly Cursor) | `.agents/skills` *(or `.grok/skills`)* | [profiles/grok-build.yaml](profiles/grok-build.yaml) |

   - Use `python3 templates/install_into_repo.py --target /path/to/your-repo --profile <name>` directly for non-interactive upgrades/syncs (installing `.verifyrig/profile.yaml` inheriting strength maps from `.verifyrig/profiles/<harness>.yaml` and only core runtime scripts `vr.py`, `preflight.py`, `scripts/verifyrig/` by default; pass `--preserve-profile` on upgrades to keep repo-specific `tiers`/`cross_family` edits, `--with-bench` for `run_replay.py`/`replay_report.py`, and `--with-sync` for `sync_models.py` — omitted optional scripts are cleaned up automatically on upgrade). For verified upstream upgrades without re-auditing unmodified kit files, confirm the printed `core_tree_sha256` in a D16 decision (`vr decision add`, scope `.verifyrig/**`), then run `vr kit verify` and `vr verdict record --kit-upgrade` (design [v0.9](docs/design/v0.9-kit-manifest.md)).
   - Need a brand-new model locally without waiting for a kit update? Run `python3 scripts/sync_models.py --mode d16-draft --repo /path/to/your-repo --model <base> --rank <tier> --efforts low,medium,high --out-draft draft.json` (or install it locally via `--with-sync`), confirm it at a terminal with `vr decision add --from draft.json`, and paste the returned ID into `verifier_strength_decision` in `.verifyrig/profile.yaml` (kit-side weekly catalog checks run via [sync_models.py](scripts/sync_models.py) and Draft PRs).
   - `gates.json` keeps the portable token `python` (or `python3`) as the first element of a command; `quality_gate.py` maps it to the interpreter running the gate (`sys.executable`), so the same file works on macOS, Linux and Windows.
   - `scripts/run_replay.py` runs `--agent-cmd` / `--verify-cmd` strings through the OS shell (`sh` on macOS/Linux, `cmd.exe` on Windows), so write them in that shell's syntax.
   - Add `--skills-dir .agents/skills` (the neutral default; or `.claude/skills`, `.grok/skills`) to mirror portable skills with rewritten links while preserving existing domain skills.
   - Add `--tier light` for a quick-start **escape hatch** (`AGENTS.md`, `D-001` invariants, and existing Layer 1 checks only, deferring mandatory verifier runs and `N = 10–15` Mode B replay until needed).
2. **Tailor to Your Product via Any Agent**:
   Open your coding agent in `/path/to/your-repo` and paste the short prompt generated in `.verifyrig/onboarding-brief.md` (backed by [onboarding-prompt.md](templates/onboarding-prompt.md)). Using the repository's factual scan signals and `.verifyrig/profile.yaml`, your AI proactively proposes high-cost failure modes, hard invariants (`D-001`), and a domain-tailored `.verifyrig/eval-benchmark.md` ([eval-benchmark.template.md](templates/eval-benchmark.template.md)) for you to confirm in 4 questions (tier, domain rules as a D16 draft, a fast/full Layer 1 split with at most one approved domain check or an explicit skip, and replay scenarios in the `full` tier).

### 3. Enforcement: Git Hooks and CI (opt-in)
Only git hooks and CI block; tool hooks are reminders. The installer never installs hooks, it only prints the command:
```bash
python3 .verifyrig/scripts/vr.py hooks install          # pre-commit + pre-push (or --pre-commit / --pre-push)
python3 .verifyrig/scripts/vr.py hooks install --chain  # keep an existing hook as <name>.local; it runs first
python3 .verifyrig/scripts/vr.py ci --base origin/main  # any CI: full gate (+ committed verdict check)
```
- Shims are ~10-line Python files in `$(git rev-parse --git-common-dir)/hooks/` that re-exec `.verifyrig/scripts/vr.py hook <name>` with the interpreter that installed them, so no `bash` is needed (Windows included). An existing hook or a set `core.hooksPath` makes install refuse.
- `pre-commit` runs `vr gate --fast` (plus a staged-verdict check when `verdict.enforce_at` is `"commit"`); `pre-push` requires a valid PASS verdict for each pushed ref's own commit, with the remote SHA as the base (`--base` / `VERIFYRIG_BASE` / `gates.json verdict.base` may only widen that range; one that narrows it exits 3), and prints the exact next commands when it blocks.
- `vr ci` checks the verdict only with `verdict.storage: "committed"`; with the default local storage CI re-runs the full gate and never reports the change as verified. Example workflow: [github-actions.verifyrig.yml](templates/ci/github-actions.verifyrig.yml).

### 4. Independent Verifier and Tool Parity
`vr review --runner --author-tool T --author-model M --author-tier TIER --author-effort EFFORT` launches the headless verifier configured in `gates.json` `verdict.runner` (copy one from [adapters/](adapters/README.md)) in a disposable worktree (or standalone clone, `"isolation": "clone"`), reads its output with a fail-closed extractor, and records the verdict as `attested_by: vr`. When `required_tier` is `high` and the author temporarily escalates (e.g. `xhigh`/`max`) or an earlier failed round used a stronger author, `vr review --runner` automatically raises the launched verifier `(model, effort)` to the minimal kit-default pair satisfying R4 without requiring edits to `.verifyrig/profile.yaml`. An in-session subagent plus `vr verdict record ... --verifier-effort EFFORT` is `attested_by: self` (warned; INCONCLUSIVE at the `high` tier). The check also maps the verifier's actual model and effort through the kit default profile's `verifier_strength` (below the required tier, unknown, or missing effort is INCONCLUSIVE; a repository profile may only lower ranks). See [independent-verifier.md](principles/independent-verifier.md). The guarantee row is identical for every tool; the rest is convenience.

| Capability | Claude Code | Codex | Grok Build | Antigravity |
|---|---|---|---|---|
| Gates, patch-id, verdict, git hooks, `vr ci` (guarantee) | core | core | core | core |
| Headless runner (`attested_by: vr`) | `claude -p --json-schema` | `codex exec --output-schema` | `grok -p`; output shape undocumented, so only a bare findings document passes | `agy -p --json-schema`; exits 0 on a denial, so `status` is checked |
| Runner permissions (reads, tests and probes in the worktree) | tools allowlist + `dontAsk`; Write only under `.verifyrig-probe/`; interpreters allowed, so arbitrary code in the worktree | OS sandbox `workspace-write` on the worktree | none (deny rules in `.grok/config.toml`) | none |
| Write isolation for every runner | disposable worktree (Antigravity: standalone clone) + before/after snapshot of the author repository (files, `.verifyrig/run/` and `verdicts/`, local branches, git config, hooks); a covered change is INCONCLUSIVE | same | same | same |
| Attestation | `run/<patch-id>/runner.json`, digest in the verdict; a hand-written `attested_by: vr` verdict is INCONCLUSIVE | same | same | same |
| In-session verifier (`attested_by: self`) | `.claude/agents/` | `.codex/agents/*.toml` | `.grok/agents/` (`readonly: true`) | `.agents/agents/` |
| End-of-turn hook (non-blocking; `--block` opt-in) | Stop | Stop | `stop` with `failClosed: true` | Stop |

Unverified vendor details are marked in each adapter README; they can only make a run INCONCLUSIVE, never PASS. No runner is a writeless reviewer: the isolation is the disposable worktree (or clone) plus the snapshot. Threat model: the author agent is honest but careless (it may follow a printed remedy or a shortcut); a malicious local user with full repository access is out of scope, and the attestation record is tamper-evidence, not a signature (design §9 D11-D15).

### 5. Behavioral Evaluation (`trace-eval`): Online Telemetry vs. Offline 10–15-Trial Replay
Prompt rules and new LLM versions suffer from stochastic variance; 1–2 heterogeneous tasks are not enough to judge a model upgrade:
- **Mode A — Online Operational Telemetry (`N = 1–3` real tasks)**: Reads the generated verdicts (`.verifyrig/verdicts/`) when updating `AGENTS.md`, playbooks, or skills to catch workflow friction early.
- **Mode B — Offline Fixed Replay Benchmark (`N = 10–15` repeated trials)**: Mandatory before adopting a new LLM or pruning core rules (optional/deferred in `light` tier). Resets `git worktree` (or the harness workflow defined in `replay_execution` inside `profiles/*.yaml`) to frozen snapshots and scores AI-proposed domain scenarios recorded in [eval-benchmark.template.md](templates/eval-benchmark.template.md) (CONFIRMED recall on seeded defects, false-CONFIRMED rate on benign controls, INCONCLUSIVE rate, `pass@1`, `pass^k`, ladder adherence `k/N`; the agent sees only the task, graders stay outside the repo via `run_replay.py --grader-dir`). See [trace-eval/SKILL.md](skills/trace-eval/SKILL.md).

---

## Design Philosophy — Beyond Prompt-Only Playbooks

Prompt-only agent kits often break down over weeks of real development: teams and solo builders evolve away from rigid rituals (whether working via PRs or pushing directly to `main`), while natural-language reminders ("don't skip tests") silently erode under model drift. **`verifyrig`** enforces invariants mechanically regardless of git workflow style:

- **Hard Guardrails That Cannot Be Talked Around**: Append-only Decision Trace Ledger (`D-XXX` precedence), hard Layer 1 gates with anti-weakening Git diff / Index checks, tests that must be able to fail (`vr revert-check`), and split-leakage prevention for experiments.
- **Test-Safe Diff Hygiene (`clean-diff`)**: Unlike naive slop-removal prompts that accidentally delete subtle edge-case guards, `clean-diff` re-runs the tests (and `vr revert-check` for new tests) after pruning and reverts any edit that drops test and revert-check parity.
- **Evidence-Bound Verification (`verify`)**: An independent verifier emits findings with `path:line` and a concrete scenario; code computes the verdict (worst case wins, missing evidence is INCONCLUSIVE) and binds it to the exact patch-id, so any later edit makes it stale.
- **Institutional Memory First (`how-why`)**: Queries `docs/decisions/decision-ledger.md` before refactoring or reversing legacy constraints so agents stop "fixing" intentional architecture.
- **Conflict-Safe Parallelism + 2-Mode Eval (`trace-eval`)**: Compresses guidance into **7 practical playbooks** guarded by automatic `Write Scope` leases and shared-hub escalation, plus Mode A/B trace evaluation (with a `--tier light` quick-start escape hatch).
- **Harness & Model Portable**: Core markdown workflows never hardcode concrete commercial model IDs; harness and replay mappings live solely in `profiles/*.yaml` (`generic`, `antigravity`, `claude-code`, `codex`, `grok-build`).

---

## License

[MIT License](LICENSE)
