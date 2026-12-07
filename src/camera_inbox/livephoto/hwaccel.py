from __future__ import annotations

import logging
import os
import subprocess
import threading
from pathlib import Path

from ..models import HardwareAccelStatus


LOG = logging.getLogger(__name__)


class ProcessRegistry:
    """Track active child subprocesses so worker shutdown terminates them cleanly."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()

    def run(self, command: list[str], *, timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with self._lock:
            self._procs.add(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            self._terminate_proc(proc)
            raise RuntimeError(f"command timed out after {timeout:.0f}s: {command[0]}") from error
        finally:
            with self._lock:
                self._procs.discard(proc)
        return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)

    def terminate_all(self) -> None:
        with self._lock:
            active = list(self._procs)
        for proc in active:
            self._terminate_proc(proc)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except OSError:
            pass


def _detect_vaapi_driver(device: str) -> str | None:
    try:
        res = subprocess.run(
            ["vainfo", "--display", "drm", "--device", device],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            if "Driver version:" in line:
                return line.split("Driver version:", 1)[1].strip()
    except OSError:
        pass
    return None


def probe_hwaccel(
    ffmpeg: Path,
    *,
    requested: str = "auto",
    vaapi_device: str = "/dev/dri/renderD128",
) -> HardwareAccelStatus:
    """Probe Intel VAAPI H.264 encode capability; safely fall back to software when unavailable."""
    if requested == "none":
        return HardwareAccelStatus(
            requested="none",
            active="software",
            detail="hardware acceleration disabled by config",
        )

    dev_path = Path(vaapi_device)
    if not dev_path.exists():
        msg = f"VAAPI device not found: {vaapi_device}"
        if requested == "vaapi":
            LOG.warning("%s (hwaccel=vaapi requested; falling back to software)", msg)
        return HardwareAccelStatus(requested=requested, active="software", detail=msg)

    if not os.access(dev_path, os.R_OK | os.W_OK):
        msg = f"no read/write access to {vaapi_device} (check container group_add)"
        LOG.warning("%s; falling back to software libx264", msg)
        return HardwareAccelStatus(requested=requested, active="software", detail=msg)

    probe_cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-loglevel",
        "error",
        "-init_hw_device",
        f"vaapi=va:{vaapi_device}",
        "-filter_hw_device",
        "va",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=128x128:d=0.1:r=30",
        "-vf",
        "format=nv12,hwupload",
        "-c:v",
        "h264_vaapi",
        "-frames:v",
        "2",
        "-f",
        "null",
        "-",
    ]
    try:
        res = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return HardwareAccelStatus(
            requested=requested,
            active="software",
            device=vaapi_device,
            detail=f"VAAPI probe error: {error}",
        )

    if res.returncode == 0:
        driver = _detect_vaapi_driver(vaapi_device) or "VAAPI H.264"
        LOG.info("VAAPI hardware acceleration enabled on %s (%s)", vaapi_device, driver)
        return HardwareAccelStatus(
            requested=requested,
            active="vaapi",
            device=vaapi_device,
            driver=driver,
            detail="hardware H.264 decode/scale/encode active",
        )

    err = (res.stderr or res.stdout or "unknown VAAPI error").strip().splitlines()
    summary = err[-1] if err else "VAAPI probe failed"
    LOG.warning("VAAPI probe failed on %s (%s); falling back to software libx264", vaapi_device, summary)
    return HardwareAccelStatus(
        requested=requested,
        active="software",
        device=vaapi_device,
        detail=f"VAAPI unavailable ({summary}); using libx264",
    )
