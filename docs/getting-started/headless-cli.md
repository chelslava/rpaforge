# Headless CLI & Unattended Robot Runner

RPAForge provides two command-line tools for running workflows without the Electron Studio UI:
1. `rpaforge`: General-purpose CLI for running processes, linting, and inspecting diagrams.
2. `rpaforge-runner`: Dedicated unattended robot daemon and runner designed for Docker containers, Linux servers, Windows Task Scheduler, and CI/CD pipelines.

---

## 1. Running Workflows (`rpaforge run` & `rpaforge-runner run`)

Execute `.process` files, `.rpaforge` project archives, unpacked project folders, or `.forge` sealed packages:

```bash
# Run a process file
rpaforge-runner run ./processes/invoice.process

# Run a sealed package with JSON output
rpaforge-runner run ./invoice_automation.forge --json

# Run with input variables and bounded timeout
rpaforge-runner run ./project.rpaforge --var environment=production --var batch_size=50 --timeout 300
```

### Passing Input Variables & Secrets

- **Variables (`--var NAME=VALUE`)**: Automatically coerces JSON literals (`true`, `42`, `{"key": "value"}`) while preserving strings.
- **Environment Secrets (`--secret-env NAME=ENV_VAR`)**: Maps process secrets to environment variables without printing them to console or audit logs.

```bash
RPA_API_KEY="..." rpaforge-runner run ./invoice.process --secret-env api_key=RPA_API_KEY --json
```

### Masked Run Logs (issue #907)

Everything the runner prints to the console and writes to per-run NDJSON
files (`~/.rpaforge/runs/logs/<run_id>.ndjson`) passes through a secret
masking choke point before any write:

- values passed via `--secret-env`, looked up by the Credentials library,
  or declared through `RPAFORGE_SECRET_*` environment variables (plus the
  built-in `RPAFORGE_LLM_API_KEY` / `RPAFORGE_SERVE_TOKEN` /
  `RPAFORGE_CHECKPOINT_KEY`) are replaced with `[REDACTED]`;
- high-confidence secret shapes — `Bearer` tokens, `authorization`
  headers, `password=...` assignments, URL userinfo credentials — are
  masked even without registration;
- event fields whose name itself denotes a secret (`api_key`,
  `db_password`, `access_token`, ...) have their whole value redacted.

The `serve` logs endpoint (`GET /runs/{id}/logs`) tails the same masked
files, so secrets that reach an event payload never leave the machine in
clear text over HTTP. For debugging only, `RPAFORGE_LOG_UNMASKED=1`
disables masking and prints a warning banner once per run — never use it
in production.

### Serve Hardening (issue #908)

`rpaforge-runner serve` ships with layered hardening; everything is
fail-closed and backward compatible with the single-token setup:

- **TLS** — `--tls-certfile`/`--tls-keyfile` wrap the server socket and
  the banner switches to `https://`. A non-loopback bind without TLS is
  **refused** unless `--allow-insecure` is passed explicitly (logged
  loudly — bearer tokens would cross the wire in clear text).
- **Scoped tokens + rotation** — `--token-file` accepts one entry per
  line (`admin` | `trigger` | `read`; bare entries are admin, so the
  pre-#908 single token keeps working). `read` covers the observation
  surface (`/runs*`, `/queues/*`, `/schedules` GETs), `trigger`
  covers `POST /trigger`, `admin` covers mutations (cancel, requeue,
  schedule PUT/DELETE). Entries may also name the principal and restrict
  it to specific work queues (issue #926):
  `TOKEN:IDENTITY:SCOPE[:QUEUE,QUEUE...]` — e.g. `ci-key:ci-bot:trigger:jobs,nightly`.
  Queue operations (list/requeue/trigger/diagnose) outside the granted
  queues answer `403` naming the queue, and the denied queue never burns
  the auth-failure budget. The identity surfaces in NDJSON audit events,
  serve logs, and the authenticated `/healthz` payload (visible in
  Control Tower). The file is hot-reloaded on change — rotate tokens
  without a restart; a malformed rotated-in file keeps the last-good
  entries.
- **Auth-failure rate limiting** — per-source-IP token bucket over failed
  authorizations; an exhausted bucket answers `429` + `Retry-After`
  before any auth verdict. Successful auth resets the bucket, so normal
  clients are unaffected.
- **CORS deny-by-default** — no `Access-Control-Allow-*` header is ever
  emitted, `Vary: Origin` is set on every response, `OPTIONS` is
  rejected. JSON bodies force browser preflights, which fail without
  ACAO — the Electron `net.fetch` proxy is the only sanctioned browser
  context. For hardened browser-facing deployments `--deny-cross-origin`
  additionally rejects any request carrying an `Origin` header.
- **Health endpoints** — `/healthz` and `/metrics` stay open for LB
  probes by default with a shrunk anonymous payload; `--require-auth-health`
  requires a `read`-scoped token for both.

```bash
rpaforge-runner serve --host 0.0.0.0   --tls-certfile /etc/rpaforge/serve.pem --tls-keyfile /etc/rpaforge/serve.key   --token-file /etc/rpaforge/serve-tokens
```


### Exit Codes & Machine-Readable Output

Exit codes are deterministic:
- `0`: Success
- `1`: Execution failure (activity threw an unhandled exception)
- `2`: Validation failure (broken connection or missing parameters)
- `3`: Cancellation or timeout reached
- `4`: Configuration / input arguments error

With `--json`, stdout returns a structured JSON summary:
```json
{
  "run_id": "run-a1b2c3d4",
  "status": "success",
  "elapsed_sec": 4.12,
  "audit_path": "/var/log/rpaforge/runs/run-a1b2c3d4.jsonl",
  "output_variables": {
    "processed_count": 42
  }
}
```

---

## 2. HTTP Control Plane (`rpaforge-runner serve`)

Expose a small localhost REST surface for health probes, queue metrics and webhook-triggered runs. Triggered items are enqueued into the same SQLite work queue the daemon polls (`rpaforge-runner daemon --queue <name>`), so pair the two commands:

```bash
# Terminal 1: worker consuming the queue
rpaforge-runner daemon --queue jobs --db-path ./queue.db

# Terminal 2: control plane accepting triggers for the same queue
set RPAFORGE_SERVE_TOKEN=secret-bearer-token
rpaforge-runner serve --queue jobs --db-path ./queue.db --port 8765
```

The server binds to `127.0.0.1` by default (`--host`/`--port` to override). The trigger endpoint stays disabled until `RPAFORGE_SERVE_TOKEN` is set (fail-closed).

### Endpoints

- `GET /healthz` — liveness probe (unauthenticated): `{"status": "ok", "queue": "jobs", "uptime_sec": 12.5}`.
- `GET /metrics` — work-queue status counters (unauthenticated): `{"queue": "jobs", "stats": {"New": 2, "In Progress": 1, ...}}`.
- `POST /trigger` — enqueue a run; requires `Authorization: Bearer <token>` (or `X-Auth-Token`):

```bash
curl -X POST http://127.0.0.1:8765/trigger \
  -H "Authorization: Bearer $RPAFORGE_SERVE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"diagram_path": "processes/invoice.process", "variables": {"env": "prod"}, "reference": "INV-101", "priority": "High"}'
```

Returns `202 {"status": "queued", "item_id": "..."}`. The daemon picks the item up and executes the diagram; statuses are observable via `GET /metrics`. Errors: `400` invalid body, `401` bad token, `403` trigger disabled (no token configured), `404` unknown path, `405` wrong method, `413` body over 1 MB.

### Serve API v2 — Runs, Logs, Cancel, Schedules (issue #857)

Every endpoint below is Bearer-token authenticated with the same fail-closed mechanism as `POST /trigger` (401 with a wrong token, 403 when `RPAFORGE_SERVE_TOKEN` is unset). Unknown paths behind the auth gate return 404 only for authenticated callers.

- `GET /runs?limit=&status=` — recent runs, newest first (max `limit=100`). Each entry: `item_id`, `run_id`, `diagram_path`, `status` (`running` / `success` / `failed` / `cancelled`), `exit_code`, `started_at`, `finished_at`, `audit_path`, `error`. `status` filters by run status.
- `GET /runs/{item_id}` — one run plus per-step timing (`steps[]`) extracted from the run's audit file, once the run has finished and written it.
- `GET /runs/{item_id}/logs?tail=N` — last `N` lines (default 200, max 5000) of the run's NDJSON event log. Add `&follow=1` to stream appended lines (`application/x-ndjson`) until the run finishes or the client disconnects.
- `POST /runs/{item_id}/cancel` — cancel a run:
  - queued (`New`/`Retried`) → `200 {"stage": "before_pickup"}` — it will never execute;
  - running (`InProgress`) → `202 {"stage": "cooperative"}` — the daemon's cancel watcher flags the run and interrupts it cooperatively;
  - finished → `409`; unknown id → `404`.
- `GET /schedules` — validated list of cron schedules (see section 3); only available when the server was started with `--schedules`, otherwise `501`.
- `PUT /schedules/{name}` — validate and upsert one schedule into the schedules file; the daemon hot-reloads the file within one poll tick, so no daemon restart is needed. Body: the same fields as a schedules-file entry (`name` in the path must match `name` in the body when present). `400` on validation errors.
- `GET /policies` — read-only list of policy summaries (`name`, `version`, `updated_at`) from the orchestrator policy registry when `serve` was started with `--orchestrator`; otherwise `501`. Requires `read` scope (or higher). Studio Control Tower uses this list for its trigger policy picker.

```bash
TOKEN="Authorization: Bearer $RPAFORGE_SERVE_TOKEN"

# watch the queue for runs
curl -H "$TOKEN" "http://127.0.0.1:8765/runs?limit=10&status=running"

# live-tail a running execution
curl -H "$TOKEN" "http://127.0.0.1:8765/runs/<item_id>/logs?tail=50&follow=1"

# stop a runaway run
curl -X POST -H "$TOKEN" "http://127.0.0.1:8765/runs/<item_id>/cancel"

# manage schedules remotely
curl -H "$TOKEN" "http://127.0.0.1:8765/schedules"
curl -X PUT -H "$TOKEN" -H "Content-Type: application/json" \
  "http://127.0.0.1:8765/schedules/nightly" \
  -d '{"cron": "0 2 * * *", "diagram_path": "processes/backup.process"}'
```

The daemon writes one NDJSON log file per run into `~/.rpaforge/runs/logs/` (`--logs-dir` on `serve` points elsewhere when the daemon runs on another host). The runs/log/cancel surface works with both the SQLite and the Postgres queue backend (issue #887); a store without the surface answers `501`.

Pair the server with a schedules-enabled daemon for full remote management:

```bash
rpaforge-runner daemon --queue jobs --db-path ./queue.db --schedules ./schedules.json
rpaforge-runner serve  --queue jobs --db-path ./queue.db --schedules ./schedules.json
```

---

### Dead-letter policies (issue #897)

A dead-lettered item no longer has to wait for a human requeue. Each queue store
(SQLite and PostgreSQL parity) persists a per-queue dead-letter policy:

- `auto_requeue` (int, default `0`): how many times a DeadLetter item is
  automatically requeued to `New` before being left dead permanently. The item
  tracks `dl_requeue_count` separately from the normal per-run `retry_count`.
- `backoff_seconds` (number, default `60`): base backoff before an auto-requeued
  item becomes eligible for pickup (exponential per auto-requeue, capped at 1h,
  stored as `defer_until`).
- `ttl_seconds` (positive number or `null`, default `null`): after this many
  seconds in `DeadLetter` (measured from `dead_lettered_at`, falling back to
  `updated_at` for legacy rows) the item transitions to the terminal `Expired`
  status — visible in `/queues/{name}/items?status=Expired`, `/metrics` stats and
  a `dead_letter_expired` NDJSON event. `Successful` and other non-dead-letter
  items are never touched.
- `notify` (bool, default `false`) and `webhook_url` (string or `null`): on a
  transition into `DeadLetter` the engine emits a `dead_letter_notification`
  NDJSON event and increments the `rpaforge.queue.dead_letter` OTel counter; when
  `webhook_url` is set it also delivers a JSON webhook via the Notifications
  library `WebhookTransport` (SSRF guard and secret-masking intact). Setting
  `webhook_url` implies notification even with `notify: false`. Notification
  rights are claimed atomically (`dl_notified`) in the store, so the evaluator
  loop, serve background loop and multiple workers never re-send for the same
  dead-letter episode; each new transition notifies at most once.

Configure via either channel (both write to the shared store table, so serve and
daemons over the same SQLite file or PostgreSQL DSN agree immediately):

- `rpaforge-runner daemon --queue jobs --queue-config ./queue-config.json` — JSON
  file `{"queues": {"jobs": {"auto_requeue": 2, "backoff_seconds": 30, "ttl_seconds": 86400, "notify": true, "webhook_url": "https://..."}}}`
  (or a flat `{"jobs": {...}}` mapping). Hot-reloaded on file change. `serve`
  accepts the same `--queue-config` to seed policies and runs a background
  evaluator every `--dead-letter-poll` seconds (default `5`).
- Serve REST endpoints (`read` scope for GETs, `admin` for PUT/DELETE, per-queue
  grants enforced; `webhook_url` is never logged in audit events):
  - `GET /queues/{name}` — queue `stats`, effective `policy`, `policy_configured`
    flag and a `dead_letter` summary (`count`, `expired`, `auto_requeue_limit`).
  - `GET /queues/{name}/policy` — `{"policy": {...}, "configured": bool}`.
  - `PUT /queues/{name}/policy` — validate and upsert policy (400 on invalid
    fields or unknown keys).
  - `DELETE /queues/{name}/policy` — remove the policy (back to manual requeue only).

Control Tower → Queues shows the policy form (view/edit/save/clear), `Expired`
counts and per-item auto-requeue / notified badges.

## 3. Cron-Scheduled Execution (`rpaforge-runner daemon --schedules`)

The worker daemon can also fire runs on cron schedules. Give it a JSON file of schedule entries — each cron slot enqueues the diagram into the daemon's work queue, and the daemon executes it like any other item:

```json
[
  {
    "name": "invoices-morning",
    "cron": "30 9 * * 1-5",
    "diagram_path": "processes/invoices.process",
    "variables": {"env": "prod"},
    "priority": "High",
    "reference": "morning-batch",
    "missed_run_policy": "catch_up"
  }
]
```

```bash
rpaforge-runner daemon --queue jobs --db-path ./queue.db \
  --schedules ./schedules.json
```

Fields: `name` (unique), `cron` (standard 5-field: minute hour day-of-month month day-of-week; `*`, lists, ranges and steps are supported; day-of-week accepts 0-6 with 7 as Sunday), `diagram_path`, optional `variables`, `reference`, `priority` (`High`/`Normal`/`Low`), and `missed_run_policy`.

Evaluation is wall-clock in the daemon's local timezone (ICU/zoneinfo aware). A slot that falls into a DST spring-forward gap does not fire that day; fall-back overlap fires once.

### Missed-Run Policy

What happens to occurrences missed while the daemon was down:

- `skip` *(default)* — enqueue only the latest due occurrence, once.
- `catch_up` — enqueue every missed occurrence since the last one.

Last-run positions are persisted to `<schedules>.state.json` (override with `--schedule-state`), so restarting the daemon neither double-fires nor loses the catch-up position. A freshly started daemon fires from the next cron slot onwards — it does not replay history.

---

## Idle Backoff & Instant Pickup

The daemon does not burn CPU while idle. After consecutive empty polls the sleep between polls grows adaptively from `poll_interval / 2` up to 7 seconds (1.5x per empty poll); any delivered item resets the schedule. Disable it with `--no-adaptive-backoff` to restore the historical fixed interval.

For Postgres queues, add `--pg-dsn` to enable **LISTEN/NOTIFY instant pickup**: every enqueue issues a `NOTIFY rpaforge_queues` (with the queue name as payload) inside the enqueue transaction, a dedicated listener connection wakes the daemon immediately, and polling continues as a fallback. Enqueue → pickup latency drops from the backoff cap to milliseconds.

```bash
rpaforge-runner daemon --queue jobs --pg-dsn "postgresql://user:pass@host/db"
```

The listener survives connection drops (automatic reconnect); if the notification path is broken the daemon simply keeps polling.

## 4. Shared Postgres Queue Backend (`--backend postgres`, issue #864)

By default the daemon and `serve` use an **embedded SQLite** queue — one
node, local durability. For multi-node setups run every worker against the
same Postgres queue; items enqueued by any producer are picked up by whichever
daemon is idle, and durability lives in Postgres:

```bash
rpaforge-runner daemon --queue jobs --backend postgres     --pg-dsn "postgresql://user:pass@host/db"
# or: export RPAFORGE_PG_DSN=... and omit --pg-dsn
```

- The DSN is validated **eagerly at startup** (a real probe query); a bad or
  unreachable DSN stops the daemon with `CONFIGURATION_ERROR` instead of
  failing mid-run.
- `GET /healthz` reports the active backend (`"queue_backend": "postgres"`),
  `GET /metrics` works against the Postgres store; `serve --backend postgres`
  enqueues `/trigger` items into the same shared queue.
- `--pg-dsn` **with the default sqlite backend** only enables LISTEN/NOTIFY
  instant pickup (see above) — the queue of record stays local SQLite. The
  daemon warns loudly about that configuration; use `--backend postgres`
  when you want Postgres to be the queue.
- Requires `psycopg2` (or `psycopg`): `pip install psycopg2-binary`.

```bash
rpaforge-runner serve --queue jobs --backend postgres     --pg-dsn "postgresql://user:pass@host/db"
# trigger auth: export RPAFORGE_SERVE_TOKEN=... (as with the sqlite backend)
```

### Runs API & Multi-Studio Topology (issue #887)

The full serve API v2 surface — `GET /runs`, `GET /runs/{id}`,
`GET /runs/{id}/logs`, `POST /runs/{id}/cancel` — works against the Postgres
backend exactly as against SQLite (same payload shapes; `run_records` and the
cooperative `cancel_requested` flag live in the shared database). This
unlocks **multi-machine visibility without a standalone orchestrator**:

```
[Studio A]──(HTTP)──►[serve --backend postgres]──┐
[Studio B]──(HTTP)──►[serve --backend postgres]──┼──►[PostgreSQL]◄──┐
                                                 │                  │
[rdaemon host 1]──rpaforge-runner daemon --backend postgres --pg-dsn ─┤
[rdaemon host 2]──rpaforge-runner daemon --backend postgres --pg-dsn ─┘
```

- Two (or more) Studio instances pointed at two serve hosts sharing one
  Postgres database see each other's runs, logs and schedules — trigger from
  one, observe from another.
- `POST /runs/{id}/cancel` works cross-host: a cancel request written by one
  serve host is picked up by whichever daemon currently runs the item
  (cooperative cancel watcher, sub-second latency).
- Per-run NDJSON logs still live on the **daemon host** that executed the
  run (`~/.rpaforge/runs/logs/{item_id}.ndjson`); each serve host serves the
  logs of the runs executed on its own machine.
- The SQLite and Postgres run-record payloads are shape-identical, so the
  Control Tower panel works unchanged against either backend.


---

## 4. Project Packaging (`rpaforge-runner pack`)

Bundle an entire automation project into a tamper-evident, portable `.forge` package:

```bash
rpaforge-runner pack ./my-project-dir --output ./dist/invoice_bot.forge
```

- Verifies diagram semantic validity via `ProcessValidator` before packing.
- Generates SHA-256 manifest and integrity signature.
- Produces a single deployable artifact ready for distribution.

---

## 5. Package Inspection (`rpaforge-runner inspect`)

Inspect metadata, entry-point diagrams, variable definitions, and signature of a `.forge` package:

```bash
rpaforge-runner inspect ./dist/invoice_bot.forge
```

---

## 6. Deployment Guides

### Docker Container

```dockerfile
FROM python:3.12-slim
WORKDIR /app

RUN pip install --no-cache-dir rpaforge-core rpaforge-libraries[web,dataframes]

COPY ./dist/invoice_bot.forge /app/workflow.forge

ENTRYPOINT ["rpaforge-runner", "run", "/app/workflow.forge", "--json"]
```

### Windows Task Scheduler / Cron

Configure the action to run `rpaforge-runner.exe run C:\Automations\workflow.forge --json` and inspect exit code `0` for success monitoring.

---

## 7. Fleet Control Plane (`rpaforge-orchestrator`, ADR-008)

For fleets that need a single coordination point across runner hosts, the
optional `rpaforge-orchestrator` package (issue #923) provides a standalone
control-plane service. It is **not** required for single-host runs or the
shared-Postgres multi-Studio topology above, and `rpaforge-core` / Studio
never import it.

- **Stack:** stdlib `ThreadingHTTPServer` + TLS with the exact `serve`
  security posture (`--token` / `--token-file` with `admin`/`trigger`/`read`
  scopes, named principals and per-queue grants — issue #926, hot-reload,
  per-IP auth-failure rate limiting, deny-by-default
  CORS, and refusal to bind non-loopback without TLS unless
  `--allow-insecure` is passed). No FastAPI or Redis.
- **Storage:** namespaced `orchestrator_*` tables created additively in the
  **same PostgreSQL database** as the queue (`--dsn` /
  `RPAFORGE_ORCHESTRATOR_DSN` / `RPAFORGE_PG_DSN`). There is no SQLite
  control-plane.
- **Leader election:** running N orchestrator processes against one DSN
  elects exactly one leader via a session-level PostgreSQL advisory lock
  (`--leader-lock-key`, `--leader-poll-interval`). If the leader stops or its
  database session drops, PostgreSQL releases the lock and a follower takes
  over; `GET /healthz` and `GET /metrics` report `is_leader`.

```bash
uv pip install -e packages/orchestrator

rpaforge-orchestrator \
  --dsn "postgresql://rpaforge:secret@db.internal:5432/rpaforge" \
  --host 127.0.0.1 --port 8770 \
  --token-file ./orchestrator-tokens.txt

curl -s http://127.0.0.1:8770/healthz
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8770/orchestrator/v1/status
```

### Runner registration & fleet registry (issue #924)

Daemons opt in to registration with `--orchestrator <url>` and a dedicated
`trigger`-scoped credential (`--orchestrator-token` or
`RPAFORGE_ORCHESTRATOR_TOKEN` — never `RPAFORGE_SERVE_TOKEN`). SQLite-backed
daemons register over HTTP just like Postgres-backed ones; the registry lives
only in PostgreSQL (`orchestrator_runners`).

- The daemon sends an immediate `POST /orchestrator/v1/register` on startup
  and refreshes `last_seen` every `--orchestrator-heartbeat-interval`
  (default `30s`), reporting `host`, `queue`, `version`, and `capabilities`
  (`backend`, `otel`, `mcp`, `concurrency`, `pid`). Heartbeat failures log a
  warning and retry without stopping queue processing. Without
  `--orchestrator` the daemon is unchanged.
- `GET /orchestrator/v1/runners` (`read` scope) returns live runners
  (`total`, `alive`, `runners[]`); entries whose `last_seen` exceeds
  `--runner-stale-after-sec` (default `90s`) drop out unless
  `?include_dead=1` is passed. `GET /metrics` exposes `runners.{total,alive}`.

```bash
rpaforge-runner daemon --queue jobs \
  --orchestrator "http://127.0.0.1:8770" \
  --orchestrator-token "$DAEMON_TRIGGER_TOKEN"

curl -s -H "Authorization: Bearer $READ_TOKEN" \
  http://127.0.0.1:8770/orchestrator/v1/runners
```

### Server-side schedule ownership (issue #925)

Running `rpaforge-runner daemon --schedules` on N daemons sharing one queue
double-fires every due cron slot (each daemon keeps a local state file). The
orchestrator owns fleet schedules server-side instead:

- Specs (`orchestrator_schedules`) and last-enqueued cursors
  (`orchestrator_schedule_state`) live in the shared PostgreSQL database —
  mutating schedules no longer requires same-host filesystem access.
- Only the advisory-lock **leader** ticks (`--schedule-poll-interval`,
  default `5s`), and each window `(last_enqueued, now]` is claimed by an
  atomic monotonic upsert before items are enqueued into the target `queue`
  via `PostgreSQLQueueStore`. Cron validation, `skip` / `catch_up` behavior,
  and the `10000`-occurrence catch-up cap are identical to single-host
  `daemon --schedules`.
- Manage schedules over HTTP with `GET /orchestrator/v1/schedules` (`read`)
  and `PUT` / `DELETE /orchestrator/v1/schedules/{name}` (`admin`), or seed a
  JSON file (with `"queue"` per entry) via `--schedules-file` at startup.
  `GET`/`PUT`/`DELETE /schedules[/{name}]` work as Control Tower-compatible
  aliases.

```bash
curl -s -X PUT -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"queue":"jobs","cron":"30 9 * * 1-5","diagram_path":"processes/invoices.process","variables":{"env":"prod"},"missed_run_policy":"catch_up"}' \
  http://127.0.0.1:8770/orchestrator/v1/schedules/invoices-morning
```

When a daemon is started with both `--schedules` and `--orchestrator`, it logs
a **deprecated-for-fleets** warning; single-host `daemon --schedules` without
`--orchestrator` keeps its existing behavior.

### Named policy registry & distribution (issue #927)

`orchestrator_policies` stores validated permission-policy manifests
(`filesystem` / `network` / `process` / `environment`) in the same PostgreSQL
database as the queue. Manifest validation uses the exact `Policy.from_dict`
rules and `PolicyConfigError` taxonomy as `load_policy_file`; `version` starts
at `1` and increments on every update.

Orchestrator endpoints:

- `GET /orchestrator/v1/policies` (`read` scope; also accepted by `trigger` and
  `admin`) — list policy records (`name`, `manifest`, `version`, `updated_at`).
  Alias: `GET /policies`.
- `POST /orchestrator/v1/policies` (`admin` scope) — create or replace a policy.
  Body: either the manifest sections plus `"name"`, or
  `{"name": "...", "manifest": {...}}`.
- `PUT /orchestrator/v1/policies/{name}` (`admin` scope) — create or replace
  `{name}`. Body is the manifest itself or `{"manifest": {...}}`.
- `GET /orchestrator/v1/policies/{name}` (`trigger` or `admin` scope, for
  runners) — fetch `{name, manifest, version, updated_at}`; `404` when absent.
- `DELETE /orchestrator/v1/policies/{name}` (`admin` scope) — delete; `404`
  when absent. Mutations emit `orchestrator_policy_upserted` /
  `orchestrator_policy_deleted` audit events with the principal identity.

`X-RPAForge-Policy` on `POST /trigger` now accepts **either a registry name
(recommended) or a host-local path**:

- **Path** (absolute/relative path with `/` or `\\`, `~`, leading `.`, or a
  `.json` / `.yaml` / `.yml` suffix) behaves exactly as before: validated on
  `serve` via `load_policy_file` and the path string is stored in
  `payload["policy"]` (`400` if invalid).
- **Registry name** (`1-128` chars `[A-Za-z0-9._-]`, starting alphanumeric, not
  ending in `.json`/`.yaml`/`.yml`) is fetched eagerly by `serve` from the
  orchestrator and stored as a validated manifest **dict** in
  `payload["policy"]`, so the runner needs no local policy file and no
  orchestrator round-trip at pickup time. Configure `serve` with
  `--orchestrator <url>` and `--orchestrator-token <trigger-token>` (or
  `RPAFORGE_ORCHESTRATOR_URL` / `RPAFORGE_ORCHESTRATOR_TOKEN`). `POST /trigger`
  also accepts `"policy": "<name>"` in the JSON body (used by Studio Control
  Tower); if both are set they must match. Unknown/invalid manifests return
  `400`; unreachable/unconfigured orchestrator returns `503` and nothing is
  enqueued.
- **Direct queue payloads for `daemon`**: `payload["policy"]` may be an inline
  manifest dict (from `serve`), a host-local path, or a bare registry name.
  For a string name the daemon fetches `/policies/{name}` using
  `--orchestrator` / `--orchestrator-token`. Successful fetches are cached in
  memory for `60s` (`cache_ttl` on `PolicyRegistryClientConfig`); a cache miss
  or expired entry with an unreachable orchestrator marks the item failed
  **without starting the run** (fail-closed, never running without the policy).
  If no orchestrator is configured, a string name also fails closed with a
  configuration hint. Use `cache_ttl=0` via the client API for strict
  per-run revalidation.

```bash
# 1. Register a policy on the orchestrator (admin)
curl -s -X PUT -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"network":{"egress":["api.example.com"],"deny_by_default":true}}' \
  http://127.0.0.1:8770/orchestrator/v1/policies/prod-egress

# 2. Serve and daemon both know the orchestrator (trigger-scoped token)
rpaforge-runner serve --queue jobs --backend postgres --pg-dsn "$PG_DSN" \
  --orchestrator http://127.0.0.1:8770 --orchestrator-token "$TRIGGER_TOKEN"
rpaforge-runner daemon --queue jobs --backend postgres --pg-dsn "$PG_DSN" \
  --orchestrator http://127.0.0.1:8770 --orchestrator-token "$TRIGGER_TOKEN"

# 3. Trigger by registry name — no policy file on the runner host
curl -X POST -H "Authorization: Bearer $RPAFORGE_SERVE_TOKEN" \
  -H "Content-Type: application/json" \
  -H "X-RPAForge-Policy: prod-egress" \
  -d '{"diagram_path":"processes/invoice.process"}' \
  http://127.0.0.1:8765/trigger
```
