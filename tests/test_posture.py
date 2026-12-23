#!/usr/bin/env python3
"""WP4: Automatic posture selection, drift detection, `vr posture`, and v0.10.0 version check."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))

from init_project import init_project  # noqa: E402
from verifyrig import KIT_VERSION, posture, verdict  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Alice")
    _git(repo, "config", "user.email", "alice@example.com")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")


def _vr(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class PostureSelectionTests(unittest.TestCase):
    def test_recommend_posture_thresholds(self) -> None:
        p_min, _ = posture.recommend_posture({"source_files": 5, "risk_paths": [], "commit_count": 3, "contributor_count": 1, "has_ci": False})
        self.assertEqual(p_min, "minimal")

        p_bal_risk, _ = posture.recommend_posture({"source_files": 5, "risk_paths": ["src/auth/login.py"], "commit_count": 3, "contributor_count": 1, "has_ci": False})
        self.assertEqual(p_bal_risk, "balanced")

        p_bal_size, _ = posture.recommend_posture({"source_files": 25, "risk_paths": [], "commit_count": 3, "contributor_count": 1, "has_ci": False})
        self.assertEqual(p_bal_size, "balanced")

        big_risky = {"source_files": 90, "risk_paths": ["src/auth.py", "src/billing.py", "db/migrations/001.sql"], "commit_count": 120, "contributor_count": 4, "has_ci": True}
        self.assertEqual(posture.recommend_posture(big_risky, local=False)[0], "strict")
        self.assertEqual(posture.recommend_posture(big_risky, local=True)[0], "balanced")

    def test_init_project_posture_matrix_and_local_cleanliness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for preset, local in (("minimal", True), ("balanced", True), ("strict", False), ("auto", False)):
                with self.subTest(preset=preset, local=local):
                    repo = Path(tmp) / f"r-{preset}-{int(local)}"
                    _init_repo(repo)
                    if preset == "auto":
                        (repo / "src" / "auth.py").write_text("pass\n", encoding="utf-8")
                        _git(repo, "add", "-A")
                        _git(repo, "commit", "-m", "add auth")
                    res = init_project(
                        KIT_ROOT, repo, profile="claude-code", write_gates=True, local=local, posture=preset
                    )
                    gates = json.loads((repo / ".verifyrig" / "gates.json").read_text(encoding="utf-8"))
                    expected_preset = "balanced" if preset == "auto" else preset
                    self.assertEqual(gates["posture"]["preset"], expected_preset)
                    self.assertEqual(gates["posture"]["visibility"], "local" if local else "shared")
                    self.assertEqual(
                        gates["verdict"]["severity_policy"],
                        "strict" if expected_preset == "strict" else "balanced",
                    )
                    self.assertTrue((repo / ".verifyrig" / "threat-model.md").is_file())
                    brief = res["brief_markdown"]
                    self.assertIn(f"Posture Decision (`{expected_preset}`", brief)
                    if expected_preset != "strict":
                        self.assertIn("`routing: off`", brief)
                        self.assertIn("`post-commit: off`", brief)
                    if local:
                        self.assertEqual(_git(repo, "status", "--short"), "")

    def test_init_preserves_existing_threat_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            tm = repo / ".verifyrig" / "threat-model.md"
            tm.parent.mkdir(parents=True)
            tm.write_text("# Custom\n- Keep me.\n", encoding="utf-8")
            res = init_project(KIT_ROOT, repo, profile="generic", write_gates=True, posture="balanced")
            self.assertIn(".verifyrig/threat-model.md", res["install_plan"]["preserved"])
            self.assertEqual(tm.read_text(encoding="utf-8"), "# Custom\n- Keep me.\n")


class PostureDriftAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vr-posture-"))
        self.repo = self.tmp / "repo"
        _init_repo(self.repo)
        init_project(KIT_ROOT, self.repo, profile="generic", write_gates=True, local=True, posture="balanced")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _gates_path(self) -> Path:
        return self.repo / ".verifyrig" / "gates.json"

    def _set_posture_baseline(self, **overrides: object) -> None:
        data = json.loads(self._gates_path().read_text(encoding="utf-8"))
        data["posture"].update(overrides)
        self._gates_path().write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def test_four_drift_triggers_and_review_reset(self) -> None:
        # Initially clean
        d0 = posture.check_drift(self.repo)
        self.assertTrue(d0["configured"])
        self.assertFalse(d0["needs_review"])

        # 1. scale_growth
        for i in range(20):
            (self.repo / "src" / f"mod_{i}.py").write_text(f"v = {i}\n", encoding="utf-8")
        # 2. new_risk_paths
        (self.repo / "src" / "auth").mkdir(exist_ok=True)
        (self.repo / "src" / "auth" / "jwt.py").write_text("k = 'x'\n", encoding="utf-8")
        # 3. cadence_due (via elapsed days)
        old_dt = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        self._set_posture_baseline(reviewed_at="2020-01-01T00:00:00Z")
        # 4. over_cost (3 FAIL verdicts since reviewed_at)
        vdir = self.repo / ".verifyrig" / "verdicts"
        vdir.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            (vdir / f"{i:040x}.json").write_text(
                json.dumps({"verdict": "FAIL", "created_at": "2026-12-01T00:00:00Z"}),
                encoding="utf-8",
            )

        drift = posture.check_drift(self.repo, now=datetime.datetime(2026, 12, 23, tzinfo=datetime.timezone.utc))
        self.assertTrue(drift["needs_review"])
        kinds = {t["kind"]: t["direction"] for t in drift["triggers"]}
        self.assertEqual(
            kinds,
            {
                "scale_growth": "strengthen",
                "new_risk_paths": "strengthen",
                "cadence_due": "periodic",
                "over_cost": "simplify",
            },
        )
        # Non-blocking reminder surfaces in `vr status`
        st = _vr(self.repo, "status", "--base", "main")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("posture review due:", st.stdout)

        # CLI `vr posture check --json`
        chk = _vr(self.repo, "posture", "check", "--json")
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertTrue(json.loads(chk.stdout)["needs_review"])

        # CLI `vr posture review --preset strict` refreshes baseline and syncs severity_policy
        rev = _vr(self.repo, "posture", "review", "--preset", "strict", "--json")
        self.assertEqual(rev.returncode, 0, rev.stdout + rev.stderr)
        updated = json.loads(rev.stdout)
        self.assertEqual(updated["preset"], "strict")
        self.assertTrue(updated["routing_enabled"])
        gates_after = json.loads(self._gates_path().read_text(encoding="utf-8"))
        self.assertEqual(gates_after["verdict"]["severity_policy"], "strict")
        self.assertFalse(posture.check_drift(self.repo)["needs_review"])
        _ = old_dt

    def test_new_risk_path_covered_by_high_risk_paths_does_not_trigger(self) -> None:
        (self.repo / "src" / "auth").mkdir(exist_ok=True)
        (self.repo / "src" / "auth" / "jwt.py").write_text("k = 'x'\n", encoding="utf-8")
        self.assertIn("new_risk_paths", {t["kind"] for t in posture.check_drift(self.repo)["triggers"]})
        data = json.loads(self._gates_path().read_text(encoding="utf-8"))
        data.setdefault("verdict", {})["high_risk_paths"] = ["src/auth/**"]
        self._gates_path().write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        self.assertNotIn("new_risk_paths", {t["kind"] for t in posture.check_drift(self.repo)["triggers"]})

    def test_invalid_posture_fails_closed_while_status_stays_zero(self) -> None:
        data = json.loads(self._gates_path().read_text(encoding="utf-8"))
        data["posture"]["preset"] = "yolo"
        self._gates_path().write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        chk = _vr(self.repo, "posture", "check")
        self.assertEqual(chk.returncode, verdict.EXIT_CONFIG, chk.stdout + chk.stderr)
        self.assertIn("preset", chk.stderr)
        st = _vr(self.repo, "status", "--base", "main")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)

    def test_version_and_kit_verify_report_0_10_0(self) -> None:
        self.assertEqual(KIT_VERSION, "0.10.0")
        ver = _vr(KIT_ROOT, "version", "--json")
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        payload = json.loads(ver.stdout)
        self.assertEqual(payload["kit_version"], "0.10.0")
        self.assertIsNotNone(payload["kit_tree_sha256"])

    def test_posture_cli_notes_inactive_features_and_uncovered_risk_paths(self) -> None:
        (self.repo / "src" / "billing").mkdir(exist_ok=True)
        (self.repo / "src" / "billing" / "stripe.py").write_text("pay = 1\n", encoding="utf-8")
        rev = _vr(self.repo, "posture", "review", "--preset", "strict")
        self.assertEqual(rev.returncode, 0, rev.stdout + rev.stderr)
        self.assertIn("risk path(s) not in verdict.high_risk_paths", rev.stdout)
        self.assertIn("src/billing/stripe.py", rev.stdout)

        chk = _vr(self.repo, "posture", "check")
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertIn("features (configured): routing=on, post-commit=on", chk.stdout)
        self.assertIn("not yet active locally:", chk.stdout)
        self.assertIn("routing (no routing.jsonl yet)", chk.stdout)
        self.assertIn("post-commit (install via vr hooks install --post-commit)", chk.stdout)


if __name__ == "__main__":
    unittest.main()
