"""`vr status [--short | --json]`: the verdict state of the current code state (design v0.5 §5).

Read-only and always exit 0: it is a reminder, not a gate (tool end-of-turn hooks call it,
D7). It never writes a verdict. It also derives the escalation ladder (``ladder.py``): the
failed rounds on this branch since its last PASS, the round the next review will be, repeated
root causes and the next ladder step (``STOP`` at the third failed round).

States: ``pass`` (a valid PASS for this patch-id), ``fail`` / ``inconclusive`` (a valid
verdict that is not PASS), ``stale`` (a verdict file that no longer matches), ``none``
(no verdict), ``empty`` (nothing to verify), ``unknown`` (the state could not be bound).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import decisions, gates, hooks, jsonschema_lite, ladder, patchid, posture, verdict

VR = "python3 .verifyrig/scripts/vr.py"


def _vr_cmd(windows: Optional[bool] = None) -> str:
    is_win = (os.name == "nt") if windows is None else windows
    return "py -3 .verifyrig/scripts/vr.py" if is_win else VR


def _next(scope: List[str]) -> List[str]:
    s = (" " + " ".join(scope)) if scope else ""
    cmd = _vr_cmd()
    return [
        f"{cmd} gate --full{s}",
        f"{cmd} review --runner{s} --author-tool <tool> --author-model <model> --author-tier <tier> --author-effort <effort>",
        f"{cmd} verdict check{s}",
    ]


def _add_ladder(state: Dict[str, Any], root: Path, binding: patchid.Binding) -> None:
    try:
        branch = verdict.current_branch(root)
        r4_docs = ladder.history(
            root,
            branch,
            base_ref=binding.base_ref,
            base_sha=binding.base_sha,
            scope=binding.scope,
        )
        lad_docs = ladder.ladder_history(
            root,
            branch,
            base_ref=binding.base_ref,
            base_sha=binding.base_sha,
            scope=binding.scope,
        )
        derived = ladder.derive(lad_docs)
        r4_fail_ids = {d.get("patch_id") for d in ladder.since_last_pass(r4_docs) if d.get("verdict") == "FAIL"}
        lad_fail_ids = {d.get("patch_id") for d in ladder.since_last_pass(lad_docs) if d.get("verdict") == "FAIL"}
        prior_unpushed = len(r4_fail_ids - lad_fail_ids)
    except Exception as exc:  # noqa: BLE001 - a reminder never crashes; the round is simply unknown
        state["problems"].append(f"escalation ladder unavailable: {exc.__class__.__name__}: {exc}")
        return
    state.update(
        {
            "round": derived["round"],
            "failed_rounds": derived["failed_rounds"],
            "prior_unpushed_fails": prior_unpushed,
            "repeated_root_causes": derived["repeated_root_causes"],
            "failed_verdicts": derived.get("failed_verdicts", []),
            "ladder": {"step": derived["step"], "action": derived["action"]},
        }
    )


def _add_posture(state: Dict[str, Any], root: Path) -> None:
    try:
        drift = posture.check_drift(root)
    except Exception as exc:  # noqa: BLE001 - a reminder never crashes
        state["problems"].append(f"posture check unavailable: {exc.__class__.__name__}: {exc}")
        return
    if not drift.get("configured"):
        return
    p = drift["posture"] or {}
    state["posture"] = {
        "preset": p.get("preset"),
        "visibility": p.get("visibility"),
        "needs_review": bool(drift.get("needs_review")),
        "triggers": list(drift.get("triggers") or []),
    }


def _add_hooks_warning(state: Dict[str, Any], root: Path) -> None:
    try:
        data, err = gates.load_config(root)
        if err:
            return
        vsec = data.get("verdict")
        enforce_at = vsec.get("enforce_at", "push") if isinstance(vsec, dict) else "push"
        if enforce_at != "commit":
            return
        info = hooks.installed_summary(root)
        if info["core_hooks_path"] is not None:
            state["hooks_warning"] = (
                f"verdict.enforce_at is 'commit' but core.hooksPath is set ({info['core_hooks_path']}); "
                "verifyrig pre-commit hook will not run"
            )
        elif not info["pre_commit"]:
            state["hooks_warning"] = (
                "verdict.enforce_at is 'commit' but the verifyrig pre-commit hook is not installed; "
                "run `vr hooks install`"
            )
    except Exception as exc:  # noqa: BLE001 - a reminder never crashes
        state["problems"].append(f"hooks check unavailable: {exc.__class__.__name__}: {exc}")


def _add_pending_decisions(state: Dict[str, Any], root: Path) -> None:
    try:
        state["pending_decisions"] = decisions.pending_count(root)
    except decisions.DecisionError as exc:
        state["pending_decisions"] = None
        state["problems"].append(f"pending decisions unavailable: {exc}")


def derive(cwd: Path, staged: bool = False, base: Optional[str] = None, range_scope: bool = False) -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "state": "unknown", "patch_id": None, "scope": None, "verdict": None,
        "attested_by": None, "round": None, "failed_rounds": None, "prior_unpushed_fails": 0,
        "repeated_root_causes": [], "failed_verdicts": [], "ladder": None, "posture": None,
        "hooks_warning": None, "pending_decisions": 0, "problems": [], "next": [],
    }
    try:
        root = patchid.repo_toplevel(cwd)
    except patchid.PatchIdError as exc:
        state["problems"] = [exc.message] + ([exc.hint] if exc.hint else [])
        return state
    _add_hooks_warning(state, root)
    _add_pending_decisions(state, root)
    try:
        staged = patchid.default_staged(root, staged, base, range_scope)
        binding, _ = patchid.compute(root, staged=staged, base=base)
    except patchid.PatchIdError as exc:
        state["problems"] = [exc.message] + ([exc.hint] if exc.hint else [])
        return state
    scope = ["--staged"] if binding.scope == "staged" else ["--base", binding.base_ref]
    state.update({"patch_id": binding.patch_id, "scope": binding.scope})
    _add_ladder(state, root, binding)
    _add_posture(state, root)
    if binding.patch_id == patchid.EMPTY:
        state["state"] = "empty"
        return state
    try:
        result = verdict.verify(root, binding)
    except (verdict.ConfigError, jsonschema_lite.SchemaError, patchid.PatchIdError) as exc:
        state["problems"] = [getattr(exc, "message", str(exc))]
        state["next"] = _next(scope)
        return state
    path = verdict.verdict_path(root, binding.patch_id)
    exists, doc = verdict._read_json(path)
    if isinstance(doc, dict) and isinstance(doc.get("verifier"), dict):
        state["attested_by"] = doc["verifier"].get("attested_by")
    if result.ok:
        state.update({"state": "pass", "verdict": "PASS"})
        return state
    if result.problems:
        state["state"] = "stale" if exists else "none"
        state["problems"] = list(result.problems)
    else:
        state["verdict"] = result.verdict
        state["state"] = str(result.verdict).lower()
    state["next"] = _next(scope)
    return state


def short_line(state: Dict[str, Any]) -> str:
    pid = (state.get("patch_id") or "?")[:12]
    word = state["state"]
    if word == "empty":
        return "verifyrig: nothing to verify (empty patch-id)"
    if word == "unknown":
        why = (state.get("problems") or ["state could not be bound"])[0]
        return f"verifyrig: verdict state unknown: {why}"
    if word == "pass":
        return f"verifyrig: verdict PASS for patch-id {pid} (attested_by {state.get('attested_by')})"
    label = {"none": "no verdict", "stale": "stale verdict", "fail": "verdict FAIL", "inconclusive": "verdict INCONCLUSIVE"}
    lad = state.get("ladder") or {}
    if lad.get("step") == "stop":
        return (
            f"verifyrig: STOP after {state.get('failed_rounds')} failed round(s) ({label.get(word, word)}, patch-id {pid}); "
            "write a threat model and bind it with `vr review --prepare --threat-model FILE`, then the lead intervenes "
            "(principles/escalation-ladder.md)"
        )
    first = state["next"][1] if len(state.get("next", [])) > 1 else ""
    extra = f" [{state['failed_rounds']} failed round(s); next is round {state['round']}]" if state.get("failed_rounds") else ""
    return f"verifyrig: {label.get(word, word)} for patch-id {pid}{extra}; next: {first}"


def run(
    cwd: Path, short: bool = False, as_json: bool = False, staged: bool = False, base: Optional[str] = None,
    range_scope: bool = False,
) -> int:
    try:
        state = derive(cwd, staged=staged, base=base, range_scope=range_scope)
    except Exception as exc:  # noqa: BLE001 - a reminder never crashes the caller's hook
        state = {"state": "unknown", "patch_id": None, "scope": None, "verdict": None, "attested_by": None,
                 "round": None, "failed_rounds": None, "prior_unpushed_fails": 0, "repeated_root_causes": [],
                 "failed_verdicts": [], "ladder": None, "hooks_warning": None, "pending_decisions": 0,
                 "problems": [f"{exc.__class__.__name__}: {exc}"], "next": []}
    if as_json:
        print(json.dumps(state, indent=2, sort_keys=True, allow_nan=False))
        return 0
    print(short_line(state))
    if not short:
        for p in state["problems"]:
            print(f"  - {p}")
        lad = state.get("ladder")
        if lad and lad["step"] != "none":
            print(f"  ladder: {lad['action']}")
            if state["repeated_root_causes"]:
                print(f"  repeated root cause(s): {', '.join(state['repeated_root_causes'])}")
            if state.get("failed_verdicts"):
                items = [
                    f"{str(v.get('patch_id') or '?')[:12]} ({v.get('created_at') or '?'})"
                    for v in state["failed_verdicts"][:5]
                ]
                extra = f" (+{len(state['failed_verdicts']) - 5} more)" if len(state["failed_verdicts"]) > 5 else ""
                print(f"  failed verdict(s): {', '.join(items)}{extra}")
        prior_n = state.get("prior_unpushed_fails")
        if isinstance(prior_n, int) and prior_n > 0:
            print(
                f"  prior unpushed FAILs (other local base): {prior_n} "
                "(excluded from this task's ladder; R4 still enforces their author strength)"
            )
        pstate = state.get("posture")
        if isinstance(pstate, dict) and pstate.get("needs_review"):
            kinds = ", ".join(t.get("kind", "?") for t in pstate.get("triggers", []))
            print(f"  posture review due: {kinds} (run `vr posture check` / `vr posture review`)")
        if state.get("hooks_warning"):
            print(f"  warning: {state['hooks_warning']}")
        pending_n = state.get("pending_decisions")
        if isinstance(pending_n, int) and pending_n > 0:
            print(
                f"  pending decisions: {pending_n} draft(s) awaiting human review "
                "(run `vr decision review-pending`)"
            )
        for n in state["next"]:
            print(f"  next: {n}")
    return 0
