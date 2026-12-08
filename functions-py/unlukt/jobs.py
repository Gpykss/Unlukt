"""Scheduled jobs (run by Cloud Scheduler, no user involved)."""

from __future__ import annotations

import logging

from google.cloud.firestore import FieldFilter

from . import emails, money
from .accounts import email_of
from .common import SERVER_TIMESTAMP, data, now_ms, number_or, to_millis, ts

log = logging.getLogger(__name__)


def subscription_expiry_reminder(db, resend_key: str) -> int:
    """Email fans whose subscription ends within 48 hours (once per subscription period)."""
    now = now_ms()
    snap = (db.collection("subscriptions")
            .where(filter=FieldFilter("status", "==", "active"))
            .where(filter=FieldFilter("expiresAt", "<=", ts(now + 48 * 3600 * 1000)))
            .where(filter=FieldFilter("expiresAt", ">", ts(now)))
            .stream())
    sent = 0
    for doc in snap:
        sub = data(doc)
        if sub.get("reminderSent"):
            continue  # don't double-send (subscribe() clears this flag when the fan renews)
        user = data(db.document(f"users/{sub.get('userId')}").get())
        if not user:
            continue
        to = email_of(db, sub["userId"], user.get("email") or "")
        if not to:
            continue
        creator = data(db.document(f"users/{sub.get('creatorId')}").get())
        expires_ms = to_millis(sub.get("expiresAt")) or now
        subject, body = emails.subscription_expiring(user.get("displayName"), creator.get("displayName") or "your creator",
                                                     round((expires_ms - now) / 3600000), ts(expires_ms).strftime("%d/%m/%Y"))
        emails.send(resend_key, to=to, subject=subject, body_html=body)
        doc.reference.update({"reminderSent": True})
        sent += 1
    log.info("Expiry reminders sent: %s", sent)
    return sent


def refund_no_show_calls(db) -> int:
    """Refund booked calls that never happened — even if nobody opens the app.

    After the slot + 10 minutes: a call nobody started, or one where only one side ever joined.
    """
    snap = db.collection("call_bookings").where(filter=FieldFilter("status", "in", ["confirmed", "in_progress"])).stream()
    now, refunded = now_ms(), 0
    for doc in snap:
        b = data(doc)
        end_ms = (to_millis(b.get("scheduledAt")) or 0) + (number_or(b.get("duration"), 30) + 10) * 60000
        if now < end_ms:
            continue
        never_started = b.get("status") == "confirmed" and not b.get("callStartedAt")
        someone_missing = b.get("status") == "in_progress" and (not b.get("userEnteredCallAt") or not b.get("creatorEnteredCallAt"))
        if not never_started and not someone_missing:
            continue
        if not b.get("ledgerTxId") and b.get("legacyVerified") is not True:
            continue  # old bookings: support handles them by hand
        try:
            money.refund_call(db, b["userId"], {"bookingId": doc.id, "reason": "Call never started"})
            refunded += 1
        except Exception as e:  # noqa: BLE001 — one bad booking must not stop the sweep
            log.warning("No-show refund skipped for %s: %s", doc.id, getattr(e, "message", e))
    log.info("No-show sweep: %s refunded", refunded)
    return refunded


def send_call_reminders(db) -> int:
    """Turn due call reminders into in-app notifications (the "starts in 2 minutes" ping).

    book_call() queues one scheduled_notifications doc per booking. Each minute we pick up the ones
    whose sendAt has just passed (last 2 minutes only, so an old backlog never floods anyone).
    The notifications and the sent=True mark go in ONE batch: either both happen or neither does,
    so a crash can't send the same reminder twice.
    """
    now = now_ms()
    due = (db.collection("scheduled_notifications")
           .where(filter=FieldFilter("sent", "==", False))
           .where(filter=FieldFilter("sendAt", "<=", ts(now)))
           .where(filter=FieldFilter("sendAt", ">=", ts(now - 2 * 60 * 1000)))
           .limit(50)  # 50 × (2 people + 1 mark) stays well under Firestore's 500-writes-per-batch
           .get())
    if not due:
        return 0
    batch = db.batch()
    for doc in due:
        n = data(doc)
        for user_id in (n.get("userIds") or [])[:5]:
            batch.set(db.collection("notifications").document(), {
                "userId": user_id, "type": n.get("type") or "call_reminder", "message": n.get("message"),
                "bookingId": n.get("bookingId"), "read": False, "createdAt": SERVER_TIMESTAMP,
            })
        batch.update(doc.reference, {"sent": True, "sentAt": SERVER_TIMESTAMP})
    batch.commit()
    log.info("Sent %d call reminder(s)", len(due))
    return len(due)
