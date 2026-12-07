import logging
import os
import sqlite3
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_inbox.app import HealthAccessLogFilter, create_app
from camera_inbox.config import AppConfig, ConfigStore
from camera_inbox.media.mp4_boxes import QUICKTIME_EPOCH_OFFSET
from camera_inbox.pipeline.worker import Worker
from camera_inbox.state import StateStore


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _sony_mp4(creation_iso: str) -> bytes:
    xml = (
        f'<NonRealTimeMeta xmlns="urn:test">'
        f'<Duration value="300"/><CreationDate value="{creation_iso}"/>'
        f'<VideoFrame captureFps="30p" formatFps="30p"/>'
        f'<Device manufacturer="Sony" modelName="ILCE-7CM2"/>'
        f"</NonRealTimeMeta>"
    ).encode("utf-8")
    ftyp = _box(b"ftyp", b"XAVC\x00\x00\x00\x00XAVCmp42")
    mdat = _box(b"mdat", b"\x00" * 64)
    qt_time = int(datetime(2026, 12, 5, 20, 19, 40).timestamp()) + QUICKTIME_EPOCH_OFFSET
    mvhd = _box(
        b"mvhd",
        struct.pack(">B3sIIII", 0, b"\x00\x00\x00", qt_time, qt_time, 600, 1800) + b"\x00" * 80,
    )
    moov = _box(b"moov", mvhd)
    meta = _box(b"meta", xml)
    return ftyp + mdat + moov + meta


def _truncated_mp4() -> bytes:
    ftyp = _box(b"ftyp", b"XAVC\x00\x00\x00\x00XAVCmp42")
    mdat_hdr = struct.pack(">I4sQ", 1, b"mdat", 500 * 1024 * 1024)
    return ftyp + mdat_hdr + b"\x00" * 256


def _make_config(tmp_path: Path, **automation_overrides) -> tuple[ConfigStore, AppConfig]:
    data = tmp_path / "data"
    (data / "inbox").mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    store = ConfigStore(cfg_path)
    auto = {
        "enabled": True,
        "poll_seconds": 0.5,
        "stable_cycles": 1,
        "minimum_age_seconds": 0.0,
        "use_inotify": False,
        "max_workers": 2,
        "incomplete_timeout_seconds": 5.0,
        "min_free_gb": 0.0,
        **automation_overrides,
    }
    cfg = AppConfig.model_validate(
        {
            "paths": {
                "input": data / "inbox",
                "output": data / "photos",
                "staging": data / "staging",
                "retention": data / "retention",
                "duplicates": data / "duplicates",
            },
            "automation": auto,
            "live_photo": {"hwaccel": "none"},
        }
    )
    store.save(cfg)
    return store, cfg


def test_v1_sqlite_migrates_in_place_without_data_loss(tmp_path):
    db_path = tmp_path / "state.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT NOT NULL UNIQUE,
            source_path TEXT NOT NULL,
            status TEXT NOT NULL,
            marks INTEGER NOT NULL DEFAULT 0,
            outputs_json TEXT NOT NULL DEFAULT '[]',
            retained_path TEXT,
            message TEXT,
            error TEXT,
            started_at TEXT,
            finished_at TEXT,
            elapsed_seconds REAL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO jobs (fingerprint, source_path, status, created_at, updated_at)
        VALUES ('fp1', '/in/a.MP4', 'succeeded', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00'),
               ('fp2', '/in/b.MP4', 'running', '2026-11-02T00:00:00+00:00', '2026-11-02T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    store = StateStore(db_path)
    try:
        j1 = store.get(1)
        j2 = store.get(2)
        assert j1 is not None and j1["status"] == "succeeded"
        assert j2 is not None and j2["status"] == "failed" and j2["failure_kind"] == "interrupted"
        metrics = store.summary_metrics()
        assert metrics["total_jobs"] == 2
    finally:
        store.close()


def test_worker_fast_regular_duplicate_waiting_recovery_and_stuck_visibility(tmp_path):
    store, cfg = _make_config(tmp_path, incomplete_timeout_seconds=60.0)
    state = StateStore(tmp_path / "state.sqlite")
    worker = Worker(store, state)
    inbox = cfg.paths.input

    try:
        # 1. Valid Sony MP4 organizes via zero-subprocess fast path (no exiftool needed!)
        valid = inbox / "C1540.MP4"
        valid.write_bytes(_sony_mp4("2026-12-05T20:19:40+08:00"))
        worker._scan(cfg, manual_full=False, targeted_retries=set())

        expected_out = cfg.paths.output / "2026/12/05/2026-12-05_20-19-40.MP4"
        assert expected_out.exists()
        assert not valid.exists()
        latest = state.latest(5)
        assert latest[0]["status"] == "succeeded"
        assert "meta_sony_xml" in latest[0]["stage_timings"]

        # 2. Exact duplicate goes to duplicates folder
        dup = inbox / "C1540_copy.MP4"
        dup.write_bytes(_sony_mp4("2026-12-05T20:19:40+08:00"))
        worker._scan(cfg, manual_full=False, targeted_retries=set())
        assert not dup.exists()
        assert state.latest(1)[0]["status"] == "duplicate"

        # 3. Incomplete MP4 enters waiting backoff instead of failing immediately
        partial = inbox / "C1599.MP4"
        partial.write_bytes(_truncated_mp4())
        worker._scan(cfg, manual_full=False, targeted_retries=set())
        st = worker.status()
        assert st["inbox_waiting_count"] == 1
        assert st["inbox_stuck_count"] == 0
        assert len(state.failed_jobs()) == 0

        # 4. Once FTP finishes uploading the file, it auto-recovers and succeeds!
        partial.write_bytes(_sony_mp4("2026-12-06T10:00:00+08:00"))
        os.utime(partial, (time.time() - 1, time.time() - 1))
        worker._scan(cfg, manual_full=False, targeted_retries=set())
        assert (cfg.paths.output / "2026/12/06/2026-12-06_10-00-00.MP4").exists()
        assert worker.status()["inbox_waiting_count"] == 0

        # 5. Permanently truncated file on manual scan fails and stays visible even after a newer good file succeeds
        broken1 = inbox / "C1496.MP4"
        broken2 = inbox / "C1525.MP4"
        broken1.write_bytes(_truncated_mp4())
        broken2.write_bytes(_truncated_mp4())
        worker._scan(cfg, manual_full=True, targeted_retries=set())
        assert worker.status()["inbox_stuck_count"] == 2

        # Newer valid file succeeds -> stuck count & alert MUST NOT be wiped out!
        newer = inbox / "C1600.MP4"
        newer.write_bytes(_sony_mp4("2026-12-06T11:00:00+08:00"))
        worker._scan(cfg, manual_full=False, targeted_retries=set())
        assert (cfg.paths.output / "2026/12/06/2026-12-06_11-00-00.MP4").exists()
        status_after = worker.status()
        assert status_after["inbox_stuck_count"] == 2
        assert status_after["last_error"] is not None

        # 6. Targeted retry retries ONLY broken1 (attempts increments on broken1, NOT broken2)
        failed = {Path(j["source_path"]).name: j for j in state.failed_jobs()}
        j1_id = failed["C1496.MP4"]["id"]
        j2_id = failed["C1525.MP4"]["id"]
        j1_before = state.get(j1_id)["attempts"]
        j2_before = state.get(j2_id)["attempts"]

        worker._scan(cfg, manual_full=False, targeted_retries={broken1})
        assert state.get(j1_id)["attempts"] == j1_before + 1
        assert state.get(j2_id)["attempts"] == j2_before

        # 7. Quarantine removes broken1 cleanly and reduces stuck count to 1
        q_path = worker.quarantine_job(j1_id)
        assert q_path.exists() and not broken1.exists()
        assert state.get(j1_id)["status"] == "quarantined"
        assert worker.status()["inbox_stuck_count"] == 1
    finally:
        worker.stop()
        state.close()


def test_web_api_filters_quarantine_and_health_filter(tmp_path):
    store, cfg = _make_config(tmp_path, enabled=False)
    broken = cfg.paths.input / "C1525.MP4"
    broken.write_bytes(_truncated_mp4())

    with TestClient(create_app(store.path, tmp_path / "state.sqlite", start_worker=False)) as client:
        worker = client.app.state.worker
        worker._scan(cfg, manual_full=True, targeted_retries=set())

        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["degraded"] is True
        assert health["inbox_stuck_count"] == 1

        metrics = client.get("/api/metrics")
        assert metrics.status_code == 200
        assert metrics.json()["inbox_stuck_count"] == 1

        failed_jobs = client.get("/api/jobs?status=failed").json()["jobs"]
        assert len(failed_jobs) == 1
        jid = failed_jobs[0]["id"]

        assert client.post(f"/api/jobs/{jid}/retry").status_code == 202
        assert client.post("/api/jobs/retry-failed").status_code == 202

        q_resp = client.post(f"/api/inbox/quarantine/{jid}")
        assert q_resp.status_code == 200
        assert q_resp.json()["quarantined"] is True
        assert client.get("/health").json()["degraded"] is False

    # Verify /health 200 log suppression filter
    flt = HealthAccessLogFilter()
    rec_ok = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s" %d', ("127.0.0.1", "GET /health HTTP/1.1", 200), None)
    rec_err = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s" %d', ("127.0.0.1", "GET /health HTTP/1.1", 503), None)
    rec_api = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s" %d', ("127.0.0.1", "GET /api/status HTTP/1.1", 200), None)
    assert flt.filter(rec_ok) is False
    assert flt.filter(rec_err) is True
    assert flt.filter(rec_api) is True
