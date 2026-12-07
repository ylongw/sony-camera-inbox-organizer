from __future__ import annotations

import ctypes
import logging
import os
import select
import struct
import sys
import time
from pathlib import Path


LOG = logging.getLogger(__name__)

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_NONBLOCK = 0x00000800
IN_CLOEXEC = 0x00080000

WATCH_MASK = IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_MOVED_FROM
EVENT_HEADER = struct.Struct("iIII")


class InboxWatcher:
    """Zero-dependency Linux inotify + wake-pipe watcher with graceful fallback on non-Linux OS."""

    def __init__(self) -> None:
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._libc = None
        self._inotify_fd: int | None = None
        self._watched_root: Path | None = None
        self._wd_to_dir: dict[int, Path] = {}
        self._recent_closed: dict[Path, float] = {}
        self._enabled = False
        self._init_inotify()

    @property
    def inotify_active(self) -> bool:
        return self._inotify_fd is not None and bool(self._wd_to_dir)

    def _init_inotify(self) -> None:
        if sys.platform != "linux":
            return
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
            libc.inotify_rm_watch.restype = ctypes.c_int
            fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
            if fd >= 0:
                self._libc = libc
                self._inotify_fd = fd
        except OSError as error:
            LOG.debug("inotify unavailable, using polling only: %s", error)

    def configure(self, root: Path, *, enabled: bool, recursive: bool) -> None:
        if self._inotify_fd is None or self._libc is None:
            return
        if not enabled or not root.is_dir():
            self._clear_watches()
            self._enabled = False
            self._watched_root = None
            return
        if self._enabled and self._watched_root == root and not recursive and self._wd_to_dir:
            return
        self._clear_watches()
        self._enabled = True
        self._watched_root = root
        self._add_watch(root)
        if recursive:
            for directory in root.rglob("*"):
                if directory.is_dir() and not directory.is_symlink():
                    self._add_watch(directory)

    def _add_watch(self, directory: Path) -> None:
        if self._inotify_fd is None or self._libc is None:
            return
        wd = self._libc.inotify_add_watch(
            self._inotify_fd,
            os.fsencode(directory),
            WATCH_MASK,
        )
        if wd >= 0:
            self._wd_to_dir[wd] = directory

    def _clear_watches(self) -> None:
        if self._inotify_fd is not None and self._libc is not None:
            for wd in list(self._wd_to_dir):
                try:
                    self._libc.inotify_rm_watch(self._inotify_fd, wd)
                except OSError:
                    pass
        self._wd_to_dir.clear()

    def wake(self) -> None:
        try:
            os.write(self._wake_w, b"1")
        except OSError:
            pass

    def wait(self, timeout: float) -> bool:
        """Wait up to timeout seconds for either explicit wake() or an inotify event."""
        fds = [self._wake_r]
        if self._inotify_fd is not None and self._enabled:
            fds.append(self._inotify_fd)
        try:
            ready, _, _ = select.select(fds, [], [], max(0.05, timeout))
        except (OSError, ValueError):
            time.sleep(min(timeout, 0.5))
            return False

        woken = False
        if self._wake_r in ready:
            woken = True
            self._drain_fd(self._wake_r)
        if self._inotify_fd is not None and self._inotify_fd in ready:
            woken = True
            self._read_inotify_events()
        return woken

    def _drain_fd(self, fd: int) -> None:
        while True:
            try:
                data = os.read(fd, 4096)
                if not data:
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def _read_inotify_events(self) -> None:
        if self._inotify_fd is None:
            return
        now = time.monotonic()
        while True:
            try:
                raw = os.read(self._inotify_fd, 65536)
                if not raw:
                    break
            except BlockingIOError:
                break
            except OSError:
                break
            offset = 0
            length = len(raw)
            while offset + EVENT_HEADER.size <= length:
                wd, mask, _cookie, name_len = EVENT_HEADER.unpack_from(raw, offset)
                offset += EVENT_HEADER.size
                name_bytes = raw[offset : offset + name_len].rstrip(b"\x00")
                offset += name_len
                directory = self._wd_to_dir.get(wd)
                if directory is None or not name_bytes:
                    continue
                path = directory / os.fsdecode(name_bytes)
                if mask & (IN_CLOSE_WRITE | IN_MOVED_TO):
                    self._recent_closed[path] = now
                elif mask & (IN_DELETE | IN_MOVED_FROM):
                    self._recent_closed.pop(path, None)

        # Prune old entries (> 5 min)
        cutoff = now - 300.0
        self._recent_closed = {
            p: ts for p, ts in self._recent_closed.items() if ts >= cutoff
        }

    def was_closed_for_write(self, path: Path) -> bool:
        return path in self._recent_closed

    def clear_path(self, path: Path) -> None:
        self._recent_closed.pop(path, None)

    def close(self) -> None:
        self._clear_watches()
        for fd in (self._inotify_fd, self._wake_r, self._wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._inotify_fd = None
