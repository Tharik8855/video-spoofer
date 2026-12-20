"""Local storage for the single-worker deployment."""

import json
import os
import shutil
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from . import config

LOCK = threading.RLock()
RENDER = threading.Lock()
_busy = Counter()
_destinations = {}


def write_json(path, data):
    """Readers see either the complete previous version or the complete update."""
    path = Path(path)
    tmp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as file:
            json.dump(data, file)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def using(*paths):
    keys = [Path(p) for p in paths]
    with LOCK:
        _busy.update(keys)
    try:
        yield
    finally:
        with LOCK:
            for path in keys:
                _busy[path] -= 1
                if not _busy[path]:
                    del _busy[path]


def remember_destination(batch_id, credentials):
    with LOCK:
        _destinations[batch_id] = credentials


def destination(batch_id):
    with LOCK:
        return _destinations.get(batch_id, ("", ""))


def cleanup_old_batches(keep_id=None):
    with LOCK:
        now = time.time()
        entries = []
        root = Path(config.BATCH_ROOT)
        for directory in root.glob("*"):
            if not config.BATCH_ID_RE.fullmatch(directory.name) or not directory.is_dir():
                continue
            if directory in _busy or directory.name == keep_id:
                continue
            entries.append((directory.stat().st_mtime, directory))
        limit = config.MAX_STORED_BATCHES - int(bool(keep_id and (root / keep_id).is_dir()))
        for index, (updated, directory) in enumerate(sorted(entries, reverse=True)):
            if now - updated > config.BATCH_TTL_SECONDS or index >= limit:
                shutil.rmtree(directory, ignore_errors=True)
                _destinations.pop(directory.name, None)


def cleanup_files():
    now = time.time()
    with LOCK:
        for folder in (config.UPLOAD, config.OUT):
            for path in Path(folder).glob("*"):
                if path in _busy or not config.JOB_ID_RE.fullmatch(path.stem) or not path.is_file():
                    continue
                if now - path.stat().st_mtime > config.JOB_TTL_SECONDS:
                    path.unlink(missing_ok=True)
        donor = Path(config.SAVED_DONOR_PATH)
        for tmp in donor.parent.glob(donor.name + ".*.tmp"):
            if (
                config.JOB_ID_RE.fullmatch(tmp.name.split(".")[-2])
                and now - tmp.stat().st_mtime > config.DONOR_TTL_SECONDS
            ):
                tmp.unlink(missing_ok=True)
        if (
            donor not in _busy
            and donor.is_file()
            and now - donor.stat().st_mtime > config.DONOR_TTL_SECONDS
        ):
            donor.unlink(missing_ok=True)
