# Claude Code adapter

| File | Install to |
|---|---|
| `runner.json` | `.verifyrig/gates.json` → `verdict.runner` |
| `agents/verifyrig-verifier.md` | `.claude/agents/` |
| `settings.hooks.json` | merge into `.claude/settings.json` |

**Runner** (checked against Claude Code CLI 2.1.311, 2026-12-04): `claude -p`
with `--output-format json --json-schema` (structured output in `structured_output`),
`--model`, `--effort`, `--tools`, `--allowedTools`, `--disallowedTools`,
`--permission-mode dontAsk` (denies anything not allowed), `--no-session-persistence`.
`{schema_json}` is a copy of the findings schema without `$schema`/`$id`: the CLI rejects
the draft 2020-12 `$schema` before any model call. The output is still validated against
the canonical schema by the kit.

**Allowlist trade-off.** The verifier must derive the diff itself (R1) and should prove a
finding by running something. So Bash allows read-only commands (`cat`, `ls`, `head`,
`tail`, `wc`, `grep`, read-only `git`), `vr diff`, `vr patch-id`, `vr gate`, and test and
probe runners (`python3`, `python`, `pytest`, `node`, `npm test`, `go test`, `cargo test`).
Add the executables of your own `gates.json` commands. An allowed interpreter can run any
code, so the verifier can execute arbitrary code inside the disposable worktree: this list
reduces denials; it is not a security boundary. What does hold:
- the run is in a disposable detached worktree, so tests and probes write only there (R3);
- any change the author-repository snapshot covers fails the run closed (INCONCLUSIVE):
  tracked and untracked files, `.verifyrig/run/` and `verdicts/`, local branches, git
  config and hooks (design §9 D14; other ignored files are not covered);
- the Write tool is granted only for `.verifyrig-probe/**` inside that worktree
  (`Edit(/.verifyrig-probe/**)`: Claude Code checks Write against `Edit(path)` rules, and a
  `/path` rule from a CLI flag is anchored at the primary working directory, the worktree);
  Edit, MCP and web tools are not granted.

**Probe form.** Claude Code matches a Bash rule against every subcommand, so a heredoc,
`cmd; cmd`, `a | b`, `cd x && ...` or `$(...)` can be denied although `Bash(python3 *)` is
allowed. The verifier brief therefore asks for probe files in `.verifyrig-probe/` run as
one plain command (`python3 .verifyrig-probe/probe_1.py`), or a single `python3 -c`.

What does not hold: the OS does not sandbox the process, so it can reach the network and
paths outside both trees. Use a narrower list (only `vr diff`, `vr patch-id`, read-only
`git`) when the repository's tests are not trusted to run; expect more denials, which end
INCONCLUSIVE. A run without `structured_output` is INCONCLUSIVE. A run that finished
with `structured_output` despite `permission_denials` is recorded as runner outcome
`recovered` with the denial count (design §9 D9): it is not INCONCLUSIVE by itself, but the
findings must still be schema-valid, bound to the patch-id and cover every diff path and all
five categories, and the verdict carries a warning. For CI-style isolation you may add `--bare` (needs `ANTHROPIC_API_KEY`).

**Subagent**: `tools` omits Edit and Write, but includes Bash for `vr diff`, tests and
probes; it runs in the author's tree, so it writes no files there, by instruction. It is `attested_by: self`. `effort` in the front matter is per
design §2.1, unverified.

**Stop hook**: non-blocking `{"systemMessage": ...}`. With `--block` it exits 2 (Claude
keeps working) unless `stop_hook_active` is set, so it never loops.
