"""Tests for the runner registry and /orchestrator/v1/runners (issue #924)."""

from __future__ import annotations

import http.client
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from rpaforge_orchestrator import cli
from rpaforge_orchestrator.app import (
    OrchestratorApp,
    OrchestratorConfig,
    make_handler,
)
from rpaforge_orchestrator.store import OrchestratorControlPlane
from tests._fake_pg import FakePgDatabase

NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)


def _http(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    if payload is not None:
        headers["Content-Length"] = str(len(payload))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=payload, headers=headers)
    response = conn.getresponse()
    data = json.loads(response.read().decode("utf-8"))
    conn.close()
    return response.status, data


@pytest.fixture()
def db() -> FakePgDatabase:
    return FakePgDatabase()


@pytest.fixture()
def cp(db: FakePgDatabase) -> OrchestratorControlPlane:
    return OrchestratorControlPlane(db.connect())


@pytest.fixture()
def server(cp: OrchestratorControlPlane, tmp_path):
    tokens = tmp_path / "tokens.txt"
    tokens.write_text(
        "root-tok:admin\ndaemon-tok:trigger\nviewer-tok:read\n",
        encoding="utf-8",
    )
    app = OrchestratorApp(
        OrchestratorConfig(token_file=tokens, runner_stale_after_sec=60.0),
        control_plane=cp,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], app
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


class TestRunnerStore:
    def test_register_preserves_first_seen_and_refreshes_last_seen(
        self, cp: OrchestratorControlPlane
    ) -> None:
        first = cp.register_runner(
            runner_id="host-a:jobs:101",
            host="host-a",
            queue_name="jobs",
            version="0.7.0",
            capabilities={"backend": "sqlite", "otel": False},
            now=NOW,
        )
        assert first["first_seen"] == NOW.isoformat()
        assert first["last_seen"] == NOW.isoformat()
        assert first["alive"] is True

        later = NOW + timedelta(seconds=30)
        second = cp.register_runner(
            runner_id="host-a:jobs:101",
            host="host-a",
            queue_name="jobs",
            version="0.7.0",
            capabilities={"backend": "sqlite", "otel": True},
            now=later,
        )
        assert second["first_seen"] == NOW.isoformat()
        assert second["last_seen"] == later.isoformat()
        assert second["capabilities"]["otel"] is True
        assert cp.runner_counts(stale_after_sec=90.0, now=later) == {
            "total": 1,
            "alive": 1,
        }

    def test_staleness_window_marks_dead_runners(
        self, cp: OrchestratorControlPlane
    ) -> None:
        cp.register_runner(
            runner_id="fresh",
            host="h1",
            queue_name="q",
            version="0.7.0",
            capabilities={},
            now=NOW,
        )
        cp.register_runner(
            runner_id="stale",
            host="h2",
            queue_name="q",
            version="0.7.0",
            capabilities={},
            now=NOW - timedelta(seconds=120),
        )
        report = cp.list_runners(stale_after_sec=90.0, now=NOW)
        assert report["total"] == 2
        assert report["alive"] == 1
        by_id = {r["id"]: r for r in report["runners"]}
        assert by_id["fresh"]["alive"] is True
        assert by_id["fresh"]["age_sec"] == 0.0
        assert by_id["stale"]["alive"] is False
        assert by_id["stale"]["age_sec"] == 120.0


class TestRunnerEndpoints:
    def test_register_requires_trigger_scope(self, server) -> None:
        port, _ = server
        body = {"id": "r1", "host": "h1", "queue": "jobs", "version": "0.7.0"}
        assert _http(port, "POST", "/orchestrator/v1/register", body)[0] == 401
        assert (
            _http(
                port,
                "POST",
                "/orchestrator/v1/register",
                body,
                token="viewer-tok",
            )[0]
            == 403
        )
        status, payload = _http(
            port, "POST", "/orchestrator/v1/register", body, token="daemon-tok"
        )
        assert status == 200
        assert payload["runner"]["id"] == "r1"
        assert payload["runner"]["alive"] is True

    def test_register_validates_payload(self, server) -> None:
        port, _ = server
        for bad in (
            {"queue": "jobs"},
            {"host": "h1"},
            {"host": "h1", "queue": "jobs", "capabilities": ["not-a-dict"]},
            {"host": "", "queue": "jobs"},
        ):
            status, _ = _http(
                port, "POST", "/orchestrator/v1/register", bad, token="daemon-tok"
            )
            assert status == 400, bad

    def test_dead_runners_drop_out_unless_include_dead(
        self, server, cp: OrchestratorControlPlane
    ) -> None:
        port, _ = server
        cp.register_runner(
            runner_id="alive-1",
            host="h1",
            queue_name="jobs",
            version="0.7.0",
            capabilities={"backend": "postgres"},
            now=datetime.now(timezone.utc),
        )
        cp.register_runner(
            runner_id="dead-1",
            host="h2",
            queue_name="jobs",
            version="0.7.0",
            capabilities={},
            now=datetime.now(timezone.utc) - timedelta(seconds=300),
        )

        assert _http(port, "GET", "/orchestrator/v1/runners")[0] == 401
        status, live = _http(
            port, "GET", "/orchestrator/v1/runners", token="viewer-tok"
        )
        assert status == 200
        assert live["total"] == 2
        assert live["alive"] == 1
        assert [r["id"] for r in live["runners"]] == ["alive-1"]

        status, all_rows = _http(
            port, "GET", "/orchestrator/v1/runners?include_dead=1", token="viewer-tok"
        )
        assert status == 200
        assert {r["id"]: r["alive"] for r in all_rows["runners"]} == {
            "alive-1": True,
            "dead-1": False,
        }

    def test_metrics_exposes_runner_counts(self, server) -> None:
        port, _ = server
        _http(
            port,
            "POST",
            "/orchestrator/v1/register",
            {"id": "m1", "host": "h1", "queue": "q"},
            token="daemon-tok",
        )
        _, metrics = _http(port, "GET", "/metrics", token="viewer-tok")
        assert metrics["runners"] == {"total": 1, "alive": 1}


class TestRunnerCli:
    def test_stale_window_flag_forwarded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, OrchestratorConfig] = {}

        def _fake_serve(config: OrchestratorConfig) -> int:
            captured["config"] = config
            return 0

        monkeypatch.setattr(cli, "serve", _fake_serve)
        assert (
            cli.main(
                ["--dsn", "postgresql://x/db", "--runner-stale-after-sec", "45", "-q"]
            )
            == 0
        )
        assert captured["config"].runner_stale_after_sec == 45.0

    def test_non_positive_stale_window_rejected(self) -> None:
        assert (
            cli.main(
                ["--dsn", "postgresql://x/db", "--runner-stale-after-sec", "0", "-q"]
            )
            == 4
        )


@pytest.mark.skipif(
    not os.environ.get("RPAFORGE_TEST_PG_DSN"),
    reason="set RPAFORGE_TEST_PG_DSN to run real-Postgres runner registry e2e",
)
def test_real_postgres_runner_registry() -> None:
    cp = OrchestratorControlPlane(os.environ["RPAFORGE_TEST_PG_DSN"])
    runner_id = f"e2e-runner-{os.getpid()}"
    cp.register_runner(
        runner_id=runner_id,
        host="e2e-host",
        queue_name="e2e-queue",
        version="0.7.0",
        capabilities={"backend": "postgres"},
    )
    report = cp.list_runners(stale_after_sec=60.0)
    match = [r for r in report["runners"] if r["id"] == runner_id]
    assert len(match) == 1
    assert match[0]["alive"] is True
    assert match[0]["capabilities"] == {"backend": "postgres"}
