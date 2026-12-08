"""Agora access rules, NowPayments signature + webhook, uploads, rate limit, scheduled jobs."""

import hashlib
import hmac
import time

import pytest

from tests.fake_firestore import ms_ts
from unlukt import agora, jobs, money, payments, uploads
from unlukt.rate_limit import over_limit


def now():
    return int(time.time() * 1000)


# ── Agora ────────────────────────────────────────────────────────────────────
@pytest.fixture
def live(db):
    db.seed("users/cre", {"username": "cre", "livestreamFree": False, "is_live": True})
    db.seed("livestream_rooms/cre", {"settings": {"entryFree": False, "entryPrice": 4}})
    db.seed("users/fan", {"username": "fan"})
    db.seed("user_balances/fan", {"balance": 10})
    return db


def role(db, uid, **body):
    return agora.decide_role(db, uid, {"channelName": "livestream_cre", **body})


def status_of(fn):
    with pytest.raises(agora.AccessError) as e:
        fn()
    return e.value.status, e.value.message


def test_host_and_paid_viewer(live):
    db = live
    assert role(db, "cre") == agora.ROLE_PUBLISHER
    # a client-sent creatorId can't make you the host
    assert role(db, "fan", creatorId="fan") == agora.ROLE_SUBSCRIBER
    assert db.data("user_balances/fan")["balance"] == 6  # bought one hour ($4)
    role(db, "fan")                                       # still inside the hour: no new charge
    assert db.data("user_balances/fan")["balance"] == 6


def test_token_refresh_never_charges(live):
    db = live
    assert status_of(lambda: role(db, "fan", noPurchase=True)) == (402, "TICKET_EXPIRED")
    assert db.data("user_balances/fan")["balance"] == 10


def test_keep_watching_extends_running_ticket(live):
    db = live
    role(db, "fan")
    first = db.list("livestream_tickets/")[0]
    first_exp = db.data(first)["expiresAt"]
    role(db, "fan", renewTicket=True)
    assert db.data("user_balances/fan")["balance"] == 2
    tickets = sorted(db.data(p)["expiresAt"] for p in db.list("livestream_tickets/"))
    assert len(tickets) == 2 and (tickets[1] - first_exp).total_seconds() == 3600
    # Pressing again later extends from the newest ticket — here the fan can't afford it ($2 < $4)
    assert status_of(lambda: role(db, "fan", renewTicket=True))[0] == 402  # $2 left < $4: insufficient
    assert db.data("user_balances/fan")["balance"] == 2


def test_free_live_and_stage_guest(live):
    db = live
    db.seed("livestream_rooms/cre", {"settings": {"entryFree": True}, "stageGuests": [{"userId": "fan"}]})
    assert role(db, "fan") == agora.ROLE_PUBLISHER
    assert db.data("user_balances/fan")["balance"] == 10


def test_private_call_rules(db):
    db.seed("call_bookings/abc123", {"userId": "fan", "creatorId": "cre", "status": "confirmed"})
    assert agora.decide_role(db, "fan", {"channelName": "video_abc123"}) == agora.ROLE_PUBLISHER
    assert status_of(lambda: agora.decide_role(db, "stranger", {"channelName": "video_abc123"}))[0] == 403
    assert status_of(lambda: agora.decide_role(db, "fan", {"channelName": "anything"}))[0] == 400
    assert status_of(lambda: agora.decide_role(db, "fan", {"channelName": "video_abc123", "bookingId": "zzz999"}))[0] == 400
    db.seed("call_bookings/abc123", {"userId": "fan", "creatorId": "cre", "status": "completed"})
    assert status_of(lambda: agora.decide_role(db, "fan", {"channelName": "video_abc123"})) == (403, "This call is completed")


def test_build_token():
    t = agora.build_token("970CA35de60c44645bbae8a215061b33", "5CFd2fd1755d40ecb72977518be15d3b", "livestream_x", 2)
    assert t["token"].startswith("006") and t["uid"] == 0 and t["expiresAt"] > time.time() + 3500


# ── NowPayments ──────────────────────────────────────────────────────────────
def sign(body_text: str, secret="ipn"):
    return hmac.new(secret.encode(), body_text.encode(), hashlib.sha512).hexdigest()


def test_signature_matches_javascript_json():
    body = {"payment_status": "finished", "price_amount": 10.0, "actually_paid": 5e-05, "order_id": "CRYPTO_1"}
    # What JavaScript's JSON.stringify(sortObject(body)) produces:
    js_text = '{"actually_paid":0.00005,"order_id":"CRYPTO_1","payment_status":"finished","price_amount":10}'
    assert payments.signature_ok(body, sign(js_text), "ipn")
    assert not payments.signature_ok(body, sign(js_text, "wrong"), "ipn")
    assert not payments.signature_ok(body, None, "ipn")


def test_webhook_credits_once(db):
    db.seed("crypto_payments/p1", {"reference": "CRYPTO_1", "userId": "fan", "contentType": "topup",
                                   "status": "pending_payment", "baseAmount": 9999})
    body = {"order_id": "CRYPTO_1", "payment_id": 555, "payment_status": "finished", "price_amount": 10.15}
    payments.handle_ipn(db, body)
    assert db.data("user_balances/fan")["balance"] == 10  # from the SIGNED amount minus 1.5% VAT, not baseAmount
    assert db.data("crypto_payments/p1")["status"] == "completed"
    payments.handle_ipn(db, body)  # NowPayments repeats itself
    assert db.data("user_balances/fan")["balance"] == 10
    assert payments.handle_ipn(db, {"order_id": "nope", "payment_status": "finished"}).startswith("no payment")
    payments.handle_ipn(db, {**body, "order_id": "CRYPTO_1", "payment_status": "expired"})  # completed stays credited
    assert db.data("user_balances/fan")["balance"] == 10


# ── Uploads ──────────────────────────────────────────────────────────────────
def test_upload_checks():
    assert uploads.check_file("image/JPEG", 1000) == "jpg"
    for mt in ["text/html", "image/svg+xml", "application/javascript", ""]:
        with pytest.raises(uploads.UploadError) as e:
            uploads.check_file(mt, 10)
        assert e.value.status == 415
    with pytest.raises(uploads.UploadError):
        uploads.check_file("image/png", 26 * 1024 * 1024)
    p = uploads.storage_path("u1", "my photo.html", "ppv-messages", "png")
    assert p.startswith("private/u1/") and p.endswith("_my_photo.png")
    assert uploads.storage_path("u1", "a.jpg", "posts", "jpg").startswith("uploads/u1/")


# ── Rate limit ───────────────────────────────────────────────────────────────
def test_rate_limit(db):
    assert [over_limit(db, "k", 3, 60_000) for _ in range(4)] == [False, False, False, True]
    assert over_limit(db, "other", 3, 60_000) is False


# ── Scheduled no-show sweep ──────────────────────────────────────────────────
def test_no_show_sweep(db):
    db.seed("users/fan", {})
    db.seed("users/cre", {"createdAt": ms_ts(now())})
    db.seed("user_balances/fan", {"balance": 100})
    r = money.book_call(db, "fan", {"creatorId": "cre", "callType": "video", "duration": 30,
                                    "scheduledAt": now() + 10 * 60000, "requestId": "req-sweep-123456"})
    assert jobs.refund_no_show_calls(db) == 0  # slot not over yet
    ref = f"call_bookings/{r['bookingId']}"
    db.seed(ref, {**db.data(ref), "scheduledAt": ms_ts(now() - 2 * 3600_000)})
    db.seed("call_bookings/legacy", {"userId": "fan", "creatorId": "cre", "status": "confirmed", "price": 9,
                                     "scheduledAt": ms_ts(now() - 2 * 3600_000)})
    assert jobs.refund_no_show_calls(db) == 1  # the legacy one is left for support
    assert db.data("user_balances/fan")["balance"] == 100
    assert db.data(ref)["status"] == "refunded"


# ── Top-ups: paying more, less, or in two parts ──────────────────────────────
@pytest.fixture
def topup(db):
    db.seed("crypto_payments/p9", {"reference": "CRYPTO_9", "userId": "fan", "contentType": "topup",
                                   "status": "pending_payment"})
    return db


def ipn(status, paid, expected=10.15, price=10.15):
    return {"order_id": "CRYPTO_9", "payment_id": 9, "payment_status": status, "price_amount": price,
            "pay_amount": expected, "actually_paid": paid}


def test_topup_overpaid_gets_real_amount(topup):
    payments.handle_ipn(topup, ipn("finished", 20.30))  # sent double
    assert topup.data("user_balances/fan")["balance"] == 20


def test_topup_partial_then_rest(topup):
    payments.handle_ipn(topup, ipn("partially_paid", 5.075))  # half
    assert topup.data("user_balances/fan")["balance"] == 5
    assert topup.data("crypto_payments/p9")["status"] == "partially_paid"
    payments.handle_ipn(topup, ipn("finished", 10.15))         # sent the rest
    assert topup.data("user_balances/fan")["balance"] == 10   # +5 more, not +10
    payments.handle_ipn(topup, ipn("finished", 10.15))         # NowPayments repeats
    assert topup.data("user_balances/fan")["balance"] == 10
    history = [topup.data(k) for k in topup.list("transactions/")]
    assert sorted(t["amount"] for t in history) == [5, 5]


def test_late_expired_never_undoes_credit(topup):
    payments.handle_ipn(topup, ipn("finished", 10.15))
    payments.handle_ipn(topup, ipn("expired", 10.15))
    assert topup.data("crypto_payments/p9")["status"] == "completed"
    assert topup.data("user_balances/fan")["balance"] == 10


# ── KYC ID photos ────────────────────────────────────────────────────────────
def test_kyc_uploads_go_to_private_kyc():
    assert uploads.storage_path("u1", "passport.jpg", "kyc/u1", "jpg").startswith("private/kyc/u1/")
    assert uploads.storage_path("u1", "a.jpg", "kyc", "jpg").startswith("private/kyc/u1/")
    assert not uploads.is_paid_video("video/mp4", "kyc/u1")  # never watermarked


def test_kyc_media_signed_links(db, monkeypatch):
    from unlukt import media
    monkeypatch.setenv("BUNNY_TOKEN_KEY", "k")
    cdn = "https://unlukt.b-cdn.net"
    db.seed("kyc/u1", {"idFrontUrl": f"{cdn}/private/kyc/u1/f.jpg", "idBackUrl": f"{cdn}/private/kyc/u1/b.jpg"})
    links = media.kyc_media(db, "u1")
    assert "/private/kyc/u1/f.jpg?token=" in links["idFrontUrl"] and links["selfieUrl"] is None
    db.seed("users/old", {"kycData": {"selfieUrl": f"{cdn}/uploads/old/s.jpg"}})  # legacy inline
    assert media.kyc_media(db, "old")["selfieUrl"] == f"{cdn}/uploads/old/s.jpg"


# ── Subscriber counts (numbers only) ─────────────────────────────────────────
def test_subscriber_counts(db):
    from unlukt import stats
    stats._cache["at"] = 0
    future, past = ms_ts(now() + 86_400_000), ms_ts(now() - 1000)
    db.seed("subscriptions/a_c1", {"creatorId": "c1", "status": "active", "expiresAt": future})
    db.seed("subscriptions/b_c1", {"creatorId": "c1", "status": "active", "expiresAt": future})
    db.seed("subscriptions/d_c1", {"creatorId": "c1", "status": "active", "expiresAt": past})      # ran out
    db.seed("subscriptions/e_c1", {"creatorId": "c1", "status": "cancelled", "expiresAt": future})
    db.seed("subscriptions/a_c2", {"creatorId": "c2", "status": "active"})
    assert stats.subscriber_counts(db, ["c1", "c3"]) == {"c1": 2, "c3": 0}
    assert stats.subscriber_counts(db) == {"c1": 2, "c2": 1}


# ── Call reminders ("your call starts in 2 minutes") ─────────────────────────
def test_call_reminders_sent_once_and_only_when_due(db):
    base = {"userIds": ["fan", "cre"], "type": "call_reminder", "message": "starts in 2 minutes", "bookingId": "b1",
            "sent": False}
    db.seed("scheduled_notifications/due", {**base, "sendAt": ms_ts(now() - 30_000)})
    db.seed("scheduled_notifications/later", {**base, "sendAt": ms_ts(now() + 10 * 60_000)})
    db.seed("scheduled_notifications/stale", {**base, "sendAt": ms_ts(now() - 3 * 3600_000)})

    assert jobs.send_call_reminders(db) == 1
    sent = [db.data(p) for p in db.list("notifications/") if db.data(p).get("bookingId") == "b1"]
    assert sorted(n["userId"] for n in sent) == ["cre", "fan"]
    assert db.data("scheduled_notifications/due")["sent"] is True
    assert db.data("scheduled_notifications/later")["sent"] is False  # not yet
    assert db.data("scheduled_notifications/stale")["sent"] is False  # too old, skipped

    assert jobs.send_call_reminders(db) == 0  # next minute: nothing sent twice
