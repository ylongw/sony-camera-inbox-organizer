from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


SCHEMA_VERSION = 2


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StateStore:
    """Thread-safe SQLite job repository with pooled thread-local connections and automatic schema migration."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._connections_lock = threading.Lock()
        self._all_connections: list[sqlite3.Connection] = []
        self._write_lock = threading.RLock()
        self._initialize()

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA temp_store=MEMORY")
        self._local.conn = conn
        with self._connections_lock:
            self._all_connections.append(conn)
        return conn

    def close(self) -> None:
        with self._connections_lock:
            conns = list(self._all_connections)
            self._all_connections.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")

    def _initialize(self) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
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
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS jobs_updated_at ON jobs(updated_at DESC)")
                # Idempotent v2 column migrations (100% compatible with existing v0.1.0 state.sqlite)
                existing_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
                }
                migrations = [
                    ("failure_kind", "ALTER TABLE jobs ADD COLUMN failure_kind TEXT NOT NULL DEFAULT ''"),
                    ("file_size", "ALTER TABLE jobs ADD COLUMN file_size INTEGER NOT NULL DEFAULT 0"),
                    ("stage_timings_json", "ALTER TABLE jobs ADD COLUMN stage_timings_json TEXT NOT NULL DEFAULT '{}'"),
                    ("job_kind", "ALTER TABLE jobs ADD COLUMN job_kind TEXT NOT NULL DEFAULT ''"),
                ]
                for col, ddl in migrations:
                    if col not in existing_cols:
                        conn.execute(ddl)
                conn.execute("CREATE INDEX IF NOT EXISTS jobs_status_updated ON jobs(status, updated_at DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS jobs_source_path ON jobs(source_path)")
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

                now = utc_now()
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed',
                        failure_kind = 'interrupted',
                        error = 'worker stopped before completion',
                        finished_at = ?,
                        updated_at = ?
                    WHERE status = 'running'
                    """,
                    (now, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def find_fingerprint(self, fingerprint: str) -> dict | None:
        row = self._conn().execute(
            "SELECT * FROM jobs WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        return self._row(row)

    def start(self, fingerprint: str, source_path: Path, *, file_size: int = 0) -> int:
        now = utc_now()
        with self._write_lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO jobs (
                        fingerprint, source_path, status, file_size, started_at, attempts,
                        created_at, updated_at
                    ) VALUES (?, ?, 'running', ?, ?, 1, ?, ?)
                    ON CONFLICT(fingerprint) DO UPDATE SET
                        source_path = excluded.source_path,
                        status = 'running',
                        marks = 0,
                        outputs_json = '[]',
                        retained_path = NULL,
                        message = NULL,
                        error = NULL,
                        failure_kind = '',
                        file_size = excluded.file_size,
                        stage_timings_json = '{}',
                        job_kind = '',
                        started_at = excluded.started_at,
                        finished_at = NULL,
                        elapsed_seconds = NULL,
                        attempts = jobs.attempts + 1,
                        updated_at = excluded.updated_at
                    """,
                    (fingerprint, str(source_path), file_size, now, now, now),
                )
                row = conn.execute(
                    "SELECT id FROM jobs WHERE fingerprint = ?", (fingerprint,)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        assert row is not None
        return int(row["id"])

    def finish(
        self,
        job_id: int,
        status: str,
        *,
        marks: int = 0,
        outputs: list[str] | None = None,
        retained_path: str | None = None,
        message: str | None = None,
        error: str | None = None,
        failure_kind: str = "",
        job_kind: str = "",
        stage_timings: dict[str, float] | None = None,
        elapsed_seconds: float | None = None,
    ) -> None:
        now = utc_now()
        with self._write_lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        marks = ?,
                        outputs_json = ?,
                        retained_path = ?,
                        message = ?,
                        error = ?,
                        failure_kind = ?,
                        job_kind = ?,
                        stage_timings_json = ?,
                        finished_at = ?,
                        elapsed_seconds = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        marks,
                        json.dumps(outputs or [], ensure_ascii=False),
                        retained_path,
                        message,
                        error,
                        failure_kind,
                        job_kind,
                        json.dumps(stage_timings or {}, ensure_ascii=False),
                        now,
                        elapsed_seconds,
                        now,
                        job_id,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def mark_quarantined(self, job_id: int, quarantine_path: Path) -> None:
        now = utc_now()
        with self._write_lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'quarantined',
                        retained_path = ?,
                        message = 'Moved to quarantine',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (str(quarantine_path), now, job_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def latest(
        self,
        limit: int = 50,
        *,
        status: str | None = None,
        live_only: bool = False,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list[object] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if live_only:
            clauses.append("marks > 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn().execute(
            f"SELECT * FROM jobs {where} ORDER BY updated_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._row(row) for row in rows if row is not None]

    def get(self, job_id: int) -> dict | None:
        row = self._conn().execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return self._row(row)

    def failed_jobs(self) -> list[dict]:
        rows = self._conn().execute(
            "SELECT * FROM jobs WHERE status = 'failed' ORDER BY updated_at DESC, id DESC"
        ).fetchall()
        return [self._row(row) for row in rows if row is not None]

    def summary_metrics(self) -> dict[str, object]:
        conn = self._conn()
        counts = {
            row["status"]: int(row["cnt"])
            for row in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
            ).fetchall()
        }
        reg = conn.execute(
            "SELECT COUNT(*) AS cnt, AVG(elapsed_seconds) AS avg_s FROM jobs "
            "WHERE status = 'succeeded' AND marks = 0 AND elapsed_seconds IS NOT NULL"
        ).fetchone()
        live = conn.execute(
            "SELECT COUNT(*) AS cnt, SUM(marks) AS total_marks, AVG(elapsed_seconds) AS avg_s "
            "FROM jobs WHERE status = 'succeeded' AND marks > 0 AND elapsed_seconds IS NOT NULL"
        ).fetchone()
        recent_reg = conn.execute(
            "SELECT AVG(elapsed_seconds) AS avg_s FROM ("
            "  SELECT elapsed_seconds FROM jobs "
            "  WHERE status = 'succeeded' AND marks = 0 AND elapsed_seconds IS NOT NULL "
            "  ORDER BY id DESC LIMIT 20"
            ")"
        ).fetchone()
        return {
            "counts": counts,
            "total_jobs": sum(counts.values()),
            "regular_succeeded": int(reg["cnt"] or 0),
            "regular_avg_seconds": round(float(reg["avg_s"]), 4) if reg["avg_s"] is not None else None,
            "regular_recent20_avg_seconds": (
                round(float(recent_reg["avg_s"]), 4) if recent_reg["avg_s"] is not None else None
            ),
            "live_photo_succeeded": int(live["cnt"] or 0),
            "live_photo_total_marks": int(live["total_marks"] or 0),
            "live_photo_avg_seconds": (
                round(float(live["avg_s"]), 2) if live["avg_s"] is not None else None
            ),
        }

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        value = dict(row)
        value["outputs"] = json.loads(value.pop("outputs_json", "[]") or "[]")
        value["stage_timings"] = json.loads(value.pop("stage_timings_json", "{}") or "{}")
        return value
