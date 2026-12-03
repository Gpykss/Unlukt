"""Crypto wallet top-ups through NowPayments.

Flow:
  1. createPayment (app → us): we ask NowPayments for an invoice and save crypto_payments/{id}.
  2. The fan pays on NowPayments' page.
  3. nowpaymentsWebhook (NowPayments → us): NowPayments POSTs the payment status. We check its
     signature (only NowPayments knows the IPN secret), then credit the wallet once it is
     "finished"/"confirmed". NowPayments may send the same message several times — crediting is
     idempotent (ledger.credit_topup).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math

import requests
from google.cloud.firestore import FieldFilter

from . import ledger
from .common import SERVER_TIMESTAMP, data, now_ms, num, round2, to_minor, ts

log = logging.getLogger(__name__)

NOWPAYMENTS_INVOICE_URL = "https://api.nowpayments.io/v1/invoice"
VAT_RATE = 0.015  # 1.5% added on top of the top-up amount

STATUS_MAP = {
    "waiting": "pending_payment", "confirming": "confirming", "confirmed": "confirmed",
    "finished": "completed", "partially_paid": "partially_paid", "failed": "failed",
    "refunded": "refunded", "expired": "expired",
}


# ── 1. Create the invoice ────────────────────────────────────────────────────
def create_invoice(db, *, api_key: str, uid: str, email: str | None, amount: float, user_name, user_country,
                   origin: str | None) -> dict:
    """Ask NowPayments for an invoice and record the pending payment. Crypto is ONLY for wallet
    top-ups; purchases are paid from the wallet (so a $1 invoice can't unlock anything)."""
    reference = f"CRYPTO_{now_ms()}_{uid[:8]}"
    base_amount = round2(amount)
    total = float(f"{base_amount * (1 + VAT_RATE):.2f}")
    vat = float(f"{total - base_amount:.2f}")
    site = origin or "https://unlukt.com"

    res = requests.post(NOWPAYMENTS_INVOICE_URL, timeout=30, headers={"x-api-key": api_key}, json={
        "price_amount": total, "price_currency": "usd", "order_id": reference,
        "order_description": f"topup - {user_name}",
        "success_url": f"{site}/payment-success?ref={reference}", "cancel_url": f"{site}/wallet",
    })
    if not res.ok:
        try:
            msg = res.json().get("message")
        except ValueError:
            msg = None
        raise RuntimeError(msg or "Payment creation failed")
    invoice = res.json()

    _, doc_ref = db.collection("crypto_payments").add({
        "reference": reference, "nowPaymentsId": invoice.get("id"), "userId": uid, "userEmail": email,
        "userName": user_name, "contentId": None, "contentType": "topup", "creatorId": None, "amount": total,
        "baseAmount": base_amount, "vatAmount": vat, "vatPercentage": VAT_RATE * 100, "currency": "USD",
        "cryptoCurrency": "Multi-coin", "network": "Dashboard Selection", "paymentMethod": "nowpayments",
        "status": "pending_payment", "userCountry": user_country or "Unknown",
        "nowPaymentsUrl": invoice.get("invoice_url"),
        "nowPaymentsStatus": invoice.get("payment_status") or "waiting",
        "createdAt": SERVER_TIMESTAMP, "expiresAt": ts(now_ms() + 60 * 60 * 1000),
        "metadata": {"platform": "unlukt", "source": "web", "hasVAT": vat > 0},
    })
    return {"success": True, "paymentId": doc_ref.id, "reference": reference,
            "paymentUrl": invoice.get("invoice_url"), "amount": total}


# ── 2. Verify the webhook ────────────────────────────────────────────────────
def _js_number(v: float) -> str:
    """A float written the way JavaScript writes it (10.0 → "10", 5e-05 → "0.00005", 1e-07 → "1e-7")."""
    if not math.isfinite(v):
        return "null"
    if v.is_integer() and abs(v) < 1e21:
        return str(int(v))
    text = repr(v)                      # Python's shortest exact digits, e.g. "1.5e-05"
    if "e" not in text:
        return text
    mantissa, exp = text.split("e")
    exp = int(exp)
    if not -7 < exp < 21:               # JavaScript keeps exponent form only outside 1e-6 … 1e21
        return f"{mantissa}e{'+' if exp > 0 else '-'}{abs(exp)}"
    sign = "-" if mantissa.startswith("-") else ""
    whole, _, frac = mantissa.lstrip("-").partition(".")
    digits, point = whole + frac, len(whole) + exp
    if point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    if point >= len(digits):
        return sign + digits + "0" * (point - len(digits))
    return f"{sign}{digits[:point]}.{digits[point:]}"


def _js_json(value) -> str:
    """JSON exactly as JavaScript's JSON.stringify writes it — NowPayments signs that text, so
    Python's json.dumps (spaces, "10.0", "5e-05") would give a different signature."""
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, float):
        return _js_number(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(_js_json(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(f"{_js_json(str(k))}:{_js_json(v)}" for k, v in value.items()) + "}"
    return json.dumps(str(value), ensure_ascii=False)


def signature_ok(body: dict, signature: str | None, ipn_secret: str) -> bool:
    """NowPayments signs HMAC-SHA512(secret, JSON of the body with its top-level keys sorted)."""
    sorted_body = {k: body[k] for k in sorted(body)}
    expected = hmac.new(ipn_secret.encode(), _js_json(sorted_body).encode(), hashlib.sha512).hexdigest()
    # compare_digest takes the same time whatever the input — no timing hints for attackers
    return hmac.compare_digest(expected, str(signature or ""))


# ── 3. Act on the webhook ────────────────────────────────────────────────────
def handle_ipn(db, body: dict) -> str:
    """Update the payment from a VERIFIED NowPayments message. Returns a short note for the log."""
    order_id = body.get("order_id")
    if not order_id:
        return "no order_id"
    found = db.collection("crypto_payments").where(filter=FieldFilter("reference", "==", order_id)).limit(1).get()
    if not found:
        return f"no payment for {order_id}"
    doc = found[0]
    payment = data(doc)
    status = body.get("payment_status")
    update = {
        "nowPaymentsStatus": status, "nowPaymentsPaymentId": str(body.get("payment_id") or ""),
        "payAddress": body.get("pay_address"), "payAmount": body.get("pay_amount") or 0,
        "actuallypaid": body.get("actually_paid") or 0, "payCurrency": body.get("pay_currency"),
        "txHash": body.get("payin_hash"), "payerEmail": body.get("payer_email"),
        "nowPaymentsUpdatedAt": body.get("updated_at"), "updatedAt": SERVER_TIMESTAMP, "ipnPayload": body,
    }
    if status in ("finished", "confirmed"):
        # No "already processed → stop" here any more: a later message may report MORE money
        # (overpaid, or the rest of a partial payment). Crediting only adds what's missing.
        process_payment(db, payment, doc.id, paid_usd(body))
        update["status"] = "completed"
    elif status == "partially_paid" and payment.get("contentType") == "topup":
        # They sent less than the invoice: credit what really arrived instead of nothing
        process_payment(db, payment, doc.id, paid_usd(body))
        update["status"] = "partially_paid"
    else:
        update["status"] = STATUS_MAP.get(status, status)
    credited_states = ("completed", "partially_paid")
    if payment.get("status") in credited_states and update["status"] not in credited_states:
        update["status"] = payment["status"]  # a late "expired"/"waiting" message never undoes money already credited
    doc.reference.update(update)
    return f"status {update['status']}"


def paid_usd(body: dict) -> float:
    """How many dollars REALLY arrived, from the signed message.

    price_amount   invoice price in USD (e.g. 10.15)
    pay_amount     crypto they were asked to send for it (e.g. 10.15 USDT)
    actually_paid  crypto that actually arrived (e.g. 12.00 USDT)
    → dollars paid = price_amount × actually_paid ÷ pay_amount   (12.00 USDT → $12.00)
    If the crypto amounts are missing, fall back to the invoice price.
    """
    price, expected, actual = num(body.get("price_amount")), num(body.get("pay_amount")), num(body.get("actually_paid"))
    if price > 0 and expected > 0 and actual > 0:
        return price * actual / expected
    return price


def process_payment(db, payment: dict, payment_id: str, signed_price_usd) -> None:
    """Credit a payment. The amount is what the SIGNED message says really arrived (incl. 1.5% VAT,
    taken off here) — never the payment document, which the buyer's browser could have edited."""
    signed = num(signed_price_usd)
    final_amount = round2(signed / (1 + VAT_RATE)) if signed > 0 else (payment.get("baseAmount") or payment.get("amount"))
    content_type = payment.get("contentType")
    user_id, creator_id = payment.get("userId"), payment.get("creatorId")

    # Older payment documents could be for content; new ones are always "topup"
    if content_type == "subscription":
        db.document(f"subscriptions/{user_id}_{creator_id}").set({
            "userId": user_id, "creatorId": creator_id, "paymentId": payment_id, "amount": final_amount,
            "tier": payment.get("tier") or "supporter", "paymentType": "crypto", "status": "active",
            "startedAt": SERVER_TIMESTAMP, "expiresAt": ts(now_ms() + 30 * 86_400_000), "updatedAt": SERVER_TIMESTAMP,
        }, merge=True)
    elif content_type == "unlock":
        db.collection("unlocked_content").add({
            "userId": user_id, "contentId": payment.get("contentId"), "creatorId": creator_id, "paymentId": payment_id,
            "amount": final_amount, "paymentType": "crypto", "unlockedAt": SERVER_TIMESTAMP,
        })
    elif content_type == "topup":
        received_minor = to_minor(final_amount or 0)
        if received_minor > 0:
            res = ledger.credit_topup(db, provider_payment_id=str(payment_id or f"topup_{now_ms()}"),
                                      fan_uid=user_id, received_minor=received_minor)
            if not res["credited"]:
                return  # nothing new arrived — no history row, no second notification
            added = res["addedMinor"] / 100
            bal = data(db.document(f"user_balances/{user_id}").get()).get("balance") or added
            db.collection("transactions").add({
                "userId": user_id, "amount": added, "type": "topup", "description": "Wallet top-up (Crypto)",
                "paymentId": payment_id, "balanceAfter": bal, "createdAt": SERVER_TIMESTAMP,
            })
    elif content_type == "tip":
        db.collection("tips").add({"fromUserId": user_id, "toCreatorId": creator_id, "paymentId": payment_id,
                                   "amount": final_amount, "paymentType": "crypto", "createdAt": SERVER_TIMESTAMP})

    # Same split as everywhere else; idempotent per payment
    if creator_id and content_type != "topup":
        ledger.credit_direct_sale(db, payment_id=payment_id, creator_id=creator_id, fan_uid=user_id,
                                  gross_minor=to_minor(final_amount), source=content_type)
    db.collection("notifications").add({
        "userId": user_id, "type": "payment_verified", "message": "Your payment has been confirmed!",
        "paymentId": payment_id, "read": False, "createdAt": SERVER_TIMESTAMP,
    })
