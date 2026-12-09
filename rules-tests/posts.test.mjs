// Who may change a post's likes / shares / comment count (security item #4).
// Runs against a local, empty Firestore emulator. Nothing touches the real database.
//
// Cloud Shell, from the repo root (first time only: cd rules-tests && npm install && cd ..):
//   firebase emulators:exec --only firestore --project demo-rules "node rules-tests/posts.test.mjs"
import { initializeTestEnvironment, assertSucceeds, assertFails } from '@firebase/rules-unit-testing';
import { readFileSync } from 'fs';
import { doc, setDoc, updateDoc, increment, arrayUnion, arrayRemove, serverTimestamp, runTransaction, Timestamp } from 'firebase/firestore';
const env = await initializeTestEnvironment({ projectId: 'demo-rules', firestore: { rules: readFileSync('firestore.rules', 'utf8') } });
const seed = async (d) => env.withSecurityRulesDisabled(c => setDoc(doc(c.firestore(), 'posts/p'), d));
const as = (u) => env.authenticatedContext(u).firestore();
const base = { userId: 'owner', type: 'free', likes: 0, likedBy: [], shares: 0, comments: 0, caption: 'hi', createdAt: Timestamp.now() };
const like = (db,u) => updateDoc(doc(db,'posts/p'), { likes: increment(1), likedBy: arrayUnion(u), updatedAt: serverTimestamp() });
const unlike = (db,u) => updateDoc(doc(db,'posts/p'), { likes: increment(-1), likedBy: arrayRemove(u), updatedAt: serverTimestamp() });
let ok = 0, bad = 0;
// The "PERMISSION_DENIED" lines Firestore prints are the blocked writes we EXPECT. Only PASS/FAIL matter.
const t = async (name, p, good) => { try { await (good ? assertSucceeds(p) : assertFails(p)); ok++; console.log('PASS', name); } catch(e) { bad++; console.log('FAIL', name, e.message?.slice(0,120)); } };

await seed(base);
await t('fan likes', like(as('fan'),'fan'), true);
await t('fan likes twice', like(as('fan'),'fan'), false);
await t('fan likes as someone else', like(as('fan2'),'fan'), false);
await t('fan +100 likes', updateDoc(doc(as('fan2'),'posts/p'), { likes: increment(100), likedBy: arrayUnion('fan2') }), false);
await t('owner likes own post (normal button)', like(as('owner'),'owner'), true);
await t('owner sets likes 9999', updateDoc(doc(as('owner'),'posts/p'), { likes: 9999 }), false);
await t('fan unlikes', unlike(as('fan'),'fan'), true);
await t('fan unlikes again', unlike(as('fan'),'fan'), false);
await t('fan removes owner like', updateDoc(doc(as('fan'),'posts/p'), { likes: increment(-1), likedBy: arrayRemove('owner') }), false);
const fan3 = as('fan3');
await t('like via transaction (app code)', runTransaction(fan3, async tx => { const s = await tx.get(doc(fan3,'posts/p')); tx.update(s.ref, { likes: increment(1), likedBy: arrayUnion('fan3'), updatedAt: serverTimestamp() }); }), true);
await t('share +1', updateDoc(doc(as('fan'),'posts/p'), { shares: increment(1), updatedAt: serverTimestamp() }), true);
await t('share +50', updateDoc(doc(as('fan'),'posts/p'), { shares: increment(50) }), false);
await t('comment +1', updateDoc(doc(as('fan'),'posts/p'), { comments: increment(1), updatedAt: serverTimestamp() }), true);
await t('comment -1', updateDoc(doc(as('fan'),'posts/p'), { comments: increment(-1), updatedAt: serverTimestamp() }), true);
await t('comment +10', updateDoc(doc(as('fan'),'posts/p'), { comments: increment(10) }), false);
await t('fan edits caption', updateDoc(doc(as('fan'),'posts/p'), { caption: 'hacked' }), false);
await t('owner pins', updateDoc(doc(as('owner'),'posts/p'), { pinned: true, updatedAt: serverTimestamp() }), true);
await t('owner archives', updateDoc(doc(as('owner'),'posts/p'), { archived: true, archivedAt: new Date(), updatedAt: serverTimestamp() }), true);
await t('like + caption sneaked in', updateDoc(doc(as('fan4'),'posts/p'), { likes: increment(1), likedBy: arrayUnion('fan4'), caption: 'x' }), false);
const { likes, likedBy, ...noCounters } = base;
await seed(noCounters);
await t('like old post with no fields', like(as('fan'),'fan'), true);
await seed({ ...base, createdAt: {} });
await t('date fix', updateDoc(doc(as('fan'),'posts/p'), { createdAt: Timestamp.now(), updatedAt: Timestamp.now() }), true);
await t('date fix on good date', updateDoc(doc(as('fan'),'posts/p'), { createdAt: Timestamp.now() }), false);
const c = as('owner');
await t('create with 0s', setDoc(doc(c,'posts/n1'), { ...base }), true);
await t('create with fake likes', setDoc(doc(c,'posts/n2'), { ...base, likes: 500 }), false);
await t('create with no counters', setDoc(doc(c,'posts/n3'), { userId:'owner', type:'free', caption:'x' }), true);
console.log(`\n${ok} passed, ${bad} failed`);
await env.cleanup(); process.exit(bad ? 1 : 0);
