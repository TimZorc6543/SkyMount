"""Local TCP/IP link. No Raspberry Pi or internet service."""

import socket
import math
import time
from sky import DAY, slew_seconds


class TCP:
    warning = ""
    info = "Waiting for R4"
    total = remaining = 0
    chart = "-"
    minute_beep = True

    def __init__(self, host):
        from ipaddress import IPv4Address

        addr = IPv4Address(host.strip())
        if not addr.is_private or addr.is_multicast or addr.is_unspecified:
            raise ValueError("Enter a local IPv4 address.")
        self.sock = socket.create_connection((str(addr), 5000), timeout=2)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(0.08)
        self.buffer = b""
        self.last = time.monotonic()
        self.valid = False

    def send(self, cmd):
        self.sock.sendall((cmd + "\n").encode("ascii"))

    def poll(self):
        import select

        if time.monotonic() - self.last > (1.1 if self.valid else 4.0):
            raise OSError(
                "R4 status unavailable. Tracking may still be running. Reconnect to check."
            )
        self.send("P")
        reply = None
        if select.select([self.sock], [], [], 0)[0]:
            data = self.sock.recv(4096)
            if not data:
                raise OSError("R4 offline. Reconnect to check the running session.")
            self.buffer += data
            if len(self.buffer) > 8192:
                raise OSError("Invalid R4 stream.")
        while b"\n" in self.buffer:
            row, self.buffer = self.buffer.split(b"\n", 1)
            parts = row.decode("ascii").split()
            if len(parts) != 13 or parts[0] != "SKY5":
                raise OSError(
                    "Expected SKY5. Check network and upload the new SkyMount sketch."
                )
            _, state, x, y, mv, ra, dec, off, total, remaining, warning, beep, self.chart = parts
            if beep not in ("0", "1"):
                raise ValueError("Invalid tracking beep status")
            self.minute_beep = beep == "1"
            self.warning = {
                "-2": "VERY LOW BATTERY", "0": "", "-1": "LOW BATTERY", "1": "HIGH BATTERY VOLTAGE",
                "2": "BATTERY READING UNAVAILABLE",
            }.get(warning, "CHECK BATTERY SENSOR")
            self.total, self.remaining = int(total), int(remaining)
            if not 0 <= self.remaining <= self.total <= 43200:
                raise ValueError("Invalid session timer")
            self.valid = True
            self.last = time.monotonic()
            power = f"RA {ra} / DEC {dec} mA RMS" if int(ra) else "Hardware current"
            if off == "1":
                power = power.split(" /")[0] + " · DEC off"
            self.info = f"{int(mv)/1000:.2f} V   ·   {power}"
            if warning == "2":
                self.info = "— V   ·   " + power
            reply = state, int(x), int(y)
        return reply

    def close(self):
        # Detach only. STOP and ESTOP are explicit user commands.
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Demo:
    total = remaining = 0
    chart = "-"
    minute_beep = True
    info = "Demo   ·   no motors connected"
    state = "HOME_REQUIRED"
    x = y = 0

    def send(self, command):
        op, *args = command.split()
        values = list(map(int, args[:1] if op == "T" else args))
        self.poll()
        if op == "BEEP":
            self.minute_beep = bool(values[0])
            return
        if op == "STOP":
            if self.state == "TRACK":
                self.state = "STOPPED"
                self.remaining = 0
            return
        if op == "H":
            op, values = "G", (0, 0)
        elif op == "J":
            op = "G"
        self.start = time.monotonic()
        self.origin = self.x, self.y
        if op == "T":
            self.chart = args[1]
            self.total = self.remaining = values[0] * 60
        if op == "HOME":
            self.total = self.remaining = 0
            self.chart = "-"
            self.ra, _, _, _, self.limit, _ = values
            self.state, self.x, self.y = "IDLE", 0, 0
        elif op == "G":
            self.state = "SLEW"
            self.goal = values
            self.duration = max(
                0.25,
                slew_seconds(max(abs(a - b) for a, b in zip(values, self.origin))) / 10,
            )
        elif op == "T":
            self.state = "TRACK"
            self.duration = values[0] * 60
        elif op == "ESTOP":
            self.state = "ESTOP"
        elif op == "RESET":
            self.state = "HOME_REQUIRED"

    def poll(self):
        if self.state in ("SLEW", "TRACK"):
            elapsed = min(self.duration, time.monotonic() - self.start)
            if self.state == "SLEW":
                self.x, self.y = [
                    round(a + (b - a) * elapsed / self.duration)
                    for a, b in zip(self.origin, self.goal)
                ]
                if elapsed >= self.duration:
                    self.state = "IDLE"
            else:
                self.remaining = math.ceil(self.duration - elapsed)
                self.x = min(
                    self.limit * self.ra,
                    self.origin[0] + int(elapsed * 360 * self.ra / DAY),
                )
                if self.x >= self.limit * self.ra:
                    self.state = "LIMIT"
                elif elapsed >= self.duration:
                    self.state = "DONE"
        return self.state, self.x, self.y

    def close(self):
        self.poll()
        if self.state in ("SLEW", "IDLE"):
            self.state = "LINK_LOST"
