"""État des déchargements (SQLite) : tout ce qu'il faut pour reprendre après une coupure."""
import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL, kind TEXT, folder TEXT NOT NULL, targets TEXT NOT NULL,
  fingerprint TEXT NOT NULL, theia_folder TEXT, metadata TEXT NOT NULL, created REAL NOT NULL, copied_at REAL,
  copy_state TEXT NOT NULL,          -- queued, running, done, failed, cancelled
  upload_state TEXT NOT NULL,        -- none, pending, running, waiting, done, failed, cancelled
  error TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY, job INTEGER NOT NULL REFERENCES jobs(id), path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
  media INTEGER NOT NULL, chosen INTEGER NOT NULL DEFAULT 0, sha256 TEXT, upload_id TEXT, sent INTEGER NOT NULL DEFAULT 0, asset_id TEXT, asset_code TEXT,
  described INTEGER NOT NULL DEFAULT 0, error TEXT, UNIQUE (job, path));
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def all(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args)]

    def one(self, sql: str, *args) -> dict | None:
        return next(iter(self.all(sql, *args)), None)

    def run(self, sql: str, *args) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def update(self, table: str, row_id: int, **values) -> None:
        assert table in ("jobs", "files")
        self.run(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?", *values.values(), row_id)

    def recover(self) -> None:
        """Au démarrage : ce qui tournait à l'arrêt est remis en file."""
        self.run("UPDATE jobs SET copy_state = 'queued' WHERE copy_state = 'running'")
        self.run("UPDATE jobs SET upload_state = 'pending', next_try = 0 WHERE upload_state IN ('running', 'waiting')")

    def add(self, *, name: str, source: str, kind: str | None, folder: str, targets: list[str], fingerprint: str, theia_folder: str | None,
            metadata: dict, chosen: set[str], files: list) -> int:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                job = self._db.execute(
                    "INSERT INTO jobs (name, source, kind, folder, targets, fingerprint, theia_folder, metadata, created, copy_state, upload_state) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
                    (name, source, kind, folder, json.dumps(targets), fingerprint, theia_folder, json.dumps(metadata), time.time(),
                     "pending" if chosen else "none")).lastrowid
                self._db.executemany("INSERT INTO files (job, path, size, mtime_ns, media, chosen) VALUES (?, ?, ?, ?, ?, ?)",
                                     [(job, f.path, f.size, f.mtime_ns, int(f.media), int(f.path in chosen)) for f in files])
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return job

    def job(self, job_id: int) -> dict | None:
        row = self.one("SELECT * FROM jobs WHERE id = ?", job_id)
        if row:
            row["targets"], row["metadata"] = json.loads(row["targets"]), json.loads(row["metadata"])
        return row

    def files(self, job_id: int) -> list[dict]:
        return self.all("SELECT * FROM files WHERE job = ? ORDER BY path", job_id)

    def summary(self) -> list[dict]:
        rows = self.all("""
            SELECT j.id, j.name, j.source, j.kind, j.folder, j.targets, j.created, j.copied_at, j.copy_state, j.upload_state, j.error, j.next_try,
              COUNT(f.id) AS files, COALESCE(SUM(f.size), 0) AS size, COALESCE(SUM(f.sha256 IS NOT NULL), 0) AS files_copied,
              COALESCE(SUM(CASE WHEN f.sha256 IS NOT NULL THEN f.size END), 0) AS copied, COALESCE(SUM(f.media), 0) AS sendable, COALESCE(SUM(f.chosen), 0) AS medias,
              COALESCE(SUM(CASE WHEN f.chosen THEN f.size END), 0) AS upload_size, COALESCE(SUM(f.asset_id IS NOT NULL), 0) AS medias_sent,
              COALESCE(SUM(f.sent), 0) AS sent
            FROM jobs j LEFT JOIN files f ON f.job = j.id GROUP BY j.id ORDER BY j.id DESC LIMIT 100""")
        for r in rows:
            r["targets"] = json.loads(r["targets"])
        return rows
