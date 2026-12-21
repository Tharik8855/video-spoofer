"""Checks for the read-only export report."""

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
    assert summary["leaks"] == len(summary["leak_details"])
