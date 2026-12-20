import asyncio
import sys
import unittest

from resource_monitor import ProcessTreeResourceMonitor


class ProcessTreeResourceMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_captures_child_process_cpu_and_peak_ram(self):
        monitor = ProcessTreeResourceMonitor(interval_seconds=0.1)
        await monitor.start()
        script = (
            "import time\n"
            "data = bytearray(32 * 1024 * 1024)\n"
            "deadline = time.monotonic() + 0.45\n"
            "value = 0\n"
            "while time.monotonic() < deadline:\n"
            "    value = (value + 1) % 1000003\n"
            "time.sleep(0.45)\n"
        )
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", script)
        await process.wait()
        usage = await monitor.stop()

        self.assertGreater(usage["duration_seconds"], 0)
        self.assertGreater(usage["cpu_avg_percent"], 0)
        self.assertGreaterEqual(usage["ram_peak_bytes"], 20 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
