"""The JK BMS settings the dashboard may change, with their limits. No Bluetooth here.

Registers, offsets and factors are the JK02_32S ones of https://github.com/syssi/esphome-jk-bms.
Left out on purpose, use the JK phone app: cell count, calibration, short-circuit protection,
passwords, chemistry presets, emergency mode, erase and factory reset.
"""

import hashlib
import hmac
import math
import secrets

FRAME_SETTINGS = 0x01


class SettingError(Exception):
    """A change that must not be sent, with the reason."""


def _setting(key, group, label, register, offset, factor, unit, low, high, step, note=""):
    return {"key": key, "group": group, "label": label, "register": register, "offset": offset,
            "factor": factor, "unit": unit, "min": low, "max": high, "step": step, "note": note}


def _switch(key, label, register, offset, note):
    return {**_setting(key, "Switches", label, register, offset, 1, "", 0, 1, 1, note), "switch": True}


_V, _A, _T, _P = "Cell voltage limits", "Current limits", "Temperature limits", "Battery percentage"

# The limits are narrower than what the BMS accepts: at most 4.20 V per cell, the 200 A this
# model is rated for, and no charging below freezing.
SETTINGS = {s["key"]: s for s in (
    _switch("charging", "Charging", 0x1D, 118, "Off stops all charging, from solar too."),
    _switch("discharging", "Discharging", 0x1E, 122, "Off cuts the battery from the inverter, so the house loses power."),
    _switch("balancing", "Cell balancing", 0x1F, 126, "Evens out the cells."),
    _setting("cell_ovp", _V, "Stop charging at", 0x04, 18, 1000, "V", 3.4, 4.2, .001, "When any cell gets this high."),
    _setting("cell_ovpr", _V, "Allow charging again below", 0x05, 22, 1000, "V", 3.3, 4.2, .001),
    _setting("cell_uvp", _V, "Stop discharging at", 0x02, 10, 1000, "V", 2.5, 3.5, .001, "When any cell gets this low."),
    _setting("cell_uvpr", _V, "Allow discharging again above", 0x03, 14, 1000, "V", 2.5, 3.6, .001),
    _setting("power_off", _V, "BMS turns itself off at", 0x0B, 46, 1000, "V", 2.5, 3.5, .001),
    _setting("soc100", _P, "Counts as 100% at", 0x07, 30, 1000, "V", 3.3, 4.2, .001, "Per cell. The percentage corrects itself here."),
    _setting("soc0", _P, "Counts as 0% at", 0x08, 34, 1000, "V", 2.5, 3.5, .001, "Per cell."),
    _setting("capacity", _P, "Battery capacity", 0x20, 130, 1000, "Ah", 5, 2000, 1),
    _setting("balance_start", "Balancing", "Start balancing above", 0x22, 138, 1000, "V", 3.0, 4.2, .001),
    _setting("balance_trigger", "Balancing", "Balance when cells differ by", 0x06, 26, 1000, "V", .003, .1, .001),
    _setting("balance_current", "Balancing", "Most balancing current", 0x13, 78, 1000, "A", .3, 2, .1),
    _setting("max_charge", _A, "Most charging current", 0x0C, 50, 1000, "A", 1, 200, .1),
    _setting("charge_delay", _A, "Charging overload allowed for", 0x0D, 54, 1, "s", 2, 600, 1),
    _setting("charge_retry", _A, "Try charging again after", 0x0E, 58, 1, "s", 2, 600, 1),
    _setting("max_discharge", _A, "Most discharging current", 0x0F, 62, 1000, "A", 1, 200, .1, "Too low and big appliances trip the battery off."),
    _setting("discharge_delay", _A, "Discharging overload allowed for", 0x10, 66, 1, "s", 2, 600, 1),
    _setting("discharge_retry", _A, "Try discharging again after", 0x11, 70, 1, "s", 2, 600, 1),
    _setting("charge_otp", _T, "Stop charging above", 0x14, 82, 10, "°C", 30, 70, .1),
    _setting("charge_otpr", _T, "Allow charging again below", 0x15, 86, 10, "°C", 30, 70, .1),
    _setting("discharge_otp", _T, "Stop discharging above", 0x16, 90, 10, "°C", 30, 70, .1),
    _setting("discharge_otpr", _T, "Allow discharging again below", 0x17, 94, 10, "°C", 30, 70, .1),
    _setting("charge_utp", _T, "Stop charging below", 0x18, 98, 10, "°C", 0, 20, .1, "Charging a frozen lithium battery damages it."),
    _setting("charge_utpr", _T, "Allow charging again above", 0x19, 102, 10, "°C", 0, 20, .1),
    _setting("mos_otp", _T, "BMS overheats at", 0x1A, 106, 10, "°C", 50, 90, .1),
    _setting("mos_otpr", _T, "BMS has cooled down at", 0x1B, 110, 10, "°C", 50, 90, .1),
)}

# (lower, higher, may they be equal)
ORDER = (
    ("power_off", "cell_uvp", True), ("cell_uvp", "cell_uvpr", False), ("cell_uvpr", "cell_ovpr", False),
    ("cell_ovpr", "cell_ovp", False), ("cell_uvp", "soc0", True), ("soc0", "soc100", False),
    ("soc100", "cell_ovp", True), ("balance_start", "cell_ovp", True),
    ("charge_otpr", "charge_otp", False), ("discharge_otpr", "discharge_otp", False),
    ("charge_utp", "charge_utpr", False), ("mos_otpr", "mos_otp", False),
)


def decode_settings(frame):
    """Current values from a settings frame."""
    if len(frame) != 300 or frame[4] != FRAME_SETTINGS:
        raise SettingError("That was not a BMS settings frame.")
    values = {}
    for key, s in SETTINGS.items():
        raw = int.from_bytes(frame[s["offset"]:s["offset"] + 4], "little", signed=True)
        values[key] = raw if s["factor"] == 1 else raw / s["factor"]
    return values


def show(key, value):
    s = SETTINGS[key]
    return ("on" if value else "off") if s.get("switch") else f"{value:g} {s['unit']}"


def check_change(values, key, new):
    """Return the raw number to send, or raise SettingError."""
    s = SETTINGS.get(key)
    if s is None:
        raise SettingError("That setting cannot be changed here.")
    if isinstance(new, bool) or not isinstance(new, (int, float)) or not math.isfinite(new):
        raise SettingError("The new value must be a number.")
    if not s["min"] <= new <= s["max"]:
        raise SettingError(f"{s['label']}: must be from {s['min']:g} to {s['max']:g} {s['unit']}".strip() + ".")
    raw = round(new * s["factor"])
    if abs(raw / s["factor"] - new) > 1e-6 or (s.get("switch") and new not in (0, 1)):
        raise SettingError(f"{s['label']}: use steps of {s['step']:g} {s['unit']}".strip() + ".")
    if new == values[key]:
        raise SettingError(f"{s['label']} is already {show(key, new)}.")
    after = {**values, key: new}
    for low, high, equal in ORDER:
        if key not in (low, high) or after[low] < after[high] or (equal and after[low] == after[high]):
            continue
        a, b = SETTINGS[low], SETTINGS[high]
        raise SettingError(f"“{a['label']}” ({show(low, after[low])}) must be {'no higher than' if equal else 'lower than'} "
                           f"“{b['label']}” ({show(high, after[high])}) in {a['group'].lower()}.")
    return raw


def write_frame(key, raw):
    """The 20-byte command for one setting. Only registers in SETTINGS can be built."""
    frame = bytearray(20)
    frame[0:4] = b"\xaa\x55\x90\xeb"
    frame[4] = SETTINGS[key]["register"]
    frame[5] = 4
    frame[6:10] = int(raw).to_bytes(4, "little", signed=True)
    frame[19] = sum(frame[:19]) & 0xFF
    return bytes(frame)


def find_answer(data):
    """The BMS's answer to a command: 1 accepted, 0 rejected, None when there is no answer here."""
    data = bytes(data)
    at = data.find(b"\xaa\x55\x90\xeb")
    while at >= 0:
        frame = data[at:at + 20]
        if len(frame) == 20 and frame[4] == 0xC8 and frame[5] == 1 and sum(frame[:19]) & 0xFF == frame[19]:
            return frame[6]
        at = data.find(b"\xaa\x55\x90\xeb", at + 1)
    return None


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()
    return {"salt": salt, "hash": digest}


def pin_matches(pin, saved):
    return hmac.compare_digest(hash_pin(pin, saved["salt"])["hash"], saved["hash"])
