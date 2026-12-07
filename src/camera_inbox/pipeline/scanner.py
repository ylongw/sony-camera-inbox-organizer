from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from ..config import AppConfig
from ..media.integrity import check_media_integrity
from ..media.metadata import SUPPORTED_EXTENSIONS
from ..models import IntegrityResult, WaitingFileInfo
from .inotify import InboxWatcher


@dataclass
class _WaitingEntry:
    size: int
    mtime_ns: int
    first_seen_at: float
    stalled_since: float
    last_checked_at: float
    next_check_at: float
    backoff_seconds: float
    reason: str


@dataclass(frozen=True)
class ReadyCandidate:
    path: Path
    size: int
    mtime_ns: int
    integrity_failure: IntegrityResult | None = None


class InboxScanner:
    """Discovers candidate files, enforces FTP stability, and holds incomplete uploads in a backoff queue."""

    def __init__(self, watcher: InboxWatcher | None = None) -> None:
        self._watcher = watcher
        self._observed: dict[Path, tuple[int, int, int]] = {}
        self._waiting: dict[Path, _WaitingEntry] = {}

    def list_candidates(self, config: AppConfig) -> list[Path]:
        root = config.paths.input
        if not root.is_dir():
            return []
        iterator = root.rglob("*") if config.automation.recursive else root.glob("*")
        return sorted(
            path
            for path in iterator
            if path.is_file()
            and not path.is_symlink()
            and not path.name.startswith(".")
            and path.suffix.lower() in SUPPORTED_EXTENSIONS
        )

    def _is_stable(self, path: Path, size: int, mtime_ns: int, mtime: float, config: AppConfig, *, manual: bool) -> bool:
        age = time.time() - mtime
        if manual:
            return True
        if self._watcher is not None and self._watcher.was_closed_for_write(path):
            # Kernel confirmed FTP/writer closed the file descriptor; only wait a short floor.
            if age >= min(config.automation.minimum_age_seconds, 1.0):
                return True
        if age < config.automation.minimum_age_seconds:
            return False
        previous = self._observed.get(path)
        signature = (size, mtime_ns)
        cycles = previous[2] + 1 if previous and previous[:2] == signature else 1
        self._observed[path] = (size, mtime_ns, cycles)
        return cycles >= config.automation.stable_cycles

    def evaluate(
        self,
        path: Path,
        config: AppConfig,
        *,
        manual: bool = False,
        already_failed_same_fp: bool = False,
    ) -> ReadyCandidate | None:
        try:
            st = path.stat()
        except OSError:
            self._observed.pop(path, None)
            self._waiting.pop(path, None)
            return None

        size, mtime_ns, mtime = st.st_size, st.st_mtime_ns, st.st_mtime
        if not self._is_stable(path, size, mtime_ns, mtime, config, manual=manual):
            return None

        now = time.monotonic()
        waiting = self._waiting.get(path)

        # Avoid re-running expensive/pointless checks while waiting in backoff if file hasn't changed
        if (
            waiting is not None
            and not manual
            and waiting.size == size
            and waiting.mtime_ns == mtime_ns
            and now < waiting.next_check_at
            and now - waiting.stalled_since < config.automation.incomplete_timeout_seconds
        ):
            return None

        integrity = check_media_integrity(path)
        if integrity.complete:
            self._waiting.pop(path, None)
            return ReadyCandidate(path=path, size=size, mtime_ns=mtime_ns)

        # Incomplete transfer detected!
        if already_failed_same_fp and not manual:
            # Already recorded as failed for this exact file fingerprint; don't spam waiting queue
            self._waiting.pop(path, None)
            return None

        if manual:
            # Explicit manual scan/retry surfaces incomplete error immediately
            self._waiting.pop(path, None)
            return ReadyCandidate(
                path=path,
                size=size,
                mtime_ns=mtime_ns,
                integrity_failure=integrity,
            )

        if waiting is None:
            self._waiting[path] = _WaitingEntry(
                size=size,
                mtime_ns=mtime_ns,
                first_seen_at=now,
                stalled_since=now,
                last_checked_at=now,
                next_check_at=now + 5.0,
                backoff_seconds=5.0,
                reason=integrity.reason or "incomplete transfer",
            )
            return None

        if size != waiting.size or mtime_ns != waiting.mtime_ns:
            # Transfer is still making progress; reset stall timer and backoff!
            waiting.size = size
            waiting.mtime_ns = mtime_ns
            waiting.stalled_since = now
            waiting.last_checked_at = now
            waiting.backoff_seconds = 5.0
            waiting.next_check_at = now + 5.0
            waiting.reason = integrity.reason or "incomplete transfer"
            return None

        waiting.last_checked_at = now
        waiting.reason = integrity.reason or "incomplete transfer"
        if now - waiting.stalled_since >= config.automation.incomplete_timeout_seconds:
            self._waiting.pop(path, None)
            return ReadyCandidate(
                path=path,
                size=size,
                mtime_ns=mtime_ns,
                integrity_failure=integrity,
            )

        waiting.backoff_seconds = min(waiting.backoff_seconds * 2.0, 60.0)
        waiting.next_check_at = now + waiting.backoff_seconds
        return None

    def clear_path(self, path: Path) -> None:
        self._observed.pop(path, None)
        self._waiting.pop(path, None)
        if self._watcher is not None:
            self._watcher.clear_path(path)

    def prune_missing(self, existing: set[Path]) -> None:
        self._observed = {p: v for p, v in self._observed.items() if p in existing}
        self._waiting = {p: v for p, v in self._waiting.items() if p in existing}

    def waiting_files(self) -> list[WaitingFileInfo]:
        now = time.monotonic()
        items: list[WaitingFileInfo] = []
        for path, entry in sorted(self._waiting.items()):
            items.append(
                WaitingFileInfo(
                    source_path=str(path),
                    filename=path.name,
                    size_bytes=entry.size,
                    reason=entry.reason,
                    first_seen_at=entry.first_seen_at,
                    last_checked_at=entry.last_checked_at,
                    age_seconds=max(0.0, now - entry.first_seen_at),
                )
            )
        return items
