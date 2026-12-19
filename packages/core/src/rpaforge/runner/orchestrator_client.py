"""Opt-in daemon heartbeat client for the fleet orchestrator (ADR-008, issue #924).

Stdlib-only (``urllib.request``): when ``rpaforge-runner daemon`` is started
with ``--orchestrator <url>``, a background thread registers the runner via
``POST /orchestrator/v1/register`` immediately and refreshes ``last_seen``
every ``interval`` seconds.

Heartbeat delivery is observability, never a execution gate: network or auth
failures are logged as warnings and retried on the next tick, so a temporary
orchestrator outage never stops a daemon from draining its queue. Without
``--orchestrator`` none of this code runs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rpaforge.runner.logging import EventLogger

logger = logging.getLogger("rpaforge.runner.orchestrator_client")

#: Default seconds between daemon heartbeats (orchestrator default staleness
#: window is 3x this = 90s).
DEFAULT_HEARTBEAT_INTERVAL = 30.0

#: Default per-request HTTP timeout in seconds.
DEFAULT_HEARTBEAT_TIMEOUT = 5.0


class OrchestratorHeartbeatError(RuntimeError):
    """Raised when one heartbeat POST fails (HTTP, network, or bad JSON)."""


@dataclass(frozen=True)
class OrchestratorHeartbeatConfig:
    """Connection settings for the daemon -> orchestrator heartbeat."""

    url: str
    token: str | None = None
    interval: float = DEFAULT_HEARTBEAT_INTERVAL
    timeout: float = DEFAULT_HEARTBEAT_TIMEOUT
    ssl_context: ssl.SSLContext | None = None

    def __post_init__(self) -> None:
        if not self.url or not self.url.strip():
            raise ValueError("orchestrator url must be non-empty")
        if self.interval <= 0:
            raise ValueError("heartbeat interval must be positive")
        if self.timeout <= 0:
            raise ValueError("heartbeat timeout must be positive")

    @property
    def register_url(self) -> str:
        return f"{self.url.rstrip('/')}/orchestrator/v1/register"


class RunnerHeartbeat:
    """Background heartbeat loop registering one daemon with the orchestrator."""

    def __init__(
        self,
        config: OrchestratorHeartbeatConfig,
        payload_factory: Callable[[], dict[str, Any]],
        logger: EventLogger | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self._payload_factory = payload_factory
        self._logger = logger
        self._opener = opener or urllib.request.urlopen
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._heartbeats_sent = 0
        self._last_error: str | None = None

    @property
    def heartbeats_sent(self) -> int:
        with self._lock:
            return self._heartbeats_sent

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def send_once(self) -> dict[str, Any]:
        """POST one registration/heartbeat payload to the orchestrator."""
        body = json.dumps(self._payload_factory(), ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "rpaforge-runner-heartbeat/1.0",
        }
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        request = urllib.request.Request(
            self.config.register_url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with self._opener(
                request,
                timeout=self.config.timeout,
                context=self.config.ssl_context,
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            with contextlib.suppress(Exception):
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise OrchestratorHeartbeatError(
                f"HTTP {exc.code} from orchestrator: {detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise OrchestratorHeartbeatError(
                f"could not reach orchestrator: {exc}"
            ) from exc
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OrchestratorHeartbeatError(
                f"invalid JSON from orchestrator: {exc}"
            ) from exc
        with self._lock:
            self._heartbeats_sent += 1
            self._last_error = None
        return parsed if isinstance(parsed, dict) else {}

    def start(self) -> None:
        """Send the initial registration now and start periodic refreshes.

        Idempotent; the initial send is best-effort (logs a warning on
        failure and retries in the background loop).
        """
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._beat_safely()
        self._thread = threading.Thread(
            target=self._run,
            name="orchestrator-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Stop the background heartbeat loop."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _beat_safely(self) -> None:
        try:
            self.send_once()
        except Exception as exc:  # noqa: BLE001 - heartbeat never kills daemon
            message = f"{exc.__class__.__name__}: {exc}"
            with self._lock:
                self._last_error = message
            logger.warning("Orchestrator heartbeat failed: %s", message)
            if self._logger is not None:
                with contextlib.suppress(Exception):
                    self._logger.emit(
                        "log_message",
                        level="WARNING",
                        message=f"Orchestrator heartbeat failed: {message}",
                    )

    def _run(self) -> None:
        while not self._stop.wait(self.config.interval):
            self._beat_safely()
