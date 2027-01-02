"""
trading/trade_log.py
-----------------------
A simple append-only CSV audit log of every trade decision (including HOLDs)
and every order execution attempt (successful or not). This is what
risk_manager's daily trade-count limit reads from, and what you'd review to
answer "what did this thing actually do" after the fact.

Concurrency: ``_LOG_LOCK`` serialises every append
and every read pass in this process, so rows never interleave, the header is
created exactly once, and the daily-trade count never sees a half-written row.
It is a LEAF lock: nothing else is acquired while holding it (callers holding
paper_broker's state lock may take it; never the other way round). The file
format -- columns, header, CRLF row endings, platform-default encoding -- is
unchanged.

`order_value` of a filled paper order is the cash that moved: quantity x price plus the trading cost for a buy,
minus it for a sale. Rows written before costs existed hold quantity x price, so their cost reads as 0.
"""

import csv
import io
import locale
import os
import tempfile
import threading
from datetime import datetime, date, timedelta

import logging_utils
import config

log = logging_utils.get_logger("trade_log")

_LOG_LOCK = threading.Lock()
_ROW_END = "\r\n"            # csv module's default line terminator; every row has always ended with it
# The encoding open(path, "a") has always used (platform default), so existing logs stay readable.
_FILE_ENCODING = locale.getpreferredencoding(False)
# abspath -> file size right after this process's last append (guarded by _LOG_LOCK).
_SIZE_AFTER_OUR_LAST_WRITE: dict = {}

FIELDNAMES = [
    "timestamp", "ticker", "action", "mode", "broker",
    "predicted_pct_change", "current_price", "predicted_price",
    "quantity", "order_value", "status", "broker_order_id", "message",
]


def _ensure_log_exists(path: str = None):
    path = path or config.TRADE_LOG_PATH
    with _LOG_LOCK:
        _ensure_log_exists_locked(path)


def _ensure_log_exists_locked(path: str):
    # Only called with _LOG_LOCK held: two first writers can no longer both create (and truncate) the file.
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
            writer.writeheader()


def _has_utf8_bom(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(3) == b"\xef\xbb\xbf"
    except OSError:
        return False


def _decode_log_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    try:
        return raw.decode(_FILE_ENCODING)
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _ends_mid_line(path: str) -> bool:
    """True if the file's last byte is not a newline, i.e. a previous write was cut off (crash mid-row)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            return False
        f.seek(-1, os.SEEK_END)
        return f.read(1) != _ROW_END[-1].encode("ascii")


def _read_rows(path: str) -> list:
    with _LOG_LOCK:
        if not os.path.exists(path):
            return []
        with open(path, "rb") as f:
            raw = f.read()
        text = _decode_log_bytes(raw)
        return list(csv.DictReader(io.StringIO(text, newline="")))


def _fmt_num(val, spec: str) -> str:
    if val is None:
        return ""
    try:
        f = float(val)
        return f"{f:{spec}}"
    except (ValueError, TypeError):
        return str(val)


def log_trade(ticker: str, action: str, mode: str, broker: str,
              predicted_pct_change: float, current_price: float, predicted_price: float,
              quantity: int = 0, order_value: float = 0.0, status: str = "N/A",
              broker_order_id: str = "", message: str = "", path: str = None):
    path = path or config.TRADE_LOG_PATH
    row = {
        "ticker": ticker, "action": action, "mode": mode, "broker": broker,
        "predicted_pct_change": _fmt_num(predicted_pct_change, ".4f"),
        "current_price": _fmt_num(current_price, ".4f"), "predicted_price": _fmt_num(predicted_price, ".4f"),
        "quantity": quantity if quantity is not None else 0, "order_value": _fmt_num(order_value, ".2f"),
        "status": status, "broker_order_id": broker_order_id, "message": message,
    }
    with _LOG_LOCK:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # Timestamp taken under the lock, so file order is chronological order.
        row["timestamp"] = datetime.now().isoformat()
        buf = io.StringIO()
        csv.DictWriter(buf, fieldnames=FIELDNAMES).writerow(row)   # identical row text to the previous writer
        text = buf.getvalue()
        key = os.path.abspath(path)
        try:
            size = os.path.getsize(path)
        except FileNotFoundError:
            size = 0
        if size == 0:                                           # new (or empty) log: header first
            head = io.StringIO()
            csv.DictWriter(head, fieldnames=FIELDNAMES).writeheader()
            text = head.getvalue() + text
        elif _SIZE_AFTER_OUR_LAST_WRITE.get(key) != size and _ends_mid_line(path):
            # The file was last written by someone else (another process, or this one before a restart/crash)
            # and its last row was cut off: end it so this record is not merged into it. The damaged row is
            # kept as-is for the audit trail, never deleted. (Only checked when the size is unexpected: opening a
            # just-written file for reading costs ~15 ms on Windows with on-access scanning.)
            text = _ROW_END + text
        if size > 0 and _has_utf8_bom(path):
            data = text.encode("utf-8")                         # preserve existing UTF-8 BOM file encoding
            with open(path, "ab") as f:
                f.write(data)
            _SIZE_AFTER_OUR_LAST_WRITE[key] = size + len(data)
        else:
            try:
                data = text.encode(_FILE_ENCODING)              # bytes exactly as text-mode "a" wrote them
                with open(path, "ab") as f:
                    f.write(data)
                _SIZE_AFTER_OUR_LAST_WRITE[key] = size + len(data)
            except UnicodeEncodeError:
                if size == 0:
                    data = b"\xef\xbb\xbf" + text.encode("utf-8")
                    with open(path, "ab") as f:
                        f.write(data)
                    _SIZE_AFTER_OUR_LAST_WRITE[key] = len(data)
                else:
                    # Promote verified local-codepage log atomically to UTF-8 BOM so encodings never mix.
                    with open(path, "rb") as f:
                        existing_raw = f.read()
                    existing_text = existing_raw.decode(_FILE_ENCODING, errors="strict")
                    promoted = b"\xef\xbb\xbf" + (existing_text + text).encode("utf-8", errors="strict")
                    d = os.path.dirname(os.path.abspath(path))
                    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=d)
                    try:
                        with os.fdopen(fd, "wb") as tf:
                            tf.write(promoted)
                            tf.flush()
                            os.fsync(tf.fileno())
                        os.replace(tmp, path)
                    except BaseException:
                        try:
                            os.remove(tmp)
                        except OSError as exc:
                            log.warning("a temporary file could not be removed (%s)", type(exc).__name__)
                        raise
                    _SIZE_AFTER_OUR_LAST_WRITE[key] = len(promoted)


def count_trades_today(path: str = None) -> int:
    """
    Counts logged rows from today where an order was actually EXECUTED
    (status FILLED or OPEN) or MAY have been (status UNKNOWN: a live order
    whose broker response was lost) -- used to enforce the daily trade cap.

    Deliberately does NOT count BLOCKED/REJECTED/CANCELLED/ERROR attempts:
    the daily limit exists to cap real trading activity, not to penalize
    someone for a misconfigured order or a risk check doing its job. If
    blocked attempts counted too, a handful of failed attempts could lock
    out real trading for the rest of the day, which defeats the point of
    the limit.
    """
    path = path or config.TRADE_LOG_PATH
    today_str = date.today().isoformat()
    count = 0
    for row in _read_rows(path):
        if ((row["timestamp"] or "").startswith(today_str)
                and row["action"] in ("BUY", "SELL")
                and row["status"] in ("FILLED", "OPEN", "UNKNOWN")):
            count += 1
    return count


def read_all_trades(path: str = None) -> list:
    path = path or config.TRADE_LOG_PATH
    return _read_rows(path)


def find_recent_duplicate(ticker: str, action: str, quantity: int, mode: str,
                           window_seconds: int = None, path: str = None):
    """
    Returns the most recent logged order that is an exact duplicate of the
    one described -- same ticker, side, quantity and mode -- that was
    actually EXECUTED (status FILLED or OPEN) within `window_seconds`. Returns
    None when there is no such order.

    Reads the append-only audit log rather than keeping in-memory state, so
    the guard still works across separate CLI invocations and across a web
    server restart -- which is exactly when accidental double-submits happen.

    Rows with an unparseable timestamp are skipped rather than treated as
    matches: a corrupt line should not silently block legitimate trading.
    """
    window_seconds = (config.DUPLICATE_ORDER_WINDOW_SECONDS
                      if window_seconds is None else window_seconds)
    if window_seconds <= 0:
        return None

    path = path or config.TRADE_LOG_PATH
    cutoff = datetime.now() - timedelta(seconds=window_seconds)
    newest = None
    for row in _read_rows(path):
        if (row.get("ticker") != ticker or row.get("action") != action.upper()
                or row.get("mode") != mode or row.get("status") not in ("FILLED", "OPEN")):
            continue
        try:
            if int(float(row.get("quantity") or 0)) != int(quantity):
                continue
            stamp = datetime.fromisoformat(row["timestamp"])
        except (ValueError, TypeError, KeyError):
            continue
        if stamp >= cutoff and (newest is None or stamp > newest[0]):
            newest = (stamp, row)
    return newest[1] if newest else None
