"""Signed, expiring links for files on the Bunny CDN.

Paid media lives under /private/ on the CDN, and Bunny only serves that folder with a valid
token (Edge Rule "Token Authentication"). A link is:

    https://host/path?token=HS256-<signature>&expires=<unix seconds>
    signature = base64url( HMAC-SHA256(key, path + expires) )

Because the expiry is part of what is signed, changing `expires` in the link breaks the
signature — so a buyer can't share a link that works forever.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time


def sign_bunny_url(*, host: str, path: str, security_key: str, ttl_seconds: int = 3600,
                   expires_at: int | None = None) -> str:
    if not path or not path.startswith("/"):
        raise ValueError("path must start with /")
    if not security_key:
        raise ValueError("security_key is required")
    clean_host = host.replace("https://", "").replace("http://", "").rstrip("/")
    expires = str(expires_at if expires_at is not None else int(time.time()) + ttl_seconds)
    digest = hmac.new(security_key.encode(), (path + expires).encode(), hashlib.sha256).digest()
    token = "HS256-" + base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return f"https://{clean_host}{path}?token={token}&expires={expires}"
