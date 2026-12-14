import hashlib
import hmac
import http.client
import json
import math
import os
import random
import re
import shutil
import subprocess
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
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB max per single upload request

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

UPLOAD = "/tmp/uploads"
OUT = "/tmp/outputs"
BATCH_ROOT = "/tmp/batches"
os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(OUT, exist_ok=True)
os.makedirs(BATCH_ROOT, exist_ok=True)

BATCH_TTL_SECONDS = 35 * 60
MAX_STORED_BATCHES = 5
TELEGRAM_MAX_BYTES = int(49.5 * 1024 * 1024)  # Bot API limit is 50 MB

# Simple in-memory PIN attempt limiter: {ip: [timestamps]}
_PIN_FAILS: dict[str, list[float]] = {}
PIN_MAX_ATTEMPTS = 8
PIN_WINDOW_SECONDS = 300

DEVICE_PRESETS = {
    "iphone16pro": ("Apple", "iPhone 16 Pro", "18.2"),
    "iphone15pro": ("Apple", "iPhone 15 Pro", "17.6.1"),
    "iphone14": ("Apple", "iPhone 14", "17.4.1"),
    "s24ultra": ("samsung", "SM-S928B", "S928BXXU3AXH7"),
}

MIX_DEVICE_KEYS = ["iphone16pro", "iphone15pro", "iphone14", "s24ultra"]

FPS_OPTIONS = {
    "orig": None,
    "29.97": "30000/1001",
    "30": "30",
    "24": "24",
    "23.976": "24000/1001",
}

# City presets: (Label, lat, lon, alt_m, default_tz_offset_minutes)
CITY_PRESETS = {
    "dublin": ("Dublin, IE", 53.3498, -6.2603, 20.0, 0),
    "london": ("London, UK", 51.5074, -0.1278, 15.0, 0),
    "nyc": ("New York, US", 40.7128, -74.0060, 12.0, -300),
    "la": ("Los Angeles, US", 34.0522, -118.2437, 89.0, -480),
    "miami": ("Miami, US", 25.7617, -80.1918, 4.0, -300),
    "toronto": ("Toronto, CA", 43.6532, -79.3832, 76.0, -300),
    "dubai": ("Dubai, AE", 25.2048, 55.2708, 5.0, 240),
    "sydney": ("Sydney, AU", -33.8688, 151.2093, 19.0, 660),
}

BATCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")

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
        if request.path.startswith("/batch/") or request.path.startswith("/telegram/"):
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
    details = (
        f"Grain: {summary.get('grain', '-')} | {summary.get('fps_speed', '-')}\n"
        f"Device: {summary.get('device', '-')}\n"
        f"Time: {summary.get('recorded', '-')}"
    )
    loc = summary.get("location")
    if loc and loc != "Off":
        details += f"\nGPS: {loc}"
    details += f"\nSize: {summary.get('size_mb', '?')} MB • {summary.get('container', '')}"
    return f"{head}\n{details}"[:1000]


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
    time_mode = form.get("time_mode", "recent")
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
        "width": 0,
        "height": 0,
        "sample_rate": 44100,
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
        elif ctype == "audio" and not meta["has_audio"]:
            meta["has_audio"] = True
            sr = s.get("sample_rate")
            if sr:
                try:
                    sr_val = int(sr)
                    if 8000 <= sr_val <= 192000:
                        meta["sample_rate"] = sr_val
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
        "stealth": {
            "grain": (5, 10),
            "vignette": (0.08, 0.20),
            "crop": (1.0, 2.5),
            "rot": (0.3, 0.9),
            "drift": (1, 2),
            "resample": [85, 90, 95],
            "bright": (-0.015, 0.018),
            "contrast": (0.98, 1.04),
            "sat": (0.98, 1.05),
            "sharpen": (-0.1, 0.4),
            "speed": (0.985, 1.030),
            "trim": (0.05, 0.25),
            "pitch": (0.5, 1.5),
            "lowpass": [14000, 15000, 16000],
            "crf": (21, 24),
        },
        "balanced": {
            "grain": (7, 14),
            "vignette": (0.12, 0.26),
            "crop": (1.5, 3.5),
            "rot": (0.5, 1.4),
            "drift": (1, 3),
            "resample": [80, 85, 90],
            "bright": (-0.022, 0.024),
            "contrast": (0.97, 1.06),
            "sat": (0.97, 1.07),
            "sharpen": (-0.2, 0.5),
            "speed": (0.975, 1.038),
            "trim": (0.08, 0.35),
            "pitch": (0.5, 2.0),
            "lowpass": [13000, 14000, 15000],
            "crf": (22, 25),
        },
        "max": {
            "grain": (10, 18),
            "vignette": (0.15, 0.32),
            "crop": (2.0, 4.5),
            "rot": (0.7, 1.8),
            "drift": (2, 4),
            "resample": [75, 80, 85],
            "bright": (-0.028, 0.030),
            "contrast": (0.96, 1.08),
            "sat": (0.96, 1.09),
            "sharpen": (-0.3, 0.7),
            "speed": (0.965, 1.045),
            "trim": (0.10, 0.45),
            "pitch": (1.0, 2.5),
            "lowpass": [12000, 13000, 14000],
            "crf": (23, 26),
        },
    }
    p = profiles.get(intensity, profiles["balanced"])

    mix_devices = base_form.get("mix_devices") == "on"
    remove_audio = base_form.get("remove_audio") == "on"
    base_device = base_form.get("device_preset", "iphone16pro")
    native_mov = base_form.get("native_mov") == "on"
    location_preset = base_form.get("location_preset", "off")
    gps_jitter = base_form.get("gps_jitter") == "on"
    time_mode = base_form.get("time_mode", "recent")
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
            d_make, d_model, d_soft = DEVICE_PRESETS[dev_key]
        else:
            dev_key = base_device
            if dev_key in DEVICE_PRESETS:
                d_make, d_model, d_soft = DEVICE_PRESETS[dev_key]
            else:
                d_make = base_form.get("meta_make", "")
                d_model = base_form.get("meta_model", "")
                d_soft = base_form.get("meta_software", "")

        img_num = random.randint(1042, 9889)
        while img_num in used_img_nums:
            img_num = random.randint(1042, 9889)
        used_img_nums.add(img_num)

        grain_val = random.randint(p["grain"][0], p["grain"][1])
        grain_style = "cmos" if random.random() < 0.8 else "uniform"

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
            "keep_resolution": "on",
            "rotate_deg": f"{round(rot_sign * random.uniform(*p['rot']), 1):.1f}",
            "drift_px": str(random.randint(*p["drift"])),
            "_drift_fx": f"{round(random.uniform(1.2, 2.3), 2):.2f}",
            "_drift_fy": f"{round(random.uniform(1.0, 2.0), 2):.2f}",
            "_drift_px": f"{round(random.uniform(0.0, 6.28), 2):.2f}",
            "_drift_py": f"{round(random.uniform(0.0, 6.28), 2):.2f}",
            "resample_pct": str(random.choice(p["resample"])),
            "target_fps": random.choice(["29.97", "29.97", "30"]),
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
    inp: str, out_dir: str, uid: str, form: dict, video_info: dict
) -> tuple[list[str], str, str, str, dict]:
    grain = parse_int(form.get("grain"), 8, 0, 20)
    grain_style = form.get("grain_style", "cmos")
    temporal_grain = form.get("temporal_grain") == "on"
    crop_pct = parse_float(form.get("crop_pct"), 1.5, 0.0, 6.0)
    bright = parse_float(form.get("brightness"), 0.015, -0.10, 0.10)
    contrast = parse_float(form.get("contrast"), 1.02, 0.90, 1.15)
    saturation = parse_float(form.get("saturation"), 1.02, 0.90, 1.20)
    sharpen = parse_float(form.get("sharpen"), 0.2, -1.0, 1.5)
    vignette = parse_float(form.get("vignette"), 0.15, 0.0, 0.45)
    hflip = form.get("hflip") == "on"

    keep_resolution = form.get("keep_resolution") == "on"
    rotate_deg = parse_float(form.get("rotate_deg"), 0.6, -2.5, 2.5)
    drift_px = parse_int(form.get("drift_px"), 1, 0, 5)
    drift_fx = parse_float(form.get("_drift_fx"), 1.7, 0.8, 3.0)
    drift_fy = parse_float(form.get("_drift_fy"), 1.3, 0.8, 3.0)
    drift_phase_x = parse_float(form.get("_drift_px"), 0.0, 0.0, 6.28)
    drift_phase_y = parse_float(form.get("_drift_py"), 0.0, 0.0, 6.28)
    resample_pct = parse_int(form.get("resample_pct"), 90, 70, 100)
    fps_key = form.get("target_fps", "29.97")
    if fps_key not in FPS_OPTIONS:
        fps_key = "orig"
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

    device_preset = form.get("device_preset", "iphone16pro")
    if device_preset in DEVICE_PRESETS:
        d_make, d_model, d_soft = DEVICE_PRESETS[device_preset]
        meta_make = clean_meta(form.get("meta_make") or d_make)
        meta_model = clean_meta(form.get("meta_model") or d_model)
        meta_software = clean_meta(form.get("meta_software") or d_soft)
    elif device_preset == "custom":
        meta_make = clean_meta(form.get("meta_make", ""))
        meta_model = clean_meta(form.get("meta_model", ""))
        meta_software = clean_meta(form.get("meta_software", ""))
    else:
        device_preset = "strip"
        meta_make = meta_model = meta_software = ""

    is_apple = device_preset != "strip" and meta_make.lower() == "apple"
    is_samsung = device_preset != "strip" and meta_make.lower() == "samsung"

    clean_container = form.get("clean_container") == "on"
    strip_x264_sei = form.get("strip_x264_sei") == "on"
    native_mov = form.get("native_mov") == "on"
    crf = parse_int(form.get("crf"), 23, 18, 28)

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
    duration = video_info["duration"]
    orig_w = video_info["width"]
    orig_h = video_info["height"]
    sample_rate = video_info["sample_rate"]
    target_w = (orig_w // 2) * 2
    target_h = (orig_h // 2) * 2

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

    vf_parts = []

    rot_factor = 1.0
    if abs(rotate_deg) >= 0.05:
        rad = rotate_deg * math.pi / 180.0
        vf_parts.append(f"rotate={rad:.6f}:bilinear=1:fillcolor=black")
        aspect_max = max(orig_w / orig_h, orig_h / orig_w) if (orig_w > 0 and orig_h > 0) else 1.78
        abs_rad = abs(rad)
        rot_factor = (1.0 / (math.cos(abs_rad) + aspect_max * math.sin(abs_rad))) * 0.992

    user_factor = 1.0 - (crop_pct / 100.0)
    crop_factor = max(0.78, user_factor * rot_factor)
    if drift_px > 0:
        min_dim = min(orig_w, orig_h) if (orig_w > 0 and orig_h > 0) else 480
        drift_max_factor = max(0.78, (min_dim - (2 * drift_px + 4)) / min_dim)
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

    if resample_pct < 100:
        rf = resample_pct / 100.0
        vf_parts.append(
            f"scale=trunc(iw*{rf:.3f}/2)*2:trunc(ih*{rf:.3f}/2)*2:flags=bicubic"
        )
        if keep_resolution and target_w > 0 and target_h > 0:
            vf_parts.append(f"scale={target_w}:{target_h}:flags=lanczos")
        else:
            inv_rf = 1.0 / rf
            vf_parts.append(
                f"scale=trunc(iw*{inv_rf:.4f}/2)*2:trunc(ih*{inv_rf:.4f}/2)*2:flags=lanczos"
            )
    elif keep_resolution and target_w > 0 and target_h > 0 and (crop_factor < 0.999 or drift_px > 0):
        vf_parts.append(f"scale={target_w}:{target_h}:flags=lanczos")

    if hflip:
        vf_parts.append("hflip")

    if bright != 0.0 or contrast != 1.0 or saturation != 1.0:
        vf_parts.append(
            f"eq=brightness={bright:.3f}:contrast={contrast:.3f}:saturation={saturation:.3f}"
        )

    if sharpen != 0.0:
        vf_parts.append(f"unsharp=5:5:{sharpen:.2f}:5:5:0.0")

    if vignette > 0.01:
        vf_parts.append(f"vignette=angle={vignette:.2f}")

    if grain > 0:
        base_flag = "a" if grain_style == "cmos" else "u"
        flags = f"t+{base_flag}" if temporal_grain else base_flag
        vf_parts.append(f"noise=alls={grain}:allf={flags}")

    if speed != 1.0:
        vf_parts.append(f"setpts={round(1.0 / speed, 6)}*PTS")

    if target_fps:
        vf_parts.append(f"fps={target_fps}")

    vf_chain = ",".join(vf_parts)

    cmd = ["ffmpeg", "-y"]
    if applied_trim_start > 0:
        cmd.extend(["-ss", f"{applied_trim_start:.2f}"])
    if applied_trim_end > 0 and duration > 0:
        keep_dur = max(0.5, duration - applied_trim_start - applied_trim_end)
        cmd.extend(["-t", f"{keep_dur:.2f}"])
    cmd.extend(["-i", inp])

    keep_audio = (not remove_audio) and video_has_audio
    use_ambient = keep_audio and ambient_noise
    if use_ambient:
        cmd.extend([
            "-f", "lavfi",
            "-i", f"anoisesrc=color=pink:sample_rate={sample_rate}:amplitude={ambient_amp:.4f}",
        ])

    vol_db = 0.0
    if keep_audio:
        af_parts = []
        pitch_factor = 1.0 + (audio_pitch / 100.0)
        if abs(audio_pitch) >= 0.1:
            new_rate = int(round(sample_rate * pitch_factor))
            af_parts.append(f"asetrate={new_rate}")
            af_parts.append(f"aresample={sample_rate}")
            needed_tempo = speed / pitch_factor
        else:
            needed_tempo = speed

        if abs(needed_tempo - 1.0) >= 0.0005:
            af_parts.append(f"atempo={needed_tempo:.5f}")

        if audio_lowpass < 20000:
            af_parts.append(f"lowpass=f={audio_lowpass}")

        if audio_tweak:
            vol_db = round(random.choice([-1, 1]) * random.uniform(0.4, 1.2), 2)
            af_parts.append(f"volume={vol_db}dB")
            af_parts.append("highpass=f=25")

        if use_ambient:
            if af_parts:
                a_chain = ",".join(af_parts)
                fc = (
                    f"[0:v:0]{vf_chain}[vout];"
                    f"[0:a:0]{a_chain}[a0];"
                    f"[a0][1:a:0]amix=inputs=2:duration=first:dropout_transition=0,volume=2[aout]"
                )
            else:
                fc = (
                    f"[0:v:0]{vf_chain}[vout];"
                    f"[0:a:0][1:a:0]amix=inputs=2:duration=first:dropout_transition=0,volume=2[aout]"
                )
            cmd.extend(["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]"])
        else:
            cmd.extend(["-map", "0:v:0", "-vf", vf_chain, "-map", "0:a:0"])
            if af_parts:
                cmd.extend(["-filter:a", ",".join(af_parts)])
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        cmd.extend(["-map", "0:v:0", "-vf", vf_chain, "-an"])

    cmd.extend([
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level:v", "4.1",
        "-g", "30",
        "-pix_fmt", "yuv420p",
        "-crf", str(crf),
        "-preset", "veryfast",
        "-map_metadata", "-1",
        "-map_metadata:s:v", "-1",
        "-map_chapters", "-1",
        "-movflags", "+faststart+use_metadata_tags",
    ])
    if keep_audio:
        cmd.extend(["-map_metadata:s:a", "-1"])

    if strip_x264_sei:
        cmd.extend(["-bsf:v", "filter_units=remove_types=6"])

    if clean_container:
        cmd.extend([
            "-fflags", "+bitexact",
            "-flags:v", "+bitexact",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
        ])
        if keep_audio:
            cmd.extend(["-flags:a", "+bitexact"])

    if device_preset != "strip":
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

    if rec_dt is not None:
        utc_dt = rec_dt.astimezone(timezone.utc)
        cmd.extend(["-metadata", f"creation_time={utc_dt.strftime('%Y-%m-%dT%H:%M:%S.000000Z')}"])
        if is_apple:
            cmd.extend([
                "-metadata",
                f"com.apple.quicktime.creationdate={rec_dt.strftime('%Y-%m-%dT%H:%M:%S%z')}",
            ])

    gps_summary = "Off"
    if lat is not None and lon is not None:
        iso_full = format_iso6709(lat, lon, alt)
        iso_short = format_iso6709(lat, lon, None)
        if is_apple:
            cmd.extend(["-metadata", f"com.apple.quicktime.location.ISO6709={iso_full}"])
            cmd.extend(["-metadata", f"location={iso_short}"])
        else:
            cmd.extend(["-metadata", f"location={iso_short}"])
            cmd.extend(["-metadata", f"location-eng={iso_short}"])
        gps_summary = f"{loc_label} ({lat:.4f}, {lon:.4f})"

    cmd.append(outp)

    audio_parts = []
    if not keep_audio:
        audio_desc = "Removed"
    else:
        if abs(audio_pitch) >= 0.1:
            audio_parts.append(f"Pitch {audio_pitch:+.1f}%")
        if audio_lowpass < 20000:
            audio_parts.append(f"LP {audio_lowpass // 1000}kHz")
        if audio_tweak:
            audio_parts.append(f"{vol_db:+.1f}dB")
        if use_ambient:
            audio_parts.append("Room tone")
        audio_desc = ", ".join(audio_parts) if audio_parts else "Original"

    res_desc = f"{target_w}x{target_h}" if (keep_resolution and target_w > 0) else "Cropped"
    sign = "+" if tz_minutes >= 0 else "-"
    tz_h, tz_m = divmod(abs(tz_minutes), 60)
    tz_label = f"UTC{sign}{tz_h:02d}:{tz_m:02d}"
    time_summary = rec_dt.strftime(f"%Y-%m-%d %H:%M ({tz_label})") if rec_dt else "Stripped"

    container_flags = ["MOV" if use_mov else "MP4"]
    if strip_x264_sei:
        container_flags.append("No x264 SEI")
    if clean_container:
        container_flags.append("BT.709")

    style_lbl = "CMOS" if grain_style == "cmos" else "Unif"
    summary = {
        "filename": download_name,
        "mirrored": hflip,
        "device": (
            "Stripped"
            if device_preset == "strip"
            else f"{meta_make} {meta_model} ({meta_software})".strip()
        ),
        "location": gps_summary,
        "recorded": time_summary,
        "geometry": f"Crop {crop_pct:.1f}% / Rot {rotate_deg:+.1f}° / Drift {drift_px}px",
        "resample": f"{resample_pct}% → {res_desc}",
        "grain": f"{grain} ({style_lbl}) / Vig {vignette:.2f}",
        "fps_speed": f"{speed:.3f}x / {fps_key if fps_key != 'orig' else 'Orig'} fps",
        "audio": audio_desc,
        "container": " • ".join(container_flags),
        "crf": crf,
    }
    return cmd, outp, out_mime, download_name, summary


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
            cmd, outp, out_mime, download_name, summary = build_ffmpeg_command(
                inp, OUT, uid, request.form, video_info
            )

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                app.logger.error("FFmpeg failed: %s", result.stderr)
                return f"Video processing failed: {result.stderr[-350:]}", 500

            out_size = os.path.getsize(outp)
            summary["size_mb"] = round(out_size / (1024 * 1024), 2)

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

    return render_template(
        "index.html",
        pin_enabled=bool(APP_PIN),
        tg_env_ready=bool(ENV_TG_TOKEN and ENV_TG_CHAT_ID),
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
    intensity = request.form.get("batch_intensity", "balanced")
    if intensity not in {"stealth", "balanced", "max"}:
        intensity = "balanced"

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
    if not BATCH_ID_RE.match(batch_id):
        return jsonify({"error": "Invalid batch ID."}), 400

    batch_dir = os.path.join(BATCH_ROOT, batch_id)
    manifest_path = os.path.join(batch_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return jsonify({"error": "Batch expired or not found. Please upload again."}), 404

    with open(manifest_path, "r", encoding="utf-8") as mf:
        manifest = json.load(mf)

    variants = manifest.get("variants", [])
    if idx < 0 or idx >= len(variants):
        return jsonify({"error": "Variant index out of range."}), 400

    inp = manifest["input_path"]
    if not os.path.isfile(inp):
        return jsonify({"error": "Source video missing. Please upload again."}), 404

    out_dir = os.path.join(batch_dir, "out")
    os.makedirs(out_dir, exist_ok=True)

    existing_names = {
        info.get("filename", "") for info in manifest.get("rendered", {}).values()
    }
    variant_form = dict(variants[idx])
    uid = f"v{idx}_{uuid.uuid4().hex[:8]}"
    cmd, outp, out_mime, download_name, summary = build_ffmpeg_command(
        inp, out_dir, uid, variant_form, manifest["video_info"]
    )
    if download_name in existing_names:
        root, ext = os.path.splitext(download_name)
        download_name = f"{root}_{idx + 1}{ext}"
        summary["filename"] = download_name

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        app.logger.error("Batch FFmpeg failed on #%d: %s", idx, result.stderr)
        return jsonify({"error": f"FFmpeg failed on video #{idx + 1}: {result.stderr[-250:]}"}), 500

    out_size = os.path.getsize(outp)
    summary["size_mb"] = round(out_size / (1024 * 1024), 2)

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

    manifest["rendered"][str(idx)] = {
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

    return jsonify({
        "index": idx,
        "filename": download_name,
        "download_url": f"/batch/{batch_id}/file/{idx}",
        "telegram_url": f"/batch/{batch_id}/telegram/{idx}",
        "tg_ok": tg_ok,
        "tg_msg": tg_msg,
        "summary": summary,
    })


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
