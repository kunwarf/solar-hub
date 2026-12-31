"""
Fault, warning and grid state of an inverter, from the registers it already sends.

Every function returns None when the reading says nothing about it, so that a device without these
registers (a battery) or an incomplete reading is not mistaken for "no fault" or "grid is on".

Sources: Senergy "Error Code Table" and "Error Code Table4"; Deye/Powdrive "Fault Code" table, where
code Fn is bit n-1 of the four fault words. The documents name the codes but do not spell out the bit order.
"""
from typing import Any, Dict, List, Optional, Tuple

# Below this no phase can carry the house; a weak grid is around 150 V.
GRID_PRESENT_V = 100

SENERGY_ON_GRID, SENERGY_OFF_GRID, SENERGY_FAULT = 3, 4, 5
SENERGY_GRID_ABSENT = 1 << 2

# Left out because they are normal every evening: 8 power limit, 9 control power low,
# 11 PV under voltage, 12 PV irradiation weak.
_SENERGY_FAULTS = {
    5: "PV over voltage", 6: "PV insulation abnormal", 7: "Leakage current abnormal", 14: "Arc fault",
    16: "Output DC over current", 17: "Inverter relay abnormal", 19: "Inverter over temperature",
    20: "Leakage current sensor abnormal", 21: "PV string reversed", 22: "System type error", 23: "Fan locked",
    24: "Bus under voltage", 25: "Bus over voltage", 26: "Internal communication error",
    27: "Software incompatibility", 28: "EEPROM error", 30: "Inverter abnormal", 31: "Boost abnormal",
}
_SENERGY_WARNINGS = {
    0: "Grid over voltage", 1: "Grid under voltage", 2: "Grid absent", 3: "Grid over frequency",
    4: "Grid under frequency", 10: "PV string abnormal", 13: "Grid abnormal", 15: "Grid average voltage high",
    18: "Switched off remotely", 29: "Consistent warning",
}
# Second table (error_message_4). Bit 0, battery absent, is normal for a site without a battery.
_SENERGY_FAULTS_4 = {
    1: "Battery over voltage", 3: "Battery discharge over current", 5: "Backup output overloaded",
    6: "DC current abnormal", 7: "Backup output short circuit", 8: "Neutral fault", 9: "Live and neutral reversed",
    12: "Internal communication lost (EMS)", 13: "Internal communication lost (DC/DC)",
}
_SENERGY_WARNINGS_4 = {
    2: "Battery under voltage", 4: "Battery communication lost", 10: "Backup capacitance low",
    11: "Battery communication error",
}

_POWDRIVE_CODES = {
    7: "DC/DC soft start", 10: "Auxiliary power supply", 13: "Working mode changed", 18: "AC over current",
    20: "DC over current", 22: "Emergency stop", 23: "AC leakage current", 24: "PV insulation",
    26: "DC bus unbalanced", 29: "Parallel communication", 35: "No grid", 41: "Parallel system stopped",
    42: "Grid voltage low", 46: "Backup battery", 47: "Grid over frequency", 48: "Grid under frequency",
    49: "Backup battery", 56: "DC bus voltage low", 58: "Battery communication", 63: "Arc fault",
    64: "Heat sink too hot",
}
_POWDRIVE_NOT_FAULTS = {13, 35, 42, 47, 48}     # the grid, or only a change of mode
_POWDRIVE_WARNINGS = {
    "warning_word_1": {1: "Fan", 2: "Grid phase wrong"},
    "warning_word_2": {14: "Lithium battery communication lost", 15: "Parallel communication quality"},
}


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _names(value: float, table: Dict[int, str]) -> List[str]:
    return [name for bit, name in table.items() if int(value) >> bit & 1]


def grid_present(t: Dict[str, Any]) -> Optional[bool]:
    """True when the inverter sees the grid, False when it does not."""
    voltages = [v for v in (_number(t.get(k)) for k in (
        "grid_voltage_v", "grid_l1_voltage_v", "grid_l2_voltage_v", "grid_l3_voltage_v")) if v is not None]
    if voltages:
        return max(voltages) >= GRID_PRESENT_V
    mode, error = _number(t.get("inverter_mode")), _number(t.get("error_code"))
    if mode is None or error is None:       # not a Senergy, or an incomplete reading
        return None
    if mode == SENERGY_ON_GRID:
        return True
    if mode == SENERGY_OFF_GRID or int(error) & SENERGY_GRID_ABSENT:
        return False
    return None


def faults_and_warnings(t: Dict[str, Any]) -> Tuple[Optional[List[str]], Optional[List[str]]]:
    """What the inverter reports, in words. (None, None) when it was not read."""
    words = [_number(t.get(f"fault_word_{i}")) for i in range(4)]
    if None not in words:
        codes = [16 * i + bit + 1 for i, word in enumerate(words) for bit in range(16) if int(word) >> bit & 1]
        text = {c: f"F{c:02d} {_POWDRIVE_CODES[c]}" if c in _POWDRIVE_CODES else f"F{c:02d}" for c in codes}
        faults = [text[c] for c in codes if c not in _POWDRIVE_NOT_FAULTS]
        warnings = [text[c] for c in codes if c in _POWDRIVE_NOT_FAULTS]
        for word, table in _POWDRIVE_WARNINGS.items():
            warnings += _names(_number(t.get(word)) or 0, table)
        if _number(t.get("working_mode_raw")) == 4 and not codes:
            faults = ["The inverter is in fault mode"]
        return faults, warnings

    mode, error = _number(t.get("inverter_mode")), _number(t.get("error_code"))
    if mode is not None and error is not None:
        more = _number(t.get("error_message_4")) or 0
        faults = _names(error, _SENERGY_FAULTS) + _names(more, _SENERGY_FAULTS_4)
        warnings = _names(error, _SENERGY_WARNINGS) + _names(more, _SENERGY_WARNINGS_4)
        if mode == SENERGY_FAULT and not faults and not warnings:
            faults = ["The inverter is in fault mode"]
        return faults, warnings

    if "voltronic_protocol_id" in t:
        if t.get("working_mode_raw"):       # QMOD, read with every poll
            return (["The inverter is in fault mode"] if t["working_mode_raw"] == "F" else []), []
        code = _number(t.get("fault_code"))
        if code is not None:                # PI17
            return ([f"Fault code {code:.0f}"] if code else []), []
    return None, None
