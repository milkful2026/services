"""DELETE /v1/admin/roles/{id} — SuperAdmin only. Refused (409) for the
built-in SuperAdmin role and for any role still assigned to a user."""

import logging
import uuid

from config.env import get_settings
from domain.exceptions import IdentityAuthError, ValidationError
from handlers.admin_context import get_caller_admin
from handlers.admin_roles.composition import build_admin_role_service
from handlers.dto import error_response, no_content_response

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

    role_id = (event.get("pathParameters") or {}).get("id")
    if not role_id:
        return error_response(ValidationError("Missing role id in path"))

    try:
        caller = get_caller_admin(event)
        deps["role_service"].delete_role(caller["roles"], caller["adminId"], role_id, correlation_id)
        return no_content_response()
    except IdentityAuthError as exc:
        logger.info(
            "admin_delete_role rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
