"""The old-paid-media mover: finds public files, copies them to /private/, updates the database."""
import importlib.util
import os
import sys

spec = importlib.util.spec_from_file_location(
    "mover", os.path.join(os.path.dirname(__file__), "..", "scripts", "move_old_paid_media.py"))
mover = importlib.util.module_from_spec(spec)
sys.argv = ["x"]
spec.loader.exec_module(mover)

CDN = "https://unlukt.b-cdn.net"


def test_paths():
    assert mover.public_path(f"{CDN}/uploads/u1/a.jpg") == "uploads/u1/a.jpg"
    assert mover.public_path(f"{CDN}/private/u1/a.jpg") is None
    assert mover.public_path("https://res.cloudinary.com/x/a.jpg") is None
    assert mover.private_path("uploads/u1/a.jpg", "u1") == "private/u1/a.jpg"
    assert mover.private_path("posts/a.jpg", "u9") == "private/u9/a.jpg"


def test_find_and_move(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    db.seed("posts/p1", {"userId": "u1", "type": "paid", "images": [{"type": "image", "locked": True, "i": 0}]})
    db.seed("mediaPrivate/post_p1", {"ownerId": "u1", "items": [{"url": f"{CDN}/uploads/u1/a.jpg", "type": "image"}]})
    db.seed("posts/free", {"userId": "u1", "type": "free"})
    db.seed("mediaPrivate/post_free", {"ownerId": "u1", "items": [{"url": f"{CDN}/uploads/u1/f.jpg"}]})
    db.seed("mediaPrivate/m1", {"senderId": "u2", "bunnyPath": f"{CDN}/uploads/u2/v.mp4", "conversationId": "c"})
    db.seed("mediaPrivate/m2", {"senderId": "u2", "bunnyPath": f"{CDN}/private/u2/ok.mp4", "conversationId": "c"})
    db.seed("posts/old", {"userId": "u3", "type": "subscribers", "images": [{"url": f"{CDN}/uploads/u3/o.jpg"}]})
    jobs = mover.find(db)
    assert sorted(j["kind"] for j in jobs) == ["message", "post", "unprotected_post"]  # free + private skipped

    copied = []
    monkeypatch.setattr(mover, "copy_file", lambda pw, old, new: copied.append((old, new)))
    mover.move(db, jobs, "pw")
    assert ("uploads/u1/a.jpg", "private/u1/a.jpg") in copied
    assert db.data("mediaPrivate/post_p1")["items"][0]["url"] == f"{CDN}/private/u1/a.jpg"
    assert db.data("mediaPrivate/m1")["bunnyPath"] == f"{CDN}/private/u2/v.mp4"
    assert db.data("posts/old")["images"][0]["url"] == f"{CDN}/private/u3/o.jpg"
    assert len(copied) == 3
    mover.move(db, mover.find(db), "pw")  # second run: nothing left to move
    assert len(copied) == 3


def test_kyc_photos_and_public_id_details(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    db.seed("kyc/u1", {"userId": "u1", "idFrontUrl": f"{CDN}/uploads/u1/f.jpg", "selfieUrl": f"{CDN}/uploads/u1/s.jpg"})
    db.seed("users/old", {"username": "old", "kycData": {"idNumber": "A123", "idBackUrl": f"{CDN}/uploads/old/b.jpg"}})
    db.seed("users/clean", {"username": "clean"})
    jobs = mover.find(db)
    assert sorted(j["kind"] for j in jobs) == ["kyc", "kyc_inline"]
    copied = []
    monkeypatch.setattr(mover, "copy_file", lambda pw, old, new: copied.append(new))
    mover.move(db, jobs, "pw")
    assert db.data("kyc/u1")["idFrontUrl"] == f"{CDN}/private/kyc/u1/f.jpg"
    assert "private/kyc/old/b.jpg" in copied
    assert "kycData" not in db.data("users/old")               # off the public profile
    assert db.data("kyc/old")["idNumber"] == "A123"            # kept privately
    assert db.data("kyc/old")["idBackUrl"] == f"{CDN}/private/kyc/old/b.jpg"
