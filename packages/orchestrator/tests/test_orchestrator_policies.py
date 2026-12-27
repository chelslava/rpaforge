"""Tests for named policy distribution (ADR-008 block 3, issue #927)."""

from __future__ import annotations

import contextlib
import http.client
import json
import threading
import urllib.error
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from rpaforge.core.policy import Policy, PolicyConfigError
from rpaforge.queues.models import QueueItemStatus
from rpaforge.runner.daemon import RunnerDaemon, SQLiteEmbeddedQueue
from rpaforge.runner.policy_registry import (
    PolicyRegistryClient,
    PolicyRegistryClientConfig,
    PolicyRegistryUnavailableError,
    is_policy_registry_name,
    resolve_policy_reference,
)
from rpaforge.runner.serve import ServeApp, ServeConfig
from rpaforge.runner.serve import build_server as build_serve_server
from rpaforge.runner.supervisor import ProcessSupervisor
from rpaforge_orchestrator.app import OrchestratorApp, OrchestratorConfig, make_handler
from rpaforge_orchestrator.store import OrchestratorControlPlane
from tests._fake_pg import FakePgDatabase

ADMIN_TOKEN = "adm-secret"
TRIGGER_TOKEN = "trg-secret"
READ_TOKEN = "rd-secret"

MANIFEST = {
    "network": {"egress": ["example.com"], "deny_by_default": True},
}


def _http(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json", **(extra_headers or {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    conn = http.client.HTTPConnection(
        base_url.removeprefix("http://").split(":")[0],
        int(base_url.rsplit(":", 1)[1]),
        timeout=5,
    )
    conn.request(method, path, body=payload, headers=headers)
    response = conn.getresponse()
    data = json.loads(response.read().decode("utf-8"))
    status = response.status
    conn.close()
    return status, data


@contextlib.contextmanager
def _orch_server(cp: OrchestratorControlPlane, tmp_path: Path) -> Iterator[str]:
    token_file = tmp_path / "orch-tokens.txt"
    token_file.write_text(
        f"{ADMIN_TOKEN}:alice:admin\n"
        f"{TRIGGER_TOKEN}:runner-bot:trigger\n"
        f"{READ_TOKEN}:studio-ro:read\n",
        encoding="utf-8",
    )
    app = OrchestratorApp(
        OrchestratorConfig(token_file=str(token_file), quiet=True),
        control_plane=cp,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def cp() -> OrchestratorControlPlane:
    return OrchestratorControlPlane(FakePgDatabase().connect())


def test_policy_reference_kind_detection() -> None:
    assert is_policy_registry_name("prod-strict")
    assert is_policy_registry_name("policy.v2")
    assert not is_policy_registry_name("policy.json")
    assert not is_policy_registry_name("policy.yaml")
    assert not is_policy_registry_name("./policy")
    assert not is_policy_registry_name("dir/policy")
    assert not is_policy_registry_name("C:\\policies\\strict")
    assert not is_policy_registry_name("")


def test_store_policy_crud_and_versions(cp: OrchestratorControlPlane) -> None:
    created = cp.upsert_policy(name="b", manifest=MANIFEST)
    assert created["version"] == 1
    updated = cp.upsert_policy(name="b", manifest={"process": {"allow": ["python"]}})
    assert updated["version"] == 2
    assert updated["manifest"]["process"]["allow"] == ["python"]
    cp.upsert_policy(name="a", manifest=MANIFEST)
    assert [p["name"] for p in cp.list_policies()] == ["a", "b"]
    assert cp.policy_count() == 2
    assert cp.get_policy("missing") is None
    assert cp.delete_policy("a") is True
    assert cp.delete_policy("a") is False


def test_policy_endpoints_scopes_validation_and_audit(
    cp: OrchestratorControlPlane, tmp_path: Path
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    class _Logger:
        def emit(self, event: str, **kwargs: Any) -> None:
            events.append((event, kwargs))

    token_file = tmp_path / "tokens.txt"
    token_file.write_text(
        f"{ADMIN_TOKEN}:alice:admin\n{TRIGGER_TOKEN}:runner:trigger\n{READ_TOKEN}:ro:read\n",
        encoding="utf-8",
    )
    app = OrchestratorApp(
        OrchestratorConfig(
            token_file=str(token_file), quiet=True, event_logger=_Logger()
        ),
        control_plane=cp,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert _http(base, "GET", "/orchestrator/v1/policies")[0] == 401
        status, body = _http(
            base,
            "PUT",
            "/orchestrator/v1/policies/prod-strict",
            MANIFEST,
            token=TRIGGER_TOKEN,
        )
        assert status == 403
        status, body = _http(
            base,
            "PUT",
            "/orchestrator/v1/policies/prod-strict",
            MANIFEST,
            token=ADMIN_TOKEN,
        )
        assert status == 200
        assert body["policy"]["version"] == 1
        assert body["policy"]["manifest"] == MANIFEST

        status, _ = _http(
            base,
            "GET",
            "/orchestrator/v1/policies/prod-strict",
            token=READ_TOKEN,
        )
        assert status == 403
        status, fetched = _http(
            base,
            "GET",
            "/orchestrator/v1/policies/prod-strict",
            token=TRIGGER_TOKEN,
        )
        assert status == 200
        assert fetched["manifest"] == MANIFEST
        status, listed = _http(
            base, "GET", "/orchestrator/v1/policies", token=READ_TOKEN
        )
        assert status == 200
        assert listed["total"] == 1
        assert listed["policies"][0]["name"] == "prod-strict"

        bad = {"network": {"egress": "not-a-list"}}
        try:
            Policy.from_dict(bad)
            raise AssertionError("expected PolicyConfigError")
        except PolicyConfigError as exc:
            expected_error = f"invalid policy manifest: {exc}"
        status, invalid_body = _http(
            base,
            "PUT",
            "/orchestrator/v1/policies/bad",
            bad,
            token=ADMIN_TOKEN,
        )
        assert status == 400
        assert invalid_body["error"] == expected_error

        status, posted = _http(
            base,
            "POST",
            "/orchestrator/v1/policies",
            {"name": "second", "manifest": MANIFEST},
            token=ADMIN_TOKEN,
        )
        assert status == 200
        assert posted["policy"]["name"] == "second"
        assert (
            _http(
                base,
                "POST",
                "/orchestrator/v1/policies",
                {"name": "bad name", "manifest": MANIFEST},
                token=ADMIN_TOKEN,
            )[0]
            == 400
        )
        assert (
            _http(
                base,
                "POST",
                "/orchestrator/v1/policies",
                {"name": "other", "manifest": MANIFEST},
                token=READ_TOKEN,
            )[0]
            == 403
        )
        assert (
            _http(
                base,
                "DELETE",
                "/orchestrator/v1/policies/second",
                token=TRIGGER_TOKEN,
            )[0]
            == 403
        )
        assert (
            _http(
                base,
                "DELETE",
                "/orchestrator/v1/policies/second",
                token=ADMIN_TOKEN,
            )[0]
            == 200
        )
        assert (
            _http(
                base,
                "DELETE",
                "/orchestrator/v1/policies/second",
                token=ADMIN_TOKEN,
            )[0]
            == 404
        )
        upsert_events = [
            kw for name, kw in events if name == "orchestrator_policy_upserted"
        ]
        assert upsert_events[0]["identity"] == "alice"
        assert upsert_events[0]["version"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_policy_client_cache_and_unreachable_fail_closed() -> None:
    calls: list[str] = []

    class _Response:
        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {"name": "cached", "manifest": MANIFEST, "version": 3}
            ).encode("utf-8")

    def _ok_opener(request: Any, **kwargs: Any) -> _Response:
        calls.append(request.full_url)
        return _Response()

    client = PolicyRegistryClient(
        PolicyRegistryClientConfig(url="http://orch:8770", token="t", cache_ttl=60),
        opener=_ok_opener,
    )
    first = client.get_policy("cached")
    second = client.get_policy("cached")
    assert first is second
    assert len(calls) == 1
    assert first.network is not None
    assert first.network.egress == ("example.com",)

    def _down_opener(request: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError("connection refused")

    cold_client = PolicyRegistryClient(
        PolicyRegistryClientConfig(url="http://orch:8770", token="t"),
        opener=_down_opener,
    )
    with pytest.raises(PolicyRegistryUnavailableError, match="fail closed"):
        cold_client.get_policy("cold-name")


def test_end_to_end_name_dispatch_without_local_policy_files(
    cp: OrchestratorControlPlane,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    with _orch_server(cp, tmp_path) as orch_url:
        status, _ = _http(
            orch_url,
            "PUT",
            "/orchestrator/v1/policies/prod-strict",
            MANIFEST,
            token=ADMIN_TOKEN,
        )
        assert status == 200

        queue_db = tmp_path / "queue.db"
        serve_config = ServeConfig(
            queue_name="jobs",
            db_path=queue_db,
            token="serve-secret",
            orchestrator_url=orch_url,
            orchestrator_token=TRIGGER_TOKEN,
            quiet=True,
        )
        serve_httpd, _serve_app = build_serve_server(serve_config)
        serve_thread = threading.Thread(target=serve_httpd.serve_forever, daemon=True)
        serve_thread.start()
        serve_url = f"http://127.0.0.1:{serve_httpd.server_address[1]}"
        try:
            status, policies = _http(
                serve_url, "GET", "/policies", token="serve-secret"
            )
            assert status == 200
            assert [p["name"] for p in policies["policies"]] == ["prod-strict"]
            assert "manifest" not in policies["policies"][0]

            status, queued = _http(
                serve_url,
                "POST",
                "/trigger",
                {"diagram_path": "process.forge"},
                token="serve-secret",
                extra_headers={"X-RPAForge-Policy": "prod-strict"},
            )
            assert status == 202, queued
            item_id = queued["item_id"]
        finally:
            serve_httpd.shutdown()
            serve_httpd.server_close()
            serve_thread.join(timeout=5)

        backend = SQLiteEmbeddedQueue(db_path=queue_db)
        queued_item = backend.store.get_item(item_id)
        assert queued_item is not None
        assert queued_item.payload["policy"] == MANIFEST

        captured: list[Policy | None] = []
        monkeypatch.setattr("rpaforge.runner.daemon.load_diagram", lambda _p: object())

        def _fake_execute(
            self: ProcessSupervisor,
            loaded: Any,
            values: list[str] | None = None,
            secret_envs: list[str] | None = None,
            policy: Policy | None = None,
        ) -> tuple[int, dict[str, Any]]:
            captured.append(policy)
            return 0, {"status": "pass", "run_id": "run-e2e"}

        monkeypatch.setattr(ProcessSupervisor, "execute", _fake_execute)
        daemon = RunnerDaemon(
            queue_name="jobs",
            backend=backend,
            max_tasks=1,
            poll_interval=0.05,
            logs_dir=tmp_path / "logs",
            policy_client=PolicyRegistryClient(
                PolicyRegistryClientConfig(url=orch_url, token=TRIGGER_TOKEN)
            ),
        )
        assert daemon.run() == 0
        assert len(captured) == 1
        assert captured[0] is not None
        assert captured[0].network is not None
        assert captured[0].network.egress == ("example.com",)
        finished = backend.store.get_item(item_id)
        assert finished is not None
        assert finished.status == QueueItemStatus.SUCCESSFUL


def test_daemon_name_policy_unreachable_fails_closed_without_starting_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = SQLiteEmbeddedQueue(db_path=tmp_path / "queue.db")
    queued = backend.store.add_item(
        "jobs", {"diagram_path": "p.forge", "policy": "remote-only"}
    )

    def _down_opener(request: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError("orchestrator offline")

    client = PolicyRegistryClient(
        PolicyRegistryClientConfig(url="http://127.0.0.1:9", token="trg"),
        opener=_down_opener,
    )
    executed: list[Any] = []
    monkeypatch.setattr(
        ProcessSupervisor,
        "execute",
        lambda *args, **_kwargs: executed.append(args) or (0, {}),
    )
    monkeypatch.setattr("rpaforge.runner.daemon.load_diagram", lambda _p: object())
    daemon = RunnerDaemon(
        queue_name="jobs",
        backend=backend,
        max_tasks=1,
        poll_interval=0.05,
        logs_dir=tmp_path / "logs",
        policy_client=client,
    )
    daemon.run()
    assert executed == []
    failed = backend.store.get_item(queued.id)
    assert failed is not None
    assert failed.status != QueueItemStatus.SUCCESSFUL
    assert failed.error_message is not None
    assert "cannot reach orchestrator" in failed.error_message
    assert "fail closed" in failed.error_message


def test_daemon_string_name_payload_and_inline_validation_parity(
    cp: OrchestratorControlPlane,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cp.upsert_policy(name="inline-name", manifest=MANIFEST)
    with _orch_server(cp, tmp_path) as orch_url:
        client = PolicyRegistryClient(
            PolicyRegistryClientConfig(url=orch_url, token=TRIGGER_TOKEN)
        )
        backend = SQLiteEmbeddedQueue(db_path=tmp_path / "q2.db")
        named_item = backend.store.add_item(
            "jobs", {"diagram_path": "p.forge", "policy": "inline-name"}
        )
        captured: list[Policy | None] = []
        monkeypatch.setattr("rpaforge.runner.daemon.load_diagram", lambda _p: object())

        def _capture(
            self: ProcessSupervisor,
            loaded: Any,
            values: list[str] | None = None,
            secret_envs: list[str] | None = None,
            policy: Policy | None = None,
        ) -> tuple[int, dict[str, Any]]:
            captured.append(policy)
            return 0, {"status": "pass"}

        monkeypatch.setattr(ProcessSupervisor, "execute", _capture)
        named_daemon = RunnerDaemon(
            queue_name="jobs",
            backend=backend,
            max_tasks=1,
            poll_interval=0.05,
            logs_dir=tmp_path / "logs-name",
            policy_client=client,
        )
        assert named_daemon.run() == 0
        assert captured[0] is not None and captured[0].network is not None
        named_result = backend.store.get_item(named_item.id)
        assert named_result is not None
        assert named_result.status == QueueItemStatus.SUCCESSFUL

        bad_manifest = {"filesystem": {"read": 42}}
        with pytest.raises(PolicyConfigError) as expected:
            resolve_policy_reference(bad_manifest)
        item = backend.store.add_item(
            "jobs", {"diagram_path": "p.forge", "policy": bad_manifest}
        )
        daemon = RunnerDaemon(
            queue_name="jobs",
            backend=backend,
            max_tasks=1,
            poll_interval=0.05,
            logs_dir=tmp_path / "logs2",
        )
        daemon.run()
        failed = backend.store.get_item(item.id)
        assert failed is not None
        assert failed.error_message == str(expected.value)


def test_serve_path_policy_unchanged_and_missing_orchestrator_config(
    tmp_path: Path,
) -> None:
    path = tmp_path / "local.json"
    path.write_text(json.dumps(MANIFEST), encoding="utf-8")
    app = ServeApp(ServeConfig(queue_name="q", db_path=tmp_path / "s.db", token="t"))
    assert app.policies_payload("Bearer t")[0] == 501
    status, body = app.trigger(
        {"diagram_path": "x"},
        authorization_header="Bearer t",
        policy_header="registry-name",
    )
    assert status == 503
    assert "--orchestrator" in body["error"]

    status, _ = app.trigger(
        {"diagram_path": "x"},
        authorization_header="Bearer t",
        policy_header=str(path),
    )
    assert status == 202
    queued = app.store.get_next_item("q", timeout_seconds=0.0)
    assert queued is not None
    assert queued.payload["policy"] == str(path)
