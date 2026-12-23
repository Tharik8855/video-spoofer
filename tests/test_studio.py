"""Regression coverage for the Video Studio UI and editing routes."""

import io
import json

from conftest import NEUTRAL_FORM, needs_ffmpeg, wait_for_job


def test_studio_assets(client):
    page = client.get("/")
    assert b'id="editing"' in page.data
    for asset in ("editing.css", "editing.js"):
        assert asset.encode() in page.data
        assert client.get("/static/" + asset).status_code == 200
    assert client.post("/editing/sample").status_code == 400


@needs_ffmpeg
def test_preview_effects(client, sdr_clip):
    with open(sdr_clip, "rb") as source:
        sample = client.post("/editing/sample", data={"video": (source, "clip.mp4")})
    assert sample.status_code == 200
    assert json.loads(sample.headers["X-Studio-Stats"])["windows"]
    rendered = client.post("/editing/render", data={
        "video": (io.BytesIO(sample.data), "sample.mp4"),
        "edit_ev": "0.3", "edit_detail": "20", "edit_film": "10",
        "edit_size": "coarse", "edit_voice": "2", "edit_smooth": "on",
    })
    assert rendered.status_code == 200
    assert rendered.mimetype == "video/mp4"
    assert rendered.data != sample.data
    assert json.loads(rendered.headers["X-Studio-Stats"])["windows"]


@needs_ffmpeg
def test_upload_recovers_missing_folder(client, flask_app, monkeypatch, tmp_path, sdr_clip):
    upload = tmp_path / "missing" / "uploads"
    monkeypatch.setattr(flask_app, "UPLOAD", str(upload))
    with open(sdr_clip, "rb") as source:
        response = client.post("/job/start", data=dict(
            NEUTRAL_FORM, video=(source, "clip.mp4"), edit_bass="2", edit_warmth="10",
            video_codec="h264", graft_donor="off",
        ))
    assert response.status_code == 200 and upload.is_dir()
    job = wait_for_job(client, response.get_json()["job_id"])
    assert job["state"] == "done", job["error"]
    metrics = job["result"]["summary"]["quality"]
    assert metrics["source"]["width"] == metrics["export"]["width"] == 360
    assert client.get(job["result"]["download_url"]).status_code == 200
