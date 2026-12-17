"""Shared test setup: a temporary working folder, the Flask test client and small test clips."""

import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

# Use a throwaway working folder BEFORE the app is imported
_DATA_DIR = tempfile.mkdtemp(prefix="spoofer-tests-")
os.environ["SPOOFER_DATA_DIR"] = _DATA_DIR
os.environ.pop("APP_PIN", None)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not installed")


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="session")
def clips_dir():
    path = os.path.join(_DATA_DIR, "clips")
    os.makedirs(path, exist_ok=True)
    yield path
    shutil.rmtree(_DATA_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def sdr_clip(clips_dir):
    """2-second portrait H.264 clip with 48 kHz stereo AAC audio."""
    out = os.path.join(clips_dir, "sdr.mp4")
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=2",
        "-f", "lavfi", "-i", "sine=f=440:d=2:sample_rate=48000",
        "-ac", "2", "-c:v", "libx264", "-crf", "16", "-c:a", "aac", "-b:a", "192k",
        "-shortest", out,
    )
    return out


@pytest.fixture(scope="session")
def hdr_clip(clips_dir):
    """2-second HLG (iPhone-style HDR) HEVC clip with AAC audio."""
    out = os.path.join(clips_dir, "hdr.mov")
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=2",
        "-f", "lavfi", "-i", "sine=f=440:d=2:sample_rate=44100",
        "-vf", "zscale=pin=bt709:tin=bt709:min=bt709:p=bt2020:t=arib-std-b67:m=bt2020nc:npl=100,format=yuv420p10le",
        "-c:v", "libx265", "-preset", "ultrafast",
        "-x265-params", "log-level=error:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc",
        "-tag:v", "hvc1", "-c:a", "aac", "-shortest", out,
    )
    return out


@pytest.fixture(scope="session")
def flask_app():
    import app as app_module

    app_module.app.config["TESTING"] = True
    return app_module


@pytest.fixture()
def client(flask_app):
    return flask_app.app.test_client()


def wait_for_job(client, job_id: str, timeout: float = 180.0) -> dict:
    """Poll /job/<id> until it is done or failed."""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        res = client.get(f"/job/{job_id}")
        assert res.status_code == 200, res.get_data(as_text=True)
        last = res.get_json()
        if last["state"] in {"done", "error"}:
            return last
        time.sleep(0.3)
    raise AssertionError(f"Job {job_id} did not finish in time: {last}")


def probe_streams(path: str) -> list[dict]:
    import json

    res = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", path],
        capture_output=True, text=True, check=True,
    )
    return json.loads(res.stdout).get("streams", [])


# Settings that leave the picture and sound unchanged ("Original Quality")
NEUTRAL_FORM = {
    "speed": "1.0",
    "trim_start": "0",
    "trim_end": "0",
    "audio_pitch": "0",
    "audio_lowpass": "20000",
    "target_fps": "orig",
    "crf": "13",
    "bitrate_cap": "crf_unlim",
    "output_res": "keep",
    "clean_container": "on",
}
