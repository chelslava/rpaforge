"""Server-side schedule ownership for the fleet orchestrator (ADR-008, issue #925).

Moves cron evaluation off N daemons (which each kept a local cursor and
double-fired on a shared queue) into the orchestrator:

- specs live in ``orchestrator_schedules`` (Postgres, managed via HTTP/CLI,
  no same-host filesystem adjacency);
- cursors live in ``orchestrator_schedule_state`` and each due window is
  claimed with a single atomic monotonic upsert;
- only the advisory-lock **leader** evaluates schedules; followers stay idle;
- cron parsing, ``skip``/``catch_up`` semantics and the 10000-occurrence
  catch-up bound are reused verbatim from :mod:`rpaforge.runner.schedules`.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from rpaforge.runner.logging import EventLogger
from rpaforge.runner.schedules import (
    MAX_CATCH_UP_OCCURRENCES,
    ScheduleConfigError,
    ScheduleSpec,
    parse_schedule_entry,
)
from rpaforge_orchestrator.leader import PgAdvisoryLeader
from rpaforge_orchestrator.store import OrchestratorControlPlane

logger = logging.getLogger("rpaforge_orchestrator.schedules")

#: Default seconds between scheduler ticks on the leader.
DEFAULT_SCHEDULE_POLL_INTERVAL = 5.0


class OrchestratorScheduleManager:
    """Leader-only cron evaluator backed by ``orchestrator_schedule_state``."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        control_plane: OrchestratorControlPlane | None = None,
        leader: PgAdvisoryLeader,
        queue_store: Any | None = None,
        poll_interval: float = DEFAULT_SCHEDULE_POLL_INTERVAL,
        clock: Callable[[], datetime] | None = None,
        event_logger: EventLogger | None = None,
    ) -> None:
        if control_plane is None and (not dsn or not dsn.strip()):
            raise ValueError("OrchestratorScheduleManager requires a PostgreSQL DSN")
        if poll_interval <= 0:
            raise ValueError("schedule poll_interval must be positive")
        self.control_plane = (
            control_plane
            if control_plane is not None
            else OrchestratorControlPlane(dsn)
        )
        self._dsn = dsn
        self._leader = leader
        self._queue_store = queue_store
        self._poll_interval = float(poll_interval)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        #: Record start for never-run schedules (matches single-host
        #: ScheduleManager: a fresh orchestrator waits for the next slot
        #: instead of replaying history).
        self.anchor = self._clock()
        self._event_logger = event_logger
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._enqueued_total = 0
        self._last_tick_at: str | None = None
        self._last_error: str | None = None

    @property
    def enqueued_total(self) -> int:
        with self._lock:
            return self._enqueued_total

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": True,
                "is_leader": self._leader.is_leader,
                "poll_interval_sec": self._poll_interval,
                "enqueued_total": self._enqueued_total,
                "last_tick_at": self._last_tick_at,
                "last_error": self._last_error,
            }

    def _get_queue_store(self) -> Any:
        if self._queue_store is None:
            if not self._dsn:
                raise RuntimeError("queue_store is required when no DSN is configured")
            from rpaforge.queues.postgres_store import PostgreSQLQueueStore

            self._queue_store = PostgreSQLQueueStore(self._dsn)
        return self._queue_store

    def tick(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Evaluate due schedules once; only the leader enqueues.

        Returns the list of enqueued item descriptors (empty on followers or
        when no occurrence is due / a peer already claimed the window).
        """
        if not self._leader.is_leader:
            return []
        current = now or self._clock()
        enqueued: list[dict[str, Any]] = []
        for row in self.control_plane.list_schedules():
            name = row["name"]
            try:
                spec = parse_schedule_entry(row, label=repr(name))
            except ScheduleConfigError as exc:
                logger.warning("Skipping invalid stored schedule %r: %s", name, exc)
                continue

            occurrences = self._occurrences_between(spec, current)
            if not occurrences:
                continue
            if spec.missed_run_policy == "skip" and len(occurrences) > 1:
                occurrences = [occurrences[-1]]

            # Atomic monotonic window claim: a racing orchestrator that
            # already advanced the cursor past ``current`` wins and our
            # upsert reports rowcount == 0 — no double-fire.
            if not self.control_plane.claim_schedule_window(spec.name, current):
                logger.info(
                    "schedule %s: window up to %s already claimed by a peer",
                    spec.name,
                    current.isoformat(),
                )
                continue

            queue_name = str(row["queue"])
            for occurrence in occurrences:
                item = self._get_queue_store().add_item(
                    queue_name,
                    payload={
                        "diagram_path": spec.diagram_path,
                        "variables": dict(spec.variables),
                    },
                    reference=spec.reference,
                    priority=spec.priority,
                )
                enqueued.append(
                    {
                        "schedule": spec.name,
                        "queue": queue_name,
                        "item_id": item.id,
                        "occurrence": occurrence.isoformat(),
                    }
                )
                logger.info(
                    "schedule %s: enqueued item=%s on queue=%s (occurrence %s)",
                    spec.name,
                    item.id,
                    queue_name,
                    occurrence.isoformat(),
                )
            if self._event_logger is not None:
                with contextlib.suppress(Exception):
                    self._event_logger.emit(
                        "orchestrator_schedule_enqueued",
                        schedule=spec.name,
                        queue=queue_name,
                        count=len(occurrences),
                    )

        with self._lock:
            self._enqueued_total += len(enqueued)
            self._last_tick_at = current.isoformat()
            self._last_error = None
        return enqueued

    def _occurrences_between(self, spec: ScheduleSpec, now: datetime) -> list[datetime]:
        """Cron occurrences in ``(window_start, now]`` (10000-occurrence cap)."""
        last_seen = self.control_plane.get_schedule_cursor(spec.name)
        window_start = last_seen if last_seen is not None else self.anchor
        if window_start.tzinfo is None:
            window_start = window_start.replace(tzinfo=now.tzinfo)

        occurrences: list[datetime] = []
        cursor: datetime = window_start
        for _ in range(MAX_CATCH_UP_OCCURRENCES):
            occurrence = spec.cron.next_after(cursor)
            if occurrence > now:
                break
            occurrences.append(occurrence)
            cursor = occurrence
        return occurrences

    def start(self) -> None:
        """Start the background tick loop (idempotent; followers stay idle)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="rpaforge-orchestrator-schedules",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the background tick loop."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.wait(self._poll_interval):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - scheduler loop must survive
                with self._lock:
                    self._last_error = f"{exc.__class__.__name__}: {exc}"
                logger.warning("Orchestrator schedule tick failed: %s", exc)
