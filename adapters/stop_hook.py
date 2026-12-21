#!/usr/bin/env python3
"""End-of-turn hook adapter for every tool (design v0.5 §3.4, D7). Convenience only.

    python3 .verifyrig/adapters/stop_hook.py --tool <claude-code|codex|grok-build|antigravity> [--block]

It runs `vr status --json` and prints the verdict state as a reminder in the shape the
tool expects. Non-blocking by default: it always lets the turn end. `--block` is an
explicit opt-in that asks the agent to keep working while the current patch-id has no
valid PASS verdict; a blocking end-of-turn hook forces a review every turn and burns
tokens, so prefer the git hooks and `vr ci`, which are the guarantee. The logic is the
same for every tool; only the output shape differs.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
if __name__ == "__main__":
    sys.dont_write_bytecode = True
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

TOOLS = ("claude-code", "codex", "grok-build", "antigravity")
VR = Path(__file__).resolve().parent.parent / "scripts" / "vr.py"
OK_STATES = ("pass", "empty")
AGY_BLOCKABLE_REASONS = (None, "NO_TOOL_CALL")


def _payload() -> Dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - the tool's input shape is not ours to enforce
        return {}


def _status(cwd: Optional[str] = None) -> Dict[str, Any]:
    run_cwd = str(cwd) if isinstance(cwd, str) and cwd.strip() and Path(cwd).is_dir() else None
    try:
        proc = subprocess.run(
            [sys.executable, str(VR), "status", "--json"],
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
        state = json.loads(proc.stdout.decode("utf-8", "replace"))
        if isinstance(state, dict) and isinstance(state.get("state"), str):
            return state
    except Exception as exc:  # noqa: BLE001 - unknown, never pass
        return {"state": "unknown", "problems": [f"vr status failed: {exc}"], "next": []}
    return {"state": "unknown", "problems": ["vr status gave no state"], "next": []}


def message(state: Dict[str, Any]) -> str:
    word = state.get("state", "unknown")
    pid = str(state.get("patch_id") or "?")[:12]
    if word == "pass":
        return f"verifyrig: verdict PASS for patch-id {pid}"
    if word == "empty":
        return "verifyrig: nothing to verify"
    nxt = state.get("next") or []
    hint = f" Next: {nxt[0]} && {nxt[1]}" if len(nxt) > 1 else ""
    why = (state.get("problems") or [""])[0]
    return f"verifyrig: no valid PASS verdict for patch-id {pid} ({word}{': ' + why if why else ''}).{hint}"


def render(tool: str, state: Dict[str, Any], block: bool, payload: Dict[str, Any]) -> Tuple[str, str, int]:
    """(stdout, stderr, exit code) for the tool. Only `--block` ever asks the agent to continue."""
    msg = message(state)
    # Claude Code and Codex mark a turn that a Stop hook already continued; never loop on it.
    blocking = block and state.get("state") not in OK_STATES and payload.get("stop_hook_active") is not True
    if tool == "antigravity":  # its Stop payload marks a turn a hook already continued: never loop on it
        blocking = (
            blocking
            and payload.get("continuationActive") is not True
            and payload.get("terminationReason") in AGY_BLOCKABLE_REASONS
        )
    if tool in ("claude-code", "codex"):
        if blocking:
            return "", msg + "\n", 2  # exit 2: the agent keeps working with this reason
        return json.dumps({"systemMessage": msg}) + "\n", "", 0
    if tool == "grok-build":
        if blocking:
            return json.dumps({"followup_message": msg}) + "\n", "", 0
        return "{}\n", msg + "\n", 0
    # antigravity
    if blocking:
        return json.dumps({"decision": "continue", "reason": msg}) + "\n", "", 0
    return "{}\n", msg + "\n", 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tool", required=True, choices=TOOLS)
    parser.add_argument("--block", action="store_true", help="opt-in: keep the agent working without a PASS")
    args = parser.parse_args()
    payload = _payload()
    try:
        out, err, code = render(args.tool, _status(payload.get("cwd")), args.block, payload)
    except Exception as exc:  # noqa: BLE001 - fail closed only when blocking was opted into
        out, err, code = render(args.tool, {"state": "unknown", "problems": [str(exc)]}, args.block, {})
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main())
