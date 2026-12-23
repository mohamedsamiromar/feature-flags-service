"""Invalidation is deferred to COMMIT, once per transaction (issue #14, ADR 0020).

`FlagService._advance_and_bump` registers a flush with `transaction.on_commit` on
every call, and each flush drains the whole pending set. So:

- inside `atomic()`, nothing is advanced or bumped until the outermost COMMIT;
- a rollback advances nothing;
- one transaction gives one advance and one bump per environment, however many
  invalidations it made;
- a savepoint rollback discards only its own callbacks, so the outer
  transaction's flush still runs.

Under plain `django_db` the whole test is one transaction that is never
committed, so these tests drive the callbacks with
`django_capture_on_commit_callbacks`.
"""

import pytest
from django.db import transaction

from apps.environment.services import EnvironmentFlagService
from apps.evaluation.services import FlagEvaluationService
from apps.flags.services import FlagService
from conftest import invalidation_state


class _Boom(Exception):
    pass


@pytest.mark.django_db
class TestDeferredInvalidation:
    def test_nothing_moves_until_commit(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                FlagService.invalidate_flag_caches(flag)
                assert invalidation_state(environment) == before
            # The block exited, but the test's outer transaction has not committed.
            assert invalidation_state(environment) == before
        generation, version = invalidation_state(environment)
        assert (generation, version) == (before[0] + 1, before[1] + 1)

    def test_rollback_advances_nothing(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with pytest.raises(_Boom):
                with transaction.atomic():
                    FlagService.invalidate_flag_caches(flag)
                    raise _Boom
        assert callbacks == []
        assert invalidation_state(environment) == before

    def test_one_advance_and_one_bump_per_environment(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                FlagService.invalidate_flag_caches(flag)
                FlagService.invalidate_flag_caches(flag)
        assert invalidation_state(environment) == (before[0] + 1, before[1] + 1)

    def test_savepoint_rollback_keeps_the_outer_flush(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                with pytest.raises(_Boom):
                    with transaction.atomic():
                        FlagService.invalidate_flag_caches(flag)
                        raise _Boom
                FlagService.invalidate_flag_caches(flag)
        assert invalidation_state(environment) == (before[0] + 1, before[1] + 1)

    def test_update_state_defers(
        self, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        """`update_state` is one write, so it is never wrapped, but it still
        reaches the chokepoint and must not advance inside a caller's block."""
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                EnvironmentFlagService().update_state(
                    environment_flag, {"rollout_percentage": 40}
                )
                assert invalidation_state(environment) == before
        assert invalidation_state(environment) == (before[0] + 1, before[1] + 1)

    def test_failed_flush_keeps_the_set_for_the_next_commit(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        """A flush that raises (Redis down) keeps its envs pending, and the next
        invalidating commit on the connection advances and bumps them."""
        from unittest import mock

        from django.db import connection

        from conftest import EnvironmentFactory

        other = EnvironmentFactory(project=environment.project, name="staging")
        before = invalidation_state(environment)
        real_advance = FlagEvaluationService.advance_generation
        calls = {"n": 0}

        def advance_failing_once(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _Boom
            return real_advance(*args, **kwargs)

        with mock.patch.object(
            FlagEvaluationService, "advance_generation", side_effect=advance_failing_once
        ):
            with pytest.raises(_Boom):
                with django_capture_on_commit_callbacks(execute=True):
                    FlagService.invalidate_flag_caches(flag)
            pending = getattr(connection, FlagService._PENDING_ATTR)
            assert (environment.project_id, environment.id) in pending
            assert invalidation_state(environment) == before

            # The next invalidating commit touches only `other`, yet drains both.
            with django_capture_on_commit_callbacks(execute=True):
                FlagService._advance_and_bump({(other.project_id, other.id)})

        assert not pending
        assert invalidation_state(environment) == (before[0] + 1, before[1] + 1)


# ---------------------------------------------------------------------------
# Wrapped writes: all or nothing
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestCreateFlagIsAtomic:
    def test_failed_audit_leaves_no_flag_variation_or_version(self, user, project):
        from unittest.mock import patch

        from apps.audit.services import AuditService
        from apps.flags.models import FeatureFlag, FlagVersion, Variation

        with patch.object(AuditService, "log", side_effect=_Boom):
            with pytest.raises(_Boom):
                FlagService().create_flag(project.key, user, name="Orphan", key="orphan")

        assert not FeatureFlag.objects.filter(project=project, key="orphan").exists()
        assert not Variation.objects.filter(flag__key="orphan").exists()
        assert not FlagVersion.objects.filter(flag__key="orphan").exists()


@pytest.mark.django_db
class TestDeleteFlagIsAtomic:
    def test_failed_audit_keeps_the_flag_and_invalidates_nothing(
        self, user, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        from unittest.mock import patch

        from apps.audit.services import AuditService
        from apps.flags.models import FeatureFlag

        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(AuditService, "log_delete", side_effect=_Boom):
                with pytest.raises(_Boom):
                    FlagService().delete_flag(flag.project.key, flag.key, user)

        assert FeatureFlag.objects.filter(pk=flag.pk).exists()
        assert callbacks == []
        assert invalidation_state(environment) == before

    def test_success_invalidates_the_environment_that_held_the_flag(
        self, user, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        """Env ids are resolved before the cascade; resolved in the flush,
        they would find no EnvironmentFlag rows and advance nothing."""
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            FlagService().delete_flag(flag.project.key, flag.key, user)
        assert invalidation_state(environment) == (before[0] + 1, before[1] + 1)


@pytest.mark.django_db
class TestUpdateFlagIsAtomic:
    def test_failed_version_keeps_the_old_config_and_invalidates_nothing(
        self, user, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        from unittest.mock import patch

        from apps.flags.queries import FlagVersionQuery

        old_name = flag.name
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(FlagVersionQuery, "create_next", side_effect=_Boom):
                with pytest.raises(_Boom):
                    FlagService().update_flag(
                        flag.project.key, flag.key, user, name="Renamed"
                    )

        flag.refresh_from_db()
        assert flag.name == old_name
        assert callbacks == []
        assert invalidation_state(environment) == before


@pytest.mark.django_db
class TestRollbackIsAtomic:
    def test_failed_audit_keeps_the_config_and_adds_no_version(
        self, user, project, environment, django_capture_on_commit_callbacks
    ):
        from unittest.mock import patch

        from apps.audit.services import AuditService
        from apps.flags.models import FlagVersion
        from conftest import EnvironmentFlagFactory

        service = FlagService()
        flag = service.create_flag(project.key, user, name="First", key="rolled")
        service.update_flag(project.key, flag.key, user, name="Second")
        # Without this row there is nothing to invalidate, and the callback
        # assertion below would pass on an unwrapped method.
        EnvironmentFlagFactory(feature_flag=flag, environment=environment)

        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(AuditService, "log", side_effect=_Boom):
                with pytest.raises(_Boom):
                    service.rollback(project.key, flag.key, user, version_no=1)

        flag.refresh_from_db()
        assert flag.name == "Second"
        assert FlagVersion.objects.filter(flag=flag).count() == 2
        assert callbacks == []
        assert invalidation_state(environment) == before


@pytest.mark.django_db
class TestToggleEnvironmentIsAtomic:
    """The first toggle writes twice: it creates the EnvironmentFlag, then
    `EnvironmentFlagService.toggle` flips and audits it."""

    def test_failed_audit_leaves_no_environment_flag(
        self, user, flag, environment, django_capture_on_commit_callbacks
    ):
        from unittest.mock import patch

        from apps.audit.services import AuditService
        from apps.environment.models import EnvironmentFlag

        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(AuditService, "log", side_effect=_Boom):
                with pytest.raises(_Boom):
                    FlagService().toggle_environment(
                        flag.project.key, flag.key, user, environment.name
                    )

        assert not EnvironmentFlag.objects.filter(
            feature_flag=flag, environment=environment
        ).exists()
        assert callbacks == []
        assert invalidation_state(environment) == before

    def test_success_flushes_once_after_the_outer_commit(
        self, user, flag, environment, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            FlagService().toggle_environment(
                flag.project.key, flag.key, user, environment.name
            )
            assert invalidation_state(environment) == before
        assert invalidation_state(environment) == (before[0] + 1, before[1] + 1)
