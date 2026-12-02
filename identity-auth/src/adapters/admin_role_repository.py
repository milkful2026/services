"""SQLAlchemy Core repository for admin roles and their page access
(migrations/0003_admin_role_page_access.sql).

The tables themselves are defined in admin_user_repository.py, next to
`admin_user`, because the admin-user queries join through them too.
Same portable-types approach and retry/error-wrapping conventions as that
module (services/README.md §3.7).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypeVar

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from adapters.admin_user_repository import (
    admin_role_page_table,
    admin_role_table,
    admin_user_role_table,
)
from adapters.retry import call_with_retry
from domain.admin_exceptions import AdminRoleInUseError, AdminRoleNameExistsError, AdminRoleNotFoundError
from domain.admin_models import ALL_PAGES, AdminRoleDefinition
from domain.exceptions import ExternalServiceUnavailableError

logger = logging.getLogger(__name__)

_MAX_RETRIES = 2
_BACKOFF_BASE_SECONDS = 0.1

T = TypeVar("T")


def _load_definitions(conn, role_rows) -> list[AdminRoleDefinition]:
    """Attaches pages and user counts to role rows in two queries total,
    whatever the number of roles."""
    role_ids = [r.id for r in role_rows]
    if not role_ids:
        return []
    pages: dict[str, list[str]] = {role_id: [] for role_id in role_ids}
    for role_id, page_key in conn.execute(
        select(admin_role_page_table.c.role_id, admin_role_page_table.c.page_key)
        .where(admin_role_page_table.c.role_id.in_(role_ids))
        .order_by(admin_role_page_table.c.page_key)
    ).fetchall():
        pages[role_id].append(page_key)
    # Display (catalog) order; any key the catalog no longer knows goes last.
    catalog_order = {key: i for i, key in enumerate(ALL_PAGES)}
    for role_pages in pages.values():
        role_pages.sort(key=lambda k: (catalog_order.get(k, len(catalog_order)), k))
    counts = dict(
        conn.execute(
            select(admin_user_role_table.c.role_id, func.count())
            .where(admin_user_role_table.c.role_id.in_(role_ids))
            .group_by(admin_user_role_table.c.role_id)
        ).fetchall()
    )
    return [
        AdminRoleDefinition(
            id=r.id,
            name=r.name,
            description=r.description,
            is_system=bool(r.is_system),
            pages=pages[r.id],
            user_count=int(counts.get(r.id, 0)),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in role_rows
    ]


class SqlAlchemyAdminRoleRepository:
    def __init__(self, engine: Engine, correlation_id: str = "") -> None:
        self._engine = engine
        self._correlation_id = correlation_id

    def set_correlation_id(self, correlation_id: str) -> None:
        self._correlation_id = correlation_id

    def _read(self, op_name: str, fn: Callable[[], T]) -> T:
        try:
            return call_with_retry(
                fn,
                max_retries=_MAX_RETRIES,
                backoff_base_seconds=_BACKOFF_BASE_SECONDS,
                retryable_exceptions=(SQLAlchemyError,),
            )
        except SQLAlchemyError as exc:
            logger.error(
                f"admin_role_repository.{op_name} failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to read admin roles") from exc

    def _write(
        self, op_name: str, fn: Callable[[], T], on_integrity_error: type[Exception] = AdminRoleNameExistsError
    ) -> T:
        """Writes are not retried: a write that may already have committed
        must not be replayed. A constraint clash surfaces as a 409 (a
        duplicate name by default; a still-referenced role on delete)."""
        try:
            return fn()
        except IntegrityError as exc:
            raise on_integrity_error() from exc
        except SQLAlchemyError as exc:
            logger.error(
                f"admin_role_repository.{op_name} failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            raise ExternalServiceUnavailableError("Failed to update admin roles") from exc

    def list_roles(self) -> list[AdminRoleDefinition]:
        """System role first, then alphabetical."""

        def _attempt():
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(admin_role_table).order_by(
                        admin_role_table.c.is_system.desc(), func.lower(admin_role_table.c.name)
                    )
                ).fetchall()
                return _load_definitions(conn, rows)

        return self._read("list_roles", _attempt)

    def get_role(self, role_id: str) -> AdminRoleDefinition | None:
        def _attempt():
            with self._engine.connect() as conn:
                rows = conn.execute(select(admin_role_table).where(admin_role_table.c.id == role_id)).fetchall()
                found = _load_definitions(conn, rows)
                return found[0] if found else None

        return self._read("get_role", _attempt)

    def get_role_by_name(self, name: str) -> AdminRoleDefinition | None:
        def _attempt():
            with self._engine.connect() as conn:
                rows = conn.execute(
                    select(admin_role_table).where(func.lower(admin_role_table.c.name) == name.lower())
                ).fetchall()
                found = _load_definitions(conn, rows)
                return found[0] if found else None

        return self._read("get_role_by_name", _attempt)

    def pages_for_roles(self, role_names: list[str]) -> set[str]:
        """Union of the pages granted by any of `role_names`."""
        if not role_names:
            return set()
        lowered = [n.lower() for n in role_names]

        def _attempt():
            with self._engine.connect() as conn:
                return {
                    page_key
                    for (page_key,) in conn.execute(
                        select(admin_role_page_table.c.page_key)
                        .join(admin_role_table, admin_role_table.c.id == admin_role_page_table.c.role_id)
                        .where(func.lower(admin_role_table.c.name).in_(lowered))
                        .distinct()
                    ).fetchall()
                }

        return self._read("pages_for_roles", _attempt)

    def create_role(self, name: str, description: str | None, pages: list[str]) -> AdminRoleDefinition:
        role_id = str(uuid.uuid4())

        def _attempt():
            with self._engine.begin() as conn:
                conn.execute(
                    insert(admin_role_table).values(
                        id=role_id, name=name, description=description, is_system=False
                    )
                )
                for page_key in pages:
                    conn.execute(insert(admin_role_page_table).values(role_id=role_id, page_key=page_key))

        self._write("create_role", _attempt)
        created = self.get_role(role_id)
        if created is None:  # deleted by someone else in the meantime
            raise AdminRoleNotFoundError()
        return created

    def update_role(
        self,
        role_id: str,
        name: str | None,
        description: str | None,
        description_set: bool,
        pages: list[str] | None,
    ) -> AdminRoleDefinition:
        """`None` (or `description_set=False`) leaves a field unchanged;
        `pages` replaces the role's whole page list."""
        values: dict = {"updated_at": datetime.now(UTC)}
        if name is not None:
            values["name"] = name
        if description_set:
            values["description"] = description

        def _attempt():
            with self._engine.begin() as conn:
                result = conn.execute(
                    update(admin_role_table).where(admin_role_table.c.id == role_id).values(**values)
                )
                if result.rowcount == 0:
                    # Deleted after the service looked it up: a clean 404,
                    # and nothing else in this transaction is written.
                    raise AdminRoleNotFoundError()
                if pages is not None:
                    conn.execute(delete(admin_role_page_table).where(admin_role_page_table.c.role_id == role_id))
                    for page_key in pages:
                        conn.execute(
                            insert(admin_role_page_table).values(role_id=role_id, page_key=page_key)
                        )

        self._write("update_role", _attempt)
        updated = self.get_role(role_id)
        if updated is None:  # deleted right after this update committed
            raise AdminRoleNotFoundError()
        return updated

    def delete_role(self, role_id: str) -> None:
        """Refuses (409) while any user still holds the role. The service
        checks user_count first for a clean message; the count re-check
        inside the transaction closes the race with a concurrent assign."""

        def _attempt():
            with self._engine.begin() as conn:
                in_use = conn.execute(
                    select(func.count())
                    .select_from(admin_user_role_table)
                    .where(admin_user_role_table.c.role_id == role_id)
                ).scalar_one()
                if in_use:
                    raise AdminRoleInUseError()
                conn.execute(delete(admin_role_page_table).where(admin_role_page_table.c.role_id == role_id))
                conn.execute(delete(admin_role_table).where(admin_role_table.c.id == role_id))

        self._write("delete_role", _attempt, on_integrity_error=AdminRoleInUseError)
