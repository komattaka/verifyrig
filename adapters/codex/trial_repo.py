#!/usr/bin/env python3
"""Build a tiny trial repository to exercise the Codex adapter against the real `codex` CLI.

    python3 adapters/codex/trial_repo.py TARGET [--seeded-defect] [--model SLUG]

Run it from a verifyrig checkout (Windows: `py -3`). It never touches an existing
directory: TARGET must not exist or must be empty. It creates a small Python project with
unit tests, commits a baseline that already has verifyrig installed (profile codex,
skills in `.agents/skills`, the verifier subagent in `.codex/agents/`, the Stop hook in
`.codex/hooks.json`, `verdict.runner` from `adapters/codex/runner.json`), then stages one
bug-fix change so there is a diff to verify. With `--seeded-defect` the staged fix also
carries a real defect that no test covers (it sorts the caller's list in place, though the
docstring promises not to), so a good verifier should report a CONFIRMED finding.

`--model SLUG` sets the model of every tier in the trial's `.verifyrig/profile.yaml`
(slugs: `codex debug models`); without it the profile's own slugs are used. Nothing here
calls `codex`. The project fixtures are shared with `adapters/antigravity/trial_repo.py`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from typing import Dict, List

HERE = Path(__file__).resolve().parent
KIT = HERE.parents[1]

# adapters/antigravity/trial_repo.py: fixtures and git helpers. Loaded by path under its own module
# name, because both adapters ship a file called trial_repo.py.
_spec = importlib.util.spec_from_file_location("_vs_antigravity_trial_repo", HERE.parent / "antigravity" / "trial_repo.py")
if _spec is None or _spec.loader is None:  # pragma: no cover
    raise SystemExit("trial_repo: adapters/antigravity/trial_repo.py is missing")
_shared = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _shared
_spec.loader.exec_module(_shared)

STATS_BASE, STATS_FIXED, STATS_SEEDED = _shared.STATS_BASE, _shared.STATS_FIXED, _shared.STATS_SEEDED
TESTS_BASE, TESTS_FIXED = _shared.TESTS_BASE, _shared.TESTS_FIXED
run, put, write, set_models = _shared.run, _shared.put, _shared.write, _shared.set_models


def build(target: Path, seeded_defect: bool, model: str = "") -> Dict[str, str]:
    if target.exists() and any(target.iterdir()):
        raise SystemExit(f"trial_repo: {target} exists and is not empty; choose a new path")
    init = KIT / "scripts" / "init_project.py"
    if not init.is_file():
        raise SystemExit(f"trial_repo: {init} not found; run this script from a verifyrig checkout")
    target.mkdir(parents=True, exist_ok=True)
    py = sys.executable

    write(target, "calc/__init__.py", "")
    write(target, "calc/stats.py", STATS_BASE)
    write(target, "tests/__init__.py", "")
    write(target, "tests/test_stats.py", TESTS_BASE)
    write(target, ".gitignore", "__pycache__/\n*.pyc\n")
    run(["git", "init", "-q", "-b", "main"], target)
    run(["git", "config", "user.name", "verifyrig-trial"], target)
    run(["git", "config", "user.email", "trial@example.invalid"], target)

    run([py, str(init), "--target", str(target), "--profile", "codex",
         "--skills-dir", ".agents/skills", "--write-gates"], KIT)
    vr = target / ".verifyrig"
    if model:
        set_models(vr / "profile.yaml", model)
    adapter = vr / "adapters" / "codex"
    (target / ".codex" / "agents").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(adapter / "agents" / "verifyrig-verifier.toml", target / ".codex" / "agents" / "verifyrig-verifier.toml")
    shutil.copyfile(adapter / "hooks.json", target / ".codex" / "hooks.json")
    gates_path = vr / "gates.json"
    gates = json.loads(gates_path.read_text(encoding="utf-8-sig"))
    gates.setdefault("verdict", {})["runner"] = json.loads((adapter / "runner.json").read_text(encoding="utf-8"))
    put(gates_path, json.dumps(gates, indent=2) + "\n")

    run(["git", "add", "-A"], target)
    run(["git", "commit", "-q", "-m", "baseline: stats helpers with verifyrig installed"], target)

    write(target, "calc/stats.py", STATS_SEEDED if seeded_defect else STATS_FIXED)
    write(target, "tests/test_stats.py", TESTS_FIXED)
    run(["git", "add", "calc", "tests"], target)
    return {"target": str(target), "py": "python3" if sys.platform != "win32" else "py -3"}


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("target", type=Path)
    parser.add_argument("--seeded-defect", action="store_true", help="the staged fix also sorts the input in place")
    parser.add_argument("--model", default="", help="model slug (codex debug models) for every tier of the trial profile")
    args = parser.parse_args(argv)
    info = build(args.target.resolve(), args.seeded_defect, args.model)
    py = info["py"]
    print(f"trial repo ready: {info['target']} ({'seeded defect' if args.seeded_defect else 'clean fix'} staged)")
    print("next, from that directory:")
    print(f"  {py} .verifyrig/scripts/vr.py gate --full")
    print(f"  {py} .verifyrig/scripts/vr.py review --runner --author-tool claude-code "
          "--author-model <the model you used> --author-tier standard --author-effort <its effort>")
    print(f"  {py} .verifyrig/scripts/vr.py verdict check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
