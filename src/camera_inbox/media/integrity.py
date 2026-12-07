from __future__ import annotations

from pathlib import Path

from ..models import IntegrityResult
from .jpeg_exif import check_jpeg_complete
from .mp4_boxes import Mp4Structure, inspect_mp4_structure


MP4_EXTENSIONS = {".mp4", ".mov", ".m4v"}
JPEG_EXTENSIONS = {".jpg", ".jpeg"}


def _fmt_mib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def check_media_integrity(
    path: Path, *, mp4_structure: Mp4Structure | None = None
) -> IntegrityResult:
    """Fast O(1) structural integrity gate to catch active/interrupted FTP uploads."""
    try:
        actual_size = path.stat().st_size
    except OSError as error:
        return IntegrityResult(complete=False, reason=f"unreadable file: {error}", actual_bytes=0)

    if actual_size == 0:
        return IntegrityResult(complete=False, reason="empty file (0 bytes)", actual_bytes=0)

    suffix = path.suffix.lower()
    if suffix in MP4_EXTENSIONS:
        info = mp4_structure or inspect_mp4_structure(path)
        if info.truncated_box is not None:
            box = info.truncated_box
            kind = box.kind.decode("ascii", errors="replace")
            expected = box.end
            missing = max(0, expected - info.file_size)
            return IntegrityResult(
                complete=False,
                reason=(
                    f"incomplete MP4 transfer: truncated '{kind}' box "
                    f"(received {_fmt_mib(info.file_size)} / expected >= {_fmt_mib(expected)}, "
                    f"missing {_fmt_mib(missing)})"
                ),
                expected_bytes=expected,
                actual_bytes=info.file_size,
            )
        if not info.has_ftyp:
            return IntegrityResult(
                complete=False,
                reason="incomplete or invalid MP4: missing ftyp header",
                actual_bytes=info.file_size,
            )
        if not info.has_moov:
            return IntegrityResult(
                complete=False,
                reason="incomplete MP4 transfer: missing moov atom",
                actual_bytes=info.file_size,
            )
        if info.trailing_garbage:
            return IntegrityResult(
                complete=False,
                reason="incomplete MP4 transfer: truncated trailing box header",
                actual_bytes=info.file_size,
            )
        return IntegrityResult(complete=True, actual_bytes=info.file_size)

    if suffix in JPEG_EXTENSIONS:
        ok, reason = check_jpeg_complete(path)
        return IntegrityResult(complete=ok, reason=reason, actual_bytes=actual_size)

    return IntegrityResult(complete=True, actual_bytes=actual_size)
