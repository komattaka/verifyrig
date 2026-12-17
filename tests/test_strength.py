#!/usr/bin/env python3
"""v0.7 §6: `vr verdict check` compares the verifier's actual model and effort, not only the tier labels."""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_verdict import RepoCase, _finding  # noqa: E402
from validate_kit import validate_kit  # noqa: E402
from verifyrig import decisions, findings, patchid, profiles, runner, verdict  # noqa: E402

PROFILE_NAMES = ("generic", "antigravity", "claude-code", "codex", "grok-build")


def _profile_text(name: str = "claude-code") -> str:
    return (KIT_ROOT / "profiles" / f"{name}.yaml").read_text(encoding="utf-8")


def _doc(required: str, verifier: Optional[Dict[str, Any]], author: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ver = {"tool": "v", "model": "sonnet", "model_family": "fam-v", "tier": "standard", "effort": "medium",
           "attested_by": "self"}
    ver.update(verifier or {})
    auth = {"tool": "a", "model": "sonnet", "model_family": "fam-a", "tier": "standard", "effort": "medium"}
    auth.update(author or {})
    return {"required_tier": required, "verifier": ver, "author": auth, "runner": None, "earlier_authors": []}


class StrengthCase(unittest.TestCase):
    """`strength_problems` on a plain directory holding only a profile (no git needed)."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-str-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.root = Path(self._tmp)

    def install(self, text: Optional[str]) -> None:
        if text is not None:
            path = self.root / ".verifyrig" / "profile.yaml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def problems(self, doc: Dict[str, Any], profile: Optional[str] = "default",
                 launched: Optional[Dict[str, Optional[str]]] = None) -> List[str]:
        self.install(_profile_text() if profile == "default" else profile)
        return verdict.strength_problems(self.root, doc, launched)


class StrengthRankTests(StrengthCase):
    def test_a_strong_enough_verifier_passes(self) -> None:
        for required, model, effort in (
            ("light", "haiku", "low"),
            ("standard", "sonnet", "medium"),
            ("standard", "opus", "medium"),
            ("high", "opus", "high"),
            ("high", "opus", "max"),
        ):
            with self.subTest((required, model, effort)):
                doc = _doc(required, {"model": model, "effort": effort}, {"model": "sonnet", "effort": "medium"})
                self.assertEqual(self.problems(doc), [])

    def test_the_label_passes_but_the_actual_model_is_too_weak(self) -> None:
        # tier label `standard` is what a lazy or careless caller writes; the model is the light one
        doc = _doc("standard", {"model": "haiku", "effort": "low", "tier": "standard"})
        out = self.problems(doc)
        self.assertEqual(len(out), 1, out)
        self.assertIn("haiku/low is strength light, below the required tier standard", out[0])
        outcome = verdict.compute(_doc_for_compute(doc), "b" * 64, lambda p, l: None, out)
        self.assertEqual(outcome.verdict, "INCONCLUSIVE")
        # and a standard model at a weak effort
        weak = _doc("high", {"model": "sonnet", "effort": "max", "tier": "high"})
        self.assertTrue(any("below the required tier high" in p for p in self.problems(weak)))

    def test_r4_at_high_the_verifier_may_not_be_below_the_author_on_effort(self) -> None:
        doc = _doc("high", {"model": "opus", "effort": "high"}, {"model": "opus", "effort": "max"})
        out = self.problems(doc)
        self.assertEqual(len(out), 1, out)
        self.assertIn("below the author opus/max", out[0])
        same = _doc("high", {"model": "opus", "effort": "max"}, {"model": "opus", "effort": "max"})
        self.assertEqual(self.problems(same), [])
        # model higher but effort lower is a mixed change: not at least the author
        mixed = _doc("high", {"model": "opus", "effort": "high"}, {"model": "sonnet", "effort": "max"})
        self.assertTrue(any("below the author sonnet/max" in p for p in self.problems(mixed)))

    def test_r4_is_not_extended_below_high(self) -> None:
        doc = _doc("standard", {"model": "sonnet", "effort": "medium"}, {"model": "opus", "effort": "max"})
        self.assertEqual(self.problems(doc), [])
        doc["author"].pop("effort")  # not even needed there
        self.assertEqual(self.problems(doc), [])

    def test_r4_needs_the_author_effort(self) -> None:
        doc = _doc("high", {"model": "opus", "effort": "high"}, {"model": "opus", "effort": None})
        out = self.problems(doc)
        self.assertTrue(any("author effort is missing" in p and "--author-effort" in p for p in out), out)

    def test_an_unknown_model_or_effort_is_never_a_pass(self) -> None:
        for model, effort in (("mystery", "high"), ("opus", "ultra"), ("sonnet", "xhigh")):
            with self.subTest((model, effort)):
                out = self.problems(_doc("light", {"model": model, "effort": effort}))
                self.assertEqual(len(out), 1, out)
                self.assertIn(f"{model}/{effort} is not in verifier_strength", out[0])
                self.assertIn("--verifier-effort", out[0])
                self.assertIn("kit-default mapping", out[0])

    def test_a_missing_effort_or_model_says_how_to_fix_it(self) -> None:
        out = self.problems(_doc("light", {"effort": None}))
        self.assertTrue(any("verifier effort is missing" in p and "--verifier-effort" in p for p in out), out)
        out = self.problems(_doc("light", {"model": None}))
        self.assertTrue(any("verifier model is missing" in p for p in out), out)
        out = self.problems(_doc("light", {"effort": "  "}))
        self.assertTrue(any("effort is missing" in p for p in out), out)

    def test_lookups_ignore_case_and_padding(self) -> None:
        self.assertEqual(self.problems(_doc("standard", {"model": " Sonnet ", "effort": "MEDIUM"})), [])

    def test_cross_family_verifiers_are_mapped(self) -> None:
        # a claude-code repository, an author on claude, a verifier on another family (R5)
        astra = _doc("high", {"model": "gpt-6.2-astra", "effort": "high", "model_family": "gpt"},
                     {"model": "opus", "effort": "high", "model_family": "claude"})
        self.assertEqual(self.problems(astra), [])
        luna = _doc("standard", {"model": "gpt-6-luna", "effort": "low", "model_family": "gpt"})
        self.assertTrue(any("gpt-6-luna/low is strength light" in p for p in self.problems(luna)))
        gemini = _doc("high", {"model": "gemini-4-neon-high", "effort": "high", "model_family": "gemini"},
                      {"model": "opus", "effort": "high", "model_family": "claude"})
        self.assertEqual(self.problems(gemini), [])
        # the same family cannot be ordered across models the profile does not order together
        unordered = _doc("high", {"model": "gpt-6.2-astra", "effort": "high", "model_family": "claude"},
                         {"model": "opus", "effort": "high", "model_family": "claude"})
        self.assertTrue(any("cannot order author" in p for p in self.problems(unordered)))
        # an author the map does not know cannot be compared either
        odd = _doc("high", {"model": "gpt-6.2-astra", "effort": "high", "model_family": "gpt"},
                   {"model": "mystery", "effort": "high", "model_family": "claude"})
        self.assertTrue(any("author mystery/high is not in verifier_strength" in p for p in self.problems(odd)))

    def test_a_launched_verifiers_family_is_the_runner_declared_one(self) -> None:
        doc = _doc("high", {"model": "gpt-6.2-astra", "effort": "high", "model_family": "claude", "attested_by": "vr"},
                   {"model": "opus", "effort": "high", "model_family": "claude"})
        doc["runner"] = {"model_family": "gpt", "tool": "claude-code"}  # D15: the runner config, not the verifier's claim
        self.assertEqual(self.problems(doc, launched={"model": "gpt-6.2-astra", "effort": "high"}), [])

    def test_r4_compares_with_the_strongest_author_of_any_round(self) -> None:
        earlier = [{"model": "opus", "effort": "max", "model_family": "claude"}]
        doc = _doc("high", {"model": "opus", "effort": "high"}, {"model": "sonnet", "effort": "medium"})
        doc["earlier_authors"] = earlier
        out = self.problems(doc)
        self.assertEqual(len(out), 1, out)
        self.assertIn("below the round 1 author opus/max", out[0])
        doc["verifier"]["effort"] = "max"
        self.assertEqual(self.problems(doc), [])
        # an earlier round whose author is unknown (or an unreadable verdict) is never skipped
        for unknown in ({"model": None, "effort": None, "model_family": None}, {"model": "opus", "effort": None, "model_family": "claude"}):
            doc["earlier_authors"] = [unknown]
            self.assertTrue(any("round 1 author" in p and "missing" in p for p in self.problems(doc)), unknown)
        # a verdict that does not record the earlier rounds at all cannot be trusted at high
        del doc["earlier_authors"]
        self.assertTrue(any("earlier rounds' authors are not recorded" in p for p in self.problems(doc)))
        # below high the earlier rounds do not matter
        low = _doc("standard", None)
        low["earlier_authors"] = [{"model": None, "effort": None, "model_family": None}]
        self.assertEqual(self.problems(low), [])

    def test_the_cross_family_branch_also_orders_the_efforts(self) -> None:
        weak = _doc("high", {"model": "gpt-6.2-astra", "effort": "high", "model_family": "gpt"},
                    {"model": "opus", "effort": "xhigh", "model_family": "claude"})
        out = self.problems(weak)
        self.assertEqual(len(out), 1, out)
        self.assertIn("verifier effort high is below the author effort xhigh", out[0])
        ok = _doc("high", {"model": "gpt-6.2-astra", "effort": "high", "model_family": "gpt"},
                  {"model": "opus", "effort": "medium", "model_family": "claude"})
        self.assertEqual(self.problems(ok), [])

    def test_the_profile_must_describe_the_tool_that_ran(self) -> None:
        doc = _doc("standard", {"attested_by": "vr"})
        doc["runner"] = {"tool": "codex", "model_family": "fam-v"}
        launched = {"model": "sonnet", "effort": "medium"}
        out = self.problems(doc, launched=launched)
        self.assertEqual(len(out), 1, out)
        self.assertIn("harness 'claude-code' but the verifier was launched by runner tool 'codex'", out[0])
        doc["runner"]["tool"] = "claude-code"
        self.assertEqual(self.problems(doc, launched=launched), [])

    def test_an_attested_verifier_is_judged_by_what_vs_launched_not_by_its_claim(self) -> None:
        doc = _doc("high", {"model": "opus", "effort": "max", "attested_by": "vr"}, {"model": "sonnet", "effort": "medium"})
        doc["runner"] = {"tool": "claude-code", "model_family": "fam-v"}
        out = self.problems(doc, launched={"model": None, "effort": None})
        self.assertTrue(any("verifier model is missing or was not passed" in p and "{effort}" in p for p in out), out)
        out = self.problems(doc, launched={"model": "opus", "effort": None})
        self.assertTrue(any("verifier effort is missing" in p and "runner argv" in p for p in out), out)
        self.assertEqual(self.problems(doc, launched={"model": "opus", "effort": "max"}), [])
        self.assertTrue(self.problems(doc))  # no attestation facts at all: nothing is known

    def test_no_installed_profile_is_inconclusive_not_a_pass(self) -> None:
        out = verdict.strength_problems(self.root, _doc("light", None))
        self.assertEqual(len(out), 1)
        self.assertIn("no installed profile", out[0])

    def test_a_harness_without_a_kit_default_cannot_define_its_own_map(self) -> None:
        for harness in ("homegrown", "../claude-code"):
            with self.subTest(harness):
                text = _profile_text().replace("harness: claude-code", f"harness: {harness}")
                out = self.problems(_doc("light", None), text)
                self.assertEqual(len(out), 1, out)
                self.assertIn("verifier strength cannot be checked", out[0])

    def test_antigravity_xhigh_models_and_r4_ordering(self) -> None:
        agy = _profile_text("antigravity")
        # Bare base models: gemini-4-neon/xhigh passes high against gemini-4-neon/xhigh and earlier gemini-4-neon/high
        ok = _doc(
            "high",
            {"model": "gemini-4-neon", "effort": "xhigh", "model_family": "gemini"},
            {"model": "gemini-4-neon", "effort": "xhigh", "model_family": "gemini"},
        )
        ok["earlier_authors"] = [{"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"}]
        self.assertEqual(self.problems(ok, agy), [])

        # Legacy suffixed slugs still map cleanly when the suffix matches effort
        legacy_ok = _doc(
            "high",
            {"model": "gemini-4-neon-xhigh", "effort": "xhigh", "model_family": "gemini"},
            {"model": "gemini-4-neon-high", "effort": "high", "model_family": "gemini"},
        )
        self.assertEqual(self.problems(legacy_ok, agy), [])

        # Conflicting suffixed pairs (e.g. -medium at effort high, -xhigh at effort high) fail closed
        for bad_model, bad_effort in (("gemini-4-neon-medium", "high"), ("gemini-4-neon-xhigh", "high")):
            bad_doc = _doc("high", {"model": bad_model, "effort": bad_effort, "model_family": "gemini"})
            out = self.problems(bad_doc, agy)
            self.assertEqual(len(out), 1, out)
            self.assertIn(f"{bad_model}/{bad_effort} is not in verifier_strength", out[0])

        # Unsupported effort combinations fail closed (no gemini-4-carbon/xhigh or gemini-4-neon/max)
        for bad_model, bad_effort in (("gemini-4-carbon", "xhigh"), ("gemini-4-neon", "max")):
            bad_doc = _doc("high", {"model": bad_model, "effort": bad_effort, "model_family": "gemini"})
            out = self.problems(bad_doc, agy)
            self.assertEqual(len(out), 1, out)
            self.assertIn(f"{bad_model}/{bad_effort} is not in verifier_strength", out[0])

        # gemini-4-neon/high is below gemini-4-neon/xhigh and legacy gemini-4-neon-xhigh/xhigh under R4
        for author_model in ("gemini-4-neon", "gemini-4-neon-xhigh"):
            weaker_verifier = _doc(
                "high",
                {"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"},
                {"model": author_model, "effort": "xhigh", "model_family": "gemini"},
            )
            out = self.problems(weaker_verifier, agy)
            self.assertEqual(len(out), 1, out)
            self.assertIn(f"below the author {author_model}/xhigh", out[0])

        # gemini-4-hydrogen/xhigh is mapped at `light` and refused at `standard`; gemini-4-carbon/high meets `high`
        light_only = _doc("standard", {"model": "gemini-4-hydrogen", "effort": "xhigh", "model_family": "gemini"})
        out = self.problems(light_only, agy)
        self.assertEqual(len(out), 1, out)
        self.assertIn("gemini-4-hydrogen/xhigh is strength light, below the required tier standard", out[0])
        carbon_ok = _doc(
            "high",
            {"model": "gemini-4-carbon", "effort": "high", "model_family": "gemini"},
            {"model": "gemini-4-carbon", "effort": "high", "model_family": "gemini"},
        )
        self.assertEqual(self.problems(carbon_ok, agy), [])

        # Cross-family under claude-code: bare gemini-4-neon/xhigh and legacy gemini-4-neon-xhigh/xhigh pass against opus/xhigh
        for gem_model in ("gemini-4-neon", "gemini-4-neon-xhigh"):
            cross_ok = _doc(
                "high",
                {"model": gem_model, "effort": "xhigh", "model_family": "gemini"},
                {"model": "opus", "effort": "xhigh", "model_family": "claude"},
            )
            self.assertEqual(self.problems(cross_ok), [])
        cross_weak = _doc(
            "high",
            {"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"},
            {"model": "opus", "effort": "xhigh", "model_family": "claude"},
        )
        cross_out = self.problems(cross_weak)
        self.assertEqual(len(cross_out), 1, cross_out)
        self.assertIn("verifier effort high is below the author effort xhigh", cross_out[0])


def _doc_for_compute(doc: Dict[str, Any]) -> Dict[str, Any]:
    """A full document for ``verdict.compute`` (everything else clean) carrying this verifier and author."""
    import test_verdict as tv

    full = tv._doc(required_tier=doc["required_tier"])
    full["verifier"].update(doc["verifier"])
    full["verifier"].update(context="unattested", isolation="none", attested_by="self")
    full["author"].update(doc["author"])
    full["author"]["tier"] = "light"
    return full


class KitDefaultIntegrityTests(StrengthCase):
    """The installed copy of the kit default lives in the repository: it must be the one the core ships."""

    def kit_copy(self, name: str, text: str) -> Path:
        kit = self.root / "kit"
        shutil.copytree(KIT_ROOT / "profiles", kit / "profiles", dirs_exist_ok=True)
        (kit / "profiles" / f"{name}.yaml").write_text(text, encoding="utf-8")
        return kit

    def test_an_edited_kit_default_with_a_matching_repository_profile_is_refused(self) -> None:
        # the attack: raise a rank in .verifyrig/profiles/ and mirror it in .verifyrig/profile.yaml
        inflated = _profile_text().replace("haiku: {low: light,", "haiku: {low: high,")
        kit = self.kit_copy("claude-code", inflated)
        doc = _doc("high", {"model": "haiku", "effort": "low"}, {"model": "haiku", "effort": "low"})
        with mock.patch.object(findings, "kit_dir", return_value=kit):
            out = self.problems(doc, inflated)
        self.assertEqual(len(out), 1, out)
        self.assertIn("differs from the one this core ships", out[0])
        self.assertIn("reinstall the kit", out[0])

    def test_an_unedited_or_crlf_copy_is_accepted(self) -> None:
        for text in (_profile_text(), _profile_text().replace("\n", "\r\n")):
            kit = self.kit_copy("claude-code", "")
            (kit / "profiles" / "claude-code.yaml").write_bytes(text.encode("utf-8"))
            with mock.patch.object(findings, "kit_dir", return_value=kit):
                self.assertEqual(self.problems(_doc("standard", None)), [])

    def test_a_harness_the_core_has_no_hash_for_is_refused(self) -> None:
        text = _profile_text().replace("harness: claude-code", "harness: homegrown")
        kit = self.kit_copy("homegrown", text)
        with mock.patch.object(findings, "kit_dir", return_value=kit):
            out = self.problems(_doc("light", None), text)
        self.assertIn("ships no hash", out[0])

    def test_validate_kit_flags_a_stale_or_missing_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            self.assertEqual(validate_kit(copy_root), (True, []))
            target = copy_root / "profiles" / "codex.yaml"
            target.write_text(target.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok)
            self.assertTrue(any("does not match profiles/codex.yaml" in e and '"codex": "' in e for e in errors), errors)
            table = copy_root / "scripts" / "verifyrig" / "profile_hashes.py"
            table.write_text(re.sub(r'^    "grok-build".*\n', "", table.read_text(encoding="utf-8"), flags=re.M), encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertTrue(any("does not match profiles/grok-build.yaml" in e for e in errors), errors)


class PassedPlaceholderTests(unittest.TestCase):
    def test_a_placeholder_counts_only_as_the_value_of_its_flag(self) -> None:
        for argv, expect in (
            (["t", "--model", "{model}", "--effort", "{effort}"], {"model", "effort"}),
            (["t", "--model={model}", "--effort={effort}"], {"model", "effort"}),
            (["t", "-m", "{model}", "-c", 'model_reasoning_effort="{effort}"'], {"model", "effort"}),
            (["t", "--note={model}", "--cwd", "{effort}"], set()),
            (["t", "echo", "{model}", "{effort}"], set()),
            (["t", "--model", "x", "--label", "{model}"], set()),
            (["t", "--model", "{model}", "--tag", "{effort}"], {"model"}),
            (["t", "--config", "other_key={effort}"], set()),
        ):
            with self.subTest(argv):
                self.assertEqual(runner.passed_placeholders(argv), expect)

    def test_the_shipped_adapters_pass_what_their_docs_say(self) -> None:
        expected = {"claude-code": {"model", "effort"}, "codex": {"model", "effort"},
                    "antigravity": {"model", "effort"}, "grok-build": set()}
        for tool, want in expected.items():
            cfg = json.loads((KIT_ROOT / "adapters" / tool / "runner.json").read_text(encoding="utf-8"))
            self.assertEqual(runner.passed_placeholders(cfg["argv"]), want, tool)


class RepositoryOverrideTests(StrengthCase):
    def with_override(self, strength_lines: str) -> str:
        text = _profile_text()
        return text.replace("verifier_strength:\n", "verifier_strength:\n" + strength_lines, 1)

    def test_raising_a_rank_is_refused(self) -> None:
        # haiku/low is `light` in the kit default; the repository would make it `high`
        text = _profile_text().replace("haiku: {low: light,", "haiku: {low: high,")
        out = self.problems(_doc("high", {"model": "haiku", "effort": "low"}, {"model": "haiku", "effort": "low"}), text)
        self.assertEqual(len(out), 1, out)
        self.assertIn("raises verifier_strength haiku/low to high (kit default: light)", out[0])
        self.assertIn("trace-eval Mode B", out[0])
        self.assertIn("decision", out[0])

    def test_adding_an_entry_is_refused(self) -> None:
        text = self.with_override("  homebrew-1: {high: high}\n")
        out = self.problems(_doc("light", None), text)
        self.assertEqual(len(out), 1, out)
        self.assertIn("adds verifier_strength homebrew-1/high: high (not in the kit default)", out[0])
        self.assertIn("trace-eval Mode B", out[0])
        # even an entry that lowers nothing and raises nothing, with a rank below the required tier
        text = self.with_override("  homebrew-1: {low: light}\n")
        self.assertIn("adds verifier_strength", self.problems(_doc("light", None), text)[0])

    def test_changing_the_orders_is_refused(self) -> None:
        text = _profile_text().replace("model_order: haiku < sonnet < opus", "model_order: opus < sonnet < haiku")
        out = self.problems(_doc("light", None), text)
        self.assertEqual(len(out), 1, out)
        self.assertIn("changes model_order", out[0])
        text = _profile_text().replace("effort_order: low < medium", "effort_order: medium < low")
        self.assertIn("changes effort_order", self.problems(_doc("light", None), text)[0])

    def test_lowering_a_rank_is_allowed_and_takes_effect(self) -> None:
        text = _profile_text().replace("opus: {low: standard, medium: standard, high: high,",
                                       "opus: {low: standard, medium: standard, high: standard,")
        # opus/high is now only `standard`: allowed as a lowering, and it no longer satisfies `high`
        out = self.problems(_doc("high", {"model": "opus", "effort": "high"}, {"model": "sonnet", "effort": "medium"}), text)
        self.assertEqual(len(out), 1, out)
        self.assertIn("opus/high is strength standard, below the required tier high", out[0])
        self.assertNotIn("trace-eval", out[0])
        # and at the tier it still meets, nothing is said
        self.assertEqual(self.problems(_doc("standard", {"model": "opus", "effort": "high"}), text), [])
        # a repository that restates the kit default exactly is no override at all
        self.assertEqual(self.problems(_doc("standard", None), _profile_text()), [])

    def test_a_repository_profile_without_the_strength_keys_inherits_the_kit_default(self) -> None:
        text = re.sub(r"\n# Verifier strength.*?\n\nroles:", "\n\nroles:", _profile_text(), flags=re.S)
        self.assertNotIn("verifier_strength", text)
        profiles.parse(text)  # still a valid profile (installed before v0.7)
        self.assertEqual(self.problems(_doc("standard", None), text), [])
        self.assertTrue(self.problems(_doc("standard", {"model": "haiku", "effort": "low"}), text))


class ProfileFileTests(unittest.TestCase):
    def test_every_kit_default_carries_the_strength_data_consistent_with_its_tiers(self) -> None:
        for name in PROFILE_NAMES:
            with self.subTest(name):
                kit = profiles.load_kit_default(name)
                self.assertEqual(kit.effort_order, ["low", "medium", "high", "xhigh", "max"])
                self.assertTrue(kit.model_order and kit.verifier_strength)
                table = profiles.effective_strength(None, kit)
                for tier, spec in kit.tiers.items():
                    rank = table[profiles.norm(spec["model"])][profiles.norm(spec["effort"])]
                    self.assertGreaterEqual(profiles.TIER_RANK[rank], profiles.TIER_RANK[tier], (name, tier))

    def test_the_kit_default_ranks_the_other_families_tier_models(self) -> None:
        for name in PROFILE_NAMES:
            kit = profiles.load_kit_default(name)
            table = profiles.effective_strength(None, kit)
            for other in ("claude-code", "codex", "antigravity"):
                for tier, spec in profiles.load_kit_default(other).tiers.items():
                    rank = table.get(profiles.norm(spec["model"]), {}).get(profiles.norm(spec["effort"]))
                    self.assertEqual(rank, tier, (name, other, tier))

    def test_structure_errors_are_reported(self) -> None:
        base = profiles.validate(__import__("verifyrig.miniyaml", fromlist=["loads"]).loads(_profile_text()))
        self.assertEqual(base, [])
        for old, new, needle in (
            ("model_order: haiku < sonnet < opus", "model_order: haiku < haiku", "model_order"),
            ("effort_order: low < medium < high < xhigh < max", "effort_order: low < < max", "effort_order"),
            ("opus: {low: standard,", "opus: {low: strong,", "must be one of"),
            ("opus: {low: standard,", "opus: {ultra: standard,", "not in effort_order"),
        ):
            with self.subTest(needle):
                with self.assertRaises(profiles.ProfileError) as ctx:
                    profiles.parse(_profile_text().replace(old, new, 1))
                self.assertIn(needle, ctx.exception.message)

    def test_validate_kit_requires_the_strength_data_in_every_kit_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            ok, errors = validate_kit(copy_root)
            self.assertTrue(ok, errors)
            target = copy_root / "profiles" / "codex.yaml"
            text = target.read_text(encoding="utf-8")
            # a tier model that the strength map ranks below its tier
            target.write_text(text.replace("gpt-6.2-astra: {low: standard, medium: standard, high: high,",
                                           "gpt-6.2-astra: {low: standard, medium: standard, high: standard,"), encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok)
            self.assertTrue(any("below high" in e for e in errors), errors)
            target.write_text(re.sub(r"^model_order:.*\n", "", text, flags=re.M), encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok)
            self.assertTrue(any("model_order is required" in e for e in errors), errors)


# --------------------------------------------------------------------------- end to end


class StrengthEndToEndTests(RepoCase):
    """`vr verdict record` and `vr verdict check` in a repository with the kit default profile installed."""

    def setUp(self) -> None:
        super().setUp()
        self.write("src/extra.py", b"y = 2\n")  # two files exceed verdict.small: required tier standard
        self.commit("second file")
        self.gate()

    def record_with(self, model: str, effort: Optional[str], tier: str = "standard") -> Any:
        doc = json.loads(self.findings_file(paths=["src/rate.py", "src/extra.py"]).read_text(encoding="utf-8"))
        doc["verifier"].update(model=model, tier=tier)
        path = self.out / "strength.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        extra = ["--verifier-effort", effort] if effort is not None else []
        return self.vr("verdict", "record", "--from", str(path), "--author-tool", "fake", "--author-model", "sonnet",
                       "--author-tier", "standard", "--author-effort", "medium", *extra, "--base", "main")

    def test_a_strong_enough_verifier_passes_and_records_the_effort(self) -> None:
        proc = self.record_with("sonnet", "medium")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        doc = self.verdict_doc()
        self.assertEqual(doc["required_tier"], "standard")
        self.assertEqual(doc["verifier"]["effort"], "medium")
        self.assertEqual(doc["author"]["effort"], "medium")
        self.assertEqual(self.check().returncode, 0)

    def test_the_label_passes_but_the_model_is_weaker(self) -> None:
        proc = self.record_with("haiku", "low", tier="standard")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("haiku/low is strength light, below the required tier standard", self.out_text(proc))
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))

    def test_a_missing_effort_is_inconclusive_with_the_fix(self) -> None:
        proc = self.record_with("sonnet", None)
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("--verifier-effort", self.out_text(proc))
        self.assertIsNone(self.verdict_doc()["verifier"]["effort"])

    def test_an_unknown_model_is_inconclusive(self) -> None:
        proc = self.record_with("mystery-9", "high")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("mystery-9/high is not in verifier_strength", self.out_text(proc))

    def test_an_old_verdict_without_effort_is_inconclusive_with_a_clear_reason(self) -> None:
        self.assertEqual(self.record_with("sonnet", "medium").returncode, 0)
        path = self.repo / ".verifyrig" / "verdicts" / f"{self.patch_id()}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        del doc["verifier"]["effort"]  # what a verdict recorded before v0.7 looks like
        del doc["author"]["effort"]
        path.write_text(json.dumps(doc), encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        text = self.out_text(chk)
        self.assertIn("verifier effort is missing", text)
        self.assertIn("re-run the review", text)

    def test_the_effort_flags_are_validated(self) -> None:
        proc = self.record_with("sonnet", "   ")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--verifier-effort must not be empty", self.out_text(proc))

    def test_a_repository_override_that_raises_a_rank_is_refused_end_to_end(self) -> None:
        self.assertEqual(self.record_with("sonnet", "medium").returncode, 0)
        profile = self.repo / ".verifyrig" / "profile.yaml"
        profile.write_text(profile.read_text(encoding="utf-8").replace("haiku: {low: light,", "haiku: {low: high,"),
                           encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("trace-eval Mode B", self.out_text(chk))
        # restating the kit default is no override
        profile.write_text(_profile_text(), encoding="utf-8")
        self.assertEqual(self.check().returncode, 0)
        # lowering is allowed, but it takes effect: sonnet/medium is now `light`, below the required standard
        profile.write_text(_profile_text().replace("sonnet: {low: light, medium: standard,",
                                                   "sonnet: {low: light, medium: light,"), encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("sonnet/medium is strength light, below the required tier standard", self.out_text(chk))
        self.assertNotIn("trace-eval", self.out_text(chk))

    def test_a_d16_approved_repository_override_passes_end_to_end(self) -> None:
        base = _profile_text().replace(
            "model_order: haiku < sonnet < opus",
            "model_order: haiku < sonnet < opus < opus-next",
        ).replace(
            "verifier_strength:\n",
            "verifier_strength:\n  opus-next: {medium: standard, high: high}\n",
            1,
        )
        digest = profiles.strength_override_digest(profiles.parse(base))
        draft = {
            "statement": f"Approve opus-next in .verifyrig/profile.yaml strength_sha256:{digest}",
            "scope": [".verifyrig/profile.yaml"],
            "source": {"kind": "human-cli", "ref": "e2e", "utterance": "Approve opus-next"},
        }
        rec, _ = decisions.make_record(draft, datetime.now(timezone.utc).replace(microsecond=0))
        run_dir = self.repo / ".verifyrig" / "run"
        if run_dir.exists():
            shutil.rmtree(run_dir)
        self.git("checkout", "-q", "main")
        stored = decisions.append_record(self.repo, rec)
        self.write(".verifyrig/profile.yaml", (base + f"\nverifier_strength_decision: {stored['id']}\n").encode("utf-8"))
        self.commit("approve opus-next via D16")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.gate()
        proc = self.record_with("opus-next", "medium")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual(self.check().returncode, 0)

    def record_round(self, author: tuple, verifier: tuple, items: Optional[List[Dict[str, Any]]] = None) -> Any:
        doc = json.loads(self.findings_file(items, paths=["src/rate.py", "src/extra.py"]).read_text(encoding="utf-8"))
        doc["verifier"].update(model=verifier[0], tier="high")
        path = self.out / "round.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return self.vr("verdict", "record", "--from", str(path), "--author-tool", "fake", "--author-model", author[0],
                       "--author-tier", "high", "--author-effort", author[1], "--verifier-effort", verifier[1], "--base", "main")

    def test_earlier_rounds_are_recorded_and_bind_r4_at_high(self) -> None:
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": [], "verdict": {"high_risk_paths": ["src/**"]}}\n')
        self.commit("high-risk paths")
        self.gate()
        proc = self.record_round(("opus", "max"), ("opus", "max"), [_finding(status="CONFIRMED", path="src/rate.py", line=1)])
        self.assertEqual(proc.returncode, 1, self.out_text(proc))  # round 1: FAIL
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 3)\n")
        self.commit("fix")
        self.gate()
        proc = self.record_round(("sonnet", "medium"), ("opus", "high"))  # weaker author, but round 1 was opus/max
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        doc = self.verdict_doc()
        self.assertEqual(doc["required_tier"], "high")
        self.assertEqual(doc["earlier_authors"], [{"model": "opus", "effort": "max", "model_family": "unknown"}])
        self.assertIn("below the round 1 author opus/max", self.out_text(proc))
        proc = self.record_round(("sonnet", "medium"), ("opus", "max"))
        self.assertNotIn("below the round 1 author", self.out_text(proc))  # (still INCONCLUSIVE: self-attested at high)

    def test_an_unreadable_verdict_file_is_an_unknown_earlier_round_unless_it_names_another_branch(self) -> None:
        vdir = self.repo / ".verifyrig" / "verdicts"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "junk.json").write_text("{not json", encoding="utf-8")  # branch unknown: counted
        (vdir / "mine.json").write_text('{"branch": "feature"}', encoding="utf-8")  # unreadable, this branch: counted
        (vdir / "other.json").write_text('{"branch": "elsewhere"}', encoding="utf-8")  # another branch: not this one's round
        (vdir / "abc.runner.json").write_text("{}", encoding="utf-8")  # an attestation copy, not a verdict
        self.assertEqual(self.record_with("sonnet", "medium").returncode, 0)  # not needed below high
        unknown = {"model": None, "effort": None, "model_family": None}
        self.assertEqual(self.verdict_doc()["earlier_authors"],
                         [dict(unknown, unreadable="junk.json"), dict(unknown, unreadable="mine.json")])

    def test_an_unreadable_file_is_named_at_high_and_a_detached_head_is_inconclusive(self) -> None:
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": [], "verdict": {"high_risk_paths": ["src/**"]}}\n')
        self.commit("high-risk paths")
        self.gate()
        vdir = self.repo / ".verifyrig" / "verdicts"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "junk.json").write_text("{not json", encoding="utf-8")
        proc = self.record_round(("opus", "high"), ("opus", "high"))
        self.assertIn("the verdict file junk.json cannot be read", self.out_text(proc))
        self.assertNotIn("--author-effort", self.out_text(proc).split("junk.json")[1].split("\n")[0])
        (vdir / "junk.json").unlink()
        self.git("checkout", "-q", "--detach")
        proc = self.record_round(("opus", "high"), ("opus", "high"))
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIsNone(self.verdict_doc()["earlier_authors"])
        self.assertIn("detached HEAD", self.out_text(proc))

    def test_check_recomputes_the_earlier_rounds(self) -> None:
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": [], "verdict": {"high_risk_paths": ["src/**"]}}\n')
        self.commit("high-risk paths")
        self.gate()
        self.record_round(("opus", "max"), ("opus", "max"), [_finding(status="CONFIRMED", path="src/rate.py", line=1)])
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 3)\n")
        self.commit("fix")
        self.gate()
        self.record_round(("sonnet", "medium"), ("opus", "high"))
        path = self.repo / ".verifyrig" / "verdicts" / f"{self.patch_id()}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["earlier_authors"] = []  # hide the strong round
        path.write_text(json.dumps(doc), encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("stored earlier_authors does not match", self.out_text(chk))

    def test_the_review_flags_carry_effort(self) -> None:
        help_text = self.out_text(self.vr("review", "--help"))
        self.assertIn("--author-effort", help_text)
        record_help = self.out_text(self.vr("verdict", "record", "--help"))
        self.assertIn("--author-effort", record_help)
        self.assertIn("--verifier-effort", record_help)


class R4AutoRaiseTests(unittest.TestCase):
    def _kit(self, name: str) -> tuple[profiles.Profile, Dict[str, Dict[str, str]]]:
        kit = profiles.load_kit_default(name)
        return kit, profiles.effective_strength(None, kit)

    def test_antigravity_auto_raise_for_xhigh_and_cross_family(self) -> None:
        kit, table = self._kit("antigravity")
        # Bare author gemini-4-neon/xhigh -> raises verifier to gemini-4-neon/xhigh
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, table, "gemini-4-neon", "high",
                [{"model": "gemini-4-neon", "effort": "xhigh", "model_family": "gemini"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "xhigh", True),
        )
        # Legacy suffixed author gemini-4-neon-xhigh/xhigh -> raises verifier to bare gemini-4-neon/xhigh
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, table, "gemini-4-neon", "high",
                [{"model": "gemini-4-neon-xhigh", "effort": "xhigh", "model_family": "gemini"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "xhigh", True),
        )
        # Legacy custom base gemini-4-neon-high/high -> raises to bare gemini-4-neon/xhigh
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, table, "gemini-4-neon-high", "high",
                [{"model": "gemini-4-neon-xhigh", "effort": "xhigh", "model_family": "gemini"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "xhigh", True),
        )
        # Cross-family author opus/xhigh (claude vs gemini) -> raises to gemini-4-neon/xhigh
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, table, "gemini-4-neon", "high",
                [{"model": "opus", "effort": "xhigh", "model_family": "claude"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "xhigh", True),
        )
        # Cross-family opus/max has no max Antigravity verifier -> fail-closed (stays base)
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, table, "gemini-4-neon", "high",
                [{"model": "opus", "effort": "max", "model_family": "claude"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "high", False),
        )

    def test_claude_code_and_codex_auto_raise_preserve_floor(self) -> None:
        ckit, ctable = self._kit("claude-code")
        self.assertEqual(
            runner.resolve_r4_launch(
                ckit, ctable, "opus", "high",
                [{"model": "opus", "effort": "xhigh", "model_family": "claude"}],
                "claude",
            ),
            ("opus", "xhigh", True),
        )
        self.assertEqual(
            runner.resolve_r4_launch(
                ckit, ctable, "opus", "high",
                [{"model": "opus", "effort": "max", "model_family": "claude"}],
                "claude",
            ),
            ("opus", "max", True),
        )
        # Sonnet/max keeps verifier at opus (never lowers model axis) and raises effort to max
        self.assertEqual(
            runner.resolve_r4_launch(
                ckit, ctable, "opus", "high",
                [{"model": "sonnet", "effort": "max", "model_family": "claude"}],
                "claude",
            ),
            ("opus", "max", True),
        )

        xkit, xtable = self._kit("codex")
        self.assertEqual(
            runner.resolve_r4_launch(
                xkit, xtable, "gpt-6.2-astra", "high",
                [{"model": "gpt-6.2-astra", "effort": "xhigh", "model_family": "gpt"}],
                "gpt",
            ),
            ("gpt-6.2-astra", "xhigh", True),
        )

    def test_repo_lowered_rank_blocks_auto_raise_and_earlier_round_triggers_it(self) -> None:
        kit = profiles.load_kit_default("antigravity")
        repo_lowered = profiles.parse(
            _profile_text("antigravity").replace(
                "gemini-4-neon: {low: standard, medium: standard, high: high, xhigh: high}",
                "gemini-4-neon: {low: standard, medium: standard, high: high, xhigh: standard}",
            )
        )
        lowered_table = profiles.effective_strength(repo_lowered, kit)
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, lowered_table, "gemini-4-neon", "high",
                [{"model": "gemini-4-neon", "effort": "xhigh", "model_family": "gemini"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "high", False),
        )

        full_table = profiles.effective_strength(None, kit)
        # Earlier round stronger than current author still triggers auto-raise
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, full_table, "gemini-4-neon", "high",
                [
                    {"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"},
                    {"model": "gemini-4-neon", "effort": "xhigh", "model_family": "gemini"},
                ],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "xhigh", True),
        )
        # Already sufficient baseline returns raised=False
        self.assertEqual(
            runner.resolve_r4_launch(
                kit, full_table, "gemini-4-neon", "high",
                [{"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"}],
                "gemini", effort_from_slug=True,
            ),
            ("gemini-4-neon", "high", False),
        )


class D16StrengthApprovalTests(StrengthCase):
    """D16-approved repository verifier_strength and model_order overrides (fail-closed otherwise)."""

    def _override_profile(self, decision_id: Optional[str] = None, extra_line: str = "") -> str:
        text = _profile_text("antigravity")
        text = text.replace(
            "model_order: gemini-4-hydrogen < gemini-4-carbon < gemini-4-neon",
            "model_order: gemini-4-hydrogen < gemini-4-carbon < gemini-4-neon < gemini-5-nova",
        )
        text = text.replace(
            "verifier_strength:\n",
            "verifier_strength:\n  gemini-5-nova: {high: high, xhigh: high}\n" + extra_line,
            1,
        )
        if decision_id:
            text += f"\nverifier_strength_decision: {decision_id}\n"
        return text

    def _record_decision(
        self,
        statement: str,
        *,
        scope: Optional[List[str]] = None,
        expires_at: Optional[str] = None,
        supersedes: Optional[List[str]] = None,
        offset_seconds: int = 0,
    ) -> str:
        now = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=offset_seconds)
        draft: Dict[str, Any] = {
            "statement": statement,
            "scope": scope or [".verifyrig/profile.yaml"],
            "source": {"kind": "human-cli", "ref": "test", "utterance": "Approve gemini-5-nova override"},
        }
        if expires_at is not None:
            draft["expires_at"] = expires_at
        if supersedes is not None:
            draft["supersedes"] = supersedes
        rec, _ = decisions.make_record(draft, now)
        stored = decisions.append_record(self.root, rec)
        return stored["id"]

    def test_unapproved_new_model_is_refused_and_approved_d16_passes(self) -> None:
        unapproved = self._override_profile()
        doc = _doc(
            "high",
            {"model": "gemini-5-nova", "effort": "xhigh", "model_family": "gemini"},
            {"model": "gemini-5-nova", "effort": "xhigh", "model_family": "gemini"},
        )
        out = self.problems(doc, unapproved)
        self.assertEqual(len(out), 1, out)
        self.assertIn("gemini-5-nova", out[0])

        digest = profiles.strength_override_digest(profiles.parse(unapproved))
        dec_id = self._record_decision(
            f"Approve gemini-5-nova high/xhigh in .verifyrig/profile.yaml strength_sha256:{digest}"
        )
        approved = self._override_profile(decision_id=dec_id)
        self.assertEqual(self.problems(doc, approved), [])

        # R4 ordering also uses the approved repo model_order (gemini-4-neon < gemini-5-nova)
        weaker_verifier = _doc(
            "high",
            {"model": "gemini-4-neon", "effort": "xhigh", "model_family": "gemini"},
            {"model": "gemini-5-nova", "effort": "xhigh", "model_family": "gemini"},
        )
        r4_out = self.problems(weaker_verifier, approved)
        self.assertEqual(len(r4_out), 1, r4_out)
        self.assertIn("below the author gemini-5-nova/xhigh", r4_out[0])

    def test_tampering_wrong_scope_expired_superseded_or_corrupt_store_refuses(self) -> None:
        base_profile = self._override_profile()
        digest = profiles.strength_override_digest(profiles.parse(base_profile))
        dec_id = self._record_decision(f"Approve override strength_sha256:{digest}")

        # 1. Tampering with profile after approval changes strength_sha256 -> refused
        tampered = self._override_profile(decision_id=dec_id, extra_line="  rogue-model: {high: high}\n")
        doc = _doc("high", {"model": "gemini-5-nova", "effort": "xhigh", "model_family": "gemini"})
        out = self.problems(doc, tampered)
        self.assertTrue(out and "does not bind strength_sha256:" in out[0], out)

        # 2. Wrong scope -> refused
        wrong_scope_id = self._record_decision(
            f"Approve wrong scope strength_sha256:{digest}", scope=["src/**"], offset_seconds=1
        )
        out = self.problems(doc, self._override_profile(decision_id=wrong_scope_id))
        self.assertTrue(out and "does not cover .verifyrig/profile.yaml" in out[0], out)

        # 3. Expired decision -> refused
        past = decisions.fmt_ts(datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1))
        # Ensure expires_at > created_at by putting created_at 2 days ago
        old_now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=2)
        exp_draft = {
            "statement": f"Expired override strength_sha256:{digest}",
            "scope": [".verifyrig/profile.yaml"],
            "source": {"kind": "human-cli", "ref": "test", "utterance": "old approval"},
            "expires_at": past,
        }
        exp_rec, _ = decisions.make_record(exp_draft, old_now)
        exp_id = decisions.append_record(self.root, exp_rec)["id"]
        out = self.problems(doc, self._override_profile(decision_id=exp_id))
        self.assertTrue(out and "expired" in out[0], out)

        # 4. Superseded decision -> refused
        sup_id = self._record_decision(
            f"Supersede dec_id strength_sha256:{digest}", supersedes=[dec_id], offset_seconds=2
        )
        self.assertNotEqual(sup_id, dec_id)
        out = self.problems(doc, self._override_profile(decision_id=dec_id))
        self.assertTrue(out and "superseded" in out[0], out)

        # 5. Corrupted decisions store -> fail-closed refused
        (self.root / ".verifyrig" / "decisions.jsonl").write_text("{corrupt\n", encoding="utf-8")
        out = self.problems(doc, self._override_profile(decision_id=sup_id))
        self.assertTrue(out and "cannot be verified" in out[0], out)

    def test_runner_r4_auto_raise_uses_d16_approved_model(self) -> None:
        base_profile = self._override_profile()
        digest = profiles.strength_override_digest(profiles.parse(base_profile))
        dec_id = self._record_decision(f"Approve nova for R4 strength_sha256:{digest}")
        self.install(self._override_profile(decision_id=dec_id))

        rcfg = runner.RunnerConfig(
            tool="antigravity", argv=["agy"], extract="agy-json", model_family="gemini", effort_from_slug=True
        )
        binding = patchid.Binding("range", "main", "a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)
        with mock.patch.object(verdict, "current_branch", return_value="feature"), mock.patch.object(
            verdict, "earlier_authors", return_value=[]
        ):
            raised = runner._maybe_raise_r4_launch(
                self.root,
                binding,
                rcfg,
                {"model": "gemini-5-nova", "effort": "xhigh", "model_family": "gemini"},
                "gemini-4-neon",
                "high",
                True,
            )
        self.assertEqual(raised, ("gemini-5-nova", "xhigh", True))

    def test_r4_launch_does_not_drop_slug_effort_when_cli_lacks_effort_flag(self) -> None:
        kit_suffixed = profiles.Profile(
            "antigravity",
            {"light": {"model": "gemini-4-hydrogen", "effort": "low"}},
            False,
            None,
            {},
            ["gemini-4-carbon-high", "gemini-4-neon-high"],
            ["low", "medium", "high", "xhigh"],
            {
                "gemini-4-carbon-high": {"high": "high"},
                "gemini-4-neon-high": {"high": "high"},
            },
        )
        m, e, raised = runner.resolve_r4_launch(
            kit_suffixed,
            kit_suffixed.verifier_strength or {},
            "gemini-4-carbon-high",
            "high",
            [{"model": "gemini-4-neon-high", "effort": "high", "model_family": "gemini"}],
            "gemini",
            effort_from_slug=True,
            can_pass_effort=False,
        )
        self.assertEqual((m, e, raised), ("gemini-4-neon-high", "high", True))

        kit_bare = profiles.Profile(
            "antigravity",
            {"light": {"model": "gemini-4-hydrogen", "effort": "low"}},
            False,
            None,
            {},
            ["gemini-4-carbon-high", "gemini-4-neon"],
            ["low", "medium", "high", "xhigh"],
            {
                "gemini-4-carbon-high": {"high": "high"},
                "gemini-4-neon": {"high": "high"},
            },
        )
        m2, e2, raised2 = runner.resolve_r4_launch(
            kit_bare,
            kit_bare.verifier_strength or {},
            "gemini-4-carbon-high",
            "high",
            [{"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"}],
            "gemini",
            effort_from_slug=True,
            can_pass_effort=False,
        )
        self.assertEqual((m2, e2, raised2), ("gemini-4-carbon-high", "high", False))

    def test_has_approved_override_fails_closed_without_override_and_corrupt_store(self) -> None:
        self.install(_profile_text("antigravity") + "\nverifier_strength_decision: 20260101T000000Z-deadbeef\n")
        (self.root / ".verifyrig" / "decisions.jsonl").write_text("{corrupt\n", encoding="utf-8")
        repo_prof = profiles.load(self.root)
        kit = profiles.load_kit_default("antigravity")
        self.assertIsNotNone(repo_prof)
        assert repo_prof is not None
        self.assertFalse(profiles.has_approved_override(repo_prof, kit, self.root))

    def test_effective_profile_deep_copies_kit_dicts(self) -> None:
        kit = profiles.load_kit_default("antigravity")
        orig_high_model = kit.tiers["high"]["model"]
        eff = profiles.effective_profile(None, kit, approved=False)
        eff.tiers["high"]["model"] = "mutated-model"
        eff.data["mutated_key"] = "oops"
        self.assertEqual(kit.tiers["high"]["model"], orig_high_model)
        self.assertNotIn("mutated_key", kit.data)


if __name__ == "__main__":
    unittest.main()
