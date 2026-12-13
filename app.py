import json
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


def probe_video(path: str) -> tuple[bool, float]:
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
        return False, 0.0
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False, 0.0

    streams = info.get("streams", [])
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    duration = 0.0
    fmt_dur = info.get("format", {}).get("duration")
    if fmt_dur:
        try:
            duration = float(fmt_dur)
        except ValueError:
            duration = 0.0
    return has_audio, duration


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        f = request.files.get("video")
        if not f or not f.filename:
            return "No video file uploaded.", 400

        # Parse & clamp user controls
        form = request.form
        grain = parse_int(form.get("grain"), 3, 0, 10)
        temporal_grain = form.get("temporal_grain") == "on"
        crop_pct = parse_float(form.get("crop_pct"), 1.5, 0.0, 5.0)
        bright = parse_float(form.get("brightness"), 0.015, -0.10, 0.10)
        contrast = parse_float(form.get("contrast"), 1.02, 0.90, 1.15)
        saturation = parse_float(form.get("saturation"), 1.02, 0.90, 1.20)
        sharpen = parse_float(form.get("sharpen"), 0.0, -1.0, 1.5)
        hflip = form.get("hflip") == "on"

        speed = parse_float(form.get("speed"), 1.02, 0.95, 1.05)
        trim_start = parse_float(form.get("trim_start"), 0.0, 0.0, 1.0)
        trim_end = parse_float(form.get("trim_end"), 0.0, 0.0, 1.0)
        audio_tweak = form.get("audio_tweak") == "on"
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

        set_creation_time = form.get("set_creation_time") == "on"
        crf = parse_int(form.get("crf"), 23, 18, 28)

        uid = uuid.uuid4().hex
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
            ext = ".mp4"

        inp = os.path.join(UPLOAD, uid + ext)
        outp = os.path.join(OUT, uid + "_spoofed.mp4")
        f.save(inp)

        try:
            video_has_audio, duration = probe_video(inp)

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

            # Build video filter chain (always enforce even dimensions for libx264)
            vf_parts = []
            if crop_pct > 0:
                factor = 1.0 - (crop_pct / 100.0)
                vf_parts.append(
                    f"crop=trunc(iw*{factor:.4f}/2)*2:trunc(ih*{factor:.4f}/2)*2"
                )
            else:
                vf_parts.append("crop=trunc(iw/2)*2:trunc(ih/2)*2")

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

            if speed != 1.0:
                vf_parts.append(f"setpts={round(1.0 / speed, 6)}*PTS")

            cmd = ["ffmpeg", "-y"]
            if applied_trim_start > 0:
                cmd.extend(["-ss", f"{applied_trim_start:.2f}"])
            if applied_trim_end > 0 and duration > 0:
                keep_dur = max(0.5, duration - applied_trim_start - applied_trim_end)
                cmd.extend(["-t", f"{keep_dur:.2f}"])

            cmd.extend([
                "-i", inp,
                "-vf", ",".join(vf_parts),
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-crf", str(crf),
                "-preset", "veryfast",
                "-map_metadata", "-1",
                "-movflags", "+faststart+use_metadata_tags",
            ])

            # Audio processing
            vol_db = 0.0
            if not remove_audio and video_has_audio:
                af_parts = []
                if speed != 1.0:
                    af_parts.append(f"atempo={speed:.4f}")
                if audio_tweak:
                    vol_db = round(random.choice([-1, 1]) * random.uniform(0.4, 1.2), 2)
                    af_parts.append(f"volume={vol_db}dB")
                    af_parts.append("highpass=f=25")
                if af_parts:
                    cmd.extend(["-filter:a", ",".join(af_parts)])
                cmd.extend(["-c:a", "aac", "-b:a", "128k"])
            else:
                cmd.append("-an")

            # Metadata tags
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

            if set_creation_time:
                now_utc = datetime.now(timezone.utc)
                cmd.extend(["-metadata", f"creation_time={now_utc.strftime('%Y-%m-%dT%H:%M:%S.000000Z')}"])
                if device_preset != "strip" and meta_make.lower() == "apple":
                    cmd.extend([
                        "-metadata",
                        f"com.apple.quicktime.creationdate={now_utc.strftime('%Y-%m-%dT%H:%M:%S+0000')}",
                    ])

            cmd.append(outp)

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                app.logger.error("FFmpeg failed: %s", result.stderr)
                return f"Video processing failed: {result.stderr[-300:]}", 500

            out_size = os.path.getsize(outp)
            summary = {
                "grain": f"{grain}{' (temporal)' if grain > 0 and temporal_grain else ''}",
                "crop": f"{crop_pct:.1f}%",
                "flip": "Yes" if hflip else "No",
                "color": f"B {bright:+.3f} / C {contrast:.2f} / S {saturation:.2f}",
                "sharpen": f"{sharpen:+.1f}",
                "speed": f"{speed:.3f}x",
                "trim": f"-{applied_trim_start:.2f}s / -{applied_trim_end:.2f}s",
                "audio": (
                    "Removed"
                    if (remove_audio or not video_has_audio)
                    else (f"Tweaked ({vol_db:+.2f} dB)" if audio_tweak else "Original")
                ),
                "device": (
                    "Stripped"
                    if device_preset == "strip"
                    else f"{meta_make} {meta_model} ({meta_software})".strip()
                ),
                "crf": crf,
                "size_mb": round(out_size / (1024 * 1024), 2),
            }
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
