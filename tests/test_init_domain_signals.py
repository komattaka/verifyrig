#!/usr/bin/env python3
"""init_project: fact-based domain-verification signals, the onboarding brief sections, and the onboarding prompt."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

import init_project  # noqa: E402
from init_project import detect_repository_profile, init_project as run_init, starter_gates  # noqa: E402
from validate_kit import check_markdown_links, validate_kit  # noqa: E402
from verifyrig import gates  # noqa: E402

PROMPT = KIT_ROOT / "templates" / "onboarding-prompt.md"


class DomainCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "proj"
        self.repo.mkdir()

    def touch(self, rel: str, text: str = "") -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def signals(self) -> dict:
        return detect_repository_profile(self.repo)["domain_signals"]


class DomainSignalDetectionTests(DomainCase):
    def test_empty_repository_has_no_signals(self) -> None:
        signals = self.signals()
        self.assertEqual(set(signals), set(init_project.DOMAIN_SIGNAL_LABELS))
        self.assertTrue(all(v == [] for v in signals.values()), signals)

    def test_plain_python_project_has_no_false_positives(self) -> None:
        self.touch("pyproject.toml", '[project]\nname = "x"\ndependencies = ["pytest"]\n')
        self.touch("src/app.py", "x = 1\n")
        self.touch("tests/test_app.py", "import unittest\n")
        self.touch("scripts/run.sh", "echo hi\n")
        self.touch("docs/schema-notes.md", "# notes\n")
        self.assertTrue(all(v == [] for v in self.signals().values()), self.signals())

    def test_playwright_and_cypress_configs_are_ui_e2e(self) -> None:
        self.touch("playwright.config.ts")
        self.touch("web/cypress.config.js")
        self.touch("cypress.json")
        evidence = self.signals()["ui_e2e"]
        self.assertEqual(sorted(evidence), ["cypress.json", "playwright.config.ts", "web/cypress.config.js"])

    def test_e2e_directory_is_ui_e2e_and_evidence_is_capped(self) -> None:
        self.touch("tests/e2e/main.spec.ts")
        self.assertEqual(self.signals()["ui_e2e"], ["tests/e2e/"])
        for idx in range(8):
            self.touch(f"pkg{idx}/cypress.config.js")
        self.assertEqual(len(self.signals()["ui_e2e"]), init_project.DOMAIN_EVIDENCE_LIMIT)

    def test_package_json_scripts_and_dependencies_are_signals(self) -> None:
        self.touch(
            "package.json",
            json.dumps(
                {
                    "scripts": {"test": "vitest", "test:e2e": "playwright test", "build": "vite build"},
                    "devDependencies": {"@playwright/test": "^1", "react": "^18"},
                }
            ),
        )
        signals = self.signals()
        self.assertIn("package.json script test:e2e", signals["ui_e2e"])
        self.assertIn("package.json dependency @playwright/test", signals["ui_e2e"])
        self.assertIn("package.json dependency react", signals["frontend_ui"])
        self.assertNotIn("package.json script build", signals["ui_e2e"])

    def test_frontend_package_json_and_ui_source_files(self) -> None:
        self.touch("frontend/package.json", json.dumps({"dependencies": {"vue": "^3"}}))
        self.touch("frontend/src/App.vue")
        evidence = self.signals()["frontend_ui"]
        self.assertIn("frontend/package.json dependency vue", evidence)
        self.assertIn("frontend/src/App.vue", evidence)

    def test_malformed_package_json_is_not_a_signal_and_not_an_error(self) -> None:
        self.touch("package.json", "{not json")
        self.assertTrue(all(v == [] for v in self.signals().values()))

    def test_python_browser_test_dependencies(self) -> None:
        self.touch("requirements-dev.txt", "pytest-playwright==0.5\nrequests\n")
        self.assertIn("requirements-dev.txt mentions playwright", self.signals()["ui_e2e"])

    def test_eval_and_benchmark_directories(self) -> None:
        self.touch("evals/case1.json")
        self.touch("tools/Benchmarks/run.py")
        evidence = self.signals()["eval_benchmark"]
        self.assertIn("evals/", evidence)
        self.assertIn("tools/Benchmarks/", evidence)

    def test_api_schema_files(self) -> None:
        self.touch("api/openapi.yaml")
        self.touch("api/swagger.json")
        self.touch("graphql/schema.graphql")
        self.touch("contracts/order.schema.json")
        evidence = self.signals()["api_schema"]
        self.assertEqual(len(evidence), 4, evidence)
        self.assertIn("api/openapi.yaml", evidence)
        self.assertIn("contracts/order.schema.json", evidence)

    def test_dependency_hidden_and_deep_paths_are_not_scanned(self) -> None:
        self.touch("node_modules/pkg/evals/x.json")
        self.touch("node_modules/pkg/openapi.yaml")
        self.touch(".hidden/evals/x.json")
        self.touch("a/b/c/d/e/openapi.yaml")  # depth 5: beyond DOMAIN_SCAN_MAX_DEPTH
        self.touch("vendor/lib/schema.graphql")
        self.assertTrue(all(v == [] for v in self.signals().values()), self.signals())
        self.touch("a/b/c/openapi.yaml")  # depth 3: inside the bound
        self.assertEqual(self.signals()["api_schema"], ["a/b/c/openapi.yaml"])

    def test_scan_is_bounded_and_reports_truncation(self) -> None:
        for idx in range(30):
            self.touch(f"pkg/f{idx:02d}.txt")
        self.touch("zz/openapi.yaml")
        with mock.patch.object(init_project, "DOMAIN_SCAN_MAX_ENTRIES", 10):
            detected = detect_repository_profile(self.repo)
        self.assertTrue(detected["domain_scan_truncated"])
        self.assertEqual(detected["domain_signals"]["api_schema"], [], "zz/openapi.yaml lies beyond the entry limit")
        self.assertTrue(any("Domain-signal scan stopped" in n for n in detected["notes"]), detected["notes"])
        full = detect_repository_profile(self.repo)
        self.assertFalse(full["domain_scan_truncated"])
        self.assertEqual(full["domain_signals"]["api_schema"], ["zz/openapi.yaml"])

    def test_entry_limit_is_enforced_per_entry_within_one_directory(self) -> None:
        for idx in range(50):
            self.touch(f"a{idx:02d}.txt")
        self.touch("z.graphql")  # the 51st file, sorted last
        with mock.patch.object(init_project, "DOMAIN_SCAN_MAX_ENTRIES", 5):
            detected = detect_repository_profile(self.repo)
        self.assertTrue(detected["domain_scan_truncated"])
        self.assertEqual(detected["domain_signals"]["api_schema"], [])
        self.assertEqual(
            detect_repository_profile(self.repo)["domain_signals"]["api_schema"], ["z.graphql"]
        )

    def test_scan_ending_exactly_at_the_limit_is_not_truncated(self) -> None:
        self.touch("api/openapi.yaml")  # two entries: the directory and the file
        with mock.patch.object(init_project, "DOMAIN_SCAN_MAX_ENTRIES", 2):
            detected = detect_repository_profile(self.repo)
        self.assertFalse(detected["domain_scan_truncated"])
        self.assertEqual(detected["domain_signals"]["api_schema"], ["api/openapi.yaml"])
        with mock.patch.object(init_project, "DOMAIN_SCAN_MAX_ENTRIES", 1):
            short = detect_repository_profile(self.repo)
        self.assertTrue(short["domain_scan_truncated"])
        self.assertEqual(short["domain_signals"]["api_schema"], [])

    def test_directory_below_the_depth_bound_marks_the_scan_incomplete(self) -> None:
        self.touch("a/b/c/d/e/openapi.yaml")  # a directory at depth 5 is never entered
        detected = detect_repository_profile(self.repo)
        self.assertTrue(detected["domain_scan_truncated"])
        self.assertTrue(any("did not descend below depth" in n for n in detected["notes"]), detected["notes"])
        self.assertEqual(detected["domain_signals"]["api_schema"], [])

    def test_shallow_repository_is_reported_complete(self) -> None:
        self.touch("src/app/main.py")
        self.touch("a/b/c/d/leaf.txt")  # files at depth 4 are read; only unentered directories matter
        self.touch("api/openapi.yaml")
        detected = detect_repository_profile(self.repo)
        self.assertFalse(detected["domain_scan_truncated"])
        self.assertFalse(any("Domain-signal scan" in n for n in detected["notes"]), detected["notes"])

    def test_skipped_directories_do_not_make_the_scan_incomplete(self) -> None:
        for rel in ("a/b/c/d/node_modules/x.js", "a/b/c/d/.git/HEAD", "a/b/c/d/vendor/lib.go", "a/b/c/d/__pycache__/m.pyc"):
            self.touch(rel)
        self.touch("node_modules/pkg/deep/er/est/x.js")
        self.touch(".hidden/deep/er/est/x.js")
        detected = detect_repository_profile(self.repo)
        self.assertFalse(detected["domain_scan_truncated"], detected["notes"])

    def test_unreadable_directory_marks_the_scan_incomplete(self) -> None:
        self.touch("README.md")
        self.touch("api/openapi.yaml")
        real_walk = init_project.os.walk

        def walk_with_error(top, *args, **kwargs):  # simulate a directory whose listing fails (portable, no chmod)
            onerror = kwargs.get("onerror")
            for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
                if "api" in dirnames:
                    dirnames.remove("api")
                    if onerror is not None:
                        onerror(PermissionError(13, "Permission denied", str(Path(dirpath) / "api")))
                yield dirpath, dirnames, filenames

        with mock.patch.object(init_project.os, "walk", walk_with_error):
            detected = detect_repository_profile(self.repo)
        self.assertTrue(detected["domain_scan_truncated"])
        self.assertTrue(any("could not read" in n for n in detected["notes"]), detected["notes"])
        self.assertEqual(detected["domain_signals"]["api_schema"], [])

    @unittest.skipUnless(hasattr(__import__("os"), "symlink"), "symlinks unavailable")
    def test_symlinked_directory_marks_the_scan_incomplete(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        (outside).mkdir()
        (outside / "openapi.yaml").write_text("", encoding="utf-8")
        self.touch("README.md")
        try:
            (self.repo / "api").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a directory symlink here")
        detected = detect_repository_profile(self.repo)
        self.assertTrue(detected["domain_scan_truncated"])
        self.assertTrue(any("did not follow" in n and "api" in n for n in detected["notes"]), detected["notes"])
        self.assertEqual(detected["domain_signals"]["api_schema"], [])

    @unittest.skipUnless(hasattr(__import__("os"), "symlink"), "symlinks unavailable")
    def test_symlinked_directory_name_is_still_evidence(self) -> None:
        outside = Path(self._tmp.name) / "shared-evals"
        outside.mkdir()
        self.touch("README.md")
        try:
            (self.repo / "evals").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a directory symlink here")
        detected = detect_repository_profile(self.repo)
        self.assertEqual(detected["domain_signals"]["eval_benchmark"], ["evals/ (symlink)"])
        self.assertTrue(detected["domain_scan_truncated"])  # its contents were still not read

    def test_detection_is_read_only_and_deterministic(self) -> None:
        self.touch("evals/a.json")
        self.touch("api/openapi.yaml")
        before = sorted(p.relative_to(self.repo).as_posix() for p in self.repo.rglob("*"))
        first = self.signals()
        second = self.signals()
        self.assertEqual(first, second)
        self.assertEqual(before, sorted(p.relative_to(self.repo).as_posix() for p in self.repo.rglob("*")))


class OnboardingBriefTests(DomainCase):
    def brief(self, tier: str = "full") -> str:
        return run_init(KIT_ROOT, self.repo, profile="generic", tier=tier, dry_run=True)["brief_markdown"]

    def test_brief_lists_detected_signals_with_candidate_checks(self) -> None:
        self.touch("playwright.config.ts")
        self.touch("api/openapi.yaml")
        self.touch("evals/a.json")
        brief = self.brief()
        self.assertIn("### Detected Domain Verification Signals", brief)
        self.assertIn("`playwright.config.ts`", brief)
        self.assertIn("`api/openapi.yaml`", brief)
        self.assertIn("`evals/`", brief)
        self.assertIn("zero console errors", brief)
        self.assertIn("baseline regression", brief)
        self.assertIn("schema compatibility", brief)
        self.assertNotIn("No domain-verification signals detected", brief)

    def test_brief_without_signals_points_to_the_growth_trigger(self) -> None:
        brief = self.brief()
        self.assertIn("### Detected Domain Verification Signals", brief)
        self.assertIn("No domain-verification signals detected", brief)
        self.assertIn("growth trigger", brief)

    def test_truncated_scan_without_signals_is_unknown_not_a_negative_finding(self) -> None:
        for idx in range(20):
            self.touch(f"pkg/f{idx:02d}.txt")
        with mock.patch.object(init_project, "DOMAIN_SCAN_MAX_ENTRIES", 5):
            brief = self.brief()
        self.assertIn("### Detected Domain Verification Signals", brief)
        self.assertIn("was incomplete", brief)
        self.assertIn("stopped after 5 entries", brief)  # the Notes section names the actual reason
        self.assertIn("UNKNOWN", brief)
        self.assertIn("confirm by hand", brief)
        self.assertNotIn("No domain-verification signals detected", brief)
        self.assertNotIn("skip the domain check on day 1", brief)

    def test_depth_pruned_scan_without_signals_is_unknown_not_a_negative_finding(self) -> None:
        self.touch("a/b/c/d/e/openapi.yaml")
        brief = self.brief()
        self.assertIn("UNKNOWN", brief)
        self.assertIn("confirm by hand", brief)
        self.assertNotIn("No domain-verification signals detected", brief)

    def test_shallow_repository_without_signals_keeps_the_negative_finding(self) -> None:
        self.touch("src/main.py")
        brief = self.brief()
        self.assertIn("No domain-verification signals detected", brief)
        self.assertNotIn("UNKNOWN", brief)

    def test_truncated_scan_with_signals_keeps_the_incomplete_warning(self) -> None:
        self.touch("a/openapi.yaml")
        for idx in range(20):
            self.touch(f"pkg/f{idx:02d}.txt")
        with mock.patch.object(init_project, "DOMAIN_SCAN_MAX_ENTRIES", 6):
            brief = self.brief()
        self.assertIn("`a/openapi.yaml`", brief)
        self.assertIn("signals may be incomplete", brief)

    def test_brief_has_tier_config_examples_that_the_gate_accepts(self) -> None:
        brief = self.brief()
        self.assertIn("## 4. Two-Tier Layer 1 Config Examples", brief)
        block = re.search(r"## 4\. Two-Tier.*?```json\n(.*?)```", brief, re.DOTALL)
        assert block is not None
        config = json.loads(block.group(1))
        entries = config["quality_gate_commands"]
        for raw in entries:
            entry, err = gates.normalize_entry(raw)
            self.assertEqual(err, "", raw)
            assert entry is not None
        tiers = {e["tier"] for e in entries}
        self.assertEqual(tiers, {"fast", "full"})
        self.assertTrue(any("changed_glob" in e for e in entries))
        self.assertEqual({e["kind"] for e in entries if "kind" in e}, {"e2e", "quality_gate"})
        self.assertIn("does NOT switch the zero-test guard off", brief)
        self.assertIn("a shell wrapper that runs pytest inside can pass with 0 tests", brief)

    def test_brief_run_instructions_use_vs_gate_not_the_old_quality_gate_flag(self) -> None:
        for tier in ("full", "light"):
            brief = self.brief(tier)
            self.assertIn("python3 .verifyrig/scripts/vr.py gate --fast", brief, tier)
            self.assertIn("python3 .verifyrig/scripts/vr.py gate --full", brief, tier)
            self.assertNotIn("--repo-root", brief, tier)
            self.assertNotIn("quality_gate.py", brief, tier)

    def test_starter_gates_stays_the_safe_flat_candidate_list(self) -> None:
        self.touch("package.json", json.dumps({"scripts": {"test": "vitest", "test:e2e": "playwright test"}}))
        self.touch("api/openapi.yaml")
        detected = detect_repository_profile(self.repo)
        gates_json = starter_gates(detected)
        self.assertEqual(gates_json["quality_gate_commands"], detected["candidate_commands"])
        self.assertNotIn("kind", json.dumps(gates_json))
        self.assertNotIn("tier", json.dumps(gates_json))
        result = run_init(KIT_ROOT, self.repo, profile="generic", write_gates=True, dry_run=False)
        written = json.loads((self.repo / ".verifyrig" / "gates.json").read_text(encoding="utf-8"))
        self.assertEqual(written["quality_gate_commands"], detected["candidate_commands"])
        self.assertIn(".verifyrig/gates.json", result["written_files"])

    def test_installed_kit_still_validates_with_the_new_prompt(self) -> None:
        self.touch("README.md", "# P\nA product.\n")
        run_init(KIT_ROOT, self.repo, profile="generic", dry_run=False)
        ok, errors = validate_kit(self.repo / ".verifyrig")
        self.assertTrue(ok, errors)
        self.assertEqual(check_markdown_links(self.repo), [])


class OnboardingPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = PROMPT.read_text(encoding="utf-8")

    def test_prompt_has_the_four_questions_and_light_full_split(self) -> None:
        for marker in ("**Q1 —", "**Q2 —", "**Q3 —", "**Q4 —", "`full` tier only"):
            self.assertIn(marker, self.text)
        self.assertIn("Product tests", self.text)
        self.assertIn("Agent-behaviour evals", self.text)

    def test_prompt_q3_covers_fast_full_changed_glob_kind_and_skip(self) -> None:
        for phrase in ("`tier: \"fast\"`", "`tier: \"full\"`", "`changed_glob`", "`kind`", "`{changed}`",
                       "Web / UI", "ML / DSP / numeric", "API / data", "brand-new repository",
                       "add it at the first major feature", "Scaffold only the ONE minimal check",
                       "never disables the zero-test guard"):
            self.assertIn(phrase, self.text)

    def test_prompt_uses_current_cli_and_d16_flow(self) -> None:
        for phrase in ("python3 .verifyrig/scripts/vr.py gate --fast", "python3 .verifyrig/scripts/vr.py gate --full",
                       "python3 .verifyrig/scripts/vr.py decision add --from",
                       "python3 .verifyrig/scripts/vr.py decision check",
                       ".verifyrig/decisions.jsonl", "Only a human at a terminal can confirm"):
            self.assertIn(phrase, self.text)
        self.assertNotIn("--repo-root", self.text)
        self.assertNotIn("--static-only", self.text)
        self.assertNotIn("quality_gate.py", self.text.replace("quality_gate.template.py", ""))
        self.assertNotIn("[[...], ...]", self.text)  # the flat-array gates.json format is gone

    def test_prompt_puts_test_runners_directly_in_argv(self) -> None:
        self.assertIn('put the runner directly in the `gates.json` argv', self.text)
        self.assertIn('["python", "-m", "pytest", "tests/e2e"]', self.text)
        self.assertIn("NOT guarded", self.text)

    def test_prompt_phase4_scope_sequence_and_exit2_handling(self) -> None:
        phase4 = self.text[self.text.index("## Phase 4"):]
        self.assertIn("git add -A", phase4)
        self.assertIn("vr gate --full --staged", phase4)  # verify a range-scope repo before committing
        self.assertIn("verdict.enforce_at", phase4)
        self.assertIn("On exit 2", phase4)
        self.assertIn("Never commit on your own", phase4)
        self.assertIn("AND no `verdict.base` is set AND `VERIFYRIG_BASE` is not exported", phase4)
        self.assertIn("scope staged (gates.json verdict.enforce_at is commit;", phase4)
        self.assertIn("if that notice is absent, the scope is range", phase4)
        self.assertIn("approval", phase4)

    def test_prompt_entry_keys_match_the_gate(self) -> None:
        keys = ", ".join(f"`{k}`" for k in ("command", "tier", "changed_glob", "kind", "allow_zero_tests", "runner", "python"))
        self.assertIn(keys, self.text)
        self.assertEqual(
            sorted(gates.ENTRY_KEYS),
            sorted(["command", "tier", "changed_glob", "kind", "allow_zero_tests", "runner", "python"]),
        )
        for kind in gates.ENTRY_KINDS:
            self.assertIn(f"`{kind}`", self.text)


if __name__ == "__main__":
    unittest.main()
