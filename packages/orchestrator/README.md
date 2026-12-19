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
- `GET /metrics` — leader-election and control-plane metrics (`read` scope
  for details).
- `GET /orchestrator/v1/status` — control-plane status (`read` scope).

Tokens come from `--token` (`RPAFORGE_ORCHESTRATOR_TOKEN`) and/or
`--token-file` with one `TOKEN[:SCOPE]` entry per line (`admin` | `trigger`
| `read`; bare entries are `admin`), hot-reloaded on change.

### Environment variables

- `RPAFORGE_ORCHESTRATOR_DSN` / `RPAFORGE_PG_DSN` — fallback for `--dsn`.
- `RPAFORGE_ORCHESTRATOR_TOKEN` — fallback for `--token`.
