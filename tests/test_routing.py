#!/usr/bin/env python3
"""v0.7 measured routing, rollout step 1: `vr routing assign|link|escape|check` and the round telemetry line."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from install_into_repo import render_gitignore  # noqa: E402
from test_verdict import RepoCase, _finding  # noqa: E402
from verifyrig import gates, patchid, routing, verdict  # noqa: E402

PATHS = ["src/rate.py", "src/extra.py", ".verifyrig/.gitignore",
         ".github/workflows/ci.yml"]
STORE = Path(".verifyrig") / "telemetry" / "routing.jsonl"
BRIEF = """# Brief
- **Goal**: add the rate helper
- **Scope**: `src/rate.py`, `tests/` and `docs/x.md`
- **Tier**: standard
"""


class RoutingCase(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.write(".verifyrig/.gitignore", render_gitignore("local").encode("utf-8"))
        self.write("src/extra.py", b"y = 2\n")  # two files exceed verdict.small: required tier standard
        self.commit("second file")
        self.gate()
        self.brief = self.out / "brief.md"
        self.brief.write_text(BRIEF, encoding="utf-8")

    # ---- helpers

    def lines(self) -> List[Dict[str, Any]]:
        path = self.repo / STORE
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def assign(self, *extra: str, brief: Optional[Path] = None) -> Any:
        return self.vr("routing", "assign", "--brief", str(brief or self.brief), "--role", "execution",
                       "--base", "main", *extra)

    def record(self, effort: str = "medium", items: Optional[List[Dict[str, Any]]] = None, *extra: str) -> Any:
        doc = json.loads(self.findings_file(items, paths=PATHS).read_text(encoding="utf-8"))
        path = self.out / "r.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return self.vr("verdict", "record", "--from", str(path), "--author-tool", "fake", "--author-model", "sonnet",
                       "--author-tier", "standard", "--author-effort", "medium", "--verifier-effort", effort,
                       "--base", "main", *extra)

    def check(self) -> Any:
        return self.vr("routing", "check")


class AssignTests(RoutingCase):
    def test_assign_prints_and_records_the_profile_mapping(self) -> None:
        proc = self.assign()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        out = self.out_text(proc)
        self.assertIn("model: sonnet", out)
        self.assertIn("effort: medium", out)
        self.assertIn("exploration: false", out)
        (line,) = self.lines()
        self.assertEqual(line["kind"], "assign")
        self.assertEqual(line["assigned"], {"model": "sonnet", "effort": "medium"})
        self.assertEqual(line["role"], "execution")
        self.assertEqual(line["harness"], "claude-code")
        self.assertFalse(line["exploration"])
        self.assertEqual(line["area"], ["docs", "src", "tests"])
        self.assertEqual(line["task_class"], "unknown")
        self.assertRegex(line["harness_sha256"], r"^[0-9a-f]{64}$")
        self.assertIn(f"change_id: {line['change_id']}", out)
        self.assertRegex(line["change_id"], r"^[0-9a-f]{16}$")
        self.assertNotIn("add the rate helper", (self.repo / STORE).read_text(encoding="utf-8"))  # ids only
        self.assertEqual(self.check().returncode, 0)

    def test_assign_is_idempotent_and_json_is_machine_readable(self) -> None:
        first = self.assign("--json")
        second = self.assign("--json")
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(json.loads(first.stdout)["change_id"], self.lines()[0]["change_id"])
        # a trailing-space or CRLF difference is the same brief; a different brief is a different change
        same = self.out / "same.md"
        same.write_bytes(BRIEF.replace("\n", "  \r\n").encode("utf-8"))
        self.assertEqual(self.assign("--json", brief=same).stdout, first.stdout)
        other = self.out / "other.md"
        other.write_text(BRIEF.replace("rate helper", "other helper"), encoding="utf-8")
        self.assertNotEqual(json.loads(self.assign("--json", brief=other).stdout)["change_id"],
                            json.loads(first.stdout)["change_id"])
        self.assertEqual(len(self.lines()), 2)

    def test_the_change_id_depends_on_the_base(self) -> None:
        a = routing.change_id_for(BRIEF, "a" * 40)
        self.assertEqual(a, routing.change_id_for(BRIEF + "\n\n", "a" * 40))
        self.assertNotEqual(a, routing.change_id_for(BRIEF, "b" * 40))

    def test_area_and_task_class(self) -> None:
        none = self.out / "none.md"
        none.write_text("# Brief\n- **Goal**: x\n", encoding="utf-8")
        self.assertEqual(json.loads(self.assign("--json", "--task-class", "bugfix", brief=none).stdout)["area"], ["unknown"])
        self.assertEqual(self.lines()[0]["task_class"], "bugfix")
        proc = self.assign("--task-class", "wizardry")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("--task-class must be one of", self.out_text(proc))

    def test_brief_area_ignores_globstar_and_wildcards(self) -> None:
        self.assertEqual(routing.brief_area("# Brief\n- **Scope**: `**/*.ts`\n"), ["unknown"])
        self.assertEqual(routing.brief_area("# Brief\n- **Scope**: `**`\n"), ["unknown"])
        self.assertEqual(routing.brief_area("# Brief\n- **Scope**: `*/*.ts`, `src*/a.py`\n"), ["unknown"])
        self.assertEqual(routing.brief_area("# Brief\n- **Scope**: `**/*.ts`, `src/**/*.ts`\n"), ["src"])

    def test_assign_needs_a_readable_brief_and_a_profile(self) -> None:
        proc = self.assign(brief=self.out / "missing.md")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertEqual(self.lines(), [])
        (self.repo / ".verifyrig" / "profile.yaml").unlink()
        proc = self.assign()
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("no installed profile", self.out_text(proc))

    def test_harness_sha256_tracks_harness_edits_and_accepts_legacy_assign_lines(self) -> None:
        d1 = routing.harness_digest(self.repo)
        self.write(".verifyrig/AGENTS.md", b"# edited harness\n")
        d2 = routing.harness_digest(self.repo)
        self.assertNotEqual(d1, d2)
        schema = routing.load_schema()
        legacy_assign = {
            "schema": routing.SCHEMA_ID, "kind": "assign", "created_at": "2026-01-01T00:00:00Z",
            "prev_sha256": "0" * 64, "change_id": "a" * 16, "role": "execution", "task_class": "bugfix",
            "area": ["src"], "brief_sha256": "b" * 64, "base_sha": None,
            "assigned": {"model": "sonnet", "effort": "medium"}, "harness": "claude-code", "exploration": False,
        }
        self.assertEqual(routing.validate_record(legacy_assign, schema), [])

    def test_brief_area_ignores_code_expressions_and_flags(self) -> None:
        noisy = (
            "# Brief\n"
            '- **Goal**: test filter\n'
            '- **Scope**: `allow_spinning="0"`, `max_abs_diff = 0.00e+00`, `--fast`, `.`, `src/rate.py`, `tests/`\n'
        )
        self.assertEqual(routing.brief_area(noisy), ["src", "tests"])
        expr_only = (
            "# Brief\n"
            '- **Goal**: test fallback\n'
            '- **Scope**: `allow_spinning="0"`, `max_abs_diff = 0.00e+00`\n'
        )
        self.assertEqual(routing.brief_area(expr_only), ["unknown"])
        mixed_fallback = (
            "# Brief\n"
            '- **Goal**: test slash fallback\n'
            '- **Scope**: `allow_spinning="0"` in frontend/app.tsx\n'
        )
        self.assertEqual(routing.brief_area(mixed_fallback), ["frontend"])


class RoundTests(RoutingCase):
    def test_a_recorded_verdict_appends_a_round_line_bound_to_the_assignment(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        proc = self.record(items=[_finding(status="PLAUSIBLE", path="src/rate.py", line=1)])
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        assign, rnd = self.lines()
        self.assertEqual(rnd["kind"], "round")
        self.assertEqual(rnd["change_id"], assign["change_id"])
        self.assertEqual(rnd["round"], 1)
        self.assertEqual(rnd["verdict"], "PASS")
        self.assertEqual((rnd["confirmed"], rnd["plausible"]), (0, 1))
        self.assertEqual(rnd["author"], {"model": "sonnet", "effort": "medium"})
        self.assertEqual(rnd["attested_by"], "self")
        self.assertEqual(rnd["cost"], {"source": "unknown", "usd": None})  # never 0
        raw = (self.repo / ".verifyrig" / "verdicts" / f"{rnd['patch_id']}.json").read_bytes()
        self.assertEqual(rnd["verdict_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(rnd["prev_sha256"], hashlib.sha256((self.repo / STORE).read_bytes().split(b"\n")[0]).hexdigest())
        self.assertEqual(self.check().returncode, 0)

    def test_without_an_assignment_the_change_id_is_null(self) -> None:
        self.assertEqual(self.record().returncode, 0)
        (rnd,) = self.lines()
        self.assertIsNone(rnd["change_id"])
        self.assertEqual(self.check().returncode, 0)

    def test_cost_is_recorded_as_given_and_validated(self) -> None:
        proc = self.record("medium", None, "--cost-usd", "0.42", "--cost-source", "reported")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual(self.lines()[0]["cost"], {"source": "reported", "usd": 0.42})
        for args in (("--cost-usd", "1"), ("--cost-source", "reported"), ("--cost-usd", "-1", "--cost-source", "estimated"),
                     ("--cost-usd", "1", "--cost-source", "guess")):
            with self.subTest(args):
                bad = self.record("medium", None, *args)
                self.assertNotEqual(bad.returncode, 0)
                self.assertEqual(len(self.lines()), 1)
        zero = self.record("medium", None, "--cost-usd", "0", "--cost-source", "estimated")
        self.assertEqual(zero.returncode, 0, self.out_text(zero))
        self.assertEqual(self.lines()[1]["cost"], {"source": "estimated", "usd": 0.0})

    def test_a_telemetry_write_failure_never_changes_the_verdict(self) -> None:
        (self.repo / ".verifyrig" / "telemetry").write_text("in the way", encoding="utf-8")  # mkdir/open fails
        proc = self.record()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn("routing telemetry not written", proc.stderr.decode("utf-8"))
        doc = json.loads(next((self.repo / ".verifyrig" / "verdicts").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(doc["verdict"], "PASS")

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs permission bits")
    def test_a_missed_round_line_is_found_by_check(self) -> None:
        self.assertEqual(self.record().returncode, 0)
        path = self.repo / STORE
        path.chmod(stat.S_IRUSR | stat.S_IRGRP)  # the next append fails
        try:
            self.write("src/extra.py", b"y = 3\n")
            self.commit("another change")
            self.gate()
            proc = self.record()
            self.assertEqual(proc.returncode, 0, self.out_text(proc))  # the verdict is unaffected
            self.assertIn("routing telemetry not written", proc.stderr.decode("utf-8"))
        finally:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        chk = self.check()
        self.assertEqual(chk.returncode, 1, self.out_text(chk))
        self.assertIn("recorded without a telemetry round line", self.out_text(chk))


class CheckTests(RoutingCase):
    def test_no_store_is_fine(self) -> None:
        proc = self.check()
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn("no telemetry yet", self.out_text(proc))

    def test_a_tampered_line_breaks_the_chain(self) -> None:
        self.assign()
        self.record()
        path = self.repo / STORE
        first, second = path.read_bytes().split(b"\n")[:2]
        # edit a field of line 1 in place: not in canonical form or the next prev_sha256 no longer matches
        path.write_bytes(first.replace(b'"role":"execution"', b'"role":"reasoning"') + b"\n" + second + b"\n")
        proc = self.check()
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("prev_sha256 does not match line 1", self.out_text(proc))
        # a deleted first line
        path.write_bytes(second + b"\n")
        proc = self.check()
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("prev_sha256 is not the genesis value", self.out_text(proc))
        # a reformatted line, and a truncated tail
        path.write_bytes(json.dumps(json.loads(first), indent=1).encode("utf-8") + b"\n")
        self.assertEqual(self.check().returncode, 2)
        path.write_bytes(first)
        self.assertIn("newline", self.out_text(self.check()))

    def test_an_invalid_line_is_refused_and_a_broken_store_is_never_appended_to(self) -> None:
        self.assign()
        path = self.repo / STORE
        path.write_bytes(path.read_bytes().replace(b'"exploration":false', b'"exploration":"no"'))
        proc = self.check()
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("invalid line", self.out_text(proc))
        before = path.read_bytes()
        record = self.record()
        self.assertEqual(record.returncode, 0, self.out_text(record))  # the verdict is still recorded
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("routing telemetry not written", record.stderr.decode("utf-8"))
        esc = self.vr("routing", "escape", "--change-id", "0" * 16, "--source", "audit", "--ref", "x")
        self.assertEqual(esc.returncode, 2, self.out_text(esc))

    def test_an_edited_verdict_no_longer_matches_its_round_line(self) -> None:
        self.record()
        verdict_file = next((self.repo / ".verifyrig" / "verdicts").glob("*.json"))
        doc = json.loads(verdict_file.read_text(encoding="utf-8"))
        doc["summary"] = "edited"
        verdict_file.write_text(json.dumps(doc), encoding="utf-8")
        proc = self.check()
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        self.assertIn("verdict_sha256 does not match", self.out_text(proc))
        verdict_file.unlink()
        self.assertIn("is missing", self.out_text(self.check()))

    def test_a_missing_gitignore_line_is_reported(self) -> None:
        self.record()
        (self.repo / ".verifyrig" / ".gitignore").write_text("run/\nverdicts/\n", encoding="utf-8")
        proc = self.check()
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        self.assertIn(".gitignore", self.out_text(proc))

    def test_committed_storage_needs_no_ignore_line_and_does_not_move_the_patch_id(self) -> None:
        self.write(".verifyrig/gates.json", b'{"quality_gate_commands": [], "verdict": {"storage": "committed"}}\n')
        self.write(".verifyrig/.gitignore", render_gitignore("committed").encode("utf-8"))
        self.assertNotIn("telemetry", render_gitignore("committed"))
        self.commit("committed storage")
        self.gate()
        before = self.patch_id()
        self.record()
        self.assertEqual(self.check().returncode, 0)
        self.commit("commit the telemetry")
        self.assertTrue(self.git("ls-files", str(STORE)))
        self.assertEqual(self.patch_id(), before)


class StoreExclusionTests(RoutingCase):
    """Only the exact store file, as a regular file, is exempt from the patch-id and the clean-tree rule."""

    def setUp(self) -> None:
        super().setUp()
        self.write(".verifyrig/.gitignore", render_gitignore("committed").encode("utf-8"))  # telemetry/ not ignored
        self.commit("committed storage")

    def dirty(self) -> List[str]:
        return gates.tree_dirty_paths(self.repo, staged_scope=False)

    def test_the_store_file_is_exempt_but_a_rename_into_it_shows_the_original(self) -> None:
        self.write(".verifyrig/telemetry/routing.jsonl", b"{}\n")
        self.assertEqual(self.dirty(), [])
        (self.repo / ".verifyrig" / "telemetry" / "routing.jsonl").unlink()
        self.git("mv", "src/other.py", ".verifyrig/telemetry/routing.jsonl")
        self.assertIn("src/other.py", self.dirty())
        proc = self.vr("gate", "--full", "--base", "main")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        self.assertIn("src/other.py", self.out_text(proc))

    def test_a_rename_or_copy_into_another_telemetry_path_is_dirty(self) -> None:
        (self.repo / ".verifyrig" / "telemetry").mkdir(parents=True, exist_ok=True)
        self.git("mv", "src/other.py", ".verifyrig/telemetry/other.py")
        dirty = self.dirty()
        self.assertIn(".verifyrig/telemetry/other.py", dirty)
        self.assertIn("src/other.py", dirty)
        proc = self.vr("gate", "--full", "--base", "main")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))

    def test_any_other_path_under_telemetry_is_dirty_and_part_of_the_patch(self) -> None:
        before = self.patch_id()
        self.write(".verifyrig/telemetry/notes.json", b"{}\n")
        self.assertEqual(self.dirty(), [".verifyrig/telemetry/notes.json"])
        self.commit("other telemetry file")
        self.assertNotEqual(self.patch_id(), before)

    def test_a_store_that_is_a_symlink_or_a_directory_is_dirty_and_part_of_the_patch(self) -> None:
        if os.name == "nt":
            self.skipTest("symlinks")
        before = self.patch_id()
        store = self.repo / STORE
        store.parent.mkdir(parents=True, exist_ok=True)
        store.symlink_to("../../src/other.py")
        self.assertEqual(self.dirty(), [".verifyrig/telemetry/routing.jsonl"])
        self.commit("symlink store")
        self.assertNotEqual(self.patch_id(), before)
        stats = verdict.diff_stats(self.repo, patchid.resolve_binding(self.repo, base="main"))
        self.assertIn(".verifyrig/telemetry/routing.jsonl", stats.paths)
        store.unlink()
        self.write(".verifyrig/telemetry/routing.jsonl/inner", b"x\n")  # a directory
        self.assertIn(".verifyrig/telemetry/routing.jsonl/inner", self.dirty())
        self.git("rm", "-q", "--cached", str(STORE))

    def test_a_regular_file_over_a_committed_or_staged_symlink_or_executable_entry_is_dirty(self) -> None:
        if os.name == "nt":
            self.skipTest("symlinks")
        store = self.repo / STORE
        store.parent.mkdir(parents=True, exist_ok=True)
        store.symlink_to("../../src/other.py")
        self.git("add", "-f", str(STORE))
        self.assertIn(".verifyrig/telemetry/routing.jsonl", self.dirty())  # staged symlink
        store.unlink()
        store.write_bytes(b"{}\n")  # a regular file now, but the index entry is still the symlink
        self.assertIn(".verifyrig/telemetry/routing.jsonl", self.dirty())
        self.git("commit", "-q", "-m", "symlink store")  # HEAD holds the symlink; the working tree a regular file
        self.git("reset", "-q")  # the index matches HEAD, so only the HEAD entry is left to see
        self.assertIn(".verifyrig/telemetry/routing.jsonl", self.dirty())
        self.git("rm", "-q", "--cached", str(STORE))
        self.git("commit", "-q", "-m", "drop it")
        self.assertEqual(self.dirty(), [])  # absent in HEAD and the index: exempt again
        self.git("add", "-f", str(STORE))
        self.git("update-index", "--chmod=+x", str(STORE))
        self.assertIn(".verifyrig/telemetry/routing.jsonl", self.dirty())  # an executable index entry
        self.git("update-index", "--chmod=-x", str(STORE))
        self.assertEqual(self.dirty(), [])  # a plain 100644 blob in the index is exempt

    def test_the_regular_store_is_not_counted_in_the_diff_stats(self) -> None:
        self.write(".verifyrig/telemetry/routing.jsonl", b"{}\n")
        self.commit("store")
        stats = verdict.diff_stats(self.repo, patchid.resolve_binding(self.repo, base="main"))
        self.assertNotIn(".verifyrig/telemetry/routing.jsonl", stats.paths)


class IdempotencyTests(RoutingCase):
    def test_assign_with_another_role_refuses(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        proc = self.vr("routing", "assign", "--brief", str(self.brief), "--role", "reasoning", "--base", "main")
        self.assertEqual(proc.returncode, 3, self.out_text(proc))
        self.assertIn("already assigned as role execution", self.out_text(proc))
        self.assertEqual(len(self.lines()), 1)

    def test_append_record_repeats_the_check_under_the_lock(self) -> None:
        change = "a" * 16
        assign = routing._base("assign", change_id=change, role="execution", task_class="unknown", area=["unknown"],
                               brief_sha256="b" * 64, base_sha=None, assigned={"model": "m", "effort": None},
                               harness="h", exploration=False)
        first, created = routing.append_record(self.repo, assign)
        again, created2 = routing.append_record(self.repo, dict(assign, created_at="2030-01-01T00:00:00Z"))
        self.assertEqual((created, created2), (True, False))
        self.assertEqual(first, again)
        with self.assertRaises(routing.RoutingError):
            routing.append_record(self.repo, dict(assign, role="reasoning"))
        esc = routing._base("escape", change_id=change, source="audit", ref="r")
        self.assertTrue(routing.append_record(self.repo, esc)[1])
        self.assertFalse(routing.append_record(self.repo, dict(esc))[1])
        merge = routing._base("merge", change_id=change, patch_id="c" * 40, merged_sha="d" * 40, escape_detection="inactive")
        self.assertTrue(routing.append_record(self.repo, merge)[1])
        self.assertFalse(routing.append_record(self.repo, dict(merge, merged_sha="e" * 40))[1])
        self.assertEqual([r["kind"] for r in self.lines()], ["assign", "escape", "merge"])


class EmptyPatchTests(RoutingCase):
    def test_an_empty_patch_is_never_linked(self) -> None:
        head = self.git("rev-parse", "HEAD")
        base = self.git("rev-parse", "main")
        vdoc = {"scope": "range", "head": head, "base": {"ref": "main", "sha": base}, "patch_id": patchid.EMPTY}
        vpath = self.repo / ".verifyrig" / "verdicts" / "empty.json"
        vpath.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(vdoc).encode("utf-8")
        vpath.write_bytes(raw)
        routing.append_record(self.repo, routing._base(
            "round", change_id=None, round=1, patch_id=patchid.EMPTY, verdict_sha256=hashlib.sha256(raw).hexdigest(),
            verdict="PASS", author={"model": None, "effort": None}, attested_by="self", confirmed=0, plausible=0,
            cost={"source": "unknown", "usd": None}))
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "empty commit")  # its patch-id is `empty`
        proc = self.vr("routing", "link", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual([r["kind"] for r in self.lines()], ["round"])
        # and the candidate scan alone skips an empty commit even when asked for an empty patch-id
        self.assertIsNone(routing.find_merge(self.repo, vdoc, "main"))


class EscapeDetectionTests(RoutingCase):
    def test_only_a_configured_escape_writer_makes_detection_active(self) -> None:
        for line, expected in (
            ("python3 .verifyrig/scripts/vr.py routing escape --change-id X --source audit --ref r", True),
            ("- run: python3 .verifyrig/scripts/vr.py routing escape --change-id X --source revert --ref r", True),
            ("py -3 .verifyrig\\scripts\\vr.py routing escape --change-id X --source audit --ref r", True),
            ("vr routing escape --change-id=X --source=audit --ref r", True),
            ("run: .verifyrig/scripts/vr.py routing escape --change-id X --source audit --ref r || true", True),
            ("python3 vr.py routing escape --help", False),
            ("python3 vr.py routing escape --help || true", False),
            ("python3 vr.py routing escape -h", False),
            ("python3 vr.py routing escape --change-id X --source audit --ref r --help", False),
            ("python3 vr.py routing escape --change-id X", False),  # no --source
            ("python3 vr.py routing escape --source audit", False),  # no --change-id
            ("python3 vr.py routing escape || true", False),
            ("python3 vr.py routing escape; echo --change-id X --source audit", False),  # flags of another command
            ("python3 vr.py routing escape && python3 vr.py routing check --change-id X --source a", False),
            ("# python3 .verifyrig/scripts/vr.py routing escape", False),
            ("echo 'python3 vr.py routing escape'", False),
            ("python3 .verifyrig/scripts/vr.py routing link", False),  # link is not an escape writer
            ("python3 notes.py routing escape", False),
            ("grep -r 'routing escape' docs", False),
            ("python3 vr.py routing check", False),
            ("python3 vr.py routing escapes", False),
            ("run: |", False),
        ):
            with self.subTest(line):
                self.assertEqual(
                    routing.runs_vs_command(line, ("routing", "escape"), routing.ESCAPE_REQUIRED, routing.ESCAPE_REFUSED),
                    expected)

    def test_detection_is_decided_from_configured_commands_not_from_any_mention(self) -> None:
        self.assertFalse(routing.escape_detection_active(self.repo))
        self.write(".github/workflows/ci.yml", b"jobs:\n  v:\n    steps:\n      - run: python3 vr.py routing link\n"
                   b"      # routing escape would go here\n      - run: echo routing escape\n")
        self.write("docs/notes.md", b"run vr routing escape after a revert\n")
        self.assertFalse(routing.escape_detection_active(self.repo))
        self.write(".github/workflows/ci.yml", b"jobs:\n  v:\n    steps:\n      - run: |\n"
                   b"          python3 .verifyrig/scripts/vr.py routing escape --change-id X --source revert --ref r\n")
        self.assertTrue(routing.escape_detection_active(self.repo))
        (self.repo / ".github" / "workflows" / "ci.yml").unlink()
        hook = Path(self.git("rev-parse", "--git-path", "hooks"))
        hook = hook if hook.is_absolute() else self.repo / hook
        hook.mkdir(parents=True, exist_ok=True)
        (hook / "post-merge").write_text("#!/bin/sh\npython3 .verifyrig/scripts/vr.py routing escape --change-id X --source audit --ref r\n")
        self.assertTrue(routing.escape_detection_active(self.repo))

    def test_link_records_inactive_without_a_writer(self) -> None:
        self.write(".github/workflows/ci.yml", b"jobs:\n  v:\n    steps:\n      - run: python3 .verifyrig/scripts/vr.py routing link\n")
        self.commit("ci that only links")
        self.gate()
        self.record()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        self.assertEqual(self.vr("routing", "link", "--base", "main").returncode, 0)
        self.assertEqual(self.lines()[-1]["escape_detection"], "inactive")

    def test_a_help_or_incomplete_escape_line_in_ci_does_not_activate_detection(self) -> None:
        for body in (b"python3 .verifyrig/scripts/vr.py routing escape --help || true",
                     b"python3 .verifyrig/scripts/vr.py routing escape --change-id X",
                     b"python3 .verifyrig/scripts/vr.py routing escape --source audit"):
            self.write(".github/workflows/ci.yml", b"jobs:\n  v:\n    steps:\n      - run: " + body + b"\n")
            with self.subTest(body):
                self.assertFalse(routing.escape_detection_active(self.repo))


class ReviewedFieldTests(RoutingCase):
    def test_a_real_findings_document_is_reviewed_pass_or_fail(self) -> None:
        self.assertEqual(self.record().returncode, 0)
        self.write("src/extra.py", b"y = 3\n")
        self.commit("change")
        self.gate()
        proc = self.record(items=[_finding(status="CONFIRMED", path="src/rate.py", line=1)])
        self.assertEqual(proc.returncode, 1, self.out_text(proc))
        self.assertEqual([(r["verdict"], r["reviewed"]) for r in self.lines()], [("PASS", True), ("FAIL", True)])

    def test_unparseable_findings_are_not_reviewed(self) -> None:
        bad = self.out / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        proc = self.vr("verdict", "record", "--from", str(bad), "--author-tool", "fake", "--author-model", "sonnet",
                       "--author-tier", "standard", "--author-effort", "medium", "--verifier-effort", "medium", "--base", "main")
        self.assertEqual(proc.returncode, 2, self.out_text(proc))
        (line,) = self.lines()
        self.assertEqual((line["verdict"], line["reviewed"], line["confirmed"]), ("INCONCLUSIVE", False, 0))
        self.assertEqual(self.check().returncode, 0)

    def test_a_line_without_the_field_is_still_valid_and_a_non_boolean_is_not(self) -> None:
        schema = routing.load_schema()
        rnd = {"schema": routing.SCHEMA_ID, "kind": "round", "created_at": "2026-01-01T00:00:00Z", "prev_sha256": "0" * 64,
               "change_id": None, "round": 1, "patch_id": "a" * 40, "verdict_sha256": "b" * 64, "verdict": "PASS",
               "author": {"model": None, "effort": None}, "attested_by": "self", "confirmed": 0, "plausible": 0,
               "cost": {"source": "unknown", "usd": None}}
        self.assertEqual(routing.validate_record(rnd, schema), [])
        self.assertEqual(routing.validate_record(dict(rnd, reviewed=True), schema), [])
        self.assertTrue(routing.validate_record(dict(rnd, reviewed="yes"), schema))
        self.assertTrue(routing.validate_record(dict(rnd, kind="escape", change_id="a" * 16, source="audit", ref="x",
                                                     reviewed=True), schema))  # not a round: the field is a stray


class LinkAndEscapeTests(RoutingCase):
    def test_link_records_a_fast_forward_merge_once(self) -> None:
        self.assign()
        self.record()
        proc = self.vr("routing", "link", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual([r["kind"] for r in self.lines()], ["assign", "round"])  # not on main yet
        self.assertIn("0 linked, 1 PASS not on main yet", self.out_text(proc))
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        proc = self.vr("routing", "link", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        merge = self.lines()[-1]
        self.assertEqual(merge["kind"], "merge")
        self.assertEqual(merge["merged_sha"], head)
        self.assertEqual(merge["escape_detection"], "inactive")
        self.assertEqual(merge["change_id"], self.lines()[0]["change_id"])
        self.vr("routing", "link", "--base", "main")
        self.assertEqual(len(self.lines()), 3)  # idempotent
        self.assertEqual(self.check().returncode, 0)

    def test_link_finds_a_squash_merge_and_reports_active_escape_detection(self) -> None:
        self.write(".github/workflows/ci.yml", b"jobs:\n  v:\n    steps:\n      - run: python3 .verifyrig/scripts/vr.py routing escape --change-id X --source audit --ref r\n")
        self.commit("ci")
        self.gate()
        self.record()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "feature")
        self.git("commit", "-q", "-m", "squash")
        squash = self.git("rev-parse", "HEAD")
        self.assertNotEqual(squash, self.git("rev-parse", "feature"))
        proc = self.vr("routing", "link", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        merge = self.lines()[-1]
        self.assertEqual((merge["kind"], merge["merged_sha"], merge["escape_detection"]), ("merge", squash, "active"))

    def test_link_ignores_a_fail_and_a_verdict_that_no_longer_matches(self) -> None:
        self.record(items=[_finding(status="CONFIRMED", path="src/rate.py", line=1)])  # FAIL
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        self.vr("routing", "link", "--base", "main")
        self.assertEqual([r["kind"] for r in self.lines()], ["round"])

    def test_escape_is_recorded_once_and_needs_a_known_change(self) -> None:
        self.assign()
        change = self.lines()[0]["change_id"]
        proc = self.vr("routing", "escape", "--change-id", change, "--source", "revert", "--ref", "pr-12")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.vr("routing", "escape", "--change-id", change, "--source", "revert", "--ref", "pr-12")
        self.assertEqual([r["kind"] for r in self.lines()], ["assign", "escape"])
        esc = self.lines()[1]
        self.assertEqual((esc["source"], esc["ref"]), ("revert", "pr-12"))
        self.vr("routing", "escape", "--change-id", change, "--source", "audit", "--ref", "pr-12")
        self.assertEqual(len(self.lines()), 3)
        unknown = self.vr("routing", "escape", "--change-id", "f" * 16, "--source", "audit", "--ref", "x")
        self.assertEqual(unknown.returncode, 3, self.out_text(unknown))
        bad = self.vr("routing", "escape", "--change-id", change, "--source", "rumour", "--ref", "x")
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(self.check().returncode, 0)


class SchemaTests(unittest.TestCase):
    def test_the_schema_loads_and_rejects_a_stray_field_and_a_zero_unknown_cost(self) -> None:
        schema = routing.load_schema()
        base = {"schema": routing.SCHEMA_ID, "kind": "escape", "created_at": "2026-01-01T00:00:00Z",
                "prev_sha256": "0" * 64, "change_id": "a" * 16, "source": "audit", "ref": "x"}
        self.assertEqual(routing.validate_record(base, schema), [])
        self.assertTrue(routing.validate_record(dict(base, secret="code"), schema))
        self.assertTrue(routing.validate_record(dict(base, role="execution"), schema))  # not an escape field
        rnd = {"schema": routing.SCHEMA_ID, "kind": "round", "created_at": "2026-01-01T00:00:00Z", "prev_sha256": "0" * 64,
               "change_id": None, "round": 1, "patch_id": "a" * 40, "verdict_sha256": "b" * 64, "verdict": "PASS",
               "author": {"model": None, "effort": None}, "attested_by": "self", "confirmed": 0, "plausible": 0,
               "cost": {"source": "unknown", "usd": None}}
        self.assertEqual(routing.validate_record(rnd, schema), [])
        self.assertTrue(routing.validate_record(dict(rnd, cost={"source": "unknown", "usd": 0}), schema))
        self.assertTrue(routing.validate_record(dict(rnd, cost={"source": "reported", "usd": None}), schema))


class ActiveLifecycleAndErgonomicsTests(RoutingCase):
    def test_link_clears_active_and_record_round_detaches_merged_change(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        cid = self.lines()[0]["change_id"]
        self.assertEqual(routing.read_active(self.repo).get("feature"), cid)
        self.assertEqual(self.record().returncode, 0)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        proc = self.vr("routing", "link", "--base", "main")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertIn("cleared active assignment", self.out_text(proc))
        self.assertIn("escape_detection is inactive", self.out_text(proc))
        self.assertEqual(routing.read_active(self.repo), {})

        # Simulate stale active pointer left pointing at the merged change id.
        routing.set_active(self.repo, "main", cid)
        self.write("src/extra.py", b"y = 99\n")
        self.commit("next task without assign")
        self.gate()
        rec_proc = self.record()
        self.assertEqual(rec_proc.returncode, 0, self.out_text(rec_proc))
        self.assertIn("already merged", rec_proc.stderr.decode("utf-8"))
        self.assertIsNone(self.lines()[-1]["change_id"])
        self.assertNotIn("main", routing.read_active(self.repo))

    def test_record_round_detaches_when_prior_pass_already_landed_on_base(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        cid = self.lines()[0]["change_id"]
        self.assertEqual(self.record().returncode, 0)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        # User switched to main and started a new commit without running `vr routing link` or `assign`.
        routing.set_active(self.repo, "feature", cid)
        self.git("checkout", "-q", "feature")
        self.write("src/extra.py", b"y = 42\n")
        self.commit("second task after merge")
        self.gate()
        rec_proc = self.record()
        self.assertEqual(rec_proc.returncode, 0, self.out_text(rec_proc))
        self.assertIn("already landed on base", rec_proc.stderr.decode("utf-8"))
        self.assertIsNone(self.lines()[-1]["change_id"])
        self.assertEqual(routing.read_active(self.repo), {})

    def test_unassigned_round_warns_once_telemetry_is_in_use(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        routing.clear_active_branch(self.repo, "feature")
        rec_proc = self.record()
        self.assertEqual(rec_proc.returncode, 0, self.out_text(rec_proc))
        self.assertIn("no active routing assignment", rec_proc.stderr.decode("utf-8"))
        self.assertIsNone(self.lines()[-1]["change_id"])

    def test_brief_area_handles_write_scope_multiline_and_filters_bare_identifiers(self) -> None:
        self.write("src/mod.py", b"x = 1\n")
        self.write("AGENTS.md", b"# agents\n")
        ws_brief = (
            "# Brief\n"
            "- **Write Scope**:\n"
            "  - `src/mod.py`\n"
            "  - `AGENTS.md`\n"
            "  - `fold_pitch_into_tuning`, `ThreadPoolExecutor`, `queue.SimpleQueue`\n"
            "- **Frozen Contracts**: `docs/never.md`\n"
            "- **Out of scope**: `vendor/lib.py`\n"
        )
        self.assertEqual(routing.brief_area(ws_brief, root=self.repo), ["AGENTS.md", "src"])

        heading_brief = (
            "# Task\n"
            "## Write Scope\n"
            "- `src/`\n"
            "- `NonExistentIdentifier`\n"
            "## Out of scope\n"
            "- `other/dir.py`\n"
            "### Scope freeze\n"
            "- `frozen/file.py`\n"
        )
        self.assertEqual(routing.brief_area(heading_brief, root=self.repo), ["src"])
        # Without root, bare tokens are rejected fail-closed so code identifiers never pollute area.
        self.assertEqual(
            routing.brief_area("- **Scope**: `fold_pitch_into_tuning`, `ThreadPoolExecutor`\n"),
            ["unknown"],
        )

    def test_assign_goal_and_explicit_area_flags(self) -> None:
        p1 = self.vr("routing", "assign", "--goal", "tighten routing active cleanup", "--area", "src/rate.py",
                     "--area", "tests/", "--role", "execution", "--task-class", "bugfix", "--base", "main", "--json")
        self.assertEqual(p1.returncode, 0, self.out_text(p1))
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["area"], ["src", "tests"])
        self.assertEqual(d1["task_class"], "bugfix")
        self.assertNotIn("tighten routing active cleanup", (self.repo / STORE).read_text(encoding="utf-8"))

        # Idempotent repeat with same goal, equivalent normalized areas, and same task_class/base.
        p2 = self.vr("routing", "assign", "--goal", "tighten routing active cleanup", "--area", "tests",
                     "--area", "src/other.py", "--role", "execution", "--task-class", "bugfix", "--base", "main", "--json")
        self.assertEqual(p2.returncode, 0, self.out_text(p2))
        self.assertEqual(json.loads(p2.stdout)["change_id"], d1["change_id"])

        # Different explicit area produces a distinct change_id with its own recorded area.
        p3 = self.vr("routing", "assign", "--goal", "tighten routing active cleanup", "--area", "docs",
                     "--role", "execution", "--task-class", "bugfix", "--base", "main", "--json")
        self.assertEqual(p3.returncode, 0, self.out_text(p3))
        d3 = json.loads(p3.stdout)
        self.assertNotEqual(d3["change_id"], d1["change_id"])
        self.assertEqual(d3["area"], ["docs"])

        # --goal body must not inject task_class or break idempotency with explicit --task-class unknown.
        g_inj = self.vr("routing", "assign", "--goal", "fix parser\ntask_class: bugfix", "--area", "src",
                        "--role", "execution", "--base", "main", "--json")
        self.assertEqual(g_inj.returncode, 0, self.out_text(g_inj))
        g_inj_doc = json.loads(g_inj.stdout)
        self.assertEqual(g_inj_doc["task_class"], "unknown")
        g_inj_rep = self.vr("routing", "assign", "--goal", "fix parser\ntask_class: bugfix", "--area", "src",
                            "--role", "execution", "--task-class", "unknown", "--base", "main", "--json")
        self.assertEqual(g_inj_rep.returncode, 0, self.out_text(g_inj_rep))
        self.assertEqual(json.loads(g_inj_rep.stdout)["change_id"], g_inj_doc["change_id"])

        # Re-running --brief with changed --area or --task-class must fail loudly (exit 3), never ignore.
        b_ok = self.vr("routing", "assign", "--brief", str(self.brief), "--area", "src",
                       "--role", "execution", "--task-class", "bugfix", "--base", "main")
        self.assertEqual(b_ok.returncode, 0, self.out_text(b_ok))
        b_same = self.vr("routing", "assign", "--brief", str(self.brief), "--area", "src",
                         "--role", "execution", "--task-class", "bugfix", "--base", "main")
        self.assertEqual(b_same.returncode, 0, self.out_text(b_same))
        b_diff_area = self.vr("routing", "assign", "--brief", str(self.brief), "--area", "docs",
                              "--role", "execution", "--task-class", "bugfix", "--base", "main")
        self.assertEqual(b_diff_area.returncode, 3, self.out_text(b_diff_area))
        self.assertIn("silently ignored", self.out_text(b_diff_area))
        b_diff_tc = self.vr("routing", "assign", "--brief", str(self.brief), "--area", "src",
                            "--role", "execution", "--task-class", "refactor", "--base", "main")
        self.assertEqual(b_diff_tc.returncode, 3, self.out_text(b_diff_tc))
        self.assertIn("silently ignored", self.out_text(b_diff_tc))

        # Reject invalid --area, empty --goal, and missing/both --brief & --goal.
        for bad_args in (
            ("--goal", "x", "--area", "../escape"),
            ("--goal", "x", "--area", "**/*.py"),
            ("--goal", "x", "--area", "src/*.py"),
            ("--goal", "x", "--area", "src/**/*.py"),
            ("--goal", "   "),
            ("--brief", str(self.brief), "--goal", "both"),
            (),
        ):
            with self.subTest(bad_args):
                bad = self.vr("routing", "assign", "--role", "execution", "--base", "main", *bad_args)
                self.assertEqual(bad.returncode, 3, self.out_text(bad))

    def test_brief_area_handles_bold_colon_and_heading_colon(self) -> None:
        self.assertEqual(routing.brief_area("**Write Scope:**\n- `src/a.py`\n"), ["src"])
        self.assertEqual(routing.brief_area("**Scope:**\n- `src/a.py`\n"), ["src"])
        self.assertEqual(routing.brief_area("## Scope: `src/a.py`\n"), ["src"])
        self.assertEqual(routing.brief_area("## Write Scope:\n\n- `src/a.py`\n"), ["src"])
        self.assertEqual(routing.brief_area("## Scope:\n`src/a.py`\n"), ["src"])
        # Backticked field labels (parallel-scope-lease.md format) and blank-line-separated lists.
        self.assertEqual(routing.brief_area("- `Scope`: `src/app.py`\n"), ["src"])
        self.assertEqual(routing.brief_area("- `Write Scope`: `src/app.py`\n"), ["src"])
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src/app.py`\n"
                "- `Out of scope`: `vendor/lib.py`\n"
                "- `Frozen Contracts`: `docs/api.md`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src/app.py`\n\n"
                "**Out of scope**:\n\n"
                "- `vendor/lib.py`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "**Write Scope**:\n\n"
                "- `src/app.py`\n"
                "- `tests/test_app.py`\n\n"
                "- `vendor/other.py`\n"
            ),
            ["src", "tests"],
        )
        # Non-scope fields inside headings or indented under Write Scope must be excluded.
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src/a.py`\n"
                "- **Out of scope**:\n"
                "  - `vendor/lib.py`\n"
                "- **Frozen Contracts**: `docs/api.md`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "## Scope\n"
                "`src/a.py`\n"
                "Out of scope: `vendor/lib.py`\n"
                "Frozen Contracts: `docs/api.md`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "- **Write Scope**:\n"
                "  - `src/a.py`\n"
                "  - **Out of scope**: `vendor/lib.py`\n"
                "  - **Frozen Contracts**:\n"
                "    - `docs/api.md`\n"
            ),
            ["src"],
        )
        # Bulleted Write Scope must not absorb same-indent sibling bullets; bulleted Out of scope must not drop them.
        self.assertEqual(
            routing.brief_area(
                "- **Write Scope**:\n"
                "  - `src/app.py`\n"
                "- Do NOT touch `vendor/lib.py` or `docs/api.md`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- **Out of scope**:\n"
                "  - `vendor/a.py`\n"
                "- `src/app.py`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "- **Write Scope**:\n"
                "  - `src/app.py`\n"
                "  - **Out of scope**:\n"
                "    - `vendor/a.py`\n"
                "  - `tests/test_app.py`\n"
            ),
            ["src", "tests"],
        )
        # Round 6 regressions: non-bullet Out of scope/Frozen Contracts, root-path bullets with ': desc', Scope:`path`.
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src/app.py`\n"
                "Out of scope:\n"
                "`vendor/lib.py`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src/app.py`\n\n"
                "**Out of scope**:\n\n"
                "`vendor/lib.py`\n"
            ),
            ["src"],
        )
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src/app.py`\n"
                "Frozen Contracts:\n"
                "`docs/api.md`\n"
            ),
            ["src"],
        )
        (self.repo / "tests").mkdir(exist_ok=True)
        self.write("AGENTS.md", b"# agents\n")
        self.write("Makefile", b"all:\n")
        self.assertEqual(
            routing.brief_area(
                "## Write Scope\n"
                "- `src`: core library\n"
                "- `tests`: unit tests\n",
                root=self.repo,
            ),
            ["src", "tests"],
        )
        self.assertEqual(
            routing.brief_area(
                "- **Write Scope**:\n"
                "  - `AGENTS.md`: router\n"
                "  - `Makefile`: build targets\n",
                root=self.repo,
            ),
            ["AGENTS.md", "Makefile"],
        )
        self.assertEqual(routing.brief_area("Scope:`src/app.py`\n"), ["src"])
        self.assertEqual(routing.brief_area("- Write Scope:`src/a.py`, `tests/b.py`\n"), ["src", "tests"])

    def test_prior_pass_on_base_does_not_detach_unmerged_feature_upstream(self) -> None:
        remote = self.out / "remote-f6.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("checkout", "-q", "-b", "feat/login")
        self.write("src/extra.py", b"y = 11\n")
        self.commit("pr commit 1")
        self.gate()
        asg = self.vr("routing", "assign", "--goal", "login pr", "--area", "src", "--role", "execution", "--base", "origin/main", "--json")
        self.assertEqual(asg.returncode, 0, self.out_text(asg))
        cid = json.loads(asg.stdout)["change_id"]
        self.assertEqual(self.record().returncode, 0)
        self.git("push", "-q", "-u", "origin", "feat/login")

        # Incremental commit on the same PR branch verified against @{upstream}=origin/feat/login must stay bound.
        self.write("src/extra.py", b"y = 12\n")
        self.commit("pr commit 2")
        g_proc = self.vr("gate", "--full", "--base", "origin/feat/login")
        self.assertEqual(g_proc.returncode, 0, self.out_text(g_proc))
        pid_info = json.loads(self.vr("patch-id", "--base", "origin/feat/login", "--json").stdout)
        doc = json.loads(self.findings_file(None, paths=PATHS).read_text(encoding="utf-8"))
        doc["patch_id"] = pid_info["patch_id"]
        rpath = self.out / "r-f6.json"
        rpath.write_text(json.dumps(doc), encoding="utf-8")
        proc = self.vr(
            "verdict", "record", "--from", str(rpath),
            "--author-tool", "fake", "--author-model", "sonnet", "--author-tier", "standard",
            "--author-effort", "medium", "--verifier-effort", "medium", "--base", "origin/feat/login",
        )
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        self.assertEqual(self.lines()[-1]["change_id"], cid)
        self.assertEqual(routing.read_active(self.repo).get("feat/login"), cid)

    def test_non_trunk_remote_base_does_not_detach_active_assignment(self) -> None:
        # local-login tracking origin/main pushing without -u to origin/feat/login must NOT detach on --base origin/feat/login.
        remote = self.out / "remote-f1.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("checkout", "-q", "main")
        self.write(".verifyrig/.gitignore", render_gitignore("local").encode("utf-8"))
        self.commit("ensure local gitignore on main")
        self.git("push", "-q", "-u", "origin", "main")

        self.git("checkout", "-q", "-b", "local-login", "--track", "origin/main")
        self.write("src/extra.py", b"y = 21\n")
        self.commit("local-login commit 1")
        g_ll1 = self.vr("gate", "--full", "--base", "origin/main")
        self.assertEqual(g_ll1.returncode, 0, self.out_text(g_ll1))
        asg2 = self.vr("routing", "assign", "--goal", "local login pr", "--area", "src", "--role", "execution", "--base", "origin/main", "--json")
        self.assertEqual(asg2.returncode, 0, self.out_text(asg2))
        cid2 = json.loads(asg2.stdout)["change_id"]
        pid_ll1 = json.loads(self.vr("patch-id", "--base", "origin/main", "--json").stdout)
        doc_ll1 = json.loads(self.findings_file(None, paths=["src/extra.py"]).read_text(encoding="utf-8"))
        doc_ll1["patch_id"] = pid_ll1["patch_id"]
        rpath_ll1 = self.out / "r-ll1.json"
        rpath_ll1.write_text(json.dumps(doc_ll1), encoding="utf-8")
        p_ll1 = self.vr(
            "verdict", "record", "--from", str(rpath_ll1),
            "--author-tool", "fake", "--author-model", "sonnet", "--author-tier", "standard",
            "--author-effort", "medium", "--verifier-effort", "medium", "--base", "origin/main",
        )
        self.assertEqual(p_ll1.returncode, 0, self.out_text(p_ll1))
        self.git("push", "-q", "origin", "local-login:refs/heads/feat/login")
        self.git("fetch", "-q", "origin")

        self.write("src/extra.py", b"y = 22\n")
        self.commit("local-login commit 2")
        g_ll2 = self.vr("gate", "--full", "--base", "origin/feat/login")
        self.assertEqual(g_ll2.returncode, 0, self.out_text(g_ll2))
        pid_ll2 = json.loads(self.vr("patch-id", "--base", "origin/feat/login", "--json").stdout)
        doc_ll2 = json.loads(self.findings_file(None, paths=["src/extra.py"]).read_text(encoding="utf-8"))
        doc_ll2["patch_id"] = pid_ll2["patch_id"]
        rpath_ll2 = self.out / "r-ll2.json"
        rpath_ll2.write_text(json.dumps(doc_ll2), encoding="utf-8")
        p_ll2 = self.vr(
            "verdict", "record", "--from", str(rpath_ll2),
            "--author-tool", "fake", "--author-model", "sonnet", "--author-tier", "standard",
            "--author-effort", "medium", "--verifier-effort", "medium", "--base", "origin/feat/login",
        )
        self.assertEqual(p_ll2.returncode, 0, self.out_text(p_ll2))
        self.assertEqual(self.lines()[-1]["change_id"], cid2)
        self.assertEqual(routing.read_active(self.repo).get("local-login"), cid2)

    def test_post_merge_pass_is_not_linked_and_its_revert_does_not_escape_merged_change(self) -> None:
        self.assertEqual(self.assign().returncode, 0)
        cid1 = self.lines()[0]["change_id"]
        self.assertEqual(self.record().returncode, 0)
        c1 = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        self.assertEqual(self.vr("routing", "link", "--base", "main").returncode, 0)
        self.assertEqual(len([r for r in self.lines() if r["kind"] == "merge"]), 1)

        # Simulate legacy post-merge PASS round (c2) recorded under already-merged cid1.
        self.git("checkout", "-q", "feature")
        self.write("src/extra.py", b"y = 77\n")
        self.commit("unrelated c2")
        c2 = self.git("rev-parse", "HEAD")
        self.gate()
        routing.set_active(self.repo, "feature", cid1)
        # Bypass record_round guard by appending a legacy post-merge round directly.
        p_rec = self.record()
        self.assertEqual(p_rec.returncode, 0, self.out_text(p_rec))
        # Append a legacy post-merge round with cid1 directly to simulate pre-v0.9.1 store data.
        c2_pid = self.lines()[-1]["patch_id"]
        c2_raw = (self.repo / ".verifyrig" / "verdicts" / f"{c2_pid}.json").read_bytes()
        routing.append_record(self.repo, routing._base(
            "round", change_id=cid1, round=2, patch_id="e" * 40,
            verdict_sha256=hashlib.sha256(c2_raw).hexdigest(), verdict="PASS",
            author={"model": "sonnet", "effort": "medium"}, attested_by="self",
            confirmed=0, plausible=0, cost={"source": "unknown", "usd": None}, reviewed=True,
        ))
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        # link_merges must NOT add a duplicate merge under already-merged cid1.
        self.assertEqual(self.vr("routing", "link", "--base", "main").returncode, 0)
        self.assertEqual(len([r for r in self.lines() if r["kind"] == "merge" and r["change_id"] == cid1]), 1)

        # Even if a legacy duplicate merge(cid1, c2) already exists, reverting c2 must NOT escape cid1.
        # Write the legacy duplicate merge directly onto the hash chain since append_record() now deduplicates by change_id.
        store_path = routing.store_path(self.repo)
        st = routing.load_store(self.repo)
        legacy_dup = dict(
            routing._base("merge", change_id=cid1, patch_id="e" * 40, merged_sha=c2, escape_detection="active"),
            prev_sha256=st.head,
        )
        with store_path.open("ab") as fh:
            fh.write((routing.canonical(legacy_dup) + "\n").encode("utf-8"))
        self.git("revert", "--no-edit", c2)
        self.assertEqual(routing.record_revert_escapes(self.repo), [])

        # Verify append_record() deduplicates merges by non-null change_id, while keeping null change_ids distinct.
        dup_rec, dup_created = routing.append_record(self.repo, routing._base(
            "merge", change_id=cid1, patch_id="f" * 40, merged_sha=c2, escape_detection="active",
        ))
        self.assertFalse(dup_created)
        self.assertEqual(dup_rec["change_id"], cid1)
        _, null_c1 = routing.append_record(self.repo, routing._base(
            "merge", change_id=None, patch_id="1" * 40, merged_sha=c1, escape_detection="active",
        ))
        _, null_c2 = routing.append_record(self.repo, routing._base(
            "merge", change_id=None, patch_id="2" * 40, merged_sha=c2, escape_detection="active",
        ))
        self.assertEqual((null_c1, null_c2), (True, True))

        # Reverting the genuine first merge c1 MUST record an escape for cid1.
        self.git("revert", "--no-edit", c1)
        rev_c1 = self.git("rev-parse", "HEAD")
        self.assertEqual(routing.record_revert_escapes(self.repo), [(cid1, rev_c1)])

    def test_vr_version_prints_kit_version_and_digests(self) -> None:
        from verifyrig import KIT_VERSION, kit_manifest

        proc = self.vr("version")
        self.assertEqual(proc.returncode, 0, self.out_text(proc))
        text_out = self.out_text(proc)
        self.assertIn(f"verifyrig {KIT_VERSION}", text_out)
        self.assertIn(f"kit_tree_sha256: {kit_manifest.KIT_TREE_SHA256}", text_out)
        self.assertIn(f"core_tree_sha256: {kit_manifest.CORE_TREE_SHA256}", text_out)
        jproc = self.vr("version", "--json")
        self.assertEqual(jproc.returncode, 0, self.out_text(jproc))
        data = json.loads(jproc.stdout)
        self.assertEqual(data["kit_version"], KIT_VERSION)
        self.assertEqual(data["kit_tree_sha256"], kit_manifest.KIT_TREE_SHA256)
        self.assertEqual(data["core_tree_sha256"], kit_manifest.CORE_TREE_SHA256)
        self.assertRegex(data["kit_tree_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(data["core_tree_sha256"], r"^[0-9a-f]{64}$")

    def test_post_commit_shim_activates_escape_detection_and_records_revert(self) -> None:
        self.assign()
        cid = self.lines()[0]["change_id"]
        self.record()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        merged_sha = self.git("rev-parse", "HEAD")

        # Copying a pre-commit shim to post-commit must NOT fool escape_detection_active.
        hdir = Path(self.git("rev-parse", "--git-path", "hooks"))
        hdir = hdir if hdir.is_absolute() else self.repo / hdir
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "post-commit").write_text("# verifyrig git hook shim v1\nsys.exit(subprocess.call([py, VR, 'hook', 'pre-commit']))\n", encoding="utf-8")
        self.assertFalse(routing.escape_detection_active(self.repo))

        # Commented-out post-commit shim (full-line or inline comment) must NOT activate escape_detection.
        (hdir / "post-commit").write_text(
            "# verifyrig git hook shim v1\n# sys.exit(subprocess.call([py, VR, 'hook', 'post-commit']))\n",
            encoding="utf-8",
        )
        self.assertFalse(routing.escape_detection_active(self.repo))
        (hdir / "post-commit").write_text(
            "# verifyrig git hook shim v1\nx = 1  # subprocess.call([py, VR, 'hook', 'post-commit'])\n",
            encoding="utf-8",
        )
        self.assertFalse(routing.escape_detection_active(self.repo))

        # Installing the real post-commit shim activates escape_detection.
        (hdir / "post-commit").unlink()
        self.assertEqual(self.vr("hooks", "install", "--post-commit").returncode, 0)
        self.assertTrue(routing.escape_detection_active(self.repo))
        self.assertEqual(self.vr("routing", "link", "--base", "main").returncode, 0)
        self.assertEqual(self.lines()[-1]["escape_detection"], "active")

        # Multiple changes sharing the same merged_sha must ALL receive revert escapes.
        cid2 = "2" * 16
        routing.append_record(self.repo, routing._base(
            "assign", change_id=cid2, role="execution", task_class="bugfix", area=["src"],
            brief_sha256="b" * 64, base_sha=merged_sha,
            assigned={"model": "sonnet", "effort": "medium"}, harness="claude-code", exploration=False,
        ))
        routing.append_record(self.repo, routing._base(
            "merge", change_id=cid2, patch_id="d" * 40, merged_sha=merged_sha, escape_detection="active",
        ))

        # Create a revert commit and run record_revert_escapes (idempotent).
        self.git("revert", "--no-edit", merged_sha)
        head_sha = self.git("rev-parse", "HEAD")
        rec1 = routing.record_revert_escapes(self.repo)
        self.assertEqual({c for c, _ in rec1}, {cid, cid2})
        self.assertEqual({s for _, s in rec1}, {head_sha})
        self.assertEqual(routing.record_revert_escapes(self.repo), [])
        esc_cids = {r["change_id"] for r in self.lines() if r["kind"] == "escape" and r["ref"] == head_sha}
        self.assertEqual(esc_cids, {cid, cid2})


if __name__ == "__main__":
    unittest.main()
