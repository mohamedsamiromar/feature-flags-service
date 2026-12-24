"""
Prerequisite flags — a flag evaluates normally only while its prerequisite is
serving a required variation for the same user.

The two things worth being careful about are cycles (rejected at write time,
capped at evaluation time) and failing closed: a dependent that cannot confirm
its gate must stay off rather than guess its way open.
"""

import pytest
from django.db.models import RestrictedError
from rest_framework.test import APIClient

from apps.audit.models import AuditLog
from apps.core.errors import APIError
from apps.evaluation.services import FlagEvaluationService
from apps.flags.models import FlagPrerequisite, FlagTarget, Variation
from apps.flags.queries import FlagQuery, VariationQuery
from apps.flags.services import FlagService
from apps.organizations.models import Role
from conftest import (
    EnvironmentFlagFactory,
    FeatureFlagFactory,
    MembershipFactory,
    UserFactory,
    VariationFactory,
    invalidation_state,
    personal_project_for,
)

_service = FlagService()


def _wire(flag, environment, enabled=True, rollout=100):
    """Give a flag on/off variations and a per-env state."""
    on = VariationFactory(flag=flag, name="on", value_type="boolean", value=True)
    off = VariationFactory(flag=flag, name="off", value_type="boolean", value=False)
    flag.fallthrough_variation, flag.off_variation = on, off
    flag.save(update_fields=["fallthrough_variation", "off_variation"])
    EnvironmentFlagFactory(
        feature_flag=flag, environment=environment,
        is_enabled=enabled, rollout_percentage=rollout,
    )
    return on, off


@pytest.fixture
def gated(user, project, environment, flag):
    """`flag` (dependent) gated behind `parent` serving its `on` variation."""
    parent = FeatureFlagFactory(project=project, key="parent-flag")
    parent_on, parent_off = _wire(parent, environment)
    _wire(flag, environment)
    _service.add_prerequisite(
        project_key=project.key, key=flag.key, user=user,
        prerequisite_key=parent.key, variation_id=parent_on.id,
    )
    return flag, parent, parent_on, parent_off


def _evaluate(flag, environment, user_id="alice", **attrs):
    return FlagEvaluationService().evaluate(
        flag_key=flag.key, project_id=flag.project_id,
        user_context={"user_id": user_id, **attrs}, env_id=environment.id,
    ).result


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPrerequisiteGate:
    def test_met_prerequisite_lets_the_flag_through(self, gated, environment):
        flag, *_ = gated
        assert _evaluate(flag, environment) is True

    def test_prerequisite_off_closes_the_gate(self, user, project, gated, environment):
        flag, parent, *_ = gated
        _service.toggle_environment(
            project_key=project.key, key=parent.key, user=user, env_name=environment.name
        )
        assert _evaluate(parent, environment) is False
        assert _evaluate(flag, environment) is False

    def test_prerequisite_serving_another_variation_closes_the_gate(
        self, user, project, environment, flag
    ):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, parent_off = _wire(parent, environment)
        _wire(flag, environment)
        # Require the OFF variation while the parent is serving ON.
        _service.add_prerequisite(
            project_key=project.key, key=flag.key, user=user,
            prerequisite_key=parent.key, variation_id=parent_off.id,
        )
        assert _evaluate(parent, environment) is True
        assert _evaluate(flag, environment) is False

    def test_gate_applies_before_individual_targeting(self, user, project, gated, environment):
        """An explicitly targeted user still does not get a gated-off flag."""
        flag, parent, parent_on, _ = gated
        _service.toggle_environment(
            project_key=project.key, key=parent.key, user=user, env_name=environment.name
        )
        target_variation = flag.variations.get(name="on")
        _service.set_target(
            project_key=project.key, key=flag.key, user=user,
            user_key="alice", variation_id=target_variation.id,
        )
        assert _evaluate(flag, environment, user_id="alice") is False

    def test_a_flag_with_no_prerequisites_is_unaffected(self, environment, flag):
        _wire(flag, environment)
        assert _evaluate(flag, environment) is True

    def test_chain_of_three_requires_the_whole_chain(self, user, project, environment, django_capture_on_commit_callbacks):
        a = FeatureFlagFactory(project=project, key="chain-a")
        b = FeatureFlagFactory(project=project, key="chain-b")
        c = FeatureFlagFactory(project=project, key="chain-c")
        a_on, _ = _wire(a, environment)
        b_on, _ = _wire(b, environment)
        _wire(c, environment)
        # c requires b, b requires a
        with django_capture_on_commit_callbacks(execute=True):
            _service.add_prerequisite(
                project_key=project.key, key=b.key, user=user,
                prerequisite_key=a.key, variation_id=a_on.id,
            )
            _service.add_prerequisite(
                project_key=project.key, key=c.key, user=user,
                prerequisite_key=b.key, variation_id=b_on.id,
            )
        assert _evaluate(c, environment) is True

        # Break the root of the chain; the far end must close.
        with django_capture_on_commit_callbacks(execute=True):
            _service.toggle_environment(
                project_key=project.key, key=a.key, user=user, env_name=environment.name
            )
        assert _evaluate(c, environment) is False


# ---------------------------------------------------------------------------
# Cycles
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestCycleRejection:
    def test_flag_cannot_require_itself(self, user, project, environment, flag):
        on, _ = _wire(flag, environment)
        with pytest.raises(APIError):
            _service.add_prerequisite(
                project_key=project.key, key=flag.key, user=user,
                prerequisite_key=flag.key, variation_id=on.id,
            )

    def test_direct_two_flag_cycle_is_rejected(self, user, project, environment, flag):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, _ = _wire(parent, environment)
        flag_on, _ = _wire(flag, environment)
        _service.add_prerequisite(
            project_key=project.key, key=flag.key, user=user,
            prerequisite_key=parent.key, variation_id=parent_on.id,
        )
        # parent -> flag would close the loop
        with pytest.raises(APIError):
            _service.add_prerequisite(
                project_key=project.key, key=parent.key, user=user,
                prerequisite_key=flag.key, variation_id=flag_on.id,
            )

    def test_indirect_three_flag_cycle_is_rejected(self, user, project, environment):
        a = FeatureFlagFactory(project=project, key="cyc-a")
        b = FeatureFlagFactory(project=project, key="cyc-b")
        c = FeatureFlagFactory(project=project, key="cyc-c")
        a_on, _ = _wire(a, environment)
        b_on, _ = _wire(b, environment)
        c_on, _ = _wire(c, environment)
        _service.add_prerequisite(
            project_key=project.key, key=b.key, user=user,
            prerequisite_key=a.key, variation_id=a_on.id,
        )
        _service.add_prerequisite(
            project_key=project.key, key=c.key, user=user,
            prerequisite_key=b.key, variation_id=b_on.id,
        )
        # a -> c closes a -> c -> b -> a
        with pytest.raises(APIError):
            _service.add_prerequisite(
                project_key=project.key, key=a.key, user=user,
                prerequisite_key=c.key, variation_id=c_on.id,
            )

    def test_a_diamond_is_not_a_cycle(self, user, project, environment):
        """Two flags may share a prerequisite; only loops are forbidden."""
        root = FeatureFlagFactory(project=project, key="dia-root")
        left = FeatureFlagFactory(project=project, key="dia-left")
        right = FeatureFlagFactory(project=project, key="dia-right")
        root_on, _ = _wire(root, environment)
        _wire(left, environment)
        _wire(right, environment)
        _service.add_prerequisite(
            project_key=project.key, key=left.key, user=user,
            prerequisite_key=root.key, variation_id=root_on.id,
        )
        _service.add_prerequisite(
            project_key=project.key, key=right.key, user=user,
            prerequisite_key=root.key, variation_id=root_on.id,
        )
        assert _evaluate(left, environment) is True
        assert _evaluate(right, environment) is True

    def test_evaluation_survives_a_cycle_written_straight_to_the_db(
        self, user, project, environment, flag
    ):
        """The service rejects cycles, so this can only come from a direct DB
        write or a bad migration. Evaluation must fail closed, not hang."""
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, _ = _wire(parent, environment)
        flag_on, _ = _wire(flag, environment)
        FlagPrerequisite.objects.create(
            flag=flag, prerequisite_flag=parent, required_variation=parent_on
        )
        FlagPrerequisite.objects.create(
            flag=parent, prerequisite_flag=flag, required_variation=flag_on
        )
        assert _evaluate(flag, environment) is False
        assert _evaluate(parent, environment) is False


# ---------------------------------------------------------------------------
# Failing closed
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestFailsClosed:
    def test_prerequisite_missing_from_this_environment_closes_the_gate(
        self, user, project, environment, flag
    ):
        """The parent has no EnvironmentFlag row here, so it cannot be resolved."""
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on = VariationFactory(flag=parent, name="on", value_type="boolean", value=True)
        VariationFactory(flag=parent, name="off", value_type="boolean", value=False)
        _wire(flag, environment)
        _service.add_prerequisite(
            project_key=project.key, key=flag.key, user=user,
            prerequisite_key=parent.key, variation_id=parent_on.id,
        )
        assert _evaluate(flag, environment) is False

    def test_gate_closes_when_the_prerequisite_is_archived(
        self, user, project, gated, environment, django_capture_on_commit_callbacks
    ):
        """Archiving a gating flag is refused by the service, so this state can
        only arise from a direct DB write. The dependent must still fail closed
        rather than raise out of the SDK endpoint."""
        flag, parent, *_ = gated
        assert _evaluate(flag, environment) is True

        parent.is_archived = True
        parent.save(update_fields=["is_archived"])
        with django_capture_on_commit_callbacks(execute=True):
            _service.invalidate_flag_caches(flag)
            _service.invalidate_flag_caches(parent)

        assert _evaluate(flag, environment) is False


# ---------------------------------------------------------------------------
# Write-side guards
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPrerequisiteWriteGuards:
    def test_variation_must_belong_to_the_prerequisite(self, user, project, environment, flag):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        _wire(parent, environment)
        flag_on, _ = _wire(flag, environment)
        # Passing the DEPENDENT's variation would create an unsatisfiable gate.
        with pytest.raises(APIError):
            _service.add_prerequisite(
                project_key=project.key, key=flag.key, user=user,
                prerequisite_key=parent.key, variation_id=flag_on.id,
            )

    def test_prerequisite_from_another_project_is_invisible(self, user, project, environment, flag):
        foreign = FeatureFlagFactory()
        foreign_on = VariationFactory(flag=foreign, name="on", value_type="boolean", value=True)
        _wire(flag, environment)
        with pytest.raises(APIError):
            _service.add_prerequisite(
                project_key=project.key, key=flag.key, user=user,
                prerequisite_key=foreign.key, variation_id=foreign_on.id,
            )

    def test_cannot_archive_a_flag_that_gates_another(self, user, project, gated):
        flag, parent, *_ = gated
        with pytest.raises(APIError):
            _service.archive_flag(project_key=project.key, key=parent.key, user=user)

    def test_cannot_delete_a_flag_that_gates_another(self, user, project, gated):
        flag, parent, *_ = gated
        with pytest.raises(APIError):
            _service.delete_flag(project_key=project.key, key=parent.key, user=user)

    def test_archive_allowed_once_the_gate_is_removed(self, user, project, gated):
        flag, parent, *_ = gated
        _service.remove_prerequisite(
            project_key=project.key, key=flag.key, user=user, prerequisite_key=parent.key
        )
        archived = _service.archive_flag(project_key=project.key, key=parent.key, user=user)
        assert archived.is_archived is True

    def test_non_member_cannot_add_a_prerequisite(self, project, environment, flag):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, _ = _wire(parent, environment)
        _wire(flag, environment)
        with pytest.raises(APIError):
            _service.add_prerequisite(
                project_key=project.key, key=flag.key, user=UserFactory(),
                prerequisite_key=parent.key, variation_id=parent_on.id,
            )


# ---------------------------------------------------------------------------
# Cache + API
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPrerequisiteCacheInvalidation:
    def test_adding_a_gate_takes_effect_immediately(self, user, project, environment, flag, django_capture_on_commit_callbacks):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, parent_off = _wire(parent, environment)
        _wire(flag, environment)
        assert _evaluate(flag, environment) is True  # prime the cache

        with django_capture_on_commit_callbacks(execute=True):
            _service.add_prerequisite(
                project_key=project.key, key=flag.key, user=user,
                prerequisite_key=parent.key, variation_id=parent_off.id,
            )
        assert _evaluate(flag, environment) is False

    def test_removing_a_gate_takes_effect_immediately(self, user, project, gated, environment, django_capture_on_commit_callbacks):
        flag, parent, *_ = gated
        with django_capture_on_commit_callbacks(execute=True):
            _service.toggle_environment(
                project_key=project.key, key=parent.key, user=user, env_name=environment.name
            )
        assert _evaluate(flag, environment) is False

        with django_capture_on_commit_callbacks(execute=True):
            _service.remove_prerequisite(
                project_key=project.key, key=flag.key, user=user, prerequisite_key=parent.key
            )
        assert _evaluate(flag, environment) is True


@pytest.mark.django_db
class TestPrerequisiteAPI:
    def test_put_creates_and_returns_201(self, base, auth_client, project, environment, flag):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, _ = _wire(parent, environment)
        _wire(flag, environment)
        resp = auth_client.put(
            f"{base}/{flag.key}/prerequisites/",
            {"prerequisite_key": parent.key, "variation_id": parent_on.id},
            format="json",
        )
        assert resp.status_code == 201
        assert resp.json()["prerequisite_key"] == parent.key
        assert resp.json()["variation_name"] == "on"

    def test_put_twice_updates_and_returns_200(self, base, auth_client, project, environment, flag):
        parent = FeatureFlagFactory(project=project, key="parent-flag")
        parent_on, parent_off = _wire(parent, environment)
        _wire(flag, environment)
        auth_client.put(
            f"{base}/{flag.key}/prerequisites/",
            {"prerequisite_key": parent.key, "variation_id": parent_on.id}, format="json",
        )
        resp = auth_client.put(
            f"{base}/{flag.key}/prerequisites/",
            {"prerequisite_key": parent.key, "variation_id": parent_off.id}, format="json",
        )
        assert resp.status_code == 200
        assert resp.json()["variation_name"] == "off"

    def test_list_returns_gates(self, base, auth_client, gated):
        flag, parent, *_ = gated
        resp = auth_client.get(f"{base}/{flag.key}/prerequisites/")
        assert resp.status_code == 200
        assert [r["prerequisite_key"] for r in resp.json()] == [parent.key]

    def test_delete_returns_204(self, base, auth_client, gated):
        flag, parent, *_ = gated
        resp = auth_client.delete(f"{base}/{flag.key}/prerequisites/{parent.key}/")
        assert resp.status_code == 204
        assert not FlagPrerequisite.objects.filter(flag=flag).exists()

    def test_cycle_returns_409(self, base, auth_client, gated, environment):
        flag, parent, _parent_on, _ = gated
        flag_on = flag.variations.get(name="on")
        resp = auth_client.put(
            f"{base}/{parent.key}/prerequisites/",
            {"prerequisite_key": flag.key, "variation_id": flag_on.id}, format="json",
        )
        assert resp.status_code == 409

    def test_archiving_a_gating_flag_returns_409(self, base, auth_client, gated):
        _flag, parent, *_ = gated
        resp = auth_client.post(f"{base}/{parent.key}/archive/")
        assert resp.status_code == 409

    def test_unknown_prerequisite_delete_returns_404(self, base, auth_client, flag):
        resp = auth_client.delete(f"{base}/{flag.key}/prerequisites/nope/")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Deleting a variation a gate requires (issue #17)
# ---------------------------------------------------------------------------

# VARIATION_IS_PREREQUISITE
_REQUIRED = -423


@pytest.mark.django_db
class TestDeleteRequiredVariation:
    """The cascade used to take the gate with the variation, so the dependent
    flag served everyone its own targeting allowed."""

    def test_refused_and_nothing_changes(
        self, user, project, environment, gated, django_capture_on_commit_callbacks
    ):
        flag, parent, parent_on, _ = gated
        _service.set_target(
            project_key=project.key, key=parent.key, user=user,
            user_key="alice", variation_id=parent_on.id,
        )
        audited = AuditLog.objects.count()
        before = invalidation_state(environment)

        # The capture block runs any flush the delete queued. Without it, "nothing
        # was invalidated" would hold whatever the delete did.
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(APIError) as refused:
                _service.delete_variation(
                    project_key=project.key, key=parent.key, user=user,
                    variation_id=parent_on.id,
                )

        assert refused.value.error["code"] == _REQUIRED
        assert flag.key in refused.value.error["detail"]
        assert Variation.objects.filter(pk=parent_on.pk).exists()
        assert FlagPrerequisite.objects.filter(flag=flag, required_variation=parent_on).exists()
        assert FlagTarget.objects.filter(variation=parent_on, user_key="alice").exists()
        assert AuditLog.objects.count() == audited
        assert invalidation_state(environment) == before

    def test_another_variation_of_the_gating_flag_can_go(self, user, project, gated):
        flag, parent, parent_on, parent_off = gated
        _service.delete_variation(
            project_key=project.key, key=parent.key, user=user, variation_id=parent_off.id
        )
        assert not Variation.objects.filter(pk=parent_off.pk).exists()
        assert FlagPrerequisite.objects.filter(flag=flag, required_variation=parent_on).exists()


@pytest.mark.django_db
class TestDeleteRequiredVariationAPI:
    @staticmethod
    def _url(base, parent, variation):
        return f"{base}/{parent.key}/variations/{variation.id}/"

    def test_returns_409_and_the_dependent_stays_gated(
        self, base, auth_client, user, project, environment, gated,
        django_capture_on_commit_callbacks,
    ):
        flag, parent, parent_on, _ = gated
        with django_capture_on_commit_callbacks(execute=True):
            _service.toggle_environment(
                project_key=project.key, key=parent.key, user=user, env_name=environment.name
            )
        assert _evaluate(flag, environment) is False

        with django_capture_on_commit_callbacks(execute=True):
            resp = auth_client.delete(self._url(base, parent, parent_on))

        assert resp.status_code == 409
        assert resp.json()["code"] == _REQUIRED
        assert flag.key in resp.json()["detail"]
        assert _evaluate(flag, environment) is False

    @pytest.mark.parametrize("release", ["remove the gate", "require another variation"])
    def test_allowed_once_nothing_requires_it(self, base, auth_client, gated, release):
        flag, parent, parent_on, parent_off = gated
        gates = f"{base}/{flag.key}/prerequisites/"
        if release == "remove the gate":
            assert auth_client.delete(f"{gates}{parent.key}/").status_code == 204
        else:
            moved = auth_client.put(
                gates, {"prerequisite_key": parent.key, "variation_id": parent_off.id},
                format="json",
            )
            assert moved.status_code == 200

        assert auth_client.delete(self._url(base, parent, parent_on)).status_code == 204
        assert not Variation.objects.filter(pk=parent_on.pk).exists()

    def test_another_tenants_required_variation_is_not_found(self, base, auth_client, gated):
        """Required over there, so a check that ran before the ownership lookup
        would answer 409 and name the other tenant's flag."""
        _flag, parent, *_ = gated
        stranger = UserFactory()
        theirs = personal_project_for(stranger)
        their_parent = FeatureFlagFactory(project=theirs, key="their-parent")
        their_flag = FeatureFlagFactory(project=theirs, key="their-secret-flag")
        their_variation = VariationFactory(flag=their_parent)
        _service.add_prerequisite(
            project_key=theirs.key, key=their_flag.key, user=stranger,
            prerequisite_key=their_parent.key, variation_id=their_variation.id,
        )

        resp = auth_client.delete(self._url(base, parent, their_variation))

        assert resp.status_code == 404
        assert their_flag.key not in resp.content.decode()
        assert Variation.objects.filter(pk=their_variation.pk).exists()


@pytest.mark.django_db
class TestLockedWritesAccessAPI:
    """The four writes that lock the gating flag.

    Each would be a 409 or a 200 for a member, so a write that skipped the role
    check, or checked the gate first, gives something other than a 404 or 403.
    """

    @pytest.mark.parametrize("role, expected", [(None, 404), (Role.VIEWER, 403)])
    @pytest.mark.parametrize(
        "write", ["delete variation", "delete flag", "archive flag", "add prerequisite"]
    )
    def test_access_is_checked_first(self, base, project, gated, write, role, expected):
        """Someone who may not write must not learn that the flag gates another."""
        flag, parent, parent_on, parent_off = gated
        caller = UserFactory()
        if role is not None:
            MembershipFactory(organization=project.organization, user=caller, role=role)
        client = APIClient()
        client.force_authenticate(caller)
        method, path, data = {
            "delete variation": ("delete", f"{parent.key}/variations/{parent_on.id}/", None),
            "delete flag": ("delete", f"{parent.key}/", None),
            "archive flag": ("post", f"{parent.key}/archive/", None),
            # Re-points the existing gate, which a member may do.
            "add prerequisite": (
                "put", f"{flag.key}/prerequisites/",
                {"prerequisite_key": parent.key, "variation_id": parent_off.id},
            ),
        }[write]

        resp = getattr(client, method)(f"{base}/{path}", data, format="json")

        assert resp.status_code == expected
        assert flag.key not in resp.content.decode()
        parent.refresh_from_db()
        assert not parent.is_archived
        gate = FlagPrerequisite.objects.get(flag=flag)
        assert gate.required_variation_id == parent_on.id


@pytest.mark.django_db
class TestRequiredVariationBackstop:
    """`on_delete=RESTRICT`, for deletes that never reach the service's check."""

    def test_a_delete_that_skips_the_service_is_refused(self, gated):
        flag, _parent, parent_on, _ = gated
        with pytest.raises(RestrictedError):
            VariationQuery.delete(parent_on)
        assert FlagPrerequisite.objects.filter(flag=flag, required_variation=parent_on).exists()

    @pytest.mark.parametrize("doomed", ["gating flag", "project", "organization"])
    def test_deleting_the_whole_thing_still_works(self, auth_client, project, gated, doomed):
        """Why RESTRICT and not PROTECT: PROTECT refuses even when the gate is
        being deleted too, so no project with a gate could ever be deleted."""
        _flag, parent, *_ = gated
        if doomed == "gating flag":
            # The service refuses this one by design, so go below it.
            FlagQuery.delete(parent)
        else:
            url = {
                "project": f"/api/v1/projects/{project.key}/",
                "organization": f"/api/v1/organizations/{project.organization.slug}/",
            }[doomed]
            assert auth_client.delete(url).status_code == 204
        assert not FlagPrerequisite.objects.exists()
