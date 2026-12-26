"""
portfolio_backup.py -- versioned (v2) backup, streaming CSV recovery/export, and transactional restore
for workstation stores PLUS paper portfolio (.paper_portfolio.json) and raw trade log (outputs/trade_log.csv).

Key guarantees (Round 4):
- Backward compatible with v1 `quant-workstation-backup` (`workstation_backup.py` untouched & trading-isolated).
- Resilient export: damaged or oversized trading files degrade per section (`readable: false` + `warnings`) so
  workstation stores (and any healthy trading section) always remain exportable.
- Byte-identical forensic quarantine: crash-damaged trade-log bytes are preserved losslessly in isolated
  `quarantine_raw_b64` (verified by SHA-256) and written on restore to `<TRADE_LOG_PATH>.quarantine-<UTC>.csv`,
  NEVER injected as unvalidated rows into the canonical audit CSV.
- Separate streaming CSV export (export-only): `GET /api/v2/portfolio/trade-log.csv` (and `?raw=1`) uses a
  50.0 MB byte limit with NO 10,000-row cap. Beyond JSON restore limits (> 10,000 rows or > 3.0 MB CSV),
  automated in-app restore is not supported and requires a separate validated manual process.
- Scoped safety boundaries (N9b/N11): workstation-store restore and trading restore commit in separate phase-locked
  transactions so an unreadable existing log, introduced reconciliation conflict, or trading recovery-copy failure
  never blocks valid workstation stores (`207` partial result) while leaving existing trading data byte-identical.
- Reconciliation attribution (N9b/N6): distinguishes reconciliation mismatches inherited from the backup/source
  (restored faithfully on clean/compatible targets with explicit non-silent warnings and metadata) from
  mismatches introduced by merging preserved local paper fills or incompatible partial backups (fail closed).
- Verified recovery copies (N10): `.bak` and distinct `.bak-<UTC>` archives must be written and verified
  before destructively replacing or deleting existing trading files, with post-commit pruning only.
- Bounded restore memory (N9): streams existing disk trade logs up to `MAX_EXISTING_LOG_RESTORE_BYTES = 10_000_000`
  (10.0 MB, safe within Render's 512 MB container budget) and retains only `mode=live` and same-day dicts.
- Cross-platform Windows Unicode consistency: preserves `trade_log._FILE_ENCODING` when representable and uses
  UTF-8 with BOM (`utf-8-sig`) consistently when non-cp1252 Unicode characters are present.

Lock ordering:
- Phase A (workstation stores): sorted(`workstation_backup.STORES`) locks only.
- Phase B (trading): `paper_broker._STATE_LOCK` -> `trade_log._LOG_LOCK`. Neither phase holds the other's locks.
"""
from __future__ import annotations

import base64
from collections import Counter, deque
from contextlib import ExitStack
import copy
import csv
import datetime as _dt
import glob
import hashlib
import io
import json
import math
import os
import re
import tempfile
from typing import Iterator, Optional

import config
import json_store
import workstation_backup
from trading import trade_log
from trading.brokers import paper_broker

FORMAT = workstation_backup.FORMAT
VERSION = 2
SUPPORTED_VERSIONS = (1, 2)

# Separated capacity limits: JSON backup vs streaming export-only CSV vs bounded restore merge
MAX_BACKUP_BYTES = 8_000_000               # 8.0 MB compact JSON HTTP restore body cap
MAX_BACKUP_FILE_READ_BYTES = 16_000_000    # 16.0 MB indented JSON read cap in browser UI
MAX_TRADE_LOG_BYTES = 3_000_000            # 3.0 MB CSV cap for JSON backup inclusion
MAX_TRADE_LOG_ROWS = 10_000                # 10,000 structured rows max inside JSON backup (~3.85 MB compact)
MAX_QUARANTINE_RAW_BYTES = 2_000_000       # 2.0 MB raw byte limit for quarantine_raw_b64 in JSON backup
MAX_CSV_EXPORT_BYTES = 50_000_000          # 50.0 MB streaming export-only CSV limit (NO row cap)
MAX_EXISTING_LOG_RESTORE_BYTES = 10_000_000  # 10.0 MB existing disk log merge limit (safe under 512 MB Render cap)
MAX_PORTFOLIO_HOLDINGS = 500
MAX_CSV_CELL_LEN = 4096
MAX_BACKUP_GENERATIONS = 5                 # earliest origin copy + newest 4 distinct .bak-<UTC> archives

MAX_MONEY = 1e15
MAX_QTY = 1e12
MAX_PRICE = 1e12
MAX_PCT = 1e9

_PLAIN_SIGNED_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_ROOT_KEYS_V2 = {"format", "version", "exported_at", "contents", "stores", "paper_portfolio", "trade_log", "warnings"}
_PORTFOLIO_WRAPPER_HEALTHY = {"exists", "state", "readable"}
_PORTFOLIO_WRAPPER_UNREADABLE = {"exists", "readable", "error", "message"}
_PORTFOLIO_STATE_ALLOWED = {"cash", "holdings", "avg_price", "day_start"}
_PORTFOLIO_DAY_START_KEYS = {"date", "value"}
_TRADE_LOG_WRAPPER_ALLOWED = {
    "exists", "readable", "error", "message", "fieldnames", "rows",
    "quarantine_raw_b64", "quarantine_sha256", "quarantine_note",
}


def _is_finite_nonneg_number(val, upper: float = MAX_MONEY) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
        and 0 <= val <= upper
    )


def _has_control_chars(text: str, *, allow_newlines: bool = False) -> bool:
    for ch in text:
        code = ord(ch)
        if allow_newlines and ch in ("\n", "\r"):
            continue
        if code < 32 or code == 127:
            return True
    return False


def _valid_symbol_key(sym) -> bool:
    if not isinstance(sym, str):
        return False
    s = sym.strip()
    if not s or s != sym or len(s) > 64:
        return False
    if _has_control_chars(s) or "/" in s or "\\" in s or ".." in s:
        return False
    return True


def _decode_csv_bytes(raw: bytes, encoding: Optional[str] = None) -> tuple[str, bool]:
    """Return `(decoded_text, had_utf8_bom)`. Rejects invalid byte sequences strictly."""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw[3:].decode("utf-8", errors="strict"), True
        except UnicodeDecodeError as exc:
            raise json_store.StateUnreadable(
                "The saved trade log file is not readable UTF-8 text. It has not been changed."
            ) from exc
    enc = encoding or trade_log._FILE_ENCODING
    try:
        return raw.decode(enc, errors="strict"), False
    except UnicodeDecodeError as exc:
        if enc.lower().replace("-", "") != "utf8":
            try:
                return raw.decode("utf-8", errors="strict"), False
            except UnicodeDecodeError:
                pass
        raise json_store.StateUnreadable(
            "The saved trade log file is not readable text. It has not been changed."
        ) from exc


def parse_trade_log_csv(
    raw: bytes,
    *,
    require_header: bool = False,
    max_bytes: Optional[int] = MAX_TRADE_LOG_BYTES,
    max_rows: Optional[int] = MAX_TRADE_LOG_ROWS,
    encoding: Optional[str] = None,
) -> list[dict]:
    """Strict CSV parser raising `StateUnreadable` if any row/header is malformed or oversized."""
    if max_bytes is not None and len(raw) > max_bytes:
        raise json_store.StoreError(
            f"The saved trade log file exceeds the {max_bytes:,}-byte limit.",
            "too_large",
            status=413,
        )
    if not raw:
        if require_header:
            raise json_store.StoreError("The trade log CSV is empty (missing header).", "invalid_backup")
        return []
    text, _ = _decode_csv_bytes(raw, encoding=encoding)
    if "\x00" in text:
        raise json_store.StateUnreadable("The saved trade log file contains invalid null bytes.")
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if reader.fieldnames != trade_log.FIELDNAMES:
            raise json_store.StateUnreadable(
                "The saved trade log CSV header does not match the expected columns."
            )
        rows = []
        for idx, row in enumerate(reader):
            if max_rows is not None and idx >= max_rows:
                raise json_store.StoreError(
                    f"The trade log exceeds the maximum of {max_rows:,} rows.",
                    "too_large",
                    status=413,
                )
            if None in row or any(v is None for v in row.values()):
                raise json_store.StateUnreadable(
                    f"The trade log CSV contains a malformed or truncated row (row {idx + 1})."
                )
            rows.append({k: row[k] for k in trade_log.FIELDNAMES})
        return rows
    except csv.Error as exc:
        raise json_store.StateUnreadable(
            f"The trade log CSV could not be parsed ({type(exc).__name__})."
        ) from None


def _parse_for_json_export(raw: bytes) -> tuple[list[dict], bool]:
    """Extract validated canonical rows for JSON export and flag whether ANY damaged/non-conforming data exists."""
    if len(raw) > MAX_TRADE_LOG_BYTES:
        raise json_store.StoreError(
            f"The trade log file exceeds the {MAX_TRADE_LOG_BYTES:,}-byte JSON backup limit.",
            "too_large",
            status=413,
        )
    if not raw:
        return [], False
    text, _ = _decode_csv_bytes(raw)
    if "\x00" in text:
        raise json_store.StateUnreadable("The saved trade log file contains invalid null bytes.")
    has_unclosed_quote = (text.count('"') % 2) == 1
    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        header = next(reader, None)
        if header is None:
            return [], False
        if header != trade_log.FIELDNAMES:
            raise json_store.StateUnreadable(
                "The saved trade log CSV header does not match the expected columns."
            )
        rows: list[dict] = []
        has_damaged = has_unclosed_quote
        parsed_rows = list(reader)
        # If EOF ended mid-quoted-field, exclude the final absorbed pseudo-row from canonical `rows` cleanly.
        if has_unclosed_quote and parsed_rows:
            parsed_rows.pop()
        for idx, cells in enumerate(parsed_rows):
            if not cells:
                has_damaged = True
                continue
            if len(rows) >= MAX_TRADE_LOG_ROWS:
                raise json_store.StoreError(
                    f"The trade log exceeds the maximum of {MAX_TRADE_LOG_ROWS:,} rows for JSON backup.",
                    "too_large",
                    status=413,
                )
            if len(cells) != len(trade_log.FIELDNAMES):
                has_damaged = True
                continue
            row = dict(zip(trade_log.FIELDNAMES, cells))
            if _validate_trade_log_row(row, idx) is not None:
                has_damaged = True
                continue
            rows.append(row)
        return rows, has_damaged
    except csv.Error as exc:
        raise json_store.StateUnreadable(
            f"The trade log CSV could not be parsed ({type(exc).__name__})."
        ) from None


def promote_quarantined_rows(raw_bytes: bytes) -> list[dict]:
    """Validate quarantined raw CSV bytes strictly before promoting rows into the canonical log."""
    rows = parse_trade_log_csv(
        raw_bytes,
        require_header=True,
        max_bytes=MAX_TRADE_LOG_BYTES,
        max_rows=MAX_TRADE_LOG_ROWS,
    )
    for idx, row in enumerate(rows):
        why = _validate_trade_log_row(row, idx)
        if why:
            raise json_store.StoreError(
                f"Quarantined trade log failed canonical validation ({why}).",
                "invalid_backup",
            )
    return rows


def _sanitize_spreadsheet_cell(val: str) -> str:
    """Neutralize spreadsheet formula triggers on CSV export without altering stored audit rows."""
    if not val:
        return val
    stripped = val.lstrip(" ")
    lead = val[0]
    first_non_space = stripped[0] if stripped else ""
    if lead in _FORMULA_PREFIXES or first_non_space in _FORMULA_PREFIXES:
        if _PLAIN_SIGNED_NUM_RE.match(val):
            return val
        return "'" + val
    return val


def serialize_trade_log_rows(
    rows: list[dict],
    *,
    encoding: Optional[str] = None,
    sanitize_formulas: bool = False,
    allow_utf8_fallback: bool = True,
) -> bytes:
    """Serialize strictly validated canonical trade-log rows with CRLF line endings."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=trade_log.FIELDNAMES)
    writer.writeheader()
    for row in rows:
        out_row = {
            k: _sanitize_spreadsheet_cell(row[k]) if sanitize_formulas else row[k]
            for k in trade_log.FIELDNAMES
        }
        writer.writerow(out_row)

    text = buf.getvalue()
    enc = encoding or trade_log._FILE_ENCODING
    try:
        return text.encode(enc, errors="strict")
    except UnicodeEncodeError as exc:
        if allow_utf8_fallback:
            return b"\xef\xbb\xbf" + text.encode("utf-8", errors="strict")
        raise json_store.StoreError(
            f"The trade log contains characters that cannot be stored in {enc}.",
            "invalid_backup",
        ) from exc


def _validate_paper_portfolio(obj) -> Optional[str]:
    if not isinstance(obj, dict):
        return "must be an object"
    exists = obj.get("exists")
    if not isinstance(exists, bool):
        return "'exists' must be a boolean"
    if obj.get("readable") is False:
        if not exists:
            return "'exists' must be true when 'readable' is false"
        if set(obj) - _PORTFOLIO_WRAPPER_UNREADABLE:
            return "unreadable paper portfolio contains unsupported keys"
        if not isinstance(obj.get("error"), str):
            return "unreadable paper portfolio missing error code"
        return None
    if not {"exists", "state"} <= set(obj) or set(obj) - _PORTFOLIO_WRAPPER_HEALTHY:
        return "must be an object with keys: exists, state"
    state = obj.get("state")
    if not exists:
        if state is not None:
            return "'state' must be null when 'exists' is false"
        return None
    if not isinstance(state, dict):
        return "'state' must be an object when 'exists' is true"
    if not {"cash", "holdings"} <= set(state) or set(state) - _PORTFOLIO_STATE_ALLOWED:
        return "'state' must contain 'cash' and 'holdings' with no unknown fields"
    if not _is_finite_nonneg_number(state.get("cash"), MAX_MONEY):
        return "'cash' must be a finite non-negative number within bounds"
    holdings = state.get("holdings")
    if not isinstance(holdings, dict) or len(holdings) > MAX_PORTFOLIO_HOLDINGS:
        return f"'holdings' must be a mapping of at most {MAX_PORTFOLIO_HOLDINGS} symbols"
    for sym, qty in holdings.items():
        if not _valid_symbol_key(sym):
            return "invalid ticker symbol in 'holdings'"
        if not _is_finite_nonneg_number(qty, MAX_QTY):
            return f"invalid quantity for {sym!r} in 'holdings'"
    if "avg_price" in state:
        avg_price = state["avg_price"]
        if not isinstance(avg_price, dict) or len(avg_price) > MAX_PORTFOLIO_HOLDINGS:
            return f"'avg_price' must be a mapping of at most {MAX_PORTFOLIO_HOLDINGS} symbols"
        for sym, px in avg_price.items():
            if not _valid_symbol_key(sym):
                return "invalid ticker symbol in 'avg_price'"
            if not _is_finite_nonneg_number(px, MAX_PRICE):
                return f"invalid average price for {sym!r} in 'avg_price'"
    if "day_start" in state and state["day_start"] is not None:
        ds = state["day_start"]
        if not isinstance(ds, dict) or set(ds) != _PORTFOLIO_DAY_START_KEYS:
            return "'day_start' must be null or an object with keys: date, value"
        d = ds.get("date")
        if not isinstance(d, str) or len(d) != 10:
            return "'day_start.date' must be YYYY-MM-DD"
        try:
            _dt.date.fromisoformat(d)
        except ValueError:
            return "'day_start.date' must be a valid YYYY-MM-DD date"
        if not _is_finite_nonneg_number(ds.get("value"), MAX_MONEY):
            return "'day_start.value' must be a finite non-negative number within bounds"
    return None


def _validate_finite_num_str(raw_num: str, upper: float, *, allow_neg: bool = False) -> bool:
    try:
        val = float(raw_num)
    except ValueError:
        return False
    if not math.isfinite(val):
        return False
    if not allow_neg and val < 0:
        return False
    return abs(val) <= upper


def _validate_trade_log_row(row, idx: int) -> Optional[str]:
    if not isinstance(row, dict) or set(row) != set(trade_log.FIELDNAMES):
        return f"row {idx + 1} does not match expected trade_log columns"
    for k in trade_log.FIELDNAMES:
        val = row[k]
        if not isinstance(val, str) or len(val) > MAX_CSV_CELL_LEN or "\x00" in val:
            return f"row {idx + 1} has invalid value in column {k!r}"
        if k != "message" and _has_control_chars(val):
            return f"row {idx + 1} has invalid control characters in column {k!r}"
    ts = row["timestamp"]
    if not ts:
        return f"row {idx + 1} has empty timestamp"
    try:
        _dt.datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
    except ValueError:
        return f"row {idx + 1} has invalid ISO timestamp"
    if not _valid_symbol_key(row["ticker"]):
        return f"row {idx + 1} has invalid ticker"
    for col in ("action", "mode", "status"):
        if not row[col] or len(row[col]) > 64:
            return f"row {idx + 1} has invalid {col!r}"
    if row["quantity"] != "" and not _validate_finite_num_str(row["quantity"], MAX_QTY, allow_neg=False):
        return f"row {idx + 1} has invalid/non-finite quantity"
    if row["predicted_pct_change"] != "" and not _validate_finite_num_str(row["predicted_pct_change"], MAX_PCT, allow_neg=True):
        return f"row {idx + 1} has invalid/non-finite predicted_pct_change"
    if row["current_price"] != "" and not _validate_finite_num_str(row["current_price"], MAX_PRICE, allow_neg=False):
        return f"row {idx + 1} has invalid/non-finite current_price"
    if row["predicted_price"] != "" and not _validate_finite_num_str(row["predicted_price"], MAX_PRICE, allow_neg=False):
        return f"row {idx + 1} has invalid/non-finite predicted_price"
    if row["order_value"] != "" and not _validate_finite_num_str(row["order_value"], MAX_MONEY, allow_neg=False):
        return f"row {idx + 1} has invalid/non-finite order_value"
    return None


def _validate_quarantine_fields(obj: dict) -> Optional[str]:
    if "quarantine_raw_b64" not in obj:
        if "quarantine_sha256" in obj or "quarantine_note" in obj:
            return "quarantine metadata present without quarantine_raw_b64"
        return None
    b64 = obj["quarantine_raw_b64"]
    if not isinstance(b64, str) or not b64 or len(b64) > (MAX_QUARANTINE_RAW_BYTES * 2):
        return "'quarantine_raw_b64' must be a non-empty bounded base64 string"
    try:
        raw = base64.b64decode(b64.encode("ascii"), validate=True)
    except Exception:
        return "'quarantine_raw_b64' is not valid base64"
    if len(raw) > MAX_QUARANTINE_RAW_BYTES:
        return f"decoded quarantine payload exceeds {MAX_QUARANTINE_RAW_BYTES:,} bytes"
    if "quarantine_sha256" in obj:
        sha = obj["quarantine_sha256"]
        if not isinstance(sha, str) or not _SHA256_HEX_RE.match(sha):
            return "'quarantine_sha256' must be a 64-char lowercase hex SHA-256"
        if hashlib.sha256(raw).hexdigest() != sha:
            return "quarantine SHA-256 mismatch"
    if "quarantine_note" in obj and (not isinstance(obj["quarantine_note"], str) or len(obj["quarantine_note"]) > 512):
        return "'quarantine_note' must be a bounded string"
    return None


def _validate_trade_log_doc(obj) -> Optional[str]:
    if not isinstance(obj, dict):
        return "must be an object"
    exists = obj.get("exists")
    if not isinstance(exists, bool):
        return "'exists' must be a boolean"
    if set(obj) - _TRADE_LOG_WRAPPER_ALLOWED:
        return "contains unsupported keys"
    if obj.get("readable") is False:
        if not exists:
            return "'exists' must be true when 'readable' is false"
        if obj.get("rows") not in (None, []):
            return "unreadable trade log cannot carry rows"
        if "quarantine_raw_b64" in obj:
            return "unreadable trade log cannot carry quarantine bytes"
        if not isinstance(obj.get("error"), str):
            return "unreadable trade log missing error code"
        return None
    if not {"exists", "fieldnames", "rows"} <= set(obj):
        return "must be an object with keys: exists, fieldnames, rows"
    if obj.get("fieldnames") != list(trade_log.FIELDNAMES):
        return "'fieldnames' must match expected trade log columns"
    rows = obj.get("rows")
    if not isinstance(rows, list) or len(rows) > MAX_TRADE_LOG_ROWS:
        return f"'rows' must be a list of at most {MAX_TRADE_LOG_ROWS:,} entries"
    if not exists and (rows or "quarantine_raw_b64" in obj):
        return "absent trade log cannot carry rows or quarantine data"
    why_q = _validate_quarantine_fields(obj)
    if why_q:
        return why_q
    for idx, row in enumerate(rows):
        why = _validate_trade_log_row(row, idx)
        if why:
            return why
    return None


def _prepare_paper_state(state: dict) -> dict:
    prepared = {
        "cash": float(state["cash"]),
        "holdings": {
            sym: int(q) if isinstance(q, int) and not isinstance(q, bool) else float(q)
            for sym, q in state["holdings"].items()
        },
        "avg_price": {sym: float(px) for sym, px in state.get("avg_price", {}).items()},
    }
    if state.get("day_start") is not None:
        prepared["day_start"] = {
            "date": state["day_start"]["date"],
            "value": float(state["day_start"]["value"]),
        }
    return prepared


def _read_paper_snapshot_locked() -> tuple[dict, Optional[int]]:
    """Read raw paper portfolio WITHOUT creating missing files (must hold `paper_broker._STATE_LOCK`)."""
    path = config.PAPER_PORTFOLIO_PATH
    raw = paper_broker._read_bytes(path)
    if raw is None:
        return {"exists": False, "state": None}, None
    try:
        state = paper_broker._parse_state(raw, path)
    except paper_broker.PaperStateError:
        raise json_store.StateUnreadable(
            "The saved paper portfolio file is unreadable or malformed. It has not been changed."
        ) from None
    snap = {"exists": True, "state": copy.deepcopy(state)}
    why = _validate_paper_portfolio(snap)
    if why:
        raise json_store.StateUnreadable(
            f"The saved paper portfolio file failed validation ({why}). It has not been changed."
        )
    return snap, len(raw)


def _read_trade_log_snapshot_locked(*, max_bytes: int = MAX_TRADE_LOG_BYTES) -> tuple[dict, Optional[int]]:
    """Read trade log WITHOUT creating missing files (must hold `trade_log._LOG_LOCK`)."""
    path = config.TRADE_LOG_PATH
    try:
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
    except FileNotFoundError:
        return {"exists": False, "fieldnames": list(trade_log.FIELDNAMES), "rows": []}, None
    except OSError as exc:
        raise json_store.StorageError(f"Could not read the trade log ({type(exc).__name__}).") from None
    rows, has_damaged = _parse_for_json_export(raw)
    snap: dict = {"exists": True, "fieldnames": list(trade_log.FIELDNAMES), "rows": rows}
    if has_damaged:
        if len(raw) > MAX_QUARANTINE_RAW_BYTES:
            raise json_store.StoreError(
                f"Damaged trade log exceeds the {MAX_QUARANTINE_RAW_BYTES:,}-byte quarantine cap for JSON backup; "
                "use /api/v2/portfolio/trade-log.csv?raw=1.",
                "too_large",
                status=413,
            )
        snap["quarantine_raw_b64"] = base64.b64encode(raw).decode("ascii")
        snap["quarantine_sha256"] = hashlib.sha256(raw).hexdigest()
        snap["quarantine_note"] = (
            "Raw trade log bytes quarantined verbatim because the file contained damaged or non-conforming CSV data."
        )
    return snap, len(raw)


def trading_status() -> dict:
    """Non-sensitive state of paper portfolio & trade log (never reveals paths or creates files)."""
    with paper_broker._STATE_LOCK:
        with trade_log._LOG_LOCK:
            try:
                p_snap, p_bytes = _read_paper_snapshot_locked()
                if not p_snap["exists"]:
                    p_status = {"exists": False, "readable": True}
                else:
                    holdings = p_snap["state"].get("holdings", {})
                    open_positions = sum(1 for v in holdings.values() if float(v) > 0)
                    p_status = {"exists": True, "readable": True, "bytes": p_bytes, "positions": open_positions}
            except json_store.StoreError as e:
                p_status = {"exists": True, "readable": False, "error": e.code}

            try:
                t_snap, t_bytes = _read_trade_log_snapshot_locked(max_bytes=MAX_TRADE_LOG_BYTES)
                if not t_snap["exists"]:
                    t_status = {"exists": False, "readable": True}
                else:
                    t_status = {
                        "exists": True,
                        "readable": True,
                        "bytes": t_bytes,
                        "rows": len(t_snap["rows"]),
                    }
                    if "quarantine_raw_b64" in t_snap:
                        t_status["has_quarantined_data"] = True
            except json_store.StoreError as e:
                try:
                    raw_size = os.path.getsize(config.TRADE_LOG_PATH)
                except OSError:
                    raw_size = None
                t_status = {"exists": True, "readable": False, "error": e.code}
                if raw_size is not None:
                    t_status["bytes"] = raw_size

    return {"paper_portfolio": p_status, "trade_log": t_status}


def trading_readable() -> bool:
    """For the public /api/ready: the portfolio is valid and the trade log opens. trading_status() is not used there because
    it parses the whole log and calls one that is too big for a JSON backup unreadable, although the app still uses it."""
    try:
        with paper_broker._STATE_LOCK:
            _read_paper_snapshot_locked()
        with open(config.TRADE_LOG_PATH, "rb") as f:
            f.read(1)
    except FileNotFoundError:
        return True
    except (json_store.StoreError, OSError):
        return False
    return True


def storage_status() -> dict:
    """Storage status keeping `stores` key unchanged for v1 compatibility and adding `trading`."""
    base = workstation_backup.storage_status()
    base["trading"] = trading_status()
    return base


def _compact_restore_wire_bytes(backup_obj: dict) -> int:
    body = json.dumps({"backup": backup_obj, "replace": True}, separators=(",", ":"), ensure_ascii=False)
    return len(body.encode("utf-8"))


def export(*, include_workstation: bool = True, include_trading: bool = True) -> dict:
    """Create a version-2 backup dict cleanly without blocking workstation stores on trading failures."""
    if not include_workstation and not include_trading:
        raise ValueError("At least one of include_workstation or include_trading must be true.")
    out: dict = {
        "format": FORMAT,
        "version": VERSION,
        "exported_at": json_store.now_iso(),
    }
    warnings: list[str] = []
    parts: list[str] = []

    if include_workstation:
        v1 = workstation_backup.export()
        out["stores"] = v1["stores"]
        parts.append("watchlists, screener presets, alerts (with alert history), research notes/theses/snapshots")

    if include_trading:
        p_err: Optional[json_store.StoreError] = None
        t_err: Optional[json_store.StoreError] = None
        p_snap: Optional[dict] = None
        t_snap: Optional[dict] = None
        with paper_broker._STATE_LOCK:
            with trade_log._LOG_LOCK:
                try:
                    p_snap, _ = _read_paper_snapshot_locked()
                except json_store.StoreError as exc:
                    p_err = exc
                try:
                    t_snap, _ = _read_trade_log_snapshot_locked(max_bytes=MAX_TRADE_LOG_BYTES)
                except json_store.StoreError as exc:
                    t_err = exc

        if p_err is not None and t_err is not None and not include_workstation:
            raise p_err
        if p_err is not None and not include_workstation and (t_snap is None or not t_snap.get("exists")):
            raise p_err
        if t_err is not None and not include_workstation and (p_snap is None or not p_snap.get("exists")):
            raise t_err

        if p_err is not None:
            out["paper_portfolio"] = {
                "exists": True, "readable": False, "error": p_err.code, "message": str(p_err),
            }
            warnings.append(f"Paper portfolio could not be included ({p_err.code}): {p_err}")
        else:
            out["paper_portfolio"] = p_snap

        if t_err is not None:
            out["trade_log"] = {
                "exists": True, "readable": False, "error": t_err.code, "message": str(t_err),
                "fieldnames": list(trade_log.FIELDNAMES), "rows": [],
            }
            warnings.append(
                f"Trade log could not be included ({t_err.code}): {t_err} "
                f"Use /api/v2/portfolio/trade-log.csv?raw=1 for export-only archival download "
                f"(large CSVs beyond JSON limits cannot be auto-restored)."
            )
        else:
            out["trade_log"] = t_snap
            if "quarantine_raw_b64" in t_snap:
                warnings.append(
                    "Trade log contained crash-truncated or non-conforming rows; valid rows remain in 'rows' "
                    "and the exact original raw bytes are preserved in 'quarantine_raw_b64'."
                )

        if _compact_restore_wire_bytes(out) > MAX_BACKUP_BYTES and out["trade_log"].get("readable", True):
            out["trade_log"] = {
                "exists": True, "readable": False, "error": "too_large",
                "message": (
                    f"Trade log exceeds the {MAX_BACKUP_BYTES // 1_000_000}.0 MB restore limit when combined with "
                    f"workstation stores; use /api/v2/portfolio/trade-log.csv?raw=1 for export-only download "
                    f"(not auto-restorable via Restore)."
                ),
                "fieldnames": list(trade_log.FIELDNAMES), "rows": [],
            }
            warnings.append(out["trade_log"]["message"])

        parts.append("paper portfolio state and raw trade log")

    out["contents"] = "Backup of " + " and ".join(parts) + ". Excludes quotes, credentials, secrets, and paths."
    if warnings:
        out["warnings"] = warnings
    return out


def _snapshot_csv_to_temp_for_stream() -> tuple[Optional[tempfile.SpooledTemporaryFile], int]:
    """Under `_LOG_LOCK`, copy raw CSV bytes (without loading into dicts) to a SpooledTemporaryFile (1 MB in RAM)."""
    path = config.TRADE_LOG_PATH
    with trade_log._LOG_LOCK:
        if not os.path.exists(path):
            return None, 0
        size = os.path.getsize(path)
        if size > MAX_CSV_EXPORT_BYTES:
            raise json_store.StoreError(
                f"The trade log exceeds the {MAX_CSV_EXPORT_BYTES:,}-byte streaming CSV limit.",
                "too_large",
                status=413,
            )
        spool = tempfile.SpooledTemporaryFile(max_size=1_048_576, mode="w+b")
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    if b"\x00" in chunk:
                        raise json_store.StateUnreadable(
                            "The saved trade log file contains invalid null bytes."
                        )
                    spool.write(chunk)
            spool.seek(0)
            return spool, size
        except BaseException:
            spool.close()
            raise


def _validate_csv_header_and_detect_bom(spool: tempfile.SpooledTemporaryFile) -> tuple[bool, str]:
    head = spool.read(8192)
    spool.seek(0)
    if not head:
        return False, trade_log._FILE_ENCODING
    has_bom = head.startswith(b"\xef\xbb\xbf")
    if has_bom:
        sample_text = head[3:].decode("utf-8", errors="strict")
        enc = "utf-8"
    else:
        enc = trade_log._FILE_ENCODING
        try:
            sample_text = head.decode(enc, errors="strict")
        except UnicodeDecodeError:
            try:
                sample_text = head.decode("utf-8", errors="strict")
                enc = "utf-8"
            except UnicodeDecodeError as exc:
                raise json_store.StateUnreadable(
                    "The saved trade log file is not readable text. It has not been changed."
                ) from exc
    first_line = next(csv.reader(io.StringIO(sample_text, newline="")), None)
    if first_line is not None and first_line != trade_log.FIELDNAMES:
        raise json_store.StateUnreadable(
            "The saved trade log CSV header does not match the expected columns."
        )
    return has_bom, enc


def stream_trade_log_csv(*, raw: bool = False) -> Iterator[bytes]:
    """Stream validated trade-log CSV cleanly (bounded by 50 MB byte limit, ZERO 10k row cap)."""
    spool, size = _snapshot_csv_to_temp_for_stream()
    if spool is None or size == 0:
        if spool is not None:
            spool.close()
        buf = io.StringIO()
        csv.DictWriter(buf, fieldnames=trade_log.FIELDNAMES).writeheader()
        yield buf.getvalue().encode("utf-8")
        return

    try:
        has_bom, enc = _validate_csv_header_and_detect_bom(spool)
        if raw:
            # Genuine forensic raw recovery export: yield exact file bytes verbatim in 64 KB chunks.
            while True:
                chunk = spool.read(65536)
                if not chunk:
                    break
                yield chunk
            return

        # Spreadsheet-safe reporting CSV: stream row-by-row sanitizing formula leads cleanly.
        if has_bom:
            spool.seek(3)
        else:
            spool.seek(0)
        text_stream = io.TextIOWrapper(spool, encoding=enc, errors="strict", newline="")
        reader = csv.reader(text_stream)
        header = next(reader, None)
        if header is None:
            return
        if header != trade_log.FIELDNAMES:
            raise json_store.StateUnreadable(
                "The saved trade log CSV header does not match the expected columns."
            )
        out_buf = io.StringIO()
        writer = csv.writer(out_buf)
        writer.writerow(header)
        yield out_buf.getvalue().encode("utf-8")
        out_buf.seek(0)
        out_buf.truncate(0)

        for count, cells in enumerate(reader, start=1):
            sanitized = [_sanitize_spreadsheet_cell(c) for c in cells]
            writer.writerow(sanitized)
            if count % 256 == 0:
                yield out_buf.getvalue().encode("utf-8")
                out_buf.seek(0)
                out_buf.truncate(0)
        rem = out_buf.getvalue()
        if rem:
            yield rem.encode("utf-8")
        text_stream.detach()
    finally:
        spool.close()


def export_trade_log_csv_bytes(*, raw: bool = False) -> bytes:
    """Convenience helper returning the complete streamed CSV bytes (still uses 50 MB / 0-row-cap stream)."""
    return b"".join(stream_trade_log_csv(raw=raw))


def _archive_bak_path(path: str, suffix: str = "bak") -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = f"{path}.{suffix}-{stamp}"
    n = 0
    while os.path.exists(candidate):
        n += 1
        candidate = f"{path}.{suffix}-{stamp}-{n}"
    return candidate


def _quarantine_file_path(path: str) -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = f"{path}.quarantine-{stamp}.csv"
    n = 0
    while os.path.exists(candidate):
        n += 1
        candidate = f"{path}.quarantine-{stamp}-{n}.csv"
    return candidate


def _latest_archive_matches(path: str, digest: str) -> bool:
    archives = sorted(glob.glob(glob.escape(path) + ".bak-*"))
    if not archives:
        return False
    try:
        prev = paper_broker._read_bytes(archives[-1])
    except OSError:
        return False
    if prev is None:
        return False
    return hashlib.sha256(prev).hexdigest() == digest


def _prune_old_archives(path: str) -> None:
    """Prune middle generations ONLY after commit succeeds; pin earliest archives[0] + newest (MAX-1)."""
    archives = sorted(glob.glob(glob.escape(path) + ".bak-*"))
    if len(archives) <= MAX_BACKUP_GENERATIONS:
        return
    middle = archives[1 : len(archives) - (MAX_BACKUP_GENERATIONS - 1)]
    for old in middle:
        try:
            os.remove(old)
        except OSError:
            pass


def _rollback_trading(committed_trading: list[dict]) -> tuple[list[str], dict[str, dict]]:
    """Roll back committed trading targets safely; preserve recovery copies whenever main rollback fails."""
    failed: list[str] = []
    per_item: dict[str, dict] = {}
    for item in reversed(committed_trading):
        path = item["path"]
        label = item["kind"]
        main_failed = False
        try:
            if item["raw"] is not None:
                if paper_broker._read_bytes(path) != item["raw"]:
                    paper_broker._atomic_write(path, item["raw"])
            elif os.path.exists(path):
                os.remove(path)
        except (OSError, paper_broker.PaperStateError):
            main_failed = True
            if label not in failed:
                failed.append(label)

        bak_path = path + ".bak"
        if main_failed:
            # R5-1: NEVER revert .bak or delete newly created archives/quarantine when main rollback fails!
            surviving: list[str] = []
            if os.path.exists(bak_path):
                surviving.append(bak_path)
            arch_written = item.get("archive_written")
            if arch_written and os.path.exists(arch_written):
                surviving.append(arch_written)
            else:
                existing_arches = sorted(glob.glob(glob.escape(path) + ".bak-*"))
                if existing_arches:
                    surviving.append(existing_arches[-1])
            q_written = item.get("quarantine_written")
            if q_written and os.path.exists(q_written):
                surviving.append(q_written)
            per_item[label] = {
                "exists": os.path.exists(path),
                "action": "rollback_failed",
                "error": "rollback_failed",
                "preserved_unchanged": False,
                "recovery_copies_retained": bool(surviving),
                "retained_recovery_copies": [os.path.basename(p) for p in surviving],
            }
            continue

        try:
            if item["bak_raw"] is not None:
                if paper_broker._read_bytes(bak_path) != item["bak_raw"]:
                    paper_broker._atomic_write(bak_path, item["bak_raw"])
            elif item["had_bak"] is False and os.path.exists(bak_path):
                os.remove(bak_path)
        except OSError:
            if f"{label}.bak" not in failed:
                failed.append(f"{label}.bak")
        for extra_file in (item.get("archive_written"), item.get("quarantine_written")):
            if extra_file and os.path.exists(extra_file):
                try:
                    os.remove(extra_file)
                except OSError:
                    if f"{label}_extra" not in failed:
                        failed.append(f"{label}_extra")
        if item["kind"] == "trade_log":
            abs_p = os.path.abspath(path)
            if item["prev_size_entry"] is None:
                trade_log._SIZE_AFTER_OUR_LAST_WRITE.pop(abs_p, None)
            else:
                trade_log._SIZE_AFTER_OUR_LAST_WRITE[abs_p] = item["prev_size_entry"]

        aux_failed = (f"{label}.bak" in failed) or (f"{label}_extra" in failed)
        surviving_ok: list[str] = []
        if aux_failed:
            if os.path.exists(bak_path):
                surviving_ok.append(bak_path)
            existing_arches = sorted(glob.glob(glob.escape(path) + ".bak-*"))
            if existing_arches:
                surviving_ok.append(existing_arches[-1])
        per_item[label] = {
            "exists": os.path.exists(path),
            "action": "rollback_incomplete" if aux_failed else "rolled_back",
            "preserved_unchanged": not aux_failed,
            **({"recovery_copies_retained": bool(surviving_ok),
                "retained_recovery_copies": [os.path.basename(p) for p in surviving_ok]}
               if aux_failed else {}),
        }
    return failed, per_item


def _row_sort_key(row: dict) -> str:
    ts = row.get("timestamp", "")
    return ts[:-1] + "+00:00" if ts.endswith("Z") else ts


def _is_filled_paper_row(row: dict) -> bool:
    return (
        (row.get("mode") or "").strip().lower() == "paper"
        and (row.get("status") or "").strip().upper() == "FILLED"
    )


class _BoundedCsvByteReader(io.RawIOBase):
    """Streaming binary reader enforcing max_bytes, zero NUL bytes, and EOF quote parity in O(1) RAM."""

    def __init__(self, raw_file, max_bytes: int, initial_bytes: int = 0):
        self._f = raw_file
        self._max_bytes = max_bytes
        self._bytes_read = initial_bytes
        self.quote_parity = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        chunk = self._f.read(len(b))
        n = len(chunk)
        if n == 0:
            return 0
        self._bytes_read += n
        if self._bytes_read > self._max_bytes:
            raise json_store.StoreError(
                f"Cannot safely inspect existing trade log (> {self._max_bytes:,} bytes); "
                f"export raw CSV manually before restoring.",
                "too_large",
                status=413,
            )
        if b"\x00" in chunk:
            raise json_store.StateUnreadable(
                "Cannot safely merge restore because the existing trade log contains null bytes; "
                "resolve or export it before restoring."
            )
        self.quote_parity ^= (chunk.count(b'"') & 1)
        b[:n] = chunk
        return n


def _stream_inspect_existing_log_for_restore(
    path: str,
    *,
    max_bytes: int = MAX_EXISTING_LOG_RESTORE_BYTES,
    today_str: Optional[str] = None,
    retain_paper_fills_tail: Optional[int] = None,
) -> tuple[list[dict], list[dict], int]:
    """Stream-validate an existing disk log up to `max_bytes`; returns `(preserved_rows, tail_paper_fills, total_rows)`."""
    try:
        size = os.path.getsize(path)
    except FileNotFoundError:
        return [], [], 0
    except OSError as exc:
        raise json_store.StateUnreadable(
            f"Cannot safely inspect existing trade log ({type(exc).__name__})."
        ) from None
    if size > max_bytes:
        raise json_store.StoreError(
            f"Cannot safely inspect existing trade log (> {max_bytes:,} bytes); "
            f"use Raw CSV (export only) instead — large-log restoration beyond limits requires manual recovery.",
            "too_large",
            status=413,
        )
    if size == 0:
        return [], [], 0

    try:
        with open(path, "rb") as probe:
            has_bom = probe.read(3) == b"\xef\xbb\xbf"
    except OSError as exc:
        raise json_store.StateUnreadable(
            f"Cannot safely inspect existing trade log ({type(exc).__name__})."
        ) from None

    default_enc = trade_log._FILE_ENCODING
    if has_bom:
        encodings = ("utf-8",)
    elif default_enc.lower().replace("-", "") != "utf8":
        encodings = (default_enc, "utf-8")
    else:
        encodings = ("utf-8",)

    ts_idx = trade_log.FIELDNAMES.index("timestamp")
    ticker_idx = trade_log.FIELDNAMES.index("ticker")
    action_idx = trade_log.FIELDNAMES.index("action")
    mode_idx = trade_log.FIELDNAMES.index("mode")
    qty_idx = trade_log.FIELDNAMES.index("quantity")
    px_idx = trade_log.FIELDNAMES.index("current_price")
    status_idx = trade_log.FIELDNAMES.index("status")
    day = today_str or _dt.date.today().isoformat()

    for idx_enc, enc in enumerate(encodings):
        try:
            with open(path, "rb") as raw_f:
                if has_bom:
                    raw_f.seek(3)
                bounded = _BoundedCsvByteReader(raw_f, max_bytes=max_bytes, initial_bytes=3 if has_bom else 0)
                buffered = io.BufferedReader(bounded, buffer_size=65536)
                text_stream = io.TextIOWrapper(buffered, encoding=enc, errors="strict", newline="")
                try:
                    reader = csv.reader(text_stream)
                    header = next(reader, None)
                    if header is None:
                        if bounded.quote_parity != 0:
                            raise json_store.StateUnreadable(
                                "Cannot safely merge restore because the existing trade log has an unclosed quote."
                            )
                        return [], [], 0
                    if header != trade_log.FIELDNAMES:
                        raise json_store.StateUnreadable(
                            "Cannot safely merge restore because the existing trade log has an unrecognised CSV header."
                        )
                    preserved: list[dict] = []
                    tail_fills: Optional[deque] = (
                        deque(maxlen=retain_paper_fills_tail) if retain_paper_fills_tail else None
                    )
                    total_rows = 0
                    for row_idx, cells in enumerate(reader):
                        if not cells:
                            continue
                        if len(cells) != len(trade_log.FIELDNAMES):
                            raise json_store.StateUnreadable(
                                f"Cannot safely merge restore because existing trade log row {row_idx + 1} is "
                                "malformed/truncated; export raw CSV first so existing audit rows cannot be lost."
                            )
                        total_rows += 1
                        mode_val = (cells[mode_idx] or "").strip().lower()
                        if mode_val == "live" or (cells[ts_idx] or "").startswith(day):
                            preserved.append(dict(zip(trade_log.FIELDNAMES, cells)))
                        if (
                            tail_fills is not None
                            and mode_val == "paper"
                            and (cells[status_idx] or "").strip().upper() == "FILLED"
                        ):
                            tail_fills.append({
                                "timestamp": cells[ts_idx],
                                "ticker": cells[ticker_idx],
                                "action": cells[action_idx],
                                "mode": cells[mode_idx],
                                "status": cells[status_idx],
                                "quantity": cells[qty_idx],
                                "current_price": cells[px_idx],
                            })
                    if bounded.quote_parity != 0:
                        raise json_store.StateUnreadable(
                            "Cannot safely merge restore because the existing trade log has an unclosed quoted "
                            "field (possibly crash-truncated); export raw CSV first."
                        )
                    return preserved, (list(tail_fills) if tail_fills is not None else []), total_rows
                finally:
                    try:
                        text_stream.detach()
                    except Exception:  # noqa: BLE001
                        pass
        except UnicodeDecodeError:
            if idx_enc + 1 < len(encodings):
                continue
            raise json_store.StateUnreadable(
                "The saved trade log file is not readable text. It has not been changed."
            ) from None
        except csv.Error as exc:
            raise json_store.StateUnreadable(
                f"Cannot safely merge restore because the existing trade log could not be parsed ({type(exc).__name__})."
            ) from None
        except OSError as exc:
            raise json_store.StateUnreadable(
                f"Cannot safely inspect existing trade log ({type(exc).__name__})."
            ) from None
    raise json_store.StateUnreadable("The saved trade log file is not readable text. It has not been changed.")


def _parse_existing_log_for_restore(raw: bytes) -> list[dict]:
    """Strictly parse an in-memory existing log slice (bounded by `MAX_EXISTING_LOG_RESTORE_BYTES`)."""
    if len(raw) > MAX_EXISTING_LOG_RESTORE_BYTES:
        raise json_store.StoreError(
            f"Cannot safely inspect existing trade log (> {MAX_EXISTING_LOG_RESTORE_BYTES:,} bytes); "
            f"use Raw CSV (export only) instead.",
            "too_large",
            status=413,
        )
    if not raw:
        return []
    text, _ = _decode_csv_bytes(raw)
    if "\x00" in text:
        raise json_store.StateUnreadable(
            "Cannot safely merge restore because the existing trade log contains null bytes; "
            "resolve or export it before restoring."
        )
    if (text.count('"') % 2) == 1:
        raise json_store.StateUnreadable(
            "Cannot safely merge restore because the existing trade log has an unclosed quoted field."
        )
    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        header = next(reader, None)
        if header is None:
            return []
        if header != trade_log.FIELDNAMES:
            raise json_store.StateUnreadable(
                "Cannot safely merge restore because the existing trade log has an unrecognised CSV header."
            )
        rows: list[dict] = []
        for idx, cells in enumerate(reader):
            if not cells:
                continue
            if len(cells) != len(trade_log.FIELDNAMES):
                raise json_store.StateUnreadable(
                    f"Cannot safely merge restore because existing trade log row {idx + 1} is malformed/truncated; "
                    "export raw CSV first so existing audit rows cannot be lost."
                )
            rows.append(dict(zip(trade_log.FIELDNAMES, cells)))
        return rows
    except csv.Error as exc:
        raise json_store.StateUnreadable(
            f"Cannot safely merge restore because the existing trade log could not be parsed ({type(exc).__name__})."
        ) from None


def _merge_trade_log_rows(existing_rows: list[dict], backup_rows: list[dict]) -> tuple[list[dict], dict]:
    """Preserve all `mode=live` and today's rows across restore cleanly without duplication."""
    today_str = _dt.date.today().isoformat()
    preserved: list[dict] = []
    live_cnt = 0
    today_cnt = 0
    for row in existing_rows:
        is_live = (row.get("mode") or "").strip().lower() == "live"
        is_today = (row.get("timestamp") or "").startswith(today_str)
        if is_live or is_today:
            preserved.append(row)
            if is_live:
                live_cnt += 1
            if is_today:
                today_cnt += 1

    preserved_counter = Counter(tuple(r[k] for k in trade_log.FIELDNAMES) for r in preserved)
    backup_paper_counter = Counter(
        tuple(r[k] for k in trade_log.FIELDNAMES) for r in backup_rows if _is_filled_paper_row(r)
    )
    extra_disk_paper_fills = 0
    for row in preserved:
        if _is_filled_paper_row(row):
            key = tuple(row[k] for k in trade_log.FIELDNAMES)
            if backup_paper_counter[key] > 0:
                backup_paper_counter[key] -= 1
            else:
                extra_disk_paper_fills += 1

    merged = list(preserved)
    added_from_backup = 0
    for row in backup_rows:
        key = tuple(row[k] for k in trade_log.FIELDNAMES)
        if preserved_counter[key] > 0:
            preserved_counter[key] -= 1
            continue
        merged.append(row)
        added_from_backup += 1

    merged.sort(key=_row_sort_key)
    stats = {
        "preserved_live_rows": live_cnt,
        "preserved_today_rows": today_cnt,
        "restored_backup_rows": added_from_backup,
        "total_rows": len(merged),
        "extra_disk_paper_fills": extra_disk_paper_fills,
    }
    return merged, stats


def _validate_v2_payload(payload: dict) -> None:
    extra = set(payload) - _ROOT_KEYS_V2
    if extra:
        raise json_store.StoreError(
            f"Backup contains unsupported top-level fields ({sorted(extra)[0]}).",
            "invalid_backup",
        )
    has_stores = "stores" in payload
    has_paper = "paper_portfolio" in payload
    has_log = "trade_log" in payload
    if not (has_stores or has_paper or has_log):
        raise json_store.StoreError(
            "The backup must include at least one of: stores, paper_portfolio, trade_log.",
            "invalid_backup",
        )
    if has_stores:
        stores = payload["stores"]
        if not isinstance(stores, dict) or not stores or set(stores) - set(workstation_backup.STORES):
            raise json_store.StoreError(
                "The backup 'stores' must contain one or more of: watchlists, screener_presets, alerts, research.",
                "invalid_backup",
            )
        problems = {name: workstation_backup.STORES[name].validate(doc) for name, doc in stores.items()}
        if (
            "research" in stores
            and not problems.get("research")
            and len(json_store.serialize(stores["research"])) > config.RESEARCH_MAX_BYTES
        ):
            problems["research"] = f"larger than the {config.RESEARCH_MAX_BYTES:,}-byte research limit"
        bad = {k: v for k, v in problems.items() if v}
        if bad:
            name, why = sorted(bad.items())[0]
            raise json_store.StoreError(
                f"Nothing was restored: the {name.replace('_', ' ')} in this backup are not usable ({why}).",
                "invalid_backup",
            )
    if has_paper:
        why = _validate_paper_portfolio(payload["paper_portfolio"])
        if why:
            raise json_store.StoreError(
                f"Nothing was restored: the paper portfolio in this backup is not usable ({why}).",
                "invalid_backup",
            )
    if has_log:
        why = _validate_trade_log_doc(payload["trade_log"])
        if why:
            raise json_store.StoreError(
                f"Nothing was restored: the trade log in this backup is not usable ({why}).",
                "invalid_backup",
            )


def _same_portfolio_economics(a: dict, b: dict) -> bool:
    if not math.isclose(float(a.get("cash", 0.0)), float(b.get("cash", 0.0)), rel_tol=1e-9, abs_tol=1e-4):
        return False
    ha = {s: float(q) for s, q in a.get("holdings", {}).items() if float(q) > 0}
    hb = {s: float(q) for s, q in b.get("holdings", {}).items() if float(q) > 0}
    if set(ha) != set(hb):
        return False
    for sym in ha:
        if not math.isclose(ha[sym], hb[sym], rel_tol=1e-9, abs_tol=1e-6):
            return False
        pa = float(a.get("avg_price", {}).get(sym, 0.0))
        pb_val = float(b.get("avg_price", {}).get(sym, 0.0))
        if not math.isclose(pa, pb_val, rel_tol=1e-6, abs_tol=1e-4):
            return False
    return True


def _assess_trading_reconciliation(
    *,
    effective_paper_state: Optional[dict],
    effective_trade_rows: list[dict],
    backup_has_coherent_pair: bool,
    backup_paper_state: Optional[dict],
    backup_trade_rows: list[dict],
    extra_disk_paper_fills: int,
    pre_disk_paper_state: Optional[dict] = None,
    retained_disk_log: bool = False,
) -> dict:
    """Distinguish inherited mismatches (backup or pre-existing unchanged pair) from restore-introduced conflicts."""
    if effective_paper_state is None or not effective_trade_rows:
        return {"status": "skipped", "inherited_from_backup": False}
    import portfolio_analytics
    post_rec = portfolio_analytics.reconcile(effective_paper_state, effective_trade_rows)
    if post_rec.get("status") != "inconsistent":
        return {
            "status": post_rec.get("status"),
            "inherited_from_backup": False,
            "reason": post_rec.get("reason"),
        }

    # Case A: Both portfolio & trade_log came from backup without extra merged disk paper fills.
    if backup_has_coherent_pair and backup_paper_state is not None and extra_disk_paper_fills == 0:
        backup_rec = portfolio_analytics.reconcile(backup_paper_state, backup_trade_rows)
        if backup_rec.get("status") == "inconsistent":
            return {
                "status": "inconsistent",
                "inherited_from_backup": True,
                "reason": backup_rec.get("reason", "Inherited reconciliation mismatch in source backup."),
            }

    # Case B (R5-2): Portfolio restored onto retained disk log whose pre-existing state ALREADY held this exact mismatch.
    if (
        retained_disk_log
        and backup_paper_state is not None
        and pre_disk_paper_state is not None
        and _same_portfolio_economics(_prepare_paper_state(pre_disk_paper_state), backup_paper_state)
    ):
        pre_rec = portfolio_analytics.reconcile(pre_disk_paper_state, effective_trade_rows)
        if pre_rec.get("status") == "inconsistent":
            return {
                "status": "inconsistent",
                "inherited_from_backup": False,
                "inherited_from_existing": True,
                "reason": pre_rec.get("reason", "Pre-existing reconciliation mismatch retained on disk."),
            }

    raise json_store.Conflict(
        f"Restore of the trading section was refused because applying it with local trading state would "
        f"introduce a reconciliation conflict ({post_rec.get('reason', 'mismatch')}). Existing trading files were not changed.",
        code="reconciliation_conflict",
    )


def _write_and_verify_recovery_copy(dest_path: str, raw_bytes: bytes, label: str) -> None:
    """N10: write recovery copy atomically and verify written bytes match verbatim before destructive replacement."""
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    paper_broker._atomic_write(dest_path, raw_bytes)
    written = paper_broker._read_bytes(dest_path)
    if written is None or len(written) != len(raw_bytes) or hashlib.sha256(written).hexdigest() != expected_sha:
        raise json_store.StorageError(
            f"Verification of recovery copy ({label}) failed; destructive trading replacement refused."
        )


def _clear_analytics_cache() -> None:
    try:
        import portfolio_analytics
        with portfolio_analytics._cache_lock:
            portfolio_analytics._CACHE.clear()
    except Exception:  # noqa: BLE001
        pass


def restore(payload, replace, *, delete_absent: bool = False) -> dict:
    """Validate and transactionally restore a v1/v2 backup with independent workstation vs trading boundaries."""
    if replace is not True:
        raise json_store.StoreError(
            "Restoring replaces your current workstation data and any trading state in the backup. "
            "Send replace: true to confirm.",
            "confirmation_required",
        )
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        raise json_store.StoreError(
            "This is not a workstation backup file (format not recognised).",
            "invalid_backup",
        )
    ver = payload.get("version")
    if isinstance(ver, bool) or ver not in SUPPORTED_VERSIONS:
        raise json_store.StoreError(
            "This backup file version is not supported (expected version 1 or 2).",
            "invalid_backup",
        )
    if ver == 1:
        if "paper_portfolio" in payload or "trade_log" in payload:
            raise json_store.StoreError(
                "Version 1 backups cannot contain paper_portfolio or trade_log fields.",
                "invalid_backup",
            )
        return workstation_backup.restore(payload, replace)

    _validate_v2_payload(payload)

    stores = payload.get("stores") or {}
    ordered_names = sorted(stores)
    for name in ordered_names:
        workstation_backup.STORES[name]._maybe_migrate()

    include_paper = "paper_portfolio" in payload
    include_log = "trade_log" in payload
    allow_delete = delete_absent is True
    restore_warnings: list[str] = []

    # ------------------------------------------------------------------ Phase A: Workstation stores (independent unit)
    committed_stores: list[dict] = []
    if ordered_names:
        with ExitStack() as store_stack:
            paths = {name: store_stack.enter_context(workstation_backup.STORES[name].locked()) for name in ordered_names}
            prepared_stores = []
            for name in ordered_names:
                st = workstation_backup.STORES[name]
                path = paths[name]
                raw = st.read_raw(path)
                bak_raw = st.read_raw(path + ".bak")
                existing = st.fresh() if raw is None else st.parse(raw)
                work = copy.deepcopy(stores[name])
                work["revision"] = max(existing["revision"], work.get("revision", 0)) + 1
                why = st.validate(work)
                if why:
                    raise json_store.StoreError(
                        f"Nothing was restored: the {name.replace('_', ' ')} backup could not be prepared ({why}).",
                        "invalid_backup",
                    )
                json_store.serialize(work)
                prepared_stores.append({
                    "name": name, "store": st, "path": path, "raw": raw, "bak_raw": bak_raw,
                    "had_bak": bak_raw is not None, "doc": work,
                })

            try:
                for item in prepared_stores:
                    item["store"]._save(item["path"], item["doc"], item["raw"])
                    committed_stores.append(item)
            except BaseException as exc:
                rb_stores_ok = workstation_backup._rollback_committed(committed_stores)
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                rb_note = (
                    "All prior workstation stores were rolled back; nothing was changed."
                    if rb_stores_ok
                    else "Rollback of workstation stores was incomplete; check .bak copies before continuing."
                )
                if isinstance(exc, json_store.StoreError):
                    raise json_store.StorageError(f"{exc} {rb_note}", status=exc.status) from None
                raise json_store.StorageError(
                    f"Workstation store restore interrupted ({type(exc).__name__}). {rb_note}"
                ) from None

    # ------------------------------------------------------------------ Phase B: Trading section (coordinated unit)
    prepared_trading: list[dict] = []
    skipped_trading: dict = {}
    trading_failure: Optional[dict] = None
    rollback_details_map: dict[str, dict] = {}
    failed_rollback_list: list[str] = []
    reconciliation_info: dict = {"status": "skipped", "inherited_from_backup": False}
    trading_requested = [k for k, inc in (("paper_portfolio", include_paper), ("trade_log", include_log)) if inc]

    if include_paper or include_log:
        import portfolio_analytics
        p_path = config.PAPER_PORTFOLIO_PATH
        t_path = config.TRADE_LOG_PATH
        p_disk_exists = os.path.exists(p_path)
        t_disk_exists = os.path.exists(t_path)

        try:
            # Lock-free pre-check on oversized existing trade log before acquiring trading locks (N9).
            if t_disk_exists:
                try:
                    t_pre_size = os.path.getsize(t_path)
                except OSError:
                    t_pre_size = 0
                t_spec_tmp = payload.get("trade_log") or {}
                t_needs_disk_write = include_log and t_spec_tmp.get("readable", True) and (
                    t_spec_tmp.get("exists") or allow_delete
                )
                p_spec_tmp = payload.get("paper_portfolio") or {}
                p_replaces_over_kept_log = (
                    include_paper and p_spec_tmp.get("readable", True) and p_spec_tmp.get("exists")
                    and not (include_log and t_spec_tmp.get("readable", True) and t_spec_tmp.get("exists"))
                )
                if (t_needs_disk_write or p_replaces_over_kept_log) and t_pre_size > MAX_EXISTING_LOG_RESTORE_BYTES:
                    msg_big = (
                        f"Existing trade log ({t_pre_size:,} bytes) exceeds the {MAX_EXISTING_LOG_RESTORE_BYTES:,}-byte "
                        f"restore limit; use Raw CSV (export only) instead."
                    )
                    if p_replaces_over_kept_log and not t_needs_disk_write:
                        reconciliation_info = {"status": "not_assessed", "reason": msg_big}
                    raise json_store.StoreError(msg_big, "too_large", status=413)

            with ExitStack() as trade_stack:
                trade_stack.enter_context(paper_broker._STATE_LOCK)
                trade_stack.enter_context(trade_log._LOG_LOCK)

                p_disk_raw = paper_broker._read_bytes(p_path)
                p_disk_exists = p_disk_raw is not None
                t_disk_exists = os.path.exists(t_path)

                pre_disk_paper_state: Optional[dict] = None
                if p_disk_raw is not None:
                    try:
                        pre_disk_paper_state = paper_broker._parse_state(p_disk_raw, p_path)
                    except paper_broker.PaperStateError:
                        pre_disk_paper_state = None

                effective_paper_state: Optional[dict] = None
                effective_trade_rows: list[dict] = []
                backup_paper_state: Optional[dict] = None
                backup_trade_rows: list[dict] = []
                will_write_paper = False
                will_write_log = False
                retained_disk_log = False
                extra_disk_paper_fills = 0

                if include_paper:
                    p_spec = payload["paper_portfolio"]
                    if p_spec.get("readable") is False:
                        skipped_trading["paper_portfolio"] = {"exists": p_disk_exists, "action": "skipped_unreadable_in_backup"}
                        restore_warnings.append("Paper portfolio in backup was marked unreadable; live paper portfolio left unchanged.")
                        effective_paper_state = pre_disk_paper_state
                    elif not p_spec["exists"]:
                        if p_disk_raw is None:
                            skipped_trading["paper_portfolio"] = {"exists": False, "action": "already_absent"}
                        elif not allow_delete:
                            skipped_trading["paper_portfolio"] = {"exists": True, "action": "preserved_existing"}
                            restore_warnings.append(
                                "Backup indicated no paper portfolio existed; existing local paper portfolio was preserved "
                                "(pass delete_absent: true to remove it)."
                            )
                            effective_paper_state = pre_disk_paper_state
                        else:
                            p_bak_raw = paper_broker._read_bytes(p_path + ".bak")
                            prepared_trading.append({
                                "kind": "paper_portfolio", "path": p_path, "raw": p_disk_raw, "bak_raw": p_bak_raw,
                                "had_bak": p_bak_raw is not None, "new_bytes": None, "state": None,
                                "exists": False, "action": "deleted", "prev_size_entry": None,
                            })
                    else:
                        p_bak_raw = paper_broker._read_bytes(p_path + ".bak")
                        p_state = _prepare_paper_state(p_spec["state"])
                        p_new_bytes = paper_broker._serialize(p_state)
                        effective_paper_state = p_state
                        backup_paper_state = p_state
                        will_write_paper = True
                        prepared_trading.append({
                            "kind": "paper_portfolio", "path": p_path, "raw": p_disk_raw, "bak_raw": p_bak_raw,
                            "had_bak": p_bak_raw is not None, "new_bytes": p_new_bytes, "state": p_state,
                            "exists": True, "action": "restored", "prev_size_entry": None,
                        })
                else:
                    effective_paper_state = pre_disk_paper_state

                if include_log:
                    t_spec = payload["trade_log"]
                    if t_spec.get("readable") is False:
                        skipped_trading["trade_log"] = {"exists": t_disk_exists, "action": "skipped_unreadable_in_backup"}
                        restore_warnings.append("Trade log in backup was marked unreadable; live trade log left unchanged.")
                        if t_disk_exists and will_write_paper:
                            retained_disk_log = True
                            try:
                                _, effective_trade_rows, _ = _stream_inspect_existing_log_for_restore(
                                    t_path, retain_paper_fills_tail=portfolio_analytics.MAX_TRADE_ROWS
                                )
                            except json_store.StoreError as rec_exc:
                                reconciliation_info = {"status": "not_assessed", "reason": str(rec_exc)}
                                raise
                    elif not t_spec["exists"]:
                        if not t_disk_exists:
                            skipped_trading["trade_log"] = {"exists": False, "action": "already_absent"}
                        elif not allow_delete:
                            skipped_trading["trade_log"] = {"exists": True, "action": "preserved_existing"}
                            restore_warnings.append(
                                "Backup indicated no trade log existed; existing local trade log was preserved "
                                "(pass delete_absent: true to remove it)."
                            )
                            if will_write_paper:
                                retained_disk_log = True
                                try:
                                    _, effective_trade_rows, _ = _stream_inspect_existing_log_for_restore(
                                        t_path, retain_paper_fills_tail=portfolio_analytics.MAX_TRADE_ROWS
                                    )
                                except json_store.StoreError as rec_exc:
                                    reconciliation_info = {"status": "not_assessed", "reason": str(rec_exc)}
                                    raise
                        else:
                            if os.path.getsize(t_path) > MAX_EXISTING_LOG_RESTORE_BYTES:
                                raise json_store.StoreError(
                                    f"Existing trade log exceeds {MAX_EXISTING_LOG_RESTORE_BYTES:,}-byte safety limit for deletion backup.",
                                    "too_large",
                                    status=413,
                                )
                            abs_t = os.path.abspath(t_path)
                            prepared_trading.append({
                                "kind": "trade_log", "path": t_path, "raw": None, "bak_raw": None,
                                "had_bak": False, "load_disk_raw": True, "new_bytes": None, "rows": [],
                                "exists": False, "action": "deleted",
                                "prev_size_entry": trade_log._SIZE_AFTER_OUR_LAST_WRITE.get(abs_t),
                            })
                    else:
                        # N1/N9: stream-inspect existing log (<= 10 MB, zero 100k dict builds, fail closed on corruption)
                        preserved_existing, _, existing_total_rows = (
                            _stream_inspect_existing_log_for_restore(t_path) if t_disk_exists else ([], [], 0)
                        )
                        backup_trade_rows = t_spec["rows"]
                        merged_rows, merge_stats = _merge_trade_log_rows(preserved_existing, backup_trade_rows)
                        extra_disk_paper_fills = merge_stats.pop("extra_disk_paper_fills", 0)
                        if merge_stats["preserved_live_rows"] or (
                            existing_total_rows and merge_stats["preserved_today_rows"] > 0
                            and len(merged_rows) > len(backup_trade_rows)
                        ):
                            restore_warnings.append(
                                f"Preserved existing audit rows across restore "
                                f"(live: {merge_stats['preserved_live_rows']}, today: {merge_stats['preserved_today_rows']}) "
                                f"so live audit history and today's daily trade cap remain intact."
                            )
                        t_new_bytes = serialize_trade_log_rows(merged_rows, allow_utf8_fallback=True)
                        effective_trade_rows = merged_rows
                        will_write_log = True
                        quarantine_bytes: Optional[bytes] = None
                        quarantine_target: Optional[str] = None
                        if "quarantine_raw_b64" in t_spec:
                            quarantine_bytes = base64.b64decode(t_spec["quarantine_raw_b64"].encode("ascii"))
                            quarantine_target = _quarantine_file_path(t_path)
                            restore_warnings.append(
                                f"Quarantined raw damaged trade-log bytes verbatim to {os.path.basename(quarantine_target)} "
                                "(excluded from canonical audit log)."
                            )
                        abs_t = os.path.abspath(t_path)
                        prepared_trading.append({
                            "kind": "trade_log", "path": t_path, "raw": None, "bak_raw": None,
                            "had_bak": False, "load_disk_raw": t_disk_exists, "new_bytes": t_new_bytes, "rows": merged_rows,
                            "exists": True, "action": "restored", "merge_stats": merge_stats,
                            "quarantine_bytes": quarantine_bytes, "quarantine_target": quarantine_target,
                            "prev_size_entry": trade_log._SIZE_AFTER_OUR_LAST_WRITE.get(abs_t),
                        })
                elif t_disk_exists and will_write_paper:
                    retained_disk_log = True
                    try:
                        _, effective_trade_rows, _ = _stream_inspect_existing_log_for_restore(
                            t_path, retain_paper_fills_tail=portfolio_analytics.MAX_TRADE_ROWS
                        )
                    except json_store.StoreError as rec_exc:
                        reconciliation_info = {"status": "not_assessed", "reason": str(rec_exc)}
                        raise

                # N9b/R5-2 reconciliation gate: only perform if any trading file will actually be replaced/deleted.
                if prepared_trading:
                    reconciliation_info = _assess_trading_reconciliation(
                        effective_paper_state=effective_paper_state,
                        effective_trade_rows=effective_trade_rows,
                        backup_has_coherent_pair=(will_write_paper and will_write_log),
                        backup_paper_state=backup_paper_state,
                        backup_trade_rows=backup_trade_rows,
                        extra_disk_paper_fills=extra_disk_paper_fills,
                        pre_disk_paper_state=pre_disk_paper_state,
                        retained_disk_log=retained_disk_log,
                    )
                    if reconciliation_info.get("inherited_from_backup"):
                        restore_warnings.append(
                            f"Restored trading data retains an inherited reconciliation mismatch present in the source "
                            f"backup ({reconciliation_info.get('reason', 'mismatch')}). Review Portfolio -> Analytics for details."
                        )
                    elif reconciliation_info.get("inherited_from_existing"):
                        restore_warnings.append(
                            f"Retained trade log already had a pre-existing reconciliation mismatch with this portfolio "
                            f"before restore ({reconciliation_info.get('reason', 'mismatch')}). Review Portfolio -> Analytics for details."
                        )

                # Stage 2 (trading): materialize disk bytes ONLY after Stage 1 checks passed (N9), verify recovery
                # copies BEFORE destructive replacement/deletion (N10), rollback cleanly on failure, prune post-commit (N7).
                committed_trading: list[dict] = []
                stage2_rb_failed = False
                if prepared_trading:
                    for item in prepared_trading:
                        if item.pop("load_disk_raw", False):
                            t_raw = paper_broker._read_bytes(item["path"])
                            t_bak_raw = paper_broker._read_bytes(item["path"] + ".bak")
                            item["raw"] = t_raw
                            item["bak_raw"] = t_bak_raw
                            item["had_bak"] = t_bak_raw is not None
                    try:
                        for item in prepared_trading:
                            committed_trading.append(item)
                            if item["raw"] is not None:
                                try:
                                    _write_and_verify_recovery_copy(
                                        item["path"] + ".bak", item["raw"], f"{item['kind']}.bak"
                                    )
                                except (OSError, paper_broker.PaperStateError, json_store.StorageError) as exc:
                                    raise json_store.StorageError(
                                        f"Required recovery copy creation failed for {item['kind']}.bak ({exc})."
                                    ) from None

                                raw_digest = hashlib.sha256(item["raw"]).hexdigest()
                                if not _latest_archive_matches(item["path"], raw_digest):
                                    try:
                                        arch = _archive_bak_path(item["path"])
                                        _write_and_verify_recovery_copy(
                                            arch, item["raw"], f"{item['kind']} archive"
                                        )
                                        item["archive_written"] = arch
                                    except (OSError, paper_broker.PaperStateError, json_store.StorageError) as exc:
                                        raise json_store.StorageError(
                                            f"Required backup archive creation failed for {item['kind']} ({exc})."
                                        ) from None

                            if item.get("quarantine_bytes") is not None and item.get("quarantine_target"):
                                paper_broker._atomic_write(item["quarantine_target"], item["quarantine_bytes"])
                                item["quarantine_written"] = item["quarantine_target"]
                            if item["new_bytes"] is not None:
                                paper_broker._atomic_write(item["path"], item["new_bytes"])
                            elif os.path.exists(item["path"]):
                                os.remove(item["path"])
                            if item["kind"] == "trade_log":
                                abs_t = os.path.abspath(item["path"])
                                if item["new_bytes"] is not None:
                                    trade_log._SIZE_AFTER_OUR_LAST_WRITE[abs_t] = len(item["new_bytes"])
                                else:
                                    trade_log._SIZE_AFTER_OUR_LAST_WRITE.pop(abs_t, None)
                    except BaseException as exc:
                        failed_trading, rb_details = _rollback_trading(committed_trading)
                        rollback_details_map = rb_details
                        failed_rollback_list = list(failed_trading)
                        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                            raise
                        if not failed_trading:
                            rb_note = "All trading files were rolled back; trading state was not changed."
                            raise json_store.StorageError(
                                f"{exc} {rb_note}" if isinstance(exc, json_store.StoreError)
                                else f"Trading restore interrupted ({type(exc).__name__}). {rb_note}",
                                status=getattr(exc, "status", 500),
                            ) from None

                        stage2_rb_failed = True
                        rb_note = (
                            f"Trading rollback failed for: {', '.join(failed_trading)}; live trading state on disk "
                            f"may differ from pre-restore state, while verified pre-restore recovery copies "
                            f"(.bak / archive) were retained intact."
                        )
                        if not committed_stores:
                            raise json_store.StorageError(
                                f"Trading restore failed ({exc}). {rb_note}",
                                status=getattr(exc, "status", 500),
                            ) from None
                        any_retained = any(
                            bool(v.get("recovery_copies_retained")) for v in rb_details.values()
                        )
                        trading_failure = {
                            "error": "rollback_failed",
                            "status": 500,
                            "message": f"Trading restore failed ({exc}). {rb_note}",
                            "components": trading_requested,
                            "failed_rollback_components": failed_rollback_list,
                            "preserved_unchanged": False,
                            "rollback_attempted": True,
                            "rollback_succeeded": False,
                            "recovery_copies_retained": any_retained,
                        }
                        restore_warnings.append(
                            f"Workstation stores were restored, while trading restore and rollback failed for "
                            f"{', '.join(failed_trading)}; live trading files may differ from pre-restore state, and "
                            f"verified recovery copies were retained intact."
                        )

                    if not stage2_rb_failed:
                        # N7: prune oldest middle generations ONLY AFTER trading Stage 2 commit succeeded!
                        for item in prepared_trading:
                            if item.get("archive_written"):
                                _prune_old_archives(item["path"])
        except json_store.StoreError as exc:
            if not committed_stores:
                raise
            # N9b/N11/N10/N9 boundary (clean refusal/clean rollback only): stores succeeded, trading verified untouched!
            trading_failure = {
                "error": exc.code,
                "status": exc.status,
                "message": str(exc),
                "components": trading_requested,
                "preserved_unchanged": True,
                "rollback_attempted": bool(prepared_trading),
                "rollback_succeeded": True,
            }
            if reconciliation_info.get("status") == "not_assessed":
                restore_warnings.append(
                    f"Reconciliation against the retained disk trade log could not be safely assessed ({exc.code}); "
                    f"valid workstation stores were restored and existing trading files were left unchanged: {exc}"
                )
            else:
                restore_warnings.append(
                    f"Trading restoration was refused ({exc.code}); valid workstation stores were restored and existing "
                    f"trading data was left untouched: {exc}"
                )

    if prepared_trading and trading_failure is None:
        _clear_analytics_cache()

    restored = {
        item["name"]: workstation_backup._count_restored(item["name"], item["doc"])
        for item in committed_stores
    }
    succeeded = [item["name"] for item in committed_stores]
    details = {}

    if trading_failure is not None:
        is_rb_failed = bool(failed_rollback_list)
        for comp in trading_requested:
            if is_rb_failed and comp in rollback_details_map:
                details[comp] = dict(rollback_details_map[comp])
            else:
                comp_exists = os.path.exists(config.PAPER_PORTFOLIO_PATH if comp == "paper_portfolio" else config.TRADE_LOG_PATH)
                details[comp] = {
                    "exists": comp_exists,
                    "action": "rolled_back" if comp in rollback_details_map else "refused",
                    "error": trading_failure["error"],
                    "preserved_unchanged": not is_rb_failed,
                }
        if reconciliation_info.get("status") == "not_assessed":
            details["trading_reconciliation"] = reconciliation_info
        out = {
            "version": VERSION,
            "status": "partial_rollback_failed" if is_rb_failed else "partial",
            "partial": True,
            "preserved_unchanged": not is_rb_failed,
            "rollback_failed": is_rb_failed,
            "restored": restored,
            "succeeded": succeeded,
            "failed": {"trading": trading_failure},
            "details": details,
            "warnings": restore_warnings,
            "note": (
                f"Partial restore with trading rollback failure: valid workstation stores were restored, while trading "
                f"restore failed and rollback failed for {', '.join(failed_rollback_list)}. Live trading state on disk "
                f"may differ from pre-restore state; verified recovery copies (.bak / archive) were retained intact."
                if is_rb_failed else
                "Partial restore completed: valid workstation stores were restored, while the trading section "
                "was refused/rolled back so existing trading data remains unchanged on disk."
            ),
        }
        return out

    details.update(skipped_trading)
    for item in prepared_trading:
        if item["kind"] == "paper_portfolio":
            restored["paper_portfolio"] = len(item["state"]["holdings"]) if item["exists"] else 0
            succeeded.append("paper_portfolio")
            details["paper_portfolio"] = {
                "exists": item["exists"],
                "action": item["action"],
                "cash": item["state"]["cash"] if item["exists"] else None,
                "positions": len(item["state"]["holdings"]) if item["exists"] else 0,
            }
        else:
            ms = item.get("merge_stats", {})
            t_detail = {
                "exists": item["exists"],
                "action": item["action"],
                "rows": len(item["rows"]) if item["exists"] else 0,
                **ms,
            }
            if item.get("quarantine_written"):
                t_detail["quarantine_file"] = os.path.basename(item["quarantine_written"])
            restored["trade_log"] = len(item["rows"]) if item["exists"] else 0
            succeeded.append("trade_log")
            details["trade_log"] = t_detail
    for key in skipped_trading:
        restored.setdefault(key, 0)
    if reconciliation_info.get("status") != "skipped":
        details["trading_reconciliation"] = reconciliation_info

    out = {
        "version": VERSION,
        "status": "complete",
        "partial": False,
        "preserved_unchanged": True,
        "rollback_failed": False,
        "restored": restored,
        "succeeded": succeeded,
        "failed": {},
        "details": details,
        "note": "Replaced trading files retain `.bak`, earliest pre-restore archive, and latest distinct archives. "
                "In-process errors and interrupts trigger rollback, though an abrupt OS/power crash mid-write "
                "across separate local files cannot be kernel-atomic.",
    }
    if restore_warnings:
        out["warnings"] = restore_warnings
    return out
