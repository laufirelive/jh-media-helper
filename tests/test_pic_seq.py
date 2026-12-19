import os
import tempfile

import pytest
from PIL import Image

from src.core.config import BackgroundMode, OutputFormat, PicSeqConfig
from src.core.processors.pic_seq import (
    ImageProbeError,
    alpha_fix_filter,
    build_command,
    detect_alpha,
    detect_resolution,
    detect_scan_format,
    detect_scan_sequence,
    matching_sequence_names,
    validate,
)


def _create_image_seq(tmp_dir: str, count: int, digits: int = 6, ext: str = "png", mode: str = "RGB"):
    """Helper: create numbered image files in tmp_dir."""
    for i in range(1, count + 1):
        name = f"{str(i).zfill(digits)}.{ext}"
        img = Image.new(mode, (1920, 1080))
        img.save(os.path.join(tmp_dir, name))


class TestDetectScanFormat:
    def test_six_digit_png(self):
        with tempfile.TemporaryDirectory() as d:
            _create_image_seq(d, 5, digits=6, ext="png")
            fmt, count = detect_scan_format(d)
            assert fmt == "%06d.png"
            assert count == 5

    def test_four_digit_jpg(self):
        with tempfile.TemporaryDirectory() as d:
            _create_image_seq(d, 3, digits=4, ext="jpg")
            fmt, count = detect_scan_format(d)
            assert fmt == "%04d.jpg"
            assert count == 3

    def test_empty_dir_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            result = detect_scan_format(d)
            assert result is None

    def test_mixed_names_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            Image.new("RGB", (10, 10)).save(os.path.join(d, "frame_001.png"))
            Image.new("RGB", (10, 10)).save(os.path.join(d, "shot_002.png"))
            result = detect_scan_format(d)
            assert result is None

    def test_mixed_extensions_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            Image.new("RGB", (10, 10)).save(os.path.join(d, "000001.png"))
            Image.new("RGB", (10, 10)).save(os.path.join(d, "000002.jpg"))
            result = detect_scan_format(d)
            assert result is None


class TestDetectResolution:
    def test_reads_first_image(self):
        with tempfile.TemporaryDirectory() as d:
            _create_image_seq(d, 3, digits=6, ext="png")
            w, h = detect_resolution(d, "%06d.png")
            assert w == 1920
            assert h == 1080


class TestDetectAlpha:
    def test_rgba_has_alpha(self):
        with tempfile.TemporaryDirectory() as d:
            _create_image_seq(d, 1, digits=6, ext="png", mode="RGBA")
            assert detect_alpha(d, "%06d.png") is True

    def test_rgb_no_alpha(self):
        with tempfile.TemporaryDirectory() as d:
            _create_image_seq(d, 1, digits=6, ext="png", mode="RGB")
            assert detect_alpha(d, "%06d.png") is False


class TestValidate:
    def test_valid_dir(self):
        with tempfile.TemporaryDirectory() as d:
            _create_image_seq(d, 10, digits=6, ext="png")
            cfg = PicSeqConfig(input_dir=d, scan_format="%06d.png")
            ok, count, err = validate(cfg)
            assert ok is True
            assert count == 10
            assert err is None

    def test_missing_dir(self):
        cfg = PicSeqConfig(input_dir="/nonexistent/path", scan_format="%06d.png")
        ok, count, err = validate(cfg)
        assert ok is False
        assert "不存在" in err or "not exist" in err.lower()

    def test_no_matching_files(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = PicSeqConfig(input_dir=d, scan_format="%06d.png")
            ok, count, err = validate(cfg)
            assert ok is False
            assert count == 0


class TestBuildCommand:
    def test_mov_prores(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=120, width=3840, height=2160,
            scan_format="%06d.png", output_format=OutputFormat.MOV_PRORES,
        )
        cmd = build_command(cfg, encoder="prores_ks", has_alpha=True)
        assert cmd[0] == "ffmpeg"
        assert "-r" in cmd
        assert "120" in cmd
        assert "prores_ks" in cmd
        assert "yuva444p" in cmd
        assert cmd[-1].endswith(".mov")

    def test_mp4_hevc_with_green_bg(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=60, bitrate_mbps=16, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MP4_HEVC,
            background_mode=BackgroundMode.GREEN,
        )
        cmd = build_command(cfg, encoder="hevc_videotoolbox", has_alpha=True)
        assert "hevc_videotoolbox" in cmd
        assert "16M" in cmd
        assert cmd[-1].endswith(".mp4")
        vf_idx = cmd.index("-vf")
        assert "0x00FF00" in cmd[vf_idx + 1]

    def test_mp4_h264_no_alpha_no_overlay(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=30, bitrate_mbps=8, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MP4_H264,
            background_mode=BackgroundMode.GREEN,
        )
        cmd = build_command(cfg, encoder="libx264", has_alpha=False)
        assert "libx264" in cmd
        assert "-vf" not in cmd
        assert cmd[-1].endswith(".mp4")

    def test_output_naming(self):
        cfg = PicSeqConfig(
            input_dir="/path/to/scene01", scan_format="%06d.png",
            output_format=OutputFormat.MOV_PRORES, width=3840, height=2160,
        )
        cmd = build_command(cfg, encoder="prores_ks", has_alpha=True)
        assert cmd[-1] == "/path/to/sscene01.mov"

    def test_custom_output_dir(self):
        cfg = PicSeqConfig(
            input_dir="/path/to/scene01", output_dir="/output",
            scan_format="%06d.png", output_format=OutputFormat.MOV_PRORES,
            width=3840, height=2160,
        )
        cmd = build_command(cfg, encoder="prores_ks", has_alpha=True)
        assert cmd[-1] == "/output/sscene01.mov"

    def test_mp4_blue_bg(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=60, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MP4_HEVC,
            background_mode=BackgroundMode.BLUE, bitrate_mbps=16,
        )
        cmd = build_command(cfg, encoder="hevc_videotoolbox", has_alpha=True)
        vf_idx = cmd.index("-vf")
        assert "0x0000FF" in cmd[vf_idx + 1]

class TestDetectScanSequence:
    def test_prefixed_sequence(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(1, 4):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"shot_010_{i:04d}.png"))
            info, reason = detect_scan_sequence(d)
            assert reason is None
            assert info.format == "shot_010_%04d.png"
            assert info.count == 3
            assert info.ignored == 0
            assert info.first == "shot_010_0001.png"
            assert info.last == "shot_010_0003.png"
            assert info.start_number == 1

    def test_suffix_after_number(self):
        with tempfile.TemporaryDirectory() as d:
            for i in (1, 2):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"comp_{i:04d}_v2.png"))
            info, _ = detect_scan_sequence(d)
            assert info.format == "comp_%04d_v2.png"
            assert info.count == 2

    def test_longest_digit_run_is_used_as_frame_number(self):
        with tempfile.TemporaryDirectory() as d:
            for i in (1, 2):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"shot_2024_{i:04d}.png"))
            info, _ = detect_scan_sequence(d)
            assert info.format == "shot_2024_%04d.png"

    def test_timestamp_prefix_with_trailing_counter(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(3):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"20261218-204613_{i:06d}.png"))
            info, reason = detect_scan_sequence(d)
            assert reason is None
            assert info.format == "20261218-204613_%06d.png"
            assert info.count == 3
            assert info.ignored == 0
            assert info.start_number == 0
            assert info.missing_count == 0

    def test_dashed_date_prefix_picks_trailing_counter(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(1, 4):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"2026-12-18_{i:04d}.png"))
            info, reason = detect_scan_sequence(d)
            assert reason is None
            assert info.format == "2026-12-18_%04d.png"
            assert info.count == 3
            assert info.ignored == 0

    def test_version_digit_after_counter_is_not_taken_as_frame_number(self):
        with tempfile.TemporaryDirectory() as d:
            for i in (1, 2):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"comp_{i:04d}_v2.png"))
            info, _ = detect_scan_sequence(d)
            assert info.format == "comp_%04d_v2.png"
            assert info.count == 2

    def test_stray_images_are_ignored_and_counted(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(1, 4):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"{i:04d}.png"))
            Image.new("RGB", (8, 8)).save(os.path.join(d, "contact_sheet.png"))
            info, _ = detect_scan_sequence(d)
            assert info.format == "%04d.png"
            assert info.count == 3
            assert info.ignored == 1

    def test_gap_in_numbering_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            for i in (1, 2, 4):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"{i:04d}.png"))
            info, _ = detect_scan_sequence(d)
            assert info.count == 3
            assert info.missing_count == 1

    def test_ambiguous_tie_returns_reason(self):
        with tempfile.TemporaryDirectory() as d:
            for i in (1, 2):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"a_{i:04d}.png"))
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"b_{i:04d}.png"))
            info, reason = detect_scan_sequence(d)
            assert info is None
            assert "多种命名" in reason
            assert "a_%04d.png" in reason and "b_%04d.png" in reason

    def test_no_digit_names_return_reason(self):
        with tempfile.TemporaryDirectory() as d:
            Image.new("RGB", (8, 8)).save(os.path.join(d, "poster.png"))
            info, reason = detect_scan_sequence(d)
            assert info is None
            assert "数字序号" in reason

    def test_folder_without_images_returns_reason(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "notes.txt"), "w").close()
            info, reason = detect_scan_sequence(d)
            assert info is None
            assert "没有图片文件" in reason


class TestImageProbeFallbacks:
    def test_corrupt_first_frame_raises_image_probe_error(self, monkeypatch):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "0001.png"), "wb") as f:
                f.write(b"not an image")
            monkeypatch.setattr("src.core.processors.pic_seq._probe_image_with_ffprobe", lambda path: None)
            with pytest.raises(ImageProbeError):
                detect_resolution(d, "%04d.png")

    def test_resolution_falls_back_to_ffprobe_when_pillow_cannot_open(self, monkeypatch):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "0001.exr"), "wb") as f:
                f.write(b"fake exr")
            monkeypatch.setattr(
                "src.core.processors.pic_seq._probe_image_with_ffprobe",
                lambda path: {"width": 4096, "height": 2304, "pix_fmt": "gbrapf16le"},
            )
            assert detect_resolution(d, "%04d.exr") == (4096, 2304)

    def test_missing_sequence_raises_file_not_found(self):
        with tempfile.TemporaryDirectory() as d:
            with pytest.raises(FileNotFoundError):
                detect_resolution(d, "%04d.png")

    def test_alpha_falls_back_to_ffprobe_pix_fmt(self, monkeypatch):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "0001.exr"), "wb") as f:
                f.write(b"fake exr")
            monkeypatch.setattr(
                "src.core.processors.pic_seq._probe_image_with_ffprobe",
                lambda path: {"width": 4, "height": 4, "pix_fmt": "gbrapf16le"},
            )
            assert detect_alpha(d, "%04d.exr") is True
            monkeypatch.setattr(
                "src.core.processors.pic_seq._probe_image_with_ffprobe",
                lambda path: {"width": 4, "height": 4, "pix_fmt": "yuv420p"},
            )
            assert detect_alpha(d, "%04d.exr") is False
            monkeypatch.setattr(
                "src.core.processors.pic_seq._probe_image_with_ffprobe",
                lambda path: {"width": 4, "height": 4, "pix_fmt": "gray10le"},
            )
            assert detect_alpha(d, "%04d.exr") is False


class TestMatchingSequenceNames:
    def test_matches_prefixed_pattern_and_ignores_strays(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("shot_0001.png", "shot_0002.png", "poster.png"):
                Image.new("RGB", (8, 8)).save(os.path.join(d, name))
            assert matching_sequence_names(d, "shot_%04d.png") == ["shot_0001.png", "shot_0002.png"]

    def test_validate_counts_only_pattern_matches(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(1, 4):
                Image.new("RGB", (8, 8)).save(os.path.join(d, f"shot_{i:04d}.png"))
            Image.new("RGB", (8, 8)).save(os.path.join(d, "poster.png"))
            ok, count, err = validate(PicSeqConfig(input_dir=d, scan_format="shot_%04d.png"))
            assert ok is True
            assert count == 3
            assert err is None


class TestAlphaFix:
    def test_filter_formula(self):
        f = alpha_fix_filter(0.45, 0.30)
        assert f.startswith("format=rgba,lut=a=")
        assert "0.4500" in f and "0.3000" in f
        assert "clip(" in f

    def test_filter_clamps_parameters(self):
        low = alpha_fix_filter(-1.0, 0.0)
        assert "0.0000" in low and "0.0200" in low
        high = alpha_fix_filter(5.0, 9.0)
        assert "0.9500" in high and "1.0000" in high

    def test_prores_adds_lut_only_when_enabled(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=30, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MOV_PRORES,
            alpha_fix=True,
        )
        cmd = build_command(cfg, encoder="prores_ks", has_alpha=True)
        vf = cmd[cmd.index("-vf") + 1]
        assert vf.startswith("format=rgba,lut=a=")
        cfg.alpha_fix = False
        cmd2 = build_command(cfg, encoder="prores_ks", has_alpha=True)
        assert "-vf" not in cmd2

    def test_alpha_fix_ignored_without_alpha(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=30, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MOV_PRORES,
            alpha_fix=True,
        )
        cmd = build_command(cfg, encoder="prores_ks", has_alpha=False)
        assert "-vf" not in cmd

    def test_mp4_green_bg_chains_lut_before_overlay(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=60, bitrate_mbps=16, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MP4_HEVC,
            background_mode=BackgroundMode.GREEN, alpha_fix=True,
        )
        cmd = build_command(cfg, encoder="hevc_nvenc", has_alpha=True)
        vf = cmd[cmd.index("-vf") + 1]
        assert "[0:v]format=rgba,lut=a=" in vf
        assert "[bg][fg]overlay=shortest=1" in vf

    def test_mp4_no_bg_adds_lut_only(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", fps=60, bitrate_mbps=16, width=1920, height=1080,
            scan_format="%06d.png", output_format=OutputFormat.MP4_H264,
            background_mode=BackgroundMode.TRANSPARENT, alpha_fix=True,
        )
        cmd = build_command(cfg, encoder="h264_nvenc", has_alpha=True)
        assert cmd[cmd.index("-vf") + 1].startswith("format=rgba,lut=a=")

    def test_config_roundtrip_alpha_fields(self):
        cfg = PicSeqConfig(
            input_dir="/tmp/seq", alpha_fix=True, alpha_threshold=0.5, alpha_softness=0.25,
        )
        back = PicSeqConfig.from_dict(cfg.to_dict())
        assert back.alpha_fix is True
        assert back.alpha_threshold == pytest.approx(0.5)
        assert back.alpha_softness == pytest.approx(0.25)

    def test_config_defaults_alpha_fix_off(self):
        cfg = PicSeqConfig(input_dir="/tmp/seq")
        assert cfg.alpha_fix is False
        assert cfg.alpha_threshold == pytest.approx(0.45)
        assert cfg.alpha_softness == pytest.approx(0.30)
