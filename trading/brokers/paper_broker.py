"""
trading/brokers/paper_broker.py
-----------------------------------
A fully simulated broker -- no real money, no real orders, no network calls.
This is the DEFAULT broker for the whole trading module; you have to
explicitly opt into a real one (see trade_executor.py's safety gates).

State (cash + holdings) persists to a local JSON file between runs, so you
can track a simulated portfolio over multiple days/predictions the same way
you would a real one.

Concurrency & persistence
-------------------------------------------------
The web app runs one process with several threads, and every request builds
its own PaperBroker. To keep those instances from overwriting each other:

* ``_STATE_LOCK`` (module-level RLock) guards every read and write of a paper
  portfolio file in this process. Lock order: _STATE_LOCK -> trade_log's log
  lock, never the reverse. Nothing slow (network, models) runs under it.
* Under the lock, an operation first re-reads the file: if another instance
  changed it since this one last loaded/saved, it reloads (no lost updates,
  no validation against stale cash/holdings). If the file is unchanged, this
  instance's in-memory state stays authoritative, exactly as before.
* State changes are copy-on-write: the new state is written to a temp file in
  the same directory, fsync'd and atomically ``os.replace``d over the old one,
  and only then adopted in memory. The file is therefore always a complete
  JSON document, and a failed write changes nothing (disk or memory).
* An existing file that is not a valid portfolio raises PaperStateError and is
  never overwritten -- no portfolio data is silently discarded.
* ``transaction()`` lets a caller run check -> place_order -> audit log as one
  critical section (used by the paper order API and trade_executor).

Guarantees are per process. A second process (CLI trade.py while the server
runs, or a multi-worker deployment) still always sees a valid file, but its
updates are not serialised with this process's. See
_PORTFOLIO_QUALITY_PROGRAM/CLAUDE_STOCK_PAPERBROKER_CONCURRENCY_DESIGN.md.
"""

import copy
import datetime as _dt
import hashlib
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional

import logging_utils
import config
from .base_broker import BaseBroker

log = logging_utils.get_logger("paper_broker")

# Guards every read/write of paper portfolio files in this process (all paths; contention is negligible).
_STATE_LOCK = threading.RLock()
# os.replace can fail transiently on Windows while another program (antivirus, an editor) has the file open.
# Retrying re-writes the SAME already-computed state, so it can never apply an order twice.
_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.15)


class PaperStateError(RuntimeError):
    """The paper portfolio file exists but is not a usable portfolio. It is left untouched for the owner."""


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _parse_state(raw: bytes, path: str) -> dict:
    try:
        state = json.loads(raw)
    except ValueError as e:
        raise PaperStateError(
            f"Paper portfolio file {path} is not valid JSON ({e}); refusing to overwrite it. "
            f"Inspect or restore the file, or reset the paper portfolio."
        ) from e
    cash = state.get("cash") if isinstance(state, dict) else None
    if (not isinstance(state, dict) or isinstance(cash, bool) or not isinstance(cash, (int, float))
            or not isinstance(state.get("holdings"), dict)):
        raise PaperStateError(
            f"Paper portfolio file {path} does not contain a portfolio (expected 'cash' and 'holdings'); "
            f"refusing to overwrite it. Inspect or restore the file, or reset the paper portfolio."
        )
    # Backward-compatible: older portfolio files won't have this key.
    state.setdefault("avg_price", {})
    return state


def _serialize(state: dict) -> bytes:
    # Byte-for-byte what json.dump(state, open(path, "w"), indent=2) produced before: ASCII JSON, indent=2,
    # with the platform's text-mode line endings.
    return json.dumps(state, indent=2).replace("\n", os.linesep).encode("ascii")


def _atomic_write(path: str, data: bytes) -> None:
    """Write `data` to `path` so the file is always either the old or the new complete document."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for delay in (*_REPLACE_RETRY_DELAYS, None):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError as exc:
            log.warning("a temporary file could not be removed (%s)", type(exc).__name__)
        raise


class PaperBroker(BaseBroker):
    broker_name = "paper"

    def __init__(self, portfolio_path: str = None, starting_cash: float = None, *, create_if_missing: bool = True):
        self.portfolio_path = portfolio_path or config.PAPER_PORTFOLIO_PATH
        self.starting_cash = starting_cash or config.PAPER_STARTING_CASH
        self.state: dict = {}
        self._disk_sha: Optional[str] = None      # SHA-256 of the file bytes this instance last loaded or wrote
        self._load(create_if_missing=create_if_missing)

    @classmethod
    def read_only(cls, portfolio_path: str = None, starting_cash: float = None) -> "PaperBroker":
        """Load the current portfolio state under _STATE_LOCK without creating a missing file on disk."""
        return cls(portfolio_path=portfolio_path, starting_cash=starting_cash, create_if_missing=False)

    # ---------------------------------------------------------------- persistence (call with _STATE_LOCK held)
    def _sync_locked(self, *, create_if_missing: bool = True) -> None:
        raw = _read_bytes(self.portfolio_path)
        if raw is None:
            default_state = {"cash": self.starting_cash, "holdings": {}, "avg_price": {}}
            if create_if_missing:
                # No portfolio yet: start one with the configured starting cash (unchanged behaviour).
                self._commit_locked(default_state)
            else:
                self.state = default_state
                self._disk_sha = None
            return
        sha = hashlib.sha256(raw).hexdigest()
        if sha != self._disk_sha:                 # another instance (request/thread) changed it: reload
            self.state = _parse_state(raw, self.portfolio_path)
            self._disk_sha = sha

    def _commit_locked(self, new_state: dict) -> None:
        data = _serialize(new_state)
        _atomic_write(self.portfolio_path, data)
        self.state = new_state                    # adopted only after the file is safely replaced
        self._disk_sha = hashlib.sha256(data).hexdigest()

    def _load(self, *, create_if_missing: bool = True):
        with _STATE_LOCK:
            self._sync_locked(create_if_missing=create_if_missing)

    def _save(self):
        with _STATE_LOCK:
            self._commit_locked(copy.deepcopy(self.state))

    @contextmanager
    def transaction(self) -> Iterator["PaperBroker"]:
        """Hold the portfolio lock with this instance synced to the file, so a caller's checks and the
        resulting place_order() see one consistent state and no other order can interleave. Re-entrant."""
        with _STATE_LOCK:
            self._sync_locked()
            yield self

    @classmethod
    def reset(cls, starting_cash: float, portfolio_path: str = None) -> "PaperBroker":
        """Atomically replace the portfolio with a fresh one (no remove -> re-create window)."""
        path = portfolio_path or config.PAPER_PORTFOLIO_PATH
        with _STATE_LOCK:
            _atomic_write(path, _serialize({"cash": float(starting_cash), "holdings": {}, "avg_price": {}}))
            return cls(portfolio_path=path, starting_cash=starting_cash)

    # ---------------------------------------------------------------- reads (this instance's last synced snapshot)
    def get_available_capital(self) -> float:
        return float(self.state["cash"])

    def get_position(self, ticker: str) -> float:
        return float(self.state["holdings"].get(ticker, 0))

    def get_avg_entry_price(self, ticker: str) -> float:
        """
        Average cost basis per share for the current open position in
        `ticker`, or 0.0 if there is no open position. Used by risk controls
        (stop-loss / take-profit) to know what price a position was entered
        at. Only tracked for the paper broker -- a live broker would need
        its own cost-basis lookup via that broker's position API (documented
        limitation; see README).
        """
        return float(self.state["avg_price"].get(ticker, 0.0))

    def get_day_start_value(self, current_total_value: float) -> float:
        """
        Returns today's starting mark-to-market portfolio value (cash +
        holdings), initializing it the first time this is called on a given
        calendar day (or if the stored value is from a previous day).
        `current_total_value` is only used to seed that value the first time
        it's needed today -- pass in cash + (shares * current price),
        computed by the caller (trade_executor.py).

        Used by risk_manager.check_daily_loss_limit() to gate new BUY
        orders once today's loss hits the configured DAILY_LOSS_LIMIT_PCT.
        """
        today_str = _dt.date.today().isoformat()
        with _STATE_LOCK:
            self._sync_locked()
            day_start = self.state.get("day_start")
            if not day_start or day_start.get("date") != today_str:
                new_state = copy.deepcopy(self.state)
                new_state["day_start"] = {"date": today_str, "value": current_total_value}
                self._commit_locked(new_state)
            return float(self.state["day_start"]["value"])

    # ---------------------------------------------------------------- orders
    def place_order(self, ticker: str, action: str, quantity: int, price: float = None) -> dict:
        action = action.upper()
        if quantity <= 0:
            return {"status": "REJECTED", "broker_order_id": "", "message": "Quantity must be positive."}
        if price is None or price <= 0:
            return {"status": "REJECTED", "broker_order_id": "", "message": "A valid price is required for the paper broker."}

        order_value = quantity * price
        fee = order_value * config.PAPER_TRANSACTION_COST_PCT / 100
        # What the order does to cash. The average price stays the market price; the cost is a separate loss.
        cash_moved = order_value + fee if action == "BUY" else order_value - fee

        with _STATE_LOCK:
            try:
                self._sync_locked()               # validate against the latest committed portfolio
            except (PaperStateError, OSError) as e:
                return {"status": "ERROR", "broker_order_id": "",
                        "message": f"[PAPER] Order NOT executed: the paper portfolio could not be read ({e})."}
            state = copy.deepcopy(self.state)

            if action == "BUY":
                if cash_moved > state["cash"] + 1e-6:
                    return {"status": "REJECTED", "broker_order_id": "",
                            "message": f"Insufficient paper cash: need {cash_moved:.2f} including a cost of {fee:.2f}, "
                                       f"have {state['cash']:.2f}."}
                held_before = state["holdings"].get(ticker, 0)
                avg_before = state["avg_price"].get(ticker, 0.0)
                new_qty = held_before + quantity
                # Weighted-average cost basis across this buy and any existing position.
                state["avg_price"][ticker] = (
                    (avg_before * held_before + price * quantity) / new_qty if new_qty else 0.0
                )
                state["cash"] -= cash_moved
                state["holdings"][ticker] = new_qty

            elif action == "SELL":
                held = state["holdings"].get(ticker, 0)
                if quantity > held + 1e-9:
                    return {"status": "REJECTED", "broker_order_id": "",
                            "message": f"Insufficient paper holdings: trying to sell {quantity}, hold {held}."}
                state["cash"] += cash_moved
                rem = held - quantity
                if rem <= 1e-9:
                    state["holdings"].pop(ticker, None)
                    state["avg_price"].pop(ticker, None)
                else:
                    state["holdings"][ticker] = rem

            else:
                return {"status": "REJECTED", "broker_order_id": "", "message": f"Unknown action '{action}'."}

            try:
                self._commit_locked(state)
            except (OSError, TypeError, ValueError) as e:
                # Nothing was applied: the file and this instance still hold the previous state.
                return {"status": "ERROR", "broker_order_id": "",
                        "message": (f"[PAPER] Order NOT executed: the paper portfolio could not be saved "
                                    f"({type(e).__name__}: {e}). No cash or holdings changed.")}

        order_id = f"PAPER-{ticker}-{action}-{quantity}-{int(order_value)}"
        return {"status": "FILLED", "broker_order_id": order_id, "fee": fee, "cash_moved": cash_moved,
                "message": (f"[PAPER] {action} {quantity} {ticker} @ {price:.2f} (simulated, no real money). Trading cost "
                            f"{fee:.2f}, so cash {'fell' if action == 'BUY' else 'rose'} by {cash_moved:.2f}.")}
