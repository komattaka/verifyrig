#!/usr/bin/env python3
"""Regression tests for v0.11.0 P1-1 (--spot & --lens review extensions)
and P1-2 (D16 pending decision draft queue & milestone batch approval)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_runner import RunnerRepoCase  # noqa: E402
from test_verdict import KIT_ROOT  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import decisions, review, verdict  # noqa: E402


def _draft(statement: str, scope: List[str], utterance: str = "Approved at milestone") -> Dict[str, Any]:
    return {
        "statement": statement,
        "scope": scope,
        "source": {"kind": "human-chat", "ref": "chat#1", "utterance": utterance},
    }


class SpotAndLensReviewTests(RunnerRepoCase):
    def test_prepare_and_runner_spot_with_builtin_and_override_lenses(self) -> None:
        self.configure("ok")
        # Do NOT run self.gate(): --spot must work without layer1.json
        prep = self.vr("review", "--prepare", "--spot", "--lens", "security", "--lens", "state-integrity", "--base", "main")
        out = self.out_text(prep)
        self.assertEqual(prep.returncode, 0, out)
        self.assertIn("formal_verdict=false", out)
        self.assertIn("lenses: security, state-integrity", out)

        pid = json.loads(self.vr("patch-id", "--json", "--base", "main").stdout.decode("utf-8"))["patch_id"]
        run_dir = self.repo / ".verifyrig" / "run" / pid
        spot_briefs = sorted(run_dir.glob("spot-*-brief.md"))
        self.assertEqual(len(spot_briefs), 1)
        brief_text = spot_briefs[0].read_text(encoding="utf-8")
        self.assertIn("## Review lenses (sha256", brief_text)
        self.assertIn("### Lens: security", brief_text)
        self.assertIn("### Lens: state-integrity", brief_text)

        # Override built-in security lens with project-owned .verifyrig/review-lenses/security.md
        custom_dir = self.repo / ".verifyrig" / "review-lenses"
        custom_dir.mkdir(parents=True)
        (custom_dir / "security.md").write_text("# Custom Security\n- Check custom tenant header.\n", encoding="utf-8")
        # Also test custom path lens
        ext_lens = self.out / "extra-lens.md"
        ext_lens.write_text("# Extra Lens\n- Check pagination bounds.\n", encoding="utf-8")

        proc = self.vr(
            "review", "--runner", "--spot",
            "--lens", "security", "--lens", str(ext_lens),
            "--author-tool", "author", "--author-model", "m", "--author-tier", "standard",
            "--base", "main",
        )
        r_out = self.out_text(proc)
        self.assertEqual(proc.returncode, 0, r_out)
        self.assertIn("formal_verdict=false", r_out)
        # Formal verdict and routing telemetry must stay untouched
        self.assertFalse((self.repo / ".verifyrig" / "verdicts" / f"{pid}.json").exists())
        self.assertFalse((self.repo / ".verifyrig" / "telemetry" / "routing.jsonl").exists())

        spot_jsons = sorted(
            p for p in run_dir.glob("spot-*.json")
            if not p.name.endswith(("-brief.json", "-findings.json"))
        )
        self.assertEqual(len(spot_jsons), 1)
        sdoc = json.loads(spot_jsons[0].read_text(encoding="utf-8"))
        self.assertEqual(sdoc["formal_verdict"], False)
        self.assertEqual(sdoc["outcome"], "PASS")
        self.assertEqual([item["name"] for item in sdoc["lenses"]], ["security", str(ext_lens)])
        self.assertTrue(sdoc["lenses_sha256"])

        updated_brief = sorted(run_dir.glob("spot-*-brief.md"))[-1].read_text(encoding="utf-8")
        all_briefs = "\n".join(p.read_text(encoding="utf-8") for p in run_dir.glob("spot-*-brief.md"))
        self.assertIn("Check custom tenant header.", all_briefs)
        self.assertIn("Check pagination bounds.", all_briefs)
        self.assertTrue(updated_brief)

    def test_default_lenses_config_and_fail_closed_missing_empty_lens(self) -> None:
        self.configure("ok")
        gates_path = self.repo / ".verifyrig" / "gates.json"
        data = json.loads(gates_path.read_text(encoding="utf-8"))
        data["verdict"]["default_lenses"] = ["product-contract"]
        gates_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        self.commit("enable default_lenses")

        prep = self.vr("review", "--prepare", "--spot", "--base", "main")
        self.assertEqual(prep.returncode, 0, self.out_text(prep))
        self.assertIn("lenses: product-contract", self.out_text(prep))

        missing = self.vr("review", "--prepare", "--spot", "--lens", "nonexistent-lens", "--base", "main")
        self.assertEqual(missing.returncode, verdict.EXIT_CONFIG, self.out_text(missing))

        empty_lens = self.out / "empty.md"
        empty_lens.write_text("   \n", encoding="utf-8")
        empty = self.vr("review", "--prepare", "--spot", "--lens", str(empty_lens), "--base", "main")
        self.assertEqual(empty.returncode, verdict.EXIT_CONFIG, self.out_text(empty))

    def test_spot_skips_binary_supports_exclude_and_formats_many_paths(self) -> None:
        self.configure("ok")
        self.write("assets/sample.wav", b"RIFF\x00\x00\x00\x00WAVEfmt ")
        self.write("vendor/lib.py", b"v = 1\n")
        self.commit("add binary and vendor file")

        # --exclude without --spot or --focus fails exit 3
        bad_ex = self.vr("review", "--prepare", "--exclude", "vendor/**", "--base", "main")
        self.assertEqual(bad_ex.returncode, verdict.EXIT_CONFIG, self.out_text(bad_ex))
        self.assertIn("--exclude applies to --spot or --focus only", self.out_text(bad_ex))

        prep = self.vr("review", "--prepare", "--spot", "--exclude", "vendor/**", "--base", "main")
        out = self.out_text(prep)
        self.assertEqual(prep.returncode, 0, out)
        self.assertIn("skipped binary files: 1", out)
        self.assertNotIn("assets/sample.wav", out)
        self.assertNotIn("vendor/lib.py", out)

        pid = json.loads(self.vr("patch-id", "--json", "--base", "main").stdout.decode("utf-8"))["patch_id"]
        run_dir = self.repo / ".verifyrig" / "run" / pid
        brief = sorted(run_dir.glob("spot-*-brief.md"))[-1].read_text(encoding="utf-8")
        self.assertIn("skipped 1 binary file(s) from --spot auto-selection", brief)
        self.assertNotIn("vendor/lib.py", brief)

        # > 15 paths renders multi-line bullet list
        for i in range(16):
            self.write(f"bulk/m{i:02d}.py", f"x = {i}\n".encode("utf-8"))
        self.commit("add 16 files")
        prep_many = self.vr("review", "--prepare", "--spot", "--base", "main")
        self.assertEqual(prep_many.returncode, 0, self.out_text(prep_many))
        pid2 = json.loads(self.vr("patch-id", "--json", "--base", "main").stdout.decode("utf-8"))["patch_id"]
        brief_many = sorted((self.repo / ".verifyrig" / "run" / pid2).glob("spot-*-brief.md"))[-1].read_text(encoding="utf-8")
        self.assertIn("paths; review ONLY these paths", brief_many)
        self.assertIn("\n  - bulk/m00.py\n", brief_many)

    def test_verifier_brief_word_budget_preserved(self) -> None:
        words = len((KIT_ROOT / "templates" / "verifier-brief.md").read_text(encoding="utf-8").split())
        self.assertLess(words, 720)


class PendingDecisionsBatchWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vr-v011-dec-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        (self.repo / "docs" / "decisions").mkdir(parents=True)
        (self.repo / "docs" / "decisions" / "decision-ledger.md").write_text("## D-001 Init\n", encoding="utf-8")
        (self.repo / ".verifyrig").mkdir()
        (self.repo / ".verifyrig" / ".gitignore").write_text("run/\nverdicts/\ntelemetry/\n", encoding="utf-8")
        (self.repo / ".verifyrig" / "gates.json").write_text('{"quality_gate_commands": []}\n', encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "init")

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["GIT_AUTHOR_NAME"] = "T"
        env["GIT_AUTHOR_EMAIL"] = "t@example.com"
        env["GIT_COMMITTER_NAME"] = "T"
        env["GIT_COMMITTER_EMAIL"] = "t@example.com"
        return subprocess.run(["git", *args], cwd=str(self.repo), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

    def _vr(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), *args],
            cwd=str(self.repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def _run_cli_inproc(self, *args: str, inputs: Optional[List[str]] = None, is_tty: bool = True) -> tuple[int, str, str]:
        import vr as vr_mod  # type: ignore[import]

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        it = iter(inputs or [])
        old_cwd = Path.cwd()
        try:
            os.chdir(str(self.repo))
            with (
                mock.patch.object(decisions, "_is_interactive", return_value=is_tty),
                mock.patch("builtins.input", side_effect=lambda _prompt="": next(it)),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = vr_mod.main(list(args))
        finally:
            os.chdir(str(old_cwd))
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_draft_queue_dedup_isolation_and_non_tty_guards(self) -> None:
        d1_path = self.tmp / "d1.json"
        d1_path.write_text(json.dumps(_draft("Keep API v1 read-only", ["api/**"])), encoding="utf-8")

        # Agent can draft non-TTY and duplicate is idempotent
        r1 = self._vr("decision", "draft", "--from", str(d1_path))
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertIn(b"queued ", r1.stdout)
        r2 = self._vr("decision", "draft", "--from", str(d1_path))
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn(b"already queued ", r2.stdout)

        # Invalid draft fails exit 3
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps({"statement": "missing fields"}), encoding="utf-8")
        rb = self._vr("decision", "draft", "--from", str(bad))
        self.assertEqual(rb.returncode, decisions.EXIT_CONFIG)

        # Pending drafts do NOT touch decisions.jsonl or active view
        self.assertFalse(decisions.store_path(self.repo).exists())
        active = self._vr("decision", "active", "--json")
        self.assertEqual(json.loads(active.stdout.decode("utf-8"))["count"], 0)

        # Pending drafts under .verifyrig/run/ do NOT dirty vr gate --full
        fg = self._vr("gate", "--full", "--staged")
        self.assertEqual(fg.returncode, 0, fg.stdout + fg.stderr)

        # review-pending --list / --json work non-TTY
        lst = self._vr("decision", "review-pending", "--list")
        self.assertEqual(lst.returncode, 0)
        self.assertIn(b"Keep API v1 read-only", lst.stdout)
        js = self._vr("decision", "review-pending", "--json")
        self.assertEqual(js.returncode, 0)
        self.assertEqual(len(json.loads(js.stdout.decode("utf-8"))), 1)

        # Non-TTY approve and interactive review-pending MUST refuse with exit 3
        self.assertEqual(self._vr("decision", "approve").returncode, decisions.EXIT_CONFIG)
        self.assertEqual(self._vr("decision", "review-pending").returncode, decisions.EXIT_CONFIG)

        # vr status surfaces pending draft count (exit 0)
        st = self._vr("status")
        self.assertEqual(st.returncode, 0)
        self.assertIn(b"pending decisions: 1 draft(s)", st.stdout)

    def test_batch_approve_mismatch_preserves_pending_and_match_chains_cleanly(self) -> None:
        e1, _ = decisions.queue_draft(self.repo, _draft("Rule one", ["src/**"]))
        e2, _ = decisions.queue_draft(self.repo, _draft("Rule two", ["docs/**"]))
        code = decisions._batch_confirm_code([e1, e2])

        # Wrong confirmation code -> exit 1, nothing written, pending unchanged
        rc_bad, _, err_bad = self._run_cli_inproc("decision", "approve", inputs=["00000000"], is_tty=True)
        self.assertEqual(rc_bad, decisions.EXIT_FAIL, err_bad)
        self.assertFalse(decisions.store_path(self.repo).exists())
        self.assertEqual(decisions.pending_count(self.repo), 2)

        # Correct confirmation code -> both appended with intact hash chain, pending cleared
        rc_ok, out_ok, err_ok = self._run_cli_inproc("decision", "approve", inputs=[code], is_tty=True)
        self.assertEqual(rc_ok, decisions.EXIT_PASS, out_ok + err_ok)
        self.assertEqual(decisions.pending_count(self.repo), 0)
        chk = self._vr("decision", "check")
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertIn(b"2 record(s), 2 active, chain intact", chk.stdout)

    def test_review_pending_approve_and_reject_mix(self) -> None:
        e1, _ = decisions.queue_draft(self.repo, _draft("Keep A", ["a/**"]))
        decisions.queue_draft(self.repo, _draft("Drop B", ["b/**"]))
        code = decisions._batch_confirm_code([e1])
        rc, out, err = self._run_cli_inproc("decision", "review-pending", inputs=["a", "r", code], is_tty=True)
        self.assertEqual(rc, decisions.EXIT_PASS, out + err)
        self.assertEqual(decisions.pending_count(self.repo), 0)
        store = decisions.load_store(self.repo)
        self.assertEqual([r["statement"] for r in store.records], ["Keep A"])
        self.assertEqual(store.records[0]["confirmed_by"], "human-tty")


if __name__ == "__main__":
    unittest.main()
