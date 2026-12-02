"""FastAPI `Depends()` admin-authorizer context for Inventory's admin routes.

Inventory is FastAPI behind an internal ALB reached via an API Gateway VPC
Link, not Lambda-proxy, so there is no Lambda `event` carrying the
authorizer context. Instead the CDK stack's parameter mapping copies
identity-auth's authorizer context (`$context.authorizer.lambda.adminId` /
`.email` / `.roles` / `.pages`) into `X-Admin-Id` / `X-Admin-Email` /
`X-Admin-Roles` / `X-Admin-Pages` request headers (see
infra/inventory/inventory_stack.py), and this module reads them back. A
header-name typo on either side would degrade to every admin call
401/403ing rather than failing at deploy time, so keep the two in step.

Access is page-based: the authorizer resolves which portal pages the
caller's roles grant (live, from identity-auth's role tables) and these
routes require the `inventory` page. Which roles have that page is configured
by a SuperAdmin in the portal's Roles & Access screen — nothing here names
a role.
"""

from __future__ import annotations

from fastapi import Request

from domain.exceptions import AdminAuthenticationError, AdminForbiddenError

ADMIN_ID_HEADER = "x-admin-id"
ADMIN_EMAIL_HEADER = "x-admin-email"
ADMIN_ROLES_HEADER = "x-admin-roles"
ADMIN_PAGES_HEADER = "x-admin-pages"

# The portal page (identity-auth's page catalog key) that grants access to
# every Inventory admin route.
REQUIRED_PAGE = "inventory"


def _split_csv(value: str | None) -> list[str]:
    """Roles/pages arrive comma-joined (authorizer context values must be
    plain strings; role names can't contain commas)."""
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def get_caller_admin(request: Request) -> dict:
    """Returns {"adminId", "email", "roles", "pages"}. Raises
    AdminAuthenticationError (401) if the admin id header is missing —
    should never happen for a request that actually passed the admin
    authorizer, but a handler reached without it must fail loudly, not
    silently trust an unauthenticated caller."""
    admin_id = request.headers.get(ADMIN_ID_HEADER)
    if not admin_id:
        raise AdminAuthenticationError("Missing admin identity in request context")
    return {
        "adminId": admin_id,
        "email": request.headers.get(ADMIN_EMAIL_HEADER),
        "roles": _split_csv(request.headers.get(ADMIN_ROLES_HEADER)),
        "pages": _split_csv(request.headers.get(ADMIN_PAGES_HEADER)),
    }


def require_inventory_page(request: Request) -> dict:
    """Every Inventory admin route requires the `inventory` page. An
    authenticated admin whose roles don't grant it gets a 403."""
    admin = get_caller_admin(request)
    if REQUIRED_PAGE not in admin["pages"]:
        raise AdminForbiddenError("Your roles do not grant access to the inventory page")
    return admin
