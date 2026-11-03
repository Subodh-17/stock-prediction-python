"""
models/backtesting.py
---------------------
Realistic, leakage-safe historical backtesting engine and walk-forward execution
simulation for regularized regression, directional classification, and ensemble
strategies under explicit transaction costs and execution friction (Phase P1.5).

Mathematical & Architectural Design:
  1. Causal Execution Timeline:
     - At bar t (date D_t Close), all price/feature data up through Close(D_t) is known.
     - Strategy evaluates information X[t] and generates signal s[t] in {-1, 0, 1}.
     - Trade execution occurs at bar t+1 (date D_{t+1}):
         * 'next_open' (default): Fills at Open(D_{t+1}) with adverse slippage and spread.
         * 'next_close': Market-on-close order filling at Close(D_{t+1}) with adverse slippage.
     - Portfolio equity is marked to market at Close(D_{t+1}).
     - Zero look-ahead: signals never access future prices, and trades never fill at the
       already-observed close that generated the signal.
  2. Transaction Cost & Execution Friction Model:
     - Configurable commissions, exchange fees, half-spreads, adverse slippage, and fixed fees.
     - Adverse pricing: Buys execute at P * (1 + slippage + spread); Sells at P * (1 - slippage - spread).
     - Standardized cost tiers: Zero (0 bps), Low (5 bps/side), Standard (10 bps/side), Stress (25 bps/side).
  3. Portfolio & Position Accounting:
     - Explicit cash, share, and position-side tracking.
     - Conservation of capital: cash + shares * mark_price == portfolio_equity.
     - Anti-churning: Rebalancing occurs ONLY when target exposure changes (no repeated transactions
       or spurious fees while holding a maintained position).
     - Configurable long-only (default) or long-short modes.
  4. Out-of-Sample Walk-Forward Execution:
     - Expanding-window walk-forward evaluation across multiple folds.
     - Causal purge gap >= 1 between training fit and test execution windows.
     - Strict fold boundary liquidation and accounting (no inter-fold position leakage).
"""

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
from sklearn.metrics import accuracy_score

from data_loader import (
    compute_directional_targets,
    STATIONARY_LR_FEATURE_COLUMNS,
    TARGET_CLOSE_TO_CLOSE,
    TARGET_OPEN_TO_OPEN,
    TARGET_OPEN_TO_CLOSE,
    TARGET_NEXT_CLOSE_TO_CLOSE,
    VALID_TARGET_TYPES,
)
from models.regularized_regression import (
    RidgeLogReturnPredictor,
    ElasticNetLogReturnPredictor,
    HistoricalMeanReturnBaseline,
)
from models.directional_classification import (
    LogisticRegressionDirectionalPredictor,
    make_walk_forward_classification_slices,
)
from models.ensemble_and_calibration import (
    CalibratedDirectionalClassifier,
    SignalBlendEnsemble,
    GatedConvictionEnsemble,
)


# ==============================================================================
# 1. Enums, Constants, and Cost Configuration
# ==============================================================================

class PositionSide(int, Enum):
    """Discrete position side states."""
    SHORT = -1
    FLAT = 0
    LONG = 1


class ExecutionMode(str, Enum):
    """Next-bar execution timing convention."""
    NEXT_OPEN = "next_open"    # Fill at Open(t+1); realistic next-day execution
    NEXT_CLOSE = "next_close"  # Fill at Close(t+1); market-on-close execution


VALID_EXECUTION_MODES = (ExecutionMode.NEXT_OPEN.value, ExecutionMode.NEXT_CLOSE.value)


def validate_target_execution_compatibility(target_type: str, execution_mode: str) -> None:
    """
    Validates mathematical and chronological compatibility between prediction target
    horizon and execution fill mode (Phase P1.5.1).

    Compatibility Rules:
      - 'next_open' (fill at Open_{t+1}):
          * Compatible with 'open_to_open' (24-hour cycle: Open_{t+1} -> Open_{t+2}).
          * Compatible with 'open_to_close' (intraday cycle: Open_{t+1} -> Close_{t+1}).
          * Compatible with 'close_to_close' (legacy default: Close_t -> Close_{t+1}).
          * Incompatible with 'next_close_to_close' (raises ValueError).
      - 'next_close' (fill at Close_{t+1}):
          * Compatible with 'next_close_to_close' (24-hour cycle: Close_{t+1} -> Close_{t+2}).
          * Compatible with 'close_to_close' (legacy default: Close_t -> Close_{t+1}).
          * Incompatible with 'open_to_open' and 'open_to_close' (raises ValueError).
    """
    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(
            f"Invalid target_type: {target_type!r}. Must be one of {VALID_TARGET_TYPES}."
        )
    if execution_mode not in VALID_EXECUTION_MODES:
        raise ValueError(
            f"Invalid execution_mode: {execution_mode!r}. Must be one of {VALID_EXECUTION_MODES}."
        )

    if execution_mode == ExecutionMode.NEXT_OPEN.value and target_type == TARGET_NEXT_CLOSE_TO_CLOSE:
        raise ValueError(
            "Incompatible target and execution mode: target_type='next_close_to_close' cannot be "
            "executed with execution_mode='next_open'. Use 'next_close' execution mode."
        )
    if execution_mode == ExecutionMode.NEXT_CLOSE.value and target_type in (TARGET_OPEN_TO_OPEN, TARGET_OPEN_TO_CLOSE):
        raise ValueError(
            f"Incompatible target and execution mode: target_type='{target_type}' cannot be "
            f"executed with execution_mode='next_close'. Use 'next_open' execution mode."
        )


class TargetProvenanceError(ValueError):
    """Raised when model target provenance metadata is missing or incompatible with backtest execution."""
    pass


def validate_model_target_compatibility(
    model: Any,
    expected_target: str,
    allow_legacy: bool = False,
) -> str:
    """
    Validates that a fitted model's target provenance matches the expected execution contract (Phase P1.5.2).

    Rules:
      1. If the model has fitted target metadata (`target_type_`):
         - If `model.target_type_ != expected_target`:
           raises TargetProvenanceError with details of the exact mismatch.
         - Returns model.target_type_.
      2. If the model lacks fitted target metadata (`target_type_ is None` or attribute missing):
         - If `allow_legacy=True`:
           accepts execution under legacy mode, returning "legacy".
         - If `allow_legacy=False`:
           raises TargetProvenanceError indicating missing provenance metadata.
    """
    if expected_target not in VALID_TARGET_TYPES:
        raise ValueError(f"Invalid expected_target: {expected_target!r}. Must be one of {VALID_TARGET_TYPES}.")

    model_target = getattr(model, "target_type_", None)
    if model_target is not None:
        if model_target != expected_target:
            raise TargetProvenanceError(
                f"Target provenance mismatch: model {type(model).__name__} was fitted for target "
                f"'{model_target}', but backtest expected '{expected_target}'. Cross-target execution "
                f"is strictly prohibited without explicit retraining."
            )
        return str(model_target)

    # Missing target metadata
    if not allow_legacy:
        raise TargetProvenanceError(
            f"Missing target provenance: model {type(model).__name__} does not record a fitted target "
            f"type (`target_type_` is None). Models must be fitted with an explicit target contract, or "
            f"backtest must explicitly set `allow_legacy=True` to run unannotated legacy models."
        )
    return "legacy"


@dataclass
class RejectedOrder:
    """Record of an order rejected due to capital or execution constraints (Phase P1.5.2)."""
    order_id: int
    bar_idx: int
    timestamp: str
    side: int                            # +1 for BUY, -1 for SELL/SHORT
    requested_shares: float
    requested_price: float
    rejection_reason: str               # "insufficient_cash", "fixed_fee_constraint", "invalid_quantity"
    available_cash: float
    portfolio_equity: float
    required_capital: float
    required_fees: float

    def to_dict(self) -> Dict[str, Any]:
        return vars(self).copy()


@dataclass
class CostModel:
    """
    Configurable transaction cost, exchange fee, spread, and slippage model.

    All rate parameters are expressed in basis points (bps) per side:
      1 bps = 0.0001 = 0.01%
    """
    commission_bps: float = 0.0     # Brokerage & regulatory commission per side (bps)
    spread_bps: float = 0.0         # Half-spread execution friction (bps)
    slippage_bps: float = 0.0       # Adverse market impact / execution slippage (bps)
    fixed_fee: float = 0.0          # Fixed dollar fee per executed transaction ($)

    def __post_init__(self):
        if self.commission_bps < 0.0 or self.spread_bps < 0.0 or self.slippage_bps < 0.0:
            raise ValueError("Cost rates (bps) must be non-negative.")
        if self.fixed_fee < 0.0:
            raise ValueError("Fixed fee must be non-negative.")

    @property
    def total_bps_per_side(self) -> float:
        """Total proportional cost in basis points per side."""
        return self.commission_bps + self.spread_bps + self.slippage_bps

    @property
    def total_rate_per_side(self) -> float:
        """Total proportional cost as a decimal fraction per side."""
        return self.total_bps_per_side / 10000.0

    @property
    def adverse_price_rate(self) -> float:
        """Rate of adverse price adjustment (spread + slippage) as decimal fraction."""
        return (self.spread_bps + self.slippage_bps) / 10000.0

    @property
    def commission_rate(self) -> float:
        """Commission rate as decimal fraction."""
        return self.commission_bps / 10000.0

    def calculate_fill_price(self, raw_price: float, side: int) -> float:
        """
        Calculates execution fill price with adverse slippage and spread.
          - BUY (+1): pays higher price: raw * (1 + adverse_price_rate)
          - SELL / SHORT (-1): receives lower price: raw * (1 - adverse_price_rate)
        """
        if raw_price <= 0.0 or not np.isfinite(raw_price):
            raise ValueError(f"Raw execution price must be finite and positive, got {raw_price}.")

        if side > 0:  # BUY
            return float(raw_price * (1.0 + self.adverse_price_rate))
        elif side < 0:  # SELL / SHORT
            return float(raw_price * (1.0 - self.adverse_price_rate))
        return float(raw_price)

    def calculate_commission(self, notional: float) -> float:
        """Calculates commission fee and fixed fee on a traded notional."""
        return float(abs(notional) * self.commission_rate + self.fixed_fee)

    def calculate_slippage_cost(self, shares: float, raw_price: float, fill_price: float) -> float:
        """Calculates total dollar loss from adverse price impact (slippage + spread)."""
        return float(abs(shares) * abs(fill_price - raw_price))

    @classmethod
    def zero(cls) -> "CostModel":
        """Zero transaction friction baseline."""
        return cls(commission_bps=0.0, spread_bps=0.0, slippage_bps=0.0, fixed_fee=0.0)

    @classmethod
    def low(cls) -> "CostModel":
        """Low friction baseline: 5 bps per side (2 bps comm, 1.5 bps spread, 1.5 bps slip)."""
        return cls(commission_bps=2.0, spread_bps=1.5, slippage_bps=1.5, fixed_fee=0.0)

    @classmethod
    def standard(cls) -> "CostModel":
        """Standard institutional/retail baseline: 10 bps per side (4 bps comm, 3 bps spread, 3 bps slip)."""
        return cls(commission_bps=4.0, spread_bps=3.0, slippage_bps=3.0, fixed_fee=0.0)

    @classmethod
    def stress(cls) -> "CostModel":
        """High-friction stress scenario: 25 bps per side (10 bps comm, 7.5 bps spread, 7.5 bps slip)."""
        return cls(commission_bps=10.0, spread_bps=7.5, slippage_bps=7.5, fixed_fee=0.0)


# ==============================================================================
# 2. Trade and Performance Data Structures
# ==============================================================================

@dataclass
class SimulatedTrade:
    """Record of an executed round-trip or open trade."""
    trade_id: int
    entry_bar: int
    entry_date: str
    exit_bar: Optional[int] = None
    exit_date: Optional[str] = None
    side: int = 1                         # +1 for Long, -1 for Short
    shares: float = 0.0
    entry_raw_price: float = 0.0
    entry_fill_price: float = 0.0
    exit_raw_price: Optional[float] = None
    exit_fill_price: Optional[float] = None
    entry_commission: float = 0.0
    exit_commission: float = 0.0
    slippage_cost: float = 0.0           # Combined entry and exit slippage
    total_cost: float = 0.0              # Total commission + slippage + fixed fees
    cost_basis: Optional[float] = None   # Total cash invested at entry
    gross_pnl: Optional[float] = None
    net_pnl: Optional[float] = None
    return_pct: Optional[float] = None
    holding_bars: Optional[int] = None
    is_open: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return vars(self).copy()


@dataclass
class BacktestPerformanceMetrics:
    """Comprehensive portfolio and risk-adjusted performance statistics."""
    initial_capital: float
    final_equity: float
    gross_return_pct: float
    net_return_pct: float
    annualized_return_pct: Optional[float]
    annualized_volatility_pct: Optional[float]
    sharpe_ratio: Optional[float]
    sortino_ratio: Optional[float]
    calmar_ratio: Optional[float]
    max_drawdown_pct: float
    max_drawdown_duration_bars: int
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: Optional[float]
    profit_factor: Optional[float]
    avg_trade_return_pct: Optional[float]
    avg_holding_period_bars: Optional[float]
    turnover_ratio: float
    total_transaction_costs: float
    total_slippage_costs: float
    market_exposure_pct: float
    cash_drag_pct: float
    one_sided_turnover: float = 0.0
    two_sided_turnover: float = 0.0
    round_trips: int = 0
    total_orders: int = 0
    total_rejected_orders: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return vars(self).copy()


@dataclass
class RealisticBacktestResult:
    """Complete result object from a single strategy backtest."""
    strategy_name: str
    metrics: BacktestPerformanceMetrics
    equity_curve: pd.DataFrame
    trades: List[SimulatedTrade]
    cost_model: CostModel
    execution_mode: str
    start_date: str
    end_date: str
    total_bars: int
    assumptions: str = ""
    target_type: str = TARGET_OPEN_TO_OPEN
    rejected_orders: List[RejectedOrder] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_name": self.strategy_name,
            "metrics": self.metrics.to_dict(),
            "cost_model": vars(self.cost_model),
            "execution_mode": self.execution_mode,
            "target_type": self.target_type,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "total_bars": self.total_bars,
            "num_trades": len(self.trades),
            "num_rejected_orders": len(self.rejected_orders),
            "rejected_orders": [o.to_dict() for o in self.rejected_orders],
            "assumptions": self.assumptions,
        }

    def summary_text(self) -> str:
        m = self.metrics
        c = self.cost_model
        lines = [
            f"=== Strategy Backtest: {self.strategy_name} ===",
            f"  Window:               {self.start_date} -> {self.end_date} ({self.total_bars} bars)",
            f"  Execution Mode:       {self.execution_mode}",
            f"  Target Type:          {self.target_type}",
            f"  Cost Profile:         {c.total_bps_per_side:.1f} bps/side (comm: {c.commission_bps:.1f}, slip: {c.slippage_bps:.1f}, sprd: {c.spread_bps:.1f})",
            f"  Initial Capital:      ${m.initial_capital:,.2f}",
            f"  Final Equity:         ${m.final_equity:,.2f}",
            f"  Gross Return:         {m.gross_return_pct:+.2f}%",
            f"  Net Return:           {m.net_return_pct:+.2f}%",
            f"  Annualized Return:    {f'{m.annualized_return_pct:+.2f}%' if m.annualized_return_pct is not None else 'N/A'}",
            f"  Annualized Vol:       {f'{m.annualized_volatility_pct:.2f}%' if m.annualized_volatility_pct is not None else 'N/A'}",
            f"  Sharpe Ratio:         {f'{m.sharpe_ratio:.2f}' if m.sharpe_ratio is not None else 'N/A'}",
            f"  Sortino Ratio:        {f'{m.sortino_ratio:.2f}' if m.sortino_ratio is not None else 'N/A'}",
            f"  Max Drawdown:         {m.max_drawdown_pct:.2f}% (max duration: {m.max_drawdown_duration_bars} bars)",
            f"  Calmar Ratio:         {f'{m.calmar_ratio:.2f}' if m.calmar_ratio is not None else 'N/A'}",
            f"  Total Trades:         {m.total_trades}",
            f"  Rejected Orders:      {len(self.rejected_orders)}",
            f"  Win Rate:             {f'{m.win_rate_pct:.1f}%' if m.win_rate_pct is not None else 'N/A'}",
            f"  Profit Factor:        {f'{m.profit_factor:.2f}' if m.profit_factor is not None else 'N/A'}",
            f"  Avg Trade Return:     {f'{m.avg_trade_return_pct:+.2f}%' if m.avg_trade_return_pct is not None else 'N/A'}",
            f"  Avg Holding Period:   {f'{m.avg_holding_period_bars:.1f} bars' if m.avg_holding_period_bars is not None else 'N/A'}",
            f"  Turnover:             {m.turnover_ratio:.2f}x (one-sided: {m.one_sided_turnover:.2f}x, two-sided: {m.two_sided_turnover:.2f}x)",
            f"  Orders & Round-Trips: {m.total_orders} orders ({m.round_trips} round trips, {m.total_trades} total trades)",
            f"  Transaction Costs:    ${m.total_transaction_costs:,.2f}",
            f"  Slippage Costs:       ${m.total_slippage_costs:,.2f}",
            f"  Market Exposure:      {m.market_exposure_pct:.1f}% of days",
            f"  Cash Drag:            {m.cash_drag_pct:.1f}% average cash",
        ]
        return "\n".join(lines)


# ==============================================================================
# 3. Performance Metrics Calculation Engine
# ==============================================================================

def compute_backtest_performance_metrics(
    equity_curve: pd.DataFrame,
    trades: List[SimulatedTrade],
    initial_capital: float,
    cost_model: CostModel,
    risk_free_rate_annual: float = 0.02,
    trading_days_per_year: int = 252,
    rejected_orders: Optional[List[Any]] = None,
) -> BacktestPerformanceMetrics:
    """
    Computes rigorous, mathematically consistent trading performance metrics.

    Guarantees:
      - Does not silently convert NaN or division-by-zero to 0.0.
      - Returns None for undefined ratios (e.g. zero volatility, no losing trades).
      - Handles all-cash and zero-trade periods cleanly.
    """
    if len(equity_curve) == 0:
        raise ValueError("Equity curve cannot be empty.")

    final_equity = float(equity_curve["portfolio_value"].iloc[-1])
    final_gross = float(equity_curve["gross_portfolio_value"].iloc[-1])
    n_bars = len(equity_curve)

    net_return_pct = float((final_equity / initial_capital - 1.0) * 100.0)
    gross_return_pct = float((final_gross / initial_capital - 1.0) * 100.0)

    # Annualized return
    annualized_return_pct: Optional[float] = None
    if n_bars > 0 and final_equity > 0:
        annualized_return_pct = float(((final_equity / initial_capital) ** (trading_days_per_year / n_bars) - 1.0) * 100.0)
    elif final_equity <= 0:
        annualized_return_pct = -100.0

    # Daily returns
    values = equity_curve["portfolio_value"].to_numpy(dtype=float)
    if n_bars >= 2:
        prev_vals = np.maximum(values[:-1], 1e-12)
        daily_returns = np.diff(values) / prev_vals
    else:
        daily_returns = np.array([0.0])

    daily_rf = float(risk_free_rate_annual / trading_days_per_year)
    excess_returns = daily_returns - daily_rf

    # Volatility
    sample_std = float(np.std(daily_returns, ddof=1)) if len(daily_returns) >= 2 else 0.0
    annualized_volatility_pct: Optional[float] = None
    if sample_std > 0.0:
        annualized_volatility_pct = float(sample_std * np.sqrt(trading_days_per_year) * 100.0)
    elif len(daily_returns) >= 2 and sample_std == 0.0:
        annualized_volatility_pct = 0.0

    # Sharpe ratio
    sharpe_ratio: Optional[float] = None
    if sample_std > 1e-9:
        sharpe_ratio = float((np.mean(excess_returns) / sample_std) * np.sqrt(trading_days_per_year))

    # Sortino ratio (downside volatility relative to risk-free rate)
    sortino_ratio: Optional[float] = None
    if sample_std > 1e-9:
        downside_returns = excess_returns[excess_returns < 0.0]
        if len(downside_returns) > 0:
            downside_std = float(np.sqrt(np.mean(downside_returns ** 2)))
            if downside_std > 1e-9:
                sortino_ratio = float((np.mean(excess_returns) / downside_std) * np.sqrt(trading_days_per_year))

    # Drawdown and duration
    running_peaks = np.maximum.accumulate(values)
    drawdowns = (values - running_peaks) / np.maximum(running_peaks, 1e-12)
    max_drawdown_pct = float(np.min(drawdowns) * 100.0)

    # Longest drawdown duration
    max_duration = 0
    current_duration = 0
    for dd in drawdowns:
        if dd < -1e-9:
            current_duration += 1
            if current_duration > max_duration:
                max_duration = current_duration
        else:
            current_duration = 0

    # Calmar ratio
    calmar_ratio: Optional[float] = None
    if annualized_return_pct is not None and max_drawdown_pct < -1e-9:
        calmar_ratio = float(annualized_return_pct / abs(max_drawdown_pct))

    # Trade statistics
    closed_trades = [t for t in trades if not t.is_open and t.net_pnl is not None]
    total_trades = len(closed_trades)
    winning_trades = sum(1 for t in closed_trades if (t.net_pnl or 0.0) > 0.0)
    losing_trades = sum(1 for t in closed_trades if (t.net_pnl or 0.0) < 0.0)

    win_rate_pct: Optional[float] = None
    profit_factor: Optional[float] = None
    avg_trade_return_pct: Optional[float] = None
    avg_holding_period_bars: Optional[float] = None

    if total_trades > 0:
        win_rate_pct = float(winning_trades / total_trades * 100.0)
        gross_profit = float(sum(t.net_pnl for t in closed_trades if (t.net_pnl or 0.0) > 0.0))
        gross_loss = float(sum(abs(t.net_pnl) for t in closed_trades if (t.net_pnl or 0.0) < 0.0))
        if gross_loss > 0.0:
            profit_factor = float(gross_profit / gross_loss)

        returns = [t.return_pct for t in closed_trades if t.return_pct is not None]
        if returns:
            avg_trade_return_pct = float(np.mean(returns))

        durations = [t.holding_bars for t in closed_trades if t.holding_bars is not None]
        if durations:
            avg_holding_period_bars = float(np.mean(durations))

    # Turnover & cost totals
    total_costs = float(sum(t.total_cost for t in trades))
    total_slippage = float(sum(t.slippage_cost for t in trades))
    entry_notional = float(sum(t.shares * t.entry_fill_price for t in trades))
    exit_notional = float(sum(t.shares * (t.exit_fill_price if t.exit_fill_price is not None else 0.0) for t in trades))
    one_sided_turnover = float(entry_notional / initial_capital) if initial_capital > 0 else 0.0
    two_sided_turnover = float((entry_notional + exit_notional) / initial_capital) if initial_capital > 0 else 0.0
    turnover_ratio = one_sided_turnover
    round_trips = sum(1 for t in trades if not t.is_open)
    total_orders = len(trades) + round_trips

    # Exposure & cash drag (supports both overnight position holding and intraday session exposure)
    if "intraday_active" in equity_curve.columns:
        active_bars = int(np.sum((np.abs(equity_curve["shares"]) > 1e-6) | (equity_curve["intraday_active"] == True)))
    else:
        active_bars = int(np.sum(np.abs(equity_curve["shares"]) > 1e-6))
    market_exposure_pct = float(active_bars / n_bars * 100.0) if n_bars > 0 else 0.0
    cash_fractions = equity_curve["cash"] / np.maximum(equity_curve["portfolio_value"], 1e-12)
    cash_drag_pct = float(np.mean(cash_fractions) * 100.0) if n_bars > 0 else 100.0

    total_rej = len(rejected_orders) if rejected_orders is not None else 0

    return BacktestPerformanceMetrics(
        initial_capital=initial_capital,
        final_equity=final_equity,
        gross_return_pct=gross_return_pct,
        net_return_pct=net_return_pct,
        annualized_return_pct=annualized_return_pct,
        annualized_volatility_pct=annualized_volatility_pct,
        sharpe_ratio=sharpe_ratio,
        sortino_ratio=sortino_ratio,
        calmar_ratio=calmar_ratio,
        max_drawdown_pct=max_drawdown_pct,
        max_drawdown_duration_bars=max_duration,
        total_trades=total_trades,
        winning_trades=winning_trades,
        losing_trades=losing_trades,
        win_rate_pct=win_rate_pct,
        profit_factor=profit_factor,
        avg_trade_return_pct=avg_trade_return_pct,
        avg_holding_period_bars=avg_holding_period_bars,
        turnover_ratio=turnover_ratio,
        total_transaction_costs=total_costs,
        total_slippage_costs=total_slippage,
        market_exposure_pct=market_exposure_pct,
        cash_drag_pct=cash_drag_pct,
        one_sided_turnover=one_sided_turnover,
        two_sided_turnover=two_sided_turnover,
        round_trips=round_trips,
        total_orders=total_orders,
        total_rejected_orders=total_rej,
    )


# ==============================================================================
# 4. Realistic Backtesting Engine
# ==============================================================================

class RealisticBacktestEngine:
    """
    Standard institutional backtesting engine enforcing next-bar causal execution,
    anti-churning state maintenance, and granular transaction cost deductions.
    """

    def __init__(
        self,
        initial_capital: float = 100000.0,
        cost_model: Optional[CostModel] = None,
        execution_mode: str = "next_open",
        target_type: Optional[str] = None,
        position_size_pct: float = 1.0,
        allow_short: bool = False,
        risk_free_rate_annual: float = 0.02,
        trading_days_per_year: int = 252,
        close_position_at_end: bool = True,
    ):
        if initial_capital <= 0.0:
            raise ValueError("initial_capital must be positive.")
        if execution_mode not in ("next_open", "next_close"):
            raise ValueError(f"execution_mode must be 'next_open' or 'next_close', got {execution_mode!r}.")
        if position_size_pct <= 0.0 or position_size_pct > 1.0:
            raise ValueError(f"position_size_pct must be in (0.0, 1.0], got {position_size_pct}.")

        if target_type is None:
            target_type = TARGET_NEXT_CLOSE_TO_CLOSE if execution_mode == "next_close" else TARGET_OPEN_TO_OPEN
        else:
            validate_target_execution_compatibility(target_type, execution_mode)

        self.initial_capital = float(initial_capital)
        self.cost_model = cost_model or CostModel.standard()
        self.execution_mode = execution_mode
        self.target_type = target_type
        self.position_size_pct = float(position_size_pct)
        self.allow_short = bool(allow_short)
        self.risk_free_rate_annual = float(risk_free_rate_annual)
        self.trading_days_per_year = int(trading_days_per_year)
        self.close_position_at_end = bool(close_position_at_end)

    def run(
        self,
        signals: Sequence[int],
        open_prices: Sequence[float],
        close_prices: Sequence[float],
        dates: Optional[Sequence[Any]] = None,
        strategy_name: str = "Strategy",
    ) -> RealisticBacktestResult:
        """
        Executes a chronological backtest over an aligned sequence of signals and next-bar prices.

        Parameters:
          signals: 1D sequence of target signals in {-1, 0, 1} generated after Close(t).
          open_prices: 1D sequence of Open prices for execution at t+1.
          close_prices: 1D sequence of Close prices for valuation at t+1.
          dates: Optional sequence of execution dates (D_{t+1}).
          strategy_name: Identifier for documentation and reporting.

        Returns:
          RealisticBacktestResult containing performance metrics, equity curves, and trades.
        """
        n = len(signals)
        if n == 0 or len(open_prices) != n or len(close_prices) != n:
            raise ValueError("signals, open_prices, and close_prices must be non-empty and equal in length.")

        sigs = np.asarray(signals, dtype=int).ravel()
        opens = np.asarray(open_prices, dtype=float).ravel()
        closes = np.asarray(close_prices, dtype=float).ravel()

        if not np.all(np.isfinite(opens)) or not np.all(opens > 0):
            raise ValueError("open_prices contain non-finite or non-positive values.")
        if not np.all(np.isfinite(closes)) or not np.all(closes > 0):
            raise ValueError("close_prices contain non-finite or non-positive values.")

        date_strs = [str(d) for d in dates] if dates is not None else [f"Bar_{i}" for i in range(n)]

        cash = self.initial_capital
        gross_cash = self.initial_capital
        shares = 0.0
        gross_shares = 0.0
        curr_side = PositionSide.FLAT.value

        trades: List[SimulatedTrade] = []
        current_trade: Optional[SimulatedTrade] = None
        trade_counter = 0
        rejected_orders: List[RejectedOrder] = []
        order_counter = 0

        curve_records: List[Dict[str, Any]] = []

        if self.target_type == TARGET_OPEN_TO_CLOSE:
            # ==================================================================
            # Dedicated Intraday Execution Lifecycle (Option A - Phase P1.5.2)
            # Enter at Open[t], mark intraday, liquidate at Close[t] same day.
            # Zero overnight carry across all bars.
            # ==================================================================
            for t in range(n):
                raw_sig = int(sigs[t])
                if self.allow_short:
                    target_side = raw_sig if raw_sig in (-1, 0, 1) else 0
                else:
                    target_side = 1 if raw_sig == 1 else 0

                open_px = opens[t]
                close_px = closes[t]
                trade_executed = False

                if target_side != PositionSide.FLAT.value:
                    if cash <= 1.0:
                        order_counter += 1
                        rejected_orders.append(RejectedOrder(
                            order_id=order_counter,
                            bar_idx=t,
                            timestamp=date_strs[t],
                            side=target_side,
                            requested_shares=0.0,
                            requested_price=open_px,
                            rejection_reason="insufficient_cash",
                            available_cash=float(cash),
                            portfolio_equity=float(cash),
                            required_capital=1.0,
                            required_fees=0.0,
                        ))
                    else:
                        alloc_cash = cash * self.position_size_pct
                        fixed_f = self.cost_model.fixed_fee
                        if alloc_cash <= fixed_f:
                            order_counter += 1
                            rejected_orders.append(RejectedOrder(
                                order_id=order_counter,
                                bar_idx=t,
                                timestamp=date_strs[t],
                                side=target_side,
                                requested_shares=0.0,
                                requested_price=open_px,
                                rejection_reason="fixed_fee_constraint",
                                available_cash=float(alloc_cash),
                                portfolio_equity=float(cash),
                                required_capital=float(alloc_cash),
                                required_fees=float(fixed_f),
                            ))
                        else:
                            available = max(0.0, alloc_cash - fixed_f)
                            entry_fill = self.cost_model.calculate_fill_price(open_px, side=target_side)
                            c_rate = self.cost_model.commission_rate
                            n_shares = available / (entry_fill * (1.0 + c_rate))

                            if n_shares <= 1e-6 or not np.isfinite(n_shares):
                                order_counter += 1
                                rejected_orders.append(RejectedOrder(
                                    order_id=order_counter,
                                    bar_idx=t,
                                    timestamp=date_strs[t],
                                    side=target_side,
                                    requested_shares=float(n_shares) if np.isfinite(n_shares) else 0.0,
                                    requested_price=open_px,
                                    rejection_reason="invalid_quantity",
                                    available_cash=float(available),
                                    portfolio_equity=float(cash),
                                    required_capital=float(entry_fill),
                                    required_fees=float(fixed_f),
                                ))
                            else:
                                # 1. Execute entry at Open[t]
                                trade_executed = True
                                entry_notional = n_shares * entry_fill
                                entry_comm = self.cost_model.calculate_commission(entry_notional)
                                entry_slip = self.cost_model.calculate_slippage_cost(n_shares, open_px, entry_fill)

                                # 2. Execute same-day close liquidation at Close[t]
                                exit_fill = self.cost_model.calculate_fill_price(close_px, side=-target_side)
                                gross_exit_proceeds = n_shares * exit_fill
                                exit_comm = self.cost_model.calculate_commission(gross_exit_proceeds)
                                exit_slip = self.cost_model.calculate_slippage_cost(n_shares, close_px, exit_fill)

                                if target_side == 1:  # Long
                                    net_pnl = (gross_exit_proceeds - exit_comm) - (entry_notional + entry_comm)
                                    gross_pnl = (close_px - open_px) * n_shares
                                    cash += net_pnl
                                    gross_cash += gross_pnl
                                else:  # Short
                                    net_pnl = (entry_notional - entry_comm) - (gross_exit_proceeds + exit_comm)
                                    gross_pnl = (open_px - close_px) * n_shares
                                    cash += net_pnl
                                    gross_cash += gross_pnl

                                trade_counter += 1
                                sim_trade = SimulatedTrade(
                                    trade_id=trade_counter,
                                    entry_bar=t,
                                    entry_date=date_strs[t],
                                    exit_bar=t,
                                    exit_date=date_strs[t],
                                    side=target_side,
                                    shares=abs(n_shares),
                                    entry_raw_price=open_px,
                                    entry_fill_price=entry_fill,
                                    exit_raw_price=close_px,
                                    exit_fill_price=exit_fill,
                                    entry_commission=entry_comm,
                                    exit_commission=exit_comm,
                                    slippage_cost=entry_slip + exit_slip,
                                    total_cost=entry_comm + exit_comm + entry_slip + exit_slip,
                                    cost_basis=entry_notional,
                                    gross_pnl=gross_pnl,
                                    net_pnl=net_pnl,
                                    return_pct=float((net_pnl / entry_notional) * 100.0) if entry_notional > 0 else 0.0,
                                    holding_bars=1,
                                    is_open=False,
                                )
                                trades.append(sim_trade)

                curve_records.append({
                    "bar_idx": t,
                    "date": date_strs[t],
                    "cash": float(cash),
                    "shares": 0.0,
                    "mark_price": float(close_px),
                    "portfolio_value": float(cash),
                    "gross_portfolio_value": float(gross_cash),
                    "position_side": 0,
                    "intraday_active": bool(trade_executed),
                })
        else:
            # ==================================================================
            # Multi-Day / Position Holding Lifecycle (open_to_open, etc.)
            # Positions held across bars unless target side changes.
            # ==================================================================
            for t in range(n):
                raw_sig = int(sigs[t])
                # Enforce long-only restriction unless allow_short is True
                if self.allow_short:
                    target_side = raw_sig if raw_sig in (-1, 0, 1) else 0
                else:
                    target_side = 1 if raw_sig == 1 else 0

                # Determine execution reference price
                exec_price = opens[t] if self.execution_mode == "next_open" else closes[t]
                mark_price = closes[t]

                # Rebalance check: execute ONLY if target position differs from current state
                if target_side != curr_side:
                    # 1. Close existing position if any
                    if curr_side != PositionSide.FLAT.value:
                        exit_fill = self.cost_model.calculate_fill_price(exec_price, side=-curr_side)
                        gross_exit_proceeds = abs(shares) * exit_fill
                        exit_comm = self.cost_model.calculate_commission(gross_exit_proceeds)
                        exit_slip = self.cost_model.calculate_slippage_cost(shares, exec_price, exit_fill)

                        if curr_side == 1:  # Long exit
                            net_exit_proceeds = gross_exit_proceeds - exit_comm
                            cash += net_exit_proceeds
                            gross_cash += abs(shares) * exec_price
                        else:  # Short exit (buy to cover)
                            cash_to_cover = gross_exit_proceeds + exit_comm
                            cash -= cash_to_cover
                            gross_cash -= abs(shares) * exec_price

                        if current_trade is not None:
                            current_trade.exit_bar = t
                            current_trade.exit_date = date_strs[t]
                            current_trade.exit_raw_price = exec_price
                            current_trade.exit_fill_price = exit_fill
                            current_trade.exit_commission = exit_comm
                            current_trade.slippage_cost += exit_slip
                            current_trade.total_cost += exit_comm + exit_slip
                            current_trade.holding_bars = t - current_trade.entry_bar
                            current_trade.is_open = False

                            # Compute trade PnL
                            if current_trade.side == 1:
                                current_trade.gross_pnl = (exec_price - current_trade.entry_raw_price) * current_trade.shares
                                current_trade.net_pnl = (gross_exit_proceeds - exit_comm) - (current_trade.cost_basis or 0.0)
                            else:  # Short
                                current_trade.gross_pnl = (current_trade.entry_raw_price - exec_price) * current_trade.shares
                                entry_net = (current_trade.cost_basis or 0.0) - current_trade.entry_commission
                                exit_total = gross_exit_proceeds + exit_comm
                                current_trade.net_pnl = entry_net - exit_total

                            if current_trade.cost_basis and current_trade.cost_basis > 0:
                                current_trade.return_pct = float((current_trade.net_pnl / current_trade.cost_basis) * 100.0)

                            trades.append(current_trade)
                            current_trade = None

                        shares = 0.0
                        gross_shares = 0.0
                        curr_side = PositionSide.FLAT.value

                    # 2. Enter new target position if non-flat
                    if target_side != PositionSide.FLAT.value:
                        if cash <= 1.0:
                            order_counter += 1
                            rejected_orders.append(RejectedOrder(
                                order_id=order_counter,
                                bar_idx=t,
                                timestamp=date_strs[t],
                                side=target_side,
                                requested_shares=0.0,
                                requested_price=exec_price,
                                rejection_reason="insufficient_cash",
                                available_cash=float(cash),
                                portfolio_equity=float(cash),
                                required_capital=1.0,
                                required_fees=0.0,
                            ))
                        else:
                            alloc_cash = cash * self.position_size_pct
                            fixed_f = self.cost_model.fixed_fee
                            if alloc_cash <= fixed_f:
                                order_counter += 1
                                rejected_orders.append(RejectedOrder(
                                    order_id=order_counter,
                                    bar_idx=t,
                                    timestamp=date_strs[t],
                                    side=target_side,
                                    requested_shares=0.0,
                                    requested_price=exec_price,
                                    rejection_reason="fixed_fee_constraint",
                                    available_cash=float(alloc_cash),
                                    portfolio_equity=float(cash),
                                    required_capital=float(alloc_cash),
                                    required_fees=float(fixed_f),
                                ))
                            else:
                                available = max(0.0, alloc_cash - fixed_f)
                                entry_fill = self.cost_model.calculate_fill_price(exec_price, side=target_side)
                                c_rate = self.cost_model.commission_rate
                                n_shares = available / (entry_fill * (1.0 + c_rate))

                                if n_shares <= 1e-6 or not np.isfinite(n_shares):
                                    order_counter += 1
                                    rejected_orders.append(RejectedOrder(
                                        order_id=order_counter,
                                        bar_idx=t,
                                        timestamp=date_strs[t],
                                        side=target_side,
                                        requested_shares=float(n_shares) if np.isfinite(n_shares) else 0.0,
                                        requested_price=exec_price,
                                        rejection_reason="invalid_quantity",
                                        available_cash=float(available),
                                        portfolio_equity=float(cash),
                                        required_capital=float(entry_fill),
                                        required_fees=float(fixed_f),
                                    ))
                                else:
                                    entry_notional = n_shares * entry_fill
                                    entry_comm = self.cost_model.calculate_commission(entry_notional)
                                    entry_slip = self.cost_model.calculate_slippage_cost(n_shares, exec_price, entry_fill)

                                    if target_side == 1:  # Long
                                        cash -= (entry_notional + entry_comm)
                                        gross_cash -= n_shares * exec_price
                                        shares = n_shares
                                        gross_shares = n_shares
                                    else:  # Short
                                        cash += (entry_notional - entry_comm)
                                        gross_cash -= n_shares * exec_price
                                        shares = -n_shares
                                        gross_shares = -n_shares

                                    curr_side = target_side

                                    trade_counter += 1
                                    current_trade = SimulatedTrade(
                                        trade_id=trade_counter,
                                        entry_bar=t,
                                        entry_date=date_strs[t],
                                        side=target_side,
                                        shares=abs(n_shares),
                                        entry_raw_price=exec_price,
                                        entry_fill_price=entry_fill,
                                        entry_commission=entry_comm,
                                        slippage_cost=entry_slip,
                                        total_cost=entry_comm + entry_slip,
                                        cost_basis=entry_notional,
                                        is_open=True,
                                    )

                # Mark to market at bar close
                if curr_side == 1:
                    pv = cash + shares * mark_price
                    gross_pv = gross_cash + gross_shares * mark_price
                elif curr_side == -1:
                    # Short liability = abs(shares) * mark_price
                    pv = cash - abs(shares) * mark_price
                    gross_pv = gross_cash - abs(gross_shares) * mark_price
                else:
                    pv = cash
                    gross_pv = gross_cash

                curve_records.append({
                    "bar_idx": t,
                    "date": date_strs[t],
                    "cash": float(cash),
                    "shares": float(shares),
                    "mark_price": float(mark_price),
                    "portfolio_value": float(pv),
                    "gross_portfolio_value": float(gross_pv),
                    "position_side": int(curr_side),
                })

            # Final liquidation at end of simulation if configured
            if self.close_position_at_end and curr_side != PositionSide.FLAT.value:
                final_raw_px = closes[-1]
                exit_fill = self.cost_model.calculate_fill_price(final_raw_px, side=-curr_side)
                gross_exit_proceeds = abs(shares) * exit_fill
                exit_comm = self.cost_model.calculate_commission(gross_exit_proceeds)
                exit_slip = self.cost_model.calculate_slippage_cost(shares, final_raw_px, exit_fill)

                if curr_side == 1:  # Long
                    net_exit_proceeds = gross_exit_proceeds - exit_comm
                    cash += net_exit_proceeds
                    gross_cash += abs(shares) * final_raw_px
                else:  # Short
                    cash_to_cover = gross_exit_proceeds + exit_comm
                    cash -= cash_to_cover
                    gross_cash -= abs(shares) * final_raw_px

                if current_trade is not None:
                    current_trade.exit_bar = n - 1
                    current_trade.exit_date = date_strs[-1]
                    current_trade.exit_raw_price = final_raw_px
                    current_trade.exit_fill_price = exit_fill
                    current_trade.exit_commission = exit_comm
                    current_trade.slippage_cost += exit_slip
                    current_trade.total_cost += exit_comm + exit_slip
                    current_trade.holding_bars = n - 1 - current_trade.entry_bar
                    current_trade.is_open = False

                    if current_trade.side == 1:
                        current_trade.gross_pnl = (final_raw_px - current_trade.entry_raw_price) * current_trade.shares
                        current_trade.net_pnl = (gross_exit_proceeds - exit_comm) - (current_trade.cost_basis or 0.0)
                    else:
                        current_trade.gross_pnl = (current_trade.entry_raw_price - final_raw_px) * current_trade.shares
                        entry_net = (current_trade.cost_basis or 0.0) - current_trade.entry_commission
                        exit_total = gross_exit_proceeds + exit_comm
                        current_trade.net_pnl = entry_net - exit_total

                    if current_trade.cost_basis and current_trade.cost_basis > 0:
                        current_trade.return_pct = float((current_trade.net_pnl / current_trade.cost_basis) * 100.0)

                    trades.append(current_trade)
                    current_trade = None

                shares = 0.0
                gross_shares = 0.0
                curr_side = PositionSide.FLAT.value
                curve_records[-1]["portfolio_value"] = float(cash)
                curve_records[-1]["cash"] = float(cash)
                curve_records[-1]["shares"] = 0.0
                curve_records[-1]["position_side"] = 0
            elif not self.close_position_at_end and current_trade is not None:
                trades.append(current_trade)

        equity_df = pd.DataFrame(curve_records)

        # Performance metrics
        metrics = compute_backtest_performance_metrics(
            equity_curve=equity_df,
            trades=trades,
            initial_capital=self.initial_capital,
            cost_model=self.cost_model,
            risk_free_rate_annual=self.risk_free_rate_annual,
            trading_days_per_year=self.trading_days_per_year,
            rejected_orders=rejected_orders,
        )

        return RealisticBacktestResult(
            strategy_name=strategy_name,
            metrics=metrics,
            equity_curve=equity_df,
            trades=trades,
            cost_model=self.cost_model,
            execution_mode=self.execution_mode,
            target_type=self.target_type,
            start_date=date_strs[0],
            end_date=date_strs[-1],
            total_bars=n,
            assumptions=(
                f"Causal {self.execution_mode} fill aligned with target '{self.target_type}' "
                f"with adverse slippage {self.cost_model.slippage_bps:.1f} bps, "
                f"spread {self.cost_model.spread_bps:.1f} bps, commission {self.cost_model.commission_bps:.1f} bps. "
                f"Mode: {'Long-Short' if self.allow_short else 'Long-Only'}. No look-ahead."
            ),
            rejected_orders=rejected_orders,
        )


# ==============================================================================
# 5. Multi-Strategy Comparative Evaluation
# ==============================================================================

def evaluate_strategies_backtest(
    X_train: np.ndarray,
    y_train_returns: np.ndarray,
    X_test: np.ndarray,
    y_test_returns: np.ndarray,
    opens_test: np.ndarray,
    closes_test: np.ndarray,
    dates_test: Optional[Sequence[Any]] = None,
    threshold: float = 0.001,
    cost_model: Optional[CostModel] = None,
    allow_short: bool = False,
    execution_mode: str = "next_open",
    initial_capital: float = 100000.0,
    target_type: Optional[str] = None,
    allow_legacy: bool = False,
) -> Dict[str, RealisticBacktestResult]:
    """
    Evaluates all model strategies and baselines under identical out-of-sample
    conditions, target provenance enforcement, and execution friction (Phase P1.5.2):
      1. Buy and Hold
      2. Cash Baseline (Zero Return)
      3. Historical Mean Return Baseline
      4. Ridge Directional Rule
      5. ElasticNet Directional Rule
      6. Calibrated Directional Classifier
      7. SignalBlendEnsemble
      8. GatedConvictionEnsemble
    """
    resolved_target = (
        target_type
        if target_type is not None
        else (TARGET_NEXT_CLOSE_TO_CLOSE if execution_mode == "next_close" else TARGET_OPEN_TO_OPEN)
    )

    c_model = cost_model or CostModel.standard()
    engine = RealisticBacktestEngine(
        initial_capital=initial_capital,
        cost_model=c_model,
        execution_mode=execution_mode,
        target_type=resolved_target,
        allow_short=allow_short,
    )
    n_test = len(X_test)
    y_train_dir = compute_directional_targets(y_train_returns, threshold=threshold)

    results: Dict[str, RealisticBacktestResult] = {}

    # 1. Buy & Hold Strategy (Long throughout)
    bh_signals = np.ones(n_test, dtype=int)
    results["Buy & Hold"] = engine.run(
        signals=bh_signals, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Buy & Hold",
    )

    # 2. Cash Baseline (Flat throughout)
    cash_signals = np.zeros(n_test, dtype=int)
    results["Cash Baseline"] = engine.run(
        signals=cash_signals, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Cash Baseline",
    )

    # 3. Historical Mean Return Baseline
    hist_baseline = HistoricalMeanReturnBaseline(target_type=resolved_target)
    hist_baseline.fit(X_train, y_train_returns, target_type=resolved_target)
    validate_model_target_compatibility(hist_baseline, resolved_target, allow_legacy=allow_legacy)
    mean_ret = hist_baseline.mean_return_
    hist_sig_val = 1 if mean_ret > threshold else (-1 if mean_ret < -threshold else 0)
    hist_signals = np.full(n_test, hist_sig_val, dtype=int)
    results["Historical Mean"] = engine.run(
        signals=hist_signals, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Historical Mean Baseline",
    )

    # 4. Ridge Log-Return Predictor (Directional Rule)
    ridge = RidgeLogReturnPredictor(cv_splits=5, purge_gap=1, target_type=resolved_target)
    ridge.fit(X_train, y_train_returns, target_type=resolved_target)
    validate_model_target_compatibility(ridge, resolved_target, allow_legacy=allow_legacy)
    pred_ridge = ridge.predict(X_test)
    sig_ridge = np.zeros(n_test, dtype=int)
    sig_ridge[pred_ridge > threshold] = 1
    sig_ridge[pred_ridge < -threshold] = -1
    results["Ridge Rule"] = engine.run(
        signals=sig_ridge, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Ridge Directional Rule",
    )

    # 5. ElasticNet Log-Return Predictor (Directional Rule)
    enet = ElasticNetLogReturnPredictor(cv_splits=5, purge_gap=1, target_type=resolved_target)
    enet.fit(X_train, y_train_returns, target_type=resolved_target)
    validate_model_target_compatibility(enet, resolved_target, allow_legacy=allow_legacy)
    pred_enet = enet.predict(X_test)
    sig_enet = np.zeros(n_test, dtype=int)
    sig_enet[pred_enet > threshold] = 1
    sig_enet[pred_enet < -threshold] = -1
    results["ElasticNet Rule"] = engine.run(
        signals=sig_enet, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="ElasticNet Directional Rule",
    )

    # 6. Calibrated Directional Classifier
    base_lr = LogisticRegressionDirectionalPredictor(random_state=42, target_type=resolved_target)
    cal_clf = CalibratedDirectionalClassifier(
        base_estimator=base_lr,
        method="sigmoid",
        calib_ratio=0.25,
        calib_purge_gap=1,
        target_type=resolved_target,
    )
    cal_clf.fit(X_train, y_train_dir, target_type=resolved_target)
    validate_model_target_compatibility(cal_clf, resolved_target, allow_legacy=allow_legacy)
    sig_clf = cal_clf.predict(X_test)
    results["Calibrated Classifier"] = engine.run(
        signals=sig_clf, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="Calibrated Classifier",
    )

    # 7. SignalBlendEnsemble
    ens = SignalBlendEnsemble(
        classifier=cal_clf,
        regressor=ridge,
        threshold=threshold,
        w_clf=0.50,
        w_reg=0.50,
        target_type=resolved_target,
    )
    ens.fit(X_train, y_train_returns, target_type=resolved_target)
    validate_model_target_compatibility(ens, resolved_target, allow_legacy=allow_legacy)
    sig_ens = ens.predict(X_test)
    results["SignalBlendEnsemble"] = engine.run(
        signals=sig_ens, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="SignalBlendEnsemble",
    )

    # 8. GatedConvictionEnsemble (Conviction Threshold = 0.40)
    gated = GatedConvictionEnsemble(
        base_predictor=ens,
        conviction_threshold=0.40,
        neutral_class=0,
        target_type=resolved_target,
    )
    gated.fit(X_train, y_train_returns, target_type=resolved_target)
    validate_model_target_compatibility(gated, resolved_target, allow_legacy=allow_legacy)
    sig_gated = gated.predict(X_test)
    results["GatedConvictionEnsemble"] = engine.run(
        signals=sig_gated, open_prices=opens_test, close_prices=closes_test,
        dates=dates_test, strategy_name="GatedConvictionEnsemble (c=0.40)",
    )

    return results


def run_model_backtest(
    model: Any,
    X_test: np.ndarray,
    opens_test: np.ndarray,
    closes_test: np.ndarray,
    dates_test: Optional[Sequence[Any]] = None,
    engine: Optional[RealisticBacktestEngine] = None,
    threshold: float = 0.001,
    target_type: Optional[str] = None,
    allow_legacy: bool = False,
    strategy_name: Optional[str] = None,
) -> RealisticBacktestResult:
    """
    Executes a backtest for an arbitrary fitted predictor/classifier while strictly
    validating model target provenance against the execution contract (Phase P1.5.2).

    If target_type is not provided, extracts target provenance directly from `model.target_type_`.
    """
    fitted_target = getattr(model, "target_type_", None)
    if target_type is None:
        if fitted_target is not None:
            resolved_target = fitted_target
        elif allow_legacy:
            resolved_target = TARGET_CLOSE_TO_CLOSE
        else:
            raise TargetProvenanceError(
                f"Model {type(model).__name__} does not specify fitted target provenance (`target_type_` is None). "
                f"Pass explicit target_type, fit the model with a target contract, or specify allow_legacy=True."
            )
    else:
        resolved_target = target_type

    # Validate provenance
    effective_provenance = validate_model_target_compatibility(model, resolved_target, allow_legacy=allow_legacy)

    # Determine execution mode from target contract if engine not supplied
    if engine is None:
        exec_mode = "next_close" if resolved_target == TARGET_NEXT_CLOSE_TO_CLOSE else "next_open"
        backtest_engine = RealisticBacktestEngine(
            execution_mode=exec_mode,
            target_type=resolved_target,
        )
    else:
        backtest_engine = engine
        if backtest_engine.target_type != resolved_target:
            raise TargetProvenanceError(
                f"Backtest engine target '{backtest_engine.target_type}' does not match "
                f"model target '{resolved_target}'."
            )

    # Generate signals
    X_arr = np.asarray(X_test, dtype=float)
    if hasattr(model, "predict_log_return"):
        preds = model.predict_log_return(X_arr)
        sigs = np.zeros(len(preds), dtype=int)
        sigs[preds > threshold] = 1
        sigs[preds < -threshold] = -1
    elif hasattr(model, "predict"):
        sigs = np.asarray(model.predict(X_arr), dtype=int)
    else:
        raise ValueError(f"Model {type(model).__name__} does not have predict() or predict_log_return().")

    strat_name = strategy_name or f"{type(model).__name__}_{effective_provenance}"
    return backtest_engine.run(
        signals=sigs,
        open_prices=opens_test,
        close_prices=closes_test,
        dates=dates_test,
        strategy_name=strat_name,
    )


# ==============================================================================
# 6. Cost Stress Testing
# ==============================================================================

def run_cost_stress_test(
    X_train: np.ndarray,
    y_train_returns: np.ndarray,
    X_test: np.ndarray,
    y_test_returns: np.ndarray,
    opens_test: np.ndarray,
    closes_test: np.ndarray,
    dates_test: Optional[Sequence[Any]] = None,
    threshold: float = 0.001,
    allow_short: bool = False,
    execution_mode: str = "next_open",
    target_type: Optional[str] = None,
) -> pd.DataFrame:
    """
    Evaluates strategies across 4 standardized cost tiers:
      - 0 bps (zero friction)
      - 5 bps per side (low friction)
      - 10 bps per side (standard institutional/retail)
      - 25 bps per side (stress scenario)
    """
    scenarios = [
        ("0 bps (Zero)", CostModel.zero()),
        ("5 bps (Low)", CostModel.low()),
        ("10 bps (Standard)", CostModel.standard()),
        ("25 bps (Stress)", CostModel.stress()),
    ]

    records: List[Dict[str, Any]] = []

    for tier_name, c_model in scenarios:
        res = evaluate_strategies_backtest(
            X_train=X_train,
            y_train_returns=y_train_returns,
            X_test=X_test,
            y_test_returns=y_test_returns,
            opens_test=opens_test,
            closes_test=closes_test,
            dates_test=dates_test,
            threshold=threshold,
            cost_model=c_model,
            allow_short=allow_short,
            execution_mode=execution_mode,
            target_type=target_type,
        )
        for strat_name, r in res.items():
            m = r.metrics
            records.append({
                "Cost_Tier": tier_name,
                "Cost_bps_per_side": c_model.total_bps_per_side,
                "Strategy": strat_name,
                "Target_Type": r.target_type,
                "Gross_Return_pct": m.gross_return_pct,
                "Net_Return_pct": m.net_return_pct,
                "Sharpe_Ratio": m.sharpe_ratio,
                "Max_Drawdown_pct": m.max_drawdown_pct,
                "Trades": m.total_trades,
                "Total_Costs": m.total_transaction_costs,
                "Turnover": m.turnover_ratio,
                "One_Sided_Turnover": m.one_sided_turnover,
                "Two_Sided_Turnover": m.two_sided_turnover,
            })

    return pd.DataFrame(records)


# ==============================================================================
# 7. Walk-Forward Expanding-Window Backtesting
# ==============================================================================

@dataclass
class BacktestFoldResult:
    """Single walk-forward fold backtest record across all strategies."""
    fold_idx: int
    train_size: int
    test_size: int
    test_start_date: Optional[str]
    test_end_date: Optional[str]
    strategy_metrics: Dict[str, BacktestPerformanceMetrics] = field(default_factory=dict)


@dataclass
class WalkForwardBacktestResult:
    """Multi-fold aggregated walk-forward backtest summary."""
    n_splits: int
    purge_gap: int
    cost_model: CostModel
    execution_mode: str
    folds: List[BacktestFoldResult] = field(default_factory=list)
    mean_net_returns: Dict[str, float] = field(default_factory=dict)
    mean_sharpe_ratios: Dict[str, Optional[float]] = field(default_factory=dict)
    mean_max_drawdowns: Dict[str, float] = field(default_factory=dict)
    total_trades: Dict[str, int] = field(default_factory=dict)
    target_type: str = TARGET_OPEN_TO_OPEN

    def summary_table(self) -> pd.DataFrame:
        """Constructs a consolidated multi-fold strategy comparison table."""
        strategies = list(self.mean_net_returns.keys())
        rows = []
        for s in strategies:
            rows.append({
                "Strategy": s,
                "Target_Type": self.target_type,
                "Mean_Net_Return_pct": self.mean_net_returns.get(s, float("nan")),
                "Mean_Sharpe": self.mean_sharpe_ratios.get(s, None),
                "Mean_Max_DD_pct": self.mean_max_drawdowns.get(s, float("nan")),
                "Total_Trades": self.total_trades.get(s, 0),
            })
        return pd.DataFrame(rows).sort_values(by="Mean_Net_Return_pct", ascending=False).reset_index(drop=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "n_splits": self.n_splits,
            "purge_gap": self.purge_gap,
            "cost_model": vars(self.cost_model),
            "execution_mode": self.execution_mode,
            "target_type": self.target_type,
            "mean_net_returns": self.mean_net_returns,
            "mean_sharpe_ratios": self.mean_sharpe_ratios,
            "mean_max_drawdowns": self.mean_max_drawdowns,
            "total_trades": self.total_trades,
            "folds": [
                {
                    "fold_idx": f.fold_idx,
                    "train_size": f.train_size,
                    "test_size": f.test_size,
                    "test_start_date": f.test_start_date,
                    "test_end_date": f.test_end_date,
                    "strategy_net_returns": {k: v.net_return_pct for k, v in f.strategy_metrics.items()},
                    "strategy_trades": {k: v.total_trades for k, v in f.strategy_metrics.items()},
                }
                for f in self.folds
            ],
        }


def walk_forward_backtest(
    X: np.ndarray,
    y_returns: np.ndarray,
    opens: np.ndarray,
    closes: np.ndarray,
    dates: Optional[Sequence[Any]] = None,
    threshold: float = 0.001,
    cost_model: Optional[CostModel] = None,
    n_splits: int = 5,
    min_train_size: Optional[int] = None,
    purge_gap: int = 1,
    execution_mode: str = "next_open",
    allow_short: bool = False,
    initial_capital: float = 100000.0,
    target_type: Optional[str] = None,
    allow_legacy: bool = False,
) -> WalkForwardBacktestResult:
    """
    Executes expanding-window walk-forward backtesting across outer folds
    with causal purge gap isolation and inter-fold position closure.
    """
    X_arr = np.asarray(X, dtype=float)
    y_ret = np.asarray(y_returns, dtype=float).ravel()
    op_arr = np.asarray(opens, dtype=float).ravel()
    cl_arr = np.asarray(closes, dtype=float).ravel()
    n_samples = len(X_arr)

    c_model = cost_model or CostModel.standard()
    min_train = min_train_size or max(50, int(0.4 * n_samples))

    slices = make_walk_forward_classification_slices(
        n_samples=n_samples,
        min_train_size=min_train,
        n_splits=n_splits,
        purge_gap=purge_gap,
    )

    date_list = list(dates) if dates is not None else [f"Bar_{i}" for i in range(n_samples)]
    fold_records: List[BacktestFoldResult] = []

    strategy_fold_returns: Dict[str, List[float]] = {}
    strategy_fold_sharpes: Dict[str, List[Optional[float]]] = {}
    strategy_fold_dds: Dict[str, List[float]] = {}
    strategy_total_trades: Dict[str, int] = {}

    for fold_idx, (t_start, t_end, v_start, v_end) in enumerate(slices):
        X_tr = X_arr[t_start:t_end]
        y_tr_ret = y_ret[t_start:t_end]
        X_val = X_arr[v_start:v_end]
        y_val_ret = y_ret[v_start:v_end]

        op_val = op_arr[v_start:v_end]
        cl_val = cl_arr[v_start:v_end]
        d_val = date_list[v_start:v_end]

        strat_res = evaluate_strategies_backtest(
            X_train=X_tr,
            y_train_returns=y_tr_ret,
            X_test=X_val,
            y_test_returns=y_val_ret,
            opens_test=op_val,
            closes_test=cl_val,
            dates_test=d_val,
            threshold=threshold,
            cost_model=c_model,
            allow_short=allow_short,
            execution_mode=execution_mode,
            initial_capital=initial_capital,
            target_type=target_type,
            allow_legacy=allow_legacy,
        )

        fold_metrics: Dict[str, BacktestPerformanceMetrics] = {}
        for s_name, r in strat_res.items():
            m = r.metrics
            fold_metrics[s_name] = m

            strategy_fold_returns.setdefault(s_name, []).append(m.net_return_pct)
            strategy_fold_sharpes.setdefault(s_name, []).append(m.sharpe_ratio)
            strategy_fold_dds.setdefault(s_name, []).append(m.max_drawdown_pct)
            strategy_total_trades[s_name] = strategy_total_trades.get(s_name, 0) + m.total_trades

        fold_records.append(BacktestFoldResult(
            fold_idx=fold_idx + 1,
            train_size=t_end - t_start,
            test_size=v_end - v_start,
            test_start_date=d_val[0] if d_val else None,
            test_end_date=d_val[-1] if d_val else None,
            strategy_metrics=fold_metrics,
        ))

    # Aggregate statistics across folds
    mean_returns: Dict[str, float] = {}
    mean_sharpes: Dict[str, Optional[float]] = {}
    mean_dds: Dict[str, float] = {}

    for s_name in strategy_fold_returns:
        rets = strategy_fold_returns[s_name]
        mean_returns[s_name] = float(np.mean(rets)) if rets else float("nan")

        sharpes = [sh for sh in strategy_fold_sharpes[s_name] if sh is not None]
        mean_sharpes[s_name] = float(np.mean(sharpes)) if sharpes else None

        dds = strategy_fold_dds[s_name]
        mean_dds[s_name] = float(np.mean(dds)) if dds else float("nan")

    resolved_target_type = (
        target_type
        if target_type is not None
        else (TARGET_NEXT_CLOSE_TO_CLOSE if execution_mode == "next_close" else TARGET_OPEN_TO_OPEN)
    )

    return WalkForwardBacktestResult(
        n_splits=n_splits,
        purge_gap=purge_gap,
        cost_model=c_model,
        execution_mode=execution_mode,
        folds=fold_records,
        mean_net_returns=mean_returns,
        mean_sharpe_ratios=mean_sharpes,
        mean_max_drawdowns=mean_dds,
        total_trades=strategy_total_trades,
        target_type=resolved_target_type,
    )
