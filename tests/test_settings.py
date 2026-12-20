"""Fast checks of settings helpers (no video needed)."""

import random

from spoofer.encoder import (
    build_ffmpeg_command,
    generate_batch_configs,
    parse_float,
    parse_int,
    resolve_target_dimensions,
    sanitize_filename,
)
from spoofer.media import hdr_kind

VIDEO = {
    "has_audio": True, "duration": 6.0, "video_duration": 6.0, "audio_duration": 6.0,
    "width": 1080, "height": 1920, "sample_rate": 48000, "video_codec": "h264",
    "audio_codec": "aac", "pix_fmt": "yuv420p", "bit_rate": 0,
    "color_transfer": "bt709", "color_primaries": "bt709", "audio_channels": 2,
}


def test_parse_helpers_clamp_and_default():
    assert parse_int("50", 10, 0, 20) == 20
    assert parse_int("abc", 7, 0, 20) == 7
    assert parse_float("-5", 1.0, 0.0, 2.0) == 0.0
    assert parse_float(None, 1.5, 0.0, 2.0) == 1.5


def test_target_dimensions():
    assert resolve_target_dimensions(1081, 1921, "keep") == (1080, 1920)
    assert resolve_target_dimensions(2160, 3840, "1080p") == (1080, 1920)
    assert resolve_target_dimensions(3840, 2160, "720p") == (1280, 720)


def test_sanitize_filename_blocks_paths():
    name = sanitize_filename("../../etc/passwd", ".mp4")
    assert "/" not in name and ".." not in name


def test_batch_configs_count_and_mirrors():
    random.seed(1)
    cfgs = generate_batch_configs({"device_preset": "iphone16pro"}, 6, 2, "balanced")
    assert len(cfgs) == 6
    assert sum(1 for c in cfgs if c.get("hflip") == "on") == 2
    random.seed(2)
    assert len(generate_batch_configs({}, 50, 0, "crisp")) == 10  # capped at 10


def test_hdr_detection():
    assert hdr_kind({"color_transfer": "arib-std-b67"}) == "HLG"
    assert hdr_kind({"color_transfer": "smpte2084"}) == "PQ"
    assert hdr_kind({"color_transfer": "bt709"}) == ""


def test_neutral_settings_copy_audio():
    form = {"speed": "1.0", "audio_pitch": "0", "audio_lowpass": "20000"}
    cmd, ctx = build_ffmpeg_command("in.mp4", "/tmp", "x", form, dict(VIDEO))
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert ctx["summary"]["audio"].startswith("Original")


def test_audio_changes_reencode():
    form = {"speed": "1.02", "audio_pitch": "1.0", "audio_lowpass": "15000"}
    cmd, _ = build_ffmpeg_command("in.mp4", "/tmp", "x", form, dict(VIDEO))
    assert cmd[cmd.index("-c:a") + 1] == "aac"


def test_quality_settings():
    cmd, _ = build_ffmpeg_command("in.mp4", "/tmp", "x", {"crf": "13", "video_codec": "h264"}, dict(VIDEO))
    assert cmd[cmd.index("-preset") + 1] == "medium"
    assert cmd[cmd.index("-crf") + 1] == "13"
    assert "-maxrate" not in cmd  # default profile is uncapped


def test_hdr_source_gets_colour_conversion(monkeypatch):
    monkeypatch.setattr("spoofer.media._ZSCALE_CACHE", True)
    hdr = dict(VIDEO, color_transfer="arib-std-b67", color_primaries="bt2020")
    cmd, ctx = build_ffmpeg_command("in.mov", "/tmp", "x", {}, hdr)
    filters = " ".join(cmd)
    assert "arib-std-b67" in filters and "tonemap=" in filters
    assert "HLG" in ctx["summary"]["hdr_note"]


def test_batch_keeps_source_frame_rate():
    for intensity in ("crisp", "stealth", "balanced", "max"):
        random.seed(3)
        cfgs = generate_batch_configs({}, 3, 1, intensity)
        assert all(c["target_fps"] == "orig" for c in cfgs)


def test_low_bitrate_on_4k_downscales_only_when_allowed():
    video_4k = dict(VIDEO, width=2160, height=3840)
    _, ctx = build_ffmpeg_command("in.mp4", "/tmp", "x", {"bitrate_cap": "2500k"}, dict(video_4k))
    assert ctx["expected_size"] == (2160, 3840)
    _, ctx = build_ffmpeg_command("in.mp4", "/tmp", "x", {"bitrate_cap": "2500k", "auto_downscale": "on"}, dict(video_4k))
    assert "1080" in ctx["summary"]["resample"]
    assert "res_note" in ctx["summary"]
    # Uncapped quality keeps 4K
    _, ctx = build_ffmpeg_command("in.mp4", "/tmp", "x", {"bitrate_cap": "crf_unlim"}, dict(video_4k))
    assert "res_note" not in ctx["summary"]
