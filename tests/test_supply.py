"""Offline tests against a simulated DPS5020 (register values modelled on the real device, firmware 1.6)."""

import struct
import threading
import time

import pytest

from dps5020_mcp import link as lk
from dps5020_mcp import supply as sp
from dps5020_mcp.link import LinkError, ModbusError, ModbusLink, crc16
from dps5020_mcp.supply import Supply, SupplyError

GROUP = [500, 2010, 5100, 2020, 9999, 4, 0, 0]


class FakeSerial:
    """Modbus slave behind a pyserial-like interface."""

    def __init__(self):
        self.regs = {i: v for i, v in enumerate([330, 100, 0, 0, 0, 3752, 0, 0, 0, 0, 4, 5020, 16])}
        for n in range(10):
            for k, v in enumerate(GROUP):
                self.regs[0x50 + 16 * n + k] = v
        self.writes = []
        self.out = b""
        self.prefix = b""  # stray bytes in front of the next reply
        self.drop = 0  # replies to swallow
        self.trip = 0  # protection code raised when the output is switched on
        self.ignore_off = False
        self.input_margin = 100
        self.load_ohm = None
        self.closed = False
        self.fail = None  # predicate(function, register): swallow the reply although it was executed

    in_waiting = property(lambda self: len(self.out))

    def reset_input_buffer(self):
        self.out = b""

    def close(self):
        self.closed = True

    def read(self, n):
        if not self.out:
            time.sleep(0.005)
        r, self.out = self.out[:n], self.out[n:]
        return r

    def _set(self, reg, val):
        self.writes.append((reg, val))
        if reg == 0x09:
            if val and self.trip:
                self.regs[7] = self.trip
                val = 0
            elif not val and self.ignore_off:
                val = 1
        if reg == 0x23:
            for k in range(8):
                self.regs[0x50 + k] = self.regs[0x50 + 16 * val + k]
            self.regs[0], self.regs[1] = self.regs[0x50], self.regs[0x51]
            return
        if reg in (0, 0x50) and val > self.regs[5] - self.input_margin:
            return  # the real device ignores the voltage only
        if reg in (0x50, 0x51):  # writing M0 also changes the active set point
            self.regs[reg - 0x50] = val
        self.regs[reg] = val

    def _update(self):
        on, u = self.regs[9], self.regs[0]
        self.regs[2] = u if on else 0
        self.regs[3] = round(u / self.load_ohm) if on and self.load_ohm else 0

    def write(self, frame):
        assert crc16(frame[:-2]) == frame[-2:]
        addr, fn, reg, x = struct.unpack(">BBHH", frame[:6])
        assert addr == 1
        if fn == 3:
            self._update()
            body = bytes([1, 3, 2 * x]) + b"".join(struct.pack(">H", self.regs.get(reg + k, 0)) for k in range(x))
        elif fn == 6:
            self._set(reg, x)
            body = frame[:6]
        else:
            for k in range(x):
                self._set(reg + k, struct.unpack(">H", frame[7 + 2 * k : 9 + 2 * k])[0])
            body = frame[:6]
        if self.drop:
            self.drop -= 1
            return
        if self.fail and self.fail(fn, reg):
            return
        self.out, self.prefix = self.prefix + body + crc16(body), b""


@pytest.fixture
def dev(monkeypatch):
    monkeypatch.setattr(lk, "REPLY_TIMEOUT", 0.1)
    return FakeSerial()


@pytest.fixture
def psu(dev):
    link = ModbusLink("COMX")
    link._open = lambda: setattr(link, "_ser", dev)
    link.port = "COMX"
    return Supply(link)


def on_writes(dev):
    return [w for w in dev.writes if w == (9, 1)]


# ------------------------------------------------------------------------------------------ link
def test_crc_example_from_the_protocol():
    assert crc16(bytes.fromhex("010300020002")) == bytes.fromhex("65CB")


def test_stray_bytes_and_lost_replies(psu, dev):
    dev.prefix = b"\x00\x01\x03\xff"
    assert psu.link.read(0x0B, 1) == [5020]
    dev.drop = 2
    assert psu.link.read(0x0B, 1) == [5020]


def test_dead_device_closes_the_port(psu, dev):
    dev.drop = 99
    with pytest.raises(LinkError, match="No valid reply"):
        psu.link.read(0, 13)
    assert not psu.link.is_open and dev.closed


def test_modbus_exception(psu, dev):
    def write(frame):
        body = bytes([1, 0x83, 2])
        dev.out = body + crc16(body)

    dev.write = write
    with pytest.raises(ModbusError, match="exception 2"):
        psu.link.read(0, 13)


def test_port_detection(monkeypatch):
    class P:
        def __init__(self, device, hwid):
            self.device, self.hwid = device, hwid

    bt = r"BTHENUM\{00001101-0000-1000-8000-00805F9B34FB}_LOCALMFG&0002\7&19C93D7A&0&%s_C00000000"
    ports = [P("COM3", "USB VID:PID=041E:3264"), P("COM7", bt % ("0" * 12)), P("COM8", bt % "001122334455")]
    monkeypatch.setattr(lk.list_ports, "comports", lambda: ports)
    monkeypatch.setattr(lk, "_bluetooth_name", lambda mac: "RuiDengDPS")
    assert lk.resolve_port("auto") == "COM8"
    assert lk.resolve_port("COM5") == "COM5"
    ports.append(P("COM9", bt % "001122334466"))
    with pytest.raises(LinkError, match="Several"):
        lk.resolve_port("auto")
    monkeypatch.setattr(lk, "_bluetooth_name", lambda mac: "Headset")
    with pytest.raises(LinkError, match="No Bluetooth"):
        lk.resolve_port("auto")


# --------------------------------------------------------------------------------------- reading
def test_status(psu):
    st = psu.status()
    assert (st["set_voltage_v"], st["set_current_a"], st["input_voltage_v"]) == (3.3, 1.0, 37.52)
    assert st["output_on"] is False and st["mode"] is None and st["firmware"] == "1.6"
    assert st["protection_limits"] == {"ovp_v": 51.0, "ocp_a": 20.2, "opp_w": 999.9}


def test_wrong_model_is_refused(psu, dev):
    dev.regs[0x0B] = 5005
    with pytest.raises(SupplyError, match="5005"):
        psu.output_on(1, 0.1)
    assert not dev.writes


# ---------------------------------------------------------------------------------------- limits
@pytest.mark.parametrize("v,a", [(50.01, 1), (-0.01, 1), (1, 20.01), (1.005, 1), (float("nan"), 1), (1, float("inf"))])
def test_bad_set_points(psu, dev, v, a):
    for call in (psu.output_on, psu.set_output, lambda v, a: psu.run_sequence([(v, a, 0)], None)):
        with pytest.raises(SupplyError):
            call(v, a)
    assert not dev.writes


def test_server_limits(dev, psu):
    psu.max_v, psu.max_a, psu.max_w = 5.0, 2.0, 6.0
    for v, a in ((5.01, 1), (1, 2.01), (5, 1.5)):
        with pytest.raises(SupplyError):
            psu.output_on(v, a)
    with pytest.raises(SupplyError):
        psu.recall_preset(1)  # 5 V / 20.1 A
    assert not dev.writes
    assert psu.output_on(5, 1.2)["output_on"]


def test_ovp_below_set_point_is_refused(psu, dev):
    psu.set_protection(4.0, None, None)
    with pytest.raises(SupplyError, match="overvoltage"):
        psu.output_on(4.01, 0.1)
    with pytest.raises(SupplyError, match="overvoltage"):
        psu.set_output(5, None)
    with pytest.raises(SupplyError, match="overvoltage"):
        psu.run_sequence([(1, 0.1, 0), (5, 0.1, 0)], None)
    assert not on_writes(dev)


def test_voltage_above_the_input_is_refused(psu, dev):
    """Found on the device: U-SET above input - 1 V is ignored, I-SET of the same frame is not."""
    psu.save_preset(4, 45, 1, 51, 2, 50)
    del dev.writes[:]
    for call in (
        lambda: psu.set_output(36.53, 5), lambda: psu.output_on(37, 5), lambda: psu.set_power_up(40, 1, None),
        lambda: psu.recall_preset(4), lambda: psu.run_sequence([(1, 1, 0), (40, 1, 0)], None),
    ):
        with pytest.raises(SupplyError, match="input is 37.52 V.*at most 36.52 V"):
            call()
    assert not dev.writes
    assert psu.set_output(36.52, 5)["set_voltage_v"] == 36.52


def test_half_accepted_set_point_is_undone(psu, dev):
    dev.input_margin = 1000  # the input check of the server passes, the device refuses
    for call in (psu.set_output, psu.output_on):
        with pytest.raises(SupplyError, match="not taken over"):
            call(30, 5)
        assert (dev.regs[0], dev.regs[1], dev.regs[9]) == (330, 100, 0)


def test_warnings(psu):
    assert "input is only" in psu.set_output(36, None)["warnings"][0]
    psu.set_protection(None, 0.5, None)
    assert "OCP" in psu.set_output(3, 1)["warnings"][0]


# --------------------------------------------------------------------------------------- settings
def test_set_one_value_keeps_the_other(psu, dev):
    st = psu.set_output(12.34, None)
    assert (st["set_voltage_v"], st["set_current_a"]) == (12.34, 1.0)
    assert dev.writes == [(0, 1234), (1, 100)]


def test_protection_and_options(psu, dev):
    assert psu.set_protection(6, 1.5, 9.5) == {"ovp_v": 6.0, "ocp_a": 1.5, "opp_w": 9.5}
    assert [dev.regs[r] for r in (0x52, 0x53, 0x54)] == [600, 150, 95]
    assert psu.set_options(True, 2) == {"key_locked": True, "backlight": 2}
    with pytest.raises(SupplyError):
        psu.set_options(None, 6)


def test_power_up(psu, dev):
    psu.set_output(1.5, 0.3)
    assert psu.status()["at_power_up"] == {"voltage_v": 5.0, "current_a": 20.1, "output_on": False}
    with pytest.raises(SupplyError):
        psu.set_power_up(60, None, None)
    with pytest.raises(SupplyError):
        psu.set_power_up(3.3, None, None)  # the stored 20.1 A is above the server limit
    assert psu.set_power_up(3.3, 1, True) == {"voltage_v": 3.3, "current_a": 1.0, "output_on": True}
    assert (dev.regs[0], dev.regs[1]) == (150, 30)  # the active set point is kept
    assert psu.set_power_up(None, None, False)["output_on"] is False
    psu.output_on(1, 0.1)
    with pytest.raises(SupplyError, match="off before"):
        psu.set_power_up(None, None, True)


def test_presets(psu, dev):
    g = psu.save_preset(3, 9, 0.5, 10, 1, 20)
    assert (g["voltage_v"], g["ocp_a"], g["opp_w"]) == (9.0, 1.0, 20.0)
    assert psu.recall_preset(3)["set_voltage_v"] == 9.0
    for n in (0, 10):
        with pytest.raises(SupplyError):
            psu.save_preset(n, 1, 1, 2, 2, 2)
    psu.output_on(1, 0.1)
    with pytest.raises(SupplyError, match="off before"):
        psu.recall_preset(3)


# ----------------------------------------------------------------------------------------- output
def test_on_writes_set_point_first(psu, dev):
    st = psu.output_on(5, 0.2)
    assert dev.writes == [(0, 500), (1, 20), (9, 1)]
    assert st["output_on"] and st["mode"] == "CV" and st["voltage_v"] == 5.0
    psu.output_on(6, 0.2)  # change of a running output: no second ON command
    assert len(on_writes(dev)) == 1
    psu.shutdown()
    assert dev.regs[9] == 0


def test_output_not_started_here_survives_shutdown(psu, dev):
    dev.regs[9] = 1
    psu.status()
    psu.shutdown()
    assert dev.regs[9] == 1


def test_keep_output(psu, dev):
    psu.output_on(1, 0.1)
    psu.shutdown(keep_output=True)
    assert dev.regs[9] == 1


def test_trip_is_reported(psu, dev):
    dev.trip = 2
    with pytest.raises(SupplyError, match="OCP"):
        psu.output_on(5, 1)
    assert len(on_writes(dev)) == 1 and not psu.output_started_here


def test_unconfirmed_on_is_not_repeated_and_goes_off(psu, dev):
    dev.fail = lambda fn, reg: fn == 6 and reg == 9 and dev.regs[9] == 1
    with pytest.raises(SupplyError, match="was switched off"):
        psu.output_on(5, 1)
    assert len(on_writes(dev)) == 1 and dev.regs[9] == 0


def test_stuck_output_is_reported(psu, dev):
    psu.output_on(1, 0.1)
    dev.ignore_off = True
    with pytest.raises(SupplyError, match="STILL ON"):
        psu.output_off()


def test_auto_off(psu, dev):
    psu.output_on(1, 0.1, 0.5)
    assert psu.status()["auto_off_in_s"] <= 0.5
    time.sleep(0.9)
    assert dev.regs[9] == 0 and psu.last_auto_off == "ok"


def test_refused_change_keeps_auto_off(psu, dev):
    psu.output_on(1, 0.1, 0.8)
    psu.set_protection(2, None, None)
    with pytest.raises(SupplyError):
        psu.output_on(3, 0.1)
    time.sleep(1.2)
    assert dev.regs[9] == 0


def test_new_on_supersedes_auto_off(psu, dev):
    psu.output_on(1, 0.1, 0.5)
    psu.output_on(1, 0.1)
    time.sleep(0.9)
    assert dev.regs[9] == 1


def test_idle_hold(psu, dev):
    assert not psu.link.hold()
    psu.output_on(1, 0.1)
    assert psu.link.hold()
    dev.regs[9] = 0  # switched off at the panel
    psu.status()
    assert not psu.link.hold()


# ------------------------------------------------------------------------------ measure / sequence
def test_measure(psu, dev, tmp_path):
    assert psu.measure(0, 1, None)["voltage_v"] == 0
    dev.load_ohm = 10
    psu.output_on(5, 1)
    path = tmp_path / "m.csv"
    r = psu.measure(0.5, 0.1, str(path))
    assert r["voltage_v"]["mean"] == 5 and r["current_a"]["max"] == 0.5 and r["power_w"]["max"] == 2.5
    assert 4 <= r["samples"] <= 6
    assert len(path.read_text().splitlines()) == r["samples"] + 1
    with pytest.raises(SupplyError, match="Cannot create"):
        psu.measure(0, 1, str(path))
    with pytest.raises(SupplyError, match="absolute"):
        psu.measure(0, 1, "x.csv")


def test_sequence(psu, dev):
    dev.load_ohm = 10
    r = psu.run_sequence([(1, 1, 0.05), (2, 1, 0.05), (3, 1, 0.05)], None)
    assert [s["current_a"] for s in r["steps"]] == [0.1, 0.2, 0.3]
    assert r["completed"] and r["output_on"] is False and dev.regs[9] == 0 and len(on_writes(dev)) == 1


def test_sequence_stopped_by_output_off(psu, dev):
    res = {}
    t = threading.Thread(target=lambda: res.update(psu.run_sequence([(1, 1, 5), (2, 1, 5)], None)))
    t.start()
    time.sleep(0.8)
    with pytest.raises(SupplyError, match="sequence is running"):
        psu.output_on(1, 1)
    psu.output_off()
    t.join(2)
    assert not t.is_alive() and res["completed"] is False and dev.regs[9] == 0 and not psu._sequence


def test_sequence_trip_and_link_loss(psu, dev):
    dev.trip = 1
    with pytest.raises(SupplyError, match="OVP"):
        psu.run_sequence([(1, 1, 0)], None)
    assert not psu._sequence
    dev.trip = 0
    real, count = dev.write, [0]

    def write(frame):
        if frame[1] == 16 and dev.regs[9]:
            count[0] += 1
            return  # set point of the second step never confirmed
        real(frame)

    dev.write = write
    with pytest.raises(LinkError):
        psu.run_sequence([(1, 1, 0), (2, 1, 0)], None)
    assert count[0] == lk.TRIES and dev.regs[9] == 0 and not psu._sequence


def test_sequence_refuses_running_output(psu, dev):
    psu.output_on(1, 0.1)
    with pytest.raises(SupplyError, match="already on"):
        psu.run_sequence([(1, 1, 0)], None)
    assert dev.regs[9] == 1
    with pytest.raises(SupplyError, match="600"):
        psu.run_sequence([(1, 1, 700)], None)
    assert sp.MAX_BLOCKING_S == 600
