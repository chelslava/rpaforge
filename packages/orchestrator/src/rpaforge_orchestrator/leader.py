"""PostgreSQL advisory-lock leader election (ADR-008, issue #923).

Uses **session-level** advisory locks (``pg_try_advisory_lock``) on a
dedicated autocommit connection per candidate:

- exactly one candidate holding an open session on a lock key gets ``True``;
- while leader, a periodic ``SELECT 1`` verifies the session is still alive;
  if the connection drops, leadership is cleared **before** reconnecting
  (fail-safe: a partitioned candidate never keeps acting as leader);
- when the process stops or crashes, PostgreSQL releases session-level
  advisory locks automatically on disconnect, and a follower acquires the
  lock on its next poll.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from rpaforge_orchestrator.store import connect_postgres

logger = logging.getLogger("rpaforge_orchestrator.leader")

#: Default advisory-lock key ("RPA_ORCH" in ASCII hex; fits signed bigint).
DEFAULT_LEADER_LOCK_KEY = 0x5250415F4F524348


class PgAdvisoryLeader:
    """Background leader-election loop over a PostgreSQL session advisory lock."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        lock_key: int = DEFAULT_LEADER_LOCK_KEY,
        poll_interval: float = 2.0,
        reconnect_delay: float = 1.0,
        connect: Callable[[], Any] | None = None,
        on_change: Callable[[bool], None] | None = None,
    ) -> None:
        if connect is None and (not dsn or not dsn.strip()):
            raise ValueError("PgAdvisoryLeader requires a PostgreSQL DSN")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self._dsn = dsn
        self._connect_factory = connect
        self._lock_key = int(lock_key)
        self._poll_interval = float(poll_interval)
        self._reconnect_delay = max(0.05, float(reconnect_delay))
        self._on_change = on_change
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._is_leader = False
        self._leader_since: str | None = None
        self._last_error: str | None = None
        self._held_conn: Any = None

    @property
    def lock_key(self) -> int:
        return self._lock_key

    @property
    def is_leader(self) -> bool:
        """Whether this candidate currently holds the advisory lock."""
        with self._state_lock:
            return self._is_leader

    def snapshot(self) -> dict[str, Any]:
        """Thread-safe status document for health/metrics endpoints."""
        with self._state_lock:
            return {
                "lock_key": self._lock_key,
                "is_leader": self._is_leader,
                "leader_since": self._leader_since,
                "last_error": self._last_error,
            }

    def start(self, ready_timeout: float = 2.0) -> None:
        """Start the background election loop (idempotent).

        Waits up to ``ready_timeout`` seconds for the first election attempt
        (success, follower verdict, or connection error) so callers such as
        ``build_server`` observe an initialized leadership state on return.
        """
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="rpaforge-orchestrator-leader",
                daemon=True,
            )
            self._thread.start()
        if ready_timeout > 0:
            self._ready.wait(timeout=ready_timeout)

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the loop, release the advisory lock and close the session."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def try_acquire_once(self) -> bool:
        """Single non-blocking election attempt (also used by tests/tools).

        Holds the acquired session open until :meth:`release_once` or
        :meth:`stop` is called.
        """
        conn = self._new_connection()
        try:
            acquired = self._try_lock(conn)
            if not acquired:
                conn.close()
                return False
        except Exception:
            with contextlib.suppress(Exception):
                conn.close()
            raise
        self._held_conn = conn
        self._set_leader(True)
        return True

    def release_once(self) -> None:
        """Release a lock taken via :meth:`try_acquire_once`."""
        conn = self._held_conn
        self._held_conn = None
        if conn is not None:
            with contextlib.suppress(Exception):
                self._unlock(conn)
            with contextlib.suppress(Exception):
                conn.close()
        self._set_leader(False)

    def _new_connection(self) -> Any:
        if self._connect_factory is not None:
            return self._connect_factory()
        assert self._dsn is not None
        return connect_postgres(self._dsn, autocommit=True)

    def _try_lock(self, conn: Any) -> bool:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (self._lock_key,))
            row = cur.fetchone()
        return bool(row and row[0])

    def _unlock(self, conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (self._lock_key,))

    def _keepalive(self, conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()

    def _set_leader(
        self,
        value: bool,
        error: str | None = None,
        *,
        clear_error: bool = False,
    ) -> None:
        changed = False
        with self._state_lock:
            if value:
                if self._leader_since is None:
                    self._leader_since = datetime.now(timezone.utc).isoformat()
                self._last_error = None
            else:
                self._leader_since = None
                if error is not None:
                    self._last_error = error
                elif clear_error:
                    self._last_error = None
            if self._is_leader != value:
                self._is_leader = value
                changed = True
        if changed and self._on_change is not None:
            with contextlib.suppress(Exception):
                self._on_change(value)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                conn = None
                try:
                    conn = self._new_connection()
                    while not self._stop.is_set():
                        acquired = self._try_lock(conn)
                        self._ready.set()
                        if not acquired:
                            self._set_leader(False)
                            self._stop.wait(self._poll_interval)
                            continue
                        self._set_leader(True)
                        # Hold the session: keepalive until stopped or broken.
                        while not self._stop.wait(self._poll_interval):
                            self._keepalive(conn)
                        break
                except Exception as exc:  # noqa: BLE001 - election loop must survive
                    self._ready.set()
                    self._set_leader(False, error=f"{exc.__class__.__name__}: {exc}")
                    logger.warning("Leader-election connection error: %s", exc)
                finally:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            conn.close()
                    self._set_leader(False)
                if not self._stop.is_set():
                    self._stop.wait(self._reconnect_delay)
        finally:
            self._ready.set()
