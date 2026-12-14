#!/usr/bin/env python3
"""D16 decisions as data: `vr decision add|list|show|active|check` and the gate/brief hooks.

Threat model: the author agent is honest but careless (follows a printed remedy, hand-edits a
file it thinks harmless). A malicious local user is out of scope. What must hold: no silent
create/alter/lower of a human decision by hand-editing, malformed input rejected before write,
a decision record never blocks unrelated work.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

KIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT_ROOT / "scripts"))
sys.path.insert(0, str(KIT_ROOT / "templates"))

from verifyrig import decisions, gates, jsonschema_lite  # noqa: E402
from install_into_repo import install_into_repo, render_gitignore  # noqa: E402
from test_gates import PY, GateCase  # noqa: E402

try:
    import pty
except ImportError:  # Windows
    pty = None  # type: ignore[assignment]

BASE = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)
ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
STORE = ".verifyrig/decisions.jsonl"
AUTO = "\0auto"  # pty_run: type the id suffix shown in the preview, as a human reading the screen would


def draft(statement: str = "keep the parser pure", scope: Sequence[str] = ("src/*.py",), **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "statement": statement,
        "scope": list(scope),
        "source": {"kind": "human-chat", "ref": "chat 2026-12-01", "utterance": "the parser must stay pure"},
    }
    out.update(extra)
    return out


def add_record(root: Path, d: Dict[str, Any], minutes: int = 0, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Write a record through the library (what the confirmed CLI path calls), bypassing only the TTY."""
    record, _ = decisions.make_record(d, now or (BASE + timedelta(minutes=minutes)))
    return decisions.append_record(root, record)


def store_lines(root: Path) -> List[bytes]:
    return (root / STORE).read_bytes().split(b"\n")[:-1]


def write_lines(root: Path, lines: Sequence[bytes]) -> None:
    (root / STORE).write_bytes(b"".join(line + b"\n" for line in lines))


class PlainDir(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="vr-d16-")
        self.addCleanup(shutil.rmtree, self._tmp, True)
        self.root = Path(self._tmp)


class IdTests(unittest.TestCase):
    def test_id_is_deterministic_timestamp_plus_content_hash(self) -> None:
        rec1, _ = decisions.make_record(draft(), BASE)
        rec2, _ = decisions.make_record(draft(), BASE)
        self.assertEqual(rec1, rec2)
        self.assertRegex(rec1["id"], ID_RE)
        self.assertTrue(rec1["id"].startswith("20261201T090000Z-"))
        other, _ = decisions.make_record(draft(statement="keep the parser impure"), BASE)
        self.assertNotEqual(rec1["id"], other["id"])
        self.assertEqual(rec1["id"].split("-")[0], other["id"].split("-")[0])
        later, _ = decisions.make_record(draft(), BASE + timedelta(seconds=1))
        self.assertNotEqual(rec1["id"], later["id"])

    def test_id_is_sha256_over_the_canonical_record_without_id_and_prev(self) -> None:
        import hashlib

        rec, _ = decisions.make_record(draft(), BASE)
        body = {k: v for k, v in rec.items() if k not in ("id", "prev_sha256")}
        expected = hashlib.sha256(decisions.canonical(body).encode()).hexdigest()[:8]
        self.assertTrue(rec["id"].endswith("-" + expected))
        with_prev = dict(rec, prev_sha256="f" * 64)
        self.assertEqual(decisions.compute_id(with_prev), rec["id"])

    def test_only_the_utterance_hash_is_stored(self) -> None:
        import hashlib

        rec, utterance = decisions.make_record(draft(), BASE)
        self.assertEqual(rec["source"]["sha256"], hashlib.sha256(utterance.encode()).hexdigest())
        self.assertNotIn("utterance", rec["source"])
        self.assertNotIn(utterance, json.dumps(rec))

    def test_schema_loads_with_the_lite_validator(self) -> None:
        schema = jsonschema_lite.load_schema(KIT_ROOT / "schemas" / "decision.schema.json")
        self.assertEqual(schema["$id"], "verifyrig/decision@1")


class DraftRejectionTests(PlainDir):
    def assertRejected(self, d: Any, needle: str) -> None:
        with self.assertRaises(decisions.DecisionError) as ctx:
            decisions.make_record(d, BASE)
        self.assertIn(needle, str(ctx.exception))

    def test_malformed_drafts_are_rejected_before_anything_is_written(self) -> None:
        good = draft()
        cases: List[Tuple[Any, str]] = [
            ("not an object", "JSON object"),
            ({k: v for k, v in good.items() if k != "scope"}, "missing required field 'scope'"),
            ({k: v for k, v in good.items() if k != "source"}, "missing required field 'source'"),
            (dict(good, scope=[]), "scope must hold at least one"),
            (dict(good, scope=["/etc/*"]), "normalised"),
            (dict(good, scope=["../x"]), "normalised"),
            (dict(good, scope=["a", "a"]), "duplicate"),
            (dict(good, statement=""), "shorter than 1"),
            (dict(good, statement="two\nlines"), "does not match pattern"),
            (dict(good, statement="x" * 401), "longer than 400"),
            (dict(good, check=[]), "non-empty command list"),
            (dict(good, check="python3 x.py"), "list of strings"),
            (dict(good, check=[""]), "shorter than 1"),
            (dict(good, expires_at="2026-12-05"), "does not match pattern"),
            (dict(good, expires_at="2026-13-45T00:00:00Z"), "not a valid UTC timestamp"),
            (dict(good, expires_at="2026-11-01T00:00:00Z"), "after created_at"),
            (dict(good, supersedes=["nope"]), "does not match pattern"),
            (dict(good, surprise=1), "unknown draft key"),
            (dict(good, id="20261201T090000Z-deadbeef"), "machine field"),
            (dict(good, confirmed_by="human-tty"), "machine field"),
            (dict(good, prev_sha256="0" * 64), "machine field"),
            (dict(good, created_at="2026-12-01T09:00:00Z"), "machine field"),
            (dict(good, source=dict(good["source"], kind="agent")), "must be one of"),
            (dict(good, source={"kind": "human-chat", "ref": "r", "utterance": "u", "sha256": "0" * 64}), "exactly"),
            (dict(good, source={"kind": "human-chat", "ref": "r", "utterance": "  "}), "non-empty quoted words"),
            (dict(good, source={"kind": "human-chat", "ref": "r"}), "exactly"),
        ]
        for bad, needle in cases:
            with self.subTest(needle=needle, bad=str(bad)[:60]):
                self.assertRejected(bad, needle)
        self.assertFalse((self.root / STORE).exists())

    def test_supersede_of_an_unknown_id_is_rejected_at_append(self) -> None:
        rec, _ = decisions.make_record(draft(supersedes=["20261101T000000Z-aaaaaaaa"]), BASE)
        with self.assertRaises(decisions.DecisionError) as ctx:
            decisions.append_record(self.root, rec)
        self.assertIn("unknown id", str(ctx.exception))
        self.assertFalse((self.root / STORE).exists())

    def test_a_tampered_record_is_not_appended(self) -> None:
        rec, _ = decisions.make_record(draft(), BASE)
        rec["statement"] = "something else"
        with self.assertRaises(decisions.DecisionError):
            decisions.append_record(self.root, rec)
        self.assertFalse((self.root / STORE).exists())


class ChainTests(PlainDir):
    def three(self) -> List[Dict[str, Any]]:
        return [
            add_record(self.root, draft("first"), 0),
            add_record(self.root, draft("second"), 1),
            add_record(self.root, draft("third"), 2),
        ]

    def assertBroken(self, line: int, needle: str = "") -> None:
        with self.assertRaises(decisions.StoreError) as ctx:
            decisions.load_store(self.root)
        self.assertEqual(ctx.exception.line, line, str(ctx.exception))
        self.assertIn(needle, str(ctx.exception))

    def test_intact_chain_loads_and_links_each_line_to_the_previous(self) -> None:
        import hashlib

        recs = self.three()
        store = decisions.load_store(self.root)
        self.assertEqual([r["id"] for r in store.records], [r["id"] for r in recs])
        lines = store_lines(self.root)
        self.assertEqual(recs[0]["prev_sha256"], decisions.GENESIS)
        self.assertEqual(recs[1]["prev_sha256"], hashlib.sha256(lines[0]).hexdigest())
        self.assertEqual(recs[2]["prev_sha256"], hashlib.sha256(lines[1]).hexdigest())
        self.assertEqual(store.head, hashlib.sha256(lines[2]).hexdigest())

    def test_edited_line_is_reported_at_its_line(self) -> None:
        self.three()
        lines = store_lines(self.root)
        lines[1] = lines[1].replace(b"second", b"SECOND")
        write_lines(self.root, lines)
        self.assertBroken(2, "id ")

    def test_edit_with_recomputed_id_breaks_the_next_line(self) -> None:
        self.three()
        lines = store_lines(self.root)
        rec = json.loads(lines[1])
        rec["statement"] = "second, weakened"
        rec["id"] = decisions.compute_id(rec)
        lines[1] = decisions.canonical(rec).encode()
        write_lines(self.root, lines)
        self.assertBroken(3, "prev_sha256")

    def test_deleted_middle_line_is_detected(self) -> None:
        self.three()
        lines = store_lines(self.root)
        write_lines(self.root, [lines[0], lines[2]])
        self.assertBroken(2, "deleted or reordered")

    def test_deleted_first_line_is_detected(self) -> None:
        self.three()
        lines = store_lines(self.root)
        write_lines(self.root, lines[1:])
        self.assertBroken(1, "genesis")

    def test_reordered_lines_are_detected(self) -> None:
        self.three()
        lines = store_lines(self.root)
        write_lines(self.root, [lines[0], lines[2], lines[1]])
        self.assertBroken(2, "prev_sha256")

    def test_reformatted_line_is_not_canonical(self) -> None:
        self.three()
        lines = store_lines(self.root)
        lines[0] = json.dumps(json.loads(lines[0]), indent=None).encode()  # same content, spaces added
        write_lines(self.root, lines)
        self.assertBroken(1, "canonical")

    def test_duplicate_key_edit_is_not_canonical(self) -> None:
        self.three()
        lines = store_lines(self.root)
        lines[2] = lines[2][:-1] + b',"statement":"third"}'
        write_lines(self.root, lines)
        self.assertBroken(3, "canonical")

    def test_missing_trailing_newline_empty_line_and_garbage(self) -> None:
        self.three()
        raw = (self.root / STORE).read_bytes()
        (self.root / STORE).write_bytes(raw[:-1])
        self.assertBroken(3, "newline")
        lines = store_lines_from(raw)
        write_lines(self.root, [lines[0], b"", lines[1], lines[2]])
        self.assertBroken(2, "empty line")
        write_lines(self.root, [lines[0], b"not json"])
        self.assertBroken(2, "not valid JSON")

    def test_appended_forged_line_without_chain_is_detected(self) -> None:
        self.three()
        forged, _ = decisions.make_record(draft("forged"), BASE + timedelta(minutes=9))
        forged["prev_sha256"] = decisions.GENESIS
        with open(str(self.root / STORE), "ab") as fh:
            fh.write(decisions.canonical(forged).encode() + b"\n")
        self.assertBroken(4, "prev_sha256")

    def test_supersede_must_reference_an_earlier_record(self) -> None:
        first = add_record(self.root, draft("first"), 0)
        lines = store_lines(self.root)
        rec, _ = decisions.make_record(draft("second", supersedes=[first["id"]]), BASE + timedelta(minutes=1))
        rec["supersedes"] = ["20261201T100000Z-aaaaaaaa"]
        rec["id"] = decisions.compute_id(rec)
        import hashlib

        rec["prev_sha256"] = hashlib.sha256(lines[0]).hexdigest()
        write_lines(self.root, [lines[0], decisions.canonical(rec).encode()])
        self.assertBroken(2, "not an earlier record")

    def test_duplicate_id_is_detected(self) -> None:
        self.three()
        lines = store_lines(self.root)
        import hashlib

        dup = json.loads(lines[0])
        dup["prev_sha256"] = hashlib.sha256(lines[2]).hexdigest()
        write_lines(self.root, lines + [decisions.canonical(dup).encode()])
        self.assertBroken(4, "duplicate id")

    def test_crlf_checkout_is_tolerated(self) -> None:
        self.three()
        raw = (self.root / STORE).read_bytes()
        (self.root / STORE).write_bytes(raw.replace(b"\n", b"\r\n"))
        self.assertEqual(len(decisions.load_store(self.root).records), 3)

    def test_a_broken_store_is_never_appended_to(self) -> None:
        self.three()
        lines = store_lines(self.root)
        write_lines(self.root, [lines[0], lines[2]])
        before = (self.root / STORE).read_bytes()
        with self.assertRaises(decisions.StoreError):
            add_record(self.root, draft("fourth"), 3)
        self.assertEqual((self.root / STORE).read_bytes(), before)


def store_lines_from(raw: bytes) -> List[bytes]:
    return raw.split(b"\n")[:-1]


class ActiveViewTests(PlainDir):
    def test_expired_and_superseded_are_never_active(self) -> None:
        now = BASE + timedelta(days=10)
        old = add_record(self.root, draft("old rule"), 0)
        keep = add_record(self.root, draft("kept rule"), 1)
        short = add_record(
            self.root,
            draft("short-lived rule", expires_at=decisions.fmt_ts(BASE + timedelta(days=1))),
            2,
        )
        new = add_record(self.root, draft("new rule", supersedes=[old["id"]]), 3)
        later = add_record(
            self.root,
            draft("expires later", expires_at=decisions.fmt_ts(BASE + timedelta(days=30))),
            4,
        )
        recs = decisions.load_store(self.root).records
        state = decisions.statuses(recs, now)
        self.assertEqual(state[old["id"]], f"superseded by {new['id']}")
        self.assertEqual(state[short["id"]], "expired")
        self.assertEqual(state[keep["id"]], "active")
        ids = [r["id"] for r in decisions.active_records(recs, now)]
        self.assertEqual(ids, [keep["id"], new["id"], later["id"]])
        text = decisions.render_active(recs, now)
        self.assertIn("kept rule", text)
        self.assertIn("new rule", text)
        self.assertNotIn("old rule", text)
        self.assertNotIn("short-lived", text)
        self.assertNotIn(old["id"], text)
        self.assertNotIn(short["id"], text)
        payload = decisions.active_json(recs, now)
        self.assertEqual(payload["count"], 3)
        self.assertNotIn(old["id"], json.dumps(payload))

    def test_expiry_boundary_and_superseder_expiry_does_not_revive(self) -> None:
        a = add_record(self.root, draft("a"), 0)
        b = add_record(
            self.root, draft("b", supersedes=[a["id"]], expires_at=decisions.fmt_ts(BASE + timedelta(hours=1))), 1
        )
        recs = decisions.load_store(self.root).records
        at_expiry = BASE + timedelta(hours=1)
        self.assertEqual(decisions.active_records(recs, at_expiry - timedelta(seconds=1))[0]["id"], b["id"])
        self.assertEqual(decisions.active_records(recs, at_expiry), [], "expiry instant is exclusive and a expired superseder does not revive a")

    def test_view_is_deterministic_compact_and_ordered_by_created_at(self) -> None:
        add_record(self.root, draft("later created", check=[PY, "-c", "pass"]), 5)
        add_record(self.root, draft("earlier created"), 1)
        recs = decisions.load_store(self.root).records
        now = BASE + timedelta(days=1)
        first = decisions.render_active(recs, now)
        self.assertEqual(first, decisions.render_active(list(recs), now))
        self.assertLess(first.index("earlier created"), first.index("later created"))
        self.assertIn("check: " + PY, first)
        self.assertLessEqual(len(first.splitlines()), decisions.ACTIVE_LINE_BUDGET)

    def test_empty_store_view(self) -> None:
        self.assertIn("(no active decisions)", decisions.render_active([], BASE))

    def test_oversized_view_warns_but_hides_nothing(self) -> None:
        for i in range(70):
            add_record(self.root, draft(f"rule number {i}"), i)
        recs = decisions.load_store(self.root).records
        text = decisions.render_active(recs, BASE + timedelta(days=1))
        self.assertIn("budget", text)
        for i in range(70):
            self.assertIn(f"rule number {i}", text)


class CliCase(GateCase):
    def write_draft(self, repo: Path, d: Any, name: str = "draft.json") -> str:
        path = repo / name
        path.write_text(json.dumps(d), encoding="utf-8")
        return name

    def commit_store(self, repo: Path) -> None:
        self.git(repo, "add", STORE)
        self.git(repo, "commit", "-q", "-m", "decisions")

    def pty_run(self, repo: Path, args: Sequence[str], typed: Optional[str], timeout: float = 30.0) -> Tuple[int, str]:
        """Run vr under a pseudo-terminal (stdin and stdout are TTYs); type ``typed`` at the prompt."""
        argv = [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), *args]
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(str(repo))
                os.execvpe(argv[0], argv, self.env)
            finally:
                os._exit(127)
        out = b""
        sent = typed is None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if not ready:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            if not sent and b"anything else cancels" in out:
                if typed == AUTO:
                    match = re.search(rb"id:\s+[0-9]{8}T[0-9]{6}Z-([0-9a-f]{8})", out)
                    self.assertIsNotNone(match, out)
                    answer = match.group(1)
                else:
                    answer = (typed or "").encode()
                os.write(fd, answer + b"\n")
                sent = True
        else:
            os.kill(pid, signal.SIGKILL)  # our own child
        os.close(fd)
        _, status = os.waitpid(pid, 0)
        return os.WEXITSTATUS(status), out.decode("utf-8", "replace")


class AddRefusalTests(CliCase):
    def test_non_tty_add_is_refused_with_exit_3_and_writes_nothing(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, draft())
        rc, out, err = self.vr(repo, "decision", "add", "--from", name)
        self.assertEqual(rc, 3, (out, err))
        self.assertIn("only a human at a terminal", err)
        self.assertIn("draft is valid", err)
        self.assertFalse((repo / STORE).exists())
        self.assertFalse((repo / ".verifyrig" / "decisions.jsonl").exists())

    def test_non_tty_add_by_flags_is_refused_too(self) -> None:
        repo = self.make_repo()
        rc, out, err = self.vr(
            repo, "decision", "add", "--statement", "s", "--scope", "src/*", "--source-kind", "human-cli",
            "--source-ref", "cli", "--utterance", "u",
        )
        self.assertEqual(rc, 3, (out, err))
        self.assertIn("only a human at a terminal", err)
        self.assertFalse((repo / STORE).exists())

    def test_there_is_no_yes_flag(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, draft())
        rc, out, err = self.vr(repo, "decision", "add", "--from", name, "--yes")
        self.assertEqual(rc, 3)
        self.assertFalse((repo / STORE).exists())

    def test_invalid_draft_is_a_plain_error_and_writes_nothing(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, dict(draft(), id="20261201T090000Z-deadbeef"))
        rc, out, err = self.vr(repo, "decision", "add", "--from", name)
        self.assertEqual(rc, 3)
        self.assertIn("machine field", err)
        self.assertNotIn("only a human", err)
        self.assertFalse((repo / STORE).exists())

    def test_from_cannot_mix_with_flags_and_missing_file_is_config_error(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, draft())
        rc, _, err = self.vr(repo, "decision", "add", "--from", name, "--statement", "x")
        self.assertEqual(rc, 3)
        self.assertIn("cannot be combined", err)
        rc, _, err = self.vr(repo, "decision", "add", "--from", "nope.json")
        self.assertEqual(rc, 3)

    def test_stdin_tty_but_stdout_not_tty_is_refused(self) -> None:
        if pty is None:
            self.skipTest("needs a POSIX pty")
        repo = self.make_repo()
        name = self.write_draft(repo, draft())
        master, slave = pty.openpty()
        try:
            proc = subprocess.run(
                [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), "decision", "add", "--from", name],
                cwd=str(repo), env=self.env, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
            )
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertFalse((repo / STORE).exists())

    def test_stdout_tty_but_stdin_not_tty_is_refused(self) -> None:
        if pty is None:
            self.skipTest("needs a POSIX pty")
        repo = self.make_repo()
        name = self.write_draft(repo, draft())
        master, slave = pty.openpty()
        try:
            proc = subprocess.run(
                [sys.executable, str(KIT_ROOT / "scripts" / "vr.py"), "decision", "add", "--from", name],
                cwd=str(repo), env=self.env, stdin=subprocess.DEVNULL, stdout=slave, stderr=subprocess.PIPE, timeout=30,
            )
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertFalse((repo / STORE).exists())


@unittest.skipIf(pty is None or os.name == "nt", "needs a POSIX pty")
class TtyAddTests(CliCase):
    def test_correct_typed_id_records_one_chained_line(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, draft(check=[PY, "-c", "pass"]))
        argv_args = ["decision", "add", "--from", name]
        rc, out = self.pty_run(repo, argv_args, AUTO)
        self.assertEqual(rc, 0, out)
        self.assertIn("recorded", out)
        lines = store_lines(repo)
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec["confirmed_by"], "human-tty")
        self.assertEqual(rec["prev_sha256"], decisions.GENESIS)
        self.assertEqual(rec["id"], decisions.compute_id(rec))
        self.assertEqual(rec["check"], [PY, "-c", "pass"])
        rc, out, err = self.vr(repo, "decision", "check")
        self.assertEqual(rc, 0, (out, err))

    def test_second_add_chains_onto_the_first(self) -> None:
        repo = self.make_repo()
        for text in ("one", "two"):
            name = self.write_draft(repo, draft(text), name=f"{text}.json")
            rc, out = self.pty_run(repo, ["decision", "add", "--from", name], AUTO)
            self.assertEqual(rc, 0, out)
        recs = decisions.load_store(repo).records
        self.assertEqual([r["statement"] for r in recs], ["one", "two"])

    def test_incorrect_typed_id_writes_nothing(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, draft())
        for typed in ("00000000", "", "yes"):
            rc, out = self.pty_run(repo, ["decision", "add", "--from", name], typed)
            self.assertEqual(rc, 1, (typed, out))
            self.assertIn("nothing was written", out)
            self.assertFalse((repo / STORE).exists(), typed)

    def test_invalid_draft_is_rejected_before_the_prompt_even_on_a_tty(self) -> None:
        repo = self.make_repo()
        name = self.write_draft(repo, draft(scope=[]))
        rc, out = self.pty_run(repo, ["decision", "add", "--from", name], None)
        self.assertEqual(rc, 3, out)
        self.assertNotIn("anything else cancels", out)
        self.assertFalse((repo / STORE).exists())

    def test_tty_add_refuses_a_broken_store(self) -> None:
        repo = self.make_repo()
        add_record(repo, draft("first"), 0)
        add_record(repo, draft("second"), 1)
        lines = store_lines(repo)
        write_lines(repo, [lines[1]])
        before = (repo / STORE).read_bytes()
        name = self.write_draft(repo, draft("third"))
        rc, out = self.pty_run(repo, ["decision", "add", "--from", name], None)
        self.assertEqual(rc, 2, out)
        self.assertEqual((repo / STORE).read_bytes(), before)

    def test_supersedes_by_id_via_tty(self) -> None:
        repo = self.make_repo()
        old = add_record(repo, draft("old"), 0, now=decisions.utc_now() - timedelta(minutes=5))
        name = self.write_draft(repo, draft("new", supersedes=[old["id"]]))
        rc, out = self.pty_run(repo, ["decision", "add", "--from", name], AUTO)
        self.assertEqual(rc, 0, out)
        rc, out, err = self.vr(repo, "decision", "active")
        self.assertEqual(rc, 0, err)
        self.assertIn("new", out)
        self.assertNotIn(old["id"], out)


class ReadCommandTests(CliCase):
    def test_missing_store_is_fine(self) -> None:
        repo = self.make_repo()
        for args in (("check",), ("active",), ("list",), ("active", "--json")):
            rc, out, err = self.vr(repo, "decision", *args)
            self.assertEqual(rc, 0, (args, out, err))
        rc, out, _ = self.vr(repo, "decision", "active")
        self.assertIn("no active decisions", out)

    def test_active_list_show_roundtrip(self) -> None:
        repo = self.make_repo()
        now = decisions.utc_now()
        old = add_record(repo, draft("old rule"), now=now - timedelta(minutes=10))
        new = add_record(repo, draft("new rule", supersedes=[old["id"]]), now=now - timedelta(minutes=5))
        rc, out, err = self.vr(repo, "decision", "active")
        self.assertEqual(rc, 0, err)
        self.assertIn(new["id"], out)
        self.assertNotIn(old["id"], out)
        rc, out, _ = self.vr(repo, "decision", "active", "--json")
        payload = json.loads(out)
        self.assertEqual([d["id"] for d in payload["decisions"]], [new["id"]])
        rc, out, _ = self.vr(repo, "decision", "list")
        self.assertIn(f"{old['id']}  [superseded by {new['id']}]", out)
        rc, out, _ = self.vr(repo, "decision", "show", old["id"])
        self.assertEqual(rc, 0)
        self.assertIn("status: superseded", out)
        rc, out, _ = self.vr(repo, "decision", "show", new["id"], "--json")
        self.assertEqual(json.loads(out)["statement"], "new rule")
        rc, out, err = self.vr(repo, "decision", "show", "20200101T000000Z-00000000")
        self.assertEqual(rc, 3)

    def test_broken_store_is_inconclusive_with_line_number_on_every_read_command(self) -> None:
        repo = self.make_repo()
        add_record(repo, draft("first"), 0)
        add_record(repo, draft("second"), 1)
        add_record(repo, draft("third"), 2)
        lines = store_lines(repo)
        write_lines(repo, [lines[0], lines[2]])
        before = (repo / STORE).read_bytes()
        for args in (("check",), ("active",), ("list",), ("show", "x")):
            rc, out, err = self.vr(repo, "decision", *args)
            self.assertEqual(rc, 2, (args, out, err))
            self.assertIn("line 2", out + err)
            self.assertIn("INCONCLUSIVE", out + err)
        self.assertEqual((repo / STORE).read_bytes(), before, "a malformed store is never repaired")

    def test_hand_edit_is_caught_by_check(self) -> None:
        repo = self.make_repo()
        add_record(repo, draft("keep it"), 0)
        add_record(repo, draft("second"), 1)
        lines = store_lines(repo)
        lines[0] = lines[0].replace(b"keep it", b"drop it")
        write_lines(repo, lines)
        rc, out, err = self.vr(repo, "decision", "check")
        self.assertEqual(rc, 2)
        self.assertIn("line 1", out)


class GateIntegrationTests(CliCase):
    def decision_repo(self, check: Optional[List[str]], scope: Sequence[str] = ("src/*.py",)) -> Path:
        repo = self.make_repo({})
        extra: Dict[str, Any] = {"check": check} if check is not None else {}
        add_record(repo, draft("src must stay checked", scope=scope, **extra), now=decisions.utc_now() - timedelta(minutes=5))
        self.commit_store(repo)
        self.git(repo, "checkout", "-q", "-b", "work")
        return repo

    def test_scoped_failing_check_fails_the_full_gate(self) -> None:
        repo = self.decision_repo([PY, "-c", "import sys; sys.exit(1)"])
        self.commit_file(repo, "src/a.py", "x = 1\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_FAIL, (out, err))
        self.assertIn("[FAIL] decision_check_", out)
        self.assertIn("src must stay checked", out)

    def test_out_of_scope_change_passes_even_though_the_check_would_fail(self) -> None:
        repo = self.decision_repo([PY, "-c", "import sys; sys.exit(1)"])
        self.commit_file(repo, "docs/notes.txt", "hello\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_PASS, (out, err))
        self.assertIn("[PASS] decision_store", out)
        self.assertNotIn("decision_check_", out)

    def test_scoped_passing_check_passes_and_gets_the_changed_paths(self) -> None:
        script = "import sys; sys.exit(0 if sys.argv[1:] == ['src/a.py'] else 1)"
        repo = self.decision_repo([PY, "-c", script, "{changed}"])
        self.commit_file(repo, "src/a.py", "x = 1\n")
        self.commit_file(repo, "other/b.py", "y = 2\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~2")
        self.assertEqual(rc, gates.EXIT_PASS, (out, err))
        self.assertIn("[PASS] decision_check_", out)

    def test_decision_without_check_never_runs_anything(self) -> None:
        repo = self.decision_repo(None)
        self.commit_file(repo, "src/a.py", "x = 1\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_PASS, (out, err))
        self.assertNotIn("decision_check_", out)

    def test_superseded_decision_check_does_not_run(self) -> None:
        repo = self.make_repo({})
        now = decisions.utc_now()
        old = add_record(
            repo, draft("old", check=[PY, "-c", "import sys; sys.exit(1)"]), now=now - timedelta(minutes=9)
        )
        add_record(repo, draft("new", supersedes=[old["id"]]), now=now - timedelta(minutes=8))
        self.commit_store(repo)
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "src/a.py", "x = 1\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_PASS, (out, err))

    def test_chain_break_fails_the_full_gate_with_the_line(self) -> None:
        repo = self.decision_repo(None)
        add_record(repo, draft("second"), now=decisions.utc_now() - timedelta(minutes=3))
        lines = store_lines(repo)
        write_lines(repo, lines[1:])
        self.commit_store(repo)
        self.commit_file(repo, "docs/x.txt", "x\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_FAIL, (out, err))
        self.assertIn("[FAIL] decision_store", out)
        self.assertIn("line 1", out)

    def test_no_store_adds_no_decision_check_and_passes(self) -> None:
        repo = self.make_repo({})
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "src/a.py", "x = 1\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_PASS, (out, err))
        self.assertNotIn("decision_store", out)

    def test_static_only_skips_scoped_checks_but_still_verifies_the_chain(self) -> None:
        repo = self.decision_repo([PY, "-c", "import sys; sys.exit(1)"])
        self.commit_file(repo, "src/a.py", "x = 1\n")
        checks = gates.evaluate_full_checks(repo, static_only=True, changed=["src/a.py"])
        names = [c.name for c in checks]
        self.assertIn("decision_store", names)
        self.assertFalse(any(n.startswith("decision_check_") for n in names))

    def test_double_star_scope_matches_direct_child_and_runs_gate_check(self) -> None:
        repo = self.decision_repo([PY, "-c", "import sys; sys.exit(1)"], scope=("src/**/*.py",))
        self.commit_file(repo, "src/main.py", "x = 1\n")
        rc, out, err = self.vr(repo, "gate", "--full", "--base", "HEAD~1")
        self.assertEqual(rc, gates.EXIT_FAIL, (out, err))
        self.assertIn("[FAIL] decision_check_", out)

    def test_append_record_leaves_no_untracked_lock_in_repo(self) -> None:
        repo = self.make_repo({})
        add_record(repo, draft("first"), now=decisions.utc_now() - timedelta(minutes=2))
        st = self.git(repo, "status", "--porcelain")
        self.assertEqual(st.strip(), "?? .verifyrig/decisions.jsonl")
        untracked = self.git(repo, "ls-files", "--others", "--exclude-standard").splitlines()
        self.assertEqual(untracked, [".verifyrig/decisions.jsonl"])


class BriefAndInstallerTests(CliCase):
    def test_review_prepare_brief_points_at_the_active_set(self) -> None:
        repo = self.make_repo({})
        add_record(repo, draft("secret rule text"), now=decisions.utc_now() - timedelta(minutes=5))
        self.commit_store(repo)
        self.git(repo, "checkout", "-q", "-b", "work")
        self.commit_file(repo, "src/a.py", "x = 1\n")
        rc, out, err = self.vr(repo, "review", "--prepare", "--base", "HEAD~1")
        self.assertEqual(rc, 0, (out, err))
        brief = next((repo / ".verifyrig" / "run").glob("*/brief.md")).read_text(encoding="utf-8")
        self.assertIn("decision active", brief)
        self.assertIn("decision show <id>", brief)
        self.assertNotIn("secret rule text", brief, "a pointer, not contents")

    def test_installer_creates_no_store_and_does_not_ignore_it(self) -> None:
        target = self.root / "target"
        target.mkdir()
        install_into_repo(KIT_ROOT, target, profile="generic")
        self.assertFalse((target / ".verifyrig" / "decisions.jsonl").exists())
        self.assertTrue((target / ".verifyrig" / "schemas" / "decision.schema.json").is_file())
        self.assertTrue((target / ".verifyrig" / "scripts" / "verifyrig" / "decisions.py").is_file())
        for storage in ("local", "committed"):
            self.assertNotIn("decisions", render_gitignore(storage))
        gitignore = (target / ".verifyrig" / ".gitignore").read_text(encoding="utf-8")
        self.assertNotIn("decisions", gitignore)

    def test_validate_kit_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(KIT_ROOT / "scripts" / "validate_kit.py")], capture_output=True, text=True, cwd=str(KIT_ROOT)
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
