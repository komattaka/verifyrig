---
type: skill
name: how-why
description: Decision-Ledger-first codebase archaeology skill that traces how code runs and why it was built that way before anyone refactors or removes constraints.
audience: [reasoning, researcher]
---

# Skill: Decision-First Archaeology (`how-why`)

> Enforces [ledger-precedence.md](../../principles/ledger-precedence.md) before any diagnosis or refactor ([investigate.md](../../playbooks/investigate.md)).

## Role
- `researcher` (pass the output contract in [brief.md](../../templates/brief.md): conclusions only, `path:line`, Measured/Inferred, at most 40 lines) -> `reasoning`

## Procedure
1. **Check Institutional Memory First ("WHY")**:
   - Read `docs/decisions/decision-ledger.md` and search for keywords/module names *before* labeling existing behavior a bug or tech debt.
   - Run `vr decision active` (the generated list of live human decisions; same precedence as the ledger) and fetch a record with `vr decision show <id>` only when you need its evidence. Never read `.verifyrig/decisions.jsonl` directly, and never edit it: only a human adds a decision (`vr decision add`).
   - Check relevant implementation plans (`docs/implementation_plans/`) and architecture contracts.
   - Inspect `git log -S <symbol> -p` or `git log -n 10 -- <path>` to recover past constraints or regressions that prompted the current code.
2. **Trace Execution Path ("HOW")**:
   - Locate entrypoints, data-contract boundaries, and call sites using targeted search before reading whole files.
   - Record concrete `file:line` evidence for every state transition, fallback, or side effect.
3. **Synthesize Clearly**:
   - Distinguish **Measured** (`file:line` observed in current code/history) from **Inferred** (unverified hypothesis).
   - Explicitly flag any active `D-XXX` decision or test invariant constraining changes to this area.
