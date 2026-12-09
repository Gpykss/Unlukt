"""Unlukt backend — every Cloud Function, in Python.

This file is the "front door". Each function here only:
  1. receives the request (callable, HTTP, Firestore trigger or schedule),
  2. checks who is calling,
  3. hands the work to the business logic in the `unlukt/` package,
  4. sends the answer back.
Read a function here first, then follow it into unlukt/ to see the real logic.

Four kinds of functions:
  @https_fn.on_call        the app calls it with httpsCallable(functions, "name")(data).
                           Firebase checks the user's login for us → req.auth.uid.
                           Errors: raise HttpsError → the app gets e.code / e.message.
  @https_fn.on_request     a plain HTTPS endpoint (fetch(url) from the app, or a webhook from
                           another company). We read the Bearer token ourselves.
  @firestore_fn.on_...     runs when a document is created / updated (no user waiting).
  @scheduler_fn.on_schedule runs on a timer.

Names: the function names below (camelCase) are the API the React app calls, so they stay
exactly as they were in the Node backend. While both backends run side by side, the bottom of
this file publishes them as py_<name> (see "Side-by-side testing").
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os

import firebase_admin
from firebase_admin import auth, firestore
from firebase_functions import firestore_fn, https_fn, options, scheduler_fn
from firebase_functions.https_fn import FunctionsErrorCode, HttpsError
from firebase_functions.params import SecretParam

from unlukt import (agora, ambassador, emails, jobs, ledger, media, money, payments, sources, stats,
                    uploads, watermark)
from unlukt.accounts import Unauthorized, email_of, is_admin, verify_bearer
from unlukt.common import SERVER_TIMESTAMP, INCREMENT, data, num
from unlukt.rate_limit import over_limit

firebase_admin.initialize_app()
log = logging.getLogger("unlukt")

# App Check: when ENFORCE_APPCHECK=true (in functions-py/.env), callables only answer the real
# Unlukt site. Leave it off until the site sends App Check tokens.
options.set_global_options(region="us-central1",
                           enforce_app_check=os.environ.get("ENFORCE_APPCHECK") == "true")

# Secrets live in Google Secret Manager (firebase functions:secrets:set NAME), never in code.
BUNNY_STORAGE_PASSWORD = SecretParam("BUNNY_STORAGE_PASSWORD")
NOWPAYMENTS_API_KEY = SecretParam("NOWPAYMENTS_API_KEY")
NOWPAYMENTS_IPN_SECRET = SecretParam("NOWPAYMENTS_IPN_SECRET")
AGORA_APP_ID = SecretParam("AGORA_APP_ID")
AGORA_APP_CERTIFICATE = SecretParam("AGORA_APP_CERTIFICATE")
RESEND_API_KEY = SecretParam("RESEND_API_KEY")

# HTTP endpoints are called from the browser on another domain, so they answer CORS preflights
CORS = options.CorsOptions(cors_origins="*", cors_methods=["post"])
HOUR_MS = 60 * 60 * 1000


def db():
    """The Firestore client (created on first use, then reused by the same server instance)."""
    return firestore.client()


def signed_in(req: https_fn.CallableRequest) -> str:
    if req.auth is None:
        raise HttpsError(FunctionsErrorCode.UNAUTHENTICATED, "Sign in required")
    return req.auth.uid


def require_admin(uid: str) -> None:
    if not is_admin(db(), uid):
        raise HttpsError(FunctionsErrorCode.PERMISSION_DENIED, "Admin access required")


def limit(key: str, max_hits: int, window_ms: int, message: str) -> None:
    if over_limit(db(), key, max_hits, window_ms):
        raise HttpsError(FunctionsErrorCode.RESOURCE_EXHAUSTED, message)


def json_response(body: dict, status: int = 200) -> https_fn.Response:
    return https_fn.Response(json.dumps(body, default=str), status=status, mimetype="application/json")


# ═════════════════════════════════════════════════════════════════════════════
# Callable functions (the app: httpsCallable)
# ═════════════════════════════════════════════════════════════════════════════
SPEND = {"tip": money.tip, "call": money.book_call, "subscription": money.subscribe,
         "community": money.join_community, "live": money.live_pay}


@https_fn.on_call()
def spend(req: https_fn.CallableRequest):
    """Every wallet purchase: {kind: tip|call|subscription|community|live, ...details, requestId}."""
    uid = signed_in(req)
    d = req.data or {}
    action = SPEND.get(d.get("kind"))
    if action is None:
        raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "Unknown payment type")
    limit(f"spend_{uid}", 60, 60_000, "Too many payments — slow down a moment")
    return action(db(), uid, d)


@https_fn.on_call()
def refund(req: https_fn.CallableRequest):
    """{kind: "call", bookingId} cancel/reject a call · {kind: "live", messageId} decline a live request."""
    uid = signed_in(req)
    d = req.data or {}
    limit(f"refund_{uid}", 30, 60_000, "Too many requests")
    if d.get("kind") == "call":
        return money.refund_call(db(), uid, d)
    if d.get("kind") == "live":
        return money.live_decline(db(), uid, d)
    raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "Unknown refund type")


@https_fn.on_call()
def callStatus(req: https_fn.CallableRequest):
    uid = signed_in(req)
    d = req.data or {}
    if d.get("action") == "release":
        return money.release_call(db(), uid, {"bookingId": d.get("bookingId")})
    if not d.get("creatorId"):
        raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "creatorId required")
    return money.creator_call_status(db(), str(d["creatorId"]))


@https_fn.on_call(secrets=[BUNNY_STORAGE_PASSWORD], memory=options.MemoryOption.GB_1)
def unlock(req: https_fn.CallableRequest):
    """Buy a paid post {postId} or a locked message {conversationId, messageId}."""
    uid = signed_in(req)
    d = req.data or {}
    if d.get("postId"):
        r = ledger.unlock_post(db(), fan_uid=uid, post_id=str(d["postId"]))
        return {"success": True, "alreadyUnlocked": r["alreadyUnlocked"], "postId": r["postId"], "txId": r.get("txId")}
    if not d.get("conversationId") or not d.get("messageId"):
        raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "Missing postId or (conversationId, messageId)")
    r = ledger.unlock_message(db(), fan_uid=uid, conversation_id=str(d["conversationId"]), message_id=str(d["messageId"]))
    if not r["alreadyUnlocked"] and r["txId"]:
        _notify_ppv_unlock(uid, r["txId"], d["conversationId"])
    # Same link getMedia would give: a photo comes back stamped with this fan's @username
    url = media.get_media(db(), uid, {"conversationId": d["conversationId"], "messageId": d["messageId"]})["url"]
    return {"url": url, "alreadyUnlocked": r["alreadyUnlocked"], "txId": r["txId"]}


def _notify_ppv_unlock(fan_uid: str, tx_id: str, conversation_id: str) -> None:
    """Tell the creator someone unlocked their message (best effort, after the payment)."""
    try:
        led = data(db().document(f"ledger/{tx_id}").get())
        fan = data(db().document(f"users/{fan_uid}").get())
        gross = next((l for l in led.get("lines", []) if str(l.get("account")).startswith("fan:")), None)
        if led.get("creatorId"):
            db().collection("notifications").add({
                "userId": led["creatorId"], "type": "ppv_unlock", "actorId": fan_uid,
                "actorName": fan.get("displayName") or fan.get("username") or "A fan",
                "actorAvatar": fan.get("profilePicture") or fan.get("avatar"),
                "message": "unlocked your message" + (f" (${abs(gross['deltaMinor']) / 100:.2f})" if gross else ""),
                "conversationId": conversation_id, "read": False, "createdAt": SERVER_TIMESTAMP,
            })
    except Exception as e:  # noqa: BLE001
        log.warning("PPV notify failed: %s", e)


@https_fn.on_call()
def requestPayout(req: https_fn.CallableRequest):
    uid = signed_in(req)
    d = req.data or {}
    return ledger.request_payout(db(), creator_id=uid, owner_uid=uid, amount_minor=num(d.get("amountMinor")),
                                 payout_address=d.get("payoutAddress"))


@https_fn.on_call()
def approvePayout(req: https_fn.CallableRequest):
    uid = signed_in(req)
    require_admin(uid)
    d = req.data or {}
    if not d.get("payoutId") or not d.get("txHash"):
        raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "payoutId and txHash required")
    return ledger.approve_payout(db(), admin_uid=uid, payout_id=str(d["payoutId"]), tx_hash=str(d["txHash"]))


@https_fn.on_call()
def rejectPayout(req: https_fn.CallableRequest):
    uid = signed_in(req)
    require_admin(uid)
    d = req.data or {}
    if not d.get("payoutId"):
        raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "payoutId required")
    return ledger.reject_payout(db(), admin_uid=uid, payout_id=str(d["payoutId"]), reason=d.get("reason"))


@https_fn.on_call()
def claimAmbassador(req: https_fn.CallableRequest):
    return money.claim_ambassador(db(), signed_in(req))


@https_fn.on_call()
def adminTopup(req: https_fn.CallableRequest):
    uid = signed_in(req)
    require_admin(uid)
    return money.admin_topup(db(), uid, req.data or {})


@https_fn.on_call()
def sourceStats(req: https_fn.CallableRequest):
    uid = signed_in(req)
    require_admin(uid)
    return sources.source_stats(db(), since_days=(req.data or {}).get("sinceDays"))


@https_fn.on_call(secrets=[BUNNY_STORAGE_PASSWORD], memory=options.MemoryOption.GB_1, timeout_sec=120)
def getMedia(req: https_fn.CallableRequest):
    uid = req.auth.uid if req.auth else None
    if uid:
        limit(f"media_{uid}", 300, 60_000, "Slow down")
    return media.get_media(db(), uid, req.data or {})


@https_fn.on_call()
def subscriberCounts(req: https_fn.CallableRequest):
    """How many active subscribers creators have — numbers only, never who.

    {creatorIds: [...]} for specific creators, or {} for everyone (cached 5 minutes).
    Works without signing in: the counts are public, the subscriptions are not.
    """
    ids = (req.data or {}).get("creatorIds")
    ids = [str(i) for i in ids if i][:30] if isinstance(ids, list) else None
    return {"counts": stats.subscriber_counts(db(), ids)}


@https_fn.on_call()
def getKycMedia(req: https_fn.CallableRequest):
    """Admin only: short-lived links to an applicant's ID photos (they live in private/kyc/)."""
    uid = signed_in(req)
    require_admin(uid)
    user_id = str((req.data or {}).get("userId") or "")
    if not user_id:
        raise HttpsError(FunctionsErrorCode.INVALID_ARGUMENT, "userId required")
    return media.kyc_media(db(), user_id)


@https_fn.on_call(memory=options.MemoryOption.MB_512)
def publishPost(req: https_fn.CallableRequest):
    uid = signed_in(req)
    limit(f"post_{uid}", 30, HOUR_MS, "Posting limit reached — try again later")
    return media.publish_post(db(), uid, req.data or {})


@https_fn.on_call(memory=options.MemoryOption.MB_512)
def sendPPV(req: https_fn.CallableRequest):
    uid = signed_in(req)
    limit(f"ppv_{uid}", 60, HOUR_MS, "Too many messages — try again later")
    return media.send_ppv(db(), uid, req.data or {})


# ═════════════════════════════════════════════════════════════════════════════
# HTTP endpoints (the app: fetch(url, {headers: {Authorization: "Bearer <token>"}}))
# ═════════════════════════════════════════════════════════════════════════════
@https_fn.on_request(cors=CORS, secrets=[AGORA_APP_ID, AGORA_APP_CERTIFICATE])
def getAgoraToken(req: https_fn.Request) -> https_fn.Response:
    """Token to join a private call or a live (see unlukt/agora.py for the rules)."""
    if req.method != "POST":
        return json_response({"error": "Method not allowed"}, 405)
    try:
        uid = verify_bearer(req.headers)["uid"]
        body = req.get_json(silent=True) or {}
        role = agora.decide_role(db(), uid, body)
        token = agora.build_token(AGORA_APP_ID.value.strip(), AGORA_APP_CERTIFICATE.value.strip(), body["channelName"], role)
        log.info("Agora token: channel=%s user=%s role=%s", body["channelName"], uid, role)
        return json_response(token)
    except Unauthorized as e:
        return json_response({"error": str(e)}, 401)
    except agora.AccessError as e:
        return json_response({"error": e.message}, e.status)
    except Exception:  # noqa: BLE001
        log.exception("getAgoraToken error")
        return json_response({"error": "Could not connect — please try again"}, 500)


@https_fn.on_request(cors=CORS, secrets=[NOWPAYMENTS_API_KEY], memory=options.MemoryOption.MB_512)
def createPayment(req: https_fn.Request) -> https_fn.Response:
    """Start a crypto wallet top-up: returns the NowPayments invoice link."""
    if req.method != "POST":
        return json_response({"error": "Method not allowed"}, 405)
    try:
        user = verify_bearer(req.headers)
        body = req.get_json(silent=True) or {}
        amount = num(body.get("amount"))
        if not (1 <= amount <= 5000):
            return json_response({"error": "Top-up amount must be between $1 and $5,000"}, 400)
        if over_limit(db(), f"pay_{user['uid']}", 10, HOUR_MS):
            return json_response({"error": "Too many payment attempts — try again later"}, 429)
        out = payments.create_invoice(db(), api_key=NOWPAYMENTS_API_KEY.value, uid=user["uid"], email=user.get("email"),
                                      amount=amount, user_name=body.get("userName"),
                                      user_country=body.get("userCountry"), origin=req.headers.get("Origin"))
        return json_response(out)
    except Unauthorized as e:
        return json_response({"error": str(e)}, 401)
    except Exception:  # noqa: BLE001
        log.exception("createPayment error")
        return json_response({"error": "Could not start the payment — please try again"}, 500)


@https_fn.on_request(secrets=[NOWPAYMENTS_IPN_SECRET])
def nowpaymentsWebhook(req: https_fn.Request) -> https_fn.Response:
    """NowPayments tells us a payment's status.

    200 = "got it, done". If something breaks on OUR side we answer 500 instead, so NowPayments
    sends the message again a bit later — crediting only adds what's missing, so a retry can
    never credit twice.
    """
    if req.method != "POST":
        return https_fn.Response("Method Not Allowed", status=405)
    body = req.get_json(silent=True) or {}
    if not payments.signature_ok(body, req.headers.get("x-nowpayments-sig"), NOWPAYMENTS_IPN_SECRET.value):
        log.error("Invalid webhook signature")
        return https_fn.Response("Invalid signature", status=401)
    log.info("IPN verified payment_id=%s order_id=%s status=%s",
             body.get("payment_id"), body.get("order_id"), body.get("payment_status"))
    try:
        log.info("IPN result: %s", payments.handle_ipn(db(), body))
    except Exception:  # noqa: BLE001
        log.exception("Webhook error — asking NowPayments to retry")
        return https_fn.Response("Temporary error, please retry", status=500)
    return https_fn.Response("OK", status=200)


@https_fn.on_request(cors=CORS, secrets=[BUNNY_STORAGE_PASSWORD], memory=options.MemoryOption.GB_2,
                     timeout_sec=300, max_instances=10)
def uploadToBunny(req: https_fn.Request) -> https_fn.Response:
    """multipart/form-data with "file" (+ "folder") → stored on Bunny → {cdnUrl, ...}."""
    if req.method != "POST":
        return json_response({"error": "Method not allowed"}, 405)
    try:
        uid = verify_bearer(req.headers)["uid"]
        file = req.files.get("file")   # Flask parses the multipart form for us
        if file is None:
            raise ValueError("No file")
        content = file.read()
        ext = uploads.check_file(file.mimetype, len(content))
        if over_limit(db(), f"upload_{uid}", 120, HOUR_MS):
            return json_response({"error": "Upload limit reached — try again later"}, 429)
        folder = str(req.form.get("folder") or "")[:40]
        path = uploads.storage_path(uid, file.filename, folder, ext)
        result = uploads.put_to_bunny(path, content, file.mimetype, BUNNY_STORAGE_PASSWORD.value)
        if uploads.is_paid_video(file.mimetype, folder):
            # Burn "unlukt.com/@creator" in AFTER answering — the creator doesn't wait for it
            me = data(db().document(f"users/{uid}").get())
            watermark.queue_video(db(), path=path, creator_uid=uid, creator_name=me.get("username") or uid[:8])
        return json_response(result)
    except Unauthorized as e:
        return json_response({"error": str(e)}, 401)
    except uploads.UploadError as e:
        return json_response({"error": e.message}, e.status)
    except Exception:  # noqa: BLE001
        log.exception("uploadToBunny error")
        return json_response({"error": "Upload failed — please try again"}, 500)


@https_fn.on_request(cors=CORS, secrets=[RESEND_API_KEY])
def sendCustomVerification(req: https_fn.Request) -> https_fn.Response:
    if req.method != "POST":
        return json_response({"error": "Method not allowed"}, 405)
    try:
        user = verify_bearer(req.headers)
        if over_limit(db(), f"verify_{user['uid']}", 5, HOUR_MS):
            return json_response({"error": "Too many requests — check your inbox or try again later"}, 429)
        link = emails.site_action_link(auth.generate_email_verification_link(user["email"]), "verifyEmail")
        subject, body = emails.verification(link)
        if not emails.send(RESEND_API_KEY.value, to=user["email"], subject=subject, body_html=body):
            raise RuntimeError("email not sent")
        return json_response({"success": True})
    except Unauthorized as e:
        return json_response({"error": str(e)}, 401)
    except Exception:  # noqa: BLE001
        log.exception("sendCustomVerification error")
        return json_response({"error": "Could not send the email — try again shortly"}, 500)


@https_fn.on_request(cors=CORS, secrets=[RESEND_API_KEY])
def sendSocialWelcomeEmail(req: https_fn.Request) -> https_fn.Response:
    if req.method != "POST":
        return json_response({"error": "Method not allowed"}, 405)
    try:
        user = verify_bearer(req.headers)
        if not user.get("email"):  # only ever email the signed-in user's OWN address
            return json_response({"error": "No email on this account"}, 400)
        if over_limit(db(), f"welcome_{user['uid']}", 2, 24 * HOUR_MS):
            return json_response({"success": True})
        name = str((req.get_json(silent=True) or {}).get("displayName") or user.get("name") or "there")[:60]
        subject, body = emails.social_welcome(name)
        emails.send(RESEND_API_KEY.value, to=user["email"], subject=subject, body_html=body)
        return json_response({"success": True})
    except Unauthorized as e:
        return json_response({"error": str(e)}, 401)
    except Exception:  # noqa: BLE001
        log.exception("sendSocialWelcomeEmail error")
        return json_response({"error": "Could not send the email — try again shortly"}, 500)


@https_fn.on_request(cors=CORS, secrets=[RESEND_API_KEY])
def sendCustomPasswordReset(req: https_fn.Request) -> https_fn.Response:
    """Always answers "ok" — never reveals whether an email address has an account."""
    if req.method != "POST":
        return json_response({"error": "Method not allowed"}, 405)
    email = str((req.get_json(silent=True) or {}).get("email") or "").strip().lower()
    if not email or len(email) > 254 or "@" not in email or "." not in email.split("@")[-1]:
        return json_response({"error": "Missing email"}, 400)
    try:
        # The LAST X-Forwarded-For hop is added by Google's front end; earlier ones are client-supplied
        ip = (req.headers.get("X-Forwarded-For") or req.remote_addr or "").split(",")[-1].strip()
        # Stop email-bombing: 3 per address and 20 per IP per hour
        if over_limit(db(), f"reset_{email}", 3, HOUR_MS) or over_limit(db(), f"resetip_{ip}", 20, HOUR_MS):
            return json_response({"success": True})
        link = emails.site_action_link(auth.generate_password_reset_link(email), "resetPassword")
        subject, body = emails.password_reset(link)
        emails.send(RESEND_API_KEY.value, to=email, subject=subject, body_html=body)
    except Exception:  # noqa: BLE001 — unknown address etc.: still "ok"
        log.info("password reset not sent for an address")
    return json_response({"success": True})


@https_fn.on_request()
def createBunnyUpload(req: https_fn.Request) -> https_fn.Response:
    """Removed long ago (it leaked the storage password). Kept so old app versions get a clear answer."""
    return json_response({"error": "Gone — use uploadToBunny"}, 410)


@https_fn.on_request()
def requestCoHostStage(req: https_fn.Request) -> https_fn.Response:
    """Removed: live guest requests are paid through `spend` (server price)."""
    return json_response({"error": "Gone"}, 410)


@https_fn.on_request()
def resolveCoHostRequest(req: https_fn.Request) -> https_fn.Response:
    """Removed: live guest requests are paid through `spend` (server price)."""
    return json_response({"error": "Gone"}, 410)


# ═════════════════════════════════════════════════════════════════════════════
# Firestore triggers (no user waiting — errors are only logged)
# ═════════════════════════════════════════════════════════════════════════════
# The database lives in europe-west1 (Belgium). A trigger running in us-central1 (Iowa) gets every
# event shipped across the Atlantic and back, and each read/write it does crosses again: that was
# the delay (e.g. a paid video taking long to get its watermark). Triggers run next to the database.
DB_REGION = "europe-west1"

@firestore_fn.on_document_created(region=DB_REGION, document="user_profiles/{uid}",
                                  memory=options.MemoryOption.MB_256, secrets=[RESEND_API_KEY])
def onUserCreatedWelcome(event: firestore_fn.Event[firestore_fn.DocumentSnapshot | None]) -> None:
    profile = data(event.data)
    if profile.get("email"):
        subject, body = emails.welcome(profile.get("displayName") or "there")
        emails.send(RESEND_API_KEY.value, to=profile["email"], subject=subject, body_html=body)


@firestore_fn.on_document_updated(region=DB_REGION, document="users/{userId}", secrets=[RESEND_API_KEY])
def onUserUpdated(event: firestore_fn.Event[firestore_fn.Change[firestore_fn.DocumentSnapshot]]) -> None:
    """KYC status changed → email the admin / the creator; approved → maybe a founding Ambassador.

    (The Node backend had three separate triggers for this — onKYCSubmitted, onKYCDecision and
    onCreatorApproved — each woken up by EVERY user update. One trigger does the same work.)
    """
    before, after = data(event.data.before), data(event.data.after)
    status = after.get("kycStatus")
    if before.get("kycStatus") == status:
        return
    uid = event.params["userId"]
    after["email"] = email_of(db(), uid, after.get("email") or "")
    if status == "pending":
        subject, body = emails.kyc_submitted(after)
        emails.send(RESEND_API_KEY.value, to=emails.ADMIN_EMAIL, subject=subject, body_html=body)
    elif status in ("approved", "rejected"):
        if after["email"]:
            subject, body = emails.kyc_decision(after, approved=status == "approved")
            emails.send(RESEND_API_KEY.value, to=after["email"], subject=subject, body_html=body)
        if status == "approved":
            log.info("Ambassador check for %s: %s", uid, ambassador.grant_founding_ambassador(db(), uid))


@firestore_fn.on_document_created(region=DB_REGION, document="withdrawals/{wId}", secrets=[RESEND_API_KEY])
def onWithdrawalRequested(event: firestore_fn.Event[firestore_fn.DocumentSnapshot | None]) -> None:
    w = data(event.data)
    if not w:
        return
    email, name = w.get("email") or "", w.get("displayName") or "Unknown"
    if w.get("userId"):
        u = data(db().document(f"users/{w['userId']}").get())
        if u:
            email = email_of(db(), w["userId"], u.get("email") or email) or email
            name = u.get("displayName") or name
    subject, body = emails.withdrawal_requested(w, name, email)
    emails.send(RESEND_API_KEY.value, to=emails.ADMIN_EMAIL, subject=subject, body_html=body)


@firestore_fn.on_document_created(region=DB_REGION, document="payouts/{pId}", secrets=[RESEND_API_KEY])
def onPayoutRequested(event: firestore_fn.Event[firestore_fn.DocumentSnapshot | None]) -> None:
    p = data(event.data)
    if not p:
        return
    u = data(db().document(f"users/{p.get('creatorId')}").get())
    subject, body = emails.payout_requested(p, u, email_of(db(), p.get("creatorId"), u.get("email") or ""))
    emails.send(RESEND_API_KEY.value, to=emails.ADMIN_EMAIL, subject=subject, body_html=body)


@firestore_fn.on_document_updated(region=DB_REGION, document="withdrawals/{wId}", secrets=[RESEND_API_KEY])
def onWithdrawalDecision(event: firestore_fn.Event[firestore_fn.Change[firestore_fn.DocumentSnapshot]]) -> None:
    before, after = data(event.data.before), data(event.data.after)
    if before.get("status") == after.get("status") or after.get("status") not in ("approved", "completed", "rejected"):
        return
    to, name = after.get("email") or "", after.get("displayName") or "there"
    if after.get("userId") and not to:
        u = data(db().document(f"users/{after['userId']}").get())
        if u:
            to = email_of(db(), after["userId"], u.get("email") or "")
            name = u.get("displayName") or name
    if to:
        subject, body = emails.withdrawal_decision(after, name, approved=after["status"] in ("approved", "completed"))
        emails.send(RESEND_API_KEY.value, to=to, subject=subject, body_html=body)


@firestore_fn.on_document_written(region=DB_REGION, document="posts/{postId}", memory=options.MemoryOption.MB_512)
def protectPostMedia(event: firestore_fn.Event[firestore_fn.Change[firestore_fn.DocumentSnapshot | None]]) -> None:
    before = data(event.data.before) if event.data.before and event.data.before.exists else None
    after = data(event.data.after) if event.data.after and event.data.after.exists else None
    # Keep users/{uid}.postCount current (Discover never downloads every post just to count them)
    counted = lambda p: bool(p) and not p.get("archived")  # noqa: E731
    delta = int(counted(after)) - int(counted(before))
    owner = (after or before or {}).get("userId")
    if delta and owner:
        try:
            db().document(f"users/{owner}").set({"postCount": INCREMENT(delta)}, merge=True)
        except Exception as e:  # noqa: BLE001
            log.warning("postCount update failed: %s", e)
    media.protect_post(db(), event.params["postId"], after)


@firestore_fn.on_document_created(region=DB_REGION, document="conversations/{conversationId}/messages/{messageId}",
                                  memory=options.MemoryOption.MB_512)
def protectMessageMedia(event: firestore_fn.Event[firestore_fn.DocumentSnapshot | None]) -> None:
    media.protect_message(db(), event.params["conversationId"], event.params["messageId"], data(event.data))


@firestore_fn.on_document_created(region=DB_REGION, document="video_jobs/{jobId}", secrets=[BUNNY_STORAGE_PASSWORD],
                                  memory=options.MemoryOption.GB_4, cpu=2, timeout_sec=540)
def stampPaidVideo(event: firestore_fn.Event[firestore_fn.DocumentSnapshot | None]) -> None:
    """Background: burn "unlukt.com/@creator" into a paid video (queued by uploadToBunny)."""
    job = data(event.data)
    if job.get("status") == "queued":
        log.info("video stamp %s: %s", event.params["jobId"], watermark.run_video_job(db(), event.params["jobId"], job))


@firestore_fn.on_document_updated(region=DB_REGION, document="subscriptions/{subId}")
def onSubscriptionChange(event: firestore_fn.Event[firestore_fn.Change[firestore_fn.DocumentSnapshot]]) -> None:
    """An active subscription stopped (cancelled / expired / refunded) → one subscriber fewer.
    (subscribe() adds the 1 back when it becomes active again.)"""
    before, after = data(event.data.before), data(event.data.after)
    if before.get("status") == "active" and after.get("status") != "active" and after.get("creatorId"):
        db().document(f"users/{after['creatorId']}").set({"subscribersCount": INCREMENT(-1)}, merge=True)


# ═════════════════════════════════════════════════════════════════════════════
# Scheduled jobs
# ═════════════════════════════════════════════════════════════════════════════
@scheduler_fn.on_schedule(schedule="every 6 hours", secrets=[RESEND_API_KEY])
def subscriptionExpiryReminder(event: scheduler_fn.ScheduledEvent) -> None:
    jobs.subscription_expiry_reminder(db(), RESEND_API_KEY.value)


@scheduler_fn.on_schedule(schedule="every 15 minutes", timeout_sec=300)
def refundNoShowCalls(event: scheduler_fn.ScheduledEvent) -> None:
    jobs.refund_no_show_calls(db())


@scheduler_fn.on_schedule(schedule="every 1 minutes", memory=options.MemoryOption.MB_256)
def sendCallReminders(event: scheduler_fn.ScheduledEvent) -> None:
    jobs.send_call_reminders(db())


# ═════════════════════════════════════════════════════════════════════════════
# Side-by-side testing
# ═════════════════════════════════════════════════════════════════════════════
# While the Node backend is still live, two functions can't share a name. So until cutover:
#   * callables and HTTP endpoints are published as py_<name> (py_spend, py_getAgoraToken…),
#     and the React app uses them only when built with VITE_BACKEND=python;
#   * triggers and schedules are NOT published — the Node ones keep running, otherwise every
#     email would be sent twice and every no-show refunded by two sweeps.
# At cutover set PY_CUTOVER=true in functions-py/.env: real names, triggers on (see CUTOVER.md).
CUTOVER = os.environ.get("PY_CUTOVER") == "true"
PREFIX = "" if CUTOVER else "py_"

for _name, _fn in list(globals().items()):
    _endpoint = getattr(_fn, "__firebase_endpoint__", None)
    if _endpoint is None:
        continue
    del globals()[_name]
    if (_endpoint.eventTrigger or _endpoint.scheduleTrigger) and not CUTOVER:
        continue
    _fn.__firebase_endpoint__ = dataclasses.replace(_endpoint, entryPoint=PREFIX + _name)
    globals()[PREFIX + _name] = _fn
