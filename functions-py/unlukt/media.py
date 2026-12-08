"""Paid media protection.

Problem: anyone can read a post document, so a paid post must never hold the real media URL.
Solution:
  * The real URLs go to mediaPrivate/* — a collection no app user can read (Firestore rules).
  * The public post keeps only a tiny blurred preview (a ~1 KB "data:" image) per item.
  * Someone allowed to see the media (buyer, subscriber, owner) calls getMedia, which checks
    access and returns the real links — signed and expiring for files in the CDN's /private/ folder.
"""

from __future__ import annotations

import base64
import io
from concurrent.futures import ThreadPoolExecutor
import logging
import math
import os
import re
from urllib.parse import urlsplit

import requests

from . import watermark
from .bunny import sign_bunny_url
from .common import DELETE_FIELD, SERVER_TIMESTAMP, data, fail, now_ms, number_or, round2, to_millis, to_minor

log = logging.getLogger(__name__)

PRIVATE_PREFIX = "/private/"            # CDN folder that needs a signed link
FREE_TTL = 10 * 365 * 24 * 3600         # a paid post turned free: its links may live "forever"
IMAGE_TTL = 15 * 60                     # paid photo links die after 15 minutes (a copied link stops working)
VIDEO_TTL = 60 * 60                     # videos need longer, or playback would cut out mid-video
VIDEO_EXT = re.compile(r"\.(mp4|mov|avi|webm|mkv|m4v|3gp)(\?|$)", re.I)


def is_video_item(item: dict | None) -> bool:
    item = item or {}
    return item.get("type") == "video" or bool(VIDEO_EXT.search(item.get("url") or ""))


# ── Links ────────────────────────────────────────────────────────────────────
def is_private_url(url) -> bool:
    try:
        u = urlsplit(str(url))
        return bool(u.scheme and u.netloc) and u.path.startswith(PRIVATE_PREFIX)
    except ValueError:
        return False


def bare(url: str) -> str:
    """A protected file's URL without any old ?token=… on it (what we keep in mediaPrivate)."""
    if not is_private_url(url):
        return url
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}{u.path}"


def signed_url(url, ttl_seconds: int = 3600):
    """Signed, expiring link for a protected file. Anything else is returned unchanged."""
    key = (os.environ.get("BUNNY_TOKEN_KEY") or "").strip()
    if not key or not url or not is_private_url(url):
        return url
    u = urlsplit(url)
    return sign_bunny_url(host=f"{u.scheme}://{u.netloc}", path=u.path, security_key=key, ttl_seconds=ttl_seconds)


# ── Blurred preview ──────────────────────────────────────────────────────────
def download(url: str) -> bytes | None:
    """Fetch a file (kept separate so tests can replace it)."""
    res = requests.get(url, timeout=15)
    return res.content if res.ok else None


def blur_preview(url: str) -> str | None:
    """A tiny blurred WebP of an image, as a data: URL — or None (video, unsupported file, error)."""
    try:
        from PIL import Image, ImageFilter, ImageOps  # Pillow: Python's image library

        raw = download(signed_url(url, 300))
        if not raw:
            return None
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))  # respect phone rotation
        img = img.convert("RGB")
        img.thumbnail((48, 48))                                     # fit inside 48×48
        img = img.filter(ImageFilter.GaussianBlur(4))
        out = io.BytesIO()
        img.save(out, "WEBP", quality=40)
        return "data:image/webp;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception as e:  # noqa: BLE001 — a missing preview must never block a post
        log.warning("preview failed: %s", e)
        return None


def _public_items(originals: list[dict]) -> list[dict]:
    """What the public post shows instead of the real media: type, size, blurred preview."""
    pub = []
    for i, o in enumerate(originals):
        video = is_video_item(o)
        if video:
            preview = blur_preview(o["thumbnailUrl"]) if o.get("thumbnailUrl") else None
        else:
            preview = blur_preview(o["url"])
        pub.append({"type": "video" if video else "image", "locked": True, "i": i,
                    "width": o.get("width") or 0, "height": o.get("height") or 0,
                    "duration": o.get("duration") or None, "previewUrl": preview})
    return pub


# ── Triggers ─────────────────────────────────────────────────────────────────
def protect_post(db, post_id: str, after: dict | None) -> str:
    """Keep a post's media protected (runs on every write to posts/{id}).

    not free → originals to mediaPrivate/post_{id}; public images = [{type, locked, i, previewUrl}]
    free again → originals put back into the public images (with long-lived links)
    """
    priv_ref = db.document(f"mediaPrivate/post_{post_id}")
    if after is None:  # post deleted
        priv_ref.delete()
        return "deleted"
    images = after.get("images") if isinstance(after.get("images"), list) else []
    locked = (after.get("type") or "free") != "free"
    has_url = any(isinstance(i, dict) and i.get("url") for i in images)
    has_locked = any(isinstance(i, dict) and i.get("locked") for i in images)
    # Cheap exits first: this trigger also fires on every like / comment count change
    if locked and not has_url:
        return "already"
    if not locked and not has_locked:
        return "free"
    saved = data(priv_ref.get()).get("items") or []

    # Current originals in order: an item with a url is new; a locked item points at saved[i]
    originals = []
    for it in images:
        if isinstance(it, dict) and it.get("url"):
            originals.append({**it, "url": bare(it["url"])})
        elif isinstance(it, dict) and it.get("locked") and isinstance(it.get("i"), int) and it["i"] < len(saved):
            originals.append(saved[it["i"]])

    if not locked:  # now free for everyone
        db.document(f"posts/{post_id}").update({"images": [{**o, "url": signed_url(o["url"], FREE_TTL)} for o in originals]})
        return "restored"

    pub = _public_items(originals)
    priv_ref.set({"postId": post_id, "ownerId": after.get("userId"), "items": originals, "updatedAt": SERVER_TIMESTAMP})
    db.document(f"posts/{post_id}").update({"images": pub, "mediaProtected": True})
    return "protected"


def protect_message(db, conversation_id: str, message_id: str, msg: dict | None) -> str:
    """PPV message created → move its media and text to mediaPrivate/{messageId}."""
    if not msg or not msg.get("isPPV") or (not msg.get("mediaUrl") and not msg.get("content")):
        return "skip"
    # sendPPV already stored everything privately and wrote only a teaser — don't overwrite it
    # (without this check the trigger replaced the real media with null and the caption with the teaser)
    if msg.get("mediaProtected"):
        return "skip"
    video = msg.get("mediaType") == "video" or is_video_item({"url": msg.get("mediaUrl")})
    price = msg.get("unlockPrice") if msg.get("unlockPrice") is not None else msg.get("price")
    price_minor = to_minor(price or 0)
    db.document(f"mediaPrivate/{message_id}").set({
        "conversationId": conversation_id, "messageId": message_id, "senderId": msg.get("senderId"),
        "bunnyPath": msg.get("mediaUrl"), "mediaType": msg.get("mediaType"), "content": msg.get("content") or "",
        # price snapshot: what the fan saw is what they pay, even if the message is edited later
        "priceMinor": price_minor or None, "updatedAt": SERVER_TIMESTAMP,
    })
    db.document(f"conversations/{conversation_id}/messages/{message_id}").update({
        "mediaUrl": DELETE_FIELD,
        "hasMedia": bool(msg.get("mediaUrl")),
        "content": f"{str(msg['content'])[:20]}…" if msg.get("content") else "",  # short public teaser
        "mediaProtected": True,
        "previewUrl": None if not msg.get("mediaUrl") or video else blur_preview(msg["mediaUrl"]),
    })
    return "protected"


# ── Callables ────────────────────────────────────────────────────────────────
def get_media(db, uid: str | None, d: dict) -> dict:
    """Real media for someone allowed to see it. d = {postId} or {conversationId, messageId}."""
    if d.get("postId"):
        post_id = str(d["postId"])
        post = db.document(f"posts/{post_id}").get()
        if not post.exists:
            fail("not-found", "Post not found")
        p = data(post)
        kind = p.get("type") or "free"
        ok = kind == "free" or p.get("userId") == uid
        if not ok and uid:
            s = data(db.document(f"subscriptions/{uid}_{p.get('userId')}").get())
            unlocked = db.document(f"unlocks/{post_id}_{uid}").get().exists
            legacy = db.document(f"unlocked_content/{uid}_{post_id}").get().exists
            me = data(db.document(f"users/{uid}").get())
            exp = to_millis(s.get("expiresAt"))
            # A cancelled plan is still paid for until it runs out
            sub_active = s.get("status") in ("active", "cancelled") and (not exp or exp > now_ms())
            # An active subscription opens every non-free post; paid posts can also be bought
            ok = sub_active or (kind == "paid" and (unlocked or legacy)) or me.get("isAdmin") is True
        if not ok:
            fail("permission-denied", "Unlock or subscribe to see this")
        priv = db.document(f"mediaPrivate/post_{post_id}").get()
        items = (data(priv).get("items") or []) if priv.exists else [i for i in (p.get("images") or []) if i.get("url")]
        # The creator sees clean originals; everyone else gets photos stamped with their @username
        stamp_for = None if kind == "free" or p.get("userId") == uid or _is_admin(db, uid) else uid

        def one(i):
            out = {**i, "url": viewer_url(db, i["url"], video=is_video_item(i), stamp_for=stamp_for)}
            if i.get("thumbnailUrl"):
                out["thumbnailUrl"] = signed_url(i["thumbnailUrl"], IMAGE_TTL)
            return out

        with ThreadPoolExecutor(max_workers=6) as pool:  # several photos are stamped at the same time
            return {"items": list(pool.map(one, items))}

    conversation_id, message_id = d.get("conversationId"), d.get("messageId")
    if not conversation_id or not message_id:
        fail("invalid-argument", "Missing media id")
    if not uid:
        fail("unauthenticated", "Sign in required")
    conv = data(db.document(f"conversations/{conversation_id}").get())
    if uid not in (conv.get("participants") or []):
        fail("permission-denied", "Not your conversation")
    msg_snap = db.document(f"conversations/{conversation_id}/messages/{message_id}").get()
    if not msg_snap.exists:
        fail("not-found", "Message not found")
    m = data(msg_snap)
    ok = m.get("senderId") == uid or uid in (m.get("unlockedBy") or []) or not m.get("isPPV")
    if not ok:
        fail("permission-denied", "Unlock this message to see it")
    priv_snap = db.document(f"mediaPrivate/{message_id}").get()
    priv = data(priv_snap)
    url = priv.get("bunnyPath") if priv_snap.exists else m.get("mediaUrl")
    if url and not url.startswith("http"):
        url = f"https://unlukt.b-cdn.net/{url.lstrip('/')}"
    media_type = m.get("mediaType") or (priv.get("mediaType") if priv_snap.exists else None)
    stamp_for = uid if m.get("isPPV") and m.get("senderId") != uid else None
    return {
        "url": viewer_url(db, url, video=is_video_item({"type": media_type, "url": url}), stamp_for=stamp_for)
               if url else None,
        "mediaType": media_type,
        "content": (priv.get("content") or "") if priv_snap.exists else (m.get("content") or ""),
    }


def viewer_url(db, url: str, *, video: bool, stamp_for: str | None) -> str:
    """The link one viewer gets for one paid file.

    video                 → signed, 1 hour (long enough to watch); fans get the stamped copy when ready
    photo, stamp_for=uid  → that fan's own copy with their @username printed on it, signed 15 min
    photo, creator/admin  → the clean original, signed 15 min
    """
    if video:
        # Fans get the copy with the creator's name burned in, once the background job made it
        stamped = watermark.stamped_video_path(db, url) if stamp_for else None
        return signed_url(f"https://unlukt.b-cdn.net/{stamped}" if stamped else url, VIDEO_TTL)
    sign = lambda u, ttl=IMAGE_TTL: signed_url(u, ttl)  # noqa: E731
    if stamp_for and is_private_url(url) and os.environ.get("BUNNY_STORAGE_PASSWORD"):
        return watermark.photo_for_fan(db, fan_uid=stamp_for, original_url=url, sign=sign)
    return sign(url)


KYC_FIELDS = ("idFrontUrl", "idBackUrl", "selfieUrl")


def kyc_media(db, user_id: str) -> dict:
    """Signed 15-minute links to one applicant's ID photos — called by the admin only (main.py checks).

    The photos are in private/kyc/, so without these links nobody can open them.
    """
    kyc = data(db.document(f"kyc/{user_id}").get())
    if not kyc:  # older applications kept the details on the user document
        kyc = data(db.document(f"users/{user_id}").get()).get("kycData") or {}
    return {k: signed_url(kyc[k], IMAGE_TTL) if kyc.get(k) else None for k in KYC_FIELDS}


def _is_admin(db, uid) -> bool:
    return bool(uid) and data(db.document(f"users/{uid}").get()).get("isAdmin") is True


def _ok_url(u) -> bool:
    return isinstance(u, str) and u.startswith("https://") and len(u) < 2000


def _clean_item(i: dict) -> dict:
    out = {"url": bare(str(i["url"])), "type": "video" if is_video_item(i) else "image",
           "publicId": str(i.get("publicId") or "")[:200], "width": number_or(i.get("width"), 0),
           "height": number_or(i.get("height"), 0),
           "duration": number_or(i["duration"], None) if i.get("duration") is not None else None}
    if i.get("thumbnailUrl"):
        out["thumbnailUrl"] = str(i["thumbnailUrl"])
    return out


def publish_post(db, uid: str, d: dict) -> dict:
    """Create a locked (subscribers / paid) post: originals go to mediaPrivate FIRST, then the
    public post with blurred previews — the real URL is never public, not even for a second."""
    p = d.get("post") or {}
    kind = p.get("type") if p.get("type") in ("subscribers", "paid") else None
    if not kind:
        fail("invalid-argument", "Use a normal post for free content")
    price = round2(p.get("price")) if kind == "paid" else 0
    if kind == "paid" and not (1 <= price <= 10000):  # also refuses NaN (missing / "abc")
        fail("invalid-argument", "Price must be between $1 and $10,000")
    originals = [_clean_item(i) for i in (p.get("images") if isinstance(p.get("images"), list) else [])
                 if isinstance(i, dict) and _ok_url(i.get("url"))][:20]
    ref = db.collection("posts").document()
    pub = _public_items(originals)
    db.document(f"mediaPrivate/post_{ref.id}").set({"postId": ref.id, "ownerId": uid, "items": originals,
                                                    "updatedAt": SERVER_TIMESTAMP})
    rating = str(p.get("contentRating") or "").lower()
    ref.set({
        "id": ref.id, "userId": uid, "content": str(p.get("content") or "")[:5000], "images": pub, "type": kind,
        "price": price, "contentRating": rating if rating in ("sfw", "nsfw") else "sfw",
        "tags": [str(t)[:40] for t in (p.get("tags") if isinstance(p.get("tags"), list) else []) if str(t)][:20],
        "likes": 0, "comments": 0, "shares": 0, "likedBy": [], "pinned": bool(p.get("pinned")), "archived": False,
        "mediaProtected": True, "createdAt": SERVER_TIMESTAMP, "updatedAt": SERVER_TIMESTAMP,
    })
    return {"id": ref.id, "images": pub}


def send_ppv(db, uid: str, d: dict) -> dict:
    """Send a locked message: media + text stored privately first; the chat only gets a teaser."""
    conversation_id = str(d.get("conversationId") or "")
    conv = data(db.document(f"conversations/{conversation_id}").get()) if conversation_id else {}
    if uid not in (conv.get("participants") or []):
        fail("permission-denied", "Not your conversation")
    unlock_price = round2(d.get("price") or 5)
    unlock_price = 1 if math.isnan(unlock_price) else max(1, min(10000, unlock_price))
    content = str(d.get("content") or "")[:5000]
    media_url = bare(d["mediaUrl"]) if _ok_url(d.get("mediaUrl")) else None
    media_type = ("video" if d.get("mediaType") == "video" else "image") if media_url else None
    msg_ref = db.collection(f"conversations/{conversation_id}/messages").document()
    db.document(f"mediaPrivate/{msg_ref.id}").set({
        "conversationId": conversation_id, "messageId": msg_ref.id, "senderId": uid, "bunnyPath": media_url,
        "mediaType": media_type, "content": content, "priceMinor": to_minor(unlock_price),
        "updatedAt": SERVER_TIMESTAMP,
    })
    msg_ref.set({
        "senderId": uid, "isPPV": True, "unlockPrice": unlock_price, "unlockedBy": [], "mediaType": media_type,
        "hasMedia": bool(media_url), "content": f"{content[:20]}…" if content else "", "mediaProtected": True,
        "previewUrl": blur_preview(media_url) if media_url and media_type == "image" else None,
        "createdAt": SERVER_TIMESTAMP,
    })
    db.document(f"conversations/{conversation_id}").set({
        "lastMessage": "🔒 Locked message", "lastMessageTime": SERVER_TIMESTAMP, "updatedAt": SERVER_TIMESTAMP,
    }, merge=True)
    return {"messageId": msg_ref.id, "unlockPrice": unlock_price}
