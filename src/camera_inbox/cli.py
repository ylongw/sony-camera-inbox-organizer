from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

import uvicorn

from . import __version__
from .config import ConfigStore
from .livephoto.hwaccel import probe_hwaccel
from .media.exiftool import ExifToolPool
from .media.integrity import check_media_integrity
from .media.metadata import probe_media_fast
from .media.mp4_boxes import inspect_mp4_structure
from .media.sony import parse_sony_clip
from .pipeline.worker import runtime_path_errors
from .state import StateStore
from .web.app import HealthAccessLogFilter, create_app


def _cmd_serve(_args: argparse.Namespace) -> int:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=level_name,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.addFilter(HealthAccessLogFilter())
    uvicorn.run(
        create_app(),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
        log_level=level_name.lower(),
    )
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    config_path = Path(args.config or os.environ.get("CONFIG_PATH", "/config/config.yaml"))
    state_path = Path(args.state or os.environ.get("STATE_PATH", "/config/state.sqlite"))
    store = ConfigStore(config_path)
    config = store.load()
    path_errors = runtime_path_errors(config)

    ffmpeg = Path("/usr/bin/ffmpeg")
    exiftool_path = Path("/usr/bin/exiftool")
    hw = probe_hwaccel(
        ffmpeg,
        requested=config.live_photo.hwaccel,
        vaapi_device=config.live_photo.vaapi_device,
    )
    pool = ExifToolPool(exiftool_path, size=1)
    try:
        exiftool_ver = pool.version()
    except Exception as error:
        exiftool_ver = f"ERROR: {error}"
    finally:
        pool.close()

    usage = shutil.disk_usage(config.paths.output if config.paths.output.exists() else config.paths.output.parent)
    state = StateStore(state_path)
    metrics = state.summary_metrics()
    inbox_files = []
    if config.paths.input.is_dir():
        for p in sorted(config.paths.input.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                integrity = check_media_integrity(p)
                inbox_files.append(
                    {
                        "name": p.name,
                        "size_bytes": p.stat().st_size,
                        "complete": integrity.complete,
                        "reason": integrity.reason,
                    }
                )
    state.close()

    report = {
        "version": __version__,
        "config_path": str(config_path),
        "path_errors": path_errors,
        "disk_free_gb": round(usage.free / (1024**3), 2),
        "exiftool_version": exiftool_ver,
        "hwaccel": hw.to_dict(),
        "inbox_files": inbox_files,
        "metrics": metrics,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if path_errors else 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    target = Path(args.file)
    if not target.is_file():
        print(f"File not found: {target}", file=sys.stderr)
        return 2

    t0 = time.monotonic()
    suffix = target.suffix.lower()
    mp4_info = inspect_mp4_structure(target) if suffix in {".mp4", ".mov", ".m4v"} else None
    integrity = check_media_integrity(target, mp4_structure=mp4_info)
    t_int = (time.monotonic() - t0) * 1000.0

    t1 = time.monotonic()
    sony_clip = parse_sony_clip(target, structure=mp4_info) if suffix in {".mp4", ".mov", ".m4v"} else None
    t_sony = (time.monotonic() - t1) * 1000.0

    pool = ExifToolPool(Path("/usr/bin/exiftool"), size=1)
    probe_result: dict[str, object]
    t2 = time.monotonic()
    try:
        probe = probe_media_fast(target, pool, sony_clip=sony_clip, mp4_structure=mp4_info)
        probe_result = {
            "file_type": probe.file_type,
            "captured_at": probe.captured_at.isoformat(),
            "source": probe.source,
            "warning": probe.warning,
        }
    except Exception as error:
        probe_result = {"error": str(error)}
    finally:
        pool.close()
    t_meta = (time.monotonic() - t2) * 1000.0

    report = {
        "file": str(target),
        "size_bytes": target.stat().st_size,
        "integrity": {
            "complete": integrity.complete,
            "reason": integrity.reason,
            "expected_bytes": integrity.expected_bytes,
            "missing_bytes": integrity.missing_bytes,
        },
        "sony": (
            {
                "model": sony_clip.model,
                "lens": sony_clip.lens,
                "creation_date": sony_clip.creation_date,
                "duration_seconds": round(sony_clip.duration_seconds, 3),
                "marks": [
                    {"label": m.label, "frame": m.frame, "seconds": round(m.elapsed_seconds, 3)}
                    for m in sony_clip.marks
                ],
            }
            if sony_clip is not None
            else None
        ),
        "metadata_probe": probe_result,
        "timings_ms": {
            "integrity": round(t_int, 2),
            "sony_xml": round(t_sony, 2),
            "metadata": round(t_meta, 2),
        },
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if integrity.complete else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="sony-camera-inbox",
        description="Sony Camera Inbox Organizer — high-speed camera media organizer & Apple Live Photo converter",
    )
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("serve", help="Run the web UI and background organizer service (default)")

    doc_parser = subparsers.add_parser("doctor", help="Run runtime diagnostics and hardware acceleration checks")
    doc_parser.add_argument("--config", help="Path to config.yaml")
    doc_parser.add_argument("--state", help="Path to state.sqlite")

    ins_parser = subparsers.add_parser("inspect", help="Inspect media integrity, Sony Shot Marks, and metadata")
    ins_parser.add_argument("file", help="Path to media file")

    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        sys.exit(_cmd_serve(args))
    elif args.command == "doctor":
        sys.exit(_cmd_doctor(args))
    elif args.command == "inspect":
        sys.exit(_cmd_inspect(args))
