"""PostgreSQL control-plane storage for the orchestrator (ADR-008, issue #923).

Tables live in the same PostgreSQL database as the work queue, namespaced
``orchestrator_*`` and created with additive ``CREATE TABLE IF NOT EXISTS``
/ guarded ``ALTER`` migrations (the #857 pattern). There is deliberately no
SQLite control-plane backend.
"""

from __future__ import annotations

import contextlib
import json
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
                    # Runner registry (ADR-008 block 2, issue #924). Column
                    # order is positional for every reader below.
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS orchestrator_runners (
                            id VARCHAR(128) PRIMARY KEY,
                            host VARCHAR(256) NOT NULL,
                            queue_name VARCHAR(128) NOT NULL,
                            version VARCHAR(64) NOT NULL,
                            capabilities TEXT NOT NULL,
                            first_seen TIMESTAMPTZ NOT NULL,
                            last_seen TIMESTAMPTZ NOT NULL
                        )
                        """
                    )
                    cur.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_orchestrator_runners_last_seen
                        ON orchestrator_runners (last_seen)
                        """
                    )
                    # Server-side schedules (ADR-008 block 1, issue #925):
                    # specs live in Postgres (no same-host file), cursors in
                    # orchestrator_schedule_state claimed via atomic upsert.
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS orchestrator_schedules (
                            name VARCHAR(128) PRIMARY KEY,
                            queue_name VARCHAR(128) NOT NULL,
                            spec TEXT NOT NULL,
                            created_at TIMESTAMPTZ NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL
                        )
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS orchestrator_schedule_state (
                            name VARCHAR(128) PRIMARY KEY,
                            last_enqueued TIMESTAMPTZ NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL
                        )
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS orchestrator_policies (
                            name VARCHAR(128) PRIMARY KEY,
                            manifest TEXT NOT NULL,
                            version BIGINT NOT NULL DEFAULT 1,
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

    def register_runner(
        self,
        *,
        runner_id: str,
        host: str,
        queue_name: str,
        version: str,
        capabilities: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Upsert one daemon heartbeat, preserving ``first_seen`` on conflict."""
        seen = now or datetime.now(timezone.utc)
        rendered_caps = json.dumps(capabilities, ensure_ascii=False, sort_keys=True)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO orchestrator_runners
                        (id, host, queue_name, version, capabilities,
                         first_seen, last_seen)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE
                    SET host = EXCLUDED.host,
                        queue_name = EXCLUDED.queue_name,
                        version = EXCLUDED.version,
                        capabilities = EXCLUDED.capabilities,
                        last_seen = EXCLUDED.last_seen
                    """,
                    (
                        runner_id,
                        host,
                        queue_name,
                        version,
                        rendered_caps,
                        seen,
                        seen,
                    ),
                )
                cur.execute(
                    """
                    SELECT id, host, queue_name, version, capabilities,
                           first_seen, last_seen
                    FROM orchestrator_runners
                    WHERE id = %s
                    """,
                    (runner_id,),
                )
                row = cur.fetchone()
            conn.commit()
        assert row is not None
        return self._runner_doc(row, now=seen, stale_after_sec=None)

    def list_runners(
        self,
        *,
        stale_after_sec: float = 90.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """List registered runners with SQL-computed liveness.

        Liveness (``last_seen >= now - stale_after_sec``) and ``age_sec``
        are computed against the database clock passed as ``now`` so driver
        timezone settings cannot skew the staleness window.
        """
        current = now or datetime.now(timezone.utc)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, host, queue_name, version, capabilities,
                           first_seen, last_seen
                    FROM orchestrator_runners
                    ORDER BY last_seen DESC, id ASC
                    """
                )
                rows = cur.fetchall()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        runners = [
            self._runner_doc(row, now=current, stale_after_sec=stale_after_sec)
            for row in rows
        ]
        alive = sum(1 for r in runners if r["alive"])
        return {
            "stale_after_sec": stale_after_sec,
            "total": len(runners),
            "alive": alive,
            "runners": runners,
        }

    def runner_counts(
        self, *, stale_after_sec: float = 90.0, now: datetime | None = None
    ) -> dict[str, int]:
        """Aggregate ``{total, alive}`` runner counters for ``GET /metrics``."""
        report = self.list_runners(stale_after_sec=stale_after_sec, now=now)
        return {"total": report["total"], "alive": report["alive"]}

    def upsert_schedule(
        self,
        *,
        name: str,
        queue_name: str,
        spec: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Insert or replace one server-side schedule spec."""
        ts = now or datetime.now(timezone.utc)
        rendered = json.dumps(spec, ensure_ascii=False, sort_keys=True)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO orchestrator_schedules
                        (name, queue_name, spec, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (name) DO UPDATE
                    SET queue_name = EXCLUDED.queue_name,
                        spec = EXCLUDED.spec,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (name, queue_name, rendered, ts, ts),
                )
            conn.commit()
        return {
            "name": name,
            "queue": queue_name,
            **spec,
            "updated_at": ts.isoformat(),
        }

    def delete_schedule(self, name: str) -> bool:
        """Delete one schedule spec; returns ``True`` when it existed."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM orchestrator_schedules WHERE name = %s", (name,)
                )
                removed = bool(cur.rowcount > 0)
            conn.commit()
        return removed

    def list_schedules(self) -> list[dict[str, Any]]:
        """All configured server-side schedules ordered by name."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT name, queue_name, spec, created_at, updated_at
                    FROM orchestrator_schedules
                    ORDER BY name ASC
                    """
                )
                rows = cur.fetchall()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return [self._schedule_doc(row) for row in rows]

    def schedule_count(self) -> int:
        """Number of configured server-side schedules."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM orchestrator_schedules")
                row = cur.fetchone()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return int(row[0]) if row else 0

    def get_schedule_cursor(self, name: str) -> datetime | None:
        """Last claimed window instant for ``name``, or ``None``."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT last_enqueued FROM orchestrator_schedule_state WHERE name = %s",
                    (name,),
                )
                row = cur.fetchone()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        if row is None:
            return None
        value = row[0]
        if isinstance(value, datetime):
            return (
                value
                if value.tzinfo is not None
                else value.replace(tzinfo=timezone.utc)
            )
        return datetime.fromisoformat(str(value))

    def claim_schedule_window(self, name: str, now: datetime) -> bool:
        """Atomically claim ``(last_enqueued, now]`` for ``name``.

        Single-statement upsert with a monotonic guard: two orchestrators
        racing on the same schedule serialize on the primary key, and the
        loser re-evaluates ``last_enqueued < EXCLUDED.last_enqueued`` against
        the winner's committed cursor and gets ``rowcount == 0``.
        """
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO orchestrator_schedule_state
                        (name, last_enqueued, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (name) DO UPDATE
                    SET last_enqueued = EXCLUDED.last_enqueued,
                        updated_at = EXCLUDED.updated_at
                    WHERE orchestrator_schedule_state.last_enqueued < EXCLUDED.last_enqueued
                    """,
                    (name, now, now),
                )
                claimed = bool(cur.rowcount == 1)
            if claimed:
                conn.commit()
            else:
                conn.rollback()
        return claimed

    def upsert_policy(
        self,
        *,
        name: str,
        manifest: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Insert or replace one named policy, incrementing ``version``."""
        ts = now or datetime.now(timezone.utc)
        rendered = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO orchestrator_policies
                        (name, manifest, version, updated_at)
                    VALUES (%s, %s, 1, %s)
                    ON CONFLICT (name) DO UPDATE
                    SET manifest = EXCLUDED.manifest,
                        version = orchestrator_policies.version + 1,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (name, rendered, ts),
                )
                cur.execute(
                    """
                    SELECT name, manifest, version, updated_at
                    FROM orchestrator_policies
                    WHERE name = %s
                    """,
                    (name,),
                )
                row = cur.fetchone()
            conn.commit()
        assert row is not None
        return self._policy_doc(row)

    def get_policy(self, name: str) -> dict[str, Any] | None:
        """Fetch one named policy record, or ``None`` when absent."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT name, manifest, version, updated_at
                    FROM orchestrator_policies
                    WHERE name = %s
                    """,
                    (name,),
                )
                row = cur.fetchone()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return None if row is None else self._policy_doc(row)

    def list_policies(self) -> list[dict[str, Any]]:
        """All registered policies ordered by name."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT name, manifest, version, updated_at
                    FROM orchestrator_policies
                    ORDER BY name ASC
                    """
                )
                rows = cur.fetchall()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return [self._policy_doc(row) for row in rows]

    def delete_policy(self, name: str) -> bool:
        """Delete one named policy; returns ``True`` when it existed."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM orchestrator_policies WHERE name = %s", (name,)
                )
                removed = bool(cur.rowcount > 0)
            conn.commit()
        return removed

    def policy_count(self) -> int:
        """Number of named policies in the registry."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM orchestrator_policies")
                row = cur.fetchone()
            if isinstance(self.dsn_or_connection, str):
                conn.rollback()
        return int(row[0]) if row else 0

    @staticmethod
    def _policy_doc(row: Any) -> dict[str, Any]:
        name, raw_manifest, version, updated_at = row
        manifest = (
            json.loads(raw_manifest)
            if isinstance(raw_manifest, str)
            else dict(raw_manifest)
        )
        return {
            "name": str(name),
            "manifest": manifest,
            "version": int(version),
            "updated_at": _iso(updated_at),
        }

    @staticmethod
    def _schedule_doc(row: Any) -> dict[str, Any]:
        name, queue_name, raw_spec, created_at, updated_at = row
        spec = json.loads(raw_spec) if isinstance(raw_spec, str) else dict(raw_spec)
        return {
            "name": str(name),
            "queue": str(queue_name),
            **spec,
            "created_at": _iso(created_at),
            "updated_at": _iso(updated_at),
        }

    @staticmethod
    def _runner_doc(
        row: Any,
        *,
        now: datetime,
        stale_after_sec: float | None,
    ) -> dict[str, Any]:
        (
            runner_id,
            host,
            queue_name,
            version,
            raw_caps,
            first_seen,
            last_seen,
        ) = row
        caps: dict[str, Any] = {}
        if isinstance(raw_caps, dict):
            caps = raw_caps
        elif raw_caps:
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                parsed = json.loads(raw_caps)
                if isinstance(parsed, dict):
                    caps = parsed
        aware_last = (
            last_seen
            if isinstance(last_seen, datetime) and last_seen.tzinfo is not None
            else (
                last_seen.replace(tzinfo=timezone.utc)
                if isinstance(last_seen, datetime)
                else now
            )
        )
        age_sec = max(0.0, (now - aware_last).total_seconds())
        alive = True if stale_after_sec is None else age_sec <= stale_after_sec
        return {
            "id": str(runner_id),
            "host": str(host),
            "queue": str(queue_name),
            "version": str(version),
            "capabilities": caps,
            "first_seen": _iso(first_seen),
            "last_seen": _iso(last_seen),
            "age_sec": round(age_sec, 3),
            "alive": alive,
        }


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
