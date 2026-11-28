from rest_framework.throttling import ScopedRateThrottle

from apps.sdk_keys.models import SDKKey


class SDKKeyRateThrottle(ScopedRateThrottle):
    """Scoped throttle whose identity is the SDK key, not the caller's IP.

    `SDKKeyAuthentication` returns `AnonymousUser`, so the stock class would key
    on the IP: tenants behind one egress share a budget, and a key gets a fresh
    one on every network its callers sit behind.

    - Server key: `sdkkey:<pk>`. One backend, however many hosts it runs on.
    - Client key: `sdkkey:<pk>:ip:<ident>`. The key is public, so whoever lifts
      it from a page exhausts only their own bucket, not every browser's.

    If `request.auth` is not an `SDKKey`, this falls back to the IP. That is a
    deliberate fail-closed guard: permissions reject such a request first, so
    it can't be reached over HTTP today, but returning `None` would mean
    "don't throttle". Don't remove it as redundant.
    """

    def get_cache_key(self, request, view):
        key = request.auth
        if not isinstance(key, SDKKey):
            return super().get_cache_key(request, view)

        ident = f"sdkkey:{key.pk}"
        if key.client_side_only:
            ident += f":ip:{self.get_ident(request)}"
        return self.cache_format % {"scope": self.scope, "ident": ident}
