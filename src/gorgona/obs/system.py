"""Host + GPU telemetry (psutil + NVML). All calls are best-effort and never raise."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import psutil

try:
    import pynvml  # nvidia-ml-py

    pynvml.nvmlInit()
    _NVML = True
except Exception:
    _NVML = False


def gpu_info() -> dict[str, Any]:
    if not _NVML:
        return {"available": False}
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        name = pynvml.nvmlDeviceGetName(h)
        if isinstance(name, bytes):
            name = name.decode()
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        util = pynvml.nvmlDeviceGetUtilizationRates(h)
        try:
            temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
        except Exception:
            temp = None
        return {
            "available": True,
            "name": name,
            "util_pct": int(util.gpu),
            "mem_used_mb": int(mem.used / (1024 * 1024)),
            "mem_total_mb": int(mem.total / (1024 * 1024)),
            "temp_c": temp,
        }
    except Exception:
        return {"available": False}


def host_info(disk_path: Path | None = None) -> dict[str, Any]:
    vm = psutil.virtual_memory()
    du = shutil.disk_usage(str(disk_path) if disk_path else "C:/")
    return {
        "cpu_pct": psutil.cpu_percent(interval=None),
        "cpu_count": psutil.cpu_count(logical=True),
        "ram_used_mb": int(vm.used / (1024 * 1024)),
        "ram_total_mb": int(vm.total / (1024 * 1024)),
        "ram_pct": vm.percent,
        "disk_free_gb": round(du.free / (1024**3), 1),
        "disk_total_gb": round(du.total / (1024**3), 1),
        "proc_rss_mb": int(psutil.Process().memory_info().rss / (1024 * 1024)),
        "threads": psutil.Process().num_threads(),
    }
