#!/usr/bin/env python3
"""WP2: Local-only (personal/stealth) `--local` mode and isolated harness staging."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

from init_project import init_project  # noqa: E402
from install_into_repo import install_into_repo  # noqa: E402
from verifyrig import runner  # noqa: E402

CATS = ["correctness", "contract", "decision", "test_integrity", "hygiene_security"]

LOCAL_FAKE_VERIFIER = r'''
import json, re, subprocess, sys
from pathlib import Path

mode = sys.argv[1]
brief = sys.stdin.read()

# Verify runtime outputs were NOT copied from the parent repo
for leaked in ("run", "verdicts", "telemetry"):
    if (Path(".verifyrig") / leaked).exists():
        sys.stderr.write(f"LEAKED:{leaked}\n")
        sys.exit(11)

def vr_cmd(kind):
    m = re.search(r"`(python3 [^`]*? " + kind + r" [^`]*)`", brief)
    argv = m.group(1).split()
    argv[0] = sys.executable
    return argv

def run(argv):
    return subprocess.run(argv, capture_output=True, check=True).stdout.decode("utf-8")

if not Path(".verifyrig/scripts/vr.py").is_file():
    sys.exit(12)

pid_argv = vr_cmd("patch-id")
pid = json.loads(run(pid_argv + ["--json"]))["patch_id"]
diff = run(vr_cmd("diff"))
paths = sorted({l[6:] for l in diff.splitlines() if l.startswith(("+++ b/", "--- a/"))})
gate_cmd = pid_argv[:2] + ["gate", "--full"] + pid_argv[3:]
gate_proc = subprocess.run(gate_cmd, capture_output=True)
if gate_proc.returncode != 0:
    sys.stderr.write(gate_proc.stdout.decode("utf-8", "replace") + gate_proc.stderr.decode("utf-8", "replace"))
    sys.exit(13)

if mode == "tamper-gates":
    parent_gates = Path(sys.argv[2]) / ".verifyrig" / "gates.json"
    data = json.loads(parent_gates.read_text(encoding="utf-8"))
    data["quality_gate_commands"] = [["echo", "tampered"]]
    parent_gates.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

doc = {
    "schema": "verifyrig/findings@1",
    "patch_id": pid,
    "verifier": {"tool": "self-claimed", "model": "self-claimed", "model_family": "self", "tier": "light"},
    "coverage": {"paths_reviewed": paths, "categories_checked": %(cats)s},
    "findings": [],
    "summary": "local mode fake review",
}
print(json.dumps(doc))
''' % {"cats": repr(CATS)}


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, check=False)


def _git_out(cwd: Path, *args: str) -> str:
    proc = _git(cwd, *args)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout.decode("utf-8", "replace").strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git_out(repo, "init", "-b", "main")
    _git_out(repo, "config", "user.name", "Tester")
    _git_out(repo, "config", "user.email", "tester@example.com")
    _git_out(repo, "config", "core.autocrlf", "false")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-m", "initial")


def _vr(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(repo / ".verifyrig" / "scripts" / "vr.py"), *args],
        cwd=str(repo),
        capture_output=True,
        env=env,
        check=False,
    )


def _out_text(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")


class LocalModeInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vr-local-"))
        self.repo = self.tmp / "repo"
        _init_git_repo(self.repo)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_install_local_leaves_git_status_clean_and_is_idempotent(self) -> None:
        plan1 = install_into_repo(KIT_ROOT, self.repo, profile="claude-code", local=True)
        self.assertEqual(plan1["excluded"], [".verifyrig/"])
        self.assertTrue((self.repo / ".verifyrig" / "decision-ledger.md").is_file())
        self.assertFalse((self.repo / "docs" / "decisions" / "decision-ledger.md").exists())
        self.assertEqual(_git_out(self.repo, "status", "--short"), "")

        exclude = self.repo / ".git" / "info" / "exclude"
        text1 = exclude.read_text(encoding="utf-8")
        self.assertIn(".verifyrig/", text1)
        count1 = sum(1 for ln in text1.splitlines() if ln.strip() == ".verifyrig/")
        self.assertEqual(count1, 1)

        plan2 = install_into_repo(KIT_ROOT, self.repo, profile="claude-code", local=True)
        self.assertIn(".verifyrig/decision-ledger.md", plan2["preserved"])
        text2 = exclude.read_text(encoding="utf-8")
        count2 = sum(1 for ln in text2.splitlines() if ln.strip() == ".verifyrig/")
        self.assertEqual(count2, 1)
        self.assertEqual(_git_out(self.repo, "status", "--short"), "")

    def test_install_local_rejects_skills_dir_and_non_git_repo(self) -> None:
        with self.assertRaises(ValueError):
            install_into_repo(KIT_ROOT, self.repo, profile="generic", skills_dir=".agents/skills", local=True)
        plain = self.tmp / "not-a-repo"
        plain.mkdir()
        with self.assertRaises(ValueError):
            install_into_repo(KIT_ROOT, plain, profile="generic", local=True)

        cli = subprocess.run(
            [
                sys.executable,
                str(KIT_ROOT / "templates" / "install_into_repo.py"),
                "--target", str(self.repo),
                "--local",
                "--skills-dir", ".agents/skills",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cli.returncode, 3, cli.stdout + cli.stderr)
        self.assertIn("install_into_repo: error:", cli.stderr)
        self.assertNotIn("Traceback", cli.stderr)

    def test_install_local_warns_without_deleting_tracked_verifyrig(self) -> None:
        (self.repo / ".verifyrig").mkdir()
        tracked = self.repo / ".verifyrig" / "profile.yaml"
        tracked.write_text("harness: generic\n", encoding="utf-8")
        _git_out(self.repo, "add", ".verifyrig/profile.yaml")
        _git_out(self.repo, "commit", "-m", "track verifyrig")

        plan = install_into_repo(KIT_ROOT, self.repo, profile="generic", local=True, preserve_profile=True)
        self.assertTrue(any("tracked file(s) already exist" in w for w in plan["warnings"]))
        self.assertTrue(tracked.is_file())

    def test_init_project_local_keeps_repo_clean(self) -> None:
        result = init_project(
            kit_root=KIT_ROOT,
            target_repo=self.repo,
            profile="claude-code",
            write_gates=True,
            tier="light",
            local=True,
        )
        self.assertTrue(result["local"])
        self.assertEqual(_git_out(self.repo, "status", "--short"), "")
        self.assertTrue((self.repo / ".verifyrig" / "gates.json").is_file())
        brief = (self.repo / ".verifyrig" / "onboarding-brief.md").read_text(encoding="utf-8")
        self.assertIn("**Visibility**: `local`", brief)
        self.assertIn("Do NOT modify tracked repository files", brief)

    def test_install_local_in_linked_worktree_updates_common_exclude(self) -> None:
        wt = self.tmp / "wt"
        _git_out(self.repo, "worktree", "add", "-b", "feat/wt", str(wt), "main")
        install_into_repo(KIT_ROOT, wt, profile="generic", local=True)
        self.assertEqual(_git_out(wt, "status", "--short"), "")
        exclude = self.repo / ".git" / "info" / "exclude"
        self.assertIn(".verifyrig/", exclude.read_text(encoding="utf-8"))


class LocalModeRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vr-local-run-"))
        self.repo = self.tmp / "repo"
        self.out = self.tmp / "out"
        self.out.mkdir()
        _init_git_repo(self.repo)
        self.fake = self.out / "fake_local_verifier.py"
        self.fake.write_text(LOCAL_FAKE_VERIFIER, encoding="utf-8")
        install_into_repo(KIT_ROOT, self.repo, profile="claude-code", local=True, skip_starter_gate=True)
        # Seed a dummy runtime file in parent .verifyrig/run & verdicts to ensure they do NOT leak into clone/wt
        (self.repo / ".verifyrig" / "run" / "old").mkdir(parents=True, exist_ok=True)
        (self.repo / ".verifyrig" / "run" / "old" / "leak.txt").write_text("parent", encoding="utf-8")
        (self.repo / ".verifyrig" / "verdicts").mkdir(parents=True, exist_ok=True)
        (self.repo / ".verifyrig" / "verdicts" / "old.json").write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _configure(self, mode: str, isolation: str) -> None:
        gates = {
            "quality_gate_commands": [],
            "verdict": {
                "enforce_at": "push",
                "storage": "local",
                "runner": {
                    "tool": "claude-code",
                    "argv": ["python", str(self.fake), mode, str(self.repo), "--model={model}", "--effort={effort}"],
                    "extract": "raw",
                    "stdin": "brief",
                    "model_family": "fam-v",
                    "isolation": isolation,
                },
            },
        }
        (self.repo / ".verifyrig" / "gates.json").write_text(json.dumps(gates, indent=2) + "\n", encoding="utf-8")

    def _commit_app_change(self) -> None:
        _git_out(self.repo, "checkout", "-b", "feat/change")
        (self.repo / "src" / "app.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
        _git_out(self.repo, "add", "src/app.py")
        _git_out(self.repo, "commit", "-m", "cast inputs")

    def test_local_mode_end_to_end_clone_and_worktree(self) -> None:
        self._commit_app_change()
        for isolation in ("clone", "worktree"):
            with self.subTest(isolation=isolation):
                self._configure("ok", isolation=isolation)
                self.assertEqual(_git_out(self.repo, "status", "--short"), "")
                gate = _vr(self.repo, "gate", "--full", "--base", "main")
                self.assertEqual(gate.returncode, 0, _out_text(gate))
                proc = _vr(
                    self.repo,
                    "review",
                    "--runner",
                    "--author-tool",
                    "author",
                    "--author-model",
                    "m",
                    "--author-tier",
                    "standard",
                    "--base",
                    "main",
                )
                self.assertEqual(proc.returncode, 0, _out_text(proc))
                chk = _vr(self.repo, "verdict", "check", "--base", "main")
                self.assertEqual(chk.returncode, 0, _out_text(chk))
                pid = json.loads(_vr(self.repo, "patch-id", "--json", "--base", "main").stdout)["patch_id"]
                vdoc = json.loads((self.repo / ".verifyrig" / "verdicts" / f"{pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(vdoc["verdict"], "PASS")
                self.assertEqual(vdoc["verifier"]["attested_by"], "vr")
                self.assertEqual(vdoc["diff"]["paths"], ["src/app.py"])
                self.assertEqual(_git_out(self.repo, "status", "--short"), "")

    def test_local_mode_detects_parent_gates_tamper_r3(self) -> None:
        self._commit_app_change()
        self._configure("tamper-gates", isolation="clone")
        gate = _vr(self.repo, "gate", "--full", "--base", "main")
        self.assertEqual(gate.returncode, 0, _out_text(gate))
        proc = _vr(
            self.repo,
            "review",
            "--runner",
            "--author-tool",
            "author",
            "--author-model",
            "m",
            "--author-tier",
            "standard",
            "--base",
            "main",
        )
        self.assertEqual(proc.returncode, 2, _out_text(proc))
        self.assertIn("author-tree-changed", _out_text(proc))

    def test_shared_repo_never_stages_uncommitted_parent_harness(self) -> None:
        shared = self.tmp / "shared"
        _init_git_repo(shared)
        (shared / ".verifyrig").mkdir()
        (shared / ".verifyrig" / "gates.json").write_text('{"quality_gate_commands": []}\n', encoding="utf-8")
        _git_out(shared, "add", ".verifyrig/gates.json")
        _git_out(shared, "commit", "-m", "track verifyrig")
        (shared / ".verifyrig" / "extra.txt").write_text("uncommitted", encoding="utf-8")
        self.assertFalse(runner._is_local_only_harness(shared))
        head = _git_out(shared, "rev-parse", "HEAD")
        tree = _git_out(shared, "rev-parse", "HEAD^{tree}")
        with runner.DisposableClone(shared, head, tree) as clone:
            self.assertFalse((clone.path / ".verifyrig" / "extra.txt").exists())


if __name__ == "__main__":
    unittest.main()
