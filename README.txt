BATTERY DASHBOARD
Shows the battery % from the JK BMS (Bluetooth) next to the % from the
VEVOR LVM3000 inverter (local Wi-Fi). No account needed. The inverter is only
read. BMS settings can be changed on the settings page, with a PIN.

WINDOWS
1. install.bat          creates .venv, installs bleak, creates config.json
2. scan.bat             lists Bluetooth devices (close the JK phone app first)
3. test-inverter.bat    reads the inverter once
4. start.bat            opens http://localhost:8000; close its window to stop

RASPBERRY PI (Raspberry Pi OS Bookworm or newer, Bluetooth, same Wi-Fi)
1. Stop the dashboard on the PC. Only one can read the inverter at a time.
2. Copy this folder to the Pi, without the .venv folder.
3. In that folder run:  bash install-pi.sh
4. Open http://PI-NAME.local:8000 from any device on the same Wi-Fi.
It starts by itself at every boot. Anyone on your Wi-Fi can view the page.

BMS SETTINGS
Open http://localhost:8000/settings. It is view only until you run set-pin.bat
and choose a PIN (Raspberry Pi: .venv/bin/python dashboard.py --set-pin).
Each change is checked, sent once, read back, and logged in settings-changes.csv.
Wrong limits can damage the battery. Turning discharging off cuts the power.
The page is not encrypted, so use it only on a network you trust.

BEEPING AND THE PHONE APP
The dashboard keeps one Bluetooth connection open, because the BMS beeps when a
device connects. To use the JK phone app, press "Free Bluetooth for the phone
app" on the dashboard. It reconnects after 10 minutes.

GENERATOR
"Generator" is whatever feeds the inverter's AC input. The inverter cannot tell a
generator from grid power. A generator that runs a separate battery charger only
shows up as the battery charging.

HISTORY
One averaged row per minute is saved in history.db, so charts have gaps while
the dashboard is off. To keep the history on the Pi, stop the dashboard first,
then copy history.db with the folder. Delete it to start over.
"Warn me below" on the page is remembered separately by each browser.

CONFIG.JSON
listen                  127.0.0.1 = this computer only, 0.0.0.0 = whole network
bms > address           leave empty to find a device whose name starts with JK
bms > protocol          auto, JK02_32S or JK02_24S
bms > poll_seconds      how often a BMS reading is shown and saved (at least 5)
inverter > source       wifi (local) or cloud (SmartESS account)
inverter > host         Wi-Fi module's address; empty = search the network
inverter > module_pn    Wi-Fi module's serial number; empty = accept any
inverter > poll_seconds time between readings (at least 5 for wifi, 60 for cloud)
username, password and serial are only used when source is cloud. The password
is stored as plain text, so do not share config.json.

PROBLEMS
BMS not found           close the JK phone app and any other dashboard; move the computer closer
Module does not answer  check that the inverter is on and on the same Wi-Fi
Could not connect back  allow Python through this computer's firewall
SmartESS app is stuck   the dashboard is using the module; stop it, then wait
