#!/usr/bin/env python3
"""
Deterministic Pre-Flight Impact & Ledger Analyzer for verifyrig (stdlib only).

Replaces repetitive manual grep + ledger-scan turns with a sub-second CLI report:
1. Detects shared hub contracts (`HUB_TOUCHED`) and recommends `feature-light` vs `feature-planned`.
2. Finds reverse references / callers (capped at 20) and candidate test files.
3. Extracts Active `D-XXX` decisions from `docs/decisions/decision-ledger.md` prioritized by relevance.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
if __name__ == "__main__":
    sys.dont_write_bytecode = True
import time
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git",
    ".verifyrig",
    "node_modules",
    ".next",
    ".next-gate",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
    "datasets",
    "job_artifacts",
    "public",
    "vendor",
    "third_party",
}
MAX_SCAN_BYTES = 512 * 1024

SCAN_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx"}

HUB_BASENAMES = {
    "AGENTS.md",
    "CLAUDE.md",
    ".cursorrules",
    "package.json",
    "package-lock.json",
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "tsconfig.json",
    "go.mod",
    "Cargo.toml",
    "main.py",
    "types.ts",
    "models.py",
    "quality_gate.py",
    "regression_gate.py",
    "run-pre-commit.py",
    "run-pre-push.py",
    "verify.py",
}

HUB_PATH_KEYWORDS = (
    ".github/workflows/",
    "services/eval/amt_eval/",
    "eval/baseline.json",
    "schema",
    "openapi",
    "router",
)

GENERIC_STEMS = {"index", "main", "types", "models", "utils", "helpers", "__init__", "page", "layout"}

TABLE_ROW_RE = re.compile(
    r"^\|\s*(D-\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$"
)
HEADING_DECISION_RE = re.compile(r"^#{2,4}\s+(D-\d+)[：:\s]+(.+)$")


def _normalize_rel(repo_root: Path, raw_target: str) -> str:
    candidate = Path(raw_target)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return candidate.as_posix()
    return candidate.as_posix().lstrip("./")


def detect_hub_touches(target_rels: list[str]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    for rel in target_rels:
        p = Path(rel)
        low = rel.lower()
        if p.name in HUB_BASENAMES:
            reasons.append(f"{rel} (hub file `{p.name}`)")
            continue
        matched_kw = next((kw for kw in HUB_PATH_KEYWORDS if kw in low), None)
        if matched_kw:
            reasons.append(f"{rel} (matches `{matched_kw}`)")
    return bool(reasons), reasons


def _is_test_file(rel: str) -> bool:
    p = Path(rel)
    low = rel.lower()
    name = p.name.lower()
    return (
        "/tests/" in f"/{low}"
        or "/test/" in f"/{low}"
        or name.startswith("test_")
        or ".test." in name
        or ".spec." in name
        or ("/scripts/" in f"/{low}" and ("e2e" in name or name.startswith("test_")))
    )


def _iter_source_files(repo_root: Path) -> list[tuple[str, Path]]:
    results: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        rel_dir = Path(dirpath).relative_to(repo_root).as_posix()
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in SKIP_DIRS and f"{rel_dir}/{d}".lstrip("./") not in SKIP_DIRS
        ]
        for fname in sorted(filenames):
            if ".min." in fname:
                continue
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() in SCAN_EXTENSIONS:
                try:
                    if fpath.stat().st_size <= MAX_SCAN_BYTES:
                        results.append((fpath.relative_to(repo_root).as_posix(), fpath))
                except OSError:
                    continue
    return results


def _build_target_patterns(target_rel: str) -> list[re.Pattern[str]]:
    p = Path(target_rel)
    stem = p.stem
    parent_name = p.parent.name
    patterns: list[re.Pattern[str]] = []

    if stem not in GENERIC_STEMS and len(stem) >= 3:
        patterns.append(re.compile(rf"\b{re.escape(stem)}\b"))
    elif parent_name and parent_name != ".":
        # Match qualified imports/paths like `pipeline.models`, `./types`, `worker-guitar/main.py`
        patterns.append(re.compile(rf"{re.escape(parent_name)}[/\\.]{re.escape(stem)}\b"))
        if stem in ("types", "models"):
            patterns.append(re.compile(rf"['\"](?:\./|\.\./)[^'\"]*{re.escape(stem)}['\"]"))

    if len(p.name) >= 5 and p.stem not in GENERIC_STEMS:
        patterns.append(re.compile(re.escape(p.name)))
    return patterns


def find_references_and_tests(
    repo_root: Path,
    target_rels: list[str],
    max_refs: int = 20,
    max_tests: int = 15,
) -> tuple[list[str], list[str]]:
    target_set = set(target_rels)
    patterns: list[re.Pattern[str]] = []
    for rel in target_rels:
        patterns.extend(_build_target_patterns(rel))

    if not patterns:
        return [], []

    reverse_refs: list[str] = []
    candidate_tests: list[str] = []
    seen_refs: set[str] = set()
    seen_tests: set[str] = set()

    for rel, fpath in _iter_source_files(repo_root):
        if rel in target_set:
            continue
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(pat.search(text) for pat in patterns):
            if _is_test_file(rel):
                if rel not in seen_tests and len(candidate_tests) < max_tests:
                    seen_tests.add(rel)
                    candidate_tests.append(rel)
            else:
                if rel not in seen_refs and len(reverse_refs) < max_refs:
                    seen_refs.add(rel)
                    reverse_refs.append(rel)

    return reverse_refs, candidate_tests


def _is_inactive_status(status: str) -> bool:
    low = status.strip().lower()
    return low.startswith("superseded") or low.startswith("resolved")


def extract_active_decisions(
    repo_root: Path,
    target_rels: list[str],
    max_items: int = 8,
) -> list[dict[str, Any]]:
    candidates = [
        repo_root / "docs" / "decisions" / "decision-ledger.md",
        repo_root / "decision-ledger.md",
    ]
    ledger = next((p for p in candidates if p.is_file()), None)
    if not ledger:
        return []

    text = ledger.read_text(encoding="utf-8", errors="replace")
    parsed: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for line in text.splitlines():
        m = TABLE_ROW_RE.match(line.strip())
        if not m:
            continue
        dec_id, dec_date, summary, status = (g.strip() for g in m.groups())
        if _is_inactive_status(status):
            continue
        seen_ids.add(dec_id)
        parsed.append({"id": dec_id, "date": dec_date, "summary": summary, "status": status})

    if not parsed:
        for line in text.splitlines():
            hm = HEADING_DECISION_RE.match(line.strip())
            if hm:
                dec_id, summary = hm.group(1), hm.group(2).strip()
                if dec_id not in seen_ids:
                    seen_ids.add(dec_id)
                    parsed.append({"id": dec_id, "date": "", "summary": summary, "status": "Active"})

    keywords: set[str] = set()
    for rel in target_rels:
        for token in re.split(r"[/\\._\-]+", rel.lower()):
            if len(token) >= 3 and token not in {"src", "lib", "app", "test", "tests", "tsx", "mjs"}:
                keywords.add(token)

    for entry in parsed:
        haystack = f"{entry['id']} {entry['summary']} {entry['status']}".lower()
        score = sum(1 for kw in keywords if kw in haystack)
        entry["relevance"] = score

    parsed.sort(key=lambda item: (item["relevance"], item["id"]), reverse=True)
    return parsed[:max_items]


def analyze_preflight(repo_root: Path, target_files: list[str]) -> dict[str, Any]:
    t0 = time.perf_counter()
    repo_root = repo_root.resolve()
    target_rels = [_normalize_rel(repo_root, f) for f in target_files if f.strip()]
    hub_touched, hub_reasons = detect_hub_touches(target_rels)
    reverse_refs, candidate_tests = find_references_and_tests(repo_root, target_rels)
    active_decisions = extract_active_decisions(repo_root, target_rels)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return {
        "repo_root": repo_root.as_posix(),
        "targets": target_rels,
        "hub_touched": hub_touched,
        "hub_reasons": hub_reasons,
        "recommended_playbook": "feature-planned" if hub_touched else "feature-light",
        "reverse_references": reverse_refs,
        "candidate_tests": candidate_tests,
        "active_decisions": active_decisions,
        "elapsed_ms": elapsed_ms,
    }


def format_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# verifyrig Pre-Flight Analysis",
        f"- **HUB_TOUCHED**: `{str(report['hub_touched']).lower()}` -> Recommended Playbook: `{report['recommended_playbook']}`",
        f"- **Targets**: {', '.join(f'`{t}`' for t in report['targets']) or 'None'}",
        f"- **Elapsed**: `{report['elapsed_ms']} ms`",
    ]
    if report["hub_reasons"]:
        lines.append("- **Hub Triggers**:")
        for r in report["hub_reasons"]:
            lines.append(f"  - {r}")
    lines.append(f"- **Reverse References ({len(report['reverse_references'])})**:")
    for ref in report["reverse_references"]:
        lines.append(f"  - `{ref}`")
    if not report["reverse_references"]:
        lines.append("  - None")
    lines.append(f"- **Candidate Tests ({len(report['candidate_tests'])})**:")
    for tst in report["candidate_tests"]:
        lines.append(f"  - `{tst}`")
    if not report["candidate_tests"]:
        lines.append("  - None")
    lines.append(f"- **Active Decisions ({len(report['active_decisions'])})**:")
    for dec in report["active_decisions"]:
        lines.append(f"  - `{dec['id']}` (rel={dec['relevance']}, {dec['status']}): {dec['summary']}")
    if not report["active_decisions"]:
        lines.append("  - None")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic pre-flight blast-radius & ledger analyzer")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Repository root path")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("targets", nargs="+", help="Target file paths to inspect")
    args = parser.parse_args(argv)

    report = analyze_preflight(args.repo_root, args.targets)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
