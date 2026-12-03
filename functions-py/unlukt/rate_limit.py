"""A simple rate limit stored in Firestore: at most `max_hits` per `window_ms` for one key.

Each key (e.g. "spend_<uid>") is a document holding the times of its recent hits. A transaction
reads the list, drops hits older than the window, and adds this one — unless the list is full.
"""

from __future__ import annotations

import re

from .common import data, now_ms, run_transaction, tx_get


def over_limit(db, key: str, max_hits: int, window_ms: int) -> bool:
    """True when the caller has already used up their `max_hits` in this window."""
    ref = db.collection("_rate_limits").document(re.sub(r"[^\w@.-]", "_", key, flags=re.ASCII)[:200])

    def work(tx):
        now = now_ms()
        hits = [t for t in (data(tx_get(tx, ref)).get("hits") or []) if now - t < window_ms]
        if len(hits) >= max_hits:
            return True
        tx.set(ref, {"hits": [*hits, now], "updatedAt": now})
        return False

    return run_transaction(db, work)
