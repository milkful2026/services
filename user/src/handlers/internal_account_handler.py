"""GET /v1/internal/users/account?cognitoSub= — MA-165 FR-3.

Service-to-service: the Order Service checks that an offline sale's
customer (MA-162) is a B2B account and Active before recording it.
Same auth boundary as internal_address_state_handler.py — AWS_IAM (SigV4)
on the API Gateway route; see that file's docstring.
"""

import logging
import uuid

from config.env import get_settings
from domain.exceptions import CustomerNotFoundError, UserServiceError, ValidationError
from handlers.admin_customers.composition import build_customer_status_service
from handlers.dto import error_response, success_response

logger = logging.getLogger(__name__)

_MAX_SUB_LENGTH = 128

_deps: dict | None = None


def _get_deps() -> dict:
    global _deps
    if _deps is not None:
        return _deps
    _deps = {"service": build_customer_status_service(get_settings())}
    return _deps


def handler(event: dict, context) -> dict:
    deps = _get_deps()
    correlation_id = (event.get("headers") or {}).get("x-request-id", str(uuid.uuid4()))
    deps["service"].set_correlation_id(correlation_id)

    cognito_sub = (event.get("queryStringParameters") or {}).get("cognitoSub")
    if not cognito_sub or len(cognito_sub) > _MAX_SUB_LENGTH:
        return error_response(ValidationError("cognitoSub is required (at most 128 characters)"))

    try:
        account = deps["service"].get_account_by_sub(cognito_sub)
        if account is None:
            raise CustomerNotFoundError("No customer with that cognitoSub")
        return success_response(
            {
                "cognitoSub": account.cognito_sub,
                "accountType": account.account_type,
                "status": account.status,
                "name": account.name,
            }
        )
    except UserServiceError as exc:
        logger.info(
            "internal_account rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
    except Exception:
        logger.exception("internal_account: unexpected error", extra={"correlationId": correlation_id})
        return error_response(UserServiceError("An unexpected error occurred"))
