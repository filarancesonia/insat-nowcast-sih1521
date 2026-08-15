"""The catalog: a SQLite record of every frame we have, tried to get, or are missing.

Why a catalog at all, when the files are on disk? Because "what do we have?" is asked
constantly by later modules and answering it by walking a directory of 10^4-10^5 files is
slow. More importantly, the catalog records things the filesystem cannot:

* frames we *attempted* and failed to fetch, with the reason and attempt count
* frames we know should exist but do not have (gaps) - M2 and M3 need this to avoid
  building training samples across a hole in the record
* the checksum and validation verdict for each stored file

Every write is a single transaction and every insert is idempotent, so a crashed run can
simply be re-run.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from .naming import ProductId

SCHEMA_VERSION = 1


class FrameStatus(str, Enum):
    """Lifecycle of one expected frame."""

    PRESENT = "present"      # stored and validated
    MISSING = "missing"      # expected by the schedule, not yet acquired
    FAILED = "failed"        # acquisition attempted and gave up
    QUARANTINED = "quarantined"  # acquired but failed validation
    SKIPPED = "skipped"      # deliberately not wanted (e.g. outside study period)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS frames (
    product_key   TEXT NOT NULL,   -- e.g. 3DIMG_L1B_STD
    satellite     TEXT NOT NULL,
    sensor        TEXT NOT NULL,
    level         TEXT NOT NULL,
    qualifier     TEXT NOT NULL,
    timestamp     TEXT NOT NULL,   -- ISO-8601 UTC
    filename      TEXT NOT NULL,
    status        TEXT NOT NULL,
    relative_path TEXT,
    size_bytes    INTEGER,
    sha256        TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    validation    TEXT,            -- 'ok', or a short reason
    source        TEXT,            -- which provider supplied it
    first_seen    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (product_key, timestamp)
);

CREATE INDEX IF NOT EXISTS idx_frames_status    ON frames(status);
CREATE INDEX IF NOT EXISTS idx_frames_time      ON frames(timestamp);
CREATE INDEX IF NOT EXISTS idx_frames_key_time  ON frames(product_key, timestamp);
CREATE UNIQUE INDEX IF NOT EXISTS idx_frames_sha
    ON frames(sha256) WHERE sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS runs (
    run_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at   TEXT,
    mode       TEXT NOT NULL,
    provider   TEXT NOT NULL,
    requested  INTEGER NOT NULL DEFAULT 0,
    acquired   INTEGER NOT NULL DEFAULT 0,
    skipped    INTEGER NOT NULL DEFAULT 0,
    failed     INTEGER NOT NULL DEFAULT 0,
    notes      TEXT
);
"""


@dataclass(frozen=True, slots=True)
class FrameRecord:
    """One row of the frames table."""

    product: ProductId
    status: FrameStatus
    relative_path: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    attempts: int = 0
    last_error: str | None = None
    validation: str | None = None
    source: str | None = None

    @property
    def is_usable(self) -> bool:
        """True when downstream modules may read this frame."""
        return self.status is FrameStatus.PRESENT


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _now() -> str:
    return _iso(datetime.now(timezone.utc))


class Catalog:
    """SQLite-backed frame catalog.

    Usable as a context manager::

        with Catalog(path) as catalog:
            catalog.mark_present(...)
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(str(self.path), isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.executescript(_SCHEMA)
        self._connection.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self._check_schema_version()

    def _check_schema_version(self) -> None:
        row = self._connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        found = int(row["value"]) if row else SCHEMA_VERSION
        if found != SCHEMA_VERSION:
            raise RuntimeError(
                f"catalog at {self.path} has schema version {found}, this code expects "
                f"{SCHEMA_VERSION}. Delete the catalog and run 'reindex' to rebuild it "
                "from the raw store."
            )

    # -- lifecycle ---------------------------------------------------------------------

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "Catalog":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._connection.execute("BEGIN")
        try:
            yield self._connection
        except Exception:
            self._connection.execute("ROLLBACK")
            raise
        else:
            self._connection.execute("COMMIT")

    # -- writing -----------------------------------------------------------------------

    def _product_key(self, product: ProductId) -> str:
        return f"{product.satellite}{product.sensor}_{product.level}_{product.qualifier}"

    def upsert(
        self,
        product: ProductId,
        status: FrameStatus,
        *,
        relative_path: str | None = None,
        size_bytes: int | None = None,
        sha256: str | None = None,
        last_error: str | None = None,
        validation: str | None = None,
        source: str | None = None,
        increment_attempts: bool = False,
    ) -> None:
        """Insert or update one frame row.

        ``attempts`` only ever increases, and ``first_seen`` is preserved, so repeated
        runs build up an honest history rather than overwriting it.
        """
        now = _now()
        self._connection.execute(
            """
            INSERT INTO frames (
                product_key, satellite, sensor, level, qualifier, timestamp, filename,
                status, relative_path, size_bytes, sha256, attempts, last_error,
                validation, source, first_seen, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(product_key, timestamp) DO UPDATE SET
                status        = excluded.status,
                relative_path = COALESCE(excluded.relative_path, frames.relative_path),
                size_bytes    = COALESCE(excluded.size_bytes,    frames.size_bytes),
                sha256        = COALESCE(excluded.sha256,        frames.sha256),
                attempts      = frames.attempts + ?,
                last_error    = excluded.last_error,
                validation    = COALESCE(excluded.validation,    frames.validation),
                source        = COALESCE(excluded.source,        frames.source),
                updated_at    = excluded.updated_at
            """,
            (
                self._product_key(product),
                product.satellite,
                product.sensor,
                product.level,
                product.qualifier,
                _iso(product.timestamp),
                product.filename,
                status.value,
                relative_path,
                size_bytes,
                sha256,
                1 if increment_attempts else 0,
                last_error,
                validation,
                source,
                now,
                now,
                1 if increment_attempts else 0,
            ),
        )

    def mark_present(
        self,
        product: ProductId,
        *,
        relative_path: str,
        size_bytes: int,
        sha256: str,
        validation: str = "ok",
        source: str | None = None,
    ) -> None:
        self.upsert(
            product,
            FrameStatus.PRESENT,
            relative_path=relative_path,
            size_bytes=size_bytes,
            sha256=sha256,
            validation=validation,
            source=source,
            last_error=None,
        )

    def mark_missing(self, product: ProductId) -> None:
        """Record an expected-but-absent frame, without clobbering a present one."""
        if self.get(product) is None:
            self.upsert(product, FrameStatus.MISSING)

    def mark_failed(self, product: ProductId, error: str, *, source: str | None = None) -> None:
        self.upsert(
            product,
            FrameStatus.FAILED,
            last_error=error[:1000],
            source=source,
            increment_attempts=True,
        )

    def mark_quarantined(self, product: ProductId, reason: str) -> None:
        self.upsert(
            product,
            FrameStatus.QUARANTINED,
            validation=reason[:500],
            last_error=reason[:1000],
        )

    def mark_skipped(self, product: ProductId, reason: str = "") -> None:
        self.upsert(product, FrameStatus.SKIPPED, last_error=reason or None)

    # -- reading -----------------------------------------------------------------------

    def _row_to_record(self, row: sqlite3.Row) -> FrameRecord:
        product = ProductId(
            satellite=row["satellite"],
            sensor=row["sensor"],
            level=row["level"],
            qualifier=row["qualifier"],
            timestamp=datetime.fromisoformat(row["timestamp"]),
        )
        return FrameRecord(
            product=product,
            status=FrameStatus(row["status"]),
            relative_path=row["relative_path"],
            size_bytes=row["size_bytes"],
            sha256=row["sha256"],
            attempts=row["attempts"],
            last_error=row["last_error"],
            validation=row["validation"],
            source=row["source"],
        )

    def get(self, product: ProductId) -> FrameRecord | None:
        row = self._connection.execute(
            "SELECT * FROM frames WHERE product_key = ? AND timestamp = ?",
            (self._product_key(product), _iso(product.timestamp)),
        ).fetchone()
        return self._row_to_record(row) if row else None

    def has(self, product: ProductId) -> bool:
        """True when the frame is already stored and validated."""
        record = self.get(product)
        return record is not None and record.status is FrameStatus.PRESENT

    def query(
        self,
        *,
        product_key: str | None = None,
        status: FrameStatus | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[FrameRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if product_key:
            clauses.append("product_key = ?")
            params.append(product_key)
        if status:
            clauses.append("status = ?")
            params.append(status.value)
        if start:
            clauses.append("timestamp >= ?")
            params.append(_iso(start))
        if end:
            clauses.append("timestamp <= ?")
            params.append(_iso(end))
        sql = "SELECT * FROM frames"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY timestamp"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [self._row_to_record(r) for r in self._connection.execute(sql, params)]

    def counts_by_status(self, product_key: str | None = None) -> dict[str, int]:
        sql = "SELECT status, COUNT(*) AS n FROM frames"
        params: tuple[object, ...] = ()
        if product_key:
            sql += " WHERE product_key = ?"
            params = (product_key,)
        sql += " GROUP BY status"
        return {row["status"]: row["n"] for row in self._connection.execute(sql, params)}

    def product_keys(self) -> list[str]:
        return [
            row["product_key"]
            for row in self._connection.execute(
                "SELECT DISTINCT product_key FROM frames ORDER BY product_key"
            )
        ]

    def coverage(self, product_key: str) -> dict[str, object]:
        """Summary of what we hold for one stream. Used by the ``status`` command."""
        row = self._connection.execute(
            """
            SELECT COUNT(*) AS expected,
                   SUM(status = 'present') AS present,
                   SUM(status = 'missing') AS missing,
                   SUM(status = 'failed') AS failed,
                   SUM(status = 'quarantined') AS quarantined,
                   MIN(timestamp) AS first_ts,
                   MAX(timestamp) AS last_ts,
                   SUM(COALESCE(size_bytes, 0)) AS bytes
            FROM frames WHERE product_key = ?
            """,
            (product_key,),
        ).fetchone()
        expected = row["expected"] or 0
        present = row["present"] or 0
        return {
            "product_key": product_key,
            "expected": expected,
            "present": present,
            "missing": row["missing"] or 0,
            "failed": row["failed"] or 0,
            "quarantined": row["quarantined"] or 0,
            "completeness": (present / expected) if expected else 0.0,
            "first": row["first_ts"],
            "last": row["last_ts"],
            "bytes": row["bytes"] or 0,
        }

    def find_by_sha256(self, sha256: str) -> FrameRecord | None:
        row = self._connection.execute(
            "SELECT * FROM frames WHERE sha256 = ?", (sha256,)
        ).fetchone()
        return self._row_to_record(row) if row else None

    # -- runs --------------------------------------------------------------------------

    def start_run(self, mode: str, provider: str) -> int:
        cursor = self._connection.execute(
            "INSERT INTO runs (started_at, mode, provider) VALUES (?, ?, ?)",
            (_now(), mode, provider),
        )
        return int(cursor.lastrowid or 0)

    def finish_run(
        self,
        run_id: int,
        *,
        requested: int,
        acquired: int,
        skipped: int,
        failed: int,
        notes: str = "",
    ) -> None:
        self._connection.execute(
            """
            UPDATE runs SET ended_at = ?, requested = ?, acquired = ?, skipped = ?,
                            failed = ?, notes = ?
            WHERE run_id = ?
            """,
            (_now(), requested, acquired, skipped, failed, notes[:2000], run_id),
        )

    def recent_runs(self, limit: int = 10) -> list[dict[str, object]]:
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (limit,)
            )
        ]

    # -- maintenance -------------------------------------------------------------------

    def forget(self, products: Iterable[ProductId]) -> int:
        """Delete rows. Only used by ``reindex``; never during normal ingestion."""
        removed = 0
        for product in products:
            cursor = self._connection.execute(
                "DELETE FROM frames WHERE product_key = ? AND timestamp = ?",
                (self._product_key(product), _iso(product.timestamp)),
            )
            removed += cursor.rowcount
        return removed

    def clear(self) -> None:
        self._connection.execute("DELETE FROM frames")
