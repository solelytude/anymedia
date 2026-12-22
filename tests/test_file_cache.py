import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from unittest.mock import AsyncMock

from file_cache import cleanup_expired_cache, get_cached_telegram_file


class TelegramFileCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_unique_file_is_downloaded_only_once_within_ttl(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = b"same original video"
            async def download(custom_path):
                Path(custom_path).write_bytes(payload)
            telegram_file = type("TelegramFile", (), {
                "download_to_drive": AsyncMock(side_effect=download)
            })()
            bot = type("Bot", (), {"get_file": AsyncMock(return_value=telegram_file)})()
            first, first_hit = await get_cached_telegram_file(bot, "file-id-a", "unique-id", folder)
            second, second_hit = await get_cached_telegram_file(bot, "file-id-b", "unique-id", folder)
            self.assertFalse(first_hit)
            self.assertTrue(second_hit)
            self.assertEqual(first, second)
            self.assertEqual(first.read_bytes(), payload)
            bot.get_file.assert_awaited_once()

    async def test_expired_cache_is_downloaded_again(self):
        with tempfile.TemporaryDirectory() as folder:
            async def download(custom_path):
                Path(custom_path).write_bytes(b"fresh")
            telegram_file = type("TelegramFile", (), {
                "download_to_drive": AsyncMock(side_effect=download)
            })()
            bot = type("Bot", (), {"get_file": AsyncMock(return_value=telegram_file)})()
            path, hit = await get_cached_telegram_file(bot, "file-id", "unique-id", folder, 1)
            old = time.time() - 2
            os.utime(path, (old, old))
            path2, hit2 = await get_cached_telegram_file(bot, "file-id", "unique-id", folder, 1)
            self.assertFalse(hit)
            self.assertFalse(hit2)
            self.assertEqual(path, path2)
            self.assertEqual(bot.get_file.await_count, 2)

    async def test_cleanup_removes_files_after_ttl(self):
        with tempfile.TemporaryDirectory() as folder:
            old_file = Path(folder) / "old.bin"
            new_file = Path(folder) / "new.bin"
            old_file.write_bytes(b"old")
            new_file.write_bytes(b"new")
            now = time.time()
            os.utime(old_file, (now - 1801, now - 1801))
            self.assertEqual(cleanup_expired_cache(folder, 1800, now), 1)
            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())


class DiskPressureTests(unittest.TestCase):
    def test_evicts_oldest_inactive_before_ttl_but_protects_active_and_requested(self):
        from file_cache import ACTIVE_PATHS, disk_wait_seconds, managed_storage_usage
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"ANYMEDIA_STORAGE_BUDGET_BYTES": "100"}):
            directory = Path(folder)
            old, active, requested = [directory / name for name in ("old.bin", "active.bin", "requested.bin")]
            for path in (old, active, requested):
                path.write_bytes(b"x" * 30)
            ACTIVE_PATHS.add(active)
            try:
                self.assertEqual(disk_wait_seconds(40, directory, protected=(requested,)), 0)
                self.assertFalse(old.exists())
                self.assertTrue(active.exists())
                self.assertTrue(requested.exists())
                self.assertEqual(managed_storage_usage(directory), 60)
                self.assertIsNone(disk_wait_seconds(50, directory, protected=(requested,)))
            finally:
                ACTIVE_PATHS.discard(active)


if __name__ == "__main__":
    unittest.main()
