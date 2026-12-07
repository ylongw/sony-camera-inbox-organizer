from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path


class JobStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DUPLICATE = "duplicate"
    DEFERRED = "deferred"
    QUARANTINED = "quarantined"


class FailureKind(StrEnum):
    NONE = ""
    INCOMPLETE_TRANSFER = "incomplete_transfer"
    METADATA_ERROR = "metadata_error"
    TRANSCODE_ERROR = "transcode_error"
    VALIDATION_ERROR = "validation_error"
    IO_ERROR = "io_error"
    DISK_FULL = "disk_full"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class IntegrityResult:
    complete: bool
    reason: str | None = None
    expected_bytes: int | None = None
    actual_bytes: int = 0

    @property
    def missing_bytes(self) -> int:
        if self.expected_bytes is None:
            return 0
        return max(0, self.expected_bytes - self.actual_bytes)


@dataclass(frozen=True)
class MediaProbe:
    file_type: str
    captured_at: datetime
    source: str  # "sony_xml" | "mp4_mvhd" | "jpeg_exif" | "exiftool"
    warning: str | None = None


@dataclass(frozen=True)
class HardwareAccelStatus:
    requested: str
    active: str  # "vaapi" | "software"
    device: str | None = None
    driver: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "requested": self.requested,
            "active": self.active,
            "device": self.device,
            "driver": self.driver,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class StuckFileInfo:
    job_id: int | None
    source_path: str
    filename: str
    size_bytes: int
    status: str
    failure_kind: str
    error: str
    updated_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "source_path": self.source_path,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "status": self.status,
            "failure_kind": self.failure_kind,
            "error": self.error,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class WaitingFileInfo:
    source_path: str
    filename: str
    size_bytes: int
    reason: str
    first_seen_at: float
    last_checked_at: float
    age_seconds: float

    def to_dict(self) -> dict[str, object]:
        return {
            "source_path": self.source_path,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "reason": self.reason,
            "age_seconds": round(self.age_seconds, 1),
        }


@dataclass
class StageTimings:
    values_ms: dict[str, float] = field(default_factory=dict)

    def record(self, stage: str, elapsed_seconds: float) -> None:
        self.values_ms[stage] = round(self.values_ms.get(stage, 0.0) + elapsed_seconds * 1000.0, 2)

    def to_dict(self) -> dict[str, float]:
        return dict(self.values_ms)


def file_fingerprint(path: Path) -> str:
    stat = path.stat()
    return f"{path.resolve(strict=False)}:{stat.st_size}:{stat.st_mtime_ns}"
