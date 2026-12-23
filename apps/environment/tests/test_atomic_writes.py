"""Environment writes are all or nothing (issue #14, ADR 0020).

A rollback does not restore the instance passed to the service, so every test
re-reads the row before asserting on it.
"""

from unittest.mock import patch

import pytest

from apps.audit.services import AuditService
from apps.environment.services import EnvironmentFlagService, SecureModeService
from conftest import invalidation_state


@pytest.mark.django_db
class TestToggleIsAtomic:
    def test_failed_audit_keeps_the_switch_and_invalidates_nothing(
        self, user, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(AuditService, "log", side_effect=RuntimeError):
                with pytest.raises(RuntimeError):
                    EnvironmentFlagService().toggle(environment_flag, user)

        environment_flag.refresh_from_db()
        assert environment_flag.is_enabled is True
        assert callbacks == []
        assert invalidation_state(environment) == before


@pytest.mark.django_db
class TestSecureModeIsAtomic:
    def test_failed_audit_leaves_secure_mode_off_with_no_secret(self, user, environment):
        with patch.object(AuditService, "log", side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                SecureModeService().set_enabled(environment, user, True)

        environment.refresh_from_db()
        assert environment.secure_mode is False
        assert not environment.secure_mode_secret

    def test_failed_audit_keeps_the_old_secret_on_rotate(self, user, environment):
        """A new secret with no audit entry would break every hash already
        issued, with nothing to show why."""
        SecureModeService().set_enabled(environment, user, True)
        old_secret = environment.secure_mode_secret

        with patch.object(AuditService, "log", side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                SecureModeService().rotate(environment, user)

        environment.refresh_from_db()
        assert environment.secure_mode is True
        assert environment.secure_mode_secret == old_secret
