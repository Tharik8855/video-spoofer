"""Regression tests for real exports, the job queue and local file retention."""

import io
import json
import os
import subprocess
import time
import uuid
import zipfile
from pathlib import Path

import pytest
from conftest import _ffmpeg, needs_ffmpeg, wait_for_job

from spoofer import config, jobs, media, storage
from spoofer.encoder import build_ffmpeg_command, generate_batch_configs
from spoofer.telegram import format_tg_caption


def upload(client, clip, url="/job/start", **fields):
    with open(clip, "rb") as source:
        response = client.post(url, data=dict(fields, video=(source, Path(clip).name)))
    assert response.status_code == 200, response.data
    return response.get_json()


def export(client, clip, **fields):
    job_id = upload(client, clip, **fields)["job_id"]
    job = wait_for_job(client, job_id)
    assert job["state"] == "done", job["error"]
    return job_id, job["result"]


def packets(path, stream):
    return subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            stream,
            "-show_packets",
            "-show_entries",
            "packet=data_hash",
            "-show_data_hash",
            "sha256",
            "-of",
            "csv=p=0",
            str(path),
        ]
    )


@needs_ffmpeg
@pytest.mark.parametrize("mute", [False, True])
def test_stream_copy_keeps_packets(client, sdr_clip, tmp_path, mute):
    _, result = export(client, sdr_clip, lossless_copy="on", remove_audio="on" if mute else "off")
    saved = tmp_path / "out.mp4"
    saved.write_bytes(client.get(result["download_url"]).data)
    report = result["summary"]["inspection"]
    assert report["mode"] == "Stream copy"
    assert report["audio"] == ("none" if mute else "aac")
    assert packets(sdr_clip, "v:0") == packets(saved, "v:0")
    if not mute:
        assert packets(sdr_clip, "a:0") == packets(saved, "a:0")


@needs_ffmpeg
def test_short_soundtrack_preserves_video(client, tmp_path):
    src = tmp_path / "short-audio.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=320x180:r=30:d=10",
        "-f",
        "lavfi",
        "-i",
        "sine=duration=8",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        str(src),
    )
    _, result = export(client, src, native_mov="off")
    report = result["summary"]["inspection"]
    assert report["seconds"] == pytest.approx(10, abs=0.05)
    assert report["audio_seconds"] == pytest.approx(10, abs=0.05)
    assert result["filename"].lower().endswith(".mp4")


@needs_ffmpeg
def test_explicit_trim_and_speed(client, sdr_clip):
    _, result = export(client, sdr_clip, trim_start="0.2", trim_end="0.3", speed="1.05")
    info = result["summary"]["inspection"]
    assert info["seconds"] == pytest.approx(1.5 / 1.05, abs=0.05)
    assert info["audio_seconds"] == pytest.approx(info["seconds"], abs=0.05)


@needs_ffmpeg
def test_vp9_no_silent_transcode(client, tmp_path):
    src = tmp_path / "vp9.webm"
    _ffmpeg("-f", "lavfi", "-i", "color=s=128x128:r=24:d=1", "-c:v", "libvpx-vp9", str(src))
    job_id = upload(client, src, lossless_copy="on")["job_id"]
    job = wait_for_job(client, job_id)
    assert job["state"] == "error" and "vp9" in job["error"]
    assert client.get(f"/job/{job_id}/file").status_code == 404


@needs_ffmpeg
def test_hdr_without_tonemap_fails_clearly(client, hdr_clip, monkeypatch):
    monkeypatch.setattr(media, "_ZSCALE_CACHE", False)
    job_id = upload(client, hdr_clip)["job_id"]
    result = wait_for_job(client, job_id)
    assert result["state"] == "error" and "tonemap" in result["error"]


@needs_ffmpeg
def test_missing_expected_audio_fails_inspection(sdr_clip):
    info = media.probe_video(sdr_clip)
    _, ctx = build_ffmpeg_command("in", ".", "test", {"remove_audio": "on"}, info)
    with pytest.raises(ValueError, match="audio"):
        media.inspect_export(sdr_clip, ctx)


@needs_ffmpeg
def test_concurrent_batch_jobs_and_zip(client, sdr_clip):
    batch_id = upload(client, sdr_clip, "/batch/start", batch_count="3", native_mov="off")["batch_id"]
    url = f"/batch/{batch_id}"
    ids = [client.post(f"{url}/render/{i}/start").get_json()["job_id"] for i in range(3)]
    results = [wait_for_job(client, jid) for jid in ids]
    assert all(r["state"] == "done" for r in results), results
    with zipfile.ZipFile(io.BytesIO(client.get(f"{url}/zip").data)) as archive:
        assert len(set(archive.namelist())) == 3
        assert archive.testzip() is None
        assert all(r["result"]["filename"] in archive.namelist() for r in results)
    assert all(
        r["result"]["summary"]["inspection"]["seconds"] == pytest.approx(2, abs=0.05) for r in results
    )


@needs_ffmpeg
def test_finished_result_survives_memory_reset(client, sdr_clip):
    job_id, result = export(client, sdr_clip, lossless_copy="on")
    with storage.LOCK:
        jobs._JOBS.pop(job_id)
    assert client.get(f"/job/{job_id}").get_json()["result"] == result
    assert client.get(result["download_url"]).status_code == 200


def test_interrupted_job_is_reported():
    job_id = uuid.uuid4().hex
    path = jobs._record(job_id)
    path.parent.mkdir()
    storage.write_json(path, {"state": "running", "created": time.time()})
    assert jobs._job_get(job_id)["state"] == "error"
    assert "restarted" in jobs._job_get(job_id)["error"]


def test_sweep_protects_active_files_and_expires_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BATCH_ROOT", str(tmp_path))
    active = tmp_path / uuid.uuid4().hex
    active.mkdir()
    other = tmp_path / "unrelated"
    other.mkdir()
    donor = tmp_path / "uploaded.mov"
    donor.touch()
    monkeypatch.setattr(config, "SAVED_DONOR_PATH", str(donor))
    for path in (donor, active, other):
        os.utime(path, (1, 1))
    with storage.using(active, donor):
        jobs.cleanup()
        assert donor.exists() and active.exists()
    jobs.cleanup()
    assert not donor.exists() and not active.exists() and other.exists()


def test_job_expiry_uses_finish_time():
    job_id = uuid.uuid4().hex
    path = jobs._record(job_id)
    path.parent.mkdir()
    storage.write_json(path, {"state": "done", "created": 1, "finished": time.time()})
    jobs.cleanup_old_jobs()
    assert path.exists()
    jobs._JOBS[job_id]["finished"] = 1
    jobs.cleanup_old_jobs()
    assert not path.exists()


def test_batch_defaults_preserve_timing_and_sound():
    for level in ("crisp", "stealth", "balanced", "max"):
        form = dict(native_mov="off", clean_container="off", location_preset="custom", gps_jitter="off")
        for cfg in generate_batch_configs(form, 3, 0, level):
            for field in ("clean_container", "native_mov", "gps_jitter", "audio_tweak", "ambient_noise"):
                assert cfg[field] == "off"
            assert float(cfg["speed"]) == 1
            assert not any(float(cfg[k]) for k in ("trim_start", "trim_end", "audio_pitch"))


@needs_ffmpeg
def test_no_telegram_details_on_disk_or_in_caption(client, sdr_clip):
    batch_id = upload(
        client, sdr_clip, "/batch/start", tg_send="on", tg_token="dummy-token", tg_chat_id="dummy-chat"
    )["batch_id"]
    manifest = (Path(config.BATCH_ROOT) / batch_id / "manifest.json").read_text()
    assert "dummy-token" not in manifest and "dummy-chat" not in manifest
    assert json.loads(manifest)["tg_send"]
    caption = format_tg_caption(dict(recorded="private", location="private", filename="private"))
    assert "private" not in caption


def test_bad_input(client):
    res = client.post("/batch/start", data={"video": (io.BytesIO(b"bad"), "bad.mp4")})
    assert res.status_code == 400
    assert "readable" in res.get_json()["error"]


@needs_ffmpeg
def test_hdr_stream_copy_keeps_transfer_and_audio(client, hdr_clip):
    _, result = export(client, hdr_clip, lossless_copy="on")
    report = result["summary"]["inspection"]
    assert report["transfer"] == "arib-std-b67"
    assert report["video"] == "hevc"
    assert report["audio"] == "aac"


@needs_ffmpeg
def test_batch_rerender_discards_previous_file(client, sdr_clip):
    batch_id = upload(client, sdr_clip, "/batch/start", batch_count="1")["batch_id"]
    url = f"/batch/{batch_id}/render/0"
    for _ in range(2):
        response = client.post(url)
        assert response.status_code == 200, response.data
    output = Path(config.BATCH_ROOT) / batch_id / "out"
    assert len(list(output.iterdir())) == 1
    assert client.get(response.get_json()["download_url"]).status_code == 200


@needs_ffmpeg
def test_default_telegram_delivery_stays_off(client, sdr_clip, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Sending must be selected by the user")

    monkeypatch.setattr(jobs, "telegram_send_document", unexpected)
    _, result = export(client, sdr_clip, lossless_copy="on")
    assert result["tg_ok"] is None


@needs_ffmpeg
def test_encoder_timeout_terminates_process(monkeypatch):
    from spoofer import encoder

    monkeypatch.setattr(encoder, "RENDER_TIMEOUT", 0.3)
    result = encoder._run_ffmpeg(
        ["ffmpeg", "-re", "-f", "lavfi", "-i", "color=s=32x32:d=6", "-f", "null", "-"],
        6,
        lambda _: None,
    )
    assert result.returncode and "timed out" in result.stderr
