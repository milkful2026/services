"""Admin user management business rules (spec FR-3/FR-4): CRUD, the
account-creation saga, and role-change/deactivation side effects.

No AWS SDK imports here (services/README.md §3.4) — only the abstract
adapter Protocols from adapters.admin_interfaces. Authorization
(SuperAdmin-only) is enforced here too, not only at the API Gateway
authorizer layer — services/README.md §5b: "never trust a client-
supplied role", and defense in depth against an authorizer
misconfiguration.
"""

import ipaddress
import logging
import re
import uuid

from adapters.admin_interfaces import (
    AdminCognitoPort,
    AdminEventPublisherPort,
    AdminRoleRepositoryPort,
    AdminSessionRegistryPort,
    AdminUserRepositoryPort,
)
from domain.admin_exceptions import (
    AdminNotFoundError,
    AdminValidationError,
    InvalidCidrError,
    InvalidRoleError,
    LastSuperAdminError,
    SelfDeactivationError,
    SelfRoleChangeError,
)
from domain.admin_models import SUPER_ADMIN_ROLE, AdminStatus, AdminUser, AdminUserPage
from domain.admin_roles.role_service import require_super_admin

logger = logging.getLogger(__name__)

_VALID_STATUSES = {s.value for s in AdminStatus}
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate_roles(roles: list[str], role_repo: AdminRoleRepositoryPort) -> list[str]:
    """At least one role, and every one must exist. Returns the roles'
    stored names (so "ops" becomes "Ops"), de-duplicated and alphabetical."""
    if not roles:
        raise InvalidRoleError("Select at least one role")
    canonical: dict[str, str] = {}
    unknown: list[str] = []
    for requested in roles:
        role = role_repo.get_role_by_name(requested.strip())
        if role is None:
            unknown.append(requested)
        else:
            canonical[role.name.lower()] = role.name
    if unknown:
        raise InvalidRoleError(f"Unknown role(s): {', '.join(sorted(unknown))}")
    return sorted(canonical.values())


def validate_status_filter(status: str) -> str:
    if status not in _VALID_STATUSES:
        raise AdminValidationError(f"status must be one of {sorted(_VALID_STATUSES)}")
    return status


def validate_cidr_list(cidrs: list[str]) -> list[str]:
    validated: list[str] = []
    for c in cidrs:
        try:
            ipaddress.ip_network(c, strict=False)
        except ValueError as exc:
            raise InvalidCidrError(f"Invalid CIDR range: {c!r}") from exc
        validated.append(c)
    return validated


def validate_max_concurrent_sessions(value: int) -> int:
    """`0` is a valid, deliberate value ("no sessions allowed") — only
    negative values are rejected."""
    if value < 0:
        raise AdminValidationError("maxConcurrentSessions must be >= 0")
    return value


class AdminUserService:
    def __init__(
        self,
        admin_repo: AdminUserRepositoryPort,
        cognito: AdminCognitoPort,
        session_registry: AdminSessionRegistryPort,
        event_publisher: AdminEventPublisherPort,
        role_repo: AdminRoleRepositoryPort,
    ) -> None:
        self._admin_repo = admin_repo
        self._role_repo = role_repo
        self._cognito = cognito
        self._session_registry = session_registry
        self._event_publisher = event_publisher

    def create_admin(
        self,
        caller_roles: list[str],
        caller_admin_id: str,
        name: str,
        email: str,
        roles: list[str],
        correlation_id: str,
    ) -> AdminUser:
        """FR-3 — Super-Admin-only invite. Saga: Cognito user created
        first, then the Aurora insert (user row + role mappings in one
        transaction). If the Aurora insert fails, the just-created Cognito
        user is deleted so no orphaned Cognito identity is left with no
        matching Aurora record. The `admin.user.created` event is only
        emitted after BOTH writes have succeeded.

        Roles live only in Aurora (`admin_user_role`); they are no longer
        mirrored into Cognito groups, since roles are created at runtime
        and the authorizer reads Aurora on every request anyway."""
        require_super_admin(caller_roles)

        name = name.strip()
        email = email.strip().lower()
        if not (2 <= len(name) <= 100):
            raise AdminValidationError("name must be 2-100 characters")
        if not _EMAIL_PATTERN.match(email):
            raise AdminValidationError("Invalid email format")
        validated_roles = validate_roles(roles, self._role_repo)

        # AdminCreateUser's own UsernameExistsException (mapped by the
        # adapter to AdminEmailExistsError) is the authoritative 409
        # check named by spec FR-3 ("already exists in the Admin pool") —
        # no separate Aurora pre-check needed; the double-click race
        # (spec §9) is resolved by this same uniqueness check, not an
        # idempotency key.
        cognito_sub = self._cognito.admin_create_user(email, name)

        try:
            created = self._admin_repo.create(
                AdminUser(
                    id=str(uuid.uuid4()),
                    cognito_sub=cognito_sub,
                    name=name,
                    email=email,
                    roles=validated_roles,
                    status=AdminStatus.PENDING,
                    ip_allowlist=[],
                    max_concurrent_sessions=None,
                    created_by=caller_admin_id,
                )
            )
        except Exception as original_exc:
            logger.error(
                "admin_user_service.create_admin: Aurora insert failed after Cognito create, "
                "compensating by deleting the Cognito user",
                extra={"correlationId": correlation_id, "email": email},
            )
            self._compensate_create_failure(email, original_exc, correlation_id)

        # Invitation email trigger is this event itself (spec §3: "no new
        # notification channel invented") — a future Notification
        # consumer of admin.user.created sends the TOTP-enrollment +
        # password-set email, mirroring OtpRequested's own precedent.
        self._event_publisher.publish_admin_event(
            "admin.user.created",
            {"adminId": created.id, "email": created.email, "roles": created.roles, "createdBy": caller_admin_id},
            correlation_id,
        )
        return created

    def _compensate_create_failure(self, email: str, original_exc: Exception, correlation_id: str) -> None:
        """Deletes the just-created Cognito user after a downstream
        create_admin step fails. If the compensating delete ITSELF
        raises (e.g. a transient Cognito throttle), that new exception
        must not silently replace `original_exc` in what the caller
        sees — a masked root cause is exactly how an orphaned Cognito
        user (with no matching Aurora row) goes
        unnoticed. Logged critically as its own distinct failure mode
        so ops has a durable signal to reconcile, then re-raises the
        original failure either way."""
        try:
            self._cognito.admin_delete_user(email)
        except Exception as compensation_exc:
            logger.critical(
                "admin_user_service.create_admin: compensation FAILED — Cognito user %s is "
                "orphaned (no matching Aurora row) and needs manual cleanup",
                email,
                extra={"correlationId": correlation_id, "email": email},
                exc_info=compensation_exc,
            )
        raise original_exc from original_exc

    def list_admins(
        self,
        caller_roles: list[str],
        role: str | None,
        status: str | None,
        search: str | None,
        page: int,
        page_size: int,
    ) -> AdminUserPage:
        require_super_admin(caller_roles)
        # `role` filters by role name; an unknown name simply matches no one.
        if status is not None:
            validate_status_filter(status)
        if page < 1:
            raise AdminValidationError("page must be >= 1")
        if not (1 <= page_size <= 100):
            raise AdminValidationError("pageSize must be between 1 and 100")
        return self._admin_repo.list(role=role, status=status, search=search, page=page, page_size=page_size)

    def update_admin(
        self,
        caller_roles: list[str],
        caller_admin_id: str,
        target_id: str,
        roles: list[str] | None,
        ip_allowlist: list[str] | None,
        ip_allowlist_set: bool,
        max_concurrent_sessions: int | None,
        max_concurrent_sessions_set: bool,
        correlation_id: str,
    ) -> AdminUser:
        """FR-4 PATCH. `roles`, when given, replaces the admin's whole role
        list. A role change emits `admin.role.assigned` and invalidates the
        target's sessions (AdminUserGlobalSignOut), so the portal reloads
        their page access at next login. Spec §9's trade-off still holds
        (an issued access token stays valid until expiry), but page access
        is enforced live by the authorizer on every request, so it changes
        immediately regardless."""
        require_super_admin(caller_roles)
        target = self._admin_repo.get_by_id(target_id)
        if target is None:
            raise AdminNotFoundError()
        if roles is not None and target_id == caller_admin_id:
            raise SelfRoleChangeError()

        validated_roles = validate_roles(roles, self._role_repo) if roles is not None else None
        validated_ips = validate_cidr_list(ip_allowlist or []) if ip_allowlist_set else None
        validated_max_sessions = (
            validate_max_concurrent_sessions(max_concurrent_sessions)
            if max_concurrent_sessions_set and max_concurrent_sessions is not None
            else max_concurrent_sessions
        )
        # Captured BEFORE any write: a repository that mutates its returned
        # object in place would otherwise make this comparison see the
        # already-updated value.
        original_roles = sorted(target.roles)
        target_email = target.email
        roles_changing = validated_roles is not None and validated_roles != original_roles

        # Never let the last active SuperAdmin lose the role: nobody would
        # be left who can manage users or roles.
        if (
            roles_changing
            and target.is_super_admin
            and SUPER_ADMIN_ROLE not in validated_roles
            and target.status == AdminStatus.ACTIVE
            and self._admin_repo.count_active_super_admins() <= 1
        ):
            raise LastSuperAdminError()

        updated = self._admin_repo.update_role_and_config(
            target_id,
            roles=validated_roles if roles_changing else None,
            ip_allowlist=validated_ips,
            max_concurrent_sessions=validated_max_sessions,
            max_concurrent_sessions_set=max_concurrent_sessions_set,
        )

        if roles_changing:
            self._cognito.global_sign_out(target_email)
            self._session_registry.invalidate_all(target_id)
            self._event_publisher.publish_admin_event(
                "admin.role.assigned",
                {
                    "adminId": target_id,
                    "email": target_email,
                    "roles": validated_roles,
                    "previousRoles": original_roles,
                    "changedBy": caller_admin_id,
                },
                correlation_id,
            )

        return updated

    def deactivate_admin(
        self, caller_roles: list[str], caller_admin_id: str, target_id: str, correlation_id: str
    ) -> AdminUser:
        require_super_admin(caller_roles)
        if target_id == caller_admin_id:
            raise SelfDeactivationError()

        target = self._admin_repo.get_by_id(target_id)
        if target is None:
            raise AdminNotFoundError()

        # Aurora status is the authoritative "is this account allowed to
        # log in" record (checked by login_password and, since the
        # verify_2fa status re-check fix, by verify_2fa too) — it's
        # written FIRST, not after global_sign_out as this previously
        # did. That prior ordering meant a transient Aurora failure
        # after global_sign_out already succeeded left the *current*
        # session killed while the account still showed Active, so a
        # caller told "deactivation failed" would wrongly believe the
        # account still had access. With status written first, a
        # failure here is a clean no-op: Cognito hasn't been touched.
        self._admin_repo.set_status(target_id, AdminStatus.DEACTIVATED.value)

        # Killing the *current* session is best-effort cleanup once the
        # authoritative status change has already landed — new logins
        # and refreshes are already blocked by the status check above,
        # so a failure here (logged, not raised) must not make this
        # request report "deactivation failed" when the account is in
        # fact already deactivated.
        try:
            self._cognito.global_sign_out(target.email)
        except Exception:
            logger.warning(
                "admin_user_service.deactivate_admin: account deactivated but session "
                "revocation failed — existing refresh token remains valid until natural "
                "expiry; manual Cognito reconciliation may be needed",
                extra={"correlationId": correlation_id, "adminId": target_id, "email": target.email},
            )
        self._session_registry.invalidate_all(target_id)

        self._event_publisher.publish_admin_event(
            "admin.user.deactivated", {"adminId": target_id, "email": target.email}, correlation_id
        )
        return self._admin_repo.get_by_id(target_id)

    def reactivate_admin(self, caller_roles: list[str], target_id: str, correlation_id: str) -> AdminUser:
        """Does not restore any previously-revoked session (spec FR-4) —
        no session_registry/Cognito call here beyond the status flip."""
        require_super_admin(caller_roles)
        target = self._admin_repo.get_by_id(target_id)
        if target is None:
            raise AdminNotFoundError()

        self._admin_repo.set_status(target_id, AdminStatus.ACTIVE.value)

        self._event_publisher.publish_admin_event(
            "admin.user.reactivated", {"adminId": target_id, "email": target.email}, correlation_id
        )
        return self._admin_repo.get_by_id(target_id)
