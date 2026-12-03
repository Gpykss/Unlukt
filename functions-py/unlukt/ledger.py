"""The ledger: unlocks, top-ups and payouts as double-entry bookkeeping.

Every money movement writes one `ledger/{txId}` document whose `lines` add up to zero
(see ledger_math.assert_balanced), plus the "balance" documents the app reads:

    user_balances/{uid}.balance               fan's spendable dollars  ← the source of truth
    wallets/{uid}.balanceMinor                same amount in cents     ← a mirror for old screens
    creator_balances/{uid}.availableBalance   creator's withdrawable dollars
    creatorEarnings/{uid}/shards/{0-9}        the same earnings in cents, split over 10 documents
                                              so many sales at once don't fight over one document

Each function runs as ONE Firestore transaction: either everything is written or nothing is.
"""

from __future__ import annotations

import random

from .common import (ARRAY_UNION, INCREMENT, SERVER_TIMESTAMP, data, fail, is_int, js_round, now_ms,
                     run_transaction, to_millis, to_minor, tx_get)
from .ledger_math import (REFERRAL_WINDOW_MS, assert_balanced, payout_tx_id, split_fee,
                          split_with_referral, topup_tx_id, unlock_post_tx_id, unlock_tx_id)

EARNINGS_SHARDS = 10
MIN_PAYOUT_MINOR = 2000          # $20
PAYOUT_FEE_RATE = 0.02           # 2% withdrawal fee, set here — never by the app
ADDRESS_FREEZE_MS = 24 * 60 * 60 * 1000


def resolve_split(tx, db, creator_id: str, gross_minor: int) -> dict:
    """Work out who gets what for one sale to `creator_id` (a READ step — call before any write).

    Order of rules:
      1. an admin-set custom fee (creators/{id}/private/settings.feeBps) wins, no referral cut;
      2. ambassadors keep 90%;
      3. a creator referred by a REAL ambassador in the last year: 80 / 5 to the ambassador / 15;
      4. everyone else: 80 / 20.
    """
    settings = data(tx_get(tx, db.document(f"creators/{creator_id}/private/settings")))
    creator = data(tx_get(tx, db.document(f"users/{creator_id}")))
    is_ambassador = creator.get("isAmbassador") is True or creator.get("role") == "ambassador"

    override_bps = settings.get("feeBps")
    if is_int(override_bps):
        s = split_fee(gross_minor, int(override_bps))
        return {"feeBps": int(override_bps), "creatorNet": s["creatorNet"], "platformFee": s["platformFee"],
                "referralFee": 0, "referrerId": None}

    referrer_id = None
    referred_by = creator.get("referredBy")
    if not is_ambassador and referred_by and referred_by != creator_id:
        created_ms = to_millis(creator.get("createdAt")) or 0
        if now_ms() - created_ms < REFERRAL_WINDOW_MS:
            # Only real ambassadors earn referral cuts (stops a creator paying 5% to their own alt account)
            ref = data(tx_get(tx, db.document(f"users/{referred_by}")))
            if ref.get("role") == "ambassador" or ref.get("isAmbassador") is True:
                referrer_id = referred_by
    return split_with_referral(gross_minor, is_ambassador=is_ambassador, referrer_id=referrer_id)


def write_referral(tx, db, split: dict, *, creator_id: str, source: str, ledger_tx_id: str) -> None:
    """Pay the referring ambassador's 5% (does nothing when there is no referral)."""
    if not split.get("referrerId") or split.get("referralFee", 0) <= 0:
        return
    fee = split["referralFee"]
    tx.set(db.document(f"users/{split['referrerId']}"), {
        "ambassadorBalance": INCREMENT(fee / 100),
        "totalCommissionEarned": INCREMENT(fee / 100),
    }, merge=True)
    tx.set(db.document(f"referralCommissions/{ledger_tx_id}"), {
        "ambassadorId": split["referrerId"], "referredCreatorId": creator_id,
        "amount": fee / 100, "amountMinor": fee, "source": source, "ledgerTxId": ledger_tx_id,
        "status": "pending", "createdAt": SERVER_TIMESTAMP,
    })


def sale_lines(fan_account: str, creator_id: str, gross_minor: int, split: dict) -> list[dict]:
    """The balanced ledger lines for one sale."""
    lines = [
        {"account": fan_account, "deltaMinor": -gross_minor},
        {"account": f"creator:{creator_id}:available", "deltaMinor": split["creatorNet"]},
        {"account": "platform:revenue", "deltaMinor": split["platformFee"]},
    ]
    if split["referralFee"] > 0:
        lines.append({"account": f"ambassador:{split['referrerId']}", "deltaMinor": split["referralFee"]})
    assert_balanced(lines)
    return lines


def _fan_balance_minor(tx, db, fan_uid: str) -> int:
    """Fan's balance in cents, read from user_balances (the source of truth — not the wallets mirror,
    which could be older than an NGN top-up that only landed in user_balances)."""
    bal = data(tx_get(tx, db.document(f"user_balances/{fan_uid}")))
    return to_minor(bal.get("balance") or 0)


def _credit_creator(tx, db, creator_id: str, creator_net: int) -> None:
    tx.set(db.document(f"creatorEarnings/{creator_id}/shards/{random.randrange(EARNINGS_SHARDS)}"),
           {"availableMinor": INCREMENT(creator_net)}, merge=True)
    tx.set(db.document(f"creator_balances/{creator_id}"), {
        "availableBalance": INCREMENT(creator_net / 100),
        "totalEarnings": INCREMENT(creator_net / 100),
        "updatedAt": SERVER_TIMESTAMP,
    }, merge=True)


# ── PPV message unlock ───────────────────────────────────────────────────────
def unlock_message(db, *, fan_uid: str, conversation_id: str, message_id: str) -> dict:
    """Fan pays to open a locked (PPV) message. Unlocking twice charges once.

    Returns {alreadyUnlocked, bunnyPath, txId}; bunnyPath is the real media link to sign.
    """
    unlock_ref = db.document(f"unlocks/{message_id}_{fan_uid}")
    conv_ref = db.document(f"conversations/{conversation_id}")
    msg_ref = conv_ref.collection("messages").document(message_id)
    private_ref = db.document(f"mediaPrivate/{message_id}")
    wallet_ref = db.document(f"wallets/{fan_uid}")

    def work(tx):
        # 1. Reads
        unlock_snap = tx_get(tx, unlock_ref)
        conv_snap = tx_get(tx, conv_ref)
        msg_snap = tx_get(tx, msg_ref)
        priv = data(tx_get(tx, private_ref))
        if not conv_snap.exists:
            fail("not-found", "Conversation not found")
        conv = data(conv_snap)
        participants = conv.get("participants") if isinstance(conv.get("participants"), list) else []
        if conv.get("fanId") != fan_uid and fan_uid not in participants:
            fail("permission-denied", "Not your conversation")
        if not msg_snap.exists:
            fail("not-found", "Message not found")
        msg = data(msg_snap)
        bunny_path = priv.get("bunnyPath") or msg.get("mediaUrl") or msg.get("content") or ""

        if unlock_snap.exists:  # already paid → just hand back the media
            return {"alreadyUnlocked": True, "bunnyPath": bunny_path, "txId": data(unlock_snap).get("ledgerTxId")}
        if msg.get("isPPV") is not True:
            fail("failed-precondition", "Message is not for sale")
        # The money goes to whoever SENT the message — never to a creatorId stored on the
        # conversation (whoever creates a conversation could set that to themselves).
        seller_id = msg.get("senderId")
        if not seller_id:
            fail("failed-precondition", "Sender not found")
        if seller_id == fan_uid:
            return {"alreadyUnlocked": True, "bunnyPath": bunny_path, "txId": None}

        # Price fixed when the message was sent (snapshot in mediaPrivate) wins over later edits
        price_minor = priv.get("priceMinor") if is_int(priv.get("priceMinor")) else msg.get("priceMinor")
        if not is_int(price_minor):
            legacy = msg.get("price") if msg.get("price") is not None else msg.get("unlockPrice")
            if isinstance(legacy, (int, float)) and not isinstance(legacy, bool) and legacy > 0:
                price_minor = to_minor(legacy)
        if not is_int(price_minor) or price_minor <= 0:
            fail("failed-precondition", "Message is not for sale")
        price_minor = int(price_minor)

        creator_id = seller_id
        split = resolve_split(tx, db, creator_id, price_minor)
        balance = _fan_balance_minor(tx, db, fan_uid)
        if balance < price_minor:
            fail("failed-precondition", "Insufficient credits")

        tx_id = unlock_tx_id(message_id, fan_uid)
        lines = sale_lines(f"fan:{fan_uid}", creator_id, price_minor, split)
        after = balance - price_minor

        # 2. Writes
        tx.set(db.document(f"ledger/{tx_id}"), {
            "type": "unlock", "fanId": fan_uid, "creatorId": creator_id, "lines": lines,
            "idempotencyKey": tx_id, "createdAt": SERVER_TIMESTAMP,
        })
        write_referral(tx, db, split, creator_id=creator_id, source="ppv", ledger_tx_id=tx_id)
        tx.set(wallet_ref, {"balanceMinor": after, "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(db.document(f"user_balances/{fan_uid}"), {"balance": after / 100, "updatedAt": SERVER_TIMESTAMP}, merge=True)
        _credit_creator(tx, db, creator_id, split["creatorNet"])
        tx.set(db.document(f"purchases/{tx_id}"), {
            "creatorId": creator_id, "fanId": fan_uid, "messageId": message_id, "grossMinor": price_minor,
            "feeBps": split["feeBps"],  # snapshot, so a future rate change never rewrites history
            "platformFeeMinor": split["platformFee"], "referralFeeMinor": split["referralFee"],
            "creatorNetMinor": split["creatorNet"], "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.document(f"transactions/{tx_id}_debit"), {
            "userId": fan_uid, "creatorId": creator_id, "amount": -price_minor / 100, "type": "debit",
            "contentType": "ppv", "description": "Locked message unlock", "balanceAfter": after / 100,
            "ledgerTxId": tx_id, "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.document(f"creators/{creator_id}/fans/{fan_uid}"),
               {"lifetimeSpendMinor": INCREMENT(price_minor), "lastPurchaseAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(unlock_ref, {"fanId": fan_uid, "creatorId": creator_id, "messageId": message_id,
                            "ledgerTxId": tx_id, "createdAt": SERVER_TIMESTAMP})
        tx.set(msg_ref, {"unlockedBy": ARRAY_UNION([fan_uid])}, merge=True)
        return {"alreadyUnlocked": False, "bunnyPath": bunny_path, "txId": tx_id}

    return run_transaction(db, work)


# ── Paid post unlock ─────────────────────────────────────────────────────────
def unlock_post(db, *, fan_uid: str, post_id: str) -> dict:
    """Fan buys a paid feed post. Also writes the older unlocked_content record the app still reads."""
    unlock_ref = db.document(f"unlocks/{post_id}_{fan_uid}")
    legacy_ref = db.document(f"unlocked_content/{fan_uid}_{post_id}")
    post_ref = db.document(f"posts/{post_id}")
    wallet_ref = db.document(f"wallets/{fan_uid}")

    def work(tx):
        unlock_snap = tx_get(tx, unlock_ref)
        legacy_snap = tx_get(tx, legacy_ref)
        post_snap = tx_get(tx, post_ref)
        if not post_snap.exists:
            fail("not-found", "Post not found")
        post = data(post_snap)
        creator_id = post.get("userId")
        if not creator_id:
            fail("failed-precondition", "Post creator missing")
        if creator_id == fan_uid:
            return {"alreadyUnlocked": True, "postId": post_id}
        if unlock_snap.exists or legacy_snap.exists:
            return {"alreadyUnlocked": True, "postId": post_id,
                    "txId": data(unlock_snap).get("ledgerTxId") if unlock_snap.exists else None}

        price_minor = post.get("priceMinor")
        if not is_int(price_minor):
            price_minor = to_minor(post.get("price") or 0)
        if not is_int(price_minor) or price_minor <= 0:
            fail("failed-precondition", "Post is not for sale")
        price_minor = int(price_minor)

        split = resolve_split(tx, db, creator_id, price_minor)
        balance = _fan_balance_minor(tx, db, fan_uid)
        if balance < price_minor:
            fail("failed-precondition", "INSUFFICIENT_FUNDS")

        tx_id = unlock_post_tx_id(post_id, fan_uid)
        lines = sale_lines(f"fan:{fan_uid}", creator_id, price_minor, split)
        after = balance - price_minor

        tx.set(db.document(f"ledger/{tx_id}"), {
            "type": "unlock_post", "fanId": fan_uid, "creatorId": creator_id, "postId": post_id,
            "grossMinor": price_minor, "creatorNetMinor": split["creatorNet"],
            "platformFeeMinor": split["platformFee"], "referralFeeMinor": split["referralFee"],
            "lines": lines, "createdAt": SERVER_TIMESTAMP,
        })
        write_referral(tx, db, split, creator_id=creator_id, source="post_unlock", ledger_tx_id=tx_id)
        tx.set(wallet_ref, {"balanceMinor": after, "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(db.document(f"user_balances/{fan_uid}"), {"balance": after / 100, "updatedAt": SERVER_TIMESTAMP}, merge=True)
        _credit_creator(tx, db, creator_id, split["creatorNet"])
        tx.set(db.document(f"purchases/{tx_id}"), {
            "creatorId": creator_id, "fanId": fan_uid, "postId": post_id, "grossMinor": price_minor,
            "feeBps": split["feeBps"], "platformFeeMinor": split["platformFee"],
            "referralFeeMinor": split["referralFee"], "creatorNetMinor": split["creatorNet"],
            "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.document(f"transactions/{tx_id}_debit"), {
            "userId": fan_uid, "creatorId": creator_id, "amount": -price_minor / 100, "type": "debit",
            "contentType": "post", "description": "Paid post unlock", "balanceAfter": after / 100,
            "ledgerTxId": tx_id, "createdAt": SERVER_TIMESTAMP,
        })
        tx.set(db.document(f"creators/{creator_id}/fans/{fan_uid}"),
               {"lifetimeSpendMinor": INCREMENT(price_minor), "lastPurchaseAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(unlock_ref, {"fanId": fan_uid, "creatorId": creator_id, "postId": post_id,
                            "ledgerTxId": tx_id, "createdAt": SERVER_TIMESTAMP})
        tx.set(legacy_ref, {"userId": fan_uid, "postId": post_id, "creatorId": creator_id,
                            "price": price_minor / 100, "unlockedAt": SERVER_TIMESTAMP})
        return {"alreadyUnlocked": False, "postId": post_id, "txId": tx_id}

    return run_transaction(db, work)


# ── Crypto top-up ────────────────────────────────────────────────────────────
def credit_topup(db, *, provider_payment_id: str, fan_uid: str, received_minor: int) -> dict:
    """Make sure the fan has been credited `received_minor` IN TOTAL for this crypto payment.

    Called every time NowPayments reports money arriving. It only adds what is still missing:
      * the same message twice           → already credited, adds 0
      * paid half, later paid the rest   → first credits the half, then the other half
      * paid more than the invoice       → credits the real (bigger) amount
    Returns {"credited": bool, "addedMinor": cents added now}.
    """
    if not is_int(received_minor) or received_minor <= 0:
        fail("invalid-argument", "Invalid received amount")
    topup_ref = db.document(f"topups/{provider_payment_id}")

    def work(tx):
        already = int(data(tx_get(tx, topup_ref)).get("receivedMinor") or 0)
        add = received_minor - already
        if add <= 0:
            return {"credited": False, "addedMinor": 0}  # nothing new arrived
        # first credit keeps the old ID; each later top-up gets its own ledger entry
        tx_id = topup_tx_id(provider_payment_id) if already == 0 else f"{topup_tx_id(provider_payment_id)}_to{received_minor}"
        lines = [
            {"account": "external:crypto", "deltaMinor": -add},
            {"account": f"fan:{fan_uid}", "deltaMinor": add},
        ]
        assert_balanced(lines)
        tx.set(db.document(f"ledger/{tx_id}"), {"type": "topup", "lines": lines, "idempotencyKey": tx_id,
                                                "createdAt": SERVER_TIMESTAMP})
        tx.set(db.document(f"wallets/{fan_uid}"), {"userId": fan_uid, "balanceMinor": INCREMENT(add),
                                                   "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(db.document(f"user_balances/{fan_uid}"), {"userId": fan_uid, "balance": INCREMENT(add / 100),
                                                         "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(topup_ref, {"status": "credited", "fanUid": fan_uid, "receivedMinor": received_minor,
                           "creditedAt": SERVER_TIMESTAMP}, merge=True)
        return {"credited": True, "addedMinor": add}

    return run_transaction(db, work)


def credit_direct_sale(db, *, payment_id: str, creator_id: str, fan_uid: str, gross_minor: int, source: str) -> dict:
    """Pay a creator for an older-style sale paid directly in crypto (no wallet involved)."""
    if not creator_id or not is_int(gross_minor) or gross_minor <= 0:
        return {"credited": False}
    tx_id = f"sale_{payment_id}"
    ledger_ref = db.document(f"ledger/{tx_id}")

    def work(tx):
        if tx_get(tx, ledger_ref).exists:
            return {"credited": False}
        split = resolve_split(tx, db, creator_id, gross_minor)
        lines = sale_lines("external:crypto", creator_id, gross_minor, split)
        tx.set(ledger_ref, {"type": f"direct_{source}", "fanId": fan_uid, "creatorId": creator_id,
                            "lines": lines, "idempotencyKey": tx_id, "createdAt": SERVER_TIMESTAMP})
        _credit_creator(tx, db, creator_id, split["creatorNet"])
        write_referral(tx, db, split, creator_id=creator_id, source=source, ledger_tx_id=tx_id)
        return {"credited": True, "creatorNet": split["creatorNet"], "platformFee": split["platformFee"],
                "referralFee": split["referralFee"]}

    return run_transaction(db, work)


# ── Payouts (creator withdraws to a USDT address; admin sends it by hand) ────
def request_payout(db, *, creator_id: str, owner_uid: str, amount_minor, payout_address) -> dict:
    """Creator asks to withdraw. The amount moves from "available" to "pending payout" right away,
    so it can't be spent or withdrawn twice while the admin is sending it."""
    if creator_id != owner_uid:
        fail("permission-denied", "Only creator owner can request payout")
    if not is_int(amount_minor) or amount_minor < MIN_PAYOUT_MINOR:
        fail("invalid-argument", f"Minimum payout is ${MIN_PAYOUT_MINOR // 100}")
    amount_minor = int(amount_minor)
    if not isinstance(payout_address, str) or len(payout_address.strip()) < 10:
        fail("invalid-argument", "Valid USDT payout address is required")

    # Security hold: no payouts for 24 hours after the payout address was changed
    settings = data(db.document(f"creators/{creator_id}/private/settings").get())
    changed_ms = to_millis(settings.get("payoutAddressUpdatedAt"))
    if changed_ms and now_ms() - changed_ms < ADDRESS_FREEZE_MS:
        fail("failed-precondition", "Payout address was changed recently. 24-hour security hold applies.")

    payout_ref = db.collection("payouts").document()
    tx_id = payout_tx_id(payout_ref.id)
    fee_minor = int(js_round(amount_minor * PAYOUT_FEE_RATE))
    bal_ref = db.document(f"creator_balances/{creator_id}")

    def work(tx):
        available = to_minor(data(tx_get(tx, bal_ref)).get("availableBalance") or 0)
        if available < amount_minor:
            fail("failed-precondition", "Insufficient available balance")
        lines = [
            {"account": f"creator:{creator_id}:available", "deltaMinor": -amount_minor},
            {"account": "payout:pending", "deltaMinor": amount_minor},
        ]
        assert_balanced(lines)
        tx.set(db.document(f"ledger/{tx_id}"), {"type": "payout_request", "lines": lines,
                                                "idempotencyKey": tx_id, "createdAt": SERVER_TIMESTAMP})
        tx.set(db.document(f"creatorEarnings/{creator_id}/shards/0"),
               {"availableMinor": INCREMENT(-amount_minor)}, merge=True)
        tx.set(bal_ref, {"availableBalance": INCREMENT(-amount_minor / 100),
                         "pendingPayoutBalance": INCREMENT(amount_minor / 100),
                         "updatedAt": SERVER_TIMESTAMP}, merge=True)
        tx.set(payout_ref, {"creatorId": creator_id, "ownerUid": owner_uid, "amountMinor": amount_minor,
                            "networkFeeMinor": fee_minor, "payoutAddress": payout_address,
                            "status": "requested", "createdAt": SERVER_TIMESTAMP})
        return {"payoutId": payout_ref.id, "status": "requested"}

    return run_transaction(db, work)


def approve_payout(db, *, admin_uid: str, payout_id: str, tx_hash: str) -> dict:
    """Admin sent the USDT on-chain: close the pending payout."""
    payout_ref = db.document(f"payouts/{payout_id}")

    def work(tx):
        snap = tx_get(tx, payout_ref)
        if not snap.exists:
            fail("not-found", "Payout not found")
        p = data(snap)
        if p.get("status") != "requested":
            fail("failed-precondition", f"Payout status is {p.get('status')}")
        amount = int(p["amountMinor"])
        fee = int(p.get("networkFeeMinor") or 100)
        lines = [
            {"account": "payout:pending", "deltaMinor": -amount},
            {"account": "external:crypto", "deltaMinor": amount - fee},
            {"account": "external:network_fees", "deltaMinor": fee},
        ]
        assert_balanced(lines)
        tx_id = payout_tx_id(f"{payout_id}_approved")
        tx.set(db.document(f"ledger/{tx_id}"), {"type": "payout_sent", "lines": lines,
                                                "idempotencyKey": tx_id, "createdAt": SERVER_TIMESTAMP})
        if p.get("creatorId"):
            tx.set(db.document(f"creator_balances/{p['creatorId']}"), {
                "pendingPayoutBalance": INCREMENT(-amount / 100), "updatedAt": SERVER_TIMESTAMP,
            }, merge=True)
        tx.update(payout_ref, {"status": "sent", "txHash": tx_hash, "approvedBy": admin_uid,
                               "sentAt": SERVER_TIMESTAMP, "updatedAt": SERVER_TIMESTAMP})
        return {"success": True, "payoutId": payout_id, "status": "sent"}

    return run_transaction(db, work)


def reject_payout(db, *, admin_uid: str, payout_id: str, reason: str | None) -> dict:
    """Admin refuses the payout: the reserved money goes back to the creator's available balance."""
    payout_ref = db.document(f"payouts/{payout_id}")

    def work(tx):
        snap = tx_get(tx, payout_ref)
        if not snap.exists:
            fail("not-found", "Payout not found")
        p = data(snap)
        if p.get("status") != "requested":
            fail("failed-precondition", f"Payout status is {p.get('status')}")
        amount = int(p["amountMinor"])
        creator_id = p["creatorId"]
        lines = [
            {"account": "payout:pending", "deltaMinor": -amount},
            {"account": f"creator:{creator_id}:available", "deltaMinor": amount},
        ]
        assert_balanced(lines)
        tx_id = payout_tx_id(f"{payout_id}_rejected")
        tx.set(db.document(f"ledger/{tx_id}"), {"type": "payout_rejected", "lines": lines,
                                                "idempotencyKey": tx_id, "createdAt": SERVER_TIMESTAMP})
        tx.set(db.document(f"creatorEarnings/{creator_id}/shards/0"), {"availableMinor": INCREMENT(amount)}, merge=True)
        tx.set(db.document(f"creator_balances/{creator_id}"), {
            "availableBalance": INCREMENT(amount / 100), "pendingPayoutBalance": INCREMENT(-amount / 100),
            "updatedAt": SERVER_TIMESTAMP,
        }, merge=True)
        tx.update(payout_ref, {"status": "rejected", "rejectionReason": reason or "Rejected by admin",
                               "rejectedBy": admin_uid, "updatedAt": SERVER_TIMESTAMP})
        return {"success": True, "payoutId": payout_id, "status": "rejected"}

    return run_transaction(db, work)
