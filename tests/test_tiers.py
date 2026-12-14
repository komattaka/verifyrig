#!/usr/bin/env python3
"""S6 tiers and ladder: miniyaml, profile tiers, required_tier, cross_family, ladder, D8 checks."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_verdict as tv  # noqa: E402
from validate_kit import BLANKET_DELEGATION, validate_kit  # noqa: E402
from verifyrig import ladder, miniyaml, profiles, runner, verdict  # noqa: E402

PROFILE_NAMES = ("generic", "antigravity", "claude-code", "codex", "grok-build")


# --------------------------------------------------------------------------- miniyaml


class MiniYamlTests(unittest.TestCase):
    def test_supported_subset(self) -> None:
        doc = miniyaml.loads(
            "# comment\n"
            "harness: demo  # trailing\n"
            "n: 12\nf: 1.5\nflag: true\nnothing: null\n"
            "tiers:\n"
            "  light: {model: haiku, effort: low}\n"
            "  high: {model: 'o''x', effort: \"hi#gh\", nested: {a: 1}}\n"
            "roles:\n"
            "    reasoning:\n"
            "        tier: high\n"
            "        usage: \"a: b # not a comment\"\n"
            "    other: plain words here\n"
        )
        self.assertEqual(doc["harness"], "demo")
        self.assertEqual((doc["n"], doc["f"], doc["flag"], doc["nothing"]), (12, 1.5, True, None))
        self.assertEqual(doc["tiers"]["light"], {"model": "haiku", "effort": "low"})
        self.assertEqual(doc["tiers"]["high"], {"model": "o'x", "effort": "hi#gh", "nested": {"a": 1}})
        self.assertEqual(doc["roles"]["reasoning"], {"tier": "high", "usage": "a: b # not a comment"})
        self.assertEqual(doc["roles"]["other"], "plain words here")

    def test_everything_else_is_an_error(self) -> None:
        bad = {
            "block scalar": "notes: >\n  folded text\n",
            "literal scalar": "notes: |\n  text\n",
            "sequence": "a:\n  - x\n  - y\n",
            "flow sequence": "a: [x, y]\n",
            "anchor": "a: &x 1\n",
            "alias": "a: *x\n",
            "tag": "a: !!str 1\n",
            "tab indent": "a:\n\tb: 1\n",
            "duplicate key": "a: 1\na: 2\n",
            "duplicate flow key": "a: {x: 1, x: 2}\n",
            "empty value": "a:\nb: 1\n",
            "document marker": "---\na: 1\n",
            "unterminated flow": "a: {x: 1\n",
            "trailing after flow": "a: {x: 1} extra\n",
            "unterminated quote": 'a: "x\n',
            "bad dedent": "a:\n    b: 1\n  c: 2\n",
            "multi-line scalar": "a: text\n  more\n",
            "colon in plain": "a: b: c\n",
            "not a mapping": "just words\n",
            "empty": "# only a comment\n",
        }
        for name, text in bad.items():
            with self.assertRaises(miniyaml.MiniYamlError, msg=name):
                miniyaml.loads(text)

    def test_every_shipped_profile_parses_and_validates(self) -> None:
        for name in PROFILE_NAMES:
            text = (KIT_ROOT / "profiles" / f"{name}.yaml").read_text(encoding="utf-8")
            profile = profiles.parse(text)
            self.assertEqual(profile.harness, name)
            self.assertEqual(list(profile.tiers), ["light", "standard", "high"], name)
            self.assertEqual(miniyaml.loads(text)["orchestration"], "native", name)
            self.assertIn("replay_execution", miniyaml.loads(text), name)
        files = sorted(p.stem for p in (KIT_ROOT / "profiles").glob("*.yaml"))
        self.assertEqual(files, sorted(PROFILE_NAMES))

    def test_shipped_cross_family_values(self) -> None:
        values = {n: profiles.parse((KIT_ROOT / "profiles" / f"{n}.yaml").read_text(encoding="utf-8")).cross_family
                  for n in PROFILE_NAMES}
        self.assertEqual(values, {"generic": False, "antigravity": False, "claude-code": False, "codex": False,
                                  "grok-build": True})

    def test_profile_validation_rejects_a_v04_profile_and_bad_tiers(self) -> None:
        good = (KIT_ROOT / "profiles" / "claude-code.yaml").read_text(encoding="utf-8")
        for name, text in {
            "old fast_scan role": good.replace("  researcher:", "  fast_scan:"),
            "v0.4 notes block": "harness: claude-code\nnotes: >\n  old\n",
            "missing tier": good.replace("  standard: {model: sonnet, effort: medium}\n", ""),
            "tier order": good.replace("  light: {model: haiku, effort: low}\n  standard: {model: sonnet, effort: medium}\n",
                                       "  standard: {model: sonnet, effort: medium}\n  light: {model: haiku, effort: low}\n"),
            "model missing": good.replace("{model: haiku, effort: low}", "{effort: low}"),
            "cross_family not bool": good.replace("cross_family: false", "cross_family: maybe"),
            "no orchestration": good.replace("orchestration: native\n", ""),
            "role tier unknown": good.replace("tier: high\n    preferred_family: claude-opus", "tier: max\n    preferred_family: claude-opus"),
        }.items():
            with self.assertRaises(profiles.ProfileError, msg=name):
                profiles.parse(text)


# --------------------------------------------------------------------------- required_tier


def _stats(paths: List[str], added: int = 1, deleted: int = 0) -> verdict.DiffStats:
    return verdict.DiffStats(len(paths), added, deleted, sorted(paths))


class RequiredTierTests(unittest.TestCase):
    def test_small_hub_and_high_risk(self) -> None:
        cfg = verdict.VerdictConfig(high_risk_paths=["src/auth/**", "**/secrets.py"])
        self.assertEqual(verdict.required_tier(_stats(["src/rate.py"], 3, 2), cfg), ("light", []))
        tier, reasons = verdict.required_tier(_stats(["package.json"]), cfg)
        self.assertEqual(tier, "standard")
        self.assertTrue(any("hub" in r for r in reasons))
        tier, reasons = verdict.required_tier(_stats(["src/a.py", "src/b.py"]), cfg)
        self.assertEqual(tier, "standard")
        self.assertIn("small.max_files", reasons[0])
        tier, reasons = verdict.required_tier(_stats(["src/a.py"], 30, 11), cfg)
        self.assertEqual((tier, len(reasons)), ("standard", 1))
        tier, reasons = verdict.required_tier(_stats(["src/auth/login.py", "package.json"]), cfg)
        self.assertEqual(tier, "high")
        self.assertIn("high_risk_paths", reasons[0])
        self.assertEqual(verdict.required_tier(_stats(["x/y/secrets.py"]), cfg)[0], "high")


# --------------------------------------------------------------------------- compute(): tiers, family, threat model


class ComputeRowTests(unittest.TestCase):
    def outcome(self, **kw: Any) -> verdict.Outcome:
        return verdict.compute(tv._doc(**kw), tv.GATES_SHA, lambda p, l: None)

    def test_verifier_below_the_required_tier_is_inconclusive(self) -> None:
        for required, verifier_tier, expect in (
            ("standard", "light", "INCONCLUSIVE"),
            ("high", "standard", "INCONCLUSIVE"),
            ("light", "light", "PASS"),
            ("standard", "standard", "PASS"),
            ("standard", "high", "PASS"),
        ):
            doc = tv._doc(required_tier=required)
            doc["verifier"]["tier"] = verifier_tier
            doc["author"]["tier"] = "light"
            out = verdict.compute(doc, tv.GATES_SHA, lambda p, l: None)
            self.assertEqual(out.verdict, expect, (required, verifier_tier, out.reasons))
            if expect != "PASS":
                self.assertTrue(any("below the required tier" in r for r in out.reasons))

    def test_cross_family_is_enforced(self) -> None:
        same = tv._doc(cross_family_required=True)
        same["verifier"]["model_family"] = same["author"]["model_family"]
        out = verdict.compute(same, tv.GATES_SHA, lambda p, l: None)
        self.assertEqual(out.verdict, "INCONCLUSIVE")
        self.assertTrue(any("cross_family" in r for r in out.reasons))
        unknown = tv._doc(cross_family_required=True)
        unknown["author"]["model_family"] = "unknown"
        self.assertEqual(verdict.compute(unknown, tv.GATES_SHA, lambda p, l: None).verdict, "INCONCLUSIVE")
        self.assertEqual(verdict.compute(tv._doc(cross_family_required=True), tv.GATES_SHA, lambda p, l: None).verdict, "PASS")
        same_ok = tv._doc(cross_family_required=False)
        same_ok["verifier"]["model_family"] = same_ok["author"]["model_family"]
        self.assertEqual(verdict.compute(same_ok, tv.GATES_SHA, lambda p, l: None).verdict, "PASS")

    def test_out_of_threat_model_findings_are_capped_at_plausible(self) -> None:
        item = tv._finding(status="CONFIRMED", line=1, in_threat_model=False)
        bound = tv._doc(findings=[item], threat_model_sha256="d" * 64)
        out = verdict.compute(bound, tv.GATES_SHA, lambda p, l: None)
        self.assertEqual(out.verdict, "PASS")
        self.assertEqual(out.findings[0]["final"], "PLAUSIBLE")
        self.assertIn("threat model", out.findings[0]["downgrade_reason"])
        unbound = tv._doc(findings=[item], threat_model_sha256=None)
        self.assertEqual(verdict.compute(unbound, tv.GATES_SHA, lambda p, l: None).verdict, "FAIL")
        inside = tv._doc(findings=[dict(item, in_threat_model=True)], threat_model_sha256="d" * 64)
        self.assertEqual(verdict.compute(inside, tv.GATES_SHA, lambda p, l: None).verdict, "FAIL")


# --------------------------------------------------------------------------- ladder


def _fail(cause: str, author_tier: str = "standard", created: str = "2026-12-04T00:00:00Z") -> Dict[str, Any]:
    return {"verdict": "FAIL", "created_at": created, "author": {"tier": author_tier},
            "findings": [{"final": "CONFIRMED", "root_cause": cause}], "verdict_reasons": []}


class LadderDeriveTests(unittest.TestCase):
    def test_rounds_steps_and_repeated_root_causes(self) -> None:
        self.assertEqual(ladder.derive([])["step"], "none")
        one = ladder.derive([_fail("a")])
        self.assertEqual((one["failed_rounds"], one["round"], one["step"]), (1, 2, "fresh_implementer"))
        different = ladder.derive([_fail("a"), _fail("b")])
        self.assertEqual((different["step"], different["repeated_root_causes"]), ("fresh_implementer", []))
        repeated = ladder.derive([_fail("a"), _fail("a")])
        self.assertEqual((repeated["step"], repeated["repeated_root_causes"]), ("raise_tier", ["a"]))
        stop = ladder.derive([_fail("a"), _fail("b"), _fail("c")])
        self.assertEqual((stop["failed_rounds"], stop["step"]), (3, "stop"))

    def test_d3_no_higher_tier_stops_at_round_two(self) -> None:
        top = ladder.derive([_fail("a", "high"), _fail("a", "high")])
        self.assertEqual((top["failed_rounds"], top["step"], top["implementer_at_top_tier"]), (2, "stop", True))
        not_repeated = ladder.derive([_fail("a", "high"), _fail("b", "high")])
        self.assertEqual(not_repeated["step"], "fresh_implementer")

    def test_a_pass_resets_and_inconclusive_is_not_a_failed_round(self) -> None:
        passed = {"verdict": "PASS", "created_at": "x"}
        inconclusive = {"verdict": "INCONCLUSIVE", "created_at": "x"}
        self.assertEqual(ladder.derive([_fail("a"), _fail("a"), passed])["failed_rounds"], 0)
        self.assertEqual(ladder.derive([_fail("a"), passed, _fail("b")])["failed_rounds"], 1)
        self.assertEqual(ladder.derive([_fail("a"), inconclusive, inconclusive])["failed_rounds"], 1)

    def test_layer1_failures_share_the_ladder(self) -> None:
        l1 = {"verdict": "FAIL", "created_at": "x", "author": {"tier": "standard"}, "findings": [],
              "verdict_reasons": ["Layer 1 full gate failed: python -m unittest"]}
        out = ladder.derive([l1, dict(l1)])
        self.assertEqual((out["step"], out["repeated_root_causes"]), ("raise_tier", ["layer1:python -m unittest"]))


class LadderRepoTests(tv.RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.git("checkout", "-q", "main")  # outputs are git-ignored, as the installer sets them up
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\n")
        self.commit("ignore outputs")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")

    def fail_round(self, n: int, cause: str = "neg-rounding", tier: str = "standard") -> Any:
        self.write("src/rate.py", f"def rate(x):\n    return round(x, {n})\n".encode())
        self.commit(f"round {n}")
        path = self.findings_file([tv._finding(status="CONFIRMED", line=1, root_cause=cause)], name=f"r{n}.json")
        return self.vr("verdict", "record", "--from", str(path), "--author-tool", "t", "--author-model", "m",
                       "--author-tier", tier, "--author-effort", "medium", "--verifier-effort", "medium", "--base", "main")

    def status(self) -> Dict[str, Any]:
        proc = self.vr("status", "--json", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        return json.loads(proc.stdout)

    def test_status_derives_round_and_reports_round_three_as_stop(self) -> None:
        self.assertEqual(self.status()["failed_rounds"], 0)
        for n in (1, 2):
            proc = self.fail_round(n)
            self.assertEqual(proc.returncode, 1, self.out_text(proc))
            self.assertEqual(self.verdict_doc()["round"], n)
        state = self.status()
        self.assertEqual((state["failed_rounds"], state["round"], state["ladder"]["step"]), (2, 3, "raise_tier"))
        self.assertEqual(state["repeated_root_causes"], ["neg-rounding"])
        self.assertEqual(self.fail_round(3).returncode, 1)
        state = self.status()
        self.assertEqual((state["failed_rounds"], state["ladder"]["step"]), (3, "stop"))
        short = self.vr("status", "--short", "--base", "main").stdout.decode()
        self.assertIn("STOP", short)
        self.assertIn("threat-model", short)
        self.assertEqual(self.verdict_doc()["round"], 3)

    def test_status_at_the_top_tier_stops_at_round_two(self) -> None:
        self.assertEqual(self.fail_round(1, tier="high").returncode, 1)
        self.assertEqual(self.fail_round(2, tier="high").returncode, 1)
        self.assertEqual(self.status()["ladder"]["step"], "stop")

    def test_a_pass_resets_the_rounds(self) -> None:
        self.assertEqual(self.fail_round(1).returncode, 1)
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 9)\n")
        self.commit("fix")
        self.gate()
        proc = self.record(self.findings_file())
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual(self.verdict_doc()["round"], 2)
        self.assertEqual(self.status()["failed_rounds"], 0)

    def test_history_is_per_branch(self) -> None:
        self.assertEqual(self.fail_round(1).returncode, 1)
        self.git("checkout", "-q", "-b", "other", "main")
        self.write("src/other.py", b"x = 2\n")
        self.commit("other change")
        self.assertEqual(self.status()["failed_rounds"], 0)


# --------------------------------------------------------------------------- profile in a repository


class ProfileRepoTests(tv.RepoCase):
    def install_profile(self, text: str) -> None:
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/profile.yaml", text.encode("utf-8"))
        self.git("add", "-A")
        if self.git("status", "--porcelain"):  # the base already carries the kit default claude-code profile
            self.commit("profile")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")

    def profile_text(self, name: str) -> str:
        return (KIT_ROOT / "profiles" / f"{name}.yaml").read_text(encoding="utf-8")

    def record_family(self, family: str) -> Any:
        path = self.findings_file()
        return self.vr("verdict", "record", "--from", str(path), "--author-tool", "t", "--author-model", "m",
                       "--author-tier", "standard", "--author-family", family, "--verifier-effort", "medium",
                       "--base", "main")

    def test_cross_family_profile_is_enforced_end_to_end(self) -> None:
        self.install_profile(self.profile_text("grok-build"))
        self.gate()
        same = self.record_family("fam-v")  # the fake verifier declares fam-v
        self.assertEqual(same.returncode, 2, self.out_text(same))
        doc = self.verdict_doc()
        self.assertTrue(doc["cross_family_required"])
        self.assertTrue(any("cross_family" in r for r in doc["verdict_reasons"]))
        other = self.record_family("fam-a")
        self.assertEqual(other.returncode, 0, self.out_text(other))
        self.assertEqual(self.check().returncode, 0)

    def test_editing_cross_family_makes_the_verdict_stale(self) -> None:
        self.install_profile(self.profile_text("claude-code"))
        self.gate()
        self.assertEqual(self.record_family("fam-a").returncode, 0)
        self.assertEqual(self.check().returncode, 0)
        (self.repo / ".verifyrig" / "profile.yaml").write_text(
            self.profile_text("claude-code").replace("cross_family: false", "cross_family: true"), encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2)
        self.assertIn("cross_family_required", self.out_text(chk))

    def test_an_invalid_profile_is_a_config_error_never_a_default(self) -> None:
        self.install_profile("harness: claude-code\nnotes: >\n  v0.4 profile\n")
        self.gate()
        proc = self.record_family("fam-a")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("profile", self.out_text(proc))
        self.assertEqual(self.check().returncode, 2)

    def test_launch_tiers_precedence_and_conflict(self) -> None:
        rcfg = runner.parse_runner({"tool": "t", "argv": ["x"], "extract": "raw"})
        legacy = runner.parse_runner({"tool": "t", "argv": ["x"], "extract": "raw",
                                      "tiers": {"high": {"model": "legacy", "effort": "low"}}})
        profile_path = self.repo / ".verifyrig" / "profile.yaml"
        installed = profile_path.read_bytes()
        profile_path.unlink()
        self.assertEqual(runner.launch_tiers(self.repo, legacy)["high"]["model"], "legacy")  # no profile installed
        profile_path.write_bytes(installed)
        self.install_profile(self.profile_text("claude-code"))
        tiers = runner.launch_tiers(self.repo, rcfg)
        self.assertEqual(tiers["high"], {"model": "opus", "effort": "high"})
        same = runner.parse_runner({"tool": "t", "argv": ["x"], "extract": "raw",
                                    "tiers": {"high": {"model": "opus", "effort": "high"}}})
        self.assertEqual(runner.launch_tiers(self.repo, same)["standard"]["model"], "sonnet")
        with self.assertRaises(verdict.ConfigError) as ctx:
            runner.launch_tiers(self.repo, legacy)
        self.assertIn("conflicts", ctx.exception.message)


# --------------------------------------------------------------------------- D8 and validator


class NativeOrchestrationTests(unittest.TestCase):
    def test_only_the_verifier_is_defined_and_no_blanket_delegation(self) -> None:
        for tool in ("claude-code", "codex", "grok-build", "antigravity"):
            names = sorted(p.stem for p in (KIT_ROOT / "adapters" / tool / "agents").glob("*"))
            self.assertEqual(names, ["verifyrig-verifier"], tool)
        self.assertIsNone(BLANKET_DELEGATION.search((KIT_ROOT / "AGENTS.md").read_text(encoding="utf-8")))
        self.assertIsNone(BLANKET_DELEGATION.search((KIT_ROOT / "profiles" / "codex.yaml").read_text(encoding="utf-8")))
        self.assertIsNotNone(BLANKET_DELEGATION.search("You must delegate every task to subagents."))
        self.assertLessEqual(len((KIT_ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()), 90)

    def test_validator_catches_profile_and_delegation_mutants(self) -> None:
        mutants = {
            "profile with a notes block": ("profiles/generic.yaml", lambda t: t.replace("orchestration: native\n", "notes: >\n  x\n")),
            "fast_scan role": ("profiles/claude-code.yaml", lambda t: t.replace("  researcher:", "  fast_scan:")),
            "missing tier": ("profiles/codex.yaml", lambda t: t.replace("  high: {model: gpt-6.2-astra, effort: high}\n", "")),
            "non-native orchestration": ("profiles/grok-build.yaml", lambda t: t.replace("orchestration: native", "orchestration: kit")),
            "blanket delegation in codex": ("profiles/codex.yaml", lambda t: t + "# You must delegate every task to subagents.\n"),
            "blanket delegation in AGENTS": ("AGENTS.md", lambda t: t + "\nAlways delegate all work to subagents.\n"),
        }
        for name, (rel, mutate) in mutants.items():
            with tempfile.TemporaryDirectory() as tmp:
                copy_root = Path(tmp) / "kit"
                shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__"))
                target = copy_root / rel
                target.write_text(mutate(target.read_text(encoding="utf-8")), encoding="utf-8")
                ok, errors = validate_kit(copy_root)
                self.assertFalse(ok, f"mutant survived: {name}")

    def test_ladder_principle_replaced_the_two_failure_stop(self) -> None:
        self.assertTrue((KIT_ROOT / "principles" / "escalation-ladder.md").is_file())
        self.assertFalse((KIT_ROOT / "principles" / "stop-after-two-failures.md").exists())
        self.assertTrue((KIT_ROOT / "principles" / "native-orchestrator-first.md").is_file())
        self.assertTrue((KIT_ROOT / "templates" / "brief.md").is_file())


if __name__ == "__main__":
    unittest.main()
