"""Per-day LLM spend budget (issue #905).

A process-wide cap on the USD an unattended runtime (daemon, serve)
burns on LLM calls per UTC day. Spend is recorded *after* each call
returns its token usage; once a call's cost is known, the guard refuses
the next call when the cap is already reached or when adding the last
call's cost would cross it (``spent + last_call > cap``). Concurrent
in-flight calls can still overshoot slightly; per-run policy quotas are
the subject of the ``llm`` policy section (issue #909).

Opt in via ``RPAFORGE_LLM_DAILY_BUDGET_USD`` (unset = no cap, byte
identical to previous behavior). Reaching the cap raises the typed
:class:`LLMBudgetExceeded` **before** the next HTTP request and emits a
``llm_budget_exceeded`` NDJSON event through the client's event logger —
no silent overrun.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
from typing import Any

import rpaforge.config as config
from rpaforge.llm.client import LLMError, UsageEventLogger

#: NDJSON event emitted through the client's event logger on rejection.
BUDGET_EVENT = "llm_budget_exceeded"

#: Sentinel distinguishing an omitted ``budget=`` argument (resolve from
#: ``RPAFORGE_LLM_DAILY_BUDGET_USD``) from an explicit ``budget=None`` (no cap).
DEFAULT_BUDGET: Any = object()


class LLMBudgetExceeded(LLMError):
    """Raised before an LLM call when the daily spend cap is exhausted.

    ``spent_usd`` / ``cap_usd`` carry the state at rejection for
    run-record and event surfacing.
    """

    def __init__(self, message: str, *, spent_usd: float, cap_usd: float) -> None:
        super().__init__(message)
        self.spent_usd = spent_usd
        self.cap_usd = cap_usd

    def to_dict(self) -> dict[str, Any]:
        """Structured payload for ``llm_budget_exceeded`` events."""
        return {
            "spent_usd": self.spent_usd,
            "cap_usd": self.cap_usd,
        }


class LLMDailyBudget:
    """Thread-safe per-day USD spend cap with UTC-day rollover."""

    def __init__(self, cap_usd: float) -> None:
        if cap_usd <= 0:
            raise ValueError("cap_usd must be positive")
        self._cap = cap_usd
        self._lock = threading.Lock()
        self._day = ""
        self._spent = 0.0
        self._last_call_usd = 0.0

    @property
    def cap_usd(self) -> float:
        return self._cap

    def _roll(self, today: str | None = None) -> None:
        """Reset the accumulator on a new UTC day (lock held by caller)."""
        current = today or dt.datetime.now(dt.timezone.utc).date().isoformat()
        if current != self._day:
            self._day = current
            self._spent = 0.0
            self._last_call_usd = 0.0

    def spent_usd(self, today: str | None = None) -> float:
        """Spend accumulated so far on the current UTC day."""
        with self._lock:
            self._roll(today)
            return self._spent

    def remaining_usd(self, today: str | None = None) -> float:
        """Remaining budget for the current UTC day (never negative)."""
        with self._lock:
            self._roll(today)
            return max(self._cap - self._spent, 0.0)

    def ensure_allowed(
        self,
        logger: UsageEventLogger | None = None,
        *,
        today: str | None = None,
    ) -> None:
        """Raise :class:`LLMBudgetExceeded` when the day's cap is reached.

        The rejection is emitted as a ``llm_budget_exceeded`` event so
        unattended runtimes surface the refused call in their NDJSON
        logs instead of failing silently.
        """
        with self._lock:
            self._roll(today)
            projected = self._spent + self._last_call_usd
            if self._spent < self._cap and (
                self._last_call_usd <= 0 or projected <= self._cap
            ):
                return
        error = LLMBudgetExceeded(
            f"Daily LLM budget exhausted: ${self._spent:.6f} spent of the "
            f"${self._cap:.2f} cap; refusing further LLM calls until the "
            "next UTC day.",
            spent_usd=self._spent,
            cap_usd=self._cap,
        )
        if logger is not None:
            logger.emit(BUDGET_EVENT, **error.to_dict())
        raise error

    def record(
        self,
        amount_usd: float | None,
        today: str | None = None,
        *,
        _from_call: bool = False,
    ) -> None:
        """Add known spend (``None`` = unknown, ignored).

        ``_from_call=True`` (used by :func:`record_spend` after an adapter
        call) also remembers the call's cost for the projection guard.
        """
        if amount_usd is None:
            return
        with self._lock:
            self._roll(today)
            self._spent += amount_usd
            if _from_call:
                self._last_call_usd = amount_usd


def resolve_budget() -> LLMDailyBudget | None:
    """Resolve the budget from ``RPAFORGE_LLM_DAILY_BUDGET_USD``.

    ``None`` (unset/empty) means no cap. Invalid or non-positive values
    fail loudly rather than being ignored.
    """
    raw = os.environ.get(config.ENV_LLM_DAILY_BUDGET_USD, "").strip()
    if not raw:
        return None
    try:
        cap = float(raw)
    except ValueError as err:
        raise LLMError(
            f"Invalid {config.ENV_LLM_DAILY_BUDGET_USD} value {raw!r}: "
            "expected a positive USD amount."
        ) from err
    if cap <= 0:
        raise LLMError(
            f"{config.ENV_LLM_DAILY_BUDGET_USD} must be positive, got {raw!r}."
        )
    return LLMDailyBudget(cap)


def resolve_budget_arg(budget: LLMDailyBudget | None) -> LLMDailyBudget | None:
    """Resolve an adapter's ``budget=`` argument against the environment."""
    if budget is DEFAULT_BUDGET:
        return resolve_budget()
    return budget


def ensure_allowed(
    budget: LLMDailyBudget | None, logger: UsageEventLogger | None = None
) -> None:
    """Module-level guard tolerating ``budget=None`` (no cap)."""
    if budget is not None:
        budget.ensure_allowed(logger)


def record_spend(
    budget: LLMDailyBudget | None,
    amount_usd: float | None,
    today: str | None = None,
) -> None:
    """Module-level recorder tolerating ``budget=None``/``amount=None``."""
    if budget is not None:
        budget.record(amount_usd, today, _from_call=True)
