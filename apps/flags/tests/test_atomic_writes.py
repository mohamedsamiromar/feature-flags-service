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


class _Boom(Exception):
    pass


def _state(environment):
    environment.refresh_from_db(fields=["config_version"])
    generation = FlagEvaluationService._current_generation(
        environment.project_id, environment.id
    )
    return generation, environment.config_version


@pytest.mark.django_db
class TestDeferredInvalidation:
    def test_nothing_moves_until_commit(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = _state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                FlagService.invalidate_flag_caches(flag)
                assert _state(environment) == before
            # The block exited, but the test's outer transaction has not committed.
            assert _state(environment) == before
        generation, version = _state(environment)
        assert (generation, version) == (before[0] + 1, before[1] + 1)

    def test_rollback_advances_nothing(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = _state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with pytest.raises(_Boom):
                with transaction.atomic():
                    FlagService.invalidate_flag_caches(flag)
                    raise _Boom
        assert callbacks == []
        assert _state(environment) == before

    def test_one_advance_and_one_bump_per_environment(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = _state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                FlagService.invalidate_flag_caches(flag)
                FlagService.invalidate_flag_caches(flag)
        assert _state(environment) == (before[0] + 1, before[1] + 1)

    def test_savepoint_rollback_keeps_the_outer_flush(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = _state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                with pytest.raises(_Boom):
                    with transaction.atomic():
                        FlagService.invalidate_flag_caches(flag)
                        raise _Boom
                FlagService.invalidate_flag_caches(flag)
        assert _state(environment) == (before[0] + 1, before[1] + 1)

    def test_update_state_defers(
        self, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        """`update_state` is one write, so it is never wrapped, but it still
        reaches the chokepoint and must not advance inside a caller's block."""
        before = _state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                EnvironmentFlagService().update_state(
                    environment_flag, {"rollout_percentage": 40}
                )
                assert _state(environment) == before
        assert _state(environment) == (before[0] + 1, before[1] + 1)

    def test_failed_flush_keeps_the_set_for_the_next_commit(
        self, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        """A flush that raises (Redis down) keeps its envs pending, and the next
        invalidating commit on the connection advances and bumps them."""
        from unittest import mock

        from django.db import connection

        from conftest import EnvironmentFactory

        other = EnvironmentFactory(project=environment.project, name="staging")
        before = _state(environment)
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
            assert _state(environment) == before

            # The next invalidating commit touches only `other`, yet drains both.
            with django_capture_on_commit_callbacks(execute=True):
                FlagService._advance_and_bump({(other.project_id, other.id)})

        assert not pending
        assert _state(environment) == (before[0] + 1, before[1] + 1)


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

        before = _state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(AuditService, "log_delete", side_effect=_Boom):
                with pytest.raises(_Boom):
                    FlagService().delete_flag(flag.project.key, flag.key, user)

        assert FeatureFlag.objects.filter(pk=flag.pk).exists()
        assert callbacks == []
        assert _state(environment) == before

    def test_success_invalidates_the_environment_that_held_the_flag(
        self, user, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        """Env ids are resolved before the cascade; resolved in the flush,
        they would find no EnvironmentFlag rows and advance nothing."""
        before = _state(environment)
        with django_capture_on_commit_callbacks(execute=True):
            FlagService().delete_flag(flag.project.key, flag.key, user)
        assert _state(environment) == (before[0] + 1, before[1] + 1)
