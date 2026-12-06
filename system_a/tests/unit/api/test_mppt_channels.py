"""
MPPT channels endpoint: reads per-string fields from the top level or from
the Redis cache's "raw" block, and supports a third string (Senergy 3-MPPT).
"""
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException

from system_a.app.api.v1.devices import get_mppt_channels
from system_a.app.domain.entities.device import DeviceType


def _uow(device):
    uow = MagicMock()
    uow.devices.get_by_id = AsyncMock(return_value=device)
    return uow


def _cache(telemetry):
    cache = MagicMock()
    cache.get_telemetry = AsyncMock(return_value=telemetry)
    return cache


async def _call(telemetry):
    device = SimpleNamespace(
        id=uuid4(), site_id=uuid4(), serial_number="SH01GW93WJYX8YR0",
        device_type=DeviceType.INVERTER,
    )
    with patch("system_a.app.api.v1.devices.check_site_access", new=AsyncMock()):
        return await get_mppt_channels(
            device_id=device.id, current_user=MagicMock(),
            uow=_uow(device), cache=_cache(telemetry),
        )


def _pv(i, v, a, w):
    return {f"pv{i}_voltage_v": v, f"pv{i}_current_a": a, f"pv{i}_power_w": w}


@pytest.mark.asyncio
async def test_three_strings_from_raw_block():
    raw = {**_pv(1, 400.0, 5.0, 1900.0), **_pv(2, 390.0, 4.0, 1500.0),
           **_pv(3, 410.0, 3.0, 1200.0), "mppt_number": 3}
    resp = await _call({"serial_number": "X", "power": {}, "raw": raw})
    assert [c.name for c in resp.channels] == ["String 1", "String 2", "String 3"]
    assert resp.channels[2].voltage_v == 410.0
    assert resp.total_power_w == pytest.approx(4600.0)


@pytest.mark.asyncio
async def test_top_level_fields_still_work():
    resp = await _call({**_pv(1, 400.0, 5.0, 1900.0), **_pv(2, 390.0, 4.0, 1500.0)})
    assert len(resp.channels) == 2


@pytest.mark.asyncio
async def test_dead_pv3_hidden_on_two_mppt_unit():
    raw = {**_pv(1, 400.0, 5.0, 1900.0), **_pv(2, 390.0, 4.0, 1500.0),
           **_pv(3, 0.0, 0.0, 0.0), "mppt_number": 2}
    resp = await _call({"raw": raw})
    assert len(resp.channels) == 2


@pytest.mark.asyncio
async def test_live_string_never_hidden_by_misreported_mppt_number():
    raw = {**_pv(1, 400.0, 5.0, 1900.0), **_pv(2, 390.0, 4.0, 1500.0), "mppt_number": 1}
    resp = await _call({"raw": raw})
    assert len(resp.channels) == 2


@pytest.mark.asyncio
async def test_night_three_mppt_unit_keeps_all_strings():
    raw = {**_pv(1, 0.0, 0.0, 0.0), **_pv(2, 0.0, 0.0, 0.0), **_pv(3, 0.0, 0.0, 0.0),
           "mppt_number": 3}
    resp = await _call({"raw": raw})
    assert len(resp.channels) == 3


@pytest.mark.asyncio
async def test_no_string_data_is_404():
    with pytest.raises(HTTPException) as exc:
        await _call({"raw": {"battery_soc_pct": 50}})
    assert exc.value.status_code == 404
