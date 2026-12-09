// Who may change a community's member count (security item #8).
// Runs against a local, empty Firestore emulator. Nothing touches the real database.
//
// Cloud Shell, from the repo root:
//   firebase emulators:exec --only firestore --project demo-rules "node rules-tests/communities.test.mjs"
import { initializeTestEnvironment, assertSucceeds, assertFails } from '@firebase/rules-unit-testing';
import { readFileSync } from 'fs';
import { doc, setDoc, updateDoc, deleteDoc, writeBatch, increment } from 'firebase/firestore';

const env = await initializeTestEnvironment({ projectId: 'demo-rules', firestore: { rules: readFileSync('firestore.rules', 'utf8') } });
const seed = () => env.withSecurityRulesDisabled(async (c) => {
  const db = c.firestore();
  await setDoc(doc(db, 'communities/c'), { creatorId: 'cowner', name: 'Club', memberCount: 10 });
  await setDoc(doc(db, 'community_members/fan_c'), { userId: 'fan', communityId: 'c', subscriptionStatus: 'active' });
});
await seed();

let ok = 0, bad = 0;
// The "PERMISSION_DENIED" lines Firestore prints are the blocked writes we EXPECT. Only PASS/FAIL matter.
const t = async (name, p, good) => {
  try { await (good ? assertSucceeds(p) : assertFails(p)); ok++; console.log('PASS', name); }
  catch (e) { bad++; console.log('FAIL', name, e.message?.slice(0, 120)); }
};
const as = (u) => env.authenticatedContext(u).firestore();
// Exactly what leaveCommunity() in services/communityService.js does
const leave = (uid) => {
  const db = as(uid), b = writeBatch(db);
  b.delete(doc(db, `community_members/${uid}_c`));
  b.update(doc(db, 'communities/c'), { memberCount: increment(-1) });
  return b.commit();
};

await t('outsider sets memberCount to 9999', updateDoc(doc(as('stranger'), 'communities/c'), { memberCount: 9999 }), false);
await t('outsider takes 1 off without leaving', updateDoc(doc(as('stranger'), 'communities/c'), { memberCount: increment(-1) }), false);
await t('member takes 1 off without leaving', updateDoc(doc(as('fan'), 'communities/c'), { memberCount: increment(-1) }), false);
await t('member leaves but takes 5 off', (() => { const db = as('fan'), b = writeBatch(db);
  b.delete(doc(db, 'community_members/fan_c')); b.update(doc(db, 'communities/c'), { memberCount: increment(-5) }); return b.commit(); })(), false);
await t('creator inflates own memberCount', updateDoc(doc(as('cowner'), 'communities/c'), { memberCount: 5000 }), false);
await t('creator edits name (still works)', updateDoc(doc(as('cowner'), 'communities/c'), { name: 'New name' }), true);
await t('member leaves (real app: delete + -1 together)', leave('fan'), true);
await seed();
await t('leave without counting (fallback) still works', deleteDoc(doc(as('fan'), 'community_members/fan_c')), true);

console.log(`\n${ok} passed, ${bad} failed`);
await env.cleanup(); process.exit(bad ? 1 : 0);
