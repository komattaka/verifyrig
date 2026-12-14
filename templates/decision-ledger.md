# Decision Trace Ledger

> **Append-Only Governance Rule**: Entries here carry top precedence over playbooks, principles, and agent prompts. Never delete or silently reverse an entry; append a superseding entry (`D-XXX`) with rationale and human approval.

> **Relation to `.verifyrig/decisions.jsonl` (D16)**: this file stays the human-readable legacy and notes ledger. The machine-readable store (`vr decision add|active|check`) is additive and takes the same precedence; neither overrides the other. Prefer the store for constraints that a gate or the verifier can check (path scope, optional `check` command); keep rationale and history here.

## Format
Each entry records:
- **ID & Title**: `### D-001: <Short Title>`
- **Date & Owner**: YYYY-MM-DD / Human Approver
- **Status**: `Accepted` | `Superseded by D-XXX`
- **Context**: What tension or failure motivated the decision.
- **Decision**: Concrete operational rule or architectural boundary.
- **Consequences / Verification**: What automated gate or test enforces it.

---

### D-001: Adopt Dual-Layer Verification & Non-Weakening Gates
- **Date & Owner**: YYYY-MM-DD / Repository Maintainer
- **Status**: Accepted
- **Context**: Prompt-only guidelines do not stop shallow tests, silent fallbacks, or weakened assertions under time pressure.
- **Decision**: Pair `verifyrig` workflows with deterministic automated tests, mutation-backed assertions, and a pre-commit/quality gate. Never relax thresholds or skip checks to force a green build without an explicit ledger decision.
- **Consequences / Verification**: Enforced by `quality_gate.py` (`no_test_weakening`) and `pre-commit` hooks.
