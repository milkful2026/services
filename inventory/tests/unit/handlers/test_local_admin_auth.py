"""LocalAdminAuthMiddleware — checks the Bearer token -> identity-auth
lookup -> X-Admin-* header translation end to end through a real FastAPI
app, since what matters is what admin_context.py sees after the full ASGI
stack, not the lookup in isolation. identity-auth itself is faked."""

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from domain.exceptions import InventoryError
from handlers.admin_context import require_inventory_page, get_caller_admin
from handlers.dto import error_envelope
from handlers.local_admin_auth import LocalAdminAuthMiddleware

ACCESS = {
    "good-token": {
        "adminId": "admin-1",
        "name": "Ops Person",
        "email": "ops@freshoza.in",
        "roles": ["Ops", "Warehouse"],
        "pages": ["customer_accounts", "inventory"],
    },
    "no-page-token": {"adminId": "admin-2", "email": None, "roles": ["Finance"], "pages": []},
}


class FakeIdentityAuth:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, access_url: str, token: str):
        self.calls.append((access_url, token))
        return ACCESS.get(token)


def _build_app(fake: FakeIdentityAuth) -> FastAPI:
    # Registers the same error -> JSONResponse handler app.py does, so
    # admin_context's 401/403 come back as they would in the real app.
    app = FastAPI()
    app.add_middleware(LocalAdminAuthMiddleware, access_url="http://identity-auth.test/me", fetch_access=fake)

    @app.exception_handler(InventoryError)
    async def _error_handler(request: Request, exc: InventoryError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content=error_envelope(exc.error_code, exc.message, exc.details),
        )

    @app.get("/whoami")
    def whoami(admin: dict = Depends(get_caller_admin)):
        return admin

    @app.get("/guarded")
    def guarded(admin: dict = Depends(require_inventory_page)):
        return {"ok": True}

    return app


def test_valid_token_is_translated_into_admin_headers():
    fake = FakeIdentityAuth()
    client = TestClient(_build_app(fake))

    response = client.get("/whoami", headers={"Authorization": "Bearer good-token"})

    assert response.status_code == 200
    assert response.json() == {
        "adminId": "admin-1",
        "email": "ops@freshoza.in",
        "roles": ["Ops", "Warehouse"],
        "pages": ["customer_accounts", "inventory"],
    }
    assert fake.calls == [("http://identity-auth.test/me", "good-token")]


def test_page_granted_reaches_the_route():
    client = TestClient(_build_app(FakeIdentityAuth()))

    response = client.get("/guarded", headers={"Authorization": "Bearer good-token"})

    assert response.status_code == 200


def test_page_not_granted_is_403():
    client = TestClient(_build_app(FakeIdentityAuth()))

    response = client.get("/guarded", headers={"Authorization": "Bearer no-page-token"})

    assert response.status_code == 403


def test_token_identity_auth_rejects_leaves_caller_unauthenticated():
    client = TestClient(_build_app(FakeIdentityAuth()))

    response = client.get("/whoami", headers={"Authorization": "Bearer unknown-token"})

    assert response.status_code == 401


def test_missing_authorization_header_is_401_without_a_lookup():
    fake = FakeIdentityAuth()
    client = TestClient(_build_app(fake))

    response = client.get("/whoami")

    assert response.status_code == 401
    assert fake.calls == []


def test_non_bearer_authorization_header_is_ignored():
    fake = FakeIdentityAuth()
    client = TestClient(_build_app(fake))

    response = client.get("/whoami", headers={"Authorization": "Basic Zm9vOmJhcg=="})

    assert response.status_code == 401
    assert fake.calls == []


def test_repeat_calls_with_the_same_token_are_cached():
    fake = FakeIdentityAuth()
    client = TestClient(_build_app(fake))

    for _ in range(3):
        client.get("/whoami", headers={"Authorization": "Bearer good-token"})

    assert len(fake.calls) == 1


def test_caller_supplied_admin_headers_cannot_grant_access():
    # Without a valid token, spoofed X-Admin-* headers must be stripped,
    # not trusted.
    client = TestClient(_build_app(FakeIdentityAuth()))

    response = client.get(
        "/guarded",
        headers={"X-Admin-Id": "evil", "X-Admin-Pages": "inventory", "X-Admin-Roles": "SuperAdmin"},
    )

    assert response.status_code == 401


def test_caller_supplied_pages_header_cannot_widen_a_real_token():
    client = TestClient(_build_app(FakeIdentityAuth()))

    response = client.get(
        "/guarded",
        headers={"Authorization": "Bearer no-page-token", "X-Admin-Pages": "inventory"},
    )

    assert response.status_code == 403


def test_failed_lookups_are_not_cached():
    # identity-auth rejects (or is briefly unreachable) the first time;
    # the next call must ask again rather than reuse the failure.
    fake = FakeIdentityAuth()
    client = TestClient(_build_app(fake))

    client.get("/whoami", headers={"Authorization": "Bearer unknown-token"})
    client.get("/whoami", headers={"Authorization": "Bearer unknown-token"})

    assert len(fake.calls) == 2
