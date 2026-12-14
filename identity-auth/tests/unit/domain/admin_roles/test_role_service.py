"""Domain tests for AdminRoleService and page resolution, with in-memory
fakes for the ports."""

import pytest

from domain.admin_exceptions import (
    AdminForbiddenError,
    AdminRoleInUseError,
    AdminRoleNameExistsError,
    AdminRoleNotFoundError,
    AdminValidationError,
    InvalidPageError,
    SystemRoleImmutableError,
)
from domain.admin_models import AdminRoleDefinition, AdminStatus, AdminUser
from domain.admin_roles.role_service import AdminRoleService, resolve_pages

SUPER = ["SuperAdmin"]


class FakeRoleRepo:
    def __init__(self):
        self.roles: dict[str, AdminRoleDefinition] = {
            "role-superadmin": AdminRoleDefinition(id="role-superadmin", name="SuperAdmin", is_system=True),
            "role-ops": AdminRoleDefinition(
                id="role-ops", name="Ops", pages=["customer_accounts", "inventory", "catalog"], user_count=2
            ),
            "role-finance": AdminRoleDefinition(id="role-finance", name="Finance"),
        }
        self.deleted: list[str] = []

    def list_roles(self):
        return list(self.roles.values())

    def get_role(self, role_id):
        return self.roles.get(role_id)

    def get_role_by_name(self, name):
        return next((r for r in self.roles.values() if r.name.lower() == name.lower()), None)

    def pages_for_roles(self, role_names):
        wanted = {n.lower() for n in role_names}
        return {p for r in self.roles.values() if r.name.lower() in wanted for p in r.pages}

    def create_role(self, name, description, pages):
        role = AdminRoleDefinition(id=f"role-{name.lower()}", name=name, description=description, pages=pages)
        self.roles[role.id] = role
        return role

    def update_role(self, role_id, name, description, description_set, pages):
        role = self.roles[role_id]
        if name is not None:
            role.name = name
        if description_set:
            role.description = description
        if pages is not None:
            role.pages = pages
        return role

    def delete_role(self, role_id):
        self.deleted.append(role_id)
        del self.roles[role_id]


class FakeEventPublisher:
    def __init__(self):
        self.events: list[tuple] = []

    def publish_admin_event(self, event_type, payload, correlation_id) -> None:
        self.events.append((event_type, payload, correlation_id))


@pytest.fixture
def repo():
    return FakeRoleRepo()


@pytest.fixture
def publisher():
    return FakeEventPublisher()


@pytest.fixture
def service(repo, publisher):
    return AdminRoleService(repo, publisher)


def _admin(roles):
    return AdminUser(id="a1", cognito_sub="s1", name="A", email="a@freshoza.in", status=AdminStatus.ACTIVE, roles=roles)


# ---- resolve_pages ----


def test_super_admin_gets_every_page_including_user_and_role_management(repo):
    assert resolve_pages(_admin(["SuperAdmin"]), repo) == [
        "customer_accounts", "inventory", "catalog", "orders", "transactions", "users", "roles",
    ]


def test_pages_are_the_union_of_all_roles_in_catalog_order(repo):
    repo.create_role("Warehouse", None, ["catalog"])
    repo.roles["role-finance"].pages = ["customer_accounts"]

    assert resolve_pages(_admin(["Finance", "Warehouse"]), repo) == ["customer_accounts", "catalog"]


def test_admin_with_no_page_roles_gets_no_pages(repo):
    assert resolve_pages(_admin(["Finance"]), repo) == []


def test_unknown_stored_page_keys_are_ignored(repo):
    repo.roles["role-finance"].pages = ["retired_page", "inventory"]

    assert resolve_pages(_admin(["Finance"]), repo) == ["inventory"]


# ---- authorization ----


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.list_roles(["Ops"]),
        lambda s: s.create_role(["Ops"], "c1", "New Role", None, [], "corr"),
        lambda s: s.update_role(["Ops"], "c1", "role-finance", "X1", None, False, None, "corr"),
        lambda s: s.delete_role(["Ops"], "c1", "role-finance", "corr"),
    ],
)
def test_every_role_operation_is_super_admin_only(service, call):
    with pytest.raises(AdminForbiddenError):
        call(service)


# ---- create ----


def test_create_role_normalises_and_emits_event(service, repo, publisher):
    created = service.create_role(
        SUPER, "caller-1", "  Warehouse   Staff ", "  Stock team  ", ["catalog", "inventory", "catalog"], "corr-1"
    )

    assert created.name == "Warehouse Staff"
    assert created.description == "Stock team"
    assert created.pages == ["inventory", "catalog"]  # de-duplicated, catalog order
    assert publisher.events == [
        (
            "admin.role.created",
            {"roleId": created.id, "name": "Warehouse Staff", "pages": ["inventory", "catalog"], "changedBy": "caller-1"},
            "corr-1",
        )
    ]


def test_create_role_with_no_pages_is_allowed(service):
    assert service.create_role(SUPER, "c1", "Viewer", None, [], "corr").pages == []


@pytest.mark.parametrize("bad_name", ["x", "", "has,comma", "-leading", "a" * 51])
def test_create_role_rejects_bad_names(service, bad_name):
    with pytest.raises(AdminValidationError):
        service.create_role(SUPER, "c1", bad_name, None, [], "corr")


def test_create_role_rejects_duplicate_name_case_insensitively(service):
    with pytest.raises(AdminRoleNameExistsError):
        service.create_role(SUPER, "c1", "ops", None, [], "corr")


@pytest.mark.parametrize("page", ["users", "roles", "not_a_page"])
def test_create_role_rejects_non_assignable_pages(service, page):
    with pytest.raises(InvalidPageError):
        service.create_role(SUPER, "c1", "Sneaky", None, [page], "corr")


def test_create_role_rejects_overlong_description(service):
    with pytest.raises(AdminValidationError):
        service.create_role(SUPER, "c1", "Wordy", "x" * 256, [], "corr")


# ---- update ----


def test_update_role_replaces_pages(service, repo, publisher):
    updated = service.update_role(SUPER, "c1", "role-ops", None, None, False, ["inventory"], "corr-1")

    assert updated.pages == ["inventory"]
    assert updated.name == "Ops"
    assert publisher.events[0][0] == "admin.role.updated"


def test_update_role_can_rename_and_clear_description(service, repo):
    repo.roles["role-finance"].description = "old"

    updated = service.update_role(SUPER, "c1", "role-finance", "Accounts", None, True, None, "corr")

    assert updated.name == "Accounts"
    assert updated.description is None


def test_update_role_rename_to_its_own_name_in_other_case_is_fine(service):
    assert service.update_role(SUPER, "c1", "role-ops", "OPS", None, False, None, "corr").name == "OPS"


def test_update_role_rename_clash_is_rejected(service):
    with pytest.raises(AdminRoleNameExistsError):
        service.update_role(SUPER, "c1", "role-finance", "ops", None, False, None, "corr")


def test_update_super_admin_role_is_refused(service):
    with pytest.raises(SystemRoleImmutableError):
        service.update_role(SUPER, "c1", "role-superadmin", None, None, False, ["inventory"], "corr")


def test_update_missing_role_is_not_found(service):
    with pytest.raises(AdminRoleNotFoundError):
        service.update_role(SUPER, "c1", "nope", "Name", None, False, None, "corr")


# ---- delete ----


def test_delete_unused_role(service, repo, publisher):
    service.delete_role(SUPER, "c1", "role-finance", "corr-1")

    assert repo.deleted == ["role-finance"]
    assert publisher.events == [
        ("admin.role.deleted", {"roleId": "role-finance", "name": "Finance", "changedBy": "c1"}, "corr-1")
    ]


def test_delete_role_in_use_is_refused(service, repo):
    with pytest.raises(AdminRoleInUseError):
        service.delete_role(SUPER, "c1", "role-ops", "corr")
    assert repo.deleted == []


def test_delete_super_admin_role_is_refused(service):
    with pytest.raises(SystemRoleImmutableError):
        service.delete_role(SUPER, "c1", "role-superadmin", "corr")


def test_delete_missing_role_is_not_found(service):
    with pytest.raises(AdminRoleNotFoundError):
        service.delete_role(SUPER, "c1", "nope", "corr")
