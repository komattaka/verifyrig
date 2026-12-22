"""`vr routing report`: read-only metrics over the routing telemetry (design v0.7 §5, rollout step 2).

The chain and the schema are verified first (``routing.load_store``): a broken chain or an invalid line is
exit 2 and prints nothing else. A missing store is an empty report (exit 0).

Units and weights
-----------------
A *change* is one ``assign`` line (its ``change_id``) inside the observation window. A *cell* is
``(role, assigned model, assigned effort, task_class, area)``; a change touching k areas counts in each with
weight 1/k, so every change weighs 1 in total. Each change is credited to its initial assignment (intent to
treat): a later, stronger author is a metric of the initial cell (the ladder-raise rate), not a move to another
cell. Results are reported in two views, never pooled across tiers: by the final ``required_tier`` (read from the
stored verdict of the change's last round, and only when that verdict's sha256 equals the round line's
``verdict_sha256``; otherwise ``unknown``) and by the tier expected at dispatch (the most common final tier of the
*other* changes with the same task_class and area, so a change never predicts itself; ties go to the higher tier).

Every round line is kept in chain order: a re-run on the same patch-id is a round of its own. The first reviewed line
decides the CONFIRMED rate (a later PASS on the same patch does not erase it); rework counts the reviewed lines.

Metrics (each states its denominator)
-------------------------------------
* ``confirmed_rate``: changes whose first *reviewed* round had at least one CONFIRMED / changes with a reviewed round.
* ``rework``: mean of (reviewed rounds - 1) over changes with a reviewed round (normal-approximation interval).
  A line is reviewed when it carries ``reviewed: true``: a complete findings document was evaluated, a PASS or FAIL
  from real findings. A failed launch (timeout, unparseable output) writes ``reviewed: false`` and is neither the
  first round nor rework. A line without the field (older data) is unknown: a change whose first line is unknown is
  excluded from the CONFIRMED rate, and a change with any unknown line from rework (both counted).
* ``ladder_raise``: changes with a later round whose author is strictly stronger than the assigned one on the
  kit default ``model_order`` and ``effort_order`` / changes with a round. A later round that cannot be ordered
  and proves no raise makes the change ineligible (counted, never read as "no raise").
* ``abandonment``: changes with no ``merge`` line, assigned more than ``abandon_days`` ago / changes that are
  merged or past that age. Younger unmerged changes are still open and excluded (counted).
* ``escape_rate``: mature merged changes with an ``escape`` line / mature merged changes. Mature means the latest
  merge line is older than ``lag_days`` and every merge line has ``escape_detection: active``. The merge line's
  own ``created_at`` is the merge time. Known limit: that is the local clock of whoever ran ``vr routing link``
  (the moment it saw the merge, so normally late and therefore conservative), not the commit time, and the chain does
  not authenticate it: a skewed or hand-set clock moves a change in or out of maturity. ``escape_detection`` is
  ``active`` only when an escape writer is configured (see ``routing.escape_detection_active``); otherwise the
  status is unknown. Immature and detection-inactive merged changes are excluded and counted separately.
* ``cost_per_merge``: summed cost of the changes whose cost is known (at least one round, every round with a
  known cost) / merged changes among them. Abandoned changes are in the numerator. A change with an unknown or
  missing cost is never counted as 0; ``unknown_share`` is their share of the cell, and above 20% the value is
  marked ``cost_unreliable``.

Estimation
----------
Rates use a Beta-Binomial posterior (mean and a 90% credible interval from the 5% and 95% quantiles). The prior
is centred on the parent cell's posterior: parents drop ``area``, then ``task_class``, then ``model``/``effort``;
the root is the kit default Beta(1, 1) with no data. A child's prior takes the parent's mean with at most 5
pseudo-observations (never more than the parent's own evidence) and at least 1 on each side. Each parent is computed
leave-one-out, without the changes of the cell being estimated, so a cell's own data is never in its prior: a
cell alone in its tier gets the flat-prior interval. A metric with fewer than 20 eligible changes is labelled
``insufficient``.
Weighted counts are fractional; the Beta functions accept them.

Each cell also shows the split by ``attested_by`` (self, vr, mixed) and by ``exploration`` (true, false).
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import decisions, patchid, profiles, routing
from .decisions import StoreError

REPORT_SCHEMA = "verifyrig/routing-report@1"
PRIOR_STRENGTH = 5.0
MIN_N = 20
COST_UNRELIABLE_SHARE = 0.20
CREDIBLE = 0.90
TIER_RANK = {"light": 0, "standard": 1, "high": 2}
UNKNOWN = "unknown"
ROUND_DIGITS = 4

EXIT_OK = 0
EXIT_BROKEN = 2


# --------------------------------------------------------------------------- Beta functions (pure Python)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 500):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """The regularized incomplete beta function I_x(a, b), i.e. the Beta(a, b) CDF at x."""
    if a <= 0 or b <= 0:
        raise ValueError("a and b must be positive")
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def beta_quantile(a: float, b: float, p: float) -> float:
    """The p-quantile of Beta(a, b) by bisection on the CDF."""
    if not 0.0 <= p <= 1.0:
        raise ValueError("p must be in [0, 1]")
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if betainc(a, b, mid) < p:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-13:
            break
    return (lo + hi) / 2.0


def credible_interval(a: float, b: float, mass: float = CREDIBLE) -> Tuple[float, float]:
    tail = (1.0 - mass) / 2.0
    return beta_quantile(a, b, tail), beta_quantile(a, b, 1.0 - tail)


def beta_prob_greater(a1: float, b1: float, a2: float, b2: float, steps: int = 400) -> float:
    """Compute P(X > Y) for independent X ~ Beta(a1, b1), Y ~ Beta(a2, b2).

    Uses an open-interval midpoint rule on (0, 1) with log-gamma density evaluation so
    endpoints 0 and 1 are never evaluated even when a1 < 1 or b1 < 1. Deterministic, stdlib only.
    """
    if a1 <= 0 or b1 <= 0 or a2 <= 0 or b2 <= 0:
        raise ValueError("beta parameters must be positive")
    if steps < 20:
        raise ValueError("steps must be at least 20")
    log_norm = math.lgamma(a1 + b1) - math.lgamma(a1) - math.lgamma(b1)
    total = 0.0
    for i in range(steps):
        x = (i + 0.5) / steps
        log_pdf = log_norm + (a1 - 1.0) * math.log(x) + (b1 - 1.0) * math.log1p(-x)
        if log_pdf > -745.0:
            total += math.exp(log_pdf) * betainc(a2, b2, x)
    return min(1.0, max(0.0, total / steps))


# --------------------------------------------------------------------------- assembling changes


class Change:
    def __init__(self, assign: Dict[str, Any]) -> None:
        self.id: str = assign["change_id"]
        self.assigned_at: datetime = decisions.parse_ts(assign["created_at"]) or datetime.fromtimestamp(0, timezone.utc)
        self.role: str = assign["role"]
        self.model: str = assign["assigned"]["model"]
        self.effort: str = assign["assigned"]["effort"] if assign["assigned"]["effort"] is not None else UNKNOWN
        self.task_class: str = assign["task_class"]
        self.areas: List[str] = list(assign["area"])
        self.exploration: bool = bool(assign["exploration"])
        self.harness_sha256: Optional[str] = assign.get("harness_sha256")
        self.rounds: List[Dict[str, Any]] = []
        self.merges: List[Dict[str, Any]] = []
        self.escapes: List[Dict[str, Any]] = []
        self.final_tier: str = UNKNOWN
        self.expected_tier: str = UNKNOWN
        self.verifier_pair: Optional[Tuple[str, str]] = None


def _order_index(order: Optional[Sequence[str]], name: Any) -> Optional[int]:
    names = [profiles.norm(n) for n in order or []]
    try:
        return names.index(profiles.norm(name)) if name is not None else None
    except ValueError:
        return None


def raise_state(kit: Optional[profiles.Profile], change: Change) -> Optional[bool]:
    """True: a later round's author is strictly stronger than the assignment; False: none is; None: cannot tell."""
    if len(change.rounds) < 2:
        return False
    if kit is None:
        return None
    models = kit.model_order or []
    am_key = profiles.canonical_model(change.model, change.effort, models)
    am, ae = _order_index(models, am_key), _order_index(kit.effort_order, change.effort)
    unknown = False
    for rnd in change.rounds[1:]:
        author = rnd["author"]
        rm = author.get("model")
        re_eff = author.get("effort")
        rm_key = profiles.canonical_model(rm, re_eff, models) if isinstance(rm, str) else None
        m, e = _order_index(models, rm_key), _order_index(kit.effort_order, re_eff)
        if None in (am, ae, m, e):
            unknown = True
            continue
        assert am is not None and ae is not None and m is not None and e is not None
        if m >= am and e >= ae and (m > am or e > ae):
            return True
    return None if unknown else False


def load_effective_kit(root: Path, now: datetime) -> Optional[profiles.Profile]:
    """Load the effective kit profile for ``root`` at ``now``, or None if unavailable."""
    try:
        repo_profile = profiles.load(root)
        raw_kit = profiles.load_kit_default(repo_profile.harness) if repo_profile is not None else None
        if (
            raw_kit is not None
            and repo_profile is not None
            and not profiles.override_problems(repo_profile, raw_kit, repo_root=root, now=now)
        ):
            return profiles.effective_profile(
                repo_profile,
                raw_kit,
                approved=profiles.has_approved_override(repo_profile, raw_kit, root, now=now),
            )
        return raw_kit
    except profiles.ProfileError:
        return None


def _canonical_model_for_effort(
    kit: Optional[profiles.Profile],
    model: str,
    effort: Optional[str],
    extra_models: Sequence[str] = (),
) -> str:
    """Resolve ``model`` to its declared base slug only when ``effort`` is explicit and matches."""
    if kit is None or not effort or profiles.norm(effort) == UNKNOWN:
        return model
    known = list(kit.model_order or []) + list(extra_models)
    if not known:
        return model
    canon = profiles.canonical_model(model, effort, known)
    if canon is None:
        return model
    declared = {profiles.norm(m): m for m in known}
    return declared.get(canon, model)


def _verdict_meta(
    root: Path,
    change: Change,
    kit: Optional[profiles.Profile] = None,
) -> Tuple[str, Optional[Tuple[str, str]]]:
    if not change.rounds:
        return UNKNOWN, None
    rnd = change.rounds[-1]
    raw, doc = routing._stored_verdict(root, rnd["patch_id"])
    if raw is None or doc is None or hashlib.sha256(raw).hexdigest() != rnd["verdict_sha256"]:
        return UNKNOWN, None  # missing, or not the verdict this round line was written for
    tier = doc.get("required_tier")
    ver = doc.get("verifier") if isinstance(doc.get("verifier"), dict) else {}
    v_model = ver.get("model")
    v_effort = ver.get("effort")
    v_eff_str = v_effort.strip() if isinstance(v_effort, str) and v_effort.strip() else None
    if isinstance(v_model, str) and v_model.strip():
        extra = list((kit.verifier_strength or {}).keys()) if kit is not None else []
        canon_v_model = _canonical_model_for_effort(kit, v_model, v_eff_str, extra_models=extra)
        pair: Optional[Tuple[str, str]] = (profiles.norm(canon_v_model), profiles.norm(v_eff_str or UNKNOWN))
    else:
        pair = None
    return (tier if tier in TIER_RANK else UNKNOWN), pair


def _final_tier(root: Path, change: Change) -> str:
    return _verdict_meta(root, change)[0]


def _expected_tier(votes: Dict[Tuple[str, str], Dict[str, int]], ch: Change) -> str:
    """The most common final tier of the other changes with this task_class and area (ties: the higher tier).

    Leave-one-out: the change's own final tier is not among the votes, so a change never predicts itself.
    """
    best: Optional[str] = None
    for area in ch.areas:
        tally = dict(votes.get((ch.task_class, area), {}))
        if ch.final_tier != UNKNOWN:
            tally[ch.final_tier] = tally.get(ch.final_tier, 0) - 1
        tally = {t: c for t, c in tally.items() if c > 0}
        if tally:
            tier = max(tally, key=lambda t: (tally[t], TIER_RANK[t]))
            if best is None or TIER_RANK[tier] > TIER_RANK[best]:
                best = tier
    return best or UNKNOWN


def assemble(
    root: Path,
    store: routing.Store,
    now: datetime,
    window_days: int,
    kit: Optional[profiles.Profile] = None,
) -> Tuple[List[Change], Dict[str, int]]:
    assigns: Dict[str, Change] = {}
    outside = 0
    in_window = set()
    unassigned_rounds = 0
    rounds_after_merge = 0
    merged_cids = set()
    post_merge_patches = set()
    # Single pass in chain order so rounds/merges appended after a change's first merge are excluded
    # without altering the append-only telemetry chain.
    for rec in store.records:
        kind = rec["kind"]
        if kind == "assign":
            cid = rec["change_id"]
            if cid in assigns:
                continue
            ch = Change(rec)
            ch.model = _canonical_model_for_effort(kit, ch.model, ch.effort)
            assigns[cid] = ch
            if ch.assigned_at < now - timedelta(days=window_days):
                outside += 1
            else:
                in_window.add(ch.id)
        elif kind == "round":
            ch = assigns.get(rec["change_id"]) if rec["change_id"] else None
            if ch is None:
                unassigned_rounds += 1
            elif ch.id in merged_cids:
                rounds_after_merge += 1
                post_merge_patches.add((ch.id, rec["patch_id"]))
            else:
                ch.rounds.append(rec)
        elif kind == "merge":
            ch = assigns.get(rec["change_id"]) if rec.get("change_id") else None
            if ch is None:
                continue
            if (ch.id, rec["patch_id"]) in post_merge_patches or ch.id in merged_cids:
                continue
            ch.merges.append(rec)
            merged_cids.add(ch.id)
        elif kind == "escape":
            ch = assigns.get(rec["change_id"]) if rec.get("change_id") else None
            if ch is not None:
                ch.escapes.append(rec)
    changes = [ch for ch in assigns.values() if ch.id in in_window]
    votes: Dict[Tuple[str, str], Dict[str, int]] = {}
    for ch in changes:
        ch.final_tier, ch.verifier_pair = _verdict_meta(root, ch, kit=kit)
        if ch.final_tier != UNKNOWN:
            for area in ch.areas:
                tally = votes.setdefault((ch.task_class, area), {})
                tally[ch.final_tier] = tally.get(ch.final_tier, 0) + 1
    for ch in changes:
        ch.expected_tier = _expected_tier(votes, ch)
    return changes, {
        "outside_window": outside,
        "rounds_without_assignment": unassigned_rounds,
        "rounds_after_merge": rounds_after_merge,
    }


# --------------------------------------------------------------------------- per-change facts


class Facts:
    """The eligibility and outcome of one change for each metric (eligible, success), plus cost."""

    def __init__(self, ch: Change, kit: Optional[profiles.Profile], now: datetime, lag: int, abandon: int) -> None:
        self.change = ch
        # Only reviewed lines (a complete findings document was evaluated) are rounds for the CONFIRMED rate and
        # rework. A failed launch or an unparseable document is a line with reviewed false and is skipped. A line
        # without the field predates it: its status is unknown, so it never counts as reviewed, and a change whose
        # first line is such a line cannot say which line was its first reviewed one.
        first_reviewed: Optional[Dict[str, Any]] = None
        self.confirmed_unknown = False
        for line in ch.rounds:
            flag = line.get("reviewed")
            if flag is True:
                first_reviewed = line
                break
            if flag is None:
                self.confirmed_unknown = True
                break
        self.confirmed = (first_reviewed is not None, bool(first_reviewed and first_reviewed["confirmed"] > 0))
        reviewed_lines = sum(1 for line in ch.rounds if line.get("reviewed") is True)
        self.rework_unknown = any(line.get("reviewed") is None for line in ch.rounds)
        self.rework: Optional[float] = (
            float(reviewed_lines - 1) if reviewed_lines >= 1 and not self.rework_unknown else None
        )
        state = raise_state(kit, ch) if ch.rounds else False
        self.ladder = (ch.rounds != [] and state is not None, state is True)
        self.ladder_unknown = bool(ch.rounds) and state is None
        merged = bool(ch.merges)
        age = now - ch.assigned_at
        past = age > timedelta(days=abandon)
        self.abandon = (merged or past, not merged and past)
        self.open = not merged and not past
        mature = unknown_escape = False
        if merged:
            if any(m["escape_detection"] != "active" for m in ch.merges):
                unknown_escape = True
            else:
                latest = max((decisions.parse_ts(m["created_at"]) or now) for m in ch.merges)
                mature = now - latest > timedelta(days=lag)
        self.mature = mature
        self.immature = merged and not mature and not unknown_escape
        self.unknown_escape = unknown_escape
        self.escape = (mature, mature and bool(ch.escapes))
        self.merged = merged
        costs = [r["cost"] for r in ch.rounds]
        self.cost_known = bool(costs) and all(c["source"] != "unknown" for c in costs)
        self.cost = sum(c["usd"] for c in costs) if self.cost_known else 0.0
        sources = {r["attested_by"] for r in ch.rounds}
        self.attested = "none" if not sources else (next(iter(sources)) if len(sources) == 1 else "mixed")


# --------------------------------------------------------------------------- aggregation


def _prior_chain(key: Tuple[str, str, str, str, str]) -> List[Tuple[Any, ...]]:
    role, model, effort, task_class, area = key
    return [key, (role, model, effort, task_class), (role, model, effort), ()]


class Group:
    def __init__(self) -> None:
        self.w = 0.0
        self.changes = 0
        self.num: Dict[str, float] = {m: 0.0 for m in RATE_METRICS}
        self.den: Dict[str, float] = {m: 0.0 for m in RATE_METRICS}
        self.ladder_unknown = 0.0
        self.confirmed_unknown = 0.0
        self.rework_unknown = 0.0
        self.open = 0.0
        self.immature = 0.0
        self.unknown_escape = 0.0
        self.rw = self.rw2 = self.rw_n = 0.0
        self.cost_known_w = self.cost_total = self.cost_merged = self.merged_w = 0.0
        self.attested = {"self": 0.0, "vr": 0.0, "mixed": 0.0, "none": 0.0}
        self.exploration = {"true": 0.0, "false": 0.0}


RATE_METRICS = ("confirmed_rate", "ladder_raise", "abandonment", "escape_rate")


def _add(group: Group, f: Facts, w: float) -> None:
    group.w += w
    group.changes += 1
    for name, (eligible, success) in (
        ("confirmed_rate", f.confirmed), ("ladder_raise", f.ladder), ("abandonment", f.abandon), ("escape_rate", f.escape),
    ):
        if eligible:
            group.den[name] += w
            group.num[name] += w if success else 0.0
    if f.ladder_unknown:
        group.ladder_unknown += w
    if f.confirmed_unknown:
        group.confirmed_unknown += w
    if f.rework_unknown:
        group.rework_unknown += w
    group.open += w if f.open else 0.0
    group.immature += w if f.immature else 0.0
    group.unknown_escape += w if f.unknown_escape else 0.0
    if f.rework is not None:
        group.rw += w * f.rework
        group.rw2 += w * f.rework * f.rework
        group.rw_n += w
    if f.cost_known:
        group.cost_known_w += w
        group.cost_total += w * f.cost
        group.cost_merged += w if f.merged else 0.0
    group.merged_w += w if f.merged else 0.0
    group.attested[f.attested] += w
    group.exploration["true" if f.change.exploration else "false"] += w


def _r(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, ROUND_DIGITS)


class _Aggregates:
    """Groups for one view: tier -> level -> key -> Group, so that priors come from the same tier only."""

    def __init__(self) -> None:
        self.groups: Dict[Tuple[str, Tuple[Any, ...]], Group] = {}

    def group(self, tier: str, key: Tuple[Any, ...]) -> Group:
        return self.groups.setdefault((tier, key), Group())

    def posterior(
        self, tier: str, key: Tuple[Any, ...], metric: str, loo: Tuple[float, float], cell: Tuple[Any, ...]
    ) -> Tuple[float, float]:
        """The Beta(a, b) posterior of a node.

        The root is the kit default Beta(1, 1) and holds no data. A child's prior is its parent's posterior, with the
        pseudo-count total capped at ``PRIOR_STRENGTH`` and each side at least 1. Every ancestor of ``cell`` is
        computed leave-one-out: ``loo`` (the changes of the cell itself, weight 1 each) is taken out of its counts, so
        the cell's own data never enters its prior.
        """
        if key == ():
            return 1.0, 1.0
        parent = {5: key[:4], 4: key[:3], 3: ()}[len(key)]
        pa, pb = self.posterior(tier, parent, metric, loo, cell)
        strength, mean = min(PRIOR_STRENGTH, pa + pb), pa / (pa + pb)
        a0, b0 = max(1.0, strength * mean), max(1.0, strength * (1.0 - mean))
        group = self.groups.get((tier, key))
        s = group.num[metric] if group else 0.0
        n = group.den[metric] if group else 0.0
        if key != cell:
            s, n = max(s - loo[0], 0.0), max(n - loo[1], 0.0)
        return a0 + s, b0 + (n - s)


def _rate(agg: _Aggregates, tier: str, key: Tuple[Any, ...], metric: str, loo: Tuple[float, float], denominator: str) -> Dict[str, Any]:
    group = agg.groups[(tier, key)]
    a, b = agg.posterior(tier, key, metric, loo, key)
    mean = a / (a + b)
    lo, hi = credible_interval(a, b)
    n, k = group.den[metric], group.num[metric]
    return {
        "k": _r(k),
        "n": _r(n),
        "observed": _r(k / n) if n > 0 else None,
        "mean": _r(mean),
        "lo": _r(lo),
        "hi": _r(hi),
        "insufficient": n < MIN_N,
        "denominator": denominator,
    }


DENOMINATORS = {
    "confirmed_rate": "changes with at least one reviewed round (first reviewed round had a CONFIRMED finding)",
    "ladder_raise": "changes with at least one round and a comparable later round (a later author is stronger than assigned)",
    "abandonment": "changes merged or assigned more than abandon_days ago (no merge line)",
    "escape_rate": "mature merged changes (merged longer ago than lag_days, escape detection active; has an escape line)",
}


def _entry(agg: _Aggregates, tier: str, key: Tuple[str, str, str, str, str], members: Sequence["Facts"]) -> Dict[str, Any]:
    group = agg.groups[(tier, key)]
    role, model, effort, task_class, area = key
    entry: Dict[str, Any] = {
        "cell": {"role": role, "model": model, "effort": effort, "task_class": task_class, "area": area},
        "tier": tier,
        "n": _r(group.w),
        "changes": group.changes,
        "insufficient": group.w < MIN_N,
    }
    for metric in RATE_METRICS:
        loo = (
            sum(1.0 for f in members if _eligible(f, metric)[0] and _eligible(f, metric)[1]),
            sum(1.0 for f in members if _eligible(f, metric)[0]),
        )
        entry[metric] = _rate(agg, tier, key, metric, loo, DENOMINATORS[metric])
    entry["confirmed_rate"]["excluded_unknown_review"] = _r(group.confirmed_unknown)
    entry["ladder_raise"]["excluded_incomparable"] = _r(group.ladder_unknown)
    entry["abandonment"]["excluded_open"] = _r(group.open)
    entry["escape_rate"]["excluded_immature"] = _r(group.immature)
    entry["escape_rate"]["excluded_unknown"] = _r(group.unknown_escape)
    n = group.rw_n
    mean = group.rw / n if n > 0 else None
    interval: Tuple[Optional[float], Optional[float]] = (None, None)
    if n > 1 and mean is not None:
        var = max(group.rw2 / n - mean * mean, 0.0)
        half = 1.6448536269514722 * math.sqrt(var / n)
        interval = (max(mean - half, 0.0), mean + half)
    entry["rework"] = {
        "n": _r(n),
        "mean": _r(mean),
        "lo": _r(interval[0]),
        "hi": _r(interval[1]),
        "interval": "normal approximation of the mean",
        "excluded_unknown_review": _r(group.rework_unknown),
        "insufficient": n < MIN_N,
        "denominator": "changes with at least one reviewed round and no line of unknown status (reviewed rounds - 1)",
    }
    unknown = group.w - group.cost_known_w
    share = unknown / group.w if group.w > 0 else 0.0
    entry["cost_per_merge"] = {
        "usd": _r(group.cost_total / group.cost_merged) if group.cost_merged > 0 else None,
        "usd_known_total": _r(group.cost_total),
        "merged": _r(group.cost_merged),
        "n_cost_known": _r(group.cost_known_w),
        "unknown_share": _r(share),
        "cost_unreliable": share > COST_UNRELIABLE_SHARE,
        "insufficient": group.cost_merged < MIN_N,
        "denominator": "merged changes among those with a fully known cost; the numerator holds all of their rounds, "
        "abandoned changes included; a change with an unknown cost is excluded, never counted as 0",
    }
    entry["split"] = {
        "attested_by": {k: _r(v) for k, v in sorted(group.attested.items())},
        "exploration": {k: _r(v) for k, v in sorted(group.exploration.items())},
    }
    return entry


def _eligible(f: "Facts", metric: str) -> Tuple[bool, bool]:
    return {
        "confirmed_rate": f.confirmed, "ladder_raise": f.ladder, "abandonment": f.abandon, "escape_rate": f.escape,
    }[metric]


def assess_confounding(changes: Sequence[Change]) -> Dict[str, Any]:
    """Fail-closed check for overlapping model/effort and harness/prompt changes in a report window.

    Mixing legacy ``assign`` lines missing ``harness_sha256`` with newer lines (or across model/effort
    comparisons) never passes as ``stable``: unknown harness state is treated as ``NO_ENTRY``.
    """
    known_revs = sorted({ch.harness_sha256 for ch in changes if ch.harness_sha256 is not None})
    missing_count = sum(1 for ch in changes if ch.harness_sha256 is None)
    roles = {ch.role for ch in changes}
    model_effort_changed = any(
        len({(ch.model, ch.effort) for ch in changes if ch.role == role}) > 1 for role in roles
    )
    if not changes:
        harness_state = "none"
    elif len(known_revs) > 1:
        harness_state = "changed"
    elif missing_count > 0 and known_revs:
        harness_state = "unknown_mixed"
    elif missing_count > 0:
        harness_state = "unknown"
    else:
        harness_state = "stable"

    if not changes:
        confounded = False
        proposal_action = "NO_ENTRY"
        reason = "no changes in window"
    elif model_effort_changed and harness_state != "stable":
        confounded = True
        proposal_action = "NO_ENTRY"
        reason = (
            f"model/effort changes overlap with harness state {harness_state!r} "
            "(fail-closed: KEEP_BASE / exclude from routing proposals)"
        )
    elif harness_state in ("changed", "unknown_mixed"):
        confounded = True
        proposal_action = "NO_ENTRY"
        reason = (
            f"harness state {harness_state!r} in window (multiple harness digests or mixed legacy logs; "
            "fail-closed: cannot verify unchanged harness)"
        )
    elif harness_state == "unknown":
        confounded = False
        proposal_action = "NO_ENTRY"
        reason = "harness_sha256 absent on legacy telemetry lines (fail-closed: cannot certify harness stability)"
    else:
        confounded = False
        proposal_action = "eligible"
        reason = "single verified harness_sha256 across window"

    return {
        "confounded": confounded,
        "harness_state": harness_state,
        "model_effort_changed": model_effort_changed,
        "harness_revisions": known_revs,
        "missing_harness_digest": missing_count,
        "proposal_action": proposal_action,
        "reason": reason,
    }


def build_view_with_posteriors(
    facts: Sequence[Facts], tier_of: Any
) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, Tuple[str, str, str, str, str]], Dict[str, Any]]]:
    agg = _Aggregates()
    members: Dict[Tuple[str, Tuple[str, str, str, str, str]], List[Facts]] = {}
    for f in facts:
        ch = f.change
        tier = tier_of(ch)
        w = 1.0 / len(ch.areas)
        weights: Dict[Tuple[Any, ...], float] = {}
        for area in ch.areas:
            key = (ch.role, ch.model, ch.effort, ch.task_class, area)
            for node in _prior_chain(key):
                weights[node] = weights.get(node, 0.0) + w  # shared ancestors add up to the change's whole weight
            members.setdefault((tier, key), []).append(f)
        for node, weight in weights.items():
            _add(agg.group(tier, node), f, weight)
    entries: List[Dict[str, Any]] = []
    posteriors: Dict[Tuple[str, Tuple[str, str, str, str, str]], Dict[str, Any]] = {}
    for tier, key in sorted(members, key=lambda c: (c[0], c[1])):
        cell_members = members[(tier, key)]
        entry = _entry(agg, tier, key, cell_members)
        entries.append(entry)
        detail: Dict[str, Any] = {
            "verifier_pairs": sorted(
                {f.change.verifier_pair for f in cell_members if f.change.verifier_pair is not None}
            )
        }
        for metric in ("confirmed_rate", "escape_rate"):
            loo = (
                sum(1.0 for f in cell_members if _eligible(f, metric)[0] and _eligible(f, metric)[1]),
                sum(1.0 for f in cell_members if _eligible(f, metric)[0]),
            )
            c_a, c_b = agg.posterior(tier, key, metric, loo, key)
            p_a, p_b = agg.posterior(tier, key[:4], metric, loo, key)
            detail[metric] = {
                "cell_ab": [round(c_a, 6), round(c_b, 6)],
                "parent_ab": [round(p_a, 6), round(p_b, 6)],
                "prob_worse": round(beta_prob_greater(c_a, c_b, p_a, p_b), ROUND_DIGITS),
            }
        posteriors[(tier, key)] = detail
    return entries, posteriors


def build_view(facts: Sequence[Facts], tier_of: Any) -> List[Dict[str, Any]]:
    return build_view_with_posteriors(facts, tier_of)[0]


# --------------------------------------------------------------------------- the report


def build_report(
    root: Path,
    now: datetime,
    window_days: int = 90,
    lag_days: int = 30,
    abandon_days: int = 14,
) -> Dict[str, Any]:
    """The report document. Raises ``StoreError`` for a broken chain or an invalid line, ``RoutingError`` if unreadable."""
    store = routing.load_store(root)
    kit = load_effective_kit(root, now)
    changes, excluded = assemble(root, store, now, window_days, kit=kit)
    facts = [Facts(ch, kit, now, lag_days, abandon_days) for ch in changes]
    final_view = build_view(facts, lambda ch: ch.final_tier)
    expected_view = build_view(facts, lambda ch: ch.expected_tier)
    return {
        "schema": REPORT_SCHEMA,
        "generated_at": decisions.fmt_ts(now),
        "parameters": {"window_days": window_days, "lag_days": lag_days, "abandon_days": abandon_days},
        "store": {"exists": store.exists, "lines": len(store.records), "head": store.head},
        "changes": len(changes),
        "excluded": dict(excluded, **{
            "open": sum(1 for f in facts if f.open),
            "immature": sum(1 for f in facts if f.immature),
            "escape_unknown": sum(1 for f in facts if f.unknown_escape),
        }),
        "confounding": assess_confounding(changes),
        "views": {"final_tier": final_view, "expected_tier": expected_view},
    }


def _fmt(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.2f}"


def _interval(m: Dict[str, Any]) -> str:
    flags = " insufficient" if m.get("insufficient") else ""
    return f"{_fmt(m.get('mean'))} [{_fmt(m.get('lo'))}, {_fmt(m.get('hi'))}] n={m['n']}{flags}"


def render_text(report: Dict[str, Any]) -> str:
    p = report["parameters"]
    lines = [
        f"routing report ({report['generated_at']}; window {p['window_days']}d, escape lag {p['lag_days']}d, "
        f"abandon {p['abandon_days']}d): {report['changes']} change(s) in the window, "
        f"{report['store']['lines']} telemetry line(s)",
        "excluded: " + ", ".join(f"{k} {v}" for k, v in sorted(report["excluded"].items())),
        (
            f"confounding: confounded={str(report['confounding']['confounded']).lower()} "
            f"harness={report['confounding']['harness_state']} "
            f"proposal_action={report['confounding']['proposal_action']} "
            f"({report['confounding']['reason']})"
        ),
        "posterior means with 90% credible intervals (Beta-Binomial, prior = parent cell, strength 5); "
        "insufficient = fewer than 20 eligible changes",
    ]
    for view, title in (("final_tier", "by final required_tier"), ("expected_tier", "by tier expected at dispatch")):
        entries = report["views"][view]
        lines.append("")
        lines.append(f"== {title} ==")
        if not entries:
            lines.append("(no changes)")
        for e in entries:
            c = e["cell"]
            lines.append(
                f"- {c['role']} {c['model']}/{c['effort']} {c['task_class']} area={c['area']} tier={e['tier']}: "
                f"n={e['n']} changes={e['changes']}{' insufficient' if e['insufficient'] else ''}"
            )
            lines.append(
                f"    confirmed_rate {_interval(e['confirmed_rate'])}  (first reviewed round with a CONFIRMED / changes with a "
                f"reviewed round; unknown review excluded {e['confirmed_rate']['excluded_unknown_review']})"
            )
            lines.append(
                f"    rework {_fmt(e['rework']['mean'])} [{_fmt(e['rework']['lo'])}, {_fmt(e['rework']['hi'])}] n={e['rework']['n']}"
                f"{' insufficient' if e['rework']['insufficient'] else ''}  (mean rounds - 1)"
            )
            lines.append(
                f"    ladder_raise {_interval(e['ladder_raise'])}  (incomparable excluded {e['ladder_raise']['excluded_incomparable']})"
            )
            lines.append(
                f"    abandonment {_interval(e['abandonment'])}  (open excluded {e['abandonment']['excluded_open']})"
            )
            esc = e["escape_rate"]
            lines.append(
                f"    escape_rate {_interval(esc)}  (mature merged only; excluded immature {esc['excluded_immature']}, "
                f"unknown {esc['excluded_unknown']})"
            )
            cost = e["cost_per_merge"]
            value = "-" if cost["usd"] is None else f"${cost['usd']:.2f}"
            flag = " cost-unreliable" if cost["cost_unreliable"] else ""
            lines.append(
                f"    cost_per_merge {value} (merged {cost['merged']}, known cost n={cost['n_cost_known']}, "
                f"unknown share {_fmt(cost['unknown_share'])}){flag}"
            )
            s = e["split"]
            lines.append(
                "    split: attested_by " + " ".join(f"{k}={v}" for k, v in s["attested_by"].items())
                + "; exploration " + " ".join(f"{k}={v}" for k, v in s["exploration"].items())
            )
    return "\n".join(lines) + "\n"


def run(cwd: Path, args: Any) -> int:
    """`vr routing report`: exit 0 (also when empty), 2 for a broken chain, an invalid line or an unreadable store."""
    root = patchid.repo_toplevel(cwd)
    for name in ("window_days", "lag_days", "abandon_days"):
        value = getattr(args, name)
        if value < (0 if name == "lag_days" else 1):
            raise routing.RoutingError(f"--{name.replace('_', '-')} must be {'at least 0' if name == 'lag_days' else 'at least 1'}")
    try:
        report = build_report(root, decisions.utc_now(), args.window_days, args.lag_days, args.abandon_days)
    except StoreError as exc:
        sys.stderr.write(f"vr routing report: INCONCLUSIVE: {routing.STORE_RELPATH.as_posix()} {exc} (no report is printed)\n")
        return EXIT_BROKEN
    except routing.RoutingError as exc:
        sys.stderr.write(f"vr routing report: INCONCLUSIVE: {exc}\n")
        return EXIT_BROKEN
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        sys.stdout.write(render_text(report))
    return EXIT_OK
