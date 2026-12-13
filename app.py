import os
import random
import subprocess
import uuid
from flask import Flask, request, render_template, Response, stream_with_context

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB max upload

UPLOAD = "/tmp/uploads"
OUT = "/tmp/outputs"
os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(OUT, exist_ok=True)


def has_audio(path: str) -> bool:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            path,
        ],
        capture_output=True,
        text=True,
    )
    return bool(result.stdout.strip())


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
            crop = random.choice([2, 4, 6])
            speed = round(random.uniform(1.01, 1.03), 3)
            bright = round(random.uniform(0.005, 0.02), 3)
            noise = random.randint(1, 4)
            crf = random.randint(20, 26)

            # Force even width/height (centered crop) so libx264 never fails
            vf = (
                f"crop=trunc((iw-{crop})/2)*2:trunc((ih-{crop})/2)*2,"
                f"eq=brightness={bright}:saturation=1.01,"
                f"noise=alls={noise}:allf=t,"
                f"setpts={speed}*PTS"
            )

            cmd = [
                "ffmpeg", "-y", "-i", inp,
                "-vf", vf,
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-crf", str(crf),
                "-preset", "veryfast",
                "-map_metadata", "-1",
                "-movflags", "+faststart+use_metadata_tags",
                "-metadata", "com.apple.quicktime.make=Apple",
                "-metadata", "com.apple.quicktime.model=iPhone 14",
                "-metadata", "com.apple.quicktime.software=17.4.1",
            ]

            if has_audio(inp):
                af = f"atempo={round(1 / speed, 6)}"
                cmd.extend(["-filter:a", af, "-c:a", "aac"])
            else:
                cmd.append("-an")

            cmd.append(outp)

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                app.logger.error("FFmpeg failed: %s", result.stderr)
                return f"Video processing failed: {result.stderr[-300:]}", 500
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
            headers={"Content-Disposition": 'attachment; filename="spoofed.mp4"'},
        )

    return render_template("index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
