# Video Spoofer

A small Flask web app that re-exports videos with your chosen quality, look and file settings. It can make one export or a batch of up to 10 different versions, shows progress while it works, and lets you compare a frame from the upload and the export side by side.

## Export choices

- **Single → MP4 stream copy** copies the first H.264 or HEVC video track and optionally its AAC, MP3 or ALAC audio. It skips edits and stops if a selected codec is unsupported. Other tracks and chapters are omitted. The resulting container differs from the original.
- **Normal export** re-encodes the video. By default it keeps playback speed, frame rate and duration. A shorter soundtrack is padded with silence. Enable low-bitrate downscaling explicitly to allow a reduction to 1080p.
- **Batch** varies the picture. Timing edits and sound effects each have their own opt-in checkbox. A rerender replaces that variant. Save the ZIP before starting lots of new batches.
- **HDR** conversion to SDR needs FFmpeg with zscale and tonemap. Stream copy preserves supported HDR streams. If tone mapping is unavailable, the app skips HDR previews.
- **Media checked** reports properties read from the finished export by ffprobe. It checks codecs, display dimensions and timing. It does not certify authenticity, prove that all private metadata was removed or predict platform decisions.

## Storage and delivery

Use one Gunicorn worker per data directory. One encoder runs at a time to keep memory use predictable. More jobs wait in the queue. Job status and batch manifests use atomic file replacement. Finished jobs remain downloadable after a process restart if the data directory survives. Interrupted renders need to be submitted again.

Cleanup runs at startup and once a minute while the worker is running. Completed job records, previews, single exports and uploaded donor files expire after one hour. Batches expire 35 minutes after creation or the last completed render. Up to five idle batches are kept. Active work is protected from cleanup. Files supplied through DONOR_MOV_PATH are managed by the operator.

Telegram delivery is off by default. The captions omit source filenames, device, recording time and GPS. The document still includes its export name and any embedded metadata. Batch destinations stay in memory and must be provided again after a restart. Uploaded donor files are shared within the app.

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
| `RENDER_TIMEOUT` | Maximum seconds for each FFmpeg render attempt (default 1800) |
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
  jobs.py              export queue, progress, restart handling and scheduled cleanup
  storage.py           atomic file writes, active files and retention
  telegram.py          sending exports to Telegram
  auth.py              PIN lock and login page
tests/                 automatic tests
```
