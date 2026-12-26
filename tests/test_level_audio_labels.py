import unittest

from bot import (_level_editor_keyboard, _level_audio_codec, _base_level_config,
                 _resolve_profile, LEVEL_AUDIO_OPTIONS)
from profiles import PROFILES
from storage import SettingsStore
import tempfile


class LevelAudioLabelsTests(unittest.TestCase):
    def test_all_level_audio_buttons(self):
        expected = {"15": "opus", "25": "opus", "40": "opus",
                    "48": "aac", "56": "opus", "64": "aac"}
        for pid in PROFILES:
            config = dict(_base_level_config(pid), _profile_id=pid)
            keyboard = _level_editor_keyboard("abc", config).inline_keyboard
            audio = {b.callback_data.rsplit(":", 1)[-1]: b.text
                     for row in keyboard for b in row
                     if b.callback_data.startswith("le:abc:audio:")}
            self.assertEqual(set(audio), set(expected))
            for rate, codec in expected.items():
                self.assertEqual(audio[rate].removeprefix("✓ "), f"{codec} {rate}")
                self.assertEqual(_level_audio_codec(rate, "aac"), codec)
        self.assertEqual(LEVEL_AUDIO_OPTIONS, {(c, int(r)) for r, c in expected.items()})

    def test_default_and_legacy_profiles(self):
        self.assertEqual((PROFILES[3].audio_codec, PROFILES[3].audio_bitrate_kbps), ("aac", 48))
        for pid in (4, 5):
            self.assertEqual((PROFILES[pid].audio_codec, PROFILES[pid].audio_bitrate_kbps), ("opus", 56))
        with tempfile.TemporaryDirectory() as d:
            store = SettingsStore(d + "/settings.sqlite3")
            for old, new in ((("aac", 58), ("opus", 56)),
                             (("opus", 20), ("opus", 25)),
                             (("opus", 48), ("aac", 48))):
                config = _base_level_config(4)
                config.update(audio_codec=old[0], audio=str(old[1]))
                store.save_level_profile(123, 4, config)
                profile = _resolve_profile(store, 123, 4)
                self.assertEqual((profile.audio_codec, profile.audio_bitrate_kbps), new)
