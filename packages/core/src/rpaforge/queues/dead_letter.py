"""Dead-letter queue policies: auto-requeue, TTL expiry and notifications (issue #897).

Pure decision logic lives in :func:`decide_dead_letter`; persistence and atomic
per-item transitions live on the queue stores (SQLite and PostgreSQL parity).
:class:`DeadLetterPolicyEngine` ties them together and fans notifications out
to the runner event log (NDJSON), OpenTelemetry counter and webhook transport.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from rpaforge.observability import otel
from rpaforge.queues.models import QueueItem, QueueItemStatus

POLICY_FIELDS = frozenset(
    {"auto_requeue", "backoff_seconds", "ttl_seconds", "notify", "webhook_url"}
)
MAX_AUTO_REQUEUE = 1000
MAX_BACKOFF_SECONDS = 86400.0
MAX_BACKOFF_DELAY_SECONDS = 3600.0


class DeadLetterAction(str, Enum):
    """Action an evaluator should take on a DeadLetter item."""

    NONE = "none"
    REQUEUE = "requeue"
    EXPIRE = "expire"


def _validate_number(
    name: str, value: Any, *, minimum: float, strict_min: bool = False
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {type(value).__name__}")
    rendered = float(value)
    if rendered != rendered or rendered in (float("inf"), float("-inf")):
        raise ValueError(f"{name} must be finite")
    if strict_min and rendered <= minimum:
        raise ValueError(f"{name} must be > {minimum}")
    if not strict_min and rendered < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return rendered


@dataclass(frozen=True)
class DeadLetterPolicy:
    """Per-queue dead-letter policy configuration.

    - ``auto_requeue``: number of times a DeadLetter item is automatically
      requeued after landing in DeadLetter (0 disables auto-requeue). The item
      itself keeps ``dl_requeue_count`` across attempts and is left dead once
      the counter reaches ``auto_requeue``.
    - ``backoff_seconds``: base backoff before an auto-requeued item becomes
      eligible for pickup (exponential per auto-requeue, capped at 1h, stored
      as ``defer_until``).
    - ``ttl_seconds``: optional TTL after which a DeadLetter item transitions
      to the terminal ``Expired`` status instead of being auto-requeued.
    - ``notify``: emit NDJSON event log, OTel counter and (when ``webhook_url``
      is set) webhook on a dead-letter transition. Notifications are claimed
      atomically in the store so each transition notifies at most once.
    - ``webhook_url``: optional HTTP(S) webhook endpoint. Setting it implies
      notification delivery even when ``notify`` is false.
    """

    auto_requeue: int = 0
    backoff_seconds: float = 60.0
    ttl_seconds: float | None = None
    notify: bool = False
    webhook_url: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.auto_requeue, bool) or not isinstance(
            self.auto_requeue, int
        ):
            raise ValueError("auto_requeue must be an integer")
        if not (0 <= self.auto_requeue <= MAX_AUTO_REQUEUE):
            raise ValueError(f"auto_requeue must be between 0 and {MAX_AUTO_REQUEUE}")
        backoff = _validate_number("backoff_seconds", self.backoff_seconds, minimum=0.0)
        if backoff > MAX_BACKOFF_SECONDS:
            raise ValueError(f"backoff_seconds must be <= {MAX_BACKOFF_SECONDS}")
        object.__setattr__(self, "backoff_seconds", backoff)
        if self.ttl_seconds is not None:
            ttl = _validate_number(
                "ttl_seconds", self.ttl_seconds, minimum=0.0, strict_min=True
            )
            object.__setattr__(self, "ttl_seconds", ttl)
        if not isinstance(self.notify, bool):
            raise ValueError("notify must be a boolean")
        if self.webhook_url is not None:
            if not isinstance(self.webhook_url, str) or not self.webhook_url.strip():
                raise ValueError("webhook_url must be a non-empty URL string when set")
            url = self.webhook_url.strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError("webhook_url must use http:// or https://")
            object.__setattr__(self, "webhook_url", url)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeadLetterPolicy:
        if not isinstance(data, dict):
            raise ValueError("dead-letter policy must be a JSON object")
        unknown = sorted(set(data) - POLICY_FIELDS)
        if unknown:
            raise ValueError(f"unknown dead-letter policy keys: {', '.join(unknown)}")
        kwargs: dict[str, Any] = {}
        for key in POLICY_FIELDS:
            if key in data:
                kwargs[key] = data[key]
        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_requeue": self.auto_requeue,
            "backoff_seconds": self.backoff_seconds,
            "ttl_seconds": self.ttl_seconds,
            "notify": self.notify,
            "webhook_url": self.webhook_url,
        }

    @property
    def notifications_enabled(self) -> bool:
        return self.notify or bool(self.webhook_url)


@dataclass(frozen=True)
class DeadLetterDecision:
    """Pure outcome of evaluating one item against a policy."""

    notify: bool = False
    action: DeadLetterAction = DeadLetterAction.NONE
    defer_seconds: float = 0.0


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def decide_dead_letter(
    item: QueueItem,
    policy: DeadLetterPolicy,
    now: datetime | None = None,
) -> DeadLetterDecision:
    """Pure table-driven policy decision for one queue item.

    Only items currently in ``DeadLetter`` are ever requeued or expired, so
    ``Successful`` (or any other status) items are never touched.
    """
    if (
        item.status != QueueItemStatus.DEAD_LETTER
        and item.status != QueueItemStatus.DEAD_LETTER.value
    ):
        return DeadLetterDecision()
    notify = policy.notifications_enabled and not item.dl_notified
    reference_time = _parse_iso(item.dead_lettered_at) or _parse_iso(item.updated_at)
    now_dt = now or datetime.now(timezone.utc)
    if policy.ttl_seconds is not None and reference_time is not None:
        age = (now_dt - reference_time).total_seconds()
        if age >= policy.ttl_seconds:
            return DeadLetterDecision(notify=notify, action=DeadLetterAction.EXPIRE)
    if item.dl_requeue_count < policy.auto_requeue:
        delay = min(
            MAX_BACKOFF_DELAY_SECONDS,
            policy.backoff_seconds * (2 ** max(0, item.dl_requeue_count)),
        )
        return DeadLetterDecision(
            notify=notify,
            action=DeadLetterAction.REQUEUE,
            defer_seconds=delay,
        )
    return DeadLetterDecision(notify=notify)


def load_queue_config(path: str | Path) -> dict[str, DeadLetterPolicy]:
    """Load per-queue dead-letter policies from a JSON file.

    Accepts either ``{"queues": {"<name>": {...}}}`` or a flat
    ``{"<name>": {...}}`` mapping.
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("queue config must be a JSON object")
    mapping = raw.get("queues", raw)
    if not isinstance(mapping, dict):
        raise ValueError("'queues' in queue config must be an object")
    policies: dict[str, DeadLetterPolicy] = {}
    for queue_name, spec in mapping.items():
        if not isinstance(queue_name, str) or not queue_name.strip():
            raise ValueError("queue names in queue config must be non-empty strings")
        policies[queue_name.strip()] = DeadLetterPolicy.from_dict(spec)
    return policies


def _default_webhook_sender(
    url: str, message: str, payload: dict[str, Any]
) -> dict[str, Any]:
    from rpaforge_libraries.Notifications.webhook import (  # type: ignore[import-untyped]
        WebhookTransport,
    )

    transport = WebhookTransport(url, timeout=15.0, max_retries=2)
    outcome = transport.send(message, payload=payload)
    return outcome if isinstance(outcome, dict) else {}


class DeadLetterPolicyEngine:
    """Evaluates dead-letter policies against a queue store with atomic claims."""

    def __init__(
        self,
        store: Any,
        *,
        event_logger: Any | None = None,
        webhook_sender: Callable[[str, str, dict[str, Any]], Any] | None = None,
    ) -> None:
        self.store = store
        self.event_logger = event_logger
        self.webhook_sender = webhook_sender or _default_webhook_sender

    def _emit(self, event_name: str, **kwargs: Any) -> None:
        if self.event_logger is not None:
            self.event_logger.emit(event_name, **kwargs)

    def tick_queue(
        self,
        queue_name: str,
        policy: DeadLetterPolicy | dict[str, Any] | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        summary = {"notified": 0, "requeued": 0, "expired": 0}
        if policy is None:
            raw = self.store.get_queue_policy(queue_name)
            if raw is None:
                return summary
            if not isinstance(raw, dict):
                return summary
            policy_obj = DeadLetterPolicy.from_dict(raw)
        elif isinstance(policy, dict):
            policy_obj = DeadLetterPolicy.from_dict(policy)
        else:
            policy_obj = policy

        items = self.store.list_items(
            queue_name, limit=100, status=QueueItemStatus.DEAD_LETTER.value
        )
        for item in items:
            decision = decide_dead_letter(item, policy_obj, now=now)
            claimed_item: QueueItem | None = None
            if decision.notify:
                claimed_item = self.store.claim_dead_letter_notification(
                    item.id, queue_name
                )

            outcome_reason = "dead_letter"
            if decision.action == DeadLetterAction.EXPIRE:
                updated = self.store.expire_dead_letter(item.id, queue_name)
                if updated is not None:
                    summary["expired"] += 1
                    outcome_reason = "expired"
                    self._emit(
                        "dead_letter_expired",
                        queue=queue_name,
                        item_id=item.id,
                        ttl_seconds=policy_obj.ttl_seconds,
                    )
            elif decision.action == DeadLetterAction.REQUEUE:
                updated = self.store.auto_requeue_dead_letter(
                    item.id,
                    queue_name,
                    max_requeues=policy_obj.auto_requeue,
                    defer_seconds=decision.defer_seconds,
                )
                if updated is not None:
                    summary["requeued"] += 1
                    outcome_reason = "auto_requeue"
                    self._emit(
                        "dead_letter_auto_requeued",
                        queue=queue_name,
                        item_id=item.id,
                        dl_requeue_count=updated.dl_requeue_count,
                        defer_until=updated.defer_until,
                    )

            if claimed_item is not None:
                summary["notified"] += 1
                self._emit(
                    "dead_letter_notification",
                    queue=queue_name,
                    item_id=item.id,
                    reference=item.reference,
                    reason=outcome_reason,
                    error=item.error_message,
                )
                with contextlib.suppress(Exception):
                    otel.record_queue_dead_letter(queue_name, reason=outcome_reason)
                if policy_obj.webhook_url:
                    webhook_payload = {
                        "event": "queue.dead_letter",
                        "queue": queue_name,
                        "item_id": item.id,
                        "reference": item.reference,
                        "reason": outcome_reason,
                        "dl_requeue_count": item.dl_requeue_count,
                        "error": item.error_message,
                    }
                    try:
                        self.webhook_sender(
                            policy_obj.webhook_url,
                            f"Dead-letter item {item.id} in queue {queue_name} ({outcome_reason})",
                            webhook_payload,
                        )
                    except Exception as exc:
                        self._emit(
                            "log_message",
                            level="ERROR",
                            message=f"Dead-letter webhook delivery failed: {type(exc).__name__}",
                        )
        return summary
