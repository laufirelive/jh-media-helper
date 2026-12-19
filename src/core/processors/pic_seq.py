import json
import os
import re
import subprocess
from dataclasses import dataclass, field

from PIL import Image

from src.core.config import BackgroundMode, OutputFormat, PicSeqConfig

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".exr", ".tga", ".tif", ".tiff"}

BG_COLOR_MAP = {
    BackgroundMode.GREEN: "0x00FF00",
    BackgroundMode.BLUE: "0x0000FF",
}

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_DIGITS_RE = re.compile(r"\d+")
_PRINTF_NUMBER_RE = re.compile(r"%0?(\d*)d")
_ALPHA_PIX_FMT_MARKERS = ("rgba", "bgra", "argb", "abgr", "ya8", "ya16", "gbrap", "yuva")


class ImageProbeError(Exception):
    """无法读取图片首帧信息（Pillow 不支持该格式且 ffprobe 也读不到等）。"""


@dataclass
class ScanFormatInfo:
    format: str
    count: int
    first: str
    last: str
    ignored: int = 0
    missing_count: int = 0
    start_number: int = 0
    candidates: tuple[str, ...] = field(default_factory=tuple)


def _parse_sequence_stem(stem: str) -> tuple[str, str, str, int] | None:
    """把文件名主体拆成 (前缀, 序号串, 后缀, 位宽)。

    取最长的一段数字作为帧号（等长时取最靠后的那段），兼容 `shot_010_0001`、
    `comp_0001_v2` 这类带前后缀的命名。
    """
    runs = list(_DIGITS_RE.finditer(stem))
    if not runs:
        return None
    best = max(runs, key=lambda m: (len(m.group(0)), m.start()))
    return stem[:best.start()], best.group(0), stem[best.end():], len(best.group(0))


def _format_from_key(key: tuple[str, str, str, int], ext_text: str) -> str:
    prefix, suffix, _ext, width = key
    return f"{prefix}%0{width}d{suffix}{ext_text}"


def detect_scan_sequence(input_dir: str) -> tuple[ScanFormatInfo | None, str | None]:
    """探测图片序列的 ffmpeg 扫描格式。

    支持带前缀/后缀的数字序列（如 `shot_%04d.png`、`comp_%04d_v2.png`），
    少数不按该序列命名的图片会被忽略并计入 `ignored`。
    返回 (info, None) 或 (None, 失败原因)。
    """
    try:
        entries = os.listdir(input_dir)
    except OSError as exc:
        return None, f"无法读取文件夹: {exc}"

    image_entries = [
        name for name in entries
        if os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS
        and os.path.isfile(os.path.join(input_dir, name))
    ]
    if not image_entries:
        return None, "文件夹中没有图片文件（支持 png/jpg/jpeg/exr/tga/tif/tiff）"

    # 每个文件的每一段连续数字都作为候选帧号：只有当该段两侧的文字在多个文件里保持一致时，
    # 才会组成同一个（按前缀/后缀/位数分组的）候选组。这样 `20261218-204613_000000`
    # 这类前缀自带日期/时间的命名也能选中真正变化的那段（_000000），而不是最长的日期段。
    parsed: list[tuple[str, str, str, list[re.Match[str]]]] = []
    for name in image_entries:
        stem, ext = os.path.splitext(name)
        runs = list(_DIGITS_RE.finditer(stem))
        if runs:
            parsed.append((name, stem, ext, runs))
    if not parsed:
        return None, "文件名里没有数字序号，无法组成图片序列"

    pooled: dict[tuple[str, str, str, int], list[tuple[str, int, str]]] = {}
    for name, stem, ext, runs in parsed:
        for match in runs:
            prefix = stem[:match.start()]
            digits = match.group(0)
            suffix = stem[match.end():]
            key = (prefix, suffix, ext.lower(), len(digits))
            pooled.setdefault(key, []).append((name, int(digits), ext))

    top_count = max(len(v) for v in pooled.values())
    if top_count > 1:
        groups = pooled
    else:
        # 只有单张图（或所有候选都只有 1 个文件）时没有「哪段在变化」可比较，
        # 退回旧规则：最长数字段，等长取最靠后的那段。
        groups = {}
        for name, stem, ext, _runs in parsed:
            parts = _parse_sequence_stem(stem)
            if parts is None:
                continue
            prefix, digits, suffix, width = parts
            key = (prefix, suffix, ext.lower(), width)
            groups.setdefault(key, []).append((name, int(digits), ext))

    ordered = sorted(groups.items(), key=lambda item: len(item[1]), reverse=True)
    best_key, best_items = ordered[0]
    if len(ordered) > 1 and len(ordered[1][1]) == len(best_items):
        descriptions = "、".join(
            f"{_format_from_key(k, items[0][2])}（{len(items)} 个）" for k, items in ordered[:3]
        )
        return None, f"发现多种命名，无法自动判断：{descriptions}"

    prefix, suffix, _ext_key, width = best_key
    sorted_items = sorted(best_items, key=lambda item: (item[1], item[0]))
    rep_ext = sorted_items[0][2]
    fmt = _format_from_key(best_key, rep_ext)
    numbers = sorted({number for _, number, _ in best_items})
    missing = (numbers[-1] - numbers[0] + 1) - len(numbers)
    return ScanFormatInfo(
        format=fmt,
        count=len(best_items),
        first=sorted_items[0][0],
        last=sorted_items[-1][0],
        ignored=len(image_entries) - len(best_items),
        missing_count=missing,
        start_number=numbers[0],
        candidates=tuple(_format_from_key(k, items[0][2]) for k, items in ordered[:3]),
    ), None


def detect_scan_format(input_dir: str) -> tuple[str, int] | None:
    """Detect the ffmpeg scan format from image filenames.
    Returns (format_string, file_count) or None if detection fails.
    Only scans filenames via os.listdir — never loads image data.
    """
    info, _reason = detect_scan_sequence(input_dir)
    if info is None:
        return None
    return info.format, info.count


def _pattern_to_regex(pattern: str) -> re.Pattern:
    """把 `%06d` 形式的 ffmpeg 模式转成匹配文件名的正则（大小写不敏感）。"""
    parts: list[str] = []
    pos = 0
    for match in _PRINTF_NUMBER_RE.finditer(pattern):
        parts.append(re.escape(pattern[pos:match.start()]))
        width = match.group(1)
        parts.append(rf"\d{{{int(width)}}}" if width else r"\d+")
        pos = match.end()
    parts.append(re.escape(pattern[pos:]))
    return re.compile("^" + "".join(parts) + "$", re.IGNORECASE)


def matching_sequence_names(input_dir: str, scan_format: str) -> list[str]:
    """返回目录中匹配 scan_format 模式的图片文件名（按名称排序）。"""
    pattern = os.path.basename(scan_format)
    try:
        entries = os.listdir(input_dir)
    except OSError:
        return []
    regex = _pattern_to_regex(pattern)
    names = [
        name for name in entries
        if regex.match(name) and os.path.isfile(os.path.join(input_dir, name))
    ]
    return sorted(names)


def _first_sequence_path(input_dir: str, scan_format: str) -> str | None:
    names = matching_sequence_names(input_dir, scan_format)
    if not names:
        return None
    return os.path.join(input_dir, names[0])


def detect_resolution(input_dir: str, scan_format: str) -> tuple[int, int]:
    """Read resolution from the first image. 先用 Pillow（只读文件头），不支持时退回 ffprobe。"""
    path = _first_sequence_path(input_dir, scan_format)
    if path is None:
        raise FileNotFoundError(f"No image files matching {scan_format} in {input_dir}")
    try:
        with Image.open(path) as img:
            return img.size
    except Exception as pil_error:
        info = _probe_image_with_ffprobe(path)
        width, height = (info or {}).get("width"), (info or {}).get("height")
        if width and height:
            return int(width), int(height)
        raise ImageProbeError(
            f"无法读取首帧 {os.path.basename(path)} 的分辨率（{pil_error}）"
        ) from pil_error


def _probe_image_with_ffprobe(path: str) -> dict | None:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,pix_fmt",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        return None
    streams = data.get("streams") or []
    return streams[0] if streams else None


def _pix_fmt_has_alpha(pix_fmt: str) -> bool:
    lowered = pix_fmt.lower()
    return any(marker in lowered for marker in _ALPHA_PIX_FMT_MARKERS)


def detect_alpha(input_dir: str, scan_format: str) -> bool:
    """Check if the first image has an alpha channel. Only reads header."""
    path = _first_sequence_path(input_dir, scan_format)
    if path is None:
        return False
    try:
        with Image.open(path) as img:
            return img.mode in ("RGBA", "LA", "PA")
    except Exception:
        info = _probe_image_with_ffprobe(path)
        pix_fmt = (info or {}).get("pix_fmt")
        if not pix_fmt:
            return False
        return _pix_fmt_has_alpha(str(pix_fmt))


def validate(config: PicSeqConfig) -> tuple[bool, int, str | None]:
    """Validate config before processing. Returns (ok, file_count, error_message)."""
    if not os.path.isdir(config.input_dir):
        return False, 0, f"文件夹不存在: {config.input_dir}"
    if config.scan_format is None:
        return False, 0, "扫描格式未指定"
    names = matching_sequence_names(config.input_dir, config.scan_format)
    if not names:
        return False, 0, f"未找到匹配 {config.scan_format} 的图片文件"
    return True, len(names), None


def _resolve_output_path(config: PicSeqConfig) -> str:
    """Resolve the output file path."""
    dirname = os.path.basename(config.input_dir)
    if config.output_format == OutputFormat.MOV_PRORES:
        filename = f"s{dirname}.mov"
    else:
        filename = f"s{dirname}.mp4"
    if config.output_dir:
        return os.path.join(config.output_dir, filename)
    else:
        parent = os.path.dirname(config.input_dir)
        return os.path.join(parent, filename)


def alpha_fix_filter(threshold: float = 0.45, softness: float = 0.30) -> str:
    """Alpha 归一化/阈值化滤镜：a' = clamp((a/255 - 阈值) / 过渡, 0, 1) * 255。

    只改 alpha 通道，RGB 原样不动（直通 alpha 的 PNG 不会偏色）。用 lut 查表而不是
    geq 逐像素表达式，4K 下也是切片多线程，几乎不增加耗时。
    """
    t = max(0.0, min(0.95, float(threshold)))
    w = max(0.02, min(1.0, float(softness)))
    return f"format=rgba,lut=a='clip((val/255-{t:.4f})/{w:.4f},0,1)*255'"


def build_command(config: PicSeqConfig, encoder: str, has_alpha: bool) -> list[str]:
    """Build the ffmpeg command as a list of arguments."""
    input_pattern = os.path.join(config.input_dir, config.scan_format)
    output_path = _resolve_output_path(config)
    cmd = ["ffmpeg", "-y", "-r", str(config.fps), "-i", input_pattern]
    alpha_fix = (
        alpha_fix_filter(config.alpha_threshold, config.alpha_softness)
        if config.alpha_fix and has_alpha
        else None
    )
    if config.output_format == OutputFormat.MOV_PRORES:
        cmd += ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p"]
        if alpha_fix:
            cmd += ["-vf", alpha_fix]
    else:
        cmd += ["-c:v", encoder]
        if config.output_format in (OutputFormat.MP4_HEVC, OutputFormat.MP4_H264):
            cmd += ["-b:v", f"{config.bitrate_mbps}M"]
        if has_alpha and config.background_mode != BackgroundMode.TRANSPARENT:
            bg_color = BG_COLOR_MAP.get(config.background_mode, "0x00FF00")
            if alpha_fix:
                vf = (
                    f"color=c={bg_color}:s={config.width}x{config.height}:r={config.fps}[bg];"
                    f"[0:v]{alpha_fix}[fg];"
                    f"[bg][fg]overlay=shortest=1"
                )
            else:
                vf = (
                    f"color=c={bg_color}:s={config.width}x{config.height}:r={config.fps}[bg];"
                    f"[bg][0:v]overlay=shortest=1"
                )
            cmd += ["-vf", vf]
        elif alpha_fix:
            cmd += ["-vf", alpha_fix]
        cmd += ["-pix_fmt", "yuv420p"]
    cmd += ["-s", f"{config.width}x{config.height}"]
    cmd.append(output_path)
    return cmd
