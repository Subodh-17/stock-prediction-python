"""runtime_telemetry.py -- Minimal, read-only, non-sensitive process telemetry.

Collects point-in-time process memory RSS (MiB = bytes / 1,048,576) and process
uptime without loading heavyweight dependencies or exposing PIDs, file paths,
environment variables, memory contents, or exception details.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import sys
import time
from typing import Optional

_START_MONOTONIC = time.monotonic()

_LIMITATIONS = (
    "Point-in-time RSS snapshot of the responding Python process only "
    "(MiB = bytes / 1,048,576); excludes OS page cache and other processes, "
    "and does not establish readiness or long-term memory stability."
)


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _read_proc_self_status_rss_mb() -> Optional[float]:
    with open("/proc/self/status", "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2:
                    kb = int(parts[1])
                    if kb >= 0:
                        return round(kb / 1024.0, 2)
    return None


def _read_psutil_rss_mb() -> Optional[float]:
    import psutil  # optional dependency; stdlib paths run without it

    rss_bytes = psutil.Process().memory_info().rss
    if isinstance(rss_bytes, (int, float)) and not isinstance(rss_bytes, bool) and rss_bytes >= 0:
        return round(float(rss_bytes) / 1_048_576.0, 2)
    return None


def _read_win32_working_set_mb() -> Optional[float]:
    if sys.platform != "win32":
        return None
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ProcessMemoryCounters),
        wintypes.DWORD,
    ]
    k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    pmc = _ProcessMemoryCounters()
    pmc.cb = ctypes.sizeof(pmc)
    if k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
        return round(float(pmc.WorkingSetSize) / 1_048_576.0, 2)
    return None


_PROBES = (
    ("proc_self_status", _read_proc_self_status_rss_mb),
    ("psutil", _read_psutil_rss_mb),
    ("win32_working_set", _read_win32_working_set_mb),
)


def read_process_rss_mb() -> tuple[Optional[float], str]:
    """Return ``(rss_mb, source)`` for the current process, or ``(None, 'unavailable')``."""
    for source, probe in _PROBES:
        try:
            value = probe()
        except Exception:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            return round(float(value), 2), source
    return None, "unavailable"


def get_runtime_snapshot() -> dict:
    """Return bounded, non-sensitive point-in-time process runtime telemetry."""
    rss_mb, source = read_process_rss_mb()
    uptime = max(0.0, time.monotonic() - _START_MONOTONIC)
    return {
        "kind": "process_point_in_time_snapshot",
        "read_only": True,
        "scope": "responding_process_only",
        "memory_rss_mb": rss_mb,
        "memory_available": rss_mb is not None,
        "memory_source": source,
        "process_uptime_seconds": round(uptime, 1),
        "limitations": _LIMITATIONS,
    }
