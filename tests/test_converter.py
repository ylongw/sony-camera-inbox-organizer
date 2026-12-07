import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_inbox.config import LivePhotoConfig
from camera_inbox.livephoto import converter


def test_image_orientation_is_written_as_a_raw_exif_value(tmp_path, monkeypatch):
    image = tmp_path / "cover.JPG"
    image.write_bytes(b"jpeg")
    commands = []

    monkeypatch.setattr(
        converter, "_run", lambda command, timeout=600, registry=None: commands.append(command)
    )
    converter._write_image_metadata(
        image,
        "E0B00F73-B6B1-4B53-9F30-D4FF164CE89A",
        datetime(2026, 7, 16, 0, 0, 0),
        Path("/usr/bin/exiftool"),
        tmp_path,
    )

    assert "-Orientation#=1" in commands[0]
    assert "-Orientation=1" not in commands[0]


def test_vaapi_command_uses_hardware_scale_and_h264_vaapi(tmp_path):
    cmd = converter._build_vaapi_single_pass_cmd(
        Path("/usr/bin/ffmpeg"),
        tmp_path / "in.MP4",
        tmp_path / "out.MOV",
        tmp_path / "cover.JPG",
        start=1.5,
        length=3.0,
        cover_offset=1.5,
        profile=LivePhotoConfig(crf=18, height=1080, fps=30),
        identifier="E0B00F73-B6B1-4B53-9F30-D4FF164CE89A",
        creation_date="2026-12-05T20:19:40+08:00",
        vaapi_device="/dev/dri/renderD128",
    )
    assert "-hwaccel" in cmd and "vaapi" in cmd
    assert "h264_vaapi" in cmd
    assert any("scale_vaapi=w=-2:h=1080:format=nv12,fps=30" in arg for arg in cmd)
    assert any("trim=end_frame=1" in arg for arg in cmd)


def test_publish_staged_pairs_rolls_back_on_error(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "dest"
    staging.mkdir()
    dest.mkdir()
    img1 = staging / "a.JPG"
    vid1 = staging / "a.MOV"
    img2 = staging / "b.JPG"
    vid2 = staging / "b.MOV"  # intentionally missing to trigger failure
    img1.write_bytes(b"img1")
    vid1.write_bytes(b"vid1")
    img2.write_bytes(b"img2")

    with pytest.raises(FileNotFoundError):
        converter._publish_staged_pairs(
            [
                (img1, vid1, dest / "a.JPG", dest / "a.MOV"),
                (img2, vid2, dest / "b.JPG", dest / "b.MOV"),
            ]
        )

    assert not (dest / "a.JPG").exists()
    assert not (dest / "a.MOV").exists()
    assert img1.exists() and vid1.exists()
