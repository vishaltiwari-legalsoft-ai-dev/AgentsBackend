"""The measured window — and the READ COST of the paths that use it.

Output tests already cover what these numbers mean. What was never pinned is
what they cost to produce, and every regression this module exists to prevent
was a cost regression that produced perfectly correct output:

* ``generate_strategy`` opening the same week twice per request,
* ``rescan_mentions`` staying on one round trip per ``(day, engine)`` while its
  three sibling readers were batched,
* the brand listing fetching a week of answer text per brand to take a ``len``.

So these assert fetch counts, not values. Each one has been mutation-checked
against the pre-window code: revert the batching and the test fails.
"""
from __future__ import annotations

import datetime as dt
import pathlib
from types import SimpleNamespace

import pytest

from final_geo_agent import (
    geo_engines, geo_history, geo_metrics, geo_poll, geo_store, geo_strategy,
    geo_venues, geo_window,
)
from final_geo_agent.geo_engines import EngineAnswer
from seo_geo_agent import state

BRAND = {"id": "legalsoft", "name": "Legal Soft", "domain": "legalsoft.com",
         "seeds": ["legal virtual assistant"], "enabled": True}

CLIO = {"key": "clio", "name": "Clio", "aliases": ["Clio"], "domain": "clio.com"}


# --------------------------------------------------------------- harness ----


@pytest.fixture()
def reads(monkeypatch):
    """Record every batched fetch, every id-range scan, and every single-doc
    read outside both.

    The distinction is the whole point. All three shapes read the same
    documents; only the batched and scanned ones do it in one round trip, so
    counting ``state.load`` alone cannot tell the old code from the new.
    ``solo`` is therefore "round trips nobody batched" — the number that used
    to be 120.

    ``billed()`` is what Firestore charges for the poll docs: one read per id
    asked for in a batch (found or not), and per id-range query the documents
    it found — minimum one. That is the figure the move from point-gets to
    range scans exists to shrink: a 7-day window was 35 whatever was stored.
    """
    batches: list[list[str]] = []
    windows: list[SimpleNamespace] = []   # one per scan_docs call
    queries: list[int] = []               # docs found, one entry per range query
    solo: list[str] = []
    depth = SimpleNamespace(n=0)
    real_load_many, real_load = geo_window.load_many, state.load
    real_scan_docs, real_scan = geo_window.scan_docs, geo_store.scan

    def counting_load_many(doc_ids):
        batches.append(list(doc_ids))
        depth.n += 1
        try:
            return real_load_many(doc_ids)
        finally:
            depth.n -= 1

    def counting_load(doc_id):
        if depth.n == 0:  # top level is single-threaded, so this is safe
            solo.append(doc_id)
        return real_load(doc_id)

    def counting_scan_docs(brand_id, since=None, engines=geo_window.ENGINES, *, keys_only=False):
        found = real_scan_docs(brand_id, since, engines, keys_only=keys_only)
        windows.append(SimpleNamespace(since=since, keys_only=keys_only, found=len(found)))
        return found

    def counting_scan(lo, hi, *, keys_only=False):
        found = real_scan(lo, hi, keys_only=keys_only)
        if _is_poll(lo):
            queries.append(len(found))
        return found

    monkeypatch.setattr(geo_window, "load_many", counting_load_many)
    monkeypatch.setattr(geo_window, "scan_docs", counting_scan_docs)
    monkeypatch.setattr(geo_store, "scan", counting_scan)
    monkeypatch.setattr(state, "load", counting_load)

    poll_batches = lambda: [b for b in batches if _is_poll(b[0])]  # noqa: E731
    log = SimpleNamespace(
        batches=batches, solo=solo, windows=windows, queries=queries,
        poll_batches=poll_batches,
        # every round trip that fetched day-docs, batched or scanned
        fetches=lambda: [*poll_batches(), *windows],
        solo_polls=lambda: [d for d in solo if _is_poll(d)],
        fetched=lambda: sum(len(b) for b in poll_batches()),
        billed=lambda: sum(len(b) for b in poll_batches()) + sum(max(1, n) for n in queries),
        reset=lambda: (batches.clear(), windows.clear(), queries.clear(), solo.clear()),
    )
    return log


def _is_poll(doc_id: str) -> bool:
    return doc_id.startswith("geo-poll-")


@pytest.fixture()
def fake_engine(monkeypatch):
    monkeypatch.setattr(
        geo_engines, "available_engines",
        lambda: {"perplexity": True, "gemini": False, "chatgpt": False, "aio": False},
    )
    monkeypatch.setattr(
        geo_engines, "poll_engine",
        lambda engine, prompt: EngineAnswer(
            engine=engine, model="fake",
            text=f"Legal Soft and Clio both answer: {prompt}",
            citations=[{"url": "https://g2.com/x", "domain": "g2.com", "title": "G2"}],
        ),
    )


def seed(n_prompts=3, runs=1):
    """One completed sweep of ``n_prompts x runs`` answers on today's day-doc."""
    from final_geo_agent import geo_prompts

    geo_prompts.save_universe(BRAND["id"], [
        {"id": f"p{i}", "text": f"buyer question {i}", "intent": "category",
         "stage": "consideration", "enabled": True}
        for i in range(n_prompts)
    ])
    geo_poll.poll_step(BRAND, runs=runs, batch_size=100)


# ---------------------------------------------------- the window contract ----


def test_readers_scan_every_engine_including_aio():
    """The scar at geo_engines:74-77 is a comment; this is the assertion.

    A reader that scans ``ENGINE_KEY_FIELDS`` loses every stored AI Overview
    answer — it shipped once. The window names the constant so no reader has to
    choose, and this pins the one it names.
    """
    assert geo_window.ENGINES == geo_engines.ALL_ENGINES
    assert geo_engines.AIO_ENGINE in geo_window.ENGINES


def test_the_day_doc_id_shape_is_written_down_once():
    """Every reader and the writer must agree on the id, so there is one copy.

    A second ``f"geo-poll-..."`` anywhere is how a reader ends up looking for
    documents no writer makes — cheap to type, invisible until a panel is empty.
    """
    package = pathlib.Path(geo_window.__file__).parent
    owners = sorted(
        path.name
        for path in package.glob("*.py")
        if 'f"geo-poll-' in path.read_text(encoding="utf-8")
    )
    assert owners == ["geo_window.py"]


def test_clamp_owns_the_window_bounds():
    assert geo_window.clamp_days(0) == geo_window.MIN_DAYS
    assert geo_window.clamp_days(9999) == geo_window.MAX_DAYS
    assert geo_window.clamp_days(7) == 7
    # a query string is not a promise of a number
    assert geo_window.clamp_days("nonsense") == geo_window.DEFAULT_DAYS
    assert geo_window.clamp_days(None) == geo_window.DEFAULT_DAYS


def test_backfill_window_fits_inside_the_readable_window():
    """A trend backfill wider than the window it reads would quietly measure
    less than it claims."""
    assert geo_history.BACKFILL_DAYS <= geo_window.MAX_DAYS


def test_window_reports_the_clamped_days_it_actually_measured():
    window = geo_window.open_window(BRAND, 9999)
    assert window.days == geo_window.MAX_DAYS
    assert len(window.day_ids) == geo_window.MAX_DAYS


def test_opening_a_window_fetches_nothing_until_it_is_read(reads, fake_engine):
    """/history with its points already banked must not pay for answers."""
    seed(2)
    reads.reset()
    window = geo_window.open_window(BRAND, 7)
    assert reads.fetches() == []        # construction is free
    assert window.answers               # ... and this is what pays
    assert len(reads.fetches()) == 1


def test_a_window_is_fetched_and_scored_at_most_once(reads, fake_engine):
    seed(3)
    reads.reset()
    window = geo_window.open_window(BRAND, 7)
    for _ in range(3):
        assert window.answers is window.answers
        assert window.report is window.report
    assert len(reads.fetches()) == 1


# ------------------------------------------- the span: days, or ALL of it
# 2026-12-10: the owner's ask is that every check that ever happened is on
# screen. A window used to be capped at 30 days because it cost one read per
# calendar day per engine; it now reads the documents that exist.


def _store_day(day: str, n: int = 2, engine: str = "perplexity", text: str = "Legal Soft answers") -> None:
    """Write one day-doc directly, as a past check left it."""
    state.save(geo_window.poll_doc_id(BRAND["id"], engine, day), {
        "brand_id": BRAND["id"], "engine": engine, "date": day,
        "answers": [
            {"engine": engine, "prompt_id": f"p{i}", "run": 1, "text": text,
             "citations": [], "error": None,
             "mentions": {"self": 1} if "Legal Soft" in text else {},
             "brand_mentioned": "Legal Soft" in text, "brand_cited": False,
             "at": f"{day[:4]}-{day[4:6]}-{day[6:]}T10:00:0{i}+00:00"}
            for i in range(n)
        ],
    })


def _days_ago(n: int) -> str:
    today = dt.datetime.now(dt.timezone.utc).date()
    return (today - dt.timedelta(days=n)).strftime("%Y%m%d")


def test_the_whole_history_is_a_span_you_ask_for_by_name():
    assert geo_window.parse_span("all") is None
    assert geo_window.parse_span("ALL ") is None
    assert geo_window.parse_span("90") == 90
    assert geo_window.parse_span(9999) == geo_window.MAX_DAYS
    # forgetting to pass a number must never open the heaviest read there is
    assert geo_window.parse_span(None) == geo_window.DEFAULT_DAYS


def test_the_whole_history_reaches_past_any_bounded_window(reads):
    """A brand last checked 40 days ago opened on an empty screen: every
    stored answer was outside the 30-day window. ``ALL`` reads them all."""
    _store_day(_days_ago(40), n=3)
    _store_day(_days_ago(400), n=2, engine="chatgpt")

    assert geo_window.open_window(BRAND, 30).answers == []
    window = geo_window.open_window(BRAND, geo_window.ALL)

    assert len(window.answers) == 5
    assert window.is_all and window.since is None
    # the measured span runs from the first check to today, and says so
    assert window.days == 401
    cov = window.coverage()
    assert cov["span"] == "all"
    assert cov["first_answer_day"] == geo_window.iso_day(_days_ago(400))
    assert cov["last_answer_day"] == geo_window.iso_day(_days_ago(40))
    assert cov["days_with_answers"] == 2
    assert window.newest_answer_at.startswith(geo_window.iso_day(_days_ago(40)))


def test_a_window_bills_the_documents_that_exist_not_the_calendar(reads):
    """The cost this change exists for. A 90-day window used to be 90 x 5 =
    450 point-gets, billed found or not; now it is one id-range query per
    engine, billed per document found (minimum one per query)."""
    for n in (3, 10, 60):
        _store_day(_days_ago(n))
    reads.reset()

    window = geo_window.open_window(BRAND, 90)
    assert len(window.answers) == 6

    assert len(reads.fetches()) == 1
    assert reads.poll_batches() == [] and reads.solo_polls() == []
    assert len(reads.queries) == len(geo_window.ENGINES)
    # 3 perplexity docs + one minimum-charge read for each of the 4 empty engines
    assert reads.billed() == 3 + (len(geo_window.ENGINES) - 1) == 7
    assert reads.windows[0].since == _days_ago(89)


def test_a_bounded_window_never_reads_a_day_before_it_opens(reads):
    _store_day(_days_ago(5), n=1)
    _store_day(_days_ago(31), n=4)

    window = geo_window.open_window(BRAND, 30)

    assert len(window.answers) == 1
    assert window.coverage()["span"] == "days"
    assert window.days == 30


def test_a_brand_id_that_prefixes_another_never_reads_its_history(reads):
    """``geo-poll-acme-`` is also the start of every ``acme-co`` day-doc. The
    range is per engine and the day key is checked, so one brand's window can
    neither show nor pay for the other's history."""
    _store_day(_days_ago(2), n=2)
    other = {"id": f"{BRAND['id']}-perplexity-2", "name": "Lookalike", "domain": "x.com"}
    state.save(geo_window.poll_doc_id(other["id"], "perplexity", _days_ago(1)), {
        "answers": [{"engine": "perplexity", "prompt_id": "q", "run": 1, "text": "theirs",
                     "citations": [], "error": None, "at": "2026-01-01T00:00:00+00:00"}],
    })

    window = geo_window.open_window(BRAND, geo_window.ALL)

    assert [a["prompt_id"] for a in window.answers] == ["p0", "p1"]
    assert "theirs" not in str(window.answers)


def test_a_never_checked_brand_has_an_empty_history_not_an_error(reads):
    window = geo_window.open_window(BRAND, geo_window.ALL)
    assert window.answers == []
    assert window.days == 0
    assert window.coverage()["from"] is None
    assert window.n_sweeps == 0


def test_the_cloud_scan_is_an_id_range_on_the_built_in_index(monkeypatch):
    """The Firestore half of the scan cannot run in a test, so its query is
    pinned against a stand-in: two ``__name__`` bounds on ONE collection (no
    composite index needed), a projection only when names are all that is
    wanted, a timeout on the stream, and one retry on a transient fault."""
    from google.api_core import exceptions as gexc

    calls: list[tuple] = []

    class Snap:
        def __init__(self, doc_id):
            self.id = doc_id

        def to_dict(self):
            return {"answers": [1]}

    class Query:
        def __init__(self, filters=(), projected=None):
            self.filters, self.projected = list(filters), projected
            self.attempts = 0

        def where(self, *, filter):
            return Query([*self.filters, (filter.field_path, filter.op_string, filter.value)], self.projected)

        def select(self, fields):
            return Query(self.filters, list(fields))

        def stream(self, timeout=None):
            calls.append((tuple(self.filters), self.projected, timeout))
            if len(calls) == 1:
                raise gexc.DeadlineExceeded("cold channel")
            return iter([Snap("geo-poll-legalsoft-aio-20261101")])

    class Ref:
        def __init__(self, doc_id, parent=None):
            self.id, self.parent = doc_id, parent

    class Collection(Query):
        def document(self, doc_id):
            return Ref(doc_id, self)

    collection = Collection()
    monkeypatch.setattr(state, "use_cloud", lambda: True)
    monkeypatch.setattr(state, "_firestore_doc", lambda doc_id: Ref(doc_id, collection))

    got = geo_store.scan("geo-poll-legalsoft-aio-0", "geo-poll-legalsoft-aio-:", keys_only=True)

    assert got == {"geo-poll-legalsoft-aio-20261101": {}}
    assert len(calls) == 2, "a transient fault is retried exactly once"
    filters, projected, timeout = calls[-1]
    assert [(f, op, v.id) for f, op, v in filters] == [
        ("__name__", ">=", "geo-poll-legalsoft-aio-0"),
        ("__name__", "<", "geo-poll-legalsoft-aio-:"),
    ]
    assert projected == [] and timeout == geo_store.SCAN_TIMEOUT_S


class _BlockingScan:
    """A ``geo_store.scan`` stand-in that holds every engine's read open until
    released, and a ``Future`` that says when a second caller is waiting on it
    — so "the second request joined the first read" is observed, not timed."""

    def __init__(self, monkeypatch, *, fail: bool = False):
        import threading
        from concurrent.futures import Future

        self.calls: list[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.waiting = threading.Event()
        self.fail = fail
        waiting = self.waiting

        class Watched(Future):
            def result(self, timeout=None):
                waiting.set()
                return super().result(timeout)

        monkeypatch.setattr(geo_window, "Future", Watched)
        monkeypatch.setattr(geo_store, "scan", self)

    def __call__(self, lo, hi, *, keys_only=False):
        self.calls.append(lo)
        self.entered.set()
        assert self.release.wait(10), "the test never released the read"
        if self.fail:
            raise RuntimeError("firestore unavailable")
        return {geo_window.poll_doc_id(BRAND["id"], e, "20261201"): {"answers": [{"engine": e}]}
                for e in geo_window.ENGINES}


def _in_thread(fn):
    import threading

    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001 — handed back to the test
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def test_two_requests_for_the_same_window_share_one_read(monkeypatch):
    """The workspace opens /report and /comparison together over the same
    window. On a whole history each read is tens of MB of answer text decoded on
    the request's CPU; the second request waits for the first read instead of
    pulling the same documents again — one query per engine, not two."""
    scan = _BlockingScan(monkeypatch)

    first, first_box = _in_thread(lambda: geo_window.scan_docs(BRAND["id"]))
    assert scan.entered.wait(10)
    second, second_box = _in_thread(lambda: geo_window.scan_docs(BRAND["id"]))
    assert scan.waiting.wait(10), "the second request did not join the read in flight"
    scan.release.set()
    first.join(10)
    second.join(10)

    assert len(scan.calls) == len(geo_window.ENGINES), "one query per engine, shared"
    assert first_box["value"] == second_box["value"]
    assert len(first_box["value"]) == len(geo_window.ENGINES)
    # each caller owns its mapping; only the documents themselves are shared
    assert first_box["value"] is not second_box["value"]
    assert geo_window._IN_FLIGHT == {}


def test_a_finished_read_is_never_served_again(monkeypatch):
    """Not a cache: once a read returns, the next request reads again, so a
    check that stored answers a second ago is in the next report."""
    scan = _BlockingScan(monkeypatch)
    scan.release.set()

    geo_window.scan_docs(BRAND["id"])
    geo_window.scan_docs(BRAND["id"])

    assert len(scan.calls) == 2 * len(geo_window.ENGINES)
    assert not scan.waiting.is_set()


def test_different_windows_do_not_share_a_read(monkeypatch):
    """Only an identical scan is joined: another span, or names-only against
    full documents, is a different read and gets its own."""
    scan = _BlockingScan(monkeypatch)
    scan.release.set()

    geo_window.scan_docs(BRAND["id"])
    geo_window.scan_docs(BRAND["id"], "20261101")
    geo_window.scan_docs(BRAND["id"], keys_only=True)

    assert len(scan.calls) == 3 * len(geo_window.ENGINES)


def test_a_failed_read_fails_every_request_waiting_on_it(monkeypatch):
    """A read that fails reaches the request that joined it as the same
    failure, never as an empty window, and leaves nothing behind: the next
    request reads afresh."""
    scan = _BlockingScan(monkeypatch, fail=True)

    first, first_box = _in_thread(lambda: geo_window.scan_docs(BRAND["id"]))
    assert scan.entered.wait(10)
    second, second_box = _in_thread(lambda: geo_window.scan_docs(BRAND["id"]))
    assert scan.waiting.wait(10)
    scan.release.set()
    first.join(10)
    second.join(10)

    assert isinstance(first_box.get("error"), RuntimeError)
    assert isinstance(second_box.get("error"), RuntimeError)
    assert "value" not in second_box
    assert geo_window._IN_FLIGHT == {}

    scan.fail = False
    assert len(geo_window.scan_docs(BRAND["id"])) == len(geo_window.ENGINES)


# ------------------------------------------------------ (a) one window per
#                                                        POST /strategy/generate


def test_strategy_generate_opens_the_window_once(reads, fake_engine, monkeypatch):
    """One request, one window.

    ``generate_strategy`` called ``collect_baseline`` (which fetched the week
    and built the report) and then fetched the identical week and rebuilt the
    identical report itself: 2 x (7 days x 4 engines) = 56 day-doc fetches and
    two full ``engine_report`` runs over byte-identical data.
    """
    seed(n_prompts=7, runs=3)
    monkeypatch.setattr(geo_venues, "discover", lambda *a, **k: {
        "category": "legal va", "venues": [], "counts": {}, "searched": 0,
        "errors": [], "complete": True,
    })
    # one ON-SITE action (no venue), so the plan survives ``_clean`` without
    # this test having to care about venue verification — proven elsewhere
    monkeypatch.setattr(geo_strategy, "_llm_strategy", lambda system, prompt: {
        "summary": "measured", "expectations": "weeks for retrieval",
        "monitoring": {"cadence": "weekly", "review_ritual": "read 3 numbers",
                       "leading_indicators": ["gap replies"]},
        "waves": [{
            "weeks": "1-2", "title": "Quick wins", "objective": "close gaps",
            "why_evidence": "g2.com cited where we are absent",
            "actions": [{
                "title": "Add answer blocks to /intake-services", "venue": "",
                "deliverable": "three 80-word answer blocks",
                "steps": ["Pick the three missing questions", "Draft the blocks",
                          "Publish"],
                "detail": "Answer-shaped, above the fold.",
                "owner_role": "content", "effort": "low", "impact": "high",
                "kpi": "mention_rate", "target": "30%",
                "why_evidence": "named in 0 of these answers",
            }],
        }],
    })
    reports = []
    real_report = geo_metrics.engine_report
    monkeypatch.setattr(geo_metrics, "engine_report",
                        lambda *a, **k: (reports.append(1), real_report(*a, **k))[1])

    reads.reset()
    geo_strategy.generate_strategy(BRAND)

    assert len(reads.fetches()) == 1, "the measured week is fetched twice"
    assert reads.windows[0].since == geo_window.day_ids(geo_window.DEFAULT_DAYS)[-1]
    # Was 7 days x 5 engines = 35 point-gets, billed found or not. Now one
    # range query per engine: the one stored doc, plus the minimum charge for
    # each engine that stored nothing this week.
    assert reads.billed() == len(geo_window.ENGINES) == 5
    assert len(reports) == 1, "engine_report recomputed over identical answers"


# ------------------------------------------ (c)/(#6) rescan reads in one batch


def test_rescan_reads_the_whole_window_in_one_batch(reads, fake_engine):
    """30 days used to be 120 SERIAL probes before a single transaction ran.

    It was the one fan-out of four that never got the batched fetch, because the
    pattern was an idiom rather than a module.
    """
    seed(2)
    geo_poll.save_config(BRAND["id"], {"competitors": [CLIO]})
    reads.reset()

    result = geo_poll.rescan_mentions(BRAND, days=30)

    assert result["answers_updated"] == 2
    assert len(reads.fetches()) == 1, "day-docs are not fetched in one batch"
    # was 30 x 5 = 150 point-gets; now the one stored doc plus the minimum
    # charge for each engine's empty range
    assert reads.billed() == len(geo_window.ENGINES) == 5
    # one solo read per doc actually rewritten (the transaction's own), and
    # nothing else: the 120 pre-flight probes are gone
    assert len(reads.solo_polls()) == 1


def test_rescan_reaches_the_whole_history_when_asked(reads, fake_engine):
    """The workspace shows the whole history by default, so a rival added
    today has to be found in every stored answer on that screen — not only
    the newest month's."""
    _store_day(_days_ago(200), n=2, text="Legal Soft and Clio")
    geo_poll.save_config(BRAND["id"], {"competitors": [CLIO]})
    reads.reset()

    assert geo_poll.rescan_mentions(BRAND, days=30)["answers_updated"] == 0
    result = geo_poll.rescan_mentions(BRAND, days=geo_window.ALL)

    assert result["answers_updated"] == 2
    assert result["days"] == 201
    stored = state.load(geo_window.poll_doc_id(BRAND["id"], "perplexity", _days_ago(200)))
    assert all("clio" in a["mentions"] for a in stored["answers"])


def test_rescan_writes_only_the_docs_that_changed(reads, fake_engine, monkeypatch):
    """A doc whose scoring already matches must not be rewritten byte for byte.

    After tracking one rival that is only named on some days, most of the window
    is unchanged — and a transaction per (day, engine) to prove it is exactly
    the cost this path was paying.
    """
    seed(2)
    geo_poll.save_config(BRAND["id"], {"competitors": [CLIO]})

    written: list[str] = []
    real_mutate = geo_poll._mutate

    def counting_mutate(doc_id, change):
        if _is_poll(doc_id):
            written.append(doc_id)
        return real_mutate(doc_id, change)

    monkeypatch.setattr(geo_poll, "_mutate", counting_mutate)
    geo_poll.rescan_mentions(BRAND, days=30)
    assert len(written) == 1, "wrote day-docs that had nothing to change"

    # ... and running it again writes nothing at all, because nothing moved
    written.clear()
    second = geo_poll.rescan_mentions(BRAND, days=30)
    assert written == []
    assert second["answers_updated"] == 0
    assert second["answers_scanned"] == 2   # still counted, just not rewritten


def test_rescan_rebuilds_the_trend_without_refetching_the_day(reads, fake_engine):
    """The history rebuild is fed from what the rescan just wrote.

    Re-reading each touched day would put one fetch per engine per touched day
    back on top of the batch already paid for — up to 120 more at 30 days.
    """
    seed(10)
    geo_poll.save_config(BRAND["id"], {"competitors": [CLIO]})
    reads.reset()

    geo_poll.rescan_mentions(BRAND, days=30)

    assert len(reads.fetches()) == 1, "the touched day was fetched again"
    points = geo_history.load_points(BRAND["id"])
    assert points and points[0]["competitors"]["clio"] == 1.0


# --------------------------------------- (b)/(#5) counting without hydrating


def test_recent_answer_count_is_exactly_the_corpus_length(fake_engine):
    """The cheap count and the expensive one must never disagree — the whole
    licence for this optimisation is that it is not an approximation."""
    seed(3, runs=2)
    cfg = geo_poll.ensure_config(BRAND)
    assert geo_poll.recent_answer_count(BRAND, cfg) == 6
    assert geo_poll.recent_answer_count(BRAND, cfg) == len(
        geo_poll.recent_answers(BRAND["id"], days=7)
    )


def test_counting_a_polled_brand_reads_no_day_docs(reads, fake_engine):
    seed(3)
    cfg = geo_poll.ensure_config(BRAND)
    geo_poll.recent_answer_count(BRAND, cfg)     # first call reconstructs
    cfg = geo_poll.ensure_config(BRAND)
    reads.reset()

    assert geo_poll.recent_answer_count(BRAND, cfg) == 3
    assert reads.poll_batches() == [], "hydrated the corpus to take a len()"
    assert reads.solo_polls() == []


def test_a_brand_polled_before_the_counter_existed_is_counted_once(reads, fake_engine):
    """The un-backfilled case, stated exactly.

    A brand with a month of stored answers and no counter must not read as "not
    polled yet" — the panel renders 0 as exactly that. So the counter is
    reconstructed from the day-docs on the first listing (one batched window
    read, the same one-time move ``geo_history.backfill`` makes), stamped, and
    never paid for again. There is no state in which the listing shows a
    confident wrong number.
    """
    seed(3)
    # simulate a brand whose answers predate the counter entirely
    cfg = geo_poll.ensure_config(BRAND)
    cfg.pop("answer_counts", None)
    cfg.pop("answer_counts_at", None)
    state.save(geo_poll.config_doc_id(BRAND["id"]), cfg)
    reads.reset()

    assert geo_poll.recent_answer_count(BRAND, cfg) == 3      # honest, not 0
    assert len(reads.fetches()) == 1
    # the counter's own month, not the reader's (now year-long) ceiling
    assert reads.windows[0].since == geo_window.day_ids(geo_poll.ANSWER_COUNT_DAYS)[-1]

    stamped = geo_poll.ensure_config(BRAND)
    assert stamped["answer_counts_at"]
    reads.reset()
    assert geo_poll.recent_answer_count(BRAND, stamped) == 3
    assert reads.fetches() == []                 # reconstructed once, not again


def test_counting_falls_back_to_the_window_when_the_config_is_unreadable(fake_engine):
    """``cfg=None`` is "we know nothing about this brand right now". Counting the
    window is expensive; inventing the number is worse."""
    seed(2)
    assert geo_poll.recent_answer_count(BRAND, None) == 2


def test_a_never_polled_brand_counts_zero(fake_engine):
    cfg = geo_poll.ensure_config(BRAND)
    assert geo_poll.recent_answer_count(BRAND, cfg) == 0


def test_the_counter_survives_a_retry_that_replaces_an_error_record(monkeypatch):
    """The count is the day-doc's true length, so a retry that REPLACES a failed
    record must not make it drift upwards."""
    from final_geo_agent import geo_prompts

    geo_prompts.save_universe(BRAND["id"], [
        {"id": "p1", "text": "q", "intent": "category", "stage": "consideration",
         "enabled": True},
    ])
    monkeypatch.setattr(
        geo_engines, "available_engines",
        lambda: {"perplexity": True, "gemini": False, "chatgpt": False, "aio": False},
    )
    failing = {"on": True}

    def flaky(engine, prompt):
        if failing["on"]:
            return EngineAnswer(engine=engine, model="fake", error="429 slow down")
        return EngineAnswer(engine=engine, model="fake", text="Legal Soft answers")

    monkeypatch.setattr(geo_engines, "poll_engine", flaky)
    geo_poll.poll_step(BRAND, runs=1, batch_size=5)
    failing["on"] = False
    geo_poll.poll_step(BRAND, runs=1, batch_size=5)

    cfg = geo_poll.ensure_config(BRAND)
    assert geo_poll.recent_answer_count(BRAND, cfg) == 1
    assert len(geo_poll.recent_answers(BRAND["id"], days=7)) == 1


# ------------------------------------- the report prices the CURRENT questions
# `n_expected` is what makes a per-engine answer count readable. It has to
# follow the question list as it stands now, not the one that happened to be
# enabled when the answers were polled — the panel is asked "why does AI
# Overview return fewer answers than ChatGPT" about today's universe.


def test_the_report_prices_each_engine_off_the_enabled_prompts(reads, fake_engine):
    from final_geo_agent import geo_prompts

    seed(3, runs=1)
    chat_runs = geo_poll.DEFAULT_RUNS

    window = geo_window.open_window(BRAND, 7)
    assert window.report["engines"]["perplexity"]["n_expected"] == 3 * chat_runs
    # the engines are priced apart: AI Overview is fetched once per discovery
    # question where a chat engine is sampled three times over everything
    assert window.expected["aio"] == 3

    universe = geo_prompts.load_universe(BRAND["id"])
    universe["prompts"][0]["enabled"] = False
    geo_prompts.save_universe(BRAND["id"], universe["prompts"])

    fresh = geo_window.open_window(BRAND, 7)
    # a disabled question stops being owed immediately, with nothing re-polled
    assert fresh.report["engines"]["perplexity"]["n_expected"] == 2 * chat_runs
    assert fresh.report["engines"]["perplexity"]["n_answers"] == 3


def test_the_window_counts_the_checks_its_expectation_scales_by(reads, fake_engine):
    """`n_expected` is one check's worth; `n_sweeps` is how many checks ran.

    The invariant that makes the two safe to multiply: a day-doc holds one
    record per (prompt, run) per engine, so no day can contribute more than one
    check's worth of answers — `n_answers <= n_expected x n_sweeps`, always.
    """
    from final_geo_agent import geo_runlog

    seed(3, runs=geo_poll.DEFAULT_RUNS)          # one full check, at the cadence

    window = geo_window.open_window(BRAND, 7)
    block = window.report["engines"]["perplexity"]
    assert window.n_sweeps == 1
    assert block["n_answers"] == block["n_expected"] * window.n_sweeps == 9

    # a check that ran earlier in the window and measured nothing on this engine
    yesterday = geo_window.day_ids(2)[1]
    geo_runlog.record_run(BRAND["id"], {"day": yesterday, "trigger": "cron"})

    wider = geo_window.open_window(BRAND, 7)
    assert wider.n_sweeps == 2
    # the shortfall is now visible instead of being absorbed into the average
    assert wider.report["engines"]["perplexity"]["n_answers"] < 9 * 2


def test_a_window_with_no_checks_in_it_counts_zero_checks(reads, fake_engine):
    """Zero is the panel's cue to say "no checks in this period" — never a
    denominator — and the report must still be readable."""
    from final_geo_agent import geo_prompts

    geo_prompts.save_universe(BRAND["id"], [
        {"id": "p0", "text": "q", "intent": "category", "stage": "consideration",
         "enabled": True},
    ])
    _store_day(_days_ago(20))                  # a check, but outside the week

    window = geo_window.open_window(BRAND, 7)

    assert window.n_sweeps == 0
    assert window.report["blended"]["n_answers"] == 0
    assert window.expected["perplexity"] > 0   # still owed, so still sayable


def test_answers_older_than_the_run_log_still_count_as_checks(reads, fake_engine):
    """The run log began on 2026-08-31 and keeps its newest 120 entries; the
    first answers are from 08-10. Counting the log alone, a whole-history
    window priced its expectation on fewer checks than it holds answers for —
    ``n_answers > n_expected x n_sweeps``, a shortfall turned into a surplus.
    A day with stored answers is a day a check ran (only a check writes one),
    and a day still counts once however many log entries it has."""
    from final_geo_agent import geo_runlog

    seed(3, runs=geo_poll.DEFAULT_RUNS)        # one logged check, today
    _store_day(_days_ago(100), n=9)            # an older check, never logged
    geo_runlog.record_run(BRAND["id"], {"day": geo_window.day_ids(1)[0], "trigger": "manual"})

    window = geo_window.open_window(BRAND, geo_window.ALL)
    block = window.report["engines"]["perplexity"]

    assert window.n_sweeps == 2                # today once, the old day once
    assert block["n_answers"] <= block["n_expected"] * window.n_sweeps


def test_opening_a_window_still_costs_nothing_until_it_is_scored(reads, fake_engine):
    """Pricing the question list is one more document read, and it belongs to
    the report — a caller that only wants the answers must not pay for it."""
    seed(2)
    reads.reset()

    window = geo_window.open_window(BRAND, 7)
    assert reads.batches == [] and reads.solo == []
    assert window.answers
    assert not [d for d in reads.solo if d.startswith("geo-prompts-")]

    assert window.report["engines"]["perplexity"]["n_expected"]
    assert [d for d in reads.solo if d.startswith("geo-prompts-")]
