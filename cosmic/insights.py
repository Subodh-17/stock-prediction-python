"""Daily and weekly readings, built only from planet positions, the texts and (optionally) the birth profile."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache

from cosmic import chart, ephemeris
from cosmic import interpretation as words

METHOD = {
    "zodiac": "Tropical zodiac, geocentric, apparent positions on the ecliptic of date.",
    "source": "Positions are calculated on this server with astronomy-engine 2 (MIT licence). They agree with NASA JPL "
              "Horizons to within 0.01 degrees on the dates we tested.",
    "houses": "Whole-sign houses, counted from the rising sign.",
    "reading": "Daily and weekly texts follow where the Moon and Sun stand relative to each Sun sign (solar houses). Two "
               "people with the same sign see the same text.",
    "mood": "The mood compares how many easy angles (trine, sextile) and difficult angles (square, opposition) the planets "
            "form, within 3 degrees. It uses no market data.",
    "timezones": "Birth times are converted to UTC with the IANA time zone database. Its records before 1970 are less "
                 "complete for some places.",
    "missing": "If your birth time, time zone or place is missing, whatever depends on it is shown as unknown or as the "
               "possible signs. Nothing is guessed.",
    "suggestions": "Sector cards pair each industry with a traditional planet and a curated list of illustrative tickers. "
                   "Every symbol in the same sector shares the exact same symbolic text and is never ranked. "
                   "No forecasts, confidence scores or market data are used.",
}


def noon(day: date) -> datetime:
    return datetime.combine(day, time(12), timezone.utc)


def _mood(aspects: list) -> dict:
    kinds = [words.tone(a["aspect"]) for a in aspects]
    flowing, tense = kinds.count("flowing"), kinds.count("tense")
    label = "Flowing" if flowing - tense >= 2 else "Tense" if tense - flowing >= 2 else "Mixed"
    return {"label": label, "text": words.MOODS[label], "flowing": flowing, "tense": tense}


def _described(aspects: list) -> list:
    return [{**a, "tone": words.tone(a["aspect"]), "text": words.aspect_sentence(a["a"], a["aspect"], a["b"])} for a in aspects]


@lru_cache(maxsize=64)
def day(day_: date) -> dict:
    when = noon(day_)
    aspects = _described(ephemeris.aspects(when))
    return {"date": day_.isoformat(), "calculated_for": when.isoformat(), "positions": ephemeris.positions(when),
            "moon_phase": ephemeris.moon_phase(when), "aspects": aspects, "mood": _mood(aspects)}


def _sign_reading(sign: str, today: dict) -> dict:
    at = {p["body"]: ephemeris.SIGNS.index(p["sign"]) for p in today["positions"]}
    me = ephemeris.SIGNS.index(sign)
    ruler = words.RULERS[sign]
    ruling = next((a["text"] for a in today["aspects"] if ruler in (a["a"], a["b"])), None)
    return {"sign": sign, "traits": words.SIGN_TRAITS[sign], "ruler": ruler,
            "daily": words.MOON_HOUSE[(at["Moon"] - me) % 12 + 1], "daily_aspect": ruling,
            "weekly": words.SUN_HOUSE[(at["Sun"] - me) % 12 + 1]}


def general(today: date) -> dict:
    """Needs no personal information. Holds the readings for all twelve signs, so choosing a sign tells the server nothing."""
    now = day(today)
    week = []
    for i in range(7):
        d = day(today + timedelta(days=i))
        week.append({"date": d["date"], "moon_sign": next(p["sign"] for p in d["positions"] if p["body"] == "Moon"),
                     "mood": d["mood"]["label"], "flowing": d["mood"]["flowing"], "tense": d["mood"]["tense"]})
    return {**now, "week": week, "signs": [_sign_reading(s, now) for s in ephemeris.SIGNS], "methodology": METHOD}


def personal(profile: dict, today: date) -> dict:
    birth = chart.build(profile)
    now = day(today)
    sun = next(b for b in birth["bodies"] if b["body"] == "Sun")
    transits = []
    for p in now["positions"]:
        for b in birth["bodies"]:
            hit = b["longitude"] is not None and ephemeris.closest_aspect(p["longitude"], b["longitude"], 2.0)
            if hit:
                transits.append({"transiting": p["body"], "natal": b["body"], "aspect": hit[0], "orb": hit[1],
                                 "tone": words.tone(hit[0]),
                                 "text": f"Today's {p['body']} {words.ASPECT_TEXT[hit[0]]} your birth {b['body']} "
                                         f"({words.BODY_THEMES[b['body']]})."})
    sorted_transits = sorted(transits, key=lambda t: t["orb"])[:6]
    active_planets = {t["transiting"] for t in sorted_transits}
    active_sectors = [sector for sector, planet in words.SECTOR_PLANETS.items() if planet in active_planets]
    return {"calculated_for": now["calculated_for"], "chart": birth, "sun_signs": sun["possible_signs"],
            "reading": _sign_reading(sun["sign"], now) if sun["sign"] else None,
            "transits": sorted_transits, "active_sectors": active_sectors}


def symbol_theme(symbol: str, sector, today: date) -> dict:
    """Entertainment for one watchlist symbol. It depends on the sector only, so it cannot rank one stock above another."""
    planet = words.SECTOR_PLANETS.get(sector or "")
    if not planet:
        return {"symbol": symbol, "sector": sector, "planet": None, "text": None}
    p = next(x for x in day(today)["positions"] if x["body"] == planet)
    text = (f"Astrologers link {sector} with {planet}, the symbol of {words.BODY_THEMES[planet]}. {planet} is in {p['sign']}"
            f"{' and appears to move backwards' if p['retrograde'] else ''} today.")
    return {"symbol": symbol, "sector": sector, "planet": planet, "text": text}


def _sector_mood(related: list) -> str:
    if not related:
        return "Quiet"
    tones = [a["tone"] for a in related]
    flowing, tense = tones.count("flowing"), tones.count("tense")
    return "Flowing" if flowing > tense else "Tense" if tense > flowing else "Mixed"


def sector_themes(day_: date) -> dict:
    """Astrology-inspired sector themes and non-ranked illustrative stock suggestions for a single UTC date."""
    now = day(day_)
    by_body = {p["body"]: p for p in now["positions"]}
    sectors = []
    for sector, planet in words.SECTOR_PLANETS.items():
        p = by_body[planet]
        related = [a for a in now["aspects"] if planet in (a["a"], a["b"])]
        mood = _sector_mood(related)
        retro_note = " and appears retrograde" if p["retrograde"] else ""
        aspect_note = f" Closest angle: {related[0]['text']}" if related else " No tight angles within 3 degrees today."
        explanation = (f"Traditionally linked with {planet} ({words.BODY_THEMES[planet]}), now in {p['sign']} at "
                       f"{p['degree']:.1f}°{retro_note}. Symbolic theme: {words.SECTOR_NOTES[sector]}{aspect_note}")
        symbols = list(words.SECTOR_EXAMPLES[sector])
        suggestions = [{"symbol": sym, "sector": sector, "planet": planet, "label": "Symbolic sector theme",
                        "text": explanation} for sym in symbols]
        sectors.append({"sector": sector, "planet": planet, "sign": p["sign"], "degree": p["degree"],
                        "retrograde": p["retrograde"], "mood": mood, "theme": words.SECTOR_NOTES[sector],
                        "aspect_text": related[0]["text"] if related else None, "explanation": explanation,
                        "symbols": symbols, "suggestions": suggestions})
    return {"date": now["date"], "calculated_for": now["calculated_for"], "moon_sign": by_body["Moon"]["sign"],
            "moon_phase": now["moon_phase"], "mood": now["mood"], "sectors": sectors}


def history(end_day: date, days: int = 7) -> dict:
    """Deterministic historical daily sky and sector-highlight records recalculated from astronomy-engine."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 30:
        raise ValueError("days must be an integer between 1 and 30.")
    records = []
    for i in range(days):
        d = day(end_day - timedelta(days=i))
        moon_sign = next(p["sign"] for p in d["positions"] if p["body"] == "Moon")
        retro = [p["body"] for p in d["positions"] if p["retrograde"]]
        top = d["aspects"][0] if d["aspects"] else None
        featured_planets = set(retro) | ({top["a"], top["b"]} if top else set())
        highlighted = [sector for sector, planet in words.SECTOR_PLANETS.items() if planet in featured_planets]
        records.append({"date": d["date"], "moon_sign": moon_sign, "moon_phase": d["moon_phase"]["name"],
                        "illuminated_pct": d["moon_phase"]["illuminated_pct"], "mood": d["mood"]["label"],
                        "flowing": d["mood"]["flowing"], "tense": d["mood"]["tense"], "retrograde_bodies": retro,
                        "top_aspect": top["text"] if top else None, "highlighted_sectors": highlighted})
    return {"end_date": end_day.isoformat(), "days": days, "source": "deterministic_ephemeris", "records": records}
