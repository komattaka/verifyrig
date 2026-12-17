#!/usr/bin/env python3
"""Tests for scripts/sync_models.py (pluggable model catalog sync & D16 draft helper)."""

from __future__ import annotations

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
sys.path.insert(0, str(KIT_ROOT / "templates"))

import sync_models  # noqa: E402
from install_into_repo import install_into_repo  # noqa: E402
from verifyrig import decisions, profiles, verdict  # noqa: E402

SAMPLE_AGY_MODELS = """\
Fetching available models...
gemini-4-neon-high\tGemini 4 Neon (High)
gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)
gemini-4-neon-medium\tGemini 4 Neon (Medium)
gemini-4-neon-low\tGemini 4 Neon (Low)
gemini-4-carbon-medium\tGemini 4 Carbon (Medium)
gemini-4-carbon-high\tGemini 4 Carbon (High)
gemini-4-carbon-low\tGemini 4 Carbon (Low)
gemini-pro-orchestrator\tOrchestrator (Carbon)
claude-opus-5-5-low\tClaude Opus 5.5 (Low)
claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)
claude-opus-5-5-high\tClaude Opus 5.5 (High)
"""

OPENROUTER_FIXTURE = {
    "data": [
        {
            "id": "google/gemini-4-neon",
            "name": "Google: Gemini 4 Neon",
            "pricing": {"prompt": "0.00000125", "completion": "0.000005"},
            "supported_parameters": ["tools", "reasoning"],
            "benchmarks": {"coding_index": 78.4, "agentic_index": 74.1, "intelligence_index": 76.2},
        },
        {
            "id": "anthropic/claude-opus-5.5",
            "name": "Anthropic: Claude Opus 5.5",
            "pricing": {"prompt": "0.000005", "completion": "0.000025"},
            "supported_parameters": ["tools", "include_reasoning"],
        },
        {
            "id": "meta-llama/llama-4-scout",
            "name": "Meta: Llama 4 Scout",
            "pricing": {"prompt": "0.0000002", "completion": "0.0000006"},
            "supported_parameters": ["tools"],
        },
    ]
}


class SyncModelsTests(unittest.TestCase):
    def test_openrouter_fixture_normalization_and_provider_filter(self) -> None:
        models = sync_models.normalize_openrouter_models(
            OPENROUTER_FIXTURE,
            providers={"google", "anthropic"},
        )
        self.assertEqual([m["id"] for m in models], ["anthropic/claude-opus-5.5", "google/gemini-4-neon"])
        neon = models[1]
        self.assertEqual(neon["provider"], "google")
        self.assertEqual(neon["harness_hint"], "antigravity")
        self.assertEqual(neon["efforts"], ["low", "medium", "high"])
        self.assertEqual(neon["coding_score"], 78.4)
        self.assertEqual(neon["prompt_price_per_1m"], 1.25)
        self.assertEqual(neon["completion_price_per_1m"], 5.0)

    def test_local_cli_parser_collapses_effort_suffixes(self) -> None:
        parsed = sync_models.parse_local_cli_models(SAMPLE_AGY_MODELS, harness="antigravity")
        by_id = {m["id"]: m for m in parsed}
        self.assertEqual(by_id["gemini-4-neon"]["efforts"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(by_id["gemini-4-neon"]["name"], "Gemini 4 Neon")
        self.assertEqual(by_id["gemini-4-carbon"]["efforts"], ["low", "medium", "high"])
        self.assertEqual(by_id["claude-opus-5-5"]["efforts"], ["low", "medium", "high"])
        self.assertEqual(by_id["gemini-pro-orchestrator"]["efforts"], [])

    def test_kit_sync_detects_delta_writes_snapshot_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feed = root / "feed.json"
            feed.write_text(json.dumps(OPENROUTER_FIXTURE), encoding="utf-8")
            snap = root / "model-catalog.json"
            report = root / "report.md"
            gh_out = root / "gh_output.txt"

            rc1 = sync_models.main([
                "--source", "json",
                "--input", str(feed),
                "--providers", "google,anthropic",
                "--mode", "kit-sync",
                "--snapshot", str(snap),
                "--report-out", str(report),
                "--github-output", str(gh_out),
            ])
            self.assertEqual(rc1, 0)
            self.assertTrue(snap.is_file())
            self.assertTrue(report.is_file())
            self.assertIn("changed=true", gh_out.read_text(encoding="utf-8"))
            self.assertIn("Added Models", report.read_text(encoding="utf-8"))
            snap_doc = json.loads(snap.read_text(encoding="utf-8"))
            self.assertEqual(snap_doc["schema"], sync_models.CATALOG_SCHEMA)
            self.assertEqual(len(snap_doc["models"]), 2)

            # Second run with identical catalog reports changed=false and leaves snapshot models intact
            gh_out2 = root / "gh_output2.txt"
            rc2 = sync_models.main([
                "--source", "json",
                "--input", str(feed),
                "--providers", "google,anthropic",
                "--mode", "kit-sync",
                "--snapshot", str(snap),
                "--github-output", str(gh_out2),
            ])
            self.assertEqual(rc2, 0)
            self.assertIn("changed=false", gh_out2.read_text(encoding="utf-8"))

    def test_d16_draft_mode_produces_valid_decision_that_approves_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False)
            self.assertTrue((repo / ".verifyrig" / "scripts" / "sync_models.py").is_file())

            draft_path = Path(tmp) / "draft.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(repo / ".verifyrig" / "scripts" / "sync_models.py"),
                    "--mode", "d16-draft",
                    "--repo", str(repo),
                    "--model", "gemini-5-nova",
                    "--rank", "high",
                    "--efforts", "high,xhigh",
                    "--out-draft", str(draft_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(draft_path.is_file())
            self.assertIn("gemini-5-nova: {high: high, xhigh: high}", proc.stdout)

            # Confirm draft using decisions.make_record + append_record (simulating terminal human confirm)
            draft = json.loads(draft_path.read_text(encoding="utf-8"))
            rec, _ = decisions.make_record(draft, decisions.utc_now())
            stored = decisions.append_record(repo, rec)

            # Apply the snippet + confirmed decision id to .verifyrig/profile.yaml
            prof_path = repo / ".verifyrig" / "profile.yaml"
            text = prof_path.read_text(encoding="utf-8")
            snippet = (
                "model_order: gemini-4-hydrogen < gemini-4-carbon < gemini-4-neon < gemini-5-nova\n"
                "verifier_strength:\n"
                "  gemini-5-nova: {high: high, xhigh: high}\n"
                f"verifier_strength_decision: {stored['id']}\n"
            )
            prof_path.write_text(text + "\n" + snippet, encoding="utf-8")
            parsed = profiles.load(repo)
            self.assertIsNotNone(parsed)

            check_doc = {
                "required_tier": "high",
                "verifier": {
                    "tool": "antigravity", "model": "gemini-5-nova", "model_family": "gemini",
                    "tier": "high", "effort": "xhigh", "attested_by": "self",
                },
                "author": {
                    "tool": "antigravity", "model": "gemini-5-nova", "model_family": "gemini",
                    "tier": "high", "effort": "xhigh",
                },
                "runner": None,
                "earlier_authors": [],
            }
            with os.scandir(repo):
                pass
            self.assertEqual(verdict.strength_problems(repo, check_doc), [])


if __name__ == "__main__":
    unittest.main()
