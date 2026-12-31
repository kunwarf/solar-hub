"""The four alerts in the app, and the outages they rely on."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from system_a.app.application.services.alert_service import (
    BATTERY, BUILT_IN, FAULT, GRID, OFFLINE, AlertService, built_in_rule_id, is_built_in,
)
from system_a.app.application.services.outage_detection_service import OutageDetectionService
from system_a.app.domain.entities.ai_entities import GridOutage
from system_a.app.domain.entities.alert import AlertStatus
from system_a.app.domain.entities.device import DeviceStatus

START = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)
FINE = {"device_type": "inverter", "battery": {"soc_pct": 60, "voltage_v": 52},
        "status": {"grid_connected": True, "faults": [], "warnings": []}}


class Redis(dict):
    async def ping(self): return True
    async def get(self, key): return dict.get(self, key)
    async def set(self, key, value, nx=False): self.setdefault(key, value)
    async def setex(self, key, ttl, value): self[key] = value
    async def expire(self, key, ttl): pass
    async def exists(self, key): return int(key in self)
    async def delete(self, key): self.pop(key, None)


class Home:
    """One site; `after(minutes)` runs the check at that time and returns the open alerts."""

    def __init__(self):
        self.org = uuid4()
        self.site = SimpleNamespace(id=uuid4(), name="Home", organization_id=self.org, timezone="Asia/Karachi")
        self.inverter = self.device("Inverter 1", "inverter")
        self.devices, self.live = [self.inverter], {"Inverter 1": FINE}
        self.rules, self.alerts, self.outage, self.redis = [], [], None, Redis()

    @staticmethod
    def device(name, kind):
        return SimpleNamespace(id=uuid4(), name=name, serial_number=name, status=DeviceStatus.ONLINE,
                               device_type=SimpleNamespace(value=kind))

    async def after(self, minutes):
        uow = MagicMock()
        uow._session.begin_nested.return_value = AsyncMock(__aexit__=AsyncMock(return_value=False))
        uow.sites.list_in_service = AsyncMock(return_value=[self.site])
        uow.devices.get_by_site_id = AsyncMock(return_value=self.devices)
        uow.alert_rules.get_by_organization_id = AsyncMock(side_effect=lambda *a, **k: list(self.rules))
        uow.alert_rules.add = AsyncMock(side_effect=lambda r: self.rules.append(r) or r)
        uow.alert_rules.update = AsyncMock()
        uow.alerts.add = AsyncMock(side_effect=self.alerts.append)
        uow.alerts.update = AsyncMock()
        uow.alerts.get_active_alerts = AsyncMock(side_effect=lambda *a: self.open)
        uow.alerts.get_by_site_id = AsyncMock(
            side_effect=lambda *a, **k: [x for x in self.alerts if x.status == AlertStatus.RESOLVED])
        uow.grid_outages.get_active_outage = AsyncMock(return_value=self.outage)
        cache = SimpleNamespace(get_telemetry_batch=AsyncMock(
            side_effect=lambda serials: {s: self.live.get(s) for s in serials}))
        await AlertService(uow, cache, self.redis, START + timedelta(minutes=minutes)).check_all_sites()
        return [a.title for a in self.open]

    @property
    def open(self):
        return [a for a in self.alerts if a.status in (AlertStatus.ACTIVE, AlertStatus.ACKNOWLEDGED)]

    def battery(self, level):
        self.live["Inverter 1"] = {**FINE, "battery": {"soc_pct": level, "voltage_v": 50}}

    def rule(self, metric):
        return next(r for r in self.rules if r.condition.metric == metric)


@pytest.fixture
def home():
    return Home()


@pytest.mark.asyncio
async def test_built_in_rules_are_created_once(home):
    assert await home.after(0) == [] and await home.after(2) == []
    assert [r.condition.metric for r in home.rules] == list(BUILT_IN)
    assert all(is_built_in(r) for r in home.rules)
    assert home.rule(GRID).id == built_in_rule_id(home.org, GRID)


@pytest.mark.asyncio
async def test_offline_device(home):
    await home.after(0)
    home.live.clear()
    assert await home.after(2) == [] and await home.after(6) == []
    assert await home.after(8) == ["Inverter 1 is offline"]
    assert await home.after(10) == ["Inverter 1 is offline"] and len(home.alerts) == 1
    assert "since about 14:02" in home.alerts[0].message
    home.live["Inverter 1"] = FINE
    assert await home.after(12) == []
    assert home.alerts[0].resolved_at == START + timedelta(minutes=12)


@pytest.mark.asyncio
async def test_logger_without_its_inverter_is_offline(home):
    await home.after(0)
    home.live["Inverter 1"] = {"device_type": "inverter", "status": {}, "raw": {"voltronic_protocol_id": "PI30"}}
    await home.after(2)
    assert await home.after(8) == ["Inverter 1 is offline"]


@pytest.mark.asyncio
async def test_device_that_never_sent_anything_is_not_offline(home):
    home.live.clear()
    assert [await home.after(m) for m in (0, 20, 40)] == [[], [], []]


@pytest.mark.asyncio
async def test_two_devices_get_their_own_alert(home):
    home.devices.append(home.device("Battery 1", "battery"))
    home.live["Battery 1"] = {"device_type": "battery", "battery": {"soc_pct": 50}}
    await home.after(0)
    home.live.clear()
    await home.after(2)
    assert sorted(await home.after(8)) == ["Battery 1 is offline", "Inverter 1 is offline"]


@pytest.mark.asyncio
async def test_redis_down_raises_no_alert(home):
    await home.after(0)
    home.redis.ping = AsyncMock(side_effect=ConnectionError)
    home.live.clear()
    assert [await home.after(m) for m in (2, 10, 20)] == [[], [], []]


@pytest.mark.asyncio
async def test_inverter_fault(home):
    home.live["Inverter 1"] = {**FINE, "status": {"faults": ["Fan locked"]}}
    assert await home.after(0) == []
    assert await home.after(2) == ["Inverter 1 reports a fault"]
    assert home.alerts[0].severity.value == "critical" and "Fan locked" in home.alerts[0].message
    home.live["Inverter 1"] = {**FINE, "status": {}}       # an incomplete reading does not close it
    assert await home.after(4) == ["Inverter 1 reports a fault"]
    home.live["Inverter 1"] = FINE
    assert await home.after(6) == []


@pytest.mark.asyncio
async def test_low_battery_closes_five_points_higher(home):
    home.battery(19)
    assert await home.after(0) == [] and await home.after(6) == ["Battery is low"]
    home.battery(24)
    assert await home.after(8) == ["Battery is low"]
    home.battery(25)
    assert await home.after(10) == []
    home.battery(19)                                        # again within the pause of 15 minutes
    assert await home.after(12) == [] and await home.after(20) == []
    assert await home.after(26) == ["Battery is low"]


@pytest.mark.asyncio
async def test_a_single_low_reading_is_ignored(home):
    home.battery(5)
    await home.after(0)
    home.battery(60)
    await home.after(2)
    home.battery(5)
    assert await home.after(6) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("battery", [{"soc_pct": 0, "voltage_v": 0}, {}])
async def test_no_battery_is_not_a_low_battery(home, battery):
    home.live["Inverter 1"] = {**FINE, "battery": battery}
    assert await home.after(0) == [] and await home.after(20) == []


@pytest.mark.asyncio
async def test_the_battery_speaks_for_itself(home):
    home.devices.append(home.device("Battery 1", "battery"))
    home.live["Battery 1"] = {"device_type": "battery", "battery": {"soc_pct": 50}}
    home.battery(10)
    assert await home.after(0) == [] and await home.after(20) == []


@pytest.mark.asyncio
async def test_grid_power_off(home):
    home.outage = SimpleNamespace(started_at=START)
    assert await home.after(0) == [] and await home.after(2) == ["Grid power is off"]
    assert home.alerts[0].device_id is None and "since 14:00" in home.alerts[0].message
    home.outage = None
    assert await home.after(4) == []


@pytest.mark.asyncio
async def test_switching_a_rule_off_closes_its_alert(home):
    home.battery(10)
    await home.after(0)
    await home.after(6)
    home.rule(BATTERY).deactivate()
    assert await home.after(8) == [] and await home.after(60) == []
    assert len(home.rules) == 4


@pytest.mark.asyncio
async def test_alert_of_a_removed_device_is_closed(home):
    home.live["Inverter 1"] = {**FINE, "status": {"faults": ["Fan locked"]}}
    await home.after(0)
    assert await home.after(2)
    home.devices.clear()
    assert await home.after(4) == []


def _detection(*telemetry, outage=None):
    live = {str(i): t for i, t in enumerate(telemetry)}
    service = OutageDetectionService(SimpleNamespace(get_telemetry=AsyncMock(side_effect=live.get)), None)
    for name, result in (("_active_outage", outage), ("_open_outage", "id"), ("_update_outage_end", None),
                         ("_delete_outage", None)):
        setattr(service, name, AsyncMock(return_value=result))
    return service, list(live)


def _inverter(connected=None, **power):
    return {"device_type": "inverter", "power": power,
            "status": {} if connected is None else {"grid_connected": connected}}


@pytest.mark.asyncio
@pytest.mark.parametrize("telemetry, opened", [
    ([_inverter(False)], True),
    ([_inverter(True, grid_w=0)], False),                                         # lives on its battery
    ([{"device_type": "battery", "status": {"grid_connected": False}}], False),
    ([_inverter(False), _inverter(True)], False),
    ([_inverter()], False),
    ([None], False),
])
async def test_an_outage_is_recorded(telemetry, opened):
    service, serials = _detection(*telemetry)
    await service._check_site(uuid4(), serials)
    assert service._open_outage.await_count == opened


@pytest.mark.asyncio
@pytest.mark.parametrize("telemetry, minutes, ended, deleted", [
    (_inverter(True), 40, 1, 0),
    (_inverter(True), 1, 0, 1),         # a flicker
    (_inverter(False), 40, 0, 0),
    (None, 40, 0, 0),                   # the data logger has no power either
])
async def test_an_outage_ends(telemetry, minutes, ended, deleted):
    outage = GridOutage(site_id=uuid4(), started_at=datetime.now(timezone.utc) - timedelta(minutes=minutes),
                        day_of_week=0, week_of_year=0, month_pkt=1, started_hour_pkt=0)
    service, serials = _detection(telemetry, outage=outage)
    await service._check_site(outage.site_id, serials)
    assert (service._update_outage_end.await_count, service._delete_outage.await_count) == (ended, deleted)
    assert outage.duration_minutes == (minutes if ended or deleted else None)
