"""Retry-scope support in converter, validator, python codegen and execution (#898)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from rpaforge.codegen import CodeGenerator
from rpaforge.core.diagram_converter import DiagramConverter
from rpaforge.core.execution import ActivityCall, TryCatchGroup
from rpaforge.core.runner import StudioEngine
from rpaforge.core.validation import ValidationError as DiagramValidationError
from rpaforge.core.validator import (
    ProcessValidator,
    parse_retry_interval_ms,
)
from rpaforge.testing.runner import run_spec
from rpaforge.testing.spec import (
    AssertionSpec,
    MockSpec,
)
from rpaforge.testing.spec import (
    TestSpec as RpaTestSpec,
)


def _node(node_id: str, block_type: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": block_type,
        "data": {"blockData": {"type": block_type, **fields}},
    }


def _act(
    node_id: str, activity: str = "Log", library: str = "Flow", **fields: Any
) -> dict[str, Any]:
    out_var = fields.pop("outputVariable", None)
    node = _node(node_id, "activity", activity=activity, library=library, **fields)
    if out_var is not None:
        node["data"]["outputVariable"] = out_var
    return node


def _edge(
    source: str,
    target: str,
    handle: str | None = None,
    target_handle: str | None = None,
) -> dict[str, Any]:
    edge: dict[str, Any] = {
        "id": f"e_{source}_{handle or 'out'}_{target}_{target_handle or 'in'}",
        "source": source,
        "target": target,
    }
    if handle is not None:
        edge["sourceHandle"] = handle
    if target_handle is not None:
        edge["targetHandle"] = target_handle
    return edge


def _real_calls(process: Any) -> list[ActivityCall]:
    out: list[ActivityCall] = []
    for item in process.tasks[0].activities:
        if isinstance(item, ActivityCall) and item.library != "__bp__":
            out.append(item)
    return out


def _inline_diagram(
    retry_fields: dict[str, Any] | None = None, extra_after: bool = False
) -> dict[str, Any]:
    nodes = [
        _node("start", "start", processName="RetryProcess"),
        _node(
            "rs",
            "retry-scope",
            **(
                retry_fields
                if retry_fields is not None
                else {"retryCount": 2, "retryInterval": "50ms"}
            ),
        ),
        _act("a1", "Log", outputVariable="first_out"),
    ]
    edges = [_edge("start", "rs"), _edge("rs", "a1", "output")]
    if extra_after:
        nodes.append(_act("a2", "Log", outputVariable="second_out"))
        nodes.append(_node("end", "end"))
        edges += [_edge("a1", "a2"), _edge("a2", "end")]
    else:
        nodes.append(_node("end", "end"))
        edges.append(_edge("a1", "end"))
    return {"version": "1.0.0", "nodes": nodes, "edges": edges}


class TestIntervalParser:
    @pytest.mark.parametrize(
        ("raw", "expected_ms"),
        [
            ("500ms", 500),
            ("2s", 2000),
            ("1.5s", 1500),
            ("1m", 60000),
            (0.25, 250),
            (2, 2000),
            ("10", 10000),
            (0, 0),
            ("0ms", 0),
        ],
    )
    def test_valid_intervals(self, raw: Any, expected_ms: int) -> None:
        assert parse_retry_interval_ms(raw) == expected_ms

    @pytest.mark.parametrize("raw", ["abc", "-1s", "-5", "", True, None, [1]])
    def test_invalid_intervals(self, raw: Any) -> None:
        with pytest.raises(ValueError):
            parse_retry_interval_ms(raw)


class TestRetryScopeConverter:
    def test_inline_scope_sets_executor_retry_fields_on_body_only(self) -> None:
        process = DiagramConverter().convert(_inline_diagram(extra_after=True))
        calls = _real_calls(process)
        assert [c.node_id for c in calls] == ["a1", "a2"]
        first, second = calls
        assert first.retry_count == 2
        assert first.retry_delay_ms == 50
        assert first.retry_backoff == 1.0
        assert first.output_variable == "first_out"
        assert second.retry_count == 0
        assert second.retry_delay_ms == 1000

    def test_default_retry_fields_match_block_defaults(self) -> None:
        process = DiagramConverter().convert(_inline_diagram(retry_fields={}))
        act = _real_calls(process)[0]
        assert act.retry_count == 3
        assert act.retry_delay_ms == 2000

    def test_explicit_body_list_and_wrap_target_topology(self) -> None:
        nodes = [
            _node("start", "start"),
            _node(
                "wrap",
                "retry-scope",
                retryCount=4,
                retryInterval="1s",
                body=["t1", "t2"],
            ),
            _act("t1", "Log"),
            _act("t2", "Log"),
            _act("after", "Log"),
            _node("end", "end"),
        ]
        # wrapTarget-style wiring: predecessor -> wrap -> after; body ids in blockData.
        edges = [
            _edge("start", "wrap"),
            _edge("wrap", "after", "output"),
            _edge("t1", "t2"),
            _edge("t2", "after"),
            _edge("after", "end"),
        ]
        process = DiagramConverter().convert({"nodes": nodes, "edges": edges})
        calls = _real_calls(process)
        assert [c.node_id for c in calls] == ["t1", "t2", "after"]
        assert [c.retry_count for c in calls] == [4, 4, 0]
        assert all(c.retry_delay_ms == 1000 for c in calls[:2])

    def test_body_member_without_any_edges_is_collected_once(self) -> None:
        nodes = [
            _node("start", "start"),
            _node(
                "rs", "retry-scope", retryCount=1, retryInterval="10ms", body=["solo"]
            ),
            _act("solo", "Log"),
            _act("after", "Log"),
            _node("end", "end"),
        ]
        edges = [_edge("start", "rs"), _edge("rs", "after"), _edge("after", "end")]
        process = DiagramConverter().convert({"nodes": nodes, "edges": edges})
        assert [c.node_id for c in _real_calls(process)] == ["solo", "after"]

    def test_removing_and_altering_block_updates_process(self) -> None:
        converter = DiagramConverter()
        diagram = _inline_diagram({"retryCount": 2, "retryInterval": "50ms"})
        p1 = converter.convert(diagram)
        assert _real_calls(p1)[0].retry_count == 2

        diagram["nodes"][1]["data"]["blockData"]["retryCount"] = 5
        diagram["nodes"][1]["data"]["blockData"]["retryInterval"] = "1s"
        p2 = converter.convert(diagram)
        assert _real_calls(p2)[0].retry_count == 5
        assert _real_calls(p2)[0].retry_delay_ms == 1000

        stripped_nodes = [n for n in diagram["nodes"] if n["id"] != "rs"]
        stripped_edges = [
            _edge("start", "a1"),
            *[
                e
                for e in diagram["edges"]
                if e["source"] not in ("start", "rs") and e["target"] != "rs"
            ],
        ]
        p3 = converter.convert({"nodes": stripped_nodes, "edges": stripped_edges})
        calls3 = _real_calls(p3)
        assert [c.node_id for c in calls3] == ["a1"]
        assert calls3[0].retry_count == 0

    def test_continue_on_error_flag_propagates(self) -> None:
        process = DiagramConverter().convert(
            _inline_diagram(
                {"retryCount": 1, "retryInterval": "1ms", "continueOnError": True}
            )
        )
        assert _real_calls(process)[0].continue_on_error is True

    def test_nested_retry_scope_inside_try_catch_branch(self) -> None:
        nodes = [
            _node("start", "start"),
            _node("tc", "try-catch"),
            _node("rs", "retry-scope", retryCount=2, retryInterval="10ms"),
            _act("inner", "Log"),
            _act("handler", "Log"),
            _act("after", "Log"),
            _node("end", "end"),
        ]
        edges = [
            _edge("start", "tc"),
            _edge("tc", "rs", "output"),
            _edge("rs", "inner"),
            _edge("tc", "handler", "error"),
            _edge("inner", "after"),
            _edge("handler", "after"),
            _edge("after", "end"),
        ]
        process = DiagramConverter().convert({"nodes": nodes, "edges": edges})
        tc_groups = [
            a for a in process.tasks[0].activities if isinstance(a, TryCatchGroup)
        ]
        assert len(tc_groups) == 1
        inner_calls = [
            a
            for a in tc_groups[0].try_activities
            if isinstance(a, ActivityCall) and a.library != "__bp__"
        ]
        assert [c.node_id for c in inner_calls] == ["inner"]
        assert inner_calls[0].retry_count == 2
        assert [c.node_id for c in _real_calls(process)] == ["after"]

    def test_body_activity_without_payload_surfaces_warning_not_silent_retry_drop(
        self,
    ) -> None:
        bad = _node("empty_act", "activity")  # no activity payload
        nodes = [
            _node("start", "start"),
            _node("rs", "retry-scope", retryCount=2, retryInterval="1s"),
            bad,
            _node("end", "end"),
        ]
        edges = [
            _edge("start", "rs"),
            _edge("rs", "empty_act"),
            _edge("empty_act", "end"),
        ]
        validation = ProcessValidator().validate_diagram(
            {"nodes": nodes, "edges": edges}
        )
        result_obj = DiagramConverter()
        process = result_obj.convert({"nodes": nodes, "edges": edges}, validation)
        assert process.tasks[0].activities is not None
        assert any("empty_act" in w for w in validation.warnings)
        assert "empty_act" in result_obj.skipped_node_ids


class TestRetryScopeValidator:
    def test_valid_inline_and_body_diagrams_pass(self) -> None:
        assert ProcessValidator().validate_diagram(_inline_diagram()).is_valid

    @pytest.mark.parametrize(
        ("fields", "expected_type"),
        [
            ({"retryCount": -1}, "INVALID_RETRY_SCOPE"),
            ({"retryCount": 1.5}, "INVALID_RETRY_SCOPE"),
            ({"retryCount": True}, "INVALID_RETRY_SCOPE"),
            ({"retryCount": 101}, "INVALID_RETRY_SCOPE"),
            ({"retryInterval": "abc"}, "INVALID_RETRY_INTERVAL"),
            ({"retryInterval": "-2s"}, "INVALID_RETRY_INTERVAL"),
            ({"retryInterval": -1}, "INVALID_RETRY_INTERVAL"),
            ({"condition": "${x} == 1"}, "UNSUPPORTED_RETRY_SCOPE"),
            ({"condition": 123}, "UNSUPPORTED_RETRY_SCOPE"),
            ({"continueOnError": "yes"}, "INVALID_RETRY_SCOPE"),
            ({"body": "bad"}, "INVALID_RETRY_SCOPE"),
            ({"body": ["missing"]}, "INVALID_RETRY_SCOPE"),
            ({"body": ["rs"]}, "INVALID_RETRY_SCOPE"),
            ({"body": [""]}, "INVALID_RETRY_SCOPE"),
        ],
    )
    def test_invalid_configs_error_loudly(
        self, fields: dict[str, Any], expected_type: str
    ) -> None:
        diagram = _inline_diagram(fields)
        result = ProcessValidator().validate_diagram(diagram)
        assert result.is_valid is False
        types = [e.error_type for e in result.errors]
        assert expected_type in types
        with pytest.raises(DiagramValidationError):
            DiagramConverter().convert(diagram)

    def test_empty_body_and_unsupported_nested_blocks_error(self) -> None:
        # No successors at all -> empty body.
        d1 = {
            "nodes": [
                _node("start", "start"),
                _node("rs", "retry-scope", retryCount=2),
            ],
            "edges": [_edge("start", "rs")],
        }
        r1 = ProcessValidator().validate_diagram(d1)
        assert not r1.is_valid
        assert "EMPTY_RETRY_SCOPE" in [e.error_type for e in r1.errors]

        # Nested control-flow group in body -> cannot map to per-activity retry.
        d2 = {
            "nodes": [
                _node("start", "start"),
                _node("rs", "retry-scope", retryCount=2, body=["tc"]),
                _node("tc", "try-catch"),
                _node("end", "end"),
            ],
            "edges": [_edge("start", "rs"), _edge("rs", "tc"), _edge("tc", "end")],
        }
        r2 = ProcessValidator().validate_diagram(d2)
        assert not r2.is_valid
        assert "UNSUPPORTED_RETRY_SCOPE" in [e.error_type for e in r2.errors]
        with pytest.raises(DiagramValidationError):
            DiagramConverter().convert(d2)


class _FlakyProbe:
    def __init__(self) -> None:
        self.calls = 0

    def ping(self) -> str:
        self.calls += 1
        if self.calls < 3:
            raise RuntimeError(f"transient {self.calls}")
        return "ok"


def test_round_trip_converter_execution_retries_and_succeeds(tmp_path: Path) -> None:
    from rpaforge.testing.runner import TestExecutor

    diagram = _inline_diagram({"retryCount": 2, "retryInterval": "1ms"})
    # Replace Flow.Log with our probe activity on retry body + a trailing Log check.
    diagram["nodes"][2]["data"]["blockData"]["activity"] = "Ping"
    diagram["nodes"][2]["data"]["blockData"]["library"] = "RetryProbe"
    diagram["nodes"][2]["data"]["outputVariable"] = "result"
    path = tmp_path / "retry.process.json"
    path.write_text(json.dumps(diagram), encoding="utf-8")

    from rpaforge.cli.run import load_diagram

    loaded = load_diagram(path)
    process = DiagramConverter().convert(loaded.document)
    probe = _FlakyProbe()
    executor = TestExecutor(
        allow_real=("RetryProbe.*",),
        register_libraries={"RetryProbe": probe},
    )
    engine = StudioEngine(executor=executor)
    result = engine.run(process)

    assert probe.calls == 3
    assert result.status.value == "PASS"
    assert result.variables.get("result") == "ok"

    # And via the rpaforge-test spec runner with an always-raising mock: 2 retries
    # = 3 attempts then exhausted failure (or pass with continueOnError).
    spec = RpaTestSpec(
        name="retry-exhausts",
        diagram=str(path),
        mocks=(MockSpec(activity="RetryProbe.Ping", raise_message="hard down"),),
        assertions=AssertionSpec(process_status="fail"),
    )
    spec_result = run_spec(spec)
    assert spec_result.passed, spec_result.failures
    failed_calls = [
        c
        for c in spec_result.calls
        if c.activity == "RetryProbe.Ping" and c.status == "fail"
    ]
    assert sum(c.times for c in failed_calls) == 3


def test_python_codegen_emits_retry_loop_without_duplicating_continuation() -> None:
    diagram = _inline_diagram(
        {"retryCount": 2, "retryInterval": "50ms"}, extra_after=True
    )
    code = CodeGenerator().generate(diagram)
    ast.parse(code)

    assert "import time" in code
    assert "range(3):" in code
    assert "time.sleep(0.05)" in code

    lines = code.splitlines()
    try_idx = next(i for i, line in enumerate(lines) if line.strip() == "try:")
    first_in_loop = lines[try_idx + 1]
    assert first_in_loop.startswith(" " * 12)
    all_first = [line for line in lines if "first_out =" in line]
    all_second = [line for line in lines if "second_out =" in line]
    assert len(all_first) == 1 and all_first[0].startswith(" " * 12)
    assert len(all_second) == 1 and all_second[0].startswith("    ")
    assert not all_second[0].startswith(" " * 8)
