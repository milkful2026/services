"""Provisions the AWS resources each service expects, against moto_server
(not real AWS) — the same role `cdk deploy` plays for a real account, but
via direct boto3 calls since moto_server has no CloudFormation engine.

Run once after `docker compose up -d`, before starting any service:

    python bootstrap.py

Idempotent: safe to re-run against a moto_server that already has these
resources — every resource is looked up and reused if it already exists,
never silently recreated — but moto_server keeps everything in memory,
so a container restart clears it and this must be re-run.

Writes one `.env.local` per service (identity-auth, user, inventory,
catalog, cart, wallet, payment, subscription, order) with the resource
IDs it just created. Each service's run_local.py-style entrypoint loads that file
into the real process environment at startup (see local-dev/_env_file.py)
before constructing any client, so both this service's own settings and
libraries that read env vars directly (e.g. boto3's native
AWS_ENDPOINT_URL support) see the values. These files are generated, not
committed — see .gitignore.
"""

import json
import os
import sys
from pathlib import Path

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

# Defaults target the host-side view (docker-compose's ports: mappings) —
# what you get running this script directly on your machine. Overridable
# so the same script also works from inside the one-shot "bootstrap"
# compose service, which sees moto/postgres/redis/inventory by their
# compose service name on the shared docker network, not localhost.
ENDPOINT_URL = os.environ.get("LOCAL_DEV_AWS_ENDPOINT_URL", "http://localhost:5000")
REGION = "us-east-1"
DB_HOST = os.environ.get("LOCAL_DEV_DB_HOST", "localhost")
DB_PORT = 5432
DB_USER = "milkful"
DB_PASSWORD = "milkful"
REDIS_HOST = os.environ.get("LOCAL_DEV_REDIS_HOST", "localhost")
REDIS_PORT = 6379
INVENTORY_HTTP_URL = os.environ.get("LOCAL_DEV_INVENTORY_HTTP_URL", "http://localhost:8000")
CATALOG_HTTP_URL = os.environ.get("LOCAL_DEV_CATALOG_HTTP_URL", "http://localhost:8003")
USER_HTTP_URL = os.environ.get("LOCAL_DEV_USER_HTTP_URL", "http://localhost:8002")
IDENTITY_AUTH_HTTP_URL = os.environ.get("LOCAL_DEV_IDENTITY_AUTH_HTTP_URL", "http://localhost:8001")
# Product images: a moto bucket, read directly by the browser/app (like the
# CloudFront URL in production), so its public URL is host-side.
CATALOG_IMAGE_BUCKET = "freshoza-catalog-images"
CATALOG_IMAGE_PUBLIC_BASE_URL = os.environ.get(
    "LOCAL_DEV_CATALOG_IMAGE_PUBLIC_BASE_URL", f"http://localhost:5000/{CATALOG_IMAGE_BUCKET}"
)
# Where user/catalog/inventory's local auth shims look up an admin's roles
# and pages (identity-auth's GET /v1/admin/me/access).
ADMIN_ACCESS_URL = f"{IDENTITY_AUTH_HTTP_URL}/v1/admin/me/access"
PRICING_HTTP_URL = os.environ.get("LOCAL_DEV_PRICING_HTTP_URL", "http://localhost:8005")
WALLET_HTTP_URL = os.environ.get("LOCAL_DEV_WALLET_HTTP_URL", "http://localhost:8006")
CART_HTTP_URL = os.environ.get("LOCAL_DEV_CART_HTTP_URL", "http://localhost:8004")
SUBSCRIPTION_HTTP_URL = os.environ.get(
    "LOCAL_DEV_SUBSCRIPTION_HTTP_URL", "http://localhost:8008"
)

_SERVICES_DIR = Path(__file__).resolve().parent.parent

_creds = dict(
    aws_access_key_id="local",
    aws_secret_access_key="local",
    region_name=REGION,
    endpoint_url=ENDPOINT_URL,
)


def _ignore_already_exists(exc: ClientError, *codes: str) -> bool:
    code = exc.response.get("Error", {}).get("Code", "")
    return code in codes


def _get_or_create_queue(sqs, name: str, **create_kwargs) -> tuple[str, str]:
    """Returns (queue_url, queue_arn), reusing the queue if it already
    exists rather than erroring."""
    try:
        queue_url = sqs.create_queue(QueueName=name, **create_kwargs)["QueueUrl"]
        print(f"[sqs] created queue {name}")
    except ClientError as exc:
        if _ignore_already_exists(exc, "QueueAlreadyExists"):
            queue_url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
            print(f"[sqs] queue {name} already exists, skipping")
        else:
            raise
    queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    return queue_url, queue_arn


def _wire_rule(
    events,
    rule_name: str,
    pattern: dict,
    target_id: str,
    target_arn: str,
    unwrap_detail: bool = False,
) -> None:
    """put_rule/put_targets are both idempotent upserts — unlike queue
    creation there's no legitimate 'already exists' case to swallow, so
    any ClientError here is a genuine wiring failure and must propagate
    rather than being downgraded to a print that leaves the rest of the
    script reporting success.

    `unwrap_detail=True` (MA-48 addition): without an InputTransformer, a
    real EventBridge rule delivers its *entire* envelope to an SQS target
    (`{"id", "detail-type", "source", ..., "detail": {...}}`), not just
    the `Detail` payload a publisher passed to `put_events`. Every
    consumer in this codebase (zone_update_consumer.py,
    stock_changed_consumer.py, and this story's order_cancelled_consumer.
    py/catalog_updated_consumer.py) parses `body["payload"]` directly —
    a shape that only ever matched because every existing consumer test
    publishes by calling `send_message` straight to SQS, bypassing
    EventBridge entirely. Verified directly against this stack's own
    moto_server: a real put_events() + rule + plain SQS target delivers
    `body["detail"]["payload"]`, not `body["payload"]` — confirmed while
    doing this story's own mandated StockChanged live-verification step
    (impl-plan §3 step 3), not a hypothetical. This InputTransformer
    (`InputPathsMap: {"detail": "$.detail"}`, `InputTemplate: "<detail>"`)
    republishes just the `detail` object as the SQS message body, closing
    that gap for the rules this story adds/touches, and — per a
    code-review finding — for the pre-existing `ZoneUpdatedRule` too
    (same bug class, same one-line fix, now passed `unwrap_detail=True`
    below to match `inventory_stack.py`'s own corrected
    `ZoneUpdatedRule`). `OtpRequestedDebugRule` is left as-is: it's a
    local-dev-only debug queue (see its own call site), not something any
    real consumer parses, so there's no `body["payload"]` expectation for
    it to violate."""
    events.put_rule(Name=rule_name, EventPattern=json.dumps(pattern), State="ENABLED")
    target: dict = {"Id": target_id, "Arn": target_arn}
    if unwrap_detail:
        target["InputTransformer"] = {
            "InputPathsMap": {"detail": "$.detail"},
            "InputTemplate": "<detail>",
        }
    events.put_targets(Rule=rule_name, Targets=[target])
    print(f"[eventbridge] wired {rule_name} -> {target_id}")


def bootstrap_cognito() -> tuple[str, str]:
    # Real (and moto) Cognito doesn't error on a duplicate PoolName, so
    # unlike the DynamoDB/SQS bootstrap functions this can't rely on
    # catching an "already exists" ClientError — it has to look first.
    # Without this, re-running bootstrap.py against a still-running
    # moto_server silently creates a second pool + client every time,
    # orphaning any state (e.g. registered users) built against the
    # first one.
    client = boto3.client("cognito-idp", **_creds)

    pools = client.list_user_pools(MaxResults=60)["UserPools"]
    existing_pool = next((p for p in pools if p["Name"] == "milkful-local"), None)
    if existing_pool is not None:
        pool_id = existing_pool["Id"]
        print(f"[cognito] user pool milkful-local already exists ({pool_id}), skipping")
    else:
        try:
            pool = client.create_user_pool(
                PoolName="milkful-local",
                UsernameAttributes=["phone_number"],
                AutoVerifiedAttributes=["phone_number", "email"],
                Schema=[
                    {"Name": "phone_number", "AttributeDataType": "String", "Mutable": True},
                    {"Name": "email", "AttributeDataType": "String", "Mutable": True},
                    {"Name": "name", "AttributeDataType": "String", "Mutable": True},
                    {"Name": "google_sub", "AttributeDataType": "String", "Mutable": True},
                    {"Name": "apple_sub", "AttributeDataType": "String", "Mutable": True},
                    {"Name": "default_pincode", "AttributeDataType": "String", "Mutable": True},
                ],
            )
            pool_id = pool["UserPool"]["Id"]
            print(f"[cognito] created user pool {pool_id}")
        except ClientError as exc:
            print(f"[cognito] create_user_pool failed: {exc}", file=sys.stderr)
            raise

    pool_clients = client.list_user_pool_clients(
        UserPoolId=pool_id, MaxResults=60
    )["UserPoolClients"]
    existing_client = next(
        (c for c in pool_clients if c["ClientName"] == "milkful-local-client"),
        None,
    )
    if existing_client is not None:
        client_id = existing_client["ClientId"]
        print(f"[cognito] app client milkful-local-client already exists ({client_id}), skipping")
    else:
        client_resp = client.create_user_pool_client(
            UserPoolId=pool_id,
            ClientName="milkful-local-client",
            GenerateSecret=False,
            ExplicitAuthFlows=[
                "ALLOW_ADMIN_USER_PASSWORD_AUTH",
                "ALLOW_USER_PASSWORD_AUTH",
                "ALLOW_REFRESH_TOKEN_AUTH",
            ],
        )
        client_id = client_resp["UserPoolClient"]["ClientId"]
        print(f"[cognito] created app client {client_id}")
    return pool_id, client_id


_ADMIN_GROUPS = ["Ops", "Finance", "Support", "Marketing", "SuperAdmin"]


def bootstrap_admin_cognito() -> tuple[str, str]:
    """MA-129's Admin Pool — a second, separate Cognito User Pool from
    the consumer one above (spec §11.1's explicit human decision:
    isolates a small set of highly-privileged accounts from the
    OTP-based consumer pool). Same look-before-create idempotency
    reasoning as bootstrap_cognito() above.

    Does NOT set MfaConfiguration/SoftwareTokenMfaConfiguration —
    confirmed empirically that moto's AdminInitiateAuth returns
    AuthenticationResult directly regardless (no SOFTWARE_TOKEN_MFA
    ChallengeName ever appears), so configuring it here would be
    cosmetic only and could mislead a developer inspecting the pool
    into expecting enforcement that doesn't happen. The real MFA step
    is stood in for locally by _admin_local_dev.py's
    LocalDevAdminCognitoAdapter (see identity-auth/run_local.py) — the
    same "moto can't do this, so local-dev tooling fakes it" pattern
    peek_otp.py already uses for SMS OTP delivery.
    """
    client = boto3.client("cognito-idp", **_creds)

    pools = client.list_user_pools(MaxResults=60)["UserPools"]
    existing_pool = next((p for p in pools if p["Name"] == "milkful-admin-local"), None)
    if existing_pool is not None:
        pool_id = existing_pool["Id"]
        print(f"[cognito] admin user pool milkful-admin-local already exists ({pool_id}), skipping")
    else:
        try:
            pool = client.create_user_pool(
                PoolName="milkful-admin-local",
                UsernameAttributes=["email"],
                AutoVerifiedAttributes=["email"],
            )
            pool_id = pool["UserPool"]["Id"]
            print(f"[cognito] created admin user pool {pool_id}")
        except ClientError as exc:
            print(f"[cognito] create_user_pool (admin) failed: {exc}", file=sys.stderr)
            raise

    for group_name in _ADMIN_GROUPS:
        try:
            client.create_group(UserPoolId=pool_id, GroupName=group_name)
            print(f"[cognito] created admin group {group_name}")
        except ClientError as exc:
            if _ignore_already_exists(exc, "GroupExistsException"):
                print(f"[cognito] admin group {group_name} already exists, skipping")
            else:
                raise

    pool_clients = client.list_user_pool_clients(UserPoolId=pool_id, MaxResults=60)["UserPoolClients"]
    existing_client = next(
        (c for c in pool_clients if c["ClientName"] == "milkful-admin-local-client"), None
    )
    if existing_client is not None:
        client_id = existing_client["ClientId"]
        print(f"[cognito] admin app client milkful-admin-local-client already exists ({client_id}), skipping")
    else:
        client_resp = client.create_user_pool_client(
            UserPoolId=pool_id,
            ClientName="milkful-admin-local-client",
            GenerateSecret=False,
            ExplicitAuthFlows=["ALLOW_ADMIN_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
        )
        client_id = client_resp["UserPoolClient"]["ClientId"]
        print(f"[cognito] created admin app client {client_id}")
    return pool_id, client_id


def bootstrap_dynamodb() -> str:
    client = boto3.client("dynamodb", **_creds)
    table_name = "otp_requests"
    try:
        client.create_table(
            TableName=table_name,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "requestId", "AttributeType": "S"},
                {"AttributeName": "mobile", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": "requestId", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "mobile-index",
                    "KeySchema": [{"AttributeName": "mobile", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        print(f"[dynamodb] created table {table_name}")
    except ClientError as exc:
        if _ignore_already_exists(exc, "ResourceInUseException"):
            print(f"[dynamodb] table {table_name} already exists, skipping")
        else:
            raise

    try:
        client.update_time_to_live(
            TableName=table_name,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
        )
    except ClientError as exc:
        # moto's TTL support is best-effort; not fatal for local dev since
        # nothing here depends on actual expiry — OTP flows are exercised
        # manually, well within the real 5-minute TTL window.
        print(f"[dynamodb] update_time_to_live skipped: {exc}")

    return table_name


def bootstrap_cart_table() -> str:
    # Same shape as bootstrap_dynamodb()'s otp_requests table — single
    # table, TTL enabled, no GSI needed since cart_repository.py's every
    # access pattern is PK-only (Query by userId) or a full Scan
    # (the outbox drain), never a secondary-attribute lookup.
    client = boto3.client("dynamodb", **_creds)
    table_name = "cart"
    try:
        client.create_table(
            TableName=table_name,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "userId", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            KeySchema=[
                {"AttributeName": "userId", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
        )
        print(f"[dynamodb] created table {table_name}")
    except ClientError as exc:
        if _ignore_already_exists(exc, "ResourceInUseException"):
            print(f"[dynamodb] table {table_name} already exists, skipping")
        else:
            raise

    try:
        client.update_time_to_live(
            TableName=table_name,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "expiresAt"},
        )
    except ClientError as exc:
        # Same moto caveat as bootstrap_dynamodb()'s own otp_requests
        # table — best-effort, not fatal for local dev.
        print(f"[dynamodb] update_time_to_live skipped: {exc}")

    return table_name


def bootstrap_sqs_and_eventbridge() -> str:
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "zone-updated-dlq")

    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "zone-updated",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )

    # Mirrors inventory_stack.py's ZoneUpdatedRule (EventBridge -> SQS) so
    # PutEvents from the "inventory-admin" source actually lands on the
    # queue locally, the same path production uses — not just a queue
    # that only works if something calls SendMessage directly.
    _wire_rule(
        events,
        "ZoneUpdatedRule",
        {"source": ["inventory-admin"], "detail-type": ["inventory.zone.updated"]},
        "zone-updated-target",
        queue_arn,
        unwrap_detail=True,
    )

    # Local-dev-only debug queue: no real SMS provider exists locally, so
    # this is how a developer sees the plaintext OTP identity-auth
    # publishes to identity.otp.requested — see peek_otp.py. Nothing
    # like this exists in production; it's purely a local visibility aid.
    _otp_debug_queue_url, otp_debug_queue_arn = _get_or_create_queue(sqs, "otp-requested-debug")
    _wire_rule(
        events,
        "OtpRequestedDebugRule",
        {"source": ["identity-auth"], "detail-type": ["identity.otp.requested"]},
        "otp-debug-target",
        otp_debug_queue_arn,
    )

    return queue_url


def bootstrap_stock_changed_queue() -> str:
    """MA-116 FR-5 / MA-118 FR-6's agreed `StockChanged` contract — wired
    the same way as `zone-updated` above (EventBridge -> per-consumer SQS
    + DLQ). No real producer exists yet (Inventory's reserve/commit/
    release, MA-118, is spec'd but not implemented) — this provisions
    Catalog's consumer side of the contract now so it's provable via a
    directly-published test event ahead of that landing."""
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "stock-changed-dlq")
    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "stock-changed",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )
    _wire_rule(
        events,
        "StockChangedRule",
        {"source": ["inventory"], "detail-type": ["inventory.stock.changed"]},
        "stock-changed-target",
        queue_arn,
        unwrap_detail=True,  # MA-48 — see _wire_rule's own docstring
    )
    return queue_url


def bootstrap_catalog_images_bucket() -> None:
    """Product images uploaded from the admin portal. Anyone may read them
    (a bucket policy allowing s3:GetObject), standing in for production's
    CloudFront distribution; only the catalog service writes. Idempotent."""
    # Path-style: the moto:5000 endpoint can't serve <bucket>.moto hostnames.
    s3 = boto3.client("s3", config=BotoConfig(s3={"addressing_style": "path"}), **_creds)
    existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    if CATALOG_IMAGE_BUCKET not in existing:
        s3.create_bucket(Bucket=CATALOG_IMAGE_BUCKET)
        print(f"[s3] created bucket {CATALOG_IMAGE_BUCKET}")
    else:
        print(f"[s3] bucket {CATALOG_IMAGE_BUCKET} already exists, skipping")
    s3.put_bucket_policy(
        Bucket=CATALOG_IMAGE_BUCKET,
        Policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": "*",
                        "Action": "s3:GetObject",
                        "Resource": f"arn:aws:s3:::{CATALOG_IMAGE_BUCKET}/*",
                    }
                ],
            }
        ),
    )


def bootstrap_order_cancelled_queue() -> str:
    """MA-118 FR-5 — Inventory's own consumer queue for `OrderCancelled`.
    No real producer exists yet (Order Service, MA-97, not built) — same
    "provision the consumer side of the contract now" reasoning as
    `bootstrap_stock_changed_queue` above applied to Catalog; this one is
    Inventory provisioning its own queue+rule ahead of Order Service
    landing, not Catalog's."""
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "order-cancelled-dlq")
    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "order-cancelled",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )
    _wire_rule(
        events,
        "OrderCancelledRule",
        {"source": ["order"], "detail-type": ["OrderCancelled"]},
        "order-cancelled-target",
        queue_arn,
        unwrap_detail=True,
    )
    return queue_url


def bootstrap_catalog_updated_queue() -> str:
    """MA-118 FR-8 — Inventory's consumer queue for `CatalogUpdated`, the
    only mechanism by which a `stock` row is ever provisioned (see
    services/inventory/src/adapters/catalog_updated_consumer.py's module
    docstring). **Worse than OrderCancelled's gap above**: Catalog has no
    outbox/publish mechanism of any kind today (confirmed by reading its
    source), not just "the owning service isn't built yet" — so this
    queue/rule has no real producer to ever feed it until Catalog grows
    one (MA-94/MA-116's own future scope, not this story's). See
    seed_inventory_stock.py for how local dev exercises this consumer
    anyway, by publishing a CatalogUpdated-shaped event directly through
    this real EventBridge/SQS wiring."""
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "catalog-updated-dlq")
    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "catalog-updated",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )
    _wire_rule(
        events,
        "CatalogUpdatedRule",
        {"source": ["catalog"], "detail-type": ["CatalogUpdated"]},
        "catalog-updated-target",
        queue_arn,
        unwrap_detail=True,
    )
    return queue_url


def bootstrap_order_events_queue() -> str:
    """MA-25's `order-events-q` — Order Service's (MA-132) sole consumer
    queue, fed by Subscription Service's (MA-131) `SubscriptionOrderDue`
    on the same default bus, same queue-with-DLQ shape as the others."""
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "order-events-q-dlq")
    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "order-events-q",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )
    _wire_rule(
        events,
        "SubscriptionOrderDueRule",
        {"source": ["subscription"], "detail-type": ["SubscriptionOrderDue"]},
        "subscription-order-due-target",
        queue_arn,
    )
    return queue_url


def bootstrap_wallet_events_queue() -> str:
    """MA-24's `wallet-events-q` — the single queue Wallet Service (MA-127)
    consumes: User Service's `UserRegistered` (MA-1 baseline) and Payment
    Service's recharge `PaymentConfirmed` (MA-126), routed here by two
    separate EventBridge rules on the same default bus, same
    queue-with-DLQ shape as `zone-updated`/`stock-changed` above."""
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "wallet-events-q-dlq")
    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "wallet-events-q",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )
    _wire_rule(
        events,
        "WalletUserRegisteredRule",
        {"source": ["user"], "detail-type": ["UserRegistered"]},
        "wallet-user-registered-target",
        queue_arn,
    )
    # MA-126 SS8.3's new rule — only recharge PaymentConfirmed events reach
    # Wallet Service; a future purpose=ORDER PaymentConfirmed (MA-97) is
    # deliberately not matched by this pattern.
    _wire_rule(
        events,
        "PaymentConfirmedWalletRechargeRule",
        {
            "source": ["payment"],
            "detail-type": ["PaymentConfirmed"],
            "detail": {"purpose": ["WALLET_RECHARGE"]},
        },
        "payment-confirmed-wallet-recharge-target",
        queue_arn,
    )
    return queue_url


def bootstrap_subscription_events_queue() -> str:
    """MA-140's `subscription-events-q` — Subscription Service's own SQS
    consumer queue, fed by User Service's `user.status.changed` (MA-139),
    routed here by an EventBridge rule filtered to `detail.newStatus` in
    `[Suspended, Deactivated]` (spec §6's `UserStatusChangedRule`) — a
    reactivation (`newStatus = Active`) never reaches this queue at all,
    per MA-39's D2/this spec's one-directional (pause-only) design.
    Same queue-with-DLQ shape as `wallet-events-q`/`order-events-q`
    above; a new, separate queue rather than sharing one, per spec §11
    point 3 (unrelated event sources shouldn't share a failure/redrive
    domain)."""
    sqs = boto3.client("sqs", **_creds)
    events = boto3.client("events", **_creds)

    _dlq_url, dlq_arn = _get_or_create_queue(sqs, "subscription-events-q-dlq")
    queue_url, queue_arn = _get_or_create_queue(
        sqs,
        "subscription-events-q",
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})
        },
    )
    _wire_rule(
        events,
        "UserStatusChangedRule",
        {
            "source": ["user"],
            "detail-type": ["user.status.changed"],
            "detail": {"payload": {"newStatus": ["Suspended", "Deactivated"]}},
        },
        "user-status-changed-target",
        queue_arn,
    )
    return queue_url


def _write_env_file(service_dir: str, values: dict[str, str]) -> None:
    # Overridable so the one-shot "bootstrap" compose service can write
    # each service's .env.local into a shared docker volume (mounted at
    # e.g. /shared/<service>) instead of the host path — the app
    # containers mount that same volume and read .env.local from there,
    # rather than sharing a host bind-mount (which would race the file's
    # first-ever creation against the app container's own mount setup).
    output_root = Path(os.environ.get("LOCAL_DEV_ENV_OUTPUT_ROOT", _SERVICES_DIR))
    path = output_root / service_dir / ".env.local"
    path.parent.mkdir(parents=True, exist_ok=True)
    # boto3's default credential chain (env vars / ~/.aws/credentials /
    # IAM role) needs *something* present or every client construction
    # raises NoCredentialsError before a single request reaches moto —
    # which doesn't check these values, so any non-empty string works.
    # Every service here talks to moto only, so these are written
    # unconditionally rather than relying on the developer's own shell
    # already having AWS creds exported (true on the machine this was
    # built on, but not guaranteed elsewhere — and never true inside a
    # freshly built container).
    all_values = {"AWS_ACCESS_KEY_ID": "local", "AWS_SECRET_ACCESS_KEY": "local", **values}
    lines = [f"{key}={value}" for key, value in all_values.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[env] wrote {path}")


def main() -> None:
    pool_id, client_id = bootstrap_cognito()
    admin_pool_id, admin_client_id = bootstrap_admin_cognito()
    table_name = bootstrap_dynamodb()
    cart_table_name = bootstrap_cart_table()
    queue_url = bootstrap_sqs_and_eventbridge()
    stock_changed_queue_url = bootstrap_stock_changed_queue()
    order_cancelled_queue_url = bootstrap_order_cancelled_queue()
    catalog_updated_queue_url = bootstrap_catalog_updated_queue()
    wallet_events_queue_url = bootstrap_wallet_events_queue()
    order_events_queue_url = bootstrap_order_events_queue()
    subscription_events_queue_url = bootstrap_subscription_events_queue()
    bootstrap_catalog_images_bucket()

    # AWS_ENDPOINT_URL (unprefixed): the standard env var name botocore
    # itself reads natively — written once per service's .env.local so
    # each service's run_local.py-style entrypoint can load it into the
    # real process environment before boto3 constructs any client. No
    # per-service Settings field or adapter parameter needed for it.
    _write_env_file(
        "identity-auth",
        {
            "IDENTITY_AUTH_COGNITO_USER_POOL_ID": pool_id,
            "IDENTITY_AUTH_COGNITO_CLIENT_ID": client_id,
            "IDENTITY_AUTH_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "IDENTITY_AUTH_OTP_REQUESTS_TABLE_NAME": table_name,
            "IDENTITY_AUTH_REDIS_HOST": REDIS_HOST,
            "IDENTITY_AUTH_REDIS_PORT": str(REDIS_PORT),
            "IDENTITY_AUTH_REDIS_USE_TLS": "false",
            "IDENTITY_AUTH_EVENT_BUS_NAME": "default",
            "IDENTITY_AUTH_ADMIN_COGNITO_USER_POOL_ID": admin_pool_id,
            "IDENTITY_AUTH_ADMIN_COGNITO_CLIENT_ID": admin_client_id,
            "IDENTITY_AUTH_ADMIN_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_identity_auth"
            ),
        },
    )
    _write_env_file(
        "user",
        {
            "USER_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_user"
            ),
            "USER_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "USER_COGNITO_USER_POOL_ID": pool_id,
            "USER_INVENTORY_INTERNAL_BASE_URL": INVENTORY_HTTP_URL,
            "USER_EVENT_BUS_NAME": "default",
            # Local dev only — run_local.py's stand-in admin authorizer
            # asks identity-auth for the caller's roles/pages here.
            "USER_LOCAL_ADMIN_ACCESS_URL": ADMIN_ACCESS_URL,
        },
    )
    _write_env_file(
        "inventory",
        {
            "INVENTORY_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_inventory"
            ),
            "INVENTORY_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "INVENTORY_REDIS_HOST": REDIS_HOST,
            "INVENTORY_REDIS_PORT": str(REDIS_PORT),
            "INVENTORY_REDIS_USE_TLS": "false",
            "INVENTORY_ZONE_UPDATED_QUEUE_URL": queue_url,
            # Local dev only — see handlers/app.py's comment. The Flutter
            # web build runs on a different localhost port than this
            # service, so the browser blocks every call as cross-origin
            # without this. Read directly from os.environ there (not
            # through config.env.Settings) to avoid forcing eager
            # Settings validation at module-import time.
            "INVENTORY_CORS_ALLOW_ALL": "true",
            # Local dev only — see handlers/local_admin_auth.py's own
            # docstring. Inventory's admin routes are FastAPI/ALB, not
            # Lambda, so they have no other local stand-in for API
            # Gateway's authorizer + parameter-mapping hop; without this,
            # a real browser session (which sends `Authorization: Bearer
            # <token>`, not X-Admin-* headers) 401s on every admin route.
            "INVENTORY_LOCAL_ADMIN_AUTH": "true",
            "INVENTORY_LOCAL_ADMIN_ACCESS_URL": ADMIN_ACCESS_URL,
            # MA-118/MA-119/MA-150 ------------------------------------
            "INVENTORY_EVENT_BUS_NAME": "default",
            "INVENTORY_EVENT_SOURCE": "inventory",
            "INVENTORY_ORDER_CANCELLED_QUEUE_URL": order_cancelled_queue_url,
            "INVENTORY_CATALOG_UPDATED_QUEUE_URL": catalog_updated_queue_url,
            # Shortened for local dev so a manual curl walkthrough
            # (impl-plan §6 Acceptance Check) doesn't require waiting out
            # a real 15-minute TTL to see the sweep act.
            "INVENTORY_RESERVATION_TTL_SECONDS": "20",
            "INVENTORY_TTL_SWEEP_INTERVAL_SECONDS": "5",
        },
    )
    _write_env_file(
        "catalog",
        {
            "CATALOG_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_catalog"
            ),
            "CATALOG_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "CATALOG_STOCK_CHANGED_QUEUE_URL": stock_changed_queue_url,
            # Local dev only — see inventory's identical entry above for
            # why (Flutter web's browser-origin CORS block).
            "CATALOG_CORS_ALLOW_ALL": "true",
            # Local dev only — see catalog's handlers/local_admin_auth.py
            # own docstring. Catalog's admin routes are FastAPI/ALB, not
            # Lambda, so they have no other local stand-in for API
            # Gateway's authorizer + parameter-mapping hop; without this,
            # a real browser session 401s on every admin route.
            "CATALOG_LOCAL_ADMIN_AUTH": "true",
            "CATALOG_LOCAL_ADMIN_ACCESS_URL": ADMIN_ACCESS_URL,
            # Product image uploads (bucket created by bootstrap_catalog_images_bucket).
            "CATALOG_IMAGE_BUCKET": CATALOG_IMAGE_BUCKET,
            "CATALOG_IMAGE_PUBLIC_BASE_URL": CATALOG_IMAGE_PUBLIC_BASE_URL,
            # MA-156 (MA-42) — CatalogUpdated publish. The EventBridge
            # rule/queue/DLQ this feeds are already wired above
            # (bootstrap_catalog_updated_queue()) — only these two env
            # vars were missing.
            "CATALOG_EVENT_BUS_NAME": "default",
            "CATALOG_EVENT_SOURCE": "catalog",
        },
    )
    _write_env_file(
        "cart",
        {
            # Every key here is prefixed CART_CART_*/CART_* per
            # config.env.Settings' own SettingsConfigDict(env_prefix=
            # "CART_") — pydantic-settings prepends the prefix to the
            # field name verbatim, it doesn't replace a leading "cart_"
            # already in it (matches e.g. identity-auth's own
            # IDENTITY_AUTH_OTP_REQUESTS_TABLE_NAME for
            # otp_requests_table_name).
            "CART_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "CART_CART_TABLE_NAME": cart_table_name,
            "CART_EVENT_BUS_NAME": "default",
            "CART_CATALOG_INTERNAL_BASE_URL": CATALOG_HTTP_URL,
            "CART_USER_INTERNAL_BASE_URL": USER_HTTP_URL,
            "CART_PRICING_INTERNAL_BASE_URL": PRICING_HTTP_URL,
            # MA-135 — the subscription wallet gate's balance read
            # (Wallet's GET /wallet/internal/balance). Unset, every
            # subscription line add would fail closed.
            "CART_WALLET_INTERNAL_BASE_URL": WALLET_HTTP_URL,
        },
    )
    _write_env_file(
        "wallet",
        {
            "WALLET_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_wallet"
            ),
            "WALLET_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "WALLET_EVENT_BUS_NAME": "default",
            "WALLET_EVENTS_QUEUE_URL": wallet_events_queue_url,
            # Local dev only — Flutter web's browser-origin CORS block,
            # same reasoning as inventory/catalog's identical entries.
            "WALLET_CORS_ALLOW_ALL": "true",
            # Admin portal routes: identity-auth lookup standing in for API
            # Gateway's admin authorizer (shared/handlers/admin_auth.py).
            "WALLET_LOCAL_ADMIN_AUTH": "true",
            "WALLET_LOCAL_ADMIN_ACCESS_URL": ADMIN_ACCESS_URL,
        },
    )
    _write_env_file(
        "payment",
        {
            "PAYMENT_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_payment"
            ),
            "PAYMENT_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "PAYMENT_EVENT_BUS_NAME": "default",
            "PAYMENT_WALLET_INTERNAL_BASE_URL": WALLET_HTTP_URL,
            # Razorpay credentials are NOT provisioned by bootstrap.py —
            # moto has no Razorpay equivalent. Under docker compose they come
            # from the gitignored local-dev/.env (see .env.example) as real
            # env vars; for a native run, copy payment/.env.local.example
            # and fill in rzp_test_* values yourself.
            "PAYMENT_CORS_ALLOW_ALL": "true",
            # Admin portal routes: identity-auth lookup standing in for API
            # Gateway's admin authorizer (shared/handlers/admin_auth.py).
            "PAYMENT_LOCAL_ADMIN_AUTH": "true",
            "PAYMENT_LOCAL_ADMIN_ACCESS_URL": ADMIN_ACCESS_URL,
        },
    )
    _write_env_file(
        "subscription",
        {
            "SUBSCRIPTION_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}"
                "/milkful_subscription"
            ),
            "SUBSCRIPTION_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "SUBSCRIPTION_EVENT_BUS_NAME": "default",
            "SUBSCRIPTION_CATALOG_BASE_URL": CATALOG_HTTP_URL,
            # MA-140 — consumes User Service's user.status.changed.
            "SUBSCRIPTION_USER_STATUS_EVENTS_QUEUE_URL": subscription_events_queue_url,
            # Local dev only — Flutter web's browser-origin CORS block,
            # same reasoning as inventory/catalog/wallet's identical entries.
            "SUBSCRIPTION_CORS_ALLOW_ALL": "true",
        },
    )
    _write_env_file(
        "order",
        {
            "ORDER_DATABASE_URL": (
                f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/milkful_order"
            ),
            "ORDER_AWS_REGION": REGION,
            "AWS_ENDPOINT_URL": ENDPOINT_URL,
            "ORDER_EVENT_BUS_NAME": "default",
            "ORDER_EVENTS_QUEUE_URL": order_events_queue_url,
            "ORDER_USER_INTERNAL_BASE_URL": USER_HTTP_URL,
            "ORDER_PRICING_BASE_URL": PRICING_HTTP_URL,
            "ORDER_WALLET_INTERNAL_BASE_URL": WALLET_HTTP_URL,
            # MA-136 cart checkout — Cart's internal read/clear and
            # Subscription's internal create.
            "ORDER_CART_INTERNAL_BASE_URL": CART_HTTP_URL,
            "ORDER_SUBSCRIPTION_INTERNAL_BASE_URL": SUBSCRIPTION_HTTP_URL,
            # MA-163 offline sales.
            "ORDER_INVENTORY_INTERNAL_BASE_URL": INVENTORY_HTTP_URL,
            "ORDER_IDENTITY_INTERNAL_BASE_URL": IDENTITY_AUTH_HTTP_URL,
            "ORDER_CATALOG_BASE_URL": CATALOG_HTTP_URL,
            # Local dev only — Flutter web's browser-origin CORS block,
            # same reasoning as inventory/catalog/wallet's identical entries.
            "ORDER_CORS_ALLOW_ALL": "true",
            # Admin portal routes: identity-auth lookup standing in for API
            # Gateway's admin authorizer (shared/handlers/admin_auth.py).
            "ORDER_LOCAL_ADMIN_AUTH": "true",
            "ORDER_LOCAL_ADMIN_ACCESS_URL": ADMIN_ACCESS_URL,
        },
    )
    print("\nDone. Next: python apply_migrations.py, then start each service.")


if __name__ == "__main__":
    main()
