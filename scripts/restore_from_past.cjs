// scripts/restore_from_past.cjs
//
// Bring back Firestore documents that were deleted by mistake, by reading the database AS IT WAS
// at an earlier moment. Firestore keeps old versions for 1 HOUR (or 7 days if Point-in-Time
// Recovery is on), so this only works if you run it soon enough.
//
// It only RE-CREATES documents that are missing now — anything that still exists is left alone.
//
//   Preview:  node scripts\restore_from_past.cjs --minutes-ago 40
//   Restore:  node scripts\restore_from_past.cjs --minutes-ago 40 --apply
//   Other collections (comma-separated, default "users"):
//             node scripts\restore_from_past.cjs --minutes-ago 40 --collections users,user_private,kyc
//   Or an exact time (UTC): --at 2026-10-11T08:50:00Z
//
// Pick a time BEFORE the deletion. Needs: $env:GOOGLE_APPLICATION_CREDENTIALS = "$PWD\service-account.json"

const admin = require("../functions/node_modules/firebase-admin");
admin.initializeApp({ projectId: "ogfans-2d4a6" });
const db = admin.firestore();

const arg = (name) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : null;
};
const APPLY = process.argv.includes("--apply");
const collections = (arg("collections") || "users").split(",").map((s) => s.trim()).filter(Boolean);

let at;
if (arg("at")) at = new Date(arg("at"));
else if (arg("minutes-ago")) at = new Date(Date.now() - Number(arg("minutes-ago")) * 60000);
if (!at || isNaN(at.getTime())) {
  console.error("Tell me WHEN to read from: --minutes-ago 40   or   --at 2026-10-11T08:50:00Z");
  process.exit(1);
}
at.setSeconds(0, 0); // whole minute (required for Point-in-Time Recovery reads)
const readTime = admin.firestore.Timestamp.fromDate(at);

(async () => {
  console.log(`Reading the database as it was at ${at.toISOString()} (${Math.round((Date.now() - at) / 60000)} min ago)\n`);
  for (const name of collections) {
    let past;
    try {
      past = await db.runTransaction((tx) => tx.get(db.collection(name)), { readOnly: true, readTime });
    } catch (e) {
      console.error(`✖ ${name}: can't read that far back — ${e.message}`);
      console.error("  Old versions are only kept for 1 hour unless Point-in-Time Recovery is on.");
      continue;
    }
    const now = await db.collection(name).get();
    const existing = new Set(now.docs.map((d) => d.id));
    const missing = past.docs.filter((d) => !existing.has(d.id));
    console.log(`${name}: ${past.size} then, ${now.size} now → ${missing.length} to restore`);
    missing.slice(0, 15).forEach((d) => console.log(`   ${d.id}  ${d.get("username") || d.get("displayName") || ""}`));
    if (missing.length > 15) console.log(`   …and ${missing.length - 15} more`);

    if (APPLY && missing.length) {
      let batch = db.batch(); let n = 0; let done = 0;
      for (const d of missing) {
        batch.set(d.ref, d.data());
        n += 1;
        if (n === 400) { await batch.commit(); done += n; batch = db.batch(); n = 0; }
      }
      if (n) { await batch.commit(); done += n; }
      console.log(`   ✔ restored ${done} document(s)`);
    }
    // Documents inside sub-collections (e.g. users/{id}/something) are not covered — tell me if you had any.
  }
  if (!APPLY) console.log("\nPreview only — nothing changed. Add --apply to restore.");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
