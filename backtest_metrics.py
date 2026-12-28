"""
backtest_metrics.py
-------------------
Shared pure-NumPy equity, drawdown, risk-adjusted ratio, and closed-trade
metric helpers reused by both legacy `backtest.py` and
`models/backtesting.py` (`RealisticBacktestEngine`).

Differences in annualization basis (calendar days vs trading bars) and Sharpe
volatility estimator (ddof=0 vs ddof=1) remain explicit caller parameters so
both engines preserve their exact established contracts.
"""

from typing import Optional, Sequence, Tuple

import numpy as np


def compute_drawdowns(values: np.ndarray) -> Tuple[np.ndarray, float]:
    """Returns (drawdown_fractions, max_drawdown_pct) guarded against zero peaks."""
    arr = np.asarray(values, dtype=float)
    running_peak = np.maximum.accumulate(arr)
    drawdowns = (arr - running_peak) / np.maximum(running_peak, 1e-12)
    max_drawdown_pct = float(np.min(drawdowns) * 100.0)
    return drawdowns, max_drawdown_pct


def compute_sharpe_ratio(
    daily_returns: np.ndarray,
    daily_rf: float,
    trading_days_per_year: int = 252,
    ddof: int = 0,
    min_std: float = 0.0,
) -> Optional[float]:
    """Annualized Sharpe ratio, or None when fewer than 2 returns or vol <= min_std."""
    rets = np.asarray(daily_returns, dtype=float)
    if len(rets) < 2:
        return None
    std = float(np.std(rets, ddof=ddof))
    if std <= min_std:
        return None
    return float((np.mean(rets) - daily_rf) / std * np.sqrt(trading_days_per_year))


def compute_sortino_ratio(
    daily_returns: np.ndarray,
    daily_rf: float,
    trading_days_per_year: int = 252,
    min_std: float = 0.0,
) -> Optional[float]:
    """Annualized Sortino ratio using RMS shortfall below daily_rf across all days."""
    rets = np.asarray(daily_returns, dtype=float)
    if len(rets) < 2:
        return None
    excess = rets - daily_rf
    downside_shortfalls = np.minimum(excess, 0.0)
    downside_std = float(np.sqrt(np.mean(downside_shortfalls ** 2)))
    if downside_std <= min_std:
        return None
    return float((np.mean(excess) / downside_std) * np.sqrt(trading_days_per_year))


def compute_calmar_ratio(
    annualized_return_pct: Optional[float],
    max_drawdown_pct: float,
) -> Optional[float]:
    """Annualized return / |max drawdown %|, or None when drawdown is negligible."""
    if annualized_return_pct is not None and max_drawdown_pct < -1e-9:
        return float(annualized_return_pct / abs(max_drawdown_pct))
    return None


def compute_trade_stats(pnls: Sequence[Optional[float]]) -> Tuple[Optional[float], Optional[float]]:
    """Returns (win_rate_pct, profit_factor); profit_factor is None with zero losses."""
    if not pnls:
        return None, None
    wins = sum(1 for p in pnls if (p or 0.0) > 0.0)
    win_rate_pct = float(wins / len(pnls) * 100.0)
    gross_profit = float(sum(p for p in pnls if (p or 0.0) > 0.0))
    gross_loss = float(sum(-(p or 0.0) for p in pnls if (p or 0.0) < 0.0))
    profit_factor = float(gross_profit / gross_loss) if gross_loss > 0.0 else None
    return win_rate_pct, profit_factor
