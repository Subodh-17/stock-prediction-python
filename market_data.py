"""
market_data.py
---------------
Quote + history layer with an EXPLICIT freshness policy.

Why this exists: the original data layer returned only a DataFrame of daily
bars. Nothing recorded which provider answered, when the last price was
actually produced, or whether it was real-time, delayed, or end-of-day, and
the pipeline treated the last historical close as "the current price" (which
the trade executor then used to price orders).

Rules enforced here:
  * "live" is only ever assigned when the provider is documented/entitled to
    supply real-time data AND the source timestamp is within
    config.LIVE_MAX_AGE_SECONDS. A recent *retrieval* time never implies freshness.
  * yfinance (an unofficial wrapper over Yahoo's endpoints) can NEVER be
    "live": Yahoo does not guarantee real-time data for personal-use access.
    It yields "delayed" (delay known) or "unverified" (delay unknown).
  * Falling back to a lower-freshness provider is recorded in the quote's
    `selection_trail` and `downgraded_from`; the UI must show it.
  * Nothing is fabricated: if no provider answers, the result is an
    "unavailable" Quote with the reasons.
"""
from __future__ import annotations

import logging
import random
import re
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

import config
import perf
import security

# ---------------------------------------------------------------------------
# Instruments
# ---------------------------------------------------------------------------
_SUFFIX_EXCHANGE = {
    ".NS": ("NSE", "Asia/Kolkata", "INR"), ".BO": ("BSE", "Asia/Kolkata", "INR"),
    ".L": ("LSE", "Europe/London", "GBP"), ".T": ("TSE", "Asia/Tokyo", "JPY"),
    ".HK": ("HKEX", "Asia/Hong_Kong", "HKD"), ".TO": ("TSX", "America/Toronto", "CAD"),
    ".AX": ("ASX", "Australia/Sydney", "AUD"), ".DE": ("XETRA", "Europe/Berlin", "EUR"),
    ".PA": ("EURONEXT-PA", "Europe/Paris", "EUR"), ".SI": ("SGX", "Asia/Singapore", "SGD"),
}
_SYMBOL_RE = re.compile(r"^\^?[A-Z0-9][A-Z0-9.\-&^=]{0,19}$")      # a leading ^ is Yahoo's index prefix (^GSPC, ^NSEI)
# Yahoo index symbols carry no exchange suffix, so the exchange (and therefore the session clock) is stated here. An index not
# listed stays US/UNSPECIFIED: correct for ^GSPC/^DJI/^IXIC/^VIX, and visibly "unspecified" for anything else.
_INDEX_EXCHANGE = {"^NSEI": "NSE", "^NSEBANK": "NSE", "^CNXIT": "NSE", "^BSESN": "BSE", "^FTSE": "LSE", "^N225": "TSE", "^HSI": "HKEX",
                   "^GDAXI": "XETRA", "^FCHI": "EURONEXT-PA", "^STI": "SGX", "^GSPTSE": "TSX", "^AXJO": "ASX"}
_EXCHANGE_META = {v[0]: (v[1], v[2]) for v in _SUFFIX_EXCHANGE.values()}


PERIOD_RE = re.compile(r"\d+(d|mo|y)|ytd|max")
PERIOD_HELP = "period must look like 30d, 6mo, 2y, ytd or max."


class InvalidSymbol(ValueError):
    pass


@dataclass(frozen=True)
class Instrument:
    """A listing, not just a ticker: the same ticker on two exchanges is two Instruments."""
    symbol: str          # bare trading symbol, e.g. "RELIANCE"
    exchange: str        # "NSE", "BSE", "LSE", ... or "US/UNSPECIFIED" for a bare symbol
    yahoo_symbol: str    # what Yahoo needs, e.g. "RELIANCE.NS"
    timezone: str        # exchange timezone (IANA)
    currency_hint: Optional[str]

    @property
    def key(self) -> str:
        return f"{self.exchange}:{self.symbol}"

    def to_dict(self) -> dict:
        return {**asdict(self), "key": self.key}


def resolve_instrument(raw: str) -> Instrument:
    """
    Accepts "NSE:RELIANCE", "BSE:RELIANCE", "RELIANCE.NS", "VOD.L", "AAPL".
    A bare symbol is NOT guessed to be Indian; it stays "US/UNSPECIFIED" (what Yahoo
    resolves a bare symbol to) so NSE:TCS and a US "TCS" can never be conflated.
    """
    if not raw or not isinstance(raw, str):
        raise InvalidSymbol("A symbol is required.")
    text = raw.strip().upper().replace(" ", "")
    if ":" in text:
        exch, sym = text.split(":", 1)
        suffix = {"NSE": ".NS", "BSE": ".BO"}.get(exch)
        if suffix is None:
            raise InvalidSymbol(f"Unsupported exchange prefix '{exch}'. Use NSE:, BSE:, or a Yahoo suffix like VOD.L.")
        text = sym + suffix
    if not _SYMBOL_RE.match(text):
        raise InvalidSymbol("Symbol contains characters that are not valid in a ticker.")
    if text in _INDEX_EXCHANGE:
        exch = _INDEX_EXCHANGE[text]
        tz, cur = _EXCHANGE_META.get(exch, ("America/New_York", None))
        return Instrument(text, exch, text, tz, cur)
    for suffix, (exch, tz, cur) in _SUFFIX_EXCHANGE.items():
        if text.endswith(suffix):
            return Instrument(text[: -len(suffix)], exch, text, tz, cur)
    return Instrument(text, "US/UNSPECIFIED", text, "America/New_York", None)


# ---------------------------------------------------------------------------
# Quote model + freshness policy
# ---------------------------------------------------------------------------
FRESHNESS_LIVE = "live"
FRESHNESS_DELAYED = "delayed"
FRESHNESS_EOD = "end_of_day"
FRESHNESS_HISTORICAL = "historical"
FRESHNESS_STALE = "stale"
FRESHNESS_UNVERIFIED = "unverified"
FRESHNESS_UNAVAILABLE = "unavailable"


@dataclass
class Quote:
    provider: str
    symbol: str
    exchange: str
    currency: Optional[str] = None
    price: Optional[float] = None
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    prev_close: Optional[float] = None
    volume: Optional[float] = None
    source_ts: Optional[str] = None        # when the PROVIDER says the price was produced (UTC ISO)
    provider_ts: Optional[str] = None      # when the PROVIDER received/updated the feed (UTC ISO)
    exchange_ts: Optional[str] = None      # exchange observation time (UTC ISO)
    retrieved_ts: Optional[str] = None     # when THIS app received it (UTC ISO)
    app_refresh_ts: Optional[str] = None   # when the workstation UI rendered it (UTC ISO)
    timezone: Optional[str] = None
    session: Optional[str] = None          # regular / pre / post / closed / None (unknown)
    data_type: str = "unknown"             # realtime | delayed | eod | unknown  (provider's own claim)
    delay_seconds: Optional[float] = None  # known exchange delay, if the provider reports it
    freshness: str = FRESHNESS_UNAVAILABLE
    age_seconds: Optional[float] = None
    is_stale: bool = False
    realtime_eligible: bool = False
    from_cache: bool = False
    cache_age_seconds: Optional[float] = None
    quality_flags: List[str] = field(default_factory=list)
    selection_trail: List[dict] = field(default_factory=list)
    provider_entitled_realtime: bool = False   # remembered so a CACHED quote is re-classified with the same rules
    downgraded_from: Optional[str] = None
    latency_ms: Optional[float] = None
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_ts(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and re.fullmatch(r"\s*\d{9,14}(\.\d+)?\s*", value):
        value = float(value)         # Upstox documents last_trade_time as epoch MILLISECONDS in a string
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        v = float(value)
        if v > 1e11:                 # > year 5138 in seconds => the value is in milliseconds
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def classify_freshness(*, price, source_ts, data_type: str, delay_seconds: Optional[float],
                       supplies_realtime: bool, session: Optional[str] = None,
                       now: Optional[datetime] = None) -> dict:
    """
    The one place freshness is decided. Pure function -> unit-testable.
    Returns {freshness, age_seconds, is_stale, realtime_eligible, flags}.
    """
    now = now or datetime.now(timezone.utc)
    ts = _parse_ts(source_ts)
    flags: List[str] = []
    if price is None or not (price == price) or price <= 0:
        return {"freshness": FRESHNESS_UNAVAILABLE, "age_seconds": None, "is_stale": False,
                "realtime_eligible": False, "flags": ["no_valid_price"]}
    if ts is None:
        return {"freshness": FRESHNESS_UNVERIFIED, "age_seconds": None, "is_stale": False,
                "realtime_eligible": False, "flags": ["no_source_timestamp"]}
    age = (now - ts).total_seconds()
    if age < -60:
        flags.append("source_timestamp_in_future")
        return {"freshness": FRESHNESS_UNVERIFIED, "age_seconds": age, "is_stale": False,
                "realtime_eligible": False, "flags": flags}
    age = max(age, 0.0)

    # When the exchange session is closed (e.g. overnight or weekend), trades stop.
    # The last recorded quote represents the settled session close, not a failing/stale feed.
    is_market_closed = session in ("closed", "post")

    if data_type == "realtime" and supplies_realtime:
        if age <= config.LIVE_MAX_AGE_SECONDS:
            return {"freshness": FRESHNESS_LIVE, "age_seconds": age, "is_stale": False,
                    "realtime_eligible": True, "flags": flags}
        flags.append("realtime_provider_but_old_timestamp")
        return {"freshness": FRESHNESS_STALE, "age_seconds": age, "is_stale": True,
                "realtime_eligible": False, "flags": flags}
    if data_type == "delayed" or (delay_seconds is not None and delay_seconds > 0):
        limit = (delay_seconds or 0) + config.DELAYED_STALE_AFTER_SECONDS
        if is_market_closed and age <= 4 * 86400:
            flags.append("market_closed_last_close")
            return {"freshness": FRESHNESS_DELAYED, "age_seconds": age,
                    "is_stale": False, "realtime_eligible": False, "flags": flags}
        stale = age > limit
        if stale:
            flags.append("older_than_expected_delay")
        return {"freshness": FRESHNESS_STALE if stale else FRESHNESS_DELAYED, "age_seconds": age,
                "is_stale": stale, "realtime_eligible": False, "flags": flags}
    if data_type == "eod":
        stale = age > 4 * 86400  # covers a long weekend; beyond that something is wrong
        return {"freshness": FRESHNESS_STALE if stale else FRESHNESS_EOD, "age_seconds": age,
                "is_stale": stale, "realtime_eligible": False, "flags": flags}
    flags.append("provider_does_not_state_delay")
    return {"freshness": FRESHNESS_UNVERIFIED, "age_seconds": age, "is_stale": False,
            "realtime_eligible": False, "flags": flags}


_EXECUTABLE_FRESHNESS = {FRESHNESS_LIVE, FRESHNESS_DELAYED, FRESHNESS_EOD}


def validate_quote_for_buy(q: Optional[Quote], *, now: Optional[datetime] = None) -> Optional[str]:
    """Return None if *q* satisfies unified BUY freshness/timestamp policy, else a rejection message.

    Rejects:
      - unavailable quotes or invalid/non-positive prices
      - outage-fallback cached quotes (served_cached_during_outage)
      - stale quotes (is_stale or freshness == 'stale')
      - unknown freshness (anything other than live / delayed / end_of_day, or a source that does not state its delay)

    A quote whose source does not state its delay (Yahoo when its summary call is refused) must pass the same age
    limits as a delayed quote, counted from its source timestamp with no allowance for a delay.
      - missing or invalid/future source timestamps
      - quotes whose age now exceeds config.LIVE_MAX_AGE_SECONDS / DELAYED_STALE_AFTER_SECONDS / EOD limit
    """
    if q is None:
        return "No usable quote (unavailable); a BUY order requires a current verified quote."
    px = _num(getattr(q, "price", None))
    freshness = getattr(q, "freshness", None)
    if px is None or px <= 0 or freshness == FRESHNESS_UNAVAILABLE:
        err = f" {q.error}" if getattr(q, "error", None) else ""
        return f"No usable quote ({freshness or 'unavailable'}); a BUY order requires a current price.{err}"
    flags = getattr(q, "quality_flags", None) or ()
    if "served_cached_during_outage" in flags:
        err = f" {q.error}" if getattr(q, "error", None) else ""
        return f"No usable quote (cached during outage); a BUY order requires a live/delayed quote.{err}"
    if getattr(q, "is_stale", False) or freshness == FRESHNESS_STALE:
        return "No usable quote (stale); a BUY order requires a fresh quote within configured age limits."
    if freshness not in _EXECUTABLE_FRESHNESS and freshness != FRESHNESS_UNVERIFIED:
        return f"No usable quote (unknown freshness: {freshness!r}); a BUY order cannot proceed."
    raw_ts = getattr(q, "source_ts", None)
    if raw_ts is None or (isinstance(raw_ts, str) and not raw_ts.strip()):
        return "No usable quote (missing source timestamp); a BUY order cannot verify quote age."
    parsed_ts = _parse_ts(raw_ts)
    if parsed_ts is None:
        return "No usable quote (invalid source timestamp); a BUY order cannot verify quote age."
    check_now = now or datetime.now(timezone.utc)
    age = (check_now - parsed_ts).total_seconds()
    if age < -60:
        return "No usable quote (source timestamp is in the future); a BUY order cannot verify quote age."

    raw_dtype = getattr(q, "data_type", "unknown")
    if raw_dtype in ("realtime", "delayed", "eod"):
        eff_type = raw_dtype
    else:
        eff_type = {FRESHNESS_LIVE: "realtime", FRESHNESS_DELAYED: "delayed", FRESHNESS_EOD: "eod",
                    FRESHNESS_UNVERIFIED: "delayed"}[freshness]
    supplies_rt = bool(getattr(q, "provider_entitled_realtime", False)
                       or (eff_type == "realtime" and freshness == FRESHNESS_LIVE))
    cls = classify_freshness(
        price=px,
        source_ts=parsed_ts,
        data_type=eff_type,
        delay_seconds=getattr(q, "delay_seconds", None),
        supplies_realtime=supplies_rt,
        session=getattr(q, "session", None),
        now=check_now,
    )
    if cls["is_stale"] or cls["freshness"] not in _EXECUTABLE_FRESHNESS:
        return (f"No usable quote ({cls['freshness']}: age {int(max(age, 0))}s exceeds configured freshness "
                f"threshold); a BUY order requires a fresh quote.")
    return None


MARKET_CLOSED_NOTE = "The market is closed; a real order would wait for the next open and could get another price."


def fill_basis(q: Quote, *, now: Optional[datetime] = None) -> tuple:
    """("open" | "closed" | "unknown", a sentence for the user) for a simulated order filled at this quote's price.

    Exchange holidays are not in market_session's calendar, so a last price from an earlier day also means closed."""
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(q.timezone or "UTC")
    except Exception:  # noqa: BLE001 - an unknown zone name from the provider
        tz = timezone.utc
    ts = _parse_ts(q.source_ts)
    when = ""
    if ts is not None:
        ts = ts.astimezone(tz)
        # A daily bar carries a date, not the time of the price.
        when = f" of {ts:%d %b %Y}" if q.data_type == "eod" else f" of {ts:%d %b %Y, %H:%M} {tz}"
    price = f"Used the last price{when}."
    earlier_day = ts is not None and ts.date() < (now or datetime.now(timezone.utc)).astimezone(tz).date()
    if q.session in ("closed", "pre", "post") or earlier_day:
        return "closed", f"{price} {MARKET_CLOSED_NOTE}"
    if q.session == "regular":
        return "open", price
    return "unknown", f"{price} It is not known whether the market is open."


# ---------------------------------------------------------------------------
# Caching, request coalescing, retries
# ---------------------------------------------------------------------------
class RateLimited(Exception):
    def __init__(self, message="rate limited", retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderError(Exception):
    def __init__(self, message, retryable=False, kind="error"):
        super().__init__(message)
        self.retryable = retryable
        self.kind = kind


class TTLCache:
    """Bounded LRU cache with per-entry TTL. Keys must include everything that changes the value."""
    def __init__(self, maxsize=256):
        self._d: "OrderedDict[str, tuple]" = OrderedDict()
        self._lock = threading.Lock()
        self.maxsize = maxsize
        self.hits = 0
        self.misses = 0

    def get(self, key, allow_stale_for: float = 0.0):
        with self._lock:
            item = self._d.get(key)
            if item is None:
                self.misses += 1
                return None
            value, stored, ttl = item
            age = time.monotonic() - stored
            if age <= ttl or age <= ttl + allow_stale_for:
                self._d.move_to_end(key)
                self.hits += 1
                return value, age, age > ttl
            self.misses += 1
            return None

    def peek(self, key) -> bool:
        """True if `key` holds an unexpired value. Does not count as a hit/miss and does not change LRU order."""
        with self._lock:
            item = self._d.get(key)
            return item is not None and time.monotonic() - item[1] <= item[2]

    def set(self, key, value, ttl: float):
        with self._lock:
            self._d[key] = (value, time.monotonic(), ttl)
            self._d.move_to_end(key)
            while len(self._d) > self.maxsize:
                self._d.popitem(last=False)

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._d), "maxsize": self.maxsize, "hits": self.hits, "misses": self.misses}


class SingleFlight:
    """Concurrent identical calls share ONE upstream request."""
    def __init__(self):
        self._lock = threading.Lock()
        self._inflight: Dict[str, dict] = {}
        self.coalesced = 0

    def do(self, key: str, fn: Callable, *, wait_timeout: float = 120.0):
        with self._lock:
            slot = self._inflight.get(key)
            leader = slot is None
            if leader:
                slot = {"event": threading.Event(), "result": None, "error": None}
                self._inflight[key] = slot
            else:
                self.coalesced += 1
        if leader:
            try:
                slot["result"] = fn()
            except BaseException as e:  # noqa: BLE001 - re-raised to every waiter
                slot["error"] = e
            finally:
                with self._lock:
                    self._inflight.pop(key, None)
                slot["event"].set()
        else:
            if not slot["event"].wait(timeout=wait_timeout):
                raise ProviderError(
                    "Timed out waiting for concurrent market-data request.",
                    retryable=True, kind="timeout",
                )
        if slot["error"] is not None:
            raise slot["error"]
        return slot["result"]


def call_with_backoff(fn: Callable, *, retries: int = 2, base: float = 0.6, cap: float = 8.0,
                      sleep: Callable[[float], None] = time.sleep, rng: random.Random = random):
    """Bounded retries; exponential backoff with full jitter; honours Retry-After."""
    attempt = 0
    while True:
        try:
            return fn()
        except RateLimited as e:
            if attempt >= retries:
                raise
            delay = e.retry_after if e.retry_after is not None else base * (2 ** attempt)
            sleep(min(cap, delay) + rng.uniform(0, 0.25))
        except ProviderError as e:
            if not e.retryable or attempt >= retries:
                raise
            sleep(rng.uniform(0, min(cap, base * (2 ** attempt))))
        attempt += 1


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
class ProviderHealth:
    def __init__(self, name: str):
        self.name = name
        self.successes = 0
        self.failures = 0
        self.consecutive_failures = 0
        self.no_data_queries = 0
        self.last_success_ts: Optional[str] = None
        self.last_error: Optional[str] = None
        self.last_error_ts: Optional[str] = None
        self.last_no_data: Optional[str] = None
        self.last_no_data_ts: Optional[str] = None
        self.latencies_ms: deque = deque(maxlen=50)
        self.open_until: float = 0.0   # simple circuit breaker (monotonic)
        self._lock = threading.Lock()

    def ok(self, latency_ms: float):
        with self._lock:
            self.successes += 1
            self.consecutive_failures = 0
            self.last_success_ts = datetime.now(timezone.utc).isoformat()
            self.latencies_ms.append(latency_ms)

    def record_no_data(self, message: str):
        """Record an instrument-specific query returning no data (e.g. unknown symbol).
        Does NOT increment provider infrastructure failure counters or trip circuit breaker."""
        with self._lock:
            self.no_data_queries += 1
            self.last_no_data = security.redact(message)[:300]
            self.last_no_data_ts = datetime.now(timezone.utc).isoformat()

    def fail(self, message: str, cooldown: float = 0.0):
        with self._lock:
            self.failures += 1
            self.consecutive_failures += 1
            self.last_error = security.redact(message)[:300]
            self.last_error_ts = datetime.now(timezone.utc).isoformat()
            if self.consecutive_failures >= 3 or cooldown:
                self.open_until = time.monotonic() + (cooldown or min(60.0, 5.0 * self.consecutive_failures))

    @property
    def available(self) -> bool:
        return time.monotonic() >= self.open_until

    def snapshot(self) -> dict:
        with self._lock:
            lat = sorted(self.latencies_ms)
            return {
                "provider": self.name, "successes": self.successes, "failures": self.failures,
                "no_data_queries": self.no_data_queries,
                "consecutive_failures": self.consecutive_failures, "circuit_open": not self.available,
                "last_success_ts": self.last_success_ts, "last_error": self.last_error,
                "last_error_ts": self.last_error_ts,
                "last_no_data": self.last_no_data, "last_no_data_ts": self.last_no_data_ts,
                "latency_ms_median": lat[len(lat) // 2] if lat else None,
                "latency_ms_p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None,
                "latency_samples": len(lat),
            }


class QuoteProvider:
    name = "base"
    supplies_realtime = False       # documented real-time entitlement for this provider/credential
    covers_exchanges: tuple = ()    # () = any

    def __init__(self):
        self.health = ProviderHealth(self.name)
        self.sem = threading.BoundedSemaphore(config.PROVIDER_MAX_CONCURRENCY)

    def configured(self) -> bool:
        return True

    def supports(self, inst: Instrument) -> bool:
        return not self.covers_exchanges or inst.exchange in self.covers_exchanges

    def fetch_raw(self, inst: Instrument) -> dict:   # pragma: no cover - interface
        raise NotImplementedError

    def describe(self) -> dict:
        return {"provider": self.name, "configured": self.configured(),
                "supplies_realtime": self.supplies_realtime,
                "covers_exchanges": list(self.covers_exchanges) or "any Yahoo-supported exchange"}


_yf_tl = threading.local()
_YF_HTTP_RE = re.compile(r"HTTP Error (\d{3})\b|\b(\d{3}) (?:Client|Server) Error\b|status_code\s*=\s*(\d{3})\b")


class _YfQuoteLogCapture(logging.Handler):
    """Captures yfinance WARNING/ERROR messages only for the calling thread during a quote call."""
    def emit(self, record):
        buf = getattr(_yf_tl, "buf", None)
        if buf is not None and len(buf) < 16:
            try:
                buf.append(record.getMessage()[:4000])
            except Exception:  # noqa: BLE001
                pass


logging.getLogger("yfinance").addHandler(_YfQuoteLogCapture(level=logging.WARNING))


@contextmanager
def _capture_yf_logs():
    prev = getattr(_yf_tl, "buf", None)
    buf: List[str] = []
    _yf_tl.buf = buf
    try:
        yield buf
    finally:
        _yf_tl.buf = prev


def _extract_http_statuses(text: str) -> List[int]:
    """Every HTTP status stated in `text`, in order. Only explicit status phrasings count, never bare digits:
    yfinance messages embed the symbol (e.g. '$ABC429.NS: ...'), so a bare '429' is not evidence of anything."""
    out: List[int] = []
    for m in _YF_HTTP_RE.finditer(text or ""):
        out.extend(int(g) for g in m.groups() if g is not None)
    return out


def _extract_http_status(text: str) -> Optional[int]:
    statuses = _extract_http_statuses(text)
    return statuses[0] if statuses else None


# yfinance 1.7's history() swallows transport exceptions (timeouts, resets, non-JSON 5xx pages) when
# hide_exceptions is on (its default) and then logs only this generic text. Yahoo's own explicit chart error
# replaces it with Yahoo's reason ("No data found, symbol may be delisted"), so the generic text alone does not
# say whether Yahoo answered at all; _history_probe resolves it from the response metadata.
_YF_GENERIC_NO_PRICES = "no price data found"


def _classify_yahoo_error(exc: Optional[BaseException], logs: List[str]) -> Optional[tuple]:
    """Return ``(kind, retryable, sanitized_message)`` from an exception and/or yfinance log buffer,
    or ``None`` if no error evidence was observed."""
    parts = [str(exc)] if exc is not None else []
    for m in logs or []:
        # yfinance's cookie/crumb degrade warnings ("Cookie fetch from fc.yahoo.com failed (TimeoutError),
        # continuing without it", "Cookie/crumb fetch failed (...), continuing without crumb", "Crumb fetch
        # rate-limited (HTTP 429), continuing without crumb") describe an optional side request; the data request
        # went ahead, so they are never evidence about it -- and they contain 'timeout', 'connection', '429'.
        if "continuing without" in m.lower():
            continue
        parts.append(m)
    joined = " ".join(parts)
    low = joined.lower()
    if not joined.strip() and exc is None:
        return None

    exc_name = type(exc).__name__ if exc is not None else ""
    if "impersonat" in low:
        return ("client_init", False, _CLIENT_INIT_MSG)
    statuses = _extract_http_statuses(joined)
    if (exc_name == "YFRateLimitError" or isinstance(exc, RateLimited)
            or 429 in statuses or "too many requests" in low or "rate limit" in low):
        return ("rate_limited", True, "Yahoo rate limit")

    status = statuses[0] if statuses else None
    if status in (401, 403) or "invalid crumb" in low or "unauthorized" in low:
        return ("unauthorized", False, f"Yahoo summary refused (HTTP {status or 401}).")
    if (status is not None and status >= 500) or "currently down" in low:
        return ("outage", True, f"Yahoo server error (HTTP {status or 503}).")
    if (exc_name in ("Timeout", "ReadTimeout", "ConnectTimeout", "TimeoutError")
            or isinstance(exc, TimeoutError)
            or "timed out" in low or "timeout" in low):
        return ("timeout", True, "Yahoo request timed out.")
    if (exc_name in ("ConnectionError", "SSLError", "CurlError", "ProxyError", "RemoteDisconnected")
            or isinstance(exc, ConnectionError)
            or any(k in low for k in ("connection", "reset by peer", "name resolution", "failed to establish"))):
        return ("network_error", True, "Yahoo network connection error.")
    if (status is None and _YF_GENERIC_NO_PRICES in low
            and not any(k in low for k in ("no data found", "not found", "no timezone found"))):
        return ("no_data_unconfirmed", False, "Yahoo returned no price data.")
    if status == 404 or "not found" in low or "no data found" in low or "delisted" in low or "no timezone found" in low:
        return ("no_data", False, "Yahoo returned no data.")
    if exc_name in ("JSONDecodeError", "ValueError", "KeyError", "TypeError", "YFDataException"):
        return ("malformed", False, f"Malformed Yahoo response ({exc_name}).")
    if status is not None and 400 <= status < 500:
        return ("error", False, f"Yahoo returned HTTP {status}.")
    if exc is not None:
        return ("error", False, security.redact(f"{exc_name}: {exc}")[:200])
    return None


def _meta_str(meta: dict, key: str) -> Optional[str]:
    v = meta.get(key) if isinstance(meta, dict) else None
    return v if isinstance(v, str) and v.strip() else None


def _read_chart_metadata(t) -> dict:
    """Safely read already-populated chart metadata without triggering extra HTTP fetches or Mock synthesis."""
    getm = getattr(t, "get_history_metadata", None)
    if not callable(getm):
        return {}
    try:
        m = getm()
        if m is None or not hasattr(m, "get"):
            return {}
        out = {}
        for k in ("regularMarketTime", "previousClose", "chartPreviousClose", "currency",
                  "exchangeTimezoneName", "exchangeDataDelayedBy"):
            val = m.get(k)
            if isinstance(val, (str, int, float, datetime)) and not isinstance(val, bool):
                out[k] = val
        return out
    except Exception:  # noqa: BLE001
        return {}


def _chart_answered(meta: dict) -> bool:
    """True when the last chart response carried instrument metadata, i.e. Yahoo answered for this symbol.
    After a swallowed transport failure yfinance stores no metadata, so this is False."""
    return any(meta.get(k) for k in ("currency", "exchangeTimezoneName", "regularMarketTime"))


def _fast_attr(fast, name: str):
    if isinstance(fast, dict):
        return fast.get(name)
    val = getattr(fast, name, None)
    return val if isinstance(val, (str, int, float, datetime)) and not isinstance(val, bool) else None


class YahooProvider(QuoteProvider):
    """
    yfinance. Free, no key, unofficial. Never classified "live" (see module docstring).
    Prefers Yahoo's own `regularMarketTime` + `exchangeDataDelayedBy`; when `Ticker.info`
    fails HTTP 401/403 (e.g. cloud IP crumb refusal), applies a bounded instance cooldown
    and uses lightweight chart + metadata endpoints before heavy `fast_info`.
    """
    name = "yahoo"
    supplies_realtime = False

    def __init__(self, *, summary_cooldown_seconds: float = 300.0, summary_transient_cooldown_seconds: float = 60.0):
        super().__init__()
        self.summary_cooldown_seconds = max(0.0, float(summary_cooldown_seconds))
        # After a transient summary failure (timeout, reset, 5xx) the summary is skipped briefly, so the retry
        # layer and the next quotes use the chart endpoint instead of re-paying a summary timeout each time.
        self.summary_transient_cooldown_seconds = max(0.0, float(summary_transient_cooldown_seconds))
        self._summary_lock = threading.Lock()
        self._summary_blocked_until: float = 0.0

    def is_summary_in_cooldown(self) -> bool:
        with self._summary_lock:
            return self.summary_cooldown_seconds > 0 and time.monotonic() < self._summary_blocked_until

    def _block_summary_for(self, seconds: float) -> None:
        """Extend (never shorten) the summary cooldown. A summary_cooldown_seconds of 0 disables all cooldowns."""
        if self.summary_cooldown_seconds <= 0 or seconds <= 0:
            return
        with self._summary_lock:
            self._summary_blocked_until = max(self._summary_blocked_until, time.monotonic() + seconds)

    def record_summary_unauthorized(self) -> None:
        self._block_summary_for(self.summary_cooldown_seconds)

    def record_summary_transient_failure(self) -> None:
        self._block_summary_for(self.summary_transient_cooldown_seconds)

    def clear_summary_cooldown(self) -> None:
        with self._summary_lock:
            self._summary_blocked_until = 0.0

    def _quote_from_info(self, inst: Instrument, info: dict) -> Optional[dict]:
        price = _num(info.get("regularMarketPrice") or info.get("currentPrice"))
        ts = info.get("regularMarketTime")
        parsed_ts = _parse_ts(ts)
        if price is None or price <= 0 or parsed_ts is None:
            return None
        delay = _num(info.get("exchangeDataDelayedBy"))
        state = str(info.get("marketState", "")).upper()
        session = {"REGULAR": "regular", "PRE": "pre", "POST": "post", "POSTPOST": "post",
                   "PREPRE": "pre", "CLOSED": "closed"}.get(state)
        if not session:
            from market_session import get_exchange_session
            session = get_exchange_session(inst)
        iso_ts = parsed_ts.isoformat()
        cur = info.get("currency") if isinstance(info.get("currency"), str) else None
        tz = info.get("exchangeTimezoneName") if isinstance(info.get("exchangeTimezoneName"), str) else None
        return {
            "price": price, "open": _num(info.get("regularMarketOpen") or info.get("open")),
            "high": _num(info.get("regularMarketDayHigh") or info.get("dayHigh")),
            "low": _num(info.get("regularMarketDayLow") or info.get("dayLow")),
            "prev_close": _num(info.get("regularMarketPreviousClose") or info.get("previousClose")),
            "volume": _num(info.get("regularMarketVolume") or info.get("volume")),
            "currency": cur,
            "source_ts": iso_ts, "exchange_ts": iso_ts, "provider_ts": iso_ts,
            "session": session,
            "data_type": "delayed" if (delay or 0) > 0 else "unknown",
            "delay_seconds": delay * 60 if (delay is not None and delay > 0) else (0.0 if delay == 0 else None),
            "timezone": tz or inst.timezone,
        }

    def _apply_yahoo_err(self, exc: Optional[BaseException], logs: List[str],
                         transient_errors: List[tuple], malformed_errors: List[tuple],
                         *, on_unauthorized: bool = False) -> Optional[str]:
        err = _classify_yahoo_error(exc, logs)
        if not err:
            return None
        kind, retryable, msg = err
        if kind == "rate_limited":
            raise RateLimited(msg, retry_after=None)
        if kind == "client_init":
            raise ProviderError(msg, retryable=False, kind="client_init")
        if kind == "unauthorized" and on_unauthorized:
            self.record_summary_unauthorized()
        elif retryable:
            transient_errors.append((kind, msg))
        elif kind == "malformed":
            malformed_errors.append((kind, msg))
        return kind

    def _history_probe(self, t, period: str, interval: str,
                       transient_errors: List[tuple], malformed_errors: List[tuple],
                       no_data_flags: List[bool]):
        exc = None
        df = None
        with _capture_yf_logs() as logs:
            try:
                df = t.history(period=period, interval=interval)
            except Exception as e:  # noqa: BLE001
                exc = e
        if exc is None and df is not None and not getattr(df, "empty", True):
            return df
        kind = self._apply_yahoo_err(exc, logs, transient_errors, malformed_errors)
        if kind == "no_data_unconfirmed":
            if _chart_answered(_read_chart_metadata(t)):
                kind = "no_data"          # Yahoo answered for this instrument; it simply has no bars
            else:                         # no usable response at all: a transport failure, never a verdict on the symbol
                transient_errors.append(("outage", "Yahoo returned no usable chart response "
                                                   "(timeout, connection error or outage)."))
        if kind == "no_data":
            no_data_flags.append(True)
        return None

    def fetch_raw(self, inst: Instrument) -> dict:
        import yfinance as yf
        t = yf.Ticker(inst.yahoo_symbol)
        # Upstream-call budget per attempt (MarketDataService retries the whole attempt for retryable errors):
        # summary (only outside cooldown) + one 1m chart probe; the 5d probe and fast_info run only when the 1m
        # probe was inconclusive or definitively empty, never after a chart transport failure.
        transient_errors: List[tuple] = []        # chart endpoint transient failures
        summary_transient: List[tuple] = []       # summary endpoint transient failures (a different endpoint)
        malformed_errors: List[tuple] = []
        no_data_flags: List[bool] = []
        delay = None
        ts = None

        # Step 1: Company summary (skipped during the bounded 401/403 cooldown or the short post-transient cooldown)
        if not self.is_summary_in_cooldown():
            info_exc, info = None, {}
            with _capture_yf_logs() as info_logs:
                try:
                    info = t.info or {}
                    if not isinstance(info, dict):
                        info = {}
                except Exception as e:  # noqa: BLE001
                    info_exc = e
            q = self._quote_from_info(inst, info)
            if q is not None:
                self.clear_summary_cooldown()
                return q
            delay = _num(info.get("exchangeDataDelayedBy"))
            ts = info.get("regularMarketTime")
            self._apply_yahoo_err(info_exc, info_logs, summary_transient, malformed_errors, on_unauthorized=True)
            if summary_transient:
                self.record_summary_transient_failure()

        # Step 2: Lightweight 1m intraday bar + chart metadata (preserves real bar source_ts)
        h = self._history_probe(t, "1d", "1m", transient_errors, malformed_errors, no_data_flags)
        if h is not None and not h.empty:
            px = _num(h.iloc[-1]["Close"])
            if px is not None and px > 0:
                idx_last = h.index[-1]
                b_ts = idx_last.to_pydatetime() if hasattr(idx_last, "to_pydatetime") else idx_last
                meta = _read_chart_metadata(t)
                parsed_ts = _parse_ts(b_ts) or _parse_ts(meta.get("regularMarketTime"))
                iso_ts = parsed_ts.isoformat() if parsed_ts else None
                m_delay = _num(meta.get("exchangeDataDelayedBy"))
                eff_delay = delay if delay is not None else m_delay
                m_prev = _num(meta.get("chartPreviousClose") or meta.get("previousClose"))
                from market_session import get_exchange_session
                return {
                    "price": px, "open": _num(h.iloc[0]["Open"]),
                    "high": _num(h["High"].max()), "low": _num(h["Low"].min()), "prev_close": m_prev,
                    "volume": _num(h["Volume"].sum()),
                    "currency": _meta_str(meta, "currency"),
                    "source_ts": iso_ts, "exchange_ts": iso_ts, "provider_ts": iso_ts,
                    "session": get_exchange_session(inst),
                    "data_type": "delayed" if (eff_delay or 0) > 0 else "unknown",
                    "delay_seconds": eff_delay * 60 if (eff_delay is not None and eff_delay > 0) else None,
                    "timezone": _meta_str(meta, "exchangeTimezoneName") or (
                        str(h.index.tz) if getattr(h.index, "tz", None) else inst.timezone),
                }

        # Step 3: Lightweight 5d daily bar fallback (settled close when intraday 1m empty). Skipped after a chart
        # transport failure: it is the same endpoint, so it would only double the failing requests.
        h_daily = (None if transient_errors else
                   self._history_probe(t, "5d", "1d", transient_errors, malformed_errors, no_data_flags))
        if h_daily is not None and not h_daily.empty:
            last = h_daily.iloc[-1]
            px = _num(last["Close"])
            if px is not None and px > 0:
                prev = _num(h_daily.iloc[-2]["Close"]) if len(h_daily) >= 2 else None
                meta = _read_chart_metadata(t)
                idx_last = h_daily.index[-1]
                b_ts = idx_last.to_pydatetime() if hasattr(idx_last, "to_pydatetime") else idx_last
                parsed_ts = _parse_ts(b_ts)
                iso_ts = parsed_ts.isoformat() if parsed_ts else None
                return {
                    "price": px, "open": _num(last["Open"]),
                    "high": _num(last["High"]), "low": _num(last["Low"]),
                    "prev_close": prev, "volume": _num(last["Volume"]),
                    "currency": _meta_str(meta, "currency"),
                    "source_ts": iso_ts, "exchange_ts": iso_ts, "provider_ts": iso_ts,
                    "session": "closed",
                    "data_type": "eod", "delay_seconds": None,
                    "timezone": _meta_str(meta, "exchangeTimezoneName") or (
                        str(h_daily.index.tz) if getattr(h_daily.index, "tz", None) else inst.timezone),
                }

        # Step 4: Last-resort fast_info only when chart probes returned inconclusive empty (no 404/no_data or outage)
        fast = (None if (transient_errors or summary_transient or no_data_flags)
                else getattr(t, "fast_info", None))
        if fast is not None:
            f_exc = None
            with _capture_yf_logs() as f_logs:
                try:
                    f_price = _num(_fast_attr(fast, "last_price"))
                    if f_price is not None and f_price > 0:
                        f_prev = _num(_fast_attr(fast, "previous_close"))
                        f_open = _num(_fast_attr(fast, "open"))
                        f_high = _num(_fast_attr(fast, "day_high"))
                        f_low = _num(_fast_attr(fast, "day_low"))
                        f_vol = _num(_fast_attr(fast, "last_volume"))
                        f_cur = _fast_attr(fast, "currency")
                        f_cur = f_cur.strip() if isinstance(f_cur, str) and f_cur.strip() else None
                        f_tz = _fast_attr(fast, "timezone") or inst.timezone
                        meta = _read_chart_metadata(t)
                        fast_ts_val = _fast_attr(fast, "last_trade_time") or meta.get("regularMarketTime") or ts
                        f_ts = _parse_ts(fast_ts_val)
                        from market_session import get_exchange_session
                        f_session = get_exchange_session(inst)
                        iso_f_ts = f_ts.isoformat() if f_ts else None
                        return {
                            "price": f_price, "open": f_open, "high": f_high, "low": f_low,
                            "prev_close": f_prev, "volume": f_vol, "currency": f_cur,
                            "source_ts": iso_f_ts, "exchange_ts": iso_f_ts, "provider_ts": iso_f_ts,
                            "session": f_session,
                            "data_type": "delayed" if (delay or 0) > 0 else "unknown",
                            "delay_seconds": delay * 60 if (delay is not None and delay > 0) else None,
                            "timezone": f_tz,
                        }
                except Exception as e:  # noqa: BLE001
                    f_exc = e
            self._apply_yahoo_err(f_exc, f_logs, transient_errors, malformed_errors)

        if transient_errors:
            kind, msg = transient_errors[0]
            raise ProviderError(msg, retryable=True, kind=kind)
        # The chart's definitive verdict on the symbol wins over a summary-endpoint hiccup: an unknown symbol is
        # 'no data', not a timeout worth retrying.
        if not no_data_flags:
            if summary_transient:
                kind, msg = summary_transient[0]
                raise ProviderError(msg, retryable=True, kind=kind)
            if malformed_errors:
                kind, msg = malformed_errors[0]
                raise ProviderError(msg, retryable=False, kind=kind)
        hint = ""
        if inst.exchange == "US/UNSPECIFIED" and not inst.symbol.startswith("^"):
            hint = f" (If this is an Indian stock, try 'NSE:{inst.symbol}' or '{inst.symbol}.NS')"
        raise ProviderError(f"Yahoo returned no data for {inst.yahoo_symbol}.{hint}", retryable=False, kind="no_data")


class UpstoxQuoteProvider(QuoteProvider):
    """
    NSE/BSE quote via the authenticated Upstox market-quote API, using the same cached
    daily token the history adapter uses (never an interactive login inside a web request).

    Endpoint: GET https://api.upstox.com/v2/market-quote/quotes?instrument_key=... with `Authorization: Bearer <token>`
    (official docs: up to 500 keys; "snapshots obtained directly from the exchanges at the time of request";
    `last_trade_time` = epoch MILLISECONDS as a string -- V17 could not parse that, V18 does).

    STATUS: UNVERIFIED against the live API (no network/credentials where this was built). Run
    `python scripts/verify_providers.py` with your token to verify it. Real-time entitlement depends on your Upstox
    account. Caveat: for an illiquid instrument the LAST TRADE can be older than LIVE_MAX_AGE_SECONDS even though the
    feed is live -- the quote is then (safely) classified stale/unverified, never "live".
    """
    name = "upstox"
    covers_exchanges = ("NSE", "BSE")
    QUOTE_URL = "https://api.upstox.com/v2/market-quote/quotes"

    def configured(self) -> bool:
        if not config.is_broker_market_data_allowed():
            return False
        return bool(config.UPSTOX_CLIENT_ID and self._token())

    def _token(self):
        try:
            from data_sources import upstox_source
            return upstox_source._load_cached_token()
        except Exception:  # noqa: BLE001
            return None

    @property
    def supplies_realtime(self):  # type: ignore[override]
        return self.configured()

    def fetch_raw(self, inst: Instrument) -> dict:
        if not config.is_broker_market_data_allowed():
            raise ProviderError(
                "Upstox market data is disabled on public production hosts (personal broker credentials are local-only).",
                retryable=False, kind="auth",
            )
        import requests
        from data_sources import upstox_source
        from data_sources.base import DataSourceError
        token = self._token()
        if not token:
            raise ProviderError("No Upstox access token cached for today. Log in once via the CLI "
                                "(python main.py --source upstox).", kind="auth")
        try:
            key = upstox_source._resolve_instrument_key(inst.symbol, inst.exchange)
        except DataSourceError as e:
            msg = security.redact(str(e))[:200]
            if "not found in the upstox" in msg.lower():
                raise ProviderError(msg, retryable=False, kind="no_data") from None
            retryable = any(h in msg.lower() for h in ("timed out", "timeout", "connection", "500", "502", "503", "504"))
            raise ProviderError(msg, retryable=retryable, kind="outage" if retryable else "error") from None
        try:
            r = requests.get(self.QUOTE_URL, params={"instrument_key": key}, timeout=config.DATA_FETCH_TIMEOUT_SECONDS,
                             headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        except requests.Timeout as e:
            raise ProviderError("Upstox quote request timed out.", retryable=True, kind="timeout") from e
        except requests.RequestException as e:
            raise ProviderError(f"Upstox connection error ({type(e).__name__}).", retryable=True, kind="network_error") from e
        if r.status_code == 429:
            raise RateLimited("Upstox rate limit", retry_after=_retry_after(r))
        if r.status_code in (401, 403):
            raise ProviderError("Upstox rejected the token (expired or not entitled).", kind="auth")
        if r.status_code >= 500:
            raise ProviderError(f"Upstox server error {r.status_code}.", retryable=True, kind="outage")
        if r.status_code != 200:
            raise ProviderError(security.safe_upstream_detail(r.text, r.status_code), kind="error")
        try:
            payload = r.json()
        except ValueError as e:
            raise ProviderError("Malformed JSON from Upstox.", retryable=False, kind="malformed") from e
        if not isinstance(payload, dict):
            raise ProviderError("Malformed JSON from Upstox.", retryable=False, kind="malformed")
        data = payload.get("data") or {}
        if not isinstance(data, dict) or not data:
            raise ProviderError("Upstox returned no quote data.", kind="no_data")
        q = next(iter(data.values()))
        if not isinstance(q, dict):
            raise ProviderError("Malformed quote entry from Upstox.", retryable=False, kind="malformed")
        ohlc = q.get("ohlc") if isinstance(q.get("ohlc"), dict) else {}
        ts = q.get("last_trade_time") or q.get("timestamp")
        return {
            "price": q.get("last_price"), "open": ohlc.get("open"), "high": ohlc.get("high"),
            "low": ohlc.get("low"), "prev_close": ohlc.get("close"), "volume": q.get("volume"),
            "currency": "INR", "source_ts": ts, "session": None,
            "data_type": "realtime" if ts else "unknown", "delay_seconds": None, "timezone": "Asia/Kolkata",
        }


_CLIENT_INIT_MSG = ("Yahoo's HTTP client could not initialise (curl_cffi impersonation error). Known cause: TensorFlow was "
                    "imported before yfinance. Import `config` (or call _native_preload.preload()) before TensorFlow; "
                    "see docs/V18_CHANGES.md.")


def _retry_after(resp) -> Optional[float]:
    try:
        return float(resp.headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Service: deterministic selection + visible fallback
# ---------------------------------------------------------------------------
_FRESHNESS_RANK = {FRESHNESS_LIVE: 5, FRESHNESS_DELAYED: 4, FRESHNESS_EOD: 3, FRESHNESS_UNVERIFIED: 2,
                   FRESHNESS_STALE: 1, FRESHNESS_UNAVAILABLE: 0, FRESHNESS_HISTORICAL: 0}


class MarketDataService:
    def __init__(self, providers: Optional[List[QuoteProvider]] = None):
        self.providers: List[QuoteProvider] = providers if providers is not None else [UpstoxQuoteProvider(), YahooProvider()]
        self.quote_cache = TTLCache(512)
        self.history_cache = TTLCache(64)
        self.candle_cache = TTLCache(96)        # interactive-chart frames (any timeframe); separate so charts never evict daily history
        self.failure_cache = TTLCache(64)       # recent history FAILURES: a failing provider is not re-hit on every refresh
        self.failure_cache_hits = 0
        self.flight = SingleFlight()
        self.timings: Dict[str, deque] = {"quote": deque(maxlen=200), "history": deque(maxlen=200)}

    # -- provider order: deterministic -----------------------------------
    def candidates(self, inst: Instrument, preferred: Optional[str] = None) -> List[QuoteProvider]:
        eligible = [p for p in self.providers if p.supports(inst) and p.configured()]
        # Priority = list order (real-time-capable providers are listed first), preferred pinned to front.
        eligible.sort(key=lambda p: (p.name != preferred, self.providers.index(p)))
        return eligible

    def _query_one(self, p: QuoteProvider, inst: Instrument) -> Quote:
        t0 = time.perf_counter()
        with p.sem:
            raw = call_with_backoff(lambda: p.fetch_raw(inst), retries=2)
        latency = (time.perf_counter() - t0) * 1000
        perf.record(f"quote.upstream.{p.name}", latency)

        session = raw.get("session")
        if not session:
            try:
                from market_session import get_exchange_session
                session = get_exchange_session(inst)
            except Exception:
                session = None

        cls = classify_freshness(price=_num(raw.get("price")), source_ts=raw.get("source_ts"),
                                 data_type=raw.get("data_type", "unknown"), delay_seconds=raw.get("delay_seconds"),
                                 supplies_realtime=p.supplies_realtime, session=session)
        flags = list(cls["flags"])
        src = _parse_ts(raw.get("source_ts"))
        prov_ts = _parse_ts(raw.get("provider_ts")) or src
        exch_ts = _parse_ts(raw.get("exchange_ts")) or src
        o, h, l, px = (_num(raw.get(k)) for k in ("open", "high", "low", "price"))
        if None not in (o, h, l, px) and (h < max(o, px, l) - 1e-9 or l > min(o, px, h) + 1e-9):
            flags.append("invalid_ohlc_relationship")
        raw_cur = raw.get("currency")
        cur = raw_cur.strip() if isinstance(raw_cur, str) and raw_cur.strip() else None
        if cur is None:
            flags.append("currency_omitted_by_provider")
        return Quote(
            provider=p.name, symbol=inst.symbol, exchange=inst.exchange, currency=cur,
            price=_num(raw.get("price")), open=o, high=h, low=l, prev_close=_num(raw.get("prev_close")),
            volume=_num(raw.get("volume")), source_ts=src.isoformat() if src else None,
            provider_ts=prov_ts.isoformat() if prov_ts else None,
            exchange_ts=exch_ts.isoformat() if exch_ts else None,
            retrieved_ts=datetime.now(timezone.utc).isoformat(), timezone=raw.get("timezone"),
            session=session, data_type=raw.get("data_type", "unknown"),
            provider_entitled_realtime=bool(p.supplies_realtime),
            delay_seconds=raw.get("delay_seconds"), freshness=cls["freshness"], age_seconds=cls["age_seconds"],
            is_stale=cls["is_stale"], realtime_eligible=cls["realtime_eligible"], quality_flags=flags,
            latency_ms=round(latency, 1),
        ), latency

    def get_quote(self, raw_symbol: str, *, preferred: Optional[str] = None, force: bool = False) -> Quote:
        inst = resolve_instrument(raw_symbol)
        key = f"q|{inst.key}|{preferred or ''}"
        if not force:
            hit = self.quote_cache.get(key)
            if hit:
                q, age, _ = hit
                return _as_cached(q, age)

        def work() -> Quote:
            trail, best = [], None
            cands = self.candidates(inst, preferred)
            if not cands:
                return Quote(provider="none", symbol=inst.symbol, exchange=inst.exchange, freshness=FRESHNESS_UNAVAILABLE,
                             retrieved_ts=datetime.now(timezone.utc).isoformat(),
                             error="No quote provider is configured for this instrument.",
                             selection_trail=[{"provider": "-", "outcome": "none_eligible"}])
            for p in cands:
                if not p.health.available:
                    trail.append({"provider": p.name, "outcome": "skipped", "reason": "circuit open after repeated failures"})
                    continue
                try:
                    q, latency = self._query_one(p, inst)
                    p.health.ok(latency)
                    self.timings["quote"].append(latency)
                    trail.append({"provider": p.name, "outcome": "ok", "freshness": q.freshness})
                    if best is None or _FRESHNESS_RANK[q.freshness] > _FRESHNESS_RANK[best.freshness]:
                        best = q
                    if q.freshness in (FRESHNESS_LIVE,):
                        break                      # cannot do better than live
                    if q.freshness in (FRESHNESS_DELAYED, FRESHNESS_EOD, FRESHNESS_UNVERIFIED):
                        continue                   # ask the next provider only to see if it is fresher
                except RateLimited as e:
                    p.health.fail(str(e), cooldown=e.retry_after or 30)
                    trail.append({"provider": p.name, "outcome": "rate_limited", "reason": str(e)})
                except ProviderError as e:
                    if e.kind == "no_data":
                        p.health.record_no_data(str(e))
                    else:
                        p.health.fail(str(e))
                    trail.append({"provider": p.name, "outcome": e.kind, "reason": security.redact(str(e))[:200]})
                except Exception as e:  # noqa: BLE001 - never let an adapter bug 500 the UI
                    p.health.fail(f"{type(e).__name__}: {e}")
                    trail.append({"provider": p.name, "outcome": "error", "reason": security.safe_exception_text(e)[:200]})
            if best is None:
                reasons = "; ".join(f"{t['provider']}: {t.get('reason') or t['outcome']}" for t in trail)
                return Quote(provider=cands[0].name, symbol=inst.symbol, exchange=inst.exchange,
                             freshness=FRESHNESS_UNAVAILABLE, retrieved_ts=datetime.now(timezone.utc).isoformat(),
                             error=reasons or "No provider returned a quote.", selection_trail=trail)
            best.selection_trail = trail
            top = cands[0]
            if best.provider != top.name:
                best.downgraded_from = top.name
                best.quality_flags.append(f"fallback_from_{top.name}")
            return best

        try:
            q = self.flight.do(key + "|flight", work)
        except (ProviderError, RateLimited) as e:
            kind = getattr(e, "kind", "rate_limited" if isinstance(e, RateLimited) else "error")
            msg = security.redact(str(e))[:200]
            q = Quote(
                provider="none", symbol=inst.symbol, exchange=inst.exchange,
                freshness=FRESHNESS_UNAVAILABLE, retrieved_ts=datetime.now(timezone.utc).isoformat(),
                error=msg, selection_trail=[{"provider": "-", "outcome": kind, "reason": msg}],
            )
        if q.freshness != FRESHNESS_UNAVAILABLE:
            self.quote_cache.set(key, q, config.QUOTE_TTL_SECONDS)
        else:  # serve a recent good quote during an outage, clearly marked stale/cached
            stale = self.quote_cache.get(key, allow_stale_for=300)
            if stale:
                sq, age, _ = stale
                out = _as_cached(sq, age)
                out.quality_flags.append("served_cached_during_outage")
                out.error = q.error
                return out
        return q

    # -- history -----------------------------------------------------------
    def get_history(self, raw_symbol: str, period: str = "1y", interval: str = "1d") -> dict:
        inst = resolve_instrument(raw_symbol)
        if interval != "1d":
            raise ValueError("Only daily bars are supported by this build (interval='1d').")
        if not PERIOD_RE.fullmatch(period):
            raise ValueError(PERIOD_HELP)
        key = f"h|{inst.key}|{period}|{interval}"
        hit = self.history_cache.get(key)
        if hit:
            payload, age, _ = hit
            return {**payload, "from_cache": True, "cache_age_seconds": round(age, 1)}
        failed = self.failure_cache.get(key)
        if failed:
            (kind, msg, retry_after), age, _ = failed
            self.failure_cache_hits += 1
            note = f" (recent failure, not retried for {max(1, int(config.HISTORY_FAILURE_TTL_SECONDS - age))}s)"
            if kind == "rate_limited":
                raise RateLimited(msg + note, retry_after=retry_after)
            raise ProviderError(msg + note, retryable=False, kind="recent_failure")

        def work():
            import data_loader
            from data_sources import yfinance_source
            t0 = time.perf_counter()
            df = call_with_backoff(lambda: _history_or_raise(yfinance_source, inst.yahoo_symbol, period, interval), retries=2)
            ms = (time.perf_counter() - t0) * 1000
            self.timings["history"].append(ms)
            perf.record("history.upstream", ms)
            report = data_loader.check_data_quality(df, ticker=inst.key)
            last = df.index[-1]
            payload = {
                "instrument": inst.to_dict(), "provider": "yahoo", "interval": interval, "period": period,
                "adjusted": True, "adjustment_note": "Prices are split/dividend-adjusted (yfinance auto_adjust=True).",
                "freshness": FRESHNESS_HISTORICAL, "rows": int(len(df)),
                "first_bar": str(df.index[0])[:10], "last_bar": str(last)[:10],
                "retrieved_ts": datetime.now(timezone.utc).isoformat(),
                "data_quality": report.to_dict(), "latency_ms": round(ms, 1),
                "bars": _bars(df),
            }
            return payload

        try:
            payload = self.flight.do(key + "|flight", work)
        except (ProviderError, RateLimited) as e:
            if isinstance(e, RateLimited):
                self.failure_cache.set(key, ("rate_limited", str(e), e.retry_after), max(config.HISTORY_FAILURE_TTL_SECONDS, e.retry_after or 0))
            elif getattr(e, "kind", "") != "client_init":
                self.failure_cache.set(key, ("error", str(e), None), config.HISTORY_FAILURE_TTL_SECONDS)
            raise
        self.history_cache.set(key, payload, config.HISTORY_TTL_SECONDS)
        return {**payload, "from_cache": False, "cache_age_seconds": 0.0}

    # -- chart candles (any supported timeframe) -----------------------------
    def get_candles(self, raw_symbol: str, interval: str, period: str, *, ttl: float) -> dict:
        """Raw OHLCV frame for the interactive chart (chart_data validates interval/period and normalises the frame).

        Same safeguards as get_history: TTL cache, negative cache for recent failures, single-flight so concurrent identical
        requests share ONE upstream call, bounded retries. The frame keeps the provider's timezone (keep_tz=True); callers
        must treat it as read-only.
        """
        inst = resolve_instrument(raw_symbol)
        key = f"c|{inst.key}|{period}|{interval}"
        hit = self.candle_cache.get(key)
        if hit:
            payload, age, _ = hit
            return {**payload, "from_cache": True, "cache_age_seconds": round(age, 1)}
        failed = self.failure_cache.get(key)
        if failed:
            (kind, msg, retry_after), age, _ = failed
            self.failure_cache_hits += 1
            note = f" (recent failure, not retried for {max(1, int(config.HISTORY_FAILURE_TTL_SECONDS - age))}s)"
            if kind == "rate_limited":
                raise RateLimited(msg + note, retry_after=retry_after)
            raise ProviderError(msg + note, retryable=False, kind=kind if kind == "no_data" else "recent_failure")

        def work():
            from data_sources import yfinance_source
            t0 = time.perf_counter()
            df = call_with_backoff(lambda: _history_or_raise(yfinance_source, inst.yahoo_symbol, period, interval, keep_tz=True),
                                   retries=1)
            ms = (time.perf_counter() - t0) * 1000
            self.timings["history"].append(ms)
            perf.record("candles.upstream", ms)
            return {"instrument": inst.to_dict(), "provider": "yahoo", "frame": df,
                    "retrieved_ts": datetime.now(timezone.utc).isoformat(), "latency_ms": round(ms, 1)}

        try:
            payload = self.flight.do(key + "|flight", work)
        except (ProviderError, RateLimited) as e:
            if isinstance(e, RateLimited):
                self.failure_cache.set(key, ("rate_limited", str(e), e.retry_after), max(config.HISTORY_FAILURE_TTL_SECONDS, e.retry_after or 0))
            elif getattr(e, "kind", "") != "client_init":
                kind = "no_data" if getattr(e, "kind", "") == "no_data" else "error"
                self.failure_cache.set(key, (kind, str(e), None), config.HISTORY_FAILURE_TTL_SECONDS)
            raise
        self.candle_cache.set(key, payload, ttl)
        return {**payload, "from_cache": False, "cache_age_seconds": 0.0}

    def candles_cached(self, raw_symbol: str, interval: str, period: str) -> bool:
        """True when get_candles would answer WITHOUT contacting the provider (a fresh cached frame, or a recent failure
        still in the negative cache). The screener uses this to keep uncached downloads within its per-scan budget."""
        key = f"c|{resolve_instrument(raw_symbol).key}|{period}|{interval}"
        return self.candle_cache.peek(key) or self.failure_cache.peek(key)

    def health(self) -> dict:
        def pct(dq, p):
            v = sorted(dq)
            return round(v[min(len(v) - 1, int(len(v) * p))], 1) if v else None
        return {
            "providers": [{**p.describe(), **p.health.snapshot()} for p in self.providers],
            "caches": {"quote": self.quote_cache.stats(), "history": self.history_cache.stats(), "candles": self.candle_cache.stats()},
            "coalesced_requests": self.flight.coalesced, "history_failure_cache_hits": self.failure_cache_hits,
            "measured_latency_ms": {k: {"median": pct(v, 0.5), "p95": pct(v, 0.95), "samples": len(v)}
                                    for k, v in self.timings.items()},
        }


def _history_or_raise(src, ysym, period, interval, **kw):
    from data_sources.base import DataSourceError
    try:
        return src.fetch(ysym, period, interval, max_retries=0, **kw)
    except DataSourceError as e:
        msg = str(e).lower()
        if "impersonat" in msg:
            raise ProviderError(_CLIENT_INIT_MSG, retryable=False, kind="client_init")
        retry = any(h in msg for h in ("429", "too many", "timed out", "timeout", "connection", "503", "502"))
        if "429" in msg or "too many" in msg:
            raise RateLimited(str(e))
        raise ProviderError(security.redact(str(e)), retryable=retry, kind="no_data" if "no data" in msg else "error")


def _bars(df) -> List[dict]:
    return [{"t": str(i)[:10], "o": float(r.Open), "h": float(r.High), "l": float(r.Low),
             "c": float(r.Close), "v": float(r.Volume)} for i, r in df.iterrows()]


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _as_cached(q: Quote, age: float) -> Quote:
    import copy
    c = copy.deepcopy(q)
    c.from_cache = True
    c.cache_age_seconds = round(age, 1)
    if c.source_ts:   # age since the SOURCE produced it keeps growing while cached
        classified = classify_freshness(price=c.price, source_ts=c.source_ts, data_type=c.data_type,
                                        delay_seconds=c.delay_seconds, supplies_realtime=c.provider_entitled_realtime,
                                        session=c.session)
        c.freshness, c.age_seconds = classified["freshness"], classified["age_seconds"]
        c.is_stale, c.realtime_eligible = classified["is_stale"], classified["realtime_eligible"]
    return c


_service: Optional[MarketDataService] = None
_service_lock = threading.Lock()


def get_service() -> MarketDataService:
    global _service
    with _service_lock:
        if _service is None:
            _service = MarketDataService()
        return _service
