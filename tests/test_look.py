"""Frame-based colour matching and quality reports with synthetic media."""

import io
import json
from pathlib import Path

import pytest

from conftest import _ffmpeg, needs_ffmpeg, wait_for_job
from spoofer import config, look
from spoofer.encoder import generate_batch_configs
from spoofer.media import probe_video


def analyse(client, clip):
    with open(clip, "rb") as f:
        res = client.post("/reference/analyze", data={"reference": (f, "phone.mov")})
    assert res.status_code == 200, res.data
    return res.get_json()["profile"]


def render(client, clip, **fields):
    with open(clip, "rb") as f:
        res = client.post("/job/start", data=dict(fields, video=(f, "input.mp4")))
    job = wait_for_job(client, res.get_json()["job_id"])
    assert job["state"] == "done", job["error"]
    return job["result"]


def test_reference_validation():
    for value in ("{}", "wrong", "[]", json.dumps(dict.fromkeys(look.PROFILE_KEYS, float("nan")))):
        with pytest.raises(ValueError):
            look.read_reference(value)


def test_adaptation_and_limits():
    class Source:
        def __init__(self, value):
            self.value = value

        def profile(self):
            return dict(luma=self.value, u=128, v=128, chroma=10, spread=50)

    effects = dict(adaptive_grain="on", adaptive_tone="on")
    low = look.plan(effects, Source(50))
    high = look.plan(effects, Source(200))
    assert low["shadows"] > 0 and not low["highlights"]
    assert high["highlights"] > 0 and not high["shadows"]
    assert low["grain"] > high["grain"]
    match = dict(reference_profile=json.dumps(Source(210).profile()), match_strength="100")
    assert look.plan(match, Source(60))["lift"] == 24
    assert look.plan(dict(match, match_strength="0"), Source(60)) is None
    assert look.plan(dict(match, lossless_copy="on"), Source(60)) is None


def test_batch_shares_only_look_settings():
    settings = dict(
        adaptive_tone="on",
        adaptive_grain="on",
        match_strength="65",
        reference_profile="profile",
        measure_quality="off",
    )
    for variant in generate_batch_configs(settings, 4, 1, "crisp"):
        assert all(variant[k] == v for k, v in settings.items())


def test_ssim_identical_and_different():
    flat = bytes([50]) * 128
    assert look.similarity(flat, flat, 16) == pytest.approx(1)
    assert look.similarity(flat, bytes([200]) * 128, 16) < 0.5


@needs_ffmpeg
def test_reference_cleanup_even_on_bad_input(client, sdr_clip):
    folder = Path(config.UPLOAD)
    previous = set(folder.iterdir())
    profile = analyse(client, sdr_clip)
    assert set(profile) == set(look.PROFILE_KEYS)
    assert set(folder.iterdir()) == previous
    res = client.post("/reference/analyze", data={"reference": (io.BytesIO(b"bad"), "input.mov")})
    assert res.status_code == 422 and set(folder.iterdir()) == previous
    assert client.post("/reference/analyze").status_code == 400


@needs_ffmpeg
def test_match_moves_brightness_and_tint_toward_reference(client, tmp_path):
    source, ref = tmp_path / "source.mp4", tmp_path / "ref.mp4"
    for file, colour in [(source, "0x4a4b59"), (ref, "0xb6ab96")]:
        _ffmpeg("-f", "lavfi", "-i", f"color={colour}:d=1:s=180x320:r=24", "-c:v", "libx264", str(file))
    profile = analyse(client, ref)
    result = render(
        client,
        source,
        reference_profile=json.dumps(profile),
        match_strength="90",
        adaptive_tone="on",
        adaptive_grain="on",
    )
    out = tmp_path / "result.mp4"
    out.write_bytes(client.get(result["download_url"]).data)
    before = look.Samples(source, probe_video(source)).profile()
    after = look.Samples(out, probe_video(out)).profile()
    for key in ["luma", "u", "v"]:
        assert abs(after[key] - profile[key]) < abs(before[key] - profile[key])
    assert result["summary"]["look"]["strength"] == 90
    assert result["summary"]["quality"]["samples"] == 3
    assert result["summary"]["device"] == "Stripped"


@needs_ffmpeg
def test_match_can_be_disabled_and_measurement_opted_out(client, sdr_clip):
    profile = analyse(client, sdr_clip)
    summary = render(
        client,
        sdr_clip,
        reference_profile=json.dumps(profile),
        match_strength="0",
        measure_quality="off",
    )["summary"]
    assert "look" not in summary and "quality" not in summary
    assert "inspection" in summary


@needs_ffmpeg
def test_stream_copy_skips_grading_and_compares_frames(client, sdr_clip):
    summary = render(client, sdr_clip, lossless_copy="on", adaptive_tone="on", adaptive_grain="on")[
        "summary"
    ]
    assert "look" not in summary
    assert summary["quality"]["ssim"] == pytest.approx(1, abs=0.001)


@needs_ffmpeg
def test_unavailable_samples_keep_valid_export(client, sdr_clip, monkeypatch):
    def unavailable(*args):
        raise ValueError("unavailable")

    monkeypatch.setattr(look.Samples, "at", unavailable)
    result = render(client, sdr_clip)
    assert result["summary"]["quality"]["samples"] == 0
    assert client.get(result["download_url"]).status_code == 200


@needs_ffmpeg
def test_hdr_reference_uses_display_conversion(client, hdr_clip):
    from spoofer.media import has_zscale_tonemap

    if not has_zscale_tonemap():
        pytest.skip("HDR conversion unavailable")
    profile = analyse(client, hdr_clip)
    assert 16 < profile["luma"] < 235


def test_near_white_warning(monkeypatch):
    def solid(self, t):
        n = self.width * self.height
        y = 235 if self.path == "export" else 110
        return bytes([y]) * n + bytes([128]) * (2 * n)

    monkeypatch.setattr(look.Samples, "at", solid)
    source = look.Samples("source", {"width": 320, "height": 240, "duration": 1})
    ctx = {
        "outp": "export",
        "summary": {
            "mirrored": False,
            "inspection": {"width": 320, "height": 240, "seconds": 1, "transfer": "bt709"},
        },
    }
    report = look.compare(source, ctx)
    assert "highlights" in report["note"]
    assert report["after"]["white_pct"] == 100
