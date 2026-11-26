"""
trading/order_ledger.py
---------------------------
Idempotent admission and explicit lifecycle for LIVE orders (paper orders do not use it).

Why it exists
-------------
A real broker order cannot be "undone" by this program, and a broker timeout does not mean the order
was not placed. Before this ledger, a double-click, a resubmitted form, a retried CLI run or a timeout
followed by "try again" could reach the broker twice. The ledger makes the admission decision
atomic and durable *before* the broker is contacted, and remembers what happened afterwards.

Order states
------------
    PENDING        reserved; the broker call is in progress (or the process died during it)
    ACKNOWLEDGED   the broker accepted the order (status OPEN/FILLED, usually with an order id)
    REJECTED       the broker explicitly refused it -- it was not executed
    NOT_SUBMITTED  it failed before any request reached the broker -- it was not executed
    UNKNOWN        it MAY have been executed (timeout, lost or unparseable response, 5xx)

    PENDING -> ACKNOWLEDGED | REJECTED | NOT_SUBMITTED | UNKNOWN     (record_outcome, once)
    UNKNOWN -> ACKNOWLEDGED | REJECTED                               (resolve, by an operator)

A PENDING record older than ``config.LIVE_PENDING_STALE_SECONDS`` is reported as UNKNOWN: the process
was interrupted mid-submission and nobody knows what the broker did. Nothing here ever resubmits.

Admission rules (all evaluated in ONE critical section, then the PENDING reservation is persisted)
---------------------------------------------------------------------------------------------------
* Same key, same intent: replay the recorded outcome (or "in progress" while PENDING); never submit again.
* Same key, different intent: refused. A key older than ``LIVE_IDEMPOTENCY_KEY_TTL_SECONDS``: refused.
* Different key, identical intent (mode, broker, ticker, side, quantity):
    - another one PENDING  -> refused ("in progress")
    - another one UNKNOWN  -> refused until an operator resolves it (``python -m trading.order_ledger``)
    - another one ACKNOWLEDGED within ``DUPLICATE_ORDER_WINDOW_SECONDS`` -> refused as a duplicate
* Caller-supplied checks run inside the same critical section (trade_executor uses it for the daily cap
  and the audit-log duplicate check), with the number of today's not-yet-logged PENDING reservations.

Locking: a process-local lock plus an OS advisory lock on ``<ledger>.lock``, so the web server and a CLI
run on the same machine cannot both admit the same order. Lock order: this lock -> trade_log's lock.
The locks are held only for local file work -- never across the broker network call.

Persistence: one JSON document, written atomically (temp file, fsync, os.replace). An unreadable or
structurally invalid ledger raises LedgerError: live orders fail CLOSED and the file is never
overwritten. If recording an outcome fails after the broker call, the record stays PENDING on disk and
therefore becomes UNKNOWN: it keeps blocking identical orders (safe), while the caller still reports the
broker's real answer.

Limits (documented in README "Live-order safety"):
* This is NOT exactly-once execution. The brokers' order APIs used here accept no client idempotency key,
  so the ledger cannot stop a broker from executing an order whose response was lost; it guarantees this
  program does not submit the same intent again until a person has checked the broker.
* The ledger is local state, not the broker's truth. Orders placed elsewhere (broker app, another machine)
  are invisible to it, and an operator's resolution is trusted as entered.
* Single machine only (the OS lock is local; it does not span hosts or network file systems).
"""

import argparse
import copy
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator, Optional

import config
from .brokers.paper_broker import _atomic_write  # same temp -> fsync -> os.replace helper (patched in tests)

PENDING = "PENDING"
ACKNOWLEDGED = "ACKNOWLEDGED"
REJECTED = "REJECTED"
NOT_SUBMITTED = "NOT_SUBMITTED"
UNKNOWN = "UNKNOWN"
STATES = (PENDING, ACKNOWLEDGED, REJECTED, NOT_SUBMITTED, UNKNOWN)
FINAL_STATES = (ACKNOWLEDGED, REJECTED, NOT_SUBMITTED)
_OUTCOMES_FROM = {PENDING: (ACKNOWLEDGED, REJECTED, NOT_SUBMITTED, UNKNOWN)}
_RESOLUTIONS = (ACKNOWLEDGED, REJECTED)

# Admission codes
ADMITTED = "admitted"
REPLAY = "replay"
IN_PROGRESS = "in_progress"
KEY_CONFLICT = "key_conflict"
KEY_EXPIRED = "key_expired"
UNRESOLVED = "unresolved"
DUPLICATE = "duplicate"
BLOCKED = "blocked"

_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]{16,128}\Z")
_REQUIRED_FIELDS = {"key": str, "fingerprint": str, "intent": dict, "state": str, "created_at": (int, float),
                    "updated_at": (int, float), "history": list}
_VERSION = 1
_LOCK = threading.Lock()
_OS_LOCK_TIMEOUT_SECONDS = 10.0
_clock = time.time  # replaced in tests


class LedgerError(RuntimeError):
    """The ledger cannot be read or written safely. Live orders must not proceed (fail closed)."""


class InvalidTransition(LedgerError):
    """A state change that the lifecycle does not allow (e.g. a second outcome for the same order)."""


@dataclass(frozen=True)
class Admission:
    admitted: bool
    code: str
    message: str
    record: Optional[dict]


# --------------------------------------------------------------------------------------------- keys & intents
def new_key() -> str:
    """A fresh random idempotency key (32 URL-safe characters)."""
    return secrets.token_urlsafe(24)


def validate_key(key) -> str:
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ValueError("Invalid idempotency key: use 16-128 characters from A-Z, a-z, 0-9, '_' and '-'.")
    return key


def normalize_intent(intent: dict) -> dict:
    """The order intent a key is bound to. Ticker/side/broker are case-normalised; quantity must be > 0."""
    action = str(intent["action"]).strip().upper()
    if action not in ("BUY", "SELL"):
        raise ValueError(f"Order action must be BUY or SELL, not {intent['action']!r}.")
    quantity = int(intent["quantity"])
    if quantity <= 0 or quantity != float(intent["quantity"]):
        raise ValueError(f"Order quantity must be a positive whole number, not {intent['quantity']!r}.")
    price = intent.get("reference_price")
    return {"mode": str(intent["mode"]).strip().lower(), "broker": str(intent["broker"]).strip().lower(),
            "ticker": str(intent["ticker"]).strip().upper(), "action": action, "quantity": quantity,
            "reference_price": None if price is None else float(price)}


def fingerprint(intent: dict) -> str:
    """SHA-256 of what makes two orders 'the same order'. The reference price is deliberately excluded."""
    n = normalize_intent(intent)
    material = {k: n[k] for k in ("mode", "broker", "ticker", "action", "quantity")}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode("ascii")).hexdigest()


def effective_state(record: dict, now: float = None) -> str:
    """The state to act on: a PENDING record that has gone stale is UNKNOWN (interrupted mid-submission)."""
    now = _clock() if now is None else now
    if record["state"] == PENDING and now - record["updated_at"] > config.LIVE_PENDING_STALE_SECONDS:
        return UNKNOWN
    return record["state"]


# --------------------------------------------------------------------------------------------- persistence
def _path(path: Optional[str]) -> str:
    return path or config.LIVE_ORDER_LEDGER_PATH


@contextmanager
def _os_lock(lock_path: str) -> Iterator[None]:
    """Exclusive advisory lock on a sidecar file (msvcrt on Windows, flock elsewhere)."""
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise LedgerError(f"Could not open the live-order ledger lock file ({type(e).__name__}).") from e
    try:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + _OS_LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise LedgerError("Timed out waiting for the live-order ledger lock "
                                          "(another process is holding it).")
                    time.sleep(0.005)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def _locked(path: str) -> Iterator[None]:
    with _LOCK:
        with _os_lock(path + ".lock"):
            yield


def _corrupt(path: str, why: str) -> LedgerError:
    return LedgerError(f"Live-order ledger {path} is unreadable or incomplete ({why}); refusing to use or "
                       f"overwrite it. Live orders are blocked until the file is inspected or restored.")


def _load(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {"version": _VERSION, "orders": {}}
    except OSError as e:
        raise LedgerError(f"Could not read the live-order ledger {path} ({type(e).__name__}).") from e
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise _corrupt(path, "not valid JSON") from e
    if not isinstance(doc, dict) or doc.get("version") != _VERSION or not isinstance(doc.get("orders"), dict):
        raise _corrupt(path, "unexpected document structure")
    for key, rec in doc["orders"].items():
        if not isinstance(rec, dict):
            raise _corrupt(path, "an order record is not an object")
        for field, typ in _REQUIRED_FIELDS.items():
            if not isinstance(rec.get(field), typ) or isinstance(rec.get(field), bool):
                raise _corrupt(path, f"an order record has a missing or invalid '{field}'")
        if rec["key"] != key or rec["state"] not in STATES:
            raise _corrupt(path, "an order record has an invalid key or state")
    return doc


def _save(path: str, doc: dict) -> None:
    data = json.dumps(doc, indent=2, sort_keys=True).encode("ascii")
    try:
        _atomic_write(path, data)
    except (OSError, ValueError, TypeError) as e:
        raise LedgerError(f"Could not write the live-order ledger {path} ({type(e).__name__}: {e}).") from e


def _prune(doc: dict, now: float) -> None:
    cutoff = now - config.LIVE_ORDER_LEDGER_RETENTION_SECONDS
    for key in [k for k, r in doc["orders"].items() if r["state"] in FINAL_STATES and r["updated_at"] < cutoff]:
        del doc["orders"][key]


def _public(record: dict, now: float) -> dict:
    out = copy.deepcopy(record)
    out["effective_state"] = effective_state(record, now)
    return out


def _is_today(ts: float) -> bool:
    return _dt.datetime.fromtimestamp(ts).date() == _dt.date.fromtimestamp(_clock())


def _age(now: float, ts: float) -> str:
    return f"{max(0, int(now - ts))}s ago"


# --------------------------------------------------------------------------------------------- operations
def admit(key: str, intent: dict, *, extra_check: Callable[[int], Optional[str]] = None,
          path: str = None) -> Admission:
    """Atomically decide whether this order may be sent to the broker, and if so reserve it as PENDING.

    Raises ValueError for an invalid key/intent and LedgerError when the ledger cannot be used (the order
    must then be treated as NOT submitted -- nothing was sent).
    """
    validate_key(key)
    intent = normalize_intent(intent)
    fp = fingerprint(intent)
    path = _path(path)
    with _locked(path):
        doc = _load(path)
        now = _clock()
        orders = doc["orders"]
        rec = orders.get(key)
        if rec is not None:
            pub = _public(rec, now)
            if rec["fingerprint"] != fp:
                i = rec["intent"]
                return Admission(False, KEY_CONFLICT,
                                 f"Idempotency key was already used for a different order ({i['action']} "
                                 f"{i['quantity']} {i['ticker']} via {i['broker']}); refusing. "
                                 f"Use a new key for a new order.", pub)
            if now - rec["created_at"] > config.LIVE_IDEMPOTENCY_KEY_TTL_SECONDS:
                return Admission(False, KEY_EXPIRED,
                                 "This idempotency key has expired; it is neither replayed nor resubmitted. "
                                 "Start a new order if you still want one.", pub)
            state = pub["effective_state"]
            if state == PENDING:
                return Admission(False, IN_PROGRESS, "An order with this idempotency key is already in "
                                                     "progress; it is not being submitted again.", pub)
            return Admission(False, REPLAY, f"This idempotency key was already used: the recorded outcome is "
                                            f"{state}. No new order was submitted.", pub)

        for other in orders.values():
            if other["fingerprint"] != fp:
                continue
            state = effective_state(other, now)
            if state == PENDING:
                return Admission(False, IN_PROGRESS,
                                 f"An identical live order (key {other['key']}) is being submitted right now "
                                 f"({_age(now, other['created_at'])}); not submitting a second one.",
                                 _public(other, now))
            if state == UNKNOWN:
                return Admission(False, UNRESOLVED,
                                 f"An identical live order (key {other['key']}, {_age(now, other['created_at'])}) "
                                 f"has an UNRESOLVED outcome -- it may have been executed. Check your broker "
                                 f"account, then record what happened with `python -m trading.order_ledger "
                                 f"resolve {other['key']} ACKNOWLEDGED|REJECTED` before placing it again.",
                                 _public(other, now))
            window = config.DUPLICATE_ORDER_WINDOW_SECONDS
            if state == ACKNOWLEDGED and window > 0 and now - other["updated_at"] <= window:
                return Admission(False, DUPLICATE,
                                 f"Duplicate order blocked: an identical live order (key {other['key']}) was "
                                 f"acknowledged by the broker {_age(now, other['updated_at'])} (within the "
                                 f"{window}s duplicate window). Set DUPLICATE_ORDER_WINDOW_SECONDS=0 in .env "
                                 f"if you genuinely intend to place repeated identical orders.",
                                 _public(other, now))

        if extra_check is not None:
            pending_today = sum(1 for r in orders.values() if r["state"] == PENDING and _is_today(r["created_at"]))
            reason = extra_check(pending_today)
            if reason:
                return Admission(False, BLOCKED, reason, None)

        rec = {"key": key, "fingerprint": fp, "intent": intent, "state": PENDING, "created_at": now,
               "updated_at": now, "broker_status": "", "broker_order_id": "", "message": "",
               "history": [{"state": PENDING, "at": now, "by": "system"}]}
        orders[key] = rec
        _prune(doc, now)
        _save(path, doc)
        return Admission(True, ADMITTED, "", _public(rec, now))


def _transition(key: str, new_state: str, allowed_from: tuple, by: str, path: str, note: str = "",
                **fields) -> dict:
    path = _path(path)
    with _locked(path):
        doc = _load(path)
        now = _clock()
        rec = doc["orders"].get(key)
        if rec is None:
            raise LedgerError(f"No live order with idempotency key {key} is recorded.")
        current = effective_state(rec, now) if by == "operator" else rec["state"]
        if current not in allowed_from:
            raise InvalidTransition(f"Order {key} is {current}; it cannot become {new_state} "
                                    f"({'only unresolved orders can be resolved' if by == 'operator' else 'its outcome was already recorded'}).")
        rec["state"] = new_state
        rec["updated_at"] = now
        rec.update({k: v for k, v in fields.items() if v is not None})
        entry = {"state": new_state, "at": now, "by": by}
        if note:
            entry["note"] = note
        rec["history"].append(entry)
        _save(path, doc)
        return _public(rec, now)


def record_outcome(key: str, state: str, *, broker_status: str = "", broker_order_id: str = "",
                   message: str = "", path: str = None) -> dict:
    """PENDING -> final/UNKNOWN, exactly once. A second outcome for the same order raises InvalidTransition."""
    if state not in _OUTCOMES_FROM[PENDING]:
        raise ValueError(f"{state!r} is not an order outcome.")
    return _transition(key, state, (PENDING,), "system", path, broker_status=str(broker_status or ""),
                       broker_order_id=str(broker_order_id or ""), message=str(message or "")[:500])


def resolve(key: str, state: str, *, broker_order_id: str = "", note: str = "", path: str = None) -> dict:
    """Operator reconciliation: an UNKNOWN (or stale PENDING) order was checked in the broker account."""
    if state not in _RESOLUTIONS:
        raise ValueError(f"An unresolved order can only be resolved as {' or '.join(_RESOLUTIONS)}.")
    return _transition(key, state, (UNKNOWN,), "operator", path,
                       broker_order_id=broker_order_id or None, note=str(note or "")[:500])


def get(key: str, path: str = None) -> Optional[dict]:
    path = _path(path)
    if not os.path.exists(path):
        return None                     # nothing recorded yet; do not create lock files just to read
    with _locked(path):
        rec = _load(path)["orders"].get(key)
        return None if rec is None else _public(rec, _clock())


def unresolved(path: str = None) -> list:
    """Every order whose outcome is UNKNOWN right now (including stale PENDING), oldest first."""
    path = _path(path)
    if not os.path.exists(path):
        return []
    with _locked(path):
        now = _clock()
        recs = [_public(r, now) for r in _load(path)["orders"].values() if effective_state(r, now) == UNKNOWN]
    return sorted(recs, key=lambda r: r["created_at"])


# --------------------------------------------------------------------------------------------- operator CLI
def _fmt(rec: dict) -> str:
    i = rec["intent"]
    when = _dt.datetime.fromtimestamp(rec["created_at"]).isoformat(timespec="seconds")
    return (f"{rec['key']}  {rec['effective_state']:<13} {i['action']} {i['quantity']} {i['ticker']} via "
            f"{i['broker']}  created {when}  broker_order_id={rec.get('broker_order_id') or '-'}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m trading.order_ledger",
                                description="Inspect and reconcile live orders recorded by this program.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("unresolved", help="list orders whose outcome is UNKNOWN (check these in your broker account)")
    sub.add_parser("list", help="list every recorded live order")
    show = sub.add_parser("show", help="show one order with its full history")
    show.add_argument("key")
    res = sub.add_parser("resolve", help="record what the broker account shows for an UNKNOWN order")
    res.add_argument("key")
    res.add_argument("state", choices=_RESOLUTIONS)
    res.add_argument("--broker-order-id", default="")
    res.add_argument("--note", default="")
    args = p.parse_args(argv)
    try:
        if args.cmd == "unresolved":
            recs = unresolved()
            print("\n".join(_fmt(r) for r in recs) if recs else "No unresolved live orders.")
        elif args.cmd == "list":
            path = _path(None)
            recs = []
            if os.path.exists(path):
                with _locked(path):
                    now = _clock()
                    recs = sorted((_public(r, now) for r in _load(path)["orders"].values()),
                                  key=lambda r: r["created_at"])
            print("\n".join(_fmt(r) for r in recs) if recs else "No live orders recorded.")
        elif args.cmd == "show":
            rec = get(args.key)
            if rec is None:
                print(f"No live order with key {args.key}.")
                return 1
            print(json.dumps(rec, indent=2, sort_keys=True))
        else:
            print(_fmt(resolve(args.key, args.state, broker_order_id=args.broker_order_id, note=args.note)))
    except (LedgerError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
