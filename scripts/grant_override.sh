#!/usr/bin/env bash
# Give a user a plan for a while, through billing's admin override route, straight on the shared dev billing
# (127.0.0.1:8090). Dev only: it sends the gateway secret and a staff role itself, the way api-gateway would.
#
#   scripts/grant_override.sh <user_id> [plan=pro] [days=30]
#
# Reads GATEWAY_SHARED_SECRET from .env.dev. Prints the override answer, never the secret.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

USER_ID="${1:?usage: scripts/grant_override.sh <user_id> [plan=pro] [days=30]}"
PLAN="${2:-pro}"
DAYS="${3:-30}"
SECRET="$(grep -E '^GATEWAY_SHARED_SECRET=' .env.dev | head -1 | cut -d= -f2- | tr -d '\r')"
[ -n "$SECRET" ] || { echo "GATEWAY_SHARED_SECRET is not set in .env.dev" >&2; exit 1; }
PY=".venv/Scripts/python.exe"; [ -x "$PY" ] || PY=".venv/bin/python"
EXPIRES="$("$PY" -c "import datetime as d,sys; print((d.datetime.now(d.timezone.utc)+d.timedelta(days=int(sys.argv[1]))).isoformat())" "$DAYS")"
STAFF_ID="${STAFF_ID:-00000000-0000-4000-8000-0000000000aa}"   # any uuid: dev staff identity for the audit trail

curl -sS -X POST "http://127.0.0.1:8090/admin/billing/v1/overrides" \
  -H "X-Gateway-Secret: $SECRET" -H "X-User-Id: $STAFF_ID" -H "X-Staff-Role: billing_admin" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(cat /proc/sys/kernel/random/uuid 2>/dev/null || "$PY" -c 'import uuid;print(uuid.uuid4())')" \
  -d "{\"owner_type\":\"user\",\"owner_id\":\"$USER_ID\",\"plan_code\":\"$PLAN\",\"expires_at\":\"$EXPIRES\",\"reason\":\"dev test user: $PLAN for $DAYS days\"}"
echo
