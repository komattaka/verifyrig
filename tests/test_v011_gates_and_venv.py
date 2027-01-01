#!/usr/bin/env python3
"""Regression tests for v0.11.0 P0-1 (empty-staged guard & --working-tree),
P0-2 (multi-runner zero-test guard, wrapper runner key, strict kind=test),
and P2-1 (virtualenv resolution & {python} token)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

TESTS = Path(__file__).resolve().parent
KIT_ROOT = TESTS.parent
VR = KIT_ROOT / "scripts" / "vr.py"
sys.path.insert(0, str(KIT_ROOT / "scripts"))

from init_project import detect_repository_profile, render_onboarding_brief  # noqa: E402
from verifyrig import gates, status  # noqa: E402

PY = sys.executable


def _run(args: List[str], cwd: Path, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ if env is None else env)
    full_env["GIT_AUTHOR_NAME"] = "Test"
    full_env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    full_env["GIT_COMMITTER_NAME"] = "Test"
    full_env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    return subprocess.run(args, cwd=str(cwd), env=full_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def _out(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout + proc.stderr).decode("utf-8", "replace")


class _RepoBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vr-v011-gates-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_repo(self, gates_doc: Optional[Dict[str, Any]] = None) -> Path:
        repo = self.tmp / f"repo-{len(list(self.tmp.iterdir()))}"
        repo.mkdir()
        _run(["git", "init", "-q", "-b", "main"], repo)
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        (repo / "docs" / "decisions").mkdir(parents=True)
        (repo / "docs" / "decisions" / "decision-ledger.md").write_text("## D-001 Base\n", encoding="utf-8")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / ".verifyrig").mkdir()
        (repo / ".verifyrig" / ".gitignore").write_text("run/\nverdicts/\ntelemetry/\n", encoding="utf-8")
        doc = gates_doc if gates_doc is not None else {"quality_gate_commands": []}
        (repo / ".verifyrig" / "gates.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        _run(["git", "add", "-A"], repo)
        _run(["git", "commit", "-q", "-m", "init"], repo)
        return repo

    def vr(self, repo: Path, *args: str, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return _run([PY, str(VR), *args], repo, env=env)


class EmptyStagedAndWorkingTreeTests(_RepoBase):
    def test_empty_staged_with_unstaged_edit_returns_inconclusive(self) -> None:
        repo = self.make_repo()
        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        proc = self.vr(repo, "gate", "--fast")
        self.assertEqual(proc.returncode, gates.EXIT_INCONCLUSIVE, _out(proc))
        text = _out(proc)
        self.assertIn("INCONCLUSIVE", text)
        self.assertIn("git add", text)
        self.assertIn("--working-tree", text)

    def test_empty_staged_with_untracked_file_returns_inconclusive(self) -> None:
        repo = self.make_repo()
        (repo / "new_file.py").write_text("y = 1\n", encoding="utf-8")
        proc = self.vr(repo, "gate", "--fast")
        self.assertEqual(proc.returncode, gates.EXIT_INCONCLUSIVE, _out(proc))
        self.assertIn("new_file.py", _out(proc))

    def test_pure_staged_deletion_with_unstaged_edit_is_not_blocked_as_empty(self) -> None:
        repo = self.make_repo()
        (repo / "obsolete.py").write_text("old = 1\n", encoding="utf-8")
        _run(["git", "add", "obsolete.py"], repo)
        _run(["git", "commit", "-q", "-m", "add obsolete"], repo)
        _run(["git", "rm", "-q", "obsolete.py"], repo)
        (repo / "app.py").write_text("x = 99\n", encoding="utf-8")
        proc = self.vr(repo, "gate", "--fast")
        self.assertEqual(proc.returncode, gates.EXIT_PASS, _out(proc))

    def test_clean_tree_fast_gate_still_passes(self) -> None:
        repo = self.make_repo()
        proc = self.vr(repo, "gate", "--fast")
        self.assertEqual(proc.returncode, gates.EXIT_PASS, _out(proc))

    def test_working_tree_detects_secret_and_test_weakening_in_unstaged_and_untracked(self) -> None:
        repo = self.make_repo()
        fake_key = "ghp_" + "A1b2C3d4E5f6" * 3
        (repo / "app.py").write_text(f'TOKEN = "{fake_key}"\n', encoding="utf-8")
        proc_sec = self.vr(repo, "gate", "--fast", "--working-tree")
        self.assertEqual(proc_sec.returncode, gates.EXIT_FAIL, _out(proc_sec))
        self.assertIn("secret_scan", _out(proc_sec))

        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "test_new.ts").write_text("it.skip('broken', () => {});\n", encoding="utf-8")
        proc_wk = self.vr(repo, "gate", "--fast", "--working-tree")
        self.assertEqual(proc_wk.returncode, gates.EXIT_FAIL, _out(proc_wk))
        self.assertIn("no_test_weakening", _out(proc_wk))
        self.assertIn("tier=fast, scope=working-tree", _out(proc_wk))

    def test_full_gate_rejects_working_tree_flag(self) -> None:
        repo = self.make_repo()
        proc = self.vr(repo, "gate", "--full", "--working-tree")
        self.assertEqual(proc.returncode, gates.EXIT_CONFIG, _out(proc))
        self.assertIn("--working-tree applies to --fast only", _out(proc))

    def test_status_warns_when_enforce_at_commit_without_hooks(self) -> None:
        repo = self.make_repo({"quality_gate_commands": [], "verdict": {"enforce_at": "commit"}})
        st = self.vr(repo, "status")
        self.assertEqual(st.returncode, 0, _out(st))
        self.assertIn("pre-commit hook is not installed", _out(st))
        st_json = self.vr(repo, "status", "--json")
        self.assertEqual(st_json.returncode, 0)
        payload = json.loads(st_json.stdout.decode("utf-8"))
        self.assertTrue(payload["hooks_warning"])

        # Fake an installed verifyrig shim -> warning clears
        shim = repo / ".git" / "hooks" / "pre-commit"
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("#!/usr/bin/python\n# verifyrig git hook shim v1\n", encoding="utf-8")
        st_after = self.vr(repo, "status", "--json")
        self.assertEqual(st_after.returncode, 0)
        self.assertIsNone(json.loads(st_after.stdout.decode("utf-8"))["hooks_warning"])


class MultiRunnerZeroTestGuardTests(_RepoBase):
    def _run_mocked(
        self,
        cmd: List[str],
        stdout: str,
        *,
        returncode: int = 0,
        stderr: str = "",
        kind: Optional[str] = None,
        runner: Optional[str] = None,
        allow_zero_tests: bool = False,
    ) -> gates.CheckResult:
        repo = self.tmp / "mock-repo"
        repo.mkdir(exist_ok=True)
        entry = gates.Entry(cmd, allow_zero_tests=allow_zero_tests, kind=kind, runner=runner)
        completed = subprocess.CompletedProcess(cmd, returncode, stdout.encode("utf-8"), stderr.encode("utf-8"))
        with mock.patch.object(gates.subprocess, "run", return_value=completed):
            return gates.run_entry(repo, "test_cmd", entry, [])

    def test_vitest_zero_and_ansi_pass_count(self) -> None:
        r_zero = self._run_mocked(["npx", "vitest", "run"], "No test files found, exiting with code 0\n")
        self.assertFalse(r_zero.passed, r_zero.detail)
        self.assertIn(gates.ZERO_TESTS_REASON, r_zero.detail)
        self.assertEqual(r_zero.tests_ran, 0)

        r_skip = self._run_mocked(["vitest", "run"], " Test Files  1 skipped (1)\n      Tests  2 skipped (2)\n")
        self.assertFalse(r_skip.passed, r_skip.detail)
        self.assertEqual(r_skip.tests_ran, 0)

        ansi_ok = "\x1b[32m Test Files \x1b[0m 2 passed (2)\n\x1b[32m      Tests \x1b[0m 7 passed | 1 skipped (8)\n"
        r_ok = self._run_mocked(["pnpm", "test"], ansi_ok)
        self.assertTrue(r_ok.passed, r_ok.detail)
        self.assertEqual(r_ok.tests_ran, 7)

    def test_jest_zero_and_pass_count(self) -> None:
        r_zero = self._run_mocked(["jest"], "No tests found, exiting with code 0\n")
        self.assertFalse(r_zero.passed, r_zero.detail)
        self.assertEqual(r_zero.tests_ran, 0)

        r_ok = self._run_mocked(
            ["yarn", "test"],
            "Test Suites: 2 passed, 2 total\nTests:       12 passed, 12 total\n",
        )
        self.assertTrue(r_ok.passed, r_ok.detail)
        self.assertEqual(r_ok.tests_ran, 12)

    def test_playwright_zero_and_pass_count(self) -> None:
        r_zero = self._run_mocked(["npx", "playwright", "test"], "Error: No tests found\n", returncode=0)
        self.assertFalse(r_zero.passed, r_zero.detail)
        self.assertEqual(r_zero.tests_ran, 0)

        r_ok = self._run_mocked(
            ["npx", "playwright", "test"],
            "Running 4 tests using 2 workers\n  4 passed (2.3s)\n",
        )
        self.assertTrue(r_ok.passed, r_ok.detail)
        self.assertEqual(r_ok.tests_ran, 4)

    def test_go_test_zero_and_evidence(self) -> None:
        r_zero = self._run_mocked(["go", "test", "./..."], "?   \texample.com/pkg\t[no test files]\n")
        self.assertFalse(r_zero.passed, r_zero.detail)
        self.assertEqual(r_zero.tests_ran, 0)

        r_warn = self._run_mocked(
            ["go", "test", "-run", "Nope", "."],
            "testing: warning: no tests to run\nPASS\nok  \texample.com/pkg\t0.002s\n",
        )
        self.assertTrue(r_warn.passed or False)  # package ok line is reported; ensure -v warning without pkg ok fails
        r_warn_only = self._run_mocked(
            ["go", "test", "-run", "Nope", "."],
            "testing: warning: no tests to run\nPASS\n",
        )
        self.assertFalse(r_warn_only.passed, r_warn_only.detail)
        self.assertEqual(r_warn_only.tests_ran, 0)

        r_v = self._run_mocked(
            ["go", "test", "-v", "./..."],
            "--- PASS: TestA (0.00s)\n--- PASS: TestB (0.00s)\nPASS\nok  \texample.com/pkg\t0.01s\n",
        )
        self.assertTrue(r_v.passed, r_v.detail)
        self.assertEqual(r_v.tests_ran, 2)

    def test_cargo_test_zero_and_multi_crate_sum(self) -> None:
        r_zero = self._run_mocked(
            ["cargo", "test"],
            "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n",
        )
        self.assertFalse(r_zero.passed, r_zero.detail)
        self.assertEqual(r_zero.tests_ran, 0)

        out = (
            "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n"
            "test result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s\n"
        )
        r_ok = self._run_mocked(["cargo", "test"], out)
        self.assertTrue(r_ok.passed, r_ok.detail)
        self.assertEqual(r_ok.tests_ran, 8)

    def test_wrapper_explicit_runner_catches_empty_output(self) -> None:
        res = self._run_mocked(["pnpm", "test"], "", kind="test", runner="vitest")
        self.assertFalse(res.passed, res.detail)
        self.assertIn(gates.ZERO_TESTS_REASON, res.detail)

    def test_unknown_and_conflicting_runner_rejected(self) -> None:
        e1, err1 = gates.normalize_entry({"command": ["pnpm", "test"], "runner": "mocha"})
        self.assertIsNone(e1)
        self.assertIn("unknown runner", err1)

        e2, err2 = gates.normalize_entry({"command": ["pytest", "-q"], "runner": "vitest"})
        self.assertIsNone(e2)
        self.assertIn("conflicts with command runner", err2)

    def test_node_test_runner_spec_tap_and_wrapper_detection(self) -> None:
        r_spec_zero = self._run_mocked(
            ["node", "--test", "tests/*.test.mjs"],
            "\u2139 tests 0\n\u2139 suites 0\n\u2139 pass 0\n\u2139 fail 0\n",
        )
        self.assertFalse(r_spec_zero.passed, r_spec_zero.detail)
        self.assertIn(gates.ZERO_TESTS_REASON, r_spec_zero.detail)
        self.assertEqual(r_spec_zero.tests_ran, 0)

        r_spec_ok = self._run_mocked(
            ["node", "--test", "tests/*.test.mjs"],
            "\u2139 tests 3\n\u2139 pass 3\n\u2139 fail 0\n",
        )
        self.assertTrue(r_spec_ok.passed, r_spec_ok.detail)
        self.assertEqual(r_spec_ok.tests_ran, 3)

        r_tap_zero = self._run_mocked(["npm", "test"], "# tests 0\n# pass 0\n# fail 0\n")
        self.assertFalse(r_tap_zero.passed, r_tap_zero.detail)
        self.assertEqual(r_tap_zero.tests_ran, 0)

        r_tap_ok = self._run_mocked(["npm", "test"], "# tests 4\n# pass 4\n# fail 0\n")
        self.assertTrue(r_tap_ok.passed, r_tap_ok.detail)
        self.assertEqual(r_tap_ok.tests_ran, 4)

        repo = self.tmp / "node-builtin"
        repo.mkdir()
        (repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "node --test tests/*.test.mjs"}}),
            encoding="utf-8",
        )
        det = detect_repository_profile(repo)
        self.assertEqual(
            det["recommended_runners"],
            [{"command": ["npm", "test"], "kind": "test", "runner": "node-test"}],
        )

    def test_status_vr_cmd_is_windows_aware(self) -> None:
        self.assertEqual(status._vr_cmd(windows=True), "py -3 .verifyrig/scripts/vr.py")
        self.assertEqual(status._vr_cmd(windows=False), "python3 .verifyrig/scripts/vr.py")
        with mock.patch.object(status.os, "name", "nt"):
            self.assertTrue(all(cmd.startswith("py -3 .verifyrig/scripts/vr.py ") for cmd in status._next(["--staged"])))
        with mock.patch.object(status.os, "name", "posix"):
            self.assertTrue(all(cmd.startswith("python3 .verifyrig/scripts/vr.py ") for cmd in status._next(["--staged"])))

    def test_init_project_emits_pnpm_and_recommended_runner_snippet(self) -> None:
        repo = self.tmp / "node-pnpm"
        repo.mkdir()
        (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
        (repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "vitest run"}}),
            encoding="utf-8",
        )
        det = detect_repository_profile(repo)
        self.assertIn(["pnpm", "test"], det["candidate_commands"])
        self.assertEqual(det["recommended_runners"], [{"command": ["pnpm", "test"], "kind": "test", "runner": "vitest"}])
        brief = render_onboarding_brief(repo, "generic", det, {"preserved": []}, tier="light")
        self.assertIn('"runner": "vitest"', brief)
        self.assertIn("vr.py review --prepare --spot --lens security", brief)


class PythonVenvResolutionTests(_RepoBase):
    def _make_fake_venv(self, root: Path, name: str) -> tuple[Path, Path]:
        vdir = root / name
        bdir = vdir / ("Scripts" if os.name == "nt" else "bin")
        bdir.mkdir(parents=True)
        (vdir / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
        exe_name = "python.exe" if os.name == "nt" else "python3"
        exe = bdir / exe_name
        shutil.copy2(sys.executable, exe)
        if os.name != "nt":
            exe.chmod(0o755)
        return vdir, exe

    def test_python_token_and_auto_detect_when_not_in_venv(self) -> None:
        repo = self.tmp / "venv-auto"
        repo.mkdir()
        _, venv_exe = self._make_fake_venv(repo, ".venv")
        with (
            mock.patch.object(gates.sys, "prefix", sys.base_prefix),
            mock.patch.dict(os.environ, {"VIRTUAL_ENV": "", "VERIFYRIG_GATE_PYTHON": ""}, clear=False),
        ):
            resolved, env = gates._prepare_command_env(["{python}", "-c", "pass"], repo_root=repo)
        self.assertEqual(Path(resolved[0]).resolve(), venv_exe.resolve())
        path_key = next(k for k in env if k.upper() == "PATH")
        self.assertTrue(env[path_key].startswith(str(venv_exe.parent)))

    def test_active_venv_is_not_overridden_by_repo_dot_venv(self) -> None:
        repo = self.tmp / "venv-active"
        repo.mkdir()
        self._make_fake_venv(repo, ".venv")
        with (
            mock.patch.object(gates.sys, "prefix", "/some/active/venv"),
            mock.patch.object(gates.sys, "base_prefix", "/system/python"),
            mock.patch.dict(os.environ, {"VERIFYRIG_GATE_PYTHON": ""}, clear=False),
        ):
            py_exe, _ = gates._resolve_python(repo)
        self.assertEqual(py_exe, sys.executable)

    def test_explicit_monorepo_venv_and_sys_override(self) -> None:
        repo = self.tmp / "venv-mono"
        repo.mkdir()
        _, backend_exe = self._make_fake_venv(repo, "backend/.venv")
        py_exe, bdir = gates._resolve_python(repo, "backend/.venv")
        self.assertEqual(Path(py_exe).resolve(), backend_exe.resolve())
        self.assertEqual(bdir.resolve(), backend_exe.parent.resolve())

        sys_exe, sys_bdir = gates._resolve_python(repo, "sys")
        self.assertEqual(sys_exe, sys.executable)
        self.assertIsNone(sys_bdir)

    def test_missing_explicit_python_fails_closed_exit_3(self) -> None:
        repo = self.make_repo(
            {
                "python": "does-not-exist/.venv",
                "quality_gate_commands": [{"command": ["{python}", "-c", "pass"], "tier": "fast"}],
            }
        )
        proc = self.vr(repo, "gate", "--fast")
        self.assertEqual(proc.returncode, gates.EXIT_CONFIG, _out(proc))
        self.assertIn("does not exist", _out(proc))


if __name__ == "__main__":
    unittest.main()
