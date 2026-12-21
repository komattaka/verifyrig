"""Official kit file manifest and verified upgrade integrity checks (design v0.9).

Manifest hash data lives in a pure-data canonical JSON file (``scripts/verifyrig/kit_manifest.json``)
separate from executable logic (``scripts/verifyrig/kit_manifest.py``):

- ``scripts/verifyrig/kit_manifest.py`` itself IS in ``core_files`` and ``files``, so any edit or
  deletion of verification logic is caught by hash verification.
- ``scripts/verifyrig/kit_manifest.json`` contains zero executable code, must match its exact
  canonical JSON byte representation (LF-normalized), and every single field of it
  (``schema``, ``kit_version``, ``core_files``, ``optional_files``, ``files``, ``core_tree_sha256``,
  ``kit_tree_sha256``) is cryptographically bound by ``kit_tree_sha256``.
- External JSON exports (``vr kit manifest --json`` -> ``vr kit verify --manifest FILE`` /
  ``vr ci --kit-manifest FILE``) pin the complete manifest outside the PR diff.

Per-file exemption for downstream upgrades is strictly fail-closed:
- Activates ONLY when ``verify_installed`` passes on the exact bound ``head_tree`` (zero skipped
  files, no symlinks, no gitlinks, no ``.pyc``/``.pyo``/``__pycache__``) AND an active D16 decision in
  ``.verifyrig/decisions.jsonl`` covers ``.verifyrig/scripts/verifyrig/kit_manifest.json`` and
  binds ``kit_tree_sha256:<digest>``.
- NEVER exempts project-owned configuration (``profile.yaml``, ``gates.json``, ``decisions.jsonl``,
  ``quality_gate.py``, ``.gitignore``), root ``AGENTS.md``, or application code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import KIT_VERSION, decisions, patchid

MANIFEST_SCHEMA = "verifyrig/kit-manifest@1"
DATA_RELPATH = "scripts/verifyrig/kit_manifest.json"
SELF_RELPATH = "scripts/verifyrig/kit_manifest.py"
MANAGED_SUBDIRS = ("profiles", "principles", "playbooks", "skills", "templates", "schemas", "adapters")
_MANAGED_TOP_FILES = frozenset({"AGENTS.md", "index.md"})
_MANAGED_TOP_FILES_LOWER = frozenset(p.lower() for p in _MANAGED_TOP_FILES)
_MANAGED_TOP_DIRS = frozenset((*MANAGED_SUBDIRS, "scripts"))
_MANAGED_TOP_DIRS_LOWER = frozenset(d.lower() for d in _MANAGED_TOP_DIRS)
_MANAGED_TOP_NAMES_LOWER = _MANAGED_TOP_DIRS_LOWER | _MANAGED_TOP_FILES_LOWER
CORE_HELPER_SCRIPTS = ("preflight.py", "vr.py")
BENCH_HELPER_SCRIPTS = ("run_replay.py", "replay_report.py")
SYNC_HELPER_SCRIPTS = ("sync_models.py",)
OPTIONAL_HELPER_SCRIPTS = BENCH_HELPER_SCRIPTS + SYNC_HELPER_SCRIPTS
OPTIONAL_FILES = tuple(sorted(f"scripts/{name}" for name in OPTIONAL_HELPER_SCRIPTS))
NEVER_EXEMPT_PATHS = frozenset(
    {
        ".verifyrig/profile.yaml",
        ".verifyrig/gates.json",
        ".verifyrig/decisions.jsonl",
        ".verifyrig/quality_gate.py",
        ".verifyrig/.gitignore",
        "AGENTS.md",
    }
)
_NEVER_EXEMPT_LOWER = frozenset(p.lower() for p in NEVER_EXEMPT_PATHS)
_MANIFEST_KEYS = frozenset(
    {"schema", "kit_version", "core_files", "optional_files", "files", "core_tree_sha256", "kit_tree_sha256"}
)
_HEX64 = re.compile(r"^[0-9a-f]{64}\Z")

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2
EXIT_CONFIG = 3


class ManifestError(Exception):
    """Unreadable or invalid manifest (exit 3)."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def file_digest(raw: bytes) -> str:
    """LF-normalized SHA-256 so Windows CRLF checkouts match POSIX LF deterministically."""
    normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(normalized).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def tree_digest(files: Mapping[str, str]) -> str:
    """Deterministic SHA-256 over a canonical ``{rel_path: sha256}`` map."""
    return hashlib.sha256(_canonical_json_bytes(dict(sorted(files.items())))).hexdigest()


def compute_tree_digests(
    *,
    kit_version: str,
    core_files: Sequence[str],
    optional_files: Sequence[str],
    files: Mapping[str, str],
) -> Tuple[str, str]:
    """Compute ``(core_tree_sha256, kit_tree_sha256)`` committing to every manifest field."""
    core_sorted = sorted(set(core_files))
    opt_sorted = sorted(set(optional_files))
    all_sorted = dict(sorted(files.items()))
    core_map = {p: all_sorted[p] for p in core_sorted if p in all_sorted}
    core_sha = hashlib.sha256(
        _canonical_json_bytes(
            {
                "schema": MANIFEST_SCHEMA,
                "kit_version": kit_version,
                "core_files": core_sorted,
                "files": core_map,
            }
        )
    ).hexdigest()
    kit_sha = hashlib.sha256(
        _canonical_json_bytes(
            {
                "schema": MANIFEST_SCHEMA,
                "kit_version": kit_version,
                "core_files": core_sorted,
                "optional_files": opt_sorted,
                "files": all_sorted,
            }
        )
    ).hexdigest()
    return core_sha, kit_sha


def canonical_manifest_text(doc: Mapping[str, Any]) -> str:
    """Unique canonical text representation of ``kit_manifest.json`` (LF line endings)."""
    return json.dumps(dict(doc), indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def _is_source_cache_file(path: Path) -> bool:
    """True only for standard Python cache files inside ``__pycache__/`` when scanning a source tree."""
    return "__pycache__" in path.parts or path.name == ".DS_Store" or path.suffix.lower() in (".pyc", ".pyo")


def collect_managed_files(kit_root: Path) -> Tuple[Tuple[str, ...], Dict[str, str]]:
    """Return ``(core_files, {rel_path: sha256})`` from a kit or installed ``.verifyrig`` tree.

    Includes ``scripts/verifyrig/kit_manifest.py`` in both ``core_files`` and ``files``; excludes
    only the pure-data ``scripts/verifyrig/kit_manifest.json`` itself (whose exact canonical bytes
    are committed by ``kit_tree_sha256``).
    """
    root = Path(kit_root).resolve()
    files: Dict[str, str] = {}
    core: List[str] = []

    def add(path: Path, *, is_core: bool) -> None:
        if not path.is_file() or _is_source_cache_file(path):
            return
        rel = path.relative_to(root).as_posix()
        if rel == DATA_RELPATH:
            return
        files[rel] = file_digest(path.read_bytes())
        if is_core:
            core.append(rel)

    for top in ("AGENTS.md", "index.md"):
        add(root / top, is_core=True)

    for subdir in MANAGED_SUBDIRS:
        base = root / subdir
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if not item.is_file() or _is_source_cache_file(item):
                continue
            if subdir == "templates" and item.name == "install_into_repo.py":
                continue
            if subdir == "adapters" and item.name == "trial_repo.py":
                continue
            add(item, is_core=True)

    for name in CORE_HELPER_SCRIPTS:
        add(root / "scripts" / name, is_core=True)

    for name in OPTIONAL_HELPER_SCRIPTS:
        add(root / "scripts" / name, is_core=False)

    pkg = root / "scripts" / "verifyrig"
    if pkg.is_dir():
        for item in sorted(pkg.rglob("*.py")):
            if _is_source_cache_file(item):
                continue
            add(item, is_core=True)

    return tuple(sorted(set(core))), dict(sorted(files.items()))


def compute_kit_manifest(kit_root: Path, *, kit_version: str = KIT_VERSION) -> Dict[str, Any]:
    """Build the complete canonical manifest document for ``kit_root``."""
    core_files, files = collect_managed_files(kit_root)
    core_sha, kit_sha = compute_tree_digests(
        kit_version=kit_version,
        core_files=core_files,
        optional_files=OPTIONAL_FILES,
        files=files,
    )
    return {
        "schema": MANIFEST_SCHEMA,
        "kit_version": kit_version,
        "core_files": list(core_files),
        "optional_files": sorted(set(OPTIONAL_FILES)),
        "files": files,
        "core_tree_sha256": core_sha,
        "kit_tree_sha256": kit_sha,
    }


def export_manifest(kit_root: Path) -> Dict[str, Any]:
    """Build an external JSON manifest document (includes ``kit_manifest.py`` in ``files``).

    In an installed ``.verifyrig/`` directory (slim install without optional bench/sync scripts),
    returns the validated packaged ``kit_manifest.json`` so the exported release manifest stays
    identical to the upstream kit's manifest; in the kit source repo, computes fresh hashes.
    """
    root = Path(kit_root).resolve()
    is_source_kit = (root / "templates" / "install_into_repo.py").is_file()
    if not is_source_kit:
        data_path = root / DATA_RELPATH
        if data_path.is_symlink():
            raise ManifestError(f"symlink forbidden for installed kit manifest {data_path}")
        if not data_path.is_file():
            raise ManifestError(f"missing installed kit manifest {data_path}")
        return parse_and_validate_manifest_bytes(data_path.read_bytes(), str(data_path), require_canonical=True)
    return compute_kit_manifest(root)


def update_manifest_file(kit_root: Path) -> bool:
    """Regenerate ``scripts/verifyrig/kit_manifest.json`` deterministically. Returns True if changed."""
    target = Path(kit_root).resolve() / DATA_RELPATH
    doc = compute_kit_manifest(kit_root)
    rendered = canonical_manifest_text(doc)
    if target.is_file():
        existing = target.read_bytes().replace(b"\r\n", b"\n").decode("utf-8", "replace")
        if existing == rendered:
            return False
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(str(target), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(rendered)
    return True


def _is_canonical_managed_tree_rel(rel: str) -> bool:
    """True only for exact canonical casing under managed subdirs, ``scripts/``, or managed root docs."""
    if rel in _MANAGED_TOP_FILES:
        return True
    return "/" in rel and rel.split("/", 1)[0] in _MANAGED_TOP_DIRS


def _is_managed_tree_rel(rel: str) -> bool:
    """Case-insensitive check for any entry under managed dirs or colliding with managed root docs."""
    top = rel.split("/", 1)[0].lower()
    return top in _MANAGED_TOP_NAMES_LOWER


def _is_valid_manifest_relpath(rel: str) -> bool:
    """True only for normalized, relative POSIX managed paths (no traversal, no pyc/pycache, never project config)."""
    if not isinstance(rel, str) or not rel or "\\" in rel or "\0" in rel:
        return False
    if rel.startswith("/") or rel.endswith("/") or "//" in rel:
        return False
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.lower() == "__pycache__" for p in parts):
        return False
    if parts[-1] == ".DS_Store" or parts[-1].lower().endswith((".pyc", ".pyo")):
        return False
    if rel.lower() == DATA_RELPATH.lower() or f".verifyrig/{rel}".lower() in _NEVER_EXEMPT_LOWER:
        return False
    if rel in _MANAGED_TOP_FILES:
        return True
    return "/" in rel and parts[0] in _MANAGED_TOP_DIRS


def parse_and_validate_manifest_bytes(raw: bytes, label: str, *, require_canonical: bool = True) -> Dict[str, Any]:
    """Strictly parse and cryptographically self-verify a ``kit_manifest.json`` payload."""
    try:
        normalized_bytes = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        text = normalized_bytes.decode("utf-8")
        doc = json.loads(text, parse_constant=decisions._reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ManifestError(f"cannot read manifest {label}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ManifestError(f"manifest {label} must be a JSON object")
    if set(doc.keys()) != _MANIFEST_KEYS:
        raise ManifestError(
            f"manifest {label} has unexpected or missing keys: {sorted(doc.keys())}"
        )
    if doc.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"manifest {label} must have schema {MANIFEST_SCHEMA!r}")
    kit_ver = doc.get("kit_version")
    if not isinstance(kit_ver, str) or not re.match(r"^[0-9]+\.[0-9]+\.[0-9]+\Z", kit_ver):
        raise ManifestError(f"manifest {label}: invalid kit_version {kit_ver!r}")
    files = doc.get("files")
    core_files = doc.get("core_files")
    opt_files = doc.get("optional_files")
    if not isinstance(files, dict) or not files:
        raise ManifestError(f"manifest {label}: 'files' must be a non-empty object")
    if not isinstance(core_files, list) or not all(isinstance(p, str) and p for p in core_files):
        raise ManifestError(f"manifest {label}: 'core_files' must be a list of non-empty strings")
    if core_files != sorted(set(core_files)):
        raise ManifestError(f"manifest {label}: 'core_files' must be sorted and unique")
    if not isinstance(opt_files, list) or not all(isinstance(p, str) and p for p in opt_files):
        raise ManifestError(f"manifest {label}: 'optional_files' must be a list of non-empty strings")
    if opt_files != sorted(set(opt_files)):
        raise ManifestError(f"manifest {label}: 'optional_files' must be sorted and unique")
    for rel in core_files:
        if not _is_valid_manifest_relpath(rel):
            raise ManifestError(f"manifest {label}: invalid core_files path {rel!r}")
    for rel in opt_files:
        if not _is_valid_manifest_relpath(rel):
            raise ManifestError(f"manifest {label}: invalid optional_files path {rel!r}")
    clean_files: Dict[str, str] = {}
    for k, v in files.items():
        if not isinstance(k, str) or not _is_valid_manifest_relpath(k) or not isinstance(v, str) or not _HEX64.match(v):
            raise ManifestError(f"manifest {label}: invalid file entry {k!r}")
        clean_files[k] = v
    all_manifest_paths = (*clean_files, DATA_RELPATH)
    if len({k.lower() for k in all_manifest_paths}) != len(all_manifest_paths):
        raise ManifestError(f"manifest {label}: case-colliding file entries are forbidden")
    parent_dirs_lower: set[str] = set()
    for path_key in all_manifest_paths:
        p_parts = path_key.split("/")
        for i in range(1, len(p_parts)):
            parent_dirs_lower.add("/".join(p_parts[:i]).lower())
    for k in all_manifest_paths:
        if k.lower() in parent_dirs_lower:
            raise ManifestError(f"manifest {label}: file entry {k!r} collides with a directory prefix")
    if SELF_RELPATH not in core_files or SELF_RELPATH not in clean_files:
        raise ManifestError(f"manifest {label}: {SELF_RELPATH} must be present in core_files and files")
    for rel in core_files:
        if rel not in clean_files:
            raise ManifestError(f"manifest {label}: core file {rel!r} missing from 'files'")
    if set(clean_files) != (set(core_files) | set(opt_files)):
        extra = sorted(set(clean_files) - (set(core_files) | set(opt_files)))
        missing = sorted((set(core_files) | set(opt_files)) - set(clean_files))
        raise ManifestError(f"manifest {label}: files must match core_files|optional_files (extra={extra}, missing={missing})")
    exp_core_sha, exp_kit_sha = compute_tree_digests(
        kit_version=kit_ver,
        core_files=core_files,
        optional_files=opt_files,
        files=clean_files,
    )
    if doc.get("core_tree_sha256") != exp_core_sha:
        raise ManifestError(f"manifest {label}: core_tree_sha256 does not match core_files/files")
    if doc.get("kit_tree_sha256") != exp_kit_sha:
        raise ManifestError(f"manifest {label}: kit_tree_sha256 does not match manifest fields")
    if require_canonical and text != canonical_manifest_text(doc):
        raise ManifestError(f"manifest {label}: non-canonical JSON bytes (unhashed whitespace or formatting)")
    return doc


def _load_packaged_manifest() -> Optional[Dict[str, Any]]:
    path = Path(__file__).resolve().with_name("kit_manifest.json")
    if not path.is_file():
        return None
    try:
        return parse_and_validate_manifest_bytes(path.read_bytes(), str(path), require_canonical=True)
    except (OSError, ManifestError):
        return None


_PACKAGED = _load_packaged_manifest()
CORE_FILES: Tuple[str, ...] = tuple(_PACKAGED["core_files"]) if _PACKAGED else ()
KIT_FILES_SHA256: Dict[str, str] = dict(_PACKAGED["files"]) if _PACKAGED else {}
CORE_TREE_SHA256: str = str(_PACKAGED["core_tree_sha256"]) if _PACKAGED else ""
KIT_TREE_SHA256: str = str(_PACKAGED["kit_tree_sha256"]) if _PACKAGED else ""


def _check_git_managed_entry(
    source: str, mode: str, obj_type: Optional[str], full_rel: str, problems: List[str]
) -> None:
    top_root = full_rel.split("/", 1)[0]
    if top_root.lower() == ".verifyrig" and top_root != ".verifyrig":
        problems.append(f"case-variant root kit entry forbidden in managed kit tree ({source}): {full_rel}")
        return
    if full_rel == ".verifyrig":
        if mode == "160000":
            problems.append(f"gitlink (160000) forbidden in managed kit tree ({source}): {full_rel}")
        elif mode == "120000":
            problems.append(f"symlink (120000) forbidden in managed kit tree ({source}): {full_rel}")
        elif obj_type is not None and obj_type != "tree":
            problems.append(f"non-tree entry ({mode} {obj_type}) forbidden in managed kit tree ({source}): {full_rel}")
        return
    if not full_rel.startswith(".verifyrig/"):
        return
    rel = full_rel[len(".verifyrig/") :]
    first = rel.split("/", 1)[0].lower()
    if first == "__pycache__" or ("/" not in rel and rel.lower().endswith((".pyc", ".pyo"))):
        problems.append(f"tracked bytecode file forbidden in managed kit tree ({source}): {full_rel}")
        return
    if not _is_managed_tree_rel(rel):
        return
    if not _is_canonical_managed_tree_rel(rel):
        problems.append(f"case-variant managed kit entry forbidden ({source}): {full_rel}")
        return
    if mode == "160000":
        problems.append(f"gitlink (160000) forbidden in managed kit tree ({source}): {full_rel}")
    elif mode == "120000":
        problems.append(f"symlink (120000) forbidden in managed kit tree ({source}): {full_rel}")
    elif obj_type is not None and obj_type != "blob":
        problems.append(f"non-blob entry ({mode} {obj_type}) forbidden in managed kit tree ({source}): {full_rel}")
    elif any(p.lower() == "__pycache__" for p in rel.split("/")) or rel.lower().endswith((".pyc", ".pyo")):
        problems.append(f"tracked bytecode file forbidden in managed kit tree ({source}): {full_rel}")


def _check_root_case_variants(
    repo_root: Path, tree_ref: str, problems: List[str], label: str
) -> None:
    root_proc = patchid._run(["git", "ls-tree", "-z", tree_ref], repo_root, patchid._real_env())
    if root_proc.returncode != 0:
        problems.append(f"cannot inspect repository root in {label}")
        return
    for rec in root_proc.stdout.split(b"\0"):
        if not rec:
            continue
        _meta, _, raw_name = rec.partition(b"\t")
        if not raw_name:
            continue
        name = raw_name.decode("utf-8", "replace")
        if name.lower() == ".verifyrig" and name != ".verifyrig":
            problems.append(f"case-variant root kit entry forbidden in {label}: {name}")


def _git_forbidden_managed_entries(repo_root: Path) -> List[str]:
    """Reject gitlinks, symlinks, case-variants, and tracked bytecode in git index or ``HEAD^{tree}``."""
    env = patchid._real_env()
    top_proc = patchid._run(["git", "rev-parse", "--show-toplevel"], repo_root, env)
    if top_proc.returncode != 0:
        return []
    top_str = top_proc.stdout.decode("utf-8", "replace").strip()
    if not top_str:
        return []
    if os.path.normcase(str(Path(top_str).resolve())) != os.path.normcase(str(repo_root)):
        return []

    problems: List[str] = []
    idx_proc = patchid._run(["git", "ls-files", "-s", "-z", "--", ":(icase).verifyrig"], repo_root, env)
    if idx_proc.returncode != 0:
        problems.append("cannot inspect .verifyrig/ in git index")
    else:
        for rec in idx_proc.stdout.split(b"\0"):
            if not rec:
                continue
            meta, _, raw_path = rec.partition(b"\t")
            if not raw_path:
                continue
            parts = meta.decode("ascii", "replace").split()
            if len(parts) < 3:
                continue
            _check_git_managed_entry("index", parts[0], None, raw_path.decode("utf-8", "replace"), problems)

    head_proc = patchid._run(["git", "rev-parse", "--verify", "--quiet", "HEAD^{tree}"], repo_root, env)
    if head_proc.returncode == 0 and head_proc.stdout.strip():
        _check_root_case_variants(repo_root, "HEAD^{tree}", problems, "HEAD^{tree}")
        tree_proc = patchid._run(["git", "ls-tree", "-r", "-z", "HEAD^{tree}", "--", ".verifyrig"], repo_root, env)
        if tree_proc.returncode != 0:
            problems.append("cannot inspect .verifyrig/ in HEAD^{tree}")
        else:
            for rec in tree_proc.stdout.split(b"\0"):
                if not rec:
                    continue
                meta, _, raw_path = rec.partition(b"\t")
                if not raw_path:
                    continue
                parts = meta.decode("ascii", "replace").split()
                if len(parts) < 3:
                    continue
                _check_git_managed_entry("HEAD", parts[0], parts[1], raw_path.decode("utf-8", "replace"), problems)
    return problems


def _load_tree_manifest(
    repo_root: Path, head_tree: str
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Load and cryptographically validate ``.verifyrig/scripts/verifyrig/kit_manifest.json`` from ``head_tree``."""
    proc = patchid._run(
        ["git", "ls-tree", "-z", head_tree, "--", f".verifyrig/{DATA_RELPATH}"],
        Path(repo_root),
        patchid._real_env(),
    )
    if proc.returncode != 0:
        return None, [f"cannot inspect .verifyrig/{DATA_RELPATH} in tree {head_tree[:12]}"]
    recs = [r for r in proc.stdout.split(b"\0") if r]
    if not recs:
        return None, [f"missing kit manifest in bound tree: .verifyrig/{DATA_RELPATH}"]
    meta, _, _ = recs[0].partition(b"\t")
    parts = meta.decode("ascii", "replace").split()
    if len(parts) < 3:
        return None, [f"malformed ls-tree entry for .verifyrig/{DATA_RELPATH}"]
    mode, obj_type, oid = parts[0], parts[1], parts[2]
    if mode == "120000" or obj_type != "blob":
        return None, [f"non-blob entry ({mode} {obj_type}) forbidden for .verifyrig/{DATA_RELPATH}"]
    blob = patchid._run(["git", "cat-file", "blob", oid], Path(repo_root), patchid._real_env())
    if blob.returncode != 0:
        return None, [f"cannot read .verifyrig/{DATA_RELPATH} from git object database"]
    try:
        return parse_and_validate_manifest_bytes(blob.stdout, f"{head_tree[:12]}:.verifyrig/{DATA_RELPATH}"), []
    except ManifestError as exc:
        return None, [exc.message]


def _verify_against_tree(
    repo_root: Path,
    head_tree: str,
    manifest_doc: Dict[str, Any],
) -> List[str]:
    """Verify the exact git ``head_tree`` under ``.verifyrig/`` (zero skips, rejects symlinks/gitlinks/.pyc)."""
    core_files: Sequence[str] = manifest_doc["core_files"]
    expected_files: Mapping[str, str] = manifest_doc["files"]
    allowed_set = set(expected_files) | {DATA_RELPATH}

    proc = patchid._run(
        ["git", "ls-tree", "-r", "-z", head_tree, "--", ".verifyrig"],
        Path(repo_root),
        patchid._real_env(),
    )
    if proc.returncode != 0:
        return [f"cannot inspect .verifyrig/ in tree {head_tree[:12]}"]
    entries: Dict[str, Tuple[str, str, str]] = {}  # rel_under_vr -> (mode, obj_type, oid)
    problems: List[str] = []
    _check_root_case_variants(Path(repo_root), head_tree, problems, f"bound tree {head_tree[:12]}")
    for rec in proc.stdout.split(b"\0"):
        if not rec:
            continue
        meta, _, raw_path = rec.partition(b"\t")
        if not raw_path:
            continue
        parts = meta.decode("ascii", "replace").split()
        if len(parts) < 3:
            continue
        mode, obj_type, oid = parts[0], parts[1], parts[2]
        full_rel = raw_path.decode("utf-8", "replace")
        if full_rel == ".verifyrig":
            if mode in ("120000", "160000") or obj_type != "tree":
                problems.append(f"non-tree entry ({mode} {obj_type}) forbidden for .verifyrig in bound tree")
            continue
        if not full_rel.startswith(".verifyrig/"):
            continue
        rel = full_rel[len(".verifyrig/") :]
        entries[rel] = (mode, obj_type, oid)

    for rel in (*core_files, DATA_RELPATH):
        if rel not in entries:
            problems.append(f"missing core kit file in bound tree: .verifyrig/{rel}")
    for rel, (mode, obj_type, oid) in sorted(entries.items()):
        first = rel.split("/", 1)[0].lower()
        if first == "__pycache__" or ("/" not in rel and rel.lower().endswith((".pyc", ".pyo"))):
            problems.append(f"tracked bytecode file forbidden in managed kit tree: .verifyrig/{rel}")
            continue
        if not _is_managed_tree_rel(rel):
            continue
        if not _is_canonical_managed_tree_rel(rel):
            problems.append(f"case-variant managed kit entry forbidden in bound tree: .verifyrig/{rel}")
            continue
        if mode == "120000":
            problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{rel}")
            continue
        if obj_type != "blob" or mode == "160000":
            problems.append(f"non-blob entry ({mode} {obj_type}) forbidden in managed kit tree: .verifyrig/{rel}")
            continue
        if rel not in allowed_set:
            problems.append(f"unexpected file in managed kit tree: .verifyrig/{rel}")
            continue
        if rel == DATA_RELPATH:
            blob = patchid._run(["git", "cat-file", "blob", oid], Path(repo_root), patchid._real_env())
            if blob.returncode != 0:
                problems.append(f"cannot read .verifyrig/{rel} from git object database")
                continue
            expected_raw = canonical_manifest_text(manifest_doc).encode("utf-8")
            if blob.stdout.replace(b"\r\n", b"\n").replace(b"\r", b"\n") != expected_raw:
                problems.append(f"manifest mismatch for .verifyrig/{rel}")
            continue
        if rel in expected_files:
            blob = patchid._run(["git", "cat-file", "blob", oid], Path(repo_root), patchid._real_env())
            if blob.returncode != 0:
                problems.append(f"cannot read .verifyrig/{rel} from git object database")
                continue
            actual = file_digest(blob.stdout)
            if actual != expected_files[rel]:
                problems.append(
                    f"hash mismatch for .verifyrig/{rel} (expected {expected_files[rel][:12]}, got {actual[:12]})"
                )
    return problems


def _load_installed_disk_manifest(vr_dir: Path) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    path = vr_dir / DATA_RELPATH
    if path.is_symlink():
        return None, [f"symlink forbidden in managed kit tree: .verifyrig/{DATA_RELPATH}"]
    if not path.is_file():
        return None, [f"missing kit manifest: .verifyrig/{DATA_RELPATH}"]
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, [f"cannot read .verifyrig/{DATA_RELPATH}: {exc.strerror or exc}"]
    try:
        return parse_and_validate_manifest_bytes(raw, f".verifyrig/{DATA_RELPATH}", require_canonical=True), []
    except ManifestError as exc:
        return None, [exc.message]


def verify_installed(
    repo_root: Path,
    manifest_path: Optional[Path] = None,
    *,
    head_tree: Optional[str] = None,
) -> List[str]:
    """Verify installed ``.verifyrig/`` files against the installed or external manifest.

    Returns a list of problem strings (empty list == verified clean). Raises ``ManifestError``
    when an external ``manifest_path`` is unreadable or malformed.
    """
    root = Path(repo_root).resolve()
    external_doc: Optional[Dict[str, Any]] = None
    if manifest_path is not None:
        try:
            raw = Path(manifest_path).read_bytes()
        except OSError as exc:
            raise ManifestError(f"cannot read external manifest {manifest_path}: {exc.strerror or exc}") from exc
        external_doc = parse_and_validate_manifest_bytes(raw, str(manifest_path), require_canonical=False)

    if head_tree is not None:
        if external_doc is not None:
            manifest_doc = external_doc
        else:
            manifest_doc, load_probs = _load_tree_manifest(root, head_tree)
            if load_probs or manifest_doc is None:
                return load_probs
        return _verify_against_tree(root, head_tree, manifest_doc)

    vr_dir = root / ".verifyrig"
    if vr_dir.is_symlink():
        return ["symlink forbidden for .verifyrig/ root directory"]
    if not vr_dir.is_dir():
        return [".verifyrig/ directory is missing"]

    if external_doc is not None:
        manifest_doc = external_doc
    else:
        manifest_doc, load_probs = _load_installed_disk_manifest(vr_dir)
        if load_probs or manifest_doc is None:
            return load_probs

    core_files: Sequence[str] = manifest_doc["core_files"]
    expected_files: Mapping[str, str] = manifest_doc["files"]
    allowed_set = set(expected_files) | {DATA_RELPATH}

    problems: List[str] = []
    try:
        for root_child in sorted(root.iterdir()):
            if root_child.name.lower() == ".verifyrig" and root_child.name != ".verifyrig":
                problems.append(f"case-variant root kit entry forbidden on disk: {root_child.name}")
    except OSError as exc:
        problems.append(f"cannot inspect repository root directory: {exc.strerror or exc}")

    for rel in (*core_files, DATA_RELPATH):
        dst = vr_dir / rel
        if dst.is_symlink():
            problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{rel}")
        elif not dst.is_file():
            problems.append(f"missing core kit file: .verifyrig/{rel}")

    allowed_dirs: set[str] = set()
    for rel in allowed_set:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            allowed_dirs.add("/".join(parts[:i]))

    seen_on_disk: set[str] = set()
    try:
        vr_children = sorted(vr_dir.iterdir())
    except OSError as exc:
        problems.append(f"cannot inspect .verifyrig/ directory: {exc.strerror or exc}")
        vr_children = []
    for child in vr_children:
        name = child.name
        low = name.lower()
        if low == "__pycache__":
            problems.append(
                f"bytecode cache directory forbidden in managed kit tree: .verifyrig/{name} "
                "(remove __pycache__ or re-run install_into_repo.py)"
            )
            continue
        if low.endswith((".pyc", ".pyo")):
            problems.append(f"unexpected bytecode file in managed kit tree: .verifyrig/{name}")
            continue
        if low in _MANAGED_TOP_FILES_LOWER:
            if child.is_symlink():
                problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{name}")
            elif name not in _MANAGED_TOP_FILES:
                problems.append(f"case-variant managed kit entry forbidden: .verifyrig/{name}")
            elif child.is_dir():
                problems.append(f"unexpected directory in managed kit tree: .verifyrig/{name}")
            else:
                seen_on_disk.add(name)
            continue
        if low in _MANAGED_TOP_DIRS_LOWER:
            if child.is_symlink():
                problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{name}")
            elif name not in _MANAGED_TOP_DIRS:
                problems.append(f"case-variant managed kit directory forbidden: .verifyrig/{name}")
            elif not child.is_dir():
                problems.append(f"unexpected non-directory in managed kit tree: .verifyrig/{name}")
            else:
                for item in sorted(child.rglob("*")):
                    if item.is_symlink():
                        rel = item.relative_to(vr_dir).as_posix()
                        problems.append(f"symlink forbidden in managed kit tree: .verifyrig/{rel}")
                        continue
                    if item.is_dir():
                        rel = item.relative_to(vr_dir).as_posix()
                        if item.name.lower() == "__pycache__":
                            problems.append(
                                f"bytecode cache directory forbidden in managed kit tree: .verifyrig/{rel} "
                                "(remove __pycache__ or re-run install_into_repo.py)"
                            )
                        elif rel not in allowed_dirs:
                            problems.append(f"unexpected directory in managed kit tree: .verifyrig/{rel}")
                        continue
                    if item.is_file():
                        rel = item.relative_to(vr_dir).as_posix()
                        if item.name == ".DS_Store":
                            continue
                        seen_on_disk.add(rel)

    for rel in (*core_files, DATA_RELPATH):
        if rel not in seen_on_disk:
            already = any(
                (f".verifyrig/{rel}" in p) and ("missing core kit file" in p or "symlink forbidden" in p)
                for p in problems
            )
            if not already:
                problems.append(f"missing core kit file (or case mismatch): .verifyrig/{rel}")

    for rel in sorted(seen_on_disk):
        if rel not in allowed_set:
            problems.append(f"unexpected file in managed kit tree: .verifyrig/{rel}")
            continue
        dst = vr_dir / rel
        if dst.is_symlink() or not dst.is_file():
            continue  # already reported above
        if rel == DATA_RELPATH:
            try:
                actual_raw = dst.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            except OSError as exc:
                problems.append(f"cannot read .verifyrig/{rel}: {exc.strerror or exc}")
                continue
            if actual_raw != canonical_manifest_text(manifest_doc).encode("utf-8"):
                problems.append(f"manifest mismatch for .verifyrig/{rel}")
            continue
        if rel in expected_files:
            try:
                actual = file_digest(dst.read_bytes())
            except OSError as exc:
                problems.append(f"cannot read .verifyrig/{rel}: {exc.strerror or exc}")
                continue
            if actual != expected_files[rel]:
                problems.append(
                    f"hash mismatch for .verifyrig/{rel} (expected {expected_files[rel][:12]}, got {actual[:12]})"
                )
    problems.extend(_git_forbidden_managed_entries(root))
    return list(dict.fromkeys(problems))


def _active_manifest_digests(repo_root: Path, *, head_tree: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    root = Path(repo_root).resolve()
    if head_tree is not None:
        return _load_tree_manifest(root, head_tree)
    return _load_installed_disk_manifest(root / ".verifyrig")


def approved_upgrade_decisions(
    repo_root: Path,
    now: Optional[datetime] = None,
    *,
    expected_kit_tree_sha256: Optional[str] = None,
    head_tree: Optional[str] = None,
) -> Tuple[List[str], Optional[str]]:
    """Return all active D16 decision IDs (newest first) approving ``kit_tree_sha256``."""
    kit_sha = expected_kit_tree_sha256
    if not kit_sha:
        doc, probs = _active_manifest_digests(repo_root, head_tree=head_tree)
        if probs or doc is None:
            return [], probs[0] if probs else "kit manifest digest is missing"
        kit_sha = str(doc["kit_tree_sha256"])
    try:
        store = decisions.load_store(Path(repo_root))
    except (decisions.StoreError, decisions.DecisionError) as exc:
        return [], f"cannot verify D16 upgrade decision ({exc})"
    at = now or decisions.utc_now()
    token = f"kit_tree_sha256:{kit_sha}"
    target_path = f".verifyrig/{DATA_RELPATH}"
    matched: List[str] = []
    for rec in reversed(decisions.active_records(store.records, at)):
        if not decisions.scope_matches(rec, target_path):
            continue
        stmt = str(rec.get("statement") or "").lower()
        if token in stmt:
            matched.append(str(rec["id"]))
    if matched:
        return matched, None
    return (
        [],
        f"no active D16 decision covering {target_path} binds {token}",
    )


def approved_upgrade_decision(
    repo_root: Path,
    now: Optional[datetime] = None,
    *,
    expected_kit_tree_sha256: Optional[str] = None,
    head_tree: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Find the newest active D16 decision approving ``kit_tree_sha256`` of the installed/bound manifest."""
    ids, err = approved_upgrade_decisions(
        repo_root,
        now=now,
        expected_kit_tree_sha256=expected_kit_tree_sha256,
        head_tree=head_tree,
    )
    return (ids[0], None) if ids else (None, err)


def verified_upgrade_exempt_paths(
    repo_root: Path,
    diff_paths: Sequence[str],
    *,
    head_tree: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Tuple[List[str], Optional[str], List[str]]:
    """Return ``(exempt_paths, decision_id, reasons)`` for per-file verified kit upgrade exemption.

    Fail-closed: returns empty ``exempt_paths`` whenever manifest verification fails on the exact
    ``head_tree`` (or disk) or no active D16 decision approves ``kit_tree_sha256``.
    Project-owned files and app code are NEVER exempt.
    """
    if not any(p.startswith(".verifyrig/") for p in diff_paths):
        return [], None, []
    manifest_doc, load_probs = _active_manifest_digests(repo_root, head_tree=head_tree)
    if load_probs or manifest_doc is None:
        return [], None, load_probs
    problems = verify_installed(repo_root, head_tree=head_tree)
    if problems:
        return [], None, problems
    dec_id, dec_err = approved_upgrade_decision(
        repo_root, now=now, expected_kit_tree_sha256=str(manifest_doc["kit_tree_sha256"])
    )
    if dec_id is None:
        return [], None, [dec_err or "no active D16 kit upgrade decision"]
    managed = {
        f".verifyrig/{rel}" for rel in manifest_doc["files"] if _is_valid_manifest_relpath(rel)
    } | {f".verifyrig/{DATA_RELPATH}"}
    managed -= NEVER_EXEMPT_PATHS
    exempt = [p for p in diff_paths if p in managed]
    return exempt, dec_id, []


def _kit_source_for_export(cwd: Path) -> Path:
    """Choose ``.verifyrig/`` inside a repo when installed, else the kit repo root itself."""
    try:
        root = patchid.repo_toplevel(cwd)
    except patchid.PatchIdError:
        root = Path(cwd).resolve()
    if (root / ".verifyrig" / SELF_RELPATH).is_file():
        return root / ".verifyrig"
    if (root / SELF_RELPATH).is_file():
        return root
    raise ManifestError(f"cannot locate verifyrig files under {root}")


def run(cwd: Path, args: Any) -> int:
    """Dispatch ``vr kit <verify|manifest>``."""
    cmd = getattr(args, "kit_command", None)
    if cmd == "manifest":
        try:
            src = _kit_source_for_export(cwd)
            doc = export_manifest(src)
        except ManifestError as exc:
            sys.stderr.write(f"vr kit manifest: config error: {exc.message}\n")
            return EXIT_CONFIG
        rendered = canonical_manifest_text(doc)
        out = getattr(args, "out", None)
        if out is not None:
            out_path = Path(out)
            if not out_path.is_absolute():
                out_path = Path(cwd) / out_path
            try:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with open(str(out_path), "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(rendered)
            except OSError as exc:
                sys.stderr.write(f"vr kit manifest: config error: cannot write {out_path}: {exc.strerror or exc}\n")
                return EXIT_CONFIG
        if getattr(args, "json", False) or out is None:
            if getattr(args, "json", False):
                sys.stdout.write(rendered)
            else:
                print(f"kit_version: {doc['kit_version']}")
                print(f"core_tree_sha256: {doc['core_tree_sha256']}")
                print(f"kit_tree_sha256: {doc['kit_tree_sha256']}")
                print(f"files: {len(doc['files'])} ({len(doc['core_files'])} core)")
        return EXIT_OK

    if cmd == "verify":
        ext_doc: Optional[Dict[str, Any]] = None
        try:
            root = patchid.repo_toplevel(cwd)
            mpath = Path(args.manifest) if getattr(args, "manifest", None) else None
            if mpath is not None:
                if not mpath.is_absolute():
                    mpath = Path(cwd) / mpath
                try:
                    ext_raw = mpath.read_bytes()
                except OSError as exc:
                    raise ManifestError(f"cannot read external manifest {mpath}: {exc.strerror or exc}") from exc
                ext_doc = parse_and_validate_manifest_bytes(ext_raw, str(mpath), require_canonical=False)
            problems = verify_installed(root, manifest_path=mpath)
        except (patchid.PatchIdError, ManifestError) as exc:
            sys.stderr.write(f"vr kit verify: config error: {getattr(exc, 'message', exc)}\n")
            return EXIT_CONFIG
        active_doc = ext_doc if ext_doc is not None else _active_manifest_digests(root)[0]
        core_sha = str(active_doc["core_tree_sha256"]) if active_doc else CORE_TREE_SHA256
        kit_sha = str(active_doc["kit_tree_sha256"]) if active_doc else KIT_TREE_SHA256
        dec_id, dec_err = (
            approved_upgrade_decision(root, expected_kit_tree_sha256=kit_sha) if not problems else (None, None)
        )
        payload = {
            "ok": len(problems) == 0,
            "kit_version": KIT_VERSION,
            "core_tree_sha256": core_sha,
            "kit_tree_sha256": kit_sha,
            "approved_decision": dec_id,
            "approval_note": dec_err,
            "problems": problems,
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
        elif problems:
            print(f"kit verify: INCONCLUSIVE ({len(problems)} problem(s))")
            for p in problems:
                print(f"  - {p}")
        else:
            note = f"D16 approved ({dec_id})" if dec_id else f"no D16 upgrade approval ({dec_err})"
            print(
                f"kit verify: PASS (core_tree_sha256={core_sha[:12]}, "
                f"kit_tree_sha256={kit_sha[:12]}; {note})"
            )
        return EXIT_OK if not problems else EXIT_INCONCLUSIVE

    sys.stderr.write(f"vr kit: unknown subcommand {cmd!r}\n")
    return EXIT_CONFIG
