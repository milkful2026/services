"""Admin "add customer" — against the real SQLAlchemy repository on
SQLite, with fake Inventory and Cognito collaborators."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from adapters.user_repository import (
    SqlAlchemyUserRepository,
    outbox_events_table,
    user_consents_table,
)
from domain.customer_create_service import CustomerCreateService
from domain.customer_status_service import CustomerStatusService
from domain.exceptions import (
    CustomerAlreadyExistsError,
    ExternalServiceUnavailableError,
    NotServiceableError,
    ValidationError,
)
from domain.models import Address, CognitoLogin, ServiceabilityResult

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
MOBILE = "+919812345678"


class FakeInventory:
    def __init__(self, serviceable=True):
        self.serviceable = serviceable
        self.calls = []

    def set_correlation_id(self, correlation_id):
        pass

    def check_serviceability(self, pincode, lat, lng):
        self.calls.append((pincode, lat, lng))
        return ServiceabilityResult(
            serviceable=self.serviceable, zone_id="zone-pune" if self.serviceable else None
        )


class FakeCognito:
    """Records Cognito calls in order. `existing` pre-seeds logins as
    mobile -> enabled."""

    def __init__(self, fail_disable=False, existing=None):
        self.fail_disable = fail_disable
        self.calls: list[tuple] = []
        self.logins: dict[str, dict] = {}
        for i, (mobile, enabled) in enumerate((existing or {}).items()):
            self.logins[mobile] = {"sub": f"11111111-0000-0000-0000-{i:012d}", "enabled": enabled}

    def set_correlation_id(self, correlation_id):
        pass

    def _by_sub(self, sub):
        return next(v for v in self.logins.values() if v["sub"] == sub)

    def find_or_create_user_by_mobile(self, mobile):
        created = mobile not in self.logins
        if created:
            self.calls.append(("create", mobile))
            self.logins[mobile] = {
                "sub": f"00000000-0000-0000-0000-{len(self.logins):012d}",
                "enabled": True,
            }
        login = self.logins[mobile]
        return CognitoLogin(sub=login["sub"], created=created, enabled=login["enabled"])

    def delete_user_by_mobile(self, mobile):
        self.calls.append(("delete", mobile))
        self.logins.pop(mobile, None)

    def sync_profile_attributes(self, cognito_sub, name, default_pincode):
        self.calls.append(("sync", cognito_sub, name, default_pincode))

    def disable_user(self, cognito_sub):
        if self.fail_disable:
            raise ExternalServiceUnavailableError("down")
        self.calls.append(("disable", cognito_sub))
        self._by_sub(cognito_sub)["enabled"] = False

    def enable_user(self, cognito_sub):
        self.calls.append(("enable", cognito_sub))
        self._by_sub(cognito_sub)["enabled"] = True

    @property
    def created(self):
        return [c[1] for c in self.calls if c[0] == "create"]


class FailingRegisterRepository(SqlAlchemyUserRepository):
    def register(self, **kwargs):
        raise ExternalServiceUnavailableError("db down")


@pytest.fixture
def repository(sqlite_engine):
    return SqlAlchemyUserRepository(engine=sqlite_engine)


def _service(repository, inventory=None, cognito=None):
    inventory = inventory or FakeInventory()
    cognito = cognito or FakeCognito()
    status = CustomerStatusService(repository, cognito)
    return CustomerCreateService(repository, inventory, cognito, status), inventory, cognito


def _address(**overrides):
    values = dict(
        lines=["Flat 402, Sai Heights", "Baner Road"], city="Pune", state="Maharashtra",
        pincode="411045", lat=18.559, lng=73.7868, landmark="Near the park",
    )
    values.update(overrides)
    return Address(**values)


def _create(service, **overrides):
    values = dict(
        name="Asha Patil", mobile=MOBILE, email="Asha@Example.com",
        address=_address(), status="Active", reason=None, until=None,
        actor_admin_id="admin-1", now=NOW,
    )
    values.update(overrides)
    return service.create_customer(**values)


def _count(repository):
    return repository.list_customers(None, None, 1, 10).total


def test_creates_an_active_customer_like_app_sign_up(repository, sqlite_engine):
    service, inventory, cognito = _service(repository)

    account = _create(service)

    assert (account.name, account.mobile, account.email) == (
        "Asha Patil", MOBILE, "asha@example.com"
    )
    assert account.status == "Active"
    assert account.account_type == "B2C"
    assert account.status_history == []
    [address] = account.addresses
    assert address.lines == ["Flat 402, Sai Heights", "Baner Road"]
    assert address.is_default is True
    assert inventory.calls == [("411045", 18.559, 73.7868)]
    assert cognito.created == [MOBILE]
    assert ("sync", account.cognito_sub, "Asha Patil", "411045") in cognito.calls
    assert not any(c[0] == "disable" for c in cognito.calls)
    with sqlite_engine.connect() as conn:
        [event] = conn.execute(select(outbox_events_table)).fetchall()
        consents = conn.execute(select(user_consents_table)).fetchall()
    assert event.type == "UserRegistered"
    assert event.payload == {
        "userId": account.cognito_sub, "mobile": MOBILE, "defaultPincode": "411045",
    }
    assert consents == []  # the customer hasn't accepted anything themselves


def test_b2b_account_type(repository):
    service, _, _ = _service(repository)

    account = _create(service, name="Rohan Enterprises", account_type="B2B")

    assert account.account_type == "B2B"


def test_suspended_start_is_saved_with_the_account_and_login_blocked_first(
    repository, sqlite_engine
):
    service, _, cognito = _service(repository)

    account = _create(service, status="Suspended", reason="Unpaid dues", until=date(2026, 12, 20))

    assert account.status == "Suspended"
    assert account.status_reason == "Unpaid dues"
    assert account.suspended_until == date(2026, 12, 20)
    [entry] = account.status_history
    assert (entry.previous_status, entry.new_status, entry.reason, entry.actor_admin_id) == (
        "Active", "Suspended", "Unpaid dues", "admin-1"
    )
    # Disabled before anything was saved: never an Active account with a login.
    assert [c[0] for c in cognito.calls][:2] == ["create", "disable"]
    with sqlite_engine.connect() as conn:
        types = sorted(r.type for r in conn.execute(select(outbox_events_table)))
    assert types == ["UserRegistered", "user.status.changed"]


def test_deactivated_start(repository):
    service, _, cognito = _service(repository)

    account = _create(service, status="Deactivated", reason="Moved away")

    assert account.status == "Deactivated"
    assert account.suspended_until is None
    assert account.status_history[0].reason == "Moved away"
    assert ("disable", account.cognito_sub) in cognito.calls


def test_login_block_failure_creates_nothing_and_removes_the_new_login(repository):
    service, _, cognito = _service(repository, cognito=FakeCognito(fail_disable=True))

    with pytest.raises(ExternalServiceUnavailableError):
        _create(service, status="Deactivated", reason="Moved away")

    assert _count(repository) == 0
    assert cognito.logins == {}  # the login this add made is gone


def test_db_failure_removes_a_login_this_add_created(sqlite_engine):
    service, _, cognito = _service(FailingRegisterRepository(engine=sqlite_engine))

    with pytest.raises(ExternalServiceUnavailableError):
        _create(service)

    assert cognito.calls[-1] == ("delete", MOBILE)
    assert cognito.logins == {}


def test_db_failure_puts_a_reused_login_back_as_it_was(sqlite_engine):
    cognito = FakeCognito(existing={MOBILE: True})
    service, _, _ = _service(FailingRegisterRepository(engine=sqlite_engine), cognito=cognito)

    with pytest.raises(ExternalServiceUnavailableError):
        _create(service, status="Deactivated", reason="Moved away")

    assert ("delete", MOBILE) not in cognito.calls
    assert cognito.logins[MOBILE]["enabled"] is True  # disabled, then put back


def test_reuses_a_half_signed_up_login_and_enables_it_for_an_active_customer(repository):
    cognito = FakeCognito(existing={MOBILE: False})
    service, _, _ = _service(repository, cognito=cognito)

    account = _create(service)

    assert cognito.created == []
    assert account.cognito_sub == cognito.logins[MOBILE]["sub"]
    assert cognito.logins[MOBILE]["enabled"] is True


def test_failure_after_the_save_still_returns_the_created_customer(repository):
    service, _, _ = _service(repository)

    def broken_detail(customer_id):
        raise ExternalServiceUnavailableError("db blip")

    service._status_service.get_customer_detail = broken_detail

    account = _create(service, status="Suspended", reason="Dues", until=date(2026, 12, 20))

    assert (account.name, account.status, account.suspended_until) == (
        "Asha Patil", "Suspended", date(2026, 12, 20)
    )
    assert repository.get_customer_by_id(account.id).status == "Suspended"


@pytest.mark.parametrize(
    "overrides",
    [
        dict(name="A"),
        dict(mobile="9812345678"),
        dict(mobile="+91981234567"),
        dict(email="not-an-email"),
        dict(address=_address(pincode="4110")),
        dict(address=_address(lines=[" "])),
        dict(status="Banned"),
        dict(account_type="Wholesale"),
        dict(status="Suspended", reason="x", until=None),
        dict(status="Suspended", reason="x", until=date(2026, 12, 6)),
        dict(status="Suspended", reason=" ", until=date(2026, 12, 20)),
        dict(status="Deactivated", reason=None),
    ],
)
def test_invalid_input_creates_nothing(repository, overrides):
    service, inventory, cognito = _service(repository)

    with pytest.raises(ValidationError):
        _create(service, **overrides)

    assert inventory.calls == [] and cognito.calls == []
    assert _count(repository) == 0


def test_duplicate_mobile_is_rejected_before_anything_is_created(repository):
    service, inventory, cognito = _service(repository)
    _create(service)

    with pytest.raises(CustomerAlreadyExistsError):
        _create(service, name="Someone Else")

    assert cognito.created == [MOBILE]
    assert ("delete", MOBILE) not in cognito.calls
    assert len(inventory.calls) == 1
    assert _count(repository) == 1


def test_mobile_taken_by_another_login_in_a_race_is_409_and_cleaned_up(repository):
    # Two adds (or an add and an app sign-up on another login) pass the
    # duplicate check together: the unique mobile index stops the second.
    service, _, cognito = _service(repository)
    repository.register(
        cognito_sub="99999999-0000-0000-0000-000000000000", mobile=MOBILE,
        name="Earlier", email=None, addresses=[_address(is_default=True)],
        preferred_slot_id=None, consents=[], outbox_event_type="UserRegistered",
        outbox_payload={},
    )
    real_lookup = repository.find_customer_id_by_mobile
    lookups = iter([None])  # the pre-check loses the race; later lookups are real
    repository.find_customer_id_by_mobile = lambda m: next(lookups, real_lookup(m))

    with pytest.raises(CustomerAlreadyExistsError):
        _create(service)

    assert cognito.calls[-1] == ("delete", MOBILE)
    assert _count(repository) == 1


def test_unserviceable_pincode_creates_nothing(repository):
    service, _, cognito = _service(repository, inventory=FakeInventory(serviceable=False))

    with pytest.raises(NotServiceableError):
        _create(service)

    assert cognito.calls == []
    assert _count(repository) == 0
