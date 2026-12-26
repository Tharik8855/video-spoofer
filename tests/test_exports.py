"""End-to-end exports through the web app (needs ffmpeg). Run with:  python -m pytest"""

import io
import zipfile

import pytest

from conftest import NEUTRAL_FORM, needs_ffmpeg, probe_streams, wait_for_job

pytestmark = needs_ffmpeg


def _upload(client, url, clip_path, form):
    with open(clip_path, "rb") as fh:
        data = dict(form)
        data["video"] = (io.BytesIO(fh.read()), "clip.mp4")
    return client.post(url, data=data, content_type="multipart/form-data")


def _save(client, url, dest):
    res = client.get(url)
    assert res.status_code == 200, url
    with open(dest, "wb") as fh:
        fh.write(res.data)
    return dest


def test_page_loads(client):
    res = client.get("/")
    assert res.status_code == 200
    assert b"Spoof Contents" in res.data


def test_single_export_keeps_audio_and_makes_preview(client, sdr_clip, tmp_path):
    res = _upload(client, "/job/start", sdr_clip, NEUTRAL_FORM)
    assert res.status_code == 200, res.get_data(as_text=True)
    job = wait_for_job(client, res.get_json()["job_id"])
    assert job["state"] == "done", job["error"]

    result = job["result"]
    out = _save(client, result["download_url"], tmp_path / "out.bin")
    kinds = {s["codec_type"]: s for s in probe_streams(str(out))}
    assert kinds["video"]["codec_name"] in {"h264", "hevc"}
    assert kinds["audio"]["codec_name"] == "aac"
    assert result["summary"]["audio"].startswith("Original")

    for which in ("preview_before", "preview_after"):
        img = client.get(result[which])
        assert img.status_code == 200 and img.data[:2] == b"\xff\xd8"  # JPEG


def test_hdr_export_has_normal_colours(client, hdr_clip, tmp_path):
    from spoofer.media import has_zscale_tonemap

    if not has_zscale_tonemap():
        pytest.skip("ffmpeg without zscale")
    res = _upload(client, "/job/start", hdr_clip, NEUTRAL_FORM)
    job = wait_for_job(client, res.get_json()["job_id"])
    assert job["state"] == "done", job["error"]
    assert "HLG" in job["result"]["summary"]["hdr_note"]

    out = _save(client, job["result"]["download_url"], tmp_path / "hdr_out.bin")
    video = next(s for s in probe_streams(str(out)) if s["codec_type"] == "video")
    assert video.get("color_transfer") == "bt709"
    assert video.get("pix_fmt") == "yuv420p"


def test_batch_export_and_zip(client, sdr_clip):
    form = {"batch_count": "2", "batch_mirrored": "1", "batch_intensity": "balanced", "clean_container": "on"}
    res = _upload(client, "/batch/start", sdr_clip, form)
    assert res.status_code == 200, res.get_data(as_text=True)
    batch = res.get_json()

    names = []
    for i in range(batch["count"]):
        start = client.post(f"/batch/{batch['batch_id']}/render/{i}/start")
        assert start.status_code == 200
        job = wait_for_job(client, start.get_json()["job_id"])
        assert job["state"] == "done", job["error"]
        names.append(job["result"]["filename"])
        assert client.get(job["result"]["preview_after"]).status_code == 200

    zres = client.get(f"/batch/{batch['batch_id']}/zip")
    assert zres.status_code == 200
    assert sorted(zipfile.ZipFile(io.BytesIO(zres.data)).namelist()) == sorted(names)


def test_zip_all_mixes_single_and_batch(client, sdr_clip):
    urls = []
    for _ in range(2):  # same custom name twice: both must survive in the ZIP
        res = _upload(client, "/job/start", sdr_clip, {**NEUTRAL_FORM, "custom_filename": "same"})
        job = wait_for_job(client, res.get_json()["job_id"])
        assert job["state"] == "done", job["error"]
        urls.append(job["result"]["download_url"])
    batch = _upload(client, "/batch/start", sdr_clip, {"batch_count": "1", "clean_container": "on"}).get_json()
    start = client.post(f"/batch/{batch['batch_id']}/render/0/start")
    job = wait_for_job(client, start.get_json()["job_id"])
    assert job["state"] == "done", job["error"]
    urls.append(job["result"]["download_url"])

    gone = f"/job/{'0' * 32}/file"
    start = client.post("/zip/start", json={"files": urls + [gone, "/../../etc/passwd"]})
    job = wait_for_job(client, start.get_json()["job_id"])
    assert job["state"] == "done", job["error"]
    assert (job["result"]["count"], job["result"]["missing"]) == (3, 2)

    archive = zipfile.ZipFile(io.BytesIO(client.get(job["result"]["download_url"]).data))
    assert len(set(archive.namelist())) == 3
    assert sorted(archive.read(n) for n in archive.namelist()) == sorted(client.get(u).data for u in urls)


def test_zip_all_with_nothing_to_zip(client):
    for body in ({}, {"files": []}, {"files": [1]}, []):
        assert client.post("/zip/start", json=body).status_code == 400
    start = client.post("/zip/start", json={"files": [f"/job/{'0' * 32}/file"]})
    job = wait_for_job(client, start.get_json()["job_id"])
    assert job["state"] == "error" and "expired" in job["error"]


def test_old_single_route_still_works(client, sdr_clip):
    res = _upload(client, "/", sdr_clip, NEUTRAL_FORM)
    assert res.status_code == 200
    assert len(res.data) > 1000


def test_unknown_job_returns_404(client):
    assert client.get("/job/" + "0" * 32).status_code == 404
    assert client.get("/job/not-a-job").status_code == 400


def test_pin_lock_blocks_api(client, flask_app, monkeypatch):
    import spoofer.auth as auth

    monkeypatch.setattr(auth, "APP_PIN", "1234")
    res = client.post("/job/start")
    assert res.status_code == 401
    assert "PIN" in res.get_json()["error"]
