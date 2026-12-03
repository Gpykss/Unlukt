"""Transactional emails, sent through Resend's HTTP API.

Sending an email is just an authenticated POST:
    POST https://api.resend.com/emails
    Authorization: Bearer <RESEND_API_KEY>
    {"from": ..., "to": ..., "subject": ..., "html": ...}

Anything a user typed (names, reasons, addresses) is escaped with html.escape before it goes
into the email's HTML, so nobody can inject links or markup into our emails.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlsplit

import requests

from .common import number_or

log = logging.getLogger(__name__)

FROM_EMAIL = "Unlukt <noreply@unlukt.com>"
ADMIN_EMAIL = "support@unlukt.com"
SITE_URL = "https://unlukt.com"
BUTTON = "background:#e11d48;color:#fff;padding:10px 20px;border-radius:8px;text-decoration:none;"
BIG_BUTTON = ("background-color: {color}; color: white; padding: 12px 24px; text-decoration: none; "
              "border-radius: 6px; font-weight: bold; font-size: 16px;")
CARD = "font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; background-color: #f9f9f9; padding: 20px; border-radius: 8px;"


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def send(api_key: str, *, to: str, subject: str, body_html: str) -> bool:
    """Send one email. Returns False (and logs) on failure — an email problem never breaks the action."""
    try:
        res = requests.post("https://api.resend.com/emails", timeout=20,
                            headers={"Authorization": f"Bearer {api_key}"},
                            json={"from": FROM_EMAIL, "to": to, "subject": subject, "html": body_html})
        if not res.ok:
            log.error("Email to %s failed: %s %s", to, res.status_code, res.text[:200])
            return False
        log.info("Email sent to %s: %s", to, subject)
        return True
    except requests.RequestException as e:
        log.error("Email send error: %s", e)
        return False


def site_action_link(firebase_link: str, mode: str) -> str:
    """Email links open a page on unlukt.com itself (Firebase's own page lives on another domain,
    where the site's API key is refused — that's why links used to say "expired")."""
    code = (parse_qs(urlsplit(firebase_link).query).get("oobCode") or [None])[0]
    if not code:
        raise ValueError("No action code in link")
    return f"{SITE_URL}/auth/action?mode={mode}&oobCode={quote(code, safe='')}"


def _card(title: str, text: str, link: str, label: str, foot: str, color: str = "#4f46e5") -> str:
    return f"""
    <div style="{CARD}">
      <h2 style="color: #333; text-align: center;">{title}</h2>
      <p style="color: #555; font-size: 16px; line-height: 1.5;">{text}</p>
      <div style="text-align: center; margin: 30px 0;">
        <a href="{link}" style="{BIG_BUTTON.format(color=color)}">{label}</a>
      </div>
      <p style="color: #777; font-size: 14px; text-align: center;">{foot}</p>
    </div>"""


# ── Templates (each returns (subject, html)) ─────────────────────────────────
def verification(link: str):
    return "Verify Your Email Address", _card(
        "Welcome to Unlukt!", "Thank you for joining our community. Please verify your email address to unlock your full access.",
        link, "Verify Email Address", "If you didn't create this account, you can safely ignore this email.")


def password_reset(link: str):
    return "Reset Your Password", _card(
        "Password Reset Request", "We received a request to reset your password. Click the button below to choose a new password.",
        link, "Reset Password", "If you didn't request a password reset, you can safely ignore this email.")


def social_welcome(name: str):
    return "Welcome to Unlukt! 🎉", _card(
        f"Welcome to Unlukt, {esc(name)}! 🎉",
        "You've successfully signed up using your social account. You're all set to start exploring the best content from your favorite creators.",
        f"{SITE_URL}/discover", "Start Exploring", "If you have any questions, reply directly to this email — we're happy to help!",
        color="#ef4444")


def welcome(name: str):
    return "Welcome to Unlukt! 🎉", _card(
        f"Welcome to the Community, {esc(name)}!",
        "We are thrilled to have you here at Unlukt. Dive in to explore the best content from your favorite creators.",
        f"{SITE_URL}/discover", "Start Exploring", "If you run into any issues, you can reply directly to this email.")


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%d/%m/%Y, %H:%M:%S UTC")


def kyc_submitted(u: dict):
    return (f"🔔 New KYC Application — {esc(u.get('displayName') or u.get('email'))}", f"""
        <h2>New Creator KYC Submitted</h2>
        <p><b>Name:</b> {esc(u.get('displayName') or 'N/A')}</p>
        <p><b>Email:</b> {esc(u.get('email') or 'N/A')}</p>
        <p><b>Username:</b> @{esc(u.get('username') or 'N/A')}</p>
        <p><b>Submitted:</b> {_now_text()}</p>
        <p><a href="{SITE_URL}/admin/kyc" style="{BUTTON}">Review Application →</a></p>""")


def kyc_decision(u: dict, approved: bool):
    name = esc(u.get("displayName") or "there")
    if approved:
        return "🎉 Your Creator Application is Approved!", f"""
        <h2>Welcome to the Creator Family! 🎉</h2>
        <p>Hi {name},</p>
        <p>Great news — your identity has been verified and your creator account is now <b>active</b>.</p>
        <p>You can now start publishing content, set subscription prices, and earn money from your fans.</p>
        <p><a href="{SITE_URL}/dashboard" style="{BUTTON}">Go to Dashboard →</a></p>
        <p style="color:#888;font-size:12px;">The Unlukt Team</p>"""
    reason = f"<p><b>Reason:</b> {esc(u['kycRejectionReason'])}</p>" if u.get("kycRejectionReason") else ""
    return "❌ Creator Application Update", f"""
        <h2>Application Status Update</h2>
        <p>Hi {name},</p>
        <p>Unfortunately, your creator application was <b>not approved</b> at this time.</p>
        {reason}
        <p>If you believe this is an error or would like to reapply, please contact our support team.</p>
        <p><a href="mailto:{ADMIN_EMAIL}" style="{BUTTON}">Contact Support</a></p>
        <p style="color:#888;font-size:12px;">The Unlukt Team</p>"""


def withdrawal_requested(w: dict, user_name: str, user_email: str):
    amount = f"{number_or(w.get('amount'), 0):.2f}"
    currency = f"({esc(w['currency'])})" if w.get("currency") else ""
    return (f"💸 Withdrawal Request — {esc(user_name)} (${amount})", f"""
        <h2>New Withdrawal Request</h2>
        <p><b>User:</b> {esc(user_name)} ({esc(user_email)})</p>
        <p><b>Amount:</b> ${amount}</p>
        <p><b>Method:</b> {esc(w.get('method') or 'N/A')} {currency}</p>
        <p><b>Wallet/Account:</b> {esc(w.get('walletAddress') or w.get('accountNumber') or 'N/A')}</p>
        <p><b>Submitted:</b> {_now_text()}</p>
        <p><a href="{SITE_URL}/admin" style="{BUTTON}">Review in Admin →</a></p>""")


def payout_requested(p: dict, u: dict, email: str):
    amount = (p.get("amountMinor") or 0) / 100
    fee = (p.get("networkFeeMinor") or 0) / 100
    who = u.get("displayName") or u.get("username") or p.get("creatorId")
    return (f"💸 Payout Request — {esc(who)} (${amount:.2f})", f"""
        <h2>New Payout Request</h2>
        <p><b>Creator:</b> {esc(u.get('displayName') or 'N/A')} (@{esc(u.get('username') or '')}, {esc(email)})</p>
        <p><b>Amount:</b> ${amount:.2f} (fee ${fee:.2f})</p>
        <p><b>USDT address:</b> {esc(p.get('payoutAddress') or 'N/A')}</p>
        <p><a href="{SITE_URL}/admin/payouts" style="{BUTTON}">Review payouts →</a></p>""")


def withdrawal_decision(w: dict, name: str, approved: bool):
    amount = f"{number_or(w.get('amount'), 0):.2f}"
    if approved:
        return f"✅ Withdrawal of ${amount} Approved", f"""
        <h2>Your Withdrawal is Approved! ✅</h2>
        <p>Hi {esc(name)},</p>
        <p>Your withdrawal of <b>${amount}</b> has been approved and is being processed.</p>
        <p>Please allow 1–3 business days for the funds to arrive depending on your chosen method.</p>
        <p style="color:#888;font-size:12px;">The Unlukt Team</p>"""
    reason = f"<p><b>Reason:</b> {esc(w['rejectionReason'])}</p>" if w.get("rejectionReason") else ""
    return "❌ Withdrawal Request Update", f"""
        <h2>Withdrawal Request Update</h2>
        <p>Hi {esc(name)},</p>
        <p>Your withdrawal request of <b>${amount}</b> could not be processed at this time.</p>
        {reason}
        <p>Your balance has been restored. Please contact support if you have questions.</p>
        <p><a href="mailto:{ADMIN_EMAIL}" style="{BUTTON}">Contact Support</a></p>
        <p style="color:#888;font-size:12px;">The Unlukt Team</p>"""


def subscription_expiring(user_name: str, creator_name: str, hours_left: int, ends_on: str):
    return (f"⏳ Your subscription to {creator_name} expires in {hours_left}h", f"""
        <h2>Your Subscription is Expiring Soon ⏳</h2>
        <p>Hi {esc(user_name or 'there')},</p>
        <p>Your subscription to <b>{esc(creator_name)}</b> will expire in approximately <b>{hours_left} hours</b>.</p>
        <p>To keep enjoying their exclusive content, top up your wallet and renew your subscription before it expires.</p>
        <p><a href="{SITE_URL}/wallet" style="{BUTTON}">Top Up Wallet →</a></p>
        <p style="color:#888;font-size:12px;">This reminder was sent because your subscription ends on {ends_on}.</p>
        <p style="color:#888;font-size:12px;">The Unlukt Team</p>""")
