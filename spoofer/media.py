"""FFprobe/FFmpeg helpers: video probing, HDR detection and before/after preview frames."""

import json
import os
import re
import subprocess


_HEVC_CACHE: bool | None = None


def has_hevc_encoder() -> bool:
    global _HEVC_CACHE
    if _HEVC_CACHE is not None:
        return _HEVC_CACHE
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        _HEVC_CACHE = "libx265" in (res.stdout or "")
    except Exception:
        _HEVC_CACHE = False
    return _HEVC_CACHE


_ZSCALE_CACHE: bool | None = None


def has_zscale_tonemap() -> bool:
    """True when this FFmpeg build has zscale + tonemap (needed for proper HDR -> SDR)."""
    global _ZSCALE_CACHE
    if _ZSCALE_CACHE is not None:
        return _ZSCALE_CACHE
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = res.stdout or ""
        _ZSCALE_CACHE = bool(re.search(r"\szscale\s", out) and re.search(r"\stonemap\s", out))
    except Exception:
        _ZSCALE_CACHE = False
    return _ZSCALE_CACHE


HDR_TRANSFERS = {"arib-std-b67": "HLG", "smpte2084": "PQ"}


def hdr_kind(video_info: dict) -> str:
    """Return 'HLG' / 'PQ' for HDR sources (e.g. iPhone HDR / Dolby Vision clips), else ''."""
    return HDR_TRANSFERS.get((video_info.get("color_transfer") or "").lower(), "")


def hdr_to_sdr_filter(video_info: dict) -> str:
    """Filter chain that converts an HDR source to normal BT.709 colours (no washed-out grey look)."""
    kind = hdr_kind(video_info)
    if not kind:
        return ""
    tin = "arib-std-b67" if kind == "HLG" else "smpte2084"
    if has_zscale_tonemap():
        return (
            f"zscale=tin={tin}:pin=bt2020:min=bt2020nc:t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=mobius:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )
    # Fallback when zscale is missing: fix the BT.2020 colours (no highlight tone-mapping)
    return "colorspace=all=bt709:iall=bt2020:itrc=bt2020-10:fast=1:format=yuv420p"


def probe_video(path: str) -> dict:
    meta = {
        "has_audio": False,
        "duration": 0.0,
        "video_duration": 0.0,
        "audio_duration": 0.0,
        "width": 0,
        "height": 0,
        "sample_rate": 44100,
        "video_codec": "",
        "audio_codec": "",
        "pix_fmt": "yuv420p",
        "bit_rate": 0,
        "color_transfer": "",
        "color_primaries": "",
        "audio_channels": 0,
        "frame_rate": "0/1",
    }
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-print_format", "json",
            "-show_format", "-show_streams",
            path,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return meta
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        return meta

    streams = info.get("streams", [])
    for s in streams:
        ctype = s.get("codec_type")
        if ctype == "video" and meta["width"] == 0:
            w = int(s.get("width") or 0)
            h = int(s.get("height") or 0)
            rotation = 0
            tag_rot = s.get("tags", {}).get("rotate")
            if tag_rot is not None:
                try:
                    rotation = int(float(tag_rot))
                except ValueError:
                    rotation = 0
            for sd in s.get("side_data_list", []):
                if "rotation" in sd:
                    try:
                        rotation = int(float(sd["rotation"]))
                    except ValueError:
                        pass
            if abs(rotation) % 180 == 90:
                w, h = h, w
            meta["frame_rate"] = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1"
            meta["width"] = w
            meta["height"] = h
            meta["video_codec"] = (s.get("codec_name") or "").lower()
            meta["pix_fmt"] = (s.get("pix_fmt") or "yuv420p").lower()
            meta["color_transfer"] = (s.get("color_transfer") or "").lower()
            meta["color_primaries"] = (s.get("color_primaries") or "").lower()
            vbr = s.get("bit_rate")
            if vbr:
                try:
                    meta["bit_rate"] = int(vbr)
                except ValueError:
                    pass
            vd = s.get("duration")
            if vd:
                try:
                    meta["video_duration"] = float(vd)
                except ValueError:
                    pass
        elif ctype == "audio" and not meta["has_audio"]:
            meta["has_audio"] = True
            meta["audio_codec"] = (s.get("codec_name") or "").lower()
            try:
                meta["audio_channels"] = int(s.get("channels") or 0)
            except (TypeError, ValueError):
                meta["audio_channels"] = 0
            sr = s.get("sample_rate")
            if sr:
                try:
                    sr_val = int(sr)
                    if 8000 <= sr_val <= 192000:
                        meta["sample_rate"] = sr_val
                except ValueError:
                    pass
            ad = s.get("duration")
            if ad:
                try:
                    meta["audio_duration"] = float(ad)
                except ValueError:
                    pass

    fmt_dur = info.get("format", {}).get("duration")
    if fmt_dur:
        try:
            meta["duration"] = float(fmt_dur)
        except ValueError:
            pass
    return meta


# =============================================================================
# BEFORE / AFTER PREVIEW FRAMES
# =============================================================================

PREVIEW_SCALE = "scale='if(gte(iw,ih),min(1920,iw),-2)':'if(gte(iw,ih),-2,min(1920,ih))':flags=lanczos"


def extract_preview_frame(src: str, dst: str, at_sec: float, pre_filter: str = "") -> bool:
    """Save one sharp JPEG frame (max 1920px) from a video at `at_sec` seconds."""
    vf = f"{pre_filter},{PREVIEW_SCALE}" if pre_filter else PREVIEW_SCALE
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-threads", "1",
        "-ss", f"{max(0.0, at_sec):.3f}", "-i", src,
        "-frames:v", "1", "-vf", vf, "-q:v", "2", dst,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return False
    return res.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0


def make_before_after(src: str, out_video: str, ctx: dict, video_info: dict, dest_dir: str) -> bool:
    """Grab the same moment from the upload and the export so quality can be compared."""
    out_dur = float(ctx.get("expected_out_dur") or 0.0)
    if out_dur <= 0:
        out_dur = probe_video(out_video).get("duration", 0.0)
    after_t = out_dur * 0.5 if out_dur > 0 else 0.0
    before_t = float(ctx.get("src_offset") or 0.0) + after_t * float(ctx.get("speed") or 1.0)
    # HDR uploads are shown with the same colour conversion so the comparison is fair
    pre = hdr_to_sdr_filter(video_info)
    ok_b = extract_preview_frame(src, os.path.join(dest_dir, "before.jpg"), before_t, pre)
    # iPhone-style sideways .MOV is stored landscape + a rotation flag: turn the preview upright
    after_pre = ""
    if ctx.get("sideways_active"):
        out_info = probe_video(out_video)
        if out_info.get("width", 0) > out_info.get("height", 0):
            after_pre = "transpose=1"
    ok_a = extract_preview_frame(out_video, os.path.join(dest_dir, "after.jpg"), after_t, after_pre)
    return ok_b and ok_a

