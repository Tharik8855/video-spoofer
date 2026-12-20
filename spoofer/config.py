"""Settings, folders and limits (read from environment variables)."""

import logging
import os
import re


APP_PIN = os.environ.get("APP_PIN", "").strip()
ENV_TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ENV_TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Where uploads and exports are kept while working (override with SPOOFER_DATA_DIR)
DATA_DIR = os.environ.get("SPOOFER_DATA_DIR", "").strip() or "/tmp"
UPLOAD = os.path.join(DATA_DIR, "uploads")
OUT = os.path.join(DATA_DIR, "outputs")
BATCH_ROOT = os.path.join(DATA_DIR, "batches")
JOB_ROOT = os.path.join(DATA_DIR, "jobs")
SAVED_DONOR_PATH = os.path.join(DATA_DIR, "donor_saved.mov")
REPO_DONOR_PATH = os.environ.get("DONOR_MOV_PATH", "").strip() or os.path.join(BASE_DIR, "donor.mov")

os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(OUT, exist_ok=True)
os.makedirs(BATCH_ROOT, exist_ok=True)
os.makedirs(JOB_ROOT, exist_ok=True)

BATCH_TTL_SECONDS = 35 * 60
MAX_STORED_BATCHES = 5
TELEGRAM_MAX_BYTES = int(49.5 * 1024 * 1024)  # Bot API limit is 50 MB
PIN_MAX_ATTEMPTS = 8
PIN_WINDOW_SECONDS = 300

MAX_UPLOAD_MB = 500  # max size of one uploaded video

BATCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# Background exports (run outside the web request -> no 5-minute timeout)
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
JOB_TTL_SECONDS = 60 * 60  # finished exports are kept for 1 hour

logger = logging.getLogger("video-spoofer")

RENDER_TIMEOUT = max(1, int(os.environ.get("RENDER_TIMEOUT", "1800")))
DONOR_TTL_SECONDS = 60 * 60
CLEANUP_INTERVAL = 60
