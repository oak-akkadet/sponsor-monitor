#!/usr/bin/env bash
# Upload the accounts in local/secrets.env to Azure Key Vault and point the job at them.
#   bash deploy/push-secrets.sh --dry-run   # validate only, nothing is changed
#   bash deploy/push-secrets.sh             # asks for confirmation, then uploads
#   bash deploy/push-secrets.sh --yes       # no prompt
# Secret values are never printed and never put on a command line.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$ROOT/deploy/deploy.env" ] || { echo "Missing deploy/deploy.env"; exit 1; }
[ -f "$ROOT/local/secrets.env" ] || { echo "Missing local/secrets.env"; exit 1; }
set -a; . "$ROOT/deploy/deploy.env"; . "$ROOT/local/secrets.env"; set +a

DRY=0; YES=0
for a in "$@"; do
  case "$a" in --dry-run) DRY=1;; --yes) YES=1;; *) echo "Unknown option $a"; exit 1;; esac
done

IFS=',' read -ra LIST <<< "$ACCOUNTS"
ERR=0
declare -a ALIASES=() KEYS=()
for raw in "${LIST[@]}"; do
  upn="$(echo "$raw" | tr -d '[:space:]')"; [ -n "$upn" ] || continue
  alias="$(echo "${upn%%@*}" | tr 'A-Z' 'a-z')"
  key="$(echo "$alias" | tr 'a-z' 'A-Z' | sed 's/[^A-Z0-9]/_/g')"
  pw_var="PASSWORD_$key"; totp_var="TOTP_$key"
  pw="${!pw_var:-}"; totp="$(echo "${!totp_var:-}" | tr -d '[:space:]-' | tr 'a-z' 'A-Z')"
  [ -n "$pw" ] || { echo "  x $upn: $pw_var is empty"; ERR=1; }
  if [ -z "$totp" ]; then echo "  x $upn: $totp_var is empty"; ERR=1
  elif ! [[ "$totp" =~ ^[A-Z2-7]+=*$ ]]; then echo "  x $upn: $totp_var is not valid base32"; ERR=1
  elif [ "${#totp}" -lt 16 ]; then echo "  x $upn: $totp_var is only ${#totp} chars (a 6-digit code, not the secret key?)"; ERR=1
  else echo "  ok $upn  (password length ${#pw}, totp length ${#totp})"; fi
  ALIASES+=("$alias"); KEYS+=("$key")
done
[ "$ERR" = 0 ] || { echo "Fix local/secrets.env and retry."; exit 1; }
[ "${#ALIASES[@]}" -gt 0 ] || { echo "ACCOUNTS is empty."; exit 1; }

echo "Key Vault : $KV  (subscription $SUBSCRIPTION_ID)"
echo "Job       : $JOB  ACCOUNTS=$ACCOUNTS  MAIL_TO=$MAIL_TO"
[ "$DRY" = 1 ] && { echo "Dry run: nothing changed."; exit 0; }
if [ "$YES" = 0 ]; then read -r -p "Upload ${#ALIASES[@]} account(s) and update the job? [y/N] " ok; [ "$ok" = y ] || exit 1; fi

az account set --subscription "$SUBSCRIPTION_ID"
for i in "${!ALIASES[@]}"; do
  alias="${ALIASES[$i]}"; key="${KEYS[$i]}"
  pw_var="PASSWORD_$key"; totp_var="TOTP_$key"
  totp="$(echo "${!totp_var}" | tr -d '[:space:]-' | tr 'a-z' 'A-Z')"
  printf %s "${!pw_var}" | az keyvault secret set --vault-name "$KV" -n "$alias-password" --file /dev/stdin --encoding utf-8 -o none
  printf %s "$totp"       | az keyvault secret set --vault-name "$KV" -n "$alias-totp"     --file /dev/stdin --encoding utf-8 -o none
  echo "  uploaded $alias"
done
az containerapp job update -g "$RG" -n "$JOB" --set-env-vars ACCOUNTS="$ACCOUNTS" MAIL_TO="$MAIL_TO" MAIL_CC="${MAIL_CC:-}" -o none
echo "Done. Test with: az containerapp job start -g $RG -n $JOB"
