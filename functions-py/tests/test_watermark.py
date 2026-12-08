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


def make_video(tmp_path, w=640, h=360):
    import subprocess

    import imageio_ffmpeg
    path = tmp_path / "in.mov"
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c=blue:s={w}x{h}:d=2",
                    "-f", "lavfi", "-i", "sine=f=440:d=2", "-shortest", str(path)], check=True)
    return path.read_bytes()


def test_stamp_video_burns_text_into_frames(tmp_path):
    import imageio_ffmpeg
    src = make_video(tmp_path)
    out = watermark.stamp_video(src, "unlukt.com/@drisana")
    (tmp_path / "out.mp4").write_bytes(out)
    frames = imageio_ffmpeg.read_frames(str(tmp_path / "out.mp4"))
    meta = next(frames)
    first = next(frames)
    frames.close()
    assert meta["size"] == (640, 360)
    pixels = {tuple(first[i:i + 3]) for i in range(0, len(first), 3 * 7)}
    assert len(pixels) > 5  # not plain blue any more: the text is in the frames


def test_paid_video_is_stamped_in_the_background(db, tmp_path, monkeypatch):
    from unlukt import uploads
    assert uploads.is_paid_video("video/mp4", "paid") and not uploads.is_paid_video("video/mp4", "posts")
    assert not uploads.is_paid_video("image/jpeg", "paid")
    monkeypatch.setenv("BUNNY_TOKEN_KEY", "k")
    monkeypatch.setenv("BUNNY_STORAGE_PASSWORD", "pw")
    stored = {"private/cre/v.mp4": make_video(tmp_path)}

    class Res:
        def __init__(self, content=b""):
            self.content, self.ok = content, True

        def raise_for_status(self):
            pass

    monkeypatch.setattr(watermark.requests, "get", lambda url, **k: Res(stored[url.split("/unlukt/", 1)[1]]))
    monkeypatch.setattr(watermark.requests, "put",
                        lambda url, data, **k: stored.__setitem__(url.split("/unlukt/", 1)[1], data) or Res())

    # 1. upload finished → job queued; fans still get the original meanwhile
    watermark.queue_video(db, path="private/cre/v.mp4", creator_uid="cre", creator_name="drisana")
    url = f"{CDN}/private/cre/v.mp4"
    assert "/private/cre/v.mp4?" in media.viewer_url(db, url, video=True, stamp_for="fan")
    # 2. the background function runs
    job_id = watermark.video_key("private/cre/v.mp4")
    assert watermark.run_video_job(db, job_id, db.data(f"video_jobs/{job_id}")) == "done"
    assert any(k.startswith("private/wm-video/cre/") for k in stored)
    # 3. fans now get the stamped copy; the creator keeps the original
    assert "/private/wm-video/cre/" in media.viewer_url(db, url, video=True, stamp_for="fan")
    assert "/private/cre/v.mp4?" in media.viewer_url(db, url, video=True, stamp_for=None)


def test_broken_video_job_fails_quietly(db, monkeypatch):
    monkeypatch.setenv("BUNNY_STORAGE_PASSWORD", "pw")
    monkeypatch.setattr(watermark.requests, "get", lambda url, **k: (_ for _ in ()).throw(RuntimeError("down")))
    watermark.queue_video(db, path="private/cre/x.mp4", creator_uid="cre", creator_name="d")
    job_id = watermark.video_key("private/cre/x.mp4")
    assert watermark.run_video_job(db, job_id, db.data(f"video_jobs/{job_id}")) == "failed"
    assert db.data(f"video_jobs/{job_id}")["status"] == "failed"
