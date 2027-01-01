"""`vr review`: the verifier brief (design v0.5 §3.3 R1) and the headless runner (S5).

The brief holds only base, head, scope, the `vr diff` command, the evidence paths, the
required tier, the output schema and, when bound, the threat model. It never holds diff
text or an author summary: the verifier derives the diff itself and echoes the patch-id
it computed. `vr review --runner` (``runner.py``) launches the configured headless
verifier with the same brief and records the verdict with ``attested_by: vr``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import findings, jsonschema_lite, patchid, verdict

BRIEF_SCHEMA = "verifyrig/brief@1"
DEFAULT_THREAT_MODEL = Path(".verifyrig") / "threat-model.md"
LENS_DIR = Path(".verifyrig") / "review-lenses"
_LENS_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def read_threat_model(
    cwd: Path,
    threat_model: Optional[str],
    *,
    repo_root: Optional[Path] = None,
    no_threat_model: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """(text, sha256) of the bound threat model, or (None, None) when none is bound."""
    if threat_model is not None and no_threat_model:
        raise verdict.ConfigError("--threat-model and --no-threat-model are mutually exclusive")
    if no_threat_model:
        return None, None
    if threat_model is not None:
        if not threat_model.strip():
            raise verdict.ConfigError("threat model path must not be empty")
        tm_path = Path(threat_model)
        if not tm_path.is_absolute():
            tm_path = Path(cwd) / tm_path
        label = threat_model
    elif repo_root is not None:
        tm_path = Path(repo_root) / DEFAULT_THREAT_MODEL
        if not tm_path.exists() and not tm_path.is_symlink():
            return None, None
        label = DEFAULT_THREAT_MODEL.as_posix()
    else:
        return None, None
    try:
        raw = tm_path.read_bytes()
    except OSError as exc:
        raise verdict.ConfigError(f"cannot read threat model {label}: {exc.strerror or exc}") from exc
    text = raw.decode("utf-8-sig", "replace").strip()
    if not text:
        raise verdict.ConfigError(f"threat model {label} is empty")
    return text, hashlib.sha256(raw).hexdigest()


def scope_arg(binding: patchid.Binding) -> str:
    return "--staged" if binding.scope == "staged" else f"--base {binding.base_sha}"


def binary_diff_paths(root: Path, binding: patchid.Binding) -> set[str]:
    """Return normalized POSIX paths marked binary (``-\\t-``) between bound trees."""
    proc = verdict._git(
        Path(root), "diff", "--numstat", "-z", "--no-renames", binding.base_tree, binding.head_tree
    )
    if proc.returncode != 0:
        return set()
    binaries: set[str] = set()
    for token in proc.stdout.decode("utf-8", "replace").split("\0"):
        if not token:
            continue
        parts = token.split("\t", 2)
        if len(parts) == 3 and parts[0] == "-" and parts[1] == "-":
            norm = findings.normalize_path(parts[2])
            if norm is not None:
                binaries.add(norm)
    return binaries


def apply_excludes(paths: Sequence[str], excludes: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Filter ``paths`` using normalized glob patterns (fail-closed if invalid or all excluded)."""
    norm_excludes: List[str] = []
    for raw in excludes:
        norm = findings.normalize_path(raw)
        if norm is None:
            raise verdict.ConfigError(f"--exclude pattern {raw!r} must be a repository-relative path or glob")
        norm_excludes.append(norm)
    kept = [p for p in paths if not any(patchid.glob_match(p, pat) for pat in norm_excludes)]
    if not kept:
        raise verdict.ConfigError(
            f"all paths were excluded by --exclude pattern(s): {', '.join(norm_excludes)}"
        )
    return sorted(set(kept)), norm_excludes


def resolve_focus_paths(diff_paths: Sequence[str], patterns: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Resolve ``--focus`` globs against ``diff_paths`` (fail-closed on invalid or unmatched patterns)."""
    norm_patterns: List[str] = []
    for raw in patterns:
        norm = findings.normalize_path(raw)
        if norm is None:
            raise verdict.ConfigError(f"--focus pattern {raw!r} must be a repository-relative path or glob")
        norm_patterns.append(norm)
    matched = sorted({p for p in diff_paths if any(patchid.glob_match(p, pat) for pat in norm_patterns)})
    if not matched:
        raise verdict.ConfigError(f"no diff paths match --focus pattern(s): {', '.join(norm_patterns)}")
    return matched, norm_patterns


def read_lenses(
    cwd: Path,
    repo_root: Path,
    cli_lenses: Sequence[str] = (),
    default_lenses: Sequence[str] = (),
) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """Resolve and load review lens markdown files (fail-closed on missing/empty/invalid specs)."""
    ordered: List[str] = []
    for raw in (*default_lenses, *cli_lenses):
        spec = str(raw).strip()
        if not spec:
            raise verdict.ConfigError("review lens name or path must not be empty")
        if spec not in ordered:
            ordered.append(spec)
    if not ordered:
        return [], None
    kit = findings.kit_dir()
    items: List[Dict[str, str]] = []
    for spec in ordered:
        cwd_cand = Path(spec) if Path(spec).is_absolute() else (Path(cwd) / spec)
        is_path_spec = "/" in spec or "\\" in spec or spec.lower().endswith(".md") or cwd_cand.exists()
        if is_path_spec:
            target = cwd_cand
            label = spec
        else:
            if not _LENS_NAME_RE.match(spec) or spec in (".", ".."):
                raise verdict.ConfigError(f"invalid review lens name {spec!r}")
            repo_cand = Path(repo_root) / LENS_DIR / f"{spec}.md"
            kit_cand = kit / "templates" / "review-lenses" / f"{spec}.md"
            if repo_cand.exists() or repo_cand.is_symlink():
                target = repo_cand
            elif kit_cand.exists() or kit_cand.is_symlink():
                target = kit_cand
            else:
                raise verdict.ConfigError(
                    f"review lens {spec!r} not found",
                    f"add {(LENS_DIR / (spec + '.md')).as_posix()} or use a built-in lens (security, state-integrity, product-contract)",
                )
            label = spec
        try:
            raw_bytes = target.read_bytes()
        except OSError as exc:
            raise verdict.ConfigError(f"cannot read review lens {label}: {exc.strerror or exc}") from exc
        text = raw_bytes.decode("utf-8-sig", "replace").strip()
        if not text:
            raise verdict.ConfigError(f"review lens {label} is empty")
        items.append({"name": label, "sha256": hashlib.sha256(raw_bytes).hexdigest(), "text": text})
    meta_payload = json.dumps(
        [{"name": item["name"], "sha256": item["sha256"]} for item in items],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return items, hashlib.sha256(meta_payload).hexdigest()


def spot_id(patterns: Sequence[str], matched_paths: Sequence[str], lens_sha: Optional[str] = None) -> str:
    """Deterministic 12-hex identifier for a ``--focus`` / ``--spot`` review."""
    obj: Dict[str, Any] = {"patterns": list(patterns), "paths": list(matched_paths)}
    if lens_sha is not None:
        obj["lens_sha256"] = lens_sha
    payload = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def write_spot_brief(root: Path, binding: patchid.Binding, sid: str, text: str, meta: Dict[str, Any]) -> Path:
    run = verdict.run_dir(root, binding.patch_id)
    run.mkdir(parents=True, exist_ok=True)
    brief_md = run / f"spot-{sid}-brief.md"
    with open(str(brief_md), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    tmp = run / f"spot-{sid}-brief.json.tmp"
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(meta, indent=2, sort_keys=True, allow_nan=False) + "\n")
    os.replace(str(tmp), str(run / f"spot-{sid}-brief.json"))
    return brief_md


def render_brief(
    binding: patchid.Binding,
    evidence: List[str],
    tier: str,
    tier_reasons: List[str],
    vr_cmd: str,
    procedure_ref: str,
    schema_ref: str,
    tm_text: Optional[str],
    tm_sha: Optional[str],
    exempt_paths: Optional[List[str]] = None,
    focus_paths: Optional[List[str]] = None,
    lenses: Optional[Sequence[Dict[str, str]]] = None,
    lenses_sha: Optional[str] = None,
    skipped_binary_count: int = 0,
) -> str:
    scope = scope_arg(binding)
    lines = [
        "# verifyrig verifier brief",
        "",
        f"Procedure and output contract: {procedure_ref}.",
        f"Output: one JSON document valid against {schema_ref}.",
        "",
        f"- scope: {binding.scope}",
        f"- base: {binding.base_ref} {binding.base_sha or '(empty tree)'}",
        f"- head: {binding.head or 'index tree ' + binding.head_tree}",
        f"- derive the diff yourself: `{vr_cmd} diff {scope}`",
        f"- echo the patch-id you compute: `{vr_cmd} patch-id {scope}`",
        f"- evidence paths (citable besides the diff): {', '.join(evidence)}",
        f"- required verifier tier: {tier}" + (f" ({'; '.join(tier_reasons)})" if tier_reasons else ""),
        f"- active human decisions (judge the `decision` category against them): `{vr_cmd} decision active`;"
        f" one record: `{vr_cmd} decision show <id>`",
        "- Windows: use `py -3` instead of `python3`.",
    ]
    if exempt_paths:
        lines.append(
            f"- verified upstream kit paths (D16-approved, exempt from manual audit; focus on the remaining diff paths): "
            f"{len(exempt_paths)} file(s) under `.verifyrig/`"
        )
    if focus_paths:
        if len(focus_paths) <= 15:
            lines.append(
                f"- spot focus paths (review ONLY these paths; spot audit does not produce a formal verdict): "
                f"{', '.join(focus_paths)}"
            )
        else:
            lines.append(
                f"- spot focus paths ({len(focus_paths)} paths; review ONLY these paths; spot audit does not produce a formal verdict):"
            )
            lines.extend(f"  - {p}" for p in focus_paths)
    if skipped_binary_count > 0:
        lines.append(
            f"- note: skipped {skipped_binary_count} binary file(s) from --spot auto-selection (pass --focus to include them)"
        )
    if tm_text is not None:
        lines += [
            "",
            f"## Threat model (sha256 {tm_sha})",
            "",
            "Set `in_threat_model: false` on any finding outside it; such findings count as PLAUSIBLE at most.",
            "",
            tm_text,
        ]
    if lenses:
        lines += [
            "",
            f"## Review lenses (sha256 {lenses_sha})",
            "",
            "Apply these additional checklists alongside all five required categories (never relax evidence requirements).",
        ]
        for item in lenses:
            lines += ["", f"### Lens: {item['name']} (sha256 {item['sha256'][:12]})", "", item["text"]]
    return "\n".join(lines) + "\n"


def evidence_paths(cfg: verdict.VerdictConfig, binding: patchid.Binding) -> List[str]:
    return list(cfg.evidence_paths) + [(verdict.RUN_DIR / binding.patch_id).as_posix() + "/"]


def write_brief(root: Path, binding: patchid.Binding, text: str, meta: Dict[str, Any]) -> Path:
    run = verdict.run_dir(root, binding.patch_id)
    run.mkdir(parents=True, exist_ok=True)
    brief_md = run / "brief.md"
    with open(str(brief_md), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    tmp = run / "brief.json.tmp"
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(meta, indent=2, sort_keys=True, allow_nan=False) + "\n")
    os.replace(str(tmp), str(run / "brief.json"))
    return brief_md


def brief_meta(
    binding: patchid.Binding,
    tier: str,
    tier_reasons: List[str],
    evidence: List[str],
    tm_sha: Optional[str],
    exempt_paths: Optional[List[str]] = None,
    focus_paths: Optional[List[str]] = None,
    focus_patterns: Optional[List[str]] = None,
    lenses: Optional[Sequence[Dict[str, str]]] = None,
    lenses_sha: Optional[str] = None,
    skipped_binary_count: int = 0,
    exclude_patterns: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "schema": BRIEF_SCHEMA,
        "patch_id": binding.patch_id,
        "scope": binding.scope,
        "base": {"ref": binding.base_ref, "sha": binding.base_sha},
        "head": binding.head,
        "head_tree": binding.head_tree,
        "required_tier": tier,
        "required_tier_reasons": tier_reasons,
        "evidence_paths": evidence,
        "threat_model_sha256": tm_sha,
    }
    if exempt_paths:
        meta["exempt_paths"] = list(exempt_paths)
    if focus_paths:
        meta["focus_paths"] = list(focus_paths)
        meta["formal_verdict"] = False
    if focus_patterns:
        meta["focus_patterns"] = list(focus_patterns)
    if exclude_patterns:
        meta["exclude_patterns"] = list(exclude_patterns)
    if skipped_binary_count > 0:
        meta["skipped_binary_count"] = skipped_binary_count
    if lenses:
        meta["lenses"] = [{"name": item["name"], "sha256": item["sha256"]} for item in lenses]
        meta["lenses_sha256"] = lenses_sha
    return meta


def prepare(
    cwd: Path,
    staged: bool = False,
    base: Optional[str] = None,
    threat_model: Optional[str] = None,
    no_threat_model: bool = False,
    focus: Optional[Sequence[str]] = None,
    spot: bool = False,
    lenses: Optional[Sequence[str]] = None,
    excludes: Optional[Sequence[str]] = None,
) -> int:
    try:
        root = patchid.repo_toplevel(cwd)
        if excludes and not (spot or focus):
            raise verdict.ConfigError("--exclude applies to --spot or --focus only")
        binding, _ = patchid.compute(root, staged=staged, base=base)
        cfg = verdict.load_config(root)
        findings.load_schema(findings.SCHEMA_FILE)  # the brief points at it: it must be usable
        stats = verdict.diff_stats(root, binding)
        review_paths, exempt_paths, _dec_id, _ = verdict.effective_review_paths(root, binding, stats.paths)
        focus_paths: Optional[List[str]] = None
        focus_patterns: Optional[List[str]] = None
        exclude_patterns: Optional[List[str]] = None
        skipped_binary = 0
        if focus:
            focus_paths, focus_patterns = resolve_focus_paths(review_paths, focus)
            if excludes:
                focus_paths, exclude_patterns = apply_excludes(focus_paths, excludes)
            focus_set = set(focus_paths)
            exclude = [p for p in stats.paths if p not in focus_set]
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exclude)
        elif spot:
            if not review_paths:
                raise verdict.ConfigError("no diff paths available for --spot review")
            binaries = binary_diff_paths(root, binding)
            non_binary = [p for p in review_paths if p not in binaries]
            if non_binary:
                focus_paths = sorted(non_binary)
                skipped_binary = len(review_paths) - len(non_binary)
            else:
                focus_paths = sorted(review_paths)
            focus_patterns = ["**"]
            if excludes:
                focus_paths, exclude_patterns = apply_excludes(focus_paths, excludes)
            focus_set = set(focus_paths)
            exclude = [p for p in stats.paths if p not in focus_set]
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exclude)
        else:
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exempt_paths) if exempt_paths else stats
        tier, tier_reasons = verdict.required_tier(eff_stats, cfg)
        tm_text, tm_sha = read_threat_model(cwd, threat_model, repo_root=root, no_threat_model=no_threat_model)
        lens_items, lens_sha = read_lenses(cwd, root, lenses or (), cfg.default_lenses)
    except (patchid.PatchIdError, verdict.ConfigError, jsonschema_lite.SchemaError) as exc:
        sys.stderr.write(f"vr review: config error: {getattr(exc, 'message', exc)}\n")
        hint = getattr(exc, "hint", "")
        if hint:
            sys.stderr.write(f"vr review: hint: {hint}\n")
        return verdict.EXIT_CONFIG

    kit = findings.kit_dir()
    vr_cmd = "python3 " + _display(kit / "scripts" / "vr.py", root)
    evidence = evidence_paths(cfg, binding)
    text = render_brief(
        binding,
        evidence,
        tier,
        tier_reasons,
        vr_cmd,
        f"`{_display(kit / 'templates' / 'verifier-brief.md', root)}`",
        f"`{_display(findings.schema_path(findings.SCHEMA_FILE), root)}`",
        tm_text,
        tm_sha,
        exempt_paths=exempt_paths or None,
        focus_paths=focus_paths,
        lenses=lens_items or None,
        lenses_sha=lens_sha,
        skipped_binary_count=skipped_binary,
    )
    meta = brief_meta(
        binding,
        tier,
        tier_reasons,
        evidence,
        tm_sha,
        exempt_paths=exempt_paths or None,
        focus_paths=focus_paths,
        focus_patterns=focus_patterns,
        lenses=lens_items or None,
        lenses_sha=lens_sha,
        skipped_binary_count=skipped_binary,
        exclude_patterns=exclude_patterns,
    )
    if focus_paths and focus_patterns:
        sid = spot_id(focus_patterns, focus_paths, lens_sha=lens_sha)
        brief_md = write_spot_brief(root, binding, sid, text, meta)
        print(f"spot brief: {brief_md.relative_to(root).as_posix()} (formal_verdict=false)")
        print(f"focus paths: {', '.join(focus_paths)}")
        if skipped_binary > 0:
            print(f"skipped binary files: {skipped_binary}")
    else:
        brief_md = write_brief(root, binding, text, meta)
        print(f"brief: {brief_md.relative_to(root).as_posix()}")
    print(f"patch-id: {binding.patch_id}")
    print(f"required tier: {tier}")
    if tm_sha is not None:
        print(f"threat model: {threat_model or DEFAULT_THREAT_MODEL.as_posix()} (sha256 {tm_sha[:12]})")
    if lens_sha is not None:
        print(f"lenses: {', '.join(item['name'] for item in lens_items)} (sha256 {lens_sha[:12]})")
    return verdict.EXIT_PASS
