"""
Adapter factory for creating device adapters.

Creates appropriate adapter instances based on protocol definitions,
with TCP connection wrapping for data logger communication.
"""
import asyncio
import importlib
import json
import logging
import re
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

# Serial bridge framing constants (must match ESP32 serial_bridge.py)
_MSG_COMMAND_REQUEST = 0x01
_MSG_COMMAND_RESPONSE = 0x02
_MSG_ERROR = 0x03
_MSG_PING = 0x04
_MSG_PONG = 0x05
_MAX_PAYLOAD = 65536   # JK BMS bus dumps can exceed 8 KB (multiple broadcast cycles)

from ..config import DeviceServerSettings, get_device_server_settings
from ..connection.tcp_connection import TCPConnection
from ..protocols.definitions import ProtocolDefinition, ProtocolType

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


class TCPModbusAdapter:
    """
    Modbus adapter that communicates over TCP connection.

    Wraps a TCPConnection to provide Modbus read/write operations
    for use with JsonRegisterMixin-based adapters.
    """

    def __init__(
        self,
        connection: TCPConnection,
        protocol: ProtocolDefinition,
        register_map: List[Dict[str, Any]],
    ):
        """
        Initialize the TCP Modbus adapter.

        Args:
            connection: TCP connection to device.
            protocol: Protocol definition.
            register_map: Loaded register map.
        """
        self.connection = connection
        self.protocol = protocol
        self.regs = register_map
        self.addr_offset = 0

        # Modbus settings
        self.unit_id = protocol.modbus.unit_id if protocol.modbus else 1
        self.timeout = protocol.modbus.timeout if protocol.modbus else 5.0

        # Rarely changing registers, see PollingConfig.slow_registers
        self._slow_registers = protocol.polling.slow_registers
        self._slow_interval = protocol.polling.slow_interval

        # Transaction tracking
        self._transaction_id = 0

        # Lock for serializing Modbus operations (prevents concurrent access)
        self._modbus_lock = asyncio.Lock()

        # Desync escalation counter.  A TxID mismatch of exactly -1 means
        # the response we just read belongs to the previous request — the
        # ghost-frame desync.  We first try to drain it away; if we hit
        # this state N times in a row, we force-close the TCP connection
        # so the ESP32 reconnects from scratch and both sides resync.
        # Prod data 2026-08-28 showed 70k of these mismatches over 20h,
        # all diff=-1, all on the same 5 inverters (batteries untouched).
        self._consecutive_desync = 0
        self._desync_reconnect_threshold = 20

    def _next_transaction_id(self) -> int:
        """Get next Modbus transaction ID."""
        self._transaction_id = (self._transaction_id + 1) & 0xFFFF
        return self._transaction_id

    async def _drain_stale_bytes(self) -> int:
        """
        Drain any late/stale bytes sitting in the socket receive buffer.

        Called on any Modbus operation failure. Prevents the classic
        Modbus-TCP-over-poor-network cascade where a single timeout leaves
        the device's (late) response in the TCP buffer, causing every
        subsequent request to see the stale response as its own header
        (Transaction ID mismatch) — corrupting the socket state until
        reconnection.

        Returns:
            Number of bytes drained (for logging / diagnostics).
        """
        try:
            drained = await self.connection.read_available(
                max_bytes=8192, timeout=0.1,
            )
            if drained:
                # Log the hex so we can identify what leaked. Working
                # theory (2026-08-27): the ghost bytes are the tail of a
                # previous poll's late response — e.g. an FC03 response for
                # 1 register is 11 bytes, server consumes 9, drain finds
                # the 2-byte register data.  Confirming this dictates the
                # real fix (widen server timeout beyond ESP32 RTU timeout
                # + inverter worst-case, so late responses never race the
                # next poll's window).
                hex_bytes = drained.hex() if len(drained) <= 32 else drained[:32].hex() + "..."
                logger.warning(
                    "[MODBUS] Drained %d stale byte(s) from %s after error: %s",
                    len(drained),
                    getattr(self.connection, "serial_number", None) or getattr(self.connection, "device_id", "?"),
                    hex_bytes,
                )
            return len(drained)
        except Exception as exc:
            logger.debug("[MODBUS] Drain attempt failed harmlessly: %s", exc)
            return 0

    async def _read_holding_regs(
        self,
        addr: int,
        count: int,
    ) -> List[int]:
        """
        Read holding registers.

        Args:
            addr: Starting register address.
            count: Number of registers to read.

        Returns:
            List of register values.

        Raises:
            Exception: On communication error.
        """
        import struct

        async with self._modbus_lock:
            transaction_id = self._next_transaction_id()

            # Build Modbus TCP request
            # MBAP header: Transaction ID (2) | Protocol ID (2) | Length (2) | Unit ID (1)
            # PDU: Function (1) | Start Address (2) | Quantity (2)
            pdu = struct.pack(">BHH", 0x03, addr, count)
            mbap = struct.pack(
                ">HHHB",
                transaction_id,
                0,  # Protocol ID
                len(pdu) + 1,
                self.unit_id,
            )

            request = mbap + pdu

            try:
                # Send and receive
                await self.connection.write(request, timeout=self.timeout)

                # Read response header
                header = await self.connection.read(9, timeout=self.timeout)

                # Parse MBAP
                resp_trans_id, _, length, resp_unit_id = struct.unpack(">HHHB", header[:7])

                if resp_trans_id != transaction_id:
                    diff = resp_trans_id - transaction_id
                    serial_id = (
                        getattr(self.connection, "serial_number", None)
                        or getattr(self.connection, "device_id", "?")
                    )
                    logger.warning(
                        "[MODBUS] TxID mismatch on %s: expected=%d got=%d "
                        "(diff=%+d) header=%s fc=0x%02x bc=%d",
                        serial_id,
                        transaction_id,
                        resp_trans_id,
                        diff,
                        header[:7].hex(),
                        header[7],
                        header[8],
                    )

                    # Consume the ghost frame's remaining body — but the
                    # queue may be N-deep (diff=-N).  Prod 2026-08-30
                    # showed diff=-2 stalls that b833375 couldn't clear
                    # because it consumed exactly ONE ghost per mismatch.
                    # Solution: consume this ghost's body, then keep
                    # peek-and-drain looking for either our real TxID or
                    # an empty buffer.  A negative diff of -N means there
                    # are up to N ghost frames stacked; drain until we
                    # hit the wanted TxID or the buffer is quiet for a
                    # short window (whichever comes first).
                    # Body length comes from the MBAP length field, NOT
                    # header[8]: in an exception frame (fc & 0x80) byte 8
                    # is the exception code and the frame has no body.
                    # Reading header[8] bytes there swallowed the NEXT
                    # real response and kept the desync going.
                    ghost_bc = self._mbap_remaining(header)
                    if 0 < ghost_bc <= 250:
                        try:
                            await self.connection.read(ghost_bc, timeout=self.timeout)
                        except Exception as swallow:
                            logger.debug(
                                "[MODBUS] Failed to consume ghost body (%d bytes) "
                                "for %s: %s",
                                ghost_bc, serial_id, swallow,
                            )

                    # If the ghost was more than one behind, drain until
                    # we run out.  Peek 9 more bytes; if TxID matches
                    # what we wanted, we recovered — return that data.
                    # If it doesn't match, consume ITS body and try
                    # again.  Cap iterations so a truly-broken stream
                    # doesn't spin forever.
                    if diff < -1:
                        for _ in range(abs(diff) + 2):  # small headroom
                            try:
                                peek = await self.connection.read(9, timeout=1.0)
                            except Exception:
                                break
                            peek_tid = struct.unpack(">H", peek[:2])[0]
                            peek_bc = self._mbap_remaining(peek)
                            if peek_tid == transaction_id:
                                if peek[7] & 0x80:
                                    # Our response, but it's an exception.
                                    self._consecutive_desync = 0
                                    raise ValueError(f"Modbus exception: {peek[8]}")
                                # Recovered — this is our real response.
                                # Fall through: read data and continue as
                                # if the original read had matched.
                                logger.info(
                                    "[MODBUS] Recovered from %d-deep ghost queue on %s",
                                    abs(diff), serial_id,
                                )
                                header = peek  # replace so the code below uses it
                                self._consecutive_desync = 0
                                # Read the actual data for THIS frame
                                data = await self.connection.read(peek_bc, timeout=self.timeout)
                                registers = [
                                    struct.unpack(">H", data[i:i + 2])[0]
                                    for i in range(0, len(data), 2)
                                    if i + 1 < len(data)
                                ]
                                return registers
                            # Not ours yet — drop this ghost body too
                            if 0 < peek_bc <= 250:
                                try:
                                    await self.connection.read(peek_bc, timeout=self.timeout)
                                except Exception:
                                    break

                    # Escalate on ANY consecutive desync (not just -1).
                    # A device stuck in a diff=-2 pattern needs recovery
                    # just as urgently as diff=-1.
                    self._consecutive_desync += 1
                    if self._consecutive_desync >= self._desync_reconnect_threshold:
                        logger.warning(
                            "[MODBUS] %d consecutive desyncs on %s — "
                            "force-closing socket to trigger ESP32 reconnect",
                            self._consecutive_desync, serial_id,
                        )
                        self._consecutive_desync = 0
                        try:
                            await self.connection.close()
                        except Exception:
                            pass

                    raise ValueError(
                        f"Transaction ID mismatch: {resp_trans_id} != {transaction_id}"
                    )

                # Check function code
                function_code = header[7]
                if function_code & 0x80:
                    # Exception response
                    raise ValueError(f"Modbus exception: {header[8]}")

                # Read data
                byte_count = header[8]
                data = await self.connection.read(byte_count, timeout=self.timeout)
            except Exception:
                # Drain any late response before re-raising so the next call
                # doesn't inherit a corrupted framing state.
                await self._drain_stale_bytes()
                raise

            # Successful read — clear the desync escalator so a healthy
            # run counts towards recovery rather than getting kicked out
            # by a stale counter.
            self._consecutive_desync = 0

            # Parse registers
            registers = []
            for i in range(0, len(data), 2):
                if i + 1 < len(data):
                    value = struct.unpack(">H", data[i:i + 2])[0]
                    registers.append(value)

            return registers

    @staticmethod
    def _mbap_remaining(header: bytes) -> int:
        """Bytes left to read after a 9-byte Modbus TCP header.

        MBAP length counts unit id + PDU.  The 9-byte header already holds
        unit id, function code and one more byte (byte count, or the
        exception code for fc & 0x80), so the rest is ``length - 3``.
        That is 0 for an exception frame and ``byte_count`` for a read reply.
        """
        length = int.from_bytes(header[4:6], "big")
        return max(0, length - 3)

    async def _read_write_response(self, transaction_id: int) -> None:
        """
        Read and check the answer to a write request (FC06 / FC16).

        A normal answer is 12 bytes, an exception answer only 9 (MBAP header,
        function code | 0x80, exception code).  The header is read first so
        that a refusal is reported as "Modbus exception: N" at once instead
        of as a timeout waiting for three bytes that never come.

        Raises:
            ValueError: On transaction ID mismatch or a Modbus exception.
        """
        import struct

        header = await self.connection.read(9, timeout=self.timeout)

        resp_trans_id = struct.unpack(">H", header[:2])[0]
        if resp_trans_id != transaction_id:
            raise ValueError(
                f"Transaction ID mismatch: {resp_trans_id} != {transaction_id}"
            )

        if header[7] & 0x80:
            raise ValueError(f"Modbus exception: {header[8]}")

        remaining = self._mbap_remaining(header)
        if remaining:
            await self.connection.read(remaining, timeout=self.timeout)

    async def _write_holding_u16(self, addr: int, value: int) -> None:
        """
        Write single holding register.

        Args:
            addr: Register address.
            value: Value to write.
        """
        import struct

        async with self._modbus_lock:
            logger.info(f"[SERVER->DEVICE] WRITE SINGLE addr={addr}, value={value}")
            transaction_id = self._next_transaction_id()

            # Function code 0x06: Write Single Register
            pdu = struct.pack(">BHH", 0x06, addr, value)
            mbap = struct.pack(
                ">HHHB",
                transaction_id,
                0,
                len(pdu) + 1,
                self.unit_id,
            )

            request = mbap + pdu

            try:
                await self.connection.write(request, timeout=self.timeout)

                await self._read_write_response(transaction_id)
            except Exception:
                await self._drain_stale_bytes()
                raise
            finally:
                # Also after an error: the inverter may have applied it
                self._forget_slow_values()

            logger.info(f"[SERVER<-DEVICE] WRITE SINGLE response: OK")

    async def _write_holding_u16_list(
        self,
        addr: int,
        values: List[int],
    ) -> None:
        """
        Write multiple holding registers.

        Args:
            addr: Starting register address.
            values: List of values to write.
        """
        import struct

        async with self._modbus_lock:
            logger.info(f"[SERVER->DEVICE] WRITE MULTIPLE addr={addr}, values={values}")
            transaction_id = self._next_transaction_id()

            # Function code 0x10: Write Multiple Registers
            byte_count = len(values) * 2
            pdu = struct.pack(">BHHB", 0x10, addr, len(values), byte_count)

            for value in values:
                pdu += struct.pack(">H", value)

            mbap = struct.pack(
                ">HHHB",
                transaction_id,
                0,
                len(pdu) + 1,
                self.unit_id,
            )

            request = mbap + pdu

            try:
                await self.connection.write(request, timeout=self.timeout)

                await self._read_write_response(transaction_id)
            except Exception:
                await self._drain_stale_bytes()
                raise
            finally:
                # Also after an error: the inverter may have applied it
                self._forget_slow_values()

            logger.info(f"[SERVER<-DEVICE] WRITE MULTIPLE response: OK")

    async def write_register(self, address: int, value: int, retries: int = 2) -> None:
        """
        Write single holding register (public API).

        Uses FC16 (Write Multiple Registers) even for single registers because the
        Deye/Powdrive spec mandates FC16 for all R/W registers (addresses 60-499).
        FC06 (Write Single Register) is rejected by the inverter for those addresses.

        Retries on transient failures (e.g. timeout waiting for Modbus ACK over
        RS485/TCP — the inverter may have accepted the write even if the response
        was lost, so retries are safe for idempotent register writes).

        Args:
            address: Register address.
            value: Value to write (0-65535).
            retries: Number of additional attempts after first failure (default 2).

        Raises:
            ValueError: If value is out of range.
            Exception: On communication error after all retries exhausted.
        """
        if not 0 <= value <= 65535:
            raise ValueError(f"Value {value} out of range [0, 65535]")

        last_exc: Exception = RuntimeError("no attempts made")
        for attempt in range(retries + 1):
            try:
                # Use FC16 (write multiple registers) with a single value.
                # The spec restricts registers 60-499 to FC16; FC06 is not accepted.
                await self._write_holding_u16_list(address, [value])
                if attempt > 0:
                    logger.info(
                        f"[MODBUS] Write addr={address} succeeded on attempt {attempt + 1}"
                    )
                return
            except Exception as e:
                last_exc = e
                if str(e).startswith("Modbus exception: "):
                    # The inverter answered and refused the write.  Repeating
                    # the same request cannot change that; report it now.
                    logger.error(
                        f"[MODBUS] Write addr={address} refused by device: {e}"
                    )
                    break
                if attempt < retries:
                    logger.warning(
                        f"[MODBUS] Write addr={address} attempt {attempt + 1} failed "
                        f"({type(e).__name__}: {e}), retrying in 1s..."
                    )
                    await asyncio.sleep(1.0)
                else:
                    logger.error(
                        f"[MODBUS] Write addr={address} failed after {retries + 1} attempts: "
                        f"{type(e).__name__}: {e}"
                    )
        raise last_exc

    async def write_registers(self, address: int, values: List[int]) -> None:
        """
        Write multiple holding registers (public API).

        Args:
            address: Starting register address.
            values: List of values to write (each 0-65535).

        Raises:
            ValueError: If any value is out of range.
            Exception: On communication error.
        """
        for i, val in enumerate(values):
            if not 0 <= val <= 65535:
                raise ValueError(f"Value at index {i} ({val}) out of range [0, 65535]")
        await self._write_holding_u16_list(address, values)

    # Range-consolidation config.
    # max_gap: how many empty register addresses we're willing to read as
    #   "wasted" to avoid a separate Modbus round-trip.
    #     0 = pure contiguous only — never read an address not in the map
    #     N = tolerate N-word holes between two defined registers
    #   We default to 0 so we never speculatively touch addresses the
    #   inverter didn't advertise — several Deye/Powdrive units respond
    #   with a Modbus exception if you read a reserved register, and one
    #   exception can poison the whole chunk.  A larger gap tolerance is
    #   only a win if the register map is very sparse; measure first.
    # max_chunk_size: cap per single read.  Modbus TCP allows up to 125
    #   registers; we stay well below to keep response times short (a slow
    #   inverter processes ~1-2 ms per register).
    _POLL_MAX_GAP = 0
    _POLL_MAX_CHUNK_SIZE = 60

    # Overridden per instance from the protocol definition
    _slow_registers: Any = ()
    _slow_interval: float = 300.0

    def _build_read_plan(
        self,
        registers: Optional[List[Dict[str, Any]]] = None,
        readable_spans: Optional[List[tuple]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Group readable registers into contiguous read ranges.

        Called lazily on first poll and cached on the adapter instance.
        The register map doesn't change during adapter lifetime, so the
        plan is stable.

        With ``registers`` (a subset of the register map, e.g. the settings
        one command asked for) the plan covers only those.  Two requested
        registers are then merged into one read when every address between
        them belongs to a readable register of the map, i.e. an address the
        normal poll reads anyway, or lies in one of ``readable_spans``
        ((first, last) address ranges already known to be readable in one
        request, e.g. the vetted settings chunks of a protocol).  Any other
        address is never read, so a plan cannot cross an unreadable gap.

        Reduces the number of Modbus TCP round-trips per poll cycle from
        one-per-register (127+ for a Senergy inverter) to one-per-chunk
        (~10-15).  Fewer round-trips = smaller window for late-response
        ghost bytes to leak into the next request's read window (the
        actual failure mode we're diagnosing).

        Returns:
            List of chunk dicts: {start, count, registers: [reg_dict, ...]}
        """
        subset = registers is not None
        # Addresses the poll already reads (ungrouped registers only): the
        # only addresses a subset plan may read in addition to its own.
        bridgeable: set = set()
        for first, last in (readable_spans or []) if subset else []:
            bridgeable.update(range(int(first), int(last) + 1))
        if subset:
            for reg in self.regs:
                if not reg.get("id") or reg.get("chunk_group") or reg.get("poll") is False:
                    continue
                if str(reg.get("rw", "RO")).upper() in ("WO", "Write-Only"):
                    continue
                if (reg.get("kind") or "").lower() not in ("holding", "input"):
                    continue
                try:
                    start = int(reg["addr"]) + self.addr_offset
                    bridgeable.update(range(start, start + max(1, int(reg.get("size", 1)))))
                except (KeyError, ValueError, TypeError):
                    continue

        readable: List[Dict[str, Any]] = []
        for reg in (registers if subset else self.regs):
            if not reg.get("id"):
                continue
            # Map key "poll": false = read only when somebody asks for it.
            if not subset and reg.get("poll") is False:
                continue
            if str(reg.get("rw", "RO")).upper() in ("WO", "Write-Only"):
                continue
            if (reg.get("kind") or "").lower() not in ("holding", "input"):
                continue
            try:
                addr = int(reg["addr"]) + self.addr_offset
                size = max(1, int(reg.get("size", 1)))
            except (KeyError, ValueError, TypeError):
                continue
            readable.append({
                "reg": reg, "addr": addr, "size": size,
                # Registers tagged with a chunk_group are only merged with
                # others of the same group.  Used for registers that only
                # some models of a protocol implement (e.g. Senergy PV3):
                # an exception on them must not poison a neighbouring chunk.
                "group": reg.get("chunk_group"),
            })

        # Sort by address so a linear sweep can grow chunks.
        readable.sort(key=lambda r: r["addr"])

        plan: List[Dict[str, Any]] = []
        current: Optional[Dict[str, Any]] = None

        for entry in readable:
            reg_start = entry["addr"]
            reg_end = reg_start + entry["size"] - 1  # inclusive last word

            if current is None:
                current = {
                    "start": reg_start,
                    "end": reg_end,
                    "registers": [entry],
                    "group": entry["group"],
                }
                continue

            gap = reg_start - (current["end"] + 1)
            projected_end = max(current["end"], reg_end)
            projected_count = projected_end - current["start"] + 1

            gap_ok = gap <= self._POLL_MAX_GAP
            if not gap_ok and subset and current["group"] is None:
                gap_ok = all(
                    a in bridgeable for a in range(current["end"] + 1, reg_start)
                )

            can_extend = (
                gap_ok
                and projected_count <= self._POLL_MAX_CHUNK_SIZE
                and entry["group"] == current["group"]
            )
            if can_extend:
                current["end"] = projected_end
                current["registers"].append(entry)
            else:
                plan.append(current)
                current = {
                    "start": reg_start,
                    "end": reg_end,
                    "registers": [entry],
                    "group": entry["group"],
                }

        if current is not None:
            plan.append(current)

        # Compute counts once so poll() doesn't recompute
        for chunk in plan:
            chunk["count"] = chunk["end"] - chunk["start"] + 1

        logger.log(
            logging.DEBUG if subset else logging.INFO,
            "[MODBUS] Read plan built for %s: %d chunks covering %d registers "
            "(was %d individual reads)",
            getattr(self.connection, "serial_number", None) or "?",
            len(plan),
            sum(c["count"] for c in plan),
            len(readable),
        )
        return plan

    async def poll(self) -> Dict[str, Any]:
        """
        Poll all readable registers and return telemetry data.

        Uses a cached read plan that groups contiguous registers into
        single Modbus reads, then slices the response per register.  On
        chunk failure, falls back to per-register reads for JUST that
        chunk so a single unreadable register doesn't blank neighbours.

        Returns:
            Dictionary of register ID to decoded value.
        """
        values: Dict[str, Any] = {}

        # Build (and cache) the read plan on first call.  The register map
        # is immutable per-adapter, so lazy init is fine.
        if getattr(self, "_read_plan", None) is None:
            self._read_plan = self._build_read_plan()

        for chunk in self._read_plan:
            if chunk.get("disabled"):
                continue
            if chunk.get("last_values") is not None:
                if time.monotonic() - chunk["last_read"] < self._slow_interval:
                    values.update(chunk["last_values"])
                    continue
                chunk["last_values"] = None
            chunk_values: Dict[str, Any] = {}
            try:
                chunk_words = await self._read_holding_regs(chunk["start"], chunk["count"])
            except Exception as exc:
                if chunk.get("group"):
                    # Optional, model-specific block (e.g. Senergy PV3 on a
                    # 2-MPPT unit).  Never fall back to per-register reads.
                    # If the inverter definitively rejects the address
                    # (Modbus exception 1/2/3: illegal function / address /
                    # value), stop reading it for the rest of this
                    # connection; a reconnect rebuilds the adapter and tries
                    # again.  Anything else (timeout, gateway exception 11,
                    # desync) is transient: just skip it this poll.
                    if not self._is_unsupported_register_error(exc):
                        continue
                    chunk["disabled"] = True
                    logger.info(
                        "[MODBUS] Optional register group '%s' (start=%d count=%d) "
                        "not supported by %s: %s — skipping it for this connection",
                        chunk["group"],
                        chunk["start"],
                        chunk["count"],
                        getattr(self.connection, "serial_number", None) or "?",
                        exc,
                    )
                    continue
                # Chunk-level failure: fall back to per-register reads
                # for just this chunk.  Preserves the old poll() behavior
                # of "one bad register doesn't kill the whole map".
                logger.debug(
                    "[MODBUS] Chunk read failed for %s (start=%d count=%d): %s — "
                    "falling back to per-register",
                    getattr(self.connection, "serial_number", None) or "?",
                    chunk["start"],
                    chunk["count"],
                    exc,
                )
                for entry in chunk["registers"]:
                    try:
                        regs = await self._read_holding_regs(entry["addr"], entry["size"])
                        value = self._decode_words(entry["reg"], regs)
                        values[entry["reg"]["id"]] = value
                    except Exception:
                        continue
                continue

            # Slice each register's words out of the chunk response.
            for entry in chunk["registers"]:
                offset = entry["addr"] - chunk["start"]
                end = offset + entry["size"]
                if offset < 0 or end > len(chunk_words):
                    continue
                try:
                    value = self._decode_words(entry["reg"], chunk_words[offset:end])
                    chunk_values[entry["reg"]["id"]] = value
                except Exception:
                    continue
            values.update(chunk_values)
            if self._is_slow_chunk(chunk):
                chunk["last_values"] = chunk_values
                chunk["last_read"] = time.monotonic()

        # Log summary with key metrics
        key_metrics = []
        for key in ["pv1_power_w", "pv2_power_w", "pv3_power_w", "battery_power_w", "battery_soc_pct",
                    "grid_power_w", "load_power_w", "phase_r_watt_of_eps", "inverter_temp_c"]:
            if key in values:
                val = values[key]
                if isinstance(val, float):
                    key_metrics.append(f"{key}={val:.1f}")
                else:
                    key_metrics.append(f"{key}={val}")

        if key_metrics:
            logger.info(f"Poll: {len(values)} regs | {' | '.join(key_metrics)}")

        return values

    def _is_slow_chunk(self, chunk: Dict[str, Any]) -> bool:
        """True if the whole chunk lies in one of the protocol's slow ranges."""
        return any(
            first <= chunk["start"] and chunk["end"] <= last
            for first, last in self._slow_registers
        )

    def _forget_slow_values(self) -> None:
        """Read everything again on the next poll (a setting was written)."""
        for chunk in getattr(self, "_read_plan", None) or []:
            chunk["last_values"] = None

    @staticmethod
    def _is_unsupported_register_error(exc: Exception) -> bool:
        """True if *exc* is a Modbus exception saying the register isn't there.

        Codes 1 (illegal function), 2 (illegal data address) and 3 (illegal
        data value) are permanent for a given model.  Code 11 (gateway target
        failed to respond) and timeouts are transient and return False.
        """
        msg = str(exc)
        prefix = "Modbus exception: "
        if not msg.startswith(prefix):
            return False
        try:
            return int(msg[len(prefix):].strip()) in (1, 2, 3)
        except ValueError:
            return False

    def _decode_words(self, r: Dict[str, Any], regs: List[int]) -> Any:
        """Decode register words to value."""
        t = (r.get("type") or "").lower()
        size = max(1, int(r.get("size", 1)))
        scale = r.get("scale")
        offset = r.get("offset")
        enc = (r.get("encoder") or "").lower()

        # ASCII decoder
        if enc == "ascii":
            buf = bytearray()
            for w in regs[:size]:
                w = int(w) & 0xFFFF
                buf.append((w >> 8) & 0xFF)
                buf.append(w & 0xFF)
            try:
                return bytes(buf).split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
            except Exception:
                return ""

        # Bit-field decode: the setting is some bits of a shared register
        # (map keys "mask"/"shift"), e.g. Deye 146 bit0 or the 2-bit pairs of
        # 178.  The value is those bits only.
        mask = r.get("mask")
        if mask is not None and size == 1 and regs:
            return (int(regs[0]) & int(mask)) >> int(r.get("shift", 0))

        # Numeric decode
        if size == 1 and regs:
            val = int(regs[0])
            if "s16" in t and val >= 0x8000:
                val = val - 0x10000
        elif size == 2 and regs and len(regs) >= 2:
            # Word order is manufacturer-specific, configured per protocol in protocols.yaml.
            # Powdrive/Deye: "little_endian" — regs[0] is LOW word, regs[1] is HIGH word.
            # Senergy and most others: "big_endian" — regs[0] is HIGH word (standard Modbus).
            little_endian = (
                self.protocol is not None
                and self.protocol.telemetry.u32_word_order == "little_endian"
            )
            if little_endian:
                lo, hi = regs[0], regs[1]
            else:
                hi, lo = regs[0], regs[1]
            val = (hi << 16) | lo
            if "s32" in t and val & 0x80000000:
                val = -((~val & 0xFFFFFFFF) + 1)
        else:
            val = 0

        # HHMM decoders: both normalise to decimal-HHMM integer (e.g. 630 = 06:30)
        # so the same user-facing value format works for reads and writes.
        if enc == "hhmm_decimal":
            # Powdrive stores time as decimal HHMM (e.g. 630 means 06:30).
            # Raw register value IS already in this format — return as-is.
            return int(val)
        if enc == "hhmm_binary":
            # Senergy stores time as binary-packed byte (hour<<8 | minute).
            # Normalise to decimal HHMM so the user always works in one format.
            raw_int = int(val)
            hour = (raw_int >> 8) & 0xFF
            minute = raw_int & 0xFF
            return hour * 100 + minute  # e.g. 0x061E (1566) → 630

        # Apply offset before scale: actual = (raw - offset) * scale
        if offset is not None and isinstance(val, (int, float)):
            val = val - offset

        if scale and isinstance(val, (int, float)):
            val = val * scale

        return val

    def _encode_words(
        self,
        r: Dict[str, Any],
        value: Any,
        current_words: Optional[List[int]] = None,
    ) -> List[int]:
        """
        Encode a decoded value to register words: the inverse of _decode_words.

        ``_decode_words(r, _encode_words(r, v)) == v`` and
        ``_encode_words(r, _decode_words(r, words)) == words`` for every
        writable register (bit-field registers: for the bits of the field,
        all other bits are taken from ``current_words``).

        Args:
            r: Register map entry.
            value: Value in the same form _decode_words returns (scaled
                   number, decimal HHMM for time registers, field value for
                   bit-field registers).
            current_words: Present register words.  Required for bit-field
                   registers (read-modify-write); ignored otherwise.

        Returns:
            ``size`` words in the device's word order.

        Raises:
            ValueError: If the value cannot be represented exactly.
        """
        t = (r.get("type") or "").lower()
        size = max(1, int(r.get("size", 1)))
        scale = r.get("scale")
        offset = r.get("offset")
        enc = (r.get("encoder") or "").lower()
        name = r.get("id") or r.get("addr")

        if enc == "ascii":
            raise ValueError(f"{name}: text registers cannot be written")
        if size > 2:
            raise ValueError(f"{name}: {size}-word registers cannot be written")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name}: value {value!r} is not a number")

        mask = r.get("mask")
        if mask is not None:
            mask = int(mask)
            shift = int(r.get("shift", 0))
            if size != 1:
                raise ValueError(f"{name}: bit-field registers must be one word")
            if not current_words:
                raise ValueError(
                    f"{name}: bit-field write needs the current register value"
                )
            if int(value) != value or value < 0 or (int(value) << shift) & ~mask:
                raise ValueError(
                    f"{name}: value {value} does not fit bit-field mask 0x{mask:04X}"
                )
            return [(int(current_words[0]) & ~mask & 0xFFFF) | (int(value) << shift)]

        if enc in ("hhmm_decimal", "hhmm_binary"):
            if int(value) != value:
                raise ValueError(f"{name}: time must be a whole HHMM number")
            hour, minute = divmod(int(value), 100)
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError(
                    f"{name}: {value} is not a valid HHMM time (0000-2359)"
                )
            raw = int(value) if enc == "hhmm_decimal" else (hour << 8) | minute
        else:
            # Inverse of: actual = (raw - offset) * scale
            exact = value / scale if scale else value
            if offset is not None:
                exact = exact + offset
            raw = round(exact)
            if abs(exact - raw) > 1e-6:
                raise ValueError(
                    f"{name}: {value} is not a multiple of the register "
                    f"resolution {scale}"
                )

        if size == 1:
            low, high = (-0x8000, 0x7FFF) if "s16" in t else (0, 0xFFFF)
            if not low <= raw <= high:
                raise ValueError(f"{name}: raw value {raw} out of range [{low}, {high}]")
            return [raw & 0xFFFF]

        low, high = (-0x80000000, 0x7FFFFFFF) if "s32" in t else (0, 0xFFFFFFFF)
        if not low <= raw <= high:
            raise ValueError(f"{name}: raw value {raw} out of range [{low}, {high}]")
        raw &= 0xFFFFFFFF
        hi, lo = (raw >> 16) & 0xFFFF, raw & 0xFFFF
        little_endian = (
            self.protocol is not None
            and self.protocol.telemetry.u32_word_order == "little_endian"
        )
        return [lo, hi] if little_endian else [hi, lo]


class TCPCommandAdapter:
    """
    Command-based adapter that communicates over TCP connection.

    For batteries like Pytes that use text commands.
    """

    def __init__(
        self,
        connection: TCPConnection,
        protocol: ProtocolDefinition,
        register_map: List[Dict[str, Any]],
    ):
        """
        Initialize the TCP command adapter.

        Args:
            connection: TCP connection to device.
            protocol: Protocol definition.
            register_map: Loaded register map (command definitions).
        """
        self.connection = connection
        self.protocol = protocol
        self.regs = register_map

        # Command settings
        self.line_ending = (
            protocol.command.line_ending if protocol.command else "\r\n"
        )
        self.timeout = (
            protocol.command.response_timeout if protocol.command else 5.0
        )
        self.command_delay = (
            protocol.command.command_delay if protocol.command else 0.1
        )

        # Lock ensures sequential command execution (ESP32 bridge is single-threaded)
        self._command_lock = asyncio.Lock()

        # Background task that responds to PING keepalives during idle periods
        self._keepalive_task: Optional[asyncio.Task] = None

        # Stateful stream parser for JK BMS serial bridge (reference approach):
        # accumulates raw RS485 bytes across polls, tracks current_battery_id
        # via Modbus request frames, returns latest per-unit telemetry.
        self._jkbms_stream: Optional[Any] = None

        # Voltronic: detected protocol family (PI30 / PI18), set on first poll.
        self._voltronic_pid: Optional[str] = None
        # Counter used to poll QPIWS/QPIRI at reduced frequency.
        self._voltronic_poll_count: int = 0

        # Pytes/Pylontech: per-module SOH cache. SOH changes very slowly
        # (weeks/months) so the `soh N` console command is called at most
        # once every PYTES_SOH_REFRESH_S per module and the result is
        # served from the cache in between. Each entry:
        #   {module_num: {"soh_pct": float, "cycle_count": int?}}
        self._pytes_soh_cache: Dict[int, Dict[str, float]] = {}
        self._pytes_soh_last_fetch: Dict[int, float] = {}
        # Pytes/Pylontech: cache of per-module rated capacity + model from
        # `info N`. Refreshed rarely — capacity is truly static per unit.
        #   {module_num: {"rated_ah": float, "model": str, "cell_count": int}}
        self._pytes_info_cache: Dict[int, Dict[str, Any]] = {}
        self._pytes_info_last_fetch: Dict[int, float] = {}
        # Pytes/Pylontech: cache of per-module SOH + cycle count parsed
        # from `stat N`. Refreshed every 30 min per module.
        #   {module_num: {"soh_pct": float, "cycle_count": int, ...}}
        self._pytes_stat_cache: Dict[int, Dict[str, Any]] = {}
        self._pytes_stat_last_fetch: Dict[int, float] = {}

    async def _keepalive_loop(self) -> None:
        """
        Respond to PING frames from the ESP32 during idle periods between polls.

        The ESP32 sends PING every ~30s. _send_command_framed() handles PINGs
        that arrive DURING a command (while the lock is held). This task handles
        PINGs during the idle gap between polls when no one is reading the socket.

        Without this, a PING landing in the idle window goes unanswered and the
        ESP32 disconnects after its PING timeout (~5s), reconnecting every ~35s.
        """
        while True:
            try:
                await asyncio.sleep(1.0)

                # Skip if a command is in progress — it handles PINGs itself
                if self._command_lock.locked():
                    continue

                # Non-blocking lock attempt: skip this cycle if lock is busy
                acquired = False
                try:
                    await asyncio.wait_for(
                        self._command_lock.acquire(), timeout=0.05
                    )
                    acquired = True
                except asyncio.TimeoutError:
                    continue

                try:
                    # Short timeout: just peeking for pending PING frames
                    header = await asyncio.wait_for(
                        self.connection.read(5), timeout=1.0
                    )
                    msg_type = header[0]
                    resp_len = struct.unpack(">I", header[1:5])[0]

                    # Read and discard any payload
                    if resp_len > 0:
                        await asyncio.wait_for(
                            self.connection.read(resp_len), timeout=2.0
                        )

                    if msg_type == _MSG_PING:
                        pong = struct.pack(">BI", _MSG_PONG, 0)
                        await self.connection.write(pong, timeout=2.0)
                        logger.debug("Keepalive: PING received during idle, PONG sent")
                    else:
                        logger.warning(
                            f"Keepalive: unexpected frame {msg_type:#04x} during idle"
                        )

                except asyncio.TimeoutError:
                    pass  # No data pending — normal, nothing to do
                finally:
                    if acquired:
                        self._command_lock.release()

            except asyncio.CancelledError:
                raise
            except (ConnectionError, OSError):
                break  # Connection closed, stop loop
            except Exception as e:
                logger.debug(f"Keepalive loop error: {e}")

    async def send_command_bytes(self, payload: bytes) -> Optional[bytes]:
        """
        Send a raw-bytes command via the serial bridge and return raw bytes.

        Used for binary protocols like JK BMS where the COMMAND_RESPONSE
        payload must NOT be decoded as UTF-8.

        Args:
            payload: Raw bytes to send as COMMAND_REQUEST payload.

        Returns:
            Raw response bytes or None on error.
        """
        async with self._command_lock:
            try:
                frame = struct.pack(">BI", _MSG_COMMAND_REQUEST, len(payload)) + payload
                await self.connection.write(frame, timeout=self.timeout)

                resp_header = await self.connection.read(5, timeout=self.timeout)
                msg_type = resp_header[0]
                resp_len = struct.unpack(">I", resp_header[1:5])[0]

                if resp_len > _MAX_PAYLOAD:
                    logger.warning(f"Binary framed response too large: {resp_len} bytes — closing connection to prevent framing corruption")
                    # Actually close the socket so the ESP32 reconnects fresh
                    # and both sides resync.  Prior version just raised; the
                    # outer except swallowed it and the connection stayed
                    # open with corrupt framing state forever.  Prod
                    # 2026-09-03: JK BMS was stuck 40 hours in this state,
                    # units aged out because no telemetry was arriving even
                    # though the TCP session showed ESTAB.
                    try:
                        await self.connection.close()
                    except Exception:
                        pass
                    raise ValueError(f"Response payload too large: {resp_len} bytes")

                resp_payload = b""
                if resp_len > 0:
                    resp_payload = await self.connection.read(resp_len, timeout=self.timeout)

                if msg_type == _MSG_COMMAND_RESPONSE:
                    return resp_payload
                elif msg_type == _MSG_ERROR:
                    logger.warning(
                        f"Serial bridge returned error: {resp_payload.decode('utf-8', errors='replace')}"
                    )
                    return None
                else:
                    logger.warning(f"Unexpected binary response frame type: {msg_type:#04x}")
                    return None

            except Exception as e:
                logger.debug(f"Binary framed command error: {e}")
                return None

    async def send_command(self, command: str) -> Optional[str]:
        """
        Send command and get response.

        Dispatches to framed protocol (bridged ESP32 serial connection) or
        raw text protocol (direct serial-to-TCP converters) based on
        whether the underlying connection is a serial bridge.

        Args:
            command: Command string.

        Returns:
            Response string or None.
        """
        if self.connection.bridged:
            return await self._send_command_framed(command)
        return await self._send_command_raw(command)

    async def _send_command_framed(self, command: str) -> Optional[str]:
        """
        Send command using ESP32 serial bridge length-prefixed framing.

        Frame format: [MSG_TYPE: 1B][LENGTH: 4B big-endian][PAYLOAD: LENGTH B]

        Args:
            command: Command string to forward to the battery.

        Returns:
            Response string or None on error.
        """
        async with self._command_lock:
            try:
                payload = command.encode("utf-8")
                frame = struct.pack(">BI", _MSG_COMMAND_REQUEST, len(payload)) + payload
                await self.connection.write(frame, timeout=self.timeout)

                # Read 5-byte response frame header, handling PING transparently
                while True:
                    resp_header = await self.connection.read(5, timeout=self.timeout)
                    msg_type = resp_header[0]
                    resp_len = struct.unpack(">I", resp_header[1:5])[0]

                    if msg_type == _MSG_PING:
                        # ESP32 keepalive — send PONG and wait for the real response
                        pong = struct.pack(">BI", _MSG_PONG, 0)
                        await self.connection.write(pong, timeout=self.timeout)
                        logger.debug("Serial bridge PING received, PONG sent")
                        continue

                    break

                if resp_len > _MAX_PAYLOAD:
                    logger.warning(f"Framed response too large: {resp_len} bytes")
                    return None

                resp_payload = b""
                if resp_len > 0:
                    resp_payload = await self.connection.read(
                        resp_len, timeout=self.timeout
                    )

                if msg_type == _MSG_COMMAND_RESPONSE:
                    return resp_payload.decode("utf-8", errors="replace")
                elif msg_type == _MSG_ERROR:
                    error_msg = resp_payload.decode("utf-8", errors="replace")
                    logger.warning(f"Serial bridge returned error: {error_msg}")
                    return None
                else:
                    logger.warning(
                        f"Unexpected response frame type: {msg_type:#04x}"
                    )
                    return None

            except Exception as e:
                logger.debug(f"Framed command error: {e}")
                return None

    async def _send_command_raw(self, command: str) -> Optional[str]:
        """
        Send command using raw text protocol (direct serial-to-TCP converter).

        Reads response lines until a prompt character ('>') is detected.

        Args:
            command: Command string.

        Returns:
            Response string or None.
        """
        try:
            cmd_bytes = (command + self.line_ending).encode("utf-8")
            await self.connection.write(cmd_bytes, timeout=self.timeout)

            # Read response lines until prompt
            response_lines = []
            try:
                while True:
                    line = await asyncio.wait_for(
                        self.connection.read_until(
                            self.line_ending.encode("utf-8"),
                            timeout=self.timeout,
                        ),
                        timeout=self.timeout,
                    )
                    decoded = line.decode("utf-8", errors="replace").strip()
                    if decoded:
                        response_lines.append(decoded)
                    if decoded.startswith(">"):
                        break
            except asyncio.TimeoutError:
                pass

            return "\n".join(response_lines) if response_lines else None

        except Exception as e:
            logger.debug(f"Raw command error: {e}")
            return None

    async def execute_voltronic_command(
        self,
        command_type: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Execute a Voltronic serial command and return success/failure.

        Builds the command string from the definition template, appends the
        CRC-XMODEM frame, sends it via the serial bridge, and checks whether
        the response contains '(ACK' (success) or '(NAK' (device rejected).

        Args:
            command_type: High-level command name (from VOLTRONIC_COMMANDS).
            params:       Dict of parameter values (e.g., {"priority": 1}).

        Returns:
            Dict with keys:
              success   – bool
              command   – the raw command string sent (e.g. "POP01")
              response  – stripped response data string
              error     – error message on failure (absent on success)
        """
        # Import here to avoid circular import; command_definitions is in commands/
        from ..commands.command_definitions import VOLTRONIC_COMMANDS

        params = params or {}

        # Settings page: read all settings / change several with verification.
        if command_type == "query_settings":
            return await self._voltronic_query_settings(params)
        if command_type == "update_settings":
            return await self._voltronic_update_settings(params)

        cmd_def = VOLTRONIC_COMMANDS.get(command_type)
        if not cmd_def:
            available = ["query_settings", "update_settings"] + list(VOLTRONIC_COMMANDS.keys())
            return {
                "success": False,
                "command": command_type,
                "error": f"Unknown Voltronic command '{command_type}'. "
                         f"Available: {available}",
            }
        if cmd_def.get("locked"):
            return {
                "success": False,
                "command": command_type,
                "error": cmd_def["locked"],
            }

        # Resolve named string values to their integer codes
        # e.g. priority="solar" → 1 for set_output_priority
        named_values = cmd_def.get("values", {})
        resolved_params: Dict[str, Any] = {}
        for k, v in params.items():
            if isinstance(v, str) and v in named_values:
                resolved_params[k] = named_values[v]
            else:
                resolved_params[k] = v

        # Map the canonical param name to 'value' for simple single-param templates
        canonical_param = cmd_def.get("param")
        if canonical_param and canonical_param in resolved_params:
            resolved_params["value"] = resolved_params[canonical_param]
        elif canonical_param and canonical_param in params:
            resolved_params["value"] = params[canonical_param]

        # Validate numeric range
        raw_value = resolved_params.get("value")
        if raw_value is not None and cmd_def.get("param_type") in ("int", "float"):
            conv = int if cmd_def["param_type"] == "int" else float
            try:
                raw_value = conv(raw_value)
                resolved_params["value"] = raw_value
            except (ValueError, TypeError) as e:
                return {"success": False, "command": command_type, "error": str(e)}

            min_v = cmd_def.get("min_value")
            max_v = cmd_def.get("max_value")
            if min_v is not None and raw_value < min_v:
                return {
                    "success": False,
                    "command": command_type,
                    "error": f"{canonical_param} {raw_value} is below minimum {min_v}",
                }
            if max_v is not None and raw_value > max_v:
                return {
                    "success": False,
                    "command": command_type,
                    "error": f"{canonical_param} {raw_value} exceeds maximum {max_v}",
                }

        # Template placeholders the caller may omit (parallel machine number)
        for name, default in (cmd_def.get("defaults") or {}).items():
            given = resolved_params.get(name, default)
            if isinstance(given, bool) or not isinstance(given, int) or not 0 <= given <= 9:
                return {
                    "success": False,
                    "command": command_type,
                    "error": f"{name} must be a whole number from 0 to 9, got {given!r}",
                }
            resolved_params[name] = given

        # Build the command string from template
        try:
            cmd_str = cmd_def["cmd_template"].format(**resolved_params)
        except KeyError as e:
            return {
                "success": False,
                "command": command_type,
                "error": f"Missing parameter {e} for command '{command_type}'",
            }

        # Send the framed command and read response
        logger.info(
            "Voltronic command: sending %r to device %s",
            cmd_str, self.protocol.protocol_id
        )
        raw_resp = await self.send_command_bytes(_build_voltronic_cmd(cmd_str))
        response_str = _strip_voltronic_frame(raw_resp) if raw_resp else None

        if response_str is not None and response_str.upper().startswith("ACK"):
            logger.info("Voltronic command %r: ACK received", cmd_str)
            return {
                "success": True,
                "command": cmd_str,
                "response": "(ACK",
            }
        else:
            reason = f"(NAK" if response_str and "NAK" in response_str.upper() else \
                     f"no response" if not raw_resp else \
                     f"unexpected response: {response_str!r}"
            logger.warning(
                "Voltronic command %r failed: %s (device %s)",
                cmd_str, reason, self.protocol.protocol_id
            )
            return {
                "success": False,
                "command": cmd_str,
                "error": reason,
            }

    # ------------------------------------------------------------------
    # Voltronic settings (query_settings / update_settings)
    # ------------------------------------------------------------------

    async def _voltronic_read_settings(
        self,
        keys: List[str],
    ) -> tuple[Dict[str, Any], Dict[str, str]]:
        """
        Read the current value of the given setting ids from the inverter.

        One QPIRI covers every non-flag setting; one QFLAG is added only when
        a flag setting (buzzer, overload bypass, ...) is among ``keys``.

        Returns:
            (values, errors): ``values`` maps setting id to its decoded value,
            ``errors`` maps each id that could not be read to the reason.

        Raises:
            RuntimeError: If the device family is not supported.
        """
        from ..commands.command_definitions import (
            VOLTRONIC_COMMANDS,
            decode_voltronic_setting,
        )

        if self._voltronic_pid is None:
            self._voltronic_pid = await self._voltronic_detect_protocol() or "PI30"
        pid = self._voltronic_pid
        if pid != "PI30":
            raise RuntimeError(
                f"Settings are implemented for the PI30/PI30MAX command set only; "
                f"this inverter reports {pid}"
            )

        values: Dict[str, Any] = {}
        errors: Dict[str, str] = {}

        qpiri_keys = [k for k in keys if "qpiri_field" in VOLTRONIC_COMMANDS[k]]
        flag_keys = [k for k in keys if "qflag" in VOLTRONIC_COMMANDS[k]]

        if qpiri_keys:
            fields = await self._poll_voltronic_settings(pid)
            for key in qpiri_keys:
                field = VOLTRONIC_COMMANDS[key]["qpiri_field"]
                if not fields:
                    errors[key] = "No answer to QPIRI"
                elif field not in fields:
                    errors[key] = f"QPIRI answer has no field '{field}'"
                else:
                    values[key] = decode_voltronic_setting(key, fields[field])

        if flag_keys:
            raw = await self.send_command_bytes(_build_voltronic_cmd("QFLAG"))
            data = _strip_voltronic_frame(raw) if raw else None
            flags = _parse_voltronic_flags(data) if data else {}
            for key in flag_keys:
                letter = VOLTRONIC_COMMANDS[key]["qflag"]
                if not flags:
                    errors[key] = "No answer to QFLAG"
                elif letter not in flags:
                    errors[key] = f"QFLAG answer has no flag '{letter}'"
                else:
                    values[key] = decode_voltronic_setting(key, flags[letter])

        return values, errors

    async def _voltronic_query_settings(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        query_settings for a Voltronic inverter.

        params: optional ``setting_keys`` (list of setting ids) to limit the read.
        """
        from ..commands.command_definitions import (
            VOLTRONIC_COMMANDS,
            get_voltronic_setting_keys,
        )

        all_keys = get_voltronic_setting_keys()
        requested = params.get("setting_keys") or None
        errors: Dict[str, str] = {}
        if requested:
            keys = [k for k in all_keys if k in set(requested)]
            for k in requested:
                if k not in all_keys:
                    errors[k] = f"Unknown setting '{k}'"
        else:
            keys = all_keys

        try:
            values, read_errors = await self._voltronic_read_settings(keys)
        except RuntimeError as e:
            return {"success": False, "command": "query_settings", "error": str(e)}
        errors.update(read_errors)

        result: Dict[str, Any] = {
            "success": bool(values),
            "command": "query_settings",
            "settings": values,
            "read_only": {
                k: VOLTRONIC_COMMANDS[k]["locked"]
                for k in keys if VOLTRONIC_COMMANDS[k].get("locked")
            },
            "errors": errors,
        }
        if not values:
            result["error"] = (
                "No setting could be read (inverter did not answer QPIRI/QFLAG)"
                if keys else "None of the requested settings exist"
            )
        return result

    async def _voltronic_update_settings(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        update_settings for a Voltronic inverter.

        Validates every entry first (nothing is sent if one is invalid), reads
        the current values (QPIRI, plus QFLAG when a flag is involved), sends
        one command per value that actually changes, checks ACK/NAK, then
        reads once more to verify.  A value the inverter refused or did not
        keep causes the values this call changed to be sent back.

        Returns the same per-setting ``results`` as the Modbus path:
        status saved / rejected / not_confirmed / not_written / rolled_back.
        """
        from ..commands.command_definitions import (
            VOLTRONIC_COMMANDS,
            resolve_voltronic_setting,
        )

        requested = params.get("settings") or {}
        results: Dict[str, Dict[str, Any]] = {}

        def finish(error: Optional[str] = None) -> Dict[str, Any]:
            failed = [k for k, r in results.items() if r["status"] != "saved"]
            if failed and not error:
                error = "; ".join(
                    f"{k}: {results[k].get('error') or results[k]['status']}" for k in failed
                )
            return {
                "success": not failed and not error,
                "command": "update_settings",
                "settings": {k: r["value"] for k, r in results.items() if r["status"] == "saved"},
                "results": results,
                "error": error,
            }

        if not isinstance(requested, dict):
            return finish("settings must be an object of {setting id: value}")
        if not requested:
            return finish()

        # 1. Validate everything before touching the inverter.
        resolved: Dict[str, Dict[str, Any]] = {}
        for key, value in requested.items():
            item, error = resolve_voltronic_setting(key, value)
            results[key] = {"status": "rejected", "requested": value, "value": None,
                            "previous": None, "changed": False, "error": error}
            if item:
                resolved[key] = item
        # Two ids that drive the same value must agree.
        by_field: Dict[str, str] = {}
        for key, item in resolved.items():
            field = VOLTRONIC_COMMANDS[key].get("qpiri_field") or VOLTRONIC_COMMANDS[key]["qflag"]
            other = by_field.setdefault(field, key)
            if other != key and resolved[other]["value"] != item["value"]:
                for k in (key, other):
                    results[k]["error"] = (
                        f"Conflicts with '{other if k == key else key}': both set the same inverter value"
                    )
        invalid = [k for k, r in results.items() if r["error"]]
        if invalid:
            for key, r in results.items():
                if not r["error"]:
                    r["status"] = "not_written"
                    r["error"] = "Not sent: other settings in this request were rejected"
            return finish(
                "Nothing was changed. " + "; ".join(f"{k}: {results[k]['error']}" for k in invalid)
            )

        # 2. Current values.
        try:
            current, read_errors = await self._voltronic_read_settings(list(resolved))
        except RuntimeError as e:
            for r in results.values():
                r.update(status="not_written", error=str(e))
            return finish(f"Nothing was changed. {e}")
        if read_errors:
            for key, r in results.items():
                r.update(status="not_written",
                         error=read_errors.get(key) or "Not sent: current values could not be read")
            return finish(
                "Nothing was changed: current values could not be read ("
                + "; ".join(f"{k}: {e}" for k, e in read_errors.items()) + ")"
            )

        def same(a: Any, b: Any) -> bool:
            if isinstance(a, float) or isinstance(b, float):
                try:
                    return abs(float(a) - float(b)) < 0.05
                except (TypeError, ValueError):
                    return False
            return a == b

        # 3. Send only what changes.
        sent: List[str] = []          # ACKed
        unknown: List[str] = []       # sent, no answer
        stop_reason: Optional[str] = None
        for key, item in resolved.items():
            r = results[key]
            r.update(requested=item["value"], previous=current[key], value=current[key], error=None)
            if same(current[key], item["value"]):
                r["status"] = "saved"
                continue
            if stop_reason:
                r.update(status="not_written", error=f"Not sent: {stop_reason}")
                continue
            r["changed"] = True
            outcome = await self.execute_voltronic_command(item["command_type"], item["params"])
            r["command"] = outcome.get("command")
            if outcome["success"]:
                sent.append(key)
            elif outcome.get("error") == "no response":
                unknown.append(key)
                r["error"] = "Inverter did not answer the command"
                stop_reason = f"'{key}' got no answer from the inverter"
            else:
                r.update(status="rejected",
                         error=f"Inverter refused {outcome.get('command')}: {outcome.get('error')}")
                stop_reason = f"'{key}' was refused by the inverter"

        # 4. One read to verify what was sent.
        touched = sent + unknown
        if touched:
            after: Dict[str, Any] = {}
            verify_errors: Dict[str, str] = {}
            check = touched
            for attempt in (1, 2):
                if attempt == 2:
                    # Once more: read what could not be read, and send again
                    # what got no answer and did not arrive.
                    lost = [k for k in unknown
                            if k in after and same(after[k], results[k]["previous"])]
                    check = lost + [k for k in touched if k not in after]
                    if not check:
                        break
                    await asyncio.sleep(1.0)
                    for key in lost:
                        item = resolved[key]
                        await self.execute_voltronic_command(item["command_type"], item["params"])
                try:
                    values, errors = await self._voltronic_read_settings(check)
                except RuntimeError as e:  # family cannot change mid-command
                    values, errors = {}, {k: str(e) for k in check}
                after.update(values)
                verify_errors = errors
            for key in touched:
                r = results[key]
                if key in verify_errors or key not in after:
                    r.update(status="not_confirmed", value=None,
                             error=(r.get("error") or "Command acknowledged")
                             + f", but the read-back failed ({verify_errors.get(key, 'no value')})")
                    continue
                r["value"] = after[key]
                if same(after[key], resolved[key]["value"]):
                    r.update(status="saved", error=None)
                else:
                    r.update(status="rejected",
                             error=(r.get("error") or "Inverter acknowledged the command")
                             + f", but the value read back is {after[key]!r}")

        # 5. Atomic intent: if anything was refused, put back what this call changed.
        if any(r["status"] == "rejected" for r in results.values()):
            for key in touched:
                r = results[key]
                if r["status"] != "saved":
                    continue
                item, error = resolve_voltronic_setting(key, r["previous"])
                outcome = (
                    await self.execute_voltronic_command(item["command_type"], item["params"])
                    if item else {"success": False, "error": error}
                )
                if outcome["success"]:
                    r.update(status="rolled_back", value=r["previous"],
                             error="Restored to the previous value because another setting was refused")
                else:
                    r["error"] = (
                        "Saved, but restoring the previous value failed after another "
                        f"setting was refused: {outcome.get('error')}"
                    )
                    r["rollback_failed"] = True

        return finish()

    async def poll(self) -> Dict[str, Any]:
        """
        Poll device using command-based protocol.


        Returns:
            Dictionary of parsed telemetry values.
        """
        # Ensure idle PING responder is running for serial bridge connections
        if self.connection.bridged and (
            self._keepalive_task is None or self._keepalive_task.done()
        ):
            self._keepalive_task = asyncio.create_task(
                self._keepalive_loop(),
                name=f"keepalive-{id(self)}",
            )

        values: Dict[str, Any] = {}
        pid = self.protocol.protocol_id.lower()

        # For Pytes/Pylontech text-command batteries
        if "pytes" in pid or "pylontech" in pid:
            # Wake-up: ensure the console is at a clean prompt before commands
            await self.send_command("")

            # Step 1 — get all module summaries in one shot
            pwr_resp = await self.send_command("pwr")
            if pwr_resp:
                parsed = _parse_pylontech_pwr(pwr_resp)
                values.update(parsed)

            # Step 2 — per-cell voltages from `bat N`, plus per-module
            # health metrics from `stat N` and `info N`.
            #
            # Sources on this firmware (verified via live console output):
            #   - `info N` → Specification field ("48V/100AH") gives the
            #     rated capacity in Ah per module. Static — cached 24 h.
            #   - `stat N` → "SOH" (0-100) and "CYCLE Times" fields give
            #     per-module SOH% and cycle count. Cached 30 min.
            #   - Remaining Ah is computed as ``rated_ah × soc_pct / 100``
            #     which tracks the BMS-reported SOC and avoids the drift
            #     seen when averaging per-cell coulomb counts.
            modules = values.get("battery_units", [])
            all_cells: List[Dict[str, Any]] = []
            now_ts = time.time()
            for unit_data in modules:
                module_num = unit_data["unit"]
                bat_resp = await self.send_command(f"bat {module_num}")
                if bat_resp:
                    cells = _parse_pylontech_bat_cells(bat_resp, module_num)
                    all_cells.extend(cells)
                    # Derive per-module power from voltage × current
                    unit_data["power_w"] = (
                        unit_data.get("voltage_v", 0)
                        * unit_data.get("current_a", 0)
                    )

                # `info N`: refresh at most once per 24 h. Capacity spec
                # doesn't change; hitting the console every poll is waste.
                last_info_ts = self._pytes_info_last_fetch.get(module_num, 0.0)
                if now_ts - last_info_ts > 86400.0:
                    info_resp = await self.send_command(f"info {module_num}")
                    if info_resp:
                        parsed_info = _parse_pylontech_info(info_resp)
                        if parsed_info:
                            self._pytes_info_cache[module_num] = parsed_info
                    self._pytes_info_last_fetch[module_num] = now_ts

                # `stat N`: refresh every 30 min per module. SOH and cycle
                # count move on the scale of weeks, no need to poll faster.
                last_stat_ts = self._pytes_stat_last_fetch.get(module_num, 0.0)
                if now_ts - last_stat_ts > 1800.0:
                    stat_resp = await self.send_command(f"stat {module_num}")
                    if stat_resp:
                        parsed_stat = _parse_pylontech_stat(stat_resp)
                        if parsed_stat:
                            self._pytes_stat_cache[module_num] = parsed_stat
                    self._pytes_stat_last_fetch[module_num] = now_ts

                # Apply cached info + stat to this unit's data
                info = self._pytes_info_cache.get(module_num, {})
                stat = self._pytes_stat_cache.get(module_num, {})

                rated_ah = info.get("rated_ah")
                if rated_ah is not None:
                    unit_data["total_ah"] = float(rated_ah)
                    # Compute remaining from BMS-reported SOC.
                    soc = unit_data.get("soc_pct")
                    if soc is not None and 0 <= soc <= 100:
                        unit_data["remaining_ah"] = round(
                            float(rated_ah) * float(soc) / 100.0, 2
                        )

                if "soh_pct" in stat:
                    unit_data["soh_pct"] = stat["soh_pct"]
                if "cycle_count" in stat:
                    unit_data["cycle_count"] = stat["cycle_count"]

                # Per-module health assessment — combines stat counters
                # with cell-voltage imbalance to produce a status verdict
                # and a list of specific concerns for the UI.
                module_cell_mv: List[int] = []
                if bat_resp:
                    for cell_row in cells:
                        v = cell_row.get("voltage_v")
                        if v is not None:
                            module_cell_mv.append(int(v * 1000))
                if stat or module_cell_mv:
                    unit_data["health"] = _assess_pytes_module_health(
                        stat, module_cell_mv
                    )

                # Nameplate — model, firmware, mfr date, barcode etc.
                # Static per module; exposed on every poll so the frontend
                # detail page has everything in a single fetch.
                if info:
                    unit_data["nameplate"] = info

                # Raw event counters — the frontend detail page renders
                # non-zero counters in a table. Excludes SOH% + cycle
                # count which are already promoted to first-class fields.
                if stat:
                    events = {k: v for k, v in stat.items()
                              if k not in ("soh_pct", "cycle_count")}
                    if events:
                        unit_data["events"] = events

            if all_cells:
                values["battery_cells"] = all_cells

            logger.debug(
                f"Pylontech stack: {len(modules)} module(s), "
                f"{len(all_cells)} cells total"
            )

        # Voltronic inverters (PI30 / PI18) — serial bridge path only.
        # Protocol family is detected via QPI on first poll; subsequent polls
        # use QPIGS (PI30) or GS (PI18), QMOD, and QPIWS.
        elif "voltronic" in pid:
            values = await self._poll_voltronic()

        # For JK BMS serial bridge: reference approach — ESP32 is a dumb byte
        # pipe returning a burst of raw RS485 bytes per poll.  The stateful
        # JKBMSStreamParser accumulates these across polls, tracks
        # current_battery_id via Modbus request frames, and returns the
        # latest per-unit telemetry (battery_units / battery_cells lists).
        elif "jkbms_serial" in pid or ("jkbms" in pid and self.connection.bridged):
            if self._jkbms_stream is None:
                from ..telemetry.jkbms_parser import JKBMSStreamParser
                self._jkbms_stream = JKBMSStreamParser(cells_per_bms=16)

            raw = await self.send_command_bytes(b"")
            if raw:
                self._jkbms_stream.feed(raw)
                logger.debug(
                    f"JK BMS stream: fed {len(raw)} bytes, "
                    f"units={self._jkbms_stream.unit_count}, "
                    f"cycles={self._jkbms_stream.cycle_count}"
                )

            result = self._jkbms_stream.get_result()
            if result:
                values.update(result)

        return values

    async def _voltronic_detect_protocol(self) -> Optional[str]:
        """
        Detect Voltronic protocol family.

        Step 1 — Seed from registered protocol_id (fastest, most reliable).
                 If the device was registered as 'voltronic_pi17', return 'PI17'.
        Step 2 — Send QPI and parse standard '(' frame response.
        Step 3 — If QPI returns a SEC '^D' frame, parse it as SEC format.
        Returns None on complete failure (caller defaults to 'PI30').
        """
        # Step 1: use registered protocol_id if it contains a known family tag
        pid_reg = self.protocol.protocol_id.upper()
        for family in ("PI34", "PI18", "PI17", "PI16", "PI41", "PI30"):
            if family in pid_reg:
                logger.info("Voltronic: protocol family %s from registry", family)
                return family

        # Step 2: query device via QPI (standard frame format)
        raw = await self.send_command_bytes(_build_voltronic_cmd("QPI"))
        if raw:
            # Standard frame response starts with '('
            data = _strip_voltronic_frame(raw)
            if data:
                data_upper = data.upper()
                for family in ("PI34", "PI18", "PI17", "PI16", "PI41", "PI30"):
                    if family in data_upper:
                        logger.info("Voltronic: detected protocol %s via QPI", family)
                        return family

            # SEC frame response starts with '^D' — device is PI17 or PI18-InfiniSolar
            if raw.startswith(b"^D"):
                sec_data = _strip_sec_frame(raw)
                if sec_data:
                    sec_upper = sec_data.upper()
                    for family in ("PI18", "PI17", "PI16"):
                        if family in sec_upper:
                            logger.info(
                                "Voltronic: detected SEC protocol %s via QPI", family
                            )
                            return family
                # SEC device but couldn't parse family — try the SEC PI command
                sec_raw = await self.send_command_bytes(_build_sec_cmd("PI"))
                sec_resp = _strip_sec_frame(sec_raw)
                if sec_resp:
                    for family in ("PI18", "PI17"):
                        if family in sec_resp.upper():
                            logger.info(
                                "Voltronic: identified SEC protocol %s", family
                            )
                            return family
                logger.warning(
                    "Voltronic: SEC device but unrecognised protocol, defaulting to PI17"
                )
                return "PI17"

        logger.warning("Voltronic: QPI failed or unrecognised response, defaulting to PI30")
        return "PI30"

    async def _poll_voltronic(self) -> Dict[str, Any]:
        """
        Poll a Voltronic inverter/charger via the ESP8266/ESP32 serial bridge.

        Step 1  — Detect protocol family on first poll only (registry → QPI → SEC PI).
        Step 2  — Query general status (command depends on family):
                    PI30 / PI16 / PI41 → QPIGS (standard frame, space-separated)
                    PI18               → GS     (standard frame, space-separated, ×10)
                    PI17               → ^P003GS (SEC frame, comma-separated)
                    PI34               → QPIGS (standard frame, 11 fields)
        Step 3  — Query working mode (QMOD) every poll (PI30/PI16/PI34).
        Step 4  — Query warning status (QPIWS) every 5th poll (PI30/PI16/PI34).
        Step 5  — Derive battery_power_w and grid_power_w.
        """
        # Step 1: protocol detection (once per connection)
        if self._voltronic_pid is None:
            self._voltronic_pid = await self._voltronic_detect_protocol() or "PI30"

        pid = self._voltronic_pid
        values: Dict[str, Any] = {"voltronic_protocol_id": pid}

        # Step 2: general status query
        if pid == "PI18":
            # Axpert MAX — standard frame, 28 space-separated fields, int×10 encoding
            raw = await self.send_command_bytes(_build_voltronic_cmd("GS"))
            data = _strip_voltronic_frame(raw)
            if data:
                values.update(_parse_voltronic_fields(data, _PI18_GS_FIELDS))

        elif pid == "PI17":
            # InfiniSolar 5KW — SEC frame, 28 comma-separated fields
            raw = await self.send_command_bytes(_build_sec_cmd("GS"))
            data = _strip_sec_frame(raw)
            if data:
                values.update(_parse_sec_fields(data, _PI17_SEC_GS_FIELDS))
            # PI17 grid_power_w is a direct field from the SEC response; skip computed
            # battery power: signed current field (battery_current_a, +=charging)
            bat_v = values.get("battery_voltage_v")
            bat_a = values.get("battery_current_a")
            if bat_v is not None and bat_a is not None:
                # PI17 convention: positive current = charging → negate to positive_discharging
                values["battery_power_w"] = round(-float(bat_a) * float(bat_v), 1)

        elif pid == "PI16":
            # SUNNY protocol — standard frame, 22 space-separated fields, 3 MPPT
            raw = await self.send_command_bytes(_build_voltronic_cmd("QPIGS"))
            data = _strip_voltronic_frame(raw)
            if data:
                values.update(_parse_voltronic_fields(data, _PI16_QPIGS_FIELDS))
            # PI16 has no battery current field; battery_power_w stays None/absent
            # grid_power_w will be computed in Step 5 if output power is available

        elif pid == "PI34":
            # MPPT-3000 charge controller — standard frame, 11 fields, no AC data
            raw = await self.send_command_bytes(_build_voltronic_cmd("QPIGS"))
            data = _strip_voltronic_frame(raw)
            if data:
                values.update(_parse_voltronic_fields(data, _PI34_QPIGS_FIELDS))

        else:
            # PI30, PI41, PI30MAX, PI30REVO, PI30_HS/MS/MSX — standard frame, QPIGS
            # All use identical first 16 fields; shorter variants (17 vs 21) are handled
            # gracefully — parser silently ignores fields beyond the response length.
            raw = await self.send_command_bytes(_build_voltronic_cmd("QPIGS"))
            data = _strip_voltronic_frame(raw)
            if data:
                values.update(_parse_voltronic_fields(data, _PI30_QPIGS_FIELDS))

        # Step 3: working mode (not applicable to PI17 which has inverter_mode field,
        # and PI34 which is a charge controller without operating modes)
        if pid not in ("PI17", "PI34"):
            raw = await self.send_command_bytes(_build_voltronic_cmd("QMOD"))
            mode_data = _strip_voltronic_frame(raw)
            if mode_data:
                values["working_mode_raw"] = mode_data[:1]

        # Step 4: less-frequent commands (5th-poll and 30th-poll cadences)
        self._voltronic_poll_count += 1

        # Warning/fault status every 5th poll; PI17 exposes fault_code in GS response
        if self._voltronic_poll_count % 5 == 1 and pid != "PI17":
            raw = await self.send_command_bytes(_build_voltronic_cmd("QPIWS"))
            ws_data = _strip_voltronic_frame(raw)
            if ws_data:
                values["warning_status_raw"] = ws_data

        # Rated settings (QPIRI / PIRI) every 30th poll (~5 min at 10 s interval)
        # Settings rarely change — no need to read every poll.
        if self._voltronic_poll_count % 30 == 1:
            settings = await self._poll_voltronic_settings(pid)
            values.update(settings)

        # Step 5: derived quantities (battery_power_w already set for PI17/PI18 direction)
        if pid not in ("PI17", "PI34"):
            _compute_voltronic_battery_power(values)
        if pid not in ("PI17", "PI34"):
            _compute_voltronic_grid_power(values)

        logger.debug(
            "Voltronic %s poll: %d fields, bat_pwr=%.0fW, grid_pwr=%.0fW",
            pid,
            len(values),
            values.get("battery_power_w", 0),
            values.get("grid_power_w", 0),
        )
        return values

    async def _poll_voltronic_settings(self, pid: str) -> Dict[str, Any]:
        """
        Query inverter rated settings via QPIRI (standard families) or PIRI (PI17 SEC).

        Returns a dict of configuration fields to merge into the telemetry record.
        Returns an empty dict on any communication failure (non-critical).

        Settings covered:
          - Rated output voltage/frequency/current/power
          - Battery type, nominal/bulk/float/recharge/under voltages
          - Max AC charging current, total charging current
          - Output source priority (utility / solar / SBU)
          - Charger source priority (utility / solar / solar+utility / solar-only)
          - Machine type (grid-tie / off-grid / hybrid)
          - Topology (transformerless / transformer)
        """
        values: Dict[str, Any] = {}

        try:
            if pid == "PI17":
                # SEC format: ^P004PIRI\r
                raw = await self.send_command_bytes(_build_sec_cmd("PIRI"))
                data = _strip_sec_frame(raw)
                if data:
                    values.update(_parse_sec_fields(data, _PI17_SEC_PIRI_FIELDS))

            elif pid == "PI34":
                # PI34 (charge controller) uses QPIRI with different field meanings
                # but same frame format; field layout matches PI30 subset
                raw = await self.send_command_bytes(_build_voltronic_cmd("QPIRI"))
                data = _strip_voltronic_frame(raw)
                if data:
                    # PI34 QPIRI: battery nominal, bulk, float, type, max charging current
                    pi34_piri = [
                        ("battery_nominal_voltage_v",   float),
                        ("battery_bulk_voltage_v",      float),
                        ("battery_float_voltage_v",     float),
                        ("battery_type_code",           int),
                        ("charging_current_a",          int),
                    ]
                    values.update(_parse_voltronic_fields(data, pi34_piri))

            elif pid == "PI18":
                raw = await self.send_command_bytes(_build_voltronic_cmd("QPIRI"))
                data = _strip_voltronic_frame(raw)
                if data:
                    values.update(_parse_voltronic_fields(data, _PI18_QPIRI_FIELDS))

            else:
                # PI30, PI16, PI41, PI30MAX and all other standard families
                raw = await self.send_command_bytes(_build_voltronic_cmd("QPIRI"))
                data = _strip_voltronic_frame(raw)
                if data:
                    values.update(_parse_voltronic_fields(data, _PI30_QPIRI_FIELDS))

        except Exception as e:
            logger.warning("Voltronic QPIRI failed for %s: %s", pid, e)
            return {}

        # Annotate numeric codes with human-readable strings
        bat_type = values.get("battery_type_code")
        if bat_type is not None:
            values["battery_type"] = _BATTERY_TYPES.get(int(bat_type), f"unknown_{bat_type}")

        out_prio = values.get("output_source_priority")
        if out_prio is not None:
            values["output_source_priority_str"] = _OUTPUT_PRIORITY.get(
                int(out_prio), f"unknown_{out_prio}"
            )

        chg_prio = values.get("charger_source_priority")
        if chg_prio is not None:
            values["charger_source_priority_str"] = _CHARGER_PRIORITY.get(
                int(chg_prio), f"unknown_{chg_prio}"
            )

        if values:
            logger.debug(
                "Voltronic %s QPIRI: bat_type=%s, out_prio=%s, chg_prio=%s",
                pid,
                values.get("battery_type"),
                values.get("output_source_priority_str"),
                values.get("charger_source_priority_str"),
            )

        return values


def _parse_pylontech_pwr(pwr_text: str) -> Dict[str, Any]:
    """
    Parse Pylontech/Pytes 'pwr' command response.

    Handles two firmware variants:
      Old:  ... vhigh  MosTempr  State(text)  SOC(int)  BI  Ah  ...
      New:  ... vhigh  Base.St   Volt.St  Curr.St  Temp.St  Coulomb(XX%)  Time  ...

    Returns structured dict with bank-level scalars and battery_units list.
    """
    units = []
    for line in pwr_text.splitlines():
        parts = line.split()
        if not parts:
            continue
        # First token identifies the module. Two shapes seen so far:
        #   Older firmware:  "1  50120  12050  25000  ..."  (bare digit)
        #   Some Pytes:      "G:0  51234  -15200  24500  ..." (G-prefixed)
        # Support both defensively.
        first = parts[0]
        if first.isdigit():
            unit_num = int(first)
        elif first.startswith("G:") and first[2:].isdigit():
            unit_num = int(first[2:])
        else:
            continue
        # Only the four numeric fields are mandatory
        try:
            volt_mv   = int(parts[1])
            curr_ma   = int(parts[2])
            temp_mdeg = int(parts[3])
        except (ValueError, IndexError):
            continue

        # SOC: encoded as "NN%" on newer firmware (position varies by
        # firmware — Pytes has it at col 7, older Pylontech firmware at
        # col 8+). Older still has a plain integer at col 10. Track the
        # column index so the capacity heuristic below can anchor on it
        # (RemainCap and TotalCap live immediately before SOC).
        soc_pct = None
        soc_col_idx: Optional[int] = None
        for i in range(4, min(len(parts), 20)):
            if parts[i].endswith('%'):
                try:
                    candidate = int(parts[i].rstrip('%'))
                except ValueError:
                    continue
                if 0 <= candidate <= 100:
                    soc_pct = candidate
                    soc_col_idx = i
                    break
        if soc_pct is None and len(parts) > 10:
            try:
                soc_pct = int(parts[10])  # old format: plain SOC integer
                soc_col_idx = 10
            except (ValueError, IndexError):
                pass

        voltage_v = volt_mv   / 1000.0
        current_a = curr_ma   / 1000.0
        unit_data: Dict[str, Any] = {
            "unit":      unit_num,
            "voltage_v": voltage_v,
            "current_a": current_a,
            "temp_c":    temp_mdeg / 1000.0,
            "power_w":   voltage_v * current_a,
        }
        if soc_pct is not None:
            unit_data["soc_pct"] = soc_pct

        # Heuristic capacity extraction. Newer Pylontech / Pytes firmware
        # exposes ``RemainCap (mAh)`` and ``TotalCap (mAh)`` columns
        # immediately before the SOC column on each ``pwr`` row. Anchor
        # on the SOC column index so we don't accidentally match earlier
        # mV columns (e.g. BaseVolt=48000) that share the same numeric
        # magnitude as capacity in mAh. Silently skip if the columns
        # aren't present (older firmware).
        if soc_col_idx is not None and soc_col_idx >= 6:
            try:
                cap_a = int(parts[soc_col_idx - 2])  # RemainCap (mAh)
                cap_b = int(parts[soc_col_idx - 1])  # TotalCap (mAh)
                if (
                    1_000 <= cap_a <= 500_000
                    and 1_000 <= cap_b <= 500_000
                    and cap_b >= cap_a
                ):
                    unit_data["remaining_ah"] = round(cap_a / 1000.0, 2)
                    unit_data["total_ah"] = round(cap_b / 1000.0, 2)
            except (ValueError, IndexError):
                pass
        units.append(unit_data)

    if not units:
        return {}

    # Diagnostic — surface the parsed per-unit dict so field debugging
    # doesn't need a code round-trip. Includes whichever fields the
    # heuristics captured (or didn't) from this firmware's pwr layout.
    logger.info(
        "Pylontech pwr parsed %d unit(s): %s",
        len(units),
        [
            {
                "unit": u.get("unit"),
                "v": u.get("voltage_v"),
                "i": u.get("current_a"),
                "soc": u.get("soc_pct"),
                "rem_ah": u.get("remaining_ah"),
                "tot_ah": u.get("total_ah"),
            }
            for u in units
        ],
    )

    result: Dict[str, Any] = {
        "battery_units":       units,
        "battery_units_count": len(units),
    }

    # Bank voltage: modules are in parallel — voltages should be equal, take average
    result["battery_voltage_v"] = sum(u["voltage_v"] for u in units) / len(units)
    # Bank current: sum across parallel modules
    result["battery_current_a"] = sum(u["current_a"] for u in units)
    # Bank power
    result["battery_power_w"] = (
        result["battery_voltage_v"] * result["battery_current_a"]
    )
    # Bank temp: maximum across modules
    result["battery_temp_c"] = max(u["temp_c"] for u in units)
    # Bank SOC: minimum (weakest module limits usable capacity)
    socs = [u["soc_pct"] for u in units if "soc_pct" in u]
    if socs:
        result["battery_soc_pct"] = min(socs)

    return result


_PYTES_SOH_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_PYTES_SPEC_AH_RE = re.compile(r"(\d+(?:\.\d+)?)\s*A[Hh]")


def _parse_pylontech_stat(stat_text: str) -> Dict[str, Any]:
    """
    Parse a Pylontech ``stat`` / ``stat N`` response.

    The response is a ``Key : Value`` block containing event counters
    and a few direct health metrics. We extract the fields that either
    map to per-unit UI values or feed the health assessor below:

        soh_pct        from ``SOH``
        cycle_count    from ``CYCLE Times``
        life_warn      from ``LifeWarn Times``
        life_alarm     from ``LifeAlarm Times``
        soh_events     from ``SOH Times``          (BMS-detected SOH drops)
        sc_times       from ``SC Times``           (short circuit)
        bat_uv_times   from ``Bat UV Times``       (deep discharge)
        bat_ov_times   from ``Bat OV Times``       (over-voltage)
        bat_hv_times   from ``Bat HV Times``       (high voltage — end of charge, high count is normal)
        bat_lv_times   from ``Bat LV Times``
        doc_times      from ``DOC Times``          (discharge over-current)
        doc2_times     from ``DOC2 Times``
        coc_times      from ``COC Times``          (charge over-current)
        coc2_times     from ``COC2 Times``
        coca_times     from ``COCA Times``         (charge over-current alarm)
        doca_times     from ``DOCA Times``         (discharge over-current alarm)
        reset_count    from ``Reset Times``
        shut_count     from ``Shut Times``

    Returns empty dict on unrecognisable output.
    """
    # Map "Key" (case-sensitive, trailing '.' stripped) → destination field
    STAT_KEY_MAP: Dict[str, str] = {
        "SOH":              "soh_pct",
        "CYCLE Times":      "cycle_count",
        "LifeWarn Times":   "life_warn",
        "LifeAlarm Times":  "life_alarm",
        "SOH Times":        "soh_events",
        "SC Times":         "sc_times",
        "Bat UV Times":     "bat_uv_times",
        "Bat OV Times":     "bat_ov_times",
        "Bat HV Times":     "bat_hv_times",
        "Bat LV Times":     "bat_lv_times",
        "DOC Times":        "doc_times",
        "DOC2 Times":       "doc2_times",
        "COC Times":        "coc_times",
        "COC2 Times":       "coc2_times",
        "COCA Times":       "coca_times",
        "DOCA Times":       "doca_times",
        "Reset Times":      "reset_count",
        "Shut Times":       "shut_count",
    }

    result: Dict[str, Any] = {}
    for line in stat_text.splitlines():
        line = line.strip()
        if ':' not in line:
            continue
        key, _, value = line.partition(':')
        key = key.strip().rstrip('.')
        value = value.strip()
        try:
            num = int(value)
        except ValueError:
            continue
        if num < 0:
            continue
        field = STAT_KEY_MAP.get(key)
        if not field:
            continue
        if field == "soh_pct":
            if 0 <= num <= 100:
                result[field] = float(num)
        else:
            result[field] = num
    return result


def _assess_pytes_module_health(
    stat: Dict[str, Any],
    cell_voltages_mv: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """
    Turn raw stat counters + cell voltages into a human-friendly per-
    module health verdict.

    Returns ``{"status": "healthy" | "watch" | "degraded" | "critical",
                "concerns": ["...", ...]}``.

    Absolute thresholds are calibrated against a known-good vs known-
    degraded module in this deployment:
      * healthy module: SOH≈99, LifeWarn=0, SOH Times=0, SC Times=0
      * degraded module: SOH=0, LifeWarn=227, SOH Times=1111, SC=28

    Cell imbalance thresholds are standard LiFePO4 rules of thumb
    (>50 mV = watch, >150 mV = critical).
    """
    concerns: List[str] = []
    status = "healthy"

    def bump(new_status: str) -> None:
        # Escalate but never de-escalate.
        nonlocal status
        order = {"healthy": 0, "watch": 1, "degraded": 2, "critical": 3}
        if order[new_status] > order[status]:
            status = new_status

    soh = stat.get("soh_pct")
    if soh is not None:
        if soh == 0:
            concerns.append("SOH reset to 0% — BMS may need recalibration or module is failing")
            bump("critical")
        elif soh < 50:
            concerns.append(f"SOH low: {soh:.0f}% (below 50% is end-of-life)")
            bump("critical")
        elif soh < 80:
            concerns.append(f"SOH degraded: {soh:.0f}%")
            bump("degraded")
        elif soh < 90:
            concerns.append(f"SOH watch: {soh:.0f}%")
            bump("watch")

    life_alarm = stat.get("life_alarm", 0)
    if life_alarm > 0:
        concerns.append(f"{life_alarm} life-alarm event(s)")
        bump("critical")

    life_warn = stat.get("life_warn", 0)
    if life_warn > 50:
        concerns.append(f"{life_warn} life-warning events")
        bump("degraded")
    elif life_warn > 0:
        concerns.append(f"{life_warn} life-warning event(s)")
        bump("watch")

    soh_events = stat.get("soh_events", 0)
    if soh_events > 100:
        concerns.append(f"{soh_events} SOH-drop events recorded")
        bump("degraded")
    elif soh_events > 0:
        concerns.append(f"{soh_events} SOH-drop event(s)")
        bump("watch")

    sc = stat.get("sc_times", 0)
    if sc > 0:
        concerns.append(f"{sc} short-circuit event(s)")
        bump("critical")

    bat_uv = stat.get("bat_uv_times", 0)
    if bat_uv > 0:
        concerns.append(f"{bat_uv} under-voltage event(s) — deep discharge risk")
        bump("degraded")

    bat_ov = stat.get("bat_ov_times", 0)
    if bat_ov > 20:
        concerns.append(f"{bat_ov} over-voltage events — overcharge stress")
        bump("degraded")
    elif bat_ov > 0:
        concerns.append(f"{bat_ov} over-voltage event(s)")
        bump("watch")

    coc = stat.get("coc_times", 0) + stat.get("coc2_times", 0)
    doc = stat.get("doc_times", 0) + stat.get("doc2_times", 0)
    if coc > 0:
        concerns.append(f"{coc} charge over-current event(s)")
        bump("watch")
    if doc > 20:
        concerns.append(f"{doc} discharge over-current events")
        bump("degraded")
    elif doc > 0:
        concerns.append(f"{doc} discharge over-current event(s)")
        bump("watch")

    coca = stat.get("coca_times", 0) + stat.get("doca_times", 0)
    if coca > 100:
        concerns.append(f"{coca} over-current alarm event(s)")
        bump("degraded")

    reset = stat.get("reset_count", 0)
    if reset > 100:
        concerns.append(f"{reset} BMS resets — unstable")
        bump("degraded")
    elif reset > 30:
        concerns.append(f"{reset} BMS resets")
        bump("watch")

    # Cell voltage imbalance — max minus min in mV.
    if cell_voltages_mv:
        clean = [v for v in cell_voltages_mv if v and v > 0]
        if len(clean) >= 2:
            imbalance_mv = max(clean) - min(clean)
            if imbalance_mv > 150:
                concerns.append(
                    f"Cell imbalance {imbalance_mv} mV (>150 mV)"
                )
                bump("critical")
            elif imbalance_mv > 50:
                concerns.append(
                    f"Cell imbalance {imbalance_mv} mV (>50 mV)"
                )
                bump("watch")

    return {"status": status, "concerns": concerns}


_PYTES_INFO_KEY_MAP: Dict[str, str] = {
    "Manufacturer":       "manufacturer",
    "Device name":        "model",
    "Board version":      "board_version",
    "Board":              "board",
    "Main Soft version":  "main_soft_version",
    "Soft  version":      "soft_version",
    "Soft version":       "soft_version",
    "Boot  version":      "boot_version",
    "Boot version":       "boot_version",
    "Comm version":       "comm_version",
    "Release Date":       "release_date",
    "Barcode":            "barcode",
    "EPONPort rate":      "epon_rate",
    "Console Port rate":  "console_rate",
}


def _parse_pylontech_info(info_text: str) -> Dict[str, Any]:
    """
    Parse a Pylontech ``info`` / ``info N`` response.

    Captures every field the console returns as ``Key : Value`` plus
    derived values (rated_ah from Specification, max_charge_a and
    max_discharge_a from the current strings).
    """
    result: Dict[str, Any] = {}
    for line in info_text.splitlines():
        line = line.strip()
        if ':' not in line:
            continue
        key, _, value = line.partition(':')
        key = key.strip()
        value = value.strip()
        if not value:
            continue

        # Specification → rated_ah + keep original string too
        if key == 'Specification':
            match = _PYTES_SPEC_AH_RE.search(value)
            if match:
                try:
                    ah = float(match.group(1))
                    if 0 < ah <= 5000:
                        result['rated_ah'] = ah
                except ValueError:
                    pass
            result['specification'] = value
            continue

        # Cell Number → int
        if key == 'Cell Number':
            try:
                cells = int(value)
                if cells > 0:
                    result['cell_count'] = cells
            except ValueError:
                pass
            continue

        # Max charge / discharge current — e.g. "-95000mA" or "95000mA"
        if key in ('Max Dischg Curr', 'Max Discharge Curr'):
            try:
                num = int(''.join(c for c in value if c in '-0123456789'))
                result['max_discharge_a'] = round(num / 1000.0, 1)
            except ValueError:
                pass
            continue
        if key in ('Max Charge Curr',):
            try:
                num = int(''.join(c for c in value if c in '-0123456789'))
                result['max_charge_a'] = round(num / 1000.0, 1)
            except ValueError:
                pass
            continue

        # Generic string fields
        field = _PYTES_INFO_KEY_MAP.get(key)
        if field:
            result[field] = value
    return result


def _parse_pylontech_soh(soh_text: str) -> Dict[int, Dict[str, float]]:
    """
    Parse Pylontech / Pytes ``soh`` command response.

    Two known formats:

      * **Tabular (Pytes, per-stack)**::

          Device  Battery Voltage  SOHCount  SOHStatus  CycleCount
          --------------------------------------------------------
          G:0     51234 mV         98        Normal     42
          G:1     51221 mV         97        Normal     42

        The ``soh`` command returns one row per module with SOH as a
        plain integer (no ``%`` sign) and a trailing cycle count.

      * **Simple (older firmware, ``soh N``)**: single line ending in
        ``NN%``. Attributed to module 1 for lack of a better anchor.

    Returns a dict ``{module_num: {"soh_pct": float, "cycle_count": int?}}``.
    Empty dict on unrecognised output.
    """
    result: Dict[int, Dict[str, float]] = {}

    for line in soh_text.splitlines():
        parts = line.split()
        if not parts:
            continue
        first = parts[0]

        # Tabular G:N format.
        if first.startswith("G:"):
            try:
                module_num = int(first[2:])
            except ValueError:
                continue
            # Layout: G:N Voltage mV SOHCount SOHStatus CycleCount
            #         0   1       2  3        4         5
            if len(parts) < 4:
                continue
            try:
                soh = float(parts[3])
            except ValueError:
                continue
            if not (0.0 <= soh <= 100.0):
                continue
            entry: Dict[str, float] = {"soh_pct": round(soh, 1)}
            if len(parts) >= 6:
                try:
                    cycles = int(parts[5])
                    if cycles >= 0:
                        entry["cycle_count"] = cycles
                except ValueError:
                    pass
            result[module_num] = entry
            continue

        # Simple ``NN%`` format — assume module 1.
        for match in _PYTES_SOH_PCT_RE.finditer(line):
            try:
                val = float(match.group(1))
            except (ValueError, IndexError):
                continue
            if 0.0 <= val <= 100.0:
                result.setdefault(1, {})["soh_pct"] = round(val, 1)
                break

    return result


def _parse_pylontech_bat_summary(bat_text: str) -> Dict[str, Any]:
    """
    Extract per-module summary from a ``bat N`` response.

    Firmware layout (verified from live console):

        Battery Volt  Curr  Tempr  Base.State Volt.State Curr.State Temp.State SOC  Coulomb    BAL
        0       3436  -44   36800  Dischg     Normal     Normal     Normal     100% 98338 mAH  N
        1       3444  -44   36800  Dischg     Normal     Normal     Normal     100% 98371 mAH  N
        ...

    All cells in a series-connected module share the same coulomb count
    (they see the same current), so we take the median cell's Coulomb
    as the module's remaining capacity. Total (rated) capacity is
    derived from ``remaining / (SOC/100)`` and rounded to the nearest
    5 Ah for a cleaner display value.

    Returns dict with optional keys: ``remaining_ah``, ``total_ah``.
    Empty dict if no Coulomb column found (older firmware).
    """
    coulombs_mah: List[int] = []
    socs: List[int] = []
    for line in bat_text.splitlines():
        parts = line.split()
        # Layout requires 11+ tokens; the Coulomb value sits at index 9
        # with the literal "mAH" unit label at index 10.
        if not parts or not parts[0].isdigit() or len(parts) < 11:
            continue
        # SOC at parts[8] like "100%"
        soc_str = parts[8]
        if soc_str.endswith('%'):
            try:
                soc_val = int(soc_str.rstrip('%'))
                if 0 <= soc_val <= 100:
                    socs.append(soc_val)
            except ValueError:
                pass
        # Only accept the Coulomb column if the unit label matches.
        # Guards against future firmware shuffling column order.
        if parts[10].lower() not in ("mah", "mah,"):
            continue
        try:
            coulomb_mah = int(parts[9])
        except (ValueError, IndexError):
            continue
        if 0 <= coulomb_mah <= 500_000:
            coulombs_mah.append(coulomb_mah)

    if not coulombs_mah:
        return {}

    coulombs_mah.sort()
    remaining_mah = coulombs_mah[len(coulombs_mah) // 2]
    result: Dict[str, Any] = {
        "remaining_ah": round(remaining_mah / 1000.0, 2),
    }

    if socs:
        # Highest reported SOC — usually all cells report the same figure.
        soc = max(socs)
        if 0 < soc <= 100:
            inferred_total_ah = remaining_mah / 1000.0 * 100.0 / soc
            # Round to nearest 5 Ah for display; keeps 98.3->100, 49.9->50.
            rounded = round(inferred_total_ah / 5) * 5
            if rounded > 0:
                result["total_ah"] = float(rounded)

    return result


def _parse_pylontech_bat_cells(
    bat_text: str,
    module_num: int,
) -> List[Dict[str, Any]]:
    """
    Parse 'bat N' response into per-cell voltage list.

    The response rows have the form:
      cell_idx  volt_mv  curr_ma  tempr_mdeg  state  ...

    Each row is 0-indexed (cell 0 … 14 for 15-cell, cell 0 … 15 for 16-cell).
    Only volt_mv is stored; current and temperature come from 'pwr' at module level.

    Args:
        bat_text:   Raw response string from 'bat N' command.
        module_num: 1-indexed module number (matches 'pwr' row number).

    Returns:
        List of {"module": N, "cell": idx, "voltage_v": float}.
    """
    cells: List[Dict[str, Any]] = []
    for line in bat_text.splitlines():
        parts = line.split()
        if not parts or not parts[0].isdigit():
            continue
        try:
            cell_idx = int(parts[0])
            volt_mv  = int(parts[1])
        except (ValueError, IndexError):
            continue
        cells.append({
            "module":    module_num,
            "cell":      cell_idx,
            "voltage_v": volt_mv / 1000.0,
        })
    return cells


# =============================================================================
# Voltronic serial protocol helpers (module-level, used by TCPCommandAdapter)
# =============================================================================

def _voltronic_crc(data: bytes) -> bytes:
    """
    CRC-XMODEM over command bytes (poly 0x1021, init 0, no reflection).

    Returns two bytes with reserved values escaped:
      0x28 → 0x29  (avoids collision with response leader '(')
      0x0D → 0x0E  (avoids collision with frame terminator CR)
      0x0A → 0x0B  (avoids collision with LF)
    """
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if (crc & 0x8000) else (crc << 1)
        crc &= 0xFFFF

    def _esc(b: int) -> int:
        return b + 1 if b in (0x28, 0x0D, 0x0A) else b

    return bytes([_esc((crc >> 8) & 0xFF), _esc(crc & 0xFF)])


def _build_voltronic_cmd(cmd: str) -> bytes:
    """Build a Voltronic command frame: ASCII command + CRC(2) + CR."""
    data = cmd.encode("ascii")
    return data + _voltronic_crc(data) + b"\r"


def _strip_voltronic_frame(raw: Optional[bytes]) -> Optional[str]:
    """
    Strip Voltronic response framing and return the bare data string.

    Frame: ( <data> <CRC_H> <CRC_L> CR
    Returns None if the response is absent or malformed.
    """
    if not raw or not raw.startswith(b"("):
        return None
    cr_pos = raw.rfind(b"\r")
    if cr_pos < 3:  # need at least '(' + 1 byte + 2 CRC + CR
        return None
    # Slice: skip leading '(', drop 2 CRC bytes before CR
    return raw[1 : cr_pos - 2].decode("ascii", errors="replace").strip()


# QPIGS PI30 — 21 space-separated fields (indices 0-20)
_PI30_QPIGS_FIELDS = [
    ("grid_voltage_v",              float),
    ("grid_frequency_hz",           float),
    ("ac_output_voltage_v",         float),
    ("ac_output_frequency_hz",      float),
    ("ac_output_apparent_va",       int),
    ("ac_output_active_w",          int),
    ("output_load_pct",             int),
    ("bus_voltage_v",               int),
    ("battery_voltage_v",           float),
    ("battery_charging_current_a",  int),
    ("battery_capacity_pct",        int),
    ("heatsink_temp_c",             int),
    ("pv_input_current_a",          float),
    ("pv_input_voltage_v",          float),
    ("battery_scc_voltage_v",       float),
    ("battery_discharge_current_a", int),
    ("device_status_raw",           str),   # 8-bit flag string
    ("rsv_battery_offset",          int),
    ("eeprom_version",              int),
    ("pv_input_power_w",            int),
    ("device_status2_raw",          str),   # 3-bit flag string
]

# GS PI18 — 28 space-separated fields (indices 0-27)
# Fields 0-3, 7-9, 18-19 are integer×10 (divide by 10 for actual value).
_PI18_GS_FIELDS = [
    ("grid_voltage_v",              lambda x: int(x) / 10),
    ("grid_frequency_hz",           lambda x: int(x) / 10),
    ("ac_output_voltage_v",         lambda x: int(x) / 10),
    ("ac_output_frequency_hz",      lambda x: int(x) / 10),
    ("ac_output_apparent_va",       int),
    ("ac_output_active_w",          int),
    ("output_load_pct",             int),
    ("battery_voltage_v",           lambda x: int(x) / 10),
    ("battery_scc1_voltage_v",      lambda x: int(x) / 10),
    ("battery_scc2_voltage_v",      lambda x: int(x) / 10),
    ("battery_discharge_current_a", int),
    ("battery_charging_current_a",  int),
    ("battery_capacity_pct",        int),
    ("heatsink_temp_c",             int),
    ("mppt1_temp_c",                int),
    ("mppt2_temp_c",                int),
    ("pv1_input_power_w",           int),
    ("pv2_input_power_w",           int),
    ("pv1_input_voltage_v",         lambda x: int(x) / 10),
    ("pv2_input_voltage_v",         lambda x: int(x) / 10),
    ("config_status",               int),   # option code
    ("mppt1_charger_status",        int),   # option code
    ("mppt2_charger_status",        int),   # option code
    ("load_connection",             int),   # option code
    ("battery_power_direction",     int),   # 0=idle, 1=charging, 2=discharging
    ("dc_ac_power_direction",       int),   # option code
    ("line_power_direction",        int),   # 0=idle, 1=input, 2=output
    ("parallel_id",                 int),
]


def _safe_voltronic_float(x: str) -> Optional[float]:
    """
    Convert a Voltronic field to float, returning None for placeholder values.

    PI16 QPIGS uses '---.-' and '-----' for unavailable PV strings.
    """
    s = x.strip()
    if not s or all(c in "-. " for c in s):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# QPIGS PI16 — 22 space-separated fields (SUNNY / PI15 / PI16 protocol)
# Fields with placeholder '---.-' or '-----' (unused PV strings) are parsed
# via _safe_voltronic_float which returns None; the adapter drops None values.
_PI16_QPIGS_FIELDS = [
    ("grid_voltage_v",          float),                # AAA.A
    ("ac_output_active_w",      int),                  # BBBBBB (output power W)
    ("grid_frequency_hz",       float),                # CC.C
    ("ac_output_current_a",     float),                # DDDD.D
    ("ac_output_voltage_v",     float),                # EEE.E (output voltage R)
    ("ac_output_power_r_w",     _safe_voltronic_float),# FFFFF (output power R)
    ("ac_output_frequency_hz",  float),                # GG.G
    ("ac_output_current_r_a",   _safe_voltronic_float),# HHH.H
    ("output_load_pct",         int),                  # III
    ("pbus_voltage_v",          float),                # JJJ.J
    ("sbus_voltage_v",          float),                # KKK.K
    ("battery_voltage_v",       float),                # LLL.L (positive battery V)
    ("battery_neg_voltage_v",   _safe_voltronic_float),# MMM.M (negative; --- for single)
    ("battery_capacity_pct",    int),                  # NNN
    ("pv1_input_power_w",       _safe_voltronic_float),# OOOOO
    ("pv2_input_power_w",       _safe_voltronic_float),# PPPPP
    ("pv3_input_power_w",       _safe_voltronic_float),# QQQQQ (--- if not present)
    ("pv1_input_voltage_v",     float),                # RRR.R
    ("pv2_input_voltage_v",     _safe_voltronic_float),# SSS.S
    ("pv3_input_voltage_v",     _safe_voltronic_float),# TTT.T
    ("max_temp_c",              float),                # UUU.U
    ("device_status_raw",       str),                  # VWWWWWWWWW (9-bit: V + WWWWWWWWW)
]

# QPIGS PI34 — 11 space-separated fields (MPPT-3000 charge controller)
# Temperatures and some current fields are signed integers.
_PI34_QPIGS_FIELDS = [
    ("pv_input_voltage_v",          float),     # BBB.B
    ("battery_voltage_v",           float),     # CC.CC
    ("charging_current_a",          float),     # DD.DD (total charging current)
    ("charging_current1_a",         float),     # EE.EE (charger 1)
    ("charging_current2_a",         float),     # FF.FF (charger 2)
    ("charging_power_w",            int),       # GGGG
    ("unit_temp_c",                 int),       # ±HHH (signed)
    ("remote_battery_voltage_v",    float),     # II.II
    ("remote_battery_temp_c",       int),       # ±JJJ (signed)
    ("reserved",                    str),       # KKKK
    ("device_status_raw",           str),       # b7-b0
]

# GS PI17 — 28 comma-separated fields (InfiniSolar 5KW, SEC frame format)
# Solar voltages/currents use 0.1-unit steps (divide by 10).
# Battery current signed: positive = charging, negative = discharging.
# Battery voltage uses 0.01V steps (divide by 100).
_PI17_SEC_GS_FIELDS = [
    ("pv1_input_voltage_v",         lambda x: int(x) / 10),    # 0001-9999 (0.1V)
    ("pv1_input_current_a",         lambda x: int(x) / 10),    # 0001-9999 (0.1A)
    ("pv1_input_power_w",           int),                       # 00001-99999 (W)
    ("pv2_input_voltage_v",         lambda x: int(x) / 10),    # (0.1V)
    ("pv2_input_current_a",         lambda x: int(x) / 10),    # (0.1A)
    ("pv2_input_power_w",           int),                       # (W)
    ("battery_voltage_v",           lambda x: int(x) / 100),   # 0001-9999 (0.01V)
    ("battery_current_a",           lambda x: int(x) / 10),    # signed (0.1A, +chg)
    ("battery_capacity_pct",        int),                       # 000-100 (%)
    ("ac_output_voltage_v",         lambda x: int(x) / 10),    # (0.1V)
    ("ac_output_frequency_hz",      lambda x: int(x) / 10),    # (0.1Hz)
    ("ac_output_current_a",         lambda x: int(x) / 10),    # (0.1A)
    ("ac_output_apparent_va",       int),                       # (VA)
    ("ac_output_active_w",          int),                       # (W)
    ("output_load_pct",             int),                       # (%)
    ("heatsink_temp_c",             int),                       # (°C)
    ("battery_temp_c",              int),                       # (°C)
    ("remote_battery_voltage_v",    lambda x: int(x) / 100),   # (0.01V)
    ("remote_battery_temp_c",       int),                       # (°C)
    ("grid_voltage_v",              lambda x: int(x) / 10),    # (0.1V)
    ("grid_frequency_hz",           lambda x: int(x) / 10),    # (0.1Hz)
    ("grid_power_w",                int),                       # (W, signed)
    ("inverter_mode",               int),                       # operating mode code
    ("fault_code",                  int),                       # fault code
    ("warning_code",                int),                       # warning code
    ("fan1_speed_pct",              int),                       # fan 1 (%)
    ("fan2_speed_pct",              int),                       # fan 2 (%)
    ("reserved",                    str),                       # reserved
]


# QPIRI — Rated / settings information (PI30 / PI30MAX family).
# Polled at low frequency (every 30th poll ~= every 5 min at 10s interval).
# Field order follows "PI30MAX Communication Protocol 20210217" section 2.7:
#   (BBB.B CC.C DDD.D EE.E FF.F HHHH IIII JJ.J KK.K JJ.J KK.K LL.L O PP QQ0
#    O P Q R SS T U VV.V W X YYY Z CCC
# i.e. grid rating voltage and current come BEFORE the AC output ratings.
# Units that send fewer fields simply stop early (see _parse_voltronic_fields).
_PI30_QPIRI_FIELDS = [
    ("grid_rating_voltage_v",       float),     # BBB.B
    ("grid_rating_current_a",       float),     # CC.C
    ("rated_output_voltage_v",      float),     # DDD.D
    ("rated_output_frequency_hz",   float),     # EE.E
    ("rated_ac_output_current_a",   float),     # FF.F
    ("rated_ac_apparent_va",        int),       # HHHH
    ("rated_ac_active_w",           int),       # IIII
    ("battery_nominal_voltage_v",   float),     # JJ.J
    ("battery_recharge_voltage_v",  float),     # KK.K
    ("battery_under_voltage_v",     float),     # JJ.J
    ("battery_bulk_voltage_v",      float),     # KK.K
    ("battery_float_voltage_v",     float),     # LL.L
    ("battery_type_code",           int),       # O   (0=AGM,1=Flooded,2=User,3=Pylon,5=Weco,...)
    ("ac_charging_current_a",       int),       # PP  (PPP above 99 A)
    ("charging_current_a",          int),       # QQ0 (total max charging current)
    ("input_voltage_range",         int),       # O   (0=Appliance,1=UPS)
    ("output_source_priority",      int),       # P   (0=Utility,1=Solar,2=SBU)
    ("charger_source_priority",     int),       # Q   (1=Solar,2=Solar+Utility,3=Solar only)
    ("parallel_max_num",            int),       # R
    ("machine_type_code",           str),       # SS  (00=Grid-tie,01=Off-grid,10=Hybrid)
    ("topology_code",               int),       # T   (0=Transformerless,1=Transformer)
    ("output_mode_code",            int),       # U   (00=single,01=parallel,02-04=phase)
    ("battery_redischarge_voltage_v", float),   # VV.V
    ("pv_ok_condition",             int),       # W
    ("pv_power_balance",            int),       # X
    ("max_cv_charging_time_min",    int),       # YYY (48 V models)
    ("operation_logic",             int),       # Z   (48 V models)
    ("max_discharging_current_a",   int),       # CCC (48 V models)
]

# QPIRI — PI18 Axpert MAX (20 space-separated fields, same semantics as PI30)
# PI18 adds battery_recharge_when_soc and battery_recharge_to_soc as last two fields.
_PI18_QPIRI_FIELDS = [
    ("rated_output_voltage_v",      float),     # field 0
    ("rated_output_frequency_hz",   float),
    ("rated_ac_output_current_a",   float),
    ("rated_ac_apparent_va",        int),
    ("rated_ac_active_w",           int),
    ("battery_nominal_voltage_v",   float),
    ("battery_recharge_voltage_v",  float),
    ("battery_under_voltage_v",     float),
    ("battery_bulk_voltage_v",      float),
    ("battery_float_voltage_v",     float),
    ("battery_type_code",           int),
    ("ac_charging_current_a",       int),
    ("charging_current_a",          int),
    ("input_voltage_range",         int),
    ("output_source_priority",      int),
    ("charger_source_priority",     int),
    ("parallel_max_num",            int),
    ("machine_type_code",           str),
    ("topology_code",               int),
    ("output_mode_code",            int),
    ("battery_recharge_when_soc",   int),       # PI18 extra: recharge threshold (%)
    ("battery_recharge_to_soc",     int),       # PI18 extra: recharge target (%)
]

# PIRI — PI17 SEC rated information (comma-separated, SEC frame)
_PI17_SEC_PIRI_FIELDS = [
    ("rated_output_voltage_v",      lambda x: int(x) / 10),
    ("rated_output_frequency_hz",   lambda x: int(x) / 10),
    ("rated_ac_output_current_a",   lambda x: int(x) / 10),
    ("rated_ac_apparent_va",        int),
    ("battery_nominal_voltage_v",   lambda x: int(x) / 10),
    ("battery_recharge_voltage_v",  lambda x: int(x) / 10),
    ("battery_under_voltage_v",     lambda x: int(x) / 10),
    ("battery_bulk_voltage_v",      lambda x: int(x) / 10),
    ("battery_float_voltage_v",     lambda x: int(x) / 10),
    ("battery_type_code",           int),
    ("ac_charging_current_a",       int),
    ("charging_current_a",          int),
    ("input_voltage_range",         int),
    ("output_source_priority",      int),
    ("charger_source_priority",     int),
    ("machine_type_code",           int),
    ("topology_code",               int),
    ("output_mode_code",            int),
]

# Human-readable labels for settings codes
_BATTERY_TYPES = {0: "AGM", 1: "Flooded", 2: "User", 3: "Pylontech",
                  5: "Weco", 6: "Soltaro", 8: "Lib", 9: "Lic"}
_OUTPUT_PRIORITY = {0: "utility_first", 1: "solar_first", 2: "sbu"}
_CHARGER_PRIORITY = {0: "utility_first", 1: "solar_first",
                     2: "solar_and_utility", 3: "solar_only"}


def _parse_voltronic_flags(data: str) -> Dict[str, bool]:
    """
    Parse a QFLAG answer ("EakxyDbjuvz") into {flag letter: enabled}.

    Letters after 'E' are enabled, letters after 'D' are disabled.
    """
    flags: Dict[str, bool] = {}
    state: Optional[bool] = None
    for ch in data.strip():
        if ch == "E":
            state = True
        elif ch == "D":
            state = False
        elif state is not None and ch.isalpha() and ch.islower():
            flags[ch] = state
    return flags


def _parse_voltronic_fields(
    data: str,
    field_defs: list,
) -> Dict[str, Any]:
    """Parse space-separated Voltronic response data into a dict."""
    parts = data.split()
    result: Dict[str, Any] = {}
    for i, (name, conv) in enumerate(field_defs):
        if i >= len(parts):
            break
        try:
            val = conv(parts[i])
            if val is not None:
                result[name] = val
        except (ValueError, TypeError):
            logger.debug("Voltronic: could not parse field %s=%r", name, parts[i])
    return result


def _compute_voltronic_battery_power(values: Dict[str, Any]) -> None:
    """
    Derive battery_power_w from separate charge/discharge current fields.

    Convention (positive_discharging):
      positive → battery supplying load (discharging)
      negative → battery absorbing power (charging)
    """
    bat_v = values.get("battery_voltage_v")
    chg_a = values.get("battery_charging_current_a")
    dis_a = values.get("battery_discharge_current_a")
    if bat_v is None:
        return
    chg = float(chg_a or 0)
    dis = float(dis_a or 0)
    # net: positive = discharging
    values["battery_power_w"] = round((dis - chg) * float(bat_v), 1)


def _compute_voltronic_grid_power(values: Dict[str, Any]) -> None:
    """
    Derive grid_power_w via energy balance:
      grid = load - pv - battery_net
    Negative result = exporting to grid.

    Falls back to voltage × current when pv_input_power_w is absent
    (handles PI30REVO / PI30_HS_MS_MSX which lack the power field).
    """
    load = values.get("ac_output_active_w") or values.get("load_power_w")
    # Primary: explicit power field(s)
    pv: Optional[float] = values.get("pv_input_power_w")
    if pv is None:
        pv1w = values.get("pv1_input_power_w")
        pv2w = values.get("pv2_input_power_w")
        pv3w = values.get("pv3_input_power_w")
        if any(x is not None for x in (pv1w, pv2w, pv3w)):
            pv = (pv1w or 0.0) + (pv2w or 0.0) + (pv3w or 0.0)
    # Fallback: derive from V×I when the power register is absent (REVO/HS/MSX)
    if pv is None:
        pv_v = values.get("pv_input_voltage_v")
        pv_a = values.get("pv_input_current_a")
        if pv_v is not None and pv_a is not None:
            pv = float(pv_v) * float(pv_a)
    bat = values.get("battery_power_w", 0)
    if load is None:
        return
    values["grid_power_w"] = round(float(load) - float(pv or 0) - float(bat), 1)


# =============================================================================
# SEC frame format helpers (PI17 InfiniSolar 5KW and PI18 InfiniSolar V)
# =============================================================================
# Frame: ^ T nnn PAYLOAD \r
#   T   = P (command) or D (data response)
#   nnn = 3-digit decimal length of PAYLOAD (not including \r)
#   PAYLOAD for data responses includes 2 CRC bytes at the end
# CRC: CRC-CCITT poly 0x1021, init 0xFFFF (differs from standard Voltronic 0x0000 init)

def _sec_crc(data: bytes) -> bytes:
    """CRC-CCITT for SEC frame format (poly 0x1021, init 0xFFFF, no reflection)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if (crc & 0x8000) else (crc << 1)
        crc &= 0xFFFF
    return bytes([(crc >> 8) & 0xFF, crc & 0xFF])


def _build_sec_cmd(cmd: str) -> bytes:
    """
    Build a SEC-format command frame: ^Pnnn<cmd><CR>
    nnn = len(cmd) + 1  (counts the trailing <CR> as part of payload length)
    No CRC in commands for PI17; some firmware variants accept it — omitting is safe.
    """
    payload = cmd.encode("ascii")
    nnn = len(payload) + 1  # +1 for the \r terminator
    return b"^P" + f"{nnn:03d}".encode("ascii") + payload + b"\r"


def _strip_sec_frame(raw: Optional[bytes]) -> Optional[str]:
    """
    Strip SEC response framing and return the bare comma-separated data string.

    Frame: ^ D nnn DATA <CRC_H> <CRC_L> \r
    Returns None if absent, wrong prefix, or too short.
    """
    if not raw or not raw.startswith(b"^D"):
        return None
    cr_pos = raw.rfind(b"\r")
    # Minimum valid frame: ^D + 3-digit nnn + 1 data byte + 2 CRC = 9 bytes
    if cr_pos < 8:
        return None
    # Skip "^D" (2) + nnn (3) = 5 bytes header; drop 2 CRC bytes before \r
    return raw[5:cr_pos - 2].decode("ascii", errors="replace").strip()


def _parse_sec_fields(data: str, field_defs: list) -> Dict[str, Any]:
    """Parse comma-separated SEC response data into a dict."""
    parts = [p.strip() for p in data.split(",")]
    result: Dict[str, Any] = {}
    for i, (name, conv) in enumerate(field_defs):
        if i >= len(parts):
            break
        try:
            val = conv(parts[i])
            if val is not None:
                result[name] = val
        except (ValueError, TypeError):
            logger.debug("Voltronic SEC: could not parse field %s=%r", name, parts[i])
    return result


class AdapterFactory:
    """
    Factory for creating device adapters.

    Creates appropriate adapter instances based on protocol definitions.
    """

    def __init__(
        self,
        settings: Optional[DeviceServerSettings] = None,
    ):
        """
        Initialize the adapter factory.

        Args:
            settings: Server settings.
        """
        self.settings = settings or get_device_server_settings()

        # Cache for loaded register maps
        self._register_map_cache: Dict[str, List[Dict[str, Any]]] = {}

    def load_register_map(
        self,
        protocol: ProtocolDefinition,
    ) -> List[Dict[str, Any]]:
        """
        Load register map for a protocol.

        Args:
            protocol: Protocol definition.

        Returns:
            List of register definitions.
        """
        if not protocol.register_map_file:
            return []

        # Check cache
        if protocol.register_map_file in self._register_map_cache:
            return self._register_map_cache[protocol.register_map_file]

        # Load from file
        map_path = self.settings.register_maps_dir / protocol.register_map_file

        if not map_path.exists():
            logger.warning(f"Register map not found: {map_path}")
            return []

        try:
            with open(map_path, "r", encoding="utf-8") as f:
                register_map = json.load(f)

            self._register_map_cache[protocol.register_map_file] = register_map
            logger.debug(
                f"Loaded register map: {protocol.register_map_file} "
                f"({len(register_map)} registers)"
            )
            return register_map

        except Exception as e:
            logger.error(f"Error loading register map {map_path}: {e}")
            return []

    def create_adapter(
        self,
        connection: TCPConnection,
        protocol: ProtocolDefinition,
    ) -> Any:
        """
        Create an adapter for a device.

        Args:
            connection: TCP connection to device.
            protocol: Protocol definition.

        Returns:
            Adapter instance for the device.
        """
        register_map = self.load_register_map(protocol)

        if protocol.protocol_type in (
            ProtocolType.MODBUS_TCP,
            ProtocolType.MODBUS_RTU,
        ):
            return TCPModbusAdapter(connection, protocol, register_map)
        elif protocol.protocol_type == ProtocolType.COMMAND:
            return TCPCommandAdapter(connection, protocol, register_map)
        else:
            logger.warning(
                f"Unsupported protocol type: {protocol.protocol_type}"
            )
            return TCPModbusAdapter(connection, protocol, register_map)

    def clear_cache(self) -> None:
        """Clear the register map cache."""
        self._register_map_cache.clear()
