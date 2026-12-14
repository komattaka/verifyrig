# Grok Build adapter

Grok Build (formerly Cursor) is the CLI `grok`; `.cursor/...` paths still work and the
profile alias `cursor` is accepted.

| File | Install to |
|---|---|
| `runner.json` | `.verifyrig/gates.json` → `verdict.runner` |
| `agents/verifyrig-verifier.md` | `.grok/agents/` (or `.cursor/agents/`) |
| `hooks.json` | `.cursor/hooks.json` |

**Runner** (docs.grok.com headless page, 2026-12-04): `grok -p <prompt>`,
`--output-format json`, `--cwd`, `-m`. The JSON field names, a JSON-schema option and the
exit codes are **undocumented**, so the `grok-json` extractor accepts only a bare findings
document and any other exit or shape is INCONCLUSIVE. There is no read-only flag: add
`[permission]` deny rules in `.grok/config.toml` (syntax unverified) that still allow
read-only shell commands and your test commands, so the verifier can run probes; the
disposable worktree is the write isolation. Do not add `--always-approve`.

**Strength check.** The runner passes neither `{model}` nor `{effort}`: the headless page documents `-m`
but no effort flag, and the profile's `default` model is not a value to hand to `-m`. So vr cannot
record what the verifier ran at, and `vr verdict check` returns INCONCLUSIVE for an attested
grok-build run, at every tier (it needs a known model and effort; at `high` the verifier must also
be known to be at least the author). Add `-m {model}` and an effort flag to `runner.json` once the
CLI documents them and the profile names real models; until then use another adapter for the `high` tier.

**Subagent**: `readonly: true` (documented); `effort` goes in `model` as
`<model>[effort=high]`. It is `attested_by: self`.

**Stop hook**: `failClosed: true` is always set (D6), so a crash or non-zero exit blocks
instead of failing open. Non-blocking prints `{}`; `--block` returns `followup_message`
(capped by the tool's `loop_limit`).
