"""GET /v1/admin/me/access — who the signed-in admin is and which portal
pages they can open. Any authenticated admin may call it; the portal uses
it after login to build its menu and route guards.

Reads the admin and their roles fresh from Aurora (the authorizer has
already checked they're active and IP-allowed) and resolves pages the
same way the authorizer does, so the portal and the services always
agree on access.
"""

import logging
import uuid

from sqlalchemy import create_engine

from adapters.admin_role_repository import SqlAlchemyAdminRoleRepository
from adapters.admin_user_repository import SqlAlchemyAdminUserRepository
from config.env import get_settings
from domain.admin_exceptions import AdminAuthenticationError
from domain.admin_roles.role_service import resolve_pages
from domain.exceptions import IdentityAuthError
from handlers.admin_context import get_caller_admin
from handlers.dto import error_response, success_response

logger = logging.getLogger(__name__)

_deps: dict | None = None


def _get_deps() -> dict:
    global _deps
    if _deps is not None:
        return _deps
    engine = create_engine(get_settings().admin_database_url)
    _deps = {
        "admin_repo": SqlAlchemyAdminUserRepository(engine),
        "role_repo": SqlAlchemyAdminRoleRepository(engine),
    }
    return _deps


def handler(event: dict, context) -> dict:
    deps = _get_deps()
    correlation_id = (event.get("headers") or {}).get("x-request-id", str(uuid.uuid4()))

    try:
        caller = get_caller_admin(event)
        admin = deps["admin_repo"].get_by_id(caller["adminId"])
        if admin is None:
            raise AdminAuthenticationError("Admin account no longer exists")
        return success_response(
            {
                "adminId": admin.id,
                "name": admin.name,
                "email": admin.email,
                "roles": admin.roles,
                "pages": resolve_pages(admin, deps["role_repo"]),
            }
        )
    except IdentityAuthError as exc:
        logger.info(
            "admin_me_access rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
