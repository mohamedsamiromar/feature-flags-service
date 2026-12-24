# 0021 — Environments are resolved again after COMMIT

**Status:** Accepted. It supersedes in part
[0020](0020-atomic-writes-and-deferred-invalidation.md): "Callers still resolve env ids
eagerly, inside the transaction" is no longer the whole rule. Deferral, the single flush and
advance-then-bump stand.
Superseded in part by [0022](0022-lock-the-gating-flag.md): the known case of deleting a
variation that a prerequisite requires is closed.

## Context

0020 deferred the invalidation to COMMIT but left the lookup of *which* environments to
invalidate inside the transaction. Once every multi-step write was wrapped (#14), that lookup
ran before COMMIT, where it used to run after the write was already visible. Another
transaction can commit in between:

1. T1 adds a rule to flag F. Its lookup finds only production.
2. T2 turns F on in staging for the first time and commits. Its own flush advances and bumps
   staging.
3. A staging reader caches F without T1's rule, which is not committed yet.
4. T1 commits and invalidates production only.

Staging then serves the stale entry until its TTL. A config payload built in that window sits
under staging's current `config_version`, so pollers get 304s until staging's next change.
Segment edits have the same race with a new `in_segment` rule on another flag.

## Decision

- Callers still resolve environments eagerly. `delete_flag` depends on it, because the
  cascade removes the rows that say which environments held the flag.
- They also queue **what changed**: flags as `(project_id, flag_id)`, segments as
  `(project_id, segment_key)`. A segment edit queues the segment, not the flags it found,
  because the late flag is not among them.
- The flush resolves the queue again after COMMIT and invalidates the **union** of both
  lookups: advance every generation, then one `config_version` bump.
- A write whose eager lookup finds nothing still registers a flush.
- `delete_flag` and env-flag writes queue nothing extra. The first has no rows left to find,
  and the second names its only environment.

Dropping the eager lookup was rejected because of `delete_flag`. Locking the flag or segment
row in every write was rejected because unrelated writes would wait on each other, and every
new write path would have to remember the lock.

## Consequences

- An environment or rule the second lookup cannot see was committed after it, so whoever
  reads that row already sees the write.
- At most one more query per invalidating commit, two for a segment edit. Read paths are
  unchanged.
- If the second lookup fails, nothing is advanced and everything stays pending, like any
  other failed flush in 0020.
- 0020's "never a stale serve" describes only the environments left pending after a rollback,
  and holds there. It is not a guarantee about committed writes. Known cases that remain:
  - a flush that fails (0020);
  - a process killed between COMMIT and the flush, which also loses the pending sets, so
    nothing retries it;
  - `delete_flag` racing the first toggle in a new environment. That environment's row is
    committed after the eager lookup and then removed by the cascade, so a second lookup
    could not find it either;
  - `delete_segment` racing a new rule that names the segment. The delete invalidates
    nothing, so a payload cached between the two commits keeps the deleted segment's
    members;
  - deleting a variation that another flag's prerequisite requires. The cascade removes that
    gate, but only the variation's own flag is invalidated. This one needs no race.
- The race needs two connections, so its tests are in `test_cache_coherence.py`, under
  `transaction=True`.
