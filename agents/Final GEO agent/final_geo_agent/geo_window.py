"""GEO agent — the measured window: one brand, one clamped day range, one fetch.

Every GEO read path answers the same question — "what did the engines say about
this brand over the last N days?" — and before this module each call site
assembled that answer by hand: clamp the day count, build the day-doc ids, pick
an engine constant, fetch, then re-derive the config, the alias map and the
report. Six sites re-typed the sequence, and they did not agree:

* Of the four ``(days x engines)`` fan-outs, three were given a batched fetch
  when the panel was found waiting ~11.5s on serial round trips.
  ``rescan_mentions`` was not, because the pattern was an idiom rather than a
  module, so it stayed at one round trip per ``(day, engine)`` — 120 of them at
  30 days, plus a transaction each.
* One reader scanned ``ENGINE_KEY_FIELDS`` instead of ``ALL_ENGINES``, which made
  every stored Google AI Overview answer invisible to the whole product. The fix
  was a *comment* in ``geo_engines`` telling the next reader which constant to
  use — load-bearing prose, the weakest kind of guarantee.
* ``generate_strategy`` opened the same 7-day window twice in one request and
  paid for both: 56 day-doc fetches and two full ``engine_report`` computations
  over byte-identical data.

So the window is a value now. A caller asks for one and gets the answers, the
config, the alias map and the report already assembled. What that makes
impossible to get wrong:

* **the engine constant** — :data:`ENGINES` is the one place a reader's engine
  list is written down, and no caller names engines at all;
* **the fan-out** — the only fetches are :func:`scan_docs` (a range of days)
  and :func:`load_many` (ids already known), so a new read path is batched by
  construction rather than by remembering;
* **the clamp** — :func:`clamp_days` runs inside the constructor and the clamped
  value is what ``window.days`` reports, so the number in the response is the
  number that was actually measured;
* **paying twice** — answers, config, aliases and report are each computed at
  most once per window, so "one request, one window" is the default rather than
  something to catch in review.

Fetching is **lazy**: constructing a window costs nothing, so a path that turns
out not to need the answers (``/history`` when its points are already banked)
pays nothing, and a path that reads them twice pays once.

**A window reads the documents that exist, not the calendar** (2026-12-10).
It used to point-get one doc per ``(day, engine)`` — ``days x 5`` reads per
window, billed whether or not anything was checked that day — which is why the
window was capped at 30 days and why a brand last checked on 4 Nov opened on an
empty screen in December with a month of answers on disk. A window is now one
id-range query per engine (:func:`scan_docs`), billed per document found, so
:data:`ALL` — every stored answer from the brand's first check to today — costs
what the brand actually has rather than what the calendar says.
"""
from __future__ import annotations

import datetime as dt
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from functools import cached_property

from final_geo_agent import geo_engines, geo_metrics, geo_store
from seo_geo_agent import state

# The engine list a READER scans. Deliberately ``ALL_ENGINES`` and deliberately
# stated once: ``ENGINE_KEY_FIELDS`` covers only the chat engines (the SERP
# engines are keyed per vendor, not per engine), and a reader that picked that
# up made every stored AI Overview answer invisible on 2026-08-11. The poll
# PLANNER is the one legitimate exception — it iterates only the engines it may
# actually call — and it says so at its own call site.
ENGINES: tuple[str, ...] = geo_engines.ALL_ENGINES

#: Bounds of a BOUNDED answer window, in days. This is the *measured* window —
#: how far back stored day-docs are read. It is not the poll interval
#: (``geo_poll``) and not the trend-series window (``geo_history``); those are
#: different quantities that merely happen to be counted in days, and folding
#: them in here would be a false unification.
#:
#: The ceiling was 30 while a window cost one read per calendar day per engine.
#: Reads are now per stored document, so a wider bounded window costs nothing a
#: narrower one would not; a year matches the trend series' own ceiling.
MIN_DAYS = 1
MAX_DAYS = 365
DEFAULT_DAYS = 7

#: The unbounded window: every stored answer, from the brand's first check to
#: today. What the GEO workspace reads when the caller names no span — the
#: owner's ask (2026-12-10) is that every check that ever happened is on screen.
ALL = "all"

# Point-gets (``load_many``) are INDEPENDENT document fetches, each one a
# network round trip. In sequence a 7-day report was 28 serial round trips —
# measured at ~12s, during which the whole panel sat empty. They are
# independent waits, so they overlap; the ceiling is the datastore's, not ours.
READ_CONCURRENCY = 12

#: A day key as the writer stamps it — what is left of a day-doc id once the
#: ``geo-poll-{brand}-{engine}-`` prefix is taken off.
_DAY_KEY = re.compile(r"\d{8}")
#: The byte that sorts immediately after ``'9'``: the exclusive upper bound of
#: an id range whose last component is an all-digit day key.
_AFTER_DIGITS = ":"


def clamp_days(days: object) -> int:
    """The answer window, in days, forced into ``MIN_DAYS..MAX_DAYS``.

    Non-numeric input clamps to :data:`DEFAULT_DAYS` rather than raising: this
    runs on a query parameter, and a report that quietly measures a week is a
    better answer than a 500 for ``?days=lots``.
    """
    try:
        value = int(days)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return max(MIN_DAYS, min(value, MAX_DAYS))


def parse_span(days: object) -> int | None:
    """A requested span: ``None`` for :data:`ALL`, otherwise clamped days.

    Only the literal ``"all"`` opens the unbounded window. ``None`` does not —
    it clamps like any other unreadable value — because the unbounded window is
    the heaviest read this module makes and must be asked for by name, never
    reached by a caller that forgot to pass a number.
    """
    if isinstance(days, str) and days.strip().lower() == ALL:
        return None
    return clamp_days(days)


def poll_doc_id(brand_id: str, engine: str, day: str) -> str:
    """The day-doc id. Written down HERE and nowhere else — a second copy of
    this shape is how a reader ends up looking for documents no writer makes."""
    return f"geo-poll-{brand_id}-{engine}-{day}"


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def day_ids(days: int) -> list[str]:
    """The window's UTC day keys, newest first."""
    today = _today()
    return [
        (today - dt.timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(clamp_days(days))
    ]


def days_between(first: str, last: str | None = None) -> list[str]:
    """Every UTC day key from ``first`` to ``last`` (default today), newest
    first. Empty when ``first`` is unreadable or after ``last``."""
    try:
        start = dt.datetime.strptime(first, "%Y%m%d").date()
        end = dt.datetime.strptime(last, "%Y%m%d").date() if last else _today()
    except (TypeError, ValueError):
        return []
    span = (end - start).days
    return [(end - dt.timedelta(days=offset)).strftime("%Y%m%d") for offset in range(span + 1)]


def iso_day(day: str | None) -> str | None:
    """``"20261104"`` -> ``"2026-11-04"`` — the shape a response carries."""
    if not day or not _DAY_KEY.fullmatch(day):
        return None
    return f"{day[:4]}-{day[4:6]}-{day[6:]}"


def load_many(doc_ids: list[str]) -> dict[str, dict | None]:
    """Fetch several state docs in ONE parallel batch, keyed by doc id.

    The point-get primitive: for a caller that already knows exactly which ids
    it wants (one pinned day, the days a key scan found). A single-id request
    skips the pool so the common test path stays synchronous and easy to reason
    about.
    """
    if len(doc_ids) < 2:
        return {doc_id: state.load(doc_id) for doc_id in doc_ids}
    with ThreadPoolExecutor(max_workers=min(READ_CONCURRENCY, len(doc_ids))) as pool:
        return dict(zip(doc_ids, pool.map(state.load, doc_ids)))


def load_docs(
    brand_id: str, days: list[str], engines: tuple[str, ...] | list[str] = ENGINES
) -> dict[tuple[str, str], dict]:
    """``(day, engine) -> day-doc`` for the docs that exist, in one batch.

    Missing docs are simply absent: "this engine wrote nothing that day" and
    "this engine wrote an empty day" are the same fact to every reader, and a
    synthesised empty doc only invites a writer to save it back.
    """
    ids = {
        (day, engine): poll_doc_id(brand_id, engine, day)
        for day in days
        for engine in engines
    }
    loaded = load_many(list(ids.values()))
    return {key: doc for key, doc_id in ids.items() if (doc := loaded.get(doc_id))}


def load_existing(brand_id: str, keys) -> dict[tuple[str, str], dict]:
    """Hydrate exactly the ``(day, engine)`` docs a key scan found, in one batch.

    The second half of "scan names, then fetch what you need": no id is asked
    for that the scan did not prove exists, so nothing is billed for a miss.
    """
    ids = {key: poll_doc_id(brand_id, key[1], key[0]) for key in keys}
    loaded = load_many(list(ids.values()))
    return {key: doc for key, doc_id in ids.items() if (doc := loaded.get(doc_id))}


def scan_docs(
    brand_id: str,
    since: str | None = None,
    engines: tuple[str, ...] | list[str] = ENGINES,
    *,
    keys_only: bool = False,
) -> dict[tuple[str, str], dict]:
    """``(day, engine) -> day-doc`` for every doc on or after ``since``.

    ``since=None`` is the brand's whole history. One id-range query per engine,
    run in parallel: each engine's day-docs are one contiguous id range, from
    ``geo-poll-{brand}-{engine}-{since}`` up to (not including) the same prefix
    followed by the byte after ``'9'``. Billed per document found, minimum one
    per engine.

    The range is per ENGINE, not per brand, on purpose. A brand-wide prefix
    ``geo-poll-acme-`` also spans every brand whose id starts ``acme-`` — reads
    paid for another brand's history. Per engine, the only overlap left is a
    brand id ending ``-{engine}-{digit}...``, and the day-key check below drops
    anything that is not exactly this brand's ``{engine}-{YYYYMMDD}`` either way:
    correctness never rests on the bound.

    ``keys_only`` returns ``{}`` for each doc — which days hold data, for the
    price of the names.

    **Concurrent identical scans share one read** (2026-12-10). The workspace
    opens ``/report`` and ``/comparison`` together, over the same window; on a
    whole history each read is tens of MB of answer text, streamed and decoded
    on the request's CPU, so two of them on one instance doubled the page load
    and its memory for byte-identical data. A scan already in flight for the
    same brand, range, engines and projection is waited on instead of repeated.
    Only IN-FLIGHT scans are shared — the entry is dropped the moment the read
    returns — so this is not a cache: no reader sees data older than its own
    request, and a failure reaches every waiter rather than a stale result.
    The docs are shared read-only (every reader builds its own aggregates and
    rescan copies records before changing them); each waiter gets its own
    mapping.
    """
    since = since if since and _DAY_KEY.fullmatch(since) else None
    key = (brand_id, since, tuple(engines), keys_only)
    with _IN_FLIGHT_LOCK:
        pending = _IN_FLIGHT.get(key)
        leader = pending is None
        if leader:
            pending = _IN_FLIGHT[key] = Future()
    if not leader:
        return dict(pending.result())
    try:
        found = _scan_engines(brand_id, since, tuple(engines), keys_only)
    except BaseException as exc:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT.pop(key, None)
        pending.set_exception(exc)
        raise
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT.pop(key, None)
    pending.set_result(found)
    return found


#: Scans in flight, by ``(brand, since, engines, keys_only)`` — see
#: :func:`scan_docs`. An entry lives exactly as long as its read.
_IN_FLIGHT: dict[tuple, Future] = {}
_IN_FLIGHT_LOCK = threading.Lock()


def _scan_engines(
    brand_id: str, since: str | None, engines: tuple[str, ...], keys_only: bool,
) -> dict[tuple[str, str], dict]:
    """The read behind :func:`scan_docs`: one id-range query per engine."""

    def one_engine(engine: str) -> dict[tuple[str, str], dict]:
        prefix = poll_doc_id(brand_id, engine, "")
        found = geo_store.scan(
            poll_doc_id(brand_id, engine, since or "0"),
            poll_doc_id(brand_id, engine, _AFTER_DIGITS),
            keys_only=keys_only,
        )
        return {
            (day, engine): doc
            for doc_id, doc in found.items()
            if doc_id.startswith(prefix) and _DAY_KEY.fullmatch(day := doc_id[len(prefix):])
        }

    out: dict[tuple[str, str], dict] = {}
    if len(engines) < 2:
        for engine in engines:
            out |= one_engine(engine)
        return out
    with ThreadPoolExecutor(max_workers=len(engines)) as pool:
        for part in pool.map(one_engine, engines):
            out |= part
    return out


class MeasuredWindow:
    """Every stored answer for one brand across one day range.

    Built by :func:`open_window` (a span of days, or :data:`ALL`) or
    :func:`open_day` (one pinned day). Construction is free; the first property
    that needs the datastore triggers the one fetch, and every property is
    computed at most once.
    """

    def __init__(
        self,
        brand: dict,
        days: object,
        *,
        cfg: dict | None = None,
        pinned: tuple[str, ...] | None = None,
    ) -> None:
        self.brand = brand
        #: ``None`` = the whole history; otherwise the CLAMPED day count
        self.span: int | None = None if pinned else parse_span(days)
        #: explicit day keys (``open_day``) — fetched by id, not by range
        self._pinned = pinned
        self._cfg = cfg

    def __repr__(self) -> str:  # keep megabytes of answer text out of tracebacks
        label = "all" if self.is_all else f"days={self.span or len(self._pinned or ())}"
        return f"<MeasuredWindow {self.brand.get('id')} {label}>"

    # ---------------------------------------------------------------- range

    @property
    def is_all(self) -> bool:
        return self._pinned is None and self.span is None

    @cached_property
    def since(self) -> str | None:
        """The oldest day key the window reads; ``None`` for the whole history.
        Known without a fetch."""
        if self._pinned:
            return min(self._pinned)
        if self.span is None:
            return None
        return day_ids(self.span)[-1]

    @cached_property
    def stored_days(self) -> tuple[str, ...]:
        """Days that hold at least one stored answer, newest first."""
        return tuple(sorted(
            {day for (day, _engine), doc in self.docs.items() if doc.get("answers")},
            reverse=True,
        ))

    @cached_property
    def logged_days(self) -> set[str]:
        """Days the run log says a check ended on, inside this window's range.
        One document read, taken only by the paths that count checks."""
        from final_geo_agent import geo_runlog

        if self._pinned:
            return geo_runlog.sweep_days(self.brand_id, self._pinned)
        today = _today().strftime("%Y%m%d")
        return {
            day for day in geo_runlog.sweep_days(self.brand_id, None)
            if day <= today and (self.since is None or day >= self.since)
        }

    @cached_property
    def day_ids(self) -> tuple[str, ...]:
        """The window's UTC day keys, newest first.

        A bounded window knows these without a fetch. The whole-history window
        starts at the earliest day anything was checked — the first stored
        answer, or an earlier check the run log recorded — so it costs the one
        fetch (plus the run-log read) to learn where it begins, and is empty
        for a brand never checked at all.
        """
        if self._pinned:
            return tuple(self._pinned)
        if self.span is not None:
            return tuple(day_ids(self.span))
        checked = set(self.stored_days) | self.logged_days
        return tuple(days_between(min(checked))) if checked else ()

    @property
    def days(self) -> int:
        """Calendar days this window measured — the number a response reports.
        Clamped for a bounded window; first check to today for :data:`ALL`."""
        return len(self.day_ids)

    def coverage(self) -> dict:
        """What range the figures in a response actually cover.

        ``span`` says what was asked for (``"all"`` or ``"days"``); ``from`` /
        ``to`` the calendar range measured; ``first_answer_day`` /
        ``last_answer_day`` where stored answers actually begin and end inside
        it — so a screen can say "history since 10 Aug, last checked 4 Nov"
        instead of "last 30 days" over an empty month.
        """
        days = self.day_ids
        stored = self.stored_days
        return {
            "span": "all" if self.is_all else "days",
            "days": len(days),
            "from": iso_day(days[-1]) if days else None,
            "to": iso_day(days[0]) if days else None,
            "first_answer_day": iso_day(stored[-1]) if stored else None,
            "last_answer_day": iso_day(stored[0]) if stored else None,
            "days_with_answers": len(stored),
        }

    @cached_property
    def newest_answer_at(self) -> str | None:
        """The ``at`` stamp of the newest stored answer in the window."""
        stamps = [str(a.get("at")) for a in self.answers if a.get("at")]
        return max(stamps) if stamps else None

    # ------------------------------------------------------------- identity

    @property
    def brand_id(self) -> str:
        return self.brand["id"]

    @property
    def own_domain(self) -> str:
        """The brand's domain, normalised the way every scorer normalises it.

        ``geo_metrics`` applies the same ``lower().removeprefix("www.")``
        internally, so handing it this is byte-identical to handing it the raw
        value — and it cannot be ``None``, which the raw one can.
        """
        return (self.brand.get("domain") or "").lower().removeprefix("www.")

    @cached_property
    def cfg(self) -> dict:
        """The brand's GEO config, read (and defaulted) at most once.

        Imported inside the property rather than at module scope: ``geo_poll``
        owns this document *and* reads windows, so a top-level import back would
        be a cycle. ``geo_history`` resolves the same knot the same way.
        """
        if self._cfg is None:
            from final_geo_agent import geo_poll

            self._cfg = geo_poll.ensure_config(self.brand)
        return self._cfg

    @cached_property
    def aliases(self) -> dict[str, list[str]]:
        """entity key -> the strings an answer is searched for."""
        from final_geo_agent import geo_poll

        return geo_poll.alias_map(self.cfg)

    @cached_property
    def entities(self) -> list[str]:
        """Tracked entity keys, ``self`` first — the report's share-of-voice axis."""
        return list(self.aliases)

    # ---------------------------------------------------------------- reads

    @cached_property
    def docs(self) -> dict[tuple[str, str], dict]:
        """``(day, engine) -> day-doc``, for the docs that exist. ONE fetch.

        A pinned day is fetched by id (it is five known ids); a span or the
        whole history is fetched as an id range, so only documents that exist
        are read and billed.
        """
        if self._pinned:
            return load_docs(self.brand_id, list(self._pinned))
        return scan_docs(self.brand_id, self.since)

    def doc(self, day: str, engine: str) -> dict | None:
        return self.docs.get((day, engine))

    @cached_property
    def by_day(self) -> dict[str, list[dict]]:
        """day (YYYYMMDD) -> that day's answers, newest day first, empty days
        omitted."""
        out: dict[str, list[dict]] = {}
        for day in sorted({day for day, _engine in self.docs}, reverse=True):
            rows = [
                answer
                for engine in ENGINES
                if (doc := self.docs.get((day, engine)))
                for answer in doc.get("answers", [])
            ]
            if rows:
                out[day] = rows
        return out

    @cached_property
    def answers(self) -> list[dict]:
        """Every stored answer in the window, flattened newest day first.

        Treat as read-only — it is shared by every caller of this window. Copy
        it if you intend to sort or filter in place.
        """
        return [answer for rows in self.by_day.values() for answer in rows]

    def day(self, day: str) -> list[dict]:
        """One day's answers across every engine — the span of one sweep."""
        return self.by_day.get(day, [])

    def answer_counts(self) -> dict[str, dict[str, int]]:
        """``day -> engine -> stored answer count``, from the docs already read.

        The cheap fact behind ``recent_answers`` on the brand listing: counting
        was all the listing ever wanted, and hydrating megabytes of answer text
        to take a ``len`` was the whole finding.
        """
        counts: dict[str, dict[str, int]] = {}
        for (day, engine), doc in self.docs.items():
            answers = doc.get("answers") or []
            if answers:
                counts.setdefault(day, {})[engine] = len(answers)
        return counts

    # --------------------------------------------------------------- report

    @cached_property
    def expected(self) -> dict[str, int]:
        """``engine -> answers one complete sweep of that engine owes``.

        The brand's CURRENT question list, priced per engine by
        ``geo_poll.expected_answers`` — so it answers "why does AI Overview
        return fewer answers than ChatGPT" for the questions being asked now,
        which is the question the panel is asked. One extra document read (the
        prompt universe), taken lazily by ``report`` and never by a caller that
        only wants the answers.

        Over :data:`ENGINES`, the reader's list, not the engines that happen to
        hold a key: an engine that is off has no stored answers and therefore no
        block in the report, and gating this on availability as well would only
        hide the number on the day a key is pulled.

        ``geo_poll.DEFAULT_RUNS`` is the sample size, because it is the one the
        schedule polls at. A caller that hand-drove a sweep at ``runs=1`` will
        see a window that owes more than it bought — correctly: it bought a
        smaller sample.
        """
        from final_geo_agent import geo_poll, geo_prompts

        return geo_poll.expected_answers(
            geo_prompts.enabled_prompts(self.brand_id), ENGINES,
        )

    @cached_property
    def n_sweeps(self) -> int:
        """How many of this window's days the brand actually ran a check on.

        The multiplier that turns the report's per-sweep ``n_expected`` into a
        window figure — and the reason it is per BRAND rather than per engine.
        A per-engine count would collapse to zero for an engine that was paused
        on a spent search budget, so its expectation would collapse too and the
        shortfall this window exists to show would vanish into "owed nothing,
        delivered nothing". The brand's count keeps the hole visible and
        attributable: five checks x 34 owed = 170, AI Overview answered on two
        of them = 68, and ``serp_capped_since`` says when it stopped.

        Zero is a real answer — a brand with no checks in this period — and it
        is the panel's cue to say so rather than to divide by it.

        A day counts when the run log recorded a check ending on it OR when
        answers are stored for it. Stored answers are themselves proof of a
        check — only a check writes a day-doc — and the run log alone cannot
        see them all: it began on 2026-08-31 (three weeks after the first
        answers) and keeps its newest ``geo_runlog.MAX_RUNS`` entries. Counting
        the log alone made a whole-history window owe less than it holds,
        breaking ``n_answers <= n_expected x n_sweeps``; a day still counts
        once however many entries it has, so the union never prices a day
        twice.
        """
        return len(self.logged_days | set(self.stored_days))

    @cached_property
    def report(self) -> dict:
        """The full per-engine + blended report over this window.

        Computed once. ``generate_strategy`` used to build this twice per
        request over identical data; asking the window means it cannot.
        Callers that add keys must copy first — ``dict(window.report) | {...}``.
        """
        return geo_metrics.engine_report(
            self.answers, self.entities, self.own_domain, expected=self.expected,
        )


def open_window(
    brand: dict, days: int | str = DEFAULT_DAYS, *, cfg: dict | None = None
) -> MeasuredWindow:
    """The brand's measured window over the last ``days`` days, or over its
    whole history when ``days`` is :data:`ALL`.

    ``days`` is parsed and clamped here, so callers hand through whatever the
    query string said. Pass ``cfg`` when the config document is already in hand
    (a poll step settling up, a rescan) to save the read.
    """
    return MeasuredWindow(brand, days, cfg=cfg)


def open_day(brand: dict, day: str, *, cfg: dict | None = None) -> MeasuredWindow:
    """A window pinned to ONE stored day — the span of exactly one sweep.

    A sweep lives entirely inside one UTC day (``_pending_tasks`` reads the
    day-doc for today), so "one day" and "one sweep" are the same window, which
    is what a trend point is measured over.
    """
    return MeasuredWindow(brand, MIN_DAYS, cfg=cfg, pinned=(day,))
