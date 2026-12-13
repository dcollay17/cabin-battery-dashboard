#!/bin/bash
# Sets up the battery dashboard on a Raspberry Pi and starts it at every boot.
# Run it from this folder, as your normal user:  bash install-pi.sh
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DIR="$PWD"
ME="$(id -un)"
if [ "$ME" = root ]; then echo "Run this without sudo: bash install-pi.sh"; exit 1; fi

sudo apt-get update
sudo apt-get install -y python3 python3-venv bluez rfkill
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
  echo "Python 3.11 or newer is needed. Use Raspberry Pi OS Bookworm or newer."; exit 1; }

# A .venv copied from Windows does not work here.
[ -x .venv/bin/python ] || { rm -rf .venv; python3 -m venv .venv; }
.venv/bin/pip install -r requirements.txt
[ -f config.json ] || cp config.example.json config.json

# Let other devices on the home network open the dashboard.
.venv/bin/python - <<'PY'
import json, pathlib
path = pathlib.Path("config.json")
config = json.loads(path.read_text(encoding="utf-8-sig"))
config["listen"] = "0.0.0.0"
path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
chmod 600 config.json

sudo rfkill unblock bluetooth || true
sudo usermod -aG bluetooth "$ME"
sudo tee /etc/systemd/system/battery-dashboard.service >/dev/null <<UNIT
[Unit]
Description=Battery dashboard
Wants=network-online.target
After=network-online.target bluetooth.service

[Service]
User=$ME
SupplementaryGroups=bluetooth
WorkingDirectory=$DIR
ExecStart="$DIR/.venv/bin/python" -u "$DIR/dashboard.py"
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable battery-dashboard
sudo systemctl restart battery-dashboard

echo
echo "Done. Open http://$(hostname).local:8000 from any device on your Wi-Fi."
echo "See its messages with: journalctl -u battery-dashboard -f"
