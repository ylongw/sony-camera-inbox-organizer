from __future__ import annotations

import os
import re
import struct
from datetime import datetime
from pathlib import Path


EXIF_HEADER_READ_BYTES = 131_072
DATE_RE = re.compile(
    r"^(?P<year>\d{4}):(?P<month>\d{2}):(?P<day>\d{2})[ T]"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
)

TAG_EXIF_IFD = 0x8769
TAG_DATETIME_ORIGINAL = 0x9003
TAG_CREATE_DATE = 0x9004
TAG_DATETIME = 0x0132


def _parse_exif_str(raw: bytes) -> datetime | None:
    text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    match = DATE_RE.match(text)
    if not match:
        return None
    try:
        return datetime(**{k: int(v) for k, v in match.groupdict().items()})
    except ValueError:
        return None


def _read_ifd_entries(
    tiff: bytes, ifd_offset: int, endian: str
) -> dict[int, tuple[int, int, bytes]]:
    if ifd_offset < 0 or ifd_offset + 2 > len(tiff):
        return {}
    count = struct.unpack_from(endian + "H", tiff, ifd_offset)[0]
    entries: dict[int, tuple[int, int, bytes]] = {}
    pos = ifd_offset + 2
    for _ in range(count):
        if pos + 12 > len(tiff):
            break
        tag, field_type, value_count = struct.unpack_from(endian + "HHI", tiff, pos)
        raw_val = tiff[pos + 8 : pos + 12]
        entries[tag] = (field_type, value_count, raw_val)
        pos += 12
    return entries


def _read_ascii_tag(
    tiff: bytes, entry: tuple[int, int, bytes] | None, endian: str
) -> bytes | None:
    if entry is None:
        return None
    field_type, count, raw_val = entry
    if field_type != 2 or count <= 0:
        return None
    if count <= 4:
        return raw_val[:count]
    offset = struct.unpack_from(endian + "I", raw_val, 0)[0]
    if offset + count > len(tiff):
        return None
    return tiff[offset : offset + count]


def read_jpeg_capture_datetime(path: Path) -> datetime | None:
    """Fast native JPEG APP1 EXIF DateTimeOriginal / CreateDate reader (~0.2ms)."""
    with path.open("rb") as stream:
        data = stream.read(EXIF_HEADER_READ_BYTES)
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None

    pos = 2
    length = len(data)
    while pos + 4 <= length:
        if data[pos] != 0xFF:
            break
        while pos < length and data[pos] == 0xFF:
            pos += 1
        if pos >= length:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:  # Start of Scan
            break
        if pos + 2 > length:
            break
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > length:
            break
        seg_data = data[pos + 2 : pos + seg_len]
        if marker == 0xE1 and seg_data.startswith(b"Exif\x00\x00"):
            dt = _parse_tiff_dates(seg_data[6:])
            if dt is not None:
                return dt
        pos += seg_len
    return None


def _parse_tiff_dates(tiff: bytes) -> datetime | None:
    if len(tiff) < 8:
        return None
    if tiff[:2] == b"II":
        endian = "<"
    elif tiff[:2] == b"MM":
        endian = ">"
    else:
        return None
    magic = struct.unpack_from(endian + "H", tiff, 2)[0]
    if magic != 42:
        return None
    ifd0_offset = struct.unpack_from(endian + "I", tiff, 4)[0]
    ifd0 = _read_ifd_entries(tiff, ifd0_offset, endian)

    exif_entry = ifd0.get(TAG_EXIF_IFD)
    if exif_entry is not None:
        _, _, raw_ptr = exif_entry
        exif_offset = struct.unpack_from(endian + "I", raw_ptr, 0)[0]
        exif_ifd = _read_ifd_entries(tiff, exif_offset, endian)
        for tag in (TAG_DATETIME_ORIGINAL, TAG_CREATE_DATE):
            raw = _read_ascii_tag(tiff, exif_ifd.get(tag), endian)
            if raw:
                dt = _parse_exif_str(raw)
                if dt is not None:
                    return dt

    raw_dt = _read_ascii_tag(tiff, ifd0.get(TAG_DATETIME), endian)
    if raw_dt:
        return _parse_exif_str(raw_dt)
    return None


def check_jpeg_complete(path: Path) -> tuple[bool, str | None]:
    """Verify JPEG starts with SOI (FFD8) and ends with EOI (FFD9)."""
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if size < 4:
            return False, f"JPEG too small ({size} bytes)"
        stream.seek(0)
        head = stream.read(2)
        if head != b"\xff\xd8":
            return False, "missing JPEG SOI header"
        tail_read = min(size, 64)
        stream.seek(size - tail_read)
        tail = stream.read(tail_read)
        if b"\xff\xd9" not in tail:
            return False, "missing JPEG EOI marker (incomplete transfer)"
    return True, None
