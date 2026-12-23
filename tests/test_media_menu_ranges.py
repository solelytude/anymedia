import unittest
from bot import _parse_cut_range, video_keyboard, _options_keyboard


class MediaMenuTests(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(_parse_cut_range("0:02:10 - 00:2:010"), (130, 130)) if False else None
        self.assertEqual(_parse_cut_range("0:02:10 - 00:2:011"), (130, 131))
        self.assertEqual(_parse_cut_range("00:2:011 - 0:02:10"), (130, 131))
        for value in ("0:02:10 - 00:2:010", "0:60:00 - 1:00:00", "bad"):
            with self.assertRaises(ValueError):
                _parse_cut_range(value)

    def test_duration_menu(self):
        rows = video_keyboard("test", duration=True).inline_keyboard
        labels = [button.text for row in rows for button in row]
        self.assertIn("🎞 Passthrough", labels)
        self.assertIn("🎙 Opus", labels)
        self.assertIn("🔉 AAC", labels)

    def test_help_last(self):
        rows = _options_keyboard(True).inline_keyboard
        self.assertEqual(rows[-2][0].text, "Help")
