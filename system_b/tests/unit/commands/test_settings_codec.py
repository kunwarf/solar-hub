"""
Value handling for settings: what the API accepts (defect 1), and the
encode/decode pair that turns values into register words and back
(defects 2, 3, 7).
"""
import pytest

from device_server.registers import metadata_from_definition

from .fakes import Rig, load_map

FAMILIES = ("powdrive", "senergy")


def _writable(family):
    return [r for r in load_map(family) if r.get("id") and r.get("rw") == "RW" and not r.get("locked")]


def _meta(family, reg_id):
    return metadata_from_definition(next(r for r in load_map(family) if r.get("id") == reg_id))


# ---- defect 1: bools, ints, numeric strings and labels ----------------------

@pytest.mark.parametrize("family,reg_id,value,expected", [
    ("senergy", "grid_charge", True, 1),
    ("senergy", "grid_charge", False, 0),
    ("senergy", "grid_charge", 1, 1),
    ("senergy", "grid_charge", "1", 1),
    ("senergy", "grid_charge", "0x0001", 1),
    ("senergy", "grid_charge", "Enable", 1),
    ("senergy", "grid_charge", "disable", 0),
    ("senergy", "hybrid_work_mode", 2, 2),
    ("senergy", "hybrid_work_mode", "Time-based control", 2),
    ("powdrive", "solar_sell", True, 1),
    ("powdrive", "solar_sell", 0, 0),
    ("powdrive", "solar_sell", "0", 0),
    ("powdrive", "limit_control_function", "Zero export to CT enabled", 2),
    ("powdrive", "battery_max_charge_current_a", "50", 50),
    ("powdrive", "battery_floating_voltage_v", "53.6", 53.6),
    ("powdrive", "battery_floating_voltage_v", 54, 54),
])
def test_enum_and_number_values_are_normalised(family, reg_id, value, expected):
    canonical, error = _meta(family, reg_id).normalize_value(value)
    assert error is None
    assert canonical == expected and type(canonical) is type(expected)


@pytest.mark.parametrize("family,reg_id,value,fragment", [
    ("senergy", "grid_charge", 2, "Must be one of"),
    ("senergy", "grid_charge", "maybe", "Must be one of"),
    ("senergy", "hybrid_work_mode", 9, "Must be one of"),
    ("powdrive", "battery_low_capacity_pct", 101, "exceeds maximum 100"),
    ("powdrive", "battery_low_capacity_pct", -1, "below minimum 0"),
    ("powdrive", "battery_max_charge_current_a", "lots", "not a number"),
    ("powdrive", "battery_max_charge_current_a", None, "Unsupported value type"),
    ("powdrive", "battery_max_charge_current_a", float("nan"), "not a finite number"),
])
def test_invalid_values_are_rejected_with_a_reason(family, reg_id, value, fragment):
    canonical, error = _meta(family, reg_id).normalize_value(value)
    assert canonical is None and fragment in error


def test_validate_value_keeps_its_old_signature():
    ok, error = _meta("senergy", "grid_charge").validate_value(1)
    assert (ok, error) == (True, None)
    ok, error = _meta("senergy", "grid_charge").validate_value(7)
    assert ok is False and error


# ---- defect 8: corrected limits ---------------------------------------------

def test_powdrive_low_battery_percentage_accepts_the_documented_range():
    # Deye register 117 is [0,100] %; the map used to say min 46 / max 48.
    meta = _meta("powdrive", "battery_low_capacity_pct")
    assert meta.normalize_value(35) == (35, None)
    assert meta.normalize_value(20)[1] is None


def test_senergy_voltage_limits_are_in_volts_not_raw_units():
    meta = _meta("senergy", "stop_discharge_voltage")
    assert meta.normalize_value(46.0) == (46.0, None)
    assert "exceeds maximum" in meta.normalize_value(460)[1]


# ---- defects 2, 3, 7: one codec, both directions -----------------------------

def _sample_words(reg):
    """Raw register words that are legal for this register."""
    enc = (reg.get("encoder") or "").lower()
    if reg.get("mask") is not None:
        return [[0x0000], [0xFFFF], [0xA5A5]]
    if enc == "hhmm_decimal":
        return [[0], [630], [2359]]
    if enc == "hhmm_binary":
        return [[0], [(6 << 8) | 30], [(23 << 8) | 59]]
    if max(1, int(reg.get("size", 1))) == 2:
        return [[0, 0], [1, 4464], [0, 12000], [2, 3]]
    return [[0], [1], [4660], [5300]]


@pytest.mark.parametrize("family", FAMILIES)
def test_encode_decode_round_trip_for_every_writable_register(family):
    adapter = Rig(family).adapter
    registers = _writable(family)
    assert len(registers) > 40
    for reg in registers:
        for words in _sample_words(reg):
            value = adapter._decode_words(reg, words)
            again = adapter._encode_words(reg, value, current_words=words)
            assert again == words, (reg["id"], words, value, again)
            assert adapter._decode_words(reg, again) == value, reg["id"]


def test_senergy_time_is_decimal_hhmm_both_ways():
    adapter = Rig("senergy").adapter
    reg = next(r for r in load_map("senergy") if r["id"] == "charge_start_time_1")
    assert adapter._decode_words(reg, [1566]) == 630       # 0x061E = 06:30
    assert adapter._encode_words(reg, 630) == [1566]
    for bad in (2400, 660, -1, 12.5):
        with pytest.raises(ValueError):
            adapter._encode_words(reg, bad)


def test_u32_word_order_follows_the_protocol():
    senergy = Rig("senergy").adapter
    reg = next(r for r in load_map("senergy") if r["id"] == "maximum_feed_in_grid_power")
    assert senergy._encode_words(reg, 70000) == [1, 4464]          # high word first
    assert senergy._decode_words(reg, [1, 4464]) == 70000
    powdrive = Rig("powdrive").adapter
    assert powdrive._encode_words(dict(reg), 70000) == [4464, 1]   # Deye: low word first
    with pytest.raises(ValueError):
        senergy._encode_words(reg, 2 ** 32)


def test_signed_and_scaled_values():
    adapter = Rig("powdrive").adapter
    s16 = {"id": "x", "type": "S16", "size": 1}
    assert adapter._encode_words(s16, -5) == [0xFFFB]
    assert adapter._decode_words(s16, [0xFFFB]) == -5
    scaled = {"id": "v", "type": "U16", "size": 1, "scale": 0.01}
    assert adapter._encode_words(scaled, 56.0) == [5600]            # not 5599
    assert adapter._encode_words(scaled, 52.8) == [5280]
    with pytest.raises(ValueError, match="multiple of the register resolution"):
        adapter._encode_words(scaled, 52.805)
    with pytest.raises(ValueError, match="out of range"):
        adapter._encode_words(scaled, 700)
    with pytest.raises(ValueError, match="not a number"):
        adapter._encode_words(scaled, True)


def test_bit_field_encode_touches_only_its_bits():
    adapter = Rig("powdrive").adapter
    regs = {r["id"]: r for r in load_map("powdrive") if r.get("id")}
    # 146: bit0 enable, bits 1-7 weekdays
    assert adapter._encode_words(regs["tou_selling"], 0, [0x00FF]) == [0x00FE]
    assert adapter._encode_words(regs["tou_weekdays"], 0b0011111, [0x01FF]) == [0x013F]
    assert adapter._decode_words(regs["tou_weekdays"], [0x013F]) == 0b0011111
    # 172: bit0 grid, bit1 generator; bits 2-4 belong to other functions
    assert adapter._encode_words(regs["prog1_charge_mode"], 1, [0x001E]) == [0x001D]
    # 178: 2-bit pairs
    assert adapter._encode_words(regs["grid_peak_shaving_enable"], 3, [0x0AAA]) == [0x0ABA]
    with pytest.raises(ValueError, match="current register value"):
        adapter._encode_words(regs["tou_selling"], 1)
    with pytest.raises(ValueError, match="does not fit"):
        adapter._encode_words(regs["tou_selling"], 2, [0])
