"""`vr routing propose`: raise-only author-role proposals from measured routing telemetry (design v0.7 §6, §9, rollout step 3).

Read-only by default: verifies the telemetry hash chain first (exit 2 on broken/invalid store),
enforces the confounding window guard (`NO_ENTRY` unless `confounding.proposal_action == "eligible"`),
and emits strictly monotonic author-role **raise** proposals (never lowers either `(model, effort)`
axis, never touches `role == "verifier"`, never lowers consequence tier floors or verifier strength — NG1).
Never modifies `profiles/*.yaml` or `.verifyrig/` stores; optional `--out FILE` writes only that file.

Exit codes (design v0.7 §9):
  0: no proposals (`NO_ENTRY` or `KEEP_BASE`)
  1: one or more raise proposals generated (`PROPOSE`)
  2: broken telemetry chain or invalid line (`INCONCLUSIVE`; nothing printed on stdout)
  3: configuration / parameter error
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import decisions, findings, jsonschema_lite, patchid, profiles, routing, routing_report
from .decisions import StoreError

PROPOSAL_SCHEMA = "verifyrig/routing-proposal@1"
SCHEMA_FILE = "routing-proposal.schema.json"
MIN_N_RAISE = routing_report.MIN_N
POSTERIOR_PROB_THRESHOLD = 0.90
REWORK_THRESHOLD = 1.0
RAISE_VALIDITY_DAYS = 90

EXIT_NO_PROPOSAL = 0
EXIT_PROPOSALS = 1
EXIT_BROKEN = 2
EXIT_CONFIG = patchid.EXIT_CONFIG


def next_raise_step(kit: profiles.Profile, model: str, effort: str) -> Optional[Tuple[str, str]]:
    """Return the smallest monotonic raise above `(model, effort)` on `kit`'s orders, or None.

    Raises `effort` by 1 step first; when already at top `effort`, raises `model` by 1 step while
    keeping the current top `effort` unchanged (NG1: never lowers either axis).
    """
    models = list(kit.model_order or [])
    efforts = list(kit.effort_order or [])
    m_norms = [profiles.norm(m) for m in models]
    e_norms = [profiles.norm(e) for e in efforts]
    m_key = profiles.canonical_model(model, effort, m_norms)
    if m_key is None:
        return None
    try:
        m_idx = m_norms.index(m_key)
        e_idx = e_norms.index(profiles.norm(effort))
    except ValueError:
        return None
    table = profiles.effective_strength(None, kit) if kit.verifier_strength else None

    def _supported(cm: str, ce: str) -> bool:
        return table is None or profiles.lookup_rank(table, cm, ce) is not None

    cand: Optional[Tuple[str, str]] = None
    for e in efforts[e_idx + 1:]:
        if _supported(models[m_idx], e):
            cand = (models[m_idx], e)
            break
    if cand is None:
        for m in models[m_idx + 1:]:
            for e in efforts[e_idx:]:
                if _supported(m, e):
                    cand = (m, e)
                    break
            if cand is not None:
                break
    if cand is None:
        return None
    if profiles.at_least(kit, cand[0], cand[1], model, effort) is not True:
        return None
    if (profiles.norm(cand[0]), profiles.norm(cand[1])) == (m_key, profiles.norm(effort)):
        return None
    return cand


def validate_proposal_safety(
    kit: profiles.Profile, role: str, current: Tuple[str, str], proposed: Tuple[str, str]
) -> Optional[str]:
    """Code-level NG1 enforcement: author roles only, strict non-lowering monotonic raise."""
    if role not in routing.ROLES:
        return f"role {role!r} is outside author roles {list(routing.ROLES)} (NG1: verifier is out of routing reach)"
    if profiles.at_least(kit, proposed[0], proposed[1], current[0], current[1]) is not True:
        return f"proposed {(proposed[0], proposed[1])} lowers or is unordered against {(current[0], current[1])} (NG1)"
    models = [profiles.norm(m) for m in kit.model_order or []]
    cur_model = profiles.canonical_model(current[0], current[1], models) or profiles.norm(current[0])
    prop_model = profiles.canonical_model(proposed[0], proposed[1], models) or profiles.norm(proposed[0])
    if (prop_model, profiles.norm(proposed[1])) == (cur_model, profiles.norm(current[1])):
        return "proposed model/effort equals current assignment"
    return None


def _data_sha256(store: routing.Store, params: Dict[str, Any], confounding: Dict[str, Any]) -> str:
    payload = decisions.canonical(
        {"head": store.head, "lines": len(store.records), "parameters": params, "confounding": confounding}
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_proposals(
    root: Path,
    now: datetime,
    window_days: int = 90,
    lag_days: int = 30,
    abandon_days: int = 14,
) -> Dict[str, Any]:
    """Compute raise-only routing proposals. Raises ``StoreError`` on broken store, ``RoutingError`` on bad config."""
    store = routing.load_store(root)
    changes, _ = routing_report.assemble(root, store, now, window_days)
    confounding = routing_report.assess_confounding(changes)
    params = {
        "window_days": window_days,
        "lag_days": lag_days,
        "abandon_days": abandon_days,
        "min_n_raise": MIN_N_RAISE,
        "posterior_prob_threshold": POSTERIOR_PROB_THRESHOLD,
        "rework_threshold": REWORK_THRESHOLD,
    }
    data_sha = _data_sha256(store, params, confounding)
    store_meta = {"exists": store.exists, "lines": len(store.records), "head": store.head}

    try:
        repo_profile = profiles.load(root)
        raw_kit = profiles.load_kit_default(repo_profile.harness) if repo_profile is not None else None
        if (
            raw_kit is not None
            and repo_profile is not None
            and not profiles.override_problems(repo_profile, raw_kit, repo_root=root, now=now)
        ):
            kit: Optional[profiles.Profile] = profiles.effective_profile(
                repo_profile, raw_kit, approved=profiles.has_approved_override(repo_profile, raw_kit, root, now=now)
            )
        else:
            kit = raw_kit
    except profiles.ProfileError:
        kit = None

    def finish(action: str, reason: str, proposals: List[Dict[str, Any]], skipped: List[Dict[str, Any]]) -> Dict[str, Any]:
        doc: Dict[str, Any] = {
            "schema": PROPOSAL_SCHEMA,
            "generated_at": decisions.fmt_ts(now),
            "action": action,
            "parameters": params,
            "store": store_meta,
            "data_sha256": data_sha,
            "confounding": confounding,
            "reason": reason,
            "proposals": proposals,
            "skipped": skipped,
        }
        schema = findings.load_schema(SCHEMA_FILE)
        problems = jsonschema_lite.validate(doc, schema)
        if problems:
            raise routing.RoutingError("internal error: routing proposal is schema-invalid: " + "; ".join(problems[:3]))
        return doc

    if not store.exists or not changes:
        return finish("NO_ENTRY", "no routing telemetry changes in window (fail-closed: NO_ENTRY)", [], [])

    if confounding["proposal_action"] != "eligible":
        return finish("NO_ENTRY", f"window excluded by confounding guard: {confounding['reason']}", [], [])

    if kit is None:
        return finish(
            "NO_ENTRY",
            "no trusted installed kit profile (.verifyrig/profile.yaml); cannot determine model/effort order",
            [],
            [],
        )

    facts = [routing_report.Facts(ch, kit, now, lag_days, abandon_days) for ch in changes]
    entries, posteriors = routing_report.build_view_with_posteriors(facts, lambda ch: ch.expected_tier)

    proposals: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    expires_at = decisions.fmt_ts(now + timedelta(days=RAISE_VALIDITY_DAYS))

    for entry in entries:
        cell = entry["cell"]
        tier = entry["tier"]
        key = (cell["role"], cell["model"], cell["effort"], cell["task_class"], cell["area"])
        post = posteriors[(tier, key)]

        if cell["role"] not in routing.ROLES:
            skipped.append({"cell": cell, "tier": tier, "reason": "not_author_role"})
            continue

        if len(post["verifier_pairs"]) > 1:
            skipped.append({"cell": cell, "tier": tier, "reason": "verifier_mixed"})
            continue

        triggers: List[str] = []
        conf = entry["confirmed_rate"]
        if conf["n"] >= MIN_N_RAISE and post["confirmed_rate"]["prob_worse"] >= POSTERIOR_PROB_THRESHOLD:
            triggers.append("confirmed_rate_worse")
        esc = entry["escape_rate"]
        if esc["n"] >= MIN_N_RAISE and post["escape_rate"]["prob_worse"] >= POSTERIOR_PROB_THRESHOLD:
            triggers.append("escape_rate_worse")
        rw = entry["rework"]
        if rw["n"] >= MIN_N_RAISE and rw["mean"] is not None and rw["mean"] >= REWORK_THRESHOLD:
            triggers.append("rework_high")

        if not triggers:
            if entry["insufficient"]:
                skipped.append({"cell": cell, "tier": tier, "reason": "insufficient"})
            continue

        next_step = next_raise_step(kit, cell["model"], cell["effort"])
        if next_step is None:
            skipped.append({"cell": cell, "tier": tier, "reason": "already_top_or_unordered"})
            continue

        safety_err = validate_proposal_safety(kit, cell["role"], (cell["model"], cell["effort"]), next_step)
        if safety_err is not None:
            skipped.append({"cell": cell, "tier": tier, "reason": safety_err})
            continue

        prop_model, prop_effort = next_step
        stmt = (
            f"Raise routing override for role={cell['role']}, task_class={cell['task_class']}, area={cell['area']} "
            f"from {cell['model']}/{cell['effort']} to {prop_model}/{prop_effort} "
            f"(triggers: {', '.join(triggers)}; data_sha256: {data_sha[:12]})"
        )
        proposals.append(
            {
                "when": {"role": cell["role"], "task_class": cell["task_class"], "area": cell["area"]},
                "tier": tier,
                "direction": "raise",
                "current": {"model": cell["model"], "effort": cell["effort"]},
                "proposed": {"model": prop_model, "effort": prop_effort},
                "rules_triggered": triggers,
                "evidence": {
                    "n": entry["n"],
                    "confirmed_rate": {
                        "n": conf["n"],
                        "observed": conf["observed"],
                        "mean": conf["mean"],
                        "prob_worse": post["confirmed_rate"]["prob_worse"],
                    },
                    "escape_rate": {
                        "n": esc["n"],
                        "observed": esc["observed"],
                        "mean": esc["mean"],
                        "prob_worse": post["escape_rate"]["prob_worse"],
                    },
                    "rework": {"n": rw["n"], "mean": rw["mean"]},
                    "data_sha256": data_sha,
                },
                "decision_draft": {
                    "statement": stmt,
                    "scope": [".verifyrig/profile.yaml"],
                    "source": {"kind": "doc", "ref": f"vr-routing-propose:{store.head[:12]}", "utterance": stmt},
                    "expires_at": expires_at,
                },
            }
        )

    if proposals:
        return finish("PROPOSE", f"{len(proposals)} raise proposal(s) generated (human approval + trace-eval Mode A required)", proposals, skipped)
    return finish("KEEP_BASE", "no author cell crossed a raise threshold; retain base profile mapping", [], skipped)


def render_markdown(doc: Dict[str, Any]) -> str:
    p = doc["parameters"]
    conf = doc["confounding"]
    lines = [
        f"# Routing proposals ({doc['generated_at']})",
        "",
        f"- **Action**: `{doc['action']}` - {doc['reason']}",
        f"- **Window**: {p['window_days']}d (escape lag {p['lag_days']}d, abandon {p['abandon_days']}d, min n={p['min_n_raise']})",
        f"- **Confounding**: confounded={str(conf['confounded']).lower()} harness={conf['harness_state']} ({conf['reason']})",
        f"- **Telemetry**: {doc['store']['lines']} line(s), head `{doc['store']['head'][:12]}`, data_sha256 `{doc['data_sha256'][:12]}`",
        "",
    ]
    if doc["proposals"]:
        lines += [
            "| Role | Task class | Area | Current | Proposed | Triggers | n |",
            "|---|---|---|---|---|---|---:|",
        ]
        for prop in doc["proposals"]:
            w, c, pr = prop["when"], prop["current"], prop["proposed"]
            lines.append(
                f"| {w['role']} | {w['task_class']} | {w['area']} | {c['model']}/{c['effort']} | "
                f"{pr['model']}/{pr['effort']} | {', '.join(prop['rules_triggered'])} | {prop['evidence']['n']} |"
            )
        lines += [
            "",
            "```yaml",
            "# Proposed overrides (review manually; trace-eval Mode A + `vr decision add --from <draft.json>` required):",
            "routing_overrides:",
        ]
        for prop in doc["proposals"]:
            w, pr = prop["when"], prop["proposed"]
            lines.append(f"  - when: {{role: {w['role']}, task_class: {w['task_class']}, area: {w['area']}}}")
            lines.append(f"    use: {{model: {pr['model']}, effort: {pr['effort']}}}")
            lines.append(f"    data_sha256: {prop['evidence']['data_sha256']}")
        lines.append("```")
    if doc["skipped"]:
        lines += ["", "Skipped cells:"]
        for item in doc["skipped"]:
            c = item["cell"]
            lines.append(
                f"- {c['role']} {c['model']}/{c['effort']} {c['task_class']} area={c['area']} tier={item['tier']}: {item['reason']}"
            )
    return "\n".join(lines) + "\n"


def run(cwd: Path, args: Any) -> int:
    """`vr routing propose`: exit 0 (no proposal), 1 (proposals written), 2 (broken chain), 3 (config error)."""
    root = patchid.repo_toplevel(cwd)
    for name in ("window_days", "lag_days", "abandon_days"):
        value = getattr(args, name)
        if value < (0 if name == "lag_days" else 1):
            raise routing.RoutingError(f"--{name.replace('_', '-')} must be {'at least 0' if name == 'lag_days' else 'at least 1'}")
    try:
        doc = build_proposals(root, decisions.utc_now(), args.window_days, args.lag_days, args.abandon_days)
    except StoreError as exc:
        sys.stderr.write(f"vr routing propose: INCONCLUSIVE: {routing.STORE_RELPATH.as_posix()} {exc} (no proposals emitted)\n")
        return EXIT_BROKEN
    except (routing.RoutingError, jsonschema_lite.SchemaError) as exc:
        sys.stderr.write(f"vr routing propose: INCONCLUSIVE: {exc}\n")
        return EXIT_BROKEN
    rendered = json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n" if args.json else render_markdown(doc)
    sys.stdout.write(rendered)
    if args.out is not None:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = Path(cwd) / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8", newline="\n")
    return EXIT_PROPOSALS if doc["action"] == "PROPOSE" else EXIT_NO_PROPOSAL
