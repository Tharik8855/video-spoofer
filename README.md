# Video Spoofer

A small Flask web app that re-exports videos with your chosen quality, look and file settings. It can make one export or a batch of up to 10 different versions, shows progress while it works, and lets you compare a frame from the upload and the export side by side.

## Run it on your computer

You need **Python 3.10+** and **FFmpeg** (with `ffprobe`) installed and on your PATH.

```bash
pip install -r requirements.txt
python app.py
```

Then open http://localhost:5000 in your browser.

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
templates/index.html   the page you use
spoofer/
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
