"""Video Spoofer web app: Flask routes. The export engine lives in the spoofer/ package."""

import hashlib
import hmac
import json
import os
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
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
from spoofer.auth import (
    LOGIN_HTML,
    _PIN_FAILS,
    _client_ip,
    _is_pin_rate_limited,
    _record_pin_fail,
    require_pin,
)
from spoofer.config import (
    MAX_UPLOAD_MB,
    APP_PIN,
    BATCH_ID_RE,
    BATCH_ROOT,
    ENV_TG_CHAT_ID,
    ENV_TG_TOKEN,
    JOB_ID_RE,
    JOB_ROOT,
    OUT,
    SAVED_DONOR_PATH,
    UPLOAD,
)
from spoofer.container import get_active_donor, probe_donor_mov
from spoofer.encoder import generate_batch_configs, parse_int, run_ffmpeg_with_fallback
from spoofer.jobs import (
    _batch_job_worker,
    _job_get,
    _zip_job_worker,
    _single_job_worker,
    cleanup_old_batches,
    render_batch_variant,
    start_job,
)
from spoofer.media import has_hevc_encoder, probe_video
from spoofer.telegram import (
    format_tg_caption,
    resolve_telegram_creds,
    telegram_send_document,
    telegram_send_message,
)

from spoofer.studio_preview import install
from spoofer.archive import install as install_archive

app = Flask(__name__)
install(app)
install_archive(app)
app.config["DRIVE_CLIENT_ID"] = os.environ.get("GOOGLE_DRIVE_CLIENT_ID", "")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024  # max per single upload request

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


class UploadStorageError(Exception):
    """Local storage could not accept an upload."""


@app.errorhandler(UploadStorageError)
def upload_storage_error(error):
    message = "Could not save the upload. Check free disk space and folder permissions, then retry."
    return jsonify(ok=False, error=message, message=message), 507


def save_upload(upload, path, *, output_dir=None):
    # Temporary directories can disappear between requests in a long-lived app.
    try:
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        upload.save(path)
    except OSError as exc:
        app.logger.exception("Failed to store upload")
        raise UploadStorageError from exc


@app.route("/donor/upload", methods=["POST"])
@require_pin
def donor_upload():
    f = request.files.get("donor")
    if not f or not f.filename:
        return jsonify({"ok": False, "message": "No donor .MOV file selected."}), 400

    tmp_path = SAVED_DONOR_PATH + ".tmp"
    save_upload(f, tmp_path)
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
        save_upload(f, inp, output_dir=OUT)

        outp = ""
        tg_status = ""
        try:
            video_info = probe_video(inp)
            donor_info = get_active_donor() if request.form.get("graft_donor") == "on" else None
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
        max_upload_mb=MAX_UPLOAD_MB,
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
    if request.form.get("hflip") == "on":
        mirrored_count = count
    intensity = request.form.get("batch_intensity", "crisp")
    if intensity not in {"crisp", "stealth", "balanced", "max"}:
        intensity = "crisp"

    batch_id = uuid.uuid4().hex
    cleanup_old_batches(keep_id=batch_id)

    batch_dir = os.path.join(BATCH_ROOT, batch_id)
    out_dir = os.path.join(batch_dir, "out")

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}:
        ext = ".mp4"
    inp = os.path.join(batch_dir, f"source{ext}")
    save_upload(f, inp, output_dir=out_dir)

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
    save_upload(f, inp)

    job_id = start_job("single", _single_job_worker, inp, request.form.to_dict())
    return jsonify({"job_id": job_id})


@app.route("/zip/start", methods=["POST"])
@require_pin
def zip_start():
    """Pack the listed finished exports into one ZIP in the background; poll /job/<job_id>."""
    body = request.get_json(silent=True)
    files = body.get("files") if isinstance(body, dict) else None
    if not isinstance(files, list) or not files or len(files) > 1000:
        return jsonify({"error": "No finished videos to zip."}), 400
    urls = list(dict.fromkeys(u for u in files if isinstance(u, str)))
    if not urls:
        return jsonify({"error": "No finished videos to zip."}), 400
    return jsonify({"job_id": start_job("zip", _zip_job_worker, urls)})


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

