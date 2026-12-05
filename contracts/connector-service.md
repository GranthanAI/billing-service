# What connector-service needs from billing-service

connector-service (`../connector-service-mcp`, `http://127.0.0.1:8011`) lets a user connect other apps (GitHub, Notion) and lets llm-service call their tools. It asks billing one thing: what the user's plan allows. Billing does not enforce anything for it.

> **Local dev address:** the shared dev billing (`scripts/dev_up.sh`, `make start`) serves gRPC on `127.0.0.1:50061`. Always `127.0.0.1`, never `localhost`.

## The call

`BillingInternal/GetEntitlements` (gRPC, `billing.proto`, no change), request `{user_id}`. Read from the generic `limits` map in the answer:

| Key | Meaning | Free | Pro | Max | Pay as you Go | Org Pro (both variants) | Org Max (both variants) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `connectors` | how many apps the user may keep connected | 1 | 5 | 10 | 5 | 5 | 10 |
| `connector_writes_per_day` | write actions per IST day the user may approve | 0 | 20 | 100 | 20 | 20 | 100 |

For both keys `-1` means unlimited and `0` means not in the plan (`connector_writes_per_day` 0: connector-service answers `WRITE_NOT_IN_PLAN`). connector-service counts and enforces both; billing only publishes them. They live in `Limits` as defaulted fields (like `think_longer_per_day`), so plan versions stored before they existed read as 0, and a `plans.yaml` without them still loads.

## The token

Calls carry `authorization: Bearer <token>`. The token is connector-service's `CONN_BILLING_TOKEN`, and it must be listed in billing's `SERVICE_TOKEN_KEYS` (comma-separated, one entry per calling service). Without it every call is `UNAUTHENTICATED`. Dev: `.env.example` defines `CONN_BILLING_TOKEN` and `SERVICE_TOKEN_KEYS` includes it; in the local `.env` and `.env.dev` it is the same value as connector-service's. In production use a 32+ character random value, and set it in both places.

## The Free fallback

- **Billing side:** a user with no account, no subscription and no override reads as the Free plan (`connectors` 1, `connector_writes_per_day` 0). `GetEntitlements` never answers "unknown user".
- **connector-service side (PlanGate):** it caches billing's answer for 60 s and keeps the last one for 24 h. When billing does not answer, it uses the last known value; with nothing known, connecting is refused (`APP_UNAVAILABLE`), while listing and calls on existing connections still work (`connectors` = -1, writes refused). A plan change therefore reaches connector-service within about a minute plus billing's own entitlement cache (10 min).
- connector-service waits only a short deadline for billing. If billing itself is slow (for example while organisation-service is unreachable, which adds up to 4 s to a lookup), the call counts as "billing did not answer".

## Publishing a catalog change

Adding or changing a limit is two steps: `make catalog-sync` (creates the plan versions) and `billing catalog publish-yaml --reason "..."` (makes the catalog active; audited). Until it is published, `GetEntitlements` still answers from the old active catalog.

## Giving a test user a plan

`scripts/grant_override.sh <user_id> [plan=pro] [days=30]` calls the staff route `POST /admin/billing/v1/overrides` on `127.0.0.1:8090` with the dev gateway secret from `.env.dev`. Dev only.
