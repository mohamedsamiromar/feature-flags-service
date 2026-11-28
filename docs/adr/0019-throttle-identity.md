# 0019 — Throttle identity: trusted proxy hops, the SDK key as principal

**Status:** Accepted.

## Context

With `NUM_PROXIES` unset, DRF's `get_ident` used the whole `X-Forwarded-For` header as
the throttle identity. The caller writes that header, so a new value on each request got
a new budget. That defeated `registration` (a review got 12 of 12 signups through), the
default `anon` throttle and all four SDK scopes.

The SDK endpoints were also throttled by IP, because `SDKKeyAuthentication` returns
`AnonymousUser`. Tenants behind one egress IP shared a budget, and one key got a separate
budget on every network its callers sat behind.

## Decision

**`NUM_PROXIES` is explicit and defaults to `0`.** `config.env.parse_num_proxies` maps a
missing or empty value to `0` (`REMOTE_ADDR` only) and refuses a negative or non-integer
value with `ImproperlyConfigured`. A negative `n` would make DRF's `addrs[-n]` index from
the caller's end of the header.

The two ways of misconfiguring it are not equally bad:

| Misconfiguration | Effect | How it shows up |
| --- | --- | --- |
| **Too low** (e.g. `0` behind one load balancer) | Every caller gets the proxy's IP. Anonymous and registration callers share one bucket. Client keys become effectively key-only: anyone holding a lifted client key can 429 every real browser on it. Server keys are unaffected. | Partly loud: anonymous callers see a wave of 429s. A client-key DoS looks like ordinary overload. |
| **Too high** (e.g. `1` with nothing in front) | The trusted hop is a value the caller wrote, so the bypass is back. Registration and anonymous callers are unthrottled, and client keys get unlimited budgets. Server keys are unaffected. | Silent until someone exploits it. |

`0` matches what this repo deploys (no proxy) and errs in the visible direction. In the
spirit of [0004](0004-uncertainty-fails-closed.md), an identity that can't be verified is
not trusted. A default of `1` would be right for the common production shape but wrong,
silently, for the shape this repo ships. Making it required would break every existing
`.env`.

**SDK endpoints throttle on the key.** `SDKKeyRateThrottle` keys a server key
(`sdk_srv_`) on the key alone, and a client key (`sdk_cli_`) on the key plus the caller's
IP. The options considered:

| Option | Server key | Client key |
| --- | --- | --- |
| A. Key only | Right | Wrong twice: anyone who lifts the public key from a page can exhaust the budget and 429 every real browser, and one budget would cap the customer's session starts site-wide. |
| **B. Key for server keys, (key, IP) for client keys** *(chosen)* | Same as A | An abuser on one IP exhausts only their own bucket. |
| C. IP only for both (the old behaviour) | Tenants behind a shared egress share a budget | Close to B, but one tenant can starve another behind the same NAT. |
| D. B plus an aggregate per-key ceiling | Same as A | Brings back A's DoS at the ceiling. Deferred. |

If `request.auth` is not an `SDKKey`, the throttle falls back to the IP rather than
returning `None`, which would mean "don't throttle". Permissions reject such a request
first, so the fallback is a guard, not a path.

## Consequences

- B's client half rests on `NUM_PROXIES`. Too low turns it into A (a lifted client key can
  lock out every browser on it); too high makes it unlimited. Server keys don't depend on
  `NUM_PROXIES` at all.
- Operators behind a load balancer must set `NUM_PROXIES` to the number of proxies that
  append to `X-Forwarded-For`. When unsure, lower is the safer error.
- A rotated key has a new pk, so it starts with a fresh budget. Rotating needs write
  access, so that is acceptable.
- Every view in `apps.sdk.views` must use `SDKKeyRateThrottle`; a test enforces it.
- Failed SDK-key authentication is not throttled: a bad key gets 401 before any throttle
  runs. That is a separate follow-up.
- IP idents are still taken verbatim: an IPv6 caller can rotate within its /64, and a
  proxy that appends `ip:port` gives each connection a new identity. Normalising IP idents
  is deferred to a later ADR.
