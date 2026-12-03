// src/pages/Auth/AuthAction.jsx
// The page that email links open: "Verify Email Address" and "Reset Password".
// Links look like  /auth/action?mode=verifyEmail&oobCode=...  (built by the server, see
// siteActionLink in functions/index.js). The code is checked here, on unlukt.com, because
// Firebase's own link page is refused by the site's API key.

import { useEffect, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { applyActionCode, verifyPasswordResetCode, confirmPasswordReset } from 'firebase/auth';
import { doc, updateDoc } from 'firebase/firestore';
import { CheckCircle, AlertCircle, Loader2, Lock, Eye, EyeOff } from 'lucide-react';
import { auth, db } from '../../config/firebase';
import { consumeNext } from '../../utils/authRedirect';

const linkProblem = (code) => {
  if (code === 'auth/expired-action-code') return 'This link has expired. Ask for a new one.';
  if (code === 'auth/invalid-action-code') return 'This link was already used or is not valid. Ask for a new one.';
  if (code === 'auth/user-disabled') return 'This account has been disabled.';
  if (code === 'auth/network-request-failed') return 'No connection. Check your internet and open the link again.';
  return 'We could not open this link. Ask for a new one.';
};

export default function AuthAction() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const mode = params.get('mode');
  const oobCode = params.get('oobCode');

  const [phase, setPhase] = useState('working'); // working | verified | reset-form | reset-done | error
  const [message, setMessage] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');
  const ran = useRef(false); // a link's code works once — never send it twice

  useEffect(() => {
    if (ran.current) return;
    ran.current = true;
    (async () => {
      if (!oobCode || !['verifyEmail', 'resetPassword'].includes(mode)) {
        setMessage('This link is not complete. Open it again from the email.');
        setPhase('error');
        return;
      }
      try {
        if (mode === 'verifyEmail') {
          await applyActionCode(auth, oobCode);
          // If they are signed in on this device, refresh so the app sees it straight away
          try {
            await auth.authStateReady?.();
            if (auth.currentUser) {
              await auth.currentUser.reload();
              await auth.currentUser.getIdToken(true);
              await updateDoc(doc(db, 'users', auth.currentUser.uid), { emailVerified: true }).catch(() => {});
            }
          } catch { /* verified either way */ }
          setPhase('verified');
        } else {
          setEmail(await verifyPasswordResetCode(auth, oobCode));
          setPhase('reset-form');
        }
      } catch (e) {
        console.error('Email link error:', e?.code || e);
        setMessage(linkProblem(e?.code));
        setPhase('error');
      }
    })();
  }, [mode, oobCode]);

  const saveNewPassword = async (e) => {
    e.preventDefault();
    setFormError('');
    if (password.length < 6) { setFormError('Use at least 6 characters.'); return; }
    if (password !== confirm) { setFormError('The two passwords do not match.'); return; }
    setSaving(true);
    try {
      await confirmPasswordReset(auth, oobCode, password);
      setPhase('reset-done');
    } catch (err) {
      if (err?.code === 'auth/weak-password') setFormError('That password is too weak. Try a longer one.');
      else { setMessage(linkProblem(err?.code)); setPhase('error'); }
    } finally {
      setSaving(false);
    }
  };

  const continueAfterVerify = () => {
    if (auth.currentUser) navigate(consumeNext('/feed'), { replace: true });
    else navigate('/login', { replace: true });
  };

  return (
    <div className="min-h-screen bg-gray-50 flex items-center justify-center px-4 py-10">
      <div className="w-full max-w-md bg-white rounded-2xl shadow-sm border border-gray-200 p-6 sm:p-8 text-center">
        {phase === 'working' && (
          <>
            <Loader2 className="w-10 h-10 text-rose-500 animate-spin mx-auto mb-4" />
            <h1 className="text-xl font-bold text-gray-900">One moment…</h1>
            <p className="text-sm text-gray-500 mt-1">Checking your link.</p>
          </>
        )}

        {phase === 'verified' && (
          <>
            <CheckCircle className="w-12 h-12 text-emerald-500 mx-auto mb-4" />
            <h1 className="text-xl font-bold text-gray-900">Email verified</h1>
            <p className="text-sm text-gray-600 mt-1 mb-6">
              {auth.currentUser ? 'You are all set.' : 'Log in to continue. If Unlukt is open in another tab, it will move on by itself.'}
            </p>
            <button type="button" onClick={continueAfterVerify}
              className="w-full py-3 bg-rose-500 hover:bg-rose-600 text-white rounded-xl font-bold transition">
              {auth.currentUser ? 'Continue' : 'Log in'}
            </button>
          </>
        )}

        {phase === 'reset-form' && (
          <form onSubmit={saveNewPassword} className="text-left">
            <div className="text-center">
              <Lock className="w-10 h-10 text-rose-500 mx-auto mb-3" />
              <h1 className="text-xl font-bold text-gray-900">Choose a new password</h1>
              <p className="text-sm text-gray-500 mt-1 mb-5 break-all">for {email}</p>
            </div>
            <label htmlFor="new-password" className="block text-sm font-semibold text-gray-700 mb-1">New password</label>
            <div className="relative mb-3">
              <input id="new-password" type={showPassword ? 'text' : 'password'} value={password} autoComplete="new-password"
                onChange={(e) => setPassword(e.target.value)}
                className="w-full px-4 py-3 pr-11 border-2 border-gray-200 rounded-xl focus:outline-none focus:border-rose-500" />
              <button type="button" onClick={() => setShowPassword((v) => !v)} aria-label={showPassword ? 'Hide password' : 'Show password'}
                className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400">
                {showPassword ? <EyeOff className="w-5 h-5" /> : <Eye className="w-5 h-5" />}
              </button>
            </div>
            <label htmlFor="confirm-password" className="block text-sm font-semibold text-gray-700 mb-1">Type it again</label>
            <input id="confirm-password" type={showPassword ? 'text' : 'password'} value={confirm} autoComplete="new-password"
              onChange={(e) => setConfirm(e.target.value)}
              className="w-full px-4 py-3 border-2 border-gray-200 rounded-xl focus:outline-none focus:border-rose-500 mb-3" />
            {formError && <p className="text-sm text-red-600 mb-3">{formError}</p>}
            <button type="submit" disabled={saving}
              className="w-full py-3 bg-rose-500 hover:bg-rose-600 disabled:bg-gray-300 text-white rounded-xl font-bold transition flex items-center justify-center gap-2">
              {saving && <Loader2 className="w-4 h-4 animate-spin" />}
              <span>{saving ? 'Saving…' : 'Save new password'}</span>
            </button>
          </form>
        )}

        {phase === 'reset-done' && (
          <>
            <CheckCircle className="w-12 h-12 text-emerald-500 mx-auto mb-4" />
            <h1 className="text-xl font-bold text-gray-900">Password changed</h1>
            <p className="text-sm text-gray-600 mt-1 mb-6">Log in with your new password.</p>
            <button type="button" onClick={() => navigate('/login', { replace: true })}
              className="w-full py-3 bg-rose-500 hover:bg-rose-600 text-white rounded-xl font-bold transition">
              Log in
            </button>
          </>
        )}

        {phase === 'error' && (
          <>
            <AlertCircle className="w-12 h-12 text-amber-500 mx-auto mb-4" />
            <h1 className="text-xl font-bold text-gray-900">This link did not work</h1>
            <p className="text-sm text-gray-600 mt-1 mb-6">{message}</p>
            <div className="grid gap-2">
              {mode === 'resetPassword' ? (
                <button type="button" onClick={() => navigate('/login', { replace: true })}
                  className="w-full py-3 bg-rose-500 hover:bg-rose-600 text-white rounded-xl font-bold transition">
                  Back to login to send a new link
                </button>
              ) : (
                <button type="button" onClick={() => navigate(auth.currentUser ? '/verify-email' : '/login', { replace: true })}
                  className="w-full py-3 bg-rose-500 hover:bg-rose-600 text-white rounded-xl font-bold transition">
                  {auth.currentUser ? 'Send a new verification email' : 'Log in to send a new link'}
                </button>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
