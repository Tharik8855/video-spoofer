"""Background exports with progress, batch rendering and cleanup of old files."""

import json
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from .config import (
    BATCH_ID_RE,
    BATCH_ROOT,
    CLEANUP_INTERVAL,
    JOB_ID_RE,
    JOB_ROOT,
    JOB_TTL_SECONDS,
    SAVED_DONOR_PATH,
    logger,
)
from .container import get_active_donor
from .encoder import run_ffmpeg_with_fallback
from .media import make_before_after, probe_video
from .storage import (
    LOCK,
    RENDER,
    cleanup_files,
    cleanup_old_batches,
    destination,
    using,
    write_json,
)
from .telegram import format_tg_caption, resolve_telegram_creds, telegram_send_document

# Render runs one web worker. Keep one encoder active, including the legacy routes.
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="export")
_JOBS: dict[str, dict] = {}
_cleaner = None


def _record(job_id):
    return Path(JOB_ROOT) / job_id / "status.json"


def _job_set(job_id: str, **fields) -> None:
    with LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        job.update(fields)
        if job["state"] in {"done", "error"}:
            job["finished"] = time.time()
            write_json(_record(job_id), job)


def _job_get(job_id: str) -> dict | None:
    with LOCK:
        if job_id not in _JOBS:
            try:
                saved = json.loads(_record(job_id).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            _JOBS[job_id] = saved
            if saved["state"] == "running":
                _job_set(
                    job_id,
                    state="error",
                    stage="Interrupted",
                    error="Server restarted during export. Please submit the clip again.",
                )
        return dict(_JOBS[job_id])


def cleanup_old_jobs():
    now = time.time()
    with LOCK:
        for directory in Path(JOB_ROOT).glob("*"):
            if not JOB_ID_RE.fullmatch(directory.name) or not directory.is_dir():
                continue
            job = _job_get(directory.name)
            if job and job["state"] == "running":
                continue
            updated = job["finished"] if job and "finished" in job else directory.stat().st_mtime
            if now - updated > JOB_TTL_SECONDS:
                _JOBS.pop(directory.name, None)
                shutil.rmtree(directory, ignore_errors=True)


def cleanup():
    for task in (cleanup_old_jobs, cleanup_old_batches, cleanup_files):
        try:
            task()
        except (OSError, ValueError):
            logger.exception("Could not remove expired exports")


def start_cleanup():
    global _cleaner

    def sweep():
        while True:
            time.sleep(CLEANUP_INTERVAL)
            cleanup()

    with LOCK:
        if _cleaner is None or not _cleaner.is_alive():
            cleanup()
            _cleaner = threading.Thread(target=sweep, name="export-cleanup", daemon=True)
            _cleaner.start()


def start_job(kind: str, target, *args) -> str:
    job_id = uuid.uuid4().hex
    source = Path(BATCH_ROOT) / args[0] if kind == "batch" else Path(args[0])
    with LOCK:
        _record(job_id).parent.mkdir()
        job = dict(
            kind=kind,
            state="running",
            progress=0,
            stage="Queued",
            error="",
            result=None,
            created=time.time(),
        )
        write_json(_record(job_id), job)
        _JOBS[job_id] = job
        # Reserve inputs before enqueuing, even if a long export is ahead.
        reservation = ExitStack()
        reservation.enter_context(using(source))

    def runner():
        try:
            target(job_id, *args)
        except Exception:
            logger.exception("Job %s crashed", job_id)
            _job_set(job_id, state="error", error="Export failed. Check the input and server log.")
        finally:
            reservation.close()

    try:
        _POOL.submit(runner)
    except RuntimeError:
        reservation.close()
        _job_set(job_id, state="error", error="Worker stopped. Please retry.")
    return job_id


def _progress_cb(job_id: str):
    def cb(frac: float) -> None:
        _job_set(job_id, progress=int(round(frac * 100)), stage="Rendering")

    return cb


def _single_job_worker(job_id: str, inp: str, form: dict) -> None:
    with RENDER, using(SAVED_DONOR_PATH):
        _single_export(job_id, inp, form)


def _single_export(job_id, inp, form):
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
        tg_ok = None
        tg_msg = ""
        if form.get("tg_send") == "on":
            _job_set(job_id, stage="Sending to Telegram")
            tg_token, tg_chat_id = resolve_telegram_creds(form)
            tg_ok, tg_msg = telegram_send_document(
                tg_token,
                tg_chat_id,
                ctx["outp"],
                ctx["download_name"],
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
            job_id,
            state="done",
            progress=100,
            stage="Done",
            result=result,
            file_path=ctx["outp"],
            file_name=ctx["download_name"],
            file_mime=ctx["out_mime"],
        )
    finally:
        if os.path.exists(inp):
            os.remove(inp)


def render_batch_variant(batch_id: str, idx: int, on_progress=None, preview_dir: str | None = None):
    """Render one batch variant. Returns (json_payload, http_status)."""
    if not BATCH_ID_RE.match(batch_id):
        return {"error": "Invalid batch ID."}, 400

    batch_dir = os.path.join(BATCH_ROOT, batch_id)
    with using(batch_dir, SAVED_DONOR_PATH), RENDER:
        return _render_variant(batch_id, batch_dir, idx, on_progress, preview_dir)


def _render_variant(batch_id, batch_dir, idx, on_progress, preview_dir):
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

    existing_names = {info.get("filename", "") for info in manifest.get("rendered", {}).values()}
    previous = manifest.get("rendered", {}).get(str(idx), {})
    existing_names.discard(previous.get("filename"))
    variant_form = dict(variants[idx])
    uid = f"v{idx}_{uuid.uuid4().hex[:8]}"
    donor_info = get_active_donor() if variant_form.get("graft_donor") == "on" else None

    ok, err_tail, ctx = run_ffmpeg_with_fallback(
        inp, out_dir, uid, variant_form, manifest["video_info"], donor_info, on_progress=on_progress
    )
    if not ok:
        return {"error": f"Video #{idx + 1}: {err_tail}"}, 500 if ctx else 422

    download_name = ctx["download_name"]
    summary = ctx["summary"]
    outp = ctx["outp"]
    out_mime = ctx["out_mime"]

    root, ext = os.path.splitext(download_name)
    suffix = idx + 1
    while download_name in existing_names:
        download_name = f"{root}_{suffix}{ext}"
        suffix += 1
        summary["filename"] = download_name

    has_preview = False
    if preview_dir:
        has_preview = make_before_after(inp, outp, ctx, manifest["video_info"], preview_dir)

    tg_ok = None
    tg_msg = ""
    if manifest.get("tg_send"):
        token, chat_id = destination(batch_id)
        if token and chat_id:
            tg_ok, tg_msg = telegram_send_document(
                token,
                chat_id,
                outp,
                download_name,
                caption=format_tg_caption(summary, prefix=f"[{idx + 1}/{len(variants)}] "),
            )
        else:
            tg_ok, tg_msg = False, "Re-enter the Telegram destination to send this export."

    manifest.setdefault("rendered", {})[str(idx)] = {
        "disk_path": outp,
        "filename": download_name,
        "mime": out_mime,
        "size_mb": summary["size_mb"],
        "summary": summary,
        "tg_ok": tg_ok,
        "tg_msg": tg_msg,
    }
    write_json(manifest_path, manifest)
    if previous.get("disk_path"):
        Path(previous["disk_path"]).unlink(missing_ok=True)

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
    _job_set(job_id, stage="Analyzing")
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
