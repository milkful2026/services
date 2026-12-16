"""GET /v1/internal/admin-directory?ids=<id>,<id>,... — MA-165 FR-4.

Service-to-service: the Order Service checks that an offline sale's
"sold by" id (MA-162) is an Active portal user. Returns id, name and
status for each known id; unknown ids are left out.

Auth boundary: AWS_IAM (SigV4) on the API Gateway route, not the admin
authorizer — same posture as User Service's internal routes (see
user/src/handlers/internal_address_state_handler.py). Only roles listed
in the stack's internal_caller_role_arns are granted execute-api:Invoke.
"""

import logging
import uuid

from sqlalchemy import create_engine

from adapters.admin_user_repository import SqlAlchemyAdminUserRepository
from config.env import get_settings
from domain.admin_exceptions import AdminValidationError
from domain.exceptions import IdentityAuthError
from handlers.admin_context import split_csv
from handlers.dto import error_response, success_response

logger = logging.getLogger(__name__)

MAX_IDS = 100
_MAX_ID_LENGTH = 64

_deps: dict | None = None


def _get_deps() -> dict:
    global _deps
    if _deps is not None:
        return _deps
    engine = create_engine(get_settings().admin_database_url)
    _deps = {"admin_repo": SqlAlchemyAdminUserRepository(engine)}
    return _deps


def handler(event: dict, context) -> dict:
    deps = _get_deps()
    correlation_id = (event.get("headers") or {}).get("x-request-id", str(uuid.uuid4()))

    try:
        raw = (event.get("queryStringParameters") or {}).get("ids")
        ids = list(dict.fromkeys(i.strip() for i in split_csv(raw) if i.strip()))
        if not ids:
            raise AdminValidationError("ids is required")
        if len(ids) > MAX_IDS:
            raise AdminValidationError(f"Ask for at most {MAX_IDS} ids at a time")
        if any(len(i) > _MAX_ID_LENGTH for i in ids):
            raise AdminValidationError("Invalid admin id")
        entries = deps["admin_repo"].get_directory_entries(ids)
        return success_response(
            {"items": [{"id": i, "name": n, "status": s} for i, n, s in entries]}
        )
    except IdentityAuthError as exc:
        logger.info(
            "internal_admin_directory rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
    except Exception:
        logger.exception(
            "internal_admin_directory: unexpected error", extra={"correlationId": correlation_id}
        )
        return error_response(IdentityAuthError("An unexpected error occurred"))
