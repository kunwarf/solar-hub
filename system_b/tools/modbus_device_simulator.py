"""
Modbus TCP Device Simulator.

Simulates a Modbus TCP device (slave) that:
1. Connects TO the server (like a real data logger)
2. Responds to Modbus READ requests with simulated telemetry
3. Handles Modbus WRITE requests as commands
4. Maintains register state with realistic values

Usage:
    python -m system_b.tools.modbus_device_simulator --server-host localhost --server-port 8502

    # A real inverter family, served from its register map (run from system_b):
    python -m tools.modbus_device_simulator --family powdrive  --server-port 8502
    python -m tools.modbus_device_simulator --family senergy   --server-port 8502
    python -m tools.modbus_device_simulator --family voltronic --server-port 8502

    --family powdrive / senergy: holding registers come from
    register_maps/<family>_registers.json.  Addresses that are not in the map
    answer Modbus exception 2, read-only registers refuse writes, 32-bit values
    occupy two registers, and Powdrive (Deye) accepts writes by FC16 only.
    --family voltronic: a PI30MAX inverter behind the serial bridge framing
    (QPI, QID, QPIRI, QFLAG, QPIGS, QMOD, QPIWS and the setting commands,
    CRC checked, ACK/NAK answers).

    # Or as a module
    from system_b.tools.modbus_device_simulator import ModbusDeviceSimulator
    simulator = ModbusDeviceSimulator(server_host="localhost", server_port=8502)
    await simulator.run()
"""
import asyncio
import json
import logging
import random
import signal
import struct
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


class ModbusDeviceSimulator:
    """
    Simulates a Modbus TCP device that connects to a server.

    Acts as a Modbus slave but initiates the TCP connection
    (like a real data logger connecting to monitoring server).

    Supports:
    - Function 0x03: Read Holding Registers
    - Function 0x04: Read Input Registers
    - Function 0x06: Write Single Register
    - Function 0x10: Write Multiple Registers
    """

    # Register definitions for each device type
    REGISTER_MAPS = {
        "inverter": {
            # Identification registers (read by server to identify device)
            # These match the powdrive protocol definition in protocols.yaml
            "identification": {
                0: {"name": "device_type", "value": 3},  # 3 = Hybrid inverter
                1: {"name": "protocol_version", "value": 1},
                2: {"name": "firmware_version", "value": 100},
                # Serial number registers (3-7, 5 registers, ASCII encoded)
                3: {"name": "serial_1", "ascii": True},
                4: {"name": "serial_2", "ascii": True},
                5: {"name": "serial_3", "ascii": True},
                6: {"name": "serial_4", "ascii": True},
                7: {"name": "serial_5", "ascii": True},
            },
            # Input registers (read-only telemetry) - address 30000+
            "input": {
                30001: {"name": "pv_power", "unit": "W", "min": 0, "max": 12000},
                30002: {"name": "pv_voltage", "unit": "V*10", "min": 0, "max": 6000},
                30003: {"name": "pv_current", "unit": "A*10", "min": 0, "max": 300},
                30004: {"name": "ac_power", "unit": "W", "min": 0, "max": 12000},
                30005: {"name": "ac_voltage", "unit": "V*10", "min": 2100, "max": 2500},
                30006: {"name": "ac_current", "unit": "A*10", "min": 0, "max": 600},
                30007: {"name": "ac_frequency", "unit": "Hz*100", "min": 4950, "max": 5050},
                30008: {"name": "temperature", "unit": "C*10", "min": 200, "max": 650},
                30009: {"name": "efficiency", "unit": "%*10", "min": 900, "max": 990},
                30010: {"name": "energy_today", "unit": "Wh", "min": 0, "max": 100000},
                30011: {"name": "energy_total_hi", "unit": "kWh*10 (high)", "min": 0, "max": 65535},
                30012: {"name": "energy_total_lo", "unit": "kWh*10 (low)", "min": 0, "max": 65535},
                # Serial number (ASCII)
                30100: {"name": "serial_1", "unit": "ASCII", "fixed": True},
                30101: {"name": "serial_2", "unit": "ASCII", "fixed": True},
                30102: {"name": "serial_3", "unit": "ASCII", "fixed": True},
                30103: {"name": "serial_4", "unit": "ASCII", "fixed": True},
                30104: {"name": "serial_5", "unit": "ASCII", "fixed": True},
                30105: {"name": "serial_6", "unit": "ASCII", "fixed": True},
                30106: {"name": "serial_7", "unit": "ASCII", "fixed": True},
                30107: {"name": "serial_8", "unit": "ASCII", "fixed": True},
            },
            # Holding registers (read/write - commands) - address 40000+
            "holding": {
                40001: {"name": "power_limit", "unit": "%*10", "default": 1000},
                40002: {"name": "operating_mode", "unit": "enum", "default": 0},
                40003: {"name": "reactive_power", "unit": "%*10", "default": 0},
                40010: {"name": "restart_cmd", "unit": "bool", "default": 0},
            },
        },
        "battery": {
            # Identification registers for battery (not used for Modbus probing,
            # but included for consistency)
            "identification": {
                0: {"name": "device_type", "value": 10},  # Battery type
                10: {"name": "serial_1", "ascii": True},
                11: {"name": "serial_2", "ascii": True},
                12: {"name": "serial_3", "ascii": True},
                13: {"name": "serial_4", "ascii": True},
            },
            "input": {
                30001: {"name": "soc", "unit": "%*10", "min": 100, "max": 1000},
                30002: {"name": "soh", "unit": "%*10", "min": 800, "max": 1000},
                30003: {"name": "voltage", "unit": "V*10", "min": 450, "max": 580},
                30004: {"name": "current", "unit": "A*10", "min": -1000, "max": 1000},
                30005: {"name": "power", "unit": "W", "min": -5000, "max": 5000},
                30006: {"name": "temperature", "unit": "C*10", "min": 150, "max": 450},
                30007: {"name": "charge_energy_hi", "unit": "Wh (high)", "min": 0, "max": 65535},
                30008: {"name": "charge_energy_lo", "unit": "Wh (low)", "min": 0, "max": 65535},
                30009: {"name": "discharge_energy_hi", "unit": "Wh (high)", "min": 0, "max": 65535},
                30010: {"name": "discharge_energy_lo", "unit": "Wh (low)", "min": 0, "max": 65535},
                30011: {"name": "cycles", "unit": "count", "min": 0, "max": 6000},
                # Serial number
                30100: {"name": "serial_1", "unit": "ASCII", "fixed": True},
                30101: {"name": "serial_2", "unit": "ASCII", "fixed": True},
                30102: {"name": "serial_3", "unit": "ASCII", "fixed": True},
                30103: {"name": "serial_4", "unit": "ASCII", "fixed": True},
            },
            "holding": {
                40100: {"name": "charge_limit", "unit": "A*10", "default": 500},
                40101: {"name": "discharge_limit", "unit": "A*10", "default": 500},
                40102: {"name": "min_soc", "unit": "%", "default": 10},
                40103: {"name": "max_soc", "unit": "%", "default": 100},
                40104: {"name": "force_charge", "unit": "bool", "default": 0},
                40105: {"name": "force_discharge", "unit": "bool", "default": 0},
            },
        },
        "meter": {
            # Identification registers - matches iammeter protocol
            # register 9, expected values [1, 2, 3, 4]
            "identification": {
                9: {"name": "model_type", "value": 1},  # 1 = WEM3080
                56: {"name": "serial_1", "ascii": True},
                57: {"name": "serial_2", "ascii": True},
                58: {"name": "serial_3", "ascii": True},
                59: {"name": "serial_4", "ascii": True},
                60: {"name": "serial_5", "ascii": True},
                61: {"name": "serial_6", "ascii": True},
                62: {"name": "serial_7", "ascii": True},
                63: {"name": "serial_8", "ascii": True},
            },
            "input": {
                30001: {"name": "grid_power", "unit": "W", "min": -10000, "max": 10000},
                30002: {"name": "grid_voltage", "unit": "V*10", "min": 2100, "max": 2500},
                30003: {"name": "grid_current", "unit": "A*10", "min": 0, "max": 600},
                30004: {"name": "grid_frequency", "unit": "Hz*100", "min": 4950, "max": 5050},
                30005: {"name": "import_energy_hi", "unit": "Wh (high)", "min": 0, "max": 65535},
                30006: {"name": "import_energy_lo", "unit": "Wh (low)", "min": 0, "max": 65535},
                30007: {"name": "export_energy_hi", "unit": "Wh (high)", "min": 0, "max": 65535},
                30008: {"name": "export_energy_lo", "unit": "Wh (low)", "min": 0, "max": 65535},
                30009: {"name": "power_factor", "unit": "*1000", "min": 800, "max": 1000},
                # Serial number
                30100: {"name": "serial_1", "unit": "ASCII", "fixed": True},
                30101: {"name": "serial_2", "unit": "ASCII", "fixed": True},
                30102: {"name": "serial_3", "unit": "ASCII", "fixed": True},
                30103: {"name": "serial_4", "unit": "ASCII", "fixed": True},
            },
            "holding": {
                40200: {"name": "reset_energy", "unit": "bool", "default": 0},
            },
        },
    }

    def __init__(
        self,
        server_host: str = "localhost",
        server_port: int = 8502,
        device_type: str = "inverter",
        unit_id: int = 1,
        serial_number: Optional[str] = None,
        update_interval: float = 1.0,
        reconnect_delay: float = 5.0,
        family: Optional[str] = None,
        register_map_path: Optional[str] = None,
        logger_serial: Optional[str] = None,
        response_delay: float = 0.0,
    ):
        """
        Initialize the Modbus device simulator.

        With ``family`` ("powdrive" or "senergy") the holding registers are
        built from that family's register map instead of the generic
        REGISTER_MAPS table (see _init_family_registers).

        Args:
            server_host: Server hostname to connect to
            server_port: Server port to connect to
            device_type: Type of device to simulate (inverter, battery, meter)
            unit_id: Modbus unit ID (slave address)
            serial_number: Device serial number (generated if not provided)
            update_interval: Interval for updating simulated values (seconds)
            reconnect_delay: Delay before reconnection attempt (seconds)
            logger_serial: Announce this data logger serial on connect
            response_delay: Seconds before each answer, like a real RTU line
        """
        self.response_delay = response_delay
        self.logger_serial = logger_serial
        self.server_host = server_host
        self.server_port = server_port
        self.device_type = device_type.lower()
        self.unit_id = unit_id
        self.serial_number = serial_number or self._generate_serial_number()
        self.update_interval = update_interval
        self.reconnect_delay = reconnect_delay

        # Validate device type
        if self.device_type not in self.REGISTER_MAPS:
            raise ValueError(
                f"Invalid device type: {device_type}. "
                f"Supported: {list(self.REGISTER_MAPS.keys())}"
            )

        # Register storage
        self.input_registers: Dict[int, int] = {}
        self.holding_registers: Dict[int, int] = {}

        # State
        self._running = False
        self._connected = False
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._last_update = datetime.now()

        # Statistics
        self._stats = {
            "read_requests": 0,
            "write_requests": 0,
            "errors": 0,
            "connected_at": None,
        }

        # Family mode (real register map).  None = generic simulator.
        self.family = family.lower() if family else None
        self._family_regs: Dict[int, Dict[str, Any]] = {}   # address -> map entry
        # Test hooks: address -> Modbus exception code for writes that touch it,
        # and address -> value the device keeps regardless of what is written.
        self.reject_writes: Dict[int, int] = {}
        self.stuck_registers: Dict[int, int] = {}
        # (function code, start address, quantity) of every request served
        self.request_log: List[tuple] = []

        # Initialize registers
        self._init_registers()
        if self.family:
            self._init_family_registers(register_map_path)

    # Values a family unit shows before anything is written: identification
    # registers the server probes, nameplate data and a few plausible settings.
    FAMILY_DEFAULTS: Dict[str, Dict[str, Any]] = {
        "powdrive": {
            "inverter_type": 3,
            "battery_capacity_ah": 200, "grid_voltage_v": 230,
            "battery_soc_pct": 60, "battery_voltage_v": 52, "battery_mode_source": 1,
            "battery_max_charge_current_a": 100,
            "battery_shutdown_capacity_pct": 20,
            "battery_restart_capacity_pct": 50,
            "battery_low_capacity_pct": 35,
            "tou_selling": 1,
            "tou_weekdays": 127,
            "prog1_time": 0, "prog2_time": 600, "prog3_time": 1000,
            "prog4_time": 1600, "prog5_time": 2000, "prog6_time": 2300,
            "microinverter_export_cutoff": 2, "gen_peak_shaving_enable": 2,
            "grid_peak_shaving_enable": 2, "smartload_on_grid_always_on": 2,
        },
        "senergy": {
            "inverter_mode": 3,
            "rated_power_w": 12000,
            "hybrid_work_mode": 0,
            "battery_soc_pct": 60, "battery_voltage_v": 52, "battery_ah_ah_": 200,
            "capacity_of_charger_end_soc_": 100,
            "charge_start_time_1": 630, "charge_end_time_1": 800,
            "max_charge_power": 5000, "max_discharge_power": 8000,
            "maximum_feed_in_grid_power": 12000,
            "capacity_of_discharger_end_eod_": 20,
            "modbus_address": 1,
        },
    }
    FAMILY_SERIAL = {"powdrive": (3, 5), "senergy": (6672, 8)}
    # Registers the vendor document defines but our register map does not
    # list.  A real unit answers them (read-only here: nothing writes them).
    # Deye: 103 empty V, 107 tempco, 110 reserved, 112-114 battery wake-up /
    # resistance / efficiency, 131 AC-couple frequency, 132 force generator
    # as load, 138-140 output voltage level / min solar for generator /
    # generator grid signal, 180 reconnect time, 183 grid frequency.
    FAMILY_UNLISTED = {
        "powdrive": (103, 107, 110, 112, 113, 114, 131, 132, 138, 139, 140, 180, 183),
        "senergy": (),
    }
    FAMILY_WORD_ORDER = {"powdrive": "little", "senergy": "big"}

    def _init_family_registers(self, register_map_path: Optional[str]) -> None:
        """Build the holding registers from a family register map."""
        if self.family not in self.FAMILY_DEFAULTS:
            raise ValueError(
                f"Invalid family: {self.family}. Supported: {list(self.FAMILY_DEFAULTS)}"
            )
        path = Path(register_map_path) if register_map_path else (
            Path(__file__).resolve().parent.parent.parent
            / "register_maps" / f"{self.family}_registers.json"
        )
        with open(path, "r", encoding="utf-8") as f:
            register_map = json.load(f)

        self.holding_registers = {}
        self.input_registers = {}
        by_id: Dict[str, Dict[str, Any]] = {}
        for reg in register_map:
            if not reg.get("id") or (reg.get("kind") or "").lower() not in ("holding", "input"):
                continue
            by_id[reg["id"]] = reg
            for i in range(max(1, int(reg.get("size", 1)))):
                addr = int(reg["addr"]) + i
                known = self._family_regs.get(addr)
                # Several ids can share an address; the register is writable
                # if any of them is.
                if known is None or reg.get("rw") == "RW":
                    self._family_regs[addr] = reg
                self.holding_registers.setdefault(addr, 0)

        for addr in self.FAMILY_UNLISTED[self.family]:
            self._family_regs.setdefault(addr, {"addr": addr, "rw": "RO"})
            self.holding_registers.setdefault(addr, 0)

        for reg_id, value in self.FAMILY_DEFAULTS[self.family].items():
            self.set_value(by_id[reg_id], value)

        start, size = self.FAMILY_SERIAL[self.family]
        text = self.serial_number.encode("ascii")[: size * 2].ljust(size * 2, b"\x00")
        for i in range(size):
            self.holding_registers[start + i] = (text[2 * i] << 8) | text[2 * i + 1]
        self._registers_by_id = by_id
        logger.info(
            f"Family {self.family}: {len(self._family_regs)} holding registers from {path.name}"
        )

    def set_value(self, reg: Dict[str, Any], value: float) -> None:
        """Store a decoded value in the register(s) of a map entry."""
        addr, size = int(reg["addr"]), max(1, int(reg.get("size", 1)))
        if reg.get("mask") is not None:
            mask, shift = int(reg["mask"]), int(reg.get("shift", 0))
            self.holding_registers[addr] = (
                self.holding_registers.get(addr, 0) & ~mask & 0xFFFF
            ) | ((int(value) << shift) & mask)
            return
        encoder = (reg.get("encoder") or "").lower()
        if encoder == "hhmm_binary":
            raw = ((int(value) // 100) << 8) | (int(value) % 100)
        else:
            raw = round(value / reg["scale"]) if reg.get("scale") else int(value)
            raw += int(reg.get("offset") or 0)
        if size == 1:
            self.holding_registers[addr] = raw & 0xFFFF
            return
        hi, lo = (raw >> 16) & 0xFFFF, raw & 0xFFFF
        words = [lo, hi] if self.FAMILY_WORD_ORDER[self.family] == "little" else [hi, lo]
        self.holding_registers[addr], self.holding_registers[addr + 1] = words

    def _family_check(self, function_code: int, start: int, quantity: int, write: bool) -> Optional[bytes]:
        """Exception response a real family unit would give, or None if OK."""
        addresses = range(start, start + quantity)
        if any(a not in self._family_regs for a in addresses):
            return self._make_exception(function_code, 0x02)   # illegal data address
        if not write:
            return None
        if self.family == "powdrive" and function_code == 0x06:
            # Deye: "only function codes 03H and 10H are open"
            return self._make_exception(function_code, 0x01)
        if any(self._family_regs[a].get("rw") != "RW" for a in addresses):
            return self._make_exception(function_code, 0x02)
        for a in addresses:
            if a in self.reject_writes:
                return self._make_exception(function_code, self.reject_writes[a])
        return None

    def _generate_serial_number(self) -> str:
        """Generate a realistic serial number."""
        prefix_map = {
            "inverter": "INV",
            "battery": "BAT",
            "meter": "MTR",
        }
        prefix = prefix_map.get(self.device_type, "DEV")
        random_part = "".join(random.choices("0123456789ABCDEF", k=8))
        return f"{prefix}-{random_part}"

    def _init_registers(self) -> None:
        """Initialize register values."""
        register_map = self.REGISTER_MAPS[self.device_type]

        # Initialize identification registers (used for device probing)
        if "identification" in register_map:
            for addr, config in register_map["identification"].items():
                if config.get("ascii"):
                    # Will be set by _set_serial_number_registers
                    self.holding_registers[addr] = 0
                else:
                    self.holding_registers[addr] = config.get("value", 0)
            logger.info(f"Initialized identification registers for {self.device_type}")

        # Initialize input registers
        for addr, config in register_map["input"].items():
            if config.get("fixed"):
                # Serial number registers
                self.input_registers[addr] = 0
            else:
                # Start at midpoint of range
                mid = (config["min"] + config["max"]) // 2
                self.input_registers[addr] = mid

        # Initialize holding registers with defaults
        for addr, config in register_map["holding"].items():
            self.holding_registers[addr] = config.get("default", 0)

        # Set serial number in registers (ASCII encoded)
        self._set_serial_number_registers()

        logger.info(f"Initialized {self.device_type} with serial {self.serial_number}")

    def _set_serial_number_registers(self) -> None:
        """Encode serial number into registers."""
        # Pad serial to 16 characters (8 registers * 2 bytes)
        serial_padded = self.serial_number.ljust(16, "\x00")[:16]

        register_map = self.REGISTER_MAPS[self.device_type]

        # Set serial in identification registers (holding registers at low addresses)
        if "identification" in register_map:
            ident_map = register_map["identification"]
            serial_regs = [addr for addr, cfg in ident_map.items() if cfg.get("ascii")]
            serial_regs.sort()

            for i, addr in enumerate(serial_regs):
                if i * 2 < len(serial_padded):
                    char1 = ord(serial_padded[i * 2])
                    char2 = ord(serial_padded[i * 2 + 1]) if i * 2 + 1 < len(serial_padded) else 0
                    self.holding_registers[addr] = (char1 << 8) | char2

            logger.debug(f"Set serial in identification registers: {serial_regs}")

        # Set serial in input registers (for telemetry reads)
        input_map = register_map["input"]
        serial_regs = [addr for addr, cfg in input_map.items() if "serial" in cfg["name"]]
        serial_regs.sort()

        # Encode 2 characters per register (big-endian)
        for i, addr in enumerate(serial_regs):
            if i * 2 < len(serial_padded):
                char1 = ord(serial_padded[i * 2])
                char2 = ord(serial_padded[i * 2 + 1]) if i * 2 + 1 < len(serial_padded) else 0
                self.input_registers[addr] = (char1 << 8) | char2

    def _update_telemetry(self) -> None:
        """Update simulated telemetry values."""
        now = datetime.now()
        hour = now.hour
        is_daytime = 6 <= hour <= 18
        solar_factor = max(0, 1 - abs(hour - 12) / 6) if is_daytime else 0

        register_map = self.REGISTER_MAPS[self.device_type]["input"]

        for addr, config in register_map.items():
            if config.get("fixed"):
                continue  # Don't update fixed values like serial number

            min_val = config["min"]
            max_val = config["max"]
            current = self.input_registers.get(addr, (min_val + max_val) // 2)

            name = config["name"]

            # Time-based variations
            if "pv" in name or "solar" in name:
                # PV values depend on time of day
                target = int(min_val + (max_val - min_val) * solar_factor)
                new_val = current + random.randint(-100, 100)
                new_val = int(0.9 * new_val + 0.1 * target)  # Smooth towards target
            elif "ac_power" in name and self.device_type == "inverter":
                # AC power follows PV power
                pv_power = self.input_registers.get(30001, 0)
                efficiency = self.input_registers.get(30009, 950) / 1000
                target = int(pv_power * efficiency)
                new_val = current + random.randint(-50, 50)
                new_val = int(0.8 * new_val + 0.2 * target)
            elif "temperature" in name:
                # Temperature changes slowly
                change = random.randint(-5, 5)
                new_val = current + change
            elif "soc" in name:
                # Battery SOC - charge during day, discharge at night
                if is_daytime and solar_factor > 0.3:
                    change = random.randint(0, 10)  # Charging
                else:
                    change = random.randint(-10, 0)  # Discharging
                new_val = current + change
            elif "grid_power" in name:
                # Grid power - negative when exporting
                if is_daytime and solar_factor > 0.3:
                    new_val = random.randint(min_val, 0)  # Exporting
                else:
                    new_val = random.randint(0, max_val // 2)  # Importing
            elif "energy" in name and "hi" not in name and "lo" not in name:
                # Today's energy increases during day
                if is_daytime:
                    new_val = current + random.randint(0, 50)
                else:
                    new_val = current
            elif "cycles" in name:
                # Cycles increase very slowly
                if random.random() < 0.001:
                    new_val = current + 1
                else:
                    new_val = current
            else:
                # Random walk for other values
                change = random.randint(-10, 10)
                new_val = current + change

            # Clamp to valid range
            new_val = max(min_val, min(max_val, new_val))
            self.input_registers[addr] = new_val

    def _handle_read_holding(self, pdu: bytes) -> bytes:
        """Handle Read Holding Registers (0x03)."""
        start_addr, quantity = struct.unpack(">HH", pdu[1:5])
        self.request_log.append((0x03, start_addr, quantity))

        if self.family:
            refused = self._family_check(0x03, start_addr, quantity, write=False)
            if refused:
                self._stats["errors"] += 1
                return refused
            self._stats["read_requests"] += 1
            return struct.pack(">BB", 0x03, quantity * 2) + b"".join(
                struct.pack(">H", self.holding_registers[a] & 0xFFFF)
                for a in range(start_addr, start_addr + quantity)
            )

        values = []
        for addr in range(start_addr, start_addr + quantity):
            val = self.holding_registers.get(addr, 0)
            values.append(val)

        # Log the read request with register names
        # Check both identification and holding maps for register names
        register_map = self.REGISTER_MAPS[self.device_type]
        holding_map = register_map.get("holding", {})
        ident_map = register_map.get("identification", {})

        reg_info = []
        for i, addr in enumerate(range(start_addr, start_addr + quantity)):
            config = holding_map.get(addr) or ident_map.get(addr)
            name = config["name"] if config else f"reg_{addr}"
            reg_info.append(f"{name}={values[i]}")

        logger.info(f"[READ HOLDING] addr={start_addr}, qty={quantity} -> {', '.join(reg_info)}")

        byte_count = quantity * 2
        response = struct.pack(">BB", 0x03, byte_count)
        for val in values:
            response += struct.pack(">H", val & 0xFFFF)

        self._stats["read_requests"] += 1
        return response

    def _handle_read_input(self, pdu: bytes) -> bytes:
        """Handle Read Input Registers (0x04)."""
        start_addr, quantity = struct.unpack(">HH", pdu[1:5])

        values = []
        for addr in range(start_addr, start_addr + quantity):
            val = self.input_registers.get(addr, 0)
            values.append(val)

        # Log the read request with register names
        register_map = self.REGISTER_MAPS[self.device_type]["input"]
        reg_info = []
        for i, addr in enumerate(range(start_addr, start_addr + quantity)):
            config = register_map.get(addr)
            name = config["name"] if config else f"reg_{addr}"
            reg_info.append(f"{name}={values[i]}")

        logger.info(f"[READ INPUT] addr={start_addr}, qty={quantity} -> {', '.join(reg_info)}")

        byte_count = quantity * 2
        response = struct.pack(">BB", 0x04, byte_count)
        for val in values:
            response += struct.pack(">H", val & 0xFFFF)

        self._stats["read_requests"] += 1
        return response

    def _handle_write_single(self, pdu: bytes) -> bytes:
        """Handle Write Single Register (0x06)."""
        addr, value = struct.unpack(">HH", pdu[1:5])
        self.request_log.append((0x06, addr, 1))

        if self.family:
            refused = self._family_check(0x06, addr, 1, write=True)
            if refused:
                self._stats["errors"] += 1
                return refused
            self.holding_registers[addr] = self.stuck_registers.get(addr, value)
            self._stats["write_requests"] += 1
            return pdu

        # Store value
        old_value = self.holding_registers.get(addr, 0)
        self.holding_registers[addr] = value

        # Log human-readable command
        register_map = self.REGISTER_MAPS[self.device_type]["holding"]
        config = register_map.get(addr)
        if config:
            name = config["name"]
            unit = config.get("unit", "")
            logger.info(f"[WRITE SINGLE] addr={addr} ({name}): {old_value} -> {value} ({unit})")
        else:
            logger.info(f"[WRITE SINGLE] addr={addr}: {old_value} -> {value}")

        self._stats["write_requests"] += 1

        # Echo request (standard Modbus response)
        return pdu

    def _handle_write_multiple(self, pdu: bytes) -> bytes:
        """Handle Write Multiple Registers (0x10)."""
        start_addr, quantity, byte_count = struct.unpack(">HHB", pdu[1:6])

        # Parse values
        values = []
        for i in range(quantity):
            offset = 6 + i * 2
            value = struct.unpack(">H", pdu[offset:offset + 2])[0]
            values.append(value)
        self.request_log.append((0x10, start_addr, quantity))

        if self.family:
            refused = self._family_check(0x10, start_addr, quantity, write=True)
            if refused:
                self._stats["errors"] += 1
                return refused
            for i, value in enumerate(values):
                addr = start_addr + i
                self.holding_registers[addr] = self.stuck_registers.get(addr, value)
            logger.info(f"[WRITE MULTIPLE] addr={start_addr}, qty={quantity} -> {values}")
            self._stats["write_requests"] += 1
            return struct.pack(">BHH", 0x10, start_addr, quantity)

        # Store values and build log message
        register_map = self.REGISTER_MAPS[self.device_type]["holding"]
        changes = []
        for i, value in enumerate(values):
            addr = start_addr + i
            old_value = self.holding_registers.get(addr, 0)
            self.holding_registers[addr] = value
            config = register_map.get(addr)
            if config:
                name = config["name"]
                changes.append(f"{name}: {old_value}->{value}")
            else:
                changes.append(f"reg_{addr}: {old_value}->{value}")

        logger.info(f"[WRITE MULTIPLE] addr={start_addr}, qty={quantity} -> {', '.join(changes)}")

        self._stats["write_requests"] += 1

        # Response: function code + start address + quantity
        response = struct.pack(">BHH", 0x10, start_addr, quantity)
        return response

    def _make_exception(self, function_code: int, exception_code: int) -> bytes:
        """Create Modbus exception response."""
        return struct.pack(">BB", function_code | 0x80, exception_code)

    def _process_request(self, function_code: int, pdu: bytes) -> bytes:
        """Process Modbus request and return response."""
        if function_code == 0x03:
            return self._handle_read_holding(pdu)
        elif function_code == 0x04:
            return self._handle_read_input(pdu)
        elif function_code == 0x06:
            return self._handle_write_single(pdu)
        elif function_code == 0x10:
            return self._handle_write_multiple(pdu)
        else:
            logger.warning(f"Unsupported function code: {function_code}")
            self._stats["errors"] += 1
            return self._make_exception(function_code, 0x01)  # Illegal function

    def handle_frame(self, frame: bytes) -> bytes:
        """
        Answer one complete Modbus TCP request frame (MBAP header + PDU).

        Used by the TCP loop and directly by tests, so both exercise the same
        register memory.
        """
        transaction_id, _protocol_id, _length, unit_id = struct.unpack(">HHHB", frame[:7])
        pdu = frame[7:]
        response = self._process_request(pdu[0], pdu)
        return struct.pack(">HHHB", transaction_id, 0, len(response) + 1, unit_id) + response

    async def _handle_connection(self) -> None:
        """Handle Modbus TCP communication."""
        logger.info(f"Connected to {self.server_host}:{self.server_port}")
        self._stats["connected_at"] = datetime.now().isoformat()

        try:
            while self._running and self._reader and self._writer:
                try:
                    # Read MBAP header (7 bytes)
                    header = await asyncio.wait_for(
                        self._reader.readexactly(7),
                        timeout=30.0,
                    )
                except asyncio.TimeoutError:
                    # No request received - just update telemetry
                    if not self.family:
                        self._update_telemetry()
                    continue

                if not header:
                    logger.info("Connection closed by server")
                    break

                # Parse MBAP header
                transaction_id, protocol_id, length, unit_id = struct.unpack(
                    ">HHHB", header
                )

                # Read PDU
                pdu = await self._reader.readexactly(length - 1)

                # Process request and send the response frame
                if self.response_delay:
                    await asyncio.sleep(self.response_delay)
                self._writer.write(self.handle_frame(header + pdu))
                await self._writer.drain()

                # Periodically update telemetry
                now = datetime.now()
                if not self.family and (now - self._last_update).total_seconds() >= self.update_interval:
                    self._update_telemetry()
                    self._last_update = now

        except asyncio.IncompleteReadError:
            logger.info("Connection closed by server (incomplete read)")
        except ConnectionError as e:
            logger.warning(f"Connection error: {e}")
        except Exception as e:
            logger.error(f"Error in connection handler: {e}")
            self._stats["errors"] += 1

    async def connect(self) -> bool:
        """Connect to the server."""
        try:
            logger.info(f"Connecting to {self.server_host}:{self.server_port}...")
            self._reader, self._writer = await asyncio.open_connection(
                self.server_host,
                self.server_port,
            )
            if self.logger_serial:
                serial = self.logger_serial.encode("utf-8")
                self._writer.write(struct.pack(">BI", 0x07, len(serial)) + serial)
                await self._writer.drain()
            self._connected = True
            return True
        except Exception as e:
            logger.error(f"Connection failed: {e}")
            self._connected = False
            return False

    async def disconnect(self) -> None:
        """Disconnect from the server."""
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = None
        self._writer = None
        self._connected = False

    async def run(self) -> None:
        """Run the simulator with automatic reconnection."""
        self._running = True

        logger.info(f"Starting Modbus {self.device_type} simulator")
        logger.info(f"Serial number: {self.serial_number}")
        logger.info(f"Unit ID: {self.unit_id}")
        logger.info(f"Target server: {self.server_host}:{self.server_port}")

        while self._running:
            # Connect to server
            if not self._connected:
                success = await self.connect()
                if not success:
                    logger.info(f"Retrying in {self.reconnect_delay}s...")
                    await asyncio.sleep(self.reconnect_delay)
                    continue

            # Handle communication
            await self._handle_connection()

            # Disconnected - prepare for reconnection
            await self.disconnect()

            if self._running:
                logger.info(f"Reconnecting in {self.reconnect_delay}s...")
                await asyncio.sleep(self.reconnect_delay)

    async def stop(self) -> None:
        """Stop the simulator."""
        logger.info("Stopping simulator...")
        self._running = False
        await self.disconnect()

    def get_stats(self) -> Dict[str, Any]:
        """Get simulator statistics."""
        return {
            **self._stats,
            "device_type": self.device_type,
            "serial_number": self.serial_number,
            "unit_id": self.unit_id,
            "connected": self._connected,
            "input_registers_count": len(self.input_registers),
            "holding_registers_count": len(self.holding_registers),
        }

    def get_register_values(self) -> Dict[str, Dict[int, int]]:
        """Get current register values."""
        return {
            "input": dict(self.input_registers),
            "holding": dict(self.holding_registers),
        }


class MultiModbusSimulator:
    """
    Simulate multiple Modbus devices simultaneously.
    """

    def __init__(
        self,
        server_host: str = "localhost",
        server_port: int = 8502,
        devices: Optional[List[Dict[str, Any]]] = None,
    ):
        """
        Initialize multi-device simulator.

        Args:
            server_host: Server hostname
            server_port: Server port
            devices: List of device configurations
        """
        self.server_host = server_host
        self.server_port = server_port
        self.simulators: List[ModbusDeviceSimulator] = []

        # Default device configuration
        if devices is None:
            devices = [
                {"device_type": "inverter", "unit_id": 1},
                {"device_type": "battery", "unit_id": 2},
                {"device_type": "meter", "unit_id": 3},
            ]

        # Create simulators
        for config in devices:
            simulator = ModbusDeviceSimulator(
                server_host=self.server_host,
                server_port=self.server_port,
                device_type=config.get("device_type", "inverter"),
                unit_id=config.get("unit_id", 1),
                serial_number=config.get("serial_number"),
            )
            self.simulators.append(simulator)

    async def run(self) -> None:
        """Run all simulators concurrently."""
        logger.info(f"Starting {len(self.simulators)} device simulators")

        tasks = [asyncio.create_task(sim.run()) for sim in self.simulators]

        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stop(self) -> None:
        """Stop all simulators."""
        for simulator in self.simulators:
            await simulator.stop()


class VoltronicDeviceSimulator:
    """
    Simulates a Voltronic PI30MAX inverter behind the ESP serial bridge.

    Connects TO the server like a data logger and answers bridge frames
    (1 byte type, 4 byte big-endian length, payload): a COMMAND_REQUEST (0x01)
    carries one Voltronic command (ASCII + CRC-XMODEM + CR) and is answered
    with a COMMAND_RESPONSE (0x02) holding the inverter's reply.

    Command set and formats: "PI30MAX Communication Protocol 20210217".
    """

    MSG_COMMAND_REQUEST = 0x01
    MSG_COMMAND_RESPONSE = 0x02
    MSG_ERROR = 0x03
    MSG_PING = 0x04
    MSG_PONG = 0x05
    MSG_HELLO = 0x06

    FLAG_LETTERS = "abdkuvxyz"

    def __init__(
        self,
        server_host: str = "localhost",
        server_port: int = 8502,
        serial_number: str = "96332309100452",
        reconnect_delay: float = 5.0,
    ):
        self.server_host = server_host
        self.server_port = server_port
        self.serial_number = serial_number
        self.reconnect_delay = reconnect_delay
        self._running = False

        # Settings, in QPIRI order where they appear there
        self.state: Dict[str, Any] = {
            "recharge_v": 46.0, "under_v": 42.0, "bulk_v": 56.4, "float_v": 54.0,
            "battery_type": 2, "ac_charge_a": 30, "charge_a": 60,
            "input_range": 0, "output_priority": 2, "charger_priority": 1,
            "output_mode": 0, "redischarge_v": 54.0,
        }
        self.flags: Dict[str, bool] = {c: c in "akx" for c in self.FLAG_LETTERS}
        self.allowed_charge_a = (10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120)
        self.allowed_ac_charge_a = (2, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)

        # Test hooks
        self.nak_commands: set = set()        # command prefixes to refuse, e.g. {"PCVV"}
        self.silent_commands: set = set()     # command prefixes that get no answer
        self.ignore_commands: set = set()     # ACK but keep the old value
        self.command_log: List[str] = []

    # -- framing ------------------------------------------------------------

    @staticmethod
    def crc(data: bytes) -> bytes:
        """CRC-XMODEM with the reserved bytes 0x28, 0x0D, 0x0A incremented."""
        crc = 0
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        return bytes(b + 1 if b in (0x28, 0x0D, 0x0A) else b for b in (crc >> 8, crc & 0xFF))

    def _reply(self, text: str) -> bytes:
        body = b"(" + text.encode("ascii")
        return body + self.crc(body) + b"\r"

    def handle_payload(self, payload: bytes) -> Optional[bytes]:
        """Answer one Voltronic command frame; None = the inverter stays silent."""
        if len(payload) < 4 or not payload.endswith(b"\r"):
            return self._reply("NAK")
        command, crc = payload[:-3], payload[-3:-1]
        if self.crc(command) != crc:
            return self._reply("NAK")
        cmd = command.decode("ascii", errors="replace")
        self.command_log.append(cmd)
        if any(cmd.startswith(p) for p in self.silent_commands):
            return None
        if any(cmd.startswith(p) for p in self.nak_commands):
            return self._reply("NAK")
        try:
            return self._reply(self._execute(cmd))
        except (ValueError, KeyError):
            return self._reply("NAK")

    # -- inverter behaviour ---------------------------------------------------

    def _qpiri(self) -> str:
        s = self.state
        return (
            f"230.0 21.7 230.0 50.0 21.7 5000 5000 48.0 {s['recharge_v']:04.1f} "
            f"{s['under_v']:04.1f} {s['bulk_v']:04.1f} {s['float_v']:04.1f} {s['battery_type']} "
            f"{s['ac_charge_a']:02d} {s['charge_a']:03d} {s['input_range']} "
            f"{s['output_priority']} {s['charger_priority']} 9 01 0 {s['output_mode']} "
            f"{s['redischarge_v']:04.1f} 0 1 480 0 000"
        )

    def _execute(self, cmd: str) -> str:
        s = self.state
        if cmd == "QPI":
            return "PI30"
        if cmd == "QID":
            return self.serial_number
        if cmd == "QPIRI":
            return self._qpiri()
        if cmd == "QFLAG":
            on = "".join(c for c in self.FLAG_LETTERS if self.flags[c])
            off = "".join(c for c in self.FLAG_LETTERS if not self.flags[c])
            return f"E{on}D{off}"
        if cmd == "QPIGS":
            return ("230.0 50.0 230.0 50.0 0460 0400 009 380 52.80 010 085 0035 "
                    "04.0 310.0 00.00 00000 00010110 00 00 01240 010")
        if cmd == "QMOD":
            return "B"
        if cmd == "QPIWS":
            return "0" * 36

        ignore = any(cmd.startswith(p) for p in self.ignore_commands)

        def store(key: str, value: Any) -> str:
            if not ignore:
                s[key] = value
            return "ACK"

        def number(text: str, digits: int) -> int:
            if len(text) != digits or not text.isdigit():
                raise ValueError(text)
            return int(text)

        def volts(text: str) -> float:
            if len(text) != 4 or text[2] != ".":
                raise ValueError(text)
            return float(text)

        if cmd[:2] in ("PE", "PD") and len(cmd) == 3 and cmd[2] in self.flags:
            if cmd[2] == "d":
                raise ValueError("reserved feature")
            if not ignore:
                self.flags[cmd[2]] = cmd[:2] == "PE"
            return "ACK"
        if cmd.startswith("POPM"):
            mode = number(cmd[4:], 2)
            if mode > 4:
                raise ValueError(mode)
            return store("output_mode", mode)
        if cmd.startswith("POP"):
            prio = number(cmd[3:], 2)
            if prio > 2:
                raise ValueError(prio)
            return store("output_priority", prio)
        if cmd.startswith("PCP"):
            prio = number(cmd[3:], 2)
            if prio not in (1, 2, 3):
                raise ValueError(prio)
            return store("charger_priority", prio)
        if cmd.startswith("PGR"):
            rng = number(cmd[3:], 2)
            if rng > 1:
                raise ValueError(rng)
            return store("input_range", rng)
        if cmd.startswith("PBT"):
            kind = number(cmd[3:], 2)
            if kind > 9:
                raise ValueError(kind)
            return store("battery_type", kind)
        if cmd.startswith("PBCV"):
            return store("recharge_v", volts(cmd[4:]))
        if cmd.startswith("PBDV"):
            return store("redischarge_v", volts(cmd[4:]))
        if cmd.startswith("PSDV"):
            return store("under_v", volts(cmd[4:]))
        if cmd.startswith("PCVV"):
            return store("bulk_v", volts(cmd[4:]))
        if cmd.startswith("PBFT"):
            return store("float_v", volts(cmd[4:]))
        if cmd.startswith("MNCHGC"):          # <m><nnn>
            body = cmd[6:]
            amps = number(body[1:], 3)
            if not body[:1].isdigit() or amps not in self.allowed_charge_a:
                raise ValueError(body)
            return store("charge_a", amps)
        if cmd.startswith("MUCHGC"):          # <m><nn>, <m><nnn> above 99 A
            body = cmd[6:]
            if len(body) not in (3, 4) or not body.isdigit():
                raise ValueError(body)
            amps = int(body[1:])
            if amps not in self.allowed_ac_charge_a or (len(body) == 4) != (amps > 99):
                raise ValueError(body)
            return store("ac_charge_a", amps)
        raise ValueError(cmd)          # unknown command -> NAK

    # -- TCP loop ---------------------------------------------------------------

    async def run(self) -> None:
        """Connect to the server and answer bridge frames until stopped."""
        self._running = True
        logger.info(f"Starting Voltronic PI30 simulator, serial {self.serial_number}")
        while self._running:
            try:
                reader, writer = await asyncio.open_connection(self.server_host, self.server_port)
            except Exception as e:
                logger.error(f"Connection failed: {e}; retrying in {self.reconnect_delay}s")
                await asyncio.sleep(self.reconnect_delay)
                continue
            logger.info(f"Connected to {self.server_host}:{self.server_port}")
            try:
                # Like the ESP32 serial bridge: say who we are right away
                hello = self.serial_number.encode("utf-8")
                writer.write(struct.pack(">BI", self.MSG_HELLO, len(hello)) + hello)
                await writer.drain()
                while self._running:
                    header = await reader.readexactly(5)
                    msg_type, length = header[0], struct.unpack(">I", header[1:5])[0]
                    payload = await reader.readexactly(length) if length else b""
                    if msg_type == self.MSG_PING:
                        writer.write(struct.pack(">BI", self.MSG_PONG, 0))
                    elif msg_type == self.MSG_COMMAND_REQUEST:
                        answer = self.handle_payload(payload)
                        if answer is None:
                            writer.write(struct.pack(">BI", self.MSG_ERROR, 7) + b"timeout")
                        else:
                            writer.write(struct.pack(">BI", self.MSG_COMMAND_RESPONSE, len(answer)) + answer)
                        logger.info(f"[VOLTRONIC] {payload[:-3]!r} -> {answer!r}")
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                logger.info("Connection closed by server")
            finally:
                writer.close()
            if self._running:
                await asyncio.sleep(self.reconnect_delay)

    async def stop(self) -> None:
        self._running = False


async def main():
    """Main entry point for command-line usage."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Modbus TCP Device Simulator - connects to server and responds to Modbus requests"
    )
    parser.add_argument(
        "--server-host",
        default="localhost",
        help="Server hostname to connect to (default: localhost)",
    )
    parser.add_argument(
        "--server-port",
        type=int,
        default=8502,
        help="Server port to connect to (default: 8502)",
    )
    parser.add_argument(
        "--device-type",
        choices=["inverter", "battery", "meter"],
        default="inverter",
        help="Type of device to simulate (default: inverter)",
    )
    parser.add_argument(
        "--unit-id",
        type=int,
        default=1,
        help="Modbus unit ID / slave address (default: 1)",
    )
    parser.add_argument(
        "--serial-number",
        type=str,
        default=None,
        help="Device serial number (generated if not provided)",
    )
    parser.add_argument(
        "--logger-serial",
        type=str,
        default=None,
        help="Announce this data logger serial on connect, like current ESP32 firmware",
    )
    parser.add_argument(
        "--response-delay",
        type=float,
        default=0.0,
        help="Seconds before each answer, like a real RTU line",
    )
    parser.add_argument(
        "--family",
        choices=["powdrive", "senergy", "voltronic"],
        default=None,
        help="Simulate a real inverter family (see module docstring)",
    )
    parser.add_argument(
        "--register-map",
        type=str,
        default=None,
        help="Register map JSON for --family powdrive/senergy "
             "(default: register_maps/<family>_registers.json)",
    )
    parser.add_argument(
        "--multi",
        action="store_true",
        help="Simulate multiple devices (1 inverter, 1 battery, 1 meter)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose (debug) logging",
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # Setup graceful shutdown
    shutdown_event = asyncio.Event()

    def signal_handler():
        logger.info("Shutdown signal received")
        shutdown_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, signal_handler)
        except NotImplementedError:
            # Windows doesn't support add_signal_handler
            signal.signal(sig, lambda s, f: signal_handler())

    if args.family == "voltronic":
        simulator = VoltronicDeviceSimulator(
            server_host=args.server_host,
            server_port=args.server_port,
            **({"serial_number": args.serial_number} if args.serial_number else {}),
        )
    elif args.multi:
        simulator = MultiModbusSimulator(
            server_host=args.server_host,
            server_port=args.server_port,
        )
    else:
        simulator = ModbusDeviceSimulator(
            server_host=args.server_host,
            server_port=args.server_port,
            device_type=args.device_type,
            unit_id=args.unit_id,
            serial_number=args.serial_number,
            family=args.family,
            register_map_path=args.register_map,
            logger_serial=args.logger_serial,
            response_delay=args.response_delay,
        )

    # Run simulator
    try:
        run_task = asyncio.create_task(simulator.run())
        shutdown_task = asyncio.create_task(shutdown_event.wait())

        done, pending = await asyncio.wait(
            [run_task, shutdown_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in pending:
            task.cancel()

        await simulator.stop()

    except Exception as e:
        logger.error(f"Simulator error: {e}")
        await simulator.stop()
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
