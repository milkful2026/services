"""Local Unleash feature flags (MA-37): create them, and switch them on/off.

The `unleash` container (docker-compose.yml) is a real Unleash server —
open http://localhost:4242 (admin / unleash4all) to use its UI instead.
This script is the scriptable equivalent, run by the `feature-flags`
one-shot container to make sure every flag below exists:

    python feature_flags.py seed                 # create missing flags (OFF)
    python feature_flags.py status
    python feature_flags.py on  ma-37-inventory-integration
    python feature_flags.py off ma-37-inventory-integration

Flags are created OFF in the `development` environment (the one the
local client token reads), with a `default` strategy so that "on" means
on for everyone. Services poll Unleash every ~15 s, so a flip takes
effect within about 15-20 s, without a restart.
"""

import os
import sys

import requests

UNLEASH_URL = os.environ.get("LOCAL_DEV_UNLEASH_URL", "http://localhost:4242").rstrip("/")
ADMIN_TOKEN = os.environ.get("LOCAL_DEV_UNLEASH_ADMIN_TOKEN", "*:*.local-dev-admin-token")
PROJECT = "default"
ENVIRONMENT = "development"

FLAGS = {
    "ma-37-inventory-integration": (
        "MA-37: Order reserves one-time checkout lines' stock in Inventory before "
        "charging (OUT_OF_STOCK if short), releases it on failure, and commits it at "
        "the delivery cut-off. Off = no Inventory calls."
    ),
}

_HEADERS = {"Authorization": ADMIN_TOKEN, "Content-Type": "application/json"}
_FEATURES = f"{UNLEASH_URL}/api/admin/projects/{PROJECT}/features"


def _request(method: str, url: str, **kwargs) -> requests.Response:
    response = requests.request(method, url, headers=_HEADERS, timeout=10, **kwargs)
    if response.status_code >= 400 and response.status_code != 409:
        raise SystemExit(f"Unleash {method} {url} -> {response.status_code}: {response.text}")
    return response


def seed() -> None:
    for name, description in FLAGS.items():
        created = _request(
            "POST", _FEATURES, json={"name": name, "type": "release", "description": description}
        )
        if created.status_code == 409:
            print(f"[flags] {name}: exists - left as is")
            continue
        _request(
            "POST",
            f"{_FEATURES}/{name}/environments/{ENVIRONMENT}/strategies",
            json={"name": "default", "parameters": {}},
        )
        print(f"[flags] {name}: created (OFF)")


def toggle(name: str, on: bool) -> None:
    _request("POST", f"{_FEATURES}/{name}/environments/{ENVIRONMENT}/{'on' if on else 'off'}")
    print(f"[flags] {name}: {'ON' if on else 'OFF'} (services pick it up within ~15-20 s)")


def status() -> None:
    for name in FLAGS:
        feature = _request("GET", f"{_FEATURES}/{name}")
        if feature.status_code == 404:
            print(f"[flags] {name}: missing - run `python feature_flags.py seed`")
            continue
        env = next(e for e in feature.json()["environments"] if e["name"] == ENVIRONMENT)
        print(f"[flags] {name}: {'ON' if env['enabled'] else 'OFF'}")


def main(argv: list[str]) -> None:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "seed":
        seed()
    elif command == "status":
        status()
    elif command in ("on", "off") and len(argv) == 3:
        toggle(argv[2], command == "on")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except requests.ConnectionError as exc:
        raise SystemExit(f"Can't reach Unleash at {UNLEASH_URL} - is `docker compose up -d` running? {exc}")
