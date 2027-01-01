# Review Lens: Product Contract

Focus on user-visible behavior and API/UI/CLI contract consistency in the changed code (emit only `CONFIRMED` findings backed by a reproduction):

- **Caller & schema compatibility**: changed return shapes, exit codes, error formats, or defaults must match callers, docs, and active decisions.
- **Empty & error UX**: empty results, skipped work, and upstream failures must surface clear, actionable messages instead of silently appearing green.
- **Spec completeness**: every requirement path (including edge flows, pagination, filtering, and cancellation) behaves as specified end to end.
- **Test fidelity**: tests must exercise real behavior (not stubs masking contract mismatches) and fail when core logic is reverted or broken.
