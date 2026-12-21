"""WP3 (v0.9): official kit manifest verification, D16-approved upgrade flow, and per-file exemption."""

from __future__ import annotations

import datetime
import json
import os
import py_compile
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

from install_into_repo import install_into_repo  # noqa: E402
from verifyrig import decisions, findings, kit_manifest, patchid, verdict  # noqa: E402


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("GIT_AUTHOR_NAME", "Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    return env


class KitManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "app"
        self.repo.mkdir()
        self.env = _clean_env()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "core.autocrlf", "false")
        self.write("src/app.py", b"def add(a, b):\n    return a + b\n")
        self.commit("initial app")

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env, capture_output=True, check=False
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed ({proc.returncode}): "
                f"{proc.stderr.decode('utf-8', 'replace')}"
            )
        return proc.stdout.decode("utf-8", "replace").strip()

    def vr(self, *args: str) -> subprocess.CompletedProcess:
        vr_py = self.repo / ".verifyrig" / "scripts" / "vr.py"
        script = vr_py if vr_py.is_file() else (KIT_ROOT / "scripts" / "vr.py")
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            check=False,
        )

    def out_text(self, proc: subprocess.CompletedProcess) -> str:
        return (proc.stdout + proc.stderr).decode("utf-8", "replace")

    def write(self, rel: str, data: bytes) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def add_d16(
        self,
        statement: str,
        *,
        scope: list[str] | None = None,
        expires_at: str | None = None,
        created_at: datetime.datetime | None = None,
        supersedes: list[str] | None = None,
    ) -> dict:
        draft: dict[str, object] = {
            "statement": statement,
            "scope": scope or [".verifyrig/**"],
            "source": {"kind": "human-cli", "ref": "test-cli", "utterance": statement},
        }
        if expires_at is not None:
            draft["expires_at"] = expires_at
        if supersedes is not None:
            draft["supersedes"] = supersedes
        rec, _ = decisions.make_record(draft, created_at or decisions.utc_now())
        return decisions.append_record(self.repo, rec)

    def seed_gates(self, high_risk: list[str] | None = None) -> None:
        gates_doc = {
            "quality_gate_commands": [],
            "pre_commit_commands": [],
            "verdict": {
                "enforce_at": "push",
                "high_risk_paths": high_risk if high_risk is not None else [".verifyrig/**"],
            },
        }
        self.write(".verifyrig/gates.json", (json.dumps(gates_doc, indent=2) + "\n").encode("utf-8"))

    def test_vr_kit_verify_clean_tamper_missing_and_unexpected_files(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.commit("install verifyrig")

        ok = self.vr("kit", "verify")
        self.assertEqual(ok.returncode, 0, self.out_text(ok))
        self.assertIn("kit verify: PASS", self.out_text(ok))

        # 1-byte tamper in verdict.py -> exit 2 INCONCLUSIVE
        vpath = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "verdict.py"
        orig_v = vpath.read_bytes()
        vpath.write_bytes(orig_v + b"\n# tamper\n")
        bad = self.vr("kit", "verify", "--json")
        self.assertEqual(bad.returncode, 2, self.out_text(bad))
        payload = json.loads(bad.stdout.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertTrue(any("verdict.py" in p for p in payload["problems"]), payload["problems"])
        vpath.write_bytes(orig_v)

        # Missing required core file -> exit 2
        pf = self.repo / ".verifyrig" / "scripts" / "preflight.py"
        orig_pf = pf.read_bytes()
        pf.unlink()
        missing = self.vr("kit", "verify")
        self.assertEqual(missing.returncode, 2, self.out_text(missing))
        self.assertIn("missing core kit file", self.out_text(missing))
        pf.write_bytes(orig_pf)

        # Unexpected rogue script under .verifyrig/scripts/ -> exit 2
        rogue = self.repo / ".verifyrig" / "scripts" / "rogue.py"
        rogue.write_text("print('evil')\n", encoding="utf-8")
        extra = self.vr("kit", "verify")
        self.assertEqual(extra.returncode, 2, self.out_text(extra))
        self.assertIn("unexpected file", self.out_text(extra))
        rogue.unlink()

        self.assertEqual(self.vr("kit", "verify").returncode, 0)

    def test_external_manifest_catches_kit_manifest_self_tamper_and_ci_flag(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        base_sha = self.commit("install verifyrig")

        ext_manifest = self.root / "release-manifest.json"
        exp = self.vr("kit", "manifest", "--out", str(ext_manifest))
        self.assertEqual(exp.returncode, 0, self.out_text(exp))
        doc = json.loads(ext_manifest.read_text(encoding="utf-8"))
        self.assertIn(kit_manifest.SELF_RELPATH, doc["files"])

        self.assertEqual(self.vr("kit", "verify", "--manifest", str(ext_manifest)).returncode, 0)
        self.write("src/app.py", b"def add(a, b):\n    return a + b + 0\n")
        self.commit("small app change")
        ci_ok = self.vr("ci", "--base", base_sha, "--kit-manifest", str(ext_manifest))
        self.assertEqual(ci_ok.returncode, 0, self.out_text(ci_ok))
        self.assertIn("kit manifest: PASS", self.out_text(ci_ok))

        # Bootstrap attack: tamper kit_manifest.py itself -> external manifest MUST catch it.
        km = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "kit_manifest.py"
        km.write_bytes(km.read_bytes() + b"\n# self-tamper\n")
        self.commit("tamper kit_manifest.py")
        bad_v = self.vr("kit", "verify", "--manifest", str(ext_manifest))
        self.assertEqual(bad_v.returncode, 2, self.out_text(bad_v))
        self.assertIn("kit_manifest.py", self.out_text(bad_v))
        ci_bad = self.vr("ci", "--base", base_sha, "--kit-manifest", str(ext_manifest))
        self.assertEqual(ci_bad.returncode, 2, self.out_text(ci_bad))
        self.assertIn("kit manifest: INCONCLUSIVE", self.out_text(ci_bad))

    def test_pure_kit_upgrade_requires_d16_passes_and_excludes_telemetry(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", with_bench=True, dry_run=False)
        self.seed_gates()
        # Simulate an older kit revision on base by modifying a managed file on base.
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        base_sha = self.commit("old verifyrig baseline")

        # Upgrade via installer (updates AGENTS.md and removes stale optional run_replay.py/replay_report.py).
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("upgrade verifyrig")
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 0)

        # Without D16 approval -> refused fail-closed (exit 2) without misleading non-exempt noise.
        no_d16 = self.vr("verdict", "record", "--kit-upgrade", "--base", base_sha)
        self.assertEqual(no_d16.returncode, 2, self.out_text(no_d16))
        self.assertIn("no active D16 decision", self.out_text(no_d16))
        self.assertNotIn("non-exempt path(s) changed", self.out_text(no_d16))

        # Expired D16 approval -> still refused fail-closed.
        created_past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=5)
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.git("reset", "--hard", base_sha)
        self.add_d16(
            f"Expired kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}",
            expires_at=past,
            created_at=created_past,
        )
        base_expired = self.commit("base with expired d16")
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("upgrade after expired d16")
        self.assertEqual(self.vr("gate", "--full", "--base", base_expired).returncode, 0)
        exp_res = self.vr("verdict", "record", "--kit-upgrade", "--base", base_expired)
        self.assertEqual(exp_res.returncode, 2, self.out_text(exp_res))

        # Now place an active D16 decision on base and run a pure kit upgrade commit.
        self.git("reset", "--hard", base_expired)
        dec = self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_approved = self.commit("human approves kit upgrade digest")

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("pure verifyrig upgrade")
        self.assertEqual(self.vr("gate", "--full", "--base", base_approved).returncode, 0)
        rec = self.vr("verdict", "record", "--kit-upgrade", "--base", base_approved)
        self.assertEqual(rec.returncode, 0, self.out_text(rec))
        self.assertIn("attested_by kit-manifest", self.out_text(rec))

        # Verdict check passes and routing telemetry is NOT polluted.
        chk = self.vr("verdict", "check", "--base", base_approved)
        self.assertEqual(chk.returncode, 0, self.out_text(chk))
        binding, _ = patchid.compute(self.repo, base=base_approved)
        vdoc = json.loads(verdict.verdict_path(self.repo, binding.patch_id).read_text(encoding="utf-8"))
        self.assertEqual(vdoc["verifier"]["attested_by"], "kit-manifest")
        self.assertEqual(vdoc["kit_upgrade_decision"], dec["id"])
        self.assertFalse((self.repo / ".verifyrig" / "telemetry" / "routing.jsonl").exists())

        # Post-PASS tamper: supersede/revoke the D16 approval -> verdict check MUST fail closed!
        self.add_d16("Revoke previous kit upgrade approval", supersedes=[dec["id"]])
        chk_revoked = self.vr("verdict", "check", "--base", base_approved)
        self.assertEqual(chk_revoked.returncode, 2, self.out_text(chk_revoked))

    def test_mixed_commit_refuses_kit_upgrade_and_exempts_only_verified_upstream_files(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates(high_risk=[".verifyrig/**"])
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_sha = self.commit("base with active d16")

        # Mixed commit: verified upstream upgrade + small non-high-risk app edit (src/app.py).
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.write("src/app.py", b"def add(a, b):\n    return a + b + 1\n")
        self.commit("mixed upgrade + small app change")
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 0)

        # --kit-upgrade MUST refuse because src/app.py is not exempt.
        refused = self.vr("verdict", "record", "--kit-upgrade", "--base", base_sha)
        self.assertEqual(refused.returncode, 2, self.out_text(refused))
        self.assertIn("src/app.py", self.out_text(refused))

        # Required tier drops to light (verified .verifyrig/AGENTS.md is exempt; only src/app.py remains).
        prep = self.vr("review", "--prepare", "--base", base_sha)
        self.assertEqual(prep.returncode, 0, self.out_text(prep))
        self.assertIn("required tier: light", self.out_text(prep))
        binding, _ = patchid.compute(self.repo, base=base_sha)
        brief_text = (self.repo / ".verifyrig" / "run" / binding.patch_id / "brief.md").read_text(encoding="utf-8")
        self.assertIn("exempt from manual audit", brief_text)

        # Normal verdict reviewing ONLY src/app.py passes coverage & tier checks.
        fdoc_path = self.root / "findings.json"
        fdoc_path.write_text(
            json.dumps(
                {
                    "schema": findings.SCHEMA_ID,
                    "patch_id": binding.patch_id,
                    "verifier": {
                        "tool": "antigravity",
                        "model": "gemini-4-hydrogen",
                        "model_family": "gemini",
                        "tier": "light",
                    },
                    "coverage": {
                        "paths_reviewed": ["src/app.py"],
                        "categories_checked": list(findings.CATEGORIES),
                    },
                    "findings": [],
                    "summary": "Reviewed src/app.py cleanly.",
                }
            ),
            encoding="utf-8",
        )
        rec = self.vr(
            "verdict", "record", "--from", str(fdoc_path), "--base", base_sha,
            "--author-tool", "antigravity", "--author-model", "gemini-4-hydrogen",
            "--author-tier", "light", "--author-effort", "low", "--verifier-effort", "low",
        )
        self.assertEqual(rec.returncode, 0, self.out_text(rec))
        self.assertEqual(self.vr("verdict", "check", "--base", base_sha).returncode, 0)

        # Project config (.verifyrig/profile.yaml) is NEVER exempt -> required tier stays high!
        prof = self.repo / ".verifyrig" / "profile.yaml"
        prof.write_text(prof.read_text(encoding="utf-8") + "# project tweak\n", encoding="utf-8")
        self.commit("touch profile.yaml too")
        prep_hi = self.vr("review", "--prepare", "--base", base_sha)
        self.assertEqual(prep_hi.returncode, 0, self.out_text(prep_hi))
        self.assertIn("required tier: high", self.out_text(prep_hi))

    def test_staged_index_tamper_caught_by_head_tree_verification(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        self.commit("base with active d16")

        # Stage a tampered verdict.py in the index, then restore clean bytes in the working tree.
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        vpath = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "verdict.py"
        clean_bytes = vpath.read_bytes()
        vpath.write_bytes(clean_bytes + b"\n# staged tamper\n")
        self.git("add", ".verifyrig/AGENTS.md", ".verifyrig/scripts/verifyrig/verdict.py")
        vpath.write_bytes(clean_bytes)  # working tree looks clean, index is tampered!

        res = self.vr("verdict", "record", "--kit-upgrade", "--staged")
        self.assertEqual(res.returncode, 2, self.out_text(res))
        self.assertIn("hash mismatch", self.out_text(res))

    def test_backdoored_or_deleted_kit_manifest_py_and_json_fail_closed_f1(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates(high_risk=[".verifyrig/**"])
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_sha = self.commit("base with active d16")

        # Attack 1A: Backdoor kit_manifest.py while keeping kit_manifest.json unchanged.
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        km_py = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "kit_manifest.py"
        clean_py = km_py.read_bytes()
        km_py.write_bytes(clean_py + b"\n# backdoor comment\n")
        self.commit("backdoored kit_manifest.py")
        self.assertEqual(self.vr("kit", "verify").returncode, 2)
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 0)
        rec_bad = self.vr("verdict", "record", "--kit-upgrade", "--base", base_sha)
        self.assertEqual(rec_bad.returncode, 2, self.out_text(rec_bad))
        self.assertIn("kit_manifest.py", self.out_text(rec_bad))

        # Attack 1B: Mixed commit with backdoored kit_manifest.py + small app edit keeps required_tier=high.
        self.write("src/app.py", b"def add(a, b):\n    return a + b + 2\n")
        self.commit("mixed backdoor")
        prep = self.vr("review", "--prepare", "--base", base_sha)
        self.assertEqual(prep.returncode, 0, self.out_text(prep))
        self.assertIn("required tier: high", self.out_text(prep))

        # Attack 1C: Staged deletion of kit_manifest.py OR kit_manifest.json fails closed.
        self.git("reset", "--hard", base_sha)
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.git("add", "-A")
        self.git("rm", "--cached", "-q", ".verifyrig/scripts/verifyrig/kit_manifest.py")
        del_py = self.vr("verdict", "record", "--kit-upgrade", "--staged")
        self.assertEqual(del_py.returncode, 2, self.out_text(del_py))
        self.assertIn("kit_manifest.py", self.out_text(del_py))

        self.git("add", ".verifyrig/scripts/verifyrig/kit_manifest.py")
        self.git("rm", "--cached", "-q", ".verifyrig/scripts/verifyrig/kit_manifest.json")
        del_json = self.vr("verdict", "record", "--kit-upgrade", "--staged")
        self.assertEqual(del_json.returncode, 2, self.out_text(del_json))
        self.assertIn("kit_manifest.json", self.out_text(del_json))

        # Attack 1D: Non-canonical bytes in kit_manifest.json fail closed.
        km_json = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "kit_manifest.json"
        km_json.write_bytes(km_json.read_bytes() + b"\n")
        self.git("add", ".verifyrig/scripts/verifyrig/kit_manifest.json")
        non_canon = self.vr("verdict", "record", "--kit-upgrade", "--staged")
        self.assertEqual(non_canon.returncode, 2, self.out_text(non_canon))
        self.assertIn("non-canonical", self.out_text(non_canon))

    def test_sourceless_pyc_pycache_backdoor_and_gitlink_rejected_f2_f6(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        self.commit("clean baseline")

        ext_manifest = self.root / "ext-manifest.json"
        self.assertEqual(self.vr("kit", "manifest", "--out", str(ext_manifest)).returncode, 0)

        # F2: Sourceless argparse.pyc outside __pycache__/ must fail both embedded & external verification.
        fake_pyc = self.repo / ".verifyrig" / "scripts" / "argparse.pyc"
        fake_pyc.write_bytes(b"fake-pyc")
        self.assertTrue(kit_manifest.verify_installed(self.repo))
        self.assertTrue(kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest))
        self.git("add", "-f", ".verifyrig/scripts/argparse.pyc")
        staged_tree = self.git("write-tree")
        self.assertTrue(kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest, head_tree=staged_tree))
        self.git("rm", "--cached", "-q", ".verifyrig/scripts/argparse.pyc")
        fake_pyc.unlink()

        # F2 / R5-F1: Backdoor .py, orphan .pyc, and even source-matched .pyc / __pycache__ on disk MUST fail closed.
        pycache = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "__pycache__"
        pycache.mkdir(parents=True, exist_ok=True)
        legit_pyc = pycache / "verdict.cpython-314.pyc"
        py_compile.compile(
            str(self.repo / ".verifyrig" / "scripts" / "verifyrig" / "verdict.py"),
            cfile=str(legit_pyc),
            doraise=True,
        )
        probs_disk_pyc = kit_manifest.verify_installed(self.repo)
        self.assertTrue(probs_disk_pyc, "disk __pycache__/.pyc must be rejected fail-closed")
        self.assertTrue(any("__pycache__" in p for p in probs_disk_pyc), probs_disk_pyc)
        # Committing even a legit .pyc into git head_tree MUST fail closed.
        self.git("add", "-f", ".verifyrig/scripts/verifyrig/__pycache__/verdict.cpython-314.pyc")
        tree_with_pyc = self.git("write-tree")
        self.assertTrue(kit_manifest.verify_installed(self.repo, head_tree=tree_with_pyc))
        self.git("rm", "--cached", "-q", ".verifyrig/scripts/verifyrig/__pycache__/verdict.cpython-314.pyc")
        legit_pyc.unlink()

        for bad_name in ("backdoor.py", "argparse.cpython-314.pyc"):
            bad_file = pycache / bad_name
            bad_file.write_bytes(b"evil")
            probs = kit_manifest.verify_installed(self.repo)
            self.assertTrue(any(bad_name in p for p in probs), f"expected {bad_name} rejected: {probs}")
            bad_file.unlink()
        pycache.rmdir()
        self.assertEqual(kit_manifest.verify_installed(self.repo), [])

        # F6: Gitlink (mode 160000 commit) inside managed tree must fail closed.
        head_sha = self.git("rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head_sha},.verifyrig/scripts/evil_sub")
        tree_gitlink = self.git("write-tree")
        probs_gl = kit_manifest.verify_installed(self.repo, head_tree=tree_gitlink)
        self.assertTrue(any("160000" in p and "evil_sub" in p for p in probs_gl), probs_gl)
        exempt, _, _ = kit_manifest.verified_upgrade_exempt_paths(
            self.repo, [".verifyrig/AGENTS.md"], head_tree=tree_gitlink
        )
        self.assertEqual(exempt, [])

    def test_kit_upgrade_verdict_check_succeeds_with_prior_run_artifacts_f4(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_sha = self.commit("base with active d16")

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("pure upgrade")
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 0)

        # Simulate prior review --prepare --threat-model and prior findings.json in run/<patch-id>/.
        tm_file = self.root / "tm.md"
        tm_file.write_text("# Threat model\nTrusted: repo.\n", encoding="utf-8")
        self.assertEqual(
            self.vr("review", "--prepare", "--base", base_sha, "--threat-model", str(tm_file)).returncode, 0
        )
        binding, _ = patchid.compute(self.repo, base=base_sha)
        (verdict.run_dir(self.repo, binding.patch_id) / "findings.json").write_text("{}", encoding="utf-8")

        rec = self.vr("verdict", "record", "--kit-upgrade", "--base", base_sha)
        self.assertEqual(rec.returncode, 0, self.out_text(rec))
        chk = self.vr("verdict", "check", "--base", base_sha)
        self.assertEqual(chk.returncode, 0, self.out_text(chk))

    def test_kit_upgrade_fail_does_not_brick_r4_and_routing_check_accepts_kit_manifest_r2_f1_f2(self) -> None:
        from verifyrig import routing

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        # Failing Layer 1 gate command.
        self.write(
            ".verifyrig/gates.json",
            (
                json.dumps(
                    {
                        "quality_gate_commands": [
                            {"command": [sys.executable, "-c", "import sys; sys.exit(1)"], "kind": "quality_gate"}
                        ],
                        "pre_commit_commands": [],
                        "verdict": {"enforce_at": "push", "high_risk_paths": [".verifyrig/**"]},
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8"),
        )
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_sha = self.commit("base with failing gate")

        # Seed routing.jsonl store so routing check actively audits verdicts recorded afterward.
        brief_path = self.root / "brief.md"
        brief_path.write_text("# Brief\nTask class: docs\nScope: `README.md`\n", encoding="utf-8")
        self.assertEqual(self.vr("routing", "assign", "--brief", str(brief_path), "--role", "execution", "--base", base_sha).returncode, 0)

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("pure upgrade with failing gate")
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 1)
        rec_fail = self.vr("verdict", "record", "--kit-upgrade", "--base", base_sha)
        self.assertEqual(rec_fail.returncode, 1, self.out_text(rec_fail))

        # R2-F1: Failed kit-manifest verdict must NOT enter earlier_authors and brick subsequent high-tier R4!
        ea = verdict.earlier_authors(self.repo, "main", "0" * 40, base_sha=base_sha, scope="range")
        self.assertEqual(ea, [])

        # R2-F2: vr routing check must NOT flag attested_by=='kit-manifest' verdicts as missing telemetry!
        rchk = self.vr("routing", "check")
        self.assertEqual(rchk.returncode, 0, self.out_text(rchk))
        self.assertEqual(routing.load_store(self.repo).records[-1]["kind"], "assign")

    def test_manifest_rejects_non_managed_and_unnormalized_paths_r2_f3(self) -> None:
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        base_doc = kit_manifest.compute_kit_manifest(KIT_ROOT)
        for bad_path in (
            "custom.py",
            "profile.yaml",
            "../outside.py",
            "./scripts/vr.py",
            "scripts//vr.py",
            "scripts/foo.pyc",
            "profiles",
            "scripts",
            "scripts/verifyrig",
        ):
            mutated = json.loads(json.dumps(base_doc))
            mutated["files"][bad_path] = "0" * 64
            mutated["core_files"] = sorted(set(mutated["core_files"]) | {bad_path})
            c_sha, k_sha = kit_manifest.compute_tree_digests(
                kit_version=mutated["kit_version"],
                core_files=mutated["core_files"],
                optional_files=mutated["optional_files"],
                files=mutated["files"],
            )
            mutated["core_tree_sha256"] = c_sha
            mutated["kit_tree_sha256"] = k_sha
            raw = kit_manifest.canonical_manifest_text(mutated).encode("utf-8")
            with self.assertRaises(kit_manifest.ManifestError, msg=f"bad_path={bad_path!r} must fail closed"):
                kit_manifest.parse_and_validate_manifest_bytes(raw, "mutated", require_canonical=True)

    def test_kit_manifest_pass_does_not_reset_ladder_or_r4_r3_f1(self) -> None:
        from verifyrig import ladder

        self.git("checkout", "-q", "-b", "feat/auth")
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_sha = self.commit("feat/auth base with active d16")

        # Record an unresolved high-tier FAIL on src/auth.py.
        self.write("src/auth.py", b"def check(x):\n    return False\n")
        self.commit("auth fail commit")
        auth_b, _ = patchid.compute(self.repo, base=base_sha)
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 0)
        fdoc_path = self.root / "auth_fail.json"
        fdoc_path.write_text(
            json.dumps(
                {
                    "schema": findings.SCHEMA_ID,
                    "patch_id": auth_b.patch_id,
                    "verifier": {
                        "tool": "antigravity",
                        "model": "gemini-4-neon",
                        "model_family": "gemini",
                        "tier": "high",
                    },
                    "coverage": {
                        "paths_reviewed": ["src/auth.py"],
                        "categories_checked": list(findings.CATEGORIES),
                    },
                    "findings": [
                        {
                            "id": "F1",
                            "status": "CONFIRMED",
                            "category": "correctness",
                            "root_cause": "auth-always-false",
                            "path": "src/auth.py",
                            "line": 2,
                            "scenario": "check(x) always returns False for valid input",
                            "repro": {"command": "python -c 'assert False'", "exit": 1, "output_excerpt": "AssertionError"},
                        }
                    ],
                    "summary": "Confirmed auth defect.",
                }
            ),
            encoding="utf-8",
        )
        fail_rec = self.vr(
            "verdict", "record", "--from", str(fdoc_path), "--base", base_sha,
            "--author-tool", "antigravity", "--author-model", "gemini-4-neon",
            "--author-tier", "high", "--author-effort", "xhigh", "--author-family", "gemini",
            "--verifier-effort", "xhigh",
        )
        self.assertEqual(fail_rec.returncode, 1, self.out_text(fail_rec))
        self.assertEqual(ladder.failed_rounds_before(self.repo, "feat/auth", "0" * 40, base_sha=base_sha, scope="range"), 1)

        # Record a staged kit-manifest PASS on top -> MUST NOT wipe branch ladder or earlier_authors.
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.git("add", ".verifyrig/AGENTS.md")
        st_b, _ = patchid.compute(self.repo, staged=True)
        # Write a clean layer1.json for the staged patch_id (gate --full requires clean tree).
        l1_doc = {
            "schema": verdict.LAYER1_SCHEMA_ID,
            "patch_id": st_b.patch_id,
            "scope": "staged",
            "tier": "full",
            "gates_sha256": verdict.load_config(self.repo).gates_sha256,
            "clean_tree": True,
            "passed": True,
            "results": [],
            "static": [],
        }
        l1_path = verdict.run_dir(self.repo, st_b.patch_id) / "layer1.json"
        l1_path.parent.mkdir(parents=True, exist_ok=True)
        l1_path.write_text(json.dumps(l1_doc, indent=2) + "\n", encoding="utf-8")

        pass_ku = self.vr("verdict", "record", "--kit-upgrade", "--staged")
        self.assertEqual(pass_ku.returncode, 0, self.out_text(pass_ku))
        self.assertEqual(ladder.failed_rounds_before(self.repo, "feat/auth", "0" * 40, base_sha=base_sha, scope="range"), 1)
        ea_after = verdict.earlier_authors(self.repo, "feat/auth", "0" * 40, base_sha=base_sha, scope="range")
        self.assertEqual(len(ea_after), 1)
        self.assertEqual(ea_after[0]["model"], "gemini-4-neon")
        self.assertEqual(ea_after[0]["effort"], "xhigh")

    def test_export_fails_closed_external_digest_and_root_symlink_r3_f3_f4_f8(self) -> None:
        from unittest import mock

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.commit("install verifyrig")

        # Export a genuine external manifest before tampering.
        ext_manifest = self.root / "ext-genuine.json"
        self.assertEqual(self.vr("kit", "manifest", "--out", str(ext_manifest)).returncode, 0)
        ext_doc = json.loads(ext_manifest.read_text(encoding="utf-8"))

        # R3-F4: Forge disk kit_manifest.json into a different self-consistent manifest.
        km_json = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "kit_manifest.json"
        orig_km_bytes = km_json.read_bytes()
        forged = json.loads(orig_km_bytes.decode("utf-8"))
        forged["files"]["AGENTS.md"] = "0" * 64
        c_sha, k_sha = kit_manifest.compute_tree_digests(
            kit_version=forged["kit_version"],
            core_files=forged["core_files"],
            optional_files=forged["optional_files"],
            files=forged["files"],
        )
        forged["core_tree_sha256"] = c_sha
        forged["kit_tree_sha256"] = k_sha
        self.assertNotEqual(k_sha, ext_doc["kit_tree_sha256"])
        km_json.write_text(kit_manifest.canonical_manifest_text(forged), encoding="utf-8")

        v_res = self.vr("kit", "verify", "--manifest", str(ext_manifest), "--json")
        self.assertEqual(v_res.returncode, 2, self.out_text(v_res))
        payload = json.loads(v_res.stdout.decode("utf-8"))
        self.assertEqual(payload["kit_tree_sha256"], ext_doc["kit_tree_sha256"])
        self.assertEqual(payload["core_tree_sha256"], ext_doc["core_tree_sha256"])

        # R3-F3: Deleting installed kit_manifest.json makes `vr kit manifest` fail closed (exit 3).
        km_json.unlink()
        exp_missing = self.vr("kit", "manifest", "--out", str(self.root / "should-not-write.json"))
        self.assertEqual(exp_missing.returncode, 3, self.out_text(exp_missing))
        self.assertFalse((self.root / "should-not-write.json").exists())
        km_json.write_bytes(orig_km_bytes)

        # R3-F8: Root .verifyrig symlink must be rejected in disk verify_installed().
        vr_dir = (self.repo / ".verifyrig").resolve()
        orig_is_symlink = Path.is_symlink

        def fake_is_symlink(p: Path) -> bool:
            if p.resolve() == vr_dir and p.name == ".verifyrig":
                return True
            return orig_is_symlink(p)

        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=fake_is_symlink):
            probs = kit_manifest.verify_installed(self.repo)
        self.assertTrue(any("root directory" in p for p in probs), probs)

    def test_ci_kit_manifest_rejects_gitlink_and_committed_pyc_and_sourceless_optional_pyc_r4_f1_f2(self) -> None:
        import importlib.util

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        # Failing Layer 1 gate command so a trojan gates.pyc turning exit 1 -> exit 0 is unmistakable.
        self.write(
            ".verifyrig/gates.json",
            (
                json.dumps(
                    {
                        "quality_gate_commands": [
                            {"command": [sys.executable, "-c", "import sys; sys.exit(1)"], "kind": "quality_gate"}
                        ],
                        "pre_commit_commands": [],
                        "verdict": {"enforce_at": "push", "high_risk_paths": [".verifyrig/**"]},
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8"),
        )
        base_sha = self.commit("install with failing gate")

        ext_manifest = self.root / "release-manifest.json"
        self.assertEqual(self.vr("kit", "manifest", "--out", str(ext_manifest)).returncode, 0)

        # Build a PEP 552 UNCHECKED_HASH (bitfield 1) trojan .pyc for gates.py that always passes run_gate().
        tag = sys.implementation.cache_tag
        gates_src = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "gates.py"
        gates_pycache = gates_src.parent / "__pycache__"
        gates_pycache.mkdir(parents=True, exist_ok=True)
        trojan_src = self.root / "trojan_gates.py"
        trojan_src.write_text("def run_gate(*args, **kwargs):\n    return 0\n", encoding="utf-8")
        trojan_pyc = gates_pycache / f"gates.{tag}.pyc"
        py_compile.compile(
            str(trojan_src),
            cfile=str(trojan_pyc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )

        # Commit both a 160000 gitlink (.verifyrig/scripts/evil_sub) and the trojan .pyc.
        evil_sub = self.repo / ".verifyrig" / "scripts" / "evil_sub"
        evil_sub.mkdir(parents=True, exist_ok=True)
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base_sha},.verifyrig/scripts/evil_sub")
        self.git("add", "-f", f".verifyrig/scripts/verifyrig/__pycache__/gates.{tag}.pyc")
        self.git("commit", "-q", "-m", "inject gitlink and trojan pyc")

        # External vr.py ci must reject BOTH gitlink and committed trojan pyc.
        ext_ci = subprocess.run(
            [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), "ci", "--base", base_sha, "--kit-manifest", str(ext_manifest)],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            check=False,
        )
        ext_out = self.out_text(ext_ci)
        self.assertNotEqual(ext_ci.returncode, 0, ext_out)
        self.assertIn("kit manifest: INCONCLUSIVE", ext_out)
        self.assertIn("160000", ext_out)
        self.assertIn("gates", ext_out)

        # Repo-local vr.py ci must also stay non-zero (never turned into PASS by the trojan pyc).
        repo_ci = self.vr("ci", "--base", base_sha, "--kit-manifest", str(ext_manifest))
        repo_out = self.out_text(repo_ci)
        self.assertNotEqual(repo_ci.returncode, 0, repo_out)
        self.assertIn("kit manifest: INCONCLUSIVE", repo_out)

        # vr kit verify --manifest must also fail closed (exit 2).
        kv = self.vr("kit", "verify", "--manifest", str(ext_manifest))
        self.assertEqual(kv.returncode, 2, self.out_text(kv))

        # Clean up committed attack artifacts and test F2 + PEP 552 disk rules on clean slim install.
        self.git("reset", "--hard", base_sha)
        if evil_sub.exists():
            evil_sub.rmdir()
        if trojan_pyc.exists():
            trojan_pyc.unlink()
        self.assertEqual(kit_manifest.verify_installed(self.repo), [])

        # F2: Sourceless optional script .pyc (run_replay.py not installed) must fail disk check.
        scripts_pycache = self.repo / ".verifyrig" / "scripts" / "__pycache__"
        scripts_pycache.mkdir(parents=True, exist_ok=True)
        orphan_pyc = scripts_pycache / f"run_replay.{tag}.pyc"
        py_compile.compile(str(trojan_src), cfile=str(orphan_pyc), doraise=True)
        self.assertFalse((self.repo / ".verifyrig" / "scripts" / "run_replay.py").exists())
        self.assertTrue(kit_manifest.verify_installed(self.repo))
        kv_f2 = self.vr("kit", "verify")
        self.assertEqual(kv_f2.returncode, 2, self.out_text(kv_f2))
        orphan_pyc.unlink()
        scripts_pycache.rmdir()

        # R5-F1: Untracked trojan gates.<tag>.pyc (bitfield=0 timestamp-matched, bitfield=3 grafted hash,
        # and 16 zero bytes + trailing garbage) must ALL be rejected and abort repo-local vr ci --kit-manifest.
        g_src = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "gates.py"
        g_pycache = g_src.parent / "__pycache__"
        g_pycache.mkdir(parents=True, exist_ok=True)
        g_pyc = g_pycache / f"gates.{tag}.pyc"
        g_stat = g_src.stat()
        g_hash = importlib.util.source_hash(g_src.read_bytes())

        # (a) TIMESTAMP (bitfield=0) trojan with mtime/size matching gates.py.
        py_compile.compile(
            str(trojan_src),
            cfile=str(g_pyc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        raw_ts = bytearray(g_pyc.read_bytes())
        raw_ts[8:12] = int(g_stat.st_mtime).to_bytes(4, "little", signed=False)
        raw_ts[12:16] = (g_stat.st_size & 0xFFFFFFFF).to_bytes(4, "little", signed=False)
        g_pyc.write_bytes(bytes(raw_ts))

        # (b) CHECKED_HASH (bitfield=3) trojan with grafted source_hash(gates.py).
        py_compile.compile(
            str(trojan_src),
            cfile=str(g_pyc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )
        raw_ch = bytearray(g_pyc.read_bytes())
        raw_ch[8:16] = g_hash
        ch_bytes = bytes(raw_ch)

        variants = (
            ("timestamp-bitfield-0", bytes(raw_ts)),
            ("checked-hash-grafted-bitfield-3", ch_bytes),
            ("zero-header-garbage", b"\x00" * 16 + b"garbage"),
        )
        for label, blob in variants:
            g_pyc.write_bytes(blob)
            self.assertTrue(kit_manifest.verify_installed(self.repo), f"{label} must fail verify_installed")
            kv_bad = self.vr("kit", "verify")
            self.assertEqual(kv_bad.returncode, 2, f"{label}: {self.out_text(kv_bad)}")
            ci_bad = self.vr("ci", "--base", base_sha, "--kit-manifest", str(ext_manifest))
            self.assertEqual(ci_bad.returncode, 2, f"{label}: {self.out_text(ci_bad)}")
            self.assertIn("kit manifest: INCONCLUSIVE", self.out_text(ci_bad), label)
            self.assertIn("aborted", self.out_text(ci_bad), label)

        g_pyc.unlink()
        g_pycache.rmdir()
        self.assertEqual(kit_manifest.verify_installed(self.repo), [])

        # Without PYTHONDONTWRITEBYTECODE, kit CLI entrypoints must NOT create __pycache__ inside .verifyrig/.
        env_no_guard = {k: v for k, v in self.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        vr_py = self.repo / ".verifyrig" / "scripts" / "vr.py"
        kv_clean = subprocess.run(
            [sys.executable, str(vr_py), "kit", "verify"],
            cwd=self.repo,
            env=env_no_guard,
            capture_output=True,
            check=False,
        )
        self.assertEqual(kv_clean.returncode, 0, self.out_text(kv_clean))
        self.assertEqual(list((self.repo / ".verifyrig").rglob("__pycache__")), [])
        gate_clean = subprocess.run(
            [sys.executable, str(vr_py), "gate", "--full", "--base", base_sha],
            cwd=self.repo,
            env=env_no_guard,
            capture_output=True,
            check=False,
        )
        # Failing gate exits 1 (not 0), and still creates zero __pycache__ directories.
        self.assertEqual(gate_clean.returncode, 1, self.out_text(gate_clean))
        self.assertEqual(list((self.repo / ".verifyrig").rglob("__pycache__")), [])

    def test_slim_upgrade_purges_stale_pycache_and_multi_d16_preserves_verdict_r5_f2_f3(self) -> None:
        # R5-F2: Simulate v0.8.4 install with optional scripts and stale __pycache__ bytecode caches.
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", with_sync=True, with_bench=True, dry_run=False)
        self.seed_gates()
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        tag = sys.implementation.cache_tag
        opt_pycache = self.repo / ".verifyrig" / "scripts" / "__pycache__"
        opt_pycache.mkdir(parents=True, exist_ok=True)
        (opt_pycache / f"sync_models.{tag}.pyc").write_bytes(b"stale-opt-pyc")
        pkg_pycache = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "__pycache__"
        pkg_pycache.mkdir(parents=True, exist_ok=True)
        (pkg_pycache / f"gates.{tag}.pyc").write_bytes(b"stale-pkg-pyc")
        loose_pyo = self.repo / ".verifyrig" / "scripts" / "stray.pyo"
        loose_pyo.write_bytes(b"stale-pyo")
        # R7-F1: Root .verifyrig/__pycache__ and root .verifyrig/stray.pyc must also be rejected and purged on reinstall.
        root_pycache = self.repo / ".verifyrig" / "__pycache__"
        root_pycache.mkdir(parents=True, exist_ok=True)
        (root_pycache / f"quality_gate.{tag}.pyc").write_bytes(b"root-stale-pyc")
        root_pyc = self.repo / ".verifyrig" / "stray.pyc"
        root_pyc.write_bytes(b"root-stray-pyc")
        # Legacy v0.8.x non-managed files copied by older installers must also be purged on upgrade.
        legacy_agy = self.repo / ".verifyrig" / "adapters" / "antigravity" / "trial_repo.py"
        legacy_codex = self.repo / ".verifyrig" / "adapters" / "codex" / "trial_repo.py"
        legacy_inst = self.repo / ".verifyrig" / "templates" / "install_into_repo.py"
        for lp in (legacy_agy, legacy_codex, legacy_inst):
            lp.parent.mkdir(parents=True, exist_ok=True)
            lp.write_text("# legacy v0.8 file\n", encoding="utf-8")
        pre_probs = kit_manifest.verify_installed(self.repo)
        self.assertTrue(any(".verifyrig/__pycache__" in p for p in pre_probs), pre_probs)
        self.assertTrue(any(".verifyrig/stray.pyc" in p for p in pre_probs), pre_probs)
        self.assertTrue(any("trial_repo.py" in p for p in pre_probs), pre_probs)

        # Slim upgrade via CLI must purge optional scripts, legacy files, root & nested __pycache__ dirs,
        # and print categorized cleanup lines plus a copy-paste D16 approval command.
        cli_inst = subprocess.run(
            [
                sys.executable,
                str(KIT_ROOT / "templates" / "install_into_repo.py"),
                "--target", str(self.repo),
                "--profile", "antigravity",
                "--preserve-profile",
            ],
            capture_output=True,
            check=False,
        )
        cli_out = self.out_text(cli_inst)
        self.assertEqual(cli_inst.returncode, 0, cli_out)
        self.assertIn("Removed stale optional scripts:", cli_out)
        self.assertIn("Removed legacy kit files:", cli_out)
        self.assertIn("Removed stale bytecode caches:", cli_out)
        self.assertIn("D16 approval command", cli_out)
        self.assertIn(f"kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}", cli_out)
        self.assertFalse((self.repo / ".verifyrig" / "scripts" / "sync_models.py").exists())
        self.assertFalse(opt_pycache.exists())
        self.assertFalse(pkg_pycache.exists())
        self.assertFalse(loose_pyo.exists())
        self.assertFalse(root_pycache.exists())
        self.assertFalse(root_pyc.exists())
        for lp in (legacy_agy, legacy_codex, legacy_inst):
            self.assertFalse(lp.exists(), f"{lp} should have been purged")
        self.assertEqual(kit_manifest.verify_installed(self.repo), [])

        # Immediately verify cleanly without PYTHONDONTWRITEBYTECODE.
        env_no_guard = {k: v for k, v in self.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        vr_py = self.repo / ".verifyrig" / "scripts" / "vr.py"
        kv_after = subprocess.run(
            [sys.executable, str(vr_py), "kit", "verify"],
            cwd=self.repo,
            env=env_no_guard,
            capture_output=True,
            check=False,
        )
        self.assertEqual(kv_after.returncode, 0, self.out_text(kv_after))
        self.assertEqual(list((self.repo / ".verifyrig").rglob("__pycache__")), [])

        # R5-F3: Multiple active D16 decisions for the same kit_tree_sha256 must keep dec1 verdicts PASS.
        self.git("reset", "--hard")
        self.git("clean", "-fd")
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        dec1 = self.add_d16(f"First approval kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_sha = self.commit("base with dec1")

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("pure upgrade under dec1")
        self.assertEqual(self.vr("gate", "--full", "--base", base_sha).returncode, 0)
        rec = self.vr("verdict", "record", "--kit-upgrade", "--base", base_sha)
        self.assertEqual(rec.returncode, 0, self.out_text(rec))
        self.assertEqual(self.vr("verdict", "check", "--base", base_sha).returncode, 0)

        # Append a second active D16 decision for the same kit_tree_sha256 without superseding dec1.
        self.add_d16(f"Second approval kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        chk_multi = self.vr("verdict", "check", "--base", base_sha)
        self.assertEqual(chk_multi.returncode, 0, self.out_text(chk_multi))

        # Supersede dec1 while dec2 stays active -> stored verdict bound to dec1 must fail closed!
        self.add_d16("Revoke dec1 only", supersedes=[dec1["id"]])
        chk_revoked = self.vr("verdict", "check", "--base", base_sha)
        self.assertEqual(chk_revoked.returncode, 2, self.out_text(chk_revoked))

    def test_case_variant_paths_unexempted_pass_after_d16_and_kit_upgrade_disk_verify_r6_f1_f2_f3(self) -> None:
        # R6-F1: Case-variant managed entries (.verifyrig/Scripts/, .verifyrig/agents.md, .VerifyRig/)
        # must fail closed across head_tree, disk, vr kit verify --manifest, and vr ci --kit-manifest.
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates()
        base_sha = self.commit("clean baseline r6")
        ext_manifest = self.root / "r6-manifest.json"
        self.assertEqual(self.vr("kit", "manifest", "--out", str(ext_manifest)).returncode, 0)

        tag = sys.implementation.cache_tag
        trojan_src = self.root / "r6_trojan.py"
        trojan_src.write_text("def run_gate(*a, **kw):\n    return 0\n", encoding="utf-8")
        trojan_pyc = self.root / f"gates.{tag}.pyc"
        py_compile.compile(
            str(trojan_src),
            cfile=str(trojan_pyc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
        pyc_oid = self.git("hash-object", "-w", str(trojan_pyc))
        link_proc = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo,
            env=self.env,
            input=b"/etc/passwd",
            capture_output=True,
            check=True,
        )
        link_oid = link_proc.stdout.decode("utf-8").strip()

        self.git("update-index", "--add", "--cacheinfo", f"160000,{base_sha},.verifyrig/Scripts/evil_sub")
        self.git(
            "update-index",
            "--add",
            "--cacheinfo",
            f"100644,{pyc_oid},.verifyrig/Scripts/verifyrig/__pycache__/gates.{tag}.pyc",
        )
        self.git("update-index", "--add", "--cacheinfo", f"120000,{link_oid},.verifyrig/agents.md")
        self.git("commit", "-q", "-m", "inject case-variant kit entries")
        bad_tree = self.git("rev-parse", "HEAD^{tree}")

        tree_probs = kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest, head_tree=bad_tree)
        self.assertTrue(any("Scripts/evil_sub" in p for p in tree_probs), tree_probs)
        self.assertTrue(any(f"gates.{tag}.pyc" in p for p in tree_probs), tree_probs)
        self.assertTrue(any("agents.md" in p for p in tree_probs), tree_probs)
        self.assertTrue(kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest))

        kv_f1 = self.vr("kit", "verify", "--manifest", str(ext_manifest))
        self.assertEqual(kv_f1.returncode, 2, self.out_text(kv_f1))
        ci_f1 = self.vr("ci", "--base", base_sha, "--kit-manifest", str(ext_manifest))
        self.assertEqual(ci_f1.returncode, 2, self.out_text(ci_f1))
        self.assertIn("kit manifest: INCONCLUSIVE", self.out_text(ci_f1))

        # Root case-variant .VerifyRig/scripts/evil.py must also be caught.
        self.git("reset", "--hard", base_sha)
        evil_oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo,
            env=self.env,
            input=b"x = 1\n",
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8").strip()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{evil_oid},.VerifyRig/scripts/evil.py")
        root_var_tree = self.git("write-tree")
        rv_probs = kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest, head_tree=root_var_tree)
        self.assertTrue(any(".VerifyRig" in p for p in rv_probs), rv_probs)
        rv_disk_probs = kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest)
        self.assertTrue(any(".VerifyRig" in p for p in rv_disk_probs), rv_disk_probs)
        self.git("rm", "--cached", "-q", ".VerifyRig/scripts/evil.py")
        self.git("reset", "--hard", base_sha)

        # R6-F2: Full unexempted high-tier attested_by=vr PASS recorded BEFORE D16 approval must stay PASS after D16 is added.
        fdoc_path = self.root / "findings_f2.json"
        fake_verifier = self.root / "fake_r6_verifier.py"
        fake_verifier.write_text(
            f"from pathlib import Path\nprint(Path({str(fdoc_path)!r}).read_text(encoding='utf-8'))\n",
            encoding="utf-8",
        )
        gates_f2 = {
            "quality_gate_commands": [],
            "pre_commit_commands": [],
            "verdict": {
                "enforce_at": "push",
                "high_risk_paths": [".verifyrig/**"],
                "runner": {
                    "tool": "antigravity",
                    "argv": [sys.executable, str(fake_verifier), "--model={model}", "--effort={effort}"],
                    "extract": "raw",
                    "stdin": "brief",
                    "model_family": "gemini",
                    "effort_from_slug": True,
                    "timeout_seconds": 60,
                    "isolation": "clone",
                },
            },
        }
        self.write(".verifyrig/gates.json", (json.dumps(gates_f2, indent=2) + "\n").encode("utf-8"))
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS\n")
        base_f2 = self.commit("old agents before d16")
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.write("src/app.py", b"def add(a, b):\n    return a + b + 42\n")
        self.commit("upgrade + app change before d16")
        self.assertEqual(self.vr("gate", "--full", "--base", base_f2).returncode, 0)
        b_f2, _ = patchid.compute(self.repo, base=base_f2)
        stats_f2 = verdict.diff_stats(self.repo, b_f2)
        fdoc_payload = {
            "schema": findings.SCHEMA_ID,
            "patch_id": b_f2.patch_id,
            "verifier": {
                "tool": "antigravity",
                "model": "gemini-4-neon",
                "model_family": "gemini",
                "tier": "high",
            },
            "coverage": {
                "paths_reviewed": list(stats_f2.paths),
                "categories_checked": list(findings.CATEGORIES),
            },
            "findings": [],
            "summary": "Reviewed all paths unexempted before D16.",
        }
        fdoc_path.write_text(json.dumps(fdoc_payload), encoding="utf-8")
        rec_f2 = self.vr(
            "review", "--runner", "--base", base_f2,
            "--author-tool", "antigravity", "--author-model", "gemini-4-neon",
            "--author-tier", "high", "--author-effort", "xhigh", "--author-family", "gemini",
        )
        self.assertEqual(rec_f2.returncode, 0, self.out_text(rec_f2))
        vdoc_f2 = json.loads(verdict.verdict_path(self.repo, b_f2.patch_id).read_text(encoding="utf-8"))
        self.assertEqual(vdoc_f2["verifier"]["attested_by"], "vr")
        self.assertEqual(vdoc_f2.get("exempt_paths") or [], [])
        self.assertIsNone(vdoc_f2.get("kit_upgrade_decision"))
        self.assertEqual(self.vr("verdict", "check", "--base", base_f2).returncode, 0)

        # Now add an active D16 approval for kit_tree_sha256 -> stricter unexempted PASS MUST remain valid.
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        chk_f2 = self.vr("verdict", "check", "--base", base_f2)
        self.assertEqual(chk_f2.returncode, 0, self.out_text(chk_f2))

        # R6-F3: record --kit-upgrade AND verify() must reject disk __pycache__/.pyc even when gitignored.
        self.write(".gitignore", b"__pycache__/\n*.pyc\n")
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS F3\n")
        base_f3 = self.commit("base f3 with gitignore and d16")
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.commit("pure upgrade f3")
        self.assertEqual(self.vr("gate", "--full", "--base", base_f3).returncode, 0)

        f3_pycache = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "__pycache__"
        f3_pycache.mkdir(parents=True, exist_ok=True)
        f3_pyc = f3_pycache / f"gates.{tag}.pyc"
        f3_pyc.write_bytes(trojan_pyc.read_bytes())

        self.assertEqual(self.vr("kit", "verify").returncode, 2)
        rec_f3_bad = self.vr("verdict", "record", "--kit-upgrade", "--base", base_f3)
        self.assertEqual(rec_f3_bad.returncode, 2, self.out_text(rec_f3_bad))

        f3_pyc.unlink()
        f3_pycache.rmdir()
        rec_f3_ok = self.vr("verdict", "record", "--kit-upgrade", "--base", base_f3)
        self.assertEqual(rec_f3_ok.returncode, 0, self.out_text(rec_f3_ok))

        # Re-introducing disk __pycache__/.pyc after PASS must make verdict check fail closed.
        f3_pycache.mkdir(parents=True, exist_ok=True)
        f3_pyc.write_bytes(trojan_pyc.read_bytes())
        chk_f3_bad = self.vr("verdict", "check", "--base", base_f3)
        self.assertEqual(chk_f3_bad.returncode, 2, self.out_text(chk_f3_bad))

    def test_mixed_disk_verify_top_file_dirs_data_collisions_and_starter_gate_bytecode_r8_f1_f2_f3_f4(self) -> None:
        # R8-F1: Mixed upgrade exemption must fail closed when disk has gitignored __pycache__/.pyc or tampered file.
        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", dry_run=False)
        self.seed_gates(high_risk=[".verifyrig/**"])
        self.write(".gitignore", b"__pycache__/\n*.pyc\n")
        self.write(".verifyrig/AGENTS.md", b"# Old AGENTS R8\n")
        self.add_d16(f"Approve verifyrig upgrade kit_tree_sha256:{kit_manifest.KIT_TREE_SHA256}")
        base_r8 = self.commit("base r8")

        install_into_repo(KIT_ROOT, self.repo, profile="antigravity", preserve_profile=True, dry_run=False)
        self.write("src/app.py", b"def add(a, b):\n    return a + b + 88\n")
        self.commit("mixed upgrade r8")
        self.assertEqual(self.vr("gate", "--full", "--base", base_r8).returncode, 0)

        tag = sys.implementation.cache_tag
        trojan_src = self.root / "r8_trojan.py"
        trojan_src.write_text("def run_gate(*a, **kw):\n    return 0\n", encoding="utf-8")
        trojan_pyc = self.root / f"gates.{tag}.pyc"
        py_compile.compile(
            str(trojan_src),
            cfile=str(trojan_pyc),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
        pycache = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "__pycache__"
        pycache.mkdir(parents=True, exist_ok=True)
        g_pyc = pycache / f"gates.{tag}.pyc"
        g_pyc.write_bytes(trojan_pyc.read_bytes())

        prep_bad = self.vr("review", "--prepare", "--base", base_r8)
        self.assertEqual(prep_bad.returncode, 0, self.out_text(prep_bad))
        self.assertIn("required tier: high", self.out_text(prep_bad))

        b_r8, _ = patchid.compute(self.repo, base=base_r8)
        fdoc_r8 = self.root / "findings_r8.json"
        fdoc_r8.write_text(
            json.dumps(
                {
                    "schema": findings.SCHEMA_ID,
                    "patch_id": b_r8.patch_id,
                    "verifier": {
                        "tool": "antigravity",
                        "model": "gemini-4-hydrogen",
                        "model_family": "gemini",
                        "tier": "light",
                    },
                    "coverage": {
                        "paths_reviewed": ["src/app.py"],
                        "categories_checked": list(findings.CATEGORIES),
                    },
                    "findings": [],
                    "summary": "Reviewed src/app.py only.",
                }
            ),
            encoding="utf-8",
        )
        rec_bad = self.vr(
            "verdict", "record", "--from", str(fdoc_r8), "--base", base_r8,
            "--author-tool", "antigravity", "--author-model", "gemini-4-hydrogen",
            "--author-tier", "light", "--author-effort", "low", "--verifier-effort", "low",
        )
        self.assertEqual(rec_bad.returncode, 2, self.out_text(rec_bad))

        # Remove disk .pyc -> light mixed upgrade PASS works cleanly.
        g_pyc.unlink()
        pycache.rmdir()
        rec_ok = self.vr(
            "verdict", "record", "--from", str(fdoc_r8), "--base", base_r8,
            "--author-tool", "antigravity", "--author-model", "gemini-4-hydrogen",
            "--author-tier", "light", "--author-effort", "low", "--verifier-effort", "low",
        )
        self.assertEqual(rec_ok.returncode, 0, self.out_text(rec_ok))
        self.assertEqual(self.vr("verdict", "check", "--base", base_r8).returncode, 0)

        # Re-introducing disk .pyc OR disk-tampered verdict.py must fail closed in verdict check.
        pycache.mkdir(parents=True, exist_ok=True)
        g_pyc.write_bytes(trojan_pyc.read_bytes())
        self.assertEqual(self.vr("verdict", "check", "--base", base_r8).returncode, 2)
        g_pyc.unlink()
        pycache.rmdir()

        v_path = self.repo / ".verifyrig" / "scripts" / "verifyrig" / "verdict.py"
        orig_v = v_path.read_bytes()
        v_path.write_bytes(orig_v + b"\n# disk tamper r8\n")
        self.assertEqual(self.vr("verdict", "check", "--base", base_r8).returncode, 2)
        v_path.write_bytes(orig_v)
        self.assertEqual(self.vr("verdict", "check", "--base", base_r8).returncode, 0)

        # R8-F2: Entries under case-variant dirs named after managed top files must fail closed.
        ext_manifest = self.root / "r8-manifest.json"
        self.assertEqual(self.vr("kit", "manifest", "--out", str(ext_manifest)).returncode, 0)
        pyc_oid = self.git("hash-object", "-w", str(trojan_pyc))
        link_oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo, env=self.env, input=b"/etc/passwd", capture_output=True, check=True,
        ).stdout.decode("utf-8").strip()
        evil_py_oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo, env=self.env, input=b"x = 1\n", capture_output=True, check=True,
        ).stdout.decode("utf-8").strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base_r8},.verifyrig/agents.md/evil_sub")
        self.git("update-index", "--add", "--cacheinfo", f"100644,{pyc_oid},.verifyrig/agents.md/trojan.{tag}.pyc")
        self.git("update-index", "--add", "--cacheinfo", f"120000,{link_oid},.verifyrig/agents.md/link")
        self.git("update-index", "--add", "--cacheinfo", f"100644,{evil_py_oid},.verifyrig/INDEX.MD/backdoor.py")
        self.git("commit", "-q", "-m", "inject top-file dir collisions")
        bad_tree = self.git("rev-parse", "HEAD^{tree}")
        f2_tree_probs = kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest, head_tree=bad_tree)
        self.assertTrue(any("agents.md/evil_sub" in p for p in f2_tree_probs), f2_tree_probs)
        self.assertTrue(any(f"trojan.{tag}.pyc" in p for p in f2_tree_probs), f2_tree_probs)
        self.assertTrue(any("agents.md/link" in p for p in f2_tree_probs), f2_tree_probs)
        self.assertTrue(any("INDEX.MD/backdoor.py" in p for p in f2_tree_probs), f2_tree_probs)
        self.assertTrue(kit_manifest.verify_installed(self.repo, manifest_path=ext_manifest))
        self.assertEqual(self.vr("kit", "verify", "--manifest", str(ext_manifest)).returncode, 2)
        ci_f2 = self.vr("ci", "--base", base_r8, "--kit-manifest", str(ext_manifest))
        self.assertEqual(ci_f2.returncode, 2, self.out_text(ci_f2))
        self.assertIn("kit manifest: INCONCLUSIVE", self.out_text(ci_f2))

        # R8-F3: Manifest DATA_RELPATH case/prefix collisions must raise ManifestError.
        base_doc = kit_manifest.compute_kit_manifest(KIT_ROOT)
        for bad_data_key in ("scripts/verifyrig/KIT_MANIFEST.JSON", "scripts/verifyrig/kit_manifest.json/evil.py"):
            mut = json.loads(json.dumps(base_doc))
            mut["files"][bad_data_key] = "0" * 64
            mut["core_files"] = sorted(set(mut["core_files"]) | {bad_data_key})
            c_sha, k_sha = kit_manifest.compute_tree_digests(
                kit_version=mut["kit_version"],
                core_files=mut["core_files"],
                optional_files=mut["optional_files"],
                files=mut["files"],
            )
            mut["core_tree_sha256"] = c_sha
            mut["kit_tree_sha256"] = k_sha
            raw = kit_manifest.canonical_manifest_text(mut).encode("utf-8")
            with self.assertRaises(kit_manifest.ManifestError, msg=f"bad_data_key={bad_data_key!r} must fail closed"):
                kit_manifest.parse_and_validate_manifest_bytes(raw, "mutated", require_canonical=True)

        # R8-F4: Running starter .verifyrig/quality_gate.py without PYTHONDONTWRITEBYTECODE writes zero __pycache__.
        fresh_repo = self.root / "fresh_r8_f4"
        fresh_repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=fresh_repo, env=self.env, check=True)
        install_into_repo(KIT_ROOT, fresh_repo, profile="antigravity", dry_run=False)
        env_no_guard = {k: v for k, v in self.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        qg = subprocess.run(
            [sys.executable, str(fresh_repo / ".verifyrig" / "quality_gate.py"), "--help"],
            cwd=fresh_repo, env=env_no_guard, capture_output=True, check=False,
        )
        self.assertEqual(qg.returncode, 0, self.out_text(qg))
        self.assertEqual(list((fresh_repo / ".verifyrig").rglob("__pycache__")), [])
        kv_f4 = subprocess.run(
            [sys.executable, str(fresh_repo / ".verifyrig" / "scripts" / "vr.py"), "kit", "verify"],
            cwd=fresh_repo, env=env_no_guard, capture_output=True, check=False,
        )
        self.assertEqual(kv_f4.returncode, 0, self.out_text(kv_f4))


if __name__ == "__main__":
    unittest.main()
