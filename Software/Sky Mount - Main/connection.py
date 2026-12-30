"""Local TCP/IP link. No Raspberry Pi or internet service."""

import socket
import select
import math
import time
from sky import DAY, slew_seconds


class BatteryEstimate:
    """Approximate 3S Li-ion charge. Never used for alarms or motor control."""
    curve = ((9.6, 0), (10.5, 5), (10.8, 10), (11.1, 20), (11.4, 40),
             (11.55, 50), (11.7, 60), (11.85, 70), (12.0, 80),
             (12.3, 90), (12.6, 100))

    def __init__(self):
        self.filtered = self.percent = self.last = None

    def update(self, volts, now, warning="0"):
        if volts is None or volts < 2:
            self.filtered = self.percent = self.last = None
            return None
        if self.last is None:
            self.filtered = volts
        else:
            # 15-second smoothing independent of polling rate.
            alpha = 1 - math.exp(-max(0, now - self.last) / 15)
            self.filtered += alpha * (volts - self.filtered)
        # A low alarm takes priority over an old, higher estimate.
        if warning in ("-1", "-2"):
            self.filtered = min(self.filtered, 10.5 if warning == "-2" else 10.9)
        self.last = now
        v = min(12.6, max(9.6, self.filtered))
        for (lo, p), (hi, q) in zip(self.curve, self.curve[1:]):
            if v <= hi:
                estimate = p + (q - p) * (v - lo) / (hi - lo)
                # Keep the last displayed integer through small reversals.
                if self.percent is None or abs(estimate - self.percent) >= 0.8:
                    self.percent = round(estimate)
                return self.percent


class TCP:
    warning = ""
    info = "Waiting for R4"
    battery_percent = None
    battery_low = False
    total = remaining = 0
    chart = "-"
    minute_beep = True

    def __init__(self, host):
        from ipaddress import IPv4Address

        addr = IPv4Address(host.strip())
        if not addr.is_private or addr.is_multicast or addr.is_unspecified:
            raise ValueError("Enter a local IPv4 address.")
        self.address = (str(addr), 5000)
        self.gauge = BatteryEstimate()
        self.sock = None
        self.last = time.monotonic()
        self.retry_at = 0
        self.reconnecting = False
        self.valid = False

    def send(self, cmd):
        if self.sock is None or self.connecting:
            raise OSError("No active connection. Command not delivered.")
        self.sock.sendall((cmd + "\n").encode("ascii"))

    def retry(self):
        self.close()
        self.reconnecting = True
        self.retry_at = time.monotonic() + 0.3

    def poll(self):
        # The GUI calls this every 150 ms. Only status probes are retried.
        now = time.monotonic()
        if now - self.last >= 15:
            raise OSError("R4 offline. Tracking may continue. Reconnect to check.")
        if now - self.last > (1.1 if self.valid else 4):
            self.reconnecting = True
        if now < self.retry_at:
            return None
        try:
            if self.sock is None:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.connecting = True
                self.sock.setblocking(False)
                self.sock.connect_ex(self.address)
                self.deadline = now + 5
                self.buffer = b""
            if self.connecting:
                _, writable, failed = select.select([], [self.sock], [self.sock], 0)
                if failed or now >= self.deadline:
                    raise OSError("R4 connection failed")
                if not writable:
                    return None
                if self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                    raise OSError("R4 refused connection")
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sock.settimeout(0.2)
                self.connecting = False
                self.deadline = now + 3
            if now >= self.deadline:
                raise OSError("No fresh status")
            return self._status()
        except OSError:
            self.retry()
            return None

    def _status(self):
        self.send("P")
        reply = None
        if select.select([self.sock], [], [], 0)[0]:
            data = self.sock.recv(4096)
            if not data:
                raise OSError("R4 offline. Reconnect to check the running session.")
            self.buffer += data
            if len(self.buffer) > 8192:
                raise ValueError("Invalid R4 stream.")
        while b"\n" in self.buffer:
            row, self.buffer = self.buffer.split(b"\n", 1)
            parts = row.decode("ascii").split()
            if len(parts) != 13 or parts[0] != "SKY8":
                raise ValueError(
                    "Expected SKY8. Check network and upload the new SkyMount sketch."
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
            self.deadline = self.last + 3
            self.reconnecting = False
            power = f"RA {ra} / DEC {dec} mA RMS" if int(ra) else "Hardware current"
            if off == "1":
                power = power.split(" /")[0] + " · DEC off"
            self.battery_low = warning in ("-1", "-2")
            self.battery_percent = self.gauge.update(
                None if warning == "2" else int(mv) / 1000, self.last, warning
            )
            self.info = f"{int(mv)/1000:.2f} V   ·   {power}"
            if warning == "2":
                self.info = "— V   ·   " + power
            reply = state, int(x), int(y)
        return reply

    def close(self):
        # Detach only. STOP and ESTOP are explicit user commands.
        if self.sock is None:
            return
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        self.sock = None


class Demo:
    total = remaining = 0
    chart = "-"
    minute_beep = True
    info = "Demo   ·   no motors connected"
    state = "HOME_REQUIRED"
    x = y = 0
    after_slew = None

    def send(self, command):
        op, *args = command.split()
        if op == "C":
            a, b = map(int, args[:2])
            if (abs(a-self.x)>4*self.ra or abs(b-self.y)>4*self.de or
                    abs(a)>self.limit*self.ra or abs(b)>self.dec_limit*self.de):
                return
            self.send(f"G {a} {b}")
            self.after_slew = " ".join(args[2:])
            return
        values = list(map(int, args[:1] if op in ("T","L") else args))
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
        self.after_slew = None
        self.start = time.monotonic()
        self.origin = self.x, self.y
        if op in ("T", "L"):
            self.lunar = list(map(int, args[2].split(","))) if op=="L" else None
            self.chart = args[1]
            self.total = self.remaining = values[0] * 60
        if op == "HOME":
            self.total = self.remaining = 0
            self.chart = "-"
            self.ra, self.de, _, _, self.limit, self.dec_limit = values
            self.state, self.x, self.y = "IDLE", 0, 0
        elif op == "G":
            self.state = "SLEW"
            self.goal = values
            self.duration = max(
                0.25,
                slew_seconds(max(abs(a - b) for a, b in zip(values, self.origin))) / 10,
            )
        elif op in ("T","L"):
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
                    if self.after_slew:
                        follow = self.after_slew
                        self.after_slew = None
                        self.send(follow)
            else:
                self.remaining = math.ceil(self.duration - elapsed)
                if self.lunar is not None:
                    u = 2*elapsed/self.duration-1
                    for i, scale in enumerate((self.ra, self.de)):
                        coeff = self.lunar[i*10:i*10+10]
                        angle = sum(c*(u**k-(-1)**k) for k,c in enumerate(coeff,1))/1e6
                        setattr(self, "xy"[i], self.origin[i]+round(angle*scale))
                    if elapsed >= self.duration:
                        self.state = "DONE"
                    return self.state, self.x, self.y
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
            self.after_slew = None
            self.state = "LINK_LOST"
