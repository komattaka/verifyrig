#!/usr/bin/env python3
"""Antigravity transport: the Gemini-compatible schema, effort/slug pairs, the verifier allow-list.

Recorded behaviour (agy 1.5.4, owner run 2026-12-07) is used as fixtures. No `agy` is called.
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_verdict import KIT_ROOT  # noqa: E402

sys.path.insert(0, str(KIT_ROOT / "scripts"))

from verifyrig import findings, jsonschema_lite, profiles, runner, verdict  # noqa: E402

FORBIDDEN = ("const", "additionalProperties", "pattern", "$schema", "$id", "$defs", "anyOf", "oneOf", "allOf")
DOC: Dict[str, Any] = {
    "schema": "verifyrig/findings@1",
    "patch_id": "a" * 40,
    "verifier": {"tool": "t", "model": "m", "model_family": "f", "tier": "standard"},
    "coverage": {"paths_reviewed": ["a.py"], "categories_checked": ["correctness", "contract"]},
    "findings": [
        {"id": "F1", "status": "CONFIRMED", "category": "correctness", "root_cause": "in-place-sort",
         "path": "a.py", "line": 3, "scenario": "s",
         "repro": {"command": "python3 -m unittest", "exit": 1, "output_excerpt": "x"}},
        {"id": "F2", "status": "PLAUSIBLE", "category": "contract", "root_cause": "x", "path": None, "line": None,
         "scenario": "s"},
    ],
    "summary": "ok",
}


def nodes(node: Any) -> Iterator[Any]:
    """Every schema node (not every dict): the root, each property schema, each items schema."""
    if not isinstance(node, dict):
        return
    yield node
    for sub in (node.get("properties") or {}).values():
        yield from nodes(sub)
    if "items" in node:
        yield from nodes(node["items"])


def requireds(node: Any, where: str = "#") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if not isinstance(node, dict):
        return out
    if "required" in node:
        out[where] = node["required"]
    for name, sub in (node.get("properties") or {}).items():
        out.update(requireds(sub, f"{where}/{name}"))
    if "items" in node:
        out.update(requireds(node["items"], f"{where}/[]"))
    return out


class GeminiSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.strict = findings.load_schema(findings.SCHEMA_FILE)
        self.before = copy.deepcopy(self.strict)
        self.derived = runner.gemini_schema(self.strict)

    def test_every_node_has_a_type_and_nothing_unsupported_remains(self) -> None:
        count = 0
        for node in nodes(self.derived):
            count += 1
            self.assertIsInstance(node.get("type"), str, node)  # no type arrays, no missing type
            for key in node:
                self.assertIn(key, runner._GEMINI_KEEP, node)
            for key in FORBIDDEN:
                self.assertNotIn(key, node)
        self.assertGreater(count, 20)
        self.assertNotIn("$schema", json.dumps(self.derived))

    def test_const_enum_and_nullable_are_translated(self) -> None:
        props = self.derived["properties"]
        self.assertEqual(props["schema"], {"type": "string", "enum": ["verifyrig/findings@1"]})
        self.assertEqual(props["verifier"]["properties"]["tier"]["type"], "string")
        self.assertEqual(props["verifier"]["properties"]["tier"]["enum"], ["light", "standard", "high"])
        item = props["findings"]["items"]["properties"]
        self.assertEqual((item["path"]["type"], item["path"]["nullable"]), ("string", True))
        self.assertEqual((item["line"]["type"], item["line"]["nullable"], item["line"]["minimum"]), ("integer", True, 1))
        self.assertEqual(item["repro"]["properties"]["exit"]["type"], "integer")
        self.assertEqual(item["in_threat_model"]["type"], "boolean")
        self.assertNotIn("nullable", item["id"])
        self.assertIn("regular expression", props["patch_id"]["description"])  # a dropped pattern stays visible

    def test_required_lists_are_preserved(self) -> None:
        strict = requireds(self.strict)
        self.assertGreater(len(strict), 4)
        self.assertEqual(requireds(self.derived), strict)

    def test_the_strict_schema_is_untouched_and_still_decides(self) -> None:
        self.assertEqual(self.strict, self.before)
        self.assertEqual(jsonschema_lite.validate(DOC, self.strict), [])
        bad = copy.deepcopy(DOC)
        bad["patch_id"] = "not-a-patch-id"  # the transport schema dropped the pattern; the strict one rejects it
        bad["verifier"]["extra"] = 1
        self.assertNotEqual(jsonschema_lite.validate(bad, self.strict), [])
        parsed = findings.parse(json.dumps(bad).encode("utf-8"), self.strict)
        self.assertFalse(parsed.valid)

    def test_inference_and_fail_closed_cases(self) -> None:
        g = runner.gemini_schema
        self.assertEqual(g({"const": "x"}), {"type": "string", "enum": ["x"]})
        self.assertEqual(g({"const": True})["type"], "boolean")
        self.assertEqual(g({"enum": [1, 2]})["type"], "integer")
        self.assertEqual(g({"enum": [1, 2.5]})["type"], "number")
        self.assertEqual(g({"type": ["null", "integer"]}), {"type": "integer", "nullable": True})
        self.assertEqual(g({"properties": {"a": {"type": "string"}}})["type"], "object")
        self.assertEqual(g({"items": {"type": "string"}})["type"], "array")
        self.assertEqual(g({"type": "object", "additionalProperties": False, "properties": {}}),
                         {"type": "object", "properties": {}})
        for bad in ({}, {"type": ["string", "integer"]}, {"type": ["null"]}, {"enum": ["a", 1]}, {"$defs": {}, "type": "object"}):
            with self.subTest(bad=bad):
                with self.assertRaises(verdict.ConfigError):
                    g(bad)


class EffortSlugTests(unittest.TestCase):
    def test_a_slug_with_an_effort_suffix_never_yields_a_conflicting_pair(self) -> None:
        r = runner.reconcile_effort
        self.assertEqual(r("gemini-4-neon-medium", "medium"), "medium")
        self.assertEqual(r("gemini-4-neon-medium", None), "medium")  # follows the slug
        self.assertEqual(r("x-xhigh", None), "xhigh")
        self.assertEqual(r("x-max", "max"), "max")
        self.assertEqual(r("my-model-slug", "high"), "high")  # no suffix: the tier's own effort
        self.assertIsNone(r("my-model-slug", None))
        self.assertEqual(r("gpt-6.2-sol", "low"), "low")
        for model, effort in (("gemini-4-neon-medium", "high"), ("gemini-4-hydrogen-low", "medium"), ("x-xhigh", "max")):
            with self.subTest(model=model, effort=effort):
                with self.assertRaises(verdict.ConfigError) as ctx:
                    r(model, effort)
                self.assertIn(model, ctx.exception.message)

    def test_shipped_antigravity_profile_pairs_are_consistent(self) -> None:
        profile = profiles.parse((KIT_ROOT / "profiles" / "antigravity.yaml").read_text(encoding="utf-8"))
        table = profiles.effective_strength(None, profile)
        for name, spec in profile.tiers.items():
            with self.subTest(tier=name):
                base, suffix = profiles.split_effort_suffix(spec["model"])
                self.assertIsNone(suffix, spec)
                self.assertEqual(base, profiles.norm(spec["model"]))
                self.assertEqual(runner.reconcile_effort(spec["model"], spec.get("effort")), spec.get("effort"))
                self.assertIsNotNone(profiles.lookup_rank(table, spec["model"], spec["effort"]), spec)


class AdapterConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = json.loads((KIT_ROOT / "adapters" / "antigravity" / "runner.json").read_text("utf-8"))

    def test_shipped_adapter_opts_in_and_uses_only_valid_flags(self) -> None:
        parsed = runner.parse_runner(self.cfg)
        self.assertEqual((parsed.schema_dialect, parsed.effort_from_slug), ("gemini", True))
        argv = self.cfg["argv"]
        self.assertEqual(argv[argv.index("--settings") + 1], "{settings}")
        self.assertNotIn("--mode", argv)  # `default` is not a mode; the valid ones are accept-edits, auto, plan
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_invalid_opt_in_keys_are_config_errors(self) -> None:
        good = {"tool": "t", "argv": ["x"], "extract": "raw"}
        self.assertEqual(runner.parse_runner(good).schema_dialect, "json-schema")
        self.assertFalse(runner.parse_runner(good).effort_from_slug)
        for extra in ({"schema_dialect": "openapi"}, {"schema_dialect": None}, {"effort_from_slug": "yes"}):
            with self.subTest(extra=extra):
                with self.assertRaises(verdict.ConfigError):
                    runner.parse_runner(dict(good, **extra))

    def test_docs_do_not_mention_the_invalid_mode(self) -> None:
        for rel in ("adapters/antigravity/README.md", "adapters/antigravity/trial_repo.py"):
            text = (KIT_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("--mode default", text, rel)


class VerifierSettingsTests(unittest.TestCase):
    PREFIXES = ["git", "python3", "python", "py", "ls", "cat", "head", "tail", "wc", "grep", "find", "diff"]
    WINDOWS_PREFIXES = ["Get-ChildItem", "Get-Content", "Select-String", "dir", "type"]

    def allow(self, *, include_windows: bool | None = None) -> List[str]:
        raw = runner.verifier_settings(include_windows=include_windows)
        self.assertNotIn("\n", raw)
        data = json.loads(raw)
        self.assertEqual(list(data), ["permissions"])
        self.assertEqual(list(data["permissions"]), ["allow"])
        return data["permissions"]["allow"]

    def test_allow_by_tool_prefix(self) -> None:
        posix_allow = self.allow(include_windows=False)
        self.assertEqual(posix_allow, [f"command({p})" for p in self.PREFIXES])
        win_allow = self.allow(include_windows=True)
        self.assertEqual(win_allow, [f"command({p})" for p in (self.PREFIXES + self.WINDOWS_PREFIXES)])
        for rule in posix_allow + win_allow:
            for bad in ("unsandboxed", "--dangerously", "*", ";", "&", "|", "$("):
                self.assertNotIn(bad, rule)
        self.assertNotIn("read_file", posix_allow)  # no bare read_file

    def test_read_rule_for_the_temp_dir_only(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            raw = runner.verifier_settings([tmp])
            allow = json.loads(raw)["permissions"]["allow"]
            self.assertIn(f"read_file({tmp})", allow)
            self.assertIn(f"read_file({tmp.resolve()})", allow)
            reads = [r for r in allow if r.startswith("read_file")]
            self.assertTrue(all(r.startswith("read_file(") and r.endswith(")") and "*" not in r for r in reads), reads)
            self.assertNotIn("read_file", allow)  # never a bare tool
            self.assertNotIn(str(KIT_ROOT), raw)  # no rule for the author repo
        self.assertFalse([r for r in self.allow(include_windows=False) if r.startswith(("read_file", "unsandboxed"))])  # none without read_dirs

    def test_write_rule_for_the_probe_dir_only(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / ".verifyrig-probe"
            probe.mkdir()
            allow = json.loads(runner.verifier_settings([], [probe]))["permissions"]["allow"]
            self.assertIn(f"write_file({probe})", allow)
            self.assertIn(f"write_file({probe.resolve()})", allow)
            writes = [r for r in allow if r.startswith("write_file")]
            self.assertTrue(all(r.endswith(".verifyrig-probe)") for r in writes), writes)
            self.assertTrue(all("*" not in r for r in writes), writes)
            self.assertNotIn("write_file", allow)  # never a bare tool
            self.assertNotIn(f"write_file({Path(td)})", allow)  # nothing covers the clone root
            self.assertNotIn(f"write_file({Path(td).resolve()})", allow)
        self.assertFalse([r for r in self.allow(include_windows=False) if r.startswith("write_file")])  # none without write_dirs

    def test_placeholder_substitution_does_not_rescan_the_json(self) -> None:
        raw = runner.verifier_settings()
        out = runner.render_argv(["agy", "--settings", "{settings}"], {"settings": raw})
        self.assertEqual(out[2], raw)


if __name__ == "__main__":
    unittest.main()
