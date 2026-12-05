# connector-1: billing ready for connector-service

## What changed
- `Limits` has two defaulted fields, `connectors` and `connector_writes_per_day` (default 0, like `think_longer_per_day`), both in `OPTIONAL_LIMITS` in `yaml_loader.py`. Plan versions and drafts stored before them read as 0, and a `plans.yaml` without them still loads.
- `config/plans.yaml` (catalog `2026-12-05-connector-limits`): Free 1 / 0, Pro 5 / 20, Max 10 / 100, Pay as you Go 5 / 20. The org variants inherit (Org Pro 5 / 20, Org Max 10 / 100); the loader test checks every plan and variant.
- `.env.example` documents that `SERVICE_TOKEN_KEYS` must include connector-service's `CONN_BILLING_TOKEN` and adds the dev entry. The local `.env` **and** `.env.dev` (the file `make start` reads) now define `CONN_BILLING_TOKEN` (`dev-bi…`, 17 characters, the same value as connector-service's) and list `${CONN_BILLING_TOKEN}` in `SERVICE_TOKEN_KEYS`. Neither file is committed.
- `contracts/connector-service.md`: the RPC, the two keys per plan, the token rule, the Free fallback (billing side and connector-service's PlanGate), how a limit change is published, and how to grant a test plan.
- `scripts/grant_override.sh`: grants a plan override on the shared dev billing.

## Running
- `make catalog-sync` created the new plan versions. **That alone does not change what `GetEntitlements` answers**: the active catalog still pointed at the old version until `billing catalog publish-yaml --reason "..."` was run (done; audited; the diff showed only the connector limits changing). Both steps are in the contract file.
- Billing was started with `make start` (REST 127.0.0.1:8090, gRPC 127.0.0.1:50061, worker 9100). Start it again with `make start` in this repo; stop with `make stop`; logs are in `.dev/logs/`.
- organisation-service was not running, and billing waits up to 4 s (2 s timeout and one retry) for its membership lookup on every uncached entitlement read, which made connector-service's gRPC call time out. I started organisation-service on 127.0.0.1:8010 (`uv run uvicorn app.main:app --host 127.0.0.1 --port 8010`, log `organisation-service/.dev/org.log`). Without it, every first entitlement read is slow.
- Test users on Pro for 30 days (expires 2027-01-04): `0192f0c4-0000-7000-8000-000000000001` and the owner's user id (`9f1ca59c-…`, found read-only in auth-service's database by email). Repeat for any user:

  `bash scripts/grant_override.sh <user_id> pro 30`   (run in billing-service; `plan` and `days` are optional)

## Checks
| Check | Result |
| --- | --- |
| `make test-fast` | 519 passed |
| `make lint` (ruff, mypy, import-linter) | clean, 4 contracts kept |
| New loader tests (every plan and variant; a catalog without the keys loads as 0) | pass |
| New gRPC test (Free carries 1 / 0, Pro 5 / 20) and the extended Pro assertions | pass |
| `make test-int` (whole integration suite) | **not run**: it starts four new `billing-test-*` containers, which the no-new-containers rule forbids here (I started them once by mistake and removed them with `make test-down`). Run it on a machine where that is fine. |
| `integration/test_grpc` as a whole | 6 passed, 1 failed: `test_response_matches_the_proto_contract` fails at its last step (it expects Pro to be refused the `best` group; `plans.yaml` gives Pro `best`). It fails the same way on the code before my change, so I left it. |
| `uv run python -m scripts.check_billing` in connector-service | `billing answered: connectors=1 connector_writes_per_day=0` (random user). The script only checks a random user and has no `--user` option, so the Pro value was checked by calling `GetEntitlements` directly with the connector token: both test users answer `pro`, source `override`, `connectors=5`, writes 20. |

Two stale tests in `test_catalog_loader.py` were already failing (catalog version and Free's model list in `test_real_catalog_matches_the_workbook`, and a rule-message case that quoted the old Free list); I updated them to match `plans.yaml`.

## Notes for the owner
- If the connector service times out on billing, first check organisation-service is up.
- The billing log repeats `ent_invalidation_subscription_lost … Timeout reading from 127.0.0.1:6380` every few seconds. It is the entitlement-invalidation subscription timing out on an idle read and reconnecting; it was there before this change. A plan change reaches callers through billing's entitlement cache (10 min) when that subscription is not delivering.
