"""
Voltronic (PI30 / PI30MAX) settings: query_settings and update_settings, end
to end through the real executor and TCPCommandAdapter to the PI30MAX
simulator in tools/modbus_device_simulator.py, plus the command names and
formats checked against "PI30MAX Communication Protocol 20210217".
"""
import pytest

from device_server.commands.command_definitions import (
    VOLTRONIC_COMMANDS,
    get_voltronic_setting_keys,
    resolve_voltronic_setting,
)
from device_server.devices.adapter_factory import (
    _PI30_QPIRI_FIELDS,
    _parse_voltronic_fields,
    _parse_voltronic_flags,
)

from .fakes import REPO_ROOT, Rig

FRONTEND_PROFILE = REPO_ROOT / "frontend/src/components/settings/v2/profiles/voltronic.ts"


@pytest.fixture
def rig():
    return Rig("voltronic")


def statuses(result):
    return {k: v["status"] for k, v in result["results"].items()}


# ---- protocol document -----------------------------------------------------------

def test_qpiri_layout_matches_the_protocol_document():
    # Example with the document's field order (section 2.7): grid rating
    # voltage and current precede the AC output ratings.
    fields = _parse_voltronic_fields(
        "230.0 21.7 230.0 50.0 21.7 5000 5000 48.0 46.0 42.0 56.4 54.0 2 30 060 0 2 1 9 01 0 0 54.0 0 1 480 0 000",
        _PI30_QPIRI_FIELDS,
    )
    assert fields["rated_ac_apparent_va"] == 5000
    assert fields["battery_nominal_voltage_v"] == 48.0
    assert fields["battery_recharge_voltage_v"] == 46.0
    assert fields["battery_under_voltage_v"] == 42.0
    assert fields["battery_bulk_voltage_v"] == 56.4
    assert fields["battery_float_voltage_v"] == 54.0
    assert fields["battery_type_code"] == 2
    assert fields["ac_charging_current_a"] == 30
    assert fields["charging_current_a"] == 60
    assert fields["input_voltage_range"] == 0
    assert fields["output_source_priority"] == 2
    assert fields["charger_source_priority"] == 1
    assert fields["output_mode_code"] == 0
    assert fields["battery_redischarge_voltage_v"] == 54.0


def test_qflag_parsing():
    assert _parse_voltronic_flags("EakxDbduvyz") == {
        "a": True, "k": True, "x": True,
        "b": False, "d": False, "u": False, "v": False, "y": False, "z": False,
    }
    assert _parse_voltronic_flags("NAK") == {}


@pytest.mark.parametrize("key,value,command", [
    ("set_battery_type", "user", "PBT02"),               # 3.14 (was PBATCD)
    ("set_battery_type", "Pylontech", "PBT03"),
    ("set_bulk_voltage", 56.4, "PCVV56.4"),              # 3.18 (was PBCV)
    ("set_float_voltage", 54, "PBFT54.0"),               # 3.19 (was PBDV)
    ("set_recharge_voltage", 46.0, "PBCV46.0"),          # 3.10 (was PBCVV)
    ("set_redischarge_voltage", 0, "PBDV00.0"),          # 3.11
    ("set_low_voltage_cutoff", "42.5", "PSDV42.5"),      # 3.17
    ("set_max_charging_current", 60, "MNCHGC0060"),      # 3.5  <m><nnn>
    ("set_max_ac_charging_current", 30, "MUCHGC030"),    # 3.6  <m><nn>
    ("set_max_ac_charging_current", 100, "MUCHGC0100"),  # 3.6  nnn above 99 A
    ("set_grid_max_charging_current", 2, "MUCHGC002"),
    ("set_output_priority", "sbu", "POP02"),
    ("set_output_priority", "Solar First", "POP01"),
    ("set_charger_priority", "Solar Only", "PCP03"),
    ("set_charger_priority", 2, "PCP02"),
    ("set_input_voltage_range", "UPS (narrow range)", "PGR01"),
    ("set_output_mode", "Phase 1 of 3", "POPM02"),
    ("enable_buzzer", True, "PEa"),
    ("enable_buzzer", False, "PDa"),
    ("enable_overload_bypass", True, "PEb"),
    ("enable_lcd_backlight", False, "PDx"),              # x = backlight (was n)
])
async def test_setting_commands_use_the_documented_names_and_formats(rig, key, value, command):
    item, error = resolve_voltronic_setting(key, value)
    assert error is None
    outcome = await rig.adapter.execute_voltronic_command(item["command_type"], item["params"])
    assert rig.sim.command_log[-1] == command
    assert outcome["success"], outcome


@pytest.mark.parametrize("key,value,fragment", [
    ("set_battery_type", "lithium-magic", "Must be one of"),
    ("set_bulk_voltage", 70, "exceeds maximum"),
    ("set_bulk_voltage", 56.45, "multiple of 0.1"),
    ("set_max_charging_current", 5, "below minimum"),
    ("set_max_charging_current", 30.5, "whole number"),
    ("set_max_charging_current", True, "not a number"),
    ("enable_buzzer", "loud", "true or false"),
    ("enable_solar_feed_to_grid", True, "reserved feature"),
    ("set_charger_priority", "utility", "documents charger priority 01"),
    ("restore_factory_defaults", True, "Unknown setting"),
    ("no_such", 1, "Unknown setting"),
])
def test_invalid_settings_are_rejected_before_anything_is_sent(key, value, fragment):
    item, error = resolve_voltronic_setting(key, value)
    assert item is None and fragment in error


def test_every_setting_the_frontend_profile_uses_is_served():
    import re
    if not FRONTEND_PROFILE.exists():
        pytest.skip(f"frontend profile not present in this checkout: {FRONTEND_PROFILE}")
    text = FRONTEND_PROFILE.read_text(encoding="utf-8")
    used = set(re.findall(r'key: "([a-z_]+)"', text)) | {"set_output_priority"}
    served = set(get_voltronic_setting_keys())
    # restore_factory_defaults (PF) is refused by the server, so it is not offered
    assert used <= served


# ---- query ---------------------------------------------------------------------------

async def test_query_is_one_qpiri_plus_one_qflag(rig):
    result = await rig.query()
    assert result["success"], result["error"]
    assert rig.sim.command_log == ["QPIRI", "QFLAG"]
    assert result["settings"] == {
        "set_output_priority": "sbu",
        "set_charger_priority": "solar",
        "set_max_charging_current": 60,
        "set_max_ac_charging_current": 30,
        "set_battery_type": "user",
        "set_bulk_voltage": 56.4,
        "set_float_voltage": 54.0,
        "set_low_voltage_cutoff": 42.0,
        "set_recharge_voltage": 46.0,
        "set_redischarge_voltage": 54.0,
        "set_input_voltage_range": "appliance",
        "set_grid_max_charging_current": 30,
        "enable_buzzer": True,
        "enable_overload_bypass": False,
        "enable_solar_feed_to_grid": False,
        "enable_lcd_backlight": True,
        "set_output_mode": "single",
    }
    assert list(result["read_only"]) == ["enable_solar_feed_to_grid"]
    assert result["errors"] == {}


async def test_query_subset_without_flags_is_one_qpiri(rig):
    result = await rig.query(["set_low_voltage_cutoff", "set_recharge_voltage"])
    assert result["settings"] == {"set_low_voltage_cutoff": 42.0, "set_recharge_voltage": 46.0}
    assert rig.sim.command_log == ["QPIRI"]


async def test_query_fails_when_the_inverter_is_silent(rig):
    rig.sim.silent_commands = {"QPIRI", "QFLAG"}
    result = await rig.query()
    assert result["success"] is False and "No setting could be read" in result["error"]
    assert result["errors"]["set_bulk_voltage"] == "No answer to QPIRI"


async def test_other_voltronic_families_are_refused_not_guessed(rig):
    rig.adapter._voltronic_pid = "PI18"
    result = await rig.update({"set_bulk_voltage": 56.0})
    assert result["success"] is False and "PI30/PI30MAX command set only" in result["error"]
    assert rig.sim.command_log == []


# ---- update ------------------------------------------------------------------------------

async def test_update_sends_only_changed_values_then_verifies_once(rig):
    result = await rig.update({
        "set_low_voltage_cutoff": 43.0,          # changes
        "set_recharge_voltage": 46.0,            # unchanged
        "set_output_priority": "solar",          # changes
    })
    assert result["success"], result["error"]
    assert rig.sim.command_log == ["QPIRI", "PSDV43.0", "POP01", "QPIRI"]
    assert result["settings"] == {
        "set_low_voltage_cutoff": 43.0, "set_recharge_voltage": 46.0, "set_output_priority": "solar"}
    assert result["results"]["set_recharge_voltage"]["changed"] is False
    assert result["results"]["set_low_voltage_cutoff"] == {
        "status": "saved", "requested": 43.0, "value": 43.0, "previous": 42.0,
        "changed": True, "error": None, "command": "PSDV43.0",
    }


async def test_update_flag_uses_qflag_for_current_and_verify(rig):
    result = await rig.update({"enable_buzzer": False})
    assert result["success"], result["error"]
    assert rig.sim.command_log == ["QFLAG", "PDa", "QFLAG"]
    assert rig.sim.flags["a"] is False


async def test_nothing_is_sent_when_one_value_is_invalid(rig):
    result = await rig.update({"set_bulk_voltage": 56.0, "set_max_charging_current": 500})
    assert result["success"] is False
    assert statuses(result) == {"set_bulk_voltage": "not_written", "set_max_charging_current": "rejected"}
    assert result["error"].startswith("Nothing was changed.")
    assert rig.sim.command_log == []


async def test_nak_is_rejected_and_earlier_changes_are_put_back(rig):
    rig.sim.nak_commands = {"PCVV"}
    result = await rig.update({
        "set_low_voltage_cutoff": 43.0,
        "set_bulk_voltage": 57.0,                # NAK
        "set_float_voltage": 54.4,               # never sent
    })
    assert result["success"] is False
    assert statuses(result) == {
        "set_low_voltage_cutoff": "rolled_back",
        "set_bulk_voltage": "rejected",
        "set_float_voltage": "not_written",
    }
    assert "Inverter refused PCVV57.0" in result["results"]["set_bulk_voltage"]["error"]
    assert rig.sim.command_log == ["QPIRI", "PSDV43.0", "PCVV57.0", "QPIRI", "PSDV42.0"]
    assert rig.sim.state["under_v"] == 42.0 and rig.sim.state["float_v"] == 54.0
    assert result["settings"] == {}


async def test_ack_without_effect_is_rejected(rig):
    rig.sim.ignore_commands = {"MNCHGC"}
    result = await rig.update({"set_max_charging_current": 80})
    assert result["success"] is False
    assert statuses(result) == {"set_max_charging_current": "rejected"}
    assert "the value read back is 60" in result["results"]["set_max_charging_current"]["error"]
    assert result["results"]["set_max_charging_current"]["value"] == 60


async def test_value_outside_the_inverters_list_is_nak(rig):
    result = await rig.update({"set_max_charging_current": 65})   # not in QMCHGCR list
    assert result["success"] is False
    assert statuses(result) == {"set_max_charging_current": "rejected"}
    assert rig.sim.state["charge_a"] == 60


async def test_dropped_read_back_is_not_confirmed(rig):
    calls = {"n": 0}
    original = rig.sim.handle_payload

    def handle(payload):
        if payload.startswith(b"QPIRI"):
            calls["n"] += 1
            if calls["n"] > 1:
                return None                      # verify read gets no answer
        return original(payload)

    rig.sim.handle_payload = handle
    result = await rig.update({"set_float_voltage": 54.4})
    assert result["success"] is False
    assert statuses(result) == {"set_float_voltage": "not_confirmed"}
    assert "read-back failed" in result["results"]["set_float_voltage"]["error"]
    assert rig.sim.state["float_v"] == 54.4


async def test_current_values_unreadable_means_nothing_is_sent(rig):
    rig.sim.silent_commands = {"QPIRI"}
    result = await rig.update({"set_float_voltage": 54.4})
    assert result["success"] is False
    assert result["error"].startswith("Nothing was changed: current values could not be read")
    assert [c for c in rig.sim.command_log if c.startswith("PBFT")] == []


async def test_alias_ids_must_agree(rig):
    result = await rig.update({"set_max_ac_charging_current": 20, "set_grid_max_charging_current": 40})
    assert result["success"] is False and "Conflicts with" in result["error"]
    assert rig.sim.command_log == []


async def test_direct_commands_still_work_and_locked_ones_are_refused(rig):
    result = await rig.run("set_output_priority", {"priority": "utility"})
    assert result["success"] and rig.sim.command_log[-1] == "POP00"
    result = await rig.run("enable_solar_feed_to_grid")
    assert result["success"] is False and "reserved feature" in result["error"]
    result = await rig.run("set_max_charging_current", {"current": 60, "machine": 1})
    assert result["success"] and rig.sim.command_log[-1] == "MNCHGC1060"


def test_no_setting_uses_the_battery_charge_control_command():
    # PBATCD<abc> switches charging/discharging on and off (3.30); it was
    # wrongly used for "battery type".
    assert all("PBATCD" not in d.get("cmd_template", "") for d in VOLTRONIC_COMMANDS.values())


async def test_a_lost_command_is_sent_once_more(rig):
    original, lost = rig.sim.handle_payload, []

    def handle(payload):
        if payload.startswith(b"PBFT") and not lost:
            lost.append(payload)
            return None                          # never reached the inverter
        return original(payload)

    rig.sim.handle_payload = handle
    result = await rig.update({"set_float_voltage": 54.4})
    assert lost and result["success"], result["error"]
    assert statuses(result) == {"set_float_voltage": "saved"}
    assert rig.sim.state["float_v"] == 54.4
