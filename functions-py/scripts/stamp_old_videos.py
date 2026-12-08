"""Queue every OLD paid video for the "unlukt.com/@creator" watermark.

New paid videos are stamped automatically after upload. This finds the ones uploaded before that
and queues them; the stampPaidVideo background function then does the work, a few at a time.

    python scripts/stamp_old_videos.py           1. REPORT  (changes nothing)
    python scripts/stamp_old_videos.py --queue   2. queue them all

Check progress any time by running the report again ("already stamped" goes up).
Run in Cloud Shell:  cd ~/Unlukt/functions-py && source venv/bin/activate
"""

import re
import sys
from urllib.parse import urlsplit

import firebase_admin
from firebase_admin import firestore

sys.path.insert(0, ".")
from unlukt import watermark  # noqa: E402

firebase_admin.initialize_app(options={"projectId": "ogfans-2d4a6"})
db = firestore.client()
VIDEO = re.compile(r"\.(mp4|mov|avi|webm|mkv|m4v|3gp)$", re.I)
names = {}


def creator_name(uid):
    if uid not in names:
        u = db.document(f"users/{uid}").get().to_dict() or {}
        names[uid] = u.get("username") or uid[:8]
    return names[uid]


def private_video(url):
    """'private/uid/x.mp4' for our protected videos, else None."""
    if not isinstance(url, str) or not url:
        return None
    path = (urlsplit(url).path if url.startswith("http") else "/" + url).lstrip("/")
    return path if path.startswith("private/") and not path.startswith("private/wm") and VIDEO.search(path) else None


videos = {}  # path → creator uid
for priv in db.collection("mediaPrivate").stream():
    p = priv.to_dict() or {}
    if priv.id.startswith("post_"):
        for item in p.get("items") or []:
            path = private_video(item.get("url"))
            if path:
                videos[path] = p.get("ownerId")
    else:
        path = private_video(p.get("bunnyPath"))
        if path:
            videos[path] = p.get("senderId")

stamped = queued = 0
todo = []
for path, owner in videos.items():
    key = watermark.video_key(path)
    if db.document(f"video_stamps/{key}").get().exists:
        stamped += 1
    elif (db.document(f"video_jobs/{key}").get().to_dict() or {}).get("status") == "queued":
        queued += 1
    elif owner:
        todo.append((path, owner))

print(f"\nPaid videos: {len(videos)}")
print(f"  already stamped:     {stamped}")
print(f"  waiting in queue:    {queued}")
print(f"  not stamped yet:     {len(todo)}")

if "--queue" in sys.argv:
    for path, owner in todo:
        watermark.queue_video(db, path=path, creator_uid=owner, creator_name=creator_name(owner))
    print(f"\nQueued {len(todo)}. They'll be stamped in the background over the next few minutes —")
    print("run this report again to watch 'already stamped' go up.")
elif todo:
    print("\nNothing changed. To stamp them: python scripts/stamp_old_videos.py --queue")
