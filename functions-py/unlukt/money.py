"""In-app purchases paid from the fan's wallet: tips, calls, subscriptions, communities, lives.

How every purchase works (the same five steps each time):
  1. The app says WHAT the fan wants ("tip $5", "30-min video call at 3pm") plus a requestId.
  2. The server looks up the REAL price itself (pricing.py) — the app's number is only a check.
  3. One Firestore transaction: read the fan's balance → refuse if too low → debit the fan,
     pay the creator (80% / 90% / 80+5), write the ledger and history rows.
  4. The result is saved inside the ledger document.
  5. If the same requestId comes again (double tap, flaky network) the saved result is returned
     and nothing is charged again. This is called idempotency.

Balances: fan money → user_balances/{uid}.balance (dollars); creator money →
creator_balances/{uid}.availableBalance (dollars). The ledger itself is in cents.
"""

from __future__ import annotations

import email.utils
import math
import random
import re

from google.cloud.firestore import FieldFilter

from . import pricing as P
from .common import (DELETE_FIELD, INCREMENT, SERVER_TIMESTAMP, data, fail, first_set, js_floor, js_or, js_truthy, money, number_or,
                     month_label, now_ms, num, round2, run_transaction, to_millis, to_minor, ts,
                     tx_get, tx_query)
from .ledger import resolve_split, sale_lines, write_referral
from .ledger_math import assert_balanced

EARNINGS_SHARDS = 10
STALE_BOOKING_GRACE_MS = 30 * 60 * 1000
OPEN_BOOKING = ["confirmed", "in_progress"]
DAY_MS = 24 * 3600 * 1000


# ── Small helpers ────────────────────────────────────────────────────────────
def clean_id(s) -> str:
    """The app's requestId, reduced to safe characters (it becomes part of a document ID)."""
    v = re.sub(r"[^\w-]", "", str(s or ""), flags=re.ASCII)[:64]
    if len(v) < 8:
        fail("invalid-argument", "Missing request id")
    return v


def fan_name(db, uid: str) -> dict:
    """Name and avatar to show in the creator's notification."""
    d = data(db.document(f"users/{uid}").get())
    return {
        "name": d.get("displayName") or d.get("username") or "Someone",
        "username": d.get("username") or None,
        "avatar": d.get("profilePicture") or d.get("avatar") or None,
    }


def price_changed(expected, price: float) -> bool:
    """True when the price the fan saw differs from the server's price by a cent or more."""
    return expected is not None and abs(num(expected) - price) > 0.009


# ── The core: one sale inside a transaction ──────────────────────────────────
def prepare_sale(tx, db, *, fan_uid: str, creator_id: str, gross_minor: int) -> dict:
    """READ phase of a sale: who gets what, and does the fan have enough money?"""
    if not isinstance(gross_minor, int) or gross_minor <= 0:
        fail("invalid-argument", "Invalid amount")
    if fan_uid == creator_id:
        fail("failed-precondition", "You can't pay yourself")
    split = resolve_split(tx, db, creator_id, gross_minor)
    balance = to_minor(data(tx_get(tx, db.document(f"user_balances/{fan_uid}"))).get("balance") or 0)
    if balance < gross_minor:
        fail("failed-precondition",
             f"Insufficient balance. You have {money(balance)} but need {money(gross_minor)}. Please top up your wallet.")
    return {"split": split, "balanceMinor": balance}


def write_sale(tx, db, prep: dict, *, tx_id: str, fan_uid: str, creator_id: str, gross_minor: int,
               type: str, description: str, meta: dict | None = None, result: dict | None = None) -> dict:
    """WRITE phase of a sale. Returns the amounts so the caller can store them on its own records."""
    meta = meta or {}
    split = prep["split"]
    net, fee, ref_fee = split["creatorNet"], split["platformFee"], split["referralFee"]
    after = prep["balanceMinor"] - gross_minor
    lines = sale_lines(f"fan:{fan_uid}", creator_id, gross_minor, split)

    tx.set(db.document(f"ledger/{tx_id}"), {
        "type": type, "fanId": fan_uid, "creatorId": creator_id, "grossMinor": gross_minor,
        "creatorNetMinor": net, "platformFeeMinor": fee, "referralFeeMinor": ref_fee,
        "referrerId": split.get("referrerId"), "feeBps": split.get("feeBps"),
        "lines": lines, "idempotencyKey": tx_id, "meta": meta, "result": result or {},
        "createdAt": SERVER_TIMESTAMP,
    })
    tx.set(db.document(f"user_balances/{fan_uid}"),
           {"userId": fan_uid, "balance": after / 100, "updatedAt": SERVER_TIMESTAMP}, merge=True)
    tx.set(db.document(f"wallets/{fan_uid}"),
           {"userId": fan_uid, "balanceMinor": after, "updatedAt": SERVER_TIMESTAMP}, merge=True)
    tx.set(db.document(f"creator_balances/{creator_id}"), {
        "creatorId": creator_id,
        "availableBalance": INCREMENT(net / 100),
        "totalEarnings": INCREMENT(net / 100),
        "monthlyEarnings": {month_label(): INCREMENT(net / 100)},
        "updatedAt": SERVER_TIMESTAMP,
    }, merge=True)
    tx.set(db.document(f"creatorEarnings/{creator_id}/shards/{random.randrange(EARNINGS_SHARDS)}"),
           {"availableMinor": INCREMENT(net)}, merge=True)
    tx.set(db.document(f"purchases/{tx_id}"), {
        "creatorId": creator_id, "fanId": fan_uid, "type": type, "grossMinor": gross_minor,
        "feeBps": split.get("feeBps"), "platformFeeMinor": fee, "referralFeeMinor": ref_fee,
        "creatorNetMinor": net, **meta, "createdAt": SERVER_TIMESTAMP,
    })
    tx.set(db.document(f"creators/{creator_id}/fans/{fan_uid}"),
           {"lifetimeSpendMinor": INCREMENT(gross_minor), "lastPurchaseAt": SERVER_TIMESTAMP}, merge=True)
    tx.set(db.collection("transactions").document(f"{tx_id}_debit"), {
        "userId": fan_uid, "creatorId": creator_id, "amount": -gross_minor / 100, "type": "debit",
        "contentType": type, "description": description, "balanceAfter": after / 100,
        "ledgerTxId": tx_id, "createdAt": SERVER_TIMESTAMP,
    })
    write_referral(tx, db, split, creator_id=creator_id, source=type, ledger_tx_id=tx_id)
    return {
        "creatorEarning": net / 100, "platformFee": fee / 100, "ambassadorCommission": ref_fee / 100,
        "ambassadorId": split.get("referrerId"), "balanceAfter": after / 100,
    }


# ── Reversing a sale (full refund) ───────────────────────────────────────────
def prepare_reverse(tx, db, sale: dict) -> dict:
    """READ phase of a refund. `sale` = {txId, fanUid, creatorId, grossMinor, creatorNetMinor,
    referralFeeMinor, referrerId}."""
    refund_snap = tx_get(tx, db.document(f"ledger/{sale['txId']}_refund"))
    bal = data(tx_get(tx, db.document(f"user_balances/{sale['fanUid']}")))
    amb_unclaimed = 0
    if sale["referralFeeMinor"] > 0 and sale.get("referrerId"):
        amb = data(tx_get(tx, db.document(f"users/{sale['referrerId']}")))
        amb_unclaimed = max(0, to_minor(amb.get("ambassadorBalance") or 0))
    return {"already": refund_snap.exists, "balanceMinor": to_minor(bal.get("balance") or 0),
            "ambUnclaimedMinor": amb_unclaimed}


def write_reverse(tx, db, prep: dict, sale: dict, *, reason: str, description: str) -> None:
    """WRITE phase of a refund: fan gets everything back; creator's and ambassador's shares come back out."""
    if prep["already"]:
        return  # refunded before — never twice
    fan, creator, gross = sale["fanUid"], sale["creatorId"], sale["grossMinor"]
    net, ref_fee = sale["creatorNetMinor"], sale["referralFeeMinor"] or 0
    after = prep["balanceMinor"] + gross
    lines = [
        {"account": f"fan:{fan}", "deltaMinor": gross},
        {"account": f"creator:{creator}:available", "deltaMinor": -net},
        {"account": "platform:revenue", "deltaMinor": -(gross - net - ref_fee)},
    ]
    if ref_fee > 0:
        lines.append({"account": f"ambassador:{sale['referrerId']}", "deltaMinor": -ref_fee})
    assert_balanced(lines)

    tx.set(db.document(f"ledger/{sale['txId']}_refund"), {
        "type": "refund", "reason": reason, "refundOf": sale["txId"], "fanId": fan, "creatorId": creator,
        "grossMinor": gross, "lines": lines, "createdAt": SERVER_TIMESTAMP,
    })
    tx.set(db.document(f"user_balances/{fan}"), {"userId": fan, "balance": after / 100, "updatedAt": SERVER_TIMESTAMP}, merge=True)
    tx.set(db.document(f"wallets/{fan}"), {"userId": fan, "balanceMinor": after, "updatedAt": SERVER_TIMESTAMP}, merge=True)
    if net > 0:
        tx.set(db.document(f"creator_balances/{creator}"), {
            "availableBalance": INCREMENT(-net / 100), "totalEarnings": INCREMENT(-net / 100),
            "monthlyEarnings": {month_label(): INCREMENT(-net / 100)}, "updatedAt": SERVER_TIMESTAMP,
        }, merge=True)
        tx.set(db.document(f"creatorEarnings/{creator}/shards/0"), {"availableMinor": INCREMENT(-net)}, merge=True)
    if ref_fee > 0 and sale.get("referrerId"):
        # Take the commission back from what the ambassador hasn't claimed yet; anything already
        # claimed comes out of their withdrawable earnings instead.
        from_unclaimed = min(prep["ambUnclaimedMinor"], ref_fee)
        from_earnings = ref_fee - from_unclaimed
        tx.set(db.document(f"users/{sale['referrerId']}"), {
            "ambassadorBalance": INCREMENT(-from_unclaimed / 100),
            "totalCommissionEarned": INCREMENT(-ref_fee / 100),
        }, merge=True)
        if from_earnings > 0:
            tx.set(db.document(f"creator_balances/{sale['referrerId']}"),
                   {"availableBalance": INCREMENT(-from_earnings / 100), "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(db.document(f"referralCommissions/{sale['txId']}"),
               {"status": "reversed", "reversedAt": SERVER_TIMESTAMP}, merge=True)
    tx.set(db.collection("transactions").document(f"{sale['txId']}_refund"), {
        "userId": fan, "creatorId": creator, "amount": gross / 100, "type": "refund",
        "description": description, "balanceAfter": after / 100, "ledgerTxId": sale["txId"],
        "createdAt": SERVER_TIMESTAMP,
    })


def sale_from(ledger_snap, legacy: dict) -> dict:
    """The sale to reverse: from its ledger document, or (older records) from fields saved on the booking."""
    if ledger_snap is not None and ledger_snap.exists:
        l = data(ledger_snap)
        return {"txId": ledger_snap.id, "fanUid": l.get("fanId"), "creatorId": l.get("creatorId"),
                "grossMinor": l.get("grossMinor"), "creatorNetMinor": l.get("creatorNetMinor") or 0,
                "referralFeeMinor": l.get("referralFeeMinor") or 0, "referrerId": l.get("referrerId")}
    amount = legacy.get("amount") or 0
    earning = legacy.get("creatorEarning")
    return {
        "txId": legacy["txId"], "fanUid": legacy["fanUid"], "creatorId": legacy["creatorId"],
        "grossMinor": to_minor(amount),
        "creatorNetMinor": to_minor(earning if earning is not None else num(amount) * 0.8),
        "referralFeeMinor": to_minor(legacy.get("ambassadorCommission") or 0),
        "referrerId": legacy.get("ambassadorId"),
    }


# ── Idempotency ──────────────────────────────────────────────────────────────
def prior(db, tx_id: str) -> dict | None:
    """If this request already went through, its first result (checked BEFORE re-validating, so a
    slow-network retry never answers "price changed" after the fan was already charged)."""
    snap = db.document(f"ledger/{tx_id}").get()
    return {**(data(snap).get("result") or {}), "duplicate": True} if snap.exists else None


def once(db, tx_id: str, work):
    """Run work(tx) in a transaction — unless ledger/{tx_id} already exists (then return its result)."""
    def guarded(tx):
        done = tx_get(tx, db.document(f"ledger/{tx_id}"))
        if done.exists:
            return {**(data(done).get("result") or {}), "duplicate": True}
        return work(tx)
    return run_transaction(db, guarded)


# ── Tips ─────────────────────────────────────────────────────────────────────
def tip(db, uid: str, d: dict) -> dict:
    tx_id = f"tip_{uid}_{clean_id(d.get('requestId'))}"
    early = prior(db, tx_id)
    if early:
        return early
    creator_id = str(d.get("creatorId") or "")
    amount = round2(d.get("amount"))
    if not creator_id:
        fail("invalid-argument", "Missing creator")
    if not (1 <= amount <= 10000):  # also false for NaN ("abc", missing)
        fail("invalid-argument", "Tip must be between $1 and $10,000")
    creator_snap = db.document(f"users/{creator_id}").get()
    if not creator_snap.exists:
        fail("not-found", "Creator not found")
    me = fan_name(db, uid)
    gift = ({"giftId": str(d["giftId"])[:40], "giftEmoji": str(d.get("giftEmoji") or "")[:8],
             "giftName": str(d.get("giftName") or "")[:40]}
            if d.get("giftId") else {"giftId": None, "giftEmoji": None, "giftName": None})
    message = str(d["message"])[:500] if d.get("message") else None
    creator_name = data(creator_snap).get("displayName") or "creator"

    def work(tx):
        gross = to_minor(amount)
        prep = prepare_sale(tx, db, fan_uid=uid, creator_id=creator_id, gross_minor=gross)
        result = {"tipId": tx_id, "amount": amount}
        gift_text = f" ({gift['giftEmoji']} {gift['giftName']})" if gift["giftEmoji"] else ""
        s = write_sale(tx, db, prep, tx_id=tx_id, fan_uid=uid, creator_id=creator_id, gross_minor=gross,
                       type="tip", description=f"Tip to {creator_name}{gift_text}", meta={**gift}, result=result)
        tx.set(db.document(f"tips/{tx_id}"), {
            "fromUserId": uid, "toCreatorId": creator_id, "amount": amount, "creatorEarning": s["creatorEarning"],
            "platformFee": s["platformFee"], "ambassadorCommission": s["ambassadorCommission"],
            "ambassadorId": s["ambassadorId"], **gift, "message": message, "ledgerTxId": tx_id,
            "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.collection("notifications").document(), {
            "type": "tip", "userId": creator_id, "actorId": uid, "actorName": me["name"],
            "actorAvatar": me["avatar"], "actorUsername": me["username"],
            "message": f"sent you a tip of ${amount:.2f}", "amount": amount, "read": False,
            "createdAt": SERVER_TIMESTAMP,
        })
        return {**result, "balanceAfter": s["balanceAfter"]}

    return once(db, tx_id, work)


# ── Calls ────────────────────────────────────────────────────────────────────
def is_open_booking(b: dict, now: int) -> bool:
    """A confirmed / in-progress booking whose slot (plus 30 min grace) hasn't passed yet."""
    if b.get("status") not in OPEN_BOOKING:
        return False
    start = to_millis(b.get("scheduledAt")) or 0
    return now < start + number_or(b.get("duration"), 30) * 60000 + STALE_BOOKING_GRACE_MS


def _open_bookings_query(db, field: str, value: str):
    return (db.collection("call_bookings")
            .where(filter=FieldFilter(field, "==", value))
            .where(filter=FieldFilter("status", "in", OPEN_BOOKING)))


def creator_call_status(db, creator_id: str) -> dict:
    """Is the creator already booked? (The booking screen shows "busy until …".)"""
    now = now_ms()
    open_ = sorted((data(x) for x in _open_bookings_query(db, "creatorId", creator_id).stream()
                    if is_open_booking(data(x), now)),
                   key=lambda b: to_millis(b.get("scheduledAt")) or 0)
    if not open_:
        return {"busy": False}
    return {"busy": True, "scheduledAt": to_millis(open_[0].get("scheduledAt")), "status": open_[0].get("status")}


def book_call(db, uid: str, d: dict) -> dict:
    tx_id = f"call_{uid}_{clean_id(d.get('requestId'))}"
    early = prior(db, tx_id)
    if early:
        return early
    creator_id = str(d.get("creatorId") or "")
    call_type = "voice" if d.get("callType") == "voice" else "video"
    duration = num(d.get("duration"))
    scheduled_ms = num(d.get("scheduledAt"))
    note = str(d["note"])[:500] if d.get("note") else ""
    if not creator_id or creator_id == uid:
        fail("invalid-argument", "Invalid creator")
    if duration not in P.CALL_DURATIONS:
        fail("invalid-argument", "Invalid call length")
    duration = int(duration)
    now = now_ms()
    if not math.isfinite(scheduled_ms) or scheduled_ms < now + 60 * 1000:
        fail("invalid-argument", "Pick a time at least 2 minutes from now")
    if scheduled_ms > now + 60 * DAY_MS:
        fail("invalid-argument", "Bookings can be made up to 60 days ahead")
    scheduled_ms = int(scheduled_ms)

    creator_snap = db.document(f"users/{creator_id}").get()
    avail = data(db.document(f"creator_availability/{creator_id}").get())
    sub_snap = db.document(f"subscriptions/{uid}_{creator_id}").get()
    if not creator_snap.exists:
        fail("not-found", "Creator not found")
    creator_user = data(creator_snap)
    if first_set(avail.get("callsEnabled"), creator_user.get("callsEnabled"), True) is False:
        fail("failed-precondition", "This creator isn't taking calls right now")
    tier = P.active_tier(data(sub_snap) if sub_snap.exists else None)
    price = P.call_price(type=call_type, duration=duration, creator_user=creator_user, availability=avail, tier=tier)
    if price_changed(d.get("expectedPrice"), price):
        fail("failed-precondition", f"The price changed to ${price:.2f} — please review and book again")
    me = fan_name(db, uid)
    booking_ref = db.collection("call_bookings").document()

    def work(tx):
        # One open booking per creator, and one per fan
        c_open = tx_query(tx, _open_bookings_query(db, "creatorId", creator_id))
        f_open = tx_query(tx, _open_bookings_query(db, "userId", uid))
        t = now_ms()
        if any(is_open_booking(data(x), t) for x in c_open):
            fail("failed-precondition",
                 "This creator already has a call booked. New bookings open once that call is completed or cancelled.")
        if any(is_open_booking(data(x), t) for x in f_open):
            fail("failed-precondition", "You already have an active booking. Finish or cancel it first.")
        gross = to_minor(price)
        prep = prepare_sale(tx, db, fan_uid=uid, creator_id=creator_id, gross_minor=gross)
        result = {"bookingId": booking_ref.id, "price": price}
        s = write_sale(tx, db, prep, tx_id=tx_id, fan_uid=uid, creator_id=creator_id, gross_minor=gross,
                       type=f"{call_type}_call", description=f"{call_type.capitalize()} call booking",
                       meta={"bookingId": booking_ref.id}, result=result)
        scheduled = ts(scheduled_ms)
        tx.set(booking_ref, {
            "type": call_type, "creatorId": creator_id, "userId": uid, "duration": duration, "price": price,
            "creatorEarning": s["creatorEarning"], "platformFee": s["platformFee"],
            "ambassadorCommission": s["ambassadorCommission"], "ambassadorId": s["ambassadorId"],
            "scheduledAt": scheduled, "note": note, "status": "confirmed", "creatorPaid": True,
            "userEnded": False, "creatorEnded": False, "ledgerTxId": tx_id, "tier": tier,
            "createdAt": SERVER_TIMESTAMP,
        })
        when = email.utils.formatdate(scheduled_ms / 1000, usegmt=True)
        tx.set(db.collection("notifications").document(), {
            "userId": creator_id, "type": "call_booking", "actorId": uid, "actorName": me["name"],
            "actorAvatar": me["avatar"], "message": f"booked a {duration}-min {call_type} call for {when}",
            "bookingId": booking_ref.id, "scheduledAt": scheduled, "read": False, "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.collection("scheduled_notifications").document(), {
            "userIds": [uid, creator_id], "type": "call_reminder",
            "message": f"Your {duration}-min {call_type} call starts in 2 minutes! Join the waiting room now.",
            "bookingId": booking_ref.id, "sendAt": ts(max(now_ms(), scheduled_ms - 2 * 60 * 1000)),
            "sent": False, "createdAt": SERVER_TIMESTAMP,
        })
        return {**result, "balanceAfter": s["balanceAfter"]}

    return once(db, tx_id, work)


def refund_call(db, uid: str, d: dict) -> dict:
    """Fan cancels / creator rejects / nobody showed up after the slot → full refund."""
    booking_ref = db.document(f"call_bookings/{str(d.get('bookingId') or '')}")
    reason = str(d["reason"])[:300] if d.get("reason") else None
    notify = {}

    def work(tx):
        b_snap = tx_get(tx, booking_ref)
        if not b_snap.exists:
            fail("not-found", "Booking not found")
        b = data(b_snap)
        by_creator = b.get("creatorId") == uid
        if not by_creator and b.get("userId") != uid:
            fail("permission-denied", "You're not part of this booking")
        end_ms = (to_millis(b.get("scheduledAt")) or 0) + number_or(b.get("duration"), 30) * 60000
        slot_over = now_ms() >= end_ms - 60 * 1000
        # A call one side "started" alone, that the other never joined, is a no-show
        fan_never_joined = b.get("status") == "in_progress" and slot_over and not b.get("userEnteredCallAt")
        creator_never_joined = b.get("status") == "in_progress" and slot_over and not b.get("creatorEnteredCallAt")
        no_show = fan_never_joined or creator_never_joined
        if b.get("status") != "confirmed" and not no_show:
            fail("failed-precondition", f"This call can't be refunded (status: {b.get('status')})")
        expired = (slot_over and not b.get("callStartedAt")) or no_show
        status = "rejected" if by_creator and not expired else "refunded" if expired else "cancelled"

        if not b.get("ledgerTxId") and b.get("legacyVerified") is not True:
            # Bookings from before server payments could carry any price — an admin checks them by hand
            fail("failed-precondition",
                 "This booking was made before our payment upgrade — support will process the refund. Contact support@unlukt.com")
        ledger_snap = tx_get(tx, db.document(f"ledger/{b['ledgerTxId']}")) if b.get("ledgerTxId") else None
        sale = sale_from(ledger_snap, {
            "txId": b.get("ledgerTxId") or f"legacy_call_{b_snap.id}", "fanUid": b.get("userId"),
            "creatorId": b.get("creatorId"), "amount": b.get("price"),
            "creatorEarning": 0 if b.get("creatorPaid") is False else b.get("creatorEarning"),
            "ambassadorCommission": b.get("ambassadorCommission"), "ambassadorId": b.get("ambassadorId"),
        })
        prep = prepare_reverse(tx, db, sale)
        kind = "voice" if b.get("type") == "voice" else "video"
        write_reverse(tx, db, prep, sale, reason=status, description=(
            f"Creator declined {kind} call — refund" if status == "rejected"
            else f"You cancelled a {kind} call — refund" if status == "cancelled"
            else "Call not initiated — automatic refund"))
        tx.update(booking_ref, {
            "status": status, "refundedAt": SERVER_TIMESTAMP, "updatedAt": SERVER_TIMESTAMP,
            "cancelledBy": "system" if status == "refunded" else "creator" if by_creator else "user",
            "cancelReason": reason,
        })
        notify.update(b=b, status=status, kind=kind, price=f"{sale['grossMinor'] / 100:.2f}")
        return {"status": status, "refunded": sale["grossMinor"] / 100}

    out = run_transaction(db, work)

    # Notifications go out AFTER the transaction (a failure here must never undo the refund)
    b, status, kind, price = notify["b"], notify["status"], notify["kind"], notify["price"]
    if status == "rejected":
        fan_msg = f"The creator declined your {kind} call{f': \"{reason}\"' if reason else ''}. ${price} is back in your wallet."
    elif status == "cancelled":
        fan_msg = f"You cancelled your {kind} call. ${price} is back in your wallet."
    else:
        fan_msg = f"Your ${price} booking was refunded — the call was not initiated in time."
    try:
        batch = db.batch()
        batch.set(db.collection("notifications").document(), {
            "userId": b.get("userId"), "type": "refund", "message": fan_msg, "bookingId": booking_ref.id,
            "read": False, "createdAt": SERVER_TIMESTAMP,
        })
        if status != "rejected":
            batch.set(db.collection("notifications").document(), {
                "userId": b.get("creatorId"), "type": "call_cancelled",
                "message": (f"A fan cancelled their {kind} call. You're open for bookings again." if status == "cancelled"
                            else f"A {kind} call wasn't started in time and the fan was refunded. You're open for bookings again."),
                "bookingId": booking_ref.id, "read": False, "createdAt": SERVER_TIMESTAMP,
            })
        batch.commit()
    except Exception:  # noqa: BLE001 — a missed notification is not worth failing the refund
        pass
    return out


def release_call(db, uid: str, d: dict) -> dict:
    """Older bookings paid the creator only after the call — release that earning (once)."""
    ref = db.document(f"call_bookings/{str(d.get('bookingId') or '')}")

    def work(tx):
        s = tx_get(tx, ref)
        if not s.exists:
            fail("not-found", "Booking not found")
        b = data(s)
        if b.get("userId") != uid and b.get("creatorId") != uid:
            fail("permission-denied", "Not your booking")
        if b.get("status") != "completed" or b.get("creatorPaid") is not False or not (num(b.get("creatorEarning")) > 0):
            return {"released": False}
        # Old-style bookings could be forged with any earning → only admin-verified ones, capped at 90%
        if b.get("legacyVerified") is not True:
            return {"released": False, "needsReview": True}
        earning = min(num(b["creatorEarning"]), round2(num(b.get("price") or 0) * 0.9))
        tx.set(db.document(f"creator_balances/{b['creatorId']}"), {
            "creatorId": b["creatorId"], "availableBalance": INCREMENT(earning), "totalEarnings": INCREMENT(earning),
            "monthlyEarnings": {month_label(): INCREMENT(earning)}, "updatedAt": SERVER_TIMESTAMP,
        }, merge=True)
        tx.update(ref, {"creatorPaid": True})
        return {"released": True}

    return run_transaction(db, work)


# ── Subscriptions ────────────────────────────────────────────────────────────
def renew_window_ms(duration: str) -> int:
    """How close to the end a running plan may be renewed: 3 days, or half the plan if shorter."""
    return int(min(3, P.SUB_DAYS[duration] / 2) * DAY_MS)


def subscribe(db, uid: str, d: dict) -> dict:
    tx_id = f"sub_{uid}_{clean_id(d.get('requestId'))}"
    early = prior(db, tx_id)
    if early:
        return early
    creator_id = str(d.get("creatorId") or "")
    tier = str(d.get("tier") or "supporter")
    duration = str(d.get("duration") or "monthly")
    if not creator_id or creator_id == uid:
        fail("invalid-argument", "You can't subscribe to yourself")
    creator_snap = db.document(f"users/{creator_id}").get()
    tiers = db.document(f"creator_tiers/{creator_id}").get()
    discounts = db.document(f"creator_discounts/{creator_id}").get()
    prev_sub = db.document(f"subscriptions/{uid}_{creator_id}").get()
    if not creator_snap.exists:
        fail("not-found", "Creator not found")
    try:
        price = P.subscription_price(
            tier=tier, duration=duration, tiers_doc=data(tiers) if tiers.exists else None,
            creator_user=data(creator_snap), discounts=data(discounts) if discounts.exists else None,
            is_first=not prev_sub.exists)
    except ValueError as e:
        fail("invalid-argument", str(e))
    if price_changed(d.get("expectedPrice"), price):
        fail("failed-precondition", f"The price changed to ${price:.2f} — please review and subscribe again")
    me = fan_name(db, uid)
    creator_name = data(creator_snap).get("displayName") or "Creator"
    sub_ref = db.document(f"subscriptions/{uid}_{creator_id}")
    days = P.SUB_DAYS[duration]
    label = {"daily": "Daily", "weekly": "Weekly", "monthly": "Monthly"}[duration]

    def work(tx):
        sub_snap = tx_get(tx, sub_ref)
        gross = to_minor(price)
        existing = data(sub_snap) if sub_snap.exists else None
        cur_exp = to_millis(existing.get("expiresAt")) if existing else None
        now = now_ms()
        # Still paid for? (a cancelled plan keeps its access until the paid time runs out)
        live = bool(cur_exp and cur_exp > now and existing.get("status") in ("active", "cancelled"))
        same_plan = live and (existing.get("tier") or "supporter") == tier and (existing.get("duration") or "monthly") == duration
        # Rules:
        #  - same plan while it is running → refused (nobody pays twice for the same days);
        #    only in its last days can it be renewed, and then the new period is added on to the end.
        #  - a different plan → full price, starts today; the old plan's time is not carried over.
        if same_plan and cur_exp - now > renew_window_ms(duration):
            until = ts(cur_exp).strftime("%Y-%m-%d")
            fail("failed-precondition", f"You are already on this plan until {until}. You were not charged. "
                                        "You can renew when it is about to end, or switch to a different plan.")
        prep = prepare_sale(tx, db, fan_uid=uid, creator_id=creator_id, gross_minor=gross)
        mode = "new" if not live else "renew" if same_plan else "switch"
        expires_ms = (cur_exp if mode == "renew" else now) + days * DAY_MS
        result = {"price": price, "expiresAt": expires_ms, "duration": duration, "tier": tier, "mode": mode}
        s = write_sale(tx, db, prep, tx_id=tx_id, fan_uid=uid, creator_id=creator_id, gross_minor=gross,
                       type="subscription", description=f"{tier.upper()} subscription to {creator_name} ({label})",
                       meta={"tier": tier, "duration": duration}, result=result)
        sub_data = {
            "userId": uid, "creatorId": creator_id, "status": "active", "duration": duration, "durationLabel": label,
            "tier": tier, "amount": price, "creatorEarning": s["creatorEarning"], "platformFee": s["platformFee"],
            "ambassadorCommission": s["ambassadorCommission"], "ambassadorId": s["ambassadorId"],
            "expiresAt": ts(expires_ms), "ledgerTxId": tx_id, "updatedAt": SERVER_TIMESTAMP,
            "startedAt": (first_set(existing.get("startedAt"), existing.get("updatedAt")) or SERVER_TIMESTAMP)
                         if mode == "renew" else SERVER_TIMESTAMP,
            "cancelledAt": DELETE_FIELD, "reminderSent": DELETE_FIELD,
        }
        if mode == "switch":
            sub_data["previousPlan"] = {"tier": existing.get("tier") or "supporter",
                                        "duration": existing.get("duration") or "monthly",
                                        "expiresAt": existing.get("expiresAt")}
        if not existing:
            sub_data["createdAt"] = SERVER_TIMESTAMP
        tx.set(sub_ref, sub_data, merge=True)
        if not existing or existing.get("status") != "active":  # cancelling took 1 off; coming back adds it again
            tx.set(db.document(f"users/{creator_id}"), {"subscribersCount": INCREMENT(1)}, merge=True)
        tx.set(db.document(f"creators/{creator_id}/fans/{uid}"), {
            "tier": tier, "subscribedAt": (existing or {}).get("createdAt") or SERVER_TIMESTAMP,
            "lastSubscribedAt": SERVER_TIMESTAMP, "updatedAt": SERVER_TIMESTAMP,
        }, merge=True)
        tx.set(db.collection("subscription_transactions").document(tx_id), {
            "userId": uid, "creatorId": creator_id, "duration": duration, "durationLabel": label, "amount": price,
            "creatorEarning": s["creatorEarning"], "platformFee": s["platformFee"],
            "ambassadorCommission": s["ambassadorCommission"], "ambassadorId": s["ambassadorId"],
            "expiresAt": ts(expires_ms), "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.collection("notifications").document(), {
            "type": "subscriber", "userId": creator_id, "actorId": uid, "actorName": me["name"],
            "actorAvatar": me["avatar"], "actorUsername": me["username"], "message": "subscribed to your profile",
            "read": False, "createdAt": SERVER_TIMESTAMP,
        })
        return {**result, "balanceAfter": s["balanceAfter"]}

    return once(db, tx_id, work)


# ── Communities ──────────────────────────────────────────────────────────────
def join_community(db, uid: str, d: dict) -> dict:
    tx_id = f"community_{uid}_{clean_id(d.get('requestId'))}"
    early = prior(db, tx_id)
    if early:
        return early
    community_id = str(d.get("communityId") or "")
    # The app sends 'onetime' for lifetime access
    join_type = "once" if d.get("joinType") in ("once", "onetime", "lifetime") else "monthly"
    c_snap = db.document(f"communities/{community_id}").get()
    if not c_snap.exists:
        fail("not-found", "Community not found")
    c = data(c_snap)
    free = c.get("isPrivate") is False
    monthly_price = c.get("price") or 9.99
    price = 0 if free else round2(monthly_price if join_type == "monthly" else (c.get("oneTimePrice") or num(monthly_price) * 3))
    if price_changed(d.get("expectedPrice"), price):
        fail("failed-precondition", f"The price changed to ${price:.2f} — please review and join again")
    member_ref = db.document(f"community_members/{uid}_{community_id}")

    def work(tx):
        m_snap = tx_get(tx, member_ref)
        m = data(m_snap) if m_snap.exists else None
        end_ms = to_millis(m.get("subscriptionEnd")) if m else None
        if m and m.get("subscriptionStatus") == "active" and (not end_ms or end_ms > now_ms()):
            return {"alreadyMember": True}
        is_owner = c.get("creatorId") == uid
        prep = None
        if price > 0 and not is_owner:
            prep = prepare_sale(tx, db, fan_uid=uid, creator_id=c["creatorId"], gross_minor=to_minor(price))
        subscription_end = ts(now_ms() + 30 * DAY_MS) if not free and join_type == "monthly" else None
        result = {"joined": True, "price": price if prep else 0}
        s = None
        if prep:
            s = write_sale(tx, db, prep, tx_id=tx_id, fan_uid=uid, creator_id=c["creatorId"], gross_minor=to_minor(price),
                           type="community_join", description=f"Community join: {c.get('name') or 'community'}",
                           meta={"communityId": community_id, "joinType": join_type}, result=result)
        else:
            tx.set(db.document(f"ledger/{tx_id}"), {"type": "community_join_free", "fanId": uid,
                                                    "communityId": community_id, "lines": [], "result": result,
                                                    "createdAt": SERVER_TIMESTAMP})
        tx.set(member_ref, {
            "id": f"{uid}_{community_id}", "communityId": community_id, "userId": uid,
            "role": (m or {}).get("role") or "member", "joinedAt": (m or {}).get("joinedAt") or SERVER_TIMESTAMP,
            "subscriptionStatus": "active", "subscriptionEnd": subscription_end,
            "joinType": "free" if free else join_type, "lastActive": SERVER_TIMESTAMP,
            "ledgerTxId": tx_id if prep else None,
        }, merge=True)
        if not m:
            tx.set(db.document(f"communities/{community_id}"), {"memberCount": INCREMENT(1)}, merge=True)
            tx.set(db.document(f"users/{uid}"), {"communitiesJoined": INCREMENT(1)}, merge=True)
        return {**result, "balanceAfter": s["balanceAfter"] if s else None}

    return once(db, tx_id, work)


# ── Live: tips, requests, questions, guest requests ──────────────────────────
def live_pay(db, uid: str, d: dict) -> dict:
    tx_id = f"live_{uid}_{clean_id(d.get('requestId'))}"
    early = prior(db, tx_id)
    if early:
        return early
    creator_id = str(d.get("creatorId") or "")
    action = str(d.get("action") or "")
    if action not in ("tip", "request", "question", "guest"):
        fail("invalid-argument", "Unknown live action")
    if not creator_id or creator_id == uid:
        fail("invalid-argument", "Invalid creator")
    room_snap = db.document(f"livestream_rooms/{creator_id}").get()
    creator_snap = db.document(f"users/{creator_id}").get()
    if not creator_snap.exists:
        fail("not-found", "Creator not found")
    room, creator = data(room_snap), data(creator_snap)
    if not room_snap.exists or creator.get("is_live") is not True:
        fail("failed-precondition", "This creator isn't live right now")
    st = P.live_settings(js_or(room.get("settings"), creator.get("liveSettings")))
    text = str(d["text"])[:300] if d.get("text") else ""

    if action == "tip":
        amount = js_floor(num(d.get("amount")))
        if not (1 <= amount <= 10000):
            fail("invalid-argument", "Tip must be at least 1")
        msg = {"type": "tip", "text": f"tipped {int(amount)} 🌹"}
    elif action == "question":
        if st["questionsEnabled"] is False:
            fail("failed-precondition", "Questions are off for this live")
        if not text.strip():
            fail("invalid-argument", "Write your question")
        amount = st["questionPrice"]
        msg = {"type": "question", "text": text, "status": "pending"}
    elif action == "guest":
        if st["guestEnabled"] is False:
            fail("failed-precondition", "Guest requests are off for this live")
        if any(isinstance(g, dict) and g.get("userId") == uid for g in (room.get("stageGuests") or [])):
            fail("failed-precondition", "You're already on stage")
        amount = st["guestPrice"]
        msg = {"type": "stage_request", "text": "wants to join on camera", "status": "pending"}
    else:  # request
        if st["requestsEnabled"] is False:
            fail("failed-precondition", "Requests are off for this live")
        label = str(d.get("label") or "").strip()[:40]
        item = next((i for i in st["requestMenu"] if i["label"] == label), None)
        if item:
            amount = item["price"]
        else:
            if not st["allowCustomRequest"]:
                fail("failed-precondition", "Pick an item from the menu")
            amount = js_floor(num(d.get("amount")))
            if not (amount >= st["customRequestMin"]):
                fail("invalid-argument", f"Custom requests start at {st['customRequestMin']}")
            if amount > 10000:
                fail("invalid-argument", "Amount too large")
        msg = {"type": "custom_request", "label": label or "Custom request", "text": text, "status": "pending"}
    amount = int(amount)
    if action != "tip" and d.get("expectedPrice") is not None and num(d["expectedPrice"]) != amount:
        fail("failed-precondition", f"The price changed to {amount} — please try again")
    me = fan_name(db, uid)
    msg_ref = db.collection(f"livestream_rooms/{creator_id}/messages").document()
    handle = creator.get("username") or "creator"

    def work(tx):
        s = None
        result = {"messageId": msg_ref.id, "amount": amount}
        if amount > 0:
            prep = prepare_sale(tx, db, fan_uid=uid, creator_id=creator_id, gross_minor=to_minor(amount))
            s = write_sale(tx, db, prep, tx_id=tx_id, fan_uid=uid, creator_id=creator_id, gross_minor=to_minor(amount),
                           type=f"live_{action}",
                           description=f"Live tip to @{handle}" if action == "tip" else f"Live {action} for @{handle}",
                           meta={"messageId": msg_ref.id}, result=result)
        else:
            tx.set(db.document(f"ledger/{tx_id}"), {"type": f"live_{action}_free", "fanId": uid, "creatorId": creator_id,
                                                    "lines": [], "result": result, "createdAt": SERVER_TIMESTAMP})
        tx.set(msg_ref, {
            **msg, "userId": uid, "username": me["username"] or me["name"], "avatar": me["avatar"], "amount": amount,
            "creatorEarning": s["creatorEarning"] if s else 0, "ledgerTxId": tx_id if amount > 0 else None,
            "createdAt": SERVER_TIMESTAMP,
        })
        return {**result, "balanceAfter": s["balanceAfter"] if s else None}

    return once(db, tx_id, work)


def live_decline(db, uid: str, d: dict) -> dict:
    """Creator declines a paid live request / question / guest request → fan refunded in full."""
    msg_ref = db.document(f"livestream_rooms/{uid}/messages/{str(d.get('messageId') or '')}")

    def work(tx):
        m = tx_get(tx, msg_ref)
        if not m.exists:
            fail("not-found", "Request not found")
        x = data(m)
        if x.get("status") != "pending":
            return {"status": x.get("status")}
        amount = number_or(x.get("amount"), 0)
        if amount > 0 and not x.get("ledgerTxId"):
            # From before server payments: could carry any amount → decline without automatic refund
            tx.update(msg_ref, {"status": "declined", "declinedAt": SERVER_TIMESTAMP, "refundNeedsReview": True})
            return {"status": "declined", "refunded": 0, "needsReview": True}
        if amount > 0:
            ledger_snap = tx_get(tx, db.document(f"ledger/{x['ledgerTxId']}"))
            l = data(ledger_snap)
            # The message must point at THIS creator's own live sale (a creator can edit their room's messages)
            if (not ledger_snap.exists or l.get("creatorId") != uid
                    or not str(l.get("type") or "").startswith("live_")
                    or (l.get("meta") or {}).get("messageId") != m.id):
                fail("failed-precondition", "This request can't be refunded automatically — contact support")
            sale = sale_from(ledger_snap, {})
            prep = prepare_reverse(tx, db, sale)
            write_reverse(tx, db, prep, sale, reason="live_declined", description="Live request declined — refund")
        tx.update(msg_ref, {"status": "declined", "declinedAt": SERVER_TIMESTAMP})
        return {"status": "declined", "refunded": amount}

    return run_transaction(db, work)


def buy_live_ticket(db, uid: str, creator_id: str, *, extend_from_ms: int | None = None) -> dict:
    """1-hour entry ticket for a paid live (called by the Agora token endpoint).

    Without extend_from_ms: one ticket per clock hour (a retry in the same hour charges once).
    With extend_from_ms ("Keep watching"): one more hour added on top of the running ticket, so the
    viewer never loses minutes; its ID is tied to that ticket, so a double tap charges once.
    """
    creator_snap = db.document(f"users/{creator_id}").get()
    if not creator_snap.exists:
        fail("not-found", "Creator profile not found")
    creator = data(creator_snap)
    room_snap = db.document(f"livestream_rooms/{creator_id}").get()
    room_settings = data(room_snap).get("settings") if room_snap.exists else None
    st = P.live_settings(js_or(room_settings, creator.get("liveSettings"), {}))
    # The price shown in the live room (room settings) wins over the old profile field
    price = st["entryPrice"] if js_truthy(room_settings) else num(creator.get("livestreamPrice") or st["entryPrice"] or 10)
    now = now_ms()
    hour = now // 3600000
    start_ms = extend_from_ms if extend_from_ms and extend_from_ms > now else now
    tx_id = (f"ticket_{uid}_{creator_id}_x{extend_from_ms}" if extend_from_ms
             else f"ticket_{uid}_{creator_id}_{hour}")

    def work(tx):
        gross = to_minor(price)
        prep = prepare_sale(tx, db, fan_uid=uid, creator_id=creator_id, gross_minor=gross)
        ticket_ref = db.collection("livestream_tickets").document(tx_id)
        result = {"ticketId": ticket_ref.id, "price": price}
        write_sale(tx, db, prep, tx_id=tx_id, fan_uid=uid, creator_id=creator_id, gross_minor=gross,
                   type="live_ticket", description=f"Livestream 1-hour ticket: @{creator.get('username') or 'creator'}",
                   result=result)
        tx.set(ticket_ref, {"userId": uid, "creatorId": creator_id, "price": price, "ledgerTxId": tx_id,
                            "createdAt": SERVER_TIMESTAMP, "expiresAt": ts(start_ms + 3600 * 1000)})
        return result

    return once(db, tx_id, work)


# ── Ambassador: move commission into withdrawable earnings ───────────────────
def claim_ambassador(db, uid: str) -> dict:
    user_ref = db.document(f"users/{uid}")

    def work(tx):
        u = tx_get(tx, user_ref)
        bal = round2(data(u).get("ambassadorBalance") or 0) if u.exists else 0
        if not (bal > 0):
            return {"moved": 0}
        tx.set(db.document(f"creator_balances/{uid}"), {
            "creatorId": uid, "availableBalance": INCREMENT(bal), "totalEarnings": INCREMENT(bal),
            "updatedAt": SERVER_TIMESTAMP,
        }, merge=True)
        tx.update(user_ref, {"ambassadorBalance": 0})
        tx.set(db.collection("ledger").document(), {
            "type": "ambassador_claim", "ambassadorId": uid, "amountMinor": to_minor(bal),
            "lines": [{"account": f"ambassador:{uid}", "deltaMinor": -to_minor(bal)},
                      {"account": f"creator:{uid}:available", "deltaMinor": to_minor(bal)}],
            "createdAt": SERVER_TIMESTAMP,
        })
        return {"moved": bal}

    return run_transaction(db, work)


# ── Admin: approve / reject a manual top-up (NGN bank transfer or crypto by hand) ──
def admin_topup(db, admin_uid: str, d: dict) -> dict:
    """One transaction: status check + credit, so a double click can't credit twice.

    NGN dollars are re-computed from the naira amount and the platform rate (the buyer's own
    browser chose the stored dollar figure, so it isn't trusted).
    """
    kind = "crypto" if d.get("kind") == "crypto" else "ngn"
    payment_id = str(d.get("paymentId") or "")
    approve = d.get("approve") is not False
    note = str(d["note"])[:300] if d.get("note") else None
    ref = db.document(f"{'ngn_payments' if kind == 'ngn' else 'crypto_payments'}/{payment_id}")
    rate_doc = data(db.document("settings/ngn_rate").get()) if kind == "ngn" else {}

    def work(tx):
        snap = tx_get(tx, ref)
        if not snap.exists:
            fail("not-found", "Payment not found")
        p = data(snap)
        if p.get("status") in ("approved", "completed", "credited", "rejected", "verified") \
                or p.get("verificationStatus") == "verified":
            fail("failed-precondition", f"Already {p.get('status')}")
        if not approve:
            tx.update(ref, {"status": "rejected", "verificationStatus": "rejected",
                            "adminNote": note or "Payment could not be verified.", "reviewedBy": admin_uid,
                            "reviewedAt": SERVER_TIMESTAMP, "updatedAt": SERVER_TIMESTAMP})
            return {"status": "rejected"}
        if kind == "ngn":
            rate = num(rate_doc.get("rate") or 1550) + num(rate_doc.get("buffer") or 0) + 15
            from_naira = num(p.get("amountNGN") or 0) / rate
            # Allow 2% rate movement since the buyer saw the price; never more than they were quoted
            usd = round2(min(num(p.get("amountUSD") or 0), from_naira * 1.02))
        else:
            usd = round2(p.get("baseAmount") or p.get("amountDisplay") or p.get("amount") or 0)
        if not (usd > 0):
            fail("failed-precondition", "Nothing to credit")
        bal_ref = db.document(f"user_balances/{p['userId']}")
        after = to_minor(data(tx_get(tx, bal_ref)).get("balance") or 0) + to_minor(usd)
        tx.set(bal_ref, {"userId": p["userId"], "balance": after / 100, "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(db.document(f"wallets/{p['userId']}"),
               {"userId": p["userId"], "balanceMinor": after, "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(db.document(f"ledger/topup_{kind}_{payment_id}"), {
            "type": f"topup_{kind}", "fanId": p["userId"], "grossMinor": to_minor(usd), "approvedBy": admin_uid,
            "lines": [{"account": f"external:{kind}", "deltaMinor": -to_minor(usd)},
                      {"account": f"fan:{p['userId']}", "deltaMinor": to_minor(usd)}],
            "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.collection("transactions").document(f"topup_{kind}_{payment_id}"), {
            "userId": p["userId"], "amount": usd, "type": "topup",
            "description": "Wallet top-up (NGN transfer)" if kind == "ngn" else "Wallet top-up (Crypto)",
            "paymentId": payment_id, "balanceAfter": after / 100, "createdAt": SERVER_TIMESTAMP,
        })
        tx.update(ref, {
            "status": "approved" if kind == "ngn" else "completed", "verificationStatus": "verified",
            "creditedUSD": usd, "reviewedBy": admin_uid, "reviewedAt": SERVER_TIMESTAMP, "verifiedBy": admin_uid,
            "verifiedAt": SERVER_TIMESTAMP, "adminNotes": note, "updatedAt": SERVER_TIMESTAMP,
        })
        tx.set(db.collection("notifications").document(), {
            "userId": p["userId"], "type": "payment_verified",
            "message": f"Your top-up was approved — ${usd:.2f} added to your wallet.", "read": False,
            "createdAt": SERVER_TIMESTAMP,
        })
        return {"status": "approved", "credited": usd}

    return run_transaction(db, work)
