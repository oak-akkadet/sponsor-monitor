#!/usr/bin/env bash
# Run the checker on this Mac using local/secrets.env, with a visible browser.
#   bash deploy/run-local.sh                       # all accounts in ACCOUNTS
#   bash deploy/run-local.sh sponsor002@example.com  # one account only
# Add --email as the last argument to also send the report (needs Graph access, so normally not used locally).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SECRETS="$ROOT/local/secrets.env"
[ -f "$SECRETS" ] || { echo "Missing $SECRETS (copy local/secrets.env.example)"; exit 1; }

set -a; . "$SECRETS"; set +a
if [ "${1:-}" ] && [ "${1:-}" != "--email" ]; then ACCOUNTS="$1"; fi
export ACCOUNTS SECRETS_SOURCE=env HEADLESS="${HEADLESS:-false}"

ARGS=(--no-email)
for a in "$@"; do [ "$a" = "--email" ] && ARGS=(); done
cd "$ROOT"
exec .venv/bin/python check_balance.py "${ARGS[@]}"
