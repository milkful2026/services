"""Domain models for the Admin Identity/RBAC feature (MA-129).

Kept in a separate module from domain/models.py (the pre-existing
consumer OTP/social-auth models) so this additive feature never touches
that file's contents — see the hard constraint in the implementation
task not to modify the existing consumer flows.

Plain dataclasses only — no pydantic, no AWS SDK types (services/README.md
§3.4). DTOs (pydantic) live in the handlers/admin_* packages and are
mapped to/from these at the handler boundary.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

# Roles are data (the `admin_role` table), not a fixed enum: a SuperAdmin
# can create new roles from the portal and choose which pages each one
# opens. The one built-in role is SuperAdmin, which always has every page
# (including user and role management) and can never be edited/deleted.
SUPER_ADMIN_ROLE = "SuperAdmin"

# The page catalog. Pages are code (a page only exists once the portal
# ships it), so the catalog lives here rather than in a table; the
# `admin_role_page.page_key` column stores these keys. Order is the
# portal's display order.
ASSIGNABLE_PAGES: dict[str, str] = {
    "customer_accounts": "Customer Accounts",
    "inventory": "Inventory",
    "catalog": "Catalog",
    "orders": "Orders",
    "transactions": "Transactions",
}

# Never assignable to a custom role: anyone who can manage admin users or
# roles can grant themselves SuperAdmin, so these stay SuperAdmin-only.
SUPER_ADMIN_ONLY_PAGES: dict[str, str] = {
    "users": "Users",
    "roles": "Roles & Access",
}

ALL_PAGES: dict[str, str] = {**ASSIGNABLE_PAGES, **SUPER_ADMIN_ONLY_PAGES}


def effective_pages(role_names: list[str], pages_from_roles: set[str]) -> list[str]:
    """The pages an admin can open: every page for a SuperAdmin, else the
    union of their roles' pages — always returned in catalog order, and
    never including a page the catalog no longer knows about."""
    if SUPER_ADMIN_ROLE in role_names:
        return list(ALL_PAGES)
    return [key for key in ASSIGNABLE_PAGES if key in pages_from_roles]


class AdminStatus(str, Enum):
    PENDING = "Pending"
    ACTIVE = "Active"
    DEACTIVATED = "Deactivated"


@dataclass
class AdminUser:
    id: str
    cognito_sub: str
    name: str
    email: str
    status: AdminStatus
    roles: list[str] = field(default_factory=list)
    ip_allowlist: list[str] = field(default_factory=list)
    max_concurrent_sessions: int | None = None
    last_login_at: datetime | None = None
    created_by: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


    @property
    def is_super_admin(self) -> bool:
        return SUPER_ADMIN_ROLE in self.roles


@dataclass
class AdminRoleDefinition:
    id: str
    name: str
    description: str | None = None
    is_system: bool = False
    pages: list[str] = field(default_factory=list)
    user_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class AdminUserPage:
    items: list[AdminUser]
    total: int
    page: int
    page_size: int


@dataclass
class LoginChallenge:
    """Ephemeral, single-use-on-success record bridging FR-1's password
    step to FR-2's 2FA step. `cognito_session` is the opaque Session
    string Cognito returns from AdminInitiateAuth when it responds with
    a SOFTWARE_TOKEN_MFA challenge — required to call
    AdminRespondToAuthChallenge for the same challenge later.
    """

    challenge_token: str
    admin_id: str
    email: str
    cognito_session: str
    expires_at: int  # epoch seconds


@dataclass
class AdminTokenBundle:
    access_token: str
    refresh_token: str
    id_token: str
    expires_in: int
