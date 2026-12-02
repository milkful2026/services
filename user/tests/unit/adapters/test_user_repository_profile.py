"""Profile editing in SqlAlchemyUserRepository: every change writes a
history snapshot in the same transaction, scoped to the caller's own
data."""

import pytest

from adapters.user_repository import SqlAlchemyUserRepository, user_profile_history_table
from domain.exceptions import AddressNotFoundError, DefaultAddressDeleteError, UserNotFoundError
from domain.models import Address, Consent


@pytest.fixture
def repo(sqlite_engine):
    return SqlAlchemyUserRepository(engine=sqlite_engine)


def _address(**overrides) -> Address:
    defaults = dict(
        lines=["12 MG Road"], city="Bangalore", state="Karnataka", pincode="560001",
        lat=12.9716, lng=77.5946, is_default=True, zone_id="zone-blr",
    )
    defaults.update(overrides)
    return Address(**defaults)


def _register(repo, sub="sub-1", mobile="+919876543210", name="Priya", email="priya@freshoza.in") -> str:
    return repo.register(
        cognito_sub=sub, mobile=mobile, name=name, email=email, addresses=[_address()],
        preferred_slot_id=None, consents=[Consent(type="TERMS", accepted_at="2026-07-20T10:00:00Z")],
        outbox_event_type="UserRegistered", outbox_payload={"userId": sub},
    ).user_id


def test_profile_read_includes_email_and_every_address(repo):
    _register(repo)

    profile = repo.get_profile_by_sub("sub-1")

    assert profile.email == "priya@freshoza.in"
    assert [a.lines for a in profile.addresses] == [["12 MG Road"]]
    assert profile.addresses[0].is_default is True


def test_update_profile_snapshots_old_and_new_values(repo):
    user_id = _register(repo)

    changes = repo.update_profile("sub-1", "Priya Sharma", "new@freshoza.in", email_set=True)

    assert [(c.field, c.old_value, c.new_value) for c in changes] == [
        ("name", {"value": "Priya"}, {"value": "Priya Sharma"}),
        ("email", {"value": "priya@freshoza.in"}, {"value": "new@freshoza.in"}),
    ]
    profile = repo.get_profile_by_sub("sub-1")
    assert (profile.name, profile.email) == ("Priya Sharma", "new@freshoza.in")
    history = repo.get_profile_history(user_id)
    assert {(h.field, h.change_type) for h in history} == {("name", "UPDATED"), ("email", "UPDATED")}


def test_update_profile_with_same_values_records_nothing(repo):
    user_id = _register(repo)

    changes = repo.update_profile("sub-1", "Priya", None, email_set=False)

    assert changes == []
    assert repo.get_profile_history(user_id) == []


def test_email_can_be_cleared(repo):
    _register(repo)

    changes = repo.update_profile("sub-1", None, None, email_set=True)

    assert changes[0].new_value == {"value": None}
    assert repo.get_profile_by_sub("sub-1").email is None


def test_add_address_as_default_moves_the_default_and_records_both(repo):
    user_id = _register(repo)

    added = repo.add_address("sub-1", _address(lines=["Flat 4, Tech Park"], pincode="560103", is_default=False), True)

    profile = repo.get_profile_by_sub("sub-1")
    assert profile.default_address.id == added.id
    assert [a.is_default for a in profile.addresses] == [True, False]
    history = repo.get_profile_history(user_id)
    kinds = sorted(h.change_type for h in history)
    assert kinds == ["ADDED", "DEFAULT_CHANGED"]
    moved = next(h for h in history if h.change_type == "DEFAULT_CHANGED")
    assert moved.old_value["lines"] == ["12 MG Road"]
    assert moved.new_value["lines"] == ["Flat 4, Tech Park"]


def test_add_address_not_default_keeps_the_current_default(repo):
    _register(repo)

    repo.add_address("sub-1", _address(lines=["Work"], is_default=False), False)

    profile = repo.get_profile_by_sub("sub-1")
    assert profile.default_address.lines == ["12 MG Road"]
    assert len(profile.addresses) == 2


def test_update_address_snapshots_before_and_after(repo):
    user_id = _register(repo)
    address_id = repo.get_profile_by_sub("sub-1").addresses[0].id

    repo.update_address("sub-1", address_id, _address(lines=["12A MG Road"], landmark="Near metro"))

    history = repo.get_profile_history(user_id)
    assert len(history) == 1
    assert history[0].change_type == "UPDATED"
    assert history[0].old_value["lines"] == ["12 MG Road"]
    assert history[0].new_value["lines"] == ["12A MG Road"]
    assert history[0].new_value["landmark"] == "Near metro"
    assert history[0].new_value["isDefault"] is True  # default flag kept


def test_delete_non_default_address_snapshots_what_was_removed(repo):
    user_id = _register(repo)
    extra = repo.add_address("sub-1", _address(lines=["Old office"], is_default=False), False)

    repo.delete_address("sub-1", extra.id)

    assert len(repo.get_profile_by_sub("sub-1").addresses) == 1
    removed = next(h for h in repo.get_profile_history(user_id) if h.change_type == "REMOVED")
    assert removed.old_value["lines"] == ["Old office"]
    assert removed.new_value is None


def test_default_address_cannot_be_deleted(repo):
    _register(repo)
    default_id = repo.get_profile_by_sub("sub-1").default_address.id

    with pytest.raises(DefaultAddressDeleteError):
        repo.delete_address("sub-1", default_id)


def test_set_default_records_old_and_new_default(repo):
    user_id = _register(repo)
    other = repo.add_address("sub-1", _address(lines=["Second"], is_default=False), False)

    repo.set_default_address("sub-1", other.id)

    profile = repo.get_profile_by_sub("sub-1")
    assert profile.default_address.id == other.id
    assert sum(a.is_default for a in profile.addresses) == 1
    change = next(h for h in repo.get_profile_history(user_id) if h.change_type == "DEFAULT_CHANGED")
    assert change.old_value["lines"] == ["12 MG Road"]
    assert change.new_value["lines"] == ["Second"]


def test_cannot_touch_someone_elses_address(repo):
    _register(repo, sub="sub-1")
    _register(repo, sub="sub-2", mobile="+919800000000", email=None)
    victim_address = repo.get_profile_by_sub("sub-2").addresses[0].id

    with pytest.raises(AddressNotFoundError):
        repo.update_address("sub-1", victim_address, _address(lines=["Hijacked"]))
    with pytest.raises(AddressNotFoundError):
        repo.set_default_address("sub-1", victim_address)
    assert repo.get_profile_by_sub("sub-2").addresses[0].lines == ["12 MG Road"]


def test_unknown_customer_is_not_found(repo):
    with pytest.raises(UserNotFoundError):
        repo.update_profile("nobody", "Name", None, email_set=False)


def test_history_and_change_are_one_transaction(repo, sqlite_engine, monkeypatch):
    # If writing the history row fails, the profile change itself must roll
    # back too: history can never miss an edit.
    user_id = _register(repo)
    import adapters.user_repository as module

    def _boom(*args, **kwargs):
        raise RuntimeError("history write failed")

    monkeypatch.setattr(module, "_insert_history", _boom)

    with pytest.raises(RuntimeError):
        repo.update_profile("sub-1", "Changed Name", None, email_set=False)

    assert repo.get_profile_by_sub("sub-1").name == "Priya"
    with sqlite_engine.connect() as conn:
        assert conn.execute(user_profile_history_table.select()).fetchall() == []
    assert user_id
