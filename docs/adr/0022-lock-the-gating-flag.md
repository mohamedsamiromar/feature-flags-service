# 0022 — Lock the gating flag when adding a gate, or removing what a gate depends on

**Status:** Accepted. It supersedes in part
[0020](0020-atomic-writes-and-deferred-invalidation.md): `delete_flag` no longer races
`add_prerequisite`. It also supersedes in part
[0021](0021-environments-are-resolved-again-after-commit.md): of its known cases, "deleting a
variation that another flag's prerequisite requires" is closed. The rest of both stands.

## Context

Deleting a variation that another flag's prerequisite requires also deleted the gate, through
`on_delete=CASCADE`. The dependent flag then served everyone its own targeting allowed, so it
failed open (issue #17). Deleting or archiving the whole gating flag was already refused with
a 409.

A check before the delete is not enough. Under READ COMMITTED, `add_prerequisite` can commit
between the check and the delete. Measured with two connections:

- With `CASCADE`, both requests succeeded and the gate was silently lost.
- With `RESTRICT` and no lock, the gate survived but one caller got a 500. The gate's foreign
  keys are `DEFERRABLE INITIALLY DEFERRED`, so the error can appear at COMMIT, after the
  service's last line.
- `delete_flag` can lose the gate with either one, because the gate also cascades from
  `prerequisite_flag`.
- `archive_flag` left a flag gated behind an archived one: stuck off, not open.

## Decision

- `delete_variation` refuses with a 409 `VARIATION_IS_PREREQUISITE`, naming a dependent flag,
  while any prerequisite requires the variation.
- `FlagPrerequisite.required_variation` is `on_delete=RESTRICT`, as a backstop for ORM deletes
  that skip the service. Not `PROTECT`, which refuses even when the gate is being deleted too,
  so no project with a gate could be deleted.
- `add_prerequisite`, `delete_variation`, `delete_flag` and `archive_flag` lock the **gating**
  flag's row with `FlagQuery.get_in_project_for_update`, before their checks. The second
  request waits, then sees what the first one committed.
- `update_flag`, `rollback` and `unarchive_flag` lock the flag they save, with the same fetch.
  They read the flag, then save it. Without the lock, `delete_flag` holding the row makes that
  save wait, and it then finds no row. `update_flag` and `rollback` save every column, so Django
  inserts the flag again, **without its gates**, or fails with a 500 if the flag had an off or
  fallthrough variation. `unarchive_flag` fails with a 500. Locking `delete_flag` alone made
  this older race much easier to hit. With the lock, the second request gets a 404. An update or
  rollback that waits for an archive gets a 409 instead of undoing it.
- The lock is `FOR NO KEY UPDATE`. A plain `FOR UPDATE` also blocks every insert that
  references the flag, evaluation logs included, and it deadlocked two flags being gated on
  each other.

Catching `IntegrityError` around `atomic()` was rejected:

- The add can be the request that fails, so both methods would need it.
- It can't name the dependent flag without another query, and it would report any other
  integrity error as this one.
- Inside a caller's `atomic()`, the error appears at the outer COMMIT, past the `except`.
- It does nothing for `delete_flag`, which can lose the gate with no error.

0021 rejected locking the flag row in **every** write, because unrelated writes would wait on
each other and each new write path would have to remember the lock. That still stands. This lock
is in seven writes, and each locks one flag:

- The four that add a gate, or remove or archive what one depends on.
- The other three API writes that save an existing flag row. They already took this
  row lock at their `UPDATE`; now they take it before they read. Two of them on one flag already
  waited for each other.

Writes that only touch a flag's children still don't take it: targets, rules, environment state,
adding or editing a variation, and removing a gate.

Six of the seven are short. `delete_flag` holds the lock while the delete cascades, evaluation
logs included, so for a flag with many logs the other six can wait a while on that flag, and no
`lock_timeout` is set. Evaluation takes no lock on the flag, so it doesn't wait. The rule is in
`.claude/rules/tenancy.md`. A new path that removes a variation and forgets the lock still hits
`RESTRICT` or the foreign key.

## Consequences

- The caller gets a 409 or a 404 instead of a 500, and no gate is lost.
- `remove_prerequisite` takes no lock. It removes only the gate, which nothing depends on.
- A new path that deletes, archives or saves a whole flag must take the lock itself. `RESTRICT`
  does not cover it.
- Not covered: adding a gate to a flag that is itself being deleted, or in a project or
  organization being deleted. One caller can still get a 500, but no gate is lost, because the
  dependent flag is going away. With a project or organization delete it can be a deadlock,
  because that delete doesn't take this lock first. Postgres then cancels either request, so
  the delete can be the one that gets the 500. It rolls back whole and can be retried.
- Two `add_prerequisite` calls that together close a cycle still race. Evaluation fails closed
  on a cycle.
- The races need two connections, so their tests are in `test_prerequisite_races.py`, under
  `transaction=True`.
