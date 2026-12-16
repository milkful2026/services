"""Admin access for FastAPI services' `/admin/*` routes (order, payment,
wallet).

Same contract as catalog/inventory's own `handlers/admin_context.py`: in a
deployment, API Gateway runs identity-auth's admin authorizer and its
parameter mapping overwrites the `X-Admin-Id` / `X-Admin-Email` /
`X-Admin-Roles` / `X-Admin-Pages` headers with the result (`adminId`,
`email`, `roles`, `pages`), which `require_admin_page` reads back.

Those headers are only trusted when something guarantees a client can't
set them itself. `install_admin_auth` picks one of three modes:

- local dev (`{PREFIX}_LOCAL_ADMIN_AUTH=true`, written by
  local-dev/bootstrap.py only): there is no API Gateway, so
  `AdminHeadersMiddleware` drops client-sent X-Admin-* headers and, on
  `/admin/*` paths, asks identity-auth who the bearer token belongs to.
- behind the gateway (`{PREFIX}_ADMIN_HEADERS_FROM_GATEWAY=true`, set by the
  service's infra once its `/admin/*` routes use the admin authorizer and
  header-overwriting mapping): the headers are used as they arrive.
- anything else (the default): X-Admin-* headers are dropped from every
  request, so admin routes answer 401. A deployment that forgot the
  authorizer fails closed instead of trusting client headers.

Access is page-based. Each route names the portal page it belongs to
(identity-auth's page catalog key, e.g. "orders"); which roles have that
page is configured on the portal's Roles & Access screen.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from shared.handlers.dto import error_envelope

ADMIN_PATH_PREFIX = "/admin/"

ADMIN_ID_HEADER = "x-admin-id"
ADMIN_EMAIL_HEADER = "x-admin-email"
ADMIN_ROLES_HEADER = "x-admin-roles"
ADMIN_PAGES_HEADER = "x-admin-pages"
_ADMIN_HEADER_NAMES = {
    h.encode("latin-1")
    for h in (
        ADMIN_ID_HEADER,
        ADMIN_EMAIL_HEADER,
        ADMIN_ROLES_HEADER,
        ADMIN_PAGES_HEADER,
    )
}

_DEFAULT_ACCESS_URL = "http://localhost:8001/v1/admin/me/access"
_CACHE_TTL_SECONDS = 5.0


class AdminAccessError(Exception):
    """401 (no admin identity) or 403 (the admin's roles don't grant the
    page). Rendered in the usual `{requestId, status, data}` envelope."""

    def __init__(self, http_status: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_code = error_code
        self.message = message


def _split_csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def get_caller_admin(request: Request) -> dict:
    """{"adminId", "email", "roles", "pages"} from the admin headers."""
    admin_id = request.headers.get(ADMIN_ID_HEADER)
    if not admin_id:
        raise AdminAccessError(
            401, "UNAUTHENTICATED", "Missing admin identity in request context"
        )
    return {
        "adminId": admin_id,
        "email": request.headers.get(ADMIN_EMAIL_HEADER),
        "roles": _split_csv(request.headers.get(ADMIN_ROLES_HEADER)),
        "pages": _split_csv(request.headers.get(ADMIN_PAGES_HEADER)),
    }


def require_admin_page(page: str) -> Callable[[Request], dict]:
    """A FastAPI dependency: the calling admin, or 401/403 unless their
    roles grant `page`."""

    def dependency(request: Request) -> dict:
        admin = get_caller_admin(request)
        if page not in admin["pages"]:
            raise AdminAccessError(
                403, "FORBIDDEN", f"Your roles do not grant access to the {page} page"
            )
        return admin

    return dependency


SUPER_ADMIN_ROLE = "SuperAdmin"


def require_super_admin(page: str) -> Callable[[Request], dict]:
    """A FastAPI dependency for corrections only a SuperAdmin may make
    (MA-163 FR-7): the admin must have `page` and the SuperAdmin role.
    Enforced here, in the service, not only in the portal."""
    page_check = require_admin_page(page)

    def dependency(request: Request) -> dict:
        admin = page_check(request)
        if SUPER_ADMIN_ROLE not in admin["roles"]:
            raise AdminAccessError(
                403, "FORBIDDEN", "Only a SuperAdmin can make this change"
            )
        return admin

    return dependency


async def _admin_access_error_handler(
    request: Request, exc: AdminAccessError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.http_status, content=error_envelope(exc.error_code, exc.message)
    )


async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """A malformed query value on an admin route (a bad date, a non-number
    page) gets the usual 400 VALIDATION_ERROR envelope. Other routes keep
    FastAPI's default 422, which their clients already handle."""
    if not request.url.path.startswith(ADMIN_PATH_PREFIX):
        return await request_validation_exception_handler(request, exc)
    fields = sorted(
        {
            ".".join(str(part) for part in error.get("loc", ())[1:])
            for error in exc.errors()
        }
    )
    message = (
        f"Invalid value for {', '.join(f for f in fields if f)}"
        if any(fields)
        else ("Invalid request")
    )
    return JSONResponse(
        status_code=400, content=error_envelope("VALIDATION_ERROR", message)
    )


def _is_true(name: str) -> bool:
    return os.environ.get(name, "").lower() == "true"


def install_admin_auth(app: FastAPI, env_prefix: str) -> None:
    """Registers the 401/403 and 400 envelopes, and how admin identity
    reaches the routes (see the module docstring for the three modes)."""
    app.add_exception_handler(AdminAccessError, _admin_access_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    if _is_true(f"{env_prefix}_LOCAL_ADMIN_AUTH"):
        app.add_middleware(
            AdminHeadersMiddleware,
            lookup=True,
            access_url=os.environ.get(f"{env_prefix}_LOCAL_ADMIN_ACCESS_URL"),
        )
    elif not _is_true(f"{env_prefix}_ADMIN_HEADERS_FROM_GATEWAY"):
        app.add_middleware(AdminHeadersMiddleware, lookup=False)


def fetch_admin_access(access_url: str, bearer_token: str) -> dict | None:
    """identity-auth's answer for this token, or None when it rejects the
    token or can't be reached (which denies access)."""
    request = urllib.request.Request(
        access_url, headers={"Authorization": f"Bearer {bearer_token}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:  # fixed local URL
            return json.loads(response.read().decode("utf-8")).get("data")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def _as_str_list(value) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


class AdminHeadersMiddleware:
    """Drops client-sent X-Admin-* headers from every request. With
    `lookup` (local dev only, see install_admin_auth) it then sets them from
    identity-auth's answer for the bearer token, on `/admin/*` paths only:
    customer routes never wait on identity-auth. Raw ASGI middleware so it
    can rewrite `scope["headers"]`, which every request object downstream
    reads. Same behaviour as catalog/inventory's own local_admin_auth.py."""

    def __init__(
        self,
        app: ASGIApp,
        lookup: bool = False,
        access_url: str | None = None,
        fetch_access: Callable[[str, str], dict | None] | None = None,
    ) -> None:
        self.app = app
        self._lookup_enabled = lookup
        self._access_url = access_url or _DEFAULT_ACCESS_URL
        self._fetch_access = fetch_access or fetch_admin_access
        # A few seconds of caching per token: a page fires several calls at
        # once, and a role change still shows up almost immediately. Only
        # successes are cached.
        self._cache: dict[str, tuple[float, dict]] = {}

    async def _lookup(self, token: str) -> dict | None:
        now = time.monotonic()
        cached = self._cache.get(token)
        if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        access = await asyncio.to_thread(self._fetch_access, self._access_url, token)
        for stale in [
            t for t, (at, _) in self._cache.items() if now - at >= _CACHE_TTL_SECONDS
        ]:
            del self._cache[stale]
        if access is not None:
            self._cache[token] = (now, access)
        return access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Always drop caller-supplied X-Admin-* headers first, or a client
        # could send its own X-Admin-Pages and grant itself access.
        original = scope["headers"]
        headers = [
            (name, value) for name, value in original if name not in _ADMIN_HEADER_NAMES
        ]

        auth_header = dict(original).get(b"authorization", b"").decode("latin-1")
        if (
            self._lookup_enabled
            and scope.get("path", "").startswith(ADMIN_PATH_PREFIX)
            and auth_header.lower().startswith("bearer ")
            and auth_header[7:].strip()
        ):
            access = await self._lookup(auth_header[7:].strip())
            admin_id = access.get("adminId") if isinstance(access, dict) else None
            if isinstance(admin_id, str) and admin_id:
                headers.append((b"x-admin-id", admin_id.encode("utf-8")))
                roles = ",".join(_as_str_list(access.get("roles")))
                pages = ",".join(_as_str_list(access.get("pages")))
                headers.append((b"x-admin-roles", roles.encode("utf-8")))
                headers.append((b"x-admin-pages", pages.encode("utf-8")))
                email = access.get("email")
                if isinstance(email, str) and email:
                    headers.append((b"x-admin-email", email.encode("utf-8")))

        scope["headers"] = headers
        await self.app(scope, receive, send)
