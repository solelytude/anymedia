from bot import (
    MAX_INPUT_BYTES,
    _level_editor_keyboard,
    _passthrough_keyboard,
    _resolve_profile,
    video_keyboard,
)
from encoder import MAX_OUTPUT_BYTES


class FakeStore:
    def __init__(self, levels=None):
        self.levels = levels or {}

    def get_level_profile(self, chat_id, profile_id):
        return self.levels.get(profile_id)


def test_anymedia_input_and_output_limits_are_2000_mib():
    expected = 2000 * 1024 * 1024
    assert MAX_INPUT_BYTES == expected
    assert MAX_OUTPUT_BYTES == expected


def test_passthrough_selection_menu_has_four_audio_choices():
    markup = _passthrough_keyboard("token", FakeStore(), 123)
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert [button.callback_data for button in buttons[:4]] == [
        "passthroughlevel:token:opus15",
        "passthroughlevel:token:opus40",
        "passthroughlevel:token:aac48",
        "passthroughlevel:token:aac56",
    ]
    assert [button.text for button in buttons[:4]] == [
        "🎙 Opus 15", "🎙 Opus 40", "🔉 AAC 48", "🔉 AAC 56",
    ]


def test_passthrough_selection_menu_labels_follow_saved_custom_rates():
    store = FakeStore({-1: {"passthrough_levels": {
        "opus15": 19, "opus40": 44, "aac48": 52, "aac56": 58,
    }}})
    for cut in (False, True):
        markup = _passthrough_keyboard("token", store, 123, cut=cut)
        buttons = [button for row in markup.inline_keyboard for button in row]
        assert [button.text for button in buttons[:4]] == [
            "🎙 Opus 19", "🎙 Opus 44", "🔉 AAC 52", "🔉 AAC 58",
        ]
        suffix = ":cut" if cut else ""
        assert [button.callback_data for button in buttons[:4]] == [
            f"passthroughlevel:token:opus15{suffix}",
            f"passthroughlevel:token:opus40{suffix}",
            f"passthroughlevel:token:aac48{suffix}",
            f"passthroughlevel:token:aac56{suffix}",
        ]


def test_passthrough_selection_menu_falls_back_for_invalid_saved_rates():
    store = FakeStore({-1: {"passthrough_levels": {
        "opus15": "invalid", "opus40": 999, "aac48": None, "aac56": 58,
    }}})
    markup = _passthrough_keyboard("token", store, 123)
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert [button.text for button in buttons[:4]] == [
        "🎙 Opus 15", "🎙 Opus 40", "🔉 AAC 48", "🔉 AAC 58",
    ]


def test_passthrough_selection_uses_saved_numeric_rates():
    store = FakeStore({-1: {"passthrough_levels": {
        "opus15": 19, "opus40": 44, "aac48": 49, "aac56": 61,
    }}})
    opus_low = _resolve_profile(store, 123, -7)
    opus_high = _resolve_profile(store, 123, -8)
    aac56 = _resolve_profile(store, 123, -9)
    aac48 = _resolve_profile(store, 123, -10)
    assert (opus_low.audio_codec, opus_low.audio_bitrate_kbps) == ("opus", 19)
    assert (opus_high.audio_codec, opus_high.audio_bitrate_kbps) == ("opus", 44)
    assert (aac48.audio_codec, aac48.audio_bitrate_kbps) == ("aac", 49)
    assert (aac56.audio_codec, aac56.audio_bitrate_kbps) == ("aac", 61)


def test_passthrough_editor_prompts_for_numeric_values():
    markup = _level_editor_keyboard("token", {
        "_passthrough": True,
        "passthrough_levels": {"opus15": 15, "opus40": 40, "aac48": 48, "aac56": 56},
    })
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert callbacks == [
        "le:token:edit:opus15",
        "le:token:edit:opus40",
        "le:token:edit:aac48",
        "le:token:edit:aac56",
        "les:token",
        "leback",
    ]
    assert not any(":codec:" in value or ":audio:" in value for value in callbacks)


def test_passthrough_button_opens_audio_level_menu():
    assert video_keyboard("token").inline_keyboard[0][0].callback_data == "passthrough:token:-1"
