"""`vr revert-check`: the new tests must fail on the base code (design v0.5 §3.9).

In a disposable worktree at the base commit, the test files this change adds or modifies
are copied over from head, the test command runs, and the check passes only when the
command exits non-zero *and* a recognised test runner shows that tests actually ran.
This is one cheap deterministic substitute for mutation testing: the new tests must kill
the mutant that matters most, the pre-change code. It is NOT mutation testing, and the
kit does not run or enforce mutation tools.

Exit: 0 PASS (tests fail on base), 1 FAIL (they pass on base, or ran zero tests),
2 INCONCLUSIVE (nothing to check, unrecognised runner, timeout, cannot start),
3 configuration error. Fail closed: absent evidence is never a pass.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from . import gates, patchid, runner

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = patchid.EXIT_CONFIG
DEFAULT_TIMEOUT = 900

_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
_TEST_NAME = re.compile(
    r"(?:^test_.*|.*_test\.[^.]+|.*\.(?:test|spec)\.[^.]+|.*Tests?\.(?:java|kt|cs|swift)|.*_spec\.rb)$"
)


def is_test_path(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    if any(part.lower() in _TEST_DIRS for part in parts[:-1]):
        return True
    return bool(_TEST_NAME.match(parts[-1]))


def _fail(code: int, label: str, message: str, hint: str = "") -> int:
    sys.stderr.write(f"vr revert-check: {label}: {message}\n")
    if hint:
        sys.stderr.write(f"vr revert-check: hint: {hint}\n")
    return code


def changed_test_files(root: Path, base_sha: str, head: str, explicit: Sequence[str]) -> List[str]:
    """Added or modified paths between base and head that are test files (or the explicit list)."""
    proc = runner._git(root, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AM", base_sha, head)
    if proc.returncode != 0:
        raise patchid.PatchIdError("cannot list the changed files: " + proc.stderr.decode("utf-8", "replace").strip())
    changed = [p.decode("utf-8", "surrogateescape") for p in proc.stdout.split(b"\0") if p]
    if explicit:
        wanted = [e.replace("\\", "/").strip("/") for e in explicit]
        missing = [w for w in wanted if w not in changed]
        if missing:
            raise patchid.PatchIdError(
                f"--tests path(s) are not added or modified between base and head: {missing}",
                "name changed test files, relative to the repository root",
            )
        return wanted
    return [p for p in changed if is_test_path(p)]


def evaluate(returncode: int, output: str, command: List[str]) -> "tuple[int, str]":
    """Pure verdict on one run of the test command on the base code."""
    kind = gates._test_runner_kind(command)
    if kind is None:
        return (
            EXIT_INCONCLUSIVE,
            "the test command is not a recognised runner (unittest, pytest): cannot prove that tests ran",
        )
    if gates._ran_zero_tests(kind, returncode, output):
        return EXIT_FAIL, "the command ran zero tests on the base code (no evidence is not a pass)"
    if returncode == 0:
        return EXIT_FAIL, "the new tests PASS on the base code: they do not exercise the change"
    return EXIT_PASS, f"the command exits {returncode} on the base code with tests run: the new tests fail without the change"


def run(
    cwd: Path,
    test_cmd: List[str],
    base: Optional[str] = None,
    tests: Sequence[str] = (),
    timeout: int = DEFAULT_TIMEOUT,
) -> int:
    if not test_cmd:
        return _fail(EXIT_CONFIG, "config error", "--test-cmd needs a command", "for example --test-cmd python -m unittest discover -s tests")
    try:
        root = patchid.repo_toplevel(cwd)
        binding = patchid.resolve_binding(root, base=base)
        files = changed_test_files(root, binding.base_sha or "", binding.head or "", tests)
    except patchid.PatchIdError as exc:
        return _fail(EXIT_CONFIG, "config error", exc.message, exc.hint)
    if not files:
        return _fail(
            EXIT_INCONCLUSIVE,
            "INCONCLUSIVE",
            f"no added or modified test files between {binding.base_ref} and head",
            "a change without new tests has nothing to revert-check; name files with --tests if the names are unusual",
        )
    try:
        wt = runner.DisposableWorktree(root, binding.base_sha or "", binding.base_tree)
    except Exception as exc:  # ConfigError from the worktree helper
        return _fail(EXIT_CONFIG, "config error", str(getattr(exc, "message", exc)))
    try:
        base_root = wt.path.resolve()
        for rel in files:
            blob = runner._git(root, "cat-file", "blob", f"{binding.head}:{rel}")
            if blob.returncode != 0:
                return _fail(EXIT_CONFIG, "config error", f"cannot read {rel} at head")
            target = (wt.path / rel)
            if base_root not in target.resolve().parents:
                return _fail(EXIT_CONFIG, "config error", f"{rel} resolves outside the worktree")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob.stdout)
        resolved = gates._resolve_command(list(test_cmd))
        try:
            proc = subprocess.run(
                resolved, cwd=str(wt.path), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            return _fail(EXIT_INCONCLUSIVE, "INCONCLUSIVE", f"the test command timed out after {timeout}s")
        except OSError as exc:
            return _fail(EXIT_INCONCLUSIVE, "INCONCLUSIVE", f"cannot start the test command: {exc}")
    finally:
        for warning in wt.close():
            sys.stderr.write(f"vr revert-check: warning: {warning}\n")
    output = proc.stdout.decode("utf-8", "replace") + "\n" + proc.stderr.decode("utf-8", "replace")
    code, reason = evaluate(proc.returncode, output, list(test_cmd))
    label = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_INCONCLUSIVE: "INCONCLUSIVE"}[code]
    print(f"vr revert-check: {label}: {reason}")
    print(f"vr revert-check: test files taken from head: {', '.join(files)}")
    if code != EXIT_PASS:
        tail = output.strip()[-1500:]
        if tail:
            sys.stderr.write(tail + "\n")
    return code
