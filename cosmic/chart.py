"""Birth chart from a profile.

A chart is only as good as the birth data. When the time, time zone or place is missing the birth moment is an interval,
not a point, and every value that changes inside that interval is reported as unknown or as the possible signs. Nothing is
filled in with a guess such as "noon".
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from cosmic import ephemeris

POLAR_LIMIT = 66.0           # beyond this some signs never rise, so the usual ascendant is not defined every day
PRECISE_DEGREES = 2.0        # a body that moves less than this inside the interval is precise enough for transits


def birth_interval(profile: dict) -> tuple:
    """(earliest, latest) possible birth moment in UTC. Equal when the moment is known."""
    born = date.fromisoformat(profile["birth_date"])
    if profile["birth_time"]:
        first = last = datetime.combine(born, time.fromisoformat(profile["birth_time"]))
    else:
        first, last = datetime.combine(born, time.min), datetime.combine(born + timedelta(days=1), time.min)
    if profile["timezone"]:
        zone = ZoneInfo(profile["timezone"])          # fold 0 and 1 differ only when clocks went back and the hour repeated
        return (first.replace(tzinfo=zone).astimezone(timezone.utc),
                last.replace(tzinfo=zone, fold=1).astimezone(timezone.utc))
    return (first.replace(tzinfo=timezone(timedelta(hours=14))).astimezone(timezone.utc),
            last.replace(tzinfo=timezone(timedelta(hours=-12))).astimezone(timezone.utc))


def _signs_between(body: str, first: datetime, last: datetime) -> list:
    """Every sign the body is in during the interval, in order (sampled every 6 hours; the Moon needs 2 days per sign)."""
    steps = max(1, int((last - first) / timedelta(hours=6)))
    signs = []
    for i in range(steps + 1):
        s = ephemeris.sign_of(ephemeris.longitude(body, first + (last - first) * i / steps))
        if s not in signs:
            signs.append(s)
    return signs


def build(profile: dict) -> dict:
    first, last = birth_interval(profile)
    exact = first == last
    middle = first + (last - first) / 2
    bodies = []
    for p in ephemeris.positions(middle):
        signs = [p["sign"]] if exact else _signs_between(p["body"], first, last)
        spread = 0.0 if exact else ephemeris.separation(ephemeris.longitude(p["body"], first),
                                                        ephemeris.longitude(p["body"], last))
        precise = spread <= PRECISE_DEGREES
        bodies.append({"body": p["body"], "sign": signs[0] if len(signs) == 1 else None, "possible_signs": signs,
                       "longitude": p["longitude"] if precise else None, "degree": p["degree"] if precise else None,
                       "retrograde": p["retrograde"], "uncertainty_degrees": round(spread, 1)})
    rising, why = None, None
    if profile["latitude"] is None:
        why = "Add the latitude and longitude of your birthplace to calculate your rising sign and houses."
    elif not profile["birth_time"] or not profile["timezone"]:
        why = "Add your birth time and time zone to calculate your rising sign and houses."
    elif not exact:
        why = "The clocks went back that night, so this local time happened twice. The rising sign cannot be calculated."
    elif abs(profile["latitude"]) > POLAR_LIMIT:
        why = "The rising sign is not reliably defined this close to the pole, so it is not calculated."
    else:
        lon = ephemeris.ascendant(first, profile["latitude"], profile["longitude"])
        start = ephemeris.SIGNS.index(ephemeris.sign_of(lon))
        edge = min(lon % 30, 30 - lon % 30)
        rising = {"longitude": round(lon, 2), "sign": ephemeris.sign_of(lon), "degree": ephemeris.degree_in_sign(lon),
                  "near_boundary": edge < 2.5,
                  "houses": [{"house": i + 1, "sign": ephemeris.SIGNS[(start + i) % 12]} for i in range(12)]}
        for b in bodies:
            b["house"] = (ephemeris.SIGNS.index(b["sign"]) - start) % 12 + 1
    return {"exact_moment": exact, "uncertain_hours": round((last - first).total_seconds() / 3600, 1), "bodies": bodies,
            "ascendant": rising, "ascendant_missing": why}
