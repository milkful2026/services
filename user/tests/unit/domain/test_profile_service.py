"""ProfileService rules: validation, serviceability on new/moved addresses,
mobile never editable, Cognito sync best-effort."""

import pytest

from domain.exceptions import (
    AddressNotFoundError,
    ExternalServiceUnavailableError,
    NotServiceableError,
    ValidationError,
)
from domain.models import Address, ProfileChange, ServiceabilityResult, UserProfile
from domain.profile_service import ProfileService


def _addr(**overrides) -> Address:
    defaults = dict(
        id="a1", lines=["12 MG Road"], city="Bangalore", state="Karnataka", pincode="560001",
        lat=12.97, lng=77.59, is_default=True, zone_id="zone-blr",
    )
    defaults.update(overrides)
    return Address(**defaults)


class FakeRepo:
    def __init__(self):
        self.addresses = [_addr()]
        self.name = "Priya"
        self.email = None
        self.calls: list[tuple] = []

    def set_correlation_id(self, cid):
        pass

    def get_profile_by_sub(self, sub):
        if sub != "sub-1":
            return None
        default = next((a for a in self.addresses if a.is_default), None)
        return UserProfile(
            user_id="u1", name=self.name, mobile="+919876543210", account_type="B2C",
            default_address_id=default.id if default else "", default_address=default,
            email=self.email, addresses=list(self.addresses),
        )

    def update_profile(self, sub, name, email, email_set):
        self.calls.append(("update_profile", name, email, email_set))
        changes = []
        if name is not None and name != self.name:
            changes.append(ProfileChange("c1", "u1", "name", "UPDATED", {"value": self.name}, {"value": name}))
            self.name = name
        if email_set and email != self.email:
            self.email = email
        return changes

    def add_address(self, sub, address, make_default):
        self.calls.append(("add_address", address, make_default))
        address.id = "a2"
        if make_default:
            for a in self.addresses:
                a.is_default = False
        address.is_default = make_default
        self.addresses.append(address)
        return address

    def update_address(self, sub, address_id, updated):
        self.calls.append(("update_address", address_id, updated))
        return updated

    def delete_address(self, sub, address_id):
        self.calls.append(("delete_address", address_id))

    def set_default_address(self, sub, address_id):
        self.calls.append(("set_default_address", address_id))


class FakeInventory:
    def __init__(self, serviceable=True):
        self.serviceable = serviceable
        self.checked: list[tuple] = []

    def check_serviceability(self, pincode, lat, lng):
        self.checked.append((pincode, lat, lng))
        return ServiceabilityResult(serviceable=self.serviceable, zone_id="zone-new" if self.serviceable else None)


class FakeCognito:
    def __init__(self, fail=False):
        self.fail = fail
        self.synced: list[tuple] = []

    def sync_profile_attributes(self, sub, name, pincode):
        if self.fail:
            raise ExternalServiceUnavailableError("cognito down")
        self.synced.append((sub, name, pincode))


def _service(serviceable=True, cognito_fail=False):
    repo, inventory, cognito = FakeRepo(), FakeInventory(serviceable), FakeCognito(cognito_fail)
    return ProfileService(repo, inventory, cognito), repo, inventory, cognito


# --- name / email ----------------------------------------------------------


def test_name_is_trimmed_and_synced_to_cognito():
    service, repo, _, cognito = _service()

    profile = service.update_profile("sub-1", "  Priya   Sharma ", None, email_set=False)

    assert profile.name == "Priya Sharma"
    assert cognito.synced == [("sub-1", "Priya Sharma", "560001")]


@pytest.mark.parametrize("name", ["P", "x" * 101, "   "])
def test_bad_names_are_rejected(name):
    service, *_ = _service()
    with pytest.raises(ValidationError):
        service.update_profile("sub-1", name, None, email_set=False)


def test_email_is_lowercased_and_validated():
    service, repo, *_ = _service()

    service.update_profile("sub-1", None, " New@Freshoza.IN ", email_set=True)

    assert repo.calls[-1] == ("update_profile", None, "new@freshoza.in", True)
    with pytest.raises(ValidationError):
        service.update_profile("sub-1", None, "not-an-email", email_set=True)


def test_blank_email_clears_it():
    service, repo, *_ = _service()

    service.update_profile("sub-1", None, "  ", email_set=True)

    assert repo.calls[-1] == ("update_profile", None, None, True)


def test_cognito_failure_does_not_fail_the_saved_change():
    service, repo, _, _ = _service(cognito_fail=True)

    profile = service.update_profile("sub-1", "Priya Sharma", None, email_set=False)

    assert profile.name == "Priya Sharma"


# --- addresses ----------------------------------------------------------------


def test_new_address_gets_inventorys_zone():
    service, repo, inventory, _ = _service()

    service.add_address("sub-1", _addr(id=None, lines=[" Flat 4 ", ""], pincode="560103", zone_id="client-claimed"), False)

    _, saved, _ = repo.calls[-1]
    assert saved.lines == ["Flat 4"]  # blank lines dropped, trimmed
    assert saved.zone_id == "zone-new"  # never the client's value
    assert inventory.checked == [("560103", 12.97, 77.59)]


def test_non_serviceable_address_is_refused_and_not_saved():
    service, repo, *_ = _service(serviceable=False)

    with pytest.raises(NotServiceableError):
        service.add_address("sub-1", _addr(id=None, pincode="999999"), False)

    assert not any(c[0] == "add_address" for c in repo.calls)


@pytest.mark.parametrize(
    "overrides",
    [dict(pincode="5600"), dict(lines=[" "]), dict(city=""), dict(state=" "), dict(lat=123.0)],
)
def test_invalid_addresses_are_rejected(overrides):
    service, *_ = _service()
    with pytest.raises(ValidationError):
        service.add_address("sub-1", _addr(id=None, **overrides), False)


def test_editing_text_on_the_same_spot_keeps_the_zone_without_rechecking():
    service, repo, inventory, _ = _service()

    service.update_address("sub-1", "a1", _addr(id=None, lines=["12A MG Road"], zone_id=None))

    _, _, saved = repo.calls[-1]
    assert saved.zone_id == "zone-blr"
    assert inventory.checked == []


def test_moving_an_address_rechecks_serviceability():
    service, repo, inventory, _ = _service()

    service.update_address("sub-1", "a1", _addr(id=None, pincode="560103", lat=12.93, lng=77.69))

    assert inventory.checked == [("560103", 12.93, 77.69)]
    assert repo.calls[-1][2].zone_id == "zone-new"


def test_editing_an_unknown_address_is_not_found():
    service, *_ = _service()
    with pytest.raises(AddressNotFoundError):
        service.update_address("sub-1", "nope", _addr(id=None))


def test_set_default_syncs_cognito():
    service, repo, _, cognito = _service()

    service.set_default_address("sub-1", "a1")

    assert repo.calls[-1] == ("set_default_address", "a1")
    assert len(cognito.synced) == 1
