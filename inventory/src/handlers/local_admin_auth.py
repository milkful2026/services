"""Local-dev-only ASGI middleware standing in for API Gateway's admin
authorizer + parameter-mapping hop in front of Inventory's FastAPI admin
routes (which have no other local stand-in, unlike the Lambda-shaped
services).

It takes the browser's `Authorization: Bearer <token>`, asks identity-auth
who that admin is and which portal pages their roles grant (GET
/v1/admin/me/access — identity-auth runs its real authorizer in front of
it), and writes the answer into the same X-Admin-Id / -Email / -Roles /
-Pages headers production's parameter mapping sets, which admin_context.py
then reads. So local access follows the real roles and pages configured in
the portal, not a hard-coded role.

Gated behind INVENTORY_LOCAL_ADMIN_AUTH (bootstrap.py-written, local-dev
only) so this never runs against real traffic, where the real headers
already arrive from API Gateway and must not be overwritten. The lookup URL
comes from INVENTORY_LOCAL_ADMIN_ACCESS_URL (also written by bootstrap.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from starlette.types import ASGIApp, Receive, Scope, Send

ADMIN_ID_HEADER = b"x-admin-id"
ADMIN_EMAIL_HEADER = b"x-admin-email"
ADMIN_ROLES_HEADER = b"x-admin-roles"
ADMIN_PAGES_HEADER = b"x-admin-pages"
_ADMIN_HEADER_NAMES = {ADMIN_ID_HEADER, ADMIN_EMAIL_HEADER, ADMIN_ROLES_HEADER, ADMIN_PAGES_HEADER}

_DEFAULT_ACCESS_URL = "http://localhost:8001/v1/admin/me/access"
_CACHE_TTL_SECONDS = 5.0


def fetch_admin_access(access_url: str, bearer_token: str) -> dict | None:
    """identity-auth's answer for this token, or None when it rejects the
    token or can't be reached (which denies access rather than granting
    it)."""
    request = urllib.request.Request(access_url, headers={"Authorization": f"Bearer {bearer_token}"})
    try:
        with urllib.request.urlopen(request, timeout=3) as response:  # noqa: S310 — fixed local URL
            return json.loads(response.read().decode("utf-8")).get("data")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def _as_str_list(value) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


class LocalAdminAuthMiddleware:
    """Raw ASGI middleware (not BaseHTTPMiddleware) so it can rewrite
    `scope["headers"]` in place — the request objects built downstream read
    headers from this same scope dict."""

    def __init__(
        self,
        app: ASGIApp,
        access_url: str | None = None,
        fetch_access: Callable[[str, str], dict | None] = fetch_admin_access,
    ) -> None:
        self.app = app
        self._access_url = access_url or os.environ.get("INVENTORY_LOCAL_ADMIN_ACCESS_URL", _DEFAULT_ACCESS_URL)
        self._fetch_access = fetch_access
        # A page usually fires several admin calls at once; a few seconds
        # of caching per token avoids one lookup each, while a role change
        # still shows up almost immediately. Only successes are cached, so a
        # brief identity-auth hiccup doesn't keep denying the next calls.
        self._cache: dict[str, tuple[float, dict]] = {}

    async def _lookup(self, token: str) -> dict | None:
        now = time.monotonic()
        cached = self._cache.get(token)
        if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        # Blocking HTTP call — run it off the event loop.
        access = await asyncio.to_thread(self._fetch_access, self._access_url, token)
        # Drop expired entries so the cache can't grow without bound.
        for stale in [t for t, (at, _) in self._cache.items() if now - at >= _CACHE_TTL_SECONDS]:
            del self._cache[stale]
        if access is not None:
            self._cache[token] = (now, access)
        return access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Always strip caller-supplied X-Admin-* headers first: Starlette's
        # Headers.get() returns the FIRST match, so a client could otherwise
        # send its own X-Admin-Pages and grant itself access.
        original = scope["headers"]
        headers = [(name, value) for name, value in original if name not in _ADMIN_HEADER_NAMES]

        auth_header = dict(original).get(b"authorization", b"").decode("latin-1")
        if auth_header.lower().startswith("bearer ") and auth_header[7:].strip():
            access = await self._lookup(auth_header[7:].strip())
            admin_id = access.get("adminId") if isinstance(access, dict) else None
            if isinstance(admin_id, str) and admin_id:
                headers.append((ADMIN_ID_HEADER, admin_id.encode("utf-8")))
                headers.append((ADMIN_ROLES_HEADER, ",".join(_as_str_list(access.get("roles"))).encode("utf-8")))
                headers.append((ADMIN_PAGES_HEADER, ",".join(_as_str_list(access.get("pages"))).encode("utf-8")))
                email = access.get("email")
                if isinstance(email, str) and email:
                    headers.append((ADMIN_EMAIL_HEADER, email.encode("utf-8")))

        scope["headers"] = headers
        await self.app(scope, receive, send)
