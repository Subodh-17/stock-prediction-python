"""
json_store.py -- small, durable-as-the-disk JSON document stores for single-user workstation state.

Used by watchlists.py, screener_presets.py and alerts.py. One JSON document per store; the path comes from configuration
only (never from a request).

Guarantees (unchanged from the earlier watchlist store, now shared):
  * Writes are read-modify-write under a per-store process lock AND an OS lock on `<file>.lock`, so threads and
    processes on one host never interleave or lose an update.
  * Atomic replace: temp file in the same directory, fsync, os.replace; the previous document is kept as `<file>.bak`.
  * Reads take no lock and create no file (a reader always sees one complete document).
  * A document that fails validation is NEVER overwritten: every access raises StateUnreadable until recover(), which
    renames it to `<file>.corrupt-<UTC>` (never deleted), restores the .bak if that is valid, otherwise starts fresh.
  * Messages never contain file paths or file contents.

Migration: when a store is pointed at a new location (WORKSTATION_DATA_DIR) and that location has no document yet,
a valid document at the store's legacy location is COPIED there on first use (the original is left in place, so the
move is reversible). An unreadable legacy document is not copied and not touched.

Durability: these are local files. They survive restarts only where the disk does. See durability().
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional, Tuple

import logging_utils
import config

log = logging_utils.get_logger("json_store")

_OS_LOCK_TIMEOUT_SECONDS = 5.0
_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.15)   # Windows: another program may briefly hold the file open
MAX_FILE_BYTES = 2_000_000


class StoreError(Exception):
    """A failure whose message is safe to show to the user. `status` is the HTTP status the API returns."""
    status = 400
    code = "invalid_input"

    def __init__(self, message: str, code: Optional[str] = None, status: Optional[int] = None):
        super().__init__(message)
        if code:
            self.code = code
        if status:
            self.status = status


class NotFound(StoreError):
    status, code = 404, "not_found"


class Conflict(StoreError):
    status, code = 409, "conflict"


class StateUnreadable(StoreError):
    status, code = 503, "state_unreadable"


class StorageError(StoreError):
    status, code = 500, "storage_error"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def revision_arg(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise StoreError("revision must be a non-negative integer.", "invalid_input")
    return value


@contextmanager
def _os_lock(lock_path: str, label: str) -> Iterator[None]:
    """Exclusive advisory lock on a sidecar file (msvcrt on Windows, flock elsewhere), bounded wait."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise StorageError(f"Could not open the {label} lock file ({type(e).__name__}).") from None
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
                        raise StorageError(f"Timed out waiting for the {label} file lock (another process holds it).",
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


def atomic_write(path: str, data: bytes, label: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    except OSError as e:
        raise StorageError(f"Could not save {label} ({type(e).__name__}).") from None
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
        except OSError as exc:
            log.warning("a temporary file could not be removed (%s)", type(exc).__name__)
        if isinstance(e, OSError):
            raise StorageError(f"Could not save {label} ({type(e).__name__}). Nothing was changed.") from None
        raise


def serialize(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


class JsonDocStore:
    """One validated JSON document on disk. `validate(doc)` returns None or a short reason; `fresh()` builds the
    document used when no file exists; `legacy_path()` (optional) names an older location to migrate from."""

    def __init__(self, label: str, path: Callable[[], str], fresh: Callable[[], dict],
                 validate: Callable[[dict], Optional[str]], legacy_path: Optional[Callable[[], Optional[str]]] = None):
        self.label, self._path, self.fresh, self.validate, self._legacy = label, path, fresh, validate, legacy_path
        self.lock = threading.RLock()

    # -- paths ------------------------------------------------------------------------------------------------------
    def path(self) -> str:
        return self._path()

    def legacy_path(self) -> Optional[str]:
        p = self._legacy() if self._legacy else None
        if not p or os.path.abspath(p) == os.path.abspath(self.path()):
            return None
        return p

    # -- raw io -----------------------------------------------------------------------------------------------------
    def read_raw(self, path: Optional[str] = None) -> Optional[bytes]:
        try:
            with open(path or self.path(), "rb") as f:
                return f.read(MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise StorageError(f"Could not read the {self.label} file ({type(e).__name__}).") from None

    def parse(self, raw: bytes) -> dict:
        if len(raw) > MAX_FILE_BYTES:
            raise StateUnreadable(f"The saved {self.label} file is larger than expected. It has not been changed. "
                                  f"Use Recover to set it aside and continue.")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise StateUnreadable(f"The saved {self.label} file is not valid JSON. It has not been changed. "
                                  f"Use Recover to set it aside and continue.") from None
        why = self.validate(doc)
        if why:
            raise StateUnreadable(f"The saved {self.label} file is not usable ({why}). It has not been changed. "
                                  f"Use Recover to set it aside and continue.")
        return doc

    def _maybe_migrate(self) -> Optional[str]:
        """Copy a valid legacy document to the configured location if that location is still empty."""
        legacy = self.legacy_path()
        path = self.path()
        if not legacy or os.path.exists(path) or not os.path.exists(legacy):
            return None
        raw = self.read_raw(legacy)
        try:
            self.parse(raw)
        except StateUnreadable:
            return "skipped_unreadable_legacy"
        with self.lock:
            with _os_lock(path + ".lock", self.label):
                if not os.path.exists(path):
                    atomic_write(path, raw, self.label)
        return "copied_from_legacy"

    # -- operations -------------------------------------------------------------------------------------------------
    def load(self) -> dict:
        """Current document (lock-free). Missing file -> fresh document (nothing written)."""
        self._maybe_migrate()
        raw = self.read_raw()
        return self.fresh() if raw is None else self.parse(raw)

    @contextmanager
    def locked(self) -> Iterator[str]:
        path = self.path()
        with self.lock:
            with _os_lock(path + ".lock", self.label):
                yield path

    def _save(self, path: str, doc: dict, previous: Optional[bytes]) -> None:
        if self.validate(doc):                 # a bug, never user input: refuse rather than persist a bad document
            raise StorageError(f"Refusing to save an invalid {self.label} document.")
        if previous is not None:
            try:
                atomic_write(path + ".bak", previous, self.label)
            except StorageError as exc:
                log.warning("the backup copy was not written (%s)", type(exc).__name__)  # the backup is best effort; the main write below is what matters
        atomic_write(path, serialize(doc), self.label)

    def mutate(self, fn: Callable[[dict], object]) -> Tuple[object, dict]:
        """Run fn(doc) on a private copy under the locks; persist only if fn returns without raising."""
        self._maybe_migrate()
        with self.locked() as path:
            raw = self.read_raw(path)
            doc = self.fresh() if raw is None else self.parse(raw)
            work = copy.deepcopy(doc)
            result = fn(work)
            work["revision"] = doc["revision"] + 1
            self._save(path, work, raw)
            return result, work

    def replace(self, new_doc: dict) -> dict:
        """Replace the whole document (restore from a backup). Validated first; the previous file is kept as .bak.
        The stored revision continues from the current one so stale editors see a conflict, never a reused number."""
        why = self.validate(new_doc)
        if why:
            raise StoreError(f"The {self.label} in this backup are not usable ({why}).", "invalid_backup")

        def op(doc):
            keep = doc["revision"]
            doc.clear()
            doc.update(copy.deepcopy(new_doc))
            doc["revision"] = max(keep, new_doc.get("revision", 0))
        _, doc = self.mutate(op)
        return doc

    def recover(self) -> Tuple[dict, str, str]:
        """Only when the stored file is unreadable: move it aside (never deleted), then restore the last good backup if
        it is valid, otherwise start fresh. Returns (doc, "backup" | "fresh", preserved file NAME)."""
        with self.locked() as path:
            raw = self.read_raw(path)
            if raw is None:
                raise Conflict(f"There is no saved {self.label} file to recover; nothing was changed.", "nothing_to_recover")
            try:
                self.parse(raw)
                raise Conflict(f"The saved {self.label} are readable; nothing to recover.", "nothing_to_recover")
            except StateUnreadable:
                pass
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            aside = f"{path}.corrupt-{stamp}"
            try:
                os.replace(path, aside)
            except OSError as e:
                raise StorageError(f"Could not move the unreadable file aside ({type(e).__name__}); nothing was changed.") from None
            restored, doc = "fresh", None
            bak = self.read_raw(path + ".bak")
            if bak is not None:
                try:
                    doc, restored = self.parse(bak), "backup"
                except StateUnreadable:
                    doc = None
            if doc is None:
                doc = self.fresh()
            atomic_write(path, serialize(doc), self.label)
            return doc, restored, os.path.basename(aside)   # file name only: no directory is disclosed

    def status(self) -> dict:
        """Non-sensitive state for the storage panel: whether a document exists and is readable (no paths)."""
        path = self.path()
        try:
            raw = self.read_raw(path)
            if raw is None:
                return {"exists": False, "readable": True}
            self.parse(raw)
            return {"exists": True, "readable": True, "bytes": len(raw)}
        except StoreError as e:
            return {"exists": True, "readable": False, "error": e.code}


# ------------------------------------------------------------------------------------------------------------- config
def durability() -> dict:
    """How durable the configured storage is, as far as this process can tell. Never includes a path."""
    flag = (config.WORKSTATION_STORAGE_DURABLE or "").strip().lower()
    if flag in ("true", "1", "yes"):
        return {"durable": True, "kind": "local_files", "note": "Stored as local files on storage the operator has marked "
                "persistent (WORKSTATION_STORAGE_DURABLE=true)."}
    if flag in ("false", "0", "no"):
        return {"durable": False, "kind": "local_files", "note": "The operator has marked this storage as NOT persistent. "
                "Download a backup to keep your watchlists, presets, alerts and research notes."}
    if config.is_hosted_env():
        return {"durable": False, "kind": "local_files",
                "note": "This server runs on a host whose local disk is reset on every deploy, restart or idle spin-down "
                        "unless a persistent disk is attached. Download a backup to keep your watchlists, presets, "
                        "alerts and research notes; restore it after a reset."}
    return {"durable": None, "kind": "local_files",
            "note": "Stored as local files on this machine's disk. They last as long as that disk and folder do."}
