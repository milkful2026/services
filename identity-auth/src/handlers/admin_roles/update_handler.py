"""PATCH /v1/admin/roles/{id} — rename a role, change its description,
or replace its pages. SuperAdmin only; the built-in SuperAdmin role is
refused (409). Uses `model_fields_set` to tell an omitted `description`
from an explicit null (which clears it)."""

import json
import logging
import uuid

from pydantic import ValidationError as PydanticValidationError

from config.env import get_settings
from domain.exceptions import IdentityAuthError, ValidationError
from handlers.admin_context import get_caller_admin
from handlers.admin_roles.composition import build_admin_role_service
from handlers.admin_roles.dto import AdminUpdateRoleRequest, role_to_dict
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

    role_id = (event.get("pathParameters") or {}).get("id")
    if not role_id:
        return error_response(ValidationError("Missing role id in path"))

    try:
        request = AdminUpdateRoleRequest.model_validate(json.loads(event.get("body") or "{}"))
    except (json.JSONDecodeError, PydanticValidationError) as exc:
        return validation_error_response(str(exc))

    try:
        updated = deps["role_service"].update_role(
            caller["roles"],
            caller["adminId"],
            role_id,
            name=request.name,
            description=request.description,
            description_set="description" in request.model_fields_set,
            pages=request.pages,
            correlation_id=correlation_id,
        )
        return success_response(role_to_dict(updated))
    except IdentityAuthError as exc:
        logger.info(
            "admin_update_role rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
