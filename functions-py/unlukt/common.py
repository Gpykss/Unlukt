"""Helpers shared by every module.

Three groups:
  1. Errors     — fail() raises the error type the app's Firebase SDK understands.
  2. Numbers    — JavaScript-compatible rounding (the frontend and the old backend are JavaScript,
                  and Python's round() rounds differently; money must come out to the same cent).
  3. Firestore  — run a transaction, read inside it, turn snapshots into plain dicts, timestamps.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Callable

from firebase_functions.https_fn import FunctionsErrorCode, HttpsError
from google.cloud import firestore

# Firestore "sentinels": special values the database fills in on its side when it writes.
INCREMENT = firestore.Increment            # INCREMENT(5) → add 5 to the stored number
SERVER_TIMESTAMP = firestore.SERVER_TIMESTAMP  # the database's own clock
ARRAY_UNION = firestore.ArrayUnion         # ARRAY_UNION([x]) → add x to a list if missing
DELETE_FIELD = firestore.DELETE_FIELD      # remove the field from the document


# ── 1. Errors ────────────────────────────────────────────────────────────────
def fail(code: str, message: str):
    """Stop and send an error back to the app.

    `code` is a gRPC-style status such as "invalid-argument", "permission-denied",
    "failed-precondition" or "not-found". The app sees it as `functions/<code>` and shows `message`.
    Raising inside a Firestore transaction also cancels the transaction: nothing is written.
    """
    raise HttpsError(FunctionsErrorCode(code), message)


# ── 2. Numbers ───────────────────────────────────────────────────────────────
def num(value: Any) -> float:
    """Like JavaScript's Number(x): a float, or NaN when it isn't a number.

    NaN ("not a number") fails every comparison, so `not (amount >= 1)` rejects it — the same
    trick the JavaScript code used to refuse "abc" or a missing amount.
    """
    if value is None:
        return math.nan
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if s == "":
            return 0.0
        try:
            return float(s)
        except ValueError:
            return math.nan
    return math.nan


def number_or(value: Any, default):
    """JavaScript's `Number(v) || default`: the number, or `default` when it is 0 or not a number."""
    x = num(value)
    return default if x == 0 or math.isnan(x) else x


def js_truthy(v) -> bool:
    """JavaScript's idea of "truthy": unlike Python, an empty {} or [] counts as TRUE."""
    if isinstance(v, (dict, list)):
        return True
    if isinstance(v, float) and math.isnan(v):
        return False
    return bool(v)


def js_or(*values):
    """JavaScript's `a || b || c`: the first truthy value (else the last one)."""
    for v in values[:-1]:
        if js_truthy(v):
            return v
    return values[-1]


def first_set(*values):
    """The first value that is not None (JavaScript's `a ?? b ?? c`)."""
    for v in values:
        if v is not None:
            return v
    return None


def js_round(x: float) -> float:
    """JavaScript's Math.round: halves go UP (2.5 → 3, -2.5 → -2).

    Python's round() uses "banker's rounding" (2.5 → 2), which would make some prices a cent
    different from what the app shows. Every money rounding in this backend goes through here.
    """
    if x is None or math.isnan(x) or math.isinf(x):
        return math.nan if x is None or math.isnan(x) else x
    return float(math.floor(x + 0.5))


def js_floor(x: float) -> float:
    """Math.floor that, like JavaScript, lets NaN through instead of crashing."""
    return x if math.isnan(x) or math.isinf(x) else float(math.floor(x))


def round2(x: Any) -> float:
    """Round to cents: 4.995 → 5.0 (same as the app's round2)."""
    return js_round(num(x) * 100) / 100


def to_minor(usd: Any) -> int:
    """Dollars → integer cents. All ledger maths is done in whole cents, never floats."""
    v = js_round(num(usd) * 100)
    return 0 if math.isnan(v) else int(v)


def money(minor: int) -> str:
    """1234 → "$12.34" (for messages)."""
    return f"${minor / 100:.2f}"


def is_int(v: Any) -> bool:
    """JavaScript's Number.isInteger: True for 5 and 5.0, False for 5.5, "5" or True."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and v.is_integer()


# ── Time ────────────────────────────────────────────────────────────────────
def now_ms() -> int:
    """Milliseconds since 1970 (JavaScript's Date.now())."""
    return int(time.time() * 1000)


def to_millis(v: Any) -> int | None:
    """Any stored time → milliseconds, or None.

    Firestore gives back datetime objects; older documents may hold numbers, ISO strings or
    {"seconds": ...} maps written by the browser.
    """
    if v is None or v == "" or v is False:
        return None
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return int(v.timestamp() * 1000)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    if isinstance(v, dict) and v.get("seconds") is not None:
        return int(v["seconds"]) * 1000
    if isinstance(v, str):
        try:
            return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def ts(ms: int | float) -> datetime:
    """Milliseconds → a timezone-aware datetime (Firestore stores it as a Timestamp)."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def month_label() -> str:
    """"Dec" — the key used in creator_balances.monthlyEarnings."""
    return datetime.now(timezone.utc).strftime("%b")


# ── 3. Firestore ─────────────────────────────────────────────────────────────
def data(snap) -> dict:
    """A snapshot's fields as a dict ({} when the document doesn't exist)."""
    return (snap.to_dict() or {}) if snap is not None and snap.exists else {}


def tx_get(tx, ref):
    """Read ONE document inside a transaction.

    The Python client's transaction.get() returns an iterator (it can also run queries),
    so we take its single item.
    """
    return next(iter(tx.get(ref)))


def tx_query(tx, query) -> list:
    """Run a query inside a transaction and return the list of snapshots."""
    return list(tx.get(query))


def run_transaction(db, work: Callable[[Any], Any]):
    """Run work(tx) as one all-or-nothing Firestore transaction and return its result.

    Rules inside `work`:
      * do every read (tx_get / tx_query) BEFORE the first write (tx.set / tx.update);
      * if anything raises, nothing is written;
      * Firestore may run `work` again if another request changed the same documents
        meanwhile — so `work` must not have side effects outside the transaction (no emails!).
    """
    transaction = db.transaction()
    if getattr(transaction, "is_fake", False):  # the in-memory test database
        return transaction.run(work)
    return firestore.transactional(work)(transaction)
