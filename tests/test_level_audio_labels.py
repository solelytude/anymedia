import unittest

from bot import _level_editor_keyboard, _level_audio_codec, _base_level_config


class LevelAudioLabelsTests(unittest.TestCase):
    def test_hq_audio_buttons_match_codecs(self):
        config = dict(_base_level_config(4), _profile_id=4)
        keyboard = _level_editor_keyboard("abc", config).inline_keyboard
        audio = {b.callback_data.rsplit(":", 1)[-1]: b.text
                 for row in keyboard for b in row
                 if b.callback_data.startswith("le:abc:audio:")}
        self.assertEqual(audio["20"], "opus 20")
        self.assertEqual(audio["40"], "opus 40")
        self.assertEqual(audio["48"], "aac 48")
        self.assertEqual(audio["58"], "✓ aac 58")
        self.assertEqual(_level_audio_codec("20", "aac"), "opus")
        self.assertEqual(_level_audio_codec("58", "opus"), "aac")

    def test_shared_rate_preserves_selected_codec(self):
        for codec in ("opus", "aac"):
            config = dict(_base_level_config(4), _profile_id=4,
                          audio="56", audio_codec=codec)
            buttons = [b for row in _level_editor_keyboard("abc", config).inline_keyboard
                       for b in row if b.callback_data == "le:abc:audio:56"]
            self.assertEqual(buttons[0].text, f"✓ {codec} 56")
            self.assertEqual(_level_audio_codec("56", codec), codec)
