"""Shared editing filters for full renders and interactive sample clips."""

import math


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
        filters.append(f'colorbalance=rm={temp:.4f}:gm={tint:.4f}:bm={-temp:.4f}:pl=1')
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
