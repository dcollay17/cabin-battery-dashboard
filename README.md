# Cabin Battery Dashboard

A small, self-contained dashboard for an off-grid battery system. It shows the
battery percentage from a **JK BMS** (over Bluetooth) next to the figures from a
**VEVOR LVM3000 inverter** (read over the local Wi-Fi), with live power flow,
history charts, daily solar/generator/house energy, and a local weather &
sun-forecast panel.

No account or internet service is needed. The inverter is only ever **read**. BMS
settings can be changed from a separate settings page, protected by a PIN.

Only dependency is [`bleak`](https://github.com/hbldh/bleak) (for Bluetooth);
everything else is the Python standard library. Works on Python 3.11+.

## Set up your own copy

Copy the example config and fill in your own details:

```
cp config.example.json config.json
```

`config.json` holds your inverter login and is **gitignored** — it never gets
committed. Edit it in a text editor:

| Field | Meaning |
|---|---|
| `listen` | `127.0.0.1` = this computer only; `0.0.0.0` = anyone on your Wi-Fi |
| `location` | `lat` / `lon` / `place` for the local weather & sun panel; leave `lat`/`lon` null to hide it. Your coordinates stay in this file and are never committed. |
| `bms.address` | leave empty to find a device whose name starts with `JK` |
| `bms.protocol` | `auto`, `JK02_32S`, or `JK02_24S` |
| `bms.poll_seconds` | how often a BMS reading is taken (5 or more) |
| `inverter.source` | `wifi` (local) or `cloud` (SmartESS account) |
| `inverter.host` | Wi-Fi module's address; empty = search the network |
| `inverter.username` / `password` / `serial` | only used when `source` is `cloud` |

> The cloud password is stored in plain text, so keep `config.json` private.

## Windows

1. `install.bat` — creates the virtual environment and `config.json`
2. `scan.bat` — lists nearby Bluetooth devices (close the JK phone app first)
3. `test-inverter.bat` — reads the inverter once
4. `start.bat` — opens <http://localhost:8000>; close the window to stop

## Raspberry Pi (Raspberry Pi OS Bookworm or newer)

```
bash install-pi.sh
```

It installs everything, starts the dashboard at every boot, and opens it to your
Wi-Fi. Then visit `http://PI-NAME.local:8000` from any device on the network.

## BMS settings

Open <http://localhost:8000/settings>. It is **view only** until you set a PIN:

- Windows: run `set-pin.bat`
- Raspberry Pi: `.venv/bin/python dashboard.py --set-pin`

Every change is range-checked, sent once, read back to confirm, and logged to
`settings-changes.csv`. Wrong limits can damage the battery; turning discharging
off cuts the power. The page is not encrypted, so use it only on a trusted network.

## Notes

- One averaged row of readings per minute is saved in `history.db`.
- "Generator" is whatever feeds the inverter's AC input; the inverter can't tell a
  generator from grid power.
- The dashboard keeps one Bluetooth connection open (the BMS beeps on each new
  connection). Use **Free Bluetooth for the phone app** before opening the JK app.
