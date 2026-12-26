"""Background exports with progress, batch rendering and cleanup of old files."""

import json
import os
import re
import zipfile
import shutil
import threading
import time
import uuid
from .config import (
    BATCH_ID_RE,
    BATCH_ROOT,
    BATCH_TTL_SECONDS,
    ENV_TG_CHAT_ID,
    ENV_TG_TOKEN,
    JOB_ID_RE,
    JOB_ROOT,
    JOB_TTL_SECONDS,
    MAX_STORED_BATCHES,
    logger,
)
from .container import get_active_donor
from .encoder import run_ffmpeg_with_fallback
from .media import make_before_after, probe_video
from .studio_preview import quality_summary
from .telegram import format_tg_caption, resolve_telegram_creds, telegram_send_document

LOCAL_SESSION = False
SESSION_START = time.time()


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
        if LOCAL_SESSION and mtime >= SESSION_START:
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
            if j.get("state") in {"done", "error"}
            and not (LOCAL_SESSION and j.get("state") == "done")
            and now - j.get("created", now) > JOB_TTL_SECONDS
        ]
        for jid in expired:
            _JOBS.pop(jid, None)
        active = set(_JOBS.keys())
    try:
        for name in os.listdir(JOB_ROOT):
            path = os.path.join(JOB_ROOT, name)
            if os.path.isdir(path) and name not in active:
                if LOCAL_SESSION and os.path.getmtime(path) >= SESSION_START:
                    continue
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
            logger.exception("Job %s crashed", job_id)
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
        donor_info = get_active_donor() if form.get("graft_donor") == "on" else None
        ok, err_tail, ctx = run_ffmpeg_with_fallback(
            inp, job_dir, "export", form, video_info, donor_info, on_progress=_progress_cb(job_id)
        )
        if not ok:
            _job_set(job_id, state="error", error=f"Video processing failed: {err_tail}")
            return

        _job_set(job_id, progress=99, stage="Making preview")
        has_preview = make_before_after(inp, ctx["outp"], ctx, video_info, job_dir)

        summary = ctx["summary"]
        summary["quality"] = quality_summary(inp, ctx["outp"], video_info)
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
    donor_info = get_active_donor() if variant_form.get("graft_donor") == "on" else None

    ok, err_tail, ctx = run_ffmpeg_with_fallback(
        inp, out_dir, uid, variant_form, manifest["video_info"], donor_info, on_progress=on_progress
    )
    if not ok:
        return {"error": f"FFmpeg failed on video #{idx + 1}: {err_tail}"}, 500

    download_name = ctx["download_name"]
    summary = ctx["summary"]
    summary["quality"] = quality_summary(inp, ctx["outp"], manifest["video_info"])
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


_EXPORT_URL_RE = re.compile(r"^/(?:job/([0-9a-f]{32})/file|batch/([0-9a-f]{32})/file/(\d{1,3}))$")


def find_export(url: str) -> tuple[str, str] | None:
    """Turn a finished export's download URL into (path on disk, filename), or None if it is gone."""
    match = _EXPORT_URL_RE.match(url) if isinstance(url, str) else None
    if not match:
        return None
    job_id, batch_id, idx = match.groups()
    if job_id:
        job = _job_get(job_id) or {}
        path, name = job.get("file_path", ""), job.get("file_name", "")
    else:
        try:
            with open(os.path.join(BATCH_ROOT, batch_id, "manifest.json"), encoding="utf-8") as mf:
                item = json.load(mf).get("rendered", {}).get(str(int(idx))) or {}
        except (OSError, ValueError):
            return None
        path, name = item.get("disk_path", ""), item.get("filename", "")
    return (path, name or os.path.basename(path)) if os.path.isfile(path) else None


def _zip_job_worker(job_id: str, urls: list[str]) -> None:
    """Pack finished exports into one ZIP, unchanged (stored, not re-compressed)."""
    zip_path = os.path.join(JOB_ROOT, job_id, "all_exports.zip")
    used: set[str] = set()
    _job_set(job_id, stage="Zipping")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for pos, url in enumerate(urls, 1):
            found = find_export(url)
            if found:
                path, name = found
                root, ext = os.path.splitext(name)
                n = 2
                while name.lower() in used:
                    name = f"{root}_{n}{ext}"
                    n += 1
                used.add(name.lower())
                zf.write(path, arcname=name)
            _job_set(job_id, progress=int(pos * 99 / len(urls)))

    if not used:
        os.remove(zip_path)
        _job_set(job_id, state="error", error="These videos have expired on the server. Please export them again.")
        return
    zip_name = f"CameraRoll_{len(used)}clips_{time.strftime('%H%M', time.gmtime())}.zip"
    _job_set(
        job_id, state="done", progress=100, stage="Done",
        result={
            "filename": zip_name,
            "download_url": f"/job/{job_id}/file",
            "count": len(used),
            "missing": len(urls) - len(used),
        },
        file_path=zip_path, file_name=zip_name, file_mime="application/zip",
    )
