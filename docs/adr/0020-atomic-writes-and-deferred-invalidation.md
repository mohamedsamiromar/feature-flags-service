# 0020 — Multi-step writes are atomic; invalidation is deferred to COMMIT

**Status:** Accepted. It supersedes in part
[0013](0013-invalidation-by-generation.md): its consequence "Never invalidate inside
`transaction.atomic()`" no longer applies. The generation design stands.
Superseded in part by [0021](0021-environments-are-resolved-again-after-commit.md): when
environments are resolved; and by [0022](0022-lock-the-gating-flag.md): `delete_flag` no longer
races `add_prerequisite`.

## Context

`ATOMIC_REQUESTS` is off, and most service methods that write several rows did so with no
transaction (issue #14). A failure partway left partial state behind: a flag with no
variations or no `FlagVersion`, or an SDK key revoked during a rotation with no
replacement issued.

Wrapping those methods in `transaction.atomic()` collided with ADR 0013's rule that
invalidation must not run inside a transaction. A generation advanced before COMMIT lets a
reader cache the soon-to-be-replaced rows under the new generation. Every invalidating
method would have had to move its invalidation out of its own block by hand, and that
still breaks when one wrapped method calls another (`toggle_environment` → `toggle`).

`ATOMIC_REQUESTS` was rejected. It does not cover management commands
(`clear_foreign_variation_refs`, `generate_conformance_vectors`), it hides the
transaction boundary from the service that owns the logic, and it holds a transaction open
for the whole request, serialization included.

## Decision

- Every service method that writes more than one row wraps its **whole body** in
  `transaction.atomic()`, checks included, so they see the snapshot the writes act on.
  The first PR wraps `FlagService.create_flag`, `FlagService.delete_flag` and
  `SDKKeyService.rotate`; the remaining multi-step methods follow in a second PR (#14).
  Until then they are not all-or-nothing.
  `atomic()` gives all-or-nothing, not isolation: under Postgres READ COMMITTED,
  concurrent writes can still race (e.g. `delete_flag` against `add_prerequisite`).
- `FlagService._advance_and_bump` defers. It adds the environments to a pending set on the
  DB connection and registers `transaction.on_commit(_flush_pending_invalidations)` on
  **every call**. The flush drains the whole set: advance every generation, then one
  `config_version` bump, and clear the set only once both succeed.
- Callers still resolve env ids eagerly, inside the transaction.
- The mechanism assumes the default database alias: the pending set and the `on_commit`
  registration both use the default connection.

## Consequences

- Invalidation can be called anywhere. Outside a transaction it runs at once; inside, after
  the outermost COMMIT; on rollback, never.
- One callback is registered per call, but the first flush drains the set, so the rest are
  no-ops: one advance and one bump per environment per transaction.
- Registering on every call, rather than once behind a flag, is what survives a savepoint
  rollback. That discards only the savepoint's callbacks; any registered outside it still
  drains the set. Only public Django API is used: no dependency on
  `connection.run_on_commit` or other private attributes.
- After a rollback, its environments stay pending and the next flush on that connection
  advances them too, even if that flush belongs to an unrelated request. That is
  over-invalidation, never a stale serve, but it costs more than a cache miss: it also
  bumps `config_version`, so every SDK polling that environment re-downloads the full
  config.
- If a flush fails (Redis down), the rows are already committed and the request raises, as
  before. The set is kept, but it is retried only by the next invalidating commit on the
  same connection. Until then the committed write can be served stale (until the TTL) and
  `config_version` does not move. The same limit existed before this ADR.
- Django skips the remaining `on_commit` callbacks after one raises. Today that is
  harmless because the flush is the only `on_commit` callback, so the skipped ones are
  duplicate flushes. Any new `on_commit` callback must account for being skipped by a
  raising flush. The flush stays `robust=False`, so the request still fails loudly.
- Tests under plain `django_db` never commit, so they drive the flush with
  `django_capture_on_commit_callbacks(execute=True)`. `test_cache_coherence.py` uses
  `transaction=True` instead, because it tests real commit ordering. An autouse fixture
  clears the pending set between tests.
- `FlagVersionQuery.create_next`'s row lock is now held until the outer COMMIT, a few
  milliseconds longer. It only serializes writes to the same flag, which were already
  serialized there.
