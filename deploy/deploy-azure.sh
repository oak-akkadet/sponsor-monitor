#!/usr/bin/env bash
# Deploy the Azure Sponsorship Monitor as a scheduled Azure Container Apps Job.
# Run from the project folder (the one containing Dockerfile):
#   bash deploy/deploy-azure.sh
# Prerequisites: Azure CLI 2.60+ logged in (az login), containerapp extension
# (az extension add --name containerapp --upgrade). No local Docker needed.

set -euo pipefail

# Settings come from deploy/deploy.env (git-ignored). Copy deploy.env.example to start.
# ACR and KV must be globally unique; keep them fixed so re-runs reuse the same resources.
# Container Apps cron is UTC. "0 1 * * 1" = every Monday 08:00 Bangkok time.
set -a
# shellcheck disable=SC1091
. "$(dirname "$0")/deploy.env"
set +a

az account set --subscription "$SUBSCRIPTION_ID"

echo "1/7 Resource group"
az group create -n "$RG" -l "$LOCATION" -o none

echo "2/7 User-assigned managed identity"
az identity create -g "$RG" -n "$UAMI" -o none
UAMI_ID=$(az identity show -g "$RG" -n "$UAMI" --query id -o tsv)
UAMI_CLIENT_ID=$(az identity show -g "$RG" -n "$UAMI" --query clientId -o tsv)
UAMI_PRINCIPAL_ID=$(az identity show -g "$RG" -n "$UAMI" --query principalId -o tsv)

echo "3/7 Key Vault (RBAC mode)"
az keyvault show -n "$KV" -o none 2>/dev/null || \
  az keyvault create -g "$RG" -n "$KV" -l "$LOCATION" --enable-rbac-authorization true -o none
KV_ID=$(az keyvault show -n "$KV" --query id -o tsv)
KV_URL=$(az keyvault show -n "$KV" --query properties.vaultUri -o tsv)
az role assignment create --assignee-object-id "$UAMI_PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "Key Vault Secrets User" --scope "$KV_ID" -o none
# Let the person running this script write secrets
ME=$(az ad signed-in-user show --query id -o tsv)
az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
  --role "Key Vault Secrets Officer" --scope "$KV_ID" -o none

echo "4/7 Container registry + cloud build"
az acr show -n "$ACR" -o none 2>/dev/null || az acr create -g "$RG" -n "$ACR" --sku Basic -o none
ACR_ID=$(az acr show -n "$ACR" --query id -o tsv)
az role assignment create --assignee-object-id "$UAMI_PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role AcrPull --scope "$ACR_ID" -o none
az acr build -r "$ACR" -t sponsor-monitor:latest .

echo "5/7 Container Apps environment"
az containerapp env show -g "$RG" -n "$ACA_ENV" -o none 2>/dev/null || \
  az containerapp env create -g "$RG" -n "$ACA_ENV" -l "$LOCATION" -o none

echo "6/7 Scheduled job"
az containerapp job show -g "$RG" -n "$JOB" -o none 2>/dev/null && echo "  job already exists, skipping create (use az containerapp job update to change it)" || \
az containerapp job create -g "$RG" -n "$JOB" --environment "$ACA_ENV" \
  --trigger-type Schedule --cron-expression "$CRON" \
  --replica-timeout 1200 --replica-retry-limit 1 --parallelism 1 --replica-completion-count 1 \
  --image "$ACR.azurecr.io/sponsor-monitor:latest" \
  --registry-server "$ACR.azurecr.io" --registry-identity "$UAMI_ID" \
  --mi-user-assigned "$UAMI_ID" \
  --cpu 1.0 --memory 2.0Gi \
  --env-vars \
    ACCOUNTS="$ACCOUNTS" \
    SECRETS_SOURCE=keyvault \
    KEY_VAULT_URL="$KV_URL" \
    AZURE_CLIENT_ID="$UAMI_CLIENT_ID" \
    MAIL_SENDER="$MAIL_SENDER" \
    MAIL_TO="$MAIL_TO" \
    MAIL_CC="$MAIL_CC" \
    ALERT_REMAINING_PCT="$ALERT_REMAINING_PCT" \
    ALERT_EXPIRY_DAYS="$ALERT_EXPIRY_DAYS" \
  -o none

echo "7/7 Done. Values for the next steps:"
echo "  Key Vault name            : $KV"
echo "  Key Vault URL             : $KV_URL"
echo "  Managed identity clientId : $UAMI_CLIENT_ID   (use as -AppId in setup-mail-permission.ps1)"
echo "  Managed identity objectId : $UAMI_PRINCIPAL_ID (use as -ObjectId in setup-mail-permission.ps1)"
echo
echo "Next: add secrets per account, e.g."
echo "  az keyvault secret set --vault-name $KV -n <alias>-password --value '<password>'"
echo "  az keyvault secret set --vault-name $KV -n <alias>-totp --value '<base32 secret key>'"
echo "Then run deploy/setup-mail-permission.ps1, then test:"
echo "  az containerapp job start -g $RG -n $JOB"
