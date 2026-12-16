import threading
import time

import pytest
from PyQt6.QtWidgets import QApplication, QRadioButton, QScrollArea, QWidget
from unittest.mock import Mock

from src.core.processors.combat_audio import AudioStreamInfo
from src.gui.components.preview_start_cell import PreviewStartCell
from src.gui.task_panels import combat_audio_panel
from src.gui.task_panels.pic_seq_panel import PicSeqPanel


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture
def panel(monkeypatch, qapp):
    class DummyAudioPlayerBar(QWidget):
        def __init__(self, *args, **kwargs):
            super().__init__()

    monkeypatch.setattr(combat_audio_panel, "AudioPlayerBar", DummyAudioPlayerBar)

    widget = combat_audio_panel.CombatAudioPanel()
    widget.show()
    return widget


def _make_stream(index: int, audio_position: int, codec: str, language: str | None = None) -> AudioStreamInfo:
    return AudioStreamInfo(
        index=index,
        audio_position=audio_position,
        codec=codec,
        sample_rate=48_000,
        channels=2,
        channel_layout="stereo",
        language=language,
    )


def _radio_for_row(panel, row: int) -> QRadioButton:
    return panel._tracks_table.cellWidget(row, 0).findChild(QRadioButton)


def _preview_cell(panel, row: int) -> PreviewStartCell:
    return panel._tracks_table.cellWidget(row, 3)


def test_tracks_table_adds_preview_start_column_and_activates_only_selected_row(panel):
    panel._input_duration = 123.4
    panel._input_streams = [
        _make_stream(index=1, audio_position=0, codec="aac"),
        _make_stream(index=2, audio_position=1, codec="mp3"),
    ]

    panel._refresh_tracks_table()

    assert panel._tracks_table.columnCount() == 7
    assert isinstance(_preview_cell(panel, 0), PreviewStartCell)
    assert isinstance(_preview_cell(panel, 1), PreviewStartCell)
    assert _preview_cell(panel, 0).duration_ms() == 123_400
    assert _preview_cell(panel, 1).duration_ms() == 123_400
    assert _preview_cell(panel, 0).value_ms() == 0
    assert _preview_cell(panel, 1).value_ms() == 0
    assert _preview_cell(panel, 0).is_active()
    assert not _preview_cell(panel, 1).is_active()


def test_combat_audio_file_selectors_enable_expected_drop_modes(panel):
    expected_media_extensions = {".mp4", ".mkv", ".mov", ".avi", ".aac", ".m4a", ".mp3", ".wav", ".flac"}

    assert panel._input_selector._drop_enabled
    assert panel._input_selector._drop_kind == "file"
    assert expected_media_extensions <= panel._input_selector._drop_file_filter

    assert panel._audio_dir_selector._drop_enabled
    assert panel._audio_dir_selector._drop_kind == "directory"

    assert panel._subtitle_selector._drop_enabled
    assert panel._subtitle_selector._drop_kind == "file"
    assert panel._subtitle_selector._drop_file_filter == {".srt", ".ass"}


def test_pic_seq_input_selector_accepts_directory_drop(qapp):
    class DummyRegistry:
        def get_best_hevc(self):
            return None

        def get_fallback(self):
            return "libx264"

    panel = PicSeqPanel(DummyRegistry())

    assert panel._input_selector._drop_enabled
    assert panel._input_selector._drop_kind == "directory"


def test_preview_start_state_follows_selected_track_and_refreshes_active_cell(panel):
    panel._input_duration = 90.0
    panel._input_streams = [
        _make_stream(index=1, audio_position=0, codec="aac"),
        _make_stream(index=2, audio_position=1, codec="mp3"),
    ]

    panel._refresh_tracks_table()

    first_cell = _preview_cell(panel, 0)
    second_cell = _preview_cell(panel, 1)

    first_cell._slider.setValue(17_000)

    assert panel._preview_start_ms == 17_000
    assert first_cell.value_ms() == 17_000

    _radio_for_row(panel, 1).click()

    assert panel._track_radio_group.checkedId() == 1
    assert not first_cell.is_active()
    assert second_cell.is_active()
    assert second_cell.duration_ms() == 90_000
    assert second_cell.value_ms() == 17_000


def test_refresh_tracks_table_preserves_nondefault_selection_when_still_available(panel):
    panel._input_duration = 60.0
    panel._input_streams = [
        _make_stream(index=1, audio_position=0, codec="aac"),
        _make_stream(index=2, audio_position=1, codec="mp3"),
    ]

    panel._refresh_tracks_table()
    _radio_for_row(panel, 1).click()

    panel._refresh_tracks_table()

    assert panel._track_radio_group.checkedId() == 1
    assert _radio_for_row(panel, 1).isChecked()
    assert not _radio_for_row(panel, 0).isChecked()


def test_reconcile_bg_order_after_drop_keeps_table_order(panel):
    class DummyItem:
        def __init__(self, path: str):
            self._path = path

        def data(self, role):
            return self._path

    class DummyTable:
        def __init__(self, paths: list[str]):
            self._paths = paths

        def rowCount(self):
            return len(self._paths)

        def item(self, row: int, column: int):
            if column != 1:
                return None
            return DummyItem(self._paths[row])

    panel._bg_files = [
        type("Bg", (), {"path": "/music/01.aac", "filename": "01.aac"})(),
        type("Bg", (), {"path": "/music/02.aac", "filename": "02.aac"})(),
        type("Bg", (), {"path": "/music/03.aac", "filename": "03.aac"})(),
    ]
    panel._bg_table = DummyTable(["/music/02.aac", "/music/03.aac", "/music/01.aac"])
    panel._refresh_bg_table = Mock()

    panel._reconcile_bg_order_after_drop()

    assert [item.path for item in panel._bg_files] == [
        "/music/02.aac",
        "/music/03.aac",
        "/music/01.aac",
    ]
    panel._refresh_bg_table.assert_called_once_with()


def test_reconcile_bg_order_after_drop_uses_visual_header_order(panel):
    class DummyItem:
        def __init__(self, path: str):
            self._path = path

        def data(self, role):
            return self._path

    class DummyHeader:
        def __init__(self, visual_to_logical: list[int]):
            self._visual_to_logical = visual_to_logical

        def logicalIndex(self, visual_index: int):
            return self._visual_to_logical[visual_index]

    class DummyTable:
        def __init__(self, paths: list[str], visual_to_logical: list[int]):
            self._paths = paths
            self._header = DummyHeader(visual_to_logical)

        def rowCount(self):
            return len(self._paths)

        def item(self, row: int, column: int):
            if column != 1:
                return None
            return DummyItem(self._paths[row])

        def verticalHeader(self):
            return self._header

    panel._bg_files = [
        type("Bg", (), {"path": "/music/01.aac", "filename": "01.aac"})(),
        type("Bg", (), {"path": "/music/02.aac", "filename": "02.aac"})(),
        type("Bg", (), {"path": "/music/03.aac", "filename": "03.aac"})(),
    ]
    panel._bg_table = DummyTable(
        ["/music/01.aac", "/music/02.aac", "/music/03.aac"],
        [1, 2, 0],
    )
    panel._refresh_bg_table = Mock()

    panel._reconcile_bg_order_after_drop()

    assert [item.path for item in panel._bg_files] == [
        "/music/02.aac",
        "/music/03.aac",
        "/music/01.aac",
    ]
    panel._refresh_bg_table.assert_called_once_with()


def test_tracks_table_shows_language_tag_or_und(panel):
    panel._input_duration = 30.0
    panel._input_streams = [
        _make_stream(index=1, audio_position=0, codec="aac", language="jpn"),
        _make_stream(index=2, audio_position=1, codec="ac3", language=None),
    ]

    panel._refresh_tracks_table()

    assert panel._tracks_table.horizontalHeaderItem(5).text() == "语言"
    assert panel._tracks_table.item(0, 5).text() == "jpn"
    assert panel._tracks_table.item(1, 5).text() == "und"


def test_secondary_group_stays_disabled_without_input_even_when_boxed_checked(panel):
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(False)
    panel._update_param_states()

    assert not panel._boxed_checkbox.isEnabled()
    assert not panel._boxed_checkbox.isChecked()
    assert not panel._secondary_group.isEnabled()

    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert not panel._boxed_checkbox.isEnabled()
    assert not panel._boxed_checkbox.isChecked()
    assert not panel._secondary_group.isEnabled()


def test_secondary_group_disables_when_input_path_is_cleared(panel, tmp_path):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    panel._input_selector._edit.setText(str(input_path))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert panel._boxed_checkbox.isEnabled()
    assert panel._secondary_group.isEnabled()

    panel._input_selector._edit.setText("")
    panel._update_param_states()

    assert not panel._boxed_checkbox.isEnabled()
    assert not panel._boxed_checkbox.isChecked()
    assert not panel._secondary_group.isEnabled()


def test_secondary_group_disables_when_input_path_is_missing(panel):
    panel._input_selector._edit.setText("/video/missing-main.mkv")
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert not panel._boxed_checkbox.isEnabled()
    assert not panel._boxed_checkbox.isChecked()
    assert not panel._secondary_group.isEnabled()


def test_secondary_group_enabled_only_for_boxed_video_input(panel, tmp_path):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    panel._input_selector._edit.setText(str(input_path))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert panel._boxed_checkbox.isEnabled()
    assert panel._boxed_checkbox.isChecked()
    assert panel._secondary_group.isEnabled()

    panel._is_pure_audio = True
    panel._update_param_states()

    assert not panel._boxed_checkbox.isEnabled()
    assert not panel._secondary_group.isEnabled()
    assert not panel._boxed_checkbox.isChecked()


def test_secondary_video_order_is_written_to_config_in_current_order(panel, tmp_path):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    panel._input_selector._edit.setText(str(input_path))
    panel._audio_dir_selector._edit.setText("/audio")
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._secondary_video_paths = [
        "/video/part2.mkv",
        "/video/part3.mkv",
    ]

    config = panel.build_config()

    assert config.secondary_video_paths == [
        "/video/part2.mkv",
        "/video/part3.mkv",
    ]


def test_secondary_video_config_clears_when_not_boxed_or_pure_audio(panel):
    panel._input_selector._edit.setText("/video/main.mkv")
    panel._audio_dir_selector._edit.setText("/audio")
    panel._secondary_video_paths = ["/video/part2.mkv"]

    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(False)

    assert panel.build_config().secondary_video_paths == []

    panel._is_pure_audio = True
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert panel.build_config().secondary_video_paths == []


def test_subtitle_selector_disabled_initially(panel):
    assert not panel._subtitle_selector.isEnabled()
    assert not panel._clear_subtitle_btn.isEnabled()


def test_default_mix_stays_enabled_after_selecting_video_with_audio(panel, tmp_path, monkeypatch):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    monkeypatch.setattr(combat_audio_panel.combat_audio, "is_pure_audio", lambda path: False)
    monkeypatch.setattr(combat_audio_panel.combat_audio, "probe_duration", lambda path: 12.0)
    monkeypatch.setattr(
        combat_audio_panel.combat_audio,
        "probe_audio_streams",
        lambda path: [_make_stream(index=1, audio_position=0, codec="aac")],
    )

    panel._audio_dir_selector._edit.setText(str(audio_dir))
    panel._input_selector.set_path(str(input_path))

    assert panel._mix_checkbox.isEnabled()
    assert panel._mix_checkbox.isChecked()
    assert panel.build_config().mix_enabled is True


def test_subtitle_selector_enabled_only_for_boxed_video_input(panel, tmp_path):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    panel._input_selector._edit.setText(str(input_path))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert panel._subtitle_selector.isEnabled()
    assert panel._clear_subtitle_btn.isEnabled()

    panel._boxed_checkbox.setChecked(False)
    panel._update_param_states()

    assert not panel._subtitle_selector.isEnabled()
    assert not panel._clear_subtitle_btn.isEnabled()

    panel._is_pure_audio = True
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()

    assert not panel._subtitle_selector.isEnabled()
    assert not panel._clear_subtitle_btn.isEnabled()


def test_subtitle_path_written_to_config_only_when_boxed_video(panel, tmp_path):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    subtitle_path = tmp_path / "caption.srt"
    subtitle_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")

    panel._input_selector._edit.setText(str(input_path))
    panel._audio_dir_selector._edit.setText("/audio")
    panel._subtitle_selector.set_path(str(subtitle_path))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)

    assert panel.build_config().subtitle_path == str(subtitle_path)

    panel._boxed_checkbox.setChecked(False)
    assert panel.build_config().subtitle_path is None

    panel._boxed_checkbox.setChecked(True)
    panel._is_pure_audio = True
    panel._update_param_states()
    assert panel.build_config().subtitle_path is None


def test_clear_subtitle_button_clears_subtitle_path(panel, tmp_path):
    subtitle_path = tmp_path / "caption.ass"
    subtitle_path.write_text("[Script Info]\nTitle: Test\n", encoding="utf-8")
    panel._subtitle_selector.set_path(str(subtitle_path))

    panel._clear_subtitle()

    assert panel._subtitle_selector.path() == ""


def test_set_mux_settings_values_are_included_in_config(panel):
    panel._input_selector._edit.setText("/video/main.mkv")
    panel._audio_dir_selector._edit.setText("/audio")

    panel.set_mux_settings(mkvmerge_path="/opt/bin/mkvmerge", mux_backend="mkvmerge")

    config = panel.build_config()

    assert config.mkvmerge_path == "/opt/bin/mkvmerge"
    assert config.mux_backend == "mkvmerge"


def test_secondary_video_move_remove_and_clear_helpers_update_list(panel):
    panel._secondary_video_paths = [
        "/video/part1.mkv",
        "/video/part2.mkv",
        "/video/part3.mkv",
    ]

    panel._move_secondary_video(2, -1)
    assert panel._secondary_video_paths == [
        "/video/part1.mkv",
        "/video/part3.mkv",
        "/video/part2.mkv",
    ]

    panel._move_secondary_video(0, -1)
    assert panel._secondary_video_paths == [
        "/video/part1.mkv",
        "/video/part3.mkv",
        "/video/part2.mkv",
    ]

    panel._remove_secondary_video(1)
    assert panel._secondary_video_paths == [
        "/video/part1.mkv",
        "/video/part2.mkv",
    ]

    panel._clear_secondary_videos()
    assert panel._secondary_video_paths == []


def test_secondary_video_drop_filters_and_appends_media_files(panel, tmp_path):
    first = tmp_path / "secondary-1.mkv"
    second = tmp_path / "secondary-2.MP4"
    audio = tmp_path / "bgm.mp3"
    ignored = tmp_path / "notes.txt"
    folder = tmp_path / "folder"
    first.write_bytes(b"")
    second.write_bytes(b"")
    audio.write_bytes(b"")
    ignored.write_text("not media")
    folder.mkdir()
    panel._secondary_video_paths = ["/existing.mkv"]

    panel._append_secondary_video_drop_paths([
        str(first),
        str(audio),
        str(ignored),
        str(folder),
        str(second),
    ])

    assert panel._secondary_video_paths == [
        "/existing.mkv",
        str(first),
        str(second),
    ]


def test_secondary_video_drop_keeps_list_when_no_media_files(panel, tmp_path):
    ignored = tmp_path / "notes.txt"
    ignored.write_text("not media")
    panel._secondary_video_paths = ["/existing.mkv"]

    panel._append_secondary_video_drop_paths([str(ignored)])

    assert panel._secondary_video_paths == ["/existing.mkv"]


def test_file_info_stays_above_scroll_limited_secondary_video_list(panel):
    upper_layout = panel.layout().itemAt(0).layout()
    left_layout = upper_layout.itemAt(0).layout()

    assert isinstance(panel._secondary_scroll, QScrollArea)
    assert panel._secondary_scroll.maximumHeight() > 0
    assert panel._secondary_scroll.maximumHeight() <= 180
    assert left_layout.indexOf(panel._info_label) < left_layout.indexOf(panel._secondary_group)


def test_voice_row_sits_between_input_and_audio_dir_and_info_is_single_line(panel):
    upper_layout = panel.layout().itemAt(0).layout()
    left_layout = upper_layout.itemAt(0).layout()

    voice_index = None
    for i in range(left_layout.count()):
        child = left_layout.itemAt(i).layout()
        if child is not None and child.indexOf(panel._voice_selector) >= 0:
            voice_index = i
            break
    assert voice_index is not None

    assert not panel._info_label.wordWrap()
    assert panel._info_label.height() <= 30
    assert not hasattr(panel, "_info_group")
    assert (
        left_layout.indexOf(panel._input_selector)
        < voice_index
        < left_layout.indexOf(panel._audio_dir_selector)
        < left_layout.indexOf(panel._info_label)
        < left_layout.indexOf(panel._secondary_group)
    )



def test_info_label_is_compact_single_line_summary(panel, tmp_path, monkeypatch):
    input_path = tmp_path / "episode.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    for name in ("a.aac", "b.aac"):
        (audio_dir / name).write_bytes(b"")

    monkeypatch.setattr(combat_audio_panel.combat_audio, "probe_duration", lambda path: 30.0)
    monkeypatch.setattr(
        combat_audio_panel.combat_audio,
        "probe_audio_streams",
        lambda path: [_make_stream(index=1, audio_position=0, codec="aac")],
    )

    assert panel._info_label.text() == "未选择文件"
    panel._input_selector.set_path(str(input_path))
    assert panel._info_label.text() == "MKV · 时长 00:30 · 音轨 1"
    assert "\n" not in panel._info_label.text()

    panel._audio_dir_selector.set_path(str(audio_dir))
    assert panel._info_label.text() == "MKV · 时长 00:30 · 音轨 1 · 背景音乐 2 个文件"
    assert "\n" not in panel._info_label.text()

    panel._input_selector.set_path("")
    assert panel._info_label.text() == "未选择文件"


def test_validate_boxed_video_reports_missing_secondary_video(panel, tmp_path, monkeypatch):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    audio_path = audio_dir / "song.aac"
    audio_path.write_bytes(b"")
    missing_secondary = tmp_path / "missing-secondary.mkv"

    panel._input_selector._edit.setText(str(input_path))
    panel._audio_dir_selector._edit.setText(str(audio_dir))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._secondary_video_paths = [str(missing_secondary)]
    panel._bg_files = [type("Bg", (), {"path": str(audio_path), "filename": "song.aac", "duration": 0.0})()]
    original_is_pure_audio = combat_audio_panel.combat_audio.is_pure_audio
    monkeypatch.setattr(
        combat_audio_panel.combat_audio,
        "is_pure_audio",
        lambda path: original_is_pure_audio(path) and path != str(input_path),
    )

    ok, count, err = panel.validate()

    assert not ok
    assert count == 0
    assert err == f"副视频不存在: {missing_secondary}"


def test_validate_boxed_video_reports_non_video_secondary(panel, tmp_path, monkeypatch):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    audio_path = audio_dir / "song.aac"
    audio_path.write_bytes(b"")
    secondary_path = tmp_path / "secondary.txt"
    secondary_path.write_text("not video")

    panel._input_selector._edit.setText(str(input_path))
    panel._audio_dir_selector._edit.setText(str(audio_dir))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._secondary_video_paths = [str(secondary_path)]
    panel._bg_files = [type("Bg", (), {"path": str(audio_path), "filename": "song.aac", "duration": 0.0})()]
    original_is_pure_audio = combat_audio_panel.combat_audio.is_pure_audio
    monkeypatch.setattr(
        combat_audio_panel.combat_audio,
        "is_pure_audio",
        lambda path: original_is_pure_audio(path) and path != str(input_path),
    )
    monkeypatch.setattr(combat_audio_panel.combat_audio, "has_video_stream", lambda path: False)

    ok, count, err = panel.validate()

    assert not ok
    assert count == 0
    assert err == f"副视频不是视频文件: {secondary_path}"


def test_validate_boxed_video_counts_mkv_outputs(panel, tmp_path, monkeypatch):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    audio_path = audio_dir / "song.aac"
    audio_path.write_bytes(b"")
    secondaries = [tmp_path / "secondary-1.mkv", tmp_path / "secondary-2.mkv"]
    for path in secondaries:
        path.write_bytes(b"")

    panel._input_selector._edit.setText(str(input_path))
    panel._audio_dir_selector._edit.setText(str(audio_dir))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(True)
    panel._secondary_video_paths = [str(path) for path in secondaries]
    panel._bg_files = [type("Bg", (), {"path": str(audio_path), "filename": "song.aac", "duration": 0.0})()]
    original_is_pure_audio = combat_audio_panel.combat_audio.is_pure_audio
    monkeypatch.setattr(
        combat_audio_panel.combat_audio,
        "is_pure_audio",
        lambda path: original_is_pure_audio(path) and path != str(input_path),
    )
    monkeypatch.setattr(combat_audio_panel.combat_audio, "has_video_stream", lambda path: True)

    ok, count, err = panel.validate()

    assert ok
    assert count == 3
    assert err is None


def test_validate_non_boxed_uses_audio_count(panel, tmp_path):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    audio_paths = [audio_dir / "song-1.aac", audio_dir / "song-2.aac"]
    for path in audio_paths:
        path.write_bytes(b"")

    panel._input_selector._edit.setText(str(input_path))
    panel._audio_dir_selector._edit.setText(str(audio_dir))
    panel._is_pure_audio = False
    panel._boxed_checkbox.setChecked(False)
    panel._bg_files = [
        type("Bg", (), {"path": str(path), "filename": path.name, "duration": 0.0})()
        for path in audio_paths
    ]

    ok, count, err = panel.validate()

    assert ok
    assert count == 2
    assert err is None

def test_thread_spin_defaults_to_cpu_based_default(panel):
    assert panel._thread_spin.value() == combat_audio_panel.default_thread_count()


def test_audio_dir_duration_probing_runs_in_background_and_updates_rows(panel, tmp_path, monkeypatch, qapp):
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    for name in ("song-1.aac", "song-2.aac"):
        (audio_dir / name).write_bytes(b"")

    main_thread = threading.main_thread()
    calls = []

    def slow_probe(path):
        calls.append(threading.current_thread() is main_thread)
        time.sleep(0.15)
        return 75.0 if path.endswith("song-1.aac") else 42.0

    monkeypatch.setattr(combat_audio_panel.combat_audio, "probe_duration", slow_probe)

    started = time.perf_counter()
    panel._audio_dir_selector.set_path(str(audio_dir))
    elapsed = time.perf_counter() - started

    # 选目录立即返回，时长先占位
    assert elapsed < 0.15
    assert panel._bg_table.item(0, 2).text() == "00:00"

    deadline = time.time() + 5
    texts = []
    while time.time() < deadline:
        qapp.processEvents()
        texts = [panel._bg_table.item(r, 2).text() for r in range(panel._bg_table.rowCount())]
        if texts == ["01:15", "00:42"]:
            break
        time.sleep(0.01)

    assert texts == ["01:15", "00:42"]
    assert [info.duration for info in panel._bg_files] == [75.0, 42.0]
    assert calls and all(is_main_thread is False for is_main_thread in calls)


def test_stale_bg_duration_results_are_ignored_after_dir_change(panel, monkeypatch):
    panel._bg_probe_generation = 5
    panel._bg_files = [type("Bg", (), {"path": "/music/a.aac", "filename": "a.aac", "duration": 0.0})()]
    panel._refresh_bg_table()

    panel._on_bg_duration_probed(4, "/music/a.aac", 99.0)

    assert panel._bg_files[0].duration == 0.0
    assert panel._bg_table.item(0, 2).text() == "00:00"

def test_voice_selector_disabled_initially_and_enabled_for_valid_input_even_boxed(panel, tmp_path):
    assert not panel._voice_selector.isEnabled()

    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    voice_path = tmp_path / "voice.aac"
    voice_path.write_bytes(b"")

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    panel._input_selector.set_path(str(input_path))
    panel._audio_dir_selector.set_path(str(audio_dir))
    assert panel._voice_selector.isEnabled()

    panel._voice_selector.set_path(str(voice_path))
    cfg = panel.build_config()
    assert cfg.voice_path == str(voice_path)

    # 视频输入勾选封装 MKV 后语音仍可用：混好的音轨会和原视频一起封装进 MKV
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()
    assert panel._voice_selector.isEnabled()
    assert panel._clear_voice_btn.isEnabled()
    assert panel.build_config().voice_path == str(voice_path)

    panel._boxed_checkbox.setChecked(False)
    panel._update_param_states()
    assert panel._voice_selector.isEnabled()
    assert panel.build_config().voice_path == str(voice_path)


def test_validate_counts_bgm_times_voice_segments(panel, tmp_path, monkeypatch):
    input_path = tmp_path / "main.mkv"
    input_path.write_bytes(b"")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    for name in ("a.aac", "b.aac"):
        (audio_dir / name).write_bytes(b"")
    voice_path = tmp_path / "voice.aac"
    voice_path.write_bytes(b"")

    def fake_probe(path):
        if path == str(input_path):
            return 20.0
        if path == str(voice_path):
            return 45.0  # 20 + 20 + 余 5（< 12）→ 2 段
        return 20.0

    monkeypatch.setattr(combat_audio_panel.combat_audio, "probe_duration", fake_probe)

    panel._input_selector.set_path(str(input_path))
    panel._audio_dir_selector.set_path(str(audio_dir))
    panel._voice_selector.set_path(str(voice_path))

    ok, count, err = panel.validate()
    assert ok is True
    assert err is None
    assert count == 4

    panel._voice_selector.set_path("")
    ok, count, err = panel.validate()
    assert ok is True
    assert count == 2

def _select_input_with_probes(panel, monkeypatch, path):
    monkeypatch.setattr(combat_audio_panel.combat_audio, "probe_duration", lambda p: 30.0)
    monkeypatch.setattr(
        combat_audio_panel.combat_audio,
        "probe_audio_streams",
        lambda p: [_make_stream(index=1, audio_position=0, codec="aac")],
    )
    panel._input_selector.set_path(str(path))


def test_selecting_input_video_autofills_same_name_srt_subtitle(panel, tmp_path, monkeypatch):
    video = tmp_path / "1111.mp4"
    video.write_bytes(b"")
    subtitle = tmp_path / "1111.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    _select_input_with_probes(panel, monkeypatch, video)
    panel._audio_dir_selector.set_path(str(audio_dir))

    assert panel._subtitle_selector.path() == str(subtitle)
    panel._boxed_checkbox.setChecked(True)
    panel._update_param_states()
    assert panel.build_config().subtitle_path == str(subtitle)


def test_autofill_prefers_srt_when_both_srt_and_ass_exist(panel, tmp_path, monkeypatch):
    video = tmp_path / "clip.mkv"
    video.write_bytes(b"")
    srt = tmp_path / "clip.srt"
    srt.write_text("1\n", encoding="utf-8")
    (tmp_path / "clip.ass").write_text("[Script Info]\n", encoding="utf-8")

    _select_input_with_probes(panel, monkeypatch, video)

    assert panel._subtitle_selector.path() == str(srt)


def test_autofill_uses_ass_when_only_ass_exists(panel, tmp_path, monkeypatch):
    video = tmp_path / "clip.mkv"
    video.write_bytes(b"")
    ass = tmp_path / "clip.ass"
    ass.write_text("[Script Info]\n", encoding="utf-8")

    _select_input_with_probes(panel, monkeypatch, video)

    assert panel._subtitle_selector.path() == str(ass)


def test_autofill_is_case_insensitive_for_subtitle_extension(panel, tmp_path, monkeypatch):
    video = tmp_path / "Clip.mkv"
    video.write_bytes(b"")
    subtitle = tmp_path / "clip.SRT"
    subtitle.write_text("1\n", encoding="utf-8")

    _select_input_with_probes(panel, monkeypatch, video)

    assert panel._subtitle_selector.path() == str(subtitle)


def test_autofill_clears_stale_subtitle_when_new_input_has_no_subtitle(panel, tmp_path, monkeypatch):
    first = tmp_path / "1111.mkv"
    first.write_bytes(b"")
    (tmp_path / "1111.srt").write_text("1\n", encoding="utf-8")
    second = tmp_path / "2222.mkv"
    second.write_bytes(b"")

    _select_input_with_probes(panel, monkeypatch, first)
    assert panel._subtitle_selector.path() != ""

    _select_input_with_probes(panel, monkeypatch, second)
    assert panel._subtitle_selector.path() == ""

    panel._input_selector.set_path("")
    assert panel._subtitle_selector.path() == ""


def test_pure_audio_input_does_not_autofill_subtitle(panel, tmp_path, monkeypatch):
    audio = tmp_path / "voice.m4a"
    audio.write_bytes(b"")
    (tmp_path / "voice.srt").write_text("1\n", encoding="utf-8")

    _select_input_with_probes(panel, monkeypatch, audio)

    assert panel._subtitle_selector.path() == ""

