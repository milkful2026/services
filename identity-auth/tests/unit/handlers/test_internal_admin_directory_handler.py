"""MA-165 FR-4 — internal admin directory for the Order Service."""

import json

import pytest

import handlers.internal_admin_directory_handler as handler_module


class FakeRepo:
    def get_directory_entries(self, ids):
        known = {"a1": ("Vikram Shah", "Active"), "a2": ("Old Hand", "Deactivated")}
        return [(i, *known[i]) for i in ids if i in known]


@pytest.fixture(autouse=True)
def deps():
    handler_module._deps = {"admin_repo": FakeRepo()}
    yield
    handler_module._deps = None


def _call(ids):
    response = handler_module.handler(
        {"headers": {}, "queryStringParameters": {"ids": ids} if ids is not None else None}, None
    )
    return response["statusCode"], json.loads(response["body"])["data"]


def test_returns_status_for_known_ids_only():
    assert _call("a1,zz,a2") == (
        200,
        {"items": [
            {"id": "a1", "name": "Vikram Shah", "status": "Active"},
            {"id": "a2", "name": "Old Hand", "status": "Deactivated"},
        ]},
    )


@pytest.mark.parametrize("ids", [None, "", ",".join(f"x{i}" for i in range(101)), "x" * 65])
def test_bad_ids_are_422(ids):  # this service answers validation with 422
    assert _call(ids)[0] == 422
