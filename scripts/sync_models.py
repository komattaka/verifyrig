#!/usr/bin/env python3
"""Zero-dependency pluggable model catalog sync and D16 draft helper (stdlib only, Python 3.12+).

Sources:
  - ``openrouter``: fetches OpenRouter's public ``/api/v1/models`` (and optional ``/api/v1/benchmarks``)
  - ``local-cli``: runs a local CLI model listing (e.g. ``agy models``) and collapses effort suffixes
  - ``json``: reads a local OpenRouter JSON dump or normalized ``verifyrig/model-catalog@1`` file

Modes:
  - ``report``: prints a read-only catalog summary
  - ``kit-sync``: updates ``docs/model-catalog.json`` and writes a Draft PR report only on changes
  - ``d16-draft``: generates a D16 decision draft JSON + ``.verifyrig/profile.yaml`` snippet for a repo
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from verifyrig import KIT_VERSION, decisions, profiles  # noqa: E402

CATALOG_SCHEMA = "verifyrig/model-catalog@1"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_BENCHMARKS_URL = "https://openrouter.ai/api/v1/benchmarks"
DEFAULT_PROVIDERS = ("google", "anthropic", "openai", "x-ai")
PROVIDER_HARNESS_HINTS = {
    "google": "antigravity",
    "anthropic": "claude-code",
    "openai": "codex",
    "x-ai": "grok-build",
}
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
EFFORT_INDEX = {name: idx for idx, name in enumerate(EFFORT_ORDER)}
_CLI_SKIP_PREFIXES = ("fetching ", "loading ", "---", "===")


class SyncError(Exception):
    """Configuration, input, or fetch failure."""


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _round_price(value: Any) -> Optional[float]:
    num = _to_float(value)
    if num is None or num < 0:
        return None
    rounded = round(num, 6)
    return rounded if math.isfinite(rounded) else None


def _price_per_1m(value: Any) -> Optional[float]:
    num = _to_float(value)
    if num is None or num < 0:
        return None
    scaled = num * 1_000_000.0
    if not math.isfinite(scaled):
        return None
    rounded = round(scaled, 6)
    return rounded if math.isfinite(rounded) else None


def _round_score(value: Any) -> Optional[float]:
    num = _to_float(value)
    if num is None:
        return None
    rounded = round(num, 4)
    return rounded if math.isfinite(rounded) else None


def _sort_efforts(efforts: Iterable[str]) -> List[str]:
    seen = {profiles.norm(e) for e in efforts if str(e).strip()}
    known = [e for e in EFFORT_ORDER if e in seen]
    extra = sorted(e for e in seen if e not in EFFORT_INDEX)
    return known + extra


def _provider_filter(raw: Optional[str]) -> Optional[set[str]]:
    if raw is None:
        return set(DEFAULT_PROVIDERS)
    text = raw.strip().lower()
    if text in ("", "all", "*"):
        return None
    return {p.strip().lower() for p in text.split(",") if p.strip()}


def _first_not_none(mapping: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        val = mapping.get(key)
        if val is not None:
            return val
    return None


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r} is not allowed")


def _write_text(path: Path, text: str, label: str, *, mode: str = "w") -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path), mode, encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    except OSError as exc:
        raise SyncError(f"cannot write {label} {path}: {exc}") from exc


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTP redirects only to http/https targets with a non-empty netloc."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        try:
            parsed = urllib.parse.urlparse(newurl)
        except ValueError as exc:
            raise urllib.error.URLError(f"unsupported redirect URL {newurl!r}: {exc}") from exc
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise urllib.error.URLError(f"unsupported redirect URL {newurl!r}: only http and https URLs are allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_http_opener() -> urllib.request.OpenerDirector:
    """Build an opener without FTP/file/data handlers so redirects cannot leave http/https."""
    opener = urllib.request.OpenerDirector()
    handlers: List[Any] = [
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
    ]
    if hasattr(urllib.request, "HTTPSHandler"):
        handlers.append(urllib.request.HTTPSHandler())
    handlers.extend(
        [
            urllib.request.HTTPDefaultErrorHandler(),
            _HttpOnlyRedirectHandler(),
            urllib.request.HTTPErrorProcessor(),
        ]
    )
    for handler in handlers:
        opener.add_handler(handler)
    return opener


def _fetch_json(url: str, timeout: int = 30) -> Any:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise SyncError(f"unsupported URL {url!r}: {exc}") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise SyncError(f"unsupported URL {url!r}: only http and https URLs are allowed")
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": f"verifyrig-sync-models/{KIT_VERSION}",
            },
        )
        with _build_http_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        raise SyncError(f"failed to fetch {url}: {exc}") from exc
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise SyncError(f"invalid JSON from {url}: {exc}") from exc


def _extract_benchmark_map(raw: Any) -> Dict[str, Dict[str, Optional[float]]]:
    """Extract per-model benchmark scores from an OpenRouter benchmarks payload."""
    if not isinstance(raw, dict):
        items = raw if isinstance(raw, list) else []
    else:
        items = raw.get("data") if isinstance(raw.get("data"), list) else raw.get("benchmarks")
        if not isinstance(items, list):
            items = []
    out: Dict[str, Dict[str, Optional[float]]] = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("model_id") or row.get("id") or row.get("slug") or "").strip().lower()
        if not mid:
            continue
        scores = row.get("scores") if isinstance(row.get("scores"), dict) else row
        out[mid] = {
            "coding_score": _round_score(_first_not_none(scores, "coding_index", "coding_score")),
            "agentic_score": _round_score(_first_not_none(scores, "agentic_index", "agentic_score")),
            "intelligence_score": _round_score(_first_not_none(scores, "intelligence_index", "intelligence_score")),
        }
    return out


def normalize_openrouter_models(
    payload: Any,
    *,
    providers: Optional[set[str]] = None,
    bench_map: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
    source_name: str = "openrouter",
) -> List[Dict[str, Any]]:
    """Normalize an OpenRouter ``/api/v1/models`` JSON payload into sorted catalog entries."""
    if isinstance(payload, dict):
        raw_list = payload.get("data")
    elif isinstance(payload, list):
        raw_list = payload
    else:
        raise SyncError("expected JSON object with 'data' list or a JSON list")
    if not isinstance(raw_list, list):
        raise SyncError("OpenRouter payload 'data' must be a list")

    bench_lookup = bench_map or {}
    models: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or item.get("canonical_slug") or item.get("canonicalSlug") or "").strip()
        if not mid or mid in seen_ids:
            continue
        provider = mid.split("/", 1)[0].lower() if "/" in mid else "unknown"
        if providers is not None and provider not in providers:
            continue
        seen_ids.add(mid)
        params = item.get("supported_parameters") or item.get("supportedParameters") or []
        param_set = {str(p).strip().lower() for p in params} if isinstance(params, list) else set()
        efforts = ["low", "medium", "high"] if ("reasoning" in param_set or "include_reasoning" in param_set) else []
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        embedded_bench = item.get("benchmarks") if isinstance(item.get("benchmarks"), dict) else {}
        ext_bench = bench_lookup.get(mid.lower(), {})
        coding = _round_score(embedded_bench.get("coding_index"))
        agentic = _round_score(embedded_bench.get("agentic_index"))
        intel = _round_score(embedded_bench.get("intelligence_index"))
        if coding is None:
            coding = ext_bench.get("coding_score")
        if agentic is None:
            agentic = ext_bench.get("agentic_score")
        if intel is None:
            intel = ext_bench.get("intelligence_score")
        models.append(
            {
                "id": mid,
                "provider": provider,
                "harness_hint": PROVIDER_HARNESS_HINTS.get(provider),
                "name": str(item.get("name") or mid).strip(),
                "efforts": efforts,
                "coding_score": coding,
                "agentic_score": agentic,
                "intelligence_score": intel,
                "prompt_price_per_1m": _price_per_1m(pricing.get("prompt")),
                "completion_price_per_1m": _price_per_1m(pricing.get("completion")),
                "source": source_name,
            }
        )
    models.sort(key=lambda m: (m["provider"], m["id"]))
    return models


def normalize_catalog_payload(
    payload: Any,
    *,
    providers: Optional[set[str]] = None,
    source_name: str = "json",
) -> List[Dict[str, Any]]:
    """Normalize either an existing ``verifyrig/model-catalog@1`` document or an OpenRouter payload."""
    if isinstance(payload, dict) and isinstance(payload.get("models"), list):
        models: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for row in payload["models"]:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            provider = str(row.get("provider") or (mid.split("/", 1)[0] if "/" in mid else "unknown")).strip().lower()
            if providers is not None and provider not in providers:
                continue
            seen.add(mid)
            raw_efforts = row.get("efforts")
            if raw_efforts is None:
                efforts: List[str] = []
            elif isinstance(raw_efforts, list) and all(isinstance(e, str) for e in raw_efforts):
                efforts = _sort_efforts(raw_efforts)
            else:
                raise SyncError(f"catalog model {mid!r} field 'efforts' must be a list of strings")
            raw_hint = row.get("harness_hint")
            if raw_hint is not None and not isinstance(raw_hint, str):
                raise SyncError(f"catalog model {mid!r} field 'harness_hint' must be a string or null")
            harness_hint = (raw_hint.strip() if isinstance(raw_hint, str) else "") or PROVIDER_HARNESS_HINTS.get(provider)
            models.append(
                {
                    "id": mid,
                    "provider": provider,
                    "harness_hint": harness_hint,
                    "name": str(row.get("name") or mid).strip(),
                    "efforts": efforts,
                    "coding_score": _round_score(row.get("coding_score")),
                    "agentic_score": _round_score(row.get("agentic_score")),
                    "intelligence_score": _round_score(row.get("intelligence_score")),
                    "prompt_price_per_1m": _round_price(row.get("prompt_price_per_1m")),
                    "completion_price_per_1m": _round_price(row.get("completion_price_per_1m")),
                    "source": str(row.get("source") or source_name),
                }
            )
        models.sort(key=lambda m: (m["provider"], m["id"]))
        return models
    return normalize_openrouter_models(payload, providers=providers, source_name=source_name)


def parse_local_cli_models(text: str, *, harness: str = "antigravity") -> List[Dict[str, Any]]:
    """Parse ``agy models``-style output and collapse ``-<effort>`` suffixes into base models."""
    grouped: Dict[str, Dict[str, Any]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith(_CLI_SKIP_PREFIXES):
            continue
        if "\t" in line:
            slug, label = (part.strip() for part in line.split("\t", 1))
        else:
            parts = line.split(None, 1)
            slug = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else slug
        if not slug:
            continue
        base, suffix = profiles.split_effort_suffix(slug)
        clean_label = re.sub(r"\s*\((?:Low|Medium|High|XHigh|Max)\)\s*\Z", "", label, flags=re.IGNORECASE).strip()
        entry = grouped.setdefault(
            base,
            {
                "id": base,
                "provider": harness,
                "harness_hint": harness,
                "name": clean_label or base,
                "efforts": [],
                "coding_score": None,
                "agentic_score": None,
                "intelligence_score": None,
                "prompt_price_per_1m": None,
                "completion_price_per_1m": None,
                "source": "local-cli",
            },
        )
        if suffix is not None and suffix not in entry["efforts"]:
            entry["efforts"].append(suffix)
    models = list(grouped.values())
    for entry in models:
        entry["efforts"] = _sort_efforts(entry["efforts"])
    models.sort(key=lambda m: m["id"])
    return models


def _split_cli_cmd_windows(raw: str) -> List[str]:
    """Parse a Windows ``--cli-cmd`` into argv tokens, stripping outer quotes per CommandLineToArgvW rules."""
    if any(ch in raw for ch in ("\r", "\n", "\0")):
        raise SyncError(f"invalid --cli-cmd {raw!r}: contains control character")
    argv: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i] in " \t\v":
            i += 1
        if i >= n:
            break
        buf: List[str] = []
        in_quote = False
        bs = 0
        while i < n:
            ch = raw[i]
            if not in_quote and ch in " \t\v":
                break
            if ch == "\\":
                bs += 1
                i += 1
                continue
            if ch == '"':
                buf.append("\\" * (bs // 2))
                if bs % 2 == 1:
                    buf.append('"')
                else:
                    in_quote = not in_quote
                bs = 0
                i += 1
                continue
            if bs:
                buf.append("\\" * bs)
                bs = 0
            buf.append(ch)
            i += 1
        if in_quote:
            raise SyncError(f"invalid --cli-cmd {raw!r}: No closing quotation")
        if bs:
            buf.append("\\" * bs)
        argv.append("".join(buf))
    return argv


def fetch_models(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Load and normalize model records from the configured ``--source``."""
    providers = _provider_filter(args.providers)
    if args.source == "openrouter":
        models_payload = _fetch_json(args.models_url)
        bench_map: Dict[str, Dict[str, Optional[float]]] = {}
        if args.benchmarks_url:
            try:
                bench_map = _extract_benchmark_map(_fetch_json(args.benchmarks_url))
            except SyncError:
                bench_map = {}  # benchmarks endpoint is optional enrichment
        return normalize_openrouter_models(models_payload, providers=providers, bench_map=bench_map, source_name="openrouter")

    if args.source == "json":
        if not args.input:
            raise SyncError("--source json requires --input FILE")
        path = Path(args.input)
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise SyncError(f"cannot read JSON input {path}: {exc}") from exc
        return normalize_catalog_payload(payload, providers=providers, source_name="json")

    if args.source == "local-cli":
        if os.name == "nt":
            cmd = _split_cli_cmd_windows(args.cli_cmd)
        else:
            try:
                cmd = shlex.split(args.cli_cmd, posix=True)
            except ValueError as exc:
                raise SyncError(f"invalid --cli-cmd {args.cli_cmd!r}: {exc}") from exc
        if not cmd:
            raise SyncError("--cli-cmd must not be empty")
        resolved = shutil.which(cmd[0])
        if resolved:
            cmd = [resolved, *cmd[1:]]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SyncError(f"failed to execute {' '.join(cmd)}: {exc}") from exc
        if proc.returncode != 0:
            raise SyncError(f"{' '.join(cmd)} exited {proc.returncode}: {proc.stderr.strip()}")
        return parse_local_cli_models(proc.stdout, harness=args.harness or "antigravity")

    raise SyncError(f"unsupported source: {args.source}")


def _catalog_doc(models: List[Dict[str, Any]], source: str, timestamp: str) -> Dict[str, Any]:
    return {
        "schema": CATALOG_SCHEMA,
        "source": source,
        "updated_at": timestamp,
        "models": models,
    }


def diff_catalogs(old_models: Sequence[Dict[str, Any]], new_models: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare old vs new normalized model lists by model ``id``."""
    old_map = {m["id"]: m for m in old_models}
    new_map = {m["id"]: m for m in new_models}
    added = [new_map[k] for k in sorted(set(new_map) - set(old_map))]
    removed = [old_map[k] for k in sorted(set(old_map) - set(new_map))]
    updated: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for k in sorted(set(old_map) & set(new_map)):
        if old_map[k] != new_map[k]:
            updated.append((old_map[k], new_map[k]))
    return {
        "changed": bool(added or removed or updated),
        "added": added,
        "removed": removed,
        "updated": updated,
    }


def render_kit_sync_report(diff: Dict[str, Any], source: str, timestamp: str, total_models: int) -> str:
    """Render a concise Markdown report suitable for a weekly Draft PR body."""
    lines = [
        f"# verifyrig Model Catalog Sync ({timestamp})",
        "",
        f"- Source: `{source}`",
        f"- Tracked models: `{total_models}`",
        f"- Delta: `+{len(diff['added'])}` added, `-{len(diff['removed'])}` removed, `~{len(diff['updated'])}` updated",
        "",
    ]
    if diff["added"]:
        lines += ["## Added Models", "", "| Model ID | Provider | Efforts | Coding | Agentic | Price ($/1M in/out) |", "|---|---|---|---|---|---|"]
        for m in diff["added"][:50]:
            eff = ", ".join(m["efforts"]) or "-"
            pin = "-" if m["prompt_price_per_1m"] is None else f"{m['prompt_price_per_1m']:.2f}"
            pout = "-" if m["completion_price_per_1m"] is None else f"{m['completion_price_per_1m']:.2f}"
            cs = "-" if m["coding_score"] is None else f"{m['coding_score']:.1f}"
            ags = "-" if m["agentic_score"] is None else f"{m['agentic_score']:.1f}"
            lines.append(f"| `{m['id']}` | {m['provider']} | {eff} | {cs} | {ags} | {pin} / {pout} |")
        if len(diff["added"]) > 50:
            lines.append(f"| ... | ({len(diff['added']) - 50} more) | | | | |")
        lines.append("")
    if diff["removed"]:
        lines += ["## Removed Models", ""]
        for m in diff["removed"][:30]:
            lines.append(f"- `{m['id']}` ({m['provider']})")
        lines.append("")
    if diff["updated"]:
        lines += ["## Updated Metadata", ""]
        for old_m, new_m in diff["updated"][:30]:
            changed_keys = [k for k in new_m if old_m.get(k) != new_m.get(k)]
            lines.append(f"- `{new_m['id']}`: changed `{', '.join(changed_keys)}`")
        lines.append("")
    lines += [
        "## Maintainer Review Checklist",
        "- This automated PR updates `docs/model-catalog.json` only (`profiles/*.yaml` is never auto-mutated).",
        "- If a new model should enter the kit defaults, update `profiles/*.yaml`, regenerate `scripts/verifyrig/profile_hashes.py`, run `python scripts/validate_kit.py`, and run `trace-eval` Mode B before merging.",
        "",
    ]
    return "\n".join(lines)


def _write_github_output(path_str: Optional[str], changed: bool, added: int, removed: int, updated: int) -> None:
    target = path_str or os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    body = (
        f"changed={'true' if changed else 'false'}\n"
        f"added={added}\n"
        f"removed={removed}\n"
        f"updated={updated}\n"
    )
    _write_text(Path(target), body, "github-output", mode="a")


def run_report(models: List[Dict[str, Any]], as_json: bool) -> int:
    if as_json:
        print(json.dumps({"schema": CATALOG_SCHEMA, "count": len(models), "models": models}, indent=2, sort_keys=True, allow_nan=False))
        return 0
    print(f"verifyrig model catalog ({len(models)} models):")
    for m in models:
        eff = ",".join(m["efforts"]) or "-"
        print(f"- {m['id']} (provider={m['provider']}, efforts={eff}, coding={m['coding_score']}, source={m['source']})")
    return 0


def run_kit_sync(args: argparse.Namespace, models: List[Dict[str, Any]]) -> int:
    snap_path = Path(args.snapshot)
    snap_existed = snap_path.is_file()
    prev_models: List[Dict[str, Any]] = []
    if snap_existed:
        try:
            prev_data = json.loads(snap_path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise SyncError(f"cannot read existing snapshot {snap_path}: {exc}") from exc
        if not (isinstance(prev_data, dict) and isinstance(prev_data.get("models"), list)):
            raise SyncError(f"invalid existing snapshot {snap_path}: expected JSON object with 'models' list")
        prev_models = normalize_catalog_payload(prev_data, providers=None)
    diff = diff_catalogs(prev_models, models)
    effective_changed = bool(diff["changed"] or not snap_existed)
    diff["changed"] = effective_changed
    ts = decisions.fmt_ts(decisions.utc_now())
    if effective_changed:
        doc = _catalog_doc(models, args.source, ts)
        _write_text(
            snap_path,
            json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n",
            "snapshot",
        )
    report_text = render_kit_sync_report(diff, args.source, ts, len(models))
    if args.report_out:
        _write_text(Path(args.report_out), report_text, "report")
    _write_github_output(
        args.github_output,
        effective_changed,
        len(diff["added"]),
        len(diff["removed"]),
        len(diff["updated"]),
    )
    print(
        f"kit-sync: changed={'true' if effective_changed else 'false'} "
        f"(added={len(diff['added'])}, removed={len(diff['removed'])}, updated={len(diff['updated'])})"
    )
    return 0


def build_d16_model_draft(
    repo_root: Path,
    *,
    model: str,
    rank: str,
    efforts: Sequence[str],
    after: Optional[str] = None,
    expires_days: int = 180,
    harness: Optional[str] = None,
    utterance: Optional[str] = None,
    source_ref: str = "sync_models.py",
) -> Dict[str, Any]:
    """Build a valid D16 draft + exact ``.verifyrig/profile.yaml`` snippet for a new repo model."""
    if rank not in profiles.TIERS:
        raise SyncError(f"--rank must be one of {list(profiles.TIERS)}, got {rank!r}")
    norm_model = profiles.norm(model)
    if not norm_model or not profiles._NAME.match(norm_model):
        raise SyncError(f"invalid model identifier {model!r}")
    effort_list = _sort_efforts(efforts)
    if not effort_list:
        raise SyncError("--efforts must contain at least one valid effort")

    repo_profile = profiles.load(repo_root)
    if repo_profile is None and not harness:
        raise SyncError(f"no {profiles.PROFILE_RELPATH.as_posix()} in {repo_root}; pass --harness")
    target_harness = repo_profile.harness if repo_profile is not None else str(harness)
    kit = profiles.load_kit_default(target_harness)

    base_efforts = [profiles.norm(e) for e in (repo_profile.effort_order if repo_profile and repo_profile.effort_order else kit.effort_order or [])]
    bad_efforts = [e for e in effort_list if e not in base_efforts]
    if bad_efforts:
        raise SyncError(f"effort(s) {bad_efforts} are outside effort_order {base_efforts}")

    order = list(repo_profile.model_order if repo_profile and repo_profile.model_order is not None else kit.model_order or [])
    order_norms = [profiles.norm(m) for m in order]
    if after is not None:
        after_norm = profiles.norm(after)
        if after_norm == norm_model:
            raise SyncError(f"--after model {after!r} cannot be the same as --model {model!r}")
        if after_norm not in order_norms:
            raise SyncError(f"--after model {after!r} was not found in model_order {order}")
        if norm_model in order_norms:
            existing_idx = order_norms.index(norm_model)
            existing_val = order.pop(existing_idx)
            order_norms.pop(existing_idx)
            idx = order_norms.index(after_norm) + 1
            order.insert(idx, existing_val)
        else:
            idx = order_norms.index(after_norm) + 1
            order.insert(idx, norm_model)
    elif norm_model not in order_norms:
        order.append(norm_model)

    strength: Dict[str, Dict[str, str]] = {}
    if repo_profile and repo_profile.verifier_strength:
        for m, row in repo_profile.verifier_strength.items():
            strength[profiles.norm(m)] = {profiles.norm(e): r for e, r in row.items()}
    model_row = strength.setdefault(norm_model, {})
    for e in effort_list:
        model_row[e] = rank

    effort_order = list(repo_profile.effort_order) if (repo_profile and repo_profile.effort_order is not None) else None
    override_prof = profiles.Profile(
        target_harness,
        dict(kit.tiers),
        repo_profile.cross_family if repo_profile else kit.cross_family,
        None,
        {},
        order,
        effort_order,
        strength,
    )
    digest = profiles.strength_override_digest(override_prof)
    now = decisions.utc_now()
    if not isinstance(expires_days, int) or isinstance(expires_days, bool) or expires_days < 1:
        raise SyncError(f"--expires-days must be a positive integer, got {expires_days!r}")
    try:
        expires_at = decisions.fmt_ts(now + timedelta(days=expires_days))
    except OverflowError as exc:
        raise SyncError(f"--expires-days {expires_days} is out of range: {exc}") from exc
    eff_csv = ",".join(effort_list)
    statement = f"Approve {norm_model} ({eff_csv}) at {rank} in .verifyrig/profile.yaml strength_sha256:{digest}"
    if len(statement) > 400:
        raise SyncError("generated D16 statement exceeds 400 characters")
    human_words = utterance or f"Approve adding {norm_model} ({eff_csv}) as {rank} in .verifyrig/profile.yaml."
    draft = {
        "statement": statement,
        "scope": [profiles.PROFILE_RELPATH.as_posix()],
        "source": {"kind": "human-cli", "ref": source_ref, "utterance": human_words},
        "expires_at": expires_at,
    }
    decisions.make_record(draft, now)  # validate against decision.schema.json + semantic rules

    snippet_lines = [
        f"model_order: {' < '.join(order)}",
        "verifier_strength:",
    ]
    for m, row in strength.items():
        flow = ", ".join(f"{e}: {r}" for e, r in row.items())
        snippet_lines.append(f"  {m}: {{{flow}}}")
    snippet_lines.append("verifier_strength_decision: <PASTE_DECISION_ID_HERE>")

    return {
        "digest": digest,
        "draft": draft,
        "profile_snippet": "\n".join(snippet_lines),
    }


def run_d16_draft(args: argparse.Namespace) -> int:
    if not args.model or not args.rank:
        raise SyncError("--mode d16-draft requires --model and --rank")
    raw_efforts = "low,medium,high" if args.efforts is None else args.efforts
    efforts = [e.strip() for e in raw_efforts.split(",") if e.strip()]
    res = build_d16_model_draft(
        Path(args.repo).resolve(),
        model=args.model,
        rank=args.rank,
        efforts=efforts,
        after=args.after,
        expires_days=args.expires_days,
        harness=args.harness,
        utterance=args.utterance,
        source_ref=args.source_ref,
    )
    if args.out_draft:
        out_path = Path(args.out_draft)
        _write_text(
            out_path,
            json.dumps(res["draft"], indent=2, ensure_ascii=True, allow_nan=False) + "\n",
            "D16 draft",
        )
        print(f"wrote D16 draft: {out_path}")
    else:
        print("# D16 draft JSON:")
        print(json.dumps(res["draft"], indent=2, ensure_ascii=True, allow_nan=False))
    print("\n# Add/update in .verifyrig/profile.yaml (after confirming via `vr decision add --from <draft.json>`):")
    print(res["profile_snippet"])
    if args.out_draft:
        print(f"\n# Next (at an interactive terminal):\npython3 .verifyrig/scripts/vr.py decision add --from {args.out_draft}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pluggable model catalog sync and D16 draft helper (stdlib only)")
    p.add_argument("--source", default="json", choices=("openrouter", "local-cli", "json"))
    p.add_argument("--mode", default="report", choices=("report", "kit-sync", "d16-draft"))
    p.add_argument("--input", default=None, help="JSON file for --source json")
    p.add_argument("--providers", default=",".join(DEFAULT_PROVIDERS), help="Comma-separated provider filter or 'all'")
    p.add_argument("--models-url", default=OPENROUTER_MODELS_URL)
    p.add_argument("--benchmarks-url", default=OPENROUTER_BENCHMARKS_URL)
    p.add_argument("--cli-cmd", default="agy models", help="CLI command for --source local-cli")
    p.add_argument("--harness", default="antigravity", help="Harness hint/fallback when repo has no installed profile")
    p.add_argument("--snapshot", default="docs/model-catalog.json", help="Snapshot JSON path for --mode kit-sync")
    p.add_argument("--report-out", default=None, help="Optional Markdown report output path for --mode kit-sync")
    p.add_argument("--github-output", default=None, help="Optional GITHUB_OUTPUT path for CI")
    p.add_argument("--json", action="store_true", help="Emit JSON in --mode report")
    # d16-draft options
    p.add_argument("--repo", default=".", help="Target repository root for --mode d16-draft")
    p.add_argument("--model", default=None, help="Base model slug to add in --mode d16-draft")
    p.add_argument("--rank", default=None, choices=("light", "standard", "high"), help="Strength rank for --mode d16-draft")
    p.add_argument("--efforts", default="low,medium,high", help="Comma-separated supported efforts for --mode d16-draft")
    p.add_argument("--after", default=None, help="Place new model after this existing model in model_order")
    p.add_argument("--expires-days", type=int, default=180, help="Decision expiry window in days (default: 180)")
    p.add_argument("--utterance", default=None, help="Quoted human approval text for D16 draft")
    p.add_argument("--source-ref", default="sync_models.py", help="D16 source.ref label")
    p.add_argument("--out-draft", default=None, help="Output file path for D16 draft JSON")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdio()
    args = _build_parser().parse_args(argv)
    try:
        if args.mode == "d16-draft":
            return run_d16_draft(args)
        models = fetch_models(args)
        if args.mode == "kit-sync":
            return run_kit_sync(args, models)
        return run_report(models, args.json)
    except (SyncError, profiles.ProfileError, decisions.DecisionError) as exc:
        sys.stderr.write(f"sync_models: error: {getattr(exc, 'message', exc)}\n")
        return 3


if __name__ == "__main__":
    sys.exit(main())
