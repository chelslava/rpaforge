"""Tests for gen_ai OpenTelemetry spans/metrics and opt-in capture (issue #905)."""

from __future__ import annotations

import contextlib
import json

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.metrics import MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.resources import Resource  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from rpaforge.config import ENV_OTEL_LLM_CAPTURE  # noqa: E402
from rpaforge.llm import OpenAICompatClient  # noqa: E402
from rpaforge.observability import otel as otel_mod  # noqa: E402


@pytest.fixture()
def otel_llm(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(otel_mod, "_state", {"enabled": False})
    monkeypatch.setattr(otel_mod, "_run_llm_costs", {})
    monkeypatch.delenv(ENV_OTEL_LLM_CAPTURE, raising=False)

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider(resource=Resource.create({"service": "t"}))
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(
        resource=Resource.create({"service": "t"}), metric_readers=[metric_reader]
    )
    assert otel_mod.configure(
        tracer_provider=tracer_provider, meter_provider=meter_provider
    )
    yield span_exporter, metric_reader

    with contextlib.suppress(Exception):
        tracer_provider.shutdown()
    with contextlib.suppress(Exception):
        meter_provider.shutdown()


def _openai_transport() -> httpx.MockTransport:
    payload = {
        "model": "gpt-4o-mini-2026",
        "choices": [
            {
                "message": {"role": "assistant", "content": "Hello world"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
    }
    return httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))


def _metric_points(metric_reader: InMemoryMetricReader, name: str) -> dict:
    data = metric_reader.get_metrics_data()
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == name:
                    return {
                        tuple(sorted(p.attributes.items())): p
                        for p in metric.data.data_points
                    }
    return {}


class TestGenAISpans:
    def test_span_attributes_and_capture_off_by_default(self, otel_llm) -> None:
        span_exporter, _ = otel_llm
        client = OpenAICompatClient(
            base_url="https://api.openai.com/v1",
            api_key="sk-test-key",
            transport=_openai_transport(),
        )
        result = client.chat(
            [{"role": "user", "content": "Say hello"}],
            model="gpt-4o-mini",
            prompt_id="test.prompt",
            prompt_version=2,
        )
        assert result.cost_usd == pytest.approx(round((12 * 0.15 + 4 * 0.6) / 1e6, 6))

        spans = span_exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = spans[0].attributes
        assert spans[0].name == "chat gpt-4o-mini"
        assert attrs["gen_ai.system"] == "openai-compatible"
        assert attrs["gen_ai.request.model"] == "gpt-4o-mini"
        assert attrs["gen_ai.response.model"] == "gpt-4o-mini-2026"
        assert attrs["gen_ai.usage.input_tokens"] == 12
        assert attrs["gen_ai.usage.output_tokens"] == 4
        assert attrs["rpaforge.prompt_id"] == "test.prompt"
        assert attrs["rpaforge.prompt_version"] == 2
        assert not any(
            key.startswith(("gen_ai.prompt.", "gen_ai.completion.")) for key in attrs
        )

    def test_opt_in_capture_redacts_configured_secrets(
        self, otel_llm, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        span_exporter, _ = otel_llm
        monkeypatch.setenv(ENV_OTEL_LLM_CAPTURE, "1")
        client = OpenAICompatClient(
            base_url="https://api.openai.com/v1",
            api_key="sk-super-secret",
            transport=_openai_transport(),
        )
        client.chat(
            [{"role": "user", "content": "token is sk-super-secret"}],
            model="gpt-4o-mini",
        )
        attrs = span_exporter.get_finished_spans()[0].attributes
        assert "sk-super-secret" not in json.dumps(dict(attrs))
        assert "gen_ai.prompt.0.content" in attrs
        assert "gen_ai.completion.0.content" in attrs

    def test_disabled_otel_creates_no_spans(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(otel_mod, "_state", {"enabled": False})
        client = OpenAICompatClient(
            base_url="https://api.openai.com/v1",
            transport=_openai_transport(),
        )
        result = client.chat([{"role": "user", "content": "hi"}], model="gpt-4o-mini")
        assert result.text == "Hello world"


class TestLLMMetrics:
    def test_token_counter_and_run_cost_gauge(self, otel_llm) -> None:
        _, metric_reader = otel_llm
        client = OpenAICompatClient(
            base_url="https://api.openai.com/v1",
            transport=_openai_transport(),
        )
        result = client.chat([{"role": "user", "content": "hi"}], model="gpt-4o-mini")
        otel_mod.record_run_llm_cost("Invoice", result.cost_usd)
        otel_mod.record_run_llm_cost("Unknown", None)

        tokens = _metric_points(metric_reader, "rpaforge.llm.tokens")
        input_point = next(
            p for attrs, p in tokens.items() if ("type", "input") in attrs
        )
        output_point = next(
            p for attrs, p in tokens.items() if ("type", "output") in attrs
        )
        assert input_point.value == 12
        assert output_point.value == 4

        costs = _metric_points(metric_reader, "rpaforge.llm.run.cost")
        assert len(costs) == 1
        point = next(iter(costs.values()))
        assert dict(point.attributes) == {"rpaforge.process": "Invoice"}
        assert point.value == pytest.approx(result.cost_usd)
