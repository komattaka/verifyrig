"""Patch-id binding: the code state a verdict covers (design v0.5 §3.2).

The patch-id is ``git patch-id --verbatim`` over one pinned diff. To make the id
independent of the user's git configuration, the diff and the patch-id run in a
throw-away bare repository that borrows the real object database through
``objects/info/alternates``. That repository has no system, global, or local config,
no attributes, no hooks, no worktree, and every ``GIT_*`` environment variable is
removed. The real repository is used only to resolve commits and trees
(``rev-parse``, ``merge-base``, ``write-tree``). git is never invoked through a shell.

Any failure to bind raises :class:`PatchIdError` (status INCONCLUSIVE, exit 3); a
binding is never guessed.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

EMPTY = "empty"
EXIT_CONFIG = 3
VERDICT_EXCLUDE = ":(exclude).verifyrig/verdicts/**"
# Routing telemetry (v0.7 §4) is data about reviews, never reviewed code; with committed storage it must not
# change the patch-id of the change it describes. Only the one store file, as a literal path, and only while it
# is a regular file in both bound trees: anything else under telemetry/, a symlink or a directory there is
# part of the patch.
TELEMETRY_STORE = ".verifyrig/telemetry/routing.jsonl"
TELEMETRY_EXCLUDE = ":(exclude,literal)" + TELEMETRY_STORE
GATES_RELPATH = Path(".verifyrig") / "gates.json"
BASE_ENV = "VERIFYRIG_BASE"
GIT_HOOK_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)


def glob_match(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob, supporting `**/` for zero or more directories."""
    norm_path = path.replace("\\", "/")
    norm_pat = pattern.replace("\\", "/")
    if "**/" not in norm_pat:
        return fnmatch.fnmatchcase(norm_path, norm_pat)
    candidates = [norm_pat]
    seen = {norm_pat}
    idx = 0
    while idx < len(candidates) and len(seen) < 64:
        cur = candidates[idx]
        idx += 1
        if fnmatch.fnmatchcase(norm_path, cur):
            return True
        if cur.startswith("**/"):
            nxt = cur[3:]
            if nxt not in seen:
                seen.add(nxt)
                candidates.append(nxt)
        pos = 0
        while True:
            found = cur.find("/**/", pos)
            if found == -1:
                break
            nxt = cur[:found] + "/" + cur[found + 4:]
            if nxt not in seen and len(seen) < 64:
                seen.add(nxt)
                candidates.append(nxt)
            pos = found + 1
    return False

# Pinned exactly as in design §3.2, plus pins for every remaining knob that changes
# the diff text (the isolated repository has no config, so these are belt and braces).
_PINNED_CONFIG = (
    "core.quotePath=false",
    "color.ui=never",
    "color.diff=never",
    "diff.noprefix=false",
    "diff.mnemonicPrefix=false",
    "diff.relative=false",
    "diff.suppressBlankEmpty=false",
    "diff.indentHeuristic=true",
    "diff.submodule=short",
    "diff.ignoreSubmodules=none",
)
_PINNED_DIFF_ARGS = (
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--full-index",
    "--binary",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--diff-algorithm=myers",
    "--indent-heuristic",
    "--submodule=short",
    "--ignore-submodules=none",
    "-U3",
    "--inter-hunk-context=0",
)
_HEX_ID = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_ZERO_SHA = re.compile(r"^0+$")


class PatchIdError(Exception):
    """The code state could not be bound. Never a pass: INCONCLUSIVE, exit 3."""

    status = "INCONCLUSIVE"
    exit_code = EXIT_CONFIG

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class BaseNarrowsPushError(PatchIdError):
    """An explicit base would verify less than a push publishes (design §9 D11): exit 3."""


@dataclass
class Binding:
    scope: str  # "range" | "staged"
    base_ref: str
    base_sha: Optional[str]  # None for the staged scope on an unborn branch
    head: Optional[str]  # head commit (range); None for the staged scope
    base_tree: str
    head_tree: str
    patch_id: str = ""

    def as_json(self) -> Dict[str, object]:
        data = asdict(self)
        return {
            "patch_id": data["patch_id"],
            "scope": data["scope"],
            "base": {"ref": data["base_ref"], "sha": data["base_sha"]},
            "head": data["head"],
            "base_tree": data["base_tree"],
            "head_tree": data["head_tree"],
        }


# --------------------------------------------------------------------------- real repo


def _run(args: Sequence[str], cwd: Path, env: Dict[str, str], stdin: bytes = b"") -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            list(args),
            cwd=str(cwd),
            env=env,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:  # git missing or not executable
        raise PatchIdError(f"cannot run git: {exc}", "install git and put it on PATH") from exc


def _real_env() -> Dict[str, str]:
    env = dict(os.environ)
    # Bind to the stored objects, never to `git replace` substitutes.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_real(cwd: Path, *args: str) -> Tuple[int, str, str]:
    proc = _run(["git", *args], cwd, _real_env())
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace").strip(),
        proc.stderr.decode("utf-8", "replace").strip(),
    )


def _write_tree(cwd: Path) -> Tuple[int, str, str]:
    """``git write-tree``, retried on a copy of the index when the index cannot be locked.

    A verifier inside the Codex ``workspace-write`` sandbox cannot create ``index.lock`` in the
    disposable worktree's git directory, so the plain call fails and ``vr patch-id --staged``
    (the command the brief tells it to run) would never bind. The retry reads the same index
    from a temporary copy and writes the same tree. It may need to write new tree objects; if the
    object store is not writable either, the retry fails. Any failure of the retry returns the
    original error, so nothing here can bind a wrong tree.
    """
    rc, out, err = _git_real(cwd, "write-tree")
    if rc == 0 and out:
        return rc, out, err
    if "index.lock" not in err:  # only the lock failure is retried; unmerged paths etc. stay errors
        return rc, out, err
    try:
        # `--git-path index` already honours GIT_INDEX_FILE; its relative output is relative to
        # the cwd of this call, so resolve it against exactly that cwd.
        rc2, rel, _ = _git_real(cwd, "rev-parse", "--git-path", "index")
        if rc2 != 0 or not rel:
            return rc, out, err
        src = Path(rel) if os.path.isabs(rel) else Path(cwd) / rel
        tmpdir = tempfile.mkdtemp(prefix="vr-index-")
        try:
            copy = Path(tmpdir) / "index"
            shutil.copyfile(str(src), str(copy))
            env = _real_env()
            env["GIT_INDEX_FILE"] = str(copy)
            proc = _run(["git", "write-tree"], cwd, env)
            tree = proc.stdout.decode("utf-8", "replace").strip()
            if proc.returncode == 0 and tree:
                return 0, tree, ""
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    except (OSError, PatchIdError):
        pass
    return rc, out, err


def _check_ref_text(ref: str, source: str) -> None:
    if not ref or ref.startswith("-") or any(c in ref for c in "\0\r\n"):
        raise PatchIdError(f"invalid base ref from {source}: {ref!r}")


def telemetry_excludes(cwd: Path, binding: "Binding") -> List[str]:
    """The pathspec that drops the telemetry store from the diff, or none when it is not a plain file."""
    for tree in (binding.base_tree, binding.head_tree):
        if not tree:
            continue
        rc, out, _ = _git_real(cwd, "ls-tree", tree, "--", TELEMETRY_STORE)
        if rc != 0 or (out and not out.startswith("100644 blob ")):
            return []
    return [TELEMETRY_EXCLUDE]


def _rev(cwd: Path, spec: str) -> Optional[str]:
    rc, out, _ = _git_real(cwd, "rev-parse", "--verify", "--quiet", spec)
    return out if rc == 0 and out else None


def repo_toplevel(cwd: Path) -> Path:
    rc, out, err = _git_real(cwd, "rev-parse", "--show-toplevel")
    if rc != 0 or not out:
        raise PatchIdError(f"not inside a git working tree: {err or cwd}", "run from inside the repository")
    return Path(out)


def _reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant {token!r}")


def _gates_verdict(toplevel: Path) -> Optional[dict]:
    path = toplevel / GATES_RELPATH
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PatchIdError(f"{GATES_RELPATH.as_posix()} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PatchIdError(f"{GATES_RELPATH.as_posix()} must be a JSON object")
    verdict = data.get("verdict")
    if verdict is None:
        return None
    if not isinstance(verdict, dict):
        raise PatchIdError(f"{GATES_RELPATH.as_posix()}: 'verdict' must be an object")
    return verdict


def _gates_base(toplevel: Path) -> Optional[str]:
    verdict = _gates_verdict(toplevel)
    base = verdict.get("base") if verdict else None
    if base is None:
        return None
    if not isinstance(base, str) or not base.strip():
        raise PatchIdError(f"{GATES_RELPATH.as_posix()}: 'verdict.base' must be a non-empty string")
    return base.strip()


def default_staged(cwd: Path, staged: bool = False, base: Optional[str] = None, range_scope: bool = False) -> bool:
    """The scope a command uses when the caller named none: ``gates.json`` decides.

    An explicit scope always wins: ``--staged``, ``--base``, ``--range``, ``VERIFYRIG_BASE``
    or ``gates.json verdict.base`` (each a range request). Otherwise
    ``verdict.enforce_at: "commit"`` (the no-remote setup) selects the staged scope, and
    anything else the range scope. An unreadable or invalid ``gates.json`` is an error,
    never a guessed scope.
    """
    if staged or base is not None or range_scope or os.environ.get(BASE_ENV):
        return staged
    toplevel = repo_toplevel(cwd)
    verdict = _gates_verdict(toplevel)
    if not verdict:
        return False
    if _gates_base(toplevel) is not None:
        return False
    enforce_at = verdict.get("enforce_at", "push")
    if enforce_at not in ("push", "commit"):
        raise PatchIdError(f"{GATES_RELPATH.as_posix()}: 'verdict.enforce_at' must be 'push' or 'commit'")
    return enforce_at == "commit"


BASE_REMEDIES = (
    "Remedies, any one, where <ref> is the branch this work forks from (for example origin/main), "
    "never a commit of the change itself such as HEAD~1: (1) pass --base <ref>; "
    "(2) export VERIFYRIG_BASE=<ref>; "
    "(3) set \"verdict\": {\"base\": \"<ref>\"} in .verifyrig/gates.json; "
    "(4) in a repo with no remote, use the staged scope: set \"verdict\": {\"enforce_at\": \"commit\"} "
    "in .verifyrig/gates.json (vr then defaults to --staged), stage the change and verify before committing"
)


def _explicit_bases(toplevel: Path, base: Optional[str]) -> List[Tuple[str, Optional[str]]]:
    return [
        ("--base", base),
        (BASE_ENV, os.environ.get(BASE_ENV) or None),
        (f"{GATES_RELPATH.as_posix()} verdict.base", _gates_base(toplevel)),
    ]


def _resolve_explicit(cwd: Path, ref: str, source: str) -> str:
    _check_ref_text(ref, source)
    sha = _rev(cwd, f"{ref}^{{commit}}")
    if not sha:
        raise PatchIdError(
            f"base ref {ref!r} from {source} does not resolve to a commit; verifyrig never guesses a base",
            f"fetch it (git fetch) or fix {source}. " + BASE_REMEDIES,
        )
    return sha


def _merge_base(cwd: Path, a: str, b: str) -> Optional[str]:
    rc, out, _ = _git_real(cwd, "merge-base", a, b)
    return out if rc == 0 and out else None


def _is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    rc, _, _ = _git_real(cwd, "merge-base", "--is-ancestor", ancestor, descendant)
    return rc == 0


def _push_base(cwd: Path, toplevel: Path, head: str, base: Optional[str], remote_sha: str) -> Tuple[str, str]:
    """Pre-push with a known remote SHA: the remote SHA wins; an explicit base may only widen.

    The range a push publishes is ``merge-base(head, remote)..head``. An explicit base is used
    only when ``merge-base(head, base)`` is an ancestor of (or equal to) that merge-base, so the
    verified range contains every pushed commit; otherwise the push is refused (exit 3).
    Design §9 D11.
    """
    _check_ref_text(remote_sha, "pre-push remote SHA")
    remote = _rev(cwd, f"{remote_sha}^{{commit}}")
    if not remote:
        raise PatchIdError(
            f"the remote SHA {remote_sha[:12]} of the pushed ref is not in the local repository",
            "fetch the remote (git fetch <remote>), then push again",
        )
    head_sha = _rev(cwd, f"{head}^{{commit}}")
    if not head_sha:
        raise PatchIdError(f"head {head!r} does not resolve to a commit")
    for source, ref in _explicit_bases(toplevel, base):
        if ref is None:
            continue
        sha = _resolve_explicit(cwd, ref, source)
        floor = _merge_base(cwd, head_sha, remote)
        mine = _merge_base(cwd, head_sha, sha)
        if floor is None or mine is None or not _is_ancestor(cwd, mine, floor):
            raise BaseNarrowsPushError(
                f"base {ref!r} from {source} narrows the pushed range: it would verify fewer commits than "
                f"this push publishes (everything after the remote SHA {remote[:12]})",
                f"remove the {source} override so the remote SHA is the base, or set it to a ref at or below "
                f"the remote SHA; then record a verdict that covers every pushed commit",
            )
        return ref, sha
    return remote_sha, remote


def resolve_base_ref(
    cwd: Path,
    head: str = "HEAD",
    base: Optional[str] = None,
    push_remote_sha: Optional[str] = None,
) -> Tuple[str, str]:
    """Return ``(ref, commit_sha)`` of the base ref, in the §3.2 resolution order.

    In the pre-push hook a non-zero remote SHA for the pushed ref comes first: ``--base``,
    ``VERIFYRIG_BASE`` and ``gates.json verdict.base`` may only widen the range it gives,
    never narrow it (D11). Otherwise an explicitly configured base that does not resolve is an
    error; it never falls through to a guessed base.
    """
    toplevel = repo_toplevel(cwd)
    if push_remote_sha and not _ZERO_SHA.match(push_remote_sha):
        return _push_base(cwd, toplevel, head, base, push_remote_sha)
    for source, ref in _explicit_bases(toplevel, base):
        if ref is None:
            continue
        return ref, _resolve_explicit(cwd, ref, source)

    fallbacks: List[str] = []
    if head == "HEAD":
        fallbacks.append("@{upstream}")
    fallbacks.append("origin/HEAD")
    for ref in fallbacks:
        sha = _rev(cwd, f"{ref}^{{commit}}")
        if sha:
            rc, name, _ = _git_real(cwd, "rev-parse", "--abbrev-ref", ref)
            return (name if rc == 0 and name else ref), sha

    raise PatchIdError(
        "no base ref resolved (tried --base, VERIFYRIG_BASE, gates.json verdict.base, @{upstream}, origin/HEAD);"
        " verifyrig never guesses a base",
        BASE_REMEDIES,
    )


def resolve_binding(
    cwd: Path,
    staged: bool = False,
    base: Optional[str] = None,
    head: str = "HEAD",
    push_remote_sha: Optional[str] = None,
) -> Binding:
    """Resolve the base and head trees for the range or staged scope (no patch-id yet)."""
    cwd = Path(cwd)
    if staged:
        if base is not None:
            raise PatchIdError("--staged and --base are mutually exclusive")
        repo_toplevel(cwd)
        rc, index_tree, err = _write_tree(cwd)
        if rc != 0 or not index_tree:
            raise PatchIdError(f"cannot read the index as a tree: {err}", "resolve unmerged paths first")
        head_sha = _rev(cwd, "HEAD^{commit}")
        base_tree = _rev(cwd, f"{head_sha}^{{tree}}") if head_sha else None
        if head_sha and not base_tree:
            raise PatchIdError("cannot resolve the HEAD tree")
        return Binding(
            scope="staged",
            base_ref="HEAD",
            base_sha=head_sha,
            head=None,
            base_tree=base_tree or "",  # "" = empty tree, filled in by compute()
            head_tree=index_tree,
        )

    _check_ref_text(head, "head")
    head_sha = _rev(cwd, f"{head}^{{commit}}")
    if not head_sha:
        raise PatchIdError(f"head {head!r} does not resolve to a commit", "make a commit first, or use --staged")
    base_ref, base_ref_sha = resolve_base_ref(cwd, head=head, base=base, push_remote_sha=push_remote_sha)
    rc, merge_base, err = _git_real(cwd, "merge-base", head_sha, base_ref_sha)
    if rc != 0 or not merge_base:
        raise PatchIdError(
            f"no merge-base between {head!r} and base {base_ref!r}: {err or 'unrelated histories'}",
            "pass a --base that shares history with the head",
        )
    base_tree = _rev(cwd, f"{merge_base}^{{tree}}")
    head_tree = _rev(cwd, f"{head_sha}^{{tree}}")
    if not base_tree or not head_tree:
        raise PatchIdError("cannot resolve the base or head tree")
    return Binding(
        scope="range",
        base_ref=base_ref,
        base_sha=merge_base,
        head=head_sha,
        base_tree=base_tree,
        head_tree=head_tree,
    )


# ----------------------------------------------------------------------- isolated git


class _IsolatedGit:
    """A config-free bare repository that reads the real repository's objects."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd
        self._tmp = Path(tempfile.mkdtemp(prefix="verifyrig-patchid-"))
        try:
            self._setup()
        except BaseException:
            self.close()
            raise

    def _setup(self) -> None:
        rc, objects, err = _git_real(self._cwd, "rev-parse", "--git-path", "objects")
        if rc != 0 or not objects:
            raise PatchIdError(f"cannot locate the object database: {err}")
        object_dirs = [(self._cwd / objects).resolve()]
        for extra in os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "").split(os.pathsep):
            if extra:
                object_dirs.append(Path(extra).resolve())
        rc, fmt, _ = _git_real(self._cwd, "rev-parse", "--show-object-format")
        object_format = fmt if rc == 0 and fmt in ("sha1", "sha256") else "sha1"

        home = self._tmp / "home"
        (home / ".config").mkdir(parents=True)
        template = self._tmp / "template"
        template.mkdir()
        empty = self._tmp / "empty"
        empty.write_bytes(b"")
        self._empty_file = empty
        self._repo = self._tmp / "iso.git"

        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(
            {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(empty),
                "GIT_ATTR_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "LC_ALL": "C",
            }
        )
        self._env = env
        init = ["git", "init", "--quiet", "--bare", f"--template={template}"]
        if object_format != "sha1":
            init.append(f"--object-format={object_format}")
        init.append(str(self._repo))
        proc = _run(init, self._tmp, env)
        if proc.returncode != 0:
            raise PatchIdError(f"cannot create the isolated repository: {proc.stderr.decode('utf-8', 'replace')}")
        alternates = "".join(p.as_posix() + "\n" for p in object_dirs)
        (self._repo / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (self._repo / "objects" / "info" / "alternates").write_bytes(alternates.encode("utf-8"))
        self._env["GIT_DIR"] = str(self._repo)

    def run(self, args: Sequence[str], stdin: bytes = b"") -> subprocess.CompletedProcess:
        pins: List[str] = []
        for item in _PINNED_CONFIG:
            pins += ["-c", item]
        pins += ["-c", f"core.attributesFile={self._empty_file}"]
        return _run(["git", *pins, *args], self._tmp, self._env, stdin)

    def close(self) -> None:
        shutil.rmtree(str(self._tmp), ignore_errors=True)

    def __enter__(self) -> "_IsolatedGit":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _probe_verbatim(iso: _IsolatedGit) -> None:
    proc = iso.run(["patch-id", "--verbatim"], b"")
    if proc.returncode != 0:
        raise PatchIdError(
            "this git does not support `git patch-id --verbatim`",
            "upgrade git; verifyrig never falls back to a whitespace-insensitive id",
        )


def _empty_tree(iso: _IsolatedGit) -> str:
    proc = iso.run(["hash-object", "-t", "tree", "--stdin"], b"")
    out = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not _HEX_ID.match(out):
        raise PatchIdError("cannot compute the empty tree id")
    return out


def _pinned_diff(iso: _IsolatedGit, binding: Binding) -> bytes:
    if not binding.base_tree:
        binding.base_tree = _empty_tree(iso)
    proc = iso.run([*_PINNED_DIFF_ARGS, binding.base_tree, binding.head_tree, "--", ".", VERDICT_EXCLUDE, *telemetry_excludes(iso._cwd, binding)])
    if proc.returncode != 0:
        raise PatchIdError(f"git diff failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def _patch_id(iso: _IsolatedGit, diff: bytes) -> str:
    if not diff.strip():
        return EMPTY
    proc = iso.run(["patch-id", "--verbatim"], diff)
    fields = proc.stdout.decode("ascii", "replace").split()
    if proc.returncode != 0 or not fields or not _HEX_ID.match(fields[0]):
        # A non-empty diff must never collapse to "empty" (that would pass the hook).
        raise PatchIdError("git patch-id produced no id for a non-empty diff", "upgrade git")
    return fields[0]


def compute(
    cwd: Path,
    staged: bool = False,
    base: Optional[str] = None,
    head: str = "HEAD",
    push_remote_sha: Optional[str] = None,
) -> Tuple[Binding, bytes]:
    """Resolve the binding and return it with its patch-id set, plus the pinned diff."""
    cwd = Path(cwd)
    binding = resolve_binding(cwd, staged=staged, base=base, head=head, push_remote_sha=push_remote_sha)
    with _IsolatedGit(cwd) as iso:
        _probe_verbatim(iso)
        diff = _pinned_diff(iso, binding)
        binding.patch_id = _patch_id(iso, diff)
    return binding, diff
