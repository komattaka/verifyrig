"""Escalation ladder state derived from the branch's local verdicts (design v0.5 §3.5, D3, S6).

Nothing is hand-written: the rounds are the FAIL verdicts recorded for the current branch
since its last PASS (``.verifyrig/verdicts/*.json``, local and git-ignored by default).
An INCONCLUSIVE verdict is not a failed round (re-running a review or a gate must not
escalate the implementer); a Layer 1 failure is a FAIL verdict, so it shares the ladder.

Steps by ``failed_rounds``:

* 0: no step.
* 1: ``fresh_implementer`` - fix in a fresh implementer context that gets only the CONFIRMED findings.
* 2: ``raise_tier`` when the latest failure repeats an earlier ``root_cause`` (raise the implementer
  one tier and re-plan); ``stop`` instead when the implementer already ran at the top tier (D3: with
  no higher tier available, stop at round 2); otherwise still ``fresh_implementer``.
* 3 or more: ``stop`` - write a threat model, bind it, then the lead intervenes.

Honest limit: verdicts are local files, so deleting them resets the count. The ladder is a
guide for the agent and the human, not a security boundary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import findings, jsonschema_lite, profiles

STOP_ROUND = 3
TOP_TIER = profiles.TIERS[-1]
LAYER1_PREFIX = "Layer 1 full gate failed:"
_TRUNK_BRANCHES = frozenset({"main", "master", "trunk", "develop"})

ACTIONS = {
    "none": "no failed round on this branch since its last PASS",
    "fresh_implementer": (
        "ladder step 1: fix in a fresh implementer context that gets only the CONFIRMED findings "
        "(path:line, scenario, repro), not the previous transcript"
    ),
    "raise_tier": (
        "ladder step 2: the same root cause failed twice; raise the implementer one tier and re-plan "
        "(a fresh context again)"
    ),
    "stop": (
        "ladder step 3 STOP: write a threat model (15 lines or fewer: trusted, defended, out of scope) and bind it "
        "with `vr review --prepare --threat-model FILE`; then the lead fixes directly (still separately verified), "
        "narrows the scope, or redesigns"
    ),
}


def root_causes(doc: Dict[str, Any]) -> List[str]:
    """The root causes that made a FAIL verdict: CONFIRMED slugs, and the failing Layer 1 checks."""
    causes: List[str] = []
    for item in doc.get("findings", []):
        if item.get("final") == "CONFIRMED" and item.get("root_cause"):
            causes.append(str(item["root_cause"]))
    for reason in doc.get("verdict_reasons", []):
        if isinstance(reason, str) and reason.startswith(LAYER1_PREFIX):
            causes.append("layer1:" + reason[len(LAYER1_PREFIX):].strip())
    return sorted(set(causes))


def resolve_symbolic_ref(repo_root: Path, ref: Optional[str]) -> Optional[str]:
    """Return the full ``refs/...`` name for ``ref`` when it currently resolves, else None."""
    if not ref or not ref.strip():
        return None
    from . import verdict

    proc = verdict._git(Path(repo_root), "rev-parse", "--verify", "--quiet", "--symbolic-full-name", ref.strip())
    if proc.returncode != 0:
        return None
    full = proc.stdout.decode("utf-8", "replace").strip()
    return full if full.startswith("refs/") else None


def is_same_branch_remote_base(
    branch: Optional[str], base_ref: Optional[str], repo_root: Optional[Path] = None
) -> bool:
    """True only when ``branch`` is a trunk branch and ``base_ref`` resolves to its own remote-tracking ref."""
    if not branch or not base_ref or branch not in _TRUNK_BRANCHES:
        return False
    ref = base_ref.strip()
    if ref.startswith("refs/remotes/"):
        rest = ref[len("refs/remotes/"):]
        return "/" in rest and rest.split("/", 1)[1] == branch
    if ref.startswith("refs/") or repo_root is None:
        return False
    full = resolve_symbolic_ref(Path(repo_root), ref)
    if not full or not full.startswith("refs/remotes/"):
        return False
    rest = full[len("refs/remotes/"):]
    return "/" in rest and rest.split("/", 1)[1] == branch


def any_remote_covers_base(repo_root: Path, branch: Optional[str], base_sha: Optional[str]) -> bool:
    """True when any live ``refs/remotes/<remote>/<branch>`` covers ``base_sha`` as an ancestor."""
    if not branch or not base_sha or branch not in _TRUNK_BRANCHES:
        return False
    from . import patchid, verdict

    proc = verdict._git(Path(repo_root), "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes")
    if proc.returncode != 0:
        return False
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        refname, sha = parts[0].strip(), parts[1].strip()
        if not refname.startswith("refs/remotes/"):
            continue
        rest = refname[len("refs/remotes/"):]
        if "/" in rest and rest.split("/", 1)[1] == branch and patchid._is_ancestor(Path(repo_root), base_sha, sha):
            return True
    return False


def history(
    repo_root: Path,
    branch: Optional[str],
    exclude_patch: Optional[str] = None,
    *,
    base_ref: Optional[str] = None,
    base_sha: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The schema-valid verdicts recorded for ``branch``, oldest first (empty without a branch).

    When working directly on a trunk/same-named branch against its own remote tracking ref
    (e.g. ``branch == 'main'`` and ``base_ref == 'origin/main'``), scope to ``base_sha`` so old
    failed verdicts from previous push cycles before ``origin/main`` advanced do not accumulate forever.
    Feature branches keep full branch history across rebases so R4 cannot be bypassed by rebasing.
    """
    if not branch:
        return []
    vdir = Path(repo_root) / ".verifyrig" / "verdicts"
    if not vdir.is_dir():
        return []
    from . import verdict  # late: verdict imports this module's siblings only at use time

    scope_to_base = bool(base_sha) and is_same_branch_remote_base(branch, base_ref, repo_root=repo_root)
    schema = findings.load_schema(findings.VERDICT_SCHEMA_FILE)
    docs: List[Tuple[str, int, str, Dict[str, Any]]] = []
    for path in sorted(vdir.glob("*.json")):
        if exclude_patch and path.stem == exclude_patch:
            continue
        _, doc = verdict._read_json(path)
        if not isinstance(doc, dict) or jsonschema_lite.validate(doc, schema):
            continue
        if doc.get("branch") != branch:
            continue
        if scope_to_base and (doc.get("base") or {}).get("sha") != base_sha:
            continue
        try:
            mtime = path.stat().st_mtime_ns  # created_at has one-second resolution; mtime orders ties
        except OSError:
            mtime = 0
        docs.append((str(doc.get("created_at")), mtime, path.name, doc))
    docs.sort(key=lambda item: item[:3])
    return [item[3] for item in docs]


def since_last_pass(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The verdicts after the most recent PASS."""
    last = -1
    for i, doc in enumerate(docs):
        if doc.get("verdict") == "PASS":
            last = i
    return docs[last + 1 :]


def failed_rounds_before(
    repo_root: Path,
    branch: Optional[str],
    exclude_patch: Optional[str] = None,
    *,
    base_ref: Optional[str] = None,
    base_sha: Optional[str] = None,
) -> int:
    docs = history(repo_root, branch, exclude_patch, base_ref=base_ref, base_sha=base_sha)
    return sum(1 for d in since_last_pass(docs) if d.get("verdict") == "FAIL")


def derive(docs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Round, repeated root causes and the next ladder step from a branch's verdict history."""
    fails = [d for d in since_last_pass(docs) if d.get("verdict") == "FAIL"]
    n = len(fails)
    repeated: List[str] = []
    if n >= 2:
        latest = set(root_causes(fails[-1]))
        earlier = set()
        for d in fails[:-1]:
            earlier |= set(root_causes(d))
        repeated = sorted(latest & earlier)
    top = bool(fails) and (fails[-1].get("author") or {}).get("tier") == TOP_TIER
    if n == 0:
        step = "none"
    elif n >= STOP_ROUND:
        step = "stop"
    elif n == 2 and repeated:
        step = "stop" if top else "raise_tier"
    else:
        step = "fresh_implementer"
    return {
        "failed_rounds": n,
        "round": n + 1,
        "repeated_root_causes": repeated,
        "implementer_at_top_tier": top,
        "step": step,
        "action": ACTIONS[step],
        "failed_verdicts": [
            {
                "patch_id": d.get("patch_id"),
                "created_at": d.get("created_at"),
                "base_sha": (d.get("base") or {}).get("sha"),
            }
            for d in fails
        ],
    }
