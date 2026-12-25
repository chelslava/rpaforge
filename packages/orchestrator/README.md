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

### Environment variables

- `RPAFORGE_ORCHESTRATOR_DSN` / `RPAFORGE_PG_DSN` — fallback for `--dsn`.
- `RPAFORGE_ORCHESTRATOR_TOKEN` — fallback for `--token` (and the daemon's
  `--orchestrator-token`).
