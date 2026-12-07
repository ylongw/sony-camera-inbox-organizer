from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..config import LivePhotoConfig
from ..media.exiftool import ExifToolPool
from ..media.sony import SonyClipMetadata, SonyShotMark
from ..models import HardwareAccelStatus, StageTimings
from .hwaccel import ProcessRegistry
from .maker_note import build_apple_maker_note
from .mov_metadata import add_live_photo_metadata, validate_live_photo_movie


LOG = logging.getLogger(__name__)
FORBIDDEN_IMAGE_TAGS = (
    "GPSPosition",
    "ThumbnailImage",
    "ImageCaptureRequestID",
    "PhotoIdentifier",
)


@dataclass(frozen=True)
class LivePhotoPair:
    image: Path
    video: Path
    mark: SonyShotMark
    content_identifier: str


def _run(
    command: list[str],
    timeout: int = 600,
    registry: ProcessRegistry | None = None,
) -> None:
    if registry is not None:
        result = registry.run(command, timeout=timeout)
    else:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"command failed ({result.returncode}): {detail}")


def _pair_stem(destination: Path, base: str, index: int, reserved: set[str] | None = None) -> str:
    taken = reserved if reserved is not None else set()
    stem = f"{base}_SM{index:02d}"
    if (
        stem not in taken
        and not (destination / f"{stem}.JPG").exists()
        and not (destination / f"{stem}.MOV").exists()
    ):
        taken.add(stem)
        return stem
    for collision in range(1, 10_000):
        candidate = f"{stem}_{collision:02d}"
        if (
            candidate not in taken
            and not (destination / f"{candidate}.JPG").exists()
            and not (destination / f"{candidate}.MOV").exists()
        ):
            taken.add(candidate)
            return candidate
    raise RuntimeError(f"unable to allocate Live Photo name for {stem}")


def _write_image_metadata(
    image: Path,
    identifier: str,
    captured_at: datetime,
    exiftool: Path | ExifToolPool,
    staging: Path,
) -> None:
    maker_note = staging / f".{image.stem}.makernote"
    maker_note.write_bytes(build_apple_maker_note(identifier))
    timestamp = captured_at.strftime("%Y:%m:%d %H:%M:%S")
    args = [
        "-overwrite_original",
        "-all=",
        "-Make=Apple",
        "-Orientation#=1",
        f"-DateTimeOriginal={timestamp}",
        f"-CreateDate={timestamp}",
        f"-ModifyDate={timestamp}",
        f"-MakerNotes<={maker_note}",
        str(image),
    ]
    try:
        if isinstance(exiftool, ExifToolPool):
            exiftool.execute_checked(args, timeout=60.0)
        else:
            _run([str(exiftool), *args], 60)
    finally:
        if maker_note.exists():
            maker_note.unlink()


def _validate_pair_tags_batched(
    exiftool: Path | ExifToolPool,
    image: Path,
    video: Path,
    identifier: str,
) -> None:
    """Validate all required & forbidden tags on both JPG and MOV in ONE ExifTool call (~3ms)."""
    args = [
        "-MediaGroupUUID",
        "-ContentIdentifier",
        "-LivePhotoVideoIndex",
        "-GPSPosition",
        "-ThumbnailImage",
        "-ImageCaptureRequestID",
        "-PhotoIdentifier",
        str(image),
        str(video),
    ]
    if isinstance(exiftool, ExifToolPool):
        payload = exiftool.execute_json(args, timeout=30.0)
    else:
        res = subprocess.run(
            [str(exiftool), "-j", "-api", "LargeFileSupport=1", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        payload = json.loads(res.stdout)

    if len(payload) != 2:
        raise RuntimeError(f"ExifTool validation returned {len(payload)} entries instead of 2")

    img_meta, vid_meta = payload[0], payload[1]
    img_id = str(img_meta.get("MediaGroupUUID") or img_meta.get("ContentIdentifier") or "").strip()
    if img_id != identifier:
        raise RuntimeError(f"image content identifier validation failed: {image}")
    if not img_meta.get("LivePhotoVideoIndex"):
        raise RuntimeError(f"image LivePhotoVideoIndex validation failed: {image}")
    for forbidden in FORBIDDEN_IMAGE_TAGS:
        if img_meta.get(forbidden):
            raise RuntimeError(f"image contains forbidden private metadata {forbidden}: {image}")

    vid_id = str(vid_meta.get("ContentIdentifier") or "").strip()
    if vid_id != identifier:
        raise RuntimeError(f"video content identifier validation failed: {video}")


def _build_cover_cmd(
    ffmpeg: Path,
    source: Path,
    image: Path,
    *,
    mark_seconds: float,
) -> list[str]:
    return [
        "nice",
        "-n",
        "10",
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{mark_seconds:.6f}",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(image),
    ]


def _build_vaapi_single_pass_cmd(
    ffmpeg: Path,
    source: Path,
    encoded_video: Path,
    image: Path,
    *,
    start: float,
    length: float,
    cover_offset: float,
    profile: LivePhotoConfig,
    identifier: str,
    creation_date: str,
    vaapi_device: str,
) -> list[str]:
    """Single-pass GPU decode -> hardware scale/H.264 encode + 1-frame 4K cover JPEG extraction."""
    qp = max(14, min(36, profile.crf + 2))
    safe_offset = max(0.0, min(cover_offset, max(0.0, length - 0.1)))
    filter_complex = (
        f"[0:v:0]split=2[v0][v1];"
        f"[v0]scale_vaapi=w=-2:h={profile.height}:format=nv12,fps={profile.fps}[vout];"
        f"[v1]trim=start={safe_offset:.4f},setpts=PTS-STARTPTS,trim=end_frame=1,hwdownload,format=nv12[cov]"
    )
    return [
        "nice",
        "-n",
        "10",
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-hwaccel",
        "vaapi",
        "-hwaccel_device",
        vaapi_device,
        "-hwaccel_output_format",
        "vaapi",
        "-ss",
        f"{start:.6f}",
        "-i",
        str(source),
        "-t",
        f"{length:.6f}",
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "0:a:0?",
        "-c:v",
        "h264_vaapi",
        "-qp",
        str(qp),
        "-profile:v",
        "high",
        "-level:v",
        "42",
        "-tag:v",
        "avc1",
        "-c:a",
        "aac",
        "-b:a",
        profile.audio_bitrate,
        "-movflags",
        "+faststart+use_metadata_tags",
        "-movie_timescale",
        "600",
        "-video_track_timescale",
        "600",
        "-map_metadata",
        "-1",
        "-brand",
        "qt  ",
        "-metadata",
        f"com.apple.quicktime.content.identifier={identifier}",
        "-metadata",
        "com.apple.quicktime.live-photo.auto=1",
        "-metadata",
        f"creation_time={creation_date}",
        "-metadata:s:v:0",
        "handler_name=Core Media Video",
        "-metadata:s:a:0",
        "handler_name=Core Media Audio",
        str(encoded_video),
        "-map",
        "[cov]",
        "-frames:v",
        "1",
        "-q:v",
        "2",
        "-update",
        "1",
        str(image),
    ]


def _build_software_video_cmd(
    ffmpeg: Path,
    source: Path,
    encoded_video: Path,
    *,
    start: float,
    length: float,
    profile: LivePhotoConfig,
    identifier: str,
    creation_date: str,
) -> list[str]:
    return [
        "nice",
        "-n",
        "10",
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start:.6f}",
        "-i",
        str(source),
        "-t",
        f"{length:.6f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        f"scale=-2:{profile.height}:flags=bicubic,fps={profile.fps},format=yuv420p",
        "-c:v",
        "libx264",
        "-threads",
        str(profile.video_threads),
        "-preset",
        profile.preset,
        "-crf",
        str(profile.crf),
        "-profile:v",
        "high",
        "-level:v",
        "4.2",
        "-tag:v",
        "avc1",
        "-c:a",
        "aac",
        "-b:a",
        profile.audio_bitrate,
        "-movflags",
        "+faststart+use_metadata_tags",
        "-movie_timescale",
        "600",
        "-video_track_timescale",
        "600",
        "-map_metadata",
        "-1",
        "-brand",
        "qt  ",
        "-metadata",
        f"com.apple.quicktime.content.identifier={identifier}",
        "-metadata",
        "com.apple.quicktime.live-photo.auto=1",
        "-metadata",
        f"creation_time={creation_date}",
        "-metadata:s:v:0",
        "handler_name=Core Media Video",
        "-metadata:s:a:0",
        "handler_name=Core Media Audio",
        str(encoded_video),
    ]


def _publish_staged_pairs(staged: list[tuple[Path, Path, Path, Path]]) -> None:
    """Publish all pairs atomically; roll back already-moved pairs on any failure."""
    published: list[tuple[Path, Path]] = []
    try:
        for image, video, final_image, final_video in staged:
            os.replace(video, final_video)
            published.append((final_video, video))
            os.replace(image, final_image)
            published.append((final_image, image))
    except Exception:
        for dest, orig in reversed(published):
            try:
                if dest.exists():
                    os.replace(dest, orig)
            except OSError:
                pass
        raise


def _convert_single_mark(
    *,
    source: Path,
    source_size: int,
    destination: Path,
    staging: Path,
    stem: str,
    mark: SonyShotMark,
    captured_at: datetime,
    clip: SonyClipMetadata,
    profile: LivePhotoConfig,
    ffmpeg: Path,
    exiftool: Path | ExifToolPool,
    hw_status: HardwareAccelStatus | None,
    registry: ProcessRegistry | None,
) -> tuple[tuple[Path, Path, Path, Path], LivePhotoPair, dict[str, float]]:
    image = staging / f"{stem}.JPG"
    video = staging / f"{stem}.MOV"
    encoded_video = staging / f"{stem}.encoded.MOV"
    final_image = destination / image.name
    final_video = destination / video.name

    identifier = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            "sony-camera-inbox-livephoto:v1:"
            f"{source.name}:{source_size}:{captured_at.isoformat()}:{mark.frame}",
        )
    ).upper()

    start = max(
        0.0,
        min(
            mark.elapsed_seconds - profile.duration_seconds / 2,
            clip.duration_seconds - profile.duration_seconds,
        ),
    )
    length = min(profile.duration_seconds, clip.duration_seconds - start)
    if length <= 0:
        raise RuntimeError(f"Shot Mark is outside the video duration: {mark.label}")

    metrics: dict[str, float] = {}
    creation_date = clip.creation_date or captured_at.isoformat()

    # 1. Produce full-res cover JPEG + 3s motion MOV
    t0 = time.monotonic()
    use_vaapi = hw_status is not None and hw_status.active == "vaapi" and bool(hw_status.device)
    vaapi_succeeded = False
    if use_vaapi:
        assert hw_status is not None and hw_status.device is not None
        vaapi_cmd = _build_vaapi_single_pass_cmd(
            ffmpeg,
            source,
            encoded_video,
            image,
            start=start,
            length=length,
            cover_offset=mark.elapsed_seconds - start,
            profile=profile,
            identifier=identifier,
            creation_date=creation_date,
            vaapi_device=hw_status.device,
        )
        try:
            _run(vaapi_cmd, 600, registry=registry)
            if not image.exists() or image.stat().st_size == 0:
                _run(_build_cover_cmd(ffmpeg, source, image, mark_seconds=mark.elapsed_seconds), 600, registry=registry)
            vaapi_succeeded = True
        except RuntimeError as vaapi_error:
            LOG.warning(
                "VAAPI single-pass failed for %s (%s); transparently falling back to libx264: %s",
                source.name,
                mark.label,
                vaapi_error,
            )
            for leftover in (encoded_video, image):
                if leftover.exists():
                    leftover.unlink()

    if not vaapi_succeeded:
        _run(_build_cover_cmd(ffmpeg, source, image, mark_seconds=mark.elapsed_seconds), 600, registry=registry)
        sw_cmd = _build_software_video_cmd(
            ffmpeg,
            source,
            encoded_video,
            start=start,
            length=length,
            profile=profile,
            identifier=identifier,
            creation_date=creation_date,
        )
        _run(sw_cmd, 600, registry=registry)
    metrics["transcode_ms"] = (time.monotonic() - t0) * 1000.0

    # 2. Write Apple MakerNote via persistent ExifTool
    t0 = time.monotonic()
    _write_image_metadata(image, identifier, captured_at, exiftool, staging)
    metrics["exif_write_ms"] = (time.monotonic() - t0) * 1000.0

    # 3. Inject Apple still-image-time mebx track
    t0 = time.monotonic()
    add_live_photo_metadata(encoded_video, video, identifier, length / 2)
    encoded_video.unlink()
    metrics["inject_ms"] = (time.monotonic() - t0) * 1000.0

    # 4. Validate tags (single batched ExifTool call) + MOV box tree + demux/decode integrity
    t0 = time.monotonic()
    _validate_pair_tags_batched(exiftool, image, video, identifier)
    validate_live_photo_movie(video, identifier, length / 2)
    verify_cmd = [
        str(ffmpeg),
        "-v",
        "error",
        "-xerror",
        "-i",
        str(video),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
    ]
    if not profile.strict_decode_verify:
        verify_cmd.extend(["-c", "copy"])
    verify_cmd.extend(["-f", "null", "-"])
    _run(verify_cmd, 120, registry=registry)
    metrics["verify_ms"] = (time.monotonic() - t0) * 1000.0

    os.chmod(image, 0o660)
    os.chmod(video, 0o660)
    return (
        (image, video, final_image, final_video),
        LivePhotoPair(final_image, final_video, mark, identifier),
        metrics,
    )


def create_live_photo_pairs(
    source: Path,
    destination: Path,
    captured_at: datetime,
    clip: SonyClipMetadata,
    profile: LivePhotoConfig,
    ffmpeg: Path,
    exiftool: Path | ExifToolPool,
    staging_root: Path,
    *,
    hw_status: HardwareAccelStatus | None = None,
    registry: ProcessRegistry | None = None,
    timings: StageTimings | None = None,
) -> tuple[LivePhotoPair, ...]:
    destination.mkdir(mode=0o770, parents=True, exist_ok=True)
    staging_root.mkdir(mode=0o770, parents=True, exist_ok=True)
    if destination.stat().st_dev != staging_root.stat().st_dev:
        raise RuntimeError("staging and output must be on the same filesystem")

    base = captured_at.strftime("%Y-%m-%d_%H-%M-%S")
    source_size = source.stat().st_size
    reserved: set[str] = set()
    plan = [
        (index, mark, _pair_stem(destination, base, index, reserved))
        for index, mark in enumerate(clip.marks, 1)
    ]

    max_workers = max(1, min(profile.max_parallel_marks, len(plan)))
    with tempfile.TemporaryDirectory(prefix="shotmark-", dir=staging_root) as temporary:
        staging = Path(temporary)
        t_all = time.monotonic()
        results: list[tuple[int, tuple[Path, Path, Path, Path], LivePhotoPair, dict[str, float]]] = []

        if max_workers == 1:
            for index, mark, stem in plan:
                staged_item, pair, m = _convert_single_mark(
                    source=source,
                    source_size=source_size,
                    destination=destination,
                    staging=staging,
                    stem=stem,
                    mark=mark,
                    captured_at=captured_at,
                    clip=clip,
                    profile=profile,
                    ffmpeg=ffmpeg,
                    exiftool=exiftool,
                    hw_status=hw_status,
                    registry=registry,
                )
                results.append((index, staged_item, pair, m))
        else:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers, thread_name_prefix="livephoto-mark"
            ) as executor:
                future_map = {
                    executor.submit(
                        _convert_single_mark,
                        source=source,
                        source_size=source_size,
                        destination=destination,
                        staging=staging,
                        stem=stem,
                        mark=mark,
                        captured_at=captured_at,
                        clip=clip,
                        profile=profile,
                        ffmpeg=ffmpeg,
                        exiftool=exiftool,
                        hw_status=hw_status,
                        registry=registry,
                    ): index
                    for index, mark, stem in plan
                }
                for future in concurrent.futures.as_completed(future_map):
                    index = future_map[future]
                    staged_item, pair, m = future.result()
                    results.append((index, staged_item, pair, m))

        results.sort(key=lambda item: item[0])
        if timings is not None:
            timings.record("livephoto_wall", time.monotonic() - t_all)
            for key in ("transcode_ms", "exif_write_ms", "inject_ms", "verify_ms"):
                total_ms = sum(item[3].get(key, 0.0) for item in results)
                timings.values_ms[f"sum_{key}"] = round(total_ms, 2)

        staged = [item[1] for item in results]
        output = [item[2] for item in results]

        t_pub = time.monotonic()
        _publish_staged_pairs(staged)
        if timings is not None:
            timings.record("publish", time.monotonic() - t_pub)

    return tuple(output)
