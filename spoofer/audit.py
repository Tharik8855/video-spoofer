"""Read-only checks on finished MOV and MP4 exports."""

import json
import mmap
import subprocess

from .container import _iter_boxes


# Keep the existing packet checks, counting each signature once per file.
_MARKERS = {
    b"Lavf": "Lavf", b"Lavc": "Lavc", b"FFMP": "FFMP",
    b"x264 - core": "x264", b"x265": "x265", b"DataHandler": "DataHandler",
    b"libx264": "x264", b"FFmpeg": "FFmpeg", b"libavcodec": "libavcodec",
    b"libavformat": "libavformat",
}
_FIELDS = {
    "title", "author", "artist", "album", "album_artist", "comment", "description",
    "copyright", "composer", "synopsis", "keywords", "original_filename", "filename",
    "serial_number", "serialnumber", "owner", "email", "encoded_by", "encoding_tool",
    "publisher", "creator", "producer", "director", "timecode",
}


def _movie_details(data):
    details = []
    for kind, pos, header, size in _iter_boxes(data):
        start, end = pos + header, pos + size
        if kind == b"ftyp" and start + 8 <= end:
            brand = data[start:start + 4].decode("ascii", "replace").strip()
            minor = int.from_bytes(data[start + 4:start + 8], "big")
            details.append(f"{brand} (minor version {minor})")
        elif kind == b"moov":
            for box, offset, head, length in _iter_boxes(data, start, end):
                if box != b"mvhd" or length <= head:
                    continue
                payload = offset + head
                version = data[payload]
                scale = payload + (20 if version == 1 else 12)
                if version in (0, 1) and scale + 4 <= offset + length:
                    ticks = int.from_bytes(data[scale:scale + 4], "big")
                    details.append(f"movie timescale {ticks}")
                break
    return " • ".join(details)


def _tag_findings(probe, allow_location):
    # Return field names only. Never copy private tag values into the report.
    findings = set()
    for item in [probe["format"], *probe["streams"], *probe.get("chapters", [])]:
        for key, value in item.get("tags", {}).items():
            if not str(value).strip():
                continue
            name = key.lower().replace("com.apple.quicktime.", "").replace("-", "_")
            if name.startswith(("location", "gps")):
                if not allow_location:
                    findings.add("GPS/location")
            elif name in _FIELDS:
                findings.add(name)
            elif name == "software" and not str(value).replace(".", "").isdigit():
                findings.add("software tag")
            elif name == "encoder" and value.lower() not in ("h.264", "hevc", "h.265", "aac"):
                findings.add("encoder tag")
            elif name == "handler_name" and value not in (
                "Core Media Video", "Core Media Audio", "Core Media Metadata",
                "VideoHandler", "SoundHandler", "Preset Location",
            ):
                findings.add("custom track handler")
    return findings


def audit_export(path, *, allow_location=False):
    findings = set()
    details = ""
    complete = False
    location_track = False
    try:
        with open(path, "rb") as src, mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as data:
            details = _movie_details(data)
            findings.update(label for marker, label in _MARKERS.items() if data.find(marker) >= 0)
        raw = subprocess.check_output([
            "ffprobe", "-v", "error", "-of", "json", "-show_entries",
            "format_tags:stream=codec_tag_string:stream_tags:chapter_tags", str(path),
        ], timeout=30, stderr=subprocess.DEVNULL)
        probe = json.loads(raw)
        findings.update(_tag_findings(probe, allow_location))
        location_track = any(
            stream.get("codec_tag_string") == "mebx"
            and stream.get("tags", {}).get("handler_name") == "Preset Location"
            for stream in probe["streams"]
        )
        if location_track and not allow_location:
            findings.add("GPS/location")
        complete = bool(probe["streams"])
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, AttributeError):
        # Keep the download and any positive findings if inspection fails.
        pass
    return {
        "container_details": details,
        "audit_complete": complete,
        "location_track": location_track,
        "leaks": len(findings) if complete or findings else None,
        "leak_details": sorted(findings),
    }
