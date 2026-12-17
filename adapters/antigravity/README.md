# Antigravity adapter

| File | Install to |
|---|---|
| `runner.json` | `.verifyrig/gates.json` → `verdict.runner` |
| `agents/verifyrig-verifier.md` | `.agents/agents/` |
| `hooks.json` | `.agents/hooks.json` |
| `trial_repo.py` | not installed: builds a throwaway trial repo with all of the above in place |

**Runner**: `agy -p <brief> --output-format json --json-schema <file> --model <slug> --effort <level>
--settings <json> --disable-slash-commands`, extractor `agy-json`. It requires exit 0, `status: SUCCESS`, no
`error`, no `AGY_ERROR` line on stderr, a `structured_output` object, and treats a denial
(`denied_actions` entries or a denial-like stderr notice) as `recovered` with a result and
`denied` without one (an empty response with `denied_actions` is `denied`: INCONCLUSIVE).
Three opt-in keys of `runner.json` make the transport work with agy:

- `"schema_dialect": "gemini"`: `{schema}` is not the findings schema as is but a copy derived by
  `runner.gemini_schema`. agy turns `--json-schema` into a Gemini function declaration (an OpenAPI
  subset), so every node gets an explicit `type`, `const` becomes a one-value `enum`, `["x","null"]`
  becomes `type` + `nullable: true`, and only `type description enum properties required items
  nullable minItems maxItems minimum maximum minLength maxLength title format` are kept
  (`additionalProperties`, `pattern` and `$schema` are dropped; a dropped `pattern` is restated in the
  description). It only shapes what the model emits: the strict `schemas/findings.schema.json` still
  validates the result and decides.
- `"effort_from_slug": true`: a slug that already ends in an effort (`gemini-4-neon-medium`) conflicts
  with a different `--effort`, so the runner passes the slug's own effort, and a tier that asks for another
  one is a configuration error (exit 3) before anything is launched. A tier may omit `effort` then.
- `--settings {settings}`: the runner passes an inline `permissions.allow` list so the headless verifier
  can work (headless mode cannot prompt, a command without a rule is auto-denied). Commands are allowed by
  tool prefix, not by exact command: `command(git)`, `command(python3)`, `command(python)`, `command(py)`,
  `command(ls)`, `command(cat)`, `command(head)`, `command(tail)`, `command(wc)`, `command(grep)`,
  `command(find)`, `command(diff)` (plus Windows PowerShell/cmd read-only prefixes `Get-ChildItem`,
  `Get-Content`, `Select-String`, `dir`, `type` when `os.name == "nt"`), plus `read_file(<runner temp dir>)` (and its resolved form) so the verifier can read the schema copy, which lives in the runner temp dir outside the clone (the agy workspace). No `unsandboxed(...)` rule and no bare `read_file` is ever emitted. The argv is a list and no shell is involved (`runner.launch`), so the JSON
  needs no extra quoting on Windows; `--settings` also accepts a file path (help), unused so far.
  **The command list is not the security boundary.** The boundary is (1) the disposable clone, with no remote
  and no alternates, (2) the tool's own sandbox, where present, and (3) the before/after snapshot of the author
  repository, which voids the review on tamper. Threat note: without an enforced sandbox, `python3` lets the
  verifier run arbitrary code as the user, the same as the other adapters' verifiers; writes to the author repo
  are detected and void the review; writes elsewhere on disk are not prevented by vr.
  `--dangerously-skip-permissions` is never passed.

There is no read-only mode in the argv; the verifier may run tests and probes, and the disposable
checkout is the only write isolation (R3). `runner.json` sets `"isolation": "clone"`: the verifier runs in a
standalone `git clone --no-hardlinks` (bound tree checked out, no `origin`, no alternates), not in a linked
worktree, because under the admin-enforced agy sandbox a linked worktree's git directory is outside the
workspace and git fails there. The author repository is only read. `.verifyrig/profile.yaml` registers bare base
model slugs (`gemini-4-hydrogen`, `gemini-4-carbon`, `gemini-4-neon`) paired with `effort`, while `effort_from_slug`
keeps suffixed `agy models` slugs safe by requiring their suffix to match `effort`. At `required_tier: high`, if the
author escalates temporarily (for example `gemini-4-neon`/`xhigh` or legacy `gemini-4-neon-xhigh`/`xhigh`), `vr review --runner`
automatically raises the launched verifier from `gemini-4-neon`/`high` to `gemini-4-neon`/`xhigh` to satisfy R4 without editing
`.verifyrig/profile.yaml`.

**Subagent**: `tools` allowlist (`read_file`, `run_command` for `vr diff`),
`commandExecutionPolicy: sandbox`; there is no read-only flag. It is `attested_by: self`.
Antigravity Orchestrator's own planner check never counts as the verifier.

**Stop hook**: non-blocking prints `{}`; `--block` returns `{"decision": "continue", "reason": ...}`
and never asks twice in one turn (`continuationActive`).

## Verification status (agy 1.5.4)

Sources: **docs** = antigravity.google/docs (read 2026-12-04); **binary** = the documentation and release
notes embedded in the installed `agy` 1.5.4, read as text; **help** = `agy --help`; **owner run** =
recorded output of `vr review --runner` and plain `agy -p` calls on the owner's machine, 2026-12-07
(agy 1.5.4, headless, `gemini-4-neon-medium`). Rows that still need a run are **pending owner run**.

| Item | Status | Source |
|---|---|---|
| `-p`, `--output-format json`, `--json-schema FILE`, `--model`, `--effort`, `--settings` exist | verified | help, owner run |
| `--json-schema` takes a path to a `.json` file; agy turns it into a Gemini function declaration, so **every node needs `type`**, `enum`/`const` without `type` is rejected, type arrays (`["string","null"]`) are unsupported (use `nullable: true`), and `additionalProperties`, `const`, `pattern`, `$schema` are likely unsupported; the API reports one error at a time | verified (the strict schema was rejected with exit 3, `status: ERROR`, `finished_reason: error`: `INVALID_ARGUMENT (code 400) ... parameters.verifier.tier schema didn't specify the schema type field`, the other run on `parameters.findings.status`) | owner run |
| The derived Gemini schema (`schema_dialect: gemini`) is accepted by agy (the 400 error is gone, owner run 2026-12-07) | verified | owner run |
| Reads inside the agy workspace (cwd), gitignored files included, need no rule; a read of an absolute path outside cwd is soft-denied (`denied_actions:[{"action":"read_file"}]`, INCONCLUSIVE); `read_file(<absolute dir>)` allows files under that dir (prefix match), `read_file(<dir>/**)` does NOT match, a bare `read_file` allows everything (too broad, unused) | verified | owner run 2026-12-07 |
| Writes in the workspace need `write_file(<dir>)` (prefix); the verifier may write only `.verifyrig-probe/` | verified | owner run 2026-12-07 |
| `--model` takes an `agy models` slug; an unknown slug is a non-zero exit (1) with `status: ERROR` | verified | docs, owner run |
| `--effort` values `low medium high xhigh max`; `--model gemini-4-neon-medium --effort high` exits 1 with `invalid model selection ...: --model gemini-4-neon-medium conflicts with --effort=high`; `--effort medium` with that slug succeeds | verified (the runner never builds a conflicting pair: `effort_from_slug`) | owner run |
| Bare base slug `--model gemini-4-neon --effort high` with `agy -p` (`--output-format json`) | verified (`exit 0`, `status: SUCCESS`, `3.48s`; `profiles/antigravity.yaml` uses base models + `effort`) | live run 2026-12-17 |
| `--mode` values are `accept-edits`, `auto`, `plan`; `default` is not valid (stderr `warning: unrecognized --mode value "default" (valid: accept-edits, auto, plan)`); the runner passes no `--mode` | verified | owner run |
| Success envelope `{"conversation_id","status":"SUCCESS","response","duration_seconds","num_turns","usage"}` (a plain run with no schema has no `structured_output`) | verified | owner run |
| `usage` fields `input_tokens output_tokens thinking_tokens cache_read_tokens total_tokens`; there is **no cost field** (replay records `total_cost_usd: null`, never 0) | verified | owner run |
| Error envelope: `status: ERROR`, empty `response`, `error` text, `finished_reason: error`, `json_schema` echoed; exit 3 | verified | owner run |
| `status` values `SUCCESS ERROR CANCELED INTERRUPTED INVALID WAITING RUNNING`; only `SUCCESS` accepted | verified (docs) | docs |
| Headless mode cannot prompt: a tool needing a permission is auto-denied, the run exits 0 with `status: SUCCESS`, an empty `response` and stdout `denied_actions: [{"action":"command","display_name":"Bash"}]`; stderr says `jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in settings.json (e.g. command(<target>))`; the extractor reads that as `denied` (INCONCLUSIVE) | verified | owner run |
| `--settings '{"permissions":{"allow":["command(git status)"]}}'` pre-approves a command in a headless run (SUCCESS); the rule syntax is `command(<target>)` | verified | owner run |
| Exact-command allow-list trips on unlisted read-only commands (`git ls-files` was auto-denied, verdict INCONCLUSIVE); prefix-by-tool list adopted | verified | owner run 2026-12-07 |
| Clone isolation: vr commands (`patch-id`, `diff`, `decision active`, unittest) work under the admin sandbox | verified | owner run 2026-12-07 |
| What `command(<target>)` matches beyond an exact command: arguments after the target (`git status --short` under `command(git status)` matches), a partial-token prefix (`command(python3 .verifyrig-probe/)` was **auto-denied** on `python3 .verifyrig-probe/hello.py`; Antigravity matches command/subcommand tokens, not path arguments), and chained shapes (`git status --short && git rev-parse --short HEAD` under `command(git)` succeeded, while `git log -n 1 --oneline \| cat` was **auto-denied** because `cat` lacked an allow rule) | verified (agy 1.5.25, 2026-12-08) | live run |
| `--settings` as a file path instead of an inline JSON string | verified (`exit 0`, `status: SUCCESS`, 0 denials) | live run |
| The allow-listed commands (prefix-by-tool list, `read_file(<temp dir>)`, `write_file(<clone>/.verifyrig-probe)`) suffice: a whole review completes with no denial | verified (owner run 2026-12-07) | owner run |
| A full `vr review --runner` completes on agy 1.5.25 (admin-enforced sandbox, clone isolation, `gemini-4-neon-medium`, tier standard); the derived Gemini schema returns structured output | verified (owner run 2026-12-07) | owner run |
| Clean trial repo: verdict PASS (exit 0), `outcome ok`, `status SUCCESS`, `verdict check` exits 0; about 105 s and 38.7k total tokens; no extra worktree left in the author repo | verified (owner run 2026-12-07) | owner run |
| Seeded-defect trial repo: verdict FAIL (exit 1) with one CONFIRMED finding (`calc/stats.py:15`, `contract`, root cause `input-list-mutated`) carrying a repro (`python3 .verifyrig-probe/probe_mutation.py`, exit 1, input list mutated); about 83 s and 38k total tokens | verified (owner run 2026-12-07) | owner run |
| The verifier writes its probe file under `.verifyrig-probe/` and runs it with one plain command | verified (owner run 2026-12-07) | owner run |
| `--print-timeout` default unlimited; on expiry partial output and exit 0 | verified (binary); not passed, vr owns the timeout | binary |
| Hook file `.agents/hooks.json`: named hooks at the top level, `Stop` is a flat handler list, `type: command`, `timeout` seconds | verified | docs, binary |
| Stop hook output `{"decision": "continue", "reason": ...}`; any other value lets the agent stop; stdin carries `continuationActive` and `terminationReason` (`stop_hook.py` blocks only on `None` / `"NO_TOOL_CALL"`, never on `USER_CANCELED` or `ERROR`); non-blocking `{}` + stderr is dropped silently from model context and transcript | verified | docs, binary, live run |
| A hook command's cwd is the directory of `hooks.json` (`.agents/`), hence `../.verifyrig/...`; `stop_hook.py` runs `vr status` in `payload["cwd"]` | verified (`os.getcwd() == <repo>/.agents`) | docs, live run |
| Hook non-zero exit codes (`1`, `2`) with non-JSON stderr | fail-open / ignored (`agy -p` exited `0` with `status: SUCCESS`; only stdout JSON `decision: "continue"` blocks) | live run |
| Agent definitions `.agents/agents/<name>.md`; frontmatter `name description tools model mainAgent subagent commandExecutionPolicy`; `model` is `inherit`, `flash` or `pro`; tools `read_file`, `run_command` | verified | docs, binary |
| Skills directory `.agents/skills/<name>/SKILL.md` | verified | docs, binary |
| Admin-enforced sandbox (`sandbox_mode_enabled: true`, `outside_workspace_file_access_policy: ALWAYS_ASK`): a linked worktree's git dir is outside the workspace, so the verifier gets `not a git repository` and is denied; the adapter uses clone isolation (`"isolation": "clone"`) | verified | owner run 2026-12-07 |
| Orchestrator planner check is never the verifier | by design (D8) | design |
| `--sandbox` as a read-only isolation | not used (`--sandbox` did not block `python3` writes to `/tmp` on macOS; isolation relies on `DisposableClone` + author tree snapshot) | live run |
| `run_replay.py` `agent_cmd` for `agy -p`: `-p` takes a prompt flag rather than stdin, so use `{prompt}` or `{task_file}` in `agent_cmd` (or a small wrapper) and set `isolate: false` when using local `agy` subscription auth instead of API keys | verified | live run |

## Runner verification (owner run, on a machine with your Antigravity licence)

Everything below calls `agy`: run it on your own PC, not in an automated agent. Windows:
use `py -3` for `python3`. Recreate both trial repos (use a fresh path each time; add
`--model <slug>` if hydrogen/neon are not on your account), then run the gate and the review in each:

```sh
python3 adapters/antigravity/trial_repo.py ~/vr-agy-trial
cd ~/vr-agy-trial
python3 .verifyrig/scripts/vr.py gate --full; echo "gate exit=$?"
python3 .verifyrig/scripts/vr.py review --runner --author-tool antigravity --author-model gemini-4-neon --author-tier standard --author-effort high; echo "review exit=$?"

# a seeded real defect (the fix sorts the caller's list in place)
python3 adapters/antigravity/trial_repo.py ~/vr-agy-trial-seeded --seeded-defect
cd ~/vr-agy-trial-seeded
python3 .verifyrig/scripts/vr.py gate --full; echo "gate exit=$?"
python3 .verifyrig/scripts/vr.py review --runner --author-tool antigravity --author-model gemini-4-neon --author-tier standard --author-effort high; echo "review exit=$?"
```

Paste back, per repo: the printed output and the `exit=` lines, the files under
`.verifyrig/run/<patch-id>/` (`runner.stdout`, `runner.stderr`, `runner.json`, `findings.json`,
`brief.md` only if asked) and `.verifyrig/verdicts/<patch-id>.json`. Expected: the clean repo exit 0
(PASS) or 2 (INCONCLUSIVE, with the reason in the verdict `runner` and `verdict_reasons`); the seeded
repo exit 1 (FAIL) with a CONFIRMED finding on `calc/stats.py` carrying a repro, or exit 2. A PASS on the
seeded repo would be a defect of the verifier, not of the adapter: report it. Redact anything private
before pasting.
