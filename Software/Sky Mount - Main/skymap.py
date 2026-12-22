"""Offline zenith chart. Directions follow the view looking up, east on the left."""

import json
import math
from functools import lru_cache
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import numpy as np
from astropy.coordinates import SkyCoord, AltAz, EarthLocation
from astropy.time import Time
import astropy.units as u
from PySide6.QtCore import Qt, QPointF, QRectF, QTimer, Signal
from PySide6.QtGui import (
    QPainter,
    QPainterPath,
    QTransform,
    QPen,
    QColor,
    QPixmap,
    QFont,
    QPolygonF,
)
from PySide6.QtWidgets import QWidget, QToolTip
from sky import CATALOG, DETAILS

GOLD = "#ffbd43"
RED = "#ff565d"
GREEN = "#68ff86"
CYAN = "#70efff"
NIGHT = "#070f20"


def project(alt, az):
    radius = 1 - alt / 90
    angle = math.radians(az)
    return QPointF(-radius * math.sin(angle), -radius * math.cos(angle))


def horizontal(vector):
    east, north, up = vector
    return (
        math.degrees(math.atan2(up, math.hypot(east, north))),
        math.degrees(math.atan2(east, north)) % 360,
    )


def mount_basis(ha, dec, latitude):
    """Boresight and two tangent axes in east/north/up, including pier flip.
    Use unfolded mechanical DEC to avoid an orientation ambiguity at the pole.
    """
    h, d, l = map(math.radians, (ha, dec, latitude))
    sh, ch = math.sin(h), math.cos(h)
    sl, cl = math.sin(l), math.cos(l)
    equator = np.array([-sh, -sl * ch, cl * ch])
    pole = np.array([0, cl, sl])
    east = np.array([ch, -sl * sh, cl * sh])
    return (
        math.cos(d) * equator + math.sin(d) * pole,
        east,
        -math.sin(d) * equator + math.cos(d) * pole,
    )


@lru_cache(maxsize=2)
def tracking_path(ha, dec, latitude):
    """Normalized future sky path from the current hour angle to setting."""
    lat, d = map(math.radians, (latitude, dec))
    # sin(altitude) = base + amplitude * cos(hour angle).
    base = math.sin(lat) * math.sin(d)
    amplitude = math.cos(lat) * math.cos(d)
    if base >= amplitude - 1e-12:
        span = 360.0  # Circumpolar target: one full sidereal revolution.
    elif amplitude <= 1e-12 or base <= -amplitude:
        return QPainterPath()
    else:
        setting = math.degrees(math.acos(-base / amplitude))
        span = max(0.0, setting - ha)
    path = QPainterPath()
    steps = max(1, math.ceil(span * 2))
    for i in range(steps + 1):
        angle = ha + span * i / steps
        alt, az = horizontal(mount_basis(angle, dec, latitude)[0])
        point = project(max(0.0, alt), az)
        if i == 0:
            path.moveTo(point)
        else:
            path.lineTo(point)
    return path


def catalogue():
    data = json.loads(
        Path(__file__).with_name("starfield.json").read_text(encoding="utf-8")
    )
    coords = []
    names = []
    mags = []
    segments = []
    groups = []
    for hip, ra, dec, mag, title in data["stars"]:
        name = title or f"HIP {hip}"
        if name in CATALOG and name not in (
            "Polaris",
            "Capella",
            "Deneb",
            "Altair",
            "Vega",
            "Tania Australis",
        ):
            name += f" (HIP {hip})"
        if name not in CATALOG:
            CATALOG[name] = (f"{(ra%360)/15:.9f}h", f"{dec:.7f}d")
            DETAILS[name] = ("Star", str(mag))
        coords.append((ra, dec))
        names.append(name)
        mags.append(mag)
    n = len(coords)
    for name in DETAILS:
        if name.startswith("M") and name.split()[0][1:].isdigit():
            obj = SkyCoord(*CATALOG[name], unit=(u.hourangle, u.deg))
            coords.append((obj.ra.deg, obj.dec.deg))
            names.append(name)
            mags.append(10)
    for title, lines in data["lines"]:
        start = len(coords)
        for line in lines:
            i = len(coords)
            coords.extend(line)
            segments.extend((k - 1, k) for k in range(i + 1, len(coords)))
        groups.append((title, start, len(coords)))
    ra, dec = np.array(coords).T
    return SkyCoord(ra * u.deg, dec * u.deg), names, np.array(mags), n, segments, groups


STARS, NAMES, MAG, NSTAR, LINES, GROUPS = catalogue()
POLARIS = NAMES.index("Polaris")


def sky_positions(site):
    lat, lon, height = site
    loc = EarthLocation.from_geodetic(lon * u.deg, lat * u.deg, height * u.m)
    h = STARS.transform_to(AltAz(location=loc, obstime=Time.now()))
    radius = 1 - h.alt.deg / 90
    return np.column_stack(
        (-np.sin(h.az.rad) * radius, -np.cos(h.az.rad) * radius, h.alt.deg)
    )


class SkyMap(QWidget):
    selected = Signal(str)

    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self.setMinimumSize(360, 340)
        self.zoom = 1.0
        self.pan = QPointF()
        self.flipped = False
        self.grid = self.fov = True
        self.lines = False
        self.moon = None
        self.moon_path = QPainterPath()
        self.focal = 408
        self.roll = 0
        self.site = None
        self.positions = None
        self.cache = None
        self.target = self.mount = self.destination = None
        self.hits = []
        self.drag = None
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.task = None
        self.due = 0
        self.error = ""
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.work)
        self.timer.start(120)

    def set_site(self, site):
        if site != self.site:
            self.site = site
            self.positions = None
            self.due = 0
            self.invalidate()

    def work(self):
        if self.task and self.task.done():
            if self.request == self.site:
                try:
                    self.positions = self.task.result()
                    self.error = ""
                except Exception as exc:
                    self.error = str(exc)
                    self.positions = None
                self.invalidate()
            self.task = None
        if not self.task and self.site and time.monotonic() >= self.due:
            self.request = self.site
            self.due = time.monotonic() + 10
            self.task = self.pool.submit(sky_positions, self.site)

    def invalidate(self, *args):
        self.cache = None
        self.update()

    def set_flipped(self, checked):
        if self.flipped == checked:
            return
        self.flipped = checked
        # Rotate about the viewport center, retaining the current zoom and focus.
        self.pan = -self.pan
        self.drag = None
        self.hits.clear()
        self.invalidate()

    def reset(self):
        self.zoom = 1.0
        self.pan = QPointF()
        self.invalidate()

    def scale(self):
        self.radius = min(self.width(), self.height()) / 2 - 34
        self.center = QPointF(self.width() / 2, self.height() / 2)
        self.origin = self.center + self.pan * self.radius
        self.size_px = self.radius * self.zoom
        # Reverse both axes for a half turn. Keep radii and text upright.
        self.sky_scale = -self.size_px if self.flipped else self.size_px

    def xy(self, pt):
        return self.origin + pt * self.sky_scale

    def place(self, alt, az):
        return self.xy(project(alt, az))

    def resizeEvent(self, event):
        self.invalidate()

    def wheelEvent(self, event):
        self.scale()
        new = min(40, max(1, self.zoom * 1.35 ** (event.angleDelta().y() / 120)))
        self.pan = (
            event.position()
            - self.center
            - (event.position() - self.origin) * (new / self.zoom)
        ) / self.radius
        self.zoom = new
        self.clamp()

    def clamp(self):
        length = math.hypot(self.pan.x(), self.pan.y())
        if self.zoom == 1:
            self.pan = QPointF()
        elif length > self.zoom:
            self.pan *= self.zoom / length
        self.invalidate()

    def nearest(self, pt):
        if self.moon is not None and self.moon[0] >= 0:
            delta = pt - self.place(*self.moon)
            if math.hypot(delta.x(),delta.y()) <= self.moon_radius()+2:
                return 0, "Moon", 10
        return min(
            (
                (math.hypot(pt.x() - x, pt.y() - y), name, mag)
                for x, y, name, mag in self.hits
                if abs(pt.x() - x) < 9 and abs(pt.y() - y) < 9
            ),
            default=(99, "", 0),
        )

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.drag = (e.position(), self.pan)
            self.moved = False

    def mouseMoveEvent(self, e):
        if self.drag:
            delta = e.position() - self.drag[0]
            if delta.manhattanLength() > 4:
                self.moved = True
            if self.moved and self.zoom > 1:
                self.pan = self.drag[1] + delta / self.radius
                self.clamp()
            return
        dist, name, mag = self.nearest(e.position())
        if dist < 9:
            QToolTip.showText(
                e.globalPosition().toPoint(),
                name + (f"   mag {mag:.2f}" if mag < 9 else ""),
                self,
            )
        else:
            QToolTip.hideText()

    def mouseReleaseEvent(self, e):
        if self.drag and not self.moved and e.button() == Qt.LeftButton:
            dist, name, _ = self.nearest(e.position())
            if dist < 9:
                self.selected.emit(name)
        self.drag = None

    def mouseDoubleClickEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        self.scale()
        self.pan = (self.origin - e.position()) * (max(self.zoom, 3) / self.size_px)
        self.zoom = max(self.zoom, 3)
        self.drag = None
        self.clamp()

    def background(self):
        ratio = self.devicePixelRatioF()
        pix = QPixmap(round(self.width() * ratio), round(self.height() * ratio))
        pix.setDevicePixelRatio(ratio)
        pix.fill(QColor("white"))
        p = QPainter(pix)
        try:
            self.draw_base(p)
        finally:
            p.end()
        self.cache = pix

    def draw_base(self, p):
        p.setRenderHint(QPainter.Antialiasing)
        r = self.size_px
        self.hits = []
        p.setBrush(QColor(NIGHT))
        p.setPen(QPen(QColor("#111b2b"), 1))
        p.drawEllipse(self.origin, r, r)
        p.setBrush(Qt.NoBrush)
        font = QFont("Tahoma")
        font.setPixelSize(11 if self.radius < 245 else 12)
        p.setFont(font)
        if self.grid:
            p.setPen(QPen(QColor("#283851"), 0.8))
            for alt in range(15, 90, 15):
                rad = r * (1 - alt / 90)
                p.drawEllipse(self.origin, rad, rad)
            for az in range(0, 360, 30):
                p.drawLine(self.origin, self.place(0, az))
            p.setPen(QColor("#93a4bd"))
            for alt in range(15, 90, 15):
                p.drawText(self.place(alt, 0) + QPointF(4, -3), str(alt) + "°")
            for az in range(360):
                p.drawLine(
                    self.place(0, az),
                    self.place(
                        (2.3 if az % 10 == 0 else 1.3 if az % 5 == 0 else 0.6)
                        / self.zoom,
                        az,
                    ),
                )
        for az in range(0, 360, 30):
            card = {0: "N", 90: "E", 180: "S", 270: "W"}.get(az)
            if not card and not self.grid:
                continue
            p.setPen(QColor("#111111"))
            q = self.place(-90 * 17 / r, az)
            p.drawText(
                QRectF(q.x() - 29, q.y() - 17, 58, 34),
                Qt.AlignCenter,
                (card + "\n" if card else "") + str(az) + "°",
            )
        if self.positions is None:
            p.setPen(QColor("white"))
            p.drawText(
                self.rect(),
                Qt.AlignCenter,
                "Calculating sky…" if not self.error else "Sky unavailable",
            )
            return
        pos = self.positions
        x = pos[:, 0] * self.sky_scale + self.origin.x()
        y = pos[:, 1] * self.sky_scale + self.origin.y()
        above = pos[:, 2] >= 0
        visible = above & (x >= 0) & (x < self.width()) & (y >= 0) & (y < self.height())
        if self.lines:
            p.setPen(QPen(QColor("#546582"), 0.9))
            for i, j in LINES:
                if above[i] and above[j]:
                    p.drawLine(QPointF(x[i], y[i]), QPointF(x[j], y[j]))
            p.setPen(QColor("#778ba8"))
            for title, i, j in GROUPS:
                if j > i and above[i:j].all():
                    p.drawText(QPointF(x[i:j].mean() + 6, y[i:j].mean() + 13), title)
        p.setPen(Qt.NoPen)
        shades = [
            QColor(c)
            for c in ("#ffffff", "#eef5ff", "#d8e6fa", "#b3c4db", "#8c9cb7", "#687995")
        ]
        occupied = []
        for i in np.flatnonzero(visible[: len(NAMES)]):
            q = QPointF(x[i], y[i])
            m = MAG[i]
            name = NAMES[i]
            if i >= NSTAR:
                if self.zoom < 1.6:
                    continue
                p.setPen(QPen(QColor("#9eafe4"), 1))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(q, 3, 2)
                if self.zoom > 3:
                    p.drawText(q + QPointF(5, -3), name.split()[0])
                p.setPen(Qt.NoPen)
            elif i != POLARIS:
                a = max(0.52, 2.4 - 0.34 * m) * min(1.7, self.zoom**0.23)
                p.setBrush(shades[max(0, min(5, int(m)))])
                p.drawEllipse(q, a, a)
            self.hits.append((x[i], y[i], name, m))
        p.setPen(QColor("#dce7fe"))
        for i in np.argsort(MAG[:NSTAR]):
            if MAG[i] > min(4, 1.55 + math.log(self.zoom)):
                break
            if not visible[i] or i == POLARIS or NAMES[i].startswith("HIP "):
                continue
            box = QRectF(
                x[i] + 5, y[i] - 16, p.fontMetrics().horizontalAdvance(NAMES[i]) + 5, 16
            )
            if any(box.intersects(b) for b in occupied) or not self.rect().contains(
                box.toRect()
            ):
                continue
            if (box.center() - self.origin).manhattanLength() > r * 1.25 or math.hypot(
                box.right() - self.origin.x(),
                max(
                    abs(box.top() - self.origin.y()),
                    abs(box.bottom() - self.origin.y()),
                ),
            ) > r:
                continue
            occupied.append(box)
            p.drawText(box, Qt.AlignLeft | Qt.AlignVCenter, NAMES[i])

    def label_at(self, p, point, text, color, dy):
        font = QFont("Tahoma")
        font.setBold(True)
        font.setPixelSize(12)
        p.setFont(font)
        width = p.fontMetrics().horizontalAdvance(text) + 9
        dx = 10 if point.x() < self.origin.x() else -width - 10
        x = max(0, min(self.width() - width, point.x() + dx))
        y = max(0, min(self.height() - 19, point.y() + dy))
        if not self.rect().contains(point.toPoint()):
            return
        box = QRectF(x, y, width, 18)
        p.fillRect(box, QColor(6, 15, 32, 220))
        p.setPen(QColor(color))
        p.drawText(box, Qt.AlignCenter, text)

    def moon_radius(self):
        return max(6, self.size_px * 0.26/90)

    def set_moon(self, position, path):
        self.moon = position
        self.moon_path = QPainterPath()
        for i, (alt, az) in enumerate(path):
            q = project(alt, az)
            if i:
                self.moon_path.lineTo(q)
            else:
                self.moon_path.moveTo(q)

    def overlays(self, p):
        target = None
        point = None
        if self.target and self.target[0] >= 0:
            target = self.place(*self.target[:2])
            h0, d0 = self.target[3:5]
            path = self.moon_path if self.target[2] == "Moon" else tracking_path(h0, d0, self.site[0])
            transform = QTransform()
            transform.translate(self.origin.x(), self.origin.y())
            transform.scale(self.sky_scale, self.sky_scale)
            p.setPen(QPen(QColor("#c084ff"), 1.9, Qt.SolidLine))
            p.drawPath(transform.map(path))
        if self.mount:
            h, d, lat = self.mount
            axis, right, up = mount_basis(h, d, lat)
            alt, az = horizontal(axis)
            if alt >= 0:
                point = self.place(alt, az)
            if self.destination:
                pen = QPen(QColor("#ff8b29"), 1.8)
                pen.setDashPattern([4.5, 3.0])
                pen.setCapStyle(Qt.FlatCap)
                p.setPen(pen)
                # One path keeps dash spacing consistent across sample points.
                slew = QPainterPath()
                visible = False
                for t in np.linspace(0, 1, 80):
                    hh = h + t * (self.destination[0] - h)
                    dd = d + t * (self.destination[1] - d)
                    a, z = horizontal(mount_basis(hh, dd, lat)[0])
                    if a >= 0:
                        if visible:
                            slew.lineTo(self.place(a, z))
                        else:
                            slew.moveTo(self.place(a, z))
                    visible = a >= 0
                p.drawPath(slew)
            if point is not None and self.fov:
                theta = math.radians(self.roll)
                co = math.cos(theta)
                si = math.sin(theta)
                frame = QPolygonF()
                for a, b in [(-1, -1), (1, -1), (1, 1), (-1, 1)]:
                    u = a * 11.65 / self.focal
                    v = b * 7.75 / self.focal
                    frame.append(
                        self.place(
                            *horizontal(
                                axis
                                + (co * u - si * v) * right
                                + (si * u + co * v) * up
                            )
                        )
                    )
                p.save()
                clip = QPainterPath()
                clip.addEllipse(self.origin, self.size_px, self.size_px)
                p.setClipPath(clip)
                p.setPen(QPen(QColor(CYAN), 1.5))
                p.drawPolygon(frame)
                p.restore()
        lunar = self.target is not None and self.target[2] == "Moon"
        if self.moon is not None and self.moon[0] >= 0:
            q = self.place(*self.moon)
            r = self.moon_radius()
            p.save()
            p.setPen(QPen(QColor("#ffffff"), 1))
            p.setBrush(QColor("#e4e6f0"))
            p.drawEllipse(q, r, r)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#acb5c9"))
            for dx, dy, size in [(-.32,-.25,.25),(.26,.26,.23),(.38,-.29,.14)]:
                p.drawEllipse(q+QPointF(dx*r,dy*r), r*size, r*size)
            p.restore()
            if not lunar:
                self.label_at(p,q,"Moon","#e4e6f0", -r-19)
        if target is not None:
            p.setPen(QPen(QColor(RED), 2))
            radius = self.moon_radius()+3 if lunar else 9
            p.drawEllipse(target, radius, radius)
            self.label_at(p, target, self.target[2], RED, -radius-22)
        if point is not None:
            p.setPen(QPen(QColor(GREEN), 1.6))
            p.drawEllipse(point, 5, 5)
            for vec in (QPointF(1, 0), QPointF(0, 1)):
                for sign in (-1, 1):
                    p.drawLine(point + vec * (sign * 4), point + vec * (sign * 15))
            self.label_at(p, point, "Mount", GREEN, 13)
        if self.positions is not None:
            x, y, a = self.positions[POLARIS]
            if a >= 0:
                q = self.xy(QPointF(x, y))
                p.setPen(QPen(QColor("#fff2be"), 1))
                p.setBrush(QColor(GOLD))
                p.drawEllipse(q, 4.2, 4.2)
                self.label_at(p, q, "Polaris", GOLD, -9)
        p.setPen(QColor("#242424"))
        if self.mount and point is None:
            p.drawText(5, 16, "Mount below horizon")
        if self.target and target is None:
            p.drawText(5, 34, "Target below horizon")

    def paintEvent(self, event):
        self.scale()
        if self.cache is None:
            self.background()
        p = QPainter(self)
        try:
            p.drawPixmap(0, 0, self.cache)
            p.setRenderHint(QPainter.Antialiasing)
            self.overlays(p)
        finally:
            p.end()
