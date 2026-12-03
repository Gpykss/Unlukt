# Unlukt backend (Python)

The whole Unlukt backend in Python on Firebase Cloud Functions. The React app is unchanged; it
calls the same functions by the same names. This guide explains how it works, from a button
in the app to a row in the database, so you can explain it in an interview.

---

## 1. The big picture

```
 React app (browser)                         Firebase (Google Cloud)
 ───────────────────                         ────────────────────────────────────────────
 Tip button ──httpsCallable("spend")──────▶  main.py  spend()         ← checks login
                                               │
                                               ▼
                                             unlukt/money.py tip()      ← real price, rules
                                               │  one Firestore transaction
                                               ▼
                                             Firestore: user_balances, creator_balances,
                                                        ledger, transactions, notifications
 ◀──────────────── { tipId, balanceAfter } ───┘
```

There are four kinds of function in `main.py`:

| Kind | How it starts | Examples |
|---|---|---|
| **Callable** `@https_fn.on_call` | The app calls `httpsCallable(functions, "spend")(data)`. Firebase checks who is signed in and gives us `req.auth.uid`. | `spend`, `refund`, `unlock`, `getMedia`, `requestPayout` |
| **HTTP** `@https_fn.on_request` | A plain `fetch(url)`. We read the `Authorization: Bearer <token>` header ourselves. Used for webhooks from other companies and file uploads. | `getAgoraToken`, `createPayment`, `nowpaymentsWebhook`, `uploadToBunny` |
| **Firestore trigger** `@firestore_fn.on_document_…` | A document is created / changed. Nobody is waiting for an answer. | `protectPostMedia`, `onUserUpdated`, `onSubscriptionChange` |
| **Schedule** `@scheduler_fn.on_schedule` | A timer. | `refundNoShowCalls` (every 15 min), `subscriptionExpiryReminder` (every 6 h) |

**Rule of thumb:** `main.py` is the front door (who is calling, what did they send), and
`unlukt/` is the business logic. Each `unlukt/` module receives the database as a parameter
(`db`), which is what makes it testable with a fake database.

## 2. Folder map

```
functions-py/
  main.py              every Cloud Function (thin)
  unlukt/
    common.py          errors, JS-compatible rounding, time, Firestore transaction helpers
    ledger_math.py     pure maths: 80/20, 90/10, 80/5/15 splits; balanced ledger check
    pricing.py         server-side prices (calls, subscriptions, lives)
    ledger.py          unlock post / PPV message, crypto top-up, payouts
    money.py           tips, call bookings + refunds, subscriptions, communities, live payments
    agora.py           who may join a call / live; Agora tokens; live tickets
    media.py           paid media: hide behind blurred previews, give buyers signed links
    bunny.py           sign expiring CDN links
    payments.py        NowPayments invoice + webhook signature
    uploads.py         upload checks + PUT to Bunny storage
    emails.py          email templates + Resend API
    accounts.py        verify login tokens, admin check, private emails
    rate_limit.py      "max N per minute" guard
    ambassador.py      first 50 approved creators become Ambassadors
    sources.py         ?src= sign-up report
    jobs.py            scheduled jobs
  tests/               pytest + an in-memory fake Firestore
  requirements.txt     packages to install
  .env.example         settings (copy to .env)
  CUTOVER.md           how to switch from Node to Python
```

## 3. Follow one request end to end: a $10 tip

**Frontend** (`src/services/payService.js`):
```js
const fn = httpsCallable(functions, fnName('spend'));
await fn({ kind: 'tip', creatorId, amount: 10, requestId });
```
`requestId` is a random id made once per tap. If the network drops and the app retries, the
same id is sent again.

**Front door** (`main.py → spend`):
1. `signed_in(req)` — no login → error `unauthenticated`.
2. Look up `kind` in the `SPEND` table → `money.tip`.
3. Rate limit: max 60 payments a minute per user.

**Business logic** (`unlukt/money.py → tip`):
1. `prior()` — was this `requestId` already processed? Then return the first answer. **No
   double charge** (this is called *idempotency*).
2. Validate: amount between $1 and $10,000, creator exists.
3. `once(db, tx_id, work)` runs `work` inside **one Firestore transaction**:
   - `prepare_sale` (reads): who gets what (`ledger.resolve_split`) and the fan's balance.
     Not enough money → error, nothing written.
   - `write_sale` (writes): debit the fan, credit the creator, ledger document, wallet history
     row, referral commission, fan stats.
4. Return `{tipId, amount, balanceAfter}` → the app shows the new balance.

**Why a transaction?** Two taps at the same moment would both read "$15" and both spend $10.
Inside a transaction Firestore notices the second one read a balance that changed, and runs it
again with the new balance — which is now too low, so it fails cleanly.

## 4. The money model in one minute

All ledger amounts are **integer cents** (`1000` = $10). Floats are never used for money in the
ledger because `0.1 + 0.2 != 0.3` in floating point.

| Creator | Creator | Ambassador | Platform |
|---|---|---|---|
| Normal | 80% | – | 20% |
| Ambassador (first 50 approved) | 90% | – | 10% |
| Referred by an ambassador (1st year) | 80% | 5% | 15% |

The platform fee is rounded **down**, the creator gets the rest, so `fee + net == gross` always.

Every sale writes a `ledger/{txId}` document with **lines that add up to zero** (double-entry
bookkeeping):

```
fan:abc                -1000
creator:xyz:available   +800
platform:revenue        +200
                       -----
                           0   ← ledger_math.assert_balanced() checks this before writing
```

### Interview story: the rounding bug that wasn't

Python's `round(4.995 * 100)` gives `499` (it rounds halves to the even number), but
JavaScript's `Math.round` gives `500`. The app (JavaScript) showed $5.00 for a 50%-off $9.99
subscription; a naive Python port would charge $4.99 and the "price changed" check would fire.
`common.js_round` copies JavaScript's rule, and a test (`test_subscription_discount_and_js_rounding`)
locks it in.

## 5. Security ideas worth knowing

- **Never trust the client's price.** The app sends *what* (a 30-min video call); the server
  computes the price (`pricing.py`). `expectedPrice` is only used to say "the price changed".
- **Who gets paid comes from the server's data.** A PPV unlock pays the message's `senderId`,
  never a `creatorId` the browser wrote on the conversation.
- **Paid media never sits in a public document.** Real URLs live in `mediaPrivate/*` (no client
  can read it). Buyers get links signed with HMAC that expire in an hour (`bunny.py`).
- **Webhooks are verified.** NowPayments signs each message with HMAC-SHA512; we recompute the
  signature and compare with `hmac.compare_digest` (constant time). The credited amount comes
  from the signed message, not from the payment document the buyer's browser created.
- **Rate limits** on payments, uploads, emails.
- **Secrets** (Agora certificate, Bunny password, API keys) are in Google Secret Manager, read
  with `SecretParam(...).value` — never in the code or in `VITE_` variables.

## 6. Video calls and lives (Agora) — and the drop-out fix

`getAgoraToken` decides who may join (`agora.py`) and signs a token valid for **1 hour**.

The bug: lives never renewed that token, so every live viewer was cut off after an hour, and
paid viewers' tickets ended with no warning. The fix:
1. The app listens for Agora's `token-privilege-will-expire` event and asks for a new token with
   `noPurchase: true`. The server renews it — but **never charges** on an automatic refresh; if
   the paid ticket ran out it answers `402 TICKET_EXPIRED`.
2. Five minutes before a paid ticket ends, the app shows **"Keep watching"**. That sends
   `renewTicket: true`; the server buys one more hour **added on top of the running ticket**,
   so no minutes are lost. The ticket ID is tied to the ticket being extended, so a double
   tap is charged once.

## 7. Run it on your computer

```bash
cd functions-py
python -m venv venv
venv\Scripts\activate            # Windows   (Mac/Linux: source venv/bin/activate)
pip install -r requirements-dev.txt
python -m pytest -q              # 53 tests, < 1 second, no internet or Firebase needed
```

The tests use `tests/fake_firestore.py`, a small in-memory database with the same API as the
real client. That's why every `unlukt/` function takes `db` as a parameter.

## 8. Deploy (side by side with Node)

```bash
cd functions-py
copy .env.example .env           # then fill BUNNY_TOKEN_KEY if Node had one
cd ..
firebase deploy --only functions:python
```

This publishes the Python callables and HTTP endpoints as `py_spend`, `py_getAgoraToken`, …
next to the Node ones. Triggers and schedules stay on Node until cutover. To use the Python
backend from the app:

```bash
# .env.local in the React project
VITE_BACKEND=python
npm run dev
```

Everything the app calls goes to `py_…` (see `fnName` / `fnUrl` in `src/config/firebase.js`).
Normal users on the live site keep using Node. When testing is done, follow `CUTOVER.md`.

## 9. Questions you might get

- **"Why Firestore transactions and not just updates?"** Read-then-write races (two purchases at
  once). Transactions retry when data changed underneath.
- **"How do you prevent double charges?"** Deterministic transaction IDs (`tip_<uid>_<requestId>`,
  `unlock_<message>_<fan>`): a retry finds the existing ledger entry and returns its result.
- **"What happens if the email fails after a refund?"** Notifications are sent *after* the
  transaction, and failures are logged, never undoing the money movement.
- **"How would you scale the creator balance document?"** Sharded counters —
  `creatorEarnings/{id}/shards/0..9` — so many sales at once don't fight over one document.
- **"Why move to Python?"** Clearer for me to read and explain; same Firebase hosting, no extra
  servers; the logic is split into small testable modules with 53 tests.
