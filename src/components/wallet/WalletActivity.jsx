// src/components/wallet/WalletActivity.jsx
// Wallet history: every time money went into or out of this wallet — top-ups that were credited,
// purchases (subscriptions, unlocks, tips, calls, live tickets) and refunds — newest first, with
// the balance after each one. Rows come from `transactions`, which only the server writes.

import { useEffect, useMemo, useState } from 'react';
import { collection, query, where, onSnapshot } from 'firebase/firestore';
import { History, ArrowDownLeft, ArrowUpRight, RotateCcw } from 'lucide-react';
import { db } from '../../config/firebase';

const toDate = (ts) => ts?.toDate?.() || (ts?.seconds ? new Date(ts.seconds * 1000) : ts ? new Date(ts) : null);
const money = (n) => `$${Math.abs(Number(n) || 0).toFixed(2)}`;

const KIND = {
  topup: { label: 'Top-up', Icon: ArrowDownLeft, tone: 'text-emerald-600 bg-emerald-50' },
  refund: { label: 'Refund', Icon: RotateCcw, tone: 'text-blue-600 bg-blue-50' },
  debit: { label: 'Purchase', Icon: ArrowUpRight, tone: 'text-gray-600 bg-gray-100' },
};
const PURCHASE_LABEL = {
  subscription: 'Subscription', tip: 'Tip', post: 'Post unlock', unlock: 'Unlock', ppv: 'Message unlock',
  call: 'Call booking', live: 'Live stream', community: 'Community',
};

const PAGE = 20;

export default function WalletActivity({ userId }) {
  const [rows, setRows] = useState(null);   // null = still loading
  const [failed, setFailed] = useState(false);
  const [shown, setShown] = useState(PAGE);

  useEffect(() => {
    if (!userId) return undefined;
    setRows(null);
    setFailed(false);
    // Sorted here, not in the query, so no extra database index is needed
    return onSnapshot(
      query(collection(db, 'transactions'), where('userId', '==', userId)),
      (snap) => setRows(snap.docs.map((d) => ({ id: d.id, ...d.data() }))),
      (err) => { console.error('Wallet history failed to load:', err?.code || err); setFailed(true); setRows([]); },
    );
  }, [userId]);

  const items = useMemo(() => (rows || [])
    .map((r) => {
      const amount = Number(r.amount) || 0;
      const kind = KIND[r.type] ? r.type : amount >= 0 ? 'topup' : 'debit';
      return {
        id: r.id,
        kind,
        amount,
        title: r.description || PURCHASE_LABEL[r.contentType] || KIND[kind].label,
        date: toDate(r.createdAt),
        balanceAfter: r.balanceAfter != null ? Number(r.balanceAfter) : null,
      };
    })
    .sort((a, b) => (b.date?.getTime() || Date.now()) - (a.date?.getTime() || Date.now())), [rows]);

  return (
    <div className="bg-white border border-gray-200 rounded-2xl p-4 sm:p-5">
      <div className="flex items-center gap-2 mb-3">
        <History className="w-5 h-5 text-rose-500" />
        <p className="text-sm font-bold text-gray-900">Wallet history</p>
      </div>

      {rows === null ? (
        <p className="text-sm text-gray-500 py-4 text-center">Loading…</p>
      ) : failed ? (
        <p className="text-sm text-red-600 py-4 text-center">Could not load your history. Check your connection and reopen this page.</p>
      ) : items.length === 0 ? (
        <p className="text-sm text-gray-500 py-4 text-center">Nothing yet. Top-ups and everything you buy will be listed here.</p>
      ) : (
        <>
          <ul className="divide-y divide-gray-100">
            {items.slice(0, shown).map((it) => {
              const { Icon, tone, label } = KIND[it.kind];
              const incoming = it.amount >= 0;
              return (
                <li key={it.id} className="flex items-center gap-3 py-2.5">
                  <span className={`w-9 h-9 rounded-lg flex items-center justify-center flex-shrink-0 ${tone}`}>
                    <Icon className="w-4 h-4" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-semibold text-gray-900 truncate">{it.title}</p>
                    <p className="text-xs text-gray-500">
                      {label}{it.date ? ` · ${it.date.toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}` : ''}
                    </p>
                  </div>
                  <div className="text-right flex-shrink-0 tabular-nums">
                    <p className={`text-sm font-bold ${incoming ? 'text-emerald-600' : 'text-gray-900'}`}>
                      {incoming ? '+' : '−'}{money(it.amount)}
                    </p>
                    {it.balanceAfter != null && (
                      <p className="text-[11px] text-gray-400">Balance {money(it.balanceAfter)}</p>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
          {items.length > shown && (
            <button type="button" onClick={() => setShown((n) => n + PAGE)}
              className="mt-3 w-full py-2 rounded-xl border border-gray-200 text-sm font-semibold text-gray-700 hover:bg-gray-50 transition">
              Show more
            </button>
          )}
        </>
      )}
    </div>
  );
}
