from __future__ import annotations

import concurrent.futures
import logging
import os
import shutil
import threading
import time
from pathlib import Path

from ..config import AppConfig, ConfigStore
from ..livephoto.hwaccel import ProcessRegistry, probe_hwaccel
from ..media.exiftool import ExifToolPool
from ..models import HardwareAccelStatus, StuckFileInfo, file_fingerprint
from ..state import StateStore, utc_now
from .inotify import InboxWatcher
from .processor import MediaProcessor
from .retention import cleanup_orphan_staging, cleanup_retention, quarantine_file
from .scanner import InboxScanner, ReadyCandidate


LOG = logging.getLogger(__name__)


def fingerprint(path: Path) -> str:
    return file_fingerprint(path)


def runtime_path_errors(config: AppConfig) -> list[str]:
    errors: list[str] = []
    input_path = config.paths.input
    if not input_path.is_dir():
        errors.append(f"input directory does not exist: {input_path}")
    for name, path in (
        ("output", config.paths.output),
        ("staging", config.paths.staging),
        ("retention", config.paths.retention),
        ("duplicates", config.paths.duplicates),
    ):
        try:
            path.mkdir(parents=True, exist_ok=True)
            if not os.access(path, os.W_OK | os.X_OK):
                errors.append(f"{name} directory is not writable: {path}")
        except OSError as error:
            errors.append(f"cannot create {name} directory {path}: {error}")
    if config.paths.output.exists() and config.paths.staging.exists():
        if config.paths.output.stat().st_dev != config.paths.staging.stat().st_dev:
            errors.append("output and staging must use the same filesystem")
    return errors


def _free_disk_gb(path: Path) -> float | None:
    try:
        target = path if path.exists() else path.parent
        usage = shutil.disk_usage(target)
        return round(usage.free / (1024**3), 2)
    except OSError:
        return None


class Worker:
    def __init__(
        self,
        config_store: ConfigStore,
        state_store: StateStore,
        *,
        ffmpeg: Path = Path("/usr/bin/ffmpeg"),
        exiftool: Path = Path("/usr/bin/exiftool"),
    ):
        self.config_store = config_store
        self.state_store = state_store
        self.ffmpeg = ffmpeg
        self.exiftool_path = exiftool
        self._exiftool_pool = ExifToolPool(exiftool, size=2)
        self._registry = ProcessRegistry()
        self._watcher = InboxWatcher()
        self._scanner = InboxScanner(self._watcher)
        self._processor = MediaProcessor(
            state_store,
            ffmpeg=ffmpeg,
            exiftool=self._exiftool_pool,
            registry=self._registry,
        )

        self._stop = threading.Event()
        self._queue_lock = threading.Lock()
        self._manual_full_scan = False
        self._retry_paths: set[Path] = set()
        self._thread: threading.Thread | None = None
        self._last_cleanup = 0.0
        self._hw_key: tuple[str, str] | None = None
        self._hw_status = HardwareAccelStatus(requested="auto", active="software", detail="initializing")
        self._status_lock = threading.Lock()
        self._status: dict[str, object] = {
            "state": "starting",
            "current_file": None,
            "last_scan_at": None,
            "last_error": None,
            "last_scan_processed": 0,
            "last_scan_candidates": 0,
            "manual_pending": False,
            "inotify_active": False,
            "hwaccel": self._hw_status.to_dict(),
            "disk_free_gb": None,
            "disk_low": False,
            "inbox_stuck_count": 0,
            "inbox_stuck_files": [],
            "inbox_waiting_count": 0,
            "inbox_waiting_files": [],
        }

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        try:
            config = self.config_store.load()
            removed = cleanup_orphan_staging(config.paths.staging)
            if removed:
                LOG.info("cleaned up %d orphan staging directories on startup", removed)
            self._ensure_hwaccel(config)
            self._refresh_inbox_diagnostics(config)
        except Exception:
            LOG.exception("startup initialization warning")
        self._thread = threading.Thread(target=self._loop, name="camera-inbox-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._watcher.wake()
        self._registry.terminate_all()
        if self._thread is not None:
            self._thread.join(timeout=15)
            self._thread = None
        self._exiftool_pool.close()
        self._watcher.close()

    def request_scan(self) -> None:
        with self._queue_lock:
            self._manual_full_scan = True
        self._set_status(manual_pending=True)
        self._watcher.wake()

    def request_retry_job(self, job_id: int) -> bool:
        job = self.state_store.get(job_id)
        if job is None or job["status"] != "failed":
            return False
        path = Path(job["source_path"])
        with self._queue_lock:
            self._retry_paths.add(path)
        self._set_status(manual_pending=True)
        self._watcher.wake()
        return True

    def request_retry_failed(self) -> int:
        failed = self.state_store.failed_jobs()
        count = 0
        with self._queue_lock:
            for job in failed:
                path = Path(job["source_path"])
                if path.exists():
                    self._retry_paths.add(path)
                    count += 1
        if count:
            self._set_status(manual_pending=True)
            self._watcher.wake()
        return count

    def quarantine_job(self, job_id: int) -> Path:
        job = self.state_store.get(job_id)
        if job is None:
            raise KeyError("job not found")
        source = Path(job["source_path"])
        config = self.config_store.load()
        if not source.exists():
            raise FileNotFoundError(f"source file no longer in inbox: {source}")
        if not source.resolve(strict=False).is_relative_to(config.paths.input.resolve(strict=False)):
            raise ValueError("refusing to quarantine file outside input directory")
        target = quarantine_file(source, config.paths.effective_quarantine())
        self._scanner.clear_path(source)
        self.state_store.mark_quarantined(job_id, target)
        self._refresh_inbox_diagnostics(config)
        return target

    def wake(self) -> None:
        self._watcher.wake()

    def status(self) -> dict[str, object]:
        with self._status_lock:
            return dict(self._status)

    def hwaccel_status(self) -> HardwareAccelStatus:
        return self._hw_status

    def _set_status(self, **changes) -> None:
        with self._status_lock:
            self._status.update(changes)

    def _take_requests(self) -> tuple[bool, set[Path]]:
        with self._queue_lock:
            full = self._manual_full_scan
            self._manual_full_scan = False
            targeted = set(self._retry_paths)
            self._retry_paths.clear()
        self._set_status(manual_pending=False)
        return full, targeted

    def _ensure_hwaccel(self, config: AppConfig) -> None:
        key = (config.live_photo.hwaccel, config.live_photo.vaapi_device)
        if self._hw_key == key:
            return
        self._hw_status = probe_hwaccel(
            self.ffmpeg,
            requested=config.live_photo.hwaccel,
            vaapi_device=config.live_photo.vaapi_device,
        )
        self._hw_key = key
        self._set_status(hwaccel=self._hw_status.to_dict())

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                config = self.config_store.load()
                self._ensure_hwaccel(config)
                self._watcher.configure(
                    config.paths.input,
                    enabled=config.automation.enabled and config.automation.use_inotify,
                    recursive=config.automation.recursive,
                )
                manual_full, targeted_retries = self._take_requests()
                if config.automation.enabled or manual_full or targeted_retries:
                    self._scan(config, manual_full=manual_full, targeted_retries=targeted_retries)
                else:
                    self._refresh_inbox_diagnostics(config)
                    self._set_status(
                        state="paused",
                        current_file=None,
                        inotify_active=self._watcher.inotify_active,
                    )
                wait_seconds = config.automation.poll_seconds
            except Exception as error:
                LOG.exception("worker loop failed")
                self._set_status(state="error", current_file=None, last_error=str(error))
                wait_seconds = 5.0
            if not self._stop.is_set():
                self._watcher.wait(wait_seconds)
        self._set_status(state="stopped", current_file=None)

    def _refresh_inbox_diagnostics(self, config: AppConfig, candidates: list[Path] | None = None) -> None:
        files = candidates if candidates is not None else self._scanner.list_candidates(config)
        stuck: list[dict[str, object]] = []
        for path in files:
            try:
                st = path.stat()
            except OSError:
                continue
            fp = f"{path.resolve(strict=False)}:{st.st_size}:{st.st_mtime_ns}"
            job = self.state_store.find_fingerprint(fp)
            if job is not None and job["status"] == "failed":
                stuck.append(
                    StuckFileInfo(
                        job_id=int(job["id"]),
                        source_path=str(path),
                        filename=path.name,
                        size_bytes=st.st_size,
                        status=str(job["status"]),
                        failure_kind=str(job.get("failure_kind") or ""),
                        error=str(job.get("error") or ""),
                        updated_at=job.get("updated_at"),
                    ).to_dict()
                )
        waiting = [item.to_dict() for item in self._scanner.waiting_files()]
        free_gb = _free_disk_gb(config.paths.output)
        disk_low = free_gb is not None and free_gb < config.automation.min_free_gb
        self._set_status(
            inbox_stuck_count=len(stuck),
            inbox_stuck_files=stuck,
            inbox_waiting_count=len(waiting),
            inbox_waiting_files=waiting,
            disk_free_gb=free_gb,
            disk_low=disk_low,
            inotify_active=self._watcher.inotify_active,
        )

    def _scan(
        self,
        config: AppConfig,
        *,
        manual_full: bool,
        targeted_retries: set[Path],
    ) -> None:
        errors = runtime_path_errors(config)
        if errors:
            raise RuntimeError("; ".join(errors))

        free_gb = _free_disk_gb(config.paths.output)
        if free_gb is not None and free_gb < config.automation.min_free_gb:
            msg = (
                f"low disk space on {config.paths.output}: "
                f"{free_gb:.2f} GiB free < {config.automation.min_free_gb:.2f} GiB threshold"
            )
            LOG.error(msg)
            self._set_status(state="error", last_error=msg, disk_free_gb=free_gb, disk_low=True)
            return

        self._set_status(state="scanning", current_file=None)
        candidates = self._scanner.list_candidates(config)
        self._scanner.prune_missing(set(candidates))

        work_items: list[tuple[ReadyCandidate, str]] = []
        for source in candidates:
            if self._stop.is_set():
                break
            is_targeted = source in targeted_retries
            is_manual_item = manual_full or is_targeted

            try:
                st = source.stat()
            except OSError:
                continue
            item_fp = f"{source.resolve(strict=False)}:{st.st_size}:{st.st_mtime_ns}"
            previous = self.state_store.find_fingerprint(item_fp)

            if previous and previous["status"] in {"succeeded", "duplicate", "running", "quarantined"}:
                continue
            if (
                previous
                and previous["status"] == "deferred"
                and not config.organization.organize_regular_media
            ):
                continue
            already_failed = bool(previous and previous["status"] == "failed")
            if already_failed and not is_manual_item:
                continue

            ready = self._scanner.evaluate(
                source,
                config,
                manual=is_manual_item,
                already_failed_same_fp=already_failed,
            )
            if ready is not None:
                ready_fp = f"{ready.path.resolve(strict=False)}:{ready.size}:{ready.mtime_ns}"
                work_items.append((ready, ready_fp))

        processed = 0
        last_error: str | None = None

        if work_items:
            max_workers = max(1, min(config.automation.max_workers, len(work_items)))
            if max_workers == 1:
                for ready, item_fp in work_items:
                    if self._stop.is_set():
                        break
                    self._set_status(state="processing", current_file=str(ready.path))
                    _status, err = self._processor.process(
                        ready.path,
                        item_fp,
                        ready.size,
                        config,
                        hw_status=self._hw_status,
                        integrity_failure=ready.integrity_failure,
                    )
                    self._scanner.clear_path(ready.path)
                    processed += 1
                    if err:
                        last_error = err
            else:
                self._set_status(
                    state="processing",
                    current_file=f"{len(work_items)} files ({work_items[0][0].path.name} ...)",
                )
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=max_workers, thread_name_prefix="inbox-proc"
                ) as executor:
                    futures = {
                        executor.submit(
                            self._processor.process,
                            ready.path,
                            item_fp,
                            ready.size,
                            config,
                            hw_status=self._hw_status,
                            integrity_failure=ready.integrity_failure,
                        ): ready.path
                        for ready, item_fp in work_items
                    }
                    for future in concurrent.futures.as_completed(futures):
                        src_path = futures[future]
                        self._scanner.clear_path(src_path)
                        processed += 1
                        _status, err = future.result()
                        if err:
                            last_error = err

        now = time.time()
        if config.originals.action == "archive" and now - self._last_cleanup >= 86400:
            removed = cleanup_retention(config.paths.retention, config.originals.retention_days, now)
            if removed:
                LOG.info("removed %d expired retained originals", removed)
            self._last_cleanup = now

        remaining_candidates = self._scanner.list_candidates(config)
        self._refresh_inbox_diagnostics(config, candidates=remaining_candidates)

        # Keep visible last_error if stuck files still exist; clear only when inbox has zero stuck files!
        stuck_files = self.status()["inbox_stuck_files"]
        if last_error is None and stuck_files:
            first = stuck_files[0]  # type: ignore[index]
            last_error = f"{first['filename']}: {first['error']}"
        elif not stuck_files:
            last_error = None

        self._set_status(
            state="idle" if config.automation.enabled else "paused",
            current_file=None,
            last_error=last_error,
            last_scan_at=utc_now(),
            last_scan_processed=processed,
            last_scan_candidates=len(remaining_candidates),
        )
