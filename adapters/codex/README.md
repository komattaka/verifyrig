# Codex adapter

| File | Install to |
|---|---|
| `runner.json` | `.verifyrig/gates.json` → `verdict.runner` |
| `agents/verifyrig-verifier.toml` | `.codex/agents/` |
| `hooks.json` | `.codex/hooks.json` (trust it with `/hooks`) |
| `trial_repo.py` | not installed: builds a throwaway trial repo with all of the above in place |

**Runner** (verified against `codex-cli 0.167.0`, 2026-12-04, see below): `codex exec`
`--sandbox workspace-write --ephemeral -m {model} -c model_reasoning_effort="{effort}"
--output-schema {schema} --output-last-message {last_message} -C {worktree} -`, brief on stdin,
extractor `codex-last-message`. `workspace-write` (not read-only) so the verifier can run tests and
probes in the disposable worktree and the temp dir, with no network and no write outside
`[workdir, /tmp, $TMPDIR]`; the author-repository snapshot is what detects an escape (design §9
D14). Use `--sandbox read-only` if the repository's tests are not trusted to run. `{schema}` is the
findings schema without `$schema`/`$id`; the output is validated against the canonical schema by
the kit. The model slugs in `.verifyrig/profile.yaml` must be ones `codex debug models` lists
for your account (and the effort one the model offers): anything else exits 1, which is
INCONCLUSIVE.

**Subagent**: `name`, `description`, `developer_instructions` (required) and `model`,
`model_reasoning_effort` (optional) per the Codex docs. Codex subagents inherit the session
sandbox and approval settings (a `sandbox_mode` in the agent file does not override them), so the
in-session path is not read-only; it is `attested_by: self`.

**Stop hook**: `Stop` output is JSON on stdout (plain text is invalid); non-blocking prints
`{"systemMessage": ...}`. `--block` exits 2 with the reason on stderr, which Codex uses as the
continuation prompt, and honours `stop_hook_active`. Hook commands run with the session cwd, which
may be a subdirectory: start Codex at the repository root (or change the command to resolve
`$(git rev-parse --show-toplevel)`; not done here because it breaks Windows).

## Verification status (codex-cli 0.167.0, 2026-12-04)

Sources: **help** = `codex --help`, `codex exec --help`; **docs** = the Codex documentation
(non-interactive mode, subagents, hooks pages, read 2026-12-04); **real run** = a call made on
2026-12-04 with the owner's approval, no output invented; **sandbox run** = `codex sandbox -P
:workspace` (runs a command under Codex's own sandbox profile without a model call; an
approximation of `--sandbox workspace-write`).

| Item | Status | Source |
|---|---|---|
| `exec` flags `--sandbox read-only\|workspace-write\|danger-full-access`, `--ephemeral`, `--output-schema FILE`, `-o/--output-last-message FILE`, `-C/--cd`, `-m`, `-c key=value`, prompt `-` from stdin | verified | help, docs, real run |
| `exec` defaults to a read-only sandbox and `approval: never` (header of a real run) | verified | docs, real run |
| `-c model_reasoning_effort="low"` reaches the API; an effort the model does not offer (`"bogus"`) exits 1 after retries with `403 ... reasoning level isn't available ...` and writes no last-message file | verified | real run |
| Model slugs come from `codex debug models` (this account: `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.1-terra`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-luna` listed; efforts `low medium high xhigh max`, `ultra` on some) | verified | `codex debug models` |
| Profile tiers `light gpt-6-luna/low`, `standard gpt-6.2-sol/medium`, `high gpt-6.2-astra/high` | slugs and efforts are in the model list; `gpt-6.2-sol` with `low` ran; light and high not run | real run, `codex debug models` |
| An unknown model slug exits 1, stdout empty, no last-message file (`ERROR: The 'x' model is not supported when using Codex with a ChatGPT account`) | verified | real run |
| A workspace spend cap exits 1, stdout empty, no last-message file (`ERROR: You hit your spend cap set by the owner of your workspace`); through `vr review --runner` this is INCONCLUSIVE (`runner exit 1`) | verified | real run |
| `--output-last-message` holds the final message as bare JSON text with `--output-schema` (single line, no code fence, no trailing newline); the same text is printed on stdout | verified | real run, docs |
| A command denied by the sandbox does **not** change the exit code: it is a failed command the model sees (`operation not permitted`, exit 0 for the run). It is visible only in `--json` events (`command_execution`, `status: failed`), which the runner does not use, so a lost probe is not counted as `recovered` | verified (observed); not surfaced by the extractor | real run |
| Network is denied under `workspace-write` (`Could not resolve host`); a write outside `[workdir, /tmp, $TMPDIR]` is denied; a write in the worktree and Python test runs work | verified | real run, sandbox run |
| Inside the sandbox `git write-tree` cannot create `index.lock` in the disposable worktree's git directory (`<repo>/.git/worktrees/<n>/`, outside the writable roots), so `vr patch-id --staged` and `vr diff --staged` failed (INCONCLUSIVE) before the core retried `write-tree` on a copy of the index (`patchid._write_tree`); with it the sandboxed `vr patch-id` returns the author's patch-id | fixed, verified | sandbox run |
| Inside the sandbox `vr gate` exits 3 (`cannot open <git-dir>/verifyrig-gate.lock`): the brief's "run `vr gate` first" cannot be followed, and the verifier runs the tests directly | open (fails closed, no workaround) | sandbox run |
| `--output-schema` strict structured output may reject the findings schema (optional properties) | **unknown**: the only run that sent the findings schema hit the spend cap first | - |
| A full clean run and a seeded-defect run (PASS / FAIL with a repro) | **not run**: the workspace spend cap was reached after the first runner call (see the status above) | - |
| `.codex/agents/<name>.toml`: required `name`, `description`, `developer_instructions`; optional `model`, `model_reasoning_effort`, ...; project scope `.codex/agents/`; subagents inherit the parent sandbox | verified (docs) | docs |
| `.codex/hooks.json`: `{"hooks": {"Stop": [{"hooks": [{"type": "command", "command", "timeout"}]}]}}`; project hooks load only from a trusted project and need `/hooks` trust; `Stop` takes `{"decision": "block", "reason"}` or exit 2 with stderr, `systemMessage` is shown as a warning, stdin carries `stop_hook_active` | verified (docs) | docs |
| Hook command cwd is the session cwd (not necessarily the repository root) | verified (docs); live behaviour not run | docs |
| Repository skills directory `.agents/skills` | unverified (no docs page found) | - |
| Windows sandbox | unverified | - |

## Runner verification (owner run, on a machine with your Codex login)

Everything below calls `codex` and spends quota: run it yourself, not in an automated agent.
Windows: use `py -3` for `python3`.

```sh
python3 adapters/codex/trial_repo.py /tmp/vr-codex-clean
cd /tmp/vr-codex-clean
python3 .verifyrig/scripts/vr.py gate --full
python3 .verifyrig/scripts/vr.py review --runner --author-tool claude-code --author-model sonnet --author-tier standard --author-effort medium
python3 .verifyrig/scripts/vr.py verdict check          # a clean fix should end PASS (exit 0)

python3 adapters/codex/trial_repo.py /tmp/vr-codex-seeded --seeded-defect   # from the kit checkout
cd /tmp/vr-codex-seeded
python3 .verifyrig/scripts/vr.py gate --full
python3 .verifyrig/scripts/vr.py review --runner --author-tool claude-code --author-model sonnet --author-tier standard --author-effort medium
python3 .verifyrig/scripts/vr.py verdict check          # FAIL (exit 1) with a CONFIRMED finding and its repro
```

`--model SLUG` on `trial_repo.py` pins every tier to one model. If the review ends INCONCLUSIVE,
read `.verifyrig/run/<patch-id>/runner.stderr` and `runner.json`.
