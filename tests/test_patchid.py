#!/usr/bin/env python3
"""S1 core binding: patch-id, base resolution, pinned diff, router, installer copy."""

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

from verifyrig import patchid  # noqa: E402
from install_into_repo import install_into_repo  # noqa: E402

VR = KIT_ROOT / "scripts" / "vr.py"
BINARY_A = bytes(range(256)) * 4
BINARY_B = BINARY_A[:100] + b"\x00\x01" + BINARY_A[102:]


def _lines(n: int, tag: str = "line") -> bytes:
    return b"".join(f"{tag} {i}\n".encode() for i in range(1, n + 1))


class GitRepoCase(unittest.TestCase):
    """A temp repo whose setup commands never read the developer's git config."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-s1-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.root = Path(self._tmp)
        home = self.root / "home"
        home.mkdir()
        gitconfig = home / ".gitconfig"
        gitconfig.write_bytes(
            b"[user]\n\tname = CI\n\temail = ci@example.com\n"
            b"[commit]\n\tgpgsign = false\n[core]\n\tautocrlf = false\n"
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
        # The code under test inherits os.environ; give it the same isolated identity.
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, cwd: Optional[Path] = None) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(cwd or self.repo), env=self.env, capture_output=True, check=False
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {args} failed: {proc.stderr.decode('utf-8', 'replace')}")
        return proc.stdout.decode("utf-8", "replace").strip()

    def write(self, rel: str, data: bytes) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def pid(self, cwd: Optional[Path] = None, **kwargs: object) -> str:
        binding, _ = patchid.compute(cwd or self.repo, **kwargs)  # type: ignore[arg-type]
        return binding.patch_id

    def vr(self, *args: str, cwd: Optional[Path] = None, script: Path = VR) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=str(cwd or self.repo),
            env=self.env,
            capture_output=True,
            check=False,
        )

    def seed(self) -> str:
        self.write("src/a.txt", _lines(40))
        self.write("src/b.txt", _lines(10, "bee"))
        self.write("assets/blob.bin", BINARY_A)
        return self.commit("base")


class StagedAndCommitTests(GitRepoCase):
    def test_staged_patch_and_resulting_single_commit_share_the_id(self) -> None:
        base = self.seed()
        self.git("checkout", "-q", "-b", "feature")
        self.write("src/a.txt", _lines(40).replace(b"line 20\n", b"line twenty\n"))
        self.write("assets/blob.bin", BINARY_B)
        self.write("src/new.txt", b"fresh\n")
        (self.repo / "src" / "b.txt").unlink()
        self.git("add", "-A")
        staged = self.pid(staged=True)
        self.assertNotEqual(staged, patchid.EMPTY)
        self.git("commit", "-q", "-m", "change")
        self.assertEqual(self.pid(base="main"), staged)
        self.assertEqual(self.pid(base=base), staged)

    def test_staged_on_unborn_branch_diffs_against_the_empty_tree(self) -> None:
        self.write("one.txt", b"1\n")
        self.git("add", "-A")
        binding, diff = patchid.compute(self.repo, staged=True)
        self.assertIsNone(binding.base_sha)
        self.assertNotEqual(binding.patch_id, patchid.EMPTY)
        self.assertIn(b"+++ b/one.txt", diff)

    def test_staged_ignores_unstaged_worktree_changes(self) -> None:
        self.seed()
        self.write("src/a.txt", _lines(41))
        self.git("add", "-A")
        staged = self.pid(staged=True)
        self.write("src/b.txt", b"unstaged\n")
        self.assertEqual(self.pid(staged=True), staged)


class ReadOnlyGitDirTests(GitRepoCase):
    """A verifier in the Codex workspace-write sandbox cannot create index.lock (recorded, codex 0.167.0)."""

    def _lock_failure_expected(self, cwd: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> None:
        proc = subprocess.run(
            ["git", "write-tree"], cwd=str(cwd or self.repo), env=env or self.env, capture_output=True
        )
        self.assertNotEqual(proc.returncode, 0, "the fixture must reproduce the lock failure")
        self.assertIn(b"index.lock", proc.stderr)

    def _lock_git_dir(self) -> None:
        gitdir = self.repo / ".git"
        gitdir.chmod(0o555)  # no new files in the git dir: `git write-tree` cannot take index.lock
        self.addCleanup(gitdir.chmod, 0o755)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions, not root")
    def test_staged_binding_survives_an_unlockable_git_dir(self) -> None:
        self.seed()
        self.write("src/a.txt", _lines(41))
        self.git("add", "-A")
        self.pid(staged=True)  # a plain write-tree: the index now carries a valid cache-tree
        self.write("src/a.txt", _lines(42))  # stage more afterwards: the root tree must be recomputed
        self.write("src/new.txt", b"fresh\n")
        self.git("add", "-A")
        self._lock_git_dir()
        self._lock_failure_expected()
        fallback = self.pid(staged=True)
        (self.repo / ".git").chmod(0o755)
        self.assertEqual(fallback, self.pid(staged=True))  # same id as with a writable git dir
        self.assertNotEqual(fallback, patchid.EMPTY)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions, not root")
    def test_relative_git_index_file_from_a_subdirectory_matches_git(self) -> None:
        self.seed()
        sub = self.repo / "src"
        idxdir = self.repo / "idxdir"  # git resolves a relative GIT_INDEX_FILE against the top level
        idxdir.mkdir()
        env = dict(self.env, GIT_INDEX_FILE="idxdir/index")
        subprocess.run(["git", "read-tree", "HEAD"], cwd=str(sub), env=env, check=True)
        self.write("src/a.txt", _lines(43))
        subprocess.run(["git", "add", "-A", "."], cwd=str(sub), env=env, check=True)
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": "idxdir/index"}):
            expected = self.pid(cwd=sub, staged=True)  # idxdir is writable: plain write-tree
            self.assertNotEqual(expected, patchid.EMPTY)
            idxdir.chmod(0o555)  # the lock for idxdir/index cannot be created
            self.addCleanup(idxdir.chmod, 0o755)
            self._lock_failure_expected(cwd=sub, env=env)
            self.assertEqual(self.pid(cwd=sub, staged=True), expected)

    def test_a_non_lock_write_tree_failure_is_not_retried(self) -> None:
        self.seed()
        calls: List[tuple] = []

        def fake(cwd: Path, *args: str) -> tuple:
            calls.append(args)
            return 128, "", "fatal: something else is wrong with the index"

        with mock.patch.object(patchid, "_git_real", fake):
            result = patchid._write_tree(self.repo)
        self.assertEqual(result, (128, "", "fatal: something else is wrong with the index"))
        self.assertEqual(calls, [("write-tree",)])  # no rev-parse, no second write-tree
        with mock.patch.object(patchid, "_git_real", fake):
            with self.assertRaises(patchid.PatchIdError):
                patchid.compute(self.repo, staged=True)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions, not root")
    def test_a_failed_retry_returns_the_original_error(self) -> None:
        self.seed()
        self.write("src/a.txt", _lines(41))
        self.git("add", "-A")
        self._lock_git_dir()
        # The copy cannot be made: git's own lock failure comes back, nothing guessed.
        with mock.patch.object(patchid.shutil, "copyfile", side_effect=OSError("denied")):
            rc, out, err = patchid._write_tree(self.repo)
            self.assertEqual(rc, 128)
            self.assertEqual(out, "")
            self.assertIn("index.lock", err)
            with self.assertRaises(patchid.PatchIdError):
                patchid.compute(self.repo, staged=True)
        # The retried write-tree fails but prints something tree-like: never taken as the tree.
        real_run = patchid._run

        def failing_retry(args, cwd, env, stdin=b""):  # type: ignore[no-untyped-def]
            if env.get("GIT_INDEX_FILE", "").endswith("index") and list(args) == ["git", "write-tree"]:
                return subprocess.CompletedProcess(list(args), 1, b"0" * 40 + b"\n", b"boom")
            return real_run(args, cwd, env, stdin)

        with mock.patch.object(patchid, "_run", failing_retry):
            self.assertEqual(patchid._write_tree(self.repo), (rc, out, err))
            with self.assertRaises(patchid.PatchIdError):
                patchid.compute(self.repo, staged=True)

    def test_unmerged_index_is_still_an_error(self) -> None:
        self.seed()
        self.git("checkout", "-q", "-b", "other")
        self.write("src/a.txt", b"other\n")
        self.commit("other")
        self.git("checkout", "-q", "main")
        self.write("src/a.txt", b"main\n")
        self.commit("main")
        proc = subprocess.run(["git", "merge", "other"], cwd=str(self.repo), env=self.env, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        with self.assertRaises(patchid.PatchIdError):
            patchid.compute(self.repo, staged=True)


class RebaseAndChangeTests(GitRepoCase):
    def _feature_edit(self) -> None:
        self.git("checkout", "-q", "-b", "feature")
        self.write("src/a.txt", _lines(40).replace(b"line 20\n", b"line twenty\n"))
        self.commit("edit line 20")

    def test_rebase_onto_unrelated_upstream_commit_keeps_the_id(self) -> None:
        self.seed()
        self._feature_edit()
        before_head = self.git("rev-parse", "HEAD")
        before = self.pid(base="main")
        self.git("checkout", "-q", "main")
        # Line shift far from the hunk, plus unrelated files: P must not change (HD-36).
        self.write("src/a.txt", b"top 1\ntop 2\ntop 3\n" + _lines(40))
        self.write("src/b.txt", _lines(12, "bee"))
        self.write("other/c.txt", b"unrelated\n")
        self.commit("upstream")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), before_head)
        self.assertEqual(self.pid(base="main"), before)

    def test_context_line_change_changes_the_id(self) -> None:
        self.seed()
        self._feature_edit()
        before = self.pid(base="main")
        self.git("checkout", "-q", "main")
        self.write("src/a.txt", _lines(40).replace(b"line 18\n", b"line eighteen\n"))
        self.commit("upstream touches a context line")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.assertNotEqual(self.pid(base="main"), before)

    def test_content_whitespace_and_binary_changes_each_change_the_id(self) -> None:
        self.seed()
        variants: Dict[str, Dict[str, bytes]] = {
            "content": {"src/a.txt": _lines(40).replace(b"line 20\n", b"line twenty\n")},
            "content2": {"src/a.txt": _lines(40).replace(b"line 20\n", b"line twentY\n")},
            "whitespace": {"src/a.txt": _lines(40).replace(b"line 20\n", b"line  twenty\n")},
            "trailing_ws": {"src/a.txt": _lines(40).replace(b"line 20\n", b"line twenty \n")},
            "crlf": {"src/a.txt": _lines(40).replace(b"line 20\n", b"line twenty\r\n")},
            "binary": {"assets/blob.bin": BINARY_B},
            "binary2": {"assets/blob.bin": BINARY_B[:-1] + b"\x07"},
        }
        ids: Dict[str, str] = {}
        for name, files in variants.items():
            self.git("checkout", "-q", "-B", f"v-{name}", "main")
            for rel, data in files.items():
                self.write(rel, data)
            self.commit(name)
            ids[name] = self.pid(base="main")
        self.assertEqual(len(set(ids.values())), len(ids), ids)
        self.assertNotIn(patchid.EMPTY, ids.values())


class EmptyAndExcludeTests(GitRepoCase):
    def test_empty_diff_is_the_literal_empty(self) -> None:
        self.seed()
        self.assertEqual(self.pid(base="main"), patchid.EMPTY)
        self.assertEqual(self.pid(staged=True), patchid.EMPTY)
        proc = self.vr("patch-id", "--base", "main")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b"patch-id: empty", proc.stdout)

    def test_excluded_verdict_file_does_not_change_the_id(self) -> None:
        self.seed()
        self.git("checkout", "-q", "-b", "plain")
        self.write("src/a.txt", _lines(41))
        self.commit("change")
        plain = self.pid(base="main")
        self.git("checkout", "-q", "-b", "with-verdict", "main")
        self.write("src/a.txt", _lines(41))
        self.write(f".verifyrig/verdicts/{plain}.json", b'{"verdict": "PASS"}\n')
        self.write(".verifyrig/verdicts/nested/x.json", b"{}\n")
        self.commit("change + verdict")
        self.assertEqual(self.pid(base="main"), plain)
        self.git("checkout", "-q", "-b", "verdict-only", "main")
        self.write(".verifyrig/verdicts/only.json", b"{}\n")
        self.commit("verdict only")
        self.assertEqual(self.pid(base="main"), patchid.EMPTY)

    def test_exclude_is_limited_to_the_verdicts_directory(self) -> None:
        self.seed()
        self.git("checkout", "-q", "-b", "near-miss")
        self.write(".verifyrig/verdicts-extra/x.json", b"{}\n")
        self.write(".verifyrig/gates.json", b"{}\n")
        self.commit("near miss")
        self.assertNotEqual(self.pid(base="main"), patchid.EMPTY)


class HostileConfigTests(GitRepoCase):
    def _hostile_change(self) -> None:
        self.seed()
        self.write("src/blank.txt", b"a\n\nb\n\nc\n\nd\n")
        self.write("café/üml.txt", b"x\n")
        self.commit("more base")
        self.git("checkout", "-q", "-b", "feature")
        body = _lines(40).replace(b"line 5\n", b"line five\n").replace(b"line 30\n", b"line thirty\n")
        self.write("src/a.txt", body)
        self.write("src/blank.txt", b"a\n\nB\n\nc\n\nd\n")
        self.write("src/z_new.txt", _lines(10, "bee"))  # copy of b.txt: rename/copy bait
        (self.repo / "src" / "b.txt").unlink()
        self.write("assets/blob.bin", BINARY_B)
        self.write("café/üml.txt", b"y\n")
        self.commit("feature")
        self.write("src/a.txt", body + b"staged tail\n")
        self.git("add", "src/a.txt")

    def test_hostile_repo_config_env_and_attributes_have_no_effect(self) -> None:
        self._hostile_change()
        range_id = self.pid(base="main")
        staged_id = self.pid(staged=True)
        diff_before = patchid.compute(self.repo, base="main")[1]

        # Sanity: the a single hostile setting really changes a naive `git diff | git patch-id`.
        naive_diff = subprocess.run(
            ["git", "-c", "diff.context=10", "diff", "main", "HEAD"],
            cwd=str(self.repo), env=self.env, capture_output=True, check=True,
        ).stdout
        naive = subprocess.run(
            ["git", "patch-id", "--verbatim"], input=naive_diff,
            cwd=str(self.repo), env=self.env, capture_output=True, check=True,
        ).stdout.split()[0].decode()
        self.assertNotEqual(naive, range_id)

        order = self.root / "order.txt"
        order.write_bytes(b"src/z_new.txt\nassets/*\n*\n")
        hostile_attrs = self.root / "hostile.attributes"
        hostile_attrs.write_bytes(b"* diff=hostile\n*.txt -diff\n")
        settings = {
            "diff.noprefix": "true",
            "diff.mnemonicPrefix": "true",
            "diff.algorithm": "histogram",
            "diff.context": "10",
            "diff.interHunkContext": "20",
            "diff.orderFile": str(order),
            "diff.renames": "copies",
            "diff.relative": "true",
            "diff.suppressBlankEmpty": "true",
            "diff.indentHeuristic": "false",
            "diff.external": "verifyrig-hostile-external-diff-must-not-run",
            "diff.hostile.textconv": "verifyrig-hostile-textconv-must-not-run",
            "diff.hostile.binary": "true",
            "color.ui": "always",
            "color.diff": "always",
            "core.quotePath": "true",
            "core.autocrlf": "true",
            "core.eol": "crlf",
            "core.abbrev": "7",
            "core.attributesFile": str(hostile_attrs),
            "patchid.stable": "true",
            "patchid.verbatim": "false",
        }
        for key, value in settings.items():
            self.git("config", key, value)
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_bytes(b"* diff=hostile -text\n*.bin -binary\n")
        self.write(".gitattributes", b"* -diff\n")  # untracked worktree attributes
        (self.repo / "src" / "sub").mkdir(exist_ok=True)
        hostile_env = {
            "GIT_EXTERNAL_DIFF": "verifyrig-hostile-env-diff-must-not-run",
            "GIT_DIFF_OPTS": "--unified=9",
            "GIT_CONFIG_PARAMETERS": "'diff.context'='7' 'diff.noprefix'='true'",
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_ICASE_PATHSPECS": "1",
        }

        with mock.patch.dict(os.environ, hostile_env):
            sub = self.repo / "src" / "sub"
            self.assertEqual(self.pid(cwd=sub, base="main"), range_id)
            self.assertEqual(self.pid(cwd=sub, staged=True), staged_id)
            self.assertEqual(patchid.compute(sub, base="main")[1], diff_before)


class BaseResolutionTests(GitRepoCase):
    def test_no_resolvable_base_is_inconclusive_exit_3(self) -> None:
        self.seed()
        with self.assertRaises(patchid.PatchIdError) as ctx:
            patchid.compute(self.repo)
        self.assertEqual(ctx.exception.status, "INCONCLUSIVE")
        self.assertEqual(ctx.exception.exit_code, 3)
        proc = self.vr("patch-id", "--json")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(json.loads(proc.stdout)["status"], "INCONCLUSIVE")
        self.assertIn(b"INCONCLUSIVE", proc.stderr)
        self.assertEqual(self.vr("diff").returncode, 3)
        for remedy in (b"--base <ref>", b"VERIFYRIG_BASE=<ref>", b'"verdict": {"base": "<ref>"}', b"--staged",
                       b'"enforce_at": "commit"'):
            self.assertIn(remedy, proc.stderr)
        # enforce_at commit never picks a base: with no scope flag it selects the staged scope (D10)
        self.write(".verifyrig/gates.json", b'{"verdict": {"enforce_at": "commit"}}\n')
        proc = self.vr("patch-id", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["scope"], "staged")
        self.assertEqual(self.vr("patch-id", "--staged").returncode, 0)
        self.assertEqual(self.vr("patch-id", "--range").returncode, 3)  # an explicit range still needs a base
        env = dict(self.env, VERIFYRIG_BASE="no-such-ref")  # an explicit base wins over enforce_at
        proc = subprocess.run([sys.executable, str(VR), "patch-id"], cwd=str(self.repo), env=env,
                              capture_output=True, check=False)
        self.assertEqual(proc.returncode, 3)
        self.write(".verifyrig/gates.json", b'{"verdict": {"enforce_at": "commit", "base": "main"}}\n')
        self.assertEqual(json.loads(self.vr("patch-id", "--json").stdout)["scope"], "range")
        self.write(".verifyrig/gates.json", b'{"verdict": {"enforce_at": 1}}\n')
        self.assertEqual(self.vr("patch-id").returncode, 3)

    def test_explicit_bad_base_is_exit_3_and_never_falls_through(self) -> None:
        self.seed()
        self.assertEqual(self.vr("patch-id", "--base", "no-such-ref").returncode, 3)
        self.assertEqual(self.vr("patch-id", "--base", "--staged").returncode, 3)
        env = dict(self.env, VERIFYRIG_BASE="no-such-ref")
        proc = subprocess.run(
            [sys.executable, str(VR), "patch-id", "--base", "main"], cwd=str(self.repo), env=env,
            capture_output=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)  # --base outranks the env var
        proc = subprocess.run(
            [sys.executable, str(VR), "patch-id"], cwd=str(self.repo), env=env, capture_output=True, check=False
        )
        self.assertEqual(proc.returncode, 3)
        self.assertIn(b"VERIFYRIG_BASE", proc.stderr)

    def test_unrelated_histories_have_no_merge_base(self) -> None:
        self.seed()
        self.git("checkout", "-q", "--orphan", "island")
        self.write("island.txt", b"x\n")
        self.commit("island")
        proc = self.vr("patch-id", "--base", "main")
        self.assertEqual(proc.returncode, 3)
        self.assertIn(b"merge-base", proc.stderr)

    def test_gates_json_base_and_malformed_gates_json(self) -> None:
        self.seed()
        self.git("checkout", "-q", "-b", "feature")
        self.write("src/a.txt", _lines(41))
        self.commit("change")
        expected = self.pid(base="main")
        self.write(".verifyrig/gates.json", json.dumps({"verdict": {"base": "main"}}).encode())
        proc = self.vr("patch-id", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["patch_id"], expected)
        self.assertEqual(data["base"]["ref"], "main")
        self.write(".verifyrig/gates.json", b"{not json")
        self.assertEqual(self.vr("patch-id").returncode, 3)
        self.write(".verifyrig/gates.json", json.dumps({"verdict": {"base": 7}}).encode())
        self.assertEqual(self.vr("patch-id").returncode, 3)

    def test_upstream_fallback_for_trunk_push(self) -> None:
        self.seed()
        remote = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.write("src/a.txt", _lines(41))
        self.commit("unpushed on main")
        proc = self.vr("patch-id", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["base"]["ref"], "origin/main")
        self.assertEqual(data["patch_id"], self.pid(base="origin/main"))
        self.assertNotEqual(data["patch_id"], patchid.EMPTY)

    def test_missing_verbatim_support_is_a_config_error(self) -> None:
        self.seed()
        real_run = patchid._IsolatedGit.run

        def no_verbatim(iso: patchid._IsolatedGit, args: List[str], stdin: bytes = b""):
            if list(args[:2]) == ["patch-id", "--verbatim"]:
                return subprocess.CompletedProcess(args, 129, b"", b"error: unknown option `verbatim'")
            return real_run(iso, args, stdin)

        with mock.patch.object(patchid._IsolatedGit, "run", no_verbatim):
            with self.assertRaises(patchid.PatchIdError) as ctx:
                patchid.compute(self.repo, base="main")
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertIn("--verbatim", ctx.exception.message)

    def test_non_empty_diff_without_an_id_never_reports_empty(self) -> None:
        self.seed()
        self.git("checkout", "-q", "-b", "feature")
        self.write("src/a.txt", _lines(41))
        self.commit("change")
        real_run = patchid._IsolatedGit.run

        def silent_patch_id(iso: patchid._IsolatedGit, args: List[str], stdin: bytes = b""):
            if list(args[:1]) == ["patch-id"]:
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return real_run(iso, args, stdin)

        with mock.patch.object(patchid._IsolatedGit, "run", silent_patch_id):
            with self.assertRaises(patchid.PatchIdError):
                patchid.compute(self.repo, base="main")


class RouterAndInstallerTests(GitRepoCase):
    def test_vs_diff_prints_exactly_the_hashed_diff(self) -> None:
        self.seed()
        self.git("checkout", "-q", "-b", "feature")
        self.write("assets/blob.bin", BINARY_B)
        self.write("src/a.txt", _lines(41))
        self.commit("change")
        proc = self.vr("diff", "--base", "main")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, patchid.compute(self.repo, base="main")[1])
        self.assertIn(b"GIT binary patch", proc.stdout)

    def test_unknown_command_and_missing_command_exit_3(self) -> None:
        self.assertEqual(self.vr("gate", "--full").returncode, 3)
        self.assertEqual(self.vr().returncode, 3)
        self.assertEqual(self.vr("patch-id", "--staged", "--base", "main").returncode, 3)

    def test_installer_copies_the_core_and_it_runs_from_the_user_repo(self) -> None:
        self.seed()
        result = install_into_repo(KIT_ROOT, self.repo, profile="generic", dry_run=False)
        self.assertIn(".verifyrig/scripts/vr.py", result["copied"])
        self.assertIn(".verifyrig/scripts/verifyrig/patchid.py", result["copied"])
        self.assertIn(".verifyrig/scripts/verifyrig/__init__.py", result["copied"])
        self.git("add", "-A")
        expected = self.pid(staged=True)
        proc = self.vr("patch-id", "--staged", "--json", script=self.repo / ".verifyrig" / "scripts" / "vr.py")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["patch_id"], expected)


if __name__ == "__main__":
    unittest.main()
