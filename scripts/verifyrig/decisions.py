"""`vr decision`: human decisions as data, not documents (design v0.6 D16).

Store: ``.verifyrig/decisions.jsonl``, append-only, one canonical JSON record per line
(``schemas/decision.schema.json``). Only ``vr decision add`` writes it, and only after a
human at a terminal types the shown id: an agent drafts (``--from FILE``), it cannot confirm.

Each record carries ``prev_sha256``, the sha256 of the previous line's bytes, and an ``id``
(UTC timestamp plus the first 8 hex of the sha256 over the record's content), so a hand edit,
a deleted line or a reordered line breaks the chain and ``vr decision check`` reports the
line (INCONCLUSIVE, exit 2). A malformed store is never repaired automatically.

Limits, stated plainly: this is tamper-evidence against a careless agent, not a signature.
The last line is covered only by its own id (nothing follows it), so a tail deletion or a
rewrite that recomputes ids and chain by hand is invisible to the file alone; git history is
the backstop. A process that fakes a terminal can confirm: the typed id binds a human to the
exact content shown, it does not authenticate the human.

A missing store means no decisions. Recording has no review gate and blocks nothing; the
store is read at action time (``vr gate --full`` runs the active ``check`` commands, the
verifier brief points at ``vr decision active``).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from . import findings, jsonschema_lite, patchid

try:  # POSIX
    import fcntl  # type: ignore[import]
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt  # type: ignore[import]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

SCHEMA_ID = "verifyrig/decision@1"
SCHEMA_FILE = "decision.schema.json"
STORE_RELPATH = Path(".verifyrig") / "decisions.jsonl"
PENDING_RELPATH = Path(".verifyrig") / "run" / "decisions.pending.jsonl"
ACTIVE_SCHEMA_ID = "verifyrig/decisions-active@1"
GENESIS = "0" * 64
TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
ACTIVE_LINE_BUDGET = 60
SOURCE_KINDS = ("human-chat", "human-cli", "doc")
DRAFT_KEYS = ("statement", "scope", "check", "source", "supersedes", "expires_at")
MACHINE_KEYS = ("schema", "id", "created_at", "confirmed_by", "prev_sha256")
UTTERANCE_MAX = 4000

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = patchid.EXIT_CONFIG


class DecisionError(Exception):
    """Bad input or configuration: nothing was written (exit 3)."""


class StoreError(Exception):
    """The store is not append-only-consistent at ``line`` (INCONCLUSIVE, exit 2)."""

    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"line {line}: {message}")
        self.line = line
        self.message = message


@dataclass
class Store:
    exists: bool = False
    records: List[Dict[str, Any]] = field(default_factory=list)
    head: str = GENESIS  # sha256 of the last line's bytes (GENESIS when empty)


# --------------------------------------------------------------------------- canonical form


def canonical(obj: Any) -> str:
    """The one serialisation a stored line must equal (sorted keys, no spaces, ASCII)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def compute_id(record: Dict[str, Any]) -> str:
    """UTC timestamp + first 8 hex of sha256 over the canonical record without id and prev_sha256."""
    body = {k: v for k, v in record.items() if k not in ("id", "prev_sha256")}
    digest = hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()[:8]
    return f"{_compact_ts(str(record.get('created_at', '')))}-{digest}"


def _compact_ts(ts: str) -> str:
    return ts.replace("-", "").replace(":", "")


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def fmt_ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(TS_FORMAT)


def parse_ts(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text, TS_FORMAT).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_schema() -> Dict[str, Any]:
    try:
        return findings.load_schema(SCHEMA_FILE)
    except jsonschema_lite.SchemaError as exc:
        raise DecisionError(str(exc)) from exc


# --------------------------------------------------------------------------- semantic rules


def semantic_errors(record: Dict[str, Any]) -> List[str]:
    """Rules the schema subset cannot express (the record is already schema-valid)."""
    errors: List[str] = []
    scope = record["scope"]
    if not scope:
        errors.append("scope must hold at least one path glob")
    for glob in scope:
        if findings.normalize_path(glob) != glob:
            errors.append(
                f"scope glob {glob!r} must be a normalised repository-relative POSIX glob "
                "(no leading '/', drive letter, '..', backslash or './')"
            )
    if len(set(scope)) != len(scope):
        errors.append("scope has duplicate globs")
    if "check" in record and not record["check"]:
        errors.append("check must be a non-empty command list when present (omit it for none)")
    if any(ch in record["statement"] for ch in "\r\n"):
        errors.append("statement must be one line")
    if any(ch in record["source"]["ref"] for ch in "\r\n"):
        errors.append("source.ref must be one line")
    created = parse_ts(record["created_at"])
    if created is None:
        errors.append(f"created_at {record['created_at']!r} is not a valid UTC timestamp")
    if "expires_at" in record:
        expires = parse_ts(record["expires_at"])
        if expires is None:
            errors.append(f"expires_at {record['expires_at']!r} is not a valid UTC timestamp")
        elif created is not None and expires <= created:
            errors.append("expires_at must be after created_at")
    if len(set(record["supersedes"])) != len(record["supersedes"]):
        errors.append("supersedes has duplicate ids")
    if record["id"] in record["supersedes"]:
        errors.append("a record cannot supersede itself")
    return errors


def validate_record(record: Any, schema: Dict[str, Any]) -> List[str]:
    errors = jsonschema_lite.validate(record, schema)
    if not errors:
        errors = semantic_errors(record)
    return errors


# --------------------------------------------------------------------------- the store


def store_path(root: Path) -> Path:
    return Path(root) / STORE_RELPATH


def parse_store(raw: bytes, schema: Dict[str, Any]) -> Store:
    """Parse and verify the whole file. Raises StoreError at the first inconsistent line."""
    store = Store(exists=True)
    if not raw:
        return store
    if not raw.endswith(b"\n"):
        count = raw.count(b"\n") + 1
        raise StoreError(count, "the file does not end with a newline (a line was edited or truncated by hand)")
    lines = raw.split(b"\n")[:-1]
    seen: Dict[str, int] = {}
    prev = GENESIS
    for number, line in enumerate(lines, start=1):
        if line.endswith(b"\r"):
            line = line[:-1]  # tolerate checkout-converted line endings; the hash is over the LF form
        if not line.strip():
            raise StoreError(number, "empty line")
        try:
            obj = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise StoreError(number, f"not valid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise StoreError(number, "a record must be a JSON object")
        if canonical(obj).encode("utf-8") != line:
            raise StoreError(number, "not in canonical form (the line was edited or reformatted by hand)")
        problems = validate_record(obj, schema)
        if problems:
            raise StoreError(number, "invalid record: " + "; ".join(problems[:3]))
        if obj["id"] != compute_id(obj):
            raise StoreError(number, f"id {obj['id']} does not match the record content (the line was edited by hand)")
        if obj["prev_sha256"] != prev:
            if number == 1:
                raise StoreError(number, "prev_sha256 is not the genesis value (the first record was edited, or earlier records were deleted)")
            raise StoreError(
                number,
                f"prev_sha256 does not match line {number - 1} "
                f"(line {number - 1} was edited, or a line was deleted or reordered)",
            )
        if obj["id"] in seen:
            raise StoreError(number, f"duplicate id {obj['id']} (also line {seen[obj['id']]})")
        for sup in obj["supersedes"]:
            if sup not in seen:
                raise StoreError(number, f"supersedes {sup}, which is not an earlier record")
        seen[obj["id"]] = number
        store.records.append(obj)
        prev = hashlib.sha256(line).hexdigest()
    store.head = prev
    return store


def _reject_constant(name: str) -> None:
    raise ValueError(f"non-standard JSON constant {name}")


def load_store(root: Path) -> Store:
    """The verified store; a missing file is an empty store (``exists`` False)."""
    path = store_path(root)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Store(exists=False)
    except OSError as exc:
        raise DecisionError(f"cannot read {STORE_RELPATH.as_posix()}: {exc.strerror or exc}") from exc
    return parse_store(raw, load_schema())


def _decision_lock_path(root: Path) -> Path:
    root_path = Path(root)
    if root_path.is_dir():
        rc, gdir, _ = patchid._git_real(root_path, "rev-parse", "--absolute-git-dir")
        if rc == 0 and gdir:
            candidate = Path(gdir)
            if candidate.is_dir():
                return candidate / "verifyrig-decisions.lock"
    digest = sha256_text(str(root_path.resolve()))[:16]
    return Path(tempfile.gettempdir()) / f"verifyrig-decisions-{digest}.lock"


@contextlib.contextmanager
def _decision_lock(root: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    lock_path = _decision_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lock_path), "a+b") as fh:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"\0")
            fh.flush()
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        elif msvcrt is not None:  # pragma: no cover - Windows
            deadline = time.monotonic() + timeout_sec
            while True:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise DecisionError(f"cannot lock decision store: {exc}") from exc
                    time.sleep(0.02)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            yield


def append_record(root: Path, record: Dict[str, Any]) -> Dict[str, Any]:
    """Verify the store, chain ``record`` onto it, validate, append one line. Returns the stored record."""
    schema = load_schema()
    with _decision_lock(root):
        store = load_store(root)  # a broken store is never appended to
        final = dict(record)
        final["prev_sha256"] = store.head
        problems = validate_record(final, schema)
        if problems:
            raise DecisionError("invalid record: " + "; ".join(problems[:5]))
        if final["id"] != compute_id(final):
            raise DecisionError("id does not match the record content")
        known = {r["id"] for r in store.records}
        if final["id"] in known:
            raise DecisionError(f"duplicate id {final['id']}")
        missing = [s for s in final["supersedes"] if s not in known]
        if missing:
            raise DecisionError("supersedes unknown id(s): " + ", ".join(missing))
        path = store_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (canonical(final) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            with os.fdopen(fd, "ab") as fh:
                fh.write(data)
        except OSError as exc:
            raise DecisionError(f"cannot write {STORE_RELPATH.as_posix()}: {exc.strerror or exc}") from exc
        return final


# --------------------------------------------------------------------------- drafts


def _as_str_list(value: Any, name: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise DecisionError(f"{name} must be a list of strings")
    return list(value)


def make_record(draft: Any, now: datetime, schema: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], str]:
    """Validate an agent/flag draft and build the record (without prev_sha256).

    Returns (record, utterance). Raises DecisionError before anything is written. The draft
    never carries machine fields; ``source`` is ``{kind, ref, utterance}`` and only the
    utterance's sha256 is stored.
    """
    schema = schema or load_schema()
    if not isinstance(draft, dict):
        raise DecisionError("a draft must be a JSON object")
    machine = sorted(k for k in draft if k in MACHINE_KEYS)
    if machine:
        raise DecisionError(
            f"draft holds machine field(s) {machine}: they are written by `vr decision add` itself, never by hand"
        )
    unknown = sorted(str(k) for k in draft if k not in DRAFT_KEYS)
    if unknown:
        raise DecisionError(f"unknown draft key(s) {unknown} (allowed: {list(DRAFT_KEYS)})")
    for key in ("statement", "scope", "source"):
        if key not in draft:
            raise DecisionError(f"draft is missing required field {key!r}")
    source = draft["source"]
    if not isinstance(source, dict) or sorted(source) != ["kind", "ref", "utterance"]:
        raise DecisionError("source must be exactly {kind, ref, utterance} (the tool stores only the utterance's sha256)")
    utterance = source["utterance"]
    if not isinstance(utterance, str) or not utterance.strip():
        raise DecisionError("source.utterance must be the non-empty quoted words of the human")
    if len(utterance) > UTTERANCE_MAX:
        raise DecisionError(f"source.utterance is longer than {UTTERANCE_MAX} characters")
    scope = _as_str_list(draft["scope"], "scope")
    supersedes = _as_str_list(draft.get("supersedes", []), "supersedes")
    record: Dict[str, Any] = {
        "schema": SCHEMA_ID,
        "created_at": fmt_ts(now),
        "statement": draft["statement"],
        "scope": scope,
        "source": {"kind": source["kind"], "ref": source["ref"], "sha256": sha256_text(utterance)},
        "supersedes": supersedes,
        "confirmed_by": "human-tty",
        "prev_sha256": GENESIS,  # placeholder for validation; the real link is set at append time
    }
    if "check" in draft:
        record["check"] = _as_str_list(draft["check"], "check")
    if "expires_at" in draft:
        record["expires_at"] = draft["expires_at"]
    record["id"] = compute_id(record)
    problems = validate_record(record, schema)
    if problems:
        raise DecisionError("invalid draft: " + "; ".join(problems[:5]))
    del record["prev_sha256"]
    return record, utterance


def draft_from_flags(args: Any) -> Dict[str, Any]:
    draft: Dict[str, Any] = {}
    if args.statement is not None:
        draft["statement"] = args.statement
    if args.scope:
        draft["scope"] = list(args.scope)
    if args.check:
        draft["check"] = list(args.check)
    if args.supersedes:
        draft["supersedes"] = list(args.supersedes)
    if args.expires_at is not None:
        draft["expires_at"] = args.expires_at
    if args.source_kind is not None or args.source_ref is not None or args.utterance is not None:
        draft["source"] = {"kind": args.source_kind, "ref": args.source_ref, "utterance": args.utterance}
    return draft


def draft_from_file(path: str, cwd: Path) -> Any:
    target = Path(path)
    if not target.is_absolute():
        target = Path(cwd) / target
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise DecisionError(f"cannot read draft {path}: {exc.strerror or exc}") from exc
    try:
        return json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise DecisionError(f"draft {path} is not valid JSON: {exc}") from exc


# --------------------------------------------------------------------------- views


def statuses(records: Sequence[Dict[str, Any]], now: datetime) -> Dict[str, str]:
    """id -> 'active' | 'expired' | 'superseded by <id>' (superseded wins; a superseder that later
    expires does not bring the older record back)."""
    superseded_by: Dict[str, str] = {}
    for rec in records:
        for sup in rec["supersedes"]:
            superseded_by.setdefault(sup, rec["id"])
    out: Dict[str, str] = {}
    for rec in records:
        expires = parse_ts(rec["expires_at"]) if "expires_at" in rec else None
        if rec["id"] in superseded_by:
            out[rec["id"]] = f"superseded by {superseded_by[rec['id']]}"
        elif expires is not None and expires <= now:
            out[rec["id"]] = "expired"
        else:
            out[rec["id"]] = "active"
    return out


def active_records(records: Sequence[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """Non-expired, non-superseded records in deterministic order (created_at, then id)."""
    state = statuses(records, now)
    live = [r for r in records if state[r["id"]] == "active"]
    return sorted(live, key=lambda r: (r["created_at"], r["id"]))


def scope_matches(record: Dict[str, Any], path: str) -> bool:
    return any(patchid.glob_match(path, glob) for glob in record["scope"])


def _one_line(text: str) -> str:
    return " ".join(text.split())


def render_active(records: Sequence[Dict[str, Any]], now: datetime) -> str:
    live = active_records(records, now)
    lines = [
        "# Active human decisions (generated by `vr decision active`; never edit .verifyrig/decisions.jsonl by hand)",
        "# They outrank plans, playbooks and agent judgement. One record: `vr decision show <id>`. New ones: only a human, `vr decision add`.",
    ]
    if not live:
        lines.append("(no active decisions)")
    for rec in live:
        parts = [rec["id"], _one_line(rec["statement"]), "scope: " + ", ".join(rec["scope"])]
        if "check" in rec:
            parts.append("check: " + " ".join(rec["check"]))
        if "expires_at" in rec:
            parts.append("until " + rec["expires_at"])
        lines.append("- " + " | ".join(parts))
    if len(lines) > ACTIVE_LINE_BUDGET:
        lines.append(
            f"# note: {len(live)} active decisions exceed the ~{ACTIVE_LINE_BUDGET}-line budget; "
            "ask the human to supersede or expire stale ones (nothing is hidden)"
        )
    return "\n".join(lines) + "\n"


def active_json(records: Sequence[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    live = active_records(records, now)
    return {
        "schema": ACTIVE_SCHEMA_ID,
        "count": len(live),
        "decisions": [
            {
                "id": r["id"],
                "statement": r["statement"],
                "scope": r["scope"],
                "check": r.get("check"),
                "expires_at": r.get("expires_at"),
            }
            for r in live
        ],
    }


def scoped_checks(
    records: Sequence[Dict[str, Any]], changed: Sequence[str], now: datetime
) -> List[Tuple[Dict[str, Any], List[str]]]:
    """(active record with a check, the changed paths in its scope) for each one that applies."""
    out: List[Tuple[Dict[str, Any], List[str]]] = []
    for rec in active_records(records, now):
        if "check" not in rec:
            continue
        paths = [p for p in changed if scope_matches(rec, p)]
        if paths:
            out.append((rec, paths))
    return out


# --------------------------------------------------------------------------- CLI


def _err(message: str) -> None:
    sys.stderr.write(f"vr decision: {message}\n")


def _inconclusive(exc: StoreError) -> int:
    print("# Decision store")
    print("- Result: INCONCLUSIVE")
    print(f"  - {STORE_RELPATH.as_posix()} {exc}")
    _err(f"INCONCLUSIVE: {STORE_RELPATH.as_posix()} {exc}")
    _err("hint: the store is never auto-repaired and must not be hand-edited; restore it from git "
         f"(`git diff -- {STORE_RELPATH.as_posix()}`), or ask the human to review it")
    return EXIT_INCONCLUSIVE


def _is_interactive() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (ValueError, AttributeError):
        return False


def _preview(record: Dict[str, Any], utterance: str, statements: Dict[str, str]) -> str:
    lines = [
        "Record this human decision?",
        f"  id:        {record['id']}",
        f"  statement: {record['statement']}",
        f"  scope:     {', '.join(record['scope'])}",
    ]
    if "check" in record:
        lines.append(f"  check:     {' '.join(record['check'])}")
    lines.append(f"  source:    {record['source']['kind']} {record['source']['ref']}")
    lines.append(f"  quote:     {utterance!r}")
    for sup in record["supersedes"]:
        lines.append(f"  supersedes {sup}: {statements.get(sup, '?')}")
    if "expires_at" in record:
        lines.append(f"  expires:   {record['expires_at']}")
    return "\n".join(lines)


def _cmd_add(root: Path, cwd: Path, args: Any) -> int:
    flags = draft_from_flags(args)
    if args.source_file is not None:
        if flags:
            raise DecisionError("--from cannot be combined with field flags")
        draft = draft_from_file(args.source_file, cwd)
    else:
        draft = flags
    record, utterance = make_record(draft, utc_now())
    try:
        store = load_store(root)
    except StoreError as exc:
        return _inconclusive(exc)
    known = {r["id"]: r for r in store.records}
    missing = [s for s in record["supersedes"] if s not in known]
    if missing:
        raise DecisionError("supersedes unknown id(s): " + ", ".join(missing))
    if not _is_interactive():
        _err("refused: only a human at a terminal can confirm a decision (stdin and stdout must both be a TTY).")
        _err("The draft is valid. An agent drafts a JSON file and asks the human to run, in their own terminal:")
        _err("  python3 .verifyrig/scripts/vr.py decision add --from <draft.json>   (Windows: py -3 ...)")
        return EXIT_CONFIG
    print(_preview(record, utterance, {k: v["statement"] for k, v in known.items()}))
    suffix = record["id"].rsplit("-", 1)[1]
    try:
        typed = input(f"Type the id's 8 hex characters ({suffix}) to record it; anything else cancels: ")
    except (EOFError, KeyboardInterrupt):
        typed = ""
    if typed.strip().lower() != suffix:
        _err("not confirmed: nothing was written")
        return EXIT_FAIL
    try:
        stored = append_record(root, record)
    except StoreError as exc:  # the store changed under us
        return _inconclusive(exc)
    print(f"recorded {stored['id']} in {STORE_RELPATH.as_posix()} (commit it; it is tracked)")
    return EXIT_PASS


def _cmd_list(store: Store, args: Any, now: datetime) -> int:
    state = statuses(store.records, now)
    if args.json:
        print(json.dumps([dict(r, status=state[r["id"]]) for r in store.records], indent=2, sort_keys=True, allow_nan=False))
        return EXIT_PASS
    if not store.records:
        print("(no decisions)")
    for rec in store.records:
        print(f"{rec['id']}  [{state[rec['id']]}]  {_one_line(rec['statement'])}")
    return EXIT_PASS


def _find(store: Store, ident: str) -> Dict[str, Any]:
    exact = [r for r in store.records if r["id"] == ident]
    if exact:
        return exact[0]
    prefix = [r for r in store.records if r["id"].startswith(ident)] if len(ident) >= 8 else []
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        raise DecisionError(f"id prefix {ident!r} is ambiguous")
    raise DecisionError(f"no decision with id {ident!r} (see `vr decision list`)")


def _cmd_show(store: Store, args: Any, now: datetime) -> int:
    rec = _find(store, args.id)
    state = statuses(store.records, now)[rec["id"]]
    if args.json:
        print(json.dumps(dict(rec, status=state), indent=2, sort_keys=True, allow_nan=False))
        return EXIT_PASS
    print(f"id: {rec['id']}")
    print(f"status: {state}")
    print(f"statement: {rec['statement']}")
    print(f"scope: {', '.join(rec['scope'])}")
    if "check" in rec:
        print(f"check: {' '.join(rec['check'])}")
    print(f"source: {rec['source']['kind']} {rec['source']['ref']} (utterance sha256 {rec['source']['sha256']})")
    if rec["supersedes"]:
        print(f"supersedes: {', '.join(rec['supersedes'])}")
    if "expires_at" in rec:
        print(f"expires_at: {rec['expires_at']}")
    print(f"created_at: {rec['created_at']}")
    print(f"confirmed_by: {rec['confirmed_by']}")
    return EXIT_PASS


# --------------------------------------------------------------------------- pending drafts


def pending_path(root: Path) -> Path:
    return Path(root) / PENDING_RELPATH


def _draft_id(draft: Dict[str, Any]) -> str:
    return sha256_text(canonical(draft))[:12]


def _batch_confirm_code(entries: Sequence[Dict[str, Any]]) -> str:
    payload = [{"draft_id": e["draft_id"], "draft": e["draft"]} for e in entries]
    return sha256_text(canonical(payload))[:8]


def _load_pending_unlocked(root: Path) -> List[Dict[str, Any]]:
    path = pending_path(root)
    if path.is_symlink():
        raise DecisionError(f"{PENDING_RELPATH.as_posix()} must not be a symlink")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DecisionError(f"cannot read {PENDING_RELPATH.as_posix()}: {exc.strerror or exc}") from exc
    if not raw.strip():
        return []
    out: List[Dict[str, Any]] = []
    for line_no, raw_line in enumerate(raw.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise DecisionError(f"{PENDING_RELPATH.as_posix()} line {line_no}: invalid JSON: {exc}") from exc
        if (
            not isinstance(obj, dict)
            or not isinstance(obj.get("draft_id"), str)
            or not obj["draft_id"].strip()
            or not isinstance(obj.get("draft"), dict)
            or not isinstance(obj.get("queued_at"), str)
        ):
            raise DecisionError(f"{PENDING_RELPATH.as_posix()} line {line_no}: invalid pending draft entry")
        out.append(obj)
    return out


def load_pending(root: Path) -> List[Dict[str, Any]]:
    """Return all queued unapproved decision drafts (does not touch ``decisions.jsonl``)."""
    return _load_pending_unlocked(root)


def pending_count(root: Path) -> int:
    return len(load_pending(root))


def _write_pending_atomic(root: Path, entries: Sequence[Dict[str, Any]]) -> None:
    path = pending_path(root)
    if not entries:
        if path.exists() or path.is_symlink():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.{os.getpid()}.tmp"
    content = "".join(canonical(dict(e)) + "\n" for e in entries).encode("utf-8")
    try:
        tmp.write_bytes(content)
        os.replace(str(tmp), str(path))
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise DecisionError(f"cannot write {PENDING_RELPATH.as_posix()}: {exc.strerror or exc}") from exc


def queue_draft(root: Path, draft: Any, now: Optional[datetime] = None) -> Tuple[Dict[str, Any], bool]:
    """Validate and queue a decision draft in ``.verifyrig/run/decisions.pending.jsonl``.

    Returns ``(entry, created)``. Duplicate drafts are deduplicated idempotently.
    Never modifies ``.verifyrig/decisions.jsonl``.
    """
    moment = now or utc_now()
    record, _ = make_record(draft, moment)
    clean_draft = dict(draft)
    did = _draft_id(clean_draft)
    with _decision_lock(root):
        store = load_store(root)
        known = {r["id"] for r in store.records}
        missing = [s for s in record["supersedes"] if s not in known]
        if missing:
            raise DecisionError("supersedes unknown id(s): " + ", ".join(missing))
        entries = _load_pending_unlocked(root)
        for existing in entries:
            if existing["draft_id"] == did:
                return existing, False
        entry: Dict[str, Any] = {
            "draft_id": did,
            "queued_at": fmt_ts(moment),
            "draft": clean_draft,
        }
        entries.append(entry)
        _write_pending_atomic(root, entries)
        return entry, True


def _resolve_pending_entries(entries: Sequence[Dict[str, Any]], idents: Sequence[str]) -> List[Dict[str, Any]]:
    if not idents:
        return list(entries)
    selected: List[Dict[str, Any]] = []
    seen: set = set()
    for ident in idents:
        exact = [e for e in entries if e["draft_id"] == ident]
        if exact:
            match = exact[0]
        else:
            prefix = [e for e in entries if e["draft_id"].startswith(ident)] if len(ident) >= 6 else []
            if len(prefix) == 1:
                match = prefix[0]
            elif len(prefix) > 1:
                raise DecisionError(f"pending draft id prefix {ident!r} is ambiguous")
            else:
                raise DecisionError(f"no pending draft with id {ident!r} (see `vr decision review-pending --list`)")
        if match["draft_id"] not in seen:
            seen.add(match["draft_id"])
            selected.append(match)
    return selected


def _preview_pending(entry: Dict[str, Any], statements: Dict[str, str], index: Optional[int] = None) -> str:
    draft = entry["draft"]
    header = f"[{index}] draft {entry['draft_id']} (queued {entry['queued_at']})" if index is not None else f"draft {entry['draft_id']} (queued {entry['queued_at']})"
    lines = [
        header,
        f"  statement: {draft['statement']}",
        f"  scope:     {', '.join(draft['scope'])}",
    ]
    if "check" in draft:
        lines.append(f"  check:     {' '.join(draft['check'])}")
    src = draft["source"]
    lines.append(f"  source:    {src['kind']} {src['ref']}")
    lines.append(f"  quote:     {src['utterance']!r}")
    for sup in draft.get("supersedes", []):
        lines.append(f"  supersedes {sup}: {statements.get(sup, '?')}")
    if "expires_at" in draft:
        lines.append(f"  expires:   {draft['expires_at']}")
    return "\n".join(lines)


def _approve_entries(
    root: Path,
    to_approve: Sequence[Dict[str, Any]],
    rejected_ids: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """Append approved drafts to ``decisions.jsonl`` one by one, removing each from pending after commit."""
    reject_set = rejected_ids or set()
    committed: List[Dict[str, Any]] = []
    for entry in to_approve:
        record, _ = make_record(entry["draft"], utc_now())
        stored = append_record(root, record)
        committed.append(stored)
        with _decision_lock(root):
            current = _load_pending_unlocked(root)
            remaining = [e for e in current if e["draft_id"] != entry["draft_id"]]
            _write_pending_atomic(root, remaining)
    if reject_set:
        with _decision_lock(root):
            current = _load_pending_unlocked(root)
            remaining = [e for e in current if e["draft_id"] not in reject_set]
            _write_pending_atomic(root, remaining)
    return committed


def _cmd_draft(root: Path, cwd: Path, args: Any) -> int:
    flags = draft_from_flags(args)
    if args.source_file is not None:
        if flags:
            raise DecisionError("--from cannot be combined with field flags")
        draft = draft_from_file(args.source_file, cwd)
    else:
        draft = flags
    try:
        entry, created = queue_draft(root, draft)
    except StoreError as exc:
        return _inconclusive(exc)
    verb = "queued" if created else "already queued"
    print(f"{verb} {entry['draft_id']} in {PENDING_RELPATH.as_posix()} (awaiting human review via `vr decision review-pending`)")
    return EXIT_PASS


def _confirm_batch(entries: Sequence[Dict[str, Any]], statements: Dict[str, str]) -> bool:
    code = _batch_confirm_code(entries)
    print(f"\nApprove {len(entries)} pending decision draft(s)?")
    for idx, entry in enumerate(entries, start=1):
        print(_preview_pending(entry, statements, index=idx))
    try:
        typed = input(f"Type the batch confirmation code ({code}) to record all {len(entries)}; anything else cancels: ")
    except (EOFError, KeyboardInterrupt):
        typed = ""
    return typed.strip().lower() == code


def _cmd_approve(root: Path, args: Any) -> int:
    try:
        store = load_store(root)
    except StoreError as exc:
        return _inconclusive(exc)
    entries = load_pending(root)
    if not entries:
        print(f"decisions: no pending drafts in {PENDING_RELPATH.as_posix()}")
        return EXIT_PASS
    selected = _resolve_pending_entries(entries, args.ids)
    if not _is_interactive():
        _err("refused: only a human at a terminal can approve pending decisions (stdin and stdout must both be a TTY).")
        _err("Ask the human to run, in their own terminal:")
        _err("  python3 .verifyrig/scripts/vr.py decision review-pending   (Windows: py -3 ...)")
        return EXIT_CONFIG
    statements = {r["id"]: r["statement"] for r in store.records}
    if not _confirm_batch(selected, statements):
        _err("not confirmed: nothing was written and pending drafts remain unchanged")
        return EXIT_FAIL
    try:
        committed = _approve_entries(root, selected)
    except StoreError as exc:
        return _inconclusive(exc)
    ids = ", ".join(r["id"] for r in committed)
    print(f"recorded {len(committed)} decision(s) in {STORE_RELPATH.as_posix()}: {ids} (commit it; it is tracked)")
    return EXIT_PASS


def _cmd_review_pending(root: Path, args: Any) -> int:
    try:
        store = load_store(root)
    except StoreError as exc:
        return _inconclusive(exc)
    entries = load_pending(root)
    if args.json:
        print(json.dumps(entries, indent=2, sort_keys=True, allow_nan=False))
        return EXIT_PASS
    if args.list:
        if not entries:
            print("(no pending decision drafts)")
            return EXIT_PASS
        for entry in entries:
            d = entry["draft"]
            print(f"{entry['draft_id']}  [pending {entry['queued_at']}]  {_one_line(d['statement'])}  (scope: {', '.join(d['scope'])})")
        return EXIT_PASS
    if not entries:
        print("(no pending decision drafts)")
        return EXIT_PASS
    if not _is_interactive():
        _err("refused: interactive review requires a human at a terminal (use --list or --json to inspect).")
        return EXIT_CONFIG
    statements = {r["id"]: r["statement"] for r in store.records}
    approved: List[Dict[str, Any]] = []
    rejected_ids: set = set()
    for idx, entry in enumerate(entries, start=1):
        print("")
        print(_preview_pending(entry, statements, index=idx))
        try:
            choice = input("Action [a=approve / r=reject / s=skip / q=quit]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            choice = "q"
        if choice in ("a", "approve"):
            approved.append(entry)
        elif choice in ("r", "reject"):
            rejected_ids.add(entry["draft_id"])
        elif choice in ("q", "quit"):
            break
    if not approved and not rejected_ids:
        print("no changes made; pending drafts kept")
        return EXIT_PASS
    if approved:
        if not _confirm_batch(approved, statements):
            _err("not confirmed: nothing was written and pending drafts remain unchanged")
            return EXIT_FAIL
    try:
        committed = _approve_entries(root, approved, rejected_ids=rejected_ids)
    except StoreError as exc:
        return _inconclusive(exc)
    if committed:
        ids = ", ".join(r["id"] for r in committed)
        print(f"recorded {len(committed)} decision(s) in {STORE_RELPATH.as_posix()}: {ids} (commit it; it is tracked)")
    if rejected_ids:
        print(f"rejected {len(rejected_ids)} pending draft(s)")
    return EXIT_PASS


def run(cwd: Path, args: Any) -> int:
    """Dispatch ``vr decision <add|draft|review-pending|approve|list|show|active|check>``."""
    try:
        root = patchid.repo_toplevel(cwd)
        if args.decision_command == "add":
            return _cmd_add(root, cwd, args)
        if args.decision_command == "draft":
            return _cmd_draft(root, cwd, args)
        if args.decision_command == "review-pending":
            return _cmd_review_pending(root, args)
        if args.decision_command == "approve":
            return _cmd_approve(root, args)
        try:
            store = load_store(root)
        except StoreError as exc:
            return _inconclusive(exc)
        now = utc_now()
        if args.decision_command == "check":
            if not store.exists:
                print(f"decisions: no {STORE_RELPATH.as_posix()} (no decisions)")
            else:
                n_active = len(active_records(store.records, now))
                print(f"decisions: {len(store.records)} record(s), {n_active} active, chain intact (head {store.head[:12]})")
            return EXIT_PASS
        if args.decision_command == "active":
            if args.json:
                print(json.dumps(active_json(store.records, now), indent=2, sort_keys=True, allow_nan=False))
            else:
                sys.stdout.write(render_active(store.records, now))
            return EXIT_PASS
        if args.decision_command == "list":
            return _cmd_list(store, args, now)
        return _cmd_show(store, args, now)
    except (DecisionError, patchid.PatchIdError) as exc:
        _err(f"config error: {getattr(exc, 'message', exc)}")
        hint = getattr(exc, "hint", "")
        if hint:
            _err(f"hint: {hint}")
        return EXIT_CONFIG
