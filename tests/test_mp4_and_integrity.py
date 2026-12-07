import struct
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_inbox.media.integrity import check_media_integrity
from camera_inbox.media.jpeg_exif import check_jpeg_complete, read_jpeg_capture_datetime
from camera_inbox.media.mp4_boxes import (
    QUICKTIME_EPOCH_OFFSET,
    inspect_mp4_structure,
    read_mvhd_creation_datetime,
)


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _make_minimal_mp4(unix_ts: int) -> bytes:
    ftyp = _box(b"ftyp", b"mp42\x00\x00\x00\x00mp42isom")
    mdat = _box(b"mdat", b"\x00" * 64)
    qt_time = unix_ts + QUICKTIME_EPOCH_OFFSET
    mvhd_body = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", qt_time, qt_time, 600, 1800) + b"\x00" * 80
    moov = _box(b"moov", _box(b"mvhd", mvhd_body))
    return ftyp + mdat + moov


def _make_jpeg_with_exif(date_str: bytes, *, endian: str = "<") -> bytes:
    # Build minimal TIFF with IFD0 -> ExifIFD(0x8769) -> DateTimeOriginal(0x9003)
    byte_order = b"II" if endian == "<" else b"MM"
    date_bytes = date_str + b"\x00"
    ifd0_offset = 8
    # IFD0: 1 entry (0x8769) + next_ifd(4) = 2 + 12 + 4 = 18 bytes -> ExifIFD at 26
    exif_ifd_offset = ifd0_offset + 18
    # ExifIFD: 1 entry (0x9003) + next_ifd(4) = 18 bytes -> date value at 44
    date_offset = exif_ifd_offset + 18

    tiff = (
        byte_order
        + struct.pack(endian + "HI", 42, ifd0_offset)
        + struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 0x8769, 4, 1, exif_ifd_offset)
        + struct.pack(endian + "I", 0)
        + struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 0x9003, 2, len(date_bytes), date_offset)
        + struct.pack(endian + "I", 0)
        + date_bytes
    )
    app1_payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload
    return b"\xff\xd8" + app1 + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"


def test_complete_mp4_integrity_and_mvhd_extraction(tmp_path):
    target_dt = datetime(2026, 12, 5, 20, 19, 40)
    unix_ts = int(target_dt.timestamp())
    mp4 = tmp_path / "ok.MP4"
    mp4.write_bytes(_make_minimal_mp4(unix_ts))

    structure = inspect_mp4_structure(mp4)
    assert structure.is_complete
    assert check_media_integrity(mp4, mp4_structure=structure).complete is True
    assert read_mvhd_creation_datetime(mp4, structure=structure) == target_dt


def test_truncated_64bit_mdat_detected_with_missing_bytes(tmp_path):
    ftyp = _box(b"ftyp", b"XAVC\x00\x00\x00\x00XAVCmp42")
    # 64-bit mdat header declaring 3 GiB, but file only has 1 KiB of data
    declared_size = 3 * 1024 * 1024 * 1024
    mdat_hdr = struct.pack(">I4sQ", 1, b"mdat", declared_size)
    truncated = tmp_path / "C1525.MP4"
    truncated.write_bytes(ftyp + mdat_hdr + b"\x00" * 1024)

    res = check_media_integrity(truncated)
    assert res.complete is False
    assert "truncated 'mdat' box" in (res.reason or "")
    assert res.expected_bytes == len(ftyp) + declared_size
    assert res.missing_bytes == declared_size - (16 + 1024)


def test_jpeg_exif_parser_both_endianness_and_eoi_check(tmp_path):
    for endian, name in [("<", "le.JPG"), (">", "be.JPG")]:
        jpg = tmp_path / name
        jpg.write_bytes(_make_jpeg_with_exif(b"2026:12:06 12:04:33", endian=endian))
        ok, reason = check_jpeg_complete(jpg)
        assert ok is True and reason is None
        assert read_jpeg_capture_datetime(jpg) == datetime(2026, 12, 6, 12, 4, 33)

    partial = tmp_path / "partial.JPG"
    partial.write_bytes(_make_jpeg_with_exif(b"2026:12:06 12:04:33")[:-2])
    res = check_media_integrity(partial)
    assert res.complete is False
    assert "EOI" in (res.reason or "")
