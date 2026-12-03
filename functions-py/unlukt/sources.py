"""Traffic sources report for the admin.

A link like unlukt.com/skyla?src=reddit saves signupSource="reddit" on the new user. For each
source this counts:
    signups   users who signed up from that link
    funded    of those, how many topped up their wallet at least once
    paying    of those, how many bought something

It reads every user, top-up and purchase once per run — fine for a young platform; switch to
counters when there are tens of thousands of users.
"""

from __future__ import annotations

import math
import re

from google.cloud.firestore import FieldFilter

from .common import now_ms, num, to_millis

NO_SOURCE = "(no source)"
DAY_MS = 24 * 60 * 60 * 1000


def clean_source(v) -> str | None:
    s = str("" if v is None else v).strip().lower()
    return s if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,39}", s) else None


def _pick(query, *fields):
    """Only download the fields we count on (the test database has no select())."""
    return query.select(list(fields)) if hasattr(query, "select") else query


def source_stats(db, since_days=None) -> dict:
    days = num(since_days)
    since = now_ms() - days * DAY_MS if math.isfinite(days) and days > 0 else None

    users = _pick(db.collection("users"), "signupSource", "createdAt").stream()
    topups = _pick(db.collection("transactions").where(filter=FieldFilter("type", "==", "topup")), "userId").stream()
    purchases = _pick(db.collection("purchases"), "fanId").stream()

    funded = {(t.to_dict() or {}).get("userId") for t in topups} - {None}
    paying = {(p.to_dict() or {}).get("fanId") for p in purchases} - {None}

    by_source: dict[str, dict] = {}
    for u in users:
        d = u.to_dict() or {}
        if since and not ((to_millis(d.get("createdAt")) or 0) >= since):
            continue
        source = clean_source(d.get("signupSource")) or NO_SOURCE
        row = by_source.setdefault(source, {"source": source, "signups": 0, "funded": 0, "paying": 0})
        row["signups"] += 1
        row["funded"] += u.id in funded
        row["paying"] += u.id in paying

    # Biggest source first; people with no source always last
    rows = sorted(by_source.values(), key=lambda r: (r["source"] == NO_SOURCE, -r["signups"], r["source"]))
    totals = {k: sum(r[k] for r in rows) for k in ("signups", "funded", "paying")}
    return {"rows": rows, "totals": totals, "sinceDays": days if since else None, "generatedAt": now_ms()}
