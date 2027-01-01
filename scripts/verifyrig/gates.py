"""Two-tier Layer 1 gate (design v0.5 §3.6).

``fast``: secret, bypass and test-weakening scans of the staged diff, then the
``tier: fast`` entries of ``.verifyrig/gates.json`` (an entry with ``changed_glob`` runs only
when a staged path matches, ``{changed}`` expands to the matching paths).
``full``: a clean tree is required, static scans over the range diff, then every entry; the
result is written to ``.verifyrig/run/<patch-id>/layer1.json``.

Result model: every check is a hard PASS or FAIL (the v0.4 0-100 score is gone). A gate run
reports exit 0 PASS, 1 FAIL, 2 INCONCLUSIVE (busy lock, dirty tree), 3 configuration error.
A malformed entry, an unknown ``tier`` or an unknown ``kind`` is a FAIL. One gate runs per worktree at a
time (``<git-dir>/verifyrig-gate.lock``, an OS lock released when the process dies; no PID probing).

Zero-test guard vs ``kind`` (optional, one of ``test``, ``e2e``, ``quality_gate``, ``check``): the guard
follows the command, never the label. A recognised runner (pytest, unittest) is always guarded. For any other
command, ``kind`` e2e/quality_gate/check only replaces the "unrecognised runner" note with
``kind=<kind> (zero-test guard not applied)``: a wrapper that runs pytest inside is not guarded.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from . import decisions, patchid

try:  # POSIX
    import fcntl  # type: ignore[import]
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt  # type: ignore[import]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = patchid.EXIT_CONFIG

TIERS = ("fast", "full")
ENTRY_KEYS = ("command", "allow_zero_tests", "tier", "changed_glob", "kind", "runner", "python")
# ``kind`` is an informational label for a custom (unrecognised-runner) command. It never switches the
# zero-test guard off: a recognised test runner is guarded whatever ``kind`` says (see ``run_entry``).
ENTRY_KINDS = ("test", "e2e", "quality_gate", "check")
ENTRY_RUNNERS = ("pytest", "unittest", "vitest", "jest", "playwright", "go-test", "cargo-test", "node-test")
CHANGED_TOKEN = "{changed}"
PYTHON_TOKEN = "{python}"
CHANGED_MAX_CHARS = 8000
DEFAULT_LOCK_WAIT = 300.0
LOCK_NAME = "verifyrig-gate.lock"
# Untracked files under these are verifyrig's own outputs, not a dirty tree.
OWN_OUTPUT_PREFIXES = (".verifyrig/run/", ".verifyrig/verdicts/")
# Routing telemetry (v0.7 §4) is data about reviews: the one store file, while it is a regular file, is excluded
# from the patch-id, so any state of it leaves the tree describing the same patch. Nothing else is exempt.
TELEMETRY_STORE = patchid.TELEMETRY_STORE
LAYER1_SCHEMA = "verifyrig/layer1@1"

CODE_CHECK_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".sh", ".bash", ".ps1", ".yml", ".yaml", ".go", ".rs", ".java",
}
SELF_EXEMPT_FILENAMES = {
    "quality_gate.py",
    "quality_gate.template.py",
    "pre-commit.py",
    "pre-commit.template.py",
    "gates.py",
}
SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "private key block"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16})\b"), "API/cloud secret token"),
]
WEAKENING_ADDED_PATTERNS = [
    (re.compile(r"^\+.*@(?:unittest\.)?skip(?:If|Unless)?\b"), "added test skip decorator"),
    (re.compile(r"^\+.*\b(?:xit|xdescribe|xtest|it\.skip|test\.skip|describe\.skip)\b"), "added JS/TS skipped test"),
    (re.compile(r"^\+.*--no-verify\b"), "added hook bypass (--no-verify)"),
    (re.compile(r"^\+.*\|\|\s*true\b"), "added shell '|| true' error suppression"),
]
ZERO_TESTS_REASON = "test runner executed 0 tests -- treated as failure (no evidence is not a pass)"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_UNITTEST_RAN = re.compile(r"^Ran (\d+) tests?\b", re.MULTILINE)
_PYTEST_ZERO = re.compile(r"\bno tests ran\b|\bcollected 0 items\b", re.IGNORECASE)
_PYTEST_PASSED = re.compile(r"\b(\d+) passed\b")
_VITEST_ZERO = re.compile(r"\bno test files found\b", re.IGNORECASE)
_VITEST_TEST_FILES = re.compile(r"^\s*Test Files\s+\d+", re.MULTILINE)
_VITEST_TESTS_LINE = re.compile(r"^\s*Tests\s+(.+)$", re.MULTILINE)
_JEST_ZERO = re.compile(r"\bno tests found\b", re.IGNORECASE)
_JEST_SUITES = re.compile(r"^\s*Test Suites:\s+", re.MULTILINE)
_JEST_TESTS_LINE = re.compile(r"^\s*Tests:\s+(.+)$", re.MULTILINE)
_PLAYWRIGHT_RUNNING = re.compile(r"\bRunning\s+\d+\s+tests?\s+using\s+\d+\s+workers?\b", re.IGNORECASE)
_PLAYWRIGHT_ZERO = re.compile(r"\bNo tests found\b", re.IGNORECASE)
_PLAYWRIGHT_COUNT = re.compile(r"(?:^|\s)(\d+)\s+(?:passed|failed)\b")
_GO_NO_TEST_FILES = re.compile(r"^\?\s+\S+\s+\[no test files\]", re.MULTILINE)
_GO_NO_TESTS_TO_RUN = re.compile(r"^testing:\s+warning:\s+no tests to run\b", re.MULTILINE)
_GO_PKG_RESULT = re.compile(r"^(ok|FAIL)\s+\S+\s+(?:\d+(?:\.\d+)?s|\(cached\))", re.MULTILINE)
_GO_CASE_RESULT = re.compile(r"^--- (?:PASS|FAIL):", re.MULTILINE)
_GO_PASS_LINE = re.compile(r"^PASS\s*$", re.MULTILINE)
_CARGO_SUMMARY = re.compile(
    r"^test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;",
    re.MULTILINE,
)
_NODE_TEST_TESTS = re.compile(r"^\s*(?:\u2139|#)\s+tests\s+(\d+)\s*$", re.MULTILINE)
_NODE_TEST_PASS = re.compile(r"^\s*(?:\u2139|#)\s+pass\s+(\d+)\s*$", re.MULTILINE)
_NODE_TEST_FAIL = re.compile(r"^\s*(?:\u2139|#)\s+fail\s+(\d+)\s*$", re.MULTILINE)
_PASSED_OR_FAILED = re.compile(r"\b(\d+)\s+(?:passed|failed)\b")
_NO_MODULE = re.compile(r"^.*No module named .*$", re.MULTILINE)


class GateError(Exception):
    """The gate cannot run (configuration or environment): exit 3."""


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str
    command: Optional[List[str]] = None
    exit: Optional[int] = None
    tests_ran: Optional[int] = None
    skipped: bool = False
    output: str = ""
    full_output: str = ""


@dataclass
class Entry:
    command: List[str]
    allow_zero_tests: bool = False
    tier: str = "full"
    changed_glob: List[str] = field(default_factory=list)
    kind: Optional[str] = None
    runner: Optional[str] = None
    python: Optional[str] = None


# --------------------------------------------------------------------------- git helpers


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args], cwd=str(repo_root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False
        )
    except OSError as exc:
        raise GateError(f"cannot run git: {exc}") from exc


def _git_text(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    proc = _git(repo_root, *args)
    proc.stdout = proc.stdout.decode("utf-8", "replace")  # type: ignore[assignment]
    proc.stderr = proc.stderr.decode("utf-8", "replace")  # type: ignore[assignment]
    return proc


def _split_z(raw: bytes) -> List[str]:
    return [p for p in raw.decode("utf-8", "replace").split("\0") if p]


def has_staged_changes(repo_root: Path) -> bool:
    """True when the index differs from HEAD (or unborn tree), including pure deletions and renames."""
    proc = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    if proc.returncode != 0:
        raise GateError("git status failed: " + proc.stderr.decode("utf-8", "replace").strip())
    tokens = proc.stdout.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        x = tok[0]
        if x in "RC":
            i += 1  # consume rename/copy source path
        if x not in (" ", "?", "!"):
            return True
    return False


def get_working_tree_files(repo_root: Path) -> Tuple[List[str], List[str]]:
    """Return ``(all_changed_files, untracked_files)`` excluding verifyrig runtime outputs and telemetry."""
    proc = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if proc.returncode != 0:
        raise GateError("git status failed: " + proc.stderr.decode("utf-8", "replace").strip())
    tokens = proc.stdout.decode("utf-8", "replace").split("\0")
    all_files: List[str] = []
    untracked: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        x, y, path = tok[0], tok[1], tok[3:]
        if x in "RC":
            i += 1  # consume rename/copy source path
        if x == "!" or _telemetry_store_exempt(repo_root, path):
            continue
        if x == "?" and y == "?":
            if path.startswith(OWN_OUTPUT_PREFIXES):
                continue
            if (repo_root / path).is_file():
                untracked.append(path)
                all_files.append(path)
            continue
        if path.startswith(OWN_OUTPUT_PREFIXES):
            continue
        if (repo_root / path).is_file():
            all_files.append(path)
    return sorted(set(all_files)), sorted(set(untracked))


def _untracked_pseudo_diff(repo_root: Path, untracked: Sequence[str]) -> str:
    """Emit added-line diff text for untracked files so diff-based static checks cover them."""
    chunks: List[str] = []
    for rel in untracked:
        if not _should_inspect_diff_path(rel):
            continue
        text = _read_staged_or_file(repo_root, rel, prefer_index=False)
        if text is None:
            continue
        chunks.append(f"+++ b/{rel}")
        for line in text.splitlines():
            chunks.append(f"+{line}")
    return "\n".join(chunks)


def get_staged_files(repo_root: Path) -> List[str]:
    proc = _git(repo_root, "-c", "core.quotePath=false", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACM")
    return _split_z(proc.stdout) if proc.returncode == 0 else []


def _range_files(repo_root: Path, binding: "patchid.Binding") -> List[str]:
    if binding.scope == "staged" or not binding.base_sha or not binding.head:
        return get_staged_files(repo_root)
    proc = _git(
        repo_root, "-c", "core.quotePath=false", "diff", "--name-only", "-z", "--diff-filter=ACM",
        binding.base_sha, binding.head,
    )
    return _split_z(proc.stdout) if proc.returncode == 0 else []


def collect_working_diff(repo_root: Path, base_ref: Optional[str] = None) -> str:
    """Collect staged, unstaged, and optional commit-range git diff text."""
    if not (repo_root / ".git").exists():
        return ""
    parts: List[str] = []
    if base_ref:
        committed = _git_text(repo_root, "diff", f"{base_ref}..HEAD", "-U0")
        if committed.returncode == 0 and committed.stdout:
            parts.append(committed.stdout)
    staged = _git_text(repo_root, "diff", "--cached", "-U0").stdout
    unstaged = _git_text(repo_root, "diff", "-U0").stdout
    if staged:
        parts.append(staged)
    if unstaged:
        parts.append(unstaged)
    return "\n".join(parts).strip()


def _store_entry_plain(repo_root: Path, *args: str, index: bool) -> bool:
    """The store's HEAD or index entry is absent or a plain ``100644`` blob (the rule of ``patchid.telemetry_excludes``)."""
    if not index:
        if _git(repo_root, "rev-parse", "--verify", "--quiet", "HEAD").returncode != 0:
            return True  # an unborn branch has no HEAD entry
    proc = _git(repo_root, *args)
    if proc.returncode != 0:
        return False
    out = proc.stdout.decode("utf-8", "replace").strip()
    return not out or out.startswith("100644 ")


def _telemetry_store_exempt(repo_root: Path, path: str) -> bool:
    """The exact store path, a regular file in the working tree and a plain blob (or absent) in HEAD and the index.

    A missing working-tree file is excluded from the patch as well. A symlink or executable entry committed or
    staged at that path is part of the patch, so a regular file replacing it is not exempt.
    """
    if path != TELEMETRY_STORE:
        return False
    try:
        mode = (Path(repo_root) / path).lstat().st_mode
    except FileNotFoundError:
        mode = None
    except OSError:
        return False
    if mode is not None and not stat.S_ISREG(mode):
        return False
    return _store_entry_plain(repo_root, "ls-tree", "HEAD", "--", path, index=False) and _store_entry_plain(
        repo_root, "ls-files", "--stage", "--", path, index=True
    )


def tree_dirty_paths(repo_root: Path, staged_scope: bool) -> List[str]:
    """Paths that make the tree not clean. Staged scope: only unstaged edits to tracked files."""
    proc = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if proc.returncode != 0:
        raise GateError("git status failed: " + proc.stderr.decode("utf-8", "replace").strip())
    tokens = proc.stdout.decode("utf-8", "replace").split("\0")
    dirty: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        x, y, path = tok[0], tok[1], tok[3:]
        orig = None
        if x in "RC":
            orig = tokens[i] if i < len(tokens) else ""
            i += 1  # the original path follows as its own token
        before = len(dirty)
        if _telemetry_store_exempt(repo_root, path):
            pass  # excluded from the patch-id; a rename or copy into it still has an original path, checked below
        elif x == "?" and y == "?":
            if not staged_scope and not path.startswith(OWN_OUTPUT_PREFIXES):
                dirty.append(path)
        elif x == "!":
            continue
        elif staged_scope:
            if y != " ":
                dirty.append(path)
        else:
            dirty.append(path)
        # the original path of a rename or copy is a change of its own (it is deleted or left behind): never let
        # the new path hide it
        if orig and not _telemetry_store_exempt(repo_root, orig) and (len(dirty) > before or not staged_scope):
            dirty.append(orig)
    return dirty


def tracked_snapshot(repo_root: Path) -> Optional[Tuple[bytes, bytes]]:
    """Tracked-file state (status plus the unstaged diff hash source); None when git fails."""
    status = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    diff = _git(repo_root, "diff", "--binary", "--no-ext-diff")
    if status.returncode != 0 or diff.returncode != 0:
        return None
    return status.stdout, hashlib.sha256(diff.stdout).digest()


# --------------------------------------------------------------------------- static scans


def _should_inspect_diff_path(rel_path: str) -> bool:
    p = Path(rel_path)
    if p.name in SELF_EXEMPT_FILENAMES:
        return False
    return p.suffix.lower() in CODE_CHECK_EXTENSIONS


def detect_test_weakening_in_diff(diff_text: str) -> List[str]:
    """Detect added code/hook/CI lines that weaken tests or bypass verification hooks."""
    violations: List[str] = []
    current_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if line.startswith("+++ ") or not line.startswith("+"):
            continue
        if current_file and not _should_inspect_diff_path(current_file):
            continue
        for pattern, label in WEAKENING_ADDED_PATTERNS:
            if pattern.search(line):
                violations.append(f"{current_file or '<diff>'}: {label}")
    return violations


def detect_secrets_in_diff(diff_text: str) -> List[str]:
    hits: List[str] = []
    current_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if line.startswith("+++ ") or not line.startswith("+"):
            continue
        if Path(current_file).name in SELF_EXEMPT_FILENAMES:
            continue
        for pattern, label in SECRET_PATTERNS:
            if pattern.search(line):
                hits.append(f"{current_file or '<diff>'}: detected potential {label}")
    return hits


def _read_staged_or_file(repo_root: Path, rel: str, prefer_index: bool) -> Optional[str]:
    if prefer_index and (repo_root / ".git").exists():
        res = _git(repo_root, "show", f":{rel}")
        if res.returncode == 0:
            try:
                return res.stdout.decode("utf-8")
            except UnicodeDecodeError:
                return None
    path = repo_root / rel
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def scan_staged_secrets(repo_root: Path, staged_files: List[str], prefer_index: bool = True) -> List[str]:
    findings: List[str] = []
    for rel in staged_files:
        text = _read_staged_or_file(repo_root, rel, prefer_index=prefer_index)
        if text is None:
            continue
        for pattern, label in SECRET_PATTERNS:
            if pattern.search(text):
                findings.append(f"{rel}: detected potential {label}")
    return findings


def scan_staged_bypass_markers(repo_root: Path, staged_files: List[str], prefer_index: bool = True) -> List[str]:
    """Detect added `--no-verify` bypass markers in staged code/config files."""
    code_exts = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".sh", ".bash", ".ps1", ".yml", ".yaml"}
    hits: List[str] = []
    if prefer_index and (repo_root / ".git").exists():
        diff = _git_text(repo_root, "diff", "--cached", "-U0").stdout
        cur = ""
        for line in diff.splitlines():
            if line.startswith("+++ b/"):
                cur = line[6:].strip()
            elif line.startswith("+") and not line.startswith("+++ "):
                if (
                    cur
                    and Path(cur).name not in SELF_EXEMPT_FILENAMES
                    and Path(cur).suffix.lower() in code_exts
                    and "--no-verify" in line
                ):
                    hits.append(f"{cur}: prohibited '--no-verify' bypass marker")
    else:
        for rel in staged_files:
            if Path(rel).name in SELF_EXEMPT_FILENAMES or Path(rel).suffix.lower() not in code_exts:
                continue
            txt = _read_staged_or_file(repo_root, rel, prefer_index=False)
            if txt and "--no-verify" in txt:
                hits.append(f"{rel}: prohibited '--no-verify' bypass marker")
    return hits


def check_decision_ledger(repo_root: Path) -> CheckResult:
    candidates = [
        repo_root / "docs" / "decisions" / "decision-ledger.md",
        repo_root / "decision-ledger.md",
        repo_root / ".verifyrig" / "decision-ledger.md",
    ]
    found = next((p for p in candidates if p.is_file()), None)
    if not found:
        return CheckResult("decision_ledger_present", False, "Missing docs/decisions/decision-ledger.md")
    text = found.read_text(encoding="utf-8")
    has_entry = bool(re.search(r"^#{2,4}\s+D-\d+\b", text, re.MULTILINE))
    return CheckResult(
        "decision_ledger_present",
        has_entry,
        f"Verified {found.relative_to(repo_root).as_posix()} (entries={'present' if has_entry else 'none'})",
    )


def check_test_integrity(repo_root: Path, base_ref: Optional[str] = None) -> CheckResult:
    violations = detect_test_weakening_in_diff(collect_working_diff(repo_root, base_ref=base_ref))
    if violations:
        return CheckResult("no_test_weakening", False, "; ".join(violations[:5]))
    return CheckResult("no_test_weakening", True, "Zero test-weakening or hook-bypass patterns in diff")


def check_diff_secrets(repo_root: Path, base_ref: Optional[str] = None) -> CheckResult:
    hits = detect_secrets_in_diff(collect_working_diff(repo_root, base_ref=base_ref))
    if hits:
        return CheckResult("no_secrets", False, "; ".join(hits[:5]))
    return CheckResult("no_secrets", True, "Zero secret patterns in added diff lines")


def check_decisions(repo_root: Path, changed: Sequence[str], static_only: bool = False) -> List[CheckResult]:
    """D16: the decision store must be append-only-consistent; each active decision's ``check``
    whose scope matches a changed path runs and must pass. No store file means no decisions."""
    try:
        store = decisions.load_store(repo_root)
    except decisions.StoreError as exc:
        return [CheckResult("decision_store", False, f"INCONCLUSIVE {decisions.STORE_RELPATH.as_posix()} {exc} (never auto-repaired)")]
    except decisions.DecisionError as exc:
        return [CheckResult("decision_store", False, str(exc))]
    if not store.exists:
        return []
    now = decisions.utc_now()
    due = [] if static_only else decisions.scoped_checks(store.records, changed, now)
    results = [
        CheckResult(
            "decision_store",
            True,
            f"{len(store.records)} record(s), {len(decisions.active_records(store.records, now))} active, "
            f"chain intact; {len(due)} scoped check(s) run",
        )
    ]
    for rec, paths in due:
        res = run_entry(repo_root, f"decision_check_{rec['id']}", Entry(list(rec["check"])), paths)
        if not res.passed:
            res.detail += f" (human decision {rec['id']}: {rec['statement']})"
        results.append(res)
    return results


# --------------------------------------------------------------------------- configuration


def _describe_malformed(entry: object) -> str:
    if isinstance(entry, dict):
        cmd = entry.get("command")
        if cmd is None:
            return f"dict has no 'command' key (keys: {sorted(map(str, entry))})"
        if not isinstance(cmd, list):
            return f"'command' must be a list, got {type(cmd).__name__}"
        return "'command' list is empty"
    if isinstance(entry, list):
        return "command list is empty"
    return f"entry must be a command list or a dict with a 'command' list, got {type(entry).__name__}"


def normalize_entry(raw: object, default_tier: str = "full") -> Tuple[Optional[Entry], str]:
    """Return (entry, "") or (None, reason). A plain list is a tier-`default_tier` command."""
    if isinstance(raw, list):
        if not raw:
            return None, _describe_malformed(raw)
        return Entry([str(p) for p in raw], tier=default_tier), ""
    if not isinstance(raw, dict):
        return None, _describe_malformed(raw)
    cmd = raw.get("command")
    if not isinstance(cmd, list) or not cmd:
        return None, _describe_malformed(raw)
    unknown = sorted(str(k) for k in raw if k not in ENTRY_KEYS)
    if unknown:
        return None, f"unknown key(s) {unknown} (allowed: {list(ENTRY_KEYS)})"
    tier = raw.get("tier", default_tier)
    if tier not in TIERS:
        return None, f"unknown tier {tier!r} (expected one of {list(TIERS)})"
    glob = raw.get("changed_glob", [])
    if not isinstance(glob, list) or not all(isinstance(g, str) and g for g in glob):
        return None, "'changed_glob' must be a list of non-empty strings"
    kind = raw.get("kind")
    if "kind" in raw and kind not in ENTRY_KINDS:  # an unknown (or null / non-string) kind never passes silently
        return None, f"unknown kind {kind!r} (expected one of {list(ENTRY_KINDS)})"
    runner = raw.get("runner")
    if "runner" in raw:
        if runner not in ENTRY_RUNNERS:
            return None, f"unknown runner {runner!r} (expected one of {list(ENTRY_RUNNERS)})"
        argv_kind = _argv_runner_kind([str(p) for p in cmd])
        if argv_kind is not None and argv_kind != runner:
            return None, f"runner {runner!r} conflicts with command runner {argv_kind!r}"
    python_spec: Optional[str] = None
    if "python" in raw:
        raw_py = raw.get("python")
        if not isinstance(raw_py, str) or not raw_py.strip():
            return None, "'python' must be a non-empty string (path, virtualenv dir, 'auto', or 'sys')"
        python_spec = raw_py.strip()
    return (
        Entry(
            [str(p) for p in cmd],
            raw.get("allow_zero_tests") is True,
            tier,
            list(glob),
            kind,
            runner,
            python_spec,
        ),
        "",
    )


def load_config(repo_root: Path) -> Tuple[Dict[str, object], Optional[str]]:
    cfg_path = repo_root / patchid.GATES_RELPATH
    if not cfg_path.is_file():
        return {}, None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"), parse_constant=decisions._reject_constant)
    except (OSError, ValueError) as exc:
        return {}, f"{patchid.GATES_RELPATH.as_posix()} is unreadable: {exc}"
    if not isinstance(data, dict):
        return {}, f"{patchid.GATES_RELPATH.as_posix()} must be a JSON object"
    return data, None


def plan_entries(data: Dict[str, object]) -> List[Tuple[str, Optional[Entry], str]]:
    """(check name, entry or None, error) for quality_gate_commands then pre_commit_commands."""
    planned: List[Tuple[str, Optional[Entry], str]] = []
    for key, prefix, default_tier in (
        ("quality_gate_commands", "gate_cmd", "full"),
        ("pre_commit_commands", "pre_commit_cmd", "fast"),
    ):
        raw_list = data.get(key, [])
        if not isinstance(raw_list, list):
            planned.append((f"{prefix}s", None, f"{key} must be a list, got {type(raw_list).__name__}"))
            continue
        for idx, raw in enumerate(raw_list):
            entry, err = normalize_entry(raw, default_tier)
            planned.append((f"{prefix}_{idx + 1}", entry, f"{key}[{idx}] malformed: {err}" if err else ""))
    return planned


def lock_wait_seconds(data: Dict[str, object]) -> float:
    raw = data.get("lock_wait_seconds", DEFAULT_LOCK_WAIT)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return DEFAULT_LOCK_WAIT
    return float(raw)


# --------------------------------------------------------------------------- command execution


def _top_python_spec(data: Dict[str, object]) -> Tuple[Optional[str], Optional[str]]:
    if "python" not in data:
        return None, None
    raw_py = data.get("python")
    if not isinstance(raw_py, str) or not raw_py.strip():
        return None, "top-level 'python' must be a non-empty string (path, virtualenv dir, 'auto', or 'sys')"
    return raw_py.strip(), None


def _venv_python_in(base: Path) -> Optional[Tuple[str, Path]]:
    candidates = (
        (base / "Scripts" / "python.exe", base / "python.exe")
        if os.name == "nt"
        else (base / "bin" / "python3", base / "bin" / "python")
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand), cand.parent
    return None


def _resolve_python(repo_root: Optional[Path], configured: Optional[str] = None) -> Tuple[str, Optional[Path]]:
    """Resolve the Python interpreter and optional virtualenv bin/Scripts directory."""
    spec = configured
    if spec is None:
        env_spec = os.environ.get("VERIFYRIG_GATE_PYTHON", "").strip()
        spec = env_spec or None
    if spec == "sys":
        return sys.executable, None
    if spec is not None and spec != "auto":
        cand = Path(spec)
        if not cand.is_absolute() and repo_root is not None:
            cand = repo_root / cand
        if cand.is_dir():
            found = _venv_python_in(cand)
            if found is None:
                raise GateError(f"configured python virtualenv {spec!r} contains no python executable")
            return found
        if cand.is_file():
            bin_dir = (
                cand.parent
                if cand.parent.name in ("Scripts", "bin") and (cand.parent.parent / "pyvenv.cfg").is_file()
                else None
            )
            return str(cand), bin_dir
        raise GateError(f"configured python {spec!r} does not exist")
    if sys.prefix != sys.base_prefix and sys.executable:
        return sys.executable, Path(sys.executable).parent
    venv_env = os.environ.get("VIRTUAL_ENV", "").strip()
    if venv_env:
        found = _venv_python_in(Path(venv_env))
        if found is not None:
            return found
    if repo_root is not None:
        for name in (".venv", "venv"):
            found = _venv_python_in(repo_root / name)
            if found is not None:
                return found
    return sys.executable, None


def _prepare_command_env(
    cmd: List[str],
    repo_root: Optional[Path] = None,
    python_spec: Optional[str] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Resolve ``{python}`` / leading ``python`` / venv ``PATH`` for a gate command."""
    py_exe, venv_bin = _resolve_python(repo_root, python_spec)
    clean_env = os.environ.copy()
    for key in patchid.GIT_HOOK_ENV_VARS:
        clean_env.pop(key, None)
    path_key = next((k for k in clean_env if k.upper() == "PATH"), "PATH")
    if venv_bin is not None:
        cur_path = clean_env.get(path_key, "")
        clean_env[path_key] = os.pathsep.join([str(venv_bin)] + ([cur_path] if cur_path else []))
        if (venv_bin.parent / "pyvenv.cfg").is_file() and not clean_env.get("VIRTUAL_ENV"):
            clean_env["VIRTUAL_ENV"] = str(venv_bin.parent)
    resolved = [py_exe if part == PYTHON_TOKEN else part for part in cmd]
    if resolved and resolved[0] in ("python", "python3") and py_exe:
        resolved[0] = py_exe
    elif resolved:
        which_exe = shutil.which(resolved[0], path=clean_env.get(path_key))
        if which_exe:
            resolved[0] = which_exe
    return resolved, clean_env


def _resolve_command(
    cmd: List[str],
    repo_root: Optional[Path] = None,
    python_spec: Optional[str] = None,
) -> List[str]:
    """Resolve python/shim executables cleanly across Windows, macOS, and Linux."""
    resolved, _ = _prepare_command_env(cmd, repo_root=repo_root, python_spec=python_spec)
    return resolved


def _token_stem(token: str) -> str:
    name = re.split(r"[\\/]", str(token))[-1].lower()
    return re.sub(r"\.(?:exe|cmd|bat)$", "", name)


def _argv_runner_kind(cmd: List[str]) -> Optional[str]:
    """Return a recognised runner name when argv invokes it directly, else None."""
    stems = [_token_stem(token) for token in cmd]
    for stem in stems:
        if stem in ("pytest", "py.test"):
            return "pytest"
        if stem == "vitest":
            return "vitest"
        if stem == "jest":
            return "jest"
    if any(str(token) == "unittest" for token in cmd):
        return "unittest"
    if "playwright" in stems and "test" in stems:
        return "playwright"
    for i, stem in enumerate(stems):
        if stem == "node" and any(str(tok) == "--test" for tok in cmd[i + 1:]):
            return "node-test"
        if stem == "go" and i + 1 < len(stems) and stems[i + 1] == "test":
            return "go-test"
        if stem == "cargo" and i + 1 < len(stems) and stems[i + 1] == "test":
            return "cargo-test"
    return None


def _detect_runner_from_output(clean_output: str) -> Optional[str]:
    """Best-effort unambiguous runner detection from ANSI-stripped wrapper output."""
    if _VITEST_ZERO.search(clean_output) or _VITEST_TEST_FILES.search(clean_output):
        return "vitest"
    if _JEST_SUITES.search(clean_output) or _JEST_ZERO.search(clean_output):
        return "jest"
    if _PLAYWRIGHT_RUNNING.search(clean_output) or (
        "playwright" in clean_output.lower() and _PLAYWRIGHT_ZERO.search(clean_output)
    ):
        return "playwright"
    if _NODE_TEST_TESTS.search(clean_output) and (
        _NODE_TEST_PASS.search(clean_output) or _NODE_TEST_FAIL.search(clean_output)
    ):
        return "node-test"
    if _CARGO_SUMMARY.search(clean_output):
        return "cargo-test"
    if (
        _GO_NO_TEST_FILES.search(clean_output)
        or _GO_NO_TESTS_TO_RUN.search(clean_output)
        or _GO_PKG_RESULT.search(clean_output)
    ):
        return "go-test"
    if _PYTEST_ZERO.search(clean_output) or re.search(
        r"(?:\bcollected \d+ items?\b|={3,}\s+.*\d+\s+(?:passed|failed|skipped).*={3,})",
        clean_output,
        re.IGNORECASE,
    ):
        return "pytest"
    if re.search(r"^Ran \d+ tests? in \d", clean_output, re.MULTILINE):
        return "unittest"
    return None


def _test_runner_kind(cmd: List[str]) -> Optional[str]:
    """Backward-compatible wrapper returning the argv-detected test runner name."""
    return _argv_runner_kind(cmd)


def _sum_test_counts(line_pattern: re.Pattern[str], text: str) -> Tuple[bool, int]:
    lines = line_pattern.findall(text)
    if not lines:
        return False, 0
    total = 0
    for line in lines:
        total += sum(int(n) for n in _PASSED_OR_FAILED.findall(line))
    return True, total


def _ran_zero_tests(kind: str, returncode: int, output: str) -> bool:
    """True when a recognised runner provides no evidence that any test executed."""
    clean = _ANSI_RE.sub("", output)
    if kind == "unittest":
        if returncode == 5:
            return True
        counts = [int(n) for n in _UNITTEST_RAN.findall(clean)]
        return (not counts and returncode == 0) or (bool(counts) and sum(counts) == 0)
    if kind == "pytest":
        return returncode == 5 or bool(_PYTEST_ZERO.search(clean))
    if kind == "vitest":
        if _VITEST_ZERO.search(clean):
            return True
        has_summary, total = _sum_test_counts(_VITEST_TESTS_LINE, clean)
        return (has_summary and total == 0) or (returncode == 0 and not has_summary)
    if kind == "jest":
        if _JEST_ZERO.search(clean):
            return True
        has_summary, total = _sum_test_counts(_JEST_TESTS_LINE, clean)
        return (has_summary and total == 0) or (returncode == 0 and not has_summary)
    if kind == "playwright":
        if _PLAYWRIGHT_ZERO.search(clean):
            return True
        counts = [int(n) for n in _PLAYWRIGHT_COUNT.findall(clean)]
        return returncode == 0 and sum(counts) == 0
    if kind == "go-test":
        has_case = bool(_GO_CASE_RESULT.search(clean))
        has_pkg = bool(_GO_PKG_RESULT.search(clean))
        has_no_test_marker = bool(_GO_NO_TEST_FILES.search(clean) or _GO_NO_TESTS_TO_RUN.search(clean))
        has_plain_pass = bool(_GO_PASS_LINE.search(clean)) and not has_no_test_marker
        has_evidence = has_case or has_pkg or has_plain_pass
        return (not has_evidence) and (returncode == 0 or has_no_test_marker)
    if kind == "cargo-test":
        matches = _CARGO_SUMMARY.findall(clean)
        if matches:
            return sum(int(p) + int(f) for p, f in matches) == 0
        return returncode == 0
    if kind == "node-test":
        passes = [int(n) for n in _NODE_TEST_PASS.findall(clean)]
        fails = [int(n) for n in _NODE_TEST_FAIL.findall(clean)]
        tests = [int(n) for n in _NODE_TEST_TESTS.findall(clean)]
        if passes or fails:
            return (sum(passes) + sum(fails)) == 0
        if tests:
            return sum(tests) == 0
        return returncode == 0
    return False


def _tests_ran(kind: Optional[str], output: str) -> Optional[int]:
    clean = _ANSI_RE.sub("", output)
    if kind == "unittest":
        counts = [int(n) for n in _UNITTEST_RAN.findall(clean)]
        return sum(counts) if counts else None
    if kind == "pytest":
        counts = [int(n) for n in _PYTEST_PASSED.findall(clean)]
        return sum(counts) if counts else None
    if kind == "vitest":
        has_summary, total = _sum_test_counts(_VITEST_TESTS_LINE, clean)
        return total if has_summary else (0 if _VITEST_ZERO.search(clean) else None)
    if kind == "jest":
        has_summary, total = _sum_test_counts(_JEST_TESTS_LINE, clean)
        return total if has_summary else (0 if _JEST_ZERO.search(clean) else None)
    if kind == "playwright":
        counts = [int(n) for n in _PLAYWRIGHT_COUNT.findall(clean)]
        return sum(counts) if counts else (0 if _PLAYWRIGHT_ZERO.search(clean) else None)
    if kind == "go-test":
        cases = _GO_CASE_RESULT.findall(clean)
        if cases:
            return len(cases)
        if _GO_NO_TEST_FILES.search(clean) or _GO_NO_TESTS_TO_RUN.search(clean):
            return 0 if not _GO_PKG_RESULT.search(clean) else None
        return None
    if kind == "cargo-test":
        matches = _CARGO_SUMMARY.findall(clean)
        return sum(int(p) + int(f) for p, f in matches) if matches else None
    if kind == "node-test":
        passes = [int(n) for n in _NODE_TEST_PASS.findall(clean)]
        fails = [int(n) for n in _NODE_TEST_FAIL.findall(clean)]
        tests = [int(n) for n in _NODE_TEST_TESTS.findall(clean)]
        if passes or fails:
            return sum(passes) + sum(fails)
        if tests:
            return sum(tests)
        return None
    return None


def _glob_match(path: str, patterns: Sequence[str]) -> bool:
    return any(patchid.glob_match(path, pat) for pat in patterns)


def expand_changed(cmd: List[str], paths: Sequence[str]) -> List[str]:
    """Replace each argv element equal to {changed} by the paths; drop it above the size limit."""
    if CHANGED_TOKEN not in cmd:
        return list(cmd)
    use = bool(paths) and sum(len(p) + 1 for p in paths) <= CHANGED_MAX_CHARS
    out: List[str] = []
    for part in cmd:
        if part == CHANGED_TOKEN:
            if use:
                out.extend(paths)
        else:
            out.append(part)
    return out


# Kinds that declare a custom command (not a Python test runner) so the "unrecognised runner" note is not shown.
_CUSTOM_KINDS = tuple(k for k in ENTRY_KINDS if k != "test")


def run_entry(
    repo_root: Path,
    name: str,
    entry: Entry,
    paths: Sequence[str],
    default_python: Optional[str] = None,
) -> CheckResult:
    cmd = entry.command
    expanded_cmd = expand_changed(cmd, paths)
    resolved_cmd, clean_env = _prepare_command_env(
        expanded_cmd, repo_root=repo_root, python_spec=entry.python or default_python
    )
    try:
        proc = subprocess.run(
            resolved_cmd, cwd=str(repo_root), env=clean_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        return CheckResult(name, False, f"{' '.join(cmd)} -> executable error: {exc}", command=cmd)
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    passed = proc.returncode == 0
    extra = ""
    output = f"{stdout}\n{stderr}"
    clean_output = _ANSI_RE.sub("", output)
    kind = (
        _argv_runner_kind(cmd)
        or entry.runner
        or (None if entry.kind in _CUSTOM_KINDS else _detect_runner_from_output(clean_output))
    )
    if kind:
        if _ran_zero_tests(kind, proc.returncode, clean_output):
            if entry.allow_zero_tests:
                passed = proc.returncode in (0, 5)
                extra = "; 0 tests executed (allowed by allow_zero_tests)"
            else:
                passed = False
                extra = f"; {ZERO_TESTS_REASON}"
        missing = _NO_MODULE.search(clean_output)
        if missing and proc.returncode != 0:
            extra += (
                f"; {missing.group(0).strip()} "
                "(install the project's test dependencies into the interpreter that runs the gate)"
            )
    elif entry.kind == "test":
        if entry.allow_zero_tests:
            extra = "; kind=test (zero-test guard not applied; allowed by allow_zero_tests)"
        else:
            passed = False
            extra = (
                "; kind=test requires a recognised test runner or explicit \"runner\" field "
                f"(set \"runner\" to one of {list(ENTRY_RUNNERS)}, use kind=\"check\"|\"e2e\"|\"quality_gate\", "
                "or set \"allow_zero_tests\": true)"
            )
    elif entry.kind in _CUSTOM_KINDS:
        extra = f"; kind={entry.kind} (zero-test guard not applied)"
    else:
        extra = "; zero-test guard not applied (unrecognised runner)"
    combined = (stdout + stderr).strip()
    return CheckResult(
        name,
        passed,
        f"{' '.join(cmd)} -> exit {proc.returncode}{extra}",
        command=cmd,
        exit=proc.returncode,
        tests_ran=_tests_ran(kind, clean_output),
        output=combined[-2000:],
        full_output=combined,
    )


def run_configured(
    repo_root: Path,
    data: Dict[str, object],
    tier: str,
    changed: Sequence[str],
    stop_on_fail: bool = False,
) -> List[CheckResult]:
    """Run the entries for a tier. Malformed entries and unknown tiers FAIL in either tier."""
    results: List[CheckResult] = []
    top_python, top_py_err = _top_python_spec(data)
    if top_py_err:
        return [CheckResult("gates_config", False, top_py_err)]
    for name, entry, err in plan_entries(data):
        if entry is None:
            results.append(CheckResult(name, False, err))
        elif tier == "fast" and entry.tier != "fast":
            continue
        else:
            paths = [p for p in changed if _glob_match(p, entry.changed_glob)] if entry.changed_glob else list(changed)
            if tier == "fast" and entry.changed_glob and not paths:
                results.append(
                    CheckResult(name, True, f"{' '.join(entry.command)} -> skipped (no staged path matches changed_glob)", skipped=True)
                )
                continue
            results.append(run_entry(repo_root, name, entry, paths, default_python=top_python))
        if stop_on_fail and not results[-1].passed:
            break
    return results


# --------------------------------------------------------------------------- tiers


def evaluate_fast(
    repo_root: Path,
    scan_files: Optional[List[str]] = None,
    stop_on_fail: bool = True,
    working_tree: bool = False,
) -> List[CheckResult]:
    """Fast tier: scans over the staged diff (or working tree with ``working_tree=True``), then fast entries."""
    untracked: List[str] = []
    if scan_files is not None:
        prefer_index = False
        files = scan_files
    elif working_tree:
        prefer_index = False
        files, untracked = get_working_tree_files(repo_root)
    else:
        prefer_index = True
        files = get_staged_files(repo_root)
    checks: List[CheckResult] = []
    secrets = scan_staged_secrets(repo_root, files, prefer_index=prefer_index)
    if secrets:
        checks.append(CheckResult("secret_scan", False, "Secret scan: " + "; ".join(secrets)))
    else:
        checks.append(CheckResult("secret_scan", True, f"Secret scan clean across {len(files)} file(s)"))
    bypass = scan_staged_bypass_markers(repo_root, files, prefer_index=prefer_index)
    if bypass:
        checks.append(CheckResult("bypass_scan", False, "Bypass scan: " + "; ".join(bypass)))
    elif prefer_index:
        staged_diff = _git_text(repo_root, "diff", "--cached", "-U0").stdout if (repo_root / ".git").exists() else ""
        weak = detect_test_weakening_in_diff(staged_diff)
        if weak:
            checks.append(CheckResult("no_test_weakening", False, "; ".join(weak[:5])))
        else:
            checks.append(CheckResult("no_test_weakening", True, "Zero test-weakening patterns in staged diff"))
    elif working_tree and scan_files is None:
        wt_diff = collect_working_diff(repo_root)
        ut_diff = _untracked_pseudo_diff(repo_root, untracked)
        combined_diff = "\n".join(p for p in (wt_diff, ut_diff) if p)
        weak = detect_test_weakening_in_diff(combined_diff)
        if weak:
            checks.append(CheckResult("no_test_weakening", False, "; ".join(weak[:5])))
        else:
            checks.append(CheckResult("no_test_weakening", True, "Zero test-weakening patterns in working tree"))
    if any(not c.passed for c in checks):
        return checks
    data, err = load_config(repo_root)
    if err:
        checks.append(CheckResult("gates_config", False, err))
        return checks
    checks.extend(run_configured(repo_root, data, "fast", files, stop_on_fail=stop_on_fail))
    return checks


def evaluate_full_checks(
    repo_root: Path,
    static_only: bool = False,
    base_ref: Optional[str] = None,
    changed: Sequence[str] = (),
) -> List[CheckResult]:
    """Full tier checks (static scans over the range diff, then every entry). No lock, no tree check."""
    checks = [
        check_decision_ledger(repo_root),
        check_test_integrity(repo_root, base_ref=base_ref),
        check_diff_secrets(repo_root, base_ref=base_ref),
    ]
    checks.extend(check_decisions(repo_root, changed, static_only))
    if static_only:
        return checks
    data, err = load_config(repo_root)
    if err:
        checks.append(CheckResult("gates_config", False, err))
        return checks
    checks.extend(run_configured(repo_root, data, "full", changed))
    return checks


def verdict_of(checks: Sequence[CheckResult]) -> str:
    return "PASS" if all(c.passed for c in checks) else "FAIL"


# --------------------------------------------------------------------------- per-worktree lock


def git_dir(repo_root: Path) -> Path:
    proc = _git_text(repo_root, "rev-parse", "--absolute-git-dir")
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        proc = _git_text(repo_root, "rev-parse", "--git-dir")
        if proc.returncode != 0 or not proc.stdout.strip():
            raise GateError("not a git repository: " + proc.stderr.strip())
        return (repo_root / proc.stdout.strip()).resolve()
    return Path(out)


class GateBusy(Exception):
    """Another gate holds this worktree's lock for longer than lock_wait_seconds."""


def _try_lock(fh) -> bool:  # type: ignore[no-untyped-def]
    fh.seek(0)
    if fcntl is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise GateError(f"cannot lock {LOCK_NAME}: {exc}") from exc
        return True
    if msvcrt is not None:  # pragma: no cover - Windows
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    raise GateError("no file-locking primitive available on this platform")


def _unlock(fh) -> None:  # type: ignore[no-untyped-def]
    try:
        fh.seek(0)
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - Windows
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass  # closing the handle releases the lock anyway


@contextlib.contextmanager
def gate_lock(lock_dir: Path, wait_seconds: float, poll: float = 0.05) -> Iterator[None]:
    """Hold <lock_dir>/verifyrig-gate.lock; wait up to wait_seconds, then raise GateBusy."""
    path = lock_dir / LOCK_NAME
    try:
        fh = open(str(path), "a+b")
    except OSError as exc:
        raise GateError(f"cannot open {path}: {exc}") from exc
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"\0")  # msvcrt locks a byte range, so the file needs a byte
            fh.flush()
        deadline = time.monotonic() + wait_seconds
        while not _try_lock(fh):
            if time.monotonic() >= deadline:
                raise GateBusy(f"another verifyrig gate holds {path}")
            time.sleep(poll)
        try:
            yield
        finally:
            _unlock(fh)
    finally:
        fh.close()


# --------------------------------------------------------------------------- reporting


_HEAD_PREVIEW_LINES = 10
_TAIL_PREVIEW_LINES = 15


def _safe_log_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")
    return (slug[:40] or "check")


def _write_failed_logs(log_dir: Path, checks: Sequence[CheckResult]) -> Dict[int, Path]:
    """Write full output for failed checks under ``log_dir`` (best-effort)."""
    paths: Dict[int, Path] = {}
    for idx, c in enumerate(checks):
        text = c.full_output or c.output
        if c.passed or not text:
            continue
        target = log_dir / f"gate-{idx + 1}-{_safe_log_slug(c.name)}.log"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(str(target), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
            paths[idx] = target
        except OSError:
            continue
    return paths


def _print_checks(
    title: str,
    checks: Sequence[CheckResult],
    verdict: str,
    log_paths: Optional[Dict[int, Path]] = None,
    repo_root: Optional[Path] = None,
) -> None:
    print(f"# Quality Gate ({title})")
    print(f"- Result: {verdict}")
    for idx, c in enumerate(checks):
        print(f"  - [{'PASS' if c.passed else 'FAIL'}] {c.name}: {c.detail}")
        text = c.full_output or c.output
        if not c.passed and text:
            lines = text.splitlines()
            if len(lines) <= (_HEAD_PREVIEW_LINES + _TAIL_PREVIEW_LINES + 5):
                for line in lines:
                    print(f"      | {line}")
            else:
                for line in lines[:_HEAD_PREVIEW_LINES]:
                    print(f"      | {line}")
                omitted = len(lines) - _HEAD_PREVIEW_LINES - _TAIL_PREVIEW_LINES
                print(f"      | ... ({omitted} lines omitted) ...")
                for line in lines[-_TAIL_PREVIEW_LINES:]:
                    print(f"      | {line}")
            if log_paths and idx in log_paths:
                log_path = log_paths[idx]
                rel = log_path.relative_to(repo_root).as_posix() if repo_root is not None else log_path.as_posix()
                print(f"      full output: {rel}")


def _inconclusive(message: str, hint: str = "") -> int:
    print("# Quality Gate")
    print("- Result: INCONCLUSIVE")
    print(f"  - {message}")
    sys.stderr.write(f"vr gate: INCONCLUSIVE: {message}\n")
    if hint:
        sys.stderr.write(f"vr gate: hint: {hint}\n")
    return EXIT_INCONCLUSIVE


def write_layer1(
    repo_root: Path, binding: "patchid.Binding", checks: Sequence[CheckResult], clean: bool, gates_sha256: Optional[str]
) -> Path:
    cmd_results = [
        {"command": c.command, "exit": c.exit, "tests_ran": c.tests_ran, "passed": c.passed}
        for c in checks
        if c.command is not None and not c.skipped
    ]
    doc = {
        "schema": LAYER1_SCHEMA,
        "patch_id": binding.patch_id,
        "scope": binding.scope,
        "tier": "full",
        "gates_sha256": gates_sha256,
        "clean_tree": clean,
        "passed": all(c.passed for c in checks),
        "results": cmd_results,
        "static": [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in checks if c.command is None],
    }
    out_dir = repo_root / ".verifyrig" / "run" / binding.patch_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "layer1.json"
    with open(str(out), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return out


def run_gate(
    repo_root: Path,
    mode: str,
    staged: bool = False,
    base: Optional[str] = None,
    static_only: bool = False,
    working_tree: bool = False,
) -> int:
    """`vr gate --fast|--full`: lock, run, print, return 0 PASS / 1 FAIL / 2 INCONCLUSIVE / 3 config."""
    try:
        repo_root = patchid.repo_toplevel(repo_root)
        if working_tree and mode != "fast":
            raise GateError("--working-tree applies to --fast only (full gate requires a clean committed or staged patch-id)")
        data, _ = load_config(repo_root)
        wait = lock_wait_seconds(data)
        with gate_lock(git_dir(repo_root), wait):
            if mode == "fast":
                if not working_tree and not has_staged_changes(repo_root):
                    dirty = tree_dirty_paths(repo_root, staged_scope=False)
                    if dirty:
                        shown = ", ".join(dirty[:5]) + (" ..." if len(dirty) > 5 else "")
                        return _inconclusive(
                            f"staged diff is empty, but working tree has {len(dirty)} unstaged/untracked change(s): {shown}",
                            "stage your changes first (`git add ...`) and re-run `vr gate --fast`, "
                            "or run `vr gate --fast --working-tree` to scan unstaged/untracked changes directly",
                        )
                checks = evaluate_fast(repo_root, working_tree=working_tree)
                verdict = verdict_of(checks)
                log_paths = _write_failed_logs(repo_root / ".verifyrig" / "run" / "fast", checks)
                title = "tier=fast, scope=working-tree" if working_tree else "tier=fast"
                _print_checks(title, checks, verdict, log_paths=log_paths, repo_root=repo_root)
                return EXIT_PASS if verdict == "PASS" else EXIT_FAIL
            return _run_full(repo_root, staged, base, static_only)
    except GateBusy as exc:
        return _inconclusive(f"gate busy: {exc} (waited up to lock_wait_seconds)", "retry when the other gate finishes")
    except (GateError, patchid.PatchIdError) as exc:
        sys.stderr.write(f"vr gate: config error: {getattr(exc, 'message', exc)}\n")
        hint = getattr(exc, "hint", "")
        if hint:
            sys.stderr.write(f"vr gate: hint: {hint}\n")
        return EXIT_CONFIG


def _dirty_hint(staged_scope: bool) -> str:
    """Scope-aware next step for a tree that is not clean (the staged scope never needs a commit)."""
    if staged_scope:
        return (
            "unstaged or untracked changes are outside the staged patch: stage them (`git add -A`, or "
            "`git add <paths>`) if they belong to this change, or stash them (`git stash push -u`) if they do "
            "not, then re-run; no commit is needed for the staged scope"
        )
    return "commit or stash, then re-run; a result on a dirty tree would not describe the patch-id"


def _staged_under_push_note(repo_root: Path, scope: str) -> None:
    """Warn when --staged is used under enforce_at=push because staged verdicts cannot link to a push/merge."""
    if scope != "staged":
        return
    data, _ = load_config(repo_root)
    verdict_sec = data.get("verdict")
    enforce_at = verdict_sec.get("enforce_at", "push") if isinstance(verdict_sec, dict) else "push"
    if enforce_at == "push":
        sys.stderr.write(
            "vr gate: note: --staged under verdict.enforce_at=push records a staged verdict that "
            "`vr routing link` cannot match to a pushed/merged commit (use range scope for merge tracking).\n"
        )


def _run_full(repo_root: Path, staged: bool, base: Optional[str], static_only: bool) -> int:
    binding, _diff = patchid.compute(repo_root, staged=staged, base=base)
    _staged_under_push_note(repo_root, binding.scope)
    dirty = tree_dirty_paths(repo_root, staged_scope=binding.scope == "staged")
    if dirty:
        shown = ", ".join(dirty[:5]) + (" ..." if len(dirty) > 5 else "")
        return _inconclusive(
            f"the full gate needs a clean tree; not clean: {shown}",
            _dirty_hint(binding.scope == "staged"),
        )
    gates_path = repo_root / patchid.GATES_RELPATH
    gates_sha = hashlib.sha256(gates_path.read_bytes()).hexdigest() if gates_path.is_file() else None
    base_ref = None if binding.scope == "staged" else binding.base_sha
    before = tracked_snapshot(repo_root)
    checks = evaluate_full_checks(repo_root, static_only, base_ref, _range_files(repo_root, binding))
    after = tracked_snapshot(repo_root)
    if before is None or before != after:
        return _inconclusive(
            "a gate command modified tracked files; the result no longer describes the patch-id",
            "make the commands read-only (check, not fix), "
            + ("stage the change" if binding.scope == "staged" else "commit")
            + ", and re-run",
        )
    verdict = verdict_of(checks)
    log_paths = _write_failed_logs(repo_root / ".verifyrig" / "run" / binding.patch_id, checks)
    _print_checks(
        f"tier=full{', static-only' if static_only else ''}; patch-id {binding.patch_id}",
        checks,
        verdict,
        log_paths=log_paths,
        repo_root=repo_root,
    )
    if not static_only:
        out = write_layer1(repo_root, binding, checks, True, gates_sha)
        print(f"- layer1: {out.relative_to(repo_root).as_posix()}")
    return EXIT_PASS if verdict == "PASS" else EXIT_FAIL


# --------------------------------------------------------------------------- v0.4 compatibility


def evaluate_gate(
    repo_root: Path,
    static_only: bool = False,
    threshold: float = 85.0,
    base_ref: Optional[str] = None,
) -> Tuple[bool, float, List[CheckResult]]:
    """v0.4 entry point kept for the template shim. `threshold` is ignored; the score is only
    the share of passing checks (0-100) and carries no decision."""
    checks = evaluate_full_checks(repo_root, static_only=static_only, base_ref=base_ref)
    score = round(100.0 * sum(1 for c in checks if c.passed) / (len(checks) or 1), 1)
    return verdict_of(checks) == "PASS", score, checks


def run_pre_commit(repo_root: Path, scan_files: Optional[List[str]] = None) -> Tuple[bool, List[str]]:
    """v0.4 entry point kept for the pre-commit shim: (ok, messages) for the fast tier."""
    checks = evaluate_fast(repo_root, scan_files=scan_files)
    messages: List[str] = []
    for c in checks:
        if c.passed:
            messages.append(f"[PASS] {c.detail}")
        elif c.command is not None:
            messages.append(f"[FAIL] Command failed ({' '.join(c.command)}): {c.output or c.detail}")
        else:
            messages.append(f"[FAIL] {c.detail}")
    return all(c.passed for c in checks), messages


def legacy_full_main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="verifyrig Layer 1 full gate (same as `vr gate --full`)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--static-only", action="store_true")
    parser.add_argument("--threshold", type=float, default=None, help="deprecated, ignored")
    parser.add_argument("--base-ref", default=None, help="git base ref (e.g. origin/main)")
    parser.add_argument("--staged", action="store_true", help="index vs HEAD instead of a commit range")
    args = parser.parse_args(argv)
    if args.threshold is not None:
        print("deprecated: --threshold is ignored; every check is a hard PASS or FAIL (removed after v0.5)")
    return run_gate(
        args.repo_root.resolve(), "full", staged=args.staged, base=args.base_ref, static_only=args.static_only
    )


def legacy_fast_main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="verifyrig Layer 1 fast gate (same as `vr gate --fast`)")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    return run_gate(args.repo_root.resolve(), "fast")
