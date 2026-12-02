"""Admin role management and page-access resolution.

Roles are data: a SuperAdmin creates roles and picks which portal pages
each one opens. An admin can hold several roles; what they can open is
the union of those roles' pages. SuperAdmin is the one built-in role — it
always has every page and can't be renamed, re-scoped or deleted.

Managing roles is SuperAdmin-only, enforced here as well as by the portal
(services/README.md §5b: never trust a client-supplied role).
"""

import logging
import re

from adapters.admin_interfaces import AdminEventPublisherPort, AdminRoleRepositoryPort
from domain.admin_exceptions import (
    AdminForbiddenError,
    AdminRoleInUseError,
    AdminRoleNameExistsError,
    AdminRoleNotFoundError,
    AdminValidationError,
    InvalidPageError,
    SystemRoleImmutableError,
)
from domain.admin_models import (
    ASSIGNABLE_PAGES,
    SUPER_ADMIN_ROLE,
    AdminRoleDefinition,
    AdminUser,
    effective_pages,
)

logger = logging.getLogger(__name__)

# Letters, digits, spaces, '-' and '_', starting with a letter or digit.
# Commas are deliberately excluded: role names travel comma-joined in the
# API Gateway authorizer context, whose values must be plain strings.
_ROLE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{1,49}$")
_MAX_DESCRIPTION_LENGTH = 255


def require_super_admin(caller_roles: list[str]) -> None:
    if SUPER_ADMIN_ROLE not in caller_roles:
        raise AdminForbiddenError()


def validate_role_name(name: str) -> str:
    name = " ".join(name.split())  # trim and collapse inner whitespace
    if not _ROLE_NAME_PATTERN.match(name):
        raise AdminValidationError(
            "Role name must be 2-50 characters: letters, numbers, spaces, '-' or '_'"
        )
    return name


def validate_description(description: str | None) -> str | None:
    if description is None:
        return None
    description = description.strip()
    if len(description) > _MAX_DESCRIPTION_LENGTH:
        raise AdminValidationError(f"Description must be at most {_MAX_DESCRIPTION_LENGTH} characters")
    return description or None


def validate_pages(pages: list[str]) -> list[str]:
    """Only assignable pages; duplicates dropped; returned in catalog order."""
    unknown = sorted(set(pages) - set(ASSIGNABLE_PAGES))
    if unknown:
        raise InvalidPageError(
            f"Unknown or non-assignable page(s): {', '.join(unknown)}. "
            f"Valid pages: {', '.join(ASSIGNABLE_PAGES)}"
        )
    return [key for key in ASSIGNABLE_PAGES if key in set(pages)]


def resolve_pages(admin: AdminUser, role_repo: AdminRoleRepositoryPort) -> list[str]:
    """The page keys `admin` may open right now, read live from the
    database. Used by the API Gateway authorizer on every request and by
    GET /v1/admin/me/access."""
    if admin.is_super_admin:
        return effective_pages(admin.roles, set())
    return effective_pages(admin.roles, role_repo.pages_for_roles(admin.roles))


class AdminRoleService:
    def __init__(self, role_repo: AdminRoleRepositoryPort, event_publisher: AdminEventPublisherPort) -> None:
        self._role_repo = role_repo
        self._event_publisher = event_publisher

    def list_roles(self, caller_roles: list[str]) -> list[AdminRoleDefinition]:
        require_super_admin(caller_roles)
        return self._role_repo.list_roles()

    def create_role(
        self,
        caller_roles: list[str],
        caller_admin_id: str,
        name: str,
        description: str | None,
        pages: list[str],
        correlation_id: str,
    ) -> AdminRoleDefinition:
        require_super_admin(caller_roles)
        name = validate_role_name(name)
        description = validate_description(description)
        pages = validate_pages(pages)
        # Pre-check for a clean 409; the unique index is the real guard
        # against a concurrent create with the same name.
        if self._role_repo.get_role_by_name(name) is not None:
            raise AdminRoleNameExistsError()

        created = self._role_repo.create_role(name, description, pages)
        self._event_publisher.publish_admin_event(
            "admin.role.created",
            {"roleId": created.id, "name": created.name, "pages": created.pages, "changedBy": caller_admin_id},
            correlation_id,
        )
        return created

    def update_role(
        self,
        caller_roles: list[str],
        caller_admin_id: str,
        role_id: str,
        name: str | None,
        description: str | None,
        description_set: bool,
        pages: list[str] | None,
        correlation_id: str,
    ) -> AdminRoleDefinition:
        """Page changes take effect on the next API request of every user
        holding this role — the authorizer re-reads pages on each call."""
        require_super_admin(caller_roles)
        role = self._role_repo.get_role(role_id)
        if role is None:
            raise AdminRoleNotFoundError()
        if role.is_system:
            raise SystemRoleImmutableError()

        validated_name = validate_role_name(name) if name is not None else None
        if validated_name is not None and validated_name.lower() != role.name.lower():
            if self._role_repo.get_role_by_name(validated_name) is not None:
                raise AdminRoleNameExistsError()
        validated_description = validate_description(description) if description_set else None
        validated_pages = validate_pages(pages) if pages is not None else None

        updated = self._role_repo.update_role(
            role_id,
            name=validated_name,
            description=validated_description,
            description_set=description_set,
            pages=validated_pages,
        )
        self._event_publisher.publish_admin_event(
            "admin.role.updated",
            {"roleId": updated.id, "name": updated.name, "pages": updated.pages, "changedBy": caller_admin_id},
            correlation_id,
        )
        return updated

    def delete_role(
        self, caller_roles: list[str], caller_admin_id: str, role_id: str, correlation_id: str
    ) -> None:
        require_super_admin(caller_roles)
        role = self._role_repo.get_role(role_id)
        if role is None:
            raise AdminRoleNotFoundError()
        if role.is_system:
            raise SystemRoleImmutableError()
        if role.user_count > 0:
            raise AdminRoleInUseError(
                f"Role '{role.name}' is assigned to {role.user_count} user(s). "
                "Remove it from those users before deleting it."
            )

        self._role_repo.delete_role(role_id)
        self._event_publisher.publish_admin_event(
            "admin.role.deleted",
            {"roleId": role_id, "name": role.name, "changedBy": caller_admin_id},
            correlation_id,
        )
