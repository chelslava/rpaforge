# rpaforge-orchestrator

Optional fleet control-plane service for RPAForge (ADR-008, issue #923).

- **Dependency direction:** `orchestrator -> core` only. `rpaforge-core`,
  `rpaforge-libraries` and Studio never import this package; single-host and
  shared-database topologies work without it.
- **Stack:** stdlib `ThreadingHTTPServer` + `ssl` reusing the `serve` security
  posture (`TokenRegistry`, scopes `admin`/`trigger`/`read`, hot-reload,
  per-IP auth-failure rate limiting, TLS required for non-loopback binds).
  No FastAPI, no Redis — the only runtime dependencies are `rpaforge-core`
  and the PostgreSQL driver (`psycopg`).
- **Storage:** namespaced `orchestrator_*` tables in the **same PostgreSQL
  database** as the work queue. There is no SQLite control-plane.
- **Leader election:** session-level PostgreSQL advisory locks
  (`pg_try_advisory_lock` on a dedicated autocommit connection). N
  orchestrator processes against one DSN elect exactly one leader; when the
  leader stops or its session drops, PostgreSQL releases the lock and a
  follower takes over.

## Install

```bash
uv pip install -e packages/orchestrator
```

## Run

```bash
rpaforge-orchestrator \
  --dsn "postgresql://rpaforge:secret@db.internal:5432/rpaforge" \
  --host 127.0.0.1 --port 8770 \
  --token-file ./orchestrator-tokens.txt
```

Non-loopback binds (`--host 0.0.0.0`) refuse to start without
`--tls-certfile` + `--tls-keyfile` unless `--allow-insecure` is passed
explicitly (bearer tokens would cross the wire in clear text).

### Endpoints

- `GET /healthz` — liveness probe (open for load balancers with a minimal
  body; `--require-auth-health` requires `read` scope for full details).
- `GET /metrics` — leader-election, control-plane and runner counters
  (`read` scope for details).
- `GET /orchestrator/v1/status` — control-plane status (`read` scope).
- `POST /orchestrator/v1/register` — daemon registration/heartbeat upsert
  (`trigger` or `admin` scope). Body: `{"id", "host", "queue", "version",
  "capabilities": {"backend", "otel", "mcp", ...}}`; preserves `first_seen`
  and refreshes `last_seen`.
- `GET /orchestrator/v1/runners` — fleet runner registry (`read` scope).
  Runners whose `last_seen` is older than `--runner-stale-after-sec`
  (default `90`) drop out unless `?include_dead=1` is passed.
- `GET /orchestrator/v1/schedules` — list server-side cron schedules
  (`read` scope).
- `PUT /orchestrator/v1/schedules/{name}` — validate and upsert one schedule
  (`admin` scope). Body: `{"queue", "cron", "diagram_path", "variables"?,
  "priority"?, "reference"?, "missed_run_policy"?}`.
- `DELETE /orchestrator/v1/schedules/{name}` — remove a schedule (`admin`
  scope; `404` when absent). `/schedules[/{name}]` is accepted as an alias
  for existing Control Tower clients.
- `GET /orchestrator/v1/policies` — list named permission policies (`read`
  scope, also available to `trigger`/`admin`). Alias: `GET /policies`.
- `POST /orchestrator/v1/policies` and
  `PUT /orchestrator/v1/policies/{name}` — create or update a policy (`admin`
  scope). `version` starts at `1` and increments on update. Body is the
  policy manifest (`filesystem`/`network`/`process`/`environment`) or
  `{"name"?, "manifest": {...}}`.
- `GET /orchestrator/v1/policies/{name}` — fetch one policy record (`trigger`
  or `admin` scope, for runners); `404` when absent.
- `DELETE /orchestrator/v1/policies/{name}` — remove a policy (`admin`
  scope); `404` when absent. Policy mutations emit audit events with the
  principal identity, and `GET /metrics` reports `policies.total`.

Tokens come from `--token` (`RPAFORGE_ORCHESTRATOR_TOKEN`) and/or
`--token-file` with one entry per line (`admin` | `trigger` | `read`;
bare entries are `admin`), hot-reloaded on change. Named principals with
per-queue grants use `TOKEN:IDENTITY:SCOPE[:QUEUE,QUEUE...]` (issue #926):
schedule PUT/DELETE is grant-checked against the target queue (403 naming
the queue when denied), and the identity appears in NDJSON audit events
and the authenticated `/healthz` payload.

### Server-side schedules (single enqueuer)

Schedules live in `orchestrator_schedules` and their last-enqueued cursors in
`orchestrator_schedule_state` in the same PostgreSQL database — no same-host
JSON/state files. Only the advisory-lock **leader** evaluates schedules
(`--schedule-poll-interval`, default `5s`; `0` disables the loop), and every
due window `(last_enqueued, now]` is claimed with a single atomic monotonic
upsert before enqueueing via `PostgreSQLQueueStore` — N orchestrators (or N
daemons) never double-fire a due occurrence. Cron syntax, `skip`/`catch_up`
semantics, and the `10000`-occurrence catch-up bound are shared verbatim with
`rpaforge.runner.schedules`.

Use `--schedules-file ./schedules.json` to seed/upsert a JSON array of specs
(each with a `"queue"` key) on startup. On fleet daemons registered with
`--orchestrator`, local `daemon --schedules` logs a deprecation warning;
single-host `daemon --schedules` without `--orchestrator` is unchanged.

### Daemon registration

Point any `rpaforge-runner daemon` (SQLite or Postgres queue) at the
orchestrator with its own `trigger`-scoped token — never `RPAFORGE_SERVE_TOKEN`:

```bash
rpaforge-runner daemon --queue jobs --backend postgres \
  --pg-dsn "postgresql://rpaforge:secret@db.internal:5432/rpaforge" \
  --orchestrator "https://orch.internal:8770" \
  --orchestrator-token "$DAEMON_TRIGGER_TOKEN"
```

Flags / env: `--orchestrator` (`RPAFORGE_ORCHESTRATOR_URL`),
`--orchestrator-token` (`RPAFORGE_ORCHESTRATOR_TOKEN`), and
`--orchestrator-heartbeat-interval` (default `30s`). Without `--orchestrator`
the daemon behaves exactly as before; heartbeat failures log a warning and
retry without interrupting queue processing.

### Named policy distribution

`orchestrator_policies` (`name` → `manifest`, `version`, `updated_at`) removes
the host-local-file assumption of `X-RPAForge-Policy` (ADR-008 block 3,
issue #927). Manifests are validated with `rpaforge.core.policy.Policy.from_dict`
— the same rules and error taxonomy as `load_policy_file`.

- `serve` started with `--orchestrator <url>` and `--orchestrator-token`
  (or `RPAFORGE_ORCHESTRATOR_URL` / `RPAFORGE_ORCHESTRATOR_TOKEN`) resolves a
  registry **name** in `X-RPAForge-Policy` eagerly and enqueues the manifest
  **dict** in `payload["policy"]`. Paths (`.json`/`.yaml`/`.yml`, slashes, or
  leading `.`) keep the old local-file validation and string payload.
  Unconfigured/unreachable orchestrator returns `503`; unknown or invalid
  policy returns `400` and nothing is enqueued. `serve` also exposes
  `GET /policies` (`read` scope, `501` when no registry is configured) for
  Studio Control Tower's read-only policy picker on trigger.
- A `daemon` given a queue item whose `payload["policy"]` is a bare registry
  **name** fetches it from the same orchestrator connection settings. Fetches
  use a bounded in-memory TTL cache (default `60s`); a cache miss or expired
  entry while the orchestrator is unreachable marks the item failed **before**
  any process execution starts (fail-closed). Inline manifest dicts (injected
  by `serve`) and local file paths run without a registry fetch.

### Environment variables

- `RPAFORGE_ORCHESTRATOR_DSN` / `RPAFORGE_PG_DSN` — fallback for `--dsn`.
- `RPAFORGE_ORCHESTRATOR_TOKEN` — fallback for `--token` (and the daemon's
  `--orchestrator-token`).
