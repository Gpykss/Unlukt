"""Paid media protection, Bunny signing, ledger maths, sources report and the first-50 rule."""

import io
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from firebase_functions.https_fn import HttpsError
from PIL import Image

from tests.fake_firestore import ms_ts
from unlukt import ambassador, ledger_math as L, media, sources
from unlukt.bunny import sign_bunny_url


def now():
    return int(time.time() * 1000)


@pytest.fixture(autouse=True)
def fake_download(monkeypatch):
    """Every 'download' returns a small red PNG, and we remember which URLs were fetched."""
    buf = io.BytesIO()
    Image.new("RGB", (200, 120), "#e11d48").save(buf, "PNG")
    fetched = []
    monkeypatch.setattr(media, "download", lambda url: fetched.append(url) or buf.getvalue())
    monkeypatch.delenv("BUNNY_TOKEN_KEY", raising=False)
    return fetched


def refused(fn, match=""):
    with pytest.raises(HttpsError) as e:
        fn()
    assert match in e.value.message


CDN = "https://unlukt.b-cdn.net"


def test_locked_post_and_access(db):
    db.seed("posts/p1", {"userId": "cre", "type": "paid", "price": 5,
                         "images": [{"url": f"{CDN}/a.jpg", "type": "image"}, {"url": f"{CDN}/b.mp4", "type": "video"}]})
    assert media.protect_post(db, "p1", db.data("posts/p1")) == "protected"
    pub = db.data("posts/p1")
    assert "b-cdn.net" not in json.dumps(pub)
    assert pub["images"][0]["previewUrl"].startswith("data:image/webp;base64,")
    assert len(pub["images"][0]["previewUrl"]) < 3000
    assert pub["images"][1]["type"] == "video"
    assert len(db.data("mediaPrivate/post_p1")["items"]) == 2
    assert media.protect_post(db, "p1", db.data("posts/p1")) == "already"  # trigger sees its own write

    db.seed("users/x", {})
    refused(lambda: media.get_media(db, "x", {"postId": "p1"}), "Unlock or subscribe")
    refused(lambda: media.get_media(db, None, {"postId": "p1"}))
    db.seed("unlocks/p1_buyer", {"fanId": "buyer"})
    db.seed("users/buyer", {})
    assert media.get_media(db, "buyer", {"postId": "p1"})["items"][0]["url"] == f"{CDN}/a.jpg"
    db.seed("subscriptions/sub_cre", {"status": "active", "expiresAt": ms_ts(now() + 1_000_000)})
    db.seed("users/sub", {})
    assert len(media.get_media(db, "sub", {"postId": "p1"})["items"]) == 2
    db.seed("subscriptions/old_cre", {"status": "active", "expiresAt": ms_ts(now() - 1_000_000)})
    db.seed("users/old", {})
    refused(lambda: media.get_media(db, "old", {"postId": "p1"}))
    assert len(media.get_media(db, "cre", {"postId": "p1"})["items"]) == 2

    # creator reorders: keeps locked item 1, adds a new upload; then makes it free
    cur = db.data("posts/p1")
    db.seed("posts/p1", {**cur, "images": [cur["images"][1], {"url": f"{CDN}/c.jpg", "type": "image"}]})
    media.protect_post(db, "p1", db.data("posts/p1"))
    assert [i["url"] for i in db.data("mediaPrivate/post_p1")["items"]] == [f"{CDN}/b.mp4", f"{CDN}/c.jpg"]
    db.seed("posts/p1", {**db.data("posts/p1"), "type": "free"})
    assert media.protect_post(db, "p1", db.data("posts/p1")) == "restored"
    assert db.data("posts/p1")["images"][1]["url"] == f"{CDN}/c.jpg"


def test_ppv_message_protected(db):
    db.seed("conversations/c1", {"participants": ["cre", "fan"]})
    db.seed("conversations/c1/messages/m1", {"senderId": "cre", "isPPV": True, "mediaUrl": f"{CDN}/x.jpg",
                                             "mediaType": "image", "unlockedBy": [], "unlockPrice": 4})
    media.protect_message(db, "c1", "m1", db.data("conversations/c1/messages/m1"))
    m = db.data("conversations/c1/messages/m1")
    assert "mediaUrl" not in m
    assert m["previewUrl"].startswith("data:image")
    assert db.data("mediaPrivate/m1")["bunnyPath"] == f"{CDN}/x.jpg"
    assert db.data("mediaPrivate/m1")["priceMinor"] == 400
    refused(lambda: media.get_media(db, "fan", {"conversationId": "c1", "messageId": "m1"}))
    assert media.get_media(db, "cre", {"conversationId": "c1", "messageId": "m1"})["url"] == f"{CDN}/x.jpg"


def test_signed_urls_only_private_and_with_key(monkeypatch):
    priv = f"{CDN}/private/cre/1_a.jpg"
    assert media.signed_url(priv) == priv  # no key → unchanged
    monkeypatch.setenv("BUNNY_TOKEN_KEY", "k")
    import re
    assert re.fullmatch(r"https://unlukt\.b-cdn\.net/private/cre/1_a\.jpg\?token=HS256-[\w-]+&expires=\d+",
                        media.signed_url(priv))
    assert media.signed_url(f"{priv}?token=old&expires=1").count("token=") == 1
    assert media.signed_url(f"{CDN}/uploads/a.jpg") == f"{CDN}/uploads/a.jpg"


def test_private_folder_end_to_end(db, monkeypatch, fake_download):
    monkeypatch.setenv("BUNNY_TOKEN_KEY", "k")
    priv = f"{CDN}/private/cre/2_b.jpg"
    r = media.publish_post(db, "cre", {"post": {"type": "paid", "price": 4, "images": [{"url": f"{priv}?token=stale&expires=5"}]}})
    assert db.data(f"mediaPrivate/post_{r['id']}")["items"][0]["url"] == priv
    assert "/private/cre/2_b.jpg?token=HS256-" in fake_download[0]
    assert "b-cdn.net" not in json.dumps(db.data(f"posts/{r['id']}"), default=str)
    t = int(time.time())
    got = media.get_media(db, "cre", {"postId": r["id"]})["items"][0]["url"]
    exp = int(parse_qs(urlsplit(got).query)["expires"][0])
    assert t + 800 < exp <= t + 960  # paid photo links last 15 minutes
    db.seed(f"posts/{r['id']}", {**db.data(f"posts/{r['id']}"), "type": "free"})
    assert media.protect_post(db, r["id"], db.data(f"posts/{r['id']}")) == "restored"
    free_url = db.data(f"posts/{r['id']}")["images"][0]["url"]
    assert int(parse_qs(urlsplit(free_url).query)["expires"][0]) > t + 365 * 24 * 3600
    db.seed(f"posts/{r['id']}", {**db.data(f"posts/{r['id']}"), "type": "paid"})
    assert media.protect_post(db, r["id"], db.data(f"posts/{r['id']}")) == "protected"
    assert db.data(f"mediaPrivate/post_{r['id']}")["items"][0]["url"] == priv


def test_publish_post_and_send_ppv(db):
    r = media.publish_post(db, "cre", {"post": {"type": "paid", "price": 4, "content": "hi",
                                                "images": [{"url": f"{CDN}/z.jpg"}, {"url": "javascript:alert(1)"}]}})
    pub = db.data(f"posts/{r['id']}")
    assert "b-cdn.net" not in json.dumps(pub, default=str)
    assert len(pub["images"]) == 1 and pub["userId"] == "cre"
    refused(lambda: media.publish_post(db, "cre", {"post": {"type": "free", "images": []}}))
    refused(lambda: media.publish_post(db, "cre", {"post": {"type": "paid", "price": 0}}))

    db.seed("conversations/c9", {"participants": ["cre", "fan"]})
    refused(lambda: media.send_ppv(db, "intruder", {"conversationId": "c9", "content": "x"}))
    r = media.send_ppv(db, "cre", {"conversationId": "c9", "content": "a long secret message here", "price": 3,
                                   "mediaUrl": f"{CDN}/s.jpg", "mediaType": "image"})
    m = db.data(f"conversations/c9/messages/{r['messageId']}")
    assert "b-cdn.net" not in json.dumps(m, default=str)
    assert "secret message here" not in m["content"]
    assert db.data(f"mediaPrivate/{r['messageId']}")["priceMinor"] == 300
    refused(lambda: media.get_media(db, "intruder", {"conversationId": "c9", "messageId": r["messageId"]}), "Not your")
    refused(lambda: media.get_media(db, "fan", {"conversationId": "c9", "messageId": r["messageId"]}), "Unlock")
    assert media.get_media(db, "cre", {"conversationId": "c9", "messageId": r["messageId"]})["content"] == "a long secret message here"


# ── Bunny ────────────────────────────────────────────────────────────────────
def test_bunny_matches_reference_signer():
    # Same expected value as the Node test (from Bunny's own reference code)
    url = sign_bunny_url(host="unlukt.b-cdn.net", path="/private/user123/1700000000000_clip.mp4",
                         security_key="secret_test_key_123", expires_at=1900000000)
    assert url == ("https://unlukt.b-cdn.net/private/user123/1700000000000_clip.mp4"
                   "?token=HS256-Hd3p5a8WnrE9oR5lh_FjEIRpvD1_JEP0qd_uX7m0liM&expires=1900000000")
    assert sign_bunny_url(host="https://unlukt.b-cdn.net/", path="/m/p.jpg", security_key="s").startswith(
        "https://unlukt.b-cdn.net/m/p.jpg?token=")
    with pytest.raises(ValueError, match="path must start with /"):
        sign_bunny_url(host="unlukt.b-cdn.net", path="no-slash.jpg", security_key="s")


# ── Ledger maths ─────────────────────────────────────────────────────────────
def test_split_rules():
    assert L.split_fee(1000, 2000) == {"platformFee": 200, "creatorNet": 800}
    assert L.split_fee(450, 1000) == {"platformFee": 45, "creatorNet": 405}
    assert L.split_fee(999, 2000) == {"platformFee": 199, "creatorNet": 800}  # fee floors
    for gross in range(1, 3000, 7):
        for bps in (0, 1000, 2000, 3333, 10000):
            s = L.split_fee(gross, bps)
            assert s["platformFee"] + s["creatorNet"] == gross
        s = L.split_with_referral(gross, referrer_id="a")
        assert s["platformFee"] + s["referralFee"] + s["creatorNet"] == gross
    for bad in [(0, 2000), (-5, 2000), (10.5, 2000), (100, -1), (100, 10001), (True, 2000)]:
        with pytest.raises(ValueError):
            L.split_fee(*bad)
    assert L.split_with_referral(10000) == {"feeBps": 2000, "creatorNet": 8000, "referralFee": 0,
                                            "platformFee": 2000, "referrerId": None}
    assert L.split_with_referral(10000, referrer_id="amb") == {"feeBps": 2000, "creatorNet": 8000, "referralFee": 500,
                                                               "platformFee": 1500, "referrerId": "amb"}
    assert L.split_with_referral(10000, is_ambassador=True, referrer_id="amb")["creatorNet"] == 9000
    assert L.split_with_referral(10000, is_ambassador=True, referrer_id="amb")["referralFee"] == 0


def test_assert_balanced():
    L.assert_balanced([{"account": "a", "deltaMinor": -5}, {"account": "b", "deltaMinor": 5}])
    for bad in ([], [{"account": "a", "deltaMinor": 1}], [{"account": "a", "deltaMinor": 0.5}, {"account": "b", "deltaMinor": -0.5}]):
        with pytest.raises(ValueError):
            L.assert_balanced(bad)
    assert L.unlock_tx_id("m", "f") == "unlock_m_f" and L.payout_tx_id("p") == "payout_p"


# ── Sources + ambassadors ────────────────────────────────────────────────────
def days_ago(n):
    return ms_ts(now() - n * 86_400_000)


def test_clean_source():
    assert sources.clean_source(" Reddit ") == "reddit"
    assert sources.clean_source("snap_ad-2") == "snap_ad-2"
    for bad in ["<script>", "a" * 41, "", None]:
        assert sources.clean_source(bad) is None


def test_source_stats(db):
    db.seed("users/r1", {"signupSource": "reddit", "createdAt": days_ago(1)})
    db.seed("users/r2", {"signupSource": "Reddit", "createdAt": days_ago(2)})
    db.seed("users/r3", {"signupSource": "reddit", "createdAt": days_ago(40)})
    db.seed("users/s1", {"signupSource": "snapchat", "createdAt": days_ago(3)})
    db.seed("users/d1", {"createdAt": days_ago(3)})
    db.seed("users/bad", {"signupSource": "<b>", "createdAt": days_ago(3)})
    for i, (u, t) in enumerate([("r1", "topup"), ("r1", "topup"), ("r3", "topup"), ("d1", "topup"), ("s1", "debit")]):
        db.seed(f"transactions/t{i}", {"userId": u, "type": t})
    for i, u in enumerate(["r1", "r1", "d1"]):
        db.seed(f"purchases/p{i}", {"fanId": u})
    out = sources.source_stats(db)
    assert out["rows"] == [
        {"source": "reddit", "signups": 3, "funded": 2, "paying": 1},
        {"source": "snapchat", "signups": 1, "funded": 0, "paying": 0},
        {"source": sources.NO_SOURCE, "signups": 2, "funded": 1, "paying": 1},
    ]
    assert out["totals"] == {"signups": 6, "funded": 3, "paying": 2}
    recent = sources.source_stats(db, since_days=30)
    assert recent["rows"][0] == {"source": "reddit", "signups": 2, "funded": 1, "paying": 1}
    assert recent["totals"]["signups"] == 5


def test_first_50_ambassadors(db):
    db.seed("users/pending", {"role": "creator", "kycStatus": "pending"})
    assert ambassador.grant_founding_ambassador(db, "pending") == {"granted": False, "reason": "not-approved"}
    assert ambassador.grant_founding_ambassador(db, "ghost")["reason"] == "no-user"
    for i in range(1, 51):
        db.seed(f"users/c{i}", {"role": "creator", "kycStatus": "approved"})
        assert ambassador.grant_founding_ambassador(db, f"c{i}") == {"granted": True, "number": i}
    assert db.data("users/c50")["ambassadorNumber"] == 50
    db.seed("users/c51", {"role": "creator", "kycStatus": "approved"})
    assert ambassador.grant_founding_ambassador(db, "c51") == {"granted": False, "reason": "full"}
    assert db.data(ambassador.COUNTER_PATH)["count"] == 50


def test_ambassador_place_taken_once(db):
    db.seed("users/a", {"role": "creator", "kycStatus": "approved"})
    assert ambassador.grant_founding_ambassador(db, "a")["number"] == 1
    assert ambassador.grant_founding_ambassador(db, "a")["reason"] == "already"
    db.seed("users/a", {**db.data("users/a"), "isAmbassador": False})  # admin removed it
    assert ambassador.grant_founding_ambassador(db, "a")["reason"] == "already"
    assert db.data(ambassador.COUNTER_PATH)["count"] == 1


def test_send_ppv_survives_its_own_trigger(db):
    """Bug found in review (Node too): the create trigger used to wipe what sendPPV stored privately."""
    db.seed("conversations/c5", {"participants": ["cre", "fan"]})
    r = media.send_ppv(db, "cre", {"conversationId": "c5", "content": "full caption, longer than twenty",
                                   "price": 3, "mediaUrl": f"{CDN}/p.jpg", "mediaType": "image"})
    msg = db.data(f"conversations/c5/messages/{r['messageId']}")
    assert media.protect_message(db, "c5", r["messageId"], msg) == "skip"
    priv = db.data(f"mediaPrivate/{r['messageId']}")
    assert priv["bunnyPath"] == f"{CDN}/p.jpg" and priv["content"] == "full caption, longer than twenty"
