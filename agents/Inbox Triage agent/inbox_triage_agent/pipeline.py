"""The connection's lifecycle and the per-user fire.

Everything that reads or writes ``inbox_triage/{user_id}`` lives here, so the
document's shape has one author. The router maps exceptions to statuses and
nothing else.

One fire, in order:

1. Load the connection and take the lease (one transaction). Not connected,
   a Sheets breaker still open from the last fires (see
   :data:`SHEET_BREAKER_TRIPS_DEFAULT`), no sheet, or a sheet check that is
   not ``ok`` → skip. The sheet is
   re-checked — ownership included — when the last check failed, is over an
   hour old, was made for a different address than the one firing, or has
   not yet tried to put the Inbox tab in newest-first order (a one-time
   sort, done here because the fire holds the lease). A tab that cannot be
   sorted does not stop the fire: the reason is kept for the panel, the sort
   is tried again an hour later, and mail is written to the top meanwhile.
2. Open the sealed refresh token and mint an access token. ``invalid_grant``
   → the connection is marked revoked with the reason, and the fire stops.
3. **New mail first**: history since the checkpoint (or, when Gmail no longer
   holds that history, a re-listing of everything since the last poll that
   finished its mail, less a day), fetched, summarised, collected as rows.
4. Then the ``needs_review`` rows due for another try, then — once per
   sheet, until done — the **re-triage** of rows written before the Action
   column existed (up to 50 per fire), then the **backfill** with whatever
   budget is left: the 90-day inbox listing newest-first, up to 200 messages
   per fire, skipping ids already on the sheet.
5. Write: one atomic batch — the retried rows rewritten where their ids are
   now, the new rows inserted newest first, each above the first row older
   than it. The lease is proved with the store, and extended, before the
   positions are read; a fire that finds the lease is no longer its own
   writes nothing.
5b. The **Worktree**: the sheet's rows grouped into one process per Gmail
   thread and written to their own tab — but only when something changed,
   and never in a way that touches an Inbox cell. It also carries the two
   backfills it needs: thread ids for rows on the sheet that have none (rows
   from before they were stored, and every row after a disconnect, which
   deletes the records), and **markers for mail the mailbox SENT** (id,
   thread, time — never a subject, a recipient or a body), which is what
   makes "whose move is it?" a read fact. Derived data: a failure here is
   recorded and retried, never a failed fire. The same build feeds the
   **focus tabs** ("Act within 3 days") for the users ``INBOX_FOCUS_TABS``
   covers: rules only, from every open conversation the build found, and
   written in the SAME batch as the Worktree's body — so a changed build is
   one Sheets write and no extra read. A defect there costs that tab, is
   logged with its trace, and the fire goes on.
5c. **Today's plan**, on the Dashboard tab: once a day from 08:00 in the
   SPREADSHEET's own time zone, retried at 09:00 and 10:00 only after a
   failure worth retrying, made from the rows and processes the Worktree
   build just read, with only the time the fire has left (a call that could
   not end inside the fire is not made) and written by the lease's holder
   alone. An unavailable model changes only the notice cell; the last plan
   stays. Never fails the fire. ``INBOX_DAILY_PLAN`` switches it off.
6. Only then persist: per-message tracking, the counters, ``last_poll`` and
   the new checkpoint (and the ``plan`` sub-document).

Write-then-persist is duplicate-over-drop: a fire that dies between 5 and 6
re-reads the same mail next time and the sheet's id map skips it, so nothing
is lost and nothing doubles. A ``lease_until`` on the document keeps an
overrunning fire and the next one from working the same inbox at once, and
``lease_owner`` says whose it is: a fire extends and clears only its own.

A failed fire moves nothing the next one depends on. The checkpoint — the
history id and the time it was taken — is written only by a fire that worked
through all of its new mail, so however long a run of failures lasts, the
first fire to get through starts from the last one that did.

What fails the fire loudly with no rows written: no model key, a revoked
grant, Gmail or Sheets refusing, the model failing three messages in a row,
or the provider refusing the account (401/402/403) even once — which also
opens the **global model breaker** (:func:`model_gate`): every user's fire is
skipped, checkpoints held, one probe call per cool-off, and the cron answers
503 until a probe gets through. What does not: one message the model cannot
read — that gets its row as ``needs_review`` and up to three later tries. A
provider error (timeout, 429, 5xx) on a message is never charged as one of
those tries: the row is re-asked on a later fire for free.

What a fire does not START: one whose share of the cron cannot cover the
reserves it must keep back plus :data:`MIN_WORK_SECONDS` of work. It is
``deferred`` — not ok, recorded for the panel, nothing taken or written —
instead of a fire that does nothing and reports success (2026-12-01: the
first users in the rotation were handed shares smaller than the reserves).
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from googleapiclient.errors import HttpError

from app.services import firestore_repo

from . import (
    ROLLOUT_PREFIX_CHARS, daily_plan, dashboard, focus_tabs, gmail_client, gmail_oauth, rollout,
    sheet_writer, summarise, user_label, worktree,
)
from .gmail_client import GmailUnavailable, HistoryExpired, MessageGone
from .gmail_oauth import (
    ExchangeFailed, RevokedGrant, SealedTokenUnreadable, TokenKeyMissing, TokenRefreshFailed,
)
from .sheet_layout import RowFacts, agent_values, parse_sheet_ref, sheet_url, worktree_requests
from .sheet_writer import (
    CHECK_MR_SOURCE, CHECK_OK, ORDER_BLOCKED, ORDER_FILTERED, ORDER_RETRY_SECONDS,
    ORDER_SETTLED, RETRIED_COVER_SECONDS, WORKTREE_CLAIMED, WORKTREE_OURS, LayoutMismatch,
    SheetCheck, SheetsRefused, SheetsUnavailable, SheetsUnreachable,
)
from . import InboxOffline
from .summarise import ModelCallFailed, ModelRefused, ModelUnavailable
from .triage import NEEDS_REVIEW, TEAM_TIMEZONE, Rejected, Verdict

logger = logging.getLogger("agentos.inbox.pipeline")

BACKFILL_DAYS = 90
#: Messages one fire will pull from the backfill, after new mail is done.
BACKFILL_PER_FIRE = 200
#: ``needs_review`` rows one fire will re-ask, so a day the model was down
#: cannot starve new mail for the rest of the week.
RETRIES_PER_FIRE = 50
#: Later fires a ``needs_review`` message is re-asked on.
MAX_RETRIES = 3
#: Old rows (written before the Action column) one fire re-triages. The
#: re-triage runs once per sheet: 83 rows on the first live sheet is two
#: fires and ~83 fast-model calls.
RETRIAGE_PER_FIRE = 50
#: Ids the re-triage gave up on (gone, or unreadable) are remembered so no
#: fire asks again; bounded so the document cannot grow without limit.
RETRIAGE_SKIP_CAP = 1000
RETRIAGE_RUNNING = "running"
RETRIAGE_DONE = "done"
#: Consecutive model-call failures that mean "the model is down", not "this
#: email is odd" — the fire is abandoned before anything is written.
MODEL_FAILURE_TRIP = 3
#: The Sheets circuit breaker, per connection. Consecutive fires on which
#: Google Sheets could not be reached (:class:`SheetsUnreachable` — timeouts
#: and 5xx after the shared retry, never a refusal or a layout problem) that
#: open it, and how long it stays open. While open, the fire is skipped with
#: :data:`SKIPPED_SHEET_UNREACHABLE` and costs the cron nothing; the first
#: fire after the cool-off tries once — a success closes it, a failure opens
#: it again. The checkpoint never moves on a skip: mail is delayed, not lost.
#: Born 2026-10-19: one unreachable sheet took ~95s of every five-minute fire
#: for seven hours (3 × 30s timeouts + backoff) and the cron answered 207 the
#: whole time, paging the owner for a connection nothing could be done about.
SHEET_BREAKER_TRIPS_DEFAULT = 3
SHEET_BREAKER_COOLOFF_DEFAULT_SECONDS = 1200.0
SKIPPED_SHEET_UNREACHABLE = "sheet_unreachable"
#: The global model breaker (2026-12-01). One provider refusal of the a12
#: account (401/402/403) opens it for EVERY connection for this long; the
#: first cron fire after the cool-off sends one probe call, and an answer
#: closes it. 15 min = three fires: a topped-up account is noticed within a
#: quarter of an hour, and a dead one costs four tiny calls an hour.
MODEL_BREAKER_COOLOFF_DEFAULT_SECONDS = 900.0
SKIPPED_MODEL_BREAKER = "model_unavailable"
#: Wall clock for one user's fire. The scheduler's attempt deadline is 300s;
#: the cron endpoint keeps its whole request under ~270s.
FIRE_BUDGET_SECONDS = 240.0
#: Kept back from the budget for the two writes and the persist at the end.
WRITE_RESERVE_SECONDS = 20.0
#: Kept back on top of that for the Worktree pass while either of its
#: one-time backfills is still going — the thread index (32 reads by id), the
#: two backfills' Gmail reads, one sheet read and at most one Sheets write.
WORKTREE_RESERVE_SECONDS = 45.0
#: And kept back inside that, so the sheet read and the tab's write always
#: happen however long the backfills took. Once the backfills are done this
#: is ALL the Worktree pass holds back: a rebuild is the thread index, one
#: sheet read and at most one write. A tab that is not ours holds back nothing.
WORKTREE_WRITE_RESERVE_SECONDS = 12.0
#: The least work time worth starting a fire for, after the reserves. Below
#: it the fire is ``deferred`` rather than run for nothing.
MIN_WORK_SECONDS = 15.0
#: The most any fire keeps back — what the cron plans every user's share
#: around, so a share always covers the reserves BEFORE it buys work time.
RESERVE_PLAN_SECONDS = WRITE_RESERVE_SECONDS + WORKTREE_RESERVE_SECONDS
#: The smallest share that can do anything at all (a fire with no Worktree to
#: build): below this the cron does not even start the fire.
MIN_FIRE_SECONDS = WRITE_RESERVE_SECONDS + MIN_WORK_SECONDS
#: Gmail listing pages one fire gives the thread-id backfill. Each page is
#: :data:`gmail_client.LIST_THREAD_PAGE_MAX` ``(id, thread id)`` pairs for one
#: call, so 4 pages is 2,000 messages a fire: a 3,699-row sheet is caught up
#: in two fires, ten minutes, at five Gmail quota units a page.
THREAD_BACKFILL_PAGES_PER_FIRE = 4
#: Sent-listing pages one fire gives the historical sent walk — the same shape
#: and the same cost as the thread pages: 500 ``(id, thread id)`` a call.
SENT_BACKFILL_PAGES_PER_FIRE = 4
#: Sent markers one fire will read a timestamp for. This is the one part of
#: either backfill that costs a call per message
#: (``messages.get(format="minimal")``, five quota units), so it is bounded
#: tightly and checked against the deadline before every single message.
SENT_STAMPS_PER_FIRE = 100
#: Which sent walk a connection has had. A record of another version, or of
#: none, has its walk made again, once: the new version is on it from that
#: walk's first fire. 2 (2026-12-02): the walks of before could miss replies —
#: in a thread the mail backfill reached after they had passed, and in any
#: outage longer than the last-day listing below — and a missed reply is an
#: "Overdue reply" on mail she has answered.
SENT_WALK_VERSION = 2
#: Once the historical walk is done, every build re-lists the last day of sent
#: mail: one call, and it cannot miss a reply she sent since the last build.
#: Cheaper and far more robust than a checkpoint that could skip a gap.
SENT_RECENT_LOOKBACK_SECONDS = 86400
#: A Worktree that nothing changed is still rebuilt this often, because two of
#: its columns are made of the passage of time: "Waiting since" turns over at
#: midnight and a thread crosses the chase threshold without any mail
#: arriving. Hourly is well inside a day.
WORKTREE_REFRESH_SECONDS = 3600
#: How long a lease lasts from the moment it is taken or extended. It is
#: extended before every write, so what it has to outlast is one write — two
#: reads and a send, each under its own deadline — not the whole fire.
LEASE_SECONDS = 300
#: What a fire that lost its lease reports. Nothing was written after the
#: loss, and the fire that holds the lease reads the same mail.
SKIPPED_LEASE_LOST = "lease taken over by a later fire"
POLL_INTERVAL_SECONDS = 300
SHEET_RECHECK_SECONDS = 3600
#: How long a ``filtered`` answer about the Inbox tab's order stands before
#: a fire looks at the rows again. A day: her filter is how she works, not a
#: condition waiting to clear, so the hourly check carries the answer forward
#: (``ordering_known``) and reads nothing about the rows. A re-check from the
#: panel looks afresh at once.
FILTER_RECHECK_SECONDS = 86400
#: When the history checkpoint is unusable: re-list from the time that
#: checkpoint was taken — the last poll that got through all of its mail —
#: less a day, and let the id map drop what is already on the sheet. The
#: listing is followed to its end; it is ids only, 500 to a call.
FALLBACK_LOOKBACK_SECONDS = 86400
RECENT_FIRES_WINDOW_SECONDS = 86400

#: The staged switch for the focus tabs: ``off`` (the default in code) |
#: ``users:<12-char user-id prefixes>`` | ``on``. Read on every fire. Off
#: means nothing is created, nothing is written and nothing is deleted.
FOCUS_SWITCH = "INBOX_FOCUS_TABS"
#: ``focus.<tab>.error`` when a defect of ours, not Sheets, kept a build off
#: its tab. Our words: an exception's own could carry anything.
FOCUS_INTERNAL_ERROR = "An internal error (logged)."
#: A Gmail grant revoked for longer than this is said out loud by the cron,
#: once an hour: such a connection is on no list the cron polls, so nothing
#: else would ever mention it (2026-12-08: one sat revoked for eight days).
REVOKED_WARN_AFTER_SECONDS = 86400

BACKFILL_NOT_STARTED = "not_started"
BACKFILL_RUNNING = "running"
BACKFILL_DONE = "done"

STATUS_OK = "ok"
STATUS_NEEDS_REVIEW = "needs_review"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Lifecycle — connect, sheet, disconnect, status
# --------------------------------------------------------------------------- #

def _breaker_trips() -> int:
    """``INBOX_SHEET_BREAKER_TRIPS`` — consecutive unreachable fires that open
    the breaker. Bounded 1..20; anything unreadable is the default, said so."""
    raw = os.environ.get("INBOX_SHEET_BREAKER_TRIPS", "")
    try:
        return max(1, min(int(raw), 20)) if raw else SHEET_BREAKER_TRIPS_DEFAULT
    except ValueError:
        logger.warning("INBOX_SHEET_BREAKER_TRIPS=%r is not a number — using default", raw)
        return SHEET_BREAKER_TRIPS_DEFAULT


def _breaker_cooloff_seconds() -> float:
    """``INBOX_SHEET_BREAKER_COOLOFF_SECONDS`` — how long an open breaker skips
    the connection. Bounded to one poll interval .. one day."""
    raw = os.environ.get("INBOX_SHEET_BREAKER_COOLOFF_SECONDS", "")
    try:
        return (
            max(float(POLL_INTERVAL_SECONDS), min(float(raw), 86400.0)) if raw
            else SHEET_BREAKER_COOLOFF_DEFAULT_SECONDS
        )
    except ValueError:
        logger.warning("INBOX_SHEET_BREAKER_COOLOFF_SECONDS=%r is not a number — using default", raw)
        return SHEET_BREAKER_COOLOFF_DEFAULT_SECONDS


def _breaker_open_until(doc: dict) -> datetime | None:
    """When the connection's Sheets breaker closes, or ``None`` when it is
    not open. Read with a default: every document written before the breaker
    existed has no ``sheet_breaker`` map."""
    return _parse_iso((doc.get("sheet_breaker") or {}).get("open_until"))


# --------------------------------------------------------------------------- #
# The global model breaker
# --------------------------------------------------------------------------- #

def _model_breaker_cooloff_seconds() -> float:
    """``INBOX_MODEL_BREAKER_COOLOFF_SECONDS`` — how long one provider refusal
    pauses every inbox before the next probe. Bounded to one poll interval ..
    one day; anything unreadable is the default, said so."""
    raw = os.environ.get("INBOX_MODEL_BREAKER_COOLOFF_SECONDS", "")
    try:
        return (
            max(float(POLL_INTERVAL_SECONDS), min(float(raw), 86400.0)) if raw
            else MODEL_BREAKER_COOLOFF_DEFAULT_SECONDS
        )
    except ValueError:
        logger.warning("INBOX_MODEL_BREAKER_COOLOFF_SECONDS=%r is not a number — using default", raw)
        return MODEL_BREAKER_COOLOFF_DEFAULT_SECONDS


def _model_breaker_reason(exc: ModelRefused, cooloff: float) -> str:
    minutes = max(1, int(round(cooloff / 60)))
    return (
        f"{str(exc).rstrip('.')}. Every inbox is paused: one test call is made every "
        f"{minutes} min and polling resumes on its own once it succeeds. Mail is delayed, "
        "not lost."
    )


def model_breaker_view(doc: dict | None) -> dict:
    """The breaker as the panel and the cron envelope show it. Every key is
    present; all but ``open`` are null while it is closed. ``open`` stays true
    after ``open_until`` has passed until a probe actually closes it — no mail
    is summarised in between, so "open" is the truth."""
    doc = doc or {}
    is_open = bool(doc.get("open"))
    return {
        "open": is_open,
        "open_until": (doc.get("open_until") or None) if is_open else None,
        "reason": (doc.get("reason") or None) if is_open else None,
        "since": (doc.get("since") or None) if is_open else None,
        "status": doc.get("status") if is_open else None,
    }


@dataclass(frozen=True)
class ModelGate:
    """What the cron learns once, before any user's fire. ``open`` means no
    fire may summarise this time; ``probed`` that this call made the one
    probe of the cool-off."""

    open: bool
    probed: bool = False
    view: dict = field(default_factory=lambda: model_breaker_view(None))


def model_gate(now: datetime | None = None) -> ModelGate:
    """Read the global model breaker and, when its cool-off is over, make the
    ONE probe call that decides whether it closes.

    * closed → ``open=False``, nothing else read or called.
    * cooling off → ``open=True``; no model call.
    * cool-off over → claim the probe in a transaction (of two overlapping
      cron fires exactly one wins; the loser reads it as open) and send
      :func:`summarise.probe`. An answer closes the breaker for everyone. A
      refusal re-arms it with a fresh reason. Anything inconclusive (a
      timeout, a 5xx, no key) keeps it shut for another cool-off — the claim
      already pushed ``open_until`` — with the result recorded.

    A Firestore failure here propagates: the cron answers 503 rather than
    poll on a guess."""
    now = now or _utcnow()
    doc = firestore_repo.get_inbox_model_breaker()
    state = firestore_repo.inbox_model_breaker_state(doc, now)
    if state == firestore_repo.MODEL_BREAKER_CLOSED:
        return ModelGate(open=False)
    if state == firestore_repo.MODEL_BREAKER_OPEN:
        return ModelGate(open=True, view=model_breaker_view(doc))
    cooloff = _model_breaker_cooloff_seconds()
    until = now + timedelta(seconds=cooloff)
    if not firestore_repo.claim_inbox_model_probe(now=now, until=until):
        return ModelGate(
            open=True, view=model_breaker_view(firestore_repo.get_inbox_model_breaker() or doc)
        )
    previous = doc or {}
    try:
        summarise.probe(summarise.build_llm())
    except ModelRefused as exc:
        written = firestore_repo.open_inbox_model_breaker(
            now=now, until=until, reason=_model_breaker_reason(exc, cooloff), status=exc.status,
        )
        logger.error(
            "a12 model breaker still OPEN after its probe: status=%s next_probe=%s",
            exc.status, until.isoformat(),
        )
        return ModelGate(open=True, probed=True, view=model_breaker_view(written))
    except (ModelCallFailed, ModelUnavailable, InboxOffline) as exc:
        written = firestore_repo.open_inbox_model_breaker(
            now=now, until=until, reason=str(previous.get("reason") or str(exc)),
            status=previous.get("status"), probe_result=f"inconclusive: {exc}",
        )
        logger.warning(
            "a12 model breaker kept OPEN: the probe was inconclusive (%s); next probe at %s",
            exc, until.isoformat(),
        )
        return ModelGate(open=True, probed=True, view=model_breaker_view(written))
    if not firestore_repo.close_inbox_model_breaker(now=now, probe_at=now, open_until=until):
        # A refusal re-armed it while the probe ran; that answer is newer.
        logger.warning(
            "a12 model breaker kept OPEN: the probe got an answer, but a refusal re-armed the "
            "breaker while it ran; the next probe decides"
        )
        return ModelGate(
            open=True, probed=True, view=model_breaker_view(firestore_repo.get_inbox_model_breaker()),
        )
    logger.warning(
        "a12 model breaker CLOSED: the probe got an answer; polling resumes for every inbox "
        "(open since %s, status=%s)", previous.get("since"), previous.get("status"),
    )
    return ModelGate(open=False, probed=True)


#: The one refusal status that can be about a single email: a 403 that is not
#: moderation (a model or a content policy that will not take it). 401 and
#: 402 never are — no email causes an auth or a payment refusal — so they are
#: always the account: never charged, no row, the breaker, the checkpoint held
#: (owner decision 2026-12-01, after a window that read every refusal as
#: per-message burned rows when the account died again after a good probe,
#: and a window that held refusals back looped on two poison emails).
AMBIGUOUS_REFUSALS = frozenset({403})


def _per_message_until(doc: dict | None) -> datetime | None:
    """Until when a non-moderation 403 is one message's, not the account's:
    one cool-off after the last probe that got an answer (``closed_at``). The
    probe sent a call as large as a real one and was answered, so a 403 on a
    real call inside that window is about that call — an email a model or a
    content policy will not take — and pausing every inbox for it would loop:
    the probe passes, the same email is refused, the breaker opens again.
    ``None`` while the breaker is open, or when no probe has closed it. Never
    applies to 401/402 (:data:`AMBIGUOUS_REFUSALS`)."""
    doc = doc or {}
    if doc.get("open") or doc.get("probe_result") != "ok":
        return None
    closed = _parse_iso(doc.get("closed_at"))
    if closed is None:
        return None
    return closed + timedelta(seconds=_model_breaker_cooloff_seconds())


def _open_model_breaker(exc: ModelRefused, now: datetime) -> str:
    """One fire was refused: open the breaker for every connection and return
    the sentence ``last_poll`` carries. A store failure is logged and does not
    hide the refusal — the fire still reports it, and the cron still stops."""
    cooloff = _model_breaker_cooloff_seconds()
    until = now + timedelta(seconds=cooloff)
    reason = _model_breaker_reason(exc, cooloff)
    try:
        firestore_repo.open_inbox_model_breaker(now=now, until=until, reason=reason, status=exc.status)
    except Exception:  # noqa: BLE001 — the refusal is still reported; say this too
        logger.exception("a12: could not store the open model breaker")
    logger.error(
        "a12 model breaker OPEN: status=%s cooloff_min=%d until=%s — every inbox paused, "
        "checkpoints held",
        exc.status, max(1, int(round(cooloff / 60))), until.isoformat(),
    )
    return reason


# --------------------------------------------------------------------------- #
# Reserves and deferral
# --------------------------------------------------------------------------- #

def _worktree_backfilling(doc: dict) -> bool:
    """Is either Worktree backfill still going, a sent marker still waiting
    for its timestamp, or the sent walk one of before
    :data:`SENT_WALK_VERSION`? Read with defaults: a document from before the
    Worktree has neither sub-map, which is "not started".

    And a thread walk that says ``done`` beside a Worktree with more untagged
    messages than the walk gave up on is not done: the records it stood on
    are gone, and the next build starts it over (:func:`_backfill_thread_ids`).
    The build after a finished walk never leaves more untagged than
    ``unresolved``, so this cannot stay true."""
    thread_backfill = doc.get("thread_backfill") or _fresh_thread_backfill()
    sent_backfill = doc.get("sent_backfill") or _fresh_sent_backfill()
    untagged = int((doc.get("worktree") or {}).get("untagged") or 0)
    return (
        any(sub.get("state") != BACKFILL_DONE for sub in (thread_backfill, sent_backfill))
        or int(sent_backfill.get("unstamped") or 0) > 0
        or sent_backfill.get("walk") != SENT_WALK_VERSION
        or untagged > int(thread_backfill.get("unresolved") or 0)
    )


def _reserve_seconds(doc: dict, *, focus: bool = False) -> float:
    """What this fire must keep back from its share before any work: the
    writes and the persist always; the full Worktree reserve only while its
    backfills run; just the tab's read and write once they are done; nothing
    more for a tab that is not ours (claimed, or set-up has not looked) —
    unless a focus tab is written for this user (``focus``): that is made by
    the same build, which then runs whoever the Worktree tab belongs to."""
    standing = str((doc.get("sheet") or {}).get("worktree") or "")
    if standing != WORKTREE_OURS and not (focus and standing):
        return WRITE_RESERVE_SECONDS
    if _worktree_backfilling(doc):
        return WRITE_RESERVE_SECONDS + WORKTREE_RESERVE_SECONDS
    return WRITE_RESERVE_SECONDS + WORKTREE_WRITE_RESERVE_SECONDS


def _deferral_reason(left: float, reserve: float) -> str:
    return (
        f"This poll was postponed: the scheduled run had {max(0, int(left))}s left for this "
        f"inbox and {int(reserve + MIN_WORK_SECONDS)}s are needed ({int(reserve)}s kept back "
        "for writing, the rest for reading mail). It goes earlier on a later run. Mail is "
        "delayed, not lost."
    )


class _Deferred(RuntimeError):
    """Raised inside a leased fire whose share is gone before work starts."""


def _record_deferred(user_id: str, doc: dict, reason: str, now: datetime) -> None:
    previous = doc.get("deferred") or {}
    try:
        firestore_repo.save_inbox_connection(user_id, {"deferred": {
            "at": _iso(now), "reason": reason, "count": int(previous.get("count") or 0) + 1,
        }})
    except Exception:  # noqa: BLE001 — bookkeeping; the report still says deferred
        logger.exception("a12: could not record the deferral for user %s", user_label(user_id))


def defer(user_id: str, *, reason: str, now: datetime | None = None) -> "FireReport":
    """A user the cron had no share left for: recorded on the panel and
    reported ``deferred`` (not ok), with nothing taken or written. One read
    and one write; a failure of either is logged and the report stands."""
    now = now or _utcnow()
    try:
        doc = firestore_repo.get_inbox_connection(user_id) or {}
    except Exception:  # noqa: BLE001 — bookkeeping; the report still says deferred
        logger.exception("a12: could not read the connection to defer user %s", user_label(user_id))
        doc = {}
    if doc:
        _record_deferred(user_id, doc, reason, now)
    return FireReport(user_id=user_id, ok=False, deferred=reason)


def _fresh_backfill(now: datetime) -> dict:
    return {
        "state": BACKFILL_NOT_STARTED,
        "cursor": None,
        "done": 0,
        "total": None,
        # Fixed at connect time so every page of the listing sees one window.
        "since_epoch": int((now - timedelta(days=BACKFILL_DAYS)).timestamp()),
    }


def _same_address(a: str, b: str) -> bool:
    return bool(a) and bool(b) and a.strip().lower() == b.strip().lower()


def connect(user_id: str, *, code: str, state: str, email: str) -> dict:
    """Finish the consent: read the profile for the address and the history
    checkpoint, prove the mailbox is the caller's own, then seal the token
    and store the connection. Reads no mail.

    ``email`` is the caller's verified sign-in address. A grant for any other
    mailbox is revoked at Google (best effort) and refused before anything is
    sealed or saved; the refusal never names the other mailbox."""
    gmail_oauth.require_token_key()  # fail before Google is involved
    tokens = gmail_oauth.complete(user_id, code=code, state=state)
    creds = gmail_oauth.credentials(tokens.refresh_token, access_token=tokens.access_token)
    profile = gmail_client.profile(gmail_client.service(creds))
    if not _same_address(str(profile.get("email") or ""), email):
        gmail_oauth.revoke(tokens.refresh_token)  # do not leave a stray grant behind
        logger.warning("a12: connect refused for user %s — the mailbox is not the caller's", user_label(user_id))
        raise ExchangeFailed(
            "That Google account is not the one you are signed in with — "
            f"connect the mailbox for {email} instead."
        )
    sealed = gmail_oauth.seal(tokens.refresh_token)
    now = _utcnow()
    doc = firestore_repo.save_inbox_connection(user_id, {
        "gmail": {
            "connected": True,
            "address": profile["email"],
            "connected_at": _iso(now),
            "revoked_at": None,
        },
        "refresh_token_enc": sealed,
        "checkpoint": {"history_id": profile["history_id"], "updated_at": _iso(now)},
        "backfill": _fresh_backfill(now),
        "needs_review": 0,
        "recent_fires": [],
        "last_poll": None,
        "lease_until": None,
        "lease_owner": None,
    })
    return _activate_backfill(user_id, doc)


def set_sheet(user_id: str, ref: str, *, email: str) -> dict:
    spreadsheet_id = parse_sheet_ref(ref)
    if not spreadsheet_id:
        raise ValueError("That does not look like a Google Sheet link or id.")
    # A sheet set (or set again) by hand gets its own re-triage pass: it may
    # be an older sheet whose rows predate the Action column.
    return _check_and_store(
        user_id, spreadsheet_id, email=email,
        extra={"retriage": {"state": RETRIAGE_RUNNING, "skipped": []}},
    )


def recheck_sheet(user_id: str, *, email: str) -> dict:
    doc = firestore_repo.get_inbox_connection(user_id) or {}
    spreadsheet_id = (doc.get("sheet") or {}).get("id")
    if not spreadsheet_id:
        raise ValueError("No sheet has been set yet.")
    # The same sheet, checked from the panel, with no lease: what this check
    # could not do about a focus tab says nothing about a tab that exists.
    return _check_and_store(user_id, spreadsheet_id, email=email, known_focus=doc.get("focus"))


def is_mr_sheet(spreadsheet_id: str) -> bool:
    """Is this Marketing Research's primary tracker or a sheet connected to
    it? Read through MR's own config and registry — this agent keeps no copy.
    A registry that cannot be read is not a "no": the check fails loudly and
    nothing is written."""
    try:
        from marketing_research_agent import config as mr_config
        from marketing_research_agent import sources_registry

        if spreadsheet_id == str(mr_config.SHEETS_SPREADSHEET_ID or ""):
            return True
        return sources_registry.find_source(spreadsheet_id) is not None
    except Exception as exc:  # noqa: BLE001 — fail closed, with the reason logged
        logger.error("a12: could not read the MR sheet registry: %s", type(exc).__name__)
        raise SheetsUnavailable(
            "Could not confirm this sheet is not a Marketing Research tracker; nothing was written."
        ) from exc


def _check_and_store(
    user_id: str, spreadsheet_id: str, *, email: str, extra: dict | None = None,
    reorder: bool = False, hold: "_Lease | None" = None, ordering_known: str = "",
    known_focus: dict | None = None,
) -> dict:
    """MR's sheets are refused before Google is asked anything; every other
    sheet goes through ``sheet_writer.check``, which proves the caller owns
    or edits it before its first write. ``checked_for`` records whose
    address the answer holds for, so a fire for anyone else re-checks.

    ``reorder`` is passed by the fire and by nothing else, with its lease as
    ``hold``: the one-time newest-first sort moves rows, and only the holder
    of the lease may. ``ordering_known`` is the stored ``filtered`` answer a
    fire carries forward so the hourly check reads nothing about the rows;
    ``ordering_at`` is rewritten only when the rows were actually looked at,
    so it dates the answer and not the last time it was repeated.

    ``known_focus`` is the focus tabs' record for THIS sheet as the caller
    read it, passed only by a re-check from the panel (which holds no lease):
    a tab on record as the agent's is not marked ``failed`` by such a pass
    (:func:`_focus_standing`)."""
    if is_mr_sheet(spreadsheet_id):
        result = SheetCheck(CHECK_MR_SOURCE, "")
    else:
        # Set-up is asked for the focus tabs only where the switch covers this
        # user; for everyone else the call is the one it has always been.
        wanted = _focus_keys(user_id)
        result = sheet_writer.check(
            spreadsheet_id, caller_email=email, reorder=reorder, hold=hold,
            ordering_known=ordering_known, **({"focus": wanted} if wanted else {}),
        )
    carried = bool(ordering_known) and result.ordering == ordering_known
    checked_at = _iso(_utcnow())
    focus = _focus_safely(
        "what set-up found about the focus tabs", user_id, {}, _focus_standing, result,
        known=known_focus if hold is None else None,
    )
    doc = firestore_repo.save_inbox_connection(user_id, {
        # What set-up found about each focus tab it was asked for. Absent —
        # the key itself — whenever it was not asked: nothing is written for
        # a user the switch does not cover.
        **({"focus": focus} if focus else {}),
        "sheet": {
            "id": spreadsheet_id,
            "url": sheet_url(spreadsheet_id),
            "title": result.title if result.status == CHECK_OK else "",
            "check": result.status,
            "checked_at": checked_at,
            "checked_for": str(email or "").strip().lower(),
            # applied / already / failed: a refused formatting pass is on the
            # record here, not only in a log line.
            "formatting": result.formatting,
            # ours / claimed — and "" for every answer that is not ``ok``,
            # which has no standing to report. Written on EVERY check, so a
            # sheet that stops being the caller's cannot leave a stale
            # ``ours`` behind for the Worktree pass to write through. This is
            # the key :func:`_worktree_pass` gates on: without it the tab is
            # created and styled and then never filled.
            "worktree": result.worktree,
            # Which tab that is. The Worktree pass compares it with the tab it
            # last filled (``worktree.tab``): a tab made again is empty.
            "worktree_id": result.worktree_sheet_id,
            # applied / already / pending / blocked / filtered — and "" for
            # an answer that is not ``ok``. ``pending`` is re-checked by the
            # next fire; ``blocked`` an hour later; ``filtered`` a day later
            # (:func:`_ensure_sheet_checked`).
            "ordering": result.ordering,
            # Why the tab is not in newest-first order, or that her filter is
            # being left alone, in words for the panel; "" whenever it is in
            # order, or has not been tried.
            "ordering_note": result.ordering_note,
            # When the rows were last looked at for their order. Kept as it
            # was when a check only carried a ``filtered`` answer forward.
            **({} if carried else {"ordering_at": checked_at}),
            # The Dashboard: ours / claimed / failed / off, and "" for an
            # answer that is not ``ok`` — written on every check for the same
            # reason as ``worktree``: the plan is written only through
            # ``ours``, and a stale one must not outlive the sheet's standing.
            "dashboard": result.dashboard,
            "dashboard_id": result.dashboard_sheet_id,
            "dashboard_note": {
                dashboard.CLAIMED: dashboard.CLAIMED_NOTE,
                dashboard.UNSUPPORTED_LOCALE: dashboard.UNSUPPORTED_LOCALE_NOTE,
            }.get(result.dashboard, ""),
            # When this check (re-)made the tab. The plan remembers which
            # tab it was written to by this stamp, so a tab re-made under the
            # same sheet id still gets the plan back on the next fire.
            **({"dashboard_made": checked_at} if result.dashboard_created else {}),
            # The spreadsheet's own zone, read at every check; kept as it was
            # when a check did not carry one.
            **({"time_zone": result.time_zone} if result.time_zone else {}),
        },
        **(extra or {}),
    })
    return _activate_backfill(user_id, doc)


def _activate_backfill(user_id: str, doc: dict) -> dict:
    """Gmail connected and the sheet ok → the backfill is ``running`` so the
    panel says so now; the cron does the work."""
    connected = bool((doc.get("gmail") or {}).get("connected"))
    sheet_ok = (doc.get("sheet") or {}).get("check") == CHECK_OK
    backfill = dict(doc.get("backfill") or _fresh_backfill(_utcnow()))
    if connected and sheet_ok and backfill.get("state", BACKFILL_NOT_STARTED) == BACKFILL_NOT_STARTED:
        backfill["state"] = BACKFILL_RUNNING
        doc = firestore_repo.save_inbox_connection(user_id, {"backfill": backfill})
    return doc


@dataclass(frozen=True)
class Disconnected:
    doc: dict
    #: ``True`` only when Google confirmed the grant is revoked. ``False``
    #: covers offline, unreachable, refused, and "no usable token was stored".
    google_revoked: bool


def _revoke_stored_grant(doc: dict) -> bool:
    sealed = doc.get("refresh_token_enc")
    if not sealed:
        return False
    try:
        plain = gmail_oauth.open_(str(sealed))
    except (RevokedGrant, TokenKeyMissing, SealedTokenUnreadable):
        return False
    return gmail_oauth.revoke(plain)


def disconnect(user_id: str) -> Disconnected:
    """Revoke the grant at Google (best effort), then delete the hub's
    records and the token — whatever Google answered — and keep the sheet
    reference. The result says whether Google confirmed the revoke, so the
    panel never claims a permission was removed when it was not."""
    before = firestore_repo.get_inbox_connection(user_id) or {}
    revoked = _revoke_stored_grant(before)
    firestore_repo.delete_inbox_messages(user_id)
    plan = _announce_disconnected(user_id, before, hold=None, now=_utcnow())
    doc = firestore_repo.save_inbox_connection(
        user_id,
        {
            "needs_review": 0,
            "recent_fires": [],
            "last_poll": None,
            # With the owner: a fire still running for the connection that
            # was just removed finds the lease is not its own and stops.
            "lease_until": None,
            "lease_owner": None,
            "backfill": _fresh_backfill(_utcnow()),
            # The thread ids and the sent markers were the tracking rows just
            # deleted: both walks start over on the next connection.
            # ``worktree`` is kept: it records what is on the tab, and a
            # disconnect leaves the tab as it is.
            "thread_backfill": _fresh_thread_backfill(),
            "sent_backfill": _fresh_sent_backfill(),
            **({"plan": plan} if plan is not None else {}),
        },
        clear=("refresh_token_enc", "gmail", "checkpoint"),
    )
    return Disconnected(doc=doc, google_revoked=revoked)


def purge_without_access(user_ids: list[str], *, deadline: float) -> int:
    """Disconnect — revoke and clear, exactly as :func:`disconnect` — each of
    ``user_ids``: connections whose user the caller found to have lost access
    to a12 (deleted, no longer admitted at sign-in, or confined to GEO). Their
    token must not sit sealed and silently resume polling if access ever
    returns. Stops at ``deadline`` (a ``time.monotonic()`` value); the rest are
    still connected, so the next fire finds them again. Returns how many were
    disconnected."""
    purged = 0
    for user_id in user_ids:
        if time.monotonic() >= deadline:
            break
        result = disconnect(user_id)
        purged += 1
        logger.warning(
            "a12: disconnected user %s who no longer has access (google_revoked=%s)",
            user_label(user_id), result.google_revoked,
        )
    return purged


def rows_in_window(recent_fires: list, now: datetime) -> int:
    floor = now - timedelta(seconds=RECENT_FIRES_WINDOW_SECONDS)
    total = 0
    for entry in recent_fires or []:
        at = _parse_iso((entry or {}).get("at"))
        if at and at >= floor:
            total += int((entry or {}).get("rows") or 0)
    return total


def _trim_recent(recent_fires: list, now: datetime) -> list[dict]:
    floor = now - timedelta(seconds=RECENT_FIRES_WINDOW_SECONDS)
    kept = []
    for entry in recent_fires or []:
        at = _parse_iso((entry or {}).get("at"))
        if at and at >= floor:
            kept.append({"at": (entry or {}).get("at"), "rows": int((entry or {}).get("rows") or 0)})
    return kept


def status_payload(user_id: str, *, now: datetime | None = None) -> dict:
    """What the panel renders, in one read of the caller's own document and
    one of the global model breaker.
    Every key is present for every caller — a user who never connected gets
    nulls. ``enabled`` is always true: any signed-in user who reaches this may
    use a12 (a GEO-only account is refused by the scope wall before it gets
    here). The field stays because the console reads it. The sealed token is
    never here."""
    now = now or _utcnow()
    doc = firestore_repo.get_inbox_connection(user_id) or {}
    gmail = doc.get("gmail") or {}
    sheet = doc.get("sheet") or {}
    backfill = doc.get("backfill") or {}
    last_poll = doc.get("last_poll") or {}
    breaker = doc.get("sheet_breaker") or {}
    open_until = _breaker_open_until(doc)
    breaker_open = open_until is not None and now < open_until
    model = model_breaker_view(firestore_repo.get_inbox_model_breaker())
    model_until = _parse_iso(model["open_until"])
    deferred = doc.get("deferred") or {}
    connected = bool(gmail.get("connected"))
    last_at = _parse_iso(last_poll.get("at"))
    next_poll = None
    if connected:
        next_poll = _iso(last_at + timedelta(seconds=POLL_INTERVAL_SECONDS)) if last_at else _iso(now)
        if breaker_open:
            # Fires still come every five minutes, but each is skipped until
            # the cool-off ends: that is the next time mail is really tried.
            next_poll = _iso(open_until)
        if model["open"] and model_until is not None and model_until > _parse_iso(next_poll):
            # The same for the model breaker, for every inbox at once.
            next_poll = _iso(model_until)
    return {
        "enabled": True,
        "service_account_email": sheet_writer.service_account_email(),
        "gmail": {
            "connected": connected,
            "address": gmail.get("address") or None,
            "connected_at": gmail.get("connected_at") or None,
        },
        "sheet": {
            "id": sheet.get("id") or None,
            "url": sheet.get("url") or None,
            "title": sheet.get("title") or None,
            "check": sheet.get("check") or None,
            "checked_at": sheet.get("checked_at") or None,
            # All read with a default: a document stored before they existed
            # has none. ``ordering`` is one of applied / already / pending /
            # blocked / filtered; ``filtered`` (added 10-19) is her own basic
            # filter being left alone, and is information, not a warning.
            "ordering": sheet.get("ordering") or None,
            "ordering_note": sheet.get("ordering_note") or None,
        },
        "backfill": {
            "state": backfill.get("state") or None,
            "done": int(backfill.get("done") or 0),
            "total": backfill.get("total"),
        },
        "last_poll": {
            "at": last_poll.get("at") or None,
            "ok": last_poll.get("ok"),
            "messages_read": int(last_poll.get("messages_read") or 0),
            "error": last_poll.get("error") or None,
        },
        "next_poll_at": next_poll,
        # Read with a default on the console (deploy skew): absent before 10-19.
        "sheet_breaker": {
            "open": breaker_open,
            "open_until": _iso(open_until) if breaker_open else None,
            "failures": int(breaker.get("failures") or 0),
        },
        # Added 2026-12-01, both read with a default on the console. The model
        # breaker is GLOBAL — the same for every caller — and says why no
        # inbox is being summarised. ``deferred`` is this inbox's last poll
        # that was postponed for want of time; ``count`` is how many since the
        # last poll that completed, and every key is null/0 once one does.
        "model_breaker": model,
        "deferred": {
            "at": deferred.get("at") or None,
            "reason": deferred.get("reason") or None,
            "count": int(deferred.get("count") or 0),
        },
        # Added 2026-12-08, read with a default on the console: one entry per
        # focus tab ("Act within 3 days"). ``state`` is ours / claimed /
        # deleted / failed / off — off whenever ``INBOX_FOCUS_TABS`` does not
        # cover the caller — or null before set-up has looked; ``note`` is
        # the sentence for a tab that is not simply up to date.
        "focus": _focus_status(user_id, doc),
        "rows_24h": rows_in_window(doc.get("recent_fires") or [], now),
        "needs_review": int(doc.get("needs_review") or 0),
        "generated_at": _iso(now),
    }


# --------------------------------------------------------------------------- #
# The fire
# --------------------------------------------------------------------------- #

@dataclass
class FireReport:
    """What one user's fire did, in counts. No addresses, no content."""

    user_id: str
    ok: bool = True
    skipped: str | None = None
    error: str | None = None
    new_rows: int = 0
    retried_rows: int = 0
    retriaged_rows: int = 0
    messages_read: int = 0
    needs_review_added: int = 0
    backfill_state: str | None = None
    backfill_done: int = 0
    backfill_total: int | None = None
    #: Tracking documents given a thread id this fire (the one-time backfill).
    threads_tagged: int = 0
    #: Sent messages newly marked, and markers given their timestamp.
    sent_marked: int = 0
    sent_stamped: int = 0
    #: Rows the Worktree tab was given this fire; 0 when nothing changed and
    #: the rewrite was skipped, which is the common case.
    worktree_rows: int = 0
    unreached: bool = False
    #: Why this fire was postponed without starting (its share could not cover
    #: the reserves plus :data:`MIN_WORK_SECONDS`), or ``None``. A deferred
    #: fire has ``ok=False`` and no ``error``: not a failure, not a success.
    deferred: str | None = None
    #: The provider refused the account on this fire and the global model
    #: breaker is now open — the cron stops firing the rest.
    model_refused: bool = False
    #: What today's plan did on this fire, when it tried: ``ok``, ``empty``
    #: or ``unavailable:<code>``. ``None`` on the (common) fire that did not
    #: try. Codes only, never the plan's words.
    plan: str | None = None
    seconds: float = 0.0

    @property
    def idle(self) -> bool:
        return self.ok and self.skipped is None and not (
            self.messages_read or self.new_rows or self.retried_rows
        )

    def as_dict(self) -> dict:
        out = asdict(self)
        out.pop("user_id")
        return out


@dataclass
class _Work:
    """The state one fire accumulates before it writes anything."""

    user_id: str
    gmail: object
    llm: object
    deadline: float
    #: The connected mailbox's own address, so a message's direction ("did we
    #: send this?") is decided once, here, and stored with the message.
    address: str = ""
    id_map: dict[str, int] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    new_rows: list[RowFacts] = field(default_factory=list)
    updated_rows: dict[int, RowFacts] = field(default_factory=dict)
    retry_docs: dict[str, dict] = field(default_factory=dict)
    messages_read: int = 0
    needs_review_added: int = 0
    recovered: int = 0
    retriaged: int = 0
    threads_tagged: int = 0
    sent_marked: int = 0
    sent_stamped: int = 0
    worktree_rows: int = 0
    model_failures: int = 0
    #: Ids whose ``needs_review`` this fire came from a TRANSIENT provider
    #: failure (a timeout, a connection error, 408, 429, 5xx) rather than an
    #: answer. Never charged as an attempt: a new row starts at 0, a retry
    #: keeps its count, and the re-triage does not give up on it. Any other
    #: 4xx is an answer about the request and is charged (``summarise``).
    call_failed: set[str] = field(default_factory=set)
    #: The fire's start, and the end of the window in which a refusal is one
    #: message's (:func:`_per_message_until`); ``None`` outside one.
    now: datetime | None = None
    per_message_until: datetime | None = None
    #: Ids a refusal was already read as theirs alone on an earlier fire (the
    #: tracking document's ``refused_status``): read the same way again,
    #: whenever it comes, so one email can never open the breaker for all.
    known_refused: set[str] = field(default_factory=set)
    #: Ids refused as theirs alone this fire, with the status, for the record.
    refused: dict[str, int] = field(default_factory=dict)
    unreached: bool = False
    #: The mail backfill reached the end of its listing on this fire.
    backfill_ended: bool = False
    #: ``(every open process, inbox rows, thread ids)`` from this fire's Worktree
    #: build — what today's plan is made from, so the plan reads nothing the
    #: build did not already read. ``None`` when no build ran.
    plan_inputs: tuple | None = None
    #: Today's plan on this fire: its outcome for the report, and whether its
    #: call opened the global model breaker (the cron then stops, as for a
    #: triage refusal; the breaker itself is opened once, by ``daily_plan``).
    plan_outcome: str | None = None
    model_refused: bool = False
    #: ``{tab key: record}`` for the focus tabs this fire's build looked at —
    #: stored under ``focus`` with the rest. ``None`` when no build did, which
    #: is every fire of a user the switch does not cover.
    focus: dict | None = None

    def out_of_time(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.unreached = True
            return True
        return False

    def take(self, message_id: str) -> bool:
        """Claim an id for this fire; false if the sheet or this fire has it."""
        if not message_id or message_id in self.id_map or message_id in self.seen:
            return False
        self.seen.add(message_id)
        return True

    def refusal_is_per_message(self, message_id: str, status: int) -> bool:
        """Only an ambiguous status (a non-moderation 403) can be one
        message's: refused alone before, or inside the post-probe window. A
        401 or 402 is the account, every time."""
        if status not in AMBIGUOUS_REFUSALS:
            return False
        if message_id in self.known_refused:
            return True
        return (
            self.per_message_until is not None and self.now is not None
            and self.now < self.per_message_until
        )

    def triage(self, message_id: str) -> RowFacts | None:
        """Fetch and summarise one message; ``None`` if it no longer exists."""
        try:
            message = gmail_client.fetch(self.gmail, message_id)
        except MessageGone:
            return None
        self.messages_read += 1
        try:
            # A ModelRefused (401/402/403) is the whole account — it abandons
            # the fire before any row exists — unless it is read as this
            # message's alone (:meth:`refusal_is_per_message`).
            verdict: Verdict | Rejected = summarise.summarise(message, llm=self.llm)
            self.model_failures = 0
            self.call_failed.discard(message_id)  # the latest call for an id decides
        except ModelRefused as exc:
            if not self.refusal_is_per_message(message_id, exc.status):
                raise
            logger.warning(
                "a12 %s: refused status=%s %s; read as this message's needs_review, the model "
                "breaker is left closed", message_id, exc.status,
                "again (refused alone before)" if message_id in self.known_refused
                else "within one cool-off of a probe that got an answer",
            )
            self.refused[message_id] = exc.status
            self.call_failed.discard(message_id)  # an answer about this message: an attempt
            verdict = Rejected(f"The provider refused this message (HTTP {exc.status}).")
        except ModelCallFailed as exc:
            self.model_failures += 1
            if self.model_failures >= MODEL_FAILURE_TRIP:
                raise ModelUnavailable(
                    f"The model failed on {MODEL_FAILURE_TRIP} messages in a row; "
                    "this poll was abandoned and nothing was written."
                ) from exc
            if exc.transient:  # no answer: retried for free
                self.call_failed.add(message_id)
            else:  # an untyped failure is charged, like before 12-01
                self.call_failed.discard(message_id)
            verdict = Rejected(str(exc))
        return _facts(message, verdict)

    def add_new(self, facts: RowFacts) -> None:
        self.new_rows.append(facts)
        if facts.category == NEEDS_REVIEW:
            self.needs_review_added += 1


def _facts(message: gmail_client.Message, verdict: Verdict | Rejected) -> RowFacts:
    if isinstance(verdict, Verdict):
        return RowFacts(
            message_id=message.id, received_at=message.received_at, sender=message.from_,
            subject=message.subject, category=verdict.category, summary=verdict.summary,
            deadline=verdict.deadline, action=verdict.action, thread_id=message.thread_id,
        )
    return RowFacts(
        message_id=message.id, received_at=message.received_at, sender=message.from_,
        subject=message.subject, category=NEEDS_REVIEW, summary="", deadline=None,
        thread_id=message.thread_id,
    )


def _tracking(facts: RowFacts, *, attempts: int, sheet_row: int | None) -> dict:
    """The retry bookkeeping — all a tracking document held before the
    Worktree. Written on its own for a message that no longer exists, so a
    placeholder cannot blank the facts a real one left behind."""
    status = STATUS_NEEDS_REVIEW if facts.category == NEEDS_REVIEW else STATUS_OK
    return {
        "status": status,
        "attempts": attempts,
        "sheet_row": sheet_row,
        "retry_due": status == STATUS_NEEDS_REVIEW and attempts < 1 + MAX_RETRIES,
    }


def _grouping(facts: RowFacts, *, address: str) -> dict:
    """What a process is made of, stored per message: which thread it belongs
    to, whether we sent it, when it arrived, and what the triage said about
    it. No body and no summary — the sheet holds the prose — and the sender's
    address is reduced to the one bit the rules use, so no mailbox address is
    kept in Firestore."""
    return {
        "thread_id": facts.thread_id or "",
        "from_me": worktree.sent_by(facts.sender, address),
        "received_at": facts.received_at.isoformat(),
        "subject": facts.subject,
        "category": facts.category,
        "deadline": facts.deadline.isoformat() if facts.deadline else None,
        "action": facts.action,
    }


def _message_doc(facts: RowFacts, *, attempts: int, sheet_row: int | None, address: str) -> dict:
    return {
        **_tracking(facts, attempts=attempts, sheet_row=sheet_row),
        **_grouping(facts, address=address),
    }


class LeaseLost(RuntimeError):
    """The lease on this inbox is no longer this fire's: it ran out and a
    later fire took it, or the connection was removed. Deliberately not a
    ``SheetsUnavailable`` — nothing failed, and nothing may be written."""


class _Lease:
    """One fire's hold on its inbox, as ``sheet_writer.Hold``.

    The fire's clock is ``now`` plus what has passed on the monotonic clock
    since it started, so a lease is always measured against the same time
    the store was given when it was taken."""

    def __init__(self, user_id: str, *, owner: str, now: datetime, started: float, until: datetime):
        self.user_id, self.owner = user_id, owner
        self._now, self._started = now, started
        self.until = until

    def moment(self) -> datetime:
        return self._now + timedelta(seconds=time.monotonic() - self._started)

    def prove(self) -> None:
        until = self.moment() + timedelta(seconds=LEASE_SECONDS)
        if not firestore_repo.renew_inbox_lease(
            self.user_id, owner=self.owner, held=self.until.isoformat(), until=until
        ):
            raise LeaseLost(SKIPPED_LEASE_LOST)
        self.until = until

    def cover(self, seconds: float) -> None:
        if (self.until - self.moment()).total_seconds() < seconds:
            self.prove()

    def release(self) -> None:
        firestore_repo.release_inbox_lease(
            self.user_id, owner=self.owner, held=self.until.isoformat()
        )


def fire(
    user_id: str, *, email: str, budget_seconds: float = FIRE_BUDGET_SECONDS,
    now: datetime | None = None,
) -> FireReport:
    """One user's poll. Never raises for a reason the panel should show; those
    land in ``last_poll`` and in the report. A programming error propagates.

    ``email`` is the user's current address from their user record: the
    sheet's ownership is re-proved against it whenever the sheet is
    re-checked."""
    started = time.monotonic()
    now = now or _utcnow()
    report = FireReport(user_id=user_id)
    doc = firestore_repo.get_inbox_connection(user_id)
    if not doc or not (doc.get("gmail") or {}).get("connected"):
        report.skipped = "gmail not connected"
        return report
    open_until = _breaker_open_until(doc)
    if open_until is not None and now < open_until:
        # Sheets could not be reached on the last fires; nothing is asked of
        # Google (or of the lease) until the cool-off ends. Not a failure:
        # the failures that opened the breaker were reported as failures.
        report.skipped = SKIPPED_SHEET_UNREACHABLE
        return report
    breaker = firestore_repo.get_inbox_model_breaker()
    if firestore_repo.inbox_model_breaker_state(breaker, now) != firestore_repo.MODEL_BREAKER_CLOSED:
        # The provider refused the a12 account; nothing would be summarised.
        # Probing is the cron's (``model_gate``), once per cool-off — never a
        # fire's. Not this user's failure: the refusal was reported once.
        report.skipped = SKIPPED_MODEL_BREAKER
        return report
    per_message_until = _per_message_until(breaker)
    reserve = _reserve_seconds(doc, focus=bool(_focus_wanted(user_id, doc)))
    if budget_seconds - reserve < MIN_WORK_SECONDS:
        # Nothing taken, nothing asked of Google: a share smaller than what
        # the fire must keep back would run, do nothing, and call it ok.
        report.ok, report.deferred = False, _deferral_reason(budget_seconds, reserve)
        _record_deferred(user_id, doc, report.deferred, now)
        logger.warning(
            "a12 fire for user %s deferred: share=%.0fs reserve=%.0fs min_work=%.0fs",
            user_label(user_id), budget_seconds, reserve, MIN_WORK_SECONDS,
        )
        return report
    # Read-and-take in one transaction: two overlapping fires cannot both see
    # the lease free. The document it returns is the one the fire works from.
    until = now + timedelta(seconds=LEASE_SECONDS)
    owner = uuid.uuid4().hex
    leased = firestore_repo.take_inbox_lease(user_id, now=now, until=until, owner=owner)
    if leased is None:
        report.skipped = "previous fire still running"
        return report
    doc = leased
    lease = _Lease(user_id, owner=owner, now=now, started=started, until=until)
    try:
        # Every Sheets/Drive retry inside is bounded by this fire's deadline,
        # so one unreachable sheet cannot spend the next connection's share.
        with sheet_writer.within_deadline(started + budget_seconds):
            _fire_leased(
                user_id, doc, report, email=email, deadline=started + budget_seconds, now=now,
                lease=lease, per_message_until=per_message_until,
            )
    except LeaseLost:
        # Not a failure and not this fire's to record: the document belongs
        # to the fire that holds the lease now, which reads the same mail.
        logger.warning(
            "a12 fire for user %s stopped: its lease was taken over; nothing was written "
            "after that", user_label(user_id),
        )
        report.skipped = SKIPPED_LEASE_LOST
    except _Deferred as exc:
        # The sheet check ate the share before any mail was read. Nothing was
        # written past that check; the lease is released below.
        report.ok, report.deferred = False, str(exc)
        _record_deferred(user_id, doc, report.deferred, now)
        logger.warning("a12 fire for user %s deferred after the sheet check", user_label(user_id))
    except RevokedGrant as exc:
        logger.warning(
            "a12 fire for user %s: the Gmail connection is marked revoked (google_error=%s)",
            user_label(user_id), getattr(exc, "google_error", "") or "none",
        )
        _mark_revoked(user_id, doc, str(exc), now, hold=lease)
        report.ok, report.error = False, str(exc)
    except (GmailUnavailable, SheetsUnavailable, ModelUnavailable, TokenRefreshFailed, HttpError) as exc:
        reason = _panel_reason(exc)
        logger.warning("a12 fire for user %s failed: %s", user_label(user_id), reason)
        patch: dict = {}
        if isinstance(exc, ModelRefused):
            # The account, not this inbox: no row, no attempt, the checkpoint
            # held — and every other inbox paused with it.
            reason = _open_model_breaker(exc, now)
            report.model_refused = True
        if isinstance(exc, SheetsUnreachable):
            reason = _count_unreachable(user_id, doc, now, reason, patch)
        patch["last_poll"] = {"at": _iso(now), "ok": False, "messages_read": 0, "error": reason}
        firestore_repo.save_inbox_connection(user_id, patch)
        report.ok, report.error = False, reason
    finally:
        try:
            lease.release()  # its own only: never a lease another fire has taken
        except Exception:  # noqa: BLE001 — the lease expires on its own; say so
            logger.exception("a12: could not clear the fire lease for user %s", user_label(user_id))
        report.seconds = round(time.monotonic() - started, 1)
    return report


def _count_unreachable(user_id: str, doc: dict, now: datetime, reason: str, patch: dict) -> str:
    """One more fire on which Sheets could not be reached. Adds the breaker's
    new state to ``patch`` and returns the sentence ``last_poll`` carries —
    the failure's own, plus how long polling is paused once the breaker
    opens. The count is consecutive: :func:`_persist` zeroes it on the next
    fire that gets through."""
    breaker = dict(doc.get("sheet_breaker") or {})
    failures = int(breaker.get("failures") or 0) + 1
    trips = _breaker_trips()
    state: dict = {"failures": failures, "open_until": None, "opened_at": None}
    if failures >= trips:
        cooloff = _breaker_cooloff_seconds()
        open_until = now + timedelta(seconds=cooloff)
        state["open_until"], state["opened_at"] = _iso(open_until), _iso(now)
        minutes = max(1, int(round(cooloff / 60)))
        logger.warning(
            "a12 sheet breaker OPEN for user %s: Google Sheets unreachable on %d fire(s) in a row; "
            "skipping this connection for %d min (until %s)",
            user_label(user_id), failures, minutes, _iso(open_until),
        )
        reason = (
            f"{reason.rstrip('.')}. Google Sheets could not be reached on {failures} polls in a "
            f"row, so polling is paused for {minutes} min; mail is delayed, not lost."
        )
    patch["sheet_breaker"] = state
    return reason


def _panel_reason(exc: BaseException) -> str:
    """The sentence ``last_poll`` and the cron envelope carry. A raw
    ``HttpError`` (a seam that let one through) is reduced to its status:
    its ``str`` embeds the request URL, and with it the spreadsheet id."""
    if isinstance(exc, HttpError):
        status = getattr(getattr(exc, "resp", None), "status", None)
        return f"Google refused a Sheets request: HTTP {status}. Re-check the sheet on the panel."
    return str(exc)


def _fire_leased(
    user_id: str, doc: dict, report: FireReport, *, email: str, deadline: float, now: datetime,
    lease: _Lease, per_message_until: datetime | None = None,
) -> None:
    doc = _ensure_sheet_checked(user_id, doc, now, email=email, hold=lease)
    sheet = doc.get("sheet") or {}
    if not sheet.get("id"):
        report.skipped = "no sheet set"
        return
    if sheet.get("check") != CHECK_OK:
        report.skipped = f"sheet check: {sheet.get('check')}"
        return
    # The reserves for THIS fire, from the document the check just returned:
    # the Worktree's share is held back only when its pass will need it.
    reserve = _reserve_seconds(doc, focus=bool(_focus_wanted(user_id, doc)))
    left = deadline - time.monotonic()
    if left - reserve < MIN_WORK_SECONDS:
        raise _Deferred(_deferral_reason(left, reserve))

    creds = _credentials(doc)
    llm = summarise.build_llm()  # no key → loud, before any mail is read
    gmail = gmail_client.service(creds)
    sheets = sheet_writer.service()
    spreadsheet_id = str(sheet["id"])
    work = _Work(
        user_id=user_id, gmail=gmail, llm=llm,
        deadline=deadline - reserve,
        address=str((doc.get("gmail") or {}).get("address") or ""),
        now=now, per_message_until=per_message_until,
    )
    id_map = _read_id_map(user_id, spreadsheet_id, sheets, email=email, hold=lease)
    if id_map is None:
        report.skipped = "sheet check: set-up did not pass"
        return
    work.id_map = id_map

    # 3. new mail first
    new_ids, new_history_id = _new_mail_ids(work, doc, now)
    checkpoint_advances = True
    for message_id in new_ids:
        if work.out_of_time():
            # Unprocessed ids would be lost with the checkpoint; keep the old
            # one and let the id map skip the processed ones next fire.
            checkpoint_advances = False
            break
        if not work.take(message_id):
            continue
        facts = work.triage(message_id)
        if facts:
            work.add_new(facts)

    # 4a. rows due another try
    due = firestore_repo.list_inbox_messages(user_id, retry_due=True)[:RETRIES_PER_FIRE]
    _retry(work, due, now)

    # 4b. rows from before the Action column, once per sheet
    retriage = dict(doc.get("retriage") or {"state": RETRIAGE_RUNNING, "skipped": []})
    if retriage.get("state") != RETRIAGE_DONE:
        _retriage(work, retriage, spreadsheet_id, sheets)

    # 4c. the backfill, with what is left
    backfill = dict(doc.get("backfill") or _fresh_backfill(now))
    if backfill.get("state", BACKFILL_NOT_STARTED) == BACKFILL_NOT_STARTED:
        backfill["state"] = BACKFILL_RUNNING
    if backfill.get("state") == BACKFILL_RUNNING:
        _backfill(work, backfill, now)
        work.backfill_ended = backfill.get("state") == BACKFILL_DONE

    # 5. write — one atomic batch. New rows go in newest first; the rows to
    # rewrite are named by message id, because the row numbers in the id map
    # are as old as the start of this fire and the writer reads its own. The
    # writer proves the lease before it reads where the rows are.
    work.new_rows.sort(key=lambda facts: facts.received_at, reverse=True)
    written = sheet_writer.write_rows(
        spreadsheet_id,
        [agent_values(f) for f in work.new_rows],
        {f.message_id: agent_values(f) for f in work.updated_rows.values()},
        svc=sheets, hold=lease,
    )
    if written.missing:
        logger.warning(
            "a12: %d row(s) for user %s left the sheet during the fire and were not rewritten",
            len(written.missing), user_label(user_id),
        )
    for message_id, row in written.updated.items():
        if message_id in work.retry_docs:
            work.retry_docs[message_id]["sheet_row"] = row

    # 5b. the Worktree view, over the sheet the rows just landed in. Derived
    # data: it never fails the fire and never touches an Inbox cell. On the
    # fire today's plan is due it is rebuilt whatever changed, so the plan is
    # made from what the build just read.
    thread_backfill, sent_backfill, worktree_state = _worktree_pass(
        user_id, doc, work, spreadsheet_id=spreadsheet_id, sheets=sheets, now=now,
        deadline=deadline - WRITE_RESERVE_SECONDS, lease=lease, force=_plan_due_now(doc, now),
    )

    # 5c. today's plan on the Dashboard — after the mail and the Worktree,
    # with only the time this fire has left, so it can never starve either.
    plan = _plan_pass(
        user_id, doc, work, progress={
            **doc, "backfill": backfill, "thread_backfill": thread_backfill,
            "sent_backfill": sent_backfill, "worktree": worktree_state,
        },
        spreadsheet_id=spreadsheet_id, sheets=sheets, now=now, deadline=deadline, lease=lease,
    )

    # 6. persist — tracking rows, counters, the poll, the checkpoint
    _persist(
        user_id, doc, work, backfill=backfill, retriage=retriage, row_numbers=written.new_rows,
        checkpoint=new_history_id if checkpoint_advances else None, now=now,
        thread_backfill=thread_backfill, sent_backfill=sent_backfill,
        worktree_state=worktree_state, plan=plan,
    )
    _fill_report(report, work, backfill)


def _persist(
    user_id: str, doc: dict, work: _Work, *, backfill: dict, retriage: dict,
    row_numbers: list[int], checkpoint: str | None, now: datetime,
    thread_backfill: dict, sent_backfill: dict, worktree_state: dict, plan: dict | None = None,
) -> None:
    """Step 6, after the sheet has the rows: what the next fire and the panel
    read. ``checkpoint`` is ``None`` when the new-mail pass was cut short, so
    the old one stays and the id map does the de-duplication next time.

    ``sheet_row`` on a tracking document is where the row was when it was
    written, for the record. It is never an address: every later row moves
    it, and so may she."""
    message_docs: dict[str, dict] = {}
    for index, facts in enumerate(work.new_rows):
        row = row_numbers[index] if index < len(row_numbers) else None
        # A row blank because the provider failed was not an attempt: 0, so it
        # keeps all three later tries (and 0 is how such a row is told apart
        # from one the model answered unreadably, which starts at 1).
        attempts = 0 if facts.message_id in work.call_failed else 1
        message_docs[facts.message_id] = _message_doc(
            facts, attempts=attempts, sheet_row=row, address=work.address
        )
    message_docs.update(work.retry_docs)
    for message_id, status in work.refused.items():
        if message_id in message_docs:
            # Read as this message's alone: so it is read that way again.
            message_docs[message_id]["refused_status"] = status
    if message_docs:
        firestore_repo.save_inbox_messages(user_id, message_docs)

    recent = _trim_recent(doc.get("recent_fires") or [], now)
    if work.new_rows:
        recent.append({"at": _iso(now), "rows": len(work.new_rows)})
    patch: dict = {
        "backfill": backfill,
        "retriage": retriage,
        "thread_backfill": thread_backfill,
        "sent_backfill": sent_backfill,
        "worktree": worktree_state,
        "needs_review": max(
            0, int(doc.get("needs_review") or 0) + work.needs_review_added - work.recovered
        ),
        "recent_fires": recent,
        "last_poll": {
            "at": _iso(now), "ok": True, "messages_read": work.messages_read, "error": None,
        },
    }
    if checkpoint:
        patch["checkpoint"] = {"history_id": checkpoint, "updated_at": _iso(now)}
    if plan is not None:
        patch["plan"] = plan
    if work.focus:
        patch["focus"] = work.focus
    breaker = doc.get("sheet_breaker") or {}
    if breaker.get("failures") or breaker.get("open_until"):
        # Sheets answered this whole fire: the consecutive count starts over,
        # and a breaker that had opened is closed — said once, at INFO.
        if breaker.get("open_until"):
            logger.info(
                "a12 sheet breaker CLOSED for user %s: Google Sheets reachable again after %s "
                "failed fire(s)", user_label(user_id), breaker.get("failures") or "?",
            )
        patch["sheet_breaker"] = {"failures": 0, "open_until": None, "opened_at": None}
    if (doc.get("deferred") or {}).get("count"):
        # A poll completed: the run of postponed ones is over.
        patch["deferred"] = {"at": None, "reason": None, "count": 0}
    firestore_repo.save_inbox_connection(user_id, patch)


def _fill_report(report: FireReport, work: _Work, backfill: dict) -> None:
    report.new_rows = len(work.new_rows)
    report.retried_rows = len(work.updated_rows) - work.retriaged
    report.retriaged_rows = work.retriaged
    report.messages_read = work.messages_read
    report.needs_review_added = work.needs_review_added
    report.backfill_state = backfill.get("state")
    report.backfill_done = int(backfill.get("done") or 0)
    report.backfill_total = backfill.get("total")
    report.threads_tagged = work.threads_tagged
    report.sent_marked = work.sent_marked
    report.sent_stamped = work.sent_stamped
    report.worktree_rows = work.worktree_rows
    report.unreached = work.unreached
    report.plan = work.plan_outcome
    report.model_refused = report.model_refused or work.model_refused


def _ensure_sheet_checked(
    user_id: str, doc: dict, now: datetime, *, email: str, hold: "_Lease | None" = None,
) -> dict:
    """Re-check — MR refusal and ownership included — when the last check
    failed, is over an hour old, was made for another address (including
    a document written before ``checked_for`` existed), or has not yet tried
    to put the Inbox tab in newest-first order (including a document written
    before ``ordering`` existed — every sheet connected before the rule).
    Otherwise the stored ``ok`` stands: one Drive read an hour, not one per
    five-minute fire.

    The one-time sort therefore happens on a sheet's first fire after the
    rule shipped, before that fire reads or writes a row. A sort that was
    tried and found the tab ``blocked`` is NOT tried again by the next fire:
    it waits :data:`ORDER_RETRY_SECONDS`, so a sheet that cannot be sorted
    costs the API nothing on the fires in between — and those fires write
    their mail.

    A tab found ``filtered`` is not waiting for anything: the answer stands
    for :data:`FILTER_RECHECK_SECONDS` from the time the rows were looked at
    (``ordering_at``), and the hourly ownership check inside that window
    hands the writer the answer (``ordering_known``) instead of asking the
    sheet about its rows again."""
    sheet = doc.get("sheet") or {}
    if not sheet.get("id"):
        return doc
    checked_at = _parse_iso(sheet.get("checked_at"))
    age = None if checked_at is None else (now - checked_at).total_seconds()
    stale = age is None or age > SHEET_RECHECK_SECONDS
    same_caller = sheet.get("checked_for") == str(email or "").strip().lower()
    ordering = str(sheet.get("ordering") or "")
    looked_at = _parse_iso(sheet.get("ordering_at")) or checked_at
    looked_age = None if looked_at is None else (now - looked_at).total_seconds()
    filtered_stands = (
        ordering == ORDER_FILTERED and looked_age is not None
        and looked_age <= FILTER_RECHECK_SECONDS
    )
    settled = ordering in ORDER_SETTLED or filtered_stands or (
        ordering == ORDER_BLOCKED and age is not None and age <= ORDER_RETRY_SECONDS
    )
    if sheet.get("check") == CHECK_OK and not stale and same_caller and settled:
        return doc
    return _check_and_store(
        user_id, str(sheet["id"]), email=email, reorder=True, hold=hold,
        ordering_known=ORDER_FILTERED if filtered_stands else "",
    )


def _read_id_map(
    user_id: str, spreadsheet_id: str, sheets, *, email: str, hold: "_Lease | None" = None,
) -> dict[str, int] | None:
    """The id → row map, read with row 1. A header that is not the current
    layout — the first fire after the Action column shipped, on a sheet set
    up before it — is not written into: set-up runs once more (the full
    check, ownership included, which migrates a legacy sheet in place) and
    the map is read again. A second mismatch raises, loudly, with nothing
    written. ``None`` when the re-check itself did not pass."""
    try:
        return sheet_writer.id_rows(spreadsheet_id, svc=sheets)
    except LayoutMismatch:
        logger.warning(
            "a12: the Inbox layout for user %s is not current; re-running set-up", user_label(user_id)
        )
    doc = _check_and_store(user_id, spreadsheet_id, email=email, reorder=True, hold=hold)
    if (doc.get("sheet") or {}).get("check") != CHECK_OK:
        return None
    return sheet_writer.id_rows(spreadsheet_id, svc=sheets)


def _credentials(doc: dict):
    sealed = doc.get("refresh_token_enc")
    if not sealed:
        raise RevokedGrant("No Gmail token is stored for this connection — connect again.")
    creds = gmail_oauth.credentials(gmail_oauth.open_(str(sealed)))
    gmail_oauth.refresh(creds)
    return creds


def _mark_revoked(
    user_id: str, doc: dict, reason: str, now: datetime, *, hold: "_Lease | None" = None,
) -> None:
    """The grant is gone: say so on the document, drop the token, keep the
    address so the panel can name what was disconnected — and say on the
    Dashboard that no new plan is coming, so its last one is not read as
    current."""
    gmail = dict(doc.get("gmail") or {})
    gmail.update({"connected": False, "revoked_at": _iso(now)})
    plan = _announce_disconnected(user_id, doc, hold=hold, now=now)
    firestore_repo.save_inbox_connection(
        user_id,
        {
            "gmail": gmail,
            "last_poll": {"at": _iso(now), "ok": False, "messages_read": 0, "error": reason},
            **({"plan": plan} if plan is not None else {}),
        },
        clear=("refresh_token_enc",),
    )


def _last_complete_epoch(doc: dict, now: datetime) -> int:
    """When mail was last known to be fully ingested: the moment the stored
    checkpoint was taken, which only a fire that worked through all of its
    new mail writes (and the connect, which starts from "now").

    Deliberately NOT ``last_poll.at``. That is the last ATTEMPT — a failed
    fire stamps it too — so through a run of failures it walks forward while
    the mail behind it goes unread, and a re-listing anchored on it starts
    after the mail it exists to recover."""
    for value in (
        (doc.get("checkpoint") or {}).get("updated_at"),
        (doc.get("gmail") or {}).get("connected_at"),
    ):
        moment = _parse_iso(value)
        if moment:
            return int(moment.timestamp())
    return int(now.timestamp())


def _new_mail_ids(work: _Work, doc: dict, now: datetime) -> tuple[list[str], str | None]:
    """``(ids added since the checkpoint, checkpoint to save)``.

    The fallback takes a FRESH checkpoint from the profile before it lists, so
    a message arriving between the two is in the next fire's history rather
    than in nobody's. It lists everything since :func:`_last_complete_epoch`
    less a day, to the END of the listing — newest first, so a page limit
    would drop the oldest mail, which is exactly the mail that has waited
    longest. The id map drops what the sheet already has, and what one fire
    cannot work through the next one lists again, because the checkpoint
    does not move until a fire gets through all of it.

    The checkpoint comes back ``None`` when the listing itself was cut short
    by the budget: a fresh one must not be saved over mail that was never
    even listed.
    """
    checkpoint = (doc.get("checkpoint") or {}).get("history_id")
    if checkpoint:
        try:
            return gmail_client.history_since(work.gmail, str(checkpoint))
        except HistoryExpired as exc:
            logger.warning(
                "a12: history checkpoint unusable (%s); re-listing since the last complete poll",
                exc,
            )
    fresh = gmail_client.profile(work.gmail)["history_id"]
    since = _last_complete_epoch(doc, now) - FALLBACK_LOOKBACK_SECONDS
    ids: list[str] = []
    token: str | None = None
    while True:
        page, token, _estimate = gmail_client.list_inbox(
            work.gmail, after_epoch=since, page_token=token,
            max_results=gmail_client.LIST_THREAD_PAGE_MAX,
        )
        ids.extend(page)
        if not token:
            return ids, fresh
        if work.out_of_time():
            logger.error(
                "a12: the inbox re-listing for user %s was cut short by the budget after %d "
                "ids; the checkpoint stays where it is and the next poll lists again",
                user_label(work.user_id), len(ids),
            )
            return ids, None


def _retry(work: _Work, due: list[dict], now: datetime) -> None:
    """Re-ask the rows the model could not read. The row is found through the
    id map read this fire — never the remembered ``sheet_row`` — because she
    reorders the sheet freely. Only a reply counts as an attempt; a provider
    error leaves the row due, at the same count, for the next fire. A row a
    refusal was already read as its own is read that way again."""
    work.known_refused.update(
        str(entry.get("message_id") or "") for entry in due if entry.get("refused_status")
    )
    for entry in due:
        if work.out_of_time():
            break
        message_id = str(entry.get("message_id") or "")
        attempts = int(entry.get("attempts") or 0)
        row = work.id_map.get(message_id)
        if not message_id or not row:
            # She deleted the row, or it was never written: stop tracking it.
            work.retry_docs[message_id or "?"] = {
                **_tracking(_placeholder(message_id), attempts=attempts, sheet_row=None),
                "retry_due": False,
            }
            continue
        facts = work.triage(message_id)
        if facts is None:
            work.retry_docs[message_id] = {
                **_tracking(_placeholder(message_id), attempts=attempts, sheet_row=row),
                "retry_due": False,
            }
            continue
        if message_id in work.call_failed:
            # The provider failed, not the message: the tracking document is
            # left exactly as it was — same count, still due — and the row is
            # not rewritten. Until 2026-12-01 this burned an attempt, and a
            # dead model exhausted every retry in three fires.
            continue
        attempts += 1
        if facts.category != NEEDS_REVIEW:
            work.updated_rows[row] = facts
            work.recovered += 1
        work.retry_docs[message_id] = _message_doc(
            facts, attempts=attempts, sheet_row=row, address=work.address
        )


def _retriage(work: _Work, retriage: dict, spreadsheet_id: str, sheets) -> None:
    """Fill the Action column — and the new categories — on rows written
    before it existed: every row with a category but no action, found by id
    through this fire's map, re-read from Gmail and asked again through the
    same summarise path. A row the model still cannot read, or whose mail is
    gone, keeps what it had and is remembered in ``skipped`` so no later
    fire asks again. ``state`` is ``done`` once a pass reaches the end."""
    skipped = [str(m) for m in retriage.get("skipped") or []]
    pending = [
        message_id
        for message_id in sheet_writer.blank_action_ids(spreadsheet_id, svc=sheets)
        if message_id not in skipped
        and message_id in work.id_map
        and work.id_map[message_id] not in work.updated_rows
    ]
    worked = 0
    for message_id in pending:
        if worked >= RETRIAGE_PER_FIRE or work.out_of_time():
            break
        worked += 1
        facts = work.triage(message_id)
        if facts is not None and message_id in work.call_failed:
            continue  # the provider failed: asked again next fire, not given up on
        if facts is None or facts.category == NEEDS_REVIEW:
            skipped.append(message_id)  # the old row stays exactly as it was
            continue
        work.updated_rows[work.id_map[message_id]] = facts
        work.retriaged += 1
    retriage["skipped"] = skipped[-RETRIAGE_SKIP_CAP:]
    unfinished = worked < len(pending) or any(m in work.call_failed for m in pending)
    retriage["state"] = RETRIAGE_RUNNING if unfinished else RETRIAGE_DONE


def _placeholder(message_id: str) -> RowFacts:
    return RowFacts(
        message_id=message_id, received_at=_utcnow(), sender="", subject="",
        category=NEEDS_REVIEW, summary="", deadline=None,
    )


# --------------------------------------------------------------------------- #
# The focus tabs — "Act within 3 days", behind a staged switch
# --------------------------------------------------------------------------- #

#: Values of a switch that could not be honoured and were already said so.
_switch_warned: set[tuple[str, tuple[str, ...]]] = set()


def _focus_keys(user_id: str) -> tuple[str, ...]:
    """The focus tabs (``focus_tabs.Tab.key``) this user gets on this fire:
    every one when :data:`FOCUS_SWITCH` covers the user, none otherwise. The
    environment is read on every call. A defect here is "none": the switch is
    a gate on a derived extra and must never be what stops the mail."""
    try:
        switch = rollout(FOCUS_SWITCH)
        if switch.invalid and (FOCUS_SWITCH, switch.invalid) not in _switch_warned:
            _switch_warned.add((FOCUS_SWITCH, switch.invalid))
            logger.warning(
                "a12: %s carries %d value(s) that are not honoured — a word that is not off / "
                "on / users:, or a user-id prefix shorter than %d characters. They cover nobody.",
                FOCUS_SWITCH, len(switch.invalid), ROLLOUT_PREFIX_CHARS,
            )
        return tuple(tab.key for tab in focus_tabs.TABS) if switch.allows(user_id) else ()
    except Exception:  # noqa: BLE001 — see above
        logger.exception("a12: %s could not be read; the focus tabs are off for this fire", FOCUS_SWITCH)
        return ()


def _focus_record(doc: dict, key: str) -> dict:
    """``focus.<key>`` of a connection document, read with a default: a
    document from before the focus tabs has no such map."""
    records = doc.get("focus")
    record = records.get(key) if isinstance(records, dict) else None
    return dict(record) if isinstance(record, dict) else {}


def _focus_safely(what: str, user_id: str, default, call, *args, **kwargs):
    """Run one step of the focus tabs from the mail's own path — the reserve
    before the lease, the sheet check, the decision to build — so that a
    defect in it can never be what stops a fire. The focus tabs are a derived
    extra: whatever is raised (but a lost lease, which is the fire's to hear)
    is logged with its trace and answered with ``default``, which every
    caller reads as "no focus tab this time"."""
    try:
        return call(*args, **kwargs)
    except LeaseLost:
        raise
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: %s failed with an internal error for user %s; the focus tabs are left "
            "alone and this fire goes on", what, user_label(user_id),
        )
        return default


def _focus_standing(result: SheetCheck, *, known: dict | None = None) -> dict:
    """What a sheet check found about the focus tabs it was asked for, as
    the patch for ``focus``. A tab made on that check holds no build, so what
    the record remembers writing is cleared with it.

    ``known`` is the record as a re-check WITHOUT the lease read it (the
    panel's "Check sheet"). Such a pass can lose a race — the poll's own
    check made the tab while it was looking — or simply fail to reach Sheets,
    and neither says anything about a tab that exists: a ``failed`` answer is
    not stored over a record that says ``ours``. What it READ off the sheet —
    hers, deleted, the agent's — is stored as always."""
    patch: dict = {}
    for found in getattr(result, "focus", ()) or ():
        before = (known or {}).get(found.key) if isinstance(known, dict) else None
        if found.state == focus_tabs.FAILED and isinstance(before, dict) \
                and before.get("state") == focus_tabs.OURS:
            continue
        entry: dict = {"state": found.state, "sheet_id": found.sheet_id}
        if found.created:
            entry.update(
                tab=None, hash=None, rows=None, partial=None, at=None, written_at=None,
                error=None, stale_noted=False,
            )
        patch[found.key] = entry
    return patch


def _focus_targets(user_id: str, doc: dict) -> dict[str, int]:
    """``{tab key: sheet id}`` of the focus tabs this fire may write: the
    switch covers the user, the sheet's check is ``ok``, and set-up found the
    tab to be the agent's. A tab that is hers, one she deleted, one whose
    creation failed, and every tab of a user the switch does not cover are
    simply not in it — and what is not in it is never built for or written."""
    if (doc.get("sheet") or {}).get("check") != CHECK_OK:
        return {}
    targets: dict[str, int] = {}
    for key in _focus_keys(user_id):
        record = _focus_record(doc, key)
        sheet_id = record.get("sheet_id")
        if record.get("state") == focus_tabs.OURS and isinstance(sheet_id, int) and not isinstance(sheet_id, bool):
            targets[key] = sheet_id
    return targets


def _focus_wanted(user_id: str, doc: dict) -> dict[str, int]:
    """:func:`_focus_targets`, for the mail's own path: a defect in deciding
    which tabs to write is "none", never a failed fire."""
    return _focus_safely("deciding which focus tabs to write", user_id, {}, _focus_targets, user_id, doc)


def _focus_zone(sheet: dict):
    """The zone the focus tabs keep time in: the SPREADSHEET's own
    (``sheet.time_zone``, read at every check) — whatever it is, GMT
    included. A focus tab sits beside the Dashboard and Upcoming, whose
    ``TODAY()`` is evaluated in that zone; "Today" on one tab and "Overdue"
    on the next would be two answers to one question in one sheet. The stamp
    shows the zone's offset, so a GMT sheet says ``(GMT+0)``.

    The team's zone only when the sheet's is not known: none was read, or
    Python cannot open the name — for ANY reason. (``ZoneInfo("America")``
    is a directory of the zone database and raises ``IsADirectoryError``, or
    ``PermissionError`` on Windows, not ``ZoneInfoNotFoundError``.)

    Not :func:`_sheet_zone`: that one decides the MORNING of Today's plan and
    deliberately reads a GMT default as "nobody chose a zone". It is left as
    it is."""
    name = str((sheet or {}).get("time_zone") or "").strip()
    if not name:
        return TEAM_TIMEZONE
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — any failure to open it is "unknown zone"
        logger.warning("a12: the sheet's time zone is unknown; the focus tabs use %s", TEAM_TIMEZONE)
        return TEAM_TIMEZONE


def _focus_due(doc: dict, targets: dict[str, int], now: datetime) -> bool:
    """Is a focus tab owed a build of its own — never built (a tab made on
    this fire's check), or last WRITTEN :data:`WORKTREE_REFRESH_SECONDS` ago?
    Its "When" words are made of the passage of time, and its stamp is
    renewed at least that often, so the stamp's own age is what is measured:
    a build that found nothing to say does not put the next stamp off.

    A tab whose last build failed is measured from that attempt instead, so a
    tab that cannot be written costs one build an hour, not one a fire. Any
    build made for another reason — new mail — tries it again sooner."""
    for key in targets:
        record = _focus_record(doc, key)
        last = _parse_iso(record.get("at") if record.get("error") else record.get("written_at"))
        if last is None or (now - last).total_seconds() >= WORKTREE_REFRESH_SECONDS:
            return True
    return False


@dataclass
class _FocusPlan:
    """What one build means for one focus tab, before anything is sent."""

    key: str
    sheet_id: int
    #: The tab's record as the fire found it.
    previous: dict
    #: The record to store once ``requests`` (if any) have landed.
    record: dict
    #: What to send; empty when the tab already says this.
    requests: list[dict] = field(default_factory=list)
    #: ``rows`` (the whole rectangle), ``stamp``, ``notice`` or ``none``.
    wrote: str = "none"
    total: int = 0
    slipped: int = 0
    shown: int = 0
    #: Why the build could not be made (a defect of ours); "" when it was.
    failed: str = ""


def _focus_build(
    user_id: str, doc: dict, work: _Work, tree: "worktree.Worktree", targets: dict[str, int], *,
    partial: bool, spreadsheet_id: str, now: datetime,
) -> list[_FocusPlan]:
    """Each focus tab in ``targets``, from the build's open conversations
    (``tree.all_open`` — every one, not just the rows the Worktree tab has
    room for). Pure rules; no model and no read.

    "Today" is the SPREADSHEET's own date (:func:`_focus_zone` — its real
    zone, GMT included, the one its ``TODAY()`` is evaluated in), for who is
    on the tab, for its words and for its stamp. The Worktree's own "today"
    is the team's and is not touched.

    A tab is written whole — the full rectangle, never the stamp alone — when
    its content hash changed, and again when it did not but an hour has
    passed, so anything typed on it really is replaced at the next update;
    otherwise it is left alone.
    A build made while thread ids or her replies are still being found
    (``partial``) is written only where the tab holds nothing better, and
    says the list is not final: a part never replaces a whole.

    Nothing here may stop the mail: a defect costs that tab this build, is
    logged with its trace, and — once — turns the tab's stamp into "Not
    updated since …", so rows that have stopped moving do not read as fresh."""
    plans: list[_FocusPlan] = []
    if not targets:
        return plans
    zone = _focus_zone(doc.get("sheet") or {})
    local = now.astimezone(zone)
    reading = partial or not (
        (doc.get("backfill") or {}).get("state") == BACKFILL_DONE or work.backfill_ended
    )
    for key, sheet_id in targets.items():
        previous = _focus_record(doc, key)
        on_tab = f"{spreadsheet_id}:{sheet_id}"
        same_tab = previous.get("tab") == on_tab
        standing = {"state": focus_tabs.OURS, "sheet_id": sheet_id}
        try:
            tab = focus_tabs.by_key(key)
            view = tab.view(tree.all_open, local=local)
            plan = _FocusPlan(
                key, sheet_id, previous, record={}, total=view.total, slipped=view.slipped,
                shown=len(view.shown),
            )
            if partial and same_tab and previous.get("hash") and not previous.get("partial"):
                plan.record = {**previous, **standing, "at": _iso(now), "error": None}
                plans.append(plan)
                continue
            grid = focus_tabs.content(tab, view, local=local, reading=reading)
            digest = focus_tabs.content_hash(grid)
            built = {
                **previous, **standing, "tab": on_tab, "hash": digest, "rows": len(view.shown),
                "total": view.total, "slipped": view.slipped, "partial": partial,
                "at": _iso(now), "error": None,
            }
            written = {**built, "written_at": _iso(now), "stale_noted": False}
            written_at = _parse_iso(previous.get("written_at")) if same_tab else None
            changed = not same_tab or digest != previous.get("hash")
            hourly = (
                written_at is None or previous.get("stale_noted")
                or (now - written_at).total_seconds() >= WORKTREE_REFRESH_SECONDS
            )
            if changed or hourly:
                # The whole rectangle either way: an hourly write that sent the
                # stamp alone would leave whatever she typed on the tab in place.
                plan.requests = focus_tabs.content_requests(
                    sheet_id, grid, stamp=focus_tabs.stamp_text(local))
                plan.record, plan.wrote = written, ("rows" if changed else "stamp")
            else:
                plan.record = built
        except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
            logger.exception(
                "a12: the %s tab for user %s was not built: an internal error; this fire goes on "
                "and the tab is tried again on the next build", key, user_label(user_id),
            )
            plan = _FocusPlan(
                key, sheet_id, previous, failed=FOCUS_INTERNAL_ERROR,
                record={**previous, **standing, "at": _iso(now), "error": FOCUS_INTERNAL_ERROR},
            )
            try:
                last_written = _parse_iso(previous.get("written_at")) if same_tab else None
                if last_written is not None and not previous.get("stale_noted"):
                    plan.requests = focus_tabs.stamp_requests(
                        sheet_id, focus_tabs.stale_text(last_written.astimezone(zone)))
                    plan.record, plan.wrote = {**plan.record, "stale_noted": True}, "notice"
            except Exception:  # noqa: BLE001 — the notice is a courtesy; the handler must not raise
                logger.exception(
                    "a12: the %s tab for user %s could not be told it is not updated",
                    key, user_label(user_id),
                )
                plan.requests, plan.wrote = [], "none"
                plan.record.pop("stale_noted", None)
        plans.append(plan)
    return plans


def _focus_unbuilt(work: _Work, doc: dict, targets: dict[str, int], reason: str) -> None:
    """A build that never reached the focus tabs, or died among them: their
    panel says why, and what the tabs hold is left exactly as it is."""
    if work.focus is None and targets:
        work.focus = {key: {**_focus_record(doc, key), "error": reason} for key in targets}


def _focus_settle(
    user_id: str, work: _Work, plans: list[_FocusPlan], *, now: datetime, failed: str = "",
) -> None:
    """The focus tabs' records for this fire, once it is known what landed,
    and one log line a build per tab — codes and counts, never a subject.

    ``failed`` is why the batch did not land ("" when it did, or when there
    was none to send). A tab whose requests did not land keeps the hash and
    the stamp time it had, so the next build sends it again, and carries the
    reason for the panel; a tab that had nothing to send is as it was built."""
    if not plans:
        return
    records: dict[str, dict] = {}
    for plan in plans:
        landed = not (failed and plan.requests)
        if landed:
            records[plan.key] = plan.record
        else:
            records[plan.key] = {
                **plan.previous, "state": focus_tabs.OURS, "sheet_id": plan.sheet_id,
                "at": _iso(now), "error": failed,
            }
        logger.info(
            "a12 focus: user=%s %s=%d slipped=%d shown=%d state=%s wrote=%s",
            user_label(user_id), plan.key, plan.total, plan.slipped, plan.shown,
            focus_tabs.OURS if landed and not plan.failed else focus_tabs.FAILED,
            plan.wrote if landed else "none",
        )
    work.focus = records


def _focus_status(user_id: str, doc: dict) -> dict:
    """``focus`` for the panel: one entry per focus tab, every key present
    for every caller. Never the sheet id, the hash or a row."""
    out: dict[str, dict] = {}
    for tab in focus_tabs.TABS:
        entry = {
            "title": tab.title, "state": None, "rows": 0, "total": 0, "slipped": 0,
            "updated_at": None, "error": None, "note": None,
        }
        try:
            covered = tab.key in _focus_keys(user_id)
            record = _focus_record(doc, tab.key) if covered else {}
            state = (str(record.get("state") or "") or None) if covered else focus_tabs.OFF
            error = str(record.get("error") or "") if state == focus_tabs.OURS else ""
            written = _parse_iso(record.get("written_at"))
            zone = _focus_zone(doc.get("sheet") or {})
            entry.update({
                "state": state,
                "rows": int(record.get("rows") or 0),
                "total": int(record.get("total") or 0),
                "slipped": int(record.get("slipped") or 0),
                "updated_at": record.get("written_at") or None,
                "error": error or None,
                "note": focus_tabs.note_for(
                    tab, state or "", error=error,
                    written=focus_tabs.clock_text(written.astimezone(zone)) if written else "",
                ) or None,
            })
        except Exception:  # noqa: BLE001 — the panel must render whatever a record holds
            logger.exception(
                "a12: the %s tab's status could not be read for user %s", tab.key, user_label(user_id))
        out[tab.key] = entry
    return out


def revoked_connections(now: datetime | None = None) -> tuple[int, int, list[str]]:
    """``(how many, whole hours the oldest has been revoked, their log
    labels oldest first)`` for connections whose Gmail grant has been revoked
    for more than :data:`REVOKED_WARN_AFTER_SECONDS` and not reconnected. One
    bounded query; labels only — never an address or a user id."""
    now = now or _utcnow()
    found: list[tuple[float, str]] = []
    for entry in firestore_repo.list_revoked_inbox_connections():
        revoked_at = _parse_iso((entry or {}).get("revoked_at"))
        if revoked_at is None:
            continue
        age = (now - revoked_at).total_seconds()
        if age > REVOKED_WARN_AFTER_SECONDS:
            found.append((age, user_label(str((entry or {}).get("user_id") or ""))))
    found.sort(key=lambda item: (-item[0], item[1]))
    return len(found), int(found[0][0] // 3600) if found else 0, [label for _age, label in found]


# --------------------------------------------------------------------------- #
# The Worktree — the mail log as a list of open work
# --------------------------------------------------------------------------- #

def _fresh_thread_backfill() -> dict:
    return {"state": BACKFILL_NOT_STARTED, "cursor": None, "tagged": 0, "pages": 0, "unresolved": 0}


def _fresh_sent_backfill() -> dict:
    return {
        "state": BACKFILL_NOT_STARTED, "cursor": None, "pages": 0,
        "markers": 0, "stamped": 0, "unstamped": 0, "walk": SENT_WALK_VERSION,
    }


def _restart(walk: dict) -> None:
    """Make a walk again from the top. Its counts are running totals, kept."""
    walk.update(state=BACKFILL_NOT_STARTED, cursor=None)


def _worktree_pass(
    user_id: str, doc: dict, work: _Work, *, spreadsheet_id: str, sheets,
    now: datetime, deadline: float, lease: _Lease, force: bool = False,
) -> tuple[dict, dict, dict]:
    """``(thread_backfill, sent_backfill, worktree)`` — the three
    sub-documents this pass owns.

    Runs only when it would change something: mail landed or a row was
    rewritten this fire, the tab is not the one last filled (she deleted it
    and set-up made it again, or another sheet was set), the last build is
    over an hour old, one of its two backfills is still going or was ended
    under it (:func:`_worktree_backfilling`), the mail backfill ended on this
    fire — or ``force``, on the fire today's plan is due, so the plan is made
    from rows read on this fire. Otherwise it costs nothing at all — not a
    Firestore read, not a Gmail call, not a sheet read, not a write.

    Nothing here can fail the fire. The Worktree is derived from rows that are
    already safely in the sheet, so a refusal is recorded on the connection
    document and retried on the next fire; the Inbox tab, her Status and
    Notes, and the Upcoming formula are never touched by any of it.

    **The build is not the Worktree's alone.** The focus tabs are made from
    the same build (:func:`_focus_build`), so it also runs when one of them
    is due (:func:`_focus_due`) — and it runs for a user whose Worktree tab
    is HERS when a focus tab is written for her: the build is made, her
    Worktree tab is neither read nor written, and its record says ``claimed``
    exactly as before. With no focus tab to write, a tab of hers still costs
    nothing at all."""
    sheet = doc.get("sheet") or {}
    thread_backfill = dict(doc.get("thread_backfill") or _fresh_thread_backfill())
    sent_backfill = dict(doc.get("sent_backfill") or _fresh_sent_backfill())
    state = dict(doc.get("worktree") or {})
    standing = str(sheet.get("worktree") or "")
    if not standing:
        return thread_backfill, sent_backfill, state  # set-up has not looked yet
    targets = _focus_wanted(user_id, doc)
    own = standing == WORKTREE_OURS
    # Hers. Said on the record, and the tab is never written to.
    hers = {
        "state": WORKTREE_CLAIMED, "at": _iso(now), "rows": 0, "total": 0,
        "untagged": 0, "hash": None, "error": None,
    }
    if not own and not targets:
        return thread_backfill, sent_backfill, hers

    backfilling = _worktree_backfilling(doc)
    changed = bool(work.new_rows or work.updated_rows)
    built_at = _parse_iso(state.get("at"))
    stale = own and (built_at is None or (now - built_at).total_seconds() >= WORKTREE_REFRESH_SECONDS)
    remade = own and state.get("tab") != sheet.get("worktree_id")
    due = _focus_safely("deciding whether a focus tab is due", user_id, False, _focus_due, doc, targets, now)
    if not (backfilling or changed or stale or force or remade or work.backfill_ended or due):
        return thread_backfill, sent_backfill, (state if own else hers)

    try:
        return _build_worktree(
            user_id, doc, work, thread_backfill=thread_backfill,
            sent_backfill=sent_backfill, previous=state,
            spreadsheet_id=spreadsheet_id, sheets=sheets, now=now, deadline=deadline,
            lease=lease, own=own, targets=targets,
        )
    except LeaseLost:
        # The Inbox rows are written and are this fire's to record; only the
        # tab's rewrite is given up, to the fire that holds the lease now.
        logger.warning(
            "a12: the Worktree for user %s was not rewritten: the fire's lease was taken over",
            user_label(user_id),
        )
        return thread_backfill, sent_backfill, ({**state, "error": SKIPPED_LEASE_LOST} if own else hers)
    except (SheetsUnavailable, GmailUnavailable, HttpError) as exc:
        reason = _panel_reason(exc)
        logger.warning(
            "a12: the Worktree for user %s was not rebuilt (%s); the Inbox rows are written "
            "and it is retried next fire", user_label(user_id), reason,
        )
        _focus_safely("recording why the focus tabs were not built", user_id, None,
                      _focus_unbuilt, work, doc, targets, reason)
        return thread_backfill, sent_backfill, ({**state, "error": reason} if own else hers)


def _build_worktree(
    user_id: str, doc: dict, work: _Work, *, thread_backfill: dict, sent_backfill: dict,
    previous: dict, spreadsheet_id: str, sheets, now: datetime, deadline: float,
    lease: _Lease, own: bool = True, targets: dict[str, int] | None = None,
) -> tuple[dict, dict, dict]:
    """One build: the thread ids and her replies caught up, the Inbox tab
    read once, every open conversation worked out — and then, separately,
    what each of the agent's view tabs needs written.

    ``own`` is whether the Worktree tab is the agent's. When it is hers the
    build is made all the same (it is only ever made then for the focus tabs
    in ``targets``), nothing of hers is read or written, and her record is
    the ``claimed`` one. The Worktree's own decision — rewrite, keep a whole
    build over a partial one, or leave a tab that already says this — is
    exactly what it was; :func:`_write_views` then sends whatever changed,
    the Worktree's body and the focus tabs together when both did."""
    tracked = _tracked(user_id, doc, lease)
    markers = {
        str(entry.get("message_id") or ""): dict(entry)
        for entry in tracked if entry.get("message_id") and worktree.is_sent_marker(entry)
    }
    thread_ids = {
        str(entry.get("message_id") or ""): str(entry.get("thread_id") or "")
        for entry in tracked
        if entry.get("message_id") and not worktree.is_sent_marker(entry)
    }
    # This fire's own messages are persisted after this pass, so their thread
    # ids are taken from the work in hand rather than waited a fire for.
    for facts in [*work.new_rows, *work.updated_rows.values()]:
        if facts.thread_id:
            thread_ids[facts.message_id] = facts.thread_id
    # A row on the sheet counts whether or not it is tracked: a disconnect
    # deletes every tracking row and leaves the sheet's, and a fire can die
    # between writing a row and recording it. One recorded only as sent mail
    # (a note to herself, listed before its row was read) is a row.
    for message_id in work.id_map:
        marker = markers.pop(message_id, None) or {}
        thread_ids.setdefault(message_id, str(marker.get("thread_id") or ""))
    built_at = _parse_iso(previous.get("at"))
    gap = 0.0 if built_at is None else (now - built_at).total_seconds()
    outdated = sent_backfill.get("walk") != SENT_WALK_VERSION
    sent_backfill["walk"] = SENT_WALK_VERSION
    if any(thread_ids.values()) and (
        outdated or work.backfill_ended or gap > SENT_RECENT_LOOKBACK_SECONDS
    ):
        # The sent walk keeps only what joins a thread already known, so it is
        # made again once the mail backfill has reached its last thread; and
        # the last-day listing does not reach back over a longer gap between
        # builds (a revoked grant, an outage).
        _restart(sent_backfill)
    gmail_deadline = deadline - WORKTREE_WRITE_RESERVE_SECONDS
    _backfill_thread_ids(
        user_id, work, thread_backfill, thread_ids, sent_backfill=sent_backfill,
        since=_thread_since(doc, now), deadline=gmail_deadline,
    )
    if thread_backfill.get("state") == BACKFILL_DONE:
        # Sent mail is only useful once the inbox rows know their threads: it
        # is kept ONLY where it joins a thread we already have.
        _ingest_sent(
            user_id, work, sent_backfill, markers=markers, thread_ids=thread_ids,
            since=_thread_since(doc, now), now=now, deadline=gmail_deadline,
        )

    rows = sheet_writer.read_inbox(spreadsheet_id, svc=sheets)
    messages = [
        message for message in (
            worktree.from_row(row, connected_address=work.address, thread_ids=thread_ids)
            for row in rows
        ) if message is not None
    ]
    messages += [
        marker for marker in (worktree.from_marker(entry) for entry in markers.values())
        if marker is not None
    ]
    tree = worktree.build(messages, today=now.astimezone(TEAM_TIMEZONE).date())
    # A Worktree of hers was never read for the plan, which stands on the mail
    # alone: it is handed exactly what it would have read for itself.
    work.plan_inputs = (list(tree.all_open), rows, dict(thread_ids)) if own else ([], rows, {})
    # Built while rows were still waiting for their thread id, or her replies
    # to be found and dated.
    partial = _worktree_backfilling(
        {"thread_backfill": thread_backfill, "sent_backfill": sent_backfill}
    )
    plans = _focus_safely(
        "building the focus tabs", user_id, None, _focus_build,
        user_id, doc, work, tree, targets or {}, partial=partial,
        spreadsheet_id=spreadsheet_id, now=now,
    )
    if plans is None:
        plans = []
        _focus_safely("recording why the focus tabs were not built", user_id, None,
                      _focus_unbuilt, work, doc, targets or {}, FOCUS_INTERNAL_ERROR)

    # The Worktree body to send; ``None`` when the tab is hers or needs nothing.
    values: list[list[str]] | None = None
    if not own:
        result = {
            "state": WORKTREE_CLAIMED, "at": _iso(now), "rows": 0, "total": 0,
            "untagged": 0, "hash": None, "error": None,
        }
    else:
        values = [worktree.values(process) for process in tree.processes]
        digest = _worktree_hash(values)
        state = {
            "state": WORKTREE_OURS, "at": _iso(now), "hash": digest,
            "rows": len(values), "total": tree.total, "untagged": tree.untagged,
            "sent_used": tree.sent_used, "error": None,
            "tab": (doc.get("sheet") or {}).get("worktree_id"),
            "partial": partial,
        }
        same_tab = previous.get("tab") == state["tab"]
        if state["partial"] and same_tab and previous.get("rows") and not (previous.get("partial") and values):
            # A part never replaces a whole, nor nothing a part: the tab keeps what
            # it has, or the Dashboard, which counts it, would say no one is waiting.
            result, values = {
                **previous, "at": state["at"], "untagged": state["untagged"], "error": None,
            }, None
        elif same_tab and digest == previous.get("hash") and previous.get("rows") is not None:
            state["rows"] = int(previous.get("rows") or 0)
            # Nothing moved; the tab already says this.
            result, values = state, None
        else:
            result = state
    _write_views(
        user_id, doc, work, plans, values=values, previous_rows=int(previous.get("rows") or 0),
        spreadsheet_id=spreadsheet_id, sheets=sheets, lease=lease, now=now,
    )
    return thread_backfill, sent_backfill, result


def _write_views(
    user_id: str, doc: dict, work: _Work, plans: list["_FocusPlan"], *,
    values: list[list[str]] | None, previous_rows: int, spreadsheet_id: str, sheets,
    lease: _Lease, now: datetime,
) -> None:
    """Send what a build changed: at most ONE Sheets write call.

    * No focus tab has anything to say (every fire of a user the switch does
      not cover): the Worktree is written exactly as it always was, by
      ``sheet_writer.write_worktree``, or not at all.
    * Otherwise the Worktree's body (when it changed) and every focus tab
      that changed go in one ``batchUpdate``, each tab addressed by its sheet
      id and replaced whole — so sending it twice says the same thing twice,
      and only the lease's holder sends it.

    The focus tabs must never cost the Worktree its write. A batch Sheets
    REFUSES is atomic — nothing landed — so the Worktree is then written on
    its own, the old way, and the focus tabs carry the reason until the next
    build; so is one that failed for a defect of ours, logged with its trace.
    A Sheets that cannot be reached at all is not asked a second time: that
    is raised, and handled as the Worktree's failure always was."""
    def settle(failed: str = "") -> None:
        # Bookkeeping for a derived tab: a defect in it must not undo a write
        # that landed, nor stop the mail from being recorded.
        _focus_safely("recording the focus tabs' build", user_id, None,
                      _focus_settle, user_id, work, plans, now=now, failed=failed)

    def worktree_alone() -> None:
        if values is None:
            return
        # The tab is replaced whole, so sending it twice says the same thing
        # twice — but it is still a write, and only the lease's holder makes one.
        lease.cover(RETRIED_COVER_SECONDS)
        work.worktree_rows = sheet_writer.write_worktree(
            spreadsheet_id, values, previous_rows=previous_rows, svc=sheets
        )

    if not any(plan.requests for plan in plans):
        settle()
        worktree_alone()
        return
    worktree_id = (doc.get("sheet") or {}).get("worktree_id")
    together = values is not None and isinstance(worktree_id, int) and not isinstance(worktree_id, bool)
    try:
        requests: list[dict] = []
        sheet_ids: set[int] = set()
        if together:
            requests += worktree_requests(worktree_id, values, previous_rows=previous_rows)
            sheet_ids.add(worktree_id)
        for plan in plans:
            if plan.requests:
                requests += plan.requests
                sheet_ids.add(plan.sheet_id)
        sheet_writer.write_views(spreadsheet_id, requests, sheet_ids=sheet_ids, svc=sheets, hold=lease)
    except LeaseLost:
        settle(SKIPPED_LEASE_LOST)
        raise
    except SheetsRefused as exc:
        reason = _panel_reason(exc)
        logger.warning(
            "a12: the view tabs for user %s were refused as one batch (%s); the Worktree is "
            "written on its own and the focus tabs are tried again on the next build",
            user_label(user_id), reason,
        )
        settle(reason)
        worktree_alone()
        return
    except SheetsUnavailable as exc:
        settle(_panel_reason(exc))
        raise
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: the view tabs for user %s were not written: an internal error; the Worktree "
            "is written on its own and this fire goes on", user_label(user_id),
        )
        settle(FOCUS_INTERNAL_ERROR)
        worktree_alone()
        return
    settle()
    if together:
        work.worktree_rows = len(values)
    else:
        # A Worktree whose sheet id set-up has not recorded yet (a connection
        # last checked before it was) cannot be addressed in the batch.
        worktree_alone()


def _tracked(user_id: str, doc: dict, lease: _Lease) -> list[dict]:
    """Every tracking row of the user, reduced to the four fields a build
    reads (``thread_id``, ``kind``, ``received_at``, ``gone``).

    From the thread index — :data:`firestore_repo.INBOX_THREAD_INDEX_SHARDS`
    reads, whatever the history size — which every tracking write keeps in
    step in its own batch. Only when there is no complete index for this
    connection yet (the first rebuild after it shipped, or after a
    reconnect) are the rows read in full, once, and the index written from
    them.

    What makes that overwrite safe: tracking rows are written only by the
    fire holding this lease, and the lease is made to cover the write after
    the long read — proved with the store if it is running short, so a fire
    whose lease ran out and was taken writes nothing (:class:`LeaseLost`,
    caught by the pass). A disconnect clears the lease without this fire
    noticing, but it also ends the epoch (``gmail.connected_at``) the index
    is written for, so whatever this fire writes is never read as the next
    connection's."""
    epoch = str((doc.get("gmail") or {}).get("connected_at") or "")
    indexed = firestore_repo.get_inbox_thread_index(user_id, epoch=epoch)
    if indexed is not None:
        return indexed
    tracked = firestore_repo.list_inbox_messages(user_id)
    lease.cover(RETRIED_COVER_SECONDS)
    logger.info(
        "a12: thread index for user %s built from %d tracking rows (a one-time full read)",
        user_label(user_id), len(tracked),
    )
    return firestore_repo.save_inbox_thread_index(user_id, tracked, epoch=epoch)


def _worktree_hash(values: list[list[str]]) -> str:
    """A fingerprint of the rows as they would be written. Row order is part
    of it: a thread that moved to the top of the chase list is a change worth
    a rewrite."""
    digest = hashlib.sha256()
    for row in values:
        digest.update("\x1f".join(row).encode("utf-8", "replace"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def _ingest_sent(
    user_id: str, work: _Work, sent: dict, *, markers: dict[str, dict],
    thread_ids: dict[str, str], since: int, now: datetime, deadline: float,
) -> None:
    """Learn which threads the connected mailbox has already answered.

    Markers only. Two stages, and neither ever reads a subject, a recipient or
    a line of her own mail:

    1. **Which of her sent mail belongs to a conversation we have.** Pages of
       ``messages.list(labelIds=[SENT])`` — ids and thread ids, 500 a call —
       filtered down to thread ids an Inbox row already uses. Sent mail in a
       thread the agent never ingested is dropped on the floor: it has no
       subject to name it and no triage to describe it, so it could never be
       a process anyway. That filter is what keeps stage 2 small.
    2. **When each of those was sent.** ``messages.get(format="minimal")``,
       which answers ids, labels and ``internalDate`` and nothing else. One
       call per marker, so this is the bounded part:
       :data:`SENT_STAMPS_PER_FIRE` a fire, and the deadline is checked
       before every one.

    Stage 1 is a 90-day walk with its page token on the connection document;
    once it is ``done`` every build re-lists the last day instead, for one
    call, which cannot miss a reply she sent since the last build. The walk is
    made again whenever threads became known after it passed, or that last
    day cannot reach back to the last build (:func:`_build_worktree`). A
    marker with no stamp yet is not used by the rules at all, so a thread
    reads exactly as it did before rather than wrongly.

    What was learned is kept even when Gmail fails half-way: the page token
    has moved past the pages that were read, so it is kept now or never."""
    known_threads = {thread for thread in thread_ids.values() if thread}
    if not known_threads:
        return  # nothing for sent mail to attach to yet
    found: dict[str, dict] = {}
    try:
        _find_sent(
            work, sent, markers=markers, found=found, known_threads=known_threads,
            known_ids=set(thread_ids) | set(markers), since=since, now=now, deadline=deadline,
        )
    finally:
        work.sent_marked = sum(1 for fields in found.values() if "kind" in fields)
        sent["markers"] = int(sent.get("markers") or 0) + work.sent_marked
        sent["stamped"] = int(sent.get("stamped") or 0) + work.sent_stamped
        sent["unstamped"] = sum(
            1 for marker in markers.values()
            if not marker.get("received_at") and not marker.get("gone")
        )
        if found:
            firestore_repo.save_inbox_messages(user_id, found)
            logger.info(
                "a12: sent markers for user %s: %d new, %d stamped, %d still unstamped",
                user_label(user_id), work.sent_marked, work.sent_stamped, sent["unstamped"],
            )


def _find_sent(
    work: _Work, sent: dict, *, markers: dict[str, dict], found: dict[str, dict],
    known_threads: set[str], known_ids: set[str], since: int, now: datetime, deadline: float,
) -> None:
    """The two stages of :func:`_ingest_sent`, into ``markers`` and ``found``
    as each thing is learned."""
    if sent.get("state") != BACKFILL_DONE:
        sent["state"] = BACKFILL_RUNNING
        cursor = sent.get("cursor") or None
        for _ in range(SENT_BACKFILL_PAGES_PER_FIRE):
            if time.monotonic() >= deadline:
                break
            pairs, cursor, _estimate = gmail_client.list_sent_pairs(
                work.gmail, after_epoch=since, page_token=cursor,
            )
            sent["pages"] = int(sent.get("pages") or 0) + 1
            _claim_sent(pairs, known_threads, known_ids, markers, found)
            sent["cursor"] = cursor
            if not cursor:
                sent["state"] = BACKFILL_DONE
                break
    elif time.monotonic() < deadline:
        recent = int((now - timedelta(seconds=SENT_RECENT_LOOKBACK_SECONDS)).timestamp())
        pairs, _cursor, _estimate = gmail_client.list_sent_pairs(work.gmail, after_epoch=recent)
        _claim_sent(pairs, known_threads, known_ids, markers, found)

    pending = [
        message_id for message_id, marker in markers.items()
        if not marker.get("received_at") and not marker.get("gone")
    ]
    for message_id in pending[:SENT_STAMPS_PER_FIRE]:
        if time.monotonic() >= deadline:
            break
        try:
            received = gmail_client.stamp(work.gmail, message_id)
        except MessageGone:
            # She deleted it. Remember that, so no later fire asks again.
            markers[message_id]["gone"] = True
            found.setdefault(message_id, {})["gone"] = True
            continue
        markers[message_id]["received_at"] = _iso(received)
        found.setdefault(message_id, {})["received_at"] = _iso(received)
        work.sent_stamped += 1


def _claim_sent(
    pairs: list[tuple[str, str]], known_threads: set[str], known_ids: set[str],
    markers: dict[str, dict], found: dict[str, dict],
) -> None:
    """Turn one listing page into markers for the sent mail that joins a
    thread we already have — and only that. A message id that is already a
    sheet row or already a marker is left alone, so a mail she sent to
    herself (which Gmail files under both labels) keeps its real row and
    never doubles."""
    for message_id, thread_id in pairs:
        if not thread_id or thread_id not in known_threads or message_id in known_ids:
            continue
        known_ids.add(message_id)
        doc = {
            "kind": worktree.KIND_SENT,
            "thread_id": thread_id,
            "from_me": True,
            "received_at": None,
        }
        markers[message_id] = {**doc, "message_id": message_id}
        found[message_id] = doc


def _thread_since(doc: dict, now: datetime) -> int:
    backfill = doc.get("backfill") or {}
    return int(
        backfill.get("since_epoch")
        or (now - timedelta(days=BACKFILL_DAYS)).timestamp()
    )


def _backfill_thread_ids(
    user_id: str, work: _Work, thread_backfill: dict, thread_ids: dict[str, str],
    *, sent_backfill: dict, since: int, deadline: float,
) -> None:
    """Give the thread id to every message in ``thread_ids`` that has none:
    tracked before it was stored, or on the sheet and not tracked at all.

    Gmail's own listing carries ``threadId`` on every entry, so this walks the
    same 90-day window the mail backfill used — archived mail included, at 500
    pairs a call — and writes the ids onto the tracking documents. One that
    did not exist is created with the thread id alone: no ``retry_due``, so no
    fire re-asks it, and no ``kind``, so it is a row. A bounded number of
    pages per fire, the page token kept on the connection document, and
    ``state`` only ``done`` once nothing is missing or the listing runs out —
    so it resumes exactly where it stopped.

    Ids the listing never mentions (deleted, or older than the window) keep no
    thread id and are counted as ``unresolved``: they belong to no process,
    and the count says so rather than a guess filling in. They are also what
    keeps ``done`` done: the walk starts over only when MORE than that many
    are missing, which means records were lost, and the new count then
    includes whatever this walk could not find either."""
    missing = {message_id for message_id, thread in thread_ids.items() if not thread}
    if thread_backfill.get("state") == BACKFILL_DONE:
        given_up = int(thread_backfill.get("unresolved") or 0)
        if len(missing) <= given_up:
            thread_backfill["unresolved"] = len(missing)  # fewer, once she deletes such a row
            return
        logger.warning(
            "a12: %d message(s) of user %s have no thread id and %d were given up on: records "
            "were lost, so the thread walk starts over", len(missing), user_label(user_id), given_up,
        )
        _restart(thread_backfill)
    thread_backfill["state"] = BACKFILL_RUNNING
    if not missing:
        # Nothing left to resolve — a fresh connection whose every message
        # arrived with its thread id, or a walk that has caught up.
        thread_backfill.update(state=BACKFILL_DONE, cursor=None, unresolved=0)
        return

    cursor = thread_backfill.get("cursor") or None
    found: dict[str, dict] = {}
    try:
        for _ in range(THREAD_BACKFILL_PAGES_PER_FIRE):
            if time.monotonic() >= deadline:
                break
            pairs, cursor, _estimate = gmail_client.list_mail_pairs(
                work.gmail, after_epoch=since, page_token=cursor,
                max_results=gmail_client.LIST_THREAD_PAGE_MAX,
            )
            thread_backfill["pages"] = int(thread_backfill.get("pages") or 0) + 1
            for message_id, thread_id in pairs:
                if thread_id and message_id in missing:
                    found[message_id] = {"thread_id": thread_id}
                    thread_ids[message_id] = thread_id
                    missing.discard(message_id)
            thread_backfill["cursor"] = cursor if missing else None
            if not thread_backfill["cursor"]:
                thread_backfill["state"] = BACKFILL_DONE
                break
    finally:
        # Also when Gmail failed on a later page: the cursor has moved past
        # the pages that were read, so their ids are kept now or never.
        if found:
            firestore_repo.save_inbox_messages(user_id, found)
            thread_backfill["tagged"] = int(thread_backfill.get("tagged") or 0) + len(found)
            work.threads_tagged = len(found)
            _restart(sent_backfill)  # it dropped her replies in threads not known until now
            logger.info(
                "a12: thread ids backfilled for user %s: %d this fire, %d total",
                user_label(user_id), len(found), thread_backfill["tagged"],
            )
    if thread_backfill.get("state") == BACKFILL_DONE:
        thread_backfill["unresolved"] = len(missing)


def _backfill(work: _Work, backfill: dict, now: datetime) -> None:
    """Newest-first pages of the 90-day window. A page is only "done" — and
    the cursor only moves — once every id on it was handled; a page cut short
    by the budget is re-listed next fire and the id map skips its done ids."""
    since = int(backfill.get("since_epoch") or (now - timedelta(days=BACKFILL_DAYS)).timestamp())
    cursor = backfill.get("cursor") or None
    handled = 0
    while handled < BACKFILL_PER_FIRE:
        if work.out_of_time():
            break
        page_size = min(gmail_client.LIST_PAGE_MAX, BACKFILL_PER_FIRE - handled)
        ids, next_token, estimate = gmail_client.list_inbox(
            work.gmail, after_epoch=since, page_token=cursor, max_results=page_size
        )
        if estimate:
            backfill["total"] = max(int(backfill.get("total") or 0), int(estimate))
        page_complete = True
        for message_id in ids:
            if work.out_of_time():
                page_complete = False
                break
            if work.take(message_id):
                facts = work.triage(message_id)
                if facts:
                    work.add_new(facts)
            handled += 1
        if not page_complete:
            break
        backfill["done"] = int(backfill.get("done") or 0) + len(ids)
        cursor = next_token
        backfill["cursor"] = cursor
        if not cursor:
            backfill["state"] = BACKFILL_DONE
            break
    if backfill.get("total") is not None:
        backfill["total"] = max(int(backfill["total"]), int(backfill.get("done") or 0))


# --------------------------------------------------------------------------- #
# Today's plan — once a day, on the Dashboard, in the sheet's own morning
# --------------------------------------------------------------------------- #

#: Tries the plan model makes for one call: the client is built with
#: ``daily_plan.PLAN_MAX_RETRIES`` (0) retries, so one — no client retry, and
#: so no wait a provider's ``Retry-After`` could stretch past the fire.
PLAN_MODEL_TRIES = daily_plan.PLAN_MAX_RETRIES + 1
#: Room kept for connecting and for the answer to be read.
PLAN_MODEL_BACKOFF_SECONDS = 6.0
#: The shortest socket deadline a plan call is made with. With less time
#: than that left in a fire the plan waits for the next fire (five minutes
#: later) — no attempt is spent and nothing is squeezed into a busy share.
PLAN_MIN_TRY_SECONDS = 20.0
#: Kept back after the model for the plan's sheet write and the persist.
PLAN_WRITE_RESERVE_SECONDS = 15.0
#: The deadline for the one notice written when Gmail is disconnected: a
#: single attempt, so a disconnect is never held up by Sheets — and that one
#: attempt's socket deadline, so it cannot hang for the usual 30s either.
NOTICE_DEADLINE_SECONDS = 1.0
NOTICE_SOCKET_SECONDS = 5.0
#: The plan's own code for a defect in the plan path (never the model's):
#: the sheet shows the generic "could not be written" words.
PLAN_INTERNAL_ERROR = "internal_error"
#: ``plan.write_error`` when a defect of ours, not Sheets, kept the plan off
#: the Dashboard. Our words: an exception's own could carry anything.
PLAN_NOT_SHOWN = "The Dashboard was not updated: an internal error (logged)."


#: Zones a spreadsheet reports when nobody chose one: a sheet made by the
#: service account, or by an API, gets GMT (the throwaway sheet reports
#: ``Etc/GMT``). It says nothing about where she is, so it is not trusted as
#: her morning; the team's zone is used instead, and the plan records which.
_DEFAULT_ZONES = frozenset({
    "etc/gmt", "gmt", "utc", "etc/utc", "etc/universal", "universal", "etc/zulu", "zulu",
    "etc/gmt0", "gmt0", "etc/gmt+0", "etc/gmt-0", "etc/greenwich", "greenwich", "etc/uct", "uct",
})


def _sheet_zone(sheet: dict) -> ZoneInfo:
    """The spreadsheet's own time zone (``sheet.time_zone``, read at every
    check), or ``TEAM_TIMEZONE`` when none was read, Python does not know the
    name, or it is a GMT/UTC default (:data:`_DEFAULT_ZONES`). ``TODAY()`` in
    the sheet's formulas is evaluated in the sheet's zone: for a real zone
    the plan's date and the headline's "is this today's?" agree; for a GMT
    sheet the headline compares with ``>=``, so a sheet whose clock is
    behind India's never shows today's plan as stale."""
    name = str((sheet or {}).get("time_zone") or "")
    if name and name.strip().casefold() not in _DEFAULT_ZONES:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("a12: the sheet's time zone %r is unknown; using %s", name, TEAM_TIMEZONE)
    return TEAM_TIMEZONE


def _plan_board(doc: dict) -> tuple[int, str] | None:
    """``(Dashboard sheet id, which tab that is)`` when a plan is written for
    this connection at all; ``None`` with ``INBOX_DAILY_PLAN`` off, no
    Dashboard of the agent's, or a sheet whose check is not ``ok``. The
    second part changes whenever the tab is re-made, even under the same
    sheet id, so a re-made tab gets its plan back."""
    if not dashboard.daily_plan_enabled():
        return None
    sheet = doc.get("sheet") or {}
    if sheet.get("check") != CHECK_OK or sheet.get("dashboard") != dashboard.OURS:
        return None
    try:
        board = int(sheet.get("dashboard_id"))
    except (TypeError, ValueError):
        return None
    return board, f"{board}@{sheet.get('dashboard_made') or ''}"


def _plan_ready(doc: dict) -> bool:
    """The spec's preconditions: the 90-day mail backfill is done and —
    when the Worktree is the agent's — neither of its one-time backfills is
    still running, without which "Overdue reply" cannot be trusted. A
    Worktree of hers is not read at all, so it holds nothing back."""
    if (doc.get("backfill") or {}).get("state") != BACKFILL_DONE:
        return False
    standing = str((doc.get("sheet") or {}).get("worktree") or "")
    if standing == WORKTREE_CLAIMED:
        return True
    return standing == WORKTREE_OURS and not _worktree_backfilling(doc)


def _plan_due_now(doc: dict, now: datetime) -> bool:
    """Should this fire force the Worktree build for the plan? Only when a
    plan is wanted, is due, AND its preconditions already hold — a user still
    in the backfill would otherwise cost a full Inbox read on every fire from
    08:00 to 11:00 for a plan that cannot be made yet. Asked between the
    rows' write and their record, so a plan record it cannot read is a
    "no", never a failed fire."""
    try:
        if _plan_board(doc) is None or not _plan_ready(doc):
            return False
        local = now.astimezone(_sheet_zone(doc.get("sheet") or {}))
        return dashboard.plan_due(doc.get("plan") or {}, local)
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: could not tell whether today's plan is due for user %s",
            user_label(str(doc.get("user_id") or "")),
        )
        return False


def _plan_try_seconds(until: float) -> float:
    """The socket deadline a plan call can have so that all of its tries end
    before ``until`` (a ``time.monotonic()`` value)."""
    left = until - time.monotonic() - PLAN_MODEL_BACKOFF_SECONDS
    return min(float(daily_plan.PLAN_TIMEOUT_SECONDS), left / PLAN_MODEL_TRIES)


class _BoundedPlanModel:
    """The daily plan's model, made to end inside the fire.

    ``daily_plan.generate`` makes a second call when the first reply cannot
    be read or its plan is rejected (``ungrounded``, ``missed_alarm``), and a
    fire's share is a few minutes. So each call is built — by
    ``daily_plan.build_llm`` itself, with no client retries — with a socket
    deadline that lets it end before ``until``, and a call that could not is
    not made: ``TimeoutError``. Raised while the first one is built, that is
    a wait for the next fire (``_make_plan``); raised for the second, inside
    ``generate``, it is a timeout worth a retry later in the morning."""

    def __init__(self, until: float):
        self.until = until
        self._next = self._build()  # a missing key or no time is raised here, not mid-call

    def _build(self):
        per_try = _plan_try_seconds(self.until)
        if per_try < PLAN_MIN_TRY_SECONDS:
            raise TimeoutError("no time left in this fire for the daily plan's model call")
        return daily_plan.build_llm(timeout=per_try, max_retries=daily_plan.PLAN_MAX_RETRIES)

    def invoke(self, conversation):
        model, self._next = (self._next or self._build()), None
        return model.invoke(conversation)


def _plan_pass(
    user_id: str, doc: dict, work: _Work, *, progress: dict, spreadsheet_id: str, sheets,
    now: datetime, deadline: float, lease: _Lease,
) -> dict | None:
    """Make today's plan when it is due, and keep the Dashboard showing what
    the connection document says. Returns the new ``plan`` sub-document, or
    ``None`` when nothing changed.

    ``progress`` is the document as this fire leaves it (its backfill
    states), for the preconditions. Nothing here fails the fire: a model
    that is unavailable is recorded and told to her in words of the sheet's
    own (``dashboard.notice_for``); a sheet write that fails is recorded and
    made again on the next fire, from the document, with no second model
    call. Only the lease's holder writes (``sheet_writer.write_plan``).

    A defect anywhere in it is logged with its trace and contained: this
    runs after the rows are written and before they are recorded. The plan
    this fire made is kept all the same — it was paid for — and shown by
    the next one."""
    before = doc.get("plan") or {}
    plan = dict(before) if isinstance(before, dict) else {}
    try:
        board = _plan_board(doc)
        if board is None:
            return None
        local = now.astimezone(_sheet_zone(doc.get("sheet") or {}))
        ready = _plan_ready(progress)
        if ready and dashboard.plan_due(plan, local):
            plan = _make_plan(
                user_id, doc, work, plan, local=local, spreadsheet_id=spreadsheet_id, sheets=sheets,
                now=now, deadline=deadline,
            )
        plan = _show_plan(
            user_id, plan, board=board, notice=dashboard.notice_for(plan, local, ready=ready),
            spreadsheet_id=spreadsheet_id, sheets=sheets, now=now, lease=lease,
        )
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: today's plan for user %s was not shown: an internal error; this fire goes on "
            "and the plan is tried again on the next one", user_label(user_id),
        )
        plan = {**plan, "write_error": PLAN_NOT_SHOWN}
    return None if plan == before else plan


def _make_plan(
    user_id: str, doc: dict, work: _Work, plan: dict, *, local: datetime, spreadsheet_id: str,
    sheets, now: datetime, deadline: float,
) -> dict:
    """One attempt at today's plan, or none at all when this fire cannot give
    it what it needs (no Worktree read, or too little time left) — a wait is
    not an attempt."""
    until = deadline - PLAN_WRITE_RESERVE_SECONDS
    if _plan_try_seconds(until) < PLAN_MIN_TRY_SECONDS:
        # Before anything is read for the plan: a busy inbox must not pay a
        # full read on every fire to find out there is no time to use it.
        logger.info(
            "a12 daily plan for user %s waits for a later fire: %.0fs left in this one",
            user_label(user_id), max(0.0, deadline - time.monotonic()),
        )
        return plan
    inputs = work.plan_inputs
    if inputs is None and str((doc.get("sheet") or {}).get("worktree") or "") == WORKTREE_CLAIMED:
        # Her Worktree tab is never read: the plan stands on the mail alone,
        # read here. A read that failed is not tried again inside the same
        # hour — a sheet that times out must not cost a full read every fire.
        hour = f"{local.date().isoformat()}T{local.hour:02d}"
        if plan.get("read_failed") == hour:
            return plan
        try:
            inputs = ([], sheet_writer.read_inbox(spreadsheet_id, svc=sheets), {})
        except SheetsUnavailable as exc:
            logger.warning("a12 daily plan for user %s waits an hour: %s", user_label(user_id), exc)
            return {**plan, "read_failed": hour}
    if inputs is None:
        logger.info(
            "a12 daily plan for user %s waits: the Worktree was not read on this fire",
            user_label(user_id),
        )
        return plan
    processes, rows, thread_ids = inputs
    try:
        mail = [
            fact for fact in (
                daily_plan.mail_fact_from_row(row, connected_address=work.address, thread_ids=thread_ids)
                for row in rows
            ) if fact is not None
        ]
        candidates = daily_plan.build_candidates(processes, mail, today=local.date())
        model = None
        if candidates.facts:
            try:
                model = _BoundedPlanModel(until)
            except TimeoutError:
                # Reading the rows took the time the first check saw: a wait
                # for the next fire, exactly as if the check had said so.
                logger.info(
                    "a12 daily plan for user %s waits for a later fire: no time left to call",
                    user_label(user_id),
                )
                return plan
            except (ModelUnavailable, InboxOffline):
                model = None  # generate() builds its own, fails the same way, and says so
        result = daily_plan.generate(candidates, llm=model, now=now)
        # Inside: an answer that cannot be recorded was still paid for, and
        # without an attempt on the record every fire would buy it again.
        return _record_plan(user_id, work, plan, result, candidates, local=local)
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        # Logged with its trace and recorded as not worth retrying today, so
        # it fails once a day, loudly, instead of failing every fire 8-11
        # after the rows are written and before they are recorded.
        logger.exception("a12 daily plan for user %s failed with an internal error", user_label(user_id))
        candidates = daily_plan.Candidates(today=local.date())
        result = daily_plan.Unavailable(
            code=PLAN_INTERNAL_ERROR, reason="Today's plan failed with an internal error (logged).",
            retry=False,
        )
    return _record_plan(user_id, work, plan, result, candidates, local=local)


def _record_plan(
    user_id: str, work: _Work, plan: dict, result, candidates, *, local: datetime,
) -> dict:
    """``generate``'s answer onto the ``plan`` sub-document. ``Ok`` and
    ``Empty`` replace what the Dashboard shows and mark it to be written in
    full; ``Unavailable`` changes only today's attempt record — the last plan
    stays, and only its notice (G6) will change."""
    today = local.date().isoformat()
    previous = plan if str(plan.get("day") or "") == today else {}
    attempt = {
        "day": today, "attempts": int(previous.get("attempts") or 0) + 1,
        "attempt_hour": local.hour, "time_zone": str(local.tzinfo),
    }
    rows: list[dashboard.PlanRow] = []
    if isinstance(result, daily_plan.Ok):
        rows = dashboard.plan_rows(result.suggestions, candidates)
    if isinstance(result, daily_plan.Ok) and rows:
        plan = {
            **plan, **attempt, "outcome": dashboard.OUTCOME_OK, "code": "", "retry": False,
            "reason": "", "date": today, "state": dashboard.PLAN_OK,
            "headline": dashboard.headline_for(rows), "rows": [row.as_doc() for row in rows],
            "on_sheet": None,
        }
        outcome = dashboard.OUTCOME_OK
    elif isinstance(result, daily_plan.Empty):
        plan = {
            **plan, **attempt, "outcome": dashboard.OUTCOME_EMPTY, "code": "", "retry": False,
            "reason": "", "decided_by": result.decided_by, "date": today,
            "state": dashboard.PLAN_EMPTY, "headline": result.message, "rows": [], "on_sheet": None,
        }
        outcome = dashboard.OUTCOME_EMPTY
    else:
        if isinstance(result, daily_plan.Unavailable):
            code, retry, reason = result.code, bool(result.retry), result.reason
            work.model_refused = work.model_refused or bool(result.breaker_opened)
        else:  # an Ok whose every suggestion had a kind with no chip: nothing to show
            code, retry, reason = "no_rows", False, "None of the plan's suggestions could be shown."
        plan = {
            **plan, **attempt, "outcome": dashboard.OUTCOME_UNAVAILABLE, "code": code,
            "retry": retry, "reason": reason,
        }
        outcome = f"{dashboard.OUTCOME_UNAVAILABLE}:{code}"
    work.plan_outcome = outcome
    logger.info(
        "a12 daily plan for user %s: %s (attempt %d, %d row(s), sheet-local hour %d)",
        user_label(user_id), outcome, attempt["attempts"], len(rows), local.hour,
    )
    return plan


def _show_plan(
    user_id: str, plan: dict, *, board: tuple[int, str], notice: str, spreadsheet_id: str,
    sheets, now: datetime, lease: "_Lease | None",
) -> dict:
    """Bring the Dashboard in line with ``plan``: the whole plan block when
    the tab has not shown this plan yet (a new plan, a re-made tab, or a write
    that failed), otherwise G6 alone when the notice changed, otherwise
    nothing — not a call."""
    sheet_id, key = board
    whole = plan.get("on_sheet") != key
    if not whole and notice == str(plan.get("notice") or ""):
        return plan
    requests = (
        dashboard.shown_plan_requests(sheet_id, plan, notice=notice) if whole
        else dashboard.notice_requests(sheet_id, notice)
    )
    try:
        sheet_writer.write_plan(spreadsheet_id, requests, svc=sheets, hold=lease)
    except LeaseLost:
        logger.warning(
            "a12: today's plan for user %s was not written: the fire's lease was taken over",
            user_label(user_id),
        )
        return plan
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: today's plan for user %s was not written (%s); it is written on the next fire",
            user_label(user_id), exc,
        )
        return {**plan, "write_error": str(exc)}
    return {**plan, "notice": notice, "on_sheet": key, "written_at": _iso(now), "write_error": None}


def _announce_disconnected(
    user_id: str, doc: dict, *, hold: "_Lease | None", now: datetime,
) -> dict | None:
    """Gmail is disconnected (a revoked grant, or she disconnected it): say
    on the Dashboard that no new plan is coming. Best effort, one attempt —
    a disconnect never waits on Sheets and never fails for it. Returns the
    ``plan`` sub-document to store, or ``None`` when nothing was written."""
    try:
        board = _plan_board(doc)
        plan = dict(doc.get("plan") or {})
        if board is None or plan.get("notice") == dashboard.NOTICE_DISCONNECTED:
            return None
        spreadsheet_id = str((doc.get("sheet") or {}).get("id") or "")
        with sheet_writer.within_deadline(time.monotonic() + NOTICE_DEADLINE_SECONDS):
            sheet_writer.write_plan(
                spreadsheet_id, dashboard.notice_requests(board[0], dashboard.NOTICE_DISCONNECTED),
                hold=hold, timeout=NOTICE_SOCKET_SECONDS,
            )
    except Exception as exc:  # noqa: BLE001 — best effort: a disconnect never fails for this
        logger.warning(
            "a12: the Dashboard of user %s was not told Gmail is disconnected (%s)",
            user_label(user_id), type(exc).__name__,
        )
        return None
    return {**plan, "notice": dashboard.NOTICE_DISCONNECTED, "written_at": _iso(now)}
