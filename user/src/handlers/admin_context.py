"""Shared helper for reading the caller's admin identity out of the API
Gateway authorizer context — used by every `/v1/admin/customers*`
handler (MA-139).

Per spec §6 point 2, these routes sit "behind the existing admin JWT
authorizer path (MA-129's authorizer, already role-aware — extended, not
duplicated)": in a real deployment, User Service's HTTP API references
Identity & Auth's own `admin_authorizer_handler.py` Lambda as a
cross-stack Lambda REQUEST authorizer (see infra/user/user_stack.py's
`admin_authorizer_fn_arn` parameter) rather than this service owning a
second copy of that authorizer's Cognito/Aurora/IP-allowlist logic. What
IS duplicated here is only the *contract* — the exact
`{adminId, email, roles, pages}` shape identity-auth's
`admin_authorizer_handler._allow()` already populates into
`requestContext.authorizer.lambda` — mirroring
identity-auth/src/handlers/admin_context.py's own `get_caller_admin`
byte-for-byte so a handler here can trust the same shape a handler there
does, without importing identity-auth's code (a different service's
`src/` is never imported cross-service in this codebase — see
run_local.py's own docstring for the local-dev equivalent of this same
split).
"""

from domain.exceptions import UserServiceError


CUSTOMER_ACCOUNTS_PAGE = "customer_accounts"


class AdminAuthenticationError(UserServiceError):
    """Missing/malformed caller identity where one is required (e.g. no
    authorizer context reached the handler) — mirrors identity-auth's
    own AdminAuthenticationError error code/status exactly, since both
    are the same failure mode against the same authorizer contract."""

    error_code = "UNAUTHENTICATED"
    http_status = 401


class AdminForbiddenError(UserServiceError):
    """Authenticated admin whose roles don't grant the page this route
    belongs to — same error code/status as identity-auth's own."""

    error_code = "FORBIDDEN"
    http_status = 403


def _split_csv(value: str | None) -> list[str]:
    """The authorizer sends roles/pages comma-joined: Lambda authorizer
    context values must be plain strings."""
    return [item for item in (value or "").split(",") if item]


def get_caller_admin(event: dict, required_page: str | None = None) -> dict:
    """Returns {"adminId", "email", "roles", "pages"} as set by
    identity-auth's admin authorizer (`roles`/`pages` as lists). Raising
    here (rather than returning None) means a handler was reached with no
    valid authorizer context — should never happen in production traffic,
    but must fail loudly rather than silently trusting a client-supplied
    header — surfaces as a 401, not a 500.

    With `required_page`, also raises AdminForbiddenError (403) unless the
    caller's roles grant that portal page. The authorizer resolves pages
    live from identity-auth's role tables on every request."""
    authorizer = ((event.get("requestContext") or {}).get("authorizer") or {}).get("lambda") or {}
    admin_id = authorizer.get("adminId")
    if not admin_id:
        raise AdminAuthenticationError("Missing admin identity in request context")
    caller = {
        "adminId": admin_id,
        "email": authorizer.get("email"),
        "roles": _split_csv(authorizer.get("roles")),
        "pages": _split_csv(authorizer.get("pages")),
    }
    if required_page is not None and required_page not in caller["pages"]:
        raise AdminForbiddenError(f"Your roles do not grant access to the {required_page!r} page")
    return caller
