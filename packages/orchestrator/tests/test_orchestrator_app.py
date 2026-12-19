"""Tests for the orchestrator HTTP application skeleton (issue #923)."""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from rpaforge_orchestrator.app import (
    OrchestratorApp,
    OrchestratorConfig,
    build_server,
    make_handler,
)
from rpaforge_orchestrator.leader import DEFAULT_LEADER_LOCK_KEY, PgAdvisoryLeader
from rpaforge_orchestrator.store import (
    OrchestratorControlPlane,
    OrchestratorStorageError,
)
from tests._fake_pg import FakePgDatabase


def _request(
    port: int,
    path: str,
    headers: dict[str, str] | None = None,
    method: str = "GET",
) -> tuple[int, dict[str, Any], dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, headers=headers or {})
    response = conn.getresponse()
    raw_headers = {k.lower(): v for k, v in response.getheaders()}
    payload = json.loads(response.read().decode("utf-8"))
    conn.close()
    return response.status, payload, raw_headers


@pytest.fixture()
def db() -> FakePgDatabase:
    return FakePgDatabase()


@pytest.fixture()
def app(db: FakePgDatabase) -> OrchestratorApp:
    config = OrchestratorConfig(token="admin-tok")
    return OrchestratorApp(config, control_plane=OrchestratorControlPlane(db.connect()))


@pytest.fixture()
def running(app: OrchestratorApp):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], app
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


class TestControlPlane:
    def test_requires_postgres_dsn_no_sqlite_fallback(self) -> None:
        with pytest.raises(OrchestratorStorageError, match="PostgreSQL DSN"):
            OrchestratorControlPlane(None)
        with pytest.raises(OrchestratorStorageError, match="PostgreSQL DSN"):
            OrchestratorControlPlane("   ")

    def test_migration_and_meta_round_trip(self, db: FakePgDatabase) -> None:
        cp = OrchestratorControlPlane(db.connect())
        assert "orchestrator_meta" in db.tables
        assert cp.ping() is True
        assert cp.get_meta("cluster") is None
        cp.set_meta("cluster", "fleet-a")
        cp.set_meta("cluster", "fleet-b")
        assert cp.get_meta("cluster") == "fleet-b"
        assert cp.stats() == {
            "backend": "postgres",
            "reachable": True,
            "meta_entries": 1,
        }


class TestHealthAndMetrics:
    def test_anonymous_healthz_is_minimal(self, running) -> None:
        port, _ = running
        status, payload, headers = _request(port, "/healthz")
        assert status == 200
        assert payload == {"status": "ok"}
        assert headers["vary"] == "Origin"
        assert "access-control-allow-origin" not in headers

    def test_authenticated_healthz_exposes_leader_and_backend(self, running) -> None:
        port, _ = running
        status, payload, _ = _request(
            port, "/healthz", {"Authorization": "Bearer admin-tok"}
        )
        assert status == 200
        assert payload["service"] == "rpaforge-orchestrator"
        assert payload["control_plane"] == "postgres"
        assert payload["is_leader"] is False
        assert "uptime_sec" in payload

    def test_metrics_anonymous_vs_authenticated(self, running) -> None:
        port, _ = running
        status, anon, _ = _request(port, "/metrics")
        assert status == 200
        assert "control_plane" not in anon

        status, authed, _ = _request(port, "/metrics", {"X-Auth-Token": "admin-tok"})
        assert status == 200
        assert authed["control_plane"]["backend"] == "postgres"
        assert authed["leader"]["lock_key"] == DEFAULT_LEADER_LOCK_KEY
        assert authed["leader"]["is_leader"] is False

    def test_require_auth_health(self, db: FakePgDatabase) -> None:
        app = OrchestratorApp(
            OrchestratorConfig(token="tok", require_auth_health=True),
            control_plane=OrchestratorControlPlane(db.connect()),
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            port = httpd.server_address[1]
            assert _request(port, "/healthz")[0] == 401
            assert _request(port, "/healthz", {"Authorization": "Bearer tok"})[0] == 200
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)


class TestStatusAuthAndLimits:
    def test_status_requires_token(self, running) -> None:
        port, _ = running
        assert _request(port, "/orchestrator/v1/status")[0] == 401
        assert (
            _request(
                port,
                "/orchestrator/v1/status",
                {"Authorization": "Bearer wrong"},
            )[0]
            == 401
        )
        status, payload, _ = _request(
            port, "/orchestrator/v1/status", {"Authorization": "Bearer admin-tok"}
        )
        assert status == 200
        assert payload["control_plane"]["reachable"] is True

    def test_auth_disabled_fails_closed(self, db: FakePgDatabase) -> None:
        app = OrchestratorApp(
            OrchestratorConfig(),
            control_plane=OrchestratorControlPlane(db.connect()),
        )
        status, payload = app.status_payload("Bearer anything")
        assert status == 403
        assert "auth disabled" in payload["error"]

    def test_auth_failure_rate_limit_returns_429(self, db: FakePgDatabase) -> None:
        app = OrchestratorApp(
            OrchestratorConfig(token="tok", auth_max_failures=2),
            control_plane=OrchestratorControlPlane(db.connect()),
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            port = httpd.server_address[1]
            assert _request(port, "/orchestrator/v1/status")[0] == 401
            assert _request(port, "/orchestrator/v1/status")[0] == 401
            status, payload, headers = _request(
                port, "/orchestrator/v1/status", {"Authorization": "Bearer wrong"}
            )
            assert status == 429
            assert "slow down" in payload["error"]
            assert int(headers["retry-after"]) >= 1
            assert (
                _request(
                    port, "/orchestrator/v1/status", {"Authorization": "Bearer tok"}
                )[0]
                == 200
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)

    def test_deny_cross_origin(self, db: FakePgDatabase) -> None:
        app = OrchestratorApp(
            OrchestratorConfig(token="tok", deny_cross_origin=True),
            control_plane=OrchestratorControlPlane(db.connect()),
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            port = httpd.server_address[1]
            status, _, headers = _request(
                port, "/healthz", {"Origin": "https://evil.example"}
            )
            assert status == 403
            assert "access-control-allow-origin" not in headers
            assert _request(port, "/healthz")[0] == 200
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)

    def test_unknown_route_and_method(self, running) -> None:
        port, _ = running
        headers = {"Authorization": "Bearer admin-tok"}
        assert _request(port, "/nope", headers)[0] == 404
        assert _request(port, "/healthz", method="POST")[0] == 405


class TestBuildServer:
    def test_build_server_starts_and_stops_leader(self, db: FakePgDatabase) -> None:
        leader = PgAdvisoryLeader(
            connect=db.connect, poll_interval=0.05, reconnect_delay=0.05
        )
        httpd, app = build_server(
            OrchestratorConfig(port=0, token="tok", quiet=True),
            control_plane=OrchestratorControlPlane(db.connect()),
            leader=leader,
        )
        try:
            deadline = time.monotonic() + 3.0
            while not leader.is_leader and time.monotonic() < deadline:
                time.sleep(0.02)
            assert leader.is_leader is True
            assert app.health_payload()["is_leader"] is True
            status, payload = app.status_payload("Bearer tok")
            assert status == 200
            assert payload["leader"]["is_leader"] is True
        finally:
            app.stop()
            httpd.server_close()
        assert leader.is_leader is False
        assert db.advisory_locks == {}
