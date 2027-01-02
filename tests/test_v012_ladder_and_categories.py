#!/usr/bin/env python3
"""Regression tests for v0.12.0:
1. R4 history vs escalation-ladder history separation + prior_unpushed_fails visibility.
2. Splitting hygiene_security into security (forced blocking) and hygiene (advisory on non-risk paths under balanced),
   with full legacy verdict compatibility and 6-category transport schema for new runner launches.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_verdict import KIT_ROOT, RepoCase, _doc, _finding, _layer1  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import findings, ladder, patchid, runner, verdict  # noqa: E402

LEGACY_CATS = ["correctness", "contract", "decision", "test_integrity", "hygiene_security"]


class LadderSeparationTests(RepoCase):
    def _init_trunk_with_remote(self) -> tuple[str, str]:
        remote = self.root / "origin_v012.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\ntelemetry/\n")
        self.commit("ignore vr runtime")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        c0 = self.git("rev-parse", "main")
        self.write("src/t1.py", b"def t1():\n    return 1\n")
        self.commit("task 1 c1")
        c1 = self.git("rev-parse", "main")
        return c0, c1

    def _record_fail_at(self, base_sha: str, path: str, *, effort: str = "xhigh") -> None:
        b = patchid.compute(self.repo, base=base_sha)[0]
        self.gate("--base", base_sha)
        f = _finding(id="F1", status="CONFIRMED", category="correctness", path=path, line=2)
        proc = self.vr(
            "verdict", "record",
            "--from", str(self.findings_file([f], paths=[path], patch=b.patch_id)),
            "--base", base_sha,
            "--author-tool", "antigravity",
            "--author-model", "gemini-4-neon",
            "--author-tier", "high",
            "--author-effort", effort,
            "--verifier-effort", effort,
        )
        self.assertEqual(proc.returncode, 1, self.out_text(proc))

    def _record_pass_at(self, base_sha: str, path: str, *, effort: str = "medium") -> None:
        b = patchid.compute(self.repo, base=base_sha)[0]
        self.gate("--base", base_sha)
        proc = self.vr(
            "verdict", "record",
            "--from", str(
                self.findings_file(
                    [],
                    paths=[path],
                    patch=b.patch_id,
                    verifier={"tool": "claude-code", "model": "sonnet", "model_family": "claude", "tier": "standard"},
                )
            ),
            "--base", base_sha,
            "--author-tool", "claude-code",
            "--author-model", "sonnet",
            "--author-tier", "standard",
            "--author-effort", effort,
            "--verifier-effort", effort,
        )
        self.assertEqual(proc.returncode, 0, self.out_text(proc))

    def test_unpushed_prior_local_base_resets_ladder_only_and_preserves_r4(self) -> None:
        c0, _ = self._init_trunk_with_remote()
        # Task 1 (base c0, unpushed): fail on commit, amend, fail again (both xhigh).
        self._record_fail_at(c0, "src/t1.py", effort="xhigh")
        self.write("src/t1.py", b"def t1():\n    return 2\n")
        self.git("add", "src/t1.py")
        self.git("commit", "-q", "--amend", "-m", "task 1 amended")
        self._record_fail_at(c0, "src/t1.py", effort="xhigh")
        c1_amended = self.git("rev-parse", "main")

        # Task 2 starts from unpushed local base c1_amended.
        self.write("src/t2.py", b"def t2():\n    return 10\n")
        self.commit("task 2 c2")
        b2 = patchid.compute(self.repo, base=c1_amended)[0]

        # Ladder starts fresh at round 1, while R4 still sees BOTH xhigh prior FAILs.
        self.assertEqual(
            ladder.failed_rounds_before(self.repo, "main", b2.patch_id, base_ref=c1_amended, base_sha=c1_amended, scope="range"),
            0,
        )
        ea = verdict.earlier_authors(self.repo, "main", b2.patch_id, base_ref=c1_amended, base_sha=c1_amended, scope="range")
        self.assertEqual(len(ea), 2)
        self.assertTrue(all(item["effort"] == "xhigh" for item in ea))

        st_json = self.vr("status", "--json", "--base", c1_amended)
        self.assertEqual(st_json.returncode, 0, self.out_text(st_json))
        payload = json.loads(st_json.stdout.decode("utf-8"))
        self.assertEqual(payload["round"], 1)
        self.assertEqual(payload["failed_rounds"], 0)
        self.assertEqual(payload["ladder"]["step"], "none")
        self.assertEqual(payload["prior_unpushed_fails"], 2)

        st_text = self.vr("status", "--base", c1_amended)
        self.assertEqual(st_text.returncode, 0)
        self.assertIn("prior unpushed FAILs (other local base): 2", self.out_text(st_text))

        # Within Task 2 itself (same base_sha c1_amended), repeated FAILs escalate to round 2 -> 3 (STOP).
        self._record_fail_at(c1_amended, "src/t2.py", effort="xhigh")
        self.write("src/t2.py", b"def t2():\n    return 11\n")
        self.commit("task 2 fix 1")
        self._record_fail_at(c1_amended, "src/t2.py", effort="xhigh")
        self.write("src/t2.py", b"def t2():\n    return 12\n")
        self.commit("task 2 fix 2")
        self._record_fail_at(c1_amended, "src/t2.py", effort="xhigh")
        st_stop = json.loads(self.vr("status", "--json", "--base", c1_amended).stdout.decode("utf-8"))
        self.assertEqual(st_stop["failed_rounds"], 3)
        self.assertEqual(st_stop["ladder"]["step"], "stop")

        # Recording a PASS resets prior_unpushed_fails to 0.
        self.write("src/t2.py", b"def t2():\n    return 13\n")
        self.commit("task 2 pass")
        self._record_pass_at(c1_amended, "src/t2.py", effort="medium")
        st_after = json.loads(self.vr("status", "--json", "--base", c1_amended).stdout.decode("utf-8"))
        self.assertEqual(st_after["prior_unpushed_fails"], 0)
        self.assertEqual(st_after["failed_rounds"], 0)

    def test_feature_branch_rebase_does_not_reset_ladder(self) -> None:
        self.git("checkout", "-q", "main")
        m0 = self.git("rev-parse", "main")
        self.git("checkout", "-q", "-b", "feat/keep-ladder")
        self.write("src/feat.py", b"def f():\n    return 1\n")
        self.commit("feat c1")
        self._record_fail_at(m0, "src/feat.py", effort="high")

        # Advance main, rebase feat/keep-ladder onto it, and make a follow-up commit (round 2).
        self.git("checkout", "-q", "main")
        self.write("docs/note.md", b"note\n")
        self.commit("main advances")
        m1 = self.git("rev-parse", "main")
        self.git("checkout", "-q", "feat/keep-ladder")
        self.git("rebase", "-q", "main")
        self.write("src/feat.py", b"def f():\n    return 2\n")
        self.commit("feat c2 after rebase")
        b = patchid.compute(self.repo, base=m1)[0]
        self.assertEqual(
            ladder.failed_rounds_before(self.repo, "feat/keep-ladder", b.patch_id, base_ref=m1, base_sha=m1, scope="range"),
            1,
        )


class SecurityHygieneCategorySplitTests(RepoCase):
    class _FakeCiter:
        def __call__(self, path: Any, line: Any) -> Any:
            return None

    def _compute(
        self,
        items: List[Dict[str, Any]],
        *,
        policy: str = "balanced",
        high_risk: List[str] | None = None,
        categories: List[str] | None = None,
    ) -> verdict.Outcome:
        d = _doc(
            findings=items,
            coverage={
                "paths_reviewed": ["src/rate.py", "tests/test_rate.py"],
                "categories_checked": list(categories if categories is not None else findings.CATEGORIES),
            },
        )
        return verdict.compute(
            d,
            d["layer1"]["gates_sha256"],
            self._FakeCiter(),
            severity_policy=policy,
            high_risk_paths=high_risk or [],
        )

    def test_effective_severity_matrix_for_security_hygiene_and_legacy(self) -> None:
        h_normal = _finding(id="F1", status="CONFIRMED", category="hygiene", severity="advisory", path="src/rate.py", line=2)
        out_ok = self._compute([h_normal], policy="balanced", high_risk=["src/auth/**"])
        self.assertEqual(out_ok.verdict, "PASS", out_ok.reasons)
        self.assertTrue(any("advisory" in w for w in out_ok.warnings))

        # strict policy still fails hygiene advisory
        out_strict = self._compute([h_normal], policy="strict", high_risk=["src/auth/**"])
        self.assertEqual(out_strict.verdict, "FAIL")

        # hygiene on high_risk_paths -> forced blocking
        h_risk = _finding(id="F1", status="CONFIRMED", category="hygiene", severity="advisory", path="src/auth/login.py", line=2)
        out_risk = self._compute([h_risk], policy="balanced", high_risk=["src/auth/**"])
        self.assertEqual(out_risk.verdict, "FAIL")
        self.assertTrue(any("hygiene on high_risk_paths cannot be advisory" in r for r in out_risk.reasons))

        # hygiene without a path -> forced blocking
        h_nopath = _finding(id="F1", status="CONFIRMED", category="hygiene", severity="advisory", path=None, line=None)
        eff_np, reason_np = verdict.effective_severity(h_nopath, ["src/auth/**"])
        self.assertEqual(eff_np, "blocking")
        self.assertIn("without a path", reason_np or "")

        # security & legacy hygiene_security -> always forced blocking
        for cat in ("security", "hygiene_security"):
            item = _finding(id="F1", status="CONFIRMED", category=cat, severity="advisory", path="src/rate.py", line=2)
            out_sec = self._compute([item], policy="balanced", high_risk=[])
            self.assertEqual(out_sec.verdict, "FAIL", cat)
            self.assertTrue(any(f"{cat} cannot be advisory" in r for r in out_sec.reasons), out_sec.reasons)

    def test_legacy_five_category_verdict_still_verifies_pass(self) -> None:
        self.gate()
        fdoc = self.out / "legacy_findings.json"
        fdoc.write_text(
            json.dumps(
                {
                    "schema": findings.SCHEMA_ID,
                    "patch_id": patchid.compute(self.repo, base="main")[0].patch_id,
                    "verifier": {"tool": "t", "model": "sonnet", "model_family": "f", "tier": "standard"},
                    "coverage": {"paths_reviewed": ["src/rate.py"], "categories_checked": LEGACY_CATS},
                    "findings": [],
                    "summary": "legacy 5-category review",
                }
            ),
            encoding="utf-8",
        )
        rec = self.vr(
            "verdict", "record", "--from", str(fdoc),
            "--author-tool", "t", "--author-model", "sonnet", "--author-tier", "standard",
            "--author-effort", "medium", "--verifier-effort", "medium", "--base", "main",
        )
        self.assertEqual(rec.returncode, 0, self.out_text(rec))
        chk = self.check()
        self.assertEqual(chk.returncode, 0, self.out_text(chk))

    def test_missing_security_or_hygiene_is_inconclusive(self) -> None:
        without_sec = [c for c in findings.CATEGORIES if c != "security"]
        out1 = self._compute([], categories=without_sec)
        self.assertEqual(out1.verdict, "INCONCLUSIVE")
        self.assertTrue(any("categories not checked: security" in r for r in out1.reasons))

        without_hyg = [c for c in findings.CATEGORIES if c != "hygiene"]
        out2 = self._compute([], categories=without_hyg)
        self.assertEqual(out2.verdict, "INCONCLUSIVE")
        self.assertTrue(any("categories not checked: hygiene" in r for r in out2.reasons))

    def test_active_categories_schema_omits_legacy_without_mutating_canonical(self) -> None:
        canonical = findings.load_schema(findings.SCHEMA_FILE)
        snap = json.dumps(canonical, sort_keys=True)
        active = runner._active_categories_schema(canonical)
        self.assertEqual(json.dumps(canonical, sort_keys=True), snap)
        cov = active["properties"]["coverage"]["properties"]["categories_checked"]
        self.assertEqual(cov["maxItems"], 6)
        self.assertNotIn("hygiene_security", cov["items"]["enum"])
        self.assertEqual(cov["items"]["enum"], list(findings.CATEGORIES))
        fcat = active["properties"]["findings"]["items"]["properties"]["category"]
        self.assertNotIn("hygiene_security", fcat["enum"])
        self.assertIn("hygiene_security", canonical["properties"]["findings"]["items"]["properties"]["category"]["enum"])

    def test_verifier_brief_stays_under_word_budget(self) -> None:
        text = (KIT_ROOT / "templates" / "verifier-brief.md").read_text(encoding="utf-8")
        self.assertIn("--name-only", text)
        self.assertLess(len(text.split()), 720)

    def test_vr_diff_name_only_matches_coverage_paths_including_deleted_and_binary(self) -> None:
        self.write("src/obsolete.py", b"old = 1\n")
        self.commit("add obsolete file")
        base_sha = self.git("rev-parse", "HEAD")

        # Add a code file, add a binary file (NUL bytes), delete obsolete.py,
        # and add a verdict record file that must stay excluded.
        self.write("src/added.py", b"new = 2\n")
        self.write("assets/blob.bin", b"\x00\x01\x02\x03\xff")
        (self.repo / "src" / "obsolete.py").unlink()
        self.write(".verifyrig/verdicts/dummy.json", b"{}\n")
        self.commit("mixed add, binary, delete")

        binding = patchid.compute(self.repo, base=base_sha)[0]
        expected = verdict.diff_stats(self.repo, binding).paths
        self.assertEqual(expected, ["assets/blob.bin", "src/added.py", "src/obsolete.py"])

        proc = self.vr("diff", "--name-only", "--base", base_sha)
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        raw = proc.stdout.decode("utf-8")
        self.assertNotIn("\r", raw)
        self.assertEqual(raw.splitlines(), expected)

        # Empty diff -> exit 0 and empty stdout.
        empty = self.vr("diff", "--name-only", "--base", "HEAD")
        self.assertEqual(empty.returncode, 0, self.out_text(empty))
        self.assertEqual(empty.stdout, b"")


if __name__ == "__main__":
    unittest.main()
