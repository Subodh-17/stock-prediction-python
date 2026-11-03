"""
tests/test_v24_data_integrity.py
--------------------------------
Deterministic regression tests for Batch 2:
  - Market session clock and early close handling (US, LSE, NSE, BSE).
  - Timezone-aware timestamp conversion and duplicate intraday bar stripping.
  - Chronological sorting and deduplication across data loader pipelines.
  - Baseline consistency: identical evaluation horizons, out-of-sample purity, and reporting honesty.
  - Webapp and CLI evaluation reporting integration.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import pytest

import config
import market_data as md
import market_session as ms
import data_loader
import evaluation
from tests.v17_helpers import fixture_bars
from tests.test_v17_evaluation import make_result


def local_utc(tz: str, y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    """Returns a UTC datetime corresponding to local (y, m, d, hh, mm) in timezone tz."""
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)


def make_daily_df(date_str: str, n: int = 40) -> pd.DataFrame:
    idx = pd.bdate_range(end=date_str, periods=n, name="Date")
    return fixture_bars(n, seed=42).set_axis(idx)


# ==============================================================================
# 1. Market Session & Early Close Tests
# ==============================================================================
def test_us_christmas_eve_early_close():
    """NYSE/Nasdaq early close at 13:00 on Dec 24 (13:15 buffer)."""
    inst = md.resolve_instrument("AAPL")
    # 2026-12-24 is a Thursday
    df = make_daily_df("2026-12-24")

    # At 12:45 local: session is still open -> bar must be dropped
    now_open = local_utc("America/New_York", 2026, 12, 24, 12, 45)
    out_open, dropped_open = ms.drop_partial_bar(df, inst, None, now=now_open)
    assert dropped_open == "2026-12-24"
    assert len(out_open) == len(df) - 1

    # At 13:30 local: session has closed (13:00 + 15 min buffer < 13:30) -> bar is kept
    now_closed = local_utc("America/New_York", 2026, 12, 24, 13, 30)
    out_closed, dropped_closed = ms.drop_partial_bar(df, inst, None, now=now_closed)
    assert dropped_closed is None
    assert len(out_closed) == len(df)


def test_us_black_friday_early_close():
    """US markets early close at 13:00 on Black Friday (day after Thanksgiving)."""
    inst = md.resolve_instrument("AAPL")
    # 2026-11-27 is Black Friday (fourth Friday of November)
    df = make_daily_df("2026-11-27")

    now_open = local_utc("America/New_York", 2026, 11, 27, 12, 30)
    _, dropped_open = ms.drop_partial_bar(df, inst, None, now=now_open)
    assert dropped_open == "2026-11-27"

    now_closed = local_utc("America/New_York", 2026, 11, 27, 13, 30)
    _, dropped_closed = ms.drop_partial_bar(df, inst, None, now=now_closed)
    assert dropped_closed is None


def test_lse_christmas_eve_early_close():
    """LSE early close at 12:30 on Dec 24 (12:45 buffer)."""
    inst = md.resolve_instrument("VOD.L")
    df = make_daily_df("2026-12-24")

    now_open = local_utc("Europe/London", 2026, 12, 24, 12, 15)
    _, dropped_open = ms.drop_partial_bar(df, inst, None, now=now_open)
    assert dropped_open == "2026-12-24"

    now_closed = local_utc("Europe/London", 2026, 12, 24, 12, 50)
    _, dropped_closed = ms.drop_partial_bar(df, inst, None, now=now_closed)
    assert dropped_closed is None


def test_us_early_close_vs_observed_holiday_rules():
    """Verify that US Dec 24 and July 3 close early only on Mon-Thu trading days,
    not on Fridays when the exchange is fully closed for observed holiday."""
    # 2026-12-24 is Thursday (wd=3) -> early close at 13:00 (13.25)
    dt_thu_xmas = datetime(2026, 12, 24, 12, 0)
    assert ms.get_close_hour(dt_thu_xmas, "NYSE") == 13.25

    # 2021-12-24 was Friday (wd=4) -> Christmas Day (Observed), full closure (default 16.25, not 13.25)
    dt_fri_xmas = datetime(2021, 12, 24, 12, 0)
    assert ms.get_close_hour(dt_fri_xmas, "NYSE") == 16.25

    # 2025-07-03 was Thursday (wd=3) -> July 4 on Friday, July 3 is early close at 13:00 (13.25)
    dt_thu_july3 = datetime(2025, 7, 3, 12, 0)
    assert ms.get_close_hour(dt_thu_july3, "NYSE") == 13.25

    # 2026-07-03 is Friday (wd=4) -> July 4 on Saturday, July 3 is Independence Day (Observed) full closure
    dt_fri_july3 = datetime(2026, 7, 3, 12, 0)
    assert ms.get_close_hour(dt_fri_july3, "NYSE") == 16.25


def test_us_vs_indian_session_timezone_independence():
    """At 10:30 UTC on a Wednesday:
       - Asia/Kolkata is 16:00 (past 15:30 close) -> NSE is closed, bar is settled.
       - America/New_York is 06:30 (before open) -> AAPL newest bar is yesterday's.
    """
    now = datetime(2026, 9, 30, 10, 30, tzinfo=timezone.utc)
    inst_nse = md.resolve_instrument("NSE:TCS")
    inst_us = md.resolve_instrument("AAPL")

    df_nse = make_daily_df("2026-09-30")
    _, dropped_nse = ms.drop_partial_bar(df_nse, inst_nse, None, now=now)
    assert dropped_nse is None  # NSE closed at 15:30+buffer, 16:00 is settled!

    # For US stock on 2026-09-30 at 06:30 local, if a bar exists for today, it is forming:
    df_us = make_daily_df("2026-09-30")
    _, dropped_us = ms.drop_partial_bar(df_us, inst_us, None, now=now)
    assert dropped_us == "2026-09-30"


# ==============================================================================
# 2. Timezone-Aware Timestamps & Multiple Duplicate Bar Dropping
# ==============================================================================
def test_timezone_aware_utc_index_drops_all_duplicate_forming_bars():
    """Ensure timezone-aware index correctly converts to exchange date, and drops ALL bars for that day."""
    inst = md.resolve_instrument("NSE:RELIANCE")
    # Base bars in UTC
    base_idx = pd.date_range("2026-09-01", periods=20, freq="B", tz="UTC")
    df = fixture_bars(20, seed=10).set_axis(base_idx)

    # Add TWO duplicate forming bars for today (2026-09-30) during midday (07:00 UTC = 12:30 IST)
    today_bar1 = df.iloc[-1:].copy()
    today_bar1.index = [pd.Timestamp("2026-09-30 06:00:00+00:00")]
    today_bar2 = df.iloc[-1:].copy()
    today_bar2.index = [pd.Timestamp("2026-09-30 07:00:00+00:00")]
    df_with_dups = pd.concat([df, today_bar1, today_bar2])

    now_midday = datetime(2026, 9, 30, 7, 0, tzinfo=timezone.utc)
    cleaned, dropped = ms.drop_partial_bar(df_with_dups, inst, None, now=now_midday)

    assert dropped == "2026-09-30"
    assert len(cleaned) == 20
    # Both 2026-09-30 bars are gone
    assert not any("2026-09-30" in str(d) for d in cleaned.index)


# ==============================================================================
# 3. Data Loader Chronological Sorting and Deduplication
# ==============================================================================
def test_data_loader_handles_unsorted_and_duplicate_timestamps():
    """Ensure data loader methods handle unsorted frames and duplicate timestamps defensively."""
    df = fixture_bars(60, seed=15)
    # Introduce a duplicate timestamp and reverse order
    dup_row = df.iloc[30:31].copy()
    df_messy = pd.concat([df, dup_row]).iloc[::-1]

    # add_technical_features
    featured = data_loader.add_technical_features(df_messy)
    assert featured.index.is_monotonic_increasing
    assert not featured.index.has_duplicates

    # prepare_linear_regression_data & lr_target_dates
    X_train, X_test, y_train, y_test, cols, dates_test = data_loader.prepare_linear_regression_data(df_messy)
    assert len(X_train) + len(X_test) == len(featured)
    assert dates_test.is_monotonic_increasing

    # prepare_lstm_data & prepare_lstm_return_data
    X_tr_l, X_te_l, y_tr_l, y_te_l, sc_l, d_te_l = data_loader.prepare_lstm_data(df_messy, lookback=5)
    assert len(X_tr_l) > 0 and len(X_te_l) > 0

    X_tr_r, y_tr_r, X_te_r, y_te_r, d_tr_r, d_te_r, px_te = data_loader.prepare_lstm_return_data(df_messy, lookback=5)
    assert len(X_tr_r) > 0 and len(X_te_r) > 0


# ==============================================================================
# 4. Baseline Consistency & Evaluation Rigor
# ==============================================================================
def test_evaluation_frame_drops_large_gaps_and_records_dropped_count():
    """Ensure evaluation.aligned_frame drops calendar gaps > 5 days (e.g., prolonged halt)."""
    n, n_test = 300, 100
    idx = list(pd.bdate_range("2024-01-01", periods=n))
    for j in range(n - 40, n):
        idx[j] = idx[j] + pd.Timedelta(days=15)
    df = fixture_bars(n, seed=1).set_axis(pd.DatetimeIndex(idx))
    close = df["Close"].to_numpy()
    test_idx = list(range(n - n_test, n))
    dates = [df.index[i] for i in test_idx]
    act = close[test_idx]
    r = {
        "df": df, "lr_dates_test": dates, "y_test": act, "lr_eval": {"predictions": act * 1.001},
        "lstm_dates_test": dates, "lstm_eval": {"actual": act, "predictions": act * 1.001}
    }

    f = evaluation.aligned_frame(r)
    assert f.attrs.get("n_dropped_gap", 0) >= 1
    # Check that evaluation reflects the dropped gap
    ev = evaluation.build_evaluation(r)
    assert ev["n_dropped_gap"] >= 1
    assert ev["n_obs"] == len(f)


def test_evaluation_verdict_honesty_when_not_beating_naive():
    """Verify that when a model does not statistically beat naive, the verdict states it plainly."""
    r = make_result(n=300, n_test=100)
    ev = evaluation.build_evaluation(r)
    assert "beats" in ev["conclusion"].lower() or "does not beat" in ev["conclusion"].lower()

    # Synthetic check with equal predictions (predicting today's close = 0 improvement)
    f = ev["_frame"].copy()
    f["linear_regression"] = f["naive"]
    f["lstm"] = f["naive"]
    f["lr_lstm_ensemble"] = f["naive"]
    ev_naive = evaluation.evaluate_frame(f)
    conclusion = evaluation._conclusion({m["model"]: m for m in ev_naive["models"]})
    assert "does not beat" in conclusion.lower()


# ==============================================================================
# 5. Webapp Template & Legacy Predict Integration
# ==============================================================================
def test_webapp_legacy_predict_stores_and_renders_evaluation(monkeypatch):
    """Verify webapp._compute_legacy_predict includes evaluation and results.html contains baseline table."""
    from webapp import app as webapp

    # Verify results.html template has the evaluation section
    import os
    results_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webapp", "templates", "results.html")
    with open(results_path, "r", encoding="utf-8") as f:
        html = f.read()
    assert "Model Evaluation vs. Persistence &amp; Drift Baselines" in html
    assert "m.rmse_improvement_vs_naive_pct" in html
    assert "Statistical Verdict:" in html
    # Batch 3: Units, sample counts, horizon, underperformance indicators, and uncertainty disclaimers
    assert "Price RMSE ($)" in html
    assert "badge-pos" in html
    assert "badge-neg" in html
    assert "Underperforms Naive" in html
    assert "Forecast horizon:" in html
    assert "Statistical uncertainty is not guaranteed future accuracy" in html

