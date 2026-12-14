#!/usr/bin/env python3
"""Build a tiny trial repository to exercise the Antigravity adapter on your own machine.

    python3 adapters/antigravity/trial_repo.py TARGET [--seeded-defect] [--model SLUG]

Run it from a verifyrig checkout (Windows: `py -3`). It never touches an existing
directory: TARGET must not exist or must be empty. It creates a small Python project with
unit tests, commits a baseline that already has verifyrig installed (profile antigravity,
skills in `.agents/skills`, the verifier subagent in `.agents/agents/`, the Stop hook in
`.agents/hooks.json`, `verdict.runner` from `adapters/antigravity/runner.json`), then stages
one bug-fix change so there is a diff to verify. With `--seeded-defect` the staged fix also
carries a real defect that no test covers (it sorts the caller's list in place, though the
docstring promises not to), so a good verifier should report a CONFIRMED finding.

`--model SLUG` sets the model of every tier in the trial's `.verifyrig/profile.yaml`
(slugs: `agy models`); without it the profile's own slugs are used. Nothing here calls `agy`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

KIT = Path(__file__).resolve().parents[2]

STATS_BASE = '''"""Tiny statistics helpers."""


def mean(values):
    """Arithmetic mean of a non-empty list."""
    if not values:
        raise ValueError("mean of empty list")
    return sum(values) / len(values)


def median(values):
    """Median of a non-empty list; does not modify its input."""
    if not values:
        raise ValueError("median of empty list")
    ordered = sorted(values)
    return ordered[len(ordered) // 2]
'''

STATS_FIXED = STATS_BASE.replace(
    "    return ordered[len(ordered) // 2]\n",
    "    mid = len(ordered) // 2\n    if len(ordered) % 2:\n        return ordered[mid]\n"
    "    return (ordered[mid - 1] + ordered[mid]) / 2\n",
)

# Looks like the same fix, but sorts the caller's list in place (the docstring says it must not).
STATS_SEEDED = STATS_FIXED.replace("    ordered = sorted(values)\n", "    values.sort()\n    ordered = values\n")

TESTS_BASE = '''import unittest

from calc.stats import mean, median


class StatsTest(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3]), 2)

    def test_mean_empty(self):
        with self.assertRaises(ValueError):
            mean([])

    def test_median_odd(self):
        self.assertEqual(median([3, 1, 2]), 2)


if __name__ == "__main__":
    unittest.main()
'''

TESTS_FIXED = TESTS_BASE.replace(
    "\n\nif __name__",
    "\n    def test_median_even(self):\n        self.assertEqual(median([4, 1, 3, 2]), 2.5)\n\n\nif __name__",
)


def run(argv: List[str], cwd: Path) -> str:
    proc = subprocess.run(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True)
    out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    if proc.returncode != 0:
        raise SystemExit(f"trial_repo: {' '.join(argv)} failed ({proc.returncode}):\n{out}")
    return out


def put(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    put(path, text)


def set_models(profile: Path, slug: str) -> None:
    """Pin every tier to one slug. A slug that already ends in an effort (`...-medium`) carries it, and agy
    rejects a different `--effort` next to it, so the tiers' own efforts are dropped (the runner follows the slug)."""
    text = profile.read_text(encoding="utf-8")
    carries_effort = re.search(r"-(low|medium|high|xhigh|max)$", slug) is not None
    pattern = r"(?m)^(  (?:light|standard|high): \{model: )[^,}]+(, effort: [^}]+)?\}"

    def pin(match: "re.Match[str]") -> str:
        effort = "" if carries_effort else (match.group(2) or "")
        return f"{match.group(1)}{slug}{effort}}}"

    new, count = re.subn(pattern, pin, text)
    if count != 3:
        raise SystemExit(f"trial_repo: expected 3 tiers in {profile}, found {count}")
    put(profile, new)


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

    run([py, str(init), "--target", str(target), "--profile", "antigravity",
         "--skills-dir", ".agents/skills", "--write-gates"], KIT)
    vr = target / ".verifyrig"
    if model:
        set_models(vr / "profile.yaml", model)
    adapter = vr / "adapters" / "antigravity"
    (target / ".agents" / "agents").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(adapter / "agents" / "verifyrig-verifier.md", target / ".agents" / "agents" / "verifyrig-verifier.md")
    shutil.copyfile(adapter / "hooks.json", target / ".agents" / "hooks.json")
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
    parser.add_argument("--model", default="", help="model slug (agy models) for every tier of the trial profile")
    args = parser.parse_args(argv)
    info = build(args.target.resolve(), args.seeded_defect, args.model)
    py = info["py"]
    print(f"trial repo ready: {info['target']} ({'seeded defect' if args.seeded_defect else 'clean fix'} staged)")
    print("next, from that directory:")
    print(f"  {py} .verifyrig/scripts/vr.py gate --full")
    print(f"  {py} .verifyrig/scripts/vr.py review --runner --author-tool antigravity "
          "--author-model <the model you used> --author-tier standard --author-effort <its effort>")
    print(f"  {py} .verifyrig/scripts/vr.py verdict check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
