"""POST /v1/admin/roles — create a role with a name, optional
description and the pages it opens. SuperAdmin only."""

import json
import logging
import uuid

from pydantic import ValidationError as PydanticValidationError

from config.env import get_settings
from domain.exceptions import IdentityAuthError
from handlers.admin_context import get_caller_admin
from handlers.admin_roles.composition import build_admin_role_service
from handlers.admin_roles.dto import AdminCreateRoleRequest, role_to_dict
from handlers.dto import error_response, success_response, validation_error_response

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
    except IdentityAuthError as exc:
        return error_response(exc)

    try:
        request = AdminCreateRoleRequest.model_validate(json.loads(event.get("body") or "{}"))
    except (json.JSONDecodeError, PydanticValidationError) as exc:
        return validation_error_response(str(exc))

    try:
        created = deps["role_service"].create_role(
            caller["roles"], caller["adminId"], request.name, request.description, request.pages, correlation_id
        )
        return success_response(role_to_dict(created), status_code=201)
    except IdentityAuthError as exc:
        logger.info(
            "admin_create_role rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
