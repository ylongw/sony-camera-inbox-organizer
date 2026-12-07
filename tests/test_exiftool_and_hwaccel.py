import concurrent.futures
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_inbox.livephoto.hwaccel import probe_hwaccel
from camera_inbox.media.exiftool import ExifToolPool


def test_hwaccel_probe_disabled_and_missing_device(tmp_path):
    st_off = probe_hwaccel(Path("/usr/bin/ffmpeg"), requested="none")
    assert st_off.active == "software"

    st_missing = probe_hwaccel(
        Path("/usr/bin/ffmpeg"),
        requested="auto",
        vaapi_device=str(tmp_path / "nonexistent-renderD999"),
    )
    assert st_missing.active == "software"
    assert "not found" in st_missing.detail


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")
def test_persistent_exiftool_pool_concurrent_and_crash_recovery():
    pool = ExifToolPool(Path(shutil.which("exiftool")), size=2)
    try:
        ver = pool.version()
        assert ver and ver[0].isdigit()

        # Concurrent multi-threaded execution
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda _: pool.version(), range(12)))
        assert all(r == ver for r in results)

        # Simulate subprocess crash and verify transparent auto-recovery
        for worker in list(pool._workers):
            if worker._proc is not None:
                worker._proc.kill()
                worker._proc.wait(timeout=2)
        assert pool.version() == ver
    finally:
        pool.close()
