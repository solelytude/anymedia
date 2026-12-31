"""FFmpeg-based encoding engine shared by AnyVid profiles."""
import asyncio
import json
import logging
import math
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

DEFAULT_AUDIO_BITRATE_KBPS = 25
DEFAULT_TARGET_KIB_PER_30_SECONDS = 800
MAX_OUTPUT_BYTES = 2000 * 1024 * 1024  # Local Bot API upload limit (2000 MiB).
MIN_VIDEO_BITRATE_BPS = 45_000
MAX_VIDEO_BITRATE_BPS = 2_500_000
MAX_MOTION_ANALYSIS_SECONDS = 120
MOTION_FRAME_SIZE = 96
logger = logging.getLogger(__name__)

class EncodingError(RuntimeError):
    """Raised when probing or encoding a video fails."""

@dataclass(frozen=True)
class VideoInfo:
    duration_seconds: float
    width: int
    height: int
    has_audio: bool
    size_bytes: int
    video_codec: str = "unknown"
    video_bitrate_bps: Optional[int] = None
    audio_codec: Optional[str] = None
    audio_bitrate_bps: Optional[int] = None
    pixel_format: str = "unknown"

@dataclass(frozen=True)
class BitratePlan:
    target_bytes: int
    video_bitrate_bps: int
    motion_score: Optional[float]
    motion_multiplier: float
    used_two_pass: Optional[bool] = None

def motion_multiplier(score: Optional[float]) -> float:
    if score is None: return 1.0
    if score < 0.015: return 0.90
    if score < 0.04: return 0.98
    if score < 0.08: return 1.05
    if score < 0.14: return 1.12
    return 1.20

def calculate_bitrate_plan(duration_seconds, has_audio, motion_score=None,
                           target_kib_per_30_seconds=DEFAULT_TARGET_KIB_PER_30_SECONDS,
                           audio_bitrate_kbps=DEFAULT_AUDIO_BITRATE_KBPS):
    duration = max(float(duration_seconds), 0.25)
    multiplier = motion_multiplier(motion_score)
    target_bytes = int(target_kib_per_30_seconds * 1024 * (duration / 30.0) * multiplier)
    target_bytes = min(max(target_bytes, 8 * 1024), MAX_OUTPUT_BYTES)
    total_bitrate_bps = (target_bytes * 8.0) / duration
    audio_bitrate_bps = audio_bitrate_kbps * 1000 if has_audio else 0
    video_bitrate_bps = int(total_bitrate_bps * 0.97 - audio_bitrate_bps)
    video_bitrate_bps = min(MAX_VIDEO_BITRATE_BPS, max(MIN_VIDEO_BITRATE_BPS, video_bitrate_bps))
    return BitratePlan(target_bytes, video_bitrate_bps, motion_score, multiplier)

async def _run_process(*command: str, timeout_seconds=300, capture_stdout=True, progress=None):
    process = await asyncio.create_subprocess_exec(
        *[str(part) for part in command],
        stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE)
    try:
        if progress is None:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
        else:
            async def read_progress():
                while line := await process.stdout.readline():
                    key, _, value = line.decode("utf-8", errors="replace").strip().partition("=")
                    if key == "out_time_us":
                        try:
                            await progress(int(value) / 1_000_000)
                        except (ValueError, TypeError):
                            pass
                return b""
            async def collect():
                stdout, stderr, _ = await asyncio.gather(read_progress(), process.stderr.read(), process.wait())
                return stdout, stderr
            stdout, stderr = await asyncio.wait_for(collect(), timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise EncodingError(f"FFmpeg process timed out after {timeout_seconds} seconds.") from exc
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    if process.returncode != 0:
        details = stderr.decode("utf-8", errors="replace").strip()
        if process.returncode == -9:
            raise EncodingError("Process killed by host (possible memory or resource limit). " + details[-2000:])
        raise EncodingError(details[-2500:] or f"FFmpeg process failed (exit {process.returncode}).")
    return stdout or b"", stderr or b""

def _optional_int(value):
    try:
        number = int(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None

async def probe_video(input_path, ffprobe_path="ffprobe"):
    stdout, _ = await _run_process(
        ffprobe_path, "-v", "error", "-show_entries",
        "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,bit_rate,pix_fmt",
        "-of", "json", input_path, timeout_seconds=60)
    try:
        data = json.loads(stdout.decode("utf-8"))
        streams = data.get("streams", [])
        video = next(s for s in streams if s.get("codec_type") == "video")
        audios = [s for s in streams if s.get("codec_type") == "audio"]
        audio = audios[0] if audios else {}
        fmt = data.get("format", {})
        duration = float(fmt.get("duration") or 0)
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        size = int(fmt.get("size") or Path(input_path).stat().st_size)
        video_rate = _optional_int(video.get("bit_rate"))
        audio_rate = _optional_int(audio.get("bit_rate"))
        total = _optional_int(fmt.get("bit_rate"))
        if video_rate is None and total:
            video_rate = max(1, total - (audio_rate or 0))
        if audio_rate is None and total and video_rate:
            audio_rate = max(1, total - video_rate)
        video_codec = video.get("codec_name") or "unknown"
        audio_codec = audio.get("codec_name") if audios else None
    except (ValueError, TypeError, KeyError, StopIteration, json.JSONDecodeError) as exc:
        raise EncodingError("Could not read valid video metadata.") from exc
    if duration <= 0 or width <= 0 or height <= 0:
        raise EncodingError("The video duration or dimensions are invalid.")
    return VideoInfo(duration, width, height, bool(audios), size, video_codec, video_rate, audio_codec, audio_rate, video.get("pix_fmt") or "unknown")

async def analyze_motion(input_path, ffmpeg_path="ffmpeg",
                         duration_seconds=MAX_MOTION_ANALYSIS_SECONDS):
    sample_duration = max(1, min(int(duration_seconds), MAX_MOTION_ANALYSIS_SECONDS))
    frame_size = MOTION_FRAME_SIZE * MOTION_FRAME_SIZE
    vf = ("fps=1," f"scale={MOTION_FRAME_SIZE}:{MOTION_FRAME_SIZE}:"
          "force_original_aspect_ratio=decrease:force_divisible_by=2,"
          f"pad={MOTION_FRAME_SIZE}:{MOTION_FRAME_SIZE}:(ow-iw)/2:(oh-ih)/2,"
          "setsar=1,format=gray")
    try:
        stdout, _ = await _run_process(
            ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", input_path, "-t", str(sample_duration), "-an", "-sn", "-dn",
            "-vf", vf, "-frames:v", str(sample_duration), "-f", "rawvideo",
            "-pix_fmt", "gray", "pipe:1", timeout_seconds=120)
    except EncodingError:
        return None
    usable = (len(stdout) // frame_size) * frame_size
    count = usable // frame_size
    if count < 2: return None
    frames = [memoryview(stdout)[i*frame_size:(i+1)*frame_size] for i in range(count)]
    difference = pixels = 0
    for previous, current in zip(frames, frames[1:]):
        difference += sum(abs(a-b) for a, b in zip(previous, current))
        pixels += frame_size
    return difference / (pixels * 255.0) if pixels else None

async def encode_profile(input_path, output_path, ffmpeg_path="ffmpeg",
                         ffprobe_path="ffprobe",
                         target_kib_per_30_seconds=DEFAULT_TARGET_KIB_PER_30_SECONDS,
                         use_two_pass=False, max_dimension=640,
                         audio_bitrate_kbps=DEFAULT_AUDIO_BITRATE_KBPS,
                         include_audio=True, video_codec="x264",
                         video_bitrate_kbps=None, preset="medium", progress_callback=None,
                         audio_codec="opus", auto_video_factor=1.0, cut_start=None, cut_end=None):
    info = await probe_video(input_path, ffprobe_path)
    if cut_start is not None and cut_end is not None:
        if not (0 <= cut_start < cut_end <= info.duration_seconds + 0.05):
            raise EncodingError("Selected time range is outside the source video duration.")
        info = replace(info, duration_seconds=cut_end - cut_start)
    score = await analyze_motion(input_path, ffmpeg_path, info.duration_seconds)
    encode_audio = bool(info.has_audio and include_audio)
    if video_bitrate_kbps is None:
        plan = calculate_bitrate_plan(info.duration_seconds, encode_audio, score,
                                      target_kib_per_30_seconds, audio_bitrate_kbps)
        plan = replace(plan, video_bitrate_bps=max(MIN_VIDEO_BITRATE_BPS, int(plan.video_bitrate_bps * auto_video_factor)))
    else:
        plan = BitratePlan(0, int(video_bitrate_kbps) * 1000, score, 1.0)

    codec_key = str(video_codec).lower()
    codec_name = {"x264": "libx264", "x265": "libx265"}.get(codec_key)
    if codec_name is None:
        raise EncodingError(f"Unsupported video encoder: {video_codec}")
    if preset not in {"fast", "medium", "slow", "slower", "placebo"}:
        raise EncodingError(f"Unsupported encoding preset: {preset}")

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    passlog = str(output.with_suffix(f".{codec_key}-pass"))
    video_kbps = max(45, int(math.ceil(plan.video_bitrate_bps / 1000)))
    scale = (f"scale=w='min({max_dimension},iw)':h='min({max_dimension},ih)':"
             "force_original_aspect_ratio=decrease:force_divisible_by=2")
    common = [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
              *(["-ss", str(cut_start)] if cut_start is not None else []),
              "-i", input_path, *(["-t", str(cut_end - cut_start)] if cut_start is not None and cut_end is not None else []),
              "-map", "0:v:0", "-vf", scale, "-c:v", codec_name,
              "-preset", preset, "-b:v", f"{video_kbps}k", "-pix_fmt", "yuv420p",
              "-fps_mode", "passthrough", "-threads", "0"]
    if audio_codec not in {"opus", "aac"}:
        raise EncodingError("Unsupported audio codec")
    audio = (["-map", "0:a:0?", "-c:a", "libopus" if audio_codec == "opus" else "aac",
              "-b:a", f"{audio_bitrate_kbps}k"] +
             (["-vbr", "off", "-application", "audio", "-tag:a", "Opus"] if audio_codec == "opus" else [])
             if encode_audio else ["-an"])
    output_options = ["-map_metadata", "0", "-sn", "-dn", "-movflags", "+faststart",
                      "-metadata", "encoding_tool=AnyVid", "-f", "mp4", output_path]

    def progress_for(pass_number, passes):
        if progress_callback is None:
            return [], None
        async def report(seconds):
            await progress_callback(min(1.0, max(0.0, seconds / info.duration_seconds)), pass_number, passes)
        return ["-progress", "pipe:1", "-nostats"], report

    async def run_single_pass():
        output.unlink(missing_ok=True)
        flags, report = progress_for(1, 1)
        await _run_process(*(common + audio + flags + output_options),
                           timeout_seconds=1800, capture_stdout=bool(report), progress=report)

    async def run_two_pass():
        flags, report = progress_for(1, 2)
        await _run_process(*(common + ["-an", "-pass", "1", "-passlogfile", passlog]
                             + flags + ["-f", "null", os.devnull]),
                           timeout_seconds=1800, capture_stdout=bool(report), progress=report)
        flags, report = progress_for(2, 2)
        await _run_process(*(common + audio + ["-pass", "2", "-passlogfile", passlog]
                             + flags + output_options),
                           timeout_seconds=1800, capture_stdout=bool(report), progress=report)

    actual_two_pass = False
    if use_two_pass:
        try:
            await run_two_pass()
            actual_two_pass = True
        except EncodingError as exc:
            output.unlink(missing_ok=True)
            passlog_path = Path(passlog)
            for artifact in passlog_path.parent.glob(passlog_path.name + "*"):
                try:
                    artifact.unlink()
                except OSError:
                    logger.warning("Could not remove temporary two-pass file: %s", artifact.name)
            logger.warning(
                "Two-pass %s encoding failed; retrying with single-pass using the same "
                "codec, bitrate, resolution, audio and preset. FFmpeg error: %s",
                codec_key, str(exc)[-2500:])
            await run_single_pass()
    else:
        await run_single_pass()

    plan = BitratePlan(plan.target_bytes, plan.video_bitrate_bps,
                       plan.motion_score, plan.motion_multiplier, actual_two_pass)
    if not output.exists() or output.stat().st_size == 0:
        raise EncodingError("FFmpeg finished but no output file was created.")
    if output.stat().st_size > MAX_OUTPUT_BYTES:
        raise EncodingError("The output exceeds the 2000 MiB limit for the Local Bot API.")
    result = await probe_video(output_path, ffprobe_path)
    if result.has_audio != encode_audio:
        raise EncodingError("Output validation failed: audio stream does not match the selected mode.")
    return info, result, plan


async def passthrough_video(input_path, output_path, ffmpeg_path="ffmpeg",
                            ffprobe_path="ffprobe", audio_bitrate_kbps=15,
                            audio_codec="opus", cut_start=None, cut_end=None):
    """Copy the original video stream unchanged and transcode audio to the selected codec."""
    if audio_codec not in {"opus", "aac"}:
        raise EncodingError(f"Unsupported passthrough audio codec: {audio_codec}")
    source = await probe_video(input_path, ffprobe_path)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    audio_options = (["-c:a", "libopus", "-vbr", "off", "-application", "audio", "-tag:a", "Opus"]
                     if audio_codec == "opus" else ["-c:a", "aac"])
    video_options = (["-c:v", "copy"] if source.pixel_format in {"yuv420p", "yuvj420p", "nv12"} else
                     ["-c:v", "libx265", "-preset", "medium", "-pix_fmt", "yuv420p"])
    command = [
        ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        *(["-ss", str(cut_start)] if cut_start is not None else []),
        "-i", input_path, *(["-t", str(cut_end - cut_start)] if cut_start is not None and cut_end is not None else []),
        "-map", "0:v:0", *video_options,
        "-map", "0:a:0?", *audio_options, "-b:a", f"{int(audio_bitrate_kbps)}k",
        "-map_metadata", "0", "-sn", "-dn", "-movflags", "+faststart",
        "-metadata", "encoding_tool=AnyMedia", "-f", "mp4", output_path,
    ]
    await _run_process(*command, timeout_seconds=1800, capture_stdout=False)
    if not output.exists() or output.stat().st_size == 0:
        raise EncodingError("FFmpeg finished but no passthrough output file was created.")
    if output.stat().st_size > MAX_OUTPUT_BYTES:
        raise EncodingError("The passthrough output exceeds the 2000 MiB limit for the Local Bot API.")
    result = await probe_video(output_path, ffprobe_path)
    if (result.width, result.height) != (source.width, source.height) or (video_options[1] == "copy" and result.video_codec != source.video_codec):
        raise EncodingError("Passthrough validation failed: the video stream was changed.")
    if source.has_audio and (not result.has_audio or result.audio_codec != audio_codec):
        raise EncodingError(f"Passthrough validation failed: audio was not converted to {audio_codec}.")
    if not source.has_audio and result.has_audio:
        raise EncodingError("Passthrough validation failed: an unexpected audio stream was added.")
    plan = BitratePlan(0, source.video_bitrate_bps or 0, None, 1.0, False)
    return source, result, plan

async def media_information(input_path, ffprobe_path="ffprobe"):
    """Return full ffprobe metadata, including all streams and container fields."""
    stdout, _ = await _run_process(ffprobe_path, "-v", "error", "-show_format",
                                   "-show_streams", "-show_chapters", "-of", "json",
                                   str(input_path), timeout_seconds=60)
    try:
        data = json.loads(stdout)
        if not isinstance(data, dict) or not data.get("streams"):
            raise ValueError("No streams")
        return data
    except (ValueError, TypeError) as exc:
        raise EncodingError("Could not read media metadata.") from exc


async def media_stream_sizes(input_path, ffprobe_path="ffprobe"):
    """Sum encoded packet payload sizes per stream; container overhead is excluded."""
    process = await asyncio.create_subprocess_exec(
        ffprobe_path, "-v", "error", "-show_entries", "packet=stream_index,size",
        "-of", "csv=p=0", str(input_path), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    sizes = {}
    async def consume():
        while line := await process.stdout.readline():
            fields = line.decode("ascii", errors="ignore").strip().split(",")
            if len(fields) >= 2:
                try:
                    index, size = int(fields[0]), int(fields[1])
                    sizes[index] = sizes.get(index, 0) + size
                except ValueError:
                    pass
        await process.wait()
    try:
        await asyncio.wait_for(consume(), timeout=120)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise EncodingError("Could not inspect media packet sizes.")
    return sizes


async def extract_audio(input_path, output_path, codec, bitrate, ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", cut_start=None, cut_end=None):
    if codec not in {"opus", "aac"}:
        raise EncodingError("Unsupported audio codec.")
    metadata = await media_information(input_path, ffprobe_path)
    if not any(stream.get("codec_type") == "audio" for stream in metadata["streams"]):
        raise EncodingError("The source has no audio stream.")
    if cut_start is not None or cut_end is not None:
        try:
            duration = float(metadata["format"]["duration"])
            if cut_start is None or cut_end is None or not 0 <= cut_start < cut_end <= duration + 0.05:
                raise ValueError("Invalid range")
        except (KeyError, TypeError, ValueError) as exc:
            raise EncodingError("Selected time range is outside the source audio duration.") from exc
    encoder = "libopus" if codec == "opus" else "aac"
    options = ["-vbr", "off", "-application", "audio"] if codec == "opus" else []
    cut = (["-ss", str(cut_start), "-t", str(cut_end - cut_start)]
           if cut_start is not None and cut_end is not None else [])
    await _run_process(ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                       "-i", str(input_path), *cut, "-map", "0:a:0", "-vn", "-sn", "-dn",
                       "-c:a", encoder, "-b:a", f"{int(bitrate)}k", *options,
                       "-f", "opus" if codec == "opus" else "adts", str(output_path),
                       timeout_seconds=1800, capture_stdout=False)
    output = Path(output_path)
    if not output.exists() or not output.stat().st_size:
        raise EncodingError("No audio output was created.")
    if output.stat().st_size > MAX_OUTPUT_BYTES:
        raise EncodingError("The audio output exceeds the 2000 MiB Local Bot API delivery limit.")
