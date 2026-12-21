"""Harness profiles read by the core (design v0.5 §3.5, S6).

A profile (``profiles/<name>.yaml`` in the kit, ``.verifyrig/profile.yaml`` once installed)
is the only place where concrete models and efforts live. The core reads two things from
it: the ordered ``tiers`` table (light < standard < high -> model, effort) and
``roles.verifier.cross_family``. It parses with ``miniyaml`` and validates strictly: a
profile it cannot understand is a configuration error (exit 3), never a default.

Verifier strength (design v0.7 §6): a kit default profile also carries ``model_order`` and
``effort_order`` (``a < b < c``) and a ``verifier_strength`` map (model -> effort -> tier rank, any
family). ``vr verdict check`` maps the verifier's actual model/effort through it. A repository
profile is not trusted to change it: ``override_problems`` lists every added entry and raised rank
against the kit default (``profiles/<harness>.yaml`` next to the core), and ``effective_strength``
applies only the lowered ranks.

Precedence for the verifier launch tiers: the profile ``tiers`` are authoritative. A legacy
``gates.json verdict.runner.tiers`` is used only when no profile is installed, and a tier
defined by both with different values is a configuration error (no silent winner).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import decisions, findings, miniyaml, profile_hashes

PROFILE_RELPATH = Path(".verifyrig") / "profile.yaml"
TIERS = ("light", "standard", "high")  # ordered low -> high; names fixed by the kit
ROLES = ("reasoning", "execution", "researcher", "verifier")
VERIFIER_TIER = "required"  # computed per diff (R4), never a fixed tier
ORCHESTRATION = "native"  # D8: the tool's own decomposition is used as it is
TIER_RANK = {t: i for i, t in enumerate(TIERS)}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]*\Z")
_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)\Z", re.IGNORECASE)
_DECISION_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\Z")


class ProfileError(Exception):
    """The profile is missing a required part, unparseable or inconsistent."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


@dataclass
class Profile:
    harness: str
    tiers: Dict[str, Dict[str, str]] = field(default_factory=dict)
    cross_family: bool = False
    path: Optional[Path] = None
    data: Dict[str, Any] = field(default_factory=dict)
    # v0.7 §6; None = the profile does not declare it (a repository profile then inherits the kit default)
    model_order: Optional[List[str]] = None
    effort_order: Optional[List[str]] = None
    verifier_strength: Optional[Dict[str, Dict[str, str]]] = None
    verifier_strength_decision: Optional[str] = None


def norm(name: object) -> str:
    """Lookup key for a model or effort string: trimmed and lower-case."""
    return str(name).strip().lower()


def split_effort_suffix(model: str) -> Tuple[str, Optional[str]]:
    """Split a trailing ``-<effort>`` suffix from a normalized model slug when present."""
    m = norm(model)
    match = _EFFORT_SUFFIX.search(m)
    if match is None:
        return m, None
    base = m[:match.start()]
    if not base:
        return m, None
    return base, match.group(1).lower()


def canonical_model(model: str, effort: Optional[str], known_models: Iterable[str]) -> Optional[str]:
    """Resolve ``model`` against ``known_models``, stripping a matching ``-<effort>`` suffix if needed."""
    known = {norm(k) for k in known_models}
    m = norm(model)
    if m in known:
        return m
    base, suffix = split_effort_suffix(m)
    if suffix is not None and base in known and (effort is None or norm(effort) == suffix):
        return base
    return None


def lookup_rank(table: Dict[str, Dict[str, str]], model: str, effort: str) -> Optional[str]:
    """Look up ``(model, effort)`` in a normalized ``verifier_strength`` table, falling back to base slug."""
    m, e = norm(model), norm(effort)
    rank = table.get(m, {}).get(e)
    if rank is not None:
        return rank
    base, suffix = split_effort_suffix(m)
    if suffix is not None and suffix == e:
        return table.get(base, {}).get(e)
    return None


def parse_order(value: object) -> Optional[List[str]]:
    """``"a < b < c"`` -> ``["a", "b", "c"]``; None when the value is not a well-formed order."""
    if not isinstance(value, str):
        return None
    names = [part.strip() for part in value.split("<")]
    if not names or any(not _NAME.match(n) for n in names) or len({norm(n) for n in names}) != len(names):
        return None
    return names


def _strength_errors(data: Dict[str, Any]) -> List[str]:
    """Structure of the optional verifier-strength keys (a kit default must carry all three)."""
    errors: List[str] = []
    for key in ("model_order", "effort_order"):
        if key in data and parse_order(data[key]) is None:
            errors.append(f"{key} must be 'a < b < c' (distinct names, lowest first)")
    efforts = parse_order(data.get("effort_order")) if "effort_order" in data else None
    strength = data.get("verifier_strength")
    if "verifier_strength" in data:
        if not isinstance(strength, dict) or not strength:
            errors.append("verifier_strength must be a non-empty mapping model -> {effort: rank}")
        else:
            for model, row in strength.items():
                if not isinstance(row, dict) or not row:
                    errors.append(f"verifier_strength.{model} must be a non-empty mapping effort -> rank")
                    continue
                for effort, rank in row.items():
                    if rank not in TIERS:
                        errors.append(f"verifier_strength.{model}.{effort} must be one of {list(TIERS)}, found {rank!r}")
                    if efforts is not None and norm(effort) not in {norm(e) for e in efforts}:
                        errors.append(f"verifier_strength.{model}.{effort}: effort is not in effort_order")
    if "verifier_strength_decision" in data:
        dec_id = data.get("verifier_strength_decision")
        if not isinstance(dec_id, str) or not _DECISION_ID.match(dec_id.strip()):
            errors.append("verifier_strength_decision must be a vr decision id (YYYYMMDDTHHMMSSZ-xxxxxxxx)")
    return errors


def validate(data: Any) -> List[str]:
    """Every structural problem of a parsed profile (empty list: valid)."""
    if not isinstance(data, dict):
        return ["the profile must be a mapping"]
    errors: List[str] = []
    harness = data.get("harness")
    if not isinstance(harness, str) or not harness.strip():
        errors.append("harness must be a non-empty string")
    if data.get("orchestration") != ORCHESTRATION:
        errors.append(f"orchestration must be {ORCHESTRATION!r} (D8)")
    tiers = data.get("tiers")
    if not isinstance(tiers, dict):
        errors.append(f"tiers must be a mapping with {list(TIERS)}")
    else:
        if list(tiers) != list(TIERS):
            errors.append(f"tiers must be exactly {list(TIERS)} in that order (low -> high), found {list(tiers)}")
        for name, spec in tiers.items():
            if not isinstance(spec, dict) or set(spec) - {"model", "effort"} or "model" not in spec:
                errors.append(f"tiers.{name} must be {{model: ..., effort: ...}} (effort optional)")
                continue
            for key, value in spec.items():
                if not isinstance(value, str) or not value.strip():
                    errors.append(f"tiers.{name}.{key} must be a non-empty string")
    errors.extend(_strength_errors(data))
    roles = data.get("roles")
    if not isinstance(roles, dict):
        errors.append("roles must be a mapping")
    else:
        extra = sorted(str(r) for r in roles if r not in ROLES)
        if extra:
            errors.append(f"unknown role(s) {extra} (roles: {list(ROLES)}; fast_scan is now researcher)")
        for role in ROLES:
            spec = roles.get(role)
            if not isinstance(spec, dict):
                errors.append(f"roles.{role} is missing")
                continue
            tier = spec.get("tier")
            if role == "verifier":
                if tier != VERIFIER_TIER:
                    errors.append(f"roles.verifier.tier must be {VERIFIER_TIER!r} (computed per diff)")
                if not isinstance(spec.get("cross_family"), bool):
                    errors.append("roles.verifier.cross_family must be true or false")
            elif tier not in TIERS:
                errors.append(f"roles.{role}.tier must be one of {list(TIERS)}, found {tier!r}")
    return errors


def parse(text: str) -> Profile:
    """Parse and validate profile text. Raises ``ProfileError``."""
    try:
        data = miniyaml.loads(text)
    except miniyaml.MiniYamlError as exc:
        raise ProfileError(
            f"profile is outside the supported YAML subset: {exc}",
            "profiles use nested mappings, flow maps, scalars and # comments only (no `notes: >`)",
        ) from exc
    errors = validate(data)
    if errors:
        raise ProfileError("profile is invalid: " + "; ".join(errors[:4]))
    tiers = {name: {k: str(v) for k, v in spec.items()} for name, spec in data["tiers"].items()}
    strength = data.get("verifier_strength")
    return Profile(
        str(data["harness"]),
        tiers,
        bool(data["roles"]["verifier"]["cross_family"]),
        None,
        data,
        parse_order(data["model_order"]) if "model_order" in data else None,
        parse_order(data["effort_order"]) if "effort_order" in data else None,
        {str(m): {str(e): str(r) for e, r in row.items()} for m, row in strength.items()} if strength else None,
        str(data["verifier_strength_decision"]).strip() if "verifier_strength_decision" in data else None,
    )


def load(repo_root: Path) -> Optional[Profile]:
    """The installed profile of a repository, or None when none is installed."""
    path = Path(repo_root) / PROFILE_RELPATH
    if not path.is_file():
        return None
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileError(f"{PROFILE_RELPATH.as_posix()} is unreadable: {exc}") from exc
    try:
        profile = parse(text)
    except ProfileError as exc:
        raise ProfileError(f"{PROFILE_RELPATH.as_posix()}: {exc.message}", exc.hint or "re-run the installer to refresh it") from exc
    profile.path = path
    return profile


def merge_tiers(
    profile_tiers: Optional[Dict[str, Dict[str, str]]], runner_tiers: Dict[str, Dict[str, str]]
) -> Dict[str, Dict[str, str]]:
    """Launch tiers: the profile wins; a legacy runner table is used only without a profile."""
    if not profile_tiers:
        return dict(runner_tiers)
    for name, spec in runner_tiers.items():
        if profile_tiers.get(name) != spec:
            raise ProfileError(
                f"tier {name!r} conflicts: profile says {profile_tiers.get(name)}, gates.json verdict.runner.tiers says {spec}",
                "models live in the profile only: delete verdict.runner.tiers from gates.json",
            )
    return dict(profile_tiers)


# --------------------------------------------------------------------------- verifier strength (v0.7 §6)


def profile_digest(raw: bytes) -> str:
    """sha256 of a shipped profile, line endings normalised (a checkout may convert them)."""
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def load_kit_default(harness: str) -> Profile:
    """The kit's own ``profiles/<harness>.yaml`` (next to the core). Raises ``ProfileError``.

    This is the only trusted source of ``verifier_strength``; the harness name comes from the
    repository profile, so it must be a plain name (never a path). An installed copy lives inside
    the repository, so its sha256 must equal the one compiled into the core
    (``profile_hashes.PROFILE_SHA256``): an edited copy is refused, never read.
    """
    if not _NAME.match(harness):
        raise ProfileError(f"profile harness {harness!r} is not a plain name")
    path = findings.kit_dir() / "profiles" / f"{harness}.yaml"
    if not path.is_file():
        raise ProfileError(
            f"no kit default profile for harness {harness!r} ({path.name} not found in the kit's profiles/); "
            "a repository profile cannot define its own strength map"
        )
    expected = profile_hashes.PROFILE_SHA256.get(harness)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ProfileError(f"kit default profile {path.name} is unreadable: {exc}") from exc
    if expected is None:
        raise ProfileError(f"the core ships no hash for the kit default profile {harness!r}: use a profile the kit ships")
    if profile_digest(raw) != expected:
        raise ProfileError(
            f"the installed kit default profile {path.name} differs from the one this core ships (sha256 "
            f"{profile_digest(raw)[:12]}..., expected {expected[:12]}...): reinstall the kit "
            "(templates/install_into_repo.py) to restore .verifyrig/profiles/",
            "an edited copy of the kit default would let a change raise verifier strength, so it is not trusted",
        )
    try:
        profile = parse(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileError(f"kit default profile {path.name} is unreadable: {exc}") from exc
    except ProfileError as exc:
        raise ProfileError(f"kit default profile {path.name}: {exc.message}") from exc
    profile.path = path
    return profile


def _lookup(table: Optional[Dict[str, Dict[str, str]]]) -> Dict[str, Dict[str, str]]:
    return {norm(m): {norm(e): r for e, r in row.items()} for m, row in (table or {}).items()}


def strength_override_digest(repo: Profile) -> str:
    """Deterministic sha256 binding ``harness``, ``model_order``, ``effort_order``, and ``verifier_strength``."""
    payload = {
        "harness": repo.harness,
        "model_order": [norm(m) for m in repo.model_order] if repo.model_order is not None else None,
        "effort_order": [norm(e) for e in repo.effort_order] if repo.effort_order is not None else None,
        "verifier_strength": (
            {
                norm(m): {norm(e): r for e, r in sorted(row.items(), key=lambda kv: norm(kv[0]))}
                for m, row in sorted(repo.verifier_strength.items(), key=lambda kv: norm(kv[0]))
            }
            if repo.verifier_strength is not None
            else None
        ),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _decision_approval_problem(
    repo: Profile, repo_root: Path, digest: str, now: Optional[datetime]
) -> Optional[str]:
    """Return None when ``repo.verifier_strength_decision`` is an active D16 decision binding ``digest``."""
    dec_id = repo.verifier_strength_decision
    assert dec_id is not None
    try:
        store = decisions.load_store(repo_root)
    except (decisions.StoreError, decisions.DecisionError) as exc:
        return f"verifier_strength_decision {dec_id} cannot be verified ({exc})"
    at = now or decisions.utc_now()
    by_id = {r["id"]: r for r in store.records}
    rec = by_id.get(dec_id)
    if rec is None:
        return f"verifier_strength_decision {dec_id} was not found in .verifyrig/decisions.jsonl"
    state = decisions.statuses(store.records, at).get(dec_id, "unknown")
    if state != "active":
        return f"verifier_strength_decision {dec_id} is {state}, not active"
    if not decisions.scope_matches(rec, PROFILE_RELPATH.as_posix()):
        return f"verifier_strength_decision {dec_id} scope {rec['scope']} does not cover {PROFILE_RELPATH.as_posix()}"
    token = f"strength_sha256:{digest}"
    if token not in rec["statement"]:
        return f"verifier_strength_decision {dec_id} statement does not bind {token}"
    return None


def _override_reasons(repo: Profile, kit: Profile) -> List[str]:
    """Every raw addition, rank raise, or order change requested by ``repo`` over ``kit``."""
    reasons: List[str] = []
    base = _lookup(kit.verifier_strength)
    for model, row in (repo.verifier_strength or {}).items():
        for effort, rank in row.items():
            default = base.get(norm(model), {}).get(norm(effort))
            if default is None:
                reasons.append(f"adds verifier_strength {model}/{effort}: {rank} (not in the kit default)")
            elif TIER_RANK[rank] > TIER_RANK[default]:
                reasons.append(f"raises verifier_strength {model}/{effort} to {rank} (kit default: {default})")
    for key in ("model_order", "effort_order"):
        mine, theirs = getattr(repo, key), getattr(kit, key)
        if mine is not None and [norm(x) for x in mine] != [norm(x) for x in theirs or []]:
            reasons.append(f"changes {key} (kit default: {' < '.join(theirs or [])})")
    return reasons


def override_problems(
    repo: Profile,
    kit: Profile,
    *,
    repo_root: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> List[str]:
    """Every way a repository profile raises verifier strength above the kit default.

    A new ``verifier_strength`` entry, a rank above the kit default, or a changed
    ``model_order``/``effort_order`` is a verifier change. It requires ``trace-eval`` Mode B
    and an active D16 human decision referenced by ``verifier_strength_decision`` whose scope
    covers ``.verifyrig/profile.yaml`` and whose statement includes ``strength_sha256:<digest>``.
    Lowering a rank is allowed without a decision.
    """
    problems = _override_reasons(repo, kit)
    if not problems:
        return []
    digest = strength_override_digest(repo)
    shown = "; ".join(problems[:3]) + (f"; and {len(problems) - 3} more" if len(problems) > 3 else "")
    if repo_root is not None and repo.verifier_strength_decision:
        issue = _decision_approval_problem(repo, repo_root, digest, now)
        if issue is None:
            return []
        return [
            f"the repository profile {shown}: {issue} (a verifier-strength change needs trace-eval Mode B "
            f"and an active D16 decision binding strength_sha256:{digest})"
        ]
    return [
        f"the repository profile {shown}: a verifier-strength change needs trace-eval Mode B and a recorded "
        f"decision (`verifier_strength_decision` binding strength_sha256:{digest}), so it is refused "
        "(remove it from .verifyrig/profile.yaml, lower the rank, or link an active D16 decision)"
    ]


def effective_strength(
    repo: Optional[Profile], kit: Profile, *, approved: bool = False
) -> Dict[str, Dict[str, str]]:
    """Kit default ranks merged with repository overrides (all entries when ``approved``, else lower-only)."""
    table = _lookup(kit.verifier_strength)
    for model, row in _lookup(repo.verifier_strength if repo else None).items():
        for effort, rank in row.items():
            default = table.get(model, {}).get(effort)
            if approved or (default is not None and TIER_RANK[rank] < TIER_RANK[default]):
                table.setdefault(model, {})[effort] = rank
    return table


def effective_profile(repo: Optional[Profile], kit: Profile, *, approved: bool = False) -> Profile:
    """Effective ``Profile`` combining the kit default with approved repository overrides."""
    return Profile(
        kit.harness,
        copy.deepcopy(kit.tiers),
        repo.cross_family if repo is not None else kit.cross_family,
        kit.path,
        copy.deepcopy(kit.data),
        list(repo.model_order) if (approved and repo is not None and repo.model_order is not None) else list(kit.model_order or []),
        list(repo.effort_order) if (approved and repo is not None and repo.effort_order is not None) else list(kit.effort_order or []),
        effective_strength(repo, kit, approved=approved),
        repo.verifier_strength_decision if repo is not None else None,
    )


def has_approved_override(repo: Profile, kit: Profile, repo_root: Path, now: Optional[datetime] = None) -> bool:
    """True only when ``repo`` has a verifier-strength/order override backed by a valid active D16 decision."""
    if not repo.verifier_strength_decision:
        return False
    if not _override_reasons(repo, kit):
        return False
    digest = strength_override_digest(repo)
    return _decision_approval_problem(repo, repo_root, digest, now) is None


def effort_at_least(kit: Profile, effort: str, other_effort: str) -> Optional[bool]:
    """True when ``effort`` is not lower than ``other_effort`` on the kit default ``effort_order``; None if unordered."""
    efforts = [norm(e) for e in kit.effort_order or []]
    try:
        return efforts.index(norm(effort)) >= efforts.index(norm(other_effort))
    except ValueError:
        return None


def at_least(kit: Profile, model: str, effort: str, other_model: str, other_effort: str) -> Optional[bool]:
    """True when (model, effort) is not lower than (other_model, other_effort) on either axis.

    The kit default ``model_order`` and ``effort_order`` decide. None when either axis cannot be
    ordered (a name is missing from the order): the caller must not read that as a pass.
    """
    models = [norm(m) for m in kit.model_order or []]
    efforts = [norm(e) for e in kit.effort_order or []]
    m1 = canonical_model(model, effort, models)
    m2 = canonical_model(other_model, other_effort, models)
    if m1 is None or m2 is None:
        return None
    try:
        return (
            models.index(m1) >= models.index(m2)
            and efforts.index(norm(effort)) >= efforts.index(norm(other_effort))
        )
    except ValueError:
        return None
