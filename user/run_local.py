"""Runs this service's Lambda handlers locally over plain HTTP, for the
docker-compose-based local dev environment (see services/local-dev/).
Not used in any deployed environment — Lambda invokes handler(event,
context) directly there, via API Gateway's own integration, not this
file. (outbox_publisher_handler is a scheduled Lambda, not an HTTP
route, so it isn't served here — see services/local-dev/README.md for
how to run it manually in the local flow.)

    python run_local.py

Requires services/local-dev/bootstrap.py and apply_migrations.py to have
already run (creates .env.local, and the Postgres schema this service
reads/writes).
"""

import os
import sys
from pathlib import Path

_SERVICE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SERVICE_DIR / "src"))
sys.path.insert(0, str(_SERVICE_DIR.parent / "local-dev"))

from _env_file import load_env_file  # noqa: E402
from _lambda_local_server import serve  # noqa: E402

# Before importing any handler module — populates real env vars
# (including the standard AWS_ENDPOINT_URL boto3 already reads
# natively) from bootstrap.py's generated .env.local. ENV_LOCAL_PATH
# lets the containerized version of this service read its .env.local
# from a shared docker volume (written by the "bootstrap" compose
# service) instead of this file's own directory — unset, and this is
# unchanged from a native/host run.
load_env_file(Path(os.environ.get("ENV_LOCAL_PATH", str(_SERVICE_DIR / ".env.local"))))

import handlers.delivery_slots_handler as delivery_slots_handler  # noqa: E402
import handlers.get_me_handler as get_me_handler  # noqa: E402
import handlers.internal_account_handler as internal_account_handler  # noqa: E402
import handlers.internal_address_state_handler as internal_address_state_handler  # noqa: E402
import handlers.my_profile.add_address_handler as add_address_handler  # noqa: E402
import handlers.my_profile.delete_address_handler as delete_address_handler  # noqa: E402
import handlers.my_profile.set_default_address_handler as set_default_address_handler  # noqa: E402
import handlers.my_profile.update_address_handler as update_address_handler  # noqa: E402
import handlers.my_profile.update_profile_handler as update_profile_handler  # noqa: E402
import handlers.register_handler as register_handler  # noqa: E402

ROUTES = {
    ("POST", "/users/register"): register_handler.handler,
    ("GET", "/delivery/slots"): delivery_slots_handler.handler,
    ("GET", "/users/me"): get_me_handler.handler,
    # Profile editing from the mobile app (each change is snapshotted to
    # user_profile_history for the portal's Profile History).
    ("PATCH", "/users/me"): update_profile_handler.handler,
    ("POST", "/users/me/addresses"): add_address_handler.handler,
    ("PATCH", "/users/me/addresses/{id}"): update_address_handler.handler,
    ("DELETE", "/users/me/addresses/{id}"): delete_address_handler.handler,
    ("POST", "/users/me/addresses/{id}/default"): set_default_address_handler.handler,
    ("GET", "/v1/internal/users/address-state"): internal_address_state_handler.handler,
    ("GET", "/v1/internal/users/account"): internal_account_handler.handler,
}

# --- MA-139 Admin Customer Status --------------------------------------
#
# In a real deployment, these routes sit behind Identity & Auth's own
# MA-129 admin authorizer Lambda, referenced cross-stack (see
# infra/user/user_stack.py's `admin_authorizer_fn_arn` parameter) — the
# same authorizer instance protects both services' `/v1/admin/*` routes,
# never a second copy of its Cognito/Aurora/IP-allowlist logic (see
# handlers/admin_context.py's own module docstring).
#
# Locally, that real authorizer can't be reused as-is: it resolves the
# caller's roles and pages from identity-auth's OWN database, which this
# process has no connection to, and importing identity-auth's `src/` here
# would be the first cross-service Python import in this codebase. So
# `_local_admin_authorizer` asks identity-auth over HTTP instead
# (GET /v1/admin/me/access with the caller's bearer token — identity-auth
# runs its real authorizer in front of it), and hands the answer to the
# handlers in the same {adminId, email, roles, pages} shape production's
# authorizer context has. Local access therefore follows the real roles
# and pages configured in the portal.
from _admin_access_local import fetch_admin_access  # noqa: E402

_LOCAL_ADMIN_ACCESS_URL = os.environ.get(
    "USER_LOCAL_ADMIN_ACCESS_URL", "http://localhost:8001/v1/admin/me/access"
)


def _local_admin_authorizer(event: dict, context) -> dict:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    auth_header = headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        return {"isAuthorized": False, "context": {}}
    access = fetch_admin_access(_LOCAL_ADMIN_ACCESS_URL, auth_header[len("bearer ") :].strip())
    admin_id = access.get("adminId") if isinstance(access, dict) else None
    if not isinstance(admin_id, str) or not admin_id:
        # Rejected token, unreachable identity-auth, or an unexpected answer:
        # deny cleanly rather than 500.
        return {"isAuthorized": False, "context": {}}

    def _str_list(value) -> list[str]:
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    email = access.get("email")
    return {
        "isAuthorized": True,
        "context": {
            "adminId": admin_id,
            "email": email if isinstance(email, str) else None,
            "roles": ",".join(_str_list(access.get("roles"))),
            "pages": ",".join(_str_list(access.get("pages"))),
        },
    }


import handlers.admin_customers.bulk_status_handler as admin_bulk_status_handler  # noqa: E402
import handlers.admin_customers.create_handler as admin_customer_create_handler  # noqa: E402
import handlers.admin_customers.deactivate_handler as admin_customer_deactivate_handler  # noqa: E402
import handlers.admin_customers.detail_handler as admin_customer_detail_handler  # noqa: E402
import handlers.admin_customers.list_handler as admin_customer_list_handler  # noqa: E402
import handlers.admin_customers.lookup_handler as admin_customer_lookup_handler  # noqa: E402
import handlers.admin_customers.reactivate_handler as admin_customer_reactivate_handler  # noqa: E402
import handlers.admin_customers.suspend_handler as admin_customer_suspend_handler  # noqa: E402

ROUTES.update(
    {
        ("GET", "/v1/admin/customers"): (
            admin_customer_list_handler.handler,
            _local_admin_authorizer,
        ),
        ("POST", "/v1/admin/customers"): (
            admin_customer_create_handler.handler,
            _local_admin_authorizer,
        ),
        ("GET", "/v1/admin/customers/lookup"): (
            admin_customer_lookup_handler.handler,
            _local_admin_authorizer,
        ),
        ("GET", "/v1/admin/customers/{id}"): (
            admin_customer_detail_handler.handler,
            _local_admin_authorizer,
        ),
        ("POST", "/v1/admin/customers/{id}/suspend"): (
            admin_customer_suspend_handler.handler,
            _local_admin_authorizer,
        ),
        ("POST", "/v1/admin/customers/{id}/deactivate"): (
            admin_customer_deactivate_handler.handler,
            _local_admin_authorizer,
        ),
        ("POST", "/v1/admin/customers/{id}/reactivate"): (
            admin_customer_reactivate_handler.handler,
            _local_admin_authorizer,
        ),
        ("POST", "/v1/admin/customers/bulk-status"): (
            admin_bulk_status_handler.handler,
            _local_admin_authorizer,
        ),
    }
)

if __name__ == "__main__":
    serve(ROUTES, port=8002)
