"""MP4/MOV container (box) patching and donor .MOV handling."""

import json
import mmap
import os
import re
import struct
import subprocess
from .config import REPO_DONOR_PATH, SAVED_DONOR_PATH


_MP4_CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
_AAC_LAVC_RE = re.compile(rb"Lavc(?:[0-9]+\.[0-9]+\.[0-9]+)?(?=\x00)")

# Identity 3x3 matrix in tkhd (16.16 fixed point + 2.30 w)
_TKHD_IDENTITY = (
    b"\x00\x01\x00\x00" + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00"
    + b"\x00\x00\x00\x00" + b"\x00\x01\x00\x00" + b"\x00\x00\x00\x00"
    + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" + b"\x40\x00\x00\x00"
)
# 90 deg CW display matrix (matches ffprobe displaymatrix rotation -90.00 deg)
_TKHD_ROTATE_90_CW = (
    b"\x00\x00\x00\x00" + b"\x00\x01\x00\x00" + b"\x00\x00\x00\x00"
    + b"\xff\xff\x00\x00" + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00"
    + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" + b"\x40\x00\x00\x00"
)


def probe_donor_mov(path: str) -> dict:
    """Inspect a donor iPhone .MOV for genuine Apple Core Media Metadata (mebx) tracks."""
    info = {
        "exists": False,
        "path": path,
        "source": "",
        "mebx_indices": [],
        "duration": 0.0,
    }
    if not path or not os.path.isfile(path):
        return info
    info["exists"] = True
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-print_format", "json",
                "-show_format", "-show_streams",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return info
        data = json.loads(res.stdout)
    except Exception:
        return info

    mebx = []
    for s in data.get("streams", []):
        ctype = (s.get("codec_type") or "").lower()
        ctag = (s.get("codec_tag_string") or "").lower()
        if ctype == "data" and ctag == "mebx":
            idx = s.get("index")
            if isinstance(idx, int):
                mebx.append(idx)
    info["mebx_indices"] = mebx[:6]

    fmt_dur = data.get("format", {}).get("duration")
    if fmt_dur:
        try:
            info["duration"] = round(float(fmt_dur), 2)
        except ValueError:
            pass
    return info


def get_active_donor() -> dict | None:
    """Return active donor info (uploaded session donor takes priority over repo donor.mov)."""
    for src_lbl, p in (("Uploaded", SAVED_DONOR_PATH), ("Repo donor.mov", REPO_DONOR_PATH)):
        if p and os.path.isfile(p):
            d = probe_donor_mov(p)
            d["source"] = src_lbl
            if d["mebx_indices"]:
                return d
    return None


def _qt_box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _iter_boxes(buf: bytes | memoryview, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        sz = int.from_bytes(buf[pos : pos + 4], "big")
        btype = bytes(buf[pos + 4 : pos + 8])
        hdr = 8
        if sz == 1 and pos + 16 <= end:
            sz = int.from_bytes(buf[pos + 8 : pos + 16], "big")
            hdr = 16
        elif sz == 0:
            sz = end - pos
        if sz < hdr or pos + sz > end:
            break
        yield btype, pos, hdr, sz
        pos += sz


def _build_qt_meta_atom(items: list[tuple[str, int, bytes]]) -> bytes:
    """
    Build a native Apple QuickTime 'meta' box (no ISO 4-byte FullBox prefix):
      meta -> hdlr(mdta) + keys + ilst
    items: list of (key_name, qt_data_type, raw_value_bytes)
      qt_data_type: 1 = UTF-8 string, 21 = BE signed int, 23 = BE float32
    """
    if not items:
        return b""
    hdlr_payload = (
        b"\x00\x00\x00\x00"  # version + flags
        + b"\x00\x00\x00\x00"  # pre_defined
        + b"mdta"                  # handler_type
        + b"\x00" * 12            # reserved
        + b"\x00"                 # empty name
    )
    hdlr_box = _qt_box(b"hdlr", hdlr_payload)

    key_chunks = [struct.pack(">II", 0, len(items))]
    ilst_chunks = []
    for idx, (key_str, dtype, val_bytes) in enumerate(items, start=1):
        kb = key_str.encode("utf-8")
        key_chunks.append(struct.pack(">I4s", 8 + len(kb), b"mdta") + kb)
        data_box = struct.pack(">I4sII", 16 + len(val_bytes), b"data", dtype, 0) + val_bytes
        ilst_chunks.append(struct.pack(">II", 8 + len(data_box), idx) + data_box)

    keys_box = _qt_box(b"keys", b"".join(key_chunks))
    ilst_box = _qt_box(b"ilst", b"".join(ilst_chunks))
    return _qt_box(b"meta", hdlr_box + keys_box + ilst_box)


def _patch_hdlr_box(
    payload: bytes, is_apple: bool, in_minf: bool, stats: dict
) -> bytes:
    """
    Rewrite QuickTime hdlr boxes cleanly:
      - In minf (Data Reference Handler): 'DataHandler' -> 'Core Media Data Handler', mfr -> 'appl'
      - In mdia (Media Handler): mfr -> 'appl', ensure Core Media Video/Audio/Metadata name
    """
    if len(payload) < 24:
        return _qt_box(b"hdlr", payload)
    ver_flags = payload[0:4]
    comp_type = payload[4:8]
    subtype = payload[8:12]
    mfr = payload[12:16]
    flags_mask = payload[16:24]
    name_tail = payload[24:]

    new_type = comp_type
    new_mfr = mfr
    new_name = name_tail

    if is_apple:
        if in_minf or comp_type == b"dhlr" or subtype in (b"alis", b"url "):
            new_type = b"dhlr"
            new_mfr = b"appl"
            # Apple QuickTime uses Pascal string (1-byte length + ASCII) for Data Handler
            lbl = b"Core Media Data Handler"
            new_name = bytes([len(lbl)]) + lbl
            stats["data_handler_patched"] += 1
        elif comp_type == b"mhlr" or subtype in (b"vide", b"soun", b"meta"):
            new_type = b"mhlr"
            new_mfr = b"appl"
            if subtype == b"vide":
                lbl = b"Core Media Video"
                new_name = bytes([len(lbl)]) + lbl
            elif subtype == b"soun":
                lbl = b"Core Media Audio"
                new_name = bytes([len(lbl)]) + lbl
            elif subtype == b"meta":
                lbl = b"Core Media Metadata"
                new_name = bytes([len(lbl)]) + lbl
            stats["vendor_patched"] += 1
    elif mfr == b"FFMP":
        new_mfr = b"\x00\x00\x00\x00"
        stats["vendor_patched"] += 1

    return _qt_box(b"hdlr", ver_flags + new_type + subtype + new_mfr + flags_mask + new_name)


def _patch_mvhd_tkhd_mdhd(
    btype: bytes,
    payload: bytes,
    mtime_delta_sec: int,
    force_sideways_matrix: bool,
    stats: dict,
) -> bytes:
    buf = bytearray(payload)
    if len(buf) < 12:
        return _qt_box(btype, bytes(buf))
    ver = buf[0]

    # 1. Offset modification_time = creation_time + clip_duration (authentic Record Stop time)
    if mtime_delta_sec > 0:
        if ver == 0 and len(buf) >= 12:
            ctime = int.from_bytes(buf[4:8], "big")
            if ctime > 0:
                buf[8:12] = min(0xFFFFFFFF, ctime + mtime_delta_sec).to_bytes(4, "big")
                stats["mtime_patched"] += 1
        elif ver == 1 and len(buf) >= 20:
            ctime = int.from_bytes(buf[4:12], "big")
            if ctime > 0:
                buf[12:20] = (ctime + mtime_delta_sec).to_bytes(8, "big")
                stats["mtime_patched"] += 1

    # 2. Fix FFmpeg's 32767 (0x7FFF) QuickTime language code -> ISO-639-2/T 'und' (0x55C4)
    if btype == b"mdhd":
        lang_off = 20 if ver == 0 else 32
        if lang_off + 2 <= len(buf):
            cur_lang = int.from_bytes(buf[lang_off : lang_off + 2], "big")
            if cur_lang != 0x55C4:
                buf[lang_off : lang_off + 2] = (0x55C4).to_bytes(2, "big")
                stats["lang_patched"] += 1

    # 3. Verify/enforce 90 deg CW display matrix on sideways portrait video track
    if btype == b"tkhd" and force_sideways_matrix:
        mat_off = 40 if ver == 0 else 52
        if mat_off + 44 <= len(buf):
            w_fp = int.from_bytes(buf[mat_off + 36 : mat_off + 40], "big")
            h_fp = int.from_bytes(buf[mat_off + 40 : mat_off + 44], "big")
            if w_fp > 0 and h_fp > 0 and bytes(buf[mat_off : mat_off + 36]) == _TKHD_IDENTITY:
                buf[mat_off : mat_off + 36] = _TKHD_ROTATE_90_CW
                stats["matrix_patched"] += 1

    return _qt_box(btype, bytes(buf))


def _patch_stsd_box(payload: bytes, is_apple: bool, stats: dict) -> bytes:
    if len(payload) < 8:
        return _qt_box(b"stsd", payload)
    ver_flags = payload[0:4]
    entry_count = payload[4:8]
    out_entries = []
    entry_pos = 8
    while entry_pos + 8 <= len(payload):
        esz = int.from_bytes(payload[entry_pos : entry_pos + 4], "big")
        etype = payload[entry_pos + 4 : entry_pos + 8]
        if esz < 8 or entry_pos + esz > len(payload):
            out_entries.append(payload[entry_pos:])
            break
        entry_bytes = bytearray(payload[entry_pos : entry_pos + esz])
        if etype in (b"avc1", b"avc3", b"hvc1", b"hev1") and len(entry_bytes) >= 86:
            # 1. Patch vendor FourCC at +20..+24 ('FFMP' -> 'appl')
            cur_vend = bytes(entry_bytes[20:24])
            if is_apple and cur_vend != b"appl":
                entry_bytes[20:24] = b"appl"
                stats["vendor_patched"] += 1
            elif not is_apple and cur_vend == b"FFMP":
                entry_bytes[20:24] = b"\x00\x00\x00\x00"
                stats["vendor_patched"] += 1

            # 2. Patch 32-byte compressorname at +50..+82
            if not is_apple:
                rep = b"\x00" * 32
            elif etype in (b"hvc1", b"hev1"):
                rep = b"\x04HEVC" + b"\x00" * 27
            else:
                rep = b"\x05H.264" + b"\x00" * 26
            entry_bytes[50:82] = rep
            stats["codec_box_patched"] += 1

            # 3. Ensure child 'colr' atom has all 3 BT.709 fields set (primaries=1, transfer=1, matrix=1)
            full_bt709_colr = _qt_box(b"colr", b"nclc" + struct.pack(">HHH", 1, 1, 1))
            child_chunks = []
            has_colr = False
            cpos = 86
            while cpos + 8 <= len(entry_bytes):
                csz = int.from_bytes(entry_bytes[cpos : cpos + 4], "big")
                ctype = bytes(entry_bytes[cpos + 4 : cpos + 8])
                if csz < 8 or cpos + csz > len(entry_bytes):
                    child_chunks.append(bytes(entry_bytes[cpos:]))
                    break
                if ctype == b"colr":
                    child_chunks.append(full_bt709_colr)
                    has_colr = True
                    stats["colr_patched"] = stats.get("colr_patched", 0) + 1
                else:
                    child_chunks.append(bytes(entry_bytes[cpos : cpos + csz]))
                cpos += csz
            if not has_colr:
                child_chunks.append(full_bt709_colr)
                stats["colr_patched"] = stats.get("colr_patched", 0) + 1

            new_entry_body = bytes(entry_bytes[8:86]) + b"".join(child_chunks)
            out_entries.append(_qt_box(etype, new_entry_body))
        else:
            out_entries.append(bytes(entry_bytes))
        entry_pos += esz
    return _qt_box(b"stsd", ver_flags + entry_count + b"".join(out_entries))


def _detect_track_subtype(trak_payload: bytes) -> bytes:
    for btype, pos, hdr, sz in _iter_boxes(trak_payload):
        if btype == b"mdia":
            mdia_pl = trak_payload[pos + hdr : pos + sz]
            for mb, mpos, mhdr, msz in _iter_boxes(mdia_pl):
                if mb == b"hdlr" and msz - mhdr >= 12:
                    return mdia_pl[mpos + mhdr + 8 : mpos + mhdr + 12]
    return b""


def _rebuild_container(
    container_type: bytes,
    payload: bytes,
    is_apple: bool,
    use_mov: bool,
    mtime_delta_sec: int,
    force_sideways_matrix: bool,
    top_meta_items: list[tuple[str, int, bytes]],
    video_meta_items: list[tuple[str, int, bytes]],
    stats: dict,
    parent_type: bytes = b"",
) -> bytes:
    out_chunks = []
    trak_subtype = _detect_track_subtype(payload) if container_type == b"trak" else b""

    for btype, pos, hdr, sz in _iter_boxes(payload):
        child_pl = payload[pos + hdr : pos + sz]

        # On Apple .MOV, drop FFmpeg's udta & old meta completely so we write clean native QuickTime meta
        if is_apple and use_mov and container_type == b"moov" and btype in (b"udta", b"meta"):
            continue
        if is_apple and use_mov and container_type == b"trak" and btype in (b"udta", b"meta"):
            continue
        # With 0 B-frames, drop any FFmpeg edit-list ('edts') on the video track so it starts at exact 0.000s
        if is_apple and use_mov and container_type == b"trak" and trak_subtype == b"vide" and btype == b"edts":
            stats["edts_removed"] = stats.get("edts_removed", 0) + 1
            continue

        if btype in (b"trak", b"mdia", b"minf", b"stbl"):
            out_chunks.append(
                _rebuild_container(
                    btype,
                    child_pl,
                    is_apple,
                    use_mov,
                    mtime_delta_sec,
                    force_sideways_matrix,
                    top_meta_items,
                    video_meta_items,
                    stats,
                    parent_type=container_type,
                )
            )
        elif btype in (b"mvhd", b"tkhd", b"mdhd"):
            out_chunks.append(
                _patch_mvhd_tkhd_mdhd(
                    btype,
                    child_pl,
                    mtime_delta_sec,
                    force_sideways_matrix=(force_sideways_matrix and trak_subtype == b"vide"),
                    stats=stats,
                )
            )
        elif btype == b"hdlr":
            out_chunks.append(
                _patch_hdlr_box(
                    child_pl,
                    is_apple=is_apple,
                    in_minf=(container_type == b"minf"),
                    stats=stats,
                )
            )
        elif btype == b"stsd":
            out_chunks.append(_patch_stsd_box(child_pl, is_apple=is_apple, stats=stats))
        else:
            out_chunks.append(payload[pos : pos + sz])

    # Place lens/focal-length tags inside the VIDEO track's own 'meta' box (just like real iPhones)
    if is_apple and use_mov and container_type == b"trak" and trak_subtype == b"vide" and video_meta_items:
        out_chunks.append(_build_qt_meta_atom(video_meta_items))
        stats["video_meta_written"] += 1

    # Place Apple device/date/UUID/full-frame-rate/GPS tags directly in moov/meta (NOT udta!)
    if is_apple and use_mov and container_type == b"moov" and top_meta_items:
        out_chunks.append(_build_qt_meta_atom(top_meta_items))
        stats["moov_meta_written"] += 1

    return _qt_box(container_type, b"".join(out_chunks))


def _location_track(moov: bytes, offset: int, point: bytes) -> bytes:
    """Add one global mebx sample covering the movie, using its chosen GPS point.

    Insert a separate mdat before the trailing moov so existing chunk offsets
    stay valid. Only handle the version-zero movie headers used for short clips.
    https://developer.apple.com/documentation/quicktime-file-format/overview_of_timed_metadata
    """
    for kind, pos, hdr, size in _iter_boxes(moov, 8):
        if kind == b"mvhd":
            start = pos + hdr
            if size - hdr != 100 or moov[start] != 0:
                return moov
            created, modified, scale, duration = struct.unpack_from(">4I", moov, start + 4)
            next_id = pos + size - 4
            track_id = struct.unpack_from(">I", moov, next_id)[0]
            break
    else:
        return moov
    if not scale or not 0 < duration < 0xffffffff or not 0 < track_id < 0xffffffff:
        return moov

    box = _qt_box
    def words(*values):
        return struct.pack(f">{len(values)}I", *values)

    # Local key 1 maps a UTF-8 ISO 6709 value to the QuickTime location key.
    key = box(b"keyd", b"mdtacom.apple.quicktime.location.ISO6709")
    dtype = box(b"dtyp", words(0, 1))
    keys = box(b"keys", box(words(1), key + dtype))
    entry = box(b"mebx", words(0, 1) + keys)
    sample = box(words(1), point)
    stbl = box(b"stbl", (
        box(b"stsd", words(0, 1) + entry)
        + box(b"stts", words(0, 1, 1, duration))
        + box(b"stsc", words(0, 1, 1, 1, 1))
        + box(b"stsz", words(0, len(sample), 1))
        + box(b"co64", words(0, 1) + struct.pack(">Q", offset + 8))
    ))
    gmhd = box(b"gmhd", box(b"gmin", bytes(16)))
    dref = box(b"dref", words(0, 1) + box(b"alis", words(1)))
    data_handler = box(b"hdlr", words(0) + b"dhlralisappl" + bytes(8) + b"\x00")
    minf = box(b"minf", gmhd + data_handler + box(b"dinf", dref) + stbl)
    name = b"Preset Location"
    hdlr = box(b"hdlr", words(0) + b"mhlrmetaappl" + bytes(8) + bytes([len(name)]) + name)
    mdhd = box(b"mdhd", words(0, created, modified, scale, duration, 0x55c40000))
    matrix = words(65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
    tkhd = box(b"tkhd", words(3, created, modified, track_id, 0, duration)
               + bytes(16) + matrix + bytes(8))
    track = box(b"trak", tkhd + box(b"mdia", mdhd + hdlr + minf))
    payload = moov[8:next_id] + words(track_id + 1) + moov[next_id + 4:]
    return box(b"mdat", sample) + box(b"moov", payload + track)


def scrub_video_leaks(
    file_path: str,
    is_apple: bool = True,
    use_mov: bool = True,
    duration_sec: float = 0.0,
    force_sideways_matrix: bool = False,
    top_meta_items: list[tuple[str, int, bytes]] | None = None,
    video_meta_items: list[tuple[str, int, bytes]] | None = None,
) -> dict:
    """
    Post-FFmpeg QuickTime binary rebuilder + mdat scrubber:
    1. When moov is at the end (native iPhone layout), cleanly rebuilds moov without breaking mdat offsets:
       - Moves Apple tags out of udta directly into moov/meta (zero CreationTime .000000Z tag!)
       - Places lens & 35mm focal length tags inside moov/trak[vide]/meta
       - Rewrites 'DataHandler' -> 'Core Media Data Handler' (mfr 'appl')
       - Fixes mdhd language 32767 -> 'und' (0x55C4) on every track
       - Patches avc1/hvc1 vendor 'FFMP' -> 'appl' and compressor -> 'H.264' / 'HEVC'
       - Offsets mvhd/tkhd/mdhd modification_time = creation_time + duration
       - Enforces tkhd 90 deg CW display matrix on sideways portrait clips
    2. Zeroes FFmpeg's AAC EXT_FILL 'Lavc...' strings inside mdat in-place.
    """
    stats = {
        "ftyp_patched": 0,
        "vendor_patched": 0,
        "codec_box_patched": 0,
        "data_handler_patched": 0,
        "lang_patched": 0,
        "mtime_patched": 0,
        "matrix_patched": 0,
        "moov_meta_written": 0,
        "video_meta_written": 0,
        "aac_lavc_scrubbed": 0,
    }
    if not os.path.isfile(file_path) or os.path.getsize(file_path) < 32:
        return stats

    mtime_delta = max(1, int(round(duration_sec))) if duration_sec > 0.2 else 0

    # Step 1: Locate top-level boxes; verify whether moov sits after all mdat boxes
    top_boxes = []
    file_size = os.path.getsize(file_path)
    with open(file_path, "rb") as fh:
        pos = 0
        while pos + 8 <= file_size:
            fh.seek(pos)
            head = fh.read(16)
            if len(head) < 8:
                break
            sz = int.from_bytes(head[0:4], "big")
            btype = head[4:8]
            hdr = 8
            if sz == 1 and len(head) >= 16:
                sz = int.from_bytes(head[8:16], "big")
                hdr = 16
            elif sz == 0:
                sz = file_size - pos
            if sz < hdr or pos + sz > file_size:
                break
            top_boxes.append((btype, pos, hdr, sz))
            pos += sz

    ftyp_entry = None
    moov_entry = None
    last_mdat_end = 0
    for btype, pos, hdr, sz in top_boxes:
        if btype == b"ftyp":
            ftyp_entry = (pos, hdr, sz)
        elif btype == b"mdat":
            last_mdat_end = max(last_mdat_end, pos + sz)
        elif btype == b"moov":
            moov_entry = (pos, hdr, sz)

    # Patch QuickTime ftyp minor_version: FFmpeg writes 512 (0x00000200), real iPhone writes 0
    if is_apple and use_mov and ftyp_entry and ftyp_entry[2] >= 16:
        f_pos = ftyp_entry[0]
        with open(file_path, "r+b") as fh:
            fh.seek(f_pos + 12)
            cur_minor = fh.read(4)
            if cur_minor != b"\x00\x00\x00\x00":
                fh.seek(f_pos + 12)
                fh.write(b"\x00\x00\x00\x00")
                fh.flush()
                stats["ftyp_patched"] += 1

    # Rebuild moov cleanly whenever moov is at the end (zero mdat chunk offset shifts!)
    if moov_entry and moov_entry[0] >= last_mdat_end:
        m_pos, m_hdr, m_sz = moov_entry
        with open(file_path, "r+b") as fh:
            fh.seek(m_pos + m_hdr)
            moov_payload = fh.read(m_sz - m_hdr)
            trailing_tail = fh.read()  # Any trailing box after moov (rare)

            new_moov = _rebuild_container(
                b"moov",
                moov_payload,
                is_apple=is_apple,
                use_mov=use_mov,
                mtime_delta_sec=mtime_delta,
                force_sideways_matrix=force_sideways_matrix,
                top_meta_items=top_meta_items or [],
                video_meta_items=video_meta_items or [],
                stats=stats,
            )

            if is_apple and use_mov:
                for key, _, value in top_meta_items or []:
                    if key == "com.apple.quicktime.location.ISO6709":
                        new_moov = _location_track(new_moov, m_pos, value)
                        break
            fh.seek(m_pos)
            fh.write(new_moov)
            if trailing_tail:
                fh.write(trailing_tail)
            fh.truncate()
            fh.flush()

    # Step 2: Scrub AAC fill-element 'Lavc...' bytes inside mdat in-place
    with open(file_path, "r+b") as fh:
        with mmap.mmap(fh.fileno(), 0) as mm:
            total = len(mm)
            pos = 0
            while pos + 8 <= total:
                sz = int.from_bytes(mm[pos : pos + 4], "big")
                btype = mm[pos + 4 : pos + 8]
                hdr = 8
                if sz == 1 and pos + 16 <= total:
                    sz = int.from_bytes(mm[pos + 8 : pos + 16], "big")
                    hdr = 16
                elif sz == 0:
                    sz = total - pos
                if sz < hdr or pos + sz > total:
                    break

                if btype == b"mdat":
                    chunk_pos = pos + hdr
                    mdat_end = pos + sz
                    while chunk_pos < mdat_end:
                        win_end = min(mdat_end, chunk_pos + 1024 * 1024)
                        window = mm[chunk_pos:win_end]
                        for m in _AAC_LAVC_RE.finditer(window):
                            abs_s = chunk_pos + m.start()
                            abs_e = chunk_pos + m.end()
                            if abs_s > pos + hdr and mm[abs_s - 1] == 0:
                                mm[abs_s:abs_e] = b"\x00" * (abs_e - abs_s)
                                stats["aac_lavc_scrubbed"] += 1
                        if win_end == mdat_end:
                            break
                        chunk_pos = win_end - 32
                pos += sz

            mm.flush()

    return stats
