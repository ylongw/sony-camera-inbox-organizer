import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_inbox.media.dedup import files_are_identical
from camera_inbox.pipeline.retention import cleanup_orphan_staging, quarantine_file, safe_move


def test_two_stage_dedup_rejects_same_size_different_middle_and_matches_exact(tmp_path):
    base = bytearray(b"A" * (300 * 1024))
    p1 = tmp_path / "a.bin"
    p2 = tmp_path / "b.bin"
    p3 = tmp_path / "c.bin"
    p1.write_bytes(base)
    p2.write_bytes(base)
    modified = bytearray(base)
    modified[150 * 1024] = ord("Z")
    p3.write_bytes(modified)

    assert files_are_identical(p1, p2) is True
    assert files_are_identical(p1, p3) is False


def test_cleanup_orphan_staging_only_removes_shotmark_dirs(tmp_path):
    orphan = tmp_path / "shotmark-abc123"
    orphan.mkdir()
    (orphan / "partial.MOV").write_bytes(b"123")
    keep = tmp_path / "other-dir"
    keep.mkdir()

    removed = cleanup_orphan_staging(tmp_path)
    assert removed == 1
    assert not orphan.exists()
    assert keep.exists()


def test_safe_move_and_quarantine(tmp_path):
    src = tmp_path / "inbox" / "broken.MP4"
    src.parent.mkdir()
    src.write_bytes(b"partial")

    moved = safe_move(src, tmp_path / "stage" / "broken.MP4")
    assert moved.exists() and not src.exists()

    quarantined = quarantine_file(moved, tmp_path / "quarantine")
    assert quarantined.exists() and not moved.exists()
    assert "broken.MP4" in quarantined.name
