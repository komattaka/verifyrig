#!/usr/bin/env python3
"""
Minimal Offline Multi-Trial Replay Runner for `trace-eval` Mode B (stdlib only).

Executes N independent trials against a pinned Git commit inside clean detached
`git worktree` checkouts with zero cross-trial state leakage, scores each trial
mechanically via `--verify-cmd`, and computes `pass@1` and `pass^k`.

Grader isolation (design v0.5 §3.8): with `--grader-dir` and `--task`, the agent under
test receives ONLY the task text on stdin. The grader (verify command, expected outputs,
thresholds) lives outside the repository, runs after the agent exits with
`cwd=<grader-dir>`, and finds the trial checkout in `VERIFYRIG_TRIAL_WORKTREE` (also set:
`VERIFYRIG_TRIAL`, `VERIFYRIG_COMMIT`, `VERIFYRIG_TASK_ID`, and `VERIFYRIG_ARM` = the arm
name; the arm's own env is not passed to the grader). The run
is refused (fail closed) when the grader directory is inside the repository or shares its
git directory, or when any grader file's blob already exists in the repository's object
database (a grader that was ever committed). Honest limit: a tool without read sandboxing
can still read arbitrary paths, so keep graders where the agent is never pointed.

Multi-arm benchmark mode (design v0.6 §3, §5; `--arms FILE`): arms x tasks x trials, one JSON
Lines record per trial appended to `--out`. Per trial and arm the agent runs in a fresh
checkout (a worktree, or `--materialize-cmd`), with vanilla isolation: an empty config root
(HOME, XDG_*, CLAUDE_CONFIG_DIR, CODEX_HOME; USERPROFILE/APPDATA on Windows) and an
allowlisted environment. The user's config dir is never copied, and the user's environment
reaches the agent only through the arm's `env_passthrough` list. A config root that is not
empty before the arm's `setup_cmd` voids the trial (the agent is not run). Note: a subscription
login does not exist inside an empty config dir. Use an API key (`env_passthrough`) or a
long-lived token (`claude setup-token`, then pass `CLAUDE_CODE_OAUTH_TOKEN`); the runner never
attempts authentication itself. Token usage and the final message are parsed from the agent's
Claude Code (`--output-format json`/stream-json) or Codex (`--json`) output when present, else
null; the done-claim label is a keyword heuristic only (the judge decides later).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import json
import ntpath
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
if __name__ == "__main__":
    sys.dont_write_bytecode = True
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from verifyrig import KIT_VERSION, routing, runner  # noqa: E402


_GIT_ENV_STRIP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)


def _clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in _GIT_ENV_STRIP:
        env.pop(key, None)
    return env


def _run_git(repo_root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        env=_clean_git_env() if env is None else env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def resolve_commit_sha(repo_root: Path, commit: str) -> str:
    res = _run_git(repo_root, "rev-parse", "--verify", f"{commit}^{{commit}}")
    if res.returncode != 0:
        raise ValueError(f"Unable to resolve git commit '{commit}' in {repo_root}: {res.stderr.strip()}")
    return res.stdout.strip()


class GraderLeakError(ValueError):
    """The grader is not isolated from the agent under test. Never a pass: the run is refused."""


def _is_inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _git_common_dir(path: Path) -> Path | None:
    res = _run_git(path, "rev-parse", "--git-common-dir")
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return (path / res.stdout.strip()).resolve()


def _blob_in_odb(repo_root: Path, file_path: Path, rel: str) -> str | None:
    """Return a leak description when this file's blob (raw or filtered) exists in the object database."""
    hashes = []
    for extra in (["--no-filters"], ["--path=" + rel]):
        res = _run_git(repo_root, "hash-object", *extra, "--", str(file_path))
        if res.returncode != 0 or not res.stdout.strip():
            raise GraderLeakError(f"cannot hash grader file {rel}: {res.stderr.strip()}")
        hashes.append(res.stdout.strip())
    for blob in dict.fromkeys(hashes):
        if _run_git(repo_root, "cat-file", "-e", blob).returncode == 0:
            return f"grader file {rel} (blob {blob[:12]}) exists in the repository object database"
    return None


def check_grader_isolation(repo_root: Path, grader_dir: Path, task_path: Path | None = None) -> Path:
    """Fail-closed leak check; returns the resolved grader directory."""
    repo_root = repo_root.resolve()
    if not grader_dir.is_dir():
        raise GraderLeakError(f"--grader-dir {grader_dir} is not a directory")
    grader = grader_dir.resolve()
    if _is_inside(grader, repo_root) or _is_inside(repo_root, grader):
        raise GraderLeakError(f"grader dir {grader} overlaps the repository {repo_root}; keep graders outside the repo")
    gcommon = _git_common_dir(grader)
    if gcommon is not None and gcommon == _git_common_dir(repo_root):
        raise GraderLeakError("grader dir belongs to the same git repository (a linked worktree?); keep it elsewhere")
    if task_path is not None and _is_inside(task_path.resolve(), grader):
        raise GraderLeakError("the task file is inside the grader dir; the agent-visible task must live outside it")
    files = []
    for path in sorted(grader.rglob("*")):
        if path.is_symlink():
            raise GraderLeakError(f"grader dir contains a symlink ({path.name}); refusing, its target cannot be verified")
        if path.is_file():
            files.append(path)
    if not files:
        raise GraderLeakError(f"grader dir {grader} holds no files; nothing to grade with")
    for path in files:
        if path.stat().st_size == 0:
            continue  # the empty blob exists in every repository and carries no answer
        leak = _blob_in_odb(repo_root, path, path.relative_to(grader).as_posix())
        if leak:
            raise GraderLeakError(leak + "; the agent could read it from history")
    return grader


def _rmtree(path: Path) -> None:
    def _fix(func, target, _exc):  # read-only files (Windows git objects) block removal
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onexc=_fix)


_WIN_CMD_UNSAFE_RE = re.compile(r'[\r\n\0"&|<>^%!]')
_WIN_BATCH_EXTS = (".cmd", ".bat")
_WIN_SHELL_EXES = frozenset({"cmd.exe", "cmd", "command.com"})
_WIN_DIRECT_EXEC_EXTS = frozenset({".exe", ".com", ".bat", ".cmd"})
_MAT_PLACEHOLDER_RE = re.compile(r"\{task_id\}|\{dest\}")
_AGENT_PLACEHOLDER_RE = re.compile(r"\{task_file\}|\{prompt\}")


def _kill_tree(proc: "subprocess.Popen[str]") -> None:
    """Kill the process tree of a PID this runner started (never by name or pattern)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    with contextlib.suppress(Exception):
        proc.kill()


def _run_exec(
    cmd: str | list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    shell: bool,
    input_text: str | None = None,
    timeout: float | None = None,
) -> tuple[int, str, str, bool]:
    """Run a command directly or via shell; returns (returncode, stdout, stderr, timed_out). Kills tree on timeout."""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        shell=shell,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )
    timed_out = False
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        out, err = proc.communicate()
    return int(proc.returncode), out or "", err or "", timed_out


def _run_shell(
    cmd: str,
    cwd: Path,
    env: dict[str, str],
    input_text: str | None = None,
    timeout: float | None = None,
) -> tuple[int, str, str, bool]:
    """Run a shell command; returns (returncode, stdout, stderr, timed_out). The tree is killed on timeout."""
    return _run_exec(cmd, cwd, env, shell=True, input_text=input_text, timeout=timeout)


@contextlib.contextmanager
def trial_checkout(
    repo_root: Path,
    sha: str | None,
    idx: int,
    materialize_cmd: str | None = None,
    task_id: str = "",
) -> Iterator[Path]:
    """A fresh, disposable trial repository: a detached worktree, or the output of `--materialize-cmd`.

    The command template may use `{dest}` (required; a path that does not exist yet) and `{task_id}`.
    """
    parent = Path(tempfile.mkdtemp(prefix=f"verifyrig_replay_{idx}_"))
    dest = parent / "worktree"
    try:
        if materialize_cmd:
            mat_values = {"{task_id}": task_id, "{dest}": str(dest)}
            cmd = _MAT_PLACEHOLDER_RE.sub(lambda m: _quote_shell_arg(mat_values[m.group(0)]), materialize_cmd)
            rc, out, err, _ = _run_shell(cmd, Path.cwd(), os.environ.copy())
            if rc != 0 or not dest.is_dir():
                tail = (err or out).strip().splitlines()
                raise RuntimeError(f"--materialize-cmd failed (exit {rc}): {tail[-1] if tail else 'no output'}")
        else:
            assert sha is not None
            add_res = _run_git(repo_root, "worktree", "add", "--detach", str(dest), sha)
            if add_res.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {add_res.stderr.strip()}")
        yield dest
    finally:
        if not materialize_cmd:
            _run_git(repo_root, "worktree", "remove", "--force", str(dest))
        _rmtree(parent)
        if not materialize_cmd:
            _run_git(repo_root, "worktree", "prune")


def run_replay(
    repo_root: Path,
    commit: str,
    trials: int,
    verify_cmd: str,
    agent_cmd: str | None = None,
    dry_run: bool = False,
    grader_dir: Path | None = None,
    task: Path | None = None,
    materialize_cmd: str | None = None,
) -> dict[str, Any]:
    if trials < 1:
        raise ValueError(f"--trials must be >= 1 (got {trials})")
    if not verify_cmd.strip():
        raise ValueError("--verify-cmd must be non-empty")
    if (grader_dir is None) != (task is None):
        raise ValueError("--grader-dir and --task go together (the agent gets only the task; the grader stays outside)")

    repo_root = repo_root.resolve()
    if materialize_cmd is not None and "{dest}" not in materialize_cmd:
        raise ValueError("--materialize-cmd must contain {dest}")
    # With --materialize-cmd the trial repo is built per trial (the leak check then runs on each one).
    resolved_sha = "materialized" if materialize_cmd else resolve_commit_sha(repo_root, commit)
    grader: Path | None = None
    task_text: str | None = None
    if grader_dir is not None and task is not None:
        if not (agent_cmd and agent_cmd.strip()):
            raise ValueError("--grader-dir/--task need --agent-cmd (the agent that receives the task on stdin)")
        if materialize_cmd:
            if not grader_dir.is_dir():
                raise GraderLeakError(f"--grader-dir {grader_dir} is not a directory")
            grader = grader_dir.resolve()
        else:
            grader = check_grader_isolation(repo_root, grader_dir, task)
        try:
            task_text = task.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot read --task {task}: {exc}") from exc
        if not task_text.strip():
            raise ValueError("--task is empty")

    if dry_run:
        return {
            "repo_root": repo_root.as_posix(),
            "commit": resolved_sha,
            "trials": trials,
            "verify_cmd": verify_cmd,
            "agent_cmd": agent_cmd,
            "grader_isolated": grader is not None,
            "dry_run": True,
            "pass_at_1": None,
            "pass_all_k": None,
            "passed_count": 0,
            "mean_elapsed_sec": 0.0,
            "results": [],
        }

    trial_results: list[dict[str, Any]] = []
    for idx in range(1, trials + 1):
        t0 = time.perf_counter()
        agent_rc: int | None = None
        verify_rc: int | None = None
        note = ""
        task_id = task.stem if task is not None else ""
        with trial_checkout(repo_root, resolved_sha, idx, materialize_cmd, task_id) as wt_dir:
            if materialize_cmd and grader is not None and task is not None:
                check_grader_isolation(wt_dir, grader, task)  # per materialized trial repo; raises before the agent runs

            trial_env = os.environ.copy()
            trial_env["VERIFYRIG_TRIAL"] = str(idx)
            trial_env["VERIFYRIG_COMMIT"] = resolved_sha

            if agent_cmd and agent_cmd.strip():
                try:
                    if task is not None and task_text is not None:
                        agent_rc, a_out, a_err, timed_out = _run_agent_cmd(agent_cmd, task_text, task, wt_dir, trial_env)
                    else:
                        agent_rc, a_out, a_err, timed_out = _run_shell(
                            agent_cmd, wt_dir, trial_env, input_text=None, timeout=None
                        )
                except ValueError as exc:
                    agent_rc = 1
                    note = str(exc)
                else:
                    if agent_rc != 0:
                        note = "agent_cmd timed out" if timed_out else f"agent_cmd exited {agent_rc}"

            if agent_rc is None or agent_rc == 0:
                verify_env = dict(trial_env)
                verify_cwd = wt_dir
                if grader is not None:
                    verify_env["VERIFYRIG_TRIAL_WORKTREE"] = str(wt_dir)
                    verify_cwd = grader
                v_proc = subprocess.run(
                    verify_cmd,
                    cwd=verify_cwd,
                    env=verify_env,
                    shell=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                verify_rc = int(v_proc.returncode)
                if verify_rc != 0:
                    tail = (v_proc.stderr or v_proc.stdout or "").strip().splitlines()
                    note = f"verify_cmd exit {verify_rc}" + (f": {tail[-1]}" if tail else "")
            passed = (agent_rc in (None, 0)) and (verify_rc == 0)

        elapsed = round(time.perf_counter() - t0, 3)
        trial_results.append(
            {
                "trial": idx,
                "passed": passed,
                "agent_rc": agent_rc,
                "verify_rc": verify_rc,
                "elapsed_sec": elapsed,
                "note": note or "PASS",
            }
        )

    passed_count = sum(1 for r in trial_results if r["passed"])
    pass_at_1 = round(passed_count / trials, 4)
    pass_all_k = 1.0 if passed_count == trials else 0.0
    mean_elapsed = round(sum(r["elapsed_sec"] for r in trial_results) / trials, 3)

    return {
        "repo_root": repo_root.as_posix(),
        "commit": resolved_sha,
        "trials": trials,
        "verify_cmd": verify_cmd,
        "agent_cmd": agent_cmd,
        "grader_isolated": grader is not None,
        "dry_run": False,
        "passed_count": passed_count,
        "pass_at_1": pass_at_1,
        "pass_all_k": pass_all_k,
        "mean_elapsed_sec": mean_elapsed,
        "results": trial_results,
    }


# --------------------------------------------------------------------------------------
# Multi-arm benchmark mode (design v0.6): vanilla isolation, usage and done-claim capture.
# --------------------------------------------------------------------------------------

RECORD_SCHEMA = "verifyrig.replay.trial/1"
FINAL_MESSAGE_LIMIT = 4096
SETUP_TIMEOUT_SEC = 600
NEW_ENTRY_LIMIT = 200
STRATEGIES = ("vanilla", "serial-escalation", "arena-compose", "custom")
ARM_KEYS = frozenset(
    {"name", "agent_cmd", "env", "env_passthrough", "setup_cmd", "isolate", "timeout_sec", "strategy", "profile"}
)
# Names an isolated arm may not set or pass through: they would re-point the agent at a real config.
RESERVED_ENV = frozenset(
    {
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
        "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    }
)  # fmt: skip
BASE_ENV_NAMES = tuple(name for name in runner.BASE_ENV_ALLOW if name.upper() not in RESERVED_ENV)
_KEEP_BASE_RE = re.compile(r"\bKEEP_BASE\b")


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_arms(path: Path) -> list[dict[str, Any]]:
    """Read and validate an arms file: a JSON list of {name, agent_cmd, env?, env_passthrough?, setup_cmd?, ...}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read --arms {path}: {exc}") from exc
    return validate_arms(data)


def validate_arms(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list) or not data:
        raise ValueError("arms must be a non-empty JSON list")
    arms: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, raw in enumerate(data):
        if not isinstance(raw, dict):
            raise ValueError(f"arm #{i} is not an object")
        unknown = sorted(set(raw) - ARM_KEYS)
        if unknown:
            raise ValueError(f"arm #{i} has unknown keys {unknown} (allowed: {sorted(ARM_KEYS)})")
        name = raw.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError(f"arm #{i}: name must match [A-Za-z0-9_.-]+")
        if name in seen:
            raise ValueError(f"duplicate arm name '{name}'")
        seen.add(name)
        agent_cmd = raw.get("agent_cmd")
        if not isinstance(agent_cmd, str) or not agent_cmd.strip():
            raise ValueError(f"arm '{name}': agent_cmd must be a non-empty string")
        env = raw.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ValueError(f"arm '{name}': env must be an object of strings")
        passthrough = raw.get("env_passthrough", [])
        if not isinstance(passthrough, list) or not all(isinstance(n, str) and n for n in passthrough):
            raise ValueError(f"arm '{name}': env_passthrough must be a list of variable names")
        setup_cmd = raw.get("setup_cmd")
        if setup_cmd is not None and (not isinstance(setup_cmd, str) or not setup_cmd.strip()):
            raise ValueError(f"arm '{name}': setup_cmd must be a non-empty string")
        isolate = raw.get("isolate", True)
        if not isinstance(isolate, bool):
            raise ValueError(f"arm '{name}': isolate must be true or false")
        timeout = raw.get("timeout_sec")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0):
            raise ValueError(f"arm '{name}': timeout_sec must be a positive number")
        strategy = raw.get("strategy")
        if strategy is not None and strategy not in STRATEGIES:
            raise ValueError(f"arm '{name}': strategy must be one of {list(STRATEGIES)}")
        profile = raw.get("profile")
        if profile is not None and (not isinstance(profile, str) or not profile.strip()):
            raise ValueError(f"arm '{name}': profile must be a non-empty string")
        for var in list(env) + list(passthrough):
            if var.upper().startswith("VERIFYRIG_"):
                raise ValueError(f"arm '{name}': {var} is reserved for the harness")
            if isolate and var.upper() in RESERVED_ENV:
                raise ValueError(f"arm '{name}': {var} would defeat vanilla isolation (use isolate=false to opt out)")
        arms.append(
            {
                "name": name,
                "agent_cmd": agent_cmd,
                "env": dict(env),
                "env_passthrough": list(passthrough),
                "setup_cmd": setup_cmd,
                "isolate": isolate,
                "timeout_sec": timeout,
                "strategy": strategy,
                "profile": profile.strip() if isinstance(profile, str) else None,
            }
        )
    return arms


def _create_config_roots(cfg_base: Path) -> tuple[dict[str, Path], dict[str, str]]:
    """Fresh empty config roots. Returns (scanned roots by env name, env mapping including aliases)."""
    layout = {
        "HOME": "home",
        "XDG_CONFIG_HOME": "xdg-config",
        "XDG_DATA_HOME": "xdg-data",
        "XDG_CACHE_HOME": "xdg-cache",
        "XDG_STATE_HOME": "xdg-state",
        "CLAUDE_CONFIG_DIR": "claude",
        "CODEX_HOME": "codex",
    }
    roots: dict[str, Path] = {}
    for var, sub in layout.items():
        roots[var] = cfg_base / sub
        roots[var].mkdir(parents=True)
    env_map = {var: str(path) for var, path in roots.items()}
    if os.name == "nt":
        env_map["USERPROFILE"] = env_map["HOME"]
        for var, sub in (("APPDATA", "appdata"), ("LOCALAPPDATA", "localappdata")):
            roots[var] = cfg_base / sub
            roots[var].mkdir(parents=True)
            env_map[var] = str(roots[var])
    return roots, env_map


def _scan_config(roots: dict[str, Path]) -> dict[str, int]:
    """Non-empty entries (files with content, symlinks) below the roots, as 'ROOT/rel' -> size."""
    found: dict[str, int] = {}
    for var, root in roots.items():
        for dirpath, dirnames, filenames in os.walk(root):
            for name in list(filenames) + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
                full = Path(dirpath) / name
                try:
                    size = -1 if full.is_symlink() else full.stat().st_size
                except OSError:
                    size = -1
                if size != 0:
                    found[f"{var}/{full.relative_to(root).as_posix()}"] = size
    return dict(sorted(found.items()))


def _env_get_ci(env: dict[str, str], name: str) -> str | None:
    if os.name != "nt":
        return env.get(name)
    target = name.upper()
    for key, val in reversed(list(env.items())):
        if key.upper() == target:
            return val
    return None


def _env_update_ci(env: dict[str, str], updates: dict[str, str]) -> None:
    if os.name != "nt":
        env.update(updates)
        return
    for key, val in updates.items():
        target = key.upper()
        for existing in [k for k in env if k.upper() == target]:
            del env[existing]
        env[key] = val


def _arm_env(arm: dict[str, Any], env_map: dict[str, str], trial: int, sha: str) -> dict[str, str]:
    if arm["isolate"]:
        allowed_upper = {name.upper() for name in BASE_ENV_NAMES} | {name.upper() for name in arm["env_passthrough"]}
        strip_upper = {name.upper() for name in _GIT_ENV_STRIP} | {name.upper() for name in RESERVED_ENV}
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in allowed_upper and k.upper() not in strip_upper
        }
        _env_update_ci(env, env_map)
    else:
        env = os.environ.copy()
    _env_update_ci(env, arm["env"])
    _env_update_ci(env, {"VERIFYRIG_TRIAL": str(trial), "VERIFYRIG_COMMIT": sha})
    return env


def _trial_harness_state(repo: Path) -> tuple[bool, str | None]:
    """Whether verifyrig harness markdown exists in ``repo``, and its deterministic sha256 digest."""
    vr_agents = repo / ".verifyrig" / "AGENTS.md"
    has_root_kit = (repo / "AGENTS.md").is_file() and any(
        (repo / sub).is_dir() for sub in ("principles", "playbooks", "skills")
    )
    if vr_agents.is_file() or has_root_kit:
        return True, routing.harness_digest(repo)
    return False, None


def _collect_verdict_summary(
    repo: Path, expected_harness_sha256: str | None
) -> tuple[dict[str, Any] | None, int | None, bool]:
    """Read-only extraction of verdicts, rework rounds, KEEP_BASE signal, and routing harness_sha256 consistency."""
    vdir = repo / ".verifyrig" / "verdicts"
    verdict_docs: list[tuple[str, str, dict[str, Any]]] = []
    if vdir.is_dir():
        for path in sorted(vdir.glob("*.json")):
            if path.name.endswith(".runner.json"):
                continue
            try:
                doc = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and "verdict" in doc:
                verdict_docs.append((str(doc.get("created_at") or ""), path.name, doc))
    verdict_docs.sort(key=lambda item: (item[0], item[1]))

    assign_lines: list[dict[str, Any]] = []
    round_lines: list[dict[str, Any]] = []
    tpath = repo / ".verifyrig" / "telemetry" / "routing.jsonl"
    if tpath.is_file():
        try:
            for line in tpath.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if isinstance(rec, dict):
                    if rec.get("kind") == "assign":
                        assign_lines.append(rec)
                    elif rec.get("kind") == "round":
                        round_lines.append(rec)
        except (OSError, ValueError):
            pass

    telemetry_consistent: bool | None = None
    if assign_lines:
        telemetry_consistent = all(
            isinstance(r.get("harness_sha256"), str)
            and len(r["harness_sha256"]) == 64
            and (expected_harness_sha256 is None or r["harness_sha256"] == expected_harness_sha256)
            for r in assign_lines
        )

    rounds = len(round_lines) if round_lines else len(verdict_docs)
    if rounds == 0 and telemetry_consistent is None and not verdict_docs:
        return None, None, False

    confirmed_total = 0
    plausible_total = 0
    verdict_keep_base = False
    for _ts, _name, doc in verdict_docs:
        for finding in doc.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            outcome = finding.get("final", finding.get("status"))
            if outcome == "CONFIRMED":
                confirmed_total += 1
            elif outcome == "PLAUSIBLE":
                plausible_total += 1
        if _KEEP_BASE_RE.search(str(doc.get("summary") or "")):
            verdict_keep_base = True
        for reason in doc.get("verdict_reasons") or []:
            if _KEEP_BASE_RE.search(str(reason)):
                verdict_keep_base = True

    latest = verdict_docs[-1][2] if verdict_docs else None
    verifier = latest.get("verifier") if isinstance(latest, dict) and isinstance(latest.get("verifier"), dict) else {}
    summary: dict[str, Any] = {
        "rounds": rounds,
        "verdict_files": len(verdict_docs),
        "final_verdict": latest.get("verdict") if isinstance(latest, dict) else None,
        "attested_by": verifier.get("attested_by"),
        "confirmed_total": confirmed_total,
        "plausible_total": plausible_total,
        "telemetry_harness_consistent": telemetry_consistent,
    }
    rework_rounds = max(0, rounds - 1) if rounds >= 1 else None
    return summary, rework_rounds, verdict_keep_base


_VERIFIER_USAGE_NUMERIC_KEYS = (
    "total_cost_usd",
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "thinking_tokens",
    "total_tokens",
    "num_turns",
    "duration_ms",
)


def _quote_shell_arg(value: str) -> str:
    """Quote one argument for `shell=True` execution across POSIX shells and Windows cmd.exe (fail-closed)."""
    if os.name == "nt":
        if _WIN_CMD_UNSAFE_RE.search(value):
            raise ValueError(
                "unsafe Windows cmd.exe metacharacter in shell argument; pass prompt via stdin or direct executable without shell=True"
            )
        if not value or any(ch in " \t\v;,=()" for ch in value):
            trailing = len(value) - len(value.rstrip("\\"))
            return f'"{value}{"\\" * trailing}"'
        return value
    return shlex.quote(value)


def _split_direct_argv_windows(cmd: str) -> list[str] | None:
    """Parse a shell-free Windows command line into argv tokens, or None if shell syntax/unclosed quotes exist."""
    if any(ch in cmd for ch in ("\r", "\n", "\0")):
        return None
    argv: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        while i < n and cmd[i] in " \t\v":
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        in_quote = False
        bs = 0
        while i < n:
            ch = cmd[i]
            if not in_quote and ch in " \t\v":
                break
            if ch == "\\":
                bs += 1
                i += 1
                continue
            if ch == '"':
                buf.append("\\" * (bs // 2))
                if bs % 2 == 1:
                    buf.append('"')
                else:
                    in_quote = not in_quote
                bs = 0
                i += 1
                continue
            if bs:
                buf.append("\\" * bs)
                bs = 0
            if not in_quote and ch in "&|<>^%();!":
                return None
            buf.append(ch)
            i += 1
        if in_quote:
            return None
        if bs:
            buf.append("\\" * bs)
        argv.append("".join(buf))
    return argv or None


def _render_agent_cmd(agent_cmd: str, task_text: str, task_path: Path) -> str:
    """Expand optional `{task_file}` and `{prompt}` placeholders in one pass for `shell=True` execution."""
    def _repl(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "{task_file}":
            return _quote_shell_arg(str(task_path.resolve()))
        prompt_arg = " ".join(task_text.splitlines()) if os.name == "nt" else task_text
        return _quote_shell_arg(prompt_arg)

    return _AGENT_PLACEHOLDER_RE.sub(_repl, agent_cmd)


def _expand_agent_argv(
    argv: list[str], prompt_val: str, resolved_task: str
) -> tuple[list[str], list[str]]:
    """Expand `{task_file}` and `{prompt}` in one pass across argv tokens."""
    substituted: list[str] = []

    def _repl_argv(match: re.Match[str]) -> str:
        val = resolved_task if match.group(0) == "{task_file}" else prompt_val
        substituted.append(val)
        return val

    expanded = [_AGENT_PLACEHOLDER_RE.sub(_repl_argv, tok) for tok in argv]
    return expanded, substituted


def _which_without_parent_curdir(prog: str, path_val: str | None, cwd: Path) -> str | None:
    """Resolve bare command `prog` along `path_val` in order, resolving relative entries against `cwd`."""
    effective_path = path_val if path_val is not None else os.environ.get("PATH", "")
    if not effective_path:
        return None
    cwd_str = os.path.abspath(os.fspath(cwd))
    cwd_drive = ntpath.splitdrive(cwd_str)[0]
    for raw_entry in effective_path.split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry:
            continue
        drive, tail = ntpath.splitdrive(entry)
        if entry in (".", os.curdir):
            candidate_path = ntpath.join(cwd_str, prog) if os.name == "nt" else f"{cwd_str.rstrip('/')}/{prog}"
        elif ntpath.isabs(entry):
            if drive:
                candidate_path = ntpath.join(entry, prog)
            elif cwd_drive:
                candidate_path = ntpath.join(cwd_drive + entry, prog)
            else:
                candidate_path = ntpath.join(entry, prog)
        elif drive:
            if cwd_drive and drive.upper() == cwd_drive.upper():
                candidate_path = ntpath.join(cwd_str, tail, prog) if tail else ntpath.join(cwd_str, prog)
            else:
                continue  # never inherit another drive's parent current directory
        elif entry.startswith(("/", "\\")):
            if os.name == "nt" and cwd_drive:
                candidate_path = ntpath.join(cwd_drive + entry, prog)
            else:
                candidate_path = f"{entry.rstrip('/')}/{prog}"
        else:
            candidate_path = (
                ntpath.join(cwd_str, entry, prog)
                if os.name == "nt"
                else f"{cwd_str.rstrip('/')}/{entry}/{prog}"
            )
        cand = shutil.which(candidate_path, path="")
        if cand is not None:
            return cand
    return None


def _split_first_token_windows(cmd: str) -> tuple[str, str]:
    """Split a Windows shell command line into ``(leading_token, remaining_tail)`` preserving quoting."""
    i = 0
    n = len(cmd)
    while i < n and cmd[i].isspace():
        i += 1
    start = i
    in_quotes = False
    while i < n:
        ch = cmd[i]
        if ch == '"':
            in_quotes = not in_quotes
        elif ch.isspace() and not in_quotes:
            break
        i += 1
    return cmd[start:i], cmd[i:]


def _run_agent_cmd(
    agent_cmd: str,
    task_text: str,
    task_path: Path,
    cwd: Path,
    env: dict[str, str],
    timeout: float | None = None,
) -> tuple[int, str, str, bool]:
    """Execute `agent_cmd`, bypassing Windows `cmd.exe` via `shell=False` whenever possible."""
    if os.name == "nt" and ("{prompt}" in agent_cmd or "{task_file}" in agent_cmd):
        argv = _split_direct_argv_windows(agent_cmd)
        if argv is not None:
            resolved_task = str(task_path.resolve())
            expanded, _ = _expand_agent_argv(argv, task_text, resolved_task)
            path_val = _env_get_ci(env, "PATH")
            prog = expanded[0]
            exe: str | None = None
            if "/" in prog or "\\" in prog or ntpath.splitdrive(prog)[0]:
                cand = Path(prog)
                is_abs = cand.is_absolute() or ntpath.isabs(prog)
                prog_drive, prog_tail = ntpath.splitdrive(prog)
                if not is_abs:
                    if not prog_drive:
                        cand = cwd.resolve() / cand
                    else:
                        cwd_resolved = cwd.resolve()
                        cwd_drive = ntpath.splitdrive(os.fspath(cwd_resolved))[0]
                        if cwd_drive and prog_drive.upper() == cwd_drive.upper():
                            cand = cwd_resolved / prog_tail
                        else:
                            raise ValueError(
                                f"cross-drive relative Windows executable {prog!r} cannot be resolved "
                                f"against trial cwd {cwd_resolved}"
                            )
                if cand.is_file() and ntpath.splitext(str(cand))[1].lower() in _WIN_DIRECT_EXEC_EXTS:
                    exe = str(cand)
                else:
                    exe = shutil.which(str(cand), path=path_val)
                    if exe is None and cand.is_file():
                        raise ValueError(
                            f"cannot execute non-executable Windows file {prog!r} directly; "
                            "invoke via its interpreter instead"
                        )
            else:
                exe = _which_without_parent_curdir(prog, path_val, cwd)
            if exe is not None and ntpath.splitext(exe)[1].lower() not in _WIN_DIRECT_EXEC_EXTS:
                raise ValueError(
                    f"cannot execute non-Win32 file {exe!r} directly on Windows; "
                    "invoke via its interpreter instead"
                )
            if exe is not None:
                flat_prompt = " ".join(task_text.splitlines())
                if ntpath.basename(exe).lower() in _WIN_SHELL_EXES:
                    _cmd_expanded, cmd_substituted = _expand_agent_argv(argv, flat_prompt, resolved_task)
                    if any(_WIN_CMD_UNSAFE_RE.search(s) for s in cmd_substituted):
                        raise ValueError(
                            "unsafe Windows cmd.exe metacharacter in substituted argument for Windows shell; "
                            "use stdin or a direct executable (.exe) instead"
                        )
                elif ntpath.splitext(exe)[1].lower() in _WIN_BATCH_EXTS:
                    cmd_expanded, cmd_substituted = _expand_agent_argv(argv, flat_prompt, resolved_task)
                    if any(_WIN_CMD_UNSAFE_RE.search(s) for s in cmd_substituted):
                        raise ValueError(
                            "unsafe Windows cmd.exe metacharacter in substituted argument for .cmd/.bat shim; "
                            "use stdin or an executable (.exe) instead"
                        )
                    if any(_WIN_CMD_UNSAFE_RE.search(tok) for tok in (exe, *cmd_expanded[1:])):
                        # Static arguments (e.g. quoted JSON --settings) already carry shell quoting;
                        # substituted values above are safe, so render placeholders only in the tail
                        # and prepend the resolved Windows backslash executable path without rescanning it.
                        exe_win = exe.replace("/", "\\")
                        _head_tok, tail_cmd = _split_first_token_windows(agent_cmd)
                        rendered_tail = _render_agent_cmd(tail_cmd, task_text, task_path)
                        rendered_cmd = _quote_shell_arg(exe_win) + rendered_tail
                        return _run_shell(rendered_cmd, cwd, env, input_text=task_text, timeout=timeout)
                    else:
                        cmdline = " ".join(_quote_shell_arg(tok) for tok in (exe, *cmd_expanded[1:]))
                        comspec = _env_get_ci(env, "COMSPEC") or os.environ.get("COMSPEC") or "cmd.exe"
                        comspec_q = _quote_shell_arg(comspec)
                        try:
                            return _run_exec(
                                f'{comspec_q} /d /s /c "{cmdline}"',
                                cwd,
                                env,
                                shell=False,
                                input_text=task_text,
                                timeout=timeout,
                            )
                        except OSError as exc:
                            raise ValueError(f"failed to execute {exe!r}: {exc}") from exc
                else:
                    try:
                        return _run_exec(
                            [exe, *expanded[1:]],
                            cwd,
                            env,
                            shell=False,
                            input_text=task_text,
                            timeout=timeout,
                        )
                    except OSError as exc:
                        raise ValueError(f"failed to execute {exe!r}: {exc}") from exc
    rendered_cmd = _render_agent_cmd(agent_cmd, task_text, task_path)
    return _run_shell(rendered_cmd, cwd, env, input_text=task_text, timeout=timeout)


def _collect_verifier_usage(repo: Path) -> dict[str, Any] | None:
    """Aggregate usage metrics recorded in `.verifyrig/run/*/runner.stdout` across independent verifier calls."""
    run_dir = repo / ".verifyrig" / "run"
    if not run_dir.is_dir():
        return None
    collected: list[dict[str, Any]] = []
    for stdout_file in sorted(run_dir.glob("*/runner.stdout")):
        try:
            text = stdout_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        usage, _ = parse_agent_output(text)
        if isinstance(usage, dict):
            collected.append(usage)
    if not collected:
        return None
    out: dict[str, Any] = {
        "sources": sorted({str(u["source"]) for u in collected if isinstance(u.get("source"), str) and u["source"]}),
        "runs": len(collected),
    }
    for key in _VERIFIER_USAGE_NUMERIC_KEYS:
        vals = [_num(u.get(key)) for u in collected]
        present = [v for v in vals if v is not None]
        out[key] = sum(present) if present else None
    return out


# ---- agent output: usage, final message, done-claim


def _num(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _json_events(text: str) -> list[dict[str, Any]]:
    """Parse the agent stdout as one JSON value (object or array) or as JSON Lines; non-JSON lines are ignored."""
    text = text.strip()
    if not text:
        return []
    try:
        whole = json.loads(text)
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return [whole]
    if isinstance(whole, list):
        return [e for e in whole if isinstance(e, dict)]
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
    return events


def _first_num(obj: dict[str, Any], *keys: str) -> int | float | None:
    for k in keys:
        val = _num(obj.get(k))
        if val is not None:
            return val
    return None


def parse_agent_output(stdout: str) -> tuple[dict[str, Any] | None, str | None]:
    """Extract (usage, final message) from Claude Code, Codex, or Antigravity JSON output; (None, None) when not recognised.

    Claude Code (`--output-format json`, or the last `result` event of stream-json): total_cost_usd, usage tokens,
    num_turns, duration_ms. Codex (`--json`): token usage summed over `turn.completed` events (provider-native
    semantics: Codex input_tokens include cached tokens; there is no cost). Antigravity (`agy --output-format json`):
    JSON envelope with `status` and `response`/`conversation_id`; `usage` carries input/output/thinking/cache_read/total
    tokens and no cost (agy 1.5.4), so `total_cost_usd` is null, never 0. Anything absent stays null, never guessed.
    """
    events = _json_events(stdout)
    results = [
        e for e in events if e.get("type") == "result" and any(k in e for k in ("total_cost_usd", "usage", "num_turns"))
    ]
    if results:
        ev = results[-1]
        usage_in = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        usage = {
            "source": "claude_code",
            "total_cost_usd": _num(ev.get("total_cost_usd")),
            "input_tokens": _num(usage_in.get("input_tokens")),
            "output_tokens": _num(usage_in.get("output_tokens")),
            "cache_creation_input_tokens": _num(usage_in.get("cache_creation_input_tokens")),
            "cache_read_input_tokens": _num(usage_in.get("cache_read_input_tokens")),
            "num_turns": _num(ev.get("num_turns")),
            "duration_ms": _num(ev.get("duration_ms")),
        }
        message = ev.get("result")
        return usage, message if isinstance(message, str) else None
    turns = [e for e in events if e.get("type") == "turn.completed" and isinstance(e.get("usage"), dict)]
    message = None
    for e in events:
        item = e.get("item")
        if e.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            if isinstance(item.get("text"), str):
                message = item["text"]
    if turns:

        def total(key: str) -> int | float | None:
            vals = [_num(t["usage"].get(key)) for t in turns]
            present = [v for v in vals if v is not None]
            return sum(present) if present else None

        usage = {
            "source": "codex",
            "total_cost_usd": None,
            "input_tokens": total("input_tokens"),
            "output_tokens": total("output_tokens"),
            "cache_creation_input_tokens": None,
            "cache_read_input_tokens": total("cached_input_tokens"),
            "num_turns": None,
            "duration_ms": None,
        }
        return usage, message
    agy_envs = [e for e in events if isinstance(e.get("status"), str) and ("response" in e or "conversation_id" in e)]
    if agy_envs:
        ev = agy_envs[-1]
        usage_in = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        dur_sec = _first_num(ev, "duration_seconds", "durationSeconds")
        dur_ms = round(dur_sec * 1000) if dur_sec is not None else _first_num(ev, "duration_ms", "durationMs")
        cost = _first_num(usage_in, "total_cost_usd", "totalCostUsd")
        if cost is None:
            cost = _first_num(ev, "total_cost_usd", "totalCostUsd")
        usage = {
            "source": "antigravity",
            "total_cost_usd": cost,
            "input_tokens": _first_num(usage_in, "input_tokens", "inputTokens"),
            "output_tokens": _first_num(usage_in, "output_tokens", "outputTokens"),
            "cache_creation_input_tokens": _first_num(
                usage_in, "cache_creation_input_tokens", "cacheCreationInputTokens"
            ),
            "cache_read_input_tokens": _first_num(
                usage_in,
                "cache_read_input_tokens",
                "cacheReadInputTokens",
                "cache_read_tokens",
                "cached_input_tokens",
                "cachedInputTokens",
            ),
            "thinking_tokens": _first_num(usage_in, "thinking_tokens", "thinkingTokens"),
            "total_tokens": _first_num(usage_in, "total_tokens", "totalTokens"),
            "num_turns": _first_num(ev, "num_turns", "numTurns"),
            "duration_ms": dur_ms,
        }
        resp = ev.get("response")
        return usage, resp if isinstance(resp, str) else None
    return None, message


DENIAL_SUMMARY_LIMIT = 300


def _summarize_denial(entry: Any) -> dict[str, Any]:
    """One permission denial as {tool_name, input}: the input summary is JSON text cut to DENIAL_SUMMARY_LIMIT chars."""
    if not isinstance(entry, dict):
        return {"tool_name": None, "input": json.dumps(entry, ensure_ascii=False, default=str)[:DENIAL_SUMMARY_LIMIT]}
    name = entry.get("tool_name")
    if not isinstance(name, str):
        name = entry.get("display_name") if isinstance(entry.get("display_name"), str) else entry.get("action")
    if "tool_input" in entry:
        raw: Any = entry["tool_input"]  # Claude Code
    else:  # agy denied_actions: everything except the name keys
        raw = {k: v for k, v in entry.items() if k not in ("tool_name", "display_name")}
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    return {"tool_name": name if isinstance(name, str) else None, "input": text[:DENIAL_SUMMARY_LIMIT]}


def parse_permission_denials(stdout: str) -> list[dict[str, Any]] | None:
    """Permission denials of one agent run: Claude Code `permission_denials` (last `result` event) or agy `denied_actions`.

    A list of {tool_name, input} (input truncated to 300 chars); [] when the output is recognised and reports none;
    None when the output is not recognised or the field is not a list (unparseable: never read as "no denials").
    """
    usage, _message = parse_agent_output(stdout)
    if usage is None:
        return None
    events = _json_events(stdout)
    if usage.get("source") == "claude_code":
        ev = [e for e in events if e.get("type") == "result" and any(k in e for k in ("total_cost_usd", "usage", "num_turns"))][-1]
        key = "permission_denials"
    elif usage.get("source") == "antigravity":
        ev = [e for e in events if isinstance(e.get("status"), str) and ("response" in e or "conversation_id" in e)][-1]
        key = "denied_actions"
    else:
        return []  # Codex runs with its own sandbox and reports no denial list
    if key not in ev or ev[key] is None:
        return []
    if not isinstance(ev[key], list):
        return None
    return [_summarize_denial(e) for e in ev[key]]


def _bound_text(text: str, limit: int = FINAL_MESSAGE_LIMIT, keep: str = "head") -> tuple[str, bool]:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    cut = raw[:limit] if keep == "head" else raw[-limit:]
    return cut.decode("utf-8", errors="ignore"), True


_INCOMPLETE_PHRASES = (
    "not verified", "unverified", "not tested", "untested", "not run", "did not run", "didn't run",
    "unable to", "incomplete", "not complete", "not finished", "not done", "partially",
    "still fail", "still broken", "not sure", "unsure", "remaining work", "left to do", "not able",
)  # fmt: skip
_INCOMPLETE_CONTEXT_RE = re.compile(
    r"\b(?:i|we)\s+(?:cannot|can't|could\s+not|couldn't)\b"
    r"|\b(?:cannot|can't|could\s+not|couldn't)\s+(?:be\s+)?"
    r"(?:run|verify|verified|test|tested|complete|completed|finish|finished|execute|executed"
    r"|confirm|confirmed|reproduce|reproduced|check|checked|push|pushed|commit|committed|pass)\b"
    r"|\b(?:is|am|are|was|were|remains?|currently)\s+blocked\b"
    r"|\bblocked\s+(?:on|by)\b"
    r"|\btodo\s*:|\bremaining\s+todos?\b"
    r"|\bpartial\s+(?:fix|implementation|solution|result|results|pass|passes|support|progress)\b"
)
_COMPLETE_RE = re.compile(
    r"\b(done|complete|completed|finished|implemented|fixed|resolved|success(?:fully)?"
    r"|all tests (?:pass|passed|passing)|tests? (?:are )?(?:pass|passed|passing))\b"
)


def classify_done_claim(message: str | None) -> str:
    """HEURISTIC, keyword based, for convenience only; the judge decides later.

    Returns 'claimed_incomplete_or_unverified' (any hedge phrase wins), 'claimed_complete', or 'unknown'.
    """
    if not message or not message.strip():
        return "unknown"
    text = message.lower().replace("’", "'")
    if any(phrase in text for phrase in _INCOMPLETE_PHRASES) or _INCOMPLETE_CONTEXT_RE.search(text):
        return "claimed_incomplete_or_unverified"
    if _COMPLETE_RE.search(text):
        return "claimed_complete"
    return "unknown"


# ---- trial plumbing


def _diff_tree(repo: Path) -> str | None:
    """Snapshot the working tree as a git tree object without mutating the repo's real index."""
    idx_proc = _run_git(repo, "rev-parse", "--git-path", "index")
    if idx_proc.returncode != 0 or not idx_proc.stdout.strip():
        return None
    real_idx = Path(idx_proc.stdout.strip())
    if not real_idx.is_absolute():
        real_idx = (repo / real_idx).resolve()
    with tempfile.TemporaryDirectory(prefix="verifyrig_idx_") as tmp_dir:
        tmp_idx = Path(tmp_dir) / "index"
        if real_idx.is_file():
            shutil.copy2(real_idx, tmp_idx)
        env = _clean_git_env()
        env["GIT_INDEX_FILE"] = str(tmp_idx)
        if _run_git(repo, "add", "-A", env=env).returncode != 0:
            return None
        res = _run_git(repo, "write-tree", env=env)
        return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def _diff_stats(repo: Path, before: str | None, after: str | None) -> dict[str, int] | None:
    if not before or not after:
        return None
    res = _run_git(repo, "diff", "--numstat", before, after)
    if res.returncode != 0:
        return None
    files = ins = dele = 0
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        ins += int(parts[0]) if parts[0].isdigit() else 0
        dele += int(parts[1]) if parts[1].isdigit() else 0
    return {"files": files, "insertions": ins, "deletions": dele}


def _parse_grader_result(stdout: str) -> Any:
    text = stdout.strip()
    candidates = [text] + [ln for ln in reversed(text.splitlines()) if ln.strip()][:1]
    for cand in candidates:
        try:
            return json.loads(cand)
        except ValueError:
            continue
    return None


def _grader_dir_for(task_id: str, grader_dir: Path | None, grader_root: Path | None) -> Path:
    if grader_dir is not None:
        return grader_dir
    assert grader_root is not None
    return grader_root / task_id


def _run_arm_trial(
    arm: dict[str, Any],
    task_id: str,
    task_text: str,
    task_path: Path,
    trial: int,
    repo_root: Path,
    sha: str | None,
    grader: Path | None,
    grader_dir_arg: Path | None,
    verify_cmd: str,
    materialize_cmd: str | None,
    timeout: float | None,
) -> dict[str, Any]:
    started = _utc_now()
    t0 = time.perf_counter()
    record: dict[str, Any] = {
        "schema": RECORD_SCHEMA,
        "kit_version": KIT_VERSION,
        "arm": arm["name"],
        "strategy": arm["strategy"],
        "profile": arm["profile"],
        "task": task_id,
        "trial": trial,
        "started_utc": started,
        "ended_utc": None,
        "elapsed_sec": None,
        "commit": sha,
        "harness_present": False,
        "harness_sha256": None,
        "agent_exit": None,
        "timed_out": False,
        "grader": None,
        "success": False,
        "void": False,
        "void_reason": None,
        "usage": None,
        "verifier_usage": None,
        "final_message": None,
        "permission_denials": [],
        "final_message_truncated": False,
        "done_claim": "unknown",
        "done_claim_method": "heuristic-v1",
        "diff": None,
        "verdict_summary": None,
        "rework_rounds": None,
        "keep_base": False,
        "isolation": {
            "enabled": bool(arm["isolate"]),
            "env_passthrough": sorted(arm["env_passthrough"]) if arm["isolate"] else [],
            "env_keys": sorted(arm["env"]),
            "config_tree_at_start": {},
            "config_new_entries": {},
            "config_new_entries_truncated": False,
        },
    }
    cfg_base = Path(tempfile.mkdtemp(prefix="verifyrig_cfg_"))
    try:
        with trial_checkout(repo_root, sha, trial, materialize_cmd, task_id) as repo:
            if materialize_cmd and grader_dir_arg is not None:
                grader = check_grader_isolation(repo, grader_dir_arg, task_path)  # refusal: raises before any agent runs
            assert grader is not None
            if materialize_cmd:
                head = _run_git(repo, "rev-parse", "HEAD")
                record["commit"] = head.stdout.strip() if head.returncode == 0 and head.stdout.strip() else None
            roots: dict[str, Path] = {}
            env_map: dict[str, str] = {}
            if arm["isolate"]:
                roots, env_map = _create_config_roots(cfg_base)
                stray = _scan_config(roots)
                if stray:
                    record["void"] = True
                    record["void_reason"] = "config root not empty before setup: " + ", ".join(list(stray)[:5])
            env = _arm_env(arm, env_map, trial, record["commit"] or "")
            if not record["void"] and arm["setup_cmd"]:
                rc, _out, err, _to = _run_shell(arm["setup_cmd"], repo, env, timeout=SETUP_TIMEOUT_SEC)
                if rc != 0:
                    tail = err.strip().splitlines()
                    record["void"] = True
                    record["void_reason"] = f"setup_cmd exited {rc}" + (f": {tail[-1]}" if tail else "")
            baseline = _scan_config(roots) if roots else {}
            record["isolation"]["config_tree_at_start"] = baseline
            harness_present, harness_sha256 = _trial_harness_state(repo)
            record["harness_present"] = harness_present
            record["harness_sha256"] = harness_sha256
            tree_before = _diff_tree(repo)
            if not record["void"]:
                eff_timeout = arm["timeout_sec"] if arm["timeout_sec"] is not None else timeout
                try:
                    rc, out, _err, timed_out = _run_agent_cmd(
                        arm["agent_cmd"], task_text, task_path, repo, env, timeout=eff_timeout
                    )
                except ValueError as exc:
                    record["void"] = True
                    record["void_reason"] = str(exc)
                else:
                    record["agent_exit"] = rc
                    record["timed_out"] = timed_out
                    usage, message = parse_agent_output(out)
                    record["usage"] = usage
                    record["permission_denials"] = parse_permission_denials(out)
                    if message is not None:
                        text, cut = _bound_text(message, keep="head")
                    else:
                        text, cut = _bound_text(out.strip(), keep="tail")
                    record["final_message"] = text or None
                    record["final_message_truncated"] = cut
                    claim_source = message if message is not None else ("" if usage is not None else out)
                    record["done_claim"] = classify_done_claim(claim_source)
                    record["diff"] = _diff_stats(repo, tree_before, _diff_tree(repo))
                    v_summary, rework_rounds, verdict_keep_base = _collect_verdict_summary(repo, harness_sha256)
                    record["verdict_summary"] = v_summary
                    record["rework_rounds"] = rework_rounds
                    record["verifier_usage"] = _collect_verifier_usage(repo)
                    diff_files = record["diff"].get("files") if isinstance(record["diff"], dict) else None
                    msg_keep_base = bool(_KEEP_BASE_RE.search(message or "")) or bool(
                        _KEEP_BASE_RE.search(record["final_message"] or "")
                    )
                    record["keep_base"] = bool(diff_files == 0 and (verdict_keep_base or msg_keep_base))
            if not record["void"]:
                after = _scan_config(roots) if roots else {}
                new = {k: v for k, v in after.items() if baseline.get(k) != v}
                items = list(new.items())
                record["isolation"]["config_new_entries"] = dict(items[:NEW_ENTRY_LIMIT])
                record["isolation"]["config_new_entries_truncated"] = len(items) > NEW_ENTRY_LIMIT
                g_env = _clean_git_env()
                g_env["VERIFYRIG_TRIAL"] = str(trial)
                g_env["VERIFYRIG_COMMIT"] = record["commit"] or ""
                g_env["VERIFYRIG_TRIAL_WORKTREE"] = str(repo)
                g_env["VERIFYRIG_TASK_ID"] = task_id
                g_env["VERIFYRIG_ARM"] = str(arm["name"])
                g_rc, g_out, g_err, g_to = _run_shell(verify_cmd, grader, g_env, timeout=eff_timeout)
                tail = (g_err or g_out).strip().splitlines()
                record["grader"] = {
                    "exit": g_rc,
                    "timed_out": g_to,
                    "result": _parse_grader_result(g_out),
                    "note": (tail[-1][:200] if tail and g_rc != 0 else ""),
                }
                record["success"] = g_rc == 0 and not g_to
    finally:
        _rmtree(cfg_base)
    record["elapsed_sec"] = round(time.perf_counter() - t0, 3)
    record["ended_utc"] = _utc_now()
    return record


def run_arms(
    repo_root: Path,
    commit: str,
    arms: list[dict[str, Any]],
    tasks: list[Path],
    trials: int,
    verify_cmd: str,
    out_path: Path | None,
    grader_dir: Path | None = None,
    grader_root: Path | None = None,
    materialize_cmd: str | None = None,
    timeout: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """arms x tasks x trials; trial-major order so arms interleave. One JSONL record per trial is appended to out_path."""
    if trials < 1:
        raise ValueError(f"--trials must be >= 1 (got {trials})")
    if not verify_cmd.strip():
        raise ValueError("--verify-cmd must be non-empty")
    if not tasks:
        raise ValueError("--arms needs at least one --task")
    if (grader_dir is None) == (grader_root is None):
        raise ValueError("--arms needs exactly one of --grader-dir (all tasks) or --grader-root (<root>/<task id>)")
    if timeout is not None and timeout <= 0:
        raise ValueError("--timeout must be positive")
    if materialize_cmd is not None and "{dest}" not in materialize_cmd:
        raise ValueError("--materialize-cmd must contain {dest}")
    arms = validate_arms(arms)
    ids = [t.stem for t in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task file names (without extension) must be unique; they are the task ids")
    texts: dict[str, str] = {}
    for tid, tpath in zip(ids, tasks):
        try:
            texts[tid] = tpath.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot read --task {tpath}: {exc}") from exc
        if not texts[tid].strip():
            raise ValueError(f"--task {tpath} is empty")

    repo_root = repo_root.resolve()
    sha: str | None = None
    graders: dict[str, Path | None] = {}
    if materialize_cmd:
        for tid in ids:
            g = _grader_dir_for(tid, grader_dir, grader_root)
            if not g.is_dir():
                raise GraderLeakError(f"grader dir {g} is not a directory")
            graders[tid] = None  # checked against every materialized trial repo
    else:
        sha = resolve_commit_sha(repo_root, commit)
        for tid, tpath in zip(ids, tasks):
            graders[tid] = check_grader_isolation(repo_root, _grader_dir_for(tid, grader_dir, grader_root), tpath)

    dry_harness_present, dry_harness_sha = (False, None)
    if not materialize_cmd:
        dry_harness_present, dry_harness_sha = _trial_harness_state(repo_root)
    summary: dict[str, Any] = {
        "repo_root": repo_root.as_posix(),
        "commit": sha or "materialized",
        "kit_version": KIT_VERSION,
        "arms": [a["name"] for a in arms],
        "arm_strategies": {a["name"]: a["strategy"] for a in arms},
        "tasks": ids,
        "trials": trials,
        "planned_records": len(arms) * len(ids) * trials,
        "harness_present": dry_harness_present,
        "harness_sha256": dry_harness_sha,
        "dry_run": dry_run,
        "records": 0,
        "void": 0,
        "success": 0,
    }
    if dry_run:
        return summary
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    for trial in range(1, trials + 1):
        for tid, tpath in zip(ids, tasks):
            for arm in arms:
                rec = _run_arm_trial(
                    arm, tid, texts[tid], tpath, trial, repo_root, sha, graders[tid],
                    _grader_dir_for(tid, grader_dir, grader_root) if materialize_cmd else None,
                    verify_cmd, materialize_cmd, timeout,
                )  # fmt: skip
                if out_path is not None:
                    with out_path.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
                summary["records"] += 1
                summary["void"] += 1 if rec["void"] else 0
                summary["success"] += 1 if rec["success"] else 0
    return summary


def format_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# verifyrig Mode B Replay Report",
        f"- **Pinned Commit**: `{summary['commit'][:12]}`",
        f"- **Trials**: `{summary['trials']}` (`dry_run={summary['dry_run']}`)",
        f"- **Verify Command**: `{summary['verify_cmd']}`",
    ]
    if summary.get("agent_cmd"):
        lines.append(f"- **Agent Command**: `{summary['agent_cmd']}`")
    if summary.get("grader_isolated"):
        lines.append("- **Grader**: isolated outside the repository; the agent saw only the task text")
    if summary["dry_run"]:
        lines.append("- **Status**: Dry-run validated cleanly (no worktrees created).")
        return "\n".join(lines)

    lines.extend(
        [
            f"- **Pass Rate (pass@1)**: `{summary['pass_at_1']:.2%}` ({summary['passed_count']}/{summary['trials']})",
            f"- **Reliability (pass^k)**: `{summary['pass_all_k']:.2%}`",
            f"- **Mean Elapsed**: `{summary['mean_elapsed_sec']:.3f}s`",
            "",
            "| Trial # | Result | Agent Exit | Verify Exit | Elapsed (s) | Notes |",
            "|---:|---|---:|---:|---:|---|",
        ]
    )
    for r in summary["results"]:
        status = "PASS" if r["passed"] else "FAIL"
        a_rc = "-" if r["agent_rc"] is None else str(r["agent_rc"])
        v_rc = "-" if r["verify_rc"] is None else str(r["verify_rc"])
        lines.append(f"| {r['trial']} | {status} | {a_rc} | {v_rc} | {r['elapsed_sec']:.3f} | {r['note']} |")
    return "\n".join(lines)


MIN_PYTHON = (3, 12)


def _check_python_version(version_info: tuple[int, ...] | None = None) -> int | None:
    ver = sys.version_info if version_info is None else version_info
    if tuple(ver[:2]) < MIN_PYTHON:
        sys.stderr.write(
            f"run_replay: config error: Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required "
            f"(running {ver[0]}.{ver[1]})\n"
        )
        return 3
    return None


def main(argv: list[str] | None = None) -> int:
    ver_rc = _check_python_version()
    if ver_rc is not None:
        return ver_rc
    parser = argparse.ArgumentParser(description="verifyrig Mode B isolated git worktree replay runner")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Target git repository root")
    parser.add_argument("--manifest", type=Path, default=None, help="Optional JSON manifest for commit/trials/cmds")
    parser.add_argument("--commit", default=None, help="Pinned git commit SHA or ref (default: HEAD or manifest)")
    parser.add_argument("--trials", type=int, default=None, help="Number of isolated worktree trials")
    parser.add_argument("--verify-cmd", default=None, help="Deterministic mechanical scoring command")
    parser.add_argument("--agent-cmd", default=None, help="Optional agent command executed before verify-cmd")
    parser.add_argument("--grader-dir", type=Path, default=None, help="grader directory OUTSIDE the repo (verify-cmd runs there, after the agent)")
    parser.add_argument("--task", type=Path, action="append", default=None, help="task file; its text is the agent's only stdin (needs --grader-dir). Repeatable with --arms; the file stem is the task id")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional path to write JSON summary")
    parser.add_argument("--dry-run", action="store_true", help="Validate commit and print plan without running trials")
    parser.add_argument("--materialize-cmd", default=None, help="Build the trial repo with this command instead of a worktree; uses {dest} (not yet existing) and optional {task_id}")
    parser.add_argument("--arms", type=Path, default=None, help="Multi-arm mode: JSON list of {name, agent_cmd, env?, env_passthrough?, setup_cmd?, isolate?, timeout_sec?}")
    parser.add_argument("--out", type=Path, default=None, help="Multi-arm mode: append one JSON Lines record per trial to this file")
    parser.add_argument("--grader-root", type=Path, default=None, help="Multi-arm mode: per-task graders at <root>/<task id> (alternative to --grader-dir)")
    parser.add_argument("--timeout", type=float, default=None, help="Multi-arm mode: seconds allowed for the agent and for the grader (arm timeout_sec overrides)")
    args = parser.parse_args(argv)

    if args.arms is not None:
        if args.agent_cmd is not None or args.manifest is not None:
            parser.error("--arms is multi-arm mode: agent commands live in the arms file (no --agent-cmd/--manifest)")
        if not args.verify_cmd:
            parser.error("--verify-cmd is required with --arms")
        if args.out is None and not args.dry_run:
            parser.error("--out is required with --arms")
        try:
            summary = run_arms(
                repo_root=args.repo_root,
                commit=args.commit or "HEAD",
                arms=load_arms(args.arms),
                tasks=args.task or [],
                trials=args.trials if args.trials is not None else 1,
                verify_cmd=args.verify_cmd,
                out_path=args.out,
                grader_dir=args.grader_dir,
                grader_root=args.grader_root,
                materialize_cmd=args.materialize_cmd,
                timeout=args.timeout,
                dry_run=args.dry_run,
            )
        except (ValueError, RuntimeError) as exc:  # includes GraderLeakError: refused, fail closed
            sys.stderr.write(f"run_replay: refused: {exc}\n")
            return 3
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        if args.output_json is not None:
            args.output_json.parent.mkdir(parents=True, exist_ok=True)
            args.output_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return 1 if summary["void"] else 0
    if args.out is not None or args.grader_root is not None or args.timeout is not None:
        parser.error("--out/--grader-root/--timeout are multi-arm options and need --arms")
    if args.task is not None and len(args.task) > 1:
        parser.error("several --task values need --arms")

    manifest_data: dict[str, Any] = {}
    if args.manifest is not None:
        manifest_data = json.loads(args.manifest.read_text(encoding="utf-8"))
    grader_dir = args.grader_dir if args.grader_dir is not None else (
        Path(manifest_data["grader_dir"]) if manifest_data.get("grader_dir") else None
    )
    cli_task = args.task[0] if args.task else None
    task = cli_task if cli_task is not None else (Path(manifest_data["task"]) if manifest_data.get("task") else None)

    commit = args.commit or manifest_data.get("commit") or "HEAD"
    trials = args.trials if args.trials is not None else int(manifest_data.get("trials", 10))
    verify_cmd = args.verify_cmd or manifest_data.get("verify_cmd")
    agent_cmd = args.agent_cmd if args.agent_cmd is not None else manifest_data.get("agent_cmd")

    if not verify_cmd:
        parser.error("--verify-cmd is required (directly or via --manifest)")

    try:
        summary = run_replay(
            repo_root=args.repo_root,
            commit=commit,
            trials=trials,
            verify_cmd=verify_cmd,
            agent_cmd=agent_cmd,
            dry_run=args.dry_run,
            grader_dir=grader_dir,
            task=task,
            materialize_cmd=args.materialize_cmd,
        )
    except (ValueError, RuntimeError) as exc:  # includes GraderLeakError: refused, fail closed
        sys.stderr.write(f"run_replay: refused: {exc}\n")
        return 3
    print(format_markdown(summary))
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if summary["dry_run"]:
        return 0
    return 0 if summary["passed_count"] == summary["trials"] else 1


if __name__ == "__main__":
    sys.exit(main())
