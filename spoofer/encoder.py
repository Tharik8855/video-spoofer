"""Builds and runs the FFmpeg export command; batch variant settings."""

import math
import os
import random
import re
import struct
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

from . import look
from .config import JOB_ROOT, RENDER_TIMEOUT, logger
from .container import scrub_video_leaks
from .media import (
    has_hevc_encoder,
    hdr_kind,
    hdr_to_sdr_filter,
    inspect_export,
)
from .presets import (
    BITRATE_PROFILES,
    CITY_PRESETS,
    DEVICE_PRESETS,
    FPS_OPTIONS,
    LOW_BITRATE_PROFILES,
    MIX_DEVICE_KEYS,
    clean_meta,
    enforce_device_software,
)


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


def resolve_recording_time(form: dict, city_tz_minutes: int | None) -> tuple[datetime | None, int]:
    time_mode = form.get("time_mode", "strip")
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
    base_device = base_form.get("device_preset", "strip")
    native_mov = base_form.get("native_mov", "on") == "on"
    iphone_sideways = base_form.get("iphone_sideways", "off") == "on"
    graft_donor = base_form.get("graft_donor", "off") == "on"
    video_codec = base_form.get("video_codec", "h264")
    output_res = base_form.get("output_res", "keep")
    bitrate_cap = base_form.get("bitrate_cap", "crf_unlim")
    location_preset = base_form.get("location_preset", "off")
    gps_jitter = base_form.get("gps_jitter") == "on"
    time_mode = base_form.get("time_mode", "strip")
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
            "auto_downscale": base_form.get("auto_downscale", "off"),
            "rotate_deg": f"{round(rot_sign * random.uniform(*p['rot']), 1):.1f}",
            "drift_px": str(random.randint(*p["drift"])),
            "_drift_fx": f"{round(random.uniform(1.2, 2.3), 2):.2f}",
            "_drift_fy": f"{round(random.uniform(1.0, 2.0), 2):.2f}",
            "_drift_px": f"{round(random.uniform(0.0, 6.28), 2):.2f}",
            "_drift_py": f"{round(random.uniform(0.0, 6.28), 2):.2f}",
            "resample_pct": str(random.choice(p["resample"])),
            "target_fps": "orig",  # keep the clip's own frame rate (no stutter / lost smoothness)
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
            "gps_jitter": "on" if gps_jitter else "off",
            "custom_lat": custom_lat,
            "custom_lon": custom_lon,
            "custom_alt": custom_alt,
            "time_mode": time_mode,
            "tz_offset": tz_offset,
            "browser_tz_offset": browser_tz,
            "custom_datetime": custom_dt,
            "_batch_mins_ago": str(used_mins_ago[i]),
            "_batch_time_jitter_sec": str((i - count // 2) * random.randint(180, 540)),
            "strip_x264_sei": base_form.get("strip_x264_sei", "off"),
            "clean_container": base_form.get("clean_container", "off"),
            "crf": str(random.randint(*p["crf"])),
        }
        if base_form.get("batch_timing") != "on":
            cfg.update(speed="1", trim_start="0", trim_end="0")
        if base_form.get("batch_audio") != "on":
            cfg.update(audio_pitch="0", audio_lowpass="20000", audio_tweak="off", ambient_noise="off")
        cfg.update({k: base_form[k] for k in look.LOOK_FIELDS if k in base_form})
        variants.append(cfg)

    return variants


def build_ffmpeg_command(
    inp: str,
    out_dir: str,
    uid: str,
    form: dict,
    video_info: dict,
    donor_info: dict | None = None,
    grade: dict | None = None,
) -> tuple[list[str], dict]:
    """Build FFmpeg command + execution metadata dict."""
    if not video_info.get("width") or not video_info.get("height"):
        raise ValueError("No readable video stream. Choose a valid video file.")
    if form.get("lossless_copy") == "on":
        remove_audio = form.get("remove_audio") == "on"
        keep_audio = (not remove_audio) and video_info.get("has_audio", False)
        vcodec = (video_info.get("video_codec") or "").lower()
        acodec = (video_info.get("audio_codec") or "").lower()
        if vcodec not in {"h264", "hevc", "h265"}:
            raise ValueError(f"Stream copy cannot export {vcodec or 'unknown video'} to MP4 here. Disable stream copy to re-encode.")
        if keep_audio and acodec not in {"aac", "mp3", "alac"}:
            raise ValueError(f"Stream copy cannot copy {acodec or 'unknown audio'}. Remove audio or disable stream copy.")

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

        cmd.extend(["-c:v", "copy"])
        if vcodec in {"hevc", "h265"}:
            cmd.extend(["-tag:v", "hvc1"])
        if keep_audio:
            cmd.extend(["-c:a", "copy", "-map_metadata:s:a", "-1"])
        cmd.extend([
            "-map_metadata", "-1", "-map_metadata:s:v", "-1",
            "-map_chapters", "-1", "-movflags", "+faststart", "-f", "mp4", outp,
        ])

        w = video_info.get("width", 0)
        h = video_info.get("height", 0)
        res_str = f"{w}x{h}" if (w and h) else "Original"
        summary = {
            "filename": download_name,
            "mirrored": False,
            "device": "No device preset",
            "lens": "-",
            "location": "Off",
            "recorded": "Stripped",
            "geometry": "Unchanged",
            "physics": "Stream copy",
            "resample": f"Original ({res_str})",
            "grain": "0 (Original)",
            "fps_speed": "1.000x / Original fps",
            "audio": "Original (stream copy)" if keep_audio else "Removed",
            "container": "MP4 (stream copy)",
            "crf": None,
            "donor_tracks": 0,
        }
        ctx = {
            "outp": outp,
            "out_mime": "video/mp4",
            "download_name": download_name,
            "is_apple_clean": False,
            "use_mov": False,
            "clean_container": False,  # NEVER binary-patch clean MP4 exports!
            "expected_out_dur": video_info.get("video_duration") or video_info.get("duration", 0.0),
            "expected_video": vcodec,
            "expected_audio": acodec if keep_audio else "",
            "expected_size": (w, h),
            "stream_copy": True,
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

    # Only reduce resolution if the user explicitly selected the low-bitrate safeguard.
    low_bitrate_downscaled = False
    if (
        output_res == "keep"
        and form.get("auto_downscale") == "on"
        and bitrate_key in LOW_BITRATE_PROFILES
        and max(video_info.get("width", 0), video_info.get("height", 0)) > 1920
    ):
        output_res = "1080p"
        low_bitrate_downscaled = True

    rotate_deg = parse_float(form.get("rotate_deg"), 0.0, -2.5, 2.5)
    drift_px = parse_int(form.get("drift_px"), 0, 0, 5)
    drift_fx = parse_float(form.get("_drift_fx"), 1.7, 0.8, 3.0)
    drift_fy = parse_float(form.get("_drift_fy"), 1.3, 0.8, 3.0)
    drift_phase_x = parse_float(form.get("_drift_px"), 0.0, 0.0, 6.28)
    drift_phase_y = parse_float(form.get("_drift_py"), 0.0, 0.0, 6.28)
    resample_pct = parse_int(form.get("resample_pct"), 100, 70, 100)
    fps_key = form.get("target_fps", "orig")
    if fps_key not in FPS_OPTIONS:
        fps_key = "orig"
    target_fps = FPS_OPTIONS[fps_key]

    speed = parse_float(form.get("speed"), 1.0, 0.95, 1.05)
    trim_start = parse_float(form.get("trim_start"), 0.0, 0.0, 1.0)
    trim_end = parse_float(form.get("trim_end"), 0.0, 0.0, 1.0)
    audio_pitch = parse_float(form.get("audio_pitch"), 0.0, -3.0, 3.0)
    audio_lowpass = parse_int(form.get("audio_lowpass"), 20000, 12000, 20000)
    audio_tweak = form.get("audio_tweak") == "on"
    ambient_noise = form.get("ambient_noise") == "on"
    ambient_amp = parse_float(form.get("_ambient_amp"), 0.0016, 0.0005, 0.005)
    remove_audio = form.get("remove_audio") == "on"

    # Device tags are opt-in, independent of the colour reference.
    device_preset = form.get("device_preset", "strip")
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

    clean_container = form.get("clean_container", "off") == "on"
    strip_x264_sei = form.get("strip_x264_sei", "off") == "on"
    native_mov = form.get("native_mov", "on") == "on"
    iphone_sideways = form.get("iphone_sideways", "off") == "on"
    graft_donor = form.get("graft_donor", "off") == "on"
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
    # The picture determines the edit length. Short soundtracks may end in silence.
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

    trimmed_dur = max(0.0, duration - applied_trim_start - applied_trim_end) if duration > 0 else 0.0
    expected_out_dur = round(trimmed_dur / speed, 3) if trimmed_dur > 0 else 0.0

    # Sideways iPhone encoding applies to Apple .MOV vertical videos (height > width)
    is_portrait_out = target_h > target_w
    sideways_active = use_mov and is_apple and iphone_sideways and clean_container and is_portrait_out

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

    if grade and (grade["strength"] or grade["tone"]):
        vf_parts.append(look.grade_filter(grade))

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

    # Adaptive grain replaces manual/batch grain to avoid doubling the noise.
    if grade and grade["grain"]:
        grain = grade["grain"]
        vf_parts.append(f"noise=c0s={grain}:c0f=t+u")
    elif grain > 0:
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
    if trimmed_dur > 0 and applied_trim_end > 0:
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
        if expected_out_dur > 0:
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
        and not applied_trim_start and not applied_trim_end
        and (not raw_a_dur or not duration or abs(raw_a_dur - duration) <= 0.04)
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
        audio_sync_tail = f",apad,atrim=0:{expected_out_dur:.3f},asetpts=PTS-STARTPTS" if expected_out_dur > 0 else ""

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
                "-c:v", "libx264", "-profile:v", "high",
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

    if expected_out_dur > 0:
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
    if grade and grade["grain"]:
        style_lbl = "Adaptive luma"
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
        "crf": None if target_bv else crf,
        "donor_tracks": len(donor_mebx),
    }
    if grade:
        summary["look"] = grade
    if output_res == "keep" and bitrate_key in LOW_BITRATE_PROFILES and max(orig_w, orig_h) > 1920:
        summary["res_note"] = "Source dimensions retained. The selected bitrate may reduce fine detail."
    if hdr_src:
        summary["hdr_note"] = f"HDR ({hdr_src}) → normal colours"
    if low_bitrate_downscaled:
        summary["res_note"] = "Reduced to 1080p for the selected bitrate. Choose uncapped quality to retain source dimensions."
    ctx = {
        "outp": outp,
        "out_mime": out_mime,
        "download_name": download_name,
        "is_apple_clean": clean_container and is_apple,
        "use_mov": use_mov,
        "clean_container": clean_container,
        "expected_out_dur": expected_out_dur,
        "expected_video": "hevc" if use_hevc else "h264",
        "expected_audio": "aac" if keep_audio else "",
        "check_audio_duration": keep_audio and bool(expected_out_dur),
        "expected_size": (target_w, target_h),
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
    import threading

    progress = ["-progress", "pipe:1", "-nostats"] if on_progress else []
    run_cmd = [cmd[0], "-nostdin", "-v", "error", *progress, *cmd[1:]]
    with tempfile.TemporaryFile(dir=JOB_ROOT) as errors:
        with subprocess.Popen(run_cmd, stdout=subprocess.PIPE, stderr=errors, text=True) as proc:
            expired = threading.Event()

            def stop():
                expired.set()
                proc.kill()

            timer = threading.Timer(RENDER_TIMEOUT, stop)
            timer.daemon = True
            timer.start()
            try:
                for line in proc.stdout:
                    key, _, val = line.strip().partition("=")
                    if on_progress and key == "out_time_us" and expected_dur > 0:
                        try:
                            secs = int(val) / 1_000_000.0
                        except ValueError:
                            continue
                        on_progress(max(0.0, min(0.99, secs / expected_dur)))
                proc.wait()
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
            if expired.is_set():
                return _FFResult(1, "Export timed out. Try a shorter clip or lower resolution.")
        errors.seek(0, os.SEEK_END)
        errors.seek(max(0, errors.tell() - 1500))
        return _FFResult(proc.returncode, errors.read().decode("utf-8", "replace"))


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
    source = look.Samples(inp, video_info)
    try:
        grade = look.plan(form, source)
        cmd, ctx = build_ffmpeg_command(inp, out_dir, uid, form, video_info, donor_info=donor_info, grade=grade)
    except (OSError, subprocess.SubprocessError):
        return False, "Could not sample this video. Try a shorter clip or disable the visual effects.", {}
    except ValueError as exc:
        return False, str(exc), {}
    exp_dur = float(ctx.get("expected_out_dur") or video_info.get("duration") or 0.0)
    result = _run_ffmpeg(cmd, exp_dur, on_progress)

    if result.returncode != 0 and ctx.get("used_donor") and not result.stderr.startswith("Export timed out"):
        logger.warning("Donor grafting failed, retrying without donor: %s", result.stderr[-250:])
        if os.path.exists(ctx["outp"]):
            os.remove(ctx["outp"])
        cmd, ctx = build_ffmpeg_command(inp, out_dir, uid, form, video_info, donor_info=None, grade=grade)
        result = _run_ffmpeg(cmd, exp_dur, on_progress)
        if result.returncode == 0:
            ctx["summary"]["donor_note"] = "Donor track incompatible — exported clean without mebx"

    if result.returncode != 0:
        logger.error("FFmpeg failed: %s", result.stderr)
        if os.path.isfile(ctx["outp"]):
            os.remove(ctx["outp"])
        return False, result.stderr[-350:] or "Encoder stopped unexpectedly.", ctx

    if ctx["clean_container"] and ctx["use_mov"]:
        scrub_video_leaks(
            ctx["outp"],
            is_apple=ctx["is_apple_clean"],
            use_mov=ctx["use_mov"],
            duration_sec=ctx["expected_out_dur"],
            force_sideways_matrix=ctx["sideways_active"],
            top_meta_items=ctx["top_meta_items"],
            video_meta_items=ctx["video_meta_items"],
        )
    try:
        ctx["summary"]["inspection"] = inspect_export(ctx["outp"], ctx)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if os.path.isfile(ctx["outp"]):
            os.remove(ctx["outp"])
        return False, f"Output check failed. {exc}", ctx

    if form.get("measure_quality", "on") == "on":
        ctx["summary"]["quality"] = look.compare(source, ctx)
    out_size = os.path.getsize(ctx["outp"])
    ctx["out_size"] = out_size
    ctx["summary"]["size_mb"] = round(out_size / (1024 * 1024), 2)
    return True, "", ctx
