"""Who is calling, and facts about users that live outside their public profile.

* Callable functions (https_fn.on_call) get the signed-in user from the Firebase SDK for free:
  `req.auth.uid`.
* Plain HTTP functions (https_fn.on_request) read the "Authorization: Bearer <ID token>" header
  and verify the token with the Admin SDK — that proves which user sent the request.
"""

from __future__ import annotations

from firebase_admin import auth

from .common import data


class Unauthorized(Exception):
    pass


def verify_bearer(headers) -> dict:
    """Decode the Firebase ID token from the Authorization header → {"uid", "email", ...}."""
    header = headers.get("Authorization") or ""
    if not header.startswith("Bearer "):
        raise Unauthorized("Missing auth token")
    try:
        return auth.verify_id_token(header[len("Bearer "):])
    except (auth.ExpiredIdTokenError, auth.RevokedIdTokenError) as e:
        raise Unauthorized("Session expired — please sign in again") from e
    except (auth.InvalidIdTokenError, ValueError) as e:
        raise Unauthorized("Session expired — please sign in again") from e


def is_admin(db, uid: str) -> bool:
    me = data(db.document(f"users/{uid}").get())
    return me.get("isAdmin") is True or me.get("role") == "admin"


def email_of(db, uid: str, fallback: str = "") -> str:
    """A user's email. Emails are private (not on the public profile): Auth first, then user_private."""
    try:
        u = auth.get_user(uid)
        if u.email:
            return u.email
    except Exception:  # noqa: BLE001 — user not found etc.
        pass
    try:
        return data(db.document(f"user_private/{uid}").get()).get("email") or fallback
    except Exception:  # noqa: BLE001
        return fallback
