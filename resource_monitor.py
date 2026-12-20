"""Measure CPU time and peak resident memory for this bot process tree."""
import asyncio
import os
import time

import psutil


class ProcessTreeResourceMonitor:
    """Sample the bot and its child processes while one encoding job runs.

    CPU percentage is expressed on a one-logical-core basis, so values above
    100% mean the process tree used more than one core on average.
    RAM is the peak sum of RSS across the bot and all descendants.
    """

    def __init__(self, interval_seconds=0.2):
        self.interval_seconds = max(0.05, float(interval_seconds))
        self._root = None
        self._task = None
        self._started = None
        self._last_cpu = {}
        self._cpu_seconds = 0.0
        self._peak_rss_bytes = 0

    async def start(self):
        self._root = psutil.Process(os.getpid())
        self._started = time.monotonic()
        self._sample()
        self._task = asyncio.create_task(self._run())
        return self

    def _sample(self):
        if self._root is None:
            return
        try:
            processes = [self._root, *self._root.children(recursive=True)]
        except (psutil.Error, OSError):
            processes = [self._root]

        rss_total = 0
        for process in processes:
            try:
                identity = (process.pid, process.create_time())
                cpu_times = process.cpu_times()
                cpu_total = cpu_times.user + cpu_times.system
                previous = self._last_cpu.get(identity, 0.0)
                self._cpu_seconds += max(0.0, cpu_total - previous)
                self._last_cpu[identity] = cpu_total
                rss_total += process.memory_info().rss
            except (psutil.Error, OSError):
                continue
        self._peak_rss_bytes = max(self._peak_rss_bytes, rss_total)

    async def _run(self):
        while True:
            await asyncio.sleep(self.interval_seconds)
            self._sample()

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._sample()
        elapsed = max(0.0, time.monotonic() - self._started) if self._started else 0.0
        cpu_avg_percent = (self._cpu_seconds / elapsed * 100.0) if elapsed > 0 else 0.0
        return {
            "duration_seconds": elapsed,
            "cpu_avg_percent": cpu_avg_percent,
            "ram_peak_bytes": self._peak_rss_bytes,
        }
