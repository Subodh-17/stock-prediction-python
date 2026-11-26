"""
watchlists.py -- persistent, server-side watchlists for the workstation (single-user; Sprint 3).

Storage
  One JSON document at config.WATCHLIST_PATH (default ".watchlists.json", gitignored instance state, like the paper
  portfolio). The path comes from configuration only; no request value is ever used to build a file path.

      {"version": 1, "revision": 12, "default_id": "wl_default",
       "watchlists": [{"id": "wl_default", "name": "Default", "symbols": ["NSE:TCS", "AAPL"], "revision": 4,
                       "created_at": "...", "updated_at": "..."}]}

  Symbols are stored in canonical form (see canonical_symbol): "NSE:TCS" / "BSE:TCS" for Indian listings, otherwise
  the Yahoo symbol ("AAPL", "VOD.L", "^GSPC"). Two spellings of the same listing ("TCS.NS", "nse:tcs") are therefore
  the same entry. No market data is stored: prices and indicators always come from the market-data cache.

Integrity
  * Every change is read-modify-write under a process lock AND an OS-level lock on a sidecar file, so two requests
    (threads or processes) can never interleave and lose an update.
  * Writes are atomic: temp file in the same directory, fsync, os.replace. The file is always a complete document.
    The previous valid document is kept as <path>.bak.
  * Optimistic concurrency: each watchlist has a revision. Rename/delete (and, optionally, symbol changes) may send
    the revision they were based on; a stale one is refused with 409 instead of silently overwriting another tab's edit.
  * A file that is not a valid document is NEVER overwritten. Reads report "state_unreadable"; recover() moves the bad
    file aside (<path>.corrupt-<UTC timestamp>), restores the .bak if that is valid, otherwise starts a fresh default.
"""
from __future__ import annotations

import copy
import json
import os
import re
import secrets
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional

import config
import market_data

VERSION = 1
DEFAULT_ID = "wl_default"
DEFAULT_NAME = "Default"
NAME_MAX = 40
SYMBOL_INPUT_MAX = 24            # same bound as the workstation's symbol box
_ID_RE = re.compile(r"^wl_[a-z0-9]{1,24}$")
_NAME_RE = re.compile(r"^[\w .,&()'+#/:-]+$", re.UNICODE)
_LOCK = threading.RLock()
_OS_LOCK_TIMEOUT_SECONDS = 5.0
_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.15)   # Windows: another program may briefly hold the file open


class WatchlistError(Exception):
    """A failure whose message is safe to show to the user. `status` is the HTTP status the API returns."""
    status = 400
    code = "invalid_input"

    def __init__(self, message: str, code: Optional[str] = None, status: Optional[int] = None):
        super().__init__(message)
        if code:
            self.code = code
        if status:
            self.status = status


class NotFound(WatchlistError):
    status, code = 404, "not_found"


class Conflict(WatchlistError):
    status, code = 409, "conflict"


class StateUnreadable(WatchlistError):
    status, code = 503, "state_unreadable"


class StorageError(WatchlistError):
    status, code = 500, "storage_error"


# --------------------------------------------------------------------------------------------- validation
def canonical_symbol(raw) -> str:
    """Validate a symbol (syntax and supported exchange, via market_data.resolve_instrument -- no network) and return
    its canonical stored form. Raises WatchlistError. Existence at the provider is NOT checked here: an unknown ticker
    is stored and later shown as "no data" rather than being guessed about."""
    if not isinstance(raw, str) or not raw.strip():
        raise WatchlistError("A symbol is required.", "invalid_symbol")
    if len(raw.strip()) > SYMBOL_INPUT_MAX:
        raise WatchlistError(f"Symbols are at most {SYMBOL_INPUT_MAX} characters.", "invalid_symbol")
    try:
        inst = market_data.resolve_instrument(raw)
    except market_data.InvalidSymbol as e:
        raise WatchlistError(str(e), "invalid_symbol") from None
    ys = inst.yahoo_symbol
    if ys.endswith(".NS") and inst.exchange == "NSE":
        return "NSE:" + ys[:-3]
    if ys.endswith(".BO") and inst.exchange == "BSE":
        return "BSE:" + ys[:-3]
    return ys


def clean_name(raw) -> str:
    if not isinstance(raw, str):
        raise WatchlistError("A watchlist name is required.", "invalid_name")
    name = " ".join(unicodedata.normalize("NFC", raw).split())
    if not name:
        raise WatchlistError("A watchlist name is required.", "invalid_name")
    if len(name) > NAME_MAX:
        raise WatchlistError(f"Watchlist names are at most {NAME_MAX} characters.", "invalid_name")
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn") for ch in name) or not _NAME_RE.match(name):
        raise WatchlistError("Use letters, digits, spaces and . , & ( ) ' + # / : - in watchlist names.", "invalid_name")
    return name


def _revision_arg(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WatchlistError("revision must be a non-negative integer.", "invalid_input")
    return value


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------------------------- document
def _fresh_doc() -> dict:
    now = _now_iso()
    return {"version": VERSION, "revision": 0, "default_id": DEFAULT_ID,
            "watchlists": [{"id": DEFAULT_ID, "name": DEFAULT_NAME, "symbols": [], "revision": 0,
                            "created_at": now, "updated_at": now}]}


def _validate_doc(doc) -> Optional[str]:
    """None when `doc` is a valid document, else a short reason (never includes file contents)."""
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        return "unexpected document structure or version"
    rev, lists, default_id = doc.get("revision"), doc.get("watchlists"), doc.get("default_id")
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0 or not isinstance(lists, list) or not lists:
        return "missing revision or watchlists"
    if len(lists) > max(config.WATCHLIST_MAX_LISTS, 1) * 2:            # tolerate a lowered limit, refuse absurd files
        return "too many watchlists"
    ids, names = set(), set()
    for wl in lists:
        if not isinstance(wl, dict):
            return "a watchlist is not an object"
        wid, name, syms, wrev = wl.get("id"), wl.get("name"), wl.get("symbols"), wl.get("revision")
        if not isinstance(wid, str) or not _ID_RE.match(wid) or wid in ids:
            return "invalid or duplicate watchlist id"
        try:
            if clean_name(name) != name or name.casefold() in names:
                return "invalid or duplicate watchlist name"
        except WatchlistError:
            return "invalid watchlist name"
        if isinstance(wrev, bool) or not isinstance(wrev, int) or wrev < 0:
            return "invalid watchlist revision"
        if not isinstance(syms, list) or len(syms) > max(config.WATCHLIST_MAX_SYMBOLS, 1) * 2:
            return "invalid symbol list"
        seen = set()
        for s in syms:
            try:
                if not isinstance(s, str) or canonical_symbol(s) != s or s in seen:
                    return "invalid or duplicate symbol"
            except WatchlistError:
                return "invalid symbol"
            seen.add(s)
        for k in ("created_at", "updated_at"):
            if not isinstance(wl.get(k), str) or len(wl[k]) > 40:
                return "invalid timestamp"
        ids.add(wid)
        names.add(name.casefold())
    if default_id not in ids:
        return "default watchlist missing"
    return None


def _path() -> str:
    return config.WATCHLIST_PATH


@contextmanager
def _os_lock(lock_path: str) -> Iterator[None]:
    """Exclusive advisory lock on a sidecar file (msvcrt on Windows, flock elsewhere), bounded wait."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise StorageError(f"Could not open the watchlist lock file ({type(e).__name__}).") from None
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
                        raise StorageError("Timed out waiting for the watchlist file lock (another process holds it).",
                                           status=503) from None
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
def _locked() -> Iterator[str]:
    path = _path()
    with _LOCK:
        with _os_lock(path + ".lock"):
            yield path


def _read_raw(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read(2_000_000)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise StorageError(f"Could not read the watchlist file ({type(e).__name__}).") from None


def _parse(raw: bytes) -> dict:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise StateUnreadable("The saved watchlists file is not valid JSON. It has not been changed. "
                              "Use Recover to set it aside and continue.") from None
    why = _validate_doc(doc)
    if why:
        raise StateUnreadable(f"The saved watchlists file is not usable ({why}). It has not been changed. "
                              f"Use Recover to set it aside and continue.")
    return doc


def _load(path: str) -> dict:
    raw = _read_raw(path)
    return _fresh_doc() if raw is None else _parse(raw)


def _serialize(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _atomic_write(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    except OSError as e:
        raise StorageError(f"Could not save watchlists ({type(e).__name__}).") from None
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
    except BaseException as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if isinstance(e, OSError):
            raise StorageError(f"Could not save watchlists ({type(e).__name__}). Nothing was changed.") from None
        raise


def _save(path: str, doc: dict, previous: Optional[bytes]) -> None:
    why = _validate_doc(doc)
    if why:                                    # a bug, never user input: refuse rather than persist a bad document
        raise StorageError("Refusing to save an invalid watchlist document.")
    if previous is not None:
        try:
            _atomic_write(path + ".bak", previous)
        except StorageError:
            pass                               # the backup is best effort; the main write below is what matters
    _atomic_write(path, _serialize(doc))


def _mutate(fn: Callable[[dict], object]):
    """Run fn(doc) on a private copy under the locks; persist only if fn returns without raising."""
    with _locked() as path:
        raw = _read_raw(path)
        doc = _fresh_doc() if raw is None else _parse(raw)
        work = copy.deepcopy(doc)
        result = fn(work)
        work["revision"] = doc["revision"] + 1
        _save(path, work, raw)
        return result, work


def _find(doc: dict, wid) -> dict:
    if not isinstance(wid, str) or not _ID_RE.match(wid):
        raise NotFound("Unknown watchlist.")
    for wl in doc["watchlists"]:
        if wl["id"] == wid:
            return wl
    raise NotFound("Unknown watchlist.")


def _check_rev(wl: dict, expected: Optional[int]) -> None:
    if expected is not None and expected != wl["revision"]:
        raise Conflict("This watchlist was changed elsewhere (another tab or window). Reload it and try again.",
                       "stale_revision")


def _touch(wl: dict) -> None:
    wl["revision"] += 1
    wl["updated_at"] = _now_iso()


def _public(wl: dict, doc: dict) -> dict:
    return {"id": wl["id"], "name": wl["name"], "symbols": list(wl["symbols"]), "count": len(wl["symbols"]),
            "revision": wl["revision"], "is_default": wl["id"] == doc["default_id"],
            "created_at": wl["created_at"], "updated_at": wl["updated_at"]}


def limits() -> dict:
    return {"max_watchlists": config.WATCHLIST_MAX_LISTS, "max_symbols": config.WATCHLIST_MAX_SYMBOLS,
            "name_max_length": NAME_MAX, "symbol_max_length": SYMBOL_INPUT_MAX}


def _listing(doc: dict) -> dict:
    return {"watchlists": [_public(w, doc) for w in doc["watchlists"]], "default_id": doc["default_id"],
            "revision": doc["revision"], "limits": limits(),
            "storage": "Saved on this server in a local file (single-user). Not synced between servers."}


# --------------------------------------------------------------------------------------------- operations
# Reads take no lock: every write is an atomic replace, so a reader always sees one complete document, and a read never
# creates any file (not even the lock file).
def list_all() -> dict:
    return _listing(_load(_path()))


def get(wid: str) -> dict:
    doc = _load(_path())
    return _public(_find(doc, wid), doc)


def create(name) -> dict:
    name = clean_name(name)

    def op(doc):
        if len(doc["watchlists"]) >= config.WATCHLIST_MAX_LISTS:
            raise WatchlistError(f"At most {config.WATCHLIST_MAX_LISTS} watchlists.", "limit_reached")
        if any(w["name"].casefold() == name.casefold() for w in doc["watchlists"]):
            raise Conflict(f"A watchlist named '{name}' already exists.", "duplicate_name")
        ids = {w["id"] for w in doc["watchlists"]}
        wid = "wl_" + secrets.token_hex(5)
        while wid in ids:
            wid = "wl_" + secrets.token_hex(5)
        now = _now_iso()
        wl = {"id": wid, "name": name, "symbols": [], "revision": 0, "created_at": now, "updated_at": now}
        doc["watchlists"].append(wl)
        return wl
    wl, doc = _mutate(op)
    return _public(wl, doc)


def rename(wid: str, name, revision=None) -> dict:
    name, revision = clean_name(name), _revision_arg(revision)

    def op(doc):
        wl = _find(doc, wid)
        _check_rev(wl, revision)
        if any(w["id"] != wid and w["name"].casefold() == name.casefold() for w in doc["watchlists"]):
            raise Conflict(f"A watchlist named '{name}' already exists.", "duplicate_name")
        wl["name"] = name
        _touch(wl)
        return wl
    wl, doc = _mutate(op)
    return _public(wl, doc)


def delete(wid: str, revision=None) -> dict:
    """Deletes a watchlist. The last remaining one cannot be deleted; deleting the default makes the oldest remaining
    list the default (reported in `default_id`)."""
    revision = _revision_arg(revision)

    def op(doc):
        wl = _find(doc, wid)
        _check_rev(wl, revision)
        if len(doc["watchlists"]) == 1:
            raise Conflict("The last watchlist cannot be deleted. Remove its symbols or rename it instead.", "last_watchlist")
        doc["watchlists"] = [w for w in doc["watchlists"] if w["id"] != wid]
        if doc["default_id"] == wid:
            doc["default_id"] = doc["watchlists"][0]["id"]
        return {"deleted": wid}
    out, doc = _mutate(op)
    return {**out, "default_id": doc["default_id"]}


def set_default(wid: str) -> dict:
    def op(doc):
        wl = _find(doc, wid)
        doc["default_id"] = wl["id"]
        return wl
    wl, doc = _mutate(op)
    return _public(wl, doc)


def add_symbol(wid: str, raw_symbol, revision=None) -> dict:
    sym, revision = canonical_symbol(raw_symbol), _revision_arg(revision)

    def op(doc):
        wl = _find(doc, wid)
        _check_rev(wl, revision)
        if sym in wl["symbols"]:
            raise Conflict(f"{sym} is already in '{wl['name']}'.", "duplicate_symbol")
        if len(wl["symbols"]) >= config.WATCHLIST_MAX_SYMBOLS:
            raise WatchlistError(f"A watchlist holds at most {config.WATCHLIST_MAX_SYMBOLS} symbols.", "limit_reached")
        wl["symbols"].append(sym)
        _touch(wl)
        return wl
    wl, doc = _mutate(op)
    return {**_public(wl, doc), "added": sym}


def remove_symbol(wid: str, raw_symbol, revision=None) -> dict:
    sym, revision = canonical_symbol(raw_symbol), _revision_arg(revision)

    def op(doc):
        wl = _find(doc, wid)
        _check_rev(wl, revision)
        if sym not in wl["symbols"]:
            raise NotFound(f"{sym} is not in '{wl['name']}'.", "symbol_not_found")
        wl["symbols"].remove(sym)
        _touch(wl)
        return wl
    wl, doc = _mutate(op)
    return {**_public(wl, doc), "removed": sym}


def symbols_of(wid: str) -> list:
    return get(wid)["symbols"]


def recover() -> dict:
    """Only when the stored file is unreadable: move it aside (never deleted), then restore the last good backup if it
    is valid, otherwise start a fresh default watchlist. Refused (409) when the current file is fine."""
    with _locked() as path:
        raw = _read_raw(path)
        if raw is None:
            raise Conflict("There is no saved watchlist file to recover; nothing was changed.", "nothing_to_recover")
        try:
            _parse(raw)
            raise Conflict("The saved watchlists are readable; nothing to recover.", "nothing_to_recover")
        except StateUnreadable:
            pass
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        aside = f"{path}.corrupt-{stamp}"
        try:
            os.replace(path, aside)
        except OSError as e:
            raise StorageError(f"Could not move the unreadable file aside ({type(e).__name__}); nothing was changed.") from None
        restored, doc = "fresh", None
        bak = _read_raw(path + ".bak")
        if bak is not None:
            try:
                doc, restored = _parse(bak), "backup"
            except StateUnreadable:
                doc = None
        if doc is None:
            doc = _fresh_doc()
        _atomic_write(path, _serialize(doc))
        return {**_listing(doc), "recovered_from": restored,
                "preserved_as": os.path.basename(aside)}   # file name only: no directory is disclosed
