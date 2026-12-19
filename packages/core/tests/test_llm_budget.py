"""Tests for the per-day LLM spend budget (issue #905)."""

from io import StringIO

import pytest

from rpaforge.llm import (
    BUDGET_EVENT,
    AnthropicClient,
    LLMBudgetExceeded,
    LLMDailyBudget,
    LLMError,
    OpenAICompatClient,
    resolve_budget,
)
from rpaforge.runner.logging import EventLogger

httpx = pytest.importorskip("httpx")


def _completion_payload() -> dict:
    return {
        "model": "gpt-test",
        "choices": [
            {
                "message": {"role": "assistant", "content": "Hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 1_000_000,
            "completion_tokens": 0,
            "total_tokens": 1_000_000,
        },
    }


class _Events:
    """UsageEventLogger stand-in recording emitted events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, event_name: str, **kwargs: object) -> None:
        self.events.append((event_name, dict(kwargs)))


class TestLLMDailyBudget:
    """Unit behavior: rollover, remaining, rejection."""

    def test_record_and_remaining(self) -> None:
        budget = LLMDailyBudget(1.0)
        budget.record(0.25, today="2026-11-26")
        assert budget.spent_usd(today="2026-11-26") == 0.25
        assert budget.remaining_usd(today="2026-11-26") == 0.75

    def test_day_rollover_resets_spend(self) -> None:
        budget = LLMDailyBudget(1.0)
        budget.record(1.0, today="2026-11-26")
        assert budget.remaining_usd(today="2026-11-27") == 1.0
        assert budget.spent_usd(today="2026-11-27") == 0.0

    def test_rejection_raises_typed_error_and_emits_event(self) -> None:
        events = _Events()
        budget = LLMDailyBudget(1.0)
        budget.record(1.0, today="2026-11-26")
        with pytest.raises(LLMBudgetExceeded) as exc_info:
            budget.ensure_allowed(events, today="2026-11-26")
        assert exc_info.value.spent_usd == 1.0
        assert exc_info.value.cap_usd == 1.0
        assert events.events == [(BUDGET_EVENT, {"spent_usd": 1.0, "cap_usd": 1.0})]

    def test_allowed_when_under_cap(self) -> None:
        budget = LLMDailyBudget(1.0)
        budget.record(0.99, today="2026-11-26")
        budget.ensure_allowed()  # must not raise
        budget.ensure_allowed(_Events())

    def test_none_amount_ignored(self) -> None:
        budget = LLMDailyBudget(1.0)
        budget.record(None, today="2026-11-26")
        assert budget.spent_usd(today="2026-11-26") == 0.0

    def test_invalid_cap_rejected(self) -> None:
        with pytest.raises(ValueError):
            LLMDailyBudget(0)
        with pytest.raises(ValueError):
            LLMDailyBudget(-1)


class TestResolveBudget:
    """Env resolution: unset = no cap; invalid fails loudly."""

    def test_unset_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RPAFORGE_LLM_DAILY_BUDGET_USD", raising=False)
        assert resolve_budget() is None

    def test_valid_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RPAFORGE_LLM_DAILY_BUDGET_USD", "12.5")
        budget = resolve_budget()
        assert budget is not None
        assert budget.cap_usd == 12.5

    def test_invalid_value_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RPAFORGE_LLM_DAILY_BUDGET_USD", "abc")
        with pytest.raises(LLMError, match="Invalid RPAFORGE_LLM_DAILY_BUDGET_USD"):
            resolve_budget()

    def test_non_positive_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RPAFORGE_LLM_DAILY_BUDGET_USD", "0")
        with pytest.raises(LLMError, match="must be positive"):
            resolve_budget()


class _CountingTransport(httpx.BaseTransport):
    """Mock transport counting requests; 0.15 USD per 1M input tokens."""

    def __init__(self) -> None:
        self.requests = 0

    def handle_request(self, _request: httpx.Request) -> httpx.Response:
        self.requests += 1
        return httpx.Response(200, json=_completion_payload())


class TestAdapterEnforcement:
    """The cap refuses further HTTP calls with the typed error."""

    def test_second_call_refused_before_http(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RPAFORGE_LLM_DAILY_BUDGET_USD", "0.2")
        transport = _CountingTransport()
        events = _Events()
        client = OpenAICompatClient(
            base_url="https://gateway.test/v1",
            api_key="k",
            transport=transport,
            event_logger=events,
        )
        messages = [{"role": "user", "content": "hi"}]
        # 1M input tokens at 0.15/1M = 0.15 USD; second call crosses 0.2.
        client.chat(messages, model="gpt-test")
        assert transport.requests == 1
        with pytest.raises(LLMBudgetExceeded) as exc_info:
            client.chat(messages, model="gpt-test")
        assert transport.requests == 1  # no second HTTP request
        assert exc_info.value.spent_usd == pytest.approx(0.15)
        budget_events = [e for e in events.events if e[0] == BUDGET_EVENT]
        assert len(budget_events) == 1

    def test_explicit_none_budget_disables_enforcement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RPAFORGE_LLM_DAILY_BUDGET_USD", "0.01")
        transport = _CountingTransport()
        client = OpenAICompatClient(
            base_url="https://gateway.test/v1",
            api_key="k",
            transport=transport,
            budget=None,
        )
        messages = [{"role": "user", "content": "hi"}]
        client.chat(messages, model="gpt-test")
        client.chat(messages, model="gpt-test")
        assert transport.requests == 2

    def test_anthropic_stream_refused_when_exhausted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RPAFORGE_LLM_DAILY_BUDGET_USD", "0.0001")
        sse = (
            "event: message_start\n"
            'data: {"type": "message_start", "message": {"model": "claude-test", "usage": {"input_tokens": 100}}}\n\n'
            "event: content_block_delta\n"
            'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}\n\n'
            "event: message_stop\n"
            'data: {"type": "message_stop"}\n\n'
        )
        client = AnthropicClient(
            base_url="https://anthropic.test",
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200, text=sse, headers={"content-type": "text/event-stream"}
                )
            ),
        )
        # First call spends ~0.0003 USD (100 input tokens at 3/1M) > cap 0.0001;
        # the second must be refused before any HTTP request.
        client.chat_stream(
            [{"role": "user", "content": "hi"}],
            model="claude-test",
            on_delta=lambda _delta: None,
        )
        with pytest.raises(LLMBudgetExceeded):
            client.chat_stream(
                [{"role": "user", "content": "hi"}],
                model="claude-test",
                on_delta=lambda _delta: None,
            )

    def test_no_env_byte_identical(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RPAFORGE_LLM_DAILY_BUDGET_USD", raising=False)
        stream = StringIO()
        transport = _CountingTransport()
        client = OpenAICompatClient(
            base_url="https://gateway.test/v1",
            api_key="k",
            transport=transport,
            event_logger=EventLogger(stream, ndjson=True),
        )
        messages = [{"role": "user", "content": "hi"}]
        for _ in range(3):
            client.chat(messages, model="gpt-test")
        assert transport.requests == 3
        assert "llm_budget_exceeded" not in stream.getvalue()
