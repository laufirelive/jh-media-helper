import pytest

from src.core.processors import combat_audio


class TestStaticGain:
    def test_gain_moves_lufs_to_target(self):
        assert combat_audio.static_gain_db(-24.0) == pytest.approx(10.0)

    def test_gain_is_clamped(self):
        assert combat_audio.static_gain_db(-90.0) == combat_audio.MAX_STATIC_GAIN_DB
        assert combat_audio.static_gain_db(20.0) == -combat_audio.MAX_STATIC_GAIN_DB

    def test_none_is_treated_as_silence(self):
        assert combat_audio.static_gain_db(None) == combat_audio.MAX_STATIC_GAIN_DB


class TestBuildFusedMixCommand:
    def _cmd(self, **overrides):
        kwargs = dict(
            duration=100.0,
            volume=0.6,
            base_lufs=-14.0,
            bg_lufs=-14.0,
            bg_duration=150.0,
            loop_short_audio=True,
        )
        kwargs.update(overrides)
        return combat_audio.build_fused_mix_command(
            "/audio/base.m4a", "/audio/bg.aac", "/out/x.aac", **kwargs
        )

    @staticmethod
    def _filter(cmd):
        return cmd[cmd.index("-filter_complex") + 1]

    def test_input_order_mapping_and_output_format(self):
        cmd = self._cmd()
        first_input = cmd.index("-i")
        assert cmd[first_input + 1] == "/audio/bg.aac"
        assert cmd[cmd.index("-i", first_input + 1) + 1] == "/audio/base.m4a"
        assert cmd[cmd.index("-map") + 1] == "[a]"
        assert cmd[-3:] == ["-f", "ipod", "/out/x.aac"]
        assert cmd[cmd.index("-t") + 1] == "100.0"
        assert "-stream_loop" not in cmd

    def test_loops_short_bgm(self):
        cmd = self._cmd(bg_duration=30.0)
        assert cmd[:3] == ["ffmpeg", "-y", "-hide_banner"]
        assert cmd[cmd.index("-stream_loop") + 1] == "-1"

    def test_no_loop_when_loop_disabled(self):
        cmd = self._cmd(bg_duration=30.0, loop_short_audio=False)
        assert "-stream_loop" not in cmd

    def test_uses_static_gain_and_limiter_instead_of_loudnorm(self):
        fc = self._filter(self._cmd(base_lufs=-22.0, bg_lufs=-18.0))
        assert "loudnorm" not in fc
        assert "[1:a]asetpts=PTS-STARTPTS,volume=8.00dB[m]" in fc
        assert "[0:a]asetpts=PTS-STARTPTS,volume=4.00dB[b]" in fc
        assert "amix=inputs=2:duration=first:dropout_transition=1:weights=0.6 1:normalize=0" in fc
        assert "alimiter=limit=-1dB:level=disabled" in fc
        assert fc.endswith("[a]")
        # 两路拉平后补增益仍为 -7.36 dB（不因源电平不同而漂移）
        assert "volume=-7.36dB" in fc

    def test_final_gain_compensates_mix_level(self):
        # 两路都归一到 -14 后，0.6/1 权重混合再 volume=2 → 需补 -7.36 dB 回到 -14
        fc = self._filter(self._cmd())
        assert "volume=-7.36dB" in fc

    def test_missing_measurements_do_not_crash(self):
        fc = self._filter(self._cmd(base_lufs=None, bg_lufs=None))
        assert "volume=30.00dB[m]" in fc
        assert "volume=30.00dB[b]" in fc

    def test_rejects_non_positive_duration(self):
        with pytest.raises(ValueError):
            self._cmd(duration=0.0)


class TestBuildFusedAdjustCommand:
    def test_loops_short_bgm_and_exports_m4a(self):
        cmd = combat_audio.build_fused_adjust_command(
            "/a/bg.aac", "/o/x.aac", duration=100.0, bg_duration=40.0
        )
        assert cmd[cmd.index("-stream_loop") + 1] == "-1"
        assert cmd[cmd.index("-t") + 1] == "100.0"
        assert "-vn" in cmd
        assert cmd[-3:] == ["-f", "ipod", "/o/x.aac"]
        assert "-filter_complex" not in cmd
        assert "-y" in cmd and "-hide_banner" in cmd and "-nostats" in cmd

    def test_trims_long_bgm_without_loop(self):
        cmd = combat_audio.build_fused_adjust_command(
            "/a/bg.aac", "/o/x.aac", duration=100.0, bg_duration=150.0
        )
        assert "-stream_loop" not in cmd
        assert cmd[cmd.index("-t") + 1] == "100.0"

    def test_trim_only_mode_outputs_bgm_length(self):
        cmd = combat_audio.build_fused_adjust_command(
            "/a/bg.aac", "/o/x.aac", duration=100.0, bg_duration=40.0, loop_short_audio=False
        )
        assert "-stream_loop" not in cmd
        assert cmd[cmd.index("-t") + 1] == "40.0"

    def test_rejects_non_positive_duration(self):
        with pytest.raises(ValueError):
            combat_audio.build_fused_adjust_command(
                "/a/bg.aac", "/o/x.aac", duration=0.0, bg_duration=10.0
            )


class TestMeasureIntegratedLoudness:
    EBUR128_SUMMARY = (
        "Stream mapping:\n"
        "[Parsed_ebur128_0 @ 0x1] Summary:\n\n"
        "  Integrated loudness:\n"
        "    I:         -22.0 LUFS\n"
        "    Threshold: -32.4 LUFS\n"
    )

    def test_parses_ebur128_summary(self, monkeypatch):
        calls = {}

        class Result:
            stderr = self.EBUR128_SUMMARY

        def fake_run(cmd, **kwargs):
            calls["cmd"] = cmd
            calls["kwargs"] = kwargs
            return Result()

        monkeypatch.setattr("src.core.processors.combat_audio.subprocess.run", fake_run)

        assert combat_audio.measure_integrated_loudness("/a/b.wav") == pytest.approx(-22.0)
        assert "ebur128=framelog=quiet" in calls["cmd"]
        assert calls["kwargs"]["creationflags"] == combat_audio.CREATE_NO_WINDOW

    def test_returns_none_when_unparsed(self, monkeypatch):
        class Result:
            stderr = "no summary here"

        monkeypatch.setattr("src.core.processors.combat_audio.subprocess.run", lambda cmd, **kwargs: Result())
        assert combat_audio.measure_integrated_loudness("/a/b.wav") is None

    def test_returns_none_on_failure(self, monkeypatch):
        def fake_run(*args, **kwargs):
            raise OSError("boom")

        monkeypatch.setattr("src.core.processors.combat_audio.subprocess.run", fake_run)
        assert combat_audio.measure_integrated_loudness("/a/b.wav") is None
