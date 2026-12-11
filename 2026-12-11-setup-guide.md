# Azure Sponsorship Monitor - Setup Guide

**Date:** 2026-12-11
**Goal:** Every Monday 08:00 (Bangkok), an Azure Container Apps Job signs in to microsoftazuresponsorships.com with each sponsorship account (password + TOTP MFA), reads the Balance page, and emails 1 summary from a shared mailbox.

## Summary

| Part | Choice |
|---|---|
| Runtime | Azure Container Apps Job (scheduled, runs about 2-5 min per week) |
| Browser | Playwright + headless Chromium |
| MFA | TOTP (software OATH token), enabled only for a security group of sponsor accounts |
| Secrets | Azure Key Vault, read by a user-assigned managed identity |
| Email | Microsoft Graph sendMail from 1 shared mailbox, scoped with Exchange RBAC for Applications |
| Accounts | Any number: sponsor001, 002, ... (1 per sponsorship credit) |

## Files in this folder

| File | Purpose |
|---|---|
| `check_balance.py` | The checker: sign-in, parse Balance page, send email |
| `requirements.txt`, `Dockerfile`, `.dockerignore` | Container image |
| `deploy/deploy-azure.sh` | Creates RG, identity, Key Vault, ACA environment and the scheduled job (image comes from Docker Hub) |
| `deploy/setup-mail-permission.ps1` | Lets the job send mail only as the shared mailbox |

---

## Step 1 - Enable TOTP only for the sponsor accounts

The "different authenticator app" option is the **Software OATH tokens** method in Entra. You can target it to a group so it applies only to these accounts.

1. **Create a group**
   - Entra admin center > Groups > New group
   - Type: Security, Name: `SG-AzureSponsor-Accounts`, Membership: Assigned
   - Add members: `sponsor001@example.com` (add 002, 003 ... as you create them)
2. **Enable the method for that group only**
   - Entra admin center > Protection (or Entra ID) > Authentication methods > Policies
   - Open **Software OATH tokens** (may be listed as "Third-party software OATH tokens")
   - Enable: On, Target: **Select groups** > add `SG-AzureSponsor-Accounts` > Save
   - Leave everyone else on their current methods. Nothing changes for other users.
3. **Check Conditional Access** (Entra > Protection > Conditional Access)
   - Keep the sponsor accounts **in** your MFA policies (TOTP satisfies MFA).
   - If any policy requires a **compliant or hybrid-joined device** or blocks unknown locations for all users, exclude `SG-AzureSponsor-Accounts` from that policy only. A cloud container can never meet a device requirement.
   - Optional hardening: a CA policy that blocks these accounts from every cloud app except the ones the sponsorship portal sign-in uses. Test this carefully before enabling, because the portal's app ID is not documented.

## Step 2 - Register the TOTP secret for each account

Repeat for each sponsor account.

1. Open a **private browser window** and go to https://mysignins.microsoft.com/security-info
2. Sign in as `sponsor001@example.com`. Use the current Microsoft Authenticator prompt 1 last time.
3. **Add sign-in method** > **Authenticator app** > click **"I want to use a different authenticator app"** > Next.
4. On the QR code page:
   - Click **"Can't scan image?"** and copy the **Secret key** (letters and digits). This is what the job needs.
   - Also scan the QR code with Microsoft Authenticator on the team phone. It becomes a 6-digit code entry with the same secret, so a person can still sign in manually.
5. Enter the 6-digit code to finish.
6. **Remove the Microsoft Authenticator push method** from this account (same Security info page > Delete).
   - Reason: with system-preferred MFA, Entra prompts for the strongest method (push) first. With only TOTP registered, every sign-in asks for a code, which the script can supply.
   - The script can also click "Sign in another way" when a push shows, but removing push makes it more reliable.
7. Make sure the account's password does not expire, or plan to update the Key Vault secret when it changes:
   `Update-MgUser -UserId sponsor001@example.com -PasswordPolicies DisablePasswordExpiration`

**Protect the secret key:** whoever has the password and the secret key can sign in. Paste them only into Key Vault (Step 4). Do not keep them in email, chat or files.

## Step 3 - Deploy to Azure

From this folder on your Mac:

```bash
az login
az extension add --name containerapp --upgrade
# Edit the values at the top of deploy/deploy-azure.sh first
bash deploy/deploy-azure.sh
```

Notes:
- The image is built by GitHub Actions and pushed to a public Docker Hub repository (set `IMAGE` in `deploy/deploy.env`). No registry resource is created in Azure and Docker Desktop is not needed. GHCR was tested and is too slow to pull from Container Apps in Southeast Asia.
- The schedule is set in UTC: `0 1 * * 1` = Monday 08:00 Bangkok.
- The script prints the Key Vault name and the managed identity IDs. Keep them for Steps 4 and 5.
- Approximate cost: about 0 USD per month (the job runs a couple of minutes a week inside the free grant; Key Vault operations cost cents).

## Step 4 - Store secrets in Key Vault

Naming rule: `<part before @>-password` and `<part before @>-totp`.

```bash
KV=<key vault name from Step 3>
az keyvault secret set --vault-name $KV -n sponsor001-password --value '<password>'
az keyvault secret set --vault-name $KV -n sponsor001-totp     --value '<secret key, no spaces>'
```

## Step 5 - Email permission (send only as the shared mailbox)

Email options:

| Option | How | Verdict |
|---|---|---|
| **A. Graph sendMail from your shared mailbox to specific addresses** | `MAIL_TO` / `MAIL_CC` list any emails | **Recommended.** No extra license, sent items kept in the shared mailbox |
| B. Same as A, to a Teams channel's email address | Teams channel > ... > Get email address, put it in `MAIL_TO` | Easy way to also post to Teams, no extra build |
| C. Same as A, to a distribution list | Create DL, put it in `MAIL_TO` | Change recipients without redeploying |
| D. Azure Communication Services Email | Separate service + verified domain | More setup, no benefit here |

Grant the permission (PowerShell 7):

```powershell
Install-Module ExchangeOnlineManagement -Scope CurrentUser
./deploy/setup-mail-permission.ps1 -AppId <UAMI clientId> -ObjectId <UAMI objectId> -SharedMailbox <shared-mailbox>@example.com
```

This uses Exchange **RBAC for Applications**: the identity can send only as that 1 mailbox. Do **not** add Mail.Send under Entra API permissions, because that grant is tenant-wide.

To change recipients later:

```bash
az containerapp job update -g rg-sponsor-monitor -n job-sponsor-balance \
  --set-env-vars MAIL_TO="a@example.com,b@example.com"
```

## Step 6 - Test

**Option 1 - local test on the Mac first (recommended, you watch the browser):**

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt && playwright install chromium
export ACCOUNTS=sponsor001@example.com SECRETS_SOURCE=env HEADLESS=false
export PASSWORD_SPONSOR001='<password>' TOTP_SPONSOR001='<secret key>'
python check_balance.py --no-email
```

Expected output: JSON with `remaining`, `total_credit`, `days_to_expiry`, and so on. Close the terminal afterwards so the secrets leave memory.

**Option 2 - run the Azure job now:**

```bash
az containerapp job start -g rg-sponsor-monitor -n job-sponsor-balance
az containerapp job execution list -g rg-sponsor-monitor -n job-sponsor-balance -o table
```

Logs: Azure portal > Container Apps Job > Execution history > Console logs.

## Adding more sponsor accounts

1. Create `sponsor00N@example.com`, redeem the credit with it, add it to `SG-AzureSponsor-Accounts`.
2. Repeat Step 2 (TOTP) and Step 4 (2 secrets).
3. Add it to the list:
   `az containerapp job update -g rg-sponsor-monitor -n job-sponsor-balance --set-env-vars ACCOUNTS="sponsor001@example.com,sponsor002@example.com"`

## What the email looks like

- Subject: `[OK]` or `[ACTION] Azure Sponsorship balance - <total> USD remaining across N account(s)`
- 1 row per account: Status, Total, Used, Remaining, Remaining %, Active subscriptions, End date (days left), Usage through, Notes
- Rows turn red when: remaining is below `ALERT_REMAINING_PCT` (default 20%), expiry is within `ALERT_EXPIRY_DAYS` (default 30), the status is not Active, or the check failed
- A failed check attaches a screenshot of the page where it stopped

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "MFA code prompt did not appear" | Push method still registered, or Software OATH not enabled for the group | Step 1.2 and Step 2.6 |
| "MFA code rejected" | Wrong secret key, or container clock drift | Re-copy the secret; rerun the job |
| Sign-in blocked / "you can't get there from here" | Conditional Access device or location rule | Step 1.3 |
| Sign-in flagged as risky | Identity Protection sees a new Azure IP | Review in Entra > Risky sign-ins, mark as safe |
| "Could not find REMAINING" | Portal layout changed | Open the attached screenshot; adjust `parse_balance()` |
| Graph sendMail 403 | Exchange RBAC not applied yet | Wait up to 30 to 60 min; re-run `Test-ServicePrincipalAuthorization` |

## Not verified yet

- The exact sign-in pages of microsoftazuresponsorships.com (landing link text, any account picker). The script handles the usual Microsoft login screens, but the first local test (Step 6, Option 1) will confirm it.
- The Balance page parsing was built from your screenshot, so it expects the labels TOTAL CREDIT, USED, REMAINING and SUBSCRIPTIONS.
