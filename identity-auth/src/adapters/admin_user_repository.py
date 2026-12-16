"""SQLAlchemy Core repository for `admin_user` (MA-129 §7), against this
service's own, NEW Aurora database — never `user` service's database
(database-per-service, services/README.md §1).

Same portable-types approach as services/user's user_repository.py: the
same table definition runs against Postgres (production) and an
in-memory SQLite engine (tests), a documented fidelity gap. `ip_allowlist`
is `JSONB` in the production-authoritative migration as of
migrations/0002_fix_admin_ip_allowlist_type.sql, matching the `JSON`
column here — exactly like that module's own `lines` column (`JSONB`
in its migration, `JSON` here). migrations/0001_admin_user.sql
originally declared it `TEXT[]` — a real bug (a genuine Postgres type
mismatch that broke every insert; SQLite's untyped columns never
caught it) — but 0001 was already merged by the time this was found,
so the fix is a new migration (0002), not an edit to 0001, per
services/README.md §3.6's migration-immutability rule.

Per services/README.md §3.7: the only place allowed to import SQLAlchemy
for this concern.

`from __future__ import annotations` is required, not stylistic: this
class defines a method literally named `list`, which shadows the
builtin `list` for every subsequent method's annotations in this same
class body once bound (e.g. `update_role_and_config`'s
`ip_allowlist: list[str] | None`) — eager annotation evaluation
(the default on Python <3.14, including this project's CI on 3.11)
then crashes at class-definition time. See admin_interfaces.py's
matching note; `AdminUserRepositoryPort` has the identical `list`
method name and needed the same fix.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    delete,
    exists,
    func,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from adapters.retry import call_with_retry
from domain.admin_exceptions import AdminEmailExistsError, AdminRoleNotFoundError, LastSuperAdminError
from domain.admin_models import SUPER_ADMIN_ROLE, AdminStatus, AdminUser, AdminUserPage
from domain.exceptions import ExternalServiceUnavailableError

logger = logging.getLogger(__name__)

_MAX_RETRIES = 2
_BACKOFF_BASE_SECONDS = 0.1

metadata = MetaData()

admin_user_table = Table(
    "admin_user",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("cognito_sub", String(128), nullable=False, unique=True),
    Column("name", String(100), nullable=False),
    Column("email", String(255), nullable=False, unique=True),
    Column("status", String(16), nullable=False),
    Column("ip_allowlist", JSON, nullable=True),
    Column("max_concurrent_sessions", Integer, nullable=True),
    Column("last_login_at", DateTime(timezone=True), nullable=True),
    Column("created_by", String(36), ForeignKey("admin_user.id"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("status IN ('Pending', 'Active', 'Deactivated')", name="ck_admin_user_status"),
)

# Role-based page access (migrations/0003_admin_role_page_access.sql).
# Defined here, next to admin_user, because the user queries below join
# through them; admin_role_repository.py imports them from here.
admin_role_table = Table(
    "admin_role",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("name", String(50), nullable=False),
    Column("description", String(255), nullable=True),
    Column("is_system", Boolean, nullable=False, default=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
Index("uq_admin_role_name_lower", func.lower(admin_role_table.c.name), unique=True)

admin_user_role_table = Table(
    "admin_user_role",
    metadata,
    Column("admin_user_id", String(36), ForeignKey("admin_user.id", ondelete="CASCADE"), primary_key=True),
    Column("role_id", String(36), ForeignKey("admin_role.id", ondelete="RESTRICT"), primary_key=True),
)

admin_role_page_table = Table(
    "admin_role_page",
    metadata,
    Column("role_id", String(36), ForeignKey("admin_role.id", ondelete="CASCADE"), primary_key=True),
    Column("page_key", String(64), primary_key=True),
)

# Mirrors the seed rows in migrations 0003 and 0004 so the SQLite test
# schema starts from the same five roles production does.
DEFAULT_ROLES: tuple[tuple[str, str, str | None, bool, tuple[str, ...]], ...] = (
    ("role-superadmin", SUPER_ADMIN_ROLE, "Full access, including user and role management", True, ()),
    ("role-ops", "Ops", "Day-to-day operations", False, (
        "customer_accounts", "inventory", "catalog", "orders", "transactions",
    )),
    ("role-finance", "Finance", None, False, ()),
    ("role-support", "Support", None, False, ()),
    ("role-marketing", "Marketing", None, False, ()),
)


def create_schema(engine: Engine) -> None:
    """Test-only convenience — production schema ownership is the raw SQL
    migration files, not this. Seeds the same default roles migration 0003
    does."""
    metadata.create_all(engine)
    with engine.begin() as conn:
        for role_id, name, description, is_system, pages in DEFAULT_ROLES:
            conn.execute(
                insert(admin_role_table).values(
                    id=role_id, name=name, description=description, is_system=is_system
                )
            )
            for page_key in pages:
                conn.execute(insert(admin_role_page_table).values(role_id=role_id, page_key=page_key))


def _load_role_names(conn, admin_ids: list[str]) -> dict[str, list[str]]:
    """admin id -> that admin's role names, alphabetical. One query for
    any number of admins, so list() doesn't go N+1."""
    if not admin_ids:
        return {}
    rows = conn.execute(
        select(admin_user_role_table.c.admin_user_id, admin_role_table.c.name)
        .join(admin_role_table, admin_role_table.c.id == admin_user_role_table.c.role_id)
        .where(admin_user_role_table.c.admin_user_id.in_(admin_ids))
        .order_by(admin_role_table.c.name)
    ).fetchall()
    by_admin: dict[str, list[str]] = {admin_id: [] for admin_id in admin_ids}
    for admin_id, role_name in rows:
        by_admin[admin_id].append(role_name)
    return by_admin


def _replace_user_roles(conn, admin_id: str, role_names: list[str]) -> None:
    """Sets an admin's roles to exactly `role_names` (case-insensitive
    match). Raises AdminRoleNotFoundError if any name doesn't exist, so a
    role deleted between validation and write can't silently vanish."""
    wanted = {n.lower() for n in role_names}
    role_rows = conn.execute(
        select(admin_role_table.c.id, admin_role_table.c.name).where(
            func.lower(admin_role_table.c.name).in_(wanted)
        )
    ).fetchall()
    if len(role_rows) != len(wanted):
        found = {r.name.lower() for r in role_rows}
        missing = sorted(wanted - found)
        raise AdminRoleNotFoundError(f"Unknown role(s): {', '.join(missing)}")
    conn.execute(delete(admin_user_role_table).where(admin_user_role_table.c.admin_user_id == admin_id))
    for role_row in role_rows:
        conn.execute(insert(admin_user_role_table).values(admin_user_id=admin_id, role_id=role_row.id))


def _lock_super_admin_role(conn) -> int:
    """Serializes every change that could remove an active SuperAdmin: each
    one locks the SuperAdmin role row first (SELECT ... FOR UPDATE; a no-op
    on SQLite, which serializes writes anyway). Without it, two concurrent
    demotions could each see the other still counted and both commit,
    leaving no SuperAdmin. Returns the active SuperAdmin count before the
    change."""
    conn.execute(
        select(admin_role_table.c.id).where(admin_role_table.c.name == SUPER_ADMIN_ROLE).with_for_update()
    )
    return _count_active_super_admins(conn)


def _assert_active_super_admin_remains(conn, before: int) -> None:
    """Run after the change, inside the same transaction, while the lock is
    held: raising rolls the whole change back. Only refuses a change that
    takes the count from at least one to zero."""
    if before > 0 and _count_active_super_admins(conn) == 0:
        raise LastSuperAdminError()


def _count_active_super_admins(conn) -> int:
    return conn.execute(
        select(func.count())
        .select_from(admin_user_table)
        .join(admin_user_role_table, admin_user_role_table.c.admin_user_id == admin_user_table.c.id)
        .join(admin_role_table, admin_role_table.c.id == admin_user_role_table.c.role_id)
        .where(
            admin_role_table.c.name == SUPER_ADMIN_ROLE,
            admin_user_table.c.status == AdminStatus.ACTIVE.value,
        )
    ).scalar_one()


def _row_to_admin(row, role_names: list[str]) -> AdminUser:
    return AdminUser(
        id=row.id,
        cognito_sub=row.cognito_sub,
        name=row.name,
        email=row.email,
        roles=list(role_names),
        status=AdminStatus(row.status),
        ip_allowlist=list(row.ip_allowlist) if row.ip_allowlist else [],
        max_concurrent_sessions=row.max_concurrent_sessions,
        last_login_at=row.last_login_at,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlAlchemyAdminUserRepository:
    def __init__(self, engine: Engine, correlation_id: str = "") -> None:
        self._engine = engine
        self._correlation_id = correlation_id

    def set_correlation_id(self, correlation_id: str) -> None:
        self._correlation_id = correlation_id

    def get_by_email(self, email: str) -> AdminUser | None:
        def _attempt():
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(admin_user_table).where(func.lower(admin_user_table.c.email) == email.lower())
                ).fetchone()
                if row is None:
                    return None
                return _row_to_admin(row, _load_role_names(conn, [row.id])[row.id])

        try:
            admin = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.get_by_email failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up admin user") from exc
        return admin

    def get_by_id(self, admin_id: str) -> AdminUser | None:
        def _attempt():
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(admin_user_table).where(admin_user_table.c.id == admin_id)
                ).fetchone()
                if row is None:
                    return None
                return _row_to_admin(row, _load_role_names(conn, [row.id])[row.id])

        try:
            admin = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.get_by_id failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up admin user") from exc
        return admin

    def get_by_cognito_sub(self, cognito_sub: str) -> AdminUser | None:
        def _attempt():
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(admin_user_table).where(admin_user_table.c.cognito_sub == cognito_sub)
                ).fetchone()
                if row is None:
                    return None
                return _row_to_admin(row, _load_role_names(conn, [row.id])[row.id])

        try:
            admin = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.get_by_cognito_sub failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up admin user") from exc
        return admin

    def create(self, admin: AdminUser) -> AdminUser:
        admin_id = admin.id or str(uuid.uuid4())
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    admin_user_table.insert().values(
                        id=admin_id,
                        cognito_sub=admin.cognito_sub,
                        name=admin.name,
                        email=admin.email.lower(),
                        status=admin.status.value if isinstance(admin.status, AdminStatus) else admin.status,
                        ip_allowlist=admin.ip_allowlist or None,
                        max_concurrent_sessions=admin.max_concurrent_sessions,
                        created_by=admin.created_by,
                    )
                )
                # Same transaction as the user row: an admin never exists
                # without the roles they were created with.
                _replace_user_roles(conn, admin_id, admin.roles)
        except IntegrityError as exc:
            # Unique constraint on email (or cognito_sub) — the caller
            # (AdminUserService) is expected to have already checked
            # get_by_email as a pre-check for the 409 path; this is the
            # fail-closed guard against the double-click race spec §9
            # calls out explicitly.
            raise AdminEmailExistsError() from exc
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.create failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to persist admin user") from exc

        created = self.get_by_id(admin_id)
        assert created is not None
        return created

    def list(
        self,
        role: str | None,
        status: str | None,
        search: str | None,
        page: int,
        page_size: int,
    ) -> AdminUserPage:
        conditions = []
        if role:
            conditions.append(
                exists(
                    select(admin_user_role_table.c.admin_user_id)
                    .join(admin_role_table, admin_role_table.c.id == admin_user_role_table.c.role_id)
                    .where(
                        admin_user_role_table.c.admin_user_id == admin_user_table.c.id,
                        func.lower(admin_role_table.c.name) == role.lower(),
                    )
                )
            )
        if status:
            conditions.append(admin_user_table.c.status == status)
        if search:
            like = f"%{search.lower()}%"
            conditions.append(
                or_(
                    func.lower(admin_user_table.c.name).like(like),
                    func.lower(admin_user_table.c.email).like(like),
                )
            )
        where_clause = and_(*conditions) if conditions else None

        def _attempt():
            with self._engine.connect() as conn:
                count_stmt = select(func.count()).select_from(admin_user_table)
                if where_clause is not None:
                    count_stmt = count_stmt.where(where_clause)
                total = conn.execute(count_stmt).scalar_one()

                stmt = select(admin_user_table)
                if where_clause is not None:
                    stmt = stmt.where(where_clause)
                stmt = (
                    stmt.order_by(admin_user_table.c.created_at.desc())
                    .limit(page_size)
                    .offset((page - 1) * page_size)
                )
                rows = conn.execute(stmt).fetchall()
                roles_by_admin = _load_role_names(conn, [r.id for r in rows])
                return total, [_row_to_admin(r, roles_by_admin[r.id]) for r in rows]

        try:
            total, items = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.list failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to list admin users") from exc

        return AdminUserPage(
            items=items, total=int(total), page=page, page_size=page_size
        )

    def update_role_and_config(
        self,
        admin_id: str,
        roles: list[str] | None,
        ip_allowlist: list[str] | None,
        max_concurrent_sessions: int | None,
        max_concurrent_sessions_set: bool,
    ) -> AdminUser:
        """`roles=None` leaves roles untouched; a list replaces them."""
        values: dict = {"updated_at": datetime.now(UTC)}
        if ip_allowlist is not None:
            values["ip_allowlist"] = ip_allowlist or None
        if max_concurrent_sessions_set:
            values["max_concurrent_sessions"] = max_concurrent_sessions

        def _attempt():
            with self._engine.begin() as conn:
                conn.execute(
                    update(admin_user_table).where(admin_user_table.c.id == admin_id).values(**values)
                )
                if roles is not None:
                    before = _lock_super_admin_role(conn)
                    _replace_user_roles(conn, admin_id, roles)
                    _assert_active_super_admin_remains(conn, before)

        try:
            call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.update_role_and_config failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to update admin user") from exc

        updated = self.get_by_id(admin_id)
        assert updated is not None
        return updated

    def set_status(self, admin_id: str, status: str) -> None:
        """Refuses (LastSuperAdminError) a status change that would leave no
        active SuperAdmin, checked in the same locked transaction."""

        def _attempt():
            with self._engine.begin() as conn:
                leaving_active = status != AdminStatus.ACTIVE.value
                before = _lock_super_admin_role(conn) if leaving_active else 0
                conn.execute(
                    update(admin_user_table)
                    .where(admin_user_table.c.id == admin_id)
                    .values(status=status, updated_at=datetime.now(UTC))
                )
                if leaving_active:
                    _assert_active_super_admin_remains(conn, before)

        try:
            call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.set_status failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to update admin user status") from exc

    def set_last_login_now(self, admin_id: str) -> None:
        def _attempt():
            with self._engine.begin() as conn:
                conn.execute(
                    update(admin_user_table)
                    .where(admin_user_table.c.id == admin_id)
                    .values(last_login_at=datetime.now(UTC), updated_at=datetime.now(UTC))
                )

        try:
            call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.set_last_login_now failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to update last login") from exc

    def get_names_by_ids(self, admin_ids: list[str]) -> dict[str, str]:
        """id -> display name for the ids that exist (unknown ids are left
        out). Names only: callers show "who did this" without seeing emails,
        roles or statuses."""
        if not admin_ids:
            return {}

        def _attempt():
            with self._engine.connect() as conn:
                return conn.execute(
                    select(admin_user_table.c.id, admin_user_table.c.name).where(
                        admin_user_table.c.id.in_(admin_ids)
                    )
                ).fetchall()

        try:
            rows = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.get_names_by_ids failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up admin names") from exc
        return {row.id: row.name for row in rows}

    def list_active_names(self, limit: int) -> list[tuple[str, str]]:
        """MA-165 FR-5: (id, name) of every Active admin, sorted by name,
        at most `limit` rows. Names only, like get_names_by_ids."""

        def _attempt():
            with self._engine.connect() as conn:
                return conn.execute(
                    select(admin_user_table.c.id, admin_user_table.c.name)
                    .where(admin_user_table.c.status == AdminStatus.ACTIVE.value)
                    .order_by(admin_user_table.c.name, admin_user_table.c.id)
                    .limit(limit)
                ).fetchall()

        try:
            rows = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.list_active_names failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to list admin names") from exc
        return [(row.id, row.name) for row in rows]

    def get_directory_entries(self, admin_ids: list[str]) -> list[tuple[str, str, str]]:
        """MA-165 FR-4: (id, name, status) for the ids that exist — for the
        Order Service's internal check that a "sold by" admin is Active."""
        if not admin_ids:
            return []

        def _attempt():
            with self._engine.connect() as conn:
                return conn.execute(
                    select(
                        admin_user_table.c.id, admin_user_table.c.name, admin_user_table.c.status
                    ).where(admin_user_table.c.id.in_(admin_ids))
                ).fetchall()

        try:
            rows = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.get_directory_entries failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to look up admins") from exc
        return [(row.id, row.name, row.status) for row in rows]

    def count_active_super_admins(self) -> int:
        def _attempt():
            with self._engine.connect() as conn:
                return conn.execute(
                    select(func.count())
                    .select_from(admin_user_table)
                    .join(admin_user_role_table, admin_user_role_table.c.admin_user_id == admin_user_table.c.id)
                    .join(admin_role_table, admin_role_table.c.id == admin_user_role_table.c.role_id)
                    .where(
                        admin_role_table.c.name == SUPER_ADMIN_ROLE,
                        admin_user_table.c.status == AdminStatus.ACTIVE.value,
                    )
                ).scalar_one()

        try:
            total = call_with_retry(
                _attempt,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                "admin_user_repository.count_active_super_admins failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to count active Super Admins") from exc
        return int(total)
