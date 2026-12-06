import uuid

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from adapters.admin_user_repository import SqlAlchemyAdminUserRepository, admin_user_table
from domain.admin_exceptions import AdminEmailExistsError, AdminRoleNotFoundError, LastSuperAdminError
from domain.admin_models import AdminStatus, AdminUser
from domain.exceptions import ExternalServiceUnavailableError


@pytest.fixture
def repository(admin_sqlite_engine):
    return SqlAlchemyAdminUserRepository(engine=admin_sqlite_engine)


def _admin(**overrides) -> AdminUser:
    defaults = dict(
        id=str(uuid.uuid4()),
        cognito_sub=str(uuid.uuid4()),
        name="Priya Sharma",
        email="priya@freshoza.in",
        roles=["Ops"],
        status=AdminStatus.PENDING,
        ip_allowlist=[],
        max_concurrent_sessions=None,
        created_by=None,
    )
    defaults.update(overrides)
    return AdminUser(**defaults)


def test_create_and_get_by_email(repository):
    created = repository.create(_admin())

    found = repository.get_by_email("PRIYA@freshoza.in")  # case-insensitive per spec §7
    assert found is not None
    assert found.id == created.id
    assert found.roles == ["Ops"]
    assert found.status == AdminStatus.PENDING


def test_get_by_id_returns_none_when_absent(repository):
    assert repository.get_by_id("does-not-exist") is None


def test_get_by_cognito_sub_finds_the_row(repository):
    created = repository.create(_admin(cognito_sub="sub-xyz"))

    found = repository.get_by_cognito_sub("sub-xyz")

    assert found is not None
    assert found.id == created.id


def test_get_by_cognito_sub_returns_none_when_absent(repository):
    assert repository.get_by_cognito_sub("no-such-sub") is None


def test_create_duplicate_email_raises_conflict(repository):
    repository.create(_admin(email="dup@freshoza.in", cognito_sub="sub-1"))

    with pytest.raises(AdminEmailExistsError):
        repository.create(_admin(email="dup@freshoza.in", cognito_sub="sub-2"))


def test_list_filters_by_role_and_status(repository):
    repository.create(_admin(email="a@freshoza.in", cognito_sub="s1", roles=["Ops"], status=AdminStatus.ACTIVE))
    repository.create(
        _admin(email="b@freshoza.in", cognito_sub="s2", roles=["Finance"], status=AdminStatus.ACTIVE)
    )
    repository.create(
        _admin(email="c@freshoza.in", cognito_sub="s3", roles=["Ops"], status=AdminStatus.DEACTIVATED)
    )

    page = repository.list(role="Ops", status="Active", search=None, page=1, page_size=20)

    assert page.total == 1
    assert page.items[0].email == "a@freshoza.in"


def test_list_search_matches_name_or_email(repository):
    repository.create(_admin(email="ravi@freshoza.in", cognito_sub="s1", name="Ravi Kumar"))
    repository.create(_admin(email="anita@freshoza.in", cognito_sub="s2", name="Anita Rao"))

    page = repository.list(role=None, status=None, search="ravi", page=1, page_size=20)

    assert page.total == 1
    assert page.items[0].name == "Ravi Kumar"


def test_list_paginates(repository):
    for i in range(5):
        repository.create(_admin(email=f"user{i}@freshoza.in", cognito_sub=f"sub-{i}"))

    page1 = repository.list(role=None, status=None, search=None, page=1, page_size=2)
    page2 = repository.list(role=None, status=None, search=None, page=2, page_size=2)

    assert page1.total == 5
    assert len(page1.items) == 2
    assert len(page2.items) == 2
    assert {i.id for i in page1.items}.isdisjoint({i.id for i in page2.items})


def test_update_role_and_config_partial_update(repository):
    created = repository.create(_admin(email="x@freshoza.in", cognito_sub="s1", roles=["Ops"]))

    updated = repository.update_role_and_config(
        created.id,
        roles=["Finance"],
        ip_allowlist=None,
        max_concurrent_sessions=None,
        max_concurrent_sessions_set=False,
    )

    assert updated.roles == ["Finance"]
    assert updated.ip_allowlist == []  # untouched, still empty


def test_update_role_and_config_sets_ip_allowlist_and_max_sessions(repository):
    created = repository.create(_admin(email="y@freshoza.in", cognito_sub="s1"))

    updated = repository.update_role_and_config(
        created.id,
        roles=None,
        ip_allowlist=["10.0.0.0/24"],
        max_concurrent_sessions=3,
        max_concurrent_sessions_set=True,
    )

    assert updated.ip_allowlist == ["10.0.0.0/24"]
    assert updated.max_concurrent_sessions == 3
    assert updated.roles == ["Ops"]  # untouched


def test_update_role_and_config_can_clear_max_concurrent_sessions(repository):
    created = repository.create(_admin(email="z@freshoza.in", cognito_sub="s1", max_concurrent_sessions=5))

    updated = repository.update_role_and_config(
        created.id,
        roles=None,
        ip_allowlist=None,
        max_concurrent_sessions=None,
        max_concurrent_sessions_set=True,
    )

    assert updated.max_concurrent_sessions is None


def test_set_status_and_set_last_login_now(repository):
    created = repository.create(_admin(email="w@freshoza.in", cognito_sub="s1", status=AdminStatus.PENDING))

    repository.set_status(created.id, "Active")
    repository.set_last_login_now(created.id)

    reloaded = repository.get_by_id(created.id)
    assert reloaded.status == AdminStatus.ACTIVE
    assert reloaded.last_login_at is not None


def test_count_active_super_admins(repository):
    repository.create(
        _admin(email="s1@freshoza.in", cognito_sub="s1", roles=["SuperAdmin"], status=AdminStatus.ACTIVE)
    )
    repository.create(
        _admin(email="s2@freshoza.in", cognito_sub="s2", roles=["SuperAdmin"], status=AdminStatus.PENDING)
    )
    repository.create(
        _admin(email="s3@freshoza.in", cognito_sub="s3", roles=["Ops"], status=AdminStatus.ACTIVE)
    )

    assert repository.count_active_super_admins() == 1


def test_status_check_constraint_rejects_invalid_value(repository, admin_sqlite_engine):
    with pytest.raises(IntegrityError):
        with admin_sqlite_engine.begin() as conn:
            conn.execute(
                admin_user_table.insert().values(
                    id=str(uuid.uuid4()),
                    cognito_sub="bad-sub",
                    name="Bad",
                    email="bad@freshoza.in",
                    status="NotAStatus",
                )
            )


def test_create_with_multiple_roles_returns_them_alphabetically(repository):
    created = repository.create(_admin(email="multi@freshoza.in", cognito_sub="m1", roles=["Ops", "Finance"]))

    assert created.roles == ["Finance", "Ops"]
    assert repository.get_by_cognito_sub("m1").roles == ["Finance", "Ops"]


def test_create_with_unknown_role_raises_and_writes_nothing(repository):
    with pytest.raises(AdminRoleNotFoundError):
        repository.create(_admin(email="ghost@freshoza.in", cognito_sub="g1", roles=["NoSuchRole"]))

    # User row and role rows are one transaction: nothing half-written.
    assert repository.get_by_email("ghost@freshoza.in") is None


def test_update_replaces_the_whole_role_list(repository):
    created = repository.create(_admin(email="r@freshoza.in", cognito_sub="r1", roles=["Ops", "Finance"]))

    updated = repository.update_role_and_config(
        created.id, roles=["Support"], ip_allowlist=None, max_concurrent_sessions=None, max_concurrent_sessions_set=False
    )

    assert updated.roles == ["Support"]


def test_list_role_filter_matches_any_of_a_users_roles(repository):
    repository.create(_admin(email="both@freshoza.in", cognito_sub="b1", roles=["Ops", "Finance"]))
    repository.create(_admin(email="fin@freshoza.in", cognito_sub="b2", roles=["Finance"]))

    page = repository.list(role="ops", status=None, search=None, page=1, page_size=20)

    assert [a.email for a in page.items] == ["both@freshoza.in"]
    assert page.items[0].roles == ["Finance", "Ops"]


def test_get_by_email_fails_closed_on_db_error(repository, admin_sqlite_engine, monkeypatch):
    def _raise(*args, **kwargs):
        raise OperationalError("connect", {}, Exception("db down"))

    monkeypatch.setattr(admin_sqlite_engine, "connect", _raise)

    with pytest.raises(ExternalServiceUnavailableError):
        repository.get_by_email("x@freshoza.in")


def test_demoting_the_last_active_super_admin_is_refused_and_rolled_back(repository):
    only = repository.create(_admin(email="sa@freshoza.in", cognito_sub="sa", roles=["SuperAdmin"], status=AdminStatus.ACTIVE))

    with pytest.raises(LastSuperAdminError):
        repository.update_role_and_config(
            only.id, roles=["Ops"], ip_allowlist=None, max_concurrent_sessions=None, max_concurrent_sessions_set=False
        )

    assert repository.get_by_id(only.id).roles == ["SuperAdmin"]


def test_demoting_one_of_two_super_admins_is_allowed(repository):
    a = repository.create(_admin(email="a@freshoza.in", cognito_sub="a", roles=["SuperAdmin"], status=AdminStatus.ACTIVE))
    repository.create(_admin(email="b@freshoza.in", cognito_sub="b", roles=["SuperAdmin"], status=AdminStatus.ACTIVE))

    updated = repository.update_role_and_config(
        a.id, roles=["Ops"], ip_allowlist=None, max_concurrent_sessions=None, max_concurrent_sessions_set=False
    )

    assert updated.roles == ["Ops"]


def test_deactivating_the_last_active_super_admin_is_refused_and_rolled_back(repository):
    only = repository.create(_admin(email="sa@freshoza.in", cognito_sub="sa", roles=["SuperAdmin"], status=AdminStatus.ACTIVE))

    with pytest.raises(LastSuperAdminError):
        repository.set_status(only.id, AdminStatus.DEACTIVATED.value)

    assert repository.get_by_id(only.id).status == AdminStatus.ACTIVE


def test_get_names_by_ids_returns_only_known_ids(repository):
    a = repository.create(_admin(email="a@freshoza.in", cognito_sub="na", name="Asha Rao"))
    b = repository.create(_admin(email="b@freshoza.in", cognito_sub="nb", name="Bala K"))

    assert repository.get_names_by_ids([a.id, b.id, "missing"]) == {a.id: "Asha Rao", b.id: "Bala K"}
    assert repository.get_names_by_ids([]) == {}
