import os

import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication

from src.core.processors.pic_seq import ImageProbeError
from src.gui.task_panels import pic_seq_panel


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


class _DummyEncoders:
    def get_best_hevc(self):
        return None

    def get_fallback(self):
        return "libx264"


@pytest.fixture
def panel(qapp):
    return pic_seq_panel.PicSeqPanel(_DummyEncoders())


def test_detect_prefixed_sequence_fills_format_info_and_resolution(panel, tmp_path):
    for i in (1, 2, 3):
        Image.new("RGBA", (64, 36)).save(tmp_path / f"shot_010_{i:04d}.png")

    panel._detect(str(tmp_path))

    assert panel._detected_scan_format == "shot_010_%04d.png"
    assert panel._file_count == 3
    assert (panel._width_spin.value(), panel._height_spin.value()) == (64, 36)
    text = panel._info_label.text()
    assert "shot_010_%04d.png" in text
    assert "64x36" in text
    assert panel._scan_format_edit.placeholderText() == "shot_010_%04d.png (自动)"


def test_detect_keeps_format_when_first_frame_cannot_be_read(panel, tmp_path, monkeypatch):
    for i in (1, 2):
        (tmp_path / f"{i:04d}.exr").write_bytes(b"fake exr")

    def boom(input_dir, scan_format):
        raise ImageProbeError("无法读取首帧 0001.exr 的分辨率")

    monkeypatch.setattr(pic_seq_panel, "detect_resolution", boom)

    panel._detect(str(tmp_path))

    assert panel._detected_scan_format == "%04d.exr"
    assert panel._file_count == 2
    assert (panel._width_spin.value(), panel._height_spin.value()) == (3840, 2160)
    text = panel._info_label.text()
    assert "%04d.exr" in text
    assert "分辨率: 未能读取" in text


def test_detect_failure_shows_reason_and_manual_placeholder(panel, tmp_path):
    for i in (1, 2):
        Image.new("RGB", (8, 8)).save(tmp_path / f"a_{i:04d}.png")
        Image.new("RGB", (8, 8)).save(tmp_path / f"b_{i:04d}.png")

    panel._detect(str(tmp_path))

    assert panel._detected_scan_format is None
    text = panel._info_label.text()
    assert "探测失败" in text
    assert "多种命名" in text
    assert panel._scan_format_edit.placeholderText() == "请手动输入，如 %06d.png"


def test_detect_reports_ignored_and_gap_warnings(panel, tmp_path):
    for i in (1, 2, 4):
        Image.new("RGB", (8, 8)).save(tmp_path / f"{i:04d}.png")
    Image.new("RGB", (8, 8)).save(tmp_path / "poster.png")

    panel._detect(str(tmp_path))

    text = panel._info_label.text()
    assert "已忽略 1 个未按此序列命名的图片" in text
    assert "序号不连续，缺 1 帧" in text


def test_detect_without_folder_resets_state(panel):
    panel._detected_scan_format = "%04d.png"
    panel._detect("")
    assert panel._detected_scan_format is None
    assert panel._info_label.text() == "未选择文件夹"


def test_alpha_fix_controls_default_off_and_build_config(panel, tmp_path):
    for i in (1, 2):
        Image.new("RGBA", (64, 36)).save(tmp_path / f"shot_{i:04d}.png")
    panel._input_selector.set_path(str(tmp_path))
    panel._detect(str(tmp_path))
    assert panel._alpha_fix_checkbox.isChecked() is False
    assert panel._alpha_threshold_spin.value() == pytest.approx(0.45)
    assert panel._alpha_softness_spin.value() == pytest.approx(0.30)

    cfg = panel.build_config()
    assert cfg.alpha_fix is False

    panel._alpha_fix_checkbox.setChecked(True)
    panel._alpha_threshold_spin.setValue(0.5)
    panel._alpha_softness_spin.setValue(0.25)
    cfg = panel.build_config()
    assert cfg.alpha_fix is True
    assert cfg.alpha_threshold == pytest.approx(0.5)
    assert cfg.alpha_softness == pytest.approx(0.25)
