"""Move OLD paid media out of the public folder into /private/ (where links need a token).

Before the private folder existed, paid posts and locked messages were uploaded to /uploads/,
so anyone with the link can still open them. This script finds them and moves them.

Three modes — run them in this order:

    python scripts/move_old_paid_media.py              1. REPORT  (changes nothing)
    python scripts/move_old_paid_media.py --move       2. COPY each file into /private/ and point the
                                                          database at the new copy. Old files are kept.
    python scripts/move_old_paid_media.py --delete-old 3. After you've checked paid media still opens:
                                                          delete the old public copies.

Every moved file is written to moved_media_log.json, so step 3 knows exactly what to delete
(and so nothing is lost if something goes wrong halfway).

Run in Cloud Shell:  cd ~/Unlukt/functions-py && source venv/bin/activate
The Bunny storage password is read from Google Secret Manager — it is never printed.
"""

import json
import os
import subprocess
import sys
from urllib.parse import urlsplit

import firebase_admin
import requests
from firebase_admin import firestore
from google.cloud.firestore import FieldFilter

PROJECT = "ogfans-2d4a6"
CDN_HOST = "unlukt.b-cdn.net"
STORAGE = "https://storage.bunnycdn.com/unlukt"
LOG_FILE = "moved_media_log.json"

MODE = "report"
if "--move" in sys.argv:
    MODE = "move"
if "--delete-old" in sys.argv:
    MODE = "delete"


# ── helpers ──────────────────────────────────────────────────────────────────
def storage_password() -> str:
    return subprocess.run(
        ["gcloud", "secrets", "versions", "access", "latest", "--secret=BUNNY_STORAGE_PASSWORD", f"--project={PROJECT}"],
        check=True, capture_output=True, text=True).stdout.strip()


def public_path(url):
    """'uploads/uid/x.jpg' when `url` is one of OUR files outside /private/, else None."""
    if not url or not isinstance(url, str):
        return None
    if url.startswith("http"):
        u = urlsplit(url)
        if u.netloc != CDN_HOST:
            return None  # someone else's host (old Cloudinary etc.) — leave it
        path = u.path
    else:
        path = "/" + url.lstrip("/")
    path = path.lstrip("/")
    return None if path.startswith("private/") else path


def private_path(old_path: str, owner: str) -> str:
    """uploads/<uid>/<name> → private/<uid>/<name> (other shapes go under the owner's folder)."""
    parts = old_path.split("/")
    if len(parts) >= 3 and parts[0] == "uploads":
        return "private/" + "/".join(parts[1:])
    return f"private/{owner or 'unknown'}/{parts[-1]}"


def new_url(old_path: str, owner: str) -> str:
    return f"https://{CDN_HOST}/{private_path(old_path, owner)}"


def copy_file(password: str, old_path: str, dest_path: str) -> None:
    got = requests.get(f"{STORAGE}/{old_path}", headers={"AccessKey": password}, timeout=300)
    if got.status_code == 404:
        raise FileNotFoundError(old_path)
    got.raise_for_status()
    put = requests.put(f"{STORAGE}/{dest_path}", data=got.content, timeout=300,
                       headers={"AccessKey": password, "Content-Type": "application/octet-stream"})
    put.raise_for_status()


# ── 1. find everything that needs moving ─────────────────────────────────────
def find(db):
    """Returns a list of jobs: each is one database document plus the files it points at."""
    jobs = []

    # A. paid / subscriber posts whose originals live in mediaPrivate/post_<id>
    for priv in db.collection("mediaPrivate").stream():
        p = priv.to_dict() or {}
        if priv.id.startswith("post_"):
            post = db.document(f"posts/{priv.id[5:]}").get()
            if not post.exists or (post.to_dict() or {}).get("type", "free") == "free":
                continue  # deleted, or free now (public on purpose)
            files = []
            for item in p.get("items") or []:
                for key in ("url", "thumbnailUrl"):
                    if public_path(item.get(key)):
                        files.append(public_path(item.get(key)))
            if files:
                jobs.append({"kind": "post", "doc": priv.reference.path, "owner": p.get("ownerId"), "files": files})
        else:
            # B. locked messages: mediaPrivate/<messageId>.bunnyPath
            if public_path(p.get("bunnyPath")):
                jobs.append({"kind": "message", "doc": priv.reference.path, "owner": p.get("senderId"),
                             "files": [public_path(p["bunnyPath"])]})

    # C. very old paid posts that never got protected: the real link is still IN the public post
    for kind in ("paid", "subscribers"):
        for post in db.collection("posts").where(filter=FieldFilter("type", "==", kind)).stream():
            d = post.to_dict() or {}
            files = [public_path(i.get("url")) for i in (d.get("images") or [])
                     if isinstance(i, dict) and public_path(i.get("url"))]
            if files:
                jobs.append({"kind": "unprotected_post", "doc": post.reference.path, "owner": d.get("userId"),
                             "files": files})
    return jobs


# ── 2. move: copy to /private/ and update the database ───────────────────────
def move(db, jobs, password):
    log = json.load(open(LOG_FILE)) if os.path.exists(LOG_FILE) else []
    done = {entry["old"] for entry in log}
    for job in jobs:
        owner = job["owner"]
        try:
            for old in job["files"]:
                if old not in done:
                    copy_file(password, old, private_path(old, owner))
        except FileNotFoundError as e:
            print(f"  ! missing on Bunny, skipped: {e}  ({job['doc']})")
            continue

        ref = db.document(job["doc"])
        d = ref.get().to_dict() or {}
        swap = lambda u: new_url(public_path(u), owner) if public_path(u) else u  # noqa: E731
        if job["kind"] == "post":
            items = [{**i, **{k: swap(i[k]) for k in ("url", "thumbnailUrl") if i.get(k)}} for i in d.get("items") or []]
            ref.update({"items": items})
        elif job["kind"] == "message":
            ref.update({"bunnyPath": swap(d.get("bunnyPath"))})
        else:  # unprotected post: write the new links — the protectPostMedia trigger then hides them
            images = [{**i, "url": swap(i.get("url"))} if isinstance(i, dict) else i for i in d.get("images") or []]
            ref.update({"images": images})

        for old in job["files"]:
            log.append({"old": old, "new": private_path(old, owner), "doc": job["doc"]})
            done.add(old)
        json.dump(log, open(LOG_FILE, "w"), indent=1)  # saved after every document
        print(f"  moved {len(job['files'])} file(s)  {job['doc']}")
    print(f"\nDone. {len(log)} file(s) now in /private/. Old copies are still there — check paid media "
          f"opens in the app, then run with --delete-old.")


# ── 3. delete the old public copies ──────────────────────────────────────────
def delete_old(password):
    if not os.path.exists(LOG_FILE):
        print("Nothing to delete: run --move first.")
        return
    log = json.load(open(LOG_FILE))
    gone = 0
    for entry in log:
        if entry.get("deleted"):
            continue
        # only delete the old one if the new copy really exists
        # (Bunny storage doesn't answer HEAD requests, so ask with GET and stop after the headers)
        check = requests.get(f"{STORAGE}/{entry['new']}", headers={"AccessKey": password}, timeout=60, stream=True)
        check.close()
        if check.status_code != 200:
            print(f"  ! new copy not found, kept old: {entry['old']}")
            continue
        res = requests.delete(f"{STORAGE}/{entry['old']}", headers={"AccessKey": password}, timeout=60)
        if res.ok or res.status_code == 404:
            entry["deleted"] = True
            gone += 1
    json.dump(log, open(LOG_FILE, "w"), indent=1)
    print(f"Deleted {gone} old public file(s). Now purge the Bunny cache (pull zone → Purge cache) so the "
          f"CDN stops serving its saved copies.")


if __name__ == "__main__":
    firebase_admin.initialize_app(options={"projectId": PROJECT})
    db = firestore.client()
    if MODE == "delete":
        delete_old(storage_password())
        sys.exit()
    jobs = find(db)
    counts = {}
    for j in jobs:
        counts[j["kind"]] = counts.get(j["kind"], 0) + 1
    print("\nOld paid media still in the PUBLIC folder:")
    print(f"  paid / subscriber posts:          {counts.get('post', 0)}")
    print(f"  locked messages:                  {counts.get('message', 0)}")
    print(f"  very old posts (never protected): {counts.get('unprotected_post', 0)}")
    print(f"  files in total:                   {sum(len(j['files']) for j in jobs)}")
    if MODE == "move":
        print("\nMoving…")
        move(db, jobs, storage_password())
    else:
        print("\nNothing changed. To move them: python scripts/move_old_paid_media.py --move")
