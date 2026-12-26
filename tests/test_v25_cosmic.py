"""Cosmic Market Insights: astronomy against NASA JPL Horizons, birth-data uncertainty, privacy, and isolation from
forecasts, risk and trading."""
import ast
import hashlib
import json
import logging
import os
import pathlib
import re
import sys
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT)]

import app as webapp_module  # noqa: E402
import config  # noqa: E402
import cosmic  # noqa: E402
from cosmic import chart, ephemeris, insights, interpretation, profile  # noqa: E402
from tests.offline_market import no_network, offline_market  # noqa: E402,F401

FULL = {"birth_date": "1991-07-04", "birth_time": "06:45", "timezone": "Asia/Kolkata", "birthplace": "Zanzibar-Marker",
        "latitude": 19.07, "longitude": 72.88}
TODAY = date(2026, 12, 24)


def _profile(**changes):
    return profile.clean({**FULL, **changes})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 1000)
    monkeypatch.setenv("COSMIC_ENABLED", "true")
    return webapp_module.app.test_client()


# ------------------------------------------------------------------------------------------------------ off by default
def test_the_page_is_off_unless_the_setting_says_otherwise():
    assert not config.is_cosmic_enabled({}) and not config.is_cosmic_enabled({"COSMIC_ENABLED": "maybe"})
    assert all(config.is_cosmic_enabled({"COSMIC_ENABLED": v}) for v in ("true", "1", " YES "))


@pytest.mark.parametrize("value", [None, "false"])
def test_when_off_every_route_answers_404_and_saved_birth_details_stay(client, monkeypatch, value):
    assert client.get("/api/v2/meta").get_json()["features"]["cosmic_enabled"] is True
    assert _save(client).status_code == 200
    before = pathlib.Path(config.COSMIC_PROFILE_PATH).read_bytes()
    monkeypatch.delenv("COSMIC_ENABLED") if value is None else monkeypatch.setenv("COSMIC_ENABLED", value)
    assert client.get("/api/v2/meta").get_json()["features"]["cosmic_enabled"] is False
    answers = [client.get("/api/v2/cosmic" + p) for p in ("", "/profile", "/watchlist", "/themes", "/history")]
    answers += [_save(client), client.delete("/api/v2/cosmic/profile", headers=_headers(client))]
    assert [(r.status_code, r.get_json()["error"]) for r in answers] == [(404, "not_found")] * 7
    assert pathlib.Path(config.COSMIC_PROFILE_PATH).read_bytes() == before


def _headers(client):
    return {"X-CSRF-Token": client.get("/api/v2/meta").get_json()["csrf_token"]}


def _save(client, body=None, consent=True):
    return client.put("/api/v2/cosmic/profile", json={"profile": body or FULL, "consent": consent}, headers=_headers(client))


# ---------------------------------------------------------------------------------------------------------- astronomy
# NASA JPL Horizons, observer ecliptic longitude of date (quantity 31), geocentre, UT. Retrieved 2026-12-24.
JPL = {
    datetime(1990, 1, 1, 18, tzinfo=timezone.utc): (281.0691, 336.6415, 295.5930, 306.1881, 250.1760, 95.1152, 285.6871, 275.8004,
                                                    282.0476, 227.0999),
    datetime(2000, 1, 1, 12, tzinfo=timezone.utc): (280.3689, 223.3238, 271.8893, 241.5658, 327.9633, 25.2531, 40.3956, 314.8092,
                                                    303.1930, 251.4548),
    datetime(2026, 12, 24, tzinfo=timezone.utc): (272.1704, 91.2940, 267.2257, 225.7567, 158.6182, 146.8284, 8.0859, 62.5640,
                                                  1.6485, 304.1218),
}


def test_two_requests_at_once_can_both_ask_for_pluto(monkeypatch):
    """astronomy-engine publishes its Pluto table before it is filled; a second thread then read a half-built one (IndexError)."""
    lib = sys.modules[ephemeris.astronomy.GeoVector.__module__]
    monkeypatch.setattr(lib, "_pluto_cache", [None] * len(lib._pluto_cache))
    step, filling, resume, results = lib._GravSim, threading.Event(), threading.Event(), {}

    def paused_step(*args):
        if not filling.is_set():
            filling.set()
            resume.wait(10)
        return step(*args)
    monkeypatch.setattr(lib, "_GravSim", paused_step)
    when = datetime(2026, 12, 24, tzinfo=timezone.utc)

    def ask(name):
        try:
            results[name] = ephemeris.longitude("Pluto", when)
        except Exception as exc:
            results[name] = exc
    first, second = (threading.Thread(target=ask, args=(name,), daemon=True) for name in ("first", "second"))
    first.start()
    assert filling.wait(10)
    second.start()
    second.join(0.5)          # without a lock it has failed by now; with one it is still waiting
    resume.set()
    first.join(10)
    second.join(10)
    assert results == {"first": pytest.approx(JPL[when][-1], abs=0.01), "second": pytest.approx(JPL[when][-1], abs=0.01)}


@pytest.mark.parametrize("when", JPL)
def test_positions_agree_with_nasa_jpl_horizons(when):
    for body, expected in zip(ephemeris.BODIES, JPL[when]):
        assert ephemeris.separation(ephemeris.longitude(body, when), expected) < 0.01, body


@pytest.mark.parametrize("lat,lon", [(19.07, 72.88), (51.5, -0.1), (-33.9, 151.2), (0.0, 0.0), (65.0, 25.5)])
def test_the_rising_point_really_is_on_the_eastern_horizon(lat, lon):
    import astronomy as A
    for hour in range(0, 24, 5):
        when = datetime(2026, 3, 9, hour, tzinfo=timezone.utc)
        t = ephemeris._time(when)
        point = A.VectorFromSphere(A.Spherical(0.0, ephemeris.ascendant(when, lat, lon), 1.0), t)
        eq = A.EquatorFromVector(A.RotateVector(A.Rotation_ECT_EQD(t), point))
        hor = A.Horizon(t, A.Observer(lat, lon, 0), eq.ra, eq.dec, A.Refraction.Airless)
        assert abs(hor.altitude) < 0.05 and 0 < hor.azimuth < 180


def test_known_retrograde_and_moon_phase():
    mercury = {p["body"]: p for p in ephemeris.positions(datetime(2024, 8, 15, 12, tzinfo=timezone.utc))}["Mercury"]
    assert mercury["retrograde"] is True                                   # Mercury was retrograde 5-28 August 2024
    assert ephemeris.moon_phase(datetime(2024, 4, 8, 18, 21, tzinfo=timezone.utc))["name"] == "New Moon"     # solar eclipse
    assert ephemeris.moon_phase(datetime(2025, 3, 14, 6, 55, tzinfo=timezone.utc))["illuminated_pct"] == 100  # lunar eclipse


def test_sign_edges_and_aspects():
    assert [ephemeris.sign_of(x) for x in (0, 29.999, 30, 359.999, 360)] == ["Aries", "Aries", "Taurus", "Pisces", "Aries"]
    assert ephemeris.degree_in_sign(29.999) == 29.9
    assert ephemeris.closest_aspect(359, 1, 3) == ("conjunction", 2)
    assert ephemeris.closest_aspect(10, 133, 3) == ("trine", 3) and ephemeris.closest_aspect(10, 133.1, 3) is None


def test_without_the_library_it_says_unavailable_instead_of_inventing_positions(client, monkeypatch):
    monkeypatch.setattr(ephemeris, "astronomy", None)
    ephemeris._positions.cache_clear()
    insights.day.cache_clear()
    r = client.get("/api/v2/cosmic")
    assert r.status_code == 503 and r.get_json()["error"] == "ephemeris_unavailable" and "positions" not in r.get_json()
    assert client.get("/api/v2/meta").status_code == 200


# ------------------------------------------------------------------------------------------------ uncertain birth data
def test_a_complete_profile_gives_an_exact_chart():
    c = chart.build(_profile())
    assert c["exact_moment"] and c["ascendant"]["sign"] == "Cancer" and c["ascendant_missing"] is None
    assert all(b["sign"] and 1 <= b["house"] <= 12 for b in c["bodies"])
    assert c["bodies"][0]["sign"] == "Cancer" and c["ascendant"]["houses"][0] == {"house": 1, "sign": "Cancer"}


@pytest.mark.parametrize("missing", ["birth_time", "timezone"])
def test_no_rising_sign_without_time_or_zone(missing):
    c = chart.build(_profile(**{missing: None}))
    assert not c["exact_moment"] and c["ascendant"] is None and "birth time and time zone" in c["ascendant_missing"]
    assert all("house" not in b for b in c["bodies"])


def test_no_rising_sign_without_a_place_or_near_the_poles():
    assert "latitude" in chart.build(_profile(latitude=None, longitude=None))["ascendant_missing"]
    assert "pole" in chart.build(_profile(latitude=78.2, longitude=15.6))["ascendant_missing"]


def test_the_moon_is_shown_as_possible_signs_when_the_time_is_unknown():
    c = chart.build(_profile(birth_date="1990-05-15", birth_time=None, timezone=None))
    moon = c["bodies"][1]
    assert moon["sign"] is None and moon["possible_signs"] == ["Capricorn", "Aquarius"] and moon["longitude"] is None
    assert c["uncertain_hours"] == 50.0                    # a calendar day lasts 50 hours across all time zones


def test_a_birthday_on_a_sign_change_gives_two_signs_and_no_reading_until_the_time_is_known():
    # The Sun entered Aries at 21:24 UTC on 20 March 2023.
    day = {"birth_date": "2023-03-20", "timezone": "UTC"}
    p = insights.personal(_profile(**day, birth_time=None), TODAY)
    assert p["sun_signs"] == ["Pisces", "Aries"] and p["reading"] is None
    assert insights.personal(_profile(**day, birth_time="21:00"), TODAY)["sun_signs"] == ["Pisces"]
    assert insights.personal(_profile(**day, birth_time="22:00"), TODAY)["sun_signs"] == ["Aries"]


def test_clock_changes():
    with pytest.raises(profile.ProfileError, match="did not exist"):
        _profile(birth_date="2020-03-29", birth_time="01:30", timezone="Europe/London")
    twice = chart.build(_profile(birth_date="2020-10-25", birth_time="01:30", timezone="Europe/London"))
    assert not twice["exact_moment"] and twice["uncertain_hours"] == 1.0 and "twice" in twice["ascendant_missing"]
    first, last = chart.birth_interval(_profile(birth_date="2020-10-25", birth_time="01:30", timezone="Europe/London"))
    assert last - first == timedelta(hours=1)


# --------------------------------------------------------------------------------------------------------- validation
@pytest.mark.parametrize("change", [
    {"birth_date": None}, {"birth_date": "2023-02-30"}, {"birth_date": "1899-12-31"}, {"birth_date": "2999-01-01"},
    {"birth_date": "20230101"}, {"birth_date": 19910704}, {"birth_time": "24:00"}, {"birth_time": "6:45"},
    {"timezone": "Mars/Base"}, {"timezone": "../../etc/passwd"}, {"timezone": "/etc/localtime"}, {"latitude": None},
    {"latitude": 91}, {"longitude": -181}, {"latitude": float("nan")}, {"latitude": True}, {"latitude": "19"},
    {"latitude": 10 ** 400}, {"birthplace": "x" * 81}, {"birthplace": "a\nb"}, {"favourite_stock": "AAPL"}])
def test_bad_profiles_are_refused_without_repeating_the_value(change):
    with pytest.raises(profile.ProfileError) as e:
        _profile(**change)
    assert not any(str(v) in str(e.value) for v in change.values() if v not in (None, True))


# ------------------------------------------------------------------------------------------------------------- privacy
def test_nothing_is_stored_without_consent(client):
    for consent in (False, None, "true", 1):
        r = _save(client, consent=consent)
        assert (r.status_code, r.get_json()["error"]) == (400, "consent_required")
    assert not os.path.exists(config.COSMIC_PROFILE_PATH)


def test_save_edit_and_delete_leave_no_copy_behind(client):
    assert _save(client).get_json()["personal"]["chart"]["ascendant"]["sign"] == "Cancer"
    assert _save(client, {**FULL, "birthplace": "Second-Marker"}).status_code == 200
    folder = pathlib.Path(config.COSMIC_PROFILE_PATH).parent
    left = b"".join(p.read_bytes() for p in folder.iterdir() if p.is_file())
    assert b"Second-Marker" in left and b"Zanzibar-Marker" not in left              # no old copy after an edit
    for extra in (".bak", ".corrupt-20260101T000000Z"):
        pathlib.Path(config.COSMIC_PROFILE_PATH + extra).write_text("Second-Marker")
    r = client.delete("/api/v2/cosmic/profile", headers=_headers(client))
    assert r.get_json()["deleted"] is True
    assert not any(b"Marker" in p.read_bytes() or b"1991" in p.read_bytes() for p in folder.iterdir() if p.is_file())
    assert client.get("/api/v2/cosmic/profile").get_json()["profile"] is None
    assert client.delete("/api/v2/cosmic/profile", headers=_headers(client)).get_json()["deleted"] is False


def test_a_damaged_profile_is_reported_and_can_still_be_deleted(client):
    pathlib.Path(config.COSMIC_PROFILE_PATH).write_text('{"schema_version": 1, "profile": {"birth_date": "1991-99-99"}}')
    r = client.get("/api/v2/cosmic/profile")
    assert r.status_code == 503 and "1991" not in r.get_data(as_text=True)
    assert client.get("/api/v2/cosmic").status_code == 200                        # the general page does not need it
    assert client.delete("/api/v2/cosmic/profile", headers=_headers(client)).status_code == 200
    assert client.get("/api/v2/cosmic/profile").status_code == 200


def test_the_profile_appears_nowhere_else_and_is_never_logged(client):
    lines = []
    handler = logging.Handler()
    handler.emit = lambda rec: lines.append(rec.getMessage())
    root = logging.getLogger("stockpred")
    root.addHandler(handler)
    try:
        _save(client)
        _save(client, {**FULL, "birth_time": "99:99"})
        client.get("/api/v2/cosmic/profile")
        others = [client.get(u).get_data(as_text=True) for u in (
            "/", "/api/health", "/api/ready", "/api/v2/meta", "/api/v2/health", "/api/v2/settings", "/api/v2/cosmic",
            "/api/v2/cosmic/watchlist", "/api/v2/cosmic/themes", "/api/v2/cosmic/history",
            "/api/v2/workstation/backup", "/api/v2/workstation/storage", "/api/v2/auth/status")]
    finally:
        root.removeHandler(handler)
    assert lines and json.loads(others[10])["stores"]["watchlists"]
    for marker in ("Zanzibar", "1991-07-04", "06:45", "19.07"):
        assert not any(marker in text for text in others + lines), marker


def test_sign_in_and_csrf_are_required(client, monkeypatch):
    for method in ("put", "delete"):
        assert getattr(client, method)("/api/v2/cosmic/profile", json={}).status_code == 403
    monkeypatch.setenv("WEBAPP_AUTH_ENABLED", "true")
    for path in ("", "/profile", "/watchlist", "/themes", "/history"):
        assert client.get("/api/v2/cosmic" + path).status_code == 401


# ------------------------------------------------------------------------------------------------- wording and disclaimer
VERBATIM = ("Astrology-based insights are for entertainment and personal reflection only. They are not scientifically validated "
            "financial signals, investment research, or a substitute for financial analysis. Do not make investment "
            "decisions based on these insights.")


def test_every_answer_carries_the_full_disclaimer(client):
    assert cosmic.DISCLAIMER == VERBATIM
    answers = [client.get("/api/v2/cosmic"), client.get("/api/v2/cosmic/profile"), client.get("/api/v2/cosmic/watchlist"),
               client.get("/api/v2/cosmic/themes"), client.get("/api/v2/cosmic/history"), _save(client),
               client.delete("/api/v2/cosmic/profile", headers=_headers(client))]
    assert all(r.status_code == 200 and r.get_json()["disclaimer"] == VERBATIM for r in answers)


def test_the_page_shows_the_same_disclaimer_and_both_copies_of_its_files_match():
    for name in ("cosmic.js", "cosmic.css"):
        assert (ROOT / "public/static" / name).read_bytes() == (ROOT / "webapp/static" / name).read_bytes(), name
    js = (ROOT / "public/static/cosmic.js").read_text(encoding="utf-8")
    assert VERBATIM in js and "innerHTML" not in js
    assert set(re.findall(r"api\('([^']+)'", js)) == {"/cosmic", "/cosmic/profile", "/cosmic/watchlist", "/cosmic/themes", "/cosmic/history"}
    ws = (ROOT / "public/static/ws.js").read_text(encoding="utf-8")
    assert ws.count("CosmicView") == 2 and "/cosmic" not in ws


def test_no_text_sounds_like_a_trading_signal():
    banned = re.compile(r"\b(buy|sell|hold|price|return|profit|loss|bull|bear|rally|crash|invest|trade|outperform|target|gain)\w*", re.I)
    values = [v for name, v in vars(interpretation).items() if name.isupper()]
    texts = [t for v in values if isinstance(v, dict) for t in v.values()]
    texts += [insights.symbol_theme("AAPL", s, TODAY)["text"] for s in interpretation.SECTOR_PLANETS]
    themes = insights.sector_themes(TODAY)["sectors"]
    texts += [sec["explanation"] for sec in themes] + [sec["theme"] for sec in themes]
    assert len(texts) > 100 and not [t for t in texts if banned.search(str(t))]


def test_two_stocks_in_one_sector_get_the_same_theme_so_it_cannot_rank_them():
    a, b = (insights.symbol_theme(s, "Technology", TODAY) for s in ("AAPL", "MSFT"))
    assert a["text"] == b["text"]
    assert insights.symbol_theme("XYZ", None, TODAY)["text"] is None               # unknown sector: nothing invented


def test_every_sign_and_sector_has_its_texts():
    assert set(interpretation.SIGN_TRAITS) == set(interpretation.RULERS) == set(ephemeris.SIGNS)
    assert set(interpretation.BODY_THEMES) == set(ephemeris.BODIES) >= set(interpretation.SECTOR_PLANETS.values())
    assert set(interpretation.MOON_HOUSE) == set(interpretation.SUN_HOUSE) == set(range(1, 13))
    assert set(interpretation.SECTOR_NOTES) == set(interpretation.SECTOR_EXAMPLES) == set(interpretation.SECTOR_PLANETS)
    assert all(len(v) >= 2 for v in interpretation.SECTOR_EXAMPLES.values())
    assert len(insights.general(TODAY)["week"]) == 7 and len(insights.general(TODAY)["signs"]) == 12


def test_sector_themes_and_history_are_deterministic_non_ranked_and_validated(client):
    r1 = client.get(f"/api/v2/cosmic/themes?date={TODAY.isoformat()}")
    r2 = client.get(f"/api/v2/cosmic/themes?date={TODAY.isoformat()}")
    assert r1.status_code == 200 and r1.get_json()["sectors"] == r2.get_json()["sectors"]
    sectors = r1.get_json()["sectors"]
    assert [s["sector"] for s in sectors] == list(interpretation.SECTOR_PLANETS)
    for s in sectors:
        assert s["mood"] in {"Flowing", "Mixed", "Tense", "Quiet"}
        assert len(s["suggestions"]) == len(s["symbols"]) >= 2
        assert len({sug["text"] for sug in s["suggestions"]}) == 1
        assert all(sug["label"] == "Symbolic sector theme" for sug in s["suggestions"])
    h = client.get(f"/api/v2/cosmic/history?days=14&end={TODAY.isoformat()}")
    assert h.status_code == 200
    records = h.get_json()["records"]
    assert len(records) == 14 and records[0]["date"] == TODAY.isoformat()
    assert records[-1]["date"] == (TODAY - timedelta(days=13)).isoformat()
    assert h.get_json()["source"] == "deterministic_ephemeris"
    for bad in ("/themes?date=not-a-date", "/themes?date=20260101", "/themes?date=1899-12-31", "/themes?date=2999-01-01",
                "/history?days=0", "/history?days=31", "/history?days=abc", "/history?days=+7", "/history?days=1_0",
                "/history?end=bad", "/history?end=1900-01-01&days=7"):
        assert client.get("/api/v2/cosmic" + bad).status_code == 400, bad
    p = insights.personal(_profile(), TODAY)
    assert isinstance(p["active_sectors"], list)
    assert set(p["active_sectors"]) <= set(interpretation.SECTOR_PLANETS)


# ----------------------------------------------------------------------------------------------------------- isolation
def _imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""


def test_no_other_module_can_see_the_astrology_code():
    skip = {"tests", "outputs", "backups", "cosmic", ".venv", "venv", "node_modules", ".git"}
    users = {p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*.py")
             if p.relative_to(ROOT).parts[0] not in skip and any(re.match(r"(webapp\.)?cosmic", m) for m in _imports(p))}
    assert users == {"webapp/app.py", "webapp/cosmic_api.py"}, "only the routes may use cosmic; app.py only registers them"


def test_the_astrology_package_cannot_reach_forecasts_risk_or_trading():
    allowed = {"cosmic", "json_store", "config", "astronomy"} | set(sys.stdlib_module_names)
    for p in (ROOT / "cosmic").glob("*.py"):
        assert {m.split(".")[0] for m in _imports(p)} <= allowed, p.name
    routes = {m for m in _imports(ROOT / "webapp" / "cosmic_api.py")}
    assert routes == {"datetime", "flask", "config", "fundamentals", "json_store", "watchlists", "cosmic", "webapp.api_v2"}


def test_using_every_astrology_route_changes_no_other_saved_file(client, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    client.post("/api/v2/paper/reset", json={"starting_cash": 5000, "confirm": True}, headers=_headers(client))
    client.post("/api/v2/watchlists", json={"name": "Mine"}, headers=_headers(client))

    def state():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()
                if p.is_file() and "cosmic" not in p.name}
    before = state()
    _save(client)
    for path in ("", "/profile", "/watchlist", "/themes", "/history"):
        assert client.get("/api/v2/cosmic" + path).status_code == 200
    client.delete("/api/v2/cosmic/profile", headers=_headers(client))
    assert before and state() == before


def test_forecast_signal_risk_and_backtest_are_identical_with_and_without_astrology(client, monkeypatch):
    import backtest
    import numpy as np
    from trading.signal_generator import generate_signal

    def financial_outputs():
        close = 100 + np.cumsum(np.sin(np.arange(60)))
        bt = backtest.run_backtest([str(date(2026, 1, 1) + timedelta(days=i)) for i in range(60)], list(close),
                                   list(close * 1.01), buy_threshold_pct=0.5, sell_threshold_pct=-0.5)
        portfolio = client.get("/api/v2/portfolio").get_json()
        return json.dumps([repr(generate_signal({"predicted_pct_change": 3.0, "final_predicted_price": 103.0, "current_price": 100.0})), bt.total_return_pct, bt.num_trades, portfolio.get("cash"),
                           client.get("/api/v2/settings").get_json()["risk"]], default=str)
    without = financial_outputs()
    _save(client)
    client.get("/api/v2/cosmic")
    assert financial_outputs() == without

    def broken(*a, **k):
        raise AssertionError("a financial path called astrology code")
    for module in (ephemeris, chart, insights, profile):
        for name in [n for n, v in vars(module).items() if callable(v) and getattr(v, "__module__", "") == module.__name__]:
            monkeypatch.setattr(module, name, broken)
    assert financial_outputs() == without
