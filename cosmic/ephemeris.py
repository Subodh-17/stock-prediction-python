"""Geocentric positions of the Sun, Moon and planets on the tropical zodiac.

Computed with astronomy-engine (MIT licence, pure Python, no data files or network). Longitudes are apparent, on the true
ecliptic and equinox of date. Checked against NASA JPL Horizons in tests/test_v25_cosmic.py (within 0.01 degrees).
"""
from __future__ import annotations

import math
import threading
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import json_store

try:
    import astronomy
except ImportError:          # an entertainment feature must never stop the workstation from starting
    astronomy = None

SIGNS = ("Aries", "Taurus", "Gemini", "Cancer", "Leo", "Virgo", "Libra", "Scorpio", "Sagittarius", "Capricorn", "Aquarius",
         "Pisces")
BODIES = ("Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto")
ASPECTS = {"conjunction": 0, "sextile": 60, "square": 90, "trine": 120, "opposition": 180}
PHASES = ("New Moon", "Waxing Crescent", "First Quarter", "Waxing Gibbous", "Full Moon", "Waning Gibbous", "Last Quarter",
          "Waning Crescent")

# astronomy-engine fills its shared Pluto table after publishing it, so two threads must not compute at once.
_ENGINE_LOCK = threading.Lock()


class Unavailable(json_store.StoreError):
    status, code = 503, "ephemeris_unavailable"


def _time(when: datetime):
    if astronomy is None:
        raise Unavailable("Planet positions are unavailable: the astronomy-engine package is not installed on this server.")
    u = when.astimezone(timezone.utc)
    return astronomy.Time.Make(u.year, u.month, u.day, u.hour, u.minute, u.second + u.microsecond / 1e6)


def longitude(body: str, when: datetime) -> float:
    t = _time(when)
    if body == "Sun":
        return astronomy.SunPosition(t).elon % 360
    if body == "Moon":
        return astronomy.EclipticGeoMoon(t).lon % 360
    with _ENGINE_LOCK:
        vector = astronomy.GeoVector(astronomy.Body[body], t, True)
    return astronomy.SphereFromVector(astronomy.RotateVector(astronomy.Rotation_EQJ_ECT(t), vector)).lon % 360


def separation(a: float, b: float) -> float:
    """Shortest angle between two longitudes, 0 to 180."""
    return abs((a - b + 180) % 360 - 180)


def sign_of(lon: float) -> str:
    return SIGNS[int(lon % 360 // 30)]


def degree_in_sign(lon: float) -> float:
    return math.floor(lon % 30 * 10) / 10          # floor, so 29.97 is never shown as 30.0 of the same sign


@lru_cache(maxsize=64)
def _positions(when: datetime) -> tuple:
    half = timedelta(hours=12)
    out = []
    for body in BODIES:
        lon = longitude(body, when)
        speed = (longitude(body, when + half) - longitude(body, when - half) + 180) % 360 - 180      # degrees per day
        out.append((body, lon, speed < 0))
    return tuple(out)


def positions(when: datetime) -> list:
    return [{"body": b, "longitude": round(lon, 3), "sign": sign_of(lon), "degree": degree_in_sign(lon), "retrograde": retro}
            for b, lon, retro in _positions(when)]


def closest_aspect(a: float, b: float, orb: float):
    """(name, distance from exact) if two longitudes form an aspect within `orb` degrees, else None."""
    sep = separation(a, b)
    name, off = min(((n, abs(sep - angle)) for n, angle in ASPECTS.items()), key=lambda x: x[1])
    return (name, round(off, 2)) if off <= orb else None


def aspects(when: datetime, orb: float = 3.0) -> list:
    pos, out = _positions(when), []
    for i, (a, lon_a, _) in enumerate(pos):
        for b, lon_b, _ in pos[i + 1:]:
            hit = closest_aspect(lon_a, lon_b, orb)
            if hit:
                out.append({"a": a, "b": b, "aspect": hit[0], "orb": hit[1]})
    return sorted(out, key=lambda x: x["orb"])


def moon_phase(when: datetime) -> dict:
    elongation = (longitude("Moon", when) - longitude("Sun", when)) % 360
    return {"name": PHASES[int((elongation + 22.5) % 360 // 45)], "elongation": round(elongation, 1),
            "illuminated_pct": round((1 - math.cos(math.radians(elongation))) * 50)}


def ascendant(when: datetime, latitude: float, east_longitude: float) -> float:
    """Longitude of the ecliptic point rising on the eastern horizon."""
    t = _time(when)
    ramc = math.radians((astronomy.SiderealTime(t) * 15 + east_longitude) % 360)
    centuries = (when - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)).total_seconds() / 86400 / 36525
    tilt = math.radians(23.4392911 - 0.0130042 * centuries)
    return math.degrees(math.atan2(math.cos(ramc), -(math.sin(ramc) * math.cos(tilt)
                                                     + math.tan(math.radians(latitude)) * math.sin(tilt)))) % 360
