#!/usr/bin/env python3
"""
Non-destructive installer for absorbing verifyrig's generic layer into a project.

Copies the generic workflow layer (`AGENTS.md`, `profiles/`, `principles/`, `playbooks/`,
`skills/`, `templates/`, `schemas/`, `adapters/`, and selected harness `profile.yaml`) plus the portable core
(`scripts/vr.py` and the `scripts/verifyrig/` package) into `<target>/.verifyrig/`,
preserving all internal relative Markdown links. Optionally syncs portable skills into
an agent discovery folder (e.g. `.agents/skills` or `.claude/skills`) with rewritten
relative links while keeping existing domain skills untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
if __name__ == "__main__":
    sys.dont_write_bytecode = True
from pathlib import Path

MANAGED_DIRS = ("profiles", "principles", "playbooks", "skills", "templates", "schemas", "adapters")
PROFILE_ALIASES = {"cursor": "grok-build"}  # Grok Build was Cursor (design v0.5 D6)
CORE_HELPER_SCRIPTS = ("preflight.py", "vr.py")
BENCH_HELPER_SCRIPTS = ("run_replay.py", "replay_report.py")
SYNC_HELPER_SCRIPTS = ("sync_models.py",)
OPTIONAL_HELPER_SCRIPTS = BENCH_HELPER_SCRIPTS + SYNC_HELPER_SCRIPTS
HELPER_SCRIPTS = CORE_HELPER_SCRIPTS
CORE_PACKAGE = "verifyrig"  # scripts/verifyrig/ -> .verifyrig/scripts/verifyrig/
EXISTING_GATE_CANDIDATES = (
    "services/eval/scripts/quality_gate.py",
    "scripts/quality_gate.py",
)
SKIP_COPY_SUFFIXES = {".pyc", ".pyo"}
SKIP_COPY_NAMES = {".DS_Store"}
MD_LINK_PATTERN = re.compile(r"(?<!!)(\[[^\]]+\]\()([^)]+)(\))")


def _should_skip_copy(path: Path) -> bool:
    if "__pycache__" in path.parts:
        return True
    if path.name in SKIP_COPY_NAMES:
        return True
    return path.suffix.lower() in SKIP_COPY_SUFFIXES


def _rewrite_skill_links(
    content: str,
    src_skill_file: Path,
    kit_root: Path,
    dst_skill_dir: Path,
    vr_dir: Path,
) -> str:
    """Rewrite Markdown links inside a synced SKILL.md to point cleanly to .verifyrig/."""

    def repl(match: re.Match[str]) -> str:
        prefix, target, suffix = match.group(1), match.group(2).strip(), match.group(3)
        if not target or target.startswith(("http://", "https://", "mailto:", "#")):
            return match.group(0)
        path_part, _, frag = target.partition("#")
        if not path_part:
            return match.group(0)
        resolved_src = (src_skill_file.parent / path_part).resolve()
        try:
            rel_in_kit = resolved_src.relative_to(kit_root.resolve())
        except ValueError:
            return match.group(0)

        # Sibling skill synced alongside this one keeps sibling link; others target .verifyrig/
        if rel_in_kit.parts and rel_in_kit.parts[0] == "skills" and len(rel_in_kit.parts) >= 3:
            target_path = dst_skill_dir.parent / Path(*rel_in_kit.parts[1:])
        else:
            target_path = vr_dir / rel_in_kit

        new_rel = Path(os.path.relpath(target_path, start=dst_skill_dir)).as_posix()
        if frag:
            new_rel = f"{new_rel}#{frag}"
        return f"{prefix}{new_rel}{suffix}"

    return MD_LINK_PATTERN.sub(repl, content)


def _verdict_storage(vr_dir: Path) -> str:
    """`verdict.storage` from an existing `.verifyrig/gates.json` (default and fallback: local)."""
    try:
        data = json.loads((vr_dir / "gates.json").read_text(encoding="utf-8"))
        storage = data.get("verdict", {}).get("storage", "local")
    except (OSError, ValueError, AttributeError):
        return "local"
    return "committed" if storage == "committed" else "local"


def render_gitignore(storage: str) -> str:
    """`.verifyrig/.gitignore` (design v0.5 §3.2, D1): run/ always, verdicts/ and telemetry/ unless committed."""
    lines = ["# Managed by verifyrig. Outputs stay local (design v0.5 D1).", "run/"]
    if storage != "committed":
        lines.append("verdicts/")
        lines.append("telemetry/")  # routing telemetry follows verdict.storage (design v0.7 §4)
    return "\n".join(lines) + "\n"


# Hooks are never auto-installed (design v0.5 §3.4, §6); the installer only prints this hint.
HOOKS_HINT = (
    "  Optional git hooks (opt-in, never auto-installed): "
    "python3 .verifyrig/scripts/vr.py hooks install   (Windows: py -3 .verifyrig\\scripts\\vr.py hooks install)"
)


def resolve_profile(profile: str) -> str:
    """Canonical profile name; back-compat aliases (``cursor``) map to the current name."""
    return PROFILE_ALIASES.get(profile, profile)


def _existing_profile_harness(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = re.search(r"(?m)^harness:\s*([^\s#]+)", text)
    return match.group(1) if match else None


def render_repo_profile(profile_text: str, harness: str) -> str:
    """Render a repository ``.verifyrig/profile.yaml`` that inherits kit-owned strength maps."""
    lines = profile_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    note = [
        "# Verifier strength (model_order, effort_order, verifier_strength) is inherited from",
        f"# .verifyrig/profiles/{harness}.yaml (the hash-verified kit default). Add verifier_strength:",
        "# here only if this repository lowers a rank.",
    ]
    note_added = False
    in_strength_block = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if in_strength_block:
            if line.startswith((" ", "\t")):
                i += 1
                continue
            in_strength_block = False
        if line.startswith("# Verifier strength"):
            while i < len(lines) and lines[i].startswith("#"):
                i += 1
            if not note_added:
                out.extend(note)
                note_added = True
            continue
        if line.startswith(("model_order:", "effort_order:")):
            if not note_added:
                out.extend(note)
                note_added = True
            i += 1
            continue
        if line.startswith("verifier_strength:"):
            if not note_added:
                out.extend(note)
                note_added = True
            in_strength_block = True
            i += 1
            continue
        out.append(line)
        i += 1
    rendered = "\n".join(out).rstrip("\n") + "\n"
    return re.sub(r"\n{3,}", "\n\n", rendered)


def _preserved_profile_warning(
    kit_root: Path, target_repo: Path, profile_dst: Path, profile_src: Path
) -> str | None:
    """Warn (non-destructively) when a preserved profile conflicts with the current kit defaults."""
    scripts_dir = str(kit_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from verifyrig import profiles

    try:
        repo_prof = profiles.parse(profile_dst.read_text(encoding="utf-8"))
        kit_prof = profiles.parse(profile_src.read_text(encoding="utf-8"))
        problems = profiles.override_problems(repo_prof, kit_prof, repo_root=target_repo)
    except (profiles.ProfileError, OSError, UnicodeDecodeError) as exc:
        return (
            f"preserved {profile_dst.name}, but could not validate it against the kit default ({exc}); "
            "re-run without --preserve-profile to migrate to kit inheritance if needed"
        )
    if not problems:
        return None
    return (
        f"preserved {profile_dst.name} conflicts with kit default ({problems[0]}); "
        "re-run without --preserve-profile to migrate to kit inheritance (or bind verifier_strength_decision)"
    )


def _git_common_dir(target_repo: Path) -> Path:
    """Resolve the repository's common git directory (supports linked worktrees)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(target_repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"--local requires a git repository to configure .git/info/exclude ({exc})") from exc
    if proc.returncode != 0:
        raise ValueError("--local requires a git repository to configure .git/info/exclude")
    raw = proc.stdout.decode("utf-8", "replace").strip()
    if not raw:
        raise ValueError("--local requires a git repository to configure .git/info/exclude")
    common = Path(raw)
    return common if common.is_absolute() else (target_repo / common).resolve()


def _tracked_verifyrig_files(target_repo: Path) -> list[str]:
    """Return tracked paths under `.verifyrig/` (empty list if none or git fails)."""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotePath=false", "ls-files", "--", ".verifyrig"],
            cwd=str(target_repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.decode("utf-8", "replace").splitlines() if line.strip()]


def _ensure_local_exclude(target_repo: Path, dry_run: bool = False) -> tuple[bool, Path]:
    """Idempotently add `.verifyrig/` to the repository's common `.git/info/exclude`."""
    exclude_path = _git_common_dir(target_repo) / "info" / "exclude"
    existing = ""
    if exclude_path.is_file():
        existing = exclude_path.read_text(encoding="utf-8", errors="replace")
    has_entry = any(
        (stripped := line.strip())
        and not stripped.startswith("#")
        and stripped in (".verifyrig", ".verifyrig/", "/.verifyrig", "/.verifyrig/")
        for line in existing.splitlines()
    )
    if has_entry:
        return False, exclude_path
    if not dry_run:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = existing
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        updated = prefix + "# verifyrig local-only mode\n.verifyrig/\n"
        with open(str(exclude_path), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(updated)
    return True, exclude_path


def install_into_repo(
    kit_root: Path,
    target_repo: Path,
    profile: str = "antigravity",
    skills_dir: str | None = None,
    dry_run: bool = False,
    skip_starter_gate: bool = False,
    preserve_profile: bool = False,
    with_bench: bool = False,
    with_sync: bool = False,
    local: bool = False,
) -> dict[str, list[str]]:
    kit_root = kit_root.resolve()
    target_repo = target_repo.resolve()
    profile = resolve_profile(profile)
    profile_src = kit_root / "profiles" / f"{profile}.yaml"
    if not profile_src.is_file():
        available = sorted(p.stem for p in (kit_root / "profiles").glob("*.yaml"))
        raise ValueError(f"Unknown profile '{profile}'. Available: {', '.join(available)}")

    if not target_repo.exists():
        raise FileNotFoundError(f"Target repository does not exist: {target_repo}")
    if local and skills_dir:
        raise ValueError("--local cannot be combined with --skills-dir (keep everything under .verifyrig/)")

    plan: dict[str, list[str]] = {
        "copied": [],
        "preserved": [],
        "created_templates": [],
        "removed": [],
        "removed_optional_scripts": [],
        "removed_legacy_files": [],
        "removed_bytecode": [],
        "excluded": [],
        "warnings": [],
    }
    if local:
        _ensure_local_exclude(target_repo, dry_run=dry_run)
        plan["excluded"].append(".verifyrig/")
        tracked_vr = _tracked_verifyrig_files(target_repo)
        if tracked_vr:
            plan["warnings"].append(
                f"{len(tracked_vr)} tracked file(s) already exist under .verifyrig/ "
                "(not removed automatically; run `git rm --cached -r .verifyrig` if moving to local-only mode)"
            )
    vr_dir = target_repo / ".verifyrig"

    def record_copy(src: Path, dst: Path) -> None:
        rel = dst.relative_to(target_repo).as_posix()
        plan["copied"].append(rel)
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    record_copy(kit_root / "AGENTS.md", vr_dir / "AGENTS.md")
    if (kit_root / "index.md").is_file():
        record_copy(kit_root / "index.md", vr_dir / "index.md")
    profile_dst = vr_dir / "profile.yaml"
    if (
        preserve_profile
        and profile_dst.is_file()
        and _existing_profile_harness(profile_dst) == profile
    ):
        plan["preserved"].append(profile_dst.relative_to(target_repo).as_posix())
        warn = _preserved_profile_warning(kit_root, target_repo, profile_dst, profile_src)
        if warn:
            plan["warnings"].append(warn)
    else:
        plan["copied"].append(profile_dst.relative_to(target_repo).as_posix())
        if not dry_run:
            profile_dst.parent.mkdir(parents=True, exist_ok=True)
            rendered_profile = render_repo_profile(profile_src.read_text(encoding="utf-8"), profile)
            with open(str(profile_dst), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(rendered_profile)

    for subdir in MANAGED_DIRS:
        src_dir = kit_root / subdir
        for item in sorted(src_dir.rglob("*")):
            if not item.is_file() or _should_skip_copy(item):
                continue
            if subdir == "templates" and item.name == "install_into_repo.py":
                continue
            if subdir == "adapters" and item.name == "trial_repo.py":
                continue
            rel_inside = item.relative_to(src_dir)
            record_copy(item, vr_dir / subdir / rel_inside)

    selected_scripts: list[str] = list(CORE_HELPER_SCRIPTS)
    if with_bench:
        selected_scripts.extend(BENCH_HELPER_SCRIPTS)
    if with_sync:
        selected_scripts.extend(SYNC_HELPER_SCRIPTS)
    selected_set = set(selected_scripts)

    for script_name in selected_scripts:
        src_script = kit_root / "scripts" / script_name
        if src_script.is_file():
            record_copy(src_script, vr_dir / "scripts" / script_name)

    for opt_name in OPTIONAL_HELPER_SCRIPTS:
        if opt_name in selected_set:
            continue
        stale = vr_dir / "scripts" / opt_name
        if stale.exists() or stale.is_symlink():
            rel = stale.relative_to(target_repo).as_posix()
            plan["removed"].append(rel)
            plan["removed_optional_scripts"].append(rel)
            if not dry_run:
                stale.unlink()

    # Remove legacy non-managed files copied by v0.8.x installers (e.g. adapters/*/trial_repo.py).
    legacy_files: list[Path] = []
    adapters_dir = vr_dir / "adapters"
    if adapters_dir.is_dir() and not adapters_dir.is_symlink():
        for child in sorted(adapters_dir.iterdir()):
            if child.is_dir() and not child.is_symlink():
                trial_py = child / "trial_repo.py"
                if trial_py.is_file() or trial_py.is_symlink():
                    legacy_files.append(trial_py)
    legacy_installer = vr_dir / "templates" / "install_into_repo.py"
    if legacy_installer.is_file() or legacy_installer.is_symlink():
        legacy_files.append(legacy_installer)
    for legacy_path in legacy_files:
        rel = legacy_path.relative_to(target_repo).as_posix()
        plan["removed"].append(rel)
        plan["removed_legacy_files"].append(rel)
        if not dry_run:
            legacy_path.unlink()

    # Portable core package used by scripts/vr.py (design v0.5 §2, v0.9 kit_manifest.json).
    core_src = kit_root / "scripts" / CORE_PACKAGE
    if core_src.is_dir():
        for item in sorted(core_src.rglob("*")):
            if not item.is_file() or _should_skip_copy(item):
                continue
            if item.suffix == ".py" or item.name == "kit_manifest.json":
                record_copy(item, vr_dir / "scripts" / CORE_PACKAGE / item.relative_to(core_src))

    # Purge stale bytecode caches (root and managed subdirs) so upgrades pass strict kit verification.
    purge_dirs: list[Path] = []
    purge_files: list[Path] = []
    if vr_dir.is_dir() and not vr_dir.is_symlink():
        for child in sorted(vr_dir.iterdir()):
            if child.name.lower() == "__pycache__":
                if child.is_dir() and not child.is_symlink():
                    purge_dirs.append(child)
                else:
                    purge_files.append(child)
            elif (child.is_file() or child.is_symlink()) and child.suffix.lower() in SKIP_COPY_SUFFIXES:
                purge_files.append(child)
    for subdir in (*MANAGED_DIRS, "scripts"):
        base = vr_dir / subdir
        if base.is_symlink() or not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if any(p.name.lower() == "__pycache__" for p in item.parents if p != base and base in p.parents):
                continue
            if item.name.lower() == "__pycache__":
                if item.is_dir() and not item.is_symlink():
                    purge_dirs.append(item)
                else:
                    purge_files.append(item)
            elif (item.is_file() or item.is_symlink()) and item.suffix.lower() in SKIP_COPY_SUFFIXES:
                purge_files.append(item)
    for stale_dir in sorted(purge_dirs, key=lambda p: len(p.parts), reverse=True):
        rel = stale_dir.relative_to(target_repo).as_posix()
        plan["removed"].append(rel)
        plan["removed_bytecode"].append(rel)
        if not dry_run:
            if stale_dir.is_symlink():
                stale_dir.unlink()
            else:
                shutil.rmtree(stale_dir)
    for stale_file in purge_files:
        rel = stale_file.relative_to(target_repo).as_posix()
        plan["removed"].append(rel)
        plan["removed_bytecode"].append(rel)
        if not dry_run:
            stale_file.unlink()

    # Verdicts and run outputs are local and git-ignored by default (D1).
    gitignore = vr_dir / ".gitignore"
    plan["copied"].append(gitignore.relative_to(target_repo).as_posix())
    if not dry_run:
        gitignore.parent.mkdir(parents=True, exist_ok=True)
        with open(str(gitignore), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(render_gitignore(_verdict_storage(vr_dir)))

    # Optionally mirror generic skills into agent discovery dir (e.g. .agents/skills)
    if skills_dir:
        skills_root = (target_repo / skills_dir).resolve()
        managed_skill_names = {p.parent.name for p in (kit_root / "skills").glob("*/SKILL.md")}
        if skills_root.is_dir():
            for existing in sorted(skills_root.iterdir()):
                if existing.is_dir() and existing.name not in managed_skill_names:
                    plan["preserved"].append(existing.relative_to(target_repo).as_posix())

        for src_skill in sorted((kit_root / "skills").glob("*/SKILL.md")):
            dst_skill = skills_root / src_skill.parent.name / "SKILL.md"
            plan["copied"].append(dst_skill.relative_to(target_repo).as_posix())
            if not dry_run:
                dst_skill.parent.mkdir(parents=True, exist_ok=True)
                rewritten = _rewrite_skill_links(
                    src_skill.read_text(encoding="utf-8"),
                    src_skill,
                    kit_root,
                    dst_skill.parent,
                    vr_dir,
                )
                dst_skill.write_text(rewritten, encoding="utf-8")

    # Seed project-owned ledger and gates ONLY if absent (never overwrite project decisions)
    if local:
        existing_ledger = next(
            (
                target_repo / rel
                for rel in ("docs/decisions/decision-ledger.md", "decision-ledger.md")
                if (target_repo / rel).exists()
            ),
            None,
        )
        if existing_ledger is not None:
            plan["preserved"].append(existing_ledger.relative_to(target_repo).as_posix())
        else:
            ledger_dst = vr_dir / "decision-ledger.md"
            if ledger_dst.exists():
                plan["preserved"].append(ledger_dst.relative_to(target_repo).as_posix())
            else:
                plan["created_templates"].append(ledger_dst.relative_to(target_repo).as_posix())
                if not dry_run:
                    ledger_dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(kit_root / "templates" / "decision-ledger.md", ledger_dst)
    else:
        ledger_dst = target_repo / "docs" / "decisions" / "decision-ledger.md"
        if ledger_dst.exists():
            plan["preserved"].append(ledger_dst.relative_to(target_repo).as_posix())
        else:
            plan["created_templates"].append(ledger_dst.relative_to(target_repo).as_posix())
            if not dry_run:
                ledger_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(kit_root / "templates" / "decision-ledger.md", ledger_dst)

    existing_gate = next((rel for rel in EXISTING_GATE_CANDIDATES if (target_repo / rel).is_file()), None)
    qgate_dst = vr_dir / "quality_gate.py"
    if existing_gate:
        plan["preserved"].append(existing_gate)
    elif skip_starter_gate:
        pass
    elif qgate_dst.exists():
        plan["preserved"].append(qgate_dst.relative_to(target_repo).as_posix())
    else:
        plan["created_templates"].append(qgate_dst.relative_to(target_repo).as_posix())
        if not dry_run:
            qgate_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(kit_root / "templates" / "quality_gate.template.py", qgate_dst)

    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install verifyrig generic layer into a target repo")
    parser.add_argument("--target", type=Path, required=True, help="Target repository directory")
    parser.add_argument("--profile", default="antigravity", help="Harness profile name")
    parser.add_argument(
        "--skills-dir",
        default=None,
        help="Optional agent skill discovery folder relative to target (e.g. .agents/skills)",
    )
    parser.add_argument(
        "--skip-starter-gate",
        action="store_true",
        help="Skip creating starter .verifyrig/quality_gate.py",
    )
    parser.add_argument(
        "--preserve-profile",
        action="store_true",
        help="Keep an existing .verifyrig/profile.yaml when the selected --profile harness matches",
    )
    parser.add_argument(
        "--with-bench",
        action="store_true",
        help="Also install optional benchmark scripts (run_replay.py, replay_report.py)",
    )
    parser.add_argument(
        "--with-sync",
        action="store_true",
        help="Also install optional model catalog sync script (sync_models.py)",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Personal/stealth mode: exclude .verifyrig/ via .git/info/exclude and keep all generated files inside .verifyrig/",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print planned changes without writing")
    args = parser.parse_args(argv)

    kit_root = Path(__file__).resolve().parent.parent
    try:
        result = install_into_repo(
            kit_root=kit_root,
            target_repo=args.target.resolve(),
            profile=args.profile,
            skills_dir=args.skills_dir,
            dry_run=args.dry_run,
            skip_starter_gate=args.skip_starter_gate,
            preserve_profile=args.preserve_profile,
            with_bench=args.with_bench,
            with_sync=args.with_sync,
            local=args.local,
        )
    except (ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"install_into_repo: error: {exc}\n")
        return 3
    mode = "DRY-RUN" if args.dry_run else "INSTALLED"
    print(f"[verifyrig:{mode}] profile={args.profile} target={args.target.resolve()}")
    print(f"  Copied/updated generic files: {len(result['copied'])}")
    print(f"  Created starter templates:    {len(result['created_templates'])} -> {result['created_templates']}")
    print(f"  Preserved existing project:   {len(result['preserved'])} -> {result['preserved']}")
    if result.get("excluded"):
        print(f"  Local git exclude entries:    {result['excluded']}")
    if result.get("removed_optional_scripts"):
        items = result["removed_optional_scripts"]
        print(f"  Removed stale optional scripts: {len(items)} -> {items}")
    if result.get("removed_legacy_files"):
        items = result["removed_legacy_files"]
        print(f"  Removed legacy kit files:       {len(items)} -> {items}")
    if result.get("removed_bytecode"):
        items = result["removed_bytecode"]
        print(f"  Removed stale bytecode caches:  {len(items)} -> {items}")
    manifest_file = kit_root / "scripts" / CORE_PACKAGE / "kit_manifest.json"
    if manifest_file.is_file():
        try:
            manifest_doc = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest_doc = {}
        core_sha = manifest_doc.get("core_tree_sha256") if isinstance(manifest_doc, dict) else None
        kit_sha = manifest_doc.get("kit_tree_sha256") if isinstance(manifest_doc, dict) else None
        if core_sha and kit_sha:
            print(f"  Kit manifest digests:         kit_tree_sha256={kit_sha} core_tree_sha256={core_sha}")
            print(
                "  D16 approval command (run at terminal):\n"
                f"    python .verifyrig/scripts/vr.py decision add "
                f'--statement "Approve verifyrig upgrade kit_tree_sha256:{kit_sha}" '
                '--scope ".verifyrig/**" --source-kind human-cli --source-ref terminal '
                '--utterance "Approve verifyrig upgrade"'
            )
            print(
                "  Verified upgrade flow (v0.9): run the D16 command above at a terminal, "
                "then run `vr kit verify` and `vr verdict record --kit-upgrade`. "
                "To require `high` tier for project config edits (.verifyrig/profile.yaml, gates.json, decisions.jsonl), "
                "include `.verifyrig/**` in gates.json `verdict.high_risk_paths`."
            )
    for warn in result.get("warnings", ()):
        print(f"  [WARN] {warn}")
    print(HOOKS_HINT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
