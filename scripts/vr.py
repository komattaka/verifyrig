#!/usr/bin/env python3
"""verifyrig core CLI (stdlib only, Python 3.12+).

Usage: python3 .verifyrig/scripts/vr.py <command> ...   (Windows: py -3 ...)

Exit codes: 0 PASS, 1 FAIL, 2 INCONCLUSIVE, 3 configuration error.
Every non-zero exit blocks. Usage errors and unknown commands exit 3.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Mapping, Optional, Sequence

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from verifyrig import patchid  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        sys.exit(patchid.EXIT_CONFIG)


def _add_scope(parser: argparse.ArgumentParser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--base", default=None, help="base ref (range scope; default resolution in design §3.2)")
    scope.add_argument("--staged", action="store_true", help="index vs HEAD (empty tree on an unborn branch)")
    scope.add_argument("--range", dest="range_scope", action="store_true",
                       help="range scope with the default base resolution, even when enforce_at is commit")


def _add_author(parser: argparse.ArgumentParser, required: bool) -> None:
    parser.add_argument("--author-tool", required=required)
    parser.add_argument("--author-model", required=required)
    parser.add_argument("--author-tier", required=required, choices=("light", "standard", "high"))
    parser.add_argument("--author-family", default="unknown", help="author model family (for cross_family)")
    parser.add_argument("--author-effort", default=None,
                        help="effort the author ran at (low, medium, high, xhigh, max); needed at the high tier (R4)")


def _add_cost(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cost-usd", type=float, default=None, help="this round's cost in USD (routing telemetry); absent = unknown")
    parser.add_argument("--cost-source", default=None, choices=("reported", "estimated"),
                        help="where --cost-usd comes from (the harness reported it, or you estimated it)")


def _author(args: argparse.Namespace) -> dict:
    author = {
        "tool": args.author_tool,
        "model": args.author_model,
        "model_family": args.author_family,
        "tier": args.author_tier,
    }
    if args.author_effort is not None:
        if not args.author_effort.strip():
            _build_parser().error("--author-effort must not be empty")
        author["effort"] = args.author_effort.strip()
    return author


def _cost(args: argparse.Namespace) -> Optional[dict]:
    from verifyrig import routing

    try:
        return routing.cost_from_args(args.cost_usd, args.cost_source)
    except routing.RoutingError as exc:
        _build_parser().error(str(exc))
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="vr", description="verifyrig core: bind verdicts to the exact code state")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    sub.required = True

    p_id = sub.add_parser("patch-id", help="print patch-id, base, head, scope")
    _add_scope(p_id)
    p_id.add_argument("--json", action="store_true", help="print JSON")

    p_diff = sub.add_parser("diff", help="print the pinned diff the patch-id is computed from")
    _add_scope(p_diff)
    p_diff.add_argument("--name-only", action="store_true",
                        help="print one sorted diff path per line (exact coverage.paths_reviewed set)")

    p_gate = sub.add_parser("gate", help="Layer 1 gate: --fast (staged or --working-tree) or --full (clean tree, writes layer1.json)")
    tier = p_gate.add_mutually_exclusive_group(required=True)
    tier.add_argument("--fast", dest="tier", action="store_const", const="fast")
    tier.add_argument("--full", dest="tier", action="store_const", const="full")
    g_scope = p_gate.add_mutually_exclusive_group()
    g_scope.add_argument("--base", default=None, help="base ref (range scope; default resolution in design §3.2)")
    g_scope.add_argument("--staged", action="store_true", help="index vs HEAD (empty tree on an unborn branch)")
    g_scope.add_argument("--range", dest="range_scope", action="store_true",
                         help="range scope with the default base resolution, even when enforce_at is commit")
    g_scope.add_argument("--working-tree", dest="working_tree", action="store_true",
                         help="--fast only: scan staged, unstaged, and untracked files directly")

    p_review = sub.add_parser("review", help="--prepare: write the brief; --runner: launch the headless verifier (attested_by vr)")
    mode = p_review.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true", help="write .verifyrig/run/<patch-id>/brief.md")
    mode.add_argument("--runner", action="store_true", help="run gates.json verdict.runner in a disposable worktree (or clone), then record")
    tm_group = p_review.add_mutually_exclusive_group()
    tm_group.add_argument(
        "--threat-model",
        default=None,
        metavar="FILE",
        help="bind a threat model (default: .verifyrig/threat-model.md when present; sha256 in the verdict)",
    )
    tm_group.add_argument(
        "--no-threat-model",
        action="store_true",
        help="do not bind the default .verifyrig/threat-model.md",
    )
    p_review.add_argument(
        "--focus",
        action="append",
        default=[],
        metavar="GLOB",
        help="spot audit only matching diff paths (repeatable; never writes a formal verdict)",
    )
    p_review.add_argument(
        "--spot",
        action="store_true",
        help="spot audit without requiring layer1.json or writing a formal verdict (all non-exempt diff paths unless --focus is set)",
    )
    p_review.add_argument(
        "--lens",
        action="append",
        default=[],
        metavar="NAME|FILE",
        help="append a review lens checklist (built-in, .verifyrig/review-lenses/<name>.md, or file path; repeatable)",
    )
    p_review.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="exclude matching paths from --spot/--focus review (repeatable)",
    )
    p_review.add_argument("--tier", default=None, choices=("light", "standard", "high"), help="--runner: verifier tier (default: required)")
    _add_author(p_review, required=False)
    _add_cost(p_review)
    _add_scope(p_review)

    p_status = sub.add_parser("status", help="verdict state of the current patch-id (always exit 0; a reminder, not a gate)")
    p_status.add_argument("--short", action="store_true", help="one line")
    p_status.add_argument("--json", action="store_true", help="print JSON")
    _add_scope(p_status)

    p_verdict = sub.add_parser("verdict", help="record: compute the verdict from findings; check: is there a valid PASS?")
    vsub = p_verdict.add_subparsers(dest="verdict_command", metavar="<record|check>", parser_class=_Parser)
    vsub.required = True
    p_rec = vsub.add_parser("record", help="validate findings (or --kit-upgrade), compute and write the verdict")
    p_rec.add_argument("--from", dest="source", default=None, metavar="FILE|-", help="findings JSON (- = stdin)")
    p_rec.add_argument(
        "--kit-upgrade",
        action="store_true",
        help="record a deterministic PASS for a pure D16-approved verified upstream kit upgrade",
    )
    _add_author(p_rec, required=False)
    _add_cost(p_rec)
    p_rec.add_argument("--verifier-effort", default=None,
                       help="effort the verifier ran at (low, medium, high, xhigh, max); without it the verdict is INCONCLUSIVE")
    _add_scope(p_rec)
    p_chk = vsub.add_parser("check", help="exit 0 only when a valid PASS exists for the current patch-id")
    chk_scope = p_chk.add_mutually_exclusive_group()
    chk_scope.add_argument("--base", default=None)
    chk_scope.add_argument("--staged", action="store_true")
    chk_scope.add_argument("--range", dest="range_scope", action="store_true")
    p_chk.add_argument("--ref", default=None, metavar="SHA", help="check this commit instead of HEAD (range scope)")

    p_hooks = sub.add_parser("hooks", help="opt-in git hooks: install|uninstall|status")
    hsub = p_hooks.add_subparsers(dest="hooks_command", metavar="<install|uninstall|status>", parser_class=_Parser)
    hsub.required = True
    for name in ("install", "uninstall"):
        p_h = hsub.add_parser(name, help=f"{name} the pre-commit, pre-push, and/or optional post-commit shims")
        p_h.add_argument("--pre-commit", action="store_true")
        p_h.add_argument("--pre-push", action="store_true")
        p_h.add_argument("--post-commit", action="store_true")
        p_h.add_argument("--all", dest="all_hooks", action="store_true")
        if name == "install":
            p_h.add_argument("--chain", action="store_true", help="keep an existing hook as <name>.local, run first")
    hsub.add_parser("status", help="show installed shims, interpreter, and chained hooks")

    p_hook = sub.add_parser("hook", help="called by the git hook shims")
    p_hook.add_argument("name", choices=("pre-commit", "pre-push", "post-commit"))
    p_hook.add_argument("hook_args", nargs=argparse.REMAINDER)

    p_ci = sub.add_parser("ci", help="CI: vr gate --full, optional --kit-manifest, plus vr verdict check when storage is committed")
    p_ci.add_argument("--base", default=None, help="base ref (default resolution in design §3.2)")
    p_ci.add_argument("--kit-manifest", default=None, metavar="FILE", help="verify installed .verifyrig/ against an external release manifest JSON")

    p_kit = sub.add_parser("kit", help="official kit manifest integrity: verify|manifest (design v0.9)")
    ksub = p_kit.add_subparsers(dest="kit_command", metavar="<verify|manifest>", parser_class=_Parser)
    ksub.required = True
    p_kv = ksub.add_parser("verify", help="verify installed .verifyrig/ files against the embedded or --manifest digest table")
    p_kv.add_argument("--manifest", default=None, metavar="FILE", help="external release manifest JSON (verifies kit_manifest.py itself)")
    p_kv.add_argument("--json", action="store_true")
    p_km = ksub.add_parser("manifest", help="print or export the kit manifest JSON (including kit_manifest.py)")
    p_km.add_argument("--json", action="store_true")
    p_km.add_argument("--out", default=None, metavar="FILE", help="write manifest JSON to FILE")

    p_ver = sub.add_parser("version", help="print the installed verifyrig version and manifest digests")
    p_ver.add_argument("--json", action="store_true")

    p_pos = sub.add_parser("posture", help="repository posture selection and drift review: check|review (design v0.10)")
    psub = p_pos.add_subparsers(dest="posture_command", metavar="<check|review>", parser_class=_Parser)
    psub.required = True
    p_pc = psub.add_parser("check", help="check repository drift against gates.json posture baseline")
    p_pc.add_argument("--json", action="store_true")
    p_pr = psub.add_parser("review", help="record a posture review and refresh baseline (optionally switching preset)")
    p_pr.add_argument("--preset", choices=("minimal", "balanced", "strict"), default=None)
    p_pr.add_argument("--json", action="store_true")

    p_rt = sub.add_parser("routing", help="measured-routing telemetry: assign|link|escape|check|report|propose (design v0.7)")
    rsub = p_rt.add_subparsers(dest="routing_command", metavar="<assign|link|escape|check|report|propose>", parser_class=_Parser)
    rsub.required = True
    p_asg = rsub.add_parser("assign", help="at dispatch: print and record the assignment (change id, model, effort)")
    p_asg.add_argument("--brief", default=None, metavar="FILE", help="brief file (or '-' for stdin)")
    p_asg.add_argument("--goal", default=None, metavar="TEXT", help="one-line goal text (hashed only; alternative to --brief)")
    p_asg.add_argument("--area", action="append", default=[], metavar="PATH", help="explicit scope area path (repeatable)")
    p_asg.add_argument("--role", required=True, choices=("execution", "reasoning", "researcher"))
    p_asg.add_argument("--task-class", default=None, help="bugfix|feature|refactor|test|docs|infra (default: the brief's task_class field, else unknown)")
    p_asg.add_argument("--base", default=None, help="base ref (default resolution as for vr patch-id)")
    p_asg.add_argument("--json", action="store_true")
    p_lnk = rsub.add_parser("link", help="record a merge line for each PASS whose content reached the base branch (idempotent)")
    p_lnk.add_argument("--base", default=None, help="base branch ref (default resolution as for vr patch-id)")
    p_esc = rsub.add_parser("escape", help="record that a defect escaped a change")
    p_esc.add_argument("--change-id", required=True)
    p_esc.add_argument("--source", required=True, choices=("promote-feedback", "revert", "audit"))
    p_esc.add_argument("--ref", required=True, help="a PR number, commit sha or audit id")
    rsub.add_parser("check", help="verify the chain, the schema and each verdict_sha256 (0 ok, 1 problems, 2 broken)")
    p_rep = rsub.add_parser("report", help="read-only metrics per cell with credible intervals (0 report, 2 broken or unreadable data)")
    p_rep.add_argument("--json", action="store_true")
    p_rep.add_argument("--window-days", type=int, default=90, help="only changes assigned in the last N days (default 90)")
    p_rep.add_argument("--lag-days", type=int, default=30, help="a merge is mature for the escape rate after N days (default 30)")
    p_rep.add_argument("--abandon-days", type=int, default=14, help="no merge within N days is abandonment (default 14)")
    p_prop = rsub.add_parser("propose", help="read-only raise-only author-role proposals (0 none, 1 proposals, 2 broken)")
    p_prop.add_argument("--json", action="store_true")
    p_prop.add_argument("--out", default=None, metavar="FILE", help="optional path to write the proposal output (default: stdout only)")
    p_prop.add_argument("--window-days", type=int, default=90, help="only changes assigned in the last N days (default 90)")
    p_prop.add_argument("--lag-days", type=int, default=30, help="a merge is mature for the escape rate after N days (default 30)")
    p_prop.add_argument("--abandon-days", type=int, default=14, help="no merge within N days is abandonment (default 14)")

    p_dec = sub.add_parser("decision", help="human decisions as data: add|draft|review-pending|approve|list|show|active|check")
    dsub = p_dec.add_subparsers(
        dest="decision_command",
        metavar="<add|draft|review-pending|approve|list|show|active|check>",
        parser_class=_Parser,
    )
    dsub.required = True
    for cmd_name, cmd_help in (
        ("add", "record a decision; a human at a terminal types the shown id (agents draft with --from)"),
        ("draft", "queue an unapproved draft in .verifyrig/run/decisions.pending.jsonl (non-TTY allowed)"),
    ):
        p_d = dsub.add_parser(cmd_name, help=cmd_help)
        p_d.add_argument("--from", dest="source_file", default=None, metavar="FILE",
                         help="agent-drafted JSON: statement, scope, [check], source {kind, ref, utterance}, [supersedes], [expires_at]")
        p_d.add_argument("--statement", default=None)
        p_d.add_argument("--scope", action="append", default=[], metavar="GLOB", help="path glob (repeatable)")
        p_d.add_argument("--supersedes", action="append", default=[], metavar="ID")
        p_d.add_argument("--expires-at", dest="expires_at", default=None, metavar="UTC", help="YYYY-MM-DDTHH:MM:SSZ")
        p_d.add_argument("--source-kind", dest="source_kind", default=None, choices=("human-chat", "human-cli", "doc"))
        p_d.add_argument("--source-ref", dest="source_ref", default=None, metavar="REF")
        p_d.add_argument("--utterance", default=None, help="the human's quoted words (only their sha256 is stored)")
        p_d.add_argument("--check", nargs=argparse.REMAINDER, default=[], metavar="ARGV",
                         help="a gates.json-style command that gates the decision (argv, must be last)")
    p_drp = dsub.add_parser("review-pending", help="review queued decision drafts interactively (or --list/--json)")
    p_drp.add_argument("--list", action="store_true", help="list pending drafts without prompting")
    p_drp.add_argument("--json", action="store_true", help="print pending drafts as JSON")
    p_dap = dsub.add_parser("approve", help="batch-approve pending drafts with one confirmation code (human TTY only)")
    p_dap.add_argument("ids", nargs="*", metavar="DRAFT_ID", help="draft ids or prefixes (default: all pending)")
    p_dlist = dsub.add_parser("list", help="every record with its status (active, expired, superseded)")
    p_dlist.add_argument("--json", action="store_true")
    p_dshow = dsub.add_parser("show", help="print one record by id")
    p_dshow.add_argument("id")
    p_dshow.add_argument("--json", action="store_true")
    p_dactive = dsub.add_parser("active", help="the generated view of non-expired, non-superseded decisions")
    p_dactive.add_argument("--json", action="store_true")
    dsub.add_parser("check", help="verify the store is append-only-consistent (exit 2 INCONCLUSIVE with the line)")

    p_rc = sub.add_parser("revert-check", help="new tests must fail on the base code (substitute for mutation testing, not mutation testing)")
    p_rc.add_argument("--base", default=None, help="base ref (default resolution in design §3.2)")
    p_rc.add_argument("--tests", action="append", default=[], metavar="PATH", help="changed test file (repeatable; default: detected by name)")
    p_rc.add_argument("--timeout", type=int, default=900, help="seconds before the test command is killed (INCONCLUSIVE)")
    p_rc.add_argument("--test-cmd", dest="test_cmd", nargs=argparse.REMAINDER, required=True, metavar="ARGV",
                      help="the test command (argv, must be last), run on the base code with head's test files")
    return parser


def _fail(exc: patchid.PatchIdError, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"status": exc.status, "error": exc.message, "hint": exc.hint}, indent=2, allow_nan=False))
    sys.stderr.write(f"vr: {exc.status}: {exc.message}\n")
    if exc.hint:
        sys.stderr.write(f"vr: hint: {exc.hint}\n")
    return exc.exit_code


SCOPED_COMMANDS = ("patch-id", "diff", "gate", "review", "verdict")  # status resolves its own (never fails)


def _default_scope(args: argparse.Namespace) -> None:
    """No scope given: gates.json decides (``enforce_at: commit`` -> --staged). Fails closed."""
    if args.command not in SCOPED_COMMANDS or not hasattr(args, "staged"):
        return
    if getattr(args, "ref", None) or (args.command == "gate" and args.tier == "fast"):
        return  # --ref is a range check; the fast gate always reads the index
    staged = patchid.default_staged(Path.cwd(), args.staged, args.base, getattr(args, "range_scope", False))
    if staged and not args.staged:
        args.staged = True
        if args.command not in ("diff", "patch-id"):
            sys.stderr.write(
                f"vr {args.command}: scope staged (gates.json verdict.enforce_at is commit; "
                "--range or --base <ref> for a range)\n"
            )


MIN_PYTHON = (3, 12)
_PYTHON_NAMES = ("python3.15", "python3.14", "python3.13", "python3.12", "python3", "python")
_DEFAULT_PYTHON_DIRS = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
    Path.home() / ".local" / "bin",
    Path.home() / ".pyenv" / "shims",
)


def _is_python312_executable(path: str) -> bool:
    if not path:
        return False
    if tuple(sys.version_info[:2]) < MIN_PYTHON and os.path.abspath(path) == os.path.abspath(sys.executable):
        return False
    try:
        proc = subprocess.run(
            [path, "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_python312(
    env: Optional[Mapping[str, str]] = None,
    search_dirs: Optional[Sequence[Path]] = None,
) -> Optional[str]:
    """Locate a Python 3.12+ interpreter via VERIFYRIG_PYTHON, PATH, or standard install dirs."""
    env_map = os.environ if env is None else env
    candidates: List[str] = []
    explicit = env_map.get("VERIFYRIG_PYTHON")
    if explicit:
        candidates.append(explicit)
    path_env = env_map.get("PATH")
    if path_env:
        for name in _PYTHON_NAMES:
            hit = shutil.which(name, path=path_env)
            if hit:
                candidates.append(hit)
    dirs = search_dirs if search_dirs is not None else (_DEFAULT_PYTHON_DIRS if os.name != "nt" else ())
    for d in dirs:
        if not d.is_dir():
            continue
        for name in _PYTHON_NAMES:
            hit = shutil.which(name, path=str(d))
            if hit:
                candidates.append(hit)
    seen = set()
    for cand in candidates:
        norm = os.path.abspath(cand)
        if norm in seen:
            continue
        seen.add(norm)
        if _is_python312_executable(cand):
            return cand
    return None


def _maybe_reexec_python312() -> Optional[int]:
    """Re-exec under Python 3.12+ when invoked by an older system python3 (e.g. macOS /usr/bin/python3)."""
    if tuple(sys.version_info[:2]) >= MIN_PYTHON or os.environ.get("_VERIFYRIG_REEXEC") == "1":
        return None
    cand = _find_python312()
    if not cand:
        return None
    child_env = dict(os.environ)
    child_env["_VERIFYRIG_REEXEC"] = "1"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    argv = [cand, str(Path(__file__).resolve()), *sys.argv[1:]]
    if os.name == "nt":
        return subprocess.call(argv, env=child_env)
    os.execve(cand, argv, child_env)
    return None


def _check_python_version(version_info: Optional[tuple] = None) -> Optional[int]:
    ver = sys.version_info if version_info is None else version_info
    if tuple(ver[:2]) < MIN_PYTHON:
        sys.stderr.write(
            f"vr: config error: Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required "
            f"(running {ver[0]}.{ver[1]})\n"
        )
        return patchid.EXIT_CONFIG
    return None


def _ensure_utf8_stdio() -> None:
    """Force UTF-8 stdout/stderr even when Windows locale encoding defaults to cp1252/cp932."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    if argv is None:
        reexec_rc = _maybe_reexec_python312()
        if reexec_rc is not None:
            return reexec_rc
    _ensure_utf8_stdio()
    ver_rc = _check_python_version()
    if ver_rc is not None:
        return ver_rc
    args = _build_parser().parse_args(argv)
    try:
        _default_scope(args)
    except patchid.PatchIdError as exc:
        return _fail(exc, bool(getattr(args, "json", False)))
    if args.command == "gate":
        from verifyrig import gates

        return gates.run_gate(
            Path.cwd(),
            args.tier,
            staged=args.staged,
            base=args.base,
            working_tree=bool(getattr(args, "working_tree", False)),
        )
    if args.command == "review":
        if args.runner:
            if not (args.author_tool and args.author_model and args.author_tier):
                _build_parser().error("--runner needs --author-tool, --author-model and --author-tier")
            from verifyrig import runner

            return runner.run(Path.cwd(), _author(args), staged=args.staged, base=args.base, tier=args.tier,
                              threat_model=args.threat_model, cost=_cost(args),
                              no_threat_model=args.no_threat_model, focus=args.focus,
                              spot=args.spot, lenses=args.lens, excludes=args.exclude)
        if args.tier:
            _build_parser().error("--tier applies to --runner only")
        from verifyrig import review

        return review.prepare(Path.cwd(), staged=args.staged, base=args.base, threat_model=args.threat_model,
                              no_threat_model=args.no_threat_model, focus=args.focus,
                              spot=args.spot, lenses=args.lens, excludes=args.exclude)
    if args.command == "version":
        from verifyrig import KIT_VERSION, kit_manifest

        kit_sha: Optional[str] = kit_manifest.KIT_TREE_SHA256 or None
        core_sha: Optional[str] = kit_manifest.CORE_TREE_SHA256 or None
        if args.json:
            print(json.dumps({
                "kit_version": KIT_VERSION,
                "kit_tree_sha256": kit_sha,
                "core_tree_sha256": core_sha,
            }, indent=2, sort_keys=True, allow_nan=False))
        else:
            print(f"verifyrig {KIT_VERSION}")
            if kit_sha:
                print(f"kit_tree_sha256: {kit_sha}")
            if core_sha:
                print(f"core_tree_sha256: {core_sha}")
        return 0
    if args.command == "posture":
        from verifyrig import posture

        return posture.run(Path.cwd(), args)
    if args.command == "routing":
        from verifyrig import routing

        return routing.run(Path.cwd(), args)
    if args.command == "decision":
        from verifyrig import decisions

        return decisions.run(Path.cwd(), args)
    if args.command == "revert-check":
        from verifyrig import revertcheck

        return revertcheck.run(Path.cwd(), args.test_cmd, base=args.base, tests=args.tests, timeout=args.timeout)
    if args.command == "status":
        from verifyrig import status

        return status.run(Path.cwd(), short=args.short, as_json=args.json, staged=args.staged, base=args.base,
                          range_scope=args.range_scope)
    if args.command in ("hooks", "hook", "ci"):
        from verifyrig import hooks

        if args.command == "ci":
            return hooks.ci(Path.cwd(), base=args.base, kit_manifest_path=args.kit_manifest)
        if args.command == "hook":
            return hooks.run_hook(Path.cwd(), args.name, args.hook_args)
        if args.hooks_command == "status":
            return hooks.status(Path.cwd())
        if args.hooks_command == "uninstall":
            return hooks.uninstall(Path.cwd(), args.pre_commit, args.pre_push,
                                   post_commit=args.post_commit, all_hooks=args.all_hooks)
        return hooks.install(Path.cwd(), args.pre_commit, args.pre_push, args.chain,
                             post_commit=args.post_commit, all_hooks=args.all_hooks)
    if args.command == "kit":
        from verifyrig import kit_manifest

        return kit_manifest.run(Path.cwd(), args)
    if args.command == "verdict":
        from verifyrig import verdict

        if args.verdict_command == "record":
            if args.kit_upgrade:
                if args.source is not None:
                    _build_parser().error("--kit-upgrade and --from are mutually exclusive")
                return verdict.record_kit_upgrade(Path.cwd(), staged=args.staged, base=args.base)
            if args.source is None:
                _build_parser().error("--from is required (or pass --kit-upgrade)")
            if not (args.author_tool and args.author_model and args.author_tier):
                _build_parser().error("--from requires --author-tool, --author-model and --author-tier")
            effort = args.verifier_effort.strip() if args.verifier_effort is not None else None
            if effort == "":
                _build_parser().error("--verifier-effort must not be empty")
            return verdict.record(Path.cwd(), args.source, _author(args), staged=args.staged, base=args.base,
                                  verifier_effort=effort, cost=_cost(args))
        if args.staged and args.ref:
            _build_parser().error("--ref and --staged are mutually exclusive")
        return verdict.check(Path.cwd(), staged=args.staged, base=args.base, ref=args.ref)
    as_json = bool(getattr(args, "json", False))
    try:
        binding, diff = patchid.compute(Path.cwd(), staged=args.staged, base=args.base)
    except patchid.PatchIdError as exc:
        return _fail(exc, as_json)

    if args.command == "diff":
        if getattr(args, "name_only", False):
            from verifyrig import verdict

            try:
                root = patchid.repo_toplevel(Path.cwd())
                paths = verdict.diff_stats(root, binding).paths
            except (patchid.PatchIdError, verdict.ConfigError) as exc:
                sys.stderr.write(f"vr: error: {exc}\n")
                return verdict.EXIT_CONFIG
            sys.stdout.flush()
            if paths:
                sys.stdout.buffer.write(("".join(f"{p}\n" for p in paths)).encode("utf-8", "surrogateescape"))
                sys.stdout.buffer.flush()
            return 0
        sys.stdout.flush()
        sys.stdout.buffer.write(diff)
        sys.stdout.buffer.flush()
        return 0

    if as_json:
        print(json.dumps(binding.as_json(), indent=2, allow_nan=False))
    else:
        print(f"patch-id: {binding.patch_id}")
        print(f"scope: {binding.scope}")
        print(f"base: {binding.base_ref} {binding.base_sha or '(unborn)'}")
        print(f"head: {binding.head or 'index ' + binding.head_tree}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
