"""PostgreSQL control-plane storage for the orchestrator (ADR-008, issue #923).

Tables live in the same PostgreSQL database as the work queue, namespaced
``orchestrator_*`` and created with additive ``CREATE TABLE IF NOT EXISTS``
/ guarded ``ALTER`` migrations (the #857 pattern). There is deliberately no
SQLite control-plane backend.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("rpaforge_orchestrator.store")


class OrchestratorStorageError(RuntimeError):
    """Raised when the PostgreSQL control plane cannot be initialized."""


def connect_postgres(dsn: str, *, autocommit: bool = False) -> Any:
    """Open a PostgreSQL connection via psycopg 2 or psycopg 3."""
    try:
        import psycopg2

        conn = psycopg2.connect(dsn)
        conn.autocommit = autocommit
        return conn
    except ImportError:
        try:
            import psycopg
        except ImportError as exc:
            raise OrchestratorStorageError(
                "PostgreSQL driver is required for the orchestrator "
                "control plane (install rpaforge-orchestrator[pg] / psycopg)"
            ) from exc
        return psycopg.connect(dsn, autocommit=autocommit)


class OrchestratorControlPlane:
    """Namespaced ``orchestrator_*`` schema and queries in the shared queue DB."""

    def __init__(self, dsn_or_connection: Any) -> None:
        if dsn_or_connection is None or (
            isinstance(dsn_or_connection, str) and not dsn_or_connection.strip()
        ):
            raise OrchestratorStorageError(
                "a PostgreSQL DSN is required for the orchestrator "
                "control plane (sqlite control-plane is not supported)"
            )
        self.dsn_or_connection = dsn_or_connection
        self._init_db()

    def _get_connection(self) -> Any:
        if isinstance(self.dsn_or_connection, str):
            return connect_postgres(self.dsn_or_connection)
        return self.dsn_or_connection

    @contextlib.contextmanager
    def _connection(self) -> Iterator[Any]:
        is_dsn = isinstance(self.dsn_or_connection, str)
        conn = self._get_connection()
        try:
            yield conn
        finally:
            if is_dsn:
                with contextlib.suppress(Exception):
                    conn.close()

    def _init_db(self) -> None:
        """Apply additive, namespaced control-plane migrations."""
        conn: Any = None
        try:
            with self._connection() as active:
                conn = active
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS orchestrator_meta (
                            key VARCHAR(128) PRIMARY KEY,
                            value TEXT NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL
                        )
                        """
                    )
                conn.commit()
        except Exception as exc:
            if conn is not None and not isinstance(self.dsn_or_connection, str):
                with contextlib.suppress(Exception):
                    conn.rollback()
            raise OrchestratorStorageError(
                f"PostgreSQL control-plane initialization failed: "
                f"{exc.__class__.__name__}: {exc}"
            ) from exc

    def ping(self) -> bool:
        """Whether the control-plane database answers ``SELECT 1``."""
        try:
            with self._connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    row = cur.fetchone()
                if isinstance(self.dsn_or_connection, str):
                    conn.rollback()
                return bool(row and row[0] == 1)
        except Exception:
            logger.warning("Control-plane ping failed", exc_info=True)
            return False

    def set_meta(self, key: str, value: str) -> None:
        """Upsert one control-plane metadata entry."""
        now = datetime.now(timezone.utc)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO orchestrator_meta (key, value, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (key) DO UPDATE
                    SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                    """,
                    (key, value, now),
                )
            conn.commit()

    def get_meta(self, key: str) -> str | None:
        """Read one control-plane metadata entry, or ``None``."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT value FROM orchestrator_meta WHERE key = %s", (key,)
                )
                row = cur.fetchone()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return None if row is None else str(row[0])

    def stats(self) -> dict[str, Any]:
        """Control-plane counters for ``GET /metrics``."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM orchestrator_meta")
                row = cur.fetchone()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return {
            "backend": "postgres",
            "reachable": True,
            "meta_entries": int(row[0]) if row else 0,
        }
