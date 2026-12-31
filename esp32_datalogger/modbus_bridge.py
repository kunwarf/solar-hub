"""
Modbus TCP Bridge for ESP32 Data Logger.

Connects TO the server and forwards Modbus TCP requests to RTU devices.
The server sends READ/WRITE requests, this bridge forwards them to the
inverter via Modbus RTU and returns the responses.

On startup, the device self-registers with System B using its serial number.
"""
import socket
import struct
import time

from config import get_config
from log_buffer import log_print as print
from http_utils import http_post_json


class ModbusBridge:
    """
    Modbus TCP to RTU Bridge.

    Connects TO server (outbound connection) and acts as a Modbus slave,
    forwarding requests to RTU devices.
    """

    # MBAP Header: Transaction ID (2) + Protocol ID (2) + Length (2) + Unit ID (1)
    MBAP_HEADER_SIZE = 7

    # First frame to the server: type (1) + length (4) + our serial
    MSG_IDENTITY = 0x07

    def __init__(self, rtu_master, config=None):
        """
        Initialize bridge.

        Args:
            rtu_master: ModbusRTU instance for communication with inverter.
            config: Configuration dict (uses get_config() if None).
        """
        self.rtu = rtu_master
        self.config = config or get_config()
        self.socket = None
        # Unit ID override: if rtu.unit_id is set (>0), use it for all RTU
        # requests regardless of what unit_id System B sends in the MBAP header.
        # This lets the ESP32 config control the physical device's Modbus address.
        self._rtu_unit_id = self.config.get("rtu", {}).get("unit_id", 0) or 0
        if self._rtu_unit_id > 0:
            print("[Bridge] RTU unit_id override: {}".format(self._rtu_unit_id))
        self._connected = False
        self._running = False
        self._registered = False
        self._device_id = None

        # Stats
        self.stats = {
            "requests": 0,
            "responses": 0,
            "errors": 0,
            "reconnects": 0,
        }

        # Framing circuit breaker.  After N consecutive RTU failures, force a
        # TCP reconnect so both sides resync from a clean state.  Prod 2026-08-27
        # showed the failure mode: a single slow RTU response arrives after the
        # server timed out → next request's response reads the previous late
        # bytes → transaction-id mismatch → server drains N stale bytes and
        # retries → same failure again → retry storm.  Full reconnect breaks
        # the cycle because the OS socket buffer is dropped along with the FD.
        self._consecutive_rtu_failures = 0
        self._rtu_failure_reconnect_threshold = 5
        # Dead-server detection.  The server polls every ~10-20 s, so several
        # empty keepalive windows in a row mean the TCP session is dead even
        # though no FIN/RST arrived (hairpin NAT can drop them when the
        # server restarts).  Without this the bridge waited forever while
        # still reporting connected=true.
        self._idle_windows = 0
        self._server_accepts_identity = False

        # Last time we successfully wrote bytes to the server socket.  Read
        # by the firmware watchdog (esp32_datalogger/watchdog.py) to detect
        # a stuck/half-open TCP session and trigger a reboot.  Init to boot
        # time so we don't reboot immediately on a slow startup.
        self._last_activity_ts = time.time()

    def connect(self):
        """
        Connect to the server.

        Returns:
            True if connected, False otherwise.
        """
        cfg = self.config["modbus_bridge"]
        host = cfg["server_host"]
        port = cfg["server_port"]

        try:
            print("[Bridge] Connecting to {}:{}...".format(host, port))

            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.settimeout(10)
            self.socket.connect((host, port))

            # Say who we are, so the server need not guess which logger this
            # inverter belongs to.  Only if the server told us it understands
            # this: an older one would take it for a broken Modbus frame.
            if self._server_accepts_identity:
                serial = self.config["device"]["serial"].encode("utf-8")
                self.socket.sendall(struct.pack(">BI", self.MSG_IDENTITY, len(serial)) + serial)

            # Set socket options for keepalive
            self.socket.settimeout(None)  # Blocking mode

            self._connected = True
            print("[Bridge] Connected to server")
            return True

        except Exception as e:
            print("[Bridge] Connection failed:", e)
            self._cleanup_socket()
            return False

    def disconnect(self):
        """Disconnect from server."""
        self._running = False
        self._cleanup_socket()
        print("[Bridge] Disconnected")

    def _cleanup_socket(self):
        """Clean up socket resources."""
        self._connected = False
        self._registered = False  # Re-register on next connect to refresh last_connected_at
        self._idle_windows = 0
        if self.socket:
            try:
                self.socket.close()
            except:
                pass
            self.socket = None

    def is_connected(self):
        """Check if connected to server."""
        return self._connected

    def is_registered(self):
        """Check if device is registered with System B."""
        return self._registered

    def get_device_id(self):
        """Get the device ID assigned by System B."""
        return self._device_id

    def get_last_activity_ts(self):
        """Return time.time() of last successful sendall to the server socket.

        Used by the firmware watchdog to detect a stuck TCP session (server
        stopped polling, or half-open socket that keeps ESTABLISHED locally
        but never wakes up).  Initial value is bridge-init time so a slow
        boot doesn't trip the watchdog.
        """
        return self._last_activity_ts

    def register_device(self):
        """
        Self-register the device with System B.

        Returns:
            True if registration successful, False otherwise.
        """
        api_config = self.config.get("api", {})
        device_config = self.config.get("device", {})

        base_url = api_config.get("base_url", "http://localhost:8001")
        endpoint = api_config.get("register_endpoint", "/api/v1/devices/self-register")

        # Build registration payload
        serial = device_config.get("serial", "")
        if not serial:
            print("[Bridge] No serial number configured, skipping registration")
            return False

        payload = {
            "serial_number": serial,
            "device_type": device_config.get("type", "inverter"),
            "firmware_version": device_config.get("firmware_version", "1.0.0"),
            "manufacturer": device_config.get("manufacturer", "SolarHub"),
            "protocol": device_config.get("protocol", "modbus_tcp"),
            "model": device_config.get("model"),
        }

        url = base_url + endpoint
        print("[Bridge] Registering device: {} -> {}".format(serial, url))

        status_code, response = http_post_json(url, payload)

        if status_code == 200:
            self._registered = True
            self._device_id = response.get("device_id") if response else None
            self._server_accepts_identity = bool(response and response.get("accepts_identity"))
            is_claimed = response.get("is_claimed", False) if response else False
            polling_ms = response.get("polling_interval_ms", 5000) if response else 5000
            print("[Bridge] Registration successful!")
            print("[Bridge]   Device ID: {}".format(self._device_id))
            print("[Bridge]   Claimed: {}".format(is_claimed))
            print("[Bridge]   Polling: {}ms".format(polling_ms))
            return True
        else:
            error = response.get("detail") if response else "Unknown error"
            print("[Bridge] Registration failed: {} - {}".format(status_code, error))
            return False

    def run(self):
        """
        Main bridge loop.

        Receives Modbus TCP requests from server, forwards to RTU,
        and returns responses.
        """
        self._running = True
        cfg = self.config["modbus_bridge"]
        reconnect_delay = cfg.get("reconnect_delay", 5)
        keepalive_interval = cfg.get("keepalive_interval", 30)

        while self._running:
            # Connect if not connected
            if not self._connected:
                # Register first: the answer says whether connect() may
                # announce our serial
                if not self._registered:
                    if self.register_device():
                        print("[Bridge] Device registered with System B")
                    else:
                        print("[Bridge] Registration failed, continuing anyway...")

                if not self.connect():
                    print("[Bridge] Retrying in {}s...".format(reconnect_delay))
                    time.sleep(reconnect_delay)
                    self.stats["reconnects"] += 1
                    continue

            try:
                # Set read timeout for keepalive
                self.socket.settimeout(keepalive_interval)

                # Read MBAP header
                header = self._recv_exact(self.MBAP_HEADER_SIZE)
                if not header:
                    print("[Bridge] Connection closed by server")
                    self.stats["reconnects"] += 1
                    self.stats["last_reconnect"] = "peer_closed"
                    self._cleanup_socket()
                    continue

                self._idle_windows = 0

                # Parse MBAP header
                transaction_id, protocol_id, length, unit_id = struct.unpack(
                    ">HHHB", header
                )

                # Validate protocol ID (should be 0 for Modbus).  A non-zero
                # value means we're out-of-sync with the server's frame stream
                # (the "header" is really mid-frame from a corrupted prior
                # transmission).  `continue`ing would misread the next 7 bytes
                # as another header — a fresh reconnect is the only clean
                # recovery.
                if protocol_id != 0:
                    print("[Bridge] Invalid protocol ID {} — forcing reconnect".format(protocol_id))
                    self.stats["reconnects"] += 1
                    self.stats["last_reconnect"] = "bad_protocol_id"
                    self._cleanup_socket()
                    continue

                # Read PDU (length - 1 because unit_id is included in length).
                # An out-of-range length is the same class of framing corruption
                # as bad protocol_id — reconnect rather than skip an unknown
                # number of bytes.
                pdu_length = length - 1
                if pdu_length <= 0 or pdu_length > 253:
                    print("[Bridge] Invalid PDU length {} — forcing reconnect".format(pdu_length))
                    self.stats["reconnects"] += 1
                    self.stats["last_reconnect"] = "bad_pdu_length"
                    self._cleanup_socket()
                    continue

                pdu = self._recv_exact(pdu_length)
                if not pdu:
                    print("[Bridge] Failed to receive PDU")
                    self.stats["reconnects"] += 1
                    self.stats["last_reconnect"] = "partial_pdu"
                    self._cleanup_socket()
                    continue

                self.stats["requests"] += 1
                func_code = pdu[0]

                # Brief logging: always log writes; log reads only on failure.
                # Decode address and count/value from PDU for context.
                is_write = func_code in (0x06, 0x10)
                addr = ((pdu[1] << 8) | pdu[2]) if len(pdu) >= 3 else 0
                # Resolve actual RTU unit_id — config overrides MBAP if set
                rtu_unit = self._rtu_unit_id if self._rtu_unit_id > 0 else unit_id

                if is_write and func_code == 0x06:
                    val = ((pdu[3] << 8) | pdu[4]) if len(pdu) >= 5 else 0
                    print("[Bridge] FC06 write addr={} val={} unit={}".format(addr, val, rtu_unit))
                elif is_write and func_code == 0x10:
                    cnt = ((pdu[3] << 8) | pdu[4]) if len(pdu) >= 5 else 0
                    print("[Bridge] FC10 write addr={} cnt={} unit={}".format(addr, cnt, rtu_unit))
                response_pdu = self.rtu.forward_pdu(pdu, rtu_unit)

                if response_pdu:
                    if is_write:
                        print("[Bridge] → OK")
                    resp_length = len(response_pdu) + 1  # +1 for unit_id
                    resp_header = struct.pack(
                        ">HHHB",
                        transaction_id,
                        0,  # Protocol ID
                        resp_length,
                        unit_id
                    )
                    self.socket.sendall(resp_header + response_pdu)
                    self.stats["responses"] += 1
                    self._last_activity_ts = time.time()
                    # A clean round-trip resets the circuit breaker.
                    self._consecutive_rtu_failures = 0
                else:
                    # RTU did not respond — always log regardless of function code
                    print("[Bridge] FC{:02X} addr={} unit={} → RTU no response".format(
                        func_code, addr, rtu_unit))

                    # Explicit UART drain: if the RTU replied *after* our
                    # timeout deadline, those bytes are now sitting in the
                    # UART RX buffer and would leak into the next transceive's
                    # response window.  transceive() already calls _flush_rx()
                    # at the start of the next call, but doing it here too
                    # ensures no leftover bytes influence a re-poll that comes
                    # via a different code path.
                    try:
                        self.rtu._flush_rx()
                    except Exception:
                        pass

                    # Send exception response (gateway target device failed)
                    exc_pdu = bytes([func_code | 0x80, 0x0B])
                    resp_header = struct.pack(
                        ">HHHB",
                        transaction_id,
                        0,
                        3,  # 1 (unit) + 2 (exception PDU)
                        unit_id
                    )
                    self.socket.sendall(resp_header + exc_pdu)
                    self.stats["errors"] += 1
                    # Exception PDU still counts as a healthy TCP transmit —
                    # the session is fine, only the downstream RTU failed.
                    self._last_activity_ts = time.time()

                    # Circuit breaker: too many consecutive RTU failures means
                    # either the RS485 link is down (physical) or our TCP
                    # frame stream is desynced with the server's expectations.
                    # In both cases a fresh TCP session is the cheapest reset.
                    self._consecutive_rtu_failures += 1
                    if self._consecutive_rtu_failures >= self._rtu_failure_reconnect_threshold:
                        print("[Bridge] {} consecutive RTU failures — forcing reconnect".format(
                            self._consecutive_rtu_failures))
                        self.stats["reconnects"] += 1
                        self.stats["last_reconnect"] = "rtu_circuit_breaker"
                        self._consecutive_rtu_failures = 0
                        self._cleanup_socket()
                        continue

            except OSError as e:
                # ETIMEDOUT — keepalive window, normal.  Accept both
                # errno=110 (stdlib) and errno=116 (MicroPython ESP32) —
                # production data 2026-08-27 showed all residual reconnects
                # were errno=116 because MicroPython on ESP-IDF/LwIP raises
                # a different errno for the same POSIX condition.
                if e.args and e.args[0] in (110, 116):
                    self._idle_windows += 1
                    max_idle = cfg.get("max_idle_windows", 4)
                    if self._idle_windows < max_idle:
                        continue
                    print("[Bridge] No request from server for {} keepalive windows — reconnecting".format(
                        self._idle_windows))
                    self._idle_windows = 0
                    self.stats["reconnects"] += 1
                    self.stats["last_reconnect"] = "idle_timeout"
                    self._cleanup_socket()
                    continue
                # Log the errno so we know why we're reconnecting. Common:
                #   32   EPIPE          — send() after peer FIN
                #   104  ECONNRESET     — peer sent RST
                #   113  EHOSTUNREACH   — network temporarily unreachable
                #   116  ETIMEDOUT      — some MicroPython builds report this
                #   -1   MP_ENOTCONN    — MicroPython lwIP wrapping
                errno = e.args[0] if e.args else "?"
                reason = "OSError errno={}".format(errno)
                print("[Bridge] Reconnect on {}: {}".format(reason, e))
                self.stats["errors"] += 1
                self.stats["reconnects"] += 1
                self.stats["last_reconnect"] = reason
                self._cleanup_socket()
                time.sleep(1)

            except Exception as e:
                # Bare-catch fallback — everything that isn't OSError.  Log the
                # type so we know if it's a real Python bug vs a wrapped
                # network condition MicroPython raised as a generic Exception.
                reason = type(e).__name__
                print("[Bridge] Reconnect on {}: {}".format(reason, e))
                self.stats["errors"] += 1
                self.stats["reconnects"] += 1
                self.stats["last_reconnect"] = reason
                self._cleanup_socket()
                time.sleep(1)

    def _recv_exact(self, length):
        """
        Receive exact number of bytes.

        Returns:
            bytes on success
            None ONLY on genuine peer FIN (recv returned b"") — the caller
                logs this as "peer_closed"

        Raises:
            OSError — any socket-level error.  The caller's OSError handler
                logs the errno (32=EPIPE, 104=ECONNRESET, 113=EHOSTUNREACH,
                etc) so we can identify what's actually killing the socket.
                Previously this method swallowed all OSErrors and returned
                None, making every reconnect look like a clean FIN — which
                masked the real cause of residual churn.

            The only exception: OSError(ETIMEDOUT) at start-of-read is
            still swallowed via `raise` so the outer keepalive handler in
            run() sees it and `continue`s — that's the keepalive window,
            not a real error.

            Partial-read ETIMEDOUT (some data already received then
            timeout) still returns None so the caller reconnects; this
            represents a broken mid-message state, not a per-errno issue.
        """
        data = bytearray()
        while len(data) < length:
            try:
                chunk = self.socket.recv(length - len(data))
                if not chunk:
                    # Genuine peer FIN — clean close.  This is the ONLY
                    # path that legitimately maps to "peer_closed".
                    return None
                data.extend(chunk)
            except OSError as e:
                if e.args and e.args[0] in (110, 116):  # ETIMEDOUT on stdlib=110, MicroPython ESP32=116
                    # ETIMEDOUT: keepalive window at start-of-read → raise
                    # for outer to `continue`; partial-read → None so we
                    # reconnect on a broken state.
                    if not data:
                        raise
                    return None
                # Any other OSError: propagate so the outer handler logs
                # the errno.  This is the key change — previously we
                # returned None here, which was indistinguishable from a
                # peer FIN in the caller's eyes.
                raise
            except Exception:
                # Non-OSError Python-level exception: still return None so
                # the caller reconnects and labels it appropriately.
                return None
        return bytes(data)

    def get_stats(self):
        """Get bridge statistics."""
        return self.stats.copy()

    def reset_stats(self):
        """Reset statistics."""
        self.stats = {
            "requests": 0,
            "responses": 0,
            "errors": 0,
            "reconnects": 0,
        }

