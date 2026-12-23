#!/usr/bin/env python3
"""WP1: Default `.verifyrig/threat-model.md` auto-binding and `--no-threat-model` opt-out."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_runner import RunnerRepoCase  # noqa: E402
from test_verdict import CATS, KIT_ROOT, RepoCase, _finding  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import review, verdict  # noqa: E402

OUT_OF_MODEL_FAKE = r'''
import json, re, subprocess, sys

brief = sys.stdin.read()

def vr_cmd(kind):
    m = re.search(r"`(python3 [^`]*? " + kind + r" [^`]*)`", brief)
    argv = m.group(1).split()
    argv[0] = sys.executable
    return argv

def run(argv):
    return subprocess.run(argv, capture_output=True, check=True).stdout.decode("utf-8")

pid = json.loads(run(vr_cmd("patch-id") + ["--json"]))["patch_id"]
diff = run(vr_cmd("diff"))
paths = sorted({l[6:] for l in diff.splitlines() if l.startswith(("+++ b/", "--- a/"))})
item = {
    "id": "F1",
    "status": "CONFIRMED",
    "category": "correctness",
    "root_cause": "edge-case",
    "path": "src/rate.py",
    "line": 2,
    "scenario": "rate(0.125) returns 0.12; expected 0.13 (outside threat model)",
    "repro": {"command": "python -c 'print(0.12)'", "exit": 1, "output_excerpt": "0.12"},
    "in_threat_model": False,
}
doc = {
    "schema": "verifyrig/findings@1",
    "patch_id": pid,
    "verifier": {"tool": "self-claimed", "model": "self-claimed", "model_family": "self", "tier": "light"},
    "coverage": {"paths_reviewed": paths, "categories_checked": %(cats)s},
    "findings": [item],
    "summary": "out-of-model fake review",
}
print(json.dumps(doc))
''' % {"cats": repr(CATS)}


class DefaultThreatModelPrepareTests(RepoCase):
    def test_auto_binds_default_threat_model_and_caps_finding(self) -> None:
        raw = b"trusted: caller\ndefended: rounding\nout_of_scope: exotic formats\n"
        self.write(".verifyrig/threat-model.md", raw)
        self.commit("add default threat model")
        expected_sha = hashlib.sha256(raw).hexdigest()

        proc = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn(f"threat model: .verifyrig/threat-model.md (sha256 {expected_sha[:12]})", self.out_text(proc))

        patch = self.patch_id()
        brief_md = (self.repo / ".verifyrig" / "run" / patch / "brief.md").read_text(encoding="utf-8")
        brief_meta = json.loads((self.repo / ".verifyrig" / "run" / patch / "brief.json").read_text(encoding="utf-8"))
        self.assertIn(f"## Threat model (sha256 {expected_sha})", brief_md)
        self.assertIn("defended: rounding", brief_md)
        self.assertEqual(brief_meta["threat_model_sha256"], expected_sha)

        self.gate()
        item = _finding(status="CONFIRMED", line=2, in_threat_model=False)
        ff = self.findings_file([item], paths=["src/rate.py", ".verifyrig/threat-model.md"])
        self.assertEqual(self.record(ff).returncode, 0)
        doc = self.verdict_doc()
        self.assertEqual(doc["threat_model_sha256"], expected_sha)
        self.assertEqual(doc["findings"][0]["final"], "PLAUSIBLE")
        self.assertEqual(doc["verdict"], "PASS")
        self.assertEqual(self.check().returncode, 0)

    def test_auto_binds_default_threat_model_from_subdirectory(self) -> None:
        raw = b"trusted: local user\ndefended: invariants\n"
        self.write(".verifyrig/threat-model.md", raw)
        expected_sha = hashlib.sha256(raw).hexdigest()

        sub = self.repo / "src"
        proc = subprocess.run(
            [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), "review", "--prepare", "--base", "main"],
            cwd=str(sub),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        patch = self.patch_id()
        brief_meta = json.loads((self.repo / ".verifyrig" / "run" / patch / "brief.json").read_text(encoding="utf-8"))
        self.assertEqual(brief_meta["threat_model_sha256"], expected_sha)

    def test_explicit_threat_model_overrides_default(self) -> None:
        self.write(".verifyrig/threat-model.md", b"default: rule\n")
        custom_raw = b"custom: override rule\n"
        custom_path = self.out / "custom-tm.md"
        custom_path.write_bytes(custom_raw)
        expected_sha = hashlib.sha256(custom_raw).hexdigest()

        proc = self.vr("review", "--prepare", "--base", "main", "--threat-model", str(custom_path))
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        patch = self.patch_id()
        brief_md = (self.repo / ".verifyrig" / "run" / patch / "brief.md").read_text(encoding="utf-8")
        brief_meta = json.loads((self.repo / ".verifyrig" / "run" / patch / "brief.json").read_text(encoding="utf-8"))
        self.assertEqual(brief_meta["threat_model_sha256"], expected_sha)
        self.assertIn("custom: override rule", brief_md)
        self.assertNotIn("default: rule", brief_md)

    def test_no_threat_model_opts_out_on_prepare(self) -> None:
        self.write(".verifyrig/threat-model.md", b"trusted: caller\ndefended: core\n")
        self.commit("add default threat model")
        proc = self.vr("review", "--prepare", "--base", "main", "--no-threat-model")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertNotIn("threat model:", self.out_text(proc))

        patch = self.patch_id()
        brief_md = (self.repo / ".verifyrig" / "run" / patch / "brief.md").read_text(encoding="utf-8")
        brief_meta = json.loads((self.repo / ".verifyrig" / "run" / patch / "brief.json").read_text(encoding="utf-8"))
        self.assertNotIn("## Threat model", brief_md)
        self.assertIsNone(brief_meta["threat_model_sha256"])

        self.gate()
        item = _finding(status="CONFIRMED", line=2, in_threat_model=False)
        ff = self.findings_file([item], paths=["src/rate.py", ".verifyrig/threat-model.md"])
        self.assertEqual(self.record(ff).returncode, 1)
        doc = self.verdict_doc()
        self.assertIsNone(doc["threat_model_sha256"])
        self.assertEqual(doc["findings"][0]["final"], "CONFIRMED")
        self.assertEqual(doc["verdict"], "FAIL")

    def test_absent_default_threat_model_remains_unbound(self) -> None:
        self.assertFalse((self.repo / ".verifyrig" / "threat-model.md").exists())
        proc = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        patch = self.patch_id()
        brief_meta = json.loads((self.repo / ".verifyrig" / "run" / patch / "brief.json").read_text(encoding="utf-8"))
        self.assertIsNone(brief_meta["threat_model_sha256"])

    def test_mutual_exclusion_cli_and_helper(self) -> None:
        tm = self.out / "tm.md"
        tm.write_text("trusted: caller\n", encoding="utf-8")
        proc = self.vr("review", "--prepare", "--base", "main", "--threat-model", str(tm), "--no-threat-model")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        with self.assertRaises(verdict.ConfigError):
            review.read_threat_model(self.repo, str(tm), repo_root=self.repo, no_threat_model=True)

    def test_fail_closed_empty_default_and_explicit_threat_models(self) -> None:
        self.write(".verifyrig/threat-model.md", b"   \n\t\n")
        proc = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("empty", proc.stderr.decode("utf-8", "replace"))

        empty_custom = self.out / "empty.md"
        empty_custom.write_text("  \n", encoding="utf-8")
        proc_explicit = self.vr("review", "--prepare", "--base", "main", "--threat-model", str(empty_custom))
        self.assertEqual(proc_explicit.returncode, 3, self.out_text(proc_explicit))
        self.assertIn("empty", proc_explicit.stderr.decode("utf-8", "replace"))

        proc_blank = self.vr("review", "--prepare", "--base", "main", "--threat-model", "   ")
        self.assertEqual(proc_blank.returncode, 3, self.out_text(proc_blank))
        self.assertIn("must not be empty", proc_blank.stderr.decode("utf-8", "replace"))

    def test_fail_closed_directory_and_broken_symlink_default_threat_model(self) -> None:
        tm_dir = self.repo / ".verifyrig" / "threat-model.md"
        tm_dir.mkdir(parents=True)
        proc = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("cannot read threat model", proc.stderr.decode("utf-8", "replace"))

        tm_dir.rmdir()
        self.assertFalse(tm_dir.exists())
        with mock.patch.object(Path, "is_symlink", return_value=True):
            with self.assertRaises(verdict.ConfigError) as ctx:
                review.read_threat_model(self.repo, None, repo_root=self.repo)
        self.assertIn("cannot read threat model", ctx.exception.message)

    def test_utf8_bom_threat_model_strips_bom_and_keeps_raw_sha256(self) -> None:
        raw = b"\xef\xbb\xbf# Threat Model\n- Defended: invariants\n"
        self.write(".verifyrig/threat-model.md", raw)
        expected_sha = hashlib.sha256(raw).hexdigest()
        proc = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        patch = self.patch_id()
        brief_bytes = (self.repo / ".verifyrig" / "run" / patch / "brief.md").read_bytes()
        self.assertNotIn(b"\xef\xbb\xbf", brief_bytes)
        self.assertIn(b"\n# Threat Model\n", brief_bytes)
        brief_meta = json.loads((self.repo / ".verifyrig" / "run" / patch / "brief.json").read_text(encoding="utf-8"))
        self.assertEqual(brief_meta["threat_model_sha256"], expected_sha)

        # BOM-only file is empty -> fail-closed exit 3
        self.write(".verifyrig/threat-model.md", b"\xef\xbb\xbf   \n")
        proc_empty = self.vr("review", "--prepare", "--base", "main")
        self.assertEqual(proc_empty.returncode, 3, self.out_text(proc_empty))
        self.assertIn("empty", proc_empty.stderr.decode("utf-8", "replace"))


class DefaultThreatModelRunnerTests(RunnerRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.write_text(OUT_OF_MODEL_FAKE, encoding="utf-8")
        self.configure("ok")

    def test_runner_auto_binds_default_threat_model(self) -> None:
        raw = b"trusted: caller\ndefended: core rounding\n"
        self.write(".verifyrig/threat-model.md", raw)
        expected_sha = hashlib.sha256(raw).hexdigest()
        self.commit("add default threat model")
        self.gate()

        proc = self.runner()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn(f"threat model .verifyrig/threat-model.md (sha256 {expected_sha[:12]})", self.out_text(proc))
        doc = self.verdict_doc()
        self.assertEqual(doc["threat_model_sha256"], expected_sha)
        self.assertEqual(doc["findings"][0]["final"], "PLAUSIBLE")
        self.assertEqual(doc["verdict"], "PASS")

    def test_runner_no_threat_model_disables_default(self) -> None:
        self.write(".verifyrig/threat-model.md", b"trusted: caller\ndefended: core rounding\n")
        self.commit("add default threat model")
        self.gate()

        proc = self.vr(
            "review",
            "--runner",
            "--no-threat-model",
            "--author-tool",
            "author",
            "--author-model",
            "m",
            "--author-tier",
            "standard",
            "--base",
            "main",
        )
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        self.assertNotIn("vr review --runner: threat model", self.out_text(proc))
        doc = self.verdict_doc()
        self.assertIsNone(doc["threat_model_sha256"])
        self.assertEqual(doc["findings"][0]["final"], "CONFIRMED")
        self.assertEqual(doc["verdict"], "FAIL")


if __name__ == "__main__":
    unittest.main()
