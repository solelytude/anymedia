import asyncio
import errno
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from telegram.error import TimedOut
from bot import _caption, _classify_processing_error, _encode_key, _estimated_finish
from encoder import EncodingError, VideoInfo
from file_cache import CACHE_TTL_SECONDS, cleanup_expired_cache, get_cached_telegram_file, mark_completed
from profiles import PROFILES
from storage import SettingsStore


class LifecycleTests(unittest.TestCase):
    def test_caption_and_resource_errors(self):
        info = VideoInfo(60, 1280, 720, True, 100000)
        caption = _caption(PROFILES[2], info, info, "Compression Level: 4")
        self.assertIn("x265</code>", caption)
        self.assertNotIn("x2654", caption)
        self.assertEqual(_classify_processing_error(OSError(errno.ENOSPC, "full"), "encode"), "DISK_FULL")
        self.assertEqual(_classify_processing_error(MemoryError(), "encode"), "RAM_EXHAUSTED")
        self.assertEqual(_classify_processing_error(EncodingError("Cannot allocate memory"), "encode"), "RAM_EXHAUSTED")
        self.assertEqual(_classify_processing_error(EncodingError("timed out"), "encode"), "CPU_LIMIT")
        self.assertRegex(_estimated_finish(info, PROFILES[2]), r"^\d\d:\d\d$")

    def test_completed_fingerprint_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "db")
            key = _encode_key("id", "unique", PROFILES[2], True)
            store = SettingsStore(db)
            self.assertFalse(store.encode_completed(*key))
            store.mark_encode_completed(*key)
            store.close()
            store = SettingsStore(db)
            self.assertTrue(store.encode_completed(*key))
            self.assertFalse(store.encode_completed(*_encode_key("id", "unique", PROFILES[1], True)))
            store.close()

    def test_retention_starts_at_completion(self):
        self.assertEqual(CACHE_TTL_SECONDS, 600)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "source.bin"
            p.write_bytes(b"video")
            old = time.time() - 700
            os.utime(p, (old, old))
            mark_completed(p)
            self.assertEqual(cleanup_expired_cache(d), 0)
            self.assertEqual(cleanup_expired_cache(d, now=time.time() + 601), 1)


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_refreshes_file_reference(self):
        with tempfile.TemporaryDirectory() as d:
            async def download(custom_path):
                Path(custom_path).write_bytes(b"video")
            f = type("File", (), {"download_to_drive": AsyncMock(side_effect=download)})()
            bot = type("Bot", (), {"get_file": AsyncMock(side_effect=[TimedOut(), f])})()
            with patch("file_cache.asyncio.sleep", new_callable=AsyncMock):
                path, hit = await get_cached_telegram_file(bot, "id", "unique", d)
            self.assertFalse(hit)
            self.assertEqual(path.read_bytes(), b"video")
            self.assertEqual(bot.get_file.await_count, 2)

    async def test_disk_full_does_not_retry(self):
        with tempfile.TemporaryDirectory() as d:
            bot = type("Bot", (), {"get_file": AsyncMock(side_effect=OSError(errno.ENOSPC, "full"))})()
            with self.assertRaises(OSError):
                await get_cached_telegram_file(bot, "id", "unique", d)
            self.assertEqual(bot.get_file.await_count, 1)
