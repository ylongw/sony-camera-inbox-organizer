import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_inbox.media import media_capture_datetime, regular_destination
import camera_inbox.media.metadata as metadata_mod


def test_regular_media_uses_exif_capture_time():
    captured = media_capture_datetime(
        {"DateTimeOriginal": "2026:07:15 22:10:09+08:00"}, Path("photo.JPG")
    )
    assert captured == datetime(2026, 7, 15, 22, 10, 9)
    assert regular_destination(Path("/photos/2026/07/15"), captured, ".JPG") == Path(
        "/photos/2026/07/15/2026-07-15_22-10-09.JPG"
    )


def test_regular_media_without_capture_time_is_rejected():
    with pytest.raises(ValueError, match="no usable capture date"):
        media_capture_datetime({}, Path("unknown.JPG"))


def test_read_media_metadata_enables_large_file_support(monkeypatch, tmp_path):
    captured_cmd = []

    class FakeResult:
        stdout = '[{"FileType": "MP4", "CreateDate": "2026:12:05 20:19:40+08:00"}]'

    def fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        return FakeResult()

    monkeypatch.setattr(metadata_mod.subprocess, "run", fake_run)
    sample = tmp_path / "C1540.MP4"
    meta = metadata_mod.read_media_metadata(Path("/usr/bin/exiftool"), sample)
    assert meta["CreateDate"] == "2026:12:05 20:19:40+08:00"
    api_pairs = [
        (captured_cmd[i], captured_cmd[i + 1])
        for i in range(len(captured_cmd) - 1)
        if captured_cmd[i] == "-api"
    ]
    assert ("-api", "QuickTimeUTC=1") in api_pairs
    assert ("-api", "LargeFileSupport=1") in api_pairs
    assert "-Warning" in captured_cmd


def test_regular_media_without_capture_time_includes_warning():
    with pytest.raises(ValueError, match="Truncated 'mdat' data"):
        media_capture_datetime(
            {"FileType": "MP4", "Warning": "Truncated 'mdat' data"},
            Path("C1525.MP4"),
        )
