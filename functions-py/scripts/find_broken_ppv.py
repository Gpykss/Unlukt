"""List locked (PPV) messages damaged by the old bug — READ ONLY, changes nothing.

The bug: when a creator sent a locked message WITH a caption, the message trigger overwrote
mediaPrivate/{messageId} — the real media link became empty and the full caption became the
20-character teaser. Fans who paid got no media and a cut-off caption.

Run in Cloud Shell (already signed in to your Google account):
    cd ~/Unlukt/functions-py && source venv/bin/activate
    python scripts/find_broken_ppv.py
"""

import firebase_admin
from firebase_admin import firestore

firebase_admin.initialize_app(options={"projectId": "ogfans-2d4a6"})
db = firestore.client()

broken = []
for priv in db.collection("mediaPrivate").stream():
    if priv.id.startswith("post_"):
        continue  # paid posts were never affected
    p = priv.to_dict() or {}
    conv_id, msg_id = p.get("conversationId"), p.get("messageId") or priv.id
    if not conv_id:
        continue
    msg_snap = db.document(f"conversations/{conv_id}/messages/{msg_id}").get()
    if not msg_snap.exists:
        continue
    m = msg_snap.to_dict() or {}
    lost_media = m.get("hasMedia") is True and not p.get("bunnyPath")
    teaser = m.get("content") or ""
    lost_caption = bool(teaser) and teaser.endswith("…") and (p.get("content") or "") == teaser
    if lost_media or lost_caption:
        broken.append({
            "sent": m.get("createdAt"), "conversation": conv_id, "message": msg_id,
            "creator": m.get("senderId"), "price": m.get("unlockPrice"),
            "buyers": len(m.get("unlockedBy") or []),
            "lost": " + ".join(x for x, y in (("media", lost_media), ("caption", lost_caption)) if y),
        })

broken.sort(key=lambda r: str(r["sent"]))
print(f"\nDamaged locked messages: {len(broken)}\n")
for r in broken:
    print(f"{str(r['sent'])[:16]}  creator={r['creator']}  price=${r['price']}  "
          f"paid by {r['buyers']} fan(s)  lost: {r['lost']}\n"
          f"    conversations/{r['conversation']}/messages/{r['message']}")
total = sum((r["price"] or 0) * r["buyers"] for r in broken)
print(f"\nFans affected: {sum(r['buyers'] for r in broken)}   Money paid for damaged messages: ${total:.2f}")
