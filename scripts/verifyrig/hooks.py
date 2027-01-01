"""Enforcement: opt-in git hooks and the CI entry point (design v0.5 §3.4, D1, D2, D4).

Only these block. ``vr hooks install`` writes a ~10-line Python shim per hook into
``$(git rev-parse --git-common-dir)/hooks/``. The shim records the interpreter that
installed it and re-execs ``.verifyrig/scripts/vr.py hook <name>`` with it, so the gate
commands run where the project's test dependencies live. No shell is involved, so the
hooks work on Windows without ``bash`` on ``PATH``.

- ``pre-commit``: ``vr gate --fast``; with ``verdict.enforce_at: "commit"`` also a valid
  PASS for the staged patch-id.
- ``pre-push``: for every pushed ref that is not a deletion, a valid PASS for **that
  ref's commit** (never ``HEAD``). When the remote SHA is not all zeros it is the base, and
  ``--base`` / ``VERIFYRIG_BASE`` / ``gates.json verdict.base`` may only widen that range;
  one that narrows it is refused with exit 3 (D11). A new ref uses the §3.2 order. On
  failure it prints the exact next commands.
- ``vr ci``: ``vr gate --full``, plus the committed-verdict check when
  ``verdict.storage: "committed"``; with local storage the change is never reported as
  verified (D1). There is no LLM in CI (D2).

An existing hook or a set ``core.hooksPath`` makes install refuse. ``--chain`` moves an
existing hook to ``<name>.local``; ``vr hook <name>`` runs it first and stops if it fails.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import gates, patchid, verdict

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = patchid.EXIT_CONFIG

HOOK_NAMES = ("pre-commit", "pre-push")
OPTIONAL_HOOK_NAMES = ("post-commit",)
ALL_HOOK_NAMES = HOOK_NAMES + OPTIONAL_HOOK_NAMES
SHIM_MARKER = "# verifyrig git hook shim"
LOCAL_SUFFIX = ".local"
VR_RELPATH = (".verifyrig", "scripts", "vr.py")
_PATCH_ID_FILE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?\.json$")
_ATTESTATION_FILE = re.compile(r"^([0-9a-f]{40}(?:[0-9a-f]{24})?)\.runner\.json$")
_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_ZERO = re.compile(r"^0+$")


class HookError(Exception):
    """Configuration problem: exit 3."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


# --------------------------------------------------------------------------- git helpers


def _git(root: Path, *args: str) -> Tuple[int, str, str]:
    proc = patchid._run(["git", *args], root, patchid._real_env())
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace").strip(),
        proc.stderr.decode("utf-8", "replace").strip(),
    )


def hooks_dir(root: Path) -> Path:
    """``$(git rev-parse --git-common-dir)/hooks`` (shared by every linked worktree)."""
    rc, out, err = _git(root, "rev-parse", "--git-common-dir")
    if rc != 0 or not out:
        raise HookError(f"cannot locate the git common directory: {err}")
    common = Path(out)
    if not common.is_absolute():
        common = root / common
    return common.resolve() / "hooks"


def hooks_path_setting(root: Path) -> Optional[str]:
    """The effective ``core.hooksPath`` (any config scope), or None when unset."""
    rc, out, _ = _git(root, "config", "--get", "core.hooksPath")
    return out if rc == 0 and out else None


# --------------------------------------------------------------------------- shim


def shim_shebang(windows: Optional[bool] = None) -> str:
    """POSIX: ``/usr/bin/env python3``. Windows: ``/usr/bin/python``.

    Git for Windows does not run a hook through a shell: it reads the shebang, keeps only
    the name after the last ``/`` and drops every argument, then looks that name up on
    ``PATH`` (``compat/mingw.c`` ``parse_interpreter``). ``#!/usr/bin/env python`` would
    therefore resolve ``env`` (which lives next to ``bash`` in Git's ``usr/bin``) and lose
    ``python``; ``#!/usr/bin/python`` resolves ``python`` on ``PATH`` directly (D4).
    """
    if windows is None:
        windows = os.name == "nt"
    return "#!/usr/bin/python" if windows else "#!/usr/bin/env python3"


def render_shim(name: str, interpreter: str, windows: Optional[bool] = None) -> str:
    if name not in ALL_HOOK_NAMES:
        raise HookError(f"unknown hook {name!r} (supported: {', '.join(ALL_HOOK_NAMES)})")
    if name == "post-commit":
        missing_action = (
            "    sys.stderr.write('verifyrig: %s not found in %s; post-commit skipped\\n' % (VR, os.getcwd()))\n"
            "    sys.exit(0)"
        )
        invoke_lines = [
            "try:",
            "    subprocess.call([py, VR, 'hook', 'post-commit'] + sys.argv[1:])",
            "except OSError as exc:",
            "    sys.stderr.write('verifyrig: post-commit skipped: %s\\n' % exc)",
            "sys.exit(0)",
        ]
    else:
        missing_action = (
            f"    sys.exit('verifyrig: %s not found in %s; {name} blocked (re-run the installer)' % (VR, os.getcwd()))"
        )
        invoke_lines = [
            f"sys.exit(subprocess.call([py, VR, 'hook', {name!r}] + sys.argv[1:]))",
        ]
    lines = [
        shim_shebang(windows),
        f"{SHIM_MARKER} v1 (written by `vr hooks install`; `vr hooks uninstall` removes it)",
        "import os, subprocess, sys",
        f"PY = {interpreter!r}  # the interpreter that ran `vr hooks install`",
        f"VR = os.path.join({', '.join(repr(p) for p in VR_RELPATH)})",
        "if not os.path.isfile(VR):  # git runs hooks from the worktree root",
        missing_action,
        "py = PY if os.path.isfile(PY) else sys.executable",
        *invoke_lines,
    ]
    return "\n".join(lines) + "\n"


def is_shim(path: Path) -> bool:
    try:
        head = path.read_bytes()[:400]
    except OSError:
        return False
    return SHIM_MARKER.encode("ascii") in head


def is_post_commit_shim(path: Path) -> bool:
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    if len(raw) > 65536 or SHIM_MARKER.encode("ascii") not in raw[:400]:
        return False
    try:
        tree = ast.parse(raw.decode("utf-8", "replace"))
    except (SyntaxError, ValueError):
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess" and func.attr == "call"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.BinOp) and isinstance(first.op, ast.Add) and isinstance(first.left, ast.List):
            elts = first.left.elts
        elif isinstance(first, ast.List):
            elts = first.elts
        else:
            continue
        vals = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None for e in elts]
        for idx in range(len(vals) - 1):
            if vals[idx] == "hook" and vals[idx + 1] == "post-commit":
                return True
    return False


def shim_interpreter(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"^PY = (.+?)  #", text, re.MULTILINE)
    if not m:
        return None
    try:
        value = ast.literal_eval(m.group(1).strip())
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


def _write_shim(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".verifyrig-tmp")
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    if os.name != "nt":
        os.chmod(str(tmp), 0o755)
    os.replace(str(tmp), str(path))


def _selected(
    pre_commit: bool,
    pre_push: bool,
    post_commit: bool = False,
    all_hooks: bool = False,
    *,
    for_uninstall: bool = False,
) -> List[str]:
    if all_hooks:
        return list(ALL_HOOK_NAMES)
    if not pre_commit and not pre_push and not post_commit:
        return list(ALL_HOOK_NAMES if for_uninstall else HOOK_NAMES)
    return [
        n
        for n, on in (("pre-commit", pre_commit), ("pre-push", pre_push), ("post-commit", post_commit))
        if on
    ]


def _config_exit(cmd: str, exc: Exception) -> int:
    sys.stderr.write(f"vr {cmd}: config error: {getattr(exc, 'message', exc)}\n")
    hint = getattr(exc, "hint", "")
    if hint:
        sys.stderr.write(f"vr {cmd}: hint: {hint}\n")
    return EXIT_CONFIG


# --------------------------------------------------------------------------- vr hooks


_SCRIPT_EXTS = (".py", ".sh", ".bash", ".ps1", ".js", ".ts", ".mjs", ".rb", ".pl")
_SCRIPT_INTERPRETERS = frozenset({
    "python", "python3", "py", "node", "nodejs", "sh", "bash", "zsh", "dash",
    "cmd", "powershell", "pwsh", "env", "ruby", "perl",
})
_PACKAGE_RUNNERS = frozenset({"uv", "poetry", "npx", "npm", "pnpm", "yarn"})
_GENERIC_INTERPRETERS = _SCRIPT_INTERPRETERS | _PACKAGE_RUNNERS


def _token_base(token: str) -> str:
    base = token.rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(?:exe|cmd|bat)$", "", base)


def _is_script_interpreter(token: str) -> bool:
    base = _token_base(token)
    return bool(re.match(r"^python3(?:\.\d+)*\Z", base)) or base in _SCRIPT_INTERPRETERS


def _is_generic_interpreter(token: str) -> bool:
    base = _token_base(token)
    return bool(re.match(r"^python3(?:\.\d+)*\Z", base)) or base in _GENERIC_INTERPRETERS


def _clean_rel_token(token: str) -> str:
    norm = token.strip().replace("\\", "/")
    norm = re.sub(r"^(?:\./+)+", "", norm)
    if norm.startswith("/"):
        return "/" + re.sub(r"/+", "/", norm.lstrip("/"))
    return re.sub(r"/+", "/", norm)


def _command_signatures(argv: Sequence[str]) -> List[str]:
    """Identify script/module/binary tokens of a gate command for overlap detection with chained hooks."""
    sigs: List[str] = []
    first_norm = argv[0].strip().replace("\\", "/") if argv else ""
    first_is_script_interp = bool(first_norm) and _is_script_interpreter(first_norm)
    first_is_generic = bool(first_norm) and _is_generic_interpreter(first_norm)
    if first_norm and not first_norm.startswith("-") and not first_is_generic and (
        first_norm.lower().endswith(_SCRIPT_EXTS) or "/" in first_norm
    ):
        cleaned = _clean_rel_token(first_norm)
        sigs.append(cleaned)
        base = cleaned.rsplit("/", 1)[-1]
        if base and base != cleaned and not _is_generic_interpreter(base):
            sigs.append(base)
    elif first_is_script_interp:
        for idx in range(1, len(argv)):
            norm = argv[idx].strip().replace("\\", "/")
            prev = argv[idx - 1].strip()
            if prev == "-m" and norm and not norm.startswith("-"):
                sigs.append(f"-m {norm}")
                break
            if not norm or norm.startswith("-"):
                continue
            if prev in ("-c", "-e", "--eval"):
                break
            if norm.lower().endswith(_SCRIPT_EXTS):
                cleaned = _clean_rel_token(norm)
                sigs.append(cleaned)
                base = cleaned.rsplit("/", 1)[-1]
                if base and base != cleaned and not _is_generic_interpreter(base):
                    sigs.append(base)
            break
    if not sigs and argv:
        first = _clean_rel_token(first_norm)
        second = argv[1].strip().replace("\\", "/") if len(argv) >= 2 else ""
        if second and not second.startswith("-"):
            second = _clean_rel_token(second)
            if first and second:
                sigs.append(f"{first} {second}")
        elif first and not first_is_generic:
            sigs.append(first)
    return sigs


def detect_chained_fast_overlaps(root: Path) -> List[str]:
    """Warn-only detection of `pre-commit.local` invoking the same command as `gates.json` `tier: fast`."""
    local = hooks_dir(root) / ("pre-commit" + LOCAL_SUFFIX)
    if not os.path.lexists(str(local)):
        return []
    try:
        local_text = local.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    active_lines = [
        re.sub(r"(?<![A-Za-z0-9_./-])(?:\./+)+", "", ln.strip().replace("\\", "/"))
        for ln in local_text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    if not active_lines:
        return []
    body = "\n".join(active_lines)
    data, err = gates.load_config(root)
    if err or not isinstance(data, dict):
        return []
    overlaps: List[str] = []
    for name, entry, msg in gates.plan_entries(data):
        if entry is None or msg or entry.tier != "fast":
            continue
        matched: List[str] = []
        for sig in _command_signatures(entry.command):
            if os.name == "nt":
                hit = re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(sig)}(?![A-Za-z0-9_.-])", body, re.IGNORECASE)
            else:
                hit = re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(sig)}(?![A-Za-z0-9_.-])", body)
            if hit:
                matched.append(sig)
        if matched:
            overlaps.append(f"{name} ({matched[0]})")
    return overlaps


def _warn_chained_fast_overlaps(root: Path) -> None:
    overlaps = detect_chained_fast_overlaps(root)
    if not overlaps:
        return
    joined = ", ".join(overlaps)
    print(
        f"vr hooks: warning: pre-commit.local and {patchid.GATES_RELPATH.as_posix()} (tier: fast) "
        f"both appear to run {joined}; commits will run them twice"
    )
    print(
        f"vr hooks: hint: consolidate into {patchid.GATES_RELPATH.as_posix()} (single source of truth) "
        "and remove the duplicate invocation from pre-commit.local (or uninstall pre-commit.local)"
    )


def install(
    cwd: Path,
    pre_commit: bool = False,
    pre_push: bool = False,
    chain: bool = False,
    post_commit: bool = False,
    all_hooks: bool = False,
) -> int:
    """`vr hooks install`: opt-in. Refuses on an existing hook or a set core.hooksPath."""
    try:
        root = patchid.repo_toplevel(cwd)
        hooks_path = hooks_path_setting(root)
        if hooks_path is not None:
            raise HookError(
                f"core.hooksPath is set ({hooks_path}); git would not run hooks from the common hooks directory",
                "unset it (git config --unset core.hooksPath) or call `vr hook pre-commit|pre-push|post-commit` "
                "from the hook manager that owns that directory",
            )
        hdir = hooks_dir(root)
        names = _selected(pre_commit, pre_push, post_commit=post_commit, all_hooks=all_hooks)
        plan: List[Tuple[str, Path, bool]] = []  # (name, path, move existing to .local)
        problems: List[str] = []
        for name in names:
            path = hdir / name
            local = hdir / (name + LOCAL_SUFFIX)
            if not os.path.lexists(str(path)) or is_shim(path):
                plan.append((name, path, False))
            elif not chain:
                problems.append(f"{path} already exists (not a verifyrig shim)")
            elif os.path.lexists(str(local)):
                problems.append(f"{path} exists and {local.name} is already taken; cannot chain")
            else:
                plan.append((name, path, True))
        if problems:
            raise HookError(
                "refusing to install: " + "; ".join(problems),
                "re-run with --chain to keep the existing hook as <name>.local (it runs first), "
                "or remove it yourself",
            )
        hdir.mkdir(parents=True, exist_ok=True)
        interpreter = os.path.abspath(sys.executable)
        for name, path, move in plan:
            if move:
                os.replace(str(path), str(hdir / (name + LOCAL_SUFFIX)))
                print(f"vr hooks: moved the existing {name} hook to {name}{LOCAL_SUFFIX} (runs first)")
            _write_shim(path, render_shim(name, interpreter))
            print(f"vr hooks: installed {path} (interpreter {interpreter})")
    except (HookError, patchid.PatchIdError) as exc:
        return _config_exit("hooks install", exc)
    print(
        "vr hooks: pre-commit runs `vr gate --fast`; pre-push requires a valid PASS verdict for each pushed ref; "
        "optional post-commit records revert escapes and auto-links pushed PASS verdicts (never blocks)"
    )
    _warn_chained_fast_overlaps(root)
    return EXIT_PASS


def uninstall(
    cwd: Path,
    pre_commit: bool = False,
    pre_push: bool = False,
    post_commit: bool = False,
    all_hooks: bool = False,
) -> int:
    """`vr hooks uninstall`: remove our shims and restore a chained ``<name>.local``."""
    try:
        root = patchid.repo_toplevel(cwd)
        hdir = hooks_dir(root)
        for name in _selected(pre_commit, pre_push, post_commit=post_commit, all_hooks=all_hooks, for_uninstall=True):
            path = hdir / name
            local = hdir / (name + LOCAL_SUFFIX)
            if os.path.lexists(str(path)) and not is_shim(path):
                print(f"vr hooks: {path} is not a verifyrig shim; left in place")
                continue
            if os.path.lexists(str(path)):
                os.remove(str(path))
                print(f"vr hooks: removed {path}")
            if os.path.lexists(str(local)):
                os.replace(str(local), str(path))
                print(f"vr hooks: restored {name} from {local.name}")
    except (HookError, patchid.PatchIdError, OSError) as exc:
        return _config_exit("hooks uninstall", exc)
    return EXIT_PASS


def installed_summary(root: Path) -> dict:
    """Read-only summary of installed verifyrig git hook shims and ``core.hooksPath``."""
    hooks_path = hooks_path_setting(root)
    hdir = hooks_dir(root)
    active = hooks_path is None
    return {
        "core_hooks_path": hooks_path,
        "pre_commit": active and is_shim(hdir / "pre-commit"),
        "pre_push": active and is_shim(hdir / "pre-push"),
        "post_commit": active and is_post_commit_shim(hdir / "post-commit"),
    }


def status(cwd: Path) -> int:
    """`vr hooks status`: what is installed, which interpreter, what is chained."""
    try:
        root = patchid.repo_toplevel(cwd)
        hdir = hooks_dir(root)
        hooks_path = hooks_path_setting(root)
    except (HookError, patchid.PatchIdError) as exc:
        return _config_exit("hooks status", exc)
    if hooks_path is not None:
        print(f"core.hooksPath: {hooks_path} (git ignores {hdir}; the verifyrig shims there do not run)")
    for name in ALL_HOOK_NAMES:
        path = hdir / name
        local = hdir / (name + LOCAL_SUFFIX)
        if not os.path.lexists(str(path)):
            state = "not installed"
        elif is_shim(path):
            state = f"verifyrig shim (interpreter {shim_interpreter(path) or '?'})"
        else:
            state = "foreign hook (not verifyrig)"
        chained = f"; chained {local.name} runs first" if os.path.lexists(str(local)) else ""
        print(f"{name}: {state}{chained}")
    if not is_post_commit_shim(hdir / "post-commit"):
        print("tip: install optional post-commit hook with `vr hooks install --post-commit` for automatic escape_detection and merge linking")
    print("hooks are opt-in: `vr hooks install [--pre-commit] [--pre-push] [--post-commit] [--all] [--chain]`")
    _warn_chained_fast_overlaps(root)
    return EXIT_PASS


# --------------------------------------------------------------------------- vr hook <name>


def _vr_prefix() -> str:
    argv = [sys.executable, os.path.join(*VR_RELPATH)]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return " ".join(shlex.quote(a) for a in argv)


def _q(value: str) -> str:
    return subprocess.list2cmdline([value]) if os.name == "nt" else shlex.quote(value)


def _windows_argv(path: Path) -> List[str]:
    """Run a chained hook on Windows the way Git for Windows would, without a shell."""
    try:
        first = path.read_bytes()[:200].split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    except OSError as exc:
        raise HookError(f"cannot read {path}: {exc}") from exc
    if not first.startswith("#!"):
        return [str(path)]
    words = first[2:].replace("\\", "/").split()
    if not words:
        raise HookError(f"{path} has an empty shebang")
    name = words[0].rsplit("/", 1)[-1]
    if name == "env" and len(words) > 1:
        name = words[1]
    base = name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if base.startswith("python"):
        return [sys.executable, str(path)]
    found = shutil.which(name)
    if not found:
        raise HookError(f"cannot run the chained hook {path}: interpreter {name!r} is not on PATH")
    return [found, str(path)]


def run_chained(root: Path, name: str, args: Sequence[str], stdin: Optional[bytes]) -> int:
    """Run ``<hooks>/<name>.local`` first. 0 when absent or passing; its exit code otherwise."""
    local = hooks_dir(root) / (name + LOCAL_SUFFIX)
    if not os.path.lexists(str(local)):
        return EXIT_PASS
    if os.name == "nt":
        argv = _windows_argv(local)
    else:
        if not os.access(str(local), os.X_OK):
            print(f"verifyrig: {local} is not executable; ignored, as git ignores it")
            return EXIT_PASS
        argv = [str(local)]
    argv += list(args)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(root),
            input=stdin if stdin is not None else None,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            check=False,
        )
    except OSError as exc:
        raise HookError(f"cannot run the chained hook {local}: {exc}") from exc
    if proc.returncode != 0:
        print(f"verifyrig: chained hook {local.name} failed (exit {proc.returncode}); {name} blocked")
    return proc.returncode


def _print_verdict_next(binding: patchid.Binding, scope_args: List[str], tail: List[str]) -> None:
    vr = _vr_prefix()
    scope = " ".join(_q(a) for a in scope_args)
    author = "--author-tool <tool> --author-model <model> --author-tier <light|standard|high> --author-effort <effort>"
    print("  next (run from the repository root):")
    print(f"    {vr} gate --full {scope}")
    print("    # independent headless verifier (attested_by vr; needs gates.json verdict.runner):")
    print(f"    {vr} review --runner {scope} {author}")
    print("    # or an in-session verifier (attested_by self; not enough at the high tier):")
    print(f"    #   {vr} review --prepare {scope}")
    print(f"    #   run the verifier on .verifyrig/run/{binding.patch_id}/brief.md, save its findings")
    print(f"    #   JSON outside the repository, then: {vr} verdict record --from <findings.json> {scope} {author} --verifier-effort <effort>")
    print(f"    {vr} verdict check {scope}")
    for line in tail:
        print(f"    {line}")


def _pre_commit(root: Path) -> int:
    rc = gates.run_gate(root, "fast")
    if rc != EXIT_PASS:
        print(f"verifyrig: pre-commit blocked by the fast gate (exit {rc}).")
        print("  next: fix the reported check, `git add` the fix, then re-run:")
        print(f"    {_vr_prefix()} gate --fast")
        print("    git commit")
        return rc
    cfg = verdict.load_config(root)
    if cfg.enforce_at != "commit":
        return EXIT_PASS
    try:
        binding, _ = patchid.compute(root, staged=True)
    except patchid.PatchIdError as exc:
        print(f"verifyrig: pre-commit INCONCLUSIVE: {exc.message}")
        if exc.hint:
            print(f"  hint: {exc.hint}")
        return EXIT_INCONCLUSIVE
    if binding.patch_id == patchid.EMPTY:
        print("verifyrig: staged patch-id is empty; nothing to verify")
        return EXIT_PASS
    result = verdict.verify(root, binding)
    if result.ok:
        print(f"verifyrig: verdict PASS for the staged patch-id {binding.patch_id}")
        return EXIT_PASS
    print(f"verifyrig: commit blocked: no valid PASS verdict for the staged patch-id {binding.patch_id}")
    for p in result.problems or [f"the recorded verdict is {result.verdict}, not PASS"]:
        print(f"  - {p}")
    _print_verdict_next(binding, ["--staged"], ["git commit"])
    return EXIT_INCONCLUSIVE


def _current_branch_ref(root: Path) -> Optional[str]:
    rc, out, _ = _git(root, "symbolic-ref", "--quiet", "HEAD")
    return out if rc == 0 and out else None


def _short_ref(ref: str) -> str:
    for prefix in ("refs/heads/", "refs/tags/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


def _parse_push_lines(raw: bytes) -> List[Tuple[str, str, str, str]]:
    updates: List[Tuple[str, str, str, str]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 4 or not _SHA.match(parts[1]) or not _SHA.match(parts[3]):
            raise HookError(f"unexpected pre-push input line {line!r}")
        updates.append((parts[0], parts[1], parts[2], parts[3]))
    return updates


def _check_push_update(
    root: Path, remote: str, local_ref: str, local_sha: str, remote_ref: str, remote_sha: str
) -> int:
    head_ref = _current_branch_ref(root)
    rc, head_sha, _ = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    # The current branch may use @{upstream} (§3.2); any other ref is checked by its own SHA.
    head = "HEAD" if local_ref == head_ref and rc == 0 and head_sha == local_sha else local_sha
    label = f"{local_ref} ({local_sha[:12]}) -> {remote_ref}"
    try:
        binding, _ = patchid.compute(root, head=head, push_remote_sha=remote_sha)
    except patchid.BaseNarrowsPushError as exc:
        # D11: never print a remedy that narrows the range again; the fix is to widen or drop it.
        print(f"verifyrig: push blocked: {label}: config error: {exc.message}")
        if exc.hint:
            print(f"  hint: {exc.hint}")
        return EXIT_CONFIG
    except patchid.PatchIdError as exc:
        print(f"verifyrig: push blocked: {label}: INCONCLUSIVE: {exc.message}")
        if exc.hint:
            print(f"  hint: {exc.hint}")
        print("  next: make the base resolvable, then push again, e.g.:")
        print(f"    git fetch {_q(remote)}")
        if _ZERO.match(remote_sha):  # a new ref: the base is the branch the work forks from
            print(f"    {_vr_prefix()} patch-id --base origin/<branch-it-forks-from>")
        return EXIT_INCONCLUSIVE
    if binding.patch_id == patchid.EMPTY:
        print(f"verifyrig: {label}: empty patch-id against {binding.base_ref}; nothing to verify")
        return EXIT_PASS
    result = verdict.verify(root, binding)
    if result.ok:
        print(f"verifyrig: {label}: verdict PASS (patch-id {binding.patch_id})")
        return EXIT_PASS
    print(
        f"verifyrig: push blocked: {label} has no valid PASS verdict for patch-id {binding.patch_id} "
        f"(base {binding.base_ref})"
    )
    for p in result.problems or [f"the recorded verdict is {result.verdict}, not PASS"]:
        print(f"  - {p}")
    tail: List[str] = []
    pre: List[str] = []
    if head != "HEAD":
        branch = _short_ref(local_ref)
        pre.append(
            f"git switch {_q(branch)}" if local_ref.startswith("refs/heads/") else f"git switch --detach {local_sha}"
        )
        pre.append("# the commands below verify HEAD, so check out the pushed commit first")
    tail.append(f"git push {_q(remote)} {_q(local_ref)}:{_q(remote_ref)}")
    if pre:
        print("  first:")
        for line in pre:
            print(f"    {line}")
    _print_verdict_next(binding, ["--base", binding.base_ref], tail)
    return EXIT_INCONCLUSIVE


def _pre_push(root: Path, args: Sequence[str], stdin: bytes) -> int:
    remote = args[0] if args else "origin"
    verdict.load_config(root)  # a malformed verdict section is a config error, never a pass
    updates = _parse_push_lines(stdin)
    worst = EXIT_PASS
    for local_ref, local_sha, remote_ref, remote_sha in updates:
        if _ZERO.match(local_sha):
            print(f"verifyrig: {remote_ref}: deletion; nothing to verify")
            continue
        rc = _check_push_update(root, remote, local_ref, local_sha, remote_ref, remote_sha)
        worst = worse(worst, rc)
    return worst


def _post_commit(root: Path) -> int:
    """Best-effort post-commit telemetry hook (safe local auto-link, then revert escape detection). Always exits 0."""
    from . import routing

    # Link pushed PASS verdicts first so a `git revert` run right after `git push` still finds its merge line.
    try:
        if routing.store_path(root).is_file() and verdict.load_config(root).storage == "local":
            linked, _, cleared, _, _ = routing.link_merges(root, root, auto_only=True)
            if linked:
                print(f"vr hook post-commit: auto-linked {linked} merged PASS verdict(s)")
            for branch, cid in cleared:
                print(f"vr hook post-commit: cleared active assignment for {branch or '(detached)'} ({cid})")
    except Exception as exc:  # noqa: BLE001 - post-commit must never block commits
        sys.stderr.write(f"vr hook post-commit: warning: auto-link skipped: {type(exc).__name__}: {exc}\n")
    try:
        recorded = routing.record_revert_escapes(root)
        for cid, head_sha in recorded:
            print(f"vr hook post-commit: recorded revert escape for {cid} ({head_sha[:12]})")
    except Exception as exc:  # noqa: BLE001 - post-commit must never block commits
        sys.stderr.write(f"vr hook post-commit: warning: revert escape check skipped: {type(exc).__name__}: {exc}\n")
    return EXIT_PASS


def run_hook(cwd: Path, name: str, args: Sequence[str]) -> int:
    """`vr hook pre-commit|pre-push|post-commit` (called by the shims): post-commit never blocks."""
    try:
        root = patchid.repo_toplevel(cwd)
        stdin = sys.stdin.buffer.read() if name == "pre-push" else None
        if name == "post-commit":
            try:
                rc = run_chained(root, name, args, None)
                if rc != EXIT_PASS:
                    sys.stderr.write(f"vr hook post-commit: warning: chained hook exited {rc} (continuing)\n")
            except Exception as exc:  # noqa: BLE001 - post-commit must never block commits
                sys.stderr.write(f"vr hook post-commit: warning: chained hook error: {type(exc).__name__}: {exc}\n")
            return _post_commit(root)
        rc = run_chained(root, name, args, stdin)
        if rc != EXIT_PASS:
            return rc
        if name == "pre-commit":
            return _pre_commit(root)
        if name == "pre-push":
            return _pre_push(root, args, stdin or b"")
        raise HookError(f"unknown hook {name!r}")
    except (HookError, patchid.PatchIdError, verdict.ConfigError) as exc:
        if name == "post-commit":
            sys.stderr.write(f"vr hook post-commit: warning: {getattr(exc, 'message', exc)}\n")
            return EXIT_PASS
        return _config_exit(f"hook {name}", exc)
    except Exception as exc:  # noqa: BLE001 - a crashing hook must still block (except post-commit)
        if name == "post-commit":
            sys.stderr.write(f"vr hook post-commit: warning: internal error: {type(exc).__name__}: {exc}\n")
            return EXIT_PASS
        sys.stderr.write(f"vr hook {name}: internal error, blocking: {type(exc).__name__}: {exc}\n")
        return EXIT_INCONCLUSIVE


# --------------------------------------------------------------------------- vr ci


_RANK = {EXIT_PASS: 0, EXIT_INCONCLUSIVE: 1, EXIT_CONFIG: 2, EXIT_FAIL: 3}


def worse(a: int, b: int) -> int:
    """Worst of two exit codes: FAIL > config error > INCONCLUSIVE > PASS (unknown = FAIL)."""
    return a if _RANK.get(a, 4) >= _RANK.get(b, 4) else b


def committed_verdict_problems(root: Path) -> List[str]:
    """Every entry of ``.verifyrig/verdicts/`` must be a schema-valid ``<patch_id>.json``, or the
    schema-valid runner attestation ``<patch_id>.runner.json`` of a verdict next to it (D12)."""
    vdir = root / verdict.VERDICTS_DIR
    if not vdir.exists():
        return []
    if not vdir.is_dir():
        return [f"{verdict.VERDICTS_DIR.as_posix()} is not a directory"]
    vschema = verdict.findings.load_schema(verdict.findings.VERDICT_SCHEMA_FILE)
    aschema = verdict.findings.load_schema(verdict.findings.ATTESTATION_SCHEMA_FILE)
    problems: List[str] = []
    for entry in sorted(vdir.iterdir()):
        rel = (verdict.VERDICTS_DIR / entry.name).as_posix()
        if not entry.is_file() or entry.is_symlink():
            problems.append(f"{rel} is not a regular file")
            continue
        att = _ATTESTATION_FILE.match(entry.name)
        if att:
            _, doc = verdict._read_json(entry)
            if not isinstance(doc, dict):
                problems.append(f"{rel} is not valid JSON")
            elif verdict.jsonschema_lite.validate(doc, aschema):
                errors = verdict.jsonschema_lite.validate(doc, aschema)
                problems.append(f"{rel} is schema-invalid: " + "; ".join(errors[:3]))
            elif doc.get("patch_id") != att.group(1):
                problems.append(f"{rel} carries patch_id {doc.get('patch_id')}")
            elif not (vdir / f"{att.group(1)}.json").is_file():
                problems.append(f"{rel} has no verdict {att.group(1)}.json next to it")
            continue
        if not _PATCH_ID_FILE.match(entry.name):
            problems.append(f"{rel} is not named <patch_id>.json or <patch_id>.runner.json")
            continue
        _, doc = verdict._read_json(entry)
        if not isinstance(doc, dict):
            problems.append(f"{rel} is not valid JSON")
            continue
        errors = verdict.jsonschema_lite.validate(doc, vschema)
        if errors:
            problems.append(f"{rel} is schema-invalid: " + "; ".join(errors[:3]))
            continue
        if doc.get("patch_id") + ".json" != entry.name:
            problems.append(f"{rel} carries patch_id {doc.get('patch_id')}")
    return problems


def _tracked_unchanged(root: Path, rel: str) -> Optional[str]:
    rc, _, _ = _git(root, "ls-files", "--error-unmatch", "--", rel)
    if rc != 0:
        return f"{rel} is not committed (storage: committed)"
    rc, _, _ = _git(root, "cat-file", "-e", f"HEAD:{rel}")
    if rc != 0:
        return f"{rel} is not in the HEAD commit (storage: committed)"
    rc, _, _ = _git(root, "diff", "--quiet", "HEAD", "--", rel)
    if rc != 0:
        return f"{rel} differs from the HEAD commit"
    return None


def _ci_verdict_check(root: Path, base: Optional[str]) -> int:
    problems = committed_verdict_problems(root)
    if problems:
        print("verdict: INCONCLUSIVE -- .verifyrig/verdicts/ holds invalid files:")
        for p in problems:
            print(f"  - {p}")
        return EXIT_INCONCLUSIVE
    try:
        binding, _ = patchid.compute(root, base=base)
    except patchid.PatchIdError as exc:
        print(f"verdict: INCONCLUSIVE -- {exc.message}")
        if exc.hint:
            print(f"  hint: {exc.hint}")
        return EXIT_INCONCLUSIVE
    if binding.patch_id == patchid.EMPTY:
        print(f"verdict: empty patch-id against {binding.base_ref}; nothing to verify")
        return EXIT_PASS
    rel = (verdict.VERDICTS_DIR / f"{binding.patch_id}.json").as_posix()
    result = verdict.verify(root, binding)
    if result.ok:
        not_committed = _tracked_unchanged(root, rel)
        att_rel = (verdict.VERDICTS_DIR / f"{binding.patch_id}.runner.json").as_posix()
        if not not_committed and (root / att_rel).is_file():
            not_committed = _tracked_unchanged(root, att_rel)
        if not_committed:
            print(f"verdict: INCONCLUSIVE -- {not_committed}")
            return EXIT_INCONCLUSIVE
        print(f"verdict: PASS (patch-id {binding.patch_id}, {rel})")
        return EXIT_PASS
    print(f"verdict: INCONCLUSIVE -- no valid committed PASS verdict for patch-id {binding.patch_id}")
    for p in result.problems or [f"the recorded verdict is {result.verdict}, not PASS"]:
        print(f"  - {p}")
    return EXIT_INCONCLUSIVE


def ci(cwd: Path, base: Optional[str] = None, kit_manifest_path: Optional[str] = None) -> int:
    """`vr ci --base REF [--kit-manifest FILE]`: full gate, optional kit manifest check, plus committed verdict check."""
    try:
        root = patchid.repo_toplevel(cwd)
        cfg = verdict.load_config(root)
    except (patchid.PatchIdError, verdict.ConfigError) as exc:
        return _config_exit("ci", exc)
    km_rc: Optional[int] = None
    if kit_manifest_path is not None:
        from . import kit_manifest

        mpath = Path(kit_manifest_path)
        if not mpath.is_absolute():
            mpath = Path(cwd) / mpath
        rc_ht, out_ht, _ = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{tree}")
        head_tree = out_ht.strip() if rc_ht == 0 and out_ht.strip() else None
        try:
            if head_tree is None:
                kit_manifest.verify_installed(root, manifest_path=mpath)
                m_problems = ["cannot resolve HEAD^{tree} to verify committed kit tree"]
            else:
                tree_problems = kit_manifest.verify_installed(root, manifest_path=mpath, head_tree=head_tree)
                disk_problems = kit_manifest.verify_installed(root, manifest_path=mpath)
                m_problems = list(dict.fromkeys(tree_problems + disk_problems))
        except kit_manifest.ManifestError as exc:
            _config_exit("ci", exc)
            return EXIT_CONFIG
        if m_problems:
            print(f"kit manifest: INCONCLUSIVE ({len(m_problems)} problem(s) against {mpath}):")
            for p in m_problems:
                print(f"  - {p}")
            print("vr ci: aborted -- kit manifest verification failed")
            return EXIT_INCONCLUSIVE
        print(f"kit manifest: PASS (verified against {mpath})")
        km_rc = EXIT_PASS
    v_rc: Optional[int] = None
    if cfg.storage == "committed":
        # Checked before the gate re-runs, so it judges the committed evidence as committed.
        try:
            v_rc = _ci_verdict_check(root, base)
        except (verdict.ConfigError, verdict.jsonschema_lite.SchemaError) as exc:
            _config_exit("ci", exc)
            v_rc = EXIT_INCONCLUSIVE
    g_rc = gates.run_gate(root, "full", base=base)
    rc = g_rc if v_rc is None else worse(g_rc, v_rc)
    if km_rc is not None:
        rc = worse(rc, km_rc)
    gate_word = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_INCONCLUSIVE: "INCONCLUSIVE"}.get(g_rc, "config error")
    if v_rc is None:
        print(
            f"vr ci: Layer 1 full {gate_word}; verdict: not checked (storage=local) -- "
            "CI does not report this change as verified (D1)"
        )
    else:
        v_word = "PASS" if v_rc == EXIT_PASS else "INCONCLUSIVE"
        print(f"vr ci: Layer 1 full {gate_word}; verdict {v_word} (storage=committed)")
    return rc
