#!/usr/bin/env python3
"""Verdict integrity fixes from the v0.5 final review (design v0.5 §9 D11-D15).

Threat model: the author agent is honest but careless and may follow a printed remedy or a
shortcut. None of these paths may produce PASS for code no verifier reviewed. A deliberately
malicious local user with full repository access is out of scope (the run/ records are
tamper-evidence, not signatures).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_hooks import HookRepoCase  # noqa: E402
from test_runner import RunnerRepoCase  # noqa: E402
from test_verdict import GATES_SHA, RepoCase, _citer, _doc, _finding  # noqa: E402

from verifystack import patchid, verdict  # noqa: E402


# --------------------------------------------------------------------------- D11 pre-push base


class PrePushBaseCannotNarrowTests(HookRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.ok(self.vs("hooks", "install", "--pre-push"))

    def three_commits(self) -> None:
        for i in range(3):
            self.write("src/app.py", f"x = {10 + i}\n".encode("utf-8"))
            self.commit(f"change {i}")

    def test_base_env_narrowing_to_the_last_commit_is_refused(self) -> None:
        before = self.remote_sha("main")
        self.three_commits()
        narrow = dict(self.env, VERIFYSTACK_BASE="HEAD~1")
        self.record_pass(base="HEAD~1")  # a PASS that covers only the last of the three commits
        proc = self.push("main", env=narrow)
        out = self.text(proc)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("narrows the pushed range", out)
        self.assertNotIn("export VERIFYSTACK_BASE", out)  # no remedy that narrows again
        self.assertNotIn("--base <base-ref>", out)
        self.assertEqual(self.remote_sha("main"), before)

        proc = self.push("main")  # the remote SHA decides: the last-commit PASS does not cover the push
        self.assertNotEqual(proc.returncode, 0, self.text(proc))
        self.assertIn("no valid PASS verdict", self.text(proc))
        self.assertEqual(self.remote_sha("main"), before)

        self.record_pass()  # covers all three
        self.assertNotEqual(self.push("main", env=narrow).returncode, 0)  # the override still narrows
        self.ok(self.push("main"))
        self.assertEqual(self.remote_sha("main"), self.git("rev-parse", "HEAD"))

    def test_narrowing_is_a_config_error_exit_3(self) -> None:
        self.three_commits()
        remote = self.remote_sha("main")
        for kwargs in ({"base": "HEAD~1"}, {"base": "HEAD"}):
            with self.assertRaises(patchid.BaseNarrowsPushError) as ctx:
                patchid.compute(self.repo, push_remote_sha=remote, **kwargs)
            self.assertEqual(ctx.exception.exit_code, 3)
        # an unrelated side branch is not a superset either
        self.git("branch", "side", "HEAD~2")
        with self.assertRaises(patchid.BaseNarrowsPushError):
            patchid.compute(self.repo, base="side", push_remote_sha=remote)

    def test_gates_json_base_is_overridden_the_same_way(self) -> None:
        self.three_commits()
        remote = self.remote_sha("main")
        self.write_gates(verdict={"base": "HEAD~1"})
        self.commit("narrow base in gates.json")
        with self.assertRaises(patchid.BaseNarrowsPushError):
            patchid.compute(self.repo, push_remote_sha=remote)

    def test_an_explicit_base_may_widen_the_range(self) -> None:
        root = self.git("rev-parse", "HEAD")
        self.write("src/app.py", b"x = 2\n")
        self.commit("one")
        self.record_pass()
        self.ok(self.push("main"))
        self.write("src/app.py", b"x = 3\n")
        self.commit("two")
        wide = dict(self.env, VERIFYSTACK_BASE=root)
        self.record_pass(base=root, env=wide)  # covers the pushed commit and the new one
        proc = self.push("main", env=wide)
        self.assertEqual(proc.returncode, 0, self.text(proc))
        binding, _ = patchid.compute(self.repo, push_remote_sha=self.remote_sha("main"))
        self.assertEqual(binding.base_ref, self.remote_sha("main"))  # no override: the remote SHA

    def test_a_new_ref_keeps_the_existing_resolution(self) -> None:
        self.git("checkout", "-q", "-b", "fresh")
        self.write("src/fresh.py", b"y = 1\n")
        self.commit("fresh work")
        binding, _ = patchid.compute(self.repo, push_remote_sha="0" * 40)
        self.assertEqual(binding.base_sha, self.remote_sha("main"))  # origin/HEAD, as before


# --------------------------------------------------------------------------- D12 runner attestation


def _forge_attested(doc: Dict[str, Any]) -> None:
    """What a careless agent would hand-write: attested_by vs with a plausible runner record."""
    doc["verifier"].update(attested_by="vs", context="fresh", isolation="worktree")
    doc["runner"] = {"exit": 0, "status": "ok", "outcome": "ok"}
    doc["warnings"] = [w for w in doc["warnings"] if "attested_by self" not in w]


class ForgedVerdictTests(RepoCase):
    def test_hand_written_attested_verdict_is_inconclusive(self) -> None:
        patch = self.pass_verdict()
        path = self.repo / ".verifystack" / "verdicts" / f"{patch}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        _forge_attested(doc)
        path.write_text(json.dumps(doc), encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))

        # with a made-up digest too: there is no run/ record behind it
        doc["runner"]["attestation_sha256"] = "0" * 64
        doc["verdict"], doc["verdict_reasons"], doc["warnings"] = "PASS", [], []
        path.write_text(json.dumps(doc), encoding="utf-8")
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("runner attestation", self.out_text(chk))

    def test_attested_by_vs_needs_an_attestation_digest(self) -> None:
        doc = _doc(verifier=dict(_doc()["verifier"], attested_by="vs", context="fresh"),
                   runner={"exit": 0, "status": "ok", "outcome": "ok"})
        out = verdict.compute(doc, GATES_SHA, _citer)
        self.assertEqual(out.verdict, "INCONCLUSIVE")
        self.assertTrue(any("attestation" in r for r in out.reasons), out.reasons)


class RunnerAttestationTests(RunnerRepoCase):
    def attested(self) -> Dict[str, Any]:
        self.configure("ok")
        self.gate()
        proc = self.runner()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        return self.verdict_doc()

    def test_runner_writes_a_record_bound_into_the_verdict(self) -> None:
        doc = self.attested()
        rdir = self.repo / ".verifystack" / "run" / doc["patch_id"]
        raw = (rdir / "runner.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), doc["runner"]["attestation_sha256"])
        rec = json.loads(raw.decode("utf-8"))
        self.assertEqual(rec["schema"], "verifystack/runner-attestation@1")
        self.assertEqual(rec["patch_id"], doc["patch_id"])
        self.assertEqual(rec["findings_sha256"], doc["findings_document"]["sha256"])
        self.assertEqual(rec["stdout_sha256"], hashlib.sha256((rdir / "runner.stdout").read_bytes()).hexdigest())
        self.assertEqual(rec["model_family"], "fam-v")
        self.assertEqual(self.check().returncode, 0)

    def test_runner_attestation_records_sanitized_env_without_secrets(self) -> None:
        self.env["AWS_SECRET_ACCESS_KEY"] = "secret-aws-val"
        self.env["GH_TOKEN"] = "secret-gh-val"
        doc = self.attested()
        raw = (self.repo / ".verifystack" / "run" / doc["patch_id"] / "runner.json").read_text(encoding="utf-8")
        rec = json.loads(raw)
        self.assertIs(rec["env_sanitized"], True)
        self.assertIsInstance(rec["env_keys_passed"], list)
        self.assertIn("VERIFYSTACK_RUNNER", rec["env_keys_passed"])
        for secret in ("AWS_SECRET_ACCESS_KEY", "GH_TOKEN", "secret-aws-val", "secret-gh-val"):
            self.assertNotIn(secret, raw)
            self.assertNotIn(secret, rec["env_keys_passed"])
        self.assertEqual(self.check().returncode, 0)

    def test_the_runner_records_the_launched_effort_and_an_edited_one_is_caught(self) -> None:
        doc = self.attested()
        launched = {"light": "low", "standard": "medium", "high": "high"}[doc["required_tier"]]
        self.assertEqual(doc["verifier"]["effort"], launched)  # from the profile tier, never from the verifier
        att = self.repo / ".verifystack" / "run" / doc["patch_id"] / "runner.json"
        self.assertEqual(json.loads(att.read_text(encoding="utf-8"))["effort"], launched)
        path = self.repo / ".verifystack" / "verdicts" / f"{doc['patch_id']}.json"
        for key, value in (("effort", "max"), ("model", "opus")):
            with self.subTest(key):
                forged = json.loads(json.dumps(doc))
                forged["verifier"][key] = value  # a stronger verifier than the one vs launched
                path.write_text(json.dumps(forged), encoding="utf-8")
                chk = self.check()
                self.assertEqual(chk.returncode, 2, self.out_text(chk))
                self.assertIn(f"{key} differs from the verdict's verifier record", self.out_text(chk))
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.check().returncode, 0)

    def test_effort_and_model_are_recorded_only_when_the_argv_passes_them(self) -> None:
        for extra, model, effort in ((None, None, None), (["--model={model}"], "sonnet", None)):
            with self.subTest(extra=extra):
                self.configure("ok", tiers=False, extra_argv=extra)  # argv without {effort} (and without {model})
                self.gate()
                proc = self.runner()
                self.assertEqual(proc.returncode, 2, self.out_text(proc))
                doc = self.verdict_doc()
                rec = json.loads((self.repo / ".verifystack" / "run" / doc["patch_id"] / "runner.json").read_text("utf-8"))
                self.assertIsNone(doc["verifier"]["effort"])  # the profile tier names one; vs never passed it
                self.assertIsNone(rec["effort"])
                self.assertEqual(rec["model"], model)
                text = " ".join(doc["verdict_reasons"])
                self.assertIn("was not passed" if model is None else "verifier effort is missing", text)
                self.assertIn("runner argv", text)
                self.assertEqual(self.check().returncode, 2)

    def test_missing_or_edited_record_is_inconclusive(self) -> None:
        doc = self.attested()
        att = self.repo / ".verifystack" / "run" / doc["patch_id"] / "runner.json"
        raw = att.read_bytes()
        att.write_bytes(raw.replace(b'"outcome": "ok"', b'"outcome": "ok" '))
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("runner.json", self.out_text(chk))
        att.unlink()
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("runner.json", self.out_text(chk))
        att.write_bytes(raw)
        self.assertEqual(self.check().returncode, 0)

    def test_record_must_match_the_findings_and_stdout(self) -> None:
        doc = self.attested()
        rdir = self.repo / ".verifystack" / "run" / doc["patch_id"]
        (rdir / "runner.stdout").unlink()
        chk = self.check()
        self.assertEqual(chk.returncode, 2, self.out_text(chk))
        self.assertIn("runner.stdout", self.out_text(chk))

    def test_committed_storage_commits_and_checks_the_record(self) -> None:
        self.write(".verifystack/.gitignore", b"run/\n")
        self.configure("ok", storage="committed")
        self.gate()
        proc = self.runner()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        patch = self.patch_id()
        vrel = f".verifystack/verdicts/{patch}.json"
        rrel = f".verifystack/verdicts/{patch}.runner.json"
        self.assertTrue((self.repo / rrel).is_file())
        proc = self.vs("ci", "--base", "main")  # the record exists but is not committed
        self.assertNotEqual(proc.returncode, 0, self.out_text(proc))
        self.git("add", vrel, rrel)
        self.git("commit", "-q", "-m", "verdict")  # both excluded from the patch-id
        self.assertEqual(self.patch_id(), patch)
        out = self.vs("ci", "--base", "main")
        self.assertEqual(out.returncode, 0, self.out_text(out))

        # a fresh clone (like CI) has no run/: the committed record carries the chain
        clone = self.root / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], env=self.env, check=True)
        subprocess.run(["git", "checkout", "-q", "feature"], cwd=str(clone), env=self.env, check=True)
        subprocess.run(["git", "branch", "-q", "main", "origin/main"], cwd=str(clone), env=self.env, check=True)
        proc = self.vs_in(clone, "ci", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))

        # a committed verdict claiming attested_by vs with its record edited or removed is INCONCLUSIVE
        rec_path = clone / rrel
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        rec["outcome"] = "ok "
        rec_path.write_text(json.dumps(rec), encoding="utf-8")
        subprocess.run(["git", "commit", "-qam", "edit record"], cwd=str(clone), env=self.env, check=True)
        proc = self.vs_in(clone, "ci", "--base", "main")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        subprocess.run(["git", "rm", "-q", rrel], cwd=str(clone), env=self.env, check=True)
        subprocess.run(["git", "commit", "-qm", "drop record"], cwd=str(clone), env=self.env, check=True)
        proc = self.vs_in(clone, "ci", "--base", "main")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("runner attestation", self.out_text(proc))

    def vs_in(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        from test_verdict import VS

        return subprocess.run([sys.executable, str(VS), *args], cwd=str(cwd), env=self.env, capture_output=True)


# --------------------------------------------------------------------------- D13 CONFIRMED needs repro


class ConfirmedNeedsReproTests(unittest.TestCase):
    def test_confirmed_without_repro_is_inconclusive_not_fail(self) -> None:
        item = _finding(status="CONFIRMED")
        item.pop("repro")
        final, why = verdict.classify(item, _citer, False)
        self.assertEqual(final, "INCONCLUSIVE")
        self.assertIn("repro", why)
        out = verdict.compute(_doc(findings=[item]), GATES_SHA, _citer)
        self.assertEqual(out.verdict, "INCONCLUSIVE", out.reasons)

    def test_repro_with_an_empty_excerpt_is_inconclusive(self) -> None:
        item = _finding(status="CONFIRMED", repro={"command": "python -c 'x'", "exit": 1, "output_excerpt": "  "})
        self.assertEqual(verdict.classify(item, _citer, False)[0], "INCONCLUSIVE")

    def test_confirmed_with_repro_is_fail_and_plausible_needs_none(self) -> None:
        self.assertEqual(verdict.classify(_finding(status="CONFIRMED"), _citer, False)[0], "CONFIRMED")
        plain = _finding()
        plain.pop("repro")
        self.assertEqual(verdict.classify(plain, _citer, False)[0], "PLAUSIBLE")

    def test_schema_states_the_requirement(self) -> None:
        schema = json.loads((TESTS.parent / "schemas" / "findings.schema.json").read_text(encoding="utf-8"))
        repro = schema["properties"]["findings"]["items"]["properties"]["repro"]
        self.assertIn("CONFIRMED", repro["description"])
        self.assertEqual(repro["required"], ["command", "exit", "output_excerpt"])


# --------------------------------------------------------------------------- D14 snapshot, D15 family


class AuthorTreeSnapshotTests(RunnerRepoCase):
    def tampered(self, mode: str) -> None:
        self.configure(mode, extra_argv=[str(self.repo)])
        self.gate()
        proc = self.runner()
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertEqual(self.verdict_doc()["runner"]["status"], "author-tree-changed")

    def test_runner_writing_vs_evidence_in_the_author_tree_is_inconclusive(self) -> None:
        self.tampered("tamper-evidence")  # run/<patch-id>/layer1.json is git-ignored

    def test_runner_planting_a_verdict_file_is_inconclusive(self) -> None:
        self.tampered("tamper-verdicts")

    def test_runner_moving_a_local_branch_is_inconclusive(self) -> None:
        self.tampered("tamper-ref")

    def test_runner_switching_off_the_hooks_is_inconclusive(self) -> None:
        self.tampered("tamper-hookspath")

    def test_other_ignored_files_are_outside_the_snapshot(self) -> None:
        # Documented boundary (D14): build outputs are in no commit, and covering them would let an
        # IDE or dev server void every review.
        self.write(".gitignore", b"build/\n")
        self.commit("ignore build")
        self.configure("tamper-ignored", extra_argv=[str(self.repo)])
        self.gate()
        proc = self.runner()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))


class CrossFamilyAttestedTests(RunnerRepoCase):
    def install_cross_family_profile(self) -> None:
        text = (TESTS.parent / "profiles" / "claude-code.yaml").read_text(encoding="utf-8")
        self.write(".verifystack/profile.yaml", text.replace("cross_family: false", "cross_family: true").encode())

    def run_cross_family(self, family: Any) -> subprocess.CompletedProcess:
        self.install_cross_family_profile()
        self.configure("ok", model_family=family)
        self.gate()
        return self.vs("review", "--runner", "--author-tool", "author", "--author-model", "m",
                       "--author-tier", "standard", "--author-family", "fam-a", "--base", "main")

    def test_undeclared_runner_family_is_inconclusive(self) -> None:
        proc = self.run_cross_family(None)  # the fake verifier self-reports family "self" != "fam-a"
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        doc = self.verdict_doc()
        self.assertIsNone(doc["runner"]["model_family"])
        self.assertTrue(any("not declared by the runner config" in r for r in doc["verdict_reasons"]),
                        doc["verdict_reasons"])

    def test_declared_runner_family_is_used(self) -> None:
        proc = self.run_cross_family("fam-v")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual(self.verdict_doc()["runner"]["model_family"], "fam-v")

    def test_shipped_adapters_declare_a_family(self) -> None:
        for path in sorted((TESTS.parent / "adapters").glob("*/runner.json")):
            with self.subTest(path.parent.name):
                cfg = json.loads(path.read_text(encoding="utf-8"))
                self.assertTrue(cfg.get("model_family"), path)


if __name__ == "__main__":
    unittest.main()
