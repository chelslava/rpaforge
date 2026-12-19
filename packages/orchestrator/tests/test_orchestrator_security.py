"""Tests for orchestrator TLS / token-file posture inherited from serve (issue #923)."""

from __future__ import annotations

import http.client
import json
import os
import ssl
import threading
from pathlib import Path

import pytest

from rpaforge.runner.serve_security import TokenConfigError
from rpaforge_orchestrator.app import (
    OrchestratorApp,
    OrchestratorConfig,
    OrchestratorSecurityError,
    build_server,
)
from rpaforge_orchestrator.leader import PgAdvisoryLeader
from rpaforge_orchestrator.store import OrchestratorControlPlane
from tests._fake_pg import FakePgDatabase

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures"
TLS_CERT = FIXTURE_DIR / "test-tls-cert.pem"
TLS_KEY = FIXTURE_DIR / "test-tls-key.pem"


@pytest.fixture()
def db() -> FakePgDatabase:
    return FakePgDatabase()


class TestTlsGate:
    def test_non_loopback_without_tls_refused(self, db: FakePgDatabase) -> None:
        config = OrchestratorConfig(
            dsn="postgresql://fake", host="0.0.0.0", token="tok"
        )
        with pytest.raises(OrchestratorSecurityError, match="non-loopback"):
            build_server(config, control_plane=OrchestratorControlPlane(db.connect()))

    def test_allow_insecure_permits_non_loopback(
        self, db: FakePgDatabase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # HTTPServer.server_bind() calls socket.getfqdn(host), which stalls
        # ~70s on macOS runners without reverse DNS for 0.0.0.0.
        monkeypatch.setattr("socket.getfqdn", lambda _host="": "localhost")
        config = OrchestratorConfig(
            host="0.0.0.0",
            port=0,
            token="tok",
            allow_insecure=True,
        )
        httpd, app = build_server(
            config,
            control_plane=OrchestratorControlPlane(db.connect()),
            leader=PgAdvisoryLeader(connect=db.connect, poll_interval=0.05),
        )
        try:
            assert httpd.server_address[1] > 0
        finally:
            app.stop()
            httpd.server_close()

    def test_cert_without_key_refused(self, db: FakePgDatabase) -> None:
        config = OrchestratorConfig(tls_certfile=TLS_CERT, token="tok")
        with pytest.raises(OrchestratorSecurityError, match="together"):
            build_server(config, control_plane=OrchestratorControlPlane(db.connect()))

    def test_tls_smoke_round_trip(self, db: FakePgDatabase) -> None:
        if not TLS_CERT.exists() or not TLS_KEY.exists():
            pytest.skip("shared core TLS fixtures not present")
        config = OrchestratorConfig(
            host="127.0.0.1",
            port=0,
            token="tok",
            tls_certfile=TLS_CERT,
            tls_keyfile=TLS_KEY,
            quiet=True,
        )
        httpd, app = build_server(
            config,
            control_plane=OrchestratorControlPlane(db.connect()),
            leader=PgAdvisoryLeader(connect=db.connect, poll_interval=0.05),
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                "127.0.0.1", httpd.server_address[1], timeout=5, context=context
            )
            conn.request(
                "GET",
                "/orchestrator/v1/status",
                headers={"Authorization": "Bearer tok"},
            )
            response = conn.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            conn.close()
            assert response.status == 200
            assert payload["control_plane"]["backend"] == "postgres"
        finally:
            app.stop()
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)


class TestTokenFile:
    def test_token_file_hot_reload(self, db: FakePgDatabase, tmp_path: Path) -> None:
        token_file = tmp_path / "tokens.txt"
        token_file.write_text("first-tok:read\n", encoding="utf-8")
        app = OrchestratorApp(
            OrchestratorConfig(token_file=token_file),
            control_plane=OrchestratorControlPlane(db.connect()),
        )
        assert app.status_payload("Bearer first-tok")[0] == 200

        token_file.write_text("second-tok:read\n", encoding="utf-8")
        os.utime(
            token_file,
            ns=(
                os.stat(token_file).st_atime_ns,
                os.stat(token_file).st_mtime_ns + 10_000_000,
            ),
        )
        assert app.status_payload("Bearer second-tok")[0] == 200
        assert app.status_payload("Bearer first-tok")[0] == 401

    def test_invalid_token_file_fails_fast(
        self, db: FakePgDatabase, tmp_path: Path
    ) -> None:
        token_file = tmp_path / "tokens.txt"
        token_file.write_text("tok:superuser\n", encoding="utf-8")
        with pytest.raises(TokenConfigError, match="unknown scope"):
            OrchestratorApp(
                OrchestratorConfig(token_file=token_file),
                control_plane=OrchestratorControlPlane(db.connect()),
            )
