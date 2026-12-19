"""Tests for per-run LLM usage aggregation into audit, serve API and bridge (issue #905)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rpaforge.bridge.events import ProcessFinishedEvent
from rpaforge.core.audit import RunRecord, StepRecord, attach_llm_usage_to_audit
from rpaforge.core.execution import ExecutionStatus
from rpaforge.llm import (
    LLMUsageAccumulator,
    create_client,
    get_default_event_logger,
    resolve_llm_config,
    set_default_event_logger,
)
from rpaforge.queues.sqlite_store import SQLiteQueueStore
from rpaforge.runner.logging import EventLogger
from rpaforge.runner.serve import ServeApp, ServeConfig
from rpaforge.runner.supervisor import ProcessSupervisor

httpx = pytest.importorskip("httpx")


@pytest.fixture(autouse=True)
def _restore_default_logger():
    previous = get_default_event_logger()
    yield
    set_default_event_logger(previous)


class TestLLMUsageAccumulator:
    def test_forwards_to_inner_and_aggregates_known_cost(self) -> None:
        forwarded: list[tuple[str, dict]] = []

        class _Inner:
            def emit(self, event_name: str, **kwargs: Any) -> None:
                forwarded.append((event_name, kwargs))

        acc = LLMUsageAccumulator(inner=_Inner())
        acc.emit("other_event", value=1)
        acc.emit(
            "llm_usage",
            provider="openai-compatible",
            model="gpt-4o-mini",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            duration_ms=20,
            retry_count=1,
            cost_usd=0.005,
        )
        acc.emit(
            "llm_usage",
            provider="openai-compatible",
            model="gpt-4o-mini",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            cost_usd=0.005,
        )
        assert [name for name, _ in forwarded] == [
            "other_event",
            "llm_usage",
            "llm_usage",
        ]
        assert acc.summary() == {
            "llm_calls": 2,
            "total_tokens": 30,
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "llm_cost_usd": 0.01,
            "llm_cost_unknown_models": [],
        }

    def test_unknown_cost_model_makes_aggregate_none(self) -> None:
        acc = LLMUsageAccumulator()
        acc.emit(
            "llm_usage",
            provider="openai-compatible",
            model="gpt-4o-mini",
            total_tokens=10,
            cost_usd=0.01,
        )
        acc.emit(
            "llm_usage",
            provider="custom",
            model="mystery",
            total_tokens=5,
            cost_usd=None,
        )
        summary = acc.summary()
        assert summary["llm_cost_usd"] is None
        assert summary["llm_cost_unknown_models"] == ["custom/mystery"]

    def test_create_client_uses_default_event_logger(self) -> None:
        acc = LLMUsageAccumulator()
        previous = set_default_event_logger(acc)
        try:
            transport = httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "model": "gpt-4o-mini",
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 4,
                            "completion_tokens": 2,
                            "total_tokens": 6,
                        },
                    },
                )
            )
            client = create_client(
                resolve_llm_config(
                    provider="openai-compatible",
                    base_url="https://gateway.test/v1",
                    api_key="k",
                ),
                transport=transport,
            )
            client.chat([{"role": "user", "content": "hi"}], model="gpt-4o-mini")
        finally:
            set_default_event_logger(previous)
        assert acc.calls == 1
        assert acc.total_tokens == 6
        assert acc.cost_usd is not None and acc.cost_usd > 0


class TestSupervisorRunUsage:
    def test_supervisor_payload_audit_and_serve_detail(self, tmp_path: Path) -> None:
        from rpaforge.cli.run import LoadedDiagram

        audit_path = tmp_path / "audit.json"
        stream = SimpleNamespace(write=lambda _s: None, flush=lambda: None)

        class _FakeEngine:
            last_run_id = "run-905"
            last_audit_path = audit_path

            def run(self, _process: Any) -> Any:
                transport = httpx.MockTransport(
                    lambda _req: httpx.Response(
                        200,
                        json={
                            "model": "gpt-4o-mini",
                            "choices": [
                                {
                                    "message": {"role": "assistant", "content": "ok"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 100,
                                "completion_tokens": 50,
                                "total_tokens": 150,
                            },
                        },
                    )
                )
                client = create_client(
                    resolve_llm_config(
                        provider="openai-compatible",
                        base_url="https://gateway.test/v1",
                        api_key="k",
                    ),
                    transport=transport,
                )
                client.chat([{"role": "user", "content": "hi"}], model="gpt-4o-mini")
                RunRecord(
                    run_id="run-905",
                    process_name="P",
                    started_at=datetime.now(timezone.utc).isoformat(),
                    finished_at=datetime.now(timezone.utc).isoformat(),
                    status="success",
                    steps=[
                        StepRecord(
                            activity="AI.Chat",
                            node_id="n1",
                            started_at=datetime.now(timezone.utc).isoformat(),
                            duration_ms=5,
                            status="success",
                        )
                    ],
                ).save(tmp_path)
                saved = next(tmp_path.glob("*_run-905.json"))
                _FakeEngine.last_audit_path = saved
                return SimpleNamespace(
                    status=ExecutionStatus.PASS, elapsed_ms=12, message="ok"
                )

            def close(self) -> None:
                return None

        document = {
            "nodes": [
                {
                    "id": "start",
                    "data": {"blockData": {"type": "start", "processName": "P"}},
                },
                {"id": "end", "data": {"blockData": {"type": "end"}}},
            ],
            "edges": [{"source": "start", "target": "end"}],
        }
        diagram = tmp_path / "p.process"
        diagram.write_text(json.dumps(document), encoding="utf-8")
        loaded = LoadedDiagram(
            document=document,
            variables={},
            source=diagram,
        )
        supervisor = ProcessSupervisor(
            logger=EventLogger(stream, ndjson=True),
            engine_factory=lambda **_kwargs: _FakeEngine(),
        )
        code, payload = supervisor.execute(loaded)
        assert code == 0
        llm = payload["llm_usage"]
        assert llm["llm_calls"] == 1
        assert llm["total_tokens"] == 150
        assert llm["llm_cost_usd"] == pytest.approx(
            round((100 * 0.15 + 50 * 0.6) / 1e6, 6)
        )

        audit_data = json.loads(_FakeEngine.last_audit_path.read_text(encoding="utf-8"))
        assert audit_data["llm_usage"] == llm
        assert RunRecord.load(_FakeEngine.last_audit_path).llm_usage == llm

        store = SQLiteQueueStore(db_path=tmp_path / "q.db")
        store.record_run_started("item-1", "jobs")
        store.record_run_finished(
            "item-1",
            run_id="run-905",
            diagram_path=str(diagram),
            status="success",
            exit_code=0,
            audit_path=str(_FakeEngine.last_audit_path),
        )
        app = ServeApp(
            ServeConfig(queue_name="jobs", token="tok", logs_dir=tmp_path / "logs"),
            store=store,
        )
        status, detail = app.run_detail("item-1", "Bearer tok")
        assert status == 200
        assert detail["steps"][0]["activity"] == "AI.Chat"
        assert detail["llm_usage"] == llm

    def test_attach_audit_noop_without_calls(self, tmp_path: Path) -> None:
        audit = tmp_path / "a.json"
        audit.write_text('{"run_id": "r", "steps": []}', encoding="utf-8")
        attach_llm_usage_to_audit(audit, {"llm_calls": 0})
        assert "llm_usage" not in json.loads(audit.read_text(encoding="utf-8"))
        attach_llm_usage_to_audit(None, {"llm_calls": 1})


class TestBridgeFinishedEvent:
    def test_llm_usage_serialized_only_when_present(self) -> None:
        plain = ProcessFinishedEvent(status="pass", duration=1.0).to_dict()
        assert "llmUsage" not in plain
        summary = {"llm_calls": 1, "total_tokens": 5, "llm_cost_usd": 0.001}
        with_usage = ProcessFinishedEvent(
            status="pass", duration=1.0, llm_usage=summary
        ).to_dict()
        assert with_usage["llmUsage"] == summary
