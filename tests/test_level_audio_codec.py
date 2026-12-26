import tempfile
import unittest

from bot import _base_level_config, _level_editor_keyboard, _resolve_profile
from storage import SettingsStore


class LevelAudioCodecTests(unittest.TestCase):
    def test_default_and_selected_codec_labels(self):
        for pid, default in ((1, "OPUS"), (2, "OPUS"), (3, "OPUS"),
                             (4, "AAC"), (5, "AAC")):
            config = dict(_base_level_config(pid), _profile_id=pid)
            for codec in (default, "OPUS", "AAC"):
                config["audio_codec"] = codec.lower()
                rows = _level_editor_keyboard("abc", config).inline_keyboard
                audio = [b for row in rows for b in row
                         if ":audio:" in b.callback_data]
                self.assertTrue(audio)
                for b in audio:
                    rate = b.callback_data.rsplit(":", 1)[-1]
                    expected = codec.lower() if rate == "56" else (
                        "opus" if rate in {"15", "20", "40"} else "aac")
                    self.assertEqual(b.text.removeprefix("✓ "), f"{expected} {rate}")
                self.assertTrue(any(b.callback_data == "le:abc:audio_codec:" + codec.lower()
                                    for row in rows for b in row))

    def test_saved_codec_reaches_encoder_profile(self):
        with tempfile.TemporaryDirectory() as d:
            store = SettingsStore(d + "/settings.sqlite3")
            config = _base_level_config(4)
            config["audio_codec"] = "opus"
            store.save_level_profile(123, 4, config)
            self.assertEqual(_resolve_profile(store, 123, 4).audio_codec, "opus")
            config["audio_codec"] = "aac"
            store.save_level_profile(123, 4, config)
            self.assertEqual(_resolve_profile(store, 123, 4).audio_codec, "aac")
