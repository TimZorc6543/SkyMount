"""SkyMount Polar alignment tab and a local click-through reticle for Sony Remote."""

import math, time
from PySide6.QtCore import Qt, QPointF, QRectF, QRect, QTimer
from PySide6.QtGui import QPainter, QPen, QColor, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QWidget,
    QHBoxLayout,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QGroupBox,
    QComboBox,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QAbstractItemView,
    QCheckBox,
    QApplication,
)
from alignment import pole_pattern, model, locate, fit, project, star
from sky import pose, wrap
from skymap import NAMES, MAG, NSTAR
from connection import TCP


def text(s):
    l = QLabel(s)
    l.setWordWrap(True)
    l.setTextFormat(Qt.PlainText)
    return l


def row(*items):
    r = QHBoxLayout()
    for w in items:
        r.addWidget(w)
    return r


def btn(s, f):
    w = QPushButton(s)
    w.clicked.connect(lambda: f())
    return w


def group(title, col):
    w = QGroupBox(title)
    v = QVBoxLayout(w)
    v.setSpacing(6)
    col.addWidget(w)
    return v


class Reticle(QWidget):
    def __init__(self, owner, floating=False):
        super().__init__()
        self.owner = owner
        self.floating = floating
        if floating:
            self.setWindowFlags(
                Qt.Tool
                | Qt.FramelessWindowHint
                | Qt.WindowStaysOnTopHint
                | Qt.WindowTransparentForInput
                | Qt.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.setAttribute(Qt.WA_ShowWithoutActivating)
        else:
            self.setMinimumSize(335, 225)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.floating:
            p.fillRect(self.rect(), QColor("#101c2c"))
        size = min(self.width(), self.height() * 1.5)
        r = QRectF(
            (self.width() - size) / 2,
            (self.height() - size / 1.5) / 2,
            size,
            size / 1.5,
        )

        def point(x, y):
            return QPointF(r.left() + x * r.width(), r.top() + y * r.height())

        p.setPen(QPen(QColor(220, 240, 255, 140), 1))
        p.drawRect(r.adjusted(1, 1, -1, -1))
        if self.owner.grid.isChecked():
            p.setPen(QPen(QColor(255, 255, 255, 88), 1))
            for i in range(1, 12):
                p.drawLine(point(i / 12, 0), point(i / 12, 1))
            for i in range(1, 8):
                p.drawLine(point(0, i / 8), point(1, i / 8))

        if not self.floating and self.owner.show_goal.isChecked():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#c1dbf8"))
            for x, y, mag in self.owner.pattern:
                if 0 < x < 1 and 0 < y < 1:
                    radius = max(0.85, (10 - mag) * 0.5)
                    p.drawEllipse(point(x, y), radius, radius)
            p.setBrush(Qt.NoBrush)

        def mark(xy, color, radius):
            if xy is None:
                return
            x, y = xy
            if not (0 <= x <= 1 and 0 <= y <= 1):
                return
            pos = point(x, y)
            for ink, width in [("#000000", 4), (color, 1.8)]:
                p.setPen(QPen(QColor(ink), width))
                p.drawEllipse(pos, radius, radius)
                for dx, dy in [(1, 0), (-1, 0), (0, 1), (0, -1)]:
                    p.drawLine(
                        pos + QPointF(dx, dy) * (radius + 2),
                        pos + QPointF(dx, dy) * (radius + 9),
                    )

        mark((0.5, 0.5), "#ffffff", 4)
        if self.owner.show_goal.isChecked():
            if self.owner.predict.isChecked():
                mark(self.owner.estimate, "#53e4ff", 8)
            mark(self.owner.goal, "#ffffff", 12)
        p.end()


class Picker(QWidget):
    def __init__(self, panel, screen):
        super().__init__(
            None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.panel = panel
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setGeometry(screen.geometry())
        self.setCursor(Qt.CrossCursor)
        self.start = None
        self.box = QRect()
        QShortcut(QKeySequence("Escape"), self, activated=self.close)

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 75))
        p.setPen(QPen(Qt.white, 2))
        p.drawText(
            28,
            38,
            "Drag from the top left to the bottom right of the live 3:2 IMAGE only. Exclude bars and controls. Esc cancels.",
        )
        if self.box.isValid():
            p.drawRect(self.box)
        p.end()

    def closeEvent(self, event):
        if not self.panel.closing:
            self.panel.w.show()
            self.panel.w.raise_()
        event.accept()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            self.close()
            return
        self.start = e.position().toPoint()

    def mouseMoveEvent(self, e):
        if self.start is not None:
            self.box = (
                QRect(self.start, e.position().toPoint())
                .normalized()
                .intersected(self.rect())
            )
            self.update()

    def mouseReleaseEvent(self, e):
        if self.start is None:
            return
        self.mouseMoveEvent(e)
        r = self.box
        if (
            r.width() < 200
            or r.height() < 120
            or abs(r.width() / r.height() - 1.5) > 0.015
        ):
            self.panel.message(
                "Selection must be the full 3:2 live picture. Zoom out and try again."
            )
        else:
            self.panel.hud.setGeometry(QRect(self.mapToGlobal(r.topLeft()), r.size()))
            self.panel.hud.show()
        self.close()


class Polar(QWidget):
    def __init__(self, w):
        super().__init__()
        self.w = w
        self.samples = []
        self.params = None
        self.goal = self.estimate = None
        self.picker = None
        self.closing = False
        self.fitted = False
        self.setObjectName("page")
        layout = QHBoxLayout(self)
        cols = []
        for i in range(2):
            box = QScrollArea()
            box.setWidgetResizable(True)
            body = QWidget()
            body.setObjectName("page")
            box.setWidget(body)
            col = QVBoxLayout(body)
            col.setContentsMargins(5, 4, 5, 4)
            cols.append(col)
            layout.addWidget(box, 1)
        l, r = cols
        a = group("1   •   Measure mechanical home", l)
        self.site = text("")
        a.addWidget(self.site)
        a.addWidget(
            text(
                "Start at verified mechanical home with a rough north alignment. Use 3–6 widely separated stars above 15°. Keep the base fixed during measurements."
            )
        )
        self.stars = QComboBox()
        self.stars.addItem("From Tracking", None)
        for name, mag in sorted(zip(NAMES[:NSTAR], MAG[:NSTAR])):
            if mag <= 3 and not name.startswith("HIP ") and name != "Polaris":
                self.stars.addItem(f"{name}   ·   mag {mag:.1f}", name)
        self.stars.activated.connect(self.select)
        self.stars.setToolTip(
            "Choose stars spread east to west and at different declinations. Check altitude before moving."
        )
        self.stars.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.stars.setMinimumContentsLength(18)
        self.side = QComboBox()
        self.side.addItems(["A", "B"])
        self.side.setFixedWidth(55)
        self.side.currentIndexChanged.connect(w.side.setCurrentIndex)
        w.side.currentIndexChanged.connect(self.side.setCurrentIndex)
        self.goto = btn("Go to star", w.go)
        a.addLayout(row(self.stars, QLabel("Side"), self.side, self.goto))
        self.info = text("")
        self.info.setMinimumHeight(40)
        a.addWidget(self.info)
        self.step = QComboBox()
        self.step.addItems([w.step.itemText(i) for i in range(w.step.count())])
        self.step.setCurrentIndex(w.step.currentIndex())
        self.step.currentIndexChanged.connect(w.step.setCurrentIndex)
        w.step.currentIndexChanged.connect(self.step.setCurrentIndex)
        self.jogs = [
            btn(t, lambda i=i: w.jog(i))
            for i, t in enumerate(["RA −", "RA +", "DEC −", "DEC +"])
        ]
        a.addLayout(row(QLabel("Jog °"), self.step, *self.jogs))
        self.record = btn("Record centred star", self.capture)
        self.record.setObjectName("primary")
        self.undo = btn("Undo", self.undo_last)
        self.clear_btn = btn("Clear samples", self.clear)
        a.addLayout(row(self.record, self.undo, self.clear_btn))
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Star", "Side", "ΔRA °", "ΔDEC °", "Fit ′"]
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.setMaximumHeight(122)
        self.table.setMinimumHeight(115)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        a.addWidget(self.table)
        self.fit_text = text("")
        self.fit_text.setMinimumHeight(83)
        self.fit_text.setStyleSheet("background:#e8f1fa;padding:7px;color:#143654")
        a.addWidget(self.fit_text)
        self.refit()
        l.addStretch()
        c = group("2   •   Sony α6700   /   upright 3:2 frame", r)
        self.grid = QCheckBox("Grid")
        self.grid.setChecked(True)
        self.show_goal = QCheckBox("Polaris target")
        self.show_goal.setToolTip(
            "Reference stars in the preview show the final sky pattern, not a live feed."
        )
        self.predict = QCheckBox("Before adjustment")
        self.predict.setToolTip(
            "Cyan is the fitted location BEFORE moving the base. It cannot follow screw adjustments."
        )
        c.addLayout(row(self.grid, self.show_goal, self.predict))
        self.pattern = []
        self.last_pattern = None
        self.canvas = Reticle(self)
        self.hud = Reticle(self, True)
        c.addWidget(self.canvas, 1)
        self.readout = text("")
        c.addWidget(self.readout)
        self.display = QComboBox()
        for i, screen in enumerate(QApplication.screens()):
            self.display.addItem("Display " + str(i + 1), i)
        self.pickbtn = btn("Fit overlay to Remote", self.pick)
        self.pickbtn.setToolTip(
            "Place Sony Remote in view. Drag across its entire 3:2 live picture, excluding black bars."
        )
        c.addLayout(row(self.display, self.pickbtn, btn("Hide overlay", self.hud.hide)))
        self.show_goal.toggled.connect(lambda _: self.draw())
        for check in (self.grid, self.predict, self.show_goal):
            check.toggled.connect(self.repaint_both)
        d = group("3   •   Align the physical RA axis", r)
        self.find = btn("Find Polaris", lambda: self.pole_move(True))
        self.pole = btn("Aim along RA axis", lambda: self.pole_move(False))
        self.apply = btn("Apply home offsets", self.apply_offsets)
        d.addLayout(row(self.find, self.pole))
        d.addWidget(
            text(
                "Find Polaris checks the star first. Then aim along RA, level the camera, and use only the base screws to put Polaris in the larger white ring. Hide cyan once you start adjusting."
            )
        )
        self.instructions = text("")
        self.instructions.setMinimumHeight(48)
        d.addWidget(self.instructions)
        self.back = btn("Return home", lambda: w.move(0, 0, "H"))
        self.reset = btn("Clear Sync", self.reset_offset)
        d.addLayout(row(self.apply, self.reset, self.back))
        r.addStretch()
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.draw)
        self.clock.start(2000)
        self.draw()

    def message(self, s):
        self.w.note.setText(s)

    def select(self, index):
        name = self.stars.itemData(index)
        if name:
            self.w.pick(name)

    def pick(self):
        screens = QApplication.screens()
        if self.display.currentIndex() >= len(screens):
            return
        self.hud.hide()
        if self.picker:
            self.picker.close()
        self.picker = Picker(self, screens[self.display.currentIndex()])
        self.picker.show()
        self.picker.activateWindow()
        self.w.hide()

    def repaint_both(self, *args):
        self.canvas.update()
        self.hud.update()

    def setup(self):
        return tuple(q.value() for q in self.w.fields)

    def position(self):
        return tuple(v / k for v, k in zip(self.w.pos, self.w.config()[:2]))

    def clear(self):
        self.samples.clear()
        self.refit()
        self.predict.setChecked(False)

    def invalidate(self):
        self.clear()
        self.show_goal.setChecked(False)

    def undo_last(self):
        if self.samples:
            self.samples.pop()
        self.refit()

    def refit(self):
        self.params = None
        self.fitted = False
        self.estimate = None
        self.table.setRowCount(len(self.samples))
        errors = []
        self.fit_text.setText(
            "Centre with motor jogs and record immediately while stationary. Each sample uses the current time. No Sync target needed."
        )
        if len(self.samples) >= 2:
            try:
                fields = self.setup()
                self.params, errors = fit(self.samples, fields[0], fields[-1])
                h, d, a, b = self.params
                self.fitted = len(self.samples) >= 3
                self.fit_text.setText(
                    (
                        "Fit ready"
                        if self.fitted
                        else "Provisional • add a third star to check"
                    )
                    + f'   /   RA zero {h:+.3f}°    DEC zero {d:+.3f}°\nBase correction before adjustment • {abs(a):.3f}° {("west" if a>0 else "east")}   /   {abs(b):.3f}° {("down" if b>0 else "up")}\nLargest residual {max(errors):.2f}′   •   Δ columns are measured minus ideal motor angles.'
                )
            except ValueError as exc:
                self.fit_text.setText(str(exc))
        for i, s in enumerate(self.samples):
            for j, value in enumerate(
                [
                    s["name"],
                    s["side"],
                    f"{s['dx']:+.3f}",
                    f"{s['dy']:+.3f}",
                    f"{errors[i]:.2f}" if len(errors) else "—",
                ]
            ):
                item = QTableWidgetItem(value)
                item.setToolTip(
                    f"{s['name']} • {time.strftime('%H:%M:%S', time.localtime(s['stamp']))} • RA {s['x']:.4f} DEC {s['y']:.4f}"
                )
                self.table.setItem(i, j, item)

    def capture(self):
        w = self.w
        name = w.target.currentText()
        stamp = time.time()
        if not self.record.isEnabled():
            return
        if name not in NAMES[:NSTAR] or name == "Polaris":
            return self.message(
                "Select an identified catalogue star other than Polaris."
            )
        if any(s["name"] == name for s in self.samples):
            return self.message("Star already recorded. Use a different star or undo.")
        site = self.setup()[:3]
        home = self.setup()[-1]
        x, y = self.position()
        try:
            v = star(name, site, stamp)
            if v[2] < math.sin(math.radians(15)):
                raise ValueError("Choose a star higher than 15°.")
            side = w.side.currentText()
            from alignment import axes

            a, b, c = axes(site[0]).T @ v
            hh, dd = pose(
                math.degrees(math.atan2(b, a)),
                math.degrees(math.atan2(c, math.hypot(a, b))),
                side,
            )
            dx, dy = wrap(x + home - hh), y - dd
            if abs(dx) > 35 or abs(dy) > 20:
                raise ValueError(
                    "Large discrepancy. Verify star, side, home and clock."
                )
            self.samples.append(
                dict(name=name, side=side, x=x, y=y, dx=dx, dy=dy, stamp=stamp, v=v)
            )
            self.refit()
            self.draw()
            self.message("Recorded " + name + " without changing the existing Sync.")
        except Exception as exc:
            self.message(str(exc))

    def pole_steps(self):
        return 0, round(-self.params[1] * self.w.config()[1])

    def draw(self):
        w = self.w
        site = self.setup()[:3]
        home = self.setup()[-1]
        self.goal = self.estimate = None
        try:
            v = star("Polaris", site, time.time())
            pole = model(0, 0, site[0], home, (0, 0, 0, 0))
            self.goal = project(v, pole, w.focal.value())
            key = (site, w.focal.value(), int(time.time() // 10))
            if key != self.last_pattern and self.show_goal.isChecked():
                self.pattern = pole_pattern(site, time.time(), w.focal.value())
                self.last_pattern = key
            x, y = self.goal
            self.readout.setText(
                f"Polaris goal at axis pose  •  X {6192*x:.0f}   Y {4128*y:.0f} px from top left  •  {w.focal.value()} mm"
                if 0 < x < 1 and 0 < y < 1
                else "Polaris outside the final frame. Use a wider field."
            )
            if self.fitted:
                q = model(*self.position(), site[0], home, self.params)
                self.estimate = project(v, q, w.focal.value())
                a, b = self.estimate
                hint = (
                    "At axis pose. Adjust base screws only."
                    if tuple(w.pos) == self.pole_steps()
                    else "Use Aim along RA axis before adjusting screws."
                )
                self.instructions.setText(
                    hint
                    + f"  Pre-adjustment prediction from centre: {6192*(a-.5):+.0f} px right, {4128*(b-.5):+.0f} px down."
                    if float(v @ q) > 0.98
                    else hint
                )
            else:
                self.instructions.setText(
                    "White ring assumes the camera points along the RA axis. Verify with a fresh star set after adjustment."
                )
        except Exception as exc:
            self.readout.setText(str(exc))
        self.repaint_both()

    def pole_move(self, finder):
        w = self.w
        if not self.fitted or not self.find.isEnabled():
            return
        fields = self.setup()
        try:
            if finder:
                target = locate(
                    star("Polaris", fields[:3], time.time()),
                    fields[0],
                    fields[-1],
                    self.params,
                    w.config(),
                )
            else:
                target = self.pole_steps()
            if self.checked_move(
                target, "Find Polaris" if finder else "Aim along the RA axis"
            ):
                self.show_goal.setChecked(not finder)
                self.predict.setChecked(not finder)
        except ValueError as exc:
            self.message(str(exc))

    def checked_move(self, target, title):
        w = self.w
        cfg = w.config()
        link = w.link
        pos = tuple(w.pos)
        if any(
            abs(t) > k * l or abs(t - u) > 180 * k
            for t, u, k, l in zip(target, pos, cfg[:2], cfg[-2:])
        ):
            raise ValueError(
                "Move outside allowed travel. Return to verified home first."
            )
        if target == pos:
            return True
        if (
            w.confirm(
                f"{title}\nMove RA {(target[0]-pos[0])/cfg[0]:+.2f}°, DEC {(target[1]-pos[1])/cfg[1]:+.2f}°.\nCheck cables, tripod and the full path. Keep away from the Sun. Proceed?"
            )
            and w.link is link
            and tuple(w.pos) == pos
            and self.fitted and self.find.isEnabled()
        ):
            w.move(*target)
            return True
        return False

    def apply_offsets(self):
        w = self.w
        if not self.fitted or not self.apply.isEnabled():
            return
        h, d, _, _ = self.params
        if (
            w.confirm(
                "After mechanical polar adjustment, replace this session’s Sync with the fitted RA and DEC home offsets? Verify alignment again before imaging."
            )
            and self.apply.isEnabled()
            and self.fitted
        ):
            w.offset = (self.setup()[-1] + h, d)
            if isinstance(w.link, TCP):
                w.send("SYNC")
            self.clear()
            self.show_goal.setChecked(False)
            w.refresh()
            self.message(
                "Session offsets applied locally. Start a new set of stars to verify. Set home clears offsets."
            )

    def reset_offset(self):
        w = self.w
        if (
            w.confirm(
                "Restore configured Home HA and zero DEC correction? No movement."
            )
            and self.reset.isEnabled()
        ):
            w.reset_sync()
            if isinstance(w.link, TCP):
                w.send("SYNC")
            w.refresh()
            self.message("Restored local home offsets.")

    def update_state(self, ready):
        w = self.w
        enabled = ready and w.state in ("IDLE", "STOPPED", "DONE", "LIMIT")
        if self.stars.currentData() != w.target.currentText():
            self.stars.setCurrentIndex(0)
        fields = self.setup()
        x, y = self.position()
        self.site.setText(
            f"{fields[0]:.5f}° N   {fields[1]:.5f}° E   {fields[2]} m   •   Home HA {fields[-1]:+d}°   •   Active offsets {w.offset[0]:+.3f}° / {w.offset[1]:+.3f}°"
        )
        self.info.setText(
            f"{w.target.currentText()}   •   {w.skydata.text()}\nRA {x:+.3f}°   DEC {y:+.3f}° from home"
            if ready
            else (
                w.state + "   •   " + w.axes.text()
                if w.state in ("SLEW", "TRACK", "IDLE")
                else f"{w.state}   •   Connect and set home in Tracking before measuring."
            )
        )
        self.goto.setEnabled(
            enabled and w.goal is not None and w.target.currentText() in NAMES[:NSTAR]
        )
        self.goto.setToolTip(w.preview.text())
        self.record.setEnabled(
            enabled
            and abs(fields[-1]) == 90
            and w.target.currentText() in NAMES[:NSTAR]
            and w.target.currentText() != "Polaris"
        )
        for q in [self.back, self.reset, *self.jogs]:
            q.setEnabled(enabled)
        for q in [
            self.stars,
            self.side,
            self.clear_btn,
            self.undo,
            self.step,
        ]:
            q.setEnabled(w.state not in ("SLEW", "TRACK"))
        self.pickbtn.setEnabled(
            w.state not in ("SLEW", "TRACK", "CONNECTING", "RECONNECTING")
        )
        for q in (self.find, self.pole, self.apply):
            q.setEnabled(enabled and self.fitted)
        if w.state in (
            "ESTOP",
            "TIMER",
            "DRIVER",
            "LINK_LOST",
            "HOME_REQUIRED",
            "RECONNECTING",
            "OFFLINE",
        ) and self.samples:
            self.invalidate()

    def close_windows(self):
        self.closing = True
        self.hud.close()
        if self.picker:
            self.picker.close()
