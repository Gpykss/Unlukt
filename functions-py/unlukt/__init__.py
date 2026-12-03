"""Unlukt backend — the business logic behind every Cloud Function.

main.py only receives requests and hands them to the modules in this package:

    common.py       small helpers every module uses (errors, time, Firestore transactions)
    ledger_math.py  pure money maths: fee splits, balanced ledger lines (no database)
    pricing.py      server-side prices for calls, subscriptions and lives (no database)
    ledger.py       PPV/post unlocks, top-ups, payouts — double-entry ledger writes
    money.py        tips, call bookings, subscriptions, communities, live payments, refunds
    ambassador.py   the first 50 approved creators become Ambassadors (keep 90%)
    sources.py      admin report: sign-ups / funded / paying per ?src= link
    bunny.py        signed, expiring CDN links for paid media
    media.py        hide paid media behind blurred previews; hand real links to buyers
    agora.py        who may join which call/live, and the Agora token
    payments.py     NowPayments crypto top-ups (create invoice, verify webhook)
    uploads.py      file uploads to Bunny storage
    emails.py       transactional emails through the Resend API
    rate_limit.py   "max N requests per window" guard, stored in Firestore
    jobs.py         scheduled jobs (subscription reminders, no-show refunds)
"""
