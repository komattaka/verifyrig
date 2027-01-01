#!/usr/bin/env python3
"""
Harness-agnostic project initializer for verifyrig (Python stdlib only).

Installs the generic `.verifyrig/` layer non-destructively, auto-detects the
target repository's tech stack, candidate Layer 1 verification commands, shared
hub files, and existing governance files, and writes `.verifyrig/onboarding-brief.md`
containing a tailored copy-paste prompt usable in any AI coding agent (Antigravity,
Claude Code, Codex, Grok Build, etc.) without locking into any vendor CLI.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

KIT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = KIT_ROOT / "templates"
if str(TEMPLATES_DIR) not in sys.path:
    sys.path.insert(0, str(TEMPLATES_DIR))

from install_into_repo import HOOKS_HINT, install_into_repo, resolve_profile  # noqa: E402

SKIP_DIRS = {
    ".git",
    ".verifyrig",
    "node_modules",
    ".next",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
}

HUB_FILE_CANDIDATES = (
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "tsconfig.json",
    "go.mod",
    "Cargo.toml",
    "prisma/schema.prisma",
    "openapi.yaml",
    "openapi.yml",
    "openapi.json",
    "frontend/package.json",
    "frontend/tsconfig.json",
)

IGNORED_DEFAULT_NPM_TEST = 'echo "Error: no test specified" && exit 1'


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _has_test_files(root: Path, pattern: str) -> bool:
    for match in root.rglob(pattern):
        if not any(part in SKIP_DIRS for part in match.parts):
            return True
    return False


_PYTEST_IMPORT_RE = re.compile(r"^\s*(?:import pytest\b|from pytest\b)", re.MULTILINE)
_TOP_LEVEL_TEST_FN_RE = re.compile(r"^(?:async\s+)?def test_\w*\(", re.MULTILINE)
_TESTCASE_SUBCLASS_RE = re.compile(r"^class\s+\w+\([^)]*TestCase[^)]*\)", re.MULTILINE)


def _detect_pytest(target_repo: Path, manifest_text: str) -> bool:
    """True when the repository shows pytest signals; otherwise callers fall back to unittest."""
    if "pytest" in manifest_text:  # pyproject (incl. [tool.pytest*], dependency groups), requirements*.txt, setup.py
        return True
    if (target_repo / "pytest.ini").is_file():
        return True
    for rel in ("conftest.py", "tests/conftest.py", "test/conftest.py"):
        if (target_repo / rel).is_file():
            return True
    for rel, sections in (("tox.ini", ("[pytest]",)), ("setup.cfg", ("[tool:pytest]", "[pytest]"))):
        text = _read_text_safe(target_repo / rel).lower()
        if any(sec in text for sec in sections):
            return True
    for pattern in ("test_*.py", "*_test.py"):
        for match in target_repo.rglob(pattern):
            if any(part in SKIP_DIRS for part in match.relative_to(target_repo).parts):
                continue
            text = _read_text_safe(match)
            if _PYTEST_IMPORT_RE.search(text):
                return True
            if _TOP_LEVEL_TEST_FN_RE.search(text) and not _TESTCASE_SUBCLASS_RE.search(text):
                return True
    return False


def _detect_python(target_repo: Path, notes: list[str]) -> tuple[bool, list[list[str]], str]:
    py_manifests = [
        p
        for p in (
            target_repo / "pyproject.toml",
            target_repo / "requirements.txt",
            target_repo / "requirements-dev.txt",
            target_repo / "setup.py",
        )
        if p.is_file()
    ]
    req_files = sorted(p for p in target_repo.glob("requirements*.txt") if p.is_file())
    manifest_paths = list(dict.fromkeys([*py_manifests, *req_files]))
    has_py = bool(py_manifests) or _has_test_files(target_repo, "test_*.py")
    if not has_py:
        return False, [], ""

    combined = "\n".join(_read_text_safe(p).lower() for p in manifest_paths)
    cmds: list[list[str]] = []
    # Portable token: the gate remaps a leading `python`/`python3` to the
    # interpreter running the gate (sys.executable), so gates.json works on any OS.
    if _detect_pytest(target_repo, combined):
        cmds.append(["python", "-m", "pytest", "-q"])
        if importlib.util.find_spec("pytest") is None:
            notes.append(
                "pytest was chosen but the interpreter running init cannot import it; install the project's "
                "test dependencies (prefer `uv sync` or `uv pip install`) into the interpreter that runs the gate "
                "(`python3 .verifyrig/scripts/vr.py gate --full`; Windows: `py -3 ...`)."
            )
    elif _has_test_files(target_repo, "test_*.py"):
        if (target_repo / "tests").is_dir() and _has_test_files(target_repo / "tests", "test_*.py"):
            cmds.append(["python", "-m", "unittest", "discover", "-s", "tests", "-v"])
        elif (target_repo / "test").is_dir() and _has_test_files(target_repo / "test", "test_*.py"):
            cmds.append(["python", "-m", "unittest", "discover", "-s", "test", "-v"])
        else:
            cmds.append(["python", "-m", "unittest", "discover", "-v"])

    if "ruff" in combined:
        cmds.append(["ruff", "check", "."])
    if "mypy" in combined:
        cmds.append(["mypy", "."])
    if not cmds:
        notes.append("Python files/manifests detected; confirm exact pytest or unittest command with user.")
    return True, cmds, combined


def _detect_node_pm(pkg_dir: Path, repo_root: Path) -> str:
    for d in (pkg_dir, repo_root):
        if (d / "pnpm-lock.yaml").is_file():
            return "pnpm"
        if (d / "yarn.lock").is_file():
            return "yarn"
    return "npm"


def _infer_js_runner(script_val: str) -> str | None:
    low = script_val.lower()
    if re.search(r"\bvitest\b", low):
        return "vitest"
    if re.search(r"\bjest\b", low):
        return "jest"
    if re.search(r"\bplaywright\s+test\b", low):
        return "playwright"
    if re.search(r"\bnode\b[^\n]*\s--test(?:\s|$)", low):
        return "node-test"
    return None


def _detect_node_package(
    pkg_path: Path,
    prefix_dir: str | None,
    notes: list[str],
    repo_root: Path | None = None,
    recommended_runners: list[dict[str, Any]] | None = None,
) -> tuple[list[list[str]], str]:
    raw = _read_text_safe(pkg_path)
    if not raw.strip():
        return [], ""
    try:
        pkg = json.loads(raw)
    except json.JSONDecodeError:
        notes.append(f"Skipped malformed JSON in {pkg_path.name}; inspect manually.")
        return [], raw.lower()

    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    cmds: list[list[str]] = []
    pm = _detect_node_pm(pkg_path.parent, repo_root or pkg_path.parent)

    def wrap(cmd: list[str]) -> list[str]:
        if not prefix_dir:
            return cmd
        if cmd[0] == "npm":
            return ["npm", "--prefix", prefix_dir, *cmd[1:]]
        if cmd[0] == "pnpm":
            return ["pnpm", "--dir", prefix_dir, *cmd[1:]]
        if cmd[0] == "yarn":
            return ["yarn", "--cwd", prefix_dir, *cmd[1:]]
        return cmd

    test_script = str(scripts.get("test", "")).strip()
    if test_script and test_script != IGNORED_DEFAULT_NPM_TEST:
        test_cmd = wrap([pm, "test"])
        cmds.append(test_cmd)
        inferred = _infer_js_runner(test_script)
        if inferred and recommended_runners is not None:
            recommended_runners.append({"command": test_cmd, "kind": "test", "runner": inferred})

    for script_name in ("typecheck", "lint", "build"):
        val = str(scripts.get(script_name, "")).strip()
        if not val:
            continue
        if script_name == "lint" and "next lint" in val:
            has_eslint = any(
                (pkg_path.parent / name).exists()
                for name in (".eslintrc", ".eslintrc.json", ".eslintrc.js", "eslint.config.js", "eslint.config.mjs")
            )
            if not has_eslint:
                notes.append(
                    f"Ignored `npm run lint` in {pkg_path.name} (`next lint` without ESLint config can prompt interactively)."
                )
                continue
        cmds.append(wrap(["npm", "run", script_name]))

    if (pkg_path.parent / "tsconfig.json").is_file() and "typecheck" not in scripts:
        tsconfig_cmd = ["npx", "tsc", "--noEmit"] if not prefix_dir else ["npx", "--prefix", prefix_dir, "tsc", "--noEmit"]
        cmds.append(tsconfig_cmd)

    return cmds, raw.lower()


DOMAIN_SIGNAL_LABELS: dict[str, str] = {
    "ui_e2e": "UI / E2E (browser test tooling)",
    "frontend_ui": "Frontend UI",
    "eval_benchmark": "Eval / benchmark",
    "api_schema": "API / schema contracts",
}
DOMAIN_SCAN_MAX_DEPTH = 4
DOMAIN_SCAN_MAX_ENTRIES = 4000
DOMAIN_EVIDENCE_LIMIT = 4
# Extra noise directories skipped only by the domain-signal walk (SKIP_DIRS applies as well; dot-dirs are pruned).
DOMAIN_SCAN_SKIP_DIRS = {"vendor", "coverage", "out", "site-packages", "bower_components"}
_E2E_CONFIG_RE = re.compile(r"^(?:playwright|cypress|wdio)\.conf(?:ig)?\.(?:[cm]?[jt]s)$|^cypress\.json$", re.IGNORECASE)
_E2E_DIR_NAMES = {"e2e", "cypress"}
_EVAL_DIR_NAMES = {"eval", "evals", "evaluation", "evaluations", "benchmark", "benchmarks", "bench"}
_API_SCHEMA_FILE_RE = re.compile(
    r"^(?:openapi|swagger)\.(?:ya?ml|json)$|\.(?:graphql|gql)$|\.schema\.json$", re.IGNORECASE
)
_UI_FILE_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte")
_E2E_PACKAGES = ("@playwright/test", "playwright", "cypress", "puppeteer", "webdriverio")
_UI_PACKAGES = ("react", "react-dom", "vue", "svelte", "next", "nuxt", "@angular/core", "solid-js", "preact")
_E2E_SCRIPT_RE = re.compile(r"\b(?:playwright test|cypress run|wdio|puppeteer)\b", re.IGNORECASE)
_PY_E2E_PACKAGES = ("playwright", "selenium")


def _add_evidence(signals: dict[str, list[str]], key: str, evidence: str) -> None:
    items = signals[key]
    if evidence not in items and len(items) < DOMAIN_EVIDENCE_LIMIT:
        items.append(evidence)


def _scan_package_domain_signals(target_repo: Path, signals: dict[str, list[str]]) -> None:
    for rel in ("package.json", "frontend/package.json"):
        pkg_path = target_repo / rel
        if not pkg_path.is_file():
            continue
        try:
            pkg = json.loads(_read_text_safe(pkg_path))
        except json.JSONDecodeError:
            continue
        if not isinstance(pkg, dict):
            continue
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        for name, value in scripts.items():
            if "e2e" in str(name).lower() or _E2E_SCRIPT_RE.search(str(value)):
                _add_evidence(signals, "ui_e2e", f"{rel} script {name}")
        deps: dict[str, Any] = {}
        for section in ("dependencies", "devDependencies"):
            if isinstance(pkg.get(section), dict):
                deps.update(pkg[section])
        for dep in _E2E_PACKAGES:
            if dep in deps:
                _add_evidence(signals, "ui_e2e", f"{rel} dependency {dep}")
        for dep in _UI_PACKAGES:
            if dep in deps:
                _add_evidence(signals, "frontend_ui", f"{rel} dependency {dep}")


def _scan_python_domain_signals(target_repo: Path, signals: dict[str, list[str]]) -> None:
    manifests = [target_repo / "pyproject.toml", *sorted(target_repo.glob("requirements*.txt"))]
    for path in manifests:
        if not path.is_file():
            continue
        text = _read_text_safe(path).lower()
        for dep in _PY_E2E_PACKAGES:
            if re.search(rf"(?<!\w){re.escape(dep)}(?!\w)", text):
                _add_evidence(signals, "ui_e2e", f"{path.name} mentions {dep}")


def _detect_domain_signals(target_repo: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Fact-based domain-verification signals (no guessing); returns (signals, incomplete_reasons).

    Bounded: depth <= DOMAIN_SCAN_MAX_DEPTH, at most DOMAIN_SCAN_MAX_ENTRIES visited entries, dot-directories
    and dependency/build directories pruned, sorted traversal so the result is deterministic. Each signal lists
    at most DOMAIN_EVIDENCE_LIMIT evidence strings (repository-relative paths or manifest keys). The entry limit
    is enforced per entry. ``incomplete_reasons`` is empty only when the scan really covered everything: it names
    the entry limit (an entry was left unvisited; ending exactly at the limit is complete) and the depth bound (a
    non-skipped directory below it was not entered), unreadable directories (listing failed), and symlinked
    directories (never followed). Pruning dot-directories and skip-listed dependency/build directories is not
    incompleteness. Missing evidence is never reported as a negative finding."""
    signals: dict[str, list[str]] = {key: [] for key in DOMAIN_SIGNAL_LABELS}
    visited = 0
    truncated = False
    depth_pruned = False
    unreadable: list[str] = []
    symlinked: list[str] = []
    skip = SKIP_DIRS | DOMAIN_SCAN_SKIP_DIRS

    def _on_walk_error(err: OSError) -> None:
        unreadable.append(str(err.filename) if err.filename is not None else "?")

    for dirpath, dirnames, filenames in os.walk(target_repo, onerror=_on_walk_error):
        rel_dir = Path(dirpath).relative_to(target_repo)
        depth = len(rel_dir.parts)
        kept = []
        for d in sorted(d for d in dirnames if d not in skip and not d.startswith(".")):
            if os.path.islink(os.path.join(dirpath, d)):  # os.walk never follows it: its contents are unseen
                rel_link = (rel_dir / d).as_posix()
                symlinked.append(rel_link)
                # the entry's own name is still an observed fact, even though its contents are not
                if d.lower() in _E2E_DIR_NAMES:
                    _add_evidence(signals, "ui_e2e", f"{rel_link}/ (symlink)")
                elif d.lower() in _EVAL_DIR_NAMES:
                    _add_evidence(signals, "eval_benchmark", f"{rel_link}/ (symlink)")
            else:
                kept.append(d)
        dirnames[:] = kept
        if depth >= DOMAIN_SCAN_MAX_DEPTH:
            if dirnames:  # only non-skipped directories are left here, so something real was not entered
                depth_pruned = True
            dirnames[:] = []
        for name in dirnames:
            if visited >= DOMAIN_SCAN_MAX_ENTRIES:  # an entry remains unvisited: the scan is incomplete
                truncated = True
                break
            visited += 1
            rel = (rel_dir / name).as_posix()
            if name.lower() in _E2E_DIR_NAMES:
                _add_evidence(signals, "ui_e2e", f"{rel}/")
            elif name.lower() in _EVAL_DIR_NAMES:
                _add_evidence(signals, "eval_benchmark", f"{rel}/")
        if truncated:
            break
        for name in sorted(filenames):
            if visited >= DOMAIN_SCAN_MAX_ENTRIES:
                truncated = True
                break
            visited += 1
            rel = (rel_dir / name).as_posix()
            if _E2E_CONFIG_RE.search(name):
                _add_evidence(signals, "ui_e2e", rel)
            if _API_SCHEMA_FILE_RE.search(name):
                _add_evidence(signals, "api_schema", rel)
            if name.lower().endswith(_UI_FILE_SUFFIXES):
                _add_evidence(signals, "frontend_ui", rel)
        if truncated:
            break
    _scan_package_domain_signals(target_repo, signals)
    _scan_python_domain_signals(target_repo, signals)
    reasons: list[str] = []
    if truncated:
        reasons.append(f"Domain-signal scan stopped after {DOMAIN_SCAN_MAX_ENTRIES} entries; the signals below may be incomplete.")
    if depth_pruned:
        reasons.append(
            f"Domain-signal scan did not descend below depth {DOMAIN_SCAN_MAX_DEPTH}; the signals below may be incomplete."
        )
    if unreadable:
        reasons.append(
            f"Domain-signal scan could not read {len(unreadable)} director(y/ies); the signals below may be incomplete."
        )
    if symlinked:
        reasons.append(
            f"Domain-signal scan did not follow {len(symlinked)} symlinked director(y/ies) "
            f"(e.g. {symlinked[0]}); the signals below may be incomplete."
        )
    return signals, reasons


VALID_TIERS = ("full", "light")
VALID_POSTURES = ("auto", "minimal", "balanced", "strict")


def _collect_top_level_dirs(target_repo: Path) -> list[str]:
    dirs: list[str] = []
    for entry in sorted(target_repo.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_dir() and not entry.name.startswith(".") and entry.name not in SKIP_DIRS:
            dirs.append(entry.name)
    return dirs[:12]


def _extract_readme_signals(target_repo: Path) -> tuple[str, list[str], str]:
    readme_path = next(
        (p for name in ("README.md", "readme.md", "README.txt") if (p := target_repo / name).is_file()),
        None,
    )
    if not readme_path:
        return "", [], ""

    raw_lines = _read_text_safe(readme_path)[:4000].splitlines()
    headings: list[str] = []
    prose_parts: list[str] = []
    title = ""
    in_code_block = False

    for line in raw_lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block or not stripped or stripped.startswith(("<!--", "---", "===")):
            continue
        if stripped.startswith("#"):
            if prose_parts:
                break
            heading_text = stripped.lstrip("#").strip()
            if heading_text:
                if not title and stripped.startswith("# "):
                    title = heading_text
                if len(headings) < 6:
                    headings.append(heading_text)
            continue
        if stripped.startswith(("[![", "![")) or re.fullmatch(r"<[^>]+>", stripped):
            continue
        prose_parts.append(stripped)
        if len(" ".join(prose_parts)) >= 260:
            break

    if not title and headings:
        title = headings[0]
    excerpt = " ".join(prose_parts)
    if len(excerpt) > 260:
        excerpt = excerpt[:257].rstrip() + "..."
    return title, headings, excerpt


def _extract_profile_replay_execution(kit_root: Path, profile: str) -> dict[str, str]:
    profile_path = kit_root / "profiles" / f"{profile}.yaml"
    if not profile_path.is_file():
        return {}
    lines = _read_text_safe(profile_path).splitlines()
    in_block = False
    replay: dict[str, str] = {}
    for line in lines:
        if re.match(r"^replay_execution:\s*$", line):
            in_block = True
            continue
        if in_block:
            if line and not line[0].isspace():
                break
            m = re.match(r"^\s+([A-Za-z0-9_]+):\s*(.+?)\s*$", line)
            if m:
                key, val = m.group(1), m.group(2)
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    quote = val[0]
                    val = val[1:-1]
                    if quote == '"':
                        val = val.replace('\\"', '"')
                replay[key] = val
    return replay


def detect_git_remote(target_repo: Path) -> bool | None:
    """True when the repository has a git remote, False when it has none, None when unknown."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        top = subprocess.run(
            ["git", "-C", str(target_repo), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, env=env, check=False,
        )
        if top.returncode != 0 or not top.stdout.strip() or not os.path.samefile(top.stdout.strip(), target_repo):
            return None  # not the root of a git repository
        proc = subprocess.run(
            ["git", "-C", str(target_repo), "remote"], capture_output=True, text=True, env=env, check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def starter_gates(
    detected: dict[str, Any],
    posture_cfg: dict[str, Any] | None = None,
    risk_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Starter `.verifyrig/gates.json`. A repo with no remote has no base ref to diff
    against, so verdicts bind to the staged scope at commit time (never a guessed base)."""
    gates: dict[str, Any] = {"quality_gate_commands": detected["candidate_commands"]}
    verdict_sec: dict[str, Any] = {}
    if detected.get("git_remote") is False:
        verdict_sec["enforce_at"] = "commit"
    if posture_cfg is not None:
        gates["posture"] = posture_cfg
        preset = str(posture_cfg.get("preset", "balanced"))
        verdict_sec["severity_policy"] = "strict" if preset == "strict" else "balanced"
        if preset in ("balanced", "strict") and risk_paths:
            verdict_sec["high_risk_paths"] = list(risk_paths[:5])
    if verdict_sec:
        gates["verdict"] = verdict_sec
    return gates


NO_REMOTE_NOTE = (
    "No git remote: there is no base ref, so the starter gates.json sets verdict.enforce_at to "
    "\"commit\": vr commands then default to the staged scope (stage the change and verify it "
    "before committing). After adding a remote, switch back to "
    "\"push\" or set verdict.base."
)


def detect_repository_profile(target_repo: Path) -> dict[str, Any]:
    """Inspect a repository read-only to gather factual stacks, structure, hub files, and Layer 1 checks."""
    target_repo = target_repo.resolve()
    if not target_repo.is_dir():
        raise FileNotFoundError(f"Target repository does not exist: {target_repo}")

    stacks: list[str] = []
    candidate_commands: list[list[str]] = []
    recommended_runners: list[dict[str, Any]] = []
    notes: list[str] = []

    has_py, py_cmds, _ = _detect_python(target_repo, notes)
    if has_py:
        stacks.append("Python")
        candidate_commands.extend(py_cmds)

    for rel_pkg, prefix in (("package.json", None), ("frontend/package.json", "frontend")):
        pkg_path = target_repo / rel_pkg
        if pkg_path.is_file():
            node_label = "TypeScript / Node.js" if (pkg_path.parent / "tsconfig.json").is_file() else "Node.js / JavaScript"
            if node_label not in stacks:
                stacks.append(node_label)
            node_cmds, _ = _detect_node_package(
                pkg_path,
                prefix,
                notes,
                repo_root=target_repo,
                recommended_runners=recommended_runners,
            )
            candidate_commands.extend(node_cmds)

    if (target_repo / "go.mod").is_file():
        stacks.append("Go")
        candidate_commands.append(["go", "test", "./..."])

    if (target_repo / "Cargo.toml").is_file():
        stacks.append("Rust")
        candidate_commands.append(["cargo", "test"])

    if (target_repo / "pom.xml").is_file():
        stacks.append("Java (Maven)")
        candidate_commands.append(["mvn", "test"])
    elif (target_repo / "build.gradle").is_file() or (target_repo / "build.gradle.kts").is_file():
        stacks.append("Java / Kotlin (Gradle)")
        candidate_commands.append(["./gradlew", "test"])

    ci_dir = target_repo / ".github" / "workflows"
    ci_workflows = sorted(p.relative_to(target_repo).as_posix() for p in ci_dir.glob("*.y*ml")) if ci_dir.is_dir() else []

    hub_files = [rel for rel in HUB_FILE_CANDIDATES if (target_repo / rel).exists()]
    hub_files.extend(ci_workflows)

    existing_governance = [
        rel
        for rel in (
            "AGENTS.md",
            "CLAUDE.md",
            ".cursorrules",
            "docs/decisions/decision-ledger.md",
            ".verifyrig/gates.json",
        )
        if (target_repo / rel).exists()
    ]

    git_remote = detect_git_remote(target_repo)
    if git_remote is False:
        notes.append(NO_REMOTE_NOTE)
        hook_file = target_repo / ".git" / "hooks" / "pre-commit"
        has_shim = False
        try:
            has_shim = hook_file.is_file() and b"verifyrig git hook shim" in hook_file.read_bytes()[:400]
        except OSError:
            has_shim = False
        if not has_shim:
            notes.append(
                "enforce_at is \"commit\" and the opt-in verifyrig pre-commit hook is not installed; "
                "run `vr hooks install` (or remember to `git add` before `vr gate --fast`)."
            )

    domain_signals, domain_scan_incomplete = _detect_domain_signals(target_repo)
    notes.extend(domain_scan_incomplete)
    domain_scan_truncated = bool(domain_scan_incomplete)  # True: the scan did not cover everything

    top_level_dirs = _collect_top_level_dirs(target_repo)
    readme_title, readme_headings, readme_excerpt = _extract_readme_signals(target_repo)

    return {
        "repo_name": target_repo.name,
        "stacks": stacks or ["Unknown / Polyglot (inspect manually)"],
        "top_level_dirs": top_level_dirs,
        "readme_title": readme_title,
        "readme_headings": readme_headings,
        "readme_excerpt": readme_excerpt,
        "candidate_commands": candidate_commands,
        "recommended_runners": recommended_runners,
        "hub_files": hub_files,
        "ci_workflows": ci_workflows,
        "existing_governance": existing_governance,
        "notes": notes,
        "git_remote": git_remote,
        "domain_signals": domain_signals,
        "domain_scan_truncated": domain_scan_truncated,
    }


DOMAIN_CHECK_PROPOSALS: dict[str, str] = {
    "ui_e2e": "a headless E2E of ONE main user flow that also asserts zero console errors and zero failed HTTP requests",
    "frontend_ui": "a headless E2E of ONE main user flow that also asserts zero console errors and zero failed HTTP requests",
    "eval_benchmark": "a baseline regression (current metric vs the recorded baseline, with a tolerance) plus a runtime budget gate",
    "api_schema": "schema compatibility (no breaking change vs the previous schema) or an invariant test over the contract",
}

GATES_TIER_EXAMPLE = {
    "quality_gate_commands": [
        {"command": ["python", "-m", "ruff", "check", "{changed}"], "tier": "fast", "changed_glob": ["*.py"]},
        {"command": ["python", "-m", "pytest", "-q"], "tier": "full"},
        {"command": ["node", "scripts/e2e-main-flow.mjs"], "tier": "full", "kind": "e2e"},
        {"command": ["python", "scripts/baseline_regression.py"], "tier": "full", "kind": "quality_gate"},
    ]
}


def _render_domain_signals(detected: dict[str, Any]) -> str:
    signals = detected.get("domain_signals") or {}
    lines: list[str] = []
    seen_proposals: set[str] = set()
    for key, label in DOMAIN_SIGNAL_LABELS.items():
        evidence = signals.get(key) or []
        if not evidence:
            continue
        lines.append(f"- **{label}** (observed): " + ", ".join(f"`{item}`" for item in evidence))
        proposal = DOMAIN_CHECK_PROPOSALS[key]
        if proposal not in seen_proposals:
            seen_proposals.add(proposal)
            lines.append(f"  - Candidate missing check to propose in Q3 (a proposal, not a finding): {proposal}.")
    truncated = bool(detected.get("domain_scan_truncated"))
    if not lines and truncated:
        return (
            "- *(The domain-signal scan was incomplete (see Notes for the reason: entry or depth limit, unreadable or "
            "symlinked directories) and found no signals in the part it read. "
            "The absence of signals is UNKNOWN, not a negative finding: confirm by hand whether this repository has "
            "browser-test tooling, an eval/benchmark directory or API/schema contract files before proposing or "
            "skipping a domain check.)*"
        )
    if not lines:
        return (
            "- *(No domain-verification signals detected: no browser-test tooling, eval/benchmark directory, "
            "or API/schema contract file.)* For a brand-new repository, skip the domain check on day 1 and "
            "record only the growth trigger (\"add it at the first major feature\")."
        )
    if truncated:
        lines.append("- *(The scan was incomplete (see Notes for the reason); signals may be incomplete.)*")
    return "\n".join(lines)


def _render_tier_config_section() -> str:
    entries = ",\n".join("    " + json.dumps(entry) for entry in GATES_TIER_EXAMPLE["quality_gate_commands"])
    example = '{\n  "quality_gate_commands": [\n' + entries + "\n  ]\n}"
    return f"""## 4. Two-Tier Layer 1 Config Examples (`tier`, `changed_glob`, `kind`)
Illustrative only: replace the commands with this repository's real ones. Nothing here is written for you.

```json
{example}
```

- `tier: "fast"` runs on every commit over the staged scope (`vr gate --fast`); an entry with `changed_glob` runs only when a staged path matches, and `{{changed}}` expands to the matching paths. Keep fast entries to seconds.
- `tier: "full"` (the default for a plain entry) runs once on the final patch in `vr gate --full`, which runs every entry; put heavy checks here.
- `kind` is an optional label: `test`, `e2e`, `quality_gate` or `check` (anything else is a FAIL). It does NOT switch the zero-test guard off: a recognised runner (`pytest`, `python -m unittest`) that executes 0 tests always fails, whatever `kind` says; only `allow_zero_tests` opts out. For a custom command (for example a headless browser script) `kind` just says what it is and the zero-test guard is not applied to it: a shell wrapper that runs pytest inside can pass with 0 tests, so put a pytest or unittest check directly in the argv (for example `["python", "-m", "pytest", "tests/e2e"]`).
- Day 1 must not force heavy checks that would run with nothing to test: add a domain check only after the user approves ONE minimal check (or skips it).
"""


def _render_run_section() -> str:
    return """## 5. Run the Gates
```text
python3 .verifyrig/scripts/vr.py gate --fast    # staged changes: secret/bypass/test-weakening scans + fast entries
python3 .verifyrig/scripts/vr.py gate --full    # clean tree: static scans + every entry; writes .verifyrig/run/<patch-id>/layer1.json
```
(Windows: `py -3 .verifyrig\\scripts\\vr.py gate --fast` / `--full`.) With no scope flag, `.verifyrig/gates.json` decides the scope; add `--base <ref>` or `--staged` when it cannot be resolved (exit 3). Exit codes: 0 PASS, 1 FAIL, 2 INCONCLUSIVE, 3 configuration error. On exit 2 for a dirty tree, stage the missing files (staged scope) or commit with the user's approval or stash (range scope); never commit on your own.
"""


def render_onboarding_brief(
    target_repo: Path,
    profile: str,
    detected: dict[str, Any],
    install_plan: dict[str, list[str]],
    tier: str = "full",
    replay_execution: dict[str, str] | None = None,
    local: bool = False,
    posture_cfg: dict[str, Any] | None = None,
    posture_reasons: list[str] | None = None,
) -> str:
    """Render `.verifyrig/onboarding-brief.md` with factual pre-scan signals and AI-driven onboarding."""
    cmds_md = (
        "\n".join(f"- `{' '.join(cmd)}`" for cmd in detected["candidate_commands"])
        or "- *(None auto-detected — confirm exact test/build commands during interview)*"
    )
    dirs_md = ", ".join(f"`{d}/`" for d in detected.get("top_level_dirs", [])) or "*(None at root)*"
    headings_md = ", ".join(f"`{h}`" for h in detected.get("readme_headings", [])) or "*(None)*"
    readme_title = detected.get("readme_title") or "*(No README title detected)*"
    readme_excerpt = detected.get("readme_excerpt") or "*(No README summary detected — inspect source modules directly)*"
    hubs_md = "\n".join(f"- `{h}`" for h in detected["hub_files"]) or "- *(None auto-detected)*"
    gov_md = "\n".join(f"- `{g}`" for g in detected["existing_governance"]) or "- *(None yet — create `AGENTS.md` and seed `D-001`)*"
    notes_md = "\n".join(f"- {n}" for n in detected["notes"]) if detected["notes"] else "- None"
    gates_json_preview = json.dumps(
        starter_gates(
            detected,
            posture_cfg=posture_cfg,
            risk_paths=(posture_cfg or {}).get("baseline", {}).get("risk_paths"),
        ),
        indent=2,
    )
    domain_md = _render_domain_signals(detected)
    tier_config_md = _render_tier_config_section()
    run_md = _render_run_section()

    replay = replay_execution or {}
    replay_mode = replay.get("mode", "tool_agnostic_worktree_loop")
    replay_isolation = replay.get("isolation", "Separate git worktree + fresh context per trial")
    replay_cmd = replay.get("recommended_command", "See replay_execution in .verifyrig/profile.yaml")
    replay_fallback = replay.get("fallback", "Open fresh agent sessions per pinned worktree and log in .verifyrig/eval-benchmark.md")

    if tier == "light":
        section_2_md = f"""## 2. Adoption Tier: `light` (Quick-Start Escape Hatch)
- **Active Now**: Thin root `AGENTS.md` (`<= 90` lines), `D-001` hard invariants in `docs/decisions/decision-ledger.md`, and deterministic Layer 1 checks in `.verifyrig/gates.json`.
- **Low-Friction Independent Audit (Recommended at Milestones)**: Run a one-command fresh-context spot review without formal `layer1.json` or Mode B overhead:
  - Prepare brief: `python3 .verifyrig/scripts/vr.py review --prepare --spot --lens security --lens state-integrity`
  - Or headless runner: `python3 .verifyrig/scripts/vr.py review --runner --spot --lens security --lens state-integrity --author-tool <tool> --author-model <model> --author-tier standard`
- **Deferred Until Needed**: Mandatory push-time formal verdicts and `trace-eval` Mode B (`N = 10–15` trials).
- **Selected Harness Replay Hint (when ready to graduate, from `{profile}` profile)**:
  - Isolation: {replay_isolation}
  - Command pattern (`{replay_mode}`): `{replay_cmd}`
  - Fallback: {replay_fallback}
- **AI Action During Onboarding**: Inspect this repo factually, propose candidate `D-001` invariants + starter Layer 1 checks, and initialize `.verifyrig/eval-benchmark.md` from `.verifyrig/templates/eval-benchmark.template.md` with `Status: Deferred (Light Tier)` and clear graduation triggers."""
        prompt_tail = (
            "Confirm Light Mode (or switch to Full Mode if requested), propose top domain failure modes and initial rules "
            "from this codebase, design a fast/full Layer 1 split with at most one approved minimal domain check (or an explicit skip), "
            "then configure root `AGENTS.md` (<= 90 lines), `docs/decisions/decision-ledger.md`, "
            "`.verifyrig/gates.json`, and a Deferred `.verifyrig/eval-benchmark.md` without overwriting my existing work, "
            "and verify with `python3 .verifyrig/scripts/vr.py gate --fast` and `python3 .verifyrig/scripts/vr.py gate --full` "
            "(Windows: `py -3 .verifyrig\\scripts\\vr.py ...`)."
        )
    else:
        section_2_md = f"""## 2. AI-Proposed Offline Replay Benchmark (`trace-eval` Mode B, N = 10–15 Trials)
- **Why AI-Proposed**: Product risks vary across domains (legal tech, fintech, HR tech, physical AI, security, web, ML/DSP, etc.). Do NOT force a fixed industry checklist — inspect the factual signals above plus core source modules, then **proactively propose 2–3 mechanically scorable `N = 10–15` scenarios** tailored to this repository's highest-cost failure modes.
- **Selected Harness Execution (`{profile}` via `.verifyrig/profile.yaml`)**:
  - Mode: `{replay_mode}`
  - Isolation: {replay_isolation}
  - Command pattern: `{replay_cmd}`
  - Fallback: {replay_fallback}
- **Output Artifact**: Save the user-approved benchmark plan to `.verifyrig/eval-benchmark.md` using `.verifyrig/templates/eval-benchmark.template.md` (agent-visible tasks only; scoring commands and thresholds go to a grader directory OUTSIDE the repository, passed as `--grader-dir`)."""
        prompt_tail = (
            "Interview me briefly (4 questions: Light vs Full tier, your AI-drafted domain failure modes and initial rules, "
            "a fast/full Layer 1 split with at most one approved minimal domain check (or an explicit skip), "
            "and `N = 10–15` replay scenarios), then tailor root `AGENTS.md` (<= 90 lines), `docs/decisions/decision-ledger.md`, "
            "`.verifyrig/gates.json`, and `.verifyrig/eval-benchmark.md` without overwriting my existing work, "
            "and verify everything with `python3 .verifyrig/scripts/vr.py gate --fast` and `python3 .verifyrig/scripts/vr.py gate --full` "
            "(Windows: `py -3 .verifyrig\\scripts\\vr.py ...`)."
        )

    visibility_line = (
        "- **Visibility**: `local` (personal weapon; `.verifyrig/` excluded via `.git/info/exclude`)\n"
        if local
        else ""
    )
    if local:
        prompt_tail = (
            "Do NOT modify tracked repository files (including root `AGENTS.md`). "
            "Inspect this repo factually and configure only `.verifyrig/decision-ledger.md` and `.verifyrig/gates.json` "
            "(plus an optional `.verifyrig/threat-model.md`), then verify with "
            "`python3 .verifyrig/scripts/vr.py gate --fast` and `python3 .verifyrig/scripts/vr.py gate --full` "
            "(Windows: `py -3 .verifyrig\\scripts\\vr.py ...`)."
        )

    posture_md = ""
    if posture_cfg is not None:
        preset = posture_cfg["preset"]
        vis = posture_cfg["visibility"]
        sev = "strict" if preset == "strict" else "balanced"
        enabled = ["Layer 1 gate (`vr gate`)", "Default threat model (`.verifyrig/threat-model.md`)"]
        disabled: list[str] = []
        if posture_cfg.get("routing_enabled"):
            enabled.append("Routing telemetry (`vr routing`)")
        else:
            disabled.append("`routing: off` (skip `vr routing assign/link/report/propose`)")
        if posture_cfg.get("post_commit_enabled"):
            enabled.append("Opt-in `post-commit` hook")
        else:
            disabled.append("`post-commit: off`")
        if preset == "minimal":
            disabled.append("mandatory push-time Layer 2 review (use `vr review --prepare|--runner --spot --lens ...` at milestones)")
        reasons_md = "\n".join(f"  - {r}" for r in (posture_reasons or [])) or "  - explicit selection"
        disabled_md = ", ".join(disabled) if disabled else "None"
        posture_md = (
            f"\n### Posture Decision (`{preset}` / `{vis}`)\n"
            f"- **Severity Policy**: `{sev}`\n"
            f"- **Enabled**: {', '.join(enabled)}\n"
            f"- **Explicitly OFF (do not auto-enable)**: {disabled_md}\n"
            f"- **Review Cadence**: every `{posture_cfg['review_after_days']}` day(s) or "
            f"`{posture_cfg['review_after_commits']}` commit(s) (`vr posture check` / `vr posture review`)\n"
            f"- **Selection Rationale**:\n{reasons_md}\n"
            "- **Rule Recording**: Reflect BOTH enabled and explicitly OFF features in 1–2 lines inside "
            "`AGENTS.md` (or `.verifyrig/decision-ledger.md` in `local` mode).\n"
        )

    recommended_runners_md = ""
    if detected.get("recommended_runners"):
        runner_json = json.dumps(detected["recommended_runners"], indent=2)
        recommended_runners_md = (
            "\n### Recommended Explicit `runner` Entries (for Wrapped JS/TS Test Scripts)\n"
            f"```json\n{runner_json}\n```\n"
        )

    return f"""# verifyrig Onboarding Brief (`{detected["repo_name"]}`)

> Auto-generated by `scripts/init_project.py` (harness-agnostic; works cleanly with your chosen AI coding agent without locking into any vendor CLI).

## 1. Pre-Scanned Repository Snapshot (Observed Facts)
- **Target Path**: `{target_repo.as_posix()}`
{visibility_line}- **Adoption Tier**: `{tier}` (`full` | `light`)
- **Selected Harness Profile**: `{profile}` (mapped in `.verifyrig/profile.yaml`)
- **Detected Stack(s)**: {", ".join(detected["stacks"])}
- **Top-Level Directories**: {dirs_md}
- **README Title**: {readme_title}
- **README Headings**: {headings_md}
- **README Summary**: {readme_excerpt}
- **Preserved Existing Assets**: {", ".join(f"`{p}`" for p in install_plan["preserved"]) or "None"}
{posture_md}

### Candidate Layer 1 Verification Commands
{cmds_md}
{recommended_runners_md}

### Detected Domain Verification Signals
{domain_md}

### Candidate Shared Hub Contracts
{hubs_md}

### Existing Governance Files Found
{gov_md}

### Scanner Notes
{notes_md}

{section_2_md}

## 3. Proposed Starter `.verifyrig/gates.json`
```json
{gates_json_preview}
```

{tier_config_md}
{run_md}
## 6. Next Step — Copy-Paste into Your AI Coding Agent
Open your preferred AI coding agent in `{target_repo.name}` and send:

```text
Read `.verifyrig/onboarding-brief.md` and follow `.verifyrig/templates/onboarding-prompt.md` step by step.
{prompt_tail}
```
"""


def init_project(
    kit_root: Path,
    target_repo: Path,
    profile: str = "generic",
    skills_dir: str | None = None,
    write_gates: bool = False,
    dry_run: bool = False,
    tier: str = "full",
    skip_starter_gate: bool = False,
    local: bool = False,
    posture: str | None = None,
) -> dict[str, Any]:
    """Install `.verifyrig/`, inspect target repository, and write `.verifyrig/onboarding-brief.md`."""
    if tier not in VALID_TIERS:
        raise ValueError(f"Unsupported tier '{tier}'. Expected one of: {', '.join(VALID_TIERS)}")
    if posture is not None and posture not in VALID_POSTURES:
        raise ValueError(f"Unsupported posture '{posture}'. Expected one of: {', '.join(VALID_POSTURES)}")

    target_repo = target_repo.resolve()
    detected = detect_repository_profile(target_repo)
    posture_cfg: dict[str, Any] | None = None
    posture_reasons: list[str] = []
    posture_scan: dict[str, Any] | None = None
    posture_mod: Any = None
    if posture is not None:
        scripts_dir = str(kit_root.resolve() / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from verifyrig import posture as posture_mod  # type: ignore[no-redef]

        posture_scan = posture_mod.scan_repository(target_repo)
        if posture == "auto":
            chosen_preset, posture_reasons = posture_mod.recommend_posture(posture_scan, local=local)
        else:
            chosen_preset = posture
            posture_reasons = [f"explicitly requested --posture {posture}"]
        posture_cfg = posture_mod.build_posture_config(
            chosen_preset, posture_scan, visibility="local" if local else "shared"
        )

    install_plan = install_into_repo(
        kit_root=kit_root,
        target_repo=target_repo,
        profile=profile,
        skills_dir=skills_dir,
        dry_run=dry_run,
        skip_starter_gate=skip_starter_gate,
        local=local,
    )
    replay_execution = _extract_profile_replay_execution(kit_root.resolve(), resolve_profile(profile))
    brief_text = render_onboarding_brief(
        target_repo,
        profile,
        detected,
        install_plan,
        tier=tier,
        replay_execution=replay_execution,
        local=local,
        posture_cfg=posture_cfg,
        posture_reasons=posture_reasons,
    )

    vr_dir = target_repo / ".verifyrig"
    brief_path = vr_dir / "onboarding-brief.md"
    gates_path = vr_dir / "gates.json"
    tm_path = vr_dir / "threat-model.md"
    written_files: list[str] = []

    if not dry_run:
        vr_dir.mkdir(parents=True, exist_ok=True)
        brief_path.write_text(brief_text, encoding="utf-8")
        written_files.append(brief_path.relative_to(target_repo).as_posix())
        if write_gates:
            if gates_path.exists():
                install_plan["preserved"].append(gates_path.relative_to(target_repo).as_posix())
            else:
                gates_payload = json.dumps(
                    starter_gates(
                        detected,
                        posture_cfg=posture_cfg,
                        risk_paths=(posture_scan or {}).get("risk_paths"),
                    ),
                    indent=2,
                ) + "\n"
                gates_path.write_text(gates_payload, encoding="utf-8")
                written_files.append(gates_path.relative_to(target_repo).as_posix())
        if posture_cfg is not None and posture_mod is not None:
            if tm_path.exists():
                install_plan["preserved"].append(tm_path.relative_to(target_repo).as_posix())
            else:
                tm_text = posture_mod.render_starter_threat_model(
                    posture_cfg["preset"],
                    posture_cfg["visibility"],
                    (posture_scan or {}).get("risk_paths", []),
                )
                with open(str(tm_path), "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(tm_text)
                written_files.append(tm_path.relative_to(target_repo).as_posix())

    return {
        "install_plan": install_plan,
        "detected": detected,
        "tier": tier,
        "local": local,
        "posture": posture_cfg,
        "posture_reasons": posture_reasons,
        "replay_execution": replay_execution,
        "written_files": written_files,
        "brief_markdown": brief_text,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Initialize verifyrig in any repository with harness-agnostic stack detection"
    )
    parser.add_argument("--target", type=Path, required=True, help="Target repository directory")
    parser.add_argument(
        "--profile",
        default="generic",
        help="Harness profile (generic, antigravity, claude-code, codex, grok-build; alias: cursor)",
    )
    parser.add_argument(
        "--tier",
        choices=VALID_TIERS,
        default="full",
        help="Onboarding tier: 'full' (Dual-Layer + N=10-15 eval plan) or 'light' (quick-start escape hatch)",
    )
    parser.add_argument(
        "--skills-dir",
        default=None,
        help="Optional agent skill discovery directory relative to target (e.g. .agents/skills or .claude/skills)",
    )
    parser.add_argument(
        "--write-gates",
        action="store_true",
        help="Write starter .verifyrig/gates.json from detected test/lint commands if not present",
    )
    parser.add_argument(
        "--skip-starter-gate",
        action="store_true",
        help="Skip creating starter .verifyrig/quality_gate.py",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Personal/stealth mode: exclude .verifyrig/ via .git/info/exclude and keep all generated files inside .verifyrig/",
    )
    parser.add_argument(
        "--posture",
        choices=VALID_POSTURES,
        default=None,
        help="Select or auto-detect repository posture ('auto', 'minimal', 'balanced', 'strict')",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect and print plan without writing files")
    args = parser.parse_args(argv)

    result = init_project(
        kit_root=KIT_ROOT,
        target_repo=args.target.resolve(),
        profile=args.profile,
        skills_dir=args.skills_dir,
        write_gates=args.write_gates,
        dry_run=args.dry_run,
        tier=args.tier,
        skip_starter_gate=args.skip_starter_gate,
        local=args.local,
        posture=args.posture,
    )
    mode = "DRY-RUN" if args.dry_run else "INITIALIZED"
    det = result["detected"]
    vis = "local" if args.local else "shared"
    print(f"[verifyrig:{mode}] profile={args.profile} tier={args.tier} visibility={vis} target={args.target.resolve()}")
    print(f"  Detected stacks:     {', '.join(det['stacks'])}")
    print(f"  Top-level dirs:      {det['top_level_dirs']}")
    print(f"  README title:        {det['readme_title'] or '(none)'}")
    print(f"  Candidate commands:  {det['candidate_commands']}")
    print(f"  Preserved existing:  {result['install_plan']['preserved']}")
    if det.get("git_remote") is False:
        print(f"  Note: {NO_REMOTE_NOTE}")
    if args.dry_run:
        print("  Next (dry-run): run without --dry-run, then inspect .verifyrig/onboarding-brief.md")
    else:
        print(f"  Generated files:     {result['written_files']}")
        print("  Next: paste the prompt from .verifyrig/onboarding-brief.md into your AI coding agent.")
        print(HOOKS_HINT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
