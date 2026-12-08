"""Watermarks burned into paid media.

Photos: per fan — a leaked photo shows WHO leaked it (photo_for_fan, below).
Videos: once per video, with "unlukt.com/@creator", IN THE BACKGROUND (queue_video / run_video_job):
the upload finishes at normal speed, a background function re-encodes the video a minute or two
later, and from then on fans get the stamped copy. (A copy per fan would mean re-encoding the
whole video for every viewer.)

The watermark the app draws on screen is only a layer on top of the photo: a copied link gives
the clean file. So for paid photos the server hands each fan their OWN copy, with their
@username printed into the pixels:

    first time fan X opens photo P:  download P → stamp "@X" across it → save to
                                     private/wm/<X>/<id>.jpg → remember it in watermarks/<id>
    every time after:                reuse that copy (no extra work)

The creator (and admins) still get the clean original photo.

If stamping fails for any reason the fan gets the normal signed original, so viewing never breaks;
the failure is logged.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
from urllib.parse import urlsplit

import requests

from .common import SERVER_TIMESTAMP, data

log = logging.getLogger(__name__)

STORAGE = "https://storage.bunnycdn.com/unlukt"
PULL_ZONE = "https://unlukt.b-cdn.net"
MAX_SIDE = 2048  # big enough for any phone screen; keeps files small
STYLE = "v2"     # change this to re-stamp every photo with a new watermark look


def watermark_id(original_url: str, fan_uid: str) -> str:
    """Same photo + same fan → same id, so each copy is made only once."""
    path = urlsplit(original_url).path
    # STYLE is part of the id: when the look of the watermark changes, fans get freshly stamped copies
    return hashlib.sha256(f"{path}|{fan_uid}|{STYLE}".encode()).hexdigest()[:32]


def text_layer(w: int, h: int, text: str):
    """A transparent w×h picture with `text` repeated diagonally + a clear label in the corner.

    Photos get it pasted on top (stamp); videos get it laid over every frame (stamp_video).
    """
    from PIL import Image, ImageDraw, ImageFont

    size = max(14, min(w, h) // 22)
    font = ImageFont.load_default(size=size)

    # 1. The text in a spaced grid, on a layer bigger than the picture (so after tilting it
    #    still reaches every corner)
    side = int((w * w + h * h) ** 0.5)
    grid = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(grid)
    tw = draw.textlength(text, font=font)
    # Few, well-spaced repeats: enough that it can't simply be cropped off, without covering the picture
    step_x, step_y = int(tw + size * 6), size * 10
    for row, y in enumerate(range(0, side, step_y)):
        for x in range(-step_x + (row % 2) * step_x // 2, side, step_x):
            draw.text((x, y), text, font=font, fill=(255, 255, 255, 60),
                      stroke_width=max(1, size // 12), stroke_fill=(0, 0, 0, 45))

    # 2. Tilt it and cut it to the picture's size
    grid = grid.rotate(30, resample=Image.BICUBIC)
    left, top = (side - w) // 2, (side - h) // 2
    layer = grid.crop((left, top, left + w, top + h))

    # 3. A clear label in the corner too
    ImageDraw.Draw(layer).text((size // 2, h - size * 1.6), text, font=font, fill=(255, 255, 255, 200),
                               stroke_width=max(1, size // 10), stroke_fill=(0, 0, 0, 160))
    return layer


def stamp(image_bytes: bytes, text: str) -> bytes:
    """Print `text` into a photo and return it as a JPEG."""
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    img = Image.alpha_composite(img.convert("RGBA"), text_layer(*img.size, text))
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=88)
    return out.getvalue()


def stamp_video(video_bytes: bytes, text: str) -> bytes:
    """Burn `text` into every frame of a video and return it as an MP4.

    Uses ffmpeg (the standard video tool; the imageio-ffmpeg package ships a copy of it):
      1. save the upload to a temporary file and read its width/height,
      2. draw the watermark picture at that size with Pillow,
      3. ffmpeg lays the picture over every frame and re-encodes to H.264 MP4.
    """
    import subprocess
    import tempfile

    import imageio_ffmpeg

    with tempfile.TemporaryDirectory() as tmp:
        src, mark, out = f"{tmp}/in", f"{tmp}/mark.png", f"{tmp}/out.mp4"
        with open(src, "wb") as f:
            f.write(video_bytes)

        frames = imageio_ffmpeg.read_frames(src)
        meta = next(frames)
        frames.close()
        w, h = meta["size"]
        if meta.get("rotate") in (90, 270, -90):  # phone videos filmed upright are stored sideways
            w, h = h, w
        text_layer(w, h, text).save(mark)

        subprocess.run([
            imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
            "-i", src, "-i", mark,
            "-filter_complex", "[0:v][1:v]overlay=0:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",          # lets the video start playing before it fully downloads
            out,
        ], check=True, capture_output=True, timeout=240)
        with open(out, "rb") as f:
            return f.read()


# ── Videos: background stamping ──────────────────────────────────────────────
def video_key(url_or_path: str) -> str:
    path = urlsplit(url_or_path).path if url_or_path.startswith("http") else "/" + url_or_path.lstrip("/")
    return hashlib.sha256(path.encode()).hexdigest()[:32]


def queue_video(db, *, path: str, creator_uid: str, creator_name: str) -> None:
    """Ask the background function to stamp this video (writing the job document starts it)."""
    ref = db.document(f"video_jobs/{video_key(path)}")
    ref.delete()  # the background function starts on a NEW job document, so clear an old failed one
    ref.set({
        "path": path.lstrip("/"), "creatorUid": creator_uid, "creatorName": creator_name,
        "status": "queued", "createdAt": SERVER_TIMESTAMP,
    })


def stamped_video_path(db, url: str) -> str | None:
    """The stamped copy's path, once the background job has finished (else None)."""
    return data(db.document(f"video_stamps/{video_key(url)}").get()).get("path")


def run_video_job(db, job_id: str, job: dict) -> str:
    """Background function body: download the original, burn the name in, save the copy."""
    src = job["path"]
    dest = f"private/wm-video/{job['creatorUid']}/{video_key(src)}.mp4"
    try:
        res = requests.get(f"{STORAGE}/{src}", headers={"AccessKey": os.environ["BUNNY_STORAGE_PASSWORD"]}, timeout=300)
        res.raise_for_status()
        stamped = stamp_video(res.content, f"unlukt.com/@{job['creatorName']}")
        put = requests.put(f"{STORAGE}/{dest}", data=stamped, timeout=300,
                           headers={"AccessKey": os.environ["BUNNY_STORAGE_PASSWORD"], "Content-Type": "video/mp4"})
        put.raise_for_status()
        db.document(f"video_stamps/{video_key(src)}").set({"path": dest, "original": src, "createdAt": SERVER_TIMESTAMP})
        db.document(f"video_jobs/{job_id}").update({"status": "done", "stampedPath": dest})
        return "done"
    except Exception as e:  # noqa: BLE001 — the original keeps working; we just log it
        log.warning("video stamp failed for %s: %s", src, e)
        db.document(f"video_jobs/{job_id}").update({"status": "failed", "error": str(e)[:300]})
        return "failed"


def download(url: str) -> bytes:
    res = requests.get(url, timeout=30)
    res.raise_for_status()
    return res.content


def upload(path: str, content: bytes) -> None:
    res = requests.put(f"{STORAGE}/{path}", data=content, timeout=60,
                       headers={"AccessKey": os.environ["BUNNY_STORAGE_PASSWORD"], "Content-Type": "image/jpeg"})
    res.raise_for_status()


def fan_label(db, fan_uid: str) -> str:
    u = data(db.document(f"users/{fan_uid}").get())
    name = u.get("username") or u.get("displayName") or fan_uid[:8]
    return f"@{name} · unlukt"


def photo_for_fan(db, *, fan_uid: str, original_url: str, sign) -> str:
    """The URL this fan should get for a paid photo: their own stamped copy, signed.

    `sign` is media.signed_url (passed in so this module doesn't import media).
    """
    try:
        wm_id = watermark_id(original_url, fan_uid)
        ref = db.document(f"watermarks/{wm_id}")
        saved = data(ref.get())
        if saved.get("path"):
            return sign(f"{PULL_ZONE}/{saved['path']}")
        path = f"private/wm/{fan_uid}/{wm_id}.jpg"
        upload(path, stamp(download(sign(original_url, 300)), fan_label(db, fan_uid)))
        ref.set({"path": path, "fanUid": fan_uid, "original": urlsplit(original_url).path,
                 "createdAt": SERVER_TIMESTAMP})
        return sign(f"{PULL_ZONE}/{path}")
    except Exception as e:  # noqa: BLE001 — never block viewing because of a watermark
        log.warning("watermark failed, serving original: %s", e)
        return sign(original_url)
