"""Метрики ресурсов процесса без внешних зависимостей.

prometheus-client отдаёт метрики процессов только при установленном psutil, поэтому
CPU-время и память берутся из стандартного модуля `resource`.
"""

from __future__ import annotations

import os
import resource
import sys
from collections.abc import Iterator
from typing import Any

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector

_DARWIN = sys.platform == "darwin"


def _max_rss_bytes(usage: resource.struct_rusage) -> float:
    """Пиковая резидентная память в байтах.

    В Darwin `ru_maxrss` в байтах, в Linux — в килобайтах.
    """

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
        usage = resource.getrusage(resource.RUSAGE_SELF)

        cpu = CounterMetricFamily(
            "process_cpu_seconds_total",
            "CPU time spent by the process",
            labels=["mode"],
        )
        cpu.add_metric(["user"], usage.ru_utime)
        cpu.add_metric(["system"], usage.ru_stime)
        yield cpu

        memory = GaugeMetricFamily(
            "process_resident_memory_bytes",
            "Peak resident memory size of the process in bytes",
        )
        memory.add_metric([], _max_rss_bytes(usage))
        yield memory

        fds = _open_fds()
        if fds is not None:
            open_fds = GaugeMetricFamily(
                "process_open_fds", "Number of open file descriptors of the process"
            )
            open_fds.add_metric([], fds)
            yield open_fds
