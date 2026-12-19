"""Tests for the opt-in daemon orchestrator heartbeat (issue #924)."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from rpaforge.cli.run import RunExitCode
from rpaforge.runner import cli as runner_cli
from rpaforge.runner.daemon import RunnerDaemon, SQLiteEmbeddedQueue
from rpaforge.runner.logging import EventLogger
from rpaforge.runner.orchestrator_client import (
    OrchestratorHeartbeatConfig,
    OrchestratorHeartbeatError,
    RunnerHeartbeat,
)


class _StubOrchestrator:
    """Minimal recording stub for ``POST /orchestrator/v1/register``."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.requests: list[tuple[str | None, dict[str, Any]]] = []
        self._lock = threading.Lock()
        stub = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                with stub._lock:
                    stub.requests.append((self.headers.get("Authorization"), body))
                payload = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(stub.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args: Any) -> None:
                return None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture()
def stub():
    server = _StubOrchestrator()
    try:
        yield server
    finally:
        server.close()


def test_heartbeat_registers_immediately_and_refreshes(stub: _StubOrchestrator) -> None:
    heartbeat = RunnerHeartbeat(
        OrchestratorHeartbeatConfig(url=stub.url, token="daemon-tok", interval=0.05),
        payload_factory=lambda: {
            "id": "r1",
            "host": "h1",
            "queue": "jobs",
            "version": "0.7.0",
            "capabilities": {"backend": "sqlite"},
        },
    )
    heartbeat.start()
    try:
        assert heartbeat.heartbeats_sent == 1
        assert _wait_until(lambda: heartbeat.heartbeats_sent >= 3)
    finally:
        heartbeat.stop()
    count = heartbeat.heartbeats_sent
    time.sleep(0.1)
    assert heartbeat.heartbeats_sent == count  # stopped cleanly

    auth, body = stub.requests[0]
    assert auth == "Bearer daemon-tok"
    assert body["id"] == "r1"
    assert body["queue"] == "jobs"
    assert body["capabilities"] == {"backend": "sqlite"}
    assert heartbeat.last_error is None


def test_heartbeat_failure_is_non_fatal_and_recovers(stub: _StubOrchestrator) -> None:
    stub.status = 503
    events: list[tuple[str, dict]] = []

    class _Rec:
        def emit(self, name: str, **kwargs: Any) -> None:
            events.append((name, kwargs))

    heartbeat = RunnerHeartbeat(
        OrchestratorHeartbeatConfig(url=stub.url, token="bad", interval=0.05),
        payload_factory=lambda: {"id": "r1", "host": "h1", "queue": "q"},
        logger=_Rec(),  # type: ignore[arg-type]
    )
    heartbeat.start()
    try:
        assert heartbeat.heartbeats_sent == 0
        assert heartbeat.last_error is not None
        assert "503" in heartbeat.last_error
        assert any(
            e[0] == "log_message" and "heartbeat failed" in e[1]["message"]
            for e in events
        )
        stub.status = 200
        assert _wait_until(lambda: heartbeat.heartbeats_sent >= 1)
        assert heartbeat.last_error is None
    finally:
        heartbeat.stop()


def test_send_once_unreachable_raises_typed_error() -> None:
    heartbeat = RunnerHeartbeat(
        OrchestratorHeartbeatConfig(url="http://127.0.0.1:1", timeout=0.2),
        payload_factory=lambda: {"id": "r1"},
    )
    with pytest.raises(OrchestratorHeartbeatError):
        heartbeat.send_once()


def test_config_validation() -> None:
    with pytest.raises(ValueError):
        OrchestratorHeartbeatConfig(url="")
    with pytest.raises(ValueError):
        OrchestratorHeartbeatConfig(url="http://x", interval=0)


def test_daemon_without_heartbeat_unchanged(tmp_path: Path) -> None:
    daemon = RunnerDaemon(
        queue_name="q",
        backend=SQLiteEmbeddedQueue(db_path=tmp_path / "q.db"),
        max_tasks=0,
        logger=EventLogger(quiet=True),
    )
    assert daemon.heartbeat is None
    assert daemon.run() == 0


def test_daemon_runs_and_stops_heartbeat(tmp_path: Path) -> None:
    calls: list[str] = []

    class _FakeHeartbeat:
        def start(self) -> None:
            calls.append("start")

        def stop(self) -> None:
            calls.append("stop")

    daemon = RunnerDaemon(
        queue_name="q",
        backend=SQLiteEmbeddedQueue(db_path=tmp_path / "q.db"),
        max_tasks=0,
        logger=EventLogger(quiet=True),
        heartbeat=_FakeHeartbeat(),
    )
    assert daemon.run() == 0
    assert calls == ["start", "stop"]


class TestDaemonCliFlags:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RPAFORGE_ORCHESTRATOR_URL", raising=False)
        monkeypatch.delenv("RPAFORGE_ORCHESTRATOR_TOKEN", raising=False)
        monkeypatch.delenv("RPAFORGE_SERVE_TOKEN", raising=False)

    def test_token_without_url_is_config_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = runner_cli.main(
            [
                "daemon",
                "--queue",
                "q",
                "--db-path",
                str(tmp_path / "q.db"),
                "--max-tasks",
                "0",
                "--orchestrator-token",
                "tok",
                "--ndjson",
            ]
        )
        assert rc == int(RunExitCode.CONFIGURATION_ERROR)
        assert "requires --orchestrator" in capsys.readouterr().out

    def test_non_positive_interval_is_config_error(self, tmp_path: Path) -> None:
        rc = runner_cli.main(
            [
                "daemon",
                "--queue",
                "q",
                "--db-path",
                str(tmp_path / "q.db"),
                "--max-tasks",
                "0",
                "--orchestrator",
                "http://127.0.0.1:8770",
                "--orchestrator-heartbeat-interval",
                "0",
                "-q",
            ]
        )
        assert rc == int(RunExitCode.CONFIGURATION_ERROR)

    def test_build_heartbeat_payload_capabilities(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rpaforge.runner.daemon import PostgresEmbeddedQueue

        monkeypatch.setenv("RPAFORGE_SERVE_TOKEN", "serve-admin-should-not-be-used")
        args = runner_cli.create_parser().parse_args(
            [
                "daemon",
                "--queue",
                "fleet-q",
                "--orchestrator",
                "http://127.0.0.1:8770/",
                "--orchestrator-token",
                "daemon-only-tok",
            ]
        )
        logger = EventLogger(quiet=True)
        backend = PostgresEmbeddedQueue.__new__(PostgresEmbeddedQueue)
        heartbeat, error = runner_cli._build_heartbeat(args, backend, logger)
        assert error is None
        assert heartbeat is not None
        assert heartbeat.config.token == "daemon-only-tok"
        assert (
            heartbeat.config.register_url
            == "http://127.0.0.1:8770/orchestrator/v1/register"
        )
        payload = heartbeat._payload_factory()
        assert payload["queue"] == "fleet-q"
        assert payload["capabilities"]["backend"] == "postgres"
        assert payload["capabilities"]["otel"] is False
        assert "pid" in payload["capabilities"]

    def test_no_flags_returns_no_heartbeat(self) -> None:
        args = runner_cli.create_parser().parse_args(["daemon", "--queue", "q"])
        heartbeat, error = runner_cli._build_heartbeat(
            args,
            SQLiteEmbeddedQueue.__new__(SQLiteEmbeddedQueue),
            EventLogger(quiet=True),
        )
        assert heartbeat is None
        assert error is None
