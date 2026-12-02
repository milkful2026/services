"""Domain-level tests for AdminUserService, using simple in-memory fakes
for the adapter ports — same style as test_otp_service.py /
test_login_service.py."""

import uuid

import pytest

from domain.admin_exceptions import (
    AdminEmailExistsError,
    AdminForbiddenError,
    AdminNotFoundError,
    AdminValidationError,
    InvalidCidrError,
    InvalidRoleError,
    LastSuperAdminError,
    SelfDeactivationError,
    SelfRoleChangeError,
)
from domain.admin_models import AdminRoleDefinition, AdminStatus, AdminUser, AdminUserPage
from domain.admin_users.user_service import AdminUserService

SUPER = ["SuperAdmin"]
OPS = ["Ops"]


class FakeAdminRepo:
    def __init__(self):
        self.by_id: dict[str, AdminUser] = {}
        self.by_email: dict[str, str] = {}

    def get_by_email(self, email: str):
        admin_id = self.by_email.get(email.lower())
        return self.by_id.get(admin_id) if admin_id else None

    def get_by_id(self, admin_id: str):
        return self.by_id.get(admin_id)

    def create(self, admin: AdminUser) -> AdminUser:
        if admin.email.lower() in self.by_email:
            raise AdminEmailExistsError()
        self.by_id[admin.id] = admin
        self.by_email[admin.email.lower()] = admin.id
        return admin

    def list(self, role, status, search, page, page_size):
        items = list(self.by_id.values())
        if role:
            items = [a for a in items if role.lower() in {r.lower() for r in a.roles}]
        if status:
            items = [a for a in items if a.status.value == status]
        if search:
            items = [a for a in items if search.lower() in a.name.lower() or search.lower() in a.email.lower()]
        total = len(items)
        start = (page - 1) * page_size
        return AdminUserPage(items=items[start : start + page_size], total=total, page=page, page_size=page_size)

    def update_role_and_config(self, admin_id, roles, ip_allowlist, max_concurrent_sessions, max_concurrent_sessions_set):
        admin = self.by_id[admin_id]
        if roles is not None:
            admin.roles = list(roles)
        if ip_allowlist is not None:
            admin.ip_allowlist = ip_allowlist
        if max_concurrent_sessions_set:
            admin.max_concurrent_sessions = max_concurrent_sessions
        return admin

    def set_status(self, admin_id, status):
        self.by_id[admin_id].status = AdminStatus(status)

    def count_active_super_admins(self):
        return sum(1 for a in self.by_id.values() if a.is_super_admin and a.status == AdminStatus.ACTIVE)


class FakeRoleRepo:
    def __init__(self, names=("SuperAdmin", "Ops", "Finance", "Support", "Marketing")):
        self.roles = {n.lower(): AdminRoleDefinition(id=f"role-{n.lower()}", name=n) for n in names}

    def get_role_by_name(self, name):
        return self.roles.get(name.lower())


class FakeCognito:
    def __init__(self):
        self.created_emails: list[str] = []
        self.deleted_emails: list[str] = []
        self.global_signed_out: list[str] = []

    def admin_create_user(self, email: str, name: str) -> str:
        if email in self.created_emails:
            raise AdminEmailExistsError()
        self.created_emails.append(email)
        return f"sub-{email}"

    def admin_delete_user(self, email: str) -> None:
        self.deleted_emails.append(email)
        if email in self.created_emails:
            self.created_emails.remove(email)

    def global_sign_out(self, email: str) -> None:
        self.global_signed_out.append(email)


class FakeSessionRegistry:
    def __init__(self):
        self.invalidated: list[str] = []

    def invalidate_all(self, admin_id: str) -> None:
        self.invalidated.append(admin_id)


class FakeEventPublisher:
    def __init__(self):
        self.events: list[tuple] = []

    def publish_admin_event(self, event_type, payload, correlation_id) -> None:
        self.events.append((event_type, payload, correlation_id))


@pytest.fixture
def deps():
    return {
        "admin_repo": FakeAdminRepo(),
        "cognito": FakeCognito(),
        "session_registry": FakeSessionRegistry(),
        "event_publisher": FakeEventPublisher(),
        "role_repo": FakeRoleRepo(),
    }


@pytest.fixture
def service(deps):
    return AdminUserService(**deps)


def _seed_admin(deps, **overrides) -> AdminUser:
    defaults = dict(
        id=str(uuid.uuid4()),
        cognito_sub="sub-1",
        name="Existing Admin",
        email="existing@freshoza.in",
        roles=["Ops"],
        status=AdminStatus.ACTIVE,
        ip_allowlist=[],
        max_concurrent_sessions=None,
        created_by=None,
    )
    defaults.update(overrides)
    admin = AdminUser(**defaults)
    deps["admin_repo"].by_id[admin.id] = admin
    deps["admin_repo"].by_email[admin.email.lower()] = admin.id
    return admin


def _update(service, caller_roles, target_id, **kwargs):
    params = dict(
        roles=None, ip_allowlist=None, ip_allowlist_set=False,
        max_concurrent_sessions=None, max_concurrent_sessions_set=False, correlation_id="corr-1",
    )
    params.update(kwargs)
    return service.update_admin(caller_roles, "caller-1", target_id, **params)


# ---- create_admin ----


def test_create_admin_requires_super_admin(service):
    with pytest.raises(AdminForbiddenError):
        service.create_admin(OPS, "caller-1", "New Admin", "new@freshoza.in", ["Ops"], "corr-1")


def test_super_admin_holding_other_roles_too_is_still_super_admin(service):
    created = service.create_admin(["Ops", "SuperAdmin"], "caller-1", "New", "n@freshoza.in", ["Ops"], "corr-1")
    assert created.roles == ["Ops"]


def test_create_admin_rejects_unknown_role(service):
    with pytest.raises(InvalidRoleError):
        service.create_admin(SUPER, "caller-1", "New Admin", "new@freshoza.in", ["NotARole"], "corr-1")


def test_create_admin_requires_at_least_one_role(service):
    with pytest.raises(InvalidRoleError):
        service.create_admin(SUPER, "caller-1", "New Admin", "new@freshoza.in", [], "corr-1")


def test_create_admin_rejects_invalid_email(service):
    with pytest.raises(AdminValidationError):
        service.create_admin(SUPER, "caller-1", "New Admin", "not-an-email", ["Ops"], "corr-1")


def test_create_admin_success_creates_cognito_user_aurora_row_and_emits_event(service, deps):
    created = service.create_admin(
        SUPER, "caller-1", "New Admin", "New@Freshoza.in", ["ops", "Finance", "OPS"], "corr-1"
    )

    assert created.status == AdminStatus.PENDING
    # Stored names, de-duplicated, alphabetical.
    assert created.roles == ["Finance", "Ops"]
    assert "new@freshoza.in" in deps["cognito"].created_emails
    assert (
        "admin.user.created",
        {"adminId": created.id, "email": "new@freshoza.in", "roles": ["Finance", "Ops"], "createdBy": "caller-1"},
        "corr-1",
    ) in deps["event_publisher"].events


def test_create_admin_compensates_cognito_when_aurora_insert_fails(service, deps):
    def _fail_create(admin):
        raise RuntimeError("aurora unavailable")

    deps["admin_repo"].create = _fail_create

    with pytest.raises(RuntimeError):
        service.create_admin(SUPER, "caller-1", "New Admin", "compensated@freshoza.in", ["Ops"], "corr-1")

    assert "compensated@freshoza.in" in deps["cognito"].deleted_emails
    assert deps["event_publisher"].events == []


def test_create_admin_validates_roles_before_touching_cognito(service, deps):
    with pytest.raises(InvalidRoleError):
        service.create_admin(SUPER, "caller-1", "New Admin", "early@freshoza.in", ["Nope"], "corr-1")

    assert deps["cognito"].created_emails == []


def test_create_admin_duplicate_email_returns_conflict(service):
    service.create_admin(SUPER, "caller-1", "First", "dup@freshoza.in", ["Ops"], "corr-1")

    with pytest.raises(AdminEmailExistsError):
        service.create_admin(SUPER, "caller-1", "Second", "dup@freshoza.in", ["Ops"], "corr-1")


# ---- list_admins ----


def test_list_admins_requires_super_admin(service):
    with pytest.raises(AdminForbiddenError):
        service.list_admins(OPS, role=None, status=None, search=None, page=1, page_size=20)


def test_list_admins_returns_page(service, deps):
    _seed_admin(deps, email="a@freshoza.in", roles=["Ops"])
    _seed_admin(deps, email="b@freshoza.in", roles=["Finance"])

    page = service.list_admins(SUPER, role="Ops", status=None, search=None, page=1, page_size=20)

    assert page.total == 1
    assert page.items[0].email == "a@freshoza.in"


def test_list_admins_rejects_bad_page_size(service):
    with pytest.raises(AdminValidationError):
        service.list_admins(SUPER, role=None, status=None, search=None, page=1, page_size=0)


# ---- update_admin ----


def test_update_admin_requires_super_admin(service, deps):
    target = _seed_admin(deps)
    with pytest.raises(AdminForbiddenError):
        _update(service, OPS, target.id, roles=["Finance"])


def test_update_admin_not_found(service):
    with pytest.raises(AdminNotFoundError):
        _update(service, SUPER, "no-such-id")


def test_update_admin_role_change_emits_event_and_invalidates_session(service, deps):
    target = _seed_admin(deps, roles=["Ops"])

    updated = _update(service, SUPER, target.id, roles=["Finance", "Ops"])

    assert updated.roles == ["Finance", "Ops"]
    assert target.email in deps["cognito"].global_signed_out
    assert target.id in deps["session_registry"].invalidated
    assert (
        "admin.role.assigned",
        {
            "adminId": target.id,
            "email": target.email,
            "roles": ["Finance", "Ops"],
            "previousRoles": ["Ops"],
            "changedBy": "caller-1",
        },
        "corr-1",
    ) in deps["event_publisher"].events


def test_update_admin_same_roles_in_any_order_is_not_a_change(service, deps):
    target = _seed_admin(deps, roles=["Finance", "Ops"])

    _update(service, SUPER, target.id, roles=["Ops", "finance"])

    assert deps["event_publisher"].events == []
    assert deps["cognito"].global_signed_out == []


def test_update_admin_rejects_empty_role_list(service, deps):
    target = _seed_admin(deps)
    with pytest.raises(InvalidRoleError):
        _update(service, SUPER, target.id, roles=[])


def test_update_admin_cannot_remove_super_admin_from_last_active_super_admin(service, deps):
    target = _seed_admin(deps, roles=["SuperAdmin"])

    with pytest.raises(LastSuperAdminError):
        _update(service, SUPER, target.id, roles=["Ops"])

    assert target.roles == ["SuperAdmin"]


def test_update_admin_can_remove_super_admin_when_another_remains(service, deps):
    target = _seed_admin(deps, email="one@freshoza.in", roles=["SuperAdmin"])
    _seed_admin(deps, email="two@freshoza.in", cognito_sub="sub-2", roles=["SuperAdmin"])

    updated = _update(service, SUPER, target.id, roles=["Ops"])

    assert updated.roles == ["Ops"]


def test_update_admin_sets_ip_allowlist(service, deps):
    target = _seed_admin(deps)

    updated = _update(service, SUPER, target.id, ip_allowlist=["10.0.0.0/24"], ip_allowlist_set=True)

    assert updated.ip_allowlist == ["10.0.0.0/24"]
    assert updated.roles == ["Ops"]


def test_update_admin_rejects_malformed_cidr(service, deps):
    target = _seed_admin(deps)

    with pytest.raises(InvalidCidrError):
        _update(service, SUPER, target.id, ip_allowlist=["not-a-cidr"], ip_allowlist_set=True)


# ---- deactivate_admin / reactivate_admin ----


def test_deactivate_admin_requires_super_admin(service, deps):
    target = _seed_admin(deps)
    with pytest.raises(AdminForbiddenError):
        service.deactivate_admin(OPS, "caller-1", target.id, "corr-1")


def test_deactivate_admin_cannot_deactivate_self(service, deps):
    target = _seed_admin(deps)
    with pytest.raises(SelfDeactivationError):
        service.deactivate_admin(SUPER, target.id, target.id, "corr-1")


def test_deactivate_admin_not_found(service):
    with pytest.raises(AdminNotFoundError):
        service.deactivate_admin(SUPER, "caller-1", "no-such-id", "corr-1")


def test_deactivate_admin_success_revokes_sessions_and_emits_event(service, deps):
    target = _seed_admin(deps, status=AdminStatus.ACTIVE)

    result = service.deactivate_admin(SUPER, "caller-1", target.id, "corr-1")

    assert result.status == AdminStatus.DEACTIVATED
    assert target.email in deps["cognito"].global_signed_out
    assert target.id in deps["session_registry"].invalidated
    assert ("admin.user.deactivated", {"adminId": target.id, "email": target.email}, "corr-1") in deps[
        "event_publisher"
    ].events


def test_reactivate_admin_requires_super_admin(service, deps):
    target = _seed_admin(deps, status=AdminStatus.DEACTIVATED)
    with pytest.raises(AdminForbiddenError):
        service.reactivate_admin(OPS, target.id, "corr-1")


def test_reactivate_admin_success_emits_event(service, deps):
    target = _seed_admin(deps, status=AdminStatus.DEACTIVATED)

    result = service.reactivate_admin(SUPER, target.id, "corr-1")

    assert result.status == AdminStatus.ACTIVE
    assert ("admin.user.reactivated", {"adminId": target.id, "email": target.email}, "corr-1") in deps[
        "event_publisher"
    ].events


def test_update_admin_cannot_change_own_roles(service, deps):
    me = _seed_admin(deps, roles=["SuperAdmin"])
    _seed_admin(deps, email="other@freshoza.in", cognito_sub="sub-2", roles=["SuperAdmin"])

    with pytest.raises(SelfRoleChangeError):
        service.update_admin(
            SUPER, me.id, me.id, roles=["Ops"], ip_allowlist=None, ip_allowlist_set=False,
            max_concurrent_sessions=None, max_concurrent_sessions_set=False, correlation_id="corr-1",
        )
    assert me.roles == ["SuperAdmin"]
