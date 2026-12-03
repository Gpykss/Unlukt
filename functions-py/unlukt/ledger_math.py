"""Pure money maths. No database, no network — easy to test and easy to explain.

All amounts are integer *minor units* (cents): $12.34 is 1234. Floats are never used for money
inside the ledger, because 0.1 + 0.2 != 0.3 in floating point.

Revenue split for one sale (the business model):
    Ambassador creator               → 90% creator | 10% platform
    Normal creator, referred (1 yr)  → 80% creator |  5% referring ambassador | 15% platform
    Normal creator                   → 80% creator | 20% platform
"""

from __future__ import annotations

STANDARD_FEE_BPS = 2000     # basis points: 2000 bps = 20% platform fee (creator keeps 80%)
AMBASSADOR_FEE_BPS = 1000   # 10% fee (creator keeps 90%)
REFERRAL_BPS = 500          # 5% of the sale to the referring ambassador, paid out of the 20%
REFERRAL_WINDOW_MS = 365 * 24 * 60 * 60 * 1000  # referral pays for 1 year after the creator signs up


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def split_fee(gross_minor: int, fee_bps: int) -> dict:
    """Split `gross_minor` into the platform fee and what the creator gets.

    The fee is rounded DOWN and the creator gets the rest, so fee + net == gross always
    (no cent is ever lost or created).
    """
    if not _is_int(gross_minor) or gross_minor <= 0:
        raise ValueError(f"Invalid gross amount: {gross_minor}")
    if not _is_int(fee_bps) or fee_bps < 0 or fee_bps > 10000:
        raise ValueError(f"Invalid feeBps: {fee_bps}")
    platform_fee = gross_minor * fee_bps // 10000
    return {"platformFee": platform_fee, "creatorNet": gross_minor - platform_fee}


def split_with_referral(gross_minor: int, *, is_ambassador: bool = False, referrer_id: str | None = None) -> dict:
    """The full split for one sale, including the 5% referral when there is one.

    Returns {feeBps, creatorNet, referralFee, platformFee, referrerId};
    platformFee + referralFee + creatorNet == gross.
    """
    fee_bps = AMBASSADOR_FEE_BPS if is_ambassador else STANDARD_FEE_BPS
    s = split_fee(gross_minor, fee_bps)
    total_fee, creator_net = s["platformFee"], s["creatorNet"]
    referral_fee = 0
    if not is_ambassador and referrer_id:
        referral_fee = min(total_fee, gross_minor * REFERRAL_BPS // 10000)
    return {
        "feeBps": fee_bps,
        "creatorNet": creator_net,
        "referralFee": referral_fee,
        "platformFee": total_fee - referral_fee,
        "referrerId": referrer_id if referral_fee > 0 else None,
    }


def assert_balanced(lines: list[dict]) -> None:
    """Double-entry check: every ledger transaction's lines must add up to exactly zero.

    Example — a $10 tip to a normal creator:
        fan:abc               -1000   (money leaves the fan)
        creator:xyz:available  +800   (creator earns 80%)
        platform:revenue       +200   (platform keeps 20%)
        sum                       0   ✓
    If this ever fails, the code has a bug, and the transaction is cancelled before writing.
    """
    if not isinstance(lines, list) or not lines:
        raise ValueError("Ledger transaction must have at least one line")
    total = 0
    for line in lines:
        if not _is_int(line["deltaMinor"]):
            raise ValueError(f"Non-integer ledger amount on {line['account']}")
        total += line["deltaMinor"]
    if total != 0:
        raise ValueError(f"Unbalanced ledger transaction: sum is {total}")


# Deterministic IDs: the same action always gets the same ID, so a retry or double tap
# finds the existing record instead of charging again (idempotency).
def unlock_tx_id(message_id: str, fan_uid: str) -> str:
    return f"unlock_{message_id}_{fan_uid}"


def unlock_post_tx_id(post_id: str, fan_uid: str) -> str:
    return f"unlock_post_{post_id}_{fan_uid}"


def topup_tx_id(provider_payment_id: str) -> str:
    return f"topup_{provider_payment_id}"


def payout_tx_id(payout_id: str) -> str:
    return f"payout_{payout_id}"
