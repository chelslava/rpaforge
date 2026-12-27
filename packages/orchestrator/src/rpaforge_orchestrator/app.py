"""HTTP control-plane skeleton for ``rpaforge-orchestrator`` (ADR-008, issue #923).

Mirrors ``rpaforge.runner.serve``'s security and HTTP posture:

- stdlib :class:`~http.server.ThreadingHTTPServer`, loopback bind by default;
- non-loopback binds refuse to start without TLS unless ``allow_insecure``
  is set explicitly;
- scoped bearer tokens (:class:`~rpaforge.runner.serve_security.TokenRegistry`)
  with ``admin`` / ``trigger`` / ``read`` and per-IP auth-failure rate limiting;
- deny-by-default CORS (``Vary: Origin``, optional ``--deny-cross-origin``);
- ``GET /healthz`` and ``GET /metrics`` open for load balancers with shrunk
  anonymous payloads, plus ``GET /orchestrator/v1/status`` behind ``read``.
"""

from __future__ import annotations

import json
import logging
import math
import ssl
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from rpaforge.core.policy import Policy, PolicyConfigError
from rpaforge.runner.logging import EventLogger
from rpaforge.runner.policy_registry import (
    policy_manifest_dict,
    validate_policy_name,
)
from rpaforge.runner.schedules import ScheduleConfigError, parse_schedule_entry
from rpaforge.runner.serve_security import (
    SCOPE_ADMIN,
    SCOPE_READ,
    SCOPE_TRIGGER,
    AuthRateLimiter,
    TokenPrincipal,
    TokenRegistry,
    queue_grant_denial,
)
from rpaforge_orchestrator._version import __version__
from rpaforge_orchestrator.leader import DEFAULT_LEADER_LOCK_KEY, PgAdvisoryLeader
from rpaforge_orchestrator.schedules import (
    DEFAULT_SCHEDULE_POLL_INTERVAL,
    OrchestratorScheduleManager,
)
from rpaforge_orchestrator.store import OrchestratorControlPlane

logger = logging.getLogger("rpaforge_orchestrator.app")

#: Hosts treated as loopback for the TLS refusal check (mirrors serve #908).
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: Default listen port (serve uses 8765).
DEFAULT_PORT = 8770

#: Maximum accepted JSON body for ``POST /orchestrator/v1/register``.
MAX_BODY_BYTES = 1_000_000

#: Default runner staleness window in seconds (3 x 30s default heartbeat).
DEFAULT_RUNNER_STALE_AFTER_SEC = 90.0


class OrchestratorSecurityError(RuntimeError):
    """Raised for insecure orchestrator configurations that must fail closed."""


@dataclass
class OrchestratorConfig:
    """Configuration for the ``rpaforge-orchestrator`` control plane."""

    dsn: str | None = None
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    token: str | None = None
    token_file: Path | str | None = None
    tls_certfile: Path | str | None = None
    tls_keyfile: Path | str | None = None
    allow_insecure: bool = False
    require_auth_health: bool = False
    deny_cross_origin: bool = False
    auth_max_failures: int = 10
    auth_refill_per_minute: float = 5.0
    leader_lock_key: int = DEFAULT_LEADER_LOCK_KEY
    leader_poll_interval: float = 2.0
    runner_stale_after_sec: float = DEFAULT_RUNNER_STALE_AFTER_SEC
    schedule_poll_interval: float = DEFAULT_SCHEDULE_POLL_INTERVAL
    quiet: bool = False
    event_logger: EventLogger | None = field(default=None, repr=False)
    #: Optional injected queue store for schedule enqueueing (tests);
    #: defaults to ``PostgreSQLQueueStore(config.dsn)`` on first firing.
    queue_store: Any | None = field(default=None, repr=False)


class OrchestratorApp:
    """HTTP-agnostic request logic for the orchestrator skeleton."""

    def __init__(
        self,
        config: OrchestratorConfig,
        control_plane: OrchestratorControlPlane | None = None,
        leader: PgAdvisoryLeader | None = None,
    ) -> None:
        self.config = config
        self.control_plane = (
            control_plane
            if control_plane is not None
            else OrchestratorControlPlane(config.dsn)
        )
        self.tokens = TokenRegistry(config.token, config.token_file)
        self.limiter = AuthRateLimiter(
            config.auth_max_failures, config.auth_refill_per_minute
        )
        self.leader = leader
        self.scheduler: OrchestratorScheduleManager | None = None
        self._started_monotonic = time.monotonic()

    def stop(self) -> None:
        """Stop background workers owned by the app."""
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.leader is not None:
            self.leader.stop()

    def _leader_snapshot(self) -> dict[str, Any]:
        if self.leader is None:
            return {
                "lock_key": self.config.leader_lock_key,
                "is_leader": False,
                "leader_since": None,
                "last_error": None,
            }
        return self.leader.snapshot()

    def health_payload(
        self, authenticated: bool = True, identity: str | None = None
    ) -> dict[str, Any]:
        """Liveness document for ``GET /healthz`` (shrunk while anonymous).

        The resolved token identity is included when known so Control
        Tower can show who it connects as (issue #926).
        """
        if not authenticated:
            return {"status": "ok"}
        payload: dict[str, Any] = {
            "status": "ok",
            "service": "rpaforge-orchestrator",
            "version": __version__,
            "control_plane": "postgres",
            "is_leader": self._leader_snapshot()["is_leader"],
            "uptime_sec": round(time.monotonic() - self._started_monotonic, 3),
        }
        if identity is not None:
            payload["identity"] = identity
        return payload

    def metrics_payload(self, authenticated: bool = True) -> dict[str, Any]:
        """Control-plane and leader metrics for ``GET /metrics``."""
        if not authenticated:
            return {
                "service": "rpaforge-orchestrator",
                "stats": "auth required for orchestrator statistics",
            }
        try:
            control_plane = self.control_plane.stats()
        except Exception as exc:  # noqa: BLE001 - metrics must still answer
            logger.warning("Control-plane stats failed: %s", exc)
            control_plane = {
                "backend": "postgres",
                "reachable": False,
                "error": f"{exc.__class__.__name__}: {exc}",
            }
        runners: dict[str, Any]
        try:
            runners = self.control_plane.runner_counts(
                stale_after_sec=self.config.runner_stale_after_sec
            )
        except Exception as exc:  # noqa: BLE001 - metrics must still answer
            logger.warning("Runner counts failed: %s", exc)
            runners = {
                "total": 0,
                "alive": 0,
                "error": f"{exc.__class__.__name__}: {exc}",
            }
        try:
            schedules: dict[str, Any] = {
                "total": self.control_plane.schedule_count(),
                **(
                    self.scheduler.snapshot()
                    if self.scheduler is not None
                    else {"enabled": False, "is_leader": False}
                ),
            }
        except Exception as exc:  # noqa: BLE001 - metrics must still answer
            schedules = {"total": 0, "error": f"{exc.__class__.__name__}: {exc}"}
        try:
            policies: dict[str, Any] = {"total": self.control_plane.policy_count()}
        except Exception as exc:  # noqa: BLE001 - metrics must still answer
            policies = {"total": 0, "error": f"{exc.__class__.__name__}: {exc}"}
        return {
            "service": "rpaforge-orchestrator",
            "version": __version__,
            "control_plane": control_plane,
            "leader": self._leader_snapshot(),
            "runners": runners,
            "schedules": schedules,
            "policies": policies,
        }

    def schedules_payload(
        self,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``GET /orchestrator/v1/schedules`` — list server-side schedules."""
        denied = self._authorize(SCOPE_READ, authorization_header, token_header)
        if denied is not None:
            return denied
        return 200, {
            "source": "orchestrator",
            "schedules": self.control_plane.list_schedules(),
        }

    def put_schedule(
        self,
        name: str,
        body: dict[str, Any],
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``PUT /orchestrator/v1/schedules/{name}`` — validate and upsert.

        Requires ``admin`` scope (same as serve's schedule mutations); specs
        live in Postgres, so no same-host filesystem is required. A
        principal with queue grants may only manage schedules targetting
        the granted queues (issue #926).
        """
        principal, denied = self._authorize_principal(
            SCOPE_ADMIN, authorization_header, token_header
        )
        if denied is not None:
            return denied
        assert principal is not None  # invariant: set whenever denied is None
        body_name = str(body.get("name", "")).strip()
        if body_name and body_name != name:
            return 400, {
                "error": f"path name {name!r} does not match body name {body_name!r}"
            }
        queue_name = body.get("queue")
        if not isinstance(queue_name, str) or not queue_name.strip():
            return 400, {
                "error": "'queue' (non-empty target work-queue name) is required"
            }
        target_queue = queue_name.strip()
        if not principal.allows_queue(target_queue):
            return 403, queue_grant_denial(principal, target_queue)
        raw_spec = {
            "name": name,
            "cron": body.get("cron"),
            "diagram_path": body.get("diagram_path"),
            "variables": body.get("variables", {}),
            "priority": body.get("priority", "Normal"),
            "missed_run_policy": body.get("missed_run_policy", "skip"),
        }
        if body.get("reference") is not None:
            raw_spec["reference"] = body["reference"]
        try:
            spec = parse_schedule_entry(raw_spec, label=repr(name))
        except ScheduleConfigError as exc:
            return 400, {"error": str(exc)}
        saved = self.control_plane.upsert_schedule(
            name=spec.name,
            queue_name=target_queue,
            spec={
                "cron": spec.cron.expression,
                "diagram_path": spec.diagram_path,
                "variables": dict(spec.variables),
                "priority": spec.priority,
                "missed_run_policy": spec.missed_run_policy,
                **({"reference": spec.reference} if spec.reference is not None else {}),
            },
        )
        if self.config.event_logger is not None:
            self.config.event_logger.emit(
                "orchestrator_schedule_upserted",
                schedule=spec.name,
                queue=saved["queue"],
                identity=principal.identity,
            )
        return 200, {"status": "ok", "schedule": saved}

    def delete_schedule(
        self,
        name: str,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``DELETE /orchestrator/v1/schedules/{name}`` — remove one schedule.

        Grant-checked against the schedule's target queue: a principal
        limited to other queues gets 403 naming the queue (issue #926).
        """
        principal, denied = self._authorize_principal(
            SCOPE_ADMIN, authorization_header, token_header
        )
        if denied is not None:
            return denied
        assert principal is not None  # invariant: set whenever denied is None
        schedules = self.control_plane.list_schedules()
        target = next((s for s in schedules if s.get("name") == name), None)
        if target is None:
            return 404, {"error": f"schedule {name!r} not found"}
        target_queue = str(target.get("queue", ""))
        if not principal.allows_queue(target_queue):
            return 403, queue_grant_denial(principal, target_queue)
        self.control_plane.delete_schedule(name)
        if self.config.event_logger is not None:
            self.config.event_logger.emit(
                "orchestrator_schedule_deleted",
                schedule=name,
                queue=target_queue,
                identity=principal.identity,
            )
        return 200, {"status": "deleted", "name": name}

    def policies_payload(
        self,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``GET /orchestrator/v1/policies`` — list registry policies (read scope)."""
        denied = self._authorize(SCOPE_READ, authorization_header, token_header)
        if denied is not None:
            return denied
        policies = self.control_plane.list_policies()
        return 200, {
            "source": "orchestrator",
            "policies": policies,
            "total": len(policies),
        }

    def policy_payload(
        self,
        name: str,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``GET /orchestrator/v1/policies/{name}`` — fetch manifest (trigger scope)."""
        denied = self._authorize(SCOPE_TRIGGER, authorization_header, token_header)
        if denied is not None:
            return denied
        try:
            canonical = validate_policy_name(urllib.parse.unquote(name))
        except PolicyConfigError as exc:
            return 400, {"error": str(exc)}
        record = self.control_plane.get_policy(canonical)
        if record is None:
            return 404, {"error": f"policy {canonical!r} not found"}
        return 200, record

    def put_policy(
        self,
        name: str | None,
        body: dict[str, Any],
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Create or update a named policy in ``orchestrator_policies`` (admin)."""
        principal, denied = self._authorize_principal(
            SCOPE_ADMIN, authorization_header, token_header
        )
        if denied is not None:
            return denied
        assert principal is not None  # invariant: set whenever denied is None
        raw_path_name = urllib.parse.unquote(name) if name is not None else None
        try:
            canonical = validate_policy_name(
                raw_path_name if raw_path_name is not None else body.get("name")
            )
        except PolicyConfigError as exc:
            return 400, {"error": str(exc)}
        body_name = body.get("name")
        if body_name is not None and (
            not isinstance(body_name, str) or body_name.strip() != canonical
        ):
            return 400, {
                "error": f"path name {canonical!r} does not match body name {body_name!r}"
            }
        if "manifest" in body:
            extra = set(body) - {"name", "manifest"}
            if extra:
                return 400, {
                    "error": f"unexpected fields alongside 'manifest': {sorted(extra)}"
                }
            raw_manifest = body["manifest"]
        else:
            raw_manifest = {k: v for k, v in body.items() if k != "name"}
        try:
            policy = Policy.from_dict(raw_manifest)
        except PolicyConfigError as exc:
            return 400, {"error": f"invalid policy manifest: {exc}"}
        saved = self.control_plane.upsert_policy(
            name=canonical, manifest=policy_manifest_dict(policy)
        )
        if self.config.event_logger is not None:
            self.config.event_logger.emit(
                "orchestrator_policy_upserted",
                policy=canonical,
                version=saved["version"],
                identity=principal.identity,
            )
        return 200, {"status": "ok", "policy": saved}

    def delete_policy(
        self,
        name: str,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``DELETE /orchestrator/v1/policies/{name}`` (admin scope)."""
        principal, denied = self._authorize_principal(
            SCOPE_ADMIN, authorization_header, token_header
        )
        if denied is not None:
            return denied
        assert principal is not None  # invariant: set whenever denied is None
        try:
            canonical = validate_policy_name(urllib.parse.unquote(name))
        except PolicyConfigError as exc:
            return 400, {"error": str(exc)}
        if not self.control_plane.delete_policy(canonical):
            return 404, {"error": f"policy {canonical!r} not found"}
        if self.config.event_logger is not None:
            self.config.event_logger.emit(
                "orchestrator_policy_deleted",
                policy=canonical,
                identity=principal.identity,
            )
        return 200, {"status": "deleted", "name": canonical}

    def register_runner(
        self,
        body: dict[str, Any],
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``POST /orchestrator/v1/register`` — daemon heartbeat upsert.

        Requires ``trigger`` (or ``admin``) scope: a daemon token is a new
        credential, never ``RPAFORGE_SERVE_TOKEN`` reuse (issue #924).
        """
        denied = self._authorize(SCOPE_TRIGGER, authorization_header, token_header)
        if denied is not None:
            return denied

        host = body.get("host")
        if not isinstance(host, str) or not host.strip() or len(host) > 256:
            return 400, {
                "error": "'host' (non-empty string, max 256 chars) is required"
            }
        queue_name = body.get("queue")
        if (
            not isinstance(queue_name, str)
            or not queue_name.strip()
            or len(queue_name) > 128
        ):
            return 400, {
                "error": "'queue' (non-empty string, max 128 chars) is required"
            }
        runner_id = body.get("id")
        if runner_id is None:
            runner_id = uuid.uuid4().hex
        elif (
            not isinstance(runner_id, str)
            or not runner_id.strip()
            or len(runner_id) > 128
        ):
            return 400, {
                "error": "'id' must be a non-empty string of at most 128 chars"
            }
        version = body.get("version", "")
        if not isinstance(version, str) or len(version) > 64:
            return 400, {"error": "'version' must be a string of at most 64 chars"}
        capabilities = body.get("capabilities", {})
        if not isinstance(capabilities, dict):
            return 400, {"error": "'capabilities' must be a JSON object"}

        runner = self.control_plane.register_runner(
            runner_id=runner_id.strip(),
            host=host.strip(),
            queue_name=queue_name.strip(),
            version=version,
            capabilities=capabilities,
        )
        if self.config.event_logger is not None:
            self.config.event_logger.emit(
                "orchestrator_runner_registered",
                runner_id=runner["id"],
                host=runner["host"],
                queue=runner["queue"],
                version=runner["version"],
            )
        return 200, {"status": "ok", "runner": runner}

    def runners_payload(
        self,
        include_dead: bool = False,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``GET /orchestrator/v1/runners`` — read-scoped fleet registry.

        Dead runners (``last_seen`` older than ``runner_stale_after_sec``)
        drop out unless ``include_dead`` is requested.
        """
        denied = self._authorize(SCOPE_READ, authorization_header, token_header)
        if denied is not None:
            return denied
        report = self.control_plane.list_runners(
            stale_after_sec=self.config.runner_stale_after_sec
        )
        if not include_dead:
            report["runners"] = [r for r in report["runners"] if r["alive"]]
        return 200, report

    def status_payload(
        self,
        authorization_header: str | None = None,
        token_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """``GET /orchestrator/v1/status`` — read-scoped control-plane status."""
        denied = self._authorize(SCOPE_READ, authorization_header, token_header)
        if denied is not None:
            return denied
        return 200, {
            "service": "rpaforge-orchestrator",
            "version": __version__,
            "control_plane": self.control_plane.stats(),
            "leader": self._leader_snapshot(),
        }

    def _authorize_principal(
        self,
        required_scope: str,
        authorization_header: str | None,
        token_header: str | None,
        queue_name: str | None = None,
    ) -> tuple[TokenPrincipal | None, tuple[int, dict[str, Any]] | None]:
        """Scoped auth gate plus optional per-queue grant check.

        Returns ``(principal, None)`` when allowed, else ``(None, error)``.
        Grant denials answer 403 naming the queue and never consume the
        per-IP auth-failure budget (issue #926).
        """
        if not self.tokens.configured:
            return None, (
                403,
                {
                    "error": "auth disabled: RPAFORGE_ORCHESTRATOR_TOKEN is not configured"
                },
            )
        provided: str | None = None
        if authorization_header:
            scheme, _, credential = authorization_header.partition(" ")
            provided = credential.strip() if scheme.lower() == "bearer" else None
        if provided is None:
            provided = token_header
        if not provided:
            return None, (401, {"error": "invalid or missing auth token"})
        principal = self.tokens.authenticate(provided)
        if principal is None:
            return None, (401, {"error": "invalid or missing auth token"})
        if not self.tokens.allows(principal.scope, required_scope):
            return None, (
                403,
                {
                    "error": (
                        f"token scope {principal.scope!r} is not sufficient for this "
                        f"endpoint (requires {required_scope!r})"
                    )
                },
            )
        if queue_name is not None and not principal.allows_queue(queue_name):
            return None, (403, queue_grant_denial(principal, queue_name))
        return principal, None

    def _authorize(
        self,
        required_scope: str,
        authorization_header: str | None,
        token_header: str | None,
    ) -> tuple[int, dict[str, Any]] | None:
        """Scoped auth gate; returns an error tuple, or ``None`` when allowed."""
        _principal, denied = self._authorize_principal(
            required_scope, authorization_header, token_header
        )
        return denied


def make_handler(app: OrchestratorApp) -> type[BaseHTTPRequestHandler]:
    """Build a request-handler class bound to an :class:`OrchestratorApp`."""

    class OrchestratorRequestHandler(BaseHTTPRequestHandler):
        """Thin HTTP adapter over :class:`OrchestratorApp`."""

        server_version = f"rpaforge-orchestrator/{__version__}"

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # Deny-by-default CORS: never emit Access-Control-Allow-* (#908).
            self.send_header("Vary", "Origin")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else "unknown"

        def _soft_principal(self) -> TokenPrincipal | None:
            """Resolve the bearer token without touching the failure limiter."""
            provided: str | None = None
            auth_header = self.headers.get("Authorization")
            if auth_header:
                scheme, _, credential = auth_header.partition(" ")
                provided = credential.strip() if scheme.lower() == "bearer" else None
            if provided is None:
                provided = self.headers.get("X-Auth-Token")
            return app.tokens.authenticate(provided) if provided else None

        def _auth_error(
            self, required_scope: str
        ) -> tuple[int, dict[str, Any], dict[str, str]] | None:
            """Scoped gate + per-IP failure-rate limiter (429 + Retry-After)."""
            denied = app._authorize(
                required_scope,
                self.headers.get("Authorization"),
                self.headers.get("X-Auth-Token"),
            )
            if denied is None:
                app.limiter.reset(self._client_ip())
                return None
            status, payload = denied
            if status == 401:
                allowed, retry_after = app.limiter.consume_failure(self._client_ip())
                if not allowed:
                    return (
                        429,
                        {"error": "too many failed auth attempts; slow down"},
                        {"Retry-After": str(max(1, math.ceil(retry_after)))},
                    )
            return status, payload, {}

        def _read_json_body(self) -> dict[str, Any] | None:
            """Read and parse the JSON body, or ``None`` after replying 4xx/413."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid Content-Length"})
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"error": "request body too large"})
                return None
            raw = self.rfile.read(length) if length else b""
            if not raw:
                self._send_json(400, {"error": "empty request body"})
                return None
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": f"invalid JSON body: {exc}"})
                return None
            if not isinstance(parsed, dict):
                self._send_json(400, {"error": "request body must be a JSON object"})
                return None
            return parsed

        def _cross_origin_denied(self) -> bool:
            return bool(app.config.deny_cross_origin and self.headers.get("Origin"))

        def _health_or_metrics(self, path: str) -> None:
            principal: TokenPrincipal | None = None
            if app.config.require_auth_health:
                denied = self._auth_error(SCOPE_READ)
                if denied is not None:
                    status, payload, headers = denied
                    self._send_json(status, payload, headers)
                    return
                principal = self._soft_principal()
            else:
                principal = self._soft_principal()
            authenticated = principal is not None
            payload = (
                app.health_payload(
                    authenticated, principal.identity if principal else None
                )
                if path == "/healthz"
                else app.metrics_payload(authenticated)
            )
            self._send_json(200, payload)

        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            path = self.path.split("?", 1)[0]
            if self._cross_origin_denied():
                self._send_json(403, {"error": "cross-origin requests are denied"})
                return
            if path in ("/healthz", "/metrics"):
                self._health_or_metrics(path)
                return
            if path in ("/orchestrator/v1/policies", "/policies"):
                denied = self._auth_error(SCOPE_READ)
                if denied is not None:
                    status, payload, headers = denied
                    self._send_json(status, payload, headers)
                    return
                status, payload = app.policies_payload(
                    authorization_header=self.headers.get("Authorization"),
                    token_header=self.headers.get("X-Auth-Token"),
                )
                self._send_json(status, payload)
                return
            for prefix in ("/orchestrator/v1/policies/", "/policies/"):
                if path.startswith(prefix):
                    name = path[len(prefix) :].strip("/")
                    if not name or "/" in name:
                        self._send_json(404, {"error": f"unknown path {path}"})
                        return
                    denied = self._auth_error(SCOPE_TRIGGER)
                    if denied is not None:
                        status, payload, headers = denied
                        self._send_json(status, payload, headers)
                        return
                    status, payload = app.policy_payload(
                        name,
                        authorization_header=self.headers.get("Authorization"),
                        token_header=self.headers.get("X-Auth-Token"),
                    )
                    self._send_json(status, payload)
                    return
            denied = self._auth_error(SCOPE_READ)
            if denied is not None:
                status, payload, headers = denied
                self._send_json(status, payload, headers)
                return
            if path == "/orchestrator/v1/status":
                status, payload = app.status_payload(
                    authorization_header=self.headers.get("Authorization"),
                    token_header=self.headers.get("X-Auth-Token"),
                )
                self._send_json(status, payload)
                return
            if path == "/orchestrator/v1/runners":
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                params = dict(
                    part.partition("=")[0:3:2] for part in query.split("&") if part
                )
                include_dead = params.get("include_dead", "").lower() in (
                    "1",
                    "true",
                    "yes",
                )
                status, payload = app.runners_payload(
                    include_dead=include_dead,
                    authorization_header=self.headers.get("Authorization"),
                    token_header=self.headers.get("X-Auth-Token"),
                )
                self._send_json(status, payload)
                return
            if path in ("/orchestrator/v1/schedules", "/schedules"):
                status, payload = app.schedules_payload(
                    authorization_header=self.headers.get("Authorization"),
                    token_header=self.headers.get("X-Auth-Token"),
                )
                self._send_json(status, payload)
                return
            self._send_json(404, {"error": f"unknown path {path}"})

        def do_POST(self) -> None:  # noqa: N802 (stdlib naming)
            path = self.path.split("?", 1)[0]
            if self._cross_origin_denied():
                self._send_json(403, {"error": "cross-origin requests are denied"})
                return
            if path in ("/healthz", "/metrics"):
                self._send_json(405, {"error": "method not allowed"})
                return
            if path in ("/orchestrator/v1/policies", "/policies"):
                denied = self._auth_error(SCOPE_ADMIN)
                if denied is not None:
                    status, payload, headers = denied
                    self._send_json(status, payload, headers)
                    return
                body = self._read_json_body()
                if body is None:
                    return
                status, payload = app.put_policy(
                    None,
                    body,
                    authorization_header=self.headers.get("Authorization"),
                    token_header=self.headers.get("X-Auth-Token"),
                )
                self._send_json(status, payload)
                return
            if path == "/orchestrator/v1/register":
                denied = self._auth_error(SCOPE_TRIGGER)
                if denied is not None:
                    status, payload, headers = denied
                    self._send_json(status, payload, headers)
                    return
                body = self._read_json_body()
                if body is None:
                    return
                status, payload = app.register_runner(
                    body,
                    authorization_header=self.headers.get("Authorization"),
                    token_header=self.headers.get("X-Auth-Token"),
                )
                self._send_json(status, payload)
                return
            denied = self._auth_error(SCOPE_READ)
            if denied is not None:
                status, payload, headers = denied
                self._send_json(status, payload, headers)
                return
            self._send_json(404, {"error": f"unknown path {path}"})

        def _method_not_allowed(self) -> None:
            if self._cross_origin_denied():
                self._send_json(403, {"error": "cross-origin requests are denied"})
                return
            path = self.path.split("?", 1)[0]
            if path in ("/healthz", "/metrics"):
                self._send_json(405, {"error": "method not allowed"})
                return
            denied = self._auth_error(SCOPE_READ)
            if denied is not None:
                status, payload, headers = denied
                self._send_json(status, payload, headers)
                return
            self._send_json(404, {"error": f"unknown path {path}"})

        def do_PUT(self) -> None:  # noqa: N802 (stdlib naming)
            path = self.path.split("?", 1)[0]
            if self._cross_origin_denied():
                self._send_json(403, {"error": "cross-origin requests are denied"})
                return
            for prefix in (
                "/orchestrator/v1/schedules/",
                "/schedules/",
                "/orchestrator/v1/policies/",
                "/policies/",
            ):
                if path.startswith(prefix):
                    name = path[len(prefix) :].strip("/")
                    if not name or "/" in name:
                        self._send_json(404, {"error": f"unknown path {path}"})
                        return
                    denied = self._auth_error(SCOPE_ADMIN)
                    if denied is not None:
                        status, payload, headers = denied
                        self._send_json(status, payload, headers)
                        return
                    body = self._read_json_body()
                    if body is None:
                        return
                    if "/policies/" in prefix:
                        status, payload = app.put_policy(
                            name,
                            body,
                            authorization_header=self.headers.get("Authorization"),
                            token_header=self.headers.get("X-Auth-Token"),
                        )
                        self._send_json(status, payload)
                        return
                    status, payload = app.put_schedule(
                        name,
                        body,
                        authorization_header=self.headers.get("Authorization"),
                        token_header=self.headers.get("X-Auth-Token"),
                    )
                    self._send_json(status, payload)
                    return
            denied = self._auth_error(SCOPE_READ)
            if denied is not None:
                status, payload, headers = denied
                self._send_json(status, payload, headers)
                return
            self._send_json(404, {"error": f"unknown path {path}"})

        def do_DELETE(self) -> None:  # noqa: N802 (stdlib naming)
            path = self.path.split("?", 1)[0]
            if self._cross_origin_denied():
                self._send_json(403, {"error": "cross-origin requests are denied"})
                return
            for prefix in (
                "/orchestrator/v1/schedules/",
                "/schedules/",
                "/orchestrator/v1/policies/",
                "/policies/",
            ):
                if path.startswith(prefix):
                    name = path[len(prefix) :].strip("/")
                    if not name or "/" in name:
                        self._send_json(404, {"error": f"unknown path {path}"})
                        return
                    denied = self._auth_error(SCOPE_ADMIN)
                    if denied is not None:
                        status, payload, headers = denied
                        self._send_json(status, payload, headers)
                        return
                    if "/policies/" in prefix:
                        status, payload = app.delete_policy(
                            name,
                            authorization_header=self.headers.get("Authorization"),
                            token_header=self.headers.get("X-Auth-Token"),
                        )
                    else:
                        status, payload = app.delete_schedule(
                            name,
                            authorization_header=self.headers.get("Authorization"),
                            token_header=self.headers.get("X-Auth-Token"),
                        )
                    self._send_json(status, payload)
                    return
            denied = self._auth_error(SCOPE_READ)
            if denied is not None:
                status, payload, headers = denied
                self._send_json(status, payload, headers)
                return
            self._send_json(404, {"error": f"unknown path {path}"})

        do_PATCH = _method_not_allowed

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug("%s - %s", self.address_string(), format % args)

    return OrchestratorRequestHandler


def build_server(
    config: OrchestratorConfig,
    control_plane: OrchestratorControlPlane | None = None,
    leader: PgAdvisoryLeader | None = None,
) -> tuple[ThreadingHTTPServer, OrchestratorApp]:
    """Create (but do not start) the orchestrator HTTP server for ``config``.

    Inherits serve's security posture (#908): non-loopback binds without TLS
    are refused unless ``allow_insecure`` is set explicitly.
    """
    tls_enabled = bool(config.tls_certfile) and bool(config.tls_keyfile)
    if bool(config.tls_certfile) != bool(config.tls_keyfile):
        raise OrchestratorSecurityError(
            "--tls-certfile and --tls-keyfile must be provided together"
        )
    loopback = config.host in _LOOPBACK_HOSTS
    if not tls_enabled and not loopback and not config.allow_insecure:
        raise OrchestratorSecurityError(
            f"refusing to bind non-loopback {config.host!r} without TLS: "
            "provide --tls-certfile/--tls-keyfile or pass --allow-insecure "
            "explicitly (bearer tokens would cross the wire in clear text)"
        )

    app = OrchestratorApp(config, control_plane=control_plane, leader=leader)
    owns_leader = app.leader is None
    if owns_leader:
        app.leader = PgAdvisoryLeader(
            config.dsn,
            lock_key=config.leader_lock_key,
            poll_interval=config.leader_poll_interval,
        )
    assert app.leader is not None
    app.leader.start()
    if config.schedule_poll_interval > 0:
        app.scheduler = OrchestratorScheduleManager(
            config.dsn,
            control_plane=app.control_plane,
            leader=app.leader,
            queue_store=config.queue_store,
            poll_interval=config.schedule_poll_interval,
            event_logger=config.event_logger,
        )
        app.scheduler.start()

    try:
        httpd = ThreadingHTTPServer((config.host, config.port), make_handler(app))
    except Exception:
        app.stop()
        raise
    if tls_enabled:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            certfile=str(config.tls_certfile), keyfile=str(config.tls_keyfile)
        )
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    bound_host = str(httpd.server_address[0])
    bound_port = int(httpd.server_address[1])
    scheme = "https" if tls_enabled else "http"
    message = (
        f"orchestrator: listening on {scheme}://{bound_host}:{bound_port} "
        "control_plane=postgres"
    )
    if not app.tokens.configured:
        message += " (API DISABLED: RPAFORGE_ORCHESTRATOR_TOKEN not set)"
    if not tls_enabled and not loopback and config.allow_insecure:
        message += " (INSECURE: non-loopback bind without TLS, per --allow-insecure)"
        logger.warning(
            "Non-loopback bind without TLS allowed via --allow-insecure; "
            "bearer tokens are transmitted in clear text"
        )
    if not config.quiet:
        print(message, flush=True)
    logger.info(message)
    return httpd, app


def serve(
    config: OrchestratorConfig,
    control_plane: OrchestratorControlPlane | None = None,
) -> int:
    """Run the orchestrator until interrupted. Returns process exit code."""
    httpd, app = build_server(config, control_plane=control_plane)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Orchestrator interrupted; shutting down")
    finally:
        app.stop()
        httpd.server_close()
    return 0
