#!/usr/bin/env python3
"""WP3: `blocking`/`advisory` severity policy and `--focus` spot reviews."""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_runner import RunnerRepoCase  # noqa: E402
from test_verdict import CATS, KIT_ROOT, RepoCase, _doc, _finding  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import findings, jsonschema_lite, runner, verdict  # noqa: E402

SPOT_FAKE = r'''
import json, os, re, subprocess, sys
from pathlib import Path

mode = sys.argv[1]
brief = sys.stdin.read()

def vr_cmd(kind):
    m = re.search(r"`(python3 [^`]*? " + kind + r" [^`]*)`", brief)
    argv = m.group(1).split()
    argv[0] = sys.executable
    return argv

pid = json.loads(subprocess.run(vr_cmd("patch-id") + ["--json"], capture_output=True, check=True).stdout.decode("utf-8"))["patch_id"]
m_focus = re.search(r"spot focus paths \([^)]+\): ([^\n]+)", brief)
paths = [p.strip() for p in m_focus.group(1).split(",")] if m_focus else ["src/auth.py"]

items = []
if mode == "advisory":
    items = [{
        "id": "F1",
        "status": "CONFIRMED",
        "category": "correctness",
        "severity": "advisory",
        "root_cause": "minor-polish",
        "path": paths[0],
        "line": 1,
        "scenario": "minor formatting edge case in helper output",
        "repro": {"command": "python -c 'print(1)'", "exit": 1, "output_excerpt": "1"},
    }]
elif mode == "security-advisory":
    items = [{
        "id": "F1",
        "status": "CONFIRMED",
        "category": "hygiene_security",
        "severity": "advisory",
        "root_cause": "weak-token",
        "path": paths[0],
        "line": 1,
        "scenario": "predictable token generation allows guessing",
        "repro": {"command": "python -c 'print(1)'", "exit": 1, "output_excerpt": "1"},
    }]
elif mode == "blocking":
    items = [{
        "id": "F1",
        "status": "CONFIRMED",
        "category": "correctness",
        "severity": "blocking",
        "root_cause": "auth-bypass",
        "path": paths[0],
        "line": 1,
        "scenario": "empty password bypasses login validation",
        "repro": {"command": "python -c 'print(1)'", "exit": 1, "output_excerpt": "1"},
    }]
elif mode == "tamper":
    Path(sys.argv[2], "src", "auth.py").write_text("tampered\n", encoding="utf-8")

doc = {
    "schema": "verifyrig/findings@1",
    "patch_id": pid,
    "verifier": {"tool": "self-claimed", "model": "self-claimed", "model_family": "self", "tier": "light"},
    "coverage": {"paths_reviewed": paths, "categories_checked": %(cats)s},
    "findings": items,
    "summary": "spot fake review",
}
print(json.dumps(doc))
''' % {"cats": repr(CATS)}


class SeverityPolicyTests(RepoCase):
    def _set_gates(self, severity_policy: str | None = None, high_risk_paths: list[str] | None = None) -> None:
        vsec: dict = {"enforce_at": "push", "storage": "local"}
        if severity_policy is not None:
            vsec["severity_policy"] = severity_policy
        if high_risk_paths is not None:
            vsec["high_risk_paths"] = high_risk_paths
        self.write(".verifyrig/gates.json", (json.dumps({"quality_gate_commands": [], "verdict": vsec}, indent=2) + "\n").encode("utf-8"))
        self.commit("update gates")

    def test_missing_severity_defaults_to_blocking_and_stays_schema_valid(self) -> None:
        item = _finding(status="CONFIRMED", line=2)
        self.assertNotIn("severity", item)
        self.assertEqual(verdict.effective_severity(item), ("blocking", None))
        doc = _doc(findings=[item])
        citer = lambda _p, _l: None
        strict_out = verdict.compute(doc, doc["layer1"]["gates_sha256"], citer, severity_policy="strict")
        bal_out = verdict.compute(doc, doc["layer1"]["gates_sha256"], citer, severity_policy="balanced")
        self.assertEqual(strict_out.verdict, "FAIL")
        self.assertEqual(bal_out.verdict, "FAIL")
        self.gate()
        self.assertEqual(self.record(self.findings_file([item])).returncode, 1)
        vschema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
        self.assertEqual(jsonschema_lite.validate(self.verdict_doc(), vschema), [])

    def test_strict_fails_advisory_while_balanced_passes_with_warning(self) -> None:
        item = _finding(status="CONFIRMED", line=2, severity="advisory")
        # Default strict policy fails
        self.gate()
        proc_strict = self.record(self.findings_file([item]))
        self.assertEqual(proc_strict.returncode, 1, self.out_text(proc_strict))
        self.assertEqual(self.verdict_doc()["verdict"], "FAIL")

        # Edit gates.json to balanced on the same patch-id: old strict verdict must become stale
        self.write(
            ".verifyrig/gates.json",
            (json.dumps({"quality_gate_commands": [], "verdict": {"enforce_at": "push", "storage": "local", "severity_policy": "balanced"}}, indent=2) + "\n").encode("utf-8"),
        )
        stale_chk = self.check()
        self.assertEqual(stale_chk.returncode, 2, self.out_text(stale_chk))
        self.assertIn("severity_policy does not match gates.json", self.out_text(stale_chk))

        # Commit balanced gates, re-gate & re-record: advisory passes with warning
        shutil.rmtree(self.repo / ".verifyrig" / "run", ignore_errors=True)
        self.commit("enable balanced severity policy")
        self.gate()
        ff = self.findings_file([item], paths=["src/rate.py", ".verifyrig/gates.json"])
        proc_bal = self.record(ff)
        self.assertEqual(proc_bal.returncode, 0, self.out_text(proc_bal))
        vdoc = self.verdict_doc()
        self.assertEqual(vdoc["severity_policy"], "balanced")
        self.assertEqual(vdoc["verdict"], "PASS")
        self.assertTrue(any("non-blocking advisory" in w for w in vdoc["warnings"]))
        self.assertEqual(self.check().returncode, 0)

    def test_security_and_high_risk_test_integrity_cannot_be_advisory(self) -> None:
        self._set_gates(severity_policy="balanced", high_risk_paths=["src/auth.py"])
        sec = _finding(id="F1", status="CONFIRMED", category="hygiene_security", severity="advisory", path="src/rate.py", line=2)
        eff_s, note_s = verdict.effective_severity(sec, ["src/auth.py"])
        self.assertEqual(eff_s, "blocking")
        self.assertIn("hygiene_security", note_s or "")

        ti_high = _finding(id="F2", status="CONFIRMED", category="test_integrity", severity="advisory", path="src/auth.py", line=1)
        eff_t, note_t = verdict.effective_severity(ti_high, ["src/auth.py"])
        self.assertEqual(eff_t, "blocking")
        self.assertIn("high_risk_paths", note_t or "")

        ti_normal = _finding(id="F3", status="CONFIRMED", category="test_integrity", severity="advisory", path="src/rate.py", line=2)
        self.assertEqual(verdict.effective_severity(ti_normal, ["src/auth.py"]), ("advisory", None))

        ti_no_path = _finding(id="F4", status="CONFIRMED", category="test_integrity", severity="advisory", path=None, line=None)
        eff_np, note_np = verdict.effective_severity(ti_no_path, [])
        self.assertEqual(eff_np, "blocking")
        self.assertIn("without a path", note_np or "")

        doc = _doc(findings=[sec])
        out = verdict.compute(
            doc, doc["layer1"]["gates_sha256"], lambda _p, _l: None,
            severity_policy="balanced", high_risk_paths=["src/auth.py"],
        )
        self.assertEqual(out.verdict, "FAIL")
        self.assertTrue(any("forced blocking" in r for r in out.reasons))

    def test_advisory_with_missing_repro_is_still_inconclusive(self) -> None:
        bad = _finding(status="CONFIRMED", line=2, severity="advisory")
        bad.pop("repro")
        doc = _doc(findings=[bad])
        out = verdict.compute(doc, doc["layer1"]["gates_sha256"], lambda _p, _l: None, severity_policy="balanced")
        self.assertEqual(out.verdict, "INCONCLUSIVE")

    def test_invalid_severity_policy_is_config_error(self) -> None:
        self.write(
            ".verifyrig/gates.json",
            (json.dumps({"quality_gate_commands": [], "verdict": {"severity_policy": "lenient"}}) + "\n").encode("utf-8"),
        )
        proc = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("severity_policy", self.out_text(proc))

    def test_gemini_schema_supports_optional_severity(self) -> None:
        strict = findings.load_schema(findings.SCHEMA_FILE)
        derived = runner.gemini_schema(strict)
        item = derived["properties"]["findings"]["items"]
        self.assertEqual(item["properties"]["severity"]["type"], "string")
        self.assertEqual(item["properties"]["severity"]["enum"], ["blocking", "advisory"])
        self.assertNotIn("severity", item["required"])


class FocusSpotReviewTests(RunnerRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.write_text(SPOT_FAKE, encoding="utf-8")
        self.write("src/auth.py", b"def login(pw):\n    return pw == 'secret'\n")
        self.write("src/ui.py", b"def render():\n    return '<div>ok</div>'\n")
        self.commit("add auth and ui")

    def _cfg(self, mode: str, severity_policy: str = "balanced") -> None:
        gates = {
            "quality_gate_commands": [],
            "verdict": {
                "enforce_at": "push",
                "storage": "local",
                "severity_policy": severity_policy,
                "runner": {
                    "tool": "claude-code",
                    "argv": ["python", str(self.fake), mode, str(self.repo), "--model={model}", "--effort={effort}"],
                    "extract": "raw",
                    "stdin": "brief",
                    "model_family": "fam-v",
                    "isolation": "clone",
                },
            },
        }
        self.write(".verifyrig/gates.json", (json.dumps(gates, indent=2) + "\n").encode("utf-8"))
        self.commit(f"cfg {mode} {severity_policy}")

    def _spot(self, *focus: str) -> object:
        args = ["review", "--runner", "--author-tool", "author", "--author-model", "m", "--author-tier", "standard", "--base", "main"]
        for pat in focus:
            args.extend(["--focus", pat])
        return self.vr(*args)

    def test_focus_prepare_and_runner_do_not_write_formal_verdict(self) -> None:
        self._cfg("ok", severity_policy="balanced")
        # Prepare a spot brief (without writing formal brief.json)
        prep = self.vr("review", "--prepare", "--base", "main", "--focus", "src/auth.py")
        self.assertEqual(prep.returncode, 0, self.out_text(prep))
        self.assertIn("spot brief:", self.out_text(prep))
        patch = self.patch_id()
        rdir = self.repo / ".verifyrig" / "run" / patch
        self.assertFalse((rdir / "brief.json").exists())
        self.assertTrue(list(rdir.glob("spot-*-brief.json")))

        # Run spot review WITHOUT layer1.json
        proc = self._spot("src/auth.py")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn("formal verdict untouched", self.out_text(proc))
        spot_files = [p for p in rdir.glob("spot-*.json") if not p.name.endswith(("-brief.json", "-findings.json"))]
        self.assertEqual(len(spot_files), 1)
        spot_doc = json.loads(spot_files[0].read_text(encoding="utf-8"))
        self.assertEqual(spot_doc["schema"], "verifyrig/spot-review@1")
        self.assertFalse(spot_doc["formal_verdict"])
        self.assertEqual(spot_doc["focus_paths"], ["src/auth.py"])
        self.assertEqual(spot_doc["outcome"], "PASS")
        # Formal verdict MUST NOT exist
        self.assertFalse((self.repo / ".verifyrig" / "verdicts" / f"{patch}.json").exists())
        self.assertEqual(self.check().returncode, 2)

    def test_focus_applies_severity_policy_security_floor_and_r3_tamper(self) -> None:
        self._cfg("advisory", severity_policy="balanced")
        p_adv = self._spot("src/auth.py")
        self.assertEqual(p_adv.returncode, 0, self.out_text(p_adv))
        self.assertIn("non-blocking advisory", self.out_text(p_adv))

        self._cfg("security-advisory", severity_policy="balanced")
        p_sec = self._spot("src/auth.py")
        self.assertEqual(p_sec.returncode, 1, self.out_text(p_sec))
        self.assertIn("forced blocking", self.out_text(p_sec))

        self._cfg("tamper", severity_policy="balanced")
        p_tamper = self._spot("src/auth.py")
        self.assertEqual(p_tamper.returncode, 2, self.out_text(p_tamper))
        self.assertIn("author tree changed during the review (R3)", self.out_text(p_tamper))
        rdir = self.repo / ".verifyrig" / "run" / self.patch_id()
        spot_files = [p for p in rdir.glob("spot-*.json") if not p.name.endswith(("-brief.json", "-findings.json"))]
        self.assertEqual(len(spot_files), 1)
        self.assertEqual(json.loads(spot_files[0].read_text(encoding="utf-8"))["runner"]["status"], "author-tree-changed")

    def test_focus_rejects_unmatched_and_invalid_patterns(self) -> None:
        self._cfg("ok", severity_policy="balanced")
        p_miss = self._spot("src/nonexistent.py")
        self.assertEqual(p_miss.returncode, 3, self.out_text(p_miss))
        self.assertIn("no diff paths match", self.out_text(p_miss))

        p_trav = self._spot("../evil.py")
        self.assertEqual(p_trav.returncode, 3, self.out_text(p_trav))
        self.assertIn("repository-relative", self.out_text(p_trav))

        p_abs = self._spot("/etc/passwd")
        self.assertEqual(p_abs.returncode, 3, self.out_text(p_abs))


if __name__ == "__main__":
    unittest.main()
