"""Offline sky positions and German equatorial mount geometry."""

import csv
import time
import numpy as np
from functools import lru_cache
from astropy.coordinates import get_body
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


CATALOG["Moon"] = ("", "")
FAVORITES = list(CATALOG)
FAVORITES.insert(1, FAVORITES.pop())
DETAILS = {"Moon": ("Lunar · apparent", "")}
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


def plan(position, sky, side, offsets, cfg, moon=None):
    """Predict arrival HA using the sketch's cruise rate and ramp."""
    ha, dec, alt, _ = sky
    if not alt >= 5:
        raise ValueError("Target below the 5° minimum altitude.")
    x, y = position
    ra, de, _, _, lr, ld = cfg
    delay = 0
    for _ in range(5):
        if moon is not None:
            future = moon.at(delay)
            h, d = pose(*future[:2], side)
        else:
            h, d = pose(ha + delay * 360 / DAY, dec, side)
        a, b = round(wrap(h - offsets[0]) * ra), round((d - offsets[1]) * de)
        n = max(abs(a - x), abs(b - y))
        delay = slew_seconds(n)
    if moon is not None and moon.at(delay)[2] < 5:
        raise ValueError("Moon below 5° at arrival.")
    if abs(a) > lr * ra or abs(b) > ld * de:
        raise ValueError("Outside travel limits. Check side and home angle.")
    if abs(a - x) > 180 * ra or abs(b - y) > 180 * de:
        raise ValueError("Single move exceeds 180°. Return home first.")
    return a, b, delay


@lru_cache(maxsize=2)
def lunar_table(site, hour):
    """Topocentric coordinates, calculated locally once per hour and site."""
    lat, lon, height = site
    loc = EarthLocation.from_geodetic(lon*u.deg, lat*u.deg, height*u.m)
    times = hour*3600 + np.arange(0, 30*3600+1, 120)
    t = Time(times, format="unix")
    body = get_body("moon", t, loc, ephemeris="builtin")
    eq = body.transform_to(HADec(obstime=t, location=loc))
    return times, np.unwrap(eq.ha.rad)*180/np.pi, eq.dec.deg


class Moon:
    def __init__(self, site, now=None):
        self.now = time.time() if now is None else now
        self.site = site
        self.times, self.h, self.d = lunar_table(site, int(self.now//3600))

    def angles(self, seconds):
        t = self.now + np.asarray(seconds)
        return np.interp(t, self.times, self.h), np.interp(t, self.times, self.d)

    def at(self, seconds=0):
        h, d = self.angles(seconds)
        ha, dec, lat = np.radians([h, d, self.site[0]])
        north = np.sin(dec)*np.cos(lat) - np.cos(dec)*np.sin(lat)*np.cos(ha)
        east = -np.cos(dec)*np.sin(ha)
        up = np.sin(dec)*np.sin(lat) + np.cos(dec)*np.cos(lat)*np.cos(ha)
        return wrap(h), d, np.degrees(np.arctan2(up, np.hypot(north, east))), np.degrees(np.arctan2(east, north)) % 360

    def labels(self):
        lst = Time(self.now, format="unix").sidereal_time("apparent", longitude=self.site[1]*u.deg)
        h, d = self.angles(0)
        return f"{((lst.deg-h)%360)/15:.6f}h", f"{d:+.5f}°"

    def path(self):
        t = np.arange(0, 27*3600+1, 120)
        h, d = self.angles(t)
        h, d = np.radians(h), np.radians(d)
        lat = np.radians(self.site[0])
        north = np.sin(d)*np.cos(lat)-np.cos(d)*np.sin(lat)*np.cos(h)
        east = -np.cos(d)*np.sin(h)
        up = np.sin(d)*np.sin(lat)+np.cos(d)*np.cos(lat)*np.cos(h)
        alt = np.degrees(np.arcsin(np.clip(up,-1,1)))
        az = np.degrees(np.arctan2(east,north)) % 360
        below = np.flatnonzero(alt < 0)
        if len(below):
            i = below[0]
            if not i:
                return []
            fraction = alt[i-1]/(alt[i-1]-alt[i])
            az[i] = az[i-1]+fraction*wrap(az[i]-az[i-1])
            alt[i] = 0
            return list(zip(alt[:i+1],az[:i+1]))
        return list(zip(alt,az))

    def minutes_left(self, degrees, delay=0):
        t = np.arange(0, 27*60+1, 2)
        h, _ = self.angles(t*60 + delay)
        return np.interp(degrees, h-h[0], t)

    def available(self, delay, side, pos, cfg):
        """Whole minutes available after arrival, including both mechanical axes."""
        ra, de, _, _, lr, ld = cfg
        seconds = np.arange(0, 720*60+1, 30)
        h, d = self.angles(seconds+delay)
        lat = np.deg2rad(self.site[0])
        up = (np.sin(lat)*np.sin(np.deg2rad(d)) +
              np.cos(lat)*np.cos(np.deg2rad(d))*np.cos(np.deg2rad(h)))
        x = pos[0] + ra*(h-h[0])
        y = pos[1] + de*(d-d[0])*(1 if side == "A" else -1)
        blocked = np.flatnonzero((up < np.sin(np.deg2rad(5))) |
                                 (abs(x)>lr*ra) | (abs(y)>ld*de))
        return max(0, (int(blocked[0])-1)//2) if len(blocked) else 720

    def command(self, minutes, side, pos, cfg, chart, delay=0):
        # Encode relative displacement, preserving the user's framing offset.
        ra, de, _, _, lr, ld = cfg
        seconds = np.arange(minutes*60+1, step=30)
        h, d = self.angles(seconds + delay)
        lat = np.deg2rad(self.site[0])
        up = (np.sin(lat)*np.sin(np.deg2rad(d)) +
              np.cos(lat)*np.cos(np.deg2rad(d))*np.cos(np.deg2rad(h)))
        if np.min(up) < np.sin(np.deg2rad(5)):
            raise ValueError("Moon below 5° during this session. Shorten it or wait.")
        moves = [h-h[0], (d-d[0])*(1 if side == "A" else -1)]
        values = []
        # The R4 expands this compact curve to one pair of step counts per minute.
        x = np.linspace(-1, 1, len(seconds))
        for angles, start, scale, limit in zip(moves, pos, (ra,de), (lr,ld)):
            coeff = np.polynomial.polynomial.polyfit(x, angles, min(10,len(x)-1))
            coeff = np.rint(np.pad(coeff[1:], (0,11-len(coeff)))*1e6).astype(int)
            values.extend(coeff)
            fit = np.polynomial.polynomial.polyval(x, [0,*coeff])/1e6
            fit -= fit[0]
            if np.max(np.abs(fit-angles)) > 0.00015:
                raise ValueError("Lunar fit outside tolerance. Shorten the session.")
            if max(np.max(abs(start+scale*v)) for v in (angles, fit)) > scale*limit:
                raise ValueError("Moon tracking exceeds RA or DEC travel. Shorten the session.")
        return f"L {minutes} {chart} " + ",".join(map(str,values))
