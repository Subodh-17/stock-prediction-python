"""
workstation_backup.py -- download / restore the workstation's own saved state (Sprint 4).

Why: on hosts whose local disk is reset on deploy, restart or idle spin-down (for example a Render free web service,
which cannot attach a persistent disk), watchlists, screener presets and alerts are lost with the disk. Until a persistent
disk (WORKSTATION_DATA_DIR on a mounted volume) or another durable store is configured, a backup file kept by the user
is the zero-cost way to carry this state across resets.

The backup contains ONLY the workstation documents (watchlists, screener presets, alerts with their history and, since
Sprint 6, research notes, theses and snapshots). No quotes or market data, no paper portfolio, no broker, AI or secret
settings, no file paths.

Restore validates the complete backup and all existing target stores first, acquires every store's lock in sorted order,
prepares and serializes all replacement documents in memory before any write, commits each store atomically while saving
its `.bak` snapshot, and rolls back previously committed stores (and `.bak` files) if any store write fails.
Limitations: because stores are separate local files (no kernel multi-file atomic rename), rollback protects against
in-process exceptions and I/O errors while an abrupt OS/power crash mid-commit cannot be guaranteed atomic at the
filesystem level.
"""
from __future__ import annotations

import copy
from contextlib import ExitStack
import os

import config
import json_store
import alerts
import research_store
import screener_presets
import watchlists

FORMAT = "quant-workstation-backup"
VERSION = 1
STORES = {"watchlists": watchlists._STORE, "screener_presets": screener_presets._STORE, "alerts": alerts._STORE,
          "research": research_store._STORE}       # Sprint 6: research notes, theses and snapshots


def export() -> dict:
    return {"format": FORMAT, "version": VERSION, "exported_at": json_store.now_iso(),
            "contents": "Watchlists, screener presets, alerts (with alert history) and research notes, theses and "
                        "snapshots of this workstation.",
            "stores": {name: st.load() for name, st in STORES.items()}}


def storage_status() -> dict:
    return {"durability": json_store.durability(), "stores": {name: st.status() for name, st in STORES.items()}}


def _count_restored(name: str, doc: dict) -> int:
    return {"watchlists": len(doc.get("watchlists", [])),
            "screener_presets": len(doc.get("presets", [])),
            "alerts": len(doc.get("alerts", [])),
            "research": len(doc.get("notes", [])) + len(doc.get("theses", []))}[name]


def _rollback_committed(committed: list) -> bool:
    ok = True
    for item in reversed(committed):
        path = item["path"]
        label = item["store"].label
        if item["raw"] is not None:
            try:
                json_store.atomic_write(path, item["raw"], label)
            except json_store.StorageError:
                ok = False
        else:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                ok = False
        bak_path = path + ".bak"
        if item["bak_raw"] is not None:
            try:
                json_store.atomic_write(bak_path, item["bak_raw"], label)
            except json_store.StorageError:
                ok = False
        elif item["had_bak"] is False:
            try:
                if os.path.exists(bak_path):
                    os.remove(bak_path)
            except OSError:
                ok = False
    return ok


def restore(payload, replace) -> dict:
    if replace is not True:
        raise json_store.StoreError("Restoring replaces your current watchlists, presets, alerts and research. Send "
                                    "replace: true to confirm.", "confirmation_required")
    if not isinstance(payload, dict) or payload.get("format") != FORMAT or payload.get("version") != VERSION:
        raise json_store.StoreError("This is not a workstation backup file (format/version not recognised).", "invalid_backup")
    stores = payload.get("stores")
    if not isinstance(stores, dict) or not stores or set(stores) - set(STORES):
        raise json_store.StoreError("The backup must contain one or more of: watchlists, screener_presets, alerts, "
                                    "research.", "invalid_backup")
    problems = {name: STORES[name].validate(doc) for name, doc in stores.items()}
    if ("research" in stores and not problems.get("research")
            and len(json_store.serialize(stores["research"])) > config.RESEARCH_MAX_BYTES):
        problems["research"] = f"larger than the {config.RESEARCH_MAX_BYTES:,}-byte research limit"
    bad = {k: v for k, v in problems.items() if v}
    if bad:
        name, why = sorted(bad.items())[0]
        raise json_store.StoreError(f"Nothing was restored: the {name.replace('_', ' ')} in this backup are not usable "
                                    f"({why}).", "invalid_backup")

    ordered_names = sorted(stores)
    for name in ordered_names:
        STORES[name]._maybe_migrate()

    with ExitStack() as stack:
        paths = {name: stack.enter_context(STORES[name].locked()) for name in ordered_names}

        # Stage 1: validate every existing target store and prepare + serialize all replacements before any disk write.
        prepared = []
        for name in ordered_names:
            st = STORES[name]
            path = paths[name]
            raw = st.read_raw(path)
            bak_raw = st.read_raw(path + ".bak")
            existing = st.fresh() if raw is None else st.parse(raw)
            work = copy.deepcopy(stores[name])
            work["revision"] = max(existing["revision"], work.get("revision", 0)) + 1
            why = st.validate(work)
            if why:
                raise json_store.StoreError(f"Nothing was restored: the {name.replace('_', ' ')} backup could not be "
                                            f"prepared ({why}).", "invalid_backup")
            json_store.serialize(work)  # verify size & JSON encodability before committing any store
            prepared.append({"name": name, "store": st, "path": path, "raw": raw, "bak_raw": bak_raw,
                             "had_bak": bak_raw is not None, "doc": work})

        # Stage 2: commit each prepared store in order, rolling back prior stores on any failure.
        committed = []
        try:
            for item in prepared:
                item["store"]._save(item["path"], item["doc"], item["raw"])
                committed.append(item)
        except Exception as exc:
            rb_ok = _rollback_committed(committed)
            rb_note = ("All prior stores were rolled back." if rb_ok
                       else "Rollback of prior stores was incomplete; check .bak copies.")
            if isinstance(exc, json_store.StoreError):
                raise json_store.StorageError(f"{exc} {rb_note}", status=exc.status) from None
            raise json_store.StorageError(f"Restore failed ({type(exc).__name__}); nothing was changed. {rb_note}") from None

    restored = {item["name"]: _count_restored(item["name"], item["doc"]) for item in prepared}
    return {"restored": restored,
            "note": "Each replaced file's previous version was kept as a .bak copy on the server. "
                    "Rollback protects in-process errors across stores, though separate local files are not "
                    "kernel-atomic against power loss."}
