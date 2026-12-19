import os

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from src.core.config import (
    BackgroundMode,
    OutputFormat,
    PicSeqConfig,
    TaskType,
)
from src.core.encoder_registry import EncoderRegistry
from src.core.processors.pic_seq import detect_resolution, detect_scan_sequence
from src.gui.components.file_selector import FileSelector
from src.gui.task_panels.base_panel import BaseTaskPanel, _create_separator


class PicSeqPanel(BaseTaskPanel):
    def __init__(self, encoder_registry: EncoderRegistry, parent=None):
        self._encoder_registry = encoder_registry
        self._detected_scan_format: str | None = None
        self._detected_width: int | None = None
        self._detected_height: int | None = None
        self._file_count: int = 0
        super().__init__(parent)

    def _build_left_panel(self, layout: QVBoxLayout):
        self._input_selector = FileSelector(
            label="图片序列文件夹:",
            placeholder="选择文件夹...",
            dialog_mode="directory",
            drop_enabled=True,
            drop_kind="directory",
        )
        self._input_selector.path_changed.connect(self._on_input_changed)
        layout.addWidget(self._input_selector)

        layout.addWidget(_create_separator())

        self._output_selector = FileSelector(
            label="输出路径:",
            placeholder="与输入文件夹同级",
            dialog_mode="directory",
        )
        layout.addWidget(self._output_selector)

        layout.addWidget(_create_separator())

        self._info_group = QGroupBox("文件信息")
        info_layout = QVBoxLayout(self._info_group)
        self._info_label = QLabel("未选择文件夹")
        self._info_label.setStyleSheet("color: gray;")
        info_layout.addWidget(self._info_label)
        layout.addWidget(self._info_group)

    def _build_settings_panel(self, layout: QVBoxLayout):
        enc_group = QGroupBox("编码参数")
        # 避免组框在父布局富余高度时被垂直拉伸
        enc_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        enc_layout = QVBoxLayout(enc_group)
        enc_layout.setSpacing(16)

        fps_row = QHBoxLayout()
        fps_row.addWidget(QLabel("帧率"))
        self._fps_spin = QSpinBox()
        self._fps_spin.setRange(1, 300)
        self._fps_spin.setValue(120)
        self._fps_spin.setSuffix(" fps")
        fps_row.addWidget(self._fps_spin, 1)
        enc_layout.addLayout(fps_row)

        br_row = QHBoxLayout()
        br_row.addWidget(QLabel("比特率"))
        self._bitrate_spin = QSpinBox()
        self._bitrate_spin.setRange(1, 200)
        self._bitrate_spin.setValue(32)
        self._bitrate_spin.setSuffix(" Mbps")
        br_row.addWidget(self._bitrate_spin, 1)
        enc_layout.addLayout(br_row)

        res_row = QHBoxLayout()
        res_row.addWidget(QLabel("分辨率"))
        self._width_spin = QSpinBox()
        self._width_spin.setRange(1, 7680)
        self._width_spin.setValue(3840)
        res_row.addWidget(self._width_spin, 1)
        res_row.addWidget(QLabel("x"))
        self._height_spin = QSpinBox()
        self._height_spin.setRange(1, 4320)
        self._height_spin.setValue(2160)
        res_row.addWidget(self._height_spin, 1)
        enc_layout.addLayout(res_row)

        sf_row = QHBoxLayout()
        sf_row.addWidget(QLabel("扫描格式"))
        self._scan_format_edit = QLineEdit()
        self._scan_format_edit.setPlaceholderText("自动探测")
        sf_row.addWidget(self._scan_format_edit, 1)
        enc_layout.addLayout(sf_row)

        layout.addWidget(enc_group)
        layout.addSpacing(8)

        out_group = QGroupBox("输出设置")
        # 避免输出设置区域被无意义地拉高，导致内部大片空白
        out_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        out_layout = QVBoxLayout(out_group)
        out_layout.setSpacing(12)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel("格式"))
        self._format_combo = QComboBox()
        self._format_combo.addItem("MOV ProRes 4444 (透明)", OutputFormat.MOV_PRORES)
        self._format_combo.addItem("MP4 H.265", OutputFormat.MP4_HEVC)
        self._format_combo.addItem("MP4 H.264", OutputFormat.MP4_H264)
        self._format_combo.currentIndexChanged.connect(self._on_format_changed)
        fmt_row.addWidget(self._format_combo, 1)
        out_layout.addLayout(fmt_row)

        self._bg_row = QHBoxLayout()
        self._bg_label = QLabel("背景")
        self._bg_row.addWidget(self._bg_label)
        self._bg_combo = QComboBox()
        self._bg_combo.addItem("透明", BackgroundMode.TRANSPARENT)
        self._bg_combo.addItem("绿幕", BackgroundMode.GREEN)
        self._bg_combo.addItem("蓝幕", BackgroundMode.BLUE)
        self._bg_row.addWidget(self._bg_combo, 1)

        self._bg_widget = QWidget()
        self._bg_widget.setLayout(self._bg_row)
        self._bg_widget.setVisible(False)
        out_layout.addWidget(self._bg_widget)

        # Alpha 归一化：把偏淡的半透明主体拉回不透明（只改 alpha，RGB 不动）
        self._alpha_fix_checkbox = QCheckBox("Alpha 归一化（半透明主体→不透明）")
        self._alpha_fix_checkbox.setToolTip(
            "针对 VRRender 这类输出：人物 alpha 只有 0.8 左右的偏淡问题。\n"
            "a' = clamp((a/255 - 阈值) / 过渡)，只改 alpha 通道，颜色不变。"
        )
        out_layout.addWidget(self._alpha_fix_checkbox)

        alpha_row = QHBoxLayout()
        alpha_row.addWidget(QLabel("阈值"))
        self._alpha_threshold_spin = QDoubleSpinBox()
        self._alpha_threshold_spin.setRange(0.0, 0.95)
        self._alpha_threshold_spin.setSingleStep(0.05)
        self._alpha_threshold_spin.setDecimals(2)
        self._alpha_threshold_spin.setValue(0.45)
        self._alpha_threshold_spin.setToolTip("低于该 alpha 视为完全透明（默认 0.45）")
        alpha_row.addWidget(self._alpha_threshold_spin, 1)
        alpha_row.addWidget(QLabel("过渡"))
        self._alpha_softness_spin = QDoubleSpinBox()
        self._alpha_softness_spin.setRange(0.05, 1.0)
        self._alpha_softness_spin.setSingleStep(0.05)
        self._alpha_softness_spin.setDecimals(2)
        self._alpha_softness_spin.setValue(0.30)
        self._alpha_softness_spin.setToolTip("过渡宽度：越小边缘越硬，越大越柔（默认 0.30）")
        alpha_row.addWidget(self._alpha_softness_spin, 1)
        out_layout.addLayout(alpha_row)

        layout.addWidget(out_group)

        layout.addSpacing(8)

        self._hw_label = QLabel("")
        self._hw_label.setStyleSheet("color: gray; font-size: 11px;")
        self._update_hw_label()
        layout.addWidget(self._hw_label)
        # 把剩余空白固定到最底部，而不是分摊给各个组框
        layout.addStretch()

    def _on_input_changed(self, path: str):
        self._detect(path)

    def _detect(self, input_dir: str):
        # 每次切换文件夹都清空手输的扫描格式，避免沿用上一目录导致校验仍读旧字符串
        self._scan_format_edit.clear()
        self._scan_format_edit.setPlaceholderText("自动探测")
        self._detected_scan_format = None
        self._file_count = 0
        self._detected_width = None
        self._detected_height = None

        if not input_dir or not os.path.isdir(input_dir):
            self._reset_resolution_defaults()
            self._info_label.setText("未选择文件夹")
            return

        try:
            info, reason = detect_scan_sequence(input_dir)
        except Exception as exc:  # 探测异常不能抛进 Qt 槽（PyQt6 下会终止进程）
            info, reason = None, f"探测出错: {exc}"

        if info is None:
            self._reset_resolution_defaults()
            self._info_label.setText(
                f"探测失败: {reason or '无法识别图片序列格式'}\n请手动输入扫描格式"
            )
            self._scan_format_edit.setPlaceholderText("请手动输入，如 %06d.png")
            return

        fmt = info.format
        self._detected_scan_format = fmt
        self._file_count = info.count
        self._scan_format_edit.setPlaceholderText(f"{fmt} (自动)")

        resolution_line: str
        try:
            w, h = detect_resolution(input_dir, fmt)
            self._detected_width = w
            self._detected_height = h
            self._width_spin.setValue(w)
            self._height_spin.setValue(h)
            resolution_line = f"分辨率: {w}x{h}"
        except Exception:
            # 首帧读不到（如 PIL 不支持的格式或文件损坏）时仍保留已探测到的格式，不中断界面
            self._reset_resolution_defaults()
            resolution_line = "分辨率: 未能读取，请手动确认"

        lines = [
            f"检测到 {info.count} 张图片",
            f"格式: {fmt} (自动)",
            f"{info.first} → {info.last}",
            resolution_line,
        ]
        if info.ignored:
            lines.append(f"已忽略 {info.ignored} 个未按此序列命名的图片")
        if info.missing_count:
            lines.append(f"⚠ 序号不连续，缺 {info.missing_count} 帧（ffmpeg 会在断点停止）")
        self._info_label.setText("\n".join(lines))

    def _reset_resolution_defaults(self) -> None:
        self._detected_width = None
        self._detected_height = None
        self._width_spin.setValue(3840)
        self._height_spin.setValue(2160)

    def _on_format_changed(self, index: int):
        fmt = self._format_combo.currentData()
        is_prores = fmt == OutputFormat.MOV_PRORES
        self._bg_widget.setVisible(not is_prores)
        if not is_prores:
            self._bg_combo.setCurrentIndex(1)

    def _update_hw_label(self):
        best = self._encoder_registry.get_best_hevc()
        if best:
            self._hw_label.setText(f"硬件加速: {best} ✓")
        else:
            self._hw_label.setText("硬件加速: 不可用 (将使用 libx264)")
            self._hw_label.setStyleSheet("color: gray; font-size: 11px;")

    def validate(self) -> tuple[bool, int, str | None]:
        input_dir = self._input_selector.path()
        if not input_dir:
            return False, 0, "请先选择图片序列文件夹"

        scan_format = self._scan_format_edit.text() or self._detected_scan_format
        if not scan_format:
            return False, 0, "无法探测扫描格式，请手动输入"

        from src.core.processors.pic_seq import validate
        config = self._build_pic_seq_config()
        if config is None:
            return False, 0, "配置无效"
        return validate(config)

    def build_config(self) -> PicSeqConfig | None:
        return self._build_pic_seq_config()

    def get_task_type(self) -> TaskType:
        return TaskType.PIC_SEQ

    def _build_pic_seq_config(self) -> PicSeqConfig | None:
        input_dir = self._input_selector.path()
        if not input_dir:
            return None

        scan_format = self._scan_format_edit.text() or self._detected_scan_format
        if not scan_format:
            return None

        output_dir = self._output_selector.path() or None
        fmt = self._format_combo.currentData()
        bg = self._bg_combo.currentData()
        hw_accel = fmt != OutputFormat.MOV_PRORES

        return PicSeqConfig(
            input_dir=input_dir,
            output_dir=output_dir,
            fps=self._fps_spin.value(),
            bitrate_mbps=self._bitrate_spin.value(),
            width=self._width_spin.value(),
            height=self._height_spin.value(),
            scan_format=scan_format,
            output_format=fmt,
            background_mode=bg if fmt != OutputFormat.MOV_PRORES else BackgroundMode.TRANSPARENT,
            hw_accel=hw_accel,
            alpha_fix=self._alpha_fix_checkbox.isChecked(),
            alpha_threshold=self._alpha_threshold_spin.value(),
            alpha_softness=self._alpha_softness_spin.value(),
        )
