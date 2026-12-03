"""Server-side prices.

The app shows a price, but the SERVER decides what is charged — a modified browser can't pick
its own price. These functions repeat the app's maths exactly, so both show the same number.
No database access here: callers read the documents and pass them in (easy to test).
"""

from __future__ import annotations

import math

from .common import first_set, num, now_ms, round2, to_millis

MINIMUM_VIDEO_PRICE = 5   # dollars per 30 minutes
MINIMUM_VOICE_PRICE = 3
CALL_DURATIONS = [15, 30, 60, 90]  # minutes

DEFAULT_TIERS = {
    "supporter": {"price": 9.99},
    "vip": {"price": 19.99},
    "superfan": {"price": 49.99},
}
SUB_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}

# Subscribers get money off 1-on-1 calls
CALL_DISCOUNT = {"supporter": 0, "vip": 0.1, "superfan": 0.2}


def active_tier(sub: dict | None, now: int | None = None) -> str | None:
    """The fan's tier from their subscription document, or None if it isn't running.

    "cancelled" means "won't renew" — it is paid until expiresAt, so it still counts until then.
    """
    now = now if now is not None else now_ms()
    if not sub or sub.get("status") not in ("active", "cancelled"):
        return None
    exp = to_millis(sub.get("expiresAt"))
    if exp and exp < now:
        return None
    return sub.get("tier") or "supporter"


def call_price(*, type: str, duration: int, creator_user: dict | None = None,
               availability: dict | None = None, tier: str | None = None) -> float:
    """Price of a 1-on-1 call: the creator's price per 30 minutes × length, minus tier discount."""
    creator_user = creator_user or {}
    availability = availability or {}
    is_voice = type == "voice"
    minimum = MINIMUM_VOICE_PRICE if is_voice else MINIMUM_VIDEO_PRICE
    key = "voiceCallPrice" if is_voice else "videoCallPrice"
    chosen = num(first_set(availability.get(key), creator_user.get(key)))
    base = max(minimum, chosen if chosen and not math.isnan(chosen) else minimum)
    original = round2(base * duration / 30)
    discount = CALL_DISCOUNT.get(tier, 0) if tier else 0
    return round2(original * (1 - discount)) if discount > 0 else original


def active_discount(discounts: dict | None, *, is_first: bool = True) -> dict | None:
    """The creator's discount that applies right now (same priority as the subscribe screen)."""
    if not isinstance(discounts, dict):
        return None
    as_dict = lambda v: v if isinstance(v, dict) else {}  # noqa: E731 — ignore malformed entries
    limited = as_dict(discounts.get("limited_time"))
    first = as_dict(discounts.get("first_month"))
    bundle = as_dict(discounts.get("bundle"))
    if limited.get("active"):
        return limited
    if is_first and first.get("active"):  # "first month" deals are for new subscribers only
        return first
    if bundle.get("active"):
        return bundle
    return None


def price_for_duration(monthly_price, duration: str, discount: dict | None, creator_prices: dict | None) -> float:
    """Price for daily / weekly / monthly, after any discount. Never below $0.50."""
    if creator_prices:
        if duration == "daily" and creator_prices.get("daily") is not None:
            base = num(creator_prices["daily"])
        elif duration == "weekly" and creator_prices.get("weekly") is not None:
            base = num(creator_prices["weekly"])
        else:
            base = num(first_set(creator_prices.get("monthly"), monthly_price))
    else:
        base = num(monthly_price) * {"daily": 0.1, "weekly": 0.35, "monthly": 1}.get(duration, 1)

    if discount and discount.get("active"):
        expiry = to_millis(discount.get("expiresAt"))
        if now_ms() < (expiry if expiry is not None else math.inf):
            if (discount.get("type") == "bundle" and discount.get("bundlePrice")
                    and discount.get("bundleMonths") and duration == "monthly"):
                return max(0.5, round2(num(discount["bundlePrice"]) / num(discount["bundleMonths"])))
            direct = {"monthly": discount.get("priceMonthly"), "weekly": discount.get("priceWeekly"),
                      "daily": discount.get("priceDaily")}.get(duration)
            if direct is not None and num(direct) > 0:
                return max(0.5, round2(direct))
            if discount.get("percent"):
                return max(0.5, round2(base * (1 - num(discount["percent"]) / 100)))
    return max(0.5, round2(base))


def subscription_price(*, tier: str, duration: str, tiers_doc: dict | None, creator_user: dict | None = None,
                       discounts: dict | None = None, is_first: bool = True) -> float:
    """Subscription price for a tier + duration, from the creator's own settings.

    Raises ValueError for a plan the creator doesn't sell (the caller turns it into an app error).
    """
    creator_user = creator_user or {}
    if tier not in ("supporter", "vip", "superfan"):
        raise ValueError("Unknown tier")
    if duration not in SUB_DAYS:
        raise ValueError("Unknown duration")
    if tier != "supporter" and duration != "monthly":
        raise ValueError("This tier is monthly only")  # VIP and Superfan are monthly memberships
    custom = (tiers_doc or {}).get(tier)
    t = {**DEFAULT_TIERS[tier], **(custom if isinstance(custom, dict) else {})}
    monthly = num(t.get("price") or DEFAULT_TIERS[tier]["price"])
    creator_prices = {
        "monthly": monthly,
        "weekly": creator_user.get("subscriptionPriceWeekly"),
        "daily": creator_user.get("subscriptionPriceDaily"),
    }
    if duration != "monthly" and not (num(creator_prices[duration]) > 0):
        raise ValueError("This creator doesn't offer that duration")
    return price_for_duration(monthly, duration, active_discount(discounts, is_first=is_first), creator_prices)


def live_settings(s: dict | None = None) -> dict:
    """A creator's live settings with defaults filled in and numbers cleaned up."""
    defaults = {
        "entryFree": True, "entryPrice": 10, "guestEnabled": True, "guestPrice": 0, "maxGuests": 1,
        "questionsEnabled": True, "questionPrice": 0, "requestsEnabled": True,
        "requestMenu": [{"label": "Shoutout", "price": 5}, {"label": "Song request", "price": 10}],
        "allowCustomRequest": True, "customRequestMin": 5,
    }
    m = {**defaults, **(s if isinstance(s, dict) else {})}

    def whole(v, minimum, fallback):
        """A whole number ≥ minimum, else the fallback (Math.floor(Number(v)) in the app)."""
        x = num(v)
        if math.isnan(x) or math.isinf(x):
            return fallback
        x = math.floor(x)
        return x if x >= minimum else fallback

    menu = []
    for item in (m["requestMenu"] if isinstance(m.get("requestMenu"), list) else []):
        item = item if isinstance(item, dict) else {}
        label = str(item.get("label") or "").strip()[:40]
        if label:
            menu.append({"label": label, "price": whole(item.get("price"), 1, 1)})
    return {
        **m,
        "entryPrice": whole(m.get("entryPrice"), 1, 10),
        "guestPrice": whole(m.get("guestPrice"), 0, 0),
        "maxGuests": min(4, whole(m.get("maxGuests"), 1, 1)),
        "questionPrice": whole(m.get("questionPrice"), 0, 0),
        "customRequestMin": whole(m.get("customRequestMin"), 1, 5),
        "requestMenu": menu[:8],
    }
