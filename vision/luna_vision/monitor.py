"""Resource sampling and an in-memory log buffer for the frontend."""

from __future__ import annotations

import glob
import logging
import os
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil


class LogBuffer(logging.Handler):
    """Keeps the last N log lines and notifies listeners (the SSE stream)."""

    def __init__(self, size: int = 1000) -> None:
        super().__init__(level=logging.INFO)
        self.lines: deque[dict[str, Any]] = deque(maxlen=size)
        self.listeners: list[Callable[[dict[str, Any]], None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "uvicorn.access":  # page and API polling would drown the useful lines
            return
        try:
            line = {
                "ts": datetime.fromtimestamp(record.created).isoformat(timespec="seconds"),
                "level": record.levelname,
                "logger": record.name.removeprefix("luna_vision."),
                "message": record.getMessage(),
            }
        except Exception:  # noqa: BLE001
            return
        self.lines.append(line)
        for listener in list(self.listeners):
            try:
                listener(line)
            except Exception:  # noqa: BLE001
                pass


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def gpu_stats() -> dict[str, Any] | None:
    """AMD iGPU load and memory from sysfs (needs /dev/dri and /sys passed into the container)."""
    for dev in sorted(glob.glob("/sys/class/drm/card*/device")):
        busy = _read(f"{dev}/gpu_busy_percent")
        if busy is None:
            continue
        def mb(name: str, dev: str = dev) -> float | None:
            v = _read(f"{dev}/{name}")
            return round(int(v) / 1048576) if v and v.isdigit() else None
        return {
            "busy": int(busy),
            "vram_used_mb": mb("mem_info_vram_used"),
            "vram_total_mb": mb("mem_info_vram_total"),
            "gtt_used_mb": mb("mem_info_gtt_used"),
            "gtt_total_mb": mb("mem_info_gtt_total"),
        }
    return None


class ResourceMonitor:
    def __init__(self, history: int = 150) -> None:
        self.history: deque[dict[str, Any]] = deque(maxlen=history)
        self.process = psutil.Process(os.getpid())
        self.started = time.time()
        psutil.cpu_percent(None)
        self.process.cpu_percent(None)

    def sample(self) -> dict[str, Any]:
        vm, sw = psutil.virtual_memory(), psutil.swap_memory()
        load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
        s = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "cpu": psutil.cpu_percent(None),
            "cpu_cores": psutil.cpu_count(),
            "process_cpu": round(self.process.cpu_percent(None), 1),
            "load": [round(x, 2) for x in load],
            "ram_used_mb": round((vm.total - vm.available) / 1048576),
            "ram_total_mb": round(vm.total / 1048576),
            "process_rss_mb": round(self.process.memory_info().rss / 1048576),
            "swap_used_mb": round(sw.used / 1048576),
            "swap_total_mb": round(sw.total / 1048576),
            "gpu": gpu_stats(),
            "uptime_s": round(time.time() - self.started),
        }
        self.history.append(s)
        return s
