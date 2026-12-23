"""Organization writes are all or nothing (issue #14, ADR 0020)."""

from unittest.mock import patch

import pytest

from apps.audit.models import AuditLog
from apps.audit.services import AuditService
from apps.organizations.models import Membership, Organization
from apps.organizations.services import OrganizationService


@pytest.mark.django_db
class TestCreateOrganizationIsAtomic:
    def test_failed_membership_audit_leaves_no_org_or_membership(self, user):
        """Both audits are CREATE entries, so the failure is picked by entity:
        the org's audit succeeds, then the membership's raises."""
        original_log = AuditService.log

        def fail_on_membership(*args, **kwargs):
            if isinstance(kwargs["entity"], Membership):
                raise RuntimeError("audit down")
            return original_log(*args, **kwargs)

        with patch.object(AuditService, "log", side_effect=fail_on_membership):
            with pytest.raises(RuntimeError):
                OrganizationService().create(user, name="Acme", slug="acme")

        assert not Organization.objects.filter(slug="acme").exists()
        assert not Membership.objects.filter(user=user).exists()
        assert not AuditLog.objects.filter(entity_type="organization").exists()
