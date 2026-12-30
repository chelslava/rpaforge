"""Command-line interface for the RPAForge Headless Unattended Runner (rpaforge-runner)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rpaforge.cli.run import (
    RunConfigurationError,
    RunExitCode,
    RunValidationError,
    error_payload,
    load_diagram,
)
from rpaforge.config import ENV_POLICY, ENV_SERVE_TOKEN, get_runs_dir
from rpaforge.core.policy import Policy, PolicyConfigError, load_policy_file
from rpaforge.hitl.approval import ApprovalStatus, ApprovalStore
from rpaforge.observability import otel
from rpaforge.runner.daemon import (
    PostgresEmbeddedQueue,
    RunnerDaemon,
    SQLiteEmbeddedQueue,
)
from rpaforge.runner.logging import EventLogger
from rpaforge.runner.orchestrator_client import (
    DEFAULT_HEARTBEAT_INTERVAL,
    OrchestratorHeartbeatConfig,
    RunnerHeartbeat,
)
from rpaforge.runner.policy_registry import (
    PolicyRegistryClient,
    PolicyRegistryClientConfig,
)
from rpaforge.runner.serve import ServeConfig, serve
from rpaforge.runner.supervisor import ProcessSupervisor, SupervisorConfig
from rpaforge.runner.validator import validate_source
from rpaforge.version import __version__


def _print_payload(payload: dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
        return
    status = payload.get("status", "unknown")
    message = payload.get("message") or payload.get("error") or ""
    print(f"Status: {status}")
    if message:
        print(message, file=sys.stderr if payload.get("error") else sys.stdout)
    if payload.get("run_id"):
        print(f"Run ID: {payload['run_id']}")
    if payload.get("audit_path"):
        print(f"Audit: {payload['audit_path']}")
    if payload.get("elapsed_ms") is not None:
        print(f"Elapsed: {payload['elapsed_ms']}ms")


def _resolve_policy(path_flag: str | None) -> Policy | None:
    """Resolve the effective permission policy (flag > RPAFORGE_POLICY > none)."""
    path = path_flag or os.environ.get(ENV_POLICY) or None
    if not path:
        return None
    return load_policy_file(path)


def _run_command(args: argparse.Namespace) -> int:
    is_quiet = args.quiet or (args.as_json and not args.ndjson)
    event_logger = EventLogger(ndjson=args.ndjson, quiet=is_quiet)
    config = SupervisorConfig(
        timeout=args.timeout,
        max_memory_mb=args.max_memory_mb,
    )
    supervisor = ProcessSupervisor(config=config, logger=event_logger)

    try:
        policy = _resolve_policy(args.policy)
    except (PolicyConfigError, OSError) as error:
        _print_payload(
            error_payload("configuration_error", f"invalid policy: {error}"),
            args.as_json,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)

    try:
        loaded = load_diagram(args.source, args.diagram)
        code, payload = supervisor.execute(
            loaded,
            values=args.values,
            secret_envs=args.secret_envs,
            policy=policy,
        )
    except RunValidationError as error:
        code = RunExitCode.VALIDATION_FAILURE
        payload = error_payload("validation_error", str(error))
    except RunConfigurationError as error:
        code = RunExitCode.CONFIGURATION_ERROR
        payload = error_payload("configuration_error", str(error))
    except Exception as error:
        code = RunExitCode.EXECUTION_FAILURE
        payload = error_payload("execution_error", str(error))

    if not args.ndjson or args.as_json:
        _print_payload(payload, args.as_json)
    return int(code)


def _validate_command(args: argparse.Namespace) -> int:
    report = validate_source(args.source, args.diagram)
    if args.as_json:
        print(
            json.dumps(
                report.to_dict(),
                indent=2 if not args.quiet else None,
                ensure_ascii=False,
            )
        )
    else:
        if report.is_valid:
            print(f"VALID: {report.source_path}")
            print(f"Process: {report.process_name}")
            print(
                f"Stats: {report.node_count} nodes, {report.edge_count} edges, "
                f"{report.variable_count} variables, {len(report.activities)} activities"
            )
            if report.warnings:
                print("\nWarnings:")
                for w in report.warnings:
                    print(f"  - {w}")
        else:
            print(f"INVALID: {report.source_path}", file=sys.stderr)
            print("\nErrors:", file=sys.stderr)
            for err in report.errors:
                print(f"  - {err}", file=sys.stderr)
            if report.warnings:
                print("\nWarnings:")
                for w in report.warnings:
                    print(f"  - {w}")

    return 0 if report.is_valid else 2


def _build_queue_backend(
    args: argparse.Namespace,
) -> tuple[Any | None, list[str], str | None]:
    """Build the daemon queue backend (issue #864).

    :returns: ``(backend, warnings, error)`` — ``error`` is a typed
        fail-closed message (Config) when the requested backend cannot be
        constructed; ``warnings`` carries non-fatal configuration notes.
    """
    backend_name = getattr(args, "backend", "sqlite")
    pg_dsn = getattr(args, "pg_dsn", None) or None
    db_path = getattr(args, "db_path", None) or None
    warnings: list[str] = []

    if backend_name == "postgres":
        dsn = pg_dsn or os.environ.get("RPAFORGE_PG_DSN", "").strip() or None
        if not dsn:
            return (
                None,
                warnings,
                "--backend postgres requires --pg-dsn (or RPAFORGE_PG_DSN)",
            )
        try:
            from rpaforge.runner.daemon import PostgresEmbeddedQueue

            backend = PostgresEmbeddedQueue(dsn)
            # _init_db swallows connect errors by design, so validate the
            # DSN with a real query before declaring the backend ready.
            backend.store.get_queue_stats("__rpaforge_dsn_probe__")
            return backend, warnings, None
        except ImportError as error:
            return (
                None,
                warnings,
                "Postgres queue backend requires psycopg2 or psycopg "
                f"(pip install psycopg2-binary): {error}",
            )
        except Exception as error:
            return (
                None,
                warnings,
                f"Postgres queue backend validation failed for the "
                f"configured DSN: {error.__class__.__name__}: {error}",
            )

    if pg_dsn:
        warnings.append(
            "--pg-dsn with the default sqlite backend only enables "
            "LISTEN/NOTIFY wakeup; the queue of record remains the local "
            "SQLite database. Use --backend postgres for a shared queue."
        )
    return SQLiteEmbeddedQueue(db_path=db_path), warnings, None


def _build_heartbeat(
    args: argparse.Namespace,
    backend: Any,
    event_logger: EventLogger,
) -> tuple[RunnerHeartbeat | None, str | None]:
    """Build the opt-in orchestrator heartbeat for ``daemon`` (issue #924).

    Uses its own ``--orchestrator-token`` / ``RPAFORGE_ORCHESTRATOR_TOKEN``
    credential — never ``RPAFORGE_SERVE_TOKEN`` reuse. Without
    ``--orchestrator`` returns ``(None, None)`` (zero behavior change).
    """
    url = (
        getattr(args, "orchestrator", None)
        or os.environ.get("RPAFORGE_ORCHESTRATOR_URL", "")
    ).strip()
    token = (
        getattr(args, "orchestrator_token", None)
        or os.environ.get("RPAFORGE_ORCHESTRATOR_TOKEN")
        or None
    )
    interval = float(
        getattr(args, "orchestrator_heartbeat_interval", DEFAULT_HEARTBEAT_INTERVAL)
    )
    if not url:
        if token:
            return (
                None,
                "--orchestrator-token requires --orchestrator (or RPAFORGE_ORCHESTRATOR_URL)",
            )
        return None, None
    if interval <= 0:
        return None, "--orchestrator-heartbeat-interval must be positive"

    host = socket.gethostname()
    queue_name = args.queue
    concurrency = max(1, int(args.concurrency))
    backend_name = (
        "postgres" if isinstance(backend, PostgresEmbeddedQueue) else "sqlite"
    )
    runner_id = f"{host}:{queue_name}:{os.getpid()}"

    def _payload() -> dict[str, Any]:
        mcp_enabled = False
        with contextlib.suppress(Exception):
            from rpaforge.mcp.config import resolve_mcp_config_path

            mcp_enabled = resolve_mcp_config_path(Path.cwd()) is not None
        return {
            "id": runner_id,
            "host": host,
            "queue": queue_name,
            "version": __version__,
            "capabilities": {
                "backend": backend_name,
                "otel": otel.is_enabled(),
                "mcp": mcp_enabled,
                "concurrency": concurrency,
                "pid": os.getpid(),
            },
        }

    heartbeat = RunnerHeartbeat(
        OrchestratorHeartbeatConfig(
            url=url,
            token=token,
            interval=interval,
        ),
        payload_factory=_payload,
        logger=event_logger,
    )
    event_logger.emit(
        "log_message",
        level="INFO",
        message=f"Orchestrator heartbeat enabled: {url} (queue={queue_name})",
    )
    return heartbeat, None


def _daemon_command(args: argparse.Namespace) -> int:
    event_logger = EventLogger(ndjson=args.ndjson, quiet=args.quiet)
    supervisor_config = SupervisorConfig(
        max_memory_mb=args.max_memory_mb,
    )
    backend, backend_warnings, backend_error = _build_queue_backend(args)
    if backend_error is not None or backend is None:
        event_logger.emit(
            "log_message",
            level="ERROR",
            message=f"Invalid queue backend configuration: {backend_error}",
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    for warning in backend_warnings:
        event_logger.emit("log_message", level="WARNING", message=warning)
    heartbeat, heartbeat_error = _build_heartbeat(args, backend, event_logger)
    if heartbeat_error is not None:
        event_logger.emit(
            "log_message",
            level="ERROR",
            message=f"Invalid orchestrator heartbeat configuration: {heartbeat_error}",
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    try:
        policy = _resolve_policy(args.policy)
    except (PolicyConfigError, OSError) as error:
        event_logger.emit(
            "log_message",
            level="ERROR",
            message=f"Invalid permission policy: {error}",
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    schedule_manager = None
    if getattr(args, "schedules", None):
        from rpaforge.runner.schedules import (
            ScheduleManager,
            ScheduleState,
            load_schedules,
        )

        state_path = args.schedule_state or f"{args.schedules}.state.json"
        specs = load_schedules(args.schedules)
        schedule_manager = ScheduleManager(
            specs=specs,
            state=ScheduleState(state_path),
            store=backend.store,
            queue_name=args.queue,
        )
        event_logger.emit(
            "schedules_loaded",
            count=len(specs),
            source=args.schedules,
            state=str(state_path),
        )
        if (
            getattr(args, "orchestrator", None)
            or os.environ.get("RPAFORGE_ORCHESTRATOR_URL", "").strip()
        ):
            event_logger.emit(
                "log_message",
                level="WARNING",
                message=(
                    "daemon --schedules is deprecated for fleets when "
                    "--orchestrator is set: every daemon fires its own local "
                    "schedules (double-fire across N daemons). Move fleet "
                    "schedules to the orchestrator (/orchestrator/v1/schedules); "
                    "single-host --schedules without --orchestrator is unchanged."
                ),
            )
    queue_config_path = getattr(args, "queue_config", None)
    if queue_config_path:
        from rpaforge.queues.dead_letter import load_queue_config

        try:
            policies = load_queue_config(queue_config_path)
        except (OSError, ValueError) as error:
            event_logger.emit(
                "log_message",
                level="ERROR",
                message=f"Invalid queue config file: {error}",
            )
            return int(RunExitCode.CONFIGURATION_ERROR)
        for qname, pol in policies.items():
            backend.store.set_queue_policy(qname, pol.to_dict())
    listener = None
    if getattr(args, "pg_dsn", None):
        from rpaforge.queues.postgres_store import PostgresQueueListener

        listener = PostgresQueueListener(args.pg_dsn)
        event_logger.emit(
            "log_message", level="INFO", message="Postgres LISTEN wakeup enabled"
        )
    orchestrator_url = (
        getattr(args, "orchestrator", None)
        or os.environ.get("RPAFORGE_ORCHESTRATOR_URL", "")
    ).strip()
    orchestrator_token = (
        getattr(args, "orchestrator_token", None)
        or os.environ.get("RPAFORGE_ORCHESTRATOR_TOKEN")
        or None
    )
    policy_client = (
        PolicyRegistryClient(
            PolicyRegistryClientConfig(
                url=orchestrator_url,
                token=orchestrator_token,
            )
        )
        if orchestrator_url
        else None
    )
    daemon = RunnerDaemon(
        queue_name=args.queue,
        backend=backend,
        concurrency=args.concurrency,
        poll_interval=args.poll_interval,
        supervisor_config=supervisor_config,
        logger=event_logger,
        max_tasks=args.max_tasks,
        schedule_manager=schedule_manager,
        adaptive_backoff=args.adaptive_backoff,
        listener=listener,
        policy=policy,
        heartbeat=heartbeat,
        policy_client=policy_client,
        queue_config_path=queue_config_path,
    )
    return daemon.run()


def _inspect_command(args: argparse.Namespace) -> int:
    """Handle the ``rpaforge-runner inspect`` package metadata subcommand."""
    import zipfile

    from rpaforge.packaging.loader import verify_package

    valid, error = verify_package(args.package)
    if not valid:
        if args.as_json:
            print(json.dumps({"status": "ERROR", "error": error}))
        else:
            print(f"Package verification failed: {error}", file=sys.stderr)
        return int(RunExitCode.VALIDATION_FAILURE)

    with zipfile.ZipFile(args.package, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        file_count = len([n for n in zf.namelist() if not n.endswith("/")])

    info = {
        "status": "OK",
        "integrity": "verified",
        "package_path": str(args.package),
        "file_count": file_count,
        **manifest,
    }
    if args.as_json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    print(f"Package:      {args.package}")
    print(f"Name:         {manifest.get('name', '?')}")
    print(f"Version:      {manifest.get('version', '?')}")
    print(f"Entry:        {manifest.get('entry_diagram', '?')}")
    print(f"Engine:       {manifest.get('engine_version', '?')}")
    if manifest.get("author"):
        print(f"Author:       {manifest['author']}")
    if manifest.get("description"):
        print(f"Description:  {manifest['description']}")
    print(f"Created:      {manifest.get('created_at', '?')}")
    print(f"Files:        {file_count} (SHA-256 integrity verified)")
    return 0


def _diagnose_command(args: argparse.Namespace) -> int:
    """Handle ``rpaforge-runner diagnose`` — batch AI diagnosis (issue #906).

    Diagnoses one dead-letter item against its local queue database and
    writes the diagnosis JSON artifact next to the run logs. The LLM
    client resolves from ``RPAFORGE_LLM_*`` environment variables.
    """
    from rpaforge.diagnosis.bundle import build_diagnosis_bundle
    from rpaforge.diagnosis.engine import (
        DiagnosisError,
        diagnose_run,
        save_diagnosis_artifact,
    )
    from rpaforge.queues.sqlite_store import SQLiteQueueStore

    store = SQLiteQueueStore(db_path=args.db_path)
    try:
        item = store.get_item(args.item)
    except ValueError:
        print(f"Item '{args.item}' not found", file=sys.stderr)
        return int(RunExitCode.VALIDATION_FAILURE)
    if item.status.value != "DeadLetter":
        print(
            f"Item '{args.item}' is {item.status.value}; only DeadLetter "
            "items can be diagnosed",
            file=sys.stderr,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)

    record = store.get_run(args.item) or {}
    diagram = None
    diagram_path = record.get("diagram_path")
    if diagram_path:
        try:
            diagram = json.loads(Path(str(diagram_path)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            diagram = None
    logs_dir = Path(args.logs_dir) if args.logs_dir else get_runs_dir() / "logs"

    bundle = build_diagnosis_bundle(
        audit_path=record.get("audit_path") or None,
        logs_path=logs_dir / f"{args.item}.ndjson",
        diagram=diagram if isinstance(diagram, dict) else None,
        item_id=args.item,
        run_id=record.get("run_id"),
        error=item.error_message,
    )
    try:
        diagnosis = diagnose_run(bundle)
    except DiagnosisError as error:
        print(f"Diagnosis failed: {error}", file=sys.stderr)
        return int(RunExitCode.EXECUTION_FAILURE)
    except Exception as error:
        print(
            f"Diagnosis unavailable (configure RPAFORGE_LLM_* or install "
            f"'rpaforge-core[llm]'): {error}",
            file=sys.stderr,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    artifact = save_diagnosis_artifact(diagnosis, logs_dir, item_id=args.item)
    if args.as_json:
        print(
            json.dumps(
                {**diagnosis, "artifact": str(artifact)}, ensure_ascii=False, indent=2
            )
        )
    else:
        print(f"Root cause ({diagnosis['confidence']} confidence):")
        print(f"  {diagnosis['root_cause']}")
        if diagnosis.get("explanation"):
            print(f"\n  {diagnosis['explanation']}")
        print(f"\nProposals: {len(diagnosis['proposals'])}")
        print(f"Artifact:  {artifact}")
    return 0


def _serve_command(args: argparse.Namespace) -> int:
    """Handle the ``rpaforge-runner serve`` control-plane subcommand (issue #817)."""
    token = os.environ.get(ENV_SERVE_TOKEN) or None
    backend_name = "sqlite"
    store = None
    if getattr(args, "backend", "sqlite") == "postgres":
        dsn = (
            getattr(args, "pg_dsn", None)
            or os.environ.get("RPAFORGE_PG_DSN", "").strip()
            or None
        )
        if not dsn:
            print(
                "--backend postgres requires --pg-dsn (or RPAFORGE_PG_DSN)",
                file=sys.stderr,
            )
            return int(RunExitCode.CONFIGURATION_ERROR)
        try:
            from rpaforge.queues.postgres_store import PostgreSQLQueueStore

            store = PostgreSQLQueueStore(dsn)
        except ImportError as error:
            print(
                f"Postgres queue backend requires psycopg2 or psycopg: {error}",
                file=sys.stderr,
            )
            return int(RunExitCode.CONFIGURATION_ERROR)
        except Exception as error:
            print(
                "Postgres queue backend validation failed for the "
                f"configured DSN: {error.__class__.__name__}: {error}",
                file=sys.stderr,
            )
            return int(RunExitCode.CONFIGURATION_ERROR)
        backend_name = "postgres"
    token_file = getattr(args, "token_file", None)
    if token_file:
        from rpaforge.runner.serve_security import TokenConfigError, TokenRegistry

        try:
            TokenRegistry(None, token_file)
        except TokenConfigError as error:
            print(f"invalid --token-file: {error}", file=sys.stderr)
            return int(RunExitCode.CONFIGURATION_ERROR)
    orchestrator_url = (
        getattr(args, "orchestrator", None)
        or os.environ.get("RPAFORGE_ORCHESTRATOR_URL", "")
    ).strip()
    orchestrator_token = (
        getattr(args, "orchestrator_token", None)
        or os.environ.get("RPAFORGE_ORCHESTRATOR_TOKEN")
        or None
    )
    if orchestrator_token and not orchestrator_url:
        print(
            "--orchestrator-token requires --orchestrator (or RPAFORGE_ORCHESTRATOR_URL)",
            file=sys.stderr,
        )
        return int(RunExitCode.CONFIGURATION_ERROR)
    queue_config_path = getattr(args, "queue_config", None)
    if queue_config_path:
        from rpaforge.queues.dead_letter import load_queue_config

        try:
            load_queue_config(queue_config_path)
        except (OSError, ValueError) as error:
            print(f"Invalid --queue-config file: {error}", file=sys.stderr)
            return int(RunExitCode.CONFIGURATION_ERROR)
    config = ServeConfig(
        queue_name=args.queue,
        db_path=args.db_path,
        backend_name=backend_name,
        host=args.host,
        port=args.port,
        token=token,
        token_file=token_file,
        tls_certfile=getattr(args, "tls_certfile", None),
        tls_keyfile=getattr(args, "tls_keyfile", None),
        allow_insecure=getattr(args, "allow_insecure", False),
        require_auth_health=getattr(args, "require_auth_health", False),
        deny_cross_origin=getattr(args, "deny_cross_origin", False),
        quiet=args.quiet,
        ndjson=args.ndjson,
        event_logger=EventLogger(ndjson=args.ndjson, quiet=args.quiet),
        schedules_path=getattr(args, "schedules", None),
        logs_dir=getattr(args, "logs_dir", None),
        orchestrator_url=orchestrator_url or None,
        orchestrator_token=orchestrator_token,
        queue_config_path=queue_config_path,
        dead_letter_poll_seconds=getattr(args, "dead_letter_poll", 5.0),
    )
    if store is not None:
        return serve(config, store=store)
    return serve(config)


def _mcp_command(args: argparse.Namespace) -> int:
    """Handle the ``rpaforge-runner mcp`` MCP server subcommand (issue #854)."""
    from rpaforge.runner.mcp_server import McpRunnerConfig, run_mcp_server

    token = os.environ.get(ENV_SERVE_TOKEN) or None
    config = McpRunnerConfig(
        queue_name=args.queue,
        db_path=args.db_path,
        processes_dir=Path(args.processes_dir).expanduser()
        if args.processes_dir
        else Path.cwd(),
        token=token,
        quiet=args.quiet,
    )
    return run_mcp_server(
        config, transport=args.transport, host=args.host, port=args.port
    )


def _version_command(args: argparse.Namespace) -> int:
    info = {
        "runner_version": __version__,
        "engine": "RPAForge Native Core",
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    }
    if args.as_json:
        print(json.dumps(info, ensure_ascii=False))
    else:
        print(f"rpaforge-runner v{__version__} (Python {info['python']})")
    return 0


def _approvals_command(args: argparse.Namespace) -> int:
    """Handle the ``rpaforge-runner approvals`` subcommand group (issue #746)."""
    store = ApprovalStore()

    if args.approvals_command == "list":
        requests = store.list(args.status)
        if args.as_json:
            print(json.dumps([r.to_dict() for r in requests], ensure_ascii=False))
            return 0
        if not requests:
            print("No approval requests found.")
            return 0
        for request in requests:
            line = (
                f"{request.id}  {request.status.value:<8}  "
                f"{request.created_at}  {request.question}"
            )
            if request.comment:
                line += f"  [comment: {request.comment}]"
            print(line)
        return 0

    approved = args.approvals_command == "approve"
    comment = getattr(args, "comment", "") or ""
    target_request = store.resolve(args.token, approved=approved, comment=comment)
    if target_request is None:
        message = (
            f"No pending approval request for token '{args.token}' "
            "(unknown, expired, or already decided)"
        )
        if args.as_json:
            print(json.dumps({"status": "ERROR", "error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return int(RunExitCode.CONFIGURATION_ERROR)

    decision = target_request.status.value
    if args.as_json:
        print(
            json.dumps(
                {
                    "status": decision,
                    "token": target_request.id,
                    "comment": target_request.comment,
                    "decided_at": target_request.decided_at,
                },
                ensure_ascii=False,
            )
        )
    else:
        suffix = f" (comment: {comment})" if comment else ""
        print(f"{decision.capitalize()} token {target_request.id}{suffix}")
    return 0


def create_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for rpaforge-runner."""
    parser = argparse.ArgumentParser(
        prog="rpaforge-runner",
        description="RPAForge Headless Unattended Robot Runner & Daemon",
    )
    subparsers = parser.add_subparsers(dest="command", required=False)

    # Subcommand: run
    run_parser = subparsers.add_parser(
        "run", help="Execute a process or project headlessly"
    )
    run_parser.add_argument(
        "source", help="Path to a .process, .forge, .rpaforge, or project directory"
    )
    run_parser.add_argument(
        "--diagram", help="Diagram ID, name, or path for project inputs"
    )
    run_parser.add_argument(
        "--var", dest="values", action="append", default=[], metavar="NAME=VALUE"
    )
    run_parser.add_argument(
        "--secret-env",
        dest="secret_envs",
        action="append",
        default=[],
        metavar="NAME=ENV",
        help="Read a secret variable from an environment variable",
    )
    run_parser.add_argument(
        "--timeout", type=float, help="Cancel execution after this many seconds"
    )
    run_parser.add_argument(
        "--max-memory-mb", type=int, help="Enforce maximum RSS memory limit in MB"
    )
    run_parser.add_argument(
        "--policy",
        help="Permission policy manifest (JSON) restricting fs/network/process/env "
        "(issue #844; default: RPAFORGE_POLICY env)",
    )
    run_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured JSON result",
    )
    run_parser.add_argument(
        "--ndjson",
        action="store_true",
        help="Stream real-time events as Newline Delimited JSON",
    )
    run_parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress progress output"
    )

    # Subcommand: validate
    val_parser = subparsers.add_parser(
        "validate", help="Statically validate a diagram without running"
    )
    val_parser.add_argument(
        "source", help="Path to a .process, .forge, .rpaforge, or project directory"
    )
    val_parser.add_argument(
        "--diagram", help="Diagram ID, name, or path for project inputs"
    )
    val_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output validation report as JSON",
    )
    val_parser.add_argument("-q", "--quiet", action="store_true", help="Minimal output")

    # Subcommand: daemon
    daemon_parser = subparsers.add_parser(
        "daemon", help="Run background worker daemon polling a work queue"
    )
    daemon_parser.add_argument(
        "--queue", required=True, help="Name of work queue to poll"
    )
    daemon_parser.add_argument(
        "--concurrency", type=int, default=1, help="Number of concurrent worker threads"
    )
    daemon_parser.add_argument(
        "--poll-interval", type=float, default=2.0, help="Polling interval in seconds"
    )
    daemon_parser.add_argument(
        "--max-tasks", type=int, help="Exit gracefully after processing N tasks"
    )
    daemon_parser.add_argument(
        "--max-memory-mb", type=int, help="Enforce memory quota in MB"
    )
    daemon_parser.add_argument("--db-path", help="Path to SQLite queue database")
    daemon_parser.add_argument(
        "--schedules",
        help="Path to a JSON file with cron schedules to enqueue (issue #818)",
    )
    daemon_parser.add_argument(
        "--queue-config",
        help="Path to a JSON file with per-queue dead-letter policies "
        "(auto_requeue/backoff_seconds/ttl_seconds/notify/webhook_url, issue #897); "
        "reloaded on file change",
    )
    daemon_parser.add_argument(
        "--schedule-state",
        help="Path to the schedule last-run state file "
        "(default: <schedules>.state.json next to the schedules file)",
    )
    daemon_parser.add_argument(
        "--no-adaptive-backoff",
        dest="adaptive_backoff",
        action="store_false",
        help="Disable adaptive idle backoff (fixed poll interval instead)",
    )
    daemon_parser.add_argument(
        "--backend",
        choices=["sqlite", "postgres"],
        default="sqlite",
        help="Queue backend: sqlite (embedded, default) or postgres "
        "(shared multi-node queue; requires --pg-dsn, issue #864)",
    )
    daemon_parser.add_argument(
        "--pg-dsn",
        help="Postgres DSN: required with --backend postgres (queue of "
        "record); with the default sqlite backend it only enables "
        "LISTEN/NOTIFY wakeup for instant pickup",
    )
    daemon_parser.add_argument(
        "--policy",
        help="Default permission policy manifest (JSON) for queue items without "
        "their own 'policy' payload entry (issue #844)",
    )
    daemon_parser.add_argument(
        "--orchestrator",
        help="Fleet orchestrator base URL for runner registration/heartbeat and "
        "named policy resolution (env: RPAFORGE_ORCHESTRATOR_URL; issues #924/#927)",
    )
    daemon_parser.add_argument(
        "--orchestrator-token",
        help="Bearer token for orchestrator registration and policy fetch (trigger scope; "
        "env: RPAFORGE_ORCHESTRATOR_TOKEN — separate from RPAFORGE_SERVE_TOKEN)",
    )
    daemon_parser.add_argument(
        "--orchestrator-heartbeat-interval",
        type=float,
        default=DEFAULT_HEARTBEAT_INTERVAL,
        help=f"Seconds between orchestrator heartbeats (default: {DEFAULT_HEARTBEAT_INTERVAL})",
    )
    daemon_parser.add_argument(
        "--ndjson", action="store_true", help="Stream daemon events in NDJSON"
    )
    daemon_parser.add_argument(
        "-q", "--quiet", action="store_true", help="Quiet daemon mode"
    )

    # Subcommand: serve
    serve_parser = subparsers.add_parser(
        "serve",
        help="HTTP control plane: health probe, queue metrics, webhook trigger",
    )
    serve_parser.add_argument(
        "--queue", required=True, help="Name of the work queue to accept triggers for"
    )
    serve_parser.add_argument(
        "--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)"
    )
    serve_parser.add_argument(
        "--port", type=int, default=8765, help="Bind port (default: 8765)"
    )
    serve_parser.add_argument("--db-path", help="Path to SQLite queue database")
    serve_parser.add_argument(
        "--backend",
        choices=["sqlite", "postgres"],
        default="sqlite",
        help="Queue backend for /trigger items (issue #864); postgres "
        "requires --pg-dsn or RPAFORGE_PG_DSN",
    )
    serve_parser.add_argument(
        "--pg-dsn",
        help="Postgres DSN, required with serve --backend postgres",
    )
    serve_parser.add_argument(
        "--schedules",
        help="Path to the daemon's schedules JSON file, enables the "
        "GET/PUT /schedules endpoints (issue #857)",
    )
    serve_parser.add_argument(
        "--queue-config",
        help="Path to a JSON file seeding per-queue dead-letter policies "
        "(issue #897); GET/PUT /queues/{name}/policy are always available",
    )
    serve_parser.add_argument(
        "--dead-letter-poll",
        type=float,
        default=5.0,
        help="Interval in seconds between dead-letter policy evaluations (default: 5)",
    )
    serve_parser.add_argument(
        "--logs-dir",
        help="Directory with per-run NDJSON log files written by the daemon "
        "(default: ~/.rpaforge/runs/logs, issue #857)",
    )
    serve_parser.add_argument(
        "--token-file",
        help="File with one TOKEN[:SCOPE] entry per line (scope: admin|"
        "trigger|read; bare entries are admin); hot-reloaded on change, "
        "rotates tokens without a restart (issue #908)",
    )
    serve_parser.add_argument(
        "--tls-certfile",
        help="TLS certificate chain; with --tls-keyfile enables https (issue #908)",
    )
    serve_parser.add_argument("--tls-keyfile", help="TLS private key (issue #908)")
    serve_parser.add_argument(
        "--allow-insecure",
        action="store_true",
        help="Explicitly allow a non-loopback bind without TLS (logged "
        "loudly; tokens cross the wire in clear text, issue #908)",
    )
    serve_parser.add_argument(
        "--require-auth-health",
        action="store_true",
        help="Require auth for /healthz and /metrics (default: open for "
        "LB probes with a shrunk payload, issue #908)",
    )
    serve_parser.add_argument(
        "--deny-cross-origin",
        action="store_true",
        help="Reject requests carrying an Origin header (strict "
        "cross-origin deny for browser-facing deployments, issue #908)",
    )
    serve_parser.add_argument(
        "--orchestrator",
        help="Fleet orchestrator base URL for named policy registry resolution "
        "in X-RPAForge-Policy (env: RPAFORGE_ORCHESTRATOR_URL; issue #927)",
    )
    serve_parser.add_argument(
        "--orchestrator-token",
        help="Bearer token (trigger scope) for policy fetches from the orchestrator "
        "(env: RPAFORGE_ORCHESTRATOR_TOKEN)",
    )
    serve_parser.add_argument(
        "--ndjson", action="store_true", help="Stream trigger events in NDJSON"
    )
    serve_parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress startup banner"
    )

    # Subcommand: diagnose (issue #906)
    diagnose_parser = subparsers.add_parser(
        "diagnose",
        help="AI failure diagnosis for one dead-letter queue item",
    )
    diagnose_parser.add_argument(
        "--item",
        required=True,
        help="Queue item id (must be in DeadLetter status)",
    )
    diagnose_parser.add_argument("--db-path", help="Path to SQLite queue database")
    diagnose_parser.add_argument(
        "--logs-dir",
        help="Directory with the item's NDJSON log (default: "
        "~/.rpaforge/runs/logs); the diagnosis artifact is written to "
        "<logs-dir>/diagnosis/",
    )
    diagnose_parser.add_argument(
        "--as-json", action="store_true", help="Print the diagnosis as JSON"
    )

    # Subcommand: mcp (issue #854)
    mcp_parser = subparsers.add_parser(
        "mcp",
        help="MCP server: expose RPAForge processes as agent-callable tools",
    )
    mcp_parser.add_argument(
        "--queue",
        default="default",
        help="Name of the work queue to run from (default: default)",
    )
    mcp_parser.add_argument("--db-path", help="Path to SQLite queue database")
    mcp_parser.add_argument(
        "--processes-dir",
        help="Directory scanned for runnable processes (default: cwd)",
    )
    mcp_parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="MCP transport: stdio (default) or streamable HTTP",
    )
    mcp_parser.add_argument(
        "--host", default="127.0.0.1", help="HTTP bind address (default: 127.0.0.1)"
    )
    mcp_parser.add_argument(
        "--port", type=int, default=8766, help="HTTP bind port (default: 8766)"
    )
    mcp_parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress startup banner"
    )

    # Subcommand: inspect
    inspect_parser = subparsers.add_parser(
        "inspect",
        help="Show metadata and verify integrity of a .forge package",
    )
    inspect_parser.add_argument("package", help="Path to a .forge package")
    inspect_parser.add_argument(
        "--json", dest="as_json", action="store_true", help="Print result as JSON"
    )

    # Subcommand: pack
    pack_parser = subparsers.add_parser(
        "pack",
        help="Bundle a project into a self-contained .forge distribution package",
    )
    pack_parser.add_argument(
        "source", help="Path to project directory containing .rpaforge or diagrams"
    )
    pack_parser.add_argument(
        "-o", "--output", required=True, help="Output .forge file path"
    )
    pack_parser.add_argument(
        "--no-validate", action="store_true", help="Skip pre-flight diagram validation"
    )
    pack_parser.add_argument(
        "--json", dest="as_json", action="store_true", help="Print result as JSON"
    )

    # Subcommand: test
    test_parser = subparsers.add_parser(
        "test",
        help="Run diagram test specs with activity mocking (issue #845)",
    )
    test_parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="A spec file or a directory scanned recursively for "
        "*.test.json specs (default: current directory)",
    )
    test_parser.add_argument(
        "--min-coverage",
        type=float,
        help="Global node-coverage threshold in percent; specs may override "
        "with their own min_coverage (exit 1 below threshold)",
    )
    test_parser.add_argument(
        "--junit",
        help="Write a JUnit XML report to this path",
    )
    test_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured JSON results",
    )
    test_parser.add_argument(
        "-q", "--quiet", action="store_true", help="Minimal output"
    )

    # Subcommand group: approvals
    approvals_parser = subparsers.add_parser(
        "approvals",
        help="Manage human-in-the-loop approval requests",
    )
    approvals_sub = approvals_parser.add_subparsers(
        dest="approvals_command", required=True
    )

    approvals_list = approvals_sub.add_parser(
        "list", help="List approval requests (newest first)"
    )
    approvals_list.add_argument(
        "--status",
        choices=[status.value for status in ApprovalStatus],
        help="Filter by request status",
    )
    approvals_list.add_argument(
        "--json", dest="as_json", action="store_true", help="Print requests as JSON"
    )

    approvals_approve = approvals_sub.add_parser(
        "approve", help="Approve a pending request by token"
    )
    approvals_approve.add_argument("token", help="Opaque approval token (UUID)")
    approvals_approve.add_argument(
        "--comment",
        nargs="?",
        const="",
        default="",
        help="Optional reviewer comment recorded with the decision",
    )
    approvals_approve.add_argument(
        "--json", dest="as_json", action="store_true", help="Print result as JSON"
    )

    approvals_reject = approvals_sub.add_parser(
        "reject", help="Reject a pending request by token"
    )
    approvals_reject.add_argument("token", help="Opaque approval token (UUID)")
    approvals_reject.add_argument(
        "--comment",
        nargs="?",
        const="",
        default="",
        help="Optional reviewer comment recorded with the decision",
    )
    approvals_reject.add_argument(
        "--json", dest="as_json", action="store_true", help="Print result as JSON"
    )

    # Subcommand: version
    ver_parser = subparsers.add_parser(
        "version", help="Print runner and engine version"
    )
    ver_parser.add_argument(
        "--json", dest="as_json", action="store_true", help="Print version as JSON"
    )

    return parser


def _test_command(args: argparse.Namespace) -> int:
    """Handle the ``rpaforge-runner test`` subcommand (issue #845)."""
    from rpaforge.testing import SpecError, build_junit_xml, discover_specs, run_specs

    min_coverage: float | None = args.min_coverage

    try:
        specs = discover_specs(args.path)
    except SpecError as error:
        _print_payload(
            {"status": "ERROR", "error": f"spec discovery failed: {error}"},
            args.as_json,
        )
        return int(RunExitCode.VALIDATION_FAILURE)

    if not specs:
        _print_payload(
            {"status": "ERROR", "error": f"no test specs found under {args.path}"},
            args.as_json,
        )
        return int(RunExitCode.VALIDATION_FAILURE)

    results = run_specs(specs, min_coverage_default=min_coverage)
    failed = [r for r in results if not r.passed]

    if args.junit:
        junit_path = Path(args.junit).expanduser()
        junit_path.parent.mkdir(parents=True, exist_ok=True)
        junit_path.write_text(build_junit_xml(results), encoding="utf-8")

    if args.as_json:
        print(
            json.dumps(
                {
                    "status": "FAILED" if failed else "PASSED",
                    "total": len(results),
                    "failed": len(failed),
                    "results": [r.to_dict() for r in results],
                    "junit_path": args.junit,
                },
                ensure_ascii=False,
            )
        )
        return (
            int(RunExitCode.EXECUTION_FAILURE) if failed else int(RunExitCode.SUCCESS)
        )

    for result in results:
        marker = "PASS" if result.passed else "FAIL"
        print(f"[{marker}] {result.name} ({result.diagram})")
        if result.error:
            print(f"    ERROR: {result.error}")
        for failure in result.failures:
            print(f"    - {failure}")
        print(
            f"    coverage: {result.coverage:.1f}% "
            f"({len(result.visited_nodes)}/{len(result.total_nodes)} nodes), "
            f"{result.elapsed_ms}ms"
        )
    if args.junit:
        print(f"JUnit XML written to {args.junit}")
    summary = f"{len(results) - len(failed)}/{len(results)} specs passed"
    print(("FAILED: " if failed else "OK: ") + summary)
    return int(RunExitCode.EXECUTION_FAILURE) if failed else int(RunExitCode.SUCCESS)


def _pack_command(args: argparse.Namespace) -> int:
    from rpaforge.packaging import ForgePackageBuilder, ForgePackageValidationError

    builder = ForgePackageBuilder(validate_diagrams=not args.no_validate)
    try:
        output = builder.build_from_directory(args.source, args.output)
        if args.as_json:
            print(json.dumps({"status": "SUCCESS", "package_path": str(output)}))
        else:
            print(f"Created package: {output}")
        return 0
    except ForgePackageValidationError as error:
        if args.as_json:
            print(json.dumps({"status": "ERROR", "error": str(error)}))
        else:
            print(f"Packaging validation error: {error}", file=sys.stderr)
        return int(RunExitCode.VALIDATION_FAILURE)
    except Exception as error:
        if args.as_json:
            print(json.dumps({"status": "ERROR", "error": str(error)}))
        else:
            print(f"Failed to create package: {error}", file=sys.stderr)
        return int(RunExitCode.EXECUTION_FAILURE)


def main(argv: Sequence[str] | None = None) -> int:
    """Main CLI entrypoint."""
    parser = create_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        return _run_command(args)
    if args.command == "validate":
        return _validate_command(args)
    if args.command == "daemon":
        return _daemon_command(args)
    if args.command == "pack":
        return _pack_command(args)
    if args.command == "inspect":
        return _inspect_command(args)
    if args.command == "approvals":
        return _approvals_command(args)
    if args.command == "test":
        return _test_command(args)
    if args.command == "version":
        return _version_command(args)
    if args.command == "serve":
        return _serve_command(args)
    if args.command == "diagnose":
        return _diagnose_command(args)
    if args.command == "mcp":
        return _mcp_command(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
