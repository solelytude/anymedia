import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import bot
from storage import SettingsStore


class QueueSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unselected_menus_do_not_block_selected_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(tmp + "/db", initial_user_ids={7})
            queue = asyncio.Queue()
            data = {"store": store, "video_queue": queue, "video_intake": [],
                    "video_intake_generation": 1, "video_intake_lock": asyncio.Lock()}
            app = SimpleNamespace(bot_data=data)
            for i in range(6):
                msg = SimpleNamespace(message_id=i+1, chat_id=1)
                token = str(i)
                store.add_video_job(token=token, chat_id=1, user_id=7, file_id="same",
                                    file_size=100, file_name="z.mp4", original_message_id=i+1,
                                    state="intake")
                data["video_intake"].append(dict(token=token, chat_id=1, user_id=7,
                    file_id="same", file_size=100, file_name="z.mp4", file_unique_id="same",
                    message=msg, media_group_id=None, media_kind="video", source_message_id=i+1))
            bot.pending_videos.clear()
            with patch.object(bot, "_safe_reply", new_callable=AsyncMock, return_value=None):
                await bot._flush_video_intake(app, 1)
            self.assertTrue(queue.empty())
            self.assertEqual(len(bot.pending_videos), 6)
            query = SimpleNamespace(data="enc:5:2", answer=AsyncMock(), edit_message_text=AsyncMock())
            update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=1),
                                     effective_user=SimpleNamespace(id=7))
            ctx = SimpleNamespace(application=app, user_data={})
            with patch.object(bot, "_is_authorized", return_value=True):
                await bot.handle_callback(update, ctx)
            self.assertEqual(queue.qsize(), 1)
            self.assertEqual((await queue.get()).token, "5")
            self.assertEqual(store.get_video_job("5")["state"], "queued")
            self.assertEqual(store.get_video_job("0")["state"], "waiting_selection")
            bot.pending_videos.clear()
            store.close()

    async def test_cancelled_status_has_indexed_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(tmp + "/db")
            store.add_video_job(token="x", chat_id=1, user_id=7, file_id="f",
                file_size=1, file_name="z.mp4", original_message_id=42,
                status_message_id=99, state="waiting_selection")
            telegram = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
            app = SimpleNamespace(bot_data={"store": store}, bot=telegram)
            self.assertTrue(await bot._cancel_video_job(app, 1, 7, "x"))
            self.assertEqual(telegram.edit_message_text.await_args.kwargs["text"],
                             "❌ Cancelled\n/again_42 · /delete_42")
            self.assertEqual(store.retry_source(1, 99, 7), 42)
            store.close()

    async def test_level_editor_filters_and_back(self):
        for pid in range(1, 6):
            config = dict(bot._base_level_config(pid), _profile_id=pid)
            rows = bot._level_editor_keyboard("abc", config).inline_keyboard
            callbacks = [b.callback_data for row in rows for b in row]
            self.assertEqual("le:abc:bitrate:400" in callbacks, pid in {4, 5})
            self.assertEqual("le:abc:bitrate:135" in callbacks, pid in {1, 2, 3})
            self.assertEqual("le:abc:audio:15" in callbacks, pid in {1, 2, 3})
            self.assertEqual("le:abc:audio:58" in callbacks, pid in {4, 5})
            self.assertEqual("le:abc:audio:64" in callbacks, pid in {4, 5})
            self.assertEqual(rows[-1][-1].callback_data, "leback")
            for row in rows:
                for button in row:
                    if ":audio:" in button.callback_data:
                        self.assertNotIn("kbps", button.text)
                        rate = button.callback_data.rsplit(":", 1)[-1]
                        expected = (bot.PROFILES[pid].audio_codec.lower() if rate == "56"
                                    else "opus" if rate in {"15", "20", "40"} else "aac")
                        self.assertEqual(button.text.removeprefix("✓ "), f"{expected} {rate}")
        query = SimpleNamespace(data="leback", answer=AsyncMock(), edit_message_text=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=1),
                                 effective_user=SimpleNamespace(id=7))
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"store": None}), user_data={})
        with patch.object(bot, "_is_authorized", return_value=True):
            await bot.handle_callback(update, ctx)
        query.edit_message_text.assert_awaited_once()
