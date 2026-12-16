import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections import deque
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtCore import QThread, pyqtSignal

from src.core.config import CombatAudioConfig, OutputFormat, PicSeqConfig, TaskType
from src.core.data_dir import get_temp_root_dir
from src.core.encoder_registry import EncoderRegistry
from src.core.external_tools import MuxBackend, resolve_mux_backend
from src.core.processors import combat_audio, pic_seq

_FRAME_RE = re.compile(r"frame=\s*(\d+)")
_OUT_TIME_RE = re.compile(r"out_time_(?:us|ms)=(\d+)")
# mkvmerge 默认模式进度是本地化文本（中文系统为「进度: 42%」）且只用 \r 分隔；
# 用 --gui-mode 后是稳定的 "#GUI#progress 42%"（\n 结尾），同时兼容旧格式
_MKVMERGE_PROGRESS_RE = re.compile(r"(?:#GUI#progress\s+|Progress:\s*|进度[:：]\s*)(\d+)%")
_LINE_SPLIT_RE = re.compile(r"[\r\n]+")
# PyInstaller console=False 下避免每个子进程分配/闪烁控制台窗口
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def parse_progress(line: str) -> int | None:
    """Extract frame number from ffmpeg stderr line."""
    m = _FRAME_RE.search(line)
    if m:
        return int(m.group(1))
    return None


def parse_time_progress_seconds(line: str) -> float | None:
    """Extract ffmpeg machine-readable out_time progress in seconds."""
    m = _OUT_TIME_RE.search(line)
    if not m:
        return None
    # FFmpeg reports these values in microseconds for progress output.
    return int(m.group(1)) / 1_000_000.0


def parse_mkvmerge_progress_percent(line: str) -> int | None:
    """Extract mkvmerge progress percentage from stdout line."""
    m = _MKVMERGE_PROGRESS_RE.search(line)
    if not m:
        return None
    return max(0, min(100, int(m.group(1))))


class FFmpegWorker(QThread):
    """Executes ffmpeg commands in a background thread with progress reporting."""

    progress = pyqtSignal(int, int, str)
    finished = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(
        self,
        task_type: TaskType,
        config: dict,
        encoder_registry: EncoderRegistry,
        total_frames: int = 0,
    ):
        super().__init__()
        self._task_type = task_type
        self._config = config
        self._encoder_registry = encoder_registry
        self._total_frames = total_frames
        self._cancel_event = threading.Event()
        self._process: subprocess.Popen | None = None
        # 并行阶段的子进程也登记，取消时可一次性终止（否则只能等它们自然跑完）
        self._active_processes: set[subprocess.Popen] = set()
        self._process_lock = threading.Lock()
        self._last_ffmpeg_error_detail: str | None = None
        self._parallel_phase_failures: list[tuple[str, str]] = []
        self._lufs_cache: dict[str, float | None] = {}

    def _emit_cancelled_if_needed(self) -> bool:
        """若已请求取消则发出 error 并返回 True（用于 Popen 前等阶段及时退出）。"""
        if self._cancel_event.is_set():
            self.error.emit("已取消")
            return True
        return False

    @staticmethod
    def _terminate_one(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1.0)

    def _terminate_process(self) -> None:
        """优先温和终止，超时后强制 kill，确保取消操作可见生效（含并行阶段的所有子进程）。"""
        targets: list[subprocess.Popen] = []
        if self._process is not None:
            targets.append(self._process)
        with self._process_lock:
            targets.extend(p for p in self._active_processes if p is not self._process)
        for process in targets:
            self._terminate_one(process)

    @staticmethod
    def _is_progress_noise_line(line: str) -> bool:
        prefixes = (
            "frame=",
            "fps=",
            "size=",
            "bitrate=",
            "total_size=",
            "out_time_",
            "out_time=",
            "dup_frames=",
            "drop_frames=",
            "speed=",
            "progress=",
            "Progress:",
            "进度:",
            "#GUI#progress",
        )
        return line.startswith(prefixes)

    @staticmethod
    def _compose_error_message(summary: str, detail: str | None = None) -> str:
        detail = (detail or "").strip()
        if not detail:
            return summary
        return f"{summary}\n\n{detail}"

    @staticmethod
    def split_error_message(message: str | None) -> tuple[str, str]:
        if not message:
            return "", ""
        summary, _, details = message.partition("\n\n")
        return summary.strip(), details.strip()

    def run(self):
        try:
            if self._task_type == TaskType.PIC_SEQ:
                self._run_pic_seq()
            elif self._task_type == TaskType.COMBAT_AUDIO:
                self._run_combat_audio()
            else:
                self.error.emit(f"Unsupported task type: {self._task_type}")
        except Exception as e:
            self.error.emit(str(e))

    def _run_pic_seq(self):
        # 在尚未启动 ffmpeg 前也可取消；否则用户点「取消」无任何信号，界面不会恢复
        if self._emit_cancelled_if_needed():
            return
        config = PicSeqConfig.from_dict(self._config)
        if self._emit_cancelled_if_needed():
            return
        has_alpha = pic_seq.detect_alpha(config.input_dir, config.scan_format)
        if self._emit_cancelled_if_needed():
            return

        registry = self._encoder_registry
        fallback = registry.get_software_fallback(config.output_format)
        if config.output_format == OutputFormat.MOV_PRORES:
            encoder = "prores_ks"
        elif not config.hw_accel:
            encoder = fallback
        elif config.output_format == OutputFormat.MP4_H264:
            # 之前这里对 H.264 也取 get_best_hevc()，会在 MP4 H.264 选项下输出 HEVC 流
            encoder = registry.get_best_h264() or fallback
        else:
            encoder = registry.get_best_hevc() or fallback

        cmd = pic_seq.build_command(config, encoder=encoder, has_alpha=has_alpha)
        if self._emit_cancelled_if_needed():
            return
        success = self._exec_ffmpeg(cmd)
        if self._emit_cancelled_if_needed():
            return

        if not success and encoder != fallback and config.output_format != OutputFormat.MOV_PRORES:
            self.progress.emit(0, self._total_frames, f"回退到 {fallback}")
            cmd = pic_seq.build_command(config, encoder=fallback, has_alpha=has_alpha)
            success = self._exec_ffmpeg(cmd)
            if self._emit_cancelled_if_needed():
                return

        if self._emit_cancelled_if_needed():
            return

        if success:
            output_path = cmd[-1]
            self.finished.emit(output_path)
        else:
            self.error.emit("FFmpeg 编码失败")

    def _with_progress_args(self, cmd: list[str]) -> list[str]:
        # 按规范化基名判断（兼容完整路径 / .exe 后缀）
        if self._command_basename(cmd) != "ffmpeg":
            return cmd
        if "-progress" in cmd:
            return cmd
        return [cmd[0], "-progress", "pipe:2", "-nostats", *cmd[1:]]

    @staticmethod
    def _command_basename(cmd: list[str]) -> str:
        """cmd[0] 的规范化基名：去掉目录与 .exe 后缀并小写。

        Windows 下 mkvmerge 传的是完整路径 `.../mkvmerge.exe`，若直接 os.path.basename
        会得到 "mkvmerge.exe" 而匹配不上 "mkvmerge"，导致 stdout 被丢弃、进度永远 0。
        """
        if not cmd:
            return ""
        return os.path.splitext(os.path.basename(cmd[0]))[0].lower()

    def _run_ffmpeg_process(
        self,
        cmd: list[str],
        *,
        progress_total: float | None = None,
        progress_desc: str = "处理中",
        progress_callback=None,
        track_main_process: bool = True,
        success_returncodes: tuple[int, ...] = (0,),
        detail_out: list[str] | None = None,
    ) -> bool:
        effective_cmd = self._with_progress_args(cmd)
        command_name = self._command_basename(effective_cmd)
        is_mkvmerge = command_name == "mkvmerge"
        error_tail: deque[str] = deque(maxlen=8)
        # ffmpeg 不需要不读的 stdout；mkvmerge 的进度走 stdout
        stdout_target = subprocess.PIPE if is_mkvmerge else subprocess.DEVNULL
        stderr_target = subprocess.STDOUT if is_mkvmerge else subprocess.PIPE
        process = subprocess.Popen(
            effective_cmd,
            stdout=stdout_target,
            stderr=stderr_target,
            creationflags=CREATE_NO_WINDOW,
        )
        with self._process_lock:
            self._active_processes.add(process)
        if track_main_process:
            self._process = process

        last_time_pct = -1
        try:
            output_stream = process.stdout if is_mkvmerge else process.stderr
            for raw_line in output_stream:
                if self._cancel_event.is_set():
                    self._terminate_one(process)
                    return False
                decoded = raw_line.decode("utf-8", errors="replace")
                for chunk in _LINE_SPLIT_RE.split(decoded):
                    line = chunk.strip()
                    if not line:
                        continue
                    if not self._is_progress_noise_line(line):
                        error_tail.append(line)
                    frame = parse_progress(line)
                    if frame is not None and track_main_process:
                        self.progress.emit(frame, self._total_frames, "编码中")
                    mkvmerge_pct = parse_mkvmerge_progress_percent(line)
                    if mkvmerge_pct is not None:
                        if progress_callback is not None:
                            progress_callback(mkvmerge_pct)
                        else:
                            self.progress.emit(mkvmerge_pct, 100, progress_desc)
                    if progress_total and progress_total > 0:
                        seconds = parse_time_progress_seconds(line)
                        if seconds is None:
                            continue
                        pct = max(0, min(99, int(seconds / progress_total * 100)))
                        if pct > last_time_pct:
                            last_time_pct = pct
                            if progress_callback is not None:
                                progress_callback(pct)
                            else:
                                self.progress.emit(pct, 100, progress_desc)
            process.wait()
            detail = "\n".join(error_tail).strip()
            if track_main_process:
                self._last_ffmpeg_error_detail = detail or None
            if detail_out is not None:
                detail_out.append(detail)
            return process.returncode in success_returncodes
        finally:
            with self._process_lock:
                self._active_processes.discard(process)
            if track_main_process and self._process is process:
                self._process = None

    def _exec_ffmpeg(
        self,
        cmd: list[str],
        *,
        progress_total: float | None = None,
        progress_desc: str = "处理中",
        success_returncodes: tuple[int, ...] = (0,),
    ) -> bool:
        # 启动子进程前再检查，避免已取消仍去 Popen
        if self._cancel_event.is_set():
            return False
        return self._run_ffmpeg_process(
            cmd,
            progress_total=progress_total,
            progress_desc=progress_desc,
            track_main_process=True,
            success_returncodes=success_returncodes,
        )

    def cancel(self):
        self._cancel_event.set()
        self._terminate_process()

    def _run_combat_audio(self):
        if self._emit_cancelled_if_needed():
            return
        config = CombatAudioConfig.from_dict(self._config)
        is_audio = combat_audio.is_pure_audio(config.input_path)
        audio_files = config.audio_order if config.audio_order else [
            f.filename for f in combat_audio.scan_audio_dir(config.audio_dir)
        ]
        total = len(audio_files)
        if total == 0:
            self.error.emit("音频目录中没有音频文件")
            return

        temp_root = get_temp_root_dir()
        os.makedirs(temp_root, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix="jh_combat_", dir=temp_root)
        try:
            self._combat_audio_pipeline(config, is_audio, audio_files, total, tmp_dir)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _combat_audio_pipeline(self, config, is_audio, audio_files, total, tmp_dir):
        # 检测输入是否含音轨；纯音频输入视为有「原音」可参与混音
        streams = [] if is_audio else combat_audio.probe_audio_streams(config.input_path)
        has_audio_streams = is_audio or bool(streams)
        base_duration = combat_audio.probe_duration(config.input_path)
        if base_duration <= 0:
            self.error.emit("无法获取输入时长")
            return
        voice_path = config.voice_path or None
        if voice_path and config.boxed and not is_audio:
            self.error.emit("封装为 MKV 时暂不支持语音混音，请取消封装或清除语音音频")
            return
        voice_mode = bool(voice_path)
        # 无音轨视频无法与原片混音，等价于关闭混音（避免 base_audio 为空仍走混音阶段）
        mix_effective = config.mix_enabled and has_audio_streams
        # 有原音或语音时背景音乐循环铺满片长；仅无音轨且无语音时才只裁不循环
        loop_short_bgm = has_audio_streams or voice_mode
        phase_labels: list[str] = []
        if mix_effective:
            phase_labels.append("提取原音")
        if voice_mode:
            phase_labels.append("处理语音")
        phase_labels.append("混音导出" if (mix_effective or voice_mode) else "调整时长")
        if config.boxed and not is_audio:
            phase_labels.append("封装MKV")
        phase_total = max(len(phase_labels), 1)
        phase_idx = 0

        def phase_desc(index: int, label: str, filename: str | None = None) -> str:
            desc = f"[{index}/{phase_total}] {label}"
            if filename:
                return f"{desc} — {filename}"
            return desc

        # Phase 1: 提取原音（仅视频输入且需要混音时）并测量原音响度（每任务一次，所有 BGM 共用）
        base_audio = None
        base_lufs = None
        if mix_effective:
            phase_idx += 1
            desc = phase_desc(phase_idx, "提取原音")
            self.progress.emit(0, 100, desc)
            if self._emit_cancelled_if_needed():
                return
            if is_audio:
                base_audio = config.input_path
            else:
                base_audio = os.path.join(tmp_dir, "extracted.m4a")
                cmd = combat_audio.build_extract_command(
                    config.input_path, config.audio_stream_index, base_audio,
                )
                if not self._exec_ffmpeg(cmd, progress_total=base_duration, progress_desc=desc):
                    if self._cancel_event.is_set():
                        self.error.emit("已取消")
                        return
                    self.error.emit(self._compose_error_message("音频提取失败", self._last_ffmpeg_error_detail))
                    return
            base_lufs = self._cached_loudness(base_audio)
            if self._emit_cancelled_if_needed():
                return
            self.progress.emit(100, 100, desc)

        if self._emit_cancelled_if_needed():
            return

        # Phase: 处理语音（探测时长、测响度、按规则切段；尾段需循环时先切出实体切片）
        segments: list = []
        voice_lufs = None
        voice_tail_path = None
        if voice_mode:
            phase_idx += 1
            desc = phase_desc(phase_idx, "处理语音")
            self.progress.emit(0, 100, desc)
            if self._emit_cancelled_if_needed():
                return
            voice_duration = combat_audio.probe_duration(voice_path)
            if voice_duration <= 0:
                self.error.emit(f"无法获取语音音频时长: {voice_path}")
                return
            voice_lufs = self._cached_loudness(voice_path)
            segments = combat_audio.plan_voice_segments(voice_duration, base_duration)
            if not segments:
                self.error.emit(f"语音音频时长无效: {voice_path}")
                return
            for segment in segments:
                if segment.loop and segment.start_seconds > 0.0:
                    voice_tail_path = os.path.join(tmp_dir, "voice_tail.m4a")
                    cmd = combat_audio.build_slice_command(voice_path, segment.start_seconds, voice_tail_path)
                    if not self._exec_ffmpeg(cmd):
                        if self._cancel_event.is_set():
                            self.error.emit("已取消")
                            return
                        self.error.emit(self._compose_error_message("语音尾段切分失败", self._last_ffmpeg_error_detail))
                        return
                    break
            if self._emit_cancelled_if_needed():
                return
            self.progress.emit(100, 100, desc)

        if self._emit_cancelled_if_needed():
            return

        # 任务列表：无语音时每个 BGM 一个任务；有语音时每个 (BGM × 语音段) 一个任务
        jobs: list[dict] = []
        if voice_mode:
            for bgm in audio_files:
                stem = os.path.splitext(bgm)[0]
                for seg_index, segment in enumerate(segments, start=1):
                    jobs.append({
                        "bgm": bgm,
                        "segment": segment,
                        "display": f"{bgm} 语音{seg_index}",
                        "stem": f"{stem}_v{seg_index:02d}.aac",
                    })
        else:
            jobs = [{"bgm": bgm, "segment": None, "display": bgm, "stem": bgm} for bgm in audio_files]
        display_names = [job["display"] for job in jobs]

        # Phase: 每任务一条 ffmpeg 完成「对齐 + 静态响度混音 + 输出 m4a」
        phase_idx += 1
        fused_label = "混音导出" if (mix_effective or voice_mode) else "调整时长"
        naming_config = replace(config, mix_enabled=(mix_effective or voice_mode))
        final_audio_dir = os.path.join(tmp_dir, "final")
        if config.boxed and not is_audio:
            os.makedirs(final_audio_dir, exist_ok=True)
            output_paths = [
                os.path.join(final_audio_dir, f"final_{i:02d}.m4a") for i in range(len(jobs))
            ]
            output_dir = None
        else:
            output_paths = combat_audio.resolve_output_path(
                naming_config,
                audio_count=len(jobs),
                audio_filenames=[job["stem"] for job in jobs],
            )
            if not output_paths:
                self.error.emit("未生成任何输出音频")
                return
            output_dir = os.path.dirname(output_paths[0])
            os.makedirs(output_dir, exist_ok=True)

        ctx = {
            "base_audio": base_audio,
            "base_duration": base_duration,
            "base_lufs": base_lufs,
            "mix": mix_effective,
            "volume": config.volume,
            "loop_short_audio": loop_short_bgm,
            "output_paths": output_paths,
            "voice": voice_mode,
            "voice_path": voice_path,
            "voice_lufs": voice_lufs,
            "voice_tail_path": voice_tail_path,
        }
        processed_paths = self._parallel_phase(
            config,
            jobs,
            display_names,
            phase_idx,
            phase_total,
            ctx,
            output_dir or os.path.dirname(output_paths[0]),
            fused_label,
            self._fused_one,
        )
        if processed_paths is None:
            self._remove_dir_if_empty(output_dir)
            return

        final_items = [
            (name, path) for name, path in zip(display_names, processed_paths) if path is not None
        ]
        failures = list(self._parallel_phase_failures)
        if failures:
            detail_lines = [f"{name}: {reason}" for name, reason in failures[:5]]
            if len(failures) > 5:
                detail_lines.append(f"... 共 {len(failures)} 个失败项")
            if final_items:
                summary = f"有 {len(failures)} 项处理失败，已输出 {len(final_items)}/{len(jobs)} 项"
            else:
                summary = "未生成任何输出音频"
            self.error.emit(self._compose_error_message(summary, "\n".join(detail_lines)))
            self._remove_dir_if_empty(output_dir)
            return

        final_audio_filenames = [name for name, _ in final_items]
        final_paths = [path for _, path in final_items]
        if not final_paths:
            self.error.emit("未生成任何输出音频")
            self._remove_dir_if_empty(output_dir)
            return

        if self._emit_cancelled_if_needed():
            return

        # Phase: 封装MKV (optional)
        if config.boxed and not is_audio:
            phase_idx += 1
            mkv_output_paths = combat_audio.resolve_output_path(
                naming_config,
                audio_count=len(final_paths),
                audio_filenames=final_audio_filenames,
            )
            videos_to_mux = [config.input_path] + list(config.secondary_video_paths or [])
            if not mkv_output_paths or len(mkv_output_paths) != len(videos_to_mux):
                self.error.emit(
                    f"MKV 输出数量异常：需要 {len(videos_to_mux)} 个，实际 {len(mkv_output_paths)} 个"
                )
                return
            out_dir = os.path.dirname(mkv_output_paths[0])
            os.makedirs(out_dir, exist_ok=True)
            mux_jobs = list(zip(videos_to_mux, mkv_output_paths))
            mux_backend, mkvmerge_path = resolve_mux_backend(config.mux_backend, config.mkvmerge_path)
            mux_total = max(len(mux_jobs), 1)
            for idx, (video_path, output_path) in enumerate(mux_jobs, start=1):
                filename = os.path.basename(video_path)
                label = f"封装MKV part {idx}/{mux_total}"
                desc = phase_desc(phase_idx, label, filename)
                self.progress.emit(0, 100, desc)
                if self._emit_cancelled_if_needed():
                    return

                part_has_audio_streams = bool(combat_audio.probe_audio_streams(video_path))
                if mux_backend == MuxBackend.MKVMERGE and mkvmerge_path:
                    cmd = combat_audio.build_mkvmerge_mux_command(
                        mkvmerge_path,
                        video_path,
                        final_paths,
                        output_path,
                        keep_original_audio=part_has_audio_streams,
                        subtitle_path=config.subtitle_path,
                    )
                    mux_success_returncodes = (0, 1)
                else:
                    cmd = combat_audio.build_mux_command(
                        video_path,
                        final_paths,
                        output_path,
                        keep_original_audio=part_has_audio_streams,
                        subtitle_path=config.subtitle_path,
                    )
                    mux_success_returncodes = (0,)
                if not self._exec_ffmpeg(
                    cmd,
                    progress_total=base_duration,
                    progress_desc=desc,
                    success_returncodes=mux_success_returncodes,
                ):
                    if self._cancel_event.is_set():
                        self.error.emit("已取消")
                        return
                    summary = f"MKV 封装失败 part {idx}/{mux_total}: {filename}"
                    self.error.emit(self._compose_error_message(summary, self._last_ffmpeg_error_detail))
                    return
                self.progress.emit(100, 100, desc)
            self.finished.emit(out_dir if len(mkv_output_paths) > 1 else mkv_output_paths[0])
        else:
            self.finished.emit(output_dir)

    def _parallel_phase(self, config, items, display_names, phase_index, phase_total, extra_arg, out_dir, phase_name, func):
        """Run a phase in parallel using ThreadPoolExecutor.

        items: actual work items (str or tuple)
        display_names: list of filenames for progress display (same length as items)
        失败项自动串行重试一次；仍失败的记入 self._parallel_phase_failures。
        Returns list of output paths（失败项为 None），整阶段被取消时返回 None。
        """
        results = [None] * len(items)
        failure_details: dict[int, str] = {}
        completed = 0
        item_total = max(len(items), 1)
        item_progress = [0] * len(items)
        progress_lock = threading.Lock()
        last_emitted_pct = -1

        self.progress.emit(0, 100, f"[{phase_index}/{phase_total}] {phase_name}")

        def update_item_progress(idx: int, pct: int) -> None:
            nonlocal last_emitted_pct
            with progress_lock:
                item_progress[idx] = max(item_progress[idx], pct)
                aggregate_pct = int(sum(item_progress) / item_total)
                if aggregate_pct > last_emitted_pct:
                    last_emitted_pct = aggregate_pct
                    self.progress.emit(aggregate_pct, 100, f"[{phase_index}/{phase_total}] {phase_name}")

        def do_one(idx, item):
            return idx, func(
                config,
                item,
                idx,
                extra_arg,
                out_dir,
                progress_cb=lambda pct: update_item_progress(idx, pct),
            )

        def display_name(idx: int) -> str:
            return display_names[idx] if idx < len(display_names) else f"item_{idx}"

        def record_success(idx: int, path: str, *, count_completed: bool = True) -> None:
            nonlocal completed
            update_item_progress(idx, 100)
            results[idx] = path
            if count_completed:
                completed += 1
            pct = int(completed / item_total * 100)
            self.progress.emit(
                pct, 100,
                f"[{phase_index}/{phase_total}] {phase_name} - {display_names[idx]}",
            )

        def record_failure(idx: int, exc: Exception) -> None:
            nonlocal completed
            item_progress[idx] = 100
            completed += 1
            failure_details[idx] = str(exc).strip() or exc.__class__.__name__

        def collect_failures() -> list[tuple[str, str]]:
            return [(display_name(i), failure_details[i]) for i in sorted(failure_details)]

        cancelled = False
        pool = ThreadPoolExecutor(max_workers=max(int(config.thread_count), 1))
        try:
            futures = {pool.submit(do_one, i, item): i for i, item in enumerate(items)}
            for future in as_completed(futures):
                if self._cancel_event.is_set():
                    cancelled = True
                    self._terminate_process()
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
                idx = futures[future]
                try:
                    _, path = future.result()
                except Exception as exc:
                    record_failure(idx, exc)
                    continue
                record_success(idx, path)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        if cancelled or self._cancel_event.is_set():
            self._parallel_phase_failures = collect_failures()
            self.error.emit("已取消")
            return None

        # 失败项串行重试一次（多数偶发失败一次即过），仍失败则上报
        for idx in sorted(list(failure_details)):
            if self._cancel_event.is_set():
                self._parallel_phase_failures = collect_failures()
                self.error.emit("已取消")
                return None
            self.progress.emit(
                int(completed / item_total * 100), 100,
                f"[{phase_index}/{phase_total}] {phase_name} - 重试 {display_name(idx)}",
            )
            try:
                _, path = do_one(idx, items[idx])
            except Exception as exc:
                failure_details[idx] = str(exc).strip() or exc.__class__.__name__
                continue
            failure_details.pop(idx, None)
            record_success(idx, path, count_completed=False)

        self._parallel_phase_failures = collect_failures()
        return results

    @staticmethod
    def _remove_dir_if_empty(path: str | None) -> None:
        """失败/取消后清掉空的输出子目录，避免留下空文件夹。"""
        if not path:
            return
        try:
            if os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass

    def _cached_loudness(self, path: str) -> float | None:
        """同一任务内按路径缓存 ebur128 测值（BGM 多段复用、原音/语音各测一次）。"""
        if path not in self._lufs_cache:
            self._lufs_cache[path] = combat_audio.measure_integrated_loudness(path)
        return self._lufs_cache[path]

    def _fused_one(self, config, job, idx, ctx, out_dir, progress_cb=None):
        """单条 ffmpeg 完成一项输出：对齐/裁切 +（可选）静态响度混音（含第三轨语音），直接输出 m4a。"""
        bgm = job["bgm"]
        audio_path = os.path.join(config.audio_dir, bgm)
        bg_duration = combat_audio.probe_duration(audio_path)
        if bg_duration <= 0:
            raise RuntimeError(f"无法读取音频时长: {bgm}")
        output_path = ctx["output_paths"][idx]

        if ctx["voice"]:
            segment = job["segment"]
            tracks: list[combat_audio.MixTrack] = []
            if ctx["mix"]:
                # 原音：以语音为基准，volume(0~1) 仍按 20log10(volume) 做相对衰减（默认 0.6 ≈ -4.4 dB）
                base_target = combat_audio.VOICE_LEVEL_LUFS + 20 * math.log10(max(float(ctx["volume"]), 0.01))
                tracks.append(combat_audio.MixTrack(
                    ctx["base_audio"], "base", base_target, ctx["base_lufs"],
                ))
            tracks.append(combat_audio.MixTrack(
                audio_path,
                "bgm",
                combat_audio.VOICE_BGM_LEVEL_LUFS,
                self._cached_loudness(audio_path),
                stream_loop=bg_duration < ctx["base_duration"],
            ))
            if segment.loop and segment.start_seconds > 0.0:
                voice_source = ctx["voice_tail_path"]
                voice_loop = True
            else:
                voice_source = ctx["voice_path"]
                voice_loop = bool(segment.loop)
            tracks.append(combat_audio.MixTrack(
                voice_source,
                "voice",
                combat_audio.VOICE_LEVEL_LUFS,
                ctx["voice_lufs"],
                stream_loop=voice_loop,
                start_seconds=0.0 if voice_loop else segment.start_seconds,
            ))
            cmd = combat_audio.build_fused_multi_mix_command(
                tracks, output_path, duration=ctx["base_duration"],
            )
            progress_total = ctx["base_duration"]
            action = "混音导出"
        elif ctx["mix"]:
            bg_lufs = self._cached_loudness(audio_path)
            cmd = combat_audio.build_fused_mix_command(
                ctx["base_audio"],
                audio_path,
                output_path,
                duration=ctx["base_duration"],
                volume=ctx["volume"],
                base_lufs=ctx["base_lufs"],
                bg_lufs=bg_lufs,
                bg_duration=bg_duration,
                loop_short_audio=ctx["loop_short_audio"],
            )
            progress_total = ctx["base_duration"]
            action = "混音导出"
        else:
            cmd = combat_audio.build_fused_adjust_command(
                audio_path,
                output_path,
                duration=ctx["base_duration"],
                bg_duration=bg_duration,
                loop_short_audio=ctx["loop_short_audio"],
            )
            progress_total = (
                bg_duration
                if bg_duration < ctx["base_duration"] and not ctx["loop_short_audio"]
                else ctx["base_duration"]
            )
            action = "调整时长"

        detail: list[str] = []
        if not self._run_ffmpeg_process(
            cmd,
            progress_total=progress_total,
            progress_callback=progress_cb,
            track_main_process=False,
            detail_out=detail,
        ):
            try:
                if os.path.exists(output_path):
                    os.remove(output_path)
            except OSError:
                pass
            tail = (detail[0] if detail else "").strip()
            message = f"{action}失败: {job['display']}"
            if self._cancel_event.is_set():
                raise RuntimeError(message)
            if tail:
                message = f"{message}\n\n{tail}"
            raise RuntimeError(message)
        return output_path
