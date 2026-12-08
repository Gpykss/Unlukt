"""Per-fan watermarks on paid photos."""
import io

import pytest
from PIL import Image

from unlukt import media, watermark

CDN = "https://unlukt.b-cdn.net"


def png(w=800, h=600):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "#3b82f6").save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def bunny(monkeypatch):
    """Pretend Bunny: remembers uploads, serves a blue picture for downloads."""
    uploaded = {}
    monkeypatch.setenv("BUNNY_TOKEN_KEY", "k")
    monkeypatch.setenv("BUNNY_STORAGE_PASSWORD", "pw")
    monkeypatch.setattr(watermark, "download", lambda url: png())
    monkeypatch.setattr(watermark, "upload", lambda path, content: uploaded.__setitem__(path, content))
    monkeypatch.setattr(media, "download", lambda url: png())
    return uploaded


def test_stamp_changes_pixels_and_keeps_size():
    out = watermark.stamp(png(), "@fan · unlukt")
    img = Image.open(io.BytesIO(out))
    assert img.size == (800, 600) and img.format == "JPEG"
    colors = img.convert("RGB").getcolors(maxcolors=100000)
    assert len(colors) > 10  # not a plain blue picture any more: text was drawn
    big = Image.open(io.BytesIO(watermark.stamp(png(4000, 3000), "@x")))
    assert max(big.size) == watermark.MAX_SIDE  # huge photos are shrunk


def test_fan_gets_own_copy_creator_gets_original(db, bunny):
    db.seed("users/fan", {"username": "fanny"})
    db.seed("users/cre", {})
    db.seed("unlocks/p1_fan", {"fanId": "fan"})
    db.seed("posts/p1", {"userId": "cre", "type": "paid", "images": [{"locked": True, "i": 0}, {"locked": True, "i": 1}]})
    db.seed("mediaPrivate/post_p1", {"items": [{"url": f"{CDN}/private/cre/a.jpg", "type": "image"},
                                               {"url": f"{CDN}/private/cre/v.mp4", "type": "video"}]})
    fan_items = media.get_media(db, "fan", {"postId": "p1"})["items"]
    assert "/private/wm/fan/" in fan_items[0]["url"]          # stamped copy
    assert "/private/cre/v.mp4?" in fan_items[1]["url"]       # video: original, signed
    assert len(bunny) == 1                                     # one photo stamped
    media.get_media(db, "fan", {"postId": "p1"})
    assert len(bunny) == 1                                     # second view reuses the copy
    cre_items = media.get_media(db, "cre", {"postId": "p1"})["items"]
    assert "/private/cre/a.jpg?" in cre_items[0]["url"]       # creator: clean original


def test_ppv_photo_stamped_for_buyer_not_sender(db, bunny):
    db.seed("users/fan", {"username": "fanny"})
    db.seed("conversations/c", {"participants": ["cre", "fan"]})
    db.seed("conversations/c/messages/m", {"senderId": "cre", "isPPV": True, "unlockedBy": ["fan"], "mediaType": "image"})
    db.seed("mediaPrivate/m", {"bunnyPath": f"{CDN}/private/cre/p.jpg", "mediaType": "image"})
    assert "/private/wm/fan/" in media.get_media(db, "fan", {"conversationId": "c", "messageId": "m"})["url"]
    assert "/private/cre/p.jpg?" in media.get_media(db, "cre", {"conversationId": "c", "messageId": "m"})["url"]


def test_stamping_failure_still_shows_the_photo(db, bunny, monkeypatch):
    monkeypatch.setattr(watermark, "download", lambda url: (_ for _ in ()).throw(RuntimeError("bunny down")))
    db.seed("users/fan", {})
    url = watermark.photo_for_fan(db, fan_uid="fan", original_url=f"{CDN}/private/cre/a.jpg",
                                  sign=lambda u, ttl=900: media.signed_url(u, ttl))
    assert "/private/cre/a.jpg?token=" in url
