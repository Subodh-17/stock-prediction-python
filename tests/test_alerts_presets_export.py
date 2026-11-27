"""Sprint 4: durable-storage helpers and migration (json_store), workstation backup/restore, screener presets, watchlist
condition alerts (alerts.py) and screener CSV export.

Offline and isolated: history comes from synthetic frames through a fake yfinance fetch, the quote provider list is empty,
every store lives in tmp_path (tests/conftest.py). No broker, portfolio, AI-spend or live-order state is touched.
"""
import csv
import hashlib
import io
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "webapp"), ROOT]

import alerts as al                          # noqa: E402
import chart_data as cd                      # noqa: E402
import config                                # noqa: E402
import forecast_service as fs                # noqa: E402
import indicators                            # noqa: E402
import json_store                            # noqa: E402
import market_data as md                     # noqa: E402
import screener as sc                        # noqa: E402
import screener_presets as ps                # noqa: E402
import watchlists as wl                      # noqa: E402
import workstation_backup as wb              # noqa: E402
from tests.v17_helpers import fixture_bars   # noqa: E402

UTC = timezone.utc
NOW = datetime(2025, 3, 3, 23, 0, tzinfo=UTC)       # Monday, after the US close


def frame(closes, vols=None, end="2025-03-03"):
    idx = pd.bdate_range(end=end, periods=len(closes))
    c = np.asarray(closes, float)
    v = np.asarray(vols if vols is not None else [1_000_000.0] * len(c), float)
    return pd.DataFrame({"Open": c, "High": c * 1.001, "Low": c * 0.999, "Close": c, "Volume": v}, index=idx)


def bars_from(closes, vols=None, start="2024-01-01"):
    days = pd.bdate_range(start, periods=len(closes))
    vols = vols if vols is not None else [1000.0] * len(closes)
    return [{"t": d.strftime("%Y-%m-%d"), "ts": i, "day": d.strftime("%Y-%m-%d"), "o": c, "h": c, "l": c, "c": float(c),
             "v": None if v is None else float(v)} for i, (d, c, v) in enumerate(zip(days, closes, vols))]


def alert(cond, frequency="once", **kw):
    a = {"condition": al.normalize_condition(cond), "frequency": frequency, "armed": True, "fired": False,
         "last_data_bar": None, "last_triggered_bar": None}
    a.update(kw)
    return a


@pytest.fixture
def svc(monkeypatch, tmp_path):
    import data_sources.yfinance_source as ys
    from data_sources.base import DataSourceError
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    monkeypatch.setattr(sc, "_now", lambda: NOW)
    monkeypatch.setattr(al, "_now", lambda: NOW)
    monkeypatch.setitem(al._last_full_run, "at", 0.0)
    state = {"calls": [], "frames": {}, "errors": {}, "default": frame(list(fixture_bars(260, seed=1)["Close"])),
             "gate": None, "hook": None}

    def fake_fetch(ticker, period, interval, max_retries=None, timeout=None, keep_tz=False):
        state["calls"].append(ticker)
        if state["hook"]:
            state["hook"](ticker)
        if state["gate"] is not None:
            state["gate"].wait(10)
        if ticker in state["errors"]:
            raise DataSourceError(state["errors"][ticker])
        return state["frames"].get(ticker, state["default"]).copy()

    monkeypatch.setattr(ys, "fetch", fake_fetch)
    service = md.MarketDataService([])
    monkeypatch.setattr(md, "_service", service)
    state["svc"] = service
    return state


@pytest.fixture
def client(svc):
    import app as webapp
    from webapp import api_v2
    api_v2._hits.clear()
    fs.JOBS.clear(); fs._ACTIVE_BY_KEY.clear(); sc._RESULTS.clear()
    c = webapp.app.test_client()
    c.environ_base["HTTP_X_CSRF_TOKEN"] = c.get("/api/v2/meta").get_json()["csrf_token"]
    yield c
    if svc.get("gate") is not None:
        svc["gate"].set()
    for job in list(fs.JOBS.values()):
        if job.get("kind") in ("screener", "alerts"):
            assert fs.wait_for(job, 30)


def wait_job(client, jid, timeout=20):
    assert fs.wait_for(fs.get_job(jid), timeout)
    return client.get(f"/api/v2/jobs/{jid}").get_json()


# ================================================================================================= storage
def test_store_migration_copies_a_valid_legacy_file_and_leaves_it_in_place(tmp_path, monkeypatch):
    legacy = tmp_path / "old" / ".watchlists.json"
    legacy.parent.mkdir()
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(legacy))
    a = wl.create("Kept"); wl.add_symbol(a["id"], "nse:tcs"); wl.set_default(a["id"])
    before = legacy.read_bytes()
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "data" / ".watchlists.json"))
    monkeypatch.setattr(config, "WATCHLIST_LEGACY_PATH", str(legacy))
    got = wl.list_all()
    assert got["default_id"] == a["id"] and wl.get(a["id"])["symbols"] == ["NSE:TCS"]
    assert got["revision"] == json.loads(before)["revision"]                         # revisions preserved
    assert (tmp_path / "data" / ".watchlists.json").read_bytes() == before and legacy.read_bytes() == before
    wl.add_symbol(a["id"], "AAPL")                                                    # new writes go to the new place
    assert legacy.read_bytes() == before


def test_store_migration_skips_an_unreadable_legacy_file(tmp_path, monkeypatch):
    legacy = tmp_path / ".watchlists.json"
    legacy.write_bytes(b"{broken")
    monkeypatch.setattr(config, "WATCHLIST_PATH", str(tmp_path / "data" / ".watchlists.json"))
    monkeypatch.setattr(config, "WATCHLIST_LEGACY_PATH", str(legacy))
    assert [w["name"] for w in wl.list_all()["watchlists"]] == ["Default"]
    assert legacy.read_bytes() == b"{broken" and not (tmp_path / "data" / ".watchlists.json").exists()


def test_data_dir_and_per_file_overrides(monkeypatch):
    monkeypatch.setattr(config, "WORKSTATION_DATA_DIR", "/srv/data")
    monkeypatch.delenv("ALERTS_PATH", raising=False)
    assert config._data_file("ALERTS_PATH", ".alerts.json") == os.path.join("/srv/data", ".alerts.json")
    assert config._legacy_file("ALERTS_PATH", ".alerts.json") == ".alerts.json"
    monkeypatch.setenv("ALERTS_PATH", "/x/a.json")
    assert config._data_file("ALERTS_PATH", ".alerts.json") == "/x/a.json"
    assert config._legacy_file("ALERTS_PATH", ".alerts.json") == ""
    monkeypatch.setattr(config, "WORKSTATION_DATA_DIR", "")
    monkeypatch.delenv("ALERTS_PATH")
    assert config._legacy_file("ALERTS_PATH", ".alerts.json") == ""


def test_durability_report(monkeypatch):
    monkeypatch.setattr(config, "WORKSTATION_STORAGE_DURABLE", "")
    monkeypatch.delenv("RENDER", raising=False)
    assert json_store.durability()["durable"] is None
    monkeypatch.setenv("RENDER", "true")
    d = json_store.durability()
    assert d["durable"] is False and "backup" in d["note"]
    monkeypatch.setattr(config, "WORKSTATION_STORAGE_DURABLE", "true")
    assert json_store.durability()["durable"] is True
    assert "/" not in json.dumps(json_store.durability()).replace("/var", "")


def test_backup_round_trip_and_restore_safety(tmp_path):
    a = wl.create("Swing"); wl.add_symbol(a["id"], "AAPL")
    p = ps.create("Oversold", {"universe": "us_large_caps", "filters": {"rsi": {"zone": "oversold"}}})
    x = al.create("AAPL", {"type": "price_above", "threshold": 100})
    b = wb.export()
    text = json.dumps(b)
    assert b["format"] == wb.FORMAT and set(b["stores"]) == {"watchlists", "screener_presets", "alerts", "research"}   # Sprint 6
    for bad in (str(tmp_path), ROOT, "paper", "cash", "holdings", "api_key"):
        assert bad not in text, bad
    wl.delete(a["id"]); ps.delete(p["id"]); al.delete(x["id"])
    with pytest.raises(json_store.StoreError) as e:
        wb.restore(b, replace=False)
    assert e.value.code == "confirmation_required"
    broken = json.loads(text); broken["stores"]["alerts"]["alerts"] = "nope"
    with pytest.raises(json_store.StoreError) as e:
        wb.restore(broken, replace=True)
    assert e.value.code == "invalid_backup" and "alerts" in str(e.value)
    assert wl.list_all()["watchlists"][0]["name"] == "Default" and len(wl.list_all()["watchlists"]) == 1   # untouched
    rev_before = wl.list_all()["revision"]
    out = wb.restore(json.loads(text), replace=True)
    assert out["restored"] == {"watchlists": 2, "screener_presets": 1, "alerts": 1, "research": 0}   # Sprint 6: research store
    assert wl.get(a["id"])["symbols"] == ["AAPL"] and ps.get(p["id"])["name"] == "Oversold" and al.get(x["id"])["symbol"] == "AAPL"
    assert wl.list_all()["revision"] > rev_before                                   # revisions never go backwards
    assert os.path.exists(config.WATCHLIST_PATH + ".bak")
    for bad in ({"format": "x"}, {"format": wb.FORMAT, "version": 1, "stores": {"other": {}}}, [1, 2]):
        with pytest.raises(json_store.StoreError):
            wb.restore(bad, replace=True)


def test_backup_api(client):
    wl.add_symbol(wl.DEFAULT_ID, "MSFT")
    r = client.get("/api/v2/workstation/backup")
    assert r.status_code == 200 and r.headers["Content-Disposition"].startswith('attachment; filename="workstation-backup-')
    b = r.get_json()
    wl.remove_symbol(wl.DEFAULT_ID, "MSFT")
    assert client.post("/api/v2/workstation/restore", json={"backup": b}).status_code == 400
    r = client.post("/api/v2/workstation/restore", json={"backup": b, "replace": True})
    assert r.status_code == 200 and wl.get(wl.DEFAULT_ID)["symbols"] == ["MSFT"]
    big = {"backup": {"pad": "x" * 2_300_000}, "replace": True}      # Sprint 6: restore cap raised to 2.2 MB (research)
    assert client.post("/api/v2/workstation/restore", json=big).status_code in (400, 413)
    st = client.get("/api/v2/workstation/storage").get_json()
    assert set(st["stores"]) == {"watchlists", "screener_presets", "alerts", "research"} and "durability" in st
    assert str(config.WATCHLIST_PATH) not in json.dumps(st)
    import app as webapp
    assert webapp.app.test_client().post("/api/v2/workstation/restore", json={"backup": b, "replace": True}).status_code == 403


# ================================================================================================= presets
def test_preset_crud_normalisation_and_duplicates():
    p = ps.create("  Large  caps RSI ", {"universe": "custom", "symbols": ["aapl", "AAPL", "nse:tcs"],
                                         "filters": {"rsi": {"min": 30}, "price_min": None}, "sort": {"key": "rsi", "desc": True}})
    assert p["name"] == "Large caps RSI" and p["valid"] and p["problem"] is None
    assert p["config"] == {"universe": "custom", "filters": {"rsi": {"period": 14, "min": 30.0}},
                           "symbols": ["AAPL", "NSE:TCS"], "sort": {"key": "rsi", "desc": True}}
    with pytest.raises(json_store.Conflict) as e:
        ps.create("large CAPS rsi", {"universe": "us_large_caps"})
    assert e.value.code == "duplicate_name"
    q = ps.update(p["id"], name="Renamed", revision=p["revision"])
    assert q["name"] == "Renamed" and q["revision"] == 1 and q["config"] == p["config"]
    q = ps.update(p["id"], cfg={"universe": "indices_etfs", "filters": {}}, revision=q["revision"])
    assert q["config"] == {"universe": "indices_etfs", "filters": {}}
    d1, d2 = ps.duplicate(p["id"]), ps.duplicate(p["id"])
    assert [d1["name"], d2["name"]] == ["Renamed (copy)", "Renamed (copy 2)"] and d1["config"] == q["config"]
    assert ps.duplicate(p["id"], "Named copy")["name"] == "Named copy"
    with pytest.raises(json_store.Conflict):
        ps.update(p["id"], name="Other", revision=0)                               # stale
    assert ps.delete(p["id"])["deleted"] == p["id"]
    with pytest.raises(json_store.NotFound):
        ps.get(p["id"])
    assert [x["name"] for x in ps.list_all()["presets"]] == ["Renamed (copy)", "Renamed (copy 2)", "Named copy"]


@pytest.mark.parametrize("cfg,msg", [
    ("x", "must be an object"),
    ({"universe": "us_large_caps", "results": []}, "Unknown config field"),
    ({"universe": "everything"}, "universe must be"),
    ({"universe": "us_large_caps", "filters": {"rsi": {"min": 500}}}, "between 0 and 100"),
    ({"universe": "us_large_caps", "sort": {"key": "secret"}}, "sort.key"),
    ({"universe": "us_large_caps", "sort": {"key": "rsi", "desc": "yes"}}, "sort.key"),
    ({"universe": "custom", "symbols": [f"S{i}" for i in range(51)]}, "at most 50"),
    ({"universe": "custom", "symbols": ["B@D"]}, "Invalid symbol"),
    ({"universe": "us_large_caps", "filters": {"price_min": 1}, "pad": "x" * 5000}, "at most 4096 bytes"),
    ({"universe": "us_large_caps", "as_of": "2025-01-01"}, "Unknown config field"),
])
def test_invalid_preset_configs_are_rejected(svc, cfg, msg):
    with pytest.raises(json_store.StoreError) as e:
        ps.create("P", cfg)
    assert msg in str(e.value)
    assert ps.list_all()["presets"] == []


def test_preset_names_and_limits(monkeypatch):
    for bad in ("", "x" * 61, "a\x00b", None):
        with pytest.raises(json_store.StoreError):
            ps.create(bad, {"universe": "us_large_caps"})
    monkeypatch.setattr(config, "SCREENER_MAX_PRESETS", 2)
    ps.create("A", {"universe": "us_large_caps"}); ps.create("B", {"universe": "us_large_caps"})
    with pytest.raises(json_store.StoreError) as e:
        ps.create("C", {"universe": "us_large_caps"})
    assert e.value.code == "limit_reached"
    with pytest.raises(json_store.StoreError):
        ps.duplicate(ps.list_all()["presets"][0]["id"])


def test_preset_duplicate_long_name_with_boundary_space():
    spaced = ps.create("A" * 47 + " BBBBB", {"universe": "us_large_caps"})
    copy = ps.duplicate(spaced["id"])
    assert copy["name"] == "A" * 47 + " (copy)"
    assert ps.get(copy["id"])["name"] == copy["name"]


def test_preset_pointing_at_a_deleted_watchlist_is_flagged_not_silently_used():
    w = wl.create("Temp"); wl.add_symbol(w["id"], "AAPL")
    p = ps.create("WL scan", {"universe": "watchlist", "watchlist_id": w["id"]})
    assert p["valid"]
    wl.delete(w["id"])
    got = ps.get(p["id"])
    assert got["valid"] is False and "no longer exists" in got["problem"]
    with pytest.raises(json_store.NotFound):
        ps.create("Missing", {"universe": "watchlist", "watchlist_id": "wl_missing"})


def test_preset_store_corruption_and_recovery():
    ps.create("A", {"universe": "us_large_caps"}); ps.create("B", {"universe": "indices_etfs"})
    with open(config.SCREENER_PRESETS_PATH, "wb") as f:
        f.write(b"[oops")
    with pytest.raises(json_store.StateUnreadable):
        ps.list_all()
    with pytest.raises(json_store.StateUnreadable):
        ps.create("C", {"universe": "us_large_caps"})
    out = ps.recover()
    assert out["recovered_from"] == "backup" and [p["name"] for p in out["presets"]] == ["A"]


def test_concurrent_preset_writes_do_not_lose_updates():
    errs = []

    def make(i):
        try:
            ps.create(f"P{i}", {"universe": "us_large_caps", "filters": {"price_min": i}})
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    th = [threading.Thread(target=make, args=(i,)) for i in range(20)]
    [t.start() for t in th]; [t.join() for t in th]
    assert not errs and len(ps.list_all()["presets"]) == 20


def test_preset_api(client):
    r = client.post("/api/v2/screener/presets", json={"name": "Mine", "config": {"universe": "us_large_caps", "filters": {"price_min": 5}}})
    assert r.status_code == 201
    pid, rev = r.get_json()["id"], r.get_json()["revision"]
    assert client.post("/api/v2/screener/presets", json={"name": "mine", "config": {"universe": "us_large_caps"}}).status_code == 409
    assert client.post("/api/v2/screener/presets", json={"name": "X", "config": {"universe": "nope"}}).status_code == 400
    assert client.post("/api/v2/screener/presets", json={"name": "X", "config": {}, "extra": 1}).status_code == 400
    assert client.get(f"/api/v2/screener/presets/{pid}").get_json()["config"]["filters"] == {"price_min": 5.0}
    assert client.put(f"/api/v2/screener/presets/{pid}", json={"name": "New", "revision": rev + 5}).status_code == 409
    assert client.put(f"/api/v2/screener/presets/{pid}", json={"name": "New", "revision": rev}).get_json()["name"] == "New"
    assert client.put(f"/api/v2/screener/presets/{pid}", json={"revision": rev + 1}).status_code == 400
    assert client.post(f"/api/v2/screener/presets/{pid}/duplicate", json={}).status_code == 201
    assert client.delete(f"/api/v2/screener/presets/{pid}?revision=x").status_code == 400
    assert client.delete(f"/api/v2/screener/presets/{pid}").status_code == 200
    assert client.get("/api/v2/screener/presets/ps_missing").status_code == 404
    assert client.get("/api/v2/screener/presets/../etc").status_code == 404
    assert len(client.get("/api/v2/screener/presets").get_json()["presets"]) == 1
    import app as webapp
    assert webapp.app.test_client().post("/api/v2/screener/presets", json={"name": "Z", "config": {"universe": "us_large_caps"}}).status_code == 403


# ================================================================================================= alerts: validation
@pytest.mark.parametrize("cond,msg", [
    ("x", "must be an object"),
    ({"type": "moon"}, "condition.type"),
    ({"type": "price_above"}, "threshold must be a number"),
    ({"type": "price_above", "threshold": 0}, "above 0"),
    ({"type": "price_above", "threshold": True}, "must be a number"),
    ({"type": "price_above", "threshold": 5, "x": 1}, "Unknown condition field"),
    ({"type": "rsi_above", "period": 14, "threshold": 101}, "between 0 and 100"),
    ({"type": "rsi_below", "period": 1, "threshold": 30}, "between 2 and 100"),
    ({"type": "sma_cross", "fast": 50, "slow": 20, "direction": "up"}, "shorter"),
    ({"type": "ema_cross", "fast": 5, "slow": 20, "direction": "sideways"}, "direction must be"),
    ({"type": "price_cross_sma", "period": 20.5, "direction": "up"}, "whole number"),
    ({"type": "bb_breakout", "period": 20, "k": 9, "side": "upper"}, "between 0.5 and 4"),
    ({"type": "bb_breakout", "period": 20, "k": 2, "side": "middle"}, "side must be"),
    ({"type": "volume_vs_avg", "period": 3, "multiple": 2}, "between 5 and 100"),
    ({"type": "volume_vs_avg", "period": 20, "multiple": float("inf")}, "must be a number"),
])
def test_invalid_conditions_are_rejected(cond, msg):
    with pytest.raises(json_store.StoreError) as e:
        al.create("AAPL", cond)
    assert msg in str(e.value) and e.value.status == 400


def test_alert_field_validation_and_limits(svc, monkeypatch):
    c = {"type": "price_above", "threshold": 10}
    for kw, msg in (({"symbol": "B@D"}, "not valid"), ({"frequency": "daily"}, "frequency"), ({"note": "x" * 201}, "at most 200"),
                    ({"note": "a\x07b"}, "control"), ({"expires_at": "2025-03-02"}, "past"), ({"expires_at": "2026-12-31"}, "within one year"),
                    ({"expires_at": "2025-02-30"}, "calendar"), ({"enabled": "yes"}, "true or false")):
        args = {"symbol": "AAPL", "condition": c, **kw}
        with pytest.raises(json_store.StoreError) as e:
            al.create(**args)
        assert msg in str(e.value), kw
    a = al.create("tcs.ns", c, note="  watch   this ", expires_at="2025-12-31")
    assert a["symbol"] == "NSE:TCS" and a["note"] == "watch this" and a["status"] == "active" and a["timezone"] == "Asia/Kolkata"
    assert a["created_at"].endswith("+00:00") and a["last_evaluated_at"] is None
    with pytest.raises(json_store.Conflict) as e:
        al.create("NSE:TCS", {"threshold": 10, "type": "price_above"})
    assert e.value.code == "duplicate_alert"
    monkeypatch.setattr(config, "ALERTS_MAX_PER_SYMBOL", 2)
    al.create("NSE:TCS", {"type": "price_below", "threshold": 5})
    with pytest.raises(json_store.StoreError) as e:
        al.create("NSE:TCS", {"type": "price_below", "threshold": 4})
    assert e.value.code == "limit_reached"
    monkeypatch.setattr(config, "ALERTS_MAX", 3)
    al.create("AAPL", c)
    with pytest.raises(json_store.StoreError):
        al.create("MSFT", c)


# ================================================================================================= alerts: maths
def _state(cond, closes, vols=None, i=-1):
    b = bars_from(closes, vols)
    c = al.normalize_condition(cond)
    return al.check_at(c, al.series_for(c, b), len(b) - 1 if i == -1 else i)


def test_price_levels_and_crosses():
    assert _state({"type": "price_above", "threshold": 10}, [9, 11])[0] is True
    assert _state({"type": "price_above", "threshold": 11}, [9, 11])[0] is False          # strictly above
    assert _state({"type": "price_below", "threshold": 10}, [11, 9])[0] is True
    assert _state({"type": "price_cross_above", "threshold": 10}, [10, 10.5])[0] is True  # from at-threshold
    assert _state({"type": "price_cross_above", "threshold": 10}, [10.1, 10.5])[0] is False
    assert _state({"type": "price_cross_below", "threshold": 10}, [10.2, 9.9])[0] is True
    assert _state({"type": "price_cross_above", "threshold": 10}, [11])[0] is None         # needs a previous bar


def test_rsi_conditions_match_the_indicator():
    c = list(fixture_bars(60, seed=2)["Close"])
    r = float(indicators.rsi(c, 14)[-1])
    st, v = _state({"type": "rsi_above", "period": 14, "threshold": r - 1}, c)
    assert st is True and v["rsi"] == pytest.approx(r)
    assert _state({"type": "rsi_below", "period": 14, "threshold": r - 1}, c)[0] is False
    assert _state({"type": "rsi_above", "period": 14, "threshold": 50}, c[:10])[0] is None


def test_moving_average_crosses():
    up = [10] * 6 + [9, 8, 8, 8, 12]                                  # SMA3 crosses above SMA6 on the last bar
    assert _state({"type": "sma_cross", "fast": 3, "slow": 6, "direction": "up"}, up)[0] is True
    assert _state({"type": "sma_cross", "fast": 3, "slow": 6, "direction": "down"}, up)[0] is False
    assert _state({"type": "sma_cross", "fast": 3, "slow": 6, "direction": "up"}, up + [13])[0] is False   # already above
    c = np.array(up, float)
    f, s = indicators.ema_seeded(c, 3), indicators.ema_seeded(c, 6)
    want = bool(f[-2] <= s[-2] and f[-1] > s[-1])
    assert _state({"type": "ema_cross", "fast": 3, "slow": 6, "direction": "up"}, up)[0] is want
    flat = [10.0] * 25 + [11.0]
    assert _state({"type": "price_cross_sma", "period": 20, "direction": "up"}, flat)[0] is True
    assert _state({"type": "price_cross_ema", "period": 20, "direction": "up"}, flat)[0] is True
    assert _state({"type": "price_cross_sma", "period": 20, "direction": "down"}, [10.0] * 25 + [9.0])[0] is True
    assert _state({"type": "price_cross_sma", "period": 20, "direction": "up"}, flat[:20])[0] is None


def test_bollinger_breakouts_and_volume_vs_average():
    base = list(100 + np.sin(np.arange(40)))
    up = base + [base[-1] * 1.2]
    st, v = _state({"type": "bb_breakout", "period": 20, "k": 2, "side": "upper"}, up)
    lo, mid, hi = indicators.bollinger(np.array(up), 20, 2)
    assert st is True and v["band"] == pytest.approx(hi[-1])
    assert _state({"type": "bb_breakout", "period": 20, "k": 2, "side": "lower"}, base + [base[-1] * 0.8])[0] is True
    assert _state({"type": "bb_breakout", "period": 20, "k": 2, "side": "upper"}, up + [up[-1] * 1.01])[0] is False  # not a new breakout
    vols = [1000.0] * 20 + [2500.0]
    st, v = _state({"type": "volume_vs_avg", "period": 20, "multiple": 2.5}, [10.0] * 21, vols)
    assert st is True and v["ratio"] == pytest.approx(2.5) and v["average_volume"] == 1000.0   # previous 20 bars only
    assert _state({"type": "volume_vs_avg", "period": 20, "multiple": 2.6}, [10.0] * 21, vols)[0] is False
    assert _state({"type": "volume_vs_avg", "period": 20, "multiple": 1}, [10.0] * 21, [0.0] * 21)[0] is None   # index: no volume
    gap = list(vols); gap[3] = None
    assert _state({"type": "volume_vs_avg", "period": 20, "multiple": 1}, [10.0] * 21, gap)[0] is None


# ================================================================================================= alerts: trigger policy
def test_same_bar_never_triggers_twice_and_no_new_bar_changes_nothing():
    b = bars_from([9, 11])
    a = alert({"type": "price_above", "threshold": 10}, frequency="repeat")
    upd, trig = al.step(a, b)
    assert [t["bar"] for t in trig] == [b[-1]["t"]] and upd["last_data_bar"] == b[-1]["t"]
    a.update(upd)
    upd2, trig2 = al.step(a, b)                                  # re-evaluating the same completed bars
    assert trig2 == [] and upd2 == {}


def test_level_alerts_are_edge_triggered_and_rearm_only_after_false():
    closes = [9, 11, 12, 9, 13, 14]
    b = bars_from(closes)
    a = alert({"type": "price_above", "threshold": 10}, frequency="repeat", last_data_bar=b[0]["t"])
    upd, trig = al.step(a, b)                                    # catch-up over bars 1..5
    assert [t["bar"] for t in trig] == [b[1]["t"], b[4]["t"]]   # 11 fires; 12 stays quiet; 9 re-arms; 13 fires; 14 quiet
    assert upd["armed"] is False and upd["last_triggered_bar"] == b[4]["t"]


def test_event_alerts_fire_on_each_cross_and_once_mode_stops():
    closes = [9, 11, 9, 11, 9, 11]
    b = bars_from(closes)
    cond = {"type": "price_cross_above", "threshold": 10}
    _, trig = al.step(alert(cond, "repeat", last_data_bar=b[0]["t"]), b)
    assert [t["bar"] for t in trig] == [b[1]["t"], b[3]["t"], b[5]["t"]]
    upd, trig = al.step(alert(cond, "once", last_data_bar=b[0]["t"]), b)
    assert [t["bar"] for t in trig] == [b[1]["t"]] and upd["fired"] is True and upd["last_data_bar"] == b[1]["t"]


def test_first_evaluation_checks_only_the_newest_bar_and_catch_up_is_bounded():
    b = bars_from([9, 11, 9, 9])
    _, trig = al.step(alert({"type": "price_cross_above", "threshold": 10}, "repeat"), b)
    assert trig == []                                            # the old cross on bar 1 is not replayed
    long = bars_from([9, 11] + [9, 11] * 10)
    _, trig = al.step(alert({"type": "price_cross_above", "threshold": 10}, "repeat", last_data_bar=long[0]["t"]), long)
    assert len(trig) == 5                                        # only the last 10 new bars are checked
    assert al.CATCH_UP_BARS == 10


def test_insufficient_history_is_reported_not_triggered():
    upd, trig = al.step(alert({"type": "rsi_above", "period": 14, "threshold": 1}), bars_from([1, 2, 3]))
    assert trig == [] and upd["last_result"] == "insufficient_data" and "3 completed bars" in upd["last_reason"]


# ================================================================================================= alerts: runs
def test_evaluation_shares_one_download_per_symbol_and_records_history(svc):
    closes = [100.0] * 30 + [99.0, 101.0]
    svc["frames"]["AAPL"] = frame(closes)
    a1 = al.create("AAPL", {"type": "price_cross_above", "threshold": 100})
    a2 = al.create("AAPL", {"type": "price_above", "threshold": 50}, frequency="repeat")
    a3 = al.create("AAPL", {"type": "rsi_above", "period": 14, "threshold": 99})
    out = al.run_evaluation(svc=svc["svc"], now=NOW)
    assert svc["calls"] == ["AAPL"] and out["provider_requests"] == 1 and out["triggered"] == 2 and out["status"] == "complete"
    got = {a["id"]: a for a in al.list_all()["alerts"]}
    assert got[a1["id"]]["status"] == "triggered" and got[a1["id"]]["last_triggered_bar"] == "2025-03-03"
    assert got[a2["id"]]["status"] == "triggered" and got[a3["id"]]["status"] == "active"
    assert got[a1["id"]]["last_data_bar"] == "2025-03-03" and got[a1["id"]]["last_evaluated_at"] == "2025-03-03T23:00:00+00:00"
    hist = al.list_all()["history"]
    assert {h["alert_id"] for h in hist} == {a1["id"], a2["id"]} and hist[0]["timezone"] == "America/New_York"
    assert all(h["bar"] == "2025-03-03" and h["triggered_at"].endswith("+00:00") for h in hist)
    # run again on the same data: nothing new, nothing re-triggered, and the cache is reused
    out2 = al.run_evaluation(svc=svc["svc"], now=NOW)
    assert out2["triggered"] == 0 and out2["provider_requests"] == 0 and len(al.list_all()["history"]) == 2
    # once-mode alert is not evaluated again until re-armed
    assert out2["alerts"] == 2
    r = al.rearm(a1["id"])
    assert r["status"] == "active"


def test_a_still_forming_bar_is_never_evaluated(svc):
    svc["frames"]["AAPL"] = frame([100.0] * 30 + [99.0, 101.0])
    a = al.create("AAPL", {"type": "price_cross_above", "threshold": 100})
    session = datetime(2025, 3, 3, 16, 0, tzinfo=UTC)            # 11:00 New York: 3 March is still trading
    out = al.run_evaluation(svc=svc["svc"], now=session)
    got = al.get(a["id"])
    assert out["triggered"] == 0 and got["last_data_bar"] == "2025-02-28"


def test_alerts_reuse_the_chart_and_screener_cache(svc):
    tf, rng = cd.resolve_timeframe("1d", "1y")
    cd.build_chart("MSFT", tf, rng, {}, svc=svc["svc"])
    sc.run_scan(sc.resolve_request({"universe": "custom", "symbols": ["NVDA"]}), svc=svc["svc"], now=NOW)
    calls = len(svc["calls"])
    al.create("MSFT", {"type": "price_above", "threshold": 1}); al.create("NVDA", {"type": "price_above", "threshold": 1})
    out = al.run_evaluation(svc=svc["svc"], now=NOW)
    assert out["provider_requests"] == 0 and out["cache_hits"] == 2 and len(svc["calls"]) == calls


def test_provider_problems_are_isolated_and_reported(svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_CONCURRENCY", 1)
    svc["errors"] = {"FAILX": "upstream exploded token=abc123 at C:\\Users\\x\\f.py", "NODATAX": "No data found",
                     "LIMITX": "429 Too Many Requests"}
    ids = {s: al.create(s, {"type": "price_above", "threshold": 1})["id"] for s in ("AAPL", "FAILX", "NODATAX", "LIMITX", "ZZZ")}
    out = al.run_evaluation(svc=svc["svc"], now=NOW)
    got = {a["symbol"]: a for a in al.list_all()["alerts"]}
    assert got["AAPL"]["status"] == "triggered"
    assert got["FAILX"]["last_result"] == "provider_error" and "abc123" not in got["FAILX"]["last_reason"]
    assert "Users" not in got["FAILX"]["last_reason"] and got["FAILX"]["status"] == "active"
    assert got["NODATAX"]["status"] == "insufficient_data"
    assert got["LIMITX"]["last_result"] == "rate_limited"
    assert got["ZZZ"]["last_evaluated_at"] is None and "rate-limited" in got["ZZZ"]["last_reason"]   # skipped, not run
    assert out["status"] == "partial" and out["skipped"] == 1 and out["errors"] == 3 and ids


def test_download_budget_skips_and_a_rerun_continues(svc, monkeypatch):
    monkeypatch.setattr(config, "ALERTS_MAX_FETCHES", 2)
    for s in ("S1", "S2", "S3"):
        al.create(s, {"type": "price_above", "threshold": 1})
    out = al.run_evaluation(svc=svc["svc"], now=NOW)
    assert out["provider_requests"] == 2 and out["skipped"] == 1 and out["status"] == "partial"
    out2 = al.run_evaluation(svc=svc["svc"], now=NOW)
    assert out2["provider_requests"] == 1 and out2["skipped"] == 0


def test_results_for_alerts_edited_during_a_run_are_discarded(svc):
    a = al.create("AAPL", {"type": "price_above", "threshold": 1})
    svc["hook"] = lambda t: al.update(a["id"], {"note": "edited meanwhile"})
    out = al.run_evaluation(svc=svc["svc"], now=NOW)
    got = al.get(a["id"])
    assert out["changed_meanwhile"] == 1 and got["trigger_count"] == 0 and got["note"] == "edited meanwhile"


def test_paused_expired_and_invalid_alerts_are_not_evaluated(svc):
    p = al.create("AAPL", {"type": "price_above", "threshold": 1})
    al.update(p["id"], {"enabled": False})
    e = al.create("MSFT", {"type": "price_above", "threshold": 1}, expires_at="2025-03-03")
    out = al.run_evaluation(svc=svc["svc"], now=datetime(2025, 3, 4, 23, 0, tzinfo=UTC))
    assert out["alerts"] == 0 and svc["calls"] == []
    assert al.get(p["id"])["status"] == "paused"
    doc = json.loads(open(config.ALERTS_PATH, encoding="utf-8").read())
    doc["alerts"][1]["condition"] = {"type": "price_above", "threshold": -5}           # rules tightened / hand-edited
    doc["alerts"][1]["expires_at"] = None
    open(config.ALERTS_PATH, "w", encoding="utf-8").write(json.dumps(doc))
    got = al.get(e["id"])
    assert got["status"] == "invalid" and got["problem"] and got["description"] == "Invalid condition"


def test_status_lifecycle_and_editing_resets_evaluation(svc):
    svc["frames"]["AAPL"] = frame([100.0] * 30 + [99.0, 101.0])
    a = al.create("AAPL", {"type": "price_cross_above", "threshold": 100})
    al.run_evaluation(svc=svc["svc"], now=NOW)
    t = al.get(a["id"])
    assert t["status"] == "triggered" and t["trigger_count"] == 1
    with pytest.raises(json_store.Conflict):
        al.update(a["id"], {"note": "x"}, revision=t["revision"] + 1)
    e = al.update(a["id"], {"condition": {"type": "price_cross_above", "threshold": 200}}, revision=t["revision"])
    assert e["status"] == "active" and e["last_data_bar"] is None and e["trigger_count"] == 1    # history count kept
    assert al.update(a["id"], {"enabled": False})["status"] == "paused"
    assert al.update(a["id"], {"enabled": True})["status"] == "active"
    with pytest.raises(json_store.StoreError):
        al.update(a["id"], {"symbol": "MSFT"})
    assert al.delete(a["id"])["deleted"] == a["id"]
    assert len(al.list_all()["history"]) == 1                    # history outlives the definition
    assert al.clear_history()["cleared"] == 1


def test_history_is_bounded(svc, monkeypatch):
    monkeypatch.setattr(config, "ALERTS_HISTORY_MAX", 3)
    svc["frames"]["AAPL"] = frame([9, 11] * 10)
    a = al.create("AAPL", {"type": "price_cross_above", "threshold": 10}, frequency="repeat")
    doc = json.loads(open(config.ALERTS_PATH, encoding="utf-8").read())
    doc["alerts"][0]["last_data_bar"] = "2025-02-01"
    open(config.ALERTS_PATH, "w", encoding="utf-8").write(json.dumps(doc))
    out = al.run_evaluation(svc=svc["svc"], now=NOW)
    assert out["triggered"] >= 4 and len(al.list_all(500)["history"]) == 3 and a


def test_alert_store_corruption_is_never_overwritten():
    al.create("AAPL", {"type": "price_above", "threshold": 1})
    with open(config.ALERTS_PATH, "wb") as f:
        f.write(b'{"version": 1}')
    for op in (al.list_all, lambda: al.create("MSFT", {"type": "price_above", "threshold": 1})):
        with pytest.raises(json_store.StateUnreadable):
            op()
    assert open(config.ALERTS_PATH, "rb").read() == b'{"version": 1}'
    assert al.recover()["recovered_from"] == "fresh"


def test_concurrent_alert_creation_is_serialised():
    errs = []

    def make(i):
        try:
            al.create(f"T{i:02d}", {"type": "price_above", "threshold": 1})
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    th = [threading.Thread(target=make, args=(i,)) for i in range(20)]
    [t.start() for t in th]; [t.join() for t in th]
    assert not errs and len(al.list_all()["alerts"]) == 20


# ================================================================================================= alerts: API
def test_alert_api_lifecycle(client, svc):
    r = client.post("/api/v2/alerts", json={"symbol": "aapl", "condition": {"type": "price_above", "threshold": 50}, "frequency": "repeat"})
    assert r.status_code == 201
    a = r.get_json()
    assert client.post("/api/v2/alerts", json={"symbol": "AAPL", "condition": {"type": "price_above", "threshold": 50}}).status_code == 409
    assert client.post("/api/v2/alerts", json={"symbol": "AAPL", "condition": {"type": "nope"}}).status_code == 400
    assert client.post("/api/v2/alerts", json={"symbol": "AAPL", "condition": {}, "order": "buy"}).status_code == 400
    j = client.post("/api/v2/alerts/evaluate", json={}).get_json()
    j = wait_job(client, j["id"])
    assert j["status"] == "done" and j["kind"] == "alerts" and j["progress"]["alerts"] == 1
    lst = client.get("/api/v2/alerts").get_json()
    assert lst["alerts"][0]["status"] == "triggered" and lst["last_run"]["triggered"] == 1 and len(lst["history"]) == 1
    assert "price_cross_sma" in lst["catalog"]["conditions"]
    r = client.post("/api/v2/alerts/evaluate", json={})
    assert r.status_code == 409 and r.get_json()["error"] == "evaluated_recently"
    r = client.post("/api/v2/alerts/evaluate", json={"ids": [a["id"]]})
    assert r.status_code == 202
    wait_job(client, r.get_json()["id"])
    assert client.post("/api/v2/alerts/evaluate", json={"ids": "all"}).status_code == 400
    cur = client.get(f"/api/v2/alerts/{a['id']}").get_json()
    assert client.put(f"/api/v2/alerts/{a['id']}", json={"enabled": False, "revision": cur["revision"] + 3}).status_code == 409
    assert client.put(f"/api/v2/alerts/{a['id']}", json={"enabled": False, "revision": cur["revision"]}).get_json()["status"] == "paused"
    assert client.post(f"/api/v2/alerts/{a['id']}/rearm", json={}).status_code == 200
    assert client.get("/api/v2/alerts?history=abc").status_code == 400
    assert client.delete("/api/v2/alerts/history").get_json()["cleared"] == 1
    assert client.delete(f"/api/v2/alerts/{a['id']}").status_code == 200
    assert client.get(f"/api/v2/alerts/{a['id']}").status_code == 404
    import app as webapp
    raw = webapp.app.test_client()
    for m, u in (("post", "/api/v2/alerts"), ("post", "/api/v2/alerts/evaluate"), ("delete", "/api/v2/alerts/history")):
        assert getattr(raw, m)(u, json={}).status_code == 403


def test_identical_evaluations_share_a_job_and_cancel_keeps_finished_symbols(client, svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_CONCURRENCY", 1)
    for s in ("K1", "K2", "K3"):
        al.create(s, {"type": "price_above", "threshold": 1})
    svc["gate"] = threading.Event()
    a = client.post("/api/v2/alerts/evaluate", json={}).get_json()
    b = client.post("/api/v2/alerts/evaluate", json={}).get_json()
    assert a["id"] == b["id"]
    deadline = time.time() + 5
    while not svc["calls"] and time.time() < deadline:
        time.sleep(0.01)
    assert client.post(f"/api/v2/jobs/{a['id']}/cancel").get_json()["cancel_requested"]
    svc["gate"].set()
    j = wait_job(client, a["id"])
    assert j["status"] == "cancelled"
    run = client.get("/api/v2/alerts").get_json()["last_run"]
    assert run["status"] == "cancelled" and run["evaluated"] == 1 and run["skipped"] == 2


def test_alert_evaluate_is_rate_limited(client, svc, monkeypatch):
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 2)
    monkeypatch.setattr(config, "ALERTS_MIN_EVAL_INTERVAL_SECONDS", 0)
    codes = []
    for _ in range(3):
        r = client.post("/api/v2/alerts/evaluate", json={})
        codes.append(r.status_code)
        if r.status_code == 202:
            wait_job(client, r.get_json()["id"])
    assert codes == [202, 202, 429]


def test_alert_and_preset_code_never_reaches_trading():
    import inspect
    for mod in (al, ps, wb, json_store):
        src = inspect.getsource(mod)
        for word in ("place_order", "paper_broker", "order_ledger", "trade_executor", "PAPER_PORTFOLIO_PATH", "brokers"):
            assert word not in src, (mod.__name__, word)


# ================================================================================================= CSV export
def _scan(svc, symbols, filters=None):
    res = sc.run_scan(sc.resolve_request({"universe": "custom", "symbols": symbols, "filters": filters or {}}), svc=svc["svc"], now=NOW)
    return {"key": "screener|x", **res}


def _rows(data: bytes):
    assert data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig")
    assert "\r\n" in text
    return list(csv.reader(io.StringIO(text)))


def test_csv_structure_order_and_values(svc):
    res = _scan(svc, ["AAPL", "MSFT"], {"price_min": 1, "sma_cross": {"fast": 20, "slow": 50, "condition": "above"}})
    data, name = sc.to_csv(res)
    rows = _rows(data)
    assert tuple(rows[0]) == sc.CSV_COLUMNS and len(rows) == 3
    assert name == "screener_custom_2025-03-03.csv"
    rec = dict(zip(rows[0], rows[1]))
    m = res["rows"][0]["metrics"]
    assert rec["symbol"] == "AAPL" and rec["status"] == res["rows"][0]["status"] and rec["evaluated_bar"] == "2025-03-03"
    assert float(rec["close"]) == pytest.approx(m["close"]) and float(rec["rsi"]) == pytest.approx(m["rsi"])
    assert "sma_20=" in rec["other_moving_averages"] and rec["checks_total"] == "2"
    assert "pass" in rec["filter_results"] or "fail" in rec["filter_results"]
    assert rec["freshness"] == "historical" and rec["timeframe"] == "1d" and rec["scan_ts_utc"].endswith("+00:00")
    assert rec["universe"].startswith("Custom list")


def test_csv_missing_values_and_provider_failures(svc):
    svc["errors"] = {"=HYPERLINK(\"x\")": "boom"}
    svc["frames"]["SHORT"] = frame([10.0, 11.0])
    svc["errors"]["FAILX"] = "=cmd|' /C calc'!A0 at /home/u/x token=zz"
    res = _scan(svc, ["SHORT", "FAILX"])
    rows = _rows(sc.to_csv(res)[0])
    short, fail = dict(zip(rows[0], rows[1])), dict(zip(rows[0], rows[2]))
    assert short["rsi"] == "" and short["sma_200"] == "" and short["trend"] == ""
    assert fail["status"] == "provider_error" and fail["close"] == ""
    assert not fail["reason"].startswith(("=", "+", "-", "@")) and "zz" not in fail["reason"] and "/home/u" not in fail["reason"]


def test_csv_formula_injection_is_neutralised():
    for v in ("=1+1", "+1", "-1+2", "@SUM(A1)", "\t=x", "\r=x", "|calc", "%0A"):
        out = sc.csv_text(v)
        assert out.startswith("'"), v
    assert sc.csv_text(-1.25) == "-1.25" and sc.csv_text(0) == "0" and sc.csv_text(None) == "" and sc.csv_text(float("nan")) == ""
    res = {"universe": {"id": "../../etc", "label": "=evil()"}, "scan_ts": "2025-03-03T23:00:00+00:00",
           "rows": [{"symbol": "AAPL", "status": "match", "reason": "@risk", "checks": [{"label": "=x", "pass": True}], "metrics": {}}]}
    data, name = sc.to_csv(res)
    rows = _rows(data)
    rec = dict(zip(rows[0], rows[1]))
    assert rec["universe"] == "'=evil()" and rec["reason"] == "'@risk" and rec["filter_results"].startswith("'=x")
    assert name == "screener_etc_2025-03-03.csv"


def test_csv_empty_and_large_bounded_results(svc):
    rows = _rows(sc.to_csv({"rows": [], "universe": {"id": "custom"}})[0])
    assert rows == [list(sc.CSV_COLUMNS)]
    res = _scan(svc, [f"L{i:02d}" for i in range(50)])
    t0 = time.perf_counter()
    data, _ = sc.to_csv(res)
    assert len(_rows(data)) == 51 and time.perf_counter() - t0 < 1.0


def test_csv_api(client, svc):
    r = client.post("/api/v2/screener/scan", json={"universe": "custom", "symbols": ["AAPL", "MSFT"]})
    j = wait_job(client, r.get_json()["id"])
    r = client.get(f"/api/v2/screener/result.csv?key={j['result_key']}")
    assert r.status_code == 200 and r.mimetype == "text/csv" and "charset=utf-8" in r.headers["Content-Type"]
    assert r.headers["Content-Disposition"].startswith('attachment; filename="screener_custom_')
    assert r.headers["Cache-Control"] == "no-store" and r.headers["X-Content-Type-Options"] == "nosniff"
    rows = _rows(r.data)
    assert [x[0] for x in rows[1:]] == ["AAPL", "MSFT"]
    assert client.get("/api/v2/screener/result.csv?key=screener|nope").status_code == 404
    assert client.get("/api/v2/screener/result.csv?key=../../x").status_code == 404
    for bad in (ROOT, "PAPER", "csrf"):
        assert bad not in r.data.decode("utf-8-sig")
