"""Verifier findings: parse and validate ``verifyrig/findings@1`` (design v0.5 §3.1, §4).

A findings document is the only thing a verifier produces. It never carries a verdict;
``verdict.py`` computes one from it. Anything that cannot be parsed or validated is
recorded as an invalid document, which makes the verdict INCONCLUSIVE.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import jsonschema_lite

SCHEMA_ID = "verifyrig/findings@1"
SCHEMA_FILE = "findings.schema.json"
VERDICT_SCHEMA_FILE = "verdict.schema.json"
ATTESTATION_SCHEMA_FILE = "runner-attestation.schema.json"
ATTESTATION_SCHEMA_ID = "verifyrig/runner-attestation@1"
CATEGORIES = ("correctness", "contract", "decision", "test_integrity", "security", "hygiene")
LEGACY_CATEGORY = "hygiene_security"
ALL_CATEGORIES = (*CATEGORIES, LEGACY_CATEGORY)
SEVERITIES = ("blocking", "advisory")
MIN_SCENARIO_CHARS = 20
MAX_EXCERPT_LINES = 20
CLAIMED_KEYS = ("id", "status", "category", "severity", "root_cause", "path", "line", "scenario", "repro", "in_threat_model")
_DRIVE = re.compile(r"^[A-Za-z]:")


def missing_categories(categories_checked: Sequence[str], *, allow_legacy: bool = True) -> List[str]:
    """Return required categories absent from ``categories_checked`` (legacy ``hygiene_security`` covers both)."""
    checked = set(categories_checked or [])
    if allow_legacy and LEGACY_CATEGORY in checked:
        checked = checked | {"security", "hygiene"}
    return [c for c in CATEGORIES if c not in checked]


def kit_dir() -> Path:
    """The kit root (``<kit>/`` or an installed ``.verifyrig/``): parent of ``scripts/``."""
    return Path(__file__).resolve().parent.parent.parent


def schema_path(name: str) -> Path:
    return kit_dir() / "schemas" / name


def load_schema(name: str) -> Dict[str, Any]:
    """Load a shipped schema; raises ``jsonschema_lite.SchemaError`` (a config error)."""
    return jsonschema_lite.load_schema(schema_path(name))


def normalize_path(raw: object) -> Optional[str]:
    """A repository-relative POSIX path, or None when the value cannot be one."""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        return None
    path = raw.strip().replace("\\", "/")
    if path.startswith("/") or _DRIVE.match(path):
        return None
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


@dataclass
class FindingsDoc:
    valid: bool
    errors: List[str] = field(default_factory=list)
    sha256: Optional[str] = None
    data: Optional[Dict[str, Any]] = None


def _reject_constant(name: str) -> None:
    raise ValueError(f"non-standard JSON constant {name}")


def semantic_errors(doc: Dict[str, Any]) -> List[str]:
    """Rules the schema subset cannot express."""
    errors: List[str] = []
    seen = set()
    for i, item in enumerate(doc.get("findings", [])):
        fid = item.get("id")
        if fid in seen:
            errors.append(f"/findings/{i}/id: duplicate finding id {fid!r}")
        seen.add(fid)
        repro = item.get("repro")
        if isinstance(repro, dict):
            excerpt = repro.get("output_excerpt", "")
            if isinstance(excerpt, str) and len(excerpt.splitlines()) > MAX_EXCERPT_LINES:
                errors.append(f"/findings/{i}/repro/output_excerpt: more than {MAX_EXCERPT_LINES} lines")
    return errors


def validate_document(doc: Any, schema: Dict[str, Any]) -> List[str]:
    errors = jsonschema_lite.validate(doc, schema)
    if not errors and isinstance(doc, dict):
        errors = semantic_errors(doc)
    return errors


def parse(raw: Optional[bytes], schema: Dict[str, Any], missing_reason: str = "") -> FindingsDoc:
    """Parse raw bytes into a FindingsDoc. ``raw is None`` means the document is missing."""
    if raw is None:
        return FindingsDoc(False, [missing_reason or "findings document missing"])
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8-sig")
        doc = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        return FindingsDoc(False, [f"findings document is not valid JSON: {exc}"], digest)
    errors = validate_document(doc, schema)
    if errors:
        return FindingsDoc(False, errors[:20], digest)
    return FindingsDoc(True, [], digest, doc)


def rebuild(verdict_doc: Dict[str, Any]) -> Dict[str, Any]:
    """The findings document a stored verdict was computed from (for re-validation)."""
    ver = verdict_doc.get("verifier") or {}
    items = []
    for f in verdict_doc.get("findings", []):
        items.append({k: f[k] for k in CLAIMED_KEYS if k in f})
    return {
        "schema": SCHEMA_ID,
        "patch_id": verdict_doc.get("verifier_patch_id"),
        "verifier": {k: ver.get(k) for k in ("tool", "model", "model_family", "tier")},
        "coverage": verdict_doc.get("coverage"),
        "findings": items,
        "summary": verdict_doc.get("summary"),
    }
