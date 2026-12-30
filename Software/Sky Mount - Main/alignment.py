"""SkyMount calibration geometry. Angles in degrees, vectors east/north/up."""

from math import sin, cos, radians, degrees, atan2, hypot
import numpy as np
from astropy.coordinates import SkyCoord, AltAz, EarthLocation
import astropy.units as u
from astropy.time import Time
from sky import CATALOG, wrap


def axes(lat, az=0, tilt=0):
    # Columns point to HA 0, HA +90 and the pole in the physical mount frame.
    a, b = map(radians, (az, lat + tilt))
    s, c = sin(a), cos(a)
    return np.array(
        [
            [-s * sin(b), -c, s * cos(b)],
            [-c * sin(b), s, c * cos(b)],
            [cos(b), 0, sin(b)],
        ]
    )


def ray(ha, dec):
    h, d = map(radians, (ha, dec))
    return np.array([cos(h) * cos(d), sin(h) * cos(d), sin(d)])


def star(name, site, stamp):
    lat, lon, alt = site
    loc = EarthLocation.from_geodetic(lon * u.deg, lat * u.deg, alt * u.m)
    frame = AltAz(
        obstime=Time(stamp, format="unix"),
        location=loc,
        pressure=(1013.25 * np.exp(-alt / 8434)) * u.hPa,
        temperature=5 * u.deg_C,
    )
    p = SkyCoord(*CATALOG[name], unit=(u.hourangle, u.deg)).transform_to(frame)
    a, b = p.az.rad, p.alt.rad
    return np.array([sin(a) * cos(b), cos(a) * cos(b), sin(b)])


def model(x, y, lat, home, params):
    r, d, a, b = params
    return axes(lat, a, b) @ ray(home + x + r, 90 + y + d)


def fit(samples, lat, home):
    if len(samples) < 2:
        raise ValueError("Record at least two different stars.")

    def residual(params):
        return np.concatenate(
            [model(s["x"], s["y"], lat, home, params) - s["v"] for s in samples]
        )

    # Four small angular corrections. Solve the linearised system directly
    # with NumPy and halve any step that increases the pointing residual.
    params = np.zeros(4)
    increments = np.eye(4) * 1e-5
    for _ in range(30):
        error = residual(params)
        jac = np.column_stack([
            (residual(params + h) - residual(params - h)) / 2e-5
            for h in increments
        ])
        if np.linalg.cond(jac) > 35:
            raise ValueError(
                "Weak geometry. Add a star well separated in hour angle and declination."
            )
        step = np.linalg.lstsq(jac, -error, rcond=None)[0]
        if np.max(abs(step)) < 1e-8:
            break
        for _ in range(20):
            candidate = params + step
            if (np.max(abs(candidate)) < 12 and
                    np.linalg.norm(residual(candidate)) < np.linalg.norm(error)):
                params = candidate
                break
            step *= 0.5
        else:
            raise ValueError("Fit outside range. Check home sign, star IDs, side and time.")
    else:
        raise ValueError("Fit did not converge. Check star IDs and home position.")
    if np.max(abs(params)) > 11.95:
        raise ValueError("Fit outside range. Check home sign, star IDs, side and time.")
    errors = np.degrees(np.linalg.norm(error.reshape(-1, 3), axis=1)) * 60
    if errors.max() > 12:
        raise ValueError(
            "Residual exceeds 12′. Check IDs and centring, undo a bad sample or restart."
        )
    return tuple(map(float, params)), errors


def project(v, center, focal):
    # Camera is level, non-mirrored. Positive screen y points down.
    right = np.cross(center, [0, 0, 1.0])
    right /= np.linalg.norm(right)
    up = np.cross(right, center)
    scale = focal / max(1e-9, float(v @ center))
    return 0.5 + float(v @ right) * scale / 23.3, 0.5 - float(v @ up) * scale / 15.5


def locate(v, lat, home, params, cfg):
    r, d, az, tilt = params
    x, y, z = axes(lat, az, tilt).T @ v
    angle = degrees(atan2(y, x))
    radius = degrees(atan2(hypot(x, y), z))
    ra, de, _, _, lr, ld = cfg
    choices = []
    for h, delta in [(angle, -radius), (angle + 180, radius)]:
        a, b = wrap(h - home - r), delta - d
        if abs(a) <= lr and abs(b) <= ld:
            choices.append((round(a * ra), round(b * de)))
    if not choices:
        raise ValueError("Polaris beyond travel. Adjust the base first.")
    return min(choices, key=lambda p: abs(p[0]))


def pole_pattern(site, stamp, focal):
    """HYG reference stars projected into the final upright view. No camera data."""
    from pathlib import Path
    import json

    records = json.loads(
        Path(__file__).with_name("north.json").read_text(encoding="utf-8")
    )["stars"]
    lat, lon, alt = site
    ra, dec, mag = np.array([r[:3] for r in records]).T
    coords = SkyCoord(ra * u.deg, dec * u.deg)
    loc = EarthLocation.from_geodetic(lon * u.deg, lat * u.deg, alt * u.m)
    frame = AltAz(
        obstime=Time(stamp, format="unix"),
        location=loc,
        pressure=(1013.25 * np.exp(-alt / 8434)) * u.hPa,
        temperature=5 * u.deg_C,
    )
    p = coords.transform_to(frame)
    a, b = p.az.rad, p.alt.rad
    vectors = np.array([np.sin(a) * np.cos(b), np.cos(a) * np.cos(b), np.sin(b)]).T
    pole = axes(lat)[:, 2]
    return [(*project(v, pole, focal), m) for v, m in zip(vectors, mag)]
