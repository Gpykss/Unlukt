"""Founding Ambassadors: the first 50 creators whose application (KYC) is approved keep 90%.

The count lives in counters/founding_ambassadors, which only the server can write.
The 90/10 split itself is applied in ledger.resolve_split (users/{id}.isAmbassador == True).
"""

from __future__ import annotations

from .common import SERVER_TIMESTAMP, data, run_transaction, tx_get

FOUNDING_AMBASSADOR_LIMIT = 50
COUNTER_PATH = "counters/founding_ambassadors"


def grant_founding_ambassador(db, uid: str) -> dict:
    """Give an approved creator one of the 50 places, if any are left.

    Safe to call more than once for the same person: a place is only ever taken once.
    Returns {"granted": True, "number": n} or {"granted": False, "reason": ...}.
    """
    user_ref = db.document(f"users/{uid}")
    counter_ref = db.document(COUNTER_PATH)

    def work(tx):
        user = tx_get(tx, user_ref)
        counter = tx_get(tx, counter_ref)
        if not user.exists:
            return {"granted": False, "reason": "no-user"}
        u = data(user)
        if u.get("kycStatus") != "approved":
            return {"granted": False, "reason": "not-approved"}
        # Already an Ambassador, or had a place before (an admin may have removed it on purpose)
        if u.get("isAmbassador") is True or u.get("role") == "ambassador" or u.get("ambassadorNumber"):
            return {"granted": False, "reason": "already"}
        count = int(data(counter).get("count") or 0)
        if count >= FOUNDING_AMBASSADOR_LIMIT:
            return {"granted": False, "reason": "full"}
        number = count + 1
        tx.set(counter_ref, {"count": number, "limit": FOUNDING_AMBASSADOR_LIMIT, "updatedAt": SERVER_TIMESTAMP},
               merge=True)
        tx.update(user_ref, {"isAmbassador": True, "ambassadorNumber": number, "ambassadorSince": SERVER_TIMESTAMP})
        return {"granted": True, "number": number}

    return run_transaction(db, work)
