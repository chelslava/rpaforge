"""Tests for the ``rpaforge-runner serve`` HTTP control plane (issue #817)."""

from __future__ import annotations

import http.client
import io
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from rpaforge.core.secrets import get_masker, reset_masker
from rpaforge.queues.models import QueueItemStatus
from rpaforge.queues.sqlite_store import SQLiteQueueStore
from rpaforge.runner.logging import EventLogger, TeeEventLogger
from rpaforge.runner.serve import ServeApp, ServeConfig, make_handler


@pytest.fixture()
def store(tmp_path: Path) -> SQLiteQueueStore:
    """Fresh SQLite queue store in a temp directory."""
    return SQLiteQueueStore(db_path=tmp_path / "queue.db")


def _start_server(app: ServeApp) -> tuple[ThreadingHTTPServer, int]:
    """Start the control-plane server on an ephemeral port; returns (server, port)."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, httpd.server_address[1]


def _request(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    """One HTTP round-trip; returns (status, parsed JSON body)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {"Content-Type": "application/json"}
    if payload is not None:
        request_headers["Content-Length"] = str(len(payload))
    request_headers.update(headers or {})
    conn.request(method, path, body=payload, headers=request_headers)
    response = conn.getresponse()
    data = json.loads(response.read().decode("utf-8"))
    conn.close()
    return response.status, data


def _raw_request(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict]:
    """One HTTP round-trip; returns (status, response headers, parsed body)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {"Content-Type": "application/json"}
    if payload is not None:
        request_headers["Content-Length"] = str(len(payload))
    request_headers.update(headers or {})
    conn.request(method, path, body=payload, headers=request_headers)
    response = conn.getresponse()
    raw = response.read().decode("utf-8")
    conn.close()
    return response.status, dict(response.getheaders()), json.loads(raw)


class TestServeAppLogic:
    """HTTP-agnostic request logic."""

    def test_trigger_requires_token(self, store: SQLiteQueueStore) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token=None), store=store)
        status, payload = app.trigger({"diagram_path": "a.process"})
        assert status == 403
        assert "RPAFORGE_SERVE_TOKEN" in payload["error"]

    def test_trigger_rejects_wrong_token(self, store: SQLiteQueueStore) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token="secret"), store=store)
        status, _ = app.trigger({"diagram_path": "a.process"}, "Bearer wrong")
        assert status == 401
        status, _ = app.trigger({"diagram_path": "a.process"}, token_header="wrong")
        assert status == 401

    def test_trigger_accepts_bearer_and_header_token(
        self, store: SQLiteQueueStore
    ) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token="secret"), store=store)
        for auth_kwargs in (
            {"authorization_header": "Bearer secret"},
            {"token_header": "secret"},
        ):
            status, payload = app.trigger({"diagram_path": "a.process"}, **auth_kwargs)
            assert status == 202
            assert payload["status"] == "queued"
        assert store.get_queue_stats("q")[QueueItemStatus.NEW.value] == 2

    def test_trigger_enqueues_daemon_payload_convention(
        self, store: SQLiteQueueStore
    ) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token="t"), store=store)
        status, payload = app.trigger(
            {
                "diagram_path": "invoice.process",
                "variables": {"env": "prod"},
                "reference": "INV-1",
                "priority": "High",
            },
            "Bearer t",
        )
        assert status == 202
        item = store.get_next_item("q", timeout_seconds=0.0)
        assert item is not None
        assert item.id == payload["item_id"]
        assert item.payload == {
            "diagram_path": "invoice.process",
            "variables": {"env": "prod"},
        }
        assert item.reference == "INV-1"

    def test_trigger_validates_body(self, store: SQLiteQueueStore) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token="t"), store=store)
        assert app.trigger({}, "Bearer t")[0] == 400
        assert app.trigger({"diagram_path": "  "}, "Bearer t")[0] == 400
        assert (
            app.trigger({"diagram_path": "a", "variables": [1]}, "Bearer t")[0] == 400
        )
        assert (
            app.trigger({"diagram_path": "a", "priority": "Urgent"}, "Bearer t")[0]
            == 400
        )
        assert app.trigger({"diagram_path": "a", "reference": 5}, "Bearer t")[0] == 400

    def test_metrics_reports_queue_stats(self, store: SQLiteQueueStore) -> None:
        store.add_item("q", {"diagram_path": "a.process"})
        app = ServeApp(ServeConfig(queue_name="q"), store=store)
        payload = app.metrics_payload()
        assert payload["queue"] == "q"
        assert payload["stats"][QueueItemStatus.NEW.value] == 1


class TestServeHTTP:
    """End-to-end HTTP behaviour over a real loopback socket."""

    @pytest.fixture()
    def server(self, store: SQLiteQueueStore):
        app = ServeApp(
            ServeConfig(queue_name="jobs", token="tok", ndjson=False), store=store
        )
        httpd, port = _start_server(app)
        yield port
        httpd.shutdown()
        httpd.server_close()

    def test_healthz(self, server: int) -> None:
        # Anonymous LB probes get the shrunk payload (issue #908); queue
        # metadata requires auth.
        status, payload = _request(server, "GET", "/healthz")
        assert status == 200
        assert payload == {"status": "ok"}
        status, payload = _request(
            server, "GET", "/healthz", headers={"Authorization": "Bearer tok"}
        )
        assert status == 200
        assert payload["status"] == "ok"
        assert payload["queue"] == "jobs"
        assert isinstance(payload["uptime_sec"], (int, float))

    def test_metrics(self, server: int) -> None:
        status, payload = _request(server, "GET", "/metrics")
        assert status == 200
        assert "auth required" in payload["stats"]
        status, payload = _request(
            server, "GET", "/metrics", headers={"Authorization": "Bearer tok"}
        )
        assert status == 200
        assert QueueItemStatus.NEW.value in payload["stats"]

    def test_cors_deny_by_default(self, server: int) -> None:
        status, headers, _ = _raw_request(server, "GET", "/healthz")
        assert status == 200
        assert headers.get("Vary") == "Origin"
        assert "Access-Control-Allow-Origin" not in headers
        status, headers, body = _raw_request(server, "OPTIONS", "/trigger")
        assert status == 405
        assert headers.get("Vary") == "Origin"
        assert "not allowed" in body["error"]

    def test_trigger_round_trip(self, server: int) -> None:
        status, payload = _request(
            server,
            "POST",
            "/trigger",
            {"diagram_path": "x.process"},
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 202
        assert payload["queue"] == "jobs"

    def test_unknown_path_404(self, server: int) -> None:
        # Fail-closed (issue #857): unknown paths are gated by auth first —
        # without a token they answer 401 instead of revealing existence.
        assert _request(server, "GET", "/nope")[0] == 401
        assert _request(server, "POST", "/nope", {"a": 1})[0] == 401
        auth = {"Authorization": "Bearer tok"}
        assert _request(server, "GET", "/nope", headers=auth)[0] == 404
        assert _request(server, "POST", "/nope", {"a": 1}, headers=auth)[0] == 404

    def test_wrong_method_405(self, server: int) -> None:
        auth = {"Authorization": "Bearer tok"}
        assert _request(server, "PUT", "/trigger", {"a": 1})[0] == 401
        assert _request(server, "PUT", "/trigger", {"a": 1}, headers=auth)[0] == 404
        # DELETE is routed (schedules, issue #876): unknown targets are 404,
        # unauthenticated requests hit the auth gate first.
        assert _request(server, "DELETE", "/healthz")[0] == 401
        assert _request(server, "DELETE", "/healthz", headers=auth)[0] == 404
        assert _request(server, "PATCH", "/healthz")[0] == 405

    def test_invalid_json_400(self, server: int) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
        body = b"{not json"
        conn.request(
            "POST",
            "/trigger",
            body=body,
            headers={"Content-Length": str(len(body))},
        )
        response = conn.getresponse()
        assert response.status == 400
        conn.close()

    def test_oversized_body_413(self, server: int) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request(
            "POST",
            "/trigger",
            headers={
                "Content-Length": str(2_000_000),
                "Authorization": "Bearer tok",
            },
        )
        response = conn.getresponse()
        assert response.status == 413
        conn.close()

    def test_trigger_without_token_configured_403(
        self, store: SQLiteQueueStore
    ) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token=None), store=store)
        httpd, port = _start_server(app)
        try:
            status, payload = _request(port, "POST", "/trigger", {"diagram_path": "a"})
            assert status == 403
            assert "RPAFORGE_SERVE_TOKEN" in payload["error"]
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestServeCLI:
    """CLI wiring smoke checks."""

    def test_serve_subcommand_is_registered(self) -> None:
        """The serve subcommand parses and dispatches (help exits cleanly)."""
        from rpaforge.runner import cli

        with pytest.raises(SystemExit) as excinfo:
            cli.main(["serve", "--help"])
        assert excinfo.value.code == 0

    def test_build_server_binds_and_reports_disabled_trigger(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from rpaforge.runner.serve import build_server

        config = ServeConfig(queue_name="q", port=0, token=None, quiet=False)
        httpd, app = build_server(config)
        try:
            assert app.health_payload()["status"] == "ok"
            banner = capsys.readouterr().out
            assert "trigger DISABLED" in banner
            assert httpd.server_address[1] > 0
        finally:
            httpd.server_close()


class TestRunsAPI:
    """``GET /runs`` family and cooperative cancel (issue #857)."""

    @pytest.fixture()
    def app(self, store: SQLiteQueueStore, tmp_path: Path) -> ServeApp:
        return ServeApp(
            ServeConfig(queue_name="jobs", token="tok", logs_dir=tmp_path / "logs"),
            store=store,
        )

    def _seed_run(
        self,
        store: SQLiteQueueStore,
        *,
        status: str = "success",
        item_id: str | None = None,
    ) -> str:
        """One finished run in the store; returns the item id."""
        item = store.add_item("jobs", {"diagram_path": "job.process"})
        target_id = item_id or item.id
        store.record_run_started(target_id, "jobs")
        store.record_run_finished(
            target_id,
            run_id="run-123",
            diagram_path="job.process",
            status=status,
            exit_code=0 if status == "success" else 1,
            audit_path=None,
            error_message=None if status == "success" else "boom",
        )
        # Mirror the real daemon lifecycle: a finished run means the queue
        # item left New/InProgress.
        store.set_item_status(
            target_id,
            status=(
                QueueItemStatus.SUCCESSFUL
                if status == "success"
                else QueueItemStatus.FAILED
            ),
            retry=False,
        )
        return target_id

    def test_all_runs_endpoints_require_token(self, app: ServeApp) -> None:
        assert app.runs_payload(None, None)[0] == 401
        assert app.run_detail("x")[0] == 401
        assert app.run_logs_payload("x", None, False)[0] == 401
        assert app.cancel_run("x")[0] == 401
        assert app.schedules_payload()[0] == 401
        assert app.put_schedule("n", {"cron": "* * * * *"})[0] == 401

    def test_trigger_disabled_means_runs_disabled(self, tmp_path: Path) -> None:
        app = ServeApp(
            ServeConfig(queue_name="q", token=None, logs_dir=tmp_path),
            store=SQLiteQueueStore(db_path=tmp_path / "q.db"),
        )
        assert app.runs_payload(None, None)[0] == 403

    def test_list_runs(self, app: ServeApp, store: SQLiteQueueStore) -> None:
        self._seed_run(store)
        self._seed_run(store, status="failed")
        status, payload = app.runs_payload(None, None, "Bearer tok")
        assert status == 200
        assert len(payload["runs"]) == 2
        first = payload["runs"][0]
        for key in (
            "item_id",
            "run_id",
            "diagram_path",
            "status",
            "started_at",
            "finished_at",
            "exit_code",
        ):
            assert key in first
        assert {r["status"] for r in payload["runs"]} == {"success", "failed"}

    def test_list_runs_filters_status_and_validates_query(
        self, app: ServeApp, store: SQLiteQueueStore
    ) -> None:
        self._seed_run(store)
        status, payload = app.runs_payload("10", "failed", "Bearer tok")
        assert status == 200
        assert payload["runs"] == []
        assert app.runs_payload("abc", None, "Bearer tok")[0] == 400
        assert app.runs_payload("0", None, "Bearer tok")[0] == 400
        assert app.runs_payload(None, "bogus", "Bearer tok")[0] == 400

    def test_run_detail_404_unknown(self, app: ServeApp) -> None:
        assert app.run_detail("missing", "Bearer tok")[0] == 404

    def test_run_detail_includes_steps_from_audit(
        self, app: ServeApp, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        audit_path = tmp_path / "audit.json"
        audit_path.write_text(
            json.dumps(
                {
                    "run_id": "run-123",
                    "steps": [
                        {
                            "activity": "Log",
                            "duration_ms": 12,
                            "status": "success",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        item_id = self._seed_run(store)
        store.record_run_finished(
            item_id,
            run_id="run-123",
            diagram_path="job.process",
            status="success",
            exit_code=0,
            audit_path=str(audit_path),
        )
        status, payload = app.run_detail(item_id, "Bearer tok")
        assert status == 200
        assert payload["steps"][0]["activity"] == "Log"

    def test_logs_tail(self, app: ServeApp, store: SQLiteQueueStore) -> None:
        item_id = self._seed_run(store)
        log_dir = app.config.resolved_logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"{item_id}.ndjson"
        log_file.write_text(
            "\n".join(f'{{"event": "e{i}"}}' for i in range(5)) + "\n",
            encoding="utf-8",
        )
        status, payload = app.run_logs_payload(item_id, "3", False, "Bearer tok")
        assert status == 200
        assert len(payload["lines"]) == 3
        assert json.loads(payload["lines"][-1])["event"] == "e4"
        assert app.run_logs_payload(item_id, "bad", False, "Bearer tok")[0] == 400
        assert app.run_logs_payload(item_id, "99999", False, "Bearer tok")[0] == 400
        assert app.run_logs_payload("missing", None, False, "Bearer tok")[0] == 404
        (log_dir / "no-log.ndjson").touch()
        assert app.run_logs_payload("no-log", None, False, "Bearer tok")[0] == 404

    def test_logs_tail_serves_masked_lines(
        self, app: ServeApp, store: SQLiteQueueStore
    ) -> None:
        item_id = self._seed_run(store)
        log_dir = app.config.resolved_logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        inner = EventLogger(stream=io.StringIO())
        tee = TeeEventLogger(inner, log_dir / f"{item_id}.ndjson")
        get_masker().register_secret("s3cr3t-value-42")
        tee.emit("activity_finished", activity="HTTP", error="401 echo s3cr3t-value-42")
        reset_masker()
        status, payload = app.run_logs_payload(item_id, "10", False, "Bearer tok")
        assert status == 200
        joined = "\n".join(payload["lines"])
        assert "s3cr3t-value-42" not in joined
        assert "[REDACTED]" in joined

    def test_cancel_queued_item(self, app: ServeApp, store: SQLiteQueueStore) -> None:
        item = store.add_item("jobs", {"diagram_path": "a.process"})
        status, payload = app.cancel_run(item.id, "Bearer tok")
        assert status == 200
        assert payload["stage"] == "before_pickup"
        assert store.get_item(item.id).status == QueueItemStatus.CANCELLED

    def test_cancel_running_item_requests_cooperative_cancel(
        self, app: ServeApp, store: SQLiteQueueStore
    ) -> None:
        item = store.add_item("jobs", {"diagram_path": "a.process"})
        store.get_next_item("jobs", timeout_seconds=0.0)  # -> InProgress
        status, payload = app.cancel_run(item.id, "Bearer tok")
        assert status == 202
        assert payload["stage"] == "cooperative"
        assert store.get_cancel_requests("jobs") == [item.id]
        assert store.get_item(item.id).status == QueueItemStatus.IN_PROGRESS

    def test_cancel_finished_item_conflicts(
        self, app: ServeApp, store: SQLiteQueueStore
    ) -> None:
        item_id = self._seed_run(store)
        assert app.cancel_run(item_id, "Bearer tok")[0] == 409
        assert app.cancel_run("missing", "Bearer tok")[0] == 404


class TestSchedulesAPI:
    """``GET /schedules`` and ``PUT /schedules/{name}`` (issue #857)."""

    def test_schedules_require_flag(self, store: SQLiteQueueStore) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token="t"), store=store)
        assert app.schedules_payload("Bearer t")[0] == 501
        assert app.put_schedule("n", {"cron": "* * * * *"}, "Bearer t")[0] == 501

    @pytest.fixture()
    def app(self, store: SQLiteQueueStore, tmp_path: Path) -> ServeApp:
        return ServeApp(
            ServeConfig(
                queue_name="q",
                token="tok",
                schedules_path=tmp_path / "schedules.json",
            ),
            store=store,
        )

    def test_empty_list_before_any_upsert(self, app: ServeApp) -> None:
        status, payload = app.schedules_payload("Bearer tok")
        assert status == 200
        assert payload["schedules"] == []

    def test_upsert_creates_and_replaces(self, app: ServeApp) -> None:
        status, payload = app.put_schedule(
            "invoices",
            {
                "cron": "30 9 * * 1-5",
                "diagram_path": "p.process",
                "priority": "High",
            },
            "Bearer tok",
        )
        assert status == 200
        assert payload["schedule"]["name"] == "invoices"
        assert payload["schedule"]["cron"] == "30 9 * * 1-5"

        status, payload = app.put_schedule(
            "invoices",
            {"cron": "0 10 * * *", "diagram_path": "p2.process"},
            "Bearer tok",
        )
        assert status == 200
        status, payload = app.schedules_payload("Bearer tok")
        names = [s["name"] for s in payload["schedules"]]
        assert names == ["invoices"]
        assert payload["schedules"][0]["cron"] == "0 10 * * *"

    def test_upsert_keeps_other_schedules(self, app: ServeApp) -> None:
        app.put_schedule(
            "a", {"cron": "* * * * *", "diagram_path": "a.process"}, "Bearer tok"
        )
        app.put_schedule(
            "b", {"cron": "0 0 * * *", "diagram_path": "b.process"}, "Bearer tok"
        )
        status, payload = app.schedules_payload("Bearer tok")
        assert sorted(s["name"] for s in payload["schedules"]) == ["a", "b"]

    def test_upsert_validates_payload(self, app: ServeApp) -> None:
        assert (
            app.put_schedule("bad", {"diagram_path": "a.process"}, "Bearer tok")[0]
            == 400
        )
        assert (
            app.put_schedule(
                "bad", {"cron": "nonsense", "diagram_path": "a"}, "Bearer tok"
            )[0]
            == 400
        )
        assert app.put_schedule("bad", "not-a-dict", "Bearer tok")[0] == 400

    def test_put_name_mismatch_rejected(self, app: ServeApp) -> None:
        status, payload = app.put_schedule(
            "path-name",
            {
                "name": "body-name",
                "cron": "* * * * *",
                "diagram_path": "a.process",
            },
            "Bearer tok",
        )
        assert status == 400
        assert "does not match" in payload["error"]

    def test_delete_requires_flag(self, store: SQLiteQueueStore) -> None:
        app = ServeApp(ServeConfig(queue_name="q", token="t"), store=store)
        assert app.delete_schedule("n", "Bearer t")[0] == 501

    def test_delete_requires_auth(self, app: ServeApp) -> None:
        assert app.delete_schedule("n")[0] == 401

    def test_delete_removes_only_target_schedule(self, app: ServeApp) -> None:
        app.put_schedule(
            "a", {"cron": "* * * * *", "diagram_path": "a.process"}, "Bearer tok"
        )
        app.put_schedule(
            "b", {"cron": "0 0 * * *", "diagram_path": "b.process"}, "Bearer tok"
        )
        status, payload = app.delete_schedule("a", "Bearer tok")
        assert status == 200
        assert payload["status"] == "deleted"
        status, payload = app.schedules_payload("Bearer tok")
        assert [s["name"] for s in payload["schedules"]] == ["b"]

    def test_delete_unknown_schedule_404(self, app: ServeApp) -> None:
        status, payload = app.delete_schedule("ghost", "Bearer tok")
        assert status == 404
        assert "not found" in payload["error"]


class TestQueueItemsAPI:
    """``GET /queues/{name}/items`` + dead-letter requeue (issue #877)."""

    @pytest.fixture()
    def app(self, store: SQLiteQueueStore) -> ServeApp:
        return ServeApp(ServeConfig(queue_name="jobs", token="tok"), store=store)

    @pytest.fixture()
    def server(self, store: SQLiteQueueStore, tmp_path: Path):
        app = ServeApp(
            ServeConfig(queue_name="jobs", token="tok", logs_dir=tmp_path / "logs"),
            store=store,
        )
        httpd, port = _start_server(app)
        yield port
        httpd.shutdown()
        httpd.server_close()

    def test_endpoints_require_auth(self, app: ServeApp) -> None:
        assert app.queue_items_payload("jobs")[0] == 401
        assert app.requeue_item("jobs", "x")[0] == 401
        assert app.requeue_dead_letter_bulk("jobs")[0] == 401

    def test_items_list_and_status_filter(
        self, app: ServeApp, store: SQLiteQueueStore
    ) -> None:
        dead = store.add_item("jobs", {"diagram_path": "a.process"})
        store.add_item("jobs", {"diagram_path": "b.process"})
        store.set_item_status(dead.id, "DeadLetter", error_message="boom", retry=False)

        status, payload = app.queue_items_payload(
            "jobs", authorization_header="Bearer tok"
        )
        assert status == 200
        assert len(payload["items"]) == 2
        assert payload["queue"] == "jobs"

        status, payload = app.queue_items_payload(
            "jobs", status="DeadLetter", authorization_header="Bearer tok"
        )
        assert status == 200
        assert [i["id"] for i in payload["items"]] == [dead.id]
        assert payload["items"][0]["error_message"] == "boom"

    def test_items_validate_limit(self, app: ServeApp) -> None:
        assert (
            app.queue_items_payload(
                "jobs", authorization_header="Bearer tok", limit="nope"
            )[0]
            == 400
        )

    def test_requeue_single_item(self, app: ServeApp, store: SQLiteQueueStore) -> None:
        dead = store.add_item("jobs", {"diagram_path": "a.process"})
        store.set_item_status(dead.id, "DeadLetter", retry=False)

        status, payload = app.requeue_item("jobs", dead.id, "Bearer tok")
        assert status == 200
        assert payload == {"status": "requeued", "requeued": 1}
        assert store.get_item(dead.id).status.value == "New"

        status, payload = app.requeue_item("jobs", dead.id, "Bearer tok")
        assert status == 404
        assert "not found" in payload["error"]

    def test_requeue_bulk(self, app: ServeApp, store: SQLiteQueueStore) -> None:
        first = store.add_item("jobs", {"diagram_path": "a.process"})
        second = store.add_item("jobs", {"diagram_path": "b.process"})
        store.set_item_status(first.id, "DeadLetter", retry=False)
        store.set_item_status(second.id, "DeadLetter", retry=False)

        status, payload = app.requeue_dead_letter_bulk("jobs", "Bearer tok")
        assert status == 200
        assert payload["requeued"] == 2
        assert store.get_item(first.id).status.value == "New"
        assert store.get_queue_stats("jobs")["New"] == 2

    def test_requeue_unknown_item_404(self, app: ServeApp) -> None:
        status, payload = app.requeue_item("jobs", "ghost", "Bearer tok")
        assert status == 404
        assert "not found" in payload["error"]

    def test_requeue_flow_over_http(self, server: int, store: SQLiteQueueStore) -> None:
        item = store.add_item("jobs", {"diagram_path": "a.process"})
        store.set_item_status(item.id, "DeadLetter", retry=False)

        status, payload = _request(
            server,
            "GET",
            "/queues/jobs/items?status=DeadLetter",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert [i["id"] for i in payload["items"]] == [item.id]

        status, payload = _request(
            server,
            "POST",
            f"/queues/jobs/items/{item.id}/requeue",
            {},
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert payload["requeued"] == 1

        status, payload = _request(
            server,
            "GET",
            "/queues/jobs/items?status=DeadLetter",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert payload["items"] == []

    def test_queues_unauthorized_over_http(self, server: int) -> None:
        assert _request(server, "GET", "/queues/jobs/items")[0] == 401
        assert _request(server, "POST", "/queues/jobs/requeue", {})[0] == 401


class TestRunsAPIHTTP:
    """End-to-end v2 endpoints over a real loopback socket."""

    @pytest.fixture()
    def server(self, store: SQLiteQueueStore, tmp_path: Path):
        app = ServeApp(
            ServeConfig(
                queue_name="jobs",
                token="tok",
                logs_dir=tmp_path / "logs",
                schedules_path=tmp_path / "schedules.json",
            ),
            store=store,
        )
        httpd, port = _start_server(app)
        yield port
        httpd.shutdown()
        httpd.server_close()

    def test_runs_unauthorized_then_authorized(self, server: int) -> None:
        assert _request(server, "GET", "/runs")[0] == 401
        status, payload = _request(
            server, "GET", "/runs", headers={"Authorization": "Bearer tok"}
        )
        assert status == 200
        assert payload["runs"] == []

    def test_cancel_flow_over_http(self, server: int, store: SQLiteQueueStore) -> None:
        item = store.add_item("jobs", {"diagram_path": "a.process"})
        status, payload = _request(
            server,
            "POST",
            f"/runs/{item.id}/cancel",
            {},
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert payload["stage"] == "before_pickup"

    def test_schedules_round_trip_over_http(self, server: int) -> None:
        status, payload = _request(
            server,
            "PUT",
            "/schedules/nightly",
            {"cron": "0 2 * * *", "diagram_path": "n.process"},
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert payload["schedule"]["cron"] == "0 2 * * *"
        status, payload = _request(
            server,
            "GET",
            "/schedules",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert [s["name"] for s in payload["schedules"]] == ["nightly"]

    def test_delete_round_trip_over_http(self, server: int) -> None:
        status, _ = _request(
            server,
            "PUT",
            "/schedules/temp",
            {"cron": "0 3 * * *", "diagram_path": "t.process"},
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        status, payload = _request(
            server,
            "DELETE",
            "/schedules/temp",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert payload["status"] == "deleted"
        status, payload = _request(
            server,
            "GET",
            "/schedules",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 200
        assert payload["schedules"] == []
        status, payload = _request(
            server,
            "DELETE",
            "/schedules/temp",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 404

    def test_delete_unauthorized_over_http(self, server: int) -> None:
        assert _request(server, "DELETE", "/schedules/x")[0] == 401

    def test_unknown_run_path_404(self, server: int) -> None:
        status, _ = _request(
            server,
            "GET",
            "/runs/x/bogus",
            headers={"Authorization": "Bearer tok"},
        )
        assert status == 404


class TestDiagnoseAPI:
    """Batch AI diagnosis op for dead-letter items (issue #906)."""

    VALID_DIAGNOSIS = json.dumps(
        {
            "root_cause": "selector stale",
            "confidence": "high",
            "explanation": "element moved",
            "proposals": [
                {
                    "type": "selector_update",
                    "node_id": "n1",
                    "new_selector": "#new",
                }
            ],
        }
    )

    def _dead_letter_item(
        self,
        store: SQLiteQueueStore,
        tmp_path: Path,
        *,
        queue: str = "jobs",
    ) -> str:
        """One DeadLetter item with run record + audit + log artifacts."""
        from tests.test_diagnosis import _seed_run_artifacts

        audit_path, logs_path = _seed_run_artifacts(tmp_path)
        diagram_path = tmp_path / "diagram.json"
        diagram_path.write_text(
            json.dumps({"nodes": [{"id": "n1", "data": {}}, {"id": "n2", "data": {}}]}),
            encoding="utf-8",
        )
        item = store.add_item(queue, {"diagram_path": str(diagram_path)})
        store.record_run_started(item.id, queue)
        store.record_run_finished(
            item.id,
            run_id="run-123",
            diagram_path=str(diagram_path),
            status="failed",
            exit_code=1,
            audit_path=str(audit_path),
            error_message="boom",
        )
        # logs_dir mirrors the seeded NDJSON name (item id).
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir(exist_ok=True)
        (logs_dir / f"{item.id}.ndjson").write_bytes(logs_path.read_bytes())
        store.set_item_status(item.id, QueueItemStatus.FAILED, retry=False)
        return item.id

    def _app(self, store: SQLiteQueueStore, tmp_path: Path, **kwargs: object):
        from tests.test_diagnosis import _ScriptedClient

        defaults: dict = {
            "queue_name": "jobs",
            "token": "tok",
            "logs_dir": tmp_path / "logs",
            "diagnosis_client_factory": lambda: _ScriptedClient([self.VALID_DIAGNOSIS]),
        }
        defaults.update(kwargs)
        return ServeApp(ServeConfig(**defaults), store=store)

    def test_diagnose_writes_artifact_and_returns_diagnosis(
        self, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        item_id = self._dead_letter_item(store, tmp_path)
        app = self._app(store, tmp_path)
        status, payload = app.diagnose_item("jobs", item_id, token_header="tok")
        assert status == 200
        assert payload["status"] == "diagnosed"
        assert payload["diagnosis"]["root_cause"] == "selector stale"
        assert Path(payload["artifact"]).is_file()

        get_status, get_payload = app.item_diagnosis(
            "jobs", item_id, token_header="tok"
        )
        assert get_status == 200
        assert get_payload["diagnosis"]["proposals"][0]["type"] == "selector_update"

    def test_diagnose_rejects_non_dead_letter(
        self, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        item = store.add_item("jobs", {})
        app = self._app(store, tmp_path)
        status, payload = app.diagnose_item("jobs", item.id, token_header="tok")
        assert status == 409
        assert "DeadLetter" in payload["error"]

    def test_diagnose_unknown_item_404(
        self, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        app = self._app(store, tmp_path)
        status, payload = app.diagnose_item("jobs", "ghost", token_header="tok")
        assert status == 404

    def test_diagnose_llm_failure_is_502(
        self, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        from tests.test_diagnosis import _ScriptedClient

        item_id = self._dead_letter_item(store, tmp_path)
        app = self._app(
            store,
            tmp_path,
            diagnosis_client_factory=lambda: _ScriptedClient(["bad", "worse"]),
        )
        status, payload = app.diagnose_item("jobs", item_id, token_header="tok")
        assert status == 502
        assert "diagnosis failed" in payload["error"]

    def test_diagnose_requires_admin_scope(
        self, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        item_id = self._dead_letter_item(store, tmp_path)
        token_file = tmp_path / "tokens.txt"
        token_file.write_text("readtok:read\n", encoding="utf-8")
        app = self._app(store, tmp_path, token=None, token_file=token_file)
        status, _ = app.diagnose_item("jobs", item_id, token_header="readtok")
        assert status == 403
        status, payload = app.item_diagnosis("jobs", item_id, token_header="readtok")
        assert status == 404  # read scope passes; artifact not written yet

    def test_diagnose_routing_end_to_end(
        self, store: SQLiteQueueStore, tmp_path: Path
    ) -> None:
        item_id = self._dead_letter_item(store, tmp_path)
        app = self._app(store, tmp_path)
        httpd, port = _start_server(app)
        try:
            status, payload = _request(
                port,
                "POST",
                f"/queues/jobs/items/{item_id}/diagnose",
                headers={"X-Auth-Token": "tok"},
            )
            assert status == 200
            assert payload["diagnosis"]["confidence"] == "high"

            status, payload = _request(
                port,
                "GET",
                f"/queues/jobs/items/{item_id}/diagnosis",
                headers={"X-Auth-Token": "tok"},
            )
            assert status == 200
            assert payload["item_id"] == item_id

            status, payload = _request(
                port, "GET", "/queues/jobs/items/ghost/diagnosis"
            )
            assert status in (401, 403)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestRbacQueueGrants:
    """Per-queue grant enforcement on the queue operation surface (#926)."""

    @pytest.fixture()
    def app(self, tmp_path: Path) -> tuple[ServeApp, SQLiteQueueStore]:
        token_file = tmp_path / "tokens.txt"
        token_file.write_text(
            "root-key\n"
            "jobs-ops:ops-bot:admin:jobs\n"
            "night-ops:night-bot:trigger:nightly\n"
            "jobs-reader:studio-1:read:jobs\n",
            encoding="utf-8",
        )
        store = SQLiteQueueStore(db_path=tmp_path / "queue.db")
        config = ServeConfig(queue_name="jobs", token_file=token_file, token=None)
        return ServeApp(config, store=store), store

    def test_admin_unaffected_by_grants(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, _ = serve_app.trigger({"diagram_path": "x.process"}, "Bearer root-key")
        assert status == 202

    def test_jobs_admin_passes_own_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, _ = serve_app.trigger({"diagram_path": "x.process"}, "Bearer jobs-ops")
        assert status == 202

    def test_trigger_denied_when_serve_queue_not_granted(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, payload = serve_app.trigger(
            {"diagram_path": "x.process"}, "Bearer night-ops"
        )
        assert status == 403
        assert "jobs" in payload["error"]
        assert "night-bot" in payload["error"]

    def test_list_items_denied_in_ungranted_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, payload = serve_app.queue_items_payload(
            "billing", authorization_header="Bearer jobs-reader"
        )
        assert status == 403
        assert "billing" in payload["error"]

    def test_list_items_allowed_in_granted_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, _ = serve_app.queue_items_payload(
            "jobs", authorization_header="Bearer jobs-reader"
        )
        assert status == 200

    def test_requeue_denied_in_ungranted_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, payload = serve_app.requeue_item("billing", "x", "Bearer jobs-ops")
        assert status == 403
        assert "billing" in payload["error"]

    def test_requeue_allowed_in_granted_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, store = app
        dead = store.add_item("jobs", {"diagram_path": "x.process"})
        store.set_item_status(dead.id, "DeadLetter", retry=False)
        status, payload = serve_app.requeue_item("jobs", dead.id, "Bearer jobs-ops")
        assert status == 200
        assert payload["requeued"] == 1

    def test_diagnose_denied_in_ungranted_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, payload = serve_app.diagnose_item("billing", "x", "Bearer jobs-ops")
        assert status == 403
        assert "billing" in payload["error"]

    def test_diagnosis_read_denied_in_ungranted_queue(
        self, app: tuple[ServeApp, SQLiteQueueStore]
    ) -> None:
        serve_app, _store = app
        status, payload = serve_app.item_diagnosis("billing", "x", "Bearer jobs-reader")
        assert status == 403
        assert "billing" in payload["error"]


class TestRbacAuditIdentity:
    """Identity surfaces in NDJSON security-audit events (issue #926)."""

    def _app_with_events(
        self,
        tmp_path: Path,
        stream: io.StringIO,
        tokens: str,
        **kwargs: object,
    ) -> tuple[ServeApp, SQLiteQueueStore]:
        token_file = tmp_path / "tokens.txt"
        token_file.write_text(tokens, encoding="utf-8")
        store = SQLiteQueueStore(db_path=tmp_path / "queue.db")
        config = ServeConfig(
            queue_name="jobs",
            token_file=token_file,
            token=None,
            ndjson=True,
            event_logger=EventLogger(stream=stream, ndjson=True),
            **kwargs,
        )
        return ServeApp(config, store=store), store

    @staticmethod
    def _events(stream: io.StringIO) -> list[dict]:
        return [
            json.loads(line) for line in stream.getvalue().splitlines() if line.strip()
        ]

    def test_trigger_event_carries_identity(self, tmp_path: Path) -> None:
        stream = io.StringIO()
        app, _store = self._app_with_events(
            tmp_path, stream, "ci-key:ci-bot:trigger:jobs\n"
        )
        status, _ = app.trigger({"diagram_path": "x.process"}, "Bearer ci-key")
        assert status == 202
        events = self._events(stream)
        assert events[-1]["event"] == "trigger_enqueued"
        assert events[-1]["identity"] == "ci-bot"

    def test_legacy_token_records_null_identity(self, tmp_path: Path) -> None:
        stream = io.StringIO()
        app, _store = self._app_with_events(tmp_path, stream, "root-key\n")
        status, _ = app.trigger({"diagram_path": "x.process"}, "Bearer root-key")
        assert status == 202
        events = self._events(stream)
        assert events[-1]["event"] == "trigger_enqueued"
        assert events[-1]["identity"] is None

    def test_cancel_event_carries_identity(self, tmp_path: Path) -> None:
        stream = io.StringIO()
        app, store = self._app_with_events(
            tmp_path, stream, "jobs-ops:ops-bot:admin:jobs\n"
        )
        item = store.add_item("jobs", {"diagram_path": "x.process"})
        status, _ = app.cancel_run(item.id, "Bearer jobs-ops")
        assert status == 200
        events = self._events(stream)
        assert events[-1]["event"] == "run_cancel_requested"
        assert events[-1]["identity"] == "ops-bot"
        assert events[-1]["queue"] == "jobs"
        assert events[-1]["stage"] == "before_pickup"

    def test_requeue_event_carries_identity(self, tmp_path: Path) -> None:
        stream = io.StringIO()
        app, store = self._app_with_events(
            tmp_path, stream, "jobs-ops:ops-bot:admin:jobs\n"
        )
        dead = store.add_item("jobs", {"diagram_path": "x.process"})
        store.set_item_status(dead.id, "DeadLetter", retry=False)
        status, _ = app.requeue_item("jobs", dead.id, "Bearer jobs-ops")
        assert status == 200
        events = self._events(stream)
        assert events[-1]["event"] == "dead_letter_requeued"
        assert events[-1]["identity"] == "ops-bot"
        assert events[-1]["queue"] == "jobs"

    def test_diagnose_event_carries_identity(self, tmp_path: Path) -> None:
        from tests.test_diagnosis import _ScriptedClient

        stream = io.StringIO()
        app, store = self._app_with_events(
            tmp_path,
            stream,
            "jobs-ops:ops-bot:admin:jobs\n",
            diagnosis_client_factory=lambda: _ScriptedClient(
                [TestDiagnoseAPI.VALID_DIAGNOSIS]
            ),
        )
        item_id = TestDiagnoseAPI()._dead_letter_item(store, tmp_path)
        status, _ = app.diagnose_item("jobs", item_id, "Bearer jobs-ops")
        assert status == 200
        events = self._events(stream)
        diagnosed = [e for e in events if e["event"] == "item_diagnosed"]
        assert diagnosed[-1]["identity"] == "ops-bot"
        assert diagnosed[-1]["queue"] == "jobs"

    def test_health_payload_reports_identity(self, tmp_path: Path) -> None:
        token_file = tmp_path / "tokens.txt"
        token_file.write_text(
            "viewer:studio-1:read:jobs\nlegacy:read\n", encoding="utf-8"
        )
        app = ServeApp(
            ServeConfig(queue_name="jobs", token_file=token_file, token=None),
            store=SQLiteQueueStore(db_path=tmp_path / "queue.db"),
        )
        httpd, port = _start_server(app)
        try:
            status, payload = _request(
                port,
                "GET",
                "/healthz",
                headers={"Authorization": "Bearer viewer"},
            )
            assert status == 200
            assert payload["identity"] == "studio-1"
            _status, payload = _request(
                port,
                "GET",
                "/healthz",
                headers={"Authorization": "Bearer legacy"},
            )
            assert "identity" not in payload
            _status, payload = _request(port, "GET", "/healthz")
            assert payload == {"status": "ok"}
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestGrantDenialsSkipRateLimit:
    """403-by-grant never consumes the per-IP auth-failure budget (#926)."""

    def test_grant_403_storm_leaves_limiter_full(self, tmp_path: Path) -> None:
        token_file = tmp_path / "tokens.txt"
        token_file.write_text("limited:ops-bot:admin:jobs\n", encoding="utf-8")
        app = ServeApp(
            ServeConfig(
                queue_name="jobs",
                token_file=token_file,
                token=None,
                auth_max_failures=2,
                auth_refill_per_minute=1.0,
            ),
            store=SQLiteQueueStore(db_path=tmp_path / "queue.db"),
        )
        httpd, port = _start_server(app)
        try:
            # Repeated grant denials: valid token, ungranted queue.
            for _ in range(5):
                status, payload = _request(
                    port,
                    "GET",
                    "/queues/billing/items",
                    headers={"Authorization": "Bearer limited"},
                )
                assert status == 403
                assert "billing" in payload["error"]
            # The failure bucket is untouched: two honest 401s get through...
            for _ in range(2):
                status, _ = _request(
                    port,
                    "GET",
                    "/runs",
                    headers={"Authorization": "Bearer wrong"},
                )
                assert status == 401
            # ...and only the third bad-token attempt trips the limiter.
            status, _ = _request(
                port,
                "GET",
                "/runs",
                headers={"Authorization": "Bearer wrong"},
            )
            assert status == 429
        finally:
            httpd.shutdown()
            httpd.server_close()
