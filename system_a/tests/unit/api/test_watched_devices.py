"""Live pages tell System B which devices to read at the fast rate."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.v1 import dashboard_widgets
from app.infrastructure.cache.telemetry_cache import RedisManager, TelemetryCacheReader


@pytest.mark.asyncio
@pytest.mark.parametrize("background,marked", [(False, 1), (True, 0)])
async def test_power_flow_marks_the_devices_unless_hidden(background, marked):
    cache = MagicMock(
        mark_watched=AsyncMock(), get_telemetry_batch=AsyncMock(return_value={}),
        get_status=AsyncMock(return_value=None), get_last_seen=AsyncMock(return_value=None),
    )
    site = SimpleNamespace(site_name="s", site_id=None, device_serials=["A", "B"], devices=[])
    with patch.object(dashboard_widgets, "telemetry_cache", cache), \
            patch.object(dashboard_widgets, "get_site_with_devices", AsyncMock(return_value=site)):
        try:
            await dashboard_widgets.get_power_flow(
                site_id=None, background=background, current_user=MagicMock(email="x"), uow=MagicMock(),
            )
        except Exception:  # building the full answer needs a real site
            pass
    assert cache.mark_watched.await_count == marked
    cache.get_telemetry_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_redis_failure_does_not_break_the_page():
    with patch.object(RedisManager, "get_client", AsyncMock(side_effect=ConnectionError)):
        await TelemetryCacheReader().mark_watched(["A"])
