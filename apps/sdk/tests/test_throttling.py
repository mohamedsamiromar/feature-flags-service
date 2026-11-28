"""Throttle identity on the SDK endpoints.

The key is the principal, so a budget belongs to the key, not to whatever
network its callers sit behind. A client key ships to browsers and is public,
so its budget is per key *and* caller IP: anyone who lifts it from a page
exhausts only their own bucket.

All bursts go through POST /sdk/flags/evaluate/ (`evaluation_bulk`) against an
environment with no flags, at the real configured rate. Rates can't be
overridden in a test: `SimpleRateThrottle` captures the rates dict at import.
"""

import inspect

import pytest
from django.conf import settings
from rest_framework import status
from rest_framework.views import APIView

from apps.sdk import views as sdk_views
from apps.sdk_keys.models import SDKKey
from apps.sdk_keys.throttling import SDKKeyRateThrottle
from conftest import EnvironmentFactory, SDKKeyFactory

ENDPOINT = "/api/v1/sdk/flags/evaluate/"

IP_1 = "192.0.2.1"
IP_2 = "198.51.100.1"


def _burst_size(scope):
    """The configured rate's request count, or a skip if bursting it is too slow."""
    count = int(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"][scope].split("/")[0])
    if count > 500:
        pytest.skip(
            f"THROTTLE_RATE_{scope.upper()} allows {count} requests; too many to burst"
        )
    return count


def _bulk(api_client, key, ip, **extra):
    return api_client.post(
        ENDPOINT,
        {"user_context": {"user_id": "u1"}},
        format="json",
        HTTP_X_SDK_KEY=key._full_key,
        REMOTE_ADDR=ip,
        **extra,
    )


def _exhaust(api_client, key, ip, count):
    for i in range(count):
        ok = _bulk(api_client, key, ip)
        assert ok.status_code == status.HTTP_200_OK, f"request {i} was rejected"


@pytest.fixture
def server_keys(db):
    """Two server keys in different environments: two tenants on one egress IP."""
    return SDKKeyFactory(environment=EnvironmentFactory()), SDKKeyFactory(
        environment=EnvironmentFactory()
    )


@pytest.fixture
def client_keys(db):
    return (
        SDKKeyFactory(environment=EnvironmentFactory(), key_type=SDKKey.KeyType.CLIENT),
        SDKKeyFactory(environment=EnvironmentFactory(), key_type=SDKKey.KeyType.CLIENT),
    )


@pytest.mark.django_db
def test_two_server_keys_from_one_ip_have_independent_budgets(api_client, server_keys):
    first, second = server_keys
    _exhaust(api_client, first, IP_1, _burst_size("evaluation_bulk"))

    assert _bulk(api_client, first, IP_1).status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert _bulk(api_client, second, IP_1).status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_one_server_key_from_two_ips_shares_a_budget(api_client, server_keys):
    """A server key is one backend, however many hosts it runs on."""
    key, _ = server_keys
    rate = _burst_size("evaluation_bulk")

    for i in range(rate):
        ok = _bulk(api_client, key, IP_1 if i % 2 else IP_2)
        assert ok.status_code == status.HTTP_200_OK, f"request {i} was rejected"

    assert _bulk(api_client, key, IP_1).status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert _bulk(api_client, key, IP_2).status_code == status.HTTP_429_TOO_MANY_REQUESTS


@pytest.mark.django_db
def test_one_client_key_from_two_ips_has_independent_budgets(api_client, client_keys):
    """Whoever lifts a client key from a page can't 429 every real browser on it."""
    key, _ = client_keys
    _exhaust(api_client, key, IP_1, _burst_size("evaluation_bulk"))

    assert _bulk(api_client, key, IP_2).status_code == status.HTTP_200_OK
    assert _bulk(api_client, key, IP_1).status_code == status.HTTP_429_TOO_MANY_REQUESTS


@pytest.mark.django_db
def test_two_client_keys_from_one_ip_have_independent_budgets(api_client, client_keys):
    first, second = client_keys
    _exhaust(api_client, first, IP_1, _burst_size("evaluation_bulk"))

    assert _bulk(api_client, first, IP_1).status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert _bulk(api_client, second, IP_1).status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_client_key_rotating_x_forwarded_for_is_still_throttled(
    api_client, client_keys, settings
):
    """The IP half of a client key's identity can't be chosen by the caller."""
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, "NUM_PROXIES": 0}
    key, _ = client_keys
    rate = _burst_size("evaluation_bulk")

    for i in range(rate):
        ok = _bulk(api_client, key, IP_1, HTTP_X_FORWARDED_FOR=f"203.0.113.{i % 250 + 1}")
        assert ok.status_code == status.HTTP_200_OK, f"request {i} was rejected"

    blocked = _bulk(api_client, key, IP_1, HTTP_X_FORWARDED_FOR="203.0.113.254")
    assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def test_every_sdk_view_uses_the_sdk_key_throttle():
    """Found by module, not listed by hand, so a fifth SDK view is caught too.

    Exact module match: `startswith("apps.sdk")` would also take `apps.sdk_keys`,
    whose management views use JWT and must not get this throttle.
    """
    views = [
        cls
        for _, cls in inspect.getmembers(sdk_views, inspect.isclass)
        if issubclass(cls, APIView) and cls.__module__ == "apps.sdk.views"
    ]

    assert views, "no APIView found in apps.sdk.views"
    for cls in views:
        assert SDKKeyRateThrottle in cls.throttle_classes, cls.__name__
