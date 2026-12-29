"""Shared editing filters for full renders and interactive sample clips."""

import math
from fractions import Fraction


def number(form, key, low=0, high=100):
    try:
        n = float(form.get('edit_' + key, 0))
        return min(high, max(low, n)) if math.isfinite(n) else 0
    except (TypeError, ValueError):
        return 0


def enabled(form, key):
    return form.get('edit_' + key) == 'on'


def picture(form):
    filters = []
    if enabled(form, 'flicker'):
        filters.append('deflicker=size=5:mode=am')
    if enabled(form, 'blocks'):
        filters.append('deblock=filter=weak:block=8')
    n = number(form, 'denoise')
    if n:
        filters.append(f'hqdn3d={n*.06:.3f}:{n*.045:.3f}:{n*.08:.3f}:{n*.06:.3f}')
    if enabled(form, 'banding'):
        filters.append('deband=1thr=0.018:2thr=0.012:3thr=0.012:range=12')
    ev = number(form, 'ev', -2, 2)
    if ev:
        filters.append(f'exposure=exposure={ev}')
    temp = number(form, 'warmth', -100)/500
    tint = number(form, 'tint', -100)/500
    if temp or tint:
        filters.append(f'colorbalance=rm={temp:.4f}:gm={tint:.4f}:bm={-temp:.4f}:pl=0')
    shadows, mid, lights = [number(form, k, -100)/600 for k in ('shadows','mid','lights')]
    if shadows or mid or lights:
        filters.append(f"curves=all='0/0 0.25/{.25+shadows:.4f} 0.5/{.5+mid:.4f} 0.75/{.75+lights:.4f} 1/1'")
    strength = number(form, 'detail')
    if strength:
        filters.append(f'format=yuv420p,cas=strength={strength/100}:planes=1')
    return filters


def grain_filters(form, width, height):
    amount = int(number(form, 'film', 0, 40))
    if not amount:
        return []
    component = 'all' if enabled(form, 'colored') else 'c0'
    noise = f'noise={component}s={amount}:{component}f=t+u'
    if form.get('edit_size') != 'coarse':
        return ['format=yuv420p', noise]
    # Scale the noise layer alone to retain the source detail.
    return [
        'format=yuv420p,split[base][seed];[seed]scale=iw/3:ih/3:flags=neighbor,'
        'lut=y=128:u=128:v=128,' + noise +
        f',scale={width}:{height}:flags=bilinear[grain];[base][grain]blend=all_mode=grainmerge'
    ]


def sound(form):
    filters = []
    reduction = number(form, 'reduce', 0, 30)
    if reduction:
        filters.append(f'afftdn=nr={reduction}:nf=-35')
    for key, freq in [('bass',120),('voice',1500),('air',8000)]:
        gain = number(form, key, -12, 12)
        if gain:
            filters.append(f'equalizer=f={freq}:width_type=o:width=1:g={gain}')
    if enabled(form, 'normalize'):
        filters.extend(['loudnorm=I=-16:LRA=11:TP=-1.5', 'aresample=48000'])
    return filters



# Explicit visual values supplied by the editor must win over automatic batch
# defaults. Mirror is handled separately because a batch can mix orientations.
VISUAL_FIELDS = (
    "grain", "grain_style", "temporal_grain", "vignette", "crop_pct",
    "brightness", "contrast", "saturation", "sharpen", "shutter_blur",
    "chroma_shift", "lens_curve", "split_tone", "rotate_deg", "drift_px",
    "resample_pct", "target_fps", "output_res",
)
VISUAL_NEUTRAL = {
    "grain": 0, "vignette": 0, "crop_pct": 0, "brightness": 0,
    "contrast": 1, "saturation": 1, "sharpen": 0, "shutter_blur": 0,
    "chroma_shift": 0, "lens_curve": 0, "split_tone": 0, "rotate_deg": 0,
    "drift_px": 0, "resample_pct": 100,
}


def visual_requested(form):
    """Stream copy is only valid when no visual changes have been requested."""
    for key, neutral in VISUAL_NEUTRAL.items():
        try:
            n = float(form.get(key, neutral))
            if math.isfinite(n) and abs(n - neutral) > 1e-6:
                return True
        except (TypeError, ValueError):
            pass
    if (form.get("hflip") == "on" or form.get("target_fps", "orig") != "orig"
            or form.get("output_res", "keep") != "keep"):
        return True
    return bool(picture(form) or number(form, "film", 0, 40) or enabled(form, "smooth"))


def sensor_grain(grain, style, temporal):
    """Map the 0–20 slider to a usable visible range of FFmpeg noise."""
    if grain <= 0:
        return []
    strength = min(100, round(grain * 3))
    # Gaussian luma noise for soft sensor grain; uniform luma noise for film.
    # Avoid averaged noise (a), which made the old control almost imperceptible.
    flags = "+".join(flag for flag in ("t" if temporal else "", "u" if style == "uniform" else "") if flag)
    return ["format=yuv420p", f"noise=c0s={strength}" + (f":c0f={flags}" if flags else "")]


def motion_filters(form, target_fps, source_fps):
    """Interpolate to a higher FPS; otherwise blend neighboring frames."""
    if not enabled(form, "smooth"):
        return [f"fps={target_fps}"] if target_fps else []
    try:
        increasing = bool(target_fps) and float(Fraction(str(target_fps))) > float(Fraction(str(source_fps))) + 0.1
    except (ValueError, ZeroDivisionError, TypeError):
        increasing = False
    if increasing:
        return [f"format=yuv420p,framerate=fps={target_fps}:scene=8.2"]
    return ["tmix=frames=2:weights='1 2'"] + ([f"fps={target_fps}"] if target_fps else [])
