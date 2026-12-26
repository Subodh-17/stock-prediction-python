"""
data_sources/yfinance_source.py
----------------------------------
Global stock coverage (US, and most international exchanges including NSE/BSE
via .NS / .BO ticker suffixes) via Yahoo Finance. No API key required -- this
is the default, zero-setup source.

Reliability notes:
  - A short retry loop with exponential backoff handles transient network
    hiccups and Yahoo Finance rate-limiting (HTTP 429 or connection resets),
    which are common enough with yfinance's unofficial API to be worth
    absorbing automatically rather than failing a whole pipeline run.
  - A genuinely EMPTY result (ticker doesn't exist / delisted) is NOT
    retried -- that's a real answer, not a transient failure, and retrying
    it would just waste time before producing the same correct error.
  - yf.download() is not used: it hides rate limits and timeouts in an empty
    result, which looks exactly like an unknown ticker. SymbolNotFound is
    raised only when Yahoo itself says it does not know the symbol.
  - An explicit request timeout is set (config.DATA_FETCH_TIMEOUT_SECONDS)
    so a hung connection can't block the pipeline indefinitely.
"""

import time

import pandas as pd

import config
from .base import standardize_dataframe, DataSourceError, SymbolNotFound

# Substrings that indicate a rate-limit / transient-server response worth
# retrying, as seen in yfinance's underlying urllib3/requests exceptions
# (which don't expose a clean status-code attribute in all versions).
_RETRYABLE_HINTS = ("429", "too many requests", "rate limit", "timed out",
                     "timeout", "connection", "temporarily unavailable", "503", "502")


def _is_retryable(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(hint in msg for hint in _RETRYABLE_HINTS)


def fetch(ticker: str, period: str = "2y", interval: str = "1d",
          max_retries: int = None, timeout: float = None, keep_tz: bool = False) -> pd.DataFrame:
    import yfinance as yf
    from yfinance.exceptions import YFTickerMissingError, YFTzMissingError

    max_retries = config.DATA_FETCH_MAX_RETRIES if max_retries is None else max_retries
    timeout = config.DATA_FETCH_TIMEOUT_SECONDS if timeout is None else timeout

    no_data = (f"yfinance returned no data for '{ticker}'. Check the symbol "
               f"(Indian stocks need a .NS or .BO suffix, e.g. 'RELIANCE.NS').")
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            df = yf.Ticker(ticker).history(period=period, interval=interval, actions=False,
                                            auto_adjust=True, timeout=timeout, raise_errors=True)

            if df is None or df.empty:
                # Not a transient problem -- don't retry, just report clearly.
                raise DataSourceError(no_data)
            # Only intraday bars need the exchange's zone; daily bars are plain dates.
            return standardize_dataframe(df, keep_tz=keep_tz and interval[-1] in "mh")

        except DataSourceError:
            raise  # empty-data case above -- already the right type, don't retry

        except YFTickerMissingError as e:
            if isinstance(e, YFTzMissingError):     # period="max" loses Yahoo's reason, so ask with a short period
                fetch(ticker, "5d", "1d", 0, timeout)
            known = "no data found" not in str(getattr(e, "yahoo_reason", None)).lower()
            raise (DataSourceError if known else SymbolNotFound)(no_data) from e

        except Exception as e:
            last_error = e
            if attempt < max_retries and _is_retryable(e):
                wait = config.DATA_FETCH_RETRY_BACKOFF_SECONDS * (2 ** attempt)
                time.sleep(wait)
                continue
            break

    raise DataSourceError(
        f"yfinance request for '{ticker}' failed after "
        f"{max_retries + 1} attempt(s): {last_error}"
    ) from last_error
