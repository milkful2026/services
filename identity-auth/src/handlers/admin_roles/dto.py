"""Request/response DTOs for the admin-role endpoints."""

from pydantic import BaseModel

from domain.admin_models import ASSIGNABLE_PAGES, AdminRoleDefinition


class AdminCreateRoleRequest(BaseModel):
    name: str
    description: str | None = None
    pages: list[str] = []


class AdminUpdateRoleRequest(BaseModel):
    """PATCH: an omitted field is left unchanged; `pages` replaces the
    role's whole page list; `"description": null` clears it."""

    name: str | None = None
    description: str | None = None
    pages: list[str] | None = None


def role_to_dict(role: AdminRoleDefinition) -> dict:
    return {
        "id": role.id,
        "name": role.name,
        "description": role.description,
        "isSystem": role.is_system,
        # The built-in SuperAdmin role has no stored page rows; it always
        # has every page, so say so rather than returning an empty list.
        "pages": list(ASSIGNABLE_PAGES) if role.is_system else role.pages,
        "userCount": role.user_count,
        "createdAt": role.created_at.isoformat() if role.created_at else None,
        "updatedAt": role.updated_at.isoformat() if role.updated_at else None,
    }


def page_catalog() -> list[dict]:
    """The pages a role can be given, in display order."""
    return [{"key": key, "label": label} for key, label in ASSIGNABLE_PAGES.items()]
