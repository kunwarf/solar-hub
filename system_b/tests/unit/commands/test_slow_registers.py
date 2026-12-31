"""Settings and nameplate values are read every 5 minutes, but always reported."""
import re

import pytest

from .fakes import Rig

FAMILIES = ["powdrive", "senergy"]


def reads(rig):
    return rig.sim._stats["read_requests"]


@pytest.mark.parametrize("family", FAMILIES)
async def test_fewer_requests_same_values(family):
    rig = Rig(family)
    first = await rig.adapter.poll()
    full = reads(rig)
    second = await rig.adapter.poll()
    assert set(second) == set(first)
    assert reads(rig) - full <= full / 2

    for chunk in rig.adapter._read_plan:        # 5 minutes later
        if chunk.get("last_values") is not None:
            chunk["last_read"] -= 301
    before = reads(rig)
    await rig.adapter.poll()
    assert reads(rig) - before == full


@pytest.mark.parametrize("family", FAMILIES)
async def test_only_slow_values_are_remembered(family):
    """A remembered daily counter would land in the new day after midnight."""
    rig = Rig(family)
    await rig.adapter.poll()
    slow = {
        name for chunk in rig.adapter._read_plan
        if chunk.get("last_values") for name in chunk["last_values"]
    }
    assert slow
    live = re.compile(r"today|daily|^day_|_soc_pct$|^battery_soc$|fault|warning|error_code|temp|_watt_|^(grid|load|pv\d|battery)_power")
    assert not [name for name in slow if live.search(name) and name != "solar_arc_fault_mode"]


async def test_a_saved_setting_is_read_again_at_once():
    rig = Rig("powdrive")
    assert (await rig.adapter.poll())["battery_max_charge_current_a"] != 42
    await rig.run("update_settings", {"settings": {"battery_max_charge_current_a": 42}})
    assert (await rig.adapter.poll())["battery_max_charge_current_a"] == 42


async def test_a_failed_slow_read_is_not_remembered():
    rig = Rig("senergy")
    rig.link.drop = lambda fc, addr, qty: 8448 <= addr < 8553
    assert "hybrid_work_mode" not in await rig.adapter.poll()
    rig.link.drop = None
    assert "hybrid_work_mode" in await rig.adapter.poll()
