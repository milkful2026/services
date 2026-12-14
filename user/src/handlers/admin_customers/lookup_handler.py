"""GET /v1/admin/customers/lookup?subs=a,b,c | ?mobile=98xxxxxxxx — names
and mobile numbers for the admin portal's Orders and Transactions pages,
whose records are keyed by the customer's Cognito sub. Open to an admin
with any of the Customers, Orders or Transactions pages."""

import logging
import uuid

from config.env import get_settings
from domain.exceptions import UserServiceError
from handlers.admin_context import (
    CUSTOMER_ACCOUNTS_PAGE,
    AdminForbiddenError,
    get_caller_admin,
)
from handlers.admin_customers.composition import build_customer_status_service
from handlers.dto import error_response, success_response

logger = logging.getLogger(__name__)

_LOOKUP_PAGES = {CUSTOMER_ACCOUNTS_PAGE, "orders", "transactions"}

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

    try:
        caller = get_caller_admin(event)
        if not _LOOKUP_PAGES & set(caller["pages"]):
            raise AdminForbiddenError("Your roles do not grant access to customer details")
        params = event.get("queryStringParameters") or {}
        subs = [s.strip() for s in (params.get("subs") or "").split(",") if s.strip()]
        accounts = deps["service"].lookup_customers(subs, params.get("mobile"))
        return success_response(
            {
                "items": [
                    {
                        "id": a.id,
                        "cognitoSub": a.cognito_sub,
                        "name": a.name,
                        "mobile": a.mobile,
                        "status": a.status,
                    }
                    for a in accounts
                ]
            }
        )
    except UserServiceError as exc:
        return error_response(exc)
    except Exception:
        logger.exception(
            "admin_customers.lookup: unexpected error", extra={"correlationId": correlation_id}
        )
        return error_response(UserServiceError("An unexpected error occurred"))
