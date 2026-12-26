import tempfile
import unittest
from bot import CUSTOM_LEVEL_ROWS, CUSTOM_LEVEL_DEFAULTS, _resolve_profile, _custom_editor_keyboard
from storage import SettingsStore


class CustomOptionsTests(unittest.TestCase):
    def test_new_options_and_legacy_profiles(self):
        rows = CUSTOM_LEVEL_ROWS
        self.assertIn(("100", "~100kbps"), rows["bitrate"][1])
        self.assertIn(("180", "180p"), rows["resolution"][1])
        self.assertEqual(rows["audio"][1], [("15", "opus 15"), ("25", "opus 25"), ("40", "opus 40")])
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(tmp + "/db")
            for audio in ("15", "25", "40", "20"):
                config = dict(CUSTOM_LEVEL_DEFAULTS, bitrate="100", resolution="180", audio=audio)
                store.save_custom_profile(1, config)
                profile = _resolve_profile(store, 1, 0)
                self.assertEqual(profile.video_bitrate_kbps, 100)
                self.assertEqual(profile.max_dimension, 320)
                self.assertEqual(profile.audio_bitrate_kbps, 25 if audio == "20" else int(audio))
            store.close()
        keyboard = _custom_editor_keyboard("abc", dict(CUSTOM_LEVEL_DEFAULTS))
        self.assertEqual([x.callback_data for x in keyboard.inline_keyboard[3]],
                         ["cl:abc:audio:15", "cl:abc:audio:25", "cl:abc:audio:40"])
