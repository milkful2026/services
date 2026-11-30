"""Feature flags (MA-37), backed by Unleash.

Services ask one question — `flags.is_enabled(name)` — and never touch the
Unleash SDK directly, so a test can pass a `StaticFeatureFlags` and a
service with no Unleash configured still runs.

Failure posture: a flag is never an outage. When Unleash isn't configured
(no URL), can't be reached, or doesn't know the flag yet, `is_enabled`
returns that flag's configured *default* — normally False, i.e. the
pre-feature behaviour. The SDK polls in the background and keeps the last
toggles it fetched, so a brief Unleash outage after start-up keeps the
last known state rather than flipping everything to the default.

The SDK is imported lazily, inside `UnleashFeatureFlags`, so services that
never build one don't need the `UnleashClient` package installed.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Protocol

logger = logging.getLogger(__name__)


class FeatureFlags(Protocol):
    def is_enabled(self, name: str, context: Mapping[str, str] | None = None) -> bool: ...


class StaticFeatureFlags:
    """Fixed answers — for tests, and for a service with no Unleash
    configured (every flag at its default)."""

    def __init__(self, enabled: Iterable[str] = ()) -> None:
        self._enabled = set(enabled)

    def is_enabled(self, name: str, context: Mapping[str, str] | None = None) -> bool:
        return name in self._enabled

    def set(self, name: str, enabled: bool) -> None:
        """Flip a flag mid-test."""
        if enabled:
            self._enabled.add(name)
        else:
            self._enabled.discard(name)


class UnleashFeatureFlags:
    def __init__(
        self,
        *,
        url: str,
        api_token: str,
        app_name: str,
        defaults: Mapping[str, bool] | None = None,
        refresh_interval_seconds: int = 15,
    ) -> None:
        from UnleashClient import UnleashClient
        from UnleashClient.config import MetricsOptions, PollingOptions

        self._defaults = dict(defaults or {})
        self._client = UnleashClient(
            url,
            app_name,
            api_key=api_token,
            mode=PollingOptions(interval=refresh_interval_seconds),
            metrics=MetricsOptions(interval=60),
        )
        try:
            self._client.initialize_client()
        except Exception:  # noqa: BLE001 — Unleash down at start-up isn't fatal
            logger.warning(
                "feature_flags: Unleash unreachable at start-up; using defaults until it answers",
                extra={"unleashUrl": url},
            )

    def is_enabled(self, name: str, context: Mapping[str, str] | None = None) -> bool:
        default = self._defaults.get(name, False)
        try:
            return bool(
                self._client.is_enabled(
                    name, dict(context or {}), fallback_function=lambda _name, _ctx: default
                )
            )
        except Exception:  # noqa: BLE001 — never let a flag check fail a request
            logger.warning("feature_flags: is_enabled failed; using default", extra={"flag": name})
            return default


def build_feature_flags(
    *,
    url: str,
    api_token: str,
    app_name: str,
    defaults: Mapping[str, bool] | None = None,
) -> FeatureFlags:
    """Unleash when `url` is set, otherwise every flag at its default."""
    defaults = dict(defaults or {})
    static = StaticFeatureFlags(name for name, on in defaults.items() if on)
    if not url:
        logger.info("feature_flags: no Unleash URL configured; using defaults", extra=defaults)
        return static
    try:
        return UnleashFeatureFlags(
            url=url, api_token=api_token, app_name=app_name, defaults=defaults
        )
    except Exception:  # noqa: BLE001 — e.g. SDK not installed: run on defaults
        logger.exception("feature_flags: couldn't start the Unleash client; using defaults")
        return static
