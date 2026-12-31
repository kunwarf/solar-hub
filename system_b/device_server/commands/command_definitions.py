"""
Command-to-register mappings for different device types.

Defines how high-level commands (e.g., "set_power_limit") map to
Modbus register write operations for each device type.
"""
from enum import Enum
from typing import Any, Dict, List, Optional


class CommandType(str, Enum):
    """Supported command types."""
    # Inverter commands
    SET_POWER_LIMIT = "set_power_limit"
    SET_MODE = "set_mode"
    RESTART = "restart"
    SET_REACTIVE_POWER = "set_reactive_power"

    # Battery commands
    SET_CHARGE_LIMIT = "set_charge_limit"
    SET_DISCHARGE_LIMIT = "set_discharge_limit"
    SET_SOC_LIMITS = "set_soc_limits"
    FORCE_CHARGE = "force_charge"
    FORCE_DISCHARGE = "force_discharge"

    # Meter commands (usually read-only, but some support reset)
    RESET_ENERGY_COUNTER = "reset_energy_counter"


class OperatingMode(int, Enum):
    """Inverter operating modes."""
    AUTO = 0
    MANUAL = 1
    STANDBY = 2
    GRID_TIE = 3
    OFF_GRID = 4


INVERTER_COMMANDS: Dict[str, Dict[str, Any]] = {
    "query_settings": {
        "operation": "read_all_configurable",  # Read all RW registers from register map
        "description": "Query all configurable settings from inverter",
        "groups": ["battery", "grid", "work_mode", "tou_scheduling", "generator", "auxiliary"],
        # Legacy registers for backward compatibility (subset of all registers)
        "registers": [
            {"address": 143, "name": "max_export_power_w", "scale": 1},  # Max Export Power (W)
            {"address": 145, "name": "solar_sell", "scale": 1},  # Solar sell (0=disabled, 1=enabled)
            {"address": 141, "name": "solar_priority", "scale": 1},  # 0=Battery first, 1=Load first
            {"address": 108, "name": "battery_max_charge_current_a", "scale": 1},  # Battery max charge (A)
            {"address": 109, "name": "battery_max_discharge_current_a", "scale": 1},  # Battery max discharge (A)
            {"address": 102, "name": "battery_capacity_ah", "scale": 1},  # Battery capacity (Ah)
        ],
    },
    "update_settings": {
        "operation": "read_modify_write",  # Read current → validate → write changed → verify
        "param": "settings",  # Dict of register_id: new_value
        "param_type": "dict",
        "description": "Update device settings (reads current values, modifies changed, writes changed only)",
        "supports_rollback": True,  # Rollback on write failure
    },
    # Diagnostic, READ-ONLY.  Reads raw holding registers by address so that
    # undocumented setting registers can be located by comparing against the
    # vendor app (scan → change one setting in the app → scan → diff).
    # params: {"ranges": [[start, count], ...]}; result.settings = {"0xADDR": raw}.
    # Never writes.  Not exposed in the UI; inserted into device_commands by an admin.
    "scan_registers": {
        "operation": "scan_range",
        "param": "ranges",
        "param_type": "list",
        "max_registers": 1024,
        "description": "Read raw holding registers by address range (diagnostic, read-only)",
    },
    "set_power_limit": {
        "register": 40001,
        "size": 1,
        "scale": 10,  # Value in % * 10 (e.g., 80% = 800)
        "param": "value",
        "param_type": "int",
        "min_value": 0,
        "max_value": 100,
        "description": "Set power limit percentage (0-100%)",
    },
    "set_mode": {
        "register": 40002,
        "size": 1,
        "values": {
            "auto": OperatingMode.AUTO.value,
            "manual": OperatingMode.MANUAL.value,
            "standby": OperatingMode.STANDBY.value,
            "grid_tie": OperatingMode.GRID_TIE.value,
            "off_grid": OperatingMode.OFF_GRID.value,
        },
        "param": "mode",
        "param_type": "str",
        "description": "Set operating mode (auto, manual, standby, grid_tie, off_grid)",
    },
    "restart": {
        "register": 40010,
        "size": 1,
        "fixed_value": 1,  # Write 1 to trigger restart
        "description": "Restart inverter",
    },
    "set_reactive_power": {
        "register": 40003,
        "size": 1,
        "scale": 10,  # Value in % * 10
        "param": "value",
        "param_type": "int",
        "min_value": -100,
        "max_value": 100,
        "description": "Set reactive power percentage (-100 to 100%)",
    },
}


BATTERY_COMMANDS: Dict[str, Dict[str, Any]] = {
    "query_settings": {
        "operation": "read_all_configurable",
        "description": "Query all configurable settings from battery",
        "groups": ["battery", "protection"],
    },
    "update_settings": {
        "operation": "read_modify_write",
        "param": "settings",
        "param_type": "dict",
        "description": "Update battery settings safely",
        "supports_rollback": True,
    },
    "set_charge_limit": {
        "register": 40100,
        "size": 1,
        "scale": 10,  # Current in A * 10
        "param": "current",
        "param_type": "float",
        "min_value": 0,
        "max_value": 100,
        "description": "Set max charge current (A)",
    },
    "set_discharge_limit": {
        "register": 40101,
        "size": 1,
        "scale": 10,  # Current in A * 10
        "param": "current",
        "param_type": "float",
        "min_value": 0,
        "max_value": 100,
        "description": "Set max discharge current (A)",
    },
    "set_soc_limits": {
        "register": 40102,
        "size": 2,  # Two registers: min_soc, max_soc
        "params": ["min_soc", "max_soc"],
        "param_type": "int",
        "min_value": 0,
        "max_value": 100,
        "description": "Set SOC limits (min%, max%)",
    },
    "force_charge": {
        "register": 40104,
        "size": 1,
        "fixed_value": 1,
        "description": "Force battery to charge mode",
    },
    "force_discharge": {
        "register": 40105,
        "size": 1,
        "fixed_value": 1,
        "description": "Force battery to discharge mode",
    },
}


DATALOGGER_COMMANDS: Dict[str, Dict[str, Any]] = {
    # Datalogger-scope commands act on the ESP32 datalogger itself, NOT the
    # inverter/battery it's bridging.  They are not delivered via Modbus writes
    # over the TCP session — instead the ESP32 firmware polls
    # GET /api/v1/commands/pending/{device_id}?scope=datalogger and dispatches
    # them locally.  See esp32_datalogger/command_client.py.
    "reboot_datalogger": {
        "operation": "datalogger_local",
        "description": "Reboot the ESP32 datalogger (machine.reset()).  Does NOT restart the connected inverter — for that use 'restart'.",
    },
}


# Set of command type strings that are datalogger-scope.  Used by the pending-command
# API endpoint to filter based on ?scope= and by the server-side command executor
# to skip commands it must not consume (they belong to the ESP32 poll path).
DATALOGGER_COMMAND_TYPES = frozenset(DATALOGGER_COMMANDS.keys())


METER_COMMANDS: Dict[str, Dict[str, Any]] = {
    "query_settings": {
        "operation": "read_all_configurable",
        "description": "Query all configurable settings from meter",
        "groups": ["specification", "advanced"],
    },
    "update_settings": {
        "operation": "read_modify_write",
        "param": "settings",
        "param_type": "dict",
        "description": "Update meter settings safely",
        "supports_rollback": True,
    },
    "reset_energy_counter": {
        "register": 40200,
        "size": 1,
        "fixed_value": 1,
        "description": "Reset energy counter to zero",
    },
}


# =============================================================================
# Voltronic serial command definitions
# =============================================================================
# These map high-level command names to Voltronic serial command templates.
# The adapter sends the command as a CRC-framed serial string and checks the
# response for '(ACK' (success) or '(NAK' (rejected by device).
#
# cmd_template: Python str.format() template.  Placeholders are filled from
#               the validated 'params' dict before CRC and framing are applied.
# defaults:     values for template placeholders the caller may omit
#               (e.g. the parallel machine number, 0 for a single unit).
#
# Settings (query_settings / update_settings use these keys as setting ids):
# qpiri_field:  QPIRI field that reads the value back.
# qflag:        QFLAG letter that reads the value back (PE<x>/PD<x> flags).
# disable_command: command that writes "off" for a flag setting.
# locked:       reason the setting is shown but must not be written.
# option_locked: {option: reason} for single options that must not be written.
#
# Command names and formats follow "PI30MAX Communication Protocol 20210217"
# (section numbers in the comments).  Applies to the PI30 / PI30MAX family.
# =============================================================================

VOLTRONIC_COMMANDS: Dict[str, Dict[str, Any]] = {

    # ------------------------------------------------------------------
    # Source priorities
    # ------------------------------------------------------------------
    "set_output_priority": {
        "cmd_template": "POP{value:02d}",  # 3.9
        "param": "priority",
        "param_type": "int",
        "values": {"utility": 0, "solar": 1, "sbu": 2},
        "min_value": 0,
        "max_value": 2,
        "qpiri_field": "output_source_priority",
        "description": (
            "Set output source priority.  "
            "priority: 0=utility_first, 1=solar_first, 2=SBU"
        ),
    },
    "set_charger_priority": {
        "cmd_template": "PCP{value:02d}",  # 3.12
        "param": "priority",
        "param_type": "int",
        "values": {
            "utility":       0,
            "solar":         1,
            "solar_utility": 2,
            "solar_only":    3,
        },
        "min_value": 0,
        "max_value": 3,
        "qpiri_field": "charger_source_priority",
        # 3.12 documents only 01, 02 and 03.
        "option_locked": {
            "utility": (
                "Not available: the PI30MAX protocol documents charger "
                "priority 01 (solar first), 02 (solar + utility) and 03 "
                "(solar only) only"
            ),
        },
        "description": (
            "Set charger source priority.  "
            "priority: 1=solar_first, 2=solar+utility, 3=solar_only"
        ),
    },

    # ------------------------------------------------------------------
    # Charging current limits
    # ------------------------------------------------------------------
    "set_max_charging_current": {
        # 3.5 MNCHGC<mnnn>: m = parallel machine number, nnn = current.
        "cmd_template": "MNCHGC{machine:d}{value:03d}",
        "param": "current",
        "param_type": "int",
        "defaults": {"machine": 0},
        "min_value": 10,
        "max_value": 120,
        "qpiri_field": "charging_current_a",
        "description": "Set maximum total charging current (A, 10–120).",
    },
    "set_max_ac_charging_current": {
        # 3.6 MUCHGC<mnn>: m = parallel machine number, nn = current
        # (nnn when the current is above 99 A).
        "cmd_template": "MUCHGC{machine:d}{value:02d}",
        "param": "current",
        "param_type": "int",
        "defaults": {"machine": 0},
        "min_value": 2,
        "max_value": 100,
        "qpiri_field": "ac_charging_current_a",
        "description": "Set maximum AC (grid) charging current (A, 2–100).",
    },

    # ------------------------------------------------------------------
    # Battery configuration
    # ------------------------------------------------------------------
    "set_battery_type": {
        "cmd_template": "PBT{value:02d}",  # 3.14
        "param": "battery_type",
        "param_type": "int",
        "values": {
            "agm": 0, "flooded": 1, "user": 2, "pylontech": 3, "shinheung": 4,
            "weco": 5, "soltaro": 6, "bak": 7, "lib": 8, "lic": 9,
        },
        "min_value": 0,
        "max_value": 9,
        "qpiri_field": "battery_type_code",
        "description": (
            "Set battery type (0=AGM, 1=Flooded, 2=User-defined, 3=Pylontech, "
            "4=Shinheung, 5=Weco, 6=Soltaro, 7=BAK, 8=Lib, 9=Lic)."
        ),
    },
    "set_bulk_voltage": {
        "cmd_template": "PCVV{value:04.1f}",  # 3.18 C.V. charging voltage
        "param": "voltage",
        "param_type": "float",
        "min_value": 20.0,
        "max_value": 62.0,
        "qpiri_field": "battery_bulk_voltage_v",
        "description": "Set battery bulk (C.V.) charge voltage (V, e.g. 56.4).",
    },
    "set_float_voltage": {
        "cmd_template": "PBFT{value:04.1f}",  # 3.19
        "param": "voltage",
        "param_type": "float",
        "min_value": 20.0,
        "max_value": 62.0,
        "qpiri_field": "battery_float_voltage_v",
        "description": "Set battery float charge voltage (V, e.g. 54.0).",
    },
    "set_low_voltage_cutoff": {
        "cmd_template": "PSDV{value:04.1f}",  # 3.17
        "param": "voltage",
        "param_type": "float",
        "min_value": 20.0,
        "max_value": 50.0,
        "qpiri_field": "battery_under_voltage_v",
        "description": "Set battery low-voltage shutdown cutoff (V, e.g. 42.0).",
    },
    "set_recharge_voltage": {
        "cmd_template": "PBCV{value:04.1f}",  # 3.10 battery re-charge voltage
        "param": "voltage",
        "param_type": "float",
        "min_value": 20.0,
        "max_value": 58.0,
        "qpiri_field": "battery_recharge_voltage_v",
        "description": "Set battery re-charge trigger voltage (V, e.g. 46.0).",
    },
    "set_redischarge_voltage": {
        "cmd_template": "PBDV{value:04.1f}",  # 3.11 battery re-discharge voltage
        "param": "voltage",
        "param_type": "float",
        "min_value": 0.0,   # 00.0 = battery full (charging in float mode)
        "max_value": 62.0,
        "qpiri_field": "battery_redischarge_voltage_v",
        "description": (
            "Set battery re-discharge voltage (V, e.g. 54.0; 0 = when the "
            "battery is full)."
        ),
    },

    # ------------------------------------------------------------------
    # Grid / input
    # ------------------------------------------------------------------
    "set_input_voltage_range": {
        "cmd_template": "PGR{value:02d}",  # 3.13
        "param": "range",
        "param_type": "int",
        "values": {"appliance": 0, "ups": 1},
        "min_value": 0,
        "max_value": 1,
        "qpiri_field": "input_voltage_range",
        "description": "Set AC input voltage range (0=Appliance wide range, 1=UPS narrow range).",
    },
    "set_grid_max_charging_current": {
        "cmd_template": "MUCHGC{machine:d}{value:02d}",
        "param": "current",
        "param_type": "int",
        "defaults": {"machine": 0},
        "min_value": 2,
        "max_value": 100,
        "qpiri_field": "ac_charging_current_a",
        "description": "Alias for set_max_ac_charging_current.",
    },

    # ------------------------------------------------------------------
    # Feature flags (enable/disable via PE/PD prefix, 3.3; read by QFLAG 2.8)
    # ------------------------------------------------------------------
    "enable_buzzer": {
        "cmd_template": "PEa",
        "qflag": "a",
        "disable_command": "disable_buzzer",
        "description": "Enable audible alarm buzzer.",
    },
    "disable_buzzer": {
        "cmd_template": "PDa",
        "description": "Disable audible alarm buzzer.",
    },
    "enable_overload_bypass": {
        "cmd_template": "PEb",
        "qflag": "b",
        "disable_command": "disable_overload_bypass",
        "description": "Enable overload bypass (load passes through when inverter overloaded).",
    },
    "disable_overload_bypass": {
        "cmd_template": "PDb",
        "description": "Disable overload bypass.",
    },
    # Solar feed to grid is flag "d" in the document, marked "(reserved
    # feature)".  It is read from QFLAG and never written.
    "enable_solar_feed_to_grid": {
        "qflag": "d",
        "locked": (
            "Read-only: the PI30MAX protocol lists solar feed to grid "
            "(flag d) as a reserved feature"
        ),
        "description": "Solar feed-to-grid flag (read-only).",
    },
    "disable_solar_feed_to_grid": {
        "locked": (
            "Read-only: the PI30MAX protocol lists solar feed to grid "
            "(flag d) as a reserved feature"
        ),
        "description": "Solar feed-to-grid flag (read-only).",
    },
    "enable_lcd_backlight": {
        "cmd_template": "PEx",   # x = backlight on
        "qflag": "x",
        "disable_command": "disable_lcd_backlight_timeout",
        "description": "Keep LCD backlight on.",
    },
    "disable_lcd_backlight_timeout": {
        "cmd_template": "PDx",
        "description": "Let LCD backlight time out after inactivity.",
    },

    # ------------------------------------------------------------------
    # Output mode (parallel/phase)
    # ------------------------------------------------------------------
    "set_output_mode": {
        "cmd_template": "POPM{value:02d}",  # 3.15
        "param": "mode",
        "param_type": "int",
        "values": {
            "single":    0,
            "parallel":  1,
            "phase_1_3": 2,
            "phase_2_3": 3,
            "phase_3_3": 4,
        },
        "min_value": 0,
        "max_value": 4,
        "qpiri_field": "output_mode_code",
        "description": "Set output mode (0=single, 1=parallel, 2–4=3-phase splits).",
    },

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------
    "restore_factory_defaults": {
        "cmd_template": "PF",
        "description": "Restore all settings to factory defaults.  CAUTION: irreversible.",
    },
}


def get_voltronic_setting_keys() -> List[str]:
    """Setting ids that query_settings returns for a Voltronic inverter."""
    return [
        key for key, cmd_def in VOLTRONIC_COMMANDS.items()
        if "qpiri_field" in cmd_def or "qflag" in cmd_def
    ]


def _voltronic_option_labels(key: str) -> Dict[str, str]:
    """{label.lower(): option name} for an enum setting, from VOLTRONIC_SCHEMA."""
    from ..settings_schema import VOLTRONIC_SCHEMA

    for group in VOLTRONIC_SCHEMA:
        for field in group["fields"]:
            if field["key"] == key:
                return {
                    str(label).strip().lower(): name
                    for name, label in (field.get("options") or {}).items()
                }
    return {}


def decode_voltronic_setting(key: str, raw: Any) -> Any:
    """
    Convert a value read from QPIRI/QFLAG to the form the API returns:
    the option name for enum settings ("sbu"), a bool for flags, a number
    otherwise.  An enum code the definition does not know is returned as the
    raw integer so that it is visible instead of mislabelled.
    """
    cmd_def = VOLTRONIC_COMMANDS[key]
    if "qflag" in cmd_def:
        return bool(raw)
    if "values" in cmd_def:
        for name, code in cmd_def["values"].items():
            if code == int(raw):
                return name
        return int(raw)
    if cmd_def.get("param_type") == "int":
        return int(raw)
    return float(raw)


def resolve_voltronic_setting(
    key: str,
    value: Any,
) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Validate one ``update_settings`` entry for a Voltronic inverter.

    Accepts bools, numbers, numeric strings, option names ("sbu") and option
    labels ("Solar First").

    Returns:
        ({"value": canonical value, "command_type": ..., "params": {...}}, None)
        or (None, error message).
    """
    cmd_def = VOLTRONIC_COMMANDS.get(key)
    if cmd_def is None or not ("qpiri_field" in cmd_def or "qflag" in cmd_def):
        return None, f"Unknown setting '{key}'"
    if cmd_def.get("locked"):
        return None, cmd_def["locked"]

    # Flags: PE<x> / PD<x>
    if "qflag" in cmd_def:
        if isinstance(value, str) and value.strip().lower() in ("true", "false", "on", "off", "0", "1"):
            value = value.strip().lower() in ("true", "on", "1")
        if not isinstance(value, bool) and value not in (0, 1):
            return None, f"Invalid value {value!r}. Must be true or false"
        enabled = bool(value)
        return {
            "value": enabled,
            "command_type": key if enabled else cmd_def["disable_command"],
            "params": {},
        }, None

    param = cmd_def["param"]

    # Enums: option name, label or code
    if "values" in cmd_def:
        names = cmd_def["values"]
        name: Optional[str] = None
        if isinstance(value, str):
            text = value.strip().lower()
            if text in names:
                name = text
            else:
                name = _voltronic_option_labels(key).get(text)
            if name is None:
                try:
                    value = int(text, 10)
                except ValueError:
                    pass
        if name is None and isinstance(value, (int, float)) and not isinstance(value, bool):
            for candidate, code in names.items():
                if code == value:
                    name = candidate
                    break
        if name is None:
            options = ", ".join(f"{n} ({c})" for n, c in names.items())
            return None, f"Invalid value {value!r}. Must be one of: {options}"
        reason = (cmd_def.get("option_locked") or {}).get(name)
        if reason:
            return None, reason
        return {"value": name, "command_type": key, "params": {param: names[name]}}, None

    # Numbers
    if isinstance(value, bool):
        return None, f"Value {value!r} is not a number"
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None, f"Value {value!r} is not a number"
    if not isinstance(value, (int, float)) or value != value:
        return None, f"Value {value!r} is not a number"
    if cmd_def["param_type"] == "int":
        if int(value) != value:
            return None, f"Value {value} must be a whole number"
        value = int(value)
    else:
        if abs(value * 10 - round(value * 10)) > 1e-6:
            return None, f"Value {value} must be a multiple of 0.1"
        value = round(float(value), 1)
    if value < cmd_def["min_value"]:
        return None, f"Value {value} below minimum {cmd_def['min_value']}"
    if value > cmd_def["max_value"]:
        return None, f"Value {value} exceeds maximum {cmd_def['max_value']}"
    return {"value": value, "command_type": key, "params": {param: value}}, None


DEVICE_COMMANDS: Dict[str, Dict[str, Dict[str, Any]]] = {
    "inverter": INVERTER_COMMANDS,
    "battery": BATTERY_COMMANDS,
    "meter": METER_COMMANDS,
    "datalogger": DATALOGGER_COMMANDS,
}


def get_command_definition(
    device_type: str,
    command_type: str,
) -> Optional[Dict[str, Any]]:
    """
    Get command definition for a device type and command.

    Args:
        device_type: Type of device (inverter, battery, meter)
        command_type: Command name

    Returns:
        Command definition dict or None if not found
    """
    device_commands = DEVICE_COMMANDS.get(device_type.lower(), {})
    return device_commands.get(command_type)


def get_available_commands(device_type: str) -> List[str]:
    """
    Get list of available commands for a device type.

    Args:
        device_type: Type of device

    Returns:
        List of command names
    """
    return list(DEVICE_COMMANDS.get(device_type.lower(), {}).keys())


def validate_command_params(
    command_def: Dict[str, Any],
    params: Dict[str, Any],
) -> tuple[bool, Optional[str]]:
    """
    Validate command parameters against definition.

    Args:
        command_def: Command definition
        params: Parameters to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    # Fixed value commands don't need params
    if "fixed_value" in command_def:
        return True, None

    # Check for required parameter
    if "param" in command_def:
        param_name = command_def["param"]
        if param_name not in params:
            return False, f"Missing required parameter: {param_name}"

        value = params[param_name]

        # Validate enum values
        if "values" in command_def:
            if value not in command_def["values"]:
                valid_values = list(command_def["values"].keys())
                return False, f"Invalid value '{value}'. Must be one of: {valid_values}"

        # Validate numeric range
        if "min_value" in command_def and "max_value" in command_def:
            try:
                num_value = float(value)
                if num_value < command_def["min_value"] or num_value > command_def["max_value"]:
                    return False, (
                        f"Value {num_value} out of range "
                        f"[{command_def['min_value']}, {command_def['max_value']}]"
                    )
            except (ValueError, TypeError):
                return False, f"Parameter '{param_name}' must be numeric"

    # Check for multi-parameter commands
    if "params" in command_def:
        for param_name in command_def["params"]:
            if param_name not in params:
                return False, f"Missing required parameter: {param_name}"

    return True, None
