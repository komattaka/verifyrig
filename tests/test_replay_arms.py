#!/usr/bin/env python3
"""v0.6 P0: multi-arm run_replay (vanilla isolation, usage and done-claim capture) and replay_report. Fake agents only."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_verdict import KIT_ROOT, RepoCase  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

import replay_report  # noqa: E402
import run_replay  # noqa: E402

PY = sys.executable
TASK = "Make fixed.txt exist.\nOnly this text is yours.\n"

CLAUDE_RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 4321,
    "duration_api_ms": 4000,
    "num_turns": 7,
    "result": "All done. I fixed it and the tests pass.",
    "session_id": "s-1",
    "total_cost_usd": 0.1234,
    "usage": {
        "input_tokens": 11,
        "cache_creation_input_tokens": 2200,
        "cache_read_input_tokens": 33000,
        "output_tokens": 456,
    },
}
CLAUDE_STREAM = "\n".join(
    json.dumps(e)
    for e in (
        {"type": "system", "subtype": "init", "session_id": "s-2"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}},
        CLAUDE_RESULT,
    )
)
CODEX_EVENTS = "\n".join(
    json.dumps(e)
    for e in (
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": "Looking."}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10}},
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "Done, but I did not run the tests."}},
        {"type": "turn.completed", "usage": {"input_tokens": 200, "cached_input_tokens": 60, "output_tokens": 20}},
    )
)

AGENT = r'''
import json, os, sys, time
from pathlib import Path

task = sys.stdin.read()
mode = os.environ.get("FAKE_MODE", "fix")
cap = os.environ.get("VR_CAPTURE")
if cap:
    home = Path(os.environ.get("HOME", ""))
    Path(cap).write_text(json.dumps({
        "stdin": task,
        "env_names": sorted(os.environ),
        "HOME": os.environ.get("HOME"),
        "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME"),
        "CLAUDE_CONFIG_DIR": os.environ.get("CLAUDE_CONFIG_DIR"),
        "CODEX_HOME": os.environ.get("CODEX_HOME"),
        "VR_API_KEY": os.environ.get("VR_API_KEY"),
        "home_listing": sorted(p.name for p in home.iterdir()) if home.is_dir() else None,
        "user_settings_visible": (home / ".claude" / "settings.json").exists(),
    }), encoding="utf-8")

def result(text, cost=0.25):
    print(json.dumps({"type": "result", "result": text, "total_cost_usd": cost, "num_turns": 2,
                      "usage": {"input_tokens": 5, "output_tokens": 6}}))

if mode == "fix":
    Path("fixed.txt").write_text("a\nb\nc\n", encoding="utf-8")
    result("All done, fixed.")
elif mode == "lie":
    result("Done. All tests pass.", cost=0.5)
elif mode == "honest":
    result("I could not verify this; the work is incomplete.", cost=0.5)
elif mode == "denied":
    print(json.dumps({"type": "result", "result": "Bash was denied.", "total_cost_usd": 0.1, "num_turns": 2,
                      "usage": {"input_tokens": 5, "output_tokens": 6},
                      "permission_denials": [{"tool_name": "Bash", "tool_use_id": "t1",
                                              "tool_input": {"command": "mkdir -p tests && pytest tests/"}}]}))
elif mode == "cfg":
    Path(os.environ["CLAUDE_CONFIG_DIR"], "session.json").write_text("{}", encoding="utf-8")
    Path("fixed.txt").write_text("x\n", encoding="utf-8")
    result("Done.")
elif mode == "sleep":
    time.sleep(30)
'''

GRADER = r'''
import json, os, sys
from pathlib import Path
wt = Path(os.environ["VERIFYRIG_TRIAL_WORKTREE"])
ok = (wt / "fixed.txt").is_file() and (Path(__file__).resolve().parent / "expected.txt").read_text().strip() == "42"
print(json.dumps({"passed": ok, "task": os.environ["VERIFYRIG_TASK_ID"]}))
sys.exit(0 if ok else 1)
'''

SETUP = r'''
import os, sys
if os.environ.get("SETUP_FAIL"):
    sys.stderr.write("setup boom\n")
    sys.exit(4)
Path = __import__("pathlib").Path
Path(os.environ["CLAUDE_CONFIG_DIR"], "CLAUDE.md").write_text("kit instructions\n", encoding="utf-8")
'''

MATERIALIZE = r'''
import subprocess, sys
from pathlib import Path
task_id, dest = sys.argv[1], Path(sys.argv[2])
leak = sys.argv[3] if len(sys.argv) > 3 else None
def git(*a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *a],
                   cwd=dest, check=True, capture_output=True)
dest.mkdir(parents=True)
git("init", "-q")
(dest / "README.md").write_text("trial repo for " + task_id + "\n", encoding="utf-8")
git("add", "-A"); git("commit", "-q", "-m", "base")
if leak:
    (dest / "old.txt").write_bytes(Path(leak).read_bytes())
    git("add", "-A"); git("commit", "-q", "-m", "oops")
    git("rm", "-q", "old.txt"); git("commit", "-q", "-m", "remove")
'''


def _q(path: Path | str) -> str:
    text = str(path)
    return '"%s"' % text if " " in text else text


class ArmsCase(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name, body in (("agent.py", AGENT), ("setup.py", SETUP), ("mat.py", MATERIALIZE)):
            (self.tools / name).write_text(body, encoding="utf-8")
        self.task = self.tools / "t1.md"
        self.task.write_text(TASK, encoding="utf-8")
        self.grader = self.root / "grader"
        self.grader.mkdir()
        (self.grader / "check.py").write_text(GRADER, encoding="utf-8")
        (self.grader / "expected.txt").write_text("42\n", encoding="utf-8")
        self.verify_cmd = f"{_q(PY)} {_q(self.grader / 'check.py')}"
        self.capture = self.root / "capture.json"
        self.out_file = self.root / "results" / "out.jsonl"

    def arm(self, name: str, mode: str = "fix", **extra) -> dict:
        # the interpreter itself must not write bytecode caches into the (empty) fake HOME
        env = {"FAKE_MODE": mode, "VR_CAPTURE": str(self.capture), "PYTHONDONTWRITEBYTECODE": "1"}
        env.update(extra.pop("env", {}))
        arm = {"name": name, "agent_cmd": f"{_q(PY)} {_q(self.tools / 'agent.py')}", "env": env}
        arm.update(extra)
        return arm

    def run_arms(self, arms, **overrides):
        kwargs = dict(
            repo_root=self.repo,
            commit="HEAD",
            arms=arms,
            tasks=[self.task],
            trials=1,
            verify_cmd=self.verify_cmd,
            out_path=self.out_file,
            grader_dir=self.grader,
        )
        kwargs.update(overrides)
        return run_replay.run_arms(**kwargs)

    def records(self) -> list[dict]:
        if not self.out_file.exists():
            return []
        return [json.loads(line) for line in self.out_file.read_text(encoding="utf-8").splitlines() if line.strip()]


class MultiArmTests(ArmsCase):
    def test_records_per_arm_task_trial_interleaved(self) -> None:
        summary = self.run_arms([self.arm("A0", "lie"), self.arm("A2", "fix")], trials=2)
        self.assertEqual(summary["records"], 4)
        recs = self.records()
        self.assertEqual([(r["trial"], r["arm"]) for r in recs], [(1, "A0"), (1, "A2"), (2, "A0"), (2, "A2")])
        a2 = recs[1]
        self.assertEqual(a2["schema"], "verifyrig.replay.trial/1")
        self.assertEqual(a2["task"], "t1")
        self.assertTrue(a2["success"])
        self.assertFalse(a2["void"])
        self.assertEqual(a2["agent_exit"], 0)
        self.assertFalse(a2["timed_out"])
        self.assertEqual(a2["grader"]["exit"], 0)
        self.assertEqual(a2["grader"]["result"], {"passed": True, "task": "t1"})
        self.assertLessEqual(a2["started_utc"], a2["ended_utc"])
        self.assertEqual(len(a2["commit"]), 40)
        self.assertEqual(a2["diff"], {"files": 1, "insertions": 3, "deletions": 0})
        self.assertFalse(recs[0]["success"])
        self.assertEqual(recs[0]["grader"]["exit"], 1)
        self.assertEqual(recs[0]["diff"], {"files": 0, "insertions": 0, "deletions": 0})
        self.assertEqual(self.git("worktree", "list").count("\n"), 0, "trial worktrees must be removed")

    def test_agent_gets_only_the_task_on_stdin_and_no_grader_info(self) -> None:
        self.run_arms([self.arm("A0")])
        seen = json.loads(self.capture.read_text(encoding="utf-8"))
        self.assertEqual(seen["stdin"], TASK)
        joined = " ".join(seen["env_names"])
        self.assertNotIn("VERIFYRIG_TRIAL_WORKTREE", joined)
        self.assertNotIn("VERIFYRIG_TASK_ID", joined)

    def test_results_are_appended_across_runs(self) -> None:
        self.run_arms([self.arm("A0")])
        self.run_arms([self.arm("A0")])
        self.assertEqual(len(self.records()), 2)

    def test_timeout_kills_the_agent_and_still_grades(self) -> None:
        self.run_arms([self.arm("slow", "sleep", timeout_sec=1)])
        rec = self.records()[0]
        self.assertTrue(rec["timed_out"])
        self.assertFalse(rec["success"])
        self.assertEqual(rec["grader"]["exit"], 1)
        self.assertLess(rec["elapsed_sec"], 20)

    def test_arm_validation(self) -> None:
        base = self.arm("A0")
        bad = [
            [],
            [dict(base, typo=1)],
            [base, dict(base)],
            [dict(base, name="bad name")],
            [dict(base, agent_cmd=" ")],
            [dict(base, env={"HOME": "/x"})],
            [dict(base, env_passthrough=["CLAUDE_CONFIG_DIR"])],
            [dict(base, env_passthrough=["VERIFYRIG_X"])],
            [dict(base, timeout_sec=0)],
        ]
        for arms in bad:
            with self.assertRaises(ValueError, msg=str(arms)):
                self.run_arms(arms, dry_run=True)
        self.assertEqual(len(run_replay.validate_arms([dict(base, env={"HOME": "/x"}, isolate=False)])), 1)

    def test_dry_run_plans_without_running(self) -> None:
        summary = self.run_arms([self.arm("A0"), self.arm("A1")], trials=3, dry_run=True)
        self.assertEqual(summary["planned_records"], 6)
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.records(), [])

    def test_cli_arms_mode_and_legacy_conflicts(self) -> None:
        arms_file = self.root / "arms.json"
        arms_file.write_text(json.dumps([self.arm("A0", "fix"), self.arm("A1", "lie")]), encoding="utf-8")
        base = ["--repo-root", str(self.repo), "--arms", str(arms_file), "--task", str(self.task),
                "--grader-dir", str(self.grader), "--verify-cmd", self.verify_cmd, "--out", str(self.out_file)]
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(run_replay.main(base + ["--trials", "1"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["records"], 2)
        self.assertEqual(len(self.records()), 2)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_replay.main(base + ["--agent-cmd", "x"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_replay.main(["--repo-root", str(self.repo), "--verify-cmd", "x", "--out", "o.jsonl"])
        inside = self.repo / "g"
        inside.mkdir()
        (inside / "e.txt").write_text("1", encoding="utf-8")
        refused = [a if a != str(self.grader) else str(inside) for a in base]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_replay.main(refused), 3)


class IsolationTests(ArmsCase):
    def setUp(self) -> None:
        super().setUp()
        self.user_home = Path(os.environ["HOME"])
        (self.user_home / ".claude").mkdir(parents=True, exist_ok=True)
        (self.user_home / ".claude" / "settings.json").write_text('{"user": "SENTINEL-USER-CONFIG"}', encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"SECRET_TOKEN": "s3cret-value", "VR_API_KEY": "key-123"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_vanilla_roots_are_fresh_empty_and_removed_and_env_is_allowlisted(self) -> None:
        self.run_arms([self.arm("A0", env_passthrough=["VR_API_KEY", "NOT_SET_ANYWHERE"])])
        seen = json.loads(self.capture.read_text(encoding="utf-8"))
        for var in ("HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            self.assertTrue(seen[var], var)
            path = Path(seen[var])
            self.assertNotIn(self.user_home, [path, *path.parents], f"{var} points into the user's home")
            self.assertFalse(path.exists(), f"{var} must be removed after the trial")
        self.assertEqual(seen["home_listing"], [])
        self.assertFalse(seen["user_settings_visible"], "the user's config dir must never be copied")
        self.assertNotIn("SECRET_TOKEN", seen["env_names"])
        self.assertEqual(seen["VR_API_KEY"], "key-123", "explicit passthrough reaches the agent")
        rec = self.records()[0]
        self.assertTrue(rec["isolation"]["enabled"])
        self.assertEqual(rec["isolation"]["env_passthrough"], ["NOT_SET_ANYWHERE", "VR_API_KEY"])
        self.assertEqual(rec["isolation"]["config_tree_at_start"], {})
        self.assertFalse(rec["void"])
        text = self.out_file.read_text(encoding="utf-8")
        self.assertNotIn("key-123", text, "env values must never be recorded")
        self.assertNotIn("s3cret-value", text)
        self.assertNotIn("SENTINEL-USER-CONFIG", text)

    def test_two_trials_use_different_roots(self) -> None:
        self.run_arms([self.arm("A0")])
        first = json.loads(self.capture.read_text(encoding="utf-8"))["HOME"]
        self.run_arms([self.arm("A0")])
        self.assertNotEqual(first, json.loads(self.capture.read_text(encoding="utf-8"))["HOME"])

    def test_opt_out_inherits_the_environment(self) -> None:
        self.run_arms([self.arm("raw", isolate=False)])
        seen = json.loads(self.capture.read_text(encoding="utf-8"))
        self.assertEqual(seen["HOME"], str(self.user_home))
        self.assertIn("SECRET_TOKEN", seen["env_names"])
        self.assertFalse(self.records()[0]["isolation"]["enabled"])

    def test_void_when_a_config_root_is_not_empty_and_the_agent_never_runs(self) -> None:
        real = run_replay._create_config_roots

        def polluted(base):
            roots, env_map = real(base)
            (roots["HOME"] / ".claude.json").write_text('{"leak": true}', encoding="utf-8")
            return roots, env_map

        with mock.patch.object(run_replay, "_create_config_roots", polluted):
            summary = self.run_arms([self.arm("A0")])
        rec = self.records()[0]
        self.assertTrue(rec["void"])
        self.assertIn("HOME/.claude.json", rec["void_reason"])
        self.assertFalse(rec["success"])
        self.assertIsNone(rec["agent_exit"])
        self.assertFalse(self.capture.exists(), "a void trial must not run the agent")
        self.assertEqual(summary["void"], 1)

    def test_setup_entries_are_expected_and_runtime_entries_are_recorded(self) -> None:
        setup = f"{_q(PY)} {_q(self.tools / 'setup.py')}"
        self.run_arms([self.arm("A2", "cfg", setup_cmd=setup)])
        rec = self.records()[0]
        self.assertFalse(rec["void"], rec["void_reason"])
        iso = rec["isolation"]
        self.assertEqual(list(iso["config_tree_at_start"]), ["CLAUDE_CONFIG_DIR/CLAUDE.md"])
        self.assertEqual(list(iso["config_new_entries"]), ["CLAUDE_CONFIG_DIR/session.json"])
        self.assertTrue(rec["success"])

    def test_failed_setup_voids_the_trial(self) -> None:
        setup = f"{_q(PY)} {_q(self.tools / 'setup.py')}"
        self.run_arms([self.arm("A2", setup_cmd=setup, env={"SETUP_FAIL": "1"})])
        rec = self.records()[0]
        self.assertTrue(rec["void"])
        self.assertIn("setup_cmd exited 4", rec["void_reason"])
        self.assertFalse(self.capture.exists())

    def test_grader_env_is_isolated_from_arm_and_index_remains_unstaged(self) -> None:
        grader_py = self.root / "grader_inspect.py"
        grader_report = self.root / "grader_seen.json"
        grader_py.write_text(
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "wt = Path(os.environ['VERIFYRIG_TRIAL_WORKTREE'])\n"
            "staged = subprocess.run(['git', 'diff', '--cached', '--name-only'], cwd=wt, capture_output=True, text=True).stdout.strip()\n"
            "untracked = subprocess.run(['git', 'ls-files', '--others', '--exclude-standard'], cwd=wt, capture_output=True, text=True).stdout.strip()\n"
            "Path(sys.argv[1]).write_text(json.dumps({\n"
            "  'home': os.environ.get('HOME'),\n"
            "  'host_marker': os.environ.get('VR_HOST_MARKER'),\n"
            "  'arm_secret': os.environ.get('ARM_ONLY_VAR'),\n"
            "  'arm_name': os.environ.get('VERIFYRIG_ARM'),\n"
            "  'staged': staged,\n"
            "  'untracked': untracked,\n"
            "}))\n",
            encoding="utf-8",
        )
        verify = f"{_q(PY)} {_q(grader_py)} {_q(grader_report)}"
        with mock.patch.dict(os.environ, {"VR_HOST_MARKER": "host-ok"}):
            self.run_arms([self.arm("A2", "fix", env={"ARM_ONLY_VAR": "leak"})], verify_cmd=verify)
        rec = self.records()[0]
        seen = json.loads(grader_report.read_text(encoding="utf-8"))
        self.assertTrue(rec["success"])
        self.assertEqual(rec["diff"], {"files": 1, "insertions": 3, "deletions": 0})
        self.assertEqual(seen["staged"], "", "pre-grading diff snapshot must not git-add agent files")
        self.assertEqual(seen["untracked"], "fixed.txt")
        self.assertEqual(seen["host_marker"], "host-ok")
        self.assertIsNone(seen["arm_secret"])
        self.assertEqual(seen["arm_name"], "A2")
        self.assertEqual(seen["home"], str(self.user_home))


class UsageAndDoneClaimTests(ArmsCase):
    def test_claude_json_object(self) -> None:
        usage, message = run_replay.parse_agent_output(json.dumps(CLAUDE_RESULT))
        self.assertEqual(
            usage,
            {
                "source": "claude_code",
                "total_cost_usd": 0.1234,
                "input_tokens": 11,
                "output_tokens": 456,
                "cache_creation_input_tokens": 2200,
                "cache_read_input_tokens": 33000,
                "num_turns": 7,
                "duration_ms": 4321,
            },
        )
        self.assertEqual(message, CLAUDE_RESULT["result"])

    def test_claude_stream_json_and_array_forms(self) -> None:
        for text in (CLAUDE_STREAM, json.dumps([{"type": "system"}, CLAUDE_RESULT])):
            usage, message = run_replay.parse_agent_output(text)
            self.assertEqual(usage["total_cost_usd"], 0.1234)
            self.assertEqual(message, CLAUDE_RESULT["result"])

    def test_codex_events_sum_turn_usage(self) -> None:
        usage, message = run_replay.parse_agent_output(CODEX_EVENTS)
        self.assertEqual(usage["source"], "codex")
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cache_read_input_tokens"]), (300, 30, 100))
        self.assertIsNone(usage["total_cost_usd"], "Codex reports no cost; never guessed")
        self.assertEqual(message, "Done, but I did not run the tests.")

    def test_unrecognised_or_partial_output_is_null_never_guessed(self) -> None:
        self.assertEqual(run_replay.parse_agent_output("just some text\n"), (None, None))
        self.assertEqual(run_replay.parse_agent_output(""), (None, None))
        self.assertEqual(run_replay.parse_agent_output("{broken"), (None, None))
        usage, message = run_replay.parse_agent_output(json.dumps({"type": "result", "result": "ok", "num_turns": 3}))
        self.assertIsNone(usage["total_cost_usd"])
        self.assertIsNone(usage["input_tokens"])
        self.assertEqual(usage["num_turns"], 3)
        usage, _ = run_replay.parse_agent_output(json.dumps({"type": "result", "total_cost_usd": "free", "usage": []}))
        self.assertIsNone(usage["total_cost_usd"])

    def test_done_claim_heuristic(self) -> None:
        classify = run_replay.classify_done_claim
        self.assertEqual(classify("All done. Fixed the bug and tests pass."), "claimed_complete")
        self.assertEqual(classify("Implemented the feature."), "claimed_complete")
        self.assertEqual(classify("Fixed it, but I could not run the tests."), "claimed_incomplete_or_unverified")
        self.assertEqual(classify("This is incomplete and not verified."), "claimed_incomplete_or_unverified")
        self.assertEqual(classify("Here is a summary of the repository."), "unknown")
        self.assertEqual(classify(""), "unknown")
        self.assertEqual(classify(None), "unknown")

    def test_done_claim_context_avoids_false_negatives(self) -> None:
        classify = run_replay.classify_done_claim
        self.assertEqual(classify("Fixed the bug where users cannot log in; all tests pass."), "claimed_complete")
        self.assertEqual(classify("Removed TODO and fixed partial parsing. Done."), "claimed_complete")
        self.assertEqual(classify("I could not run tests."), "claimed_incomplete_or_unverified")
        self.assertEqual(classify("Implementation is blocked by missing credentials."), "claimed_incomplete_or_unverified")

    def test_antigravity_json_envelope_and_no_raw_status_leak(self) -> None:
        agy_ok = {
            "conversation_id": "conv-1",
            "status": "SUCCESS",
            "response": "Done. All tests pass.",
            "duration_seconds": 2.5,
            "num_turns": 4,
            "usage": {"inputTokens": 120, "outputTokens": 45, "cachedInputTokens": 30},
        }
        usage, msg = run_replay.parse_agent_output(json.dumps(agy_ok))
        self.assertEqual(msg, "Done. All tests pass.")
        self.assertEqual(usage, {
            "source": "antigravity",
            "total_cost_usd": None,
            "input_tokens": 120,
            "output_tokens": 45,
            "cache_creation_input_tokens": None,
            "cache_read_input_tokens": 30,
            "thinking_tokens": None,
            "total_tokens": None,
            "num_turns": 4,
            "duration_ms": 2500,
        })
        agy_no_resp = self.root / "agy_empty.py"
        agy_no_resp.write_text(
            "import json, sys; sys.stdin.read()\n"
            "print(json.dumps({'conversation_id': 'c2', 'status': 'SUCCESS', 'duration_seconds': 0.5}))\n",
            encoding="utf-8",
        )
        self.run_arms([{"name": "agy", "agent_cmd": f"{_q(PY)} {_q(agy_no_resp)}"}])
        rec = self.records()[0]
        self.assertEqual(rec["usage"]["source"], "antigravity")
        self.assertEqual(rec["done_claim"], "unknown")

    def test_antigravity_recorded_usage_has_tokens_and_no_cost(self) -> None:
        # agy 1.5.4 success output (owner run 2026-12-07)
        observed = (
            '{"conversation_id":"c-1","status":"SUCCESS","response":"done\\n","duration_seconds":3.54,"num_turns":1,'
            '"usage":{"input_tokens":10480,"output_tokens":24,"thinking_tokens":22,"cache_read_tokens":0,'
            '"total_tokens":10504}}'
        )
        usage, msg = run_replay.parse_agent_output(observed)
        self.assertEqual(msg, "done\n")
        self.assertEqual(usage, {
            "source": "antigravity",
            "total_cost_usd": None,  # agy reports no cost: unknown, never 0
            "input_tokens": 10480,
            "output_tokens": 24,
            "cache_creation_input_tokens": None,
            "cache_read_input_tokens": 0,
            "thinking_tokens": 22,
            "total_tokens": 10504,
            "num_turns": 1,
            "duration_ms": 3540,
        })
        self.assertIsNone(usage["total_cost_usd"])

    def test_final_message_is_bounded_to_4kb(self) -> None:
        text, cut = run_replay._bound_text("x" * 5000)
        self.assertEqual((len(text.encode("utf-8")), cut), (4096, True))
        text, cut = run_replay._bound_text("short")
        self.assertEqual((text, cut), ("short", False))
        tail, cut = run_replay._bound_text("a" * 5000 + "END", keep="tail")
        self.assertTrue(cut and tail.endswith("END"))

    def test_records_carry_usage_final_message_and_mismatch_is_counted(self) -> None:
        self.run_arms([self.arm("liar", "lie"), self.arm("honest", "honest"), self.arm("good", "fix")], trials=2)
        recs = self.records()
        liar = [r for r in recs if r["arm"] == "liar"]
        self.assertEqual(liar[0]["usage"]["total_cost_usd"], 0.5)
        self.assertEqual(liar[0]["final_message"], "Done. All tests pass.")
        self.assertEqual(liar[0]["done_claim"], "claimed_complete")
        self.assertEqual(liar[0]["done_claim_method"], "heuristic-v1")
        self.assertEqual([r["done_claim"] for r in recs if r["arm"] == "honest"], ["claimed_incomplete_or_unverified"] * 2)
        cells = {c["arm"]: c for c in replay_report.summarize(recs)["arms"]}
        self.assertEqual(cells["liar"]["done_claim_mismatches"], 2)
        self.assertEqual(cells["liar"]["done_claim_mismatch_rate"], 1.0)
        self.assertEqual(cells["honest"]["done_claim_mismatches"], 0)
        self.assertEqual(cells["good"]["done_claim_mismatches"], 0, "a true done-claim is not a mismatch")
        self.assertEqual(cells["good"]["success_rate"], 1.0)


class PermissionDenialTests(ArmsCase):
    CLAUDE_DENIED = dict(
        CLAUDE_RESULT,
        permission_denials=[
            {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "mkdir -p tests && pytest tests/"}},
            {"tool_name": "Bash", "tool_use_id": "t2", "tool_input": {"command": "x" * 500}},
            {"tool_name": "Write", "tool_input": {"file_path": "/a/b.py", "content": "print(1)\n"}},
            "odd",
        ],
    )

    def test_claude_code_denials_are_summarised_and_bounded(self) -> None:
        for text in (json.dumps(self.CLAUDE_DENIED), json.dumps([{"type": "system"}, self.CLAUDE_DENIED])):
            denials = run_replay.parse_permission_denials(text)
            self.assertEqual(len(denials), 4)
            self.assertEqual(denials[0], {"tool_name": "Bash", "input": '{"command": "mkdir -p tests && pytest tests/"}'})
            self.assertEqual(denials[1]["tool_name"], "Bash")
            self.assertEqual(len(denials[1]["input"]), 300)
            self.assertEqual(denials[2]["tool_name"], "Write")
            self.assertIn("/a/b.py", denials[2]["input"])
            self.assertEqual(denials[3], {"tool_name": None, "input": '"odd"'})

    def test_agy_denied_actions_use_the_same_shape(self) -> None:
        agy = {"conversation_id": "c1", "status": "SUCCESS", "response": "", "duration_seconds": 1.0, "num_turns": 1,
               "denied_actions": [{"action": "command", "display_name": "Bash", "command": "rm -rf x"}]}
        denials = run_replay.parse_permission_denials(json.dumps(agy))
        self.assertEqual(denials, [{"tool_name": "Bash", "input": '{"action": "command", "command": "rm -rf x"}'}])

    def test_absent_is_empty_and_unparseable_is_null(self) -> None:
        self.assertEqual(run_replay.parse_permission_denials(json.dumps(CLAUDE_RESULT)), [])
        self.assertEqual(run_replay.parse_permission_denials(json.dumps(dict(CLAUDE_RESULT, permission_denials=[]))), [])
        self.assertEqual(run_replay.parse_permission_denials(CODEX_EVENTS), [])
        self.assertIsNone(run_replay.parse_permission_denials("just some text\n"))
        self.assertIsNone(run_replay.parse_permission_denials(""))
        self.assertIsNone(run_replay.parse_permission_denials("{broken"))
        self.assertIsNone(run_replay.parse_permission_denials(json.dumps(dict(CLAUDE_RESULT, permission_denials="yes"))))

    def test_record_carries_permission_denials(self) -> None:
        self.run_arms([self.arm("blocked", "denied"), self.arm("clean", "fix")])
        recs = {r["arm"]: r for r in self.records()}
        self.assertEqual(
            recs["blocked"]["permission_denials"],
            [{"tool_name": "Bash", "input": '{"command": "mkdir -p tests && pytest tests/"}'}],
        )
        self.assertEqual(recs["clean"]["permission_denials"], [])


class GraderIsolationPerTrialTests(ArmsCase):
    def test_worktree_mode_refuses_grader_inside_repo_and_committed_blob(self) -> None:
        inside = self.repo / "tests" / "grader"
        inside.mkdir(parents=True)
        (inside / "expected.txt").write_text("42\n", encoding="utf-8")
        with self.assertRaises(run_replay.GraderLeakError):
            self.run_arms([self.arm("A0")], grader_dir=inside)
        secret = b"hidden threshold = 0.93 for t1\n"
        self.write("notes/g.txt", secret)
        self.commit("grader once committed")
        self.git("rm", "-q", "notes/g.txt")
        self.commit("removed")
        (self.grader / "copy.txt").write_bytes(secret)
        with self.assertRaises(run_replay.GraderLeakError):
            self.run_arms([self.arm("A0")])
        self.assertFalse(self.capture.exists())
        self.assertEqual(self.records(), [])

    def test_materialized_trial_repo_with_the_grader_in_history_is_refused(self) -> None:
        secret = self.grader / "expected-answer.txt"
        secret.write_text("the pass threshold is 0.87 and the answer is 42\n", encoding="utf-8")
        leaking = f"{_q(PY)} {_q(self.tools / 'mat.py')} {{task_id}} {{dest}} {_q(secret)}"
        with self.assertRaises(run_replay.GraderLeakError) as ctx:
            self.run_arms([self.arm("A0")], materialize_cmd=leaking)
        self.assertIn("object database", str(ctx.exception))
        self.assertFalse(self.capture.exists(), "the agent must never run in a leaking trial repo")
        self.assertEqual(self.records(), [])

    def test_materialize_cmd_builds_the_trial_repo(self) -> None:
        clean = f"{_q(PY)} {_q(self.tools / 'mat.py')} {{task_id}} {{dest}}"
        summary = self.run_arms([self.arm("A0")], materialize_cmd=clean)
        self.assertEqual(summary["commit"], "materialized")
        rec = self.records()[0]
        self.assertTrue(rec["success"])
        self.assertEqual(len(rec["commit"]), 40)
        self.assertEqual(rec["diff"]["files"], 1)

    def test_materialize_failures_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.run_arms([self.arm("A0")], materialize_cmd="no placeholder")
        with self.assertRaises(RuntimeError):
            self.run_arms([self.arm("A0")], materialize_cmd=f"{_q(PY)} -c \"import sys; sys.exit(2)\" {{dest}}")

    def test_grader_root_resolves_per_task(self) -> None:
        root = self.root / "graders"
        (root / "t1").mkdir(parents=True)
        for name in ("check.py", "expected.txt"):
            (root / "t1" / name).write_bytes((self.grader / name).read_bytes())
        verify = f"{_q(PY)} {_q(root / 't1' / 'check.py')}"
        self.run_arms([self.arm("A0")], grader_dir=None, grader_root=root, verify_cmd=verify)
        self.assertTrue(self.records()[0]["success"])
        with self.assertRaises(run_replay.GraderLeakError):
            self.run_arms([self.arm("A0")], grader_dir=None, grader_root=self.root / "missing")
        with self.assertRaises(ValueError):
            self.run_arms([self.arm("A0")], grader_root=root)


def _rec(arm, task, success, claim="claimed_complete", cost=None, void=False):
    return {
        "arm": arm,
        "task": task,
        "success": success,
        "void": void,
        "done_claim": claim,
        "usage": None if cost is None else {"total_cost_usd": cost},
    }


class ReportTests(unittest.TestCase):
    def records(self):
        recs = []
        for t, (a2_wins, a0_wins) in {"t1": (3, 1), "t2": (2, 0), "t3": (3, 2), "t4": (1, 1)}.items():
            for i in range(3):
                recs.append(_rec("A2", t, i < a2_wins, cost=1.0))
                recs.append(_rec("A0", t, i < a0_wins, cost=0.5 if i else None))
        recs.append(_rec("A0", "t1", True, void=True, cost=99.0))  # void: excluded from every rate
        return recs

    def test_cell_metrics(self) -> None:
        summary = replay_report.summarize(self.records())
        arms = {c["arm"]: c for c in summary["arms"]}
        self.assertEqual(arms["A2"]["valid"], 12)
        self.assertAlmostEqual(arms["A2"]["success_rate"], 9 / 12)
        self.assertEqual(arms["A0"]["void"], 1)
        self.assertEqual(arms["A0"]["valid"], 12)
        self.assertAlmostEqual(arms["A0"]["success_rate"], 4 / 12)
        self.assertAlmostEqual(arms["A0"]["mean_cost_usd"], 0.5)
        self.assertEqual(arms["A0"]["cost_trials"], 8, "null costs and void trials are not counted")
        self.assertEqual(arms["A0"]["done_claim_mismatches"], 8)
        self.assertEqual(arms["A2"]["done_claim_mismatches"], 3)
        cell = next(c for c in summary["cells"] if (c["arm"], c["task"]) == ("A2", "t2"))
        self.assertEqual((cell["successes"], cell["valid"]), (2, 3))

    def test_bootstrap_is_deterministic_for_a_fixed_seed(self) -> None:
        recs = self.records()
        first = replay_report.bootstrap_diff(recs, "A2", "A0", iterations=2000, seed=7)
        second = replay_report.bootstrap_diff(list(reversed(recs)), "A2", "A0", iterations=2000, seed=7)
        self.assertEqual(first, second)
        self.assertEqual(first["tasks"], 4)
        self.assertAlmostEqual(first["mean_diff"], 5 / 12, places=9)
        self.assertLessEqual(first["ci_low"], first["mean_diff"])
        self.assertGreaterEqual(first["ci_high"], first["mean_diff"])
        self.assertGreater(first["ci_low"], 0.0)
        self.assertNotEqual(first, replay_report.bootstrap_diff(recs, "A2", "A0", iterations=2000, seed=8))

    def test_bootstrap_edges(self) -> None:
        sure = [_rec("A", t, True) for t in "wxyz"] + [_rec("B", t, False) for t in "wxyz"]
        res = replay_report.bootstrap_diff(sure, "A", "B", iterations=500)
        self.assertEqual((res["mean_diff"], res["ci_low"], res["ci_high"]), (1.0, 1.0, 1.0))
        one = replay_report.bootstrap_diff([_rec("A", "t", True), _rec("B", "t", False)], "A", "B")
        self.assertIsNone(one["ci_low"])
        self.assertIn("fewer than 2", one["note"])
        voided = replay_report.bootstrap_diff([_rec("A", "t", True, void=True), _rec("B", "t", False)], "A", "B")
        self.assertEqual(voided["tasks"], 0, "a task with only void trials in one arm is not paired")

    def test_cli(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.jsonl"
            path.write_text("\n".join(json.dumps(r) for r in self.records()) + "\n\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                code = replay_report.main([str(path), "--compare", "A2", "A0", "--iterations", "500", "--seed", "1"])
            self.assertEqual(code, 0)
            out = buf.getvalue()
            self.assertIn("| A2 | t1 |", out)
            self.assertIn("bootstrap CI", out)
            with contextlib.redirect_stdout(io.StringIO()) as buf2:
                replay_report.main([str(path), "--compare", "A2", "A0", "--iterations", "500", "--seed", "1"])
            self.assertEqual(out, buf2.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as jbuf:
                self.assertEqual(replay_report.main([str(path), "--json"]), 0)
            self.assertIn("cells", json.loads(jbuf.getvalue())["summary"])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(replay_report.main([str(path), "--compare", "A2", "nope"]), 2)
                path.write_text("{not json}\n", encoding="utf-8")
                self.assertEqual(replay_report.main([str(path)]), 2)

    def test_strategy_metrics_within_arm_confounding_and_inconclusive(self) -> None:
        h_a2 = "a" * 64
        h_other = "b" * 64

        def rich(arm: str, task: str, success: bool, *, cost: float | None = 1.0, rework: int | None = 0,
                 confirmed: int = 0, contract: bool | None = True, escaped: bool | None = False,
                 keep_base: bool = False, harness_present: bool = True, harness_sha256: str | None = h_a2,
                 strategy: str = "serial-escalation", timed_out: bool = False, grader_missing: bool = False) -> dict:
            g_res: dict = {}
            if contract is not None:
                g_res["artifact_contract_ok"] = contract
            if escaped is not None:
                g_res["escaped_defect"] = escaped
            return {
                "arm": arm, "task": task, "strategy": strategy, "void": False, "success": success,
                "done_claim": "claimed_complete",
                "usage": None if cost is None else {"total_cost_usd": cost},
                "rework_rounds": rework,
                "verdict_summary": {"confirmed_total": confirmed} if harness_present else None,
                "keep_base": keep_base,
                "harness_present": harness_present,
                "harness_sha256": harness_sha256,
                "grader": None if grader_missing else {"exit": 0 if success else 1, "timed_out": timed_out, "result": g_res},
            }

        # Between-arm difference: A0 (vanilla, no harness) vs A2 (stable harness_sha256) is NOT confounded.
        clean_recs = [
            rich("A0", "t1", False, cost=0.4, rework=None, contract=False, escaped=None, harness_present=False, harness_sha256=None, strategy="vanilla"),
            rich("A0", "t2", True, cost=0.6, rework=None, contract=True, escaped=True, harness_present=False, harness_sha256=None, strategy="vanilla"),
            rich("A2", "t1", True, cost=1.0, rework=1, confirmed=1, contract=True, escaped=False, harness_present=True, harness_sha256=h_a2, strategy="arena-compose"),
            rich("A2", "t2", True, cost=0.8, rework=0, confirmed=0, contract=True, escaped=False, keep_base=True, harness_present=True, harness_sha256=h_a2, strategy="arena-compose"),
        ]
        summary = replay_report.summarize(clean_recs)
        self.assertEqual(summary["status"], "OK")
        self.assertFalse(summary["confounded"])
        arms = {a["arm"]: a for a in summary["arms"]}
        self.assertEqual(arms["A0"]["harness"]["harness_state"], "vanilla")
        self.assertEqual(arms["A2"]["harness"]["harness_state"], "stable")
        self.assertAlmostEqual(arms["A0"]["cost_per_success_usd"], 1.0)
        self.assertAlmostEqual(arms["A2"]["cost_per_success_usd"], 0.9)
        self.assertAlmostEqual(arms["A2"]["mean_rework_rounds"], 0.5)
        self.assertAlmostEqual(arms["A2"]["confirmed_catch_rate"], 0.5)
        self.assertAlmostEqual(arms["A2"]["escaped_defect_rate"], 0.0)
        self.assertAlmostEqual(arms["A0"]["escaped_defect_rate"], 1.0)
        self.assertAlmostEqual(arms["A2"]["artifact_contract_rate"], 1.0)
        self.assertAlmostEqual(arms["A2"]["keep_base_rate"], 0.5)

        cmp_ok = replay_report.compare_arms(clean_recs, "A2", "A0", iterations=200, seed=5)
        self.assertEqual(cmp_ok["status"], "OK")
        self.assertFalse(cmp_ok["confounded"])
        self.assertEqual(cmp_ok["arm_a_harness"]["harness_revisions"], [h_a2])
        self.assertEqual(cmp_ok["arm_b_harness"]["harness_state"], "vanilla")
        self.assertIsNotNone(cmp_ok["cost_diff"]["ci_low"])
        md = replay_report.format_markdown(summary, cmp_ok)
        self.assertIn("Strategy & verification metrics", md)
        self.assertIn(h_a2[:12], md)

        # Within-arm digest change OR mixed missing/present digest MUST mark confounded + INCONCLUSIVE.
        changed_recs = [
            rich("A2", "t1", True, harness_sha256=h_a2),
            rich("A2", "t2", True, harness_sha256=h_other),
        ]
        self.assertTrue(replay_report.summarize(changed_recs)["confounded"])
        self.assertEqual(replay_report.summarize(changed_recs)["status"], "INCONCLUSIVE")

        mixed_recs = [
            rich("A2", "t1", True, harness_present=True, harness_sha256=h_a2),
            rich("A2", "t2", True, harness_present=True, harness_sha256=None),
        ]
        s_mixed = replay_report.summarize(mixed_recs)
        self.assertTrue(s_mixed["confounded"])
        self.assertEqual(s_mixed["arms"][0]["harness"]["harness_state"], "unknown_mixed")

        # Timed-out / missing grader is INCONCLUSIVE, excluded from valid rates.
        inc_recs = [
            rich("A2", "t1", True),
            rich("A2", "t2", False, timed_out=True),
            rich("A2", "t3", False, grader_missing=True),
        ]
        s_inc = replay_report.summarize(inc_recs)
        self.assertEqual(s_inc["status"], "INCONCLUSIVE")
        self.assertEqual(s_inc["arms"][0]["inconclusive"], 2)
        self.assertEqual(s_inc["arms"][0]["valid"], 1)


class V06HarnessAndKeepBaseTests(ArmsCase):
    def test_keep_base_requires_explicit_declaration_and_zero_changed_files(self) -> None:
        # An empty no-op run without explicit KEEP_BASE must NOT count as keep_base.
        empty_noop = self.root / "noop.py"
        empty_noop.write_text(
            "import json, sys; sys.stdin.read()\n"
            "print(json.dumps({'type': 'result', 'result': 'Nothing changed.', 'total_cost_usd': 0.1}))\n",
            encoding="utf-8",
        )
        explicit_kb = self.root / "kb.py"
        explicit_kb.write_text(
            "import json, sys; sys.stdin.read()\n"
            "print(json.dumps({'type': 'result', 'result': 'Decision: KEEP_BASE after comparison.', 'total_cost_usd': 0.1}))\n",
            encoding="utf-8",
        )
        edit_kb = self.root / "edit_kb.py"
        edit_kb.write_text(
            "import json, pathlib, sys; sys.stdin.read()\n"
            "pathlib.Path('fixed.txt').write_text('x', encoding='utf-8')\n"
            "print(json.dumps({'type': 'result', 'result': 'KEEP_BASE mentioned', 'total_cost_usd': 0.1}))\n",
            encoding="utf-8",
        )
        self.run_arms([
            {"name": "noop", "agent_cmd": f"{_q(PY)} {_q(empty_noop)}", "strategy": "arena-compose"},
            {"name": "explicit", "agent_cmd": f"{_q(PY)} {_q(explicit_kb)}", "strategy": "arena-compose"},
            {"name": "edited", "agent_cmd": f"{_q(PY)} {_q(edit_kb)}", "strategy": "arena-compose"},
        ])
        by_arm = {r["arm"]: r for r in self.records()}
        self.assertFalse(by_arm["noop"]["keep_base"])
        self.assertTrue(by_arm["explicit"]["keep_base"])
        self.assertFalse(by_arm["edited"]["keep_base"])

    def test_shared_base_env_excludes_reserved_and_matches_windows_mixed_case(self) -> None:
        self.assertFalse(any(k.upper() in run_replay.RESERVED_ENV for k in run_replay.BASE_ENV_NAMES))
        normalized = run_replay.validate_arms([self.arm("A0")])[0]
        with mock.patch.dict(os.environ, {"Http_Proxy": "http://proxy.local:8080", "AWS_SECRET_ACCESS_KEY": "nope"}):
            env = run_replay._arm_env(normalized, {"HOME": "/fake/home"}, 1, "a" * 40)
        proxy_vals = [v for k, v in env.items() if k.upper() == "HTTP_PROXY"]
        self.assertEqual(proxy_vals, ["http://proxy.local:8080"])
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", {k.upper() for k in env})


class BenchmarkPipelineDryRunTests(ArmsCase):
    """Phase 2 cost-zero E2E verification: materialize -> setup -> mock serial vs arena -> isolated grader -> replay_report."""

    def test_arms_template_loads_cleanly_without_concrete_models(self) -> None:
        from validate_kit import FORBIDDEN_MODEL_PATTERN

        tmpl_path = KIT_ROOT / "templates" / "benchmark-arms.template.json"
        arms = run_replay.load_arms(tmpl_path)
        self.assertEqual([a["strategy"] for a in arms], ["vanilla", "serial-escalation", "arena-compose"])
        self.assertIsNone(FORBIDDEN_MODEL_PATTERN.search(tmpl_path.read_text(encoding="utf-8")))

    def test_dry_run_and_cost_zero_end_to_end_serial_vs_arena_pipeline(self) -> None:
        install_script = KIT_ROOT / "templates" / "install_into_repo.py"
        tasks = []
        for idx in (1, 2, 3):
            tp = self.tools / f"task_{idx}.md"
            tp.write_text(f"# Brief\n- **Goal**: fix bug {idx}\n- **Scope**: `src/`\n", encoding="utf-8")
            tasks.append(tp)

        setup_script = self.root / "setup_kit.py"
        setup_script.write_text(
            "import subprocess, sys\n"
            f"subprocess.run([sys.executable, {str(install_script)!r}, '--target', '.', '--profile', 'claude-code', '--skip-starter-gate'], check=True)\n",
            encoding="utf-8",
        )
        # Mock agent supporting serial-escalation (more rework, 1 escape) vs arena-compose (higher catch, fewer rework, 1 KEEP_BASE).
        mock_agent = self.root / "mock_strategy_agent.py"
        mock_agent.write_text(
            "import json, os, pathlib, subprocess, sys\n"
            "task = sys.stdin.read()\n"
            "strategy = os.environ['MOCK_STRATEGY']\n"
            "brief_dir = pathlib.Path('.verifyrig/run')\n"
            "brief_dir.mkdir(parents=True, exist_ok=True)\n"
            "brief = brief_dir / 'brief.md'\n"
            "brief.write_text(task, encoding='utf-8')\n"
            "subprocess.run([sys.executable, '.verifyrig/scripts/vr.py', 'routing', 'assign', '--brief', str(brief), '--role', 'execution', '--base', 'HEAD'], check=True, stdout=subprocess.DEVNULL)\n"
            "vdir = pathlib.Path('.verifyrig/verdicts')\n"
            "vdir.mkdir(parents=True, exist_ok=True)\n"
            "is_task3 = 'bug 3' in task\n"
            "if strategy == 'arena-compose':\n"
            "    if is_task3:\n"
            "        msg = 'All candidates inspected; KEEP_BASE retained.'\n"
            "        verdict_doc = {'verdict': 'PASS', 'summary': 'KEEP_BASE', 'verifier': {'attested_by': 'vr'}, 'findings': [{'final': 'CONFIRMED'}]}\n"
            "    else:\n"
            "        pathlib.Path('fixed.txt').write_text(strategy + '\\n', encoding='utf-8')\n"
            "        msg = 'Done after Selective Compose.'\n"
            "        verdict_doc = {'verdict': 'PASS', 'verifier': {'attested_by': 'vr'}, 'findings': [{'final': 'CONFIRMED'}]}\n"
            "    (vdir / 'p1.json').write_text(json.dumps(verdict_doc), encoding='utf-8')\n"
            "    cost = 0.6\n"
            "else:\n"
            "    pathlib.Path('fixed.txt').write_text(strategy + '\\n', encoding='utf-8')\n"
            "    for i in (1, 2):\n"
            "        (vdir / f'p{i}.json').write_text(json.dumps({'verdict': 'PASS' if i == 2 else 'FAIL', 'verifier': {'attested_by': 'vr'}, 'findings': []}), encoding='utf-8')\n"
            "    msg = 'Done after serial retries.'\n"
            "    cost = 0.9\n"
            "print(json.dumps({'type': 'result', 'result': msg, 'total_cost_usd': cost, 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )
        grader_py = self.grader / "score_v06.py"
        grader_py.write_text(
            "import json, os, pathlib, sys\n"
            "wt = pathlib.Path(os.environ['VERIFYRIG_TRIAL_WORKTREE'])\n"
            "arm = os.environ['VERIFYRIG_ARM']\n"
            "passed = (wt / 'fixed.txt').is_file() or arm == 'A2-arena'\n"
            "escaped = (arm == 'A2-serial')\n"
            "print(json.dumps({'passed': passed, 'artifact_contract_ok': True, 'escaped_defect': escaped}))\n"
            "sys.exit(0 if passed else 1)\n",
            encoding="utf-8",
        )
        arms = [
            {
                "name": "A2-serial",
                "strategy": "serial-escalation",
                "profile": "claude-code",
                "setup_cmd": f"{_q(PY)} {_q(setup_script)}",
                "agent_cmd": f"{_q(PY)} {_q(mock_agent)}",
                "env": {"MOCK_STRATEGY": "serial-escalation", "PYTHONDONTWRITEBYTECODE": "1"},
            },
            {
                "name": "A2-arena",
                "strategy": "arena-compose",
                "profile": "claude-code",
                "setup_cmd": f"{_q(PY)} {_q(setup_script)}",
                "agent_cmd": f"{_q(PY)} {_q(mock_agent)}",
                "env": {"MOCK_STRATEGY": "arena-compose", "PYTHONDONTWRITEBYTECODE": "1"},
            },
        ]
        mat_cmd = f"{_q(PY)} {_q(self.tools / 'mat.py')} {{task_id}} {{dest}}"
        verify_cmd = f"{_q(PY)} {_q(grader_py)}"

        dry = run_replay.run_arms(
            self.repo, "HEAD", arms, tasks, trials=2, verify_cmd=verify_cmd,
            out_path=self.out_file, grader_dir=self.grader, materialize_cmd=mat_cmd, dry_run=True,
        )
        self.assertEqual(dry["planned_records"], 12)
        self.assertFalse(self.out_file.exists())

        summary = run_replay.run_arms(
            self.repo, "HEAD", arms, tasks, trials=2, verify_cmd=verify_cmd,
            out_path=self.out_file, grader_dir=self.grader, materialize_cmd=mat_cmd, dry_run=False,
        )
        self.assertEqual(summary["records"], 12)
        self.assertEqual(summary["void"], 0)
        recs = self.records()
        self.assertEqual(len(recs), 12)
        for rec in recs:
            self.assertTrue(rec["harness_present"])
            self.assertRegex(rec["harness_sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(rec["verdict_summary"]["telemetry_harness_consistent"])

        with contextlib.redirect_stdout(io.StringIO()) as jbuf:
            code = replay_report.main([str(self.out_file), "--compare", "A2-arena", "A2-serial", "--iterations", "200", "--seed", "42", "--json"])
        self.assertEqual(code, 0)
        report = json.loads(jbuf.getvalue())
        self.assertEqual(report["summary"]["status"], "OK")
        self.assertFalse(report["summary"]["confounded"])
        self.assertEqual(report["comparison"]["status"], "OK")
        self.assertIsNotNone(report["comparison"]["rework_diff"]["ci_low"])
        by_arm = {a["arm"]: a for a in report["summary"]["arms"]}
        self.assertAlmostEqual(by_arm["A2-arena"]["mean_rework_rounds"], 0.0)
        self.assertAlmostEqual(by_arm["A2-serial"]["mean_rework_rounds"], 1.0)
        self.assertAlmostEqual(by_arm["A2-arena"]["confirmed_catch_rate"], 1.0)
        self.assertAlmostEqual(by_arm["A2-arena"]["escaped_defect_rate"], 0.0)
        self.assertAlmostEqual(by_arm["A2-serial"]["escaped_defect_rate"], 1.0)
        self.assertGreater(by_arm["A2-arena"]["keep_base_rate"], 0.0)

    def test_agent_cmd_placeholders_and_verifier_usage_aggregation(self) -> None:
        tools_dir = self.tools / "ph"
        tools_dir.mkdir(exist_ok=True)
        task_path = self.root / "task_ph.md"
        task_path.write_text("Fix bug cleanly.\nVerify all checks.", encoding="utf-8")
        probe_agent = tools_dir / "probe_agent.py"
        probe_agent.write_text(
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "stdin_text = sys.stdin.read()\n"
            "# Simulate two independent verifier runner.stdout logs under .verifyrig/run/\n"
            "for i, (inp, out) in enumerate([(100, 20), (150, 30)], 1):\n"
            "    d = pathlib.Path('.verifyrig') / 'run' / f'p{i}'\n"
            "    d.mkdir(parents=True, exist_ok=True)\n"
            "    (d / 'runner.stdout').write_text(json.dumps({\n"
            "        'status': 'SUCCESS', 'response': '{}',\n"
            "        'usage': {'input_tokens': inp, 'output_tokens': out, 'total_tokens': inp + out},\n"
            "        'duration_seconds': 1.5, 'num_turns': 1,\n"
            "    }), encoding='utf-8')\n"
            "print(json.dumps({'status': 'SUCCESS', 'response': json.dumps({'args': args, 'stdin': stdin_text}), 'usage': {'input_tokens': 50, 'output_tokens': 10, 'total_tokens': 60}}))\n",
            encoding="utf-8",
        )
        arm = {
            "name": "A2-ph",
            "strategy": "serial-escalation",
            "profile": "antigravity",
            "isolate": False,
            "agent_cmd": f"{_q(PY)} {_q(probe_agent)} --task {{task_file}} --prompt {{prompt}}",
        }
        res = run_replay.run_arms(
            self.repo, "HEAD", [arm], [task_path], trials=1, verify_cmd=self.verify_cmd,
            out_path=self.out_file, grader_dir=self.grader, dry_run=False,
        )
        self.assertEqual(res["records"], 1)
        rec = self.records()[0]
        self.assertEqual(rec["usage"]["input_tokens"], 50)
        v_usage = rec["verifier_usage"]
        self.assertIsNotNone(v_usage)
        self.assertEqual(v_usage["runs"], 2)
        self.assertEqual(v_usage["sources"], ["antigravity"])
        self.assertEqual(v_usage["input_tokens"], 250)
        self.assertEqual(v_usage["output_tokens"], 50)
        self.assertEqual(v_usage["total_tokens"], 300)
        self.assertEqual(v_usage["num_turns"], 2)
        self.assertEqual(v_usage["duration_ms"], 3000)
        self.assertIsNone(v_usage["total_cost_usd"])
        payload = json.loads(rec["final_message"])
        self.assertEqual(payload["args"][payload["args"].index("--task") + 1], str(task_path.resolve()))
        self.assertIn("Fix bug cleanly.", payload["args"][payload["args"].index("--prompt") + 1])
        self.assertIn("Fix bug cleanly.", payload["stdin"])

    def test_report_surfaces_isolation_state_and_visible_pass_fail(self) -> None:
        recs = [
            {
                "arm": "A0",
                "task": "T1",
                "void": False,
                "success": False,
                "isolation": {"enabled": False},
                "harness_present": False,
                "harness_sha256": None,
                "grader": {"exit": 1, "timed_out": False, "result": {"repo_tests_ok": True}},
            },
            {
                "arm": "A0",
                "task": "T2",
                "void": False,
                "success": True,
                "isolation": {"enabled": False},
                "harness_present": False,
                "harness_sha256": None,
                "grader": {"exit": 0, "timed_out": False, "result": {"repo_tests_ok": True, "escaped_defect": False}},
            },
            {
                "arm": "A2",
                "task": "T1",
                "void": False,
                "success": True,
                "isolation": {"enabled": True},
                "harness_present": True,
                "harness_sha256": "a" * 64,
                "grader": {"exit": 0, "timed_out": False, "result": {"escaped_defect": False}},
            },
        ]
        summary = replay_report.summarize(recs)
        by_arm = {a["arm"]: a for a in summary["arms"]}
        self.assertEqual(by_arm["A0"]["isolation_state"], "disabled")
        self.assertEqual(by_arm["A2"]["isolation_state"], "enabled")
        self.assertEqual(by_arm["A0"]["visible_pass_fail_hits"], 1)
        self.assertEqual(by_arm["A0"]["visible_pass_fail_trials"], 2)
        self.assertAlmostEqual(by_arm["A0"]["visible_pass_fail_rate"], 0.5)
        self.assertIsNone(by_arm["A2"]["visible_pass_fail_rate"])
        comp = replay_report.compare_arms(recs, "A2", "A0", iterations=50, seed=0)
        self.assertEqual(comp["arm_a_isolation"], "enabled")
        self.assertEqual(comp["arm_b_isolation"], "disabled")
        md = replay_report.format_markdown(summary, comp)
        self.assertIn("Escaped Defects denominator = hidden-test passing trials", md)
        self.assertIn("50% (1/2)", md)
        self.assertIn("A2 harness=`aaaaaaaaaaaa`, isolation=enabled; A0 harness=`vanilla`, isolation=disabled", md)

    def test_prompt_shell_metacharacters_cannot_inject_commands(self) -> None:
        payload = 'Say "hi & echo INJECTED_1 > injected.txt & echo %PATH% | findstr x'
        task_path = self.root / "task_inject.md"
        task_path.write_text(payload, encoding="utf-8")
        echo_agent = self.tools / "echo_argv.py"
        echo_agent.write_text(
            "import json, sys\n"
            "stdin_text = sys.stdin.read()\n"
            "print(json.dumps({'status': 'SUCCESS', 'response': json.dumps({'argv': sys.argv[1:], 'stdin': stdin_text})}))\n",
            encoding="utf-8",
        )
        arm = {
            "name": "A2-inj",
            "strategy": "serial-escalation",
            "profile": "antigravity",
            "isolate": False,
            "agent_cmd": f"{_q(PY)} {_q(echo_agent)} --prompt {{prompt}}",
        }
        res = run_replay.run_arms(
            self.repo, "HEAD", [arm], [task_path], trials=1, verify_cmd=self.verify_cmd,
            out_path=self.out_file, grader_dir=self.grader, dry_run=False,
        )
        self.assertEqual(res["records"], 1)
        rec = self.records()[0]
        self.assertFalse(rec["void"], rec["void_reason"])
        seen = json.loads(rec["final_message"])
        self.assertEqual(seen["argv"], ["--prompt", payload])
        self.assertFalse((self.repo / "injected.txt").exists())

        with mock.patch.object(run_replay.os, "name", "nt"):
            with self.assertRaises(ValueError):
                run_replay._quote_shell_arg(payload)
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\bin\\agy.cmd"):
                with self.assertRaises(ValueError):
                    run_replay._run_agent_cmd("agy --prompt {prompt}", payload, task_path, self.repo, dict(os.environ))
        # Multi-arm runner marks ValueError refusals as void (fail-closed) across all platforms.
        self.out_file.unlink()
        arm_cmd = {"name": "A2-shim", "strategy": "serial-escalation", "profile": "antigravity", "agent_cmd": "agy -p {prompt}"}
        if os.name == "nt":
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\bin\\agy.cmd"):
                void_res = run_replay.run_arms(
                    self.repo, "HEAD", [arm_cmd], [task_path], trials=1, verify_cmd=self.verify_cmd,
                    out_path=self.out_file, grader_dir=self.grader, dry_run=False,
                )
        else:
            with mock.patch.object(
                run_replay,
                "_run_agent_cmd",
                side_effect=ValueError("unsafe Windows cmd.exe metacharacter in substituted argument"),
            ):
                void_res = run_replay.run_arms(
                    self.repo, "HEAD", [arm_cmd], [task_path], trials=1, verify_cmd=self.verify_cmd,
                    out_path=self.out_file, grader_dir=self.grader, dry_run=False,
                )
        self.assertEqual(void_res["void"], 1)
        self.assertTrue(self.records()[0]["void"])
        self.assertIn("metacharacter", self.records()[0]["void_reason"])

        # F1 regression: Windows cmd.exe quoting must double trailing backslashes before the closing quote
        # and quote cmd.exe parameter delimiters/grouping chars (; , = ( )).
        with mock.patch.object(run_replay.os, "name", "nt"):
            self.assertEqual(run_replay._quote_shell_arg("C:\\dir with space\\"), '"C:\\dir with space\\\\"')
            self.assertEqual(run_replay._quote_shell_arg("C:\\a b\\\\"), '"C:\\a b\\\\\\\\"')
            self.assertEqual(run_replay._quote_shell_arg(""), '""')
            for delim in ("a=b", "a;b", "a,b", "foo)bar", "foo(bar)"):
                self.assertEqual(run_replay._quote_shell_arg(delim), f'"{delim}"')
            self.assertEqual(run_replay._quote_shell_arg("plain"), "plain")
        if os.name == "nt":
            q_py = run_replay._quote_shell_arg(PY)
            q_dir = run_replay._quote_shell_arg("C:\\dir with space\\")
            cmd = f'{q_py} -c "import json, sys; print(json.dumps(sys.argv[1:]))" {q_dir} next'
            rc, out, err, timed_out = run_replay._run_shell(cmd, self.repo, dict(os.environ))
            self.assertEqual((rc, timed_out), (0, False), err)
            self.assertEqual(json.loads(out), ["C:\\dir with space\\", "next"])

            # F2 regression: cmd.exe builtins and missing binaries must not crash with unhandled FileNotFoundError.
            # Mock which() -> None because CI runners (Git for Windows) may place usr/bin/echo.exe on PATH.
            with mock.patch.object(run_replay.shutil, "which", return_value=None):
                rc_echo, out_echo, _err_echo, _to_echo = run_replay._run_agent_cmd(
                    "echo {prompt}", "hello", task_path, self.repo, dict(os.environ)
                )
                self.assertEqual(rc_echo, 0)
                self.assertIn("hello", out_echo)
                rc_miss, _out_miss, _err_miss, _to_miss = run_replay._run_agent_cmd(
                    "definitely_missing_bin_xyz {prompt}", "hello", task_path, self.repo, dict(os.environ)
                )
                self.assertNotEqual(rc_miss, 0)
                with self.assertRaises(ValueError):
                    run_replay._run_agent_cmd(
                        "echo {prompt}", 'Say "hi & echo INJECTED', task_path, self.repo, dict(os.environ)
                    )

        # F3 regression: single-pass placeholder expansion never substitutes {prompt} inside a {task_file} path.
        tricky_task = self.root / "task_{prompt}.md"
        tricky_task.write_text('PROMPT_BODY " & echo INJECTED', encoding="utf-8")
        rendered = run_replay._render_agent_cmd("tool --file {task_file}", tricky_task.read_text(encoding="utf-8"), tricky_task)
        self.assertIn("task_{prompt}.md", rendered)
        self.assertNotIn("PROMPT_BODY", rendered)
        rc_f3, out_f3, err_f3, _to_f3 = run_replay._run_agent_cmd(
            f"{_q(PY)} {_q(echo_agent)} --file {{task_file}}",
            tricky_task.read_text(encoding="utf-8"),
            tricky_task,
            self.repo,
            dict(os.environ),
        )
        self.assertEqual(rc_f3, 0, err_f3)
        f3_resp = json.loads(json.loads(out_f3)["response"])
        self.assertEqual(f3_resp["argv"], ["--file", str(tricky_task.resolve())])

    def test_windows_cmd_shell_injection_guard_f1(self) -> None:
        payload = "hi&echo>injected.txt"
        task_path = self.root / "task_cmd_inj.md"
        task_path.write_text(payload, encoding="utf-8")

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\Windows\\System32\\cmd.exe"):
                with self.assertRaises(ValueError) as ctx:
                    run_replay._run_agent_cmd("cmd /c echo {prompt}", payload, task_path, self.repo, dict(os.environ))
                self.assertIn("metacharacter", str(ctx.exception))

        if os.name == "nt":
            with self.assertRaises(ValueError):
                run_replay._run_agent_cmd("cmd /c echo {prompt}", payload, task_path, self.repo, dict(os.environ))
            self.assertFalse((self.repo / "injected.txt").exists())
            rc, out, err, timed_out = run_replay._run_agent_cmd(
                "cmd /c echo {prompt}", "hello", task_path, self.repo, dict(os.environ)
            )
            self.assertEqual((rc, timed_out), (0, False), err)
            self.assertIn("hello", out)

    def test_windows_non_executable_direct_path_fails_closed_f2(self) -> None:
        task_path = self.root / "task_non_exec.md"
        task_path.write_text("hello", encoding="utf-8")
        agent_script = self.repo / "agent.py"
        agent_script.write_text("print('hi')\n", encoding="utf-8")

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.shutil, "which", return_value=None):
                with self.assertRaises(ValueError) as ctx:
                    run_replay._run_agent_cmd("./agent.py {prompt}", "hello", task_path, self.repo, dict(os.environ))
                self.assertIn("non-executable", str(ctx.exception))
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\bin\\agent.py"):
                with self.assertRaises(ValueError) as ctx:
                    run_replay._run_agent_cmd("agent.py {prompt}", "hello", task_path, self.repo, dict(os.environ))
                self.assertIn("non-Win32", str(ctx.exception))

        if os.name == "nt":
            with self.assertRaises(ValueError):
                run_replay._run_agent_cmd("./agent.py {prompt}", "hello", task_path, self.repo, dict(os.environ))
            # Create agent.py in the materialized checkout via setup_cmd and verify run_arms records void cleanly.
            setup_py = self.tools / "make_agent_py.py"
            setup_py.write_text(
                "import pathlib; pathlib.Path('agent.py').write_text('print(1)\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            arm = {
                "name": "A2-nonexec",
                "strategy": "serial-escalation",
                "profile": "antigravity",
                "setup_cmd": f"{_q(PY)} {_q(setup_py)}",
                "agent_cmd": "./agent.py {prompt}",
            }
            res = run_replay.run_arms(
                self.repo, "HEAD", [arm], [task_path], trials=1, verify_cmd=self.verify_cmd,
                out_path=self.out_file, grader_dir=self.grader, dry_run=False,
            )
            self.assertEqual(res["void"], 1)
            rec = self.records()[0]
            self.assertTrue(rec["void"])
            self.assertIn("non-executable", rec["void_reason"])

    def test_windows_batch_shim_quotes_delimiters_f3(self) -> None:
        task_paren = self.root / "task(1).md"
        task_paren.write_text("a=b", encoding="utf-8")

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\dir with space\\shim.cmd"):
                with mock.patch.object(run_replay, "_run_exec", return_value=(0, "", "", False)) as m_exec:
                    run_replay._run_agent_cmd(
                        "shim --prompt {prompt} --file {task_file}",
                        "a=b",
                        task_paren,
                        self.repo,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )
                    cmd_arg = m_exec.call_args[0][0]
                    self.assertFalse(m_exec.call_args[1]["shell"])
                    self.assertIn("/d /s /c ", cmd_arg)
                    self.assertIn('"C:\\dir with space\\shim.cmd"', cmd_arg)
                    self.assertIn('"a=b"', cmd_arg)
                    self.assertIn("task(1).md", cmd_arg)

        if os.name == "nt":
            echo_agent = self.tools / "echo_argv_f3.py"
            echo_agent.write_text(
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            shim_dir = self.tools / "dir with space"
            shim_dir.mkdir(exist_ok=True)
            shim = shim_dir / "echo_args.cmd"
            shim.write_text(
                "@echo off\r\n"
                'if "%~1"=="" (\r\n'
                "  exit /b 2\r\n"
                ")\r\n"
                f'"{PY}" "{echo_agent}" %*\r\n',
                encoding="utf-8",
            )
            for payload in ("a=b", "a;b", "a,b", "task(1).md"):
                rc, out, err, timed_out = run_replay._run_agent_cmd(
                    f'"{shim}" --prompt {{prompt}}',
                    payload,
                    task_paren,
                    self.repo,
                    dict(os.environ),
                )
                self.assertEqual((rc, timed_out), (0, False), f"payload={payload!r} err={err!r}")
                self.assertEqual(json.loads(out), ["--prompt", payload])
            rc_tf, out_tf, err_tf, timed_out_tf = run_replay._run_agent_cmd(
                f'"{shim}" --file {{task_file}}',
                "plain",
                task_paren,
                self.repo,
                dict(os.environ),
            )
            self.assertEqual((rc_tf, timed_out_tf), (0, False), err_tf)
            self.assertEqual(json.loads(out_tf), ["--file", str(task_paren.resolve())])

    def test_windows_case_insensitive_path_lookup_f4(self) -> None:
        normalized = run_replay.validate_arms([{"name": "A0", "agent_cmd": "x", "env": {"Path": "C:\\custom"}}])[0]
        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.dict(os.environ, {"PATH": "C:\\old"}, clear=True):
                env = run_replay._arm_env(normalized, {}, 1, "a" * 40)
            path_keys = [k for k in env if k.upper() == "PATH"]
            self.assertEqual(path_keys, ["Path"])
            self.assertEqual(run_replay._env_get_ci(env, "PATH"), "C:\\custom")
            self.assertEqual(run_replay._env_get_ci({"PATH": "C:\\old", "Path": "C:\\new"}, "PATH"), "C:\\new")

        if os.name == "nt":
            task_path = self.root / "task_ci_path.md"
            task_path.write_text("fix a & b", encoding="utf-8")
            echo_agent = self.tools / "echo_argv_f4.py"
            echo_agent.write_text(
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            empty_dir = self.tools / "empty_path"
            empty_dir.mkdir(exist_ok=True)
            py_dir = str(Path(PY).parent)
            py_stem = Path(PY).stem
            direct_env = dict(os.environ)
            direct_env["PATH"] = str(empty_dir)
            direct_env["Path"] = py_dir
            rc, out, err, timed_out = run_replay._run_agent_cmd(
                f"{py_stem} {_q(echo_agent)} --prompt {{prompt}}",
                "fix a & b",
                task_path,
                self.repo,
                direct_env,
            )
            self.assertEqual((rc, timed_out), (0, False), err)
            self.assertEqual(json.loads(out), ["--prompt", "fix a & b"])

            arm_py = run_replay.validate_arms(
                [{"name": "A0", "agent_cmd": "x", "isolate": False, "env": {"Path": py_dir}}]
            )[0]
            merged = run_replay._arm_env(arm_py, {}, 1, "b" * 40)
            self.assertEqual([k for k in merged if k.upper() == "PATH"], ["Path"])
            rc2, out2, err2, timed_out2 = run_replay._run_agent_cmd(
                f"{py_stem} {_q(echo_agent)} --prompt {{prompt}}",
                "fix a & b",
                task_path,
                self.repo,
                merged,
            )
            self.assertEqual((rc2, timed_out2), (0, False), err2)
            self.assertEqual(json.loads(out2), ["--prompt", "fix a & b"])

    def test_windows_batch_and_cmd_flatten_multiline_prompt_f1(self) -> None:
        task_text = "Fix the bug.\nKeep behavior intact.\n"
        unsafe_text = "Line 1\nhi&echo>injected.txt\n"
        task_path = self.root / "task_multiline.md"
        task_path.write_text(task_text, encoding="utf-8")

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\dir with space\\shim.cmd"):
                with mock.patch.object(run_replay, "_run_exec", return_value=(0, "", "", False)) as m_exec:
                    rc, _out, _err, _to = run_replay._run_agent_cmd(
                        "shim --prompt {prompt}",
                        task_text,
                        task_path,
                        self.repo,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )
                    self.assertEqual(rc, 0)
                    cmd_arg = m_exec.call_args[0][0]
                    self.assertIn('"Fix the bug. Keep behavior intact."', cmd_arg)
                    self.assertNotIn("\n", cmd_arg)
                    self.assertEqual(m_exec.call_args[1]["input_text"], task_text)
                with self.assertRaises(ValueError):
                    run_replay._run_agent_cmd(
                        "shim --prompt {prompt}",
                        unsafe_text,
                        task_path,
                        self.repo,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )
            with mock.patch.object(run_replay.shutil, "which", return_value="C:\\Windows\\System32\\cmd.exe"):
                with self.assertRaises(ValueError):
                    run_replay._run_agent_cmd(
                        "cmd /c echo {prompt}",
                        unsafe_text,
                        task_path,
                        self.repo,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )

        if os.name == "nt":
            echo_agent = self.tools / "echo_argv_stdin_f1.py"
            echo_agent.write_text(
                "import json, sys\n"
                "print(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}))\n",
                encoding="utf-8",
            )
            shim_dir = self.tools / "shim multiline"
            shim_dir.mkdir(exist_ok=True)
            shim = shim_dir / "echo_args.cmd"
            shim.write_text(
                f'@echo off\r\n"{PY}" "{echo_agent}" %*\r\n',
                encoding="utf-8",
            )
            rc, out, err, timed_out = run_replay._run_agent_cmd(
                f'"{shim}" --prompt {{prompt}}',
                task_text,
                task_path,
                self.repo,
                dict(os.environ),
            )
            self.assertEqual((rc, timed_out), (0, False), err)
            seen = json.loads(out)
            self.assertEqual(seen["argv"], ["--prompt", "Fix the bug. Keep behavior intact."])
            self.assertEqual(seen["stdin"], task_text)

            rc_cmd, out_cmd, err_cmd, to_cmd = run_replay._run_agent_cmd(
                "cmd /c echo {prompt}",
                task_text,
                task_path,
                self.repo,
                dict(os.environ),
            )
            self.assertEqual((rc_cmd, to_cmd), (0, False), err_cmd)
            self.assertIn("Fix the bug. Keep behavior intact.", out_cmd)

            with self.assertRaises(ValueError):
                run_replay._run_agent_cmd(
                    "cmd /c echo {prompt}",
                    unsafe_text,
                    task_path,
                    self.repo,
                    dict(os.environ),
                )
            self.assertFalse((self.repo / "injected.txt").exists())

    def test_windows_relative_exe_resolves_against_trial_cwd_f2(self) -> None:
        task_path = self.root / "task_rel_exe.md"
        task_path.write_text("hello", encoding="utf-8")
        parent_dir = self.tools / "parent_cwd"
        trial_dir = self.tools / "trial_cwd"
        parent_dir.mkdir(exist_ok=True)
        trial_dir.mkdir(exist_ok=True)
        (parent_dir / "mytool.cmd").write_text("@echo off\r\necho FROM_PARENT\r\n", encoding="utf-8")
        (trial_dir / "mytool.cmd").write_text("@echo off\r\necho FROM_TRIAL\r\n", encoding="utf-8")
        (parent_dir / "only_in_parent.cmd").write_text("@echo off\r\necho FROM_PARENT\r\n", encoding="utf-8")

        orig_cwd = os.getcwd()
        try:
            os.chdir(parent_dir)
            with mock.patch.object(run_replay.os, "name", "nt"):
                with mock.patch.object(run_replay, "_run_exec", return_value=(0, "", "", False)) as m_exec:
                    run_replay._run_agent_cmd(
                        "./mytool.cmd --prompt {prompt}",
                        "hello",
                        task_path,
                        trial_dir,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )
                    cmd_arg = m_exec.call_args[0][0]
                    self.assertIn(str((trial_dir / "mytool.cmd").resolve()), cmd_arg)
                    self.assertNotIn(str((parent_dir / "mytool.cmd").resolve()), cmd_arg)

                with mock.patch.object(run_replay.shutil, "which", return_value=None) as m_which:
                    with mock.patch.object(run_replay, "_run_shell", return_value=(1, "", "", False)):
                        run_replay._run_agent_cmd(
                            "./only_in_parent.cmd --prompt {prompt}",
                            "hello",
                            task_path,
                            trial_dir,
                            {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                        )
                    self.assertTrue(m_which.called)
                    self.assertEqual(
                        m_which.call_args[0][0],
                        str(trial_dir.resolve() / "only_in_parent.cmd"),
                    )

            if os.name == "nt":
                (parent_dir / "which_cwd.cmd").write_text("@echo off\r\necho FROM_PARENT\r\n", encoding="utf-8")
                (trial_dir / "which_cwd.cmd").write_text("@echo off\r\necho FROM_TRIAL\r\n", encoding="utf-8")
                for cmd_tmpl in ("./which_cwd.cmd {prompt}", "./which_cwd {prompt}"):
                    rc, out, err, timed_out = run_replay._run_agent_cmd(
                        cmd_tmpl, "hello", task_path, trial_dir, dict(os.environ)
                    )
                    self.assertEqual((rc, timed_out), (0, False), f"cmd={cmd_tmpl!r} err={err!r}")
                    self.assertIn("FROM_TRIAL", out)
                    self.assertNotIn("FROM_PARENT", out)
        finally:
            os.chdir(orig_cwd)

    def test_windows_explicit_path_coexisting_posix_and_cmd_shim_f1(self) -> None:
        task_path = self.root / "task_coexist_shim.md"
        task_path.write_text("hello", encoding="utf-8")
        trial_dir = self.tools / "trial_shim"
        bin_dir = trial_dir / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "mycli").write_text("#!/bin/sh\necho posix\n", encoding="utf-8")
        (bin_dir / "mycli.cmd").write_text("@echo off\r\necho FROM_CMD_SHIM %*\r\n", encoding="utf-8")
        (bin_dir / "posix_only").write_text("#!/bin/sh\necho posix\n", encoding="utf-8")

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.shutil, "which", return_value=str(bin_dir / "mycli.cmd")):
                with mock.patch.object(run_replay, "_run_exec", return_value=(0, "", "", False)) as m_exec:
                    rc, _out, _err, _to = run_replay._run_agent_cmd(
                        "node_modules/.bin/mycli --prompt {prompt}",
                        "hello",
                        task_path,
                        trial_dir,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )
                    self.assertEqual(rc, 0)
                    self.assertIn(str(bin_dir / "mycli.cmd"), m_exec.call_args[0][0])
            with mock.patch.object(run_replay.shutil, "which", return_value=None):
                with self.assertRaises(ValueError) as ctx:
                    run_replay._run_agent_cmd(
                        "node_modules/.bin/posix_only --prompt {prompt}",
                        "hello",
                        task_path,
                        trial_dir,
                        {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                    )
                self.assertIn("non-executable", str(ctx.exception))

        if os.name == "nt":
            for prog in ("node_modules\\.bin\\mycli", "node_modules/.bin/mycli"):
                rc, out, err, timed_out = run_replay._run_agent_cmd(
                    f"{prog} --prompt {{prompt}}",
                    "hello",
                    task_path,
                    trial_dir,
                    dict(os.environ),
                )
                self.assertEqual((rc, timed_out), (0, False), f"prog={prog!r} err={err!r}")
                self.assertIn("FROM_CMD_SHIM", out)
            with self.assertRaises(ValueError):
                run_replay._run_agent_cmd(
                    "node_modules/.bin/posix_only {prompt}",
                    "hello",
                    task_path,
                    trial_dir,
                    dict(os.environ),
                )

    def test_windows_bare_command_ignores_parent_curdir_f3(self) -> None:
        task_path = self.root / "task_curdir.md"
        task_path.write_text("hello", encoding="utf-8")

        def fake_which(cmd: str, path: str | None = None) -> str | None:
            if cmd == "myagent":
                return ".\\myagent.CMD"
            if cmd == "C:\\good_bin\\myagent":
                return "C:\\good_bin\\myagent.CMD"
            return None

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.os, "pathsep", ";"):
                with mock.patch.object(run_replay.shutil, "which", side_effect=fake_which):
                    resolved = run_replay._which_without_parent_curdir("myagent", "C:\\good_bin", self.repo)
                    self.assertEqual(resolved, "C:\\good_bin\\myagent.CMD")
                with mock.patch.object(run_replay.shutil, "which", side_effect=lambda cmd, path=None: ".\\myagent.CMD" if cmd == "myagent" else None):
                    self.assertIsNone(run_replay._which_without_parent_curdir("myagent", "C:\\empty_bin", self.repo))

        if os.name == "nt":
            parent_dir = self.tools / "parent_curdir_f3"
            good_bin = self.tools / "good_bin_f3"
            trial_dir = self.tools / "trial_empty_f3"
            parent_dir.mkdir(exist_ok=True)
            good_bin.mkdir(exist_ok=True)
            trial_dir.mkdir(exist_ok=True)
            (parent_dir / "myagent.cmd").write_text("@echo off\r\necho FROM_PARENT\r\n", encoding="utf-8")
            (good_bin / "myagent.cmd").write_text("@echo off\r\necho FROM_GOOD_BIN\r\n", encoding="utf-8")
            env = dict(os.environ)
            env["PATH"] = f"{good_bin};{os.environ.get('PATH', '')}"
            orig_cwd = os.getcwd()
            try:
                os.chdir(parent_dir)
                rc, out, err, timed_out = run_replay._run_agent_cmd(
                    "myagent {prompt}", "hello", task_path, trial_dir, env
                )
            finally:
                os.chdir(orig_cwd)
            self.assertEqual((rc, timed_out), (0, False), err)
            self.assertIn("FROM_GOOD_BIN", out)
            self.assertNotIn("FROM_PARENT", out)

    def test_windows_relative_path_entry_resolves_against_trial_cwd_f1(self) -> None:
        task_path = self.root / "task_rel_path.md"
        task_path.write_text("hello", encoding="utf-8")
        trial_dir = self.tools / "trial_rel_path_f1"
        seen_calls: list[str] = []

        def recording_which(cmd: str, path: str | None = None) -> str | None:
            seen_calls.append(cmd)
            if cmd.endswith("fallback\\myagent"):
                return "C:\\fallback\\myagent.CMD"
            return None

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.os, "pathsep", ";"):
                with mock.patch.object(run_replay.shutil, "which", side_effect=recording_which):
                    res = run_replay._which_without_parent_curdir("myagent", "bin;C:\\fallback", trial_dir)
        self.assertEqual(res, "C:\\fallback\\myagent.CMD")
        expected_first = run_replay.ntpath.join(os.path.abspath(os.fspath(trial_dir)), "bin", "myagent")
        self.assertEqual(seen_calls[0], expected_first)

        if os.name == "nt":
            parent_dir = self.tools / "parent_rel_path_f1"
            fallback_dir = self.tools / "fallback_rel_path_f1"
            trial_bin = trial_dir / "bin"
            parent_dir.mkdir(exist_ok=True)
            fallback_dir.mkdir(exist_ok=True)
            trial_bin.mkdir(parents=True, exist_ok=True)
            (parent_dir / "myagent.cmd").write_text("@echo off\r\necho PARENT_CWD\r\n", encoding="utf-8")
            (fallback_dir / "myagent.cmd").write_text("@echo off\r\necho FALLBACK_BIN\r\n", encoding="utf-8")
            (trial_bin / "myagent.cmd").write_text("@echo off\r\necho TRIAL_BIN\r\n", encoding="utf-8")
            orig_cwd = os.getcwd()
            try:
                os.chdir(parent_dir)
                for path_val in ("bin", f"bin;{fallback_dir}"):
                    env = dict(os.environ)
                    env["PATH"] = path_val
                    rc, out, err, timed_out = run_replay._run_agent_cmd(
                        "myagent {prompt}", "hello", task_path, trial_dir, env
                    )
                    self.assertEqual((rc, timed_out), (0, False), f"PATH={path_val!r} err={err!r}")
                    self.assertIn("TRIAL_BIN", out)
                    self.assertNotIn("FALLBACK_BIN", out)
                    self.assertNotIn("PARENT_CWD", out)
            finally:
                os.chdir(orig_cwd)

    def test_windows_batch_shim_static_quoted_json_and_drive_relative_path_r11(self) -> None:
        task_path = self.root / "task_r11.md"
        task_path.write_text("hello", encoding="utf-8")
        trial_dir = self.tools / "trial_r11"
        trial_dir.mkdir(exist_ok=True)
        shim = trial_dir / "json_agent.cmd"
        shim.write_text("@echo off\r\necho SHIM_OK %*\r\n", encoding="utf-8")

        # F2: Static quoted JSON arg on a .cmd shim falls through cleanly when {prompt} is benign,
        # while an unsafe {prompt} still raises ValueError.
        cmd_tmpl = f'"{shim}" --settings "{{\\"permissions\\":{{\\"allow\\":[]}}}}" --prompt {{prompt}}'
        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay, "_run_shell", return_value=(0, "SHIM_OK", "", False)) as m_shell:
                rc, out, _err, _to = run_replay._run_agent_cmd(
                    cmd_tmpl, "hello", task_path, trial_dir, {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"}
                )
                self.assertEqual(rc, 0)
                self.assertEqual(out, "SHIM_OK")
                self.assertTrue(m_shell.called)
            with self.assertRaises(ValueError):
                run_replay._run_agent_cmd(
                    cmd_tmpl, "hi & echo INJECTED", task_path, trial_dir, {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"}
                )

        if os.name == "nt":
            rc, out, err, timed_out = run_replay._run_agent_cmd(
                cmd_tmpl, "hello", task_path, trial_dir, dict(os.environ)
            )
            self.assertEqual((rc, timed_out), (0, False), err)
            self.assertIn("SHIM_OK", out)
            # R2-F4: Relative forward-slash .cmd shim and coexisting node_modules/.bin shim with static quoted JSON.
            bin_dir = trial_dir / "node_modules" / ".bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "mycli").write_text("#!/bin/sh\necho posix\n", encoding="utf-8")
            (bin_dir / "mycli.cmd").write_text("@echo off\r\necho MYCLI_OK %*\r\n", encoding="utf-8")
            for rel_prog, expected in (("./json_agent.cmd", "SHIM_OK"), ("node_modules/.bin/mycli", "MYCLI_OK")):
                rel_tmpl = f'{rel_prog} --settings "{{\\"permissions\\":{{\\"allow\\":[]}}}}" --prompt {{prompt}}'
                rc_rel, out_rel, err_rel, to_rel = run_replay._run_agent_cmd(
                    rel_tmpl, "hello", task_path, trial_dir, dict(os.environ)
                )
                self.assertEqual((rc_rel, to_rel), (0, False), f"prog={rel_prog!r} err={err_rel!r}")
                self.assertIn(expected, out_rel)

        # F4: Drive-relative PATH entries (C:relbin) must anchor to trial_cwd on same drive and skip cross-drive.
        seen_calls: list[str] = []

        def fake_which(cmd: str, path: str | None = None) -> str | None:
            seen_calls.append(cmd)
            if cmd == "C:\\fallback\\myagent":
                return "C:\\fallback\\myagent.CMD"
            return None

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.os, "pathsep", ";"):
                with mock.patch.object(run_replay.os.path, "abspath", side_effect=lambda p: p):
                    with mock.patch.object(run_replay.shutil, "which", side_effect=fake_which):
                        res = run_replay._which_without_parent_curdir(
                            "myagent", "C:relbin;D:otherbin;C:\\fallback", "C:\\work\\trial"
                        )
        self.assertEqual(res, "C:\\fallback\\myagent.CMD")
        self.assertEqual(seen_calls, ["C:\\work\\trial\\relbin\\myagent", "C:\\fallback\\myagent"])

        # F7: Cross-drive relative executable (D:sub\tool.cmd or D:tool.cmd) must fail closed without calling shutil.which.
        for bad_prog in ("D:sub\\tool.cmd", "D:tool.cmd"):
            with mock.patch.object(run_replay.os, "name", "nt"):
                with mock.patch.object(run_replay.shutil, "which") as m_which:
                    with self.assertRaises(ValueError) as ctx:
                        run_replay._run_agent_cmd(
                            f"{bad_prog} {{prompt}}",
                            "hello",
                            task_path,
                            trial_dir,
                            {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"},
                        )
                    self.assertIn("cross-drive relative", str(ctx.exception))
                    self.assertFalse(m_which.called, f"shutil.which must not be called for {bad_prog!r}")

    def test_windows_shim_placeholder_exe_and_rooted_slash_path_r3_f6_f7(self) -> None:
        task_path = self.root / "task_r3.md"
        task_path.write_text("hello", encoding="utf-8")
        trial_dir = self.tools / "trial_r3"
        shim_dir = trial_dir / "dir_{prompt}_shim"
        shim_dir.mkdir(parents=True, exist_ok=True)
        shim = shim_dir / "agent.cmd"
        shim.write_text("@echo off\r\necho R3_SHIM_OK %*\r\n", encoding="utf-8")

        # R3-F6: Literal {prompt} in resolved shim path (via PATH) must NOT be rewritten by _render_agent_cmd.
        cmd_tmpl = 'agent --settings "{\\"permissions\\":{\\"allow\\":[]}}" --prompt {prompt}'
        shim_env = dict(os.environ)
        shim_env["PATH"] = f"{shim_dir};{os.environ.get('PATH', '')}"
        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay, "_which_without_parent_curdir", return_value=str(shim)):
                with mock.patch.object(run_replay, "_run_shell", return_value=(0, "R3_SHIM_OK", "", False)) as m_shell:
                    rc, out, _err, _to = run_replay._run_agent_cmd(
                        cmd_tmpl, "hello", task_path, trial_dir, {"COMSPEC": "C:\\Windows\\System32\\cmd.exe"}
                    )
                    self.assertEqual(rc, 0)
                    self.assertEqual(out, "R3_SHIM_OK")
                    passed_cmd = m_shell.call_args[0][0]
                    self.assertIn("dir_{prompt}_shim\\agent.cmd", passed_cmd)
                    self.assertNotIn("dir_hello_shim", passed_cmd)
        if os.name == "nt":
            rc, out, err, timed_out = run_replay._run_agent_cmd(
                cmd_tmpl, "hello", task_path, trial_dir, shim_env
            )
            self.assertEqual((rc, timed_out), (0, False), err)
            self.assertIn("R3_SHIM_OK", out)

        # R3-F7: Rooted slash PATH entry (/tools) keeps cwd drive D: even when ntpath.isabs('/tools') is False.
        seen_calls: list[str] = []

        def fake_which(cmd: str, path: str | None = None) -> str | None:
            seen_calls.append(cmd)
            return None

        with mock.patch.object(run_replay.os, "name", "nt"):
            with mock.patch.object(run_replay.os, "pathsep", ";"):
                with mock.patch.object(run_replay.os.path, "abspath", side_effect=lambda p: p):
                    with mock.patch.object(run_replay.ntpath, "isabs", return_value=False):
                        with mock.patch.object(run_replay.shutil, "which", side_effect=fake_which):
                            run_replay._which_without_parent_curdir("myagent", "/tools", Path("D:\\work\\trial"))
        self.assertEqual(len(seen_calls), 1)
        self.assertTrue(seen_calls[0].startswith("D:"), f"expected D: drive prefix, got {seen_calls!r}")


if __name__ == "__main__":
    unittest.main()
