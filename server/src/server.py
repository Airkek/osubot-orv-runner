import os
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException


class RenderBroker:
    def __init__(self, directory: Path, lease_seconds=None, retention_seconds=900):
        self.directory = directory
        self.lease_seconds = lease_seconds or int(os.getenv("JOB_LEASE_SECONDS", "120"))
        if self.lease_seconds < 3:
            raise ValueError("JOB_LEASE_SECONDS must be at least 3")
        self.retention_seconds = retention_seconds
        self.max_attempts = int(os.getenv("JOB_MAX_ATTEMPTS", "3"))
        self.timeout_seconds = int(os.getenv("JOB_TIMEOUT_SECONDS", "1800"))
        if self.max_attempts < 1 or self.timeout_seconds < 1:
            raise ValueError("Job attempts and timeout must be positive")

    @contextmanager
    def database(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.directory / "jobs.sqlite3")
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        directory TEXT NOT NULL,
                        skin TEXT,
                        custom_skin INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'render\nin queue',
                        token TEXT,
                        lease_until REAL,
                        claimed_at REAL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        expires_at REAL
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS workers (
                        id TEXT PRIMARY KEY,
                        last_seen REAL NOT NULL
                    )
                """)
                connection.execute("BEGIN IMMEDIATE")
                yield connection
        finally:
            connection.close()

    async def start_render(self, replay_path, config_path, skin, custom_skin):
        directory = self.directory / "jobs" / uuid.uuid4().hex
        directory.mkdir(parents=True)
        try:
            shutil.move(replay_path, directory / "replay.osr")
            shutil.move(config_path, directory / "config.json")
            with self.database() as db:
                cursor = db.execute(
                    "INSERT INTO jobs(directory, skin, custom_skin) VALUES (?, ?, ?)",
                    (str(directory), skin, custom_skin),
                )
                return cursor.lastrowid
        except BaseException:
            shutil.rmtree(directory)
            raise

    def claim(self, worker_id=None):
        self.maintain()
        with self.database() as db:
            if worker_id is not None:
                self._touch_worker(db, worker_id)
            row = db.execute(
                "SELECT * FROM jobs WHERE status = 'render\nin queue' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            db.execute(
                "UPDATE jobs SET status = 'render', token = ?, lease_until = ?, claimed_at = ?, attempts = attempts + 1 WHERE id = ?",
                (token, time.time() + self.lease_seconds, time.time(), row["id"]),
            )
            return {
                "renderID": row["id"],
                "leaseToken": token,
                "leaseSeconds": self.lease_seconds,
                "timeoutSeconds": self.timeout_seconds,
                "skin": row["skin"],
                "customSkin": bool(row["custom_skin"]),
            }

    def _job(self, db, render_id, token):
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (render_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Job not found")
        if (
            row["token"] != token
            or row["status"] != "render"
            or row["lease_until"] <= time.time()
            or row["claimed_at"] + self.timeout_seconds <= time.time()
        ):
            raise HTTPException(409, "Job lease lost")
        return row

    @staticmethod
    def _touch_worker(db, worker_id):
        db.execute(
            "INSERT INTO workers(id, last_seen) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen",
            (worker_id, time.time()),
        )

    def disconnect_worker(self, worker_id):
        with self.database() as db:
            db.execute("DELETE FROM workers WHERE id = ?", (worker_id,))

    def has_active_workers(self):
        with self.database() as db:
            return (
                db.execute(
                    "SELECT 1 FROM workers WHERE last_seen > ? LIMIT 1",
                    (time.time() - self.lease_seconds,),
                ).fetchone()
                is not None
            )

    def heartbeat(self, render_id, token, worker_id=None):
        with self.database() as db:
            self._job(db, render_id, token)
            if worker_id is not None:
                self._touch_worker(db, worker_id)
            db.execute(
                "UPDATE jobs SET lease_until = ? WHERE id = ?",
                (time.time() + self.lease_seconds, render_id),
            )

    def _requeue(self, db, row):
        status = "render\nin queue"
        if row["attempts"] >= self.max_attempts:
            status = (
                f"fail\nWorker lost or timed out after {self.max_attempts} attempts"
            )
            self._save_failure(row, status, "")
        db.execute(
            "UPDATE jobs SET status = ?, token = NULL, lease_until = NULL WHERE id = ?",
            (status, row["id"]),
        )
        for path in Path(row["directory"]).glob("*.upload"):
            path.unlink(missing_ok=True)

    def release(self, render_id, token):
        with self.database() as db:
            row = self._job(db, render_id, token)
            self._requeue(db, row)

    def input_path(self, render_id, token, kind):
        with self.database() as db:
            row = self._job(db, render_id, token)
            return Path(row["directory"]) / (
                "replay.osr" if kind == "replay" else "config.json"
            )

    def upload_path(self, render_id, token):
        with self.database() as db:
            row = self._job(db, render_id, token)
            return Path(row["directory"]) / f"{token}.{uuid.uuid4().hex}.upload"

    def is_finished(self, render_id, token, status):
        with self.database() as db:
            row = db.execute("SELECT * FROM jobs WHERE id = ?", (render_id,)).fetchone()
            return row is not None and row["token"] == token and row["status"] == status

    def complete(self, render_id, token, upload_path):
        with self.database() as db:
            row = db.execute("SELECT * FROM jobs WHERE id = ?", (render_id,)).fetchone()
            if row is not None and row["token"] == token and row["status"] == "done":
                return
            row = self._job(db, render_id, token)
            directory = Path(row["directory"])
            upload_path.replace(directory / "result.mp4")
            db.execute(
                "UPDATE jobs SET status = 'done', expires_at = ? WHERE id = ?",
                (time.time() + self.retention_seconds, render_id),
            )

    def fail(self, render_id, token, error, log):
        status = f"fail\n{error}"
        if self.is_finished(render_id, token, status):
            return
        with self.database() as db:
            row = self._job(db, render_id, token)
            self._save_failure(row, error, log)
            db.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, render_id))

    def _save_failure(self, row, error, log):
        failure = self.directory / "failed_replays" / str(row["id"])
        failure.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(row["directory"]) / "replay.osr", failure / "replay.osr")
        (failure / "log.txt").write_text(f"{error}\n\n{log}")

    def get_status(self, render_id):
        self.maintain()
        with self.database() as db:
            row = db.execute(
                "SELECT status FROM jobs WHERE id = ?", (render_id,)
            ).fetchone()
            return row["status"] if row else "not found"

    def result_path(self, render_id):
        self.maintain()
        with self.database() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE id = ? AND status = 'done'", (render_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404)
            path = Path(row["directory"]) / "result.mp4"
            if not path.is_file():
                raise HTTPException(404)
            return path

    def maintain(self):
        with self.database() as db:
            now = time.time()
            db.execute(
                "DELETE FROM workers WHERE last_seen <= ?", (now - self.lease_seconds,)
            )
            for row in db.execute(
                "SELECT * FROM jobs WHERE status = 'render' AND (lease_until <= ? OR claimed_at <= ?)",
                (now, now - self.timeout_seconds),
            ).fetchall():
                self._requeue(db, row)
            for row in db.execute(
                "SELECT * FROM jobs WHERE expires_at <= ?", (now,)
            ).fetchall():
                shutil.rmtree(row["directory"], ignore_errors=True)
                db.execute("DELETE FROM jobs WHERE id = ?", (row["id"],))
