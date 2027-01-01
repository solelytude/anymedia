"""Telegram front end for the AnyMedia video compressor."""
import asyncio
import html
import errno
import hashlib
import time
import json
import logging
import os
import shutil
import tempfile
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from dotenv import load_dotenv
from telegram import (BotCommand, BotCommandScopeChat, InlineKeyboardButton,
                      InlineKeyboardMarkup, InputFile, MenuButtonCommands,
                      MessageEntity, ReplyParameters, Update)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.request import HTTPXRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from encoder import (EncodingError, encode_profile, passthrough_video, probe_video,
                     extract_audio, media_information, media_stream_sizes)
from file_cache import (ACTIVE_PATHS, CACHE_DIR, CACHE_TTL_SECONDS, _cache_path, managed_storage_usage, storage_budget_bytes,
                        cleanup_expired_cache, disk_wait_seconds, get_cached_telegram_file, mark_completed, clean_storage)
from profiles import CUSTOM_PROFILE_ID, DEFAULT_PROFILE_ID, EncodingProfile, PROFILES
from storage import SettingsStore
from recaption import recaption_command, remember_output
from delete_files import (TrackingBot, init_deletions, observe, bind_output, delete_command, delete_keyboard, delete_files_callback, resolve_retry_source)
from resource_monitor import ProcessTreeResourceMonitor

load_dotenv()
logging.basicConfig(format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                    level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger("anyvid")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")
FFPROBE_PATH = os.getenv("FFPROBE_PATH", "ffprobe")
RAILWAY_CLI_PATH = os.getenv("RAILWAY_CLI_PATH", "railway")
RAILWAY_WORKSPACE_NAME = os.getenv("RAILWAY_WORKSPACE_NAME", "My Projects").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DATABASE_PATH = DATA_DIR / "settings.sqlite3"
MAX_INPUT_BYTES = 2000 * 1024 * 1024  # Local Bot API input limit (2000 MiB).

def _parse_allowed_user_ids(value):
    allowed = set()
    for item in (value or "").split(","):
        item = item.strip()
        if item.isdigit():
            user_id = int(item)
            if user_id > 0:
                allowed.add(user_id)
    return frozenset(allowed)

ALLOWED_USER_IDS = _parse_allowed_user_ids(os.getenv("ALLOWED_USER_IDS", ""))

@dataclass
class VideoJob:
    token: str
    chat_id: int
    user_id: int
    file_id: str
    original_message: object
    status_message: object
    selection: asyncio.Future
    default_profile_id: int
    file_size: int | None = None
    file_name: str | None = None
    file_unique_id: str | None = None
    default_include_audio: bool = True
    default_display_name: str | None = None
    source_message_id: int | None = None
    media_kind: str = "video"

    @property
    def pending(self):
        return (self.chat_id, self.user_id, self.file_id, self.original_message,
                self.file_size, self.file_name, self.file_unique_id,
                self.source_message_id, self.media_kind)


pending_videos: dict[str, VideoJob] = {}
encoding_semaphore = asyncio.Semaphore(1)
USER_STORE = None
ADMIN_USER_IDS = frozenset()

DIAGNOSTICS = {
    "INPUT_TOO_LARGE": "The source exceeds the configured input limit. Send a smaller file.",
    "TELEGRAM_DOWNLOAD": "AnyMedia could not download the original file from Telegram. The file may no longer be available, Telegram may be temporarily unreachable, or the file reference may have expired. Send the video again and retry.",
    "VIDEO_ANALYSIS": "FFprobe could not read the video's duration, dimensions, or stream information. This can happen with a damaged, incomplete, unusual, or unsupported media file. Try exporting the video again or sending another copy.",
    "ENCODER_MISSING": "The FFmpeg or FFprobe executable could not be started. This usually means the hosting image is missing an encoding package or its executable path is configured incorrectly. The administrator should check the deployment and environment configuration.",
    "ENCODE_TIMEOUT": "The encoding process exceeded its allowed runtime and was stopped. Long videos, complex motion, high-resolution sources, or a busy host can cause this. Retry with a shorter video or a stronger-compression level.",
    "ENCODE_FAILED": "FFmpeg returned an error while creating the compressed video. Common causes include damaged input data, an unsupported codec or stream, or an encoding process failure. Try another source file or a different compression level.",
    "OUTPUT_INVALID": "The generated file did not pass validation or exceeded Telegram's output-size limit. This may happen when the source is unusual, the target bitrate cannot be met, or the resulting file is too large. Retry with a higher-compression level.",
    "TELEGRAM_UPLOAD": "Telegram rejected or failed to receive the encoded result. A temporary network problem, Telegram service issue, or upload restriction may be responsible. The encoding may have succeeded; retry the upload by sending the source again.",
    "DISK_FULL": "Not enough disk space for the source, output or temporary files. Wait for cached originals to expire, or ask the administrator to free or increase disk space.",
    "RAM_EXHAUSTED": "The encoder ran out of memory or was killed by the host. Try a smaller video or a less demanding profile; check memory limits.",
    "CPU_LIMIT": "The encoder exceeded its runtime or was terminated under resource pressure. Try a shorter video or a faster profile; check host CPU limits.",
    "INTERNAL": "An unexpected error occurred outside the known download, analysis, encoding, or upload cases. It may be caused by an unhandled input condition or a temporary application problem. If it repeats, the administrator should inspect the Railway deployment logs.",
}

class RailwayUsageError(RuntimeError):
    def __init__(self, code, detail=""):
        super().__init__(detail or code)
        self.code = code

def _get_store(update):
    return USER_STORE

def _is_authorized(update):
    user = update.effective_user
    store = _get_store(update)
    return bool(user and store and store.is_allowed(user.id))

def _is_admin(update):
    user = update.effective_user
    store = _get_store(update)
    return bool(user and store and store.is_admin(user.id))

async def _deny_access(update):
    message = update.effective_message
    if message:
        await message.reply_text("Access denied. This is a private bot.")
    elif update.callback_query:
        await update.callback_query.answer("Access denied.", show_alert=True)

CUSTOM_LEVEL_ROWS = {
    "codec": ("", [("x264", "x264"), ("x265", "x265")]),
    "bitrate": ("", [("100", "~100kbps"), ("135", "~150kbps"), ("180", "~200kbps"), ("243", "~270kbps"), ("315", "~350kbps")]),
    "resolution": ("", [("180", "180p"), ("240", "240p"), ("360", "360p"), ("480", "480p"), ("540", "540p"), ("720", "720p")]),
    "audio": ("", [("15", "opus 15"), ("25", "opus 25"), ("40", "opus 40")]),
    "preset": ("", [("fast", "Fast"), ("medium", "Medium"), ("slow", "Slow"), ("slower", "Slower"), ("placebo", "Placebo")]),
    "passes": ("", [("1", "1-Pass"), ("2", "2-Pass")]),
}
CUSTOM_LEVEL_DEFAULTS = {
    "codec": "x265", "bitrate": "135", "resolution": "360",
    "audio": "25", "preset": "medium", "passes": "1",
}
CUSTOM_DIMENSIONS = {"180": 320, "240": 426, "360": 640, "480": 854, "540": 960, "720": 1280}


def _profile_display_name(profile_id):
    if profile_id == -1 or profile_id in {-7, -8, -9}:
        return {-7: "Passthrough · Opus 15", -8: "Passthrough · Opus 40",
                -9: "Passthrough · AAC 56"}.get(profile_id, "Passthrough")
    if profile_id in {-4, -5, -6}:
        return {-4: "Opus", -5: "AAC", -6: "MediaInfo"}[profile_id]
    if profile_id == CUSTOM_PROFILE_ID:
        return "Custom"
    return PROFILES[profile_id].name if profile_id in PROFILES else "Unknown"


def _default_profile_choice(store, chat_id, profile_id=None):
    if profile_id is None:
        profile_id = DEFAULT_PROFILE_ID
    if profile_id in {-2, -3}:
        profile_id = DEFAULT_PROFILE_ID
    if profile_id in {-1, -4, -5, -6, -7, -8, -9}:
        return profile_id, True, _profile_display_name(profile_id)
    if profile_id not in PROFILES and profile_id != CUSTOM_PROFILE_ID:
        profile_id = DEFAULT_PROFILE_ID
    return profile_id, True, _profile_display_name(profile_id)


def _resolve_profile(store, chat_id, profile_id):
    if profile_id in {-4, -5, -6}:
        name = {-4: "Opus", -5: "AAC", -6: "MediaInfo"}[profile_id]
        saved = store.get_level_profile(chat_id, profile_id) if store else None
        allowed = {-4: {15, 25, 40, 56}, -5: {48, 64}, -6: {0}}[profile_id]
        default = {-4: 15, -5: 48, -6: 0}[profile_id]
        try:
            rate = int((saved or {}).get("audio", default))
        except (ValueError, TypeError):
            rate = default
        if profile_id == -4 and rate == 20:
            rate = 25
        if rate not in allowed:
            rate = default
        return EncodingProfile(profile_id, name, name, 0, rate, 0, False,
                               audio_codec="aac" if profile_id == -5 else "opus")
    if profile_id in {-1, -7, -8, -9}:
        saved = store.get_level_profile(chat_id, -1) if store else None
        levels = (saved or {}).get("passthrough_levels", {})
        selected = {-7: ("opus", "opus15", 15), -8: ("opus", "opus40", 40),
                    -9: ("aac", "aac56", 56)}.get(profile_id)
        if selected:
            codec, key, default_rate = selected
            try:
                rate = int(levels.get(key, default_rate))
            except (TypeError, ValueError):
                rate = default_rate
            if not 8 <= rate <= 512:
                rate = default_rate
            return EncodingProfile(-1, "Passthrough", f"Video copy · {codec.upper()} {rate} kbps",
                                   0, rate, 0, False, audio_codec=codec)
        codec = str((saved or {}).get("audio_codec", "opus")).lower()
        try:
            rate = int((saved or {}).get("audio", 15))
        except (TypeError, ValueError):
            rate = 15
        if codec == "opus" and rate == 20:
            rate = 25
        if codec == "aac" and rate in {56, 58}:
            codec, rate = "opus", 56
        allowed = {"opus": {15, 25, 40, 56}, "aac": {48, 64}}
        if codec not in allowed or rate not in allowed[codec]:
            codec, rate = "opus", 15
        return EncodingProfile(-1, "Passthrough", f"Video copy · {codec.upper()} {rate} kbps",
                               0, rate, 0, False, audio_codec=codec)
    if profile_id == CUSTOM_PROFILE_ID:
        config = store.get_custom_profile(chat_id) if store else None
        if not config:
            config = {**CUSTOM_LEVEL_DEFAULTS, "two_pass": False}
        try:
            resolution = str(config["resolution"])
            codec = str(config["codec"])
            bitrate = int(config["bitrate"])
            bitrate = {150: 135, 200: 180, 270: 243, 350: 315}.get(bitrate, bitrate)
            audio = int(config["audio"])
            if audio == 20:
                audio = 25
            preset = str(config["preset"])
            use_two_pass = bool(config.get("two_pass", False))
            if resolution not in CUSTOM_DIMENSIONS or codec not in {"x264", "x265"}:
                return None
            if bitrate not in {100, 135, 180, 243, 315} or audio not in {15, 25, 40}:
                return None
            if preset not in {"fast", "medium", "slow", "slower", "placebo"}:
                return None
        except (KeyError, TypeError, ValueError):
            return None
        return EncodingProfile(
            CUSTOM_PROFILE_ID, "Custom",
            f"{codec} · {bitrate} kbps · {resolution}p · {preset}",
            CUSTOM_DIMENSIONS[resolution], audio, 0, use_two_pass,
            video_codec=codec, video_bitrate_kbps=bitrate, preset=preset)
    profile = PROFILES.get(profile_id)
    if profile is None:
        return None
    saved = store.get_level_profile(chat_id, profile_id) if store else None
    if not saved:
        return profile
    try:
        codec = str(saved.get("codec", profile.video_codec))
        max_size = profile.target_kib_per_30_seconds
        resolution = str(saved.get("resolution", {426:"240", 640:"360", 854:"480", 960:"540", 1280:"720"}.get(profile.max_dimension, "360")))
        audio = int(saved.get("audio", profile.audio_bitrate_kbps))
        audio_codec = str(saved.get("audio_codec", profile.audio_codec)).lower()
        audio_codec, audio = _normalize_level_audio(audio_codec, audio)
        preset = str(saved.get("preset", profile.preset))
        two_pass = str(saved.get("passes", "2" if profile.use_two_pass else "1")) == "2"
        bitrate_value = str(saved.get("bitrate", "auto"))
        video_bitrate = None if bitrate_value == "auto" else int(bitrate_value)
        dimensions = {"240": 426, "360": 640, "480": 854, "540": 960, "720": 1280}
        if (codec not in {"x264", "x265"} or max_size < 100 or max_size > 10000
                or resolution not in dimensions or audio_codec not in {"opus", "aac"} or (audio_codec, audio) not in LEVEL_AUDIO_OPTIONS
                or preset not in {"fast", "medium", "slow", "slower", "placebo"}
                or (video_bitrate is not None and video_bitrate not in {135, 180, 243, 315, 400, 500})):
            return profile
        return replace(profile, description=f"{resolution}p · {max_size} KiB/30s · {codec}",
                       max_dimension=dimensions[resolution], audio_bitrate_kbps=audio,
                       target_kib_per_30_seconds=max_size, use_two_pass=two_pass,
                       video_codec=codec, video_bitrate_kbps=video_bitrate, preset=preset, audio_codec=audio_codec)
    except (TypeError, ValueError):
        return profile


def _custom_row_text(row, config):
    _, options = CUSTOM_LEVEL_ROWS[row]
    return dict(options).get(config[row], config[row])


def _custom_editor_keyboard(token, config):
    rows = []
    for row, (_, options) in CUSTOM_LEVEL_ROWS.items():
        rows.append([
            InlineKeyboardButton(
                (f"✓ {label}" if value == config[row] else label),
                callback_data=f"cl:{token}:{row}:{value}")
            for value, label in options
        ])
    rows.append([
        InlineKeyboardButton("❌ Cancel", callback_data=f"clx:{token}"),
        InlineKeyboardButton("💾 Save", callback_data=f"cls:{token}"),
    ])
    return InlineKeyboardMarkup(rows)


def _cancel_keyboard(token):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("❌ Cancel", callback_data=f"canceljob:{token}")
    ]])


def _custom_profile_summary(config):
    return (
        "Custom level saved.\n\n"
        f"Encoder: {config['codec']}\n"
        f"Video bitrate: ~{ {135: 150, 180: 200, 243: 270, 315: 350}.get(int(config['bitrate']), int(config['bitrate'])) } kbps\n"
        f"Resolution: {config['resolution']}p\n"
        f"Audio: Opus {config['audio']} kbps\n"
        f"Preset: {config['preset'].title()}\n"
        f"Passes: {'2-Pass' if config['two_pass'] else '1-Pass'}"
    )


def audio_keyboard(token, duration=False):
    action = "cut" if duration else "enc"
    rows = [[InlineKeyboardButton("🎙 Opus", callback_data=f"{action}:{token}:-4"),
             InlineKeyboardButton("🔉 AAC", callback_data=f"{action}:{token}:-5")]]
    if not duration:
        rows.append([InlineKeyboardButton("✂️ Duration", callback_data=f"duration:{token}")])
    rows.append([InlineKeyboardButton("📝 MediaInfo", callback_data=f"{action}:{token}:-6"),
                 InlineKeyboardButton("❌ Cancel", callback_data=f"canceljob:{token}")])
    return InlineKeyboardMarkup(rows)


def _passthrough_keyboard(token, store, chat_id, cut=False):
    saved = store.get_level_profile(chat_id, -1) or {}
    levels = {"opus15": 15, "opus40": 40, "aac56": 56}
    levels.update(saved.get("passthrough_levels", {}))
    suffix = ":cut" if cut else ""
    rows = [
        [InlineKeyboardButton("🎙 Opus 15", callback_data=f"passthroughlevel:{token}:opus15{suffix}")],
        [InlineKeyboardButton("🎙 Opus 40", callback_data=f"passthroughlevel:{token}:opus40{suffix}")],
        [InlineKeyboardButton("🔉 AAC 56", callback_data=f"passthroughlevel:{token}:aac56{suffix}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"canceljob:{token}")],
    ]
    return InlineKeyboardMarkup(rows)


def video_keyboard(token, duration=False):
    action = "cut" if duration else "enc"
    def button(label, pid):
        return InlineKeyboardButton(label, callback_data=f"{action}:{token}:{pid}")
    passthrough_button = InlineKeyboardButton(
        "🎞 Passthrough", callback_data=(f"cut:{token}:-1" if duration else f"passthrough:{token}:-1"))
    rows = [
        [passthrough_button, button("🎙 Opus", -4), button("🔉 AAC", -5)],
        [button("📼 Custom", 0), button("🎥 480p", 5), button("🎥 360p HQ", 4)],
        [button("📽 360p MQ", 3), button("📹 360p LQ", 2), button("📹 240p", 1)],
        [button("📝 MediaInfo", -6), InlineKeyboardButton("❌ Cancel", callback_data=f"canceljob:{token}")],
    ]
    if not duration:
        rows[0].append(InlineKeyboardButton("✂️ Duration", callback_data=f"duration:{token}"))
    return InlineKeyboardMarkup(rows)



def _format_media_duration(value):
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError):
        return "Unavailable"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _format_media_bitrate(value):
    try:
        bitrate = float(value)
    except (TypeError, ValueError):
        return "Unavailable"
    if bitrate <= 0:
        return "Unavailable"
    return f"{bitrate / 1_000_000:.2f} Mbps" if bitrate >= 1_000_000 else f"{bitrate / 1_000:.0f} kbps"


def _format_media_size(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "Unavailable"
    if amount < 0:
        return "Unavailable"
    if amount < 1024:
        return f"{int(amount)} bytes"
    for unit in ("KB", "MB", "GB", "TB"):
        amount /= 1024
        if amount < 1024 or unit == "TB":
            return f"{amount:.2f} {unit}"
    return "Unavailable"


def _format_frame_rate(value):
    try:
        numerator, denominator = str(value).split("/", 1)
        rate = float(numerator) / float(denominator)
        return f"{rate:.2f} FPS" if rate > 0 else "Unavailable"
    except (TypeError, ValueError, ZeroDivisionError):
        return "Unavailable"


def _media_info_text(data, input_path):
    fmt = data.get("format", {})
    lines = ["MediaInfo", f"File size: {_format_media_size(Path(input_path).stat().st_size)}"]
    if fmt.get("format_name"):
        lines.append(f"Format: {fmt['format_name']}")
    if fmt.get("format_long_name"):
        lines.append(f"Format details: {fmt['format_long_name']}")
    if fmt.get("duration") is not None:
        lines.append(f"Duration: {_format_media_duration(fmt['duration'])}")
    if fmt.get("bit_rate") is not None:
        lines.append(f"Bit rate: {_format_media_bitrate(fmt['bit_rate'])}")
    if fmt.get("nb_streams") is not None:
        lines.append(f"Streams: {fmt['nb_streams']}")
    fields = (("codec_name", "Codec"), ("codec_long_name", "Codec details"),
              ("profile", "Profile"), ("width", "Width"), ("height", "Height"),
              ("pix_fmt", "Pixel format"), ("sample_rate", "Sample rate"),
              ("channels", "Channels"), ("channel_layout", "Channel layout"))
    for stream in data.get("streams", []):
        lines.append(f"\nStream #{stream.get('index', '?')} ({stream.get('codec_type', 'unknown')})")
        for key, label in fields:
            if stream.get(key) is not None:
                lines.append(f"{label}: {stream[key]}")
        if stream.get("duration") is not None:
            lines.append(f"Duration: {_format_media_duration(stream['duration'])}")
        for key, label in (("bit_rate", "Bit rate"), ("max_bit_rate", "Maximum bit rate")):
            if stream.get(key) is not None:
                lines.append(f"{label}: {_format_media_bitrate(stream[key])}")
        if stream.get("avg_frame_rate") not in (None, "0/0", "N/A"):
            lines.append(f"Frame rate: {_format_frame_rate(stream['avg_frame_rate'])}")
        stream_size = stream.get("tags", {}).get("NUMBER_OF_BYTES")
        lines.append(f"Stream size: {_format_media_size(stream_size)}")
    if data.get("chapters"):
        lines.append(f"Chapters: {len(data['chapters'])}")
    return "\n".join(lines)


def _mb(size):
    return f"{size / (1024 * 1024):.1f} MB"


def _document_file(file, filename):
    # Prevent Telegram from interpreting an Opus upload as a voice note.
    document = InputFile(file, filename=filename)
    document.mimetype = "application/octet-stream"
    return document


def _output_filename(original_name):
    raw_name = str(original_name or "video").replace("\\", "/")
    safe_name = Path(raw_name).name
    stem = Path(safe_name).stem or "video"
    return f"{stem}.mp4"

def _bitrate(value):
    return str(max(1, round(value / 1000))) if value else "Unknown"


def _audio_description(info):
    if not info.has_audio:
        return "None"
    return f"{(info.audio_codec or 'Unknown').upper()} {_bitrate(info.audio_bitrate_bps)}"


def _caption(profile, source, output, display_name=None, used_two_pass=None,
             passthrough_reason=None, resource_usage=None):
    if passthrough_reason:
        first_line = f"{passthrough_reason}  |  {source.video_codec}"
    elif profile.profile_id == -1:
        first_line = f"{display_name or profile.name}  |  {source.video_codec}"
    else:
        level = 6 - profile.profile_id if profile.profile_id in PROFILES else 0
        first_line = f"{display_name or profile.name}  |  {profile.video_codec}"
        if profile.use_two_pass and used_two_pass:
            first_line += "  |  2-pass"
        elif profile.use_two_pass and used_two_pass is False:
            first_line += "  |  1-pass (Forced)"
    lines = [
        first_line,
        f"Resolution: {source.width}×{source.height} → {output.width}×{output.height}",
        f"Video: {_bitrate(source.video_bitrate_bps)} → {_bitrate(output.video_bitrate_bps)}",
        f"Audio: {_audio_description(source)} → {_audio_description(output)}",
        f"Size: {_mb(source.size_bytes)} → {_mb(output.size_bytes)}",
    ]
    if resource_usage:
        duration = float(resource_usage.get("duration_seconds") or 0)
        cpu = float(resource_usage.get("cpu_avg_percent") or 0)
        ram = float(resource_usage.get("ram_peak_bytes") or 0)
        lines.extend([
            f"Encoding time: {duration:.1f} sec",
            f"CPU avg: {cpu:.0f}% ({cpu / 100:.2f} cores)",
            f"RAM peak: {ram / (1024 * 1024):.0f} MB (bot + FFmpeg)",
        ])
    return "\n".join(
        f"<code>{html.escape(line, quote=False)}</code>" for line in lines
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    await update.effective_message.reply_text(
        "Welcome to AnyMedia!\n\n"
        "Send or forward a video or audio file to get started. "
        "Use /options to view bot commands and /monthly for Railway resource usage.")


def _caption_types_keyboard(current="specs"):
    choices = [
        ("specs", "Video's Specs"),
        ("original", "Original Video's Caption"),
        ("none", "No Caption"),
    ]
    rows = [
        [InlineKeyboardButton(
            ("✓ " if current == value else "") + label,
            callback_data=f"captiontype:{value}")]
        for value, label in choices
    ]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="option:back")])
    return InlineKeyboardMarkup(rows)


def _options_keyboard(is_admin=False):
    rows = [
        [InlineKeyboardButton("Custom Level", callback_data="option:custom")],
        [InlineKeyboardButton("Levels Editor", callback_data="option:editor")],
        [InlineKeyboardButton("Clean Storage", callback_data="option:clean")],
        [InlineKeyboardButton("Captions Types", callback_data="option:captions")],
    ]
    if is_admin:
        rows.insert(0, [InlineKeyboardButton("Manage Users", callback_data="option:users")])
    rows.append([InlineKeyboardButton("Delete Files", callback_data="option:deletefiles")])
    rows.append([InlineKeyboardButton("Help", callback_data="option:help")])
    rows.append([InlineKeyboardButton("❌ Close", callback_data="option:cancel")])
    return InlineKeyboardMarkup(rows)


async def options_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    await update.effective_message.reply_text(
        "AnyMedia Options", reply_markup=_options_keyboard(_is_admin(update)))


RAILWAY_DIAGNOSTICS = [
    ("RAILWAY_AUTH_FAILED", "Railway rejected the API token. The token may be invalid, expired, revoked, or missing workspace-level permission. Check that the service uses a valid RAILWAY_API_TOKEN and that the token can access the selected workspace."),
    ("RAILWAY_WORKSPACE_INVALID", "The configured workspace could not be found or accessed. The workspace name may be misspelled, may have changed, or the API token may not have permission to view it. Check RAILWAY_WORKSPACE_NAME and the token's workspace scope."),
    ("RAILWAY_QUERY_FAILED", "The Railway CLI returned an error while requesting usage information. This may be caused by a temporary Railway API issue, a CLI incompatibility, or insufficient access rights. Check the deployment logs for the sanitized CLI response."),
    ("RAILWAY_TIMEOUT", "Railway did not respond within the allowed time. A temporary network interruption or slow Railway API response may be responsible. Try /monthly again later."),
    ("RAILWAY_BAD_RESPONSE", "Railway responded, but the returned data did not contain the fields AnyMedia needs. This may indicate an API response change or an incompatible CLI version. The administrator should check the CLI version and logs."),
    ("RAILWAY_AUTH_MISSING", "The RAILWAY_API_TOKEN environment variable is empty or missing. The Railway usage command requires a workspace-capable API token. Add the token to the Railway service variables and redeploy."),
    ("RAILWAY_WORKSPACE_MISSING", "No Railway workspace name is configured. Set RAILWAY_WORKSPACE_NAME to the exact workspace name that the API token can access."),
    ("RAILWAY_CLI_MISSING", "The Railway CLI executable could not be found in the running container. The deployment image may not include the CLI or RAILWAY_CLI_PATH may point to the wrong location."),
    ("RAILWAY_INTERNAL", "An unexpected error occurred while AnyMedia was requesting or formatting Railway usage. A temporary API, environment, or application issue may be responsible. The administrator should inspect the sanitized deployment logs."),
]


def _help_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Errors and Causes", callback_data="help:errors")],
        [InlineKeyboardButton("Encoding Levels", callback_data="help:levels")],
        [InlineKeyboardButton("⬅️ Back", callback_data="help:options")],
    ])


def _processing_errors_text():
    sections = ["<b>Possible processing errors and causes</b>"]
    sections.extend(f"<b>{code}</b>\n{description}" for code, description in DIAGNOSTICS.items())
    return "\n\n".join(sections)


def _railway_errors_text():
    sections = ["<b>Railway usage errors</b>"]
    sections.extend(f"<b>{code}</b>\n{description}" for code, description in RAILWAY_DIAGNOSTICS)
    return "\n\n".join(sections)


def _approx_video_bitrate_kbps(profile):
    if profile.video_bitrate_kbps:
        return max(45, int(round(profile.video_bitrate_kbps / 10.0) * 10))
    total_bitrate_bps = (
        profile.target_kib_per_30_seconds * 1024 * 8 / 30 * 0.97
    )
    video_bitrate_kbps = (
        total_bitrate_bps - profile.audio_bitrate_kbps * 1000
    ) / 1000
    return max(45, int(round(video_bitrate_kbps * profile.auto_video_factor / 10.0) * 10))


def _encoding_levels_text(store=None, chat_id=None):
    sections = ["<b>Encoding Levels</b>"]
    resolution_names = {426: "240p", 640: "360p", 854: "480p",
                        960: "540p", 1280: "720p"}
    for profile_id in sorted(PROFILES):
        profile = _resolve_profile(store, chat_id, profile_id)
        sections.append(
            f"<b>{profile.name}</b>\n"
            f"Encoder: {profile.video_codec}\n"
            f"Resolution: {resolution_names.get(profile.max_dimension, 'Unknown')}\n"
            f"Video bitrate: ~{_approx_video_bitrate_kbps(profile)} kbps\n"
            f"Audio: {profile.audio_codec.upper()} {profile.audio_bitrate_kbps} kbps\n"
            f"Preset: {profile.preset.title()}  |  "
            f"{'2-Pass' if profile.use_two_pass else '1-Pass'}")
    custom = _resolve_profile(store, chat_id, CUSTOM_PROFILE_ID)
    if custom:
        custom_bitrate = {135: 150, 180: 200, 243: 270, 315: 350}.get(
            custom.video_bitrate_kbps, custom.video_bitrate_kbps)
        sections.append(
            f"<b>0 Custom</b>\nEncoder: {custom.video_codec}\n"
            f"Resolution: {resolution_names.get(custom.max_dimension, 'Unknown')}\n"
            f"Video bitrate: ~{custom_bitrate} kbps\n"
            f"Audio: Opus {custom.audio_bitrate_kbps} kbps\n"
            f"Preset: {custom.preset.title()}  |  "
            f"{'2-Pass' if custom.use_two_pass else '1-Pass'}")
    for pid, name in ((-4, "Opus"), (-5, "AAC")):
        rate = _resolve_profile(store, chat_id, pid).audio_bitrate_kbps
        sections.append(f"<b>{name}</b>\nAudio extraction · {rate} kbps")
    sections.append("<b>MediaInfo</b>\nReports container and stream metadata.")
    sections.append(
        "<b>Passthrough</b>\nCopies 8-bit video (converts higher bit-depth to 8-bit) and uses the configured audio codec and bitrate.")
    return "\n\n".join(sections)


async def help_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    await update.effective_message.reply_text("Help", reply_markup=_help_keyboard())


LEVEL_EDITOR_ROWS = {
    "codec": [("x264", "x264"), ("x265", "x265")],
    "bitrate": [("auto", "Auto"), ("135", "135 kbps"), ("180", "180 kbps"),
                ("243", "243 kbps"), ("315", "315 kbps"), ("400", "400 kbps")],
    "resolution": [("240", "240p"), ("360", "360p"), ("480", "480p"),
                   ("540", "540p"), ("720", "720p")],
    "audio": [(str(v), str(v) + " kbps") for v in (15, 25, 40, 48, 56, 64)],
    "preset": [(v, v.title()) for v in ("fast", "medium", "slow", "slower", "placebo")],
    "passes": [("1", "1-Pass"), ("2", "2-Pass")],
}


def _base_level_config(profile_id):
    profile = PROFILES[profile_id]
    resolution = {426: "240", 640: "360", 854: "480", 960: "540", 1280: "720"}.get(profile.max_dimension, "360")
    return {"codec": profile.video_codec,
            "bitrate": str(profile.video_bitrate_kbps or "auto"),
            "resolution": resolution, "audio": str(profile.audio_bitrate_kbps),
            "audio_codec": profile.audio_codec,
            "preset": profile.preset, "passes": "2" if profile.use_two_pass else "1"}


# Audio buttons select the codec and bitrate together.
LEVEL_AUDIO_OPTIONS = {("opus", 15), ("opus", 25), ("opus", 40), ("aac", 48),
                       ("opus", 56), ("aac", 64)}
LEVEL_AUDIO_CODECS = {
    "15": "opus", "25": "opus", "40": "opus", "48": "aac",
    "56": "opus", "64": "aac",
}


def _normalize_level_audio(codec, rate):
    # Migrate legacy saved choices without discarding the other level settings.
    if codec == "aac" and rate == 58:
        return "opus", 56
    if codec == "opus" and rate == 20:
        return "opus", 25
    if codec == "aac" and rate == 56:
        return "opus", 56
    if codec == "opus" and rate == 48:
        return "aac", 48
    if codec == "aac" and rate == 40:
        return "opus", 40
    return codec, rate


def _level_audio_codec(rate, current_codec):
    return LEVEL_AUDIO_CODECS[rate]


def _level_editor_keyboard(token, config):
    if config.get("_passthrough"):
        levels = config.get("passthrough_levels", {"opus15": 15, "opus40": 40, "aac56": 56})
        codec = config.get("_audio_codec", "opus").lower()
        audio = str(config.get("audio", "15"))
        rates = (15, 25, 40, 56) if codec == "opus" else (48, 64)
        rows = [[InlineKeyboardButton(("✓ " if codec == value else "") + value.upper(),
                 callback_data=f"le:{token}:codec:{value}") for value in ("opus", "aac")]]
        rows.append([InlineKeyboardButton(("✓ " if str(rate) == audio else "") + f"{codec} {rate}",
                 callback_data=f"le:{token}:audio:{rate}") for rate in rates])
        rows.extend([
            [InlineKeyboardButton(f"Edit Opus 15 · {levels.get('opus15', 15)} kbps", callback_data=f"le:{token}:edit:opus15")],
            [InlineKeyboardButton(f"Edit Opus 40 · {levels.get('opus40', 40)} kbps", callback_data=f"le:{token}:edit:opus40")],
            [InlineKeyboardButton(f"Edit AAC 56 · {levels.get('aac56', 56)} kbps", callback_data=f"le:{token}:edit:aac56")],
        ])
    elif config.get("_audio_codec"):
        codec = config["_audio_codec"].lower()
        rates = (15, 25, 40, 56) if codec == "opus" else (48, 64)
        rows = [[InlineKeyboardButton(("✓ " if str(rate) == config["audio"] else "") + f"{codec} {rate}",
                 callback_data=f"le:{token}:audio:{rate}") for rate in rates]]
    else:
        profile = PROFILES[config.get("_profile_id", DEFAULT_PROFILE_ID)]
        codec = config.get("audio_codec", profile.audio_codec).lower()
        rows = [[InlineKeyboardButton(("✓ " if codec == value else "") + value.upper(),
                 callback_data=f"le:{token}:audio_codec:{value}") for value in ("opus", "aac")]]
        for key, options in LEVEL_EDITOR_ROWS.items():
            if key == "bitrate" and profile.profile_id in {4, 5}:
                options = [(v, label) for v, label in options if v != "135"]
            if key == "bitrate" and profile.profile_id in {1, 2, 3}:
                options = [(v, label) for v, label in options if v != "400"]
            if key == "audio":
                rates = (15, 25, 40, 48, 56, 64)
                options = [(str(rate), f"{_level_audio_codec(str(rate), codec)} {rate}") for rate in rates]
            rows.append([InlineKeyboardButton(("✓ " if value == config[key] else "") + label,
                         callback_data=f"le:{token}:{key}:{value}") for value, label in options])
    rows.append([
        InlineKeyboardButton("💾 Save Level", callback_data=f"les:{token}"),
        InlineKeyboardButton("⬅️ Back", callback_data="leback"),
    ])
    return InlineKeyboardMarkup(rows)


async def _show_levels_editor(query, context):
    context.user_data.pop("levels_editor", None)
    rows = [[InlineKeyboardButton(PROFILES[pid].name, callback_data=f"lelevel:{pid}")]
            for pid in sorted(PROFILES, reverse=True)]
    rows.append([InlineKeyboardButton("Passthrough", callback_data="lelevel:-1")])
    rows.append([InlineKeyboardButton("Opus", callback_data="lelevel:-4"),
                 InlineKeyboardButton("AAC", callback_data="lelevel:-5")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="option:back")])
    await query.edit_message_text("Levels Editor\nChoose a predefined level:",
                                  reply_markup=InlineKeyboardMarkup(rows))


async def custom_level_placeholder(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                   query=None):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    previous = context.user_data.get("custom_level_editor")
    if previous and previous.get("message_id") and not query:
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=update.effective_chat.id,
                message_id=previous["message_id"], reply_markup=None)
        except TelegramError:
            pass
    token = uuid.uuid4().hex[:8]
    config = dict(CUSTOM_LEVEL_DEFAULTS)
    saved = context.application.bot_data["store"].get_custom_profile(update.effective_chat.id)
    if saved:
        for row in ("codec", "bitrate", "resolution", "audio", "preset"):
            value = str(saved.get(row, config[row]))
            if row == "bitrate":
                value = {"150": "135", "200": "180", "270": "243", "350": "315"}.get(value, value)
            if value in dict(CUSTOM_LEVEL_ROWS[row][1]):
                config[row] = value
        config["passes"] = "2" if saved.get("two_pass") else "1"
    config["two_pass"] = config["passes"] == "2"
    if query:
        message = query.message
        await query.edit_message_text(
            "Generate a custom encoding profile:",
            reply_markup=_custom_editor_keyboard(token, config))
    else:
        message = await update.effective_message.reply_text(
            "Generate a custom encoding profile:",
            reply_markup=_custom_editor_keyboard(token, config))
    context.user_data["custom_level_editor"] = {
        "token": token, "config": config, "message_id": message.message_id,
    }

def _format_money(value):
    try:
        number = float(value)
        amount = f"{number:.4f}" if abs(number) < 1 else f"{number:.2f}"
        return "$" + amount
    except (TypeError, ValueError):
        return "Unavailable"

def _format_railway_date(value):
    if not value:
        return "Unavailable"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.strftime("%Y-%m-%d %H:%M")
        return parsed.strftime("%Y-%m-%d %H:%M %Z")
    except (TypeError, ValueError):
        return str(value)

async def _fetch_railway_usage():
    if not os.getenv("RAILWAY_API_TOKEN", "").strip():
        raise RailwayUsageError("RAILWAY_AUTH_MISSING")
    if not RAILWAY_WORKSPACE_NAME:
        raise RailwayUsageError("RAILWAY_WORKSPACE_MISSING")
    # Railway CLI accepts either RAILWAY_TOKEN (project scope) or
    # RAILWAY_API_TOKEN (account/workspace scope), but not both. The usage
    # command is workspace-scoped, so explicitly retain only the API token.
    cli_env = os.environ.copy()
    cli_env.pop("RAILWAY_TOKEN", None)
    cli_env["RAILWAY_API_TOKEN"] = os.getenv("RAILWAY_API_TOKEN", "").strip()
    try:
        process = await asyncio.create_subprocess_exec(
            RAILWAY_CLI_PATH, "usage", "--workspace", RAILWAY_WORKSPACE_NAME, "--json",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=cli_env)
    except FileNotFoundError as exc:
        raise RailwayUsageError("RAILWAY_CLI_MISSING") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise RailwayUsageError("RAILWAY_TIMEOUT") from exc
    if process.returncode != 0:
        stdout_text = stdout.decode("utf-8", errors="replace").strip()
        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        details = []
        if stderr_text:
            details.append(f"stderr: {stderr_text}")
        if stdout_text:
            details.append(f"stdout: {stdout_text}")
        detail = "\n".join(details) or "Railway CLI exited without returning an error message."
        searchable = f"{stderr_text}\n{stdout_text}".lower()
        if "unauthorized" in searchable or "forbidden" in searchable or "unauthenticated" in searchable:
            code = "RAILWAY_AUTH_FAILED"
        elif "workspace" in searchable:
            code = "RAILWAY_WORKSPACE_INVALID"
        else:
            code = "RAILWAY_QUERY_FAILED"
        raise RailwayUsageError(
            f"{code} (exit code {process.returncode})", detail)
    try:
        data = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RailwayUsageError("RAILWAY_BAD_RESPONSE") from exc
    if not isinstance(data, dict) or not isinstance(data.get("billingPeriod"), dict):
        raise RailwayUsageError("RAILWAY_BAD_RESPONSE", "Required usage fields are missing.")
    return data

def _format_railway_usage(data):
    workspace = data.get("workspace") or {}
    period = data.get("billingPeriod") or {}
    lines = [
        "Railway Monthly Usage",
        f"Workspace: {workspace.get('name') or RAILWAY_WORKSPACE_NAME}",
        f"Billing period: {_format_railway_date(period.get('start'))} – {_format_railway_date(period.get('end'))}",
        f"Resource usage so far: {_format_money(data.get('currentUsageDollars'))}",
    ]
    estimated = data.get("estimatedBillDollars")
    if estimated is not None:
        lines.append(f"Estimated usage by cycle end: {_format_money(estimated)}")
    usage_limit = data.get("usageLimit") or {}
    if usage_limit.get("softLimit") is not None:
        lines.append(f"Configured usage alert: {_format_money(usage_limit.get('softLimit'))}")
    if usage_limit.get("hardLimit") is not None:
        lines.append(f"Configured hard limit: {_format_money(usage_limit.get('hardLimit'))}")
    lines.append(f"Reset date: {_format_railway_date(period.get('end'))}")
    lines.append("\nUsage figures are Railway's workspace-wide resource estimates.")
    return "\n".join(lines)

def _users_panel_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Users", callback_data="users:add"),
         InlineKeyboardButton("❌ Remove Users", callback_data="users:remove")],
        [InlineKeyboardButton("🗒 Users List", callback_data="users:list")],
        [InlineKeyboardButton("⬅️ Back", callback_data="option:back")],
    ])


def _remove_users_keyboard(store):
    rows = [
        [InlineKeyboardButton(str(user_id), callback_data=f"users:remove:{user_id}")]
        for user_id in store.list_users() if not store.is_admin(user_id)
    ]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="users:panel")])
    return InlineKeyboardMarkup(rows)


async def _show_removable_users(query, store, notice=None):
    removable = [user_id for user_id in store.list_users()
                 if not store.is_admin(user_id)]
    body = (notice + "\n\n" if notice else "")
    body += ("Select a user ID to remove:" if removable
             else "No removable users.")
    await query.edit_message_text(
        body, reply_markup=_remove_users_keyboard(store))

async def manage_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        await _deny_access(update)
        return
    context.user_data.pop("user_admin_action", None)
    await update.effective_message.reply_text(
        "User management", reply_markup=_users_panel_keyboard())

async def _show_user_list(query, store):
    users = store.list_users()
    if not users:
        body = "No authorized users."
    else:
        body = "Authorized users:\n" + "\n".join(
            f"{user_id}{' (admin)' if store.is_admin(user_id) else ''}"
            for user_id in users
        )
    await query.edit_message_text(body, reply_markup=_users_panel_keyboard())

def _parse_cut_range(value):
    import re
    match = re.fullmatch(r"\s*(\d+):(\d+):(\d+)\s*-\s*(\d+):(\d+):(\d+)\s*", value)
    if not match:
        raise ValueError("Invalid time range")
    h1, m1, s1, h2, m2, s2 = map(int, match.groups())
    if max(m1, m2, s1, s2) > 59:
        raise ValueError("Invalid minutes or seconds")
    a, b = h1 * 3600 + m1 * 60 + s1, h2 * 3600 + m2 * 60 + s2
    if a == b:
        raise ValueError("Empty time range")
    return min(a, b), max(a, b)


async def handle_admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_value = (update.effective_message.text or "").strip()
    chat_id = update.effective_chat.id
    cut = context.user_data.get("cut_requests", {}).get(chat_id)
    editor = context.user_data.get("levels_editor")
    if editor and editor.get("editing_passthrough_key") and _is_authorized(update):
        if not raw_value.isdigit() or not 8 <= int(raw_value) <= 512:
            await update.effective_message.reply_text("Enter a whole number from 8 to 512 kbps.")
            return
        key = editor.pop("editing_passthrough_key")
        levels = editor["config"].setdefault("passthrough_levels", {"opus15": 15, "opus40": 40, "aac56": 56})
        levels[key] = int(raw_value)
        store = context.application.bot_data["store"]
        store.save_level_profile(chat_id, -1, {"passthrough_levels": dict(levels)})
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=editor["message_id"],
                text="Levels Editor  |  Passthrough",
                reply_markup=_level_editor_keyboard(editor["token"], editor["config"]))
        except TelegramError:
            pass
        await update.effective_message.reply_text(f"{key} updated to {raw_value} kbps.")
        return
    if cut and _is_authorized(update):
        token, pid = cut
        job = pending_videos.get(token)
        store = context.application.bot_data["store"]
        row = store.get_video_job(token) if job else None
        if not job or job.user_id != update.effective_user.id or not row or row["state"] != "waiting_selection":
            context.user_data["cut_requests"].pop(chat_id, None)
            await update.effective_message.reply_text("This request has expired.")
            return
        try:
            start, end = _parse_cut_range(raw_value)
        except ValueError:
            await update.effective_message.reply_text("Invalid range. Use HH:MM:SS - HH:MM:SS, with different times.")
            return
        name = _profile_display_name(pid)
        store.update_video_job(token, state="queued", selected_profile_id=pid,
                               include_audio=True, display_name=name, cut_start=start, cut_end=end)
        context.user_data["cut_requests"].pop(chat_id, None)
        if not job.selection.done():
            job.selection.set_result((pid, True, name))
            context.application.bot_data["video_queue"].put_nowait(job)
        await update.effective_message.reply_text("Cutted range queued.")
        return
    action = context.user_data.get("user_admin_action")
    if action and _is_admin(update):
        pass
    elif _is_authorized(update):
        # Telegram's forward comment is delivered as a separate text message
        # immediately before the forwarded video. Only an exact level digit
        # is treated as an encoding instruction.
        level_comments = context.application.bot_data.setdefault("level_comments", {})
        key = (update.effective_chat.id, update.effective_user.id)
        profile_id = parse_level_comment(raw_value)
        if profile_id is not None:
            level_comments[key] = (update.effective_message.message_id, profile_id)
        else:
            level_comments.pop(key, None)
        return
    else:
        return
    if not action:
        return
    if not raw_value.isdigit() or int(raw_value) <= 0:
        await update.effective_message.reply_text(
            "Please send a valid numeric Telegram user ID.")
        return
    user_id = int(raw_value)
    store = context.application.bot_data["store"]
    context.user_data.pop("user_admin_action", None)
    if action == "add":
        added = store.add_user(user_id)
        result = "User added." if added else "This user is already authorized."
    else:
        if store.is_admin(user_id):
            result = "The administrator cannot be removed."
        else:
            removed = store.remove_user(user_id)
            result = "User removed." if removed else "This user was not in the list."
    message_id = context.user_data.get("user_admin_message_id")
    if message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=update.effective_chat.id, message_id=message_id,
                text=result, reply_markup=_users_panel_keyboard())
            return
        except TelegramError:
            context.user_data.pop("user_admin_message_id", None)
    await update.effective_message.reply_text(
        result, reply_markup=_users_panel_keyboard())

async def cancel_user_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        await _deny_access(update)
        return
    context.user_data.pop("user_admin_action", None)
    await update.effective_message.reply_text(
        "Cancelled.", reply_markup=_users_panel_keyboard())

async def monthly_usage(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    status = await update.effective_message.reply_text("Checking Railway usage...")
    try:
        data = await _fetch_railway_usage()
        await status.edit_text(_format_railway_usage(data))
    except RailwayUsageError as exc:
        detail = _safe_error_text(exc)
        logger.warning("Railway usage query failed [%s]: %s", exc.code, detail)
        message = (
            "Railway usage is currently unavailable.\n"
            f"Diagnostic: {exc.code}\n"
            "Please check the Railway API token and exact workspace name.")
        # Show the sanitized CLI response only to the configured administrator.
        if _is_admin(update) and detail and detail != exc.code:
            message += f"\n\nRailway detail: {detail[:350]}"
        await status.edit_text(message)
    except Exception as exc:
        detail = _safe_error_text(exc)
        logger.exception("Unexpected Railway usage error")
        message = "Railway usage is currently unavailable.\nDiagnostic: RAILWAY_INTERNAL"
        if _is_admin(update) and detail:
            message += f"\n\nRailway detail: {detail[:350]}"
        await status.edit_text(message)

def parse_level_comment(text):
    value = (text or "").strip()
    if value == "0":
        return CUSTOM_PROFILE_ID
    if value in {"1", "2", "3", "4", "5"}:
        return 6 - int(value)
    return None


def _is_audio_document(document):
    if not document:
        return False
    mime = (document.mime_type or "").lower()
    if mime.startswith("audio/"):
        return True
    return (mime in {"", "application/octet-stream"} and
            Path(document.file_name or "").suffix.lower() in
            {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".oga", ".flac", ".wav", ".wma", ".aiff", ".alac"})


def extract_video(message):
    if message.video:
        return (message.video.file_id, message.video.file_size, message.video.file_name,
                message.video.file_unique_id)
    if message.audio:
        return (message.audio.file_id, message.audio.file_size, message.audio.file_name,
                message.audio.file_unique_id)
    if message.voice:
        return (message.voice.file_id, message.voice.file_size, "voice.ogg",
                message.voice.file_unique_id)
    if message.document and ((message.document.mime_type or "").startswith("video/") or _is_audio_document(message.document)):
        return (message.document.file_id, message.document.file_size, message.document.file_name,
                message.document.file_unique_id)
    return None

def _group_intake_entries(entries):
    groups = {}
    for entry in entries:
        media_group_id = entry.get("media_group_id")
        key = (("album", entry["chat_id"], media_group_id)
               if media_group_id else ("single", entry["token"]))
        groups.setdefault(key, []).append(entry)
    return list(groups.values())



class StoredTelegramMessage:
    def __init__(self, bot, chat_id, message_id, caption=None, caption_entities=None):
        self.bot = bot
        self.chat_id = int(chat_id)
        self.message_id = int(message_id)
        self.caption = caption
        self.caption_entities = list(caption_entities or [])

    async def reply_video(self, **kwargs):
        return await self.bot.send_video(chat_id=self.chat_id, **kwargs)

    async def reply_document(self, **kwargs):
        return await self.bot.send_document(chat_id=self.chat_id, **kwargs)

    async def reply_audio(self, **kwargs):
        return await self.bot.send_audio(chat_id=self.chat_id, **kwargs)


class StoredStatusMessage:
    def __init__(self, bot, chat_id, message_id):
        self.bot = bot
        self.chat_id = int(chat_id)
        self.message_id = int(message_id)

    async def edit_text(self, text, **kwargs):
        return await self.bot.edit_message_text(
            chat_id=self.chat_id, message_id=self.message_id, text=text, **kwargs)

    async def edit_reply_markup(self, reply_markup=None):
        return await self.bot.edit_message_reply_markup(
            chat_id=self.chat_id, message_id=self.message_id, reply_markup=reply_markup)

    async def delete(self):
        return await self.bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)


def _status_suffix(file_size=None, multiple=False, include_size=False):
    return f"\n\n<b>{_mb(file_size) if file_size else 'Unknown'}</b>" if include_size else ""


def _status_text(stage, file_size, multiple=False):
    icons = {
        "waiting": "⌛️ Waiting in queue...",
        "downloading": "📥 Downloading the original video...",
        "encoding": "🗜 Encoding...",
        "uploading": "📤 Encoding complete. Uploading the result...",
    }
    if stage == "uploading":
        return icons[stage]
    return icons[stage] + _status_suffix(file_size, multiple, stage in {"waiting", "downloading"})


def _has_multiple_jobs_for_owner(chat_id, user_id):
    try:
        rows = USER_STORE.list_video_jobs(("intake", "queued", "waiting_selection", "processing"))
        return sum(1 for row in rows
                   if row["chat_id"] == chat_id and row["user_id"] == user_id) > 1
    except Exception:
        return False


def _has_multiple_jobs(application, job):
    return _has_multiple_jobs_for_owner(job.chat_id, job.user_id)


async def _safe_reply(message, text, reply_markup=None, parse_mode=None):
    try:
        return await message.reply_text(
            text, reply_markup=reply_markup, parse_mode=parse_mode,
            reply_parameters=ReplyParameters(message_id=message.message_id))
    except TelegramError:
        logger.exception("Could not send video status message; processing will continue.")
        return None


async def _expire_video_menu(job, application):
    """Choose the default after seven seconds, while leaving a final callback window."""
    try:
        await asyncio.sleep(7)
        if job.selection.done():
            return
        store = application.bot_data["store"]
        row = store.get_video_job(job.token)
        if not row or row["state"] == "cancelled":
            job.selection.set_result((
                job.default_profile_id, job.default_include_audio,
                job.default_display_name or _profile_display_name(job.default_profile_id)))
            return

        # Do not persist the default choice here. The queue worker performs a
        # final synchronous DB check immediately before processing, allowing
        # a callback already delivered to the bot to override this timeout.
        job.selection.set_result((
            job.default_profile_id, job.default_include_audio,
            job.default_display_name or _profile_display_name(job.default_profile_id)))
        if job.status_message:
            try:
                await job.status_message.edit_text(
                    _status_text("waiting", job.file_size,
                                 _has_multiple_jobs(application, job)),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_cancel_keyboard(job.token))
            except TelegramError:
                logger.warning("Could not update the expired compression menu.")
    except asyncio.CancelledError:
        raise


async def _flush_video_intake(application, generation):
    await asyncio.sleep(1.0)
    lock = application.bot_data["video_intake_lock"]
    async with lock:
        if generation != application.bot_data["video_intake_generation"]:
            return
        batch = list(application.bot_data["video_intake"])
        application.bot_data["video_intake"].clear()
        application.bot_data["video_intake_task"] = None

    for group in _group_intake_entries(batch):
        for entry in group:
            persisted = application.bot_data["store"].get_video_job(entry["token"])
            if not persisted or persisted["state"] == "cancelled":
                application.bot_data["store"].delete_video_job(entry["token"])
                continue
            default_profile = DEFAULT_PROFILE_ID
            default_include_audio = True
            default_display_name = _profile_display_name(DEFAULT_PROFILE_ID)
            status = None
            selection = None
            job = None
            queued = False
            try:
                try:
                    default_profile, default_include_audio, default_display_name = _default_profile_choice(
                        application.bot_data["store"], entry["chat_id"])
                except Exception:
                    logger.exception("Could not read the default profile; using the built-in default.")

                if entry.get("media_kind") == "audio":
                    default_profile, default_include_audio, default_display_name = -4, True, "Opus"
                message = entry["message"]
                comment_profile_id = persisted.get("selected_profile_id")
                if comment_profile_id is not None:
                    auto_profile_id = comment_profile_id
                    auto_include_audio = True
                    auto_display_name = _profile_display_name(auto_profile_id)
                else:
                    auto_profile_id = None
                    auto_include_audio = True
                    auto_display_name = None
                if auto_profile_id is not None:
                    status = await _safe_reply(
                        message, _status_text("waiting", entry["file_size"], _has_multiple_jobs_for_owner(entry["chat_id"], entry["user_id"])),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_cancel_keyboard(entry["token"]))
                    selection = asyncio.get_running_loop().create_future()
                    selection.set_result((
                        auto_profile_id, auto_include_audio, auto_display_name))
                else:
                    file_size = entry["file_size"]
                    size_text = _mb(file_size) if file_size else "Unknown"
                    file_name = entry["file_name"]
                    name_text = Path(file_name).name if file_name else "Received video"
                    status = await _safe_reply(
                        message,
                        f"{name_text}\nSize: {size_text}\nChoose the compression level:",
                        reply_markup=(audio_keyboard if entry.get("media_kind") == "audio" else video_keyboard)(entry["token"]))
                    selection = asyncio.get_running_loop().create_future()

                if status:
                    application.bot_data["store"].remember_retry_source(
                        entry["chat_id"], status.message_id, message.message_id, entry["user_id"])
                job = VideoJob(
                    token=entry["token"], media_kind=entry.get("media_kind", "video"), chat_id=entry["chat_id"],
                    user_id=entry["user_id"], file_id=entry["file_id"],
                    original_message=message, status_message=status,
                    selection=selection, default_profile_id=default_profile,
                    file_size=entry["file_size"],
                    file_name=entry["file_name"],
                    file_unique_id=entry["file_unique_id"],
                    default_include_audio=default_include_audio,
                    default_display_name=default_display_name,
                    source_message_id=(entry.get("source_message_id") or application.bot_data["store"].retry_source(entry["chat_id"], message.message_id, entry["user_id"]) or message.message_id))
                if auto_profile_id is None:
                    pending_videos[job.token] = job
                application.bot_data["store"].update_video_job(
                    job.token,
                    status_message_id=status.message_id if status else None,
                    state="waiting_selection" if auto_profile_id is None else "queued",
                    selected_profile_id=auto_profile_id,
                    include_audio=auto_include_audio if auto_profile_id is not None else True,
                    display_name=auto_display_name)
                # Unselected menus are not queue entries. Only explicit choices
                # (including preselected intake entries) may enter the worker.
                if auto_profile_id is not None:
                    application.bot_data["video_queue"].put_nowait(job)
                queued = True

            except Exception:
                logger.exception("Could not prepare a video queue entry.")
                if not queued:
                    application.bot_data["store"].update_video_job(entry["token"], state="cancelled")
                    await _safe_reply(entry["message"], "❌ Could not prepare the video menu. Please send it again.")


async def again_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    message = update.effective_message
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    args = getattr(context, "args", []) or []
    from delete_files import resolve_action_source, resolve_retry_source
    store = context.bot_data["store"]
    source_id = (resolve_action_source(store, chat_id, args[0], user_id) if args else
                 resolve_retry_source(store, chat_id, message.reply_to_message, user_id)
                 if message.reply_to_message else None)
    if source_id is None and not args:
        await message.reply_text("Reply to the encoded file with /again, or use its Again button.")
        return
    if source_id is None:
        await message.reply_text("Original file not found, or it does not belong to your account.")
        return
    try:
        original = await context.bot.forward_message(
            chat_id=chat_id, from_chat_id=chat_id, message_id=source_id)
    except TelegramError:
        await message.reply_text("Could not resend the original file. It may have been deleted.")
        return
    await receive_video(update, context, original=original, source_message_id=source_id)


async def receive_video(update: Update, context: ContextTypes.DEFAULT_TYPE, original=None, source_message_id=None):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    message = original or update.effective_message
    video_data = extract_video(message)
    if not video_data:
        return
    file_id, file_size, file_name, file_unique_id = video_data
    if file_size and file_size > MAX_INPUT_BYTES:
        await message.reply_text("❌ Input exceeds the 2000 MiB Local Bot API limit.")
        return
    media_kind = ("audio" if (message.audio or message.voice or
                  _is_audio_document(message.document))
                  else "video")
    application = context.application
    token = uuid.uuid4().hex[:12]
    if original is not None:
        application.bot_data.setdefault("retry_tokens", set()).add(token)
    level_comments = application.bot_data.setdefault("level_comments", {})
    comment_key = (update.effective_chat.id, update.effective_user.id)
    previous_comment = level_comments.pop(comment_key, None)
    comment_profile_id = None
    # Every video requires an explicit menu selection.
    entry = {
        "token": token, "chat_id": update.effective_chat.id,
        "user_id": update.effective_user.id, "file_id": file_id,
        "file_size": file_size, "file_name": file_name,
        "file_unique_id": file_unique_id,
        "message": message, "media_group_id": message.media_group_id, "media_kind": media_kind,
        "source_message_id": source_message_id or message.message_id,
        "caption": message.caption,
        "caption_entities": [entity.to_dict() for entity in (message.caption_entities or [])],
        "comment_profile_id": comment_profile_id,
    }
    lock = application.bot_data["video_intake_lock"]
    application.bot_data["store"].remember_original_source(
        entry["chat_id"], entry["source_message_id"], entry["user_id"])
    if entry["source_message_id"] != message.message_id:
        application.bot_data["store"].remember_retry_source(
            entry["chat_id"], message.message_id,
            entry["source_message_id"], entry["user_id"])
    application.bot_data["store"].add_video_job(
        token=token, chat_id=entry["chat_id"], user_id=entry["user_id"],
        file_id=file_id, file_size=file_size, file_name=file_name,
        file_unique_id=file_unique_id,
        original_message_id=message.message_id,
        media_group_id=message.media_group_id, state="intake",
        selected_profile_id=comment_profile_id,
        caption=message.caption,
        caption_entities=entry["caption_entities"], media_kind=media_kind)
    async with lock:
        application.bot_data["video_intake"].append(entry)
        application.bot_data["video_intake_generation"] += 1
        generation = application.bot_data["video_intake_generation"]
        application.bot_data["video_intake_task"] = application.create_task(
            _flush_video_intake(application, generation))


def _encode_key(file_id, unique_id, profile, include_audio):
    return (unique_id or file_id, json.dumps(
        {"profile": asdict(profile), "audio": bool(include_audio)},
        sort_keys=True, separators=(",", ":")))


async def _already_processing(application, job, profile, include_audio):
    store = application.bot_data["store"]
    if job.token in application.bot_data.get("retry_tokens", set()):
        return False
    key = _encode_key(job.file_id, job.file_unique_id, profile, include_audio)
    if store.encode_completed(*key):
        return True
    active = application.bot_data.get("active_job")
    if active and active.token != job.token:
        row = store.get_video_job(active.token)
        if row and row.get("selected_profile_id") is not None:
            other = _resolve_profile(store, active.chat_id, row["selected_profile_id"])
            if other and _encode_key(active.file_id, active.file_unique_id, other,
                                     bool(row["include_audio"])) == key:
                return True
    return False


async def _wait_for_disk(status_message, file_id, unique_id, file_size, token):
    cached = _cache_path(unique_id, file_id)
    while True:
        cleanup_expired_cache()
        required = 56 * 1024 * 1024 + (0 if cached.exists() else int(file_size or 0))
        delay = disk_wait_seconds(required, protected=(cached,))
        if delay == 0:
            return
        if delay is None:
            raise OSError(errno.ENOSPC, "Insufficient disk space after evicting inactive cache")
        if status_message:
            try:
                await status_message.edit_text(
                    f"⌛️ Waiting for disk cleanup. Approximately {max(1, (delay + 59) // 60)} minute(s) "
                    "until enough space is available. Processing will resume automatically.",
                    reply_markup=_cancel_keyboard(token) if token else None)
            except TelegramError:
                logger.warning("Could not update disk wait status.")
        await asyncio.sleep(min(delay, 30))


def _estimated_finish(info, profile):
    pixels = info.width * info.height
    factor = max(0.5, min(5.0, pixels / (1280 * 720)))
    speed = 0.65 if profile.video_codec == "x265" else 1.5
    if profile.use_two_pass:
        speed /= 1.7
    seconds = max(10, info.duration_seconds * factor / speed)
    try:
        zone = ZoneInfo(os.getenv("ANYMEDIA_TIMEZONE", "Asia/Tehran"))
    except Exception:
        zone = ZoneInfo("UTC")
    return datetime.fromtimestamp(time.time() + seconds, zone).strftime("%H:%M")


async def video_queue_worker(application):
    queue = application.bot_data["video_queue"]
    store = application.bot_data["store"]
    while True:
        job = await queue.get()
        try:
            row = store.get_video_job(job.token)
            if not row or row["state"] == "cancelled":
                if job.status_message:
                    try:
                        await job.status_message.edit_text("❌ Cancelled\n" + _cancel_actions(job.source_message_id or job.original_message.message_id), reply_markup=None)
                    except TelegramError:
                        pass
                store.delete_video_job(job.token)
                pending_videos.pop(job.token, None)
                continue
            # Only an explicit menu choice can start processing.
            profile_id, include_audio, display_name = await job.selection
            row = store.get_video_job(job.token)
            if not row or row["state"] == "cancelled":
                if job.status_message:
                    try:
                        await job.status_message.edit_text("❌ Cancelled\n" + _cancel_actions(job.source_message_id or job.original_message.message_id), reply_markup=None)
                    except TelegramError:
                        pass
                store.delete_video_job(job.token)
                pending_videos.pop(job.token, None)
                continue

            # A late callback is written to SQLite before its first network
            # await. Prefer that choice if it arrived before processing starts.
            if row["selected_profile_id"] is not None:
                profile_id = row["selected_profile_id"]
                include_audio = bool(row["include_audio"])
                display_name = row["display_name"] or _profile_display_name(profile_id)
            profile = _resolve_profile(store, job.chat_id, profile_id)
            if profile is not None and row.get("cut_start") is not None and row.get("cut_end") is not None:
                profile = replace(profile, cut_start=row["cut_start"], cut_end=row["cut_end"])
            if profile is not None and display_name == "Gif LQ":
                profile = replace(profile, use_two_pass=False)
            if profile is None:
                profile_id = DEFAULT_PROFILE_ID
                profile = PROFILES[DEFAULT_PROFILE_ID]
                display_name = _profile_display_name(profile_id)
            pending_videos.pop(job.token, None)
            store.update_video_job(job.token, state="processing")
            task = asyncio.create_task(process_video(
                job.pending, profile, job.status_message, application,
                include_audio=include_audio, display_name=display_name,
                job_token=job.token))
            application.bot_data["active_job"] = job
            application.bot_data["active_task"] = task
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                application.bot_data["active_job"] = None
                application.bot_data["active_task"] = None
            store.delete_video_job(job.token)
            application.bot_data.get("retry_tokens", set()).discard(job.token)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in video queue worker.")
            if job.status_message:
                try:
                    await job.status_message.edit_text("❌ " + DIAGNOSTICS["INTERNAL"])
                except TelegramError:
                    pass
            store.delete_video_job(job.token)
        finally:
            queue.task_done()


def _cancel_actions(source_id):
    return f"/again_{source_id} · /delete_{source_id}"


async def _cancel_video_job(application, chat_id, user_id, token):
    store = application.bot_data["store"]
    target = store.get_video_job(token)
    if (not target or target["chat_id"] != chat_id
            or target["user_id"] != user_id
            or target["state"] not in {"intake", "queued", "waiting_selection", "processing"}):
        return False

    store.update_video_job(token, state="cancelled")
    queued_job = pending_videos.pop(token, None)
    if queued_job and not queued_job.selection.done():
        queued_job.selection.set_result((
            queued_job.default_profile_id, True,
            _profile_display_name(queued_job.default_profile_id)))
        store.delete_video_job(token)

    active = application.bot_data.get("active_job")
    task = application.bot_data.get("active_task")
    if active and active.token == token and task and not task.done():
        task.cancel()

    source_id = (store.retry_source(chat_id, target["original_message_id"], user_id)
                 or target["original_message_id"])
    status_id = target.get("status_message_id")
    if status_id:
        store.remember_retry_source(chat_id, status_id, source_id, user_id)
        try:
            await application.bot.edit_message_text(
                chat_id=chat_id, message_id=status_id, text="❌ Cancelled\n" + _cancel_actions(source_id),
                reply_markup=None)
            return True
        except TelegramError:
            pass
    try:
        await application.bot.send_message(
            chat_id=chat_id, text="❌ Cancelled\n" + _cancel_actions(job.source_message_id or job.original_message.message_id),
            reply_parameters=ReplyParameters(message_id=target["original_message_id"]))
    except TelegramError:
        logger.exception("Could not post cancellation confirmation for job %s.", token)
    return True


async def cancel_current(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    chat_id, user_id = update.effective_chat.id, update.effective_user.id
    rows = [
        row for row in context.application.bot_data["store"].list_video_jobs(
            ("intake", "queued", "waiting_selection", "processing"))
        if row["chat_id"] == chat_id and row["user_id"] == user_id
    ]
    token = context.args[0] if context.args else None
    if token:
        cancelled = await _cancel_video_job(context.application, chat_id, user_id, token)
        if not cancelled:
            await context.application.bot.send_message(
                chat_id=chat_id, text="No matching active video job was found.")
        return
    if len(rows) == 1:
        await _cancel_video_job(context.application, chat_id, user_id, rows[0]["token"])
        return
    # For multiple jobs, use the per-video Cancel buttons. Never show a chooser
    # from the generic command because it cannot identify the intended video.
    return



async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("user_admin_action"):
        await cancel_user_action(update, context)
        return
    await cancel_current(update, context)


async def cancel_remainings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    count = context.application.bot_data["store"].cancel_video_jobs(
        chat_id=update.effective_chat.id, user_id=update.effective_user.id,
        include_active=False)
    for token, job in list(pending_videos.items()):
        if job.chat_id == update.effective_chat.id and job.user_id == update.effective_user.id:
            pending_videos.pop(token, None)
            if not job.selection.done():
                job.selection.set_result((job.default_profile_id, True,
                                          _profile_display_name(job.default_profile_id)))
            context.application.bot_data["store"].delete_video_job(token)
    await update.effective_message.reply_text(f"❌ Cancelled {count} remaining queued video(s). Current processing, if any, will continue.")


async def cancel_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await _deny_access(update)
        return
    count = context.application.bot_data["store"].cancel_video_jobs(
        chat_id=update.effective_chat.id, user_id=update.effective_user.id,
        include_active=True)
    active = context.application.bot_data.get("active_job")
    task = context.application.bot_data.get("active_task")
    if active and active.chat_id == update.effective_chat.id and active.user_id == update.effective_user.id and task and not task.done():
        task.cancel()
    for token, job in list(pending_videos.items()):
        if job.chat_id == update.effective_chat.id and job.user_id == update.effective_user.id:
            pending_videos.pop(token, None)
            if not job.selection.done():
                job.selection.set_result((job.default_profile_id, True,
                                          _profile_display_name(job.default_profile_id)))
            context.application.bot_data["store"].delete_video_job(token)
    await update.effective_message.reply_text(f"❌ Cancelled {count} queued/active video job(s).")

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_authorized(update):
        await query.answer("Access denied.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) < 2 and parts[0] != "leback":
        return
    action = parts[0]
    video_selection_action = action in {"enc", "use", "passthrough"}
    if not video_selection_action:
        try:
            await query.answer()
        except TelegramError:
            logger.warning("Could not acknowledge a callback query; processing its action anyway.")
    chat_id = update.effective_chat.id
    store = context.application.bot_data["store"]
    if action == "deletefiles":
        await delete_files_callback(update, context, _options_keyboard(_is_admin(update)))
        return
    if action == "nav":
        if len(parts) > 1 and parts[1] == "back":
            context.user_data.pop("custom_level_editor", None)
            context.user_data.pop("levels_editor", None)
            await query.edit_message_text(
                "Welcome to AnyMedia!\n\n"
                "Send or forward a video or audio file to get started. "
                "Use /options to view bot commands and /monthly for Railway resource usage.")
        return
    if action == "option":
        target = parts[1] if len(parts) > 1 else ""
        if target == "back":
            context.user_data.pop("user_admin_action", None)
            context.user_data.pop("levels_editor", None)
            await query.edit_message_text(
                "AnyMedia Options", reply_markup=_options_keyboard(_is_admin(update)))
        elif target == "custom":
            await custom_level_placeholder(update, context, query=query)
        elif target == "editor":
            await _show_levels_editor(query, context)
        elif target == "captions":
            caption_type = store.get_caption_type(chat_id)
            await query.edit_message_text(
                "Captions Types\nChoose the caption for encoded videos:",
                reply_markup=_caption_types_keyboard(caption_type))
        elif target == "deletefiles":
            await query.edit_message_text("Delete Files — select the number of recent bot messages:", reply_markup=delete_keyboard())
        elif target == "help":
            await query.edit_message_text("Help", reply_markup=_help_keyboard())
        elif target == "clean":
            if not _is_admin(update):
                await query.edit_message_text("Administrator only.")
                return
            usage_path = DATA_DIR if DATA_DIR.exists() else (CACHE_DIR if CACHE_DIR.exists() else Path.cwd())
            used, budget = managed_storage_usage(), storage_budget_bytes()
            used_percent = used / budget * 100 if budget else 0
            disk_caption = (f"\n\nManaged cache: {_format_media_size(used)} / "
                            f"{_format_media_size(budget)} ({used_percent:.1f}%)"
                            "\nBudget is an application limit, not Railway's reported quota.")
            await query.edit_message_text("Do you want to empty the storage?" + disk_caption,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Yes", callback_data="clean:yes"),
                    InlineKeyboardButton("No", callback_data="clean:no")]]))
        elif target == "cancel":
            context.user_data.pop("custom_level_editor", None)
            context.user_data.pop("levels_editor", None)
            context.user_data.pop("user_admin_action", None)
            await query.edit_message_text("Options menu closed.", reply_markup=None)
        elif target == "users" and _is_admin(update):
            context.user_data.pop("user_admin_action", None)
            await query.edit_message_text(
                "User management", reply_markup=_users_panel_keyboard())
        return
    if action == "clean":
        if not _is_admin(update):
            await query.edit_message_text("Administrator only.")
            return
        if parts[1] == "yes":
            count, freed = clean_storage()
            message = f"Storage cleaned: {count} cached file(s), {_mb(freed)} freed. Active files were kept."
        else:
            message = "Storage cleanup cancelled."
        await query.edit_message_text(message, reply_markup=None)
        return
    if action == "help":
        target = parts[1] if len(parts) > 1 else ""
        if target == "errors" or target.startswith("errors_"):
            entries = list(DIAGNOSTICS.items()) + RAILWAY_DIAGNOSTICS
            pages = (len(entries) + 2) // 3
            try:
                page = int(target.split("_")[1]) if "_" in target else 0
            except (ValueError, IndexError):
                page = 0
            page = max(0, min(page, pages - 1))
            lines = [f"<b>Errors and Causes ({page + 1}/{pages})</b>"]
            lines.extend(f"<b>{html.escape(code)}</b>\n{html.escape(description)}"
                         for code, description in entries[page * 3:page * 3 + 3])
            buttons = []
            if page:
                buttons.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"help:errors_{page - 1}"))
            if page + 1 < pages:
                buttons.append(InlineKeyboardButton("Next ➡️", callback_data=f"help:errors_{page + 1}"))
            await query.edit_message_text("\n\n".join(lines), parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(([buttons] if buttons else []) + [[
                    InlineKeyboardButton("⬅️ Back", callback_data="help:back")]]))
        elif target == "levels":
            await query.edit_message_text(
                _encoding_levels_text(store, chat_id), parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⬅️ Back", callback_data="help:back")]]))
        elif target == "back":
            await query.edit_message_text("Help", reply_markup=_help_keyboard())
        elif target == "options":
            await query.edit_message_text(
                "AnyMedia Options", reply_markup=_options_keyboard(_is_admin(update)))
        return
    if action == "leback":
        await _show_levels_editor(query, context)
        return
    if action == "lelevel":
        try:
            profile_id = int(parts[1])
        except (ValueError, IndexError):
            return
        if profile_id not in PROFILES and profile_id not in {-1, -4, -5, -7, -8, -9}:
            return
        token = uuid.uuid4().hex[:8]
        if profile_id == -1:
            saved = store.get_level_profile(chat_id, -1) or {}
            passthrough_levels = {"opus15": 15, "opus40": 40, "aac56": 56}
            passthrough_levels.update(saved.get("passthrough_levels", {}))
            codec = str(saved.get("audio_codec", "opus")).lower()
            rate = str(saved.get("audio", "15"))
            if codec not in {"opus", "aac"}:
                codec, rate = "opus", "15"
            allowed = {"opus": {"15", "25", "40", "56"}, "aac": {"48", "64"}}
            if rate not in allowed[codec]:
                rate = "15" if codec == "opus" else "48"
            config = {"_passthrough": True, "_audio_codec": codec,
                      "audio": rate, "passthrough_levels": passthrough_levels}
        elif profile_id in {-4, -5}:
            config = {"_audio_codec": "Opus" if profile_id == -4 else "AAC",
                      "audio": str(_resolve_profile(store, chat_id, profile_id).audio_bitrate_kbps)}
        else:
            config = store.get_level_profile(chat_id, profile_id) or _base_level_config(profile_id)
        if profile_id in PROFILES:
            config = dict(config, _profile_id=profile_id)
        context.user_data["levels_editor"] = {
            "token": token, "profile_id": profile_id, "config": dict(config),
            "message_id": query.message.message_id,
        }
        await query.edit_message_text(
            f"Levels Editor  |  { {-1: 'Passthrough', -4: 'Opus', -5: 'AAC'}.get(profile_id, PROFILES[profile_id].name if profile_id in PROFILES else 'Custom') }",
            reply_markup=_level_editor_keyboard(token, config))
        return
    if action in {"le", "les"}:
        session = context.user_data.get("levels_editor")
        if (not session or len(parts) < 2 or parts[1] != session.get("token")
                or query.message.message_id != session.get("message_id")):
            await query.edit_message_text("This Levels Editor session has expired.")
            return
        if action == "le":
            if len(parts) != 4:
                return
            key, value = parts[2], parts[3]
            if session["profile_id"] == -1:
                if key == "edit" and value in {"opus15", "opus40", "aac56"}:
                    session["editing_passthrough_key"] = value
                    label = {"opus15": "Opus 15", "opus40": "Opus 40", "aac56": "AAC 56"}[value]
                    await query.edit_message_text(
                        f"Send a numeric bitrate for {label} (8–512 kbps).",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"le:{session['token']}:back:passthrough")]]))
                    return
                config = session["config"]
                if key == "back":
                    session.pop("editing_passthrough_key", None)
                    await query.edit_message_text("Levels Editor  |  Passthrough",
                        reply_markup=_level_editor_keyboard(session["token"], config))
                    return
                if key == "codec" and value in {"opus", "aac"}:
                    config["_audio_codec"] = value
                    allowed = {"15", "25", "40", "56"} if value == "opus" else {"48", "64"}
                    if config.get("audio") not in allowed:
                        config["audio"] = "15" if value == "opus" else "48"
                elif key == "audio":
                    allowed = {"15", "25", "40", "56"} if config.get("_audio_codec") == "opus" else {"48", "64"}
                    if value not in allowed:
                        return
                    config["audio"] = value
                else:
                    return
                await query.edit_message_reply_markup(
                    reply_markup=_level_editor_keyboard(session["token"], config))
                return
            elif session["profile_id"] in {-4, -5}:
                rates = {15, 25, 40, 56} if session["profile_id"] == -4 else {48, 64}
                if key != "audio" or value not in {str(rate) for rate in rates}:
                    return
                session["config"][key] = value
            else:
                if key == "audio_codec":
                    if value not in {"opus", "aac"}:
                        return
                    session["config"][key] = value
                    if LEVEL_AUDIO_CODECS.get(session["config"]["audio"]) != value:
                        session["config"]["audio"] = "40" if value == "opus" else "48"
                    await query.edit_message_reply_markup(
                        reply_markup=_level_editor_keyboard(session["token"], session["config"]))
                    return
                if key not in LEVEL_EDITOR_ROWS or value not in dict(LEVEL_EDITOR_ROWS[key]):
                    return
                pid = session["profile_id"]
                if key == "bitrate" and ((pid in {1, 2, 3} and value == "400") or
                                          (pid in {4, 5} and value == "135")):
                    return
                
                session["config"][key] = value
                if key == "audio":
                    session["config"]["audio_codec"] = _level_audio_codec(value, session["config"].get("audio_codec", "opus").lower())
            await query.edit_message_reply_markup(
                reply_markup=_level_editor_keyboard(session["token"], session["config"]))
            return
        saved_config = dict(session["config"])
        saved_config.pop("_profile_id", None)
        if session["profile_id"] == -1:
            saved_config = {
                "audio_codec": saved_config.get("_audio_codec", "opus"),
                "audio": saved_config.get("audio", "15"),
                "passthrough_levels": saved_config.get("passthrough_levels",
                    {"opus15": 15, "opus40": 40, "aac56": 56}),
            }
        store.save_level_profile(chat_id, session["profile_id"], saved_config)
        label = {-1: "Passthrough", -4: "Opus", -5: "AAC"}.get(
            session["profile_id"], f"Level {6 - session['profile_id']}")
        await query.edit_message_text(
            f"{label} settings saved.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️ Back to Levels Editor", callback_data="option:editor")]]))
        context.user_data.pop("levels_editor", None)
        return
    if action in {"cl", "cls", "clx"}:
        session = context.user_data.get("custom_level_editor")
        if not session or len(parts) < 2 or parts[1] != session.get("token"):
            await query.edit_message_text("This custom-level editor has expired.")
            return
        if action == "clx":
            if query.message.message_id != session.get("message_id"):
                return
            context.user_data.pop("custom_level_editor", None)
            await query.edit_message_text(
                "Custom level editing cancelled.",
                reply_markup=_options_keyboard(_is_admin(update)))
            return
        if action == "cl":
            if len(parts) != 4:
                return
            row, value = parts[2], parts[3]
            if row not in CUSTOM_LEVEL_ROWS or value not in dict(CUSTOM_LEVEL_ROWS[row][1]):
                return
            if session.get("message_id") != query.message.message_id:
                return
            session["config"][row] = value
            await query.edit_message_reply_markup(
                reply_markup=_custom_editor_keyboard(session["token"], session["config"]))
            return
        if query.message.message_id != session.get("message_id"):
            return
        config = dict(session["config"])
        config["two_pass"] = config.pop("passes") == "2"
        store.save_custom_profile(chat_id, config)
        await query.edit_message_text(_custom_profile_summary(config))
        context.user_data.pop("custom_level_editor", None)
        return
    if action == "captiontype":
        caption_type = parts[1] if len(parts) > 1 else ""
        if caption_type not in {"specs", "original", "none"}:
            return
        store.set_caption_type(chat_id, caption_type)
        await query.edit_message_text(
            "Caption type saved.", reply_markup=None)
        return
    if action == "users":
        if not _is_admin(update):
            await query.edit_message_text("Administrator only.")
            return
        operation = parts[1] if len(parts) > 1 else ""
        if operation == "panel":
            context.user_data.pop("user_admin_action", None)
            context.user_data.pop("user_admin_message_id", None)
            await query.edit_message_text(
                "User management", reply_markup=_users_panel_keyboard())
        elif operation == "list":
            await _show_user_list(query, store)
        elif operation == "add":
            context.user_data["user_admin_action"] = "add"
            context.user_data["user_admin_message_id"] = query.message.message_id
            await query.edit_message_text(
                "Send user ID  |  Help: @userinfobot",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⬅️ Back", callback_data="users:panel")]]))
        elif operation == "remove":
            if len(parts) == 3 and parts[2].isdigit():
                user_id = int(parts[2])
                if store.is_admin(user_id):
                    notice = "Administrators cannot be removed."
                else:
                    removed = store.remove_user(user_id)
                    notice = (f"User {user_id} removed." if removed
                              else f"User {user_id} was not in the authorized list.")
                await _show_removable_users(query, store, notice)
            else:
                await _show_removable_users(query, store)
        return
    if action == "canceljob":
        if len(parts) != 2:
            return
        await _cancel_video_job(
            context.application, update.effective_chat.id,
            update.effective_user.id, parts[1])
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return
    if action in {"duration", "cut"}:
        token = parts[1]
        job = pending_videos.get(token)
        row = store.get_video_job(token) if job else None
        if not job or job.chat_id != chat_id or job.user_id != update.effective_user.id or not row or row["state"] != "waiting_selection":
            await query.edit_message_text("This request has expired.")
            return
        if action == "duration":
            await query.edit_message_text("Duration: choose a level", reply_markup=(audio_keyboard if job.media_kind == "audio" else video_keyboard)(token, duration=True))
        else:
            try:
                pid = int(parts[2])
            except (ValueError, IndexError):
                return
            if job.media_kind == "audio" and pid not in {-4, -5, -6}:
                return
            if pid == -1:
                await query.edit_message_text(
                    "Passthrough — choose the audio level:",
                    reply_markup=_passthrough_keyboard(token, store, chat_id, cut=True))
                return
            if pid not in PROFILES and pid not in {CUSTOM_PROFILE_ID, -1, -4, -5, -6, -7, -8, -9}:
                return
            context.user_data.setdefault("cut_requests", {})[chat_id] = (token, pid)
            await query.edit_message_text("Send the time range as text: HH:MM:SS - HH:MM:SS\nExample: 00:20:11 - 00:18:00\n\n<code>00:00:00 - 00:00:00</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=_cancel_keyboard(token))
        return
    if action not in {"enc", "use", "passthrough", "passthroughlevel"}:
        return
    token = parts[1]
    job = pending_videos.get(token)
    row = store.get_video_job(token) if job else None
    if (not job or job.chat_id != chat_id
            or job.user_id != update.effective_user.id
            or not row or row["state"] != "waiting_selection"):
        await query.edit_message_text("This request has expired. Please send the video again.")
        return
    include_audio = action != "gif"
    if action == "passthrough":
        await query.answer()
        await query.edit_message_text(
            "Passthrough — choose the audio level:",
            reply_markup=_passthrough_keyboard(token, store, chat_id))
        return
    if action == "passthroughlevel":
        slot = parts[2] if len(parts) > 2 else ""
        profile_id = {"opus15": -7, "opus40": -8, "aac56": -9}.get(slot)
        if profile_id is None:
            return
        include_audio = True
        display_name = _profile_display_name(profile_id)
        if len(parts) > 3 and parts[3] == "cut":
            context.user_data.setdefault("cut_requests", {})[chat_id] = (token, profile_id)
            await query.edit_message_text(
                "Send the time range as text: HH:MM:SS - HH:MM:SS",
                reply_markup=_cancel_keyboard(token))
            return
    else:
        try:
            profile_id = int(parts[2]) if action == "enc" else DEFAULT_PROFILE_ID
        except (ValueError, IndexError):
            return
        display_name = f"Compression Level: {6 - profile_id}"
        if profile_id in {-2, -3}:
            profile_id = DEFAULT_PROFILE_ID
    if job.media_kind == "audio" and profile_id not in {-4, -5, -6}:
        await query.answer("Choose an audio level.", show_alert=True)
        return
    if profile_id in {-1, -4, -5, -6, -7, -8, -9}:
        pass
    elif profile_id == CUSTOM_PROFILE_ID:
        pass
    elif profile_id not in PROFILES:
        profile_id = DEFAULT_PROFILE_ID
    display_name = _profile_display_name(profile_id)
    selected_profile = _resolve_profile(store, chat_id, profile_id)
    if selected_profile and display_name == "Gif LQ":
        selected_profile = replace(selected_profile, use_two_pass=False)
    store.update_video_job(token, state="queued", selected_profile_id=profile_id,
                           include_audio=include_audio, display_name=display_name)
    if not job.selection.done():
        job.selection.set_result((profile_id, include_audio, display_name))
        context.application.bot_data["video_queue"].put_nowait(job)
    try:
        await query.answer()
    except TelegramError:
        logger.warning("Could not acknowledge a video selection callback.")
    await query.edit_message_text(
        _status_text("waiting", job.file_size, _has_multiple_jobs(context.application, job)),
        parse_mode=ParseMode.HTML, reply_markup=_cancel_keyboard(token))

def _classify_processing_error(exc, stage):
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "DISK_FULL"
    if isinstance(exc, MemoryError):
        return "RAM_EXHAUSTED"
    if isinstance(exc, FileNotFoundError):
        return "ENCODER_MISSING" if stage != "download" else "TELEGRAM_DOWNLOAD"
    if isinstance(exc, TelegramError):
        return "TELEGRAM_DOWNLOAD" if stage == "download" else "TELEGRAM_UPLOAD"
    if isinstance(exc, EncodingError):
        message = str(exc).lower()
        if any(term in message for term in ("no space left", "disk full")):
            return "DISK_FULL"
        if any(term in message for term in ("out of memory", "cannot allocate memory", "memory allocation")):
            return "RAM_EXHAUSTED"
        if "killed" in message:
            return "CPU_LIMIT"
        if "2000 mib" in message:
            return "INPUT_TOO_LARGE"
        if "timed out" in message:
            return "CPU_LIMIT" if stage == "encode" else "ENCODE_TIMEOUT"
        if any(term in message for term in ("metadata", "probe", "dimensions are invalid")):
            return "VIDEO_ANALYSIS"
        if any(term in message for term in ("output", "validation")):
            return "OUTPUT_INVALID"
        return "ENCODE_FAILED"
    if stage == "download":
        return "TELEGRAM_DOWNLOAD"
    return "INTERNAL"

def _safe_error_text(exc):
    message = str(exc).strip() or type(exc).__name__
    for secret in (
        BOT_TOKEN,
        os.getenv("RAILWAY_API_TOKEN", "").strip(),
        os.getenv("RAILWAY_TOKEN", "").strip(),
        os.getenv("TELEGRAM_API_HASH", "").strip(),
    ):
        if secret:
            message = message.replace(secret, "[REDACTED]")
    return message[:700]

async def process_video(pending, profile, status_message,
                        context: ContextTypes.DEFAULT_TYPE,
                        include_audio=True, display_name=None, job_token=None):
    _, _, file_id, original_message = pending[:4]
    file_size = pending[4] if len(pending) > 4 else None
    file_name = pending[5] if len(pending) > 5 else None
    file_unique_id = pending[6] if len(pending) > 6 else None
    original_profile, original_include_audio = profile, include_audio
    input_path = None
    async with encoding_semaphore:
        stage = "download"
        try:
            await context.bot.send_chat_action(chat_id=original_message.chat_id,
                                                action=ChatAction.TYPING)
            if status_message:
                try:
                    await status_message.edit_text(
                        _status_text("downloading", file_size,
                                     len(USER_STORE.list_video_jobs(("intake", "queued", "waiting_selection", "processing"))) > 1),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_cancel_keyboard(job_token) if job_token else None)
                except TelegramError:
                    logger.warning("Could not update queued video status.")
            await _wait_for_disk(status_message, file_id, file_unique_id, file_size, job_token)
            input_path, cache_hit = await get_cached_telegram_file(
                context.bot, file_id, file_unique_id)
            if input_path.stat().st_size > MAX_INPUT_BYTES:
                raise EncodingError("Input exceeds the 2000 MiB Local Bot API limit.")
            ACTIVE_PATHS.add(input_path)
            if cache_hit and status_message:
                try:
                    await status_message.edit_text(
                        "📦 Using cached original video...",
                        reply_markup=_cancel_keyboard(job_token) if job_token else None)
                except TelegramError:
                    logger.warning("Could not update cached-video status.")
            with tempfile.TemporaryDirectory(prefix="anyvid_") as temporary_dir:
                work_dir = Path(temporary_dir)
                output_path = work_dir / f"anyvid_profile{profile.profile_id}.mp4"
                stage = "encode"
                multiple = len(USER_STORE.list_video_jobs(("queued", "waiting_selection", "processing"))) > 1
                level_label = display_name or f"Compression Level: {6 - profile.profile_id}"
                media_kind = pending[8] if len(pending) > 8 else "video"
                if media_kind != "audio":
                    await probe_video(str(input_path), ffprobe_path=FFPROBE_PATH)
                status_text = "🗜 Encoding... " + level_label + _status_suffix(multiple=multiple)
                if status_message:
                    try:
                        await status_message.edit_text(
                        status_text, parse_mode=ParseMode.HTML,
                        reply_markup=_cancel_keyboard(job_token) if job_token else None)
                    except TelegramError:
                        logger.warning("Could not update encoding status.")
                progress_start = time.monotonic()
                progress_pass = 0
                progress_bucket = -1
                last_progress_update = 0.0
                async def report_progress(fraction, pass_number, passes):
                    nonlocal progress_start, progress_pass, progress_bucket, last_progress_update
                    now = time.monotonic()
                    if progress_pass != pass_number:
                        progress_pass, progress_start, progress_bucket = pass_number, now, -1
                    bucket = int(fraction * 20)
                    if bucket < 1 or bucket <= progress_bucket or not status_message:
                        return
                    if last_progress_update and now - last_progress_update < 10:
                        return
                    progress_bucket, last_progress_update = bucket, now
                    elapsed = now - progress_start
                    remaining = elapsed * max(0, 1 - fraction) / max(fraction, 0.05)
                    if passes == 2 and pass_number == 1:
                        remaining += elapsed / max(fraction, 0.05)
                    try:
                        zone = ZoneInfo(os.getenv("ANYMEDIA_TIMEZONE", "Asia/Tehran"))
                    except Exception:
                        zone = ZoneInfo("UTC")
                    finish = datetime.fromtimestamp(time.time() + remaining, zone).strftime("%H:%M")
                    try:
                        await status_message.edit_text(
                            f"🗜 Encoding... {level_label}\n⏰ Finishing: Around {finish}",
                            reply_markup=_cancel_keyboard(job_token) if job_token else None)
                    except TelegramError:
                        pass
                automatic_passthrough_reason = None
                if profile.profile_id > 0 or profile.profile_id == 0:
                    probe = await probe_video(str(input_path), ffprobe_path=FFPROBE_PATH)
                    threshold_kbps = (profile.video_bitrate_kbps
                                       if profile.video_bitrate_kbps is not None
                                       else _approx_video_bitrate_kbps(profile))
                    source_rate = probe.video_bitrate_bps
                    source_kbps = round(source_rate / 1000) if source_rate else None
                    if profile.cut_start is None and source_rate is not None and source_rate < threshold_kbps * 1000:
                        selected_level = (6 - profile.profile_id
                                          if profile.profile_id in PROFILES else 0)
                        automatic_passthrough_reason = (
                            f"Passthrough ({source_kbps} kbps  > level {selected_level})")
                        profile = _resolve_profile(context.bot_data["store"], pending[0], -1)
                        include_audio = True
                resource_monitor = ProcessTreeResourceMonitor()
                await resource_monitor.start()
                try:
                    if profile.profile_id == -6:
                        metadata = await media_information(str(input_path), FFPROBE_PATH)
                        try:
                            sizes = await media_stream_sizes(str(input_path), FFPROBE_PATH)
                            for stream in metadata.get("streams", []):
                                index = stream.get("index")
                                if index in sizes:
                                    stream.setdefault("tags", {})["NUMBER_OF_BYTES"] = str(sizes[index])
                        except (EncodingError, asyncio.TimeoutError):
                            logger.warning("Stream packet sizes unavailable.")
                        report = _media_info_text(metadata, input_path)
                        for offset in range(0, len(report), 3500):
                            await original_message.reply_text(report[offset:offset+3500],
                                reply_parameters=ReplyParameters(message_id=original_message.message_id))
                        stage = "upload"
                        mark_completed(input_path)
                        if status_message:
                            try:
                                await status_message.delete()
                            except TelegramError:
                                pass
                        return
                    if profile.profile_id in {-4, -5}:
                        codec = "opus" if profile.profile_id == -4 else "aac"
                        output_path = work_dir / f"audio.{codec}"
                        await extract_audio(str(input_path), str(output_path), codec,
                            profile.audio_bitrate_kbps, FFMPEG_PATH, FFPROBE_PATH,
                            cut_start=profile.cut_start, cut_end=profile.cut_end)
                        source_info = output_info = bitrate_plan = None
                    elif profile.profile_id == -1:
                        source_info, output_info, bitrate_plan = await passthrough_video(
                            str(input_path), str(output_path),
                            ffmpeg_path=FFMPEG_PATH, ffprobe_path=FFPROBE_PATH,
                            audio_bitrate_kbps=profile.audio_bitrate_kbps,
                            audio_codec=profile.audio_codec, cut_start=profile.cut_start, cut_end=profile.cut_end)
                    else:
                        source_info, output_info, bitrate_plan = await encode_profile(
                            str(input_path), str(output_path),
                            ffmpeg_path=FFMPEG_PATH, ffprobe_path=FFPROBE_PATH,
                            target_kib_per_30_seconds=profile.target_kib_per_30_seconds,
                            use_two_pass=profile.use_two_pass,
                            max_dimension=profile.max_dimension,
                            audio_bitrate_kbps=profile.audio_bitrate_kbps,
                            include_audio=include_audio,
                            video_codec=profile.video_codec,
                            video_bitrate_kbps=profile.video_bitrate_kbps,
                            preset=profile.preset, progress_callback=report_progress,
                            audio_codec=profile.audio_codec, auto_video_factor=profile.auto_video_factor,
                            cut_start=profile.cut_start, cut_end=profile.cut_end)
                finally:
                    resource_usage = await resource_monitor.stop()
                stage = "upload"
                if status_message:
                    try:
                        await status_message.edit_text(
                            _status_text("uploading", file_size, len(USER_STORE.list_video_jobs(("queued", "waiting_selection", "processing"))) > 1),
                            parse_mode=ParseMode.HTML,
                            reply_markup=_cancel_keyboard(job_token) if job_token else None)
                    except TelegramError:
                        logger.warning("Could not update upload status.")
                caption_type = context.bot_data["store"].get_caption_type(pending[0])
                caption_kwargs = {}
                if profile.profile_id in {-4, -5}:
                    caption_kwargs = {"caption": f"{profile.name} · {profile.audio_bitrate_kbps} kbps"}
                elif caption_type == "specs":
                    caption_kwargs = {
                        "caption": _caption(
                            profile, source_info, output_info, display_name,
                            used_two_pass=bitrate_plan.used_two_pass,
                            passthrough_reason=automatic_passthrough_reason,
                            resource_usage=resource_usage),
                        "parse_mode": ParseMode.HTML,
                    }
                elif caption_type == "original":
                    original_caption = getattr(original_message, "caption", None)
                    if original_caption:
                        caption_kwargs = {"caption": original_caption}
                        original_entities = getattr(original_message, "caption_entities", None)
                        if original_entities:
                            caption_kwargs["caption_entities"] = original_entities
                if profile.cut_start is not None:
                    caption_kwargs["caption"] = ("Cutted\n" + caption_kwargs.get("caption", "")).strip()
                    caption_kwargs.pop("caption_entities", None)
                source_message_id = pending[7] if len(pending) > 7 and pending[7] else original_message.message_id
                action_commands = f"/again_{source_message_id} · /delete_{source_message_id}"
                if caption_type == "specs":
                    action_commands = f"/again_{source_message_id} · /recaption_{source_message_id} · /delete_{source_message_id}"
                caption_kwargs["caption"] = (caption_kwargs.get("caption", "") + "\n" + action_commands).strip()
                filename = _output_filename(file_name)
                if profile.profile_id in {-4, -5}:
                    filename = Path(filename).stem + (".opus" if profile.profile_id == -4 else ".aac")
                    if profile.profile_id == -4:
                        with output_path.open("rb") as output_file:
                            sent = await original_message.reply_document(
                                document=_document_file(output_file, filename), disable_content_type_detection=True, **caption_kwargs,
                                reply_parameters=ReplyParameters(message_id=original_message.message_id),
                                read_timeout=300, write_timeout=300, connect_timeout=60)
                    else:
                        with output_path.open("rb") as output_file:
                            sent = await original_message.reply_audio(
                                audio=InputFile(output_file, filename=filename), **caption_kwargs,
                                reply_parameters=ReplyParameters(message_id=original_message.message_id),
                                read_timeout=300, write_timeout=300, connect_timeout=60)
                elif filename.lower().endswith(".opus"):
                    with output_path.open("rb") as output_file:
                        sent = await original_message.reply_document(
                            document=_document_file(output_file, filename),
                            disable_content_type_detection=True, **caption_kwargs,
                            reply_parameters=ReplyParameters(message_id=original_message.message_id),
                            read_timeout=300, write_timeout=300, connect_timeout=60)
                else:
                    try:
                        with output_path.open("rb") as output_file:
                                sent = await original_message.reply_video(
                                video=InputFile(output_file, filename=filename),
                                **caption_kwargs,
                                reply_parameters=ReplyParameters(message_id=original_message.message_id),
                                supports_streaming=True, read_timeout=300,
                                write_timeout=300, connect_timeout=60)
                    except (BadRequest, TelegramError) as send_error:
                        logger.warning("sendVideo failed; retrying as document (%s)",
                                       type(send_error).__name__)
                        with output_path.open("rb") as output_file:
                            sent = await original_message.reply_document(
                                document=InputFile(output_file, filename=filename),
                                **caption_kwargs,
                                reply_parameters=ReplyParameters(message_id=original_message.message_id),
                                read_timeout=300, write_timeout=300, connect_timeout=60)
                bind_output(context.bot_data["store"], original_message.chat_id, sent.message_id,
                            pending[7] if len(pending) > 7 and pending[7] else original_message.message_id,
                            pending[1], context.bot.id)
                if caption_type == "specs":
                    remember_output(context.bot_data["store"], sent, pending[1],
                                    original_message.caption, original_message.caption_entities)
            mark_completed(input_path)
            key = _encode_key(file_id, file_unique_id, original_profile, original_include_audio)
            context.bot_data["store"].mark_encode_completed(*key)
            if status_message:
                try:
                    await status_message.delete()
                except TelegramError:
                    logger.warning("Could not remove the completed status message.")
        except Exception as exc:
            code = _classify_processing_error(exc, stage)
            logger.error("Video processing failed [%s]: %s", code, _safe_error_text(exc))
            if status_message:
                try:
                    await status_message.edit_text(
                        f"❌ Processing failed [{code}]:\n{DIAGNOSTICS.get(code, DIAGNOSTICS['INTERNAL'])}")
                except TelegramError:
                    pass
        except asyncio.CancelledError:
            if status_message:
                try:
                    await status_message.edit_text("❌ Cancelled\n" + _cancel_actions(job.source_message_id or job.original_message.message_id), reply_markup=None)
                except TelegramError:
                    pass
            raise
        finally:
            if input_path is not None:
                ACTIVE_PATHS.discard(input_path)
                if stage != "upload":
                    try:
                        input_path.unlink(missing_ok=True)
                    except OSError:
                        pass

async def post_init(application: Application):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Railway configuration takes precedence; use the parent bot's administrator
    # ID as a safe default when BOT_ADMIN_IDS is absent or empty.
    global USER_STORE, ADMIN_USER_IDS
    configured_admins = _parse_allowed_user_ids(os.getenv("BOT_ADMIN_IDS", ""))
    admin_ids = configured_admins or frozenset({1159022476})
    ADMIN_USER_IDS = admin_ids
    USER_STORE = SettingsStore(
        str(DATABASE_PATH), initial_user_ids=ALLOWED_USER_IDS,
        admin_user_ids=admin_ids)
    application.bot_data["store"] = USER_STORE
    init_deletions(USER_STORE)
    application.bot_data["video_queue"] = asyncio.Queue()
    application.bot_data["active_job"] = None
    application.bot_data["active_task"] = None
    application.bot_data["video_intake"] = []
    application.bot_data["video_intake_lock"] = asyncio.Lock()
    application.bot_data["video_intake_task"] = None
    application.bot_data["video_intake_generation"] = 0

    # Recover all unfinished jobs after a process restart. A job interrupted
    # during encoding is restarted from the original Telegram file.
    for row in USER_STORE.list_video_jobs(("intake", "queued", "waiting_selection", "processing")):
        token = row["token"]
        awaiting_selection = (
            row["state"] == "waiting_selection"
            and row["selected_profile_id"] is None
        )
        if row["selected_profile_id"] is None:
            profile_id, include_audio, display_name = _default_profile_choice(
                USER_STORE, row["chat_id"])
            if row.get("media_kind") == "audio":
                profile_id, include_audio, display_name = -4, True, "Opus"
        else:
            profile_id = row["selected_profile_id"]
            include_audio = bool(row["include_audio"])
            display_name = row["display_name"] or _profile_display_name(profile_id)
        if _resolve_profile(USER_STORE, row["chat_id"], profile_id) is None:
            profile_id = DEFAULT_PROFILE_ID
            include_audio = True
            display_name = _profile_display_name(profile_id)
        if row["selected_profile_id"] is None:
            awaiting_selection = True
        if not awaiting_selection and row["state"] in {"intake", "processing", "waiting_selection"}:
            USER_STORE.update_video_job(
                token, state="queued", selected_profile_id=profile_id,
                include_audio=include_audio, display_name=display_name)
        selection = asyncio.get_running_loop().create_future()
        if not awaiting_selection:
            selection.set_result((profile_id, include_audio, display_name))
        try:
            stored_entities = json.loads(row.get("caption_entities") or "[]")
        except (TypeError, json.JSONDecodeError):
            stored_entities = []
        original_entities = [
            MessageEntity.de_json(entity, application.bot)
            for entity in stored_entities if isinstance(entity, dict)
        ]
        original = StoredTelegramMessage(
            application.bot, row["chat_id"], row["original_message_id"],
            caption=row.get("caption"), caption_entities=original_entities)
        status = (StoredStatusMessage(application.bot, row["chat_id"], row["status_message_id"])
                  if row["status_message_id"] else None)
        if status:
            try:
                same_owner_pending = [
                    item for item in USER_STORE.list_video_jobs(("queued", "waiting_selection", "processing"))
                    if item["chat_id"] == row["chat_id"] and item["user_id"] == row["user_id"]
                ]
                if awaiting_selection:
                    name_text = Path(row.get("file_name") or "Received video").name
                    size_text = _mb(row["file_size"]) if row.get("file_size") else "Unknown"
                    await status.edit_text(
                        f"{name_text}\nSize: {size_text}\nChoose the compression level:",
                        reply_markup=(audio_keyboard if row.get("media_kind") == "audio" else video_keyboard)(token))
                else:
                    await status.edit_text(
                        _status_text("waiting", row["file_size"], len(same_owner_pending) > 1),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_cancel_keyboard(token))
            except TelegramError:
                logger.warning("Could not refresh a recovered queue status message.")
        job = VideoJob(
            token=token, media_kind=row.get("media_kind", "video"), chat_id=row["chat_id"], user_id=row["user_id"],
            file_id=row["file_id"], original_message=original,
            status_message=status, selection=selection,
            default_profile_id=profile_id, file_size=row["file_size"],
            file_name=row.get("file_name"), file_unique_id=row.get("file_unique_id"),
            default_include_audio=include_audio, default_display_name=display_name,
            source_message_id=(USER_STORE.retry_source(
                row["chat_id"], row["original_message_id"], row["user_id"])
                or row["original_message_id"]))
        if awaiting_selection:
            pending_videos[token] = job
        application.bot_data["video_queue"].put_nowait(job)

    application.create_task(video_queue_worker(application))
    application.create_task(_cache_cleanup_worker())
    if not admin_ids:
        logger.error("No administrator ID configured; user management is disabled.")
    if not ALLOWED_USER_IDS:
        logger.warning("ALLOWED_USER_IDS is empty; existing database users remain available.")
    public_commands = [
        BotCommand("start", "Start AnyMedia"),
        BotCommand("options", "AnyMedia options"),
        BotCommand("monthly", "Monthly Usage"),
    ]
    await application.bot.set_my_commands(public_commands)
    admin_commands = public_commands
    for admin_id in ADMIN_USER_IDS:
        await application.bot.set_my_commands(
            admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())

async def _cache_cleanup_worker():
    """Remove expired cached originals without relying on another upload."""
    while True:
        try:
            removed = cleanup_expired_cache(CACHE_DIR, CACHE_TTL_SECONDS)
            if removed:
                logger.info("Removed %s expired cached source file(s).", removed)
        except Exception:
            logger.exception("Cache cleanup failed.")
        await asyncio.sleep(10)


def main():
    if not BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is missing. Set it in your environment variables.")
    application = (
        Application.builder()
        .bot(TrackingBot(token=BOT_TOKEN, base_url="http://127.0.0.1:8081/bot", base_file_url="http://127.0.0.1:8081/file/bot", local_mode=True,
                         get_updates_request=HTTPXRequest(read_timeout=40, write_timeout=30,
                                                          connect_timeout=15, pool_timeout=15)))
        .post_init(post_init)
        .build()
    )
    async def indexed_actions(update, context):
        from delete_files import indexed_command
        await indexed_command(update, context, again_command)
    application.add_handler(MessageHandler(filters.Regex(r"^/(again|recaption|delete)_[0-9]+(?:@\w+)?(?:\s|$)"), indexed_actions))
    application.add_handler(CommandHandler("again", again_command))
    application.add_handler(CommandHandler("recaption", recaption_command))
    application.add_handler(CommandHandler("delete", delete_command))
    application.add_handler(TypeHandler(Update, observe), group=-1)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("options", options_menu))
    application.add_handler(CommandHandler("help", help_menu))
    application.add_handler(CommandHandler("custum_level", custom_level_placeholder))
    application.add_handler(CommandHandler("monthly", monthly_usage))
    application.add_handler(CommandHandler("manage_users", manage_users))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("cancel_remainings", cancel_remainings))
    application.add_handler(CommandHandler("cancel_all", cancel_all))
    async def dispatch_callback(update, context):
        if (update.callback_query.data or "").startswith("fileaction:"):
            from delete_files import file_action_callback
            await file_action_callback(update, context, again_command)
        else:
            await handle_callback(update, context)
    application.add_handler(CallbackQueryHandler(dispatch_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_text))
    application.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO | filters.AUDIO | filters.VOICE | filters.Document.ALL, receive_video))
    logger.info("AnyMedia bot is starting.")
    # Telegram long polling makes outbound requests continuously. A 30-second
    # getUpdates wait remains comfortably below Railway's idle-sleep threshold.
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        timeout=30,
        bootstrap_retries=-1,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()

