"""Who may join which video call or live, and the Agora token that lets them in.

Agora (the video service) only lets someone into a channel with a token signed by our App
Certificate — a secret only this server has. So the server decides who gets a token:

  Private call  channel "video_<bookingId>" / "voice_<bookingId>":
                only the fan or creator of a confirmed / in-progress booking.
  Live          channel "livestream_<creatorId>":
                the creator (host) and accepted stage guests may publish; everyone else watches.
                For a paid live, a viewer needs a 1-hour ticket, bought here from their wallet.

Tokens last 1 hour. The app listens for Agora's "token-privilege-will-expire" event and asks
again with noPurchase=True, so a live never cuts out just because a token ran out — and an
automatic refresh never charges anyone. "Keep watching" sends renewTicket=True to buy the next
hour, which is added on top of the ticket that is still running.
"""

from __future__ import annotations

import re
import time

from google.cloud.firestore import FieldFilter

from . import money
from .common import data, to_millis, ts

TOKEN_SECONDS = 3600
ROLE_PUBLISHER = 1   # may send video/audio (host, guest, both sides of a private call)
ROLE_SUBSCRIBER = 2  # may only watch


class AccessError(Exception):
    """A request we refuse; `status` is the HTTP code to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def decide_role(db, uid: str, body: dict) -> int:
    """Check the caller may join the channel (buying a live ticket if needed) and return their role.

    Raises AccessError when they may not.
    """
    channel = body.get("channelName")
    if not channel:
        raise AccessError(400, "channelName is required")
    if not isinstance(channel, str) or len(channel) > 128:
        raise AccessError(400, "Invalid channel")

    if body.get("isLivestream") or channel.startswith("livestream_"):
        if not channel.startswith("livestream_"):
            raise AccessError(400, "Invalid channel")
        return _live_role(db, uid, channel[len("livestream_"):], body)
    return _call_role(db, uid, channel, body.get("bookingId"))


def _call_role(db, uid: str, channel: str, booking_id) -> int:
    m = re.fullmatch(r"(video|voice)_([\w-]{6,})", channel, flags=re.ASCII)
    if not m:
        raise AccessError(400, "Invalid call channel")
    real_booking_id = m.group(2)
    if booking_id and booking_id != real_booking_id:
        raise AccessError(400, "Booking does not match channel")
    snap = db.document(f"call_bookings/{real_booking_id}").get()
    if not snap.exists:
        raise AccessError(404, "Booking not found")
    b = data(snap)
    if uid not in (b.get("userId"), b.get("creatorId")):
        raise AccessError(403, "Not authorized for this booking")
    if b.get("status") not in ("confirmed", "in_progress"):
        raise AccessError(403, f"This call is {b.get('status')}")
    return ROLE_PUBLISHER


def _live_role(db, uid: str, creator_id: str, body: dict) -> int:
    # The host is ALWAYS the creator named in the channel — never a creatorId sent by the app
    if uid == creator_id:
        return ROLE_PUBLISHER
    room_snap = db.document(f"livestream_rooms/{creator_id}").get()
    room = data(room_snap)
    on_stage = any(isinstance(g, dict) and g.get("userId") == uid for g in (room.get("stageGuests") or []))
    cohost = False
    if not on_stage:
        cohost = bool(db.collection("cohost_requests")
                      .where(filter=FieldFilter("userId", "==", uid))
                      .where(filter=FieldFilter("creatorId", "==", creator_id))
                      .where(filter=FieldFilter("status", "==", "accepted"))
                      .limit(1).get())
    role = ROLE_PUBLISHER if on_stage or cohost else ROLE_SUBSCRIBER

    # Tickets the viewer holds that haven't expired yet
    tickets = (db.collection("livestream_tickets")
               .where(filter=FieldFilter("userId", "==", uid))
               .where(filter=FieldFilter("creatorId", "==", creator_id))
               .where(filter=FieldFilter("expiresAt", ">", ts(time.time() * 1000)))
               .get())
    latest_expiry_ms = max((to_millis(data(t).get("expiresAt")) or 0 for t in tickets), default=0)
    renew = bool(body.get("renewTicket"))

    # Free or paid? What the live room shows (room settings) wins over the old profile field.
    is_free = True
    if not tickets or renew:
        settings = room.get("settings") if room_snap.exists else None
        if isinstance(settings, dict) and isinstance(settings.get("entryFree"), bool):
            is_free = settings["entryFree"]
        else:
            is_free = data(db.document(f"users/{creator_id}").get()).get("livestreamFree") is not False

    if not tickets and not is_free and body.get("noPurchase"):
        raise AccessError(402, "TICKET_EXPIRED")  # automatic refresh: never charge, just say so
    if not is_free and (not tickets or renew):
        try:
            money.buy_live_ticket(db, uid, creator_id,
                                  extend_from_ms=latest_expiry_ms if renew and latest_expiry_ms else None)
        except Exception as e:  # noqa: BLE001
            if "Insufficient" in getattr(e, "message", str(e)):
                raise AccessError(402, "INSUFFICIENT_FUNDS") from e
            raise
    return role


def build_token(app_id: str, app_certificate: str, channel: str, role: int) -> dict:
    """Sign an Agora RTC token valid for one hour. uid 0 = Agora picks the user number."""
    from agora_token_builder import RtcTokenBuilder

    expires_at = int(time.time()) + TOKEN_SECONDS
    token = RtcTokenBuilder.buildTokenWithUid(app_id, app_certificate, channel, 0, role, expires_at)
    return {"token": token, "appId": app_id, "channelName": channel, "uid": 0, "expiresAt": expires_at}
