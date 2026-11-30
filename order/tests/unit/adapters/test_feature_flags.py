"""MA-37 — shared/adapters/feature_flags.py. Exercised here because Order is
the service that installs the Unleash SDK. Nothing here talks to a real
Unleash: the "unreachable" cases point at a closed local port."""

import pytest
from shared.adapters.feature_flags import (
    StaticFeatureFlags,
    UnleashFeatureFlags,
    build_feature_flags,
)

_CLOSED_PORT_URL = "http://127.0.0.1:9/api"


def test_static_flags_answer_what_they_were_given():
    flags = StaticFeatureFlags(["a"])

    assert flags.is_enabled("a") is True
    assert flags.is_enabled("b") is False
    flags.set("a", False)
    flags.set("b", True)
    assert (flags.is_enabled("a"), flags.is_enabled("b")) == (False, True)


def test_no_url_means_every_flag_at_its_default():
    flags = build_feature_flags(
        url="", api_token="", app_name="order", defaults={"on": True, "off": False}
    )

    assert flags.is_enabled("on") is True
    assert flags.is_enabled("off") is False
    assert flags.is_enabled("unknown") is False


@pytest.fixture
def unreachable_unleash(monkeypatch):
    # Start-up fails at once (the SDK's own retries against a dead port
    # take ~15 s) — the same path a real Unleash outage at boot takes.
    from UnleashClient import UnleashClient

    def refuse(self, *args, **kwargs):
        raise ConnectionError("unleash down")

    monkeypatch.setattr(UnleashClient, "initialize_client", refuse)
    flags = UnleashFeatureFlags(
        url=_CLOSED_PORT_URL,
        api_token="default:development.test",
        app_name="order-test",
        defaults={"defaults-on": True},
        refresh_interval_seconds=3600,
    )
    return flags


def test_unreachable_unleash_falls_back_to_each_flags_default(unreachable_unleash):
    assert unreachable_unleash.is_enabled("defaults-on") is True
    assert unreachable_unleash.is_enabled("anything-else") is False


def test_a_failing_sdk_call_returns_the_default_instead_of_raising(unreachable_unleash):
    def boom(*args, **kwargs):
        raise RuntimeError("sdk bug")

    unreachable_unleash._client.is_enabled = boom

    assert unreachable_unleash.is_enabled("defaults-on") is True
