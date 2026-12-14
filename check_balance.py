"""
Azure Sponsorship balance checker.

Signs in to https://www.microsoftazuresponsorships.com with 1 or more dedicated
Entra ID accounts (password + TOTP MFA), reads the Balance page, and emails a
summary through Microsoft Graph from a shared mailbox.

Configuration (environment variables):
  ACCOUNTS             Comma separated UPNs, e.g. sponsor001@example.com,sponsor002@example.com
  SECRETS_SOURCE       "keyvault" (default, for Azure) or "env" (for local testing)
  KEY_VAULT_URL        e.g. https://kv-sponsor-monitor.vault.azure.net/
  AZURE_CLIENT_ID      Client ID of the user-assigned managed identity (Azure only)
  MAIL_SENDER          Shared mailbox address that sends the report
  MAIL_TO              Comma separated recipients
  MAIL_CC              Optional, comma separated
  ALERT_REMAINING_PCT  Alert when remaining credit is below this % (default 20)
  ALERT_EXPIRY_DAYS    Alert when the offer expires within this many days (default 30)
  HEADLESS             "true" (default) or "false" to watch the browser locally

Secret names (Key Vault) per account, using the part before "@":
  <alias>-password     e.g. sponsor001-password
  <alias>-totp         Base32 secret key from "a different authenticator app" setup

For SECRETS_SOURCE=env the variables are PASSWORD_<ALIAS> and TOTP_<ALIAS>
(alias upper-cased, "-" and "." replaced by "_"), e.g. PASSWORD_SPONSOR001.

Usage:
  python check_balance.py              # check all accounts and send email
  python check_balance.py --no-email   # check all accounts and print JSON only
"""

from __future__ import annotations

import argparse
import base64
import html as htmllib
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta

import pyotp
import requests
from playwright.sync_api import TimeoutError as PwTimeout
from playwright.sync_api import sync_playwright

PORTAL_URL = "https://www.microsoftazuresponsorships.com/Balance"
GRAPH_URL = "https://graph.microsoft.com/v1.0"
BKK = timezone(timedelta(hours=7))


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class BalanceResult:
    account: str
    ok: bool = False
    status: str = ""
    total_credit: float | None = None
    used: float | None = None
    remaining: float | None = None
    remaining_pct: float | None = None
    active_subscriptions: int | None = None
    days_to_expiry: int | None = None
    start_date: str | None = None
    end_date: str | None = None
    usage_through: str | None = None
    alerts: list[str] = field(default_factory=list)
    error: str | None = None
    screenshot_png: bytes | None = None


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

def alias_of(upn: str) -> str:
    return upn.split("@", 1)[0].lower()


def get_secrets(upn: str) -> tuple[str, str]:
    """Return (password, totp_secret) for an account."""
    source = os.getenv("SECRETS_SOURCE", "keyvault").lower()
    alias = alias_of(upn)
    if source == "env":
        key = re.sub(r"[^A-Z0-9]", "_", alias.upper())
        password = os.environ[f"PASSWORD_{key}"]
        totp = os.environ[f"TOTP_{key}"]
    else:
        from azure.keyvault.secrets import SecretClient

        client = SecretClient(vault_url=os.environ["KEY_VAULT_URL"], credential=_credential())
        password = client.get_secret(f"{alias}-password").value
        totp = client.get_secret(f"{alias}-totp").value
    totp = re.sub(r"[\s-]", "", totp).upper()
    if not re.fullmatch(r"[A-Z2-7]+=*", totp):
        bad = sorted(set(re.sub(r"[A-Z2-7=]", "", totp)))
        raise ValueError(
            f"TOTP secret for {alias} is not valid base32 (length {len(totp)}, "
            f"{len(bad)} invalid character type(s): {bad!r}). Re-copy the Secret key."
        )
    totp = totp.rstrip("=")
    if len(totp) % 8 in (1, 3, 6):
        raise ValueError(f"TOTP secret for {alias} has an impossible length ({len(totp)}); it was probably truncated when copied.")
    totp += "=" * (-len(totp) % 8)
    return password, totp


_CRED = None


def _credential():
    global _CRED
    if _CRED is None:
        from azure.identity import DefaultAzureCredential

        _CRED = DefaultAzureCredential(managed_identity_client_id=os.getenv("AZURE_CLIENT_ID"))
    return _CRED


def fresh_totp(secret: str) -> str:
    """Return a TOTP code with at least 5 seconds of validity left."""
    totp = pyotp.TOTP(secret)
    remaining = totp.interval - (int(time.time()) % totp.interval)
    if remaining < 5:
        time.sleep(remaining + 1)
    return totp.now()


# ---------------------------------------------------------------------------
# Browser sign-in
# ---------------------------------------------------------------------------

def _visible(page, selector: str, timeout: int = 1500) -> bool:
    try:
        page.locator(selector).first.wait_for(state="visible", timeout=timeout)
        return True
    except PwTimeout:
        return False


def _on_login(page) -> bool:
    return "login.microsoftonline.com" in page.url or "login.live.com" in page.url


def sign_in(page, upn: str, password: str, totp_secret: str) -> None:
    page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_load_state("networkidle", timeout=30000)

    # Landing page may show a sign-in / check-balance link instead of redirecting.
    if not _on_login(page):
        for label in (r"sign\s*in", r"check\s*your\s*balance", r"log\s*in"):
            link = page.get_by_role("link", name=re.compile(label, re.I))
            if link.count() > 0:
                link.first.click()
                break
        page.wait_for_load_state("domcontentloaded")

    # Username
    if _visible(page, "input[name='loginfmt']", 20000):
        page.fill("input[name='loginfmt']", upn)
        page.click("#idSIButton9")

    # Work or school vs personal account picker (shown on some flows)
    if _visible(page, "#aadTile", 3000):
        page.click("#aadTile")

    # Password
    page.locator("input[name='passwd']").wait_for(state="visible", timeout=20000)
    page.fill("input[name='passwd']", password)
    page.click("#idSIButton9")

    # MFA: go straight to a code prompt, or switch to it if a push / method list shows.
    deadline = time.time() + 45
    while time.time() < deadline:
        if _visible(page, "input[name='otc']", 1500):
            break
        if _visible(page, "#idDiv_SAOTCS_Proofs", 500) or _visible(page, "div[data-value='PhoneAppOTP']", 500):
            page.locator("div[data-value='PhoneAppOTP'], div[data-value='SoftwareTokenOTP']").first.click()
            continue
        if _visible(page, "#signInAnotherWay", 500):
            page.click("#signInAnotherWay")
            continue
        err = page.locator("#passwordError, #usernameError, #idTD_Error")
        if err.count() > 0 and err.first.is_visible():
            raise RuntimeError(f"Sign-in error: {err.first.inner_text().strip()}")
        if not _on_login(page):
            return  # Already signed in (no MFA prompt this time)
    else:
        raise RuntimeError("MFA code prompt did not appear. Check the account's registered MFA methods.")

    page.fill("input[name='otc']", fresh_totp(totp_secret))
    page.click("#idSubmit_SAOTCC_Continue")

    # Post-MFA interstitials: "Stay signed in?", passkey setup, etc. Decline them all.
    deadline = time.time() + 60
    while time.time() < deadline:
        if not _on_login(page):
            break
        err = page.locator("#idSpan_SAOTCC_Error_OTC")
        if err.count() > 0 and err.first.is_visible():
            raise RuntimeError(f"MFA code rejected: {err.first.inner_text().strip()}")
        if _visible(page, "#idBtn_Back", 500):  # Stay signed in? -> No
            page.click("#idBtn_Back")
            continue
        skip = page.locator(
            "a, button, input[type=button], input[type=submit], [role=button], [role=link]"
        ).filter(has_text=re.compile(r"^\s*(skip for now|not now|maybe later|cancel|no|skip)\s*$", re.I))
        if skip.count() > 0 and skip.first.is_visible():
            skip.first.click()
            continue
        page.wait_for_timeout(500)

    page.wait_for_url(re.compile(r"microsoftazuresponsorships\.com"), timeout=60000)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _num(text: str | None) -> float | None:
    if text is None:
        return None
    return float(text.replace(",", ""))


def parse_balance(text: str) -> dict:
    """Parse the Balance page's visible text into numbers."""
    flat = re.sub(r"\s+", " ", text)
    m = lambda p: re.search(p, flat, re.I)  # noqa: E731

    total = m(r"TOTAL CREDIT\s*([\d,]+(?:\.\d+)?)\s*USD")
    used = m(r"USED\s*([\d,]+(?:\.\d+)?)\s*USD")
    remaining = m(r"REMAINING\s*([\d,]+(?:\.\d+)?)\s*USD")
    subs = m(r"SUBSCRIPTIONS\s*(\d+)\s*ACTIVE")
    expiry = m(r"expiring in\s*(\d+)\s*days?")
    period = m(r"(\d{1,2} [A-Za-z]{3} \d{4})\s*-\s*(\d{1,2} [A-Za-z]{3} \d{4})")
    through = m(r"usage through\s*([\d/]+)")
    status = m(r"\b(Active|Expired|Disabled|Inactive)\b\s*-?")

    if not remaining:
        raise ValueError("Could not find REMAINING on the Balance page (layout may have changed).")

    data = {
        "status": status.group(1) if status else "",
        "total_credit": _num(total.group(1)) if total else None,
        "used": _num(used.group(1)) if used else None,
        "remaining": _num(remaining.group(1)),
        "active_subscriptions": int(subs.group(1)) if subs else None,
        "days_to_expiry": int(expiry.group(1)) if expiry else None,
        "start_date": period.group(1) if period else None,
        "end_date": period.group(2) if period else None,
        "usage_through": through.group(1) if through else None,
    }
    if data["total_credit"]:
        data["remaining_pct"] = round(data["remaining"] / data["total_credit"] * 100, 1)
    else:
        data["remaining_pct"] = None
    return data


def severity(r: BalanceResult) -> str:
    """Return "crit" (red), "warn" (yellow) or "ok" (green) for one account."""
    crit_pct = float(os.getenv("ALERT_CRITICAL_PCT", "10"))
    crit_days = int(os.getenv("ALERT_CRITICAL_DAYS", "14"))
    warn_pct = float(os.getenv("ALERT_REMAINING_PCT", "20"))
    warn_days = int(os.getenv("ALERT_EXPIRY_DAYS", "30"))
    if not r.ok:
        return "crit"
    if r.status and r.status.lower() != "active":
        return "crit"
    if r.remaining_pct is not None and r.remaining_pct < crit_pct:
        return "crit"
    if r.days_to_expiry is not None and r.days_to_expiry <= crit_days:
        return "crit"
    if r.remaining_pct is not None and r.remaining_pct < warn_pct:
        return "warn"
    if r.days_to_expiry is not None and r.days_to_expiry <= warn_days:
        return "warn"
    return "ok"


def evaluate_alerts(r: BalanceResult) -> None:
    pct_limit = float(os.getenv("ALERT_REMAINING_PCT", "20"))
    day_limit = int(os.getenv("ALERT_EXPIRY_DAYS", "30"))
    if r.remaining_pct is not None and r.remaining_pct < pct_limit:
        r.alerts.append(f"Remaining credit {r.remaining_pct}% is below {pct_limit:g}%")
    if r.days_to_expiry is not None and r.days_to_expiry <= day_limit:
        r.alerts.append(f"Offer expires in {r.days_to_expiry} days")
    if r.status and r.status.lower() != "active":
        r.alerts.append(f"Status is {r.status}")


# ---------------------------------------------------------------------------
# Main check
# ---------------------------------------------------------------------------

def check_account(browser, upn: str) -> BalanceResult:
    result = BalanceResult(account=upn)
    context = browser.new_context(locale="en-US", viewport={"width": 1400, "height": 900})
    # Hide WebAuthn so Microsoft does not offer to create a passkey.
    context.add_init_script(
        "try { delete window.PublicKeyCredential; "
        "Object.defineProperty(navigator, 'credentials', {value: undefined}); } catch (e) {}"
    )
    page = context.new_page()
    try:
        password, totp_secret = get_secrets(upn)
        sign_in(page, upn, password, totp_secret)
        if "/balance" not in page.url.lower():
            page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
        page.get_by_text(re.compile("REMAINING", re.I)).first.wait_for(timeout=60000)
        page.wait_for_load_state("networkidle", timeout=30000)
        data = parse_balance(page.inner_text("body"))
        for k, v in data.items():
            setattr(result, k, v)
        result.ok = True
        evaluate_alerts(result)
    except Exception as exc:  # noqa: BLE001
        result.error = f"{type(exc).__name__}: {exc}"
        result.alerts.append("Check failed")
        try:
            result.screenshot_png = page.screenshot(full_page=True)
        except Exception:  # noqa: BLE001
            pass
    finally:
        context.close()
    return result


def run_checks(accounts: list[str]) -> list[BalanceResult]:
    headless = os.getenv("HEADLESS", "true").lower() != "false"
    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        for upn in accounts:
            print(f"Checking {upn} ...", flush=True)
            results.append(check_account(browser, upn))
        browser.close()
    return results


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def _fmt(v, suffix=""):
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.2f}{suffix}"
    return f"{v}{suffix}"


_SEV = {
    "ok": {"bg": "#ffffff", "bar": "#1e8e3e"},
    "warn": {"bg": "#fff8db", "bar": "#f2a600"},
    "crit": {"bg": "#fde8e8", "bar": "#d93025"},
}
_TD = "padding:10px;border-bottom:1px solid #e0e0e0"
_STRIPE_BORDER = "border-bottom:1px solid #e0e0e0"


def _row_html(r: BalanceResult) -> str:
    sev = severity(r)
    c = _SEV[sev]
    esc = htmllib.escape
    # The coloured stripe is its own narrow cell (not a thick border) so mail clients
    # do not resolve conflicting border corners to black.
    account = (
        f"<td width='5' bgcolor='{c['bar']}' style='width:5px;padding:0;background:{c['bar']};{_STRIPE_BORDER}'></td>"
        f"<td style='{_TD}'><b>{esc(r.account)}</b></td>"
    )
    if not r.ok:
        reason = esc((r.error or "unknown error").split("\n")[0].split(": ", 1)[-1][:160])
        return (
            f"<tr style='background:{c['bg']}'>{account}"
            f"<td colspan='5' style='{_TD};color:#a50e0e'>Check failed: {reason}</td></tr>"
        )
    pct = r.remaining_pct if r.remaining_pct is not None else 0.0
    width = max(2, min(100, pct))
    pct_text = f"{pct:.1f}".rstrip("0").rstrip(".")
    bar = (
        "<table cellpadding='0' cellspacing='0' style='width:120px;margin-top:4px'><tr>"
        "<td style='background:#e8eaed;height:6px;font-size:0;line-height:0'>"
        f"<div style='width:{width}%;height:6px;background:{c['bar']};font-size:0;line-height:0'>&nbsp;</div>"
        "</td></tr></table>"
    )
    crit_days = int(os.getenv("ALERT_CRITICAL_DAYS", "14"))
    warn_days = int(os.getenv("ALERT_EXPIRY_DAYS", "30"))
    date_style = ""
    if r.days_to_expiry is not None:
        if r.days_to_expiry <= crit_days:
            date_style = "color:#a50e0e;font-weight:bold"
        elif r.days_to_expiry <= warn_days:
            date_style = "color:#8a5a00;font-weight:bold"
    return (
        f"<tr style='background:{c['bg']}'>{account}"
        f"<td style='{_TD}'>{esc(r.status or '-')}</td>"
        f"<td style='{_TD}' align='right'><b style='font-size:15px'>{_fmt(r.remaining)}</b>"
        f"<div style='color:#555;font-size:11px'>{pct_text}% left</div>{bar}</td>"
        f"<td style='{_TD};color:#555' align='right'>{_fmt(r.used)}</td>"
        f"<td style='{_TD};color:#555' align='right'>{_fmt(r.total_credit)}</td>"
        f"<td style='{_TD};{date_style}'>{esc(r.end_date or '-')}</td></tr>"
    )


def build_email(results: list[BalanceResult]) -> tuple[str, str]:
    sevs = [severity(r) for r in results]
    needs_attention = any(s != "ok" for s in sevs)
    total_remaining = sum(r.remaining or 0 for r in results if r.ok)
    subject = (
        f"[{'ACTION' if needs_attention else 'OK'}] Azure Sponsorship balance - "
        f"{total_remaining:,.2f} USD remaining across {len(results)} account(s)"
    )
    th = "padding:8px 10px"
    head = (
        "<tr style='background:#f1f3f4;color:#555;font-size:11px;text-transform:uppercase;letter-spacing:.4px'>"
        f"<th style='padding:0;width:5px'></th><th align='left' style='{th}'>Account</th><th align='left' style='{th}'>Status</th>"
        f"<th align='right' style='{th}'>Remaining (USD)</th><th align='right' style='{th}'>Used</th>"
        f"<th align='right' style='{th}'>Total</th><th align='left' style='{th}'>End date</th></tr>"
    )
    legend = (
        "<table cellpadding='0' cellspacing='0' style='margin-top:14px;font-size:11px;color:#555'><tr>"
        "<td style='width:12px;height:12px;background:#d93025'></td>"
        "<td style='padding:0 14px 0 6px'>Red: remaining below 10%, expires within 14 days, not Active, or check failed</td>"
        "<td style='width:12px;height:12px;background:#f2a600'></td>"
        "<td style='padding:0 14px 0 6px'>Yellow: remaining below 20% or expires within 30 days</td>"
        "<td style='width:12px;height:12px;background:#1e8e3e'></td>"
        "<td style='padding:0 0 0 6px'>Green: OK</td></tr></table>"
    )
    html = (
        "<div style='font-family:Segoe UI,Arial,sans-serif;color:#222'>"
        "<table cellpadding='0' cellspacing='0' style='width:100%;max-width:960px;border-collapse:separate;border-spacing:0;font-size:13px'>"
        f"{head}{''.join(_row_html(r) for r in results)}</table>{legend}</div>"
    )
    return subject, html


def send_email(results: list[BalanceResult]) -> None:
    sender = os.environ["MAIL_SENDER"]
    to = [a.strip() for a in os.environ["MAIL_TO"].split(",") if a.strip()]
    cc = [a.strip() for a in os.getenv("MAIL_CC", "").split(",") if a.strip()]
    subject, html = build_email(results)

    attachments = [
        {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": f"error-{alias_of(r.account)}.png",
            "contentType": "image/png",
            "contentBytes": base64.b64encode(r.screenshot_png).decode(),
        }
        for r in results
        if r.screenshot_png
    ]
    message = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": html},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in cc],
        "attachments": attachments,
    }
    token = _credential().get_token("https://graph.microsoft.com/.default").token
    resp = requests.post(
        f"{GRAPH_URL}/users/{sender}/sendMail",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"message": message, "saveToSentItems": True},
        timeout=60,
    )
    if resp.status_code >= 300:
        raise RuntimeError(f"Graph sendMail failed {resp.status_code}: {resp.text}")
    print(f"Email sent to {', '.join(to)}")


# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-email", action="store_true", help="Print results only")
    args = parser.parse_args()

    accounts = [a.strip() for a in os.environ["ACCOUNTS"].split(",") if a.strip()]
    results = run_checks(accounts)

    printable = [{k: v for k, v in asdict(r).items() if k != "screenshot_png"} for r in results]
    print(json.dumps(printable, indent=2))

    if not args.no_email:
        send_email(results)

    # Non-zero exit marks the job execution as failed in Azure if any account failed.
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
