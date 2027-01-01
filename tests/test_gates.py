#!/usr/bin/env python3
"""S2 two-tier Layer 1: tiers, changed_glob, PASS/FAIL model, per-worktree lock, clean tree, layer1.json."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import gates  # noqa: E402

VR = KIT_ROOT / "scripts" / "vr.py"
LEDGER = KIT_ROOT / "templates" / "decision-ledger.md"
PY = "python"  # the portable token the gate must resolve to the running interpreter


class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-s2-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.root = Path(self._tmp)
        home = self.root / "home"
        home.mkdir()
        gitconfig = home / ".gitconfig"
        gitconfig.write_bytes(
            b"[user]\n\tname = CI\n\temail = ci@example.com\n"
            b"[commit]\n\tgpgsign = false\n[core]\n\tautocrlf = false\n[init]\n\tdefaultBranch = main\n"
        )
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(
            {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(gitconfig),
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- helpers

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=str(cwd), env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"git {args}: {proc.stderr}")
        return proc.stdout.strip()

    def make_repo(self, config: Optional[dict] = None, name: str = "repo") -> Path:
        repo = self.root / name
        (repo / "docs" / "decisions").mkdir(parents=True)
        shutil.copy2(LEDGER, repo / "docs" / "decisions" / "decision-ledger.md")
        (repo / ".verifyrig").mkdir()
        (repo / ".verifyrig" / "gates.json").write_text(json.dumps(config or {}), encoding="utf-8")
        (repo / ".gitignore").write_text("__pycache__/\n.verifyrig/run/\n", encoding="utf-8")
        self.git(repo, "init", "-q")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-q", "-m", "base")
        return repo

    def commit_file(self, repo: Path, rel: str, text: str, msg: str = "change") -> None:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.git(repo, "add", rel)
        self.git(repo, "commit", "-q", "-m", msg)

    def vr(self, repo: Path, *args: str) -> Tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, str(VR), *args], cwd=str(repo), env=self.env, capture_output=True, text=True
        )
        return proc.returncode, proc.stdout, proc.stderr

    def set_config(self, repo: Path, config: dict, commit: bool = True) -> None:
        (repo / ".verifyrig" / "gates.json").write_text(json.dumps(config), encoding="utf-8")
        if commit:
            self.git(repo, "add", ".verifyrig/gates.json")
            self.git(repo, "commit", "-q", "-m", "gates")


class TierSemanticsTests(GateCase):
    def test_unknown_tier_and_unknown_key_are_fail_in_both_tiers(self) -> None:
        for bad in (
            {"command": [PY, "-c", "pass"], "tier": "nightly"},
            {"command": [PY, "-c", "pass"], "tier": 3},
            {"command": [PY, "-c", "pass"], "tier": "fast", "surprise": True},
            {"command": [PY, "-c", "pass"], "changed_glob": "*.py"},
        ):
            repo = self.make_repo({"quality_gate_commands": [bad]}, name="bad")
            self.git(repo, "checkout", "-q", "-b", "work")
            self.commit_file(repo, "a.txt", "x\n")
            rc_fast, out_fast, _ = self.vr(repo, "gate", "--fast")
            self.assertEqual(rc_fast, gates.EXIT_FAIL, (bad, out_fast))
            self.assertIn("malformed", out_fast)
            rc_full, out_full, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
            self.assertEqual(rc_full, gates.EXIT_FAIL, (bad, out_full))
            shutil.rmtree(str(repo), ignore_errors=True)

    def test_legacy_plain_entry_is_full_and_pre_commit_commands_are_fast(self) -> None:
        marker = "import pathlib; pathlib.Path('{}').write_text('ran')"
        repo = self.make_repo(
            {
                "quality_gate_commands": [[PY, "-c", marker.format("legacy.flag")]],
                "pre_commit_commands": [[PY, "-c", marker.format("precommit.flag")]],
            }
        )
        rc, out, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        self.assertTrue((repo / "precommit.flag").is_file())
        self.assertFalse((repo / "legacy.flag").exists(), "a plain list entry is tier full, not fast")
        (repo / "precommit.flag").unlink()
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        self.assertTrue((repo / "legacy.flag").is_file())
        self.assertTrue((repo / "precommit.flag").is_file())

    def test_python_token_resolves_in_fast(self) -> None:
        script = "import sys; open('exe.txt', 'w').write(sys.executable)"
        repo = self.make_repo({"quality_gate_commands": [{"command": [PY, "-c", script], "tier": "fast"}]})
        rc, out, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        used = (repo / "exe.txt").read_text(encoding="utf-8")
        self.assertEqual(os.path.normcase(os.path.realpath(used)), os.path.normcase(os.path.realpath(sys.executable)))
        self.assertEqual(gates._resolve_command(["python3", "-V"]), [sys.executable, "-V"])

    def test_fast_changed_glob_and_changed_expansion(self) -> None:
        dump = "import sys, json; open('args.json', 'w').write(json.dumps(sys.argv[1:]))"
        repo = self.make_repo(
            {"quality_gate_commands": [
                {"command": [PY, "-c", dump, "{changed}"], "tier": "fast", "changed_glob": ["*.py"]},
            ]}
        )
        (repo / "notes.txt").write_text("n\n", encoding="utf-8")
        self.git(repo, "add", "notes.txt")
        rc, out, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        self.assertIn("skipped", out)
        self.assertFalse((repo / "args.json").exists(), "no staged path matches *.py")
        (repo / "src").mkdir()
        (repo / "src" / "m.py").write_text("x = 1\n", encoding="utf-8")
        self.git(repo, "add", "src/m.py")
        rc, out, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        self.assertEqual(json.loads((repo / "args.json").read_text(encoding="utf-8")), ["src/m.py"])

    def test_changed_falls_back_to_no_substitution_above_limit(self) -> None:
        paths = ["p" * 100] * 81
        self.assertEqual(gates.expand_changed(["t", "{changed}"], paths[:2]), ["t", *paths[:2]])
        self.assertEqual(gates.expand_changed(["t", "{changed}"], paths), ["t"])
        self.assertEqual(gates.expand_changed(["t"], paths), ["t"])

    def test_fast_scans_block_secret_and_weakening_before_commands(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [{"command": [PY, "-c", "open('ran.flag','w')"], "tier": "fast"}]})
        token = "sk-" + "a1" * 12  # assembled so this file holds no literal token
        (repo / "cfg.py").write_text(f'KEY = "{token}"\n', encoding="utf-8")
        self.git(repo, "add", "cfg.py")
        rc, out, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_FAIL)
        self.assertIn("Secret scan", out)
        self.assertFalse((repo / "ran.flag").exists())
        self.git(repo, "rm", "-q", "-f", "cfg.py")
        (repo / "t.py").write_text("import unittest\n@unittest.skip('x')\ndef t(): pass\n", encoding="utf-8")
        self.git(repo, "add", "t.py")
        rc, out, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_FAIL)
        self.assertIn("test skip decorator", out)

    def test_failing_command_is_fail_and_legacy_score_is_only_informational(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "import sys; sys.exit(3)"]]})
        ok, score, checks = gates.evaluate_gate(repo, static_only=False)
        self.assertFalse(ok)
        self.assertLess(score, 85.0)
        self.assertFalse(next(c for c in checks if c.name == "gate_cmd_1").passed)
        self.assertFalse(hasattr(checks[0], "score"))


class EntryKindTests(GateCase):
    """``kind`` labels a custom command; it must never switch off the zero-test guard of a recognised runner."""

    def run_kind_entry(self, command: List[str], kind: Optional[str], **extra: object) -> gates.CheckResult:
        raw: dict = {"command": command, **extra}
        if kind is not None:
            raw["kind"] = kind
        entry, err = gates.normalize_entry(raw)
        self.assertEqual(err, "", raw)
        assert entry is not None
        return gates.run_entry(self.root, "gate_cmd_1", entry, [])

    def test_the_four_valid_kinds_are_accepted(self) -> None:
        self.assertEqual(gates.ENTRY_KINDS, ("test", "e2e", "quality_gate", "check"))
        for kind in gates.ENTRY_KINDS:
            entry, err = gates.normalize_entry({"command": [PY, "-c", "pass"], "kind": kind})
            self.assertEqual(err, "", kind)
            assert entry is not None
            self.assertEqual(entry.kind, kind)

    def test_kind_is_optional_and_defaults_to_none(self) -> None:
        entry, err = gates.normalize_entry({"command": [PY, "-c", "pass"]})
        self.assertEqual(err, "")
        assert entry is not None
        self.assertIsNone(entry.kind)
        plain, err = gates.normalize_entry([PY, "-c", "pass"])
        self.assertEqual(err, "")
        assert plain is not None
        self.assertIsNone(plain.kind)

    def test_unknown_kind_is_rejected(self) -> None:
        for bad in ("smoke", "E2E", "", "e2e ", None, 3, ["e2e"], {"e2e": True}, True):
            entry, err = gates.normalize_entry({"command": [PY, "-c", "pass"], "kind": bad})
            self.assertIsNone(entry, bad)
            self.assertIn("unknown kind", err, bad)

    def test_unknown_kind_is_fail_in_both_tiers(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [{"command": [PY, "-c", "pass"], "tier": "fast", "kind": "smoke"}]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        rc_fast, out_fast, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc_fast, gates.EXIT_FAIL, out_fast)
        self.assertIn("malformed", out_fast)
        self.assertIn("unknown kind", out_fast)
        rc_full, out_full, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc_full, gates.EXIT_FAIL, out_full)
        self.assertIn("unknown kind", out_full)

    def test_custom_e2e_script_has_no_unrecognised_runner_note(self) -> None:
        res = self.run_kind_entry([PY, "-c", "pass"], "e2e")
        self.assertTrue(res.passed, res.detail)
        self.assertNotIn("unrecognised runner", res.detail)
        self.assertIn("kind=e2e (zero-test guard not applied)", res.detail)

    def test_custom_quality_gate_script_has_no_unrecognised_runner_note(self) -> None:
        res = self.run_kind_entry([PY, "-c", "pass"], "quality_gate")
        self.assertTrue(res.passed, res.detail)
        self.assertNotIn("unrecognised runner", res.detail)
        self.assertIn("kind=quality_gate (zero-test guard not applied)", res.detail)

    def test_custom_check_script_has_no_unrecognised_runner_note(self) -> None:
        res = self.run_kind_entry([PY, "-c", "pass"], "check")
        self.assertNotIn("unrecognised runner", res.detail)
        self.assertIn("kind=check (zero-test guard not applied)", res.detail)

    def test_custom_command_without_kind_keeps_unrecognised_runner_note(self) -> None:
        res = self.run_kind_entry([PY, "-c", "pass"], None)
        self.assertTrue(res.passed, res.detail)
        self.assertIn("zero-test guard not applied (unrecognised runner)", res.detail)

    def test_custom_command_with_kind_test_fails_without_runner_unless_allowed(self) -> None:
        res = self.run_kind_entry([PY, "-c", "pass"], "test")
        self.assertFalse(res.passed, res.detail)
        self.assertIn("kind=test requires a recognised test runner", res.detail)
        allowed = self.run_kind_entry([PY, "-c", "pass"], "test", allow_zero_tests=True)
        self.assertTrue(allowed.passed, allowed.detail)
        self.assertIn("allowed by allow_zero_tests", allowed.detail)

    def test_custom_script_with_kind_still_fails_on_nonzero_exit(self) -> None:
        for kind in ("e2e", "quality_gate", "check"):
            res = self.run_kind_entry([PY, "-c", "import sys; sys.exit(1)"], kind)
            self.assertFalse(res.passed, kind)
            self.assertIn("exit 1", res.detail)

    def test_unittest_with_kind_quality_gate_is_still_zero_test_guarded(self) -> None:
        empty = self.root / "no_tests"
        empty.mkdir()
        command = [PY, "-m", "unittest", "discover", "-s", "no_tests"]
        baseline = self.run_kind_entry(command, None)
        self.assertFalse(baseline.passed, baseline.detail)
        self.assertIn(gates.ZERO_TESTS_REASON, baseline.detail)
        for kind in gates.ENTRY_KINDS:
            res = self.run_kind_entry(command, kind)
            self.assertFalse(res.passed, (kind, res.detail))
            self.assertIn(gates.ZERO_TESTS_REASON, res.detail)
            self.assertNotIn("kind=", res.detail)
            self.assertEqual(res.exit, baseline.exit)

    def test_unittest_with_kind_quality_gate_and_real_tests_passes_and_counts(self) -> None:
        suite = self.root / "has_tests"
        suite.mkdir()
        (suite / "test_ok.py").write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        res = self.run_kind_entry([PY, "-m", "unittest", "discover", "-s", "has_tests"], "quality_gate")
        self.assertTrue(res.passed, res.detail)
        self.assertEqual(res.tests_ran, 1)

    def test_pytest_with_kind_e2e_is_still_zero_test_guarded(self) -> None:
        for output, code in (("no tests ran in 0.01s", 5), ("collected 0 items", 0), ("", 5)):
            completed = subprocess.CompletedProcess(["pytest"], code, stdout=output.encode(), stderr=b"")
            for kind in (None, *gates.ENTRY_KINDS):
                with mock.patch.object(gates.subprocess, "run", return_value=completed):
                    res = self.run_kind_entry(["pytest", "-q"], kind)
                self.assertFalse(res.passed, (kind, output, res.detail))
                self.assertIn(gates.ZERO_TESTS_REASON, res.detail)
                self.assertNotIn("kind=", res.detail)

    def test_pytest_with_kind_e2e_and_allow_zero_tests_is_the_only_opt_out(self) -> None:
        completed = subprocess.CompletedProcess(["pytest"], 5, stdout=b"no tests ran", stderr=b"")
        with mock.patch.object(gates.subprocess, "run", return_value=completed):
            res = self.run_kind_entry(["pytest", "-q"], "e2e", allow_zero_tests=True)
        self.assertTrue(res.passed, res.detail)
        self.assertIn("allowed by allow_zero_tests", res.detail)

    def test_kind_e2e_in_a_full_gate_run_cannot_hide_a_zero_test_runner(self) -> None:
        repo = self.make_repo(
            {"quality_gate_commands": [{"command": [PY, "-m", "unittest", "discover", "-s", "empty"], "kind": "e2e"}]}
        )
        self.git(repo, "checkout", "-q", "-b", "work")
        (repo / "empty").mkdir()
        self.commit_file(repo, "a.txt", "x\n")
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_FAIL, out)
        self.assertIn(gates.ZERO_TESTS_REASON, out)


class FullGateTests(GateCase):
    def test_clean_tree_hint_is_scope_aware(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "pass"]]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        rc, _, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, err)
        self.assertIn("commit or stash", err)
        self.assertNotIn("git add", err)
        rc, out, err = self.vr(repo, "gate", "--full", "--staged")
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, err)
        self.assertIn("a.txt", out)
        self.assertIn("git add -A", err)
        self.assertIn("git stash push -u", err)
        self.assertNotIn("commit or stash", err)
        self.git(repo, "add", "-A")
        rc, out, err = self.vr(repo, "gate", "--full", "--staged")
        self.assertEqual(rc, gates.EXIT_PASS, out + err)

    def test_dirty_tree_makes_full_inconclusive(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "pass"]]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")  # unstaged edit to a tracked file
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, out)
        self.assertIn("clean tree", out)
        self.assertFalse((repo / ".verifyrig" / "run").exists(), "no layer1.json for an inconclusive run")
        self.git(repo, "checkout", "--", "a.txt")
        (repo / "stray.txt").write_text("untracked\n", encoding="utf-8")  # untracked counts in the range scope
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, out)

    def test_staged_scope_needs_no_unstaged_tracked_edits_but_allows_staged(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "pass"]]})
        self.commit_file(repo, "a.txt", "one\n")
        (repo / "a.txt").write_text("two\n", encoding="utf-8")
        self.git(repo, "add", "a.txt")
        rc, out, _ = self.vr(repo, "gate", "--full", "--staged")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        (repo / "a.txt").write_text("three\n", encoding="utf-8")  # now an unstaged edit on top
        rc, out, _ = self.vr(repo, "gate", "--full", "--staged")
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, out)

    def test_full_pass_writes_layer1_json_bound_to_patch_id(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "print('ok')"], {"command": [PY, "-c", "pass"], "tier": "fast"}]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_PASS, out)
        _, pid_out, _ = self.vr(repo, "patch-id", "--base", "HEAD~1", "--json")
        patch_id = json.loads(pid_out)["patch_id"]
        doc = json.loads((repo / ".verifyrig" / "run" / patch_id / "layer1.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["patch_id"], patch_id)
        self.assertEqual(doc["tier"], "full")
        self.assertIs(doc["passed"], True)
        self.assertIs(doc["clean_tree"], True)
        self.assertEqual(len(doc["results"]), 2, "full runs every entry, fast ones included")
        self.assertEqual(
            doc["gates_sha256"],
            __import__("hashlib").sha256((repo / ".verifyrig" / "gates.json").read_bytes()).hexdigest(),
        )

    def test_full_failure_is_recorded_as_failed(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "import sys; sys.exit(1)"]]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_FAIL, out)
        files = list((repo / ".verifyrig" / "run").glob("*/layer1.json"))
        self.assertEqual(len(files), 1)
        self.assertIs(json.loads(files[0].read_text(encoding="utf-8"))["passed"], False)

    def test_command_that_edits_tracked_files_is_inconclusive(self) -> None:
        edit = "open('a.txt', 'w').write('mutated')"
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", edit]]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        rc, out, _ = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, out)

    def test_unresolvable_base_is_a_config_error(self) -> None:
        repo = self.make_repo({})
        rc, _, err = self.vr(repo, "gate", "--full")
        self.assertEqual(rc, gates.EXIT_CONFIG, err)

    def test_legacy_quality_gate_shim_main_runs_the_full_gate(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "pass"]]})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "a.txt", "x\n")
        proc = subprocess.run(
            [sys.executable, str(KIT_ROOT / "templates" / "quality_gate.template.py"),
             "--repo-root", str(repo), "--base-ref", "HEAD~1", "--threshold", "85"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, gates.EXIT_PASS, proc.stdout + proc.stderr)
        self.assertIn("deprecated", proc.stdout)

    def test_staged_under_enforce_at_push_emits_routing_link_note(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [[PY, "-c", "pass"]], "verdict": {"enforce_at": "push"}})
        (repo / "x.txt").write_text("1\n", encoding="utf-8")
        self.git(repo, "add", "x.txt")
        rc, _, err = self.vr(repo, "gate", "--full", "--staged")
        self.assertEqual(rc, gates.EXIT_PASS, err)
        self.assertIn("vr routing link", err)

        (repo / ".verifyrig" / "gates.json").write_text(
            json.dumps({"quality_gate_commands": [[PY, "-c", "pass"]], "verdict": {"enforce_at": "commit"}}),
            encoding="utf-8",
        )
        self.git(repo, "add", ".verifyrig/gates.json")
        rc2, _, err2 = self.vr(repo, "gate", "--full", "--staged")
        self.assertEqual(rc2, gates.EXIT_PASS, err2)
        self.assertNotIn("--staged under verdict.enforce_at=push", err2)


class LockTests(GateCase):
    def test_concurrent_gate_in_same_worktree_waits_then_reports_busy(self) -> None:
        repo = self.make_repo({"lock_wait_seconds": 0.5})
        with gates.gate_lock(gates.git_dir(repo), 1):
            start = time.monotonic()
            rc, out, _ = self.vr(repo, "gate", "--fast")
            waited = time.monotonic() - start
        self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, out)
        self.assertIn("busy", out)
        self.assertGreaterEqual(waited, 0.4, "the second gate must wait before giving up")
        rc, out, _ = self.vr(repo, "gate", "--fast")  # released: runs
        self.assertEqual(rc, gates.EXIT_PASS, out)

    def test_gate_in_another_worktree_is_not_blocked(self) -> None:
        repo = self.make_repo({"lock_wait_seconds": 0.5})
        other = self.root / "wt2"
        self.git(repo, "worktree", "add", "-q", "-b", "other", str(other))
        self.assertNotEqual(gates.git_dir(repo), gates.git_dir(other))
        with gates.gate_lock(gates.git_dir(repo), 1):
            rc, out, _ = self.vr(other, "gate", "--fast")
            self.assertEqual(rc, gates.EXIT_PASS, out)
            rc, out, _ = self.vr(repo, "gate", "--fast")
            self.assertEqual(rc, gates.EXIT_INCONCLUSIVE, out)

    def test_lock_is_released_when_the_holder_exits(self) -> None:
        repo = self.make_repo({})
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
             "from verifyrig import gates\n"
             "with gates.gate_lock(gates.git_dir(Path(sys.argv[2])), 1):\n"
             "    print('held', flush=True)\n"
             "    sys.stdin.readline()\n",
             str(KIT_ROOT / "scripts"), str(repo)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            with self.assertRaises(gates.GateBusy):
                with gates.gate_lock(gates.git_dir(repo), 0.2):
                    pass
        finally:
            holder.stdin.write("\n")
            holder.stdin.flush()
            holder.wait(timeout=30)
            holder.stdin.close()
            holder.stdout.close()
        with gates.gate_lock(gates.git_dir(repo), 0.2):  # stale lock file left behind: still acquirable
            pass

    def test_changed_glob_double_star_matches_zero_and_nested_dirs(self) -> None:
        dump = "import sys, json; open('args.json', 'a').write(json.dumps(sys.argv[1:]) + '\\n')"
        repo = self.make_repo(
            {"quality_gate_commands": [{"command": [PY, "-c", dump, "{changed}"], "tier": "fast", "changed_glob": ["src/**/*.py"]}]}
        )
        (repo / "src").mkdir()
        (repo / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src" / "sub").mkdir()
        (repo / "src" / "sub" / "nested.py").write_text("y = 2\n", encoding="utf-8")
        (repo / "other").mkdir()
        (repo / "other" / "skip.py").write_text("z = 3\n", encoding="utf-8")
        self.git(repo, "add", "src/main.py", "src/sub/nested.py", "other/skip.py")
        rc, out, err = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc, gates.EXIT_PASS, (out, err))
        lines = [json.loads(line) for line in (repo / "args.json").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sorted(lines[0]), ["src/main.py", "src/sub/nested.py"])

    def test_run_entry_strips_inherited_git_hook_env_vars(self) -> None:
        outer = self.make_repo({}, name="outer")
        script = (
            "import pathlib, subprocess, tempfile\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    p = pathlib.Path(d) / 'r'\n"
            "    p.mkdir()\n"
            "    subprocess.run(['git', 'init'], cwd=p, check=True)\n"
            "    subprocess.run(['git', 'config', 'user.email', 'leak@example.com'], cwd=p, check=True)\n"
            "    subprocess.run(['git', 'config', 'user.name', 'Leak'], cwd=p, check=True)\n"
            "    (p / 'a.txt').write_text('hi\\n')\n"
            "    subprocess.run(['git', 'add', 'a.txt'], cwd=p, check=True)\n"
            "    subprocess.run(['git', 'commit', '-m', 'init'], cwd=p, check=True)\n"
        )
        entry = gates.Entry(command=[sys.executable, "-c", script], tier="fast")
        with mock.patch.dict(
            os.environ,
            {
                "GIT_DIR": str(outer / ".git"),
                "GIT_INDEX_FILE": str(outer / ".git" / "index"),
                "GIT_WORK_TREE": str(outer),
            },
        ):
            res = gates.run_entry(outer, "temp_git_test", entry, [])
        self.assertTrue(res.passed, res.output or res.detail)
        cfg = (outer / ".git" / "config").read_text(encoding="utf-8")
        self.assertNotIn("bare = true", cfg)
        self.assertNotIn("leak@example.com", cfg)

    def test_bypass_scan_exempts_self_exempt_files_and_flags_others(self) -> None:
        repo = self.make_repo({})
        exempt = repo / ".verifyrig" / "scripts" / "verifyrig" / "gates.py"
        exempt.parent.mkdir(parents=True, exist_ok=True)
        exempt.write_text('MARKER = "--no-verify"\n', encoding="utf-8")
        self.git(repo, "add", ".verifyrig/scripts/verifyrig/gates.py")
        rc_ok, out_ok, err_ok = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc_ok, gates.EXIT_PASS, (out_ok, err_ok))

        bad = repo / "src" / "tool.py"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text('CMD = ["git", "commit", "--no-verify"]\n', encoding="utf-8")
        self.git(repo, "add", "src/tool.py")
        rc_fail, out_fail, _ = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc_fail, gates.EXIT_FAIL, out_fail)
        self.assertIn("bypass_scan", out_fail)

    def test_failed_gate_writes_full_log_and_prints_head_and_tail_summary(self) -> None:
        noisy = "import sys; print('\\n'.join(f'LINE {i:02d} ' + 'x'*55 for i in range(1, 61))); sys.exit(1)"
        repo = self.make_repo(
            {
                "quality_gate_commands": [{"command": [PY, "-c", noisy], "tier": "fast"}],
            }
        )
        rc_fast, out_fast, err_fast = self.vr(repo, "gate", "--fast")
        self.assertEqual(rc_fast, gates.EXIT_FAIL, (out_fast, err_fast))
        self.assertIn("LINE 01", out_fast)
        self.assertIn("LINE 10", out_fast)
        self.assertIn("lines omitted", out_fast)
        self.assertIn("LINE 60", out_fast)
        self.assertIn("full output: .verifyrig/run/fast/gate-", out_fast)
        fast_logs = list((repo / ".verifyrig" / "run" / "fast").glob("gate-*.log"))
        self.assertEqual(len(fast_logs), 1)
        fast_log_text = fast_logs[0].read_text(encoding="utf-8")
        self.assertIn("LINE 01", fast_log_text)
        self.assertIn("LINE 30", fast_log_text)
        self.assertIn("LINE 60", fast_log_text)

        rc_full, out_full, err_full = self.vr(repo, "gate", "--full", "--base", "main")
        self.assertEqual(rc_full, gates.EXIT_FAIL, (out_full, err_full))
        self.assertIn("LINE 01", out_full)
        self.assertIn("lines omitted", out_full)
        self.assertIn("LINE 60", out_full)
        self.assertIn("full output: .verifyrig/run/", out_full)
        full_logs = [p for p in (repo / ".verifyrig" / "run").glob("*/gate-*.log") if p.parent.name != "fast"]
        self.assertTrue(full_logs)
        full_log_text = full_logs[0].read_text(encoding="utf-8")
        self.assertIn("LINE 01", full_log_text)
        self.assertIn("LINE 30", full_log_text)
        self.assertIn("LINE 60", full_log_text)


if __name__ == "__main__":
    unittest.main()
