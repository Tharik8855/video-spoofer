import os
import tempfile
from pathlib import Path

os.environ["SPOOFER_DATA_DIR"] = str(Path(tempfile.gettempdir()) / "VideoStudioLocal")
from app import app
from spoofer import jobs
jobs.LOCAL_SESSION = True
app.config["LOCAL_STUDIO"] = True

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5187, debug=False)
