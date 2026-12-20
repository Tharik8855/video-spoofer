"""Small frame samples for clip-level colour grading and before/after measurements."""

import json
import math
import subprocess
from collections import Counter

from .media import hdr_to_sdr_filter

POINTS = (0.15, 0.50, 0.85)
PROFILE_KEYS = ("luma", "spread", "u", "v", "chroma")
LOOK_FIELDS = (
    "reference_profile",
    "match_strength",
    "adaptive_tone",
    "adaptive_grain",
    "measure_quality",
)
SAMPLE_ERRORS = (ValueError, OSError, subprocess.SubprocessError)


def limit(value, low, high):
    return min(high, max(low, value))


def read_reference(raw):
    if not raw:
        return None
    try:
        if len(raw) > 1024:
            raise ValueError
        data = json.loads(raw)
        profile = {key: float(data[key]) for key in PROFILE_KEYS}
        if not all(0 <= v <= 255 for v in profile.values()):
            raise ValueError
        return profile
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise ValueError("Invalid reference profile. Choose the reference clip again.") from exc


class Samples:
    """Keep only a few small frames in memory. All sampling uses displayed orientation."""

    def __init__(self, path, info, mirror=False):
        self.path = path
        self.duration = info.get("video_duration") or info.get("duration") or 0
        # Round the short dimension to an 8-pixel SSIM block, preserving framing.
        w, h = info["width"], info["height"]
        short = max(8, round(20 * min(w, h) / max(w, h, 1)) * 8)
        self.width, self.height = (short, 160) if h > w else (160, short)
        self.info = info
        self.mirror = mirror
        self.cache = {}

    def at(self, seconds):
        t = round(max(0, seconds), 3)
        if t in self.cache:
            return self.cache[t]
        filters = [hdr_to_sdr_filter(self.info)]
        if self.mirror:
            filters.append("hflip")
        filters.extend(
            [
                f"scale={self.width}:{self.height}:flags=area:out_range=tv:out_color_matrix=bt709",
                "format=yuv444p",
            ]
        )
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-ss",
                str(t),
                "-i",
                self.path,
                "-map",
                "0:v:0",
                "-an",
                "-frames:v",
                "1",
                "-vf",
                ",".join(filter(None, filters)),
                "-threads:v",
                "1",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            capture_output=True,
            timeout=15,
        )
        frame = result.stdout
        if result.returncode or len(frame) != self.width * self.height * 3:
            raise ValueError("Could not read the selected video frame.")
        self.cache[t] = frame
        return frame

    def profile(self):
        frames = []
        for t in POINTS if self.duration > 0.3 else (0,):
            try:
                frames.append(self.at(self.duration * t))
            except ValueError:
                continue
        if not frames:
            raise ValueError("No readable frames. Choose a different video.")
        data = describe(frames, self.width)
        return {key: data[key] for key in PROFILE_KEYS}


def describe(frames, width):
    size = len(frames[0]) // 3
    y = b"".join(frame[:size] for frame in frames)
    u = b"".join(frame[size : 2 * size] for frame in frames)
    v = b"".join(frame[2 * size :] for frame in frames)
    n = len(y)
    hist = Counter(y)

    def percentile(fraction):
        count = 0
        for code in sorted(hist):
            count += hist[code]
            if count >= n * fraction:
                return code
        return max(hist)

    # Exclude the end of each scanline when estimating horizontal edge contrast.
    edges = sum(abs(y[i] - y[i - 1]) for i in range(1, n) if i % width)
    return {
        "luma": round(sum(y) / n, 2),
        "spread": percentile(0.90) - percentile(0.10),
        "u": round(sum(u) / n, 2),
        "v": round(sum(v) / n, 2),
        "chroma": round(sum(math.hypot(a - 128, b - 128) for a, b in zip(u, v)) / n, 2),
        "black_pct": round(sum(hist[i] for i in range(19)) * 100 / n, 2),
        "white_pct": round(sum(hist[i] for i in range(233, 256)) * 100 / n, 2),
        "edge": round(edges / (n - n // width), 2),
    }


def plan(form, source):
    """Bound the influence of a different subject or a strong colour cast."""
    if form.get("lossless_copy") == "on":
        return None
    ref = read_reference(form.get("reference_profile"))
    try:
        strength = int(form.get("match_strength", 45)) if ref else 0
        if not 0 <= strength <= 100:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("Match strength must be between 0 and 100.") from exc
    tone = form.get("adaptive_tone") == "on"
    texture = form.get("adaptive_grain") == "on"
    if not (strength or tone or texture):
        return None
    src = source.profile()
    amount = strength / 100
    lift = du = dv = 0
    contrast = saturation = 1.0
    if strength:
        lift = amount * limit(ref["luma"] - src["luma"], -24, 24)
        contrast += amount * limit((ref["spread"] - src["spread"]) / max(55, src["spread"]), -0.20, 0.20)
        saturation += amount * limit(
            (ref["chroma"] - src["chroma"]) / max(12, src["chroma"]), -0.22, 0.22
        )
        du = amount * limit(ref["u"] - src["u"], -8, 8)
        dv = amount * limit(ref["v"] - src["v"], -8, 8)
    # One continuous curve for the whole clip avoids abrupt changes between frames.
    mid = src["luma"] + lift
    shadows = limit((108 - mid) * 0.16, 0, 10) if tone else 0
    highlights = limit((mid - 145) * 0.18, 0, 11) if tone else 0
    grain = (4 if mid < 90 else 3 if mid < 145 else 2) if texture else 0
    return {
        "strength": strength,
        "lift": round(lift, 3),
        "contrast": round(contrast, 4),
        "saturation": round(saturation, 4),
        "u": round(du, 3),
        "v": round(dv, 3),
        "shadows": round(shadows, 3),
        "highlights": round(highlights, 3),
        "grain": grain,
        "tone": tone,
        "pivot": src["luma"],
    }


def grade_filter(grade):
    # lutyuv constructs 8-bit lookup tables once. The curve tapers at both endpoints.
    x = "((val-16)/219)"
    delta = (
        f"({grade['lift']}+(val-{grade['pivot']})*({grade['contrast']}-1)"
        f"+{grade['shadows']}*(1-{x})-{grade['highlights']}*{x})"
    )
    y = f"clip(val+4*{x}*(1-{x})*{delta},16,235)"

    def chroma(channel):
        return f"clip(128+(val-128)*{grade['saturation']}+({grade[channel]}),16,240)"

    return f"format=yuv420p,lutyuv=y='{y}':u='{chroma('u')}':v='{chroma('v')}'"


def similarity(a, b, width):
    """Mean luma SSIM over non-overlapping 8×8 windows on scaled, aligned frames."""
    scores = []
    c1, c2 = (0.01 * 219) ** 2, (0.03 * 219) ** 2
    for start in range(0, len(a), 8 * width):
        for x in range(0, width, 8):
            offsets = range(start + x, start + x + width * 8, width)
            p = b"".join(a[i : i + 8] for i in offsets)
            q = b"".join(b[i : i + 8] for i in offsets)
            m, n = sum(p) / 64, sum(q) / 64
            var = sum(i * i + j * j for i, j in zip(p, q)) / 64 - m * m - n * n
            cov = sum(i * j for i, j in zip(p, q)) / 64 - m * n
            scores.append(((2 * m * n + c1) * (2 * cov + c2)) / ((m * m + n * n + c1) * (var + c2)))
    return sum(scores) / len(scores)


def compare(source, ctx):
    """Sampling is advisory. Never discard an otherwise valid export over a missing sample."""
    report = ctx["summary"]["inspection"]
    output = Samples(
        ctx["outp"],
        {
            "width": report["width"],
            "height": report["height"],
            "duration": report["seconds"],
            "color_transfer": report["transfer"],
        },
        mirror=ctx["summary"]["mirrored"],
    )
    before, after = [], []
    for fraction in POINTS if output.duration > 0.3 else (0,):
        t = output.duration * fraction
        try:
            a = source.at(ctx.get("src_offset", 0) + t * ctx.get("speed", 1))
            b = output.at(t)
        except SAMPLE_ERRORS:
            continue
        before.append(a)
        after.append(b)
    if not before:
        return {"samples": 0, "note": "Frame comparison unavailable for this clip."}
    a, b = describe(before, source.width), describe(after, output.width)
    size = source.width * source.height
    score = None
    if (source.width, source.height) == (output.width, output.height):
        scores = [similarity(i[:size], j[:size], source.width) for i, j in zip(before, after)]
        score = round(sum(scores) / len(scores), 4)
    notes = []
    if b["black_pct"] > a["black_pct"] + 2:
        notes.append("More pixels are near black. Check the shadows.")
    if b["white_pct"] > a["white_pct"] + 2:
        notes.append("More pixels are near white. Check the highlights.")
    if a["edge"] > 2 and b["edge"] < a["edge"] * 0.75:
        notes.append("Edge contrast dropped. Check fine detail.")
    keys = ("black_pct", "white_pct", "edge", "luma", "chroma")
    return {
        "samples": len(before),
        "ssim": score,
        "note": " ".join(notes),
        "before": {k: a[k] for k in keys},
        "after": {k: b[k] for k in keys},
    }
