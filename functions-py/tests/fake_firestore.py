"""A small in-memory stand-in for Firestore, for tests.

It copies the parts of the google-cloud-firestore API the backend uses — documents, collections,
simple where() queries, transactions (reads before writes, all-or-nothing), batches, merge sets —
and understands the real sentinels (Increment, SERVER_TIMESTAMP, ArrayUnion, DELETE_FIELD).
So the production code runs unchanged against it; only the database is pretend.
"""

from __future__ import annotations

import copy
import itertools
import random
import string
from datetime import datetime, timezone

from google.cloud.firestore_v1.transforms import ArrayUnion, Increment

from unlukt.common import DELETE_FIELD, SERVER_TIMESTAMP, to_millis

_ids = itertools.count(1)


def _new_id() -> str:
    return f"id{next(_ids)}" + "".join(random.choices(string.ascii_lowercase, k=6))


def _apply(current, value):
    """What a single written value becomes once the 'database' applies it."""
    if isinstance(value, Increment):
        return (current if isinstance(current, (int, float)) and not isinstance(current, bool) else 0) + value.value
    if value is SERVER_TIMESTAMP:
        return datetime.now(timezone.utc)
    if isinstance(value, ArrayUnion):
        out = list(current) if isinstance(current, list) else []
        out += [v for v in value.values if v not in out]
        return out
    return copy.deepcopy(value)


def _merge(target: dict | None, src: dict) -> dict:
    out = dict(target or {})
    for k, v in src.items():
        if v is DELETE_FIELD:
            out.pop(k, None)
        elif isinstance(v, dict):
            out[k] = _merge(out.get(k) if isinstance(out.get(k), dict) else {}, v)
        else:
            out[k] = _apply(out.get(k), v)
    return out


class Snapshot:
    def __init__(self, ref, d):
        self.reference = ref
        self.id = ref.id
        self._d = d
        self.exists = d is not None

    def to_dict(self):
        return copy.deepcopy(self._d) if self._d is not None else None


class DocRef:
    def __init__(self, db, path):
        self._db, self.path, self.id = db, path, path.split("/")[-1]

    def collection(self, name):
        return Collection(self._db, f"{self.path}/{name}")

    def get(self):
        return Snapshot(self, self._db.store.get(self.path))

    def set(self, d, merge=False):
        self._db._write(self.path, d, merge)

    def update(self, d):
        self._db._update(self.path, d)

    def delete(self):
        self._db.store.pop(self.path, None)


def _cmp_value(v):
    return to_millis(v) if isinstance(v, datetime) else v


class Query:
    def __init__(self, db, path, filters=(), limit=None):
        self._db, self._path, self._filters, self._limit = db, path, list(filters), limit

    def where(self, *, filter):
        return Query(self._db, self._path, [*self._filters, filter], self._limit)

    def limit(self, n):
        return Query(self._db, self._path, self._filters, n)

    def _match(self, d):
        for f in self._filters:
            x, op, v = _cmp_value(d.get(f.field_path)), f.op_string, f.value
            v = [_cmp_value(i) for i in v] if op == "in" else _cmp_value(v)
            if op == "==":
                ok = x == v
            elif op == "in":
                ok = x in v
            elif x is None:
                ok = False
            elif op == ">":
                ok = x > v
            elif op == ">=":
                ok = x >= v
            elif op == "<":
                ok = x < v
            elif op == "<=":
                ok = x <= v
            else:
                raise NotImplementedError(op)
            if not ok:
                return False
        return True

    def stream(self):
        out = []
        for p, d in list(self._db.store.items()):
            if p.rsplit("/", 1)[0] == self._path and self._match(d):
                out.append(Snapshot(DocRef(self._db, p), d))
        return iter(out[: self._limit] if self._limit else out)

    def get(self):
        return list(self.stream())


class Collection(Query):
    def __init__(self, db, path):
        super().__init__(db, path)
        self.id = path.split("/")[-1]

    def document(self, doc_id=None):
        return DocRef(self._db, f"{self._path}/{doc_id or _new_id()}")

    def add(self, d):
        ref = self.document()
        ref.set(d)
        return None, ref


class Transaction:
    """Buffers writes and applies them only if `work` finishes without raising."""
    is_fake = True

    def __init__(self, db):
        self._db, self._writes, self._wrote = db, [], False

    def get(self, ref_or_query):
        if self._wrote:
            raise AssertionError("Firestore transactions require all reads to be executed before all writes")
        if isinstance(ref_or_query, DocRef):
            return iter([ref_or_query.get()])
        return ref_or_query.stream()

    def set(self, ref, d, merge=False):
        self._wrote = True
        self._writes.append(lambda: self._db._write(ref.path, d, merge))

    def update(self, ref, d):
        self._wrote = True
        self._writes.append(lambda: self._db._update(ref.path, d))

    def delete(self, ref):
        self._wrote = True
        self._writes.append(lambda: self._db.store.pop(ref.path, None))

    def run(self, work):
        self._db.tx_count += 1
        result = work(self)  # raises → nothing applied
        for w in self._writes:
            w()
        return result


class Batch:
    def __init__(self, db):
        self._db, self._ops = db, []

    def set(self, ref, d, merge=False):
        self._ops.append(lambda: self._db._write(ref.path, d, merge))

    def update(self, ref, d):
        self._ops.append(lambda: self._db._update(ref.path, d))

    def commit(self):
        for op in self._ops:
            op()


class FakeDb:
    def __init__(self):
        self.store: dict[str, dict] = {}
        self.tx_count = 0

    # the Firestore client API
    def document(self, path):
        return DocRef(self, path)

    def collection(self, path):
        return Collection(self, path)

    def transaction(self):
        return Transaction(self)

    def batch(self):
        return Batch(self)

    # internals
    def _write(self, path, d, merge):
        self.store[path] = _merge(self.store.get(path) if merge else None, d)

    def _update(self, path, d):
        if path not in self.store:
            raise KeyError(f"update on missing doc {path}")
        self.store[path] = _merge(self.store[path], d)

    # test helpers
    def seed(self, path, d):
        self.store[path] = _merge(None, d)

    def data(self, path):
        d = self.store.get(path)
        return copy.deepcopy(d) if d is not None else None

    def list(self, prefix):
        return [k for k in self.store if k.startswith(prefix)]


def ms_ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)

