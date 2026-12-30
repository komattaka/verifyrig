#!/usr/bin/env python3
"""Tests for v0.10.1 pre-flight R4 author validation and D16 amend_author recovery."""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_runner import FAKE, RunnerRepoCase  # noqa: E402
from test_verdict import KIT_ROOT  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import decisions, verdict  # noqa: E402

MARKER_WRAPPER = r'''
import os, runpy, sys
from pathlib import Path
Path(os.environ["VR_MARKER_PATH"]).write_text("invoked\n", encoding="utf-8")
sys.argv = [sys.argv[1]] + sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def _iso(dt: datetime.datetime) -> str:
    return decisions.fmt_ts(dt)


def _utc_now() -> datetime.datetime:
    return decisions.utc_now()


class AmendAuthorAndPreflightTests(RunnerRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.marker = self.out / "runner_invoked.marker"
        self.wrapper = self.out / "marker_wrapper.py"
        self.wrapper.write_text(MARKER_WRAPPER, encoding="utf-8")
        self.fake = self.out / "fake_verifier.py"
        self.fake.write_text(FAKE, encoding="utf-8")

    def configure_antigravity(
        self,
        mode: str = "ok",
        *,
        high_risk: bool = True,
        runner_marker: bool = True,
    ) -> None:
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/profile.yaml", (KIT_ROOT / "profiles" / "antigravity.yaml").read_bytes())
        self.commit("install antigravity profile")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        argv: List[str] = (
            [sys.executable, str(self.wrapper), str(self.fake), mode, "--model={model}", "--effort={effort}"]
            if runner_marker
            else [sys.executable, str(self.fake), mode, "--model={model}", "--effort={effort}"]
        )
        cfg: Dict[str, Any] = {
            "tool": "antigravity",
            "argv": argv,
            "extract": "raw",
            "stdin": "brief",
            "model_family": "gemini",
            "effort_from_slug": True,
            "timeout_seconds": 600,
        }
        if runner_marker:
            cfg["env_allow"] = ["VR_MARKER_PATH"]
        verdict_cfg: Dict[str, Any] = {"runner": cfg}
        if high_risk:
            verdict_cfg["high_risk_paths"] = ["src/**"]
        gates = {"quality_gate_commands": [], "verdict": verdict_cfg}
        self.write(".verifyrig/gates.json", (json.dumps(gates, indent=2) + "\n").encode("utf-8"))
        self.commit("configure antigravity runner")

    def run_agy(
        self,
        author_model: str,
        author_effort: Optional[str],
        author_tier: str = "high",
        extra: Optional[List[str]] = None,
    ) -> subprocess.CompletedProcess:
        if self.marker.exists():
            self.marker.unlink()
        args = [
            "review", "--runner",
            "--author-tool", "antigravity",
            "--author-model", author_model,
            "--author-tier", author_tier,
            "--author-family", "gemini",
            "--base", "main",
        ]
        if author_effort is not None:
            args += ["--author-effort", author_effort]
        if extra:
            args += list(extra)
        old_env = dict(self.env)
        try:
            self.env["VR_MARKER_PATH"] = str(self.marker)
            return self.vr(*args)
        finally:
            self.env = old_env

    def current_patch_id(self) -> str:
        proc = self.vr("patch-id", "--json", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        return json.loads(proc.stdout.decode("utf-8"))["patch_id"]

    def add_decision(
        self,
        *,
        statement: str,
        scope: List[str],
        when: Optional[datetime.datetime] = None,
        expires_at: Optional[datetime.datetime] = None,
        supersedes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        draft: Dict[str, Any] = {
            "statement": statement,
            "scope": scope,
            "source": {
                "kind": "human-cli",
                "ref": "terminal",
                "utterance": f"approve: {statement}",
            },
        }
        if expires_at is not None:
            draft["expires_at"] = _iso(expires_at)
        if supersedes:
            draft["supersedes"] = list(supersedes)
        rec, _ = decisions.make_record(draft, when or _utc_now())
        return decisions.append_record(self.repo, rec)

    def seed_prior_fail_verdict(
        self,
        *,
        model: str,
        effort: Optional[str],
        created_at: Optional[str] = None,
    ) -> tuple[str, Path, bytes]:
        self.configure_antigravity("confirmed", high_risk=True)
        self.gate()
        # Use a valid author first, then mutate to simulate a pre-v0.10.1 mistyped verdict record.
        proc = self.run_agy("gemini-4-neon", "high")
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        doc = self.verdict_doc()
        pid = doc["patch_id"]
        vpath = self.repo / ".verifyrig" / "verdicts" / f"{pid}.json"
        doc["author"]["model"] = model
        doc["author"]["effort"] = effort
        if created_at is not None:
            doc["created_at"] = created_at
        raw = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        vpath.write_bytes(raw)
        return pid, vpath, raw

    def advance_to_round2(self, mode: str = "ok") -> None:
        self.configure_antigravity(mode, high_risk=True)
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 3)\n")
        self.commit("fix round 2")
        self.gate()

    def test_unknown_author_model_fails_preflight_without_launching(self) -> None:
        self.configure_antigravity("ok", high_risk=True)
        self.gate()
        pid = self.current_patch_id()
        proc = self.run_agy("gemini-3-1-pro-high", "high")
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 3, out)
        self.assertFalse(self.marker.exists(), "runner must not be launched on invalid author")
        self.assertFalse((self.repo / ".verifyrig" / "verdicts" / f"{pid}.json").exists())
        self.assertFalse((self.repo / ".verifyrig" / "run" / pid / "brief.md").exists())
        self.assertIn("gemini-3-1-pro-high/high", out)
        self.assertIn("gemini-4-neon", out)
        self.assertIn("high", out)

    def test_missing_author_effort_fails_preflight_without_launching(self) -> None:
        self.configure_antigravity("ok", high_risk=True)
        self.gate()
        proc = self.run_agy("gemini-4-neon", None)
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 3, out)
        self.assertFalse(self.marker.exists())
        self.assertIn("author effort is missing", out)
        self.assertIn("low < medium", out.replace(", ", " < "))

    def test_unknown_prior_fail_round_blocks_preflight_with_amend_hint(self) -> None:
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        proc = self.run_agy("gemini-4-neon", "high")
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 3, out)
        self.assertFalse(self.marker.exists())
        self.assertIn(r1_pid, out)
        self.assertIn(f"amend_author:{r1_pid}:<model>/<effort>", out)

    def test_non_high_tier_warns_without_blocking_and_missing_effort_is_silent(self) -> None:
        self.configure_antigravity("ok", high_risk=False)
        self.write("src/extra.py", b"y = 2\n")
        self.commit("two files -> standard")
        self.gate()
        proc = self.run_agy("gemini-3-1-pro-high", "high", author_tier="standard")
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 0, out)
        self.assertTrue(self.marker.exists())
        self.assertIn("warning: author gemini-3-1-pro-high/high is not in verifier_strength", out)
        proc2 = self.run_agy("gemini-4-neon", None, author_tier="standard")
        self.assertEqual(proc2.returncode, 0, self.out_text(proc2))
        self.assertNotIn("warning: author", proc2.stderr.decode("utf-8", "replace"))

    def test_corrupted_decisions_store_fails_preflight_at_high(self) -> None:
        self.configure_antigravity("ok", high_risk=True)
        self.gate()
        self.write(".verifyrig/decisions.jsonl", b"{not valid json\n")
        proc = self.run_agy("gemini-4-neon", "high")
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 3, out)
        self.assertFalse(self.marker.exists())
        self.assertIn("decisions.jsonl", out)

    def test_d16_amend_author_unblocks_and_preserves_original_verdict_and_round(self) -> None:
        r1_pid, r1_path, r1_raw = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        self.add_decision(
            statement=f"Correct mistyped author slug amend_author:{r1_pid}:gemini-4-neon/high",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=_utc_now() - datetime.timedelta(minutes=5),
        )
        proc = self.run_agy("gemini-4-neon", "high")
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 0, out)
        self.assertTrue(self.marker.exists())
        self.assertEqual(r1_path.read_bytes(), r1_raw, "original verdict JSON must stay byte-identical")
        doc = self.verdict_doc()
        self.assertEqual(doc["verdict"], "PASS")
        self.assertEqual(doc["round"], 2, "FAIL round must remain on the escalation ladder")
        self.assertEqual(doc["earlier_authors"], [{"model": "gemini-4-neon", "effort": "high", "model_family": "gemini"}])
        chk = self.check()
        self.assertEqual(chk.returncode, 0, self.out_text(chk))

    def test_d16_amend_author_to_xhigh_triggers_r4_auto_raise(self) -> None:
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        self.add_decision(
            statement=f"Actual author was xhigh amend_author:{r1_pid}:gemini-4-neon/xhigh",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=_utc_now() - datetime.timedelta(minutes=5),
        )
        proc = self.run_agy("gemini-4-neon", "high")
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("R4 raised verifier from gemini-4-neon/high to gemini-4-neon/xhigh", out)
        doc = self.verdict_doc()
        self.assertEqual((doc["verifier"]["model"], doc["verifier"]["effort"]), ("gemini-4-neon", "xhigh"))
        self.assertEqual(self.check().returncode, 0)

    def test_d16_amend_author_non_matching_scope_is_ignored(self) -> None:
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        self.add_decision(
            statement=f"Wrong scope amend_author:{r1_pid}:gemini-4-neon/high",
            scope=["docs/**"],
            when=_utc_now() - datetime.timedelta(minutes=5),
        )
        proc = self.run_agy("gemini-4-neon", "high")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertFalse(self.marker.exists())

    def test_d16_amend_author_expiration_and_supersession_not_after_determinism(self) -> None:
        now = _utc_now()
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")

        # Expired before now -> ignored
        exp_rec = self.add_decision(
            statement=f"Expired amend amend_author:{r1_pid}:gemini-4-neon/high",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=now - datetime.timedelta(hours=2),
            expires_at=now - datetime.timedelta(hours=1),
        )
        self.assertEqual(self.run_agy("gemini-4-neon", "high").returncode, 3)

        # Superseded before now -> ignored
        old_rec = self.add_decision(
            statement=f"Old amend amend_author:{r1_pid}:gemini-4-neon/high",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=now - datetime.timedelta(minutes=50),
            supersedes=[exp_rec["id"]],
        )
        self.add_decision(
            statement="Revoke old amendment",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=now - datetime.timedelta(minutes=40),
            supersedes=[old_rec["id"]],
        )
        self.assertEqual(self.run_agy("gemini-4-neon", "high").returncode, 3)

        # Active now (expires shortly in the future) -> succeeds and stays valid after expiry/supersession
        active_rec = self.add_decision(
            statement=f"Valid amend amend_author:{r1_pid}:gemini-4-neon/high",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=now - datetime.timedelta(minutes=5),
            expires_at=now + datetime.timedelta(minutes=10),
        )
        proc = self.run_agy("gemini-4-neon", "high")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        doc = self.verdict_doc()
        created = decisions.parse_ts(doc["created_at"])
        assert created is not None

        # Supersede strictly AFTER verdict.created_at
        self.add_decision(
            statement="Later revocation after verdict was recorded",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=created + datetime.timedelta(seconds=5),
            supersedes=[active_rec["id"]],
        )
        chk = self.check()
        self.assertEqual(chk.returncode, 0, self.out_text(chk))

    def test_conflicting_amend_author_tokens_in_same_statement_fail_closed(self) -> None:
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        self.add_decision(
            statement=(
                f"Conflicting amend_author:{r1_pid}:gemini-4-neon/high "
                f"and amend_author:{r1_pid}:gemini-4-carbon/medium"
            ),
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=_utc_now() - datetime.timedelta(minutes=5),
        )
        proc = self.run_agy("gemini-4-neon", "high")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertFalse(self.marker.exists())

    def test_tampering_decisions_store_after_amended_pass_fails_verdict_check(self) -> None:
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        self.add_decision(
            statement=f"Valid amend amend_author:{r1_pid}:gemini-4-neon/high",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=_utc_now() - datetime.timedelta(minutes=5),
        )
        proc = self.run_agy("gemini-4-neon", "high")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        dpath = self.repo / ".verifyrig" / "decisions.jsonl"
        dpath.write_text(dpath.read_text(encoding="utf-8") + "{tampered\n", encoding="utf-8")
        chk = self.check()
        self.assertNotEqual(chk.returncode, 0, self.out_text(chk))

    def test_prior_pass_verdict_before_d16_amend_stays_consistent(self) -> None:
        r1_pid, _, _ = self.seed_prior_fail_verdict(model="gemini-4-neon", effort="high")
        self.advance_to_round2("ok")
        proc = self.run_agy("gemini-4-neon", "high")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        r2_doc = self.verdict_doc()
        r2_created = decisions.parse_ts(r2_doc["created_at"])
        assert r2_created is not None
        self.add_decision(
            statement=f"Later amendment amend_author:{r1_pid}:gemini-4-neon/xhigh",
            scope=[f".verifyrig/verdicts/{r1_pid}.json"],
            when=r2_created + datetime.timedelta(seconds=5),
        )
        chk = self.check()
        self.assertEqual(chk.returncode, 0, self.out_text(chk))

    def test_focus_spot_review_ignores_poisoned_earlier_authors(self) -> None:
        self.seed_prior_fail_verdict(model="gemini-3-1-pro-high", effort="high")
        self.advance_to_round2("ok")
        proc = self.run_agy("gemini-4-neon", "high", extra=["--focus", "src/rate.py"])
        out = self.out_text(proc)
        self.assertEqual(proc.returncode, 0, out)
        self.assertTrue(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
