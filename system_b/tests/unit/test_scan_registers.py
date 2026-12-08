"""scan_registers: read-only raw register scan used to locate undocumented settings."""
from types import SimpleNamespace
from uuid import uuid4

from device_server.commands.command_definitions import get_command_definition
from device_server.commands.command_executor import ModbusCommandExecutor


class _Adapter:
    """Holding registers = address value; 0x2105 is unsupported."""

    def __init__(self):
        self.calls = []
        self.writes = 0

    async def _read_holding_regs(self, start, count):
        self.calls.append((start, count))
        if start <= 0x2105 < start + count:
            raise ValueError("Modbus exception: 2")
        return list(range(start, start + count))

    async def _write_holding_reg(self, *a, **k):  # must never be called
        self.writes += 1


async def _scan(ranges, adapter=None):
    adapter = adapter or _Adapter()
    ex = ModbusCommandExecutor.__new__(ModbusCommandExecutor)
    dev = SimpleNamespace(device_id=uuid4(), serial_number="X")
    cmd = get_command_definition("inverter", "scan_registers")
    return await ex._scan_ranges(adapter, dev, "scan_registers", cmd, {"ranges": ranges}), adapter


async def test_reads_values_and_isolates_bad_address():
    res, ad = await _scan([[0x2100, 20]])
    regs = res.settings["registers"]
    assert res.success
    assert regs["0x2100"] == 0x2100 and regs["0x2113"] == 0x2113
    assert "0x2105" not in regs
    assert "0x2105" in res.settings["errors"]
    assert len(regs) == 19
    assert ad.writes == 0


async def test_rejects_oversized_request():
    res, ad = await _scan([[0x2100, 2000]])
    assert not res.success and "limit" in res.error
    assert ad.calls == []


async def test_rejects_malformed_ranges():
    res, _ = await _scan([[0x2100]])
    assert not res.success
