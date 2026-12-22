# Brief template (hand work to a native subagent or explorer)

Copy, fill every field, keep it short. Give file pointers, never file contents.

- **Goal**: one sentence, the outcome wanted.
- **Already ruled out**: what was tried or excluded, and why (so it is not repeated).
- **Scope**: paths or modules it may read or touch; everything else is off limits.
- **Output contract**: conclusions only; every claim with `path:line` and `Measured` or
  `Inferred`; no pasted file body over 3 lines; at most 40 lines.
- **Tier**: `light` | `standard` | `high`, plus a one-line reason (for example
  `light: read-only survey`).
- **Pointers**: the files, symbols and commands to start from.
- **Optional, routing telemetry**: save the brief to a file and run
  `vr routing assign --brief FILE --role execution|reasoning|researcher [--task-class bugfix|feature|refactor|test|docs|infra]`
  (or pass `--goal TEXT --area PATH` for small tasks without creating a file).
  It prints the model and effort to dispatch with and a `change_id`; `Scope` / `Write Scope` paths (existing root entries when slashless) become the change's area.
  Never blocking: skip it and nothing else changes (the round is then recorded without a change id).

This is not the verifier brief: the verifier gets `vr review --prepare` (see
[verifier-brief.md](verifier-brief.md)), which carries no author summary and no diff text.
