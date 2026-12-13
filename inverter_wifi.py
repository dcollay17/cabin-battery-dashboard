"""Reads the inverter over the local network through its Eybond (SmartESS) Wi-Fi module.

How it works: a small UDP message asks the module to connect to this computer, the
module opens a TCP connection, and Modbus requests travel through that connection.
The module's saved cloud server is not changed.

READ-ONLY. The only Modbus request that can be built is function 3 (read registers),
and only the module functions in MODULE_READ_FUNCTIONS can be sent.

Protocol references:
  Module     https://github.com/ubombi/ha-smartess-local
  Registers  https://github.com/groove-max/ha-eybond-local  (modbus_smg)
"""

import ipaddress
import socket
import struct
import time

MODULE_UDP_PORT = 58899
LISTEN_PORT = 8899
HEARTBEAT, FORWARD = 1, 4
MODULE_READ_FUNCTIONS = {HEARTBEAT, FORWARD}  # 3 and 18 are the "set" functions
DEVCODE = 0x0001
MODBUS_ADDRESS = 1
FIRST_REGISTER, REGISTER_COUNT = 201, 34
AC_INPUT_VOLTS = 50  # below this nothing is connected to the AC input

MODES = {0: "Power on", 1: "Standby", 2: "Generator or grid", 3: "Off-grid (battery/solar)",
         4: "Bypass", 5: "Charging", 6: "Fault"}

# register: (title, divisor, unit, signed)
REGISTERS = {
    229: ("Battery SOC", 1, "%", False),
    215: ("Battery voltage", 10, "V", False),
    216: ("Battery current", 10, "A", True),    # negative: discharging
    217: ("Battery power", 1, "W", True),
    213: ("Load power", 1, "W", True),
    225: ("Load", 1, "%", False),
    223: ("Solar power", 1, "W", True),
    219: ("Solar voltage", 10, "V", False),
    # The AC input. The inverter cannot tell a generator from the grid.
    202: ("Generator voltage", 10, "V", False),
    203: ("Generator frequency", 100, "Hz", False),
    204: ("Generator power", 1, "W", True),
    210: ("Output voltage", 10, "V", False),
    212: ("Output frequency", 100, "Hz", False),
    227: ("Inverter temperature", 1, "°C", True),
}


class WifiError(Exception):
    """A problem worth showing to the user as it is."""


def modbus_crc(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


def read_request(start, count):
    frame = struct.pack(">BBHH", MODBUS_ADDRESS, 3, start, count)
    return frame + modbus_crc(frame)


def parse_registers(answer, count):
    """Check a Modbus answer and return its register values."""
    if not answer:
        raise WifiError("The Wi-Fi module is connected but the inverter did not answer it.")
    if len(answer) < 5 or modbus_crc(answer[:-2]) != answer[-2:]:
        raise WifiError(f"The inverter's answer was damaged ({len(answer)} bytes).")
    if answer[1] != 3:
        raise WifiError(f"The inverter refused the read request (code {answer[2]}).")
    if answer[2] != count * 2 or len(answer) != count * 2 + 5:
        raise WifiError(f"The inverter sent {answer[2] // 2} values instead of {count}.")
    return list(struct.unpack(f">{count}H", answer[3:-2]))


def decode(values):
    """Turn the raw registers into the dashboard's reading."""
    fields = []
    for register, (title, divisor, unit, signed) in REGISTERS.items():
        raw = values[register - FIRST_REGISTER]
        if signed and raw > 0x7FFF:
            raw -= 0x10000
        value = raw if divisor == 1 else raw / divisor
        fields.append({"group": "wifi", "title": title, "id": str(register), "value": value, "unit": unit})
    soc, voltage = fields[0]["value"], fields[1]["value"]
    if soc > 100:
        raise WifiError(f"The inverter's data does not add up, so it is not shown: battery is {soc}%.")
    if not 5 <= voltage <= 100:
        raise WifiError(f"The inverter's data does not add up, so it is not shown: battery is {voltage} V.")
    mode = values[0]
    return {
        "source": "wifi", "name": "Inverter", "mode": MODES.get(mode, f"Unknown ({mode})"),
        "soc": soc, "soc_field": fields[0]["title"], "fields": fields,
    }


def local_address(target):
    """This computer's address on the network that leads to target. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((target, 9))
            return probe.getsockname()[0]
        except OSError as exc:
            raise WifiError(f"This computer is not on the network ({exc}).") from None


class WifiInverter:
    """Keeps one connection to the Wi-Fi module and reads through it."""

    def __init__(self, host="", module_pn=""):
        self.host = host
        self.module_pn = module_pn
        self.connection = None
        self.address = None
        self.pn = None
        self.transaction = 0

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection = None

    def connect(self):
        # The configured address first; then everyone, in case the router gave it a new one.
        targets = [self.host] if self.host else []
        targets.append("255.255.255.255")
        me = local_address(self.host or "192.0.2.1")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind((me, LISTEN_PORT))
            except OSError as exc:
                raise WifiError(f"Port {LISTEN_PORT} is in use ({exc}). Is another dashboard running?") from None
            listener.listen(1)
            listener.settimeout(8)
            udp.bind((me, 0))
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            udp.settimeout(2)
            replied = False
            for target in targets:
                for _attempt in range(2):
                    udp.sendto(f"set>server={me}:{LISTEN_PORT};".encode("ascii"), (target, MODULE_UDP_PORT))
                    try:
                        replied = udp.recvfrom(1024)[0].startswith(b"rsp>server") or replied
                    except OSError:
                        pass
                    if self._accept(listener):
                        return
        if replied:
            raise WifiError(
                f"The Wi-Fi module answered but could not connect back to {me}:{LISTEN_PORT}. "
                "Either another dashboard is already connected to it, or this computer's firewall is blocking it."
            )
        raise WifiError("The inverter's Wi-Fi module did not answer. Check that it is on the same Wi-Fi network.")

    def _accept(self, listener):
        try:
            connection, (address, _port) = listener.accept()
        except OSError:
            return False
        if not ipaddress.ip_address(address).is_private:
            connection.close()
            return False
        connection.settimeout(8)
        self.connection, self.address = connection, address
        try:
            self.pn = self._heartbeat()
            if self.module_pn and self.pn != self.module_pn:
                raise WifiError(f"Module {self.pn} connected, but config.json asks for {self.module_pn}.")
        except (WifiError, OSError):
            self.close()
            return False
        return True

    def _heartbeat(self):
        now = time.gmtime()
        payload = bytes([now.tm_year - 2000, *now[1:6]]) + struct.pack(">H", 60)
        return self._ask(HEARTBEAT, payload).decode("ascii", "replace").strip("\0")

    def _receive(self, size):
        data = b""
        while len(data) < size:
            chunk = self.connection.recv(size - len(data))
            if not chunk:
                raise WifiError("The Wi-Fi module closed the connection.")
            data += chunk
        return data

    def _ask(self, function, payload, devcode=0):
        if function not in MODULE_READ_FUNCTIONS:
            raise WifiError(f"Blocked: module function {function} is not on the read-only list")
        self.transaction = self.transaction % 0xFFFF + 1
        header = struct.pack(">HHHBB", self.transaction, devcode, len(payload) + 2, 1, function)
        self.connection.sendall(header + payload)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            transaction, _dev, size, _addr, kind = struct.unpack(">HHHBB", self._receive(8))
            if not 2 <= size <= 2048:
                raise WifiError("The Wi-Fi module sent something unexpected.")
            body = self._receive(size - 2)
            if kind == function and transaction == self.transaction:
                return body
        raise WifiError("The Wi-Fi module did not answer in time.")

    def read(self):
        """Read once, reconnecting if an earlier connection has gone away."""
        for fresh in (False, True):
            if self.connection is None:
                fresh = True
                self.connect()
            try:
                self._heartbeat()
                answer = self._ask(FORWARD, read_request(FIRST_REGISTER, REGISTER_COUNT), DEVCODE)
                break
            except (WifiError, OSError) as exc:
                self.close()
                if fresh:
                    raise WifiError(f"Lost the inverter's Wi-Fi module: {exc}") from None
        reading = decode(parse_registers(answer, REGISTER_COUNT))
        reading.update(address=self.address, module_pn=self.pn)
        return reading
