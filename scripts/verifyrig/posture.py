"""Repository posture selection and drift review (design v0.10).

Determines an initial `Visibility x Posture` preset from repository signals,
validates `gates.json["posture"]`, detects scale/risk/cadence/over-cost drift
non-blockingly in `vr status` / `vr posture check`, and records human-approved
reviews via `vr posture review`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import findings, patchid, verdict

PRESETS = ("minimal", "balanced", "strict")
VISIBILITIES = ("local", "shared")
POSTURE_KEYS = (
    "visibility",
    "preset",
    "routing_enabled",
    "post_commit_enabled",
    "created_at",
    "reviewed_at",
    "baseline",
    "review_after_days",
    "review_after_commits",
)
BASELINE_KEYS = ("source_files", "risk_paths", "commit_count")
PRESET_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "minimal": {
        "severity_policy": "balanced",
        "routing_enabled": False,
        "post_commit_enabled": False,
        "review_after_days": 14,
        "review_after_commits": 25,
    },
    "balanced": {
        "severity_policy": "balanced",
        "routing_enabled": False,
        "post_commit_enabled": False,
        "review_after_days": 30,
        "review_after_commits": 50,
    },
    "strict": {
        "severity_policy": "strict",
        "routing_enabled": True,
        "post_commit_enabled": True,
        "review_after_days": 60,
        "review_after_commits": 100,
    },
}
SOURCE_EXTENSIONS = frozenset((
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs",
    ".cpp", ".c", ".h", ".swift", ".sql",
))
SKIP_DIRS = frozenset((
    ".git", ".verifyrig", "node_modules", ".next", ".venv", "venv",
    "__pycache__", "dist", "build", "target", ".tox", ".mypy_cache", ".pytest_cache",
))
RISK_PATH_RE = re.compile(
    r"(?:^|/)(?:auth|authn|authz|oauth|jwt|session|security|crypto|secret|secrets|"
    r"billing|payment|payments|checkout|stripe|migrations?|schema(?:\.[^/]+)?|"
    r"permissions?|rbac|acl)(?:[/_.-]|$)",
    re.IGNORECASE,
)
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_RISK_LIMIT = 20


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def _format_utc(dt: datetime.datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).replace(microsecond=0).strftime(_UTC_FORMAT)


def _parse_utc(value: object, key: str) -> datetime.datetime:
    if not isinstance(value, str) or not value.strip():
        raise verdict.ConfigError(f"gates.json posture.{key} must be a UTC timestamp string (YYYY-MM-DDTHH:MM:SSZ)")
    try:
        return datetime.datetime.strptime(value, _UTC_FORMAT).replace(tzinfo=datetime.timezone.utc)
    except ValueError as exc:
        raise verdict.ConfigError(
            f"gates.json posture.{key} must match YYYY-MM-DDTHH:MM:SSZ, got {value!r}"
        ) from exc


def _git_stdout(repo_root: Path, *args: str) -> Optional[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def scan_repository(repo_root: Path, *, max_entries: int = 5000) -> Dict[str, Any]:
    """Deterministically scan repository scale, risk paths, git history size, and CI presence."""
    root = Path(repo_root).resolve()
    source_files = 0
    risk_paths: List[str] = []
    truncated = False
    seen_entries = 0

    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        here = Path(dirpath)
        kept: List[str] = []
        for name in sorted(dirnames):
            if name in SKIP_DIRS or (here / name).is_symlink():
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            seen_entries += 1
            if seen_entries > max_entries:
                truncated = True
                break
            path = here / name
            if path.is_symlink():
                continue
            rel = path.relative_to(root).as_posix()
            if path.suffix.lower() in SOURCE_EXTENSIONS:
                source_files += 1
            if RISK_PATH_RE.search(rel) and len(risk_paths) < _RISK_LIMIT:
                risk_paths.append(rel)
        if truncated:
            break

    risk_paths.sort()
    raw_count = _git_stdout(root, "rev-list", "--count", "HEAD")
    commit_count = int(raw_count.strip()) if raw_count and raw_count.strip().isdigit() else 0
    raw_authors = _git_stdout(root, "log", "-n", "200", "--format=%ae")
    contributors = {ln.strip().lower() for ln in (raw_authors or "").splitlines() if ln.strip()}
    ci_dir = root / ".github" / "workflows"
    has_ci = ci_dir.is_dir() and any(ci_dir.glob("*.y*ml"))
    return {
        "source_files": source_files,
        "risk_paths": risk_paths,
        "truncated": truncated,
        "commit_count": commit_count,
        "contributor_count": len(contributors),
        "has_ci": has_ci,
    }


def recommend_posture(scan: Dict[str, Any], *, local: bool = False) -> Tuple[str, List[str]]:
    """Recommend `minimal`, `balanced`, or `strict` from measured repository signals."""
    src = int(scan.get("source_files") or 0)
    risks = list(scan.get("risk_paths") or [])
    commits = int(scan.get("commit_count") or 0)
    contribs = int(scan.get("contributor_count") or 0)
    has_ci = bool(scan.get("has_ci"))

    reasons: List[str] = []
    if not local and len(risks) >= 3 and (src >= 80 or contribs >= 3):
        reasons.append(f"{len(risks)} risk-sensitive path(s) detected")
        if src >= 80:
            reasons.append(f"{src} source files (>= 80)")
        if contribs >= 3:
            reasons.append(f"{contribs} contributors (>= 3)")
        return "strict", reasons

    if src >= 20 or len(risks) >= 1 or commits >= 20 or has_ci:
        if src >= 20:
            reasons.append(f"{src} source files (>= 20)")
        if risks:
            reasons.append(f"{len(risks)} risk-sensitive path(s) detected")
        if commits >= 20:
            reasons.append(f"{commits} commits (>= 20)")
        if has_ci:
            reasons.append("existing CI workflow detected")
        if local and len(risks) >= 3 and (src >= 80 or contribs >= 3):
            reasons.append("local visibility caps automatic default at balanced")
        return "balanced", reasons

    reasons.append(
        f"compact repository ({src} source files, {commits} commits, {len(risks)} risk paths, no CI)"
    )
    return "minimal", reasons


def build_posture_config(
    preset: str,
    scan: Dict[str, Any],
    *,
    visibility: str = "shared",
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Build a validated `gates.json['posture']` object."""
    if preset not in PRESETS:
        raise verdict.ConfigError(f"posture preset must be one of {list(PRESETS)}, got {preset!r}")
    if visibility not in VISIBILITIES:
        raise verdict.ConfigError(f"posture visibility must be one of {list(VISIBILITIES)}, got {visibility!r}")
    defaults = PRESET_DEFAULTS[preset]
    stamp = _format_utc(now or _utc_now())
    return {
        "visibility": visibility,
        "preset": preset,
        "routing_enabled": bool(defaults["routing_enabled"]),
        "post_commit_enabled": bool(defaults["post_commit_enabled"]),
        "created_at": stamp,
        "reviewed_at": stamp,
        "baseline": {
            "source_files": int(scan.get("source_files") or 0),
            "risk_paths": sorted(str(p) for p in (scan.get("risk_paths") or [])[:_RISK_LIMIT]),
            "commit_count": int(scan.get("commit_count") or 0),
        },
        "review_after_days": int(defaults["review_after_days"]),
        "review_after_commits": int(defaults["review_after_commits"]),
    }


def render_starter_threat_model(preset: str, visibility: str, risk_paths: Sequence[str]) -> str:
    """Render a concise (~10 line) starter `.verifyrig/threat-model.md`."""
    defended = ", ".join(list(risk_paths)[:5]) if risk_paths else "core business invariants and public interfaces"
    return (
        f"# Threat Model ({preset} / {visibility})\n"
        "\n"
        "- **Trusted**: local developer, configured toolchain, pinned test suite.\n"
        f"- **Defended**: {defended}; data integrity, auth/security boundaries, crash prevention, fail-closed errors.\n"
        "- **Out of scope**: unrequested feature ideas, cosmetic style nits, theoretical dialects outside project inputs.\n"
    )


def _positive_int(value: object, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise verdict.ConfigError(f"gates.json posture.{key} must be a positive integer")
    return value


def _non_negative_int(value: object, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise verdict.ConfigError(f"gates.json posture.{key} must be a non-negative integer")
    return value


def validate_posture(raw: object) -> Dict[str, Any]:
    """Strictly validate a `gates.json['posture']` dict (fail-closed `ConfigError`)."""
    if not isinstance(raw, dict):
        raise verdict.ConfigError("gates.json posture must be an object")
    unknown = sorted(str(k) for k in raw if k not in POSTURE_KEYS)
    if unknown:
        raise verdict.ConfigError(f"gates.json posture has unknown key(s) {unknown} (allowed: {list(POSTURE_KEYS)})")
    missing = [k for k in POSTURE_KEYS if k not in raw]
    if missing:
        raise verdict.ConfigError(f"gates.json posture is missing required key(s): {missing}")
    visibility = raw["visibility"]
    if visibility not in VISIBILITIES:
        raise verdict.ConfigError(f"gates.json posture.visibility must be one of {list(VISIBILITIES)}, got {visibility!r}")
    preset = raw["preset"]
    if preset not in PRESETS:
        raise verdict.ConfigError(f"gates.json posture.preset must be one of {list(PRESETS)}, got {preset!r}")
    for key in ("routing_enabled", "post_commit_enabled"):
        if not isinstance(raw[key], bool):
            raise verdict.ConfigError(f"gates.json posture.{key} must be a boolean")
    _parse_utc(raw["created_at"], "created_at")
    _parse_utc(raw["reviewed_at"], "reviewed_at")
    base = raw["baseline"]
    if not isinstance(base, dict) or set(base) != set(BASELINE_KEYS):
        raise verdict.ConfigError(f"gates.json posture.baseline must have keys {list(BASELINE_KEYS)}")
    _non_negative_int(base["source_files"], "baseline.source_files")
    _non_negative_int(base["commit_count"], "baseline.commit_count")
    risks = base["risk_paths"]
    if not isinstance(risks, list) or not all(isinstance(p, str) and p.strip() for p in risks):
        raise verdict.ConfigError("gates.json posture.baseline.risk_paths must be a list of non-empty strings")
    _positive_int(raw["review_after_days"], "review_after_days")
    _positive_int(raw["review_after_commits"], "review_after_commits")
    return dict(raw)


def _read_gates_json(repo_root: Path) -> Dict[str, Any]:
    path = repo_root / patchid.GATES_RELPATH
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"), parse_constant=findings._reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise verdict.ConfigError(f"{patchid.GATES_RELPATH.as_posix()} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise verdict.ConfigError(f"{patchid.GATES_RELPATH.as_posix()} must be a JSON object")
    return data


def load_posture(repo_root: Path) -> Optional[Dict[str, Any]]:
    """Load and validate `gates.json['posture']`, or return None when absent."""
    data = _read_gates_json(repo_root)
    raw = data.get("posture")
    if raw is None:
        return None
    return validate_posture(raw)


def _count_over_cost(repo_root: Path, reviewed_at: datetime.datetime) -> Tuple[int, int]:
    """Count FAIL verdicts and timeout INCONCLUSIVE verdicts recorded at or after `reviewed_at`."""
    vdir = repo_root / verdict.VERDICTS_DIR
    if not vdir.is_dir():
        return 0, 0
    fails = 0
    timeouts = 0
    for path in sorted(vdir.glob("*.json")):
        if path.name.endswith(".runner.json"):
            continue
        try:
            doc = json.loads(path.read_bytes().decode("utf-8-sig"), parse_constant=findings._reject_constant)
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        created_raw = doc.get("created_at")
        if not isinstance(created_raw, str):
            continue
        try:
            created = datetime.datetime.strptime(created_raw, _UTC_FORMAT).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        if created < reviewed_at:
            continue
        if doc.get("verdict") == "FAIL":
            fails += 1
        elif doc.get("verdict") == "INCONCLUSIVE":
            runner_rec = doc.get("runner")
            if isinstance(runner_rec, dict) and runner_rec.get("status") == "timeout":
                timeouts += 1
    return fails, timeouts


def check_drift(repo_root: Path, *, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """Check whether the repository has drifted from its recorded posture baseline."""
    data = _read_gates_json(repo_root)
    raw = data.get("posture")
    if raw is None:
        return {
            "configured": False,
            "needs_review": False,
            "triggers": [],
            "posture": None,
            "current": None,
        }
    cfg = validate_posture(raw)
    current = scan_repository(repo_root)
    baseline = cfg["baseline"]
    verdict_sec = data.get("verdict") if isinstance(data.get("verdict"), dict) else {}
    hrp = verdict_sec.get("high_risk_paths") if isinstance(verdict_sec.get("high_risk_paths"), list) else []
    high_risk = [p for p in hrp if isinstance(p, str)]
    triggers: List[Dict[str, str]] = []

    base_files = int(baseline["source_files"])
    cur_files = int(current["source_files"])
    if (base_files == 0 and cur_files >= 20) or (
        base_files > 0 and cur_files >= max(int(base_files * 2.5), base_files + 15)
    ):
        triggers.append({
            "kind": "scale_growth",
            "direction": "strengthen",
            "detail": f"source files grew from {base_files} to {cur_files}",
        })

    base_risks = set(baseline["risk_paths"])
    new_risks = [
        p for p in current["risk_paths"]
        if p not in base_risks and not any(patchid.glob_match(p, pat) for pat in high_risk)
    ]
    if new_risks:
        shown = ", ".join(new_risks[:5]) + (" ..." if len(new_risks) > 5 else "")
        triggers.append({
            "kind": "new_risk_paths",
            "direction": "strengthen",
            "detail": f"new risk-sensitive path(s) not covered by baseline/high_risk_paths: {shown}",
        })

    reviewed_dt = _parse_utc(cfg["reviewed_at"], "reviewed_at")
    eval_now = (now or _utc_now()).astimezone(datetime.timezone.utc)
    elapsed_days = (eval_now - reviewed_dt).days
    commit_delta = int(current["commit_count"]) - int(baseline["commit_count"])
    if elapsed_days >= int(cfg["review_after_days"]) or commit_delta >= int(cfg["review_after_commits"]):
        triggers.append({
            "kind": "cadence_due",
            "direction": "periodic",
            "detail": (
                f"{elapsed_days} day(s) / {max(commit_delta, 0)} commit(s) since last review "
                f"(threshold: {cfg['review_after_days']}d / {cfg['review_after_commits']} commits)"
            ),
        })

    if cfg["preset"] != "minimal":
        fails, timeouts = _count_over_cost(repo_root, reviewed_dt)
        if fails >= 3 or timeouts >= 2:
            triggers.append({
                "kind": "over_cost",
                "direction": "simplify",
                "detail": f"{fails} FAIL verdict(s) and {timeouts} timeout(s) since {cfg['reviewed_at']}",
            })

    return {
        "configured": True,
        "needs_review": bool(triggers),
        "triggers": triggers,
        "posture": cfg,
        "current": current,
    }


def record_review(
    repo_root: Path,
    *,
    preset: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Update `reviewed_at`, `baseline`, and optional `preset` in `.verifyrig/gates.json` atomically."""
    gates_path = repo_root / patchid.GATES_RELPATH
    if not gates_path.is_file():
        raise verdict.ConfigError(f"{patchid.GATES_RELPATH.as_posix()} does not exist")
    data = _read_gates_json(repo_root)
    if data.get("posture") is None:
        raise verdict.ConfigError(
            "gates.json has no 'posture' section",
            "initialize posture with `python scripts/init_project.py --posture auto --write-gates`",
        )
    cfg = validate_posture(data["posture"])
    current = scan_repository(repo_root)
    stamp = _format_utc(now or _utc_now())
    if preset is not None:
        if preset not in PRESETS:
            raise verdict.ConfigError(f"posture preset must be one of {list(PRESETS)}, got {preset!r}")
        defaults = PRESET_DEFAULTS[preset]
        cfg["preset"] = preset
        cfg["routing_enabled"] = bool(defaults["routing_enabled"])
        cfg["post_commit_enabled"] = bool(defaults["post_commit_enabled"])
        cfg["review_after_days"] = int(defaults["review_after_days"])
        cfg["review_after_commits"] = int(defaults["review_after_commits"])
        vsec = dict(data.get("verdict")) if isinstance(data.get("verdict"), dict) else {}
        vsec["severity_policy"] = defaults["severity_policy"]
        data["verdict"] = vsec
    cfg["reviewed_at"] = stamp
    cfg["baseline"] = {
        "source_files": int(current["source_files"]),
        "risk_paths": sorted(str(p) for p in current["risk_paths"][:_RISK_LIMIT]),
        "commit_count": int(current["commit_count"]),
    }
    data["posture"] = cfg
    tmp = gates_path.with_name(gates_path.name + ".tmp")
    payload = json.dumps(data, indent=2, allow_nan=False) + "\n"
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(payload)
    os.replace(str(tmp), str(gates_path))
    return cfg


def run(cwd: Path, args: argparse.Namespace) -> int:
    """Dispatch `vr posture check|review`."""
    as_json = bool(getattr(args, "json", False))
    try:
        root = patchid.repo_toplevel(cwd)
        if args.posture_command == "check":
            report = check_drift(root)
            if as_json:
                print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
                return 0
            if not report["configured"]:
                print("posture: not configured (no 'posture' section in .verifyrig/gates.json)")
                return 0
            p = report["posture"]
            status_word = "review due" if report["needs_review"] else "ok"
            print(f"posture: {p['preset']} ({p['visibility']}) — {status_word}")
            print(
                f"  features (configured): routing={'on' if p['routing_enabled'] else 'off'}, "
                f"post-commit={'on' if p['post_commit_enabled'] else 'off'}"
            )
            inactive: List[str] = []
            if p["routing_enabled"] and not (root / patchid.TELEMETRY_STORE).is_file():
                inactive.append("routing (no routing.jsonl yet)")
            if p["post_commit_enabled"]:
                try:
                    from . import hooks

                    pc_installed = hooks.is_post_commit_shim(hooks.hooks_dir(root) / "post-commit")
                except Exception:  # noqa: BLE001 - informational hint only
                    pc_installed = False
                if not pc_installed:
                    inactive.append("post-commit (install via vr hooks install --post-commit)")
            if inactive:
                print(f"  note: configured feature(s) not yet active locally: {', '.join(inactive)}")
            for trig in report["triggers"]:
                print(f"  - [{trig['kind']} / {trig['direction']}] {trig['detail']}")
            return 0
        updated = record_review(root, preset=getattr(args, "preset", None))
    except (patchid.PatchIdError, verdict.ConfigError) as exc:
        sys.stderr.write(f"vr posture: config error: {getattr(exc, 'message', exc)}\n")
        hint = getattr(exc, "hint", "")
        if hint:
            sys.stderr.write(f"vr posture: hint: {hint}\n")
        return verdict.EXIT_CONFIG

    if as_json:
        print(json.dumps(updated, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(
            f"posture: reviewed {updated['preset']} ({updated['visibility']}) "
            f"at {updated['reviewed_at']} "
            f"(baseline: {updated['baseline']['source_files']} source files, "
            f"{updated['baseline']['commit_count']} commits)"
        )
        try:
            data = _read_gates_json(root)
            vsec = data.get("verdict") if isinstance(data.get("verdict"), dict) else {}
            hrp = [x for x in (vsec.get("high_risk_paths") or []) if isinstance(x, str)]
            uncovered = [
                rp for rp in updated["baseline"]["risk_paths"]
                if not any(patchid.glob_match(rp, pat) for pat in hrp)
            ]
            if uncovered:
                shown = ", ".join(uncovered[:5]) + (" ..." if len(uncovered) > 5 else "")
                print(f"  note: risk path(s) not in verdict.high_risk_paths (review manually): {shown}")
        except verdict.ConfigError:
            pass
    return 0
