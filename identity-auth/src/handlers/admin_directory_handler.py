"""GET /v1/admin/directory?ids=<id>,<id>,... — admin ids to display names.

Audit trails across the portal record WHO made a change as an admin id
(e.g. inventory's audit log, customer status history). This lets any
signed-in admin show those as names ("Modified By: Vikram Shah") without
the Users page, which is SuperAdmin-only. It returns ids and names only,
nothing else about the admins. Unknown ids are simply left out, so the
caller can fall back to showing the id.
"""

import logging
import uuid

from sqlalchemy import create_engine

from adapters.admin_user_repository import SqlAlchemyAdminUserRepository
from config.env import get_settings
from domain.admin_exceptions import AdminValidationError
from domain.exceptions import IdentityAuthError
from handlers.admin_context import get_caller_admin, split_csv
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
        get_caller_admin(event)  # any signed-in admin
        raw = (event.get("queryStringParameters") or {}).get("ids")
        ids = list(dict.fromkeys(i.strip() for i in split_csv(raw) if i.strip()))
        if len(ids) > MAX_IDS:
            raise AdminValidationError(f"Ask for at most {MAX_IDS} ids at a time")
        if any(len(i) > _MAX_ID_LENGTH for i in ids):
            raise AdminValidationError("Invalid admin id")
        names = deps["admin_repo"].get_names_by_ids(ids)
        return success_response({"items": [{"id": i, "name": names[i]} for i in ids if i in names]})
    except IdentityAuthError as exc:
        logger.info(
            "admin_directory rejected",
            extra={"correlationId": correlation_id, "errorCode": exc.error_code},
        )
        return error_response(exc)
