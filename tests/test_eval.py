#!/usr/bin/env python3
"""S7 tokens, eval, honesty: grader isolation in run_replay.py, `vs revert-check`, read_when, honest wording."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_verdict import KIT_ROOT, RepoCase  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

import run_replay  # noqa: E402
import validate_kit  # noqa: E402
from verifystack import revertcheck  # noqa: E402

VS = KIT_ROOT / "scripts" / "vs.py"
PY = sys.executable
TASK = "Fix the rounding bug in src/rate.py.\nOnly this text is yours.\n"

AGENT = r'''
import os, sys
data = sys.stdin.read()
Path = __import__("pathlib").Path
Path(os.environ["VS_CAPTURE"]).write_text(data, encoding="utf-8")
Path(os.environ["VS_CAPTURE"] + ".env").write_text(repr(sorted(os.environ.items())), encoding="utf-8")
Path("agent_was_here.txt").write_text("x", encoding="utf-8")
'''

GRADER = r'''
import os, sys
from pathlib import Path
wt = Path(os.environ["VERIFYSTACK_TRIAL_WORKTREE"])
assert wt.is_dir(), "trial worktree missing"
assert (wt / "agent_was_here.txt").is_file(), "grader must run after the agent exited"
assert Path.cwd().resolve() == Path(__file__).resolve().parent, "grader cwd must be the grader dir"
assert (Path(__file__).resolve().parent / "expected.txt").read_text().strip() == "42"
sys.exit(0)
'''


def _q(path: Path) -> str:
    text = str(path)
    return '"%s"' % text if " " in text else text  # cmd.exe mis-parses two quoted tokens; quote only when needed


class ReplayIsolationTests(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.agent_dir = self.root / "agent_tools"
        self.agent_dir.mkdir()
        (self.agent_dir / "agent.py").write_text(AGENT, encoding="utf-8")
        self.task = self.agent_dir / "task.md"
        self.task.write_text(TASK, encoding="utf-8")
        self.grader = self.root / "grader"
        self.grader.mkdir()
        (self.grader / "check.py").write_text(GRADER, encoding="utf-8")
        (self.grader / "expected.txt").write_text("42\n", encoding="utf-8")
        self.capture = self.root / "capture.txt"
        self.agent_cmd = f"{_q(Path(PY))} {_q(self.agent_dir / 'agent.py')}"
        self.verify_cmd = f"{_q(Path(PY))} {_q(self.grader / 'check.py')}"

    def replay(self, **overrides):
        kwargs = dict(
            repo_root=self.repo,
            commit="HEAD",
            trials=1,
            verify_cmd=self.verify_cmd,
            agent_cmd=self.agent_cmd,
            grader_dir=self.grader,
            task=self.task,
        )
        kwargs.update(overrides)
        with mock.patch.dict(os.environ, {"VS_CAPTURE": str(self.capture)}):
            return run_replay.run_replay(**kwargs)

    def test_agent_stdin_is_only_the_task_and_grader_runs_after_in_its_own_dir(self) -> None:
        summary = self.replay()
        self.assertEqual(summary["passed_count"], 1, summary)
        self.assertTrue(summary["grader_isolated"])
        self.assertEqual(self.capture.read_text(encoding="utf-8"), TASK)
        env_dump = Path(str(self.capture) + ".env").read_text(encoding="utf-8")
        self.assertNotIn(str(self.grader), env_dump, "the agent environment must not mention the grader dir")
        self.assertNotIn("VERIFYSTACK_TRIAL_WORKTREE", env_dump)
        self.assertNotIn("expected.txt", env_dump)

    def test_grader_failure_fails_the_trial(self) -> None:
        (self.grader / "expected.txt").write_text("41\n", encoding="utf-8")
        summary = self.replay()
        self.assertEqual(summary["passed_count"], 0)
        self.assertEqual(summary["results"][0]["verify_rc"], 1)

    def test_refuses_grader_inside_the_repository(self) -> None:
        inside = self.repo / "tests" / "grader"
        inside.mkdir(parents=True)
        (inside / "expected.txt").write_text("42\n", encoding="utf-8")
        with self.assertRaises(run_replay.GraderLeakError) as ctx:
            self.replay(grader_dir=inside)
        self.assertIn("overlaps the repository", str(ctx.exception))
        self.assertFalse(self.capture.exists(), "the agent must never run on a refusal")

    def test_refuses_grader_in_a_linked_worktree_of_the_repo(self) -> None:
        linked = self.root / "linked"
        self.git("worktree", "add", "--detach", str(linked), "HEAD")
        self.addCleanup(self.git, "worktree", "remove", "--force", str(linked))
        gdir = linked.parent / "linked_grader"
        with self.assertRaises(run_replay.GraderLeakError):
            self.replay(grader_dir=linked)
        self.assertFalse(gdir.exists())

    def test_refuses_grader_blob_present_in_object_database(self) -> None:
        secret = b"the expected answer is 42 and the pass threshold is 0.9\n"
        self.write("notes/old-grader.txt", secret)
        self.commit("oops: a grader was committed once")
        self.git("rm", "-q", "notes/old-grader.txt")
        self.commit("remove it again (the blob stays in history)")
        (self.grader / "renamed.txt").write_bytes(secret)
        with self.assertRaises(run_replay.GraderLeakError) as ctx:
            self.replay()
        self.assertIn("object database", str(ctx.exception))
        self.assertFalse(self.capture.exists())

    def test_blob_check_also_runs_on_dry_run(self) -> None:
        secret = b"hidden threshold = 7\n"
        self.write("leak.txt", secret)
        self.commit("leak")
        (self.grader / "t.txt").write_bytes(secret)
        with self.assertRaises(run_replay.GraderLeakError):
            self.replay(dry_run=True)

    def test_refuses_empty_grader_dir_and_symlink(self) -> None:
        empty = self.root / "empty_grader"
        empty.mkdir()
        with self.assertRaises(run_replay.GraderLeakError):
            self.replay(grader_dir=empty)
        if hasattr(os, "symlink"):
            link_dir = self.root / "link_grader"
            link_dir.mkdir()
            try:
                os.symlink(str(self.grader / "expected.txt"), str(link_dir / "l.txt"))
            except OSError:
                self.skipTest("symlinks unavailable")
            with self.assertRaises(run_replay.GraderLeakError):
                self.replay(grader_dir=link_dir)

    def test_grader_dir_and_task_go_together_and_need_an_agent(self) -> None:
        with self.assertRaises(ValueError):
            self.replay(task=None)
        with self.assertRaises(ValueError):
            self.replay(grader_dir=None)
        with self.assertRaises(ValueError):
            self.replay(agent_cmd=None)

    def test_task_inside_the_grader_dir_is_refused(self) -> None:
        shutil.copy2(str(self.task), str(self.grader / "task.md"))
        with self.assertRaises(run_replay.GraderLeakError):
            self.replay(task=self.grader / "task.md")

    def test_cli_exits_3_on_refusal_and_0_on_success(self) -> None:
        inside = self.repo / "g"
        inside.mkdir()
        (inside / "e.txt").write_text("1", encoding="utf-8")
        base = ["--repo-root", str(self.repo), "--commit", "HEAD", "--trials", "1", "--verify-cmd", self.verify_cmd,
                "--agent-cmd", self.agent_cmd, "--task", str(self.task)]
        with mock.patch.dict(os.environ, {"VS_CAPTURE": str(self.capture)}):
            self.assertEqual(run_replay.main(base + ["--grader-dir", str(inside)]), 3)
            self.assertEqual(run_replay.main(base + ["--grader-dir", str(self.grader)]), 0)

    def test_without_a_grader_dir_the_agent_gets_no_stdin(self) -> None:
        probe = self.agent_dir / "probe.py"
        probe.write_text("import sys; sys.exit(0 if sys.stdin.read() == '' else 9)\n", encoding="utf-8")
        summary = run_replay.run_replay(
            self.repo, "HEAD", 1, f"{_q(Path(PY))} -c \"pass\"", agent_cmd=f"{_q(Path(PY))} {_q(probe)}"
        )
        self.assertEqual(summary["passed_count"], 1, summary)
        self.assertFalse(summary["grader_isolated"])


class RevertCheckTests(RepoCase):
    BUGGY = b"def add(a, b):\n    return a - b\n"
    FIXED = b"def add(a, b):\n    return a + b\n"
    TEST = (
        b"import os, sys, unittest\n"
        b"sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))\n"
        b"from calc import add\n\n\n"
        b"class T(unittest.TestCase):\n"
        b"    def test_add(self):\n"
        b"        self.assertEqual(add(1, 2), 3)\n\n\n"
        b"if __name__ == '__main__':\n    unittest.main()\n"
    )

    def setUp(self) -> None:
        super().setUp()
        self.git("checkout", "-q", "main")
        self.write("src/calc.py", self.BUGGY)
        self.commit("buggy calc on the base")
        self.git("checkout", "-q", "-b", "fix")
        self.cmd = [PY, "-m", "unittest", "discover", "-s", "tests"]

    def revert_check(self, *extra: str, cmd=None) -> subprocess.CompletedProcess:
        return self.vs("revert-check", "--base", "main", *extra, "--test-cmd", *(cmd or self.cmd))

    def test_passes_when_new_tests_fail_on_base(self) -> None:
        self.write("src/calc.py", self.FIXED)
        self.write("tests/test_calc.py", self.TEST)
        self.commit("fix add and test it")
        before = self.git("status", "--porcelain")
        proc = self.revert_check()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("PASS", proc.stdout.decode())
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1, "the disposable worktree must be removed")

    def test_fails_when_new_tests_pass_on_base(self) -> None:
        self.write("tests/test_calc.py", self.TEST.replace(b"a, b):\n", b"a, b):\n").replace(b"add(1, 2), 3", b"add(1, 1), 0"))
        self.commit("a test that the buggy base already satisfies")
        proc = self.revert_check()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("PASS on the base code", proc.stdout.decode())

    def test_fails_when_zero_tests_run(self) -> None:
        self.write("src/calc.py", self.FIXED)
        self.write("tests/test_empty.py", b"import unittest\n")
        self.commit("a test file with no tests")
        proc = self.revert_check()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("zero tests", proc.stdout.decode())

    def test_inconclusive_without_changed_test_files(self) -> None:
        self.write("src/calc.py", self.FIXED)
        self.commit("fix without a test")
        proc = self.revert_check()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_inconclusive_for_an_unrecognised_runner(self) -> None:
        self.write("tests/test_calc.py", self.TEST)
        self.commit("test")
        proc = self.revert_check(cmd=[PY, "-c", "import sys; sys.exit(1)"])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("not a recognised runner", proc.stdout.decode())

    def test_explicit_tests_must_be_changed_files_and_bad_base_is_config_error(self) -> None:
        self.write("tests/test_calc.py", self.TEST)
        self.commit("test")
        self.assertEqual(self.revert_check("--tests", "tests/nope.py").returncode, 3)
        proc = self.vs("revert-check", "--base", "no-such-ref", "--test-cmd", *self.cmd)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)

    def test_evaluate_table(self) -> None:
        ut = ["python3", "-m", "unittest"]
        cases = [
            (1, "Ran 3 tests in 0.1s\n\nFAILED (failures=1)", ut, revertcheck.EXIT_PASS),
            (0, "Ran 3 tests in 0.1s\n\nOK", ut, revertcheck.EXIT_FAIL),
            (0, "Ran 0 tests in 0.0s\n\nOK", ut, revertcheck.EXIT_FAIL),
            (5, "", ["pytest"], revertcheck.EXIT_FAIL),
            (1, "2 failed in 0.1s", ["pytest"], revertcheck.EXIT_PASS),
            (1, "boom", ["make", "test"], revertcheck.EXIT_INCONCLUSIVE),
        ]
        for rc, out, cmd, want in cases:
            self.assertEqual(revertcheck.evaluate(rc, out, cmd)[0], want, (rc, out, cmd))

    def test_test_path_detection(self) -> None:
        for yes in ("tests/test_a.py", "src/a_test.go", "web/app.test.ts", "pkg/__tests__/x.js", "spec/a_spec.rb", "src/FooTest.java"):
            self.assertTrue(revertcheck.is_test_path(yes), yes)
        for no in ("src/rate.py", "docs/testing.md", "src/contest.py"):
            self.assertFalse(revertcheck.is_test_path(no), no)


class HonestyAndReadWhenTests(unittest.TestCase):
    def kit_copy(self) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="vs-s7-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        dst = tmp / "kit"
        shutil.copytree(KIT_ROOT, dst, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        return dst

    def test_shipped_kit_validates(self) -> None:
        ok, errors = validate_kit.validate_kit(KIT_ROOT)
        self.assertTrue(ok, errors)

    def test_read_when_everywhere_and_trigger_is_gone(self) -> None:
        for f in sorted((KIT_ROOT / "principles").glob("*.md")) + sorted((KIT_ROOT / "playbooks").glob("*.md")):
            fm = validate_kit.extract_frontmatter(f.read_text(encoding="utf-8"))
            self.assertTrue(fm.get("read_when"), f.name)
            self.assertNotIn("trigger", fm, f.name)
        self.assertEqual(
            sorted(p.stem for p in (KIT_ROOT / "playbooks").glob("*.md")),
            sorted(validate_kit.extract_frontmatter(p.read_text(encoding="utf-8"))["id"] for p in (KIT_ROOT / "playbooks").glob("*.md")),
        )

    def test_okf_frontmatter_and_bundle_index(self) -> None:
        idx = validate_kit.extract_frontmatter((KIT_ROOT / "index.md").read_text(encoding="utf-8"))
        self.assertEqual(idx.get("type"), "bundle")
        self.assertTrue(idx.get("audience"))
        for f in sorted((KIT_ROOT / "principles").glob("*.md")):
            fm = validate_kit.extract_frontmatter(f.read_text(encoding="utf-8"))
            self.assertEqual(fm.get("type"), "principle", f.name)
            self.assertTrue(fm.get("title"), f.name)
            self.assertTrue(fm.get("audience"), f.name)
        for f in sorted((KIT_ROOT / "playbooks").glob("*.md")):
            fm = validate_kit.extract_frontmatter(f.read_text(encoding="utf-8"))
            self.assertEqual(fm.get("type"), "playbook", f.name)
            self.assertTrue(fm.get("title"), f.name)
            self.assertTrue(fm.get("audience"), f.name)
        for f in sorted((KIT_ROOT / "skills").glob("*/SKILL.md")):
            fm = validate_kit.extract_frontmatter(f.read_text(encoding="utf-8"))
            self.assertEqual(fm.get("type"), "skill", f.parent.name)
            self.assertTrue(fm.get("audience"), f.parent.name)

    def test_validator_rejects_missing_or_wrong_okf_fields(self) -> None:
        kit = self.kit_copy()
        pr = kit / "principles" / "no-silent-fallback.md"
        pr.write_text(pr.read_text(encoding="utf-8").replace("type: principle", "type: concept"), encoding="utf-8")
        pb = kit / "playbooks" / "ship.md"
        pb.write_text(pb.read_text(encoding="utf-8").replace("audience: [execution, verifier]\n", ""), encoding="utf-8")
        sk = kit / "skills" / "verify" / "SKILL.md"
        sk.write_text(sk.read_text(encoding="utf-8").replace("type: skill\n", ""), encoding="utf-8")
        errors = validate_kit.check_frontmatter_schemas(kit)
        joined = "\n".join(errors).replace("\\", "/")
        self.assertIn("principles/no-silent-fallback.md invalid type 'concept'", joined)
        self.assertIn("playbooks/ship.md missing frontmatter key 'audience'", joined)
        self.assertIn("skills/verify/SKILL.md missing frontmatter key 'type'", joined)

    def test_validator_rejects_missing_read_when_and_old_trigger(self) -> None:
        kit = self.kit_copy()
        pr = kit / "principles" / "no-silent-fallback.md"
        pr.write_text(pr.read_text(encoding="utf-8").replace("read_when:", "trigger:"), encoding="utf-8")
        pb = kit / "playbooks" / "ship.md"
        pb.write_text(pb.read_text(encoding="utf-8").replace("read_when:", "when:"), encoding="utf-8")
        errors = validate_kit.check_frontmatter_schemas(kit)
        joined = "\n".join(errors)
        self.assertIn("principles/no-silent-fallback.md missing frontmatter key 'read_when'", joined.replace("\\", "/"))
        self.assertIn("old frontmatter key 'trigger'", joined)
        self.assertIn("playbooks/ship.md missing frontmatter key 'read_when'", joined.replace("\\", "/"))

    def test_validator_rejects_replay_command_that_points_at_the_rubric(self) -> None:
        kit = self.kit_copy()
        prof = kit / "profiles" / "codex.yaml"
        text = prof.read_text(encoding="utf-8").replace("--task", "--prompt-file .verifystack/eval-benchmark.md --task")
        prof.write_text(text, encoding="utf-8")
        self.assertTrue(any("eval benchmark" in e for e in validate_kit.check_profiles(kit)))

    def test_shipped_profiles_do_not_point_the_agent_at_the_rubric(self) -> None:
        for prof in (KIT_ROOT / "profiles").glob("*.yaml"):
            for line in prof.read_text(encoding="utf-8").splitlines():
                if "recommended_command" in line:
                    self.assertNotIn("eval-benchmark", line, prof.name)
                    self.assertIn("--grader-dir", line, prof.name)

    def test_mutation_demoted_with_honest_wording(self) -> None:
        text = (KIT_ROOT / "principles" / "mutation-backed-tests.md").read_text(encoding="utf-8")
        fm = validate_kit.extract_frontmatter(text)
        self.assertEqual(fm["enforcement"], "soft")
        self.assertIn("does not run or enforce mutation testing", text)
        self.assertIn("vs revert-check", text)
        readme = (KIT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("100-point", readme)
        self.assertNotIn("physically block", readme)
        self.assertNotIn("mutation-kill parity", (KIT_ROOT / "skills" / "clean-diff" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIn("revert-check", (KIT_ROOT / "playbooks" / "bugfix.md").read_text(encoding="utf-8"))

    def test_eval_template_splits_task_from_grader_and_has_no_score(self) -> None:
        text = (KIT_ROOT / "templates" / "eval-benchmark.template.md").read_text(encoding="utf-8")
        self.assertIn("OUTSIDE the repository", text)
        self.assertIn("--grader-dir", text)
        self.assertNotIn("/100", text)
        self.assertNotIn("Layer 2 Score", text)
        self.assertFalse((KIT_ROOT / "templates" / "action-trace.template.md").exists())

    def test_arena_compares_verdicts_by_counts_and_promote_feedback_exists(self) -> None:
        arena = (KIT_ROOT / "skills" / "arena" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("CONFIRMED and PLAUSIBLE", arena)
        self.assertNotIn("criteria scores", arena)
        pf = KIT_ROOT / "skills" / "promote-feedback" / "SKILL.md"
        self.assertTrue(pf.is_file())
        pf_text = pf.read_text(encoding="utf-8")
        self.assertIn("read_when", pf_text)
        self.assertLessEqual(len(pf_text.splitlines()), 40)
        for token in ("helped", "hurt", "no_observed_effect", "confounded", "NO_ENTRY", "KEEP_BASE", "promote-feedback.template.md"):
            self.assertIn(token, pf_text)
        tmpl = (KIT_ROOT / "templates" / "promote-feedback.template.md").read_text(encoding="utf-8")
        for token in ("Workspace-Specific Facts", "Reusable General Procedure", "cue", "operation", "evidence", "NO_ENTRY", "KEEP_BASE"):
            self.assertIn(token, tmpl)

    def test_arena_compose_and_v06_benchmark_comparison(self) -> None:
        arena = (KIT_ROOT / "skills" / "arena" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("CONFIRMED and PLAUSIBLE", arena)
        self.assertNotIn("criteria scores", arena)
        for token in (
            "Selective Compose",
            "Artifact Contract",
            "failure-log evidence",
            "KEEP_BASE",
        ):
            self.assertIn(token, arena)
        bench = (KIT_ROOT / "docs" / "design" / "v0.6-benchmark.md").read_text(encoding="utf-8")
        for token in ("escalation-ladder", "arena", "Quality", "Cost", "Rework rounds", "KEEP_BASE"):
            self.assertIn(token, bench)

        eval_tmpl = (KIT_ROOT / "templates" / "eval-benchmark.template.md").read_text(encoding="utf-8")
        for token in ("harness_sha256", "rework_rounds", "cost_per_success", "KEEP_BASE"):
            self.assertIn(token, eval_tmpl)


if __name__ == "__main__":
    unittest.main()
