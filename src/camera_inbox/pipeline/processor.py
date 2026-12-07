from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path

from ..config import AppConfig
from ..livephoto.converter import create_live_photo_pairs
from ..livephoto.hwaccel import ProcessRegistry
from ..livephoto.mov_metadata import MovMetadataError
from ..media.dedup import files_are_identical
from ..media.exiftool import ExifToolError, ExifToolPool
from ..media.metadata import (
    duplicate_destination,
    parse_iso_wall_datetime,
    probe_media_fast,
    regular_destination,
    unique_path,
)
from ..media.mp4_boxes import inspect_mp4_structure
from ..media.sony import SonyClipMetadata, parse_sony_clip
from ..models import (
    FailureKind,
    HardwareAccelStatus,
    IntegrityResult,
    StageTimings,
)
from ..state import StateStore
from .hooks import notify_failure, run_after_publish_hook
from .retention import retain_original, safe_move


LOG = logging.getLogger(__name__)
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}


def capture_datetime(value: str, source: Path) -> datetime:
    parsed = parse_iso_wall_datetime(value)
    if parsed is not None:
        return parsed
    if value:
        LOG.warning("invalid Sony CreationDate %r in %s", value, source)
    return datetime.fromtimestamp(source.stat().st_mtime)


def _dated_directory(config: AppConfig, captured_at: datetime) -> Path:
    destination = config.paths.output
    if config.organization.sort_by_capture_date:
        relative = Path(captured_at.strftime(config.organization.date_pattern))
        if relative.is_absolute() or ".." in relative.parts:
            raise RuntimeError("organization.date_pattern produced an unsafe path")
        destination = destination / relative
    return destination


def _classify_error(error: Exception) -> FailureKind:
    if isinstance(error, (ValueError, ExifToolError)):
        return FailureKind.METADATA_ERROR
    if isinstance(error, MovMetadataError):
        return FailureKind.VALIDATION_ERROR
    if isinstance(error, OSError):
        return FailureKind.IO_ERROR
    text = str(error).lower()
    if "validation failed" in text or "forbidden private metadata" in text:
        return FailureKind.VALIDATION_ERROR
    if "command failed" in text or "ffmpeg" in text or "timed out" in text:
        return FailureKind.TRANSCODE_ERROR
    return FailureKind.UNKNOWN


class MediaProcessor:
    """Processes one inbox file end-to-end with stage timing, atomic publish, and failure classification."""

    def __init__(
        self,
        state_store: StateStore,
        *,
        ffmpeg: Path,
        exiftool: Path | ExifToolPool,
        registry: ProcessRegistry | None = None,
    ) -> None:
        self.state_store = state_store
        self.ffmpeg = ffmpeg
        self.exiftool = exiftool
        self.registry = registry
        self._publish_lock = threading.Lock()
        self._live_photo_lock = threading.Lock()

    def process(
        self,
        source: Path,
        item_fingerprint: str,
        size_bytes: int,
        config: AppConfig,
        *,
        hw_status: HardwareAccelStatus | None = None,
        integrity_failure: IntegrityResult | None = None,
    ) -> tuple[str, str | None]:
        started = time.monotonic()
        timings = StageTimings()
        job_id = self.state_store.start(item_fingerprint, source, file_size=size_bytes)

        if integrity_failure is not None and not integrity_failure.complete:
            reason = integrity_failure.reason or f"incomplete media transfer: {source.name}"
            LOG.error("incomplete media transfer for %s: %s", source, reason)
            self.state_store.finish(
                job_id,
                "failed",
                error=reason,
                failure_kind=FailureKind.INCOMPLETE_TRANSFER,
                elapsed_seconds=time.monotonic() - started,
            )
            notify_failure(
                config,
                source=source,
                size_bytes=size_bytes,
                failure_kind=FailureKind.INCOMPLETE_TRANSFER,
                error=reason,
                job_id=job_id,
            )
            return "failed", f"{source.name}: {reason}"

        try:
            suffix = source.suffix.lower()
            t_probe = time.monotonic()
            mp4_structure = inspect_mp4_structure(source) if suffix in VIDEO_EXTENSIONS else None
            clip: SonyClipMetadata | None = None
            if suffix in VIDEO_EXTENSIONS:
                clip = parse_sony_clip(source, structure=mp4_structure)
            timings.record("sony_probe", time.monotonic() - t_probe)

            if clip is not None and clip.marks and config.live_photo.enabled:
                with self._live_photo_lock:
                    self._process_live_photo(
                        job_id, source, clip, config, started, timings, hw_status=hw_status
                    )
                return "succeeded", None

            if not config.organization.organize_regular_media:
                self.state_store.finish(
                    job_id,
                    "deferred",
                    job_kind="deferred",
                    message="Regular media organization is disabled",
                    stage_timings=timings.to_dict(),
                    elapsed_seconds=time.monotonic() - started,
                )
                return "deferred", None

            status = self._process_regular(
                job_id,
                source,
                config,
                started,
                timings,
                sony_clip=clip,
                mp4_structure=mp4_structure,
            )
            return status, None

        except Exception as error:
            failure_kind = _classify_error(error)
            LOG.exception("failed to process %s (%s)", source, failure_kind)
            self.state_store.finish(
                job_id,
                "failed",
                error=str(error),
                failure_kind=failure_kind,
                stage_timings=timings.to_dict(),
                elapsed_seconds=time.monotonic() - started,
            )
            notify_failure(
                config,
                source=source,
                size_bytes=size_bytes,
                failure_kind=failure_kind,
                error=str(error),
                job_id=job_id,
            )
            return "failed", f"{source.name}: {error}"

    def _process_live_photo(
        self,
        job_id: int,
        source: Path,
        clip: SonyClipMetadata,
        config: AppConfig,
        started: float,
        timings: StageTimings,
        *,
        hw_status: HardwareAccelStatus | None,
    ) -> None:
        captured_at = capture_datetime(clip.creation_date, source)
        destination = _dated_directory(config, captured_at)
        pairs = create_live_photo_pairs(
            source,
            destination,
            captured_at,
            clip,
            config.live_photo,
            self.ffmpeg,
            self.exiftool,
            config.paths.staging,
            hw_status=hw_status,
            registry=self.registry,
            timings=timings,
        )
        retained_path = None
        if config.originals.action == "archive":
            t_ret = time.monotonic()
            retained_path = str(retain_original(source, config.paths.retention, captured_at))
            timings.record("retain", time.monotonic() - t_ret)
        outputs = [str(path) for pair in pairs for path in (pair.image, pair.video)]
        hook_error = run_after_publish_hook(config, "live_photo", source, destination, outputs)
        self.state_store.finish(
            job_id,
            "succeeded",
            marks=len(pairs),
            outputs=outputs,
            retained_path=retained_path,
            message=hook_error,
            job_kind="live_photo",
            stage_timings=timings.to_dict(),
            elapsed_seconds=time.monotonic() - started,
        )

    def _process_regular(
        self,
        job_id: int,
        source: Path,
        config: AppConfig,
        started: float,
        timings: StageTimings,
        *,
        sony_clip: SonyClipMetadata | None,
        mp4_structure,
    ) -> str:
        t_meta = time.monotonic()
        probe = probe_media_fast(
            source,
            self.exiftool,
            sony_clip=sony_clip,
            mp4_structure=mp4_structure,
        )
        timings.record(f"meta_{probe.source}", time.monotonic() - t_meta)

        captured_at = probe.captured_at
        destination = _dated_directory(config, captured_at)
        destination.mkdir(mode=0o770, parents=True, exist_ok=True)
        base_target = regular_destination(destination, captured_at, source.suffix)

        t_pub = time.monotonic()
        with self._publish_lock:
            if base_target.exists() and files_are_identical(source, base_target):
                duplicate = duplicate_destination(config.paths.duplicates, source, captured_at)
                safe_move(source, duplicate)
                timings.record("publish", time.monotonic() - t_pub)
                self.state_store.finish(
                    job_id,
                    "duplicate",
                    outputs=[str(base_target)],
                    retained_path=str(duplicate),
                    message="Duplicate moved outside the output library",
                    job_kind="regular",
                    stage_timings=timings.to_dict(),
                    elapsed_seconds=time.monotonic() - started,
                )
                return "duplicate"
            target = unique_path(base_target)
            safe_move(source, target)
        timings.record("publish", time.monotonic() - t_pub)

        hook_error = run_after_publish_hook(config, "regular", source, destination, [str(target)])
        self.state_store.finish(
            job_id,
            "succeeded",
            outputs=[str(target)],
            message=hook_error,
            job_kind="regular",
            stage_timings=timings.to_dict(),
            elapsed_seconds=time.monotonic() - started,
        )
        return "succeeded"
