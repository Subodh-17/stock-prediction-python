"""
workstation_backup.py -- download / restore the workstation's own saved state (Sprint 4).

Why: on hosts whose local disk is reset on deploy, restart or idle spin-down (for example a Render free web service,
which cannot attach a persistent disk), watchlists, screener presets and alerts are lost with the disk. Until a persistent
disk (WORKSTATION_DATA_DIR on a mounted volume) or another durable store is configured, a backup file kept by the user
is the zero-cost way to carry this state across resets.

The backup contains ONLY the workstation documents (watchlists, screener presets, alerts with their history and, since
Sprint 6, research notes, theses and snapshots). No quotes or market data, no paper portfolio, no broker, AI or secret
settings, no file paths.

Restore validates every document in the file first (the same validators the stores use when reading) and changes
nothing if any is invalid. It then replaces each store that the file contains, one at a time; each replaced file's
previous version is kept as `<file>.bak`. It requires an explicit `replace: true`.
"""
from __future__ import annotations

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
    restored = {}
    for name, doc in stores.items():
        new = STORES[name].replace(doc)
        restored[name] = {"watchlists": len(new.get("watchlists", [])), "screener_presets": len(new.get("presets", [])),
                          "alerts": len(new.get("alerts", [])),
                          "research": len(new.get("notes", [])) + len(new.get("theses", []))}[name]
    return {"restored": restored, "note": "Each replaced file's previous version was kept as a .bak copy on the server."}
