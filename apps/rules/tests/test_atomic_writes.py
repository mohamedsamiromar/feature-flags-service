"""Rule writes are all or nothing (issue #14, ADR 0020)."""

from unittest.mock import patch

import pytest

from apps.audit.services import AuditService
from apps.rules.models import Rule
from apps.rules.services import RuleService
from conftest import invalidation_state


@pytest.mark.django_db
class TestCreateRuleIsAtomic:
    # `environment_flag` matters: without an EnvironmentFlag there is nothing to
    # invalidate, and the callback assertion would pass on an unwrapped method.
    def test_failed_audit_leaves_no_rule_and_invalidates_nothing(
        self, user, flag, environment, environment_flag, django_capture_on_commit_callbacks
    ):
        before = invalidation_state(environment)
        with django_capture_on_commit_callbacks() as callbacks:
            with patch.object(AuditService, "log", side_effect=RuntimeError):
                with pytest.raises(RuntimeError):
                    RuleService().create(
                        user,
                        {"flag": flag, "attribute": "plan", "operator": "eq", "value": "pro"},
                    )

        assert not Rule.objects.filter(flag=flag).exists()
        assert callbacks == []
        assert invalidation_state(environment) == before
