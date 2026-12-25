import unittest
import tempfile
from types import SimpleNamespace
from pathlib import Path
from bot import extract_video, audio_keyboard
from storage import SettingsStore

class AudioInputTests(unittest.TestCase):
    def test_audio_voice_and_document(self):
        media = SimpleNamespace(file_id="id", file_size=123, file_name="song.mp3", file_unique_id="unique", mime_type="audio/mpeg")
        for kind in ("audio", "voice", "document"):
            message = SimpleNamespace(video=None, audio=None, voice=None, document=None)
            setattr(message, kind, media)
            result = extract_video(message)
            self.assertEqual(result[0], "id")
            self.assertEqual(result[3], "unique")

    def test_generic_audio_document(self):
        doc = SimpleNamespace(file_id="id", file_size=123, file_name="song.opus",
                              file_unique_id="unique", mime_type="application/octet-stream")
        message = SimpleNamespace(video=None, audio=None, voice=None, document=doc)
        self.assertEqual(extract_video(message)[0], "id")
        doc.file_name = "archive.zip"
        self.assertIsNone(extract_video(message))

    def test_audio_menu_and_duration(self):
        for duration in (False, True):
            rows = audio_keyboard("abc", duration).inline_keyboard
            callbacks = [b.callback_data for row in rows for b in row]
            self.assertIn(("cut" if duration else "enc") + ":abc:-4", callbacks)
            self.assertIn(("cut" if duration else "enc") + ":abc:-5", callbacks)
            self.assertIn(("cut" if duration else "enc") + ":abc:-6", callbacks)
            self.assertEqual("duration:abc" in callbacks, not duration)

    def test_queue_media_kind(self):
        with tempfile.TemporaryDirectory() as d:
            store = SettingsStore(str(Path(d) / "test.db"))
            store.add_video_job(token="a", chat_id=1, user_id=2, file_id="f", file_size=10,
                                file_name="song.mp3", original_message_id=3, media_kind="audio")
            self.assertEqual(store.get_video_job("a")["media_kind"], "audio")
            store.add_video_job(token="v", chat_id=1, user_id=2, file_id="f", file_size=10,
                                file_name="video.mp4", original_message_id=4)
            self.assertEqual(store.get_video_job("v")["media_kind"], "video")
