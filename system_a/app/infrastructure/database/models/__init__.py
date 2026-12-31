"""
SQLAlchemy ORM models.
"""
from .base import Base, BaseModel, TimestampMixin, UUIDMixin, VersionMixin
from .user_model import UserModel
from .organization_model import OrganizationModel, OrganizationMemberModel
from .site_model import SiteModel
from .device_model import DeviceModel
from .device_settings_model import DeviceSettings
from .alert_model import AlertModel, AlertRuleModel
from .telemetry_model import (
    TelemetryHourlySummaryModel,
    TelemetryDailySummaryModel,
    TelemetryMonthlySummaryModel,
    DeviceTelemetrySnapshotModel,
)
from .billing_model import TariffPlanModel, BillingSimulationModel
from .dashboard_model import DashboardPreferencesModel, CustomPresetModel
from .net_metering_model import (
    BillingConfigModel,
    BillingCycleModel,
    BillingMonthModel,
    BillingDailyModel,
)
from .report_model import ReportModel, ReportScheduleModel, ReportTemplateModel
from .admin_models import (
    ElectricityProviderModel,
    ElectricityTariffModel,
    LoadSheddingScheduleModel,
    AdminAuditLogModel,
)
from .ai_models import (
    GridOutageModel,
    AIInsightsLogModel,
    AIPromptTemplateModel,
    AIPromptTemplateVersionModel,
)
from .mqtt_integration_model import MqttIntegrationModel, MqttIntegrationDeviceModel
from .inverter_goal_model import GoalDayModel, InverterGoalModel
from .site_demand_model import SiteDemandModel

__all__ = [
    'Base',
    'BaseModel',
    'TimestampMixin',
    'UUIDMixin',
    'VersionMixin',
    'UserModel',
    'OrganizationModel',
    'OrganizationMemberModel',
    'SiteModel',
    'DeviceModel',
    'DeviceSettings',
    'AlertModel',
    'AlertRuleModel',
    'TelemetryHourlySummaryModel',
    'TelemetryDailySummaryModel',
    'TelemetryMonthlySummaryModel',
    'DeviceTelemetrySnapshotModel',
    'TariffPlanModel',
    'BillingSimulationModel',
    'DashboardPreferencesModel',
    'CustomPresetModel',
    'BillingConfigModel',
    'BillingCycleModel',
    'BillingMonthModel',
    'BillingDailyModel',
    'ReportModel',
    'ReportScheduleModel',
    'ReportTemplateModel',
    'ElectricityProviderModel',
    'ElectricityTariffModel',
    'LoadSheddingScheduleModel',
    'AdminAuditLogModel',
    'GridOutageModel',
    'AIInsightsLogModel',
    'AIPromptTemplateModel',
    'AIPromptTemplateVersionModel',
    'MqttIntegrationModel',
    'MqttIntegrationDeviceModel',
]
