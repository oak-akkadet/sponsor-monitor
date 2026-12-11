<#
Grant the job's managed identity permission to send mail ONLY as 1 shared mailbox,
using Exchange Online RBAC for Applications (no tenant-wide Mail.Send).

Do NOT also grant Mail.Send in Entra ID (API permissions / app roles): Entra grants
are tenant-wide and would bypass this scope.

Run in PowerShell 7 as Exchange admin (Global Admin works):
  Install-Module ExchangeOnlineManagement -Scope CurrentUser
  ./deploy/setup-mail-permission.ps1 -AppId <UAMI clientId> -ObjectId <UAMI objectId> -SharedMailbox <shared-mailbox>@example.com
#>
param(
    [Parameter(Mandatory)] [string] $AppId,          # managed identity client ID
    [Parameter(Mandatory)] [string] $ObjectId,       # managed identity object (principal) ID
    [Parameter(Mandatory)] [string] $SharedMailbox,
    [string] $DisplayName = "Azure Sponsorship Monitor",
    [string] $ScopeName = "Scope-SponsorMonitor-Mailbox"
)

$ErrorActionPreference = "Stop"
Import-Module ExchangeOnlineManagement
Connect-ExchangeOnline

# 1. Register the managed identity as an Exchange service principal pointer
if (-not (Get-ServicePrincipal -Identity $ObjectId -ErrorAction SilentlyContinue)) {
    New-ServicePrincipal -AppId $AppId -ObjectId $ObjectId -DisplayName $DisplayName
}

# 2. Management scope that matches only the shared mailbox
$mbx = Get-Mailbox -Identity $SharedMailbox
if (-not (Get-ManagementScope -Identity $ScopeName -ErrorAction SilentlyContinue)) {
    New-ManagementScope -Name $ScopeName -RecipientRestrictionFilter "PrimarySmtpAddress -eq '$($mbx.PrimarySmtpAddress)'"
}

# 3. Assign Application Mail.Send limited to that scope
New-ManagementRoleAssignment -App $ObjectId -Role "Application Mail.Send" -CustomResourceScope $ScopeName

# 4. Verify: InScope should be True for the shared mailbox (try another mailbox to see False)
Test-ServicePrincipalAuthorization -Identity $ObjectId -Resource $SharedMailbox | Format-Table RoleName, InScope

Write-Host "Done. Permission changes can take up to 30 minutes (sometimes longer) to apply."
