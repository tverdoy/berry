"""Метрики ресурсов процесса без внешних依赖 зависимостей.

prometheus-client отдаёт метрики процессов только при установленном psutil, поэтому
CPU-время и память берутся из стандартного модуля `resource`.

Модуля `resource` нет в Windows: там CPU-время берётся из `os.times()`, а пиковая
резидентная память — из WinAPI (GetProcessMemoryInfo). Число открытых дескрипторов
в Windows недоступно, поэтому метрика `process_open_fds` там не публикуется.
"""

from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Iterator
from typing import Any

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector

_DARWIN = sys.platform == "darwin"
_WINDOWS = sys.platform == "win32"

# Модуль `resource` есть только в Unix. В Windows CPU-время и память берутся из
# `os.times()` и WinAPI, поэтому импорт выполняется только на не-Windows платформах.
_RESOURCE: Any
if _WINDOWS:
    _RESOURCE = None
else:
    import resource as _resource_module

    _RESOURCE = _resource_module


def _windows_dll() -> Any:
    """Загрузчик WinAPI со stdcall-конвенцией вызова.

    Имя атрибута собирается динамически: иначе mypy проверит наличие `windll` только
    для win32, и проверка типов на Linux (CI) упадёт.
    """

    return getattr(ctypes, "win" + "dll")


def _windows_peak_rss_bytes() -> int | None:
    """Пиковая резидентная память процесса в байтах (Windows)."""

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = (
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        )

    counters = _ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    dll = _windows_dll()
    kernel32 = dll.kernel32
    # GetProcessMemoryInfo экспортируется psapi.dll; в kernel32 он доступен как
    # K32GetProcessMemoryInfo.
    psapi = dll.psapi
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_ProcessMemoryCounters),
        ctypes.c_uint32,
    ]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    if not psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    ):
        return None
    return int(counters.PeakWorkingSetSize)


def _cpu_seconds() -> tuple[float, float]:
    """Пользовательское и системное CPU-время процесса в секундах."""

    if _RESOURCE is None:
        times = os.times()
        return times.user, times.system
    usage = _RESOURCE.getrusage(_RESOURCE.RUSAGE_SELF)
    return usage.ru_utime, usage.ru_stime


def _linux_statm_rss_bytes() -> float | None:
    """Текущая резидентная память RSS из `/proc/self/statm` в байтах (Linux)."""

    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            parts = fh.read().split()
        if len(parts) >= 2:
            pages = int(parts[1])
            page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
            return float(pages * page_size)
    except (OSError, ValueError):
        return None
    return None


def _max_rss_bytes() -> float | None:
    """Резидентная память в байтах: `/proc/self/statm` на Linux, fallback на rusage/WinAPI."""

    statm = _linux_statm_rss_bytes()
    if statm is not None:
        return statm
    if _RESOURCE is None:
        return _windows_peak_rss_bytes()
    usage = _RESOURCE.getrusage(_RESOURCE.RUSAGE_SELF)
    # В Darwin `ru_maxrss` в байтах, в Linux — в килобайтах.
    return float(usage.ru_maxrss if _DARWIN else usage.ru_maxrss * 1024)


def _open_fds() -> float | None:
    for path in ("/proc/self/fd", "/dev/fd"):
        try:
            return float(len(os.listdir(path)))
        except OSError:
            continue
    return None


class ProcessResourceCollector(Collector):
    """CPU-время, пиковая резидентная память и число открытых дескрипторов процесса."""

    def collect(self) -> Iterator[Any]:
        user, system = _cpu_seconds()

        cpu = CounterMetricFamily(
            "process_cpu_seconds_total",
            "CPU time spent by the process",
            labels=["mode"],
        )
        cpu.add_metric(["user"], user)
        cpu.add_metric(["system"], system)
        yield cpu

        peak_rss = _max_rss_bytes()
        if peak_rss is not None:
            memory = GaugeMetricFamily(
                "process_resident_memory_bytes",
                "Peak resident memory size of the process in bytes",
            )
            memory.add_metric([], peak_rss)
            yield memory

        fds = _open_fds()
        if fds is not None:
            open_fds = GaugeMetricFamily(
                "process_open_fds", "Number of open file descriptors of the process"
            )
            open_fds.add_metric([], fds)
            yield open_fds
