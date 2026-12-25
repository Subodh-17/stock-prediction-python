"""
data_loader.py
---------------
Fetches historical OHLCV stock data (via yfinance) and prepares two parallel
representations of it:

  1. A flat feature table for Linear Regression (lagged closing prices +
     simple technical features -> next day's close).
  2. A windowed 3D tensor for the LSTM (sequences of `lookback` days of
     scaled closing prices -> next day's scaled close).

Both share the same train/test split boundary (chronological, not random --
shuffling time series data leaks future information into training).
"""

import numpy as np
import pandas as pd
from dataclasses import dataclass, field
from typing import List, Tuple, Optional, Union, Dict

import config
import perf
from data_sources import fetch_stock_data as _fetch_from_sources


class InsufficientDataError(Exception):
    """Raised when there isn't enough historical data for a meaningful
    train/test split -- e.g. a short --period combined with the default
    LOOKBACK_WINDOW. Raised early with an actionable message instead of
    letting numpy/sklearn fail later with a confusing shape/index error."""
    pass


def fetch_stock_data(ticker: str = None, period: str = None, interval: str = None,
                      source: str = None) -> pd.DataFrame:
    """
    Fetches historical OHLCV data for `ticker`, covering effectively any
    stock: global/US tickers and most Indian tickers (.NS/.BO) via yfinance
    by default, with automatic fallback to Upstox or Groww (if configured in
    .env) for Indian equities yfinance can't serve. See data_sources/ for
    the full multi-source logic.
    """
    ticker = ticker or config.TICKER
    period = period or config.PERIOD
    interval = interval or config.INTERVAL
    source = source or config.DATA_SOURCE
    return _fetch_from_sources(ticker, period, interval, source=source)


def validate_sufficient_data(df: pd.DataFrame, lookback: int = None, min_test_rows: int = 10):
    """
    Confirms there's enough data for both the LSTM's lookback window and a
    non-trivial train/test split on both the LR and LSTM sides. Call this
    right after fetching data, before any feature engineering -- it's much
    easier to act on a clear message here than on a shape-mismatch error
    three functions deep.
    """
    lookback = lookback or config.LOOKBACK_WINDOW
    # After windowing, usable LSTM rows = len(df) - lookback. We need enough
    # of those left over for both training and a real test set.
    min_required = lookback + min_test_rows + 10  # +10 buffer for feature-engineering dropna
    if len(df) < min_required:
        raise InsufficientDataError(
            f"Only {len(df)} rows of data available, but at least {min_required} are "
            f"needed (LOOKBACK_WINDOW={lookback} + a buffer for a usable train/test "
            f"split). Use a longer --period (e.g. '6mo' or '1y'), or lower "
            f"LOOKBACK_WINDOW in .env if you specifically need to work with less history."
        )


@dataclass
class DataQualityReport:
    ticker: str
    n_rows: int
    issues: List[str] = field(default_factory=list)     # problems serious enough to distrust the dataset
    warnings: List[str] = field(default_factory=list)    # notable but not necessarily wrong
    is_valid: bool = True

    def to_dict(self) -> dict:
        return {"ticker": self.ticker, "n_rows": self.n_rows, "issues": self.issues,
                "warnings": self.warnings, "is_valid": self.is_valid}

    def summary_text(self) -> str:
        if not self.issues and not self.warnings:
            return f"Data quality: OK ({self.n_rows} rows, no issues found)."
        lines = [f"Data quality check for {self.ticker or 'dataset'} ({self.n_rows} rows):"]
        for i in self.issues:
            lines.append(f"  ISSUE:   {i}")
        for w in self.warnings:
            lines.append(f"  WARNING: {w}")
        return "\n".join(lines)


def check_data_quality(df: pd.DataFrame, ticker: str = "") -> DataQualityReport:
    """
    Diagnostic-only data-quality check on fetched OHLCV data. This NEVER
    modifies `df` -- silently "fixing" (dropping duplicate rows, filling
    gaps, clipping outliers, etc.) could quietly change what the user
    thinks they're analyzing, so this only reports what it finds and lets
    the caller decide what to do about it (the pipeline currently proceeds
    with a logged warning rather than blocking on anything short of
    completely empty/missing data, which validate_sufficient_data already
    catches separately).

    Checks: missing (NaN) values, duplicate dates, chronological ordering,
    negative/zero prices, negative volume, invalid OHLC relationships
    (High below the other prices, or Low above them), unusually large
    single-day price moves, and unusually large gaps between consecutive
    rows. The price/volume/OHLC checks are reported as ISSUES (the data is
    probably wrong); large moves/gaps are reported as WARNINGS (worth a
    second look, but real markets do sometimes do this).
    """
    issues: List[str] = []
    warnings: List[str] = []

    if df is None or len(df) == 0:
        issues.append("No data returned (0 rows).")
        return DataQualityReport(ticker=ticker, n_rows=0, issues=issues, warnings=warnings, is_valid=False)

    required_cols = ["Open", "High", "Low", "Close", "Volume"]
    missing_cols = [c for c in required_cols if c not in df.columns]
    if missing_cols:
        issues.append(f"Missing required column(s): {missing_cols}")
        return DataQualityReport(ticker=ticker, n_rows=len(df), issues=issues,
                                  warnings=warnings, is_valid=False)

    na_counts = df[required_cols].isna().sum()
    total_na = int(na_counts.sum())
    if total_na > 0:
        detail = {c: int(v) for c, v in na_counts.items() if v > 0}
        issues.append(f"{total_na} missing (NaN) value(s) across OHLCV columns: {detail}")

    n_inf = int(np.isinf(df[required_cols].to_numpy(dtype=float, na_value=np.nan)).sum())
    if n_inf > 0:
        issues.append(f"{n_inf} non-finite (infinite) value(s) in OHLCV columns.")

    if getattr(df.index, "tz", None) is not None:
        warnings.append(f"The index is timezone-aware ({df.index.tz}); the data sources normalise it to exchange-local "
                        f"dates, but a raw frame like this one would not compare cleanly with naive dates.")

    n_dupes = int(df.index.duplicated().sum())
    if n_dupes > 0:
        issues.append(f"{n_dupes} duplicate date(s) found in the index.")

    if not df.index.is_monotonic_increasing:
        issues.append("Dates are not in chronological (increasing) order.")

    price_cols = ["Open", "High", "Low", "Close"]
    non_positive = (df[price_cols] <= 0).any(axis=1)
    if non_positive.any():
        issues.append(f"{int(non_positive.sum())} row(s) have a zero or negative Open/High/Low/Close.")

    if (df["Volume"] < 0).any():
        issues.append(f"{int((df['Volume'] < 0).sum())} row(s) have negative Volume.")

    # OHLC relationship: High must be the max of the day's prices, Low the min.
    invalid_high = df["High"] < df[["Open", "Close", "Low"]].max(axis=1)
    invalid_low = df["Low"] > df[["Open", "Close", "High"]].min(axis=1)
    n_invalid_ohlc = int((invalid_high | invalid_low).sum())
    if n_invalid_ohlc > 0:
        issues.append(f"{n_invalid_ohlc} row(s) have an impossible OHLC relationship "
                       f"(High below another price, or Low above another price).")

    if len(df) > 1:
        pct_changes = df["Close"].pct_change().abs()
        extreme_moves = pct_changes[pct_changes > 0.5]  # >50% single-day move
        if len(extreme_moves) > 0:
            warnings.append(
                f"{len(extreme_moves)} day(s) with a >50% single-day Close move -- could be a "
                f"genuine crash/rally, an unadjusted stock split, or bad data. Not treated as an "
                f"error on its own since real markets occasionally do move this much."
            )

        try:
            gaps_days = df.index.to_series().diff().dt.days.dropna()
            large_gaps = gaps_days[gaps_days > 10]
            if len(large_gaps) > 0:
                warnings.append(
                    f"{len(large_gaps)} gap(s) of more than 10 calendar days between consecutive "
                    f"rows -- could indicate missing data or an extended market closure."
                )
        except (AttributeError, TypeError):
            pass  # index isn't datetime-like; gap check doesn't apply

    # Frozen / stale feed: many consecutive sessions where Open == High == Low == Close. A real, liquid market almost never
    # prints this; a provider repeating its last value does. Reported as a WARNING (an illiquid instrument can do it too).
    def _longest_run(mask) -> int:
        best = run = 0
        for v in np.asarray(mask, dtype=bool):
            run = run + 1 if v else 0
            best = max(best, run)
        return best

    try:
        flat = ((df["Open"] == df["High"]) & (df["High"] == df["Low"]) & (df["Low"] == df["Close"])).to_numpy()
        run_flat = _longest_run(flat)
        if run_flat >= 5:
            warnings.append(f"{run_flat} consecutive day(s) with identical Open/High/Low/Close -- possible stale or frozen "
                            f"data feed (or a very illiquid instrument). Results for this window may not reflect real trading.")
        vol = df["Volume"].to_numpy(dtype=float, na_value=np.nan)
        if np.nanmax(vol, initial=0) > 0:                       # instruments that never report volume (indices) are exempt
            run_zero = _longest_run(vol == 0)
            if run_zero >= 5:
                warnings.append(f"{run_zero} consecutive day(s) with zero Volume on an instrument that otherwise reports "
                                f"volume -- possible missing volume data or a trading halt.")
    except (TypeError, ValueError):
        pass

    return DataQualityReport(ticker=ticker, n_rows=len(df), issues=issues,
                              warnings=warnings, is_valid=(len(issues) == 0))


def add_technical_features(df: pd.DataFrame) -> pd.DataFrame:
    """Adds simple engineered features used by the linear regression model."""
    out = df.copy()
    if not out.index.is_monotonic_increasing:
        out = out.sort_index()
    if out.index.duplicated().any():
        out = out[~out.index.duplicated(keep="last")]
    out["Return_1d"] = out["Close"].pct_change(1)
    out["MA_5"] = out["Close"].rolling(5).mean()
    out["MA_10"] = out["Close"].rolling(10).mean()
    out["Volatility_5"] = out["Close"].rolling(5).std()
    out["Lag_1"] = out["Close"].shift(1)
    out["Lag_2"] = out["Close"].shift(2)
    out["Lag_3"] = out["Close"].shift(3)
    out["Target"] = out["Close"].shift(-1)  # predict next day's close
    out = out.dropna()
    return out


LR_FEATURE_COLUMNS = ["Open", "High", "Low", "Close", "Volume",
                       "Return_1d", "MA_5", "MA_10", "Volatility_5",
                       "Lag_1", "Lag_2", "Lag_3"]


def lr_target_dates(df: pd.DataFrame, featured_index) -> pd.DatetimeIndex:
    """
    Maps each engineered feature row to the date its `Target` value actually
    belongs to -- i.e. the NEXT trading day after the feature row's own date,
    since add_technical_features() sets Target = Close.shift(-1).

    WHY THIS EXISTS (a real bug it fixes): add_technical_features() labels
    each row with the date the FEATURES were observed, but the label (y) on
    that row is the following day's close. Returning the feature date as
    "the date of this test point" therefore mislabels every LR test
    observation by exactly one trading day. That mislabeling is invisible
    inside the LR model itself (features and labels stay correctly paired),
    but it matters everywhere the LR series is lined up against something
    else that IS labeled by realization date:

      - the LR+LSTM ensemble backtest joins the two models on these date
        keys, so it was blending an LR forecast of close(d+1) with an LSTM
        forecast of close(d) and scoring the result against close(d+1);
      - the CSV/PDF export table put an `actual` of close(d+1) on the same
        row as an `lstm_predicted` for close(d);
      - the actual-vs-predicted chart drew the LR lines one trading day to
        the left of the LSTM line;
      - walk-forward fold boundaries were reported one day early, which made
        backtest._compute_historical_dynamic_weights' "only folds that
        concluded strictly BEFORE this day" filter one day too permissive.

    The LSTM side was already labeled by realization date (see
    prepare_lstm_return_data), so aligning LR to the same convention makes
    the two directly comparable rather than silently offset.

    `featured_index` must be an index produced by add_technical_features(df)
    on this same `df` -- every entry must exist in df.index and must not be
    df's final row (which add_technical_features drops precisely because its
    Target is unknown).
    """
    if not df.index.is_monotonic_increasing or df.index.has_duplicates:
        df = df[~df.index.duplicated(keep="last")].sort_index()
    positions = df.index.get_indexer(pd.Index(featured_index))
    if (positions < 0).any():
        raise ValueError(
            "featured_index contains dates that are not present in df.index -- "
            "lr_target_dates() must be called with the index produced by "
            "add_technical_features() on this same DataFrame."
        )
    if (positions + 1 >= len(df.index)).any():
        raise ValueError(
            "featured_index includes df's final row, which has no next-day Target. "
            "add_technical_features() drops that row; something has re-added it."
        )
    return df.index[positions + 1]


def prepare_linear_regression_data(
    df: pd.DataFrame,
    split_ratio: float = None,
    purge_gap: Optional[int] = None,
):
    """
    Returns X_train, X_test, y_train, y_test, feature_names, dates_test.

    `dates_test` is labeled by TARGET date (the day each y_test value was
    actually realized), not by the date the features were observed -- see
    lr_target_dates() for why that distinction is load-bearing.

    `purge_gap`: optional number of boundary bars to discard between the training
    set and test set. Default is 0 (preserving backward compatibility for 1-step
    close-to-close linear regression target).
    """
    split_ratio = split_ratio or config.TRAIN_TEST_SPLIT
    if purge_gap is None:
        resolved_purge_gap = 0
    else:
        if not isinstance(purge_gap, (int, np.integer)):
            raise TypeError(f"purge_gap must be an integer, got {type(purge_gap).__name__}.")
        if purge_gap < 0:
            raise ValueError(f"purge_gap must be non-negative, got {purge_gap}.")
        resolved_purge_gap = int(purge_gap)

    if not df.index.is_monotonic_increasing or df.index.has_duplicates:
        df = df[~df.index.duplicated(keep="last")].sort_index()
    featured = add_technical_features(df)
    feature_cols = LR_FEATURE_COLUMNS

    X = featured[feature_cols].values
    y = featured["Target"].values
    dates = lr_target_dates(df, featured.index)

    split_idx = int(len(X) * split_ratio)
    val_start_idx = split_idx + resolved_purge_gap
    if (len(X) - val_start_idx) < 1:
        raise InsufficientDataError(
            f"Not enough rows ({len(X)}) for test set with split_ratio={split_ratio} and purge_gap={resolved_purge_gap}."
        )

    X_train, X_test = X[:split_idx], X[val_start_idx:]
    y_train, y_test = y[:split_idx], y[val_start_idx:]
    dates_test = dates[val_start_idx:]

    return X_train, X_test, y_train, y_test, feature_cols, dates_test


def build_latest_feature_row(df: pd.DataFrame) -> np.ndarray:
    """
    Builds a single feature row (in LR_FEATURE_COLUMNS order) representing
    the MOST RECENT day in `df` -- i.e. today -- with every lookback-based
    feature (moving averages, lag prices, volatility, 1-day return) computed
    using only historical data up through and including today. Feeding this
    into a trained model's predict_next() gives a genuine forecast for a day
    that isn't anywhere in `df` yet (tomorrow).

    WHY THIS FUNCTION EXISTS (a real bug it fixes): add_technical_features()
    sets Target = Close.shift(-1) and then drops rows with a NaN Target --
    which is exactly today's row, since tomorrow's close is unknown. That's
    correct for building a training/test set (you can't have a training
    example whose label doesn't exist), but it means the LAST row of
    prepare_linear_regression_data()'s X_test is actually YESTERDAY (or
    earlier), not today -- calling predict_next(X_test[-1]) therefore
    predicts a day that's already in `df` and already known (it equals
    df["Close"].iloc[-1], i.e. current_price), while being completely blind
    to the actual most recent day's OHLCV. (Confirmed directly: shocking the
    final row's Close by +500 changed X_test[-1]'s prediction not at all.)
    This function builds the row that was missing -- the one for today,
    which was dropped by dropna() precisely because it has no Target yet.
    """
    if len(df) < 4:
        raise InsufficientDataError(
            "Need at least 4 rows of history to build lag/rolling features for the latest day."
        )
    features = df.copy()
    features["Return_1d"] = features["Close"].pct_change(1)
    features["MA_5"] = features["Close"].rolling(5).mean()
    features["MA_10"] = features["Close"].rolling(10).mean()
    features["Volatility_5"] = features["Close"].rolling(5).std()
    features["Lag_1"] = features["Close"].shift(1)
    features["Lag_2"] = features["Close"].shift(2)
    features["Lag_3"] = features["Close"].shift(3)
    last_row = features[LR_FEATURE_COLUMNS].iloc[-1]
    if last_row.isna().any():
        raise InsufficientDataError(
            "Not enough history to compute all rolling/lag features for the latest day "
            "(need at least 10 rows for a 10-day moving average)."
        )
    return last_row.to_numpy(dtype=float)


# ==============================================================================
# PHASE P1.1: Stationary Log-Return Target and Feature Alignment Foundation
# ==============================================================================

def compute_log_returns(prices: Union[np.ndarray, pd.Series, list]) -> np.ndarray:
    """
    Computes mathematically rigorous, stationary next-step log returns:
        r_{t+1} = ln(P_{t+1} / P_t)

    Parameters:
        prices: 1D sequence of sequential, chronologically ordered prices.

    Returns:
        1D np.ndarray of shape (len(prices) - 1,) representing log returns in float64.

    Guarantees & Validation:
        - Input must have at least 2 observations; raises ValueError otherwise.
        - Zero or negative prices are strictly rejected; raises ValueError.
        - Non-finite prices (NaN, Inf, -Inf) are strictly rejected; raises ValueError.
        - Computes via np.log(prices[1:] / prices[:-1]) using full float64 precision.
        - Preserves chronological sequence order without shifting or fabrication.
    """
    arr = np.asarray(prices, dtype=float).ravel()
    if len(arr) < 2:
        raise ValueError(
            f"Cannot compute log returns on {len(arr)} price observation(s); "
            "at least 2 observations are required."
        )
    if not np.all(np.isfinite(arr)):
        raise ValueError("Prices contain non-finite values (NaN or Inf).")
    if np.any(arr <= 0):
        raise ValueError("Cannot compute log returns on zero or negative prices.")

    return np.log(arr[1:] / arr[:-1])


def reconstruct_price_from_log_return(
    base_price: Union[float, np.ndarray, pd.Series, list],
    pred_log_return: Union[float, np.ndarray, pd.Series, list],
) -> Union[float, np.ndarray]:
    """
    Reconstructs predicted future price P_hat_{t+1} from reference price P_t and
    predicted log return r_hat_{t+1}:
        P_hat_{t+1} = P_t * exp(r_hat_{t+1})

    Parameters:
        base_price: Scalar or 1D array of positive, finite reference closing prices P_t.
        pred_log_return: Scalar or 1D array of finite predicted log returns r_hat_{t+1}.

    Returns:
        Scalar float (if inputs were scalars) or np.ndarray of reconstructed prices.

    Guarantees & Validation:
        - Validates that base_price > 0 and is finite; raises ValueError otherwise.
        - Validates that pred_log_return is finite; raises ValueError otherwise.
        - Numerical overflow protection: if any pred_log_return > 700.0 (near exp(709) limit),
          raises OverflowError.
        - Numerical underflow protection: if pred_log_return < -700.0, exp() underflows to 0.0 safely.
        - Distinguishes log returns from percentage returns: exp(r) is used, not (1 + r).
    """
    is_scalar = np.isscalar(base_price) and np.isscalar(pred_log_return)
    bp = np.asarray(base_price, dtype=float)
    plr = np.asarray(pred_log_return, dtype=float)

    if not np.all(np.isfinite(bp)):
        raise ValueError("Base price must be finite (no NaN or Inf).")
    if np.any(bp <= 0):
        raise ValueError("Base price must be strictly positive (> 0).")
    if not np.all(np.isfinite(plr)):
        raise ValueError("Predicted log return must be finite (no NaN or Inf).")
    if np.any(plr > 700.0):
        raise OverflowError(
            "Predicted log return is excessively large (> 700.0) and causes numerical overflow."
        )

    rec = bp * np.exp(plr)
    if is_scalar:
        return float(rec.item())
    return rec


def compute_directional_targets(
    returns: Union[np.ndarray, pd.Series, list],
    threshold: float = 0.0,
) -> np.ndarray:
    """
    Computes discrete directional classification targets from next-step log returns:
        +1 (Up):      r_{t+1} > threshold
        -1 (Down):    r_{t+1} < -threshold
         0 (Neutral): -threshold <= r_{t+1} <= threshold

    Parameters:
        returns: 1D sequence of log returns r_{t+1}.
        threshold: Non-negative threshold defining the neutral band. Default 0.0.
                   When threshold == 0.0, strictly positive returns are +1,
                   strictly negative returns are -1, and exact zeros are 0.
                   When threshold > 0.0 (e.g., 0.001 or 10 bps), returns within
                   [-threshold, threshold] are mapped to 0 (Neutral).

    Returns:
        1D np.ndarray of shape (len(returns),) with integer labels in {-1, 0, 1}.

    Guarantees & Validation:
        - Threshold must be non-negative (>= 0.0); raises ValueError otherwise.
        - Non-finite returns (NaN, Inf, -Inf) are strictly rejected; raises ValueError.
        - Preserves chronological sequence length and alignment.
    """
    if threshold < 0.0:
        raise ValueError(f"Directional threshold must be non-negative, got {threshold}.")

    arr = np.asarray(returns, dtype=float).ravel()
    if len(arr) == 0:
        return np.array([], dtype=int)

    if not np.all(np.isfinite(arr)):
        raise ValueError("Target returns contain non-finite values (NaN or Inf).")

    targets = np.zeros(len(arr), dtype=int)
    targets[arr > threshold] = 1
    targets[arr < -threshold] = -1
    return targets


def compute_log_return_targets(
    df: pd.DataFrame,
    price_col: str = "Close",
) -> Tuple[pd.Series, pd.DatetimeIndex, pd.Series]:
    """
    Computes strictly aligned next-step log-return targets from a time-series DataFrame.

    Alignment Contract:
      For row index t (from 0 to N-2):
        - Observation date: df.index[t]
        - Reference (base) price: P(t) = df[price_col].iloc[t]
        - Target realization date: df.index[t+1]
        - Target log return: r(t+1) = ln(P(t+1) / P(t))

    Returns:
      (targets, target_dates, base_prices)
      - targets: pd.Series of log returns indexed by observation dates df.index[:-1]
      - target_dates: pd.DatetimeIndex of realization dates df.index[1:]
      - base_prices: pd.Series of reference prices P(t) indexed by observation dates df.index[:-1]

    Guarantees & Validation:
      - Validates chronological monotonicity of df.index; raises ValueError if unsorted.
      - Validates that df.index has no duplicates; raises ValueError if duplicates exist.
      - Validates price_col exists, is finite, and is strictly positive (> 0).
      - Target dates strictly satisfy target_dates[i] > observation_dates[i].
      - Output lengths: len(targets) == len(target_dates) == len(base_prices) == len(df) - 1.
    """
    if df is None or len(df) < 2:
        raise InsufficientDataError(
            f"Need at least 2 rows of data to generate log-return targets, got {0 if df is None else len(df)}."
        )
    if not df.index.is_monotonic_increasing:
        raise ValueError("DataFrame index must be monotonic increasing (chronological order).")
    if df.index.has_duplicates:
        raise ValueError("DataFrame index contains duplicate timestamps.")
    if price_col not in df.columns:
        raise ValueError(f"Price column '{price_col}' not found in DataFrame.")

    prices = df[price_col].to_numpy(dtype=float)
    if not np.all(np.isfinite(prices)):
        raise ValueError(f"Price column '{price_col}' contains non-finite values (NaN or Inf).")
    if np.any(prices <= 0):
        raise ValueError(f"Price column '{price_col}' contains non-positive values (<= 0).")

    log_returns = np.log(prices[1:] / prices[:-1])
    obs_dates = df.index[:-1]
    tgt_dates = pd.DatetimeIndex(df.index[1:], name="Target_Date")
    targets = pd.Series(log_returns, index=obs_dates, name="Target_Log_Return")
    base_prices = pd.Series(prices[:-1], index=obs_dates, name="Base_Price")

    return targets, tgt_dates, base_prices


STATIONARY_LR_FEATURE_COLUMNS = [
    "Log_Return_1d",
    "Lag_Log_Return_1",
    "Lag_Log_Return_2",
    "Lag_Log_Return_3",
    "Rolling_Vol_5",
    "Rolling_Vol_10",
    "MA_Ratio_5",
    "MA_Ratio_10",
    "HL_Range_Ratio",
    "Volume_Log_Ratio",
]

# Supported Target Horizons for Stationary Feature Generation & Execution Alignment (P1.5.1)
TARGET_CLOSE_TO_CLOSE = "close_to_close"          # Legacy default: ln(Close_{t+1} / Close_t)
TARGET_OPEN_TO_OPEN = "open_to_open"              # Next-day open fill 24h: ln(Open_{t+2} / Open_{t+1})
TARGET_OPEN_TO_CLOSE = "open_to_close"            # Next-day open fill intraday: ln(Close_{t+1} / Open_{t+1})
TARGET_NEXT_CLOSE_TO_CLOSE = "next_close_to_close"# Market-on-close fill 24h: ln(Close_{t+2} / Close_{t+1})

VALID_TARGET_TYPES = (
    TARGET_CLOSE_TO_CLOSE,
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
)


def get_minimum_safe_purge_gap(target_type: str) -> int:
    """
    Returns the minimum safe temporal purge gap (number of boundary bars to discard)
    between the end of the training set and the start of the validation/test set in
    a single chronological split (Phase P1.5.3).

    Timing Contract & Mathematical Derivation:
      Let split_idx be the index dividing the historical sequence:
        - Train features X[t] are observed at date D_t (market close).
        - The final training observation is at t* = split_idx - 1.

      Target-Specific Realization vs. Validation Feature Observation:
        1. 'close_to_close' (r_c2c[t] = ln(Close_{t+1} / Close_t)):
           - Train label y_train[t*] realizes at D_{t*+1} Close.
           - Validation feature X[split_idx] is observed at D_{split_idx} Close = D_{t*+1} Close.
           - Feature calculation uses prices up to and including D_{t*+1} Close.
           - The return interval for the last train bar is [Close_{t*}, Close_{t*+1}].
           - The return interval for the first validation bar is [Close_{t*+1}, Close_{t*+2}].
           - These intervals share only a single instantaneous boundary point with zero interior
             overlap. Hence, no future leakage occurs across the boundary.
           - Minimum safe gap: G* = 0.

        2. 'open_to_close' (r_o2c[t] = ln(Close_{t+1} / Open_{t+1})):
           - Train label y_train[t*] realizes at D_{t*+1} Close.
           - Validation feature X[split_idx] is observed at D_{split_idx} Close = D_{t*+1} Close.
           - Validation trade enters at D_{t*+2} Open and exits at D_{t*+2} Close.
           - Return intervals [Open_{t*+1}, Close_{t*+1}] and [Open_{t*+2}, Close_{t*+2}] are
             completely disjoint and separated by the overnight gap [Close_{t*+1}, Open_{t*+2}].
           - Minimum safe gap: G* = 0.

        3. 'open_to_open' (r_o2o[t] = ln(Open_{t+2} / Open_{t+1})):
           - Train label y_train[t*] realizes at D_{t*+2} Open.
           - If G = 0: validation feature X[t*+1] is observed at D_{t*+1} Close.
             Notice that D_{t*+1} Close occurs ~17.5 hours BEFORE D_{t*+2} Open!
             Evaluating a model at D_{t*+1} Close that was trained on y_train[t*] would require
             knowing y_train[t*] before it physically exists in the market.
           - If G = 1: validation feature X[t*+2] is observed at D_{t*+2} Close, which occurs
             ~6.5 hours AFTER y_train[t*] realizes at D_{t*+2} Open.
             Validation trade enters at D_{t*+3} Open and realizes at D_{t*+4} Open.
             The return intervals [Open_{t*+1}, Open_{t*+2}] and [Open_{t*+3}, Open_{t*+4}] are
             separated by the unused buffer period [Open_{t*+2}, Open_{t*+3}].
           - Minimum safe gap: G* = 1.

        4. 'next_close_to_close' (r_nc2c[t] = ln(Close_{t+2} / Close_{t+1})):
           - Train label y_train[t*] realizes at D_{t*+2} Close.
           - If G = 0: validation feature X[t*+1] is observed at D_{t*+1} Close (24h before realization).
           - If G = 1: validation feature X[t*+2] is observed at D_{t*+2} Close, exactly when y_train[t*]
             realizes. Validation trade enters at D_{t*+3} Close and realizes at D_{t*+4} Close.
           - Minimum safe gap: G* = 1.

    Parameters:
      target_type: str, one of VALID_TARGET_TYPES.

    Returns:
      int: 0 for 1-step targets, 1 for 2-step targets.

    Raises:
      ValueError if target_type is not in VALID_TARGET_TYPES.
    """
    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(
            f"Invalid target_type: {target_type!r}. Must be one of {VALID_TARGET_TYPES}."
        )
    if target_type in (TARGET_OPEN_TO_OPEN, TARGET_NEXT_CLOSE_TO_CLOSE):
        return 1
    return 0


def add_stationary_technical_features(
    df: pd.DataFrame,
    target_type: str = TARGET_CLOSE_TO_CLOSE,
) -> pd.DataFrame:
    """
    Computes stationary, scale-invariant technical features designed to mitigate
    unit-root non-stationarity in raw price levels, aligned with the specified
    forward-looking return target (Phase P1.5.1).

    Supported Target Horizons (`target_type`):
      1. 'close_to_close' (Legacy default):
         - Target: ln(Close_{t+1} / Close_t)
         - Base_Price: Close_t
         - Observation: t, Realization: t+1 Close.
         - Requires dropping the final 1 row.
      2. 'open_to_open' (Tradable 24-hour cycle for 'next_open' execution):
         - Target: ln(Open_{t+2} / Open_{t+1})
         - Base_Price: Open_{t+1}
         - Observation: t, Entry: t+1 Open, Exit / Realization: t+2 Open.
         - Requires dropping the final 2 rows (t=N-2 and t=N-1).
      3. 'open_to_close' (Tradable intraday cycle for 'next_open' execution):
         - Target: ln(Close_{t+1} / Open_{t+1})
         - Base_Price: Open_{t+1}
         - Observation: t, Entry: t+1 Open, Exit / Realization: t+1 Close.
         - Requires dropping the final 1 row.
      4. 'next_close_to_close' (Tradable 24-hour cycle for 'next_close' execution):
         - Target: ln(Close_{t+2} / Close_{t+1})
         - Base_Price: Close_{t+1}
         - Observation: t, Entry: t+1 Close, Exit / Realization: t+2 Close.
         - Requires dropping the final 2 rows.

    Features Engineered (all scale-invariant I(0) ratios or log-differences):
      1. Log_Return_1d: ln(Close_t / Close_{t-1})
      2. Lag_Log_Return_1: Log_Return_1d_{t-1} = ln(Close_{t-1} / Close_{t-2})
      3. Lag_Log_Return_2: Log_Return_1d_{t-2} = ln(Close_{t-2} / Close_{t-3})
      4. Lag_Log_Return_3: Log_Return_1d_{t-3} = ln(Close_{t-3} / Close_{t-4})
      5. Rolling_Vol_5: 5-day rolling sample standard deviation (ddof=1) of Log_Return_1d
      6. Rolling_Vol_10: 10-day rolling sample standard deviation (ddof=1) of Log_Return_1d
      7. MA_Ratio_5: Close_t / SMA_5(Close_t) - 1.0 (mean-reversion percentage distance)
      8. MA_Ratio_10: Close_t / SMA_10(Close_t) - 1.0
      9. HL_Range_Ratio: (High_t - Low_t) / Close_t (normalized intraday range proxy)
      10. Volume_Log_Ratio: ln((Volume_t + 1) / SMA_10(Volume_t + 1)) (Laplace-smoothed relative volume)

    Alignment Contract:
      - Each row is labeled by observation date t.
      - Every feature at row t is computed strictly from data at or before date t (no look-ahead).
      - Drops warm-up rows (first 10 rows lack 10-day MA/std) and unobserved target rows at the tail.
      - Length check: requires at least 15 rows of history.
    """
    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(
            f"Invalid target_type: {target_type!r}. Must be one of {VALID_TARGET_TYPES}."
        )

    if len(df) < 15:
        raise InsufficientDataError(
            f"Need at least 15 rows of historical data to compute stationary features and targets, got {len(df)}."
        )

    out = df.copy()
    if not out.index.is_monotonic_increasing:
        out = out.sort_index()
    if out.index.duplicated().any():
        out = out[~out.index.duplicated(keep="last")]

    req_cols = ["Close", "High", "Low"]
    if target_type in (TARGET_OPEN_TO_OPEN, TARGET_OPEN_TO_CLOSE):
        req_cols.append("Open")

    for req_col in req_cols:
        if req_col not in out.columns:
            raise ValueError(f"Missing required price column: '{req_col}'")

    close = out["Close"].astype(float)
    high = out["High"].astype(float)
    low = out["Low"].astype(float)
    open_px = out["Open"].astype(float) if "Open" in out.columns else None
    volume = out["Volume"].astype(float) if "Volume" in out.columns else pd.Series(1.0, index=out.index)

    # Validate finite values across all OHLCV columns present
    if not (np.all(np.isfinite(close)) and np.all(np.isfinite(high)) and np.all(np.isfinite(low))):
        raise ValueError("OHLC prices contain non-finite values (NaN or Inf).")
    if open_px is not None and not np.all(np.isfinite(open_px)):
        raise ValueError("Open price contains non-finite values (NaN or Inf).")
    if "Volume" in out.columns and not np.all(np.isfinite(volume)):
        raise ValueError("Volume contains non-finite values (NaN or Inf).")

    # Validate strictly positive prices and non-negative volume
    if (close <= 0).any() or (high <= 0).any() or (low <= 0).any():
        raise ValueError("Prices must be strictly positive (> 0) to compute stationary features.")
    if open_px is not None and (open_px <= 0).any():
        raise ValueError("Open price must be strictly positive (> 0) to compute stationary features.")
    if "Volume" in out.columns and (volume < 0).any():
        raise ValueError("Volume must be non-negative (>= 0).")

    # Validate High >= Low (equal High/Low is allowed for zero-range bars, but High < Low is strictly invalid)
    if (high < low).any():
        raise ValueError("High price must be greater than or equal to Low price (found High < Low).")

    # 1. Stationary Log Returns and Lags
    log_ret = np.log(close / close.shift(1))
    out["Log_Return_1d"] = log_ret
    out["Lag_Log_Return_1"] = log_ret.shift(1)
    out["Lag_Log_Return_2"] = log_ret.shift(2)
    out["Lag_Log_Return_3"] = log_ret.shift(3)

    # 2. Rolling Volatility
    out["Rolling_Vol_5"] = log_ret.rolling(5).std()
    out["Rolling_Vol_10"] = log_ret.rolling(10).std()

    # 3. Moving Average Ratios (Stationary distance from trend)
    sma_5 = close.rolling(5).mean()
    sma_10 = close.rolling(10).mean()
    out["MA_Ratio_5"] = close / sma_5 - 1.0
    out["MA_Ratio_10"] = close / sma_10 - 1.0

    # 4. Intra-day Range Ratio (Parkinson volatility proxy)
    out["HL_Range_Ratio"] = (high - low) / close

    # 5. Relative Volume (Log-normalized to 10-day volume MA)
    vol_plus_1 = volume.clip(lower=0) + 1.0
    vol_sma_10 = vol_plus_1.rolling(10).mean()
    out["Volume_Log_Ratio"] = np.log(vol_plus_1 / vol_sma_10)

    # 6. Target and Base Price according to target_type
    if target_type == TARGET_CLOSE_TO_CLOSE:
        out["Base_Price"] = close
        out["Target_Log_Return"] = np.log(close.shift(-1) / close)
    elif target_type == TARGET_OPEN_TO_OPEN:
        out["Base_Price"] = open_px.shift(-1)
        out["Target_Log_Return"] = np.log(open_px.shift(-2) / open_px.shift(-1))
    elif target_type == TARGET_OPEN_TO_CLOSE:
        out["Base_Price"] = open_px.shift(-1)
        out["Target_Log_Return"] = np.log(close.shift(-1) / open_px.shift(-1))
    elif target_type == TARGET_NEXT_CLOSE_TO_CLOSE:
        out["Base_Price"] = close.shift(-1)
        out["Target_Log_Return"] = np.log(close.shift(-2) / close.shift(-1))

    out["Target_Type"] = target_type

    # Drop warm-up rows (first 10 rows lack 10-day MA/std) and unobserved target tail rows
    clean = out.dropna(subset=STATIONARY_LR_FEATURE_COLUMNS + ["Target_Log_Return", "Base_Price"])
    return clean


@dataclass
class LogReturnDataset:
    """
    Structured container for stationary log-return regression data.
    Provides typed access to feature matrices, target returns, base prices,
    and associated observation and target realization dates. Supports
    tradable target horizons and temporal purge gap tracking (Phase P1.5.3).
    """
    X_train: np.ndarray
    X_test: np.ndarray
    y_train: np.ndarray
    y_test: np.ndarray
    feature_names: List[str]
    feature_dates_test: pd.DatetimeIndex
    target_dates_test: pd.DatetimeIndex
    base_prices_test: np.ndarray
    feature_dates_train: Optional[pd.DatetimeIndex] = None
    target_dates_train: Optional[pd.DatetimeIndex] = None
    base_prices_train: Optional[np.ndarray] = None
    target_type: str = TARGET_CLOSE_TO_CLOSE
    entry_dates_test: Optional[pd.DatetimeIndex] = None
    entry_dates_train: Optional[pd.DatetimeIndex] = None
    purge_gap: int = 0
    purged_feature_dates: Optional[pd.DatetimeIndex] = None
    purged_entry_dates: Optional[pd.DatetimeIndex] = None
    purged_target_dates: Optional[pd.DatetimeIndex] = None
    purged_indices: Optional[List[int]] = None

    def to_tuple(
        self,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray]:
        """Converts to the canonical 8-tuple representation."""
        return (
            self.X_train,
            self.X_test,
            self.y_train,
            self.y_test,
            self.feature_names,
            self.feature_dates_test,
            self.target_dates_test,
            self.base_prices_test,
        )

    @classmethod
    def from_tuple(
        cls,
        data_tuple: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray],
        target_type: str = TARGET_CLOSE_TO_CLOSE,
        entry_dates_test: Optional[pd.DatetimeIndex] = None,
        entry_dates_train: Optional[pd.DatetimeIndex] = None,
        purge_gap: int = 0,
        purged_feature_dates: Optional[pd.DatetimeIndex] = None,
        purged_entry_dates: Optional[pd.DatetimeIndex] = None,
        purged_target_dates: Optional[pd.DatetimeIndex] = None,
        purged_indices: Optional[List[int]] = None,
    ) -> "LogReturnDataset":
        """Constructs a LogReturnDataset instance from the canonical 8-tuple representation."""
        return cls(
            X_train=data_tuple[0],
            X_test=data_tuple[1],
            y_train=data_tuple[2],
            y_test=data_tuple[3],
            feature_names=data_tuple[4],
            feature_dates_test=data_tuple[5],
            target_dates_test=data_tuple[6],
            base_prices_test=data_tuple[7],
            target_type=target_type,
            entry_dates_test=entry_dates_test,
            entry_dates_train=entry_dates_train,
            purge_gap=purge_gap,
            purged_feature_dates=purged_feature_dates,
            purged_entry_dates=purged_entry_dates,
            purged_target_dates=purged_target_dates,
            purged_indices=purged_indices,
        )


def prepare_log_return_regression_data(
    df: pd.DataFrame,
    split_ratio: float = None,
    as_dataset: bool = False,
    target_type: str = TARGET_CLOSE_TO_CLOSE,
    purge_gap: Optional[int] = None,
) -> Union[
    Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray],
    LogReturnDataset,
]:
    """
    Prepares strictly aligned, stationary feature matrix and log-return targets
    for time-series regression. Supports tradable target horizons (Phase P1.5.1)
    and single-split temporal purge hardening (Phase P1.5.3).

    Canonical Return Interface:
      By default (as_dataset=False), returns the canonical 8-tuple:
        (X_train, X_test, y_train, y_test, feature_names, feature_dates_test, target_dates_test, base_prices_test)
      When as_dataset=True, returns a strongly typed LogReturnDataset instance containing both test
      and train partition metadata, entry/target dates, and purged boundary details.

    Temporal Purge Gap Contract (Phase P1.5.3):
      - `purge_gap`: optional number of boundary bars to discard between the training set
        and the validation/test set.
      - If `purge_gap is None`, defaults to `get_minimum_safe_purge_gap(target_type)`:
          * 0 for 'close_to_close' and 'open_to_close' (preserves legacy behavior).
          * 1 for 'open_to_open' and 'next_close_to_close' (prevents temporal reversal).
      - Passing a negative purge_gap raises ValueError.
      - Passing a purge_gap strictly below the minimum safe purge gap raises ValueError.
      - Conservative purge gaps (e.g. >= min_safe) are fully supported.

    Historical Feature Lookback vs. Future Label Leakage:
      Features observed at date D_t legitimately use backward-looking historical prices
      (e.g. 5-day rolling volatility). Historical prices are published, immutable market
      facts; looking back at them does not constitute future leakage.
      Leakage exists only when the training target y_train[t*] realizes after the validation
      features X_test[0] are observed or validation trades entered. The purge gap safely
      discards the overlapping boundary observation(s).

    Alignment and Date Conventions:
      - feature_dates_test[i]: the date features X_test[i] were observed (time t).
      - entry_dates_test[i]: the date trade entry is executed (time t+1).
      - target_dates_test[i]: the date target y_test[i] was realized (time t+1 or t+2 depending on target_type).
      - base_prices_test[i]: price for return/price reconstruction:
          * close_to_close: Close_t
          * open_to_open: Open_{t+1}
          * open_to_close: Open_{t+1}
          * next_close_to_close: Close_{t+1}

    Returns:
      8-tuple or LogReturnDataset depending on as_dataset flag.
    """
    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(
            f"Invalid target_type: {target_type!r}. Must be one of {VALID_TARGET_TYPES}."
        )

    min_safe_gap = get_minimum_safe_purge_gap(target_type)
    if purge_gap is None:
        resolved_purge_gap = min_safe_gap
    else:
        if not isinstance(purge_gap, (int, np.integer)):
            raise TypeError(f"purge_gap must be an integer, got {type(purge_gap).__name__}.")
        if purge_gap < 0:
            raise ValueError(f"purge_gap must be non-negative, got {purge_gap}.")
        if purge_gap < min_safe_gap:
            raise ValueError(
                f"purge_gap={purge_gap} is unsafe for target_type={target_type!r}. "
                f"Minimum safe purge gap is {min_safe_gap} bar(s) to prevent temporal leakage "
                f"between training label realization and validation feature observation."
            )
        resolved_purge_gap = int(purge_gap)

    split_ratio = split_ratio or config.TRAIN_TEST_SPLIT
    featured = add_stationary_technical_features(df, target_type=target_type)
    feature_cols = STATIONARY_LR_FEATURE_COLUMNS

    X = featured[feature_cols].to_numpy(dtype=float)
    y = featured["Target_Log_Return"].to_numpy(dtype=float)
    base_prices = featured["Base_Price"].to_numpy(dtype=float)

    obs_dates = featured.index

    # Exact calendar alignment for entry and target realization dates
    if not df.index.is_monotonic_increasing or df.index.has_duplicates:
        df_clean = df[~df.index.duplicated(keep="last")].sort_index()
    else:
        df_clean = df

    positions = df_clean.index.get_indexer(obs_dates)
    if (positions < 0).any():
        raise ValueError("Observation dates not found in source DataFrame.")

    if target_type in (TARGET_OPEN_TO_OPEN, TARGET_NEXT_CLOSE_TO_CLOSE):
        if (positions + 2 >= len(df_clean.index)).any():
            raise ValueError("Observation row includes bar with no horizon+2 trading day.")
        entry_dates = df_clean.index[positions + 1]
        target_dates = df_clean.index[positions + 2]
    else:
        if (positions + 1 >= len(df_clean.index)).any():
            raise ValueError("Observation row includes the final bar with no next trading day.")
        entry_dates = df_clean.index[positions + 1]
        target_dates = df_clean.index[positions + 1]

    # Explicit alignment assertions
    assert len(X) == len(y) == len(obs_dates) == len(target_dates) == len(base_prices) == len(entry_dates)
    assert np.all(entry_dates > obs_dates), "Entry dates must be strictly in the future of feature dates."
    if target_type in (TARGET_OPEN_TO_OPEN, TARGET_NEXT_CLOSE_TO_CLOSE):
        assert np.all(target_dates > entry_dates), "Target dates must be strictly after entry dates."
    else:
        assert np.all(target_dates >= entry_dates), "Target dates must be at or after entry dates."
    assert np.all(np.isfinite(X)), "Feature matrix contains non-finite values."
    assert np.all(np.isfinite(y)), "Target array contains non-finite values."
    assert np.all(base_prices > 0), "Base prices must be strictly positive."

    split_idx = int(len(X) * split_ratio)
    val_start_idx = split_idx + resolved_purge_gap
    if split_idx < 10 or (len(X) - val_start_idx) < 5:
        raise InsufficientDataError(
            f"Not enough rows ({len(X)}) for a meaningful train/test split with "
            f"split_ratio={split_ratio} and purge_gap={resolved_purge_gap}."
        )

    X_train, X_test = X[:split_idx], X[val_start_idx:]
    y_train, y_test = y[:split_idx], y[val_start_idx:]
    feature_dates_test = obs_dates[val_start_idx:]
    target_dates_test = target_dates[val_start_idx:]
    entry_dates_test = entry_dates[val_start_idx:]
    base_prices_test = base_prices[val_start_idx:]

    purged_indices = list(range(split_idx, val_start_idx))
    purged_feature_dates = obs_dates[split_idx:val_start_idx]
    purged_entry_dates = entry_dates[split_idx:val_start_idx]
    purged_target_dates = target_dates[split_idx:val_start_idx]

    if as_dataset:
        return LogReturnDataset(
            X_train=X_train,
            X_test=X_test,
            y_train=y_train,
            y_test=y_test,
            feature_names=feature_cols,
            feature_dates_test=feature_dates_test,
            target_dates_test=target_dates_test,
            base_prices_test=base_prices_test,
            feature_dates_train=obs_dates[:split_idx],
            target_dates_train=target_dates[:split_idx],
            base_prices_train=base_prices[:split_idx],
            target_type=target_type,
            entry_dates_test=entry_dates_test,
            entry_dates_train=entry_dates[:split_idx],
            purge_gap=resolved_purge_gap,
            purged_feature_dates=purged_feature_dates,
            purged_entry_dates=purged_entry_dates,
            purged_target_dates=purged_target_dates,
            purged_indices=purged_indices,
        )

    return (
        X_train,
        X_test,
        y_train,
        y_test,
        feature_cols,
        feature_dates_test,
        target_dates_test,
        base_prices_test,
    )


def prepare_log_return_dataset(
    df: pd.DataFrame,
    split_ratio: float = None,
    target_type: str = TARGET_CLOSE_TO_CLOSE,
    purge_gap: Optional[int] = None,
) -> LogReturnDataset:
    """Convenience wrapper returning a strongly typed LogReturnDataset directly."""
    return prepare_log_return_regression_data(
        df,
        split_ratio=split_ratio,
        as_dataset=True,
        target_type=target_type,
        purge_gap=purge_gap,
    )


@dataclass
class DirectionalDataset:
    """
    Structured container for stationary directional classification data.
    Provides typed access to feature matrices, discrete directional targets (+1, -1, 0),
    continuous log returns, base prices, and associated observation, entry, and target realization dates.
    Supports temporal purge gap tracking (Phase P1.5.3).
    """
    X_train: np.ndarray
    X_test: np.ndarray
    y_train: np.ndarray
    y_test: np.ndarray
    feature_names: List[str]
    feature_dates_test: pd.DatetimeIndex
    target_dates_test: pd.DatetimeIndex
    base_prices_test: np.ndarray
    raw_returns_train: Optional[np.ndarray] = None
    raw_returns_test: Optional[np.ndarray] = None
    feature_dates_train: Optional[pd.DatetimeIndex] = None
    target_dates_train: Optional[pd.DatetimeIndex] = None
    base_prices_train: Optional[np.ndarray] = None
    threshold: float = 0.0
    classes: Tuple[int, ...] = (-1, 0, 1)
    target_type: str = TARGET_CLOSE_TO_CLOSE
    entry_dates_test: Optional[pd.DatetimeIndex] = None
    entry_dates_train: Optional[pd.DatetimeIndex] = None
    purge_gap: int = 0
    purged_feature_dates: Optional[pd.DatetimeIndex] = None
    purged_entry_dates: Optional[pd.DatetimeIndex] = None
    purged_target_dates: Optional[pd.DatetimeIndex] = None
    purged_indices: Optional[List[int]] = None

    def to_tuple(
        self,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray]:
        """Converts to the canonical 8-tuple representation."""
        return (
            self.X_train,
            self.X_test,
            self.y_train,
            self.y_test,
            self.feature_names,
            self.feature_dates_test,
            self.target_dates_test,
            self.base_prices_test,
        )

    @classmethod
    def from_tuple(
        cls,
        data_tuple: Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray],
        threshold: float = 0.0,
        raw_returns_train: Optional[np.ndarray] = None,
        raw_returns_test: Optional[np.ndarray] = None,
        target_type: str = TARGET_CLOSE_TO_CLOSE,
        entry_dates_test: Optional[pd.DatetimeIndex] = None,
        entry_dates_train: Optional[pd.DatetimeIndex] = None,
        purge_gap: int = 0,
        purged_feature_dates: Optional[pd.DatetimeIndex] = None,
        purged_entry_dates: Optional[pd.DatetimeIndex] = None,
        purged_target_dates: Optional[pd.DatetimeIndex] = None,
        purged_indices: Optional[List[int]] = None,
    ) -> "DirectionalDataset":
        """Constructs a DirectionalDataset from canonical 8-tuple."""
        return cls(
            X_train=data_tuple[0],
            X_test=data_tuple[1],
            y_train=data_tuple[2],
            y_test=data_tuple[3],
            feature_names=data_tuple[4],
            feature_dates_test=data_tuple[5],
            target_dates_test=data_tuple[6],
            base_prices_test=data_tuple[7],
            threshold=threshold,
            raw_returns_train=raw_returns_train,
            raw_returns_test=raw_returns_test,
            target_type=target_type,
            entry_dates_test=entry_dates_test,
            entry_dates_train=entry_dates_train,
            purge_gap=purge_gap,
            purged_feature_dates=purged_feature_dates,
            purged_entry_dates=purged_entry_dates,
            purged_target_dates=purged_target_dates,
            purged_indices=purged_indices,
        )


def prepare_directional_classification_data(
    df: pd.DataFrame,
    threshold: float = 0.0,
    split_ratio: float = None,
    as_dataset: bool = False,
    drop_neutral: bool = False,
    target_type: str = TARGET_CLOSE_TO_CLOSE,
    purge_gap: Optional[int] = None,
) -> Union[
    Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], pd.DatetimeIndex, pd.DatetimeIndex, np.ndarray],
    DirectionalDataset,
]:
    """
    Prepares strictly aligned, stationary feature matrix and directional classification targets
    for time-series classification. Supports tradable target horizons (Phase P1.5.1)
    and single-split temporal purge hardening (Phase P1.5.3).

    Directional Target Contract:
      - For observation time t, feature vector X[t] predicts direction realized across target horizon:
          +1 (Up):      r(target) > threshold
          -1 (Down):    r(target) < -threshold
           0 (Neutral): -threshold <= r(target) <= threshold

    Temporal Purge Gap Contract (Phase P1.5.3):
      - `purge_gap`: optional number of boundary bars to discard between the training set
        and the validation/test set.
      - If `purge_gap is None`, defaults to `get_minimum_safe_purge_gap(target_type)`:
          * 0 for 'close_to_close' and 'open_to_close' (preserves legacy behavior).
          * 1 for 'open_to_open' and 'next_close_to_close' (prevents temporal reversal).
      - Passing a negative purge_gap raises ValueError.
      - Passing a purge_gap strictly below the minimum safe purge gap raises ValueError.
      - Conservative purge gaps (e.g. >= min_safe) are fully supported.

    Parameters:
      df: DataFrame with OHLCV data.
      threshold: non-negative threshold defining the neutral band. Default 0.0.
      split_ratio: train/test split ratio (defaults to config.TRAIN_TEST_SPLIT).
      as_dataset: whether to return DirectionalDataset or canonical 8-tuple.
      drop_neutral: whether to drop neutral (0) observations for binary classification.
      target_type: target return horizon ('close_to_close', 'open_to_open', 'open_to_close', 'next_close_to_close').
      purge_gap: optional temporal purge gap (int).

    Returns:
      8-tuple or DirectionalDataset.
    """
    if threshold < 0.0:
        raise ValueError(f"Directional threshold must be non-negative, got {threshold}.")

    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(
            f"Invalid target_type: {target_type!r}. Must be one of {VALID_TARGET_TYPES}."
        )

    min_safe_gap = get_minimum_safe_purge_gap(target_type)
    if purge_gap is None:
        resolved_purge_gap = min_safe_gap
    else:
        if not isinstance(purge_gap, (int, np.integer)):
            raise TypeError(f"purge_gap must be an integer, got {type(purge_gap).__name__}.")
        if purge_gap < 0:
            raise ValueError(f"purge_gap must be non-negative, got {purge_gap}.")
        if purge_gap < min_safe_gap:
            raise ValueError(
                f"purge_gap={purge_gap} is unsafe for target_type={target_type!r}. "
                f"Minimum safe purge gap is {min_safe_gap} bar(s) to prevent temporal leakage "
                f"between training label realization and validation feature observation."
            )
        resolved_purge_gap = int(purge_gap)

    split_ratio = split_ratio or config.TRAIN_TEST_SPLIT
    featured = add_stationary_technical_features(df, target_type=target_type)
    feature_cols = STATIONARY_LR_FEATURE_COLUMNS

    X = featured[feature_cols].to_numpy(dtype=float)
    raw_returns = featured["Target_Log_Return"].to_numpy(dtype=float)
    base_prices = featured["Base_Price"].to_numpy(dtype=float)
    obs_dates = featured.index

    # Exact calendar alignment for entry and target realization dates
    if not df.index.is_monotonic_increasing or df.index.has_duplicates:
        df_clean = df[~df.index.duplicated(keep="last")].sort_index()
    else:
        df_clean = df

    positions = df_clean.index.get_indexer(obs_dates)
    if (positions < 0).any():
        raise ValueError("Observation dates not found in source DataFrame.")

    if target_type in (TARGET_OPEN_TO_OPEN, TARGET_NEXT_CLOSE_TO_CLOSE):
        if (positions + 2 >= len(df_clean.index)).any():
            raise ValueError("Observation row includes bar with no horizon+2 trading day.")
        entry_dates = df_clean.index[positions + 1]
        target_dates = df_clean.index[positions + 2]
    else:
        if (positions + 1 >= len(df_clean.index)).any():
            raise ValueError("Observation row includes the final bar with no next trading day.")
        entry_dates = df_clean.index[positions + 1]
        target_dates = df_clean.index[positions + 1]

    # Explicit alignment assertions
    assert len(X) == len(raw_returns) == len(obs_dates) == len(target_dates) == len(base_prices) == len(entry_dates)
    assert np.all(entry_dates > obs_dates), "Entry dates must be strictly in the future of feature dates."
    if target_type in (TARGET_OPEN_TO_OPEN, TARGET_NEXT_CLOSE_TO_CLOSE):
        assert np.all(target_dates > entry_dates), "Target dates must be strictly after entry dates."
    else:
        assert np.all(target_dates >= entry_dates), "Target dates must be at or after entry dates."
    assert np.all(np.isfinite(X)), "Feature matrix contains non-finite values."
    assert np.all(np.isfinite(raw_returns)), "Target return array contains non-finite values."
    assert np.all(base_prices > 0), "Base prices must be strictly positive."

    y_directional = compute_directional_targets(raw_returns, threshold=threshold)

    if drop_neutral:
        mask = (y_directional != 0)
        X = X[mask]
        raw_returns = raw_returns[mask]
        base_prices = base_prices[mask]
        obs_dates = obs_dates[mask]
        entry_dates = entry_dates[mask]
        target_dates = target_dates[mask]
        y_directional = y_directional[mask]

    n_samples = len(X)
    split_idx = int(n_samples * split_ratio)
    val_start_idx = split_idx + resolved_purge_gap
    if split_idx < 10 or (n_samples - val_start_idx) < 5:
        raise InsufficientDataError(
            f"Not enough rows ({n_samples}) for a meaningful train/test split with "
            f"split_ratio={split_ratio} and purge_gap={resolved_purge_gap}."
        )

    X_train, X_test = X[:split_idx], X[val_start_idx:]
    y_train, y_test = y_directional[:split_idx], y_directional[val_start_idx:]
    returns_train, returns_test = raw_returns[:split_idx], raw_returns[val_start_idx:]
    base_prices_train, base_prices_test = base_prices[:split_idx], base_prices[val_start_idx:]
    dates_train, dates_test = obs_dates[:split_idx], obs_dates[val_start_idx:]
    entry_dates_train, entry_dates_test = entry_dates[:split_idx], entry_dates[val_start_idx:]
    t_dates_train, t_dates_test = target_dates[:split_idx], target_dates[val_start_idx:]

    purged_indices = list(range(split_idx, val_start_idx))
    purged_feature_dates = obs_dates[split_idx:val_start_idx]
    purged_entry_dates = entry_dates[split_idx:val_start_idx]
    purged_target_dates = target_dates[split_idx:val_start_idx]

    classes = tuple(sorted(np.unique(y_directional).tolist()))

    if as_dataset:
        return DirectionalDataset(
            X_train=X_train,
            X_test=X_test,
            y_train=y_train,
            y_test=y_test,
            feature_names=feature_cols,
            feature_dates_test=dates_test,
            target_dates_test=t_dates_test,
            base_prices_test=base_prices_test,
            raw_returns_train=returns_train,
            raw_returns_test=returns_test,
            feature_dates_train=dates_train,
            target_dates_train=t_dates_train,
            base_prices_train=base_prices_train,
            threshold=threshold,
            classes=classes,
            target_type=target_type,
            entry_dates_test=entry_dates_test,
            entry_dates_train=entry_dates_train,
            purge_gap=resolved_purge_gap,
            purged_feature_dates=purged_feature_dates,
            purged_entry_dates=purged_entry_dates,
            purged_target_dates=purged_target_dates,
            purged_indices=purged_indices,
        )

    return (
        X_train,
        X_test,
        y_train,
        y_test,
        feature_cols,
        dates_test,
        t_dates_test,
        base_prices_test,
    )


def build_latest_stationary_feature_row(df: pd.DataFrame) -> Tuple[np.ndarray, float, pd.Timestamp]:
    """
    Builds the single stationary feature row representing the MOST RECENT observation
    in df (today, time t) for forecasting tomorrow's log return r_{t+1}.

    End-of-Day (EOD) Daily Candle Assumption:
      - This function strictly assumes that df contains finalized, settled daily candles.
      - During active trading hours (intraday), the newest candle's Volume, High, and Low are
        partial. In particular, comparing an incomplete partial-day Volume against a 10-day
        daily volume SMA (SMA_10(Volume)) severely distorts Volume_Log_Ratio (producing an
        artificial negative volume shock of -2.0 to -4.0).
      - If intraday forecasting is required, use a separate dedicated intraday pipeline with
        time-of-day volume scaling or drop the forming candle before calling this function.

    Returns:
      (features_1d, latest_close_price, latest_date)

    At prediction time:
      pred_log_ret = model.predict(features_1d.reshape(1, -1))[0]
      pred_price = reconstruct_price_from_log_return(latest_close_price, pred_log_ret)
    """
    if len(df) < 15:
        raise InsufficientDataError(
            f"Need at least 15 rows of history to compute stationary features for the latest day, got {len(df)}."
        )

    out = df.copy()
    if not out.index.is_monotonic_increasing:
        out = out.sort_index()
    if out.index.duplicated().any():
        out = out[~out.index.duplicated(keep="last")]

    for req_col in ("Close", "High", "Low"):
        if req_col not in out.columns:
            raise ValueError(f"Missing required price column: '{req_col}'")

    close = out["Close"].astype(float)
    high = out["High"].astype(float)
    low = out["Low"].astype(float)
    volume = out["Volume"].astype(float) if "Volume" in out.columns else pd.Series(1.0, index=out.index)

    if not (np.all(np.isfinite(close)) and np.all(np.isfinite(high)) and np.all(np.isfinite(low))):
        raise ValueError("OHLC prices contain non-finite values (NaN or Inf).")
    if (close <= 0).any() or (high <= 0).any() or (low <= 0).any():
        raise ValueError("Prices must be strictly positive (> 0) to compute stationary features.")
    if (high < low).any():
        raise ValueError("High price must be greater than or equal to Low price (found High < Low).")

    log_ret = np.log(close / close.shift(1))
    out["Log_Return_1d"] = log_ret
    out["Lag_Log_Return_1"] = log_ret.shift(1)
    out["Lag_Log_Return_2"] = log_ret.shift(2)
    out["Lag_Log_Return_3"] = log_ret.shift(3)
    out["Rolling_Vol_5"] = log_ret.rolling(5).std()
    out["Rolling_Vol_10"] = log_ret.rolling(10).std()
    out["MA_Ratio_5"] = close / close.rolling(5).mean() - 1.0
    out["MA_Ratio_10"] = close / close.rolling(10).mean() - 1.0
    out["HL_Range_Ratio"] = (high - low) / close

    vol_plus_1 = volume.clip(lower=0) + 1.0
    out["Volume_Log_Ratio"] = np.log(vol_plus_1 / vol_plus_1.rolling(10).mean())

    last_row = out[STATIONARY_LR_FEATURE_COLUMNS].iloc[-1]
    if last_row.isna().any():
        raise InsufficientDataError("Not enough history to compute all stationary features for the latest day.")

    latest_close = float(close.iloc[-1])
    latest_date = out.index[-1]
    return last_row.to_numpy(dtype=float), latest_close, latest_date


def build_latest_lstm_window(df: pd.DataFrame, scaler, lookback: int, target_mode: str):
    """
    Builds the lookback window ending at the MOST RECENT day in `df` (today),
    for a genuine next-day (tomorrow) LSTM forecast -- the LSTM counterpart
    to build_latest_feature_row() above, and fixing the exact same class of
    bug: the LSTM's test sequences (from prepare_lstm_data /
    prepare_lstm_return_data) have their last sequence's TARGET equal to
    today's already-known close, so using that last sequence's window for
    "predict_next" is blind to today's actual value in the same way.

    Uses the SAME already-fitted (train-only) scaler to transform -- it is
    never re-fit here, only applied, so this stays leakage-safe: nothing
    about today's price influences the scaler's own parameters.

    Returns (window_scaled, base_price):
      - window_scaled: shape (lookback,), ready for LSTMPredictor.predict_next()
      - base_price: today's actual close, needed to reconstruct a price
        prediction from a predicted RETURN. None when target_mode == "price"
        (not needed there -- predict_next returns a price directly).
    """
    close = df["Close"].values
    target_mode = (target_mode or "return").strip().lower()

    if target_mode == "return":
        if len(close) < lookback + 1:
            raise InsufficientDataError(
                f"Need at least {lookback + 1} rows of Close prices to build a "
                f"{lookback}-day return window for the latest day."
            )
        returns = (close[1:] - close[:-1]) / close[:-1]
        window_raw = returns[-lookback:].reshape(-1, 1)
        window_scaled = scaler.transform(window_raw).flatten()
        base_price = float(close[-1])
        return window_scaled, base_price

    if len(close) < lookback:
        raise InsufficientDataError(
            f"Need at least {lookback} rows of Close prices to build the latest window."
        )
    window_raw = close[-lookback:].reshape(-1, 1)
    window_scaled = scaler.transform(window_raw).flatten()
    return window_scaled, None


def window_scaled_series(train_scaled: np.ndarray, test_scaled: np.ndarray, lookback: int):
    """
    Pure windowing step (no scaler fit/transform here -- the caller has
    already scaled both arrays). Shared by build_lstm_sequences_leakage_safe
    (which fits a fresh scaler on train_raw first) and by pipeline.py's
    checkpoint-loading path (which reuses an already-fitted scaler loaded
    from disk, and must never re-fit it -- a loaded checkpoint's scaler
    parameters are part of what makes its predictions meaningful).

    Returns: X_train, y_train, X_test, y_test (all as plain windowed arrays;
    reshape to (n, lookback, 1) is left to the caller).
    """
    X_train, y_train = [], []
    for i in range(lookback, len(train_scaled)):
        X_train.append(train_scaled[i - lookback:i, 0])
        y_train.append(train_scaled[i, 0])

    context_tail = train_scaled[-lookback:]
    combined_test = np.concatenate([context_tail, test_scaled], axis=0)
    X_test, y_test = [], []
    for i in range(lookback, len(combined_test)):
        X_test.append(combined_test[i - lookback:i, 0])
        y_test.append(combined_test[i, 0])

    return np.array(X_train), np.array(y_train), np.array(X_test), np.array(y_test)


def build_lstm_sequences_leakage_safe(train_raw: np.ndarray, test_raw: np.ndarray, lookback: int):
    """
    Shared leakage-safe scaling + windowing core used by both
    prepare_lstm_data() (single train/test split) and validation.py's
    walk-forward validation (many expanding-window folds), so both paths
    follow the exact same "fit scaler on train only" rule instead of two
    subtly different implementations drifting apart over time.

    train_raw / test_raw: 2D arrays of shape (n, 1) of raw (unscaled) closing
    prices, already split chronologically by the caller.

    Returns: X_train, y_train, X_test, y_test, scaler
    """
    if len(train_raw) <= lookback:
        raise InsufficientDataError(
            f"Training portion has only {len(train_raw)} rows, but LOOKBACK_WINDOW="
            f"{lookback} requires more than that just to build a single training "
            f"sequence."
        )
    if len(test_raw) < 1:
        raise InsufficientDataError("Test portion is empty -- nothing to validate against.")

    from sklearn.preprocessing import MinMaxScaler   # here, not at the top: loading it takes seconds
    scaler = MinMaxScaler(feature_range=(0, 1))
    scaler.fit(train_raw)

    train_scaled = scaler.transform(train_raw)
    test_scaled = scaler.transform(test_raw)

    X_train, y_train, X_test, y_test = window_scaled_series(train_scaled, test_scaled, lookback)
    X_train = X_train.reshape((X_train.shape[0], X_train.shape[1], 1))
    X_test = X_test.reshape((X_test.shape[0], X_test.shape[1], 1))

    return X_train, y_train, X_test, y_test, scaler


def purged_train_val_split(
    X: np.ndarray,
    y: np.ndarray,
    lookback: int,
    val_ratio: float = 0.1,
    min_train_samples: int = 10,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, int]:
    """
    Split time-series sliding-window sequences into chronological train and validation sets
    with a purged lookback gap at the boundary to eliminate temporal leakage.

    In sliding-window sequences, the last training sequences immediately preceding
    the validation set have targets and feature observations that overlap with the
    feature lookback window of the first validation sequence.

    By purging `lookback` sequences immediately prior to the validation slice,
    we ensure that:
      max(train_target_time_index) < min(val_feature_start_time_index)

    Parameters:
      X: sequence array of shape (N, lookback, features) or (N, lookback)
      y: target array of shape (N,)
      lookback: length of the lookback window
      val_ratio: fraction of sequences to allocate to validation (default 0.1)
      min_train_samples: minimum required training samples after purge

    Returns:
      (X_train, y_train, X_val, y_val, n_purged)
      If N is too small to purge without dropping below min_train_samples,
      gracefully adjusts the purge gap or returns (X, y, empty_X, empty_y, 0).
    """
    n_total = len(X)
    if n_total <= 0:
        return X[:0], y[:0], X[:0], y[:0], 0

    val_count = int(n_total * val_ratio)
    if val_count < 1 or val_ratio <= 0.0:
        return X, y, X[:0], y[:0], 0

    purge_gap = max(0, int(lookback))
    train_end = n_total - val_count - purge_gap

    if train_end < min_train_samples:
        if n_total - val_count >= min_train_samples:
            train_end = min_train_samples
            purge_gap = n_total - val_count - train_end
        else:
            return X, y, X[:0], y[:0], 0

    X_train_purged = X[:train_end]
    y_train_purged = y[:train_end]
    X_val = X[n_total - val_count:]
    y_val = y[n_total - val_count:]
    return X_train_purged, y_train_purged, X_val, y_val, purge_gap


def purged_train_val_split_with_metadata(
    X: np.ndarray,
    y: np.ndarray,
    lookback: int,
    val_ratio: float = 0.1,
    min_train_samples: int = 10,
    metadata: Optional[Dict[str, Union[np.ndarray, pd.Series, list]]] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, int, dict, dict]:
    """
    Split time-series sliding-window sequences into chronological train and validation sets
    with a purged lookback gap at the boundary to eliminate temporal leakage, while
    simultaneously slicing all associated temporal metadata (e.g. feature_dates, target_dates, base_prices).

    Parameters:
      X: sequence array of shape (N, ...)
      y: target array of shape (N,)
      lookback: length of the lookback window
      val_ratio: fraction of sequences to allocate to validation (default 0.1)
      min_train_samples: minimum required training samples after purge
      metadata: optional dictionary of name -> array-like of length N

    Returns:
      (X_train_purged, y_train_purged, X_val, y_val, purge_gap, metadata_train, metadata_val)

    Boundary Guarantee:
      max(train_target_time_index) < min(val_feature_start_time_index)
    """
    n_total = len(X)
    meta = metadata or {}
    for k, v in meta.items():
        if len(v) != n_total:
            raise ValueError(f"Metadata '{k}' has length {len(v)}, expected {n_total}.")

    if n_total <= 0:
        meta_empty = {k: (v[:0] if hasattr(v, "__getitem__") else []) for k, v in meta.items()}
        return X[:0], y[:0], X[:0], y[:0], 0, meta_empty, meta_empty

    val_count = int(n_total * val_ratio)
    if val_count < 1 or val_ratio <= 0.0:
        meta_train = {k: v for k, v in meta.items()}
        meta_val = {k: (v[:0] if hasattr(v, "__getitem__") else []) for k, v in meta.items()}
        return X, y, X[:0], y[:0], 0, meta_train, meta_val

    purge_gap = max(0, int(lookback))
    train_end = n_total - val_count - purge_gap

    if train_end < min_train_samples:
        if n_total - val_count >= min_train_samples:
            train_end = min_train_samples
            purge_gap = n_total - val_count - train_end
        else:
            meta_train = {k: v for k, v in meta.items()}
            meta_val = {k: (v[:0] if hasattr(v, "__getitem__") else []) for k, v in meta.items()}
            return X, y, X[:0], y[:0], 0, meta_train, meta_val

    val_start = n_total - val_count
    X_train_purged = X[:train_end]
    y_train_purged = y[:train_end]
    X_val = X[val_start:]
    y_val = y[val_start:]

    def _slice(obj, start, stop):
        if hasattr(obj, "iloc"):
            return obj.iloc[start:stop]
        return np.asarray(obj)[start:stop]

    meta_train = {k: _slice(v, 0, train_end) for k, v in meta.items()}
    meta_val = {k: _slice(v, val_start, n_total) for k, v in meta.items()}

    return X_train_purged, y_train_purged, X_val, y_val, purge_gap, meta_train, meta_val


def prepare_lstm_data(df: pd.DataFrame, lookback: int = None, split_ratio: float = None):
    """
    Builds sliding-window sequences of scaled closing prices for the LSTM.
    Returns X_train, X_test, y_train, y_test, scaler, dates_test

    LEAKAGE-SAFE PIPELINE (important):
    Earlier versions of this function fit the MinMaxScaler on the FULL
    price series (train + test) before splitting -- that lets the scaler's
    min/max be influenced by future (test-period) prices, which then leak
    into every training sequence via the scaled values. That is a real
    data-leakage bug for time series.

    Correct order, followed here:
      1. Split the RAW closing prices chronologically first (no shuffling).
      2. Fit MinMaxScaler ONLY on the training portion.
      3. Transform the training portion with that scaler.
      4. Transform the test portion with the SAME (already-fitted) scaler
         -- the scaler's parameters never see test data.
      5. Build sliding-window sequences from the scaled train/test arrays.

    One subtlety: to produce a prediction for the *first* test-set day, the
    LSTM needs `lookback` prior days of context. Those prior days are the
    tail end of the training period -- real historical data that legitimately
    precedes every test point, so using them is not leakage (nothing from
    the test period is used to build them, and they were scaled using the
    train-only scaler). This mirrors how the model would actually be used
    in production: to predict tomorrow, you always look at some number of
    real past days, some of which will always be "older than your last
    retrain".
    """
    lookback = lookback or config.LOOKBACK_WINDOW
    split_ratio = split_ratio or config.TRAIN_TEST_SPLIT

    if not df.index.is_monotonic_increasing:
        df = df.sort_index()
    if df.index.duplicated().any():
        df = df[~df.index.duplicated(keep="last")]

    close_prices = df["Close"].values.reshape(-1, 1)
    dates = df.index

    split_idx = int(len(close_prices) * split_ratio)
    train_raw = close_prices[:split_idx]
    test_raw = close_prices[split_idx:]
    test_dates = dates[split_idx:]

    X_train, y_train, X_test, y_test, scaler = build_lstm_sequences_leakage_safe(
        train_raw, test_raw, lookback
    )
    seq_dates_test = list(test_dates)  # one date per test sequence (see helper docstring)

    return X_train, X_test, y_train, y_test, scaler, seq_dates_test


def prepare_lstm_return_data(df: pd.DataFrame, lookback: int = None, split_ratio: float = None):
    """
    Alternative to prepare_lstm_data(): instead of mapping a window of past
    RAW PRICES to the next raw price, this maps a window of past daily
    RETURNS (% change) to the next day's return.

    Motivation: raw closing prices are non-stationary -- their level drifts
    over time, so whatever numeric range the MinMaxScaler saw during
    training (necessarily train-only, to stay leakage-safe) can be a poor
    match for the test period's price range whenever the stock has trended
    up or down since training. The LSTM's internal gates (sigmoid/tanh) are
    saturating, so asking the network to extrapolate to scaled values well
    outside [0, 1] (which legitimately happens after a leakage-safe,
    train-only scaler fit -- see prepare_lstm_data's docstring) can produce
    materially worse predictions than a model that never has to extrapolate
    that way in the first place. Daily returns don't drift the same way: a
    stock's typical day-to-day % move tends to stay in a broadly similar
    range whether the stock is at $50 or $500, so a return-based target is
    more stationary and less prone to this specific failure mode.

    Same leakage-safe methodology as prepare_lstm_data: returns are computed
    from the raw close series first, then split chronologically, then the
    scaler is fit ONLY on the training portion's returns.

    Returns: X_train, X_test, y_train, y_test, scaler, dates_test, base_prices_test
    `base_prices_test[i]` is the actual close price the day BEFORE
    dates_test[i] -- i.e. the price a predicted return should be applied to
    (predicted_price = base_price * (1 + predicted_return)) to reconstruct
    a price prediction comparable to prepare_lstm_data's output.
    """
    lookback = lookback or config.LOOKBACK_WINDOW
    split_ratio = split_ratio or config.TRAIN_TEST_SPLIT

    if not df.index.is_monotonic_increasing:
        df = df.sort_index()
    if df.index.duplicated().any():
        df = df[~df.index.duplicated(keep="last")]

    close = df["Close"].values
    if len(close) < 2:
        raise InsufficientDataError("Need at least 2 rows of Close prices to compute returns.")
    returns = (close[1:] - close[:-1]) / close[:-1]
    returns = returns.reshape(-1, 1)
    # returns[i] is the % move FROM day i TO day i+1, i.e. it "belongs" to
    # date[i+1] (the day it was realized on) -- align dates/base-prices
    # accordingly so nothing here accidentally looks one day into the future.
    return_dates = df.index[1:]
    base_prices = close[:-1]  # base_prices[i] is the price the return at return_dates[i] was computed FROM

    split_idx = int(len(returns) * split_ratio)
    train_raw = returns[:split_idx]
    test_raw = returns[split_idx:]
    test_dates = return_dates[split_idx:]
    test_base_prices = base_prices[split_idx:]

    X_train, y_train, X_test, y_test, scaler = build_lstm_sequences_leakage_safe(
        train_raw, test_raw, lookback
    )
    seq_dates_test = list(test_dates)
    seq_base_prices_test = list(test_base_prices)

    return X_train, X_test, y_train, y_test, scaler, seq_dates_test, seq_base_prices_test



def perf_decorated(name):
    """Record the wall time of the decorated function under `name` (see perf.py)."""
    import functools
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*a, **k):
            with perf.timed(name):
                return fn(*a, **k)
        return inner
    return wrap


@perf_decorated("pipeline.feature_engineering_lstm")
def prepare_lstm_training_data(df: pd.DataFrame, target_mode: str = None,
                                lookback: int = None, split_ratio: float = None):
    """
    Unified entry point dispatching to prepare_lstm_data ("price" mode) or
    prepare_lstm_return_data ("return" mode), always returning the same
    7-tuple shape so callers (pipeline.py, validation.py) don't need mode-
    specific branches: X_train, X_test, y_train, y_test, scaler, dates_test,
    base_prices_test (the last element is None in "price" mode, since no
    price reconstruction step is needed there).

    Defaults to config.LSTM_PREDICTION_TARGET -- see that setting's
    docstring in config.py for the empirical comparison behind defaulting
    to "return".
    """
    target_mode = (target_mode or config.LSTM_PREDICTION_TARGET).strip().lower()
    if target_mode == "return":
        return prepare_lstm_return_data(df, lookback=lookback, split_ratio=split_ratio)
    if target_mode == "price":
        X_train, X_test, y_train, y_test, scaler, dates_test = prepare_lstm_data(
            df, lookback=lookback, split_ratio=split_ratio
        )
        return X_train, X_test, y_train, y_test, scaler, dates_test, None
    raise ValueError(f"Unknown LSTM target_mode '{target_mode}' -- expected 'return' or 'price'.")


def recent_trend_summary(df: pd.DataFrame, ticker: str = None, days: int = 15) -> str:
    """
    Produces a compact plain-text summary of recent price action, used as the
    prompt context sent to each LLM (they don't get raw numerical arrays --
    just a readable digest, since that's what a language model reasons over
    best).

    `ticker` should always be the actual runtime-selected ticker (e.g. what
    was passed to --ticker / the webapp form), NOT read implicitly from
    config.TICKER. This used to default silently to config.TICKER, which
    meant `python main.py --ticker TSLA` could send the LLM panel a prompt
    saying "Ticker: AAPL" whenever config.TICKER (the .env default) still
    said AAPL -- the model never actually saw which stock it was analyzing.
    The `ticker` parameter is only optional here for the rare case of
    calling this function directly/interactively without a pipeline run;
    every real call site in this project (pipeline.py) always passes it
    explicitly.
    """
    ticker_label = ticker if ticker else config.TICKER
    recent = df.tail(days)
    start_price = float(recent["Close"].iloc[0])
    end_price = float(recent["Close"].iloc[-1])
    pct_change = (end_price - start_price) / start_price * 100
    high = float(recent["High"].max())
    low = float(recent["Low"].min())
    avg_vol = float(recent["Volume"].mean())

    summary = (
        f"Ticker: {ticker_label}\n"
        f"Last {days} trading days: from ${start_price:.2f} to ${end_price:.2f} "
        f"({pct_change:+.2f}%)\n"
        f"Period high: ${high:.2f}, period low: ${low:.2f}\n"
        f"Average daily volume: {avg_vol:,.0f}\n"
        f"Most recent 5 closes: {[round(x, 2) for x in recent['Close'].tail(5).tolist()]}"
    )
    return summary


if __name__ == "__main__":
    data = fetch_stock_data()
    print(data.tail())
    print("\n--- Trend summary for LLM prompts ---")
    print(recent_trend_summary(data))
