---
paths:
  - "apps/flags/services.py"
  - "apps/environment/services.py"
  - "apps/segments/services.py"
  - "apps/rules/services.py"
  - "apps/evaluation/services.py"
---

# Cache invalidation

Why it works this way: [ADR 0013](../../docs/adr/0013-invalidation-by-generation.md) and,
for when invalidation runs, [ADR 0020](../../docs/adr/0020-atomic-writes-and-deferred-invalidation.md)
and [ADR 0021](../../docs/adr/0021-environments-are-resolved-again-after-commit.md).

## What to call

- After any mutation that changes what a flag serves (flag config, variations, rules,
  targets, prerequisites), call `FlagService.invalidate_flag_caches(flag)`.
- After a segment mutation, call `FlagService.invalidate_segment_caches(segment)`. Don't look
  up its flags yourself: a flag that starts using the segment before you commit would be missed.
- For any other mutation affecting many flags at once, call
  `FlagService.invalidate_many_flag_caches(flags)`. It resolves every flag's environments
  in **one** query instead of one per flag.
- The cached payload embeds rules, targets, prerequisites, and the resolved segments those
  rules reference. Any stale entry causes incorrect evaluations.

## One key builder

The payload key `flags:{project_id}:{env_id}:{generation}:{flag_key}` is written in exactly
one place, `FlagEvaluationService._cache_key`. Never format it by hand; tests use
`FlagEvaluationService.cache_key_for`. `EnvironmentFlagService` used to format it, and a
second copy of that string is how a pre-tenancy version of this code evicted one key while
evaluation read another.

`config:{project_id}:{env_id}:{config_version}` (the whole config-download payload) is keyed
by version, so it never needs explicit invalidation. A bump moves the key, and the old entry
expires on its own.

## Invalidation is a generation advance, not a delete

Each environment has a cache generation in Redis (`flaggen:{project_id}:{env_id}`), and
every payload key includes it. Deleting keys cannot keep a cache-aside cache coherent. A
reader that loaded the row *before* a write can `set` it *after* the write's eviction. That
stale copy then gets cached into the config download under the new `config_version`, where
the SDK's ETag pins it. `TestConfigDownloadAfterConcurrentKillSwitch` reproduces this.

The ordering is the whole mechanism:

- A reader takes the generation **before** touching Postgres and caches under that
  generation. Bulk paths read it once, and prerequisite recursion receives it as
  `_generation`, so neither re-reads it per flag.
- A writer advances it **after** its rows commit and **before** bumping `config_version`.
  Advancing before COMMIT would let a reader cache the soon-to-be-replaced rows under the
  new generation.

A change to any flag invalidates every flag cached in that environment. That is deliberate:
writes are rare next to reads, and per-environment generations are what make a segment
fan-out cost one advance per environment.

## Invalidation is deferred to COMMIT, so call it anywhere

`FlagService._advance_and_bump` does not do the work when called. It adds the environments,
and the flags or segments that changed, to pending sets on the DB connection and registers a
flush with `transaction.on_commit`. The first flush after COMMIT looks the environments up
again, then advances and bumps them all; later ones find nothing pending.

- **Call `invalidate_*` anywhere**, inside `transaction.atomic()` or not. Outside a
  transaction the flush runs at once; inside, after the outermost COMMIT; on rollback,
  never.
- **Environments are resolved twice**, eagerly inside the transaction and again after COMMIT,
  and the flush invalidates the union. The `invalidate_*` methods do both. The eager lookup
  alone misses an environment another transaction adds before you commit; the late one alone
  misses `delete_flag`, because after the cascade nothing says which environments held the flag.
- **Use `_invalidate_env_caches` only when you already know every environment.** It skips the
  second lookup.
- **Never call `FlagEvaluationService.advance_generation` or
  `EnvironmentQuery.bump_config_versions` directly.** That skips the deferral.
- **Wrap every service method that writes more than one row in `transaction.atomic()`**,
  so a failure partway leaves nothing behind and invalidates nothing.
- **A new `on_commit` callback must survive being skipped.** If the flush raises (Redis
  down), Django skips every later callback in that transaction. The flush stays
  `robust=False`; design around it rather than changing that.
- Tests under plain `django_db` never commit, so on-commit callbacks never run. Wrap the
  write in `django_capture_on_commit_callbacks(execute=True)`.
  `apps/sdk/tests/test_cache_coherence.py` is the exception: it uses `transaction=True`,
  because it tests real commit ordering. Don't swap that for a capture block.

## The generation and `config_version` move together, in that order

`FlagService._flush_pending_invalidations` does both, in that order, and every invalidation
path funnels into it through `_advance_and_bump`, `EnvironmentFlagService` included.
`test_a_poll_inside_the_flush_cannot_pin_stale_config` fails if the order is swapped.

- **Never advance without bumping.** The version is the ETag for `GET /sdk/flags/config/`.
  An SDK polling a version that never moves while the server serves something new is worse
  than no versioning at all.
- **Never bump first.** A poll between the two would build the new version's payload from
  the old generation's entries.
- Bumps are an atomic `F()` update (`EnvironmentQuery.bump_config_versions`).
