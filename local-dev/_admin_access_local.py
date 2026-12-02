"""Local-dev-only: look up a signed-in admin's roles and portal pages by
asking identity-auth's own GET /v1/admin/me/access with their bearer token.

In production, identity-auth's Lambda authorizer resolves roles/pages from
its database and API Gateway hands them to every service. Locally there is
no API Gateway hop for the other services, and they must not read
identity-auth's database or import its code, so their local stand-in
authorizers call identity-auth over HTTP instead. identity-auth runs its
real authorizer in front of that endpoint, so the answer matches what
production would decide.

Successful results are cached for a few seconds per token so a page that
fires several API calls at once doesn't make several lookups; a role change
still shows up almost immediately. Failures are never cached, so a brief
identity-auth hiccup doesn't keep denying the next calls.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

_CACHE_TTL_SECONDS = 5.0
_cache: dict[str, tuple[float, dict]] = {}


def fetch_admin_access(access_url: str, bearer_token: str, timeout_seconds: float = 3.0) -> dict | None:
    """Returns {"adminId", "name", "email", "roles", "pages"} for the token's
    admin, or None if identity-auth rejects the token (or is unreachable,
    which then denies access rather than granting it)."""
    now = time.monotonic()
    cached = _cache.get(bearer_token)
    if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
        return cached[1]

    request = urllib.request.Request(access_url, headers={"Authorization": f"Bearer {bearer_token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310 — fixed local URL
            access = json.loads(response.read().decode("utf-8")).get("data")
    except (urllib.error.URLError, TimeoutError, ValueError):
        access = None

    # Drop expired entries so the cache can't grow without bound.
    for token in [t for t, (at, _) in _cache.items() if now - at >= _CACHE_TTL_SECONDS]:
        del _cache[token]
    if access is not None:
        _cache[bearer_token] = (now, access)
    return access
