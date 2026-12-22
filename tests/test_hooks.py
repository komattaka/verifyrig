#!/usr/bin/env python3
"""S4 enforcement: git hook shims, `vr hook pre-commit|pre-push`, `vr ci` (design v0.5 §3.4).

Every test uses a temporary repository with a bare remote and an isolated HOME and global
git config; the user's own git configuration is never read or written.
"""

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
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

from verifyrig import findings, hooks  # noqa: E402
from install_into_repo import render_gitignore  # noqa: E402

CATS = list(findings.CATEGORIES)
IS_WINDOWS = os.name == "nt"


def _copy_core(repo: Path) -> None:
    """The installed layout the shims call: .verifyrig/scripts/{vr.py,verifyrig/} + schemas/."""
    vr_dir = repo / ".verifyrig"
    (vr_dir / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(KIT_ROOT / "scripts" / "vr.py", vr_dir / "scripts" / "vr.py")
    shutil.copytree(
        KIT_ROOT / "scripts" / "verifyrig",
        vr_dir / "scripts" / "verifyrig",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(KIT_ROOT / "schemas", vr_dir / "schemas")
    shutil.copytree(KIT_ROOT / "profiles", vr_dir / "profiles")  # the kit defaults (verifier_strength)
    shutil.copy2(KIT_ROOT / "profiles" / "claude-code.yaml", vr_dir / "profile.yaml")


class HookRepoCase(unittest.TestCase):
    storage = "local"
    gates_extra: Dict[str, object] = {}

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-s4-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.root = Path(self._tmp)
        home = self.root / "home"
        home.mkdir()
        gitconfig = home / ".gitconfig"
        gitconfig.write_bytes(
            b"[user]\n\tname = CI\n\temail = ci@example.com\n"
            b"[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n"
            b"[core]\n\tautocrlf = false\n[init]\n\tdefaultBranch = main\n"
        )
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(gitconfig),
                "GIT_TERMINAL_PROMPT": "0",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        self.env.pop("VERIFYRIG_BASE", None)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.out = self.root / "out"
        self.out.mkdir()
        self.remote = self.root / "remote.git"
        self.run_git(self.root, "init", "-q", "--bare", str(self.remote))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        _copy_core(self.repo)
        self.write(".verifyrig/.gitignore", render_gitignore(self.storage).encode("utf-8"))
        self.write_gates()
        self.write("docs/decisions/decision-ledger.md", (KIT_ROOT / "templates" / "decision-ledger.md").read_bytes())
        self.write("src/app.py", b"x = 1\n")
        self.commit("base")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "main")
        self.git("remote", "set-head", "origin", "main")

    # ---- helpers

    def run_git(self, cwd: Path, *args: str, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd), env=env or self.env, capture_output=True)

    def git(self, *args: str) -> str:
        proc = self.run_git(self.repo, *args)
        if proc.returncode != 0:
            raise AssertionError(f"git {args}: {self.text(proc)}")
        return proc.stdout.decode("utf-8", "replace").strip()

    @staticmethod
    def text(proc: subprocess.CompletedProcess) -> str:
        return proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")

    def write(self, rel: str, data: bytes) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def write_gates(self, **extra: object) -> None:
        config: Dict[str, object] = {"quality_gate_commands": []}
        config.update(self.gates_extra)
        config.update(extra)
        if self.storage == "committed":
            config["verdict"] = {"storage": "committed"}
        self.write(".verifyrig/gates.json", (json.dumps(config, indent=2) + "\n").encode("utf-8"))

    def commit(self, msg: str, *extra: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", *extra, "-m", msg)
        return self.git("rev-parse", "HEAD")

    def vr(self, *args: str, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        installed = self.repo / ".verifyrig" / "scripts" / "vr.py"
        return subprocess.run(
            [sys.executable, str(installed), *args], cwd=str(self.repo), env=env or self.env, capture_output=True
        )

    def ok(self, proc: subprocess.CompletedProcess) -> str:
        self.assertEqual(proc.returncode, 0, self.text(proc))
        return self.text(proc)

    def push(self, *args: str, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return self.run_git(self.repo, "push", "origin", *args, env=env)

    def remote_sha(self, ref: str) -> Optional[str]:
        proc = self.run_git(self.remote, "rev-parse", "--verify", "--quiet", ref)
        return proc.stdout.decode().strip() or None

    def hooks_dir(self) -> Path:
        return self.repo / ".git" / "hooks"

    def record_pass(self, base: str = "origin/main", env: Optional[Dict[str, str]] = None) -> str:
        """Full gate, a clean findings document, and `vr verdict record` for HEAD against base."""
        self.ok(self.vr("gate", "--full", "--base", base, env=env))
        proc = self.vr("patch-id", "--json", "--base", base, env=env)
        self.ok(proc)
        info = json.loads(proc.stdout.decode("utf-8"))
        patch = info["patch_id"]
        paths = sorted(self.git("diff", "--name-only", f"{info['base']['sha']}..HEAD").splitlines())
        paths = [p for p in paths if not p.startswith(".verifyrig/verdicts/")]
        doc = {
            "schema": "verifyrig/findings@1",
            "patch_id": patch,
            "verifier": {"tool": "fake", "model": "sonnet", "model_family": "fam-v", "tier": "standard"},
            "coverage": {"paths_reviewed": paths, "categories_checked": CATS},
            "findings": [],
            "summary": "reviewed",
        }
        src = self.out / f"findings-{patch[:12]}.json"
        src.write_text(json.dumps(doc), encoding="utf-8")
        self.ok(
            self.vr(
                "verdict", "record", "--from", str(src), "--author-tool", "fake", "--author-model", "m",
                "--author-tier", "standard", "--verifier-effort", "medium", "--base", base, env=env,
            )
        )
        self.ok(self.vr("verdict", "check", "--base", base, env=env))
        return patch


# --------------------------------------------------------------------------- pre-push


class PrePushTests(HookRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.ok(self.vr("hooks", "install"))

    def test_push_without_verdict_rejected_with_pass_accepted_after_amend_rejected(self) -> None:
        self.write("src/app.py", b"x = 2\n")
        head = self.commit("change")  # pre-commit (fast gate) runs and passes
        before = self.remote_sha("main")

        proc = self.push("main")
        out = self.text(proc)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("push blocked", out)
        self.assertIn("no valid PASS verdict", out)
        self.assertIn("gate --full --base", out)  # exact next commands
        self.assertIn("verdict record --from", out)
        self.assertEqual(self.remote_sha("main"), before)

        self.record_pass()
        proc = self.push("main")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("verdict PASS", self.text(proc))
        self.assertEqual(self.remote_sha("main"), head)

        self.write("src/app.py", b"x = 3\n")
        self.commit("next")
        self.record_pass()
        self.write("src/app.py", b"x = 4\n")
        amended = self.commit("next, amended", "--amend")
        proc = self.push("main")
        self.assertNotEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("no valid PASS verdict", self.text(proc))
        self.assertEqual(self.remote_sha("main"), head)
        self.record_pass()
        self.ok(self.push("main"))
        self.assertEqual(self.remote_sha("main"), amended)

    def test_push_of_a_non_head_ref_checks_that_ref(self) -> None:
        self.git("checkout", "-q", "-b", "side")
        self.write("src/side.py", b"y = 1\n")
        side = self.commit("side work")
        self.record_pass()
        self.git("checkout", "-q", "main")
        self.write("src/app.py", b"x = 9\n")
        self.commit("unverified main work")

        # HEAD (main) has no verdict, the pushed ref (side) has one: accepted.
        proc = self.push("side")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        self.assertEqual(self.remote_sha("side"), side)

        # HEAD (side) has a verdict, the pushed ref (main) has none: rejected.
        self.git("checkout", "-q", "side")
        proc = self.push("main")
        out = self.text(proc)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("refs/heads/main", out)
        self.assertIn("git switch main", out)  # the next commands verify HEAD, so switch first

    def test_deletion_and_empty_diff_pass(self) -> None:
        self.git("branch", "same")
        proc = self.push("same")  # same commit as origin/main: empty patch-id
        self.assertEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("nothing to verify", self.text(proc))
        proc = self.push(":same")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("deletion", self.text(proc))

    def test_hand_edited_verdict_is_rejected(self) -> None:
        self.write("src/app.py", b"x = 5\n")
        self.commit("change")
        patch = self.record_pass()
        path = self.repo / ".verifyrig" / "verdicts" / f"{patch}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["warnings"] = []
        doc["verdict_reasons"] = ["edited"]
        path.write_text(json.dumps(doc), encoding="utf-8")
        proc = self.push("main")
        self.assertNotEqual(proc.returncode, 0, self.text(proc))

    def test_unresolvable_base_blocks(self) -> None:
        self.git("checkout", "-q", "-b", "orphan-base")
        self.git("remote", "set-head", "origin", "--delete")
        self.write("src/new.py", b"z = 1\n")
        self.commit("new branch work")
        proc = self.push("orphan-base")
        out = self.text(proc)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("INCONCLUSIVE", out)
        self.assertIsNone(self.remote_sha("orphan-base"))

    def test_shim_records_interpreter_and_reexecs_vr(self) -> None:
        for name in hooks.HOOK_NAMES:
            path = self.hooks_dir() / name
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith(hooks.shim_shebang()), text)
            self.assertLessEqual(len(text.splitlines()), 10)
            self.assertEqual(hooks.shim_interpreter(path), os.path.abspath(sys.executable))
            self.assertIn(f"'hook', {name!r}", text)
            if not IS_WINDOWS:
                self.assertTrue(os.access(str(path), os.X_OK))
        status = self.ok(self.vr("hooks", "status"))
        self.assertIn("pre-push: verifyrig shim", status)
        self.assertEqual(hooks.render_shim("pre-push", "C:\\Py\\python.exe", windows=True).splitlines()[0],
                         "#!/usr/bin/python")
        self.assertEqual(hooks.render_shim("pre-push", "/x", windows=False).splitlines()[0], "#!/usr/bin/env python3")


# --------------------------------------------------------------------------- install, chain, uninstall


_FOREIGN = (
    "#!/usr/bin/env python3\n"
    "import sys\n"
    "data = sys.stdin.read()\n"
    "open({marker!r}, 'a').write('ran %s\\n' % len(data.splitlines()))\n"
    "sys.exit({code})\n"
)


class InstallTests(HookRepoCase):
    def foreign(self, name: str, code: int = 0) -> Path:
        marker = self.out / f"{name}-{code}.marker"
        path = self.hooks_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_FOREIGN.format(marker=str(marker), code=code), encoding="utf-8")
        if not IS_WINDOWS:
            os.chmod(str(path), 0o755)
        return marker

    def test_existing_hook_makes_install_refuse(self) -> None:
        self.foreign("pre-push")
        original = (self.hooks_dir() / "pre-push").read_bytes()
        proc = self.vr("hooks", "install")
        self.assertEqual(proc.returncode, 3, self.text(proc))
        self.assertIn("--chain", self.text(proc))
        self.assertEqual((self.hooks_dir() / "pre-push").read_bytes(), original)
        self.assertFalse((self.hooks_dir() / "pre-commit").exists())  # nothing half-installed

    def test_core_hooks_path_makes_install_refuse_even_with_chain(self) -> None:
        self.git("config", "core.hooksPath", ".githooks")
        for extra in ((), ("--chain",)):
            proc = self.vr("hooks", "install", *extra)
            self.assertEqual(proc.returncode, 3, self.text(proc))
            self.assertIn("core.hooksPath", self.text(proc))
        self.assertFalse((self.hooks_dir() / "pre-push").exists())
        self.assertIn("core.hooksPath", self.ok(self.vr("hooks", "status")))

    def test_chain_runs_the_old_hook_first_then_verifyrig(self) -> None:
        marker = self.foreign("pre-push")
        original = (self.hooks_dir() / "pre-push").read_bytes()
        out = self.ok(self.vr("hooks", "install", "--pre-push", "--chain"))
        self.assertIn("pre-push.local", out)
        self.assertEqual((self.hooks_dir() / "pre-push.local").read_bytes(), original)
        self.assertTrue(hooks.is_shim(self.hooks_dir() / "pre-push"))
        self.assertFalse((self.hooks_dir() / "pre-commit").exists())
        self.assertIn("chained pre-push.local runs first", self.ok(self.vr("hooks", "status")))

        self.write("src/app.py", b"x = 2\n")
        self.commit("change")
        proc = self.push("main")  # old hook passes, verifyrig blocks (no verdict)
        self.assertNotEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("no valid PASS verdict", self.text(proc))
        self.assertEqual(marker.read_text(encoding="utf-8"), "ran 1\n")  # it got the stdin lines

        self.record_pass()
        self.ok(self.push("main"))  # both pass
        self.assertEqual(marker.read_text(encoding="utf-8"), "ran 1\nran 1\n")

    def test_failing_chained_hook_blocks_before_verifyrig_runs(self) -> None:
        self.foreign("pre-push", code=1)
        self.ok(self.vr("hooks", "install", "--chain"))
        self.write("src/app.py", b"x = 2\n")
        self.commit("change")
        self.record_pass()
        proc = self.push("main")
        out = self.text(proc)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("chained hook pre-push.local failed", out)
        self.assertNotIn("verdict PASS", out)  # verifyrig did not run after the failure

    def test_chain_on_pre_commit_and_uninstall_restores(self) -> None:
        marker = self.foreign("pre-commit")
        original = (self.hooks_dir() / "pre-commit").read_bytes()
        self.ok(self.vr("hooks", "install", "--pre-commit", "--chain"))
        self.write("src/app.py", b"x = 2\n")
        self.commit("change")
        self.assertEqual(marker.read_text(encoding="utf-8"), "ran 0\n")
        self.ok(self.vr("hooks", "uninstall"))
        self.assertEqual((self.hooks_dir() / "pre-commit").read_bytes(), original)
        self.assertFalse((self.hooks_dir() / "pre-commit.local").exists())

    def test_reinstall_is_idempotent_and_uninstall_leaves_foreign_hooks(self) -> None:
        self.ok(self.vr("hooks", "install"))
        self.ok(self.vr("hooks", "install"))  # our own shim is not an "existing hook"
        self.ok(self.vr("hooks", "uninstall", "--pre-push"))
        self.assertFalse((self.hooks_dir() / "pre-push").exists())
        self.assertTrue((self.hooks_dir() / "pre-commit").exists())
        self.foreign("pre-push")
        out = self.ok(self.vr("hooks", "uninstall"))
        self.assertIn("left in place", out)
        self.assertTrue((self.hooks_dir() / "pre-push").exists())

    def test_pre_commit_runs_the_fast_gate(self) -> None:
        self.ok(self.vr("hooks", "install", "--pre-commit"))
        self.write("src/leak.py", b"KEY = 'AKIA" + b"ABCDEFGHIJKLMNOP'\n")
        self.git("add", "-A")
        proc = self.run_git(self.repo, "commit", "-q", "-m", "leak")
        out = self.text(proc)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("pre-commit blocked by the fast gate", out)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_pre_commit_enforce_at_commit_requires_a_staged_verdict(self) -> None:
        self.write_gates(verdict={"enforce_at": "commit"})
        self.commit("enforce at commit")
        self.ok(self.vr("hooks", "install", "--pre-commit"))
        self.write("src/app.py", b"x = 2\n")
        self.git("add", "-A")
        proc = self.run_git(self.repo, "commit", "-q", "-m", "unverified")
        self.assertNotEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("gate --full --staged", self.text(proc))


class InstallerHintTests(unittest.TestCase):
    def test_installer_prints_the_hint_and_never_installs_hooks(self) -> None:
        import install_into_repo

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "t"
            target.mkdir()
            subprocess.run(["git", "init", "-q", str(target)], capture_output=True, check=True,
                           env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
            with mock.patch("sys.stdout") as out:
                rc = install_into_repo.main(["--target", str(target), "--profile", "generic"])
            self.assertEqual(rc, 0)
            printed = "".join(str(c.args[0]) for c in out.write.call_args_list)
            self.assertIn("vr.py hooks install", printed)
            hooks_dir = target / ".git" / "hooks"
            for name in hooks.HOOK_NAMES:
                self.assertFalse((hooks_dir / name).exists(), name)
            self.assertTrue((target / ".verifyrig" / "templates" / "ci" / "github-actions.verifyrig.yml").is_file())


# --------------------------------------------------------------------------- vr ci


class CiLocalStorageTests(HookRepoCase):
    def test_gate_only_and_never_reported_verified(self) -> None:
        self.write("src/app.py", b"x = 2\n")
        self.commit("change")
        out = self.ok(self.vr("ci", "--base", "origin/main"))
        self.assertIn("not checked (storage=local)", out)
        self.assertNotIn("verdict PASS", out)

    def test_failing_gate_fails_ci(self) -> None:
        self.write_gates(quality_gate_commands=[["python", "-c", "import sys; sys.exit(1)"]])
        self.commit("failing gate")
        proc = self.vr("ci", "--base", "origin/main")
        self.assertEqual(proc.returncode, 1, self.text(proc))


class CiCommittedStorageTests(HookRepoCase):
    storage = "committed"

    def test_requires_a_committed_pass_verdict(self) -> None:
        self.write("src/app.py", b"x = 2\n")
        self.commit("change")
        proc = self.vr("ci", "--base", "origin/main")
        self.assertEqual(proc.returncode, 2, self.text(proc))
        self.assertIn("no valid committed PASS verdict", self.text(proc))

        patch = self.record_pass()
        rel = f".verifyrig/verdicts/{patch}.json"
        proc = self.vr("ci", "--base", "origin/main")  # verdict present but not committed
        self.assertEqual(proc.returncode, 2, self.text(proc))
        self.assertIn("not committed", self.text(proc))

        self.git("add", rel)
        self.git("commit", "-q", "-m", "verdict")  # excluded from the patch-id
        proc = self.vr("patch-id", "--json", "--base", "origin/main")
        self.assertEqual(json.loads(proc.stdout.decode("utf-8"))["patch_id"], patch)
        out = self.ok(self.vr("ci", "--base", "origin/main"))
        self.assertIn("verdict PASS (storage=committed)", out)

        # A fresh clone (like CI) has only the committed evidence and still passes.
        base_sha = self.remote_sha("main")
        clone = self.root / "clone"
        self.run_git(self.root, "clone", "-q", str(self.repo), str(clone))
        self.assertFalse((clone / ".verifyrig" / "run").exists())
        proc = subprocess.run(
            [sys.executable, str(clone / ".verifyrig" / "scripts" / "vr.py"), "ci", "--base", base_sha],
            cwd=str(clone), env=self.env, capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, self.text(proc))

        self.write(".verifyrig/verdicts/notes.json", b"{}\n")
        self.commit("stray file")
        proc = self.vr("ci", "--base", "origin/main")
        self.assertEqual(proc.returncode, 2, self.text(proc))
        self.assertIn("notes.json is not named <patch_id>.json", self.text(proc))

    def test_both_must_pass(self) -> None:
        self.write("src/app.py", b"x = 2\n")
        self.commit("change")
        patch = self.record_pass()
        self.git("add", f".verifyrig/verdicts/{patch}.json")
        self.git("commit", "-q", "-m", "verdict")
        self.ok(self.vr("ci", "--base", "origin/main"))
        self.write_gates(quality_gate_commands=[["python", "-c", "import sys; sys.exit(1)"]])
        self.commit("break the gate")  # also changes gates.json, so the verdict goes stale
        proc = self.vr("ci", "--base", "origin/main")
        self.assertEqual(proc.returncode, 1, self.text(proc))
        self.assertIn("verdict INCONCLUSIVE", self.text(proc))


class WorseTests(unittest.TestCase):
    def test_worst_exit_wins(self) -> None:
        self.assertEqual(hooks.worse(0, 0), 0)
        self.assertEqual(hooks.worse(0, 2), 2)
        self.assertEqual(hooks.worse(2, 1), 1)
        self.assertEqual(hooks.worse(3, 2), 3)
        self.assertEqual(hooks.worse(0, 7), 7)


class ChainedOverlapTests(HookRepoCase):
    def test_install_and_status_warn_on_chained_fast_gate_overlap(self) -> None:
        self.write("scripts/check.py", b"print('ok')\n")
        self.write_gates(
            quality_gate_commands=[{"command": ["python", "scripts/check.py"], "tier": "fast"}],
        )
        self.commit("add fast gate command")
        pc = self.hooks_dir() / "pre-commit"
        pc.parent.mkdir(parents=True, exist_ok=True)
        pc.write_text("#!/bin/sh\npython scripts/check.py\n", encoding="utf-8")
        if not IS_WINDOWS:
            pc.chmod(0o755)

        inst_out = self.ok(self.vr("hooks", "install", "--pre-commit", "--chain"))
        self.assertIn("warning: pre-commit.local and .verifyrig/gates.json (tier: fast)", inst_out)
        self.assertIn("scripts/check.py", inst_out)

        status_out = self.ok(self.vr("hooks", "status"))
        self.assertIn("warning: pre-commit.local and .verifyrig/gates.json (tier: fast)", status_out)

        # Also detects pre_commit_commands fast entries.
        self.write_gates(pre_commit_commands=[["python", "scripts/check.py"]])
        self.assertIn("warning: pre-commit.local", self.ok(self.vr("hooks", "status")))

        # Removing the duplicate line clears the warning.
        (self.hooks_dir() / "pre-commit.local").write_text("#!/bin/sh\necho only-other-hook\n", encoding="utf-8")
        status_clean = self.ok(self.vr("hooks", "status"))
        self.assertNotIn("warning: pre-commit.local", status_clean)

    def test_interpreter_path_does_not_false_positive_hook_overlap(self) -> None:
        self.write_gates(
            quality_gate_commands=[{"command": [".venv/bin/python", "-m", "pytest"], "tier": "fast"}],
        )
        self.commit("add venv pytest gate")
        local = self.hooks_dir() / "pre-commit.local"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text("#!/bin/sh\npython scripts/unrelated_secret_scan.py\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), [])
        self.assertNotIn("warning: pre-commit.local", self.ok(self.vr("hooks", "status")))

        local.write_text("#!/bin/sh\npython -m pytest -q\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (-m pytest)"])

        self.write_gates(
            quality_gate_commands=[{"command": [".venv/bin/python", "scripts/check.py"], "tier": "fast"}],
        )
        local.write_text("#!/bin/sh\npython scripts/other.py\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), [])
        local.write_text("#!/bin/sh\npython scripts/check.py\n", encoding="utf-8")
        self.assertTrue(hooks.detect_chained_fast_overlaps(self.repo))

    def test_dot_slash_relative_paths_still_detect_overlap(self) -> None:
        self.write_gates(
            quality_gate_commands=[{"command": ["./scripts/lint.py"], "tier": "fast"}],
        )
        self.commit("add dot-slash fast gate")
        local = self.hooks_dir() / "pre-commit.local"
        local.parent.mkdir(parents=True, exist_ok=True)
        for line in (
            "./scripts/lint.py",
            "python ./scripts/lint.py",
            "python .\\scripts\\lint.py",
            '"./scripts/lint.py"',
            "python .//scripts/lint.py",
        ):
            with self.subTest(line=line):
                local.write_text(f"#!/bin/sh\n{line}\n", encoding="utf-8")
                self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (scripts/lint.py)"])

        local.write_text("#!/bin/sh\npython other_dir/lint.py\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), [])

        self.write_gates(
            quality_gate_commands=[{"command": ["python", "scripts/lint.py"], "tier": "fast"}],
        )
        local.write_text("#!/bin/sh\npython ./scripts/lint.py\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (scripts/lint.py)"])

    def test_backslash_command_signature_detects_overlap(self) -> None:
        self.assertEqual(
            hooks._command_signatures(["C:\\tools\\pnpm.cmd", "lint"]),
            ["C:/tools/pnpm.cmd lint"],
        )
        self.assertEqual(
            hooks._command_signatures(["./tools\\pnpm.cmd", "lint"]),
            ["tools/pnpm.cmd lint"],
        )
        self.write_gates(
            quality_gate_commands=[{"command": ["C:\\tools\\pnpm.cmd", "lint"], "tier": "fast"}],
        )
        self.commit("add windows backslash fast gate")
        local = self.hooks_dir() / "pre-commit.local"
        local.parent.mkdir(parents=True, exist_ok=True)
        for line in ("C:\\tools\\pnpm.cmd lint", "C:/tools/pnpm.cmd lint"):
            with self.subTest(line=line):
                local.write_text(f"#!/bin/sh\n{line}\n", encoding="utf-8")
                self.assertEqual(
                    hooks.detect_chained_fast_overlaps(self.repo),
                    ["gate_cmd_1 (C:/tools/pnpm.cmd lint)"],
                )

    def test_data_directory_args_do_not_become_hook_signatures(self) -> None:
        self.assertEqual(hooks._command_signatures(["pytest", "tests/unit"]), ["pytest tests/unit"])
        self.assertEqual(hooks._command_signatures(["ruff", "check", "src/"]), ["ruff check"])

        self.write_gates(
            quality_gate_commands=[{"command": ["pytest", "tests/unit"], "tier": "fast"}],
        )
        self.commit("add pytest dir fast gate")
        local = self.hooks_dir() / "pre-commit.local"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text("#!/bin/sh\necho checking unit formatting\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), [])

        self.write_gates(
            quality_gate_commands=[{"command": ["ruff", "check", "src/"], "tier": "fast"}],
        )
        local.write_text("#!/bin/sh\nruff check .\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (ruff check)"])

    def test_package_runner_and_trailing_script_args_do_not_pollute_signatures(self) -> None:
        self.assertEqual(hooks._command_signatures(["npx", "eslint", "src/main.ts"]), ["npx eslint"])
        self.assertEqual(
            hooks._command_signatures(["python3", "scripts/lint.py", "src/main.py"]),
            ["scripts/lint.py", "lint.py"],
        )

        self.write_gates(
            quality_gate_commands=[{"command": ["npx", "eslint", "src/main.ts"], "tier": "fast"}],
        )
        self.commit("add npx eslint fast gate")
        local = self.hooks_dir() / "pre-commit.local"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text("#!/bin/sh\nnpx eslint .\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (npx eslint)"])
        local.write_text("#!/bin/sh\necho touching main.ts\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), [])

        # F8: Repeated .// or ././ prefixes normalize cleanly in both gate signatures and pre-commit.local.
        self.assertEqual(hooks._command_signatures([".//scripts/lint.py"]), ["scripts/lint.py", "lint.py"])
        self.assertEqual(hooks._command_signatures(["python", ".//scripts/lint.py"]), ["scripts/lint.py", "lint.py"])
        self.assertEqual(hooks._command_signatures(["python", "././scripts//lint.py"]), ["scripts/lint.py", "lint.py"])
        self.write_gates(
            quality_gate_commands=[{"command": ["python", ".//scripts/lint.py"], "tier": "fast"}],
        )
        self.commit("add double-slash lint fast gate")
        local.write_text("#!/bin/sh\npython scripts/lint.py\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (scripts/lint.py)"])
        local.write_text("#!/bin/sh\npython ././scripts/lint.py\n", encoding="utf-8")
        self.assertEqual(hooks.detect_chained_fast_overlaps(self.repo), ["gate_cmd_1 (scripts/lint.py)"])


# --------------------------------------------------------------------------- Windows: no bash on PATH


def _real_git_exe() -> Optional[Path]:
    """Git for Windows' real ``<root>/mingw64/bin/git.exe`` (not the ``cmd/`` or ``bin/`` wrapper).

    ``cmd/git.exe`` and ``bin/git.exe`` are the launcher built from MINGW-packages
    ``mingw-w64-git/git-wrapper.c``: its ``setup_environment()`` unconditionally sets
    ``MSYSTEM`` and prepends ``<root>/mingw64/bin;<root>/usr/bin;%HOME%/bin`` to ``PATH``
    before starting the real git, so every hook it runs sees ``usr/bin`` (bash.exe, sh.exe).
    The real binary only prepends when ``MSYSTEM`` is unset (``compat/mingw.c``
    ``setup_windows_environment``, ``ENSURE_MSYSTEM_IS_SET``).
    """
    proc = subprocess.run(["git", "--exec-path"], capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    exec_path = Path(proc.stdout.strip())  # <root>/mingw64/libexec/git-core
    exe = exec_path.parent.parent / "bin" / "git.exe"  # <root>/mingw64/bin/git.exe
    return exe if exe.is_file() else None


def _no_bash_in(directory: Path) -> bool:
    names = {p.name.lower() for p in directory.iterdir()} if directory.is_dir() else set()
    return not names & {"bash.exe", "sh.exe"}


@unittest.skipUnless(IS_WINDOWS, "Windows-only: real git commit/push through the Python shim without bash")
class WindowsNoBashTests(HookRepoCase):
    """D4 proof. On Windows this must run and fail loudly when it cannot be exercised; it never skips.

    git is the real ``mingw64/bin/git.exe``, called by absolute path with ``MSYSTEM`` set and a
    ``PATH`` of only the test's Python directory and that git directory; git itself prepends
    only its exec-path (``exec-cmd.c`` ``setup_path``), also checked bash-free. The pre-commit
    gate probes the ``PATH`` the hook really received. The push goes through the ``ext::``
    transport, which starts ``git receive-pack`` without a shell, so with no ``sh`` reachable
    the push can only succeed if neither git nor the pre-push shim needs one.
    """

    gates_extra = {
        "pre_commit_commands": [
            ["python", "-c", "import os, shutil, sys; found = [shutil.which(n) for n in ('bash', 'sh')]; "
             "probe = os.environ.get('VR_PROBE'); "
             "probe and open(probe, 'a').write(repr(found) + '\\t' + os.environ.get('PATH', '') + '\\n'); "
             "sys.exit(3 if any(found) else 0)"]
        ]
    }

    def test_real_commit_and_push_through_python_shim_without_bash(self) -> None:
        git_exe = _real_git_exe()
        self.assertIsNotNone(git_exe, "real mingw64/bin/git.exe not found; cannot prove D4")
        assert git_exe is not None
        exec_path = Path(
            subprocess.run([str(git_exe), "--exec-path"], capture_output=True, text=True, check=True).stdout.strip()
        )
        py_dir = Path(sys.executable).resolve().parent
        self.assertTrue((py_dir / "python.exe").is_file(), f"python.exe not found next to {sys.executable}")
        for directory in (git_exe.parent, exec_path, py_dir):
            self.assertTrue(_no_bash_in(directory), f"{directory} holds bash.exe or sh.exe; cannot prove D4")
        path = os.pathsep.join([str(py_dir), str(git_exe.parent)])
        self.assertIsNone(shutil.which("bash", path=path), path)
        self.assertIsNone(shutil.which("sh", path=path), path)
        env = {k: v for k, v in self.env.items() if k.upper() not in ("PATH", "MSYSTEM")}
        # MSYSTEM set: the real git.exe then leaves PATH as given (plus its exec-path).
        probe = self.out / "probe.txt"
        env.update(PATH=path, MSYSTEM="MINGW64", VR_PROBE=str(probe))

        def git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run([str(git_exe), *args], cwd=str(self.repo), env=env, capture_output=True)

        def probed() -> List[str]:
            return probe.read_text(encoding="utf-8").splitlines() if probe.exists() else []

        self.ok(self.vr("hooks", "install", env=env))
        shim = (self.hooks_dir() / "pre-push").read_text(encoding="utf-8")
        self.assertTrue(shim.startswith("#!/usr/bin/python\n"), shim)

        # pre-commit really runs: a secret is blocked by the fast gate.
        self.write("src/leak.py", b"KEY = 'AKIA" + b"ABCDEFGHIJKLMNOP'\n")
        self.ok(git("add", "-A"))
        proc = git("commit", "-q", "-m", "leak")
        self.assertNotEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("pre-commit blocked by the fast gate", self.text(proc))
        (self.repo / "src" / "leak.py").unlink()
        self.ok(git("add", "-A"))

        # A clean commit passes the fast gate, including the "no bash on the hook's PATH" probe.
        self.write("src/app.py", b"x = 2\n")
        self.ok(git("add", "-A"))
        proc = git("commit", "-q", "-m", "change")
        self.assertEqual(proc.returncode, 0, f"{self.text(proc)}\nprobe: {probed()}")
        seen = probed()  # written by the hook's gate command: "<[bash, sh]>\t<hook PATH>"
        self.assertTrue(seen and {line.split("\t", 1)[0] for line in seen} == {"[None, None]"}, seen)
        head = self.git("rev-parse", "HEAD")

        # Push without any shell: ext:: runs `git receive-pack <path>` directly (builtin/remote-ext.c
        # run_child has no use_shell), unlike the plain local transport's `sh -c git-receive-pack`.
        remote = self.remote.resolve().as_posix()
        self.assertNotIn(" ", remote, "ext:: URLs split on spaces; temp path must not contain one")
        self.ok(git("config", "protocol.ext.allow", "always"))
        self.ok(git("remote", "set-url", "--push", "origin", f"ext::git %s {remote}"))
        proc = git("push", "origin", "main")
        self.assertNotEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("no valid PASS verdict", self.text(proc))
        self.record_pass(env=env)
        proc = git("push", "origin", "main")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        self.assertEqual(self.remote_sha("main"), head)


class PostCommitHookTests(HookRepoCase):
    def _assign_and_pass(self, base: str = "main", goal: str = "feature change") -> Tuple[str, str]:
        asg = self.vr("routing", "assign", "--goal", goal, "--area", "src", "--role", "execution", "--base", base, "--json")
        self.assertEqual(asg.returncode, 0, self.text(asg))
        cid = json.loads(asg.stdout)["change_id"]
        self.record_pass()
        return cid, self.git("rev-parse", "HEAD")

    def test_default_install_does_not_touch_existing_post_commit_and_opt_in_installs(self) -> None:
        hdir = self.hooks_dir()
        hdir.mkdir(parents=True, exist_ok=True)
        existing = hdir / "post-commit"
        existing.write_text("#!/bin/sh\necho custom-post-commit\n", encoding="utf-8")
        if not IS_WINDOWS:
            existing.chmod(0o755)

        # Default install touches only pre-commit and pre-push (Option A).
        self.ok(self.vr("hooks", "install"))
        self.assertTrue((hdir / "pre-commit").is_file())
        self.assertTrue((hdir / "pre-push").is_file())
        self.assertEqual(existing.read_text(encoding="utf-8"), "#!/bin/sh\necho custom-post-commit\n")

        # --post-commit without --chain refuses to overwrite a custom hook.
        refused = self.vr("hooks", "install", "--post-commit")
        self.assertEqual(refused.returncode, 3, self.text(refused))

        # --post-commit --chain preserves it as post-commit.local and installs shim.
        self.ok(self.vr("hooks", "install", "--post-commit", "--chain"))
        self.assertTrue((hdir / "post-commit.local").is_file())
        self.assertTrue(hooks.is_post_commit_shim(hdir / "post-commit"))
        status_out = self.ok(self.vr("hooks", "status"))
        self.assertIn("post-commit: verifyrig shim", status_out)
        self.assertIn("chained post-commit.local", status_out)

        # Uninstall restores post-commit.local.
        self.ok(self.vr("hooks", "uninstall", "--post-commit"))
        self.assertFalse((hdir / "post-commit.local").exists())
        self.assertEqual(existing.read_text(encoding="utf-8"), "#!/bin/sh\necho custom-post-commit\n")

    def test_post_commit_auto_links_only_remote_reached_pass_and_never_unpushed_head(self) -> None:
        from verifyrig import routing

        self.ok(self.vr("hooks", "install", "--post-commit"))
        # Point origin/main at initial commit.
        self.git("fetch", "-q", "origin")
        # Create a commit on main with verdict.base == main (local checked-out branch) and record PASS.
        self.write_gates(verdict={"enforce_at": "push", "storage": "local", "base": "main"})
        self.write("src/app.py", b"x = 2\n")
        self.commit("unpushed main change")
        cid_local, _ = self._assign_and_pass(base="main", goal="unpushed local main")

        # Running post-commit MUST NOT auto-link against checked-out local branch `main`!
        proc = self.vr("hook", "post-commit")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        store = self.repo / ".verifyrig" / "telemetry" / "routing.jsonl"
        recs = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(r["kind"] == "merge" for r in recs))
        self.assertEqual(routing.read_active(self.repo).get("main"), cid_local)

        # Now configure origin/main and push the commit so it truly reaches the remote base.
        self.write_gates(verdict={"enforce_at": "push", "storage": "local"})
        self.write("src/app.py", b"x = 3\n")
        self.commit("to be pushed")
        cid_remote, pushed_sha = self._assign_and_pass(base="origin/main", goal="pushed change")
        self.git("push", "-q", "origin", "main")
        self.assertEqual(self.remote_sha("main"), pushed_sha)

        # Next post-commit safely auto-links the remote-reached PASS and clears active.
        proc2 = self.vr("hook", "post-commit")
        self.assertEqual(proc2.returncode, 0, self.text(proc2))
        recs2 = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        merges = [r for r in recs2 if r["kind"] == "merge" and r["change_id"] == cid_remote]
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0]["escape_detection"], "active")
        self.assertEqual(routing.read_active(self.repo), {})

        # Revert the pushed commit and confirm post-commit records escape automatically.
        self.git("revert", "--no-edit", pushed_sha)
        revert_sha = self.git("rev-parse", "HEAD")
        proc3 = self.vr("hook", "post-commit")
        self.assertEqual(proc3.returncode, 0, self.text(proc3))
        recs3 = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        escapes = [r for r in recs3 if r["kind"] == "escape" and r["change_id"] == cid_remote]
        self.assertEqual(len(escapes), 1)
        self.assertEqual((escapes[0]["source"], escapes[0]["ref"]), ("revert", revert_sha))

    def test_post_commit_revert_right_after_push_links_and_records_escape_and_shim_exits_zero(self) -> None:
        import tempfile

        self.ok(self.vr("hooks", "install", "--post-commit"))
        shim = self.hooks_dir() / "post-commit"
        # Shim invoked in a worktree without .verifyrig/scripts/vr.py must exit 0 (never block).
        with tempfile.TemporaryDirectory() as empty_dir:
            proc_missing = subprocess.run(
                [sys.executable, str(shim)],
                cwd=empty_dir,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_missing.returncode, 0, self.text(proc_missing))
            self.assertIn("post-commit skipped", self.text(proc_missing))

        # Shim against a pre-0.9.1 vr.py (exits 3) or an unexecutable PY (OSError) must still exit 0.
        with tempfile.TemporaryDirectory() as old_dir:
            old_vr = Path(old_dir) / ".verifyrig" / "scripts" / "vr.py"
            old_vr.parent.mkdir(parents=True)
            old_vr.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            proc_old = subprocess.run([sys.executable, str(shim)], cwd=old_dir, capture_output=True, check=False)
            self.assertEqual(proc_old.returncode, 0, self.text(proc_old))

            bad_py = Path(old_dir) / "not-an-exe"
            bad_py.write_text("not executable", encoding="utf-8")
            bad_shim = Path(old_dir) / "bad_post_commit.py"
            bad_shim.write_text(hooks.render_shim("post-commit", str(bad_py)), encoding="utf-8")
            proc_bad = subprocess.run([sys.executable, str(bad_shim)], cwd=old_dir, capture_output=True, check=False)
            self.assertEqual(proc_bad.returncode, 0, self.text(proc_bad))

        # Trailing inline comment containing "'hook', 'post-commit'" on a pre-commit shim must NOT activate detection.
        with tempfile.TemporaryDirectory() as fake_dir:
            fake_shim = Path(fake_dir) / "post-commit"
            fake_shim.write_text(
                f"{hooks.SHIM_MARKER} v1\nimport subprocess, sys\n"
                "sys.exit(subprocess.call([sys.executable, 'vr.py', 'hook', 'pre-commit']))  # disabled: 'hook', 'post-commit'\n",
                encoding="utf-8",
            )
            self.assertFalse(hooks.is_post_commit_shim(fake_shim))

        # Push PASS commit without running post-commit, then revert immediately:
        # post-commit must auto-link FIRST and then record the revert escape.
        self.write_gates(verdict={"enforce_at": "push", "storage": "local"})
        self.git("fetch", "-q", "origin")
        self.write("src/app.py", b"x = 9\n")
        self.commit("revert right after push")
        cid, pushed_sha = self._assign_and_pass(base="origin/main", goal="revert after push")
        self.git("push", "-q", "origin", "main")
        self.git("revert", "--no-edit", pushed_sha)
        revert_sha = self.git("rev-parse", "HEAD")

        proc = self.vr("hook", "post-commit")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        store = self.repo / ".verifyrig" / "telemetry" / "routing.jsonl"
        recs = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        merges = [r for r in recs if r["kind"] == "merge" and r["change_id"] == cid]
        escapes = [r for r in recs if r["kind"] == "escape" and r["change_id"] == cid]
        self.assertEqual(len(merges), 1)
        self.assertEqual(len(escapes), 1)
        self.assertEqual((escapes[0]["source"], escapes[0]["ref"]), ("revert", revert_sha))

    def test_post_commit_does_not_auto_link_unmerged_feature_branch_upstream(self) -> None:
        from verifyrig import routing

        self.ok(self.vr("hooks", "install", "--post-commit"))
        self.git("fetch", "-q", "origin")
        self.git("checkout", "-q", "-b", "feat/login")
        self.write("src/app.py", b"x = 11\n")
        self.commit("feature commit 1")
        cid, _ = self._assign_and_pass(base="origin/main", goal="login feature")
        self.git("push", "-q", "-u", "origin", "feat/login")

        # Follow-up commit on feat/login (with origin/HEAD present) must NOT mark unmerged feat/login as merged.
        self.git("remote", "set-head", "origin", "main")
        self.write("src/app.py", b"x = 12\n")
        self.commit("feature commit 2")
        proc1 = self.vr("hook", "post-commit")
        self.assertEqual(proc1.returncode, 0, self.text(proc1))
        store = self.repo / ".verifyrig" / "telemetry" / "routing.jsonl"
        recs1 = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(r["kind"] == "merge" and r["change_id"] == cid for r in recs1))
        self.assertEqual(routing.read_active(self.repo).get("feat/login"), cid)

        # Even without origin/HEAD, @{upstream}=origin/feat/login must NOT auto-link the checked-out feature branch.
        self.git("remote", "set-head", "origin", "-d")
        proc2 = self.vr("hook", "post-commit")
        self.assertEqual(proc2.returncode, 0, self.text(proc2))
        recs2 = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(r["kind"] == "merge" and r["change_id"] == cid for r in recs2))
        self.assertEqual(routing.read_active(self.repo).get("feat/login"), cid)

        # Renamed local branch tracking differently-named non-trunk upstream must also NOT auto-link.
        self.git("checkout", "-q", "-b", "local-login", "--track", "origin/feat/login")
        routing.set_active(self.repo, "local-login", cid)
        self.write("src/app.py", b"x = 13\n")
        self.commit("feature commit 3 on renamed local branch")
        proc3 = self.vr("hook", "post-commit")
        self.assertEqual(proc3.returncode, 0, self.text(proc3))
        recs3 = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(r["kind"] == "merge" and r["change_id"] == cid for r in recs3))
        self.assertEqual(routing.read_active(self.repo).get("local-login"), cid)

    def test_post_commit_skips_auto_link_when_storage_is_committed(self) -> None:
        self.ok(self.vr("hooks", "install", "--post-commit"))
        self.write_gates(verdict={"enforce_at": "push", "storage": "committed"})
        self.write("src/app.py", b"x = 5\n")
        self.commit("committed storage change")
        self.git("fetch", "-q", "origin")
        cid, _ = self._assign_and_pass(base="origin/main", goal="committed storage")
        self.git("push", "-q", "origin", "main")
        proc = self.vr("hook", "post-commit")
        self.assertEqual(proc.returncode, 0, self.text(proc))
        store = self.repo / ".verifyrig" / "telemetry" / "routing.jsonl"
        recs = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(r["kind"] == "merge" and r["change_id"] == cid for r in recs))


if __name__ == "__main__":
    unittest.main()
