"""Encoding profile definitions for AnyVid."""
from dataclasses import dataclass


@dataclass(frozen=True)
class EncodingProfile:
    profile_id: int
    name: str
    description: str
    max_dimension: int
    audio_bitrate_kbps: int
    target_kib_per_30_seconds: int
    use_two_pass: bool
    video_codec: str = "x264"
    video_bitrate_kbps: int | None = None
    preset: str = "medium"
    audio_codec: str = "opus"
    auto_video_factor: float = 1.0
    cut_start: float | None = None
    cut_end: float | None = None


# The internal profile IDs are retained for saved defaults and backwards compatibility.
# The user-facing compression levels run in reverse: Level 5 is the strongest compression.
PROFILE_1 = EncodingProfile(1, "240p", "240p", 426, 15, 560, False, video_codec="x265", auto_video_factor=0.93)
PROFILE_2 = EncodingProfile(2, "360p LQ", "360p LQ", 640, 15, 800, False, video_codec="x265", auto_video_factor=0.80)
PROFILE_3 = EncodingProfile(3, "360p MQ", "360p MQ", 640, 48, 863, False, video_codec="x265", audio_codec="aac", auto_video_factor=0.80)
PROFILE_4 = EncodingProfile(4, "360p HQ", "360p HQ", 640, 56, 1230, False, video_codec="x265", audio_codec="opus", auto_video_factor=0.90)
PROFILE_5 = EncodingProfile(5, "480p", "480p", 854, 56, 1790, False, video_codec="x265", audio_codec="opus", auto_video_factor=0.65)

PROFILES = {p.profile_id: p for p in (PROFILE_1, PROFILE_2, PROFILE_3, PROFILE_4, PROFILE_5)}
DEFAULT_PROFILE_ID = 2
CUSTOM_PROFILE_ID = 0
