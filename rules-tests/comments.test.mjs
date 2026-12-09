// Who may write comments, on posts and community posts (security item #6).
// Runs against a local, empty Firestore emulator. Nothing touches the real database.
//
// Cloud Shell, from the repo root:
//   firebase emulators:exec --only firestore --project demo-rules "node rules-tests/comments.test.mjs"
import { initializeTestEnvironment, assertSucceeds, assertFails } from '@firebase/rules-unit-testing';
import { readFileSync } from 'fs';
import { doc, setDoc, getDocs, updateDoc, deleteDoc, collection, serverTimestamp, increment, arrayUnion, arrayRemove, Timestamp } from 'firebase/firestore';

const env = await initializeTestEnvironment({ projectId: 'demo-rules', firestore: { rules: readFileSync('firestore.rules', 'utf8') } });
const future = Timestamp.fromMillis(Date.now() + 7 * 864e5), past = Timestamp.fromMillis(Date.now() - 864e5);
await env.withSecurityRulesDisabled(async (c) => {
  const db = c.firestore();
  await setDoc(doc(db, 'users/fan'), { displayName: 'Fan Boy', avatar: 'https://cdn.example/fan.jpg' });
  await setDoc(doc(db, 'users/free'), { displayName: 'Free User' });
  await setDoc(doc(db, 'users/old'), { displayName: 'Old Fan' });
  await setDoc(doc(db, 'users/owner'), { displayName: 'Creator' });
  await setDoc(doc(db, 'posts/p'), { userId: 'owner' });
  await setDoc(doc(db, 'subscriptions/fan_owner'), { status: 'active', tier: 'vip', expiresAt: future });
  await setDoc(doc(db, 'subscriptions/old_owner'), { status: 'active', tier: 'vip', expiresAt: past });
  await setDoc(doc(db, 'posts/p/comments/byFree'), { userId: 'free', text: 'hello', userName: 'Free User' });
  // community
  await setDoc(doc(db, 'communities/c'), { creatorId: 'cowner' });
  await setDoc(doc(db, 'community_members/fan_c'), { subscriptionStatus: 'active' });
  await setDoc(doc(db, 'community_posts/cp'), { communityId: 'c', authorId: 'cowner', likeCount: 0, likedBy: [], commentCount: 0 });
  await setDoc(doc(db, 'community_posts/cp/comments/x'), { userId: 'fan', postId: 'cp', text: 'secret talk' });
});

let ok = 0, bad = 0;
// The "PERMISSION_DENIED" lines Firestore prints are the blocked writes we EXPECT. Only PASS/FAIL matter.
const t = async (name, p, good) => {
  try { await (good ? assertSucceeds(p) : assertFails(p)); ok++; console.log('PASS', name); }
  catch (e) { bad++; console.log('FAIL', name, e.message?.slice(0, 120)); }
};
const as = (u) => env.authenticatedContext(u).firestore();
let n = 0;
// Exactly what addComment() in services/postService.js writes
const comment = (uid, extra = {}) => {
  const id = `c${++n}`;
  return setDoc(doc(as(uid), `posts/p/comments/${id}`), { id, userId: uid, text: 'nice 🔥', userName: 'Fan Boy',
    userAvatar: 'https://cdn.example/fan.jpg', userTier: 'vip', createdAt: serverTimestamp(), ...extra });
};

// ── Post comments: real app use ──
await t('subscriber comments with their real badge (vip)', comment('fan'), true);
await t('free user comments, no badge', comment('free', { userName: 'Free User', userAvatar: null, userTier: null }), true);
await t('creator comments on own post with "creator" badge', comment('owner', { userName: 'Creator', userAvatar: null, userTier: 'creator' }), true);
await t('expired fan comments with no badge', comment('old', { userName: 'Old Fan', userAvatar: null, userTier: null }), true);
await t('writer deletes own comment', deleteDoc(doc(as('free'), 'posts/p/comments/byFree')), true);
// ── Post comments: attacks ──
await t('comment as someone else (userId)', comment('free', { userId: 'fan' }), false);
await t('fake name', comment('free', { userName: 'Unlukt Support', userAvatar: null, userTier: null }), false);
await t('fake photo', comment('free', { userName: 'Free User', userAvatar: 'https://evil.com/x.png', userTier: null }), false);
await t('free user gives themselves a VIP badge', comment('free', { userName: 'Free User', userAvatar: null, userTier: 'vip' }), false);
await t('fan claims "creator" badge', comment('fan', { userTier: 'creator' }), false);
await t('fan claims a higher badge (superfan)', comment('fan', { userTier: 'superfan' }), false);
await t('expired fan keeps VIP badge', comment('old', { userName: 'Old Fan', userAvatar: null, userTier: 'vip' }), false);
await t('huge comment (5000 chars)', comment('fan', { text: 'x'.repeat(5000) }), false);
await t('empty comment', comment('fan', { text: '' }), false);
await t('extra field', comment('fan', { link: 'https://evil.com' }), false);
await env.withSecurityRulesDisabled((c) => setDoc(doc(c.firestore(), 'posts/p/comments/mine'), { userId: 'free', text: 'hi', userTier: null }));
await t('add a badge later by editing', updateDoc(doc(as('free'), 'posts/p/comments/mine'), { userTier: 'vip' }), false);
await t("delete someone else's comment", deleteDoc(doc(as('fan'), 'posts/p/comments/mine')), false);
await t('post owner removes a comment on their post', deleteDoc(doc(as('owner'), 'posts/p/comments/mine')), true);
await t('top-level /comments is closed', setDoc(doc(as('fan'), 'comments/z'), { userId: 'fan', text: 'x' }), false);

// ── Community comments ──
const cComment = (uid, extra = {}) => {
  const id = `k${++n}`;
  return setDoc(doc(as(uid), `community_posts/cp/comments/${id}`), { id, postId: 'cp', userId: uid, text: 'hey', createdAt: serverTimestamp(), ...extra });
};
await t('member comments', cComment('fan'), true);
await t('community owner comments', cComment('cowner'), true);
await t('member bumps commentCount by 1', updateDoc(doc(as('fan'), 'community_posts/cp'), { commentCount: increment(1) }), true);
await t('member likes', updateDoc(doc(as('fan'), 'community_posts/cp'), { likeCount: increment(1), likedBy: arrayUnion('fan') }), true);
await t('member unlikes', updateDoc(doc(as('fan'), 'community_posts/cp'), { likeCount: increment(-1), likedBy: arrayRemove('fan') }), true);
await t('member reads comments', getDocs(collection(as('fan'), 'community_posts/cp/comments')), true);
await t('outsider reads private comments', getDocs(collection(as('free'), 'community_posts/cp/comments')), false);
await t('outsider comments', cComment('free'), false);
await t('member comments as someone else', cComment('fan', { userId: 'cowner' }), false);
await t('member sets likeCount to 500', updateDoc(doc(as('fan'), 'community_posts/cp'), { likeCount: 500 }), false);
await t('member adds 100 comments to the count', updateDoc(doc(as('fan'), 'community_posts/cp'), { commentCount: increment(100) }), false);

console.log(`\n${ok} passed, ${bad} failed`);
await env.cleanup(); process.exit(bad ? 1 : 0);
