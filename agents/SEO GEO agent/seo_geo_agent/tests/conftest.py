"""Hard offline guard: these tests must never touch prod Firestore or paid APIs."""
import os
import pathlib
import sys
from types import SimpleNamespace

AGENT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

os.environ["SEO_OFFLINE"] = "1"

import pytest


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("SEO_OFFLINE", "1")
    monkeypatch.setenv("SEO_LOCAL_DIR", str(tmp_path))
    monkeypatch.delenv("SEO_SERPER_API_KEY", raising=False)


@pytest.fixture()
def gsc_connect(monkeypatch):
    """The Search Console connect, configured, against an in-memory grant store.

    Only ``gsc_oauth._online`` is flipped — the brand registry and every other
    SEO document stay on local files under ``SEO_OFFLINE=1`` — and the three
    ``firestore_repo`` grant accessors are replaced, so the root conftest's
    Firestore guard is never reached. Outbound HTTP raises: a test that wants
    Google stubs ``gsc_oauth._exchange`` / ``_sites`` or ``httpx`` itself."""
    import httpx
    from cryptography.fernet import Fernet

    from app.config import settings
    from app.services import firestore_repo
    from seo_geo_agent import gsc_oauth

    key = Fernet.generate_key()
    monkeypatch.setattr(settings, "inbox_google_client_id", "cid", raising=False)
    monkeypatch.setattr(settings, "inbox_google_client_secret", "sec", raising=False)
    monkeypatch.setattr(settings, "inbox_token_key", key.decode(), raising=False)
    monkeypatch.setattr(settings, "app_public_url", "https://console.example", raising=False)
    monkeypatch.setattr(gsc_oauth, "_online", lambda: True)
    monkeypatch.setattr(gsc_oauth, "_sleep", lambda seconds: None)

    store: dict[str, dict] = {}
    monkeypatch.setattr(firestore_repo, "get_gsc_grants",
                        lambda ids: {b: dict(store[b]) for b in ids if b in store})
    monkeypatch.setattr(firestore_repo, "save_gsc_grant",
                        lambda brand_id, grant: store.__setitem__(brand_id, dict(grant)))
    monkeypatch.setattr(firestore_repo, "delete_gsc_grant",
                        lambda brand_id: store.pop(brand_id, None))

    def _no_network(*args, **kwargs):
        raise AssertionError("outbound network attempted from a test")

    monkeypatch.setattr(httpx, "post", _no_network)
    monkeypatch.setattr(httpx, "get", _no_network)
    return SimpleNamespace(store=store, fernet=Fernet(key))


class HistoryFirestore:
    """Just enough Firestore for the SEO history store (``seo_history/…``):
    nested document/collection refs, ``set``, ``create`` (``AlreadyExists`` on
    an existing id) and ``where``/``order_by``/``select``/``limit``/``stream``.
    ``docs`` maps a path tuple — ``("seo_history", brand, "rank_days", day)``
    — to its data; ``queries`` records every query's collection path."""

    def __init__(self):
        self.docs: dict[tuple, dict] = {}
        self.queries: list[tuple] = []

    def collection(self, name):
        return _HistoryQuery(self, (name,))


class _HistorySnap:
    def __init__(self, path, data, fields=None):
        self.id, self.exists = path[-1], data is not None
        self._data = data if fields is None else {k: v for k, v in (data or {}).items() if k in fields}

    def to_dict(self):
        return dict(self._data or {})


class _HistoryDoc:
    def __init__(self, db, path):
        self._db, self._path, self.id = db, path, path[-1]

    def collection(self, name):
        return _HistoryQuery(self._db, self._path + (name,))

    def set(self, data, timeout=None):
        self._db.docs[self._path] = dict(data)

    def create(self, data, timeout=None):
        from google.api_core import exceptions as gexc

        if self._path in self._db.docs:
            raise gexc.AlreadyExists(f"{'/'.join(self._path)} exists")
        self._db.docs[self._path] = dict(data)

    def get(self, timeout=None):
        return _HistorySnap(self._path, self._db.docs.get(self._path))


class _HistoryQuery:
    _OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, "==": lambda a, b: a == b,
            ">": lambda a, b: a > b, "<": lambda a, b: a < b}

    def __init__(self, db, path, filters=(), order=None, fields=None, limit=None):
        self._db, self._path = db, path
        self._filters, self._order, self._fields, self._limit = filters, order, fields, limit

    def _with(self, **change):
        args = {"filters": self._filters, "order": self._order, "fields": self._fields,
                "limit": self._limit, **change}
        return _HistoryQuery(self._db, self._path, **args)

    def document(self, doc_id):
        return _HistoryDoc(self._db, self._path + (doc_id,))

    def where(self, filter):  # noqa: A002 - Firestore's own keyword
        return self._with(filters=self._filters + ((filter.field_path, filter.op_string, filter.value),))

    def order_by(self, field, direction="ASCENDING"):
        return self._with(order=(field, direction))

    def select(self, fields):
        return self._with(fields=set(fields))

    def limit(self, n):
        return self._with(limit=n)

    def stream(self, timeout=None):
        self._db.queries.append(self._path)
        depth = len(self._path) + 1
        rows = [(p, d) for p, d in self._db.docs.items() if len(p) == depth and p[:-1] == self._path]
        for field, op, value in self._filters:
            rows = [(p, d) for p, d in rows if field in d and self._OPS[op](d[field], value)]
        if self._order:
            field, direction = self._order
            rows.sort(key=lambda pd: pd[1].get(field), reverse=direction == "DESCENDING")
        if self._limit is not None:
            rows = rows[: self._limit]
        return [_HistorySnap(p, d, self._fields) for p, d in rows]


@pytest.fixture()
def seo_history(monkeypatch):
    """The permanent SEO history switched on, against an in-memory Firestore.

    Only the history is online: ``firestore_repo._db`` is the fake and
    ``competitors.history_enabled`` answers True, while every ``seo_geo`` doc
    (the rolling ``ranks-{brand}``, ``run-{brand}``) stays on local files under
    ``SEO_OFFLINE=1``. Returns the fake, whose ``docs`` a test reads."""
    from app.services import firestore_repo
    from seo_geo_agent import competitors

    db = HistoryFirestore()
    monkeypatch.setattr(firestore_repo, "_db", lambda: db)
    monkeypatch.setattr(competitors, "history_enabled", lambda: True)
    return db
