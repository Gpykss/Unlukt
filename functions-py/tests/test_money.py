"""Money tests — the same scenarios as the old Node tests (functions/test/money.test.js).

Run:  cd functions-py && python -m pytest -q
"""

import itertools
import time

import pytest
from firebase_functions.https_fn import HttpsError

from tests.fake_firestore import ms_ts
from unlukt import ledger, money as m, pricing as P

_n = itertools.count(1)
DAY = 86_400_000


def rid():
    return f"req-{int(time.time() * 1000)}-{next(_n)}-abcdefgh"


def now():
    return int(time.time() * 1000)


def near(a, b):
    assert abs(a - b) < 1e-9, f"{a} != {b}"


def raises(fn, match=""):
    """The call must fail with an app error whose message contains `match`."""
    with pytest.raises(HttpsError) as e:
        fn()
    assert match in e.value.message, e.value.message


@pytest.fixture
def db(db):
    db.seed("users/fan", {"username": "fan", "displayName": "Fan"})
    db.seed("users/creator", {"username": "cre", "displayName": "Creator", "createdAt": ms_ts(now())})
    db.seed("users/ambCreator", {"username": "ac", "role": "ambassador"})
    db.seed("users/amb", {"username": "amb", "role": "ambassador", "ambassadorBalance": 0})
    db.seed("users/referred", {"username": "ref", "referredBy": "amb", "createdAt": ms_ts(now() - 1000)})
    db.seed("users/notAmbRef", {"username": "x", "referredBy": "fan", "createdAt": ms_ts(now())})
    db.seed("user_balances/fan", {"balance": 100})
    db.seed("wallets/fan", {"balanceMinor": 1})  # stale mirror — must NOT be trusted
    return db


def bal(db, uid):
    return (db.data(f"user_balances/{uid}") or {}).get("balance")


def earn(db, uid):
    return (db.data(f"creator_balances/{uid}") or {}).get("availableBalance") or 0


def test_tip_split_and_idempotent(db):
    req = rid()
    r1 = m.tip(db, "fan", {"creatorId": "creator", "amount": 10, "requestId": req})
    near(bal(db, "fan"), 90)
    near(earn(db, "creator"), 8)
    assert db.data("wallets/fan")["balanceMinor"] == 9000
    r2 = m.tip(db, "fan", {"creatorId": "creator", "amount": 10, "requestId": req})
    assert r2["duplicate"] is True
    near(bal(db, "fan"), 90)  # charged once
    assert r1["tipId"] == r2["tipId"]
    assert db.data(f"tips/{r1['tipId']}")


def test_tip_ambassador_creator_keeps_90(db):
    m.tip(db, "fan", {"creatorId": "ambCreator", "amount": 10, "requestId": rid()})
    near(earn(db, "ambCreator"), 9)


def test_tip_referred_creator_pays_ambassador_5(db):
    m.tip(db, "fan", {"creatorId": "referred", "amount": 20, "requestId": rid()})
    near(earn(db, "referred"), 16)
    near(db.data("users/amb")["ambassadorBalance"], 1)


def test_tip_referral_to_non_ambassador_pays_nobody(db):
    m.tip(db, "fan", {"creatorId": "notAmbRef", "amount": 10, "requestId": rid()})
    near(earn(db, "notAmbRef"), 8)
    assert "ambassadorBalance" not in db.data("users/fan")


def test_tip_bad_amounts_and_insufficient_balance(db):
    for amount in [-50, 0, 0.5, "abc", 20000, None]:
        raises(lambda: m.tip(db, "fan", {"creatorId": "creator", "amount": amount, "requestId": rid()}))
    raises(lambda: m.tip(db, "fan", {"creatorId": "creator", "amount": 500, "requestId": rid()}), "Insufficient")
    near(bal(db, "fan"), 100)
    assert earn(db, "creator") == 0
    raises(lambda: m.tip(db, "fan", {"creatorId": "fan", "amount": 5, "requestId": rid()}))
    raises(lambda: m.tip(db, "fan", {"creatorId": "creator", "amount": 5, "requestId": "short"}), "request id")


def test_call_price_discount_one_booking_and_refund(db):
    db.seed("creator_availability/creator", {"videoCallPrice": 20, "callsEnabled": True})
    db.seed("subscriptions/fan_creator", {"status": "active", "tier": "vip", "expiresAt": ms_ts(now() + DAY)})
    at = now() + 10 * 60000
    r = m.book_call(db, "fan", {"creatorId": "creator", "callType": "video", "duration": 60, "scheduledAt": at, "requestId": rid()})
    near(r["price"], 36)  # 20 per 30 min × 2 = 40, VIP −10%
    near(bal(db, "fan"), 64)
    near(earn(db, "creator"), 28.8)
    b = db.data(f"call_bookings/{r['bookingId']}")
    assert b["status"] == "confirmed" and b["creatorPaid"] is True

    db.seed("user_balances/fan2", {"balance": 100})
    raises(lambda: m.book_call(db, "fan2", {"creatorId": "creator", "callType": "video", "duration": 30,
                                             "scheduledAt": at, "requestId": rid()}), "already has a call")

    out = m.refund_call(db, "creator", {"bookingId": r["bookingId"], "reason": "busy"})
    assert out["status"] == "rejected"
    near(bal(db, "fan"), 100)
    near(earn(db, "creator"), 0)
    raises(lambda: m.refund_call(db, "fan", {"bookingId": r["bookingId"]}))  # never twice
    near(bal(db, "fan"), 100)


def test_call_checks(db):
    at = now() + 10 * 60000
    base = {"creatorId": "creator", "callType": "voice"}
    raises(lambda: m.book_call(db, "fan", {**base, "duration": 30, "scheduledAt": now(), "requestId": rid()}), "2 minutes")
    raises(lambda: m.book_call(db, "fan", {**base, "duration": 45, "scheduledAt": at, "requestId": rid()}), "length")
    raises(lambda: m.book_call(db, "fan", {**base, "duration": 30, "scheduledAt": at, "expectedPrice": 1,
                                            "requestId": rid()}), "price changed")
    r = m.book_call(db, "fan", {**base, "duration": 30, "scheduledAt": at, "requestId": rid()})
    near(r["price"], 3)
    raises(lambda: m.refund_call(db, "amb", {"bookingId": r["bookingId"]}), "not part")
    assert m.refund_call(db, "fan", {"bookingId": r["bookingId"]})["status"] == "cancelled"


def test_call_legacy_booking_needs_admin_check(db):
    db.seed("call_bookings/old", {"userId": "fan", "creatorId": "creator", "price": 10, "creatorEarning": 8,
                                  "status": "confirmed", "duration": 30, "scheduledAt": ms_ts(now() + 3600_000),
                                  "creatorPaid": True})
    db.seed("creator_balances/creator", {"availableBalance": 8})
    raises(lambda: m.refund_call(db, "fan", {"bookingId": "old"}), "support")
    near(bal(db, "fan"), 100)
    db.seed("call_bookings/old", {**db.data("call_bookings/old"), "legacyVerified": True})
    m.refund_call(db, "fan", {"bookingId": "old"})
    near(bal(db, "fan"), 110)
    near(earn(db, "creator"), 0)


def test_subscription_price_no_double_charge_renew(db):
    db.seed("creator_tiers/creator", {"vip": {"price": 25}})
    sub = {"creatorId": "creator", "tier": "vip", "duration": "monthly"}
    r = m.subscribe(db, "fan", {**sub, "requestId": rid()})
    near(r["price"], 25)
    assert r["mode"] == "new"
    near(bal(db, "fan"), 75)
    assert db.data("users/creator")["subscribersCount"] == 1
    raises(lambda: m.subscribe(db, "fan", {**sub, "requestId": rid()}), "already on this plan")
    near(bal(db, "fan"), 75)
    near(earn(db, "creator"), 20)
    soon = now() + 2 * DAY
    db.seed("subscriptions/fan_creator", {**db.data("subscriptions/fan_creator"), "expiresAt": ms_ts(soon)})
    r2 = m.subscribe(db, "fan", {**sub, "requestId": rid()})
    assert r2["mode"] == "renew"
    assert abs(r2["expiresAt"] - (soon + 30 * DAY)) < 5000
    near(bal(db, "fan"), 50)
    assert db.data("users/creator")["subscribersCount"] == 1
    raises(lambda: m.subscribe(db, "fan", {**sub, "duration": "weekly", "requestId": rid()}))
    raises(lambda: m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "daily",
                                           "requestId": rid()}), "duration")


def test_subscription_switch_plan(db):
    db.seed("creator_tiers/creator", {"vip": {"price": 25}})
    m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "monthly", "requestId": rid()})
    near(bal(db, "fan"), 90.01)
    before = now()
    up = m.subscribe(db, "fan", {"creatorId": "creator", "tier": "vip", "duration": "monthly", "requestId": rid()})
    assert up["mode"] == "switch"
    near(up["price"], 25)
    near(bal(db, "fan"), 65.01)
    assert before + 30 * DAY <= up["expiresAt"] < now() + 30 * DAY + 5000
    s = db.data("subscriptions/fan_creator")
    assert s["tier"] == "vip" and s["status"] == "active" and s["previousPlan"]["tier"] == "supporter"
    assert db.data("users/creator")["subscribersCount"] == 1
    near(earn(db, "creator"), 8 + 20)  # 80% of 9.99 (the fee rounds down, so 8.00) and of 25
    db.seed("subscriptions/fan_creator", {**db.data("subscriptions/fan_creator"), "status": "cancelled"})
    db.seed("users/creator", {**db.data("users/creator"), "subscribersCount": 0})
    raises(lambda: m.subscribe(db, "fan", {"creatorId": "creator", "tier": "vip", "duration": "monthly",
                                           "requestId": rid()}), "already on this plan")
    back = m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "monthly", "requestId": rid()})
    assert back["mode"] == "switch"
    assert db.data("subscriptions/fan_creator")["status"] == "active"
    assert "cancelledAt" not in db.data("subscriptions/fan_creator")
    assert db.data("users/creator")["subscribersCount"] == 1
    db.seed("subscriptions/fan_creator", {**db.data("subscriptions/fan_creator"), "expiresAt": ms_ts(now() - 1000)})
    again = m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "monthly", "requestId": rid()})
    assert again["mode"] == "new"


def test_subscription_discount_and_js_rounding(db):
    db.seed("creator_discounts/creator", {"limited_time": {"active": True, "percent": 50,
                                                           "expiresAt": ms_ts(now() + DAY).isoformat()}})
    r = m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "monthly", "requestId": rid()})
    near(r["price"], 5)  # 9.99 × 50% = 4.995 → 5.00 (JavaScript rounding; Python's round() would give 4.99)


def test_community_paid_once_free_costs_nothing(db):
    db.seed("communities/c1", {"creatorId": "creator", "name": "C1", "price": 12, "isPrivate": True})
    db.seed("communities/c2", {"creatorId": "creator", "name": "Free", "isPrivate": False})
    m.join_community(db, "fan", {"communityId": "c1", "joinType": "monthly", "requestId": rid()})
    near(bal(db, "fan"), 88)
    near(earn(db, "creator"), 9.6)
    assert m.join_community(db, "fan", {"communityId": "c1", "joinType": "monthly", "requestId": rid()})["alreadyMember"]
    near(bal(db, "fan"), 88)
    m.join_community(db, "fan", {"communityId": "c2", "requestId": rid()})
    near(bal(db, "fan"), 88)
    assert db.data("community_members/fan_c2")["subscriptionStatus"] == "active"
    assert db.data("communities/c1")["memberCount"] == 1


def test_community_onetime_is_lifetime(db):
    db.seed("communities/c3", {"creatorId": "creator", "name": "C3", "price": 10, "oneTimePrice": 25, "isPrivate": True})
    r = m.join_community(db, "fan", {"communityId": "c3", "joinType": "onetime", "expectedPrice": 25, "requestId": rid()})
    near(r["price"], 25)
    assert db.data("community_members/fan_c3")["subscriptionEnd"] is None


def test_live_prices_and_decline_refund(db):
    db.seed("users/creator", {"username": "cre", "is_live": True})
    db.seed("livestream_rooms/creator", {"settings": {"questionPrice": 3, "guestPrice": 0,
                                                      "requestMenu": [{"label": "Shoutout", "price": 5}],
                                                      "customRequestMin": 7}})
    q = m.live_pay(db, "fan", {"creatorId": "creator", "action": "question", "text": "hi?", "requestId": rid()})
    near(bal(db, "fan"), 97)
    r = m.live_pay(db, "fan", {"creatorId": "creator", "action": "request", "label": "Shoutout", "amount": 1, "requestId": rid()})
    near(r["amount"], 5)  # menu price, not the app's 1
    raises(lambda: m.live_pay(db, "fan", {"creatorId": "creator", "action": "request", "label": "x", "amount": 3,
                                          "requestId": rid()}), "start at 7")
    g = m.live_pay(db, "fan", {"creatorId": "creator", "action": "guest", "requestId": rid()})
    assert g["amount"] == 0
    assert db.data(f"livestream_rooms/creator/messages/{g['messageId']}")["type"] == "stage_request"
    near(bal(db, "fan"), 92)
    m.live_decline(db, "creator", {"messageId": q["messageId"]})
    near(bal(db, "fan"), 95)
    assert db.data(f"livestream_rooms/creator/messages/{q['messageId']}")["status"] == "declined"
    m.live_decline(db, "creator", {"messageId": q["messageId"]})  # second decline: no double refund
    near(bal(db, "fan"), 95)
    db.seed("users/creator", {"username": "cre", "is_live": False})
    raises(lambda: m.live_pay(db, "fan", {"creatorId": "creator", "action": "tip", "amount": 5, "requestId": rid()}),
           "isn't live")


def test_live_ticket_once_per_hour_and_extension(db):
    db.seed("users/creator", {"username": "cre", "livestreamPrice": 4})
    m.buy_live_ticket(db, "fan", "creator")
    m.buy_live_ticket(db, "fan", "creator")
    near(bal(db, "fan"), 96)
    near(earn(db, "creator"), 3.2)
    # "Keep watching": the new hour starts where the running ticket ends; a double tap charges once
    running_until = now() + 10 * 60000
    t = m.buy_live_ticket(db, "fan", "creator", extend_from_ms=running_until)
    m.buy_live_ticket(db, "fan", "creator", extend_from_ms=running_until)
    near(bal(db, "fan"), 92)
    from unlukt.common import to_millis
    assert to_millis(db.data(f"livestream_tickets/{t['ticketId']}")["expiresAt"]) == running_until + 3600_000


def test_post_unlock_uses_user_balances(db):
    db.seed("posts/p1", {"userId": "creator", "price": 7})
    ledger.unlock_post(db, fan_uid="fan", post_id="p1")
    near(bal(db, "fan"), 93)
    near(earn(db, "creator"), 5.6)
    assert ledger.unlock_post(db, fan_uid="fan", post_id="p1")["alreadyUnlocked"] is True
    near(bal(db, "fan"), 93)


def test_payout_real_balance_server_fee(db):
    db.seed("creator_balances/creator", {"availableBalance": 50})
    raises(lambda: ledger.request_payout(db, creator_id="creator", owner_uid="creator", amount_minor=6000,
                                         payout_address="TXYZabcdefghijk"), "Insufficient")
    r = ledger.request_payout(db, creator_id="creator", owner_uid="creator", amount_minor=3000,
                              payout_address="TXYZabcdefghijk")
    near(earn(db, "creator"), 20)
    assert db.data(f"payouts/{r['payoutId']}")["networkFeeMinor"] == 60
    # admin rejects → money back
    ledger.reject_payout(db, admin_uid="admin", payout_id=r["payoutId"], reason=None)
    near(earn(db, "creator"), 50)
    raises(lambda: ledger.approve_payout(db, admin_uid="admin", payout_id=r["payoutId"], tx_hash="0x1"), "rejected")


def test_payout_approve(db):
    db.seed("creator_balances/creator", {"availableBalance": 50})
    r = ledger.request_payout(db, creator_id="creator", owner_uid="creator", amount_minor=3000,
                              payout_address="TXYZabcdefghijk")
    ledger.approve_payout(db, admin_uid="admin", payout_id=r["payoutId"], tx_hash="0xabc")
    assert db.data(f"payouts/{r['payoutId']}")["status"] == "sent"
    near(db.data("creator_balances/creator")["pendingPayoutBalance"], 0)


def test_ambassador_claim_once(db):
    db.seed("users/amb", {"role": "ambassador", "ambassadorBalance": 12.5})
    m.claim_ambassador(db, "amb")
    m.claim_ambassador(db, "amb")
    near(earn(db, "amb"), 12.5)
    assert db.data("users/amb")["ambassadorBalance"] == 0


def test_money_is_conserved(db):
    db.seed("users/creator", {"username": "cre", "is_live": True})
    db.seed("livestream_rooms/creator", {"settings": {}})
    m.tip(db, "fan", {"creatorId": "referred", "amount": 10, "requestId": rid()})
    m.live_pay(db, "fan", {"creatorId": "creator", "action": "tip", "amount": 5, "requestId": rid()})
    fan_spent = 100 - bal(db, "fan")
    creators = earn(db, "referred") + earn(db, "creator")
    amb = db.data("users/amb").get("ambassadorBalance") or 0
    platform = sum(l["deltaMinor"] for p in db.list("ledger/") for l in db.data(p).get("lines", [])
                   if l["account"] == "platform:revenue") / 100
    near(fan_spent, creators + amb + platform)


def test_admin_ngn_recomputes_and_credits_once(db):
    db.seed("settings/ngn_rate", {"rate": 1500, "buffer": 0})
    db.seed("ngn_payments/p1", {"userId": "fan", "amountNGN": 15150, "amountUSD": 1000, "status": "pending"})
    r = m.admin_topup(db, "admin", {"kind": "ngn", "paymentId": "p1"})
    near(r["credited"], 10.2)  # 15150 / 1515 = 10 → +2% cap
    near(bal(db, "fan"), 110.2)
    raises(lambda: m.admin_topup(db, "admin", {"kind": "ngn", "paymentId": "p1"}), "Already")
    near(bal(db, "fan"), 110.2)
    db.seed("ngn_payments/p2", {"userId": "fan", "amountNGN": 15150, "amountUSD": 10, "status": "pending"})
    near(m.admin_topup(db, "admin", {"kind": "ngn", "paymentId": "p2"})["credited"], 10)


def test_retry_returns_first_result(db):
    db.seed("users/creator", {"username": "cre", "is_live": True})
    db.seed("livestream_rooms/creator", {"settings": {}})
    req = rid()
    r1 = m.live_pay(db, "fan", {"creatorId": "creator", "action": "tip", "amount": 3, "requestId": req})
    db.seed("users/creator", {"username": "cre", "is_live": False})  # live ended meanwhile
    r2 = m.live_pay(db, "fan", {"creatorId": "creator", "action": "tip", "amount": 3, "requestId": req})
    assert r2["duplicate"] is True and r2["messageId"] == r1["messageId"]
    near(bal(db, "fan"), 97)


def test_refund_after_ambassador_claimed(db):
    at = now() + 10 * 60000
    r = m.book_call(db, "fan", {"creatorId": "referred", "callType": "video", "duration": 30, "scheduledAt": at,
                                "requestId": rid()})
    near(db.data("users/amb")["ambassadorBalance"], 0.25)
    m.claim_ambassador(db, "amb")
    near(earn(db, "amb"), 0.25)
    m.refund_call(db, "fan", {"bookingId": r["bookingId"]})
    near(db.data("users/amb")["ambassadorBalance"], 0)
    near(earn(db, "amb"), 0)
    near(bal(db, "fan"), 100)


def test_first_month_discount_only_first_time(db):
    db.seed("creator_discounts/creator", {"first_month": {"active": True, "percent": 50}})
    r1 = m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "monthly", "requestId": rid()})
    near(r1["price"], 5)
    db.seed("subscriptions/fan_creator", {**db.data("subscriptions/fan_creator"), "expiresAt": ms_ts(now() - 1000)})
    r2 = m.subscribe(db, "fan", {"creatorId": "creator", "tier": "supporter", "duration": "monthly", "requestId": rid()})
    near(r2["price"], 9.99)
    assert P.active_tier({"status": "cancelled", "tier": "vip", "expiresAt": ms_ts(now() + 1_000_000)}) == "vip"
    assert P.active_tier({"status": "cancelled", "tier": "vip", "expiresAt": ms_ts(now() - 1_000_000)}) is None


def test_ppv_paid_to_sender(db):
    db.seed("conversations/cv", {"participants": ["fan", "creator"], "creatorId": "fan"})  # forged
    db.seed("conversations/cv/messages/m1", {"senderId": "creator", "isPPV": True, "unlockPrice": 4})
    ledger.unlock_message(db, fan_uid="fan", conversation_id="cv", message_id="m1")
    hist = [db.data(k) for k in db.list("transactions/")]
    hist = [t for t in hist if t["userId"] == "fan" and t["contentType"] == "ppv"]
    assert len(hist) == 1
    near(hist[0]["amount"], -4)
    near(bal(db, "fan"), 96)
    near(earn(db, "creator"), 3.2)
    near(earn(db, "fan"), 0)
    assert db.data("conversations/cv/messages/m1")["unlockedBy"] == ["fan"]
    db.seed("conversations/cv/messages/m2", {"senderId": "creator", "isPPV": False, "unlockPrice": 4})
    raises(lambda: ledger.unlock_message(db, fan_uid="fan", conversation_id="cv", message_id="m2"), "not for sale")
    db.seed("conversations/cv/messages/m3", {"senderId": "creator", "isPPV": True, "unlockPrice": 0.5})
    db.seed("mediaPrivate/m3", {"priceMinor": 600})  # price snapshot wins over a later edit
    ledger.unlock_message(db, fan_uid="fan", conversation_id="cv", message_id="m3")
    near(bal(db, "fan"), 90)


def _started_alone(db, booking_id, at, both=False):
    ref = f"call_bookings/{booking_id}"
    extra = {"creatorEnteredCallAt": ms_ts(at)} if both else {}
    db.seed(ref, {**db.data(ref), "status": "in_progress", "callStartedAt": ms_ts(at), "userEnteredCallAt": ms_ts(at),
                  "scheduledAt": ms_ts(now() - 60 * 60000), **extra})


def test_creator_no_show_refunded(db):
    db.seed("creator_availability/creator", {"videoCallPrice": 20, "callsEnabled": True})
    at = now() + 10 * 60000
    r = m.book_call(db, "fan", {"creatorId": "creator", "callType": "video", "duration": 30, "scheduledAt": at, "requestId": rid()})
    near(bal(db, "fan"), 80)
    _started_alone(db, r["bookingId"], at)
    assert m.refund_call(db, "fan", {"bookingId": r["bookingId"]})["status"] == "refunded"
    near(bal(db, "fan"), 100)
    near(earn(db, "creator"), 0)


def test_call_both_joined_not_refundable(db):
    db.seed("creator_availability/creator", {"videoCallPrice": 20, "callsEnabled": True})
    at = now() + 10 * 60000
    r = m.book_call(db, "fan", {"creatorId": "creator", "callType": "video", "duration": 30, "scheduledAt": at, "requestId": rid()})
    _started_alone(db, r["bookingId"], at, both=True)
    raises(lambda: m.refund_call(db, "fan", {"bookingId": r["bookingId"]}), "can't be refunded")
    near(bal(db, "fan"), 80)


def test_old_documents_with_text_numbers_do_not_crash(db):
    """Old documents sometimes hold numbers as text ("30"); JavaScript coerced them, so must we."""
    from unlukt import jobs
    db.seed("call_bookings/str", {"userId": "fan", "creatorId": "creator", "status": "confirmed", "duration": "30",
                                  "scheduledAt": ms_ts(now() + 3600_000)})
    assert m.creator_call_status(db, "creator")["busy"] is True
    db.seed("call_bookings/str", {**db.data("call_bookings/str"), "scheduledAt": ms_ts(now() - 3 * 3600_000)})
    assert jobs.refund_no_show_calls(db) == 0  # legacy → skipped, but the sweep didn't crash


def test_empty_room_settings_use_defaults_like_node(db):
    db.seed("users/creator", {"username": "cre", "livestreamPrice": 2, "liveSettings": {"entryPrice": 3}})
    db.seed("livestream_rooms/creator", {"settings": {}})
    assert m.buy_live_ticket(db, "fan", "creator")["price"] == 10  # {} is "set" in JS → room defaults
