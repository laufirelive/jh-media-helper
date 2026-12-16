import json
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass

from src.core.config import CombatAudioConfig

PURE_AUDIO_EXTENSIONS = {".aac", ".m4a", ".mp3", ".wav", ".flac"}
SUBTITLE_EXTENSIONS = {".srt", ".ass"}
PREVIEW_DURATION_SECONDS = 10.0

# 静态响度归一目标（与原 loudnorm=I=-14:TP=-1.0:LRA=15 的目标一致）
LOUDNESS_TARGET_LUFS = -14.0
# 单路静态增益上限，避免极安静/静音素材被放大到失真
MAX_STATIC_GAIN_DB = 30.0
# 无法测得响度（静音/探测失败）时按此视为静音
SILENCE_LUFS = -70.0
LIMITER_FILTER = "alimiter=limit=-1dB:level=disabled"


# 三轨混音（原音 + 背景音乐 + 语音）的响度目标（混音前静态归一，最终整体拉回 LOUDNESS_TARGET_LUFS）
VOICE_LEVEL_LUFS = -15.0          # 语音：最响的一路，保证能听清
VOICE_BGM_LEVEL_LUFS = -25.0      # 语音存在时背景音乐压到语音下 10 dB
VOICE_MIN_REMAINDER_RATIO = 0.6   # 语音剩余段 >= 目标时长 60% 才循环补齐，否则丢弃
# PyInstaller console=False 下避免每个子进程分配/闪烁控制台窗口
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_INTEGRATED_LUFS_RE = re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[\d.]+)\s*LUFS")


@dataclass
class AudioStreamInfo:
    index: int
    audio_position: int
    codec: str
    sample_rate: int
    channels: int
    channel_layout: str
    language: str | None = None


@dataclass
class AudioFileInfo:
    filename: str
    path: str
    duration: float


@dataclass
class MixTrack:
    """build_fused_multi_mix_command 的一路输入。"""
    path: str
    label: str
    target_lufs: float
    measured_lufs: float | None = None
    stream_loop: bool = False
    start_seconds: float = 0.0


@dataclass
class VoiceSegment:
    """语音音频切出的一段：loop=True 表示从该段起点循环铺满目标时长。"""
    start_seconds: float
    loop: bool
    duration: float


def is_pure_audio(file_path: str) -> bool:
    """Check if file is a pure audio file based on extension."""
    ext = os.path.splitext(file_path)[1].lower()
    return ext in PURE_AUDIO_EXTENSIONS


def scan_audio_dir(dir_path: str) -> list[AudioFileInfo]:
    """Scan directory for audio files, sorted by filename.
    Duration is set to 0.0 (caller should fill with probe_duration).
    """
    entries = os.listdir(dir_path)
    audio_files = []

    for name in sorted(entries):
        file_path = os.path.join(dir_path, name)
        if os.path.isfile(file_path) and is_pure_audio(file_path):
            audio_files.append(
                AudioFileInfo(
                    filename=name,
                    path=file_path,
                    duration=0.0,
                )
            )

    return audio_files


def probe_duration(file_path: str) -> float:
    """Probe file duration using ffprobe. Returns 0.0 on failure."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "quiet",
                "-print_format", "json",
                "-show_entries", "format=duration:stream=duration",
                file_path,
            ],
            capture_output=True,
            text=True,
            check=True,
            creationflags=CREATE_NO_WINDOW,
        )
        data = json.loads(result.stdout)

        durations: list[float] = []

        duration_str = data.get("format", {}).get("duration")
        if duration_str:
            try:
                value = float(duration_str)
                if value > 0:
                    durations.append(value)
            except (TypeError, ValueError):
                pass

        for stream in data.get("streams", []):
            stream_duration = stream.get("duration")
            if not stream_duration:
                continue
            try:
                value = float(stream_duration)
                if value > 0:
                    durations.append(value)
            except (TypeError, ValueError):
                continue

        return max(durations) if durations else 0.0
    except Exception:
        return 0.0


def probe_audio_streams(file_path: str) -> list[AudioStreamInfo]:
    """Probe audio streams using ffprobe. Returns [] on failure."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "quiet",
                "-print_format", "json",
                "-select_streams", "a",
                "-show_entries", "stream=index,codec_name,sample_rate,channels,channel_layout:stream_tags=language",
                file_path,
            ],
            capture_output=True,
            text=True,
            check=True,
            creationflags=CREATE_NO_WINDOW,
        )
        data = json.loads(result.stdout)
        streams = []
        for audio_position, stream in enumerate(data.get("streams", [])):
            streams.append(
                AudioStreamInfo(
                    index=stream["index"],
                    audio_position=audio_position,
                    codec=stream.get("codec_name", "unknown"),
                    sample_rate=int(stream.get("sample_rate", 0)),
                    channels=stream.get("channels", 0),
                    channel_layout=stream.get("channel_layout", ""),
                    language=(stream.get("tags") or {}).get("language"),
                )
            )
        return streams
    except Exception:
        return []


def probe_video_stream_count(file_path: str) -> int:
    """Probe video stream count using ffprobe. Returns 0 on failure."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "quiet",
                "-print_format", "json",
                "-select_streams", "v",
                "-show_entries", "stream=index",
                file_path,
            ],
            capture_output=True,
            text=True,
            check=True,
            creationflags=CREATE_NO_WINDOW,
        )
        data = json.loads(result.stdout)
        return len(data.get("streams", []))
    except Exception:
        return 0


def has_video_stream(file_path: str) -> bool:
    """Return whether the file contains at least one video stream."""
    return probe_video_stream_count(file_path) > 0


def run_ffmpeg_command(cmd: list[str], *, timeout: int, default_message: str) -> str | None:
    """Run ffmpeg command and return a user-facing error message on failure."""
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        return f"{default_message}\n\n{exc}"

    if result.returncode == 0:
        return None

    stderr = (result.stderr or "").strip()
    if not stderr:
        return default_message

    tail = "\n".join(stderr.splitlines()[-3:])
    return f"{default_message}\n\n{tail}"


_LOUDNORM = "loudnorm=I=-14:TP=-1.0:LRA=15"


def build_extract_command(
    input_path: str,
    stream_index: int,
    output_path: str,
    *,
    start_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> list[str]:
    """Build ffmpeg command to extract audio stream."""
    if start_seconds < 0:
        raise ValueError("start_seconds must be >= 0")
    if duration_seconds is not None and duration_seconds <= 0:
        raise ValueError("duration_seconds must be > 0")

    cmd = [
        "ffmpeg",
        "-y",
    ]

    if start_seconds > 0.0:
        cmd += ["-ss", f"{start_seconds}"]

    cmd += ["-i", input_path]

    if duration_seconds is not None:
        cmd += ["-t", f"{duration_seconds}"]

    cmd += [
        "-map", f"0:a:{stream_index}",
        "-c:a", "aac",
        "-b:a", "192k",
        output_path,
    ]

    return cmd


def build_duration_adjust_command(
    audio_path: str,
    target_duration: float,
    bg_duration: float,
    output_path: str,
    *,
    loop_short_audio: bool = True,
) -> list[str]:
    """构建时长调整命令：长于目标则裁切；短于目标时可循环铺满或仅保留原长（不循环）。"""
    output_duration = target_duration if (bg_duration >= target_duration or loop_short_audio) else bg_duration
    cmd = ["ffmpeg", "-y"]
    if bg_duration < target_duration and loop_short_audio:
        cmd += ["-stream_loop", "-1"]
    cmd += [
        "-i", audio_path,
        "-t", f"{output_duration}",
        "-vn",
        "-c:a", "aac",
        "-b:a", "192k",
        output_path,
    ]
    return cmd


def build_mix_command(
    base_audio: str, bg_audio: str, volume: float, output_path: str
) -> list[str]:
    """Build ffmpeg command to mix base and background audio with loudnorm."""
    filter_complex = (
        f"[0:a]asetpts=PTS-STARTPTS,{_LOUDNORM}[main];"
        f"[1:a]asetpts=PTS-STARTPTS,{_LOUDNORM}[bg];"
        f"[main][bg]amix=inputs=2:duration=first:dropout_transition=1:weights={volume} 1:normalize=0,volume=2,{_LOUDNORM}"
    )

    return [
        "ffmpeg",
        "-y",
        "-hwaccel", "auto",
        "-i", base_audio,
        "-i", bg_audio,
        "-filter_complex", filter_complex,
        "-c:a", "aac",
        "-b:a", "192k",
        output_path,
    ]


def build_mux_command(
    video_path: str, mixed_audios: list[str], output_path: str,
    keep_original_audio: bool = True,
    subtitle_path: str | None = None,
) -> list[str]:
    """Build ffmpeg command to mux video with multiple audio tracks."""
    cmd = ["ffmpeg", "-y", "-fflags", "+genpts", "-i", video_path]

    for audio in mixed_audios:
        cmd += ["-i", audio]

    if subtitle_path is not None:
        cmd += ["-i", subtitle_path]

    cmd += ["-map", "0:v", "-map", "0:s?"]

    for i in range(len(mixed_audios)):
        cmd += ["-map", f"{i+1}:a"]

    if keep_original_audio:
        cmd += ["-map", "0:a"]

    if subtitle_path is not None:
        subtitle_input_index = len(mixed_audios) + 1
        cmd += ["-map", f"{subtitle_input_index}:s:0"]

    cmd += [
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
    ]

    if mixed_audios:
        cmd += [
            "-disposition:a", "0",
            "-disposition:a:0", "default",
        ]

    cmd += [output_path]

    return cmd


def build_mkvmerge_mux_command(
    mkvmerge_path: str,
    video_path: str,
    final_audios: list[str],
    output_path: str,
    *,
    keep_original_audio: bool = True,
    subtitle_path: str | None = None,
) -> list[str]:
    """Build mkvmerge command to mux video with final audio tracks."""
    cmd = [
        mkvmerge_path,
        "--gui-mode",  # 输出稳定可解析的 `#GUI#progress NN%`（默认模式是本地化文本且只用 \r 刷新）
        "-o",
        output_path,
        "--disable-track-statistics-tags",
        "--no-audio",
        "--no-chapters",
        "--no-global-tags",
        "--no-track-tags",
        video_path,
    ]

    for index, audio_path in enumerate(final_audios):
        cmd += [
            "--no-video",
            "--no-subtitles",
            "--no-chapters",
            "--no-global-tags",
            "--no-track-tags",
            "--default-track-flag",
            "0:yes" if index == 0 else "0:no",
            audio_path,
        ]

    if keep_original_audio:
        cmd += [
            "--no-video",
            "--no-subtitles",
            "--no-chapters",
            "--no-global-tags",
            "--no-track-tags",
            "--default-track-flag",
            "-1:no",
            video_path,
        ]

    if subtitle_path is not None:
        cmd += [
            "--no-video",
            "--no-audio",
            "--no-chapters",
            "--no-global-tags",
            "--no-track-tags",
            "--default-track-flag",
            "0:no",
            subtitle_path,
        ]

    return cmd


def build_preview_command(
    base_audio: str,
    bg_audio: str,
    volume: float,
    output_path: str,
    *,
    start_seconds: float = 0.0,
    base_start_seconds: float | None = None,
    bg_start_seconds: float | None = None,
    duration_seconds: float = PREVIEW_DURATION_SECONDS,
) -> list[str]:
    """Build ffmpeg command to create a preview mix."""
    if start_seconds < 0:
        raise ValueError("start_seconds must be >= 0")
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be > 0")

    resolved_base_start = start_seconds if base_start_seconds is None else base_start_seconds
    resolved_bg_start = start_seconds if bg_start_seconds is None else bg_start_seconds
    if resolved_base_start < 0:
        raise ValueError("base_start_seconds must be >= 0")
    if resolved_bg_start < 0:
        raise ValueError("bg_start_seconds must be >= 0")

    filter_complex = (
        f"[0:a]asetpts=PTS-STARTPTS,{_LOUDNORM}[main];"
        f"[1:a]asetpts=PTS-STARTPTS,{_LOUDNORM}[bg];"
        f"[main][bg]amix=inputs=2:duration=first:dropout_transition=1:weights={volume} 1:normalize=0,volume=2,{_LOUDNORM}"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-hwaccel", "auto",
    ]
    if resolved_base_start > 0:
        cmd += ["-ss", f"{resolved_base_start}"]
    cmd += ["-i", base_audio, "-stream_loop", "-1"]
    if resolved_bg_start > 0:
        cmd += ["-ss", f"{resolved_bg_start}"]
    cmd += ["-i", bg_audio, "-t", f"{duration_seconds}"]
    cmd += [
        "-filter_complex", filter_complex,
        "-c:a", "aac",
        "-b:a", "192k",
        output_path,
    ]
    return cmd


def plan_voice_segments(
    voice_duration: float,
    target_duration: float,
    *,
    min_remainder_ratio: float = VOICE_MIN_REMAINDER_RATIO,
) -> list[VoiceSegment]:
    """按目标时长把语音切成若干段：

    - 语音 <= 目标：整段循环铺满 → 1 段（loop=True）
    - 语音 > 目标：每 target 秒一段完整段；剩余 rem < min_remainder_ratio*target 丢弃，
      rem >= 该阈值则把这段循环铺满作为最后一段
    """
    if voice_duration <= 0 or target_duration <= 0:
        return []
    if voice_duration <= target_duration:
        return [VoiceSegment(0.0, True, target_duration)]

    segments: list[VoiceSegment] = []
    full_chunks = int(voice_duration // target_duration)
    for index in range(full_chunks):
        segments.append(VoiceSegment(index * target_duration, False, target_duration))
    remainder = voice_duration - full_chunks * target_duration
    if remainder > 1e-3 and remainder >= min_remainder_ratio * target_duration - 1e-6:
        segments.append(VoiceSegment(full_chunks * target_duration, True, target_duration))
    return segments


def build_slice_command(input_path: str, start_seconds: float, output_path: str) -> list[str]:
    """从 start_seconds 起把音频截到文件尾（用于语音尾段循环前的实体切片）。"""
    return [
        "ffmpeg", "-y", "-hide_banner", "-nostats",
        "-ss", f"{start_seconds:.3f}",
        "-i", input_path,
        "-vn",
        "-c:a", "aac", "-b:a", "192k",
        "-f", "ipod", output_path,
    ]


def build_fused_multi_mix_command(
    tracks: list[MixTrack],
    output_path: str,
    *,
    duration: float,
    target_lufs: float = LOUDNESS_TARGET_LUFS,
) -> list[str]:
    """多轨（原音/背景音乐/语音）静态响度归一 + 混合 + 输出 m4a，单条 ffmpeg。

    约定：tracks[0] 作为 amix 的 duration=first 基准（需覆盖目标时长）；每条轨按
    measured_lufs → target_lufs 做静态增益，再按各路功率和一次性补增益到 target_lufs，
    最后 alimiter 限幅到 -1 dBTP。
    """
    if duration <= 0:
        raise ValueError("duration must be > 0")
    if not tracks:
        raise ValueError("tracks must not be empty")

    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats"]
    for track in tracks:
        if track.stream_loop:
            cmd += ["-stream_loop", "-1"]
        if track.start_seconds and track.start_seconds > 0:
            cmd += ["-ss", f"{track.start_seconds:.3f}"]
        cmd += ["-i", track.path]

    chains: list[str] = []
    labels: list[str] = []
    power = 0.0
    for index, track in enumerate(tracks):
        gain = static_gain_db(track.measured_lufs, track.target_lufs)
        level = (track.measured_lufs if track.measured_lufs is not None else SILENCE_LUFS) + gain
        power += 10 ** (level / 10.0)
        label = f"t{index}"
        labels.append(f"[{label}]")
        chains.append(f"[{index}:a]asetpts=PTS-STARTPTS,volume={gain:.2f}dB[{label}]")

    mixed_level = 10 * math.log10(max(power, 1e-12))
    final_gain = target_lufs - mixed_level
    graph = (
        ";".join(chains)
        + ";"
        + f"{''.join(labels)}amix=inputs={len(tracks)}:duration=first:dropout_transition=1:normalize=0"
        + f",volume={final_gain:.2f}dB,{LIMITER_FILTER}[a]"
    )
    cmd += [
        "-filter_complex", graph,
        "-map", "[a]",
        "-t", f"{duration}",
        "-c:a", "aac",
        "-b:a", "192k",
        "-f", "ipod",
        output_path,
    ]
    return cmd


def measure_integrated_loudness(file_path: str) -> float | None:
    """用 ebur128 测 EBU R128 集成响度（LUFS）。失败/静音返回 None。"""
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostats",
                "-i", file_path,
                "-vn",
                "-sn",
                "-dn",
                "-af", "ebur128=framelog=quiet",
                "-f", "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None

    matches = _INTEGRATED_LUFS_RE.findall(result.stderr or "")
    if not matches:
        return None
    try:
        value = float(matches[-1])
    except (TypeError, ValueError):
        return None
    return value if value > SILENCE_LUFS else None


def static_gain_db(lufs: float | None, target: float = LOUDNESS_TARGET_LUFS) -> float:
    """把测得响度拉到目标的静态增益（dB）；None 视为静音。"""
    source = SILENCE_LUFS if lufs is None else lufs
    return max(-MAX_STATIC_GAIN_DB, min(MAX_STATIC_GAIN_DB, target - source))


def _mix_final_gain_db(volume: float, main_level: float, bg_level: float) -> float:
    """两路各自拉到目标后按权重混合（normalize=0，再 volume=2）的响度近似与补增益。

    不相关信号近似：L = 10*log10(w1^2*P1 + w2^2*P2) + 20*log10(2)，再加补增益回目标。
    """
    main_weight = max(float(volume), 0.0)
    power = (main_weight ** 2) * (10 ** (main_level / 10.0)) + (10 ** (bg_level / 10.0))
    mixed_level = 10 * math.log10(max(power, 1e-12)) + 20 * math.log10(2.0)
    return LOUDNESS_TARGET_LUFS - mixed_level


def _should_loop(bg_duration: float | None, duration: float, loop_short_audio: bool) -> bool:
    return bg_duration is not None and bg_duration < duration and loop_short_audio


def build_fused_adjust_command(
    bg_audio: str,
    output_path: str,
    *,
    duration: float,
    bg_duration: float | None = None,
    loop_short_audio: bool = True,
) -> list[str]:
    """融合「调整时长 + 输出 m4a(AAC)」为单条 ffmpeg（不混原音）。"""
    if duration <= 0:
        raise ValueError("duration must be > 0")
    loop = _should_loop(bg_duration, duration, loop_short_audio)
    output_duration = duration if (bg_duration is None or bg_duration >= duration or loop_short_audio) else bg_duration
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    cmd += [
        "-i", bg_audio,
        "-vn",
        "-t", f"{output_duration}",
        "-c:a", "aac",
        "-b:a", "192k",
        "-f", "ipod",
        output_path,
    ]
    return cmd


def build_fused_mix_command(
    base_audio: str,
    bg_audio: str,
    output_path: str,
    *,
    duration: float,
    volume: float,
    base_lufs: float | None,
    bg_lufs: float | None,
    bg_duration: float | None = None,
    loop_short_audio: bool = True,
) -> list[str]:
    """融合「循环对齐 + 静态响度混音 + 输出 m4a(AAC)」为单条 ffmpeg。

    用 ebur128 预测量值做静态增益替代动态 loudnorm（原流程每首 3 遍、慢约 3~4 倍）。
    输入顺序固定：0 = bgm（可 -stream_loop -1），1 = 原音。
    """
    if duration <= 0:
        raise ValueError("duration must be > 0")
    loop = _should_loop(bg_duration, duration, loop_short_audio)
    main_gain = static_gain_db(base_lufs)
    bg_gain = static_gain_db(bg_lufs)
    main_level = (base_lufs if base_lufs is not None else SILENCE_LUFS) + main_gain
    bg_level = (bg_lufs if bg_lufs is not None else SILENCE_LUFS) + bg_gain
    final_gain = _mix_final_gain_db(volume, main_level, bg_level)

    filter_complex = (
        f"[1:a]asetpts=PTS-STARTPTS,volume={main_gain:.2f}dB[m];"
        f"[0:a]asetpts=PTS-STARTPTS,volume={bg_gain:.2f}dB[b];"
        f"[m][b]amix=inputs=2:duration=first:dropout_transition=1:weights={volume} 1:normalize=0,"
        f"volume=2,volume={final_gain:.2f}dB,{LIMITER_FILTER}[a]"
    )

    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    cmd += [
        "-i", bg_audio,
        "-i", base_audio,
        "-filter_complex", filter_complex,
        "-map", "[a]",
        "-t", f"{duration}",
        "-c:a", "aac",
        "-b:a", "192k",
        "-f", "ipod",
        output_path,
    ]
    return cmd


def validate(config: CombatAudioConfig) -> tuple[bool, str | None]:
    """Validate config before processing. Returns (ok, error_message)."""
    if not os.path.exists(config.input_path):
        return False, f"输入文件不存在: {config.input_path}"

    if not os.path.isdir(config.audio_dir):
        return False, f"音频文件夹不存在: {config.audio_dir}"

    audio_files = scan_audio_dir(config.audio_dir)
    if not audio_files:
        return False, f"音频文件夹为空: {config.audio_dir}"

    is_audio = is_pure_audio(config.input_path)
    ok, err = validate_secondary_videos(config, is_audio=is_audio)
    if not ok:
        return ok, err

    ok, err = validate_subtitle_file(config, is_audio=is_audio)
    if not ok:
        return ok, err

    return validate_voice_file(config, is_audio=is_audio)


def validate_secondary_videos(config: CombatAudioConfig, *, is_audio: bool) -> tuple[bool, str | None]:
    """Validate secondary videos for boxed video output."""
    if is_audio or not config.boxed:
        return True, None

    for path in config.secondary_video_paths or []:
        if not os.path.exists(path):
            return False, f"副视频不存在: {path}"
        if is_pure_audio(path):
            return False, f"副视频不是视频文件: {path}"
        if not has_video_stream(path):
            return False, f"副视频不是视频文件: {path}"

    return True, None


def validate_subtitle_file(config: CombatAudioConfig, *, is_audio: bool) -> tuple[bool, str | None]:
    """Validate optional subtitle file for boxed video output."""
    if is_audio or not config.boxed or not config.subtitle_path:
        return True, None

    subtitle_path = config.subtitle_path
    if not os.path.exists(subtitle_path):
        return False, f"字幕文件不存在: {subtitle_path}"
    if not os.path.isfile(subtitle_path):
        return False, f"字幕文件不是文件: {subtitle_path}"

    ext = os.path.splitext(subtitle_path)[1].lower()
    if ext not in SUBTITLE_EXTENSIONS:
        return False, f"字幕文件格式不支持: {subtitle_path}"

    return True, None


def validate_voice_file(config: CombatAudioConfig, *, is_audio: bool) -> tuple[bool, str | None]:
    """校验可选的第三轨语音音频。"""
    if not config.voice_path:
        return True, None
    if config.boxed and not is_audio:
        return False, "封装为 MKV 时暂不支持语音混音，请取消封装或清除语音音频"
    if not os.path.isfile(config.voice_path):
        return False, f"语音音频不存在: {config.voice_path}"
    if not is_pure_audio(config.voice_path):
        return False, f"语音音频格式不支持: {config.voice_path}"
    return True, None


def sanitize_output_stem(filename: str, max_length=80) -> str:
    """Create a safe output filename stem from a source filename."""
    basename = os.path.basename(filename)
    stem = os.path.splitext(basename)[0]

    for char in '/\\:*?"<>|':
        stem = stem.replace(char, "_")

    stem = " ".join(stem.split()).strip(" ._")
    if not stem:
        return "audio"

    stem = stem[:max_length].strip(" ._")
    return stem or "audio"


def resolve_mkv_output_paths(config: CombatAudioConfig, timestamp=None) -> list[str]:
    """Resolve boxed MKV output paths for the main and secondary videos."""
    input_stem = os.path.splitext(os.path.basename(config.input_path))[0]
    output_dir = config.output_dir or os.path.dirname(config.input_path)
    ts = timestamp or time.strftime("%Y%m%d%H%M%S")
    secondary_video_paths = config.secondary_video_paths or []

    if not secondary_video_paths:
        return [os.path.join(output_dir, f"{input_stem}_{ts}.mkv")]

    paths = []
    for i in range(len(secondary_video_paths) + 1):
        paths.append(os.path.join(output_dir, f"{input_stem}_{ts}-part{i + 1}.mkv"))
    return paths


def resolve_output_path(
    config: CombatAudioConfig,
    audio_count: int,
    *,
    audio_filenames=None,
    timestamp=None,
) -> list[str]:
    """Resolve output file paths based on config."""
    input_stem = os.path.splitext(os.path.basename(config.input_path))[0]

    if config.output_dir:
        output_dir = config.output_dir
    else:
        output_dir = os.path.dirname(config.input_path)

    if config.boxed:
        return resolve_mkv_output_paths(config, timestamp=timestamp)

    suffix = "mixed" if config.mix_enabled else "aligned"
    ts = timestamp or time.strftime("%Y%m%d%H%M%S")
    output_dir = os.path.join(output_dir, f"{input_stem}_{suffix}_{ts}")
    paths = []
    for i in range(audio_count):
        if audio_filenames is not None and i < len(audio_filenames):
            filename = f"{i + 1:02d}_{sanitize_output_stem(audio_filenames[i])}_{suffix}.m4a"
        else:
            filename = f"{input_stem}_{suffix}_{i:02d}.m4a"
        paths.append(os.path.join(output_dir, filename))

    return paths


def build_export_aac_command(input_path: str, output_path: str) -> list[str]:
    """Export AAC audio from a containerized temp file to raw ADTS AAC."""
    return [
        "ffmpeg",
        "-y",
        "-i", input_path,
        "-vn",
        "-c:a", "copy",
        "-f", "adts",
        output_path,
    ]
