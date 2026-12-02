"""Customer profile editing from the mobile app: name, email and addresses.

The mobile number is the customer's login identity and is never editable
here. Every change is recorded by the repository as a ProfileChange
snapshot (old and new values) in the same transaction, which admins see as
Profile History on the portal's customer page.

A new or moved address goes through the same Inventory serviceability check
as registration, and Inventory's own zone_id is stored: an address the
business can't deliver to never reaches the database.
"""

import logging
import re

from adapters.interfaces import (
    CognitoAttributePort,
    InventoryClientPort,
    UserRepositoryPort,
)
from domain.exceptions import (
    AddressNotFoundError,
    ExternalServiceUnavailableError,
    NotServiceableError,
    UserNotFoundError,
    ValidationError,
)
from domain.models import Address, UserProfile

logger = logging.getLogger(__name__)

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MAX_ADDRESS_LINES = 3


def validate_name(name: str) -> str:
    name = " ".join(name.split())
    if not (2 <= len(name) <= 100):
        raise ValidationError("name must be 2-100 characters")
    return name


def validate_email(email: str | None) -> str | None:
    """Empty clears the email; otherwise it must look like an email."""
    if email is None:
        return None
    email = email.strip().lower()
    if not email:
        return None
    if len(email) > 255 or not _EMAIL_PATTERN.match(email):
        raise ValidationError("Enter a valid email address")
    return email


def validate_address(address: Address) -> Address:
    lines = [line.strip() for line in address.lines if line and line.strip()]
    if not lines:
        raise ValidationError("Enter the house / flat / street")
    if len(lines) > _MAX_ADDRESS_LINES or any(len(line) > 200 for line in lines):
        raise ValidationError(f"Use at most {_MAX_ADDRESS_LINES} address lines of up to 200 characters")
    city, state, pincode = address.city.strip(), address.state.strip(), address.pincode.strip()
    if not city or len(city) > 100:
        raise ValidationError("Enter a city")
    if not state or len(state) > 100:
        raise ValidationError("Enter a state")
    if not (pincode.isdigit() and len(pincode) == 6):
        raise ValidationError(f"Invalid pincode format: {address.pincode!r}")
    if not (-90 <= address.lat <= 90 and -180 <= address.lng <= 180):
        raise ValidationError("Invalid map location")
    landmark = (address.landmark or "").strip() or None
    if landmark is not None and len(landmark) > 255:
        raise ValidationError("Landmark must be at most 255 characters")
    return Address(
        lines=lines, city=city, state=state, pincode=pincode,
        lat=address.lat, lng=address.lng, landmark=landmark,
    )


class ProfileService:
    def __init__(
        self,
        user_repository: UserRepositoryPort,
        inventory_client: InventoryClientPort,
        cognito_attributes: CognitoAttributePort,
    ) -> None:
        self._user_repository = user_repository
        self._inventory_client = inventory_client
        self._cognito_attributes = cognito_attributes
        self._correlation_id = ""

    def set_correlation_id(self, correlation_id: str) -> None:
        self._correlation_id = correlation_id
        self._user_repository.set_correlation_id(correlation_id)

    def _profile(self, cognito_sub: str) -> UserProfile:
        profile = self._user_repository.get_profile_by_sub(cognito_sub)
        if profile is None:
            raise UserNotFoundError("No profile found for this account")
        return profile

    def update_profile(
        self, cognito_sub: str, name: str | None, email: str | None, email_set: bool
    ) -> UserProfile:
        validated_name = validate_name(name) if name is not None else None
        validated_email = validate_email(email) if email_set else None
        changes = self._user_repository.update_profile(cognito_sub, validated_name, validated_email, email_set)
        profile = self._profile(cognito_sub)
        if any(c.field == "name" for c in changes):
            self._sync_cognito(cognito_sub, profile)
        return profile

    def add_address(self, cognito_sub: str, address: Address, make_default: bool) -> UserProfile:
        validated = validate_address(address)
        validated.zone_id = self._serviceable_zone(validated)
        self._user_repository.add_address(cognito_sub, validated, make_default)
        profile = self._profile(cognito_sub)
        if make_default:
            self._sync_cognito(cognito_sub, profile)
        return profile

    def update_address(self, cognito_sub: str, address_id: str, address: Address) -> UserProfile:
        validated = validate_address(address)
        current = next((a for a in self._profile(cognito_sub).addresses if a.id == address_id), None)
        if current is None:
            raise AddressNotFoundError("Address not found")
        moved = (validated.pincode, validated.lat, validated.lng) != (current.pincode, current.lat, current.lng)
        # Only a changed location needs re-checking; a typo fix on the same
        # spot keeps the zone Inventory already verified.
        validated.zone_id = self._serviceable_zone(validated) if moved else current.zone_id
        self._user_repository.update_address(cognito_sub, address_id, validated)
        profile = self._profile(cognito_sub)
        if moved and current.is_default:
            self._sync_cognito(cognito_sub, profile)
        return profile

    def delete_address(self, cognito_sub: str, address_id: str) -> UserProfile:
        self._user_repository.delete_address(cognito_sub, address_id)
        return self._profile(cognito_sub)

    def set_default_address(self, cognito_sub: str, address_id: str) -> UserProfile:
        self._user_repository.set_default_address(cognito_sub, address_id)
        profile = self._profile(cognito_sub)
        self._sync_cognito(cognito_sub, profile)
        return profile

    def _serviceable_zone(self, address: Address) -> str | None:
        result = self._inventory_client.check_serviceability(address.pincode, address.lat, address.lng)
        if not result.serviceable:
            raise NotServiceableError(f"Sorry, we don't deliver to pincode {address.pincode} yet")
        return result.zone_id

    def _sync_cognito(self, cognito_sub: str, profile: UserProfile) -> None:
        """Best effort, as at registration: the change is already saved, so
        a Cognito hiccup is logged rather than failing the request."""
        pincode = profile.default_address.pincode if profile.default_address else ""
        try:
            self._cognito_attributes.sync_profile_attributes(cognito_sub, profile.name, pincode)
        except ExternalServiceUnavailableError:
            logger.error(
                "cognito profile sync failed after profile edit (non-fatal)",
                extra={"correlationId": self._correlation_id, "userId": profile.user_id},
            )
