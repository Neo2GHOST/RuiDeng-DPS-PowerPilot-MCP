# RuiDeng DPS PowerPilot MCP — AI control of RuiDeng / RDTech DPS programmable power supplies

<p align="center">
  <img src="docs/images/ruideng-dps5020.jpg" alt="RuiDeng DPS5020 programmable power supply module" width="420">
</p>

<p align="center"><sub>RuiDeng DPS5020 programmable step-down power supply (0–50 V, 0–20 A): display/control unit and power board. Product image.</sub></p>

**DPS PowerPilot** is a [Model Context Protocol (MCP)](https://modelcontextprotocol.io) server that lets an AI
assistant operate a **RuiDeng (RDTech) DPS5020** programmable step-down DC power supply (0–50 V, 0–20 A) over its
Bluetooth module (Modbus RTU), so it can power and characterise a circuit as part of an automated test.

What it offers:

- **Status and measurement**: set and actual voltage/current/power, input voltage, CV/CC mode, protection state.
- **Output control**: set voltage and current limit, switch the output on/off, with an optional `duration_s` after
  which the output switches itself off.
- **Protections**: over-voltage, over-current and over-power limits; power-up behaviour; front-panel key lock and backlight.
- **Presets** (memory groups M1–M9): read, save (with the user's consent) and recall.
- **Sequences**: timed voltage/current steps (`run_sequence`) for ramps and stress tests.
- **Safety by design**: hard server limits, refusal instead of silent clamping, output switched off when the server
  ends normally, and clear instructions to ask the user what is connected before energising anything.

Verification results and device quirks: [docs/NOTES.md](docs/NOTES.md).

## Compatible instruments

| Instrument | Status |
|---|---|
| **RuiDeng DPS5020** (0–50 V, 0–20 A, firmware 1.6, Bluetooth module) | ✅ **Verified** |
| RuiDeng DPS3003, DPS3005, DPS3012, DPS5005, DPS5015, DPS8005 (buck modules) | ⚠️ Untested / needs work — same Modbus register map; the server currently accepts only model 5020, so the model check and the V/A/W limits in `supply.py` must be adapted |
| RuiDeng DPH3205, DPH5005 (buck-boost modules) | ⚠️ Untested / needs work — same protocol family, different limits |
| Any of the above with the RuiDeng USB communication board instead of Bluetooth | ⚠️ Untested — set `DPS_PORT` to the USB COM port |

Untested instruments are listed because they share the same protocol or SCPI command set. Reports and pull requests from owners of these instruments are welcome.

---

## Technical documentation (DPS5020 MCP server)

MCP server that lets an AI assistant control a **RuiDeng DPS5020** programmable DC power supply over Bluetooth.

| Item | Value |
|---|---|
| Instrument | DPS5020, firmware 1.6, 0-50 V, 0-20 A, step-down (other models are refused) |
| Connection | Modbus RTU, 9600 Bd, address 1, Bluetooth COM port found by the name `RuiDengDPS` |
| Resolution | 0.01 V, 0.01 A; about 2 readings per second |

## Installation

Pair the supply in Windows first (it needs an outgoing COM port).

```sh
cd "C:\path\to\RuiDeng-DPS-PowerPilot-MCP"
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
claude mcp add --scope user dps5020 -e DPS_PORT=auto -- "C:\path\to\RuiDeng-DPS-PowerPilot-MCP\.venv\Scripts\python.exe" -m dps5020_mcp
```

Other MCP clients: see [config/mcp.example.json](config/mcp.example.json). Restart the client after code changes.

| Variable | Default | Meaning |
|---|---|---|
| `DPS_PORT` | `auto` | `COM8`, or `auto` = the only paired `RuiDengDPS` |
| `DPS_MAX_VOLTAGE_V`, `DPS_MAX_CURRENT_A`, `DPS_MAX_POWER_W` | `50`, `20`, `999.9` | Higher set points are refused |
| `DPS_KEEP_OUTPUT_ON` | `0` | `1` = leave the output on when the server ends |
| `DPS_IDLE_CLOSE_S` | `120` | The port is closed after this time without use (not while output enabled here is on) |
| `DPS_BAUD`, `DPS_ADDRESS` | `9600`, `1` | Must match the settings in the supply |

## Safety

- `output_on` and `run_sequence` **energise the connected equipment**; `set_voltage_current` acts at once while the output
  is on. Set the current limit and the protections to suit the load.
- A voltage above input - 1 V is refused; the output reaches about input / 1.11 without load.
- `duration_s` switches the output off automatically. Output enabled by the server also goes off when the server ends
  normally, but **not** if the process is killed, the PC fails or the Bluetooth link is lost.
- The ON command is never repeated, so a tripped output is not switched on again.
- `at_power_up.output_on` = true in `get_status`: the output comes on by itself when the input power returns.

## Tools

| Tool | Purpose |
|---|---|
| `list_ports`, `get_status`, `measure` | Port, state, readings; statistics, Ah, Wh and CSV over time |
| `set_voltage_current`, `set_protection` | Set points; OVP, OCP, OPP |
| `output_on`, `output_off` | Output, optional `duration_s`; off is verified |
| `run_sequence` | List of [V, A, s] steps, measured, then off (I-V curves) |
| `get_presets`, `save_preset`, `recall_preset` | Data groups M0 to M9 |
| `set_power_up`, `set_options` | Behaviour after power-up; key lock, backlight |
| `disconnect` | Release the COM port for other programs |

## Examples

- "Set 5 V with a 200 mA limit, OVP 5.5 V, switch on for 60 s and log the current."
- "Record an I-V curve from 0 to 3 V in 0.1 V steps with 20 mA limit."

Verification results and device quirks: [docs/NOTES.md](docs/NOTES.md).

## License

[MIT](LICENSE) © 2026 Neo2GHOST. Third-party trademarks and product names belong to their owners; this project is not
affiliated with or endorsed by any instrument manufacturer.
