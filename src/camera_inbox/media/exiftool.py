from __future__ import annotations

import json
import logging
import os
import queue
import select
import subprocess
import threading
import time
from pathlib import Path


LOG = logging.getLogger(__name__)


class ExifToolError(RuntimeError):
    pass


class _PersistentExifToolProcess:
    """Single stay-open ExifTool subprocess with stderr draining, timeout watchdog, and auto-restart."""

    def __init__(self, executable: Path):
        self.executable = executable
        self._proc: subprocess.Popen[bytes] | None = None
        self._seq = 0
        self._closed = False

    def _ensure_started(self) -> subprocess.Popen[bytes]:
        if self._closed:
            raise ExifToolError("ExifTool process pool is closed")
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill()
        self._proc = subprocess.Popen(
            [
                str(self.executable),
                "-stay_open",
                "True",
                "-@",
                "-",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        return self._proc

    def execute(self, args: list[str], *, timeout: float = 30.0) -> tuple[str, str]:
        proc = self._ensure_started()
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        self._seq += 1
        token = str(self._seq)
        sentinel = f"{{ready{token}}}".encode("ascii")

        payload_lines = [
            "-api",
            "QuickTimeUTC=1",
            "-api",
            "LargeFileSupport=1",
            *args,
            f"-execute{token}",
        ]
        payload = ("\n".join(payload_lines) + "\n").encode("utf-8")

        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError as error:
            self._kill()
            raise ExifToolError(f"failed to write to ExifTool: {error}") from error

        out_fd = proc.stdout.fileno()
        err_fd = proc.stderr.fileno()
        deadline = time.monotonic() + timeout
        out_buf = bytearray()
        err_buf = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill()
                raise ExifToolError(f"ExifTool timed out after {timeout:.1f}s")
            ready, _, _ = select.select([out_fd, err_fd], [], [], min(remaining, 1.0))
            if not ready:
                if proc.poll() is not None:
                    self._kill()
                    raise ExifToolError("ExifTool exited unexpectedly")
                continue
            if err_fd in ready:
                err_chunk = os.read(err_fd, 65536)
                if err_chunk:
                    err_buf.extend(err_chunk)
            if out_fd in ready:
                chunk = os.read(out_fd, 65536)
                if not chunk:
                    self._kill()
                    raise ExifToolError("ExifTool closed stdout unexpectedly")
                out_buf.extend(chunk)
                idx = out_buf.find(sentinel)
                if idx != -1:
                    # Drain any immediately buffered stderr bytes without blocking
                    r_err, _, _ = select.select([err_fd], [], [], 0.0)
                    if r_err:
                        extra = os.read(err_fd, 65536)
                        if extra:
                            err_buf.extend(extra)
                    stdout_text = bytes(out_buf[:idx]).decode("utf-8", errors="replace").strip()
                    stderr_text = bytes(err_buf).decode("utf-8", errors="replace").strip()
                    return stdout_text, stderr_text

    def _kill(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except OSError:
            pass

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write(b"-stay_open\nFalse\n")
                proc.stdin.flush()
                proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass


class ExifToolPool:
    """Thread-safe pool of stay-open ExifTool workers (~2-5ms per call vs ~140ms cold boot)."""

    def __init__(self, executable: Path = Path("/usr/bin/exiftool"), *, size: int = 2):
        self.executable = executable
        self.size = max(1, size)
        self._lock = threading.Lock()
        self._workers: list[_PersistentExifToolProcess] = []
        self._pool: queue.LifoQueue[_PersistentExifToolProcess] = queue.LifoQueue()
        self._closed = False

    def _acquire(self) -> _PersistentExifToolProcess:
        if self._closed:
            raise ExifToolError("ExifToolPool is closed")
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            with self._lock:
                if len(self._workers) < self.size:
                    worker = _PersistentExifToolProcess(self.executable)
                    self._workers.append(worker)
                    return worker
            return self._pool.get()

    def _release(self, worker: _PersistentExifToolProcess) -> None:
        if self._closed:
            worker.close()
        else:
            self._pool.put(worker)

    def execute_raw(self, args: list[str], *, timeout: float = 30.0) -> tuple[str, str]:
        worker = self._acquire()
        try:
            try:
                return worker.execute(args, timeout=timeout)
            except ExifToolError:
                if self._closed:
                    raise
                LOG.warning("restarting ExifTool worker after transient error")
                return worker.execute(args, timeout=timeout)
        finally:
            self._release(worker)

    def execute(self, args: list[str], *, timeout: float = 30.0) -> str:
        stdout, stderr = self.execute_raw(args, timeout=timeout)
        if not stdout and stderr and "Error:" in stderr:
            raise ExifToolError(stderr)
        return stdout

    def execute_checked(self, args: list[str], *, timeout: float = 60.0) -> str:
        stdout, stderr = self.execute_raw(args, timeout=timeout)
        if stderr and any(line.startswith("Error:") for line in stderr.splitlines()):
            raise ExifToolError(stderr)
        return stdout

    def execute_json(self, args: list[str], *, timeout: float = 30.0) -> list[dict[str, object]]:
        raw = self.execute(["-j", *args], timeout=timeout)
        if not raw:
            return []
        payload = json.loads(raw)
        if not isinstance(payload, list):
            raise ExifToolError("ExifTool returned non-list JSON")
        return payload

    def version(self) -> str:
        return self.execute(["-ver"], timeout=10.0).strip()

    def close(self) -> None:
        self._closed = True
        with self._lock:
            workers = list(self._workers)
            self._workers.clear()
        for worker in workers:
            worker.close()
