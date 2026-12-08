# Technical notes

## Verified (2026-11-23, firmware 1.6, Bluetooth, nothing connected to the output)

Through the MCP stdio interface, input 37.5 V, about 190 checks:

- Output on at 0 to 36 V; readings within 0.03 V of the set point up to 33 V (the supply's own meter). Current limits 0 to
  20 A (no current flowing).
- Voltage steps while on, `run_sequence` up and down, CSV, stopping with `output_off`, off at normal server exit.
- OVP trips at 1 to 30 V. The margin can be as small as 0.01 V; OVP equal to the set point does not trip.
- `duration_s`: replacing, cancelling, and firing during a long `measure`.
- Set points, protections, presets, key lock, backlight and power-up settings written, read back and restored.
- Values out of range, off the 0.01 grid, NaN, text and missing values are refused without changing anything.
- A killed server process leaves the output **on**; a new connection works at once.

**Not verified:** anything with a load (current reading, CC mode, OCP, OPP, Ah/Wh), accuracy against a reference meter, the
actual behaviour at power-up, behaviour after a lost Bluetooth link.

## Device behaviour

- Scaling: voltage, current, OVP and OCP 1/100, OPP 1/10. The manufacturer's table gives 3 decimals for currents in the data
  groups, which is wrong here: M1 holds 2010 = 20.10 A. OPP 9999 is taken as 999.9 W (2 decimals would mean 100 W).
- The power register (0x0004) is not used, as its scaling is unclear above 655 W; power = voltage x current.
- M0 (0x0050) holds the power-up set point and the active protections. Writing U-SET/I-SET (0x0000, 0x0001) does **not**
  change M0; writing the M0 set point **does** change the active one.
- A voltage above input - 1 V (0x0000 and 0x0050) is **ignored without an error while the current limit of the same frame is
  taken over**. Recalling a preset is not limited this way (45 V was accepted). The server checks it beforehand in all cases.
- Without load the output reaches 33.95 V from 37.53 V (input / 1.105).
- With a 0 A limit the output stays on in CC at about 0.8 V (set point 5 V, no load).
- Below about 0.1 V the supply reports CC instead of CV without load.
- Without load the output falls slowly: 1 s after the command 12 -> 3 V is settled, right after it 10 V is read.
- `output_off` took 1.4 s while another call was reading without pause, otherwise 0.9 s (including the check).
- Recalling Mn copies it over M0, including the "output on at power-up" flag.
- The factory presets hold 20.10 A, above the 20 A limit of the server, so `recall_preset` refuses them until they are
  changed with `save_preset`.
- Protection state stays OVP after the trip and is cleared by the next output on.
- Opening the Bluetooth port took between 0.5 s and 13 s; a reply takes about 0.45 s.
- In the first moment after switching on, the voltage reading is still rising (0.96 V at 1.0 V).

Source: "DPS5020 Digital power communication protocol V1.2",
https://redmine.laas.fr/attachments/download/4753/DPS5020communication%20protocol%20-english%20translation%20V1.2.pdf
