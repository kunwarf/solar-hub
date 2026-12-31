"""
Unit of Work interface for managing transactions.

The Unit of Work pattern maintains a list of objects affected by a business
transaction and coordinates the writing out of changes and resolution of
concurrency problems.
"""
from abc import ABC, abstractmethod
from types import TracebackType
from typing import TYPE_CHECKING, Any, Optional, Type

from .repositories import (
    UserRepository,
    OrganizationRepository,
    SiteRepository,
    DeviceRepository,
    AlertRepository,
    AlertRuleRepository,
    DashboardPreferencesRepository,
    CustomPresetRepository,
    MqttIntegrationRepository,
    MqttIntegrationDeviceRepository,
)

if TYPE_CHECKING:
    # These are concrete SQLAlchemy types — importing them at runtime creates
    # a circular dependency (application layer → infrastructure layer →
    # application layer).  Using TYPE_CHECKING keeps the type hints without
    # causing a circular import at runtime.
    from ...infrastructure.database.repositories.ai_repository import (
        SQLAlchemyGridOutageRepository,
        SQLAlchemyAIInsightsLogRepository,
        SQLAlchemyAIPromptTemplateRepository,
    )
    from ...infrastructure.database.repositories.admin_repository import (
        SQLAlchemyProviderBillingScheduleRepository,
    )


class UnitOfWork(ABC):
    """
    Abstract Unit of Work.

    Provides access to repositories and manages database transactions.
    Use as async context manager:

    async with unit_of_work as uow:
        user = await uow.users.get_by_id(user_id)
        user.update_profile(...)
        await uow.users.update(user)
        await uow.commit()
    """

    users: UserRepository
    organizations: OrganizationRepository
    sites: SiteRepository
    devices: DeviceRepository
    alerts: AlertRepository
    alert_rules: AlertRuleRepository
    dashboard_preferences: DashboardPreferencesRepository
    custom_presets: CustomPresetRepository
    # AI Intelligence layer
    grid_outages: "SQLAlchemyGridOutageRepository"
    ai_insights_log: "SQLAlchemyAIInsightsLogRepository"
    ai_prompt_templates: "SQLAlchemyAIPromptTemplateRepository"
    # Provider billing schedules
    provider_billing_schedules: "SQLAlchemyProviderBillingScheduleRepository"
    # Home Assistant MQTT integrations
    mqtt_integrations: MqttIntegrationRepository
    mqtt_integration_devices: MqttIntegrationDeviceRepository
    # Goals of inverters
    inverter_goals: "SQLAlchemyInverterGoalRepository"
    # Highest 30-minute demand of each bill
    site_demands: "SQLAlchemySiteDemandRepository"

    async def __aenter__(self) -> 'UnitOfWork':
        """Enter the context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType]
    ) -> None:
        """
        Exit the context manager.

        Rolls back if an exception occurred, otherwise just closes.
        """
        if exc_type is not None:
            await self.rollback()
        await self.close()

    @abstractmethod
    async def commit(self) -> None:
        """
        Commit the current transaction.

        Also dispatches any pending domain events.
        """
        pass

    @abstractmethod
    async def rollback(self) -> None:
        """Roll back the current transaction."""
        pass

    @abstractmethod
    async def close(self) -> None:
        """Close the unit of work and release resources."""
        pass

    @abstractmethod
    async def collect_domain_events(self) -> list:
        """
        Collect and clear domain events from all tracked entities.

        Returns:
            List of domain events to be dispatched
        """
        pass
