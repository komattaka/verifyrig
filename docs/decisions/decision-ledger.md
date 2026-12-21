# Decision Trace Ledger — `verifyrig`

> Append-only record of repository-level architectural decisions for `verifyrig` itself.
> Highest precedence over playbooks, principles, and agent improvisation (see [ledger-precedence.md](../../principles/ledger-precedence.md)).

## D-001: Zero Third-Party Dependencies in Portable Core
- **Date**: 2026-12-15
- **Status**: Active
- **Decision**: All Python code under `scripts/` and `templates/` must depend strictly on the Python 3.12+ standard library (`stdlib only`). No third-party packages may be added to the runtime core.
- **Rationale**: Consuming repositories run `vr` inside diverse Python environments (system, venv, uv, CI) without installing verifyrig-specific packages.

## D-002: Fail-Closed Verification & Three-Layer Separation
- **Date**: 2026-12-15
- **Status**: Active
- **Decision**: Guarantee logic lives exclusively in the portable core (`scripts/verifyrig/`), blocking enforcement lives in opt-in git hooks and CI (`vr hooks`, `vr ci`), and tool-specific files stay thin adapters (`adapters/`). Missing evidence, unreadable inputs, unverified hashes, or confounding always fail closed (`INCONCLUSIVE` / `NO_ENTRY` / `KEEP_BASE`), never `PASS`.
- **Rationale**: Prevents model/tool lock-in and ensures verifier outputs are deterministically validated by code rather than LLM self-grading.

## D-003: Pure Git Topology Invariant for Escalation Ladder Scoping
- **Date**: 2026-12-21
- **Status**: Active
- **Decision**: Trunk-branch ladder scoping (`scripts/verifyrig/ladder.py`, `scripts/verifyrig/verdict.py`) relies strictly on Git commit topology (`is_superseded_by_base` + `any_remote_covers_base` against `binding.base_sha` and `binding.scope`) rather than mutable ref-string heuristics or unsigned `base.full_ref` fields.
- **Rationale**: Eliminates false rejections across valid git ref spellings (`origin/HEAD`, `refs/remotes/origin/HEAD`, `remotes/origin/main`, `origin`, `heads/main`, `tags/v1`) and blocks ref-spoofing / unpushed-history bypasses.

## D-004: Official Kit Manifest & D16-Approved Per-File Upgrade Exemption
- **Date**: 2026-12-21
- **Status**: Active
- **Decision**: Upstream releases ship an LF-normalized SHA-256 canonical JSON manifest (`scripts/verifyrig/kit_manifest.json`, hashing `scripts/verifyrig/kit_manifest.py` as well) and slim default installs (`preflight.py`, `vr.py`, `scripts/verifyrig/`; `--with-bench` and `--with-sync` opt-in). Downstream per-file review exemption and `vr verdict record --kit-upgrade` activate only when the exact bound `head_tree` matches the manifest (zero skips, rejecting sourceless `.pyc`, symlinks, and gitlinks) and an active human-confirmed D16 decision binds `kit_tree_sha256`. Project-owned configs (`.verifyrig/profile.yaml`, `gates.json`, `decisions.jsonl`, `quality_gate.py`, `.gitignore`), root `AGENTS.md`, and application code are never exempt.
- **Rationale**: Eliminates redundant downstream re-audits of unmodified upstream kit code while preserving fail-closed protection against tampering and bootstrap attacks.
