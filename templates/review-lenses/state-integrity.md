# Review Lens: State Integrity

Focus on state transitions, concurrency, and persistence invariants in the changed code (emit only `CONFIRMED` findings backed by a reproduction):

- **Partial failure & atomicity**: errors midway through multi-step writes must not leave corrupt, half-written, or inconsistent state.
- **Idempotency & retries**: repeating or reordering the same operation must not duplicate records, lose updates, or violate uniqueness.
- **Boundary & empty states**: zero items, null/missing fields, stale references, deleted resources, and concurrent updates must behave deterministically.
- **Derived vs source-of-truth state**: caches, pointers, indexes, or summaries must stay synchronized with canonical storage when items change or are removed.
