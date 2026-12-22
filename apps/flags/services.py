from django.db import transaction

from apps.audit.services import AuditService
from apps.core.errors import APIError, Error
from apps.flags.models import FeatureFlag, FlagVersion
from apps.flags.queries import (
    FlagPrerequisiteQuery,
    FlagQuery,
    FlagTargetQuery,
    FlagVersionQuery,
    VariationQuery,
)
from apps.organizations.queries import ProjectQuery
from apps.organizations.services import AccessService


class FlagService:
    """Business logic for flags. Fetches through the query layer, applies rules,
    and persists through the query layer — no ORM access lives here.

    Tenancy is enforced by project membership: a project the caller is not a
    member of (or a flag in another project) surfaces as a 404. Mutations
    additionally require a MEMBER+ role, enforced via ``AccessService``.
    """

    # ------------------------------------------------------------------
    # Access helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _project(project_key: str, user, write: bool = False):
        project = ProjectQuery.get_for_member(project_key, user)
        if write:
            AccessService.assert_can_write(user, project)
        return project

    def _flag(self, project_key: str, user, key: str, write: bool = False) -> FeatureFlag:
        project = self._project(project_key, user, write=write)
        return FlagQuery.get_in_project(key, project)

    # ------------------------------------------------------------------
    # Flag CRUD
    # ------------------------------------------------------------------

    def get_by_key(self, project_key: str, user, key: str) -> FeatureFlag:
        return self._flag(project_key, user, key)

    def create_flag(self, project_key: str, user, **kwargs) -> FeatureFlag:
        with transaction.atomic():
            project = self._project(project_key, user, write=True)
            # A flag that does not exist yet owns no variations, so any variation
            # named here belongs to some other flag — possibly another tenant's,
            # whose value the SDK would then serve to whoever created this one.
            self._assert_variations_belong(None, kwargs)
            flag_type = kwargs.get("flag_type", FeatureFlag.FlagType.BOOLEAN)
            flag = FlagQuery.create(project=project, **kwargs)

            if flag_type == FeatureFlag.FlagType.BOOLEAN:
                self._create_boolean_variations(flag)

            self._record_version(flag, user, FlagVersion.ChangeAction.CREATE)
            AuditService.log(
                user=user,
                action=AuditService.CREATE,
                entity=flag,
                old_value=None,
                new_value=AuditService.snapshot(flag),
            )
            return flag

    # The lookup arg is `flag_key`, not `key`: the view splats serializer data
    # that contains a writable "key" field, and a collision there is a
    # TypeError (a 500), not a validation error.
    def update_flag(self, project_key: str, flag_key: str, user, **kwargs) -> FeatureFlag:
        flag = self._flag(project_key, user, flag_key, write=True)
        self._assert_active(flag)
        # A flag's key is its identity: SDK calls, cache keys, and every
        # FlagVersion snapshot are addressed by it. Renaming would silently
        # break live integrations, so it is fixed at creation.
        new_key = kwargs.pop("key", None)
        if new_key is not None and new_key != flag.key:
            raise APIError(Error.IMMUTABLE_FIELD, extra=["key"])
        self._assert_variations_belong(flag.id, kwargs)
        old_snapshot = AuditService.snapshot(flag)

        for attr, value in kwargs.items():
            setattr(flag, attr, value)
        FlagQuery.save(flag)
        self.invalidate_flag_caches(flag)

        self._record_version(flag, user, FlagVersion.ChangeAction.UPDATE)
        AuditService.log(
            user=user,
            action=AuditService.UPDATE,
            entity=flag,
            old_value=old_snapshot,
            new_value=AuditService.snapshot(flag),
        )
        return flag

    def delete_flag(self, project_key: str, key: str, user) -> None:
        with transaction.atomic():
            flag = self._flag(project_key, user, key, write=True)
            self._assert_not_a_prerequisite(flag)
            old_snapshot = AuditService.snapshot(flag)
            # Capture the cache coordinates before the delete cascades the
            # EnvironmentFlag rows away — afterwards there is no way to learn which
            # environments held a cached copy.
            project_id = flag.project_id
            env_ids = FlagQuery.env_ids_for(flag)
            FlagQuery.delete(flag)
            self._invalidate_env_caches(project_id, env_ids)

            AuditService.log_delete(
                user=user, entity=flag, old_value=old_snapshot
            )

    def archive_flag(self, project_key: str, key: str, user) -> FeatureFlag:
        flag = self._flag(project_key, user, key, write=True)
        if flag.is_archived:
            raise APIError(Error.ALREADY_IN_STATE, extra=["Flag", "archived"])
        # Archiving pulls the flag out of evaluation, so anything gated behind
        # it would fail closed without warning.
        self._assert_not_a_prerequisite(flag)
        old_snapshot = AuditService.snapshot(flag)
        flag.is_archived = True
        FlagQuery.save(flag, update_fields=["is_archived", "updated_at"])
        self.invalidate_flag_caches(flag)
        AuditService.log(
            user=user,
            action=AuditService.ARCHIVE,
            entity=flag,
            old_value=old_snapshot,
            new_value=AuditService.snapshot(flag),
        )
        return flag

    def unarchive_flag(self, project_key: str, key: str, user) -> FeatureFlag:
        flag = self._flag(project_key, user, key, write=True)
        if not flag.is_archived:
            raise APIError(Error.ALREADY_IN_STATE, extra=["Flag", "active"])
        old_snapshot = AuditService.snapshot(flag)
        flag.is_archived = False
        FlagQuery.save(flag, update_fields=["is_archived", "updated_at"])
        self.invalidate_flag_caches(flag)
        AuditService.log(
            user=user,
            action=AuditService.UNARCHIVE,
            entity=flag,
            old_value=old_snapshot,
            new_value=AuditService.snapshot(flag),
        )
        return flag

    def toggle_environment(self, project_key: str, key: str, user, env_name):
        """Flip a flag's per-environment kill switch in one call.

        Creates the EnvironmentFlag on first toggle (off by default, so the
        first call turns the flag on). Delegates the actual EnvironmentFlag
        mutation + audit to EnvironmentFlagService.
        """
        from apps.environment.queries import EnvironmentFlagQuery, EnvironmentQuery
        from apps.environment.services import EnvironmentFlagService

        project = self._project(project_key, user, write=True)
        flag = FlagQuery.get_in_project(key, project)
        self._assert_active(flag)
        if not env_name:
            raise APIError(Error.REQUIRED_FIELD)

        env = EnvironmentQuery.get_in_project_by_name(env_name, project)
        env_flag = EnvironmentFlagQuery.get_or_create(flag, env)
        return EnvironmentFlagService().toggle(env_flag, user)

    # ------------------------------------------------------------------
    # Version history & rollback
    # ------------------------------------------------------------------

    def list_versions(self, project_key: str, key: str, user):
        flag = self._flag(project_key, user, key)
        return FlagVersionQuery.list_for_flag(flag)

    def get_version(self, project_key: str, key: str, user, version_no: int) -> FlagVersion:
        flag = self._flag(project_key, user, key)
        return FlagVersionQuery.get(flag, version_no)

    def rollback(self, project_key: str, key: str, user, version_no: int) -> FeatureFlag:
        """Restore a flag's config to the snapshot in version `version_no`.

        Append-only: the live flag is mutated but a *new* version
        (``change_action=rollback``) is recorded, so history is never rewritten.
        Variation references that no longer exist are dropped to None.
        """
        flag = self._flag(project_key, user, key, write=True)
        self._assert_active(flag)

        version = FlagVersionQuery.get(flag, version_no)

        old_snapshot = AuditService.snapshot(flag)
        self._apply_config(flag, version.snapshot)
        FlagQuery.save(flag)
        self.invalidate_flag_caches(flag)

        self._record_version(
            flag,
            user,
            FlagVersion.ChangeAction.ROLLBACK,
            source_version_no=version_no,
        )
        AuditService.log(
            user=user,
            action=AuditService.ROLLBACK,
            entity=flag,
            old_value=old_snapshot,
            new_value=AuditService.snapshot(flag),
        )
        return flag

    # ------------------------------------------------------------------
    # Variation management
    # ------------------------------------------------------------------

    def list_variations(self, project_key: str, key: str, user):
        flag = self._flag(project_key, user, key)
        return VariationQuery.list_for_flag(flag)

    def create_variation(self, project_key: str, key: str, user, name: str, value_type: str, value):
        flag = self._flag(project_key, user, key, write=True)
        variation = VariationQuery.create(
            flag=flag, name=name, value_type=value_type, value=value
        )
        self.invalidate_flag_caches(flag)
        AuditService.log(
            user=user,
            action=AuditService.CREATE,
            entity=variation,
            old_value=None,
            new_value=AuditService.snapshot(variation),
        )
        return variation

    def update_variation(self, project_key: str, key: str, user, variation_id, **kwargs):
        flag = self._flag(project_key, user, key, write=True)
        variation = VariationQuery.get_for_flag(flag, variation_id)
        old_snapshot = AuditService.snapshot(variation)
        for attr, value in kwargs.items():
            setattr(variation, attr, value)
        VariationQuery.save(variation)
        self.invalidate_flag_caches(flag)
        AuditService.log(
            user=user,
            action=AuditService.UPDATE,
            entity=variation,
            old_value=old_snapshot,
            new_value=AuditService.snapshot(variation),
        )
        return variation

    def delete_variation(self, project_key: str, key: str, user, variation_id) -> None:
        flag = self._flag(project_key, user, key, write=True)
        variation = VariationQuery.get_for_flag(flag, variation_id)
        old_snapshot = AuditService.snapshot(variation)
        VariationQuery.delete(variation)
        self.invalidate_flag_caches(flag)

        # Django clears the pk on delete; restore it so the audit row keeps a
        # usable entity_id (same pattern as delete_flag).
        AuditService.log_delete(
            user=user, entity=variation, old_value=old_snapshot
        )

    # ------------------------------------------------------------------
    # Individual user targeting
    # ------------------------------------------------------------------

    def list_targets(self, project_key: str, key: str, user):
        flag = self._flag(project_key, user, key)
        return FlagTargetQuery.list_for_flag(flag)

    def set_target(self, project_key: str, key: str, user, user_key: str, variation_id):
        """Pin one user to a variation, overriding rules and rollout for them.

        Idempotent: re-targeting an already-targeted user moves them rather
        than erroring, so a dashboard can PUT the desired state blindly.
        """
        flag = self._flag(project_key, user, key, write=True)
        self._assert_active(flag)
        variation = VariationQuery.get_for_flag(flag, variation_id)

        existing = FlagTargetQuery.find(flag, user_key)
        old_snapshot = AuditService.snapshot(existing) if existing else None

        target, created = FlagTargetQuery.upsert(flag, user_key, variation)
        self.invalidate_flag_caches(flag)

        AuditService.log(
            user=user,
            action=AuditService.CREATE if created else AuditService.UPDATE,
            entity=target,
            old_value=old_snapshot,
            new_value=AuditService.snapshot(target),
        )
        return target, created

    def remove_target(self, project_key: str, key: str, user, user_key: str) -> None:
        flag = self._flag(project_key, user, key, write=True)
        self._assert_active(flag)
        target = FlagTargetQuery.get_for_flag(flag, user_key)

        old_snapshot = AuditService.snapshot(target)
        FlagTargetQuery.delete(target)
        self.invalidate_flag_caches(flag)

        # Django clears the pk on delete; restore it so the audit row keeps a
        # usable entity_id (same pattern as delete_flag).
        AuditService.log_delete(
            user=user, entity=target, old_value=old_snapshot
        )

    # ------------------------------------------------------------------
    # Prerequisite flags
    # ------------------------------------------------------------------

    def list_prerequisites(self, project_key: str, key: str, user):
        flag = self._flag(project_key, user, key)
        return FlagPrerequisiteQuery.list_for_flag(flag)

    def add_prerequisite(
        self, project_key: str, key: str, user, prerequisite_key: str, variation_id
    ):
        """Gate `key` behind `prerequisite_key` serving a specific variation.

        Rejects anything that would make the graph unusable: a flag gating
        itself, a prerequisite outside this project, a variation that is not
        the prerequisite's own, and any edge that would close a cycle.
        """
        flag = self._flag(project_key, user, key, write=True)
        self._assert_active(flag)

        if prerequisite_key == key:
            raise APIError(Error.CIRCULAR_PREREQUISITE, extra=[key])

        # Project-scoped lookup: a flag in another project is simply not found.
        prerequisite_flag = FlagQuery.get_in_project(prerequisite_key, flag.project)
        self._assert_active(prerequisite_flag)

        # The required variation must belong to the PREREQUISITE, not to the
        # flag being gated — that mix-up would otherwise create a gate that can
        # never be satisfied.
        variation = VariationQuery.get_for_flag(prerequisite_flag, variation_id)

        # Adding flag -> prerequisite closes a cycle exactly when the
        # prerequisite can already reach flag.
        path = FlagPrerequisiteQuery.reaches(prerequisite_flag, flag.id)
        if path:
            raise APIError(
                Error.CIRCULAR_PREREQUISITE, extra=[" -> ".join([flag.key] + path)]
            )

        obj, created = FlagPrerequisiteQuery.upsert(flag, prerequisite_flag, variation)
        self.invalidate_flag_caches(flag)

        AuditService.log(
            user=user,
            action=AuditService.CREATE if created else AuditService.UPDATE,
            entity=obj,
            old_value=None,
            new_value=AuditService.snapshot(obj),
        )
        return obj, created

    def remove_prerequisite(self, project_key: str, key: str, user, prerequisite_key: str) -> None:
        flag = self._flag(project_key, user, key, write=True)
        prerequisite = FlagPrerequisiteQuery.get_for_flag(flag, prerequisite_key)

        old_snapshot = AuditService.snapshot(prerequisite)
        FlagPrerequisiteQuery.delete(prerequisite)
        self.invalidate_flag_caches(flag)

        AuditService.log_delete(
            user=user, entity=prerequisite, old_value=old_snapshot
        )

    # ------------------------------------------------------------------
    # Data repair
    # ------------------------------------------------------------------

    def clear_foreign_variation_refs(self, apply: bool = False) -> list:
        """Find — and with `apply`, clear — variation references that point at
        another flag's variation.

        Only rows written before the write paths checked ownership can hold
        one, and the engine already refuses to serve them (`_variation_dict`).
        Clearing them fixes what the dashboard shows and what a rollback would
        snapshot. Returns one finding per reference; values are never included,
        since a foreign value is exactly what must not be copied anywhere else.

        Runs as the system (``user=None``) — every change is still audited and,
        for flags, versioned.
        """
        from apps.rules.queries import RuleQuery

        findings = []
        # Collect what was touched and invalidate once, after the block. The
        # chokepoint defers to COMMIT either way (ADR 0020).
        touched = {}
        with transaction.atomic():
            for flag in FlagQuery.with_foreign_variations():
                fields = [
                    field for field in ("off_variation", "fallthrough_variation")
                    if getattr(flag, f"{field}_id") is not None
                    and getattr(flag, field).flag_id != flag.id
                ]
                findings += [
                    self._finding("flag", flag.id, flag.id, field, getattr(flag, field))
                    for field in fields
                ]
                if apply:
                    old_snapshot = AuditService.snapshot(flag)
                    for field in fields:
                        setattr(flag, field, None)
                    FlagQuery.save(flag, update_fields=[*fields, "updated_at"])
                    touched[flag.id] = flag
                    self._record_version(flag, None, FlagVersion.ChangeAction.UPDATE)
                    AuditService.log(
                        user=None,
                        action=AuditService.UPDATE,
                        entity=flag,
                        old_value=old_snapshot,
                        new_value=AuditService.snapshot(flag),
                    )

            for rule in RuleQuery.with_foreign_serve_variation():
                findings.append(self._finding(
                    "rule", rule.id, rule.flag_id, "serve_variation", rule.serve_variation
                ))
                if apply:
                    old_snapshot = AuditService.snapshot(rule)
                    rule.serve_variation = None
                    RuleQuery.save(rule, update_fields=["serve_variation", "updated_at"])
                    touched[rule.flag_id] = rule.flag
                    AuditService.log(
                        user=None,
                        action=AuditService.UPDATE,
                        entity=rule,
                        old_value=old_snapshot,
                        new_value=AuditService.snapshot(rule),
                    )
        self.invalidate_many_flag_caches(touched.values())
        return findings

    @staticmethod
    def _finding(entity: str, entity_id: int, flag_id: int, field: str, variation) -> dict:
        return {
            "entity": entity,
            "id": entity_id,
            "flag_id": flag_id,
            "field": field,
            "variation_id": variation.id,
            "variation_flag_id": variation.flag_id,
        }

    @staticmethod
    def _assert_not_a_prerequisite(flag: FeatureFlag) -> None:
        """Refuse to remove a flag other flags are gated behind.

        Letting it go would silently switch every dependent off (they fail
        closed when a gate is unreachable), which is a surprising way to learn
        about a dependency.
        """
        dependent = FlagPrerequisiteQuery.dependents_of(flag).first()
        if dependent is not None:
            raise APIError(Error.FLAG_IS_PREREQUISITE, extra=[dependent.key])

    # ------------------------------------------------------------------
    # Internal helpers (pure logic — no ORM)
    # ------------------------------------------------------------------

    # Flag config fields captured in a version snapshot and restored on rollback.
    _CONFIG_FIELDS = (
        "name",
        "description",
        "is_enabled",
        "rollout_percentage",
        "client_side_available",
        "flag_type",
        "off_variation_id",
        "fallthrough_variation_id",
    )

    @staticmethod
    def _assert_active(flag: FeatureFlag) -> None:
        if flag.is_archived:
            raise APIError(Error.FLAG_ARCHIVED)

    @staticmethod
    def _assert_variations_belong(flag_id, kwargs: dict) -> None:
        """A flag's off/fallthrough variation must be one of its own variations.

        `flag_id` is None on create, where no variation can qualify.
        """
        for field in ("off_variation", "fallthrough_variation"):
            variation = kwargs.get(field)
            if variation is not None and variation.flag_id != flag_id:
                raise APIError(Error.VARIATION_NOT_IN_FLAG, extra=["Variation"])

    @classmethod
    def _snapshot_config(cls, flag: FeatureFlag) -> dict:
        """Return the JSON-serialisable, restorable config of `flag`."""
        return {field: getattr(flag, field) for field in cls._CONFIG_FIELDS}

    @classmethod
    def _apply_config(cls, flag: FeatureFlag, snapshot: dict) -> None:
        """Write a snapshot back onto `flag` (does not save).

        Variation FKs are only restored if the referenced variation still
        belongs to this flag; otherwise they are cleared so rollback can never
        point a flag at a deleted or foreign variation.
        """
        valid_variation_ids = VariationQuery.ids_for_flag(flag)
        for field in cls._CONFIG_FIELDS:
            if field not in snapshot:
                continue
            value = snapshot[field]
            if field in ("off_variation_id", "fallthrough_variation_id"):
                value = value if value in valid_variation_ids else None
            setattr(flag, field, value)

    def _record_version(
        self,
        flag: FeatureFlag,
        user,
        change_action: str,
        source_version_no: int = None,
    ) -> FlagVersion:
        return FlagVersionQuery.create_next(
            flag=flag,
            snapshot=self._snapshot_config(flag),
            change_action=change_action,
            changed_by=user,
            source_version_no=source_version_no,
        )

    def _create_boolean_variations(self, flag: FeatureFlag) -> None:
        true_var = VariationQuery.create(
            flag=flag, name="true", value_type="boolean", value=True
        )
        false_var = VariationQuery.create(
            flag=flag, name="false", value_type="boolean", value=False
        )
        flag.fallthrough_variation = true_var
        flag.off_variation = false_var
        FlagQuery.save(flag, update_fields=["fallthrough_variation", "off_variation"])

    @classmethod
    def invalidate_many_flag_caches(cls, flags) -> None:
        """Invalidate several flags' cached copies using one env lookup total.

        Used by segment mutations, which fan out over every flag whose rules
        reference the edited segment. Generations are per environment, so the
        fan-out costs one advance per environment however many flags it hits.
        """
        flags = list(flags)
        if not flags:
            return
        env_ids_by_flag = FlagQuery.env_ids_by_flag(flags)
        project_by_flag = {flag.id: flag.project_id for flag in flags}
        envs = {
            (project_by_flag[flag_id], env_id)
            for flag_id, env_ids in env_ids_by_flag.items()
            for env_id in env_ids
        }
        cls._advance_and_bump(envs)

    @classmethod
    def invalidate_flag_caches(cls, flag: FeatureFlag) -> None:
        """Invalidate every environment's cached copy of `flag`.

        Public because rule mutations live outside this service but change the
        flag's cached targeting config.
        """
        cls._invalidate_env_caches(flag.project_id, FlagQuery.env_ids_for(flag))

    @classmethod
    def _invalidate_env_caches(cls, project_id: int, env_ids) -> None:
        """Invalidate these environments' cached payloads and advance their versions."""
        cls._advance_and_bump({(project_id, env_id) for env_id in env_ids})

    _PENDING_ATTR = "_ff_pending_invalidations"

    @classmethod
    def _advance_and_bump(cls, envs) -> None:
        """THE invalidation chokepoint: `{(project_id, env_id), ...}`.

        Safe to call anywhere, inside `transaction.atomic()` or not: it defers
        the work to COMMIT (ADR 0020). Callers resolve env ids eagerly, inside
        their transaction — `delete_flag` must, because the cascade removes
        the rows that say which environments held the flag.

        The envs join a pending set on the DB connection, and a flush is
        registered with `on_commit` on every call. Each flush drains the
        whole set, so the first one after a COMMIT does all the work and the
        rest are no-ops: one advance and one bump per environment per
        transaction. Registering every time, rather than once behind a flag,
        is what survives a savepoint rollback — that discards only the
        savepoint's own callbacks, and any registered outside it still runs.

        Outside a transaction `on_commit` runs the flush at once. On rollback
        it never runs; the envs stay pending and the next flush on this
        connection advances them too (a spare cache miss, never a stale serve).

        Assumes the default database alias: the pending set and `on_commit`
        both use the default connection.
        """
        envs = set(envs)
        if not envs:
            return
        connection = transaction.get_connection()
        pending = getattr(connection, cls._PENDING_ATTR, None)
        if pending is None:
            pending = set()
            setattr(connection, cls._PENDING_ATTR, pending)
        pending |= envs
        transaction.on_commit(cls._flush_pending_invalidations)

    @classmethod
    def _flush_pending_invalidations(cls) -> None:
        """Advance, then bump, every pending environment. Runs after COMMIT.

        Order matters, and it is decided only here:

        1. The writes are committed (`on_commit` guarantees it).
        2. Advance each environment's cache generation. Readers from here on
           miss and load the committed rows.
        3. Bump `config_version`. A config poll that sees the new version is
           now guaranteed to read the new generation, so the payload cached
           under that version cannot be built from stale entries.

        Swap 2 and 3 and a poll between them caches pre-write content under
        the post-write version, which the SDK's ETag then pins.

        The set is cleared only after both steps succeed: if Redis or the bump
        fails, the envs stay pending and the next invalidating commit on this
        connection retries them.
        """
        from apps.environment.queries import EnvironmentQuery
        from apps.evaluation.services import FlagEvaluationService

        pending = getattr(transaction.get_connection(), cls._PENDING_ATTR, None)
        if not pending:
            return
        envs = set(pending)
        for project_id, env_id in envs:
            FlagEvaluationService.advance_generation(project_id, env_id)
        EnvironmentQuery.bump_config_versions({env_id for _, env_id in envs})
        pending.difference_update(envs)
