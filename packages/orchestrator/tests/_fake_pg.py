"""Conformance fake PostgreSQL connection for orchestrator tests (issue #923).

CI has no PostgreSQL service, so tests share one :class:`FakePgDatabase`
across many :class:`FakePgConnection` sessions and interpret exactly the SQL
shapes :mod:`rpaforge_orchestrator` issues — including session-level
``pg_try_advisory_lock`` / ``pg_advisory_unlock`` semantics: a lock is held
by one open session and released automatically when that session closes or
drops. A DSN-gated e2e in ``test_orchestrator_leader.py`` runs the same
acceptance against a real server when ``RPAFORGE_TEST_PG_DSN`` is set.
"""

from __future__ import annotations

import re
import threading
from typing import Any


class FakePgDatabase:
    """Shared in-memory stand-in for one PostgreSQL database."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tables: set[str] = set()
        self.meta: dict[str, tuple[str, Any]] = {}
        self.runners: dict[str, dict[str, Any]] = {}
        self.advisory_locks: dict[int, int] = {}
        self.sessions: dict[int, FakePgConnection] = {}
        self._next_session = 0

    def connect(self) -> FakePgConnection:
        with self.lock:
            self._next_session += 1
            conn = FakePgConnection(self, self._next_session)
            self.sessions[conn.session_id] = conn
            return conn

    def drop_session(self, session_id: int) -> None:
        """Simulate a server-side/network session drop (crash/failover test)."""
        with self.lock:
            conn = self.sessions.get(session_id)
        if conn is not None:
            conn.drop()


class FakePgConnection:
    """One PostgreSQL session; closing/dropping releases its advisory locks."""

    def __init__(self, db: FakePgDatabase, session_id: int) -> None:
        self.db = db
        self.session_id = session_id
        self.autocommit = True
        self.closed = False
        self.broken = False

    def cursor(self) -> FakePgCursor:
        return FakePgCursor(self)

    def commit(self) -> None:
        self._ensure_open()

    def rollback(self) -> None:
        self._ensure_open()

    def close(self) -> None:
        self._release()

    def drop(self) -> None:
        self.broken = True
        self._release()

    def _release(self) -> None:
        with self.db.lock:
            self.closed = True
            held = [
                key
                for key, holder in self.db.advisory_locks.items()
                if holder == self.session_id
            ]
            for key in held:
                del self.db.advisory_locks[key]
            self.db.sessions.pop(self.session_id, None)

    def _ensure_open(self) -> None:
        if self.closed or self.broken:
            raise RuntimeError("PostgreSQL session is closed")


class FakePgCursor:
    """Executes the orchestrator's SQL statements against ``FakePgDatabase``."""

    def __init__(self, conn: FakePgConnection) -> None:
        self._conn = conn
        self._result: list[tuple[Any, ...]] = []

    def execute(self, query: str, params: Any = None) -> None:
        self._conn._ensure_open()
        self._result = []
        norm = re.sub(r"\s+", " ", query).strip()
        args = tuple(params or ())
        db = self._conn.db

        if norm.startswith("CREATE TABLE IF NOT EXISTS orchestrator_meta"):
            with db.lock:
                db.tables.add("orchestrator_meta")
            return

        if norm.startswith("CREATE TABLE IF NOT EXISTS orchestrator_runners"):
            with db.lock:
                db.tables.add("orchestrator_runners")
            return

        if norm.startswith("CREATE INDEX IF NOT EXISTS idx_orchestrator_runners"):
            return

        if norm == "SELECT 1":
            self._result = [(1,)]
            return

        if norm == "SELECT pg_try_advisory_lock(%s)":
            key = int(args[0])
            with db.lock:
                holder = db.advisory_locks.get(key)
                if holder is None or holder not in db.sessions:
                    db.advisory_locks[key] = self._conn.session_id
                self._result = [(db.advisory_locks[key] == self._conn.session_id,)]
            return

        if norm == "SELECT pg_advisory_unlock(%s)":
            key = int(args[0])
            with db.lock:
                released = db.advisory_locks.get(key) == self._conn.session_id
                if released:
                    del db.advisory_locks[key]
                self._result = [(released,)]
            return

        if norm.startswith("INSERT INTO orchestrator_meta"):
            key, value, updated_at = args
            with db.lock:
                assert "orchestrator_meta" in db.tables, (
                    "orchestrator_meta not migrated"
                )
                db.meta[key] = (value, updated_at)
            return

        if norm.startswith("SELECT value FROM orchestrator_meta WHERE key = %s"):
            with db.lock:
                entry = db.meta.get(args[0])
            self._result = [(entry[0],)] if entry is not None else []
            return

        if norm == "SELECT COUNT(*) FROM orchestrator_meta":
            with db.lock:
                self._result = [(len(db.meta),)]
            return

        if norm.startswith("INSERT INTO orchestrator_runners"):
            (
                runner_id,
                host,
                queue_name,
                version,
                capabilities,
                first_seen,
                last_seen,
            ) = args
            with db.lock:
                assert "orchestrator_runners" in db.tables, "runners not migrated"
                existing = db.runners.get(runner_id)
                db.runners[runner_id] = {
                    "id": runner_id,
                    "host": host,
                    "queue_name": queue_name,
                    "version": version,
                    "capabilities": capabilities,
                    "first_seen": (
                        existing["first_seen"] if existing is not None else first_seen
                    ),
                    "last_seen": last_seen,
                }
            return

        if norm.startswith("SELECT id, host, queue_name, version, capabilities"):
            with db.lock:
                rows = list(db.runners.values())
            if "WHERE id = %s" in norm:
                rows = [r for r in rows if r["id"] == args[0]]
            else:
                assert "ORDER BY last_seen DESC, id ASC" in norm
                rows.sort(key=lambda r: r["id"])
                rows.sort(key=lambda r: r["last_seen"], reverse=True)
            self._result = [
                (
                    r["id"],
                    r["host"],
                    r["queue_name"],
                    r["version"],
                    r["capabilities"],
                    r["first_seen"],
                    r["last_seen"],
                )
                for r in rows
            ]
            return

        raise AssertionError(f"unsupported SQL shape: {norm}")

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._result)

    def __enter__(self) -> FakePgCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None
