"""GET /v1/admin/roles — every role with its pages and user count, plus
the catalog of assignable pages (so the portal never hard-codes it).
SuperAdmin only."""

import logging
import uuid

from config.env import get_settings
from domain.exceptions import IdentityAuthError
from handlers.admin_context import get_caller_admin
from handlers.admin_roles.composition import build_admin_role_service
from handlers.admin_roles.dto import page_catalog, role_to_dict
from handlers.dto import error_response, success_response

logger = logging.getLogger(__name__)

_deps: dict | None = None


def _get_deps() -> dict:
    global _deps
    if _deps is not None:
        return _deps
    _deps = {"role_service": build_admin_role_service(get_settings())}
    return _deps


def handler(event: dict, context) -> dict:
    deps = _get_deps()
    correlation_id = (event.get("headers") or {}).get("x-request-id", str(uuid.uuid4()))

    try:
        caller = get_caller_admin(event)
        roles = deps["role_service"].list_roles(caller["roles"])
        return success_response({"items": [role_to_dict(r) for r in roles], "pages": page_catalog()})
    except IdentityAuthError as exc:
        logger.info(
            "admin_list_roles rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
