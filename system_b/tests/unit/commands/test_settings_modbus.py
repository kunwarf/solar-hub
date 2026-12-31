"""
query_settings / update_settings on Powdrive (Deye) and Senergy, end to end:
real executor -> real TCPModbusAdapter -> Modbus TCP frames -> the register
memory of tools/modbus_device_simulator.py.

The simulator answers exception 2 for any address that is not in the register
map, so a read that crossed an unreadable gap would fail these tests.
"""
import pytest

from device_server.commands.command_executor import forbidden_address_reason

from .fakes import Rig


@pytest.fixture
def powdrive():
    return Rig("powdrive")


@pytest.fixture
def senergy():
    return Rig("senergy")


def statuses(result):
    return {k: v["status"] for k, v in result["results"].items()}


# ---- query -------------------------------------------------------------------

@pytest.mark.parametrize("family,max_reads", [("powdrive", 12), ("senergy", 14)])
async def test_query_all_reads_groups_and_never_touches_unmapped_addresses(family, max_reads):
    rig = Rig(family)
    result = await rig.query()
    assert result["success"] and result["errors"] == {}
    assert rig.sim._stats["errors"] == 0                 # no exception 2 = no gap crossed
    writable = [r for r in rig.adapter.regs if r.get("rw") == "RW" or r.get("locked")]
    assert set(result["settings"]) == {r["id"] for r in writable}
    assert len(rig.reads) <= max_reads < len(writable)
    assert result["traffic"] == {"reads": len(rig.reads), "writes": 0}
    assert rig.writes == []


async def test_untested_registers_are_read_on_request_but_never_polled(senergy):
    keys = ["grid_tied_stop_discharge_soc", "time_based_control_enable"]
    assert not {*keys} & {e["reg"]["id"] for c in senergy.adapter._build_read_plan() for e in c["registers"]}
    result = await senergy.query(keys)
    assert set(result["settings"]) == set(result["read_only"]) == set(keys)


async def test_query_subset_reads_only_what_was_asked(senergy):
    result = await senergy.query(["capacity_of_discharger_end_eod_", "max_discharge_power"])
    assert result["settings"] == {"capacity_of_discharger_end_eod_": 20, "max_discharge_power": 8000}
    assert senergy.reads == [(0x03, 8474, 2)]            # 0x211A-0x211B, one request


async def test_query_decodes_times_u32_and_bit_fields(senergy, powdrive):
    result = await senergy.query(["charge_start_time_1", "maximum_feed_in_grid_power"])
    assert result["settings"] == {"charge_start_time_1": 630, "maximum_feed_in_grid_power": 12000}

    powdrive.set_word(146, 0b0101_0101)                  # enabled + Tue, Thu, Sat
    powdrive.set_word(172, 0b1_1110)                     # generator charging + other bits
    result = await powdrive.query(["tou_selling", "tou_weekdays", "prog1_charge_mode"])
    assert result["settings"] == {"tou_selling": 1, "tou_weekdays": 0b0101010, "prog1_charge_mode": 2}
    # 146..172 are all mapped registers, so one request covers both
    assert powdrive.reads == [(0x03, 146, 27)]


async def test_query_reports_read_only_settings_and_unknown_keys(powdrive):
    result = await powdrive.query(["ac_charge_battery", "grid_standard", "no_such_setting"])
    assert result["success"]
    assert set(result["settings"]) == {"ac_charge_battery", "grid_standard"}
    assert set(result["read_only"]) == {"ac_charge_battery", "grid_standard"}
    assert "Read-only" in result["read_only"]["ac_charge_battery"]
    assert result["errors"] == {"no_such_setting": "Unknown setting 'no_such_setting'"}


async def test_query_fails_when_nothing_can_be_read(senergy):
    senergy.link.drop = lambda fc, addr, qty: True
    result = await senergy.query(["max_discharge_power"])
    assert result["success"] is False
    assert "Read failed" in result["error"]
    assert "max_discharge_power" in result["errors"]


async def test_one_unreadable_register_does_not_hide_its_neighbours(senergy):
    senergy.link.drop = lambda fc, addr, qty: fc == 0x03 and addr <= 8474 < addr + qty
    result = await senergy.query(["max_discharge_power", "capacity_of_discharger_end_eod_"])
    assert result["success"]
    assert result["settings"] == {"capacity_of_discharger_end_eod_": 20}
    assert "Read failed" in result["errors"]["max_discharge_power"]


# ---- update: values (defects 1, 2, 3) --------------------------------------------

async def test_toggle_and_option_changes_are_accepted(senergy):
    result = await senergy.update({"grid_charge": True, "hybrid_work_mode": "Time-based control"})
    assert result["success"], result["error"]
    assert senergy.word(8469) == 1 and senergy.word(8448) == 2
    assert result["settings"] == {"grid_charge": 1, "hybrid_work_mode": 2}
    assert result["results"]["grid_charge"] == {
        "status": "saved", "requested": 1, "value": 1, "previous": 0, "changed": True, "error": None,
    }


async def test_u32_is_written_as_two_words_in_one_fc16(senergy):
    senergy.start_counting()
    result = await senergy.update({"maximum_feed_in_grid_power": 8000})
    assert result["success"], result["error"]
    assert (senergy.word(12473), senergy.word(12474)) == (0, 8000)     # high word first
    assert senergy.writes == [(0x10, 12473, 2)]
    assert result["results"]["maximum_feed_in_grid_power"]["previous"] == 12000

    senergy.set_word(6726, 0); senergy.set_word(6727, 0)               # not a limit test:
    senergy.adapter._setting_limits = {"rated_power_w": 100000}       # allow a value above 65535
    result = await senergy.update({"maximum_feed_in_grid_power": 70000})
    assert result["success"], result["error"]
    assert (senergy.word(12473), senergy.word(12474)) == (1, 4464)
    assert (await senergy.query(["maximum_feed_in_grid_power"]))["settings"] == {
        "maximum_feed_in_grid_power": 70000}


async def test_unchanged_time_is_not_written_and_changed_time_is_encoded(senergy):
    senergy.start_counting()
    result = await senergy.update({"charge_start_time_1": 630, "charge_end_time_1": 800})
    assert result["success"] and senergy.writes == []
    assert all(not r["changed"] for r in result["results"].values())
    assert len(senergy.reads) == 1

    result = await senergy.update({"charge_start_time_1": 715})
    assert result["success"]
    assert senergy.word(8450) == (7 << 8) | 15
    assert result["results"]["charge_start_time_1"]["previous"] == 630
    assert result["results"]["charge_start_time_1"]["value"] == 715


async def test_powdrive_scaled_voltage_and_time(powdrive):
    result = await powdrive.update({"battery_floating_voltage_v": 53.6, "prog2_time": 715})
    assert result["success"], result["error"]
    assert powdrive.word(101) == 5360 and powdrive.word(149) == 715
    assert result["settings"] == {"battery_floating_voltage_v": 53.6, "prog2_time": 715}


# ---- update: validation is atomic (defect 1) -----------------------------------

async def test_one_invalid_value_means_nothing_is_written(senergy):
    senergy.start_counting()
    result = await senergy.update({
        "grid_charge": True,
        "capacity_of_discharger_end_eod_": 150,          # > 100 %
        "no_such_setting": 1,
    })
    assert result["success"] is False
    assert statuses(result) == {
        "grid_charge": "not_written",
        "capacity_of_discharger_end_eod_": "rejected",
        "no_such_setting": "rejected",
    }
    assert "exceeds maximum 100" in result["results"]["capacity_of_discharger_end_eod_"]["error"]
    assert "Unknown setting" in result["results"]["no_such_setting"]["error"]
    assert result["error"].startswith("Nothing was written.")
    assert senergy.sim.request_log == []                 # not even a read
    assert senergy.word(8469) == 0
    assert result["settings"] == {}


@pytest.mark.parametrize("settings,fragment", [
    ({"charge_start_time_1": 2460}, "valid HHMM"),
    ({"stop_discharge_voltage": 46.05}, "multiple of the register resolution"),
    ({"rated_power_w": 5000}, "read-only"),
    ({"hybrid_work_mode": "Turbo"}, "Must be one of"),
    ({"charge_frequency_1": 0, "discharge_frequency_1": 1}, "Conflicts with"),
])
async def test_rejections_write_nothing(senergy, settings, fragment):
    senergy.start_counting()
    result = await senergy.update(settings)
    assert result["success"] is False and fragment in result["error"]
    assert senergy.writes == []


async def test_two_ids_for_one_register_may_agree(senergy):
    result = await senergy.update({"charge_frequency_1": 1, "discharge_frequency_1": 1})
    assert result["success"], result["error"]
    assert senergy.word(8449) == 1
    assert senergy.writes == [(0x10, 8449, 1)]


# ---- update: read-only settings (defect 8) --------------------------------------

@pytest.mark.parametrize("family,key", [
    ("powdrive", "ac_charge_battery"),          # 130
    ("powdrive", "generator_charge_enabled"),   # 129
    ("powdrive", "solar_priority"),             # 141
    ("powdrive", "energy_management_mode"),     # 141
    ("powdrive", "external_ct_direction"),      # 144
    ("powdrive", "grid_standard"),              # 182
    ("powdrive", "grid_type_setting"),          # 184
    ("powdrive", "control_board_special_function_1"),
    ("powdrive", "control_board_special_function_2"),
    ("senergy", "modbus_address"),              # 0x303E
])
async def test_locked_settings_are_returned_but_refused(family, key):
    rig = Rig(family)
    assert key in (await rig.query([key]))["settings"]
    rig.start_counting()
    result = await rig.update({key: 1})
    assert result["success"] is False
    assert statuses(result) == {key: "rejected"}
    assert "ead-only" in result["results"][key]["error"]
    assert rig.writes == []


async def test_senergy_power_limit_is_the_rated_power_not_5000(senergy):
    result = await senergy.update({"max_discharge_power": 9000})      # rated 12000
    assert result["success"], result["error"]
    assert senergy.word(8474) == 9000

    senergy.start_counting()
    result = await senergy.update({"max_discharge_power": 12500})
    assert result["success"] is False
    assert "exceeds this inverter's limit 12000" in result["error"]
    assert senergy.writes == [] and senergy.word(8474) == 9000

    # Too large even for the register: the owner still gets the real limit.
    result = await senergy.update({"max_discharge_power": 90000})
    assert "exceeds this inverter's limit 12000" in result["error"]
    # Below the inverter's limit, but more than one register can hold.
    senergy.adapter._setting_limits = {"rated_power_w": 100000}
    result = await senergy.update({"max_discharge_power": 90000})
    assert result["success"] is False and "out of range" in result["error"]
    assert senergy.writes == [] and senergy.word(8474) == 9000


async def test_power_limit_is_not_guessed_when_rated_power_is_unreadable(senergy):
    senergy.link.drop = lambda fc, addr, qty: fc == 0x03 and addr == 6726
    result = await senergy.update({"max_discharge_power": 4000})
    assert result["success"] is False
    assert "Cannot validate the maximum" in result["error"]
    assert senergy.writes == [] and senergy.word(8474) == 8000


def test_wifi_password_block_is_never_addressed():
    assert forbidden_address_reason("senergy", 0x3060, 1)
    assert forbidden_address_reason("senergy", 0x3050, 0x20)
    assert forbidden_address_reason("senergy", 0x307F, 4)
    assert forbidden_address_reason("senergy", 0x3080, 16) is None
    assert forbidden_address_reason("senergy", 0x3040, 0x20) is None
    assert forbidden_address_reason("powdrive", 0x3060, 1) is None


async def test_scan_refuses_the_wifi_password_block(senergy):
    senergy.start_counting()
    result = await senergy.run("scan_registers", {"ranges": [[0x3000, 0x70]]})
    assert result["success"] is False and "never accessed" in result["error"]
    assert senergy.sim.request_log == []


async def test_full_query_never_reads_the_wifi_password_block(senergy):
    await senergy.query()
    for _, addr, qty in senergy.reads:
        assert addr + qty - 1 < 0x3060 or addr > 0x307F


# ---- update: bit-fields are read-modify-write (defect 7) ------------------------

async def test_tou_enable_keeps_the_weekday_bits(powdrive):
    powdrive.set_word(146, 0x01FF)                       # enabled, all days, bit 8 set
    result = await powdrive.update({"tou_selling": False})
    assert result["success"], result["error"]
    assert powdrive.word(146) == 0x01FE
    result = await powdrive.update({"tou_selling": 1, "tou_weekdays": 0b0011111})
    assert result["success"], result["error"]
    assert powdrive.word(146) == 0x013F
    assert powdrive.writes[-1] == (0x10, 146, 1)         # both fields, one write


async def test_charge_mode_and_special_function_pairs_keep_other_bits(powdrive):
    powdrive.set_word(172, 0b1_1100)
    powdrive.set_word(178, 0x0AAA)
    result = await powdrive.update({"prog1_charge_mode": 1, "grid_peak_shaving_enable": "Enabled"})
    assert result["success"], result["error"]
    assert powdrive.word(172) == 0b1_1101
    assert powdrive.word(178) == 0x0ABA
    assert result["results"]["grid_peak_shaving_enable"]["previous"] == 2

    result = await powdrive.update({"grid_peak_shaving_enable": 1})   # 01 = "no action": not offered
    assert result["success"] is False and powdrive.word(178) == 0x0ABA


# ---- update: verification (defect 4) ---------------------------------------------

async def test_value_the_inverter_does_not_keep_is_rejected_and_the_rest_rolled_back(senergy):
    senergy.sim.stuck_registers[8475] = 20               # inverter keeps EOD at 20 %
    senergy.start_counting()
    result = await senergy.update({"max_discharge_power": 6000, "capacity_of_discharger_end_eod_": 10})
    assert result["success"] is False
    assert statuses(result) == {
        "max_discharge_power": "rolled_back",
        "capacity_of_discharger_end_eod_": "rejected",
    }
    eod = result["results"]["capacity_of_discharger_end_eod_"]
    assert "the value read back is 20" in eod["error"] and eod["value"] == 20
    assert senergy.word(8474) == 8000                    # restored
    assert result["results"]["max_discharge_power"]["value"] == 8000
    assert result["settings"] == {}
    # rated power (once per connection), read, write, read-back, rollback write
    assert senergy.sim.request_log == [
        (0x03, 6726, 1), (0x03, 8474, 2), (0x10, 8474, 2), (0x03, 8474, 2), (0x10, 8474, 2)]


async def test_dropped_read_back_is_not_confirmed_not_assumed(senergy):
    state = {"written": False}

    def drop(fc, addr, qty):
        if fc == 0x10:
            state["written"] = True
            return False
        return state["written"]                          # every read after the write is lost

    senergy.link.drop = drop
    result = await senergy.update({"max_discharge_power": 6000})
    assert result["success"] is False
    assert statuses(result) == {"max_discharge_power": "not_confirmed"}
    assert "read-back failed" in result["results"]["max_discharge_power"]["error"]
    assert result["results"]["max_discharge_power"]["value"] is None
    assert result["settings"] == {}
    assert senergy.word(8474) == 6000                    # it was written; we just cannot prove it


async def test_refused_write_rolls_back_earlier_writes(senergy):
    senergy.sim.reject_writes[8479] = 3                  # illegal data value
    senergy.start_counting()
    result = await senergy.update({
        "hybrid_work_mode": 2,                           # 8448, written first
        "off_grid_start_up_battery_capacity": 40,        # 8479, refused
        "maximum_feed_in_grid_power": 5000,              # 12473, never attempted
    })
    assert result["success"] is False
    assert statuses(result) == {
        "hybrid_work_mode": "rolled_back",
        "off_grid_start_up_battery_capacity": "rejected",
        "maximum_feed_in_grid_power": "not_written",
    }
    assert "Modbus exception: 3" in result["results"]["off_grid_start_up_battery_capacity"]["error"]
    assert senergy.word(8448) == 0 and senergy.word(12474) == 12000
    # a refusal is definitive: the write is not repeated
    assert [r for r in senergy.sim.request_log if r[1] == 8479 and r[0] == 0x10] == [(0x10, 8479, 1)]


async def test_lost_write_answer_is_settled_by_the_read_back(senergy, monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr("device_server.devices.adapter_factory.asyncio.sleep", no_sleep)
    senergy.link.drop = lambda fc, addr, qty: fc == 0x10
    result = await senergy.update({"max_discharge_power": 6000})
    assert result["success"], result["error"]            # read-back shows the value arrived
    assert statuses(result) == {"max_discharge_power": "saved"}


async def test_current_values_unreadable_means_nothing_is_written(senergy):
    senergy.link.drop = lambda fc, addr, qty: fc == 0x03 and addr == 8474
    result = await senergy.update({"max_discharge_power": 6000})
    assert result["success"] is False
    assert result["error"].startswith("Nothing was written: current values could not be read")
    assert statuses(result) == {"max_discharge_power": "not_written"}
    assert senergy.writes == []


# ---- update: traffic (defect 6) ----------------------------------------------------

async def test_adjacent_changes_are_one_read_one_fc16_one_read_back(senergy):
    settings = {
        "maximum_grid_charge_power": 2000,               # 8470
        "capacity_of_grid_charger_end": 90,              # 8471
        "max_charge_power": 4000,                        # 8472
        "capacity_of_charger_end_soc_": 95,              # 8473
        "max_discharge_power": 6000,                     # 8474
        "capacity_of_discharger_end_eod_": 15,           # 8475
    }
    await senergy.query(["max_charge_power"])            # rated power is read once per connection
    await senergy.update({"max_charge_power": 4500})
    senergy.start_counting()
    result = await senergy.update(settings)
    assert result["success"], result["error"]
    assert senergy.sim.request_log == [(0x03, 8470, 6), (0x10, 8470, 6), (0x03, 8470, 6)]
    assert result["traffic"] == {"reads": 2, "writes": 1}
    assert [senergy.word(a) for a in range(8470, 8476)] == [2000, 90, 4000, 95, 6000, 15]


async def test_only_changed_registers_are_written(senergy):
    senergy.start_counting()
    result = await senergy.update({
        "capacity_of_grid_charger_end": 90,              # 8471 changes
        "capacity_of_charger_end_soc_": 100,             # 8473 already 100
        "capacity_of_discharger_end_eod_": 15,           # 8475 changes
    })
    assert result["success"], result["error"]
    assert senergy.writes == [(0x10, 8471, 1), (0x10, 8475, 1)]
    assert result["results"]["capacity_of_charger_end_soc_"]["changed"] is False
    assert senergy.word(8472) == 5000 and senergy.word(8474) == 8000   # neighbours untouched


async def test_powdrive_is_written_with_fc16_only(powdrive):
    result = await powdrive.update({"battery_capacity_ah": 300, "prog1_capacity_pct": 80,
                                    "prog2_capacity_pct": 70, "solar_sell": 1})
    assert result["success"], result["error"]
    assert powdrive.writes and all(fc == 0x10 for fc, _, _ in powdrive.writes)
    assert (0x10, 166, 2) in powdrive.writes             # 166+167 together
    assert powdrive.sim._stats["errors"] == 0


async def test_empty_update_is_a_no_op(senergy):
    senergy.start_counting()
    result = await senergy.update({})
    assert result["success"] and result["results"] == {} and senergy.sim.request_log == []


async def test_a_lost_read_back_is_read_once_more(senergy, monkeypatch):
    monkeypatch.setattr("device_server.commands.command_executor._CONFIRM_AGAIN_AFTER", 0)
    state = {"written": False, "lost": 0}

    def drop(fc, addr, qty):
        if fc == 0x10:
            state["written"] = True
        elif state["written"] and not state["lost"]:
            state["lost"] = 1
            return True
        return False

    senergy.link.drop = drop
    result = await senergy.update({"max_discharge_power": 6000})
    assert state["lost"] == 1
    assert result["success"], result["error"]
    assert statuses(result) == {"max_discharge_power": "saved"}
