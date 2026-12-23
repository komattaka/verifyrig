#!/usr/bin/env python3
"""v0.7 measured routing, rollout step 2: `vr routing report`."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_routing import RoutingCase, STORE  # noqa: E402
from verifyrig import decisions, routing, routing_report as rr  # noqa: E402
from verifyrig.decisions import StoreError  # noqa: E402

NOW = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
UNKNOWN_COST = {"source": "unknown", "usd": None}


def ts(days_ago: float) -> str:
    return decisions.fmt_ts(NOW - timedelta(days=days_ago))


class Fixture(unittest.TestCase):
    """A hand-built telemetry store in a plain directory (the chain code needs no git)."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-rep-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.root = Path(self._tmp)
        profile = self.root / ".verifyrig" / "profile.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_bytes((KIT_ROOT / "profiles" / "claude-code.yaml").read_bytes())
        self.n = 0

    def put(self, rec: Dict[str, Any], days_ago: float) -> None:
        routing.append_record(self.root, dict(rec, created_at=ts(days_ago)))

    def change(
        self,
        cid: str,
        days_ago: float,
        rounds: Sequence[Tuple[Any, ...]] = (),  # (confirmed, author, cost[, reviewed]); reviewed None = field absent
        merged_days_ago: Optional[float] = None,
        detection: str = "active",
        escapes: int = 0,
        tier: Optional[str] = "standard",
        areas: Sequence[str] = ("src",),
        model: str = "sonnet",
        effort: str = "medium",
        task_class: str = "bugfix",
        role: str = "execution",
        attested: str = "self",
        exploration: bool = False,
        same_patch: bool = False,
        tamper_verdict: bool = False,
        harness_sha256: Optional[str] = None,
    ) -> None:
        cid = (cid * 16)[:16] if len(cid) < 16 else cid
        assign_fields: Dict[str, Any] = dict(
            change_id=cid, role=role, task_class=task_class, area=list(areas), brief_sha256="b" * 64,
            base_sha=None, assigned={"model": model, "effort": effort}, harness="claude-code", exploration=exploration,
        )
        if harness_sha256 is not None:
            assign_fields["harness_sha256"] = harness_sha256
        self.put(routing._base("assign", **assign_fields), days_ago)
        last_patch = None
        for number, spec in enumerate(rounds, start=1):
            confirmed, author, cost = spec[:3]
            reviewed = spec[3] if len(spec) > 3 else True
            extra = {} if reviewed is None else {"reviewed": reviewed}
            if not (same_patch and last_patch):
                self.n += 1
            patch = f"{self.n:040x}"
            last_patch = patch
            vdir = self.root / ".verifyrig" / "verdicts"
            vdir.mkdir(parents=True, exist_ok=True)
            raw = json.dumps({"required_tier": tier}).encode("utf-8")
            if tier is not None:
                (vdir / f"{patch}.json").write_bytes(b'{"required_tier": "light", "edited": true}' if tamper_verdict else raw)
            self.put(routing._base(
                "round", change_id=cid, round=number, patch_id=patch, verdict_sha256=hashlib.sha256(raw).hexdigest(),
                verdict="PASS", author={"model": author[0], "effort": author[1]}, attested_by=attested,
                confirmed=confirmed, plausible=0, cost=cost, **extra,
            ), days_ago - 0.1 * number)
        if merged_days_ago is not None:
            self.put(routing._base(
                "merge", change_id=cid, patch_id=last_patch or "f" * 40, merged_sha="d" * 40, escape_detection=detection,
            ), merged_days_ago)
        for i in range(escapes):
            self.put(routing._base("escape", change_id=cid, source="audit", ref=f"r{i}"), 0.5)

    def report(self, **kw: Any) -> Dict[str, Any]:
        kw.setdefault("window_days", 365)
        return rr.build_report(self.root, NOW, **kw)

    @staticmethod
    def entry(view: List[Dict[str, Any]], **cell: str) -> Dict[str, Any]:
        found = [e for e in view if all(e["cell"][k] == v for k, v in cell.items())]
        assert len(found) == 1, (cell, [e["cell"] for e in view])
        return found[0]


def cost(usd: float) -> Dict[str, Any]:
    return {"source": "reported", "usd": usd}


SONNET = ("sonnet", "medium")
OPUS_HIGH = ("opus", "high")


class BetaTests(unittest.TestCase):
    def test_the_cdf_matches_known_values(self) -> None:
        self.assertAlmostEqual(rr.betainc(1, 1, 0.37), 0.37, places=10)
        self.assertAlmostEqual(rr.betainc(2, 2, 0.5), 0.5, places=12)
        self.assertAlmostEqual(rr.betainc(2, 5, 0.3), 0.579825, places=9)  # 1 - (0.7^6 + 6 * 0.3 * 0.7^5)
        self.assertAlmostEqual(rr.betainc(0.5, 0.5, 0.25), 1 / 3, places=9)  # arcsine law: 2/pi * asin(sqrt(x))
        self.assertAlmostEqual(rr.betainc(5, 1, 0.8), 0.8 ** 5, places=10)
        self.assertEqual((rr.betainc(3, 4, 0.0), rr.betainc(3, 4, 1.0)), (0.0, 1.0))
        self.assertAlmostEqual(rr.betainc(30, 70, 0.3) + rr.betainc(70, 30, 0.7), 1.0, places=10)  # symmetry
        with self.assertRaises(ValueError):
            rr.betainc(0, 1, 0.5)

    def test_the_quantile_inverts_the_cdf_and_matches_closed_forms(self) -> None:
        for b in (1, 2, 5, 9):  # Beta(1, b): 1 - (1 - p) ** (1 / b)
            for p in (0.05, 0.5, 0.95):
                self.assertAlmostEqual(rr.beta_quantile(1, b, p), 1 - (1 - p) ** (1 / b), places=9)
        self.assertAlmostEqual(rr.beta_quantile(2, 2, 0.5), 0.5, places=10)
        self.assertAlmostEqual(rr.beta_quantile(0.5, 0.5, 1 / 3), 0.25, places=8)
        for a, b in ((2.5, 7.5), (13, 4), (0.7, 3.2), (40.5, 60.5)):
            for p in (0.05, 0.5, 0.95):
                self.assertAlmostEqual(rr.betainc(a, b, rr.beta_quantile(a, b, p)), p, places=9)
        self.assertEqual((rr.beta_quantile(2, 3, 0.0), rr.beta_quantile(2, 3, 1.0)), (0.0, 1.0))

    def test_the_credible_interval_is_the_5_and_95_percent_quantiles(self) -> None:
        lo, hi = rr.credible_interval(2, 8)
        self.assertAlmostEqual(rr.betainc(2, 8, lo), 0.05, places=9)
        self.assertAlmostEqual(rr.betainc(2, 8, hi), 0.95, places=9)
        self.assertLess(lo, 0.2)
        self.assertGreater(hi, 0.2)


class MetricTests(Fixture):
    def build(self, vtier: Optional[str] = "standard") -> None:
        # one cell: execution sonnet/medium, bugfix, area src
        self.change("a", 100, [(1, SONNET, cost(1.0)), (0, OPUS_HIGH, cost(2.0))], merged_days_ago=60, escapes=1, tier=vtier)
        self.change("b", 90, [(0, SONNET, cost(0.5))], merged_days_ago=50, tier=vtier)
        self.change("c", 20, [(0, SONNET, cost(0.5))], merged_days_ago=5, tier=vtier)  # merged, but immature
        self.change("d", 40, [(0, SONNET, cost(1.0))], tier=vtier)  # never merged: abandoned
        self.change("e", 3)  # assigned a moment ago, no round: open
        self.change("f", 45, [(0, SONNET, UNKNOWN_COST)], merged_days_ago=40, detection="inactive", tier=vtier)

    def test_the_metric_math(self) -> None:
        self.build()
        rep = self.report()
        self.assertEqual(rep["schema"], "verifyrig/routing-report@1")
        self.assertEqual(rep["changes"], 6)
        e = self.entry(rep["views"]["expected_tier"], role="execution", model="sonnet", effort="medium",
                       task_class="bugfix", area="src")
        self.assertEqual((e["tier"], e["n"], e["changes"]), ("standard", 6.0, 6))
        # first verifier round CONFIRMED: only change a, of the five that have a round
        c = e["confirmed_rate"]
        self.assertEqual((c["k"], c["n"], c["observed"]), (1.0, 5.0, 0.2))
        # alone in its tier: the prior is the flat Beta(1, 1), so the posterior is Beta(1 + 1, 1 + 4)
        self.assertEqual(c["mean"], round(2 / 7, 4))
        self.assertEqual((c["lo"], c["hi"]), tuple(round(x, 4) for x in rr.credible_interval(2.0, 5.0)))
        # rework = mean(rounds - 1) over the five: a had 2 rounds
        self.assertEqual((e["rework"]["mean"], e["rework"]["n"]), (0.2, 5.0))
        # ladder raise: a's second author opus/high is stronger than sonnet/medium
        self.assertEqual((e["ladder_raise"]["k"], e["ladder_raise"]["n"]), (1.0, 5.0))
        # abandonment: d of the five that are merged or older than 14 days; e is open and excluded
        ab = e["abandonment"]
        self.assertEqual((ab["k"], ab["n"], ab["excluded_open"]), (1.0, 5.0, 1.0))
        # escape: a and b are mature and active; c is immature, f has detection inactive (unknown)
        es = e["escape_rate"]
        self.assertEqual((es["k"], es["n"], es["excluded_immature"], es["excluded_unknown"]), (1.0, 2.0, 1.0, 1.0))
        self.assertEqual(es["mean"], 0.5)  # Beta(1 + 1, 1 + 1)
        self.assertEqual((es["lo"], es["hi"]), tuple(round(x, 4) for x in rr.credible_interval(2.0, 2.0)))
        self.assertTrue(es["insufficient"])
        self.assertEqual(rep["excluded"]["open"], 1)
        self.assertEqual(rep["excluded"]["immature"], 1)
        self.assertEqual(rep["excluded"]["escape_unknown"], 1)
        # cost: a (3.0), b, c, d are known = 5.0 in total; three of them merged; e and f are unknown, never 0
        cm = e["cost_per_merge"]
        self.assertEqual(cm["usd_known_total"], 5.0)
        self.assertEqual((cm["merged"], cm["n_cost_known"]), (3.0, 4.0))
        self.assertEqual(cm["usd"], round(5.0 / 3.0, 4))
        self.assertEqual(cm["unknown_share"], round(2 / 6, 4))
        self.assertTrue(cm["cost_unreliable"])

    def test_the_two_strata_split_by_the_final_tier_and_the_expected_tier(self) -> None:
        self.change("a", 100, [(0, SONNET, cost(1.0))], merged_days_ago=60, tier="standard")
        self.change("b", 100, [(0, SONNET, cost(1.0))], merged_days_ago=60, tier="standard")
        self.change("e", 100, [(0, SONNET, cost(1.0))], merged_days_ago=60, tier="standard")
        self.change("c", 100, [(0, SONNET, cost(1.0))], merged_days_ago=60, tier="high")  # bigger diff, higher tier
        self.change("d", 100, [(0, SONNET, cost(1.0))], merged_days_ago=60, tier=None)  # verdict missing: unknown
        rep = self.report()
        final = {e["tier"]: e["n"] for e in rep["views"]["final_tier"]}
        self.assertEqual(final, {"standard": 3.0, "high": 1.0, "unknown": 1.0})  # never pooled across tiers
        expected = {e["tier"]: e["n"] for e in rep["views"]["expected_tier"]}
        self.assertEqual(expected, {"standard": 5.0})  # each is predicted by the other four: standard is most common

    def test_a_verdict_that_no_longer_matches_its_round_line_gives_an_unknown_tier(self) -> None:
        self.change("a", 100, [(0, SONNET, cost(1.0))], tier="standard", tamper_verdict=True)
        self.change("b", 100, [(0, SONNET, cost(1.0))], tier="standard")
        final = {e["tier"]: e["n"] for e in self.report()["views"]["final_tier"]}
        self.assertEqual(final, {"standard": 1.0, "unknown": 1.0})  # the edited file says "light", which is not used

    def test_the_expected_tier_never_counts_the_change_itself(self) -> None:
        self.change("a", 50, [(0, SONNET, cost(1.0))], tier="standard")
        self.assertEqual({e["tier"] for e in self.report()["views"]["expected_tier"]}, {"unknown"})  # no other change
        self.change("b", 50, [(0, SONNET, cost(1.0))], tier="high")
        # a is predicted by b (high) and b by a (standard): neither votes for itself
        expected = sorted((e["tier"], e["n"]) for e in self.report()["views"]["expected_tier"])
        self.assertEqual(expected, [("high", 1.0), ("standard", 1.0)])

    def test_an_expected_tier_tie_goes_to_the_higher_tier(self) -> None:
        for i, tier in enumerate(("standard", "standard", "high", "high")):
            self.change(f"{i + 1:016x}", 50, [(0, SONNET, cost(1.0))], tier=tier)
        self.change("c", 50, [(0, SONNET, cost(1.0))], tier=None)  # its tier is unknown: 2 standard vs 2 high among the others
        view = self.report()["views"]["expected_tier"]
        self.assertEqual({e["tier"]: e["n"] for e in view}, {"high": 3.0, "standard": 2.0})
        # a standard change sees 1 standard and 2 high: high. a high change sees 2 standard and 1 high: standard.
        self.assertEqual({e["tier"]: e["changes"] for e in view}, {"high": 3, "standard": 2})

    def test_a_change_in_k_areas_weighs_one_over_k_in_each(self) -> None:
        self.change("a", 50, [(1, SONNET, cost(1.0))], areas=("api", "web"))
        self.change("b", 50, [(0, SONNET, cost(1.0))], areas=("api",))
        view = self.report()["views"]["final_tier"]
        api, web = self.entry(view, area="api"), self.entry(view, area="web")
        self.assertEqual((api["n"], api["changes"]), (1.5, 2))
        self.assertEqual((web["n"], web["changes"]), (0.5, 1))
        self.assertEqual((api["confirmed_rate"]["k"], api["confirmed_rate"]["n"]), (0.5, 1.5))
        self.assertEqual((web["confirmed_rate"]["k"], web["confirmed_rate"]["n"]), (0.5, 0.5))

    @staticmethod
    def child_post(parent: Tuple[float, float], s: float, n: float) -> Tuple[float, float]:
        """The rule, written out: prior = parent mean at min(5, parent pseudo-counts), at least 1 per side."""
        strength, mean = min(5.0, sum(parent)), parent[0] / sum(parent)
        return max(1.0, strength * mean) + s, max(1.0, strength * (1 - mean)) + (n - s)

    def test_the_prior_is_the_parent_cell_without_the_cells_own_data(self) -> None:
        # cell X (sonnet, area x): 0 of 4 CONFIRMED; cell Y (same task class, area y): 4 of 4
        for i in range(4):
            self.change(f"a{i}", 50, [(0, SONNET, cost(1.0))], areas=("x",))
            self.change(f"b{i}", 50, [(1, SONNET, cost(1.0))], areas=("y",))
        view = self.report()["views"]["final_tier"]
        x, y = self.entry(view, area="x"), self.entry(view, area="y")
        # X's ancestors hold only Y's data (root Beta(1,1), then the two parent levels), and the reverse for Y
        top_x = self.child_post((1.0, 1.0), 4, 4)
        a, b = self.child_post(self.child_post(top_x, 4, 4), 0, 4)
        self.assertEqual(x["confirmed_rate"]["mean"], round(a / (a + b), 4))
        self.assertEqual((x["confirmed_rate"]["lo"], x["confirmed_rate"]["hi"]),
                         tuple(round(v, 4) for v in rr.credible_interval(a, b)))
        top_y = self.child_post((1.0, 1.0), 0, 4)
        a, b = self.child_post(self.child_post(top_y, 0, 4), 4, 4)
        self.assertEqual(y["confirmed_rate"]["mean"], round(a / (a + b), 4))
        self.assertLess(x["confirmed_rate"]["mean"], 0.5)
        self.assertGreater(y["confirmed_rate"]["mean"], 0.5)
        self.assertEqual(x["confirmed_rate"]["observed"], 0.0)
        self.assertTrue(x["insufficient"])  # n < 20

    def test_a_cell_alone_in_its_tier_gets_the_flat_prior_interval(self) -> None:
        for i in range(3):
            self.change(f"{i + 1:016x}", 50, [(1, SONNET, cost(1.0))])
        c = self.entry(self.report()["views"]["final_tier"], area="src")["confirmed_rate"]
        self.assertEqual((c["k"], c["n"], c["mean"]), (3.0, 3.0, 0.8))  # Beta(1 + 3, 1 + 0), not a prior built from itself
        self.assertAlmostEqual(c["lo"], 0.05 ** 0.25, places=3)  # ~0.473
        self.assertAlmostEqual(c["hi"], 0.95 ** 0.25, places=3)  # ~0.987
        self.assertLess(c["lo"], 0.5)
        self.assertLess(c["hi"], 0.9999)

    def test_a_lone_cell_with_no_successes_gets_the_flat_prior_interval(self) -> None:
        for i in range(2):
            self.change(f"{i + 1:016x}", 50, [(0, SONNET, cost(1.0))])
        c = self.entry(self.report()["views"]["final_tier"], area="src")["confirmed_rate"]
        self.assertEqual((c["k"], c["n"], c["mean"]), (0.0, 2.0, 0.25))  # Beta(1, 1 + 2)
        self.assertAlmostEqual(c["lo"], 1 - 0.95 ** (1 / 3), places=3)  # ~0.017
        self.assertAlmostEqual(c["hi"], 1 - 0.05 ** (1 / 3), places=3)  # ~0.632

    def test_the_prior_counts_are_at_least_one_on_each_side(self) -> None:
        for i in range(30):  # a unanimous parent: the child's prior still has 1 on the other side
            self.change(f"{i + 1:016x}", 50, [(1, SONNET, cost(1.0))], areas=("p",))
        self.change("f" * 16, 50, [(1, SONNET, cost(1.0))], areas=("q",))
        q = self.entry(self.report()["views"]["final_tier"], area="q")["confirmed_rate"]
        self.assertLess(q["hi"], 1.0)
        a, b = self.child_post(self.child_post(self.child_post((1.0, 1.0), 30, 30), 30, 30), 1, 1)
        self.assertEqual(q["mean"], round(a / (a + b), 4))
        self.assertGreaterEqual(b, 1.0)

    def test_the_first_round_line_keeps_its_confirmed_even_if_the_same_patch_later_passes(self) -> None:
        # round 1 FAIL with a CONFIRMED finding, then a PASS re-run recorded for the very same patch-id
        self.change("a", 50, [(1, SONNET, cost(1.0)), (0, SONNET, cost(1.0))], same_patch=True)
        self.change("b", 50, [(0, SONNET, cost(1.0))])
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertEqual((e["confirmed_rate"]["k"], e["confirmed_rate"]["n"]), (1.0, 2.0))
        self.assertEqual((e["rework"]["mean"], e["rework"]["n"]), (0.5, 2.0))  # 2 lines for a, 1 for b
        self.assertEqual(e["cost_per_merge"]["usd_known_total"], 3.0)

    def test_a_failed_launch_is_not_the_first_round_and_not_rework(self) -> None:
        # a timeout line (reviewed false, confirmed 0), then a real run that finds a CONFIRMED, then a clean re-run
        self.change("a", 50, [(0, SONNET, UNKNOWN_COST, False), (1, SONNET, cost(1.0)), (0, SONNET, cost(1.0))])
        self.change("b", 50, [(0, SONNET, cost(1.0))])
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertEqual((e["confirmed_rate"]["k"], e["confirmed_rate"]["n"]), (1.0, 2.0))  # a's first reviewed line
        self.assertEqual((e["rework"]["mean"], e["rework"]["n"]), (0.5, 2.0))  # a: 2 reviewed lines; the failed one is not
        self.assertEqual(e["confirmed_rate"]["excluded_unknown_review"], 0.0)

    def test_a_change_with_only_failed_launches_has_no_reviewed_round(self) -> None:
        self.change("a", 50, [(0, SONNET, UNKNOWN_COST, False), (0, SONNET, UNKNOWN_COST, False)])
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertEqual((e["confirmed_rate"]["n"], e["rework"]["n"]), (0.0, 0.0))
        self.assertEqual(e["confirmed_rate"]["excluded_unknown_review"], 0.0)

    def test_lines_without_the_reviewed_field_are_unknown_not_reviewed(self) -> None:
        self.change("a", 50, [(1, SONNET, cost(1.0), None)])  # older data only
        self.change("b", 50, [(1, SONNET, cost(1.0), None), (0, SONNET, cost(1.0))])  # unknown first line, then reviewed
        self.change("c", 50, [(0, SONNET, cost(1.0), False), (0, SONNET, cost(1.0), None), (1, SONNET, cost(1.0))])
        self.change("d", 50, [(0, SONNET, cost(1.0))])  # a change with the field: eligible
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertEqual((e["confirmed_rate"]["k"], e["confirmed_rate"]["n"]), (0.0, 1.0))  # only d
        self.assertEqual(e["confirmed_rate"]["excluded_unknown_review"], 3.0)  # a, b and c
        self.assertEqual((e["rework"]["mean"], e["rework"]["n"], e["rework"]["excluded_unknown_review"]), (0.0, 1.0, 3.0))

    def test_a_cell_is_not_insufficient_at_20_changes(self) -> None:
        for i in range(20):
            self.change(f"{i:016x}", 50, [(0, SONNET, cost(1.0))], merged_days_ago=40)
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertFalse(e["insufficient"])
        self.assertFalse(e["confirmed_rate"]["insufficient"])
        self.assertTrue(e["escape_rate"]["insufficient"] is False)
        self.assertEqual(e["cost_per_merge"]["usd"], 1.0)
        self.assertFalse(e["cost_per_merge"]["cost_unreliable"])

    def test_the_window_lag_and_abandon_parameters(self) -> None:
        self.change("a", 100, [(0, SONNET, cost(1.0))], merged_days_ago=31)
        self.change("b", 100, [(0, SONNET, cost(1.0))], merged_days_ago=29)
        self.change("c", 14, [(0, SONNET, cost(1.0))])  # exactly 14 days old: still open
        self.change("d", 15, [(0, SONNET, cost(1.0))])  # past 14 days: abandoned
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertEqual((e["escape_rate"]["n"], e["escape_rate"]["excluded_immature"]), (1.0, 1.0))
        self.assertEqual((e["abandonment"]["k"], e["abandonment"]["n"], e["abandonment"]["excluded_open"]), (1.0, 3.0, 1.0))
        wide = self.entry(self.report(lag_days=20, abandon_days=30)["views"]["final_tier"], area="src")
        self.assertEqual(wide["escape_rate"]["n"], 2.0)
        self.assertEqual(wide["abandonment"]["k"], 0.0)
        short = self.report(window_days=60)
        self.assertEqual((short["changes"], short["excluded"]["outside_window"]), (2, 2))

    def test_an_unknown_cost_is_never_counted_as_zero(self) -> None:
        self.change("a", 50, [(0, SONNET, cost(2.0))], merged_days_ago=40)
        self.change("b", 50, [(0, SONNET, UNKNOWN_COST)], merged_days_ago=40)
        self.change("c", 50, [(0, SONNET, cost(1.0)), (0, SONNET, UNKNOWN_COST)], merged_days_ago=40)  # one round unknown
        cm = self.entry(self.report()["views"]["final_tier"], area="src")["cost_per_merge"]
        self.assertEqual((cm["usd"], cm["merged"], cm["n_cost_known"]), (2.0, 1.0, 1.0))  # not 3.0 / 3 and not 1.0
        self.assertEqual(cm["unknown_share"], round(2 / 3, 4))
        self.assertTrue(cm["cost_unreliable"])
        only_unknown = Fixture()
        only_unknown.setUp()
        self.addCleanup(only_unknown._tmp and shutil.rmtree, only_unknown._tmp, True)
        only_unknown.change("a", 50, [(0, SONNET, UNKNOWN_COST)], merged_days_ago=40)
        cm = self.entry(only_unknown.report()["views"]["final_tier"], area="src")["cost_per_merge"]
        self.assertIsNone(cm["usd"])
        self.assertEqual(cm["unknown_share"], 1.0)

    def test_the_cost_unreliable_threshold_is_a_share_above_20_percent(self) -> None:
        for i in range(4):
            self.change(f"{i:016x}", 50, [(0, SONNET, cost(1.0))], merged_days_ago=40)
        self.change("f", 50, [(0, SONNET, UNKNOWN_COST)], merged_days_ago=40)  # exactly 20%
        self.assertFalse(self.entry(self.report()["views"]["final_tier"], area="src")["cost_per_merge"]["cost_unreliable"])
        self.change("e", 50, [(0, SONNET, UNKNOWN_COST)], merged_days_ago=40)  # 2 of 6
        self.assertTrue(self.entry(self.report()["views"]["final_tier"], area="src")["cost_per_merge"]["cost_unreliable"])

    def test_the_splits_by_attestation_and_exploration(self) -> None:
        self.change("a", 50, [(0, SONNET, cost(1.0))], attested="vr", exploration=True)
        self.change("b", 50, [(0, SONNET, cost(1.0))], attested="self")
        self.change("c", 50)  # no round: attested none
        split = self.entry(self.report()["views"]["expected_tier"], area="src")["split"]
        self.assertEqual(split["attested_by"], {"mixed": 0.0, "none": 1.0, "self": 1.0, "vr": 1.0})
        # c has no round (attested none) and no tier of its own, but weighs 1 in the expected-tier view
        self.assertEqual(split["exploration"], {"false": 2.0, "true": 1.0})

    def test_a_ladder_comparison_that_cannot_be_ordered_is_not_a_no(self) -> None:
        self.change("a", 50, [(0, SONNET, cost(1.0)), (0, ("mystery", "high"), cost(1.0))])
        self.change("b", 50, [(0, SONNET, cost(1.0)), (0, ("opus", "low"), cost(1.0))])  # mixed axes: not a raise
        e = self.entry(self.report()["views"]["final_tier"], area="src")
        self.assertEqual((e["ladder_raise"]["k"], e["ladder_raise"]["n"], e["ladder_raise"]["excluded_incomparable"]), (0.0, 1.0, 1.0))

    def test_d16_override_expiry_uses_report_now_not_wall_clock(self) -> None:
        from verifyrig import profiles

        base_text = (KIT_ROOT / "profiles" / "claude-code.yaml").read_text(encoding="utf-8")
        lines = []
        for ln in base_text.splitlines():
            lines.append("model_order: haiku < sonnet < opus < opus-next" if ln.startswith("model_order:") else ln)
            if ln.startswith("verifier_strength:"):
                lines.append("  opus-next: {high: high}")
        override_text = "\n".join(lines) + "\n"
        digest = profiles.strength_override_digest(profiles.parse(override_text))
        real_now = decisions.utc_now()
        exp_ts = decisions.fmt_ts(real_now + timedelta(days=30))
        rec, _ = decisions.make_record(
            {
                "statement": f"Approve opus-next strength_sha256:{digest}",
                "scope": [".verifyrig/profile.yaml"],
                "source": {"kind": "human-cli", "ref": "test", "utterance": "approve temporary override"},
                "expires_at": exp_ts,
            },
            real_now,
        )
        dec_id = decisions.append_record(self.root, rec)["id"]
        (self.root / ".verifyrig" / "profile.yaml").write_text(
            override_text + f"verifier_strength_decision: {dec_id}\n",
            encoding="utf-8",
        )
        self.change("ab", 10, [(0, SONNET, cost(1.0)), (0, ("opus-next", "high"), cost(1.0))])
        before_exp = real_now + timedelta(days=1)
        after_exp = real_now + timedelta(days=60)
        rep_active = rr.build_report(self.root, before_exp, window_days=365)
        e_active = self.entry(rep_active["views"]["final_tier"], area="src")
        self.assertEqual((e_active["ladder_raise"]["k"], e_active["ladder_raise"]["excluded_incomparable"]), (1.0, 0.0))

        rep_expired = rr.build_report(self.root, after_exp, window_days=365)
        e_expired = self.entry(rep_expired["views"]["final_tier"], area="src")
        self.assertEqual((e_expired["ladder_raise"]["k"], e_expired["ladder_raise"]["excluded_incomparable"]), (0.0, 1.0))

    def test_rounds_without_a_known_change_are_excluded_not_attributed(self) -> None:
        self.put(routing._base(
            "round", change_id=None, round=1, patch_id="e" * 40, verdict_sha256="a" * 64, verdict="PASS",
            author={"model": None, "effort": None}, attested_by="self", confirmed=0, plausible=0, cost=UNKNOWN_COST), 1)
        rep = self.report()
        self.assertEqual((rep["changes"], rep["excluded"]["rounds_without_assignment"]), (0, 1))
        self.assertEqual(rep["views"], {"final_tier": [], "expected_tier": []})

    def test_the_report_is_read_only_and_deterministic(self) -> None:
        self.build_two()
        before = (self.root / STORE).read_bytes()
        first = json.dumps(self.report(), sort_keys=True)
        self.assertEqual(json.dumps(self.report(), sort_keys=True), first)
        self.assertEqual((self.root / STORE).read_bytes(), before)

    def build_two(self) -> None:
        self.change("a", 50, [(1, SONNET, cost(1.0))], merged_days_ago=40)
        self.change("b", 50, [(0, OPUS_HIGH, cost(3.0))], model="opus", effort="high", merged_days_ago=40)

    def test_a_broken_chain_raises_and_a_missing_store_is_an_empty_report(self) -> None:
        empty = self.report()
        self.assertEqual((empty["changes"], empty["store"]["exists"]), (0, False))
        self.assertEqual(empty["views"], {"final_tier": [], "expected_tier": []})
        self.build_two()
        path = self.root / STORE
        first, *rest = path.read_bytes().split(b"\n")
        path.write_bytes(first.replace(b'"role":"execution"', b'"role":"reasoning"') + b"\n" + b"\n".join(rest))
        with self.assertRaises(StoreError):
            self.report()


class ReportCliTests(RoutingCase):
    def report(self, *args: str) -> Any:
        return self.vr("routing", "report", *args)

    def test_an_empty_store_is_exit_0(self) -> None:
        proc = self.report()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn("0 change(s)", proc.stdout.decode("utf-8"))
        self.assertEqual(json.loads(self.report("--json").stdout)["changes"], 0)

    def test_a_broken_chain_is_exit_2_with_no_report(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        self.record()
        path = self.repo / STORE
        first, *rest = path.read_bytes().split(b"\n")
        path.write_bytes(first.replace(b'"role":"execution"', b'"role":"reasoning"') + b"\n" + b"\n".join(rest))
        for args in ((), ("--json",)):
            proc = self.report(*args)
            self.assertEqual(proc.returncode, 2, self.out_text(proc))
            self.assertEqual(proc.stdout, b"")  # no partial output
            self.assertIn("INCONCLUSIVE", proc.stderr.decode("utf-8"))
        path.write_bytes(b"not json\n")
        self.assertEqual(self.report().returncode, 2)

    def test_the_json_shape_is_stable(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        self.assertEqual(self.record("medium", None, "--cost-usd", "0.5", "--cost-source", "reported").returncode, 0)
        proc = self.report("--json")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        doc = json.loads(proc.stdout)
        self.assertEqual(
            sorted(doc),
            ["changes", "confounding", "excluded", "generated_at", "parameters", "schema", "store", "views"],
        )
        self.assertEqual(
            sorted(doc["confounding"]),
            ["confounded", "harness_revisions", "harness_state", "missing_harness_digest",
             "model_effort_changed", "proposal_action", "reason"],
        )
        self.assertEqual(doc["schema"], "verifyrig/routing-report@1")
        self.assertEqual(doc["parameters"], {"abandon_days": 14, "lag_days": 30, "window_days": 90})
        self.assertEqual(sorted(doc["store"]), ["exists", "head", "lines"])
        self.assertEqual(sorted(doc["excluded"]),
                         ["escape_unknown", "immature", "open", "outside_window",
                          "rounds_after_merge", "rounds_without_assignment"])
        self.assertEqual(sorted(doc["views"]), ["expected_tier", "final_tier"])
        entry = doc["views"]["final_tier"][0]
        self.assertEqual(sorted(entry), ["abandonment", "cell", "changes", "confirmed_rate", "cost_per_merge", "escape_rate",
                                         "insufficient", "ladder_raise", "n", "rework", "split", "tier"])
        self.assertEqual(sorted(entry["cell"]), ["area", "effort", "model", "role", "task_class"])
        self.assertEqual({k: entry["cell"][k] for k in ("role", "model", "effort", "task_class")},
                         {"role": "execution", "model": "sonnet", "effort": "medium", "task_class": "unknown"})
        extra = {"ladder_raise": ["excluded_incomparable"], "abandonment": ["excluded_open"],
                 "escape_rate": ["excluded_immature", "excluded_unknown"], "confirmed_rate": ["excluded_unknown_review"]}
        for name, excluded in extra.items():
            self.assertEqual(sorted(entry[name]),
                             sorted(["denominator", "hi", "insufficient", "k", "lo", "mean", "n", "observed", *excluded]))
        self.assertEqual(sorted(entry["rework"]), ["denominator", "excluded_unknown_review", "hi", "insufficient",
                                                   "interval", "lo", "mean", "n"])
        self.assertEqual(sorted(entry["cost_per_merge"]), ["cost_unreliable", "denominator", "insufficient", "merged",
                                                           "n_cost_known", "unknown_share", "usd", "usd_known_total"])
        self.assertEqual(sorted(entry["split"]), ["attested_by", "exploration"])
        self.assertEqual(entry["tier"], "standard")
        self.assertEqual(entry["cost_per_merge"]["usd_known_total"], round(0.5 / 3, 4))  # the brief names 3 areas
        self.assertTrue(all(isinstance(v, (int, float)) or v is None for v in
                            (entry["confirmed_rate"]["mean"], entry["confirmed_rate"]["lo"])))
        text = self.report().stdout.decode("utf-8")
        self.assertIn("confirmed_rate", text)
        self.assertIn("cost_per_merge", text)
        self.assertIn("confounding:", text)

    def test_bad_parameters_are_a_config_error(self) -> None:
        for args in (("--window-days", "0"), ("--abandon-days", "0"), ("--lag-days", "-1")):
            proc = self.report(*args)
            self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertEqual(self.report("--lag-days", "0").returncode, 0)


class ConfoundingGuardTests(Fixture):
    def test_stable_single_harness_allows_proposal_eligibility(self) -> None:
        h1 = "1" * 64
        self.change("c1", 20, rounds=[(0, SONNET, cost(1.0))], model="sonnet", effort="medium", harness_sha256=h1)
        self.change("c2", 15, rounds=[(0, OPUS_HIGH, cost(2.0))], model="opus", effort="high", harness_sha256=h1)
        conf = self.report()["confounding"]
        self.assertEqual(conf["harness_state"], "stable")
        self.assertFalse(conf["confounded"])
        self.assertEqual(conf["proposal_action"], "eligible")

    def test_overlapping_model_and_harness_change_fails_closed_confounded(self) -> None:
        self.change("c1", 20, rounds=[(0, SONNET, cost(1.0))], model="sonnet", effort="medium", harness_sha256="1" * 64)
        self.change("c2", 15, rounds=[(0, OPUS_HIGH, cost(2.0))], model="opus", effort="high", harness_sha256="2" * 64)
        conf = self.report()["confounding"]
        self.assertEqual(conf["harness_state"], "changed")
        self.assertTrue(conf["confounded"])
        self.assertEqual(conf["proposal_action"], "NO_ENTRY")

    def test_mixed_legacy_and_new_logs_fail_closed_never_stable(self) -> None:
        self.change("c1", 20, rounds=[(0, SONNET, cost(1.0))], model="sonnet", effort="medium", harness_sha256=None)
        self.change("c2", 15, rounds=[(0, SONNET, cost(1.0))], model="sonnet", effort="medium", harness_sha256="1" * 64)
        conf = self.report()["confounding"]
        self.assertEqual(conf["harness_state"], "unknown_mixed")
        self.assertTrue(conf["confounded"])
        self.assertEqual(conf["proposal_action"], "NO_ENTRY")

    def test_all_legacy_missing_harness_with_model_change_is_confounded(self) -> None:
        self.change("c1", 20, rounds=[(0, SONNET, cost(1.0))], model="sonnet", effort="medium", harness_sha256=None)
        self.change("c2", 15, rounds=[(0, OPUS_HIGH, cost(2.0))], model="opus", effort="high", harness_sha256=None)
        conf = self.report()["confounding"]
        self.assertEqual(conf["harness_state"], "unknown")
        self.assertTrue(conf["confounded"])
        self.assertEqual(conf["proposal_action"], "NO_ENTRY")


class PostMergeAndCanonicalModelTests(Fixture):
    def _put_legacy(self, rec: Dict[str, Any], days_ago: float) -> None:
        st = routing.load_store(self.root)
        line_obj = dict(rec, created_at=ts(days_ago), prev_sha256=st.head)
        path = routing.store_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as fh:
            fh.write((routing.canonical(line_obj) + "\n").encode("utf-8"))

    def test_assemble_excludes_rounds_and_duplicate_merges_after_first_merge(self) -> None:
        self.change("a1", 50, [(0, SONNET, cost(1.0))], merged_days_ago=40, tier="standard", harness_sha256="1" * 64)
        cid = ("a1" * 16)[:16]
        # Append 2 unrelated post-merge rounds and legacy duplicate merges for the same change_id.
        for idx, pid in enumerate(("e" * 40, "d" * 40), start=1):
            vdir = self.root / ".verifyrig" / "verdicts"
            vdir.mkdir(parents=True, exist_ok=True)
            raw = json.dumps({"required_tier": "high", "verifier": {"model": "opus", "effort": "xhigh"}}).encode("utf-8")
            (vdir / f"{pid}.json").write_bytes(raw)
            self.put(
                routing._base(
                    "round", change_id=cid, round=idx, patch_id=pid,
                    verdict_sha256=hashlib.sha256(raw).hexdigest(), verdict="FAIL",
                    author={"model": "opus", "effort": "xhigh"}, attested_by="vr",
                    confirmed=3, plausible=0, cost=UNKNOWN_COST, reviewed=True,
                ),
                10 - idx,
            )
            self._put_legacy(
                routing._base(
                    "merge", change_id=cid, patch_id=pid, merged_sha="c" * 40, escape_detection="active",
                ),
                5 - idx,
            )
        # Escape after merge must still be kept.
        self.put(routing._base("escape", change_id=cid, source="revert", ref="r99"), 1)

        rep = self.report()
        self.assertEqual(rep["excluded"]["rounds_after_merge"], 2)
        entry = self.entry(rep["views"]["final_tier"], area="src")
        self.assertEqual(entry["rework"]["mean"], 0.0)
        self.assertEqual(entry["escape_rate"]["k"], 1.0)
        self.assertEqual(entry["tier"], "standard")
        text = rr.render_text(rep)
        self.assertIn("rounds_after_merge 2", text)

    def test_assemble_excludes_duplicate_merge_from_two_pre_merge_passes(self) -> None:
        self.change("a2", 50, [(0, SONNET, cost(1.0)), (0, SONNET, cost(1.0))], merged_days_ago=40, tier="standard", harness_sha256="1" * 64)
        cid = ("a2" * 16)[:16]
        # Second legacy merge line for the earlier pre-merge PASS (5d ago) must be ignored so maturity stays at 40d.
        self._put_legacy(
            routing._base("merge", change_id=cid, patch_id="1" * 40, merged_sha="c" * 40, escape_detection="active"),
            5,
        )
        self.put(routing._base("escape", change_id=cid, source="audit", ref="dup-m"), 1)
        rep = self.report()
        self.assertEqual(rep["excluded"]["immature"], 0)
        entry = self.entry(rep["views"]["final_tier"], area="src")
        self.assertEqual((entry["escape_rate"]["k"], entry["escape_rate"]["n"]), (1.0, 1.0))

    def test_canonical_model_merges_suffix_and_bare_slugs_for_cells_and_verifiers(self) -> None:
        (self.root / ".verifyrig" / "profile.yaml").write_bytes((KIT_ROOT / "profiles" / "antigravity.yaml").read_bytes())
        h1 = "a" * 64
        vdir = self.root / ".verifyrig" / "verdicts"
        vdir.mkdir(parents=True, exist_ok=True)
        for idx, (cid, model, v_model, v_effort) in enumerate(
            [
                ("a1", "gemini-4-neon-medium", "gemini-4-neon-high", "high"),
                ("a2", "gemini-4-neon", "gemini-4-neon", "high"),
            ],
            start=1,
        ):
            full_cid = (cid * 16)[:16]
            self.put(
                routing._base(
                    "assign", change_id=full_cid, role="execution", task_class="feature", area=["src"],
                    brief_sha256="b" * 64, base_sha=None, assigned={"model": model, "effort": "medium"},
                    harness="antigravity", exploration=False, harness_sha256=h1,
                ),
                30 - idx,
            )
            pid = f"{idx:040x}"
            raw = json.dumps({
                "required_tier": "high",
                "verifier": {"model": v_model, "effort": v_effort},
            }).encode("utf-8")
            (vdir / f"{pid}.json").write_bytes(raw)
            self.put(
                routing._base(
                    "round", change_id=full_cid, round=1, patch_id=pid,
                    verdict_sha256=hashlib.sha256(raw).hexdigest(), verdict="PASS",
                    author={"model": model, "effort": "medium"}, attested_by="vr",
                    confirmed=0, plausible=0, cost=UNKNOWN_COST, reviewed=True,
                ),
                29 - idx,
            )

        store = routing.load_store(self.root)
        kit = rr.load_effective_kit(self.root, NOW)
        changes, _ = rr.assemble(self.root, store, NOW, 365, kit=kit)
        self.assertEqual({ch.model for ch in changes}, {"gemini-4-neon"})
        self.assertEqual({ch.verifier_pair for ch in changes}, {("gemini-4-neon", "high")})
        rep = self.report()
        self.assertFalse(rep["confounding"]["model_effort_changed"])
        self.assertEqual(len(rep["views"]["final_tier"]), 1)
        self.assertEqual(rep["views"]["final_tier"][0]["cell"]["model"], "gemini-4-neon")

        # Effort unknown must NOT strip a suffix fail-closed.
        self.assertEqual(
            rr._canonical_model_for_effort(kit, "gemini-4-neon-medium", rr.UNKNOWN),
            "gemini-4-neon-medium",
        )


if __name__ == "__main__":
    unittest.main()
