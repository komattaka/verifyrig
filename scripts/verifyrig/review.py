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
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import findings, jsonschema_lite, patchid, verdict

BRIEF_SCHEMA = "verifyrig/brief@1"
DEFAULT_THREAT_MODEL = Path(".verifyrig") / "threat-model.md"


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


def spot_id(patterns: Sequence[str], matched_paths: Sequence[str]) -> str:
    """Deterministic 12-hex identifier for a ``--focus`` spot review."""
    payload = json.dumps(
        {"patterns": list(patterns), "paths": list(matched_paths)},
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
        lines.append(
            f"- spot focus paths (review ONLY these paths; spot audit does not produce a formal verdict): "
            f"{', '.join(focus_paths)}"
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
    return meta


def prepare(
    cwd: Path,
    staged: bool = False,
    base: Optional[str] = None,
    threat_model: Optional[str] = None,
    no_threat_model: bool = False,
    focus: Optional[Sequence[str]] = None,
) -> int:
    try:
        root = patchid.repo_toplevel(cwd)
        binding, _ = patchid.compute(root, staged=staged, base=base)
        cfg = verdict.load_config(root)
        findings.load_schema(findings.SCHEMA_FILE)  # the brief points at it: it must be usable
        stats = verdict.diff_stats(root, binding)
        review_paths, exempt_paths, _dec_id, _ = verdict.effective_review_paths(root, binding, stats.paths)
        focus_paths: Optional[List[str]] = None
        focus_patterns: Optional[List[str]] = None
        if focus:
            focus_paths, focus_patterns = resolve_focus_paths(review_paths, focus)
            focus_set = set(focus_paths)
            exclude = [p for p in stats.paths if p not in focus_set]
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exclude)
        else:
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exempt_paths) if exempt_paths else stats
        tier, tier_reasons = verdict.required_tier(eff_stats, cfg)
        tm_text, tm_sha = read_threat_model(cwd, threat_model, repo_root=root, no_threat_model=no_threat_model)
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
    )
    if focus_paths and focus_patterns:
        sid = spot_id(focus_patterns, focus_paths)
        brief_md = write_spot_brief(root, binding, sid, text, meta)
        print(f"spot brief: {brief_md.relative_to(root).as_posix()} (formal_verdict=false)")
        print(f"focus paths: {', '.join(focus_paths)}")
    else:
        brief_md = write_brief(root, binding, text, meta)
        print(f"brief: {brief_md.relative_to(root).as_posix()}")
    print(f"patch-id: {binding.patch_id}")
    print(f"required tier: {tier}")
    if tm_sha is not None:
        print(f"threat model: {threat_model or DEFAULT_THREAT_MODEL.as_posix()} (sha256 {tm_sha[:12]})")
    return verdict.EXIT_PASS
