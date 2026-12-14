import json
import math
import os
import random
import subprocess
import uuid
from datetime import datetime, timezone
from flask import Flask, request, render_template, Response, stream_with_context

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB max upload

UPLOAD = "/tmp/uploads"
OUT = "/tmp/outputs"
os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(OUT, exist_ok=True)

DEVICE_PRESETS = {
    "iphone16pro": ("Apple", "iPhone 16 Pro", "18.2"),
    "iphone15pro": ("Apple", "iPhone 15 Pro", "17.6.1"),
    "iphone14": ("Apple", "iPhone 14", "17.4.1"),
    "s24ultra": ("samsung", "SM-S928B", "S928BXXU3AXH7"),
}

FPS_OPTIONS = {
    "orig": None,
    "29.97": "30000/1001",
    "30": "30",
    "24": "24",
    "23.976": "24000/1001",
}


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


def build_ffmpeg_command(inp: str, outp: str, form: dict, video_info: dict) -> tuple[list[str], dict]:
    # Visual & Grain
    grain = parse_int(form.get("grain"), 3, 0, 10)
    temporal_grain = form.get("temporal_grain") == "on"
    crop_pct = parse_float(form.get("crop_pct"), 1.5, 0.0, 5.0)
    bright = parse_float(form.get("brightness"), 0.015, -0.10, 0.10)
    contrast = parse_float(form.get("contrast"), 1.02, 0.90, 1.15)
    saturation = parse_float(form.get("saturation"), 1.02, 0.90, 1.20)
    sharpen = parse_float(form.get("sharpen"), 0.2, -1.0, 1.5)
    hflip = form.get("hflip") == "on"

    # Anti-Watermark Geometry & FPS
    keep_resolution = form.get("keep_resolution") == "on"
    rotate_deg = parse_float(form.get("rotate_deg"), 0.5, -2.0, 2.0)
    drift_px = parse_int(form.get("drift_px"), 1, 0, 4)
    resample_pct = parse_int(form.get("resample_pct"), 90, 75, 100)
    fps_key = form.get("target_fps", "29.97")
    if fps_key not in FPS_OPTIONS:
        fps_key = "orig"
    target_fps = FPS_OPTIONS[fps_key]

    # Speed, Trim & Audio
    speed = parse_float(form.get("speed"), 1.02, 0.95, 1.05)
    trim_start = parse_float(form.get("trim_start"), 0.1, 0.0, 1.0)
    trim_end = parse_float(form.get("trim_end"), 0.1, 0.0, 1.0)
    audio_pitch = parse_float(form.get("audio_pitch"), 1.0, -3.0, 3.0)
    audio_lowpass = parse_int(form.get("audio_lowpass"), 15000, 12000, 20000)
    audio_tweak = form.get("audio_tweak") == "on"
    ambient_noise = form.get("ambient_noise") == "on"
    remove_audio = form.get("remove_audio") == "on"

    # Metadata & Container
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

    clean_container = form.get("clean_container") == "on"
    set_creation_time = form.get("set_creation_time") == "on"
    crf = parse_int(form.get("crf"), 23, 18, 28)

    video_has_audio = video_info["has_audio"]
    duration = video_info["duration"]
    orig_w = video_info["width"]
    orig_h = video_info["height"]
    sample_rate = video_info["sample_rate"]
    target_w = (orig_w // 2) * 2
    target_h = (orig_h // 2) * 2

    # Safe micro-trim so short clips never collapse to 0s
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

    # Video filter chain
    vf_parts = []

    # 1. Micro-rotation (auto-computes safe inner crop so zero black corners appear)
    rot_factor = 1.0
    if abs(rotate_deg) >= 0.05:
        rad = rotate_deg * math.pi / 180.0
        vf_parts.append(f"rotate={rad:.6f}:bilinear=1:fillcolor=black")
        aspect_max = max(orig_w / orig_h, orig_h / orig_w) if (orig_w > 0 and orig_h > 0) else 1.78
        abs_rad = abs(rad)
        rot_factor = (1.0 / (math.cos(abs_rad) + aspect_max * math.sin(abs_rad))) * 0.992

    # 2. Crop + optional handheld drift
    user_factor = 1.0 - (crop_pct / 100.0)
    crop_factor = max(0.80, user_factor * rot_factor)
    if drift_px > 0:
        min_dim = min(orig_w, orig_h) if (orig_w > 0 and orig_h > 0) else 480
        drift_max_factor = max(0.80, (min_dim - (2 * drift_px + 4)) / min_dim)
        crop_factor = min(crop_factor, drift_max_factor)
        vf_parts.append(
            f"crop=trunc(iw*{crop_factor:.4f}/2)*2:trunc(ih*{crop_factor:.4f}/2)*2:"
            f"x=(iw-ow)/2+{drift_px}*sin(t*1.7):y=(ih-oh)/2+{drift_px}*cos(t*1.3)"
        )
    elif crop_factor < 0.999:
        vf_parts.append(
            f"crop=trunc(iw*{crop_factor:.4f}/2)*2:trunc(ih*{crop_factor:.4f}/2)*2"
        )
    else:
        vf_parts.append("crop=trunc(iw/2)*2:trunc(ih/2)*2")

    # 3. Downscale-then-upscale resampling + restore standard resolution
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

    # 4. Flip, color, sharpen, grain (grain applied AFTER final scale so it stays crisp)
    if hflip:
        vf_parts.append("hflip")

    if bright != 0.0 or contrast != 1.0 or saturation != 1.0:
        vf_parts.append(
            f"eq=brightness={bright:.3f}:contrast={contrast:.3f}:saturation={saturation:.3f}"
        )

    if sharpen != 0.0:
        vf_parts.append(f"unsharp=5:5:{sharpen:.2f}:5:5:0.0")

    if grain > 0:
        flags = "t+u" if temporal_grain else "u"
        vf_parts.append(f"noise=alls={grain}:allf={flags}")

    # 5. Speed & FPS resampling
    if speed != 1.0:
        vf_parts.append(f"setpts={round(1.0 / speed, 6)}*PTS")

    if target_fps:
        vf_parts.append(f"fps={target_fps}")

    vf_chain = ",".join(vf_parts)

    # Build FFmpeg command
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
            "-i", f"anoisesrc=color=pink:sample_rate={sample_rate}:amplitude=0.0016",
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
            # Keep both video and audio inside one -filter_complex for universal FFmpeg compatibility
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

    # Video codec + color tags + clean container flags (explicitly drops auxiliary/C2PA streams)
    cmd.extend([
        "-c:v", "libx264",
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

    # Metadata & track handler spoofing
    if device_preset != "strip":
        is_apple = meta_make.lower() == "apple"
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

    if set_creation_time:
        now_utc = datetime.now(timezone.utc)
        cmd.extend(["-metadata", f"creation_time={now_utc.strftime('%Y-%m-%dT%H:%M:%S.000000Z')}"])
        if device_preset != "strip" and meta_make.lower() == "apple":
            cmd.extend([
                "-metadata",
                f"com.apple.quicktime.creationdate={now_utc.strftime('%Y-%m-%dT%H:%M:%S+0000')}",
            ])

    cmd.append(outp)

    # Human-readable summary for the UI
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
    summary = {
        "grain": f"{grain}{' (temporal)' if grain > 0 and temporal_grain else ''}",
        "geometry": f"Crop {crop_pct:.1f}% / Rot {rotate_deg:+.1f}° / Drift {drift_px}px",
        "resample": f"{resample_pct}% → {res_desc}",
        "fps_speed": f"{speed:.3f}x / {fps_key if fps_key != 'orig' else 'Orig'} fps",
        "color": f"B {bright:+.3f} / C {contrast:.2f} / S {saturation:.2f}",
        "trim": f"-{applied_trim_start:.2f}s / -{applied_trim_end:.2f}s",
        "audio": audio_desc,
        "container": "Cleaned + BT.709" if clean_container else "Standard",
        "device": (
            "Stripped"
            if device_preset == "strip"
            else f"{meta_make} {meta_model} ({meta_software})".strip()
        ),
        "crf": crf,
    }
    return cmd, summary


@app.route("/", methods=["GET", "POST"])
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
        outp = os.path.join(OUT, uid + "_spoofed.mp4")
        f.save(inp)

        try:
            video_info = probe_video(inp)
            cmd, summary = build_ffmpeg_command(inp, outp, request.form, video_info)

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                app.logger.error("FFmpeg failed: %s", result.stderr)
                return f"Video processing failed: {result.stderr[-350:]}", 500

            out_size = os.path.getsize(outp)
            summary["size_mb"] = round(out_size / (1024 * 1024), 2)
        finally:
            if os.path.exists(inp):
                os.remove(inp)

        def stream_and_cleanup():
            try:
                with open(outp, "rb") as video_file:
                    while chunk := video_file.read(64 * 1024):
                        yield chunk
            finally:
                if os.path.exists(outp):
                    os.remove(outp)

        return Response(
            stream_with_context(stream_and_cleanup()),
            mimetype="video/mp4",
            headers={
                "Content-Disposition": 'attachment; filename="spoofed.mp4"',
                "Content-Length": str(out_size),
                "X-Applied-Settings": json.dumps(summary),
            },
        )

    return render_template("index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
