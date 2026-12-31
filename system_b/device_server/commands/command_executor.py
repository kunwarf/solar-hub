"""
Command executor for Modbus devices.

Executes commands by translating them to Modbus register write operations.
"""
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING
from uuid import UUID

from .command_definitions import (
    DEVICE_COMMANDS,
    get_command_definition,
    validate_command_params,
)

if TYPE_CHECKING:
    from ..devices.device_manager import DeviceManager
    from ..devices.adapter_factory import TCPModbusAdapter

logger = logging.getLogger(__name__)


# Address ranges that must never be read or written, per protocol.
# Senergy 0x3060-0x307F holds the vendor Wi-Fi dongle's SSID and plaintext
# password; it must not reach our logs or database.
FORBIDDEN_ADDRESS_RANGES: Dict[str, Tuple[Tuple[int, int, str], ...]] = {
    "senergy": ((0x3060, 0x307F, "Wi-Fi credentials of the vendor dongle"),),
}

# Largest FC16 write we send in one request (Modbus allows 123 registers).
_MAX_WRITE_WORDS = 120

# Per-setting outcome of update_settings (CommandResult.results[key]["status"]).
STATUS_SAVED = "saved"                  # on the inverter and confirmed by read-back
STATUS_REJECTED = "rejected"            # invalid, read-only, refused or not kept
STATUS_NOT_CONFIRMED = "not_confirmed"  # written, but the read-back failed
STATUS_NOT_WRITTEN = "not_written"      # valid, but the request was aborted
STATUS_ROLLED_BACK = "rolled_back"      # written, then restored to the old value


_KNOWN_READABLE_SPANS: Dict[str, List[Tuple[int, int]]] = {}


def known_readable_spans(protocol_id: Optional[str]) -> List[Tuple[int, int]]:
    """
    Address ranges of a protocol that are known to be readable in one request
    even though not every address in them is in the register map: the vetted
    settings chunks in register_chunks/<protocol>_chunks.json (Powdrive:
    99-191, read as one block by query_settings since the chunk file exists).
    """
    key = (protocol_id or "").lower()
    if key not in _KNOWN_READABLE_SPANS:
        spans: List[Tuple[int, int]] = []
        path = Path(__file__).parent.parent / "register_chunks" / f"{key}_chunks.json"
        if key and path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for chunk in json.load(f).get("chunks", []):
                        start, count = int(chunk["start_address"]), int(chunk["count"])
                        if not forbidden_address_reason(key, start, count):
                            spans.append((start, start + count - 1))
            except (OSError, ValueError, KeyError, TypeError) as e:
                # Not fatal: without the spans the same registers are read
                # with more, smaller requests.
                logger.error("[COMMAND_EXECUTOR] Cannot use chunk file %s: %s", path.name, e)
                spans = []
        _KNOWN_READABLE_SPANS[key] = spans
    return _KNOWN_READABLE_SPANS[key]


def forbidden_address_reason(protocol_id: Optional[str], start: int, count: int) -> Optional[str]:
    """Why [start, start+count) must not be accessed for this protocol, or None."""
    for low, high, what in FORBIDDEN_ADDRESS_RANGES.get((protocol_id or "").lower(), ()):
        if start <= high and start + count - 1 >= low:
            return f"0x{low:04X}-0x{high:04X} is never accessed ({what})"
    return None


@dataclass
class CommandResult:
    """Result of command execution."""
    success: bool
    command_type: str
    device_id: UUID
    register: Optional[int] = None
    value: Optional[int] = None
    values: Optional[List[int]] = None
    settings: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    executed_at: datetime = None
    # update_settings: {setting id: {status, requested, value, previous, changed, error}}
    results: Optional[Dict[str, Dict[str, Any]]] = None
    # query_settings: {setting id: reason} for settings that are shown but not writable
    read_only: Optional[Dict[str, str]] = None
    # query_settings: {setting id: reason} for settings that could not be read
    errors: Optional[Dict[str, str]] = None
    # Requests sent to the device: {"reads": n, "writes": n}
    traffic: Optional[Dict[str, int]] = None

    def __post_init__(self):
        if self.executed_at is None:
            self.executed_at = datetime.now(timezone.utc)

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "success": self.success,
            "command_type": self.command_type,
            "device_id": str(self.device_id),
            "register": self.register,
            "value": self.value,
            "values": self.values,
            "settings": self.settings,
            "error": self.error,
            "executed_at": self.executed_at.isoformat(),
            "results": self.results,
            "read_only": self.read_only,
            "errors": self.errors,
            "traffic": self.traffic,
        }


class ModbusCommandExecutor:
    """
    Executes commands on devices via Modbus write operations.

    Translates high-level commands (e.g., "set_power_limit") to
    Modbus register writes using command definitions.
    """

    def __init__(self, device_manager: "DeviceManager", device_registry_client=None):
        """
        Initialize the command executor.

        Args:
            device_manager: Device manager for accessing device adapters
            device_registry_client: Optional device registry client for UUID to serial mapping
        """
        self.device_manager = device_manager
        self.device_registry_client = device_registry_client

    async def _resolve_device(self, device_id: UUID):
        """
        Resolve device by UUID.

        First tries direct UUID lookup in device_manager.
        If not found, queries device registry to get serial number,
        then looks up by serial number.

        Args:
            device_id: Device UUID (could be from System A or device_server)

        Returns:
            Tuple of (device_state, error_message)
        """
        # Try direct UUID lookup first (for device_server's own UUIDs)
        device_state = self.device_manager.get_device(device_id)
        if device_state:
            logger.debug(f"[COMMAND_EXECUTOR] Device found by UUID: {device_id}")
            return device_state, None

        # Device not found by UUID - try looking up by serial from device registry
        if not self.device_registry_client:
            error_msg = f"Device {device_id} not found and no device registry available"
            logger.warning(f"[COMMAND_EXECUTOR] {error_msg}")
            return None, error_msg

        logger.info(f"[COMMAND_EXECUTOR] Device {device_id} not found by UUID, querying device registry...")

        try:
            # Query device registry to get serial number from UUID
            from sqlalchemy import text
            async with self.device_registry_client._session_factory() as session:
                result = await session.execute(
                    text("SELECT serial_number FROM device_registry WHERE device_id = :device_id"),
                    {"device_id": str(device_id)}
                )
                row = result.fetchone()

                if not row:
                    error_msg = f"Device {device_id} not found in device registry"
                    logger.warning(f"[COMMAND_EXECUTOR] {error_msg}")
                    return None, error_msg

                serial_number = row[0]
                logger.info(f"[COMMAND_EXECUTOR] Found data logger serial {serial_number} for device {device_id}")

                # Log what devices are currently in DeviceManager
                all_devices = list(self.device_manager._devices.values())
                logger.info(
                    f"[COMMAND_EXECUTOR] DeviceManager has {len(all_devices)} devices: " +
                    ", ".join([f"{d.serial_number} ({d.device_type})" for d in all_devices[:5]])
                )

                # Try lookup by data logger serial first
                device_state = self.device_manager.get_device_by_serial(serial_number)
                if device_state:
                    logger.info(
                        f"[COMMAND_EXECUTOR] Device found by data logger serial: {serial_number} "
                        f"(internal ID: {device_state.device_id})"
                    )
                    return device_state, None

                # Data logger serial didn't work, try inverter serial from metadata
                logger.info(f"[COMMAND_EXECUTOR] Device not found by data logger serial, checking inverter serial...")
                result2 = await session.execute(
                    text("SELECT metadata->>'inverter_serial' FROM device_registry WHERE device_id = :device_id"),
                    {"device_id": str(device_id)}
                )
                row2 = result2.fetchone()

                if row2:
                    inverter_serial = row2[0]
                    logger.info(f"[COMMAND_EXECUTOR] Metadata query returned: {inverter_serial}")

                    if inverter_serial:
                        logger.info(f"[COMMAND_EXECUTOR] Found inverter serial {inverter_serial} in metadata, looking up device...")

                        device_state = self.device_manager.get_device_by_serial(inverter_serial)
                        if device_state:
                            logger.info(
                                f"[COMMAND_EXECUTOR] ✓ Device found by inverter serial: {inverter_serial} "
                                f"(internal ID: {device_state.device_id})"
                            )
                            return device_state, None
                        else:
                            logger.warning(
                                f"[COMMAND_EXECUTOR] Inverter serial {inverter_serial} found in metadata "
                                f"but device not found in DeviceManager"
                            )
                    else:
                        logger.warning(f"[COMMAND_EXECUTOR] Metadata query returned None - inverter_serial not set in metadata")
                else:
                    logger.warning(f"[COMMAND_EXECUTOR] No metadata row found for device {device_id}")

                # Fallback: if we have exactly one device connected, use it
                all_devices = list(self.device_manager._devices.values())
                if len(all_devices) == 1:
                    device_state = all_devices[0]
                    logger.info(
                        f"[COMMAND_EXECUTOR] Using fallback: only one device connected "
                        f"(serial={device_state.serial_number}, internal_id={device_state.device_id})"
                    )
                    return device_state, None

                # Neither serial worked and no single-device fallback
                error_msg = (
                    f"Device with data logger serial {serial_number} is registered but not connected. "
                    f"Metadata doesn't have inverter_serial and {len(all_devices)} devices are connected. "
                    f"Ensure the device is powered on and connected to the network."
                )
                logger.warning(f"[COMMAND_EXECUTOR] {error_msg}")
                return None, error_msg

        except Exception as e:
            error_msg = f"Error resolving device {device_id}: {str(e)}"
            logger.error(f"[COMMAND_EXECUTOR] {error_msg}", exc_info=True)
            return None, error_msg

    async def _execute_on_device(
        self,
        device_state,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> CommandResult:
        """
        Execute a command on a resolved device.

        Args:
            device_state: Resolved device state from DeviceManager
            command_type: Type of command to execute
            params: Command parameters

        Returns:
            CommandResult with execution status
        """
        params = params or {}

        try:
            logger.info(
                f"[COMMAND_EXECUTOR] Executing on device: "
                f"serial={device_state.serial_number}, type={device_state.device_type}, "
                f"command={command_type}, params={params}"
            )

            # Get adapter using the device_server's internal device ID
            adapter = self.device_manager.get_adapter(device_state.device_id)
            if not adapter:
                error_msg = f"No adapter for device: {device_state.serial_number}"
                logger.error(f"[COMMAND_EXECUTOR] {error_msg}")
                return CommandResult(
                    success=False,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    error=error_msg,
                )

            # ---------------------------------------------------------------
            # Voltronic serial-command path
            # ---------------------------------------------------------------
            # Voltronic inverters use ASCII serial commands (POP01, MCHGC040 …)
            # not Modbus register writes.  Detect by adapter class + protocol_id.
            from ..devices.adapter_factory import TCPCommandAdapter
            protocol_id = getattr(device_state, "protocol_id", "") or ""
            if isinstance(adapter, TCPCommandAdapter) and "voltronic" in protocol_id.lower():
                logger.info(
                    "[COMMAND_EXECUTOR] Routing to Voltronic serial command handler "
                    "(protocol=%s)", protocol_id
                )
                result = await adapter.execute_voltronic_command(command_type, params)
                if command_type in ("query_settings", "update_settings"):
                    settings = result.get("settings")
                    return CommandResult(
                        success=result["success"],
                        command_type=command_type,
                        device_id=device_state.device_id,
                        values=list(settings.values()) if settings is not None else None,
                        settings=settings,
                        error=result.get("error"),
                        results=result.get("results"),
                        read_only=result.get("read_only"),
                        errors=result.get("errors"),
                    )
                if result["success"]:
                    return CommandResult(
                        success=True,
                        command_type=command_type,
                        device_id=device_state.device_id,
                        settings={"command_sent": result.get("command"),
                                  "response": result.get("response")},
                    )
                else:
                    return CommandResult(
                        success=False,
                        command_type=command_type,
                        device_id=device_state.device_id,
                        error=result.get("error"),
                    )

            # Get device type
            device_type = device_state.device_type
            if hasattr(device_type, 'value'):
                device_type = device_type.value

            logger.info(f"[COMMAND_EXECUTOR] Looking up command definition for device_type={device_type}")

            # Get command definition
            cmd_def = get_command_definition(device_type, command_type)
            if not cmd_def:
                available = list(DEVICE_COMMANDS.get(device_type, {}).keys())
                error_msg = f"Unknown command '{command_type}' for {device_type}. Available: {available}"
                logger.error(f"[COMMAND_EXECUTOR] {error_msg}")
                return CommandResult(
                    success=False,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    error=error_msg,
                )

            logger.info(f"[COMMAND_EXECUTOR] Command definition found: register={cmd_def.get('register')}")

            # Handle read operations (query commands)
            if cmd_def.get("operation") == "read":
                logger.info(f"[COMMAND_EXECUTOR] Executing read operation for {command_type}")
                settings = {}

                for reg_def in cmd_def.get("registers", []):
                    try:
                        address = reg_def["address"]
                        name = reg_def["name"]
                        scale = reg_def.get("scale", 1)

                        # Read single register
                        values = await adapter._read_holding_regs(address, 1)
                        if values and len(values) > 0:
                            raw_value = values[0]
                            scaled_value = raw_value * scale
                            settings[name] = scaled_value
                            logger.info(
                                f"[COMMAND_EXECUTOR] Read {name} from register {address}: "
                                f"raw={raw_value}, scaled={scaled_value}"
                            )
                        else:
                            logger.warning(f"[COMMAND_EXECUTOR] Failed to read register {address}")
                            settings[name] = None
                    except Exception as e:
                        logger.error(f"[COMMAND_EXECUTOR] Error reading register {reg_def['address']}: {e}")
                        settings[reg_def["name"]] = None

                logger.info(f"[COMMAND_EXECUTOR] ✓ Successfully queried settings: {settings}")
                return CommandResult(
                    success=True,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    values=list(settings.values()),
                    error=None,
                )

            # Diagnostic raw scan (read-only): see "scan_registers" definition.
            if cmd_def.get("operation") == "scan_range":
                return await self._scan_ranges(adapter, device_state, command_type, cmd_def, params)

            # Handle read_all_configurable operations (query ALL RW registers)
            if cmd_def.get("operation") == "read_all_configurable":
                return await self._query_settings(adapter, device_state, command_type, cmd_def, params)

            # Handle read_modify_write operations (update_settings)
            if cmd_def.get("operation") == "read_modify_write":
                return await self._update_settings(adapter, device_state, command_type, params)

            # Validate parameters
            is_valid, error_msg = validate_command_params(cmd_def, params)
            if not is_valid:
                logger.error(f"[COMMAND_EXECUTOR] Parameter validation failed: {error_msg}")
                return CommandResult(
                    success=False,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    error=error_msg,
                )

            logger.info(f"[COMMAND_EXECUTOR] Parameters validated successfully")

            # Encode value(s)
            register = cmd_def["register"]

            if "fixed_value" in cmd_def:
                # Fixed value command (e.g., restart)
                value = cmd_def["fixed_value"]
                logger.info(
                    f"[COMMAND_EXECUTOR] Writing fixed value to Modbus: "
                    f"device={device_state.device_id}, register={register}, value={value}"
                )
                await adapter.write_register(register, value)
                logger.info(
                    f"[COMMAND_EXECUTOR] ✓ Successfully executed {command_type} on device {device_state.device_id}: "
                    f"wrote value={value} to register={register}"
                )
                return CommandResult(
                    success=True,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    register=register,
                    value=value,
                )

            elif "values" in cmd_def:
                # Enum value command (e.g., set_mode)
                param_name = cmd_def["param"]
                param_value = params[param_name]
                value = cmd_def["values"][param_value]
                logger.info(
                    f"[COMMAND_EXECUTOR] Writing enum value to Modbus: "
                    f"device={device_state.device_id}, register={register}, {param_name}={param_value} (raw={value})"
                )
                await adapter.write_register(register, value)
                logger.info(
                    f"[COMMAND_EXECUTOR] ✓ Successfully executed {command_type} on device {device_state.device_id}: "
                    f"set {param_name}={param_value} (register {register}={value})"
                )
                return CommandResult(
                    success=True,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    register=register,
                    value=value,
                )

            elif "params" in cmd_def:
                # Multi-value command (e.g., set_soc_limits)
                values = []
                for param_name in cmd_def["params"]:
                    val = params[param_name]
                    if "scale" in cmd_def:
                        val = int(val * cmd_def["scale"])
                    else:
                        val = int(val)
                    values.append(val)

                logger.info(
                    f"[COMMAND_EXECUTOR] Writing multiple values to Modbus: "
                    f"device={device_state.device_id}, register={register}, values={values}, params={params}"
                )
                await adapter.write_registers(register, values)
                logger.info(
                    f"[COMMAND_EXECUTOR] ✓ Successfully executed {command_type} on device {device_state.device_id}: "
                    f"wrote {values} to registers starting at {register}"
                )
                return CommandResult(
                    success=True,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    register=register,
                    values=values,
                )

            else:
                # Single scaled value command (e.g., set_power_limit)
                param_name = cmd_def["param"]
                raw_value = params[param_name]

                if "scale" in cmd_def:
                    value = int(float(raw_value) * cmd_def["scale"])
                else:
                    value = int(raw_value)

                logger.info(
                    f"[COMMAND_EXECUTOR] Writing scaled value to Modbus: "
                    f"device={device_state.device_id}, register={register}, "
                    f"{param_name}={raw_value} (scaled={value})"
                )
                await adapter.write_register(register, value)
                logger.info(
                    f"[COMMAND_EXECUTOR] ✓ Successfully executed {command_type} on device {device_state.device_id}: "
                    f"set {param_name}={raw_value} (register {register}={value})"
                )
                return CommandResult(
                    success=True,
                    command_type=command_type,
                    device_id=device_state.device_id,
                    register=register,
                    value=value,
                )

        except Exception as e:
            logger.error(
                f"[COMMAND_EXECUTOR] ✗ Command execution failed: {e}",
                exc_info=True
            )
            return CommandResult(
                success=False,
                command_type=command_type,
                device_id=device_state.device_id,
                error=str(e),
            )

    # ------------------------------------------------------------------
    # Settings (query_settings / update_settings)
    # ------------------------------------------------------------------

    @staticmethod
    def _tidy(value: Any) -> Any:
        """Remove float noise from a decoded value (52.800000000000004 -> 52.8)."""
        if isinstance(value, float):
            value = round(value, 6)
            if value.is_integer():
                return int(value)
        return value

    @staticmethod
    def _setting_registers(adapter, protocol_id: Optional[str]) -> Dict[str, Dict[str, Any]]:
        """
        Register map entries that are settings: writable ones plus those
        marked "locked" (shown, but refused on write).
        """
        settings: Dict[str, Dict[str, Any]] = {}
        for reg in getattr(adapter, "regs", None) or []:
            reg_id = reg.get("id")
            if not reg_id:
                continue
            if reg.get("rw") not in ("RW", "RW/RO") and not reg.get("locked"):
                continue
            try:
                addr, size = int(reg["addr"]), max(1, int(reg.get("size", 1)))
            except (KeyError, TypeError, ValueError):
                continue
            if forbidden_address_reason(protocol_id, addr, size):
                continue
            settings[reg_id] = reg
        return settings

    async def _read_setting_words(
        self,
        adapter,
        regs: List[Dict[str, Any]],
        traffic: Dict[str, int],
        protocol_id: Optional[str] = None,
    ) -> Tuple[Dict[str, List[int]], Dict[str, str]]:
        """
        Read the raw words of the given registers with as few requests as
        possible, using the adapter's read plan (contiguous groups that never
        cross an address missing from the register map).

        A group that fails is retried one register at a time, so one
        unreadable register does not hide its neighbours.

        Returns:
            (words, errors): ``words[id]`` is the list of raw words,
            ``errors[id]`` the reason a register could not be read.
        """
        words: Dict[str, List[int]] = {}
        errors: Dict[str, str] = {}
        planned = set()

        for chunk in adapter._build_read_plan(regs, known_readable_spans(protocol_id)):
            entries = chunk["registers"]
            planned.update(e["reg"]["id"] for e in entries)
            chunk_words: Optional[List[int]] = None
            try:
                traffic["reads"] += 1
                chunk_words = await adapter._read_holding_regs(chunk["start"], chunk["count"])
            except Exception as exc:
                spans = {(e["addr"], e["size"]) for e in entries}
                if len(spans) == 1:
                    for e in entries:
                        errors[e["reg"]["id"]] = f"Read failed: {exc}"
                    continue
                logger.warning(
                    "[COMMAND_EXECUTOR] Settings read %d+%d failed (%s); reading its "
                    "%d registers one by one", chunk["start"], chunk["count"], exc, len(spans),
                )

            if chunk_words is not None:
                for e in entries:
                    offset = e["addr"] - chunk["start"]
                    part = chunk_words[offset:offset + e["size"]]
                    if len(part) == e["size"]:
                        words[e["reg"]["id"]] = [int(w) for w in part]
                    else:
                        errors[e["reg"]["id"]] = "Read failed: short response"
                continue

            single: Dict[Tuple[int, int], Any] = {}
            for e in entries:
                span = (e["addr"], e["size"])
                if span not in single:
                    try:
                        traffic["reads"] += 1
                        got = await adapter._read_holding_regs(e["addr"], e["size"])
                        single[span] = [int(w) for w in got] if got and len(got) >= e["size"] else None
                    except Exception as exc:
                        single[span] = exc
                got = single[span]
                if isinstance(got, list):
                    words[e["reg"]["id"]] = got[:e["size"]]
                else:
                    errors[e["reg"]["id"]] = f"Read failed: {got or 'short response'}"

        for reg in regs:
            if reg["id"] not in planned:
                errors[reg["id"]] = "Register is not readable (not a holding register)"
        return words, errors

    async def _query_settings(self, adapter, device_state, command_type, cmd_def, params) -> CommandResult:
        """
        query_settings: read the settings of a Modbus device.

        params.setting_keys (optional list of setting ids) limits the read to
        those settings; only the register groups that contain them are read.
        Values are decoded exactly as the poll decodes them (scaled numbers,
        decimal HHMM for times, the field value for bit-fields, the full
        number for 32-bit registers).
        """
        protocol_id = getattr(device_state, "protocol_id", None)
        traffic = {"reads": 0, "writes": 0}

        def result(success: bool, **kw) -> CommandResult:
            return CommandResult(success=success, command_type=command_type,
                                 device_id=device_state.device_id, traffic=traffic, **kw)

        if not getattr(adapter, "regs", None):
            # No register map for this protocol: read the legacy register list.
            logger.warning("[COMMAND_EXECUTOR] No register map found, using legacy registers")
            settings: Dict[str, Any] = {}
            errors: Dict[str, str] = {}
            legacy_registers = cmd_def.get("registers", []) or []
            for reg_def in legacy_registers:
                name = reg_def["name"]
                try:
                    traffic["reads"] += 1
                    values = await adapter._read_holding_regs(reg_def["address"], 1)
                    if values:
                        settings[name] = values[0] * reg_def.get("scale", 1)
                    else:
                        errors[name] = "Read failed: empty response"
                except Exception as e:
                    errors[name] = f"Read failed: {e}"
            if legacy_registers and not settings:
                return result(False, errors=errors, error=(
                    f"Read failed on all {len(legacy_registers)} legacy "
                    "registers (Modbus timeout or device offline)"
                ))
            return result(True, values=list(settings.values()), settings=settings, errors=errors)

        setting_regs = self._setting_registers(adapter, protocol_id)
        errors = {}
        requested_keys = params.get("setting_keys") if params else None
        if requested_keys:
            wanted = [setting_regs[k] for k in dict.fromkeys(requested_keys) if k in setting_regs]
            for key in requested_keys:
                if key not in setting_regs:
                    errors[key] = f"Unknown setting '{key}'"
        else:
            wanted = list(setting_regs.values())
        logger.info(
            "[COMMAND_EXECUTOR] query_settings: %d of %d settings requested",
            len(wanted), len(setting_regs),
        )

        words, read_errors = await self._read_setting_words(adapter, wanted, traffic, protocol_id)
        errors.update(read_errors)

        settings = {}
        for reg in wanted:
            if reg["id"] in words:
                try:
                    settings[reg["id"]] = self._tidy(adapter._decode_words(reg, words[reg["id"]]))
                except Exception as e:
                    errors[reg["id"]] = f"Decode failed: {e}"
        read_only = {reg["id"]: reg["locked"] for reg in wanted if reg.get("locked")}

        if wanted and not settings:
            # Every read failed: a transport failure (Modbus timeout, RS485
            # collision, adapter offline mid-command).  Reporting success here
            # would render a blank settings page that looks like "no settings".
            logger.warning(
                "[COMMAND_EXECUTOR] Read failed on all %d settings for protocol=%s",
                len(wanted), protocol_id,
            )
            return result(False, errors=errors, read_only=read_only, error=(
                f"Read failed on all {len(wanted)} writable "
                f"registers for protocol {protocol_id} (Modbus timeout "
                "or device offline)"
            ))
        if requested_keys and not wanted:
            return result(False, errors=errors, error="None of the requested settings exist")

        logger.info(
            "[COMMAND_EXECUTOR] ✓ Queried %d settings in %d read(s), %d unreadable",
            len(settings), traffic["reads"], len(errors),
        )
        return result(True, values=list(settings.values()), settings=settings,
                      read_only=read_only, errors=errors)

    async def _setting_limit(self, adapter, limit_id: str, traffic: Dict[str, int]) -> Tuple[Optional[float], Optional[str]]:
        """
        Value of the register a setting's maximum is taken from (map key
        "max_from", e.g. the inverter's rated power).  Read once per
        connection: these are nameplate values.
        """
        cache = adapter.__dict__.setdefault("_setting_limits", {})
        if limit_id in cache:
            return cache[limit_id], None
        reg = next((r for r in adapter.regs if r.get("id") == limit_id), None)
        if reg is None:
            return None, f"limit register '{limit_id}' is not in the register map"
        words, errors = await self._read_setting_words(adapter, [reg], traffic)
        if limit_id in errors:
            return None, f"could not read {limit_id} ({errors[limit_id]})"
        limit = adapter._decode_words(reg, words[limit_id])
        if not isinstance(limit, (int, float)) or limit <= 0:
            return None, f"{limit_id} reads {limit!r}"
        cache[limit_id] = limit
        return limit, None

    async def _update_settings(self, adapter, device_state, command_type, params) -> CommandResult:
        """
        update_settings: change several settings of a Modbus device.

        params.settings = {setting id: value}.  Values may be bools, numbers,
        numeric strings or enum labels.

        1. Validate every entry.  If one is invalid, read-only or unknown,
           nothing is written.
        2. One grouped read of the current values.
        3. Skip values the device already has; merge bit-fields into their
           register (read-modify-write); write each run of adjacent changed
           registers with one FC16 (32-bit values: both words together).
        4. One grouped read-back and compare.
        5. If the device refused or did not keep a value, write the old
           values back and say so.

        The command succeeds only if every setting ends as "saved".
        """
        from ..registers import metadata_from_definition

        protocol_id = getattr(device_state, "protocol_id", None)
        traffic = {"reads": 0, "writes": 0}
        results: Dict[str, Dict[str, Any]] = {}

        def finish(error: Optional[str] = None) -> CommandResult:
            failed = [k for k, r in results.items() if r["status"] != STATUS_SAVED]
            if failed and not error:
                error = "; ".join(
                    f"{k}: {results[k].get('error') or results[k]['status']}" for k in failed
                )
            saved = {k: r["value"] for k, r in results.items() if r["status"] == STATUS_SAVED}
            if error:
                logger.error("[COMMAND_EXECUTOR] update_settings failed: %s", error)
            else:
                logger.info(
                    "[COMMAND_EXECUTOR] ✓ update_settings: %d saved (%d changed) with %d read(s), %d write(s)",
                    len(saved), sum(1 for r in results.values() if r["changed"]),
                    traffic["reads"], traffic["writes"],
                )
            return CommandResult(
                success=not failed and not error,
                command_type=command_type,
                device_id=device_state.device_id,
                values=list(saved.values()),
                settings=saved,
                error=error,
                results=results,
                traffic=traffic,
            )

        requested = params.get("settings", {})
        if not requested:
            return finish()
        if not isinstance(requested, dict):
            return finish("settings must be an object of {setting id: value}")
        if not getattr(adapter, "regs", None):
            return finish("No register map available for this device")

        all_regs = {r["id"]: r for r in adapter.regs if r.get("id")}
        logger.info("[COMMAND_EXECUTOR] update_settings: %s", list(requested))

        # ---- 1. validate everything; write nothing if anything is wrong ----
        targets: Dict[str, Dict[str, Any]] = {}   # key -> {reg, value}
        for key, value in requested.items():
            entry = {"status": STATUS_REJECTED, "requested": value, "value": None,
                     "previous": None, "changed": False, "error": None}
            results[key] = entry
            reg = all_regs.get(key)
            if reg is None:
                entry["error"] = f"Unknown setting '{key}'"
                continue
            if reg.get("locked"):
                entry["error"] = str(reg["locked"])
                continue
            if reg.get("rw") != "RW":
                entry["error"] = f"'{key}' is read-only"
                continue
            addr, size = int(reg["addr"]), max(1, int(reg.get("size", 1)))
            reason = forbidden_address_reason(protocol_id, addr, size)
            if reason:
                entry["error"] = reason
                continue
            canonical, error = metadata_from_definition(reg).normalize_value(value)
            if error is None and not reg.get("max_from"):
                try:
                    # Can the value be represented at all?  (The real encode
                    # happens after the current values are known.)
                    adapter._encode_words(reg, canonical, [0] if reg.get("mask") is not None else None)
                except ValueError as e:
                    error = str(e)
            if error:
                entry["error"] = error
                continue
            entry["requested"] = canonical
            targets[key] = {"reg": reg, "value": canonical, "addr": addr, "size": size}

        # Two settings that share a register must not contradict each other.
        keys = list(targets)
        for i, first in enumerate(keys):
            for second in keys[i + 1:]:
                a, b = targets[first], targets[second]
                if a["addr"] + a["size"] <= b["addr"] or b["addr"] + b["size"] <= a["addr"]:
                    continue
                mask_a, mask_b = a["reg"].get("mask"), b["reg"].get("mask")
                if mask_a is not None and mask_b is not None:
                    clash = bool(int(mask_a) & int(mask_b))
                elif mask_a is None and mask_b is None:
                    clash = (
                        (a["addr"], a["size"]) != (b["addr"], b["size"])
                        or adapter._encode_words(a["reg"], a["value"])
                        != adapter._encode_words(b["reg"], b["value"])
                    )
                else:
                    clash = True
                if clash:
                    for k, other in ((first, second), (second, first)):
                        results[k]["error"] = (
                            f"Conflicts with '{other}': both write register {targets[k]['addr']}"
                        )

        # Limits that depend on the unit (e.g. rated power).
        for key, target in targets.items():
            limit_id = target["reg"].get("max_from")
            if not limit_id or results[key]["error"]:
                continue
            limit, error = await self._setting_limit(adapter, limit_id, traffic)
            if error:
                results[key]["error"] = f"Cannot validate the maximum: {error}"
            elif target["value"] > limit:
                results[key]["error"] = (
                    f"Value {target['value']} exceeds this inverter's limit {self._tidy(limit)}"
                )
            else:
                try:
                    adapter._encode_words(target["reg"], target["value"])
                except ValueError as e:
                    results[key]["error"] = str(e)

        invalid = [k for k, r in results.items() if r["error"]]
        if invalid:
            for r in results.values():
                if not r["error"]:
                    r["status"] = STATUS_NOT_WRITTEN
                    r["error"] = "Not written: other settings in this request were rejected"
            return finish(
                "Nothing was written. " + "; ".join(f"{k}: {results[k]['error']}" for k in invalid)
            )

        # ---- 2. current values: one grouped read -------------------------
        regs = [t["reg"] for t in targets.values()]
        current, read_errors = await self._read_setting_words(adapter, regs, traffic, protocol_id)
        if read_errors:
            for key, r in results.items():
                r["status"] = STATUS_NOT_WRITTEN
                r["error"] = read_errors.get(key) or "Not written: current values could not be read"
            return finish(
                "Nothing was written: current values could not be read ("
                + "; ".join(f"{k}: {e}" for k, e in read_errors.items()) + ")"
            )

        old_words: Dict[int, int] = {}
        for key, target in targets.items():
            for i, word in enumerate(current[key]):
                old_words[target["addr"] + i] = word
        new_words = dict(old_words)
        atomic_spans: List[Tuple[int, int]] = []   # multi-word registers: never split
        to_write: set = set()

        # ---- 3. encode, skip unchanged, merge bit-fields ------------------
        for key, target in targets.items():
            reg, addr, size = target["reg"], target["addr"], target["size"]
            r = results[key]
            r["previous"] = r["value"] = self._tidy(adapter._decode_words(reg, current[key]))
            r["error"] = None
            mask = reg.get("mask")
            encoded = adapter._encode_words(
                reg, target["value"], [new_words[addr]] if mask is not None else None
            )
            target["words"] = encoded
            if mask is not None:
                unchanged = (encoded[0] & int(mask)) == (old_words[addr] & int(mask))
            else:
                unchanged = encoded == current[key]
            if unchanged:
                r["status"] = STATUS_SAVED
                continue
            r["changed"] = True
            for i, word in enumerate(encoded):
                new_words[addr + i] = word
                to_write.add(addr + i)      # all words of a 32-bit value go together
            if size > 1:
                atomic_spans.append((addr, addr + size - 1))

        if not to_write:
            return finish()

        runs: List[Tuple[int, List[int]]] = []     # (start address, new words)
        for addr in sorted(to_write):
            if runs and runs[-1][0] + len(runs[-1][1]) == addr:
                start, values = runs[-1]
                inside = any(low < addr <= high for low, high in atomic_spans)
                if len(values) < _MAX_WRITE_WORDS or inside:
                    values.append(new_words[addr])
                    continue
            runs.append((addr, [new_words[addr]]))

        def keys_in(run: Tuple[int, List[int]]) -> List[str]:
            low, high = run[0], run[0] + len(run[1]) - 1
            return [k for k, t in targets.items()
                    if results[k]["changed"] and t["addr"] <= high and t["addr"] + t["size"] - 1 >= low]

        async def write_run(start: int, values: List[int]) -> None:
            traffic["writes"] += 1
            if len(values) == 1:
                await adapter.write_register(start, values[0])
            else:
                await adapter.write_registers(start, values)

        written: List[Tuple[int, List[int]]] = []   # acknowledged by the device
        uncertain: List[Tuple[int, List[int]]] = [] # sent, no usable answer
        stop_reason: Optional[str] = None
        for run in runs:
            if stop_reason:
                for k in keys_in(run):
                    results[k].update(status=STATUS_NOT_WRITTEN, error=f"Not written: {stop_reason}")
                continue
            try:
                await write_run(*run)
                written.append(run)
            except Exception as e:
                names = ", ".join(keys_in(run))
                logger.error("[COMMAND_EXECUTOR] Write of %s at %d failed: %s", names, run[0], e)
                if str(e).startswith("Modbus exception: "):
                    for k in keys_in(run):
                        results[k].update(status=STATUS_REJECTED,
                                          error=f"Inverter refused the write ({e})")
                    stop_reason = f"the inverter refused {names}"
                else:
                    uncertain.append(run)
                    for k in keys_in(run):
                        results[k]["error"] = f"Write got no valid answer ({type(e).__name__}: {e})"
                    stop_reason = f"the write of {names} got no valid answer"

        # ---- 4. one grouped read-back, compare ---------------------------
        check_keys = [k for run in written + uncertain for k in keys_in(run)]
        check_keys = list(dict.fromkeys(check_keys))
        seen: Dict[int, int] = {}
        if check_keys:
            after, verify_errors = await self._read_setting_words(
                adapter, [targets[k]["reg"] for k in check_keys], traffic, protocol_id
            )
            for key in check_keys:
                r, target = results[key], targets[key]
                if key in verify_errors:
                    r.update(status=STATUS_NOT_CONFIRMED, value=None,
                             error=(r["error"] or "Written") + f", but the read-back failed ({verify_errors[key]})")
                    continue
                for i, word in enumerate(after[key]):
                    seen[target["addr"] + i] = word
                r["value"] = self._tidy(adapter._decode_words(target["reg"], after[key]))
                mask = target["reg"].get("mask")
                if mask is not None:
                    kept = (after[key][0] & int(mask)) == (target["words"][0] & int(mask))
                else:
                    kept = after[key] == target["words"]
                if kept:
                    r.update(status=STATUS_SAVED, error=None)
                else:
                    r.update(status=STATUS_REJECTED,
                             error=(r["error"] or "Inverter acknowledged the write")
                             + f", but the value read back is {r['value']!r}")

        # ---- 5. atomic intent: undo this command's writes on a refusal ----
        if any(r["status"] == STATUS_REJECTED for r in results.values()):
            for run in written + uncertain:
                start, values = run
                originals = [old_words[start + i] for i in range(len(values))]
                run_keys = keys_in(run)
                confirmed_all = all(start + i in seen for i in range(len(values)))
                if confirmed_all and all(seen[start + i] == originals[i] for i in range(len(values))):
                    continue    # device still holds the old values; nothing to undo
                try:
                    await write_run(start, originals)
                    restored = True
                    logger.warning("[COMMAND_EXECUTOR] Rolled back %s", ", ".join(run_keys))
                except Exception as e:
                    restored = False
                    logger.error("[COMMAND_EXECUTOR] Rollback of %s failed: %s", ", ".join(run_keys), e)
                    rollback_error = f"{type(e).__name__}: {e}"
                for k in run_keys:
                    r = results[k]
                    if restored:
                        if r["status"] in (STATUS_SAVED, STATUS_NOT_CONFIRMED):
                            r.update(status=STATUS_ROLLED_BACK, value=r["previous"],
                                     error="Restored to the previous value because another setting was refused")
                        else:
                            r["value"] = r["previous"]
                            r["error"] += "; the previous value was written back"
                    else:
                        r["rollback_failed"] = True
                        r["error"] = (
                            (r["error"] + "; " if r["error"] else "Saved, but ")
                            + f"restoring the previous value failed ({rollback_error})"
                        )

        return finish()

    _SCAN_BLOCK = 16

    async def _scan_ranges(self, adapter, device_state, command_type, cmd_def, params) -> CommandResult:
        """Read raw holding registers over address ranges (never writes).

        Reads in blocks of 16; a block that fails is retried one register at a
        time so a single unsupported address does not hide its neighbours.
        Unreadable addresses are reported in ``errors``, not as values.
        """
        def fail(msg):
            return CommandResult(success=False, command_type=command_type,
                                 device_id=device_state.device_id, error=msg)

        ranges = params.get(cmd_def.get("param", "ranges"))
        try:
            ranges = [(int(s), int(c)) for s, c in ranges]
        except (TypeError, ValueError):
            return fail("ranges must be a list of [start, count] pairs")
        if any(s < 0 or c < 1 or s + c > 0x10000 for s, c in ranges):
            return fail("each range needs start >= 0, count >= 1, end <= 0xFFFF")
        for s, c in ranges:
            reason = forbidden_address_reason(getattr(device_state, "protocol_id", None), s, c)
            if reason:
                return fail(f"range [{s}, {c}] refused: {reason}")
        total = sum(c for _, c in ranges)
        limit = cmd_def.get("max_registers", 1024)
        if total > limit:
            return fail(f"{total} registers requested; limit is {limit}")
        if not hasattr(adapter, "_read_holding_regs"):
            return fail("device adapter does not support raw register reads")

        values: Dict[str, int] = {}
        errors: Dict[str, str] = {}
        for start, count in ranges:
            for blk in range(start, start + count, self._SCAN_BLOCK):
                n = min(self._SCAN_BLOCK, start + count - blk)
                try:
                    regs = await adapter._read_holding_regs(blk, n)
                    for i, v in enumerate(regs or []):
                        values[f"0x{blk + i:04X}"] = int(v)
                    continue
                except Exception:
                    pass
                for a in range(blk, blk + n):
                    try:
                        regs = await adapter._read_holding_regs(a, 1)
                        if regs:
                            values[f"0x{a:04X}"] = int(regs[0])
                    except Exception as e:  # unsupported address, timeout, ...
                        errors[f"0x{a:04X}"] = str(e)[:80]

        logger.info(
            "[COMMAND_EXECUTOR] scan_registers on %s: %d read, %d unreadable",
            device_state.serial_number, len(values), len(errors),
        )
        return CommandResult(
            success=bool(values),
            command_type=command_type,
            device_id=device_state.device_id,
            settings={"registers": values, "errors": errors},
            error=None if values else "no register could be read",
        )

    async def execute_command(
        self,
        device_id: UUID,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> CommandResult:
        """
        Execute a command on a device (with UUID resolution for backwards compatibility).

        Args:
            device_id: Target device ID (System A's UUID)
            command_type: Type of command to execute
            params: Command parameters

        Returns:
            CommandResult with execution status
        """
        logger.info(
            f"[COMMAND_EXECUTOR] Starting execution with UUID: device={device_id}, "
            f"type={command_type}"
        )

        # Resolve device (handles both device_server UUIDs and System A UUIDs)
        device_state, error_msg = await self._resolve_device(device_id)
        if not device_state:
            logger.error(f"[COMMAND_EXECUTOR] {error_msg}")
            return CommandResult(
                success=False,
                command_type=command_type,
                device_id=device_id,
                error=error_msg,
            )

        # Execute on resolved device
        return await self._execute_on_device(device_state, command_type, params)

    async def read_register(
        self,
        device_id: UUID,
        register: int,
        count: int = 1,
    ) -> Optional[List[int]]:
        """
        Read register value(s) from device.

        Useful for verifying command execution.

        Args:
            device_id: Target device ID
            register: Starting register address
            count: Number of registers to read

        Returns:
            List of register values or None on error
        """
        try:
            adapter = self.device_manager.get_adapter(device_id)
            if not adapter:
                return None

            # Use the adapter's internal read method
            values = await adapter._read_holding_regs(register, count)
            return values

        except Exception as e:
            logger.error(f"Failed to read register {register}: {e}")
            return None

    async def execute(
        self,
        device_id: UUID,
        command_type: str,
        command_params: Dict[str, Any],
        device_serial: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute a command on a device (CommandExecutor protocol).

        This method matches the CommandExecutor protocol expected by
        CommandWorker for queue-based command processing.

        Args:
            device_id: Target device ID (System A's UUID)
            command_type: Type of command to execute
            command_params: Command parameters
            device_serial: Optional device serial for direct lookup (preferred)

        Returns:
            Dictionary with execution result
        """
        # If serial is provided, use it directly (no fallbacks needed!)
        if device_serial:
            logger.info(f"[COMMAND_EXECUTOR] Using device_serial from command: {device_serial}")
            device_state = self.device_manager.get_device_by_serial(device_serial)

            if device_state:
                logger.info(
                    f"[COMMAND_EXECUTOR] ✓ Device found by serial: {device_serial} "
                    f"(type={device_state.device_type}, internal_id={device_state.device_id})"
                )
                result = await self._execute_on_device(device_state, command_type, command_params)
                return result.to_dict()
            else:
                logger.warning(f"[COMMAND_EXECUTOR] Device with serial {device_serial} not found in DeviceManager")
                return CommandResult(
                    success=False,
                    command_type=command_type,
                    device_id=device_id,
                    error=f"Device with serial {device_serial} not connected",
                ).to_dict()

        # Fallback to old UUID resolution (will be removed once System A sends serial)
        result = await self.execute_command(device_id, command_type, command_params)
        return result.to_dict()

    async def execute_and_verify(
        self,
        device_id: UUID,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
        verify_delay: float = 0.5,
    ) -> CommandResult:
        """
        Execute command and verify by reading back the register.

        Args:
            device_id: Target device ID
            command_type: Type of command
            params: Command parameters
            verify_delay: Delay before verification read (seconds)

        Returns:
            CommandResult with verification status
        """
        import asyncio

        # Execute command
        result = await self.execute_command(device_id, command_type, params)

        if not result.success:
            return result

        # Wait for device to process
        await asyncio.sleep(verify_delay)

        # Read back register
        read_values = await self.read_register(
            device_id,
            result.register,
            count=len(result.values) if result.values else 1,
        )

        if read_values is None:
            result.error = "Verification read failed"
            return result

        # Verify value(s)
        if result.values:
            if read_values != result.values:
                result.error = (
                    f"Verification failed: expected {result.values}, "
                    f"got {read_values}"
                )
                result.success = False
        else:
            if read_values[0] != result.value:
                result.error = (
                    f"Verification failed: expected {result.value}, "
                    f"got {read_values[0]}"
                )
                result.success = False

        return result
