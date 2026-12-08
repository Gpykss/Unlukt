"""Per-fan watermarks on paid photos — so a leaked photo shows WHO leaked it.

The watermark the app draws on screen is only a layer on top of the photo: a copied link gives
the clean file. So for paid photos the server hands each fan their OWN copy, with their
@username printed into the pixels:

    first time fan X opens photo P:  download P → stamp "@X" across it → save to
                                     private/wm/<X>/<id>.jpg → remember it in watermarks/<id>
    every time after:                reuse that copy (no extra work)

The creator (and admins) still get the clean original. Videos are not stamped here — that needs
video processing; they keep the on-screen watermark.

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


def watermark_id(original_url: str, fan_uid: str) -> str:
    """Same photo + same fan → same id, so each copy is made only once."""
    path = urlsplit(original_url).path
    return hashlib.sha256(f"{path}|{fan_uid}".encode()).hexdigest()[:32]


def stamp(image_bytes: bytes, text: str) -> bytes:
    """Draw `text` across the photo, repeated diagonally, and return a JPEG."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    w, h = img.size
    size = max(14, min(w, h) // 22)
    font = ImageFont.load_default(size=size)

    # 1. The text, repeated in a grid on a transparent layer that is bigger than the photo
    #    (so after rotating it still covers every corner)
    side = int((w * w + h * h) ** 0.5)
    layer = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    tw = draw.textlength(text, font=font)
    step_x, step_y = int(tw + size * 4), size * 5
    for row, y in enumerate(range(0, side, step_y)):
        for x in range(-step_x + (row % 2) * step_x // 2, side, step_x):
            draw.text((x, y), text, font=font, fill=(255, 255, 255, 70),
                      stroke_width=max(1, size // 12), stroke_fill=(0, 0, 0, 55))

    # 2. Tilt it and lay it over the photo
    layer = layer.rotate(30, resample=Image.BICUBIC)
    left, top = (side - w) // 2, (side - h) // 2
    img = Image.alpha_composite(img.convert("RGBA"), layer.crop((left, top, left + w, top + h)))

    # 3. A clear label in the corner too
    corner = ImageDraw.Draw(img)
    corner.text((size // 2, h - size * 1.6), text, font=font, fill=(255, 255, 255, 200),
                stroke_width=max(1, size // 10), stroke_fill=(0, 0, 0, 160))

    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=88)
    return out.getvalue()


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
