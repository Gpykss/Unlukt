import { initializeApp } from 'firebase/app';
import { getAuth } from 'firebase/auth';
import { getFirestore, initializeFirestore, persistentLocalCache, persistentMultipleTabManager } from 'firebase/firestore';
import { getStorage } from 'firebase/storage';
import { getFunctions } from 'firebase/functions';
import { initializeAppCheck, ReCaptchaEnterpriseProvider } from 'firebase/app-check';
// Remove or comment out analytics import
// import { getAnalytics } from 'firebase/analytics';

const firebaseConfig = {
  apiKey: import.meta.env.VITE_FIREBASE_API_KEY,
  authDomain: import.meta.env.VITE_FIREBASE_AUTH_DOMAIN,
  projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID,
  storageBucket: import.meta.env.VITE_FIREBASE_STORAGE_BUCKET,
  messagingSenderId: import.meta.env.VITE_FIREBASE_MESSAGING_SENDER_ID,
  appId: import.meta.env.VITE_FIREBASE_APP_ID,
  measurementId: import.meta.env.VITE_FIREBASE_MEASUREMENT_ID
};

const app = initializeApp(firebaseConfig);

// App Check: proves requests come from the real Unlukt app (blocks scripts hammering the API).
// Turns on when VITE_APPCHECK_SITE_KEY (reCAPTCHA Enterprise site key) is set in .env.
const appCheckKey = import.meta.env.VITE_APPCHECK_SITE_KEY;
if (appCheckKey) {
  try {
    // Local testing (npm run dev): reCAPTCHA doesn't run on localhost, so App Check uses a debug
    // token instead. The browser console prints one the first time — add it in Firebase console →
    // App Check → Apps → ⋮ → Manage debug tokens (or put a saved one in VITE_APPCHECK_DEBUG_TOKEN).
    if (import.meta.env.DEV) self.FIREBASE_APPCHECK_DEBUG_TOKEN = import.meta.env.VITE_APPCHECK_DEBUG_TOKEN || true;
    initializeAppCheck(app, { provider: new ReCaptchaEnterpriseProvider(appCheckKey), isTokenAutoRefreshEnabled: true });
  } catch (e) {
    console.warn('App Check not started:', e?.message);
  }
}

export const auth = getAuth(app);
// Keep a local copy of data already downloaded (profiles, posts, chats) so reopening the app or a
// page doesn't download it all again — big saving on Nigerian mobile data, and the app still shows
// content during WiFi/network drops. Falls back to memory-only if the browser blocks IndexedDB.
const makeDb = () => {
  try {
    return initializeFirestore(app, {
      localCache: persistentLocalCache({ tabManager: persistentMultipleTabManager() }),
      // Some Nigerian mobile networks/proxies break Firestore's streaming connection
      experimentalAutoDetectLongPolling: true,
    });
  } catch {
    return getFirestore(app);
  }
};
export const db = makeDb();
export const storage = getStorage(app);
export const functions = getFunctions(app, 'us-central1');

// ── Which backend answers: Node (default) or the new Python functions ──────────
// While both backends run side by side, the Python ones are deployed as py_<name>.
// Build or run the app with VITE_BACKEND=python to send every backend call to them.
// After the cutover (Python takes the real names) remove VITE_BACKEND again.
export const BACKEND_PREFIX = import.meta.env.VITE_BACKEND === 'python' ? 'py_' : '';
/** Cloud Function name to call: fnName('spend') → 'spend' or 'py_spend'. */
export const fnName = (name) => BACKEND_PREFIX + name;
export const FUNCTIONS_BASE_URL = import.meta.env.VITE_FIREBASE_FUNCTIONS_URL
  || 'https://us-central1-ogfans-2d4a6.cloudfunctions.net';
/** Full URL of an HTTP function: fnUrl('getAgoraToken'). */
export const fnUrl = (name) => `${FUNCTIONS_BASE_URL}/${fnName(name)}`;
// Remove or comment out analytics export
// export const analytics = getAnalytics(app);

export default app;
