"""
Senergy PV3 (third MPPT string) support.

Newer 3-MPPT Senergy inverters expose a third string at 4120-4123, right
after PV2.  Older 2-MPPT units may reject those addresses, so the PV3
registers carry ``chunk_group: "pv3"``.  That keeps them out of the
PV1/PV2 read chunk, and a definitive "illegal address" stops them being
polled for the rest of the connection.
"""
import json
from pathlib import Path

import pytest

from device_server.devices.adapter_factory import TCPModbusAdapter
from device_server.storage.redis_cache import TelemetryCacheWriter
from device_server.telemetry.senergy_parser import SenergyParser

REPO_ROOT = Path(__file__).resolve().parents[3]
SENERGY_MAP = REPO_ROOT / "register_maps" / "senergy_registers.json"


def _senergy_regs():
    return json.loads(SENERGY_MAP.read_text())


def _adapter(regs):
    """TCPModbusAdapter without a real connection (big-endian U32, like Senergy)."""
    a = TCPModbusAdapter.__new__(TCPModbusAdapter)
    a.regs = regs
    a.addr_offset = 0
    a.protocol = None
    a.connection = None
    return a


# ---------------------------------------------------------------------------
# Register map
# ---------------------------------------------------------------------------

class TestRegisterMap:
    def test_pv3_registers_follow_pv2_block(self):
        by_id = {r["id"]: r for r in _senergy_regs()}
        assert by_id["pv3_voltage_v"]["addr"] == 4120
        assert by_id["pv3_current_a"]["addr"] == 4121
        assert by_id["pv3_power_w"]["addr"] == 4122
        assert by_id["pv3_power_w"]["size"] == 2
        # Same scaling as PV1/PV2
        for n in ("voltage_v", "current_a", "power_w"):
            assert by_id[f"pv3_{n}"]["scale"] == by_id[f"pv2_{n}"]["scale"]
            assert by_id[f"pv3_{n}"]["chunk_group"] == "pv3"

    def test_pv3_does_not_overlap_existing_registers(self):
        regs = _senergy_regs()
        pv3_words = {4120, 4121, 4122, 4123}
        for r in regs:
            if r["id"].startswith("pv3_"):
                continue
            words = set(range(r["addr"], r["addr"] + r.get("size", 1)))
            assert not (words & pv3_words), f"{r['id']} overlaps PV3 block"


# ---------------------------------------------------------------------------
# Read plan
# ---------------------------------------------------------------------------

class TestReadPlan:
    def test_pv3_gets_its_own_chunk(self):
        plan = _adapter(_senergy_regs())._build_read_plan()
        pv3_chunks = [c for c in plan if any(e["reg"]["id"] == "pv3_power_w" for e in c["registers"])]
        assert len(pv3_chunks) == 1
        chunk = pv3_chunks[0]
        assert chunk["group"] == "pv3"
        assert (chunk["start"], chunk["count"]) == (4120, 4)
        assert all(e["reg"]["id"].startswith("pv3_") for e in chunk["registers"])

    def test_pv1_pv2_chunk_not_extended_into_pv3(self):
        plan = _adapter(_senergy_regs())._build_read_plan()
        pv2_chunk = next(c for c in plan if any(e["reg"]["id"] == "pv2_power_w" for e in c["registers"]))
        assert pv2_chunk["group"] is None
        assert pv2_chunk["end"] == 4119

    def test_ungrouped_registers_still_merge(self):
        regs = [
            {"id": "a", "addr": 10, "size": 1, "kind": "holding"},
            {"id": "b", "addr": 11, "size": 1, "kind": "holding"},
        ]
        plan = _adapter(regs)._build_read_plan()
        assert len(plan) == 1 and plan[0]["count"] == 2


# ---------------------------------------------------------------------------
# Polling behaviour
# ---------------------------------------------------------------------------

REGS = [
    {"id": "pv2_voltage_v", "addr": 4116, "size": 1, "kind": "holding", "type": "U16", "scale": 0.1},
    {"id": "pv3_voltage_v", "addr": 4120, "size": 1, "kind": "holding", "type": "U16",
     "scale": 0.1, "chunk_group": "pv3"},
    {"id": "pv3_current_a", "addr": 4121, "size": 1, "kind": "holding", "type": "U16",
     "scale": 0.01, "chunk_group": "pv3"},
    {"id": "pv3_power_w", "addr": 4122, "size": 2, "kind": "holding", "type": "U32",
     "scale": 0.1, "chunk_group": "pv3"},
]


class _FakeInverter:
    """Serves _read_holding_regs; PV3 block behaviour is configurable."""

    def __init__(self, pv3_error=None):
        self.pv3_error = pv3_error
        self.calls = []

    async def read(self, start, count):
        self.calls.append((start, count))
        if start >= 4120:
            if self.pv3_error:
                raise ValueError(self.pv3_error)
            # 4120 = 412.0 V; 4122-4123 = 0x0000_3A98 -> 15000 * 0.1 = 1500.0 W
            words = {4120: 4120, 4121: 0, 4122: 0x0000, 4123: 0x3A98}
            return [words[a] for a in range(start, start + count)]
        return [3800] * count


def _polling_adapter(fake):
    a = _adapter(list(REGS))
    a._read_plan = None
    a._read_holding_regs = fake.read
    return a


class TestPoll:
    async def test_three_mppt_unit_reads_pv3(self):
        fake = _FakeInverter()
        values = await _polling_adapter(fake).poll()
        assert values["pv2_voltage_v"] == pytest.approx(380.0)
        assert values["pv3_voltage_v"] == pytest.approx(412.0)
        assert values["pv3_power_w"] == pytest.approx(1500.0)

    async def test_illegal_address_disables_pv3_but_keeps_pv2(self):
        fake = _FakeInverter(pv3_error="Modbus exception: 2")
        adapter = _polling_adapter(fake)

        first = await adapter.poll()
        assert first["pv2_voltage_v"] == pytest.approx(380.0)
        assert "pv3_voltage_v" not in first

        fake.calls.clear()
        second = await adapter.poll()
        assert second["pv2_voltage_v"] == pytest.approx(380.0)
        # PV3 is no longer requested, and there was no per-register fallback.
        assert all(start < 4120 for start, _ in fake.calls)

    async def test_failed_pv3_chunk_has_no_per_register_fallback(self):
        fake = _FakeInverter(pv3_error="Modbus exception: 2")
        await _polling_adapter(fake).poll()
        assert [c for c in fake.calls if c[0] >= 4120] == [(4120, 4)]

    @pytest.mark.parametrize("err", [
        "Modbus exception: 11",          # gateway target failed to respond
        "Timeout reading 9 bytes",
        "Transaction ID mismatch: 5 != 6",
    ])
    async def test_transient_error_keeps_pv3_enabled(self, err):
        fake = _FakeInverter(pv3_error=err)
        adapter = _polling_adapter(fake)
        await adapter.poll()

        fake.pv3_error = None
        values = await adapter.poll()
        assert values["pv3_voltage_v"] == pytest.approx(412.0)


@pytest.mark.parametrize("msg,expected", [
    ("Modbus exception: 1", True),
    ("Modbus exception: 2", True),
    ("Modbus exception: 3", True),
    ("Modbus exception: 4", False),
    ("Modbus exception: 11", False),
    ("Modbus exception: junk", False),
    ("Timeout", False),
])
def test_is_unsupported_register_error(msg, expected):
    assert TCPModbusAdapter._is_unsupported_register_error(ValueError(msg)) is expected


# ---------------------------------------------------------------------------
# Totals
# ---------------------------------------------------------------------------

def _cache(raw):
    writer = TelemetryCacheWriter.__new__(TelemetryCacheWriter)
    return writer._format_telemetry_for_cache("TEST123", raw)


class TestTotals:
    def test_redis_pv_total_includes_pv3(self):
        out = _cache({"_device_type": "inverter", "_protocol_id": "senergy",
                      "pv1_power_w": 1000.0, "pv2_power_w": 800.0, "pv3_power_w": 600.0})
        assert out["power"]["pv3_w"] == 600.0
        assert out["power"]["pv_total_w"] == pytest.approx(2400.0)

    def test_redis_two_string_total_unchanged(self):
        out = _cache({"_device_type": "inverter", "_protocol_id": "senergy",
                      "pv1_power_w": 1000.0, "pv2_power_w": 800.0})
        assert "pv3_w" not in out["power"]
        assert out["power"]["pv_total_w"] == pytest.approx(1800.0)

    def test_redis_night_total_is_zero_not_missing(self):
        out = _cache({"_device_type": "inverter", "_protocol_id": "senergy",
                      "pv1_power_w": 0.0, "pv2_power_w": 0.0, "pv3_power_w": 0.0})
        assert out["power"]["pv_total_w"] == 0

    def test_parser_total_and_pv3_metric(self):
        from datetime import datetime, timezone
        from uuid import uuid4

        metrics = SenergyParser().parse(
            {"pv1_power_w": 1000.0, "pv2_power_w": 800.0, "pv3_power_w": 600.0},
            uuid4(), uuid4(), datetime.now(timezone.utc),
        )
        by_name = {m.metric_name: m.metric_value for m in metrics}
        assert by_name["pv3_power_w"] == 600.0
        assert by_name["pv_total_w"] == pytest.approx(2400.0)
