import math
import os

import pytest

from src.core.config import CombatAudioConfig, TaskType
from src.core.processors import combat_audio
from src.core.processors.combat_audio import (
    VOICE_BGM_LEVEL_LUFS,
    VOICE_LEVEL_LUFS,
    MixTrack,
    VoiceSegment,
    build_fused_multi_mix_command,
    plan_voice_segments,
)
from src.worker.ffmpeg_worker import FFmpegWorker


class TestPlanVoiceSegments:
    def test_short_voice_loops_whole_file_to_fill_target(self):
        segs = plan_voice_segments(60.0, 120.0)
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, True)]

    def test_equal_length_single_segment(self):
        segs = plan_voice_segments(120.0, 120.0)
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, True)]

    def test_long_voice_full_chunks_then_loop_when_remainder_is_large_enough(self):
        # 200 s / 120 s：完整段 0-120，余 80 s >= 72 s（60%）→ 尾段循环铺满
        segs = plan_voice_segments(200.0, 120.0)
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, False), (120.0, True)]

    def test_long_voice_drops_small_remainder(self):
        # 130 s / 120 s：余 10 s < 72 s → 丢弃，只出 1 段
        segs = plan_voice_segments(130.0, 120.0)
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, False)]

    def test_remainder_just_below_and_at_threshold(self):
        assert len(plan_voice_segments(120.0 + 71.0, 120.0)) == 1
        assert len(plan_voice_segments(120.0 + 72.0, 120.0)) == 2

    def test_exact_multiple_has_no_tail(self):
        segs = plan_voice_segments(240.0, 120.0)
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, False), (120.0, False)]

    def test_exact_multiple_plus_tiny_residue_ignored(self):
        segs = plan_voice_segments(240.0005, 120.0)
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, False), (120.0, False)]

    def test_zero_or_negative_durations_return_empty(self):
        assert plan_voice_segments(0.0, 120.0) == []
        assert plan_voice_segments(60.0, 0.0) == []


class TestBuildFusedMultiMixCommand:
    def _tracks(self):
        return [
            MixTrack("/base.m4a", "base", -19.44, -22.0),
            MixTrack("/bgm.aac", "bgm", VOICE_BGM_LEVEL_LUFS, -18.0, stream_loop=True),
            MixTrack("/voice.aac", "voice", VOICE_LEVEL_LUFS, -30.0, start_seconds=120.0),
        ]

    def test_inputs_flags_and_filter_graph(self):
        cmd = build_fused_multi_mix_command(self._tracks(), "/out/x.m4a", duration=120.0)
        assert cmd[:3] == ["ffmpeg", "-y", "-hide_banner"]
        # 第二路（bgm）循环，第三路（voice）带 -ss 120
        assert cmd[cmd.index("-stream_loop") + 1] == "-1"
        ss_index = cmd.index("-ss")
        assert cmd[ss_index + 1] == "120.000"
        assert cmd[ss_index + 2] == "-i"
        assert cmd[ss_index + 3] == "/voice.aac"
        assert cmd.count("-i") == 3
        graph = cmd[cmd.index("-filter_complex") + 1]
        assert "[0:a]asetpts=PTS-STARTPTS,volume=2.56dB[t0]" in graph
        assert "[1:a]asetpts=PTS-STARTPTS,volume=-7.00dB[t1]" in graph
        assert "[2:a]asetpts=PTS-STARTPTS,volume=15.00dB[t2]" in graph
        assert "amix=inputs=3:duration=first:dropout_transition=1:normalize=0" in graph
        assert "alimiter=limit=-1dB:level=disabled[a]" in graph
        assert cmd[cmd.index("-map") + 1] == "[a]"
        assert cmd[cmd.index("-t") + 1] == "120.0"
        assert cmd[-3:] == ["-f", "ipod", "/out/x.m4a"]

    def test_final_gain_brings_mix_back_to_target(self):
        tracks = [
            MixTrack("/base.m4a", "base", VOICE_LEVEL_LUFS, -15.0),
            MixTrack("/bgm.aac", "bgm", VOICE_BGM_LEVEL_LUFS, -25.0),
            MixTrack("/voice.aac", "voice", VOICE_LEVEL_LUFS, -15.0),
        ]
        graph = build_fused_multi_mix_command(tracks, "/out/x.m4a", duration=10.0)[
            build_fused_multi_mix_command(tracks, "/out/x.m4a", duration=10.0).index("-filter_complex") + 1
        ]
        power = 10 ** (-15 / 10) + 10 ** (-25 / 10) + 10 ** (-15 / 10)
        expected_mixed = 10 * math.log10(power)
        expected_final = combat_audio.LOUDNESS_TARGET_LUFS - expected_mixed
        assert f"volume={expected_final:.2f}dB" in graph

    def test_two_tracks_without_base_supported(self):
        tracks = self._tracks()[1:]
        cmd = build_fused_multi_mix_command(tracks, "/out/x.m4a", duration=60.0)
        graph = cmd[cmd.index("-filter_complex") + 1]
        assert "amix=inputs=2" in graph
        assert cmd.count("-i") == 2

    def test_rejects_invalid_arguments(self):
        with pytest.raises(ValueError):
            build_fused_multi_mix_command([], "/out/x.m4a", duration=10.0)
        with pytest.raises(ValueError):
            build_fused_multi_mix_command(self._tracks(), "/out/x.m4a", duration=0.0)


class TestValidateVoiceFile:
    def _config(self, tmp_path, **overrides):
        voice = tmp_path / "voice.aac"
        voice.write_bytes(b"")
        kwargs = dict(input_path=str(tmp_path), audio_dir=str(tmp_path), voice_path=str(voice))
        kwargs.update(overrides)
        return CombatAudioConfig(**kwargs)

    def test_accepts_existing_pure_audio_voice(self, tmp_path):
        cfg = self._config(tmp_path)
        assert combat_audio.validate_voice_file(cfg, is_audio=False) == (True, None)

    def test_rejects_missing_voice(self, tmp_path):
        cfg = self._config(tmp_path, voice_path=str(tmp_path / "missing.aac"))
        ok, err = combat_audio.validate_voice_file(cfg, is_audio=False)
        assert ok is False and "语音音频不存在" in err

    def test_rejects_non_pure_audio_voice(self, tmp_path):
        video = tmp_path / "voice.mp4"
        video.write_bytes(b"")
        cfg = self._config(tmp_path, voice_path=str(video))
        ok, err = combat_audio.validate_voice_file(cfg, is_audio=False)
        assert ok is False and "格式不支持" in err

    def test_accepts_voice_with_boxed_mkv(self, tmp_path):
        cfg = self._config(tmp_path, boxed=True)
        assert combat_audio.validate_voice_file(cfg, is_audio=False) == (True, None)


class _WorkerCase:
    """构造一个只走 pipeline 编排、不启动真实 ffmpeg 的 worker。"""

    def build(self, monkeypatch, tmp_path, *, mix_enabled=False, boxed=False,
              base_duration=120.0, voice_duration=200.0, bgm_durations=None):
        worker = FFmpegWorker(TaskType.COMBAT_AUDIO, {}, encoder_registry=None)
        self.errors, self.finished = [], []
        self.exec_calls, self.parallel = [], {}
        worker.error.connect(self.errors.append)
        worker.finished.connect(self.finished.append)
        bgm_durations = bgm_durations or {"A.aac": 90.0, "B.aac": 150.0}
        voice = tmp_path / "voice.aac"
        voice.write_bytes(b"")
        input_path = tmp_path / "in.mkv"
        input_path.write_bytes(b"")

        def fake_probe(path):
            if path == str(input_path):
                return base_duration
            if path == str(voice):
                return voice_duration
            return bgm_durations.get(os.path.basename(path), 90.0)

        monkeypatch.setattr(combat_audio, "probe_duration", fake_probe)
        monkeypatch.setattr(combat_audio, "probe_audio_streams", lambda path: [object()])
        monkeypatch.setattr(combat_audio, "measure_integrated_loudness", lambda path: -20.0)
        monkeypatch.setattr(combat_audio, "build_extract_command", lambda *a, **k: ["ffmpeg", "extract"])
        monkeypatch.setattr(combat_audio, "build_slice_command", lambda src, start, out: ["ffmpeg", "slice", src, out])
        test = self
        monkeypatch.setattr(FFmpegWorker, "_exec_ffmpeg", lambda self, cmd, **kw: test.exec_calls.append(cmd) or True)

        def fake_parallel(self, config, items, display_names, phase_index, phase_total, ctx, out_dir, phase_name, func):
            test.parallel = {"jobs": items, "names": list(display_names), "ctx": ctx, "desc": phase_name}
            return list(ctx["output_paths"])

        monkeypatch.setattr(FFmpegWorker, "_parallel_phase", fake_parallel)
        config = CombatAudioConfig(
            input_path=str(input_path), audio_dir=str(tmp_path), output_dir=str(tmp_path / "out"),
            mix_enabled=mix_enabled, boxed=boxed, thread_count=2, voice_path=str(voice),
            audio_order=list(bgm_durations),
        )
        worker._combat_audio_pipeline(config, False, list(bgm_durations), len(bgm_durations), str(tmp_path))
        return worker


class TestVoicePipeline:
    def test_long_voice_splits_and_pairs_with_each_bgm(self, monkeypatch, tmp_path):
        case = _WorkerCase()
        case.build(monkeypatch, tmp_path, mix_enabled=True, base_duration=120.0, voice_duration=200.0)
        assert case.errors == []
        jobs = case.parallel["jobs"]
        assert [(j["bgm"], j["stem"]) for j in jobs] == [
            ("A.aac", "A_v01.aac"), ("A.aac", "A_v02.aac"),
            ("B.aac", "B_v01.aac"), ("B.aac", "B_v02.aac"),
        ]
        assert case.parallel["names"] == ["A.aac 语音1", "A.aac 语音2", "B.aac 语音1", "B.aac 语音2"]
        segs = [j["segment"] for j in jobs if j["bgm"] == "A.aac"]
        assert [(s.start_seconds, s.loop) for s in segs] == [(0.0, False), (120.0, True)]
        ctx = case.parallel["ctx"]
        assert ctx["voice"] is True and ctx["voice_lufs"] == -20.0 and ctx["mix"] is True
        assert ctx["voice_tail_path"] and ctx["voice_tail_path"].endswith("voice_tail.m4a")
        assert any("slice" in cmd for cmd in case.exec_calls)
        assert [os.path.basename(p) for p in ctx["output_paths"]] == [
            "01_A_v01_mixed.m4a", "02_A_v02_mixed.m4a", "03_B_v01_mixed.m4a", "04_B_v02_mixed.m4a",
        ]
        assert case.parallel["desc"] == "混音导出"

    def test_small_remainder_is_discarded(self, monkeypatch, tmp_path):
        case = _WorkerCase()
        case.build(monkeypatch, tmp_path, base_duration=120.0, voice_duration=130.0)
        assert [j["stem"] for j in case.parallel["jobs"]] == ["A_v01.aac", "B_v01.aac"]
        ctx = case.parallel["ctx"]
        assert ctx["voice_tail_path"] is None
        assert not any("slice" in cmd for cmd in case.exec_calls)

    def test_short_voice_loops_without_slice(self, monkeypatch, tmp_path):
        case = _WorkerCase()
        case.build(monkeypatch, tmp_path, base_duration=120.0, voice_duration=45.0)
        jobs = case.parallel["jobs"]
        assert len(jobs) == 2
        assert all(j["segment"].loop and j["segment"].start_seconds == 0.0 for j in jobs)
        assert case.parallel["ctx"]["voice_tail_path"] is None

    def test_voice_mixes_even_when_original_audio_mix_disabled(self, monkeypatch, tmp_path):
        case = _WorkerCase()
        case.build(monkeypatch, tmp_path, mix_enabled=False, base_duration=120.0, voice_duration=45.0)
        assert case.errors == []
        ctx = case.parallel["ctx"]
        assert ctx["mix"] is False
        assert ctx["voice"] is True
        assert case.parallel["desc"] == "混音导出"
        assert [os.path.basename(p) for p in ctx["output_paths"]] == ["01_A_v01_mixed.m4a", "02_B_v01_mixed.m4a"]

    def test_boxed_mode_with_voice_mixes_then_muxes_into_mkv(self, monkeypatch, tmp_path):
        case = _WorkerCase()
        case.build(monkeypatch, tmp_path, mix_enabled=True, boxed=True)
        assert case.errors == []
        ctx = case.parallel["ctx"]
        assert ctx["voice"] is True and ctx["mix"] is True
        outputs = ctx["output_paths"]
        assert [os.path.basename(p) for p in outputs] == [
            "final_00.m4a", "final_01.m4a", "final_02.m4a", "final_03.m4a",
        ]
        # 封装阶段把所有混好的音轨和原视频合并进 MKV
        mux_cmds = [cmd for cmd in case.exec_calls if cmd[0] == "ffmpeg" and any(str(a).endswith(".mkv") for a in cmd)]
        assert len(mux_cmds) == 1
        for out in outputs:
            assert any(out in str(a) for a in mux_cmds[0])
        assert len(case.finished) == 1 and case.finished[0].endswith(".mkv")


class TestFusedOneVoiceTracks:
    def _run(self, monkeypatch, tmp_path, *, mix, segment, voice_tail=None, volume=0.6):
        worker = FFmpegWorker(TaskType.COMBAT_AUDIO, {}, encoder_registry=None)
        captured = {}
        monkeypatch.setattr(combat_audio, "probe_duration", lambda path: 90.0)
        monkeypatch.setattr(combat_audio, "measure_integrated_loudness", lambda path: -18.0)

        def fake_build(tracks, output_path, *, duration, target_lufs=None):
            captured["tracks"] = tracks
            captured["duration"] = duration
            captured["output"] = output_path
            captured["target_lufs"] = target_lufs
            return ["ffmpeg", "triple"]

        monkeypatch.setattr(combat_audio, "build_fused_multi_mix_command", fake_build)

        def fake_run(self, cmd, *, progress_total=None, progress_desc="处理中", progress_callback=None, track_main_process=True, detail_out=None):
            captured["progress_total"] = progress_total
            return True

        monkeypatch.setattr(FFmpegWorker, "_run_ffmpeg_process", fake_run)
        ctx = {
            "base_audio": "/base.m4a",
            "base_duration": 120.0,
            "base_lufs": -22.0,
            "mix": mix,
            "volume": volume,
            "loop_short_audio": True,
            "output_paths": ["/out/01_A_v01_mixed.m4a"],
            "voice": True,
            "voice_path": "/voice.aac",
            "voice_lufs": -20.0,
            "voice_tail_path": voice_tail,
        }
        job = {"bgm": "A.aac", "segment": segment, "display": "A.aac 语音1", "stem": "A_v01.aac"}
        output = worker._fused_one(
            config=type("Cfg", (), {"audio_dir": str(tmp_path)})(),
            job=job, idx=0, ctx=ctx, out_dir="/out",
        )
        assert output == "/out/01_A_v01_mixed.m4a"
        assert captured["duration"] == 120.0
        return captured["tracks"], captured

    def test_three_tracks_balanced_with_voice_loudest(self, monkeypatch, tmp_path):
        tracks, captured = self._run(
            monkeypatch, tmp_path, mix=True, segment=VoiceSegment(0.0, False, 120.0),
        )
        assert [t.label for t in tracks] == ["base", "bgm", "voice"]
        assert tracks[0].target_lufs == pytest.approx(VOICE_LEVEL_LUFS + 20 * math.log10(0.6))
        assert tracks[1].target_lufs == VOICE_BGM_LEVEL_LUFS
        assert tracks[2].target_lufs == VOICE_LEVEL_LUFS
        # 语音最响，其次原音（volume=0.6 → 比语音低 4.4 dB），背景音乐最低（低 10 dB）
        assert tracks[2].target_lufs > tracks[0].target_lufs > tracks[1].target_lufs
        assert tracks[1].stream_loop is True   # 90 s < 120 s 目标 → 背景音乐循环
        assert tracks[2].stream_loop is False and tracks[2].start_seconds == 0.0
        assert captured["progress_total"] == 120.0

    def test_without_original_audio_bgm_is_first_reference_track(self, monkeypatch, tmp_path):
        tracks, _ = self._run(
            monkeypatch, tmp_path, mix=False, segment=VoiceSegment(0.0, True, 120.0),
        )
        assert [t.label for t in tracks] == ["bgm", "voice"]
        assert tracks[1].stream_loop is True and tracks[1].path == "/voice.aac"

    def test_remainder_loop_uses_sliced_tail_file(self, monkeypatch, tmp_path):
        tracks, _ = self._run(
            monkeypatch, tmp_path, mix=True,
            segment=VoiceSegment(120.0, True, 120.0), voice_tail="/tmp/voice_tail.m4a",
        )
        voice_track = tracks[2]
        assert voice_track.path == "/tmp/voice_tail.m4a"
        assert voice_track.stream_loop is True
        assert voice_track.start_seconds == 0.0

    def test_full_chunk_segment_seeks_into_voice(self, monkeypatch, tmp_path):
        tracks, _ = self._run(
            monkeypatch, tmp_path, mix=True, segment=VoiceSegment(120.0, False, 120.0),
        )
        voice_track = tracks[2]
        assert voice_track.path == "/voice.aac"
        assert voice_track.stream_loop is False
        assert voice_track.start_seconds == 120.0
