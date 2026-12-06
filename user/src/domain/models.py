"""Domain models. Plain dataclasses only — no SQLAlchemy/pydantic types."""

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


@dataclass
class Address:
    lines: list[str]
    city: str
    state: str
    pincode: str
    lat: float
    lng: float
    landmark: str | None = None
    is_default: bool = False
    zone_id: str | None = None
    id: str | None = None  # assigned on insert


@dataclass
class ServiceabilityResult:
    """Inventory's own answer for a pincode/lat/lng — `zone_id` (None
    when not serviceable) is the authoritative zone for that location.
    Never substitute a client-supplied zoneId for this: the client's
    value is never cross-validated against the coordinates that were
    actually checked."""

    serviceable: bool
    zone_id: str | None = None


@dataclass
class Consent:
    type: str  # "TERMS" | "PRIVACY" | "PUSH_NOTIFICATIONS"
    accepted_at: str  # ISO-8601
    version: str | None = None
    accepted: bool = True


@dataclass
class RegistrationRequest:
    cognito_sub: str
    mobile: str  # from JWT claims, never the request body — see registration_service
    name: str
    addresses: list[Address]
    consents: list[Consent]
    email: str | None = None
    preferred_slot_id: str | None = None


@dataclass
class RegistrationResult:
    user_id: str
    default_address_id: str
    is_new_user: bool
    wallet_id: str | None = None
    wallet_status: str = "PENDING"


@dataclass
class CognitoLogin:
    """A customer's consumer-pool login, as found or created for admin
    "add customer"."""

    sub: str
    created: bool  # made by this call (so it can be removed if the add fails)
    enabled: bool


@dataclass
class InitialStatus:
    """A non-Active starting status for an admin-added customer, written in
    the same transaction as the account itself (users columns, a
    user_status_history row and a user.status.changed outbox event), so
    the account is never briefly Active."""

    status: str  # "Suspended" | "Deactivated"
    reason: str
    effective_from: date
    suspended_until: date | None
    actor_admin_id: str


@dataclass
class DeliverySlot:
    id: str
    label: str
    available: bool = True


@dataclass
class UserProfile:
    user_id: str
    name: str
    mobile: str
    account_type: str  # "B2C" | "B2B" — B2B only via the portal's Add Customer
    default_address_id: str
    default_address_state: str | None = None  # None when no default address is set
    # None when no default address, or it predates zone_id
    default_address_zone_id: str | None = None
    # MA-135 FR-6 — the whole default address as saved from the onboarding
    # Google Maps / Places screen; None when no default address is set.
    default_address: Address | None = None
    # Profile editing: the app needs these to show what it's editing.
    email: str | None = None
    addresses: list[Address] = field(default_factory=list)  # default first


class ProfileChangeField(StrEnum):
    NAME = "name"
    EMAIL = "email"
    ADDRESS = "address"


class ProfileChangeType(StrEnum):
    UPDATED = "UPDATED"
    ADDED = "ADDED"
    REMOVED = "REMOVED"
    DEFAULT_CHANGED = "DEFAULT_CHANGED"


@dataclass
class ProfileChange:
    """One row of a customer's profile history: what changed, the old
    value snapshot and the new one. name/email values are {"value": ...};
    address values are the full address snapshot (None for the side that
    doesn't exist: old on ADDED, new on REMOVED)."""

    id: str
    user_id: str
    field: str
    change_type: str
    old_value: dict | None
    new_value: dict | None
    address_id: str | None = None
    changed_at: datetime | None = None


# --- MA-139: Customer Account Status --------------------------------------


class CustomerStatus(StrEnum):
    """Mirrors identity-auth's `domain/admin_models.py::AdminStatus` style
    (StrEnum, values matching the wire/DB strings exactly) — MA-139 §7."""

    ACTIVE = "Active"
    SUSPENDED = "Suspended"
    DEACTIVATED = "Deactivated"


@dataclass
class UserStatusHistoryEntry:
    """One row of `user_status_history` (MA-139 §7) — the audit trail
    entry for a single status transition."""

    id: str
    user_id: str
    previous_status: str | None
    new_status: str
    reason: str | None
    effective_from: date | None
    actor_admin_id: str
    created_at: datetime | None = None


@dataclass
class CustomerAccount:
    """MA-139 §4 FR-1/FR-2 — an admin-facing customer account summary
    (list) or detail (with `status_history` populated) row. `id` is this
    service's own `users.id`, not the Cognito sub."""

    id: str
    name: str
    mobile: str
    email: str | None
    account_type: str
    status: str
    status_reason: str | None
    # The most recent user_status_history.created_at for this account —
    # deliberately NOT status_effective_from (only a DATE, loses
    # time-of-day precision), per spec §4 FR-1. None if the account has
    # never had a status change.
    last_status_change_at: datetime | None
    cognito_sub: str = ""
    suspended_until: date | None = None
    # Code-review fix -- set true when a status change's DB
    # transaction committed but the synchronous AdminDisableUser/
    # AdminEnableUser call then failed (CognitoSyncFailedError);
    # cleared once Cognito is next successfully synced. See
    # UserRepositoryPort's own docstring (adapters/interfaces.py).
    cognito_sync_pending: bool = False
    status_history: list[UserStatusHistoryEntry] = field(default_factory=list)
    # Detail view only: every saved address, default first.
    addresses: list[Address] = field(default_factory=list)
    # Detail view only: profile changes made from the app, newest first.
    profile_history: list[ProfileChange] = field(default_factory=list)


@dataclass
class CustomerPage:
    items: list[CustomerAccount]
    total: int
    page: int
    page_size: int


@dataclass
class BulkStatusResult:
    customer_id: str
    success: bool
    error_code: str | None = None
