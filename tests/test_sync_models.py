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
            install_into_repo(KIT_ROOT, repo, profile="antigravity", with_sync=True, dry_run=False)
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

    def test_kit_sync_six_decimal_price_is_idempotent_across_reruns(self) -> None:
        fixture = {
            "data": [
                {
                    "id": "google/gemini-4-precision",
                    "name": "Precision",
                    "pricing": {"prompt": "0.00000012345", "completion": "0.00000098765"},
                    "supported_parameters": ["reasoning"],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feed = root / "feed.json"
            feed.write_text(json.dumps(fixture), encoding="utf-8")
            snap = root / "catalog.json"
            gh1 = root / "gh1.txt"
            gh2 = root / "gh2.txt"
            self.assertEqual(sync_models.main(["--source", "json", "--input", str(feed), "--mode", "kit-sync", "--snapshot", str(snap), "--github-output", str(gh1)]), 0)
            self.assertIn("changed=true", gh1.read_text(encoding="utf-8"))
            self.assertEqual(sync_models.main(["--source", "json", "--input", str(feed), "--mode", "kit-sync", "--snapshot", str(snap), "--github-output", str(gh2)]), 0)
            gh2_text = gh2.read_text(encoding="utf-8")
            self.assertIn("changed=false", gh2_text)
            self.assertIn("updated=0", gh2_text)

    def test_benchmark_zero_preserved_and_non_finite_rejected(self) -> None:
        bmap = sync_models._extract_benchmark_map({
            "data": [
                {"model_id": "m/zero", "scores": {"coding_index": 0.0, "coding_score": 88.5, "agentic_index": 0, "intelligence_index": "inf"}}
            ]
        })
        self.assertEqual(bmap["m/zero"]["coding_score"], 0.0)
        self.assertEqual(bmap["m/zero"]["agentic_score"], 0.0)
        self.assertIsNone(bmap["m/zero"]["intelligence_score"])
        self.assertIsNone(sync_models._to_float("inf"))
        self.assertIsNone(sync_models._to_float("-inf"))
        self.assertIsNone(sync_models._to_float("nan"))

    def test_catalog_efforts_type_and_bad_cli_cmd_fail_cleanly_with_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad_eff in ("high", 123, ["high", 1]):
                bad_file = root / "bad.json"
                bad_file.write_text(json.dumps({"models": [{"id": "google/x", "efforts": bad_eff}]}), encoding="utf-8")
                with self.assertRaises(sync_models.SyncError):
                    sync_models.normalize_catalog_payload(json.loads(bad_file.read_text(encoding="utf-8")))
                rc = sync_models.main(["--source", "json", "--input", str(bad_file)])
                self.assertEqual(rc, 3)

            rc_bad_cli = sync_models.main(["--source", "local-cli", "--cli-cmd", 'agy "unclosed'])
            self.assertEqual(rc_bad_cli, 3)

    def test_local_cli_resolves_executable_via_shutil_which(self) -> None:
        from unittest import mock

        captured: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=SAMPLE_AGY_MODELS, stderr="")

        with mock.patch.object(sync_models.shutil, "which", return_value="C:\\bin\\agy.CMD") as which_mock, mock.patch.object(
            sync_models.subprocess, "run", side_effect=fake_run
        ):
            models = sync_models.fetch_models(sync_models._build_parser().parse_args(["--source", "local-cli", "--cli-cmd", "agy models"]))
        which_mock.assert_called_once_with("agy")
        self.assertEqual(captured, [["C:\\bin\\agy.CMD", "models"]])
        self.assertTrue(any(m["id"] == "gemini-4-neon" for m in models))

    def test_windows_quoted_cli_cmd_strips_quotes_and_executes(self) -> None:
        cmd_str = f'"{sys.executable}" -c "print(\'gemini-4-neon-high\')"'
        parsed = sync_models._split_cli_cmd_windows(cmd_str)
        self.assertEqual(parsed, [sys.executable, "-c", "print('gemini-4-neon-high')"])
        with self.assertRaises(sync_models.SyncError):
            sync_models._split_cli_cmd_windows('agy "unclosed')
        if os.name == "nt":
            models = sync_models.fetch_models(
                sync_models._build_parser().parse_args(["--source", "local-cli", "--cli-cmd", cmd_str])
            )
            self.assertEqual([m["id"] for m in models], ["gemini-4-neon"])

    def test_corrupt_snapshot_fails_closed_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feed = root / "feed.json"
            feed.write_text(json.dumps(OPENROUTER_FIXTURE), encoding="utf-8")
            snap = root / "catalog.json"
            bad_content = "{not valid json\n"
            snap.write_text(bad_content, encoding="utf-8")
            rc = sync_models.main([
                "--source", "json", "--input", str(feed), "--mode", "kit-sync", "--snapshot", str(snap),
            ])
            self.assertEqual(rc, 3)
            self.assertEqual(snap.read_text(encoding="utf-8"), bad_content)

            snap.write_text(json.dumps({"schema": "other"}), encoding="utf-8")
            rc_shape = sync_models.main([
                "--source", "json", "--input", str(feed), "--mode", "kit-sync", "--snapshot", str(snap),
            ])
            self.assertEqual(rc_shape, 3)
            self.assertEqual(json.loads(snap.read_text(encoding="utf-8")), {"schema": "other"})

    def test_d16_draft_merges_existing_efforts_and_guards_expires_days_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False)
            prof_path = repo / ".verifyrig" / "profile.yaml"
            prof_path.write_text(
                prof_path.read_text(encoding="utf-8")
                + "\nverifier_strength:\n  gemini-4-neon: {low: light}\n",
                encoding="utf-8",
            )
            res = sync_models.build_d16_model_draft(
                repo, model="gemini-4-neon", rank="high", efforts=["max"], expires_days=90,
            )
            self.assertIn("gemini-4-neon: {low: light, max: high}", res["profile_snippet"])

            rc_overflow = sync_models.main([
                "--mode", "d16-draft", "--repo", str(repo),
                "--model", "gemini-4-neon", "--rank", "high", "--efforts", "high",
                "--expires-days", "999999999",
            ])
            self.assertEqual(rc_overflow, 3)
            rc_empty_eff = sync_models.main([
                "--mode", "d16-draft", "--repo", str(repo),
                "--model", "gemini-5-nova", "--rank", "high", "--efforts", "",
            ])
            self.assertEqual(rc_empty_eff, 3)
            with self.assertRaises(sync_models.SyncError):
                sync_models.build_d16_model_draft(
                    repo, model="gemini-4-neon", rank="high", efforts=["high"], expires_days=0,
                )

    def test_price_per_1m_overflow_returns_none_and_serializes_valid_json(self) -> None:
        self.assertIsNone(sync_models._price_per_1m("1e305"))
        self.assertIsNone(sync_models._price_per_1m("1e308"))
        self.assertIsNone(sync_models._round_price("1e309"))
        self.assertIsNone(sync_models._round_score("1e309"))
        payload = sync_models.normalize_openrouter_models([
            {
                "id": "google/overflow-model",
                "pricing": {"prompt": "1e305", "completion": "0.000002"},
                "supported_parameters": ["reasoning"],
            }
        ])
        self.assertEqual(len(payload), 1)
        self.assertIsNone(payload[0]["prompt_price_per_1m"])
        self.assertEqual(payload[0]["completion_price_per_1m"], 2.0)
        encoded = json.dumps(payload, allow_nan=False)
        self.assertNotIn("Infinity", encoded)

    def test_invalid_url_and_non_string_or_nan_harness_hint_exit_3(self) -> None:
        rc_url = sync_models.main([
            "--mode", "report", "--source", "openrouter", "--models-url", "not-a-url",
        ])
        self.assertEqual(rc_url, 3)

        with tempfile.TemporaryDirectory() as tmp:
            bad_json = Path(tmp) / "bad_catalog.json"
            bad_json.write_text('{"models": [{"id": "google/x", "harness_hint": NaN}]}', encoding="utf-8")
            rc_nan = sync_models.main([
                "--mode", "report", "--source", "json", "--input", str(bad_json),
            ])
            self.assertEqual(rc_nan, 3)

        for bad_hint in (float("nan"), 123):
            with self.assertRaises(sync_models.SyncError):
                sync_models.normalize_catalog_payload({"models": [{"id": "google/x", "harness_hint": bad_hint}]})

    def test_r11_f5_f6_f8_f9_scheme_write_oserror_empty_init_and_existing_after(self) -> None:
        # F5: file:// URL scheme must be rejected (SyncError / exit 3).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "secret.json"
            secret.write_text('{"data": []}', encoding="utf-8")
            file_url = secret.as_uri()
            with self.assertRaises(sync_models.SyncError):
                sync_models._fetch_json(file_url)
            self.assertEqual(
                sync_models.main(["--mode", "report", "--source", "openrouter", "--models-url", file_url]),
                3,
            )
            # R2-F5: Malformed IPv6 URL must raise SyncError / exit 3 (not uncaught ValueError).
            with self.assertRaises(sync_models.SyncError):
                sync_models._fetch_json("http://[invalid")
            self.assertEqual(
                sync_models.main(["--mode", "report", "--source", "openrouter", "--models-url", "http://[invalid"]),
                3,
            )
            # R3-F5: URLs triggering http.client.InvalidURL (spaces / nonnumeric port) must exit 3.
            for bad_url in ("http://example.com/a b", "http://example.com:abc/models"):
                with self.assertRaises(sync_models.SyncError):
                    sync_models._fetch_json(bad_url)
                self.assertEqual(
                    sync_models.main(["--mode", "report", "--source", "openrouter", "--models-url", bad_url]),
                    3,
                )

            # F6: Unwritable/directory output targets must exit 3 (not uncaught OSError).
            feed = root / "feed.json"
            feed.write_text(json.dumps(OPENROUTER_FIXTURE), encoding="utf-8")
            dir_target = root / "is_a_dir"
            dir_target.mkdir()
            self.assertEqual(
                sync_models.main([
                    "--mode", "kit-sync", "--source", "json", "--input", str(feed),
                    "--snapshot", str(dir_target),
                ]),
                3,
            )
            self.assertEqual(
                sync_models.main([
                    "--mode", "kit-sync", "--source", "json", "--input", str(feed),
                    "--snapshot", str(root / "ok_snap.json"),
                    "--report-out", str(dir_target),
                ]),
                3,
            )
            self.assertEqual(
                sync_models.main([
                    "--mode", "kit-sync", "--source", "json", "--input", str(feed),
                    "--snapshot", str(root / "ok_snap2.json"),
                    "--github-output", str(dir_target),
                ]),
                3,
            )

            # F8: Empty catalog initialising a non-existent snapshot must report changed=true.
            empty_feed = root / "empty.json"
            empty_feed.write_text('{"models": []}', encoding="utf-8")
            new_snap = root / "fresh_empty_snap.json"
            gh_out = root / "gh_out.txt"
            rc_init = sync_models.main([
                "--mode", "kit-sync", "--source", "json", "--input", str(empty_feed),
                "--snapshot", str(new_snap), "--github-output", str(gh_out),
            ])
            self.assertEqual(rc_init, 0)
            self.assertTrue(new_snap.is_file())
            self.assertIn("changed=true", gh_out.read_text(encoding="utf-8"))

            # F9: --after on an existing model must validate nonexistent anchors and reposition when valid.
            repo = root / "repo_f9"
            repo.mkdir()
            install_into_repo(KIT_ROOT, repo, profile="antigravity", dry_run=False)
            with self.assertRaises(sync_models.SyncError):
                sync_models.build_d16_model_draft(
                    repo, model="gemini-4-neon", rank="high", efforts=["high"], after="nonexistent-model"
                )
            with self.assertRaises(sync_models.SyncError):
                sync_models.build_d16_model_draft(
                    repo, model="gemini-4-neon", rank="high", efforts=["high"], after="gemini-4-neon"
                )
            reordered = sync_models.build_d16_model_draft(
                repo, model="gemini-4-neon", rank="high", efforts=["high"], after="gemini-4-hydrogen"
            )
            self.assertIn("gemini-4-hydrogen < gemini-4-neon", reordered["profile_snippet"])
            self.assertEqual(
                sync_models.main([
                    "--mode", "d16-draft", "--repo", str(repo),
                    "--model", "gemini-4-neon", "--rank", "high", "--efforts", "high",
                    "--out-draft", str(dir_target),
                ]),
                3,
            )

    def test_fetch_json_blocks_non_http_redirects_and_allows_http_redirect_r4_f3(self) -> None:
        import http.server
        import threading

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/redirect-ftp":
                    self.send_response(302)
                    self.send_header("Location", "ftp://127.0.0.1:1/secret.json")
                    self.end_headers()
                elif self.path == "/redirect-file":
                    self.send_response(302)
                    self.send_header("Location", "file:///etc/passwd")
                    self.end_headers()
                elif self.path == "/redirect-ok":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                elif self.path == "/ok":
                    body = b'{"data": []}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for bad_path, expected_substr in (
                ("/redirect-ftp", "only http and https"),
                ("/redirect-file", "is not allowed"),
            ):
                bad_url = f"http://127.0.0.1:{port}{bad_path}"
                with self.assertRaises(sync_models.SyncError) as ctx:
                    sync_models._fetch_json(bad_url)
                msg = str(ctx.exception)
                self.assertTrue(
                    expected_substr in msg or "only http and https" in msg,
                    msg,
                )
                self.assertNotIn("ftp error", msg.lower())
                self.assertEqual(
                    sync_models.main(["--mode", "report", "--source", "openrouter", "--models-url", bad_url]),
                    3,
                )

            ok_url = f"http://127.0.0.1:{port}/redirect-ok"
            self.assertEqual(sync_models._fetch_json(ok_url), {"data": []})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
