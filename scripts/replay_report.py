#!/usr/bin/env python3
"""
Summarize a multi-arm replay results file (JSON Lines written by `run_replay.py --arms ... --out`).

Per arm x task and per arm overall: trials, void count, inconclusive count, success rate
(hidden-test grader, void and inconclusive trials excluded), mean cost and cost per success in USD,
done-claim mismatch rate, and v0.6 §11 verification/strategy metrics (rework rounds, CONFIRMED catch
rate, escaped defect rate, artifact contract rate, KEEP_BASE rate, within-arm harness confounding).
With `--compare A B` it computes paired-by-task bootstrap confidence intervals (fixed seed) across
success, cost, and rework rounds, displaying each arm's harness_sha256 side by side. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
if __name__ == "__main__":
    sys.dont_write_bytecode = True
from pathlib import Path
from typing import Any, Callable

CLAIMED_COMPLETE = "claimed_complete"


def load_records(paths: list[Path]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in paths:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path}:{lineno}: not valid JSON ({exc})") from exc
            if not isinstance(rec, dict) or not isinstance(rec.get("arm"), str) or not isinstance(rec.get("task"), str):
                raise ValueError(f"{path}:{lineno}: record needs string 'arm' and 'task'")
            records.append(rec)
    return records


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _trial_cost(rec: dict[str, Any]) -> float | None:
    usage = rec.get("usage")
    cost = usage.get("total_cost_usd") if isinstance(usage, dict) else None
    return float(cost) if _is_num(cost) else None


def _trial_rework(rec: dict[str, Any]) -> float | None:
    rework = rec.get("rework_rounds")
    return float(rework) if _is_num(rework) else None


def _is_inconclusive(rec: dict[str, Any]) -> bool:
    """Fail-closed: non-void trials with non-bool success or missing/timed-out grader are INCONCLUSIVE."""
    if not isinstance(rec.get("success"), bool):
        return True
    if "grader" in rec:
        grader = rec["grader"]
        if not isinstance(grader, dict) or grader.get("timed_out") is True or grader.get("exit") is None:
            return True
    return False


def assess_arm_harness(recs: list[dict[str, Any]]) -> dict[str, Any]:
    """Check within-arm harness consistency (v0.7 §5 confounding guard applied per benchmark arm).

    Between-arm harness differences (e.g. vanilla vs verifyrig) are intentional treatments and NOT
    confounded; only variation or mixed missing/present digests *within* an arm marks it confounded.
    """
    non_void = [r for r in recs if not r.get("void")]
    known_revs = sorted(
        {
            r["harness_sha256"]
            for r in non_void
            if isinstance(r.get("harness_sha256"), str) and r["harness_sha256"]
        }
    )
    missing = sum(
        1 for r in non_void if not (isinstance(r.get("harness_sha256"), str) and r["harness_sha256"])
    )
    all_explicit_vanilla = bool(non_void) and all(
        r.get("harness_present") is False and r.get("harness_sha256") is None for r in non_void
    )
    if not non_void:
        state = "none"
        confounded = False
    elif len(known_revs) > 1:
        state = "changed"
        confounded = True
    elif known_revs and missing > 0:
        state = "unknown_mixed"
        confounded = True
    elif all_explicit_vanilla:
        state = "vanilla"
        confounded = False
    elif missing > 0:
        state = "unknown"
        confounded = False
    else:
        state = "stable"
        confounded = False
    return {
        "harness_state": state,
        "harness_revisions": known_revs,
        "missing_harness_digest": missing,
        "confounded": confounded,
    }


def _isolation_state(recs: list[dict[str, Any]]) -> str:
    """Summarize arm-level isolation.enabled across non-void trials: enabled | disabled | mixed | unknown."""
    vals: set[bool] = set()
    for r in recs:
        if r.get("void"):
            continue
        iso = r.get("isolation")
        if isinstance(iso, dict) and isinstance(iso.get("enabled"), bool):
            vals.add(iso["enabled"])
    if not vals:
        return "unknown"
    if vals == {True}:
        return "enabled"
    if vals == {False}:
        return "disabled"
    return "mixed"


def _cell(recs: list[dict[str, Any]]) -> dict[str, Any]:
    void_count = sum(1 for r in recs if r.get("void"))
    non_void = [r for r in recs if not r.get("void")]
    inconclusive = [r for r in non_void if _is_inconclusive(r)]
    valid = [r for r in non_void if not _is_inconclusive(r)]
    successes = sum(1 for r in valid if r.get("success") is True)
    mismatches = sum(1 for r in valid if r.get("done_claim") == CLAIMED_COMPLETE and r.get("success") is not True)

    costs: list[float] = []
    cost_successes = 0
    for r in valid:
        cost = _trial_cost(r)
        if cost is not None:
            costs.append(cost)
            if r.get("success") is True:
                cost_successes += 1

    reworks = [val for r in valid if (val := _trial_rework(r)) is not None]
    verdict_recs = [r for r in valid if isinstance(r.get("verdict_summary"), dict)]
    confirmed_catches = sum(
        1 for r in verdict_recs if _is_num(r["verdict_summary"].get("confirmed_total")) and r["verdict_summary"]["confirmed_total"] >= 1
    )

    escape_total = 0
    escape_hits = 0
    visible_pass_fail_total = 0
    visible_pass_fail_hits = 0
    contract_total = 0
    contract_ok = 0
    for r in valid:
        grader = r.get("grader")
        result = grader.get("result") if isinstance(grader, dict) else None
        if not isinstance(result, dict):
            continue
        if isinstance(result.get("artifact_contract_ok"), bool):
            contract_total += 1
            if result["artifact_contract_ok"]:
                contract_ok += 1
        if isinstance(result.get("repo_tests_ok"), bool):
            visible_pass_fail_total += 1
            if result["repo_tests_ok"] is True and r.get("success") is not True:
                visible_pass_fail_hits += 1
        if r.get("success") is True:
            if isinstance(result.get("escaped_defect"), bool):
                escape_total += 1
                if result["escaped_defect"]:
                    escape_hits += 1
            elif _is_num(result.get("confirmed_judge_findings")):
                escape_total += 1
                if result["confirmed_judge_findings"] >= 1:
                    escape_hits += 1

    keep_base_count = sum(1 for r in valid if r.get("keep_base") is True)
    strategies = sorted({str(r["strategy"]) for r in recs if isinstance(r.get("strategy"), str) and r["strategy"]})

    return {
        "trials": len(recs),
        "void": void_count,
        "inconclusive": len(inconclusive),
        "valid": len(valid),
        "successes": successes,
        "success_rate": (successes / len(valid)) if valid else None,
        "mean_cost_usd": (sum(costs) / len(costs)) if costs else None,
        "cost_trials": len(costs),
        "cost_per_success_usd": (sum(costs) / cost_successes) if (costs and cost_successes > 0) else None,
        "done_claim_mismatches": mismatches,
        "done_claim_mismatch_rate": (mismatches / len(valid)) if valid else None,
        "strategy": "/".join(strategies) if strategies else None,
        "mean_rework_rounds": (sum(reworks) / len(reworks)) if reworks else None,
        "rework_trials": len(reworks),
        "confirmed_catch_rate": (confirmed_catches / len(verdict_recs)) if verdict_recs else None,
        "verdict_trials": len(verdict_recs),
        "escaped_defect_rate": (escape_hits / escape_total) if escape_total else None,
        "escape_trials": escape_total,
        "visible_pass_fail_hits": visible_pass_fail_hits,
        "visible_pass_fail_trials": visible_pass_fail_total,
        "visible_pass_fail_rate": (visible_pass_fail_hits / visible_pass_fail_total) if visible_pass_fail_total else None,
        "artifact_contract_rate": (contract_ok / contract_total) if contract_total else None,
        "artifact_contract_trials": contract_total,
        "keep_base_count": keep_base_count,
        "keep_base_rate": (keep_base_count / len(valid)) if valid else None,
        "isolation_state": _isolation_state(recs),
        "harness": assess_arm_harness(recs),
    }


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_cell: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        by_cell.setdefault((r["arm"], r["task"]), []).append(r)
        by_arm.setdefault(r["arm"], []).append(r)
    cells = [{"arm": a, "task": t, **_cell(rs)} for (a, t), rs in sorted(by_cell.items())]
    arms = [{"arm": a, **_cell(rs)} for a, rs in sorted(by_arm.items())]
    confounded = any(a["harness"]["confounded"] for a in arms)
    has_incomplete = any(a["void"] > 0 or a["inconclusive"] > 0 for a in arms)
    return {
        "cells": cells,
        "arms": arms,
        "confounded": confounded,
        "status": "INCONCLUSIVE" if (confounded or has_incomplete) else "OK",
    }


def task_success_rates(records: list[dict[str, Any]], arm: str) -> dict[str, float]:
    """Per-task success rate of one arm over its non-void, non-inconclusive trials."""
    per: dict[str, list[bool]] = {}
    for r in records:
        if r["arm"] == arm and not r.get("void") and not _is_inconclusive(r):
            per.setdefault(r["task"], []).append(r.get("success") is True)
    return {t: sum(v) / len(v) for t, v in per.items()}


def task_metric_means(
    records: list[dict[str, Any]],
    arm: str,
    extractor: Callable[[dict[str, Any]], float | None],
) -> dict[str, float]:
    """Per-task mean of a numeric metric over non-void, non-inconclusive trials where the metric is known."""
    per: dict[str, list[float]] = {}
    for r in records:
        if r["arm"] == arm and not r.get("void") and not _is_inconclusive(r):
            val = extractor(r)
            if val is not None:
                per.setdefault(r["task"], []).append(val)
    return {t: sum(vs) / len(vs) for t, vs in per.items()}


def _bootstrap_paired(
    rates_a: dict[str, float],
    rates_b: dict[str, float],
    arm_a: str,
    arm_b: str,
    iterations: int,
    seed: int,
    confidence: float,
) -> dict[str, Any]:
    tasks = sorted(set(rates_a) & set(rates_b))
    diffs = [rates_a[t] - rates_b[t] for t in tasks]
    out: dict[str, Any] = {
        "arm_a": arm_a,
        "arm_b": arm_b,
        "tasks": len(tasks),
        "iterations": iterations,
        "seed": seed,
        "confidence": confidence,
        "mean_diff": (sum(diffs) / len(diffs)) if diffs else None,
        "ci_low": None,
        "ci_high": None,
        "note": "",
    }
    if len(tasks) < 2:
        out["note"] = "fewer than 2 paired tasks: no confidence interval"
        return out
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(iterations))
    alpha = (1.0 - confidence) / 2.0
    out["ci_low"] = means[int(alpha * (iterations - 1))]
    out["ci_high"] = means[int((1.0 - alpha) * (iterations - 1))]
    return out


def bootstrap_diff(
    records: list[dict[str, Any]],
    arm_a: str,
    arm_b: str,
    iterations: int = 10000,
    seed: int = 0,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Paired-by-task bootstrap of mean(success_A - success_B): resample tasks with replacement."""
    return _bootstrap_paired(
        task_success_rates(records, arm_a),
        task_success_rates(records, arm_b),
        arm_a,
        arm_b,
        iterations,
        seed,
        confidence,
    )


def bootstrap_metric_diff(
    records: list[dict[str, Any]],
    arm_a: str,
    arm_b: str,
    extractor: Callable[[dict[str, Any]], float | None],
    iterations: int = 10000,
    seed: int = 0,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Paired-by-task bootstrap of mean(metric_A - metric_B) over trials where the metric is known."""
    return _bootstrap_paired(
        task_metric_means(records, arm_a, extractor),
        task_metric_means(records, arm_b, extractor),
        arm_a,
        arm_b,
        iterations,
        seed,
        confidence,
    )


def compare_arms(
    records: list[dict[str, Any]],
    arm_a: str,
    arm_b: str,
    iterations: int = 10000,
    seed: int = 0,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Multi-axis paired comparison (success, cost, rework) with per-arm within-arm confounding status."""
    base = bootstrap_diff(records, arm_a, arm_b, iterations=iterations, seed=seed, confidence=confidence)
    recs_a = [r for r in records if r["arm"] == arm_a]
    recs_b = [r for r in records if r["arm"] == arm_b]
    cell_a = _cell(recs_a)
    cell_b = _cell(recs_b)
    confounded = bool(cell_a["harness"]["confounded"] or cell_b["harness"]["confounded"])
    has_incomplete = any(c["void"] > 0 or c["inconclusive"] > 0 for c in (cell_a, cell_b))
    base["status"] = "INCONCLUSIVE" if (confounded or has_incomplete) else "OK"
    base["confounded"] = confounded
    base["arm_a_harness"] = cell_a["harness"]
    base["arm_b_harness"] = cell_b["harness"]
    base["arm_a_isolation"] = cell_a["isolation_state"]
    base["arm_b_isolation"] = cell_b["isolation_state"]
    base["cost_diff"] = bootstrap_metric_diff(
        records, arm_a, arm_b, _trial_cost, iterations=iterations, seed=seed, confidence=confidence
    )
    base["rework_diff"] = bootstrap_metric_diff(
        records, arm_a, arm_b, _trial_rework, iterations=iterations, seed=seed, confidence=confidence
    )
    return base


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def _usd(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def _flt(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _harness_label(harness: dict[str, Any]) -> str:
    state = harness["harness_state"]
    revs = harness["harness_revisions"]
    if state == "stable" and revs:
        return revs[0][:12]
    if state == "changed":
        return f"CONFOUNDED({len(revs)} revs)"
    if state == "unknown_mixed":
        return "CONFOUNDED(mixed)"
    return state


def format_markdown(summary: dict[str, Any], comparison: dict[str, Any] | None = None) -> str:
    lines = [
        "# verifyrig replay report",
        "",
        f"Status: **{summary.get('status', 'OK')}** (`confounded={str(bool(summary.get('confounded'))).lower()}`). "
        "Success = hidden-test grader exit 0. Void and inconclusive trials are excluded from every rate. Done-claim is "
        "the runner's keyword heuristic; a mismatch is a heuristic complete claim with a failed grader.",
        "",
        "| Arm | Task | Trials | Void | Success | Mean cost | Done-claim mismatch |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for c in summary["cells"]:
        lines.append(_row(c["arm"], c["task"], c))
    for c in summary["arms"]:
        lines.append(_row(f"**{c['arm']}**", "**ALL**", c))
    lines.extend(
        [
            "",
            "## Strategy & verification metrics (v0.6 §11)",
            "",
            "Escaped Defects denominator = hidden-test passing trials (`success=true`) with judge results; "
            "Visible-Pass Fail = valid trials where repo tests passed (`repo_tests_ok=true`) yet hidden grader failed.",
            "",
            "| Arm | Strategy | Harness | Isolation | Cost/Success | Mean Rework | CONFIRMED Catch | Escaped Defects | Visible-Pass Fail | Artifact Contract | KEEP_BASE | Inconclusive |",
            "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for c in summary["arms"]:
        lines.append(_strategy_row(c))
    if comparison is not None:
        lines.append("")
        a, b = comparison["arm_a"], comparison["arm_b"]
        if "status" in comparison:
            lines.append(
                f"- **Comparison status**: **{comparison['status']}** "
                f"(within-arm confounded={str(bool(comparison.get('confounded'))).lower()}; "
                f"{a} harness=`{_harness_label(comparison['arm_a_harness'])}`, "
                f"isolation={comparison.get('arm_a_isolation', 'unknown')}; "
                f"{b} harness=`{_harness_label(comparison['arm_b_harness'])}`, "
                f"isolation={comparison.get('arm_b_isolation', 'unknown')})"
            )
        if comparison["ci_low"] is None:
            lines.append(f"- **{a} - {b}** success difference over {comparison['tasks']} paired task(s): {comparison['note']}")
        else:
            lines.append(
                f"- **{a} - {b}** success difference (paired by task, {comparison['tasks']} tasks): "
                f"mean {comparison['mean_diff']:+.1%}, {comparison['confidence']:.0%} bootstrap CI "
                f"[{comparison['ci_low']:+.1%}, {comparison['ci_high']:+.1%}] "
                f"({comparison['iterations']} resamples, seed {comparison['seed']})"
            )
        cost_cmp = comparison.get("cost_diff")
        if isinstance(cost_cmp, dict):
            if cost_cmp.get("ci_low") is not None:
                lines.append(
                    f"- **{a} - {b}** mean cost difference ({cost_cmp['tasks']} paired tasks): "
                    f"mean {cost_cmp['mean_diff']:+.4f} USD, {cost_cmp['confidence']:.0%} CI "
                    f"[{cost_cmp['ci_low']:+.4f}, {cost_cmp['ci_high']:+.4f}]"
                )
            elif cost_cmp.get("tasks"):
                lines.append(f"- **{a} - {b}** mean cost difference ({cost_cmp['tasks']} paired task(s)): {cost_cmp['note']}")
        rw_cmp = comparison.get("rework_diff")
        if isinstance(rw_cmp, dict):
            if rw_cmp.get("ci_low") is not None:
                lines.append(
                    f"- **{a} - {b}** mean rework difference ({rw_cmp['tasks']} paired tasks): "
                    f"mean {rw_cmp['mean_diff']:+.2f} rounds, {rw_cmp['confidence']:.0%} CI "
                    f"[{rw_cmp['ci_low']:+.2f}, {rw_cmp['ci_high']:+.2f}]"
                )
            elif rw_cmp.get("tasks"):
                lines.append(f"- **{a} - {b}** mean rework difference ({rw_cmp['tasks']} paired task(s)): {rw_cmp['note']}")
    return "\n".join(lines)


def _row(arm: str, task: str, c: dict[str, Any]) -> str:
    success = f"{_pct(c['success_rate'])} ({c['successes']}/{c['valid']})"
    mismatch = f"{_pct(c['done_claim_mismatch_rate'])} ({c['done_claim_mismatches']}/{c['valid']})"
    cost = f"{_usd(c['mean_cost_usd'])} (n={c['cost_trials']})" if c["cost_trials"] else "-"
    return f"| {arm} | {task} | {c['trials']} | {c['void']} | {success} | {cost} | {mismatch} |"


def _strategy_row(c: dict[str, Any]) -> str:
    strat = c["strategy"] or "-"
    h_lbl = _harness_label(c["harness"])
    iso = c.get("isolation_state", "unknown")
    cps = _usd(c["cost_per_success_usd"])
    rework = f"{_flt(c['mean_rework_rounds'])} (n={c['rework_trials']})" if c["rework_trials"] else "-"
    catch = f"{_pct(c['confirmed_catch_rate'])} (n={c['verdict_trials']})" if c["verdict_trials"] else "-"
    esc = f"{_pct(c['escaped_defect_rate'])} (n={c['escape_trials']})" if c["escape_trials"] else "-"
    vpf = (
        f"{_pct(c['visible_pass_fail_rate'])} ({c['visible_pass_fail_hits']}/{c['visible_pass_fail_trials']})"
        if c.get("visible_pass_fail_trials")
        else "-"
    )
    contract = f"{_pct(c['artifact_contract_rate'])} (n={c['artifact_contract_trials']})" if c["artifact_contract_trials"] else "-"
    kb = f"{_pct(c['keep_base_rate'])} ({c['keep_base_count']}/{c['valid']})" if c["valid"] else "-"
    return f"| {c['arm']} | {strat} | {h_lbl} | {iso} | {cps} | {rework} | {catch} | {esc} | {vpf} | {contract} | {kb} | {c['inconclusive']} |"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize a multi-arm replay results JSONL")
    parser.add_argument("results", type=Path, nargs="+", help="results JSONL file(s) written by run_replay.py --out")
    parser.add_argument("--compare", nargs=2, metavar=("ARM_A", "ARM_B"), help="paired-by-task bootstrap CI for success/cost/rework A - B")
    parser.add_argument("--iterations", type=int, default=10000, help="bootstrap resamples (default 10000)")
    parser.add_argument("--seed", type=int, default=0, help="bootstrap seed (default 0)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    args = parser.parse_args(argv)
    if args.iterations < 100:
        parser.error("--iterations must be >= 100")
    try:
        records = load_records(args.results)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"replay_report: {exc}\n")
        return 2
    if not records:
        sys.stderr.write("replay_report: no records\n")
        return 2
    summary = summarize(records)
    comparison = None
    if args.compare:
        known = {r["arm"] for r in records}
        missing = [a for a in args.compare if a not in known]
        if missing:
            sys.stderr.write(f"replay_report: unknown arm(s) {missing}; present: {sorted(known)}\n")
            return 2
        comparison = compare_arms(records, args.compare[0], args.compare[1], args.iterations, args.seed)
    if args.json:
        print(json.dumps({"summary": summary, "comparison": comparison}, indent=2, ensure_ascii=False))
    else:
        print(format_markdown(summary, comparison))
    return 0


if __name__ == "__main__":
    sys.exit(main())
