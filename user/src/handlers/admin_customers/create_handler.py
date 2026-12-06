"""POST /v1/admin/customers — admin "add customer" from the portal's
Customers page (see domain/customer_create_service.py). Needs the
Customers page, like every other /v1/admin/customers* route."""

import json
import logging
import uuid

from pydantic import ValidationError as PydanticValidationError

from config.env import get_settings
from domain.exceptions import UserServiceError
from handlers.admin_context import CUSTOMER_ACCOUNTS_PAGE, get_caller_admin
from handlers.admin_customers.composition import build_customer_create_service
from handlers.admin_customers.dto import CreateCustomerRequest, serialize_customer_detail
from handlers.dto import error_response, success_response, validation_error_response

logger = logging.getLogger(__name__)

_deps: dict | None = None


def _get_deps() -> dict:
    global _deps
    if _deps is not None:
        return _deps
    _deps = {"service": build_customer_create_service(get_settings())}
    return _deps


def handler(event: dict, context) -> dict:
    deps = _get_deps()
    correlation_id = (event.get("headers") or {}).get("x-request-id", str(uuid.uuid4()))
    deps["service"].set_correlation_id(correlation_id)

    try:
        caller = get_caller_admin(event, required_page=CUSTOMER_ACCOUNTS_PAGE)
    except UserServiceError as exc:
        return error_response(exc)

    try:
        request = CreateCustomerRequest.model_validate(json.loads(event.get("body") or "{}"))
    except (json.JSONDecodeError, PydanticValidationError) as exc:
        return validation_error_response(str(exc))

    try:
        account = deps["service"].create_customer(
            name=request.name,
            mobile=request.mobile,
            email=request.email,
            address=request.address.to_domain(),
            account_type=request.account_type,
            status=request.status,
            reason=request.reason,
            until=request.until,
            actor_admin_id=caller["adminId"],
        )
        return success_response(serialize_customer_detail(account), status_code=201)
    except UserServiceError as exc:
        logger.info(
            "admin_customers.create rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
    except Exception:
        logger.exception(
            "admin_customers.create: unexpected error", extra={"correlationId": correlation_id}
        )
        return error_response(UserServiceError("An unexpected error occurred"))
