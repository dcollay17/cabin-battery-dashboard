"""Battery dashboard: JK BMS (Bluetooth LE) next to a VEVOR inverter.

The inverter is read over the local Wi-Fi (inverter_wifi.py) or, if config.json says
"source": "cloud", from the SmartESS / DESS Monitor cloud.

    python dashboard.py                  start the dashboard on http://localhost:8000
    python dashboard.py --scan           list nearby Bluetooth LE devices
    python dashboard.py --test-bms       read the BMS once and print the values
    python dashboard.py --set-password   type the SmartESS password, hidden
    python dashboard.py --test-inverter  read the inverter once and print every field
    python dashboard.py --set-pin        choose the PIN that allows BMS setting changes

THE INVERTER IS READ-ONLY: inverter_wifi.py can only build "read registers" requests and
the cloud only gets the queries in CLOUD_READ_ACTIONS.
THE BMS gets the two "send me your data" requests in BMS_READ_COMMANDS and, only when someone
enters the PIN on the settings page, one checked change from the list in bms_settings.py.

Protocol references:
  BMS    https://github.com/syssi/esphome-jk-bms
  Cloud  https://github.com/Antoxa1081/home-assistant-dess-monitor
         https://github.com/andreas-glaser/ha-dessmonitor
"""

import argparse
import asyncio
import concurrent.futures
import csv
import hashlib
import ipaddress
import json
import queue
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import bms_settings
from bms_settings import SettingError
from history import History, bms_values, inverter_values
from inverter_wifi import WifiError, WifiInverter

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
HISTORY_PATH = HERE / "history.db"
CHANGES_PATH = HERE / "settings-changes.csv"
PLACEHOLDERS = {"", "YOUR_SMARTESS_USERNAME", "YOUR_SMARTESS_PASSWORD"}


class DashboardError(Exception):
    """A problem worth showing to the user as it is."""


class LoginError(DashboardError):
    """The cloud refused the login, so do not retry quickly."""


def load_config():
    if not CONFIG_PATH.exists():
        raise DashboardError("config.json is missing. Run install.bat first.")
    try:
        # utf-8-sig: Notepad may put a byte order mark at the start of the file.
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        # Never echo the file's text here: it holds the password.
        raise DashboardError(
            f"config.json is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg}). "
            'A \\ or " inside the password must be written as \\\\ or \\".'
        ) from None


# --------------------------------------------------------------------------- BMS

BMS_SERVICE = "0000ffe0-0000-1000-8000-00805f9b34fb"
BMS_CHAR = "0000ffe1-0000-1000-8000-00805f9b34fb"
FRAME_START = b"\x55\xaa\xeb\x90"
FRAME_SIZE = 300
FRAME_CELL_INFO = 0x02
FRAME_DEVICE_INFO = 0x03
BMS_READ_COMMANDS = {"cell_info": 0x96, "device_info": 0x97}
PROTOCOLS = ("JK02_32S", "JK02_24S")

# Bits of the JK02_32S alarm field. Bit 4 only says the battery is full, and bit 3 is noise.
BMS_ALARMS = {
    0: "Balance wire resistance", 1: "BMS too hot", 2: "Cell count differs from the settings",
    5: "Battery voltage too high", 6: "Charging current too high", 7: "Short circuit while charging",
    8: "Too hot to charge", 9: "Too cold to charge", 10: "BMS internal communication error",
    11: "Cell voltage too low", 12: "Battery voltage too low", 13: "Discharging current too high",
    14: "Short circuit while discharging", 15: "Too hot to discharge", 16: "Charging switch fault",
    17: "Discharging switch fault", 18: "GPS disconnected", 19: "BMS asks for its password to be changed",
    20: "Discharging could not be turned on", 21: "Battery too hot", 22: "Temperature sensor problem",
    23: "Parallel module problem", 24: "Short-circuit protection could not be released",
    25: "Discharging current too high (level 2)", 26: "Discharging current too high (level 3)",
    27: "Too cold to discharge", 28: "Locked by GPS",
}


def bms_request(name):
    """Build a read request. The value and its length are always zero."""
    frame = bytearray(20)
    frame[0:4] = b"\xaa\x55\x90\xeb"
    frame[4] = BMS_READ_COMMANDS[name]
    frame[19] = sum(frame[:19]) & 0xFF
    return bytes(frame)


class FrameAssembler:
    """Joins Bluetooth notifications into checksummed 300-byte frames."""

    def __init__(self):
        self.buffer = bytearray()
        self.bad_checksums = 0

    def feed(self, chunk):
        chunk = bytes(chunk)
        start = chunk.find(FRAME_START)
        if start < 0:
            if self.buffer:
                self.buffer += chunk
            return self._take()
        frame = None
        if self.buffer:
            self.buffer += chunk[:start]
            frame = self._take()
        self.buffer = bytearray(chunk[start:])
        return frame or self._take()

    def _take(self):
        if len(self.buffer) < FRAME_SIZE:
            return None
        frame = bytes(self.buffer[:FRAME_SIZE])
        self.buffer.clear()
        if sum(frame[:-1]) & 0xFF != frame[-1]:
            self.bad_checksums += 1
            return None
        return frame


def decode_cell_info(frame, protocol):
    """Decode a cell info frame using one of the two JK02 layouts."""
    shift = 16 if protocol == "JK02_32S" else 0
    base = shift * 2

    def u16(i):
        return int.from_bytes(frame[i:i + 2], "little")

    def s16(i):
        return int.from_bytes(frame[i:i + 2], "little", signed=True)

    def u32(i):
        return int.from_bytes(frame[i:i + 4], "little")

    def s32(i):
        return int.from_bytes(frame[i:i + 4], "little", signed=True)

    def temperature(i):
        return None if s16(i) == -2000 else round(s16(i) / 10, 1)  # -2000: no sensor

    cells = [u16(6 + 2 * i) / 1000 for i in range(24 + shift // 2)]
    cells = [volts for volts in cells if volts > 0]
    voltage = u32(118 + base) / 1000
    current = s32(126 + base) / 1000
    alarms, wires, ohms = [], [], []
    if shift:
        alarms = [text for bit, text in BMS_ALARMS.items() if u32(166) >> bit & 1]
        wires = [i + 1 for i in range(len(cells)) if u32(146) >> i & 1]
        ohms = [u16(80 + 2 * i) / 1000 for i in range(len(cells))]
    return {
        "alarms": alarms, "wire_warning_cells": wires, "wire_ohms": ohms,
        "protocol": protocol,
        "soc": frame[141 + base],
        "voltage": round(voltage, 3),
        "current": round(current, 3),  # positive: charging, negative: discharging
        "power": round(voltage * current, 1),
        "cells": cells,
        "cell_sum": round(sum(cells), 3),
        "cell_min": min(cells) if cells else None,
        "cell_max": max(cells) if cells else None,
        "remaining_ah": round(u32(142 + base) / 1000, 2),
        "capacity_ah": round(u32(146 + base) / 1000, 2),
        "cycles": u32(150 + base),
        "temp_1": temperature(130 + base),
        "temp_2": temperature(132 + base),
        "temp_mos": temperature((112 if shift else 134) + base),
    }


def reading_problem(reading):
    """Why a decoded reading cannot be right, or None when it is consistent."""
    if not reading["cells"]:
        return "no cell voltages"
    if reading["soc"] > 100:
        return f"SOC is {reading['soc']}%"
    allowed = max(1.0, reading["cell_sum"] * 0.03)
    if abs(reading["voltage"] - reading["cell_sum"]) > allowed:
        return f"pack voltage {reading['voltage']} V but the cells add up to {reading['cell_sum']} V"
    return None


def interpret_cell_info(frame, protocol="auto"):
    if protocol != "auto" and protocol not in PROTOCOLS:
        raise DashboardError(f"bms > protocol must be auto, {' or '.join(PROTOCOLS)}, not {protocol!r}")
    problems = []
    for name in PROTOCOLS if protocol == "auto" else (protocol,):
        reading = decode_cell_info(frame, name)
        problem = reading_problem(reading)
        if problem is None:
            return reading
        problems.append(f"{name}: {problem}")
    raise DashboardError("BMS data does not add up, so it is not shown. " + "; ".join(problems))


def decode_device_info(frame):
    # This frame also holds the BMS passcodes; only model and versions are read.
    def text(start, end):
        return frame[start:end].split(b"\0")[0].decode("ascii", "replace").strip()

    return {"model": text(6, 22), "hardware": text(22, 30), "software": text(30, 38)}


def is_jk_name(name):
    return (name or "").strip().upper().startswith("JK")


async def scan(seconds=15):
    from bleak import BleakScanner

    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    rows = []
    for device, adv in found.values():
        name = adv.local_name or device.name or ""
        services = [uuid.lower() for uuid in adv.service_uuids]
        rows.append({
            "device": device, "address": device.address, "name": name, "rssi": adv.rssi,
            "jk": is_jk_name(name), "ffe0": BMS_SERVICE in services,
        })
    return sorted(rows, key=lambda r: (not r["jk"], not r["ffe0"], -r["rssi"]))


async def find_bms(address):
    from bleak import BleakScanner

    if address:
        device = await BleakScanner.find_device_by_address(address, timeout=20)
        if device is None:
            raise DashboardError(
                f"BMS {address} was not seen over Bluetooth. Check that it is in range and that "
                "the JK phone app is closed (the BMS usually accepts one connection at a time)."
            )
        return device
    matches = [row for row in await scan() if row["jk"]]
    if not matches:
        raise DashboardError(
            "No Bluetooth device with a name starting with JK was seen. Close the JK phone app, "
            "run scan.bat, and put the address in config.json under bms > address."
        )
    if len(matches) > 1:
        listing = ", ".join(f"{row['name']} ({row['address']})" for row in matches)
        raise DashboardError(f"Several JK devices found: {listing}. Put one in config.json under bms > address.")
    return matches[0]["device"]


def bms_channel(client, device):
    """The characteristic that notifies, the one to write to, and how to write to it."""
    # Newer JK modules have two characteristics with the same UUID: one to
    # write to and one that notifies. So pick them by what they can do.
    chars = [c for s in client.services for c in s.characteristics if c.uuid.lower() == BMS_CHAR]
    notify = next((c for c in chars if "notify" in c.properties), None)
    write = next((c for c in chars if {"write", "write-without-response"} & set(c.properties)), None)
    if notify is None or write is None:
        raise DashboardError(f"{device.name or device.address} has no JK BMS data channel (FFE1).")
    return notify, write, "write-without-response" not in write.properties


class BmsLink:
    """One steady Bluetooth connection. The BMS beeps at every new one, so it is kept open."""

    def __init__(self, settings, on_reading=None):
        self.settings = settings
        self.on_reading = on_reading
        self.frames = {}
        self.info = {}
        self.values = None       # the BMS's settings, from its last settings frame
        self.values_at = None
        self.protocol = None
        self.jobs = queue.Queue()
        self.stop = False
        self.assembler = FrameAssembler()

    def _on_data(self, _characteristic, data):
        answer = bms_settings.find_answer(data)
        if answer is not None:
            self.answer = answer
            self.answered.set()
        frame = self.assembler.feed(data)
        if not frame:
            return
        kind = frame[4]
        if kind == FRAME_CELL_INFO:
            self.frames[kind] = frame
            self.last_cells = time.monotonic()
            self.got_cells.set()
        elif kind == FRAME_DEVICE_INFO:
            self.info = decode_device_info(frame)
        elif kind == bms_settings.FRAME_SETTINGS:
            self.values, self.values_at = bms_settings.decode_settings(frame), time.time()
            self.got_settings.set()

    async def _send(self, frame):
        await self.client.write_gatt_char(self.write, frame, response=self.with_response)

    def reading(self):
        reading = interpret_cell_info(self.frames[FRAME_CELL_INFO], self.settings.get("protocol") or "auto")
        self.protocol = reading["protocol"]
        return {**reading, "name": self.device.name, "address": self.device.address, **self.info}

    async def run(self, once=False, timeout=25):
        """Stay connected, handing over a reading every poll_seconds, until stop is set."""
        from bleak import BleakClient

        self.got_cells, self.got_settings, self.answered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.device = await find_bms((self.settings.get("address") or "").strip())
        async with BleakClient(self.device, timeout=30) as self.client:
            notify, self.write, self.with_response = bms_channel(self.client, self.device)
            await self.client.start_notify(notify, self._on_data)
            await self._send(bms_request("device_info"))
            await asyncio.sleep(1)
            await self._send(bms_request("cell_info"))
            try:
                await asyncio.wait_for(self.got_cells.wait(), timeout)
            except TimeoutError:
                raise DashboardError(
                    f"Connected to the BMS but no cell data came within {timeout} s "
                    f"(bad checksums: {self.assembler.bad_checksums})."
                ) from None
            if once:
                await self.client.stop_notify(notify)
                return self.reading()
            every, next_reading = poll_seconds(self.settings, 10, 5), 0
            while not self.stop:
                if not self.client.is_connected:
                    raise DashboardError("The Bluetooth connection to the BMS dropped.")
                silent = time.monotonic() - self.last_cells
                if silent > 40:
                    raise DashboardError("The BMS stopped sending data.")
                if silent > 15:
                    await self._send(bms_request("cell_info"))
                if time.monotonic() >= next_reading and silent < 15:
                    next_reading = time.monotonic() + every
                    self.on_reading(every, self.reading())
                await self._next_job()
                await asyncio.sleep(0.5)
            await self.client.stop_notify(notify)

    async def _next_job(self):
        try:
            future, args = self.jobs.get_nowait()
        except queue.Empty:
            return
        if not future.set_running_or_notify_cancel():
            return  # the page gave up waiting, so this change must not happen later
        try:
            future.set_result(await self._change(*args))
        except Exception as exc:
            future.set_exception(exc)

    async def _read_settings(self):
        for _ in range(3):
            self.got_settings.clear()
            await self._send(bms_request("cell_info"))
            try:
                await asyncio.wait_for(self.got_settings.wait(), 4)
                return dict(self.values)
            except TimeoutError:
                pass
        raise DashboardError("The BMS did not send its settings.")

    async def _change(self, key, old, new):
        """Read, check, send once, read back. Never repeats a change by itself."""
        if not self.supported():
            raise SettingError("Changes are only supported on JK_PB models with the JK02_32S protocol.")
        before = await self._read_settings()
        if key in before and before[key] != old:
            raise SettingError(f"It is now {bms_settings.show(key, before[key])}, not what the page showed. Check it and try again.")
        raw = bms_settings.check_change(before, key, new)
        await asyncio.sleep(0.3)  # let the answer to the read request pass first
        self.answer = None
        self.answered.clear()
        try:
            await self._send(bms_settings.write_frame(key, raw))
            try:
                await asyncio.wait_for(self.answered.wait(), 3)
            except TimeoutError:
                pass  # the read-back below decides
            rejected = self.answer == 0  # the read-back gets an answer of its own
            await asyncio.sleep(0.5)
            after = await self._read_settings()
        except Exception as exc:
            raise DashboardError(
                f"The change was sent, but the result could not be read back ({describe(exc)}). "
                "It may or may not have been applied. Check the value before trying again."
            ) from exc
        if after[key] != new:
            why = "The BMS rejected the change" if rejected else "The BMS did not take the change"
            raise DashboardError(f"{why}. It is still {bms_settings.show(key, after[key])}.")
        others = [k for k in after if k != key and after[k] != before[k]]
        return {"value": after[key], "also_changed": [
            f"{bms_settings.SETTINGS[k]['label']}: {bms_settings.show(k, before[k])} to {bms_settings.show(k, after[k])}"
            for k in others]}

    def supported(self):
        return self.protocol == "JK02_32S" and self.info.get("model", "").upper().startswith("JK_PB")


async def read_bms(settings):
    """Connect, read one set of values and disconnect."""
    return await BmsLink(settings).run(once=True)


# ---------------------------------------------------------------------- inverter

# Titles (or ids) of the field holding the battery percentage, best first.
# Upper/lower case, spaces and punctuation do not matter.
SOC_TITLES = [
    "Battery SOC",
    "BMS SOC",
    "SOC",
    "State of Charge",
    "Battery State of Charge",
    "Battery Percentage",
    "Battery Level",
    "bt_battery_capacity",
    "Battery Capacity",
]

# Both hosts are the ones the official www.dessmonitor.com web app uses.
LOGIN_URL = "https://api.valueclouds.com/ppr/web/dis/account/pub/authSource"
CLOUD_URL = "https://web.dessmonitor.com/public/"
COMPANY_KEY = "bnrl_frRFjEz8Mkn"  # public app id of the DESS Monitor web app, not a secret
CLOUD_READ_ACTIONS = {
    "authSource", "webQueryDeviceEs", "querySPDeviceLastData",
    "queryDeviceLastData", "webQueryDeviceEnergyFlowEs", "queryDeviceParsEs",
}
CLOUD_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.dessmonitor.com/"}
TOKEN_SECONDS = 12 * 3600


def sha1(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def normalize(title):
    return re.sub(r"[^a-z0-9]", "", str(title).lower())


def http_json(request, what):
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise DashboardError(f"{what}: server returned HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise DashboardError(f"{what}: cannot reach the server ({exc.reason})") from None
    except TimeoutError:
        raise DashboardError(f"{what}: the server did not answer in time") from None
    except ValueError:
        raise DashboardError(f"{what}: the server's answer was not JSON") from None
    if not isinstance(body, dict):
        raise DashboardError(f"{what}: unexpected answer from the server")
    return body


def collect_fields(data, group=""):
    """Flatten any of the cloud's answers into title/id/value/unit rows."""
    rows = []
    if isinstance(data, dict):
        title = data.get("title") or data.get("par") or data.get("name") or data.get("id")
        if title and "val" in data:
            rows.append({
                "group": group, "title": str(title), "id": str(data.get("id") or ""),
                "value": data["val"], "unit": str(data.get("unit") or ""),
            })
        else:
            for key, value in data.items():
                if isinstance(value, (dict, list)):
                    rows += collect_fields(value, key)
    elif isinstance(data, list):
        for item in data:
            rows += collect_fields(item, group)
    return rows


def find_soc(fields):
    """Return (percentage, field) or (None, None). Amp-hour fields never count."""
    for wanted in map(normalize, SOC_TITLES):
        for field in fields:
            if wanted not in (normalize(field["title"]), normalize(field["id"])):
                continue
            if field["unit"].strip() not in ("", "%"):
                continue
            try:
                value = float(str(field["value"]).strip().rstrip("%"))
            except ValueError:
                continue
            if 0 <= value <= 100:
                return value, field
    return None, None


class Cloud:
    def __init__(self, username, password):
        self.username = username
        self.password_hash = sha1(password)
        self.token = self.secret = None
        self.login_time = 0

    def login(self):
        """Use the web app's current login, then the older one if that is refused."""
        salt = str(int(time.time() * 1000))
        body = json.dumps({
            "sign": sha1(f"{salt}{self.password_hash}authSource"), "salt": salt,
            "usr": self.username, "source": 1, "company-key": COMPANY_KEY,
        }).encode()
        headers = {**CLOUD_HEADERS, "Content-Type": "application/json", "project": "DESS", "i18n": "en_US"}
        try:
            answer = http_json(urllib.request.Request(LOGIN_URL, body, headers), "SmartESS login")
            data = answer.get("data")
            if answer.get("code") != 0 or not isinstance(data, dict) or not data.get("token"):
                reason = answer.get("message") or answer.get("errorMessage") or "refused"
                raise DashboardError(f"{reason} (code {answer.get('code')})")
        except DashboardError as first:
            try:
                data = self._send("authSource", {
                    "usr": self.username, "source": "1", "company-key": COMPANY_KEY,
                }, self.password_hash)
            except DashboardError as second:
                raise LoginError(f"SmartESS login failed. New login: {first}. Older login: {second}") from None
        self.token, self.secret = data["token"], data["secret"]
        self.login_time = time.time()

    def _send(self, action, params, key, token=None):
        if action not in CLOUD_READ_ACTIONS:
            raise DashboardError(f"Blocked: {action} is not on the read-only list")
        query = urllib.parse.urlencode({"action": action, **params}, safe="@")
        salt = int(time.time())
        sign = sha1(f"{salt}{key}&{query}")
        token_part = f"&token={token}" if token else ""
        url = f"{CLOUD_URL}?sign={sign}&salt={salt}{token_part}&{query}"
        answer = http_json(urllib.request.Request(url, headers=CLOUD_HEADERS), action)
        if answer.get("err") != 0:
            error = DashboardError(f"{action}: {answer.get('desc') or 'error'} (err {answer.get('err')})")
            error.code = answer.get("err")
            raise error
        return answer.get("dat")

    def query(self, action, **params):
        fresh_login = not self.token or time.time() - self.login_time > TOKEN_SECONDS
        if fresh_login:
            self.login()
        params = {"i18n": "en_US", "source": "1", **params}
        try:
            return self._send(action, params, self.secret + self.token, self.token)
        except DashboardError as exc:
            # 10: token rejected, 4: bad signature. Log in again once.
            if fresh_login or getattr(exc, "code", None) not in (4, 10):
                raise
            self.login()
            return self._send(action, params, self.secret + self.token, self.token)

    def devices(self):
        data = self.query("webQueryDeviceEs", page="0", pagesize="50")
        return (data or {}).get("device") or []


def credentials(config):
    settings = config.get("inverter") or {}
    username = str(settings.get("username") or "").strip()
    password = str(settings.get("password") or "")
    if username in PLACEHOLDERS or password in PLACEHOLDERS:
        raise DashboardError("Type your SmartESS username and password into config.json (under inverter).")
    return username, password


def uses_wifi(config):
    source = str((config.get("inverter") or {}).get("source") or "cloud").strip().lower()
    if source not in ("wifi", "cloud"):
        raise DashboardError(f"inverter > source must be wifi or cloud, not {source!r}")
    return source == "wifi"


def wifi_settings(config):
    settings = config.get("inverter") or {}
    return tuple(str(settings.get(key) or "").strip() for key in ("host", "module_pn"))


def choose_device(devices, serial):
    if not devices:
        raise DashboardError("Logged in, but this SmartESS account has no devices.")
    if not serial:
        return devices[0]
    for device in devices:
        if str(device.get("sn")) == serial:
            return device
    raise DashboardError(f"No device with serial number {serial} in this SmartESS account.")


def read_inverter(cloud, serial="", everything=False):
    """Read the inverter. Stops at the first answer with a battery %, unless everything is set."""
    devices = cloud.devices()
    device = choose_device(devices, serial)
    identity = {key: str(device[key]) for key in ("pn", "sn", "devcode", "devaddr")}
    result = {
        "name": device.get("devalias") or "Inverter", "devcode": device.get("devcode"),
        "online": device["status"] == 0 if "status" in device else None,
        "device_count": len(devices), "soc": None, "soc_field": None,
        "reported_at": None, "fields": [], "sources": {}, "errors": [],
    }
    for action in ("querySPDeviceLastData", "queryDeviceLastData",
                   "webQueryDeviceEnergyFlowEs", "queryDeviceParsEs"):
        try:
            data = cloud.query(action, **identity)
        except LoginError:
            raise
        except DashboardError as exc:
            result["errors"].append(str(exc))
            continue
        fields = collect_fields(data)
        result["sources"][action] = fields
        result["fields"] = result["fields"] or fields
        if isinstance(data, dict) and data.get("gts") and not result["reported_at"]:
            result["reported_at"] = str(data["gts"])
        if result["soc"] is None:
            soc, field = find_soc(fields)
            if field:
                result["soc"], result["soc_field"] = soc, field["title"]
        if result["soc"] is not None and not everything:
            break
    if not result["sources"]:
        raise DashboardError("; ".join(result["errors"]))
    return result


# --------------------------------------------------------------------- dashboard

state_lock = threading.Lock()
state = {
    name: {"data": None, "error": None, "last_success": None, "last_attempt": None, "poll_seconds": None}
    for name in ("bms", "inverter")
}
history = None  # opened by run_dashboard


def describe(exc):
    if isinstance(exc, (DashboardError, WifiError, SettingError)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def record(name, poll_seconds, data=None, error=None):
    now = time.time()
    with state_lock:
        entry = state[name]
        entry.update(error=error, last_attempt=now, poll_seconds=poll_seconds)
        if error is None:
            entry.update(data=data, last_success=now)
    if error is None and history:
        try:
            history.add(bms_values(data) if name == "bms" else inverter_values(data), now)
        except Exception as exc:  # a full disk must not stop the live readings
            print(f"[{time.strftime('%H:%M:%S')}] history: {describe(exc)}", flush=True)
    if error:
        print(f"[{time.strftime('%H:%M:%S')}] {name}: {error}", flush=True)


def poll_seconds(settings, default, minimum):
    try:
        return max(minimum, int(settings.get("poll_seconds", default)))
    except (TypeError, ValueError):
        return default


bms_link = None      # the open connection, if any
bms_free_until = 0   # Bluetooth is left to the phone app until then
PHONE_SECONDS = 600


def bms_loop():
    """Keep one connection open. Wait longer after each failure: every attempt may beep."""
    global bms_link
    failures = 0
    while True:
        if time.time() < bms_free_until:
            time.sleep(1)
            continue
        started = time.monotonic()
        try:
            settings = load_config().get("bms") or {}
            link = BmsLink(settings, lambda every, data: record("bms", every, data=data))
            bms_link = link
            if time.time() >= bms_free_until:
                asyncio.run(link.run())
            failures = 0
            continue
        except Exception as exc:
            failures = 1 if time.monotonic() - started > 600 else failures + 1
            record("bms", 10, error=describe(exc))
        finally:
            bms_link = None
        wake = time.time() + min(300, 15 * 2 ** (failures - 1))
        while time.time() < wake and time.time() >= bms_free_until:
            time.sleep(1)


def free_bluetooth(free):
    """Disconnect so the phone app can connect, or take the connection back."""
    global bms_free_until
    bms_free_until = time.time() + PHONE_SECONDS if free else 0
    if free and bms_link:
        bms_link.stop = True


pin_lock = threading.Lock()
pin_failures = 0
pin_locked_until = 0


def check_pin(pin):
    global pin_failures, pin_locked_until
    saved = load_config().get("settings_pin")
    if not saved:
        raise SettingError("Choose a PIN first: run set-pin.bat (on a Raspberry Pi: .venv/bin/python dashboard.py --set-pin).")
    with pin_lock:
        wait = pin_locked_until - time.time()
        if wait > 0:
            raise SettingError(f"Too many wrong PINs. Try again in {int(wait / 60) + 1} min.")
        if isinstance(pin, str) and bms_settings.pin_matches(pin, saved):
            pin_failures = 0
            return
        pin_failures += 1
        if pin_failures >= 5:
            pin_failures, pin_locked_until = 0, time.time() + 300
        raise SettingError("Wrong PIN. Nothing was changed.")


def log_change(key, old, new, result):
    fresh = not CHANGES_PATH.exists()
    with CHANGES_PATH.open("a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if fresh:
            writer.writerow(["time", "setting", "old", "new", "result"])
        writer.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), key, old, new, result])


def past_changes(count=10):
    if not CHANGES_PATH.exists():
        return []
    with CHANGES_PATH.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))[-count:][::-1]


change_lock = threading.Lock()


def change_setting(request):
    """Handle one change from the settings page."""
    key, old, new = request.get("key"), request.get("old"), request.get("new")
    check_pin(request.get("pin"))
    if key not in bms_settings.SETTINGS:
        raise SettingError("That setting cannot be changed here.")
    if key == "discharging" and new == 0 and request.get("confirm") != "TURN OFF":
        raise SettingError("Type TURN OFF to cut the power from the battery.")
    if not change_lock.acquire(blocking=False):
        raise SettingError("Another change is still running.")
    try:
        link = bms_link
        if link is None or link.values is None:
            raise SettingError("The BMS is not connected right now.")
        future = concurrent.futures.Future()
        link.jobs.put((future, (key, old, new)))
        try:
            result = future.result(45)
        except concurrent.futures.TimeoutError:
            if future.cancel():
                raise SettingError("The BMS was busy, so nothing was sent.") from None
            raise DashboardError("No result yet. The change may or may not have been applied. Check the value.") from None
        except Exception as exc:
            log_change(key, old, new, describe(exc))
            raise
        log_change(key, old, new, "done")
        return result
    finally:
        change_lock.release()


def settings_status():
    link = bms_link
    values = link.values if link else None
    return {
        "now": time.time(), "values": values, "read_at": link.values_at if link else None,
        "supported": bool(link and link.supported()), "pin_set": bool(load_config().get("settings_pin")),
        "free_until": bms_free_until, "settings": [
            {k: v for k, v in s.items() if k not in ("register", "offset", "factor")}
            for s in bms_settings.SETTINGS.values()],
        "changes": past_changes(),
    }


def inverter_loop():
    """Run the loop that config.json asks for, switching when it is edited."""
    while True:
        try:
            wifi = uses_wifi(load_config())
        except Exception as exc:
            record("inverter", 15, error=describe(exc))
            time.sleep(15)
            continue
        wifi_loop() if wifi else cloud_loop()


def wifi_loop():
    inverter = current = None
    try:
        while True:
            wait = 15
            try:
                config = load_config()
                if not uses_wifi(config):
                    return
                wait = poll_seconds(config["inverter"], 15, 5)
                if wifi_settings(config) != current:
                    if inverter:
                        inverter.close()
                    current = wifi_settings(config)
                    inverter = WifiInverter(*current)
                record("inverter", wait, data=inverter.read())
            except Exception as exc:
                record("inverter", wait, error=describe(exc))
            time.sleep(wait)
    finally:
        if inverter:
            inverter.close()


def cloud_loop():
    cloud = login = None
    refused = None
    while True:
        wait = 300
        try:
            config = load_config()
            if uses_wifi(config):
                return
            settings = config.get("inverter") or {}
            wait = poll_seconds(settings, 300, 60)
            current = credentials(config)
            if current == refused:
                # Repeating a refused login could lock the account.
                raise DashboardError("SmartESS refused this login. Correct config.json, or restart to try again.")
            refused = None
            if current != login:
                cloud, login = Cloud(*current), current
            reading = read_inverter(cloud, str(settings.get("serial") or "").strip())
            reading.pop("sources")
            error = None
            if reading["soc"] is None:
                error = "No battery % field found. Run test-inverter.bat and add its title to SOC_TITLES."
            record("inverter", wait, data=reading, error=error)
        except LoginError as exc:
            # Only a refusal by the server counts, not a network failure.
            if "(code" in str(exc) and "(err" in str(exc):
                refused = login
            record("inverter", wait, error=describe(exc))
        except Exception as exc:
            record("inverter", wait, error=describe(exc))
        time.sleep(wait if login and not refused else 15)


def estimate(bms):
    """Hours until empty or full, from the average BMS current of the last minutes."""
    data = bms["data"]
    if not data or time.time() - bms["last_success"] > 600:
        return None
    amps = history.recent_amps() if history else None
    live = data["current"]
    # Right after a switch between charging and discharging the average is misleading.
    if amps is None or amps * live <= 0:
        amps = live
    if abs(amps) < 0.5:
        return {"state": "steady", "hours": None, "amps": round(amps, 2)}
    ah = data["capacity_ah"] - data["remaining_ah"] if amps > 0 else data["remaining_ah"]
    return {"state": "charging" if amps > 0 else "discharging",
            "hours": round(max(0, ah) / abs(amps), 2), "amps": round(amps, 2)}


def host_allowed(header):
    """Refuse other sites' names, so a web page cannot read the dashboard through DNS tricks."""
    name = (header or "").rsplit(":", 1)[0].lower()
    own = socket.gethostname().lower()
    if name in ("localhost", own, f"{own}.local"):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not host_allowed(self.headers.get("Host")):
            return self.reply(403, "text/plain", b"Open the dashboard by its IP address")
        path, _, query = self.path.partition("?")
        if path == "/api/history":
            try:
                hours = min(24 * 366, max(1, int(urllib.parse.parse_qs(query).get("hours", ["24"])[0])))
            except ValueError:
                return self.reply(400, "text/plain", b"hours must be a number")
            return self.reply(200, "application/json", json.dumps(history.series(hours)).encode())
        if path == "/api/daily":
            return self.reply(200, "application/json", json.dumps(history.daily(14)).encode())
        if path == "/history.csv":
            return self.reply(200, "text/csv", "".join(history.csv()).encode())
        if path == "/settings":
            return self.reply(200, "text/html; charset=utf-8", (HERE / "settings.html").read_bytes())
        if path == "/api/settings":
            try:
                return self.reply(200, "application/json", json.dumps(settings_status()).encode())
            except DashboardError as exc:
                return self.reply(500, "application/json", json.dumps({"error": describe(exc)}).encode())
        if path == "/":
            return self.reply(200, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        if path == "/api/status":
            with state_lock:
                snapshot = {name: dict(entry) for name, entry in state.items()}
            body = json.dumps({"now": time.time(), **snapshot, "estimate": estimate(snapshot["bms"]),
                               "bms_free_until": bms_free_until, "location": load_config().get("location")}).encode()
            return self.reply(200, "application/json", body)
        return self.reply(404, "text/plain", b"Not found")

    def do_POST(self):
        # Only the dashboard's own pages may post: other web sites cannot send JSON here
        # without the browser asking first, and the Origin has to be this address.
        host, origin = self.headers.get("Host"), self.headers.get("Origin")
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if not host_allowed(host) or kind != "application/json" or origin != f"http://{host}":
            return self.reply(403, "text/plain", b"Not allowed")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            request = json.loads(self.rfile.read(length)) if 0 < length <= 2000 else None
        except ValueError:
            request = None
        if not isinstance(request, dict):
            return self.reply(400, "text/plain", b"Bad request")
        try:
            if self.path == "/api/settings":
                answer = {"ok": True, **change_setting(request)}
            elif self.path == "/api/bluetooth":
                free_bluetooth(request.get("free") is True)
                answer = {"ok": True, "bms_free_until": bms_free_until}
            else:
                return self.reply(404, "text/plain", b"Not found")
        except Exception as exc:
            answer = {"ok": False, "error": describe(exc)}
        self.reply(200, "application/json", json.dumps(answer).encode())

    def reply(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")  # no other site may overlay the buttons
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    # On Windows, True would let two dashboards share the port.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def run_dashboard():
    global history
    config = load_config()
    port = int(config.get("port", 8000))
    # "0.0.0.0" lets phones and computers on the same network open the dashboard.
    listen = str(config.get("listen") or "127.0.0.1")
    try:
        server = Server((listen, port), Handler)
    except OSError as exc:
        raise DashboardError(f"Cannot use port {port} ({exc}). Is the dashboard already running?") from None
    history = History(HISTORY_PATH)
    threading.Thread(target=bms_loop, daemon=True).start()
    threading.Thread(target=inverter_loop, daemon=True).start()
    print(f"Dashboard running at http://localhost:{port}  (Ctrl+C to stop)", flush=True)
    if listen != "127.0.0.1":
        print(f"From other devices: http://{socket.gethostname()}.local:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


# ------------------------------------------------------------------ command line

def print_scan():
    print("Scanning for Bluetooth LE devices for 15 seconds...", flush=True)
    rows = asyncio.run(scan())
    for row in rows:
        note = "<-- JK BMS" if row["jk"] else "(has the FFE0 service JK uses)" if row["ffe0"] else ""
        print(f"{row['address']}  {row['rssi']:>4} dBm  {row['name'] or '(no name)'}  {note}")
    print(f"{len(rows)} devices, {sum(row['jk'] for row in rows)} with a name starting with JK.")


def print_bms():
    reading = asyncio.run(read_bms(load_config().get("bms") or {}))
    for key, value in reading.items():
        print(f"{key:>14}: {value}")


def print_wifi_inverter(config):
    inverter = WifiInverter(*wifi_settings(config))
    try:
        reading = inverter.read()
    finally:
        inverter.close()
    print(f"Wi-Fi module {reading['module_pn']} at {reading['address']}")
    print(f"Mode: {reading['mode']}")
    for field in reading["fields"]:
        print(f"  {field['title']} = {field['value']} {field['unit']}   [register {field['id']}]")
    print(f"\nBattery %: {reading['soc']}")


def print_inverter():
    config = load_config()
    if uses_wifi(config):
        return print_wifi_inverter(config)
    serial = str((config.get("inverter") or {}).get("serial") or "").strip()
    result = read_inverter(Cloud(*credentials(config)), serial, everything=True)
    print(f"Inverter: {result['name']} (devcode {result['devcode']}, "
          f"online: {result['online']}, devices in account: {result['device_count']})")
    print(f"Data reported at: {result['reported_at']}")
    for action, fields in result["sources"].items():
        print(f"\n== {action}: {len(fields)} fields")
        for field in fields:
            print(f"  {field['title']} = {field['value']} {field['unit']}".rstrip() + f"   [{field['id']}]")
    for error in result["errors"]:
        print(f"\nNot available: {error}")
    print(f"\nBattery %: {result['soc']}  (from field: {result['soc_field']})")


def set_password():
    """Ask for the SmartESS password without showing it and save it in config.json."""
    import getpass

    config = load_config()
    password = getpass.getpass("SmartESS password (nothing shows while you type), then Enter: ")
    if not password:
        raise DashboardError("Nothing was typed, so config.json was not changed.")
    if not password.isprintable():
        raise DashboardError("That paste did not work, so config.json was not changed. Type it, or right-click to paste.")
    config.setdefault("inverter", {})["password"] = password
    CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Password saved in config.json.")


def set_pin():
    """Ask for the PIN that allows BMS setting changes. Only a salted hash is saved."""
    import getpass

    config = load_config()
    pin = getpass.getpass("New PIN, at least 6 characters (nothing shows while you type), then Enter: ")
    if len(pin) < 6 or not pin.isprintable():
        raise DashboardError("The PIN needs at least 6 characters. Nothing was changed.")
    if getpass.getpass("Type it again: ") != pin:
        raise DashboardError("The two did not match. Nothing was changed.")
    config["settings_pin"] = bms_settings.hash_pin(pin)
    CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("PIN saved. The settings page can now make changes.")


def main():
    parser = argparse.ArgumentParser(description="JK BMS and inverter battery dashboard")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--scan", action="store_true", help="list nearby Bluetooth LE devices")
    group.add_argument("--test-bms", action="store_true", help="read the BMS once")
    group.add_argument("--test-inverter", action="store_true", help="read the inverter once")
    group.add_argument("--set-password", action="store_true", help="type the SmartESS password, hidden")
    group.add_argument("--set-pin", action="store_true", help="choose the PIN for BMS setting changes")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        if args.scan:
            print_scan()
        elif args.test_bms:
            print_bms()
        elif args.set_password:
            set_password()
        elif args.set_pin:
            set_pin()
        elif args.test_inverter:
            print_inverter()
        else:
            run_dashboard()
    except (DashboardError, WifiError) as exc:
        sys.exit(f"ERROR: {exc}")


if __name__ == "__main__":
    main()
