"""Shared composition root for the admin-role handlers (list/create/
update/delete) — same reasoning as handlers/admin_users/composition.py."""

from sqlalchemy import create_engine

from adapters.admin_role_repository import SqlAlchemyAdminRoleRepository
from adapters.notification_publisher import EventBridgeNotificationPublisher
from config.env import Settings
from domain.admin_roles.role_service import AdminRoleService


def build_admin_role_service(settings: Settings) -> AdminRoleService:
    engine = create_engine(settings.admin_database_url)
    publisher = EventBridgeNotificationPublisher(
        settings.event_bus_name, settings.event_source, settings.aws_region
    )
    return AdminRoleService(SqlAlchemyAdminRoleRepository(engine), publisher)
