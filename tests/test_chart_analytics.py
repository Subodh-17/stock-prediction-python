"""Interactive chart data layer (chart_data.py, /api/v2/chart*): indicator maths, candle normalisation, timeframes,
time zones, benchmark normalisation, API validation, provider failures and caching.

Fully offline: the history source (data_sources.yfinance_source.fetch) is replaced by deterministic synthetic frames and
the quote provider list is empty, so no request can leave the process. No broker, portfolio or AI-spend state is touched.
"""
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
import indicators                            # noqa: E402
import market_data as md                     # noqa: E402
from tests.v17_helpers import fixture_bars   # noqa: E402

UTC = timezone.utc


# ------------------------------------------------------------------------------------------------ helpers
def frame(rows, index):
    return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=pd.DatetimeIndex(index))


def daily_bars(closes):
    return [{"t": f"2024-01-{i + 1:02d}", "ts": i, "day": f"2024-01-{i + 1:02d}", "o": c, "h": c, "l": c, "c": c, "v": 1000.0}
            for i, c in enumerate(closes)]


@pytest.fixture
def svc(monkeypatch, tmp_path):
    """Isolated market-data service + a counting fake history source."""
    import data_sources.yfinance_source as ys
    monkeypatch.setattr(config, "PAPER_PORTFOLIO_PATH", str(tmp_path / "paper.json"))
    monkeypatch.setattr(config, "TRADE_LOG_PATH", str(tmp_path / "log.csv"))
    state = {"calls": [], "frames": {}, "default": fixture_bars(300, seed=1), "error": None}

    def fake_fetch(ticker, period, interval, max_retries=None, timeout=None, keep_tz=False):
        state["calls"].append((ticker, period, interval, keep_tz))
        if state["error"] is not None:
            raise state["error"]
        return state["frames"].get((ticker, interval), state["default"]).copy()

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
    return webapp.app.test_client()


# ------------------------------------------------------------------------------------------------ indicator maths
# Wilder's RSI(14) on the widely used 33-close teaching dataset. Asserted against (1) the exact arithmetic of the first
# value and (2) an independent implementation of Wilder smoothing, not against a transcribed table.
WILDER_CLOSES = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
                 46.00, 46.03, 46.41, 46.22, 45.64, 46.21, 46.25, 45.71, 46.45, 45.78, 45.35, 44.03, 44.18, 44.22, 44.57,
                 43.42, 42.66, 43.13]


def _wilder_rsi_reference(closes, n):
    """Independent Wilder RSI: explicit loops, no numpy, written from the textbook definition."""
    out = [None] * len(closes)
    ch = [b - a for a, b in zip(closes, closes[1:])]
    if len(ch) < n:
        return out
    ag = sum(max(c, 0) for c in ch[:n]) / n
    al = sum(max(-c, 0) for c in ch[:n]) / n
    rsi = lambda g, l: 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    out[n] = rsi(ag, al)
    for i in range(n, len(ch)):
        ag = (ag * (n - 1) + max(ch[i], 0)) / n
        al = (al * (n - 1) + max(-ch[i], 0)) / n
        out[i + 1] = rsi(ag, al)
    return out


def test_rsi_matches_exact_arithmetic_and_an_independent_implementation():
    r = indicators.rsi(WILDER_CLOSES, 14)
    assert all(math.isnan(v) for v in r[:14])                       # needs 14 changes = 15 closes
    # first value by hand: gains over the first 14 changes sum to 3.34, losses to 1.40
    assert r[14] == pytest.approx(100 - 100 / (1 + (3.34 / 14) / (1.40 / 14)), abs=1e-9)
    assert round(float(r[14]), 2) == 70.46
    ref = _wilder_rsi_reference(WILDER_CLOSES, 14)
    assert all(abs(a - b) < 1e-9 for a, b in zip(r[14:], ref[14:]))
    c = list(fixture_bars(300, seed=8)["Close"])
    for n in (2, 9, 14, 30):
        ours, ref = indicators.rsi(c, n), _wilder_rsi_reference(c, n)
        assert all((b is None and math.isnan(a)) or abs(a - b) < 1e-9 for a, b in zip(ours, ref)), n


def test_rsi_bounds_and_one_sided_moves():
    up = indicators.rsi(np.arange(1, 40, dtype=float), 14)
    assert np.nanmin(up) == 100.0                                    # no losses -> 100 (Wilder / common convention)
    down = indicators.rsi(np.arange(40, 1, -1, dtype=float), 14)
    assert np.nanmax(down) == 0.0
    rnd = indicators.rsi(fixture_bars(300, seed=7)["Close"].to_numpy(), 14)
    vals = rnd[np.isfinite(rnd)]
    assert len(vals) == 300 - 14 and vals.min() >= 0 and vals.max() <= 100


def test_sma_known_values_and_warm_up():
    s = indicators.sma_strict([1, 2, 3, 4, 5, 6], 3)
    assert np.isnan(s[:2]).all() and list(s[2:]) == [2.0, 3.0, 4.0, 5.0]


def test_sma_matches_pandas_rolling_mean():
    c = fixture_bars(400, seed=2)["Close"]
    for n in (2, 20, 50, 200):
        ours = indicators.sma_strict(c.to_numpy(), n)
        ref = c.rolling(n, min_periods=n).mean().to_numpy()
        assert np.allclose(ours, ref, equal_nan=True, rtol=0, atol=1e-9), n


def test_sma_strict_voids_windows_that_contain_a_missing_value():
    s = indicators.sma_strict([1, 2, np.nan, 4, 5, 6, 7], 3)
    assert np.isnan(s[:5]).all() and list(s[5:]) == [5.0, 6.0]


def test_ema_known_values_hand_computed():
    # n=3 -> alpha 0.5, seed = mean(2, 4, 6) = 4; then 0.5*8+0.5*4 = 6; 0.5*10+0.5*6 = 8
    e = indicators.ema_seeded([2, 4, 6, 8, 10], 3)
    assert np.isnan(e[:2]).all() and list(e[2:]) == [4.0, 6.0, 8.0]


def test_ema_matches_an_independent_recursive_implementation():
    c = fixture_bars(300, seed=4)["Close"].to_numpy()
    for n in (5, 12, 26, 100):
        a = 2 / (n + 1)
        ref = [float("nan")] * (n - 1) + [sum(c[:n]) / n]
        for x in c[n:]:
            ref.append(a * x + (1 - a) * ref[-1])
        assert np.allclose(indicators.ema_seeded(c, n), ref, equal_nan=True, atol=1e-9), n
    # and, after the seed, it is pandas' recursive (adjust=False) EMA restarted from the seed
    s = pd.Series(np.r_[np.mean(c[:12]), c[12:]]).ewm(span=12, adjust=False).mean().to_numpy()
    assert np.allclose(indicators.ema_seeded(c, 12)[11:], s, atol=1e-9)


def test_bollinger_matches_pandas_population_std():
    c = fixture_bars(300, seed=5)["Close"]
    lo, mid, up = indicators.bollinger(c.to_numpy(), 20, 2.0)
    m = c.rolling(20).mean()
    sd = c.rolling(20).std(ddof=0)
    assert np.allclose(mid, m, equal_nan=True, atol=1e-9)
    assert np.allclose(up, m + 2 * sd, equal_nan=True, atol=1e-9) and np.allclose(lo, m - 2 * sd, equal_nan=True, atol=1e-9)
    lo3, _, up3 = indicators.bollinger(c.to_numpy(), 20, 3.0)
    assert np.allclose((up3 - lo3)[19:], 1.5 * (up - lo)[19:])


def test_indicators_have_no_look_ahead_appending_bars_never_changes_history():
    full = fixture_bars(260, seed=9)
    bars = [{"t": str(i), "ts": i, "day": str(i), "o": r.Open, "h": r.High, "l": r.Low, "c": r.Close, "v": r.Volume}
            for i, r in enumerate(full.itertuples())]
    spec = {"sma": [20, 50], "ema": [21], "bb": (20, 2.0), "rsi": 14, "vma": 20}
    whole = cd.compute_indicators(bars, spec)
    prefix = cd.compute_indicators(bars[:180], spec)
    for w, p in zip(whole, prefix):
        for k in w["lines"]:
            assert w["lines"][k][:180] == p["lines"][k], (w["id"], k)


def test_indicators_are_deterministic():
    bars = daily_bars(list(fixture_bars(120, seed=3)["Close"]))
    spec = {"sma": [10], "ema": [10], "bb": (20, 2.0), "rsi": 14, "vma": 10}
    assert cd.compute_indicators(bars, spec) == cd.compute_indicators(bars, spec)


def test_insufficient_history_is_explicit_and_draws_nothing():
    bars = daily_bars([10, 11, 12, 13, 14])
    out = {e["id"]: e for e in cd.compute_indicators(bars, {"sma": [20], "ema": [3], "bb": (20, 2.0), "rsi": 14, "vma": 3})}
    assert out["sma:20"]["status"] == "insufficient_data" and out["sma:20"]["bars_needed"] == 20
    assert out["sma:20"]["bars_available"] == 5 and set(out["sma:20"]["lines"]["value"]) == {None}
    assert out["rsi:14"]["status"] == "insufficient_data" and out["rsi:14"]["bars_needed"] == 15
    assert out["bb:20,2.0"]["status"] == "insufficient_data"
    assert out["ema:3"]["status"] == "ok" and out["ema:3"]["first_valid_index"] == 2
    assert out["ema:3"]["lines"]["value"][:2] == [None, None]


def test_volume_average_ignores_nothing_and_invents_nothing():
    bars = daily_bars([10.0] * 6)
    bars[2]["v"] = None
    vma = cd.compute_indicators(bars, {"vma": 2})[0]["lines"]["value"]
    assert vma == [None, 1000.0, None, None, 1000.0, 1000.0]          # a missing volume voids its windows


def test_indicator_output_is_json_safe():
    bars = daily_bars(list(fixture_bars(60, seed=1)["Close"]))
    for e in cd.compute_indicators(bars, {"sma": [5], "ema": [5], "bb": (20, 2.0), "rsi": 14, "vma": 5}):
        for line in e["lines"].values():
            assert all(v is None or math.isfinite(v) for v in line)


# ------------------------------------------------------------------------------------------------ parameters
@pytest.mark.parametrize("args,msg", [
    ({"sma": "20,20"}, "Duplicate"), ({"sma": "1"}, "between"), ({"sma": "401"}, "between"),
    ({"sma": "5,10,20,50"}, "At most"), ({"sma": "20;drop"}, "comma-separated"), ({"ema": "-5"}, "comma-separated"),
    ({"ema": "1.5"}, "comma-separated"), ({"rsi": "1"}, "between"), ({"rsi": "abc"}, "whole-number"),
    ({"bb": "20"}, "period,multiplier"), ({"bb": "20,9"}, "multiplier"), ({"bb": "2,2"}, "Bollinger period"),
    ({"vma": "0"}, "between"), ({"sma": "1" * 50}, "comma-separated"),
])
def test_invalid_indicator_parameters_are_rejected(args, msg):
    with pytest.raises(cd.ChartRequestError, match=msg):
        cd.parse_indicator_spec(args)


def test_valid_indicator_parameters_parse():
    spec = cd.parse_indicator_spec({"sma": "20, 50", "ema": "9", "bb": "20,2.5", "rsi": "14", "vma": "20"})
    assert spec == {"sma": [20, 50], "ema": [9], "bb": (20, 2.5), "rsi": 14, "vma": 20}
    assert cd.parse_indicator_spec({}) == {"sma": [], "ema": [], "bb": None, "rsi": None, "vma": None}


def test_timeframes_only_offer_ranges_inside_the_providers_limits():
    assert set(cd.TIMEFRAMES) == {"1m", "5m", "15m", "30m", "1h", "1d", "1w"}
    days = {"1d": 1, "5d": 5, "1mo": 31, "3mo": 92, "6mo": 183, "1y": 366}
    assert all(days[r] <= 7 for r in cd.TIMEFRAMES["1m"].ranges)
    for tf in ("5m", "15m", "30m"):
        assert all(days[r] <= 60 for r in cd.TIMEFRAMES[tf].ranges)
    assert all(days[r] <= 730 for r in cd.TIMEFRAMES["1h"].ranges)
    for tf in cd.TIMEFRAMES.values():
        assert tf.default_range in tf.ranges
    assert cd.resolve_timeframe(None, None)[0].id == "1d"
    with pytest.raises(cd.ChartRequestError, match="not available"):
        cd.resolve_timeframe("1m", "1y")
    with pytest.raises(cd.ChartRequestError, match="timeframe must be one of"):
        cd.resolve_timeframe("4h", None)


# ------------------------------------------------------------------------------------------------ candle normalisation
def test_malformed_rows_are_dropped_and_counted_never_repaired():
    idx = pd.bdate_range("2024-01-01", periods=8)
    rows = [[10, 11, 9, 10.5, 100],          # ok
            [np.nan, 11, 9, 10, 100],        # NaN
            [10, np.inf, 9, 10, 100],        # inf
            [10, 11, 9, 0, 100],             # zero price
            [10, 9, 9.5, 10, 100],           # high below low/open/close
            [10, 12, 10.5, 11, 100],         # low above open
            [10, 11, 9, 10, -5],             # negative volume -> volume null, bar kept
            [10, 11, 9, 10, np.nan]]         # missing volume -> volume null, bar kept
    bars, q = cd.normalize_candles(frame(rows, idx), tz_name="America/New_York", intraday=False)
    assert q["input_rows"] == 8 and q["output_rows"] == 3
    assert q["dropped"] == {"missing_columns": 0, "non_finite": 2, "non_positive": 1, "ohlc_inconsistent": 2,
                            "duplicate_timestamp": 0, "invalid_time": 0}
    assert q["volume_missing"] == 2 and [b["v"] for b in bars] == [100.0, None, None]
    assert all(b["l"] <= min(b["o"], b["c"]) and b["h"] >= max(b["o"], b["c"]) for b in bars)


def test_missing_fields_and_empty_frames():
    bars, q = cd.normalize_candles(pd.DataFrame({"Close": [1.0]}, index=pd.DatetimeIndex(["2024-01-02"])),
                                   tz_name="UTC", intraday=False)
    assert bars == [] and q["dropped"]["missing_columns"] == 1
    assert cd.normalize_candles(None, tz_name="UTC", intraday=False)[0] == []
    assert cd.normalize_candles(pd.DataFrame(), tz_name="UTC", intraday=False)[0] == []
    no_vol = pd.DataFrame({"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0]}, index=pd.DatetimeIndex(["2024-01-02"]))
    bars, q = cd.normalize_candles(no_vol, tz_name="UTC", intraday=False)
    assert bars[0]["v"] is None and q["volume_missing"] == 1


def test_duplicate_timestamps_keep_the_last_row_and_unsorted_input_is_sorted():
    idx = pd.DatetimeIndex(["2024-01-03", "2024-01-02", "2024-01-03", "2024-01-04"])
    rows = [[10, 11, 9, 10, 1], [20, 21, 19, 20, 2], [30, 31, 29, 30, 3], [40, 41, 39, 40, 4]]
    bars, q = cd.normalize_candles(frame(rows, idx), tz_name="America/New_York", intraday=False)
    assert [b["t"] for b in bars] == ["2024-01-02", "2024-01-03", "2024-01-04"]
    assert bars[1]["c"] == 30 and q["dropped"]["duplicate_timestamp"] == 1 and q["unsorted_input"]


def test_unparseable_timestamps_are_dropped():
    df = frame([[1, 1, 1, 1, 1], [2, 2, 2, 2, 2]], ["2024-01-02", "2024-01-03"])
    df.index = pd.Index(["2024-01-02", "not a date"])
    bars, q = cd.normalize_candles(df, tz_name="UTC", intraday=False)
    assert len(bars) == 1 and q["dropped"]["invalid_time"] == 1


def test_intraday_aware_index_is_converted_to_the_exchange_zone():
    # 03:45 UTC = 09:15 IST: an NSE opening bar delivered in UTC must be shown at 09:15 exchange time
    idx = pd.DatetimeIndex(["2024-03-01 03:45", "2024-03-01 03:50"]).tz_localize("UTC")
    bars, _ = cd.normalize_candles(frame([[1, 1, 1, 1, 1]] * 2, idx), tz_name="Asia/Kolkata", intraday=True)
    assert [b["t"] for b in bars] == ["2024-03-01T09:15", "2024-03-01T09:20"]
    assert bars[0]["ts"] == int(datetime(2024, 3, 1, 3, 45, tzinfo=UTC).timestamp())


def test_intraday_naive_index_is_exchange_local_and_dst_gaps_are_dropped():
    # US DST began 2024-03-10 02:00 local: 02:30 does not exist; 09:30 local is 13:30 UTC (EDT)
    idx = pd.DatetimeIndex(["2024-03-08 09:30", "2024-03-10 02:30", "2024-03-11 09:30"])
    bars, q = cd.normalize_candles(frame([[1, 1, 1, 1, 1]] * 3, idx), tz_name="America/New_York", intraday=True)
    assert [b["t"] for b in bars] == ["2024-03-08T09:30", "2024-03-11T09:30"] and q["dropped"]["invalid_time"] == 1
    assert bars[0]["ts"] == int(datetime(2024, 3, 8, 14, 30, tzinfo=UTC).timestamp())    # EST: UTC-5
    assert bars[1]["ts"] == int(datetime(2024, 3, 11, 13, 30, tzinfo=UTC).timestamp())   # EDT: UTC-4


def test_daily_dates_are_never_shifted_by_a_zone_conversion():
    idx = pd.DatetimeIndex(["2024-01-02", "2024-01-03"]).tz_localize("America/New_York")
    bars, _ = cd.normalize_candles(frame([[1, 1, 1, 1, 1]] * 2, idx), tz_name="Asia/Kolkata", intraday=False)
    assert [b["t"] for b in bars] == ["2024-01-02", "2024-01-03"]


def test_gaps_are_reported_not_filled():
    tf = cd.TIMEFRAMES["5m"]
    idx = pd.DatetimeIndex(["2024-03-01 09:15", "2024-03-01 09:20", "2024-03-01 09:35", "2024-03-04 09:15"])
    bars, _ = cd.normalize_candles(frame([[1, 1, 1, 1, 1]] * 4, idx), tz_name="Asia/Kolkata", intraday=True)
    g = cd.gap_report(bars, tf)
    assert len(bars) == 4 and g["count"] == 1 and g["missing_intraday_slots"] == 2 and g["sessions"] == 2
    daily, _ = cd.normalize_candles(frame([[1, 1, 1, 1, 1]] * 3, ["2024-12-24", "2024-12-26", "2024-12-30"]),
                                    tz_name="America/New_York", intraday=False)
    g = cd.gap_report(daily, cd.TIMEFRAMES["1d"])
    assert g["missing_weekdays"] == 2 and len(daily) == 3       # 25th (holiday) and 27th: reported, not invented


def test_partial_bar_detection():
    inst = md.resolve_instrument("NSE:TCS")
    daily = daily_bars([1.0])
    daily[0]["t"] = "2026-11-26"
    open_ = datetime(2026, 11, 26, 6, 0, tzinfo=UTC)             # 11:30 IST, Thursday
    closed = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)           # 17:30 IST
    assert cd.last_bar_partial(daily, cd.TIMEFRAMES["1d"], inst, open_) is True
    assert cd.last_bar_partial(daily, cd.TIMEFRAMES["1d"], inst, closed) is False
    weekly = daily_bars([1.0]); weekly[0]["t"] = "2026-11-23"     # Monday of that week
    assert cd.last_bar_partial(weekly, cd.TIMEFRAMES["1w"], inst, closed) is True          # Friday still to come
    assert cd.last_bar_partial(weekly, cd.TIMEFRAMES["1w"], inst, datetime(2026, 11, 28, 6, tzinfo=UTC)) is False
    intr = [{"t": "x", "ts": int(open_.timestamp()) - 120, "day": "d", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]
    assert cd.last_bar_partial(intr, cd.TIMEFRAMES["5m"], inst, open_) is True
    assert cd.last_bar_partial(intr, cd.TIMEFRAMES["1m"], inst, open_) is False


# ------------------------------------------------------------------------------------------------ summary
def test_summary_is_derived_from_bars_and_labelled():
    bars = daily_bars([100.0, 110.0, 99.0])
    bars[1]["h"] = 120.0; bars[2]["l"] = 90.0
    s = cd.summarize(bars, cd.TIMEFRAMES["1d"], False)
    assert s["last_close"] == 99.0 and s["prev_close"] == 110.0 and s["prev_close_label"] == "Previous close"
    assert s["change"] == pytest.approx(-11.0) and s["change_pct"] == pytest.approx(-10.0)
    assert (s["range_high"], s["range_high_time"], s["range_low"]) == (120.0, "2024-01-02", 90.0)
    assert s["avg_volume_20"] is None                             # fewer than 20 bars: not reported
    s20 = cd.summarize(daily_bars([1.0] * 25), cd.TIMEFRAMES["1d"], False)
    assert s20["avg_volume_20"] == 1000.0


def test_intraday_summary_uses_the_previous_session_close():
    idx = pd.DatetimeIndex(["2024-03-01 15:25", "2024-03-04 09:15", "2024-03-04 09:20"])
    rows = [[10, 10, 10, 10, 5], [11, 12, 10.5, 11.5, 7], [11.5, 13, 11, 12, 9]]
    bars, _ = cd.normalize_candles(frame(rows, idx), tz_name="Asia/Kolkata", intraday=True)
    s = cd.summarize(bars, cd.TIMEFRAMES["5m"], False)
    assert s["prev_close"] == 10 and s["prev_close_label"] == "Previous session close"
    assert (s["session_open"], s["session_high"], s["session_low"], s["session_volume"]) == (11, 13, 10.5, 16)


def test_summary_does_not_report_volume_when_the_provider_has_none():
    bars = daily_bars([1.0] * 25)
    for b in bars:
        b["v"] = 0.0                                              # Yahoo reports 0 volume for many indices
    s = cd.summarize(bars, cd.TIMEFRAMES["1d"], False)
    assert s["volume_reported"] is False and s["avg_volume_20"] is None and s["session_volume"] is None


# ------------------------------------------------------------------------------------------------ benchmark
def test_benchmark_is_normalised_on_common_bars_only():
    a = daily_bars([100, 110, 121, 133.1])
    b = daily_bars([1000, 1000, 1100, 1210])
    b = [b[0], b[2], b[3]]                                        # benchmark missing 2024-01-02
    a.append({**a[-1], "t": "2024-01-09", "ts": 99})            # instrument-only bar
    res = cd.compare(a, b, cd.TIMEFRAMES["1d"])
    assert res["status"] == "ok" and res["common_points"] == 3
    assert res["excluded"] == {"instrument_only": 2, "benchmark_only": 0}
    assert [p["t"] for p in res["points"]] == ["2024-01-01", "2024-01-03", "2024-01-04"]
    assert res["points"][0] == {"t": "2024-01-01", "instrument_pct": 0.0, "benchmark_pct": 0.0}
    assert res["instrument_return_pct"] == pytest.approx(33.1) and res["benchmark_return_pct"] == pytest.approx(21.0)
    assert res["relative_pct_points"] == pytest.approx(12.1)


def test_benchmark_with_no_overlap_says_so():
    res = cd.compare(daily_bars([1, 2]), [{**b, "t": "1999-01-0" + str(i + 1)} for i, b in enumerate(daily_bars([3, 4]))],
                     cd.TIMEFRAMES["1d"])
    assert res["status"] == "insufficient_overlap" and res["common_points"] == 0 and "points" not in res


# ------------------------------------------------------------------------------------------------ API
def test_chart_api_returns_bars_indicators_summary_and_provenance(client, svc):
    r = client.get("/api/v2/chart?symbol=NSE:TCS&timeframe=1d&range=1y&sma=20,50&ema=21&bb=20,2&rsi=14&vma=20")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    j = r.get_json()
    assert j["status"] == "ok" and j["provider"] == "yahoo" and j["timeframe"] == "1d" and j["range"] == "1y"
    assert j["freshness"] == "historical" and j["adjusted"] and j["timezone"] == "Asia/Kolkata"
    assert len(j["bars"]) == 300 and set(j["bars"][0]) == {"t", "ts", "o", "h", "l", "c", "v"}
    assert [e["id"] for e in j["indicators"]] == ["sma:20", "sma:50", "ema:21", "bb:20,2.0", "rsi:14", "vma:20"]
    assert {e["pane"] for e in j["indicators"]} == {"price", "rsi", "volume"}
    assert all(len(line) == 300 for e in j["indicators"] for line in e["lines"].values())
    assert j["summary"]["available"] and j["quality"]["output_rows"] == 300 and j["retrieved_ts"]
    assert svc["calls"] == [("TCS.NS", "1y", "1d", True)]


def test_chart_api_maps_timeframes_to_provider_intervals(client, svc):
    idx = pd.date_range("2024-03-04 09:15", periods=50, freq="5min", tz="Asia/Kolkata")
    svc["frames"][("TCS.NS", "5m")] = frame([[10, 11, 9, 10, 100]] * 50, idx)
    j = client.get("/api/v2/chart?symbol=NSE:TCS&timeframe=5m&range=5d").get_json()
    assert j["status"] == "ok" and j["intraday"] and j["freshness"] == "unverified" and "Not a live feed" in j["freshness_note"]
    assert j["bars"][0]["t"] == "2024-03-04T09:15" and j["interval_seconds"] == 300
    client.get("/api/v2/chart?symbol=NSE:TCS&timeframe=1h&range=3mo")
    client.get("/api/v2/chart?symbol=NSE:TCS&timeframe=1w&range=5y")
    assert [c[2] for c in svc["calls"]] == ["5m", "60m", "1wk"]


@pytest.mark.parametrize("q,status,code", [
    ("symbol=AAPL&timeframe=1m&range=1y", 400, "invalid_input"),
    ("symbol=AAPL&timeframe=2h", 400, "invalid_input"),
    ("symbol=AAPL&sma=20,20", 400, "invalid_input"),
    ("symbol=AAPL&rsi=999", 400, "invalid_input"),
    ("symbol=AAPL%3Bdrop", 400, "invalid_input"),
    ("symbol=", 400, "invalid_input"),
    ("symbol=AAPL&range=1y;rm", 400, "invalid_input"),
    ("symbol=AAPL&" + "&".join(f"x{i}=1" for i in range(20)), 400, "invalid_input"),
])
def test_chart_api_rejects_invalid_requests_without_calling_the_provider(client, svc, q, status, code):
    r = client.get("/api/v2/chart?" + q)
    assert r.status_code == status and r.get_json()["error"] == code
    assert svc["calls"] == []


def test_extremely_large_responses_are_capped_after_indicators(client, svc, monkeypatch):
    monkeypatch.setattr(cd, "MAX_BARS", 100)
    j = client.get("/api/v2/chart?symbol=AAPL&sma=50").get_json()
    assert j["truncated"] and len(j["bars"]) == 100
    sma = j["indicators"][0]["lines"]["value"]
    assert len(sma) == 100 and sma[0] is not None                  # warm-up came from the full series, not the slice


def test_provider_errors_and_timeouts_are_reported_not_hidden(client, svc):
    from data_sources.base import DataSourceError
    svc["error"] = DataSourceError("yfinance request for 'AAPL' failed after 1 attempt(s): Read timed out")
    r = client.get("/api/v2/chart?symbol=AAPL")
    assert r.status_code == 502 and r.get_json()["error"] == "data_unavailable" and "timed out" in r.get_json()["message"]
    svc["error"] = DataSourceError("HTTP 429 Too Many Requests")
    r = client.get("/api/v2/chart?symbol=MSFT")
    assert r.status_code == 429 and r.get_json()["error"] == "rate_limited"


def test_no_data_is_an_honest_empty_state_not_an_error(client, svc):
    from data_sources.base import DataSourceError
    svc["error"] = DataSourceError("yfinance returned no data for 'ZZZZ'. Check the symbol")
    j = client.get("/api/v2/chart?symbol=ZZZZ&timeframe=1m&range=1d").get_json()
    assert j["status"] == "no_data" and j["bars"] == [] and j["freshness"] == "unavailable" and "1 minute" in j["message"]
    n = len(svc["calls"])
    j = client.get("/api/v2/chart?symbol=ZZZZ&timeframe=1m&range=1d").get_json()     # negative-cached, still honest
    assert j["status"] == "no_data" and len(svc["calls"]) == n


def test_all_invalid_bars_is_no_data(client, svc):
    svc["default"] = frame([[10, 5, 9, 10, 1]] * 3, pd.bdate_range("2024-01-01", periods=3))
    j = client.get("/api/v2/chart?symbol=AAPL").get_json()
    assert j["status"] == "no_data" and j["quality"]["dropped"]["ohlc_inconsistent"] == 3


def test_chart_responses_are_cached_and_concurrent_requests_share_one_upstream_call(svc):
    import data_sources.yfinance_source as ys
    gate, calls = threading.Event(), []
    def slow(*a, **k):
        calls.append(a)
        gate.wait(5)
        return fixture_bars(80)
    ys.fetch = slow                                               # restored by the svc fixture's monkeypatch
    out = []
    threads = [threading.Thread(target=lambda: out.append(cd.build_chart("AAPL", *cd.resolve_timeframe("1d", "1y"),
                                                                         cd.parse_indicator_spec({}))))
               for _ in range(5)]
    for t in threads:
        t.start()
    time.sleep(0.3); gate.set()
    for t in threads:
        t.join(10)
    assert len(calls) == 1 and len(out) == 5 and all(o["status"] == "ok" for o in out)
    again = cd.build_chart("AAPL", *cd.resolve_timeframe("1d", "1y"), cd.parse_indicator_spec({}))
    assert again["from_cache"] and len(calls) == 1
    cd.build_chart("AAPL", *cd.resolve_timeframe("1d", "2y"), cd.parse_indicator_spec({}))
    assert len(calls) == 2                                        # the range is part of the cache key


def test_intraday_cache_expires_quickly(svc, monkeypatch):
    t = {"now": 1000.0}
    monkeypatch.setattr(md.time, "monotonic", lambda: t["now"])
    tf, rng = cd.resolve_timeframe("1m", "1d")
    cd.build_chart("AAPL", tf, rng, {})
    t["now"] += 30; cd.build_chart("AAPL", tf, rng, {})
    assert len(svc["calls"]) == 1
    t["now"] += 61; cd.build_chart("AAPL", tf, rng, {})
    assert len(svc["calls"]) == 2


def test_compare_api_normalises_and_explains_limitations(client, svc):
    svc["frames"][("^NSEI", "1d")] = fixture_bars(300, seed=11, p0=20000)
    j = client.get("/api/v2/chart/compare?symbol=NSE:TCS&benchmark=^NSEI&timeframe=1d&range=1y").get_json()
    assert j["status"] == "ok" and j["benchmark"]["label"] == "NIFTY 50" and j["common_points"] == 300
    assert j["points"][0]["instrument_pct"] == 0 and j["points"][0]["benchmark_pct"] == 0
    assert any("dividend" in w for w in j["warnings"])
    j = client.get("/api/v2/chart/compare?symbol=AAPL&benchmark=^NSEI").get_json()
    assert any("time zones" in w for w in j["warnings"]) and any("currency" in w for w in j["warnings"])


def test_compare_api_validation_and_benchmark_failure_isolated(client, svc):
    assert client.get("/api/v2/chart/compare?symbol=AAPL").status_code == 400
    assert client.get("/api/v2/chart/compare?symbol=AAPL&benchmark=AAPL").status_code == 400
    assert client.get("/api/v2/chart/compare?symbol=AAPL&benchmark=%3Cx%3E").status_code == 400
    from data_sources.base import DataSourceError
    import data_sources.yfinance_source as ys
    good = ys.fetch
    def bench_down(ticker, *a, **k):
        if ticker == "^GSPC":
            raise DataSourceError("HTTP 503 upstream")
        return good(ticker, *a, **k)
    ys.fetch = bench_down
    r = client.get("/api/v2/chart/compare?symbol=AAPL&benchmark=^GSPC")
    assert r.status_code == 502 and r.get_json()["error"] == "data_unavailable"
    assert client.get("/api/v2/chart?symbol=AAPL").get_json()["status"] == "ok"     # the primary chart is unaffected


def test_capabilities_describe_what_the_ui_may_offer(client):
    j = client.get("/api/v2/chart/capabilities").get_json()
    assert [t["id"] for t in j["timeframes"]] == ["1m", "5m", "15m", "30m", "1h", "1d", "1w"]
    assert j["provider"] == "yahoo" and "never live" in j["provider_note"]
    assert {b["symbol"] for b in j["benchmarks"]} >= {"^NSEI", "^BSESN", "^GSPC"}
    assert j["indicators"]["sma"]["max_count"] == 3 and j["max_bars"] == cd.MAX_BARS


def test_chart_routes_are_read_only(client):
    for path in ("/api/v2/chart?symbol=AAPL", "/api/v2/chart/compare?symbol=AAPL&benchmark=^GSPC", "/api/v2/chart/capabilities"):
        assert client.post(path).status_code in (403, 405)          # CSRF guard or method not allowed: never served
    from webapp.app import app
    rules = {r.rule: r.methods for r in app.url_map.iter_rules() if r.rule.startswith("/api/v2/chart")}
    assert rules and all(m <= {"GET", "HEAD", "OPTIONS"} for m in rules.values())


def test_chart_responses_never_carry_secrets_paths_or_state_files(client, svc, monkeypatch):
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "tok_SECRET_should_never_leak_123456")
    from data_sources.base import DataSourceError
    bodies = [client.get("/api/v2/chart?symbol=AAPL&sma=20").get_data(as_text=True),
              client.get("/api/v2/chart/capabilities").get_data(as_text=True)]
    svc["error"] = DataSourceError("failed with token=tok_SECRET_should_never_leak_123456 at C:\\Users\\someone\\x")
    bodies.append(client.get("/api/v2/chart?symbol=MSFT").get_data(as_text=True))
    for b in bodies:
        low = b.lower()
        assert "tok_secret" not in low and "paper_portfolio" not in low and "ai_monthly_spend" not in low
        assert "live_order_ledger" not in low and "c:\\\\users" not in low


def test_existing_daily_history_endpoint_is_unchanged(client):
    h = client.get("/api/v2/history?symbol=NSE:TCS&period=1y").get_json()
    assert len(h["bars"]) == 300 and set(h["bars"][0]) == {"t", "o", "h", "l", "c", "v"}
    assert "sma20" in h["indicators"]["series"]
    with pytest.raises(ValueError):
        md.MarketDataService([]).get_history("AAPL", "1y", interval="1m")


def test_compare_api_returns_no_data_when_primary_or_normalized_series_empty(client, svc):
    from data_sources.base import DataSourceError
    svc["error"] = DataSourceError("No data returned for symbol")
    r = client.get("/api/v2/chart/compare?symbol=NSE:TCS&benchmark=^NSEI")
    assert r.status_code == 200 and r.get_json()["status"] == "no_data"
    svc["error"] = None
    svc["frames"][("TCS.NS", "1wk")] = frame([[0, 0, 0, 0, 0]], ["2024-01-02"])
    r2 = client.get("/api/v2/chart/compare?symbol=NSE:TCS&benchmark=^NSEI&timeframe=1w&range=1y")
    assert r2.status_code == 200 and r2.get_json()["status"] == "no_data"
    assert "No usable bars remained" in r2.get_json()["message"]
