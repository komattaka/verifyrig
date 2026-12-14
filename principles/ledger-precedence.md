---
type: principle
id: ledger-precedence
read_when: "Before any architecture choice, refactor, or reversing an existing design behavior"
enforcement: hard
title: "Human Decision Ledger Takes Precedence"
audience: [reasoning, execution, verifier, human]
---

# Principle: Human Decision Ledger Takes Precedence

`docs/decisions/decision-ledger.md` records explicit, append-only human architectural decisions.

- **Rule**: No playbook, principle, prompt heuristic, or agent convenience may override a decision in the ledger.
- **When blocked**: If new evidence suggests an old decision is harmful, **stop** and propose a new ledger entry (`D-XXX`) referencing what changed. Never silently bypass the constraint.
- **Machine-readable decisions (D16)**: `.verifyrig/decisions.jsonl` is an additive store with the same precedence. Read the generated view with `vr decision active` (superseded and expired records never appear); `vr decision show <id>` fetches one. Only `vr decision add`, confirmed by a human typing the shown id at a terminal, writes it; an agent drafts with `--from FILE` and asks the human to run the command. Never hand-edit the file: it is hash-chained and `vr decision check` reports the broken line as INCONCLUSIVE. A decision with a `check` also gates: `vr gate --full` runs it when a changed path matches its scope. The same stop rule applies: if new evidence suggests a decision is harmful, stop and ask the human to supersede it.
- **Default tool**: Always run [how-why](../skills/how-why/SKILL.md) against the ledger before assuming legacy code is "just tech debt".
