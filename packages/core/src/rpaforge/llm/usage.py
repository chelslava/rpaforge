"""Per-run LLM usage accumulator (issue #905).

Implements the :class:`~rpaforge.llm.client.UsageEventLogger` protocol,
so it can be handed to ``create_client`` as the event logger: every
``llm_usage`` event that flows through it is aggregated into run-level
token/cost totals. Unknown-cost models are tracked explicitly so the
run record can distinguish "free" (all calls priced, e.g. ollama) from
"cost unknown" (no pricing entry) — the aggregate ``cost_usd`` is
``None`` in the latter case, never a fabricated sum.

When ``inner`` is provided, every event is forwarded to it unchanged
(e.g. the runner's NDJSON :class:`~rpaforge.runner.logging.EventLogger`).
Runtimes that build clients deep inside activities without threading an
``event_logger`` through every call site can install a run-scoped default
via :func:`set_default_event_logger`; :func:`create_client` picks it up
when no explicit ``event_logger`` is passed.
"""

from __future__ import annotations

import threading
from typing import Any

from rpaforge.llm.client import USAGE_EVENT, UsageEventLogger

_default_lock = threading.Lock()
_default_logger: UsageEventLogger | None = None


def set_default_event_logger(
    logger: UsageEventLogger | None,
) -> UsageEventLogger | None:
    """Install the process-wide fallback LLM event logger.

    Returns the previous logger so callers can restore it in ``finally``.
    """
    global _default_logger
    with _default_lock:
        previous = _default_logger
        _default_logger = logger
        return previous


def get_default_event_logger() -> UsageEventLogger | None:
    """Return the currently installed fallback logger, if any."""
    with _default_lock:
        return _default_logger


class LLMUsageAccumulator:
    """Aggregate ``llm_usage`` events for one run (thread-safe)."""

    def __init__(self, inner: UsageEventLogger | None = None) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.duration_ms = 0
        self.retries = 0
        #: Sum of known per-call costs. ``None`` once at least one call
        #: had an unknown-cost model — a partial sum would mislead.
        self.cost_usd: float | None = 0.0
        self.unknown_cost_models: set[str] = set()

    def emit(self, event_name: str, **kwargs: Any) -> None:
        """Protocol entry point: forward to ``inner`` and tally ``llm_usage``."""
        if self._inner is not None:
            self._inner.emit(event_name, **kwargs)
        if event_name != USAGE_EVENT:
            return
        cost = kwargs.get("cost_usd")
        provider = str(kwargs.get("provider") or "")
        model = str(kwargs.get("model") or "")
        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(kwargs.get("prompt_tokens") or 0)
            self.completion_tokens += int(kwargs.get("completion_tokens") or 0)
            self.total_tokens += int(kwargs.get("total_tokens") or 0)
            self.duration_ms += int(kwargs.get("duration_ms") or 0)
            self.retries += int(kwargs.get("retry_count") or 0)
            if cost is None:
                if provider or model:
                    self.unknown_cost_models.add(f"{provider}/{model}".strip("/"))
                self.cost_usd = None
            elif self.cost_usd is not None:
                self.cost_usd += float(cost)

    def summary(self) -> dict[str, Any]:
        """Run-record payload with the known-vs-unknown cost rule."""
        with self._lock:
            return {
                "llm_calls": self.calls,
                "total_tokens": self.total_tokens,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "llm_cost_usd": (
                    round(self.cost_usd, 6) if self.cost_usd is not None else None
                ),
                "llm_cost_unknown_models": sorted(self.unknown_cost_models),
            }
