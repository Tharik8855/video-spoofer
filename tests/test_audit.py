"""Checks for the read-only export report."""

import json
import re
import struct
import subprocess

import pytest

from conftest import NEUTRAL_FORM, needs_ffmpeg
from spoofer.audit import _movie_details, _tag_findings, audit_export
from spoofer.container import _qt_box
from spoofer.encoder import run_ffmpeg_with_fallback
from spoofer.media import probe_video


@pytest.mark.parametrize("version,offset", [(0, 12), (1, 20)])
def test_minor_version_and_timescale_are_independent(version, offset):
    ftyp = _qt_box(b"ftyp", b"qt  " + struct.pack(">I", 42))
    header = bytes([version]) + bytes(offset - 1) + struct.pack(">I", 1000)
    movie = _qt_box(b"moov", _qt_box(b"mvhd", header))
    assert _movie_details(ftyp + movie) == "qt (minor version 42) • movie timescale 1000"


def test_private_values_stay_out_of_report():
    probe = {
        "format": {"tags": {"com.apple.quicktime.location.ISO6709": "private",
                            "com.apple.quicktime.software": "26.7.2", "artist": "private"}},
        "streams": [{"tags": {"encoder": "H.264", "handler_name": "private"}}],
        "chapters": [{"tags": {"title": "private"}}],
    }
    expected = {"custom track handler", "artist", "title"}
    assert _tag_findings(probe, True) == expected
    assert _tag_findings(probe, False) == expected | {"GPS/location"}


def test_incomplete_probe_and_duplicate_signatures(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffprobe", 30)

    monkeypatch.setattr(subprocess, "check_output", fail)
    path = tmp_path / "test.mov"
    path.write_bytes(b"unknown")
    assert audit_export(path)["leaks"] is None
    path.write_bytes(b"Lavc" + bytes(1024 * 1024) + b"Lavc")
    report = audit_export(path)
    assert not report["audit_complete"]
    assert report["leaks"] == 1
    assert report["leak_details"] == ["Lavc"]


@needs_ffmpeg
def test_mov_report_after_export(sdr_clip, tmp_path):
    form = dict(NEUTRAL_FORM, device_preset="iphone12promax", native_mov="on")
    ok, err, ctx = run_ffmpeg_with_fallback(
        sdr_clip, str(tmp_path), "audit", form, probe_video(sdr_clip), None
    )
    assert ok, err
    summary = ctx["summary"]
    assert "qt (minor version 0) • movie timescale 600" in summary["container"]
    assert summary["audit_complete"]
    assert not summary["location_track"]
    assert re.fullmatch(r"IMG_\d{4}\.MOV", ctx["download_name"])
    assert summary["leaks"] == len(summary["leak_details"])


@needs_ffmpeg
def test_timed_location_and_codec(sdr_clip, tmp_path):
    from spoofer.media import has_hevc_encoder

    form = dict(NEUTRAL_FORM, device_preset="iphone12promax", native_mov="on",
                location_preset="miami", gps_jitter="on", video_codec="auto")
    ok, err, ctx = run_ffmpeg_with_fallback(
        sdr_clip, str(tmp_path), "miami", form, probe_video(sdr_clip), None
    )
    assert ok, err
    assert ctx["summary"]["location_track"]
    path = ctx["outp"]
    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_format", "-show_streams", path
    ]))
    tags = probe["format"]["tags"]
    assert 400 < float(tags["com.apple.quicktime.location.accuracy.horizontal"]) < 500
    streams = {s["codec_type"]: s for s in probe["streams"]}
    assert streams["video"]["codec_name"] == ("hevc" if has_hevc_encoder() else "h264")
    assert streams["data"]["codec_tag_string"] == "mebx"
    assert abs(float(streams["data"]["duration"]) - float(probe["format"]["duration"])) < 0.1
    packet = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", path, "-map", "0:d:0", "-c", "copy", "-f", "data", "-"
    ])
    assert packet == _qt_box(struct.pack(">I", 1), tags["com.apple.quicktime.location.ISO6709"].encode())
    assert "GPS/location" in audit_export(path)["leak_details"]


def test_manual_radius_and_codec_overrides(monkeypatch):
    from spoofer.encoder import build_ffmpeg_command, generate_batch_configs
    form = dict(NEUTRAL_FORM, device_preset="iphone12promax", native_mov="on",
                location_preset="miami", location_radius="12.5", video_codec="h264",
                custom_filename="chosen.MOV")
    monkeypatch.setattr("spoofer.encoder.has_hevc_encoder", lambda: True)
    info = {"has_audio": False, "sample_rate": 48000, "width": 360, "height": 640, "duration": 3.0}
    cmd, ctx = build_ffmpeg_command("in.mp4", ".", "test", form, info)
    assert ctx["download_name"] == "chosen.MOV"
    assert "libx264" in cmd
    assert ("com.apple.quicktime.location.accuracy.horizontal", 1, b"12.5") in ctx["top_meta_items"]
    batch = generate_batch_configs(form, 1, 0, "balanced")[0]
    assert batch["location_radius"] == "12.5" and batch["gps_jitter"] == "off"
    form.update(location_preset="off", video_codec="auto")
    cmd, ctx = build_ffmpeg_command("in.mp4", ".", "test", form, info)
    assert "libx265" in cmd
    assert not any("location" in key for key, _, _ in ctx["top_meta_items"])
    monkeypatch.setattr("spoofer.encoder.has_hevc_encoder", lambda: False)
    cmd, _ = build_ffmpeg_command("in.mp4", ".", "test", form, info)
    assert "libx264" in cmd
