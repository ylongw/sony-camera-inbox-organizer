from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


QUICKTIME_EPOCH_OFFSET = 2_082_844_800
MAX_MOOV_READ_BYTES = 32 * 1024 * 1024
MAX_METADATA_BOX_READ_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class TopBox:
    kind: bytes
    offset: int
    size: int
    header_size: int
    is_64bit: bool
    truncated: bool

    @property
    def payload_offset(self) -> int:
        return self.offset + self.header_size

    @property
    def end(self) -> int:
        return self.offset + self.size


@dataclass(frozen=True)
class Mp4Structure:
    file_size: int
    boxes: tuple[TopBox, ...]
    has_ftyp: bool
    has_moov: bool
    truncated_box: TopBox | None
    trailing_garbage: bool

    @property
    def is_complete(self) -> bool:
        return (
            self.has_ftyp
            and self.has_moov
            and self.truncated_box is None
            and not self.trailing_garbage
        )

    @property
    def expected_bytes(self) -> int | None:
        if self.truncated_box is not None:
            return self.truncated_box.end
        return None


def inspect_mp4_structure(path: Path) -> Mp4Structure:
    """Scan top-level ISO BMFF / QuickTime boxes without reading mdat payloads."""
    boxes: list[TopBox] = []
    truncated_box: TopBox | None = None
    trailing_garbage = False
    has_ftyp = False
    has_moov = False

    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        file_size = stream.tell()
        offset = 0
        while offset < file_size:
            if offset + 8 > file_size:
                trailing_garbage = True
                break
            stream.seek(offset)
            header = stream.read(8)
            raw_size, kind = struct.unpack(">I4s", header)
            header_size = 8
            is_64bit = False
            if raw_size == 1:
                if offset + 16 > file_size:
                    trailing_garbage = True
                    break
                ext = stream.read(8)
                size = struct.unpack(">Q", ext)[0]
                header_size = 16
                is_64bit = True
            elif raw_size == 0:
                size = file_size - offset
            else:
                size = raw_size

            if size < header_size:
                trailing_garbage = True
                break

            is_truncated = offset + size > file_size
            box = TopBox(
                kind=kind,
                offset=offset,
                size=size,
                header_size=header_size,
                is_64bit=is_64bit,
                truncated=is_truncated,
            )
            boxes.append(box)
            if kind == b"ftyp" and not is_truncated:
                has_ftyp = True
            elif kind == b"moov" and not is_truncated:
                has_moov = True

            if is_truncated:
                truncated_box = box
                break
            offset += size

    return Mp4Structure(
        file_size=file_size,
        boxes=tuple(boxes),
        has_ftyp=has_ftyp,
        has_moov=has_moov,
        truncated_box=truncated_box,
        trailing_garbage=trailing_garbage,
    )


def read_mvhd_creation_datetime(
    path: Path, structure: Mp4Structure | None = None
) -> datetime | None:
    """Extract QuickTime/MP4 creation time from moov/mvhd in local wall-clock time.

    Matches ExifTool's `-api QuickTimeUTC=1` behavior (UTC mvhd timestamp converted
    into the process timezone, e.g. Asia/Shanghai).
    """
    info = structure or inspect_mp4_structure(path)
    moov = next((b for b in info.boxes if b.kind == b"moov" and not b.truncated), None)
    if moov is None or moov.size > MAX_MOOV_READ_BYTES:
        return None

    with path.open("rb") as stream:
        stream.seek(moov.payload_offset)
        payload = stream.read(moov.size - moov.header_size)

    offset = 0
    end = len(payload)
    while offset + 8 <= end:
        raw_size, kind = struct.unpack_from(">I4s", payload, offset)
        hdr = 8
        if raw_size == 1:
            if offset + 16 > end:
                break
            size = struct.unpack_from(">Q", payload, offset + 8)[0]
            hdr = 16
        elif raw_size == 0:
            size = end - offset
        else:
            size = raw_size
        if size < hdr or offset + size > end:
            break
        if kind == b"mvhd":
            body_off = offset + hdr
            if body_off + 20 > offset + size:
                return None
            version = payload[body_off]
            if version == 0:
                qt_time = struct.unpack_from(">I", payload, body_off + 4)[0]
            elif version == 1:
                if body_off + 28 > offset + size:
                    return None
                qt_time = struct.unpack_from(">Q", payload, body_off + 4)[0]
            else:
                return None
            if qt_time <= QUICKTIME_EPOCH_OFFSET:
                return None
            unix_ts = qt_time - QUICKTIME_EPOCH_OFFSET
            try:
                dt = datetime.fromtimestamp(unix_ts)
            except (OSError, OverflowError, ValueError):
                return None
            if dt.year < 1990 or dt.year > 2100:
                return None
            return dt
        offset += size
    return None
