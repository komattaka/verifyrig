"""`vr review --runner`: the independent headless verifier (design v0.5 §2, §3.3 R1-R3, S5).

The core launches the configured verifier process itself, in a disposable detached
checkout (a linked worktree, or with ``"isolation": "clone"`` a standalone clone) at the bound code state, hands it the brief (never diff text, never an author
summary), and reads its output with a fail-closed extractor. Only this path may record
``attested_by: vr``: the author context never relays the findings.

``gates.json`` ``verdict.runner`` (examples in ``adapters/<tool>/runner.json``)::

    {"tool": "claude-code", "argv": ["claude", "-p", "--model", "{model}", ...],
     "extract": "claude-json", "stdin": "brief", "model_family": "claude",
     "timeout_seconds": 1800, "isolation": "worktree+tools-allowlist"}

The model and effort per tier come from the profile (``.verifyrig/profile.yaml`` ``tiers``).
A legacy ``tiers`` object in ``verdict.runner`` is honoured only without an installed profile;
when both define a tier differently it is a configuration error.

``isolation`` is ``worktree`` (the default) or ``clone``, optionally followed by ``+label`` words that
only describe the tool's own restrictions (``worktree+tools-allowlist``); any other kind is a configuration
error. A linked worktree keeps its git directory inside the author repository, which a tool sandbox that
confines the verifier to the workspace cannot reach (``not a git repository``): ``clone`` gives the verifier a
self-contained repository with no remote and no alternates instead (see ``DisposableClone``).

Placeholders in ``argv``: ``{worktree}`` (the disposable checkout, whichever kind), ``{schema}`` (path of the runner copy of the
findings schema), ``{schema_json}`` (its content), ``{model}``, ``{effort}``, ``{prompt}``
(the full brief text), ``{last_message}`` (a file outside both trees the tool writes its
last message to) and ``{settings}`` (an inline JSON object with a narrow ``permissions.allow``
list for the verifier, see ``verifier_settings``). An unknown placeholder is a configuration error.

Two opt-in keys adapt a tool's quirks without touching the strict schema or the verdict rules:
``"schema_dialect": "gemini"`` makes ``{schema}``/``{schema_json}`` the Gemini function-declaration
subset derived by ``gemini_schema``, and ``"effort_from_slug": true`` makes ``{effort}`` follow
an effort suffix of the model slug (see ``reconcile_effort``).

The runner copy is the canonical findings schema without the annotation keywords vendor
validators reject (``claude -p --json-schema`` fails on the draft 2020-12 ``$schema``). The
canonical file is never changed, and the output is always validated against it by the kit's
own validator; a transport schema only shapes what the model emits.

Every way the run can go wrong ends INCONCLUSIVE, never PASS: a non-zero or unknown exit,
a timeout, a refusal, a run stopped by a denied action, output no extractor can parse, or
any change to the author tree during the run. A denied tool call the verifier recovered
from (the run finished with success and a structured findings document) is recorded as
outcome ``recovered`` with its count; it does not void the run by itself, because the
verdict rules still require that document to be schema-valid, bound to the patch-id and
complete (every diff path, all five categories). Design §9 D9. Honest limit (R3, D14): the
isolation is the disposable worktree or clone plus a before/after snapshot of the author repository
(see ``tree_snapshot`` for exactly what it covers); the core cannot stop a non-sandboxed
verifier from running arbitrary code, writing outside the repository or using the network.
Every run writes ``run/<patch-id>/runner.json``, whose sha256 the verdict carries (D12).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import KIT_VERSION, decisions, findings, jsonschema_lite, patchid, profiles, review, verdict

EXTRACTORS = ("raw", "claude-json", "codex-last-message", "agy-json", "grok-json")
RUNNER_KEYS = ("tool", "argv", "extract", "stdin", "model_family", "tiers", "timeout_seconds", "isolation",
               "schema_dialect", "effort_from_slug", "env_allow")
SCHEMA_DIALECTS = ("json-schema", "gemini")
ISOLATION_KINDS = ("worktree", "clone")
PLACEHOLDERS = ("worktree", "schema", "schema_json", "model", "effort", "prompt", "last_message", "settings")
DEFAULT_TIMEOUT = 1800
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
BASE_ENV_ALLOW = (
    # POSIX / cross-platform execution essentials
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
    "TERM", "COLORTERM", "NO_COLOR", "USER", "LOGNAME", "SHELL", "TZ",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "PYTHONUTF8", "PYTHONIOENCODING", "VIRTUAL_ENV",
    # Windows process/CLI essentials
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "TEMP", "TMP", "PATHEXT",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS", "OS", "PROCESSOR_ARCHITECTURE",
)
_BASE_ENV_ALLOW = BASE_ENV_ALLOW
_TOOL_ENV_ALLOW = {
    "claude-code": (
        "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH",
    ),
    "codex": ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"),
    "antigravity": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ACCOUNT", "AGY_CONFIG_DIR"),
    "grok-build": ("XAI_API_KEY", "GROK_API_KEY"),
}
VR_RELPATH = Path(".verifyrig") / "scripts" / "vr.py"
_LOCAL_STAGE_SKIP_DIRS = frozenset(("run", "verdicts", "telemetry", "__pycache__"))
_LOCAL_STAGE_SKIP_SUFFIXES = frozenset((".pyc", ".pyo"))


# --------------------------------------------------------------------------- configuration


@dataclass
class RunnerConfig:
    tool: str
    argv: List[str]
    extract: str
    stdin: str = "brief"
    model_family: Optional[str] = None
    tiers: Dict[str, Dict[str, str]] = field(default_factory=dict)
    timeout_seconds: int = DEFAULT_TIMEOUT
    isolation: str = "worktree"
    schema_dialect: str = "json-schema"
    effort_from_slug: bool = False
    env_allow: List[str] = field(default_factory=list)


def _err(message: str) -> verdict.ConfigError:
    return verdict.ConfigError(
        f"gates.json verdict.runner: {message}",
        "see adapters/<tool>/runner.json for a working example",
    )


def _non_empty_str(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _err(f"{key} must be a non-empty string")
    return value.strip()


def isolation_kind(isolation: str) -> str:
    """The checkout kind of an ``isolation`` value: its first ``+``-separated word."""
    return isolation.split("+", 1)[0].strip()


def parse_runner(raw: object) -> RunnerConfig:
    """Validate ``verdict.runner``; anything unexpected is a configuration error."""
    if raw is None:
        raise verdict.ConfigError(
            "gates.json verdict.runner is not configured",
            "copy the object from adapters/<tool>/runner.json into .verifyrig/gates.json verdict.runner",
        )
    if not isinstance(raw, dict):
        raise _err("must be an object")
    unknown = sorted(str(k) for k in raw if k not in RUNNER_KEYS)
    if unknown:
        raise _err(f"unknown key(s) {unknown} (allowed: {list(RUNNER_KEYS)})")
    tool = _non_empty_str(raw.get("tool"), "tool")
    argv = raw.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0].strip():
        raise _err("argv must be a non-empty list of strings")
    for token in argv:
        for name in _PLACEHOLDER.findall(token):
            if name not in PLACEHOLDERS:
                raise _err(f"unknown placeholder {{{name}}} in argv (allowed: {list(PLACEHOLDERS)})")
    extract = raw.get("extract")
    if extract not in EXTRACTORS:
        raise _err(f"extract must be one of {list(EXTRACTORS)}")
    stdin = raw.get("stdin", "brief")
    if stdin not in ("brief", "none"):
        raise _err("stdin must be 'brief' or 'none'")
    family = raw.get("model_family")
    if family is not None:
        family = _non_empty_str(family, "model_family")
    tiers: Dict[str, Dict[str, str]] = {}
    raw_tiers = raw.get("tiers", {})
    if not isinstance(raw_tiers, dict):
        raise _err("tiers must be an object")
    for name, spec in raw_tiers.items():
        if name not in verdict.TIERS:
            raise _err(f"tiers has unknown tier {name!r} (allowed: {list(verdict.TIERS)})")
        if not isinstance(spec, dict) or set(spec) - {"model", "effort"} or "model" not in spec:
            raise _err(f"tiers.{name} must be an object with model and optional effort")
        tiers[name] = {k: _non_empty_str(v, f"tiers.{name}.{k}") for k, v in spec.items()}
    timeout = raw.get("timeout_seconds", DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise _err("timeout_seconds must be a positive integer")
    isolation = _non_empty_str(raw.get("isolation", "worktree"), "isolation")
    if isolation_kind(isolation) not in ISOLATION_KINDS:
        raise _err(
            f"isolation must start with one of {list(ISOLATION_KINDS)} (optionally followed by +label words, "
            f"e.g. worktree+tools-allowlist), got {isolation!r}"
        )
    dialect = raw.get("schema_dialect", "json-schema")
    if dialect not in SCHEMA_DIALECTS:
        raise _err(f"schema_dialect must be one of {list(SCHEMA_DIALECTS)}")
    from_slug = raw.get("effort_from_slug", False)
    if not isinstance(from_slug, bool):
        raise _err("effort_from_slug must be true or false")
    raw_env_allow = raw.get("env_allow", [])
    if not isinstance(raw_env_allow, list) or not all(isinstance(v, str) for v in raw_env_allow):
        raise _err("env_allow must be a list of environment variable names")
    strip_upper = {k.upper() for k in _STRIP_ENV}
    env_allow: List[str] = []
    for item in raw_env_allow:
        name = _non_empty_str(item, "env_allow[]")
        if any(ch.isspace() or ch == "=" for ch in name):
            raise _err(f"env_allow entry {name!r} must be a valid variable name without whitespace or '='")
        if name.upper() in strip_upper:
            raise _err(f"env_allow cannot permit stripped git variable {name!r}")
        env_allow.append(name)
    return RunnerConfig(tool, list(argv), extract, stdin, family, tiers, timeout, isolation, dialect, from_slug, env_allow)


def load_runner(repo_root: Path) -> RunnerConfig:
    verdict.load_config(repo_root)  # validates the whole verdict section first
    path = repo_root / patchid.GATES_RELPATH
    data = json.loads(path.read_bytes().decode("utf-8-sig"), parse_constant=findings._reject_constant) if path.is_file() else {}
    return parse_runner((data.get("verdict") or {}).get("runner"))


def launch_tiers(repo_root: Path, rcfg: RunnerConfig) -> Dict[str, Dict[str, str]]:
    """Model and effort per tier: the installed profile first, a legacy runner table only without one."""
    try:
        profile = profiles.load(repo_root)
        return profiles.merge_tiers(profile.tiers if profile else None, rcfg.tiers)
    except profiles.ProfileError as exc:
        raise verdict.ConfigError(exc.message, exc.hint) from exc


_MODEL_FLAGS = ("--model", "-m")
_EFFORT_FLAGS = ("--effort", "--reasoning-effort")
_EFFORT_CONFIG = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*effort=[\"']?\{effort\}[\"']?\Z")


def passed_placeholders(argv: List[str]) -> set:
    """Which of ``model`` and ``effort`` the argv really hands to the tool (a launch fact vr may record).

    ``{model}`` counts only as the value of a model flag (``--model``/``-m``, as the next token or
    ``--model={model}``); ``{effort}`` only as the value of an effort flag (``--effort``,
    ``--reasoning-effort``) or of a config key ending in ``effort`` (``-c key="{effort}"``). A placeholder
    anywhere else (a note, another flag, a positional argument) tells the tool nothing, so it is not recorded.
    """
    out = set()
    for i, token in enumerate(argv):
        prev = argv[i - 1] if i else ""
        if (token == "{model}" and prev in _MODEL_FLAGS) or token in tuple(f"{f}={{model}}" for f in _MODEL_FLAGS):
            out.add("model")
        if (
            (token == "{effort}" and prev in _EFFORT_FLAGS)
            or token in tuple(f"{f}={{effort}}" for f in _EFFORT_FLAGS)
            or (prev in ("-c", "--config") and _EFFORT_CONFIG.match(token))
        ):
            out.add("effort")
    return out


def render_argv(template: List[str], values: Dict[str, Optional[str]]) -> List[str]:
    """Substitute placeholders. A placeholder whose value is unknown is a config error."""
    out: List[str] = []
    for token in template:

        def sub(match: "re.Match[str]") -> str:
            name = match.group(1)
            value = values.get(name)
            if value is None:
                raise _err(f"argv uses {{{name}}} but no value is configured (set tiers in the profile, .verifyrig/profile.yaml)")
            return value

        out.append(_PLACEHOLDER.sub(sub, token))
    if out[0] in ("python", "python3") and sys.executable:
        out[0] = sys.executable  # same interpreter resolution as the Layer 1 gate
    return out


# --------------------------------------------------------------------------- runner schema copy

# Annotations only: dropping them changes no validation outcome of this self-contained schema.
_SCHEMA_STRIP = ("$schema", "$id", "$comment")
# Draft 2020-12-only keywords a draft-07 validator does not know. Stripping one would change
# what the vendor tool enforces, so it is a configuration error instead (fail closed).
_SCHEMA_REJECT = (
    "$defs", "$anchor", "$dynamicRef", "$dynamicAnchor", "prefixItems",
    "unevaluatedProperties", "unevaluatedItems", "dependentRequired", "dependentSchemas",
)
_SCHEMA_MAPS = ("properties", "patternProperties", "definitions")
_SCHEMA_ONE = ("items", "additionalProperties", "additionalItems", "not", "if", "then", "else",
               "contains", "propertyNames")
_SCHEMA_LISTS = ("allOf", "anyOf", "oneOf")


def _active_categories_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy omitting legacy ``hygiene_security`` for newly launched verifier transport schemas."""
    out = copy.deepcopy(schema)
    active = list(findings.CATEGORIES)
    props = out.get("properties")
    if isinstance(props, dict):
        cov = props.get("coverage", {}).get("properties", {}).get("categories_checked")
        if isinstance(cov, dict):
            cov["maxItems"] = len(active)
            if isinstance(cov.get("items"), dict):
                cov["items"]["enum"] = list(active)
        fcat = props.get("findings", {}).get("items", {}).get("properties", {}).get("category")
        if isinstance(fcat, dict):
            fcat["enum"] = list(active)
    return out


def runner_schema(schema: Any, where: str = "#") -> Any:
    """A copy of ``schema`` that vendor CLIs accept. Never mutates its input."""
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_STRIP:
            continue
        if key in _SCHEMA_REJECT:
            raise verdict.ConfigError(
                f"the findings schema uses {key!r} at {where}, which the runner tools do not support",
                "keep schemas/findings.schema.json within draft-07 keywords",
            )
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: runner_schema(sub, f"{where}/{key}/{name}") for name, sub in value.items()}
        elif key in _SCHEMA_ONE and isinstance(value, list):  # tuple-form items
            out[key] = [runner_schema(sub, f"{where}/{key}/{i}") for i, sub in enumerate(value)]
        elif key in _SCHEMA_ONE:
            out[key] = runner_schema(value, f"{where}/{key}")
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [runner_schema(sub, f"{where}/{key}/{i}") for i, sub in enumerate(value)]
        else:
            out[key] = value  # keyword values (enum, const, required, ...) are data, copied as is
    return out


# --------------------------------------------------------------------------- transport schema (gemini)

# What a Gemini function declaration (an OpenAPI subset) accepts. ``agy --json-schema`` turns the
# schema into one, and the API rejects any other keyword or a node without ``type``.
_GEMINI_KEEP = ("type", "description", "enum", "properties", "required", "items", "nullable", "minItems",
                "maxItems", "minimum", "maximum", "minLength", "maxLength", "title", "format")


def _gemini_type(node: Dict[str, Any], where: str) -> Tuple[str, bool]:
    """The single ``type`` of a node and whether it is nullable; inferred when the node has none."""
    nullable = False
    declared = node.get("type")
    if isinstance(declared, list):
        names = [t for t in declared if t != "null"]
        nullable = len(names) != len(declared)
        if len(names) != 1 or not all(isinstance(t, str) for t in declared):
            raise verdict.ConfigError(
                f"the findings schema has the type list {declared!r} at {where}, which has no Gemini equivalent",
                "use one type, optionally with null",
            )
        declared = names[0]
    if isinstance(declared, str):
        return declared, nullable
    values = node["enum"] if isinstance(node.get("enum"), list) else None
    if values:
        if all(isinstance(v, str) for v in values):
            return "string", nullable
        if all(isinstance(v, bool) for v in values):
            return "boolean", nullable
        if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            return "integer", nullable
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            return "number", nullable
    elif "properties" in node:
        return "object", nullable
    elif "items" in node:
        return "array", nullable
    raise verdict.ConfigError(
        f"the findings schema has a node at {where} whose type cannot be inferred",
        "give every node of schemas/findings.schema.json an explicit type",
    )


def gemini_schema(schema: Any, where: str = "#") -> Any:
    """A Gemini function-declaration-compatible copy of the findings schema (transport only).

    Every node gets an explicit ``type`` (inferred from ``enum``/``const``), ``const`` becomes a
    one-value ``enum``, a type list with ``null`` becomes ``type`` plus ``nullable: true``, and only
    the keywords in ``_GEMINI_KEEP`` survive (``additionalProperties``, ``pattern``, ``$schema``
    and the like are dropped; a dropped ``pattern`` is restated in the description so the model
    still sees it). The strict schema is untouched and still validates the output: dropping a
    keyword here can only let the model emit something the kit then rejects (fail closed).
    Never mutates its input.
    """
    base = runner_schema(schema, where)  # rejects draft 2020-12-only keywords, drops $schema/$id
    if not isinstance(base, dict):
        return base
    node = dict(base)
    if "const" in node:
        node["enum"] = [node["const"]]
    type_name, nullable = _gemini_type(node, where)
    node["type"] = type_name
    if nullable:
        node["nullable"] = True
    if isinstance(node.get("pattern"), str):
        note = f"Must match the regular expression {node['pattern']}"
        node["description"] = f"{node['description']} {note}" if node.get("description") else note
    out: Dict[str, Any] = {}
    for key in _GEMINI_KEEP:
        if key not in node:
            continue
        value = node[key]
        if key == "properties" and isinstance(value, dict):
            value = {name: gemini_schema(sub, f"{where}/properties/{name}") for name, sub in value.items()}
        elif key == "items":
            value = gemini_schema(value, f"{where}/items")
        out[key] = value
    return out


_EFFORT_SUFFIX = profiles._EFFORT_SUFFIX


def reconcile_effort(model: Optional[str], effort: Optional[str]) -> Optional[str]:
    """The effort to launch with when the model slug may already carry one (``gemini-4-neon-medium``).

    A tool such as ``agy`` rejects ``--model <slug>-medium --effort high``. The slug wins: its suffix is
    the effort, and a tier that asks for a different one is a configuration error, so a launch can
    never carry a conflicting pair.
    """
    _, suffix = profiles.split_effort_suffix(model or "")
    if suffix is None:
        return effort
    if effort is not None and profiles.norm(effort) != suffix:
        raise verdict.ConfigError(
            f"model {model!r} already ends in the effort {suffix!r}, but its tier asks for effort {effort!r}",
            "drop effort from that tier of the profile (it follows the slug) or use a slug that matches",
        )
    return suffix


def resolve_r4_launch(
    kit: profiles.Profile,
    table: Dict[str, Dict[str, str]],
    base_model: str,
    base_effort: Optional[str],
    authors: Sequence[Dict[str, Any]],
    verifier_family: Optional[str],
    *,
    fallback_author_family: str = "",
    effort_from_slug: bool = False,
    can_pass_effort: bool = True,
) -> Tuple[str, Optional[str], bool]:
    """Minimal ``(model, effort, raised)`` satisfying R4 at ``high`` for every round's author."""
    if base_effort is None or not kit.model_order or not kit.effort_order:
        return base_model, base_effort, False
    valid_authors: List[Tuple[Dict[str, Any], str, str, str]] = []
    for side in authors:
        if not isinstance(side, dict) or side.get("unreadable"):
            continue
        am, ae = side.get("model"), side.get("effort")
        if not isinstance(am, str) or not am.strip() or not isinstance(ae, str) or not ae.strip():
            continue
        a_rank = profiles.lookup_rank(table, am, ae)
        if a_rank is None:
            continue
        valid_authors.append((side, am.strip(), ae.strip(), a_rank))
    if not valid_authors:
        return base_model, base_effort, False

    vf = (verifier_family or "").strip().lower()
    default_af = fallback_author_family.strip().lower()

    def _pair_ok(cm: str, ce: str) -> bool:
        c_rank = profiles.lookup_rank(table, cm, ce)
        if c_rank is None or profiles.TIER_RANK[c_rank] < profiles.TIER_RANK["high"]:
            return False
        _, slug_suffix = profiles.split_effort_suffix(cm) if effort_from_slug else (cm, None)
        if slug_suffix is not None and profiles.norm(ce) != slug_suffix:
            return False
        if not can_pass_effort:
            if effort_from_slug:
                if slug_suffix is None:
                    return False
            elif profiles.norm(ce) != profiles.norm(base_effort):
                return False
        if profiles.at_least(kit, cm, ce, base_model, base_effort) is not True:
            return False
        for side, am, ae, a_rank in valid_authors:
            ordered = profiles.at_least(kit, cm, ce, am, ae)
            if ordered is True:
                continue
            if ordered is False:
                return False
            af = str(side.get("model_family") or default_af).strip().lower()
            if vf and af and "unknown" not in (vf, af) and vf != af:
                if profiles.TIER_RANK[c_rank] < profiles.TIER_RANK[a_rank]:
                    return False
                if profiles.effort_at_least(kit, ce, ae) is not True:
                    return False
            else:
                return False
        return True

    if _pair_ok(base_model, base_effort):
        return base_model, base_effort, False
    for m in kit.model_order:
        for e in kit.effort_order:
            if _pair_ok(m, e):
                return m, e, True
    return base_model, base_effort, False


def _preflight_r4_authors(
    root: Path,
    binding: patchid.Binding,
    rcfg: RunnerConfig,
    author: Dict[str, str],
    required: str,
    *,
    is_spot: bool = False,
) -> None:
    """Validate author and earlier-round authors against ``verifier_strength`` before launching."""
    try:
        repo_profile = profiles.load(root)
    except profiles.ProfileError as exc:
        raise verdict.ConfigError(exc.message, exc.hint) from exc
    if repo_profile is None or repo_profile.harness != rcfg.tool:
        return
    try:
        kit = profiles.load_kit_default(repo_profile.harness)
    except profiles.ProfileError as exc:
        raise verdict.ConfigError(exc.message, exc.hint) from exc
    if not kit.verifier_strength or not kit.model_order or not kit.effort_order:
        return
    ov_probs = profiles.override_problems(repo_profile, kit, repo_root=root)
    if ov_probs:
        if required == "high" and not is_spot:
            raise verdict.ConfigError(ov_probs[0])
        return
    approved = profiles.has_approved_override(repo_profile, kit, root)
    eff_kit = profiles.effective_profile(repo_profile, kit, approved=approved)
    table = eff_kit.verifier_strength or {}
    known_models = ", ".join(eff_kit.model_order or sorted(table))
    known_efforts = ", ".join(eff_kit.effort_order or [])
    if required != "high" or is_spot:
        am, ae = author.get("model"), author.get("effort")
        if (
            isinstance(am, str)
            and am.strip()
            and isinstance(ae, str)
            and ae.strip()
            and profiles.lookup_rank(table, am, ae) is None
        ):
            sys.stderr.write(
                f"vr review --runner: warning: author {am}/{ae} is not in verifier_strength of the "
                f"{kit.harness} profile (known models: {known_models}; efforts: {known_efforts})\n"
            )
        return
    am, ae = author.get("model"), author.get("effort")
    if not isinstance(am, str) or not am.strip():
        raise verdict.ConfigError(
            "required tier high: author model is missing",
            f"pass --author-model and --author-effort (known models: {known_models}; efforts: {known_efforts})",
        )
    if not isinstance(ae, str) or not ae.strip():
        raise verdict.ConfigError(
            f"required tier high: author effort is missing (model {am})",
            f"pass --author-effort (efforts: {known_efforts})",
        )
    if profiles.lookup_rank(table, am, ae) is None:
        raise verdict.ConfigError(
            f"required tier high: author {am}/{ae} is not in verifier_strength of the {kit.harness} profile",
            f"pass a valid --author-model / --author-effort (known models: {known_models}; efforts: {known_efforts})",
        )
    try:
        earlier = verdict.earlier_author_rounds(
            root,
            verdict.current_branch(root),
            binding.patch_id,
            base_sha=binding.base_sha,
            scope=binding.scope,
            strict_store=True,
        )
    except (decisions.StoreError, decisions.DecisionError) as exc:
        raise verdict.ConfigError(
            f"required tier high: cannot read .verifyrig/decisions.jsonl ({exc})",
            "fix .verifyrig/decisions.jsonl or run `vr decision check` before running `vr review --runner`",
        ) from exc
    if earlier is None:
        raise verdict.ConfigError(
            "required tier high: detached HEAD; earlier failed rounds cannot be established",
            "check out a branch before running `vr review --runner`",
        )
    for i, (round_pid, side) in enumerate(earlier):
        if side.get("unreadable"):
            raise verdict.ConfigError(
                f"required tier high: unreadable verdict file {side['unreadable']} blocks R4 verification",
                "fix or remove the unreadable file before re-running",
            )
        rm, re_eff = side.get("model"), side.get("effort")
        if (
            not isinstance(rm, str)
            or not rm.strip()
            or not isinstance(re_eff, str)
            or not re_eff.strip()
            or profiles.lookup_rank(table, rm, re_eff) is None
        ):
            pid_note = f" (verdict {round_pid})" if round_pid else ""
            hint = (
                f"record a human-confirmed D16 decision covering .verifyrig/verdicts/{round_pid}.json with "
                f"statement containing 'amend_author:{round_pid}:<model>/<effort>' "
                f"(known models: {known_models}; efforts: {known_efforts})"
                if round_pid
                else f"known models: {known_models}; efforts: {known_efforts}"
            )
            raise verdict.ConfigError(
                f"required tier high: round {i + 1} author {rm or '<missing>'}/{re_eff or '<missing>'}{pid_note} "
                f"is not in verifier_strength of the {kit.harness} profile",
                hint,
            )


def _maybe_raise_r4_launch(
    root: Path,
    binding: patchid.Binding,
    rcfg: RunnerConfig,
    author: Dict[str, Any],
    base_model: str,
    base_effort: Optional[str],
    can_pass_effort: bool,
) -> Tuple[str, Optional[str], bool]:
    """Raise the high-tier verifier when a stronger kit-default pair satisfies R4 for all rounds."""
    try:
        repo_profile = profiles.load(root)
        if repo_profile is None or repo_profile.harness != rcfg.tool:
            return base_model, base_effort, False
        kit = profiles.load_kit_default(repo_profile.harness)
    except profiles.ProfileError:
        return base_model, base_effort, False
    if not kit.verifier_strength or not kit.model_order or not kit.effort_order:
        return base_model, base_effort, False
    if profiles.override_problems(repo_profile, kit, repo_root=root):
        return base_model, base_effort, False
    approved = profiles.has_approved_override(repo_profile, kit, root)
    eff_kit = profiles.effective_profile(repo_profile, kit, approved=approved)
    table = eff_kit.verifier_strength or {}
    earlier = verdict.earlier_authors(
        root,
        verdict.current_branch(root),
        binding.patch_id,
        base_ref=binding.base_ref,
        base_sha=binding.base_sha,
        scope=binding.scope,
    )
    r4_authors: List[Dict[str, Any]] = [author] + (list(earlier) if isinstance(earlier, list) else [])
    return resolve_r4_launch(
        eff_kit,
        table,
        base_model,
        base_effort,
        r4_authors,
        rcfg.model_family,
        fallback_author_family=str(author.get("model_family") or ""),
        effort_from_slug=rcfg.effort_from_slug,
        can_pass_effort=can_pass_effort,
    )


VERIFIER_TOOL_PREFIXES = (
    "git", "python3", "python", "py",
    "ls", "cat", "head", "tail", "wc", "grep", "find", "diff",
)
VERIFIER_WINDOWS_TOOL_PREFIXES = (
    "Get-ChildItem", "Get-Content", "Select-String", "dir", "type",
)


def verifier_settings(
    read_dirs: Sequence[Path] = (),
    write_dirs: Sequence[Path] = (),
    *,
    include_windows: Optional[bool] = None,
) -> str:
    """Inline ``--settings`` JSON: ``permissions.allow`` rules so a headless verifier can read and reproduce.

    Headless runs cannot prompt, so every command without a rule is denied automatically. Commands are
    allowed by tool prefix (``command(<target>)`` prefix-matches, owner run 2026-12-07: ``command(git status)``
    matched ``git status --short``), not by exact command: an exact list kept tripping on harmless read-only
    commands such as ``git ls-files``. There is deliberately no ``--dangerously-skip-permissions`` and never an
    ``unsandboxed(...)`` rule.

    The command list is NOT the security boundary. The boundary is, in order:

    1. the disposable clone (no remote, no alternates);
    2. the tool's own sandbox, where present (the admin-enforced agy sandbox);
    3. the before/after snapshot of the author repository, which voids the review on any tamper.

    Threat note: without an enforced sandbox, ``python3`` lets the verifier run arbitrary code as the user,
    the same as the other adapters' verifiers. Writes to the author repository are detected and void the
    review; writes elsewhere on disk are not prevented by vr.

    ``read_dirs`` are directories outside the agy workspace that the verifier must read (the runner temp
    dir): each becomes ``read_file(<dir>)``, a prefix rule (owner run 2026-12-07: ``<dir>/**`` does not
    match, a bare ``read_file`` allows everything and is never used). Reads inside the cwd need no rule.

    ``write_dirs`` are the only places the verifier may write (the clone's ``.verifyrig-probe/``): each becomes
    ``write_file(<dir>)``, a prefix rule (owner run 2026-12-07: headless agy denies a write without a rule even
    inside the workspace). There is never a bare ``write_file`` and never a rule that covers the clone root.
    """
    if include_windows is None:
        include_windows = os.name == "nt"
    rules = list(VERIFIER_TOOL_PREFIXES) + (list(VERIFIER_WINDOWS_TOOL_PREFIXES) if include_windows else [])
    allow = [f"command({r})" for r in rules]
    seen: List[str] = []
    for d in read_dirs:
        for form in (str(d), str(d.resolve())):  # macOS: /var resolves to /private/var
            if form not in seen:
                seen.append(form)
    allow += [f"read_file({form})" for form in seen]
    wseen: List[str] = []
    for d in write_dirs:
        for form in (str(d), str(d.resolve())):
            if form not in wseen:
                wseen.append(form)
    allow += [f"write_file({form})" for form in wseen]
    return json.dumps({"permissions": {"allow": allow}}, separators=(",", ":"), allow_nan=False)


# --------------------------------------------------------------------------- extractors


@dataclass
class Extraction:
    findings_raw: Optional[bytes]
    status: Optional[str]
    outcome: str  # ok | recovered | refused | denied | error | unparseable
    detail: str = ""
    denials: int = 0


_AGY_DENIAL_WORDS = (b"denied", b"auto-denied", b"refused", b"not permitted", b"not allowed", b"permission", b"approval")


def _json_object(raw: bytes) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(raw.decode("utf-8-sig").strip(), parse_constant=findings._reject_constant)
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _dump(obj: Dict[str, Any]) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _unparseable(detail: str, status: Optional[str] = None) -> Extraction:
    return Extraction(None, status, "unparseable", detail)


def extract(kind: str, exit_code: Optional[int], stdout: bytes, stderr: bytes, last_message: Optional[bytes]) -> Extraction:
    """Read the verifier's findings from a tool's output. Fails closed on anything unknown.

    Every extractor requires exit 0: any other exit code (including an undocumented one,
    a signal, or a timeout) is an error. Then:

    - ``raw``: stdout is exactly one findings JSON object.
    - ``claude-json``: ``claude -p --output-format json --json-schema``: an object with
      ``type: result``, ``subtype: success``, ``is_error: false`` and a ``structured_output``
      object (absent = refused). Non-empty ``permission_denials`` with all of that present
      is ``recovered`` (D9); ``permission_denials`` that is not a list is ``denied``.
    - ``codex-last-message``: the ``--output-last-message`` file is one JSON object.
    - ``agy-json``: ``agy -p --output-format json --json-schema``: ``status`` must be
      ``SUCCESS`` (documented values: SUCCESS ERROR CANCELED INTERRUPTED INVALID WAITING
      RUNNING; agy exits 0 on a denied action, so ``denied_actions`` and a stderr denial
      notice are checked), ``error`` empty, no ``AGY_ERROR`` line on stderr, and
      ``structured_output`` an object. A denial on a ``SUCCESS`` run with a structured
      object is ``recovered`` (D9).
    - ``grok-json``: the output contract is undocumented, so only a top-level object that
      is itself a findings document (``schema: verifyrig/findings@1``) is accepted.
    """
    if exit_code != 0:
        return Extraction(None, None, "error", f"runner exit {exit_code} (only 0 is accepted)")
    if kind == "raw":
        obj = _json_object(stdout)
        if obj is None:
            return _unparseable("stdout is not exactly one JSON object")
        return Extraction(_dump(obj), "ok", "ok")
    if kind == "codex-last-message":
        if not last_message or not last_message.strip():
            return _unparseable("the --output-last-message file is missing or empty")
        obj = _json_object(last_message)
        if obj is None:
            return _unparseable("the last message is not exactly one JSON object")
        return Extraction(_dump(obj), "ok", "ok")
    if kind == "claude-json":
        env = _json_object(stdout)
        if env is None:
            return _unparseable("stdout is not one JSON result object")
        status = env.get("subtype") if isinstance(env.get("subtype"), str) else None
        if env.get("type") != "result":
            return _unparseable(f"unexpected result type {env.get('type')!r}", status)
        if env.get("is_error") is not False or status != "success":
            return Extraction(None, status, "error", f"is_error={env.get('is_error')!r} subtype={status!r}")
        denials = env.get("permission_denials")
        if denials is not None and not isinstance(denials, list):
            return Extraction(None, "permission_denials", "denied", "permission_denials is not a list")
        structured = env.get("structured_output")
        if not isinstance(structured, dict):
            if denials:  # a denial ended the run without a result: the review is incomplete
                return Extraction(None, "permission_denials", "denied", f"{len(denials)} permission denial(s), no result")
            return Extraction(None, status, "refused", "no structured_output (the run declined or failed the schema)")
        if denials:  # the run finished anyway; completeness is judged by the verdict rules (D9)
            return Extraction(_dump(structured), status, "recovered",
                              f"{len(denials)} denied tool call(s) recovered from", len(denials))
        return Extraction(_dump(structured), status, "ok")
    if kind == "agy-json":
        env = _json_object(stdout)
        if env is None:
            return _unparseable("stdout is not one JSON envelope")
        status = env.get("status") if isinstance(env.get("status"), str) else None
        if status != "SUCCESS":
            low = (status or "").lower()
            if "deni" in low or low in ("waiting",):
                return Extraction(None, status, "denied", f"status {status!r}")
            return Extraction(None, status, "error", f"status {status!r} (only SUCCESS is accepted)")
        low_err = stderr.lower()
        if env.get("error") or b"agy_error" in low_err:  # a failed turn must never read as a success
            return Extraction(None, status, "error", "error field or AGY_ERROR line on a SUCCESS envelope")
        listed = env.get("denied_actions")  # named by the agy 1.5.4 release notes, absent from the docs page
        if listed is not None and not isinstance(listed, list):
            return Extraction(None, "denied_actions", "denied", "denied_actions is not a list")
        # soft-denied actions exit 0 (agy 1.5.4, observed): stdout carries `denied_actions` and stderr says the
        # tool "was auto-denied"; any of these words also counts as a denial, as a missed notice would hide a
        # lost probe. SUCCESS with an empty response and a denial is therefore `denied`, never `ok`.
        soft_denied = bool(listed) or any(word in low_err for word in _AGY_DENIAL_WORDS)
        structured = env.get("structured_output")
        if not isinstance(structured, dict):
            if soft_denied:
                return Extraction(None, status, "denied", "a denied action was reported, no result")
            return Extraction(None, status, "refused", "no structured_output object")
        if soft_denied:  # SUCCESS with a result: recovered (D9); the count is len(denied_actions) or at least one
            return Extraction(_dump(structured), status, "recovered", "a denied action was reported",
                              len(listed) if listed else 1)
        return Extraction(_dump(structured), status, "ok")
    if kind == "grok-json":
        obj = _json_object(stdout)
        if obj is None or obj.get("schema") != findings.SCHEMA_ID:
            return _unparseable("grok output contract is undocumented: only a bare findings document is accepted")
        return Extraction(_dump(obj), "ok", "ok")
    return _unparseable(f"unknown extractor {kind!r}")


# --------------------------------------------------------------------------- git helpers


def _git(root: Path, *args: str, nohooks: Optional[Path] = None) -> subprocess.CompletedProcess:
    pre: List[str] = []
    if nohooks is not None:
        pre = ["-c", f"core.hooksPath={nohooks.as_posix()}"]
    env = patchid._real_env()
    for key in _STRIP_ENV:
        env.pop(key, None)
    return patchid._run(["git", *pre, *args], root, env)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: Path) -> bytes:
    try:
        if path.is_symlink():
            return b"<symlink>" + os.readlink(str(path)).encode("utf-8", "surrogateescape")
        return _sha(path.read_bytes()).encode() if path.is_file() else b"<not a file>"
    except OSError:
        return b"<unreadable>"


def _evidence_digest(root: Path) -> List[bytes]:
    """Every file under verifyrig's own outputs (run/, verdicts/), ignored or not (D14)."""
    parts: List[bytes] = []
    for rel_dir in (verdict.RUN_DIR, verdict.VERDICTS_DIR):
        base = root / rel_dir
        if not base.is_dir():
            parts.append(rel_dir.as_posix().encode() + b"\0<absent>")
            continue
        for dirpath, dirnames, filenames in os.walk(str(base)):  # never follows symlinked dirs
            dirnames.sort()
            here = Path(dirpath)
            parts.append(here.relative_to(root).as_posix().encode("utf-8", "surrogateescape") + b"/")
            for name in sorted(filenames + [d for d in dirnames if (here / d).is_symlink()]):
                path = here / name
                rel = path.relative_to(root).as_posix().encode("utf-8", "surrogateescape")
                parts.append(rel + b"\0" + _file_digest(path))
    return parts


def _git_admin_digest(root: Path) -> List[bytes]:
    """Local branches, the shared config, and the hooks: what would let a write in the verifier's
    worktree change the author's enforcement (``core.hooksPath``, a replaced pre-push hook) (D14)."""
    parts: List[bytes] = []
    proc = _git(root, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
    parts.append(b"refs\0" + str(proc.returncode).encode() + b"\0" + proc.stdout)
    proc = _git(root, "rev-parse", "--git-common-dir")
    common = Path(proc.stdout.decode("utf-8", "surrogateescape").strip() or ".git")
    if not common.is_absolute():
        common = root / common
    parts.append(b"config\0" + _file_digest(common / "config"))
    hooks = common / "hooks"
    if hooks.is_dir():
        for path in sorted(hooks.iterdir()):
            parts.append(b"hooks/" + path.name.encode("utf-8", "surrogateescape") + b"\0" + _file_digest(path))
    return parts


def _harness_digest(root: Path) -> List[bytes]:
    """Digest non-runtime files under `.verifyrig/` so excluded local-mode config/scripts stay tamper-checked."""
    base = root / ".verifyrig"
    if base.is_symlink():
        return [b".verifyrig\0" + _file_digest(base)]
    if not base.is_dir():
        return [b".verifyrig\0<absent>"]
    parts: List[bytes] = []
    for dirpath, dirnames, filenames in os.walk(str(base), followlinks=False):
        here = Path(dirpath)
        rel_dir = here.relative_to(root).as_posix()
        kept_dirs: List[str] = []
        symlink_dirs: List[str] = []
        for name in sorted(dirnames):
            child = here / name
            if here == base and name in _LOCAL_STAGE_SKIP_DIRS:
                continue
            if name.lower() == "__pycache__":
                continue
            if child.is_symlink():
                symlink_dirs.append(name)
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        parts.append(rel_dir.encode("utf-8", "surrogateescape") + b"/")
        for name in sorted(filenames + symlink_dirs):
            path = here / name
            if path.suffix.lower() in _LOCAL_STAGE_SKIP_SUFFIXES:
                continue
            rel = path.relative_to(root).as_posix().encode("utf-8", "surrogateescape")
            parts.append(rel + b"\0" + _file_digest(path))
    return parts


def _is_local_only_harness(root: Path) -> bool:
    """True when `.verifyrig/` exists locally, has zero git-tracked entries, and is git-ignored/excluded."""
    vr_dir = root / ".verifyrig"
    if not vr_dir.is_dir() or vr_dir.is_symlink():
        return False
    tracked = _git(root, "ls-files", "--", ".verifyrig")
    if tracked.returncode != 0 or tracked.stdout.strip():
        return False
    ignored = _git(root, "check-ignore", "-q", "--", ".verifyrig")
    return ignored.returncode == 0


def _stage_local_harness(root: Path, wt_path: Path, *, write_clone_exclude: bool) -> bool:
    """Copy a local-only `.verifyrig/` harness into an isolated checkout without touching tracked state."""
    if not _is_local_only_harness(root):
        return False
    dst_vr = wt_path / ".verifyrig"
    if dst_vr.exists() or dst_vr.is_symlink():
        return False
    src_vr = root / ".verifyrig"
    dst_vr.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(str(src_vr), followlinks=False):
        here = Path(dirpath)
        rel_dir = here.relative_to(src_vr)
        kept_dirs: List[str] = []
        for name in sorted(dirnames):
            child = here / name
            if here == src_vr and name in _LOCAL_STAGE_SKIP_DIRS:
                continue
            if name.lower() == "__pycache__" or child.is_symlink():
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        target_dir = dst_vr if str(rel_dir) == "." else dst_vr / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in sorted(filenames):
            src_file = here / name
            if src_file.is_symlink() or src_file.suffix.lower() in _LOCAL_STAGE_SKIP_SUFFIXES:
                continue
            shutil.copy2(src_file, target_dir / name)
    if write_clone_exclude:
        exclude_path = wt_path / ".git" / "info" / "exclude"
        existing = exclude_path.read_text(encoding="utf-8", errors="replace") if exclude_path.is_file() else ""
        has_entry = any(
            (stripped := line.strip())
            and not stripped.startswith("#")
            and stripped in (".verifyrig", ".verifyrig/", "/.verifyrig", "/.verifyrig/")
            for line in existing.splitlines()
        )
        if not has_entry:
            exclude_path.parent.mkdir(parents=True, exist_ok=True)
            prefix = existing if (not existing or existing.endswith("\n")) else existing + "\n"
            with open(str(exclude_path), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(prefix + "# verifyrig local-only mode\n.verifyrig/\n")
    return True


def tree_snapshot(root: Path) -> str:
    """A digest of the author tree and of what can change its verdicts or enforcement (R3, D14).

    Covered: HEAD, the index, the content of every changed or untracked (non-ignored) path,
    every file under ``.verifyrig/run/`` and ``.verifyrig/verdicts/`` (ignored or not), the
    non-runtime files under ``.verifyrig/`` (so excluded local-mode config/scripts stay covered),
    the local branches, the shared git config and the hooks directory. Not covered, by design: other
    ignored files (build outputs, caches, ``.env``, IDE state): they are in no commit, so they
    cannot change the patch-id-bound code, and covering them would let any IDE or dev server
    void a review. Also not covered: writes outside the repository, the network, other worktrees,
    remote-tracking refs and tags (background fetches move them), and the object store.
    """
    parts: List[bytes] = []
    for args in (
        ("rev-parse", "--verify", "--quiet", "HEAD"),
        ("ls-files", "--stage", "-z"),
        ("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=none"),
    ):
        proc = _git(root, *args)
        parts.append(b"\0".join([args[0].encode(), str(proc.returncode).encode(), proc.stdout]))
        if args[0] == "status":
            for entry in proc.stdout.split(b"\0"):
                rel = entry[3:].decode("utf-8", "surrogateescape") if len(entry) > 3 else ""
                if not rel:
                    continue
                path = root / rel
                try:
                    content = path.read_bytes() if path.is_file() else b"<not a file>"
                except OSError:
                    content = b"<unreadable>"
                parts.append(entry + b"\0" + _sha(content).encode())
    parts.extend(_evidence_digest(root))
    parts.extend(_harness_digest(root))
    parts.extend(_git_admin_digest(root))
    return _sha(b"\n".join(parts))


def _rmtree(path: Path) -> List[str]:
    """Remove ``path``; read-only files (Windows git objects) are made writable first. Returns warnings."""
    failures: List[str] = []
    if not path.exists():
        return failures

    def _fix(func: Any, target: str, _exc: BaseException) -> None:
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            func(target)
        except OSError as exc:
            failures.append(f"cannot remove {target}: {exc}")

    shutil.rmtree(str(path), onexc=_fix)
    return failures[:3] + (["... and more"] if len(failures) > 3 else [])


class DisposableWorktree:
    """A detached worktree at ``commit`` whose files and index equal ``tree``. Hooks never run."""

    def __init__(self, root: Path, commit: str, tree: str) -> None:
        self.root = root
        self.tmp = Path(tempfile.mkdtemp(prefix="verifyrig-runner-"))
        self.path = self.tmp / "wt"
        self.nohooks = self.tmp / "nohooks"
        self.nohooks.mkdir()
        self.added = False
        try:
            proc = _git(root, "worktree", "add", "--detach", "--no-checkout", str(self.path), commit, nohooks=self.nohooks)
            if proc.returncode != 0:
                raise verdict.ConfigError(
                    "cannot create the disposable worktree: " + proc.stderr.decode("utf-8", "replace").strip()
                )
            self.added = True
            proc = _git(self.path, "read-tree", "--reset", "-u", tree, nohooks=self.nohooks)
            if proc.returncode != 0:
                raise verdict.ConfigError(
                    "cannot check out the bound tree in the worktree: " + proc.stderr.decode("utf-8", "replace").strip()
                )
            _stage_local_harness(root, self.path, write_clone_exclude=False)
        except BaseException:
            self.close()
            raise

    def close(self) -> List[str]:
        """Remove the worktree we created (by its path) and our own temp dir. Returns warnings."""
        warnings: List[str] = []
        if self.added:
            proc = _git(self.root, "worktree", "remove", "--force", str(self.path), nohooks=self.nohooks)
            if proc.returncode != 0:
                warnings.append(
                    f"git worktree remove --force {self.path} failed: "
                    + proc.stderr.decode("utf-8", "replace").strip()
                )
            self.added = False
        warnings.extend(_rmtree(self.tmp))
        return warnings

    def __enter__(self) -> "DisposableWorktree":
        return self

    def __exit__(self, *exc: object) -> None:
        for w in self.close():
            sys.stderr.write(f"vr review --runner: warning: {w}\n")


class DisposableClone:
    """A standalone clone at ``commit`` whose files and index equal ``tree``. Hooks never run.

    Same interface as ``DisposableWorktree`` (``tmp``, ``path``, ``close``), but the repository is
    self-contained: its git directory lives inside ``path``, it has no ``origin`` and no alternates.
    A tool sandbox that confines the verifier to the workspace (the Antigravity admin policy) cannot
    read a linked worktree's git directory under the author repository, so ``git`` fails there with
    ``not a git repository``; in a clone it works. The author repository is only read: no ref, no
    worktree registration and no object is written to it. The bound tree may be an index tree no ref
    reaches, so its objects are copied over with ``rev-list --objects | pack-objects | unpack-objects``
    (only those the clone lacks) instead of being fetched by a ref.
    """

    def __init__(self, root: Path, commit: str, tree: str) -> None:
        self.root = root
        self.tmp = Path(tempfile.mkdtemp(prefix="verifyrig-runner-"))
        self.path = self.tmp / "wt"
        self.nohooks = self.tmp / "nohooks"
        self.nohooks.mkdir()
        try:
            self._build(commit, tree)
        except BaseException:
            self.close()
            raise

    def _step(self, cwd: Path, what: str, *args: str, stdin: bytes = b"") -> bytes:
        env = patchid._real_env()
        for key in _STRIP_ENV:
            env.pop(key, None)
        proc = patchid._run(["git", "-c", f"core.hooksPath={self.nohooks.as_posix()}", *args], cwd, env, stdin)
        if proc.returncode != 0:
            raise verdict.ConfigError(
                f"cannot create the disposable clone ({what}): " + proc.stderr.decode("utf-8", "replace").strip()
            )
        return proc.stdout

    def _build(self, commit: str, tree: str) -> None:
        # --template=<empty dir>: no hook or other template file from the user's git config reaches the clone
        self._step(self.root, "git clone", "clone", "--no-hardlinks", "--no-checkout", "--quiet",
                   f"--template={self.nohooks.as_posix()}", str(self.root), str(self.path))
        have = self._step(self.path, "git for-each-ref", "for-each-ref", "--format=%(objectname)",
                          "refs/heads", "refs/remotes").decode("utf-8", "replace").split()
        wanted = "".join(f"{x}\n" for x in (commit, tree)) + "".join(f"^{x}\n" for x in have)
        listing = self._step(self.root, "git rev-list", "rev-list", "--objects", "--stdin", stdin=wanted.encode("ascii"))
        pack = self._step(self.root, "git pack-objects", "pack-objects", "--stdout", "-q", stdin=listing)
        self._step(self.path, "git unpack-objects", "unpack-objects", "-q", stdin=pack)
        alternates = self.path / ".git" / "objects" / "info" / "alternates"
        if alternates.exists():  # an author repo that borrows objects: make the clone self-contained
            self._step(self.path, "git repack", "repack", "-a", "-d", "-q")
            alternates.unlink()
        self._step(self.path, "git remote remove", "remote", "remove", "origin")
        self._step(self.path, "git update-ref", "update-ref", "--no-deref", "HEAD", commit)
        self._step(self.path, "git read-tree", "read-tree", "--reset", "-u", tree)
        head = self._step(self.path, "git rev-parse", "rev-parse", "HEAD").decode("ascii").strip()
        written = self._step(self.path, "git write-tree", "write-tree").decode("ascii").strip()
        if head != commit or written != tree or alternates.exists():
            raise verdict.ConfigError(
                f"the disposable clone does not match the bound state (HEAD {head}, tree {written})"
            )
        _stage_local_harness(self.root, self.path, write_clone_exclude=True)

    def close(self) -> List[str]:
        """Remove our own temp dir (the clone lives in it). Returns warnings."""
        return _rmtree(self.tmp)

    def __enter__(self) -> "DisposableClone":
        return self

    def __exit__(self, *exc: object) -> None:
        for w in self.close():
            sys.stderr.write(f"vr review --runner: warning: {w}\n")


def open_isolated(kind: str, root: Path, commit: str, tree: str) -> "DisposableWorktree | DisposableClone":
    """The disposable checkout for ``isolation`` kind (``worktree`` or ``clone``)."""
    if kind == "clone":
        return DisposableClone(root, commit, tree)
    return DisposableWorktree(root, commit, tree)


# --------------------------------------------------------------------------- process


@dataclass
class Launch:
    exit_code: Optional[int]
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    start_error: str = ""
    env_keys_passed: List[str] = field(default_factory=list)


def sanitize_env(
    tool: Optional[str] = None,
    extra_allow: Sequence[str] = (),
    base_env: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """Build an allowlisted environment for the headless verifier subprocess.

    Strips git overrides and unrelated credentials (cloud, VCS, third-party tokens) unless explicitly
    permitted in ``_BASE_ENV_ALLOW``, the configured ``tool``'s minimal CLI allowlist, or ``extra_allow``.
    Returns ``(env_dict, sorted_env_key_names)`` (never values in the audit list).
    """
    allowed_upper = {k.upper() for k in _BASE_ENV_ALLOW}
    if tool:
        allowed_upper.update(k.upper() for k in _TOOL_ENV_ALLOW.get(tool, ()))
    allowed_upper.update(k.upper() for k in extra_allow)
    strip_upper = {k.upper() for k in _STRIP_ENV}
    source = os.environ if base_env is None else base_env
    env: Dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in strip_upper or upper not in allowed_upper:
            continue
        env[key] = value
    env["VERIFYRIG_RUNNER"] = "1"
    if sys.executable:
        env["VERIFYRIG_PYTHON"] = sys.executable
    return env, sorted(env.keys())


def launch(
    argv: List[str],
    cwd: Path,
    stdin: Optional[bytes],
    timeout: int,
    tool: Optional[str] = None,
    env_allow: Sequence[str] = (),
) -> Launch:
    """Run the verifier with an allowlisted environment. On a timeout only our process is killed."""
    env, passed_keys = sanitize_env(tool=tool, extra_allow=env_allow)
    path_val = next((v for k, v in env.items() if k.upper() == "PATH"), None)
    resolved_exe = shutil.which(argv[0], path=path_val)
    launch_argv = [resolved_exe, *argv[1:]] if resolved_exe else list(argv)
    try:
        proc = subprocess.Popen(
            launch_argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return Launch(None, b"", b"", start_error=f"cannot start {argv[0]!r}: {exc}", env_keys_passed=passed_keys)
    try:
        out, err = proc.communicate(input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        return Launch(None, out or b"", err or b"", timed_out=True, env_keys_passed=passed_keys)
    return Launch(proc.returncode, out or b"", err or b"", env_keys_passed=passed_keys)


# --------------------------------------------------------------------------- vr review --runner


def _vr_command(wt: Path) -> str:
    """The vr command the verifier is told to run: installed copy, kit self-repo copy, else fallback."""
    kit = findings.kit_dir()
    if (wt / VR_RELPATH).is_file():
        return "python3 " + VR_RELPATH.as_posix()
    if (wt / "scripts" / "vr.py").is_file():
        return "python3 scripts/vr.py"
    return "python3 " + (kit / "scripts" / "vr.py").resolve().as_posix()


def _brief_text(
    root: Path, wt: Path, binding: patchid.Binding, cfg: verdict.VerdictConfig, tier: str, reasons: List[str],
    tm_text: Optional[str], tm_sha: Optional[str], kind: str = "worktree",
    exempt_paths: Optional[List[str]] = None,
    focus_paths: Optional[List[str]] = None,
    focus_patterns: Optional[List[str]] = None,
    lenses: Optional[Sequence[Dict[str, str]]] = None,
    lenses_sha: Optional[str] = None,
    skipped_binary_count: int = 0,
    exclude_patterns: Optional[Sequence[str]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """The brief plus the kit's verifier procedure, so the verifier needs no file outside its tree."""
    kit = findings.kit_dir()
    vr_cmd = _vr_command(wt)
    evidence = review.evidence_paths(cfg, binding)
    text = review.render_brief(
        binding, evidence, tier, reasons, vr_cmd,
        "the section below", "the findings schema the runner passed (or the contract below)",
        tm_text, tm_sha, exempt_paths=exempt_paths, focus_paths=focus_paths,
        lenses=lenses, lenses_sha=lenses_sha, skipped_binary_count=skipped_binary_count,
    )
    procedure = (kit / "templates" / "verifier-brief.md").read_text(encoding="utf-8")
    text += "\n---\n\n" + procedure.strip() + "\n"
    text += (
        f"\nYou run in a disposable {kind} launched by `vr review --runner`: run the project's tests and"
        " your probes here (nothing reaches the author's tree). Write probe files only under"
        " `.verifyrig-probe/` and run each with one plain command (step 4); run `vr gate --full` (a valid gate needs `--fast` or `--full`; add the scope flags of the `vr diff`"
        " command) before you write any, since they make the tree dirty. Never edit the changed files.\n"
    )
    return text, review.brief_meta(
        binding, tier, reasons, evidence, tm_sha,
        exempt_paths=exempt_paths, focus_paths=focus_paths, focus_patterns=focus_patterns,
        lenses=lenses, lenses_sha=lenses_sha,
        skipped_binary_count=skipped_binary_count, exclude_patterns=exclude_patterns,
    )


def _apply_launch_facts(raw: bytes, rcfg: RunnerConfig, tier: Optional[str], model: Optional[str]) -> bytes:
    """Replace self-declared verifier facts with what vr launched (tool, family, tier/model)."""
    obj = _json_object(raw)
    if obj is None or not isinstance(obj.get("verifier"), dict):
        return raw
    ver = dict(obj["verifier"])
    ver["tool"] = rcfg.tool
    if rcfg.model_family:
        ver["model_family"] = rcfg.model_family
    if tier is not None and model is not None:
        ver["tier"] = tier
        ver["model"] = model
    obj["verifier"] = ver
    return _dump(obj)


def write_attestation(
    root: Path, cfg: verdict.VerdictConfig, binding: patchid.Binding, rcfg: RunnerConfig,
    record: Dict[str, Any], result: "Launch", last_bytes: Optional[bytes], findings_sha256: Optional[str],
    tier: Optional[str], model: Optional[str], effort: Optional[str] = None,
) -> str:
    """Write ``run/<patch-id>/runner.json`` (plus the committed copy) and return its sha256 (D12).

    Only this path writes the record; ``vr verdict check`` requires it for ``attested_by: vr``.
    It is tamper-evidence against careless or agent edits, not a signature.
    """
    att: Dict[str, Any] = {
        "schema": findings.ATTESTATION_SCHEMA_ID,
        "kit_version": KIT_VERSION,
        "patch_id": binding.patch_id,
        "head_tree": binding.head_tree,
        "tool": rcfg.tool,
        "extract": rcfg.extract,
        "model_family": rcfg.model_family,
        "tier": tier,
        "model": model,
        "effort": effort,  # the effort vr launched with (None: the profile tier names none)
        "exit": record["exit"],
        "status": record["status"],
        "outcome": record["outcome"],
        "stdout_sha256": _sha(result.stdout),
        "stderr_sha256": _sha(result.stderr),
        "last_message_sha256": _sha(last_bytes) if last_bytes is not None else None,
        "findings_sha256": findings_sha256,
        "env_sanitized": True,
        "env_keys_passed": list(result.env_keys_passed),
        "created_at": verdict._now(),
    }
    if "denials" in record:
        att["denials"] = record["denials"]
    problems = jsonschema_lite.validate(att, findings.load_schema(findings.ATTESTATION_SCHEMA_FILE))
    if problems:  # a core defect, never a pass
        raise verdict.ConfigError("internal error: the runner attestation is schema-invalid: " + "; ".join(problems[:3]))
    local = verdict.attestation_path(root, binding.patch_id, committed=False)
    verdict._write_json(local, att)
    raw = local.read_bytes()
    if cfg.storage == "committed":
        committed = verdict.attestation_path(root, binding.patch_id, committed=True)
        committed.parent.mkdir(parents=True, exist_ok=True)
        committed.write_bytes(raw)
    return _sha(raw)


def _evaluate_spot_findings(
    root: Path,
    binding: patchid.Binding,
    cfg: verdict.VerdictConfig,
    rcfg: RunnerConfig,
    fdoc: findings.FindingsDoc,
    author: Dict[str, str],
    required: str,
    focus_paths: List[str],
    ext: Extraction,
    record: Dict[str, Any],
    tm_sha: Optional[str],
    rec_tier: Optional[str],
    rec_model: Optional[str],
    rec_effort: Optional[str],
) -> Tuple[str, List[str], List[Dict[str, Any]], List[str]]:
    """Evaluate a `--focus` spot review without creating or modifying a formal verdict."""
    reasons: List[Tuple[str, str]] = []
    warnings: List[str] = [
        "spot review (--spot/--focus): formal_verdict=false; run `vr gate --full` and a full review before shipping"
    ]
    out: List[Dict[str, Any]] = []
    if ext.outcome == "recovered":
        warnings.append(
            f"verifier runner recovered from {ext.denials} denied tool call(s); some probes did not run"
        )
    elif ext.outcome != "ok":
        reasons.append(("INCONCLUSIVE", f"verifier runner {ext.outcome}: {ext.detail}"))

    citer = verdict.Citations(root, binding, focus_paths, cfg)
    data = fdoc.data or {}
    if not fdoc.valid:
        errors = fdoc.errors or ["findings document invalid"]
        reasons.append(("INCONCLUSIVE", "findings document missing, unparseable, or schema-invalid: " + "; ".join(errors[:3])))
    else:
        threat_bound = tm_sha is not None
        for item in verdict.claimed_findings(data.get("findings", [])):
            final, why = verdict.classify(item, citer, threat_bound)
            entry = dict(item)
            entry["final"] = final
            entry["downgrade_reason"] = why
            out.append(entry)
        advisory_ids: List[str] = []
        for f in out:
            if f["final"] == "CONFIRMED":
                eff_sev, forced_note = verdict.effective_severity(f, cfg.high_risk_paths)
                if cfg.severity_policy == "balanced" and eff_sev == "advisory":
                    advisory_ids.append(f["id"])
                    continue
                suffix = f" ({forced_note})" if forced_note else ""
                reasons.append(("FAIL", f"finding {f['id']} CONFIRMED at {f['path']}:{f['line']} [{f['category']}]{suffix}"))
            elif f["final"] == "INCONCLUSIVE":
                reasons.append(("INCONCLUSIVE", f"finding {f['id']} INCONCLUSIVE: {f['downgrade_reason']}"))
        if data.get("patch_id") != binding.patch_id:
            reasons.append(("INCONCLUSIVE", f"the verifier reviewed patch-id {data.get('patch_id')}, not {binding.patch_id}"))
        coverage = data.get("coverage") or {}
        reviewed = {findings.normalize_path(p) for p in coverage.get("paths_reviewed", [])}
        missing = [p for p in focus_paths if p not in reviewed]
        if missing:
            reasons.append(("INCONCLUSIVE", f"coverage.paths_reviewed misses focus path(s): {', '.join(missing[:5])}"))
        absent = findings.missing_categories(coverage.get("categories_checked", []), allow_legacy=True)
        if absent:
            reasons.append(("INCONCLUSIVE", f"categories not checked: {', '.join(absent)}"))
        if verdict.TIER_RANK.get(rec_tier, -1) < verdict.TIER_RANK.get(required, len(verdict.TIERS)):
            reasons.append(("INCONCLUSIVE", f"verifier tier {rec_tier} is below the required tier {required}"))
        synth = {
            "required_tier": required,
            "author": dict(author),
            "earlier_authors": [],
            "verifier": {
                "tool": rcfg.tool,
                "model": rec_model,
                "model_family": rcfg.model_family,
                "tier": rec_tier,
                "effort": rec_effort,
                "attested_by": "vr",
            },
            "runner": dict(record),
        }
        for prob in verdict.strength_problems(root, synth, {"model": rec_model, "effort": rec_effort}):
            reasons.append(("INCONCLUSIVE", prob))
        plausible = [f["id"] for f in out if f["final"] == "PLAUSIBLE"]
        if plausible:
            warnings.append(f"non-blocking PLAUSIBLE finding(s): {', '.join(plausible)}")
        if advisory_ids:
            warnings.append(f"non-blocking advisory CONFIRMED finding(s): {', '.join(advisory_ids)}")

    outcome = "PASS"
    for sev, _ in reasons:
        if verdict.SEVERITY[sev] > verdict.SEVERITY[outcome]:
            outcome = sev
    ordered = [m for s, m in reasons if s == "FAIL"] + [m for s, m in reasons if s == "INCONCLUSIVE"]
    return outcome, ordered, out, warnings


def run(
    cwd: Path,
    author: Dict[str, str],
    staged: bool = False,
    base: Optional[str] = None,
    tier: Optional[str] = None,
    threat_model: Optional[str] = None,
    cost: Optional[Dict[str, Any]] = None,
    no_threat_model: bool = False,
    focus: Optional[Sequence[str]] = None,
    spot: bool = False,
    lenses: Optional[Sequence[str]] = None,
    excludes: Optional[Sequence[str]] = None,
) -> int:
    """`vr review --runner`: launch the verifier, extract, compute and write the verdict (or spot JSON)."""
    try:
        root = patchid.repo_toplevel(cwd)
        if excludes and not (spot or focus):
            raise verdict.ConfigError("--exclude applies to --spot or --focus only")
        binding, _ = patchid.compute(root, staged=staged, base=base)
        if binding.patch_id == patchid.EMPTY:
            print(f"vr review --runner: empty patch-id against {binding.base_ref}; nothing to verify")
            return verdict.EXIT_PASS
        cfg = verdict.load_config(root)
        rcfg = load_runner(root)
        fschema = findings.load_schema(findings.SCHEMA_FILE)
        vschema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
        stats = verdict.diff_stats(root, binding)
        review_paths, exempt_paths, _dec_id, _ = verdict.effective_review_paths(root, binding, stats.paths)
        focus_paths: Optional[List[str]] = None
        focus_patterns: Optional[List[str]] = None
        exclude_patterns: Optional[List[str]] = None
        skipped_binary = 0
        sid: Optional[str] = None
        is_spot = bool(spot or focus)
        lens_items, lens_sha = review.read_lenses(cwd, root, lenses or (), cfg.default_lenses)
        if focus:
            focus_paths, focus_patterns = review.resolve_focus_paths(review_paths, focus)
            if excludes:
                focus_paths, exclude_patterns = review.apply_excludes(focus_paths, excludes)
            sid = review.spot_id(focus_patterns, focus_paths, lens_sha=lens_sha)
            focus_set = set(focus_paths)
            exclude = [p for p in stats.paths if p not in focus_set]
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exclude)
        elif spot:
            if not review_paths:
                raise verdict.ConfigError("no diff paths available for --spot review")
            binaries = review.binary_diff_paths(root, binding)
            non_binary = [p for p in review_paths if p not in binaries]
            if non_binary:
                focus_paths = sorted(non_binary)
                skipped_binary = len(review_paths) - len(non_binary)
            else:
                focus_paths = sorted(review_paths)
            focus_patterns = ["**"]
            if excludes:
                focus_paths, exclude_patterns = review.apply_excludes(focus_paths, excludes)
            sid = review.spot_id(focus_patterns, focus_paths, lens_sha=lens_sha)
            focus_set = set(focus_paths)
            exclude = [p for p in stats.paths if p not in focus_set]
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exclude)
        else:
            eff_stats = verdict.diff_stats(root, binding, exclude_paths=exempt_paths) if exempt_paths else stats
        required, reasons = verdict.required_tier(eff_stats, cfg)
        tiers = launch_tiers(root, rcfg)
        if tier is not None and not tiers:
            raise verdict.ConfigError("--tier needs tiers (a model per tier) in the profile, .verifyrig/profile.yaml")
        launch_tier = tier or required
        spec = tiers.get(launch_tier) if tiers else None
        if tiers and spec is None:
            raise verdict.ConfigError(f"the profile tiers have no entry for tier {launch_tier!r}")
        _preflight_r4_authors(root, binding, rcfg, author, required, is_spot=is_spot)
        launch_model = spec.get("model") if spec else None
        launch_effort = spec.get("effort") if spec else None
        if rcfg.effort_from_slug and launch_model:
            launch_effort = reconcile_effort(launch_model, launch_effort)  # never a conflicting model/effort pair
        # Record only what vr actually passes to the tool: a profile tier names a model and effort, but the
        # launched tool uses them only as the value of its model/effort flag (or an effort carried by the slug).
        used = passed_placeholders(rcfg.argv)
        r4_note: Optional[str] = None
        if (
            not is_spot
            and required == "high"
            and launch_tier == "high"
            and spec
            and launch_model
            and launch_effort
            and "model" in used
            and ("effort" in used or rcfg.effort_from_slug)
        ):
            orig_model, orig_effort = launch_model, launch_effort
            launch_model, launch_effort, r4_raised = _maybe_raise_r4_launch(
                root, binding, rcfg, author, launch_model, launch_effort, "effort" in used
            )
            if r4_raised:
                if rcfg.effort_from_slug and launch_model:
                    launch_effort = reconcile_effort(launch_model, launch_effort)
                r4_note = (
                    f"vr review --runner: R4 raised verifier from {orig_model}/{orig_effort} "
                    f"to {launch_model}/{launch_effort} to match author strength"
                )
        rec_model = launch_model if spec and "model" in used else None
        slug_effort = bool(rcfg.effort_from_slug and rec_model and profiles.split_effort_suffix(rec_model)[1] is not None)
        rec_effort = launch_effort if spec and ("effort" in used or slug_effort) else None
        rec_tier = launch_tier if rec_model else None
        tm_text, tm_sha = review.read_threat_model(cwd, threat_model, repo_root=root, no_threat_model=no_threat_model)
        commit = binding.head if binding.scope == "range" else binding.base_sha
        if not commit:
            raise verdict.ConfigError(
                "the runner needs a commit to base its worktree on (staged scope on an unborn branch)",
                "make an initial commit first",
            )
    except (patchid.PatchIdError, verdict.ConfigError, jsonschema_lite.SchemaError) as exc:
        sys.stderr.write(f"vr review --runner: config error: {getattr(exc, 'message', exc)}\n")
        hint = getattr(exc, "hint", "")
        if hint:
            sys.stderr.write(f"vr review --runner: hint: {hint}\n")
        return verdict.EXIT_CONFIG

    rdir = verdict.run_dir(root, binding.patch_id)
    stored = rdir / (f"spot-{sid}-findings.json" if is_spot else "findings.json")
    try:
        with open_isolated(isolation_kind(rcfg.isolation), root, commit, binding.head_tree) as wt:
            brief, meta = _brief_text(
                root, wt.path, binding, cfg, required, reasons, tm_text, tm_sha,
                isolation_kind(rcfg.isolation),
                exempt_paths=exempt_paths or None,
                focus_paths=focus_paths,
                focus_patterns=focus_patterns,
                lenses=lens_items or None,
                lenses_sha=lens_sha,
                skipped_binary_count=skipped_binary,
                exclude_patterns=exclude_patterns,
            )
            if is_spot and sid:
                review.write_spot_brief(root, binding, sid, brief, meta)
            else:
                review.write_brief(root, binding, brief, meta)
            active_fschema = _active_categories_schema(fschema)
            transport = gemini_schema(active_fschema) if rcfg.schema_dialect == "gemini" else runner_schema(active_fschema)
            schema_json = json.dumps(transport, separators=(",", ":"), allow_nan=False)
            probe_dir = wt.path / ".verifyrig-probe"
            probe_dir.mkdir(exist_ok=True)  # the one place the verifier may write
            schema_copy = wt.tmp / "findings.runner.schema.json"  # outside both trees
            schema_copy.write_text(schema_json + "\n", encoding="utf-8")
            last_message = wt.tmp / "last-message.json"
            values: Dict[str, Optional[str]] = {
                "worktree": str(wt.path),
                "schema": str(schema_copy),
                "schema_json": schema_json,
                "model": launch_model,
                "effort": launch_effort,
                "prompt": brief,
                "last_message": str(last_message),
                "settings": verifier_settings([wt.tmp], [probe_dir]),
            }
            argv = render_argv(rcfg.argv, values)
            before = tree_snapshot(root)
            if r4_note:
                print(r4_note)
            if tm_sha is not None:
                print(
                    f"vr review --runner: threat model {threat_model or review.DEFAULT_THREAT_MODEL.as_posix()} "
                    f"(sha256 {tm_sha[:12]})"
                )
            print(f"vr review --runner: launching {rcfg.tool} ({rcfg.extract}) in a disposable "
                  f"{isolation_kind(rcfg.isolation)}, tier {launch_tier}")
            result = launch(
                argv,
                wt.path,
                brief.encode("utf-8") if rcfg.stdin == "brief" else None,
                rcfg.timeout_seconds,
                tool=rcfg.tool,
                env_allow=rcfg.env_allow,
            )
            after = tree_snapshot(root)
            try:
                last_bytes: Optional[bytes] = last_message.read_bytes() if last_message.is_file() else None
            except OSError:
                last_bytes = None
    except verdict.ConfigError as exc:
        sys.stderr.write(f"vr review --runner: config error: {exc.message}\n")
        if exc.hint:
            sys.stderr.write(f"vr review --runner: hint: {exc.hint}\n")
        return verdict.EXIT_CONFIG

    if result.start_error:
        ext = Extraction(None, "not-started", "error", result.start_error)
    elif result.timed_out:
        ext = Extraction(None, "timeout", "error", f"no result within {rcfg.timeout_seconds}s; the process was killed")
    else:
        ext = extract(rcfg.extract, result.exit_code, result.stdout, result.stderr, last_bytes)
    try:
        current, _ = patchid.compute(root, staged=staged, base=base)
        moved = current.patch_id != binding.patch_id
    except patchid.PatchIdError:
        moved = True
    if before != after or moved:  # R3: the verifier must never write the author tree
        ext = Extraction(None, "author-tree-changed", "error", "the author tree changed during the review (R3)")

    rdir.mkdir(parents=True, exist_ok=True)
    stdout_name = f"spot-{sid}-runner.stdout" if is_spot else "runner.stdout"
    stderr_name = f"spot-{sid}-runner.stderr" if is_spot else "runner.stderr"
    (rdir / stdout_name).write_bytes(result.stdout)
    (rdir / stderr_name).write_bytes(result.stderr)
    if ext.findings_raw is not None:
        raw = _apply_launch_facts(ext.findings_raw, rcfg, rec_tier, rec_model)
        stored.write_bytes(raw)
        fdoc = findings.parse(raw, fschema)
    else:
        if stored.is_file():
            stored.unlink()  # a findings file from an earlier round must not stand in for this one
        fdoc = findings.parse(None, fschema, f"no findings from the runner: {ext.outcome}: {ext.detail}")
    record: Dict[str, Any] = {
        "exit": result.exit_code,
        "status": ext.status,
        "outcome": ext.outcome,
        "tool": rcfg.tool,
        "extract": rcfg.extract,
        "stdout_sha256": _sha(result.stdout),
        "model_family": rcfg.model_family,  # declared by the runner config, never the verifier (D15)
    }
    if ext.outcome == "recovered":
        record["denials"] = ext.denials
    if is_spot and sid and focus_paths and focus_patterns:
        try:
            spot_outcome, spot_reasons, spot_findings, spot_warnings = _evaluate_spot_findings(
                root, binding, cfg, rcfg, fdoc, author, required, focus_paths, ext, record,
                tm_sha, rec_tier, rec_model, rec_effort,
            )
            spot_doc: Dict[str, Any] = {
                "schema": "verifyrig/spot-review@1",
                "formal_verdict": False,
                "kit_version": KIT_VERSION,
                "patch_id": binding.patch_id,
                "scope": binding.scope,
                "focus_patterns": list(focus_patterns),
                "focus_paths": list(focus_paths),
                "severity_policy": cfg.severity_policy,
                "required_tier": required,
                "threat_model_sha256": tm_sha,
                "runner": record,
                "outcome": spot_outcome,
                "reasons": spot_reasons,
                "warnings": spot_warnings,
                "findings": spot_findings,
                "summary": (fdoc.data or {}).get("summary") if fdoc.valid else None,
                "created_at": verdict._now(),
            }
            if lens_items:
                spot_doc["lenses"] = [{"name": item["name"], "sha256": item["sha256"]} for item in lens_items]
                spot_doc["lenses_sha256"] = lens_sha
            if exclude_patterns:
                spot_doc["exclude_patterns"] = list(exclude_patterns)
            if skipped_binary > 0:
                spot_doc["skipped_binary_count"] = skipped_binary
            spot_out = rdir / f"spot-{sid}.json"
            verdict._write_json(spot_out, spot_doc)
        except (patchid.PatchIdError, verdict.ConfigError, jsonschema_lite.SchemaError) as exc:
            return verdict._config_exit(exc, "review --runner --focus")
        if ext.outcome != "ok":
            print(f"vr review --runner --focus: runner {ext.outcome}: {ext.detail}")
        verdict._print_outcome(
            f"spot-review {sid}, patch-id {binding.patch_id}, formal_verdict=false",
            verdict.Outcome(spot_outcome, spot_reasons, spot_findings, spot_warnings),
        )
        print(f"  written: {spot_out.relative_to(root).as_posix()} (formal verdict untouched)")
        return {"PASS": verdict.EXIT_PASS, "FAIL": verdict.EXIT_FAIL}.get(spot_outcome, verdict.EXIT_INCONCLUSIVE)
    try:
        record["attestation_sha256"] = write_attestation(
            root, cfg, binding, rcfg, record, result, last_bytes, fdoc.sha256,
            rec_tier, rec_model, rec_effort,
        )
        doc, outcome = verdict.build_document(
            root, binding, cfg, fdoc, author, vschema, runner=record, attested_by="vr", isolation=rcfg.isolation,
            verifier_effort=rec_effort,  # what vr passed to the tool, never what the verifier says (v0.7 §6)
            launched={"model": rec_model, "effort": rec_effort},
        )
        problems = jsonschema_lite.validate(doc, vschema)
        if problems:
            raise verdict.ConfigError("internal error: the computed verdict is schema-invalid: " + "; ".join(problems[:3]))
        out = verdict.verdict_path(root, binding.patch_id)
        verdict._write_json(out, doc)
    except (patchid.PatchIdError, verdict.ConfigError, jsonschema_lite.SchemaError) as exc:
        return verdict._config_exit(exc, "review --runner")
    if ext.outcome != "ok":
        print(f"vr review --runner: runner {ext.outcome}: {ext.detail}")
        if ext.outcome == "recovered":
            print("  the verdict below still requires complete, schema-valid findings (D9)")
    verdict._print_outcome(f"patch-id {binding.patch_id}, attested_by vr", outcome)
    print(f"  written: {out.relative_to(root).as_posix()}")
    verdict.record_telemetry(root, doc, cost)
    return {"PASS": verdict.EXIT_PASS, "FAIL": verdict.EXIT_FAIL}.get(outcome.verdict, verdict.EXIT_INCONCLUSIVE)
