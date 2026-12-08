"""Modbus RTU over a (Bluetooth) serial port."""

import re
import struct
import sys
import threading
import time

import serial
from serial.tools import list_ports

BT_NAME = "RuiDengDPS"
REPLY_TIMEOUT = 2.0  # normal reply time over Bluetooth: about 0.4 s
TRIES = 3


class LinkError(Exception):
    """The device could not be reached or did not answer properly."""


class ModbusError(LinkError):
    """The device answered with a Modbus exception."""


def crc16(data: bytes) -> bytes:
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return struct.pack("<H", c)


# -------------------------------------------------------------------------------------------- ports
def _bluetooth_name(mac: str) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    try:
        path = rf"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices\{mac.lower()}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            raw = winreg.QueryValueEx(key, "Name")[0]
        return raw.split(b"\0")[0].decode("utf-8", "replace").strip()
    except OSError:
        return None


def candidate_ports() -> list[dict]:
    """Outgoing Bluetooth COM ports with the name of the paired device."""
    out = []
    for p in list_ports.comports():
        m = re.search(r"^BTHENUM\\.*&([0-9A-F]{12})_", p.hwid or "", re.I)
        if m and int(m.group(1), 16):  # incoming ports have an all-zero address
            out.append({"port": p.device, "bluetooth_name": _bluetooth_name(m.group(1)), "mac": m.group(1)})
    return out


def resolve_port(setting: str) -> str:
    if setting.strip().lower() not in ("", "auto"):
        return setting.strip()
    ports = [c["port"] for c in candidate_ports() if (c["bluetooth_name"] or "").startswith(BT_NAME)]
    if len(ports) == 1:
        return ports[0]
    if not ports:
        raise LinkError(f"No Bluetooth COM port of a paired '{BT_NAME}' found. Pair the supply or set DPS_PORT.")
    raise LinkError(f"Several '{BT_NAME}' ports found ({', '.join(ports)}); set DPS_PORT to the right one")


# --------------------------------------------------------------------------------------------- link
class ModbusLink:
    """Opening a Bluetooth port takes over 10 s, so it stays open and is closed after `idle_close` seconds without use.

    While `hold()` is true the port is never closed for being idle.
    """

    def __init__(self, port_setting: str = "auto", baud: int = 9600, address: int = 1, idle_close: float = 120.0):
        self.port_setting, self.baud, self.address, self.idle_close = port_setting, baud, address, idle_close
        self.lock = threading.RLock()
        self.port: str | None = None
        self.hold = lambda: False
        self._ser: serial.Serial | None = None
        self._last_use = 0.0
        self._watchdog: threading.Thread | None = None

    @property
    def is_open(self) -> bool:
        return self._ser is not None

    # -- port -----------------------------------------------------------------------------------
    def _open(self) -> None:
        self.port = resolve_port(self.port_setting)
        error: Exception | None = None
        for attempt in range(2):
            if attempt:
                time.sleep(1)
            s = serial.Serial()
            s.port, s.baudrate, s.timeout, s.write_timeout = self.port, self.baud, 0.05, 3
            try:
                s.open()
            except (serial.SerialException, OSError) as e:
                error = e
                continue
            self._ser, self._last_use = s, time.monotonic()
            if self._watchdog is None:
                self._watchdog = threading.Thread(target=self._watch, daemon=True)
                self._watchdog.start()
            return
        hint = (
            "Another program or another MCP session is using the port."
            if "PermissionError" in str(error)
            else "Is the supply switched on, in range and not connected to another Bluetooth device?"
        )
        raise LinkError(f"Cannot open {self.port}: {error}. {hint}") from error

    def close(self) -> None:
        with self.lock:
            s, self._ser = self._ser, None
            if s is not None:
                try:
                    s.close()
                except (serial.SerialException, OSError):
                    pass

    def _watch(self) -> None:
        while True:
            time.sleep(2)
            with self.lock:
                if self._ser is not None and not self.hold() and time.monotonic() - self._last_use > self.idle_close:
                    self.close()

    # -- frames ---------------------------------------------------------------------------------
    def _exchange_once(self, request: bytes, size: int) -> bytes:
        """Send a request, return the reply without CRC. `size` = length of a normal reply including the CRC."""
        self._ser.reset_input_buffer()
        time.sleep(0.02)  # > 3.5 characters of silence between frames
        self._ser.write(request)
        address, function = request[0], request[1]
        buf = b""
        deadline = time.monotonic() + REPLY_TIMEOUT
        while time.monotonic() < deadline:
            buf += self._ser.read(max(1, self._ser.in_waiting))
            for i in range(len(buf) - 4):  # skips stray bytes in front of the reply
                if buf[i] != address or buf[i + 1] & 0x7F != function:
                    continue
                n = 5 if buf[i + 1] & 0x80 else size
                f = buf[i : i + n]
                if len(f) == n and crc16(f[:-2]) == f[-2:]:
                    if f[1] & 0x80:
                        raise ModbusError(f"The supply refused the request (Modbus exception {f[2]})")
                    return f[:-2]
        raise LinkError(f"No valid reply from address {self.address} on {self.port} (received {buf.hex() or 'nothing'})")

    def _exchange(self, pdu: bytes, size: int, retry: bool) -> bytes:
        body = bytes([self.address]) + pdu
        request = body + crc16(body)
        error: LinkError | None = None
        with self.lock:
            for attempt in range(TRIES if retry else 1):
                if attempt:
                    time.sleep(0.5)  # let a late reply arrive; it is then discarded
                if self._ser is None:
                    self._open()
                try:
                    reply = self._exchange_once(request, size)
                    self._last_use = time.monotonic()
                    return reply
                except ModbusError:
                    self._last_use = time.monotonic()
                    raise
                except LinkError as e:
                    error = e
                except (serial.SerialException, OSError) as e:
                    self.close()
                    error = LinkError(f"Communication on {self.port} failed: {e}")
                    error.__cause__ = e
            if retry:
                self.close()  # a fresh connection next time
            raise error

    def read(self, start: int, count: int) -> list[int]:
        r = self._exchange(struct.pack(">BHH", 3, start, count), 5 + 2 * count, True)
        if r[2] != 2 * count:
            raise LinkError(f"Unexpected reply length {r[2]}")
        return list(struct.unpack(f">{count}H", r[3:]))

    def write(self, start: int, value: int, retry: bool = True) -> None:
        """Write one register (function 0x06)."""
        pdu = struct.pack(">BHH", 6, start, value)
        if self._exchange(pdu, 8, retry)[1:] != pdu:
            raise LinkError("The supply did not confirm the written value")

    def write_many(self, start: int, values: list[int], retry: bool = True) -> None:
        """Write consecutive registers in one frame (function 0x10)."""
        n = len(values)
        pdu = struct.pack(f">BHHB{n}H", 16, start, n, 2 * n, *values)
        if self._exchange(pdu, 8, retry)[1:] != pdu[:5]:
            raise LinkError("The supply did not confirm the written registers")
