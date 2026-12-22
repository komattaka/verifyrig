#!/usr/bin/env python3
"""v0.7 measured routing, rollout step 3: `vr routing propose` raise-only proposals and safety guards."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_routing import RoutingCase, STORE  # noqa: E402
from test_routing_report import NOW, OPUS_HIGH, SONNET, Fixture, cost  # noqa: E402
from verifyrig import findings, jsonschema_lite, profiles, routing, routing_propose as rp, routing_report as rr  # noqa: E402
from verifyrig.decisions import StoreError  # noqa: E402

H1 = "1" * 64
H2 = "2" * 64


class ProposeFixture(Fixture):
    def vchange(
        self,
        cid: str,
        days_ago: float,
        rounds: Sequence[Tuple[Any, ...]] = (),
        merged_days_ago: Optional[float] = None,
        detection: str = "active",
        escapes: int = 0,
        tier: Optional[str] = "standard",
        areas: Sequence[str] = ("src",),
        model: str = "sonnet",
        effort: str = "medium",
        task_class: str = "bugfix",
        role: str = "execution",
        harness_sha256: Optional[str] = H1,
        verifier: Tuple[str, str] = ("opus", "high"),
    ) -> None:
        cid = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16]
        assign_fields: Dict[str, Any] = dict(
            change_id=cid,
            role=role,
            task_class=task_class,
            area=list(areas),
            brief_sha256="b" * 64,
            base_sha=None,
            assigned={"model": model, "effort": effort},
            harness="claude-code",
            exploration=False,
        )
        if harness_sha256 is not None:
            assign_fields["harness_sha256"] = harness_sha256
        self.put(routing._base("assign", **assign_fields), days_ago)
        last_patch = None
        vdir = self.root / ".verifyrig" / "verdicts"
        vdir.mkdir(parents=True, exist_ok=True)
        for number, spec in enumerate(rounds, start=1):
            confirmed, author, cst = spec[:3]
            reviewed = spec[3] if len(spec) > 3 else True
            self.n += 1
            patch = f"{self.n:040x}"
            last_patch = patch
            raw = json.dumps(
                {"required_tier": tier, "verifier": {"model": verifier[0], "effort": verifier[1]}}
            ).encode("utf-8")
            if tier is not None:
                (vdir / f"{patch}.json").write_bytes(raw)
            self.put(
                routing._base(
                    "round",
                    change_id=cid,
                    round=number,
                    patch_id=patch,
                    verdict_sha256=hashlib.sha256(raw).hexdigest(),
                    verdict="PASS",
                    author={"model": author[0], "effort": author[1]},
                    attested_by="vr",
                    confirmed=confirmed,
                    plausible=0,
                    cost=cst,
                    reviewed=reviewed,
                ),
                days_ago - 0.1 * number,
            )
        if merged_days_ago is not None:
            self.put(
                routing._base(
                    "merge",
                    change_id=cid,
                    patch_id=last_patch or "f" * 40,
                    merged_sha="d" * 40,
                    escape_detection=detection,
                ),
                merged_days_ago,
            )
        for i in range(escapes):
            self.put(routing._base("escape", change_id=cid, source="audit", ref=f"r{i}"), 0.5)

    def propose(self, **kw: Any) -> Dict[str, Any]:
        kw.setdefault("window_days", 365)
        return rp.build_proposals(self.root, NOW, **kw)


class BetaProbabilityTests(unittest.TestCase):
    def test_midpoint_logspace_stability_and_analytic_checks(self) -> None:
        # Symmetry at equal parameters, including endpoint-divergent a, b < 1.
        for a, b in ((1.0, 1.0), (5.0, 3.0), (0.5, 0.5), (0.3, 0.7)):
            p = rr.beta_prob_greater(a, b, a, b)
            self.assertAlmostEqual(p, 0.5, delta=0.015, msg=(a, b))

        # Complementarity P(X > Y) + P(Y > X) = 1.0
        for (a1, b1), (a2, b2) in (((2.0, 5.0), (4.0, 3.0)), ((0.6, 1.8), (1.4, 0.9))):
            p1 = rr.beta_prob_greater(a1, b1, a2, b2)
            p2 = rr.beta_prob_greater(a2, b2, a1, b1)
            self.assertAlmostEqual(p1 + p2, 1.0, delta=0.01)

        # Analytic Beta(2, 1) > Beta(1, 1) = integral_0^1 (2x) * x dx = 2/3
        self.assertAlmostEqual(rr.beta_prob_greater(2.0, 1.0, 1.0, 1.0), 2.0 / 3.0, delta=0.002)
        # Analytic Beta(1, 2) > Beta(2, 1) = 1/6
        self.assertAlmostEqual(rr.beta_prob_greater(1.0, 2.0, 2.0, 1.0), 1.0 / 6.0, delta=0.002)


class RaiseRuleAndBoundaryTests(ProposeFixture):
    def test_confirmed_rate_worse_than_loo_parent_proposes_raise(self) -> None:
        # Healthy sibling area keeps LOO parent CONFIRMED rate low (1/20 = 5%).
        for i in range(20):
            self.vchange(
                f"ok{i}", 20, rounds=[(1 if i == 0 else 0, SONNET, cost(1.0))],
                merged_days_ago=10, areas=("docs",),
            )
        # Failing target area has 12/20 CONFIRMED (60%) -> P(cell > parent) >= 0.9.
        for i in range(20):
            self.vchange(
                f"bad{i}", 20, rounds=[(1 if i < 12 else 0, SONNET, cost(1.0))],
                merged_days_ago=10, areas=("payments",),
            )
        doc = self.propose()
        self.assertEqual(doc["action"], "PROPOSE")
        self.assertEqual(len(doc["proposals"]), 1)
        prop = doc["proposals"][0]
        self.assertEqual(prop["direction"], "raise")
        self.assertEqual(prop["when"], {"role": "execution", "task_class": "bugfix", "area": "payments"})
        self.assertEqual(prop["current"], {"model": "sonnet", "effort": "medium"})
        self.assertEqual(prop["proposed"], {"model": "sonnet", "effort": "high"})
        self.assertIn("confirmed_rate_worse", prop["rules_triggered"])
        self.assertGreaterEqual(prop["evidence"]["confirmed_rate"]["prob_worse"], 0.90)
        self.assertEqual(prop["decision_draft"]["scope"], [".verifyrig/profile.yaml"])
        self.assertTrue(prop["decision_draft"]["expires_at"].endswith("Z"))
        self.assertEqual(jsonschema_lite.validate(doc, findings.load_schema(rp.SCHEMA_FILE)), [])

    def test_mature_escape_rate_worse_proposes_raise(self) -> None:
        for i in range(20):
            self.vchange(
                f"eok{i}", 45, rounds=[(0, SONNET, cost(1.0))],
                merged_days_ago=40, detection="active", escapes=0, areas=("cli",),
            )
        for i in range(20):
            self.vchange(
                f"ebad{i}", 45, rounds=[(0, SONNET, cost(1.0))],
                merged_days_ago=40, detection="active", escapes=(1 if i < 10 else 0), areas=("auth",),
            )
        doc = self.propose()
        self.assertEqual(doc["action"], "PROPOSE")
        self.assertEqual([p["when"]["area"] for p in doc["proposals"]], ["auth"])
        self.assertIn("escape_rate_worse", doc["proposals"][0]["rules_triggered"])

    def test_high_rework_proposes_raise_and_healthy_stays_keep_base(self) -> None:
        for i in range(20):
            self.vchange(
                f"rw{i}", 20, rounds=[(0, SONNET, cost(0.5)), (0, SONNET, cost(0.5))],
                merged_days_ago=10, areas=("core",),
            )
        doc = self.propose()
        self.assertEqual(doc["action"], "PROPOSE")
        self.assertIn("rework_high", doc["proposals"][0]["rules_triggered"])
        self.assertEqual(doc["proposals"][0]["evidence"]["rework"]["mean"], 1.0)

        # Clean fresh fixture with 0 rework, 0 confirmed, 0 escapes -> KEEP_BASE.
        fresh = ProposeFixture()
        fresh.setUp()
        try:
            for i in range(20):
                fresh.vchange(f"h{i}", 20, rounds=[(0, SONNET, cost(0.5))], merged_days_ago=10, areas=("core",))
            res = fresh.propose()
            self.assertEqual(res["action"], "KEEP_BASE")
            self.assertEqual(res["proposals"], [])
        finally:
            shutil_rm = getattr(fresh, "doCleanups", None)
            if shutil_rm:
                shutil_rm()

    def test_top_effort_raise_steps_model_and_keeps_effort_unchanged(self) -> None:
        kit = profiles.load_kit_default("claude-code")
        self.assertEqual(rp.next_raise_step(kit, "sonnet", "medium"), ("sonnet", "high"))
        self.assertEqual(rp.next_raise_step(kit, "sonnet", "high"), ("sonnet", "max"))
        self.assertEqual(rp.next_raise_step(kit, "sonnet", "max"), ("opus", "max"))
        self.assertIsNone(rp.next_raise_step(kit, "opus", "max"))

        agy = profiles.load_kit_default("antigravity")
        self.assertEqual(rp.next_raise_step(agy, "gemini-4-neon", "medium"), ("gemini-4-neon", "high"))
        self.assertEqual(rp.next_raise_step(agy, "gemini-4-neon", "high"), ("gemini-4-neon", "xhigh"))
        self.assertIsNone(rp.next_raise_step(agy, "gemini-4-neon", "xhigh"))
        self.assertEqual(rp.next_raise_step(agy, "gemini-4-carbon", "high"), ("gemini-4-neon", "high"))
        self.assertEqual(rp.next_raise_step(agy, "gemini-4-neon-medium", "medium"), ("gemini-4-neon", "high"))

        for i in range(20):
            self.vchange(
                f"tope{i}", 20,
                rounds=[(0, ("sonnet", "max"), cost(1.0)), (0, ("sonnet", "max"), cost(1.0))],
                model="sonnet", effort="max", areas=("engine",),
            )
        doc = self.propose()
        self.assertEqual(doc["action"], "PROPOSE")
        self.assertEqual(doc["proposals"][0]["current"], {"model": "sonnet", "effort": "max"})
        self.assertEqual(doc["proposals"][0]["proposed"], {"model": "opus", "effort": "max"})

        # At overall ceiling (opus/max), cannot raise -> KEEP_BASE and skipped as already_top_or_unordered.
        ceil_fix = ProposeFixture()
        ceil_fix.setUp()
        try:
            for i in range(20):
                ceil_fix.vchange(
                    f"topc{i}", 20, rounds=[(0, ("opus", "max"), cost(1.0)), (0, ("opus", "max"), cost(1.0))],
                    model="opus", effort="max", areas=("engine",),
                )
            res = ceil_fix.propose()
            self.assertEqual(res["action"], "KEEP_BASE")
            self.assertEqual(res["proposals"], [])
            self.assertEqual(res["skipped"][0]["reason"], "already_top_or_unordered")
        finally:
            ceil_fix.doCleanups()


class SafetyAndConfoundingGuardTests(ProposeFixture):
    def test_confounded_and_mixed_windows_are_hard_excluded_as_no_entry(self) -> None:
        for idx, revs in enumerate((
            (H1, H2),        # changed within window
            (H1, None),      # mixed legacy + new (unknown_mixed)
            (None, None),    # all legacy missing digest (unknown)
        )):
            fix = ProposeFixture()
            fix.setUp()
            try:
                for i in range(25):
                    rev = revs[0] if i < 20 else revs[1]
                    fix.vchange(
                        f"cf{idx}_{i}", 20,
                        rounds=[(1, SONNET, cost(1.0)), (1, SONNET, cost(1.0))],
                        harness_sha256=rev, areas=("payments",),
                    )
                doc = fix.propose()
                self.assertEqual(doc["action"], "NO_ENTRY", revs)
                self.assertEqual(doc["proposals"], [], revs)
            finally:
                fix.doCleanups()

    def test_ng1_never_proposes_lowering_or_verifier_or_mixed_verifier_cells(self) -> None:
        kit = profiles.load_kit_default("claude-code")
        self.assertIsNotNone(rp.validate_proposal_safety(kit, "verifier", ("sonnet", "medium"), ("opus", "high")))
        self.assertIsNotNone(rp.validate_proposal_safety(kit, "execution", ("sonnet", "medium"), ("sonnet", "low")))
        self.assertIsNotNone(rp.validate_proposal_safety(kit, "execution", ("sonnet", "high"), ("opus", "low")))
        self.assertIsNone(rp.validate_proposal_safety(kit, "execution", ("sonnet", "max"), ("opus", "max")))
        ag_kit = profiles.load_kit_default("antigravity")
        err_noop = rp.validate_proposal_safety(ag_kit, "execution", ("gemini-4-neon-medium", "medium"), ("gemini-4-neon", "medium"))
        self.assertIsNotNone(err_noop)
        self.assertIn("equals current", err_noop or "")

        # Even huge cost difference ($10 -> $0.01) across cells NEVER emits a lower proposal.
        for i in range(25):
            self.vchange(f"hi{i}", 20, rounds=[(0, OPUS_HIGH, cost(10.0))], model="opus", effort="high", areas=("a",))
            self.vchange(f"lo{i}", 20, rounds=[(0, SONNET, cost(0.01))], model="sonnet", effort="medium", areas=("b",))
        doc = self.propose()
        self.assertEqual(doc["action"], "KEEP_BASE")
        self.assertEqual(doc["proposals"], [])

        # Mixed verifier strength in the same cell is excluded fail-closed.
        mix = ProposeFixture()
        mix.setUp()
        try:
            for i in range(20):
                mix.vchange(
                    f"mv{i}", 20, rounds=[(1, SONNET, cost(1.0)), (1, SONNET, cost(1.0))],
                    verifier=("opus", "high") if i < 10 else ("haiku", "low"),
                    areas=("sec",),
                )
            res = mix.propose()
            self.assertEqual(res["action"], "KEEP_BASE")
            self.assertEqual(res["proposals"], [])
            self.assertTrue(any(s["reason"] == "verifier_mixed" for s in res["skipped"]))
        finally:
            mix.doCleanups()

    def test_insufficient_sample_and_unordered_generic_fail_closed(self) -> None:
        for i in range(19):
            self.vchange(
                f"n19_{i}", 20, rounds=[(1, SONNET, cost(1.0)), (1, SONNET, cost(1.0))],
                areas=("small",),
            )
        doc = self.propose()
        self.assertEqual(doc["action"], "KEEP_BASE")
        self.assertEqual(doc["proposals"], [])
        self.assertEqual(doc["skipped"][0]["reason"], "insufficient")

        # Generic profile uses single-element model_order -> unordered/ceiling -> no proposal.
        (self.root / ".verifyrig" / "profile.yaml").write_bytes((KIT_ROOT / "profiles" / "generic.yaml").read_bytes())
        self.vchange("n20", 20, rounds=[(1, SONNET, cost(1.0)), (1, SONNET, cost(1.0))], areas=("small",))
        doc_gen = self.propose()
        self.assertEqual(doc_gen["action"], "KEEP_BASE")
        self.assertEqual(doc_gen["proposals"], [])
        self.assertEqual(doc_gen["skipped"][0]["reason"], "already_top_or_unordered")

    def test_d16_override_expiry_uses_eval_now_not_wall_clock(self) -> None:
        from datetime import timedelta
        from verifyrig import decisions

        kit = profiles.load_kit_default("claude-code")
        base_text = (KIT_ROOT / "profiles" / "claude-code.yaml").read_text(encoding="utf-8")
        lines = []
        for ln in base_text.splitlines():
            if ln.startswith("model_order:"):
                lines.append("model_order: haiku < sonnet < opus < opus-next")
            else:
                lines.append(ln)
            if ln.startswith("verifier_strength:"):
                lines.append("  opus-next: {max: high}")
        override_text = "\n".join(lines) + "\n"
        digest = profiles.strength_override_digest(profiles.parse(override_text))
        real_now = decisions.utc_now()
        exp_ts = decisions.fmt_ts(real_now + timedelta(days=30))
        draft = {
            "statement": f"Approve opus-next strength_sha256:{digest}",
            "scope": [".verifyrig/profile.yaml"],
            "source": {"kind": "human-cli", "ref": "test", "utterance": "approve temporary override"},
            "expires_at": exp_ts,
        }
        rec, _ = decisions.make_record(draft, real_now)
        dec_id = decisions.append_record(self.root, rec)["id"]
        (self.root / ".verifyrig" / "profile.yaml").write_text(
            override_text + f"verifier_strength_decision: {dec_id}\n",
            encoding="utf-8",
        )
        # Build fixture where opus/max is struggling (20/20 rework) so active override proposes opus-next/max.
        for i in range(20):
            self.vchange(
                f"ov{i}",
                10,
                rounds=[(0, ("opus", "max"), cost(1.0)), (0, ("opus", "max"), cost(1.0))],
                model="opus",
                effort="max",
                areas=("engine",),
            )
        # Re-anchor timestamps near real_now so both before_exp and after_exp are inside window_days=365.
        before_exp = real_now + timedelta(days=1)
        after_exp = real_now + timedelta(days=60)
        doc_active = rp.build_proposals(self.root, before_exp, window_days=365)
        self.assertEqual(doc_active["action"], "PROPOSE")
        self.assertEqual(doc_active["proposals"][0]["proposed"], {"model": "opus-next", "effort": "max"})

        doc_expired = rp.build_proposals(self.root, after_exp, window_days=365)
        self.assertEqual(doc_expired["action"], "KEEP_BASE")
        self.assertEqual(doc_expired["proposals"], [])
        self.assertEqual(doc_expired["skipped"][0]["reason"], "already_top_or_unordered")
        # Confirm wall clock would have treated it as active (so the test truly catches missing now=now).
        self.assertTrue(profiles.has_approved_override(profiles.load(self.root), kit, self.root, now=before_exp))
        self.assertFalse(profiles.has_approved_override(profiles.load(self.root), kit, self.root, now=after_exp))


class ProposeCliAndNonDestructiveTests(RoutingCase):
    def propose(self, *args: str) -> Any:
        return self.vr("routing", "propose", *args)

    @staticmethod
    def _tree_bytes(root: Path) -> Dict[str, bytes]:
        out: Dict[str, bytes] = {}
        for p in sorted(root.rglob("*")):
            if ".git" in p.parts or not p.is_file():
                continue
            out[p.relative_to(root).as_posix()] = p.read_bytes()
        return out

    def test_empty_and_broken_store_exits(self) -> None:
        proc = self.propose()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn("NO_ENTRY", proc.stdout.decode("utf-8"))
        doc = json.loads(self.propose("--json").stdout)
        self.assertEqual(doc["action"], "NO_ENTRY")
        self.assertEqual(doc["proposals"], [])

        self.assertEqual(self.assign().returncode, 0)
        self.assertEqual(self.record().returncode, 0)
        path = self.repo / STORE
        first, *rest = path.read_bytes().split(b"\n")
        path.write_bytes(first.replace(b'"role":"execution"', b'"role":"reasoning"') + b"\n" + b"\n".join(rest))
        for args in ((), ("--json",)):
            broken = self.propose(*args)
            self.assertEqual(broken.returncode, 2, self.out_text(broken))
            self.assertEqual(broken.stdout, b"")
            self.assertIn("INCONCLUSIVE", broken.stderr.decode("utf-8"))

    def test_propose_is_completely_non_destructive_and_supports_out_flag(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        self.assertEqual(self.record().returncode, 0)
        before = self._tree_bytes(self.repo)
        kit_profile_before = (KIT_ROOT / "profiles" / "claude-code.yaml").read_bytes()

        p_md = self.propose()
        self.assertEqual(p_md.returncode, 0, self.out_text(p_md))
        p_js = self.propose("--json")
        self.assertEqual(p_js.returncode, 0, self.out_text(p_js))
        self.assertEqual(self._tree_bytes(self.repo), before)
        self.assertEqual((KIT_ROOT / "profiles" / "claude-code.yaml").read_bytes(), kit_profile_before)
        self.assertFalse((self.repo / ".verifyrig" / "routing").exists())

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "proposal.json"
            p_out = self.propose("--json", "--out", str(out_file))
            self.assertEqual(p_out.returncode, 0, self.out_text(p_out))
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["schema"], rp.PROPOSAL_SCHEMA)
        self.assertEqual(self._tree_bytes(self.repo), before)

    def test_cli_stdout_is_valid_utf8_when_pythonutf8_disabled(self) -> None:
        env = dict(self.env, PYTHONUTF8="0")
        env.pop("PYTHONIOENCODING", None)
        vr_py = str(KIT_ROOT / "scripts" / "vr.py")

        propose_proc = subprocess.run(
            [sys.executable, vr_py, "routing", "propose"],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
        )
        self.assertEqual(propose_proc.returncode, 0, self.out_text(propose_proc))
        self.assertIn("NO_ENTRY", propose_proc.stdout.decode("utf-8"))

        help_proc = subprocess.run(
            [sys.executable, vr_py, "patch-id", "--help"],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
        )
        self.assertEqual(help_proc.returncode, 0, self.out_text(help_proc))
        self.assertIn("--base", help_proc.stdout.decode("utf-8"))

    def test_propose_normalizes_verifier_suffix_and_keeps_true_effort_diff_mixed(self) -> None:
        fx = ProposeFixture()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        (fx.root / ".verifyrig" / "profile.yaml").write_bytes((KIT_ROOT / "profiles" / "antigravity.yaml").read_bytes())
        # Same verifier effort with suffixed vs bare slug must NOT be flagged verifier_mixed.
        for i in range(10):
            fx.vchange(f"s{i}", 25, rounds=[(0, ("gemini-4-neon", "medium"), cost(0.5))],
                       merged_days_ago=10, model="gemini-4-neon-medium", effort="medium",
                       verifier=("gemini-4-neon-high", "high"))
        for i in range(10):
            fx.vchange(f"b{i}", 25, rounds=[(0, ("gemini-4-neon", "medium"), cost(0.5))],
                       merged_days_ago=10, model="gemini-4-neon", effort="medium",
                       verifier=("gemini-4-neon", "high"))
        res = fx.propose()
        self.assertFalse(any(s["reason"] == "verifier_mixed" for s in res["skipped"]), res["skipped"])

        # True effort difference (high vs xhigh) must still be flagged verifier_mixed.
        fx.vchange("x0", 25, rounds=[(0, ("gemini-4-neon", "medium"), cost(0.5))],
                   merged_days_ago=10, model="gemini-4-neon", effort="medium",
                   verifier=("gemini-4-neon", "xhigh"))
        res2 = fx.propose()
        self.assertTrue(any(s["reason"] == "verifier_mixed" for s in res2["skipped"]), res2["skipped"])


if __name__ == "__main__":
    unittest.main()
