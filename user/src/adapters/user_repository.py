"""SQLAlchemy Core repository for users/addresses/user_consents/
outbox_events/zone_slots. Per services/README.md §3.7: the only place
allowed to import SQLAlchemy for this concern.

Same portable-types approach as MA-95's zone_repository.py — the same
table definitions run against Postgres (production) and an in-memory
SQLite engine (tests), a documented fidelity gap.
"""

import logging
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    MetaData,
    String,
    Table,
    and_,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from adapters.retry import call_with_retry
from domain.exceptions import (
    AddressNotFoundError,
    CustomerAlreadyExistsError,
    CustomerNotFoundError,
    DefaultAddressDeleteError,
    ExternalServiceUnavailableError,
    UserNotFoundError,
)
from domain.models import (
    Address,
    Consent,
    CustomerAccount,
    CustomerPage,
    DeliverySlot,
    InitialStatus,
    ProfileChange,
    ProfileChangeField,
    ProfileChangeType,
    RegistrationResult,
    UserProfile,
    UserStatusHistoryEntry,
)

logger = logging.getLogger(__name__)

metadata = MetaData()

users_table = Table(
    "users",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("cognito_sub", String(128), nullable=False, unique=True),
    Column("name", String(100), nullable=False),
    # Unique since migrations/0007_unique_user_mobile.sql.
    Column("mobile", String(20), nullable=False, unique=True),
    Column("email", String(255), nullable=True),
    Column("preferred_slot_id", String(64), nullable=True),
    # Added by migrations/0002_add_account_type.sql — spec MA-107 FR-1.
    # App sign-up always inserts "B2C"; the portal's Add Customer
    # (POST /v1/admin/customers) can also create "B2B" accounts.
    # migrations/0002's own comment predates that.
    Column("account_type", String(16), nullable=False, default="B2C"),
    CheckConstraint("account_type IN ('B2C', 'B2B')", name="ck_users_account_type"),
    # Added by migrations/0004_customer_status.sql — MA-139 §7. Additive,
    # defaulted 'Active' for every pre-existing row.
    Column("status", String(16), nullable=False, default="Active"),
    CheckConstraint(
        "status IN ('Active', 'Suspended', 'Deactivated')", name="ck_users_status"
    ),
    Column("status_reason", String(500), nullable=True),
    Column("status_effective_from", Date, nullable=True),
    Column("suspended_until", Date, nullable=True),
    # Added by migrations/0005_cognito_sync_pending.sql -- code-review
    # fix, not itself part of MA-139's spec. See UserRepositoryPort's
    # own docstring (adapters/interfaces.py) for what this tracks.
    Column("cognito_sync_pending", Boolean, nullable=False, default=False),
)

# MA-139 §7 — durable audit trail for every status transition. Never
# updated/deleted, only inserted — this service's own fallback source of
# truth until MA-50's audit pipeline exists (spec §3).
user_status_history_table = Table(
    "user_status_history",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("previous_status", String(16), nullable=True),
    Column("new_status", String(16), nullable=False),
    Column("reason", String(500), nullable=True),
    Column("effective_from", Date, nullable=True),
    Column("actor_admin_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

addresses_table = Table(
    "addresses",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("lines", JSON, nullable=False),
    Column("city", String(100), nullable=False),
    Column("state", String(100), nullable=False),
    Column("pincode", String(6), nullable=False),
    Column("lat", Float, nullable=False),
    Column("lng", Float, nullable=False),
    Column("landmark", String(255), nullable=True),
    Column("is_default", Boolean, nullable=False, default=False),
    # Added by migrations/0003_add_zone_id.sql — MA-25 Step 6 companion
    # change. Nullable: existing rows, and any registration predating
    # the mobile client sending zoneId, have none.
    Column("zone_id", String(64), nullable=True),
)

# migrations/0006_user_profile_history.sql
user_profile_history_table = Table(
    "user_profile_history",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("field", String(16), nullable=False),
    Column("change_type", String(16), nullable=False),
    Column("address_id", String(36), nullable=True),
    Column("old_value", JSON, nullable=True),
    Column("new_value", JSON, nullable=True),
    Column("changed_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

user_consents_table = Table(
    "user_consents",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(36), ForeignKey("users.id"), nullable=False),
    Column("type", String(32), nullable=False),
    Column("version", String(32), nullable=True),
    Column("accepted", Boolean, nullable=False, default=True),
    Column("accepted_at", String(64), nullable=False),
)

outbox_events_table = Table(
    "outbox_events",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("aggregate_id", String(36), nullable=False),
    Column("type", String(64), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("published_at", String(64), nullable=True),
    # Matches migrations/0001's created_at + idx_outbox_events_unpublished
    # partial index — needed so get_unpublished_outbox_events can actually
    # guarantee oldest-first delivery instead of relying on unspecified
    # scan order.
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

zone_slots_table = Table(
    "zone_slots",
    metadata,
    Column("zone_id", String(64), primary_key=True),
    Column("slot_id", String(64), primary_key=True),
    Column("label", String(100), nullable=False),
    Column("active", Boolean, nullable=False, default=True),
)


def create_schema(engine: Engine) -> None:
    """Test-only convenience — production schema ownership is the raw SQL
    migration file, not this."""
    metadata.create_all(engine)


class SqlAlchemyUserRepository:
    def __init__(self, engine: Engine, correlation_id: str = "") -> None:
        self._engine = engine
        self._correlation_id = correlation_id

    def set_correlation_id(self, correlation_id: str) -> None:
        self._correlation_id = correlation_id

    @staticmethod
    def _fetch_user_with_default_address(conn, cognito_sub: str):
        """Shared by get_by_cognito_sub and get_profile_by_sub — both need
        the same 'user row, then its default address row' read, just
        mapped to different result types. Returns (user_row, default_row)
        with user_row None if no such user exists."""
        user_row = conn.execute(
            select(users_table).where(users_table.c.cognito_sub == cognito_sub)
        ).fetchone()
        if user_row is None:
            return None, None
        default_row = conn.execute(
            select(addresses_table).where(
                addresses_table.c.user_id == user_row.id,
                addresses_table.c.is_default.is_(True),
            )
        ).fetchone()
        return user_row, default_row

    def get_by_cognito_sub(self, cognito_sub: str) -> RegistrationResult | None:
        """Cheap indexed read, no transaction — lets callers short-circuit
        a duplicate registration (skipping the Inventory call and Cognito
        sync entirely) before ever attempting `register()`."""
        try:
            with self._engine.connect() as conn:
                user_row, default_row = self._fetch_user_with_default_address(conn, cognito_sub)
                if user_row is None:
                    return None
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_by_cognito_sub failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError(
                "Failed to look up existing registration"
            ) from exc

        return RegistrationResult(
            user_id=user_row.id,
            default_address_id=default_row.id if default_row else "",
            is_new_user=False,
        )

    def get_profile_by_sub(self, cognito_sub: str) -> UserProfile | None:
        """Spec MA-107 FR-2 — resolved by the JWT `sub` claim only, never
        a client-supplied ID (services/README.md §5b)."""
        try:
            with self._engine.connect() as conn:
                user_row, default_row = self._fetch_user_with_default_address(conn, cognito_sub)
                if user_row is None:
                    return None
                addresses = _load_addresses(conn, user_row.id)
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_profile_by_sub failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load profile") from exc

        return UserProfile(
            user_id=user_row.id,
            name=user_row.name,
            mobile=user_row.mobile,
            account_type=user_row.account_type,
            default_address_id=default_row.id if default_row else "",
            default_address_state=default_row.state if default_row else None,
            default_address_zone_id=default_row.zone_id if default_row else None,
            default_address=_row_to_address(default_row) if default_row else None,
            email=user_row.email,
            addresses=addresses,
        )

    # --- Profile editing (from the mobile app) ---------------------------
    #
    # Every write locks the customer's users row first, so two edits from
    # the app can't interleave, and records a ProfileChange snapshot in the
    # same transaction as the change: the history can never miss or invent
    # an edit. All resolve the customer by JWT sub only.

    def _profile_write(self, op_name: str, cognito_sub: str, fn):
        try:
            with self._engine.begin() as conn:
                user_row = conn.execute(
                    select(users_table).where(users_table.c.cognito_sub == cognito_sub).with_for_update()
                ).fetchone()
                if user_row is None:
                    raise UserNotFoundError("No profile found for this account")
                return fn(conn, user_row)
        except SQLAlchemyError as exc:
            logger.error(
                f"user_repository.{op_name} failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to update profile") from exc

    def update_profile(
        self, cognito_sub: str, name: str | None, email: str | None, email_set: bool
    ) -> list[ProfileChange]:
        """`name=None` / `email_set=False` leave that field alone. Returns
        the changes actually made (none if the values were unchanged)."""

        def _do(conn, user_row):
            values: dict = {}
            changes: list[ProfileChange] = []
            if name is not None and name != user_row.name:
                values["name"] = name
                changes.append(_insert_history(
                    conn, user_row.id, ProfileChangeField.NAME, ProfileChangeType.UPDATED,
                    {"value": user_row.name}, {"value": name},
                ))
            if email_set and email != user_row.email:
                values["email"] = email
                changes.append(_insert_history(
                    conn, user_row.id, ProfileChangeField.EMAIL, ProfileChangeType.UPDATED,
                    {"value": user_row.email}, {"value": email},
                ))
            if values:
                conn.execute(update(users_table).where(users_table.c.id == user_row.id).values(**values))
            return changes

        return self._profile_write("update_profile", cognito_sub, _do)

    def add_address(self, cognito_sub: str, address: Address, make_default: bool) -> Address:
        """Adds an address (zone_id already verified by the caller). With
        make_default, it replaces the current default, recorded as a
        separate DEFAULT_CHANGED entry."""

        def _do(conn, user_row):
            existing = _load_addresses(conn, user_row.id)
            previous_default = next((a for a in existing if a.is_default), None)
            becomes_default = make_default or previous_default is None
            if becomes_default and previous_default is not None:
                conn.execute(
                    update(addresses_table)
                    .where(addresses_table.c.id == previous_default.id)
                    .values(is_default=False)
                )
            new_id = str(uuid.uuid4())
            conn.execute(
                addresses_table.insert().values(
                    id=new_id,
                    user_id=user_row.id,
                    lines=address.lines,
                    city=address.city,
                    state=address.state,
                    pincode=address.pincode,
                    lat=address.lat,
                    lng=address.lng,
                    landmark=address.landmark,
                    is_default=becomes_default,
                    zone_id=address.zone_id,
                )
            )
            added = _load_address(conn, user_row.id, new_id)
            _insert_history(
                conn, user_row.id, ProfileChangeField.ADDRESS, ProfileChangeType.ADDED,
                None, address_snapshot(added), address_id=new_id,
            )
            if becomes_default and previous_default is not None:
                _insert_history(
                    conn, user_row.id, ProfileChangeField.ADDRESS, ProfileChangeType.DEFAULT_CHANGED,
                    address_snapshot(previous_default), address_snapshot(added), address_id=new_id,
                )
            return added

        return self._profile_write("add_address", cognito_sub, _do)

    def update_address(self, cognito_sub: str, address_id: str, updated: Address) -> Address:
        """Replaces an address's contents (zone_id already verified by the
        caller when the location changed). Its default flag is unchanged.
        No history row when nothing actually changed."""

        def _do(conn, user_row):
            current = _load_address(conn, user_row.id, address_id)
            if current is None:
                raise AddressNotFoundError("Address not found")
            values = dict(
                lines=updated.lines,
                city=updated.city,
                state=updated.state,
                pincode=updated.pincode,
                lat=updated.lat,
                lng=updated.lng,
                landmark=updated.landmark,
                zone_id=updated.zone_id,
            )
            before = address_snapshot(current)
            conn.execute(update(addresses_table).where(addresses_table.c.id == address_id).values(**values))
            after_address = _load_address(conn, user_row.id, address_id)
            after = address_snapshot(after_address)
            if after != before:
                _insert_history(
                    conn, user_row.id, ProfileChangeField.ADDRESS, ProfileChangeType.UPDATED,
                    before, after, address_id=address_id,
                )
            return after_address

        return self._profile_write("update_address", cognito_sub, _do)

    def delete_address(self, cognito_sub: str, address_id: str) -> Address:
        """The default address can't be deleted (the customer always keeps
        a delivery address): make another one the default first."""

        def _do(conn, user_row):
            current = _load_address(conn, user_row.id, address_id)
            if current is None:
                raise AddressNotFoundError("Address not found")
            if current.is_default:
                raise DefaultAddressDeleteError(
                    "This is your default address. Make another address the default before deleting it."
                )
            conn.execute(addresses_table.delete().where(addresses_table.c.id == address_id))
            _insert_history(
                conn, user_row.id, ProfileChangeField.ADDRESS, ProfileChangeType.REMOVED,
                address_snapshot(current), None, address_id=address_id,
            )
            return current

        return self._profile_write("delete_address", cognito_sub, _do)

    def set_default_address(self, cognito_sub: str, address_id: str) -> Address:
        def _do(conn, user_row):
            target = _load_address(conn, user_row.id, address_id)
            if target is None:
                raise AddressNotFoundError("Address not found")
            if target.is_default:
                return target
            previous_default = next((a for a in _load_addresses(conn, user_row.id) if a.is_default), None)
            conn.execute(
                update(addresses_table)
                .where(addresses_table.c.user_id == user_row.id)
                .values(is_default=False)
            )
            conn.execute(
                update(addresses_table).where(addresses_table.c.id == address_id).values(is_default=True)
            )
            new_default = _load_address(conn, user_row.id, address_id)
            _insert_history(
                conn, user_row.id, ProfileChangeField.ADDRESS, ProfileChangeType.DEFAULT_CHANGED,
                address_snapshot(previous_default) if previous_default else None,
                address_snapshot(new_default), address_id=address_id,
            )
            return new_default

        return self._profile_write("set_default_address", cognito_sub, _do)

    def get_profile_history(self, customer_id: str) -> list[ProfileChange]:
        """Newest first."""
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(user_profile_history_table)
                    .where(user_profile_history_table.c.user_id == customer_id)
                    .order_by(user_profile_history_table.c.changed_at.desc(), user_profile_history_table.c.id)
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_profile_history failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load profile history") from exc
        return [_row_to_profile_change(r) for r in rows]

    def register(
        self,
        cognito_sub: str,
        mobile: str,
        name: str,
        email: str | None,
        addresses: list[Address],
        preferred_slot_id: str | None,
        consents: list[Consent],
        outbox_event_type: str,
        outbox_payload: dict,
        account_type: str = "B2C",
        initial_status: InitialStatus | None = None,
    ) -> RegistrationResult:
        try:
            with self._engine.begin() as conn:
                existing = conn.execute(
                    select(users_table).where(users_table.c.cognito_sub == cognito_sub)
                ).fetchone()
                if existing is not None:
                    default_row = conn.execute(
                        select(addresses_table).where(
                            addresses_table.c.user_id == existing.id,
                            addresses_table.c.is_default.is_(True),
                        )
                    ).fetchone()
                    return RegistrationResult(
                        user_id=existing.id,
                        default_address_id=default_row.id if default_row else "",
                        is_new_user=False,
                    )

                user_id = str(uuid.uuid4())
                conn.execute(
                    users_table.insert().values(
                        id=user_id,
                        cognito_sub=cognito_sub,
                        name=name,
                        mobile=mobile,
                        email=email,
                        preferred_slot_id=preferred_slot_id,
                        account_type=account_type,
                    )
                )
                if initial_status is not None:
                    _insert_initial_status(conn, user_id, initial_status)

                default_address_id = ""
                for address in addresses:
                    address_id = str(uuid.uuid4())
                    if address.is_default:
                        default_address_id = address_id
                    conn.execute(
                        addresses_table.insert().values(
                            id=address_id,
                            user_id=user_id,
                            lines=address.lines,
                            city=address.city,
                            state=address.state,
                            pincode=address.pincode,
                            lat=address.lat,
                            lng=address.lng,
                            landmark=address.landmark,
                            is_default=address.is_default,
                            zone_id=address.zone_id,
                        )
                    )

                for consent in consents:
                    conn.execute(
                        user_consents_table.insert().values(
                            id=str(uuid.uuid4()),
                            user_id=user_id,
                            type=consent.type,
                            version=consent.version,
                            accepted=consent.accepted,
                            accepted_at=consent.accepted_at,
                        )
                    )

                # Same transaction as everything above — the whole point
                # of the outbox pattern (spec §9): a publish failure can
                # never mean the user wasn't created, or vice versa.
                conn.execute(
                    outbox_events_table.insert().values(
                        id=str(uuid.uuid4()),
                        aggregate_id=user_id,
                        type=outbox_event_type,
                        payload=outbox_payload,
                        published_at=None,
                    )
                )
        except IntegrityError as exc:
            # A concurrent registration for the same cognito_sub committed
            # first (the pre-check above and this INSERT aren't atomic
            # with each other). Per the idempotency contract this Port
            # documents, that must resolve to the existing row, not a 503.
            logger.info(
                "user_repository.register lost a concurrent-registration race,"
                " returning the existing row",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            existing_result = self.get_by_cognito_sub(cognito_sub)
            if existing_result is not None:
                return existing_result
            # Not the same login: the mobile number is already another
            # customer's (users.mobile is unique, migrations/0007).
            if self.find_customer_id_by_mobile(mobile) is not None:
                raise CustomerAlreadyExistsError(
                    "A customer with this mobile number already exists"
                ) from exc
            raise ExternalServiceUnavailableError("Failed to persist registration") from exc
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.register failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to persist registration") from exc

        return RegistrationResult(
            user_id=user_id, default_address_id=default_address_id, is_new_user=True
        )

    def get_delivery_slots(self, zone_id: str) -> list[DeliverySlot]:
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(zone_slots_table).where(
                        zone_slots_table.c.zone_id == zone_id,
                        zone_slots_table.c.active.is_(True),
                    )
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_delivery_slots failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load delivery slots") from exc

        return [DeliverySlot(id=row.slot_id, label=row.label) for row in rows]

    def get_unpublished_outbox_events(self, limit: int) -> list[dict]:
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(outbox_events_table)
                    .where(outbox_events_table.c.published_at.is_(None))
                    .order_by(outbox_events_table.c.created_at)
                    .limit(limit)
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_unpublished_outbox_events failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to read outbox") from exc

        return [
            {"id": row.id, "aggregateId": row.aggregate_id, "type": row.type, "payload": row.payload}
            for row in rows
        ]

    def mark_outbox_published(self, event_id: str) -> None:
        def _attempt() -> None:
            with self._engine.begin() as conn:
                conn.execute(
                    update(outbox_events_table)
                    .where(outbox_events_table.c.id == event_id)
                    .values(published_at=datetime.now(UTC).isoformat())
                )

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.error(
                "user_repository.mark_outbox_published failed, retrying",
                extra={
                    "correlationId": self._correlation_id,
                    "attempt": attempt,
                    "error": str(exc),
                },
            )

        try:
            # Retried here specifically because the caller already
            # published this event to EventBridge — a transient failure
            # marking it published (as opposed to failing to publish in
            # the first place) risks a duplicate re-delivery on the next
            # scheduled run, so it's worth a few quick attempts before
            # giving up.
            call_with_retry(
                _attempt,
                max_retries=2,
                backoff_base_seconds=0.1,
                retryable_exceptions=(SQLAlchemyError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except SQLAlchemyError as exc:
            raise ExternalServiceUnavailableError("Failed to mark outbox event published") from exc

    # --- MA-139: Customer Account Status ---

    def list_customers(
        self, status: str | None, search: str | None, page: int, page_size: int
    ) -> CustomerPage:
        """Spec section 4 FR-1. `lastStatusChangeAt` is computed via an
        outer join to a per-user MAX(created_at) subquery over
        user_status_history -- NULL for an account that's never had a
        status change, exactly as the spec requires (never falls back to
        status_effective_from, which is a DATE, not a timestamptz).
        Wrapped in call_with_retry (adapters/retry.py) -- same shape as
        identity-auth's structurally identical admin_user_repository.py
        list() -- so this DB read gets the same retry resilience every
        other adapter call in this service has, instead of failing on
        the first transient error."""
        last_change_subq = (
            select(
                user_status_history_table.c.user_id,
                func.max(user_status_history_table.c.created_at).label(
                    "last_status_change_at"
                ),
            )
            .group_by(user_status_history_table.c.user_id)
            .subquery()
        )

        conditions = []
        if status is not None:
            conditions.append(users_table.c.status == status)
        if search:
            like = f"%{search.strip().lower()}%"
            conditions.append(
                or_(
                    func.lower(users_table.c.name).like(like),
                    func.lower(users_table.c.mobile).like(like),
                    func.lower(func.coalesce(users_table.c.email, "")).like(like),
                )
            )

        def _attempt():
            with self._engine.connect() as conn:
                count_query = select(func.count()).select_from(users_table)
                if conditions:
                    count_query = count_query.where(and_(*conditions))
                total = conn.execute(count_query).scalar_one()

                query = select(users_table, last_change_subq.c.last_status_change_at).select_from(
                    users_table.outerjoin(
                        last_change_subq, users_table.c.id == last_change_subq.c.user_id
                    )
                )
                if conditions:
                    query = query.where(and_(*conditions))
                rows = conn.execute(
                    query.order_by(users_table.c.name)
                    .limit(page_size)
                    .offset((page - 1) * page_size)
                ).fetchall()
                return total, rows

        try:
            total, rows = call_with_retry(
                _attempt,
                max_retries=2,
                backoff_base_seconds=0.1,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.list_customers failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to list customers") from exc

        items = [
            _row_to_customer_account(row, last_status_change_at=row.last_status_change_at)
            for row in rows
        ]
        return CustomerPage(items=items, total=total, page=page, page_size=page_size)

    def get_customer_by_id(self, customer_id: str) -> CustomerAccount | None:
        try:
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(users_table).where(users_table.c.id == customer_id)
                ).fetchone()
                if row is None:
                    return None
                last_change_row = conn.execute(
                    select(func.max(user_status_history_table.c.created_at)).where(
                        user_status_history_table.c.user_id == customer_id
                    )
                ).fetchone()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_customer_by_id failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load customer") from exc

        last_status_change_at = last_change_row[0] if last_change_row else None
        return _row_to_customer_account(row, last_status_change_at=last_status_change_at)

    def find_customers_by_subs(self, cognito_subs: list[str]) -> list[CustomerAccount]:
        """The customers with these Cognito subs (unknown subs are skipped).
        Orders, wallet entries and payments are keyed by sub, so the admin
        portal resolves names through this."""
        if not cognito_subs:
            return []
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(users_table).where(users_table.c.cognito_sub.in_(cognito_subs))
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.find_customers_by_subs failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up customers") from exc
        return [_row_to_customer_account(row, last_status_change_at=None) for row in rows]

    def search_customers(
        self, search: str, account_type: str | None, status: str | None, limit: int
    ) -> list[CustomerAccount]:
        """MA-165 FR-1: name or mobile contains `search` (case-insensitive),
        optionally narrowed by account type and status, sorted by name then
        mobile. Email is deliberately not searched (the Orders page doesn't
        get email search). `%`, `_` and `\\` in `search` match literally."""
        escaped = (
            search.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        like = f"%{escaped}%"
        conditions = [
            or_(
                func.lower(users_table.c.name).like(like, escape="\\"),
                func.lower(users_table.c.mobile).like(like, escape="\\"),
            )
        ]
        if account_type is not None:
            conditions.append(users_table.c.account_type == account_type)
        if status is not None:
            conditions.append(users_table.c.status == status)
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(users_table)
                    .where(and_(*conditions))
                    .order_by(users_table.c.name, users_table.c.mobile)
                    .limit(limit)
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.search_customers failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to search customers") from exc
        return [_row_to_customer_account(row, last_status_change_at=None) for row in rows]

    def find_customer_id_by_mobile(self, mobile: str) -> str | None:
        try:
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(users_table.c.id).where(users_table.c.mobile == mobile).limit(1)
                ).fetchone()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.find_customer_id_by_mobile failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up customer") from exc
        return row.id if row else None

    def get_status_history(self, customer_id: str) -> list[UserStatusHistoryEntry]:
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(user_status_history_table)
                    .where(user_status_history_table.c.user_id == customer_id)
                    .order_by(user_status_history_table.c.created_at.desc())
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_status_history failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load status history") from exc

        return [
            UserStatusHistoryEntry(
                id=row.id,
                user_id=row.user_id,
                previous_status=row.previous_status,
                new_status=row.new_status,
                reason=row.reason,
                effective_from=row.effective_from,
                actor_admin_id=row.actor_admin_id,
                created_at=row.created_at,
            )
            for row in rows
        ]

    def get_addresses(self, customer_id: str) -> list[Address]:
        """Every saved address for the customer, default first (then by id,
        for a stable order)."""
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(addresses_table)
                    .where(addresses_table.c.user_id == customer_id)
                    .order_by(addresses_table.c.is_default.desc(), addresses_table.c.id)
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.get_addresses failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load addresses") from exc
        return [_row_to_address(row) for row in rows]

    def update_customer_status(
        self,
        customer_id: str,
        *,
        new_status: str,
        status_reason: str | None,
        status_effective_from: date | None,
        history_effective_from: date | None,
        suspended_until: date | None,
        actor_admin_id: str,
        outbox_event_type: str,
        outbox_payload: dict,
    ) -> CustomerAccount:
        """One transaction (spec section 6/9): UPDATE users + INSERT
        user_status_history + INSERT outbox_events -- same shape as
        register()'s own transactional-outbox write.

        Code-review fix (finding #8a): builds its return value from the
        row it already fetched/wrote instead of a second
        get_customer_by_id round trip afterward. `history_created_at`
        is captured client-side and passed explicitly into the history
        insert (instead of relying on that column's
        server_default=func.now()), so the returned
        last_status_change_at is exactly the value that lands in the
        DB, not a re-derived approximation."""
        history_created_at = datetime.now(UTC)
        try:
            with self._engine.begin() as conn:
                existing = conn.execute(
                    select(users_table).where(users_table.c.id == customer_id)
                ).fetchone()
                if existing is None:
                    raise CustomerNotFoundError(f"No customer {customer_id!r}")

                conn.execute(
                    users_table.update()
                    .where(users_table.c.id == customer_id)
                    .values(
                        status=new_status,
                        status_reason=status_reason,
                        status_effective_from=status_effective_from,
                        suspended_until=suspended_until,
                    )
                )
                conn.execute(
                    user_status_history_table.insert().values(
                        id=str(uuid.uuid4()),
                        user_id=customer_id,
                        previous_status=existing.status,
                        new_status=new_status,
                        reason=status_reason,
                        effective_from=history_effective_from,
                        actor_admin_id=actor_admin_id,
                        created_at=history_created_at,
                    )
                )
                conn.execute(
                    outbox_events_table.insert().values(
                        id=str(uuid.uuid4()),
                        aggregate_id=customer_id,
                        type=outbox_event_type,
                        payload=outbox_payload,
                        published_at=None,
                    )
                )
        except CustomerNotFoundError:
            raise
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.update_customer_status failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to update customer status") from exc

        return CustomerAccount(
            id=existing.id,
            name=existing.name,
            mobile=existing.mobile,
            email=existing.email,
            account_type=existing.account_type,
            status=new_status,
            status_reason=status_reason,
            last_status_change_at=history_created_at,
            cognito_sub=existing.cognito_sub,
            suspended_until=suspended_until,
            cognito_sync_pending=bool(existing.cognito_sync_pending),
        )

    def list_expired_suspensions(self, as_of: date) -> list[CustomerAccount]:
        """Spec §4 FR-7 sweep candidates. `last_status_change_at` is left
        unset here — the sweep only needs `id`/`cognito_sub`, and paying
        for the history join on every run adds nothing it uses."""
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(users_table).where(
                        users_table.c.status == "Suspended",
                        users_table.c.suspended_until <= as_of,
                    )
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.list_expired_suspensions failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to load expired suspensions") from exc

        return [_row_to_customer_account(row, last_status_change_at=None) for row in rows]

    def set_cognito_sync_pending(self, customer_id: str, pending: bool) -> None:
        """Code-review fix -- see UserRepositoryPort's own docstring
        (adapters/interfaces.py) for what this flag tracks. A plain,
        single-statement UPDATE (no history row, no outbox event -- this
        never changes `status` itself, only the Cognito-drift bookkeeping
        flag), retried the same way every other write in this file is."""
        def _attempt() -> None:
            with self._engine.begin() as conn:
                conn.execute(
                    users_table.update()
                    .where(users_table.c.id == customer_id)
                    .values(cognito_sync_pending=pending)
                )

        try:
            call_with_retry(
                _attempt,
                max_retries=2,
                backoff_base_seconds=0.1,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.set_cognito_sync_pending failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError(
                "Failed to update cognito_sync_pending flag"
            ) from exc

    def list_cognito_sync_pending(self) -> list[CustomerAccount]:
        """Code-review fix -- FR-7 sweep drift-reconciliation candidates
        (see UserRepositoryPort's own docstring). Expected to be a rare,
        small result set (a prior Cognito call failure is the exception,
        not the norm), so no pagination -- same posture as
        list_expired_suspensions."""
        try:
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(users_table).where(users_table.c.cognito_sync_pending.is_(True))
                ).fetchall()
        except SQLAlchemyError as exc:
            logger.error(
                "user_repository.list_cognito_sync_pending failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError(
                "Failed to load cognito-sync-pending accounts"
            ) from exc

        return [_row_to_customer_account(row, last_status_change_at=None) for row in rows]


def _row_to_customer_account(row, last_status_change_at) -> CustomerAccount:
    return CustomerAccount(
        id=row.id,
        name=row.name,
        mobile=row.mobile,
        email=row.email,
        account_type=row.account_type,
        status=row.status,
        status_reason=row.status_reason,
        last_status_change_at=last_status_change_at,
        cognito_sub=row.cognito_sub,
        suspended_until=row.suspended_until,
        cognito_sync_pending=bool(row.cognito_sync_pending),
    )


def address_snapshot(address: Address) -> dict:
    """The address as stored in profile history (JSON-safe)."""
    return {
        "lines": list(address.lines),
        "landmark": address.landmark,
        "city": address.city,
        "state": address.state,
        "pincode": address.pincode,
        "lat": address.lat,
        "lng": address.lng,
        "isDefault": address.is_default,
    }


def _load_addresses(conn, user_id: str) -> list[Address]:
    rows = conn.execute(
        select(addresses_table)
        .where(addresses_table.c.user_id == user_id)
        .order_by(addresses_table.c.is_default.desc(), addresses_table.c.id)
    ).fetchall()
    return [_row_to_address(r) for r in rows]


def _load_address(conn, user_id: str, address_id: str) -> Address | None:
    """Scoped to the user: someone else's address id reads as missing."""
    row = conn.execute(
        select(addresses_table).where(
            addresses_table.c.id == address_id, addresses_table.c.user_id == user_id
        )
    ).fetchone()
    return _row_to_address(row) if row is not None else None


def _insert_history(
    conn,
    user_id: str,
    field: ProfileChangeField,
    change_type: ProfileChangeType,
    old_value: dict | None,
    new_value: dict | None,
    address_id: str | None = None,
) -> ProfileChange:
    change = ProfileChange(
        id=str(uuid.uuid4()),
        user_id=user_id,
        field=field.value,
        change_type=change_type.value,
        old_value=old_value,
        new_value=new_value,
        address_id=address_id,
        changed_at=datetime.now(UTC),
    )
    conn.execute(
        user_profile_history_table.insert().values(
            id=change.id,
            user_id=user_id,
            field=change.field,
            change_type=change.change_type,
            address_id=address_id,
            old_value=old_value,
            new_value=new_value,
            changed_at=change.changed_at,
        )
    )
    return change


def _row_to_profile_change(row) -> ProfileChange:
    return ProfileChange(
        id=row.id,
        user_id=row.user_id,
        field=row.field,
        change_type=row.change_type,
        old_value=row.old_value,
        new_value=row.new_value,
        address_id=row.address_id,
        changed_at=row.changed_at,
    )


def _row_to_address(row) -> Address:
    """MA-135 FR-6 — the stored default address row, verbatim (no
    re-geocoding): exactly what the onboarding Google Maps / Places screen
    saved."""
    return Address(
        id=row.id,
        lines=list(row.lines or []),
        city=row.city,
        state=row.state,
        pincode=row.pincode,
        lat=float(row.lat),
        lng=float(row.lng),
        landmark=row.landmark,
        is_default=bool(row.is_default),
        zone_id=row.zone_id,
    )


def _insert_initial_status(conn, user_id: str, initial: InitialStatus) -> None:
    """Admin "add customer" with a Suspended / Deactivated starting status:
    the same users columns, history row and outbox event a later status
    change writes (see update_customer_status), inside register()'s
    transaction."""
    conn.execute(
        users_table.update()
        .where(users_table.c.id == user_id)
        .values(
            status=initial.status,
            status_reason=initial.reason,
            status_effective_from=initial.effective_from,
            suspended_until=initial.suspended_until,
        )
    )
    conn.execute(
        user_status_history_table.insert().values(
            id=str(uuid.uuid4()),
            user_id=user_id,
            previous_status="Active",
            new_status=initial.status,
            reason=initial.reason,
            effective_from=initial.effective_from,
            actor_admin_id=initial.actor_admin_id,
            created_at=datetime.now(UTC),
        )
    )
    conn.execute(
        outbox_events_table.insert().values(
            id=str(uuid.uuid4()),
            aggregate_id=user_id,
            type="user.status.changed",
            payload={
                "userId": user_id,
                "previousStatus": "Active",
                "newStatus": initial.status,
                "reason": initial.reason,
                "effectiveFrom": initial.effective_from.isoformat(),
                "actorAdminId": initial.actor_admin_id,
            },
            published_at=None,
        )
    )
