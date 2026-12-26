"""Assemble finished exports only. Never accept a client filesystem path."""
import json
import re
import zipfile
from pathlib import Path

from flask import jsonify, request, Response
from .auth import require_pin
from .config import JOB_ROOT, BATCH_ROOT, JOB_ID_RE
from .jobs import _JOBS, _JOBS_LOCK


def available():
    files = {}
    with _JOBS_LOCK:
        jobs = list(_JOBS.items())
    for key, job in jobs:
        if job.get("kind") == "zip" or job.get("state") != "done" or not job.get("file_path"):
            continue
        path = Path(job["file_path"])
        if path.is_file() and path.resolve().parent == (Path(JOB_ROOT) / key).resolve():
            files[f"/job/{key}/file"] = (path, job["file_name"])
    for manifest in Path(BATCH_ROOT).glob("*/manifest.json"):
        key = manifest.parent.name
        if not JOB_ID_RE.fullmatch(key):
            continue
        try:
            items = json.loads(manifest.read_text(encoding="utf-8"))["rendered"]
            for index, item in items.items():
                path = Path(item["disk_path"])
                if (index.isdigit() and path.is_file()
                        and path.resolve().parent == (manifest.parent / "out").resolve()):
                    files[f"/batch/{key}/file/{index}"] = (path, item["filename"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return files


def install(app):
    @app.get("/exports/available")
    @require_pin
    def list_local_exports():
        if not app.config.get("LOCAL_STUDIO") or request.remote_addr not in ("127.0.0.1", "::1"):
            return jsonify([])
        response = jsonify([dict(url=url, name=name) for url, (_, name) in available().items()])
        response.headers["X-Local-Studio"] = "1"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/exports/zip")
    @require_pin
    def export_zip():
        data = request.get_json(silent=True)
        urls = data.get("urls") if isinstance(data, dict) else request.form.getlist("urls")
        if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
            return jsonify(error="Select at least one completed export."), 400
        files = available()
        if any(u not in files for u in urls):
            return jsonify(error="One or more exports expired. Refresh the list and retry."), 410
        entries = [files[u] for u in dict.fromkeys(urls)]
        response = Response(stream_zip(entries), mimetype="application/zip")
        response.headers["Content-Disposition"] = (
            f'attachment; filename="Video-Studio-{len(entries)}-exports.zip"'
        )
        response.headers["Cache-Control"] = "no-store"
        return response


class _ZipBuffer:
    """Forward ZIP records without seeking or buffering a second copy of the videos."""
    def __init__(self):
        self.parts = []

    def write(self, data):
        self.parts.append(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        parts, self.parts = self.parts, []
        return b"".join(parts)


def stream_zip(entries):
    output = _ZipBuffer()
    names = set()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as bundle:
        for path, filename in entries:
            base = re.sub(r'[^\w. -]', '_', Path(filename).stem).strip('. ') or 'video'
            name = base + path.suffix.upper()
            n = 1
            while name.casefold() in names:
                n += 1
                name = f"{base}_{n}{path.suffix.upper()}"
            names.add(name.casefold())
            info = zipfile.ZipInfo.from_file(path, name)
            with path.open("rb") as source, bundle.open(info, "w") as member:
                while chunk := source.read(1024 * 1024):
                    member.write(chunk)
                    yield output.drain()
            yield output.drain()
    yield output.drain()
