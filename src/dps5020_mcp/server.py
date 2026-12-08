"""MCP tools for the RuiDeng DPS5020 power supply."""

import functools
import os
import sys

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from .link import LinkError, ModbusLink, candidate_ports
from .supply import MAX_A, MAX_OPP, MAX_V, Supply, SupplyError

ENV = os.environ.get
PORT = ENV("DPS_PORT", "auto")
KEEP_OUTPUT_ON = ENV("DPS_KEEP_OUTPUT_ON", "0").lower() in ("1", "true", "yes")

_supply = Supply(
    ModbusLink(PORT, int(ENV("DPS_BAUD", "9600")), int(ENV("DPS_ADDRESS", "1")), float(ENV("DPS_IDLE_CLOSE_S", "120"))),
    float(ENV("DPS_MAX_VOLTAGE_V", str(MAX_V))),
    float(ENV("DPS_MAX_CURRENT_A", str(MAX_A))),
    float(ENV("DPS_MAX_POWER_W", str(MAX_OPP))),
)

mcp = MCPServer(
    name="dps5020",
    instructions=(
        "Controls a RuiDeng DPS5020 programmable DC power supply (0-50 V, 0-20 A, step-down module) over Bluetooth serial "
        f"(port: {PORT}). Start with get_status. The first call after a pause can take 13 s (Bluetooth connection), "
        "further ones about 0.5-2 s. Units: V, A, W, s; resolution 0.01 V and 0.01 A. "
        f"Server limits: {_supply.max_v:g} V, {_supply.max_a:g} A, {_supply.max_w:g} W; never work around a refusal. "
        "The voltage can be at most the input voltage - 1 V; the output may reach less (see warnings). "
        "SAFETY: output_on and run_sequence ENERGISE the connected equipment, and set_voltage_current acts at once while "
        "the output is on. Before the first use ask the user what is connected, its polarity, and its maximum voltage and "
        "current; set the current limit and the protections (set_protection) accordingly. Prefer duration_s and call "
        "output_off when done. Output enabled here is also switched off when this server ends normally. Remote control is "
        "no safety device: if the Bluetooth link is lost the output stays on. Tell the user if "
        "at_power_up.output_on is true. power_w is computed from the voltage and current readings."
    ),
)

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False)
SAFE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
ACTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)


def tool(annotations: ToolAnnotations):
    """Register a tool; every exception reaches the AI client with its real message."""

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except ToolError:
                raise
            except (LinkError, SupplyError) as e:
                raise ToolError(str(e)) from e
            except Exception as e:  # noqa: BLE001
                raise ToolError(f"{type(e).__name__}: {e}") from e

        return mcp.tool(annotations=annotations)(wrapper)

    return deco


@tool(READ)
def list_ports() -> dict:
    """Bluetooth COM ports of paired devices on this PC and the configured port. Does not touch the supply."""
    return {"configured": PORT, "candidates": candidate_ports(), "connected": _supply.link.is_open}


@tool(READ)
def get_status() -> dict:
    """Output state, CV/CC, readings, set points, input voltage, protection state and limits, auto-off state.

    protection: OK, or the protection that tripped (OVP, OCP, OPP). mode is null while the output is off.
    at_power_up: what the supply does by itself when its input power comes back.
    """
    return _supply.status()


@tool(SAFE)
def measure(duration_s: float = 0, interval_s: float = 1.0, save_path: str | None = None) -> dict:
    """Read output voltage, current, power and input voltage.

    duration_s=0: one reading. Otherwise samples for up to 600 s (blocks; at most about 2 samples per second) and returns
    statistics, charge, energy and a thinned series. save_path: absolute path of a new CSV file for all samples.
    """
    return _supply.measure(duration_s, interval_s, save_path)


@tool(ACTIVE)
def set_voltage_current(voltage_v: float | None = None, current_a: float | None = None) -> dict:
    """Set the output voltage and/or current limit. Takes effect IMMEDIATELY if the output is on.

    Does not change the power-up settings (see set_power_up).
    """
    return _supply.set_output(voltage_v, current_a)


@tool(ACTIVE)
def set_protection(ovp_v: float | None = None, ocp_a: float | None = None, opp_w: float | None = None) -> dict:
    """Set overvoltage / overcurrent / overpower protection of the supply (the output switches off when exceeded)."""
    return _supply.set_protection(ovp_v, ocp_a, opp_w)


@tool(ACTIVE)
def output_on(voltage_v: float, current_a: float, duration_s: float | None = None) -> dict:
    """Set voltage and current limit and switch the output ON NOW (or change a running output).

    duration_s: the output goes off automatically after this time; without it it stays on until output_off or the end of
    this server.
    """
    return _supply.output_on(voltage_v, current_a, duration_s)


@tool(SAFE)
def output_off() -> dict:
    """Switch the output off, stop a running sequence and verify the state by reading it back."""
    return _supply.output_off()


@tool(ACTIVE)
def run_sequence(steps: list[list[float]], save_path: str | None = None) -> dict:
    """Switch the output ON and play [voltage_v, current_a, dwell_s] steps, then switch it off.

    Every step is measured at the end of its dwell. Blocks (max 600 s; about 1.5 s per step is added). All steps are
    checked first. output_off stops it. Good for I-V curves. save_path: absolute path of a new CSV file.
    """
    if any(len(s) != 3 for s in steps):
        raise SupplyError("Every step must be [voltage_v, current_a, dwell_s]")
    return _supply.run_sequence([(s[0], s[1], s[2]) for s in steps], save_path)


@tool(READ)
def get_presets() -> dict:
    """The stored data groups M0 (power-up settings and active protections) to M9. Takes about 5 s."""
    return _supply.presets()


@tool(ACTIVE)
def save_preset(
    number: int, voltage_v: float, current_a: float, ovp_v: float = 51.0, ocp_a: float = 20.2, opp_w: float = 999.9
) -> dict:
    """Overwrite preset M1-M9 in the supply. Needs the user's consent. Does not change the output."""
    return _supply.save_preset(number, voltage_v, current_a, ovp_v, ocp_a, opp_w)


@tool(ACTIVE)
def recall_preset(number: int) -> dict:
    """Load preset M1-M9 (set points, protections). Only while the output is off.

    The supply also copies the preset over its power-up settings (M0), including output on/off at power-up.
    """
    return _supply.recall_preset(number)


@tool(ACTIVE)
def set_power_up(voltage_v: float | None = None, current_a: float | None = None, output_on: bool | None = None) -> dict:
    """Stored set point and output state after the supply is powered up. Needs the user's consent; output must be off.

    output_on=true: the output switches ON BY ITSELF whenever the input power comes back.
    """
    return _supply.set_power_up(voltage_v, current_a, output_on)


@tool(ACTIVE)
def set_options(key_lock: bool | None = None, backlight: int | None = None) -> dict:
    """Front panel key lock and backlight (0-5)."""
    return _supply.set_options(key_lock, backlight)


@tool(SAFE)
def disconnect() -> dict:
    """Close the Bluetooth port so that other programs can use it. Refused while output enabled here is on."""
    with _supply.link.lock:
        if _supply.link.hold():
            raise SupplyError("The output was enabled here and is still on; call output_off first")
        _supply.link.close()
    return {"connected": False}


def main() -> None:
    try:
        mcp.run()
    finally:
        try:
            _supply.shutdown(KEEP_OUTPUT_ON)
        except Exception as e:  # noqa: BLE001
            print(f"The output could not be switched off at exit: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
