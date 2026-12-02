"""Shared plumbing for the customer's own profile-editing endpoints:

    PATCH  /users/me                         name, email (never mobile)
    POST   /users/me/addresses               add an address
    PATCH  /users/me/addresses/{id}          edit an address
    DELETE /users/me/addresses/{id}          remove a (non-default) address
    POST   /users/me/addresses/{id}/default  make an address the default

All sit behind the consumer Cognito JWT authorizer and act only on the
caller's own profile, resolved from the verified `sub` claim, never a
client-supplied id (services/README.md §5b). Each returns the updated
profile in the same shape as GET /users/me.
"""

import json
import logging
import uuid
from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from config.env import get_settings
from domain.exceptions import UserServiceError
from domain.models import Address
from domain.profile_service import ProfileService
from handlers.composition import build_profile_service
from handlers.dto import (
    error_response,
    extract_jwt_claims,
    serialize_user_profile,
    success_response,
    validation_error_response,
)

logger = logging.getLogger(__name__)


class UpdateProfileRequest(BaseModel):
    """`mobile` is not accepted: it's the login identity and can't change.
    An omitted field is left alone; `"email": null` (or "") clears it."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    email: str | None = None


class AddressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    lines: list[str]
    landmark: str | None = None
    city: str
    state: str
    pincode: str
    lat: float
    lng: float
    make_default: bool = Field(default=False, alias="makeDefault")

    def to_address(self) -> Address:
        return Address(
            lines=self.lines, landmark=self.landmark, city=self.city, state=self.state,
            pincode=self.pincode, lat=self.lat, lng=self.lng,
        )


_service: ProfileService | None = None


def get_service() -> ProfileService:
    global _service
    if _service is None:
        _service = build_profile_service(get_settings())
    return _service


def parse_body(event: dict, model: type[BaseModel]) -> BaseModel:
    return model.model_validate(json.loads(event.get("body") or "{}"))


def path_id(event: dict) -> str | None:
    return (event.get("pathParameters") or {}).get("id")


def run(event: dict, op_name: str, action: Callable[[ProfileService, str], object]) -> dict:
    """Resolves the caller, runs `action(service, cognito_sub)` and returns
    the updated profile, mapping domain errors to their HTTP status."""
    correlation_id = (event.get("headers") or {}).get("x-request-id", str(uuid.uuid4()))
    cognito_sub = extract_jwt_claims(event).get("sub")
    if not cognito_sub:
        return validation_error_response("Missing or invalid JWT claims")

    service = get_service()
    service.set_correlation_id(correlation_id)
    try:
        profile = action(service, cognito_sub)
        return success_response(serialize_user_profile(profile))
    except (json.JSONDecodeError, PydanticValidationError) as exc:
        return validation_error_response(str(exc))
    except UserServiceError as exc:
        logger.info(f"{op_name} rejected", extra={"correlationId": correlation_id, "errorCode": exc.error_code})
        return error_response(exc)
    except Exception:
        logger.exception(f"{op_name}: unexpected error", extra={"correlationId": correlation_id})
        return error_response(UserServiceError("An unexpected error occurred"))
