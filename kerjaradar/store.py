"""SQLite storage. The only module that writes to the database (docs/SPEC.md §4).

One connection guarded by a lock is the single writer. Every multi-row change runs in one
`BEGIN IMMEDIATE` transaction.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .scoring import Job, ScoreResult, utc_now_iso

SCHEMA_VERSION = 1

# Each entry upgrades the schema from version N-1 to N inside one transaction.
MIGRATIONS: dict[int, Sequence[str]] = {
    1: (
        "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """CREATE TABLE searches (
          id TEXT PRIMARY KEY, name TEXT NOT NULL,
          keywords TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
          geo_id TEXT,
          posted_within TEXT NOT NULL DEFAULT 'day',
          work_modes TEXT NOT NULL DEFAULT '[]',
          experience_levels TEXT NOT NULL DEFAULT '[]',
          max_results INTEGER NOT NULL DEFAULT 10,
          preferences_json TEXT NOT NULL DEFAULT '{}',
          active INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE runs (
          id TEXT PRIMARY KEY, status TEXT NOT NULL, trigger TEXT NOT NULL,
          callback_url TEXT, error TEXT,
          callback_status TEXT, callback_attempts INTEGER NOT NULL DEFAULT 0, callback_error TEXT,
          created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
        )""",
        """CREATE TABLE run_items (
          id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
          position INTEGER NOT NULL,
          search_id TEXT REFERENCES searches(id),
          label TEXT NOT NULL DEFAULT '',
          search_url TEXT NOT NULL, max_results INTEGER NOT NULL DEFAULT 10,
          preferences_json TEXT NOT NULL DEFAULT '{}',
          status TEXT NOT NULL,
          found INTEGER NOT NULL DEFAULT 0, new INTEGER NOT NULL DEFAULT 0,
          error TEXT, started_at TEXT, finished_at TEXT
        )""",
        """CREATE TABLE jobs (
          id TEXT PRIMARY KEY,
          url TEXT NOT NULL, title TEXT NOT NULL, company TEXT NOT NULL,
          location TEXT NOT NULL DEFAULT '', work_mode TEXT NOT NULL DEFAULT '',
          description TEXT NOT NULL DEFAULT '', salary_min REAL, posted_at TEXT,
          content_hash TEXT NOT NULL,
          first_seen_at TEXT NOT NULL, first_seen_run_id TEXT NOT NULL, last_seen_at TEXT NOT NULL
        )""",
        """CREATE TABLE sightings (
          id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
          run_item_id TEXT NOT NULL REFERENCES run_items(id),
          search_id TEXT, rank INTEGER NOT NULL,
          is_new INTEGER NOT NULL, score INTEGER, score_version TEXT,
          reasons_json TEXT NOT NULL DEFAULT '[]', seen_at TEXT NOT NULL,
          UNIQUE(run_item_id, job_id)
        )""",
        """CREATE TABLE session_state (
          id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT NOT NULL, checked_at TEXT, detail TEXT
        )""",
        "CREATE INDEX idx_runs_status ON runs(status)",
        "CREATE INDEX idx_runs_created ON runs(created_at)",
        "CREATE INDEX idx_run_items_run ON run_items(run_id, position)",
        "CREATE INDEX idx_sightings_job ON sightings(job_id)",
        "CREATE INDEX idx_sightings_item ON sightings(run_item_id)",
        "CREATE INDEX idx_sightings_search ON sightings(search_id)",
        "INSERT INTO session_state (id, state) VALUES (1, 'unknown')",
    ),
}

ACTIVE_RUN_STATUSES = ("queued", "running")
SEARCH_LIST_FIELDS = ("work_modes", "experience_levels")


class StoreError(RuntimeError):
    pass


class NotFound(StoreError):
    pass


def new_id() -> str:
    return uuid.uuid4().hex


def content_hash(job: Job) -> str:
    content = "|".join((job.title, job.company, job.location, job.work_mode, job.description))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def to_utc_iso(value: str) -> str:
    """Parse an ISO-8601 timestamp and return it in the storage format (UTC, seconds, Z)."""
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path, *, clock: Callable[[], str] = utc_now_iso):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        try:
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def ping(self) -> bool:
        return self._query_one("SELECT 1") is not None

    def schema_version(self) -> int:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
            ).fetchone()
            if not exists:
                return 0
            row = self._conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
            return int(row["value"]) if row else 0

    def _migrate(self) -> None:
        target = max(MIGRATIONS)
        current = self.schema_version()
        if current > target:
            raise StoreError(f"database schema {current} is newer than this build ({target})")
        if current == target:
            return
        if current > 0:
            self._backup(current)
        for version in range(current + 1, target + 1):
            with self.transaction() as conn:
                for statement in MIGRATIONS[version]:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(version),),
                )

    def _backup(self, version: int) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = self.path.with_name(f"{self.path.name}.v{version}.{stamp}.bak")
        destination = sqlite3.connect(target)
        try:
            with self._lock:
                self._conn.backup(destination)
        finally:
            destination.close()
        return target

    # ------------------------------------------------------------------ searches

    def create_search(self, data: dict[str, Any]) -> dict[str, Any]:
        now = self._clock()
        search_id = new_id()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO searches (id, name, keywords, location, geo_id, posted_within, work_modes, "
                "experience_levels, max_results, preferences_json, active, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    search_id,
                    data["name"],
                    data["keywords"],
                    data.get("location", ""),
                    data.get("geo_id"),
                    data.get("posted_within", "day"),
                    json.dumps(list(data.get("work_modes") or [])),
                    json.dumps(list(data.get("experience_levels") or [])),
                    int(data.get("max_results", 10)),
                    json.dumps(data.get("preferences") or {}),
                    1 if data.get("active", True) else 0,
                    now,
                    now,
                ),
            )
        return self.get_search(search_id)

    def get_search(self, search_id: str) -> dict[str, Any]:
        row = self._query_one("SELECT * FROM searches WHERE id = ?", (search_id,))
        if row is None:
            raise NotFound(f"search {search_id} not found")
        return self._search_dict(row)

    def list_searches(self, active: bool | None = None) -> list[dict[str, Any]]:
        if active is None:
            rows = self._query("SELECT * FROM searches ORDER BY created_at, rowid")
        else:
            rows = self._query("SELECT * FROM searches WHERE active = ? ORDER BY created_at, rowid", (1 if active else 0,))
        return [self._search_dict(row) for row in rows]

    def update_search(self, search_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        columns = {
            "name": "name", "keywords": "keywords", "location": "location", "geo_id": "geo_id",
            "posted_within": "posted_within", "work_modes": "work_modes",
            "experience_levels": "experience_levels", "max_results": "max_results",
            "preferences": "preferences_json", "active": "active",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in changes.items():
            if key not in columns:
                raise StoreError(f"unknown search field {key}")
            if key in SEARCH_LIST_FIELDS:
                value = json.dumps(list(value or []))
            elif key == "preferences":
                value = json.dumps(value or {})
            elif key == "active":
                value = 1 if value else 0
            assignments.append(f"{columns[key]} = ?")
            values.append(value)
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM searches WHERE id = ?", (search_id,)).fetchone() is None:
                raise NotFound(f"search {search_id} not found")
            if assignments:
                assignments.append("updated_at = ?")
                values.extend([self._clock(), search_id])
                conn.execute(f"UPDATE searches SET {', '.join(assignments)} WHERE id = ?", values)
        return self.get_search(search_id)

    @staticmethod
    def _search_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "keywords": row["keywords"],
            "location": row["location"],
            "geo_id": row["geo_id"],
            "posted_within": row["posted_within"],
            "work_modes": json.loads(row["work_modes"]),
            "experience_levels": json.loads(row["experience_levels"]),
            "max_results": row["max_results"],
            "preferences": json.loads(row["preferences_json"]),
            "active": bool(row["active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ------------------------------------------------------------------ runs

    def create_run(
        self,
        *,
        trigger: str,
        items: Sequence[dict[str, Any]],
        callback_url: str | None = None,
    ) -> str:
        """Create a queued run and its items. Each item: search_id, label, search_url, max_results, preferences."""
        run_id = new_id()
        now = self._clock()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO runs (id, status, trigger, callback_url, created_at) VALUES (?, 'queued', ?, ?, ?)",
                (run_id, trigger, callback_url, now),
            )
            for position, item in enumerate(items):
                conn.execute(
                    "INSERT INTO run_items (id, run_id, position, search_id, label, search_url, max_results, "
                    "preferences_json, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')",
                    (
                        new_id(),
                        run_id,
                        position,
                        item.get("search_id"),
                        item.get("label", ""),
                        item["search_url"],
                        int(item.get("max_results", 10)),
                        json.dumps(item.get("preferences") or {}),
                    ),
                )
        return run_id

    def active_run_id(self) -> str | None:
        row = self._query_one(
            "SELECT id FROM runs WHERE status IN ('queued', 'running') ORDER BY created_at LIMIT 1"
        )
        return row["id"] if row else None

    def last_run_started_at(self, ignore_statuses: Sequence[str] = ()) -> str | None:
        placeholders = ",".join("?" for _ in ignore_statuses) or "''"
        row = self._query_one(
            f"SELECT MAX(started_at) AS started FROM runs WHERE started_at IS NOT NULL "
            f"AND status NOT IN ({placeholders})",
            tuple(ignore_statuses),
        )
        return row["started"] if row and row["started"] else None

    def mark_run_started(self, run_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE runs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
                (self._clock(), run_id),
            )

    def run_items(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT ri.*, s.name AS search_name FROM run_items ri LEFT JOIN searches s ON s.id = ri.search_id "
            "WHERE ri.run_id = ? ORDER BY ri.position",
            (run_id,),
        )
        return [self._item_dict(row) for row in rows]

    def mark_item_started(self, item_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE run_items SET status = 'running', started_at = ? WHERE id = ?",
                (self._clock(), item_id),
            )

    def finish_item(self, item_id: str, status: str, error: str | None = None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE run_items SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                (status, error, self._clock(), item_id),
            )

    def record_item_results(
        self,
        *,
        run_id: str,
        item_id: str,
        search_id: str | None,
        jobs: Sequence[Job],
        score: Callable[[Job], ScoreResult],
        status: str = "completed",
        error: str | None = None,
    ) -> tuple[int, int]:
        """Upsert jobs, write sightings and finish the item atomically. Returns (found, new).

        `first_seen_at` and `first_seen_run_id` are written once, when the job is first inserted.
        A sighting is new when the job was first seen in this run.
        """
        now = self._clock()
        found = new = 0
        with self.transaction() as conn:
            for rank, job in enumerate(jobs, start=1):
                job_id = job.stable_job_id
                if not job_id:
                    continue
                existing = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if existing is None:
                    merged = replace(job, first_seen_at=now)
                    conn.execute(
                        "INSERT INTO jobs (id, url, title, company, location, work_mode, description, salary_min, "
                        "posted_at, content_hash, first_seen_at, first_seen_run_id, last_seen_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                        (
                            job_id, merged.canonical_url, merged.title, merged.company, merged.location,
                            merged.work_mode, merged.description, merged.salary_min, content_hash(merged),
                            now, run_id, now,
                        ),
                    )
                    is_new = True
                else:
                    merged = Job(
                        title=job.title or existing["title"],
                        company=job.company or existing["company"],
                        location=job.location or existing["location"],
                        work_mode=job.work_mode or existing["work_mode"],
                        description=job.description or existing["description"],
                        canonical_url=job.canonical_url or existing["url"],
                        stable_job_id=job_id,
                        salary_min=job.salary_min if job.salary_min is not None else existing["salary_min"],
                        first_seen_at=existing["first_seen_at"],
                    )
                    conn.execute(
                        "UPDATE jobs SET url = ?, title = ?, company = ?, location = ?, work_mode = ?, "
                        "description = ?, salary_min = ?, content_hash = ?, last_seen_at = ? WHERE id = ?",
                        (
                            merged.canonical_url, merged.title, merged.company, merged.location, merged.work_mode,
                            merged.description, merged.salary_min, content_hash(merged), now, job_id,
                        ),
                    )
                    is_new = existing["first_seen_run_id"] == run_id
                result = score(merged)
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO sightings (id, job_id, run_item_id, search_id, rank, is_new, score, "
                    "score_version, reasons_json, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_id(), job_id, item_id, search_id, rank, 1 if is_new else 0,
                        result.score, result.version, json.dumps(result.reasons), now,
                    ),
                ).rowcount
                if inserted:
                    found += 1
                    new += 1 if is_new else 0
            conn.execute(
                "UPDATE run_items SET status = ?, error = ?, found = ?, new = ?, finished_at = ? WHERE id = ?",
                (status, error, found, new, now, item_id),
            )
        return found, new

    def skip_pending_items(self, run_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE run_items SET status = 'skipped', finished_at = ? WHERE run_id = ? AND status = 'queued'",
                (self._clock(), run_id),
            )

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, error = ?, finished_at = ?, started_at = COALESCE(started_at, ?) "
                "WHERE id = ?",
                (status, error, self._clock(), self._clock(), run_id),
            )

    def set_callback_result(self, run_id: str, status: str, attempts: int, error: str | None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE runs SET callback_status = ?, callback_attempts = ?, callback_error = ? WHERE id = ?",
                (status, attempts, error, run_id),
            )

    def recover_interrupted(self) -> list[dict[str, Any]]:
        """Mark queued/running runs `interrupted` (startup). Returns the affected runs."""
        now = self._clock()
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT id, callback_url FROM runs WHERE status IN ('queued', 'running')"
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE run_items SET status = 'interrupted', finished_at = ? WHERE run_id = ? AND status = 'running'",
                    (now, row["id"]),
                )
                conn.execute(
                    "UPDATE run_items SET status = 'skipped', finished_at = ? WHERE run_id = ? AND status = 'queued'",
                    (now, row["id"]),
                )
                conn.execute(
                    "UPDATE runs SET status = 'interrupted', finished_at = ?, "
                    "error = COALESCE(error, 'service restarted while the run was active') WHERE id = ?",
                    (now, row["id"]),
                )
        return [{"id": row["id"], "callback_url": row["callback_url"]} for row in rows]

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self._query_one("SELECT * FROM runs WHERE id = ?", (run_id,))
        if row is None:
            raise NotFound(f"run {run_id} not found")
        run = self._run_dict(row)
        run["items"] = [self._public_item(item) for item in self.run_items(run_id)]
        return run

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._query("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))
        return [self._run_dict(row) for row in rows]

    def _run_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        totals = self._query_one(
            "SELECT COUNT(DISTINCT s.job_id) AS found, "
            "COUNT(DISTINCT CASE WHEN s.is_new = 1 THEN s.job_id END) AS new "
            "FROM sightings s JOIN run_items ri ON ri.id = s.run_item_id WHERE ri.run_id = ?",
            (row["id"],),
        )
        return {
            "id": row["id"],
            "status": row["status"],
            "trigger": row["trigger"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "error": row["error"],
            "totals": {"found": totals["found"] if totals else 0, "new": totals["new"] if totals else 0},
            "callback": {
                "requested": bool(row["callback_url"]),
                "status": row["callback_status"],
                "attempts": row["callback_attempts"],
                "error": row["callback_error"],
            },
        }

    def run_callback_url(self, run_id: str) -> str | None:
        row = self._query_one("SELECT callback_url FROM runs WHERE id = ?", (run_id,))
        return row["callback_url"] if row else None

    @staticmethod
    def _item_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "position": row["position"],
            "search_id": row["search_id"],
            "search_name": row["search_name"] or row["label"],
            "search_url": row["search_url"],
            "max_results": row["max_results"],
            "preferences": json.loads(row["preferences_json"]),
            "status": row["status"],
            "found": row["found"],
            "new": row["new"],
            "error": row["error"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    @staticmethod
    def _public_item(item: dict[str, Any]) -> dict[str, Any]:
        return {
            key: item[key]
            for key in (
                "id", "search_id", "search_name", "status", "found", "new", "error",
                "search_url", "started_at", "finished_at",
            )
        }

    # ------------------------------------------------------------------ jobs

    def list_jobs(
        self,
        *,
        score_version: str,
        run_id: str | None = None,
        search_id: str | None = None,
        only_new: bool = False,
        since: str | None = None,
        min_score: int | None = None,
        limit: int = 20,
        include_description: bool = False,
    ) -> list[dict[str, Any]]:
        conditions = ["s.score_version = ?"]
        params: list[Any] = [score_version]
        if run_id:
            conditions.append("ri.run_id = ?")
            params.append(run_id)
        if search_id:
            conditions.append("s.search_id = ?")
            params.append(search_id)
        if only_new:
            conditions.append("s.is_new = 1")
        if min_score is not None:
            conditions.append("s.score >= ?")
            params.append(min_score)
        outer = ["ranked.rn = 1"]
        if since:
            outer.append("j.first_seen_at >= ?")
            params.append(since)
        params.append(limit)
        rows = self._query(
            f"""
            WITH ranked AS (
              SELECT s.*, ri.run_id, ri.label,
                     ROW_NUMBER() OVER (PARTITION BY s.job_id ORDER BY s.score DESC, s.seen_at DESC) AS rn
              FROM sightings s JOIN run_items ri ON ri.id = s.run_item_id
              WHERE {' AND '.join(conditions)}
            )
            SELECT j.*, ranked.is_new, ranked.score, ranked.score_version, ranked.reasons_json,
                   ranked.search_id, ranked.run_id, COALESCE(se.name, ranked.label) AS search_name
            FROM ranked
            JOIN jobs j ON j.id = ranked.job_id
            LEFT JOIN searches se ON se.id = ranked.search_id
            WHERE {' AND '.join(outer)}
            ORDER BY ranked.score DESC, j.first_seen_at DESC, j.id
            LIMIT ?
            """,
            params,
        )
        jobs = []
        for row in rows:
            job = self._job_dict(row, include_description)
            job.update(
                {
                    "is_new": bool(row["is_new"]),
                    "score": row["score"],
                    "score_version": row["score_version"],
                    "reasons": json.loads(row["reasons_json"]),
                    "search_id": row["search_id"],
                    "search_name": row["search_name"],
                    "run_id": row["run_id"],
                }
            )
            jobs.append(job)
        return jobs

    def get_job(self, job_id: str) -> dict[str, Any]:
        row = self._query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if row is None:
            raise NotFound(f"job {job_id} not found")
        job = self._job_dict(row, include_description=True)
        job["last_seen_at"] = row["last_seen_at"]
        sightings = self._query(
            "SELECT s.*, ri.run_id, COALESCE(se.name, ri.label) AS search_name FROM sightings s "
            "JOIN run_items ri ON ri.id = s.run_item_id LEFT JOIN searches se ON se.id = s.search_id "
            "WHERE s.job_id = ? ORDER BY s.seen_at DESC, s.rank",
            (job_id,),
        )
        job["sightings"] = [
            {
                "run_id": s["run_id"],
                "search_id": s["search_id"],
                "search_name": s["search_name"],
                "rank": s["rank"],
                "is_new": bool(s["is_new"]),
                "score": s["score"],
                "score_version": s["score_version"],
                "reasons": json.loads(s["reasons_json"]),
                "seen_at": s["seen_at"],
            }
            for s in sightings
        ]
        return job

    @staticmethod
    def _job_dict(row: sqlite3.Row, include_description: bool) -> dict[str, Any]:
        job = {
            "id": row["id"],
            "url": row["url"],
            "title": row["title"],
            "company": row["company"],
            "location": row["location"],
            "work_mode": row["work_mode"],
            "salary_min": row["salary_min"],
            "posted_at": row["posted_at"],
            "first_seen_at": row["first_seen_at"],
        }
        if include_description:
            job["description"] = row["description"]
        return job

    # ------------------------------------------------------------------ session

    def get_session_state(self) -> dict[str, Any]:
        row = self._query_one("SELECT state, checked_at, detail FROM session_state WHERE id = 1")
        if row is None:
            return {"state": "unknown", "checked_at": None, "detail": None}
        return {"state": row["state"], "checked_at": row["checked_at"], "detail": row["detail"]}

    def set_session_state(self, state: str, detail: str | None = None, *, checked: bool = True) -> None:
        with self.transaction() as conn:
            if checked:
                conn.execute(
                    "UPDATE session_state SET state = ?, detail = ?, checked_at = ? WHERE id = 1",
                    (state, detail, self._clock()),
                )
            else:
                conn.execute("UPDATE session_state SET state = ?, detail = ? WHERE id = 1", (state, detail))
