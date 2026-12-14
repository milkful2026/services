import uuid

import pytest
from sqlalchemy.exc import OperationalError

from adapters.admin_role_repository import SqlAlchemyAdminRoleRepository
from adapters.admin_user_repository import SqlAlchemyAdminUserRepository
from domain.admin_exceptions import AdminRoleInUseError, AdminRoleNameExistsError, AdminRoleNotFoundError
from domain.admin_models import AdminStatus, AdminUser
from domain.exceptions import ExternalServiceUnavailableError


@pytest.fixture
def roles(admin_sqlite_engine):
    return SqlAlchemyAdminRoleRepository(engine=admin_sqlite_engine)


@pytest.fixture
def users(admin_sqlite_engine):
    return SqlAlchemyAdminUserRepository(engine=admin_sqlite_engine)


def _create_user(users, roles_list, email="u@freshoza.in"):
    return users.create(
        AdminUser(
            id=str(uuid.uuid4()),
            cognito_sub=str(uuid.uuid4()),
            name="User",
            email=email,
            status=AdminStatus.ACTIVE,
            roles=roles_list,
        )
    )


def test_schema_starts_with_the_five_seeded_roles(roles):
    listed = roles.list_roles()

    # Built-in role first, then alphabetical.
    assert [r.name for r in listed] == ["SuperAdmin", "Finance", "Marketing", "Ops", "Support"]
    assert listed[0].is_system is True
    ops = next(r for r in listed if r.name == "Ops")
    assert ops.pages == [  # display order
        "customer_accounts", "inventory", "catalog", "orders", "transactions",
    ]


def test_create_get_and_find_by_name(roles):
    created = roles.create_role("Warehouse", "Stock team", ["inventory", "catalog"])

    assert created.is_system is False
    assert sorted(created.pages) == ["catalog", "inventory"]
    assert roles.get_role(created.id).name == "Warehouse"
    assert roles.get_role_by_name("WAREHOUSE").id == created.id
    assert roles.get_role("missing") is None


def test_duplicate_name_is_rejected_case_insensitively(roles):
    with pytest.raises(AdminRoleNameExistsError):
        roles.create_role("ops", None, [])


def test_update_replaces_pages_and_renames(roles):
    created = roles.create_role("Warehouse", None, ["inventory"])

    updated = roles.update_role(created.id, name="Stores", description="x", description_set=True, pages=["catalog"])

    assert updated.name == "Stores"
    assert updated.description == "x"
    assert updated.pages == ["catalog"]


def test_update_with_nothing_set_leaves_role_untouched(roles):
    created = roles.create_role("Warehouse", "desc", ["inventory"])

    updated = roles.update_role(created.id, name=None, description=None, description_set=False, pages=None)

    assert (updated.name, updated.description, updated.pages) == ("Warehouse", "desc", ["inventory"])


def test_pages_for_roles_is_the_union(roles):
    roles.create_role("Warehouse", None, ["inventory"])
    roles.create_role("Sellers", None, ["catalog"])

    assert roles.pages_for_roles(["warehouse", "Sellers"]) == {"inventory", "catalog"}
    assert roles.pages_for_roles([]) == set()


def test_user_count_and_delete_refused_while_assigned(roles, users):
    warehouse = roles.create_role("Warehouse", None, ["inventory"])
    _create_user(users, ["Warehouse", "Ops"])

    assert roles.get_role(warehouse.id).user_count == 1
    with pytest.raises(AdminRoleInUseError):
        roles.delete_role(warehouse.id)


def test_delete_removes_role_and_its_pages(roles):
    warehouse = roles.create_role("Warehouse", None, ["inventory"])

    roles.delete_role(warehouse.id)

    assert roles.get_role(warehouse.id) is None
    assert roles.pages_for_roles(["Warehouse"]) == set()


def test_reads_fail_closed_on_db_error(roles, admin_sqlite_engine, monkeypatch):
    def _raise(*args, **kwargs):
        raise OperationalError("connect", {}, Exception("db down"))

    monkeypatch.setattr(admin_sqlite_engine, "connect", _raise)

    with pytest.raises(ExternalServiceUnavailableError):
        roles.list_roles()


def test_update_of_a_missing_role_is_not_found_and_writes_nothing(roles):
    with pytest.raises(AdminRoleNotFoundError):
        roles.update_role("no-such-role", name="X1", description=None, description_set=False, pages=["inventory"])

    assert roles.get_role("no-such-role") is None
