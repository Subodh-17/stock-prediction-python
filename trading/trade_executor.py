"""
trading/trade_executor.py
----------------------------
Orchestrates: signal -> risk checks -> (for live mode) explicit confirmation
-> broker.place_order() -> audit log. This is the ONLY place in the project
that can cause a real order to be placed, and it is deliberately designed
so that happens only when every one of these is true:

  1. mode == "live" was explicitly requested (default is always "paper")
  2. config.ENABLE_LIVE_TRADING is True (must be set by hand in .env --
     there is no CLI flag that sets this; it has to be a deliberate,
     separate edit to a config file, not something a single flag typo
     could trigger)
  3. The daily trade limit (risk_manager) hasn't been hit
  4. The order passes risk_manager's position-sizing validation
  5. EITHER the caller passes auto_confirm=True explicitly (meant for
     pre-reviewed automated/scheduled runs) OR the person interactively
     types the exact confirmation phrase when prompted
  6. (live) The order is admitted by trading/order_ledger.py: its idempotency
     key is new (or replays the recorded outcome instead of resubmitting), no
     identical order is in flight or UNRESOLVED, it is not a duplicate, and
     the daily cap still holds -- all decided atomically and persisted as a
     PENDING reservation BEFORE the broker is contacted.

Live outcomes are classified explicitly (order_state): ACKNOWLEDGED, REJECTED,
NOT_SUBMITTED or UNKNOWN. A timeout or lost response is UNKNOWN -- reported as
"may have been executed", never as a rejection, counted against the daily cap,
and never resubmitted automatically.

Every decision -- including HOLDs, and including rejected/blocked orders --
is written to the audit log via trade_log.py.
"""

import contextlib

import logging_utils
import config
import security
from . import order_ledger, signal_generator, risk_manager, trade_log
from .brokers.paper_broker import PaperBroker

log = logging_utils.get_logger("trade_executor")

DISCLAIMER = (
    "\n" + "!" * 70 +
    "\nThis is an educational tool, NOT financial advice. Predictions come\n"
    "from statistical models (Linear Regression, LSTM) and LLM opinions --\n"
    "none of them can reliably predict markets. Past performance does not\n"
    "guarantee future results. Trading -- especially live, real-money\n"
    "trading -- carries real risk of loss. You are solely responsible for\n"
    "any trades executed through this tool.\n" + "!" * 70 + "\n"
)

CONFIRMATION_PHRASE = "CONFIRM LIVE TRADE"


def _get_broker(mode: str, broker_name: str):
    if mode == "paper":
        return PaperBroker()

    if not config.ENABLE_LIVE_TRADING:
        raise PermissionError(
            "Live trading is disabled. Set ENABLE_LIVE_TRADING=true in your "
            ".env file to enable it -- this is a deliberate, separate step "
            "from any CLI flag, by design."
        )

    if broker_name == "upstox":
        from .brokers.upstox_broker import UpstoxBroker
        return UpstoxBroker()
    elif broker_name == "groww":
        from .brokers.groww_broker import GrowwBroker
        return GrowwBroker()
    else:
        raise ValueError(f"Unknown live broker '{broker_name}'. Use 'upstox' or 'groww'.")


def execute_trade_decision(ticker: str, final_ensemble: dict, mode: str = "paper",
                            broker_name: str = None, capital_override: float = None,
                            quantity_override: int = None, auto_confirm: bool = False,
                            verbose: bool = True, idempotency_key: str = None, data_ticker: str = None) -> dict:
    """
    Runs the full decision -> execution -> logging flow for one ticker.
    Returns a dict describing what happened (always succeeds in the sense
    of returning a result, even if the outcome was "blocked" or "rejected"
    -- exceptions are reserved for programming errors, not normal trading
    outcomes like insufficient funds).

    Live mode only: `idempotency_key` (16-128 chars of A-Z a-z 0-9 _ -) identifies
    this order intent; a retry with the same key never submits a second order.
    When omitted, a fresh key is generated (identical orders are still guarded
    by the in-flight / unresolved / duplicate-window checks). Live outcomes
    carry `order_state` and `idempotency_key`, plus `outcome_unknown`,
    `replayed` and `ledger_warning` when they apply.

    `data_ticker` is the listing the forecast was made from (the pipeline's
    `resolved_ticker`). If it is not `ticker`, nothing is traded.
    """
    mode = mode.lower()
    broker_name = broker_name or config.DEFAULT_BROKER

    # Guard against a misleading audit log: paper mode ALWAYS uses the paper
    # broker, regardless of what broker_name was passed in. Without this,
    # e.g. mode="paper", broker_name="upstox" would silently execute against
    # the paper broker while logging "broker: upstox" -- correct behavior,
    # wrong record of what actually happened.
    if mode == "paper" and broker_name != "paper":
        if verbose:
            print(f"[trade_executor] Note: mode=paper always uses the paper broker "
                  f"(ignoring broker_name='{broker_name}').")
        broker_name = "paper"

    if verbose:
        print(DISCLAIMER)

    try:
        signal = signal_generator.generate_signal(final_ensemble)
    except ValueError as e:
        # Covers both a NaN prediction and misconfigured (inverted)
        # thresholds -- either way, this is a real problem worth logging,
        # not something that should crash the run with no record of it.
        current_price = final_ensemble.get("current_price", 0.0)
        trade_log.log_trade(
            ticker=ticker, action="ERROR", mode=mode, broker=broker_name,
            predicted_pct_change=final_ensemble.get("predicted_pct_change", float("nan")),
            current_price=current_price, predicted_price=final_ensemble.get("final_predicted_price", 0.0),
            status="ERROR", message=str(e),
        )
        if verbose:
            print(f"ERROR generating signal: {e}")
        return {"executed": False, "reason": str(e), "signal": None}

    if verbose:
        print(f"Signal for {ticker}: {signal['action']} -- {signal['reasoning']}")

    # Before stop-loss: a price from another listing (INFY.NS for INFY) would look like a huge gain or loss.
    if data_ticker and data_ticker != ticker:
        reason = (f"This forecast used prices of {data_ticker}, not {ticker}, so no order was placed. "
                  f"Run it again with {data_ticker} to trade that listing.")
        trade_log.log_trade(
            ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
            predicted_pct_change=signal["predicted_pct_change"],
            current_price=signal["current_price"], predicted_price=signal["predicted_price"],
            status="BLOCKED", message=reason,
        )
        if verbose:
            print(f"BLOCKED: {reason}")
        return {"executed": False, "reason": reason, "signal": signal}

    # --- Stop-loss / take-profit override ---
    # Checked against any existing position BEFORE the HOLD short-circuit,
    # so a triggered stop-loss/take-profit can force a SELL even if the
    # model's own signal was HOLD (or even BUY). Only supported for the
    # paper broker today, since it's the only broker this project tracks an
    # average entry price for locally (see PaperBroker.get_avg_entry_price).
    # A no-op (both STOP_LOSS_PCT and TAKE_PROFIT_PCT default to 0/disabled)
    # unless explicitly configured.
    if mode == "paper":
        _pb_check = PaperBroker()
        _held_for_check = _pb_check.get_position(ticker)
        if _held_for_check > 0:
            _entry_price = _pb_check.get_avg_entry_price(ticker)
            _trigger = risk_manager.check_stop_loss_take_profit(_entry_price, signal["current_price"])
            if _trigger:
                signal["action"] = "SELL"
                signal["reasoning"] = (
                    f"{_trigger} triggered (entry {_entry_price:.2f} -> current "
                    f"{signal['current_price']:.2f}) -- overriding the model's signal to SELL."
                )
                if verbose:
                    print(f"[risk] {signal['reasoning']}")

    if signal["action"] == "HOLD":
        trade_log.log_trade(
            ticker=ticker, action="HOLD", mode=mode, broker=broker_name,
            predicted_pct_change=signal["predicted_pct_change"],
            current_price=signal["current_price"], predicted_price=signal["predicted_price"],
            status="N/A", message=signal["reasoning"],
        )
        return {"executed": False, "reason": "HOLD signal -- no order placed.", "signal": signal}

    live_key = None
    if mode == "live":
        # Validated before anything else touches a broker, so a malformed key can never reach one.
        try:
            live_key = (order_ledger.validate_key(idempotency_key) if idempotency_key is not None
                        else order_ledger.new_key())
        except ValueError as e:
            trade_log.log_trade(
                ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                predicted_pct_change=signal["predicted_pct_change"],
                current_price=signal["current_price"], predicted_price=signal["predicted_price"],
                status="BLOCKED", message=str(e),
            )
            return {"executed": False, "reason": str(e), "signal": signal}

    try:
        broker = _get_broker(mode, broker_name)
    except (PermissionError, ValueError, RuntimeError) as e:
        trade_log.log_trade(
            ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
            predicted_pct_change=signal["predicted_pct_change"],
            current_price=signal["current_price"], predicted_price=signal["predicted_price"],
            status="BLOCKED", message=str(e),
        )
        if verbose:
            print(f"BLOCKED: {e}")
        return {"executed": False, "reason": str(e), "signal": signal}

    # Prefetch & validate fresh target quote and held quote currencies outside the paper lock for any paper BUY.
    buy_target_yahoo = ticker
    buy_target_inst = None
    buy_target_ccy = None
    buy_held_quotes: dict = {}
    exec_price = signal["current_price"]
    price_note = ""
    if isinstance(broker, PaperBroker) and signal["action"] == "SELL":
        import market_data
        import market_session
        price_note = "Used the price saved with the forecast, not a new quote."
        try:
            inst = market_data.resolve_instrument(ticker)
            closed = market_session.get_exchange_session(inst) != "regular"
            if not closed and market_data._service is not None:
                # Exchange holidays are not in market_session's calendar. Inspect the quote cache only
                # so a paper SELL never triggers a live network call or contradicts price_note.
                cache = getattr(market_data._service, "quote_cache", None)
                hit = cache.get(f"q|{inst.key}|") if cache is not None else None
                if hit:
                    closed = market_data.fill_basis(hit[0])[0] == "closed"
            if closed:
                price_note += " " + market_data.MARKET_CLOSED_NOTE
        except market_data.InvalidSymbol as exc:
            log.warning("the market hours note was left out (%s)", type(exc).__name__)
    if isinstance(broker, PaperBroker) and signal["action"] == "BUY":
        import market_data
        import portfolio_analytics
        try:
            buy_target_inst = market_data.resolve_instrument(ticker)
            buy_target_yahoo = buy_target_inst.yahoo_symbol
        except market_data.InvalidSymbol:
            buy_target_inst = None
        svc = market_data.get_service()
        ro_holdings = PaperBroker.read_only().state["holdings"]
        excluded = {ticker, buy_target_yahoo}
        if any(qty > 0 and sym not in excluded for sym, qty in ro_holdings.items()):
            buy_held_quotes = portfolio_analytics.fetch_held_quote_currencies(
                ro_holdings, buy_target_yahoo, svc=svc, target_symbol=ticker,
            )
        try:
            buy_quote = svc.get_quote(ticker, force=True)
        except Exception as e:  # noqa: BLE001 - fail closed when fresh quote lookup raises
            reason = f"No usable quote (unavailable: {security.safe_exception_text(e)}); a BUY order requires a fresh quote."
            trade_log.log_trade(
                ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                predicted_pct_change=signal["predicted_pct_change"],
                current_price=signal["current_price"], predicted_price=signal["predicted_price"],
                status="BLOCKED", message=reason,
            )
            if verbose:
                print(f"BLOCKED: {reason}")
            return {"executed": False, "reason": reason, "signal": signal}
        quote_err = market_data.validate_quote_for_buy(buy_quote)
        if quote_err is not None:
            trade_log.log_trade(
                ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                predicted_pct_change=signal["predicted_pct_change"],
                current_price=signal["current_price"], predicted_price=signal["predicted_price"],
                status="BLOCKED", message=quote_err,
            )
            if verbose:
                print(f"BLOCKED: {quote_err}")
            return {"executed": False, "reason": quote_err, "signal": signal}
        buy_target_ccy = portfolio_analytics.verified_quote_currency(buy_quote)
        exec_price = float(buy_quote.price)
        price_note = market_data.fill_basis(buy_quote)[1]

    # Paper orders run from the daily-cap check through the audit row as ONE critical section under the
    # paper portfolio lock, so concurrent paper orders (classic /trade route, CLI) cannot both pass the checks
    # against the same state. Live orders are not serialised here: that would hold a lock across a broker
    # network call (see the concurrency design report).
    txn = broker.transaction() if isinstance(broker, PaperBroker) else contextlib.nullcontext()
    with txn:
        # --- risk checks (daily limit + position sizing) ---
        try:
            risk_manager.check_daily_trade_limit()
            if isinstance(broker, PaperBroker) and signal["action"] == "BUY":
                import portfolio_analytics
                conflict = portfolio_analytics.paper_buy_currency_conflict(
                    ticker, buy_target_yahoo, buy_target_ccy, broker.state["holdings"], buy_held_quotes,
                )
                if conflict is not None:
                    raise risk_manager.RiskLimitError(conflict[1])
            available_capital = capital_override if capital_override is not None else broker.get_available_capital()
            held_quantity = broker.get_position(ticker)

            if signal["action"] == "BUY":
                if quantity_override is not None:
                    quantity = quantity_override
                else:
                    quantity = risk_manager.compute_order_quantity(available_capital, exec_price)
                    if mode == "paper":          # leave room for the trading cost
                        quantity = min(quantity, int(available_capital // (
                            exec_price * (1 + config.PAPER_TRANSACTION_COST_PCT / 100))))

                # Optional daily-loss and exposure limits (both 0 = off by default).
                if mode == "paper" and quantity > 0:
                    risk_manager.check_paper_buy_limits(broker, buy_target_yahoo, exec_price, quantity, buy_held_quotes)
                elif config.MAX_PORTFOLIO_EXPOSURE_PCT > 0 and quantity > 0:
                    # shortcut: a live total counts cash and this position only (no other holdings are fetched), so it can
                    # refuse too early but never too late.
                    existing_position_value = held_quantity * exec_price
                    total_portfolio_value = available_capital + existing_position_value
                    risk_manager.check_portfolio_exposure(
                        proposed_order_value=quantity * exec_price,
                        existing_position_value=existing_position_value,
                        total_portfolio_value=total_portfolio_value,
                    )
            else:  # SELL -- sized against what's actually held, never against capital
                quantity = risk_manager.compute_sell_quantity(
                    held_quantity, exec_price, requested_quantity=quantity_override,
                )

            if quantity <= 0:
                if signal["action"] == "SELL":
                    reason = (f"No position to sell (0 shares of {ticker} held)." if held_quantity <= 0
                               else "Computed sell quantity is 0.")
                else:
                    reason = (f"Computed order quantity is 0 (available capital {available_capital:.2f} "
                               f"too low relative to price {exec_price:.2f} and risk limits).")
                raise risk_manager.RiskLimitError(reason)

            risk_manager.validate_order(quantity, exec_price, available_capital,
                                         action=signal["action"], held_quantity=held_quantity)

        except (risk_manager.RiskLimitError, RuntimeError) as e:
            trade_log.log_trade(
                ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                predicted_pct_change=signal["predicted_pct_change"],
                current_price=exec_price, predicted_price=signal["predicted_price"],
                status="BLOCKED", message=str(e),
            )
            if verbose:
                print(f"BLOCKED: {e}")
            return {"executed": False, "reason": str(e), "signal": signal}

        # --- duplicate-order protection (LIVE only) ---
        # Checked after sizing (so the comparison is against the exact quantity
        # that would be submitted) and before the confirmation prompt, so a
        # double-submit is refused rather than asking the user to confirm an
        # order that should not be placed at all.
        if mode == "live":
            # A key the ledger already knows is a retry: skip straight to admission, which replays its
            # recorded outcome (or refuses a different order) instead of reporting a generic duplicate.
            try:
                key_known = order_ledger.get(live_key) is not None
            except order_ledger.LedgerError:
                key_known = False                       # admission below fails closed with the reason
            recent = None if key_known else trade_log.find_recent_duplicate(
                ticker=ticker, action=signal["action"], quantity=quantity, mode=mode,
            )
            if recent is not None:
                reason = (
                    f"Duplicate order blocked: an identical live {signal['action']} of "
                    f"{quantity} {ticker} was already executed at {recent['timestamp']} "
                    f"(within the {config.DUPLICATE_ORDER_WINDOW_SECONDS}s duplicate window). "
                    f"Set DUPLICATE_ORDER_WINDOW_SECONDS=0 in .env if you genuinely intend "
                    f"to place repeated identical orders."
                )
                trade_log.log_trade(
                    ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                    predicted_pct_change=signal["predicted_pct_change"],
                    current_price=exec_price, predicted_price=signal["predicted_price"],
                    quantity=quantity, order_value=quantity * exec_price,
                    status="BLOCKED", message=reason,
                )
                if verbose:
                    print(f"BLOCKED: {reason}")
                return {"executed": False, "reason": reason, "signal": signal}

        order_value = quantity * exec_price
        if verbose:
            print(f"Proposed order: {signal['action']} {quantity} x {ticker} "
                  f"@ ~{exec_price:.2f} (value ~{order_value:.2f}) via {broker_name} ({mode})")

        # --- confirmation gate for live orders ---
        if mode == "live" and not auto_confirm:
            typed = input(f"Type '{CONFIRMATION_PHRASE}' to submit this REAL order, anything else to cancel: ").strip()
            if typed != CONFIRMATION_PHRASE:
                trade_log.log_trade(
                    ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                    predicted_pct_change=signal["predicted_pct_change"],
                    current_price=exec_price, predicted_price=signal["predicted_price"],
                    quantity=quantity, order_value=order_value,
                    status="CANCELLED", message="User did not confirm.",
                )
                if verbose:
                    print("Order cancelled -- confirmation phrase did not match.")
                return {"executed": False, "reason": "Not confirmed by user.", "signal": signal}

        if mode == "live":
            return _submit_live(broker, broker_name, ticker, signal, quantity, order_value, live_key, verbose)

        # --- execute ---
        # This call is wrapped even though the broker classes already normalize
        # their own network errors into clean {"status": "ERROR", ...} dicts --
        # this is the last line of defense so that ANY unexpected exception here
        # (a bug, a broker implementation that doesn't follow the contract, etc.)
        # still results in a logged audit entry instead of silently vanishing
        # with no record that an order was ever attempted.
        try:
            result = broker.place_order(ticker, signal["action"], quantity, price=exec_price)
        except Exception as e:
            trade_log.log_trade(
                ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                predicted_pct_change=signal["predicted_pct_change"],
                current_price=exec_price, predicted_price=signal["predicted_price"],
                quantity=quantity, order_value=order_value,
                status="ERROR", message=f"Unexpected error placing order: {e}",
            )
            if verbose:
                print(f"ERROR placing order: {e}")
            return {"executed": False, "reason": f"Unexpected error placing order: {e}", "signal": signal}

        if result["status"] == "FILLED" and price_note:
            result["message"] += " " + price_note
        audit_log_error = None
        try:
            trade_log.log_trade(
                ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
                predicted_pct_change=signal["predicted_pct_change"],
                current_price=exec_price, predicted_price=signal["predicted_price"],
                quantity=quantity, order_value=result.get("cash_moved", order_value),
                status=result["status"], broker_order_id=result["broker_order_id"], message=result["message"],
            )
        except (OSError, ValueError) as e:
            # The order already went through: report its real outcome (never "failed", which invites a
            # double-executing retry) and say plainly that the audit row is missing.
            audit_log_error = f"Order outcome could not be written to the audit log: {type(e).__name__}: {e}"
            if verbose:
                print(f"WARNING: {audit_log_error}")
        if verbose:
            print(result["message"])

        outcome = {
            "executed": result["status"] in ("FILLED", "OPEN"),
            "reason": result["message"],
            "signal": signal,
            "quantity": quantity,
            "order_value": order_value,
            "broker_result": result,
        }
        if audit_log_error:
            outcome["audit_log_error"] = audit_log_error
        return outcome


# ---------------------------------------------------------------------------------------------------------------
# Live submission: atomic admission -> one broker call -> explicit outcome
# ---------------------------------------------------------------------------------------------------------------
_ACK_STATUSES = ("FILLED", "OPEN")


def classify_live_result(result: dict) -> str:
    """Maps a broker result to an order_ledger state. Anything not provably safe is UNKNOWN.

    Brokers report `submission` ("accepted" / "rejected" / "not_sent" / "unknown"). A result without it
    (an older or third-party broker) is ACKNOWLEDGED only for FILLED/OPEN, REJECTED only for an explicit
    REJECTED, and otherwise UNKNOWN: an unexplained ERROR from a live broker may follow a sent order.
    """
    status = str(result.get("status", "")).upper()
    submission = result.get("submission")
    if status in _ACK_STATUSES or submission == "accepted":
        return order_ledger.ACKNOWLEDGED
    if submission == "not_sent":
        return order_ledger.NOT_SUBMITTED
    if submission == "rejected" or (submission is None and status == "REJECTED"):
        return order_ledger.REJECTED
    return order_ledger.UNKNOWN


def _submit_live(broker, broker_name: str, ticker: str, signal: dict, quantity: int, order_value: float,
                 key: str, verbose: bool) -> dict:
    mode = "live"
    base = {"signal": signal, "quantity": quantity, "order_value": order_value, "idempotency_key": key}

    def audit(status: str, message: str, broker_order_id: str = ""):
        trade_log.log_trade(
            ticker=ticker, action=signal["action"], mode=mode, broker=broker_name,
            predicted_pct_change=signal["predicted_pct_change"],
            current_price=signal["current_price"], predicted_price=signal["predicted_price"],
            quantity=quantity, order_value=order_value,
            status=status, broker_order_id=broker_order_id, message=message,
        )

    def admission_checks(pending_today: int):
        # Re-checked INSIDE the ledger's critical section: the earlier checks ran before the broker-capital
        # lookup and the confirmation prompt, so a concurrent order may have been admitted since.
        trades = trade_log.count_trades_today() + pending_today
        if trades >= config.MAX_TRADES_PER_DAY:
            return (f"Daily trade limit reached ({trades}/{config.MAX_TRADES_PER_DAY} trades today, including "
                    f"orders still being submitted). Raise MAX_TRADES_PER_DAY in .env if this is intentional.")
        recent = trade_log.find_recent_duplicate(ticker=ticker, action=signal["action"], quantity=quantity,
                                                 mode=mode)
        if recent is not None:
            return (f"Duplicate order blocked: an identical live {signal['action']} of {quantity} {ticker} was "
                    f"already executed at {recent['timestamp']} (within the "
                    f"{config.DUPLICATE_ORDER_WINDOW_SECONDS}s duplicate window).")
        return None

    intent = {"mode": mode, "broker": broker_name, "ticker": ticker, "action": signal["action"],
              "quantity": quantity, "reference_price": signal["current_price"]}
    try:
        admission = order_ledger.admit(key, intent, extra_check=admission_checks)
    except (order_ledger.LedgerError, ValueError) as e:
        reason = f"Live order NOT submitted (nothing was sent to the broker): {e}"
        audit("BLOCKED", reason)
        if verbose:
            print(f"BLOCKED: {reason}")
        return {**base, "executed": False, "reason": reason, "order_state": order_ledger.NOT_SUBMITTED}

    if not admission.admitted:
        rec = admission.record
        same_key = (rec is not None and rec["key"] == key
                    and admission.code in (order_ledger.REPLAY, order_ledger.IN_PROGRESS))
        state = rec["effective_state"] if same_key else order_ledger.NOT_SUBMITTED
        reason = admission.message
        if state == order_ledger.UNKNOWN:
            reason += (" The earlier submission MAY HAVE BEEN EXECUTED: check your broker account and resolve "
                       f"it with `python -m trading.order_ledger resolve {key} ACKNOWLEDGED|REJECTED`.")
        audit("BLOCKED", reason)
        if verbose:
            print(f"BLOCKED: {reason}")
        out = {**base, "executed": same_key and state == order_ledger.ACKNOWLEDGED, "reason": reason,
               "order_state": state}
        if same_key and admission.code == order_ledger.REPLAY:
            out["replayed"] = True
            out["broker_result"] = {"status": rec["broker_status"], "broker_order_id": rec["broker_order_id"],
                                    "message": rec["message"]}
        if state == order_ledger.UNKNOWN:
            out["outcome_unknown"] = True
        return out

    # --- the one broker call; no lock is held here ---
    try:
        result = broker.place_order(ticker, signal["action"], quantity, price=signal["current_price"])
        if not isinstance(result, dict):
            raise TypeError(f"broker returned {type(result).__name__}, not a result dict")
    except Exception as e:  # noqa: BLE001 -- a live call that raised may still have reached the broker
        result = {"status": "ERROR", "broker_order_id": "", "submission": "unknown",
                  "message": f"Unexpected error placing order: {security.safe_exception_text(e)}"}
    state = classify_live_result(result)
    broker_message = str(result.get("message", ""))
    broker_order_id = str(result.get("broker_order_id") or "")

    if state == order_ledger.ACKNOWLEDGED:
        status = str(result.get("status", "")).upper()
        log_status = status if status in _ACK_STATUSES else "OPEN"
        reason = broker_message
    elif state == order_ledger.REJECTED:
        log_status, reason = "REJECTED", f"Order REJECTED by the broker (not executed): {broker_message}"
    elif state == order_ledger.NOT_SUBMITTED:
        log_status = str(result.get("status") or "ERROR").upper()
        reason = f"Order NOT submitted (nothing reached the broker): {broker_message}"
    else:
        log_status = "UNKNOWN"
        reason = (f"OUTCOME UNKNOWN -- the order may have been executed. Do NOT retry: check your broker account, "
                  f"then record the result with `python -m trading.order_ledger resolve {key} "
                  f"ACKNOWLEDGED|REJECTED`. Identical orders are blocked until then. Broker said: {broker_message}")

    # Audit row first, then the ledger: between the two, a concurrent daily-cap check over-counts (safe) and
    # never under-counts.
    audit_log_error = None
    try:
        audit(log_status, reason, broker_order_id)
    except (OSError, ValueError) as e:
        audit_log_error = f"Order outcome could not be written to the audit log: {type(e).__name__}: {e}"
        if verbose:
            print(f"WARNING: {audit_log_error}")
    ledger_warning = None
    try:
        order_ledger.record_outcome(key, state, broker_status=str(result.get("status", "")),
                                    broker_order_id=broker_order_id, message=broker_message)
    except order_ledger.LedgerError as e:
        ledger_warning = (f"The outcome could not be saved to the live-order ledger ({e}). The order stays "
                          f"recorded as in progress, so it will be treated as UNRESOLVED and identical orders "
                          f"stay blocked until it is resolved.")
        if verbose:
            print(f"WARNING: {ledger_warning}")
    if verbose:
        print(reason)

    outcome = {**base, "executed": state == order_ledger.ACKNOWLEDGED, "reason": reason, "broker_result": result,
               "order_state": state}
    if state == order_ledger.UNKNOWN:
        outcome["outcome_unknown"] = True
    if audit_log_error:
        outcome["audit_log_error"] = audit_log_error
    if ledger_warning:
        outcome["ledger_warning"] = ledger_warning
    return outcome
