"""End-to-end: rpaforge-runner daemon heartbeats into rpaforge-orchestrator (issue #924).

Covers the real HTTP path: ``rpaforge-runner daemon --orchestrator ...`` with a
local SQLite work queue registers into the orchestrator's PostgreSQL control
plane (transport over HTTP, storage in Postgres).
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from rpaforge.runner import cli as runner_cli
from rpaforge.runner.daemon import RunnerDaemon, SQLiteEmbeddedQueue
from rpaforge.runner.orchestrator_client import (
    OrchestratorHeartbeatConfig,
    RunnerHeartbeat,
)
from rpaforge_orchestrator.app import (
    OrchestratorConfig,
    build_server,
)
from rpaforge_orchestrator.leader import PgAdvisoryLeader
from rpaforge_orchestrator.store import OrchestratorControlPlane
from tests._fake_pg import FakePgDatabase


@pytest.fixture()
def orchestrator():
    db = FakePgDatabase()
    leader = PgAdvisoryLeader(connect=db.connect, poll_interval=0.05)
    httpd, app = build_server(
        OrchestratorConfig(
            port=0,
            token="orch-secret",
            runner_stale_after_sec=0.4,
            quiet=True,
        ),
        control_plane=OrchestratorControlPlane(db.connect()),
        leader=leader,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", app, db
    finally:
        app.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_sqlite_daemon_registers_and_drops_out_when_stale(
    orchestrator, tmp_path: Path
) -> None:
    url, _app, _db = orchestrator
    heartbeat = RunnerHeartbeat(
        OrchestratorHeartbeatConfig(url=url, token="orch-secret", interval=0.08),
        payload_factory=lambda: {
            "id": "daemon-e2e-1",
            "host": "test-host",
            "queue": "jobs",
            "version": "0.7.0",
            "capabilities": {"backend": "sqlite", "otel": False, "mcp": False},
        },
    )
    daemon = RunnerDaemon(
        queue_name="jobs",
        backend=SQLiteEmbeddedQueue(db_path=tmp_path / "queue.db"),
        poll_interval=0.05,
        heartbeat=heartbeat,
    )
    thread = threading.Thread(target=daemon.run, daemon=True)
    thread.start()
    try:
        assert _wait_until(lambda: heartbeat.heartbeats_sent >= 2)
        status, report = _app.runners_payload(authorization_header="Bearer orch-secret")
        assert status == 200
        assert report["alive"] == 1
        runner = report["runners"][0]
        assert runner["id"] == "daemon-e2e-1"
        assert runner["queue"] == "jobs"
        assert runner["capabilities"]["backend"] == "sqlite"
        first_seen = runner["first_seen"]
        time.sleep(0.12)
        _, refreshed = _app.runners_payload(authorization_header="Bearer orch-secret")
        assert refreshed["runners"][0]["first_seen"] == first_seen
        assert refreshed["runners"][0]["age_sec"] < 0.3
    finally:
        daemon.stop()
        thread.join(timeout=3.0)

    # After the daemon stops, heartbeats cease and it drops out of /runners.
    assert _wait_until(
        lambda: (
            _app.runners_payload(authorization_header="Bearer orch-secret")[1]["alive"]
            == 0
        ),
        timeout=3.0,
    )
    _, all_rows = _app.runners_payload(
        include_dead=True, authorization_header="Bearer orch-secret"
    )
    assert all_rows["total"] == 1
    assert all_rows["runners"][0]["alive"] is False


def test_daemon_cli_wires_orchestrator_flags(
    orchestrator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, app, _db = orchestrator
    monkeypatch.setenv("RPAFORGE_ORCHESTRATOR_TOKEN", "orch-secret")
    monkeypatch.setenv("RPAFORGE_ORCHESTRATOR_URL", url)
    rc = runner_cli.main(
        [
            "daemon",
            "--queue",
            "cli-jobs",
            "--db-path",
            str(tmp_path / "cli.db"),
            "--max-tasks",
            "0",
            "--orchestrator-heartbeat-interval",
            "0.1",
            "-q",
        ]
    )
    assert rc == 0
    status, report = app.runners_payload(authorization_header="Bearer orch-secret")
    assert status == 200
    assert report["total"] == 1
    runner = report["runners"][0]
    assert runner["queue"] == "cli-jobs"
    assert runner["host"]
    assert runner["capabilities"]["backend"] == "sqlite"
    assert isinstance(runner["capabilities"]["pid"], int)
