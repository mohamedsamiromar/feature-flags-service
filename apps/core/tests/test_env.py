"""Tests for `config.env`, the parsers settings.py runs on raw environment values.

They are pure functions so they can be tested here; a check that runs while
settings import can't be.
"""

import pytest
from django.core.exceptions import ImproperlyConfigured

from config.env import parse_num_proxies


@pytest.mark.parametrize("raw", [None, ""])
def test_missing_num_proxies_means_no_trusted_proxy(raw):
    """0 is `REMOTE_ADDR` only, the default this repo actually deploys."""
    assert parse_num_proxies(raw) == 0


@pytest.mark.parametrize("raw, expected", [("0", 0), ("2", 2)])
def test_non_negative_num_proxies_is_taken_as_is(raw, expected):
    assert parse_num_proxies(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "one", "1.5"])
def test_invalid_num_proxies_is_refused(raw):
    """A negative value would index `X-Forwarded-For` from the caller's end."""
    with pytest.raises(ImproperlyConfigured, match="NUM_PROXIES"):
        parse_num_proxies(raw)
