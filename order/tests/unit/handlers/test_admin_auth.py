"""shared/handlers/admin_auth.py: when X-Admin-* headers are trusted, the
local identity-auth lookup, and the admin 400 envelope. Each test builds a
small app so the env-driven mode is chosen fresh."""

from datetime import date

import pytest
from fastapi import Depends, FastAPI, Query
from fastapi.testclient import TestClient
from shared.handlers import admin_auth
from shared.handlers.admin_auth import install_admin_auth, require_admin_page

SPOOFED = {"X-Admin-Id": "me", "X-Admin-Pages": "orders"}


def _app(monkeypatch, fetch=None, **env) -> FastAPI:
    for name in ("T_LOCAL_ADMIN_AUTH", "T_ADMIN_HEADERS_FROM_GATEWAY", "T_LOCAL_ADMIN_ACCESS_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(f"T_{name}", value)
    if fetch is not None:
        monkeypatch.setattr(admin_auth, "fetch_admin_access", fetch)
    app = FastAPI()

    @app.get("/admin/things")
    def things(
        day: date | None = Query(default=None),
        page: int = Query(default=1),
        admin: dict = Depends(require_admin_page("orders")),
    ):
        return {"adminId": admin["adminId"]}

    @app.get("/things")
    def customer_things(page: int = Query(default=1)):
        return {"ok": True}

    install_admin_auth(app, "T")
    return app


def test_by_default_client_admin_headers_are_dropped(monkeypatch):
    client = TestClient(_app(monkeypatch))

    response = client.get("/admin/things", headers=SPOOFED)

    assert response.status_code == 401
    assert response.json()["data"]["errorCode"] == "UNAUTHENTICATED"


def test_behind_the_gateway_the_headers_are_used(monkeypatch):
    client = TestClient(_app(monkeypatch, ADMIN_HEADERS_FROM_GATEWAY="true"))

    assert client.get("/admin/things", headers=SPOOFED).json() == {"adminId": "me"}
    denied = client.get("/admin/things", headers={"X-Admin-Id": "me", "X-Admin-Pages": "catalog"})
    assert (denied.status_code, denied.json()["data"]["errorCode"]) == (403, "FORBIDDEN")


def test_locally_only_admin_paths_ask_identity_auth(monkeypatch):
    calls = []

    def fetch(url, token):
        calls.append(token)
        return {"adminId": "admin-1", "roles": ["Ops"], "pages": ["orders"]}

    client = TestClient(_app(monkeypatch, fetch=fetch, LOCAL_ADMIN_AUTH="true"))
    bearer = {"Authorization": "Bearer tok"}

    assert client.get("/things", headers=bearer).status_code == 200
    assert calls == []  # customer routes never wait on identity-auth
    assert client.get("/admin/things", headers={**bearer, **SPOOFED}).json() == {
        "adminId": "admin-1"
    }
    assert calls == ["tok"]
    assert client.get("/admin/things", headers=SPOOFED).status_code == 401  # no token


@pytest.mark.parametrize("query", ["day=2026-13-01", "page=abc"])
def test_bad_query_on_an_admin_route_is_the_400_envelope(monkeypatch, query):
    client = TestClient(_app(monkeypatch, ADMIN_HEADERS_FROM_GATEWAY="true"))

    response = client.get(f"/admin/things?{query}", headers=SPOOFED)

    assert response.status_code == 400
    assert response.json()["data"]["errorCode"] == "VALIDATION_ERROR"


def test_other_routes_keep_fastapis_422(monkeypatch):
    client = TestClient(_app(monkeypatch))

    assert client.get("/things?page=abc").status_code == 422
