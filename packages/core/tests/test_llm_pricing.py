"""Tests for the LLM pricing table and cost estimation (issue #905)."""

import logging

import pytest

from rpaforge.llm.client import TokenUsage
from rpaforge.llm.pricing import (
    estimate_cost_usd,
    price_for,
    reset_cost_warnings,
)


@pytest.fixture(autouse=True)
def _fresh_warnings() -> None:
    reset_cost_warnings()


class TestPriceFor:
    """Table lookup: model overrides beat provider defaults."""

    def test_provider_default(self) -> None:
        pricing = price_for("openai-compatible")
        assert pricing is not None
        assert pricing.input_per_million == 0.15
        assert pricing.output_per_million == 0.6

    def test_model_override_beats_provider(self) -> None:
        pricing = price_for("openai-compatible", "gpt-4o-2026-01-01")
        assert pricing is not None
        assert pricing.input_per_million == 2.5
        assert pricing.output_per_million == 10.0

    def test_more_specific_pattern_first(self) -> None:
        mini = price_for("openai-compatible", "gpt-4o-mini")
        assert mini is not None
        assert mini.input_per_million == 0.15

    def test_case_insensitive_model_match(self) -> None:
        pricing = price_for("anthropic", "Claude-3-5-Sonnet")
        assert pricing is not None
        assert pricing.input_per_million == 3.0

    def test_self_hosted_is_free(self) -> None:
        for provider in ("ollama", "vllm"):
            pricing = price_for(provider, "whatever-local")
            assert pricing is not None
            assert pricing.input_per_million == 0.0
            assert pricing.output_per_million == 0.0

    def test_unknown_provider_is_none(self) -> None:
        assert price_for("no-such-provider") is None


class TestEstimateCost:
    """estimate_cost_usd: exact math, None for unknown, never fabricated."""

    def test_exact_computation(self) -> None:
        usage = TokenUsage.from_parts(1_000_000, 1_000_000)
        assert estimate_cost_usd("openai-compatible", None, usage) == 0.75

    def test_precision_capped_at_microdollars(self) -> None:
        usage = TokenUsage.from_parts(2, 3)
        assert estimate_cost_usd("openai-compatible", "gpt-test", usage) == round(
            (2 * 0.15 + 3 * 0.6) / 1_000_000, 6
        )

    def test_unknown_model_is_none_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        usage = TokenUsage.from_parts(1, 1)
        with caplog.at_level(logging.WARNING, logger="rpaforge.llm.pricing"):
            assert (
                estimate_cost_usd("openai-compatible", "totally-unknown", usage) is None
            )
        assert "totally-unknown" in caplog.text
        assert "cost will be reported as unknown" in caplog.text

    def test_warning_emitted_once_per_model(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        usage = TokenUsage.from_parts(1, 1)
        with caplog.at_level(logging.WARNING, logger="rpaforge.llm.pricing"):
            estimate_cost_usd("openai-compatible", "mystery-model", usage)
            estimate_cost_usd("openai-compatible", "mystery-model", usage)
            estimate_cost_usd("openai-compatible", "other-model", usage)
        assert caplog.text.count("mystery-model") == 1
        assert caplog.text.count("other-model") == 1

    def test_usage_none_is_none_without_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="rpaforge.llm.pricing"):
            assert estimate_cost_usd("openai-compatible", "gpt-4o", None) is None
        assert caplog.text == ""

    def test_self_hosted_cost_is_zero(self) -> None:
        usage = TokenUsage.from_parts(10_000, 10_000)
        assert estimate_cost_usd("ollama", "llama3", usage) == 0.0
