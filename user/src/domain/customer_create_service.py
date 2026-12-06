"""Admin "add customer" from the portal's Customers page.

Creates the same account a customer gets by signing up in the app:

1. the consumer Cognito login for their mobile number (so they can later
   sign in to the app with an OTP),
2. the users row and their default address, after the same Inventory
   serviceability check as sign-up (Inventory's zone_id is stored),
3. the UserRegistered outbox event, which provisions their wallet,

all of 2-3 in one transaction together with the starting status the admin
chose. A Suspended or Deactivated starting status is written in that same
transaction (status columns, a Status History row and a
user.status.changed event), and the login is disabled before the
transaction runs, so the customer is never briefly Active or able to sign
in.

If anything fails before the transaction commits, the login is put back as
it was: deleted if this call created it, re-enabled if this call disabled
an existing one. After the commit the customer exists, so nothing later
(the best-effort Cognito profile sync, re-reading the detail) turns the
response into an error.

No consent rows are written: the customer hasn't accepted the Terms or
Privacy Policy themselves (a product decision, 2026-12-06).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime

from adapters.interfaces import CognitoAttributePort, InventoryClientPort, UserRepositoryPort
from domain.customer_status_service import CustomerStatusService, _validate_reason, _validate_until
from domain.exceptions import (
    CustomerAlreadyExistsError,
    ExternalServiceUnavailableError,
    NotServiceableError,
    ValidationError,
)
from domain.models import Address, CognitoLogin, CustomerAccount, CustomerStatus, InitialStatus
from domain.profile_service import validate_address, validate_email, validate_name

logger = logging.getLogger(__name__)

# Same shape identity-auth's OTP sign-up accepts (handlers/dto.py there).
_MOBILE_PATTERN = re.compile(r"^\+91\d{10}$")
_STATUSES = {s.value for s in CustomerStatus}
_ACCOUNT_TYPES = ("B2C", "B2B")


class CustomerCreateService:
    def __init__(
        self,
        user_repository: UserRepositoryPort,
        inventory_client: InventoryClientPort,
        cognito_attributes: CognitoAttributePort,
        status_service: CustomerStatusService,
    ) -> None:
        self._user_repository = user_repository
        self._inventory_client = inventory_client
        self._cognito_attributes = cognito_attributes
        self._status_service = status_service
        self._correlation_id = ""

    def set_correlation_id(self, correlation_id: str) -> None:
        self._correlation_id = correlation_id
        self._inventory_client.set_correlation_id(correlation_id)
        # Cascades to the shared repository and Cognito adapter too.
        self._status_service.set_correlation_id(correlation_id)

    def create_customer(
        self,
        *,
        name: str,
        mobile: str,
        email: str | None,
        address: Address,
        status: str,
        reason: str | None,
        account_type: str = "B2C",
        until: date | None,
        actor_admin_id: str,
        now: datetime | None = None,
    ) -> CustomerAccount:
        now = now or datetime.now(UTC)
        # Everything is checked before anything is created, so a bad
        # request never leaves a half-made customer behind.
        name = validate_name(name)
        mobile = (mobile or "").strip()
        if not _MOBILE_PATTERN.match(mobile):
            raise ValidationError("Enter a 10-digit Indian mobile number")
        email = validate_email(email)
        address = validate_address(address)
        if account_type not in _ACCOUNT_TYPES:
            raise ValidationError("accountType must be B2C or B2B")
        if status not in _STATUSES:
            raise ValidationError(f"status must be one of {sorted(_STATUSES)}")
        if status != CustomerStatus.ACTIVE.value:
            _validate_reason(reason)
        if status == CustomerStatus.SUSPENDED.value:
            _validate_until(until, now.date())

        if self._user_repository.find_customer_id_by_mobile(mobile) is not None:
            raise CustomerAlreadyExistsError("A customer with this mobile number already exists")

        serviceability = self._inventory_client.check_serviceability(
            address.pincode, address.lat, address.lng
        )
        if not serviceability.serviceable:
            raise NotServiceableError(f"We don't deliver to pincode {address.pincode} yet")
        address.zone_id = serviceability.zone_id
        address.is_default = True

        blocked = status != CustomerStatus.ACTIVE.value
        initial_status = (
            InitialStatus(
                status=status,
                reason=(reason or "").strip(),
                effective_from=now.date(),
                suspended_until=until if status == CustomerStatus.SUSPENDED.value else None,
                actor_admin_id=actor_admin_id,
            )
            if blocked
            else None
        )

        login = self._cognito_attributes.find_or_create_user_by_mobile(mobile)
        try:
            # The login must be in its final state before the account exists.
            if blocked and login.enabled:
                self._cognito_attributes.disable_user(login.sub)
            elif not blocked and not login.enabled:
                self._cognito_attributes.enable_user(login.sub)
            result = self._user_repository.register(
                cognito_sub=login.sub,
                mobile=mobile,
                name=name,
                email=email,
                addresses=[address],
                preferred_slot_id=None,
                consents=[],
                outbox_event_type="UserRegistered",
                outbox_payload={
                    "userId": login.sub,
                    "mobile": mobile,
                    "defaultPincode": address.pincode,
                },
                account_type=account_type,
                initial_status=initial_status,
            )
            if not result.is_new_user:
                # The login already belonged to a registered customer (e.g.
                # the number changed hands): never overwrite them.
                raise CustomerAlreadyExistsError(
                    "A customer with this mobile number already exists"
                )
        except Exception:
            self._restore_login(mobile, login, blocked)
            raise

        # The customer exists from here on: nothing below may fail the add.
        try:
            self._cognito_attributes.sync_profile_attributes(login.sub, name, address.pincode)
        except ExternalServiceUnavailableError:
            logger.error(
                "customer_create_service: Cognito profile sync failed (non-fatal)",
                extra={"correlationId": self._correlation_id, "customerId": result.user_id},
            )
        try:
            return self._status_service.get_customer_detail(result.user_id)
        except ExternalServiceUnavailableError:
            logger.error(
                "customer_create_service: created, but re-reading the detail failed",
                extra={"correlationId": self._correlation_id, "customerId": result.user_id},
            )
            return CustomerAccount(
                id=result.user_id,
                name=name,
                mobile=mobile,
                email=email,
                account_type=account_type,
                status=status,
                status_reason=initial_status.reason if initial_status else None,
                last_status_change_at=now if initial_status else None,
                cognito_sub=login.sub,
                suspended_until=initial_status.suspended_until if initial_status else None,
                addresses=[address],
            )

    def _restore_login(self, mobile: str, login: CognitoLogin, blocked: bool) -> None:
        """The add failed before the customer was saved: put the login back
        as it was. Best effort; the original error is what's reported."""
        try:
            if login.created:
                self._cognito_attributes.delete_user_by_mobile(mobile)
            elif blocked and login.enabled:
                self._cognito_attributes.enable_user(login.sub)
            elif not blocked and not login.enabled:
                self._cognito_attributes.disable_user(login.sub)
        except Exception:
            logger.exception(
                "customer_create_service: could not restore the login after a failed add",
                extra={"correlationId": self._correlation_id},
            )
