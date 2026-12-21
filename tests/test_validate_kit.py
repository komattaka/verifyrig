#!/usr/bin/env python3
"""
Verification & Mutation-Kill test suite for verifyrig (stdlib unittest).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

from validate_kit import check_markdown_links, validate_kit  # noqa: E402
from install_into_repo import install_into_repo  # noqa: E402
from init_project import init_project  # noqa: E402
from preflight import analyze_preflight  # noqa: E402
from run_replay import run_replay  # noqa: E402


def _py_for_shell() -> str:
    """The running interpreter, quoted for the shell used by subprocess(shell=True)."""
    if os.name == "nt":
        return subprocess.list2cmdline([sys.executable])
    return shlex.quote(sys.executable)


def _load_template_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


quality_gate_mod = _load_template_module(
    "quality_gate_template", KIT_ROOT / "templates" / "quality_gate.template.py"
)
pre_commit_mod = _load_template_module(
    "pre_commit_template", KIT_ROOT / "templates" / "pre-commit.template.py"
)


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)


class VerifyRigTests(unittest.TestCase):
    def test_live_kit_passes_integrity_validator(self) -> None:
        ok, errors = validate_kit(KIT_ROOT)
        self.assertTrue(ok, f"Expected live verifyrig to pass, errors: {errors}")

    def test_installer_dry_run_and_non_destructive_ledger_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "target_app"
            repo.mkdir()

            # Seed an existing human Decision Ledger using H2 heading + Japanese colon (must NEVER be overwritten)
            ledger = repo / "docs" / "decisions" / "decision-ledger.md"
            ledger.parent.mkdir(parents=True)
            custom_ledger_content = "# Decisions\n\n## D-099：既存の決定事項\n"
            ledger.write_text(custom_ledger_content, encoding="utf-8")

            dry = install_into_repo(KIT_ROOT, repo, profile="antigravity", skills_dir=".agents/skills", dry_run=True)
            self.assertFalse((repo / ".verifyrig").exists(), "dry-run must not write files")
            self.assertIn("docs/decisions/decision-ledger.md", dry["preserved"])

            installed = install_into_repo(KIT_ROOT, repo, profile="claude-code", dry_run=False)
            self.assertTrue((repo / ".verifyrig" / "AGENTS.md").is_file())
            self.assertTrue((repo / ".verifyrig" / "profile.yaml").is_file())
            self.assertFalse((repo / ".verifyrig" / "adapters" / "antigravity" / "trial_repo.py").exists())
            self.assertFalse((repo / ".verifyrig" / "adapters" / "codex" / "trial_repo.py").exists())
            self.assertIn("claude-code", (repo / ".verifyrig" / "profile.yaml").read_text(encoding="utf-8"))
            self.assertEqual(ledger.read_text(encoding="utf-8"), custom_ledger_content)
            self.assertIn("docs/decisions/decision-ledger.md", installed["preserved"])

            # Installed .verifyrig/ must pass full validate_kit with zero broken links!
            ok_vr, errs_vr = validate_kit(repo / ".verifyrig")
            self.assertTrue(ok_vr, f"Expected installed .verifyrig/ links & schema to validate: {errs_vr}")

            _init_git_repo(repo)
            ok, score, _ = quality_gate_mod.evaluate_gate(repo, static_only=True)
            self.assertTrue(ok)
            self.assertEqual(score, 100.0)

    def test_installer_skills_dir_preserves_domain_skills_and_rewrites_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "domain_app"
            repo.mkdir()
            custom_skill = repo / ".agents" / "skills" / "music-dsp-expert" / "SKILL.md"
            custom_skill.parent.mkdir(parents=True)
            custom_body = "---\nname: music-dsp-expert\ndescription: Domain rules\n---\n# Keep me\n"
            custom_skill.write_text(custom_body, encoding="utf-8")

            result = install_into_repo(
                KIT_ROOT,
                repo,
                profile="antigravity",
                skills_dir=".agents/skills",
                dry_run=False,
            )
            self.assertIn(".agents/skills/music-dsp-expert", result["preserved"])
            self.assertEqual(custom_skill.read_text(encoding="utf-8"), custom_body)

            synced_verify = repo / ".agents" / "skills" / "verify" / "SKILL.md"
            self.assertTrue(synced_verify.is_file())
            self.assertIn("../../.verifyrig/principles/prove-it-works.md", synced_verify.read_text(encoding="utf-8"))
            broken_links = check_markdown_links(repo)
            self.assertEqual(broken_links, [], f"Broken synced skill links detected: {broken_links}")

    def test_installer_strips_kit_strength_and_preserve_profile_flag(self) -> None:
        sys.path.insert(0, str(KIT_ROOT / "scripts"))
        from verifyrig import profiles as prof_mod

        for name in ("generic", "antigravity", "claude-code", "codex", "grok-build"):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / f"app_{name}"
                repo.mkdir()
                install_into_repo(KIT_ROOT, repo, profile=name, dry_run=False)
                installed_text = (repo / ".verifyrig" / "profile.yaml").read_text(encoding="utf-8")
                self.assertNotRegex(installed_text, r"(?m)^verifier_strength:")
                self.assertNotRegex(installed_text, r"(?m)^model_order:")
                self.assertNotRegex(installed_text, r"(?m)^effort_order:")
                self.assertIn(f".verifyrig/profiles/{name}.yaml", installed_text)
                parsed = prof_mod.parse(installed_text)
                self.assertEqual(parsed.harness, name)
                self.assertIsNone(parsed.verifier_strength)
                self.assertIsNone(parsed.model_order)
                self.assertIsNone(parsed.effort_order)
                kit_copy = (repo / ".verifyrig" / "profiles" / f"{name}.yaml").read_text(encoding="utf-8")
                self.assertIn("verifier_strength:", kit_copy)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "upgrade_app"
            repo.mkdir()
            install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False)
            profile_path = repo / ".verifyrig" / "profile.yaml"
            custom = profile_path.read_text(encoding="utf-8").replace("cross_family: false", "cross_family: true")
            profile_path.write_text(custom, encoding="utf-8")

            # preserve_profile=True keeps customized profile when harness matches, still updates kit profiles/
            res_keep = install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False, preserve_profile=True)
            self.assertIn(".verifyrig/profile.yaml", res_keep["preserved"])
            self.assertEqual(profile_path.read_text(encoding="utf-8"), custom)
            self.assertTrue((repo / ".verifyrig" / "profiles" / "antigravity.yaml").is_file())

            # Switching --profile harness replaces profile.yaml even with preserve_profile=True
            res_switch = install_into_repo(KIT_ROOT, repo, profile="claude-code", dry_run=False, preserve_profile=True)
            self.assertIn(".verifyrig/profile.yaml", res_switch["copied"])
            self.assertIn("harness: claude-code", profile_path.read_text(encoding="utf-8"))

            # Default preserve_profile=False refreshes profile.yaml cleanly
            res_refresh = install_into_repo(KIT_ROOT, repo, profile="claude-code", dry_run=False)
            self.assertIn(".verifyrig/profile.yaml", res_refresh["copied"])
            self.assertIn("cross_family: false", profile_path.read_text(encoding="utf-8"))

    def test_pre_commit_blocks_secret_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "secret_repo"
            repo.mkdir()
            secret_file = repo / "config.py"
            secret_file.write_text('TOKEN = "sk-1234567890abcdefghijklmnop"\n', encoding="utf-8")

            ok, msgs = pre_commit_mod.run_pre_commit(repo, scan_files=["config.py"])
            self.assertFalse(ok)
            self.assertTrue(any("Secret scan" in m for m in msgs))

    def test_pre_commit_scans_git_index_not_stale_working_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "index_repo"
            repo.mkdir()
            _init_git_repo(repo)
            cfg = repo / "env.py"
            # Stage a leaked token into Index, then scrub the working tree file
            cfg.write_text('API_KEY = "sk-1234567890abcdefghijklmnop"\n', encoding="utf-8")
            subprocess.run(["git", "add", "env.py"], cwd=repo, check=True, capture_output=True)
            cfg.write_text('API_KEY = "clean_in_working_tree"\n', encoding="utf-8")

            ok, msgs = pre_commit_mod.run_pre_commit(repo)
            self.assertFalse(ok, "Pre-commit must scan staged Git Index blob, not clean working file")
            self.assertTrue(any("Secret scan" in m for m in msgs))

    def test_quality_gate_ignores_markdown_docs_no_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "doc_repo"
            repo.mkdir()
            (repo / "docs" / "decisions").mkdir(parents=True)
            shutil.copy2(KIT_ROOT / "templates" / "decision-ledger.md", repo / "docs" / "decisions" / "decision-ledger.md")
            _init_git_repo(repo)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Documenting that --no-verify is forbidden in markdown must NOT trigger no_test_weakening
            (repo / "README.md").write_text("Never pass `--no-verify` or `it.skip`.\n", encoding="utf-8")
            ok, score, _ = quality_gate_mod.evaluate_gate(repo, static_only=True)
            self.assertTrue(ok)
            self.assertEqual(score, 100.0)

    def test_quality_gate_exempts_pre_commit_templates_from_self_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "hook_repo"
            repo.mkdir()
            (repo / "docs" / "decisions").mkdir(parents=True)
            shutil.copy2(KIT_ROOT / "templates" / "decision-ledger.md", repo / "docs" / "decisions" / "decision-ledger.md")
            _init_git_repo(repo)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            # Adding pre-commit.template.py (which defines '--no-verify' detector regexes) must NOT fail
            hooks_dir = repo / ".verifyrig" / "templates"
            hooks_dir.mkdir(parents=True)
            shutil.copy2(KIT_ROOT / "templates" / "pre-commit.template.py", hooks_dir / "pre-commit.template.py")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "add pre-commit template"], cwd=repo, check=True, capture_output=True)

            ok, score, _ = quality_gate_mod.evaluate_gate(repo, static_only=True, base_ref="HEAD~1")
            self.assertTrue(ok, "pre-commit.template.py self-match false positive!")
            self.assertEqual(score, 100.0)

    def test_quality_gate_catches_committed_weakening_via_base_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "committed_weak_repo"
            repo.mkdir()
            (repo / "docs" / "decisions").mkdir(parents=True)
            shutil.copy2(KIT_ROOT / "templates" / "decision-ledger.md", repo / "docs" / "decisions" / "decision-ledger.md")
            tfile = repo / "test_app.py"
            tfile.write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n", encoding="utf-8")
            _init_git_repo(repo)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            # Commit the weakened test (working tree is now clean!)
            tfile.write_text("import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('later')\n    def test_x(self): pass\n", encoding="utf-8")
            subprocess.run(["git", "add", "test_app.py"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "weaken test"], cwd=repo, check=True, capture_output=True)

            ok, _, checks = quality_gate_mod.evaluate_gate(repo, static_only=True, base_ref="HEAD~1")
            self.assertFalse(ok, "Quality gate --base-ref HEAD~1 must catch already-committed test weakening")
            weak = next(c for c in checks if c.name == "no_test_weakening")
            self.assertFalse(weak.passed)

    def test_mutation_kill_broken_markdown_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            agents = copy_root / "AGENTS.md"
            agents.write_text(
                agents.read_text(encoding="utf-8") + "\n- Broken: [ghost](playbooks/does-not-exist.md)\n",
                encoding="utf-8",
            )
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant 1 (broken link) survived!")
            self.assertTrue(any("does-not-exist.md" in e for e in errors))

    def test_mutation_kill_hardcoded_model_leak_in_playbook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            pb = copy_root / "playbooks" / "bugfix.md"
            pb.write_text(
                pb.read_text(encoding="utf-8") + "\nRun on sonnet-4 directly.\n",
                encoding="utf-8",
            )
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant 2 (hardcoded concrete model in playbook) survived!")
            self.assertTrue(any("Concrete model identifier" in e for e in errors))

    def test_mutation_kill_agents_router_line_budget_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            agents = copy_root / "AGENTS.md"
            padding = "\n".join(f"<!-- filler {i} -->" for i in range(60))
            agents.write_text(agents.read_text(encoding="utf-8") + "\n" + padding + "\n", encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant 3 (AGENTS.md bloat > 90 lines) survived!")
            self.assertTrue(any("exceeds router budget" in e for e in errors))

    def test_mutation_kill_test_weakening_in_git_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "weak_repo"
            repo.mkdir()
            (repo / "docs" / "decisions").mkdir(parents=True)
            shutil.copy2(KIT_ROOT / "templates" / "decision-ledger.md", repo / "docs" / "decisions" / "decision-ledger.md")
            test_file = repo / "test_app.py"
            test_file.write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n", encoding="utf-8")
            _init_git_repo(repo)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            test_file.write_text(
                "import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('flaky')\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            ok, score, checks = quality_gate_mod.evaluate_gate(repo, static_only=True)
            self.assertFalse(ok, "Mutant 4 (weakened @unittest.skip diff) survived quality_gate!")
            self.assertLess(score, 85.0)
            weak_check = next(c for c in checks if c.name == "no_test_weakening")
            self.assertFalse(weak_check.passed)

    def test_trace_eval_skill_syncs_and_rewrites_template_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "trace_app"
            repo.mkdir()
            install_into_repo(
                KIT_ROOT,
                repo,
                profile="antigravity",
                skills_dir=".agents/skills",
                dry_run=False,
            )
            synced_te = repo / ".agents" / "skills" / "trace-eval" / "SKILL.md"
            self.assertTrue(synced_te.is_file(), "Expected trace-eval/SKILL.md to sync into .agents/skills/")
            text = synced_te.read_text(encoding="utf-8")
            self.assertIn("../../.verifyrig/templates/eval-benchmark.template.md", text)
            verify_text = (repo / ".agents" / "skills" / "verify" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("../../.verifyrig/templates/verifier-brief.md", verify_text)
            self.assertIn("../../.verifyrig/schemas/findings.schema.json", verify_text)
            self.assertFalse((repo / ".verifyrig" / "templates" / "action-trace.template.md").exists())
            self.assertEqual(check_markdown_links(repo), [])

    def test_mutation_kill_profile_missing_replay_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            codex_profile = copy_root / "profiles" / "codex.yaml"
            lines = codex_profile.read_text(encoding="utf-8").splitlines()
            stripped = "\n".join(line for line in lines if not line.startswith("replay_execution:") and "exec_cli_worktree_loop" not in line) + "\n"
            codex_profile.write_text(stripped, encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant (profile missing replay_execution) survived!")
            self.assertTrue(any("replay_execution" in e for e in errors))

    def test_init_project_detects_python_and_node_stacks_non_destructively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "fullstack_app"
            repo.mkdir()
            (repo / "pyproject.toml").write_text(
                '[project]\nname = "demo"\ndependencies = ["fastapi", "pytest", "ruff"]\n',
                encoding="utf-8",
            )
            (repo / "package.json").write_text(
                json.dumps(
                    {
                        "name": "demo-ui",
                        "scripts": {"test": "node --test", "typecheck": "tsc --noEmit", "lint": "eslint ."},
                    }
                ),
                encoding="utf-8",
            )
            (repo / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', encoding="utf-8")
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")

            custom_agents = "# Existing AGENTS\nKeep me intact.\n"
            (repo / "AGENTS.md").write_text(custom_agents, encoding="utf-8")
            (repo / "docs" / "decisions").mkdir(parents=True)
            custom_ledger = "# Decisions\n\n## D-001: Keep invariant\n"
            (repo / "docs" / "decisions" / "decision-ledger.md").write_text(custom_ledger, encoding="utf-8")

            dry = init_project(KIT_ROOT, repo, profile="generic", dry_run=True)
            self.assertFalse((repo / ".verifyrig").exists(), "dry-run must not write .verifyrig")
            self.assertIn("Python", dry["detected"]["stacks"])
            self.assertIn("TypeScript / Node.js", dry["detected"]["stacks"])

            real = init_project(KIT_ROOT, repo, profile="codex", skills_dir=".agents/skills", dry_run=False)
            self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), custom_agents)
            self.assertEqual(
                (repo / "docs" / "decisions" / "decision-ledger.md").read_text(encoding="utf-8"),
                custom_ledger,
            )

            brief = (repo / ".verifyrig" / "onboarding-brief.md").read_text(encoding="utf-8")
            self.assertIn("python -m pytest -q", brief)
            self.assertIn("ruff check .", brief)
            self.assertIn("npm test", brief)
            self.assertIn(".github/workflows/ci.yml", brief)
            self.assertIn("codex exec", brief)
            self.assertNotIn("agy ", brief)
            self.assertNotIn("claude ", brief.replace("claude-code", ""))
            self.assertIn("N = 10–15", brief)
            self.assertIn(".verifyrig/onboarding-brief.md", real["written_files"])

            ok_vr, errs_vr = validate_kit(repo / ".verifyrig")
            self.assertTrue(ok_vr, f"Expected installed .verifyrig to pass validate_kit: {errs_vr}")
            self.assertEqual(check_markdown_links(repo), [])

    def test_init_project_detects_go_and_preserves_existing_gates_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "go_vuln_scanner"
            repo.mkdir()
            (repo / "cmd").mkdir()
            (repo / "go.mod").write_text("module example.com/scanner\n\ngo 1.23\n", encoding="utf-8")
            (repo / "README.md").write_text("# Security Vulnerability Scanner\nScans Go ASTs.\n", encoding="utf-8")

            first = init_project(KIT_ROOT, repo, profile="generic", write_gates=True, dry_run=False)
            self.assertEqual(first["detected"]["existing_governance"], [])
            gates_file = repo / ".verifyrig" / "gates.json"
            self.assertTrue(gates_file.is_file())
            gates_data = json.loads(gates_file.read_text(encoding="utf-8"))
            self.assertIn(["go", "test", "./..."], gates_data["quality_gate_commands"])
            self.assertEqual(first["detected"]["readme_title"], "Security Vulnerability Scanner")
            self.assertIn("cmd", first["detected"]["top_level_dirs"])

            custom_gates = '{"quality_gate_commands": [["go", "test", "-race", "./..."]]}\n'
            gates_file.write_text(custom_gates, encoding="utf-8")
            second = init_project(KIT_ROOT, repo, profile="generic", write_gates=True, dry_run=False)
            self.assertEqual(gates_file.read_text(encoding="utf-8"), custom_gates)
            self.assertIn(".verifyrig/gates.json", second["install_plan"]["preserved"])

    def test_init_project_without_a_remote_enforces_at_commit(self) -> None:
        from verifyrig import verdict

        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "local_only"
            repo.mkdir()
            (repo / "go.mod").write_text("module example.com/x\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
            res = init_project(KIT_ROOT, repo, profile="generic", write_gates=True, dry_run=False)
            self.assertIs(res["detected"]["git_remote"], False)
            gates = json.loads((repo / ".verifyrig" / "gates.json").read_text(encoding="utf-8"))
            self.assertEqual(gates["verdict"], {"enforce_at": "commit"})
            self.assertNotIn("base", gates["verdict"])  # never a guessed base
            self.assertEqual(verdict.load_config(repo).enforce_at, "commit")
            self.assertIn('"enforce_at": "commit"', res["brief_markdown"])
            self.assertTrue(any("No git remote" in n for n in res["detected"]["notes"]))

            other = Path(tmp) / "with_remote"
            other.mkdir()
            (other / "go.mod").write_text("module example.com/y\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(other)], check=True, env=env)
            subprocess.run(["git", "-C", str(other), "remote", "add", "origin", str(repo)], check=True, env=env)
            res = init_project(KIT_ROOT, other, profile="generic", write_gates=True, dry_run=False)
            self.assertIs(res["detected"]["git_remote"], True)
            gates = json.loads((other / ".verifyrig" / "gates.json").read_text(encoding="utf-8"))
            self.assertNotIn("verdict", gates)

    def test_verifier_brief_has_the_adversarial_procedure(self) -> None:
        text = (KIT_ROOT / "templates" / "verifier-brief.md").read_text(encoding="utf-8")
        for phrase in ("**Contract.**", "**Attack.**", "aliasing and mutation", "idempotency",
                       "`None`", "only with a reproduction you ran", "`repro`", "fail-closed", "last-known-good"):
            self.assertIn(phrase, text)
        skill = (KIT_ROOT / "skills" / "verify" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("runs probes that try to", skill)
        self.assertLess(len(text.split()), 720)  # token discipline: the brief ships in every runner prompt

    def test_init_project_unknown_domain_full_vs_light_tier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "legal_nda_guard"
            (repo / "clause_analyzer").mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "pyproject.toml").write_text('[project]\nname = "legal-nda-guard"\n', encoding="utf-8")
            (repo / "README.md").write_text(
                "# NDA Clause Guard\n## Risk Rules\nDetects asymmetric indemnity caps in commercial contracts.\n",
                encoding="utf-8",
            )

            full_res = init_project(
                KIT_ROOT,
                repo,
                profile="claude-code",
                skills_dir=".claude/skills",
                tier="full",
                dry_run=False,
            )
            full_brief = full_res["brief_markdown"]
            self.assertIn("`clause_analyzer/`", full_brief)
            self.assertIn("NDA Clause Guard", full_brief)
            self.assertIn("asymmetric indemnity caps", full_brief)
            self.assertIn("run_replay.py", full_brief)  # S7: replay command passes only the task (stdin), grader stays outside
            self.assertIn("--grader-dir", full_brief)
            self.assertIn('claude -p', full_brief)
            self.assertNotIn('\\"', full_brief)
            self.assertIn("eval-benchmark.template.md", full_brief)
            self.assertIn("proactively propose 2–3 mechanically scorable", full_brief)

            light_res = init_project(
                KIT_ROOT,
                repo,
                profile="generic",
                tier="light",
                dry_run=False,
            )
            light_brief = light_res["brief_markdown"]
            self.assertIn("Adoption Tier: `light`", light_brief)
            self.assertIn("Deferred Until Needed", light_brief)
            self.assertIn("Status: Deferred (Light Tier)", light_brief)
            self.assertNotIn("claude ", light_brief.replace("claude-code", ""))
            self.assertTrue((repo / ".verifyrig" / "templates" / "eval-benchmark.template.md").is_file())
            ok_vr, errs_vr = validate_kit(repo / ".verifyrig")
            self.assertTrue(ok_vr, f"Expected installed .verifyrig to pass validate_kit: {errs_vr}")
            self.assertEqual(check_markdown_links(repo), [])

            with self.assertRaises(ValueError):
                init_project(KIT_ROOT, repo, profile="generic", tier="invalid-tier", dry_run=True)

    def test_detect_repository_profile_domain_signals(self) -> None:
        from init_project import detect_repository_profile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "web_product"
            for rel in ("src", "evals", "api", "node_modules/dep/evals"):
                (repo / rel).mkdir(parents=True)
            (repo / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest", "test:e2e": "playwright test"}, "dependencies": {"react": "18"}}),
                encoding="utf-8",
            )
            (repo / "playwright.config.ts").write_text("export default {}\n", encoding="utf-8")
            (repo / "src" / "App.tsx").write_text("export const App = () => null\n", encoding="utf-8")
            (repo / "api" / "openapi.yaml").write_text("openapi: 3.0.0\n", encoding="utf-8")
            signals = detect_repository_profile(repo)["domain_signals"]
            self.assertIn("playwright.config.ts", signals["ui_e2e"])
            self.assertIn("package.json script test:e2e", signals["ui_e2e"])
            self.assertIn("src/App.tsx", signals["frontend_ui"])
            self.assertEqual(signals["eval_benchmark"], ["evals/"])  # node_modules is not scanned
            self.assertEqual(signals["api_schema"], ["api/openapi.yaml"])

            bare = Path(tmp) / "bare"
            bare.mkdir()
            self.assertTrue(all(v == [] for v in detect_repository_profile(bare)["domain_signals"].values()))

    def test_init_project_brief_references_vs_gate_signals_and_kind_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "api_service"
            (repo / "api").mkdir(parents=True)
            (repo / "api" / "openapi.yaml").write_text("openapi: 3.0.0\n", encoding="utf-8")
            for tier in ("full", "light"):
                brief = init_project(KIT_ROOT, repo, profile="generic", tier=tier, dry_run=True)["brief_markdown"]
                self.assertIn("### Detected Domain Verification Signals", brief)
                self.assertIn("`api/openapi.yaml`", brief)
                self.assertIn(".verifyrig/scripts/vr.py gate --fast", brief)
                self.assertIn(".verifyrig/scripts/vr.py gate --full", brief)
                self.assertIn('"kind": "e2e"', brief)
                self.assertIn('"changed_glob"', brief)
                self.assertIn('"tier": "fast"', brief)
                self.assertIn("zero-test guard", brief)
                self.assertNotIn("quality_gate.py --repo-root", brief)

    def test_onboarding_prompt_matches_the_current_cli_and_gate_format(self) -> None:
        text = (KIT_ROOT / "templates" / "onboarding-prompt.md").read_text(encoding="utf-8")
        for phrase in ("vr.py gate --fast", "vr.py gate --full", "decision add --from", "`changed_glob`", "`kind`",
                       "add it at the first major feature"):
            self.assertIn(phrase, text)
        self.assertNotIn("--repo-root", text)
        self.assertNotIn("[[...], ...]", text)

    def test_trace_eval_documents_two_modes_and_ten_to_fifteen_trials(self) -> None:
        te_text = (KIT_ROOT / "skills" / "trace-eval" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Mode A", te_text)
        self.assertIn("Mode B", te_text)
        self.assertIn("10–15", te_text)
        self.assertIn("git worktree", te_text)
        self.assertIn("false-CONFIRMED rate", te_text)  # S7: metrics renamed, no Layer 2 score

    def test_quality_gate_runs_configured_python_and_fails_cleanly_on_missing_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "gate_cmd_repo"
            repo.mkdir()
            (repo / "docs" / "decisions").mkdir(parents=True)
            shutil.copy2(KIT_ROOT / "templates" / "decision-ledger.md", repo / "docs" / "decisions" / "decision-ledger.md")
            _init_git_repo(repo)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

            gates_dir = repo / ".verifyrig"
            gates_dir.mkdir()
            gates_path = gates_dir / "gates.json"
            gates_path.write_text(
                json.dumps({"quality_gate_commands": [["python", "-c", "print('ok')"]]}),
                encoding="utf-8",
            )
            ok, score, checks = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertTrue(ok)
            self.assertEqual(score, 100.0)
            self.assertTrue(any(c.name == "gate_cmd_1" and c.passed for c in checks))

            # `python3` is remapped to the running interpreter too (hand-written gates on Windows)
            self.assertEqual(quality_gate_mod._resolve_command(["python3", "-V"]), [sys.executable, "-V"])
            self.assertEqual(quality_gate_mod._resolve_command(["python", "-V"]), [sys.executable, "-V"])
            gates_path.write_text(
                json.dumps({"quality_gate_commands": [["python3", "-c", "print('ok')"]]}),
                encoding="utf-8",
            )
            ok3, _, checks3 = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertTrue(ok3)
            self.assertTrue(any(c.name == "gate_cmd_1" and c.passed for c in checks3))

            gates_path.write_text(
                json.dumps({"quality_gate_commands": [["definitely_missing_bin_xyz_999", "--version"]]}),
                encoding="utf-8",
            )
            ok_fail, score_fail, checks_fail = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertFalse(ok_fail)
            self.assertLess(score_fail, 85.0)
            missing_cmd = next(c for c in checks_fail if c.name == "gate_cmd_1")
            self.assertFalse(missing_cmd.passed)
            self.assertIn("executable error", missing_cmd.detail)

    def test_init_project_unittest_uses_start_dir_for_non_package_tests_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "py_unittest_repo"
            (repo / "tests").mkdir(parents=True)
            (repo / "pyproject.toml").write_text('[project]\nname = "u"\n', encoding="utf-8")
            # Intentionally NO tests/__init__.py
            (repo / "tests" / "test_sample.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            res = init_project(KIT_ROOT, repo, profile="generic", write_gates=True, dry_run=False)
            self.assertEqual(
                res["detected"]["candidate_commands"],
                [["python", "-m", "unittest", "discover", "-s", "tests", "-v"]],
            )
            _init_git_repo(repo)
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            ok, score, _ = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertTrue(ok)
            self.assertEqual(score, 100.0)

    # ---- zero-test false-pass guard (F8) ----

    @staticmethod
    def _shell_quote(path: str) -> str:
        return subprocess.list2cmdline([path]) if sys.platform == "win32" else shlex.quote(path)

    def _gate_repo(self, tmp: str, commands: list) -> Path:
        repo = Path(tmp) / "zero_repo"
        repo.mkdir()
        (repo / "docs" / "decisions").mkdir(parents=True)
        shutil.copy2(KIT_ROOT / "templates" / "decision-ledger.md", repo / "docs" / "decisions" / "decision-ledger.md")
        (repo / ".verifyrig").mkdir()
        (repo / ".verifyrig" / "gates.json").write_text(json.dumps({"quality_gate_commands": commands}), encoding="utf-8")
        _init_git_repo(repo)
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
        return repo

    def test_quality_gate_fails_unittest_that_ran_zero_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._gate_repo(tmp, [["python", "-m", "unittest", "discover", "-s", "tests", "-v"]])
            (repo / "tests").mkdir()  # empty: 0 tests (exit 0 on <3.12, exit 5 on 3.12+)
            ok, score, checks = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertFalse(ok)
            self.assertLess(score, 100.0)
            gate = next(c for c in checks if c.name == "gate_cmd_1")
            self.assertFalse(gate.passed)
            self.assertIn("executed 0 tests", gate.detail)

    def test_quality_gate_fails_ran_zero_tests_output_with_exit_zero(self) -> None:
        # Simulates Python <3.12 on any interpreter: "Ran 0 tests" with exit 0.
        res = quality_gate_mod._ran_zero_tests("unittest", 0, "\n----\nRan 0 tests in 0.000s\n\nOK\n")
        self.assertTrue(res)
        self.assertFalse(quality_gate_mod._ran_zero_tests("unittest", 0, "Ran 3 tests in 0.1s\n\nOK\n"))

    def test_quality_gate_fails_pytest_like_exit_five_and_allow_zero_tests_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stub_runner.py"
            stub.write_text("import sys\nprint('no tests ran in 0.01s')\nsys.exit(5)\n", encoding="utf-8")
            # Shell-style wrapper so the recognised `python -m pytest` shape is not required: use the bare
            # `pytest` executable name via a shim directory on PATH.
            shim_dir = Path(tmp) / "bin"
            shim_dir.mkdir()
            if sys.platform == "win32":
                shim = shim_dir / "pytest.cmd"
                shim.write_text(f"@echo off\r\n{self._shell_quote(sys.executable)} {self._shell_quote(str(stub))}\r\n", encoding="utf-8")
            else:
                shim = shim_dir / "pytest"
                shim.write_text(f"#!/bin/sh\nexec {self._shell_quote(sys.executable)} {self._shell_quote(str(stub))} \"$@\"\n", encoding="utf-8")
                shim.chmod(0o755)
            old_path = os.environ["PATH"]
            os.environ["PATH"] = f"{shim_dir}{os.pathsep}{old_path}"
            try:
                repo = self._gate_repo(tmp, [["pytest", "-q"]])
                ok, _, checks = quality_gate_mod.evaluate_gate(repo, static_only=False)
                self.assertFalse(ok)
                gate = next(c for c in checks if c.name == "gate_cmd_1")
                self.assertIn("executed 0 tests", gate.detail)

                (repo / ".verifyrig" / "gates.json").write_text(
                    json.dumps({"quality_gate_commands": [{"command": ["pytest", "-q"], "allow_zero_tests": True}]}),
                    encoding="utf-8",
                )
                ok2, score2, _ = quality_gate_mod.evaluate_gate(repo, static_only=False)
                self.assertTrue(ok2)
                self.assertEqual(score2, 100.0)
            finally:
                os.environ["PATH"] = old_path

    def test_test_runner_kind_scans_argv_tokens(self) -> None:
        kind = quality_gate_mod._test_runner_kind
        for cmd in (
            ["py", "-3", "-m", "pytest"],
            ["python", "-W", "error", "-m", "pytest"],
            ["uv", "run", "pytest"],
            ["poetry", "run", "pytest"],
            ["pytest.cmd", "-q"],
            ["C:\\Scripts\\pytest.exe"],
        ):
            self.assertEqual(kind(cmd), "pytest", cmd)
        for cmd in (["python", "-u", "-m", "unittest"], ["python", "-m", "coverage", "run", "-m", "unittest", "discover"]):
            self.assertEqual(kind(cmd), "unittest", cmd)
        self.assertIsNone(kind(["ruff", "check", "."]))

    def test_quality_gate_notes_unrecognised_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._gate_repo(tmp, [["python", "-c", "pass"]])
            ok, _, checks = quality_gate_mod.evaluate_gate(repo, static_only=False)
            gate = next(c for c in checks if c.name == "gate_cmd_1")
            self.assertTrue(gate.passed)
            self.assertIn("zero-test guard not applied (unrecognised runner)", gate.detail)

    def test_quality_gate_fails_malformed_entries(self) -> None:
        for bad in ({"comand": ["python", "-c", "pass"]}, [], "python -c pass", {"command": []}, {"command": "x"}):
            with tempfile.TemporaryDirectory() as tmp:
                repo = self._gate_repo(tmp, [["python", "-c", "pass"], bad])
                ok, _, checks = quality_gate_mod.evaluate_gate(repo, static_only=False)
                self.assertFalse(ok, bad)
                gate = next(c for c in checks if c.name == "gate_cmd_2")
                self.assertFalse(gate.passed)
                self.assertIn("quality_gate_commands[1] malformed", gate.detail)

    def test_quality_gate_surfaces_missing_runner_module_and_leaves_non_test_gates_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._gate_repo(
                tmp,
                [["python", "-m", "definitely_missing_runner_xyz"], ["python", "-m", "unittest", "no_such_module_xyz"]],
            )
            _, _, checks = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertNotIn("0 tests", next(c for c in checks if c.name == "gate_cmd_1").detail)
            self.assertIn("exit 1", next(c for c in checks if c.name == "gate_cmd_1").detail)
            self.assertEqual(quality_gate_mod._test_runner_kind(["python", "-m", "pytest"]), "pytest")
            self.assertEqual(quality_gate_mod._test_runner_kind(["python3", "-m", "unittest", "discover"]), "unittest")
            self.assertEqual(quality_gate_mod._test_runner_kind(["pytest"]), "pytest")
            self.assertIsNone(quality_gate_mod._test_runner_kind(["ruff", "check", "."]))
            gate2 = next(c for c in checks if c.name == "gate_cmd_2")
            self.assertFalse(gate2.passed)
            self.assertIn("No module named", gate2.detail)
            self.assertNotIn("No module named", next(c for c in checks if c.name == "gate_cmd_1").detail)

    def test_quality_gate_normal_unittest_project_still_scores_100(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._gate_repo(tmp, [["python", "-m", "unittest", "discover", "-s", "tests", "-v"]])
            (repo / "tests").mkdir()
            (repo / "tests" / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "tests"], cwd=repo, check=True, capture_output=True)
            ok, score, _ = quality_gate_mod.evaluate_gate(repo, static_only=False)
            self.assertTrue(ok)
            self.assertEqual(score, 100.0)

    def test_init_project_pytest_vs_unittest_detection(self) -> None:
        def cmds(files: dict[str, str]) -> list[list[str]]:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "proj"
                for rel, text in files.items():
                    f = repo / rel
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(text, encoding="utf-8")
                return init_project(KIT_ROOT, repo, profile="generic", dry_run=True)["detected"]["candidate_commands"]

        pytest_cmd = [["python", "-m", "pytest", "-q"]]
        unittest_cmd = [["python", "-m", "unittest", "discover", "-s", "tests", "-v"]]
        self.assertEqual(cmds({"tests/test_mod.py": "def test_x():\n    assert 1\n"}), pytest_cmd)
        self.assertEqual(cmds({"tests/test_mod.py": "import pytest\n"}), pytest_cmd)
        self.assertEqual(
            cmds({"tests/test_mod.py": "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"}),
            unittest_cmd,
        )
        self.assertEqual(
            cmds({"tests/test_mod.py": "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n",
                  "tests/conftest.py": ""}),
            pytest_cmd,
        )
        self.assertEqual(
            cmds({"tests/test_mod.py": "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n",
                  "pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-q'\n"}),
            pytest_cmd,
        )
        self.assertEqual(
            cmds({"tests/test_mod.py": "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n",
                  "requirements-dev.txt": "pytest>=7\n"}),
            pytest_cmd,
        )
        self.assertEqual(
            cmds({"tests/test_mod.py": "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n",
                  "setup.cfg": "[tool:pytest]\naddopts = -q\n"}),
            pytest_cmd,
        )


    def test_installer_excludes_pycache_and_skips_starter_gate_when_project_gate_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_kit = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, fake_kit, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            cache_dir = fake_kit / "templates" / "__pycache__"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "install_into_repo.cpython-314.pyc").write_bytes(b"pyc-bytes")

            repo = Path(tmp) / "existing_gate_repo"
            existing_gate = repo / "services" / "eval" / "scripts" / "quality_gate.py"
            existing_gate.parent.mkdir(parents=True, exist_ok=True)
            existing_gate.write_text("# existing project gate\n", encoding="utf-8")

            res = install_into_repo(fake_kit, repo, profile="antigravity", skills_dir=".agents/skills", dry_run=False)
            self.assertFalse((repo / ".verifyrig" / "quality_gate.py").exists())
            self.assertIn("services/eval/scripts/quality_gate.py", res["preserved"])
            self.assertTrue((repo / ".verifyrig" / "scripts" / "preflight.py").is_file())
            self.assertTrue((repo / ".verifyrig" / "scripts" / "vr.py").is_file())
            self.assertFalse((repo / ".verifyrig" / "scripts" / "run_replay.py").exists())
            self.assertFalse((repo / ".verifyrig" / "scripts" / "replay_report.py").exists())
            self.assertFalse((repo / ".verifyrig" / "scripts" / "sync_models.py").exists())
            leaked_pyc = list((repo / ".verifyrig").rglob("*.pyc")) + list((repo / ".verifyrig").rglob("__pycache__"))
            self.assertEqual(leaked_pyc, [])

            ok_vr, errs_vr = validate_kit(repo / ".verifyrig")
            self.assertTrue(ok_vr, f"Expected installed .verifyrig to pass validate_kit: {errs_vr}")

    def test_preflight_detects_hub_references_tests_and_active_ledger_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "preflight_repo"
            (repo / "frontend" / "lib").mkdir(parents=True)
            (repo / "frontend" / "components").mkdir(parents=True)
            (repo / "frontend" / "tests").mkdir(parents=True)
            (repo / "docs" / "decisions").mkdir(parents=True)

            (repo / "frontend" / "lib" / "types.ts").write_text("export interface ScoreData { title: string }\n", encoding="utf-8")
            (repo / "frontend" / "components" / "Widget.tsx").write_text(
                "import { ScoreData } from '../lib/types';\nexport function Widget() { return null; }\n",
                encoding="utf-8",
            )
            (repo / "frontend" / "components" / "Page.tsx").write_text(
                "import { Widget } from './Widget';\nexport function Page() { return Widget(); }\n",
                encoding="utf-8",
            )
            (repo / "frontend" / "tests" / "widget.test.mjs").write_text(
                "import { Widget } from '../components/Widget';\n",
                encoding="utf-8",
            )
            (repo / "docs" / "decisions" / "decision-ledger.md").write_text(
                "# Ledger\n\n| ID | Date | Decision | Status |\n|---|---|---|---|\n"
                "| D-001 | 2026-10-05 | Widget color must stay neutral | Active |\n"
                "| D-002 | 2026-10-05 | Old widget layout | Superseded by D-001 |\n"
                "| D-003 | 2026-10-06 | Old resolved rule | Resolved by D-001 |\n",
                encoding="utf-8",
            )

            leaf = analyze_preflight(repo, ["frontend/components/Widget.tsx"])
            self.assertFalse(leaf["hub_touched"])
            self.assertEqual(leaf["recommended_playbook"], "feature-light")
            self.assertIn("frontend/components/Page.tsx", leaf["reverse_references"])
            self.assertIn("frontend/tests/widget.test.mjs", leaf["candidate_tests"])
            dec_ids = [d["id"] for d in leaf["active_decisions"]]
            self.assertEqual(dec_ids, ["D-001"])

            hub = analyze_preflight(repo, ["frontend/lib/types.ts"])
            self.assertTrue(hub["hub_touched"])
            self.assertEqual(hub["recommended_playbook"], "feature-planned")
            self.assertIn("frontend/components/Widget.tsx", hub["reverse_references"])

    def test_run_replay_isolates_detached_worktrees_across_trials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "replay_repo"
            repo.mkdir()
            _init_git_repo(repo)
            (repo / "check.txt").write_text("clean\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True)

            dry = run_replay(repo, "HEAD", trials=2, verify_cmd=f"{_py_for_shell()} -c \"import pathlib; assert pathlib.Path('check.txt').exists()\"", dry_run=True)
            self.assertTrue(dry["dry_run"])

            # Mutate check.txt via agent_cmd in each trial; verify_cmd proves fresh worktree starts clean every trial
            res = run_replay(
                repo,
                "HEAD",
                trials=2,
                agent_cmd=f"{_py_for_shell()} -c \"import pathlib; p = pathlib.Path('dirty_marker.txt'); assert not p.exists(); p.write_text('trial')\"",
                verify_cmd=f"{_py_for_shell()} -c \"import pathlib; assert pathlib.Path('dirty_marker.txt').exists()\"",
            )
            self.assertEqual(res["passed_count"], 2)
            self.assertEqual(res["pass_at_1"], 1.0)
            self.assertEqual(res["pass_all_k"], 1.0)
            self.assertFalse((repo / "dirty_marker.txt").exists())

    def test_python_312_minimum_requirement_and_ci_matrix(self) -> None:
        import contextlib
        import io
        import run_replay as run_replay_mod
        import vr as vr_mod

        with contextlib.redirect_stderr(io.StringIO()) as buf:
            self.assertEqual(vr_mod._check_python_version((3, 11)), 3)
        self.assertIn("Python 3.12+ is required", buf.getvalue())
        self.assertIsNone(vr_mod._check_python_version((3, 12)))

        with contextlib.redirect_stderr(io.StringIO()) as buf2:
            self.assertEqual(run_replay_mod._check_python_version((3, 11)), 3)
        self.assertIn("Python 3.12+ is required", buf2.getvalue())
        self.assertIsNone(run_replay_mod._check_python_version((3, 12)))

        ci_text = (KIT_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('python-version: ["3.12"]', ci_text)
        self.assertNotIn('"3.11"', ci_text)
        self.assertNotIn('"3.9"', ci_text)
        self.assertNotIn("ubuntu-24.04", ci_text)

    def test_vr_reexecs_into_python312_when_invoked_by_older_python(self) -> None:
        import vr as vr_mod

        with tempfile.TemporaryDirectory() as td:
            search_dir = Path(td)
            # Symlink/wrapper named python3.14 inside search_dir so discovery works without PATH.
            if os.name == "nt":
                cand = search_dir / "python3.14.bat"
                cand.write_text(f'@"{sys.executable}" %*\r\n', encoding="utf-8")
            else:
                cand = search_dir / "python3.14"
                cand.symlink_to(sys.executable)

            found_env = vr_mod._find_python312(
                env={"VERIFYRIG_PYTHON": sys.executable, "PATH": ""},
                search_dirs=(),
            )
            self.assertEqual(found_env, sys.executable)

            found_dir = vr_mod._find_python312(env={"PATH": ""}, search_dirs=(search_dir,))
            self.assertIsNotNone(found_dir)
            self.assertEqual(os.path.normcase(found_dir), os.path.normcase(str(cand)))

            self.assertIsNone(vr_mod._find_python312(env={"PATH": ""}, search_dirs=()))

        stock_py3 = Path("/usr/bin/python3")
        if stock_py3.is_file():
            ver = subprocess.run(
                [str(stock_py3), "-c", "import sys; print(int(sys.version_info < (3, 12)))"],
                capture_output=True,
                text=True,
                check=False,
            )
            if ver.returncode == 0 and ver.stdout.strip() == "1":
                env = dict(os.environ, VERIFYRIG_PYTHON=sys.executable)
                env.pop("_VERIFYRIG_REEXEC", None)
                ok_proc = subprocess.run(
                    [str(stock_py3), str(KIT_ROOT / "scripts" / "vr.py"), "--help"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

                guard_env = dict(env, _VERIFYRIG_REEXEC="1")
                guard_proc = subprocess.run(
                    [str(stock_py3), str(KIT_ROOT / "scripts" / "vr.py"), "--help"],
                    env=guard_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(guard_proc.returncode, 3)
                self.assertIn("Python 3.12+ is required", guard_proc.stderr)

    def test_mutation_kill_orphan_skill_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            ghost = copy_root / "skills" / "ghost-skill" / "SKILL.md"
            ghost.parent.mkdir(parents=True)
            ghost.write_text(
                "---\ntype: skill\nname: ghost-skill\ndescription: Unused\naudience: [execution]\n"
                "read_when: Never\n---\n# Ghost\n",
                encoding="utf-8",
            )
            # Even if index.md mentions it, live wiring from AGENTS.md or playbooks/*.md is required.
            idx = copy_root / "index.md"
            idx.write_text(idx.read_text(encoding="utf-8") + "\n- [ghost-skill](skills/ghost-skill/SKILL.md)\n", encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant (orphan skill) survived validate_kit!")
            self.assertTrue(any("Orphan skill" in e and "ghost-skill" in e for e in errors), errors)

    def test_mutation_kill_missing_script_reference_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            pb = copy_root / "playbooks" / "ship.md"
            pb.write_text(
                pb.read_text(encoding="utf-8")
                + "\n```bash\npython3 .verifyrig/scripts/does_not_exist.py\npython3 scripts/<custom>.py\n```\n",
                encoding="utf-8",
            )
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant (missing script reference inside code fence) survived!")
            self.assertTrue(any("does_not_exist.py" in e for e in errors), errors)
            self.assertFalse(any("<custom>" in e for e in errors), errors)

    def test_mutation_kill_agents_router_exactly_90_lines_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            agents = copy_root / "AGENTS.md"
            lines = agents.read_text(encoding="utf-8").splitlines()
            lines.extend(f"<!-- pad {i} -->" for i in range(90 - len(lines)))
            self.assertEqual(len(lines), 90)
            agents.write_text("\n".join(lines) + "\n", encoding="utf-8")
            ok, errors = validate_kit(copy_root)
            self.assertFalse(ok, "Mutant (AGENTS.md == 90 lines) survived!")
            self.assertTrue(any("exceeds router budget" in e for e in errors), errors)

    def test_kit_version_matches_changelog_and_replay_shell_quote_avoids_list2cmdline(self) -> None:
        import re as _re
        import ast as _ast
        from verifyrig import KIT_VERSION

        changelog = (KIT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        m = _re.search(r"^##\s+\[([0-9]+\.[0-9]+\.[0-9]+)\]", changelog, _re.MULTILINE)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.group(1), KIT_VERSION)

        src = (KIT_ROOT / "scripts" / "run_replay.py").read_text(encoding="utf-8")
        tree = _ast.parse(src)
        for node in tree.body:
            if isinstance(node, _ast.FunctionDef) and node.name in ("_quote_shell_arg", "_quote_arg"):
                seg = _ast.get_source_segment(src, node) or ""
                self.assertNotIn("list2cmdline", seg)

    def test_preserve_profile_warns_when_legacy_profile_conflicts_with_kit_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "legacy_app"
            repo.mkdir()
            prof = repo / ".verifyrig" / "profile.yaml"
            prof.parent.mkdir(parents=True)
            legacy_text = (
                "harness: antigravity\n"
                "orchestration: native\n"
                "model_order: gemini-4-carbon-medium < gemini-4-neon-high\n"
                "effort_order: low < medium < high < xhigh\n"
                "verifier_strength:\n"
                "  gemini-4-carbon-medium: {medium: standard}\n"
                "tiers:\n"
                "  light: {model: gemini-4-hydrogen, effort: low}\n"
                "  standard: {model: gemini-4-carbon, effort: medium}\n"
                "  high: {model: gemini-4-neon, effort: high}\n"
                "roles:\n"
                "  reasoning: {tier: high}\n"
                "  execution: {tier: standard}\n"
                "  researcher: {tier: light}\n"
                "  verifier: {tier: required, cross_family: false}\n"
            )
            prof.write_text(legacy_text, encoding="utf-8")

            res_keep = install_into_repo(KIT_ROOT, repo, profile="antigravity", preserve_profile=True)
            self.assertEqual(prof.read_text(encoding="utf-8"), legacy_text)
            self.assertTrue(res_keep["warnings"], "expected conflict warning when preserving legacy v0.5 profile")
            self.assertIn("conflicts with kit default", res_keep["warnings"][0])
            self.assertIn("preserve-profile", res_keep["warnings"][0])

            res_migrate = install_into_repo(KIT_ROOT, repo, profile="antigravity", preserve_profile=False)
            self.assertEqual(res_migrate["warnings"], [])
            res_after = install_into_repo(KIT_ROOT, repo, profile="antigravity", preserve_profile=True)
            self.assertEqual(res_after["warnings"], [])

    def test_mutation_kill_python_hygiene_ast_checks(self) -> None:
        from validate_kit import check_python_hygiene

        self.assertEqual(check_python_hygiene(KIT_ROOT), [])
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "kit"
            shutil.copytree(KIT_ROOT, copy_root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".verifyrig"))
            (copy_root / "scripts" / "bad_net.py").write_text(
                "import urllib.request\ndef fetch(u):\n    return urllib.request.urlopen(u)\n",
                encoding="utf-8",
            )
            (copy_root / "scripts" / "verifyrig" / "bad_json.py").write_text(
                "import json\ndef f(raw):\n    obj = json.loads(raw)\n    return json.dumps(obj)\n",
                encoding="utf-8",
            )
            errs = check_python_hygiene(copy_root)
            self.assertTrue(any("bad_net.py" in e and "urlopen" in e for e in errs), errs)
            self.assertTrue(any("bad_json.py" in e and "parse_constant" in e for e in errs), errs)
            self.assertTrue(any("bad_json.py" in e and "allow_nan=False" in e for e in errs), errs)

    def test_installer_slims_optional_scripts_and_removes_stale_on_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "slim_app"
            repo.mkdir()
            res_default = install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False)
            self.assertEqual(res_default["removed"], [])
            scripts_dir = repo / ".verifyrig" / "scripts"
            self.assertTrue((scripts_dir / "vr.py").is_file())
            self.assertTrue((scripts_dir / "preflight.py").is_file())
            for opt in ("run_replay.py", "replay_report.py", "sync_models.py"):
                self.assertFalse((scripts_dir / opt).exists(), f"{opt} should be opt-in")

            # Opt-in install copies bench + sync scripts.
            install_into_repo(KIT_ROOT, repo, profile="antigravity", with_bench=True, with_sync=True, dry_run=False)
            for opt in ("run_replay.py", "replay_report.py", "sync_models.py"):
                self.assertTrue((scripts_dir / opt).is_file(), f"{opt} should be installed when requested")

            # Dry-run upgrade without opt-in flags plans removal without touching disk.
            res_dry = install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=True)
            self.assertEqual(
                sorted(res_dry["removed"]),
                [
                    ".verifyrig/scripts/replay_report.py",
                    ".verifyrig/scripts/run_replay.py",
                    ".verifyrig/scripts/sync_models.py",
                ],
            )
            self.assertTrue((scripts_dir / "run_replay.py").is_file())

            # Real upgrade without opt-in flags removes stale optional scripts cleanly.
            res_clean = install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False)
            self.assertEqual(sorted(res_clean["removed"]), sorted(res_dry["removed"]))
            for opt in ("run_replay.py", "replay_report.py", "sync_models.py"):
                self.assertFalse((scripts_dir / opt).exists())
            self.assertTrue((scripts_dir / "vr.py").is_file())
            self.assertTrue((scripts_dir / "preflight.py").is_file())
            ok_vr, errs_vr = validate_kit(repo / ".verifyrig")
            self.assertTrue(ok_vr, errs_vr)

    def test_dogfooding_markdown_link_skip_and_runner_vr_command(self) -> None:
        from verifyrig import runner

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "kit_clone"
            (wt / "scripts").mkdir(parents=True)
            (wt / "scripts" / "vr.py").write_text("# vr\n", encoding="utf-8")
            self.assertEqual(runner._vr_command(wt), "python3 scripts/vr.py")
            (wt / ".verifyrig" / "scripts").mkdir(parents=True)
            (wt / ".verifyrig" / "scripts" / "vr.py").write_text("# installed vr\n", encoding="utf-8")
            self.assertEqual(runner._vr_command(wt), "python3 .verifyrig/scripts/vr.py")

            # Runtime artifacts under .verifyrig/run/ must not trip check_markdown_links (repo root OR installed .verifyrig).
            brief = wt / ".verifyrig" / "run" / "abc123" / "brief.md"
            brief.parent.mkdir(parents=True)
            brief.write_text("See [broken](does-not-exist.md)\n", encoding="utf-8")
            self.assertEqual(check_markdown_links(wt), [])

            installed_repo = Path(tmp) / "installed_app"
            installed_repo.mkdir()
            install_into_repo(KIT_ROOT, installed_repo, profile="antigravity", dry_run=False)
            inst_brief = installed_repo / ".verifyrig" / "run" / "deadbeef" / "brief.md"
            inst_brief.parent.mkdir(parents=True)
            inst_brief.write_text("See [spec](docs/spec.md)\n", encoding="utf-8")
            ok_vr, errs_vr = validate_kit(installed_repo / ".verifyrig")
            self.assertTrue(ok_vr, errs_vr)


if __name__ == "__main__":
    unittest.main()
