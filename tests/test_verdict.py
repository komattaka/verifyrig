#!/usr/bin/env python3
"""S3 findings and verdict: schemas, jsonschema_lite, the §3.1 table, verdict binding (§3.2)."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

from verifyrig import findings, jsonschema_lite, patchid, verdict  # noqa: E402
from install_into_repo import install_into_repo  # noqa: E402

VR = KIT_ROOT / "scripts" / "vr.py"
CATS = list(findings.CATEGORIES)
P = "a" * 40
GATES_SHA = "b" * 64


# --------------------------------------------------------------------------- schema guard


class SchemaKeywordGuardTests(unittest.TestCase):
    def test_shipped_schemas_use_only_supported_keywords(self) -> None:
        for name in ("findings.schema.json", "verdict.schema.json"):
            schema = json.loads((KIT_ROOT / "schemas" / name).read_text(encoding="utf-8"))
            self.assertEqual(jsonschema_lite.unsupported_keywords(schema), [], name)
            jsonschema_lite.load_schema(KIT_ROOT / "schemas" / name)

    def test_unsupported_keywords_are_rejected(self) -> None:
        for bad in (
            {"type": "object", "oneOf": [{"type": "string"}]},
            {"properties": {"x": {"$ref": "#/defs/x"}}},
            {"items": {"format": "email"}},
            {"additionalProperties": {"minItems": 1}},
            {"type": "strng"},
        ):
            self.assertTrue(jsonschema_lite.unsupported_keywords(bad), bad)
        with self.assertRaises(jsonschema_lite.SchemaError):
            jsonschema_lite.validate({}, {"anyOf": [{"type": "object"}]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            path.write_text(json.dumps({"type": "object", "patternProperties": {}}), encoding="utf-8")
            with self.assertRaises(jsonschema_lite.SchemaError):
                jsonschema_lite.load_schema(path)

    def test_validator_semantics(self) -> None:
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["n", "s"],
            "properties": {
                "n": {"type": "integer", "minimum": 1},
                "s": {"type": "string", "pattern": "^[a-z]+$", "maxLength": 3},
                "a": {"type": "array", "maxItems": 1, "items": {"enum": ["x"]}},
                "c": {"const": True},
            },
        }
        self.assertEqual(jsonschema_lite.validate({"n": 1, "s": "ab"}, schema), [])
        self.assertTrue(jsonschema_lite.validate({"n": True, "s": "ab"}, schema))  # bool is not an integer
        self.assertTrue(jsonschema_lite.validate({"n": 0, "s": "ab"}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1, "s": "abcd"}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1, "s": "A"}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1, "s": "a", "z": 1}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1, "s": "a", "a": ["x", "x"]}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1, "s": "a", "a": ["y"]}, schema))
        self.assertTrue(jsonschema_lite.validate({"n": 1, "s": "a", "c": 1}, schema))  # 1 is not true


# --------------------------------------------------------------------------- §3.1 table


def _finding(**kw: Any) -> Dict[str, Any]:
    base = {
        "id": "F1",
        "status": "PLAUSIBLE",
        "category": "correctness",
        "root_cause": "neg-rounding",
        "path": "src/rate.py",
        "line": 3,
        "scenario": "rate=-0.005 rounds toward zero instead of away",
        "repro": {"command": "python -c \"print(rate(-0.005))\"", "exit": 0, "output_excerpt": "-0.0"},
    }
    base.update(kw)
    return base


def _layer1(**kw: Any) -> Dict[str, Any]:
    doc = {
        "schema": "verifyrig/layer1@1",
        "patch_id": P,
        "scope": "range",
        "tier": "full",
        "gates_sha256": GATES_SHA,
        "clean_tree": True,
        "passed": True,
        "results": [{"command": ["python", "-m", "unittest"], "exit": 0, "tests_ran": 3, "passed": True}],
        "static": [{"name": "no_secrets", "passed": True, "detail": "ok"}],
    }
    doc.update(kw)
    return doc


def _doc(**kw: Any) -> Dict[str, Any]:
    doc = {
        "patch_id": P,
        "diff": {"files": 2, "added": 5, "deleted": 1, "paths": ["src/rate.py", "tests/test_rate.py"]},
        "required_tier": "standard",
        "cross_family_required": False,
        "author": {"tool": "a", "model": "m", "model_family": "fam-a", "tier": "standard"},
        "verifier": {
            "tool": "v",
            "model": "m2",
            "model_family": "fam-b",
            "tier": "standard",
            "context": "unattested",
            "isolation": "none",
            "attested_by": "self",
        },
        "runner": None,
        "threat_model_sha256": None,
        "layer1": _layer1(),
        "findings_document": {"valid": True, "errors": [], "sha256": "c" * 64},
        "verifier_patch_id": P,
        "coverage": {"paths_reviewed": ["src/rate.py", "tests/test_rate.py"], "categories_checked": list(CATS)},
        "findings": [],
    }
    doc.update(kw)
    return doc


def _citer(path: object, line: object) -> Optional[str]:
    """In the diff: src/rate.py (10 lines) and tests/test_rate.py (10 lines)."""
    if path not in ("src/rate.py", "tests/test_rate.py"):
        return f"{path} is outside the reviewed diff and the declared evidence paths"
    if isinstance(line, int) and line > 10:
        return f"line {line} is beyond the end of {path} (10 lines at the head)"
    return None


def _set_verifier(**kw: Any) -> Dict[str, Any]:
    ver = copy.deepcopy(_doc()["verifier"])
    ver.update(kw)
    return ver


# (name, doc overrides, expected verdict, reason substring)
TABLE = [
    ("layer1_failed_is_fail", {"layer1": _layer1(passed=False, results=[
        {"command": ["pytest"], "exit": 1, "tests_ran": 2, "passed": False}])}, "FAIL", "Layer 1 full gate failed"),
    ("confirmed_finding_is_fail", {"findings": [_finding(status="CONFIRMED")]}, "FAIL", "F1 CONFIRMED"),
    ("layer1_missing_is_inconclusive", {"layer1": None}, "INCONCLUSIVE", "Layer 1 full result missing"),
    ("layer1_dirty_tree_is_inconclusive", {"layer1": _layer1(clean_tree=False)}, "INCONCLUSIVE", "dirty tree"),
    ("gates_sha_mismatch_is_inconclusive", {"layer1": _layer1(gates_sha256="d" * 64)}, "INCONCLUSIVE",
     "gates_sha256 mismatch"),
    ("layer1_inconsistent_is_inconclusive", {"layer1": _layer1(passed=True, results=[
        {"command": ["pytest"], "exit": 1, "tests_ran": 0, "passed": False}])}, "INCONCLUSIVE", "inconsistent"),
    ("layer1_other_patch_is_inconclusive", {"layer1": _layer1(patch_id="e" * 40)}, "INCONCLUSIVE",
     "another patch-id"),
    ("findings_invalid_is_inconclusive", {"findings_document": {"valid": False, "errors": ["not JSON"],
                                                                 "sha256": None}, "coverage": None},
     "INCONCLUSIVE", "findings document missing, unparseable, or schema-invalid"),
    ("verifier_patch_id_differs_is_inconclusive", {"verifier_patch_id": "f" * 40}, "INCONCLUSIVE",
     "the verifier reviewed patch-id"),
    ("coverage_missing_path_is_inconclusive", {"coverage": {"paths_reviewed": ["src/rate.py"],
                                                            "categories_checked": list(CATS)}},
     "INCONCLUSIVE", "misses diff path(s): tests/test_rate.py"),
    ("fewer_than_five_categories_is_inconclusive", {"coverage": {
        "paths_reviewed": ["src/rate.py", "tests/test_rate.py"], "categories_checked": CATS[:4]}},
     "INCONCLUSIVE", "categories not checked: security, hygiene"),
    ("verifier_below_required_tier_is_inconclusive", {"verifier": _set_verifier(tier="light")}, "INCONCLUSIVE",
     "below the required tier standard"),
    ("cross_family_not_met_is_inconclusive", {"cross_family_required": True,
                                             "verifier": _set_verifier(model_family="FAM-A")},
     "INCONCLUSIVE", "cross_family required"),
    ("high_tier_self_attested_is_inconclusive_d5", {"required_tier": "high", "verifier": _set_verifier(tier="high")},
     "INCONCLUSIVE", "attested_by vr (D5)"),
    ("high_tier_runner_attested_is_pass", {
        "required_tier": "high",
        "author": {"tool": "a", "model": "m", "model_family": "x", "tier": "high"},
        "verifier": _set_verifier(tier="high", attested_by="vr", context="fresh"),
        "runner": {"exit": 0, "status": "ok", "outcome": "ok", "attestation_sha256": "e" * 64}}, "PASS", ""),
    ("inconclusive_finding_is_inconclusive", {"findings": [_finding(status="CONFIRMED", scenario="too short")]},
     "INCONCLUSIVE", "finding F1 INCONCLUSIVE"),
    ("runner_denied_is_inconclusive", {"runner": {"exit": 0, "status": "denied", "outcome": "denied"}},
     "INCONCLUSIVE", "verifier runner denied"),
    ("none_of_the_above_is_pass", {"findings": [_finding()]}, "PASS", ""),
]


class VerdictTableTests(unittest.TestCase):
    def test_every_row_of_the_gate_table(self) -> None:
        for name, overrides, expected, reason in TABLE:
            with self.subTest(name):
                doc = _doc(**copy.deepcopy(overrides))
                outcome = verdict.compute(doc, GATES_SHA, _citer)
                self.assertEqual(outcome.verdict, expected, outcome.reasons)
                if reason:
                    self.assertTrue(any(reason in r for r in outcome.reasons), outcome.reasons)
                else:
                    self.assertEqual(outcome.reasons, [])

    def test_high_tier_verifier_below_author(self) -> None:
        doc = _doc(
            required_tier="high",
            author={"tool": "a", "model": "m", "model_family": "x", "tier": "high"},
            verifier=_set_verifier(tier="high", attested_by="vr", context="fresh"),
            runner={"exit": 0, "status": "ok", "outcome": "ok", "attestation_sha256": "e" * 64},
        )
        self.assertEqual(verdict.compute(doc, GATES_SHA, _citer).verdict, "PASS")
        doc["verifier"]["tier"] = "standard"
        reasons = verdict.compute(doc, GATES_SHA, _citer).reasons
        self.assertTrue(any("below the author tier high" in r for r in reasons), reasons)

    def test_attested_by_vr_without_runner_record(self) -> None:
        doc = _doc(verifier=_set_verifier(attested_by="vr", context="fresh"))
        outcome = verdict.compute(doc, GATES_SHA, _citer)
        self.assertEqual(outcome.verdict, "INCONCLUSIVE")

    def test_worst_case_wins(self) -> None:
        doc = _doc(layer1=None, findings=[_finding(status="CONFIRMED")])
        outcome = verdict.compute(doc, GATES_SHA, _citer)
        self.assertEqual(outcome.verdict, "FAIL")
        self.assertTrue(any("missing" in r for r in outcome.reasons))

    def test_plausible_is_listed_and_non_blocking(self) -> None:
        outcome = verdict.compute(_doc(findings=[_finding(id="P1")]), GATES_SHA, _citer)
        self.assertEqual(outcome.verdict, "PASS")
        self.assertEqual(outcome.findings[0]["final"], "PLAUSIBLE")
        self.assertTrue(any("P1" in w for w in outcome.warnings))
        self.assertTrue(any("attested_by self" in w for w in outcome.warnings))

    def test_finding_classification_steps(self) -> None:
        cases = [
            (_finding(status="CONFIRMED", path="src/other.py"), "INCONCLUSIVE", "outside the reviewed diff"),
            (_finding(status="CONFIRMED", line=11), "INCONCLUSIVE", "beyond the end"),
            (_finding(status="CONFIRMED", line=None), "INCONCLUSIVE", "needs path and line"),
            (_finding(status="CONFIRMED", path=None), "INCONCLUSIVE", "needs path and line"),
            (_finding(status="CONFIRMED", scenario="x" * 19), "INCONCLUSIVE", "shorter than 20"),
            (_finding(status="CONFIRMED", scenario="x" * 20), "CONFIRMED", None),
            (_finding(status="PLAUSIBLE", path="nowhere.py", line=None), "PLAUSIBLE", None),
        ]
        for item, final, why in cases:
            with self.subTest(item=item):
                got, reason = verdict.classify(verdict.claimed_findings([item])[0], _citer, False)
                self.assertEqual(got, final)
                if why:
                    self.assertIn(why, reason or "")
                else:
                    self.assertIsNone(reason)

    def test_threat_model_caps_out_of_model_findings(self) -> None:
        item = _finding(status="CONFIRMED", in_threat_model=False)
        self.assertEqual(verdict.classify(item, _citer, True)[0], "PLAUSIBLE")
        self.assertEqual(verdict.classify(item, _citer, False)[0], "CONFIRMED")
        bad = _finding(status="CONFIRMED", in_threat_model=False, line=99)
        self.assertEqual(verdict.classify(bad, _citer, True)[0], "INCONCLUSIVE")  # step 1 first
        doc = _doc(threat_model_sha256="9" * 64, findings=[item])
        self.assertEqual(verdict.compute(doc, GATES_SHA, _citer).verdict, "PASS")


class FindingsDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = findings.load_schema(findings.SCHEMA_FILE)

    def _raw(self, **kw: Any) -> bytes:
        doc = {
            "schema": "verifyrig/findings@1",
            "patch_id": P,
            "verifier": {"tool": "t", "model": "m", "model_family": "f", "tier": "standard"},
            "coverage": {"paths_reviewed": ["a"], "categories_checked": list(CATS)},
            "findings": [_finding()],
            "summary": "s",
        }
        doc.update(kw)
        return json.dumps(doc).encode("utf-8")

    def test_valid_with_bom_and_crlf(self) -> None:
        raw = b"\xef\xbb\xbf" + self._raw().replace(b", ", b",\r\n ")
        self.assertTrue(findings.parse(raw, self.schema).valid)

    def test_invalid_documents(self) -> None:
        cases = {
            "missing": None,
            "unparseable": b"{not json",
            "nan": self._raw().replace(b'"summary": "s"', b'"summary": NaN'),
            "extra_key": self._raw(score=95),
            "bad_status": self._raw(findings=[_finding(status="BLOCKER")]),
            "bad_category": self._raw(findings=[_finding(category="style")]),
            "dup_id": self._raw(findings=[_finding(), _finding()]),
            "long_summary": self._raw(summary="x" * 501),
            "long_excerpt": self._raw(findings=[_finding(repro={
                "command": "c", "exit": 1, "output_excerpt": "\n".join(["l"] * 21)})]),
            "bad_patch_id": self._raw(patch_id="HEAD"),
        }
        for name, raw in cases.items():
            with self.subTest(name):
                self.assertFalse(findings.parse(raw, self.schema).valid)

    def test_normalize_path(self) -> None:
        self.assertEqual(findings.normalize_path("./src\\a.py"), "src/a.py")
        for bad in ("/etc/passwd", "C:\\x", "../x", "a/../../b", "", None, 3):
            self.assertIsNone(findings.normalize_path(bad), bad)


# --------------------------------------------------------------------------- temp git repos


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-s3-")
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
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.out = self.root / "out"  # findings files live outside the repo (clean tree)
        self.out.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("docs/decisions/decision-ledger.md", (KIT_ROOT / "templates" / "decision-ledger.md").read_bytes())
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": []}\n')
        # the kit default profile, as the installer copies it: `vr verdict check` maps the verifier through it
        self.write(".verifyrig/profile.yaml", (KIT_ROOT / "profiles" / "claude-code.yaml").read_bytes())
        self.write("src/other.py", b"x = 1\n")
        self.write("src/gone.py", b"a = 1\nb = 2\nc = 3\n")
        self.commit("base")
        self.git("checkout", "-q", "-b", "feature")
        self.write("src/rate.py", b"def rate(x):\r\n    return round(x, 2)\r\n\r\n")
        self.commit("add rate")

    # ---- helpers

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=str(self.repo), env=self.env, capture_output=True)
        if proc.returncode != 0:
            raise AssertionError(f"git {args}: {proc.stderr.decode('utf-8', 'replace')}")
        return proc.stdout.decode("utf-8", "replace").strip()

    def write(self, rel: str, data: bytes) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def vr(self, *args: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(VR), *args], cwd=str(self.repo), env=self.env, input=stdin, capture_output=True
        )

    def out_text(self, proc: subprocess.CompletedProcess) -> str:
        return proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")

    def patch_id(self, *scope: str) -> str:
        proc = self.vr("patch-id", "--json", *(scope or ("--base", "main")))
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        return json.loads(proc.stdout)["patch_id"]

    def gate(self, *scope: str) -> None:
        proc = self.vr("gate", "--full", *(scope or ("--base", "main")))
        self.assertEqual(proc.returncode, 0, self.out_text(proc))

    def findings_file(self, items: Optional[List[Dict[str, Any]]] = None, name: str = "findings.json",
                      paths: Optional[List[str]] = None, patch: Optional[str] = None, **extra: Any) -> Path:
        doc = {
            "schema": "verifyrig/findings@1",
            "patch_id": patch or self.patch_id(),
            "verifier": {"tool": "fake", "model": "sonnet", "model_family": "fam-v", "tier": "standard"},
            "coverage": {"paths_reviewed": paths if paths is not None else ["src/rate.py"],
                         "categories_checked": list(CATS)},
            "findings": items or [],
            "summary": "reviewed",
        }
        doc.update(extra)
        path = self.out / name
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return path

    def record(self, source: Path, *scope: str) -> subprocess.CompletedProcess:
        return self.vr(
            "verdict", "record", "--from", str(source), "--author-tool", "fake", "--author-model", "m",
            "--author-tier", "standard", "--author-effort", "medium", "--verifier-effort", "medium",
            *(scope or ("--base", "main")),
        )

    def check(self, *scope: str) -> subprocess.CompletedProcess:
        return self.vr("verdict", "check", *(scope or ("--base", "main")))

    def verdict_doc(self, patch: Optional[str] = None) -> Dict[str, Any]:
        path = self.repo / ".verifyrig" / "verdicts" / f"{patch or self.patch_id()}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def pass_verdict(self) -> str:
        self.gate()
        proc = self.record(self.findings_file())
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        chk = self.check()
        self.assertEqual(chk.returncode, 0, self.out_text(chk))
        return self.patch_id()


class RecordAndCheckTests(RepoCase):
    def test_pass_end_to_end_is_schema_valid_and_self_attested(self) -> None:
        patch = self.pass_verdict()
        doc = self.verdict_doc(patch)
        schema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
        self.assertEqual(jsonschema_lite.validate(doc, schema), [])
        self.assertEqual(doc["verdict"], "PASS")
        self.assertEqual(doc["verifier"]["attested_by"], "self")
        self.assertEqual(doc["required_tier"], "light")
        self.assertEqual(doc["diff"]["paths"], ["src/rate.py"])
        self.assertIsNotNone(doc["layer1"]["gates_sha256"])
        self.assertTrue(any("attested_by self" in w for w in doc["warnings"]))

    def test_confirmed_finding_in_diff_is_fail(self) -> None:
        self.gate()
        item = _finding(status="CONFIRMED", path="src/rate.py", line=2)
        proc = self.record(self.findings_file([item]))
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        self.assertEqual(self.check().returncode, 2)

    def test_citation_outside_the_diff_is_an_inconclusive_finding(self) -> None:
        self.gate()
        item = _finding(status="CONFIRMED", path="src/other.py", line=1)
        proc = self.record(self.findings_file([item]))
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        f = self.verdict_doc()["findings"][0]
        self.assertEqual(f["final"], "INCONCLUSIVE")
        self.assertIn("outside the reviewed diff", f["downgrade_reason"])

    def test_citation_in_an_evidence_path_is_accepted(self) -> None:
        self.gate()
        patch = self.patch_id()
        item = _finding(status="CONFIRMED", path=f".verifyrig/run/{patch}/layer1.json", line=1)
        proc = self.record(self.findings_file([item]))
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        self.assertEqual(self.verdict_doc()["findings"][0]["final"], "CONFIRMED")

    def test_line_beyond_eof_is_an_inconclusive_finding(self) -> None:
        self.gate()
        ok = _finding(id="F1", status="CONFIRMED", path="src/rate.py", line=3)  # CRLF: 3 lines
        self.assertEqual(self.record(self.findings_file([ok])).returncode, 1)
        beyond = _finding(id="F1", status="CONFIRMED", path="src/rate.py", line=4)
        proc = self.record(self.findings_file([beyond]))
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("beyond the end", self.verdict_doc()["findings"][0]["downgrade_reason"])

    def test_deleted_file_is_cited_at_the_base(self) -> None:
        (self.repo / "src" / "gone.py").unlink()
        self.commit("delete gone")
        self.gate()
        paths = ["src/gone.py", "src/rate.py"]
        item = _finding(status="CONFIRMED", path="src/gone.py", line=3)
        self.assertEqual(self.record(self.findings_file([item], paths=paths)).returncode, 1)
        item = _finding(status="CONFIRMED", path="src/gone.py", line=4)
        self.assertEqual(self.record(self.findings_file([item], paths=paths)).returncode, 2)

    def test_layer1_missing_is_inconclusive(self) -> None:
        proc = self.record(self.findings_file())
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Layer 1 full result missing", self.out_text(proc))

    def test_findings_missing_unparseable_or_invalid_is_inconclusive(self) -> None:
        self.gate()
        bad = self.out / "bad.json"
        bad.write_text("{oops", encoding="utf-8")
        for source in (self.out / "absent.json", bad, self.findings_file(score=90)):
            with self.subTest(source=source.name):
                proc = self.record(source)
                self.assertEqual(proc.returncode, 2, self.out_text(proc))
                self.assertFalse(self.verdict_doc()["findings_document"]["valid"])
                self.assertEqual(self.check().returncode, 2)

    def test_findings_from_stdin(self) -> None:
        self.gate()
        raw = self.findings_file().read_bytes()
        proc = self.vr("verdict", "record", "--from", "-", "--author-tool", "t", "--author-model", "m",
                       "--author-tier", "standard", "--verifier-effort", "medium", "--base", "main", stdin=raw)
        self.assertEqual(proc.returncode, 0, self.out_text(proc))

    def test_verifier_reviewed_another_patch_id(self) -> None:
        self.gate()
        proc = self.record(self.findings_file(patch="0" * 40))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("the verifier reviewed patch-id", self.out_text(proc))

    def test_coverage_must_include_every_diff_path(self) -> None:
        self.gate()
        proc = self.record(self.findings_file(paths=[]))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("misses diff path", self.out_text(proc))

    def test_high_risk_path_requires_runner_attestation_d5(self) -> None:
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": [], "verdict": {"high_risk_paths": ["src/**"]}}\n')
        self.commit("high risk config")
        self.gate()
        doc_path = self.findings_file(paths=[".verifyrig/gates.json", "src/rate.py"])
        raw = json.loads(doc_path.read_text(encoding="utf-8"))
        raw["verifier"]["tier"] = "high"
        doc_path.write_text(json.dumps(raw), encoding="utf-8")
        proc = self.record(doc_path)
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        doc = self.verdict_doc()
        self.assertEqual(doc["required_tier"], "high")
        self.assertTrue(any("D5" in r for r in doc["verdict_reasons"]))

    def test_malformed_verdict_config_is_a_config_error(self) -> None:
        self.write(".verifyrig/gates.json", b'{"verdict": {"storage": "cloud"}}\n')
        self.commit("bad config")
        self.assertEqual(self.record(self.findings_file()).returncode, 3)

    def test_staged_scope_record_and_check(self) -> None:
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 3)\n")
        self.git("add", "-A")
        self.gate("--staged")
        patch = self.patch_id("--staged")
        source = self.findings_file(patch=patch)
        self.assertEqual(self.record(source, "--staged").returncode, 0)
        self.assertEqual(self.check("--staged").returncode, 0)


class StalenessTests(RepoCase):
    def test_hand_edited_verdict_is_stale(self) -> None:
        self.gate()
        self.assertEqual(self.record(self.findings_file([_finding(status="CONFIRMED", line=2)])).returncode, 1)
        path = self.repo / ".verifyrig" / "verdicts" / f"{self.patch_id()}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["verdict"] = "PASS"
        path.write_text(json.dumps(doc), encoding="utf-8")
        proc = self.check()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("stale or was edited", self.out_text(proc))

    def test_consistently_edited_finding_is_stale(self) -> None:
        self.gate()
        self.assertEqual(self.record(self.findings_file([_finding(status="CONFIRMED", line=2)])).returncode, 1)
        path = self.repo / ".verifyrig" / "verdicts" / f"{self.patch_id()}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["findings"][0]["status"] = doc["findings"][0]["final"] = "PLAUSIBLE"
        doc["verdict"], doc["verdict_reasons"] = "PASS", []
        doc["warnings"].append("non-blocking PLAUSIBLE finding(s): F1")
        path.write_text(json.dumps(doc), encoding="utf-8")
        proc = self.check()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("stored findings differ", self.out_text(proc))

    def test_gates_sha256_change_is_stale(self) -> None:
        self.pass_verdict()
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": [], "lock_wait_seconds": 5}\n')
        proc = self.check()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("gates_sha256 mismatch", self.out_text(proc))

    def test_amend_is_stale(self) -> None:
        old = self.pass_verdict()
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 4)\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--amend", "--no-edit")
        self.assertNotEqual(self.patch_id(), old)
        proc = self.check()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no verdict for patch-id", self.out_text(proc))

    def test_same_patch_id_rebase_reuses_the_verdict(self) -> None:
        patch = self.pass_verdict()
        head_before = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.write("docs/unrelated.md", b"upstream\n")
        self.commit("unrelated upstream")
        self.git("checkout", "-q", "feature")
        self.git("rebase", "-q", "main")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), head_before)
        self.assertEqual(self.patch_id(), patch)
        proc = self.check()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))

    def test_unsupported_kit_version_is_stale(self) -> None:
        patch = self.pass_verdict()
        path = self.repo / ".verifyrig" / "verdicts" / f"{patch}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["kit_version"] = "0.4.0"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertIn("not supported", self.out_text(self.check()))
        self.assertEqual(self.check().returncode, 2)

    def test_regenerated_layer1_must_match_the_embedded_one(self) -> None:
        patch = self.pass_verdict()
        l1 = self.repo / ".verifyrig" / "run" / patch / "layer1.json"
        data = json.loads(l1.read_text(encoding="utf-8"))
        data["static"][0]["detail"] = "changed"
        l1.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.check().returncode, 2)

    def test_check_a_non_head_ref(self) -> None:
        patch = self.pass_verdict()
        sha = self.git("rev-parse", "HEAD")
        self.write("src/rate.py", b"changed\n")
        self.commit("later")
        self.assertEqual(self.check().returncode, 2)
        self.assertEqual(self.check("--base", "main", "--ref", sha).returncode, 0)
        self.assertNotEqual(self.patch_id(), patch)


class PrepareAndInstallTests(RepoCase):
    def test_brief_holds_no_diff_text_and_binds_the_threat_model(self) -> None:
        tm = self.out / "tm.md"
        tm.write_text("trusted: caller\ndefended: rounding\n", encoding="utf-8")
        proc = self.vr("review", "--prepare", "--base", "main", "--threat-model", str(tm))
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        patch = self.patch_id()
        brief = (self.repo / ".verifyrig" / "run" / patch / "brief.md").read_text(encoding="utf-8")
        self.assertNotIn("round(x, 2)", brief)
        self.assertIn("diff --base", brief)
        self.assertIn("patch-id --base", brief)
        self.assertIn("required verifier tier: light", brief)
        self.assertIn("findings.schema.json", brief)
        self.gate()
        item = _finding(status="CONFIRMED", line=2, in_threat_model=False)
        self.assertEqual(self.record(self.findings_file([item])).returncode, 0)
        doc = self.verdict_doc()
        self.assertEqual(len(doc["threat_model_sha256"]), 64)
        self.assertEqual(doc["findings"][0]["final"], "PLAUSIBLE")
        self.assertEqual(self.check().returncode, 0)

    def test_installer_copies_schemas_and_ignores_outputs(self) -> None:
        target = self.root / "target"
        target.mkdir()
        install_into_repo(KIT_ROOT, target, profile="generic")
        vr_dir = target / ".verifyrig"
        self.assertTrue((vr_dir / "schemas" / "findings.schema.json").is_file())
        self.assertTrue((vr_dir / "schemas" / "verdict.schema.json").is_file())
        self.assertTrue((vr_dir / "scripts" / "verifyrig" / "verdict.py").is_file())
        self.assertEqual((vr_dir / ".gitignore").read_text(encoding="utf-8").split("\n")[1:3], ["run/", "verdicts/"])
        (vr_dir / "gates.json").write_text('{"verdict": {"storage": "committed"}}', encoding="utf-8")
        install_into_repo(KIT_ROOT, target, profile="generic")
        ignore = (vr_dir / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("run/", ignore)
        self.assertNotIn("verdicts/", ignore)

    def test_installed_core_records_a_verdict(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="generic", skip_starter_gate=True)
        self.commit("install verifyrig")
        self.gate()
        installed = self.repo / ".verifyrig" / "scripts" / "vr.py"
        paths = sorted(self.git("diff", "--name-only", "main", "HEAD").splitlines())
        proc = subprocess.run(
            [sys.executable, str(installed), "verdict", "record", "--from", str(self.findings_file(paths=paths)),
             "--author-tool", "t", "--author-model", "m", "--author-tier", "standard", "--verifier-effort", "medium",
             "--base", "main"],
            cwd=str(self.repo), env=self.env, capture_output=True,
        )
        # The install touches hub files (AGENTS.md), so the required tier is standard: PASS with a standard verifier.
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual(self.git("status", "--porcelain", "--", ".verifyrig/verdicts", ".verifyrig/run"), "")

    def test_trunk_advance_scopes_round_while_feature_rebase_preserves_ladder(self) -> None:
        # Simulate trunk development on main against origin/main
        remote = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\ntelemetry/\n")
        self.commit("ignore local verifyrig state")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")

        # 1. Fail on main at origin/main = sha1
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 1)\n")
        self.commit("trunk fail candidate")
        self.gate("--base", "origin/main")
        item = _finding(status="CONFIRMED", path="src/rate.py", line=2)
        proc = self.record(self.findings_file([item]), "--base", "origin/main")
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        st1 = json.loads(self.vr("status", "--json", "--base", "origin/main").stdout.decode("utf-8"))
        self.assertEqual(st1["failed_rounds"], 1)
        self.assertEqual(len(st1["failed_verdicts"]), 1)
        st1_txt = self.out_text(self.vr("status", "--base", "origin/main"))
        self.assertIn("failed verdict(s):", st1_txt)

        # 2. Advance origin/main to sha2 (same branch name `main` against `origin/main`):
        # old sha1 FAIL must not pollute next push cycle on sha2.
        self.git("push", "-q", "origin", "main")
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 3)\n")
        self.commit("new trunk cycle")
        st2 = json.loads(self.vr("status", "--json", "--base", "origin/main").stdout.decode("utf-8"))
        self.assertEqual(st2["failed_rounds"], 0)
        self.assertEqual(st2["round"], 1)

        # 3. Current v0.8.2 verdict on sha2 verifies with scoped empty earlier_authors,
        # and an authentic legacy v0.8.1 verdict (carrying pre-scope earlier_authors) also stays verifiable.
        legacy_pid = patchid.compute(self.repo, base="origin/main")[0].patch_id
        self.gate("--base", "origin/main")
        p_rec = self.record(self.findings_file([_finding(status="CONFIRMED", path="src/rate.py", line=2)]), "--base", "origin/main")
        self.assertEqual(p_rec.returncode, 1)
        binding2 = patchid.compute(self.repo, base="origin/main")[0]
        self.assertEqual(verdict.verify(self.repo, binding2).problems, [])
        vpath = self.repo / ".verifyrig" / "verdicts" / f"{legacy_pid}.json"
        vdoc = json.loads(vpath.read_text(encoding="utf-8"))
        self.assertEqual(vdoc["earlier_authors"], [])
        vdoc["kit_version"] = "0.8.1"
        vdoc["earlier_authors"] = verdict.earlier_authors(self.repo, "main", legacy_pid, vdoc["created_at"])
        self.assertEqual(len(vdoc["earlier_authors"]), 1)
        vpath.write_text(json.dumps(vdoc, indent=2), encoding="utf-8")
        self.assertEqual(verdict.verify(self.repo, binding2).problems, [])

        # 4. Feature branch against origin/main MUST retain prior FAIL across rebases onto newer origin/main!
        self.git("checkout", "-q", "-b", "feat/work", "origin/main")
        self.write("src/feat.py", b"def f():\n    return 1\n")
        self.commit("feat c1")
        self.gate("--base", "origin/main")
        f_fail = self.record(self.findings_file([_finding(status="CONFIRMED", path="src/feat.py", line=2)], paths=["src/feat.py"]), "--base", "origin/main")
        self.assertEqual(f_fail.returncode, 1, self.out_text(f_fail))
        # Advance origin/main and rebase feat/work
        self.git("checkout", "-q", "main")
        self.write("docs/up.md", b"upstream\n")
        self.commit("upstream commit")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "feat/work")
        self.git("rebase", "-q", "origin/main")
        st_feat = json.loads(self.vr("status", "--json", "--base", "origin/main").stdout.decode("utf-8"))
        self.assertEqual(st_feat["failed_rounds"], 1)
        self.assertEqual(st_feat["round"], 2)

        # 5. Local slash-prefixed branch (feat/foo) must NEVER be misclassified as a remote-tracking ref for foo.
        from verifyrig import ladder

        self.assertFalse(ladder.is_same_branch_remote_base("foo", "feat/foo"))
        self.git("checkout", "-q", "-b", "feat/foo", "main")
        self.write("src/feat_base.py", b"x = 1\n")
        self.commit("feat/foo commit 1")
        self.git("checkout", "-q", "-b", "foo", "feat/foo")
        self.write("src/foo_work.py", b"def foo():\n    return 1\n")
        self.commit("foo commit 1")
        self.assertFalse(ladder.is_same_branch_remote_base("foo", "feat/foo", repo_root=self.repo))
        self.assertTrue(ladder.is_same_branch_remote_base("main", "origin/main", repo_root=self.repo))
        self.gate("--base", "feat/foo")
        foo_fail = self.record(
            self.findings_file([_finding(status="CONFIRMED", path="src/foo_work.py", line=2)], paths=["src/foo_work.py"]),
            "--base",
            "feat/foo",
        )
        self.assertEqual(foo_fail.returncode, 1, self.out_text(foo_fail))
        # Advance local feat/foo and rebase foo -> local slash base still retains prior FAIL in ladder.
        self.git("checkout", "-q", "feat/foo")
        self.write("src/feat_base.py", b"x = 2\n")
        self.commit("feat/foo commit 2")
        self.git("checkout", "-q", "foo")
        self.git("rebase", "-q", "feat/foo")
        st_foo = json.loads(self.vr("status", "--json", "--base", "feat/foo").stdout.decode("utf-8"))
        self.assertEqual(st_foo["failed_rounds"], 1)
        self.assertEqual(st_foo["round"], 2)

        # 6. Feature branch tracking its own remote ref (origin/feat/auth) MUST retain prior FAIL across rebase.
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "feat/auth", "origin/main")
        self.write("src/auth.py", b"def auth():\n    return 1\n")
        self.commit("auth c1")
        self.git("push", "-q", "-u", "origin", "feat/auth")
        self.assertFalse(ladder.is_same_branch_remote_base("feat/auth", "origin/feat/auth", repo_root=self.repo))
        self.write("src/auth.py", b"def auth():\n    return 2\n")
        self.commit("auth c2")
        self.gate("--base", "origin/feat/auth")
        auth_fail = self.record(
            self.findings_file([_finding(status="CONFIRMED", path="src/auth.py", line=2)], paths=["src/auth.py"]),
            "--base",
            "origin/feat/auth",
        )
        self.assertEqual(auth_fail.returncode, 1, self.out_text(auth_fail))
        self.git("checkout", "-q", "main")
        self.write("docs/up2.md", b"upstream2\n")
        self.commit("upstream commit 2")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "feat/auth")
        self.git("rebase", "-q", "origin/main")
        st_auth = json.loads(self.vr("status", "--json", "--base", "origin/feat/auth").stdout.decode("utf-8"))
        self.assertEqual(st_auth["failed_rounds"], 1)
        self.assertEqual(st_auth["round"], 2)
        auth_ea = verdict.earlier_authors(self.repo, "feat/auth", "0" * 40, base_ref="origin/feat/auth", base_sha="a" * 40)
        self.assertEqual(len(auth_ea), 1)

        # 7. PASS verdict on trunk (main vs origin/main) stays valid after origin remote is renamed/removed.
        self.git("checkout", "-q", "main")
        sha_main = self.git("rev-parse", "origin/main")
        self.write("src/clean.py", b"def clean():\n    return 1\n")
        self.commit("clean main change")
        self.gate("--base", "origin/main")
        clean_pid = patchid.compute(self.repo, base="origin/main")[0].patch_id
        pass_rec = self.record(
            self.findings_file([], paths=["src/clean.py"], patch=clean_pid),
            "--base",
            "origin/main",
        )
        self.assertEqual(pass_rec.returncode, 0, self.out_text(pass_rec))
        self.git("remote", "rename", "origin", "upstream")
        self.assertFalse(ladder.is_same_branch_remote_base("main", "nonexistent/main", repo_root=self.repo))
        self.assertFalse(ladder.is_same_branch_remote_base("main", "origin/main", repo_root=None))
        pass_doc = json.loads(
            (self.repo / ".verifyrig" / "verdicts" / f"{clean_pid}.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("full_ref", pass_doc["base"])
        b_renamed = patchid.compute(self.repo, base=sha_main)[0]
        res_renamed = verdict.verify(self.repo, b_renamed)
        self.assertTrue(res_renamed.ok, res_renamed.problems)
        self.assertEqual(res_renamed.problems, [])

        # 8. PASS verdict on trunk against deleted local slash branch (release/main) stays valid via topology.
        self.git("checkout", "-q", "-b", "release/main", "upstream/main")
        rel_sha = self.git("rev-parse", "release/main")
        self.git("checkout", "-q", "main")
        self.write("src/rel.py", b"def rel():\n    return 1\n")
        self.commit("rel fail")
        rel_fail_pid = patchid.compute(self.repo, base="release/main")[0].patch_id
        self.gate("--base", "release/main")
        rel_fail = self.record(
            self.findings_file(
                [_finding(status="CONFIRMED", path="src/rel.py", line=2)],
                paths=["src/rel.py"],
                patch=rel_fail_pid,
            ),
            "--base",
            "release/main",
        )
        self.assertEqual(rel_fail.returncode, 1, self.out_text(rel_fail))
        self.write("src/rel.py", b"def rel():\n    return 2\n")
        self.commit("rel fix")
        rel_pass_pid = patchid.compute(self.repo, base="release/main")[0].patch_id
        self.gate("--base", "release/main")
        rel_pass = self.record(
            self.findings_file([], paths=["src/clean.py", "src/rel.py"], patch=rel_pass_pid),
            "--base",
            "release/main",
        )
        self.assertEqual(rel_pass.returncode, 0, self.out_text(rel_pass))
        rel_doc = json.loads(
            (self.repo / ".verifyrig" / "verdicts" / f"{rel_pass_pid}.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("full_ref", rel_doc["base"])
        self.assertTrue(len(rel_doc["earlier_authors"]) >= 1)
        self.git("branch", "-D", "release/main")
        self.assertFalse(ladder.is_same_branch_remote_base("main", "release/main", repo_root=self.repo))
        b_rel = patchid.compute(self.repo, base=rel_sha)[0]
        res_rel = verdict.verify(self.repo, b_rel)
        self.assertTrue(res_rel.ok, res_rel.problems)
        self.assertEqual(res_rel.problems, [])

    def test_tampered_base_full_ref_and_base_sha_are_rejected(self) -> None:
        remote = self.root / "origin_tamper.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\ntelemetry/\n")
        self.commit("ignore local verifyrig state")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")

        # Record a Round 1 FAIL on main against origin/main.
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 1)\n")
        self.commit("fail commit 1")
        fail_pid = patchid.compute(self.repo, base="origin/main")[0].patch_id
        self.gate("--base", "origin/main")
        r1 = self.record(
            self.findings_file([_finding(status="CONFIRMED", path="src/rate.py", line=2)], paths=["src/rate.py"], patch=fail_pid),
            "--base",
            "origin/main",
        )
        self.assertEqual(r1.returncode, 1, self.out_text(r1))

        # F1: Injecting unknown base.full_ref or spoofing base.ref as origin/main on HEAD~1 must fail closed.
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 2)\n")
        self.commit("commit 2 ahead of origin/main")
        h1_binding = patchid.compute(self.repo, base="HEAD~1")[0]
        self.gate("--base", "HEAD~1")
        r_h1 = self.record(
            self.findings_file([], paths=["src/rate.py"], patch=h1_binding.patch_id),
            "--base",
            "HEAD~1",
        )
        self.assertEqual(r_h1.returncode, 0, self.out_text(r_h1))
        h1_path = self.repo / ".verifyrig" / "verdicts" / f"{h1_binding.patch_id}.json"
        h1_orig = json.loads(h1_path.read_text(encoding="utf-8"))
        self.assertTrue(len(h1_orig["earlier_authors"]) >= 1)

        h1_tampered = json.loads(json.dumps(h1_orig))
        h1_tampered["base"]["full_ref"] = "refs/remotes/origin/main"
        h1_tampered["earlier_authors"] = []
        h1_tampered["verdict"] = "PASS"
        h1_tampered["verdict_reasons"] = []
        h1_path.write_text(json.dumps(h1_tampered, indent=2), encoding="utf-8")
        res_h1 = verdict.verify(self.repo, h1_binding)
        self.assertFalse(res_h1.ok)
        self.assertIn("full_ref", " ".join(res_h1.problems))

        h1_spoofed = json.loads(json.dumps(h1_orig))
        h1_spoofed["base"]["ref"] = "origin/main"
        h1_spoofed["earlier_authors"] = []
        h1_spoofed["verdict"] = "PASS"
        h1_spoofed["verdict_reasons"] = []
        h1_path.write_text(json.dumps(h1_spoofed, indent=2), encoding="utf-8")
        res_spoof = verdict.verify(self.repo, h1_binding)
        self.assertFalse(res_spoof.ok)
        self.assertIn("earlier_authors", " ".join(res_spoof.problems))
        h1_path.unlink()  # remove tampered F1 verdict so subsequent F2/staged checks see clean Round 1 FAIL history

        # F2: Tamper base.sha to zeros to drop prior FAIL in same push cycle against origin/main.
        om_binding = patchid.compute(self.repo, base="origin/main")[0]
        self.gate("--base", "origin/main")
        r_om = self.record(
            self.findings_file([], paths=["src/rate.py"], patch=om_binding.patch_id),
            "--base",
            "origin/main",
        )
        self.assertEqual(r_om.returncode, 0, self.out_text(r_om))
        om_path = self.repo / ".verifyrig" / "verdicts" / f"{om_binding.patch_id}.json"
        om_doc = json.loads(om_path.read_text(encoding="utf-8"))
        self.assertTrue(len(om_doc["earlier_authors"]) >= 1)
        om_doc["base"]["sha"] = "0" * 40
        om_doc["earlier_authors"] = []
        om_doc["verdict"] = "PASS"
        om_doc["verdict_reasons"] = []
        om_path.write_text(json.dumps(om_doc, indent=2), encoding="utf-8")
        res_om = verdict.verify(self.repo, om_binding)
        self.assertFalse(res_om.ok)
        self.assertIn("earlier_authors", " ".join(res_om.problems))
        om_path.unlink()

        # F1 (re-audit): Forged nonexistent remote ref (refs/remotes/ghost/main) must fail closed.
        ghost_doc = json.loads(json.dumps(h1_orig))
        ghost_doc["base"]["ref"] = "refs/remotes/ghost/main"
        ghost_doc["earlier_authors"] = []
        ghost_doc["verdict"] = "PASS"
        ghost_doc["verdict_reasons"] = []
        h1_path.write_text(json.dumps(ghost_doc, indent=2), encoding="utf-8")
        res_ghost = verdict.verify(self.repo, h1_binding)
        self.assertFalse(res_ghost.ok)
        self.assertIn("earlier_authors", " ".join(res_ghost.problems))
        h1_path.unlink()

        # F2 (re-audit): Staged verdict must reject remote base scoping and require base.ref == 'HEAD'.
        self.write("src/rate.py", b"def rate(x):\n    return round(x, 3)\n")
        self.git("add", "src/rate.py")
        st_binding = patchid.compute(self.repo, staged=True)[0]
        self.gate("--staged")
        r_st = self.record(
            self.findings_file([], paths=["src/rate.py"], patch=st_binding.patch_id),
            "--staged",
        )
        self.assertEqual(r_st.returncode, 0, self.out_text(r_st))
        st_path = self.repo / ".verifyrig" / "verdicts" / f"{st_binding.patch_id}.json"
        st_doc = json.loads(st_path.read_text(encoding="utf-8"))
        self.assertTrue(len(st_doc["earlier_authors"]) >= 1)
        st_doc["base"]["ref"] = "origin/main"
        st_doc["earlier_authors"] = []
        st_doc["verdict"] = "PASS"
        st_doc["verdict_reasons"] = []
        st_path.write_text(json.dumps(st_doc, indent=2), encoding="utf-8")
        res_st = verdict.verify(self.repo, st_binding)
        self.assertFalse(res_st.ok)
        self.assertIn("staged verdict must use base.ref 'HEAD'", " ".join(res_st.problems))
        self.assertIn("earlier_authors", " ".join(res_st.problems))

    def test_valid_git_ref_spellings_and_unpushed_trunk_fail_retention_r11(self) -> None:
        from verifyrig import ladder

        remote = self.root / "origin_r11.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\ntelemetry/\n")
        self.commit("ignore local verifyrig state")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("tag", "v1")
        c0_sha = self.git("rev-parse", "origin/main")

        # F7: Both short and full remote HEAD symref resolve consistently.
        self.assertTrue(ladder.is_same_branch_remote_base("main", "origin/HEAD", repo_root=self.repo))
        self.assertTrue(ladder.is_same_branch_remote_base("main", "refs/remotes/origin/HEAD", repo_root=self.repo))

        # F1: All 6 valid git ref spellings record and verify cleanly without false rejection.
        self.write("src/r11.py", b"def r11():\n    return 1\n")
        self.commit("r11 c1")
        for ref in ("origin/HEAD", "refs/remotes/origin/HEAD", "remotes/origin/main", "origin", "tags/v1"):
            b = patchid.compute(self.repo, base=ref)[0]
            self.gate("--base", ref)
            rec = self.record(self.findings_file([], paths=["src/r11.py"], patch=b.patch_id), "--base", ref)
            self.assertEqual(rec.returncode, 0, f"ref={ref}: {self.out_text(rec)}")
            res = verdict.verify(self.repo, b)
            self.assertTrue(res.ok, f"ref={ref}: {res.problems}")
            self.assertEqual(res.problems, [])
            (self.repo / ".verifyrig" / "verdicts" / f"{b.patch_id}.json").unlink()

        self.git("checkout", "-q", "-b", "feat/heads-ref")
        self.write("src/r11_feat.py", b"def feat():\n    return 1\n")
        self.commit("feat on main")
        b_heads = patchid.compute(self.repo, base="heads/main")[0]
        self.gate("--base", "heads/main")
        rec_heads = self.record(self.findings_file([], paths=["src/r11_feat.py"], patch=b_heads.patch_id), "--base", "heads/main")
        self.assertEqual(rec_heads.returncode, 0, self.out_text(rec_heads))
        res_heads = verdict.verify(self.repo, b_heads)
        self.assertTrue(res_heads.ok, res_heads.problems)
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "feat/heads-ref")

        # F3: Unpushed C0 -> C1 -> C2 on main must retain FAIL rounds recorded at C1 (both range and --staged).
        self.git("push", "-q", "origin", "main")
        c0_b = self.git("rev-parse", "origin/main")
        self.write("src/f3.py", b"def f3():\n    return 1\n")
        self.commit("f3 c1")
        # Record a --staged FAIL on top of C1 (prior base == C1, unpushed descendant of C0).
        self.write("src/f3.py", b"def f3():\n    return 2\n")
        self.git("add", "src/f3.py")
        b_st = patchid.compute(self.repo, staged=True)[0]
        self.gate("--staged")
        fail_st = self.record(
            self.findings_file([_finding(status="CONFIRMED", path="src/f3.py", line=2)], paths=["src/f3.py"], patch=b_st.patch_id),
            "--staged",
        )
        self.assertEqual(fail_st.returncode, 1, self.out_text(fail_st))
        self.commit("f3 c2")
        b_c2 = patchid.compute(self.repo, base="origin/main")[0]
        self.assertEqual(b_c2.base_sha, c0_b)
        ea_unpushed = verdict.earlier_authors(
            self.repo, "main", b_c2.patch_id, base_ref="origin/main", base_sha=c0_b, scope="range"
        )
        self.assertEqual(len(ea_unpushed), 1, "staged FAIL on unpushed C1 must be retained when verifying C0..C2")
        self.assertEqual(
            ladder.failed_rounds_before(self.repo, "main", b_c2.patch_id, base_ref="origin/main", base_sha=c0_b, scope="range"),
            1,
        )

        # Once C2 is pushed to origin/main, C1 is now strictly behind origin/main -> fresh C3 starts at 0 failed rounds.
        self.git("push", "-q", "origin", "main")
        c2_sha = self.git("rev-parse", "origin/main")
        self.write("src/f3.py", b"def f3():\n    return 3\n")
        self.commit("f3 c3")
        b_c3 = patchid.compute(self.repo, base="origin/main")[0]
        self.assertEqual(b_c3.base_sha, c2_sha)
        self.assertEqual(
            verdict.earlier_authors(self.repo, "main", b_c3.patch_id, base_ref="origin/main", base_sha=c2_sha, scope="range"),
            [],
        )
        self.assertEqual(
            ladder.failed_rounds_before(self.repo, "main", b_c3.patch_id, base_ref="origin/main", base_sha=c2_sha, scope="range"),
            0,
        )
        self.assertNotEqual(c0_sha, c2_sha)

    def test_trunk_amended_fail_cleared_by_pushed_pass_f3(self) -> None:
        from verifyrig import ladder

        remote = self.root / "origin_f3_amend.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\ntelemetry/\n")
        self.commit("ignore local verifyrig state")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")

        # Repeat 3 cycles of: commit bad -> FAIL -> amend good -> PASS -> push -> new commit.
        # Pruning pushed PASS must NEVER resurrect amended FAILs or lock main into STOP.
        for cycle in range(1, 4):
            self.write("src/amend.py", f"def v():\n    return -{cycle}\n".encode("utf-8"))
            self.commit(f"cycle {cycle} bad")
            b_bad = patchid.compute(self.repo, base="origin/main")[0]
            self.gate("--base", "origin/main")
            r_fail = self.record(
                self.findings_file([_finding(status="CONFIRMED", path="src/amend.py", line=2)], paths=["src/amend.py"], patch=b_bad.patch_id),
                "--base",
                "origin/main",
            )
            self.assertEqual(r_fail.returncode, 1, self.out_text(r_fail))

            self.write("src/amend.py", f"def v():\n    return {cycle}\n".encode("utf-8"))
            self.git("add", "src/amend.py")
            self.git("commit", "-q", "--amend", "-m", f"cycle {cycle} good")
            b_good = patchid.compute(self.repo, base="origin/main")[0]
            self.gate("--base", "origin/main")
            r_pass = self.record(
                self.findings_file([], paths=["src/amend.py"], patch=b_good.patch_id),
                "--base",
                "origin/main",
            )
            self.assertEqual(r_pass.returncode, 0, self.out_text(r_pass))
            self.git("push", "-q", "origin", "main")

        # Brand-new commit on top of the pushed amended-and-passed cycles must start clean at round 1.
        self.write("src/amend.py", b"def v():\n    return 99\n")
        self.commit("fresh commit after 3 amended cycles")
        b_next = patchid.compute(self.repo, base="origin/main")[0]
        self.assertEqual(
            ladder.failed_rounds_before(self.repo, "main", b_next.patch_id, base_ref="origin/main", base_sha=b_next.base_sha, scope="range"),
            0,
        )
        self.assertEqual(
            verdict.earlier_authors(self.repo, "main", b_next.patch_id, base_ref="origin/main", base_sha=b_next.base_sha, scope="range"),
            [],
        )

    def test_pushed_trunk_preserves_unpushed_base_verdict_r3_f2(self) -> None:
        remote = self.root / "origin_r3_f2.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", b"run/\nverdicts/\ntelemetry/\n")
        self.commit("ignore local verifyrig state")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")

        # C1 fails against origin/main (C0).
        self.write("src/f2.py", b"def f2():\n    return 1\n")
        c1_sha = self.commit("f2 c1 fail")
        b_c1 = patchid.compute(self.repo, base="origin/main")[0]
        self.gate("--base", "origin/main")
        r_fail = self.record(
            self.findings_file([_finding(status="CONFIRMED", path="src/f2.py", line=2)], paths=["src/f2.py"], patch=b_c1.patch_id),
            "--base",
            "origin/main",
        )
        self.assertEqual(r_fail.returncode, 1, self.out_text(r_fail))

        # C2 passes against --base HEAD~1 (base_sha == C1) while origin/main is still C0.
        self.write("src/f2.py", b"def f2():\n    return 2\n")
        self.commit("f2 c2 pass")
        b_c2 = patchid.compute(self.repo, base="HEAD~1")[0]
        self.assertEqual(b_c2.base_sha, c1_sha)
        self.gate("--base", "HEAD~1")
        r_pass = self.record(
            self.findings_file([], paths=["src/f2.py"], patch=b_c2.patch_id),
            "--base",
            "HEAD~1",
        )
        self.assertEqual(r_pass.returncode, 0, self.out_text(r_pass))
        res_before = verdict.verify(self.repo, patchid.compute(self.repo, base=c1_sha)[0])
        self.assertTrue(res_before.ok, res_before.problems)
        self.assertEqual(res_before.problems, [])

        # Pushing C2 to origin/main flips any_remote_covers_base(main, C1) to True;
        # the already-verified PASS verdict must stay valid.
        self.git("push", "-q", "origin", "main")
        res_after = verdict.verify(self.repo, patchid.compute(self.repo, base=c1_sha)[0])
        self.assertTrue(res_after.ok, res_after.problems)
        self.assertEqual(res_after.problems, [])

    def test_ladder_remote_base_rejects_nonexistent_and_local_symref_r4_f4(self) -> None:
        from verifyrig import ladder

        self.git("checkout", "-q", "main")
        main_sha = self.git("rev-parse", "HEAD")

        # Nonexistent refs/remotes/* must fail closed when repo_root is provided.
        self.assertFalse(ladder.is_same_branch_remote_base("main", "refs/remotes/ghost/main", repo_root=self.repo))
        self.assertFalse(ladder.is_same_branch_remote_base("main", "ghost/main", repo_root=self.repo))

        # Local-branch-targeting symref under refs/remotes/ must be rejected by both helpers.
        self.git("branch", "feat", main_sha)
        self.git("symbolic-ref", "refs/remotes/origin/main", "refs/heads/feat")
        self.assertFalse(ladder.is_same_branch_remote_base("main", "refs/remotes/origin/main", repo_root=self.repo))
        self.assertFalse(ladder.is_same_branch_remote_base("main", "origin/main", repo_root=self.repo))
        self.assertFalse(ladder.any_remote_covers_base(self.repo, "main", main_sha))

        # repo_root=None retains pure syntax check while rejecting empty remote names.
        self.assertTrue(ladder.is_same_branch_remote_base("main", "refs/remotes/origin/main", repo_root=None))
        self.assertFalse(ladder.is_same_branch_remote_base("main", "refs/remotes//main", repo_root=None))


if __name__ == "__main__":
    unittest.main()
