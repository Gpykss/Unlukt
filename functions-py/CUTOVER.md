# Switching from the Node backend to the Python backend

## Before you start (one time)

1. Install Python 3.12 on your computer (the Firebase runtime is `python312`).
2. In `functions-py/`: `python -m venv venv`, activate it, `pip install -r requirements-dev.txt`.
   The Firebase CLI needs this `venv` folder to read the Python functions when deploying.
3. `python -m pytest -q` → all tests pass.
4. `copy .env.example .env` and fill `BUNNY_TOKEN_KEY` (same value Node used, if any).
5. The secrets already exist for Node (AGORA_APP_ID, AGORA_APP_CERTIFICATE, BUNNY_STORAGE_PASSWORD,
   NOWPAYMENTS_API_KEY, NOWPAYMENTS_IPN_SECRET, RESEND_API_KEY). Python uses the same ones.

## Phase 1 — side by side (testing day)

```bash
firebase deploy --only functions:python
```
Creates `py_spend`, `py_unlock`, `py_getAgoraToken`, … No triggers, no schedules, no effect on
real users.

Run the app locally with `VITE_BACKEND=python` in `.env.local` and test with test accounts:

- [ ] tip, live tip, live question/request, creator declines request (refund)
- [ ] book a video and a voice call; fan cancels; creator rejects
- [ ] join a call from both sides (token), call ends normally
- [ ] subscribe, try the same plan again (refused), switch plan
- [ ] community join (paid + free)
- [ ] unlock a paid post, unlock a PPV message, open media (getMedia)
- [ ] publish a locked post, send a PPV message (preview is blurred)
- [ ] upload a photo and a video
- [ ] paid live: viewer joins (charged once), waits past the token refresh, "Keep watching"
- [ ] creator payout request; admin approve / reject; admin NGN top-up approve
- [ ] crypto top-up: createPayment opens NowPayments (a small real payment, see note)
- [ ] password reset email, verification email
- [ ] Admin → Sources report

Note: the NowPayments webhook URL is set in your NowPayments dashboard and still points at the
Node `nowpaymentsWebhook`. Leave it there until cutover — both backends credit wallets the same
way and the credit is idempotent per payment.

## Phase 2 — cutover (when everything above passes)

Function names must be free before Python can take them, so the Node functions are removed
first. Do this at a quiet hour; it takes about 5–10 minutes during which calls may fail.

1. Delete the Node functions (the Python `py_*` ones keep running):
   ```bash
   firebase functions:delete spend refund callStatus unlock requestPayout approvePayout rejectPayout claimAmbassador adminTopup sourceStats getMedia publishPost sendPPV getAgoraToken createPayment nowpaymentsWebhook uploadToBunny sendCustomVerification sendSocialWelcomeEmail sendCustomPasswordReset createBunnyUpload requestCoHostStage resolveCoHostRequest onUserCreatedWelcome onKYCSubmitted onKYCDecision onCreatorApproved onWithdrawalRequested onPayoutRequested onWithdrawalDecision protectPostMedia protectMessageMedia onSubscriptionChange subscriptionExpiryReminder refundNoShowCalls --region us-central1 --force
   ```
   (`onUserCreatedWelcome` is in `europe-west1`: run it again for that one with `--region europe-west1`.)
2. In `functions-py/.env` set `PY_CUTOVER=true`.
3. `firebase deploy --only functions:python` → real names, triggers and schedules on.
4. Remove `VITE_BACKEND` from `.env.local` and Vercel (the app now calls the real names, which are Python).
5. Remove the Node codebase from `firebase.json` (the `"source": "functions"` block) so it is
   never deployed again. Keep the `functions/` folder for a while as reference.
6. The old `py_*` functions: at step 3 the CLI sees they are no longer in the Python code and
   asks whether to delete them — answer yes.

## Rolling back

Before step 5 the Node code is untouched: `firebase deploy --only functions:default` brings
it back (delete the Python functions with the same names first, as in step 1).
