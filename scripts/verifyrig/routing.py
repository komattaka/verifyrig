"""`vr routing`: measured-routing telemetry (design v0.7 §3, §4, §9; rollout step 1).

Store: ``.verifyrig/telemetry/routing.jsonl`` (``schemas/routing-telemetry.schema.json``), append-only, one
canonical JSON line per event, hash-chained exactly like ``decisions.jsonl`` (each line carries the sha256
of the previous line; the chain code and lock are ``decisions.py``'s). Kinds:

* ``assign``: ``vr routing assign`` at dispatch (change id, role, task class, area, assigned model/effort);
* ``round``: ``vr verdict record`` and ``vr review --runner`` (one line per recorded verdict);
* ``merge``: ``vr routing link`` (a PASS whose content reached the base branch);
* ``escape``: ``vr routing escape`` (promote-feedback, a revert, an audit).

Ids and counts only: never code, prompts or finding text. Unknown is written as unknown (a missing cost is
``{source: unknown, usd: null}``, never zero).

Known limit, as for ``decisions.jsonl``: the last line is covered only by itself, so deleting lines from the tail
(or the whole file) leaves a valid chain and ``vr routing check`` cannot see it; git history is the backstop with
committed storage. The store follows ``verdict.storage`` (committed, or
git-ignored for local). Like the decision store it shows tampering but does not prevent it. Writing it is
best effort: a failure becomes a warning and never changes a verdict; ``vr routing check`` finds the gap.

There is no ``report`` and no ``propose`` here (later slices), and no routing overrides yet, so ``assigned``
is the profile's own mapping for the role's tier and ``exploration`` is always false.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import decisions, findings, jsonschema_lite, ladder, patchid, profiles, verdict
from .decisions import GENESIS, StoreError, canonical

SCHEMA_ID = "verifyrig/routing-telemetry@1"
SCHEMA_FILE = "routing-telemetry.schema.json"
STORE_RELPATH = Path(".verifyrig") / "telemetry" / "routing.jsonl"
ACTIVE_RELPATH = Path(".verifyrig") / "run" / "routing-active.json"
ROLES = ("execution", "reasoning", "researcher")
TASK_CLASSES = ("bugfix", "feature", "refactor", "test", "docs", "infra")
ESCAPE_SOURCES = ("promote-feedback", "revert", "audit")
COST_SOURCES = ("reported", "estimated")
CHANGE_ID_LEN = 16
LINK_SCAN_LIMIT = 200  # first-parent commits scanned for a squash merge

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_BROKEN = 2
EXIT_CONFIG = patchid.EXIT_CONFIG

_KIND_FIELDS = {
    "assign": ("change_id", "role", "task_class", "area", "brief_sha256", "base_sha", "assigned", "harness", "exploration"),
    "round": ("change_id", "round", "patch_id", "verdict_sha256", "verdict", "author", "attested_by", "confirmed",
              "plausible", "cost"),
    "merge": ("change_id", "patch_id", "merged_sha", "escape_detection"),
    "escape": ("change_id", "source", "ref"),
}
_OPTIONAL_FIELDS = {"assign": ("harness_sha256",), "round": ("reviewed",)}  # absent on older lines
_NULLABLE_CHANGE = ("round", "merge")


class RoutingError(Exception):
    """Bad input or configuration: nothing was written (exit 3)."""


# --------------------------------------------------------------------------- the store (chained like decisions)


def load_schema() -> Dict[str, Any]:
    try:
        return findings.load_schema(SCHEMA_FILE)
    except jsonschema_lite.SchemaError as exc:
        raise RoutingError(str(exc)) from exc


def semantic_errors(record: Dict[str, Any]) -> List[str]:
    """Rules the schema subset cannot express (the record is already schema-valid)."""
    kind = record["kind"]
    errors = [f"{kind} line lacks {key}" for key in _KIND_FIELDS[kind] if key not in record]
    allowed = _KIND_FIELDS[kind] + _OPTIONAL_FIELDS.get(kind, ()) + ("schema", "kind", "created_at", "prev_sha256")
    stray = [k for k in record if k not in allowed]
    errors += [f"{kind} line must not carry {key}" for key in stray]
    if "change_id" in record and record["change_id"] is None and kind not in _NULLABLE_CHANGE:
        errors.append(f"{kind} line needs a change_id")
    cost = record.get("cost")
    if isinstance(cost, dict) and (cost["source"] == "unknown") != (cost["usd"] is None):
        errors.append("cost: usd is null exactly when source is unknown (an unknown cost is never zero)")
    area = record.get("area")
    if isinstance(area, list) and (not area or len(set(area)) != len(area)):
        errors.append("area must be non-empty without duplicates (use ['unknown'])")
    return errors


def validate_record(record: Any, schema: Dict[str, Any]) -> List[str]:
    errors = jsonschema_lite.validate(record, schema)
    if not errors:
        errors = semantic_errors(record)
    return errors


class Store:
    def __init__(self) -> None:
        self.exists = False
        self.records: List[Dict[str, Any]] = []
        self.head = GENESIS


def parse_store(raw: bytes, schema: Dict[str, Any]) -> Store:
    """Parse and verify the whole file. Raises ``StoreError`` at the first inconsistent line."""
    store = Store()
    store.exists = True
    if not raw:
        return store
    if not raw.endswith(b"\n"):
        raise StoreError(raw.count(b"\n") + 1, "the file does not end with a newline (a line was edited or truncated by hand)")
    prev = GENESIS
    for number, line in enumerate(raw.split(b"\n")[:-1], start=1):
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            raise StoreError(number, "empty line")
        try:
            obj = json.loads(line.decode("utf-8"), parse_constant=decisions._reject_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise StoreError(number, f"not valid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise StoreError(number, "a line must be a JSON object")
        if canonical(obj).encode("utf-8") != line:
            raise StoreError(number, "not in canonical form (the line was edited or reformatted by hand)")
        problems = validate_record(obj, schema)
        if problems:
            raise StoreError(number, "invalid line: " + "; ".join(problems[:3]))
        if obj["prev_sha256"] != prev:
            raise StoreError(
                number,
                "prev_sha256 is not the genesis value (the first line was edited, or earlier lines were deleted)"
                if number == 1
                else f"prev_sha256 does not match line {number - 1} (it was edited, or a line was deleted or reordered)",
            )
        store.records.append(obj)
        prev = hashlib.sha256(line).hexdigest()
    store.head = prev
    return store


def store_path(root: Path) -> Path:
    return Path(root) / STORE_RELPATH


def load_store(root: Path) -> Store:
    """The verified store; a missing file is an empty store (``exists`` False)."""
    try:
        raw = store_path(root).read_bytes()
    except FileNotFoundError:
        return Store()
    except OSError as exc:
        raise RoutingError(f"cannot read {STORE_RELPATH.as_posix()}: {exc.strerror or exc}") from exc
    return parse_store(raw, load_schema())


def existing_line(records: List[Dict[str, Any]], rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The line a new assign, merge or escape would repeat (rounds are never deduplicated), or None.

    An assign for a known change id under a different role is a contradiction, not a repeat: it raises.
    """
    kind = rec["kind"]
    for r in records:
        if r["kind"] != kind:
            continue
        if kind == "assign" and r["change_id"] == rec["change_id"]:
            if r["role"] != rec["role"]:
                raise RoutingError(
                    f"change {rec['change_id']} is already assigned as role {r['role']}; "
                    f"--role {rec['role']} would be silently ignored (use another brief, or the recorded role)"
                )
            if r["area"] != rec["area"]:
                raise RoutingError(
                    f"change {rec['change_id']} is already assigned with area {r['area']}; "
                    f"area {rec['area']} would be silently ignored (use another brief, or the recorded area)"
                )
            if r["task_class"] != rec["task_class"]:
                raise RoutingError(
                    f"change {rec['change_id']} is already assigned as task_class {r['task_class']}; "
                    f"--task-class {rec['task_class']} would be silently ignored (use another brief, or the recorded task_class)"
                )
            return r
        if kind == "merge":
            if r["patch_id"] == rec["patch_id"]:
                return r
            if rec.get("change_id") is not None and r.get("change_id") == rec["change_id"]:
                return r
        if kind == "escape" and (r["change_id"], r["source"], r["ref"]) == (rec["change_id"], rec["source"], rec["ref"]):
            return r
    return None


def append_record(root: Path, record: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Verify the store, chain ``record`` onto it, validate, append one line.

    Returns ``(line, created)``. The repeat check runs here under the lock, so two concurrent callers cannot both
    append the same assign, merge or escape; a repeat returns the existing line with ``created`` False.
    """
    schema = load_schema()
    with decisions._decision_lock(root):
        store = load_store(root)  # a broken store is never appended to
        repeat = existing_line(store.records, record)
        if repeat is not None:
            return repeat, False
        final = dict(record, prev_sha256=store.head)
        problems = validate_record(final, schema)
        if problems:
            raise RoutingError("invalid line: " + "; ".join(problems[:5]))
        path = store_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (canonical(final) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            with os.fdopen(fd, "ab") as fh:
                fh.write(data)
        except OSError as exc:
            raise RoutingError(f"cannot write {STORE_RELPATH.as_posix()}: {exc.strerror or exc}") from exc
        return final, True


def _base(kind: str, **fields: Any) -> Dict[str, Any]:
    return dict({"schema": SCHEMA_ID, "kind": kind, "created_at": decisions.fmt_ts(decisions.utc_now())}, **fields)


# --------------------------------------------------------------------------- assign


def normalise_brief(text: str) -> str:
    """The brief as the change id sees it: LF line ends, no trailing blanks, no leading or trailing blank lines."""
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()


def change_id_for(brief: str, base_sha: Optional[str]) -> str:
    return hashlib.sha256((normalise_brief(brief) + "\n" + (base_sha or "")).encode("utf-8")).hexdigest()[:CHANGE_ID_LEN]


_SCOPE_HEADING = re.compile(
    r"^#{1,6}[ \t]+(?:(?P<w>\*{1,2}|_{1,2}|`)(?:write[ \t]+)?scope(?::?(?P=w)|(?P=w):?)|(?:write[ \t]+)?scope:?)[ \t]*$",
    re.IGNORECASE,
)
_SCOPE_LABEL = re.compile(
    r"^(?P<prefix>[ \t]*(?:(?:[-*+]|\d+\.|#{1,6})[ \t]+)?)(?:(?P<w>\*{1,2}|_{1,2}|`)(?:write[ \t]+)?scope(?:(?P=w)[ \t]*:|:[ \t]*(?P=w))|(?:write[ \t]+)?scope[ \t]*:)[ \t]*(?P<rest>.*)$",
    re.IGNORECASE,
)
_FIELD_LABEL = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d+\.)[ \t]+)?(?:(?P<w>\*{1,2}|_{1,2}|`)(?P<name1>[A-Za-z][A-Za-z0-9_ -]{0,40})(?:(?P=w)[ \t]*:|:[ \t]*(?P=w))|(?P<name2>[A-Za-z][A-Za-z0-9_ -]{0,40})[ \t]*:)(?P<rest>.*)$",
)
_BULLET_LINE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.)[ \t]+")
_CLASS_LINE = re.compile(r"^\W*task[_ ]class\W*:\s*([A-Za-z]+)", re.IGNORECASE | re.MULTILINE)
_SCOPE_PATH_TOKEN = re.compile(r"^[A-Za-z0-9_.\-*]+(?:/[A-Za-z0-9_.\-*]+)*/?\Z")
_REVERT_LINE = re.compile(r"^This reverts commit ([0-9a-f]{7,64})\b", re.IGNORECASE | re.MULTILINE)


def _indent_width(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _is_non_scope_field(line: str, root: Optional[Path] = None) -> bool:
    """True when ``line`` starts a non-scope label (never an existing backticked repo-root path bullet)."""
    if _SCOPE_LABEL.match(line):
        return False
    m = _FIELD_LABEL.match(line)
    if m is None:
        return False
    if m.group("w") == "`" and root is not None:
        name = m.group("name1") or ""
        if name and (Path(root) / name).exists():
            return False
    return True


def _skip_non_scope_field(lines: Sequence[str], idx: int, root: Optional[Path] = None) -> int:
    """Advance past a non-scope field line (e.g. ``Out of scope:`` / ``Frozen Contracts:``) and its continuation."""
    header = lines[idx]
    header_is_bullet = bool(_BULLET_LINE.match(header))
    base_indent = _indent_width(header)
    m = _FIELD_LABEL.match(header)
    after_colon = m.group("rest").strip() if m is not None else ""
    i = idx + 1
    seen_item = False
    while i < len(lines):
        nxt = lines[i]
        ns = nxt.strip()
        if not ns:
            if not header_is_bullet and not after_colon and not seen_item:
                j = i + 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if j < len(lines):
                    jline = lines[j]
                    jns = jline.strip()
                    if (
                        not re.match(r"^#{1,6}[ \t]+", jns)
                        and not re.match(r"^-{3,}[ \t]*$", jns)
                        and not _SCOPE_LABEL.match(jline)
                        and not _is_non_scope_field(jline, root=root)
                    ):
                        i = j
                        continue
            break
        if re.match(r"^#{1,6}[ \t]+", ns) or re.match(r"^-{3,}[ \t]*$", ns):
            break
        if _SCOPE_LABEL.match(nxt) or _is_non_scope_field(nxt, root=root):
            break
        if _indent_width(nxt) > base_indent:
            i += 1
            seen_item = True
            continue
        if not header_is_bullet and not after_colon:
            i += 1
            seen_item = True
            continue
        break
    return i


def _scope_chunks(brief: str, root: Optional[Path] = None) -> List[str]:
    """Extract inline, multi-line bullet, and heading ``Scope`` / ``Write Scope`` sections.

    Excludes unrelated headings/fields such as ``Out of scope:``, ``Frozen Contracts:``, or ``Scope freeze:``.
    """
    lines = brief.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    chunks: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if _SCOPE_HEADING.match(stripped):
            i += 1
            body: List[str] = []
            while i < len(lines):
                nxt = lines[i]
                ns = nxt.strip()
                if re.match(r"^#{1,6}[ \t]+", ns) or re.match(r"^-{3,}[ \t]*$", ns):
                    break
                m_lbl = _SCOPE_LABEL.match(nxt)
                if m_lbl:
                    inline = m_lbl.group("rest").strip()
                    if inline:
                        body.append(inline)
                    i += 1
                    continue
                if _is_non_scope_field(nxt, root=root):
                    i = _skip_non_scope_field(lines, i, root=root)
                    continue
                if ns:
                    body.append(nxt)
                i += 1
            if body:
                chunks.append("\n".join(body))
            continue
        match = _SCOPE_LABEL.match(line)
        if match:
            header_is_bullet = bool(_BULLET_LINE.match(line))
            base_indent = _indent_width(line)
            inline = match.group("rest").strip()
            body = [inline] if inline else []
            seen_item = bool(inline)
            i += 1
            while i < len(lines):
                nxt = lines[i]
                ns = nxt.strip()
                if not ns:
                    if not header_is_bullet and not inline and not seen_item:
                        j = i + 1
                        while j < len(lines) and not lines[j].strip():
                            j += 1
                        if j < len(lines):
                            jline = lines[j]
                            if (
                                (_BULLET_LINE.match(jline) and not _is_non_scope_field(jline, root=root))
                                or _indent_width(jline) > base_indent
                            ):
                                i = j
                                continue
                    break
                if re.match(r"^#{1,6}[ \t]+", ns) or re.match(r"^-{3,}[ \t]*$", ns):
                    break
                nxt_indent = _indent_width(nxt)
                if nxt_indent > base_indent:
                    if _is_non_scope_field(nxt, root=root):
                        i = _skip_non_scope_field(lines, i, root=root)
                        continue
                    body.append(nxt)
                    seen_item = True
                    i += 1
                    continue
                if not header_is_bullet and not inline and _BULLET_LINE.match(nxt) and not _is_non_scope_field(nxt, root=root):
                    body.append(nxt)
                    seen_item = True
                    i += 1
                    continue
                break
            if body:
                chunks.append("\n".join(body))
            continue
        i += 1
    return chunks


def _scope_top(raw: str, root: Optional[Path] = None, *, allow_bare: bool = False) -> Optional[str]:
    cleaned = raw.strip().rstrip(",;")
    if not cleaned or cleaned.startswith("-"):
        return None
    has_sep = ("/" in cleaned) or ("\\" in cleaned)
    path = findings.normalize_path(cleaned)
    if not path or not _SCOPE_PATH_TOKEN.match(path):
        return None
    top = path.split("/", 1)[0]
    if not top or top in (".", "..") or any(ch in top for ch in "*?["):
        return None
    if not has_sep and not allow_bare:
        if root is None or not (Path(root) / path).exists():
            return None
    return top


def brief_area(brief: str, root: Optional[Path] = None) -> List[str]:
    """Top-level paths of the declared scope lease (``Scope`` / ``Write Scope``), else ``['unknown']``."""
    chunks = _scope_chunks(brief, root=root)
    if not chunks:
        return ["unknown"]
    text = "\n".join(chunks)
    backticked = re.findall(r"`([^`]+)`", text)
    slash_paths = re.findall(r"[^\s,;]+/[^\s,;]*", text)
    tops = {t for tok in backticked if (t := _scope_top(tok, root=root)) is not None}
    if not tops:
        tops = {t for tok in slash_paths if (t := _scope_top(tok, root=root)) is not None}
    return sorted(tops)[:20] or ["unknown"]


def brief_task_class(brief: str, flag: Optional[str]) -> str:
    if flag is not None:
        if flag not in TASK_CLASSES and flag != "unknown":
            raise RoutingError(f"--task-class must be one of {list(TASK_CLASSES)} or unknown")
        return flag
    match = _CLASS_LINE.search(brief)
    found = match.group(1).lower() if match else "unknown"
    return found if found in TASK_CLASSES else "unknown"


def _read_brief(cwd: Path, path: str) -> str:
    target = Path(path)
    if not target.is_absolute():
        target = Path(cwd) / target
    try:
        return target.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RoutingError(f"cannot read the brief {path}: {getattr(exc, 'strerror', None) or exc}") from exc


def _active_path(root: Path) -> Path:
    return Path(root) / ACTIVE_RELPATH


def read_active(root: Path) -> Dict[str, str]:
    try:
        data = json.loads(_active_path(root).read_text(encoding="utf-8"), parse_constant=decisions._reject_constant)
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _write_active_locked(root: Path, active: Dict[str, str]) -> None:
    path = _active_path(root)
    if not active:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(active, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def set_active(root: Path, branch: Optional[str], change_id: str) -> None:
    with decisions._decision_lock(root):
        active = read_active(root)
        active[branch or ""] = change_id
        _write_active_locked(root, active)


def clear_active(root: Path, change_ids: Iterable[str]) -> List[Tuple[str, str]]:
    """Remove any active branch entries pointing at ``change_ids``; returns sorted ``(branch, change_id)`` removed."""
    targets = set(change_ids)
    if not targets or not _active_path(root).is_file():
        return []
    with decisions._decision_lock(root):
        if not _active_path(root).is_file():
            return []
        active = read_active(root)
        removed = sorted((b, cid) for b, cid in active.items() if cid in targets)
        if not removed:
            return []
        for branch, _ in removed:
            active.pop(branch, None)
        _write_active_locked(root, active)
        return removed


def clear_active_branch(root: Path, branch: Optional[str], expected: Optional[str] = None) -> bool:
    """Remove one branch entry from ``routing-active.json`` (optionally only when matching ``expected``)."""
    if not _active_path(root).is_file():
        return False
    key = branch or ""
    with decisions._decision_lock(root):
        if not _active_path(root).is_file():
            return False
        active = read_active(root)
        if key not in active:
            return False
        if expected is not None and active[key] != expected:
            return False
        del active[key]
        _write_active_locked(root, active)
        return True


def harness_digest(root: Path) -> str:
    """Deterministic sha256 over the active harness Markdown files (``AGENTS.md``, principles, playbooks, skills)."""
    root_path = Path(root)
    base = root_path / ".verifyrig" if (root_path / ".verifyrig" / "AGENTS.md").is_file() else root_path
    candidates: List[Path] = []
    agents = base / "AGENTS.md"
    if agents.is_file():
        candidates.append(agents)
    for pattern in ("principles/*.md", "playbooks/*.md", "skills/*/SKILL.md"):
        candidates.extend(sorted(p for p in base.glob(pattern) if p.is_file()))
    h = hashlib.sha256()
    for path in sorted(candidates, key=lambda p: p.relative_to(base).as_posix()):
        rel = path.relative_to(base).as_posix().encode("utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii")
        h.update(rel + b"\0" + digest + b"\n")
    return h.hexdigest()


def _assignment_view(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "change_id": rec["change_id"],
        "model": rec["assigned"]["model"],
        "effort": rec["assigned"]["effort"],
        "exploration": rec["exploration"],
        "role": rec["role"],
        "task_class": rec["task_class"],
        "area": rec["area"],
    }


def _areas_from_flag(raw_areas: Sequence[str]) -> List[str]:
    tops = set()
    for raw in raw_areas:
        if any(ch in raw for ch in "*?["):
            raise RoutingError(f"--area {raw!r} must be a repository-relative path without wildcards or '..'")
        top = _scope_top(raw, allow_bare=True)
        if top is None:
            raise RoutingError(f"--area {raw!r} must be a repository-relative path without wildcards or '..'")
        tops.add(top)
    return sorted(tops)[:20] or ["unknown"]


def cmd_assign(root: Path, cwd: Path, args: Any) -> int:
    brief_arg = getattr(args, "brief", None)
    goal_arg = getattr(args, "goal", None)
    area_args = getattr(args, "area", None) or []
    if (brief_arg is None) == (goal_arg is None):
        raise RoutingError("pass exactly one of --brief FILE (or '-') or --goal TEXT")
    if args.task_class is not None and args.task_class not in TASK_CLASSES and args.task_class != "unknown":
        raise RoutingError(f"--task-class must be one of {list(TASK_CLASSES)} or unknown")
    if goal_arg is not None:
        goal_text = goal_arg.strip()
        if not goal_text:
            raise RoutingError("--goal must not be empty")
        areas = _areas_from_flag(area_args) if area_args else ["unknown"]
        task_class = args.task_class if args.task_class is not None else "unknown"
        scope_line = ", ".join(f"`{a}/`" for a in areas)
        brief = f"# Brief\n- **Goal**: {goal_text}\n- **Scope**: {scope_line}\n- **task_class**: {task_class}\n"
    elif brief_arg == "-":
        try:
            brief = sys.stdin.buffer.read().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RoutingError(f"cannot read brief from stdin: {getattr(exc, 'strerror', None) or exc}") from exc
        areas = _areas_from_flag(area_args) if area_args else brief_area(brief, root=root)
        task_class = brief_task_class(brief, args.task_class)
    else:
        brief = _read_brief(cwd, brief_arg)
        areas = _areas_from_flag(area_args) if area_args else brief_area(brief, root=root)
        task_class = brief_task_class(brief, args.task_class)
    profile = profiles.load(root)
    if profile is None:
        raise RoutingError("no installed profile (.verifyrig/profile.yaml): the assignment is the profile's mapping")
    tier = profile.data["roles"][args.role]["tier"]
    spec = profile.tiers[tier]
    binding = patchid.resolve_binding(Path(cwd), base=args.base)
    change_id = change_id_for(brief, binding.base_sha)
    # a repeat of a known change id returns the recorded line (and refuses a different role); the check runs
    # under the store lock inside append_record
    existing, _ = append_record(
        root,
        _base(
            "assign",
            change_id=change_id,
            role=args.role,
            task_class=task_class,
            area=areas,
            brief_sha256=hashlib.sha256(normalise_brief(brief).encode("utf-8")).hexdigest(),
            harness_sha256=harness_digest(root),
            base_sha=binding.base_sha,
            assigned={"model": spec["model"], "effort": spec.get("effort")},
            harness=profile.harness,
            exploration=False,
        ),
    )
    set_active(root, verdict.current_branch(root), change_id)
    view = _assignment_view(existing)
    if args.json:
        print(json.dumps(view, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(f"change_id: {view['change_id']}")
        print(f"model: {view['model']}")
        print(f"effort: {view['effort'] if view['effort'] is not None else '(none)'}")
        print(f"exploration: {str(view['exploration']).lower()}")
    return EXIT_OK


# --------------------------------------------------------------------------- round (called by verdict record / review --runner)


def storage_ignored(root: Path) -> bool:
    """True when ``.verifyrig/.gitignore`` keeps the local telemetry out of git (or storage is committed)."""
    try:
        if verdict.load_config(root).storage == "committed":
            return True
        text = (Path(root) / ".verifyrig" / ".gitignore").read_text(encoding="utf-8")
    except (OSError, verdict.ConfigError):
        return False
    return any(line.strip().rstrip("/") == "telemetry" for line in text.splitlines())


def _prior_pass_on_base(root: Path, store: Store, change_id: str, doc: Dict[str, Any]) -> bool:
    """True when an earlier PASS round for ``change_id`` is already an ancestor of a merge-target base."""
    if doc.get("scope") != "range":
        return False
    base_info = doc.get("base") or {}
    cur_base_ref = base_info.get("ref") or ""
    cur_base = base_info.get("sha")
    cur_patch = doc.get("patch_id")
    if not cur_base or not _is_merge_target_base(root, cur_base_ref, cur_base):
        return False
    for rec in store.records:
        if rec["kind"] != "round" or rec.get("change_id") != change_id:
            continue
        if rec["verdict"] != "PASS" or rec["patch_id"] == cur_patch or rec["patch_id"] == patchid.EMPTY:
            continue
        raw, prev_doc = _stored_verdict(root, rec["patch_id"])
        if raw is None or prev_doc is None or hashlib.sha256(raw).hexdigest() != rec["verdict_sha256"]:
            continue
        prev_head = prev_doc.get("head")
        if prev_doc.get("scope") == "range" and prev_head:
            if _git(root, "merge-base", "--is-ancestor", prev_head, cur_base)[0] == 0:
                return True
    return False


def record_round(root: Path, doc: Dict[str, Any], cost: Optional[Dict[str, Any]] = None) -> List[str]:
    """Append the ``round`` line for a verdict just written. Returns warnings; never raises, never changes the verdict."""
    if (doc.get("verifier") or {}).get("attested_by") == "kit-manifest":
        return []  # deterministic kit upgrades are excluded from model-routing telemetry (design v0.9)
    warnings: List[str] = []
    try:
        raw = verdict.verdict_path(root, doc["patch_id"]).read_bytes()
        store = load_store(root)
        known = {r["change_id"] for r in store.records if r["kind"] == "assign"}
        merged_cids = {r["change_id"] for r in store.records if r["kind"] == "merge" and r.get("change_id")}
        branch_key = doc.get("branch") or ""
        branch_label = branch_key or "(detached)"
        raw_active = read_active(root).get(branch_key)
        change_id = raw_active if raw_active in known else None
        detached_warn = False
        if change_id is not None and change_id in merged_cids:
            stale = change_id
            change_id = None
            detached_warn = True
            clear_active_branch(root, branch_key, expected=stale)
            warnings.append(
                f"active routing assignment {stale} on branch {branch_label} is already merged; "
                "cleared active pointer and recorded round as unassigned (run `vr routing assign` for the new task)"
            )
        elif change_id is not None and _prior_pass_on_base(root, store, change_id, doc):
            stale = change_id
            change_id = None
            detached_warn = True
            clear_active_branch(root, branch_key, expected=stale)
            warnings.append(
                f"active routing assignment {stale} on branch {branch_label} already landed on base; "
                "cleared active pointer and recorded round as unassigned (run `vr routing link` and `vr routing assign`)"
            )
        elif not detached_warn and change_id is None and store.exists and known:
            warnings.append(
                f"no active routing assignment on branch {branch_label}; "
                "round recorded as unassigned (run `vr routing assign` at task start)"
            )
        finals = [f.get("final") for f in doc.get("findings", [])]
        author = doc.get("author") or {}
        append_record(
            root,
            _base(
                "round",
                change_id=change_id,
                round=doc["round"],
                patch_id=doc["patch_id"],
                verdict_sha256=hashlib.sha256(raw).hexdigest(),
                verdict=doc["verdict"],
                reviewed=doc["verdict"] in ("PASS", "FAIL") and bool((doc.get("findings_document") or {}).get("valid")),
                author={"model": author.get("model"), "effort": author.get("effort")},
                attested_by=doc["verifier"]["attested_by"],
                confirmed=finals.count("CONFIRMED"),
                plausible=finals.count("PLAUSIBLE"),
                cost=cost or {"source": "unknown", "usd": None},
            ),
        )
        if not store.exists and not storage_ignored(root):
            warnings.append(
                "telemetry/ is not in .verifyrig/.gitignore: add the line (or re-run the installer), or the next "
                "`vr gate --full` sees a dirty tree"
            )
    except Exception as exc:  # noqa: BLE001 - telemetry must never turn a verdict into anything else
        warnings.append(f"routing telemetry not written ({exc}); `vr routing check` reports the gap")
    return warnings


def cost_from_args(usd: Optional[float], source: Optional[str]) -> Optional[Dict[str, Any]]:
    """The ``cost`` object for ``--cost-usd`` / ``--cost-source`` (None when absent: recorded as unknown)."""
    if usd is None and source is None:
        return None
    if usd is None or source is None:
        raise RoutingError("--cost-usd and --cost-source go together")
    if source not in COST_SOURCES:
        raise RoutingError(f"--cost-source must be one of {list(COST_SOURCES)}")
    if not (usd >= 0) or usd == float("inf"):
        raise RoutingError("--cost-usd must be a finite number of at least 0")
    return {"source": source, "usd": usd}


# --------------------------------------------------------------------------- link


def _git(root: Path, *args: str) -> Tuple[int, str]:
    rc, out, _ = patchid._git_real(root, *args)
    return rc, out.strip()


_PYTHON = re.compile(r"^(python[0-9.]*|py)$")
ESCAPE_HOOKS = ("post-merge", "post-commit")
ESCAPE_CI_FILES = (".gitlab-ci.yml", "azure-pipelines.yml", "Jenkinsfile")
ESCAPE_REQUIRED = ("--change-id", "--source")
ESCAPE_REFUSED = ("--help", "-h")


_CONTROL = {"||", "&&", ";", "|", "&"}


def runs_vs_command(line: str, words: Sequence[str], required_flags: Sequence[str] = (), refused_flags: Sequence[str] = ()) -> bool:
    """True when ``line`` is a shell or CI command line that runs ``vr <words>`` (``routing escape``).

    The program is ``vr`` / ``vr.py`` itself or ``python``, ``python3.x`` or ``py`` (with flags) running it; a
    comment, an ``echo`` of the text, or the words appearing anywhere else on the line do not count. The command's own
    arguments (up to the first ``||``, ``&&``, ``;`` or ``|``) must carry every ``required_flags`` (as ``--flag`` or
    ``--flag=value``) and none of ``refused_flags``. This is a static reading of the text: it cannot tell that the
    command really runs, that the step is reachable or that its values are real.
    """
    text = line.strip()
    if not text or text.startswith("#"):
        return False
    for prefix in ("- ", "run:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    try:
        lexer = shlex.shlex(text, posix=False)  # keeps Windows backslashes in paths
        lexer.whitespace_split = True
        lexer.commenters = "#"
        tokens = [t.strip("\"'") for t in lexer]
    except ValueError:
        return False

    def base(token: str) -> str:
        return re.split(r"[\\/]", token)[-1]

    for i, token in enumerate(tokens[:4]):
        if base(token) in ("vr", "vr.py"):
            head = tokens[:i]
            starts_ok = i == 0 or (_PYTHON.match(base(head[0])) and all(h.startswith("-") for h in head[1:]))
            if not starts_ok or list(tokens[i + 1:i + 1 + len(words)]) != list(words):
                return False
            args: List[str] = []
            for t in tokens[i + 1 + len(words):]:
                if t in _CONTROL or t.endswith(";"):
                    break
                args.append(t)
            names = {a.split("=", 1)[0] for a in args}
            return all(f in names for f in required_flags) and not any(f in names for f in refused_flags)
    return False


def escape_detection_active(root: Path) -> bool:
    """An escape writer is configured: the verifyrig ``post-commit`` shim, or a git ``post-merge``/``post-commit``
    hook or CI file line running ``vr routing escape`` with ``--change-id`` and ``--source`` and without ``--help``
    (see ``runs_vs_command``). Nothing else counts, and nothing is inferred: without one, a merged change's escape
    status is unknown (``inactive``), never clean. Known limit: this is a static reading of the files; it does not
    prove the step runs, is reachable, or passes real values.
    """
    from . import hooks

    paths: List[Path] = []
    rc, hooks_dir = _git(root, "rev-parse", "--git-path", "hooks")
    if rc == 0 and hooks_dir:
        hdir = Path(root) / hooks_dir
        if hooks.is_post_commit_shim(hdir / "post-commit"):
            return True
        paths += [hdir / name for name in ESCAPE_HOOKS]
    paths += sorted((Path(root) / ".github" / "workflows").glob("*.y*ml"))
    paths += [Path(root) / name for name in ESCAPE_CI_FILES]
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if any(runs_vs_command(line, ("routing", "escape"), ESCAPE_REQUIRED, ESCAPE_REFUSED) for line in lines):
            return True
    return False


def find_merge(root: Path, doc: Dict[str, Any], base_ref: str) -> Optional[str]:
    """The commit on ``base_ref`` that carries this verdict's content, or None.

    Merge or fast-forward: the verdict's head is an ancestor of the base branch (the merge commit, or the head
    itself). Squash or rebase: a first-parent commit whose own diff has the verdict's patch-id (scan limited to
    ``LINK_SCAN_LIMIT`` commits since the verdict's base).
    """
    head, base_sha = doc.get("head"), (doc.get("base") or {}).get("sha")
    if not head:
        return None
    if _git(root, "merge-base", "--is-ancestor", head, base_ref)[0] == 0:
        rc, fp = _git(root, "rev-list", "--first-parent", base_ref)
        first_parent = fp.split() if rc == 0 else []
        if head in first_parent:
            return head
        rc, path = _git(root, "rev-list", "--first-parent", "--ancestry-path", "--reverse", f"{head}..{base_ref}")
        return path.split()[0] if rc == 0 and path else None
    if not base_sha:
        return None
    rc, listing = _git(root, "rev-list", "--first-parent", f"--max-count={LINK_SCAN_LIMIT}", f"{base_sha}..{base_ref}")
    for commit in listing.split() if rc == 0 else []:
        rc, parent = _git(root, "rev-parse", f"{commit}^")
        if rc != 0:
            continue
        try:
            binding, _ = patchid.compute(root, base=parent, head=commit)
        except patchid.PatchIdError:
            continue
        if binding.patch_id != patchid.EMPTY and binding.patch_id == doc.get("patch_id"):
            return commit
    return None


def _latest_rounds(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        if rec["kind"] == "round":
            out[rec["patch_id"]] = rec  # a re-recorded patch-id supersedes its earlier line
    return out


def _stored_verdict(root: Path, patch_id: str) -> Tuple[Optional[bytes], Optional[Dict[str, Any]]]:
    path = verdict.verdict_path(root, patch_id)
    try:
        raw = path.read_bytes()
        doc = json.loads(raw.decode("utf-8-sig"), parse_constant=decisions._reject_constant)
    except (OSError, ValueError):
        return None, None
    return raw, doc if isinstance(doc, dict) else None


def _resolve_auto_link_base(root: Path, cwd: Path, base: Optional[str]) -> Tuple[str, str]:
    """Resolve base ref for ``post-commit`` auto-link, preferring ``origin/HEAD`` over feature ``@{upstream}``."""
    if any(ref is not None for _, ref in patchid._explicit_bases(root, base)):
        return patchid.resolve_base_ref(Path(cwd), base=base)
    rc, sha = _git(root, "rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}")
    if rc == 0 and sha:
        rc_s, sym = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if rc_s == 0 and sym.startswith("refs/remotes/"):
            return sym[len("refs/remotes/"):], sha
        return "origin/HEAD", sha
    return patchid.resolve_base_ref(Path(cwd), base=None)


def _is_merge_target_base(root: Path, base_ref: str, base_sha: Optional[str] = None) -> bool:
    """True only when ``base_ref`` resolves to the default/trunk branch (and not the checked-out local branch)."""
    if not base_ref:
        return False
    rc, sym = _git(root, "rev-parse", "--symbolic-full-name", base_ref)
    if rc != 0 or not sym:
        return False
    if sym.startswith("refs/remotes/"):
        if sym == "refs/remotes/origin/HEAD":
            return True
        rc_oh, oh_sym = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if rc_oh == 0 and oh_sym and sym == oh_sym:
            return True
        rest = sym[len("refs/remotes/"):]
        remote_branch = rest.split("/", 1)[1] if "/" in rest else ""
        return remote_branch in ladder._TRUNK_BRANCHES
    if sym.startswith("refs/heads/"):
        local_branch = sym[len("refs/heads/"):]
        if local_branch not in ladder._TRUNK_BRANCHES:
            return False
        rc_h, head_sym = _git(root, "symbolic-ref", "--quiet", "HEAD")
        if rc_h == 0 and head_sym:
            return sym != head_sym
        rc_hs, head_sha = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        return rc_hs == 0 and bool(base_sha) and head_sha != base_sha
    return False


_is_safe_auto_link_base = _is_merge_target_base


def link_merges(
    root: Path,
    cwd: Path,
    base: Optional[str] = None,
    *,
    auto_only: bool = False,
    emit: Optional[Any] = None,
) -> Tuple[int, int, List[Tuple[str, str]], bool, Optional[str]]:
    """Link PASS rounds that reached ``base`` and clear merged active pointers.

    Returns ``(linked, pending, cleared_active, escape_active, base_ref)``.
    With ``auto_only=True``, skips git work when no unlinked PASS exists and refuses to link
    against the currently checked-out branch (or its non-trunk upstream tracking ref).
    """
    if auto_only and not store_path(root).is_file():
        return 0, 0, [], False, None
    store = load_store(root)
    merged_records = [r for r in store.records if r["kind"] == "merge"]
    merged = {r["patch_id"] for r in merged_records}
    merged_cids = {r["change_id"] for r in merged_records if r.get("change_id")}
    cleared = clear_active(root, merged_cids) if merged_cids else []
    candidates = [
        (patch_id, rec)
        for patch_id, rec in _latest_rounds(store.records).items()
        if rec["verdict"] == "PASS"
        and patch_id not in merged
        and patch_id != patchid.EMPTY
        and not (rec.get("change_id") and rec["change_id"] in merged_cids)
    ]
    if auto_only and not candidates:
        return 0, 0, cleared, False, None
    try:
        if auto_only:
            base_ref, base_sha = _resolve_auto_link_base(root, cwd, base)
        else:
            base_ref, base_sha = patchid.resolve_base_ref(Path(cwd), base=base)
    except patchid.PatchIdError:
        if auto_only:
            return 0, 0, cleared, False, None
        raise
    if auto_only and not _is_safe_auto_link_base(root, base_ref, base_sha):
        return 0, len(candidates), cleared, False, base_ref
    active = escape_detection_active(root)
    linked, pending = 0, 0
    seen_merged_cids = set(merged_cids)
    new_merged_cids: List[str] = []
    for patch_id, rec in reversed(candidates):
        cid = rec.get("change_id")
        if cid and cid in seen_merged_cids:
            continue
        raw, doc = _stored_verdict(root, patch_id)
        if raw is None or doc is None or hashlib.sha256(raw).hexdigest() != rec["verdict_sha256"]:
            if emit is not None:
                emit(f"routing link: skipped {patch_id[:12]}: its stored verdict is missing or differs from the telemetry line")
            pending += 1
            continue
        merged_sha = find_merge(root, doc, base_ref) if doc.get("scope") == "range" else None
        if merged_sha is None:
            pending += 1
            continue
        _, created = append_record(
            root,
            _base(
                "merge",
                change_id=cid,
                patch_id=patch_id,
                merged_sha=merged_sha,
                escape_detection="active" if active else "inactive",
            ),
        )
        if not created:  # another `vr routing link` got there first
            if cid:
                seen_merged_cids.add(cid)
            continue
        linked += 1
        if cid:
            seen_merged_cids.add(cid)
            new_merged_cids.append(cid)
        if emit is not None:
            emit(
                f"routing link: {patch_id[:12]} merged as {merged_sha[:12]} "
                f"(escape detection {'active' if active else 'inactive'})"
            )
    if new_merged_cids:
        cleared.extend(clear_active(root, new_merged_cids))
    return linked, pending, cleared, active, base_ref


def cmd_link(root: Path, cwd: Path, args: Any) -> int:
    linked, pending, cleared, active, base_ref = link_merges(root, cwd, base=args.base, emit=print)
    for branch, cid in cleared:
        print(f"routing link: cleared active assignment for {branch or '(detached)'} ({cid})")
    print(f"routing link: {linked} linked, {pending} PASS not on {base_ref} yet")
    if not active and (linked > 0 or pending > 0 or store_path(root).is_file()):
        print(
            "routing link: hint: escape_detection is inactive; run `vr hooks install --post-commit` "
            "(or configure `vr routing escape` in CI) so merged changes mature for escape_rate"
        )
    return EXIT_OK


def record_revert_escapes(root: Path) -> List[Tuple[str, str]]:
    """Record ``escape`` (``source='revert'``) for any ``This reverts commit <sha>`` in ``HEAD``."""
    if not store_path(root).is_file():
        return []
    rc_h, head_sha = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if rc_h != 0 or not head_sha:
        return []
    rc_m, msg = _git(root, "log", "-1", "--pretty=%B", head_sha)
    if rc_m != 0 or not msg:
        return []
    targets = _REVERT_LINE.findall(msg)
    if not targets:
        return []
    store = load_store(root)
    # Match routing_report.assemble(): ignore post-merge rounds and duplicate merges for already-merged changes.
    merged_cids = set()
    post_merge_patches = set()
    merges: List[Dict[str, Any]] = []
    for rec in store.records:
        kind = rec["kind"]
        cid = rec.get("change_id")
        if kind == "round" and cid and cid in merged_cids:
            post_merge_patches.add((cid, rec["patch_id"]))
        elif kind == "merge" and cid:
            if (cid, rec["patch_id"]) in post_merge_patches or cid in merged_cids:
                continue
            merged_cids.add(cid)
            merges.append(rec)
    if not merges:
        return []
    recorded: List[Tuple[str, str]] = []
    seen_cids = set()
    for target in targets:
        t_low = target.lower()
        rc_r, full_sha = _git(root, "rev-parse", "--verify", "--quiet", f"{t_low}^{{commit}}")
        if rc_r == 0 and full_sha:
            hits = [r["change_id"] for r in merges if str(r.get("merged_sha", "")).lower() == full_sha.lower()]
        else:
            matched_shas = {str(r.get("merged_sha", "")).lower() for r in merges if str(r.get("merged_sha", "")).lower().startswith(t_low)}
            if len(matched_shas) != 1:
                continue
            only_sha = next(iter(matched_shas))
            hits = [r["change_id"] for r in merges if str(r.get("merged_sha", "")).lower() == only_sha]
        if not hits:
            continue
        for cid in dict.fromkeys(hits):
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            _, created = append_record(root, _base("escape", change_id=cid, source="revert", ref=head_sha))
            if created:
                recorded.append((cid, head_sha))
    return recorded


# --------------------------------------------------------------------------- escape


def cmd_escape(root: Path, args: Any) -> int:
    if not re.fullmatch(r"[0-9a-f]{16}", args.change_id):
        raise RoutingError("--change-id must be a 16-hex change id printed by `vr routing assign`")
    if args.source not in ESCAPE_SOURCES:
        raise RoutingError(f"--source must be one of {list(ESCAPE_SOURCES)}")
    ref = args.ref.strip()
    if not ref or len(ref) > 200 or any(ch in ref for ch in "\r\n"):
        raise RoutingError("--ref must be one short line (a PR number, a commit sha, an audit id)")
    store = load_store(root)
    if not any(r["kind"] == "assign" and r["change_id"] == args.change_id for r in store.records):
        raise RoutingError(f"no assign line for change id {args.change_id}")
    _, created = append_record(root, _base("escape", change_id=args.change_id, source=args.source, ref=ref))
    if not created:
        print(f"routing escape: already recorded for {args.change_id} ({args.source} {ref})")
        return EXIT_OK
    print(f"routing escape: recorded {args.source} {ref} for {args.change_id}")
    return EXIT_OK


# --------------------------------------------------------------------------- check


def cmd_check(root: Path) -> int:
    try:
        store = load_store(root)
    except StoreError as exc:
        print(f"routing check: INCONCLUSIVE -- {STORE_RELPATH.as_posix()} {exc} (the chain is broken or the file is invalid)")
        return EXIT_BROKEN
    if not store.exists:
        print(f"routing check: no {STORE_RELPATH.as_posix()} (no telemetry yet)")
        return EXIT_OK
    problems: List[str] = []
    changes = {r["change_id"] for r in store.records if r["kind"] == "assign"}
    for number, rec in enumerate(store.records, start=1):
        if rec["kind"] != "assign" and rec["change_id"] is not None and rec["change_id"] not in changes:
            problems.append(f"line {number}: {rec['kind']} refers to change id {rec['change_id']}, which has no assign line")
    latest = _latest_rounds(store.records)
    for patch_id, rec in latest.items():
        raw, _ = _stored_verdict(root, patch_id)
        if raw is None:
            problems.append(f"round {patch_id[:12]}: the stored verdict .verifyrig/verdicts/{patch_id}.json is missing")
        elif hashlib.sha256(raw).hexdigest() != rec["verdict_sha256"]:
            problems.append(f"round {patch_id[:12]}: verdict_sha256 does not match the stored verdict (it was edited or replaced)")
    # a verdict recorded after telemetry began must have a round line: that is how a failed write shows up
    since = store.records[0]["created_at"] if store.records else ""
    vdir = Path(root) / verdict.VERDICTS_DIR
    for path in sorted(vdir.glob("*.json")) if vdir.is_dir() else []:
        if path.name.endswith(".runner.json"):
            continue
        _, doc = verdict._read_json(path)
        if (
            isinstance(doc, dict)
            and (doc.get("verifier") or {}).get("attested_by") != "kit-manifest"
            and str(doc.get("created_at", "")) >= since
            and doc.get("patch_id") not in latest
        ):
            problems.append(
                f"verdict {str(doc.get('patch_id'))[:12]} was recorded without a telemetry round line "
                "(a telemetry write failed or was skipped)"
            )
    if not storage_ignored(root):
        problems.append("telemetry/ is not in .verifyrig/.gitignore although verdict.storage is local: add the line")
    counts: Dict[str, int] = {}
    for rec in store.records:
        counts[rec["kind"]] = counts.get(rec["kind"], 0) + 1
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "empty"
    if problems:
        print(f"routing check: {len(problems)} problem(s) ({summary}; chain intact)")
        for p in problems:
            print(f"  - {p}")
        return EXIT_PROBLEMS
    print(f"routing check: ok ({summary}; chain intact, head {store.head[:12]})")
    return EXIT_OK


# --------------------------------------------------------------------------- CLI


def run(cwd: Path, args: Any) -> int:
    """Dispatch ``vr routing <assign|link|escape|check>``."""
    try:
        root = patchid.repo_toplevel(cwd)
        cmd = args.routing_command
        try:
            if cmd == "check":
                return cmd_check(root)
            if cmd == "report":
                from . import routing_report

                return routing_report.run(cwd, args)
            if cmd == "propose":
                from . import routing_propose

                return routing_propose.run(cwd, args)
            if cmd == "assign":
                return cmd_assign(root, cwd, args)
            if cmd == "link":
                return cmd_link(root, cwd, args)
            return cmd_escape(root, args)
        except StoreError as exc:
            sys.stderr.write(f"vr routing {cmd}: INCONCLUSIVE: {STORE_RELPATH.as_posix()} {exc}\n")
            return EXIT_BROKEN
    except (RoutingError, patchid.PatchIdError, profiles.ProfileError) as exc:
        sys.stderr.write(f"vr routing: config error: {getattr(exc, 'message', exc)}\n")
        hint = getattr(exc, "hint", "")
        if hint:
            sys.stderr.write(f"vr routing: hint: {hint}\n")
        return EXIT_CONFIG
