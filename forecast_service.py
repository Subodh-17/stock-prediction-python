"""
forecast_service.py -- runs the (slow) forecast pipeline OFF the request thread.

  * Jobs run in a single background worker; the web request returns a job id immediately.
  * Identical requests share one job; a finished forecast is cached by (instrument, period, epochs,
    LAST COMPLETED BAR, model config). A quote refresh never touches this cache, so it never retrains.
  * The LSTM is reused from an auto-named checkpoint when compatible (pipeline enforces compatibility).
  * A bar for the current, still-open session is dropped before modelling (it is not a settled close).
  * Cancellation is cooperative: checked between stages (a running Keras fit is not interrupted).
"""
from __future__ import annotations

import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Callable, Dict, Optional

import numpy as np

import config
import market_data
import perf
import security

_EXEC = ThreadPoolExecutor(max_workers=1, thread_name_prefix="forecast")
_lock = threading.RLock()     # re-entrant: check-and-register must be ONE atomic section (see submit_forecast)
JOBS: "OrderedDict[str, dict]" = OrderedDict()
_RESULTS: "OrderedDict[str, dict]" = OrderedDict()      # cache_key -> {"payload", "frame", "df", "at"}
_ACTIVE_BY_KEY: Dict[str, str] = {}
_MAX_JOBS, _MAX_RESULTS = 60, 8


class Cancelled(Exception):
    pass


def _safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", s)[:40]


from market_session import drop_partial_bar   # noqa: E402,F401  (re-exported: V17/V18 callers use forecast_service.drop_partial_bar)


def _new_job(kind, key) -> dict:
    job = {"id": uuid.uuid4().hex[:24], "kind": kind, "key": key, "status": "queued", "stage": "queued",
           "created": time.time(), "started": None, "finished": None, "error": None, "cancel": False,
           "result_key": None, "timings": {}, "_event": threading.Event()}
    with _lock:
        JOBS[job["id"]] = job
        while len(JOBS) > _MAX_JOBS:
            # Evict the oldest FINISHED job first, so frequent short jobs (screener scans) can never push out a forecast
            # that is still queued or running and being polled. Only if every job is active does the oldest go.
            victim = next((k for k, j in JOBS.items() if j["status"] not in ("queued", "running")), None)
            JOBS.pop(victim if victim is not None else next(iter(JOBS)))
    return job


def public_job(job: dict) -> dict:
    with _lock:
        out = {k: v for k, v in job.items() if k not in ("cancel", "timings") and not k.startswith("_")}
        out["timings"] = dict(job.get("timings") or {})
        out["cancel_requested"] = bool(job.get("cancel"))
        status = job.get("status")
        started = job.get("started")
        finished = job.get("finished")
    if started:
        out["elapsed_seconds"] = round((finished or time.time()) - started, 1)
    # A running job past the limit is REPORTED as timed out so a UI never polls forever. The worker thread cannot be
    # killed mid-fit; if it later finishes, its result is simply never claimed by this request flow.
    if status == "running" and started and time.time() - started > config.JOB_TIMEOUT_SECONDS:
        out["status"], out["timed_out"] = "timeout", True
    return out


def get_job(job_id: str) -> Optional[dict]:
    with _lock:
        return JOBS.get(job_id)


def recent_jobs(limit: int = 10) -> list:
    """Thread-safe snapshot of the most recent jobs for status/health endpoints."""
    with _lock:
        items = list(JOBS.values())[-limit:] if limit > 0 else list(JOBS.values())
    return [public_job(j) for j in items]


import logging_utils
_log = logging_utils.get_logger("forecast_service")    # namespaced: the project's redaction filter applies, incl. tracebacks


def _safe_error_text(e: BaseException) -> str:
    """User-visible failure text. Only exception types whose messages are written to be shown to users are passed
    through (still secret-redacted and bounded); anything else becomes a generic message, with the traceback going
    to the server log only (it could contain file paths or fragments of upstream responses)."""
    safe = [ValueError, LookupError, market_data.ProviderError, market_data.RateLimited, market_data.InvalidSymbol]
    for modname, clsname in (("data_loader", "InsufficientDataError"), ("data_sources.base", "DataSourceError"),
                             ("ensemble", "AllModelsFailedError")):
        try:
            safe.append(getattr(__import__(modname, fromlist=[clsname]), clsname))
        except (ImportError, AttributeError):
            pass
    if isinstance(e, tuple(safe)):
        return security.redact(f"{e}")[:400]
    return "An unexpected error occurred. Details are in the server log."


class TaskError(Exception):
    """A failure whose message is written to be shown to the user as-is (already safe, no internals)."""
    def __init__(self, message: str, http_status: int = 500, code: str = None):
        super().__init__(message)
        self.user_message, self.http_status, self.code = message, http_status, code


def submit_task(kind: str, key: str, fn: Callable, executor: Optional[ThreadPoolExecutor] = None) -> dict:
    """Run `fn(job)` on the background worker (or on `executor`, e.g. the screener's own worker, so short scans never
    queue behind a model fit). Identical in-flight `key`s share one job (no duplicates). The return
    value of fn becomes job['result_key']. A failed job NEVER exposes a previous result."""
    with _lock:
        running = _ACTIVE_BY_KEY.get(key)
        if running and JOBS.get(running, {}).get("status") in ("queued", "running"):
            return JOBS[running]
        job = _new_job(kind, key)
        _ACTIVE_BY_KEY[key] = job["id"]
    (executor or _EXEC).submit(_task_worker, job, key, fn)
    return job


def _task_worker(job, key, fn):
    try:
        with _lock:
            if job["cancel"] or job["status"] == "cancelled":
                raise Cancelled()
            job["status"], job["started"], job["stage"] = "running", time.time(), "running"
        result_key = fn(job)
        with _lock:
            job["result_key"] = result_key
            job["status"], job["stage"] = "done", "done"
    except Cancelled:
        with _lock:
            job["status"] = "cancelled"
            if job.get("stage") in ("queued", "running", None):
                job["stage"] = "cancelled"
    except TaskError as e:
        with _lock:
            job["status"], job["stage"], job["error"], job["http_status"] = "failed", "failed", security.redact(e.user_message)[:400], e.http_status
            job["error_code"] = e.code
    except Exception as e:  # noqa: BLE001
        with _lock:
            job["status"], job["stage"], job["http_status"] = "failed", "failed", 500
            job["error"] = _safe_error_text(e)
        _log.error("task %s failed: %s", job["id"], security.redact(f"{type(e).__name__}: {e}"), exc_info=True)
    finally:
        with _lock:
            job["finished"] = job.get("finished") or time.time()
            if _ACTIVE_BY_KEY.get(key) == job["id"]:
                _ACTIVE_BY_KEY.pop(key, None)
            ev = job.get("_event")
        if ev is not None:
            ev.set()


def wait_for(job: dict, seconds: float) -> bool:
    """True if the job reached a terminal state within `seconds` (bounded; never waits indefinitely)."""
    ev = job.get("_event")
    if ev is not None:
        ev.wait(max(0.0, seconds))
    with _lock:
        return job["status"] in ("done", "failed", "cancelled")


def cancel_job(job_id: str) -> bool:
    with _lock:
        job = JOBS.get(job_id)
        if not job or job["status"] in ("done", "failed", "cancelled"):
            return False
        job["cancel"] = True
        if job["status"] == "queued":
            job["status"], job["stage"], job["finished"] = "cancelled", "cancelled before start", time.time()
            if _ACTIVE_BY_KEY.get(job.get("key")) == job["id"]:
                _ACTIVE_BY_KEY.pop(job.get("key"), None)
            ev = job.get("_event")
        else:
            ev = None
    if ev is not None:
        ev.set()
    return True


def cache_key(inst, period, epochs, last_bar, walk_forward=False) -> str:
    return "|".join([inst.key, period, str(epochs), last_bar, "wf" if walk_forward else "nowf", str(config.LOOKBACK_WINDOW),
                     config.LSTM_PREDICTION_TARGET, str(config.TRAIN_TEST_SPLIT)])


def submit_forecast(raw_symbol: str, period: str = "2y", epochs: Optional[int] = None,
                    svc: Optional[market_data.MarketDataService] = None, run: Optional[Callable] = None,
                    walk_forward: bool = False) -> dict:
    """Returns a job dict. Cheap checks happen here; the heavy work is queued."""
    if not isinstance(raw_symbol, str):
        raise market_data.InvalidSymbol("Symbol must be a string.")
    if not isinstance(period, str) or not period.strip():
        raise ValueError("period must be a non-empty string.")
    svc = svc or market_data.get_service()
    inst = market_data.resolve_instrument(raw_symbol)
    epochs = config.parse_lstm_epochs(epochs, default=config.LSTM_EPOCHS, max_epochs=200)
    hist = svc.get_history(raw_symbol, period)           # cached; also tells us the last bar (cache key)
    last_bar = hist["last_bar"]
    key = cache_key(inst, period, epochs, last_bar, walk_forward)
    with _lock:      # cache lookup, in-flight lookup and registration are ONE atomic section: no duplicate jobs
        hit = _RESULTS.get(key)
        if hit and time.time() - hit["at"] < config.FORECAST_CACHE_TTL_SECONDS:
            job = {"id": uuid.uuid4().hex[:24], "kind": "forecast", "key": key, "status": "done", "stage": "cache hit",
                   "created": time.time(), "started": time.time(), "finished": time.time(), "error": None,
                   "cancel": False, "result_key": key, "timings": {"cached": True}}
            JOBS[job["id"]] = job
            while len(JOBS) > _MAX_JOBS:
                JOBS.popitem(last=False)
            return job
        running = _ACTIVE_BY_KEY.get(key)
        if running and JOBS.get(running, {}).get("status") in ("queued", "running"):
            return JOBS[running]
        job = _new_job("forecast", key)
        _ACTIVE_BY_KEY[key] = job["id"]
    _EXEC.submit(_worker, job, raw_symbol, inst, period, epochs, key, svc, run or _run_pipeline_and_evaluate, walk_forward)
    return job


def _worker(job, raw_symbol, inst, period, epochs, key, svc, run, walk_forward=False):
    try:
        with _lock:
            if job["cancel"] or job["status"] == "cancelled":
                raise Cancelled()
            job["status"], job["started"] = "running", time.time()
        _t_job = time.perf_counter()
        payload, stash = run(job, raw_symbol, inst, period, epochs, svc, walk_forward)
        perf.record("forecast.job_total", (time.perf_counter() - _t_job) * 1000)
        with _lock:
            _RESULTS[key] = {"payload": payload, "at": time.time(), **stash}
            while len(_RESULTS) > _MAX_RESULTS:
                _RESULTS.popitem(last=False)
            job["result_key"], job["status"], job["stage"] = key, "done", "done"
    except Cancelled:
        with _lock:
            job["status"] = "cancelled"
            if job.get("stage") in ("queued", "running", None) or not job.get("stage"):
                job["stage"] = "cancelled"
    except Exception as e:  # noqa: BLE001
        with _lock:
            job["status"], job["stage"] = "failed", "failed"
            job["error"] = _safe_error_text(e)
        _log.error("forecast job %s failed: %s", job["id"], security.redact(f"{type(e).__name__}: {e}"), exc_info=True)
    finally:
        with _lock:
            job["finished"] = job.get("finished") or time.time()
            if _ACTIVE_BY_KEY.get(key) == job["id"]:
                _ACTIVE_BY_KEY.pop(key, None)
            ev = job.get("_event")
        if ev is not None:
            ev.set()


def _stage(job, name):
    with _lock:
        if job["cancel"]:
            raise Cancelled()
        job["stage"] = name
        job["_t"] = time.perf_counter()


def _end(job, name):
    with _lock:
        job["timings"][name] = round((time.perf_counter() - job.get("_t", time.perf_counter())) * 1000, 1)


def _run_pipeline_and_evaluate(job, raw_symbol, inst, period, epochs, svc, walk_forward=False):
    import checkpoints as ck
    import ensemble
    import evaluation
    import pipeline
    import data_loader

    _stage(job, "loading history")
    hist = svc.get_history(raw_symbol, period)
    import pandas as pd
    df = pd.DataFrame(hist["bars"]).rename(columns={"t": "Date", "o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"})
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.set_index("Date")
    q = svc.get_quote(raw_symbol)
    df, dropped = drop_partial_bar(df, inst, q.session)
    data_loader.validate_sufficient_data(df)
    _end(job, "history")

    _stage(job, "training / loading models")
    ck_name = f"auto_{_safe_name(inst.key)}_{_safe_name(period)}_{config.LSTM_PREDICTION_TARGET}_{config.LOOKBACK_WINDOW}"
    result = pipeline.run_pipeline(ticker=inst.yahoo_symbol, period=period, epochs=epochs, skip_llm=True, verbose=False,
                                   checkpoint_name=ck_name, df=df, walk_forward=walk_forward)
    _end(job, "models")

    _stage(job, "evaluating")
    ev = evaluation.build_evaluation(result)
    frame = ev.pop("_frame")
    fe = result["final_ensemble"]
    cur = float(result["current_price"])
    interval = evaluation.conformal_interval(frame, "lr_lstm_ensemble", fe["final_predicted_price"], cur)
    _end(job, "evaluation")

    meta = result["run_metadata"]
    payload = {
        "instrument": inst.to_dict(), "generated_ts": datetime.now(timezone.utc).isoformat(),
        "as_of_bar": str(df.index[-1])[:10], "last_close": cur, "dropped_partial_bar": dropped,
        "horizon": "next trading day after the as-of bar",
        "target": {"lr": "next-day close (price level)", "lstm": f"next-day {config.LSTM_PREDICTION_TARGET}",
                   "evaluation": ev["target"], "adjustment": "split/dividend adjusted closes",
                   "currency": q.currency},
        "components": fe["component_predictions"], "weights_used": fe["weights_used"],
        "final_price": fe["final_predicted_price"], "pct_change": fe["predicted_pct_change"],
        "excluded_components": fe["excluded_components"], "model_label": ensemble.model_label(fe["weights_used"]),
        "interval": interval,
        "heuristic_confidence_legacy": {"label": result["confidence"]["confidence_label"],
                                        "note": "Legacy HEURISTIC from model agreement + RMSE. Not a probability; do not read it as accuracy."},
        "model_agreement": result["confidence"]["model_agreement"],
        "training": {"lstm_source": "reused checkpoint" if result["lstm_checkpoint"]["reused"] else "trained this run",
                     "checkpoint": ck_name, "lstm_training_data_ends": result["lstm_checkpoint"]["train_end"],
                     "first_evaluated_date": result["lstm_checkpoint"]["first_eval_date"],
                     "train_rows": (meta.get("data_shape") or {}).get("n_train_rows"),
                     "test_rows": (meta.get("data_shape") or {}).get("n_test_rows"),
                     "lookback": (meta.get("model_config") or {}).get("lookback_window"),
                     "train_test_split": (meta.get("model_config") or {}).get("train_test_split"),
                     "seed": meta.get("random_seed"),
                     "epochs": None if result["lstm_checkpoint"]["reused"] else epochs,
                     "data_first_bar": str(df.index[0])[:10], "data_last_bar": str(df.index[-1])[:10],
                     "run_metadata": meta},
        "data_quality": result["data_quality"], "data_provider": hist["provider"],
        "evaluation_summary": ev["conclusion"], "timings_ms": dict(job["timings"]),
        "calibrated_ensemble": result.get("calibrated_ensemble"),
        "disclaimer": "Statistical estimate from historical prices. Not advice; no claim of profitability or accuracy.",
        "evaluation": ev,
    }
    return payload, {"frame": frame, "df": df}


def get_result(key: str) -> Optional[dict]:
    if not isinstance(key, str):
        return None
    with _lock:
        return _RESULTS.get(key)


# ---------------------------------------------------------------------------
# Backtest on the SAME aligned out-of-sample frame the evaluation used
# ---------------------------------------------------------------------------
BACKTEST_MODELS = ("linear_regression", "lstm", "lr_lstm_ensemble")
BACKTEST_EXECUTIONS = ("close", "next_open")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_finite_float(
    params: dict,
    name: str,
    default: float,
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    min_exclusive: bool = False,
    max_exclusive: bool = False,
) -> float:
    raw = params[name] if name in params else default
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str, np.number)):
        raise ValueError(f"{name} must be a finite number.")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a finite number.")
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number.")
    if min_value is not None and (val <= min_value if min_exclusive else val < min_value):
        op = ">" if min_exclusive else ">="
        raise ValueError(f"{name} must be {op} {min_value}.")
    if max_value is not None and (val >= max_value if max_exclusive else val > max_value):
        op = "<" if max_exclusive else "<="
        raise ValueError(f"{name} must be {op} {max_value}.")
    return val


def _parse_iso_date(raw: object, name: str) -> Optional[str]:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not _ISO_DATE_RE.match(raw):
        raise ValueError(f"{name} must be a YYYY-MM-DD date.")
    try:
        date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date.")
    return raw


def _validate_backtest_params(key: str, params: dict) -> dict:
    if not isinstance(key, str):
        raise ValueError("key must be a string.")
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object.")
    model = params.get("model", "lr_lstm_ensemble")
    if not isinstance(model, str) or model not in BACKTEST_MODELS:
        raise ValueError(f"model must be one of {BACKTEST_MODELS}")
    execution = params.get("execution", "next_open")
    if not isinstance(execution, str) or execution not in BACKTEST_EXECUTIONS:
        raise ValueError(f"execution must be one of {BACKTEST_EXECUTIONS}")
    start = _parse_iso_date(params.get("start"), "start")
    end = _parse_iso_date(params.get("end"), "end")
    if start is not None and end is not None and start > end:
        raise ValueError("start date must not be after end date.")
    initial_capital = _parse_finite_float(
        params, "initial_capital", config.BACKTEST_INITIAL_CAPITAL,
        min_value=0.0, max_value=1e12, min_exclusive=True,
    )
    transaction_cost_pct = _parse_finite_float(
        params, "transaction_cost_pct", config.BACKTEST_TRANSACTION_COST_PCT,
        min_value=0.0, max_value=100.0, max_exclusive=True,
    )
    slippage_bps = _parse_finite_float(
        params, "slippage_bps", 2.0,
        min_value=0.0, max_value=10000.0, max_exclusive=True,
    )
    buy_threshold_pct = _parse_finite_float(
        params, "buy_threshold_pct", config.BUY_THRESHOLD_PCT,
        min_value=-100.0, max_value=1000.0, min_exclusive=True,
    )
    sell_threshold_pct = _parse_finite_float(
        params, "sell_threshold_pct", config.SELL_THRESHOLD_PCT,
        min_value=-100.0, max_value=1000.0, min_exclusive=True,
    )
    if sell_threshold_pct >= buy_threshold_pct:
        raise ValueError("sell_threshold_pct must be strictly less than buy_threshold_pct.")
    position_size_pct = _parse_finite_float(
        params, "position_size_pct", 1.0,
        min_value=0.0, max_value=100.0, min_exclusive=True,
    )
    return {
        "model": model,
        "execution": execution,
        "start": start,
        "end": end,
        "initial_capital": initial_capital,
        "transaction_cost_pct": transaction_cost_pct,
        "slippage_bps": slippage_bps,
        "buy_threshold_pct": buy_threshold_pct,
        "sell_threshold_pct": sell_threshold_pct,
        "position_size_pct": position_size_pct,
    }


def run_backtest_job(key: str, params: dict) -> dict:
    import backtest as bt
    cfg = _validate_backtest_params(key, params)
    stash = get_result(key)
    if not stash:
        raise LookupError("No forecast result for this key. Run a forecast first.")
    model = cfg["model"]
    f, df = stash["frame"], stash["df"]
    start, end = cfg["start"], cfg["end"]
    sub = f
    if start:
        sub = sub[sub.index >= start]
    if end:
        sub = sub[sub.index <= end]
    if len(sub) < 5:
        raise ValueError("Fewer than 5 out-of-sample days in the selected range.")
    # The backtest's day i uses base[i] = close[i-1]: prepend the day before the first test date so day 0 is a true close.
    first_i = df.index.get_loc(__import__("pandas").Timestamp(sub.index[0]))
    if not isinstance(first_i, (int, np.integer)) or int(first_i) <= 0:
        raise ValueError("Insufficient prior close history for backtest window.")
    pre_date = str(df.index[first_i - 1])[:10]
    pre_close = float(df["Close"].iloc[first_i - 1])
    dates = [pre_date] + list(sub.index)
    actual = [pre_close] + list(sub["actual"])
    pred = [pre_close] + list(sub[model])
    opens = [float("nan")] + [float(df["Open"].loc[__import__("pandas").Timestamp(d)]) for d in sub.index]
    _t_bt = time.perf_counter()
    res = bt.run_backtest(
        dates, actual, pred, strategy_name=model,
        initial_capital=cfg["initial_capital"],
        transaction_cost_pct=cfg["transaction_cost_pct"],
        buy_threshold_pct=cfg["buy_threshold_pct"],
        sell_threshold_pct=cfg["sell_threshold_pct"],
        position_size_pct=cfg["position_size_pct"],
        execution=cfg["execution"], open_prices=opens,
        slippage_bps=cfg["slippage_bps"])
    perf.record("backtest.run", (time.perf_counter() - _t_bt) * 1000)
    d = res.to_dict()
    d["window"] = {"start": dates[1], "end": dates[-1], "n_days": len(dates) - 1,
                   "note": "Held-out (out-of-sample) period of the models; the models never trained on these days."}
    d["caveats"] = ["Simulated execution; not a forecast of live results.",
                    "Adjusted prices; dividends are embedded in the adjusted series, taxes are not modelled.",
                    "Single instrument, long-only, whole-position entries/exits.",
                    "Strategy thresholds are user inputs; results from tuning them on this same window are in-sample."]
    return d


def warm_up() -> dict:
    """Pay the one-off cold-start cost (TensorFlow import + LSTM graph tracing) in the background at server start instead of
    inside the first user's forecast. Uses a tiny throw-away model on random numbers; nothing from it is ever stored or shown.
    Measured effect: see docs/V19_FINAL_AUDIT.md. Failure is harmless (the first forecast simply pays the cost)."""
    t0 = time.perf_counter()
    if not config.is_forecasting_enabled():
        return {"ok": False, "skipped": "forecasting_disabled_in_production", "ms": 0.0}
    try:
        import numpy as np
        import checkpoints, data_loader, evaluation, pipeline  # noqa: F401  (imports ARE the warm-up: pulls in TensorFlow)
        from models.lstm_model import LSTMPredictor
        m = LSTMPredictor(lookback=5, units=4)
        rng = np.random.default_rng(0)
        X, y = rng.random((24, 5, 1)), rng.random(24)
        m.train(X, y, epochs=1, verbose=0)
        m.model.predict(X[:2], verbose=0)
        ok = True
    except Exception as e:  # noqa: BLE001
        _log.warning("warm-up failed (harmless): %s", security.redact(f"{type(e).__name__}: {e}"))
        ok = False
    ms = (time.perf_counter() - t0) * 1000
    perf.record("warmup.total", ms)
    return {"ok": ok, "ms": round(ms, 1)}
