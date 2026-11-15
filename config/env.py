"""Parsers for raw environment values, called from settings.py.

Pure functions so they can be tested. This module imports nothing from
`django.conf` or `rest_framework`: it runs while settings are being imported.
"""

from django.core.exceptions import ImproperlyConfigured


def parse_num_proxies(raw):
    """DRF's NUM_PROXIES: how many trusted proxies append to `X-Forwarded-For`.

    Missing or empty means 0 (`REMOTE_ADDR` only), never None: None makes DRF
    key on the whole caller-supplied header. A negative value is refused,
    because DRF's `addrs[-n]` would then index from the caller's end.
    """
    if raw is None or raw == "":
        return 0
    try:
        value = int(raw)
    except ValueError:
        raise ImproperlyConfigured(
            f"NUM_PROXIES must be a non-negative integer, got {raw!r}"
        ) from None
    if value < 0:
        raise ImproperlyConfigured(
            f"NUM_PROXIES must be a non-negative integer, got {raw!r}"
        )
    return value
