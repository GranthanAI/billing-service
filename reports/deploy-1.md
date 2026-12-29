# Deploy-1: billing-service

## Changes
- **Public invoice links:** `OBJECT_STORE_PUBLIC_ENDPOINT` (a URL with scheme; empty = unchanged). Used only to sign
  `presigned_get` (SigV4); `put` and `get` keep `OBJECT_STORE_ENDPOINT`. The only caller is the invoice PDF link in
  `app/account_views.py`.
- **First-time setup:** README section; `scripts/ensure_dev_bucket.py` is now in the image to create the invoice bucket.
  `deploy/sql/roles.sql` still runs with `psql` from a checkout (superuser step), and it sets development passwords.
- **Image:** `.dockerignore`; runs as `appuser`. `/tmp`, the home directory and `/app/.email-outbox` are writable.
- **CI:** runs the built image (uvicorn launcher, import of the API and worker modules).

## Checks
- `billing-service:deploy1`: 561MB; launcher check and import check pass; an invoice-style PDF renders as `appuser`;
  `alembic heads` and the CLI commands in the README load.
- Temporary MinIO (no published ports): bucket script, upload, download through a link signed for a second address.
- Unit + property + health: 523 passed (before: 519). ruff, ruff format and mypy are clean.
- Not run: integration tests (they need Docker services), and the migration and catalog commands against a database.
