"""CLI entry point for ``rpaforge-orchestrator`` (ADR-008, issue #923)."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from rpaforge.cli.run import RunExitCode
from rpaforge.runner.logging import EventLogger
from rpaforge.runner.schedules import ScheduleConfigError, load_schedules
from rpaforge.runner.serve_security import TokenConfigError
from rpaforge_orchestrator._version import __version__
from rpaforge_orchestrator.app import (
    DEFAULT_PORT,
    DEFAULT_RUNNER_STALE_AFTER_SEC,
    OrchestratorConfig,
    OrchestratorSecurityError,
    serve,
)
from rpaforge_orchestrator.leader import DEFAULT_LEADER_LOCK_KEY
from rpaforge_orchestrator.schedules import DEFAULT_SCHEDULE_POLL_INTERVAL
from rpaforge_orchestrator.store import (
    OrchestratorControlPlane,
    OrchestratorStorageError,
)

logger = logging.getLogger("rpaforge_orchestrator.cli")


def build_parser() -> argparse.ArgumentParser:
    """Construct the ``rpaforge-orchestrator`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="rpaforge-orchestrator",
        description=(
            "RPAForge fleet control-plane service (ADR-008): stdlib HTTP+TLS, "
            "PostgreSQL control-plane and advisory-lock leader election."
        ),
    )
    parser.add_argument(
        "--dsn",
        "--pg-dsn",
        dest="dsn",
        help=(
            "PostgreSQL DSN for the shared queue/control-plane database "
            "(env: RPAFORGE_ORCHESTRATOR_DSN or RPAFORGE_PG_DSN)"
        ),
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--token",
        help="Admin bearer token (env: RPAFORGE_ORCHESTRATOR_TOKEN)",
    )
    parser.add_argument(
        "--token-file",
        help=(
            "File with one TOKEN[:SCOPE] entry per line (admin|trigger|read; "
            "bare entries are admin); hot-reloaded on change"
        ),
    )
    parser.add_argument(
        "--tls-certfile", help="TLS certificate chain; enables https with --tls-keyfile"
    )
    parser.add_argument("--tls-keyfile", help="TLS private key")
    parser.add_argument(
        "--allow-insecure",
        action="store_true",
        help="Explicitly allow a non-loopback bind without TLS (logged loudly)",
    )
    parser.add_argument(
        "--require-auth-health",
        action="store_true",
        help="Require read auth for /healthz and /metrics (default: open for LB probes)",
    )
    parser.add_argument(
        "--deny-cross-origin",
        action="store_true",
        help="Reject requests carrying an Origin header",
    )
    parser.add_argument(
        "--leader-lock-key",
        type=int,
        default=DEFAULT_LEADER_LOCK_KEY,
        help="PostgreSQL advisory-lock bigint key for leader election",
    )
    parser.add_argument(
        "--leader-poll-interval",
        type=float,
        default=2.0,
        help="Seconds between leadership polls/keepalives (default: 2.0)",
    )
    parser.add_argument(
        "--runner-stale-after-sec",
        type=float,
        default=DEFAULT_RUNNER_STALE_AFTER_SEC,
        help=(
            "Seconds without a heartbeat before a runner drops out of "
            f"/orchestrator/v1/runners (default: {DEFAULT_RUNNER_STALE_AFTER_SEC})"
        ),
    )
    parser.add_argument(
        "--schedule-poll-interval",
        type=float,
        default=DEFAULT_SCHEDULE_POLL_INTERVAL,
        help=(
            "Seconds between leader schedule ticks (default: "
            f"{DEFAULT_SCHEDULE_POLL_INTERVAL}; 0 disables the scheduler loop)"
        ),
    )
    parser.add_argument(
        "--schedules-file",
        help=(
            "Optional JSON array of schedule specs (each with a 'queue' key) "
            "upserted into orchestrator_schedules on startup"
        ),
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Log verbosity (default: INFO)",
    )
    parser.add_argument(
        "--ndjson", action="store_true", help="Stream orchestrator events in NDJSON"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress the startup banner"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    return parser


def _seed_schedules(config: OrchestratorConfig, path: Path) -> int:
    """Validate and upsert a JSON schedules file into Postgres on startup."""
    import json

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ScheduleConfigError("schedules file must contain a JSON array")
    specs = load_schedules(path)
    cp = OrchestratorControlPlane(config.dsn)
    for spec, entry in zip(specs, raw, strict=True):
        queue_name = entry.get("queue") if isinstance(entry, dict) else None
        if not isinstance(queue_name, str) or not queue_name.strip():
            raise ScheduleConfigError(
                f"schedule {spec.name!r}: 'queue' (target work queue) is required"
            )
        cp.upsert_schedule(
            name=spec.name,
            queue_name=queue_name.strip(),
            spec={
                "cron": spec.cron.expression,
                "diagram_path": spec.diagram_path,
                "variables": dict(spec.variables),
                "priority": spec.priority,
                "missed_run_policy": spec.missed_run_policy,
                **({"reference": spec.reference} if spec.reference is not None else {}),
            },
        )
    logger.info("Seeded %d schedules from %s", len(specs), path)
    return len(specs)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns a :class:`~rpaforge.cli.run.RunExitCode` value."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dsn = (
        args.dsn
        or os.environ.get("RPAFORGE_ORCHESTRATOR_DSN")
        or os.environ.get("RPAFORGE_PG_DSN")
        or ""
    ).strip()
    if not dsn:
        print(
            "orchestrator: --dsn (or RPAFORGE_ORCHESTRATOR_DSN / RPAFORGE_PG_DSN) "
            "is required; sqlite control-plane is not supported",
            file=sys.stderr,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)

    token = args.token or os.environ.get("RPAFORGE_ORCHESTRATOR_TOKEN") or None
    config = OrchestratorConfig(
        dsn=dsn,
        host=args.host,
        port=args.port,
        token=token,
        token_file=args.token_file,
        tls_certfile=args.tls_certfile,
        tls_keyfile=args.tls_keyfile,
        allow_insecure=args.allow_insecure,
        require_auth_health=args.require_auth_health,
        deny_cross_origin=args.deny_cross_origin,
        leader_lock_key=args.leader_lock_key,
        leader_poll_interval=args.leader_poll_interval,
        runner_stale_after_sec=args.runner_stale_after_sec,
        schedule_poll_interval=args.schedule_poll_interval,
        quiet=args.quiet,
        event_logger=EventLogger(ndjson=args.ndjson, quiet=args.quiet),
    )
    if config.runner_stale_after_sec <= 0:
        print(
            "orchestrator: --runner-stale-after-sec must be positive",
            file=sys.stderr,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    if config.schedule_poll_interval < 0:
        print(
            "orchestrator: --schedule-poll-interval must be >= 0",
            file=sys.stderr,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    try:
        if args.schedules_file:
            _seed_schedules(config, Path(args.schedules_file))
        return serve(config)
    except (
        OrchestratorStorageError,
        OrchestratorSecurityError,
        ScheduleConfigError,
        TokenConfigError,
        OSError,
        ValueError,
    ) as exc:
        print(f"orchestrator: configuration error: {exc}", file=sys.stderr)
        return int(RunExitCode.CONFIGURATION_ERROR)
    except KeyboardInterrupt:
        return int(RunExitCode.SUCCESS)


if __name__ == "__main__":
    raise SystemExit(main())
