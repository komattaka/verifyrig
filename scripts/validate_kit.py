#!/usr/bin/env python3
"""
Self-integrity validator for verifystack (stdlib only).

Verifies:
1. AGENTS.md exists and stays strictly under the 90 line router budget.
2. All relative Markdown links resolve to existing files inside the kit.
3. All skills are referenced from AGENTS.md or playbooks/*.md, and all referenced scripts/... exist.
4. All profiles/*.yaml parse with the core's miniyaml subset and define the 4 abstract roles
   (reasoning, execution, researcher, verifier), the light/standard/high `tiers`, `cross_family`
   and `orchestration: native`; the Codex profile and AGENTS.md carry no blanket delegation rule.
5. playbooks/, skills/, principles/ never hardcode concrete commercial model IDs.
6. principles/*.md (id, read_when, enforcement; no old `trigger`), playbooks/*.md (id, read_when) and
   skills/*/SKILL.md contain required YAML frontmatter keys; replay commands never point at the rubric.
7. All Python scripts and templates pass py_compile.
8. schemas/*.json parse and use only the keywords jsonschema_lite supports.
9. adapters/: the same file set per tool, valid runner configs, non-blocking end-of-turn
   hooks (Grok Build: failClosed), and only the verifier role defined (D7, D8).
"""

from __future__ import annotations

import argparse
import json
import py_compile
import re
import sys
from pathlib import Path

MAX_ROUTER_LINES = 90
REQUIRED_ROLES = ("reasoning", "execution", "researcher", "verifier")
REQUIRED_PRINCIPLES = ("escalation-ladder", "native-orchestrator-first", "independent-verifier")
REQUIRED_TEMPLATES = ("brief.md", "verifier-brief.md")
REQUIRED_SKILLS = ("promote-feedback",)
BLANKET_DELEGATION = re.compile(
    r"\b(?:always|must|should|never)\s+(?:delegate|spawn|fan[- ]?out)\b|\bdelegate\s+(?:all|every|everything)\b"
    r"|\bspawn\s+(?:a\s+|an\s+)?(?:sub-?)?agents?\s+for\s+(?:every|each|all)\b",
    re.IGNORECASE,
)
REQUIRED_REPLAY_KEYS = ("mode", "isolation", "recommended_command", "fallback")
FORBIDDEN_MODEL_PATTERN = re.compile(
    r"\b(?:gemini-\d|gemini-pro|gemini-flash|claude-(?:opus|sonnet|haiku|\d)|(?:opus|sonnet|haiku)-\d|gpt-\d|gpt-4o|o1-(?:mini|preview)|o3-(?:mini|pro)|o4-mini)\b",
    re.IGNORECASE,
)
MD_LINK_PATTERN = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
CODE_FENCE_PATTERN = re.compile(r"```.*?```", re.DOTALL)
SCRIPT_REF_PATTERN = re.compile(r"(?<![A-Za-z0-9_.-])(?:\.verifystack/)?(scripts/[A-Za-z0-9_./<>-]+)")
_PLACEHOLDER_CHARS = ("<", ">", "{", "}", "*")


def extract_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return meta
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip().strip('"').strip("'")
    return {}


def check_router_budget(kit_root: Path) -> list[str]:
    agents_md = kit_root / "AGENTS.md"
    if not agents_md.is_file():
        return ["AGENTS.md is missing"]
    line_count = len(agents_md.read_text(encoding="utf-8").splitlines())
    if line_count >= MAX_ROUTER_LINES:
        return [f"AGENTS.md exceeds router budget: {line_count} lines (must be < {MAX_ROUTER_LINES})"]
    return []


def check_orphan_skills(kit_root: Path) -> list[str]:
    skills_dir = kit_root / "skills"
    if not skills_dir.is_dir():
        return []
    sources: list[str] = []
    agents_md = kit_root / "AGENTS.md"
    if agents_md.is_file():
        sources.append(agents_md.read_text(encoding="utf-8"))
    playbooks_dir = kit_root / "playbooks"
    if playbooks_dir.is_dir():
        for pb in sorted(playbooks_dir.glob("*.md")):
            sources.append(pb.read_text(encoding="utf-8"))
    corpus = "\n".join(sources)
    errors: list[str] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        name = skill_md.parent.name
        if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", corpus):
            errors.append(
                f"Orphan skill 'skills/{name}/SKILL.md' is not referenced from AGENTS.md or playbooks/*.md"
            )
    return errors


def check_script_references(kit_root: Path) -> list[str]:
    errors: list[str] = []
    for folder in ("skills", "playbooks"):
        base = kit_root / folder
        if not base.is_dir():
            continue
        for md_file in sorted(base.rglob("*.md")):
            text = md_file.read_text(encoding="utf-8")
            seen: set[str] = set()
            for match in SCRIPT_REF_PATTERN.finditer(text):
                rel_path = match.group(1).rstrip(".,;:)]}'\"`")
                if not rel_path or rel_path.endswith("/") or any(ch in rel_path for ch in _PLACEHOLDER_CHARS):
                    continue
                if rel_path in seen:
                    continue
                seen.add(rel_path)
                if not (kit_root / rel_path).is_file():
                    errors.append(
                        f"Missing referenced script in {md_file.relative_to(kit_root)}: '{rel_path}' does not exist"
                    )
    return errors


def check_markdown_links(kit_root: Path) -> list[str]:
    errors: list[str] = []
    for md_file in sorted(kit_root.rglob("*.md")):
        raw = md_file.read_text(encoding="utf-8")
        cleaned = CODE_FENCE_PATTERN.sub("", raw)
        for match in MD_LINK_PATTERN.finditer(cleaned):
            target = match.group(1).strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            resolved = (md_file.parent / path_part).resolve()
            if not resolved.exists():
                errors.append(
                    f"Broken link in {md_file.relative_to(kit_root)}: '{target}' -> {resolved}"
                )
    return errors


def _profile_structure_errors(kit_root: Path, pf: Path, text: str) -> list[str]:
    """Parse a profile with the core's miniyaml and validate tiers, roles, cross_family, orchestration."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verifystack import miniyaml, profiles

    rel = pf.relative_to(kit_root)
    try:
        data = miniyaml.loads(text)
    except miniyaml.MiniYamlError as exc:
        return [f"Profile {rel} is outside the miniyaml subset: {exc}"]
    errors = [f"Profile {rel}: {problem}" for problem in profiles.validate(data)]
    if isinstance(data, dict) and data.get("harness") != pf.stem:
        errors.append(f"Profile {rel}: harness {data.get('harness')!r} must equal the file name {pf.stem!r}")
    errors.extend(f"Profile {rel}: {problem}" for problem in _strength_kit_errors(data, profiles))
    if pf.stem == "codex" and BLANKET_DELEGATION.search(text):
        errors.append(f"Profile {rel} carries a blanket delegation instruction (D8)")
    return errors


def _strength_kit_errors(data: object, profiles: object) -> list[str]:
    """A kit default profile must carry the v0.7 §6 verifier-strength data, consistent with its tiers."""
    if not isinstance(data, dict) or profiles.validate(data):
        return []  # structural problems are reported by the caller
    errors = [f"{key} is required in a kit default profile (v0.7 §6)"
              for key in ("model_order", "effort_order", "verifier_strength") if key not in data]
    if errors:
        return errors
    table = {profiles.norm(m): {profiles.norm(e): r for e, r in row.items()} for m, row in data["verifier_strength"].items()}
    for tier, spec in data["tiers"].items():
        model, effort = profiles.norm(spec["model"]), profiles.norm(spec.get("effort", ""))
        rank = table.get(model, {}).get(effort)
        if rank is None:
            errors.append(f"tiers.{tier} ({spec['model']}/{spec.get('effort')}) is not in verifier_strength")
        elif profiles.TIER_RANK[rank] < profiles.TIER_RANK[tier]:
            errors.append(f"tiers.{tier} ({spec['model']}/{spec.get('effort')}) is ranked {rank} in verifier_strength, below {tier}")
    return errors


def check_profile_hashes(kit_root: Path) -> list[str]:
    """``scripts/verifystack/profile_hashes.py`` must hold the sha256 of every shipped profile (v0.7 §6)."""
    import runpy

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verifystack import profiles

    table_file = kit_root / "scripts" / "verifystack" / "profile_hashes.py"
    if not table_file.is_file():
        return ["scripts/verifystack/profile_hashes.py is missing"]
    recorded = runpy.run_path(str(table_file)).get("PROFILE_SHA256")
    if not isinstance(recorded, dict):
        return ["scripts/verifystack/profile_hashes.py must define PROFILE_SHA256 as a dict"]
    errors: list[str] = []
    seen = set()
    for pf in sorted((kit_root / "profiles").glob("*.yaml")):
        seen.add(pf.stem)
        digest = profiles.profile_digest(pf.read_bytes())
        if recorded.get(pf.stem) != digest:
            errors.append(
                f"profile_hashes.py does not match profiles/{pf.name}: set \"{pf.stem}\": \"{digest}\" "
                "(the core refuses an installed kit default whose hash differs)"
            )
    errors.extend(f"profile_hashes.py lists {name!r} but profiles/{name}.yaml does not exist" for name in sorted(set(recorded) - seen))
    return errors


def check_native_orchestration(kit_root: Path) -> list[str]:
    errors: list[str] = []
    agents_md = kit_root / "AGENTS.md"
    if agents_md.is_file() and BLANKET_DELEGATION.search(agents_md.read_text(encoding="utf-8")):
        errors.append("AGENTS.md carries a blanket delegation instruction (D8)")
    for name in REQUIRED_PRINCIPLES:
        if not (kit_root / "principles" / f"{name}.md").is_file():
            errors.append(f"principles/{name}.md is missing")
    if (kit_root / "principles" / "stop-after-two-failures.md").exists():
        errors.append("principles/stop-after-two-failures.md must be replaced by principles/escalation-ladder.md")
    for name in REQUIRED_SKILLS:
        if not (kit_root / "skills" / name / "SKILL.md").is_file():
            errors.append(f"skills/{name}/SKILL.md is missing")
    for name in REQUIRED_TEMPLATES:
        if not (kit_root / "templates" / name).is_file():
            errors.append(f"templates/{name} is missing")
    return errors


def check_profiles(kit_root: Path) -> list[str]:
    profiles_dir = kit_root / "profiles"
    if not profiles_dir.is_dir():
        return ["profiles/ directory is missing"]
    yaml_files = sorted(profiles_dir.glob("*.yaml"))
    if not yaml_files:
        return ["No profile *.yaml files found in profiles/"]
    errors: list[str] = []
    for pf in yaml_files:
        text = pf.read_text(encoding="utf-8")
        for role in REQUIRED_ROLES:
            if not re.search(rf"^\s+{re.escape(role)}:", text, re.MULTILINE):
                errors.append(f"Profile {pf.relative_to(kit_root)} missing required role '{role}:'")
        errors.extend(_profile_structure_errors(kit_root, pf, text))
        replay_match = re.search(r"^replay_execution:[ \t]*(?:\n(?:[ \t]+[^\n]*|[ \t]*))*", text, re.MULTILINE)
        if not replay_match:
            errors.append(f"Profile {pf.relative_to(kit_root)} missing required section 'replay_execution:'")
            continue
        replay_block = replay_match.group(0)
        command_line = re.search(r"^[ \t]+recommended_command:.*$", replay_block, re.MULTILINE)
        if command_line and "eval-benchmark" in command_line.group(0):
            errors.append(
                f"Profile {pf.relative_to(kit_root)} replay command points the agent at the eval benchmark "
                "(the agent must get only the task; see run_replay.py --task/--grader-dir)"
            )
        for key in REQUIRED_REPLAY_KEYS:
            if not re.search(rf"^[ \t]+{re.escape(key)}:", replay_block, re.MULTILINE):
                errors.append(
                    f"Profile {pf.relative_to(kit_root)} missing required replay_execution key '{key}:'"
                )
    return errors


def check_no_hardcoded_models(kit_root: Path) -> list[str]:
    errors: list[str] = []
    for folder in ("playbooks", "skills", "principles"):
        base = kit_root / folder
        if not base.is_dir():
            errors.append(f"{folder}/ directory is missing")
            continue
        for md_file in sorted(base.rglob("*.md")):
            text = md_file.read_text(encoding="utf-8")
            hit = FORBIDDEN_MODEL_PATTERN.search(text)
            if hit:
                errors.append(
                    f"Concrete model identifier '{hit.group(0)}' leaked in {md_file.relative_to(kit_root)}; use abstract roles only"
                )
    return errors


def check_frontmatter_schemas(kit_root: Path) -> list[str]:
    errors: list[str] = []
    index_md = kit_root / "index.md"
    if index_md.is_file():
        fm = extract_frontmatter(index_md.read_text(encoding="utf-8"))
        for key in ("type", "title", "description", "audience"):
            if not fm.get(key):
                errors.append(f"index.md missing frontmatter key '{key}'")
        if fm.get("type") and fm["type"] != "bundle":
            errors.append(f"index.md invalid type '{fm['type']}' (expected bundle)")

    principles_dir = kit_root / "principles"
    for p_file in sorted(principles_dir.glob("*.md")):
        fm = extract_frontmatter(p_file.read_text(encoding="utf-8"))
        for key in ("type", "id", "title", "audience", "read_when", "enforcement"):
            if not fm.get(key):
                errors.append(f"{p_file.relative_to(kit_root)} missing frontmatter key '{key}'")
        if fm.get("type") and fm["type"] != "principle":
            errors.append(
                f"{p_file.relative_to(kit_root)} invalid type '{fm['type']}' (expected principle)"
            )
        if "trigger" in fm:
            errors.append(f"{p_file.relative_to(kit_root)} still has the old frontmatter key 'trigger'; it is now 'read_when'")
        if fm.get("enforcement") and fm["enforcement"] not in ("soft", "hard"):
            errors.append(
                f"{p_file.relative_to(kit_root)} invalid enforcement '{fm['enforcement']}' (expected soft|hard)"
            )

    playbooks_dir = kit_root / "playbooks"
    for pb_file in sorted(playbooks_dir.glob("*.md")) if playbooks_dir.is_dir() else []:
        fm = extract_frontmatter(pb_file.read_text(encoding="utf-8"))
        for key in ("type", "id", "title", "audience", "read_when"):
            if not fm.get(key):
                errors.append(f"{pb_file.relative_to(kit_root)} missing frontmatter key '{key}'")
        if fm.get("type") and fm["type"] != "playbook":
            errors.append(
                f"{pb_file.relative_to(kit_root)} invalid type '{fm['type']}' (expected playbook)"
            )
        if fm.get("id") and fm["id"] != pb_file.stem:
            errors.append(f"{pb_file.relative_to(kit_root)} id {fm['id']!r} must equal the file name {pb_file.stem!r}")

    skills_dir = kit_root / "skills"
    skill_files = sorted(skills_dir.glob("*/SKILL.md"))
    if not skill_files:
        errors.append("No skills/*/SKILL.md files found")
    for s_file in skill_files:
        fm = extract_frontmatter(s_file.read_text(encoding="utf-8"))
        for key in ("type", "name", "description", "audience"):
            if not fm.get(key):
                errors.append(f"{s_file.relative_to(kit_root)} missing frontmatter key '{key}'")
        if fm.get("type") and fm["type"] != "skill":
            errors.append(
                f"{s_file.relative_to(kit_root)} invalid type '{fm['type']}' (expected skill)"
            )
    return errors


def check_python_compile(kit_root: Path) -> list[str]:
    errors: list[str] = []
    for folder in ("templates", "scripts", "tests", "adapters"):
        base = kit_root / folder
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            try:
                py_compile.compile(str(py_file), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"py_compile failed for {py_file.relative_to(kit_root)}: {exc}")
    return errors


REQUIRED_SCHEMAS = ("findings.schema.json", "verdict.schema.json", "runner-attestation.schema.json")


def check_schemas(kit_root: Path) -> list[str]:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verifystack import jsonschema_lite

    errors: list[str] = []
    schemas_dir = kit_root / "schemas"
    for name in REQUIRED_SCHEMAS:
        if not (schemas_dir / name).is_file():
            errors.append(f"schemas/{name} is missing")
    for schema_file in sorted(schemas_dir.glob("*.json")) if schemas_dir.is_dir() else []:
        try:
            jsonschema_lite.load_schema(schema_file)
        except jsonschema_lite.SchemaError as exc:
            errors.append(f"{schema_file.relative_to(kit_root)}: {exc}")
    return errors


ADAPTER_TOOLS = ("claude-code", "codex", "grok-build", "antigravity")
ADAPTER_HOOK_FILE = {"claude-code": "settings.hooks.json"}
VERIFIER_AGENT = "verifystack-verifier"


def _hook_commands(node: object) -> list[dict]:
    """Every handler object (a dict with a 'command') anywhere in a hooks config."""
    found: list[dict] = []
    if isinstance(node, dict):
        if isinstance(node.get("command"), str):
            found.append(node)
        for value in node.values():
            found.extend(_hook_commands(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_hook_commands(value))
    return found


def _agent_description(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".md":
        return extract_frontmatter(text).get("description", "")
    match = re.search(r'^description\s*=\s*"""(.*?)"""', text, re.MULTILINE | re.DOTALL)
    return match.group(1) if match else ""


def check_adapters(kit_root: Path) -> list[str]:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verifystack import runner, verdict

    base = kit_root / "adapters"
    if not base.is_dir():
        return ["adapters/ directory is missing"]
    errors: list[str] = []
    for name in ("README.md", "stop_hook.py"):
        if not (base / name).is_file():
            errors.append(f"adapters/{name} is missing")
    extra = sorted(p.name for p in base.iterdir() if p.is_dir() and p.name not in ADAPTER_TOOLS and p.name != "__pycache__")
    if extra:
        errors.append(f"adapters/ has unexpected tool directories {extra} (tools: {list(ADAPTER_TOOLS)})")
    for tool in ADAPTER_TOOLS:
        tdir = base / tool
        rel = f"adapters/{tool}"
        if not tdir.is_dir():
            errors.append(f"{rel}/ is missing")
            continue
        if not (tdir / "README.md").is_file():
            errors.append(f"{rel}/README.md is missing")
        try:
            cfg = runner.parse_runner(json.loads((tdir / "runner.json").read_text(encoding="utf-8")))
            if cfg.tool != tool:
                errors.append(f"{rel}/runner.json tool {cfg.tool!r} != {tool!r}")
        except (OSError, ValueError) as exc:
            errors.append(f"{rel}/runner.json unreadable: {exc}")
        except verdict.ConfigError as exc:
            errors.append(f"{rel}/runner.json invalid: {exc.message}")
        hook_name = ADAPTER_HOOK_FILE.get(tool, "hooks.json")
        try:
            handlers = _hook_commands(json.loads((tdir / hook_name).read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            errors.append(f"{rel}/{hook_name} unreadable: {exc}")
            handlers = []
        if not handlers:
            errors.append(f"{rel}/{hook_name} defines no hook command")
        for h in handlers:
            cmd = h["command"]
            if "stop_hook.py" not in cmd or f"--tool {tool}" not in cmd:
                errors.append(f"{rel}/{hook_name}: command must run stop_hook.py --tool {tool}")
            if "--block" in cmd:
                errors.append(f"{rel}/{hook_name}: end-of-turn hooks are non-blocking by default (D7); --block is opt-in")
            if tool == "grok-build" and h.get("failClosed") is not True:
                errors.append(f"{rel}/{hook_name}: every Grok Build hook must set failClosed: true (D6)")
        agents = sorted(p for p in (tdir / "agents").glob("*") if p.is_file()) if (tdir / "agents").is_dir() else []
        names = [p.stem for p in agents]
        if names != [VERIFIER_AGENT]:
            errors.append(f"{rel}/agents must define only {VERIFIER_AGENT} (D8), found {names}")
        for agent in agents:
            desc = _agent_description(agent)
            if "Use when" not in desc or "Do NOT use for" not in desc:
                errors.append(f"{rel}/agents/{agent.name}: description needs 'Use when ... / Do NOT use for ...' (D8)")
    return errors


def validate_kit(kit_root: Path) -> tuple[bool, list[str]]:
    errors: list[str] = []
    errors.extend(check_router_budget(kit_root))
    errors.extend(check_markdown_links(kit_root))
    errors.extend(check_orphan_skills(kit_root))
    errors.extend(check_script_references(kit_root))
    errors.extend(check_profiles(kit_root))
    errors.extend(check_profile_hashes(kit_root))
    errors.extend(check_native_orchestration(kit_root))
    errors.extend(check_no_hardcoded_models(kit_root))
    errors.extend(check_frontmatter_schemas(kit_root))
    errors.extend(check_python_compile(kit_root))
    errors.extend(check_schemas(kit_root))
    errors.extend(check_adapters(kit_root))
    return len(errors) == 0, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate verifystack integrity")
    parser.add_argument(
        "--kit-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Path to verifystack root directory",
    )
    args = parser.parse_args(argv)

    root = args.kit_root.resolve()
    ok, errors = validate_kit(root)
    if ok:
        print(f"[PASS] verifystack integrity verified cleanly at {root}")
        return 0
    print(f"[FAIL] verifystack validation found {len(errors)} error(s):")
    for err in errors:
        print(f"  - {err}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
