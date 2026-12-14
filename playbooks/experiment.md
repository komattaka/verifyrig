---
type: playbook
id: experiment
read_when: "Tuning a model, scoring heuristic, latency or any change judged by a benchmark metric"
title: "Experiment & Numeric Optimization Playbook (experiment)"
audience: [reasoning, execution, researcher, verifier]
---

# Playbook: Experiment & Numeric Optimization (`experiment`)

## When to Use
ML models, DSP/scoring heuristics, latency tuning, or any change judged primarily by quantitative benchmark metrics.

## Roles
- Hypothesis & Design: `reasoning`
- Evaluation & A/B Runs: `execution`
- Metric Audit: `verifier`

## Pre-Flight Lease
- Enforce strict separation between **Evaluator / Benchmark Harness** and **Production / Pipeline Code**. Never modify both in the same commit ([explain-the-number.md](../principles/explain-the-number.md)).

## Steps
1. Record the current baseline (**Measured**: split name, sample count, primary metric, secondary metrics, latency/RTF).
2. State a causal hypothesis before editing, citing any relevant `decision-ledger.md` rules (e.g., conditional optional components must not silently fall back: [no-silent-fallback.md](../principles/no-silent-fallback.md)).
3. Tune parameters exclusively on `train` / `val` / `dev` splits (never on held-out `test`).
4. Run A/B measurement via the repository's deterministic evaluation harness and explain why each metric moved.
5. Verify automated Regression / Quality Gates pass before proposing baseline promotion, and use [calibrate-routing](../skills/calibrate-routing/SKILL.md) when reviewing measured routing telemetry (`vr routing propose`).

## Exit Gate
- Primary and monitored secondary metrics meet gate thresholds without split leakage or evaluator tampering, and numbers are causally explained.

## Stop Conditions
- Baseline drops past gate threshold, evaluation split leakage is suspected, or runtime/latency budget fails twice consecutively.
