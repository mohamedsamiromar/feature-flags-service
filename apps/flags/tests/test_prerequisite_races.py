"""
Adding a gate, racing a write that removes or archives what the gate depends on.

`delete_variation`, `delete_flag` and `archive_flag` each check that nothing is
gated on their target, then write. `add_prerequisite` checks that its target
exists and is active, then writes. Under READ COMMITTED, either one can commit
between the other's check and its write, and then a gate is silently lost (the
dependent flag fails open) or one caller gets a 500. All four lock the gating
flag's row before checking, so the second request waits, then sees what the
first one committed (issue #17).

Each test pauses the first request inside its transaction, starts the second,
waits until the second has finished or is blocked on a lock, then releases the
first. Without the lock the second one finishes, so the test fails on the
outcome rather than hanging.

Updating, rolling back and unarchiving take the same lock. `delete_flag` holds it
while the flag's rows go, so a write that read the flag without it would wait at
its save, then insert the deleted flag again, without its gates.

`TestMutualAdds` is about the lock itself: it must be weak enough that two flags
being gated on each other don't deadlock.

Where the first request pauses matters:

- A delete or archive pauses at its first `AuditService.snapshot`: after its
  check and before its first write. Any later and its own SQL already holds the
  flag row, so the add would wait even with our lock removed.
- An add pauses at `AuditService.log`, with its gate inserted but not committed.

Only those seams are patched. `transaction=True` because these races are between
real COMMITs on separate connections, and the gate's foreign keys are checked at
COMMIT.
"""

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection, connections
from rest_framework.test import APIClient

from apps.audit.services import AuditService
from apps.flags.models import FeatureFlag, FlagPrerequisite, FlagVersion, Variation
from apps.flags.queries import FlagVersionQuery
from conftest import FeatureFlagFactory, VariationFactory

TIMEOUT = 10


@pytest.fixture
def ungated(user, project, base):
    """`parent` and `dependent`, committed, with no gate between them yet.

    `parent_on` is the parent's fallthrough variation, as `true` is on every
    boolean flag the API creates.
    """
    parent = FeatureFlagFactory(project=project, key="parent-flag")
    dependent = FeatureFlagFactory(project=project, key="dependent-flag")
    parent_on = VariationFactory(flag=parent, name="on", value=True)
    parent_off = VariationFactory(flag=parent, name="off", value=False)
    parent.fallthrough_variation, parent.off_variation = parent_on, parent_off
    parent.save(update_fields=["fallthrough_variation", "off_variation"])
    return SimpleNamespace(
        user=user, base=base, parent=parent, dependent=dependent, parent_on=parent_on
    )


class _Request(threading.Thread):
    """One HTTP request on its own thread, and so on its own DB connection."""

    def __init__(self, user, method, url, data=None):
        super().__init__(daemon=True)
        self._args = (user, method, url, data)
        self.outcome = "no response"

    def run(self):
        user, method, url, data = self._args
        try:
            # An unhandled exception becomes the 500 a real caller would get.
            client = APIClient(raise_request_exception=False)
            client.force_authenticate(user)
            response = getattr(client, method)(url, data, format="json")
            self.outcome = self._describe(response)
        except Exception as exc:  # noqa: BLE001 — shown by the test's assertion
            self.outcome = repr(exc)
        finally:
            connections.close_all()

    @staticmethod
    def _describe(response):
        """The status, plus the error code (4xx) or the exception (500)."""
        if response.status_code == 500:
            return 500, response.exc_info[0].__name__
        if response.status_code >= 400:
            return response.status_code, response.json()["code"]
        return response.status_code


def _add_gate(w):
    return _Request(
        w.user, "put", f"{w.base}/{w.dependent.key}/prerequisites/",
        {"prerequisite_key": w.parent.key, "variation_id": w.parent_on.id},
    )


def _delete_variation(w):
    return _Request(
        w.user, "delete", f"{w.base}/{w.parent.key}/variations/{w.parent_on.id}/"
    )


def _delete_flag(w):
    return _Request(w.user, "delete", f"{w.base}/{w.parent.key}/")


def _archive_flag(w):
    return _Request(w.user, "post", f"{w.base}/{w.parent.key}/archive/")


def _write_to_dependent(w, write):
    """`dependent` has no off or fallthrough variation. With one, a save after
    the delete fails on that foreign key instead of bringing the flag back."""
    url = f"{w.base}/{w.dependent.key}/"
    return {
        "update": lambda: _Request(w.user, "patch", url, {"name": "Renamed"}),
        "roll back": lambda: _Request(w.user, "post", f"{url}versions/1/rollback/"),
        "unarchive": lambda: _Request(w.user, "post", f"{url}unarchive/"),
        "delete": lambda: _Request(w.user, "delete", url),
        "archive": lambda: _Request(w.user, "post", f"{url}archive/"),
    }[write]()


@contextmanager
def _paused(request, seam):
    """Start `request` and hold it at its first call to `AuditService.<seam>`."""
    real = getattr(AuditService, seam)
    reached, release = threading.Event(), threading.Event()

    def pause_once(*args, **kwargs):
        if threading.current_thread() is request and not reached.is_set():
            reached.set()
            release.wait(TIMEOUT)
        return real(*args, **kwargs)

    with patch.object(AuditService, seam, new=staticmethod(pause_once)):
        request.start()
        try:
            assert reached.wait(TIMEOUT), f"never reached {seam}: {request.outcome}"
            yield
        finally:
            release.set()
            request.join(TIMEOUT)


def _run_until_done_or_blocked(request):
    """Start `request`; return once it has finished or is waiting for a lock.

    Runs on the main thread, outside any transaction. Postgres freezes
    `pg_stat_activity` for the length of a transaction, so polling it from
    inside one would never see the wait.
    """
    request.start()
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        if not request.is_alive():
            return
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock')"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.02)
    pytest.fail("the second request neither finished nor blocked on a lock")


def _race(first, seam, second):
    with _paused(first, seam):
        _run_until_done_or_blocked(second)
    second.join(TIMEOUT)
    assert not first.is_alive() and not second.is_alive(), "a request is stuck"


def _gates(w):
    return FlagPrerequisite.objects.filter(prerequisite_flag_id=w.parent.id).count()


@pytest.mark.django_db(transaction=True)
class TestAddGateRacesVariationDelete:
    def test_delete_first_then_the_add_finds_no_variation(self, ungated):
        delete, add = _delete_variation(ungated), _add_gate(ungated)
        _race(delete, "snapshot", add)
        assert (delete.outcome, add.outcome, _gates(ungated)) == (204, (404, -404), 0)

    def test_add_first_then_the_delete_is_refused(self, ungated):
        add, delete = _add_gate(ungated), _delete_variation(ungated)
        _race(add, "log", delete)
        assert (add.outcome, delete.outcome, _gates(ungated)) == (201, (409, -423), 1)
        assert Variation.objects.filter(pk=ungated.parent_on.pk).exists()


@pytest.mark.django_db(transaction=True)
class TestAddGateRacesFlagDelete:
    def test_delete_first_then_the_add_finds_no_flag(self, ungated):
        delete, add = _delete_flag(ungated), _add_gate(ungated)
        _race(delete, "snapshot", add)
        assert (delete.outcome, add.outcome, _gates(ungated)) == (204, (404, -404), 0)

    def test_add_first_then_the_delete_is_refused(self, ungated):
        add, delete = _add_gate(ungated), _delete_flag(ungated)
        _race(add, "log", delete)
        assert (add.outcome, delete.outcome, _gates(ungated)) == (201, (409, -417), 1)


@pytest.mark.django_db(transaction=True)
class TestAddGateRacesArchive:
    """This race fails closed: the dependent is stuck off, not opened."""

    def test_archive_first_then_the_add_is_refused(self, ungated):
        archive, add = _archive_flag(ungated), _add_gate(ungated)
        _race(archive, "snapshot", add)
        assert (archive.outcome, add.outcome, _gates(ungated)) == (200, (409, -409), 0)

    def test_add_first_then_the_archive_is_refused(self, ungated):
        add, archive = _add_gate(ungated), _archive_flag(ungated)
        _race(add, "log", archive)
        assert (add.outcome, archive.outcome, _gates(ungated)) == (201, (409, -417), 1)
        assert not FeatureFlag.objects.get(pk=ungated.parent.pk).is_archived


@pytest.mark.django_db(transaction=True)
class TestMutualAdds:
    def test_neither_gets_a_500(self, ungated):
        """Why the lock is `no_key`. At COMMIT each add needs a foreign-key lock
        on the flag it gates, which is the row the other add has locked. A plain
        FOR UPDATE blocks both, and Postgres cancels one of them.

        Both adds succeeding closes a cycle, which is a separate known race, so
        a fix for it may refuse either one.
        """
        w = ungated
        dependent_on = VariationFactory(flag=w.dependent, name="on", value=True)
        add = _add_gate(w)
        reverse = _Request(
            w.user, "put", f"{w.base}/{w.parent.key}/prerequisites/",
            {"prerequisite_key": w.dependent.key, "variation_id": dependent_on.id},
        )
        _race(add, "log", reverse)
        outcomes = [add.outcome, reverse.outcome]
        assert 201 in outcomes
        # 409, -416 is CIRCULAR_PREREQUISITE.
        assert all(outcome in (201, (409, -416)) for outcome in outcomes), outcomes


@pytest.mark.django_db(transaction=True)
class TestFlagWritesRaceDeleteAndArchive:
    @pytest.mark.parametrize("write", ["update", "roll back", "unarchive"])
    def test_a_deleted_flag_stays_deleted(self, ungated, write):
        w = ungated
        FlagVersionQuery.create_next(
            flag=w.dependent, snapshot={"name": "Old name"},
            change_action=FlagVersion.ChangeAction.CREATE, changed_by=w.user,
        )
        if write == "unarchive":
            w.dependent.is_archived = True
            w.dependent.save(update_fields=["is_archived"])

        delete, second = _write_to_dependent(w, "delete"), _write_to_dependent(w, write)
        _race(delete, "snapshot", second)

        assert (delete.outcome, second.outcome) == (204, (404, -404))
        assert not FeatureFlag.objects.filter(pk=w.dependent.pk).exists()

    def test_an_update_does_not_undo_an_archive(self, ungated):
        w = ungated
        archive, update = _write_to_dependent(w, "archive"), _write_to_dependent(w, "update")
        _race(archive, "snapshot", update)

        assert (archive.outcome, update.outcome) == (200, (409, -409))
        flag = FeatureFlag.objects.get(pk=w.dependent.pk)
        assert flag.is_archived and flag.name != "Renamed"
