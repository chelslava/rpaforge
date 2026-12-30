"""Abstract interface for work queue storage backends."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from rpaforge.queues.models import QueueItem, QueueItemStatus, QueuePriority


@runtime_checkable
class QueueStore(Protocol):
    """Protocol for transactional queue storage engines."""

    def add_item(
        self,
        queue_name: str,
        payload: dict[str, Any],
        reference: str | None = None,
        priority: QueuePriority | str = QueuePriority.NORMAL,
        defer_until: str | None = None,
        max_retries: int = 3,
    ) -> QueueItem:
        """Add a single item to the queue."""

    def add_bulk_items(
        self,
        queue_name: str,
        items: list[dict[str, Any]],
    ) -> list[QueueItem]:
        """Add multiple items atomically to the queue."""

    def get_next_item(
        self,
        queue_name: str,
        timeout_seconds: float = 30.0,
        lock_timeout: float = 300.0,
    ) -> QueueItem | None:
        """Fetch and lock the next eligible item according to priority and FIFO order."""

    def set_item_status(
        self,
        item_id: str,
        status: QueueItemStatus | str = QueueItemStatus.SUCCESSFUL,
        error_message: str | None = None,
        retry: bool = True,
    ) -> QueueItem:
        """Update the status of a processed queue item, with retry / dead-letter handling."""

    def postpone_item(
        self,
        item_id: str,
        defer_seconds: float = 300.0,
    ) -> QueueItem:
        """Postpone an item by releasing its lock and setting defer_until."""

    def get_queue_stats(self, queue_name: str) -> dict[str, int]:
        """Return counts of items in each status for the queue."""

    def requeue_dead_letter(
        self,
        queue_name: str,
        item_id: str | None = None,
    ) -> int:
        """Re-queue DeadLetter items back to New status."""

    def list_items(
        self,
        queue_name: str,
        limit: int = 20,
        status: str | None = None,
    ) -> list[QueueItem]:
        """Return recent items of a queue, newest first (issue #877).

        With ``status`` set, only items in that status are returned.
        """
        raise NotImplementedError

    def get_queue_policy(self, queue_name: str) -> dict[str, Any] | None:
        """Return stored dead-letter policy dict, or ``None`` (issue #897)."""

    def set_queue_policy(
        self, queue_name: str, policy: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate and upsert a per-queue dead-letter policy (issue #897)."""

    def delete_queue_policy(self, queue_name: str) -> bool:
        """Remove a dead-letter policy (issue #897)."""

    def claim_dead_letter_notification(
        self, item_id: str, queue_name: str
    ) -> QueueItem | None:
        """Atomically claim one notification for a dead-letter transition."""

    def auto_requeue_dead_letter(
        self,
        item_id: str,
        queue_name: str,
        max_requeues: int,
        defer_seconds: float = 0.0,
    ) -> QueueItem | None:
        """Atomically auto-requeue one DeadLetter item within budget."""

    def expire_dead_letter(self, item_id: str, queue_name: str) -> QueueItem | None:
        """Atomically transition one DeadLetter item to ``Expired``."""
