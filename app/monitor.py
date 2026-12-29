"""Bounded Linux process and data-volume telemetry. No paths or identifiers in reports."""

import os
import shutil
import time
from collections import deque
from pathlib import Path

MIB = 1024 * 1024
INTERVAL = 60
LABELS = {
    "disk": "数据盘可用空间不足",
    "memory": "进程常驻内存持续增长",
    "disk_unknown": "无法读取数据盘用量",
}


def read_usage(root):
    try:
        rss = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf(
            "SC_PAGE_SIZE"
        )
    except (OSError, ValueError, IndexError, AttributeError):
        rss = None
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        free = None
    try:
        fds = len(os.listdir("/proc/self/fd"))
    except OSError:
        fds = None

    def size(name):
        try:
            return (root / name).stat().st_size
        except OSError:
            return 0

    return {
        "at": time.time(),
        "rss": rss,
        "free": free,
        "fds": fds,
        "db": size("store.db"),
        "wal": size("store.db-wal"),
    }


class Monitor:
    def __init__(self, config):
        self.since = time.monotonic()
        self.disk = config.disk_warn_mb * MIB
        self.growth = config.rss_growth_mb * MIB
        self.samples = deque(maxlen=1440)
        self.active = set()
        self.baseline = None
        self.high = 0

    def observe(self, sample):
        self.samples.append(sample)
        rss, free = sample["rss"], sample["free"]
        if self.baseline is None and rss is not None:
            self.baseline = rss
        warnings = set(self.active)
        if free is None:
            warnings.add("disk_unknown")
        else:
            warnings.discard("disk_unknown")
            if free < self.disk:
                warnings.add("disk")
            elif free >= self.disk * 1.1:
                warnings.discard("disk")
        if rss is not None:
            delta = rss - self.baseline
            self.high = self.high + 1 if delta >= self.growth else 0
            if self.high >= 3:
                warnings.add("memory")
            if delta < self.growth * 0.75:
                warnings.discard("memory")
        else:
            self.high = 0
        return warnings

    def view(self):
        last = self.samples[-1] if self.samples else {}
        rss = last.get("rss")
        return {
            "uptime": int(time.monotonic() - self.since),
            "sample": last,
            "samples": len(self.samples),
            "rss_delta": None if rss is None else rss - self.baseline,
            "peak": max(
                (s["rss"] for s in self.samples if s["rss"] is not None), default=None
            ),
            "disk_warn": self.disk,
            "rss_warn": self.growth,
            "warnings": [LABELS[k] for k in sorted(self.active)],
            "recent": list(self.samples)[-60:],
        }
