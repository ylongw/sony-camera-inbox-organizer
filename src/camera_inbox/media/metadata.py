from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import datetime
from pathlib import Path

from ..models import MediaProbe
from .dedup import files_are_identical, sha256
from .exiftool import ExifToolPool
from .jpeg_exif import read_jpeg_capture_datetime
from .mp4_boxes import Mp4Structure, inspect_mp4_structure, read_mvhd_creation_datetime
from .sony import SonyClipMetadata


LOG = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {
    ".arw",
    ".avi",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".m4v",
    ".mov",
    ".mp4",
    ".mts",
    ".png",
}
DATE_TAGS = ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate")
DATE_RE = re.compile(
    r"^(?P<year>\d{4}):(?P<month>\d{2}):(?P<day>\d{2})[ T]"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
)


def parse_exif_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    match = DATE_RE.match(value)
    if not match:
        return None
    try:
        return datetime(**{key: int(item) for key, item in match.groupdict().items()})
    except ValueError:
        return None


def parse_iso_wall_datetime(value: str) -> datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized).replace(tzinfo=None)
    except ValueError:
        return None


def read_media_metadata(
    exiftool: Path | ExifToolPool, path: Path
) -> dict[str, object]:
    """Read media metadata using persistent ExifToolPool (fast) or one-shot subprocess."""
    args = [
        "-FileType",
        "-DateTimeOriginal",
        "-CreateDate",
        "-MediaCreateDate",
        "-TrackCreateDate",
        "-Error",
        "-Warning",
        str(path),
    ]
    if isinstance(exiftool, ExifToolPool):
        payload = exiftool.execute_json(args, timeout=30.0)
    else:
        result = subprocess.run(
            [
                str(exiftool),
                "-j",
                "-api",
                "QuickTimeUTC=1",
                "-api",
                "LargeFileSupport=1",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        payload = json.loads(result.stdout)
    if not isinstance(payload, list) or len(payload) != 1:
        raise ValueError("ExifTool returned an unexpected response")
    metadata = payload[0]
    if metadata.get("Error"):
        raise ValueError(str(metadata["Error"]))
    if not metadata.get("FileType"):
        raise ValueError("file type could not be detected")
    return metadata


def media_capture_datetime(metadata: dict[str, object], source: Path) -> datetime:
    for tag in DATE_TAGS:
        captured_at = parse_exif_datetime(metadata.get(tag))
        if captured_at is not None:
            return captured_at
    warning = metadata.get("Warning")
    if warning:
        raise ValueError(
            f"no usable capture date in media metadata: {source.name} ({warning})"
        )
    raise ValueError(f"no usable capture date in media metadata: {source.name}")


def probe_media_fast(
    path: Path,
    exiftool: Path | ExifToolPool,
    *,
    sony_clip: SonyClipMetadata | None = None,
    mp4_structure: Mp4Structure | None = None,
) -> MediaProbe:
    """Zero-subprocess fast path for Sony MP4, generic MP4/MOV, and JPEG; ExifTool fallback for others."""
    suffix = path.suffix.lower()

    # Fast path 1: Sony NonRealTimeMeta CreationDate (~0ms, already parsed!)
    if sony_clip is not None and sony_clip.creation_date:
        captured = parse_iso_wall_datetime(sony_clip.creation_date)
        if captured is not None:
            return MediaProbe(
                file_type=suffix.lstrip(".").upper() or "MP4",
                captured_at=captured,
                source="sony_xml",
            )

    # Fast path 2: Generic MP4/MOV/M4V moov/mvhd creation_time (~0.3ms)
    if suffix in {".mp4", ".mov", ".m4v"}:
        info = mp4_structure or inspect_mp4_structure(path)
        if info.is_complete:
            captured = read_mvhd_creation_datetime(path, structure=info)
            if captured is not None:
                return MediaProbe(
                    file_type=suffix.lstrip(".").upper(),
                    captured_at=captured,
                    source="mp4_mvhd",
                )

    # Fast path 3: JPEG APP1 EXIF (~0.2ms)
    if suffix in {".jpg", ".jpeg"}:
        captured = read_jpeg_capture_datetime(path)
        if captured is not None:
            return MediaProbe(
                file_type="JPEG",
                captured_at=captured,
                source="jpeg_exif",
            )

    # Fallback: Persistent ExifToolPool (with LargeFileSupport=1 + QuickTimeUTC=1)
    metadata = read_media_metadata(exiftool, path)
    captured = media_capture_datetime(metadata, path)
    warning = str(metadata["Warning"]) if metadata.get("Warning") else None
    return MediaProbe(
        file_type=str(metadata.get("FileType") or suffix.lstrip(".").upper()),
        captured_at=captured,
        source="exiftool",
        warning=warning,
    )


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(1, 10_000):
        candidate = path.with_name(f"{path.stem}_{index:02d}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"unable to allocate a unique name for {path}")


def regular_destination(root: Path, captured_at: datetime, suffix: str) -> Path:
    return root / f"{captured_at:%Y-%m-%d_%H-%M-%S}{suffix}"


def duplicate_destination(root: Path, source: Path, captured_at: datetime) -> Path:
    directory = root / captured_at.strftime("%Y/%m/%d")
    candidate = directory / f"{captured_at:%Y-%m-%d_%H-%M-%S}--duplicate--{source.name}"
    return unique_path(candidate)


__all__ = [
    "DATE_TAGS",
    "SUPPORTED_EXTENSIONS",
    "duplicate_destination",
    "files_are_identical",
    "media_capture_datetime",
    "parse_exif_datetime",
    "parse_iso_wall_datetime",
    "probe_media_fast",
    "read_media_metadata",
    "regular_destination",
    "sha256",
    "unique_path",
]
