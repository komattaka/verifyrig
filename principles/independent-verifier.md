---
type: principle
id: independent-verifier
read_when: "Before recording any verdict, choosing a verifier, or wiring a tool adapter or runner"
enforcement: hard
title: "The Verifier Is Independent by Construction"
audience: [reasoning, execution, verifier]
---

# Principle: The Verifier Is Independent by Construction

A review by the author's own context is a self-check, not evidence. Code computes the
verdict; the verifier only emits findings, and its independence is checked where it can be.

- **R1 Derive the diff.** The verifier gets only the brief (`vr review --prepare`): base,
  head, scope, the `vr diff` command, evidence paths, the required tier. Never hand it diff
  text or an author summary. It echoes the patch-id it computed; a different one is INCONCLUSIVE.
- **R2 Fresh context, attested by the core.** `attested_by: vr` is set only when
  `vr review --runner` launched the verifier and read its output itself; it writes
  `run/<patch-id>/runner.json`, whose digest the verdict carries, and `vr verdict check`
  requires it (a hand-written `attested_by: vr` verdict is INCONCLUSIVE). Every other path,
  an in-session subagent included, is `attested_by: self` and carries a warning.
- **R3 No writes to the author tree.** The runner starts the verifier in a disposable
  detached worktree at the bound state and removes it afterwards. The verifier is not
  writeless: it runs tests and probes, so it executes arbitrary code in that worktree. A
  before/after snapshot makes any change to the author tree, to `.verifyrig/run/` and
  `verdicts/`, to local branches, the git config or the hooks INCONCLUSIVE. Honest limit:
  the core cannot stop a non-sandboxed verifier writing outside the repository or to other
  ignored files, or using the network.
- **R4 No skip.** A small change gets a cheaper verifier tier, never no verifier. At the
  `high` tier the verifier must be at least the author tier and `attested_by: vr`.
- **Strength is the actual model and effort, not the label.** `vr verdict check` maps the
  verifier's recorded model and effort through the kit default profile's `verifier_strength`
  (any family) and requires a rank at or above the required tier. At `high` it also requires
  the verifier to be at least the author's model and effort on the profile's `model_order` and
  `effort_order` (so an author at maximum effort is not reviewed by a lower effort of the same
  model). Record the effort: `--author-effort`, `--verifier-effort` (the runner records the one
  it launched with). A model or effort that is missing or not in the map is INCONCLUSIVE, never
  a pass. A repository profile may only lower a rank: adding an entry or raising a rank is a
  verifier change (`trace-eval` Mode B and a decision) and is refused.
- **R5 Cross-family when required.** With `cross_family: true`, the verifier's model family
  must differ from the author's. For `attested_by: vr` it is the runner config's declared
  `model_family`, never the verifier's own claim; without one the result is INCONCLUSIVE.
- **Known limits of the strength check.** The author's model and effort (`--author-model`,
  `--author-effort`) are self-reported, so R4 at `high` compares against what the author claims.
  A self-attested light or standard verifier's model and effort (`--verifier-effort`) are
  self-reported too; only an `attested_by: vr` run uses the model and effort vr passed to the
  tool, and only those its runner argv passes as the value of its model/effort flag. The `generic`
  profile cannot produce an attested PASS at `high` (its harness never equals a runner tool), and the
  `grok-build` adapter passes no model or effort, so its attested runs are INCONCLUSIVE. The kit default
  profile is trusted only while its sha256 equals the one compiled into the core: reinstall
  the kit if `vr verdict check` reports a mismatch.
- **Threat model.** The author agent is honest but careless: printed remedies and shortcuts
  must never yield PASS for unreviewed code. A malicious local user with full repository
  access is out of scope; the records are tamper-evidence, not signatures.
- **Fail closed.** A non-zero or undocumented runner exit, a timeout, a refusal, a denied
  action, or output the extractor cannot parse is INCONCLUSIVE, never PASS.
- **Native self-checks do not count.** A tool's built-in loop where a planner reviews its
  own executor is `attested_by: self` at most, and INCONCLUSIVE at the `high` tier.
- **R6 Report the attestation mode as recorded.** The final report describes the
  verification by the `attested_by` in the verdict. With `attested_by: self` (an in-session
  subagent or a self-run check) write "self-attested review (in-session subagent)", never
  "independent". Only a verdict with `attested_by: vr` from `vr review --runner` may be
  called independent. State what was checked and what was not (paths, probes, tier, skipped
  categories).
- **Adapters are convenience.** Tool hooks, subagent definitions and runner examples
  (`adapters/`) add earlier feedback; the guarantee is the core, the git hooks and CI.
