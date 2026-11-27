"""Sprint 3: persistent watchlists (watchlists.py) and the technical screener (screener.py, /api/v2/watchlists*,
/api/v2/screener*).

Fully offline and isolated: the history source (data_sources.yfinance_source.fetch) is replaced by deterministic
synthetic frames, the quote provider list is empty, and the watchlist file lives in tmp_path (tests/conftest.py).
No broker, portfolio, AI-spend or live-order state is read or written.
"""
import hashlib
import json
import math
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

import chart_data as cd                      # noqa: E402
import config                                # noqa: E402
import forecast_service as fs                # noqa: E402
import indicators                            # noqa: E402
import json_store                            # noqa: E402
import market_data as md                     # noqa: E402
import screener as sc                        # noqa: E402
import watchlists as wl                      # noqa: E402
from tests.v17_helpers import fixture_bars   # noqa: E402

UTC = timezone.utc
NOW = datetime(2025, 3, 3, 23, 0, tzinfo=UTC)          # after the fixture's last bar (300 business days from 2024-01-02)


# ------------------------------------------------------------------------------------------------ fixtures / helpers
def bars_from(closes, vols=None, start="2024-01-01"):
    days = pd.bdate_range(start, periods=len(closes))
    vols = vols if vols is not None else [1000.0] * len(closes)
    return [{"t": d.strftime("%Y-%m-%d"), "ts": i, "day": d.strftime("%Y-%m-%d"), "o": c, "h": c * 1.01, "l": c * 0.99,
             "c": float(c), "v": None if v is None else float(v)} for i, (d, c, v) in enumerate(zip(days, closes, vols))]


@pytest.fixture
def svc(monkeypatch, tmp_path):
    """Isolated market-data service + a counting, optionally failing, fake history source."""
    import data_sources.yfinance_source as ys
    from data_sources.base import DataSourceError
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    monkeypatch.setattr(sc, "_now", lambda: NOW)
    state = {"calls": [], "frames": {}, "errors": {}, "default": fixture_bars(300, seed=1), "inflight": 0,
             "max_inflight": 0, "delay": 0.0, "gate": None, "lock": threading.Lock()}

    def fake_fetch(ticker, period, interval, max_retries=None, timeout=None, keep_tz=False):
        with state["lock"]:
            state["calls"].append((ticker, period, interval))
            state["inflight"] += 1
            state["max_inflight"] = max(state["max_inflight"], state["inflight"])
        try:
            if state["gate"] is not None:
                state["gate"].wait(10)
            if state["delay"]:
                time.sleep(state["delay"])
            err = state["errors"].get(ticker)
            if err:
                raise DataSourceError(err)
            return state["frames"].get(ticker, state["default"]).copy()
        finally:
            with state["lock"]:
                state["inflight"] -= 1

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
    fs.JOBS.clear(); fs._ACTIVE_BY_KEY.clear()
    sc._RESULTS.clear()
    c = webapp.app.test_client()
    tok = c.get("/api/v2/meta").get_json()["csrf_token"]
    c.environ_base["HTTP_X_CSRF_TOKEN"] = tok
    yield c
    # Scans run on a background worker: let every one finish while this test's fakes are still installed, so no job
    # can outlive the test and reach the real provider code.
    if svc.get("gate") is not None:
        svc["gate"].set()
    for job in list(fs.JOBS.values()):
        if job.get("kind") == "screener":
            assert fs.wait_for(job, 30), "a screener job did not finish"


def req(universe="custom", symbols=("AAA", "BBB"), filters=None, as_of=None, **kw):
    body = {"universe": universe, "filters": filters or {}}
    if universe == "custom":
        body["symbols"] = list(symbols)
    if as_of:
        body["as_of"] = as_of
    body.update(kw)
    return sc.resolve_request(body)


def file_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def run_job(client, body, timeout=20):
    r = client.post("/api/v2/screener/scan", json=body)
    assert r.status_code == 202, r.get_json()
    job = fs.get_job(r.get_json()["id"])
    assert fs.wait_for(job, timeout)
    j = client.get(f"/api/v2/jobs/{job['id']}").get_json()
    return j, client.get(f"/api/v2/screener/result?key={j['result_key']}").get_json()


# ================================================================================================= watchlist store
def test_fresh_state_has_a_default_watchlist_and_reading_creates_no_file():
    out = wl.list_all()
    assert [w["name"] for w in out["watchlists"]] == ["Default"] and out["default_id"] == wl.DEFAULT_ID
    assert out["watchlists"][0]["is_default"] and out["watchlists"][0]["symbols"] == []
    assert not os.path.exists(config.WATCHLIST_PATH)


def test_create_rename_delete_add_remove_and_persistence_across_restart():
    a = wl.create("  Tech   leaders ")
    assert a["name"] == "Tech leaders" and a["symbols"] == [] and a["revision"] == 0 and not a["is_default"]
    a = wl.add_symbol(a["id"], "aapl")
    a = wl.add_symbol(a["id"], "tcs.ns")
    a = wl.add_symbol(a["id"], "^gspc")
    assert a["symbols"] == ["AAPL", "NSE:TCS", "^GSPC"] and a["revision"] == 3
    a = wl.remove_symbol(a["id"], "NSE:TCS")
    assert a["symbols"] == ["AAPL", "^GSPC"] and a["removed"] == "NSE:TCS"
    a = wl.rename(a["id"], "Core", revision=a["revision"])
    assert a["name"] == "Core"
    # "restart": a fresh import of the module reads only the file
    import importlib
    importlib.reload(wl)
    again = wl.get(a["id"])
    assert again["name"] == "Core" and again["symbols"] == ["AAPL", "^GSPC"]
    doc = json.loads(file_bytes(config.WATCHLIST_PATH))
    assert doc["version"] == 1 and doc["revision"] == 6 and len(doc["watchlists"]) == 2
    assert wl.delete(a["id"])["deleted"] == a["id"]
    assert [w["name"] for w in wl.list_all()["watchlists"]] == ["Default"]


def test_symbols_are_canonical_so_spellings_of_one_listing_are_duplicates():
    for raw, canon in (("nse:tcs", "NSE:TCS"), ("TCS.NS", "NSE:TCS"), ("bse:tcs", "BSE:TCS"), ("tcs.bo", "BSE:TCS"),
                       ("vod.l", "VOD.L"), (" aapl ", "AAPL"), ("^NSEI", "^NSEI"), ("brk-b", "BRK-B")):
        assert wl.canonical_symbol(raw) == canon
    wl.add_symbol(wl.DEFAULT_ID, "NSE:TCS")
    for dup in ("TCS.NS", "nse:tcs", "  NSE:TCS "):
        with pytest.raises(wl.Conflict) as e:
            wl.add_symbol(wl.DEFAULT_ID, dup)
        assert e.value.code == "duplicate_symbol" and e.value.status == 409
    assert wl.add_symbol(wl.DEFAULT_ID, "BSE:TCS")["symbols"] == ["NSE:TCS", "BSE:TCS"]   # another listing


@pytest.mark.parametrize("bad", ["", "   ", "BAD$", "XX:TCS", "<script>", "A" * 25, None, 42, ["AAPL"], "AA PL;DROP"])
def test_invalid_symbols_are_rejected_and_nothing_is_written(bad):
    wl.add_symbol(wl.DEFAULT_ID, "AAPL")
    before = file_bytes(config.WATCHLIST_PATH)
    with pytest.raises(wl.WatchlistError) as e:
        wl.add_symbol(wl.DEFAULT_ID, bad)
    assert e.value.status == 400 and e.value.code == "invalid_symbol"
    assert file_bytes(config.WATCHLIST_PATH) == before


@pytest.mark.parametrize("bad", ["", "  ", "x" * 41, "a\x00b", "tab\u200bhidden", "<img src=x onerror=alert(1)>", None, 7])
def test_invalid_names_are_rejected(bad):
    with pytest.raises(wl.WatchlistError) as e:
        wl.create(bad)
    assert e.value.code == "invalid_name"


def test_duplicate_names_are_case_insensitive_and_empty_watchlists_are_allowed():
    a = wl.create("Swing")
    assert a["count"] == 0
    with pytest.raises(wl.Conflict) as e:
        wl.create("swing")
    assert e.value.code == "duplicate_name"
    b = wl.create("Other")
    with pytest.raises(wl.Conflict):
        wl.rename(b["id"], "SWING")
    assert wl.rename(a["id"], "SWING")["name"] == "SWING"        # renaming to its own name in another case is fine


def test_limits_on_lists_and_symbols(monkeypatch):
    monkeypatch.setattr(config, "WATCHLIST_MAX_LISTS", 2)
    monkeypatch.setattr(config, "WATCHLIST_MAX_SYMBOLS", 2)
    wl.create("Two")
    with pytest.raises(wl.WatchlistError) as e:
        wl.create("Three")
    assert e.value.code == "limit_reached"
    wl.add_symbol(wl.DEFAULT_ID, "AAPL"); wl.add_symbol(wl.DEFAULT_ID, "MSFT")
    with pytest.raises(wl.WatchlistError) as e:
        wl.add_symbol(wl.DEFAULT_ID, "NVDA")
    assert e.value.code == "limit_reached"


def test_stale_revision_is_refused_instead_of_overwriting_another_edit():
    a = wl.create("Shared")
    seen = a["revision"]
    wl.add_symbol(a["id"], "AAPL")                                   # "another tab" edits first
    for op in (lambda: wl.rename(a["id"], "Mine", revision=seen), lambda: wl.delete(a["id"], revision=seen),
               lambda: wl.add_symbol(a["id"], "MSFT", revision=seen), lambda: wl.remove_symbol(a["id"], "AAPL", revision=seen)):
        with pytest.raises(wl.Conflict) as e:
            op()
        assert e.value.code == "stale_revision"
    cur = wl.get(a["id"])
    assert cur["name"] == "Shared" and cur["symbols"] == ["AAPL"]
    assert wl.rename(a["id"], "Mine", revision=cur["revision"])["name"] == "Mine"
    for bad in (-1, "3", True, 1.5):
        with pytest.raises(wl.WatchlistError):
            wl.rename(a["id"], "X", revision=bad)


def test_last_watchlist_cannot_be_deleted_and_deleting_the_default_reassigns_it():
    with pytest.raises(wl.Conflict) as e:
        wl.delete(wl.DEFAULT_ID)
    assert e.value.code == "last_watchlist"
    b = wl.create("B")
    out = wl.delete(wl.DEFAULT_ID)
    assert out["default_id"] == b["id"] and wl.get(b["id"])["is_default"]
    c = wl.create("C")
    assert wl.set_default(c["id"])["is_default"] and wl.list_all()["default_id"] == c["id"]
    with pytest.raises(wl.NotFound):
        wl.set_default("wl_missing")
    with pytest.raises(wl.NotFound):
        wl.get("../../etc/passwd")
    with pytest.raises(wl.NotFound) as e:
        wl.remove_symbol(c["id"], "AAPL")
    assert e.value.code == "symbol_not_found"


def test_failed_write_changes_nothing_and_leaves_no_temp_files(monkeypatch):
    wl.add_symbol(wl.DEFAULT_ID, "AAPL")
    before = file_bytes(config.WATCHLIST_PATH)
    real = os.replace

    def boom(src, dst):
        if dst == config.WATCHLIST_PATH:
            raise OSError("disk full at C:\\Users\\someone\\secret")
        return real(src, dst)
    monkeypatch.setattr(json_store.os, "replace", boom)   # the shared store (Sprint 4) does the write
    with pytest.raises(wl.StorageError) as e:
        wl.add_symbol(wl.DEFAULT_ID, "MSFT")
    assert "Users" not in str(e.value) and "disk full" not in str(e.value)
    monkeypatch.setattr(json_store.os, "replace", real)
    assert file_bytes(config.WATCHLIST_PATH) == before
    d = os.path.dirname(config.WATCHLIST_PATH)
    assert not [f for f in os.listdir(d) if f.endswith(".tmp")]
    assert wl.get(wl.DEFAULT_ID)["symbols"] == ["AAPL"]


def test_every_write_is_a_complete_document_and_keeps_a_backup():
    wl.add_symbol(wl.DEFAULT_ID, "AAPL")
    first = file_bytes(config.WATCHLIST_PATH)
    wl.add_symbol(wl.DEFAULT_ID, "MSFT")
    assert file_bytes(config.WATCHLIST_PATH + ".bak") == first
    assert wl._validate_doc(json.loads(file_bytes(config.WATCHLIST_PATH))) is None


def test_concurrent_updates_are_serialised_without_lost_updates():
    syms = [f"T{i:02d}" for i in range(24)]
    errors = []

    def add(s):
        try:
            wl.add_symbol(wl.DEFAULT_ID, s)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=add, args=(s,)) for s in syms]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert not errors
    got = wl.get(wl.DEFAULT_ID)
    assert sorted(got["symbols"]) == syms and got["revision"] == len(syms)
    # the same new name from many threads: exactly one wins, the rest get a clear conflict
    wins, conflicts = [], []

    def make():
        try:
            wins.append(wl.create("Race"))
        except wl.Conflict:
            conflicts.append(1)
    threads = [threading.Thread(target=make) for _ in range(10)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(wins) == 1 and len(conflicts) == 9


@pytest.mark.parametrize("content", [b"{not json", b"", b"\xff\xfe", json.dumps([1, 2]).encode(),
                                     json.dumps({"version": 2, "revision": 0, "default_id": "wl_default", "watchlists": []}).encode(),
                                     json.dumps({"version": 1, "revision": 0, "default_id": "wl_x",
                                                 "watchlists": [{"id": "wl_default", "name": "Default", "symbols": [],
                                                                 "revision": 0, "created_at": "a", "updated_at": "a"}]}).encode(),
                                     json.dumps({"version": 1, "revision": 0, "default_id": "wl_default",
                                                 "watchlists": [{"id": "wl_default", "name": "Default", "symbols": ["BAD$"],
                                                                 "revision": 0, "created_at": "a", "updated_at": "a"}]}).encode()])
def test_malformed_state_is_reported_and_never_overwritten(content):
    with open(config.WATCHLIST_PATH, "wb") as f:
        f.write(content)
    for op in (wl.list_all, lambda: wl.get(wl.DEFAULT_ID), lambda: wl.create("New"),
               lambda: wl.add_symbol(wl.DEFAULT_ID, "AAPL")):
        with pytest.raises(wl.StateUnreadable) as e:
            op()
        assert e.value.status == 503 and "Recover" in str(e.value)
    assert file_bytes(config.WATCHLIST_PATH) == content


def test_recover_sets_the_bad_file_aside_and_restores_the_backup():
    wl.add_symbol(wl.DEFAULT_ID, "AAPL")
    wl.add_symbol(wl.DEFAULT_ID, "MSFT")                        # .bak now holds the [AAPL] document
    with open(config.WATCHLIST_PATH, "wb") as f:
        f.write(b"garbage")
    out = wl.recover()
    assert out["recovered_from"] == "backup" and out["watchlists"][0]["symbols"] == ["AAPL"]
    assert out["preserved_as"].startswith("watchlists.json.corrupt-") and os.sep not in out["preserved_as"]
    aside = os.path.join(os.path.dirname(config.WATCHLIST_PATH), out["preserved_as"])
    assert file_bytes(aside) == b"garbage"                     # never deleted
    with pytest.raises(wl.Conflict):
        wl.recover()                                           # nothing to recover now


def test_recover_without_a_usable_backup_starts_fresh():
    with open(config.WATCHLIST_PATH, "wb") as f:
        f.write(b"[]")
    out = wl.recover()
    assert out["recovered_from"] == "fresh" and [w["name"] for w in out["watchlists"]] == ["Default"]
    os.remove(config.WATCHLIST_PATH)
    with pytest.raises(wl.Conflict):
        wl.recover()


def test_watchlists_never_touch_protected_state(tmp_path):
    assert os.path.dirname(os.path.abspath(config.WATCHLIST_PATH)) == str(tmp_path)
    protected = [os.path.join(ROOT, n) for n in (".paper_portfolio.json", ".ai_monthly_spend.json", ".live_order_ledger.json")]
    before = {p: (hashlib.sha256(file_bytes(p)).hexdigest() if os.path.exists(p) else None) for p in protected}
    real_store = os.path.join(ROOT, ".watchlists.json")
    real_before = file_bytes(real_store) if os.path.exists(real_store) else None
    a = wl.create("Iso"); wl.add_symbol(a["id"], "AAPL"); wl.rename(a["id"], "Iso2"); wl.delete(a["id"])
    after = {p: (hashlib.sha256(file_bytes(p)).hexdigest() if os.path.exists(p) else None) for p in protected}
    assert before == after
    assert (file_bytes(real_store) if os.path.exists(real_store) else None) == real_before
    assert sorted(os.listdir(tmp_path)) == ["watchlists.json", "watchlists.json.bak", "watchlists.json.lock"]


# ================================================================================================= screener: maths
def test_curated_universes_are_bounded_canonical_and_resolvable():
    for uid, u in sc.UNIVERSES.items():
        assert 0 < len(u["symbols"]) <= config.SCREENER_MAX_SYMBOLS, uid
        assert len(set(u["symbols"])) == len(u["symbols"])
        for s in u["symbols"]:
            assert wl.canonical_symbol(s) == s
    caps = sc.capabilities()
    assert {u["id"] for u in caps["universes"]} >= {"nse_large_caps", "us_large_caps", "indices_etfs", "watchlist", "custom"}
    assert caps["timeframe"] == "1d" and caps["freshness"] == "historical"


def test_price_and_change_filters():
    b = bars_from([100.0] * 5 + [110.0])
    ev = sc.evaluate(b, {"price_min": 105.0, "price_max": 120.0, "change_pct_min": 9.99, "change_min": 10.0})
    assert ev["status"] == "match" and ev["metrics"]["change_pct"] == pytest.approx(10.0)
    assert ev["metrics"]["change"] == pytest.approx(10.0) and ev["metrics"]["prev_close"] == 100.0
    assert sc.evaluate(b, {"price_max": 109.99})["status"] == "no_match"
    assert sc.evaluate(b, {"change_pct_max": 5.0})["status"] == "no_match"
    assert sc.evaluate(bars_from([100.0]), {"change_pct_min": 0.0})["status"] == "insufficient_data"   # no previous close
    assert sc.evaluate(b, {})["status"] == "match"                                                     # no filters


def test_price_vs_sma_uses_an_independent_mean():
    c = list(fixture_bars(120, seed=4)["Close"])
    b = bars_from(c)
    want = sum(c[-30:]) / 30
    ev = sc.evaluate(b, {"price_vs_sma": {"period": 30, "side": "above"}})
    assert ev["metrics"]["sma_30"] == pytest.approx(want, abs=1e-6)
    assert (ev["status"] == "match") == (c[-1] > want)
    below = sc.evaluate(b, {"price_vs_sma": {"period": 30, "side": "below"}})
    assert (below["status"] == "match") == (c[-1] < want)
    assert sc.evaluate(bars_from(c[:29]), {"price_vs_sma": {"period": 30, "side": "above"}})["status"] == "insufficient_data"


def _cross_series():
    # fast(3) crosses above slow(6) exactly at the last bar
    return [10, 10, 10, 10, 10, 10, 9, 8, 8, 8, 12]


def test_sma_cross_conditions_on_a_constructed_series():
    b = bars_from(_cross_series())
    f = lambda cond, within=1: {"sma_cross": {"fast": 3, "slow": 6, "condition": cond, "within": within}}
    c = np.array(_cross_series(), float)
    fa, sl = indicators.sma_strict(c, 3), indicators.sma_strict(c, 6)
    assert fa[-2] <= sl[-2] and fa[-1] > sl[-1]                         # the construction is what we think it is
    assert sc.evaluate(b, f("crossed_up"))["status"] == "match"
    assert sc.evaluate(b, f("above"))["status"] == "match"
    assert sc.evaluate(b, f("below"))["status"] == "no_match"
    assert sc.evaluate(b, f("crossed_down", 3))["status"] == "no_match"
    # one more bar still above: the cross is 2 bars old -> outside within=1, inside within=2
    b2 = bars_from(_cross_series() + [13])
    assert sc.evaluate(b2, f("crossed_up", 1))["status"] == "no_match"
    assert sc.evaluate(b2, f("crossed_up", 2))["status"] == "match"
    # a later cross back down cancels it
    b3 = bars_from(_cross_series() + [5, 4])
    assert sc.evaluate(b3, f("crossed_up", 5))["status"] == "no_match"
    assert sc.evaluate(b3, f("crossed_down", 5))["status"] == "match"
    # needs slow + within bars of valid values
    assert sc.evaluate(bars_from(_cross_series()[:6]), f("crossed_up"))["status"] == "insufficient_data"


def test_ema_cross_uses_the_seeded_ema():
    c = list(fixture_bars(200, seed=6)["Close"])
    b = bars_from(c)
    fa, sl = indicators.ema_seeded(c, 12), indicators.ema_seeded(c, 26)
    # independent seeded EMA
    def ref(x, n):
        out, prev, a = [None] * len(x), sum(x[:n]) / n, 2 / (n + 1)
        out[n - 1] = prev
        for i in range(n, len(x)):
            prev = a * x[i] + (1 - a) * prev
            out[i] = prev
        return out
    assert fa[-1] == pytest.approx(ref(c, 12)[-1], rel=1e-12) and sl[-1] == pytest.approx(ref(c, 26)[-1], rel=1e-12)
    ev = sc.evaluate(b, {"ema_cross": {"fast": 12, "slow": 26, "condition": "above"}})
    assert ev["metrics"]["ema_12"] == pytest.approx(fa[-1], abs=1e-6)
    assert (ev["status"] == "match") == (fa[-1] > sl[-1])


def test_rsi_filters_and_zones():
    c = list(fixture_bars(100, seed=2)["Close"])
    b = bars_from(c)
    r = float(indicators.rsi(c, 14)[-1])
    ev = sc.evaluate(b, {"rsi": {"period": 14, "min": r - 0.01, "max": r + 0.01}})
    assert ev["status"] == "match" and ev["metrics"]["rsi"] == pytest.approx(r, abs=1e-6)
    assert sc.evaluate(b, {"rsi": {"period": 14, "min": r + 0.5}})["status"] == "no_match"
    down = bars_from([100 - i for i in range(30)])
    up = bars_from([100 + i for i in range(30)])
    assert sc.evaluate(down, {"rsi": {"zone": "oversold"}})["status"] == "match"           # RSI 0
    assert sc.evaluate(down, {"rsi": {"zone": "overbought"}})["status"] == "no_match"
    assert sc.evaluate(up, {"rsi": {"zone": "overbought", "overbought": 99}})["status"] == "match"   # RSI 100
    assert sc.evaluate(bars_from(c[:14]), {"rsi": {"zone": "oversold"}})["status"] == "insufficient_data"


def test_relative_volume_definition_and_spikes():
    vols = [1000.0] * 20 + [3000.0]
    b = bars_from([100.0] * 21, vols)
    ev = sc.evaluate(b, {"rvol": {"period": 20, "min": 2.0}})
    m = ev["metrics"]
    assert m["avg_volume"] == 1000.0 and m["rvol"] == pytest.approx(3.0) and ev["status"] == "match"   # prior 20 only
    assert sc.evaluate(b, {"rvol": {"period": 20, "min": 3.01}})["status"] == "no_match"
    assert sc.evaluate(bars_from([100.0] * 20, [1000.0] * 20), {"rvol": {"min": 1}})["status"] == "insufficient_data"
    gap = list(vols); gap[5] = None
    assert sc.evaluate(bars_from([100.0] * 21, gap), {"rvol": {"min": 1}})["metrics"]["rvol"] is None
    zero = sc.evaluate(bars_from([100.0] * 21, [0.0] * 21), {"rvol": {"min": 0}})
    assert zero["metrics"]["rvol"] is None and zero["status"] == "insufficient_data"   # index: no traded volume
    assert sc.evaluate(b, {"volume_min": 3000})["status"] == "match"
    assert sc.evaluate(bars_from([1.0, 2.0], [None, None]), {"volume_min": 0})["status"] == "insufficient_data"


def test_bollinger_position_percent_b_and_squeeze():
    c = list(fixture_bars(200, seed=9)["Close"])
    b = bars_from(c)
    w = np.array(c[-20:]); mid = w.mean(); sd = w.std()                     # population std, as indicators.bollinger
    up, lo = mid + 2 * sd, mid - 2 * sd
    ev = sc.evaluate(b, {"bollinger": {"position": "inside"}})
    m = ev["metrics"]
    assert m["bb_upper"] == pytest.approx(up, abs=1e-6) and m["bb_lower"] == pytest.approx(lo, abs=1e-6)
    assert m["pctb"] == pytest.approx((c[-1] - lo) / (up - lo), abs=1e-6)
    assert m["bandwidth"] == pytest.approx((up - lo) / mid, abs=1e-6)
    assert (ev["status"] == "match") == (lo <= c[-1] <= up)
    spike = bars_from(c + [c[-1] * 1.2])
    assert sc.evaluate(spike, {"bollinger": {"position": "above_upper"}})["status"] == "match"
    assert sc.evaluate(bars_from(c + [c[-1] * 0.8]), {"bollinger": {"position": "below_lower"}})["status"] == "match"
    assert sc.evaluate(b, {"bollinger": {"pctb_min": m["pctb"] - 1e-3, "pctb_max": m["pctb"] + 1e-3}})["status"] == "match"
    # squeeze: a long volatile stretch then a very quiet one -> today's width is the 60-bar low
    noisy = list(100 + 10 * np.sin(np.arange(80)))
    quiet = [100 + 0.01 * (i % 2) for i in range(25)]
    sq = sc.evaluate(bars_from(noisy + quiet), {"bollinger": {"squeeze": True, "squeeze_lookback": 60}})
    assert sq["status"] == "match"
    assert sc.evaluate(bars_from(quiet + noisy), {"bollinger": {"squeeze": True, "squeeze_lookback": 60}})["status"] == "no_match"
    assert sc.evaluate(bars_from(noisy[:50]), {"bollinger": {"squeeze": True, "squeeze_lookback": 60}})["status"] == "insufficient_data"


def test_filter_combinations_are_and_and_a_definite_miss_beats_unknown():
    b = bars_from([100.0] * 5 + [110.0])                        # too short for SMA 50 / RSI 14
    ev = sc.evaluate(b, {"price_min": 105, "rsi": {"zone": "oversold"}})
    assert ev["status"] == "insufficient_data" and [c["pass"] for c in ev["checks"]] == [True, None]
    ev = sc.evaluate(b, {"price_min": 200, "rsi": {"zone": "oversold"}})
    assert ev["status"] == "no_match"                           # price fails for certain
    assert sc.evaluate(b, {"price_min": 105, "change_pct_min": 5})["status"] == "match"


def test_missing_metrics_are_null_never_zero():
    m = sc.evaluate(bars_from([100.0, 101.0], [None, None]), {})["metrics"]
    for k in ("rsi", "sma_50", "sma_200", "trend", "volatility_20d", "bb_upper", "pctb", "rvol", "avg_volume", "volume"):
        assert m[k] is None, k
    assert m["close"] == 101.0


def test_trend_and_volatility_definitions():
    up = bars_from([100 * 1.001 ** i for i in range(260)])
    m = sc.evaluate(up, {})["metrics"]
    assert m["trend"] == "up"
    assert sc.evaluate(bars_from([100 * 0.999 ** i for i in range(260)]), {})["metrics"]["trend"] == "down"
    c = np.array(list(fixture_bars(60, seed=3)["Close"]))
    r = np.diff(np.log(c[-21:]))
    vol = sc.evaluate(bars_from(list(c)), {})["metrics"]["volatility_20d"]
    assert vol == pytest.approx(np.std(r, ddof=1) * math.sqrt(252) * 100, rel=1e-6)


def test_no_look_ahead_future_bars_cannot_change_an_evaluation():
    c = list(fixture_bars(260, seed=11)["Close"])
    filters = {"sma_cross": {"fast": 10, "slow": 30, "condition": "above"}, "rsi": {"min": 0, "max": 100},
               "bollinger": {"position": "inside"}, "rvol": {"min": 0}, "price_vs_sma": {"period": 50, "side": "above"}}
    k = 200
    base = sc.evaluate(bars_from(c[:k]), filters)
    for tail in (c[k:], [x * 3 for x in c[k:]], [1.0] * 60):        # whatever happens later...
        assert sc.evaluate(bars_from(c[:k] + tail)[:k], filters) == base
    # ...and the as_of path removes later bars BEFORE computing
    full = bars_from(c)
    inst = md.resolve_instrument("AAPL")
    cut, _ = sc.prepare_bars(full, inst, full[k - 1]["t"], NOW)
    assert len(cut) == k and sc.evaluate(cut, filters) == base


def test_still_forming_daily_bar_is_excluded():
    b = bars_from([100.0] * 30)
    inst = md.resolve_instrument("AAPL")
    last = datetime.fromisoformat(b[-1]["t"]).replace(hour=15, tzinfo=UTC)     # 10:00 New York: session open
    kept, partial = sc.prepare_bars(b, inst, None, last)
    assert partial and len(kept) == 29
    kept, partial = sc.prepare_bars(b, inst, None, last.replace(hour=23))       # after the close
    assert not partial and len(kept) == 30


# ================================================================================================= screener: validation
@pytest.mark.parametrize("filters,msg", [
    ({"nope": 1}, "Unknown filters field"),
    ({"price_min": "10"}, "must be a number"),
    ({"price_min": True}, "must be a number"),
    ({"price_min": float("nan")}, "must be a number"),
    ({"price_min": -1}, "between"),
    ({"price_min": 10, "price_max": 5}, "minimum is greater"),
    ({"change_pct_min": -101}, "between"),
    ({"sma_cross": {"fast": 50, "slow": 20, "condition": "above"}}, "shorter"),
    ({"sma_cross": {"fast": 1, "slow": 20, "condition": "above"}}, "between 2 and 200"),
    ({"sma_cross": {"fast": 5, "slow": 201, "condition": "above"}}, "between 2 and 200"),
    ({"ema_cross": {"fast": 5, "slow": 20, "condition": "sideways"}}, "condition must be"),
    ({"sma_cross": {"fast": 5, "slow": 20, "condition": "crossed_up", "within": 21}}, "between 1 and 20"),
    ({"sma_cross": {"fast": 5.5, "slow": 20, "condition": "above"}}, "whole number"),
    ({"price_vs_sma": {"period": 20, "side": "near"}}, "side must be"),
    ({"rsi": {"min": 101}}, "between 0 and 100"),
    ({"rsi": {"period": 1, "min": 10}}, "between 2 and 100"),
    ({"rsi": {"zone": "hot"}}, "zone must be"),
    ({"rsi": {"zone": "oversold", "oversold": 80, "overbought": 70}}, "below the overbought"),
    ({"rvol": {"period": 4, "min": 1}}, "between 5 and 100"),
    ({"bollinger": {"k": 5, "position": "inside"}}, "between 0.5 and 4"),
    ({"bollinger": {"position": "middle"}}, "position must be"),
    ({"bollinger": {"squeeze": "yes"}}, "true or false"),
    ({"bollinger": {"squeeze": True, "squeeze_lookback": 10}}, "between 20 and 200"),
    ("price>5", "must be an object"),
])
def test_invalid_filters_are_rejected(filters, msg):
    with pytest.raises(sc.ScreenerError) as e:
        sc.normalize_filters(filters)
    assert msg in str(e.value)


def test_boundary_values_are_accepted():
    f = sc.normalize_filters({"sma_cross": {"fast": 2, "slow": 200, "condition": "crossed_down", "within": 20},
                              "rsi": {"period": 100, "min": 0, "max": 100}, "rvol": {"period": 100, "min": 0, "max": 1000},
                              "bollinger": {"period": 5, "k": 0.5, "squeeze": True, "squeeze_lookback": 200},
                              "price_min": 0, "price_max": 1e7, "change_pct_min": -100, "change_pct_max": 1000})
    assert f["sma_cross"]["within"] == 20 and f["bollinger"]["squeeze_lookback"] == 200
    assert sc.normalize_filters({"rsi": {"period": 14}}) == {}                  # a period alone filters nothing
    assert sc.normalize_filters({"price_min": None}) == {}


@pytest.mark.parametrize("body,msg", [
    ([], "JSON object"),
    ({"universe": "everything"}, "universe must be"),
    ({}, "universe is required"),
    ({"universe": "custom"}, "non-empty list"),
    ({"universe": "custom", "symbols": ["BAD$"]}, "Invalid symbol"),
    ({"universe": "custom", "symbols": [f"S{i}" for i in range(51)]}, "at most 50"),
    ({"universe": "us_large_caps", "symbols": ["AAPL"]}, "only used with the custom"),
    ({"universe": "us_large_caps", "extra": 1}, "Unknown request field"),
    ({"universe": "us_large_caps", "as_of": "2025-13-01"}, "not a valid calendar date"),
    ({"universe": "us_large_caps", "as_of": "03/01/2025"}, "a date like"),
    ({"universe": "us_large_caps", "as_of": "2025-03-04"}, "future"),
    ({"universe": "us_large_caps", "as_of": "2023-01-01"}, "within the last year"),
    ({"universe": "configured"}, "No server-configured"),
])
def test_invalid_scan_requests(svc, body, msg):
    with pytest.raises(sc.ScreenerError) as e:
        sc.resolve_request(body)
    assert msg in str(e.value)


def test_universe_expansion_is_bounded_for_watchlists_and_configured_lists(svc, monkeypatch):
    a = wl.create("Big")
    for i in range(10):
        wl.add_symbol(a["id"], f"W{i}")
    monkeypatch.setattr(config, "SCREENER_MAX_SYMBOLS", 5)
    with pytest.raises(sc.ScreenerError):
        sc.resolve_request({"universe": "watchlist", "watchlist_id": a["id"]})
    monkeypatch.setattr(config, "SCREENER_CUSTOM_UNIVERSE", "AAPL, msft,BAD$,AAPL," + ",".join(f"X{i}" for i in range(20)))
    conf = sc.configured_universe()
    assert conf[:2] == ["AAPL", "MSFT"] and len(conf) <= 5 and "BAD$" not in conf
    with pytest.raises(wl.NotFound):
        sc.resolve_request({"universe": "watchlist", "watchlist_id": "wl_nope"})
    empty = sc.resolve_request({"universe": "custom", "symbols": ["aapl", "AAPL", "aapl "]})
    assert empty["symbols"] == ["AAPL"]                                         # de-duplicated


# ================================================================================================= screener: scan engine
def test_scan_reports_each_failure_kind_without_aborting(svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_CONCURRENCY", 1)
    svc["errors"] = {"NODATA": "No data found for NODATA", "BROKEN": "upstream exploded token=abc123 at C:\\Users\\x\\f.py"}
    svc["frames"]["SHORT"] = fixture_bars(10, seed=2)
    bad = fixture_bars(60, seed=2).copy()
    bad.loc[bad.index[:30], "High"] = 0.5                         # impossible OHLC rows are dropped, not repaired
    svc["frames"]["DIRTY"] = bad
    out = sc.run_scan(req(symbols=["AAA", "NODATA", "BROKEN", "SHORT", "DIRTY"],
                          filters={"rsi": {"min": 0}}), svc=svc["svc"], now=NOW)
    st = {r["symbol"]: r for r in out["rows"]}
    assert st["AAA"]["status"] == "match" and st["AAA"]["evaluated_bar"] == "2025-02-24"
    assert st["NODATA"]["status"] == "no_data"
    assert st["BROKEN"]["status"] == "provider_error"
    assert "abc123" not in st["BROKEN"]["reason"] and "Users" not in st["BROKEN"]["reason"]
    assert st["SHORT"]["status"] == "insufficient_data" and "10 bars" in st["SHORT"]["reason"]
    assert st["SHORT"]["metrics"]["rsi"] is None
    assert st["DIRTY"]["dropped_bars"] == 30 and st["DIRTY"]["bars_available"] == 30
    assert out["status"] == "complete" and out["counts"]["total"] == 5 and out["counts"]["evaluated"] == 3
    assert [r["symbol"] for r in out["rows"]] == ["AAA", "NODATA", "BROKEN", "SHORT", "DIRTY"]   # universe order
    assert out["freshness"] == "historical" and out["timeframe"] == "1d"


def test_rate_limit_stops_further_downloads_but_cached_symbols_still_evaluate(svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_CONCURRENCY", 1)
    sc.run_scan(req(symbols=["ZZZ"]), svc=svc["svc"], now=NOW)              # ZZZ is now cached
    svc["calls"].clear()
    svc["errors"] = {"BBB": "429 Too Many Requests"}
    out = sc.run_scan(req(symbols=["AAA", "BBB", "CCC", "ZZZ"]), svc=svc["svc"], now=NOW)
    st = {r["symbol"]: r["status"] for r in out["rows"]}
    assert st == {"AAA": "match", "BBB": "rate_limited", "CCC": "skipped", "ZZZ": "match"}
    assert "CCC" not in [c[0] for c in svc["calls"]]                        # never requested
    assert out["status"] == "partial" and any("rate-limited" in n for n in out["notes"])


def test_fetch_budget_skips_extra_uncached_symbols_and_a_rescan_continues(svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_MAX_FETCHES", 3)
    syms = ["S1", "S2", "S3", "S4", "S5"]
    out = sc.run_scan(req(symbols=syms), svc=svc["svc"], now=NOW)
    assert out["provider_requests"] == 3 and out["counts"]["skipped"] == 2 and out["status"] == "partial"
    assert len(svc["calls"]) == 3
    assert all("limit of 3 downloads" in r["reason"] for r in out["rows"] if r["status"] == "skipped")
    out2 = sc.run_scan(req(symbols=syms), svc=svc["svc"], now=NOW)
    assert out2["status"] == "complete" and out2["provider_requests"] == 2 and out2["cache_hits"] == 3
    assert len(svc["calls"]) == 5


def test_repeated_scans_and_the_chart_share_one_cache(svc):
    tf, rng = cd.resolve_timeframe("1d", "1y")
    cd.build_chart("AAA", tf, rng, {}, svc=svc["svc"])                     # Research chart, Daily / 1y
    assert len(svc["calls"]) == 1
    out = sc.run_scan(req(symbols=["AAA"]), svc=svc["svc"], now=NOW)
    assert out["provider_requests"] == 0 and out["cache_hits"] == 1 and len(svc["calls"]) == 1
    assert out["rows"][0]["from_cache"] is True
    sc.run_scan(req(symbols=["AAA"]), svc=svc["svc"], now=NOW)
    assert len(svc["calls"]) == 1


def test_downloads_never_exceed_the_concurrency_limit(svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_CONCURRENCY", 4)
    monkeypatch.setattr(sc, "_FETCH_SEM", threading.BoundedSemaphore(2))     # process-wide download limit
    svc["delay"] = 0.05
    out = sc.run_scan(req(symbols=[f"C{i}" for i in range(8)]), svc=svc["svc"], now=NOW)
    assert out["counts"]["match"] == 8 and svc["max_inflight"] <= 2


def test_deadline_marks_remaining_symbols_skipped(svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_SCAN_DEADLINE_SECONDS", -1)
    out = sc.run_scan(req(symbols=["AAA", "BBB"]), svc=svc["svc"], now=NOW)
    assert out["counts"]["skipped"] == 2 and not svc["calls"] and out["status"] == "partial"


def test_as_of_scan_evaluates_the_requested_bar_only(svc):
    out = sc.run_scan(req(symbols=["AAA"], as_of="2025-01-15"), svc=svc["svc"], now=NOW)
    r = out["rows"][0]
    assert r["evaluated_bar"] == "2025-01-15" and out["as_of"] == "2025-01-15"
    closes = list(fixture_bars(300, seed=1)["Close"])
    dates = [d.strftime("%Y-%m-%d") for d in fixture_bars(300, seed=1).index]
    assert r["metrics"]["close"] == pytest.approx(closes[dates.index("2025-01-15")], abs=1e-6)


# ================================================================================================= API
def test_capabilities_route(client):
    caps = client.get("/api/v2/screener/capabilities").get_json()
    assert caps["limits"]["max_symbols"] == config.SCREENER_MAX_SYMBOLS and caps["bounds"]["period"] == [2, 200]


def test_scan_api_runs_as_a_job_with_progress_and_a_result(client, svc):
    a = client.post("/api/v2/watchlists", json={"name": "Scan me"}).get_json()
    for s in ("AAA", "BBB", "CCC"):
        assert client.post(f"/api/v2/watchlists/{a['id']}/symbols", json={"symbol": s}).status_code == 201
    job, res = run_job(client, {"universe": "watchlist", "watchlist_id": a["id"], "filters": {"price_min": 1}})
    assert job["status"] == "done" and job["kind"] == "screener"
    assert job["progress"] == {"total": 3, "done": 3, "provider_requests": 3, "cache_hits": 0}
    assert res["universe"]["label"] == "Watchlist: Scan me" and res["counts"]["match"] == 3
    assert {r["symbol"] for r in res["rows"]} == {"AAA", "BBB", "CCC"}
    assert client.get("/api/v2/screener/result?key=screener|nope").status_code == 404
    assert client.get("/api/v2/screener/result?key=../../etc").status_code == 404


def test_scan_api_validation_errors_make_no_provider_call(client, svc):
    for body, status in (({"universe": "custom", "symbols": ["BAD$"]}, 400), ({"universe": "x"}, 400),
                         ({"universe": "us_large_caps", "filters": {"rsi": {"min": 500}}}, 400),
                         ({"universe": "watchlist", "watchlist_id": "wl_missing"}, 404)):
        r = client.post("/api/v2/screener/scan", json=body)
        assert r.status_code == status and r.get_json()["error"] in ("invalid_input", "not_found")
    r = client.post("/api/v2/screener/scan", data="x" * 20000, content_type="application/json")
    assert r.status_code == 400
    assert not svc["calls"]


def test_scan_requires_csrf_and_is_rate_limited(client, svc, monkeypatch):
    import app as webapp
    raw = webapp.app.test_client()
    assert raw.post("/api/v2/screener/scan", json={"universe": "us_large_caps"}).status_code == 403
    monkeypatch.setattr(config, "WEBAPP_EXPENSIVE_RPM", 2)
    svc["frames"]["Q"] = fixture_bars(5)
    codes = [client.post("/api/v2/screener/scan", json={"universe": "custom", "symbols": ["Q"]}).status_code for _ in range(3)]
    assert codes[:2] == [202, 202] and codes[2] == 429


def test_identical_in_flight_scans_share_one_job(client, svc):
    svc["gate"] = threading.Event()
    body = {"universe": "custom", "symbols": ["G1", "G2"]}
    a = client.post("/api/v2/screener/scan", json=body).get_json()
    b = client.post("/api/v2/screener/scan", json=body).get_json()
    assert a["id"] == b["id"]
    svc["gate"].set()
    assert fs.wait_for(fs.get_job(a["id"]), 20)
    assert len([c for c in svc["calls"] if c[0] in ("G1", "G2")]) == 2


def test_cancelled_scan_keeps_its_partial_rows(client, svc, monkeypatch):
    monkeypatch.setattr(config, "SCREENER_CONCURRENCY", 1)
    svc["gate"] = threading.Event()
    r = client.post("/api/v2/screener/scan", json={"universe": "custom", "symbols": ["K1", "K2", "K3"]}).get_json()
    deadline = time.time() + 5
    while not svc["calls"] and time.time() < deadline:
        time.sleep(0.01)
    assert client.post(f"/api/v2/jobs/{r['id']}/cancel").get_json()["cancel_requested"]
    svc["gate"].set()
    job = fs.get_job(r["id"])
    assert fs.wait_for(job, 20)
    j = client.get(f"/api/v2/jobs/{r['id']}").get_json()
    assert j["status"] == "cancelled" and j["result_key"]
    res = client.get(f"/api/v2/screener/result?key={j['result_key']}").get_json()
    st = [row["status"] for row in res["rows"]]
    assert res["status"] == "cancelled" and st[0] == "match" and st[1:] == ["skipped", "skipped"]


def test_watchlist_api_lifecycle_and_status_codes(client):
    r = client.get("/api/v2/watchlists")
    assert r.status_code == 200 and r.get_json()["limits"]["max_symbols"] == config.WATCHLIST_MAX_SYMBOLS
    r = client.post("/api/v2/watchlists", json={"name": "Momentum"})
    assert r.status_code == 201
    w = r.get_json()
    assert client.post("/api/v2/watchlists", json={"name": "momentum"}).status_code == 409
    assert client.post("/api/v2/watchlists", json={"name": ""}).status_code == 400
    assert client.post("/api/v2/watchlists", json=["x"]).status_code == 400
    r = client.post(f"/api/v2/watchlists/{w['id']}/symbols", json={"symbol": "nse:infy"})
    assert r.status_code == 201 and r.get_json()["symbols"] == ["NSE:INFY"]
    assert client.post(f"/api/v2/watchlists/{w['id']}/symbols", json={"symbol": "INFY.NS"}).get_json()["error"] == "duplicate_symbol"
    assert client.post(f"/api/v2/watchlists/{w['id']}/symbols", json={"symbol": "B@D"}).status_code == 400
    assert client.post("/api/v2/watchlists/wl_nope/symbols", json={"symbol": "AAPL"}).status_code == 404
    rev = client.get(f"/api/v2/watchlists/{w['id']}").get_json()["revision"]
    assert client.put(f"/api/v2/watchlists/{w['id']}", json={"name": "Mom", "revision": rev - 1}).status_code == 409
    r = client.put(f"/api/v2/watchlists/{w['id']}", json={"name": "Mom", "revision": rev})
    assert r.status_code == 200 and r.get_json()["name"] == "Mom"
    assert client.delete(f"/api/v2/watchlists/{w['id']}/symbols/NSE%3AINFY").get_json()["symbols"] == []
    assert client.delete(f"/api/v2/watchlists/{w['id']}/symbols/AAPL").status_code == 404
    assert client.delete(f"/api/v2/watchlists/{w['id']}?revision=abc").status_code == 400
    assert client.post(f"/api/v2/watchlists/{w['id']}/default").get_json()["is_default"]
    assert client.delete(f"/api/v2/watchlists/{w['id']}").get_json()["default_id"] == wl.DEFAULT_ID
    assert client.delete(f"/api/v2/watchlists/{wl.DEFAULT_ID}").status_code == 409


def test_watchlist_writes_require_csrf_and_gets_write_nothing(client):
    import app as webapp
    raw = webapp.app.test_client()
    for method, url in (("post", "/api/v2/watchlists"), ("put", f"/api/v2/watchlists/{wl.DEFAULT_ID}"),
                        ("delete", f"/api/v2/watchlists/{wl.DEFAULT_ID}"),
                        ("post", f"/api/v2/watchlists/{wl.DEFAULT_ID}/symbols"), ("post", "/api/v2/watchlists/recover")):
        assert getattr(raw, method)(url, json={"name": "x", "symbol": "AAPL"}).status_code == 403
    client.get("/api/v2/watchlists"); client.get(f"/api/v2/watchlists/{wl.DEFAULT_ID}")
    assert not os.path.exists(config.WATCHLIST_PATH) and not os.path.exists(config.WATCHLIST_PATH + ".lock")
    cross = client.post("/api/v2/watchlists", json={"name": "Evil"}, headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403


def test_watchlist_write_rate_limit(client, monkeypatch):
    from webapp import api_v2
    monkeypatch.setattr(api_v2, "WATCHLIST_WRITE_RPM", 3)
    codes = [client.post(f"/api/v2/watchlists/{wl.DEFAULT_ID}/symbols", json={"symbol": f"R{i}"}).status_code for i in range(4)]
    assert codes == [201, 201, 201, 429]
    assert client.get("/api/v2/watchlists").status_code == 200              # reads are not limited


def test_persistence_errors_are_safe_and_recoverable_through_the_api(client, monkeypatch):
    with open(config.WATCHLIST_PATH, "wb") as f:
        f.write(b"{oops")
    r = client.get("/api/v2/watchlists")
    assert r.status_code == 503 and r.get_json()["error"] == "state_unreadable"
    body = r.get_data(as_text=True)
    assert str(config.WATCHLIST_PATH) not in body and "oops" not in body
    r = client.post("/api/v2/watchlists/recover")
    assert r.status_code == 200 and r.get_json()["recovered_from"] == "fresh"
    assert os.path.dirname(str(config.WATCHLIST_PATH)) not in r.get_data(as_text=True)
    assert client.post("/api/v2/watchlists/recover").status_code == 409
    monkeypatch.setattr(json_store, "atomic_write", lambda *a, **k: (_ for _ in ()).throw(wl.StorageError("Could not save watchlists (OSError). Nothing was changed.")))
    r = client.post("/api/v2/watchlists", json={"name": "Nope"})
    assert r.status_code == 500 and r.get_json()["error"] == "storage_error"


def test_screener_and_watchlist_responses_never_leak_secrets_or_paths(client, svc, monkeypatch):
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "sekrit-token-value")
    svc["errors"] = {"LEAK": "failed for https://api.example/u?apikey=SEKRIT with password=hunter2 in /home/alice/app"}
    job, res = run_job(client, {"universe": "custom", "symbols": ["LEAK", "AAA"]})
    text = json.dumps(res) + json.dumps(job) + client.get("/api/v2/watchlists").get_data(as_text=True)
    for s in ("SEKRIT", "hunter2", "/home/alice", "sekrit-token-value", str(config.WATCHLIST_PATH), ROOT):
        assert s not in text, s


def test_new_routes_cannot_trade_or_touch_portfolio_state(client, svc, tmp_path):
    from webapp.app import app
    rules = {str(r): r.methods - {"HEAD", "OPTIONS"} for r in app.url_map.iter_rules()
             if "/screener" in str(r) or "/watchlists" in str(r)}
    assert rules["/api/v2/screener/capabilities"] == {"GET"} and rules["/api/v2/screener/result"] == {"GET"}
    import inspect
    for mod in (sc, wl):
        src = inspect.getsource(mod)
        for word in ("place_order", "paper_broker", "order_ledger", "trade_executor", "PAPER_PORTFOLIO_PATH"):
            assert word not in src, (mod.__name__, word)
    run_job(client, {"universe": "custom", "symbols": ["AAA"]})
    assert not os.path.exists(tmp_path / "paper.json") and not os.path.exists(tmp_path / "log.csv")


def test_short_scan_jobs_never_evict_a_running_forecast_job(monkeypatch):
    monkeypatch.setattr(fs, "_MAX_JOBS", 5)
    fs.JOBS.clear()
    running = fs._new_job("forecast", "f|x")
    running["status"] = "running"
    for i in range(12):
        j = fs._new_job("screener", f"screener|{i}")
        j["status"] = "done"
    assert running["id"] in fs.JOBS and len(fs.JOBS) == 5
    fs.JOBS.clear()


def test_zero_only_volume_series_reports_unknown_for_all_volume_filters():
    zero_vol = bars_from([100.0] * 21, [0.0] * 21)
    ev = sc.evaluate(zero_vol, {"volume_min": 1})
    assert ev["metrics"]["volume"] is None and ev["status"] == "insufficient_data"
    partial_zero = bars_from([100.0] * 21, [500.0] * 20 + [0.0])
    ev2 = sc.evaluate(partial_zero, {"volume_min": 1})
    assert ev2["metrics"]["volume"] == 0.0 and ev2["status"] == "no_match"


def test_watchlist_and_screener_api_reject_unknown_fields_bad_json_and_unicode_digits(client):
    assert client.post("/api/v2/watchlists", json={"name": "Tech", "extra": 1}).status_code == 400
    assert client.put(f"/api/v2/watchlists/{wl.DEFAULT_ID}", json={"name": "Tech", "revison": 0}).status_code == 400
    assert client.post(f"/api/v2/watchlists/{wl.DEFAULT_ID}/symbols", json={"symbol": "AAPL", "extra": 1}).status_code == 400
    assert client.post(f"/api/v2/watchlists/{wl.DEFAULT_ID}/default", json={"extra": 1}).status_code == 400
    assert client.post("/api/v2/watchlists/recover", json={"extra": 1}).status_code == 400
    assert client.post("/api/v2/watchlists", data="{bad", content_type="application/json").status_code == 400
    assert client.post("/api/v2/screener/scan", data="{bad", content_type="application/json").status_code == 400
    assert client.delete(f"/api/v2/watchlists/{wl.DEFAULT_ID}?revision=٢").status_code == 400
