import hashlib
import hmac
import http.client
import json
import math
import mmap
import os
import random
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.parse
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    render_template_string,
    request,
    send_file,
    session,
    stream_with_context,
    url_for,
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 MB max per single upload request

APP_PIN = os.environ.get("APP_PIN", "").strip()
ENV_TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ENV_TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

_secret_env = os.environ.get("SECRET_KEY", "").strip()
if _secret_env:
    app.secret_key = _secret_env
elif APP_PIN:
    app.secret_key = hashlib.sha256(f"video-spoofer-session:{APP_PIN}".encode("utf-8")).hexdigest()
else:
    app.secret_key = os.urandom(32).hex()

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD = "/tmp/uploads"
OUT = "/tmp/outputs"
BATCH_ROOT = "/tmp/batches"
JOB_ROOT = "/tmp/jobs"
SAVED_DONOR_PATH = "/tmp/donor_saved.mov"
REPO_DONOR_PATH = os.environ.get("DONOR_MOV_PATH", "").strip() or os.path.join(BASE_DIR, "donor.mov")

os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(OUT, exist_ok=True)
os.makedirs(BATCH_ROOT, exist_ok=True)
os.makedirs(JOB_ROOT, exist_ok=True)

BATCH_TTL_SECONDS = 35 * 60
MAX_STORED_BATCHES = 5
TELEGRAM_MAX_BYTES = int(49.5 * 1024 * 1024)  # Bot API limit is 50 MB

# Simple in-memory PIN attempt limiter: {ip: [timestamps]}
_PIN_FAILS: dict[str, list[float]] = {}
PIN_MAX_ATTEMPTS = 8
PIN_WINDOW_SECONDS = 300

# Real Apple iOS release capability per hardware generation (verified Dec 2026):
# - iPhone 17 Pro (Sep 2025): shipped iOS 26.0 -> supports iOS 26.x - 27.x ONLY
# - iPhone 16 Pro (Sep 2024): shipped iOS 18.0 -> supports iOS 18.x - 27.x ONLY
# - iPhone 15 Pro (Sep 2023): shipped iOS 17.0 -> supports iOS 17.x - 27.x ONLY
# - iPhone 14     (Sep 2022): shipped iOS 16.0 -> supports iOS 16.x - 27.x ONLY
# - iPhone 13/Pro (Sep 2021): shipped iOS 15.0 -> supports iOS 15.x - 27.x
# - iPhone 12/Pro/Max (Oct 2020): shipped iOS 14.1 -> supports iOS 14.x - 27.x
#
# Tuple: (Make, Model, DefaultSoftware, LensModel, Focal35mm, MinMajorOS, CompatibleOSList)
DEVICE_PRESETS = {
    "iphone17pro": (
        "Apple",
        "iPhone 17 Pro",
        "27.2.1",
        "iPhone 17 Pro back triple camera 6.765mm f/1.78",
        "24",
        26,
        ["27.2.1", "27.2", "27.1", "27.0.1", "26.7.2", "26.6.1", "26.5.2"],
    ),
    "iphone16pro": (
        "Apple",
        "iPhone 16 Pro",
        "27.2.1",
        "iPhone 16 Pro back triple camera 6.765mm f/1.78",
        "24",
        18,
        ["27.2.1", "27.2", "27.1", "26.7.2", "26.6.1", "26.5.2", "18.7.8", "18.6.2"],
    ),
    "iphone15pro": (
        "Apple",
        "iPhone 15 Pro",
        "27.2.1",
        "iPhone 15 Pro back triple camera 6.765mm f/1.78",
        "24",
        17,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "18.7.8", "18.6.2", "17.7.2"],
    ),
    "iphone14": (
        "Apple",
        "iPhone 14",
        "27.2.1",
        "iPhone 14 back dual wide camera 5.7mm f/1.5",
        "26",
        16,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "18.7.8", "18.6.2", "17.7.2", "16.7.10"],
    ),
    "iphone13pro": (
        "Apple",
        "iPhone 13 Pro",
        "26.7.2",
        "iPhone 13 Pro back triple camera 5.7mm f/1.5",
        "26",
        15,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10"],
    ),
    "iphone13": (
        "Apple",
        "iPhone 13",
        "26.7.2",
        "iPhone 13 back dual wide camera 5.1mm f/1.6",
        "26",
        15,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10"],
    ),
    "iphone12promax": (
        "Apple",
        "iPhone 12 Pro Max",
        "26.7.2",
        "iPhone 12 Pro Max back triple camera 5.1mm f/1.6",
        "26",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "iphone12pro": (
        "Apple",
        "iPhone 12 Pro",
        "26.7.2",
        "iPhone 12 Pro back triple camera 4.2mm f/1.6",
        "26",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "iphone12": (
        "Apple",
        "iPhone 12",
        "26.7.2",
        "iPhone 12 back dual wide camera 4.2mm f/1.6",
        "26",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "iphone12front": (
        "Apple",
        "iPhone 12",
        "26.7.2",
        "iPhone 12 front camera 2.71mm f/2.2",
        "25",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "s24ultra": (
        "samsung",
        "SM-S928B",
        "S928BXXU5BYA1",
        "",
        "",
        0,
        ["S928BXXU5BYA1", "S928BXXU4BXK2"],
    ),
}

MIX_DEVICE_KEYS = [
    "iphone17pro",
    "iphone16pro",
    "iphone15pro",
    "iphone14",
    "iphone13pro",
    "iphone13",
    "iphone12promax",
    "iphone12pro",
    "iphone12",
    "iphone12front",
]


def enforce_device_software(device_key: str, requested_soft: str) -> str:
    """Ensure an iPhone never gets stamped with an iOS version older than its shipping OS."""
    soft = clean_meta(requested_soft)
    if device_key not in DEVICE_PRESETS:
        return soft
    _, _, default_soft, _, _, min_major, _ = DEVICE_PRESETS[device_key]
    if not soft:
        return default_soft
    if min_major > 0:
        m = re.match(r"^(\d+)(?:\.\d+)*$", soft)
        if not m or int(m.group(1)) < min_major or int(m.group(1)) > 27:
            return default_soft
    return soft


FPS_OPTIONS = {
    "30": "30",
    "60": "60",
    "29.97": "30000/1001",
    "24": "24",
    "23.976": "24000/1001",
    "orig": None,
}

# (target_bitrate_or_None, maxrate_or_None, bufsize_or_None)
BITRATE_PROFILES = {
    "crf_unlim": (None, None, None),                # Pure CRF (Zero bitrate cap — keeps original upload sharpness!)
    "crf_hq": (None, "40000k", "80000k"),           # High-Quality Capped CRF (sharpest iPhone-range bitrate)
    "iphone_7m": ("7200k", "9200k", "16000k"),      # Constant ~7.2 Mbps Target (1080p 30fps HEVC)
    "iphone_11m": ("10800k", "13200k", "20000k"),   # Constant ~11 Mbps Target (1080p 60fps / H.264)
    "3500k": (None, "3500k", "7000k"),              # Social Upload Cap (3.5 Mbps)
    "2500k": (None, "2500k", "5000k"),              # Standard Social Cap (2.5 Mbps)
    "1800k": (None, "1800k", "3600k"),              # Heavy Re-Share Cap (1.8 Mbps)
    "off": (None, None, None),                      # Pure CRF
}

# City presets: (Label, lat, lon, alt_m, default_tz_offset_minutes)
CITY_PRESETS = {
    "dublin": ("Dublin, IE", 53.3498, -6.2603, 20.0, 0),
    "london": ("London, UK", 51.5074, -0.1278, 15.0, 0),
    "nyc": ("New York, US", 40.7128, -74.0060, 12.0, -300),
    "la": ("Los Angeles, US", 34.0522, -118.2437, 89.0, -480),
    "miami": ("Miami / Florida, US", 25.7617, -80.1918, 4.0, -300),
    "toronto": ("Toronto, CA", 43.6532, -79.3832, 76.0, -300),
    "dubai": ("Dubai, AE", 25.2048, 55.2708, 5.0, 240),
    "sydney": ("Sydney, AU", -33.8688, 151.2093, 19.0, 660),
}

BATCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MP4_CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
_AAC_LAVC_RE = re.compile(rb"Lavc(?:[0-9]+\.[0-9]+\.[0-9]+)?(?=\x00)")

# Identity 3x3 matrix in tkhd (16.16 fixed point + 2.30 w)
_TKHD_IDENTITY = (
    b"\x00\x01\x00\x00" + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00"
    + b"\x00\x00\x00\x00" + b"\x00\x01\x00\x00" + b"\x00\x00\x00\x00"
    + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" + b"\x40\x00\x00\x00"
)
# 90 deg CW display matrix (matches ffprobe displaymatrix rotation -90.00 deg)
_TKHD_ROTATE_90_CW = (
    b"\x00\x00\x00\x00" + b"\x00\x01\x00\x00" + b"\x00\x00\x00\x00"
    + b"\xff\xff\x00\x00" + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00"
    + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" + b"\x40\x00\x00\x00"
)

_HEVC_CACHE: bool | None = None

LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Unlock Video Spoofer</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
      background: #0b0f17;
      color: #f3f4f6;
    }
    .box {
      width: 100%;
      max-width: 360px;
      background: #131a26;
      border: 1px solid #263248;
      border-radius: 14px;
      padding: 24px 20px;
      text-align: center;
    }
    h1 { font-size: 1.25rem; margin: 0 0 6px; }
    p { color: #9ca3af; font-size: 0.86rem; margin: 0 0 18px; }
    input[type="password"] {
      width: 100%;
      padding: 13px;
      font-size: 1.15rem;
      letter-spacing: 0.25em;
      text-align: center;
      border-radius: 10px;
      border: 1px solid #263248;
      background: #0b0f17;
      color: #f3f4f6;
      margin-bottom: 12px;
    }
    button {
      width: 100%;
      padding: 12px;
      font-size: 0.98rem;
      font-weight: 700;
      border: none;
      border-radius: 10px;
      background: #7c3aed;
      color: #fff;
      cursor: pointer;
    }
    .err {
      margin-top: 12px;
      padding: 10px;
      border-radius: 8px;
      background: #450a0a;
      color: #fecaca;
      font-size: 0.84rem;
    }
  </style>
</head>
<body>
  <div class="box">
    <h1>🔒 Video Spoofer</h1>
    <p>Enter your PIN to continue.</p>
    <form method="post" action="/login">
      <input type="password" name="pin" inputmode="numeric" autocomplete="current-password" placeholder="••••" autofocus required>
      <button type="submit">Unlock</button>
    </form>
    {% if error %}<div class="err">{{ error }}</div>{% endif %}
  </div>
</body>
</html>
"""


def has_hevc_encoder() -> bool:
    global _HEVC_CACHE
    if _HEVC_CACHE is not None:
        return _HEVC_CACHE
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        _HEVC_CACHE = "libx265" in (res.stdout or "")
    except Exception:
        _HEVC_CACHE = False
    return _HEVC_CACHE


_ZSCALE_CACHE: bool | None = None


def has_zscale_tonemap() -> bool:
    """True when this FFmpeg build has zscale + tonemap (needed for proper HDR -> SDR)."""
    global _ZSCALE_CACHE
    if _ZSCALE_CACHE is not None:
        return _ZSCALE_CACHE
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = res.stdout or ""
        _ZSCALE_CACHE = bool(re.search(r"\szscale\s", out) and re.search(r"\stonemap\s", out))
    except Exception:
        _ZSCALE_CACHE = False
    return _ZSCALE_CACHE


HDR_TRANSFERS = {"arib-std-b67": "HLG", "smpte2084": "PQ"}


def hdr_kind(video_info: dict) -> str:
    """Return 'HLG' / 'PQ' for HDR sources (e.g. iPhone HDR / Dolby Vision clips), else ''."""
    return HDR_TRANSFERS.get((video_info.get("color_transfer") or "").lower(), "")


def hdr_to_sdr_filter(video_info: dict) -> str:
    """Filter chain that converts an HDR source to normal BT.709 colours (no washed-out grey look)."""
    kind = hdr_kind(video_info)
    if not kind:
        return ""
    tin = "arib-std-b67" if kind == "HLG" else "smpte2084"
    if has_zscale_tonemap():
        return (
            f"zscale=tin={tin}:pin=bt2020:min=bt2020nc:t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=mobius:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )
    # Fallback when zscale is missing: fix the BT.2020 colours (no highlight tone-mapping)
    return "colorspace=all=bt709:iall=bt2020:itrc=bt2020-10:fast=1:format=yuv420p"


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _is_pin_rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _PIN_FAILS.get(ip, []) if (now - t) < PIN_WINDOW_SECONDS]
    _PIN_FAILS[ip] = recent
    return len(recent) >= PIN_MAX_ATTEMPTS


def _record_pin_fail(ip: str) -> None:
    now = time.time()
    recent = [t for t in _PIN_FAILS.get(ip, []) if (now - t) < PIN_WINDOW_SECONDS]
    recent.append(now)
    _PIN_FAILS[ip] = recent


def is_authenticated() -> bool:
    if not APP_PIN:
        return True
    return session.get("unlocked") is True


def require_pin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if is_authenticated():
            return fn(*args, **kwargs)
        if (
            request.path.startswith("/batch/")
            or request.path.startswith("/job/")
            or request.path.startswith("/telegram/")
            or request.path.startswith("/donor/")
        ):
            return jsonify({"error": "Session locked. Refresh the page and enter your PIN."}), 401
        if request.method == "POST":
            return "Session locked. Refresh the page and enter your PIN.", 401
        return redirect(url_for("login"))

    return wrapper


def resolve_telegram_creds(form_or_dict: dict | None = None) -> tuple[str, str]:
    src = form_or_dict or {}
    token = (src.get("tg_token") or "").strip() or ENV_TG_TOKEN
    chat_id = (src.get("tg_chat_id") or "").strip() or ENV_TG_CHAT_ID
    return token, chat_id


def telegram_send_message(token: str, chat_id: str, text: str) -> tuple[bool, str]:
    if not token or not chat_id:
        return False, "Telegram Bot Token or Chat ID is missing."
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    conn = None
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=30)
        conn.request(
            "POST",
            f"/bot{token}/sendMessage",
            body=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False, f"HTTP {resp.status}: {raw[:160]}"
        if resp.status == 200 and data.get("ok"):
            return True, "Test message sent!"
        return False, data.get("description") or f"Telegram error (HTTP {resp.status})"
    except Exception as exc:
        return False, f"Telegram connection error: {exc}"
    finally:
        if conn:
            conn.close()


def telegram_send_document(
    token: str, chat_id: str, file_path: str, filename: str, caption: str = ""
) -> tuple[bool, str]:
    """Stream an uncompressed file to Telegram via sendDocument without loading it into RAM."""
    if not token or not chat_id:
        return False, "Telegram credentials not configured."
    if not os.path.isfile(file_path):
        return False, "Rendered file missing on server."

    file_size = os.path.getsize(file_path)
    if file_size > TELEGRAM_MAX_BYTES:
        mb = round(file_size / (1024 * 1024), 1)
        return False, f"Skipped Telegram ({mb} MB exceeds Bot API 50 MB limit)."

    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")
    boundary = f"----SpooferTG{uuid.uuid4().hex}"
    fields = [
        ("chat_id", str(chat_id)),
        ("disable_content_type_detection", "true"),
    ]
    if caption:
        fields.append(("caption", caption[:1000]))

    prefix_parts = []
    for name, val in fields:
        prefix_parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    prefix_parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{safe_filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    prefix = b"".join(prefix_parts)
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    total_len = len(prefix) + file_size + len(suffix)

    conn = None
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=180)
        conn.putrequest("POST", f"/bot{token}/sendDocument")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(total_len))
        conn.endheaders()

        conn.send(prefix)
        with open(file_path, "rb") as fh:
            while chunk := fh.read(64 * 1024):
                conn.send(chunk)
        conn.send(suffix)

        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False, f"HTTP {resp.status}: {raw[:160]}"
        if resp.status == 200 and data.get("ok"):
            return True, "Sent to Telegram"
        return False, data.get("description") or f"Telegram error (HTTP {resp.status})"
    except Exception as exc:
        return False, f"Telegram upload failed: {exc}"
    finally:
        if conn:
            conn.close()


def format_tg_caption(summary: dict, prefix: str = "") -> str:
    orient = "Mirrored" if summary.get("mirrored") else "Normal"
    head = f"{prefix}{summary.get('filename', 'video')} ({orient})"
    leaks = summary.get("leaks")
    leak_str = " | Leaks: 0 ✓" if leaks == 0 else (f" | Leaks: {leaks}" if leaks is not None else "")
    details = (
        f"Grain: {summary.get('grain', '-')} | {summary.get('fps_speed', '-')}\n"
        f"Physics: {summary.get('physics', '-')}\n"
        f"Device: {summary.get('device', '-')}\n"
        f"Time: {summary.get('recorded', '-')}"
    )
    loc = summary.get("location")
    if loc and loc != "Off":
        details += f"\nGPS: {loc}"
    details += f"\nSize: {summary.get('size_mb', '?')} MB • {summary.get('container', '')}{leak_str}"
    return f"{head}\n{details}"[:1000]


def probe_donor_mov(path: str) -> dict:
    """Inspect a donor iPhone .MOV for genuine Apple Core Media Metadata (mebx) tracks."""
    info = {
        "exists": False,
        "path": path,
        "source": "",
        "mebx_indices": [],
        "duration": 0.0,
    }
    if not path or not os.path.isfile(path):
        return info
    info["exists"] = True
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-print_format", "json",
                "-show_format", "-show_streams",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return info
        data = json.loads(res.stdout)
    except Exception:
        return info

    mebx = []
    for s in data.get("streams", []):
        ctype = (s.get("codec_type") or "").lower()
        ctag = (s.get("codec_tag_string") or "").lower()
        if ctype == "data" and ctag == "mebx":
            idx = s.get("index")
            if isinstance(idx, int):
                mebx.append(idx)
    info["mebx_indices"] = mebx[:6]

    fmt_dur = data.get("format", {}).get("duration")
    if fmt_dur:
        try:
            info["duration"] = round(float(fmt_dur), 2)
        except ValueError:
            pass
    return info


def get_active_donor() -> dict | None:
    """Return active donor info (uploaded session donor takes priority over repo donor.mov)."""
    for src_lbl, p in (("Uploaded", SAVED_DONOR_PATH), ("Repo donor.mov", REPO_DONOR_PATH)):
        if p and os.path.isfile(p):
            d = probe_donor_mov(p)
            d["source"] = src_lbl
            if d["mebx_indices"]:
                return d
    return None


def _qt_box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _iter_boxes(buf: bytes | memoryview, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        sz = int.from_bytes(buf[pos : pos + 4], "big")
        btype = bytes(buf[pos + 4 : pos + 8])
        hdr = 8
        if sz == 1 and pos + 16 <= end:
            sz = int.from_bytes(buf[pos + 8 : pos + 16], "big")
            hdr = 16
        elif sz == 0:
            sz = end - pos
        if sz < hdr or pos + sz > end:
            break
        yield btype, pos, hdr, sz
        pos += sz


def _build_qt_meta_atom(items: list[tuple[str, int, bytes]]) -> bytes:
    """
    Build a native Apple QuickTime 'meta' box (no ISO 4-byte FullBox prefix):
      meta -> hdlr(mdta) + keys + ilst
    items: list of (key_name, qt_data_type, raw_value_bytes)
      qt_data_type: 1 = UTF-8 string, 21 = BE signed int, 23 = BE float32
    """
    if not items:
        return b""
    hdlr_payload = (
        b"\x00\x00\x00\x00"  # version + flags
        + b"\x00\x00\x00\x00"  # pre_defined
        + b"mdta"                  # handler_type
        + b"\x00" * 12            # reserved
        + b"\x00"                 # empty name
    )
    hdlr_box = _qt_box(b"hdlr", hdlr_payload)

    key_chunks = [struct.pack(">II", 0, len(items))]
    ilst_chunks = []
    for idx, (key_str, dtype, val_bytes) in enumerate(items, start=1):
        kb = key_str.encode("utf-8")
        key_chunks.append(struct.pack(">I4s", 8 + len(kb), b"mdta") + kb)
        data_box = struct.pack(">I4sII", 16 + len(val_bytes), b"data", dtype, 0) + val_bytes
        ilst_chunks.append(struct.pack(">II", 8 + len(data_box), idx) + data_box)

    keys_box = _qt_box(b"keys", b"".join(key_chunks))
    ilst_box = _qt_box(b"ilst", b"".join(ilst_chunks))
    return _qt_box(b"meta", hdlr_box + keys_box + ilst_box)


def _patch_hdlr_box(
    payload: bytes, is_apple: bool, in_minf: bool, stats: dict
) -> bytes:
    """
    Rewrite QuickTime hdlr boxes cleanly:
      - In minf (Data Reference Handler): 'DataHandler' -> 'Core Media Data Handler', mfr -> 'appl'
      - In mdia (Media Handler): mfr -> 'appl', ensure Core Media Video/Audio/Metadata name
    """
    if len(payload) < 24:
        return _qt_box(b"hdlr", payload)
    ver_flags = payload[0:4]
    comp_type = payload[4:8]
    subtype = payload[8:12]
    mfr = payload[12:16]
    flags_mask = payload[16:24]
    name_tail = payload[24:]

    new_type = comp_type
    new_mfr = mfr
    new_name = name_tail

    if is_apple:
        if in_minf or comp_type == b"dhlr" or subtype in (b"alis", b"url "):
            new_type = b"dhlr"
            new_mfr = b"appl"
            # Apple QuickTime uses Pascal string (1-byte length + ASCII) for Data Handler
            lbl = b"Core Media Data Handler"
            new_name = bytes([len(lbl)]) + lbl
            stats["data_handler_patched"] += 1
        elif comp_type == b"mhlr" or subtype in (b"vide", b"soun", b"meta"):
            new_type = b"mhlr"
            new_mfr = b"appl"
            if subtype == b"vide":
                lbl = b"Core Media Video"
                new_name = bytes([len(lbl)]) + lbl
            elif subtype == b"soun":
                lbl = b"Core Media Audio"
                new_name = bytes([len(lbl)]) + lbl
            elif subtype == b"meta":
                lbl = b"Core Media Metadata"
                new_name = bytes([len(lbl)]) + lbl
            stats["vendor_patched"] += 1
    elif mfr == b"FFMP":
        new_mfr = b"\x00\x00\x00\x00"
        stats["vendor_patched"] += 1

    return _qt_box(b"hdlr", ver_flags + new_type + subtype + new_mfr + flags_mask + new_name)


def _patch_mvhd_tkhd_mdhd(
    btype: bytes,
    payload: bytes,
    mtime_delta_sec: int,
    force_sideways_matrix: bool,
    stats: dict,
) -> bytes:
    buf = bytearray(payload)
    if len(buf) < 12:
        return _qt_box(btype, bytes(buf))
    ver = buf[0]

    # 1. Offset modification_time = creation_time + clip_duration (authentic Record Stop time)
    if mtime_delta_sec > 0:
        if ver == 0 and len(buf) >= 12:
            ctime = int.from_bytes(buf[4:8], "big")
            if ctime > 0:
                buf[8:12] = min(0xFFFFFFFF, ctime + mtime_delta_sec).to_bytes(4, "big")
                stats["mtime_patched"] += 1
        elif ver == 1 and len(buf) >= 20:
            ctime = int.from_bytes(buf[4:12], "big")
            if ctime > 0:
                buf[12:20] = (ctime + mtime_delta_sec).to_bytes(8, "big")
                stats["mtime_patched"] += 1

    # 2. Fix FFmpeg's 32767 (0x7FFF) QuickTime language code -> ISO-639-2/T 'und' (0x55C4)
    if btype == b"mdhd":
        lang_off = 20 if ver == 0 else 32
        if lang_off + 2 <= len(buf):
            cur_lang = int.from_bytes(buf[lang_off : lang_off + 2], "big")
            if cur_lang != 0x55C4:
                buf[lang_off : lang_off + 2] = (0x55C4).to_bytes(2, "big")
                stats["lang_patched"] += 1

    # 3. Verify/enforce 90 deg CW display matrix on sideways portrait video track
    if btype == b"tkhd" and force_sideways_matrix:
        mat_off = 40 if ver == 0 else 52
        if mat_off + 44 <= len(buf):
            w_fp = int.from_bytes(buf[mat_off + 36 : mat_off + 40], "big")
            h_fp = int.from_bytes(buf[mat_off + 40 : mat_off + 44], "big")
            if w_fp > 0 and h_fp > 0 and bytes(buf[mat_off : mat_off + 36]) == _TKHD_IDENTITY:
                buf[mat_off : mat_off + 36] = _TKHD_ROTATE_90_CW
                stats["matrix_patched"] += 1

    return _qt_box(btype, bytes(buf))


def _patch_stsd_box(payload: bytes, is_apple: bool, stats: dict) -> bytes:
    if len(payload) < 8:
        return _qt_box(b"stsd", payload)
    ver_flags = payload[0:4]
    entry_count = payload[4:8]
    out_entries = []
    entry_pos = 8
    while entry_pos + 8 <= len(payload):
        esz = int.from_bytes(payload[entry_pos : entry_pos + 4], "big")
        etype = payload[entry_pos + 4 : entry_pos + 8]
        if esz < 8 or entry_pos + esz > len(payload):
            out_entries.append(payload[entry_pos:])
            break
        entry_bytes = bytearray(payload[entry_pos : entry_pos + esz])
        if etype in (b"avc1", b"avc3", b"hvc1", b"hev1") and len(entry_bytes) >= 86:
            # 1. Patch vendor FourCC at +20..+24 ('FFMP' -> 'appl')
            cur_vend = bytes(entry_bytes[20:24])
            if is_apple and cur_vend != b"appl":
                entry_bytes[20:24] = b"appl"
                stats["vendor_patched"] += 1
            elif not is_apple and cur_vend == b"FFMP":
                entry_bytes[20:24] = b"\x00\x00\x00\x00"
                stats["vendor_patched"] += 1

            # 2. Patch 32-byte compressorname at +50..+82
            if not is_apple:
                rep = b"\x00" * 32
            elif etype in (b"hvc1", b"hev1"):
                rep = b"\x04HEVC" + b"\x00" * 27
            else:
                rep = b"\x05H.264" + b"\x00" * 26
            entry_bytes[50:82] = rep
            stats["codec_box_patched"] += 1

            # 3. Ensure child 'colr' atom has all 3 BT.709 fields set (primaries=1, transfer=1, matrix=1)
            full_bt709_colr = _qt_box(b"colr", b"nclc" + struct.pack(">HHH", 1, 1, 1))
            child_chunks = []
            has_colr = False
            cpos = 86
            while cpos + 8 <= len(entry_bytes):
                csz = int.from_bytes(entry_bytes[cpos : cpos + 4], "big")
                ctype = bytes(entry_bytes[cpos + 4 : cpos + 8])
                if csz < 8 or cpos + csz > len(entry_bytes):
                    child_chunks.append(bytes(entry_bytes[cpos:]))
                    break
                if ctype == b"colr":
                    child_chunks.append(full_bt709_colr)
                    has_colr = True
                    stats["colr_patched"] = stats.get("colr_patched", 0) + 1
                else:
                    child_chunks.append(bytes(entry_bytes[cpos : cpos + csz]))
                cpos += csz
            if not has_colr:
                child_chunks.append(full_bt709_colr)
                stats["colr_patched"] = stats.get("colr_patched", 0) + 1

            new_entry_body = bytes(entry_bytes[8:86]) + b"".join(child_chunks)
            out_entries.append(_qt_box(etype, new_entry_body))
        else:
            out_entries.append(bytes(entry_bytes))
        entry_pos += esz
    return _qt_box(b"stsd", ver_flags + entry_count + b"".join(out_entries))


def _detect_track_subtype(trak_payload: bytes) -> bytes:
    for btype, pos, hdr, sz in _iter_boxes(trak_payload):
        if btype == b"mdia":
            mdia_pl = trak_payload[pos + hdr : pos + sz]
            for mb, mpos, mhdr, msz in _iter_boxes(mdia_pl):
                if mb == b"hdlr" and msz - mhdr >= 12:
                    return mdia_pl[mpos + mhdr + 8 : mpos + mhdr + 12]
    return b""


def _rebuild_container(
    container_type: bytes,
    payload: bytes,
    is_apple: bool,
    use_mov: bool,
    mtime_delta_sec: int,
    force_sideways_matrix: bool,
    top_meta_items: list[tuple[str, int, bytes]],
    video_meta_items: list[tuple[str, int, bytes]],
    stats: dict,
    parent_type: bytes = b"",
) -> bytes:
    out_chunks = []
    trak_subtype = _detect_track_subtype(payload) if container_type == b"trak" else b""

    for btype, pos, hdr, sz in _iter_boxes(payload):
        child_pl = payload[pos + hdr : pos + sz]

        # On Apple .MOV, drop FFmpeg's udta & old meta completely so we write clean native QuickTime meta
        if is_apple and use_mov and container_type == b"moov" and btype in (b"udta", b"meta"):
            continue
        if is_apple and use_mov and container_type == b"trak" and btype in (b"udta", b"meta"):
            continue
        # With 0 B-frames, drop any FFmpeg edit-list ('edts') on the video track so it starts at exact 0.000s
        if is_apple and use_mov and container_type == b"trak" and trak_subtype == b"vide" and btype == b"edts":
            stats["edts_removed"] = stats.get("edts_removed", 0) + 1
            continue

        if btype in (b"trak", b"mdia", b"minf", b"stbl"):
            out_chunks.append(
                _rebuild_container(
                    btype,
                    child_pl,
                    is_apple,
                    use_mov,
                    mtime_delta_sec,
                    force_sideways_matrix,
                    top_meta_items,
                    video_meta_items,
                    stats,
                    parent_type=container_type,
                )
            )
        elif btype in (b"mvhd", b"tkhd", b"mdhd"):
            out_chunks.append(
                _patch_mvhd_tkhd_mdhd(
                    btype,
                    child_pl,
                    mtime_delta_sec,
                    force_sideways_matrix=(force_sideways_matrix and trak_subtype == b"vide"),
                    stats=stats,
                )
            )
        elif btype == b"hdlr":
            out_chunks.append(
                _patch_hdlr_box(
                    child_pl,
                    is_apple=is_apple,
                    in_minf=(container_type == b"minf"),
                    stats=stats,
                )
            )
        elif btype == b"stsd":
            out_chunks.append(_patch_stsd_box(child_pl, is_apple=is_apple, stats=stats))
        else:
            out_chunks.append(payload[pos : pos + sz])

    # Place lens/focal-length tags inside the VIDEO track's own 'meta' box (just like real iPhones)
    if is_apple and use_mov and container_type == b"trak" and trak_subtype == b"vide" and video_meta_items:
        out_chunks.append(_build_qt_meta_atom(video_meta_items))
        stats["video_meta_written"] += 1

    # Place Apple device/date/UUID/full-frame-rate/GPS tags directly in moov/meta (NOT udta!)
    if is_apple and use_mov and container_type == b"moov" and top_meta_items:
        out_chunks.append(_build_qt_meta_atom(top_meta_items))
        stats["moov_meta_written"] += 1

    return _qt_box(container_type, b"".join(out_chunks))


def scrub_video_leaks(
    file_path: str,
    is_apple: bool = True,
    use_mov: bool = True,
    duration_sec: float = 0.0,
    force_sideways_matrix: bool = False,
    top_meta_items: list[tuple[str, int, bytes]] | None = None,
    video_meta_items: list[tuple[str, int, bytes]] | None = None,
) -> dict:
    """
    Post-FFmpeg QuickTime binary rebuilder + mdat scrubber:
    1. When moov is at the end (native iPhone layout), cleanly rebuilds moov without breaking mdat offsets:
       - Moves Apple tags out of udta directly into moov/meta (zero CreationTime .000000Z tag!)
       - Places lens & 35mm focal length tags inside moov/trak[vide]/meta
       - Rewrites 'DataHandler' -> 'Core Media Data Handler' (mfr 'appl')
       - Fixes mdhd language 32767 -> 'und' (0x55C4) on every track
       - Patches avc1/hvc1 vendor 'FFMP' -> 'appl' and compressor -> 'H.264' / 'HEVC'
       - Offsets mvhd/tkhd/mdhd modification_time = creation_time + duration
       - Enforces tkhd 90 deg CW display matrix on sideways portrait clips
    2. Zeroes FFmpeg's AAC EXT_FILL 'Lavc...' strings inside mdat in-place.
    3. Audits the finished file for Lavf / Lavc / x264 / x265 / FFMP / DataHandler leaks.
    """
    stats = {
        "ftyp_patched": 0,
        "vendor_patched": 0,
        "codec_box_patched": 0,
        "data_handler_patched": 0,
        "lang_patched": 0,
        "mtime_patched": 0,
        "matrix_patched": 0,
        "moov_meta_written": 0,
        "video_meta_written": 0,
        "aac_lavc_scrubbed": 0,
        "remaining_leaks": 0,
    }
    if not os.path.isfile(file_path) or os.path.getsize(file_path) < 32:
        return stats

    mtime_delta = max(1, int(round(duration_sec))) if duration_sec > 0.2 else 0

    # Step 1: Locate top-level boxes; verify whether moov sits after all mdat boxes
    top_boxes = []
    file_size = os.path.getsize(file_path)
    with open(file_path, "rb") as fh:
        pos = 0
        while pos + 8 <= file_size:
            fh.seek(pos)
            head = fh.read(16)
            if len(head) < 8:
                break
            sz = int.from_bytes(head[0:4], "big")
            btype = head[4:8]
            hdr = 8
            if sz == 1 and len(head) >= 16:
                sz = int.from_bytes(head[8:16], "big")
                hdr = 16
            elif sz == 0:
                sz = file_size - pos
            if sz < hdr or pos + sz > file_size:
                break
            top_boxes.append((btype, pos, hdr, sz))
            pos += sz

    ftyp_entry = None
    moov_entry = None
    last_mdat_end = 0
    for btype, pos, hdr, sz in top_boxes:
        if btype == b"ftyp":
            ftyp_entry = (pos, hdr, sz)
        elif btype == b"mdat":
            last_mdat_end = max(last_mdat_end, pos + sz)
        elif btype == b"moov":
            moov_entry = (pos, hdr, sz)

    # Patch QuickTime ftyp minor_version: FFmpeg writes 512 (0x00000200), real iPhone writes 0
    if is_apple and use_mov and ftyp_entry and ftyp_entry[2] >= 16:
        f_pos = ftyp_entry[0]
        with open(file_path, "r+b") as fh:
            fh.seek(f_pos + 12)
            cur_minor = fh.read(4)
            if cur_minor != b"\x00\x00\x00\x00":
                fh.seek(f_pos + 12)
                fh.write(b"\x00\x00\x00\x00")
                fh.flush()
                stats["ftyp_patched"] += 1

    # Rebuild moov cleanly whenever moov is at the end (zero mdat chunk offset shifts!)
    if moov_entry and moov_entry[0] >= last_mdat_end:
        m_pos, m_hdr, m_sz = moov_entry
        with open(file_path, "r+b") as fh:
            fh.seek(m_pos + m_hdr)
            moov_payload = fh.read(m_sz - m_hdr)
            trailing_tail = fh.read()  # Any trailing box after moov (rare)

            new_moov = _rebuild_container(
                b"moov",
                moov_payload,
                is_apple=is_apple,
                use_mov=use_mov,
                mtime_delta_sec=mtime_delta,
                force_sideways_matrix=force_sideways_matrix,
                top_meta_items=top_meta_items or [],
                video_meta_items=video_meta_items or [],
                stats=stats,
            )

            fh.seek(m_pos)
            fh.write(new_moov)
            if trailing_tail:
                fh.write(trailing_tail)
            fh.truncate()
            fh.flush()

    # Step 2: Scrub AAC fill-element 'Lavc...' bytes inside mdat in-place + full leak audit
    with open(file_path, "r+b") as fh:
        with mmap.mmap(fh.fileno(), 0) as mm:
            total = len(mm)
            pos = 0
            while pos + 8 <= total:
                sz = int.from_bytes(mm[pos : pos + 4], "big")
                btype = mm[pos + 4 : pos + 8]
                hdr = 8
                if sz == 1 and pos + 16 <= total:
                    sz = int.from_bytes(mm[pos + 8 : pos + 16], "big")
                    hdr = 16
                elif sz == 0:
                    sz = total - pos
                if sz < hdr or pos + sz > total:
                    break

                if btype == b"mdat":
                    chunk_pos = pos + hdr
                    mdat_end = pos + sz
                    while chunk_pos < mdat_end:
                        win_end = min(mdat_end, chunk_pos + 1024 * 1024)
                        window = mm[chunk_pos:win_end]
                        for m in _AAC_LAVC_RE.finditer(window):
                            abs_s = chunk_pos + m.start()
                            abs_e = chunk_pos + m.end()
                            if abs_s > pos + hdr and mm[abs_s - 1] == 0:
                                mm[abs_s:abs_e] = b"\x00" * (abs_e - abs_s)
                                stats["aac_lavc_scrubbed"] += 1
                        if win_end == mdat_end:
                            break
                        chunk_pos = win_end - 32
                pos += sz

            mm.flush()

            leaks = 0
            scan_pos = 0
            needles = (b"Lavf", b"Lavc", b"x264 - core", b"x265", b"FFMP", b"DataHandler")
            while scan_pos < total:
                win_end = min(total, scan_pos + 1024 * 1024)
                window = mm[scan_pos:win_end]
                for ndl in needles:
                    if ndl in window:
                        leaks += 1
                if win_end == total:
                    break
                scan_pos = win_end - 32
            stats["remaining_leaks"] = leaks

    return stats


def parse_float(val, default: float, min_v: float, max_v: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return max(min_v, min(max_v, num))


def parse_int(val, default: int, min_v: int, max_v: int) -> int:
    try:
        num = int(float(val))
    except (TypeError, ValueError):
        return default
    return max(min_v, min(max_v, num))


def clean_meta(val: str) -> str:
    if not val:
        return ""
    return val.replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()[:80]


def sanitize_filename(name: str, default_ext: str) -> str:
    base = os.path.basename((name or "").strip())
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._")
    if not base:
        return ""
    root, ext = os.path.splitext(base)
    if not root:
        return ""
    if ext.lower() not in {".mp4", ".mov"}:
        ext = default_ext
    return f"{root[:60]}{ext}"


def format_iso6709(lat: float, lon: float, alt: float | None = None) -> str:
    lat_str = f"{lat:+08.4f}"
    lon_str = f"{lon:+09.4f}"
    if alt is not None:
        return f"{lat_str}{lon_str}{alt:+08.3f}/"
    return f"{lat_str}{lon_str}/"


def resolve_target_dimensions(orig_w: int, orig_h: int, output_res: str) -> tuple[int, int]:
    """Always snap to clean authentic iPhone dimensions (1080p default, never odd cropped sizes)."""
    if orig_w <= 0 or orig_h <= 0:
        return (1080, 1920) if output_res == "1080p" else (720, 1280)

    even_w = (orig_w // 2) * 2
    even_h = (orig_h // 2) * 2
    if output_res == "keep":
        return even_w, even_h

    ratio = even_w / max(1, even_h)
    if output_res == "720p":
        if ratio < 0.72:
            return (720, 1280)
        if ratio < 0.92:
            return (720, 900)
        if ratio <= 1.10:
            return (720, 720)
        return (1280, 720)

    # Default "1080p": authentic iPhone Full HD
    if ratio < 0.72:
        return (1080, 1920)
    if ratio < 0.92:
        return (1080, 1350)
    if ratio <= 1.10:
        return (1080, 1080)
    return (1920, 1080)


def cleanup_old_batches(keep_id: str | None = None) -> None:
    if not os.path.isdir(BATCH_ROOT):
        return
    now = time.time()
    entries = []
    for name in os.listdir(BATCH_ROOT):
        full = os.path.join(BATCH_ROOT, name)
        if not os.path.isdir(full):
            continue
        try:
            mtime = os.path.getmtime(full)
        except OSError:
            continue
        if name != keep_id and (now - mtime) > BATCH_TTL_SECONDS:
            shutil.rmtree(full, ignore_errors=True)
        else:
            entries.append((mtime, name, full))

    entries.sort(reverse=True)
    kept = 0
    for _, name, full in entries:
        if name == keep_id:
            kept += 1
            continue
        if kept >= MAX_STORED_BATCHES:
            shutil.rmtree(full, ignore_errors=True)
        else:
            kept += 1


def resolve_recording_time(form: dict, city_tz_minutes: int | None) -> tuple[datetime | None, int]:
    time_mode = form.get("time_mode", "daytime")
    tz_raw = form.get("tz_offset", "auto")
    if tz_raw == "auto":
        if city_tz_minutes is not None:
            tz_minutes = city_tz_minutes
        else:
            tz_minutes = parse_int(form.get("browser_tz_offset"), 0, -720, 840)
    else:
        tz_minutes = parse_int(tz_raw, 0, -720, 840)

    tz = timezone(timedelta(minutes=tz_minutes))
    now_local = datetime.now(tz)

    if time_mode == "strip":
        return None, tz_minutes
    if time_mode == "now":
        return now_local, tz_minutes
    if time_mode == "custom":
        raw_dt = (form.get("custom_datetime") or "").strip()
        if raw_dt:
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
                try:
                    parsed = datetime.strptime(raw_dt, fmt)
                    offset_sec = parse_int(form.get("_batch_time_jitter_sec"), 0, -7200, 7200)
                    return parsed.replace(tzinfo=tz) + timedelta(seconds=offset_sec), tz_minutes
                except ValueError:
                    continue
        return now_local, tz_minutes

    if time_mode == "daytime":
        # Pick a realistic local daylight hour (09:30–17:45) in the target timezone, always in the past
        today_start = now_local.replace(hour=9, minute=30, second=0, microsecond=0)
        today_end = now_local.replace(hour=17, minute=45, second=0, microsecond=0)
        latest_today = min(now_local - timedelta(minutes=15), today_end)
        if latest_today >= today_start + timedelta(minutes=20):
            span_sec = int((latest_today - today_start).total_seconds())
            base_dt = today_start + timedelta(seconds=random.randint(0, max(60, span_sec)))
        else:
            # Target timezone is still early morning (e.g. 5 AM in Florida) -> use yesterday afternoon
            yday_start = (now_local - timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
            yday_end = (now_local - timedelta(days=1)).replace(hour=17, minute=45, second=0, microsecond=0)
            span_sec = int((yday_end - yday_start).total_seconds())
            base_dt = yday_start + timedelta(seconds=random.randint(0, max(60, span_sec)))
        return base_dt, tz_minutes

    mins_ago = parse_int(form.get("_batch_mins_ago"), random.randint(15, 420), 5, 1440)
    secs_ago = random.randint(0, 59)
    return now_local - timedelta(minutes=mins_ago, seconds=secs_ago), tz_minutes


def resolve_location(form: dict) -> tuple[str, float | None, float | None, float | None, int | None]:
    loc_preset = form.get("location_preset", "off")
    add_jitter = form.get("gps_jitter") == "on"

    if loc_preset == "off":
        return "Off", None, None, None, None

    if loc_preset in CITY_PRESETS:
        label, lat, lon, alt, tz_mins = CITY_PRESETS[loc_preset]
    elif loc_preset == "custom":
        lat = parse_float(form.get("custom_lat"), 0.0, -90.0, 90.0)
        lon = parse_float(form.get("custom_lon"), 0.0, -180.0, 180.0)
        alt = parse_float(form.get("custom_alt"), 15.0, -500.0, 9000.0)
        label = f"{lat:.4f}, {lon:.4f}"
        tz_mins = None
    else:
        return "Off", None, None, None, None

    if add_jitter:
        lat = max(-90.0, min(90.0, lat + random.uniform(-0.0028, 0.0028)))
        lon = max(-180.0, min(180.0, lon + random.uniform(-0.0035, 0.0035)))
        alt = max(0.0, alt + random.uniform(-3.0, 5.0))

    return label, lat, lon, alt, tz_mins


def probe_video(path: str) -> dict:
    meta = {
        "has_audio": False,
        "duration": 0.0,
        "video_duration": 0.0,
        "audio_duration": 0.0,
        "width": 0,
        "height": 0,
        "sample_rate": 44100,
        "video_codec": "",
        "audio_codec": "",
        "pix_fmt": "yuv420p",
        "bit_rate": 0,
        "color_transfer": "",
        "color_primaries": "",
        "audio_channels": 0,
    }
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-print_format", "json",
            "-show_format", "-show_streams",
            path,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return meta
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        return meta

    streams = info.get("streams", [])
    for s in streams:
        ctype = s.get("codec_type")
        if ctype == "video" and meta["width"] == 0:
            w = int(s.get("width") or 0)
            h = int(s.get("height") or 0)
            rotation = 0
            tag_rot = s.get("tags", {}).get("rotate")
            if tag_rot is not None:
                try:
                    rotation = int(float(tag_rot))
                except ValueError:
                    rotation = 0
            for sd in s.get("side_data_list", []):
                if "rotation" in sd:
                    try:
                        rotation = int(float(sd["rotation"]))
                    except ValueError:
                        pass
            if abs(rotation) % 180 == 90:
                w, h = h, w
            meta["width"] = w
            meta["height"] = h
            meta["video_codec"] = (s.get("codec_name") or "").lower()
            meta["pix_fmt"] = (s.get("pix_fmt") or "yuv420p").lower()
            meta["color_transfer"] = (s.get("color_transfer") or "").lower()
            meta["color_primaries"] = (s.get("color_primaries") or "").lower()
            vbr = s.get("bit_rate")
            if vbr:
                try:
                    meta["bit_rate"] = int(vbr)
                except ValueError:
                    pass
            vd = s.get("duration")
            if vd:
                try:
                    meta["video_duration"] = float(vd)
                except ValueError:
                    pass
        elif ctype == "audio" and not meta["has_audio"]:
            meta["has_audio"] = True
            meta["audio_codec"] = (s.get("codec_name") or "").lower()
            try:
                meta["audio_channels"] = int(s.get("channels") or 0)
            except (TypeError, ValueError):
                meta["audio_channels"] = 0
            sr = s.get("sample_rate")
            if sr:
                try:
                    sr_val = int(sr)
                    if 8000 <= sr_val <= 192000:
                        meta["sample_rate"] = sr_val
                except ValueError:
                    pass
            ad = s.get("duration")
            if ad:
                try:
                    meta["audio_duration"] = float(ad)
                except ValueError:
                    pass

    fmt_dur = info.get("format", {}).get("duration")
    if fmt_dur:
        try:
            meta["duration"] = float(fmt_dur)
        except ValueError:
            pass
    return meta


def generate_batch_configs(base_form: dict, count: int, mirrored_count: int, intensity: str) -> list[dict]:
    """Build `count` unique AI-hiding variant configs keeping a cohesive visual theme."""
    count = max(1, min(10, count))
    mirrored_count = max(0, min(count, mirrored_count))

    mirror_flags = [True] * mirrored_count + [False] * (count - mirrored_count)
    random.shuffle(mirror_flags)

    profiles = {
        "crisp": {
            "grain": (0, 0),
            "vignette": (0.0, 0.0),
            "crop": (0.0, 0.0),
            "rot": (0.0, 0.0),
            "drift": (0, 0),
            "resample": [100],
            "shutter": (0.0, 0.0),
            "ca": [0],
            "lens": (0.0, 0.0),
            "split": (0.0, 0.0),
            "bright": (-0.005, 0.006),
            "contrast": (0.995, 1.015),
            "sat": (0.995, 1.015),
            "sharpen": (0.0, 0.0),
            "speed": (0.992, 1.012),
            "trim": (0.0, 0.12),
            "pitch": (0.0, 0.5),
            "lowpass": [20000],
            "crf": (13, 14),
        },
        "stealth": {
            "grain": (3, 6),
            "vignette": (0.05, 0.12),
            "crop": (1.0, 2.0),
            "rot": (0.2, 0.5),
            "drift": (0, 1),
            "resample": [95, 100],
            "shutter": (0.0, 0.06),
            "ca": [0, 1],
            "lens": (0.0, 0.008),
            "split": (0.01, 0.025),
            "bright": (-0.012, 0.015),
            "contrast": (0.98, 1.04),
            "sat": (0.98, 1.04),
            "sharpen": (0.1, 0.4),
            "speed": (0.985, 1.030),
            "trim": (0.05, 0.25),
            "pitch": (0.5, 1.5),
            "lowpass": [15000, 16000],
            "crf": (15, 16),
        },
        "balanced": {
            "grain": (5, 8),
            "vignette": (0.08, 0.18),
            "crop": (1.5, 3.0),
            "rot": (0.4, 0.9),
            "drift": (1, 2),
            "resample": [90, 95],
            "shutter": (0.06, 0.12),
            "ca": [1],
            "lens": (0.008, 0.014),
            "split": (0.015, 0.035),
            "bright": (-0.018, 0.020),
            "contrast": (0.97, 1.05),
            "sat": (0.97, 1.06),
            "sharpen": (0.0, 0.4),
            "speed": (0.975, 1.035),
            "trim": (0.08, 0.30),
            "pitch": (0.5, 2.0),
            "lowpass": [14000, 15000],
            "crf": (15, 17),
        },
        "max": {
            "grain": (9, 13),
            "vignette": (0.14, 0.25),
            "crop": (2.0, 4.0),
            "rot": (0.6, 1.3),
            "drift": (1, 3),
            "resample": [82, 86, 90],
            "shutter": (0.14, 0.22),
            "ca": [1],
            "lens": (0.012, 0.022),
            "split": (0.025, 0.050),
            "bright": (-0.024, 0.025),
            "contrast": (0.96, 1.07),
            "sat": (0.96, 1.07),
            "sharpen": (-0.1, 0.5),
            "speed": (0.965, 1.040),
            "trim": (0.10, 0.40),
            "pitch": (1.0, 2.0),
            "lowpass": [13000, 14000],
            "crf": (16, 17),
        },
    }
    p = profiles.get(intensity, profiles["crisp"])

    mix_devices = base_form.get("mix_devices") == "on"
    remove_audio = base_form.get("remove_audio") == "on"
    base_device = base_form.get("device_preset", "iphone16pro")
    native_mov = base_form.get("native_mov", "on") == "on"
    iphone_sideways = base_form.get("iphone_sideways", "on") == "on"
    graft_donor = base_form.get("graft_donor", "on") == "on"
    video_codec = base_form.get("video_codec", "h264")
    output_res = base_form.get("output_res", "keep")
    bitrate_cap = base_form.get("bitrate_cap", "crf_unlim")
    location_preset = base_form.get("location_preset", "off")
    gps_jitter = base_form.get("gps_jitter") == "on"
    time_mode = base_form.get("time_mode", "daytime")
    tz_offset = base_form.get("tz_offset", "auto")
    browser_tz = base_form.get("browser_tz_offset", "0")
    custom_dt = base_form.get("custom_datetime", "")
    custom_lat = base_form.get("custom_lat", "")
    custom_lon = base_form.get("custom_lon", "")
    custom_alt = base_form.get("custom_alt", "")

    speed_lo, speed_hi = p["speed"]
    used_img_nums: set[int] = set()
    used_mins_ago: list[int] = []
    cur_min = random.randint(15, 45)
    for _ in range(count):
        used_mins_ago.append(cur_min)
        cur_min += random.randint(25, 75)
    random.shuffle(used_mins_ago)

    variants: list[dict] = []
    for i in range(count):
        rot_sign = 1 if (i % 2 == 0) else -1
        if random.random() < 0.25:
            rot_sign *= -1
        pitch_sign = -1 if (i % 2 == 0) else 1

        speed_val = round(random.uniform(speed_lo, speed_hi), 3)
        if abs(speed_val - 1.0) < 0.008:
            speed_val = round(1.0 + (0.012 if i % 2 == 0 else -0.012), 3)

        if mix_devices:
            dev_key = MIX_DEVICE_KEYS[i % len(MIX_DEVICE_KEYS)]
            d_make, d_model, d_soft_default, _, _, _, compat_os = DEVICE_PRESETS[dev_key]
            # Pick realistic current/recent iOS appropriate to that hardware generation
            pool = [v for v in compat_os if v.startswith(("27.", "26."))] or compat_os
            d_soft = random.choice(pool[:4]) if pool else d_soft_default
        else:
            dev_key = base_device
            if dev_key in DEVICE_PRESETS:
                d_make, d_model, d_soft_default, _, _, _, _ = DEVICE_PRESETS[dev_key]
                d_soft = enforce_device_software(dev_key, base_form.get("meta_software", ""))
            else:
                d_make = base_form.get("meta_make", "")
                d_model = base_form.get("meta_model", "")
                d_soft = base_form.get("meta_software", "")

        img_num = random.randint(1042, 9889)
        while img_num in used_img_nums:
            img_num = random.randint(1042, 9889)
        used_img_nums.add(img_num)

        grain_val = random.randint(p["grain"][0], p["grain"][1])
        grain_style = "cmos" if random.random() < 0.85 else "uniform"

        v_bitrate = bitrate_cap

        cfg = {
            "grain": str(grain_val),
            "grain_style": grain_style,
            "temporal_grain": "on",
            "vignette": f"{round(random.uniform(*p['vignette']), 2):.2f}",
            "crop_pct": f"{round(random.uniform(*p['crop']), 1):.1f}",
            "brightness": f"{round(random.uniform(*p['bright']), 3):.3f}",
            "contrast": f"{round(random.uniform(*p['contrast']), 2):.2f}",
            "saturation": f"{round(random.uniform(*p['sat']), 2):.2f}",
            "sharpen": f"{round(random.uniform(*p['sharpen']), 1):.1f}",
            "hflip": "on" if mirror_flags[i] else "off",
            "shutter_blur": f"{round(random.uniform(*p['shutter']), 2):.2f}",
            "chroma_shift": str(random.choice(p["ca"])),
            "_ca_sign": str(1 if (i % 2 == 0) else -1),
            "lens_curve": f"{round(random.uniform(*p['lens']), 3):.3f}",
            "split_tone": f"{round(random.uniform(*p['split']), 3):.3f}",
            "bitrate_cap": v_bitrate,
            "output_res": output_res,
            "rotate_deg": f"{round(rot_sign * random.uniform(*p['rot']), 1):.1f}",
            "drift_px": str(random.randint(*p["drift"])),
            "_drift_fx": f"{round(random.uniform(1.2, 2.3), 2):.2f}",
            "_drift_fy": f"{round(random.uniform(1.0, 2.0), 2):.2f}",
            "_drift_px": f"{round(random.uniform(0.0, 6.28), 2):.2f}",
            "_drift_py": f"{round(random.uniform(0.0, 6.28), 2):.2f}",
            "resample_pct": str(random.choice(p["resample"])),
            "target_fps": "orig" if intensity == "crisp" else "30",
            "speed": f"{speed_val:.3f}",
            "trim_start": f"{round(random.uniform(*p['trim']), 2):.2f}",
            "trim_end": f"{round(random.uniform(*p['trim']), 2):.2f}",
            "audio_pitch": f"{round(pitch_sign * random.uniform(*p['pitch']), 1):.1f}",
            "audio_lowpass": str(random.choice(p["lowpass"])),
            "audio_tweak": "on",
            "ambient_noise": "on",
            "_ambient_amp": f"{round(random.uniform(0.0012, 0.0024), 4):.4f}",
            "remove_audio": "on" if remove_audio else "off",
            "device_preset": dev_key,
            "meta_make": d_make,
            "meta_model": d_model,
            "meta_software": d_soft,
            "native_mov": "on" if native_mov else "off",
            "iphone_sideways": "on" if iphone_sideways else "off",
            "graft_donor": "on" if graft_donor else "off",
            "video_codec": video_codec,
            "custom_filename": "",
            "_img_num": str(img_num),
            "location_preset": location_preset,
            "gps_jitter": "on" if (gps_jitter or location_preset != "off") else "off",
            "custom_lat": custom_lat,
            "custom_lon": custom_lon,
            "custom_alt": custom_alt,
            "time_mode": time_mode,
            "tz_offset": tz_offset,
            "browser_tz_offset": browser_tz,
            "custom_datetime": custom_dt,
            "_batch_mins_ago": str(used_mins_ago[i]),
            "_batch_time_jitter_sec": str((i - count // 2) * random.randint(180, 540)),
            "strip_x264_sei": "on",
            "clean_container": "on",
            "crf": str(random.randint(*p["crf"])),
        }
        variants.append(cfg)

    return variants


def build_ffmpeg_command(
    inp: str,
    out_dir: str,
    uid: str,
    form: dict,
    video_info: dict,
    donor_info: dict | None = None,
) -> tuple[list[str], dict]:
    """Build FFmpeg command + execution metadata dict."""
    # --- FAST PATH: 100% Lossless Stream Copy (Zero quality drop, strips all metadata & AI/C2PA tags) ---
    if form.get("lossless_copy") == "on":
        remove_audio = form.get("remove_audio") == "on"
        keep_audio = (not remove_audio) and video_info.get("has_audio", False)
        vcodec = (video_info.get("video_codec") or "").lower()
        acodec = (video_info.get("audio_codec") or "").lower()
        can_vcopy = vcodec in {"h264", "hevc", "h265"}
        can_acopy = acodec in {"aac", "mp3", "alac", ""}

        outp = os.path.join(out_dir, f"{uid}.mp4")
        custom_name = sanitize_filename(form.get("custom_filename", ""), ".mp4")
        img_num = parse_int(form.get("_img_num"), random.randint(1024, 9899), 1000, 9999)
        download_name = custom_name if custom_name else f"VID_{datetime.now(timezone.utc).strftime('%Y%m%d')}_{img_num}.mp4"
        if not download_name.lower().endswith(".mp4"):
            download_name = os.path.splitext(download_name)[0] + ".mp4"

        cmd = ["ffmpeg", "-y", "-i", inp, "-map", "0:v:0"]
        if keep_audio:
            cmd.extend(["-map", "0:a:0?"])
        else:
            cmd.append("-an")

        if can_vcopy:
            cmd.extend(["-c:v", "copy"])
            if vcodec in {"hevc", "h265"}:
                cmd.extend(["-tag:v", "hvc1"])
        else:
            cmd.extend(["-c:v", "libx264", "-crf", "14", "-preset", "veryfast", "-pix_fmt", "yuv420p"])

        if keep_audio:
            if can_acopy:
                cmd.extend(["-c:a", "copy"])
            else:
                cmd.extend(["-c:a", "aac", "-b:a", "256k"])

        cmd.extend([
            "-map_metadata", "-1",
            "-map_metadata:s:v", "-1",
            "-map_chapters", "-1",
            "-movflags", "+faststart",
            "-f", "mp4", outp,
        ])
        if keep_audio:
            cmd.insert(-2, "-map_metadata:s:a")
            cmd.insert(-2, "-1")

        w = video_info.get("width", 0)
        h = video_info.get("height", 0)
        res_str = f"{w}x{h}" if (w and h) else "Original"
        summary = {
            "filename": download_name,
            "mirrored": False,
            "device": "Stripped (Clean IG-Safe MP4)",
            "lens": "-",
            "location": "Off",
            "recorded": "Stripped",
            "geometry": "Untouched (0% loss)",
            "physics": "100% Lossless Stream Copy" if can_vcopy else "CRF 14 Visually Lossless",
            "resample": f"Original ({res_str})",
            "grain": "0 (Original)",
            "fps_speed": "1.000x / Original fps",
            "audio": "Original (Lossless Copy)" if (keep_audio and can_acopy) else ("256k AAC" if keep_audio else "Removed"),
            "container": "MP4 (+faststart • Clean Metadata)",
            "crf": "Lossless" if can_vcopy else 14,
            "donor_tracks": 0,
        }
        ctx = {
            "outp": outp,
            "out_mime": "video/mp4",
            "download_name": download_name,
            "is_apple_clean": False,
            "use_mov": False,
            "clean_container": False,  # NEVER binary-patch clean MP4 exports!
            "expected_out_dur": video_info.get("duration", 0.0),
            "sideways_active": False,
            "used_donor": False,
            "top_meta_items": [],
            "video_meta_items": [],
            "summary": summary,
        }
        return cmd, ctx

    grain = parse_int(form.get("grain"), 0, 0, 20)
    grain_style = form.get("grain_style", "cmos")
    temporal_grain = form.get("temporal_grain", "on") == "on"
    crop_pct = parse_float(form.get("crop_pct"), 0.0, 0.0, 6.0)
    bright = parse_float(form.get("brightness"), 0.0, -0.10, 0.10)
    contrast = parse_float(form.get("contrast"), 1.0, 0.90, 1.15)
    saturation = parse_float(form.get("saturation"), 1.0, 0.90, 1.20)
    sharpen = parse_float(form.get("sharpen"), 0.0, -1.0, 1.5)
    vignette = parse_float(form.get("vignette"), 0.0, 0.0, 0.45)
    hflip = form.get("hflip") == "on"

    shutter_blur = parse_float(form.get("shutter_blur"), 0.0, 0.0, 0.45)
    chroma_shift = parse_int(form.get("chroma_shift"), 0, 0, 2)
    ca_sign = -1 if str(form.get("_ca_sign", "1")) == "-1" else 1
    lens_curve = parse_float(form.get("lens_curve"), 0.0, 0.0, 0.04)
    split_tone = parse_float(form.get("split_tone"), 0.0, 0.0, 0.10)

    bitrate_key = form.get("bitrate_cap", "crf_unlim")
    if bitrate_key not in BITRATE_PROFILES:
        bitrate_key = "crf_unlim"
    target_bv, maxrate, bufsize = BITRATE_PROFILES[bitrate_key]

    output_res = form.get("output_res", "keep")
    if output_res not in {"1080p", "720p", "keep"}:
        output_res = "keep"

    rotate_deg = parse_float(form.get("rotate_deg"), 0.0, -2.5, 2.5)
    drift_px = parse_int(form.get("drift_px"), 0, 0, 5)
    drift_fx = parse_float(form.get("_drift_fx"), 1.7, 0.8, 3.0)
    drift_fy = parse_float(form.get("_drift_fy"), 1.3, 0.8, 3.0)
    drift_phase_x = parse_float(form.get("_drift_px"), 0.0, 0.0, 6.28)
    drift_phase_y = parse_float(form.get("_drift_py"), 0.0, 0.0, 6.28)
    resample_pct = parse_int(form.get("resample_pct"), 100, 70, 100)
    fps_key = form.get("target_fps", "30")
    if fps_key not in FPS_OPTIONS:
        fps_key = "30"
    target_fps = FPS_OPTIONS[fps_key]

    speed = parse_float(form.get("speed"), 1.02, 0.95, 1.05)
    trim_start = parse_float(form.get("trim_start"), 0.1, 0.0, 1.0)
    trim_end = parse_float(form.get("trim_end"), 0.1, 0.0, 1.0)
    audio_pitch = parse_float(form.get("audio_pitch"), 1.0, -3.0, 3.0)
    audio_lowpass = parse_int(form.get("audio_lowpass"), 15000, 12000, 20000)
    audio_tweak = form.get("audio_tweak") == "on"
    ambient_noise = form.get("ambient_noise") == "on"
    ambient_amp = parse_float(form.get("_ambient_amp"), 0.0016, 0.0005, 0.005)
    remove_audio = form.get("remove_audio") == "on"

    # Metadata & Device (2026 iOS 26.x defaults)
    device_preset = form.get("device_preset", "iphone16pro")
    lens_model = ""
    focal35 = ""
    if device_preset in DEVICE_PRESETS:
        d_make, d_model, d_soft, lens_model, focal35, _, _ = DEVICE_PRESETS[device_preset]
        meta_make = clean_meta(form.get("meta_make") or d_make)
        meta_model = clean_meta(form.get("meta_model") or d_model)
        meta_software = enforce_device_software(device_preset, form.get("meta_software") or d_soft)
    elif device_preset == "custom":
        meta_make = clean_meta(form.get("meta_make", ""))
        meta_model = clean_meta(form.get("meta_model", ""))
        meta_software = clean_meta(form.get("meta_software", ""))
    else:
        device_preset = "strip"
        meta_make = meta_model = meta_software = ""

    is_apple = device_preset != "strip" and meta_make.lower() == "apple"
    is_samsung = device_preset != "strip" and meta_make.lower() == "samsung"

    clean_container = form.get("clean_container", "on") == "on"
    strip_x264_sei = form.get("strip_x264_sei", "on") == "on"
    native_mov = form.get("native_mov", "on") == "on"
    iphone_sideways = form.get("iphone_sideways", "on") == "on"
    graft_donor = form.get("graft_donor", "on") == "on"
    req_codec = (form.get("video_codec") or "h264").lower()
    use_hevc = (req_codec == "hevc") and has_hevc_encoder()
    crf = parse_int(form.get("crf"), 16, 12, 28)

    loc_label, lat, lon, alt, city_tz_mins = resolve_location(form)
    rec_dt, tz_minutes = resolve_recording_time(form, city_tz_mins)

    use_mov = is_apple and native_mov
    out_ext = ".mov" if use_mov else ".mp4"
    out_mime = "video/quicktime" if use_mov else "video/mp4"
    outp = os.path.join(out_dir, f"{uid}{out_ext}")

    custom_name = sanitize_filename(form.get("custom_filename", ""), out_ext)
    img_num = parse_int(form.get("_img_num"), random.randint(1024, 9899), 1000, 9999)
    if custom_name:
        download_name = custom_name
        if download_name.lower().endswith(".mov"):
            use_mov = True
            out_ext = ".mov"
            out_mime = "video/quicktime"
            outp = os.path.join(out_dir, f"{uid}.mov")
        elif download_name.lower().endswith(".mp4"):
            use_mov = False
            out_ext = ".mp4"
            out_mime = "video/mp4"
            outp = os.path.join(out_dir, f"{uid}.mp4")
    else:
        if is_apple:
            download_name = f"IMG_{img_num}.{'MOV' if use_mov else 'MP4'}"
        elif is_samsung:
            ts_ref = rec_dt if rec_dt else datetime.now(timezone.utc)
            download_name = f"{ts_ref.strftime('%Y%m%d_%H%M%S')}.mp4"
        else:
            ts_ref = rec_dt if rec_dt else datetime.now(timezone.utc)
            download_name = f"VID_{ts_ref.strftime('%Y%m%d')}_{img_num}.mp4"

    video_has_audio = video_info["has_audio"]
    keep_audio = (not remove_audio) and video_has_audio
    raw_fmt_dur = video_info.get("duration", 0.0)
    raw_v_dur = video_info.get("video_duration", 0.0) or raw_fmt_dur
    raw_a_dur = video_info.get("audio_duration", 0.0)
    # Match video length to audio length when source audio is shorter (prevents silent tail giveaway)
    if keep_audio and raw_a_dur > 0.5 and raw_v_dur > 0.5:
        duration = min(raw_v_dur, raw_a_dur)
    else:
        duration = raw_v_dur or raw_fmt_dur

    orig_w = video_info["width"]
    orig_h = video_info["height"]
    sample_rate = video_info["sample_rate"]
    target_w, target_h = resolve_target_dimensions(orig_w, orig_h, output_res)

    applied_trim_start = 0.0
    applied_trim_end = 0.0
    if duration > 1.0 and (trim_start > 0 or trim_end > 0):
        max_total_trim = max(0.0, duration - 0.5)
        if trim_start + trim_end > max_total_trim:
            ratio = max_total_trim / (trim_start + trim_end)
            applied_trim_start = round(trim_start * ratio, 2)
            applied_trim_end = round(trim_end * ratio, 2)
        else:
            applied_trim_start = round(trim_start, 2)
            applied_trim_end = round(trim_end, 2)

    trimmed_dur = max(0.5, duration - applied_trim_start - applied_trim_end) if duration > 0 else 0.0
    expected_out_dur = round(trimmed_dur / speed, 3) if trimmed_dur > 0 else 0.0

    # Sideways iPhone encoding applies to Apple .MOV vertical videos (height > width)
    is_portrait_out = target_h > target_w
    sideways_active = use_mov and is_apple and iphone_sideways and is_portrait_out

    # Steady 1-second GOP spacing matching Apple VideoToolbox
    gop = 60 if fps_key == "60" else (24 if fps_key in {"24", "23.976"} else 30)

    vf_parts = []

    # 0. Keep up to 4K intact unless output_res forces 1080p/720p
    if output_res != "keep" and max(orig_w, orig_h) > 1920:
        vf_parts.append("scale='if(gte(iw,ih),1920,-2)':'if(gte(iw,ih),-2,1920)':flags=lanczos")

    # 0b. HDR (HLG/PQ, e.g. iPhone HDR) -> normal BT.709 colours so exports aren't washed out
    hdr_src = hdr_kind(video_info)
    hdr_filter = hdr_to_sdr_filter(video_info)
    if hdr_filter:
        vf_parts.append(hdr_filter)

    # 1. Optical wide-angle lens barrel distortion
    lens_factor = 1.0
    if lens_curve >= 0.002:
        k1 = lens_curve
        k2 = round(lens_curve * 0.65, 4)
        vf_parts.append(f"lenscorrection=k1={k1:.4f}:k2={k2:.4f}:i=bilinear")
        lens_factor = max(0.90, 1.0 - (k1 + k2) * 1.15)

    # 2. Micro-rotation
    rot_factor = 1.0
    if abs(rotate_deg) >= 0.05:
        rad = rotate_deg * math.pi / 180.0
        vf_parts.append(f"rotate={rad:.6f}:bilinear=1:fillcolor=black")
        aspect_max = max(orig_w / orig_h, orig_h / orig_w) if (orig_w > 0 and orig_h > 0) else 1.78
        abs_rad = abs(rad)
        rot_factor = (1.0 / (math.cos(abs_rad) + aspect_max * math.sin(abs_rad))) * 0.992

    # 3. Inner safe crop + handheld camera drift
    user_factor = 1.0 - (crop_pct / 100.0)
    crop_factor = max(0.76, user_factor * rot_factor * lens_factor)
    if drift_px > 0:
        min_dim = min(orig_w, orig_h) if (orig_w > 0 and orig_h > 0) else 480
        drift_max_factor = max(0.76, (min_dim - (2 * drift_px + 4)) / min_dim)
        crop_factor = min(crop_factor, drift_max_factor)
        vf_parts.append(
            f"crop=trunc(iw*{crop_factor:.4f}/2)*2:trunc(ih*{crop_factor:.4f}/2)*2:"
            f"x=(iw-ow)/2+{drift_px}*sin(t*{drift_fx:.2f}+{drift_phase_x:.2f}):"
            f"y=(ih-oh)/2+{drift_px}*cos(t*{drift_fy:.2f}+{drift_phase_y:.2f})"
        )
    elif crop_factor < 0.999:
        vf_parts.append(
            f"crop=trunc(iw*{crop_factor:.4f}/2)*2:trunc(ih*{crop_factor:.4f}/2)*2"
        )
    else:
        vf_parts.append("crop=trunc(iw/2)*2:trunc(ih/2)*2")

    # 4. Downscale step FIRST so heavy RGB/blur filters run at lower resolution (cuts RAM & CPU ~60%)
    if resample_pct < 100:
        rf = resample_pct / 100.0
        vf_parts.append(
            f"scale=trunc(iw*{rf:.3f}/2)*2:trunc(ih*{rf:.3f}/2)*2:flags=bicubic"
        )

    if hflip:
        vf_parts.append("hflip")

    # 5. Camera shutter motion blur, exposure, sharpen, RGB physics & vignette at lighter intermediate size
    if shutter_blur >= 0.02:
        vf_parts.append(f"tmix=frames=2:weights='1 {shutter_blur:.2f}'")

    if bright != 0.0 or contrast != 1.0 or saturation != 1.0:
        vf_parts.append(
            f"eq=brightness={bright:.3f}:contrast={contrast:.3f}:saturation={saturation:.3f}"
        )

    if sharpen != 0.0:
        vf_parts.append(f"unsharp=5:5:{sharpen:.2f}:5:5:0.0")

    if split_tone >= 0.005:
        bs = round(split_tone, 3)
        rs = round(-split_tone * 0.55, 3)
        rh = round(split_tone * 0.9, 3)
        bh = round(-split_tone * 0.45, 3)
        vf_parts.append(
            f"colorbalance=rs={rs:.3f}:bs={bs:.3f}:rh={rh:.3f}:bh={bh:.3f}:pl=1"
        )

    if chroma_shift > 0:
        rh = ca_sign * chroma_shift
        bh = -ca_sign * chroma_shift
        bv = ca_sign * (1 if chroma_shift >= 1 else 0)
        vf_parts.append(f"rgbashift=rh={rh}:bh={bh}:bv={bv}:edge=smear")

    if vignette > 0.01:
        vf_parts.append(f"vignette=angle={vignette:.2f}")

    # 6. Restore exact standard iPhone resolution (1080x1920 default) using sharp Lanczos + 1:1 square pixels
    needs_scale = (
        resample_pct < 100
        or crop_factor < 0.999
        or drift_px > 0
        or orig_w != target_w
        or orig_h != target_h
    )
    if needs_scale:
        vf_parts.append(
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={target_w}:{target_h},setsar=1"
        )
    else:
        vf_parts.append("setsar=1")

    # 7. Crisp native-resolution CMOS sensor grain on top
    if grain > 0:
        base_flag = "a" if grain_style == "cmos" else "u"
        flags = f"t+{base_flag}" if temporal_grain else base_flag
        vf_parts.append(f"noise=alls={grain}:allf={flags}")

    if speed != 1.0:
        vf_parts.append(f"setpts={round(1.0 / speed, 6)}*PTS")

    if target_fps:
        vf_parts.append(f"fps={target_fps}")

    # Authentic iPhone sideways storage: transpose=2 (90 deg CCW -> 1920x1080) + tkhd 90 deg CW rotation flag
    if sideways_active:
        vf_parts.append("transpose=2")

    vf_chain = ",".join(vf_parts)

    # --- Assemble Inputs (strict low-RAM thread caps for Render 512 MB Free Tier) ---
    cmd = ["ffmpeg", "-y", "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1"]
    if applied_trim_start > 0:
        cmd.extend(["-ss", f"{applied_trim_start:.2f}"])
    if trimmed_dur > 0 and (applied_trim_end > 0 or (keep_audio and raw_a_dur > 0.5 and raw_a_dur + 0.04 < raw_v_dur)):
        cmd.extend(["-t", f"{trimmed_dur:.3f}"])
    cmd.extend(["-i", inp])
    use_ambient = keep_audio and ambient_noise
    next_input_idx = 1

    if use_ambient:
        cmd.extend([
            "-f", "lavfi",
            "-i", f"anoisesrc=color=pink:sample_rate=48000:amplitude={ambient_amp:.4f}",
        ])
        next_input_idx += 1

    # Optional Donor iPhone .MOV mebx timed-metadata tracks
    donor_mebx = []
    donor_input_idx = None
    if (
        use_mov
        and is_apple
        and graft_donor
        and donor_info
        and donor_info.get("exists")
        and donor_info.get("mebx_indices")
    ):
        donor_mebx = list(donor_info["mebx_indices"])
        donor_input_idx = next_input_idx
        if expected_out_dur > 0.5:
            cmd.extend(["-t", f"{expected_out_dur:.3f}"])
        cmd.extend(["-i", donor_info["path"]])
        next_input_idx += 1

    # --- Video + Audio Filtergraph & Stream Mapping (48 kHz Stereo AAC @ 192 kbps) ---
    vol_db = 0.0
    audio_bitrate = "192k" if is_apple else "160k"
    # Keep the original audio untouched when no audio setting changes it (no re-compression loss)
    audio_copy = (
        keep_audio
        and not use_ambient
        and abs(speed - 1.0) < 0.0005
        and abs(audio_pitch) < 0.1
        and audio_lowpass >= 20000
        and not audio_tweak
        and (video_info.get("audio_codec") or "").lower() == "aac"
        and 1 <= int(video_info.get("audio_channels") or 2) <= 2
    )
    if audio_copy:
        cmd.extend(["-map", "0:v:0", "-vf", vf_chain, "-map", "0:a:0", "-c:a", "copy"])
    elif keep_audio:
        af_parts = []
        pitch_factor = 1.0 + (audio_pitch / 100.0)
        if abs(audio_pitch) >= 0.1:
            new_rate = int(round(sample_rate * pitch_factor))
            af_parts.append(f"asetrate={new_rate}")
            af_parts.append("aresample=48000")
            needed_tempo = speed / pitch_factor
        else:
            af_parts.append("aresample=48000")
            needed_tempo = speed

        if abs(needed_tempo - 1.0) >= 0.0005:
            af_parts.append(f"atempo={needed_tempo:.5f}")

        if audio_lowpass < 20000:
            af_parts.append(f"lowpass=f={audio_lowpass}")

        if audio_tweak:
            vol_db = round(random.choice([-1, 1]) * random.uniform(0.4, 1.2), 2)
            af_parts.append(f"volume={vol_db}dB")
            af_parts.append("highpass=f=25")

        af_parts.append("aformat=sample_rates=48000:channel_layouts=stereo")
        audio_sync_tail = f",apad,atrim=0:{expected_out_dur:.3f},asetpts=PTS-STARTPTS" if expected_out_dur > 0.5 else ""

        if use_ambient:
            a_chain = ",".join(af_parts)
            fc = (
                f"[0:v:0]{vf_chain}[vout];"
                f"[0:a:0]{a_chain}[a0];"
                f"[1:a:0]aformat=sample_rates=48000:channel_layouts=stereo[amb];"
                f"[a0][amb]amix=inputs=2:duration=first:dropout_transition=0,volume=2{audio_sync_tail}[aout]"
            )
            cmd.extend(["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]"])
        else:
            cmd.extend(["-map", "0:v:0", "-vf", vf_chain, "-map", "0:a:0"])
            cmd.extend(["-filter:a", ",".join(af_parts) + audio_sync_tail])
        cmd.extend(["-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", audio_bitrate])
    else:
        cmd.extend(["-map", "0:v:0", "-vf", vf_chain, "-an"])

    # Map grafted Apple Core Media Metadata (mebx) tracks
    if donor_input_idx is not None and donor_mebx:
        for s_idx in donor_mebx:
            cmd.extend(["-map", f"{donor_input_idx}:{s_idx}"])
        cmd.extend(["-c:d", "copy", "-copy_unknown"])

    # --- Video Codec (H.264 avc1 or HEVC hvc1 — true CRF quality, never 1-pass ABR ramp-up mud!) ---
    if use_hevc:
        x265_extra = (
            f"bframes=0:b-adapt=0:ref=1:keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0"
            if (use_mov and is_apple)
            else "ref=2"
        )
        cmd.extend([
            "-c:v", "libx265",
            "-tag:v", "hvc1",
            "-pix_fmt", "yuv420p",
            "-preset", "faster",
            "-x265-params",
            f"no-info=1:pools=1:frame-threads=1:wpp=0:rc-lookahead=6:aq-mode=2:{x265_extra}:colorprim=bt709:transfer=bt709:colormatrix=bt709:range=limited",
        ])
        if use_mov and is_apple:
            cmd.extend(["-bf", "0", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0"])
    else:
        if use_mov and is_apple:
            cmd.extend([
                "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
                "-bf", "0", "-refs", "2", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
                "-pix_fmt", "yuv420p", "-preset", "medium",
                "-x264-params",
                f"threads=1:rc-lookahead=8:aq-mode=2:bframes=0:b-adapt=0:b-pyramid=none:weightb=0:ref=2:keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0:colorprim=bt709:transfer=bt709:colormatrix=bt709:range=limited",
            ])
        else:
            cmd.extend([
                "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p",
                "-preset", "medium",
                "-x264-params",
                "threads=1:rc-lookahead=10:aq-mode=2:colorprim=bt709:transfer=bt709:colormatrix=bt709:range=limited",
            ])

    # True CRF rate control (zero 1-pass ABR first-second muddiness!)
    if bitrate_key == "crf_hq":
        if use_hevc:
            cmd.extend(["-crf", str(crf), "-maxrate", "25000k", "-bufsize", "50000k"])
        else:
            cmd.extend(["-crf", str(crf), "-maxrate", "40000k", "-bufsize", "80000k"])
    elif target_bv:
        cmd.extend(["-b:v", target_bv, "-maxrate", maxrate, "-bufsize", bufsize])
    else:
        cmd.extend(["-crf", str(crf)])
        if maxrate and bufsize:
            cmd.extend(["-maxrate", maxrate, "-bufsize", bufsize])

    # Apple .MOV omits +faststart so 'moov' sits at END of file (just like real iPhone camera files!)
    if use_mov and clean_container:
        movflags = "+use_metadata_tags+write_colr"
    elif clean_container:
        movflags = "+faststart+use_metadata_tags+write_colr"
    else:
        movflags = "+faststart+use_metadata_tags"

    cmd.extend([
        "-map_metadata", "-1",
        "-map_metadata:s:v", "-1",
        "-map_chapters", "-1",
        "-movflags", movflags,
    ])
    if keep_audio:
        cmd.extend(["-map_metadata:s:a", "-1"])

    # Authentic Apple QuickTime timescale 600 + no timecode track + zero-based timestamps
    if use_mov and clean_container:
        cmd.extend(["-movie_timescale", "600", "-write_tmcd", "0", "-avoid_negative_ts", "make_zero"])
        if fps_key in {"30", "60", "24"}:
            cmd.extend(["-video_track_timescale", "600"])

    # Strip H.264 / HEVC SEI encoder banners
    if strip_x264_sei:
        sei_types = "39|40" if use_hevc else "6"
        cmd.extend(["-bsf:v", f"filter_units=remove_types={sei_types}"])

    if clean_container:
        cmd.extend([
            "-fflags", "+bitexact",
            "-flags:v", "+bitexact",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-color_range", "tv",
        ])
        if keep_audio:
            cmd.extend(["-flags:a", "+bitexact"])

    # Video track vendor_id=appl + language=und (both also enforced in binary rebuilder) + sideways rotation
    if clean_container:
        cmd.extend(["-metadata:s:v:0", "language=und"])
        if keep_audio:
            cmd.extend(["-metadata:s:a:0", "language=und"])
    if is_apple and clean_container:
        cmd.extend(["-metadata:s:v:0", "vendor_id=appl"])
    if sideways_active:
        cmd.extend(["-metadata:s:v:0", "rotate=90"])

    # Build clean Apple QuickTime metadata lists (placed in moov/meta and trak[vide]/meta by binary rebuilder)
    content_uuid = str(uuid.uuid4()).upper()
    top_meta_items: list[tuple[str, int, bytes]] = []
    video_meta_items: list[tuple[str, int, bytes]] = []

    if device_preset != "strip":
        if is_apple and use_mov and clean_container:
            if meta_make:
                top_meta_items.append(("com.apple.quicktime.make", 1, meta_make.encode("utf-8")))
            if meta_model:
                top_meta_items.append(("com.apple.quicktime.model", 1, meta_model.encode("utf-8")))
            if meta_software:
                top_meta_items.append(("com.apple.quicktime.software", 1, meta_software.encode("utf-8")))
            top_meta_items.append(("com.apple.quicktime.content.identifier", 1, content_uuid.encode("utf-8")))
            ffr_val = 1 if fps_key == "60" else 0
            top_meta_items.append(("com.apple.quicktime.full-frame-rate-playback-intent", 21, struct.pack(">i", ffr_val)))

            # Lens & focal length tags belong inside the VIDEO track's meta atom (moov/trak[vide]/meta)
            if lens_model:
                video_meta_items.append(("com.apple.quicktime.camera.lens_model", 1, lens_model.encode("utf-8")))
            if focal35:
                try:
                    video_meta_items.append((
                        "com.apple.quicktime.camera.focal_length.35mm_equivalent",
                        21,
                        struct.pack(">i", int(focal35)),
                    ))
                except ValueError:
                    pass
        else:
            if meta_make:
                if is_apple:
                    cmd.extend(["-metadata", f"com.apple.quicktime.make={meta_make}"])
                cmd.extend(["-metadata", f"make={meta_make}"])
            if meta_model:
                if is_apple:
                    cmd.extend(["-metadata", f"com.apple.quicktime.model={meta_model}"])
                cmd.extend(["-metadata", f"model={meta_model}"])
            if meta_software:
                if is_apple:
                    cmd.extend(["-metadata", f"com.apple.quicktime.software={meta_software}"])
                cmd.extend(["-metadata", f"software={meta_software}"])

        if clean_container:
            v_handler = "Core Media Video" if is_apple else "VideoHandle"
            a_handler = "Core Media Audio" if is_apple else "SoundHandle"
            cmd.extend(["-metadata:s:v:0", f"handler_name={v_handler}"])
            if keep_audio:
                cmd.extend(["-metadata:s:a:0", f"handler_name={a_handler}"])
            for j in range(len(donor_mebx)):
                cmd.extend([f"-metadata:s:d:{j}", "handler_name=Core Media Metadata"])

    # Binary mvhd/tkhd/mdhd creation_time (UTC) + QuickTime local creationdate (no .000000Z string in moov/meta!)
    if rec_dt is not None:
        utc_dt = rec_dt.astimezone(timezone.utc)
        cmd.extend(["-metadata", f"creation_time={utc_dt.strftime('%Y-%m-%dT%H:%M:%S.000000Z')}"])
        if is_apple and use_mov and clean_container:
            top_meta_items.append((
                "com.apple.quicktime.creationdate",
                1,
                rec_dt.strftime("%Y-%m-%dT%H:%M:%S%z").encode("utf-8"),
            ))
        elif is_apple:
            cmd.extend([
                "-metadata",
                f"com.apple.quicktime.creationdate={rec_dt.strftime('%Y-%m-%dT%H:%M:%S%z')}",
            ])

    gps_summary = "Off"
    if lat is not None and lon is not None:
        iso_full = format_iso6709(lat, lon, alt)
        iso_short = format_iso6709(lat, lon, None)
        if is_apple and use_mov and clean_container:
            top_meta_items.append(("com.apple.quicktime.location.ISO6709", 1, iso_full.encode("utf-8")))
        elif is_apple:
            cmd.extend(["-metadata", f"com.apple.quicktime.location.ISO6709={iso_full}"])
            cmd.extend(["-metadata", f"location={iso_short}"])
        else:
            cmd.extend(["-metadata", f"location={iso_short}"])
            cmd.extend(["-metadata", f"location-eng={iso_short}"])
        gps_summary = f"{loc_label} ({lat:.4f}, {lon:.4f})"

    if expected_out_dur > 0.5:
        cmd.extend(["-t", f"{expected_out_dur:.3f}"])
    cmd.extend(["-f", "mov" if use_mov else "mp4", outp])

    # Summary strings
    audio_parts = []
    if not keep_audio:
        audio_desc = "Removed"
    elif audio_copy:
        audio_desc = "Original (untouched copy)"
    else:
        audio_parts.append(f"48kHz/{audio_bitrate}")
        if abs(audio_pitch) >= 0.1:
            audio_parts.append(f"Pitch {audio_pitch:+.1f}%")
        if audio_lowpass < 20000:
            audio_parts.append(f"LP {audio_lowpass // 1000}kHz")
        if audio_tweak:
            audio_parts.append(f"{vol_db:+.1f}dB")
        if use_ambient:
            audio_parts.append("Room tone")
        audio_desc = ", ".join(audio_parts)

    phys_parts = []
    if shutter_blur >= 0.02:
        phys_parts.append(f"Blur {shutter_blur:.2f}")
    if chroma_shift > 0:
        phys_parts.append(f"CA {chroma_shift}px")
    if lens_curve >= 0.002:
        phys_parts.append(f"Lens {lens_curve:.3f}")
    if split_tone >= 0.005:
        phys_parts.append(f"Tone {split_tone:.2f}")
    if bitrate_key == "crf_unlim":
        phys_parts.append(f"CRF {crf} (Uncapped HQ)")
    elif bitrate_key == "crf_hq":
        phys_parts.append(f"CRF {crf} (≤25M)" if use_hevc else f"CRF {crf} (≤40M)")
    elif target_bv:
        phys_parts.append(f"~{int(target_bv[:-1]) // 1000}M")
    elif maxrate:
        phys_parts.append(f"CRF {crf} (≤{maxrate})")
    physics_desc = ", ".join(phys_parts) if phys_parts else "Off"

    if sideways_active:
        res_desc = f"{target_h}x{target_w} (-90°)"
    else:
        res_desc = f"{target_w}x{target_h}"

    sign = "+" if tz_minutes >= 0 else "-"
    tz_h, tz_m = divmod(abs(tz_minutes), 60)
    tz_label = f"UTC{sign}{tz_h:02d}:{tz_m:02d}"
    time_summary = rec_dt.strftime(f"%Y-%m-%d %H:%M ({tz_label})") if rec_dt else "Stripped"

    container_flags = ["MOV qt/600 (moov@end)" if (use_mov and clean_container) else ("MOV" if use_mov else "MP4")]
    container_flags.append("HEVC" if use_hevc else "H.264")
    if is_apple and clean_container:
        container_flags.append("appl")
    if donor_mebx:
        container_flags.append(f"+{len(donor_mebx)} mebx")
    if clean_container:
        container_flags.append("BT.709")

    style_lbl = "CMOS" if grain_style == "cmos" else "Unif"
    summary = {
        "filename": download_name,
        "mirrored": hflip,
        "device": (
            "Stripped"
            if device_preset == "strip"
            else f"{meta_make} {meta_model} (iOS {meta_software})" if is_apple else f"{meta_make} {meta_model} ({meta_software})".strip()
        ),
        "lens": lens_model or "-",
        "location": gps_summary,
        "recorded": time_summary,
        "geometry": f"Crop {crop_pct:.1f}% / Rot {rotate_deg:+.1f}° / Drift {drift_px}px",
        "physics": physics_desc,
        "resample": f"{resample_pct}% → {res_desc}",
        "grain": f"{grain} ({style_lbl}) / Vig {vignette:.2f}",
        "fps_speed": f"{speed:.3f}x / {fps_key if fps_key != 'orig' else 'Orig'} fps (GOP {gop})",
        "audio": audio_desc,
        "container": " • ".join(container_flags),
        "crf": crf,
        "donor_tracks": len(donor_mebx),
    }
    if hdr_src:
        summary["hdr_note"] = f"HDR ({hdr_src}) → normal colours"
    ctx = {
        "outp": outp,
        "out_mime": out_mime,
        "download_name": download_name,
        "is_apple_clean": clean_container and is_apple,
        "use_mov": use_mov,
        "clean_container": clean_container,
        "expected_out_dur": expected_out_dur,
        "sideways_active": sideways_active,
        "used_donor": bool(donor_mebx),
        "top_meta_items": top_meta_items,
        "video_meta_items": video_meta_items,
        "summary": summary,
        "src_offset": applied_trim_start,
        "speed": speed,
    }
    return cmd, ctx


class _FFResult:
    def __init__(self, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr


def _run_ffmpeg(cmd: list[str], expected_dur: float, on_progress=None):
    """Run FFmpeg. With on_progress(fraction 0..1), reads FFmpeg's -progress output while it runs."""
    if on_progress is None:
        return subprocess.run(cmd, capture_output=True, text=True)

    run_cmd = [cmd[0], "-progress", "pipe:1", "-nostats"] + cmd[1:]
    err_path = os.path.join(JOB_ROOT, f"ffmpeg_err_{uuid.uuid4().hex}.log")
    with open(err_path, "w+", encoding="utf-8", errors="replace") as err_fh:
        proc = subprocess.Popen(run_cmd, stdout=subprocess.PIPE, stderr=err_fh, text=True)
        try:
            for line in proc.stdout:
                key, _, val = line.strip().partition("=")
                if key in {"out_time_us", "out_time_ms"} and expected_dur > 0:
                    try:
                        secs = int(val) / 1_000_000.0
                    except ValueError:
                        continue
                    on_progress(max(0.0, min(0.99, secs / expected_dur)))
        finally:
            proc.wait()
        err_fh.seek(0)
        stderr = err_fh.read()
    try:
        os.remove(err_path)
    except OSError:
        pass
    return _FFResult(proc.returncode, stderr)


def run_ffmpeg_with_fallback(
    inp: str,
    out_dir: str,
    uid: str,
    form: dict,
    video_info: dict,
    donor_info: dict | None,
    on_progress=None,
) -> tuple[bool, str, dict]:
    """Run FFmpeg; if donor mebx grafting fails on a quirky file, auto-retry cleanly without donor."""
    cmd, ctx = build_ffmpeg_command(inp, out_dir, uid, form, video_info, donor_info=donor_info)
    exp_dur = float(ctx.get("expected_out_dur") or video_info.get("duration") or 0.0)
    result = _run_ffmpeg(cmd, exp_dur, on_progress)

    if result.returncode != 0 and ctx.get("used_donor"):
        app.logger.warning("Donor grafting failed, retrying without donor: %s", result.stderr[-250:])
        if os.path.exists(ctx["outp"]):
            os.remove(ctx["outp"])
        cmd, ctx = build_ffmpeg_command(inp, out_dir, uid, form, video_info, donor_info=None)
        result = _run_ffmpeg(cmd, exp_dur, on_progress)
        if result.returncode == 0:
            ctx["summary"]["donor_note"] = "Donor track incompatible — exported clean without mebx"

    if result.returncode != 0:
        app.logger.error("FFmpeg failed: %s", result.stderr)
        return False, result.stderr[-350:], ctx

    if ctx["clean_container"] and ctx["use_mov"]:
        scrub = scrub_video_leaks(
            ctx["outp"],
            is_apple=ctx["is_apple_clean"],
            use_mov=ctx["use_mov"],
            duration_sec=ctx["expected_out_dur"],
            force_sideways_matrix=ctx["sideways_active"],
            top_meta_items=ctx["top_meta_items"],
            video_meta_items=ctx["video_meta_items"],
        )
        ctx["summary"]["leaks"] = scrub["remaining_leaks"]

    out_size = os.path.getsize(ctx["outp"])
    ctx["out_size"] = out_size
    ctx["summary"]["size_mb"] = round(out_size / (1024 * 1024), 2)
    return True, "", ctx


# =============================================================================
# BEFORE / AFTER PREVIEW FRAMES
# =============================================================================

PREVIEW_SCALE = "scale='if(gte(iw,ih),min(1920,iw),-2)':'if(gte(iw,ih),-2,min(1920,ih))':flags=lanczos"


def extract_preview_frame(src: str, dst: str, at_sec: float, pre_filter: str = "") -> bool:
    """Save one sharp JPEG frame (max 1920px) from a video at `at_sec` seconds."""
    vf = f"{pre_filter},{PREVIEW_SCALE}" if pre_filter else PREVIEW_SCALE
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-threads", "1",
        "-ss", f"{max(0.0, at_sec):.3f}", "-i", src,
        "-frames:v", "1", "-vf", vf, "-q:v", "2", dst,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return False
    return res.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0


def make_before_after(src: str, out_video: str, ctx: dict, video_info: dict, dest_dir: str) -> bool:
    """Grab the same moment from the upload and the export so quality can be compared."""
    out_dur = float(ctx.get("expected_out_dur") or 0.0)
    if out_dur <= 0:
        out_dur = probe_video(out_video).get("duration", 0.0)
    after_t = out_dur * 0.5 if out_dur > 0 else 0.0
    before_t = float(ctx.get("src_offset") or 0.0) + after_t * float(ctx.get("speed") or 1.0)
    # HDR uploads are shown with the same colour conversion so the comparison is fair
    pre = hdr_to_sdr_filter(video_info)
    ok_b = extract_preview_frame(src, os.path.join(dest_dir, "before.jpg"), before_t, pre)
    # iPhone-style sideways .MOV is stored landscape + a rotation flag: turn the preview upright
    after_pre = ""
    if ctx.get("sideways_active"):
        out_info = probe_video(out_video)
        if out_info.get("width", 0) > out_info.get("height", 0):
            after_pre = "transpose=1"
    ok_a = extract_preview_frame(out_video, os.path.join(dest_dir, "after.jpg"), after_t, after_pre)
    return ok_b and ok_a


# =============================================================================
# BACKGROUND JOBS (exports run outside the web request -> no 5-minute timeout)
# =============================================================================

JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
JOB_TTL_SECONDS = 60 * 60
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


def _job_set(job_id: str, **fields) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _job_get(job_id: str) -> dict | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job is not None else None


def cleanup_old_jobs() -> None:
    now = time.time()
    with _JOBS_LOCK:
        expired = [
            jid for jid, j in _JOBS.items()
            if j.get("state") in {"done", "error"} and now - j.get("created", now) > JOB_TTL_SECONDS
        ]
        for jid in expired:
            _JOBS.pop(jid, None)
        active = set(_JOBS.keys())
    try:
        for name in os.listdir(JOB_ROOT):
            path = os.path.join(JOB_ROOT, name)
            if os.path.isdir(path) and name not in active:
                if now - os.path.getmtime(path) > JOB_TTL_SECONDS or JOB_ID_RE.match(name):
                    shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def start_job(kind: str, target, *args) -> str:
    """Create a job record + folder and run `target(job_id, *args)` in a background thread."""
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex
    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "kind": kind,
            "state": "running",
            "progress": 0,
            "stage": "Starting...",
            "error": "",
            "result": None,
            "created": time.time(),
        }
    os.makedirs(os.path.join(JOB_ROOT, job_id), exist_ok=True)

    def runner():
        try:
            target(job_id, *args)
        except Exception as exc:  # never leave a job stuck on "running"
            app.logger.exception("Job %s crashed", job_id)
            _job_set(job_id, state="error", error=f"Export crashed: {exc}")

    threading.Thread(target=runner, daemon=True).start()
    return job_id


def _progress_cb(job_id: str):
    def cb(frac: float) -> None:
        _job_set(job_id, progress=int(round(frac * 100)), stage="Rendering")
    return cb


def _single_job_worker(job_id: str, inp: str, form: dict) -> None:
    job_dir = os.path.join(JOB_ROOT, job_id)
    try:
        _job_set(job_id, stage="Analyzing")
        video_info = probe_video(inp)
        donor_info = get_active_donor()
        ok, err_tail, ctx = run_ffmpeg_with_fallback(
            inp, job_dir, "export", form, video_info, donor_info, on_progress=_progress_cb(job_id)
        )
        if not ok:
            _job_set(job_id, state="error", error=f"Video processing failed: {err_tail}")
            return

        _job_set(job_id, progress=99, stage="Making preview")
        has_preview = make_before_after(inp, ctx["outp"], ctx, video_info, job_dir)

        summary = ctx["summary"]
        tg_ok = None
        tg_msg = ""
        if form.get("tg_send") == "on":
            _job_set(job_id, stage="Sending to Telegram")
            tg_token, tg_chat_id = resolve_telegram_creds(form)
            tg_ok, tg_msg = telegram_send_document(
                tg_token, tg_chat_id, ctx["outp"], ctx["download_name"],
                caption=format_tg_caption(summary),
            )
            summary["telegram"] = tg_msg

        result = {
            "filename": ctx["download_name"],
            "download_url": f"/job/{job_id}/file",
            "summary": summary,
            "tg_ok": tg_ok,
            "tg_msg": "" if tg_ok else tg_msg,
        }
        if has_preview:
            result["preview_before"] = f"/job/{job_id}/preview/before"
            result["preview_after"] = f"/job/{job_id}/preview/after"
        _job_set(
            job_id, state="done", progress=100, stage="Done", result=result,
            file_path=ctx["outp"], file_name=ctx["download_name"], file_mime=ctx["out_mime"],
        )
    finally:
        if os.path.exists(inp):
            os.remove(inp)


def render_batch_variant(batch_id: str, idx: int, on_progress=None, preview_dir: str | None = None):
    """Render one batch variant. Returns (json_payload, http_status)."""
    if not BATCH_ID_RE.match(batch_id):
        return {"error": "Invalid batch ID."}, 400

    batch_dir = os.path.join(BATCH_ROOT, batch_id)
    manifest_path = os.path.join(batch_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return {"error": "Batch expired or not found. Please upload again."}, 404

    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)

    variants = manifest.get("variants", [])
    if idx < 0 or idx >= len(variants):
        return {"error": "Variant index out of range."}, 400

    inp = manifest["input_path"]
    if not os.path.isfile(inp):
        return {"error": "Source video missing. Please upload again."}, 404

    out_dir = os.path.join(batch_dir, "out")
    os.makedirs(out_dir, exist_ok=True)

    existing_names = {
        info.get("filename", "") for info in manifest.get("rendered", {}).values()
    }
    variant_form = dict(variants[idx])
    uid = f"v{idx}_{uuid.uuid4().hex[:8]}"
    donor_info = get_active_donor()

    ok, err_tail, ctx = run_ffmpeg_with_fallback(
        inp, out_dir, uid, variant_form, manifest["video_info"], donor_info, on_progress=on_progress
    )
    if not ok:
        return {"error": f"FFmpeg failed on video #{idx + 1}: {err_tail}"}, 500

    download_name = ctx["download_name"]
    summary = ctx["summary"]
    outp = ctx["outp"]
    out_mime = ctx["out_mime"]

    if download_name in existing_names:
        root, ext = os.path.splitext(download_name)
        download_name = f"{root}_{idx + 1}{ext}"
        summary["filename"] = download_name

    has_preview = False
    if preview_dir:
        has_preview = make_before_after(inp, outp, ctx, manifest["video_info"], preview_dir)

    tg_ok = None
    tg_msg = ""
    if manifest.get("tg_send"):
        src_lbl = manifest.get("source_name", "")
        prefix = f"[{src_lbl} • #{idx + 1}/{len(variants)}] " if src_lbl else f"[#{idx + 1}/{len(variants)}] "
        tg_ok, tg_msg = telegram_send_document(
            manifest.get("tg_token", "") or ENV_TG_TOKEN,
            manifest.get("tg_chat_id", "") or ENV_TG_CHAT_ID,
            outp,
            download_name,
            caption=format_tg_caption(summary, prefix=prefix),
        )

    # Re-read the manifest right before saving so nothing written meanwhile is lost
    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)
    manifest.setdefault("rendered", {})[str(idx)] = {
        "disk_path": outp,
        "filename": download_name,
        "mime": out_mime,
        "size_mb": summary["size_mb"],
        "summary": summary,
        "tg_ok": tg_ok,
        "tg_msg": tg_msg,
    }
    with open(manifest_path, "w", encoding="utf-8") as mf:
        json.dump(manifest, mf)

    payload = {
        "index": idx,
        "filename": download_name,
        "download_url": f"/batch/{batch_id}/file/{idx}",
        "telegram_url": f"/batch/{batch_id}/telegram/{idx}",
        "tg_ok": tg_ok,
        "tg_msg": tg_msg,
        "summary": summary,
        "_has_preview": has_preview,
    }
    return payload, 200


def _batch_job_worker(job_id: str, batch_id: str, idx: int) -> None:
    job_dir = os.path.join(JOB_ROOT, job_id)
    payload, status = render_batch_variant(
        batch_id, idx, on_progress=_progress_cb(job_id), preview_dir=job_dir
    )
    if status != 200:
        _job_set(job_id, state="error", error=payload.get("error", "Render failed."))
        return
    if payload.pop("_has_preview", False):
        payload["preview_before"] = f"/job/{job_id}/preview/before"
        payload["preview_after"] = f"/job/{job_id}/preview/after"
    _job_set(job_id, state="done", progress=100, stage="Done", result=payload)


# =============================================================================
# ROUTES
# =============================================================================

@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PIN:
        return redirect(url_for("index"))

    error = ""
    if request.method == "POST":
        ip = _client_ip()
        if _is_pin_rate_limited(ip):
            error = "Too many wrong PIN attempts. Wait 5 minutes and try again."
        else:
            entered = (request.form.get("pin") or "").strip()
            if hmac.compare_digest(entered, APP_PIN):
                session.permanent = True
                session["unlocked"] = True
                _PIN_FAILS.pop(ip, None)
                return redirect(url_for("index"))
            _record_pin_fail(ip)
            error = "Incorrect PIN. Try again."

    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    return redirect(url_for("login") if APP_PIN else url_for("index"))


@app.route("/donor/upload", methods=["POST"])
@require_pin
def donor_upload():
    f = request.files.get("donor")
    if not f or not f.filename:
        return jsonify({"ok": False, "message": "No donor .MOV file selected."}), 400

    tmp_path = SAVED_DONOR_PATH + ".tmp"
    f.save(tmp_path)
    info = probe_donor_mov(tmp_path)
    if not info["mebx_indices"]:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        return jsonify({
            "ok": False,
            "message": "0 Apple Core Media Metadata (mebx) tracks found. Record a fresh 20–30s clip in the iPhone Camera app and upload it directly (uncompressed).",
        }), 400

    os.replace(tmp_path, SAVED_DONOR_PATH)
    return jsonify({
        "ok": True,
        "tracks": len(info["mebx_indices"]),
        "duration": info["duration"],
        "message": f"Donor ready! Found {len(info['mebx_indices'])} genuine Apple mebx tracks ({info['duration']:.1f}s).",
    })


@app.route("/donor/clear", methods=["POST"])
@require_pin
def donor_clear():
    if os.path.exists(SAVED_DONOR_PATH):
        os.remove(SAVED_DONOR_PATH)
    active = get_active_donor()
    return jsonify({
        "ok": True,
        "repo_donor": bool(active),
        "tracks": len(active["mebx_indices"]) if active else 0,
        "duration": active["duration"] if active else 0.0,
    })


@app.route("/telegram/test", methods=["POST"])
@require_pin
def telegram_test():
    data = request.get_json(silent=True) or request.form.to_dict()
    token, chat_id = resolve_telegram_creds(data)
    ok, msg = telegram_send_message(
        token,
        chat_id,
        "✅ Video Spoofer connected! Finished videos will arrive here as uncompressed files.",
    )
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/", methods=["GET", "POST"])
@require_pin
def index():
    if request.method == "POST":
        f = request.files.get("video")
        if not f or not f.filename:
            return "No video file uploaded.", 400

        uid = uuid.uuid4().hex
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
            ext = ".mp4"

        inp = os.path.join(UPLOAD, uid + ext)
        f.save(inp)

        outp = ""
        tg_status = ""
        try:
            video_info = probe_video(inp)
            donor_info = get_active_donor()
            ok, err_tail, ctx = run_ffmpeg_with_fallback(
                inp, OUT, uid, request.form.to_dict(), video_info, donor_info
            )
            if not ok:
                return f"Video processing failed: {err_tail}", 500

            outp = ctx["outp"]
            out_mime = ctx["out_mime"]
            download_name = ctx["download_name"]
            out_size = ctx["out_size"]
            summary = ctx["summary"]

            if request.form.get("tg_send") == "on":
                tg_token, tg_chat_id = resolve_telegram_creds(request.form)
                tg_ok, tg_msg = telegram_send_document(
                    tg_token,
                    tg_chat_id,
                    outp,
                    download_name,
                    caption=format_tg_caption(summary),
                )
                tg_status = "sent" if tg_ok else f"failed: {tg_msg}"
                summary["telegram"] = tg_msg
        finally:
            if os.path.exists(inp):
                os.remove(inp)

        def stream_and_cleanup():
            try:
                with open(outp, "rb") as video_file:
                    while chunk := video_file.read(64 * 1024):
                        yield chunk
            finally:
                if outp and os.path.exists(outp):
                    os.remove(outp)

        headers = {
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "Content-Length": str(out_size),
            "X-Download-Filename": download_name,
            "X-Applied-Settings": json.dumps(summary),
        }
        if tg_status:
            headers["X-Telegram-Status"] = tg_status

        return Response(
            stream_with_context(stream_and_cleanup()),
            mimetype=out_mime,
            headers=headers,
        )

    active_donor = get_active_donor()
    return render_template(
        "index.html",
        pin_enabled=bool(APP_PIN),
        tg_env_ready=bool(ENV_TG_TOKEN and ENV_TG_CHAT_ID),
        hevc_available=has_hevc_encoder(),
        donor_ready=bool(active_donor),
        donor_tracks=len(active_donor["mebx_indices"]) if active_donor else 0,
        donor_duration=active_donor["duration"] if active_donor else 0.0,
        donor_source=active_donor["source"] if active_donor else "",
    )


@app.route("/batch/start", methods=["POST"])
@require_pin
def batch_start():
    f = request.files.get("video")
    if not f or not f.filename:
        return jsonify({"error": "No video file uploaded."}), 400

    count = parse_int(request.form.get("batch_count"), 5, 1, 10)
    default_mirrored = 2 if count >= 4 else (1 if count >= 2 else 0)
    mirrored_count = parse_int(request.form.get("batch_mirrored"), default_mirrored, 0, count)
    intensity = request.form.get("batch_intensity", "crisp")
    if intensity not in {"crisp", "stealth", "balanced", "max"}:
        intensity = "crisp"

    batch_id = uuid.uuid4().hex
    cleanup_old_batches(keep_id=batch_id)

    batch_dir = os.path.join(BATCH_ROOT, batch_id)
    out_dir = os.path.join(batch_dir, "out")
    os.makedirs(out_dir, exist_ok=True)

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
        ext = ".mp4"
    inp = os.path.join(batch_dir, f"source{ext}")
    f.save(inp)

    video_info = probe_video(inp)
    base_form = request.form.to_dict()
    variants = generate_batch_configs(base_form, count, mirrored_count, intensity)

    tg_send = base_form.get("tg_send") == "on"
    tg_token, tg_chat_id = resolve_telegram_creds(base_form)

    manifest = {
        "batch_id": batch_id,
        "source_name": os.path.basename(f.filename)[:80],
        "input_path": inp,
        "video_info": video_info,
        "count": count,
        "mirrored_count": mirrored_count,
        "intensity": intensity,
        "tg_send": tg_send,
        "tg_token": tg_token if tg_send else "",
        "tg_chat_id": tg_chat_id if tg_send else "",
        "variants": variants,
        "rendered": {},
    }
    with open(os.path.join(batch_dir, "manifest.json"), "w", encoding="utf-8") as mf:
        json.dump(manifest, mf)

    plan_preview = [
        {"index": i, "mirrored": v.get("hflip") == "on", "grain": int(v["grain"])}
        for i, v in enumerate(variants)
    ]
    return jsonify({
        "batch_id": batch_id,
        "source_name": manifest["source_name"],
        "count": count,
        "mirrored_count": mirrored_count,
        "plan": plan_preview,
    })


@app.route("/batch/<batch_id>/render/<int:idx>", methods=["POST"])
@require_pin
def batch_render_one(batch_id: str, idx: int):
    payload, status = render_batch_variant(batch_id, idx)
    payload.pop("_has_preview", None)
    return jsonify(payload), status


@app.route("/batch/<batch_id>/render/<int:idx>/start", methods=["POST"])
@require_pin
def batch_render_start(batch_id: str, idx: int):
    """Start rendering one batch variant in the background; poll /job/<job_id> for progress."""
    if not BATCH_ID_RE.match(batch_id):
        return jsonify({"error": "Invalid batch ID."}), 400
    if not os.path.isfile(os.path.join(BATCH_ROOT, batch_id, "manifest.json")):
        return jsonify({"error": "Batch expired or not found. Please upload again."}), 404
    job_id = start_job("batch", _batch_job_worker, batch_id, idx)
    return jsonify({"job_id": job_id})


@app.route("/job/start", methods=["POST"])
@require_pin
def job_start():
    """Upload one video and export it in the background; poll /job/<job_id> for progress."""
    f = request.files.get("video")
    if not f or not f.filename:
        return jsonify({"error": "No video file uploaded."}), 400

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
        ext = ".mp4"
    inp = os.path.join(UPLOAD, uuid.uuid4().hex + ext)
    f.save(inp)

    job_id = start_job("single", _single_job_worker, inp, request.form.to_dict())
    return jsonify({"job_id": job_id})


@app.route("/job/<job_id>", methods=["GET"])
@require_pin
def job_status(job_id: str):
    if not JOB_ID_RE.match(job_id):
        return jsonify({"error": "Invalid job ID."}), 400
    job = _job_get(job_id)
    if job is None:
        return jsonify({"error": "Export not found. The server may have restarted. Please try again."}), 404
    return jsonify({
        "state": job["state"],
        "progress": job["progress"],
        "stage": job["stage"],
        "error": job["error"],
        "result": job["result"],
    })


@app.route("/job/<job_id>/file", methods=["GET"])
@require_pin
def job_download_file(job_id: str):
    if not JOB_ID_RE.match(job_id):
        return "Invalid job ID.", 400
    job = _job_get(job_id)
    if not job or job.get("state") != "done" or not os.path.isfile(job.get("file_path", "")):
        return "Video not found or expired. Please export again.", 404
    return send_file(
        job["file_path"],
        mimetype=job.get("file_mime") or "video/mp4",
        as_attachment=True,
        download_name=job.get("file_name") or "video.mp4",
    )


@app.route("/job/<job_id>/preview/<which>", methods=["GET"])
@require_pin
def job_preview(job_id: str, which: str):
    if not JOB_ID_RE.match(job_id) or which not in {"before", "after"}:
        return "Not found.", 404
    path = os.path.join(JOB_ROOT, job_id, f"{which}.jpg")
    if not os.path.isfile(path):
        return "Preview not found.", 404
    return send_file(path, mimetype="image/jpeg", max_age=0)


@app.route("/batch/<batch_id>/telegram/<int:idx>", methods=["POST"])
@require_pin
def batch_send_one_telegram(batch_id: str, idx: int):
    if not BATCH_ID_RE.match(batch_id):
        return jsonify({"ok": False, "message": "Invalid batch ID."}), 400

    manifest_path = os.path.join(BATCH_ROOT, batch_id, "manifest.json")
    if not os.path.isfile(manifest_path):
        return jsonify({"ok": False, "message": "Batch expired or not found."}), 404

    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)

    item = manifest.get("rendered", {}).get(str(idx))
    if not item or not os.path.isfile(item["disk_path"]):
        return jsonify({"ok": False, "message": "Video not found."}), 404

    body = request.get_json(silent=True) or {}
    token = (body.get("tg_token") or "").strip() or manifest.get("tg_token", "") or ENV_TG_TOKEN
    chat_id = (body.get("tg_chat_id") or "").strip() or manifest.get("tg_chat_id", "") or ENV_TG_CHAT_ID

    src_lbl = manifest.get("source_name", "")
    prefix = f"[{src_lbl} • #{idx + 1}/{manifest.get('count', '?')}] " if src_lbl else ""
    ok, msg = telegram_send_document(
        token,
        chat_id,
        item["disk_path"],
        item["filename"],
        caption=format_tg_caption(item["summary"], prefix=prefix),
    )
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/batch/<batch_id>/file/<int:idx>", methods=["GET"])
@require_pin
def batch_download_file(batch_id: str, idx: int):
    if not BATCH_ID_RE.match(batch_id):
        return "Invalid batch ID.", 400

    manifest_path = os.path.join(BATCH_ROOT, batch_id, "manifest.json")
    if not os.path.isfile(manifest_path):
        return "Batch expired or not found.", 404

    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)

    item = manifest.get("rendered", {}).get(str(idx))
    if not item or not os.path.isfile(item["disk_path"]):
        return "Video not found.", 404

    return send_file(
        item["disk_path"],
        mimetype=item["mime"],
        as_attachment=True,
        download_name=item["filename"],
    )


@app.route("/batch/<batch_id>/zip", methods=["GET"])
@require_pin
def batch_download_zip(batch_id: str):
    if not BATCH_ID_RE.match(batch_id):
        return "Invalid batch ID.", 400

    batch_dir = os.path.join(BATCH_ROOT, batch_id)
    manifest_path = os.path.join(batch_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return "Batch expired or not found.", 404

    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)

    rendered = manifest.get("rendered", {})
    if not rendered:
        return "No rendered videos in batch.", 404

    zip_path = os.path.join(batch_dir, "batch_exports.zip")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for key in sorted(rendered.keys(), key=lambda x: int(x)):
            item = rendered[key]
            if os.path.isfile(item["disk_path"]):
                zf.write(item["disk_path"], arcname=item["filename"])

    zip_name = f"CameraRoll_{len(rendered)}clips_{datetime.now(timezone.utc).strftime('%H%M')}.zip"
    return send_file(
        zip_path,
        mimetype="application/zip",
        as_attachment=True,
        download_name=zip_name,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
