"""Device, frame-rate, bitrate and city presets."""

import re


# Real Apple iOS release capability per hardware generation (verified Dec 2026):
# - iPhone 17 Pro (Sep 2025): shipped iOS 26.0 -> supports iOS 26.x - 27.x ONLY
# - iPhone 16 Pro (Sep 2024): shipped iOS 18.0 -> supports iOS 18.x - 27.x ONLY
# - iPhone 15 Pro (Sep 2023): shipped iOS 17.0 -> supports iOS 17.x - 27.x ONLY
# - iPhone 14     (Sep 2022): shipped iOS 16.0 -> supports iOS 16.x - 27.x ONLY
# - iPhone 13/Pro (Sep 2021): shipped iOS 15.0 -> supports iOS 15.x - 27.x
# - iPhone 12/Pro/Max (Oct 2020): shipped iOS 14.1 -> supports iOS 14.x - 27.x
#
# Tuple: (Make, Model, DefaultSoftware, LensModel, Focal35mm, MinMajorOS, CompatibleOSList)
DEVICE_PRESETS = {
    "iphone17pro": (
        "Apple",
        "iPhone 17 Pro",
        "27.2.1",
        "iPhone 17 Pro back triple camera 6.765mm f/1.78",
        "24",
        26,
        ["27.2.1", "27.2", "27.1", "27.0.1", "26.7.2", "26.6.1", "26.5.2"],
    ),
    "iphone16pro": (
        "Apple",
        "iPhone 16 Pro",
        "27.2.1",
        "iPhone 16 Pro back triple camera 6.765mm f/1.78",
        "24",
        18,
        ["27.2.1", "27.2", "27.1", "26.7.2", "26.6.1", "26.5.2", "18.7.8", "18.6.2"],
    ),
    "iphone15pro": (
        "Apple",
        "iPhone 15 Pro",
        "27.2.1",
        "iPhone 15 Pro back triple camera 6.765mm f/1.78",
        "24",
        17,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "18.7.8", "18.6.2", "17.7.2"],
    ),
    "iphone14": (
        "Apple",
        "iPhone 14",
        "27.2.1",
        "iPhone 14 back dual wide camera 5.7mm f/1.5",
        "26",
        16,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "18.7.8", "18.6.2", "17.7.2", "16.7.10"],
    ),
    "iphone13pro": (
        "Apple",
        "iPhone 13 Pro",
        "26.7.2",
        "iPhone 13 Pro back triple camera 5.7mm f/1.5",
        "26",
        15,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10"],
    ),
    "iphone13": (
        "Apple",
        "iPhone 13",
        "26.7.2",
        "iPhone 13 back dual wide camera 5.1mm f/1.6",
        "26",
        15,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10"],
    ),
    "iphone12promax": (
        "Apple",
        "iPhone 12 Pro Max",
        "26.7.2",
        "iPhone 12 Pro Max back triple camera 5.1mm f/1.6",
        "26",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "iphone12pro": (
        "Apple",
        "iPhone 12 Pro",
        "26.7.2",
        "iPhone 12 Pro back triple camera 4.2mm f/1.6",
        "26",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "iphone12": (
        "Apple",
        "iPhone 12",
        "26.7.2",
        "iPhone 12 back dual wide camera 4.2mm f/1.6",
        "26",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "iphone12front": (
        "Apple",
        "iPhone 12",
        "26.7.2",
        "iPhone 12 front camera 2.71mm f/2.2",
        "25",
        14,
        ["27.2.1", "27.2", "26.7.2", "26.6.1", "26.4.2", "18.7.8", "18.6.2", "17.7.2", "16.7.10", "15.8.3"],
    ),
    "s24ultra": (
        "samsung",
        "SM-S928B",
        "S928BXXU5BYA1",
        "",
        "",
        0,
        ["S928BXXU5BYA1", "S928BXXU4BXK2"],
    ),
}

MIX_DEVICE_KEYS = [
    "iphone17pro",
    "iphone16pro",
    "iphone15pro",
    "iphone14",
    "iphone13pro",
    "iphone13",
    "iphone12promax",
    "iphone12pro",
    "iphone12",
    "iphone12front",
]


def enforce_device_software(device_key: str, requested_soft: str) -> str:
    """Ensure an iPhone never gets stamped with an iOS version older than its shipping OS."""
    soft = clean_meta(requested_soft)
    if device_key not in DEVICE_PRESETS:
        return soft
    _, _, default_soft, _, _, min_major, _ = DEVICE_PRESETS[device_key]
    if not soft:
        return default_soft
    if min_major > 0:
        m = re.match(r"^(\d+)(?:\.\d+)*$", soft)
        if not m or int(m.group(1)) < min_major or int(m.group(1)) > 27:
            return default_soft
    return soft


FPS_OPTIONS = {
    "30": "30",
    "60": "60",
    "29.97": "30000/1001",
    "24": "24",
    "23.976": "24000/1001",
    "orig": None,
}

# (target_bitrate_or_None, maxrate_or_None, bufsize_or_None)
BITRATE_PROFILES = {
    "crf_unlim": (None, None, None),                # Pure CRF (Zero bitrate cap — keeps original upload sharpness!)
    "crf_hq": (None, "40000k", "80000k"),           # High-Quality Capped CRF (sharpest iPhone-range bitrate)
    "iphone_7m": ("7200k", "9200k", "16000k"),      # Constant ~7.2 Mbps Target (1080p 30fps HEVC)
    "iphone_11m": ("10800k", "13200k", "20000k"),   # Constant ~11 Mbps Target (1080p 60fps / H.264)
    "3500k": (None, "3500k", "7000k"),              # Social Upload Cap (3.5 Mbps)
    "2500k": (None, "2500k", "5000k"),              # Standard Social Cap (2.5 Mbps)
    "1800k": (None, "1800k", "3600k"),              # Heavy Re-Share Cap (1.8 Mbps)
    "off": (None, None, None),                      # Pure CRF
}

# Fixed bitrates too low to keep 4K detail -> such exports are made at 1080p
LOW_BITRATE_PROFILES = {"iphone_7m", "iphone_11m", "3500k", "2500k", "1800k"}

# City presets: (Label, lat, lon, alt_m, default_tz_offset_minutes)
CITY_PRESETS = {
    "dublin": ("Dublin, IE", 53.3498, -6.2603, 20.0, 0),
    "london": ("London, UK", 51.5074, -0.1278, 15.0, 0),
    "nyc": ("New York, US", 40.7128, -74.0060, 12.0, -300),
    "la": ("Los Angeles, US", 34.0522, -118.2437, 89.0, -480),
    "miami": ("Miami / Florida, US", 25.7617, -80.1918, 4.0, -300),
    "toronto": ("Toronto, CA", 43.6532, -79.3832, 76.0, -300),
    "dubai": ("Dubai, AE", 25.2048, 55.2708, 5.0, 240),
    "sydney": ("Sydney, AU", -33.8688, 151.2093, 19.0, 660),
}


def clean_meta(val: str) -> str:
    if not val:
        return ""
    return val.replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()[:80]
