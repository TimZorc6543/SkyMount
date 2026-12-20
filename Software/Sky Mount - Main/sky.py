"""Offline sky positions and German equatorial mount geometry."""

import csv
from pathlib import Path
from math import sqrt
from astropy.coordinates import SkyCoord, HADec, AltAz, EarthLocation
from astropy.time import Time
from astropy.utils import iers
import astropy.units as u

iers.conf.auto_download = False
iers.conf.auto_max_age = None
DAY = 86164.0905
CATALOG = {
    "M31   Andromeda Galaxy": ("00h42m44.3s", "+41d16m09s"),
    "M42   Orion Nebula": ("05h35m17.3s", "-05d23m28s"),
    "M45   Pleiades": ("03h47m24s", "+24d07m00s"),
    "Vega": ("18h36m56.34s", "+38d47m01.3s"),
    "Deneb": ("20h41m25.92s", "+45d16m49.2s"),
    "Altair": ("19h50m47.00s", "+08d52m06.0s"),
    "Capella": ("05h16m41.36s", "+45d59m52.8s"),
    "M51   Whirlpool Galaxy": ("13h29m52.7s", "+47d11m43s"),
    "M81   Bode’s Galaxy": ("09h55m33.2s", "+69d03m55s"),
    "M82   Cigar Galaxy": ("09h55m52.2s", "+69d40m47s"),
    "M101   Pinwheel Galaxy": ("14h03m12.6s", "+54d20m57s"),
    "M13   Hercules Cluster": ("16h41m41.2s", "+36d27m36s"),
    "Tania Australis": ("10h22m19.7s", "+41d29m58s"),
    "Polaris": ("02h31m49.09s", "+89d15m50.8s"),
}


FAVORITES = list(CATALOG)
DETAILS = {}
with Path(__file__).with_name("OpenNGC.csv").open(
    encoding="utf-8", newline=""
) as stream:
    for name, ra, dec, kind, mag in csv.reader(stream):
        CATALOG[name] = (ra, dec)
        DETAILS[name] = (kind, mag)


def matches(query):
    key = "".join(query.casefold().split())
    if not key:
        return FAVORITES + ["Custom ICRS"]
    found = [name for name in CATALOG if key in "".join(name.casefold().split())]
    found.sort(key=lambda name: (key not in name.casefold().split(), len(name)))
    return found[:150]


def slew_seconds(n):
    rate, acc = 6600, 1500
    return 2 * sqrt(n / acc) if n < rate * rate / acc else n / rate + rate / acc


def observe(ra, dec, latitude, longitude, height, when=None):
    target = SkyCoord(ra, dec, unit=(u.hourangle, u.deg), frame="icrs")
    site = EarthLocation.from_geodetic(
        longitude * u.deg, latitude * u.deg, height * u.m
    )
    args = dict(location=site, obstime=Time.now() if when is None else when)
    equ = target.transform_to(HADec(**args))
    hor = target.transform_to(AltAz(**args))
    return wrap(equ.ha.deg), equ.dec.deg, hor.alt.deg, hor.az.deg


def wrap(angle):
    return (angle + 180) % 360 - 180


def pose(ha, dec, side):
    # DEC travel is measured from the +90 degree home mark.
    return (ha, dec - 90) if side == "A" else (wrap(ha + 180), 90 - dec)


def plan(position, sky, side, offsets, cfg):
    """Predict arrival HA using the sketch's cruise rate and ramp."""
    ha, dec, alt, _ = sky
    if not alt >= 5:
        raise ValueError("Target below the 5° minimum altitude.")
    x, y = position
    ra, de, _, _, lr, ld = cfg
    delay = 0
    for _ in range(5):
        h, d = pose(ha + delay * 360 / DAY, dec, side)
        a, b = round(wrap(h - offsets[0]) * ra), round((d - offsets[1]) * de)
        n = max(abs(a - x), abs(b - y))
        delay = slew_seconds(n)
    if abs(a) > lr * ra or abs(b) > ld * de:
        raise ValueError("Outside travel limits. Check side and home angle.")
    if abs(a - x) > 180 * ra or abs(b - y) > 180 * de:
        raise ValueError("Single move exceeds 180°. Return home first.")
    return a, b, delay
