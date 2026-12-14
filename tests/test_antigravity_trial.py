#!/usr/bin/env python3
"""The Antigravity trial repo builder and runner plumbing, with a fake `agy` on PATH.

No Antigravity CLI is ever called: the fake only records its argv and answers with an
envelope shaped like the vendor docs describe (not recorded output; pending an owner run).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_verdict import CATS, KIT_ROOT  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "adapters" / "antigravity"))
import trial_repo  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))
from verifyrig import profiles, runner  # noqa: E402

FAKE_AGY_TEMPLATE = r'''#!%(py)s
import json, os, re, subprocess, sys

args = sys.argv[1:]
Path = __import__("pathlib").Path
Path(%(log)s).write_text(json.dumps(args), encoding="utf-8")
prompt = args[args.index("-p") + 1]
schema = json.loads(Path(args[args.index("--json-schema") + 1]).read_text("utf-8"))
assert "$schema" not in schema and "$id" not in schema

def walk(node):  # the Gemini function-declaration dialect: a type on every node, no unsupported keywords
    assert isinstance(node.get("type"), str), node
    assert not {"const", "additionalProperties", "pattern"} & set(node), node
    for sub in (node.get("properties") or {}).values():
        walk(sub)
    if "items" in node:
        walk(node["items"])

walk(schema)
settings = json.loads(args[args.index("--settings") + 1])
assert all(r.startswith(("command(", "read_file(", "write_file(")) for r in settings["permissions"]["allow"]), settings

def vr(kind):
    argv = re.search(r"`(python3 [^`]*? " + kind + r" [^`]*)`", prompt).group(1).split()
    argv[0] = sys.executable
    return argv

def out(argv):
    return subprocess.run(argv, capture_output=True, check=True).stdout.decode("utf-8")

pid = json.loads(out(vr("patch-id") + ["--json"]))["patch_id"]
diff = out(vr("diff"))
paths = sorted({l[6:] for l in diff.splitlines() if l.startswith(("+++ b/", "--- a/")) and l[6:] != "dev/null"})
doc = {"schema": "verifyrig/findings@1", "patch_id": pid,
       "verifier": {"tool": "self-claimed", "model": "self-claimed", "model_family": "self", "tier": "light"},
       "coverage": {"paths_reviewed": paths, "categories_checked": %(cats)s},
       "findings": [], "summary": "fake review"}
print(json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": json.dumps(doc),
                  "duration_seconds": 1.0, "num_turns": 1, "structured_output": doc}))
'''


def _fake_agy(log: Path) -> str:
    return FAKE_AGY_TEMPLATE % {"py": sys.executable, "cats": repr(CATS), "log": repr(str(log))}


class TrialRepoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, check=True).stdout.decode("utf-8")

    def test_refuses_a_non_empty_directory(self) -> None:
        (self.tmp / "keep.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(SystemExit):
            trial_repo.build(self.tmp, False)

    def test_seeded_defect_is_staged_and_tests_still_pass(self) -> None:
        repo = self.tmp / "seeded"
        trial_repo.build(repo, True)
        self.assertIn("values.sort()", self.git(repo, "diff", "--cached"))
        proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=str(repo), capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)  # the defect is not covered by any test

    def test_a_model_slug_with_an_effort_suffix_gets_no_conflicting_effort(self) -> None:
        for slug, expected in (("gemini-4-neon-medium", {"light": None, "standard": None, "high": None}),
                               ("my-model-slug", {"light": "low", "standard": "medium", "high": "high"})):
            with self.subTest(slug=slug):
                repo = self.tmp / slug
                trial_repo.build(repo, False, model=slug)
                text = (repo / ".verifyrig" / "profile.yaml").read_text(encoding="utf-8")
                profile = profiles.parse(text)
                for tier, effort in expected.items():
                    self.assertEqual(profile.tiers[tier].get("effort"), effort, tier)
                    self.assertEqual(profile.tiers[tier]["model"], slug)
                    launch = runner.reconcile_effort(slug, profile.tiers[tier].get("effort"))
                    self.assertEqual(launch, effort or "medium")  # a suffixed slug carries its own effort

    def test_clean_trial_end_to_end_with_a_fake_agy(self) -> None:
        repo = self.tmp / "clean"
        trial_repo.build(repo, False, model="gemini-4-neon-medium")
        self.assertNotIn("values.sort()", self.git(repo, "diff", "--cached"))
        for rel in (".agents/agents/verifyrig-verifier.md", ".agents/hooks.json", ".agents/skills"):
            self.assertTrue((repo / rel).exists(), rel)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        log = self.tmp / "argv.json"
        fake_agy = _fake_agy(log)
        if os.name == "nt":
            # Windows cmd.exe truncates multi-line {prompt} argv tokens on a .cmd shim; invoke python directly.
            agy = self.tmp / "fake_agy.py"
            agy.write_text(fake_agy, encoding="utf-8")
            gates_path = repo / ".verifyrig" / "gates.json"
            gates_doc = json.loads(gates_path.read_text(encoding="utf-8"))
            gates_doc["verdict"]["runner"]["argv"] = [sys.executable, str(agy), *gates_doc["verdict"]["runner"]["argv"][1:]]
            gates_path.write_text(json.dumps(gates_doc, indent=2) + "\n", encoding="utf-8")
            self.git(repo, "reset", "-q", "HEAD", "--", "calc", "tests")
            self.git(repo, "add", ".verifyrig/gates.json")
            self.git(repo, "commit", "--amend", "--no-edit", "-q")
            self.git(repo, "add", "calc", "tests")
        else:
            agy = bindir / "agy"
            agy.write_text(fake_agy, encoding="utf-8")
            agy.chmod(0o755)
        env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"])
        vr = [sys.executable, str(repo / ".verifyrig" / "scripts" / "vr.py")]

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(vr + list(args), cwd=str(repo), env=env, capture_output=True)

        gate = run("gate", "--full")
        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
        review = run("review", "--runner", "--author-tool", "antigravity", "--author-model", "x", "--author-tier", "standard")
        self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
        self.assertEqual(run("verdict", "check").returncode, 0)
        argv = json.loads(log.read_text("utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-medium")  # a slug the kit default maps (v0.7 §6)
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")  # two files exceed verdict.small: the standard tier
        allow = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
        self.assertIn("command(git)", allow)
        self.assertIn("command(python3)", allow)
        self.assertFalse([r for r in allow if r.startswith("unsandboxed")], allow)
        reads = [r for r in allow if r.startswith("read_file(")]
        self.assertTrue(reads, allow)  # the runner temp dir, outside the agy workspace
        self.assertNotIn("read_file", allow)  # never a bare tool
        self.assertNotIn("write_file", allow)
        writes = [r for r in allow if r.startswith("write_file(")]
        self.assertTrue(writes and all(r.endswith(".verifyrig-probe)") for r in writes), writes)
        self.assertFalse([r for r in reads if str(repo) in r], reads)  # no rule for the author repo
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--mode", argv)
        verdicts = sorted((repo / ".verifyrig" / "verdicts").glob("*.json"))
        doc = json.loads(verdicts[0].read_text("utf-8")) if verdicts else {}
        self.assertEqual(doc.get("verdict"), "PASS", doc)
        self.assertEqual(doc["verifier"]["attested_by"], "vr")
        self.assertEqual(doc["runner"]["outcome"], "ok")
        # the Stop hook runs with .agents/ as its cwd: the relative path in hooks.json must resolve
        hook = json.loads((repo / ".agents" / "hooks.json").read_text("utf-8"))["verifyrig"]["Stop"][0]["command"]
        cmd = hook.replace("python3", sys.executable, 1).split()
        proc = subprocess.run(cmd, cwd=str(repo / ".agents"), input=b"{}", capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PASS", (proc.stdout + proc.stderr).decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
