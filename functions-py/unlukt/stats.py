"""Public numbers worked out on the server, so the app never has to download private documents.

Subscriber counts used to be counted in the browser by downloading every subscription document —
which meant any logged-in user could see who subscribes to whom. Now the server counts and only
the NUMBERS go out.
"""

from __future__ import annotations

import time

from google.cloud.firestore import FieldFilter

from .common import now_ms, to_millis

CACHE_SECONDS = 300
_cache: dict = {"at": 0.0, "counts": {}}  # kept between requests while the server instance is warm


def _is_running(sub: dict, now: int) -> bool:
    exp = to_millis(sub.get("expiresAt"))
    return not exp or exp > now


def _pick(query, *fields):
    return query.select(list(fields)) if hasattr(query, "select") else query


def subscriber_counts(db, creator_ids: list[str] | None = None) -> dict:
    """{creatorId: number of active, not-yet-expired subscribers}.

    With creator_ids (a profile page): counts just those creators, fresh.
    Without (popular-creator lists): counts everyone, cached for 5 minutes.
    """
    now = now_ms()
    if creator_ids:
        counts = {}
        for cid in creator_ids[:30]:
            q = (db.collection("subscriptions")
                 .where(filter=FieldFilter("creatorId", "==", cid))
                 .where(filter=FieldFilter("status", "==", "active")))
            counts[cid] = sum(1 for s in _pick(q, "expiresAt").stream() if _is_running(s.to_dict() or {}, now))
        return counts

    if time.time() - _cache["at"] < CACHE_SECONDS:
        return _cache["counts"]
    counts: dict[str, int] = {}
    q = db.collection("subscriptions").where(filter=FieldFilter("status", "==", "active"))
    for s in _pick(q, "creatorId", "expiresAt").stream():
        d = s.to_dict() or {}
        if d.get("creatorId") and _is_running(d, now):
            counts[d["creatorId"]] = counts.get(d["creatorId"], 0) + 1
    _cache.update(at=time.time(), counts=counts)
    return counts
