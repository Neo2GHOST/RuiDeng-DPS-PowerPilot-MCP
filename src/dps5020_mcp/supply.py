"""RuiDeng DPS5020: registers, limits and safe output control.

Registers: "DPS5020 Digital power communication protocol V1.2" (Hangzhou Rui Deng); checked on a device, see docs/NOTES.md.
"""

import csv
import math
import os
import threading
import time
from contextlib import contextmanager

from .link import LinkError, ModbusLink

MODEL = 5020
MAX_V, MAX_A = 50.0, 20.0
MAX_OVP, MAX_OCP, MAX_OPP = 51.0, 20.2, 999.9
REG_USET, REG_LOCK, REG_ONOFF, REG_BACKLIGHT, REG_RECALL = 0x00, 0x06, 0x09, 0x0A, 0x23
GROUP0, GROUP_STEP = 0x50, 0x10
G_OVP, G_POWER_ON = 2, 7
PROTECTION = {0: "OK", 1: "OVP", 2: "OCP", 3: "OPP"}
MAX_BLOCKING_S = 600
DROPOUT = 1.11  # the step-down converter needs an input of about 1.11 x the output voltage
INPUT_MARGIN_V = 1.0  # the supply silently ignores a voltage above input - 1 V, but takes over the current limit


class SupplyError(Exception):
    pass


def to_raw(value: float, per_unit: int, hi: float, name: str) -> int:
    if not math.isfinite(value):
        raise SupplyError(f"{name}={value} is not a number")
    raw = round(value * per_unit)
    if abs(value * per_unit - raw) > 1e-6 * max(1, abs(raw)):
        raise SupplyError(f"{name}={value}: the resolution is {1 / per_unit:g}")
    if not 0 <= raw / per_unit <= hi:
        raise SupplyError(f"{name}={value}: allowed range 0 to {hi:g}")
    return raw


def parse_main(r: list[int]) -> dict:
    v, a, on = r[2] / 100, r[3] / 100, r[9] == 1
    return {
        "output_on": on,
        "mode": ("CC" if r[8] else "CV") if on else None,
        "protection": PROTECTION.get(r[7], f"unknown ({r[7]})"),
        "voltage_v": v,
        "current_a": a,
        "power_w": round(v * a, 2),
        "set_voltage_v": r[0] / 100,
        "set_current_a": r[1] / 100,
        "input_voltage_v": r[5] / 100,
        "key_locked": r[6] == 1,
        "backlight": r[10],
        "model": r[11],
        "firmware": f"{r[12] // 10}.{r[12] % 10}",
    }


def parse_group(r: list[int]) -> dict:
    return {
        "voltage_v": r[0] / 100,
        "current_a": r[1] / 100,
        "ovp_v": r[2] / 100,
        "ocp_a": r[3] / 100,
        "opp_w": r[4] / 10,
        "backlight": r[5],
        "keep_output_on_recall": r[6] == 1,
        "output_on_at_power_up": r[7] == 1,
    }


def _power_up(m0: dict) -> dict:
    return {"voltage_v": m0["voltage_v"], "current_a": m0["current_a"], "output_on": m0["output_on_at_power_up"]}


class Supply:
    def __init__(self, link: ModbusLink, max_v: float = MAX_V, max_a: float = MAX_A, max_w: float = MAX_OPP):
        self.link = link
        self.max_v, self.max_a, self.max_w = min(max_v, MAX_V), min(max_a, MAX_A), max_w
        self.output_started_here = False
        self.auto_off_at: float | None = None
        self.last_auto_off: str | None = None
        self._timer: threading.Timer | None = None
        self._token = 0  # changes whenever an auto-off is cancelled; stale timers are ignored
        self._off_count = 0  # lets output_off stop a running sequence
        self._sequence = False
        link.hold = lambda: self.output_started_here or self._sequence

    # -- reading --------------------------------------------------------------------------------
    def read_main(self) -> dict:
        with self.link.lock:
            st = parse_main(self.link.read(0, 13))
            if st["model"] != MODEL:
                raise SupplyError(f"The connected device reports model {st['model']}; only the DPS5020 is supported")
            if not st["output_on"]:
                self.output_started_here = False  # tripped, or switched off at the panel
            return st

    def read_group(self, n: int) -> dict:
        return parse_group(self.link.read(GROUP0 + GROUP_STEP * n, 8))

    def status(self) -> dict:
        with self.link.lock:
            st, m0 = self.read_main(), self.read_group(0)
        st["protection_limits"] = {k: m0[k] for k in ("ovp_v", "ocp_a", "opp_w")}
        st["at_power_up"] = _power_up(m0)
        st["server_limits"] = {"max_voltage_v": self.max_v, "max_current_a": self.max_a, "max_power_w": self.max_w}
        st["port"] = self.link.port
        st["sequence_running"] = self._sequence
        if self.auto_off_at is not None:
            st["auto_off_in_s"] = round(max(0.0, self.auto_off_at - time.monotonic()), 1)
        if self.last_auto_off:
            st["last_auto_off"] = self.last_auto_off
        return st

    # -- settings -------------------------------------------------------------------------------
    def _setpoint(self, voltage_v: float, current_a: float) -> tuple[int, int]:
        u = to_raw(voltage_v, 100, self.max_v, "voltage_v")
        i = to_raw(current_a, 100, self.max_a, "current_a")
        if u * i / 1e4 > self.max_w:
            raise SupplyError(f"{u * i / 1e4:g} W is above the power limit of {self.max_w:g} W")
        return u, i

    def _no_sequence(self) -> None:
        if self._sequence:
            raise SupplyError("A sequence is running; call output_off to stop it")

    @staticmethod
    def _check_ovp(u: int, m0: dict) -> None:
        if u / 100 > m0["ovp_v"]:
            raise SupplyError(f"{u / 100} V is above the overvoltage protection ({m0['ovp_v']} V); see set_protection")

    @staticmethod
    def _check_input(u: int, st: dict) -> None:
        limit = round(st["input_voltage_v"] - INPUT_MARGIN_V, 2)
        if u / 100 > limit:
            raise SupplyError(
                f"{u / 100} V is not possible: the input is {st['input_voltage_v']} V and the supply accepts at most "
                f"{limit} V (input - {INPUT_MARGIN_V:g} V)"
            )

    @staticmethod
    def _warnings(u: int, i: int, st: dict, m0: dict) -> list[str]:
        w = []
        if u / 100 * DROPOUT > st["input_voltage_v"]:
            w.append(f"The input is only {st['input_voltage_v']} V; the output may not reach {u / 100} V")
        if i / 100 > m0["ocp_a"]:
            w.append(f"The current limit is above OCP ({m0['ocp_a']} A): the output trips instead of limiting the current")
        return w

    def _write_setpoint(self, u: int, i: int, previous: dict | None = None) -> dict:
        """Both values in one frame, read back; `previous` is restored if the supply took over only a part of it."""
        self.link.write_many(REG_USET, [u, i])
        for _ in range(3):
            st = self.read_main()
            if (st["set_voltage_v"], st["set_current_a"]) == (u / 100, i / 100):
                return st
        if previous is not None:
            old = [round(previous["set_voltage_v"] * 100), round(previous["set_current_a"] * 100)]
            self.link.write_many(REG_USET, old)
        raise SupplyError(
            f"The set point was not taken over: wanted {u / 100} V / {i / 100} A, the supply reported "
            f"{st['set_voltage_v']} V / {st['set_current_a']} A"
        )

    def set_output(self, voltage_v: float | None, current_a: float | None) -> dict:
        if voltage_v is None and current_a is None:
            raise SupplyError("Give voltage_v and/or current_a")
        with self.link.lock:
            self._no_sequence()
            st, m0 = self.read_main(), self.read_group(0)
            u, i = self._setpoint(
                st["set_voltage_v"] if voltage_v is None else voltage_v,
                st["set_current_a"] if current_a is None else current_a,
            )
            self._check_ovp(u, m0)
            self._check_input(u, st)
            return self._write_setpoint(u, i, st) | {"warnings": self._warnings(u, i, st, m0)}

    def set_protection(self, ovp_v: float | None, ocp_a: float | None, opp_w: float | None) -> dict:
        if ovp_v is None and ocp_a is None and opp_w is None:
            raise SupplyError("Give at least one of ovp_v, ocp_a, opp_w")
        with self.link.lock:
            self._no_sequence()
            m0 = self.read_group(0)
            want = [
                to_raw(m0["ovp_v"] if ovp_v is None else ovp_v, 100, MAX_OVP, "ovp_v"),
                to_raw(m0["ocp_a"] if ocp_a is None else ocp_a, 100, MAX_OCP, "ocp_a"),
                to_raw(m0["opp_w"] if opp_w is None else opp_w, 10, MAX_OPP, "opp_w"),
            ]
            self.link.write_many(GROUP0 + G_OVP, want)
            got = self.link.read(GROUP0 + G_OVP, 3)
        if got != want:
            raise SupplyError(f"The protection limits were not taken over: wanted {want}, read {got}")
        return {"ovp_v": got[0] / 100, "ocp_a": got[1] / 100, "opp_w": got[2] / 10}

    def set_power_up(self, voltage_v: float | None, current_a: float | None, output_on: bool | None) -> dict:
        """M0 is loaded at power-up. Writing its set point also changes the active one, which is restored here."""
        if voltage_v is None and current_a is None and output_on is None:
            raise SupplyError("Give at least one of voltage_v, current_a, output_on")
        with self.link.lock:
            self._no_sequence()
            st, m0 = self.read_main(), self.read_group(0)
            if st["output_on"]:
                raise SupplyError("Switch the output off before changing the power-up settings")
            if voltage_v is not None or current_a is not None:
                u, i = self._setpoint(
                    m0["voltage_v"] if voltage_v is None else voltage_v,
                    m0["current_a"] if current_a is None else current_a,
                )
                self._check_ovp(u, m0)
                self._check_input(u, st)
                self.link.write_many(GROUP0, [u, i])
                got = self.link.read(GROUP0, 2)
                self._write_setpoint(round(st["set_voltage_v"] * 100), round(st["set_current_a"] * 100))
                if got != [u, i]:
                    raise SupplyError(f"The power-up set point was not taken over: wanted {[u, i]}, read {got}")
            if output_on is not None:
                self.link.write(GROUP0 + G_POWER_ON, int(output_on))
            m0 = self.read_group(0)
            if output_on is not None and m0["output_on_at_power_up"] != output_on:
                raise SupplyError("The power-up output state was not taken over")
        return _power_up(m0)

    def set_options(self, key_lock: bool | None, backlight: int | None) -> dict:
        if backlight is not None and not 0 <= backlight <= 5:
            raise SupplyError("backlight must be 0 to 5")
        jobs = [(reg, int(val)) for reg, val in ((REG_LOCK, key_lock), (REG_BACKLIGHT, backlight)) if val is not None]
        if not jobs:
            raise SupplyError("Give at least one option")
        with self.link.lock:
            for reg, val in jobs:
                self.link.write(reg, val)
                if (got := self.link.read(reg, 1)[0]) != val:
                    raise SupplyError(f"Register 0x{reg:02X} was not taken over: wanted {val}, read {got}")
            st = self.read_main()
        return {"key_locked": st["key_locked"], "backlight": st["backlight"]}

    # -- presets --------------------------------------------------------------------------------
    def presets(self) -> dict:
        return {f"M{n}": self.read_group(n) for n in range(10)}

    @staticmethod
    def _check_preset(n: int) -> None:
        if not 1 <= n <= 9:
            raise SupplyError("number must be 1 to 9 (M0 holds the power-up settings)")

    def save_preset(self, n: int, voltage_v, current_a, ovp_v, ocp_a, opp_w) -> dict:
        self._check_preset(n)
        u, i = self._setpoint(voltage_v, current_a)
        want = [
            u, i,
            to_raw(ovp_v, 100, MAX_OVP, "ovp_v"),
            to_raw(ocp_a, 100, MAX_OCP, "ocp_a"),
            to_raw(opp_w, 10, MAX_OPP, "opp_w"),
        ]
        base = GROUP0 + GROUP_STEP * n
        with self.link.lock:
            self.link.write_many(base, want)
            if (got := self.link.read(base, 5)) != want:
                raise SupplyError(f"The preset was not stored: wanted {want}, read {got}")
            return self.read_group(n)

    def recall_preset(self, n: int) -> dict:
        self._check_preset(n)
        with self.link.lock:
            self._no_sequence()
            st = self.read_main()
            if st["output_on"]:
                raise SupplyError("Switch the output off before recalling a preset")
            g = self.read_group(n)
            u, _ = self._setpoint(g["voltage_v"], g["current_a"])  # server limits
            self._check_input(u, st)  # the supply itself does not check it here
            self.link.write(REG_RECALL, n)
            for _ in range(3):
                st = self.status()
                if (st["set_voltage_v"], st["set_current_a"]) == (g["voltage_v"], g["current_a"]):
                    break
            if st["output_on"]:
                self.output_off()
                raise SupplyError(f"Recalling M{n} switched the output on; it was switched off again")
            if (st["set_voltage_v"], st["set_current_a"]) != (g["voltage_v"], g["current_a"]):
                raise SupplyError(f"Preset M{n} was not recalled: {st}")
            return st

    # -- output ---------------------------------------------------------------------------------
    def _switch_on(self, u: int, i: int) -> dict:
        """Caller holds the lock. The ON command is not repeated: it could re-enable an output that has tripped."""
        st, m0 = self.read_main(), self.read_group(0)
        self._check_ovp(u, m0)
        self._check_input(u, st)
        warnings = self._warnings(u, i, st, m0)
        if st["key_locked"]:
            warnings.append("The front panel keys are locked: the output cannot be switched off at the device")
        was_on = st["output_on"]
        self._write_setpoint(u, i, st)
        self.output_started_here = True
        if not was_on:
            self.link.write(REG_ONOFF, 1, retry=False)
            time.sleep(0.3)
        for _ in range(2):
            st = self.read_main()
            if st["output_on"]:
                self.output_started_here = True
                return st | {"warnings": warnings}
        self.output_off()  # whatever happened, do not leave a late switch-on behind
        raise SupplyError(f"The output did not stay on (protection: {st['protection']})")

    def output_on(self, voltage_v: float, current_a: float, duration_s: float | None = None) -> dict:
        u, i = self._setpoint(voltage_v, current_a)
        if duration_s is not None and not 0.5 <= duration_s <= 86_400:
            raise SupplyError("duration_s must be 0.5 to 86400")
        with self.link.lock:
            self._no_sequence()
            try:
                st = self._switch_on(u, i)
            except LinkError as e:
                raise SupplyError(f"{e}. {self._emergency_off()}") from e
            self._cancel_timer()
            self.last_auto_off = None
            if duration_s is not None:
                self._arm_timer(duration_s)
                st["auto_off_in_s"] = duration_s
            return st

    def _emergency_off(self) -> str:
        try:
            self.output_off()
            return "The output was switched off."
        except (LinkError, SupplyError) as e:
            return f"THE OUTPUT STATE IS UNKNOWN, switch it off at the device ({e})."

    def output_off(self) -> dict:
        """Switch off, verify with a separate read, stop a running sequence."""
        self._off_count += 1
        with self.link.lock:
            for _ in range(3):
                self.link.write(REG_ONOFF, 0)
                st = self.read_main()
                if not st["output_on"]:
                    self._cancel_timer()
                    self.output_started_here = False
                    return st
        raise SupplyError("THE OUTPUT IS STILL ON after three switch-off commands. Switch it off at the device.")

    # -- auto-off -------------------------------------------------------------------------------
    def _cancel_timer(self) -> None:
        self._token += 1
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self.auto_off_at = None

    def _arm_timer(self, seconds: float) -> None:
        self.auto_off_at = time.monotonic() + seconds
        self._timer = threading.Timer(seconds, self._auto_off, (self._token,))
        self._timer.daemon = True
        self._timer.start()

    def _auto_off(self, token: int) -> None:
        for _ in range(20):
            with self.link.lock:
                if token != self._token:
                    return  # superseded by a newer command
                try:
                    self.output_off()
                    self.last_auto_off = "ok"
                    return
                except (LinkError, SupplyError) as e:
                    self.last_auto_off = f"FAILED: {e}"
            time.sleep(2)

    def shutdown(self, keep_output: bool = False) -> None:
        with self.link.lock:
            try:
                if (self.output_started_here or self._sequence) and not keep_output:
                    self.output_off()
            finally:
                self.link.close()

    # -- measuring ------------------------------------------------------------------------------
    def measure(self, duration_s: float, interval_s: float, save_path: str | None, max_points: int = 60) -> dict:
        for name, x in (("duration_s", duration_s), ("interval_s", interval_s)):
            if not 0 <= x <= MAX_BLOCKING_S:
                raise SupplyError(f"{name} must be 0 to {MAX_BLOCKING_S}")
        with _csv_writer(save_path) as row:
            first = st = self.read_main()
            if duration_s == 0:
                row(0.0, first)
                return first
            t0, rows = time.monotonic(), []
            while True:
                t = time.monotonic() - t0
                rows.append((t, st["voltage_v"], st["current_a"], st["input_voltage_v"]))
                row(t, st)
                due = max(len(rows) * interval_s, t)
                if t >= duration_s or due > duration_s:
                    break
                time.sleep(due - t)
                st = self.read_main()
        return _summary(rows, max_points) | {
            "first_state": {k: first[k] for k in ("output_on", "mode", "protection")},
            "last_state": {k: st[k] for k in ("output_on", "mode", "protection")},
            "saved_to": save_path,
        }

    def run_sequence(self, steps: list[tuple[float, float, float]], save_path: str | None) -> dict:
        """Play (voltage, current limit, dwell) steps, measure at the end of every dwell, then switch off."""
        if not steps:
            raise SupplyError("steps is empty")
        checked = []
        for v, a, dwell in steps:  # everything is validated before the output is switched on
            if not (math.isfinite(dwell) and dwell >= 0):
                raise SupplyError("dwell_s must not be negative")
            checked.append((*self._setpoint(v, a), dwell))
        if sum(d + 1.5 for *_, d in checked) > MAX_BLOCKING_S:
            raise SupplyError(f"The sequence would take more than {MAX_BLOCKING_S} s (about 1.5 s per step + dwell)")
        with _csv_writer(save_path) as row:
            with self.link.lock:
                self._no_sequence()
                st, m0 = self.read_main(), self.read_group(0)
                if st["output_on"]:
                    raise SupplyError("The output is already on; call output_off first")
                for u, _, _ in checked:
                    self._check_ovp(u, m0)
                    self._check_input(u, st)
                self._cancel_timer()
                self.last_auto_off = None
                self._sequence, off0 = True, self._off_count
            log, stopped, warnings, t0 = [], None, [], time.monotonic()
            try:
                for n, (u, i, dwell) in enumerate(checked):
                    with self.link.lock:
                        if self._off_count == off0:
                            if n == 0:
                                warnings = self._switch_on(u, i)["warnings"]
                            else:
                                self._write_setpoint(u, i)
                    end = time.monotonic() + dwell
                    while (left := end - time.monotonic()) > 0 and self._off_count == off0:
                        time.sleep(min(0.1, left))
                    if self._off_count != off0:
                        stopped = "stopped by output_off"
                        break
                    st = self.read_main()
                    t = time.monotonic() - t0
                    row(t, st)
                    if not st["output_on"]:
                        stopped = f"the output went off by itself or at the panel (protection: {st['protection']})"
                        break
                    keys = ("set_voltage_v", "set_current_a", "voltage_v", "current_a", "power_w", "mode")
                    log.append({"t_s": round(t, 2)} | {k: st[k] for k in keys})
            finally:
                try:
                    final = self.output_off()
                finally:
                    self._sequence = False
        return {
            "steps": log, "completed": stopped is None, "stopped_because": stopped, "warnings": warnings,
            "output_on": final["output_on"], "saved_to": save_path,
        }


# ----------------------------------------------------------------------------------------- helpers
def _summary(rows: list[tuple], max_points: int) -> dict:
    def stat(values):
        return {"min": min(values), "mean": round(sum(values) / len(values), 4), "max": max(values)}

    def integral_h(y):
        return sum((y[k] + y[k - 1]) / 2 * (t[k] - t[k - 1]) for k in range(1, len(t))) / 3600

    t, v, a, vin = zip(*rows)
    p = [round(x * y, 4) for x, y in zip(v, a)]
    step = max(1, math.ceil(len(rows) / max_points))
    return {
        "samples": len(rows), "duration_s": round(t[-1], 2),
        "voltage_v": stat(v), "current_a": stat(a), "power_w": stat(p), "input_voltage_v": stat(vin),
        "charge_ah": round(integral_h(a), 5), "energy_wh": round(integral_h(p), 5),
        "series_t_v_a": [[round(r[0], 2), r[1], r[2]] for r in rows[::step]],
    }


@contextmanager
def _csv_writer(path: str | None):
    if path is None:
        yield lambda t, st: None
        return
    if not os.path.isabs(path):
        raise SupplyError("save_path must be an absolute path")
    try:
        f = open(path, "x", newline="", encoding="utf-8")  # never overwrites
    except OSError as e:
        raise SupplyError(f"Cannot create {path}: {e}") from e
    keys = ("voltage_v", "current_a", "power_w", "input_voltage_v", "output_on", "mode", "protection")
    with f:
        w = csv.writer(f)
        w.writerow(["t_s", *keys])

        def row(t, st):
            w.writerow([f"{t:.3f}", *(int(st[k]) if k == "output_on" else st[k] for k in keys)])
            f.flush()

        yield row
