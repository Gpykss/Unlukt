"""File uploads: app → this server → Bunny storage → CDN link back to the app.

The Bunny storage password never leaves the server. Only photos and videos are accepted, and
the file extension comes from the checked type — never from the file name, so "x.html" sent as
"image/png" can't end up served as a web page from our CDN domain.
"""

from __future__ import annotations

import re
import time

import requests

BUNNY_STORAGE_ZONE = "unlukt"
BUNNY_STORAGE_HOST = "storage.bunnycdn.com"
BUNNY_PULL_ZONE = "https://unlukt.b-cdn.net"
PAID_UPLOAD_FOLDERS = {"paid", "ppv-messages"}  # these go to /private/ (signed links only)

EXTENSIONS = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
    "image/heic": "heic", "image/heif": "heif", "image/avif": "avif", "image/bmp": "bmp",
    "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm", "video/x-m4v": "m4v", "video/3gpp": "3gp",
}
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_VIDEO_BYTES = 500 * 1024 * 1024


class UploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def check_file(mime_type: str, size: int) -> str:
    """Return the extension for an allowed file, or raise UploadError."""
    mt = (mime_type or "").lower()
    if mt not in EXTENSIONS:
        raise UploadError(415, "Only photos and videos can be uploaded")
    if size > (MAX_VIDEO_BYTES if mt.startswith("video/") else MAX_IMAGE_BYTES):
        raise UploadError(413, "File is too large")
    return EXTENSIONS[mt]


def storage_path(uid: str, filename: str, folder: str, ext: str) -> str:
    """Where a file is stored:
        ID documents (folder "kyc/...")  → private/kyc/<uid>/...   (only the admin gets links)
        paid media                       → private/<uid>/...       (signed, expiring links)
        everything else                  → uploads/<uid>/...       (public)
    """
    base = re.sub(r"\.[^.]*$", "", filename or "file")
    base = re.sub(r"[^\w\-]", "_", base, flags=re.ASCII)[-60:] or "file"
    if folder == "kyc" or folder.startswith("kyc/"):
        root = "private/kyc"
    elif folder in PAID_UPLOAD_FOLDERS:
        root = "private"
    else:
        root = "uploads"
    return f"{root}/{uid}/{int(time.time() * 1000)}_{base}.{ext}"


def is_paid_video(mime_type: str, folder: str) -> bool:
    """Paid videos get the creator's name burned in — later, in the background (see watermark.py)."""
    return folder in PAID_UPLOAD_FOLDERS and (mime_type or "").lower().startswith("video/")


def put_to_bunny(path: str, content: bytes, mime_type: str, password: str) -> dict:
    """PUT the bytes into Bunny storage and return what the app stores."""
    mt = "image/jpeg" if mime_type.lower() == "image/jpg" else mime_type.lower()
    res = requests.put(f"https://{BUNNY_STORAGE_HOST}/{BUNNY_STORAGE_ZONE}/{path}", data=content, timeout=280,
                       headers={"AccessKey": password, "Content-Type": mt})
    if not res.ok:
        raise RuntimeError(f"Bunny upload failed: {res.text[:300]}")
    return {"success": True, "cdnUrl": f"{BUNNY_PULL_ZONE}/{path}", "objectPath": path,
            "mimeType": mime_type, "size": len(content)}
