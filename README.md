# billing-service

Billing service for GranthanAI: plans, subscriptions, payments, invoices, credits and entitlements. FastAPI (HTTP) and gRPC, PostgreSQL 17, Valkey, and JSON events on Kafka. Start with `PHASES.md` (build plan), `docs/hld.md` and `docs/lld.md` (design), `runbooks/` (operations, including `runbooks/email.md`) and `contracts/` (API, event and proto contracts).

## First-time setup in a container

Needed once on a new server, with PostgreSQL, Kafka, Valkey and the object store running. Put the settings in `billing.env`
(`KEY=value` lines; docker keeps quotes and inline comments as part of the value, so copy `.env.example` without them) and add
`--network <name>` if the servers are only reachable on a Docker network.

1. Database and roles, once, as a PostgreSQL superuser from a checkout (not part of the image):
   `psql -h <postgres-host> -U postgres -f deploy/sql/roles.sql`. The file sets development passwords: change both right after
   with `ALTER ROLE billing_app PASSWORD '...'` and `ALTER ROLE billing_migrator PASSWORD '...'`.
2. Then, in the image (`BILLING_MIGRATION_DATABASE_URL` is the `billing_migrator` URL; the bucket step needs
   `OBJECT_STORE_ENDPOINT`, `OBJECT_STORE_ACCESS_KEY` and `OBJECT_STORE_SECRET_KEY`; `catalog sync` needs the Razorpay keys
   and `ENVIRONMENT`, and creates the plans on that Razorpay account):

```bash
docker run --rm --env-file billing.env billing-service alembic upgrade head
docker run --rm --env-file billing.env billing-service python scripts/ensure_dev_bucket.py
docker run --rm --env-file billing.env billing-service python -m billing.cli pricing seed
docker run --rm --env-file billing.env billing-service python -m billing.cli catalog sync
```

3. Create the Kafka topics listed in `scripts/topics.txt` with your broker's tools.

The same image runs both processes: the default command is the API (port 8080); the worker is
`docker run ... billing-service python -m billing.main_worker`. Invoice download links are opened by browsers: set
`OBJECT_STORE_PUBLIC_ENDPOINT` to the public URL of the object store (a reverse proxy there must pass the `Host` header through).

## Testing

| Command | What it runs |
|---|---|
| `make test-fast` | unit + property + health. No Docker, no coverage, about 40 s. Run after every change. |
| `make test-int` | integration tests, `-m "not slow"`, xdist. Reuses the services of `docker-compose.test.yml` started by `make test-up`. Run before each commit. |
| `make test-file FILE=tests/integration/test_x.py` | one file against the running services. |
| `make test-all` | everything, with the 95% coverage gate on `billing.domain`. Run once per phase, at the end. |
| `make test-full-bg` | `test-all` in the background; writes `reports/test-run-latest.txt` and returns immediately. |
| `make test-up` / `make test-down` | start / stop (and wipe) the test services. |

**Rule.** While working run `test-fast` plus `test-file` for the files you touched. Run `test-int` before each commit. Run `test-all` once per phase, at the end.

**One integration run at a time.** Two runs share the Docker services and cause connection resets and confusing failures.

Details:

- `TEST_WORKERS`: xdist workers for the integration tiers. Default 3 on Windows, 4 elsewhere (Docker Desktop drops connections under higher load).
- `TEST_RUN_ID` / `RUN_ID`: a short random id per run, included in database names. Valkey uses a per-run-and-worker database index. Leftover test databases older than an hour are dropped at session start.
- `TEST_PG_URL`, `TEST_VALKEY_URL`, `TEST_VALKEY_LRU_URL`, `TEST_KAFKA_BOOTSTRAP` are set by the make targets. Without them the tests fall back to Testcontainers.
- The `serial` xdist group (`--dist loadgroup`): Kafka tests run together in one worker.
- Markers: `slow`, `kafka`, `sim`. pytest-timeout is 60 s per test.

## Shared dev stack (`scripts/dev_up.sh`, `scripts/dev_down.sh`)

One billing instance in simulation serves every repo's integration tests; other repos must not start their own.

| What | Address |
| --- | --- |
| REST (`/billing/v1/*`, `/healthz`, `/readyz`) | `http://127.0.0.1:8090` |
| gRPC `BillingInternal` (+ `grpc.health.v1`) | `127.0.0.1:50061` (50051 belongs to memory-service) |
| worker health / metrics | `http://127.0.0.1:9100` |
| Kafka (shared `graphgpt-kafka`) | `127.0.0.1:9092`, never `localhost` on Windows (IPv6 first) |

`dev_up.sh` creates `.env.dev` from `.env.example` on first run (gitignored with `.dev/`), runs migrations and catalog sync, starts the API and the worker with
logs in `.dev/logs/` and PIDs in `.dev/*.pid`, and prints the gateway secret and the four service tokens. `dev_down.sh` stops exactly the processes it started.
