---
type: skill
name: calibrate-routing
description: Review measured routing telemetry with `vs routing report` and `vs routing propose`, validate confounding and NG1 guards, and let a human confirm raise-only profile overrides via D16 decisions and `trace-eval`. Do NOT auto-edit profiles or weaken verifiers or consequence tier floors.
audience: [reasoning, human]
---

# Skill: Calibrate Routing (`calibrate-routing`)

> Grounded in [ledger-precedence.md](../../principles/ledger-precedence.md) and [independent-verifier.md](../../principles/independent-verifier.md). Measurement never lowers consequence tier floors or verifier strength (NG1).

## When to Use
- On a scheduled cadence, or when `vs routing report` shows sustained CONFIRMED rate, mature escape rate, or rework elevation (`n >= 20`).

## Procedure
1. **Verify Integrity & Report.** Run `python3 .verifystack/scripts/vs.py routing check` and `vs routing report` (exit 2 on broken/invalid telemetry -> `INCONCLUSIVE`, stop and fix first).
2. **Generate Raise Proposals.** Run `python3 .verifystack/scripts/vs.py routing propose [--json] [--out FILE]`:
   - Read-only by default (prints to stdout; never modifies `profiles/*.yaml` or telemetry).
   - Exit `0`: **`NO_ENTRY`** (confounded window with changed/mixed `harness_sha256`, or insufficient sample `< 20`) or **`KEEP_BASE`** (retain base mapping).
   - Exit `1`: **`PROPOSE`** — monotonic raise-only author-role overrides (`execution | reasoning | researcher` only; never `verifier`, never lowering either model or effort axis).
3. **Human Decision & `trace-eval` Gate.** Save the proposal `decision_draft` JSON, have the human confirm via `vs decision add --from <draft.json>`, manually apply the reviewed `routing_overrides` entry to the repository profile, and run [trace-eval](../trace-eval/SKILL.md) Mode A (or [verify](../verify/SKILL.md) on the profile change).
