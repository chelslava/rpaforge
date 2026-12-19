"""Tests for the ``rpaforge-orchestrator`` CLI (issue #923)."""

from __future__ import annotations

import pytest

from rpaforge.cli.run import RunExitCode
from rpaforge_orchestrator import cli
from rpaforge_orchestrator.app import OrchestratorConfig


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RPAFORGE_ORCHESTRATOR_DSN", raising=False)
    monkeypatch.delenv("RPAFORGE_PG_DSN", raising=False)
    monkeypatch.delenv("RPAFORGE_ORCHESTRATOR_TOKEN", raising=False)


def test_missing_dsn_returns_configuration_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = cli.main(["--port", "0", "-q"])
    assert rc == int(RunExitCode.CONFIGURATION_ERROR)
    assert "--dsn" in capsys.readouterr().err


def test_invalid_token_file_returns_configuration_error(tmp_path) -> None:
    bad = tmp_path / "tokens"
    bad.write_text("tok:invalid-scope\n", encoding="utf-8")
    rc = cli.main(["--dsn", "postgresql://fake", "--token-file", str(bad), "-q"])
    assert rc == int(RunExitCode.CONFIGURATION_ERROR)


def test_non_loopback_without_tls_returns_configuration_error() -> None:
    rc = cli.main(["--dsn", "postgresql://fake", "--host", "0.0.0.0", "-q"])
    assert rc == int(RunExitCode.CONFIGURATION_ERROR)


def test_dsn_env_fallback_and_flags_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RPAFORGE_PG_DSN", "postgresql://env-host/db")
    monkeypatch.setenv("RPAFORGE_ORCHESTRATOR_TOKEN", "env-tok")
    captured: dict[str, OrchestratorConfig] = {}

    def _fake_serve(config: OrchestratorConfig) -> int:
        captured["config"] = config
        return 0

    monkeypatch.setattr(cli, "serve", _fake_serve)
    rc = cli.main(
        [
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--leader-lock-key",
            "42",
            "--leader-poll-interval",
            "0.5",
            "--require-auth-health",
            "-q",
        ]
    )
    assert rc == 0
    config = captured["config"]
    assert config.dsn == "postgresql://env-host/db"
    assert config.token == "env-tok"
    assert config.port == 0
    assert config.leader_lock_key == 42
    assert config.leader_poll_interval == 0.5
    assert config.require_auth_health is True


def test_storage_failure_returns_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rpaforge_orchestrator.store import OrchestratorStorageError

    def _boom(_config: OrchestratorConfig) -> int:
        raise OrchestratorStorageError("connection refused")

    monkeypatch.setattr(cli, "serve", _boom)
    assert cli.main(["--dsn", "postgresql://down/db", "-q"]) == int(
        RunExitCode.CONFIGURATION_ERROR
    )


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--version"])
    assert exc_info.value.code == 0
    assert "rpaforge-orchestrator" in capsys.readouterr().out
