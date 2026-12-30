"""ATTM Sky desktop controller. Run with python main.py."""

import json
from html import escape
import base64
import math
import time
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QLabel,
    QLineEdit,
    QComboBox,
    QPushButton,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QLayout,
    QScrollArea,
    QFrame,
    QTabWidget,
    QMessageBox,
    QSpinBox,
    QDoubleSpinBox,
    QGroupBox,
    QCheckBox,
    QSizePolicy,
)
from skymap import SkyMap
from polar import Polar
from connection import Demo, TCP
from sky import Moon, CATALOG, matches, DETAILS, observe, plan, pose, wrap, DAY

SETTINGS = Path.home() / ".attm-sky2.json"
FIELDS = [
    ("Latitude ° N", 46.05695, -90, 90, 5),
    ("Longitude ° E", 14.50575, -180, 180, 5),
    ("Elevation (m)", 295, -500, 9000, 0),
    ("RA steps / degree", 2880, 100, 100000, 0),
    ("DEC steps / degree", 2880, 100, 100000, 0),
    ("RA direction", -1, -1, 1, 0),
    ("DEC direction", 1, -1, 1, 0),
    ("RA travel ±°", 90, 1, 180, 0),
    ("DEC travel ±°", 100, 1, 180, 0),
    ("Home HA for side A (°)", 0.0, -90, 90, 0),
]
STYLE = """
QWidget {font:13px "Tahoma","DejaVu Sans";color:#101010;background:#efefef;}
QWidget#chart,QWidget#page,QGroupBox {background:white;}
QLabel,QCheckBox {background:transparent;}
QLabel#data {font: bold 13px "Consolas","DejaVu Sans Mono";}
QGroupBox {border:1px solid #969696;margin-top:8px;padding:8px 7px 5px;font-weight:bold;}
QGroupBox::title {subcontrol-origin:margin;left:8px;background:white;padding:0 4px;}
QPushButton,QTabBar::tab {padding:4px 9px;border:1px solid #777;border-top-color:#aaa;border-left-color:#aaa;background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #fcfcfc,stop:1 #ddd);}
QPushButton:hover {border-color:#222;background:#fafafa;}
QPushButton:pressed {background:#ccc;border:1px inset #444;}
QPushButton#primary {font-weight:bold;min-height:21px;}
QPushButton#stop {font-weight:bold;border:2px solid #111;padding:6px 12px;}
QComboBox,QSpinBox,QDoubleSpinBox,QLineEdit {border:1px inset #888;background:white;padding:3px 4px;selection-background-color:#222;selection-color:white;}
QLineEdit:read-only {border:1px solid #ddd;}
QComboBox QAbstractItemView {background:white;selection-background-color:#333;selection-color:white;}
QTabWidget::pane {border:1px solid #aaa;background:white;}
QTabBar::tab {padding:5px 22px;}
QTabBar::tab:selected {font-weight:bold;background:white;border-bottom-color:white;}
QWidget:disabled {color:#767676;}
QPushButton:disabled {background:#eee;border-color:#bbb;}
QToolTip {background:#ffffe1;color:#111;border:1px solid #555;}
"""


def button(title, fn, name=""):
    w = QPushButton(title)
    w.setObjectName(name)
    w.clicked.connect(lambda: fn())
    return w


def row(*items):
    layout = QHBoxLayout()
    for item in items:
        layout.addWidget(item)
    return layout


def label(text="", name=""):
    w = QLabel(text)
    w.setObjectName(name)
    return w


class MovePreview(QLabel):
    """Reserve enough height for the current text at the actual panel width."""

    def __init__(self):
        super().__init__()
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def fit_text(self):
        lines = 2 * self.fontMetrics().lineSpacing() + 4
        required = max(lines, self.fontMetrics().boundingRect(0, 0, max(1, self.width()), 10000, Qt.TextWordWrap, self.text()).height() + 3)
        if self.minimumHeight() != required:
            self.setMinimumHeight(required)

    def setText(self, text):
        super().setText(text)
        QTimer.singleShot(0, self.fit_text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self.fit_text)


class Window(QWidget):
    link = None
    state = "OFFLINE"
    pos = (0, 0)
    pending = 0
    demo = None
    context_ok = True
    sent_goal = None

    def __init__(self):
        super().__init__()
        self.setWindowTitle("SkyMount")
        rect = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1150, rect.width() - 24), min(780, rect.height() - 48))
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 7, 8, 7)
        root.setSpacing(6)
        self.port = QComboBox()
        self.ports()
        self.ip = QLineEdit("192.168.4.1")
        self.ip.setMaximumWidth(146)
        self.ip.setToolTip("UNO R4 address • TCP 5000")
        self.connect_btn = button("Connect", self.connect_mount)
        self.power = label()
        self.power.setToolTip("Estimated 3S battery charge. Only the percentage is smoothed.")
        self.power.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.link_status = label()
        top = row(
            label("Connection"),
            self.port,
            self.ip,
            self.connect_btn,
            self.link_status,
            self.power,
        )
        top.setStretch(5, 1)
        root.addLayout(top)
        self.warning = label()
        self.warning.setAlignment(Qt.AlignCenter)
        self.warning.setStyleSheet("background:#8c1717;color:white;font:bold 14px Tahoma;padding:6px;")
        root.addWidget(self.warning)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        page = QWidget()
        page.setObjectName("page")
        self.tabs.addTab(page, "Tracking")
        body = QHBoxLayout(page)
        body.setContentsMargins(7, 4, 7, 6)
        chart = QVBoxLayout()
        self.map = SkyMap()
        self.map.setObjectName("chart")
        self.map.selected.connect(self.pick)
        chart.addWidget(self.map, 1)
        toolbar = QHBoxLayout()
        for title, attr in [
            ("Grid", "grid"),
            ("Constellations", "lines"),
            ("Camera FOV", "fov"),
        ]:
            cb = QCheckBox(title)
            cb.setChecked(attr != "lines")
            cb.toggled.connect(lambda checked, key=attr: self.overlay(key, checked))
            toolbar.addWidget(cb)
        flip = QCheckBox("Flip 180°")
        flip.setToolTip("South up when checked, north up when unchecked. Display only.")
        flip.toggled.connect(self.map.set_flipped)
        toolbar.addWidget(flip)
        toolbar.addStretch()
        toolbar.addWidget(button("Reset view", self.map.reset))
        chart.addLayout(toolbar)
        body.addLayout(chart, 3)
        # Keep the map and emergency stop visible on short or scaled displays.
        controls = QScrollArea()
        controls.setFrameShape(QFrame.NoFrame)
        controls.setWidgetResizable(True)
        panel = QWidget()
        panel.setObjectName("page")
        column = QVBoxLayout(panel)
        column.setContentsMargins(0, 0, 2, 0)
        column.setSpacing(5)
        column.setSizeConstraint(QLayout.SetMinimumSize)
        controls.setWidget(panel)
        body.addWidget(controls, 2)
        left = QGroupBox("Target")
        right = QGroupBox("Mount")
        tracking = QGroupBox("Tracking")
        for group in (left, right, tracking):
            column.addWidget(group)
        l = QVBoxLayout(left)
        r = QVBoxLayout(right)
        t = QVBoxLayout(tracking)
        for group in (l, r, t):
            group.setSpacing(5)
            group.setContentsMargins(5, 9, 5, 4)
        self.target = QComboBox()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search catalogue or click a star")
        l.addWidget(self.search)
        self.target.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.target.setMinimumContentsLength(14)
        self.target.addItems(matches(""))
        self.search.textChanged.connect(self.filter_targets)
        l.addWidget(self.target)
        self.description = label()
        self.ra, self.dec = QLineEdit(), QLineEdit()
        l.addLayout(row(label("RA"), self.ra, label("DEC"), self.dec))
        self.skydata = label("", "data")
        l.addWidget(self.skydata)
        self.side = QComboBox()
        self.side.addItems(["A", "B"])
        self.side.setMaximumWidth(65)
        l.addLayout(row(label("Mount side"), self.side, self.description))
        self.preview = MovePreview()
        l.addWidget(self.preview)
        self.goto = button("Go to target", self.go)
        self.syncbtn = button("Sync target", self.sync)
        l.addLayout(row(self.goto, self.syncbtn))
        self.axes = label("", "data")
        self.axes.setToolTip("Estimated mechanical axes from steps counted since home")
        r.addWidget(self.axes)
        self.home = button("Set home", self.set_home)
        self.back = button("Return home", lambda: self.move(0, 0, "H"))
        r.addLayout(row(self.home, self.back))
        self.step = QComboBox()
        self.step.addItems(["0.01", "0.05", "0.1", "0.5", "1", "5", "10"])
        self.step.setCurrentIndex(2)
        r.addLayout(row(label("Jog distance (°)"), self.step))
        self.jogs = [
            button(t, lambda i=i: self.jog(i))
            for i, t in enumerate(["RA −", "RA +", "DEC −", "DEC +"])
        ]
        r.addLayout(row(*self.jogs))
        self.manual_ra, self.manual_dec = QLineEdit(), QLineEdit()
        for field in (self.manual_ra, self.manual_dec):
            field.setPlaceholderText("0.00")
            field.setToolTip("Absolute degrees from registered home. Enter both axes.")
        self.manual_button = button("Slew to position", self.manual_slew)
        r.addWidget(label("Manual slew · degrees from home (RA 0°, DEC 0°)"))
        r.addLayout(row(label("RA"), self.manual_ra, label("DEC"), self.manual_dec,
                        self.manual_button))
        self.minutes = QSpinBox()
        self.minutes.setRange(1, 720)
        self.minutes.setValue(30)
        self.focal = QSpinBox()
        self.focal.setRange(8, 4000)
        self.focal.setValue(408)
        self.focal.setSuffix(" mm")
        self.focal.setToolTip("Actual lens focal length, Sony a6700 sensor")
        self.focal.valueChanged.connect(lambda value: self.overlay("focal", value))
        self.minutes.setSuffix(" min")
        t.addLayout(
            row(label("Focal length"), self.focal, label("Duration"), self.minutes)
        )
        self.rate = label()
        self.rate.setWordWrap(True)
        self.target_limit = "—"
        self.rate.setToolTip(
            "Mount = time to the positive RA limit from the current position.\n"
            "Target = time remaining after slewing to the selected object now.\n"
            "Only RA travel is considered. The object may set sooner.\n"
            "A single tracking session is limited to 720 minutes."
        )

        self.recenter = QCheckBox("Recenter before tracking")
        self.recenter.setChecked(True)
        self.recenter.setToolTip(
            "Correct up to 4° per axis before tracking. Uncheck to keep manual framing."
        )
        t.addWidget(self.recenter)
        self.track = button("Start tracking", self.start, "primary")
        self.setup_page()
        self.status = label("", "data")
        self.status.setMinimumWidth(180)
        self.normal = button("Stop tracking", self.stop_tracking, "primary")
        self.minute_beep = QCheckBox("1 min beep")
        self.minute_beep.setToolTip("Play sound #1 every minute during tracking. Other alarms stay active.")
        self.minute_beep.clicked.connect(lambda on: self.send(f"BEEP {int(on)}"))
        t.addLayout(row(self.track, self.normal, self.minute_beep))
        # Respect the styled font and padding instead of squeezing each row.
        for widget in panel.findChildren(QWidget):
            if isinstance(widget, (QPushButton, QLineEdit, QComboBox, QSpinBox)):
                widget.ensurePolished()
                widget.setMinimumHeight(max(widget.sizeHint().height(),
                                            widget.fontMetrics().height() + 10))
        column.addStretch()
        controls.setMinimumWidth(panel.minimumSizeHint().width()
                                 + controls.verticalScrollBar().sizeHint().width())
        self.resetbtn = button("Clear fault", self.reset_fault)
        self.stopbtn = button(" EMERGENCY STOP  ·  Esc ", self.stop, "stop")
        footer = row(self.status, self.rate, self.resetbtn, self.stopbtn)
        footer.setStretch(1, 1)
        root.addLayout(footer)
        self.note = label(
            "Scroll to zoom, drag to pan, click to select. Double-click to center. Simulation uses no hardware."
        )
        self.note.setWordWrap(True)
        self.note.setMinimumHeight(18)
        root.addWidget(self.note)
        QShortcut(QKeySequence("Escape"), self, activated=self.stop)
        self.target.currentTextChanged.connect(self.select)
        self.select(self.target.currentText())
        self.side.currentTextChanged.connect(self.refresh)
        for w in (self.ra, self.dec):
            w.textChanged.connect(self.refresh)
        self.polar = Polar(self)
        self.tabs.insertTab(1,self.polar,"Polar alignment")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(150)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.refresh)
        self.clock.start(2000)
        self.tick()

    def setup_page(self):
        self.settings = QWidget()
        self.settings.setObjectName("page")
        self.tabs.addTab(self.settings, "Setup")
        box = QVBoxLayout(self.settings)
        forms = QHBoxLayout()
        box.addLayout(forms)
        groups = []
        for title in ("Site & alignment", "Motor calibration"):
            group = QGroupBox(title)
            forms.addWidget(group)
            groups.append(QFormLayout(group))
        try:
            data = json.loads(SETTINGS.read_text())
            if not isinstance(data, dict):
                data = {}
        except (ValueError, OSError):
            data = {}
        self.fields = []
        for i, (name, default, lo, hi, digits) in enumerate(FIELDS):
            w = QDoubleSpinBox() if digits else QSpinBox()
            if digits:
                w.setDecimals(digits)
            w.setRange(lo, hi)
            v = data.get(name, default)
            if i == 9:
                # Earlier versions applied this angle with the opposite sign.
                w.setSingleStep(90)
                if data.get("HA convention") != 2 or v not in (-90, 90):
                    v = 0
            w.setValue(
                v
                if isinstance(v, (float, int) if digits else int) and lo <= v <= hi
                else default
            )
            if i in (5, 6):
                w.setSingleStep(2)
            groups[0 if i < 3 or i == 9 else 1].addRow(name, w)
            self.fields.append(w)
        groups[0].addRow(
            label(
                "Home = counterweight down, DEC +90°.\nFrom home, jog DEC −. If the tube points farther east,\nuse −90°. For west use +90°. Zero means unverified."
            )
        )
        box.addWidget(
            label(
                "Disconnect to edit. Directions must be −1 or +1. Travel is measured from home. Save settings to keep your limits.\nThe original gearing is a starting estimate. Verify both axes before fitting the camera."
            )
        )
        self.roll = QSpinBox()
        self.roll.setRange(-180, 180)
        self.roll.setSuffix("°")
        self.roll.setValue(
            int(data.get("Camera rotation", 0))
            if isinstance(data.get("Camera rotation"), int)
            else 0
        )
        groups[0].addRow("Camera rotation", self.roll)
        self.map.roll = self.roll.value()
        self.roll.valueChanged.connect(lambda value: self.overlay("roll", value))
        for field in self.fields[:3]:
            field.valueChanged.connect(self.refresh)
        box.addWidget(
            label(
                "Map • Amber = Polaris     Green = mount estimate     Red = target     Orange = slew     Purple = tracking     Cyan = camera frame"
            )
        )
        box.addWidget(
            label(
                "The green crosshair uses pulse counts. Verify alignment after any slip or motor release. Camera rotation is relative to the mount."
            )
        )
        box.addWidget(button("Save settings", self.save))
        self.reset_sync()

    def save(self):
        if self.fields[-1].value() not in (-90, 0, 90):
            self.note.setText("Use −90° for east, +90° for west or 0 for unverified.")
            return
        if 0 in self.config()[2:4]:
            self.note.setText("Choose −1 or +1 for each direction.")
            return
        try:
            SETTINGS.write_text(
                json.dumps(
                    {f[0]: w.value() for f, w in zip(FIELDS, self.fields)}
                    | {"Camera rotation": self.roll.value(), "HA convention": 2},
                    indent=2,
                )
            )
            self.note.setText("Settings saved on this laptop.")
        except (ValueError, OSError) as e:
            self.note.setText(str(e))

    def config(self):
        return tuple(w.value() for w in self.fields[3:9])

    def reset_sync(self):
        self.offset = (self.fields[-1].value(), 0)

    def filter_targets(self, query):
        names = matches(query)
        self.target.blockSignals(True)
        self.target.clear()
        self.target.addItems(names)
        self.target.blockSignals(False)
        self.select(self.target.currentText())

    def overlay(self, key, value):
        setattr(self.map, key, value)
        self.map.invalidate()

    def pick(self, name):
        if self.state in ("TRACK", "SLEW") or time.monotonic() < self.pending:
            return
        self.search.clear()
        if self.target.findText(name) < 0:
            self.target.addItem(name)
        self.target.setCurrentText(name)
        self.note.setText("Selected " + name + ". Use Go to target to move.")

    def reset_fault(self):
        if self.confirm(
            "Verify motion has stopped and the mount is secure. Clear fault and register home again?"
        ):
            self.send("RESET")

    def ports(self):
        self.port.clear()
        self.port.addItems(["Simulation", "Wi-Fi"])

    def session_context(self):
        # Store only display metadata on the board. The actual pulse counter
        # and deadline are independent of this description and laptop time.
        name = self.target.currentText()
        custom = [self.ra.text(), self.dec.text()] if name == "Custom ICRS" else []
        params = [
            [w.value() for w in self.fields],
            list(self.offset),
            self.side.currentIndex(),
            self.focal.value(),
            self.roll.value(),
            name,
            custom,
        ]

        def encode():
            return base64.urlsafe_b64encode(
                json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode()
            ).decode("ascii")

        token = encode()
        if len(token) > 384:
            params[5:] = ["", []]
            token = encode()
        return token

    def restore_context(self):
        fields, offset, side, focal, roll, name, custom = json.loads(
            base64.b64decode(self.link.chart, altchars=b"-_", validate=True)
        )
        if (
            len(fields) != len(FIELDS)
            or len(offset) != 2
            or side not in (0, 1)
            or not isinstance(name, str)
            or not isinstance(custom, list)
            or not all(isinstance(v, str) for v in custom)
            or not all(
                type(v) in (float, int) and math.isfinite(v) and abs(v) <= 720
                for v in offset
            )
            or any(
                type(v) not in ((float, int) if spec[4] else (int,))
                or not spec[2] <= v <= spec[3]
                for spec, v in zip(FIELDS, fields)
            )
            or not fields[5]
            or not fields[6]
            or type(focal) != int
            or type(roll) != int
        ):
            raise ValueError("Invalid session description")
        self.site_conflict = tuple(fields[:3]) != getattr(self,"local_site",tuple(fields[:3]))
        for field, v in zip(self.fields, fields):
            field.blockSignals(True)
            field.setValue(v)
            field.blockSignals(False)
        self.offset = tuple(offset)
        self.side.setCurrentIndex(int(side))
        self.focal.setValue(focal)
        self.roll.setValue(roll)
        self.search.clear()
        if name not in CATALOG:
            name = "Custom ICRS"
        if self.target.findText(name) < 0:
            self.target.addItem(name)
        self.target.setCurrentText(name)
        self.select(name)
        if name == "Custom ICRS" and len(custom) == 2:
            self.ra.setText(custom[0])
            self.dec.setText(custom[1])

    def connect_mount(self):
        if self.link:
            self.drop(
                "Disconnected. An active sidereal session continues on the controller."
            )
            return
        if self.fields[-1].value() not in (-90, 0, 90):
            self.note.setText("Use −90° for east, +90° for west or 0 for unverified.")
            return
        if 0 in self.config()[2:4]:
            self.note.setText("Set both directions to −1 or +1 in Setup.")
            return
        try:
            if self.port.currentIndex():
                self.link = TCP(self.ip.text())
            else:
                if self.demo is None:
                    self.demo = Demo()
                self.link = self.demo
            self.context_ok = True
            self.sent_goal = None
            self.local_site = tuple(f.value() for f in self.fields[:3])
            self.site_conflict = False
            self.state = "CONNECTING"
            self.reset_sync()
            self.note.setText("Reading controller status…")
            self.tick()
            self.refresh()
        except (ValueError, OSError) as e:
            self.drop(str(e))

    def drop(self, msg):
        self.polar.invalidate()
        if getattr(self,"site_conflict",False):
            self.site_conflict=False
            for field,value in zip(self.fields,self.local_site):
                field.setValue(value)
        if self.link:
            try:
                self.link.close()
            except OSError:
                pass
        if self.state == "TRACK":
            msg = "Detached. Tracking may still be running. Reconnect to check the timer or stop."
        self.link = None
        self.state = "OFFLINE"
        self.refresh()
        self.note.setText(msg)
        self.pending = 0
        self.tick()

    def closeEvent(self, event):
        self.polar.close_windows()
        self.map.timer.stop()
        self.map.pool.shutdown(wait=False, cancel_futures=True)
        self.drop("Closed")
        event.accept()

    def send(self, cmd):
        if not self.link:
            return
        try:
            if isinstance(self.link, TCP):
                if self.state in ("CONNECTING", "RECONNECTING") and cmd != "ESTOP":
                    return
                if cmd in ("H", "SYNC") or cmd.startswith(("HOME ", "G ", "J ")):
                    cmd += "|" + self.session_context()
            self.link.send(cmd)
            if not cmd.startswith("BEEP "):
                self.pending = time.monotonic() + 0.45
            self.tick()
        except OSError:
            if isinstance(self.link, TCP):
                self.link.retry()
                self.tick()
                self.note.setText("Command unconfirmed. Verify motion. No automatic resend.")
        except ValueError as e:
            self.drop(str(e))

    def tick(self):
        if self.link:
            try:
                reply = self.link.poll()
                if not reply and getattr(self.link, "reconnecting", False):
                    if self.state != "RECONNECTING":
                        self.state = "RECONNECTING"
                        self.note.setText("Waiting for fresh R4 status. Tracking may continue.")
                if reply:
                    previous = self.state
                    self.state, *self.pos = reply
                    if previous != self.state:
                        restoring = previous in ("CONNECTING", "RECONNECTING")
                        if restoring and (
                            (isinstance(self.link, TCP) and self.state in ("IDLE", "SLEW"))
                            or self.state in ("TRACK", "DONE", "STOPPED", "LIMIT")
                        ):
                            try:
                                self.restore_context()
                                self.context_ok = True
                                self.note.setText("Controller position and alignment restored.")
                            except (
                                ValueError,
                                TypeError,
                                KeyError,
                                OverflowError,
                                RecursionError,
                            ):
                                self.context_ok = False
                        if self.state == "TRACK":
                            self.minutes.setValue(self.link.total // 60)
                            self.note.setText(
                                "Autonomous tracking. Disconnect leaves tracking running. Use Stop tracking to end it."
                            )
                        if self.state == "IDLE":
                            if previous in ("SLEW", "TRACK") and not any(self.pos):
                                self.note.setText("At registered home by step count. Verify the physical marks.")
                        if not self.context_ok:
                            self.note.setText(
                                "Chart context unavailable. Stop remains available. Re-home before moving."
                            )
                        self.refresh()
                        if self.state == "HOME_REQUIRED":
                            self.note.setText(
                                "Register mechanical home before movement."
                            )
                        if self.state in (
                            "ESTOP",
                            "LINK_LOST",
                            "DRIVER",
                            "TIMER",
                        ):
                            self.note.setText(
                                {
                                    "ESTOP": "Emergency stop latched. Secure the mount, clear the fault and re-home.",
                                    "LINK_LOST": "Heartbeat lost. Verify position before clearing.",
                                    "DRIVER": "Driver configuration failed. Check Power.h and UART wiring.",
                                    "TIMER": "Timer failed. Check firmware.",
                                }[self.state]
                            )
                        if self.state == "STOPPED":
                            self.note.setText("Tracking stopped in place. Click Return home when ready.")
                        if self.state == "DONE":
                            self.note.setText(
                                "Session complete. Click Return home when ready."
                            )
                        if self.state == "LIMIT":
                            self.note.setText(
                                "RA travel limit reached. Motion stopped."
                            )
            except (OSError, ValueError) as e:
                self.drop(str(e))
                return
        connected = bool(self.link)
        waiting = self.state in ("CONNECTING", "RECONNECTING")
        active = self.state in ("TRACK", "SLEW")
        fault = self.state in ("ESTOP", "DRIVER", "TIMER", "LINK_LOST")
        power_text = self.link.info if connected else "SkyMount   ·   TCP 5000"
        if isinstance(self.link, TCP) and " V" in power_text:
            voltage, _, driver = power_text.partition("   ·   ")
            percent = self.link.battery_percent
            charge = "—%" if percent is None else f"{percent}%"
            battery = f"Battery {escape(voltage)} ({charge})"
            if self.link.battery_low:
                battery = f'<b style="color:#b00020">{battery}</b>'
            power_text = f"<span>{battery} &nbsp;·&nbsp; {escape(driver)}</span>"
        self.power.setText(power_text)
        warning = getattr(self.link, "warning", "")
        self.warning.setVisible(bool(warning))
        self.warning.setText(warning + "   •   Check the pack. No automatic battery cutoff." if warning else "")
        self.link_status.setText(
            "RECONNECTING" if self.state == "RECONNECTING" else "Connected"
            if connected and not waiting
            else "Connecting…" if connected else "Offline"
        )
        self.minute_beep.setEnabled(connected and not waiting)
        self.minute_beep.setChecked(bool(connected and self.link.minute_beep))
        self.recenter.setEnabled(not active)
        self.normal.setVisible(self.state == "TRACK")
        self.track.setVisible(self.state != "TRACK")
        self.normal.setEnabled(self.state == "TRACK" and time.monotonic() > self.pending)
        self.resetbtn.setVisible(fault)
        self.resetbtn.setEnabled(fault and self.state not in ("DRIVER", "TIMER"))
        self.search.setEnabled(not active)
        idle = (
            connected
            and not active
            and not fault
            and not waiting
            and time.monotonic() > self.pending
        )
        ready = idle and self.context_ok and self.state != "HOME_REQUIRED"
        conflict=getattr(self,'site_conflict',False)
        self.polar.update_state(ready and not conflict)
        if conflict:
            self.polar.info.setText("Controller location differs. Verify the site and physical home before using Set home.")
        self.settings.setEnabled(not connected)
        self.port.setEnabled(not connected)
        self.ip.setEnabled(not connected and self.port.currentIndex() == 1)
        self.connect_btn.setText(
            "Detach"
            if self.state == "TRACK"
            else "Disconnect" if connected else "Connect"
        )
        self.home.setEnabled(idle)
        for w in [*self.jogs, self.back, self.track, self.syncbtn,
                  self.manual_ra, self.manual_dec, self.manual_button]:
            w.setEnabled(ready)
        self.goto.setEnabled(ready and self.goal is not None)
        for w in [self.target, self.side, self.ra, self.dec, self.minutes]:
            w.setEnabled(not active)
        self.stopbtn.setEnabled(connected)
        ra, de, _, _, limit, _ = self.config()
        x, y = self.pos
        known = (
            connected
            and self.context_ok
            and not fault
            and self.state not in ("HOME_REQUIRED", "CONNECTING", "RECONNECTING")
        )
        aligned = self.offset[0] != 0
        self.map.mount = (
            (
                x / ra + self.offset[0],
                90 + y / de + self.offset[1],
                self.fields[0].value(),
            )
            if known and aligned
            else None
        )
        end = self.sent_goal if self.state == "SLEW" else self.goal if idle else None
        self.map.destination = (
            (end[0] / ra + self.offset[0], 90 + end[1] / de + self.offset[1])
            if known and aligned and end
            else None
        )
        self.map.update()
        self.axes.setText(
            f"From home   RA {x/ra:+.4f}°   DEC {y/de:+.4f}°"
            if known
            else "RA   —       DEC   —"
        )
        lunar = self.target.currentText()=="Moon"
        self.track.setText("Track Moon" if lunar else "Start tracking")
        remain = self.ra_minutes(x)
        rate = f"{360*ra/DAY:.3f} pulses/s"
        if self.state == "TRACK" and lunar and self.moon is not None:
            remain = self.moon.minutes_left(limit-x/ra)
            rate = "Moon · RA + DEC"
        self.rate.setText(
            f"{rate}   ·   Mount RA limit {remain:.1f} min   ·   Target RA limit {self.target_limit}"
            if known
            else f"Mount RA limit —   ·   Target RA limit {self.target_limit}"
        )
        extra = ""
        if self.state == "TRACK" and self.link:
            mins, seconds = divmod(self.link.remaining, 60)
            extra = f"   {mins//60:02}:{mins%60:02}:{seconds:02} left"
        self.status.setText(
            self.port.currentText() + "   /   " + self.state.replace("_", " ") + extra
        )


    def select(self, name):
        kind, mag = DETAILS.get(name, ("ICRS" if name else "No results", ""))
        self.description.setText(kind + ("   ·   V magnitude " + mag if mag else ""))
        self.target.setToolTip(name)
        for field, value in zip((self.ra, self.dec), CATALOG.get(name, ("", ""))):
            field.setReadOnly(name != "Custom ICRS")
            field.blockSignals(True)
            field.setText(value)
            field.blockSignals(False)
        self.refresh()

    def observe(self):
        if self.target.currentText() == "Moon":
            return Moon(tuple(w.value() for w in self.fields[:3])).at()
        return observe(
            self.ra.text(), self.dec.text(), *(w.value() for w in self.fields[:3])
        )

    def ra_minutes(self, steps):
        ra, _, _, _, limit, _ = self.config()
        return max(0, limit * ra - steps) * DAY / (360 * ra * 60)

    def target_minutes(self, steps, delay):
        if self.moon is None:
            return self.ra_minutes(steps)
        ra, _, _, _, limit, _ = self.config()
        return self.moon.minutes_left(limit-steps/ra, delay)

    def refresh(self, *args):
        self.goal = None
        self.target_limit = "—"
        self.map.set_site(tuple(w.value() for w in self.fields[:3]))
        self.map.target = None
        self.map.update()
        lunar = self.target.currentText() == "Moon"
        self.moon = None
        try:
            body = Moon(self.map.site)
            data = body.at()
            self.map.set_moon(data[2:], body.path() if lunar and data[2]>=0 else [])
            if lunar:
                self.moon = body
        except Exception:
            self.map.set_moon(None, [])
        try:
            if lunar:
                if self.moon is None:
                    self.skydata.setText("Moon position unavailable")
                    self.preview.setText("Check the clock and observing site.")
                    return
                sky = data
                for field, value in zip((self.ra, self.dec), body.labels()):
                    field.blockSignals(True)
                    field.setText(value)
                    field.blockSignals(False)
            else:
                sky = self.observe()
            h, d, alt, az = sky
            title = self.target.currentText().split("  ")[0].strip()
            self.map.target = (alt, az, title or "Target", h, d)
            self.skydata.setText(f"Alt {alt:.1f}°   Az {az:.1f}°   HA {h:+.1f}°")
        except Exception:
            self.skydata.setText("Enter RA in hours and DEC in degrees")
            self.preview.setText("Example   05:35:17.3   /   -05:23:28")
            return
        if self.state not in ("IDLE", "STOPPED", "DONE", "LIMIT", "TRACK", "SLEW"):
            # Planning only. Never assign a GoTo goal from an assumed position.
            home_ha = self.fields[-1].value()
            if self.state in ("OFFLINE", "HOME_REQUIRED") and home_ha in (-90, 90):
                try:
                    a, _, dt = plan((0, 0), sky, self.side.currentText(),
                                   (home_ha, 0), self.config(), self.moon)
                    self.target_limit = f"{self.target_minutes(a, dt):.1f} min (from home)"
                except ValueError:
                    pass
            self.preview.setText("Moon below 1° minimum altitude." if lunar and alt < 1
                                 else "Set home to preview the move.")
            return
        if self.offset[0] == 0:
            self.preview.setText("GoTo needs a verified home HA (±90°) in Setup or a star sync.")
            return
        try:
            a, b, dt = plan(
                self.pos, sky, self.side.currentText(), self.offset, self.config(), self.moon
            )
            ra, de = self.config()[:2]
            self.preview.setText(
                f"Move RA {(a-self.pos[0])/ra:+.2f}°   ·   DEC {(b-self.pos[1])/de:+.2f}°\nApprox. {dt:.0f} s at hardware speed"
            )
            self.goal = a, b
            self.arrival_delay = dt
            if lunar:
                available = body.available(dt, self.side.currentText(), self.goal, self.config())
                self.preview.setText(
                    f"Move RA {(a-self.pos[0])/ra:+.2f}°   ·   DEC {(b-self.pos[1])/de:+.2f}°\n"
                    f"Slew ~{dt:.0f} s   ·   Moon tracking up to {available} min"
                )
            if self.context_ok:
                # The planner already accounts for sidereal motion during the slew.
                self.target_limit = f"{self.target_minutes(a, dt):.1f} min"
        except ValueError as e:
            other = "B" if self.side.currentText() == "A" else "A"
            try:
                plan(self.pos, sky, other, self.offset, self.config(), self.moon)
            except ValueError:
                self.preview.setText(str(e))
            else:
                self.preview.setText(f"Check clearance and select side {other} to preview an in-range move.")

    def confirm(self, text):
        return (
            isinstance(self.link, Demo)
            or QMessageBox.question(
                self,
                "Confirm mount action",
                text,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        )

    def set_home(self):
        if self.confirm(
            "Is the counterweight down and DEC at +90°?\nCheck clearance and driver directions. This registers the current pose and resets sync."
        ):
            self.polar.invalidate()
            if getattr(self,"site_conflict",False):
                for field,value in zip(self.fields,self.local_site):
                    field.setValue(value)
                self.site_conflict=False
            self.reset_sync()
            self.note.setText(
                "Check direction with small jogs. Center a known star before syncing."
            )
            self.context_ok = True
            self.send("HOME " + " ".join(map(str, self.config())))
            self.refresh()

    def move(self, a, b, op="G"):
        ra, de, _, _, lr, ld = self.config()
        if (
            abs(a) > lr * ra
            or abs(b) > ld * de
            or abs(a - self.pos[0]) > 180 * ra
            or abs(b - self.pos[1]) > 180 * de
        ):
            self.note.setText("Move exceeds travel limits.")
            return
        self.note.setText(
            "Watch clearance. After arrival, check framing and start tracking separately."
        )
        self.sent_goal = (a, b)
        self.send("H" if op == "H" else f"{op} {a} {b}")

    def go(self):
        self.refresh()
        if self.goal and self.confirm(
            self.preview.text() + ("\nKeep the telescope away from the Sun throughout the slew."
                                   if self.target.currentText() == "Moon" else "")
            + "\nIs the full path clear?"
        ):
            self.refresh()
            if self.goal:
                self.move(*self.goal)

    def manual_slew(self):
        if not self.manual_button.isEnabled():
            return
        ra, de, _, _, lr, ld = self.config()
        try:
            a, b = (float(field.text().strip().replace("−", "-").replace(",", "."))
                    for field in (self.manual_ra, self.manual_dec))
        except ValueError:
            self.note.setText("Enter both positions in degrees, for example RA 45 and DEC −30.")
            return
        if not (-lr <= a <= lr and -ld <= b <= ld):
            self.note.setText(f"Outside travel limits. RA ±{lr}°, DEC ±{ld}° from home.")
            return
        x, y = round(a * ra), round(b * de)
        if (x, y) == tuple(self.pos):
            self.note.setText("Already at the requested position.")
            return
        if abs(x - self.pos[0]) > 180 * ra or abs(y - self.pos[1]) > 180 * de:
            self.note.setText("Single move exceeds 180°. Return home first.")
            return
        link = self.link
        if self.confirm(
            f"Slew to RA {x/ra:+.4f}°, DEC {y/de:+.4f}° from home?\n"
            f"Move RA {(x-self.pos[0])/ra:+.4f}°, DEC {(y-self.pos[1])/de:+.4f}°.\n"
            "Is the full path clear?"
        ) and self.link is link and self.manual_button.isEnabled():
            self.move(x, y)

    def jog(self, i):
        p = list(self.pos)
        k = i // 2
        p[k] += (-1 if i % 2 == 0 else 1) * max(
            1, round(float(self.step.currentText()) * self.config()[k])
        )
        self.move(*p, op="J")

    def sync(self):
        if not self.confirm(
            "Is the selected object centered on the indicated mount side?"
        ):
            return
        try:
            h, d, alt, _ = self.observe()
            if not alt >= 1:
                raise ValueError()
            a, b = pose(h, d, self.side.currentText())
            ra, de = self.config()[:2]
            offset = wrap(a - self.pos[0] / ra), b - self.pos[1] / de
            if abs(abs(offset[0])-90) > 15 or abs(offset[1]) > 15:
                self.note.setText("Large sync correction. Check home, mount side, motor signs and scale.")
                return
            self.offset = offset
            self.note.setText(
                f"Session sync applied. RA offset {self.offset[0]:+.3f}°   DEC offset {self.offset[1]:+.3f}°"
            )
            if isinstance(self.link, TCP):
                self.send("SYNC")
            self.refresh()
        except (ValueError, TypeError):
            self.note.setText("Select a valid object above 1° altitude.")

    def start(self):
        if not self.track.isEnabled() or self.state in ("SLEW", "TRACK"):
            return
        lunar = self.target.currentText() == "Moon"
        recenter = self.recenter.isChecked()
        minutes = self.minutes.value()
        cfg = self.config()
        ra, de, _, _, limit, _ = cfg
        origin = tuple(self.pos)
        delay = 0.0
        if recenter or lunar:
            # Recompute after the user's wait, including motion during correction.
            self.refresh()
            if self.goal is None:
                self.note.setText(self.preview.text() or "No valid target for recentering.")
                return
            a, b = self.goal
            if abs(a-origin[0]) > 4*ra or abs(b-origin[1]) > 4*de:
                self.note.setText("More than 4° from target. Use Go to target first.")
                return
            if recenter:
                origin = self.goal
                delay = self.arrival_delay

        if lunar:
            try:
                cmd = self.moon.command(minutes, self.side.currentText(), origin,
                                        cfg, self.session_context(), delay)
            except ValueError as exc:
                self.note.setText(str(exc))
                return
        else:
            if origin[0] + minutes * 60 * 360 * ra / DAY > limit * ra:
                self.note.setText("Session exceeds RA travel. Shorten it or reposition.")
                return
            cmd = f"T {minutes} {self.session_context()}"

        if recenter and origin != tuple(self.pos):
            self.sent_goal = origin
            cmd = f"C {origin[0]} {origin[1]} {cmd}"
            self.note.setText("Recentering. Stay connected until TRACK appears.")
        else:
            self.note.setText("Requesting tracking. Wait for TRACK before disconnecting.")
        self.send(cmd)

    def stop_tracking(self):
        if self.state == "TRACK":
            self.note.setText("Stop requested. Wait for confirmation.")
            self.send("STOP")

    def stop(self):
        self.note.setText(
            "Stop requested. Verify motion has stopped before approaching."
        )
        self.send("ESTOP")


if __name__ == "__main__":
    app = QApplication([])
    app.setStyle("Windows")
    app.setStyleSheet(STYLE)
    window = Window()
    window.show()
    app.exec()
