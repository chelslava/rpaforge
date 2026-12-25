"""Tests for server-side schedule ownership in the orchestrator (issue #925)."""

from __future__ import annotations

import http.client
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from rpaforge.queues.models import QueueItem
from rpaforge.queues.sqlite_store import SQLiteQueueStore
from rpaforge.runner.schedules import (
    ScheduleManager,
    ScheduleState,
    parse_schedule_entry,
)
from rpaforge_orchestrator import cli
from rpaforge_orchestrator.app import OrchestratorConfig, build_server
from rpaforge_orchestrator.leader import PgAdvisoryLeader
from rpaforge_orchestrator.schedules import OrchestratorScheduleManager
from rpaforge_orchestrator.store import OrchestratorControlPlane
from tests._fake_pg import FakePgDatabase

UTC = timezone.utc
T0 = datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC)


class _RecordingQueueStore:
    """Thread-safe in-memory queue store capturing scheduled enqueues."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.items: list[dict[str, Any]] = []

    def add_item(
        self,
        queue_name: str,
        payload: dict[str, Any],
        reference: str | None = None,
        priority: str = "Normal",
    ) -> QueueItem:
        with self._lock:
            item = QueueItem(
                id=f"item-{len(self.items) + 1}",
                queue_name=queue_name,
                payload=payload,
                reference=reference,
                priority=priority,  # type: ignore[arg-type]
            )
            self.items.append(
                {
                    "id": item.id,
                    "queue": queue_name,
                    "payload": payload,
                    "reference": reference,
                    "priority": str(priority),
                }
            )
            return item


def _spec(
    name: str = "morning",
    cron: str = "* * * * *",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "name": name,
        "cron": cron,
        "diagram_path": "processes/a.process",
        "variables": {"env": "prod"},
        **extra,
    }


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
def queue_store() -> _RecordingQueueStore:
    return _RecordingQueueStore()


def _leader(db: FakePgDatabase) -> PgAdvisoryLeader:
    leader = PgAdvisoryLeader(connect=db.connect, poll_interval=0.04)
    leader.start()
    return leader


class TestScheduleStore:
    def test_crud_round_trip(self, cp: OrchestratorControlPlane) -> None:
        cp.upsert_schedule(
            name="b-sched",
            queue_name="jobs",
            spec=_spec("b-sched"),
            now=T0,
        )
        cp.upsert_schedule(
            name="a-sched",
            queue_name="high",
            spec=_spec("a-sched", cron="0 9 * * *"),
            now=T0,
        )
        rows = cp.list_schedules()
        assert [r["name"] for r in rows] == ["a-sched", "b-sched"]
        assert cp.schedule_count() == 2
        assert cp.delete_schedule("a-sched") is True
        assert cp.delete_schedule("a-sched") is False
        assert cp.schedule_count() == 1

    def test_atomic_window_claim_is_monotonic(
        self, cp: OrchestratorControlPlane
    ) -> None:
        assert cp.claim_schedule_window("s1", T0) is True
        assert cp.claim_schedule_window("s1", T0) is False
        assert cp.claim_schedule_window("s1", T0 - timedelta(minutes=1)) is False
        assert cp.get_schedule_cursor("s1") == T0
        assert cp.claim_schedule_window("s1", T0 + timedelta(minutes=1)) is True


class TestScheduleManager:
    def test_follower_stays_idle(
        self,
        db: FakePgDatabase,
        cp: OrchestratorControlPlane,
        queue_store: _RecordingQueueStore,
    ) -> None:
        competitor = PgAdvisoryLeader(connect=db.connect)
        assert competitor.try_acquire_once() is True
        follower = PgAdvisoryLeader(connect=db.connect, poll_interval=0.04)
        follower.start()
        try:
            assert follower.is_leader is False
            cp.upsert_schedule(name="s1", queue_name="jobs", spec=_spec(), now=T0)
            mgr = OrchestratorScheduleManager(
                control_plane=cp,
                leader=follower,
                queue_store=queue_store,
                clock=lambda: T0,
            )
            assert mgr.tick(T0 + timedelta(minutes=5)) == []
            assert queue_store.items == []
        finally:
            follower.stop()
            competitor.release_once()

    def test_cron_parity_with_single_host_manager(
        self, cp: OrchestratorControlPlane, tmp_path: Path
    ) -> None:
        anchor = T0
        now = T0 + timedelta(minutes=7, seconds=30)
        for policy in ("skip", "catch_up"):
            entry = _spec(f"parity-{policy}", missed_run_policy=policy)
            cp.upsert_schedule(
                name=entry["name"], queue_name="jobs", spec=entry, now=anchor
            )

            local_store = SQLiteQueueStore(db_path=tmp_path / f"{policy}.db")
            local_mgr = ScheduleManager(
                specs=[parse_spec(entry)],
                state=ScheduleState(),
                store=local_store,
                queue_name="jobs",
                anchor=anchor,
            )
            local_items = local_mgr.tick(now)

            orch_queue = _RecordingQueueStore()
            orch_mgr = OrchestratorScheduleManager(
                control_plane=cp,
                leader=_AlwaysLeader(),
                queue_store=orch_queue,
                clock=lambda: anchor,
            )
            orch_items = orch_mgr.tick(now)

            assert len(orch_items) == len(local_items)
            for orch_row, recorded, local_item in zip(
                orch_items, orch_queue.items, local_items, strict=True
            ):
                assert orch_row["queue"] == local_item.queue_name
                assert recorded["payload"] == local_item.payload
                assert recorded["priority"].endswith(local_item.priority.value)

    def test_two_orchestrators_enqueue_due_occurrence_exactly_once(
        self,
        db: FakePgDatabase,
        cp: OrchestratorControlPlane,
        queue_store: _RecordingQueueStore,
    ) -> None:
        cp.upsert_schedule(name="s1", queue_name="jobs", spec=_spec(), now=T0)
        leader_a = _leader(db)
        leader_b = _leader(db)
        try:
            deadline = time.monotonic() + 2.0
            while (
                leader_a.is_leader == leader_b.is_leader
            ) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert leader_a.is_leader != leader_b.is_leader

            mgr_a = OrchestratorScheduleManager(
                control_plane=cp,
                leader=leader_a,
                queue_store=queue_store,
                clock=lambda: T0,
            )
            mgr_b = OrchestratorScheduleManager(
                control_plane=cp,
                leader=leader_b,
                queue_store=queue_store,
                clock=lambda: T0,
            )
            now = T0 + timedelta(minutes=1)
            results: list[list[dict[str, Any]]] = []
            threads = [
                threading.Thread(target=lambda m=m: results.append(m.tick(now)))
                for m in (mgr_a, mgr_b)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=2.0)

            assert len(queue_store.items) == 1
            assert sum(len(r) for r in results) == 1
        finally:
            leader_a.stop()
            leader_b.stop()

    def test_transactional_claim_prevents_double_fire_even_under_split_brain(
        self,
        cp: OrchestratorControlPlane,
        queue_store: _RecordingQueueStore,
    ) -> None:
        # Even if a stale partitioned leader briefly believes it still leads,
        # the atomic monotonic upsert in orchestrator_schedule_state lets only
        # one window claim through for the same instant.
        cp.upsert_schedule(name="s1", queue_name="jobs", spec=_spec(), now=T0)
        mgr_a = OrchestratorScheduleManager(
            control_plane=cp,
            leader=_AlwaysLeader(),
            queue_store=queue_store,
            clock=lambda: T0,
        )
        mgr_b = OrchestratorScheduleManager(
            control_plane=cp,
            leader=_AlwaysLeader(),
            queue_store=queue_store,
            clock=lambda: T0,
        )
        now = T0 + timedelta(minutes=1)
        assert len(mgr_a.tick(now)) == 1
        assert mgr_b.tick(now) == []
        assert len(queue_store.items) == 1

    def test_failover_continues_from_pg_cursor_without_replay(
        self,
        cp: OrchestratorControlPlane,
        queue_store: _RecordingQueueStore,
    ) -> None:
        cp.upsert_schedule(name="s1", queue_name="jobs", spec=_spec(), now=T0)
        leader_a = _AlwaysLeader()
        mgr_a = OrchestratorScheduleManager(
            control_plane=cp, leader=leader_a, queue_store=queue_store, clock=lambda: T0
        )
        assert len(mgr_a.tick(T0 + timedelta(minutes=1))) == 1
        leader_a.stop()

        leader_b = _AlwaysLeader()
        mgr_b = OrchestratorScheduleManager(
            control_plane=cp, leader=leader_b, queue_store=queue_store, clock=lambda: T0
        )
        # Restarting on a new leader at the same instant does not re-fire.
        assert mgr_b.tick(T0 + timedelta(minutes=1)) == []
        assert len(mgr_b.tick(T0 + timedelta(minutes=2))) == 1
        assert len(queue_store.items) == 2

    def test_catch_up_bounded_at_10000_occurrences(
        self,
        cp: OrchestratorControlPlane,
        queue_store: _RecordingQueueStore,
    ) -> None:
        cp.upsert_schedule(
            name="every-minute",
            queue_name="jobs",
            spec=_spec(missed_run_policy="catch_up"),
            now=T0,
        )
        mgr = OrchestratorScheduleManager(
            control_plane=cp,
            leader=_AlwaysLeader(),
            queue_store=queue_store,
            clock=lambda: T0,
        )
        # 10005 minutes of missed occurrences -> capped at exactly 10000.
        enqueued = mgr.tick(T0 + timedelta(minutes=10005))
        assert len(enqueued) == 10000
        assert len(queue_store.items) == 10000

    def test_skip_policy_enqueues_only_latest(
        self,
        cp: OrchestratorControlPlane,
        queue_store: _RecordingQueueStore,
    ) -> None:
        cp.upsert_schedule(
            name="skip-me",
            queue_name="jobs",
            spec=_spec(missed_run_policy="skip"),
            now=T0,
        )
        mgr = OrchestratorScheduleManager(
            control_plane=cp,
            leader=_AlwaysLeader(),
            queue_store=queue_store,
            clock=lambda: T0,
        )
        assert len(mgr.tick(T0 + timedelta(minutes=10))) == 1


class _AlwaysLeader:
    @property
    def is_leader(self) -> bool:
        return True

    def stop(self) -> None:
        return None


def parse_spec(entry: dict[str, Any]):
    return parse_schedule_entry(entry)


@pytest.fixture()
def server(
    db: FakePgDatabase,
    cp: OrchestratorControlPlane,
    queue_store: _RecordingQueueStore,
    tmp_path: Path,
):
    tokens = tmp_path / "tokens.txt"
    tokens.write_text(
        "root-tok:admin\ndaemon-tok:trigger\nviewer-tok:read\n", encoding="utf-8"
    )
    httpd, app = build_server(
        OrchestratorConfig(
            port=0,
            token_file=tokens,
            schedule_poll_interval=0,
            queue_store=queue_store,
            quiet=True,
        ),
        control_plane=cp,
        leader=_leader(db),
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], app
    finally:
        app.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


class TestScheduleEndpoints:
    def test_put_get_delete_without_filesystem(self, server) -> None:
        port, _ = server
        spec = _spec("nightly", cron="0 2 * * *", queue="jobs")
        assert _http(port, "GET", "/orchestrator/v1/schedules")[0] == 401
        assert (
            _http(
                port,
                "PUT",
                "/orchestrator/v1/schedules/nightly",
                spec,
                token="daemon-tok",
            )[0]
            == 403
        )
        assert (
            _http(
                port,
                "PUT",
                "/orchestrator/v1/schedules/nightly",
                spec,
                token="viewer-tok",
            )[0]
            == 403
        )

        status, saved = _http(
            port, "PUT", "/orchestrator/v1/schedules/nightly", spec, token="root-tok"
        )
        assert status == 200
        assert saved["schedule"]["queue"] == "jobs"
        assert saved["schedule"]["cron"] == "0 2 * * *"

        for path in ("/orchestrator/v1/schedules", "/schedules"):
            status, listing = _http(port, "GET", path, token="viewer-tok")
            assert status == 200
            assert [s["name"] for s in listing["schedules"]] == ["nightly"]

        # Control Tower-compatible alias works for mutation too.
        assert _http(port, "DELETE", "/schedules/nightly", token="root-tok")[0] == 200
        assert (
            _http(
                port, "DELETE", "/orchestrator/v1/schedules/nightly", token="root-tok"
            )[0]
            == 404
        )

    def test_validation_errors(self, server) -> None:
        port, _ = server
        assert (
            _http(
                port,
                "PUT",
                "/orchestrator/v1/schedules/a",
                _spec("b", queue="q"),
                token="root-tok",
            )[0]
            == 400
        )
        assert (
            _http(
                port,
                "PUT",
                "/orchestrator/v1/schedules/a",
                _spec("a"),
                token="root-tok",
            )[0]
            == 400
        )
        assert (
            _http(
                port,
                "PUT",
                "/orchestrator/v1/schedules/a",
                _spec("a", cron="bad", queue="q"),
                token="root-tok",
            )[0]
            == 400
        )

    def test_metrics_exposes_schedules(self, server) -> None:
        port, _ = server
        _http(
            port,
            "PUT",
            "/orchestrator/v1/schedules/s1",
            _spec("s1", queue="q"),
            token="root-tok",
        )
        _, metrics = _http(port, "GET", "/metrics", token="viewer-tok")
        assert metrics["schedules"]["total"] == 1


@pytest.fixture()
def rbac_server(db: FakePgDatabase, cp: OrchestratorControlPlane, tmp_path: Path):
    tokens = tmp_path / "tokens.txt"
    tokens.write_text(
        "root-tok:admin\nviewer-tok:read\njobs-ops:ops-bot:admin:jobs\n",
        encoding="utf-8",
    )
    httpd, app = build_server(
        OrchestratorConfig(
            port=0,
            token_file=tokens,
            schedule_poll_interval=0,
            quiet=True,
        ),
        control_plane=cp,
        leader=_leader(db),
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], app
    finally:
        app.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


class TestScheduleGrants:
    """Queue-grant enforcement on schedule mutations + identity (issue #926)."""

    def test_put_grant_enforced(self, rbac_server) -> None:
        port, _ = rbac_server
        status, payload = _http(
            port,
            "PUT",
            "/orchestrator/v1/schedules/billing-nightly",
            _spec("billing-nightly", queue="billing"),
            token="jobs-ops",
        )
        assert status == 403
        assert "billing" in payload["error"]
        assert "ops-bot" in payload["error"]

        status, saved = _http(
            port,
            "PUT",
            "/orchestrator/v1/schedules/jobs-nightly",
            _spec("jobs-nightly", queue="jobs"),
            token="jobs-ops",
        )
        assert status == 200
        assert saved["schedule"]["queue"] == "jobs"

        # Admin without grants is unaffected.
        status, _ = _http(
            port,
            "PUT",
            "/orchestrator/v1/schedules/billing-daily",
            _spec("billing-daily", queue="billing"),
            token="root-tok",
        )
        assert status == 200

    def test_delete_grant_enforced(self, rbac_server) -> None:
        port, _ = rbac_server
        _http(
            port,
            "PUT",
            "/orchestrator/v1/schedules/billing-nightly",
            _spec("billing-nightly", queue="billing"),
            token="root-tok",
        )
        _http(
            port,
            "PUT",
            "/orchestrator/v1/schedules/jobs-nightly",
            _spec("jobs-nightly", queue="jobs"),
            token="root-tok",
        )

        status, payload = _http(
            port,
            "DELETE",
            "/orchestrator/v1/schedules/billing-nightly",
            token="jobs-ops",
        )
        assert status == 403
        assert "billing" in payload["error"]

        # Own queue is deletable; admin unaffected on the billing one.
        assert (
            _http(
                port,
                "DELETE",
                "/orchestrator/v1/schedules/jobs-nightly",
                token="jobs-ops",
            )[0]
            == 200
        )
        assert (
            _http(
                port,
                "DELETE",
                "/orchestrator/v1/schedules/billing-nightly",
                token="root-tok",
            )[0]
            == 200
        )
        # Unknown schedule still answers 404 (not a grant leak).
        status, _ = _http(
            port,
            "DELETE",
            "/orchestrator/v1/schedules/ghost",
            token="root-tok",
        )
        assert status == 404

    def test_upsert_event_carries_identity(
        self, cp: OrchestratorControlPlane, tmp_path: Path
    ) -> None:
        import io
        import json as jsonlib

        from rpaforge.runner.logging import EventLogger
        from rpaforge_orchestrator.app import OrchestratorApp, OrchestratorConfig

        stream = io.StringIO()
        tokens = tmp_path / "tokens.txt"
        tokens.write_text("jobs-ops:ops-bot:admin:jobs\n", encoding="utf-8")
        app = OrchestratorApp(
            OrchestratorConfig(
                token_file=tokens,
                event_logger=EventLogger(stream=stream, ndjson=True),
                quiet=True,
            ),
            control_plane=cp,
        )
        status, _ = app.put_schedule(
            "nightly",
            _spec("nightly", queue="jobs"),
            authorization_header="Bearer jobs-ops",
        )
        assert status == 200
        events = [
            jsonlib.loads(line) for line in stream.getvalue().splitlines() if line
        ]
        assert events[-1]["event"] == "orchestrator_schedule_upserted"
        assert events[-1]["identity"] == "ops-bot"
        assert events[-1]["queue"] == "jobs"

    def test_health_reports_identity(self, rbac_server) -> None:
        port, _ = rbac_server
        status, payload = _http(port, "GET", "/healthz", token="jobs-ops")
        assert status == 200
        assert payload["identity"] == "ops-bot"

        _status, payload = _http(port, "GET", "/healthz", token="root-tok")
        assert "identity" not in payload

        _status, payload = _http(port, "GET", "/healthz")
        assert payload == {"status": "ok"}


class TestScheduleCliAndDaemonWarning:
    def test_seed_schedules_file(
        self,
        cp: OrchestratorControlPlane,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        schedules_file = tmp_path / "schedules.json"
        schedules_file.write_text(
            json.dumps([_spec("seeded", queue="jobs")]), encoding="utf-8"
        )
        monkeypatch.setattr(cli, "serve", lambda _cfg: 0)
        monkeypatch.setattr(cli, "OrchestratorControlPlane", lambda _dsn: cp)
        assert (
            cli.main(
                [
                    "--dsn",
                    "postgresql://fake/db",
                    "--schedules-file",
                    str(schedules_file),
                    "-q",
                ]
            )
            == 0
        )
        assert [s["name"] for s in cp.list_schedules()] == ["seeded"]

    def test_seed_schedules_requires_queue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        schedules_file = tmp_path / "schedules.json"
        schedules_file.write_text(json.dumps([_spec("no-queue")]), encoding="utf-8")
        monkeypatch.setattr(cli, "serve", lambda _cfg: 0)
        assert (
            cli.main(
                [
                    "--dsn",
                    "postgresql://fake/db",
                    "--schedules-file",
                    str(schedules_file),
                    "-q",
                ]
            )
            == 4
        )

    def test_daemon_deprecation_warning_emitted_only_with_orchestrator(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from rpaforge.runner import cli as runner_cli

        schedules_file = tmp_path / "d.json"
        schedules_file.write_text(json.dumps([_spec("d1")]), encoding="utf-8")

        class _FakeDaemon:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def run(self) -> int:
                return 0

        for extra, expected in (
            (["--orchestrator", "http://127.0.0.1:8770"], True),
            ([], False),
        ):
            args = [
                "daemon",
                "--queue",
                "q",
                "--db-path",
                str(tmp_path / "q.db"),
                "--schedules",
                str(schedules_file),
                "--ndjson",
                *extra,
            ]
            if extra:
                args += ["--orchestrator-token", "tok"]
            import unittest.mock as mock

            with mock.patch.object(runner_cli, "RunnerDaemon", _FakeDaemon):
                assert runner_cli.main(args) == 0
            out = capsys.readouterr().out
            assert ("deprecated for fleets" in out) is expected
