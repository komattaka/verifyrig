---
type: principle
id: escalation-ladder
read_when: "When a review or Layer 1 gate fails, or the same root cause comes back after a fix"
enforcement: hard
title: "Escalate by Ladder, Never by Brute Force"
audience: [reasoning, execution, verifier]
---

# Principle: Escalate by Ladder, Never by Brute Force

Retrying the same approach burns quota and hides design mismatches. Rounds count failed
reviews (a FAIL verdict) and Layer 1 failures that reach a verdict, per branch, since its
last PASS. `vr status` derives the round and the repeated root causes from the local
verdicts; nothing is hand-written.

1. **Round 1 failed**: fix in a **fresh implementer context** that gets only the CONFIRMED
   findings (path:line, scenario, repro), never the previous transcript.
2. **Round 2 failed with a CONFIRMED finding of the same `root_cause`**: raise the
   implementer one tier and re-plan. If the implementer already ran at the top tier
   there is nothing to raise: stop here (go to step 3).
3. **Round 3 failed (or step 2 had no higher tier): STOP.** The lead or the human writes a
   threat model (15 lines or fewer: trusted, defended, out of scope) and binds it with
   `vr review --prepare --threat-model FILE` (its sha256 goes into the verdict); a finding
   outside it counts as PLAUSIBLE at most. Then the lead fixes directly (still separately
   verified), narrows the scope, or redesigns. Report the failing command, the exact logs,
   the assumption that proved false, and two or more concrete options.

Never brute-force another workaround, weaken a check, or skip the verifier to get green.
An INCONCLUSIVE verdict is not a failed round: fix its cause (missing gate run, lower
tier, unattested high-risk review) and re-run.
