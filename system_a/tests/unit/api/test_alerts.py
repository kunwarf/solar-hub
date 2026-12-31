"""Alerts are stored as the database expects and stay inside their organization."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from system_a.app.api.v1 import alerts as api
from system_a.app.application.services.telemetry_service import TelemetryService
from system_a.app.domain.entities.alert import AlertSeverity
from system_a.app.infrastructure.database.models.alert_model import AlertModel, AlertRuleModel

MIGRATION = Path(__file__).parents[3] / "alembic/versions/20260113_0001_001_initial_schema.py"


@pytest.mark.parametrize("column", [
    AlertModel.__table__.c.status, AlertModel.__table__.c.severity, AlertRuleModel.__table__.c.severity],
    ids=lambda c: f"{c.table.name}.{c.name}")
def test_labels_are_those_of_the_migration(column):
    assert f'("{column.type.name}", {column.type.enums})' in MIGRATION.read_text(encoding="utf-8")


def _uow(org_of_entity):
    uow = AsyncMock()
    uow.organizations.get_by_id.return_value = MagicMock(**{"is_member.return_value": True})
    for repo in (uow.sites, uow.devices):
        repo.get_by_id.return_value = SimpleNamespace(organization_id=org_of_entity)
    return uow


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [
    lambda org, uow: api.list_alerts(org, uuid4(), None, None, None, 1, 50, MagicMock(), uow),
    lambda org, uow: api.list_alerts(org, None, uuid4(), None, None, 1, 50, MagicMock(), uow),
    lambda org, uow: api.get_alert_summary(org, uuid4(), MagicMock(), uow),
    lambda org, uow: api.list_alert_rules(org, uuid4(), None, 50, 0, MagicMock(), uow),
], ids=["alerts of a site", "alerts of a device", "summary", "rules"])
async def test_a_site_or_device_of_another_organization_is_refused(call):
    with pytest.raises(HTTPException) as refused:
        await call(uuid4(), _uow(org_of_entity=uuid4()))
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_overviews_count_open_alerts():
    organization = uuid4()
    site = SimpleNamespace(id=uuid4(), name="Home", organization_id=organization,
                           status=SimpleNamespace(value="active"),
                           configuration=SimpleNamespace(system_capacity_kw=10))
    open_alerts = [SimpleNamespace(site_id=site.id, severity=s) for s in (AlertSeverity.CRITICAL, AlertSeverity.INFO)]
    other_site = SimpleNamespace(site_id=uuid4(), severity=AlertSeverity.CRITICAL)
    alerts = MagicMock(spec=["get_active_alerts"])
    alerts.get_active_alerts = AsyncMock(side_effect=lambda org, s=None: open_alerts + ([] if s else [other_site]))
    sites, devices, telemetry = AsyncMock(), AsyncMock(), AsyncMock()
    sites.get_by_id.return_value, sites.get_by_organization_id.return_value = site, [site]
    devices.get_online_devices.return_value = devices.get_devices_with_errors.return_value = []
    devices.count_by_site_id.return_value = devices.count_by_organization_id.return_value = 1
    telemetry.get_device_snapshots.return_value, telemetry.get_site_current_power.return_value = [], 1.0
    telemetry.get_today_energy.return_value = dict.fromkeys(
        ("energy_generated_kwh", "energy_exported_kwh", "energy_imported_kwh", "peak_power_kw"), 0.0)
    telemetry.aggregate_org_totals.return_value = dict.fromkeys(
        ("current_power_kw", "energy_today_kwh", "energy_month_kwh"), 0.0)
    service = TelemetryService(telemetry_repository=telemetry, site_repository=sites,
                               device_repository=devices, alert_repository=alerts)
    one = await service.get_site_overview(site.id)
    all_sites = await service.get_org_overview(organization, "Family")
    assert (one.active_alerts, one.critical_alerts) == (2, 1)
    assert (all_sites.total_active_alerts, all_sites.total_critical_alerts) == (2, 1)
