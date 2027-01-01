"""Code-computed verdict bound to one patch-id (design v0.5 §3.1, §3.2, §3.3, §4).

The verifier only emits findings. This module classifies each finding against the
repository (citation in the diff or the evidence paths, line exists, concrete scenario),
then takes the worst case over the §3.1 table: ``FAIL > INCONCLUSIVE > PASS``. Missing
evidence is never a pass, and there is no override.

``vr verdict record`` writes ``.verifyrig/verdicts/<patch-id>.json``.
``vr verdict check`` accepts it only when the file name, ``patch_id`` and the current
patch-id agree, it is schema-valid, recomputing it from the stored inputs gives the stored
result (a hand edit makes it stale), ``gates_sha256`` matches the current ``gates.json``,
the kit version is supported, and the verdict is PASS. A same-patch-id rebase reuses it.
An ``attested_by: vr`` verdict also needs the runner attestation record (D12).
"""

from __future__ import annotations

import datetime
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import KIT_VERSION, decisions, findings, jsonschema_lite, kit_manifest, ladder, patchid, profiles

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = patchid.EXIT_CONFIG

SCHEMA_ID = "verifyrig/verdict@1"
LAYER1_SCHEMA_ID = "verifyrig/layer1@1"
TIERS = ("light", "standard", "high")
TIER_RANK = {t: i for i, t in enumerate(TIERS)}
SEVERITY = {"PASS": 0, "INCONCLUSIVE": 1, "FAIL": 2}
SEVERITY_POLICIES = ("strict", "balanced")
SUPPORTED_KIT = ((0, 11), (0, 10), (0, 9), (0, 8), (0, 5))  # major.minor values whose verdicts this core accepts
VERDICT_CONFIG_KEYS = (
    "enforce_at", "storage", "severity_policy", "high_risk_paths", "small", "evidence_paths", "runner", "base",
    "default_lenses",
)
DEFAULT_SMALL = {"max_files": 1, "max_lines": 40}
VERDICTS_DIR = Path(".verifyrig") / "verdicts"
RUN_DIR = Path(".verifyrig") / "run"


class ConfigError(Exception):
    """Configuration problem: exit 3, never a pass."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


# --------------------------------------------------------------------------- configuration


@dataclass
class VerdictConfig:
    enforce_at: str = "push"
    storage: str = "local"
    severity_policy: str = "strict"
    high_risk_paths: List[str] = field(default_factory=list)
    small_max_files: int = DEFAULT_SMALL["max_files"]
    small_max_lines: int = DEFAULT_SMALL["max_lines"]
    evidence_paths: List[str] = field(default_factory=list)
    default_lenses: List[str] = field(default_factory=list)
    gates_sha256: Optional[str] = None


def _str_list(value: object, key: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"gates.json verdict.{key} must be a list of non-empty strings")
    return [v.strip() for v in value]


def _non_negative_int(value: object, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"gates.json verdict.small.{key} must be a non-negative integer")
    return value


def load_config(repo_root: Path) -> VerdictConfig:
    """The ``verdict`` section of ``.verifyrig/gates.json`` plus its sha256."""
    path = repo_root / patchid.GATES_RELPATH
    cfg = VerdictConfig()
    if not path.is_file():
        return cfg
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"), parse_constant=findings._reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ConfigError(f"{patchid.GATES_RELPATH.as_posix()} is not valid JSON: {exc}") from exc
    cfg.gates_sha256 = hashlib.sha256(raw).hexdigest()
    if not isinstance(data, dict):
        raise ConfigError(f"{patchid.GATES_RELPATH.as_posix()} must be a JSON object")
    section = data.get("verdict")
    if section is None:
        return cfg
    if not isinstance(section, dict):
        raise ConfigError("gates.json 'verdict' must be an object")
    unknown = sorted(str(k) for k in section if k not in VERDICT_CONFIG_KEYS)
    if unknown:
        raise ConfigError(f"gates.json verdict has unknown key(s) {unknown} (allowed: {list(VERDICT_CONFIG_KEYS)})")
    enforce_at = section.get("enforce_at", "push")
    if enforce_at not in ("push", "commit"):
        raise ConfigError("gates.json verdict.enforce_at must be 'push' or 'commit'")
    storage = section.get("storage", "local")
    if storage not in ("local", "committed"):
        raise ConfigError("gates.json verdict.storage must be 'local' or 'committed'")
    severity_policy = section.get("severity_policy", "strict")
    if severity_policy not in SEVERITY_POLICIES:
        raise ConfigError(
            f"gates.json verdict.severity_policy must be one of {list(SEVERITY_POLICIES)}, got {severity_policy!r}"
        )
    cfg.enforce_at, cfg.storage, cfg.severity_policy = enforce_at, storage, severity_policy
    if "high_risk_paths" in section:
        cfg.high_risk_paths = _str_list(section["high_risk_paths"], "high_risk_paths")
    if "evidence_paths" in section:
        cfg.evidence_paths = _str_list(section["evidence_paths"], "evidence_paths")
        for p in cfg.evidence_paths:
            if findings.normalize_path(p) is None:
                raise ConfigError(f"gates.json verdict.evidence_paths entry {p!r} is not a repository-relative path")
    if "default_lenses" in section:
        cfg.default_lenses = _str_list(section["default_lenses"], "default_lenses")
    small = section.get("small", DEFAULT_SMALL)
    if not isinstance(small, dict) or set(small) - set(DEFAULT_SMALL):
        raise ConfigError("gates.json verdict.small must be an object with max_files and max_lines")
    cfg.small_max_files = _non_negative_int(small.get("max_files", DEFAULT_SMALL["max_files"]), "max_files")
    cfg.small_max_lines = _non_negative_int(small.get("max_lines", DEFAULT_SMALL["max_lines"]), "max_lines")
    runner = section.get("runner")
    if runner is not None and not isinstance(runner, dict):  # validated in full by runner.parse_runner
        raise ConfigError("gates.json verdict.runner must be null or an object")
    return cfg


def cross_family_required(repo_root: Path) -> bool:
    """R5: ``roles.verifier.cross_family`` of the installed profile (read with miniyaml).

    No installed profile means the kit default ``false``. An unreadable or invalid profile is a
    configuration error: the core never guesses what the owner meant.
    """
    try:
        profile = profiles.load(repo_root)
    except profiles.ProfileError as exc:
        raise ConfigError(exc.message, exc.hint) from exc
    return profile.cross_family if profile is not None else False


def _family(doc: Dict[str, Any], who: str) -> str:
    """Model family of the author or verifier; a launched verifier's comes from the runner config (D15)."""
    side = doc.get(who) or {}
    runner_rec = doc.get("runner") if isinstance(doc.get("runner"), dict) else {}
    declared = runner_rec.get("model_family") if who == "verifier" and side.get("attested_by") == "vr" else None
    return str(declared or side.get("model_family") or "").strip().lower()


def strength_problems(
    repo_root: Path, doc: Dict[str, Any], launched: Optional[Dict[str, Optional[str]]] = None
) -> List[str]:
    """Why the verifier's actual model and effort are too weak, or unknown (design v0.7 §6, empty: fine).

    The tier labels in a verdict are self-reported. This maps the verifier's (model, effort) through the
    kit default profile's ``verifier_strength`` to a tier rank and requires it at or above
    ``required_tier``; at ``high`` the verifier must also not be lower than the strongest author of any
    round (this one and the earlier failed rounds on the branch) on ``model_order`` and ``effort_order``
    (R4, scope unchanged). Anything unknown, missing or not in the map is a problem (INCONCLUSIVE), never a
    pass. A repository profile may only lower ranks: an added entry or a raised rank is refused (it is a
    verifier change: trace-eval Mode B and a decision), and the kit default itself must be the shipped one.

    For an ``attested_by: vr`` verdict the verifier's model and effort are the ones vr passed to the tool
    (``launched``, from the runner attestation), never the verifier's own claim; a launch that did not pass
    one (no ``{model}``/``{effort}`` in the runner argv) leaves it unknown.
    """
    try:
        repo_profile = profiles.load(repo_root)
    except profiles.ProfileError as exc:
        raise ConfigError(exc.message, exc.hint) from exc
    if repo_profile is None:
        return [
            "verifier strength cannot be checked: no installed profile (.verifyrig/profile.yaml) to map the "
            "verifier model/effort through; install one with the kit installer"
        ]
    try:
        kit = profiles.load_kit_default(repo_profile.harness)
    except profiles.ProfileError as exc:
        return [f"verifier strength cannot be checked: {exc.message}"]
    if not kit.verifier_strength or not kit.model_order or not kit.effort_order:
        return [f"verifier strength cannot be checked: the kit default profile {kit.harness} has no verifier_strength/model_order/effort_order"]
    refused = profiles.override_problems(repo_profile, kit, repo_root=repo_root)
    if refused:
        return refused
    approved = profiles.has_approved_override(repo_profile, kit, repo_root)
    eff_kit = profiles.effective_profile(repo_profile, kit, approved=approved)
    table = eff_kit.verifier_strength or {}

    verifier, author = dict(doc.get("verifier") or {}), doc.get("author") or {}
    required = doc.get("required_tier")
    if required not in profiles.TIER_RANK:
        return [f"verifier strength cannot be checked: required tier {required!r} is unknown"]
    attested = verifier.get("attested_by") == "vr"
    problems: List[str] = []
    if attested:
        runner_rec = doc.get("runner") if isinstance(doc.get("runner"), dict) else {}
        if runner_rec.get("tool") != repo_profile.harness:  # the profile's map must describe the tool that ran
            problems.append(
                f"the installed profile is for harness {repo_profile.harness!r} but the verifier was launched by runner "
                f"tool {runner_rec.get('tool')!r}: its strength map does not describe that tool; install the matching profile"
            )
        verifier["model"], verifier["effort"] = (launched or {}).get("model"), (launched or {}).get("effort")

    def rank_of(side: Dict[str, Any], who: str, flag: Optional[str]) -> Tuple[Optional[str], List[str]]:
        model, effort = side.get("model"), side.get("effort")
        if who == "verifier" and attested:
            fix = "add {model}/{effort} to the runner argv in gates.json so vr passes them (the verifier's own claim is not used)"
        elif flag:
            fix = f"pass {flag} with the effort it actually ran at"
        else:
            fix = "that round was recorded without it, so it cannot be established (or amend it via a human-confirmed D16 decision with amend_author:<patch-id>:<model>/<effort>)"
        if not isinstance(model, str) or not model.strip():
            return None, [f"{who} model is missing or was not passed to the tool by the runner: it cannot be mapped to a strength rank; {fix}"]
        if not isinstance(effort, str) or not effort.strip():
            return None, [
                f"{who} effort is missing (model {model}): it cannot be mapped to a strength rank; {fix}"
                + (" (a verdict recorded before v0.7 carries none: re-run the review)" if who == "verifier" and not attested else "")
            ]
        rank = profiles.lookup_rank(table, model, effort)
        if rank is None:
            return None, [
                f"{who} {model}/{effort} is not in verifier_strength of the {kit.harness} kit default profile: it is "
                f"unknown, not weak or strong; {fix}, or add a kit-default mapping"
            ]
        return rank, []

    v_rank, v_problems = rank_of(verifier, "verifier", "--verifier-effort")
    problems.extend(v_problems)
    vm, ve = verifier.get("model"), verifier.get("effort")
    if v_rank is not None and profiles.TIER_RANK[v_rank] < profiles.TIER_RANK[required]:
        problems.append(f"verifier {vm}/{ve} is strength {v_rank}, below the required tier {required}")
    if required == "high" and v_rank is not None:  # R4: not weaker than the strongest author of any round
        authors: List[Tuple[str, Dict[str, Any]]] = [("author", author)]
        earlier = doc.get("earlier_authors")
        if "earlier_authors" in doc and earlier is None:
            problems.append(
                "required tier high: the repository is on a detached HEAD, so the earlier rounds' authors are unknown: "
                "check out a branch and re-run the review"
            )
        elif not isinstance(earlier, list):
            problems.append(
                "required tier high: the earlier rounds' authors are not recorded in this verdict (recorded before v0.7?): "
                "re-run the review"
            )
        else:
            authors += [(f"round {i + 1} author", a if isinstance(a, dict) else {}) for i, a in enumerate(earlier)]
        for who, side in authors:
            if side.get("unreadable"):
                problems.append(
                    f"required tier high: the verdict file {side['unreadable']} cannot be read, so its round and author "
                    "are unknown (fix or remove the file, then re-run the review)"
                )
                continue
            flag = "--author-effort" if who == "author" else None
            a_rank, a_problems = rank_of(side, who, flag)
            problems.extend(a_problems)
            if a_problems:
                continue
            am, ae = side.get("model"), side.get("effort")
            ordered = profiles.at_least(eff_kit, vm, ve, am, ae)
            if ordered is True:
                continue
            if ordered is False:
                problems.append(
                    f"required tier high: verifier {vm}/{ve} is below the {who} {am}/{ae} on the profile's model/effort order"
                )
                continue
            vf, af = _family(doc, "verifier"), str(side.get("model_family") or author.get("model_family") or "").strip().lower()
            if vf and af and "unknown" not in (vf, af) and vf != af:  # cross-family: ranks, and effort on the shared order
                if profiles.TIER_RANK[v_rank] < profiles.TIER_RANK[a_rank or "light"]:
                    problems.append(f"required tier high: verifier {vm}/{ve} ({v_rank}) is weaker than the {who} {am}/{ae} ({a_rank})")
                effort_ok = profiles.effort_at_least(eff_kit, ve, ae)
                if effort_ok is False:
                    problems.append(f"required tier high: verifier effort {ve} is below the {who} effort {ae} (verifier {vm}, author {am})")
                elif effort_ok is None:
                    problems.append(f"required tier high: cannot order efforts {ve} and {ae} on the {eff_kit.harness} effort_order")
            else:
                problems.append(
                    f"required tier high: cannot order {who} {am}/{ae} against verifier {vm}/{ve} on the "
                    f"{eff_kit.harness} model_order/effort_order (same or unknown family): add the model to the kit default order"
                )
    return problems


_AMEND_AUTHOR_RE = re.compile(
    r"(?:^|[\s`\"'(])amend_author:([0-9a-fA-F]{40}):([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)(?=$|[\s`\"'),.;])"
)


def amended_authors(
    repo_root: Path,
    not_after: Optional[str] = None,
    *,
    strict_store: bool = False,
) -> Dict[str, Tuple[str, str]]:
    """Active D16 author amendments keyed by lowercase 40-hex ``patch_id``."""
    try:
        store = decisions.load_store(Path(repo_root))
    except (decisions.StoreError, decisions.DecisionError):
        if strict_store:
            raise
        return {}
    if not store.records:
        return {}
    if not_after is not None:
        at = decisions.parse_ts(not_after)
        if at is None:
            return {}
        records = [
            r
            for r in store.records
            if (rec_ts := decisions.parse_ts(str(r.get("created_at") or ""))) is not None and rec_ts <= at
        ]
    else:
        at = decisions.utc_now()
        records = store.records
    out: Dict[str, Tuple[str, str]] = {}
    for rec in decisions.active_records(records, at):
        stmt = str(rec.get("statement") or "")
        per_patch: Dict[str, Set[Tuple[str, str]]] = {}
        for match in _AMEND_AUTHOR_RE.finditer(stmt):
            pid = match.group(1).lower()
            per_patch.setdefault(pid, set()).add((match.group(2), match.group(3)))
        for pid, pairs in per_patch.items():
            if len(pairs) != 1:
                continue  # conflicting tokens for the same patch-id: fail-closed
            if not decisions.scope_matches(rec, (VERDICTS_DIR / f"{pid}.json").as_posix()):
                continue
            out[pid] = next(iter(pairs))
    return out


def earlier_author_rounds(
    repo_root: Path,
    branch: Optional[str],
    patch_id: str,
    not_after: Optional[str] = None,
    *,
    base_ref: Optional[str] = None,
    base_sha: Optional[str] = None,
    scope: Optional[str] = None,
    strict_store: bool = False,
) -> Optional[List[Tuple[Optional[str], Dict[str, Optional[str]]]]]:
    """Pairs of ``(patch_id, author_entry)`` for earlier failed rounds on this branch (since last PASS).

    Applies active human-confirmed D16 ``amend_author:<patch-id>:<model>/<effort>`` decisions in
    ``.verifyrig/decisions.jsonl`` without mutating the original verdict JSON or dropping the round.
    """
    if not branch:
        return None
    amendments = amended_authors(repo_root, not_after=not_after, strict_store=strict_store)

    def keep(d: Dict[str, Any]) -> bool:
        return not_after is None or str(d.get("created_at")) <= not_after

    history = [
        d for d in ladder.history(repo_root, branch, patch_id, base_ref=base_ref, base_sha=base_sha, scope=scope) if keep(d)
    ]
    rounds = [
        d
        for d in ladder.since_last_pass(history)
        if d.get("verdict") == "FAIL" and (d.get("verifier") or {}).get("attested_by") != "kit-manifest"
    ]
    out: List[Tuple[Optional[str], Dict[str, Optional[str]]]] = []
    for d in rounds:
        a = d.get("author") or {}
        pid = str(d.get("patch_id") or "").strip().lower() or None
        model, effort = a.get("model"), a.get("effort")
        if pid and pid in amendments:
            model, effort = amendments[pid]
        out.append((pid, {"model": model, "effort": effort, "model_family": a.get("model_family")}))
    vdir = Path(repo_root) / VERDICTS_DIR
    schema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
    if vdir.is_dir():
        for path in sorted(vdir.glob("*.json")):
            if path.stem == patch_id or path.name.endswith(".runner.json"):  # this verdict; attestation copies
                continue
            _, other = _read_json(path)
            if isinstance(other, dict) and not jsonschema_lite.validate(other, schema):
                continue  # readable: ladder.history already placed it (or its branch is another one)
            other_branch = other.get("branch") if isinstance(other, dict) else None
            if isinstance(other_branch, str) and other_branch != branch:
                continue  # an unreadable file that still names another branch
            out.append((None, {"model": None, "effort": None, "model_family": None, "unreadable": path.name}))
    return out


def earlier_authors(
    repo_root: Path,
    branch: Optional[str],
    patch_id: str,
    not_after: Optional[str] = None,
    *,
    base_ref: Optional[str] = None,
    base_sha: Optional[str] = None,
    scope: Optional[str] = None,
) -> Optional[List[Dict[str, Optional[str]]]]:
    """Model and effort of the author of each earlier failed round on this branch (since the last PASS).

    Recorded in the verdict so R4 at ``high`` compares against the strongest author of any round. ``None``
    without a branch (detached HEAD): the earlier rounds cannot be established. A verdict file that cannot be
    read becomes an unknown entry naming the file (INCONCLUSIVE at ``high``), never a skipped one, but only
    when it is this branch's or its branch cannot be read; other branches' unreadable files are not this
    branch's rounds. ``not_after`` (a ``created_at``) ignores verdicts recorded later, so ``verify`` can
    recompute what was true when the verdict was recorded.
    """
    pairs = earlier_author_rounds(
        repo_root,
        branch,
        patch_id,
        not_after=not_after,
        base_ref=base_ref,
        base_sha=base_sha,
        scope=scope,
    )
    if pairs is None:
        return None
    return [entry for _, entry in pairs]


# --------------------------------------------------------------------------- git reads


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    pins: List[str] = []
    for item in patchid._PINNED_CONFIG:
        pins += ["-c", item]
    return patchid._run(["git", *pins, *args], repo_root, patchid._real_env())


@dataclass
class DiffStats:
    files: int
    added: int
    deleted: int
    paths: List[str]

    def as_json(self) -> Dict[str, Any]:
        return {"files": self.files, "added": self.added, "deleted": self.deleted, "paths": list(self.paths)}


def diff_stats(repo_root: Path, binding: patchid.Binding, exclude_paths: Sequence[str] = ()) -> DiffStats:
    """Files and line counts of the bound diff (same trees and exclusion as the patch-id)."""
    proc = _git(
        repo_root,
        "diff",
        "--numstat",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        binding.base_tree,
        binding.head_tree,
        "--",
        ".",
        patchid.VERDICT_EXCLUDE,
        *patchid.telemetry_excludes(repo_root, binding),
    )
    if proc.returncode != 0:
        raise ConfigError("git diff --numstat failed: " + proc.stderr.decode("utf-8", "replace").strip())
    skip = set(exclude_paths)
    added = deleted = 0
    paths: List[str] = []
    for record in proc.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            raise ConfigError(f"unexpected numstat record {record!r}")
        a, d, path = parts
        if path in skip:
            continue
        added += int(a) if a.isdigit() else 0
        deleted += int(d) if d.isdigit() else 0
        paths.append(path)
    paths.sort()
    return DiffStats(len(paths), added, deleted, paths)


def _binding_uses_working_tree(repo_root: Path, binding: patchid.Binding) -> bool:
    """True when ``binding`` describes the live working tree/index (staged or HEAD)."""
    if binding.scope == "staged":
        return True
    if not binding.head:
        return False
    proc = _git(repo_root, "rev-parse", "--verify", "--quiet", "HEAD")
    if proc.returncode != 0:
        return False
    live_head = proc.stdout.decode("utf-8", "replace").strip()
    return bool(live_head and binding.head == live_head)


def effective_review_paths(
    repo_root: Path, binding: patchid.Binding, diff_paths: Sequence[str]
) -> Tuple[List[str], List[str], Optional[str], List[str]]:
    """Split ``diff_paths`` into ``(review_paths, exempt_paths, decision_id, problems)``.

    Fail-closed: only verified upstream kit files covered by an active D16 decision are exempt;
    when ``binding`` targets the live working tree/index (staged or ``HEAD``), disk integrity
    must also pass with zero problems.
    """
    exempt, dec_id, problems = kit_manifest.verified_upgrade_exempt_paths(
        repo_root, diff_paths, head_tree=binding.head_tree
    )
    if exempt and _binding_uses_working_tree(repo_root, binding):
        disk_probs = kit_manifest.verify_installed(repo_root)
        if disk_probs:
            return list(diff_paths), [], None, list(dict.fromkeys(list(problems) + list(disk_probs)))
    exempt_set = set(exempt)
    review_paths = [p for p in diff_paths if p not in exempt_set]
    return review_paths, exempt, dec_id, problems


def blob_line_count(repo_root: Path, tree: str, path: str) -> Optional[int]:
    if not tree:
        return None
    proc = _git(repo_root, "cat-file", "blob", f"{tree}:{path}")
    if proc.returncode != 0:
        return None
    return len(proc.stdout.splitlines())


def current_branch(repo_root: Path) -> Optional[str]:
    proc = _git(repo_root, "symbolic-ref", "--short", "-q", "HEAD")
    out = proc.stdout.decode("utf-8", "replace").strip()
    return out if proc.returncode == 0 and out else None


# --------------------------------------------------------------------------- required tier


def _glob_hit(path: str, pattern: str) -> bool:
    return patchid.glob_match(path, pattern)


def _hub_touches(paths: List[str]) -> Tuple[Optional[bool], List[str]]:
    try:
        preflight = importlib.import_module("preflight")
        hit, reasons = preflight.detect_hub_touches(list(paths))
        return bool(hit), list(reasons)
    except Exception as exc:  # noqa: BLE001 - fail closed below
        return None, [f"hub detection unavailable ({exc.__class__.__name__})"]


def required_tier(stats: DiffStats, cfg: VerdictConfig) -> Tuple[str, List[str]]:
    """R4: ``high`` on a high-risk path, ``standard`` on a hub or above ``small``, else ``light``."""
    high = []
    for path in stats.paths:
        for pattern in cfg.high_risk_paths:
            if _glob_hit(path, pattern):
                high.append(f"{path} matches high_risk_paths {pattern!r}")
                break
    if high:
        return "high", high
    reasons: List[str] = []
    hub, hub_reasons = _hub_touches(stats.paths)
    if hub is None:
        reasons.append(hub_reasons[0] + "; treated as a hub touch")
    elif hub:
        reasons.extend(f"hub touched: {r}" for r in hub_reasons)
    if stats.files > cfg.small_max_files:
        reasons.append(f"files {stats.files} > small.max_files {cfg.small_max_files}")
    lines = stats.added + stats.deleted
    if lines > cfg.small_max_lines:
        reasons.append(f"lines {lines} > small.max_lines {cfg.small_max_lines}")
    return ("standard", reasons) if reasons else ("light", [])


# --------------------------------------------------------------------------- citations


class Citations:
    """Decides whether a CONFIRMED finding's ``path``/``line`` is a real, in-scope citation."""

    def __init__(self, repo_root: Path, binding: patchid.Binding, diff_paths: List[str], cfg: VerdictConfig):
        self.root = repo_root
        self.binding = binding
        self.diff_paths = set(diff_paths)
        prefixes = [findings.normalize_path(p) for p in cfg.evidence_paths]
        prefixes.append((RUN_DIR / binding.patch_id).as_posix())
        self.prefixes = [p for p in prefixes if p]

    def _evidence_lines(self, rel: str) -> Optional[int]:
        root = self.root.resolve()
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        if not target.is_file():
            return None
        try:
            return len(target.read_bytes().splitlines())
        except OSError:
            return None

    def __call__(self, raw_path: object, line: object) -> Optional[str]:
        path = findings.normalize_path(raw_path)
        if path is None:
            return f"path {raw_path!r} is not a repository-relative path"
        if path in self.diff_paths:
            count = blob_line_count(self.root, self.binding.head_tree, path)
            where = "the head"
            if count is None:  # deleted file: cite the base
                count = blob_line_count(self.root, self.binding.base_tree, path)
                where = "the base"
            if count is None:
                return f"{path} exists neither at the head nor at the base"
        elif any(path == p or path.startswith(p + "/") for p in self.prefixes):
            count = self._evidence_lines(path)
            where = "the evidence path"
            if count is None:
                return f"evidence file {path} does not exist"
        else:
            return f"{path} is outside the reviewed diff and the declared evidence paths"
        if not isinstance(line, int) or isinstance(line, bool):
            return "CONFIRMED needs a line"
        if line > count:
            return f"line {line} is beyond the end of {path} ({count} lines at {where})"
        return None


# --------------------------------------------------------------------------- computation

Citer = Callable[[object, object], Optional[str]]


def repro_problem(repro: object) -> Optional[str]:
    """Why a CONFIRMED finding's ``repro`` is not a reproduction record, or None (D13).

    The record is not re-run (``--rerun-repro`` is a later opt-in); a CONFIRMED finding without
    one is a guess, so it is INCONCLUSIVE, never FAIL.
    """
    if not isinstance(repro, dict):
        return "CONFIRMED needs repro {command, exit, output_excerpt} (a reproduction that was run)"
    command, code, excerpt = repro.get("command"), repro.get("exit"), repro.get("output_excerpt")
    if not isinstance(command, str) or not command.strip():
        return "repro.command is empty"
    if isinstance(code, bool) or not isinstance(code, int):
        return "repro.exit is not an integer"
    if not isinstance(excerpt, str) or not excerpt.strip():
        return "repro.output_excerpt is empty (no observed output)"
    return None


def classify(item: Dict[str, Any], citer: Citer, threat_bound: bool) -> Tuple[str, Optional[str]]:
    """Final class of one finding (§3.1 steps 1-3, plus the D13 repro requirement)."""
    if item.get("status") != "CONFIRMED":
        return "PLAUSIBLE", None
    if item.get("path") is None or item.get("line") is None:
        return "INCONCLUSIVE", "CONFIRMED needs path and line"
    reason = citer(item.get("path"), item.get("line"))
    if reason is None and len(str(item.get("scenario", "")).strip()) < findings.MIN_SCENARIO_CHARS:
        reason = f"scenario shorter than {findings.MIN_SCENARIO_CHARS} characters (no concrete trace)"
    if reason is None:
        reason = repro_problem(item.get("repro"))
    if reason is not None:
        return "INCONCLUSIVE", reason
    if threat_bound and item.get("in_threat_model") is False:
        return "PLAUSIBLE", "outside the bound threat model (capped at PLAUSIBLE)"
    return "CONFIRMED", None


def claimed_findings(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The verifier's claimed fields, with optional path/line made explicit."""
    out = []
    for item in items:
        claimed = {k: item[k] for k in findings.CLAIMED_KEYS if k in item}
        claimed.setdefault("path", None)
        claimed.setdefault("line", None)
        out.append(claimed)
    return out


@dataclass
class Outcome:
    verdict: str
    reasons: List[str]
    findings: List[Dict[str, Any]]
    warnings: List[str]


def _layer1_consistent(layer1: Dict[str, Any]) -> bool:
    parts = [r.get("passed") is True for r in layer1.get("results", [])]
    parts += [s.get("passed") is True for s in layer1.get("static", [])]
    return bool(layer1.get("passed")) == all(parts)


def effective_severity(item: Dict[str, Any], high_risk_paths: Sequence[str] = ()) -> Tuple[str, Optional[str]]:
    """Return ``(effective_severity, forced_reason)`` for a CONFIRMED finding (fail-closed)."""
    if item.get("severity") != "advisory":
        return "blocking", None
    category = item.get("category")
    if category == "hygiene_security":
        return "blocking", "hygiene_security cannot be advisory (forced blocking)"
    norm_path = findings.normalize_path(item.get("path"))
    if category == "test_integrity":
        if not norm_path:
            return "blocking", "test_integrity without a path cannot be advisory (forced blocking)"
        if any(_glob_hit(norm_path, pat) for pat in high_risk_paths):
            return "blocking", "test_integrity on high_risk_paths cannot be advisory (forced blocking)"
    return "advisory", None


def compute(
    doc: Dict[str, Any],
    gates_sha256: Optional[str],
    citer: Citer,
    strength: Sequence[str] = (),
    *,
    kit_upgrade_problems: Sequence[str] = (),
    severity_policy: str = "strict",
    high_risk_paths: Sequence[str] = (),
) -> Outcome:
    """Evaluate the §3.1 gate table over a verdict document's inputs. Worst wins."""
    reasons: List[Tuple[str, str]] = []
    warnings: List[str] = []

    def add(severity: str, message: str) -> None:
        reasons.append((severity, message))

    patch = doc.get("patch_id")
    layer1 = doc.get("layer1")
    fdoc = doc.get("findings_document") or {}
    valid = fdoc.get("valid") is True
    verifier = doc.get("verifier") or {}
    author = doc.get("author") or {}
    diff_paths = list((doc.get("diff") or {}).get("paths", []))
    exempt_set = set(doc.get("exempt_paths") or [])
    review_paths = [p for p in diff_paths if p not in exempt_set]
    is_kit_upgrade = verifier.get("attested_by") == "kit-manifest"

    out: List[Dict[str, Any]] = []
    if valid and not is_kit_upgrade:
        threat_bound = doc.get("threat_model_sha256") is not None
        for item in claimed_findings(doc.get("findings", [])):
            final, why = classify(item, citer, threat_bound)
            entry = dict(item)
            entry["final"] = final
            entry["downgrade_reason"] = why
            out.append(entry)

    # Row: Layer 1 full result recorded and failed -> FAIL
    if isinstance(layer1, dict) and layer1.get("tier") == "full" and layer1.get("passed") is False:
        failed = [" ".join(r.get("command") or []) for r in layer1.get("results", []) if not r.get("passed")]
        failed += [s.get("name", "?") for s in layer1.get("static", []) if not s.get("passed")]
        add("FAIL", "Layer 1 full gate failed: " + (", ".join(failed) or "see layer1.json"))
    # Row: any finding with final class CONFIRMED -> FAIL (unless advisory under balanced policy)
    advisory_ids: List[str] = []
    for f in out:
        if f["final"] == "CONFIRMED":
            eff_sev, forced_note = effective_severity(f, high_risk_paths)
            if severity_policy == "balanced" and eff_sev == "advisory":
                advisory_ids.append(f["id"])
                continue
            suffix = f" ({forced_note})" if forced_note else ""
            add("FAIL", f"finding {f['id']} CONFIRMED at {f['path']}:{f['line']} [{f['category']}]{suffix}")
    # Row: Layer 1 missing, dirty tree, or gates_sha256 mismatch -> INCONCLUSIVE
    if not isinstance(layer1, dict):
        add("INCONCLUSIVE", "Layer 1 full result missing or unreadable: run `vr gate --full` on this patch-id")
    else:
        if layer1.get("tier") != "full":
            add("INCONCLUSIVE", "Layer 1 result is not a full-tier run")
        if layer1.get("patch_id") != patch:
            add("INCONCLUSIVE", "Layer 1 result belongs to another patch-id")
        if layer1.get("clean_tree") is not True:
            add("INCONCLUSIVE", "Layer 1 ran on a dirty tree")
        if layer1.get("gates_sha256") != gates_sha256:
            add(
                "INCONCLUSIVE",
                f"gates_sha256 mismatch: Layer 1 ran with {layer1.get('gates_sha256')}, gates.json is now {gates_sha256}",
            )
        if not _layer1_consistent(layer1):
            add("INCONCLUSIVE", "Layer 1 result is inconsistent (passed does not match its checks)")

    if is_kit_upgrade:
        if not exempt_set:
            add("INCONCLUSIVE", "kit-manifest verdict requires verified exempt upstream .verifyrig/ paths")
        if review_paths:
            shown = ", ".join(review_paths[:5]) + (" ..." if len(review_paths) > 5 else "")
            add("INCONCLUSIVE", f"kit-manifest verdict cannot cover non-exempt path(s): {shown}")
        if not doc.get("kit_upgrade_decision"):
            add("INCONCLUSIVE", "kit-manifest verdict requires an active D16 kit_upgrade_decision")
        for problem in kit_upgrade_problems:
            add("INCONCLUSIVE", problem)
    else:
        # Row: findings document missing, unparseable, or schema-invalid -> INCONCLUSIVE
        if not valid:
            errors = fdoc.get("errors") or ["findings document invalid"]
            add("INCONCLUSIVE", "findings document missing, unparseable, or schema-invalid: " + "; ".join(errors[:3]))
        else:
            # Row: findings.patch_id differs from the current patch-id -> INCONCLUSIVE
            if doc.get("verifier_patch_id") != patch:
                add(
                    "INCONCLUSIVE",
                    f"the verifier reviewed patch-id {doc.get('verifier_patch_id')}, not {patch}: re-run the review",
                )
            # Row: coverage incomplete -> INCONCLUSIVE
            coverage = doc.get("coverage") or {}
            reviewed = {findings.normalize_path(p) for p in coverage.get("paths_reviewed", [])}
            missing = [p for p in review_paths if p not in reviewed]
            if missing:
                shown = ", ".join(missing[:5]) + (" ..." if len(missing) > 5 else "")
                add("INCONCLUSIVE", f"coverage.paths_reviewed misses diff path(s): {shown}")
            checked = set(coverage.get("categories_checked", [])) & set(findings.CATEGORIES)
            if len(checked) < len(findings.CATEGORIES):
                absent = [c for c in findings.CATEGORIES if c not in checked]
                add("INCONCLUSIVE", f"categories not checked: {', '.join(absent)}")
            # Row: verifier tier below the required tier, or cross_family not met -> INCONCLUSIVE
            vt, rt, at = verifier.get("tier"), doc.get("required_tier"), author.get("tier")
            if TIER_RANK.get(vt, -1) < TIER_RANK.get(rt, len(TIERS)):
                add("INCONCLUSIVE", f"verifier tier {vt} is below the required tier {rt}")
            if doc.get("cross_family_required"):
                runner_rec = doc.get("runner") if isinstance(doc.get("runner"), dict) else {}
                if verifier.get("attested_by") == "vr" and not runner_rec.get("model_family"):
                    # D15: a launched verifier's family comes from the runner config, never its own claim
                    add(
                        "INCONCLUSIVE",
                        "cross_family required: the verifier family is not declared by the runner config "
                        "(gates.json verdict.runner.model_family); the verifier's self-reported family is not trusted",
                    )
                else:
                    declared = runner_rec.get("model_family") if verifier.get("attested_by") == "vr" else None
                    vf = str(declared or verifier.get("model_family") or "").strip().lower()
                    af = str(author.get("model_family") or "").strip().lower()
                    if not vf or not af or vf == "unknown" or af == "unknown" or vf == af:
                        add("INCONCLUSIVE", f"cross_family required: verifier family {vf or '?'} vs author family {af or '?'}")
            for problem in strength:  # v0.7 §6: the actual model/effort, not only the labels
                add("INCONCLUSIVE", problem)
            if rt == "high":  # D5
                if TIER_RANK.get(vt, -1) < TIER_RANK.get(at, len(TIERS)):
                    add("INCONCLUSIVE", f"required tier high: verifier tier {vt} is below the author tier {at}")
                if verifier.get("attested_by") != "vr":
                    add("INCONCLUSIVE", "required tier high needs attested_by vr (D5): run `vr review --runner`")
            # Row: any finding with final class INCONCLUSIVE -> INCONCLUSIVE
            for f in out:
                if f["final"] == "INCONCLUSIVE":
                    add("INCONCLUSIVE", f"finding {f['id']} INCONCLUSIVE: {f['downgrade_reason']}")
        # Row: runner exit or status shows refusal, denial, or error -> INCONCLUSIVE
        runner = doc.get("runner")
        if isinstance(runner, dict) and runner.get("outcome") == "recovered":
            # D9: the run finished with a result despite denied tool calls. The rows above
            # already make an incomplete, invalid or unbound findings document INCONCLUSIVE.
            warnings.append(
                f"verifier runner recovered from {runner.get('denials', '?')} denied tool call(s);"
                " some probes did not run (see .verifyrig/run/<patch-id>/runner.stdout)"
            )
        elif isinstance(runner, dict) and runner.get("outcome") != "ok":
            add(
                "INCONCLUSIVE",
                f"verifier runner {runner.get('outcome')} (exit {runner.get('exit')}, status {runner.get('status')})",
            )
        if verifier.get("attested_by") == "vr" and not isinstance(runner, dict):
            add("INCONCLUSIVE", "attested_by vr without a runner record")
        elif verifier.get("attested_by") == "vr" and not runner.get("attestation_sha256"):
            # D12: only `vr review --runner` writes the attestation record this digest binds
            add("INCONCLUSIVE", "attested_by vr without a runner attestation digest (runner.attestation_sha256)")

        if verifier.get("attested_by") != "vr":
            warnings.append("verifier attested_by self: not launched by `vr review --runner`; independence is self-declared")
        plausible = [f["id"] for f in out if f["final"] == "PLAUSIBLE"]
        if plausible:
            warnings.append(f"non-blocking PLAUSIBLE finding(s): {', '.join(plausible)}")
        if advisory_ids:
            warnings.append(f"non-blocking advisory CONFIRMED finding(s): {', '.join(advisory_ids)}")

    verdict = "PASS"
    for severity, _ in reasons:
        if SEVERITY[severity] > SEVERITY[verdict]:
            verdict = severity
    ordered = [m for s, m in reasons if s == "FAIL"] + [m for s, m in reasons if s == "INCONCLUSIVE"]
    return Outcome(verdict, ordered, out, warnings)


# --------------------------------------------------------------------------- files


def run_dir(repo_root: Path, patch_id: str) -> Path:
    return repo_root / RUN_DIR / patch_id


def verdict_path(repo_root: Path, patch_id: str) -> Path:
    return repo_root / VERDICTS_DIR / f"{patch_id}.json"


def _read_json(path: Path) -> Tuple[bool, Any]:
    """(exists, parsed-or-None)."""
    if not path.is_file():
        return False, None
    try:
        return True, json.loads(path.read_bytes().decode("utf-8-sig"), parse_constant=findings._reject_constant)
    except (OSError, UnicodeDecodeError, ValueError):
        return True, None


def read_layer1(repo_root: Path, patch_id: str, verdict_schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    _, data = _read_json(run_dir(repo_root, patch_id) / "layer1.json")
    if not isinstance(data, dict):
        return None
    sub = verdict_schema["properties"]["layer1"]
    if jsonschema_lite.validate(data, sub):
        return None
    return data


def read_threat_model_sha(repo_root: Path, patch_id: str) -> Optional[str]:
    exists, data = _read_json(run_dir(repo_root, patch_id) / "brief.json")
    if not exists:
        return None
    sha = data.get("threat_model_sha256") if isinstance(data, dict) else "invalid"
    if sha is None:
        return None
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ConfigError(
            f"{(RUN_DIR / patch_id / 'brief.json').as_posix()} is unreadable or has an invalid threat_model_sha256",
            "re-run `vr review --prepare`",
        )
    return sha


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")
    os.replace(str(tmp), str(path))


# --------------------------------------------------------------------------- record


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_findings_input(source: str, cwd: Path) -> Tuple[Optional[bytes], str]:
    if source == "-":
        return sys.stdin.buffer.read(), ""
    path = Path(source)
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.read_bytes(), ""
    except OSError as exc:
        return None, f"findings document missing: cannot read {source}: {exc.strerror or exc}"


def build_document(
    repo_root: Path,
    binding: patchid.Binding,
    cfg: VerdictConfig,
    fdoc: findings.FindingsDoc,
    author: Dict[str, str],
    verdict_schema: Dict[str, Any],
    runner: Optional[Dict[str, Any]] = None,
    attested_by: str = "self",
    isolation: str = "worktree",
    verifier_effort: Optional[str] = None,
    launched: Optional[Dict[str, Optional[str]]] = None,
) -> Tuple[Dict[str, Any], Outcome]:
    """Assemble and compute a verdict document (shared by `vr verdict record` and S5's runner)."""
    stats = diff_stats(repo_root, binding)
    _review_paths, exempt_paths, upgrade_dec_id, _ = effective_review_paths(repo_root, binding, stats.paths)
    eff_stats = diff_stats(repo_root, binding, exclude_paths=exempt_paths) if exempt_paths else stats
    tier, tier_reasons = required_tier(eff_stats, cfg)
    data = fdoc.data or {}
    ver = data.get("verifier") or {}
    branch = current_branch(repo_root)
    doc: Dict[str, Any] = {
        "schema": SCHEMA_ID,
        "kit_version": KIT_VERSION,
        "patch_id": binding.patch_id,
        "scope": binding.scope,
        "base": {"ref": binding.base_ref, "sha": binding.base_sha},
        "head": binding.head,
        "head_tree": binding.head_tree,
        "branch": branch,
        "diff": stats.as_json(),
        "required_tier": tier,
        "required_tier_reasons": tier_reasons,
        "cross_family_required": cross_family_required(repo_root),
        "author": dict(author),
        "earlier_authors": earlier_authors(
            repo_root, branch, binding.patch_id, base_sha=binding.base_sha, scope=binding.scope
        ),
        "verifier": {
            "tool": ver.get("tool"),
            "model": ver.get("model"),
            "model_family": ver.get("model_family"),
            "tier": ver.get("tier"),
            "effort": verifier_effort,
            "context": "fresh" if attested_by == "vr" else "unattested",
            "isolation": isolation if attested_by == "vr" else "none",
            "attested_by": attested_by,
        },
        "runner": runner,
        "round": ladder.failed_rounds_before(
            repo_root, branch, binding.patch_id, base_sha=binding.base_sha, scope=binding.scope
        ) + 1,
        "threat_model_sha256": read_threat_model_sha(repo_root, binding.patch_id),
        "layer1": read_layer1(repo_root, binding.patch_id, verdict_schema),
        "findings_document": {"valid": fdoc.valid, "errors": list(fdoc.errors), "sha256": fdoc.sha256},
        "verifier_patch_id": data.get("patch_id") if fdoc.valid else None,
        "coverage": data.get("coverage") if fdoc.valid else None,
        "findings": claimed_findings(data.get("findings", [])) if fdoc.valid else [],
        "summary": data.get("summary") if fdoc.valid else None,
        "created_at": _now(),
    }
    if cfg.severity_policy != "strict":
        doc["severity_policy"] = cfg.severity_policy
    if exempt_paths:
        doc["exempt_paths"] = list(exempt_paths)
        doc["kit_upgrade_decision"] = upgrade_dec_id
    citer = Citations(repo_root, binding, stats.paths, cfg)
    outcome = compute(
        doc,
        cfg.gates_sha256,
        citer,
        strength_problems(repo_root, doc, launched),
        severity_policy=cfg.severity_policy,
        high_risk_paths=cfg.high_risk_paths,
    )
    doc["findings"] = outcome.findings
    doc["verdict"] = outcome.verdict
    doc["verdict_reasons"] = outcome.reasons
    doc["warnings"] = outcome.warnings
    return doc, outcome


def _print_outcome(title: str, outcome: Outcome) -> None:
    print(f"verdict: {outcome.verdict} ({title})")
    for r in outcome.reasons:
        print(f"  - {r}")
    for f in outcome.findings:
        note = f" ({f['downgrade_reason']})" if f.get("downgrade_reason") else ""
        print(f"  * {f['id']} {f['status']} -> {f['final']}{note}")
    for w in outcome.warnings:
        print(f"  ! {w}")


def _config_exit(exc: Exception, cmd: str) -> int:
    sys.stderr.write(f"vr {cmd}: config error: {getattr(exc, 'message', exc)}\n")
    hint = getattr(exc, "hint", "")
    if hint:
        sys.stderr.write(f"vr {cmd}: hint: {hint}\n")
    return EXIT_CONFIG


def record(
    cwd: Path,
    source: str,
    author: Dict[str, str],
    staged: bool = False,
    base: Optional[str] = None,
    verifier_effort: Optional[str] = None,
    cost: Optional[Dict[str, Any]] = None,
) -> int:
    """`vr verdict record`: validate the findings, compute and write the verdict (attested_by self)."""
    try:
        root = patchid.repo_toplevel(cwd)
        binding, _ = patchid.compute(root, staged=staged, base=base)
        cfg = load_config(root)
        fschema = findings.load_schema(findings.SCHEMA_FILE)
        vschema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
        raw, missing = _read_findings_input(source, Path(cwd))
        fdoc = findings.parse(raw, fschema, missing)
        if raw is not None:
            stored = run_dir(root, binding.patch_id) / "findings.json"
            stored.parent.mkdir(parents=True, exist_ok=True)
            stored.write_bytes(raw)
        doc, outcome = build_document(root, binding, cfg, fdoc, author, vschema, verifier_effort=verifier_effort)
        problems = jsonschema_lite.validate(doc, vschema)
        if problems:  # a core defect, never a pass
            raise ConfigError("internal error: the computed verdict is schema-invalid: " + "; ".join(problems[:3]))
        out = verdict_path(root, binding.patch_id)
        _write_json(out, doc)
    except (patchid.PatchIdError, ConfigError, jsonschema_lite.SchemaError) as exc:
        return _config_exit(exc, "verdict record")
    _print_outcome(f"patch-id {binding.patch_id}", outcome)
    print(f"  written: {out.relative_to(root).as_posix()}")
    record_telemetry(root, doc, cost)
    return {"PASS": EXIT_PASS, "FAIL": EXIT_FAIL}.get(outcome.verdict, EXIT_INCONCLUSIVE)


def record_kit_upgrade(
    cwd: Path,
    staged: bool = False,
    base: Optional[str] = None,
) -> int:
    """`vr verdict record --kit-upgrade`: deterministic PASS for pure D16-approved upstream kit upgrades."""
    try:
        root = patchid.repo_toplevel(cwd)
        binding, _ = patchid.compute(root, staged=staged, base=base)
        cfg = load_config(root)
        vschema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
        stats = diff_stats(root, binding)
        review_paths, exempt_paths, dec_id, kit_problems = effective_review_paths(root, binding, stats.paths)
        disk_problems = kit_manifest.verify_installed(root)
    except (patchid.PatchIdError, ConfigError, jsonschema_lite.SchemaError, kit_manifest.ManifestError) as exc:
        return _config_exit(exc, "verdict record --kit-upgrade")

    refusals: List[str] = list(dict.fromkeys(list(kit_problems) + list(disk_problems)))
    if not exempt_paths and not refusals:
        refusals.append("no verified upstream .verifyrig/ kit files changed in this diff")
    if review_paths and not refusals:
        shown = ", ".join(review_paths[:5]) + (" ..." if len(review_paths) > 5 else "")
        refusals.append(
            f"non-exempt path(s) changed ({shown}): `--kit-upgrade` applies only to pure verified kit upgrades; "
            "run `vr review --runner` (or `vr review --prepare` + `vr verdict record`) for the remaining files"
        )
    if refusals:
        print(f"verdict: INCONCLUSIVE (patch-id {binding.patch_id}, kit-upgrade refused)")
        for r in refusals:
            print(f"  - {r}")
        return EXIT_INCONCLUSIVE

    branch = current_branch(root)
    doc: Dict[str, Any] = {
        "schema": SCHEMA_ID,
        "kit_version": KIT_VERSION,
        "patch_id": binding.patch_id,
        "scope": binding.scope,
        "base": {"ref": binding.base_ref, "sha": binding.base_sha},
        "head": binding.head,
        "head_tree": binding.head_tree,
        "branch": branch,
        "diff": stats.as_json(),
        "required_tier": "light",
        "required_tier_reasons": [],
        "cross_family_required": cross_family_required(root),
        "author": {"tool": "kit-manifest", "model": "deterministic", "model_family": "deterministic", "tier": "light"},
        "earlier_authors": earlier_authors(
            root, branch, binding.patch_id, base_sha=binding.base_sha, scope=binding.scope
        ),
        "verifier": {
            "tool": "kit-manifest",
            "model": "deterministic",
            "model_family": "deterministic",
            "tier": "light",
            "effort": None,
            "context": "deterministic",
            "isolation": "manifest",
            "attested_by": "kit-manifest",
        },
        "runner": None,
        "round": ladder.failed_rounds_before(
            root, branch, binding.patch_id, base_sha=binding.base_sha, scope=binding.scope
        ) + 1,
        "threat_model_sha256": None,
        "layer1": read_layer1(root, binding.patch_id, vschema),
        "findings_document": {"valid": False, "errors": [], "sha256": None},
        "verifier_patch_id": None,
        "coverage": None,
        "findings": [],
        "summary": f"Verified upstream verifyrig upgrade ({len(exempt_paths)} file(s), D16 {dec_id}).",
        "kit_upgrade_decision": dec_id,
        "exempt_paths": list(exempt_paths),
        "created_at": _now(),
    }
    citer = Citations(root, binding, stats.paths, cfg)
    outcome = compute(doc, cfg.gates_sha256, citer, (), kit_upgrade_problems=kit_problems)
    doc["findings"] = outcome.findings
    doc["verdict"] = outcome.verdict
    doc["verdict_reasons"] = outcome.reasons
    doc["warnings"] = outcome.warnings
    problems = jsonschema_lite.validate(doc, vschema)
    if problems:
        return _config_exit(
            ConfigError("internal error: the computed kit-upgrade verdict is schema-invalid: " + "; ".join(problems[:3])),
            "verdict record --kit-upgrade",
        )
    out = verdict_path(root, binding.patch_id)
    _write_json(out, doc)
    _print_outcome(f"patch-id {binding.patch_id}, attested_by kit-manifest", outcome)
    print(f"  written: {out.relative_to(root).as_posix()}")
    record_telemetry(root, doc, None)
    return {"PASS": EXIT_PASS, "FAIL": EXIT_FAIL}.get(outcome.verdict, EXIT_INCONCLUSIVE)


def record_telemetry(root: Path, doc: Dict[str, Any], cost: Optional[Dict[str, Any]]) -> None:
    """Append the routing-telemetry round line; a failure only warns (the verdict is already written)."""
    try:
        from . import routing

        for warning in routing.record_round(root, doc, cost):
            sys.stderr.write(f"vr: warning: {warning}\n")
    except Exception as exc:  # noqa: BLE001 - telemetry never changes or blocks a verdict
        sys.stderr.write(f"vr: warning: routing telemetry not written ({exc}); `vr routing check` reports the gap\n")


# --------------------------------------------------------------------------- check


@dataclass
class CheckResult:
    ok: bool  # a valid verdict with verdict == PASS for the current patch-id
    patch_id: Optional[str]
    verdict: Optional[str]  # stored verdict when the file is valid and fresh
    problems: List[str]


def _kit_supported(version: str) -> bool:
    try:
        major, minor = (int(x) for x in version.split(".")[:2])
    except ValueError:
        return False
    return (major, minor) in SUPPORTED_KIT


def _version_at_least(version: str, target: Tuple[int, int, int]) -> bool:
    try:
        parts = tuple(int(x) for x in version.split(".")[:3])
        return len(parts) == 3 and parts >= target
    except ValueError:
        return False


# Fields of the verdict's runner record that must equal the attestation record (D12).
ATTESTED_RUNNER_FIELDS = ("tool", "extract", "model_family", "exit", "status", "outcome", "stdout_sha256", "denials")


def attestation_path(repo_root: Path, patch_id: str, committed: bool) -> Path:
    """``run/<patch-id>/runner.json`` (local) or ``verdicts/<patch-id>.runner.json`` (committed)."""
    if committed:
        return repo_root / VERDICTS_DIR / f"{patch_id}.runner.json"
    return run_dir(repo_root, patch_id) / "runner.json"


def attestation_problems(repo_root: Path, doc: Dict[str, Any], cfg: VerdictConfig) -> List[str]:
    """Why an ``attested_by: vr`` verdict is not backed by the record `vr review --runner` wrote.

    The chain: verdict ``runner.attestation_sha256`` = sha256 of the record; the record names the
    patch-id, head tree, runner facts, and the digests of the raw stdout and of the findings
    document. With local storage the record and ``runner.stdout`` in ``run/<patch-id>/`` are
    required; with committed storage the committed ``verdicts/<patch-id>.runner.json`` is (CI has
    no run/), and a local run/ copy, when present, must be the same bytes. Tamper-evidence
    against careless or agent edits, not a signature: a user who rewrites every link by hand is
    out of scope (D12).
    """
    patch = doc["patch_id"]
    runner_rec = doc["runner"]
    digest = runner_rec.get("attestation_sha256")
    if not digest:
        return []  # compute() already makes this INCONCLUSIVE
    committed = cfg.storage == "committed"
    primary = attestation_path(repo_root, patch, committed)
    rel = primary.relative_to(repo_root).as_posix()
    if not primary.is_file():
        return [f"runner attestation {rel} is missing: attested_by vr needs the record `vr review --runner` wrote"]
    raw = primary.read_bytes()
    problems: List[str] = []
    if hashlib.sha256(raw).hexdigest() != digest:
        return [f"runner attestation {rel} does not match the verdict's runner.attestation_sha256"]
    if committed:
        local = attestation_path(repo_root, patch, False)
        if local.is_file() and local.read_bytes() != raw:
            problems.append(f"runner attestation {local.relative_to(repo_root).as_posix()} differs from {rel}")
    _, rec = _read_json(primary)
    schema = findings.load_schema(findings.ATTESTATION_SCHEMA_FILE)
    errors = jsonschema_lite.validate(rec, schema) if isinstance(rec, dict) else ["not a JSON object"]
    if errors:
        return problems + [f"runner attestation {rel} is invalid: " + "; ".join(errors[:3])]
    if rec["patch_id"] != patch or rec["head_tree"] != doc["head_tree"]:
        problems.append(f"runner attestation {rel} is for another patch-id or head tree")
    for key in ATTESTED_RUNNER_FIELDS:
        if not jsonschema_lite.json_equal(rec.get(key), runner_rec.get(key)):
            problems.append(f"runner attestation {rel}: {key} differs from the verdict's runner record")
    for key in ("model", "tier"):  # what vr launched; the verdict's verifier facts must be those (v0.7 §6)
        if rec.get(key) is not None and rec[key] != doc["verifier"].get(key):
            problems.append(f"runner attestation {rel}: {key} differs from the verdict's verifier record")
    if rec.get("effort") != doc["verifier"].get("effort"):  # an effort the runner did not launch with is never trusted
        problems.append(f"runner attestation {rel}: effort differs from the verdict's verifier record")
    if rec["findings_sha256"] != doc["findings_document"]["sha256"]:
        problems.append(f"runner attestation {rel}: findings_sha256 differs from the verdict's findings document")
    if not committed:
        rdir = run_dir(repo_root, patch)
        if not (rdir / "runner.stdout").is_file():
            problems.append("runner attestation: .verifyrig/run/<patch-id>/runner.stdout is missing")
        if rec["findings_sha256"] is not None and not (rdir / "findings.json").is_file():
            problems.append("runner attestation: .verifyrig/run/<patch-id>/findings.json is missing")
    return problems


def attestation_launched(repo_root: Path, doc: Dict[str, Any], cfg: VerdictConfig) -> Dict[str, Optional[str]]:
    """The model and effort vr passed to the tool, from the digest-bound runner attestation ({} if unavailable).

    ``attestation_problems`` reports a missing or edited record; here an unusable one just yields nothing
    known, so the strength check cannot pass on it.
    """
    runner_rec = doc.get("runner")
    digest = runner_rec.get("attestation_sha256") if isinstance(runner_rec, dict) else None
    if not digest:
        return {}
    path = attestation_path(repo_root, doc["patch_id"], cfg.storage == "committed")
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            return {}
        rec = json.loads(raw.decode("utf-8-sig"), parse_constant=findings._reject_constant)
    except (OSError, ValueError):
        return {}
    if not isinstance(rec, dict):
        return {}
    return {"model": rec.get("model"), "effort": rec.get("effort")}


def verify(repo_root: Path, binding: patchid.Binding) -> CheckResult:
    """Validate ``verdicts/<patch-id>.json`` against the current state (used by check and hooks)."""
    patch = binding.patch_id
    path = verdict_path(repo_root, patch)
    rel = path.relative_to(repo_root).as_posix()

    def stale(*problems: str) -> CheckResult:
        return CheckResult(False, patch, None, list(problems))

    exists, doc = _read_json(path)
    if not exists:
        return stale(f"no verdict for patch-id {patch} ({rel} not found)")
    if not isinstance(doc, dict):
        return stale(f"{rel} is not valid JSON")
    cfg = load_config(repo_root)
    fschema = findings.load_schema(findings.SCHEMA_FILE)
    vschema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
    errors = jsonschema_lite.validate(doc, vschema)
    if errors:
        return stale(f"{rel} is schema-invalid: " + "; ".join(errors[:3]))
    if doc["patch_id"] != patch:
        return stale(f"{rel} carries patch_id {doc['patch_id']}, the current patch-id is {patch}")
    if not _kit_supported(doc["kit_version"]):
        return stale(f"{rel} kit_version {doc['kit_version']} is not supported by this core ({KIT_VERSION})")
    if doc["scope"] != binding.scope:
        return stale(f"stored scope {doc['scope']!r} does not match the current scope {binding.scope!r}")

    problems: List[str] = []
    stats = diff_stats(repo_root, binding)
    if not jsonschema_lite.json_equal(doc["diff"], stats.as_json()):
        problems.append("stored diff summary does not match the current diff")
    _review_paths, exempt_paths, _upgrade_dec_id, _kit_problems = effective_review_paths(repo_root, binding, stats.paths)
    stored_exempt = list(doc.get("exempt_paths") or [])
    stored_dec = doc.get("kit_upgrade_decision")
    if not stored_exempt:
        if stored_dec is not None:
            problems.append("stored kit_upgrade_decision is set but verdict has no exempt_paths")
        eff_exempt: List[str] = []
    else:
        if len(stored_exempt) != len(set(stored_exempt)) or sorted(stored_exempt) != sorted(exempt_paths):
            problems.append("stored exempt_paths does not match the current verified kit manifest / D16 approval")
        active_decs, _ = kit_manifest.approved_upgrade_decisions(repo_root, head_tree=binding.head_tree)
        if not isinstance(stored_dec, str) or stored_dec not in active_decs:
            problems.append("stored kit_upgrade_decision does not match an active D16 approval")
        eff_exempt = stored_exempt
    eff_stats = diff_stats(repo_root, binding, exclude_paths=eff_exempt) if eff_exempt else stats
    tier, tier_reasons = required_tier(eff_stats, cfg)
    if doc["required_tier"] != tier or doc["required_tier_reasons"] != tier_reasons:
        problems.append(f"stored required_tier {doc['required_tier']} does not match the recomputed {tier}")
    if doc["cross_family_required"] != cross_family_required(repo_root):
        problems.append("stored cross_family_required does not match the profile")
    if (doc.get("severity_policy") or "strict") != cfg.severity_policy:
        problems.append("stored severity_policy does not match gates.json")
    layer1 = doc.get("layer1")
    if isinstance(layer1, dict) and layer1.get("gates_sha256") != cfg.gates_sha256:
        problems.append(
            f"gates_sha256 mismatch: the verdict's Layer 1 ran with {layer1.get('gates_sha256')}, "
            f"gates.json is now {cfg.gates_sha256}"
        )

    is_kit_upgrade = doc["verifier"]["attested_by"] == "kit-manifest"
    rdir = run_dir(repo_root, patch)
    l1_exists, _ = _read_json(rdir / "layer1.json")
    if l1_exists and not jsonschema_lite.json_equal(read_layer1(repo_root, patch, vschema), layer1):
        problems.append("stored layer1 differs from .verifyrig/run/<patch-id>/layer1.json")
    fdoc_stored = doc["findings_document"]
    runner_rec = doc.get("runner")
    if is_kit_upgrade:
        if fdoc_stored.get("valid") is not False or fdoc_stored.get("sha256") is not None:
            problems.append("kit-manifest verdict must not bind a findings document")
        if doc.get("threat_model_sha256") is not None:
            problems.append("kit-manifest verdict must not bind a threat model")
        if runner_rec is not None:
            problems.append("kit-manifest verdict must not bind a runner record")
    else:
        fpath = rdir / "findings.json"
        if fpath.is_file():
            raw = fpath.read_bytes()
            if hashlib.sha256(raw).hexdigest() != fdoc_stored["sha256"]:
                problems.append("stored findings_document.sha256 differs from .verifyrig/run/<patch-id>/findings.json")
            else:
                fresh = findings.parse(raw, fschema)
                if fresh.valid != fdoc_stored["valid"]:
                    problems.append("stored findings_document.valid does not match the findings file")
                elif fresh.valid and not jsonschema_lite.json_equal(
                    findings.rebuild(doc),
                    findings.rebuild(
                        {
                            "verifier_patch_id": fresh.data["patch_id"],
                            "verifier": fresh.data["verifier"],
                            "coverage": fresh.data["coverage"],
                            "findings": claimed_findings(fresh.data["findings"]),
                            "summary": fresh.data["summary"],
                        }
                    ),
                ):
                    problems.append("stored findings differ from .verifyrig/run/<patch-id>/findings.json")
        if fdoc_stored["valid"]:
            rebuilt_errors = findings.validate_document(findings.rebuild(doc), fschema)
            if rebuilt_errors:
                problems.append("stored findings are not a valid findings document: " + "; ".join(rebuilt_errors[:3]))
        try:
            tm = read_threat_model_sha(repo_root, patch)
        except ConfigError as exc:
            problems.append(exc.message)
        else:
            if (rdir / "brief.json").is_file() and tm != doc["threat_model_sha256"]:
                problems.append("stored threat_model_sha256 differs from the prepared brief")

        stdout_file = rdir / "runner.stdout"
        if isinstance(runner_rec, dict) and runner_rec.get("stdout_sha256") and stdout_file.is_file():
            if hashlib.sha256(stdout_file.read_bytes()).hexdigest() != runner_rec["stdout_sha256"]:
                problems.append("stored runner.stdout_sha256 differs from .verifyrig/run/<patch-id>/runner.stdout")
        if doc["verifier"]["attested_by"] == "vr" and isinstance(runner_rec, dict):
            problems.extend(attestation_problems(repo_root, doc, cfg))

    citer = Citations(repo_root, binding, stats.paths, cfg)
    if "earlier_authors" in doc:  # recompute what was true at record time (R4 at high reads the stored list)
        base_info = doc.get("base") if isinstance(doc.get("base"), dict) else {}
        ref_str = str(base_info.get("ref") or "").strip()
        if binding.scope == "staged" and ref_str != "HEAD":
            problems.append("staged verdict must use base.ref 'HEAD'")
        if _version_at_least(str(doc.get("kit_version", "")), (0, 8, 2)):
            fresh_rounds = earlier_authors(
                repo_root,
                doc["branch"],
                patch,
                doc["created_at"],
                base_sha=binding.base_sha,
                scope=binding.scope,
            )
        else:
            fresh_rounds = earlier_authors(repo_root, doc["branch"], patch, doc["created_at"])
        rounds_match = jsonschema_lite.json_equal(fresh_rounds, doc["earlier_authors"])
        if (
            not rounds_match
            and binding.scope != "staged"
            and doc["branch"] in ladder._TRUNK_BRANCHES
            and binding.base_sha
            and ladder.any_remote_covers_base(repo_root, doc["branch"], binding.base_sha)
        ):
            # A verdict recorded on trunk before its base commit was pushed stored the unpruned (stricter)
            # earlier_authors list; pushing later must not invalidate that already-verified verdict.
            unpruned_rounds = earlier_authors(repo_root, doc["branch"], patch, doc["created_at"])
            rounds_match = jsonschema_lite.json_equal(unpruned_rounds, doc["earlier_authors"])
        if not rounds_match:
            problems.append("stored earlier_authors does not match the branch's earlier verdicts: the verdict is stale or was edited")
    upgrade_problems: List[str] = []
    if is_kit_upgrade:
        upgrade_problems = list(kit_manifest.verify_installed(repo_root, head_tree=binding.head_tree))
        if _binding_uses_working_tree(repo_root, binding):
            upgrade_problems.extend(kit_manifest.verify_installed(repo_root))
        _live_dec, live_dec_err = kit_manifest.approved_upgrade_decision(repo_root, head_tree=binding.head_tree)
        if live_dec_err:
            upgrade_problems.append(live_dec_err)
        upgrade_problems = list(dict.fromkeys(upgrade_problems))
        problems.extend(upgrade_problems)
    launched = attestation_launched(repo_root, doc, cfg) if doc["verifier"]["attested_by"] == "vr" else None
    strength = () if is_kit_upgrade else strength_problems(repo_root, doc, launched)
    outcome = compute(
        doc,
        cfg.gates_sha256,
        citer,
        strength,
        kit_upgrade_problems=upgrade_problems,
        severity_policy=cfg.severity_policy,
        high_risk_paths=cfg.high_risk_paths,
    )
    recomputed_findings = [(f["id"], f["final"], f["downgrade_reason"]) for f in outcome.findings]
    stored_findings = [(f["id"], f["final"], f["downgrade_reason"]) for f in doc["findings"]]
    if (
        outcome.verdict != doc["verdict"]
        or outcome.reasons != doc["verdict_reasons"]
        or outcome.warnings != doc["warnings"]
        or recomputed_findings != stored_findings
    ):
        shown = list(strength[:2])
        detail = "; ".join(shown + [r for r in outcome.reasons if r not in strength][: 3 - len(shown)])
        problems.append(
            f"recomputed verdict {outcome.verdict} does not match the stored {doc['verdict']}"
            + (f" ({detail})" if detail else "")
            + " -- the verdict is stale or was edited"
        )
    if problems:
        return stale(*problems)
    return CheckResult(doc["verdict"] == "PASS", patch, doc["verdict"], [])


def check(
    cwd: Path,
    staged: bool = False,
    base: Optional[str] = None,
    ref: Optional[str] = None,
) -> int:
    """`vr verdict check`: 0 when a valid PASS exists for the current patch-id, else 2."""
    try:
        root = patchid.repo_toplevel(cwd)
        binding, _ = patchid.compute(root, staged=staged, base=base, head=ref or "HEAD")
        result = verify(root, binding)
    except patchid.PatchIdError as exc:
        sys.stderr.write(f"vr verdict check: INCONCLUSIVE: {exc.message}\n")
        if exc.hint:
            sys.stderr.write(f"vr verdict check: hint: {exc.hint}\n")
        return EXIT_INCONCLUSIVE
    except (ConfigError, jsonschema_lite.SchemaError) as exc:
        _config_exit(exc, "verdict check")
        return EXIT_INCONCLUSIVE
    if result.ok:
        print(f"verdict: PASS (patch-id {result.patch_id})")
        return EXIT_PASS
    if result.problems:
        print(f"verdict: INCONCLUSIVE -- no valid verdict for patch-id {result.patch_id}")
        for p in result.problems:
            print(f"  - {p}")
        print(
            "  next: vr gate --full, then vr review --runner --author-tool T --author-model M --author-tier TIER "
            "--author-effort EFFORT (attested_by vr), or vr review --prepare + an in-session verifier + vr verdict record "
            "--verifier-effort EFFORT (attested_by self)"
        )
    else:
        print(f"verdict: INCONCLUSIVE -- the recorded verdict for patch-id {result.patch_id} is {result.verdict}, not PASS")
    return EXIT_INCONCLUSIVE
