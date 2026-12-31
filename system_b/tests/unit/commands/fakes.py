"""
Fakes for the settings command tests.

The fake sits at the lowest level: a connection whose far end is the
register memory of tools/modbus_device_simulator.py.  The real
TCPModbusAdapter / TCPCommandAdapter and the real ModbusCommandExecutor run
on top of it, so every byte of every request is counted.
"""
import asyncio
import json
import struct
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from device_server.commands.command_executor import ModbusCommandExecutor
from device_server.devices.adapter_factory import TCPCommandAdapter, TCPModbusAdapter
from device_server.protocols.registry import ProtocolRegistry
from tools.modbus_device_simulator import ModbusDeviceSimulator, VoltronicDeviceSimulator

REPO_ROOT = Path(__file__).resolve().parents[4]
MAPS = REPO_ROOT / "register_maps"
_REGISTRY = None


def protocol(protocol_id):
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = ProtocolRegistry.from_config()
    found = _REGISTRY.get(protocol_id)
    assert found is not None, protocol_id
    return found


def load_map(family):
    with open(MAPS / f"{family}_registers.json", encoding="utf-8") as f:
        return json.load(f)


class ModbusLink:
    """Connection whose peer is a ModbusDeviceSimulator (Modbus TCP frames)."""

    serial_number = "SIM"

    def __init__(self, sim):
        self.sim = sim
        self.buf = bytearray()
        self.drop = None          # callable(fc, addr, qty) -> True: no answer
        self.closed = False

    async def write(self, data, timeout=None):
        fc, addr, qty = struct.unpack(">BHH", data[7:12])
        if self.drop and self.drop(fc, addr, qty):
            if fc == 0x10:
                # the request reached the inverter; only the answer is lost
                self.sim.handle_frame(bytes(data))
            return
        self.buf += self.sim.handle_frame(bytes(data))

    async def read(self, n, timeout=None):
        if len(self.buf) < n:
            raise asyncio.TimeoutError("no response")
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    async def read_available(self, max_bytes=8192, timeout=0.1):
        out = bytes(self.buf[:max_bytes])
        del self.buf[:max_bytes]
        return out

    async def close(self):
        self.closed = True


class BridgeLink:
    """Connection whose peer is a VoltronicDeviceSimulator (serial bridge frames)."""

    serial_number = "SIM"

    def __init__(self, sim):
        self.sim = sim
        self.buf = bytearray()

    async def write(self, data, timeout=None):
        msg_type, length = data[0], struct.unpack(">I", data[1:5])[0]
        assert msg_type == 0x01
        answer = self.sim.handle_payload(bytes(data[5:5 + length]))
        if answer is not None:
            self.buf += struct.pack(">BI", 0x02, len(answer)) + answer

    async def read(self, n, timeout=None):
        if len(self.buf) < n:
            raise asyncio.TimeoutError("no response")
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    async def read_available(self, max_bytes=8192, timeout=0.1):
        return b""

    async def close(self):
        pass


class Rig:
    """Simulator + real adapter + real executor for one device."""

    def __init__(self, family):
        self.family = family
        if family == "voltronic":
            self.protocol_id = "voltronic_pi30"
            self.sim = VoltronicDeviceSimulator()
            self.link = BridgeLink(self.sim)
            self.adapter = TCPCommandAdapter(self.link, protocol(self.protocol_id), [])
        else:
            self.protocol_id = family
            self.sim = ModbusDeviceSimulator(device_type="inverter", family=family,
                                             serial_number="SIM0000001")
            self.link = ModbusLink(self.sim)
            self.adapter = TCPModbusAdapter(self.link, protocol(family), load_map(family))
            self.adapter.timeout = 0.05
            self.regs = {r["id"]: r for r in self.adapter.regs if r.get("id")}
        self.device = SimpleNamespace(
            device_id=uuid4(), serial_number="SIM0000001",
            device_type="inverter", protocol_id=self.protocol_id,
        )
        manager = SimpleNamespace(
            get_adapter=lambda device_id: self.adapter,
            get_device_by_serial=lambda serial: self.device,
        )
        self.executor = ModbusCommandExecutor(manager)

    async def run(self, command_type, params=None):
        """Execute a command exactly as the CommandWorker does; returns the stored dict."""
        return await self.executor.execute(
            self.device.device_id, command_type, params or {}, device_serial="SIM0000001"
        )

    async def query(self, keys=None):
        return await self.run("query_settings", {"setting_keys": keys} if keys else {})

    async def update(self, settings):
        return await self.run("update_settings", {"settings": settings})

    # -- Modbus helpers ------------------------------------------------------
    def word(self, addr):
        return self.sim.holding_registers[addr]

    def set_word(self, addr, value):
        self.sim.holding_registers[addr] = value

    def start_counting(self):
        self.sim.request_log.clear() if self.family != "voltronic" else self.sim.command_log.clear()

    @property
    def reads(self):
        return [r for r in self.sim.request_log if r[0] == 0x03]

    @property
    def writes(self):
        return [r for r in self.sim.request_log if r[0] in (0x06, 0x10)]
