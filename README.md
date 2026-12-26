# Spoof Contents

A small Flask web app that re-exports videos with your chosen quality, look and file settings. It can make one export or a batch of up to 10 different versions, shows progress while it works, and lets you compare a frame from the upload and the export side by side.

## Donor tracks and downloads

Donor tracks default to off, even when a donor file is saved. Use Tools → Donor MOV to opt in on this browser. Check the status above Export before starting a queue. Each queue keeps its starting settings. The result card reports how many donor tracks were used. Location metadata is controlled separately.

Choose **Download everything in ZIP** below the results to save finished clips from that run in one download. Local Studio retains completed exports during the session. Save them before restarting. The optional Google Drive panel accepts a synced folder or a Google OAuth web client ID (GOOGLE_DRIVE_CLIENT_ID). Automatic Drive delivery starts disabled.

## Editing and previews

Choose a clip, then use **Editing** to adjust grading, light, grain, repair, motion and audio. **Live preview** renders up to three seconds from the start, middle or end at a reduced resolution. Drag the divider to compare frames. The preview includes Editing effects only. A full export also uses the settings under Tools. Lossless copy bypasses editing.

Saved editing presets stay in the current browser. Single exports start with Balanced, iPhone 12 Pro Max, Miami and automatic codec selection. Choose Off in Location to omit the generated location. The preset coordinates and radius are synthetic. They do not establish where a clip was recorded.

## Run it on your computer

You need **Python 3.10+** and **FFmpeg** (with `ffprobe`) installed and on your PATH.

```bash
pip install -r requirements.txt
python start.py
```

Then open http://127.0.0.1:5187 in your browser.

The local launcher stores working files under the system temporary directory in `VideoStudioLocal`. For a hosted instance, use `app:app` and configure `APP_PIN` and `SECRET_KEY` before exposing uploads to others. Preview and export processing run on the server.

To run it the same way as on Render:

```bash
gunicorn app:app --workers 1 --threads 2 --timeout 300 --bind 0.0.0.0:5000
```

## Settings (environment variables, all optional)

| Variable | What it does |
| --- | --- |
| `APP_PIN` | Locks the app behind a PIN |
| `SECRET_KEY` | Keeps you logged in across restarts |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Default Telegram destination |
| `DONOR_MOV_PATH` | Path to a donor .MOV (default: `donor.mov` in this folder) |
| `SPOOFER_DATA_DIR` | Where uploads and exports are kept while working (default: `/tmp`) |
| `PORT` | Port for `python app.py` (default: 5000) |

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The tests make short test clips with FFmpeg, run single, HDR and batch exports through the app, and check the results. Run them after every change.

## Where things are

```
app.py                 web pages and routes (Render runs this)
start.py               local launcher
templates/index.html   main interface
templates/editing.html editing panel
static/editing.js      live comparison and browser presets
static/editing.css     editing styles
spoofer/
  editing.py           shared editing filters
  studio_preview.py    sample rendering and export metrics
  audit.py             metadata report
  config.py            settings, folders and limits
  presets.py           device, frame-rate, bitrate and city presets
  media.py             probing videos, HDR detection, before/after frames
  encoder.py           builds and runs the FFmpeg export command
  container.py         .MOV/.MP4 file patching and donor .MOV
  jobs.py              background exports, progress and batches
  telegram.py          sending exports to Telegram
  auth.py              PIN lock and login page
tests/                 automatic tests
```
