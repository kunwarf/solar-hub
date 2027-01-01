"""Faults and grid state are read from what the inverters send, and never guessed."""
import pytest

from device_server.storage.redis_cache import TelemetryCacheWriter
from device_server.telemetry.inverter_status import faults_and_warnings, grid_present

POWDRIVE = {"fault_word_0": 0, "fault_word_1": 0, "fault_word_2": 0, "fault_word_3": 0, "working_mode_raw": 2,
            "grid_voltage_v": 231.0}
SENERGY = {"inverter_mode": 3, "error_code": 0, "error_message_4": 0}
VOLTRONIC = {"voltronic_protocol_id": "PI30", "working_mode_raw": "B", "grid_voltage_v": 230.0}


@pytest.mark.parametrize("telemetry, expected", [
    (POWDRIVE, True),
    ({**POWDRIVE, "grid_voltage_v": 0.0}, False),
    ({**POWDRIVE, "grid_voltage_v": 0.0, "grid_l2_voltage_v": 228.0}, True),      # one phase is missing
    ({**POWDRIVE, "grid_voltage_v": 150.0}, True),                                # a weak grid is a grid
    (SENERGY, True),
    ({**SENERGY, "inverter_mode": 4}, False),
    ({**SENERGY, "inverter_mode": 1, "error_code": 0b100}, False),
    ({**SENERGY, "inverter_mode": 0}, None),
    (VOLTRONIC, True),                                                            # on battery, grid is there
    ({"soc": 80, "pack_voltage": 52}, None),                                      # a battery cannot tell
    ({"grid_power_w": 0}, None),                                                  # 0 W is not an outage
])
def test_grid(telemetry, expected):
    assert grid_present(telemetry) is expected


@pytest.mark.parametrize("telemetry, faults, warnings", [
    (POWDRIVE, [], []),
    ({**POWDRIVE, "fault_word_1": 1 << 1}, ["F18 AC over current"], []),
    ({**POWDRIVE, "fault_word_3": 1 << 15}, ["F64 Heat sink too hot"], []),
    ({**POWDRIVE, "fault_word_0": 1}, ["F01"], []),                               # not in the document
    ({**POWDRIVE, "fault_word_2": 1 << 2, "fault_word_0": 1 << 12}, [], ["F13 Working mode changed", "F35 No grid"]),
    ({**POWDRIVE, "working_mode_raw": 4}, ["The inverter is in fault mode"], []),
    ({**POWDRIVE, "warning_word_1": 0b10}, [], ["Fan"]),
    ({k: v for k, v in POWDRIVE.items() if k != "fault_word_2"}, None, None),
    (SENERGY, [], []),
    ({**SENERGY, "error_code": 1 << 19}, ["Inverter over temperature"], []),
    ({**SENERGY, "error_code": 1 << 2}, [], ["Grid absent"]),
    ({**SENERGY, "error_code": 1 << 12 | 1 << 11 | 1 << 9 | 1 << 8}, [], []),     # every evening
    ({**SENERGY, "error_message_4": 1 | 1 << 7}, ["Backup output short circuit"], []),
    ({**SENERGY, "inverter_mode": 5}, ["The inverter is in fault mode"], []),
    (VOLTRONIC, [], []),
    ({**VOLTRONIC, "working_mode_raw": "F"}, ["The inverter is in fault mode"], []),
    ({"voltronic_protocol_id": "PI17", "fault_code": 7}, ["Fault code 7"], []),
    ({"soc": 80}, None, None),
])
def test_faults_and_warnings(telemetry, faults, warnings):
    assert faults_and_warnings(telemetry) == (faults, warnings)


def test_cache_status_leaves_out_what_is_not_known():
    status = lambda t: TelemetryCacheWriter._format_telemetry_for_cache(None, "S1", t)["status"]
    assert status({"soc": 80, "pack_voltage": 52}) == {}
    assert status({**SENERGY, "inverter_mode": 4, "error_code": 1 << 30}) == {
        "grid_connected": False, "faults": ["Inverter abnormal"], "warnings": []}
