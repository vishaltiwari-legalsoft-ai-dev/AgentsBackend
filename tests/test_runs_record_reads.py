"""How the record is read out of Firestore, and what it does when it cannot be.

`list_runs_for_user` has three jobs beyond "return the rows", and each is here
because getting it wrong is invisible in a green suite:

1. **It filters before it orders.** The composite index it wants may not exist,
   and the fallback must carry the same `user_id` filter — a fallback that
   widens the query is a cross-tenant read that only appears in production.

2. **It does not pay for a refusal twice.** Firestore rejects an unindexed
   ordered query *before* running it, so an un-memoised fallback burns a full
   round-trip on every page load. Measured at roughly a second of the 2.3 the
   endpoint took on an empty collection.

3. **It comes back.** Remembering the refusal for ever would mean creating the
   index changes nothing until someone redeploys, so the memo expires.
"""

from __future__ import annotations

from typing import Any

import app  # noqa: F401 - side effect: registers agent roots on sys.path
import pytest
from google.api_core import exceptions as gexc

from app.services import firestore_repo


class FakeQuery:
    """The two shapes of query this module builds, and a count over either."""

    def __init__(self, store: "FakeStore", *, ordered: bool = False) -> None:
        self._store = store
        self._ordered = ordered

    def order_by(self, field: str, direction: Any = None) -> "FakeQuery":
        self._store.ordered_attempts += 1
        return FakeQuery(self._store, ordered=True)

    def limit(self, n: int) -> "FakeQuery":
        self._store.limits.append(n)
        q = FakeQuery(self._store, ordered=self._ordered)
        q._n = n  # type: ignore[attr-defined]
        return q

    def stream(self):
        if self._ordered and not self._store.index_exists:
            raise gexc.FailedPrecondition("The query requires an index.")
        self._store.streams += 1
        rows = self._store.rows
        if self._ordered:
            rows = sorted(rows, key=lambda r: r["created_at"], reverse=True)
        return [FakeDoc(r) for r in rows]

    def count(self) -> "FakeQuery":
        return self

    def get(self):
        return [[type("V", (), {"value": len(self._store.rows)})()]]


class FakeDoc:
    def __init__(self, data: dict) -> None:
        self._data = data
        self.id = data["id"]

    def to_dict(self) -> dict:
        return dict(self._data)


class FakeStore:
    def __init__(self, rows: list[dict], *, index_exists: bool) -> None:
        self.rows = rows
        self.index_exists = index_exists
        self.filters: list[tuple] = []
        self.ordered_attempts = 0
        self.streams = 0
        self.limits: list[int] = []

    # the two objects the repo reaches through
    def collection(self, name: str) -> "FakeStore":
        assert name == "runs"
        return self

    def where(self, filter: Any = None) -> FakeQuery:  # noqa: A002 - Firestore's own kwarg
        self.filters.append((filter.field, filter.op, filter.value))
        return FakeQuery(self)


class Filter:
    def __init__(self, field: str, op: str, value: Any) -> None:
        self.field, self.op, self.value = field, op, value


def _row(i: int, user: str, when: str) -> dict:
    return {"id": f"r{i}", "run_id": f"r{i}", "user_id": user, "created_at": when}


@pytest.fixture()
def store(monkeypatch):
    """Install a fake Firestore and reset the module's index memo."""
    made: dict[str, FakeStore] = {}

    def _install(rows: list[dict], *, index_exists: bool) -> FakeStore:
        s = FakeStore(rows, index_exists=index_exists)
        made["s"] = s
        monkeypatch.setattr(firestore_repo, "_db", lambda: s)
        return s

    monkeypatch.setattr(firestore_repo.firestore, "FieldFilter", Filter)
    monkeypatch.setattr(firestore_repo, "_runs_index_missing_at", None, raising=False)
    yield _install
    monkeypatch.setattr(firestore_repo, "_runs_index_missing_at", None, raising=False)


def test_the_ordered_read_is_used_when_the_index_exists(store) -> None:
    s = store([_row(1, "u1", "2026-08-01"), _row(2, "u1", "2026-08-03")], index_exists=True)

    rows = firestore_repo.list_runs_for_user("u1", limit=10)

    assert [r["id"] for r in rows] == ["r2", "r1"]
    assert s.ordered_attempts == 1
    assert s.filters == [("user_id", "==", "u1")]


def test_the_fallback_carries_the_same_user_filter(store) -> None:
    """A fallback that widened the query would be a cross-tenant read that only
    ever appears in production, where the index is the thing that is missing."""
    s = store([_row(1, "u1", "2026-08-01"), _row(2, "u1", "2026-08-05")], index_exists=False)

    rows = firestore_repo.list_runs_for_user("u1", limit=10)

    assert [r["id"] for r in rows] == ["r2", "r1"], "sorted in process, newest first"
    assert s.filters == [("user_id", "==", "u1")], "the filter is not dropped by the fallback"


def test_a_refused_ordered_read_is_not_attempted_again_on_the_next_call(store) -> None:
    s = store([_row(1, "u1", "2026-08-01")], index_exists=False)

    firestore_repo.list_runs_for_user("u1")
    firestore_repo.list_runs_for_user("u1")
    firestore_repo.list_runs_for_user("u1")

    assert s.ordered_attempts == 1, (
        "Firestore refuses an unindexed ordered query before running it, so "
        "re-attempting it burns a round-trip on every page load"
    )


def test_the_memo_expires_so_creating_the_index_takes_effect(store, monkeypatch) -> None:
    s = store([_row(1, "u1", "2026-08-01")], index_exists=False)
    firestore_repo.list_runs_for_user("u1")
    assert s.ordered_attempts == 1

    # The index is built. Without an expiry the process would keep falling back
    # until someone redeployed it.
    clock = [0.0]
    monkeypatch.setattr(firestore_repo.time, "monotonic", lambda: clock[0])
    firestore_repo._runs_index_missing_at = 0.0
    s.index_exists = True

    clock[0] = firestore_repo._RUNS_INDEX_RETRY_SECONDS - 1
    firestore_repo.list_runs_for_user("u1")
    assert s.ordered_attempts == 1, "still inside the retry window"

    clock[0] = firestore_repo._RUNS_INDEX_RETRY_SECONDS + 1
    firestore_repo.list_runs_for_user("u1")
    assert s.ordered_attempts == 2, "the window passed, so the fast path is tried again"


def test_a_caller_with_no_id_reads_nothing_at_all(store) -> None:
    """An unauthenticated-shaped caller must not fall through to a bare
    collection read. `[]` here is a refusal, not an empty result."""
    s = store([_row(1, "u1", "2026-08-01")], index_exists=True)

    assert firestore_repo.list_runs_for_user("") == []
    assert s.streams == 0 and s.filters == []


# --------------------------------------------------------------------------- #
# list_runs_page — the keyset list (2026-12-10)
# --------------------------------------------------------------------------- #
# The filter is the query's, never the caller's: agent (and user, for the
# caller's own record) go to Firestore as equality filters, the order is
# (created_at DESC, __name__ DESC), and a page resumes strictly after its
# cursor. There is NO unordered fallback: a missing index is raised, so the
# route can answer 503 with a code instead of a partial or empty list.


class PageQuery:
    """A query that records its shape and serves the rows a real index would."""

    def __init__(self, db: "PageDB", spec: dict | None = None) -> None:
        self.db = db
        self.spec = spec or {"filters": [], "orders": [], "after": None,
                             "select": None, "limit": None}

    def _with(self, **change: Any) -> "PageQuery":
        return PageQuery(self.db, {**self.spec, **change})

    def where(self, filter: Any = None) -> "PageQuery":  # noqa: A002
        return self._with(filters=[*self.spec["filters"], (filter.field, filter.op, filter.value)])

    def order_by(self, field: str, direction: Any = None) -> "PageQuery":
        return self._with(orders=[*self.spec["orders"], (field, direction)])

    def start_after(self, values: dict) -> "PageQuery":
        return self._with(after=dict(values))

    def select(self, fields: list[str]) -> "PageQuery":
        return self._with(select=list(fields))

    def limit(self, n: int) -> "PageQuery":
        return self._with(limit=n)

    def stream(self, timeout: Any = None):
        self.db.asked.append(dict(self.spec, timeout=timeout))
        if self.db.fail:
            raise self.db.fail.pop(0)
        rows = [r for r in self.db.rows
                if all(r.get(f) == v for f, op, v in self.spec["filters"] if op == "==")]
        rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        if self.spec["after"]:
            key = (self.spec["after"]["created_at"], self.spec["after"]["__name__"])
            rows = [r for r in rows if (r["created_at"], r["id"]) < key]
        return [FakeDoc(r) for r in rows[: self.spec["limit"]]]


class PageDB:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.asked: list[dict] = []
        self.fail: list[BaseException] = []

    def collection(self, name: str) -> PageQuery:
        assert name == "runs"
        return PageQuery(self)


@pytest.fixture()
def page_db(monkeypatch):
    def _install(rows: list[dict]) -> PageDB:
        db = PageDB(rows)
        monkeypatch.setattr(firestore_repo, "_db", lambda: db)
        return db

    monkeypatch.setattr(firestore_repo.firestore, "FieldFilter", Filter)
    return _install


def _run(i: int, user: str, agent: str, when: str) -> dict:
    return {"id": f"r{i:03d}", "user_id": user, "agent_id": agent, "created_at": when,
            "session_id": "s-secret", "usage": {"tokens": 9}}


def test_a_page_filters_user_and_agent_in_the_query(page_db) -> None:
    db = page_db([_run(1, "u1", "a10", "2026-11-01"), _run(2, "u1", "a6", "2026-12-01"),
                  _run(3, "u2", "a10", "2026-11-02")])

    rows, more = firestore_repo.list_runs_page(user_id="u1", agent_id="a10", size=10)

    assert [r["id"] for r in rows] == ["r001"] and more is False
    spec = db.asked[0]
    assert spec["filters"] == [("user_id", "==", "u1"), ("agent_id", "==", "a10")]
    assert [f for f, _ in spec["orders"]] == ["created_at", "__name__"]
    assert spec["limit"] == 11, "asks one past the page to learn whether another exists"
    assert spec["timeout"] == firestore_repo._RUNS_READ_TIMEOUT_S
    # projected: a row's session id and model usage never leave Firestore
    assert "session_id" not in spec["select"] and "usage" not in spec["select"]


def test_the_team_page_has_no_user_filter_at_all(page_db) -> None:
    db = page_db([_run(1, "cron", "a10", "2026-11-01"), _run(2, "u2", "a10", "2026-11-02")])

    rows, _ = firestore_repo.list_runs_page(user_id=None, agent_id="a10", size=10)

    assert [r["id"] for r in rows] == ["r002", "r001"]
    assert db.asked[0]["filters"] == [("agent_id", "==", "a10")]


def test_pages_resume_after_their_cursor_with_nothing_repeated_or_skipped(page_db) -> None:
    page_db([_run(i, "u1", "a10", f"2026-11-{i:02d}") for i in range(1, 8)])

    seen: list[str] = []
    after = None
    while True:
        rows, more = firestore_repo.list_runs_page(user_id="u1", agent_id="a10", size=3, after=after)
        seen += [r["id"] for r in rows]
        if not more:
            break
        cursor = firestore_repo.encode_runs_cursor(rows[-1]["created_at"], rows[-1]["id"])
        after = firestore_repo.decode_runs_cursor(cursor)

    assert seen == [f"r{i:03d}" for i in range(7, 0, -1)]


def test_a_missing_index_is_raised_never_answered_with_an_empty_page(page_db) -> None:
    db = page_db([_run(1, "u1", "a10", "2026-11-01")])
    db.fail = [gexc.FailedPrecondition("The query requires an index. You can create it here: https://x")]

    with pytest.raises(firestore_repo.RunsIndexMissing) as raised:
        firestore_repo.list_runs_page(user_id="u1", agent_id="a10", size=5)

    assert raised.value.needed == "runs (user_id ASC, agent_id ASC, created_at DESC)"
    assert len(db.asked) == 1, "no unordered fallback read behind the refusal"


def test_a_cold_channel_timeout_is_retried_once_and_a_second_failure_is_none(page_db) -> None:
    db = page_db([_run(1, "u1", "a10", "2026-11-01")])
    db.fail = [gexc.DeadlineExceeded("cold")]
    rows, _ = firestore_repo.list_runs_page(user_id="u1", agent_id="a10", size=5)
    assert [r["id"] for r in rows] == ["r001"] and len(db.asked) == 2

    db.fail = [gexc.DeadlineExceeded("cold"), gexc.DeadlineExceeded("still")]
    assert firestore_repo.list_runs_page(user_id="u1", agent_id="a10", size=5) is None


def test_a_page_for_an_empty_user_id_reads_nothing(page_db) -> None:
    db = page_db([_run(1, "u1", "a10", "2026-11-01")])
    assert firestore_repo.list_runs_page(user_id="", agent_id="a10", size=5) == ([], False)
    assert db.asked == []


@pytest.mark.parametrize("bad", ["", "not-base64!!", "WyJhIl0", "WzEsIDJd"])
def test_a_cursor_this_module_did_not_mint_is_refused(bad) -> None:
    with pytest.raises(ValueError):
        firestore_repo.decode_runs_cursor(bad)
