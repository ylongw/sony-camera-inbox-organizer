from __future__ import annotations

import errno
import logging
import os
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path


LOG = logging.getLogger(__name__)


def safe_move(source: Path, target: Path) -> Path:
    """Atomic os.replace on same filesystem; crash-safe copy+fsync+replace+unlink across filesystems."""
    target.parent.mkdir(mode=0o770, parents=True, exist_ok=True)
    try:
        os.replace(source, target)
        return target
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise

    # Cross-device fallback: write temp file in target directory, fsync, replace, then unlink source
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as dst, source.open("rb") as src:
            shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        shutil.copystat(source, tmp_path)
        os.replace(tmp_path, target)
        tmp_path = None
        source.unlink()
        return target
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def retain_original(source: Path, retention_root: Path, captured_at: datetime) -> Path:
    directory = retention_root / captured_at.strftime("%Y/%m/%d")
    directory.mkdir(mode=0o770, parents=True, exist_ok=True)
    target = directory / f"{captured_at:%Y-%m-%d_%H-%M-%S}--{source.name}"
    for index in range(1, 10_000):
        if not target.exists():
            break
        target = directory / f"{captured_at:%Y-%m-%d_%H-%M-%S}--{index:02d}--{source.name}"
    else:
        raise RuntimeError(f"unable to allocate retention path for {source}")
    safe_move(source, target)
    os.utime(target, None)
    return target


def quarantine_file(source: Path, quarantine_root: Path) -> Path:
    stamp = datetime.now().strftime("%Y/%m/%d")
    directory = quarantine_root / stamp
    directory.mkdir(mode=0o770, parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target = directory / f"{ts}--{source.name}"
    for index in range(1, 10_000):
        if not target.exists():
            break
        target = directory / f"{ts}--{index:02d}--{source.name}"
    else:
        raise RuntimeError(f"unable to allocate quarantine path for {source}")
    safe_move(source, target)
    return target


def cleanup_retention(retention_root: Path, retention_days: int, now: float | None = None) -> int:
    if not retention_root.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - retention_days * 86400
    removed = 0
    for path in retention_root.rglob("*"):
        if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
            path.unlink()
            removed += 1
    for directory in sorted(
        (path for path in retention_root.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            directory.rmdir()
        except OSError:
            pass
    return removed


def cleanup_orphan_staging(staging_root: Path) -> int:
    """Clean up leftover shotmark-* temp directories left behind by a prior crash or OOM."""
    if not staging_root.is_dir():
        return 0
    removed = 0
    for entry in staging_root.iterdir():
        if entry.is_dir() and entry.name.startswith("shotmark-"):
            try:
                shutil.rmtree(entry)
                removed += 1
            except OSError as error:
                LOG.warning("failed to remove orphan staging directory %s: %s", entry, error)
    return removed
