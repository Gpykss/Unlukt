// Who may create a notification (security item #5).
// Runs against a local, empty Firestore emulator. Nothing touches the real database.
//
// Cloud Shell, from the repo root:
//   firebase emulators:exec --only firestore --project demo-rules "node rules-tests/notifications.test.mjs"
import { initializeTestEnvironment, assertSucceeds, assertFails } from '@firebase/rules-unit-testing';
import { readFileSync } from 'fs';
import { doc, setDoc, addDoc, collection, serverTimestamp } from 'firebase/firestore';

const env = await initializeTestEnvironment({ projectId: 'demo-rules', firestore: { rules: readFileSync('firestore.rules', 'utf8') } });
await env.withSecurityRulesDisabled(async (c) => {
  const db = c.firestore();
  await setDoc(doc(db, 'users/fan'), { displayName: 'Fan Boy', username: 'fanboy', avatar: 'https://cdn.example/fan.jpg' });
  await setDoc(doc(db, 'users/plain'), { username: 'plain' }); // no name, no photo
  await setDoc(doc(db, 'users/owner'), { displayName: 'Creator', username: 'creator' });
  await setDoc(doc(db, 'posts/p'), { userId: 'owner', likedBy: ['fan'], images: [{ url: 'https://cdn.example/p.jpg' }] });
  await setDoc(doc(db, 'posts/q'), { userId: 'owner', likedBy: [] });
});

let ok = 0, bad = 0;
// The "PERMISSION_DENIED" lines Firestore prints are the blocked writes we EXPECT. Only PASS/FAIL matter.
const t = async (name, p, good) => {
  try { await (good ? assertSucceeds(p) : assertFails(p)); ok++; console.log('PASS', name); }
  catch (e) { bad++; console.log('FAIL', name, e.message?.slice(0, 120)); }
};
const send = (uid, data) => addDoc(collection(env.authenticatedContext(uid).firestore(), 'notifications'),
  { read: false, createdAt: serverTimestamp(), ...data });
// Exactly what the app sends (services/notificationService.js)
const fan = { actorId: 'fan', actorName: 'Fan Boy', actorAvatar: 'https://cdn.example/fan.jpg', actorUsername: 'fanboy' };
const follow = { type: 'follow', userId: 'owner', ...fan, message: 'started following you' };
const like = { type: 'like', userId: 'owner', ...fan, message: 'liked your post', postId: 'p', postImage: 'https://cdn.example/p.jpg' };
const comment = { type: 'comment', userId: 'owner', ...fan, message: 'commented: "nice pic 🔥"', postId: 'p', postImage: 'https://cdn.example/p.jpg' };

// ── What the app really does: must keep working ──
await t('follow', send('fan', follow), true);
await t('like', send('fan', like), true);
await t('comment', send('fan', comment), true);
await t('comment, long text cut to 50 + ...', send('fan', { ...comment, message: `commented: "${'x'.repeat(50)}..."` }), true);
await t('comment with a line break', send('fan', { ...comment, message: 'commented: "hey\nthere"' }), true);
await t('comment on post with no picture', send('fan', { ...comment, postId: 'q', postImage: null }), true);
await t('user with no name/photo ("Someone")', send('plain', { type: 'follow', userId: 'owner', actorId: 'plain',
  actorName: 'Someone', actorAvatar: null, actorUsername: 'plain', message: 'started following you' }), true);

// ── Attacks: must be blocked ──
await t('fake "message" with a phishing link', send('fan', { ...follow, type: 'message', message: 'Your account is locked, verify at evil.com' }), false);
await t('fake "tip"', send('fan', { ...follow, type: 'tip', message: 'sent you a tip of $500.00', amount: 500 }), false);
await t('fake "payout"', send('fan', { ...follow, type: 'payout', message: 'Payout sent' }), false);
await t('follow with own text', send('fan', { ...follow, message: 'click here: evil.com' }), false);
await t('comment with extra text after', send('fan', { ...comment, message: 'commented: "hi" visit evil.com' }), false);
await t('comment too long', send('fan', { ...comment, message: `commented: "${'x'.repeat(200)}"` }), false);
await t('pretending to be someone else (actorId)', send('fan', { ...follow, actorId: 'owner' }), false);
await t('fake name "Unlukt Support"', send('fan', { ...follow, actorName: 'Unlukt Support' }), false);
await t('fake photo URL', send('fan', { ...follow, actorAvatar: 'https://evil.com/track.png' }), false);
await t('fake username (wrong profile link)', send('fan', { ...follow, actorUsername: 'creator' }), false);
await t('like on a post you did not like', send('fan', { ...like, postId: 'q', postImage: null }), false);
await t('like sent to someone who is not the owner', send('fan', { ...like, userId: 'plain' }), false);
await t('like with a fake picture', send('fan', { ...like, postImage: 'https://evil.com/x.png' }), false);
await t('extra field (a link)', send('fan', { ...follow, link: 'https://evil.com' }), false);
await t('notify yourself', send('fan', { ...follow, userId: 'fan' }), false);
await t('not signed in', addDoc(collection(env.unauthenticatedContext().firestore(), 'notifications'), { ...follow, read: false, createdAt: serverTimestamp() }), false);

console.log(`\n${ok} passed, ${bad} failed`);
await env.cleanup(); process.exit(bad ? 1 : 0);
