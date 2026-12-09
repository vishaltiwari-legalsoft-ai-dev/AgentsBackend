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
5b'. The **Sorter** (``INBOX_SORTER``), between that build and its write, and
   only on a fire that builds anyway: the open requests with no usable due
   date that wait on her are read by a model as now / later / optional
   (``sorter.py``), a batch at a time, with what is left of the fire and at
   most :data:`SORTER_STAGE_SECONDS`; every reading is stored per
   conversation (``inbox_triage_routes``) with the fingerprint of the facts
   it was made on. ``INBOX_SORTER_APPLY`` makes the focus tabs use them:
   "optional" leaves "Act within 3 days", and "later" moves to the
   "Long-term" tab, which exists for that user from then on (and stays on
   Act for as long as there is no such tab of the agent's to hold it).
   Derived data, and contained: nothing in it can stop the mail being
   written or recorded, and a conversation with no usable reading is shown
   exactly as slice one showed it.
5b''. The **work tabs** (``INBOX_WORK_TABS``, S4): the tabs she confirmed in
   Agent Hub (``tabs.items``). A tab she asked for (or renamed in the panel)
   since the last check is made by the next fire, right after the mail is
   written — one metadata read, one atomic batch a tab, marker last — and
   the same fire's build fills it: every open conversation (and the quiet
   ones S2 keeps) goes to at most one tab by code (``work_views.best_tab``;
   a kept suggestion by its verified signals, a tab of hers by the words of
   its name and about), the changed routes are stored with ``ts = rule``,
   and each tab's rectangle rides in the views' one batch. Her entries get
   the state, ``sheet_id`` and counts; ``work_tabs`` the fuller record S6
   reads. A rename she makes in Sheets is adopted by the hourly check; a tab
   she deletes is never made again unless she asks for it back; one she
   turns off gets one "Paused" stamp and nothing more. Contained like every
   derived step; with the switch off not one line of it runs.

**Derived calls never touch the global model breaker.** The Sorter's and the
plan's model calls are bigger than the breaker's probe, so a provider that
refuses the ACCOUNT on one of them (401, 402, a non-moderation 403) says
nothing the breaker should act on: that user's derived calls cool off for
:data:`DERIVED_COOLOFF_SECONDS` (``derived_calls`` on the connection
document) and no Sorter or plan call is made for them meanwhile. Nobody's
mail is paused and the cron goes on to the next user. Only a triage call
opens the breaker.
5c. **Today's plan**, on the Dashboard tab: once a day from 08:00 in the
   SPREADSHEET's own time zone, retried at 09:00 and 10:00 only after a
   failure worth retrying, made from the rows and processes the Worktree
   build just read, with only the time the fire has left (a call that could
   not end inside the fire is not made) and written by the lease's holder
   alone. An unavailable model changes only the notice cell; the last plan
   stays. Never fails the fire. ``INBOX_DAILY_PLAN`` switches it off.
5d. The **Profiler** (``INBOX_PROFILE``), in SHADOW: for a user the switch
   covers whose 90-day read and both walks are done and for whom a profile
   is wanted, a fire with at least :data:`PROFILE_MIN_LEFT_SECONDS` of its
   share left works out the kinds of work she does (``profile.py``) from the
   rows, thread ids, sent markers and open conversations the build of this
   fire already holds, and stores a PROPOSAL of work tabs under ``profile``
   on the connection document. Nothing is shown to her and no tab is made.
   At most one run a fire and :data:`PROFILE_RUNS_PER_DAY` a day; a refused
   account starts the derived-calls cool-off like any derived call; any
   other failure is recorded with its code and tried again by the same
   rules. Derived data, and contained: nothing in it can stop the mail or
   the views. With the switch off not one line of it runs.
6. Only then persist: per-message tracking, the counters, ``last_poll`` and
   the new checkpoint (and the ``plan`` and ``profile`` sub-documents).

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
import re
import time
import traceback
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date as date_type
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from googleapiclient.errors import HttpError

from app.services import firestore_repo

from . import (
    ROLLOUT_PREFIX_CHARS, chat, closer, daily_plan, dashboard, focus_tabs, gmail_client, gmail_oauth, rollout,
    sheet_writer, sorter, summarise, user_label, work_tabs, work_views, worktree,
)
# As ``profiler``: ``connect`` has a local called ``profile`` (Gmail's).
from . import profile as profiler
from .gmail_client import GmailUnavailable, HistoryExpired, MessageGone
from .gmail_oauth import (
    ExchangeFailed, RevokedGrant, SealedTokenUnreadable, TokenKeyMissing, TokenRefreshFailed,
)
from .sheet_layout import (
    MESSAGE_URL, WORK_SHEET_NAME_KEPT, WORKTREE_HEADERS, RowFacts, agent_values, parse_sheet_ref,
    sheet_url, worktree_requests,
)
from .sheet_writer import (
    CHECK_MR_SOURCE, CHECK_OK, ORDER_BLOCKED, ORDER_FILTERED, ORDER_RETRY_SECONDS,
    ORDER_SETTLED, RETRIED_COVER_SECONDS, WORKTREE_CLAIMED, WORKTREE_OURS, LayoutMismatch,
    WORK_RENAME_FAILED, WORK_RENAME_TAKEN, SheetCheck, SheetsRefused, SheetsUnavailable, SheetsUnreachable,
    WorkWanted,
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
#: The staged switch for restyling an EXISTING sheet in the Midnight look
#: (S6), same values as :data:`FOCUS_SWITCH`: a covered user's classic sheet
#: is restyled once (compare-and-swap) and her focus tabs are written in it.
#: A NEW sheet is made in Midnight whatever it says. Off — the default — is
#: an existing classic sheet exactly as it was, request for request.
THEME_SWITCH = "INBOX_THEME"
#: The staged switch for the Sorter (S2), same values as :data:`FOCUS_SWITCH`.
#: Covering a user makes every build of theirs run the Sorter stage and store
#: what it read, and say in one log line what WOULD move — and changes no tab:
#: shadow mode, on real mail.
SORTER_SWITCH = "INBOX_SORTER"
#: The staged switch that makes the focus tabs USE the stored readings, and
#: gives the user the "Long-term" tab. It does nothing for a user unless
#: :data:`SORTER_SWITCH` and :data:`FOCUS_SWITCH` cover them too.
SORTER_APPLY_SWITCH = "INBOX_SORTER_APPLY"
#: What the two switches come to for one user (:func:`_sorter_mode`).
SORTER_OFF, SORTER_SHADOW, SORTER_APPLIED = "off", "shadow", "applied"
#: The most wall clock one fire gives the Sorter's model calls, counted from
#: the stage's start. A call is made only if it can END inside this and inside
#: the fire's own share less the write reserves, so the stage can never take
#: another inbox's time; 45s is room for the usual six calls of ~4s (measured
#: p95 4.3s a 40-item batch) and for exactly one call that runs to its 30s
#: socket deadline.
SORTER_STAGE_SECONDS = 45.0
#: ``sorter.outcome`` on the connection document. Codes only.
SORTER_OK, SORTER_IDLE, SORTER_WAITING, SORTER_ERROR = "ok", "idle", "waiting", "error"
#: Nobody was asked: this user's derived calls are cooling off.
SORTER_COOLING = "cooling_off"
#: How long one user's DERIVED model calls (the Sorter, Today's plan) stay
#: off after the provider refused the account on one of them. 15 minutes —
#: three fires, the model breaker's own cool-off — so an account that was
#: topped up is noticed within a quarter of an hour and a dead one costs
#: each user at most four small refused calls an hour. Mail triage is not
#: affected by it in any way.
DERIVED_COOLOFF_SECONDS = 900.0
#: The outcome's code when the stored readings could not be read at all.
SORTER_ROUTES_UNREAD = "routes_unread"
#: ``Unavailable`` codes that mean no call was made — nothing was asked of the
#: model, so no attempt is charged to anyone.
_SORTER_NOT_ASKED = frozenset({
    sorter.UNAVAILABLE_NO_TIME, sorter.UNAVAILABLE_NO_MODEL,
    sorter.UNAVAILABLE_BREAKER_OPEN, sorter.UNAVAILABLE_BREAKER_UNKNOWN,
})
#: Failures the CONTENT caused — the reply could not be read, or the
#: provider refused that request for what is in it (moderation, another
#: 4xx). Only these are charged as attempts, and only these leave the stage
#: running for the next batch. Every other failure is about the provider,
#: the account or the clock: charged to nobody, and the stage stops.
_SORTER_CONTENT = frozenset({sorter.UNAVAILABLE_BAD_OUTPUT, sorter.UNAVAILABLE_REFUSED})
#: The counts the Sorter's record and the panel carry, all integers.
_SORTER_COUNTS: tuple[str, ...] = (
    "candidates", "asked", "waiting", "calls", "sorted", "gated", "left", "deferred", "stored",
    "dropped", "act", "long", "optional", "unsorted", "would_leave_act",
)
#: The staged switch for the Profiler (S3), same values as :data:`FOCUS_SWITCH`.
#: Covering a user makes a fire of theirs, when the rules below hold, work out
#: a proposal of work tabs and STORE it — shadow mode: nothing is shown to the
#: user, no tab is made, and no other stage reads the proposal.
PROFILE_SWITCH = "INBOX_PROFILE"
#: A run is started only with this much of the user's share left, measured
#: after the views and the plan (the plan's step 7).
PROFILE_MIN_LEFT_SECONDS = 90.0
#: Kept back after the model for the run's own record and the persist — two
#: or three Firestore writes; no Sheets write follows the Profiler.
PROFILE_PERSIST_RESERVE_SECONDS = 15.0
#: The most wall clock one fire gives the pass — its input and every call —
#: counted from its start, whatever the share: a call is made only if it can
#: END inside this and inside the share less the persist reserve. 75s is what
#: a fire with exactly :data:`PROFILE_MIN_LEFT_SECONDS` left has, so every run
#: is bounded alike: one call at its full 60s socket deadline, and a re-ask
#: only when the first answer came back within ~27s (measured p95: 7.7s
#: Sonnet 5.5, 17.3s Opus 5.5).
PROFILE_STAGE_SECONDS = PROFILE_MIN_LEFT_SECONDS - PROFILE_PERSIST_RESERVE_SECONDS
#: A build is FORCED for the Profiler (on a fire that would not otherwise
#: read the Inbox tab) only with this much more than the minimum left, so the
#: build — the thread index, one sheet read, at most one write — leaves the
#: run its ninety seconds. For a user the Sorter runs for, its stage's share
#: (:data:`SORTER_STAGE_SECONDS`) is added: a build sets that stage off too.
PROFILE_FORCE_MARGIN_SECONDS = 30.0
#: Runs one user gets in one (UTC) day, counted under ``profile.runs``. A run
#: is a pass that asked the model or reached a verdict; a pass that could not
#: ask (no time, no model, the breaker) is not one.
PROFILE_RUNS_PER_DAY = 3
#: A stored "not enough" is looked at again after this long.
PROFILE_NOT_ENOUGH_RETRY_SECONDS = 7 * 86400
#: A failure another fire could not do better on (the provider refused the
#: request for its content, a defect of ours) waits this long.
PROFILE_NO_RETRY_WAIT_SECONDS = 86400
#: ``profile.state`` values that are the pipeline's, beside the three
#: ``profile.py`` writes (ready / not_enough / unavailable). ``requested`` is
#: STORED — by every connect (:func:`connect`), and by the next slice's
#: "Suggest again" — and is also what the panel is told while a run is due.
#: ``off`` and ``waiting`` are only ever told, never stored: the feature is
#: not on for the caller / her mail is still being read. The names are the
#: S5 API contract's (``s5-api-contract.md``); its ``reading`` — a run in
#: flight — is not told by this slice: a run lasts seconds inside a fire.
PROFILE_OFF, PROFILE_WAITING, PROFILE_REQUESTED = "off", "waiting", "requested"
#: Why no run is due (:func:`_profile_hold`) or was made. Codes only.
PROFILE_HOLD_READING, PROFILE_HOLD_NOT_WANTED = "reading", "not_wanted"
PROFILE_HOLD_COOLING, PROFILE_HOLD_CAP = "cooling_off", "daily_cap"
PROFILE_HOLD_NO_BUILD, PROFILE_HOLD_NO_TIME = "no_build", "no_time"
#: ``profile.code`` for a defect of ours in the pass (never the model's), and
#: the sentence stored with it. Our words: an exception's own could carry
#: anything, a subject line included.
PROFILE_INTERNAL_ERROR = "internal_error"
PROFILE_INTERNAL_REASON = "The Profiler failed with an internal error (logged); no work tabs were suggested."
#: The staged switch for the work tabs (S4), same values as
#: :data:`FOCUS_SWITCH`. Covering a user makes her fires make the work tabs
#: she confirmed in Agent Hub (``tabs.items``) and keep them filled; off —
#: the default in code — and not one line of the work tabs runs: nothing is
#: read for them, created, written, routed or deleted.
WORK_SWITCH = "INBOX_WORK_TABS"
#: The Closer (``closer.py``): a later email that shows an open request is
#: done closes it visibly, with a note. off / users:<prefix> / on; off by default.
CLOSER_SWITCH = "INBOX_CLOSER"
#: A work tab whose making was refused, or whose title was taken, is tried
#: again by the hourly check — and by a fire's own step (one read) only once
#: this long has passed, so a refusal never costs a read on every fire.
WORK_STEP_RETRY_SECONDS = 3600
#: ``work_tabs.<id>.error`` when making the tab failed. Our words.
WORK_CREATE_FAILED = "The agent could not add this tab to your sheet; it tries again within the hour."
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
    patch: dict = {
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
    }
    asks = _profile_covers(user_id)
    if asks:
        # Every connect — the first, and each one after a disconnect or a
        # revoked grant — asks "which tabs shall I make?" again (the owner,
        # 2026-12-08). Merged: the proposal that stood and her confirmed
        # ``tabs`` stay as they are until a new proposal is ready, and the
        # Profiler runs by its own rules once this connection's 90-day read
        # and walks are done. For a user ``INBOX_PROFILE`` does not cover,
        # this write is exactly the one it always was.
        patch["profile"] = {"state": PROFILE_REQUESTED, "build_forced_at": None}
    doc = firestore_repo.save_inbox_connection(user_id, patch)
    if asks:
        doc = _note_reconnected(user_id, doc, now)
    return _activate_backfill(user_id, doc)


def _note_reconnected(user_id: str, doc: dict, now: datetime) -> dict:
    """She connected again and already has work tabs: say when
    (``tabs.reconnected_at``), so the panel can ask "keep these tabs, or
    change them?" for THIS connection instead of proposing as if she had
    none. Nothing else under ``tabs`` is named, so the merge keeps her tabs
    and her answers. With no tabs yet nothing is written.

    Bookkeeping after the grant is sealed and stored: a failure here is
    logged and never fails the connect."""
    tabs = doc.get("tabs")
    items = tabs.get("items") if isinstance(tabs, dict) else None
    if not (isinstance(items, list) and items):
        return doc
    try:
        return firestore_repo.save_inbox_connection(user_id, {"tabs": {"reconnected_at": _iso(now)}})
    except Exception as exc:  # noqa: BLE001 — the connection itself is stored
        _profile_trace("recording a reconnect beside her work tabs", user_id, exc)
        return doc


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
    known_focus: dict | None = None, work_from: "tuple[dict, datetime] | None" = None,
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
    (:func:`_focus_standing`).

    ``work_from`` is ``(the fire's document, its now)``, passed only by a
    fire's own check for a user ``INBOX_WORK_TABS`` covers: set-up is then
    asked about every work tab she has (made, renamed, adopted, noticed
    gone), and what it found is stored under ``work_tabs`` in the same save."""
    work_items: list = []
    if work_from is not None and hold is not None:
        work_items = _work_safely("reading the work tabs", user_id, [], _work_items, user_id, work_from[0])
    work_wanted: tuple = ()
    if is_mr_sheet(spreadsheet_id):
        result = SheetCheck(CHECK_MR_SOURCE, "")
    else:
        # Set-up is asked for the focus tabs only where the switch covers this
        # user; for everyone else the call is the one it has always been.
        wanted = _focus_keys(user_id)
        if work_items:
            work_wanted = _work_safely(
                "deciding what set-up looks at for the work tabs", user_id, (), _work_wanted_for,
                work_items, work_from[0], spreadsheet_id=spreadsheet_id, now=work_from[1], every=True)
        result = sheet_writer.check(
            spreadsheet_id, caller_email=email, reorder=reorder, hold=hold,
            ordering_known=ordering_known, **({"focus": wanted} if wanted else {}),
            **({"theme": True} if _theme_covers(user_id) else {}),
            **({"work": work_wanted} if work_wanted else {}),
        )
    carried = bool(ordering_known) and result.ordering == ordering_known
    checked_at = _iso(_utcnow())
    focus = _focus_safely(
        "what set-up found about the focus tabs", user_id, {}, _focus_standing, result,
        known=known_focus if hold is None else None,
    )
    found_work: dict = {}
    if work_wanted and result.status == CHECK_OK:
        found_work = _work_safely(
            "what set-up found about the work tabs", user_id, {}, _work_apply, user_id, work_from[0],
            getattr(result, "work", ()) or (), work_items, spreadsheet_id=spreadsheet_id, now=work_from[1],
        )
    doc = firestore_repo.save_inbox_connection(user_id, {
        # What set-up found about each focus tab it was asked for. Absent —
        # the key itself — whenever it was not asked: nothing is written for
        # a user the switch does not cover.
        **({"focus": focus} if focus else {}),
        # The same for her work tabs (S4), only from a fire's own check.
        **({"work_tabs": found_work} if found_work else {}),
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
            # The sheet wears Midnight (made new, already themed, or restyled):
            # on the record only once true, so a classic sheet's record is as
            # it always was.
            **({"themed": True} if getattr(result, "themed", False) else {}),
            # The spreadsheet's own zone, read at every check; kept as it was
            # when a check did not carry one.
            **({"time_zone": result.time_zone} if result.time_zone else {}),
            # Every tab's title and sheet id, from the read set-up makes
            # anyway (S5): what the work tabs' "already in your sheet" rule
            # reads. Never sent to the panel. Empty for an answer that is not
            # ``ok`` — like ``title``, it is not the caller's to know then.
            "tab_titles": _titles_record(result) if result.status == CHECK_OK else [],
        },
        **(extra or {}),
    })
    return _activate_backfill(user_id, doc)


#: Tabs one check records at most, and a title's length (Sheets' own cap).
TAB_TITLES_MAX, TAB_TITLE_CHARS = 200, 100


def _titles_record(result: SheetCheck) -> list[dict]:
    """``sheet.tab_titles``: ``[{title, id}]``, a list so a merge replaces it
    whole, bounded. A derived extra: an entry that is not a title and an id
    is left out, never a reason for the check to fail."""
    out: list[dict] = []
    for entry in tuple(result.tab_titles or ())[:TAB_TITLES_MAX]:
        title, sheet_id = (tuple(entry) + (None, None))[:2] if isinstance(entry, (tuple, list)) else (None, None)
        if isinstance(title, str) and isinstance(sheet_id, int) and not isinstance(sheet_id, bool):
            out.append({"title": title[:TAB_TITLE_CHARS], "id": sheet_id})
    return out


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
    nulls — except ``tabs``, which only a caller ``INBOX_PROFILE`` covers
    gets (its absence is what keeps the "Work tabs" card off the panel).
    ``enabled`` is always true: any signed-in user who reaches this may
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
    payload = {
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
        # Added 2026-12-08 (S2), read with a default on the console: what the
        # Sorter did on this inbox's last build — ``state`` is off / shadow /
        # applied by the switches, ``outcome`` a code, the rest counts. Never
        # a subject, a name or a reading's words.
        "sorter": _sorter_status(user_id, doc),
        # Added 2026-12-08 (S3), read with a default on the console: the
        # Profiler's stored proposal as names and counts, in the S5 API
        # contract's shape — ``state`` is off (whenever ``INBOX_PROFILE``
        # does not cover the caller) / waiting / requested / ready /
        # not_enough / unavailable. Never an example subject or a signal.
        "profile": _profile_status(user_id, doc, now=now),
        # Added 2026-12-09 (chat P1), read with a default on the console: no
        # ``chat`` key, or ``state`` "off", and the panel draws no chat.
        # ``cap`` is questions a day; the chat routes' own ``limits`` win.
        "chat": chat_status_block(user_id),
        "rows_24h": rows_in_window(doc.get("recent_fires") or [], now),
        "needs_review": int(doc.get("needs_review") or 0),
        "generated_at": _iso(now),
    }
    # Added 2026-12-08 (S5), read with a default on the console: her work
    # tabs (``work_tabs.block``). Only for a caller ``INBOX_PROFILE`` covers —
    # absent, the "Work tabs" card is not drawn.
    tabs = _tabs_status(user_id, doc)
    if tabs is not None:
        payload["tabs"] = tabs
    return payload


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
    #: What the Sorter stage did on this fire's build — stored under
    #: ``sorter``. ``None`` when it did not run, which is every fire of a user
    #: ``INBOX_SORTER`` does not cover.
    sorter: dict | None = None
    #: The derived-calls cool-off a refused account started on THIS fire
    #: (``derived_calls`` on the connection document); ``None`` otherwise.
    #: While set, no further Sorter or plan call is made on this fire.
    derived: dict | None = None
    #: ``INBOX_PROFILE`` covers this user, read ONCE when the fire starts.
    #: ``False`` — every fire of a user it does not cover — means nothing of
    #: the Profiler runs on this fire: nothing is kept for it, asked or stored.
    profiling: bool = False
    #: ``(inbox rows, thread ids, sent markers, every open process)`` from this
    #: fire's build, by reference — what a Profiler run is made from, so it
    #: reads nothing the build did not. ``None`` when no build ran.
    profile_inputs: tuple | None = None
    #: This fire asked for its build on the Profiler's account.
    profile_forced: bool = False
    #: What to merge under ``profile`` on the connection document; ``None``
    #: on the (common) fire with nothing to say.
    profile: dict | None = None
    #: ``{tab id: record}`` for the work tabs this fire's build looked at —
    #: stored under ``work_tabs``. ``None`` on every fire of a user
    #: ``INBOX_WORK_TABS`` does not cover.
    work_tabs: dict | None = None
    #: ``{tab id: work_views.ItemChange}`` — what this fire's writes change
    #: on her panel's ``tabs.items[]`` (state, counts), written after the
    #: persist in one transaction (:func:`_work_write_items`).
    tab_items: dict = field(default_factory=dict)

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
    reserve = _reserve_seconds(doc, focus=bool(_focus_wanted(user_id, doc)) or bool(_work_wanted(user_id, doc)))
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
    reserve = _reserve_seconds(doc, focus=bool(_focus_wanted(user_id, doc)) or bool(_work_wanted(user_id, doc)))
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
    work.profiling = _profile_covers(user_id)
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

    # 5a. the work tabs she confirmed or renamed in Agent Hub since the last
    # check, made now — after the mail is written, so nothing here can keep
    # it off the sheet — so the build below fills them on this same fire.
    # One read, only when a tab is wanted; the very document it was given
    # for every user ``INBOX_WORK_TABS`` does not cover.
    views_doc = _work_safely(
        "making the work tabs", user_id, doc, _work_step, user_id, doc,
        spreadsheet_id=spreadsheet_id, sheets=sheets, lease=lease, now=now,
    )

    # 5b. the Worktree view, over the sheet the rows just landed in. Derived
    # data: it never fails the fire and never touches an Inbox cell. On the
    # fire today's plan is due it is rebuilt whatever changed, so the plan is
    # made from what the build just read — and likewise on a fire a Profiler
    # run is due and has room for (never for a user ``INBOX_PROFILE`` does
    # not cover: the ``or`` is then one attribute read).
    thread_backfill, sent_backfill, worktree_state = _worktree_pass(
        user_id, views_doc, work, spreadsheet_id=spreadsheet_id, sheets=sheets, now=now,
        deadline=deadline - WRITE_RESERVE_SECONDS, lease=lease,
        force=_plan_due_now(doc, now) or _profile_forces(user_id, doc, work, now=now, deadline=deadline),
    )

    # 5c. today's plan on the Dashboard — after the mail and the Worktree,
    # with only the time this fire has left, so it can never starve either.
    progress = {
        **doc, "backfill": backfill, "thread_backfill": thread_backfill,
        "sent_backfill": sent_backfill, "worktree": worktree_state,
    }
    plan = _plan_pass(
        user_id, doc, work, progress=progress,
        spreadsheet_id=spreadsheet_id, sheets=sheets, now=now, deadline=deadline, lease=lease,
    )

    # 5d. the Profiler, in shadow — last of all, with what this fire has left.
    _profile_pass(user_id, doc, work, progress=progress, now=now, deadline=deadline)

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
    if work.sorter:
        patch["sorter"] = work.sorter
    if work.derived:
        patch["derived_calls"] = work.derived
    if work.profile:
        patch["profile"] = work.profile
    if work.work_tabs:
        patch["work_tabs"] = work.work_tabs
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
    if work.tab_items:
        # Her panel's entries for the work tabs this fire's writes changed —
        # filled (ours), gone (deleted), their counts — in their own
        # transaction, never over a change the panel made meanwhile, and
        # never able to undo the record just saved.
        _work_write_items(user_id, dict(work.tab_items), now)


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
    # The work tabs ride in the check a fire makes (it holds the lease): the
    # hourly look that makes, renames, adopts and notices them costs no read.
    looked = {"work_from": (doc, now)} if hold is not None and _work_covers(user_id) else {}
    return _check_and_store(
        user_id, str(sheet["id"]), email=email, reorder=True, hold=hold,
        ordering_known=ORDER_FILTERED if filtered_stands else "", **looked,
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


def _switch_covers(name: str, user_id: str) -> bool:
    """Does the staged switch ``name`` cover this user? Read from the
    environment on every call; what a value says and cannot be honoured is
    logged once and covers nobody."""
    switch = rollout(name)
    if switch.invalid and (name, switch.invalid) not in _switch_warned:
        _switch_warned.add((name, switch.invalid))
        logger.warning(
            "a12: %s carries %d value(s) that are not honoured — a word that is not off / "
            "on / users:, or a user-id prefix shorter than %d characters. They cover nobody.",
            name, len(switch.invalid), ROLLOUT_PREFIX_CHARS,
        )
    return switch.allows(user_id)


def _sorter_mode(user_id: str) -> str:
    """:data:`SORTER_OFF`, :data:`SORTER_SHADOW` or :data:`SORTER_APPLIED`
    for this user on this fire. Off unless :data:`SORTER_SWITCH` covers them;
    applied only when :data:`SORTER_APPLY_SWITCH` and :data:`FOCUS_SWITCH` do
    as well — a reading is applied on a tab, and without the tabs there is
    nothing to apply it to. A defect here is "off": with the first switch
    unset nothing past its one read is evaluated."""
    try:
        if not _switch_covers(SORTER_SWITCH, user_id):
            return SORTER_OFF
        if _switch_covers(SORTER_APPLY_SWITCH, user_id) and _switch_covers(FOCUS_SWITCH, user_id):
            return SORTER_APPLIED
        return SORTER_SHADOW
    except Exception:  # noqa: BLE001 — a gate on a derived extra: never what stops the mail
        logger.exception("a12: %s could not be read; the Sorter is off for this fire", SORTER_SWITCH)
        return SORTER_OFF


def _focus_keys(user_id: str) -> tuple[str, ...]:
    """The focus tabs (``focus_tabs.Tab.key``) this user gets on this fire:
    none unless :data:`FOCUS_SWITCH` covers the user; then every tab that
    needs no reading ("Act within 3 days"), and the ones that do
    ("Long-term", ``Tab.sorted``) only where the readings are applied
    (:func:`_sorter_mode`). The environment is read on every call. A defect
    here is "none": the switch is a gate on a derived extra and must never be
    what stops the mail."""
    try:
        if not _switch_covers(FOCUS_SWITCH, user_id):
            return ()
        applied = _sorter_mode(user_id) == SORTER_APPLIED
        return tuple(tab.key for tab in focus_tabs.TABS if applied or not tab.sorted)
    except Exception:  # noqa: BLE001 — see above
        logger.exception("a12: %s could not be read; the focus tabs are off for this fire", FOCUS_SWITCH)
        return ()


def _theme_covers(user_id: str) -> bool:
    """Does :data:`THEME_SWITCH` cover this user? A defect is "no": the
    classic look is what every existing sheet had."""
    try:
        return _switch_covers(THEME_SWITCH, user_id)
    except Exception:  # noqa: BLE001 — a gate on a derived extra: never what stops the mail
        logger.exception("a12: %s could not be read; the classic look is kept for this fire", THEME_SWITCH)
        return False


def _sheet_midnight(user_id: str, doc: dict) -> bool:
    """Are the agent's view tabs written in Midnight on this fire? Yes on a
    sheet that wears it (made new, or restyled), and for a user
    ``INBOX_THEME`` covers (her restyle may land on this very check)."""
    return bool((doc.get("sheet") or {}).get("themed")) or _theme_covers(user_id)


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


class _ReadingsUnread(RuntimeError):
    """The readings are applied for this user and could not be read on this
    build. The tabs are not rebuilt without them: that would throw every
    "later" and "optional" row back onto Act for one fire and take them off
    again on the next."""


def _focus_build(
    user_id: str, doc: dict, work: _Work, tree: "worktree.Worktree", targets: dict[str, int], *,
    partial: bool, spreadsheet_id: str, now: datetime, sorting: "_Sorting | None" = None,
    counts: bool = False,
) -> list[_FocusPlan]:
    """Each focus tab in ``targets``, from the build's open conversations
    (``tree.all_open`` — every one, not just the rows the Worktree tab has
    room for). Pure rules; no model and no read.

    ``sorting`` is the Sorter stage's answer for this build, or ``None``
    when ``INBOX_SORTER`` does not cover the user. Only when it says the
    readings are APPLIED are the tabs given them (and the quiet plans the
    build kept aside); otherwise each tab is built exactly as slice one
    built it, by the very same call, and a tab that exists only by the
    readings ("Long-term") is not built at all.

    **A reading moves a conversation between tabs, never off the only one
    there is.** "Later" takes a request off Act because Long-term shows it.
    When this build writes no Long-term tab — set-up has not made it yet
    (the first hour after the switch), its creation was refused, she deleted
    it, or she has a tab of her own under that title — a "later" reading is
    not applied, and the request stays on Act exactly as slice one shows it.
    "Optional" is on neither tab by design and is applied either way.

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
    updated since …", so rows that have stopped moving do not read as fresh.

    ``counts`` (a user ``INBOX_WORK_TABS`` covers) also stores the
    Dashboard's four counts on each record — ``open``, ``your_move``,
    ``new_24h``, ``overdue`` — the shapes file's definitions, the same as a
    work tab's."""
    plans: list[_FocusPlan] = []
    if not targets:
        return plans
    # A sheet that wears Midnight (made new, or restyled by ``INBOX_THEME``):
    # the tabs are written in it (links, hairlines), and the hash is salted so
    # the first build after it rewrites them. A classic sheet: the very calls,
    # and the very hash, of before.
    midnight = {"midnight": True} if _sheet_midnight(user_id, doc) else {}
    zone = _focus_zone(doc.get("sheet") or {})
    local = now.astimezone(zone)
    reading = partial or not (
        (doc.get("backfill") or {}).get("state") == BACKFILL_DONE or work.backfill_ended
    )
    readings = sorting.readings if sorting is not None and sorting.applied else None
    # The first applied build after a spell without (the switch went on, or
    # back on): a tab that exists only by the readings is written whole even
    # if it would say what it said before — it has stood unwritten since, and
    # its stamp must not go on showing the hour it was last kept.
    last = doc.get("sorter")
    turned_on = sorting is not None and sorting.applied and \
        (last.get("mode") if isinstance(last, dict) else None) != SORTER_APPLIED
    if readings is not None and not any(
        tab is not None and tab.sorted for tab in map(focus_tabs.by_key, targets)
    ):
        readings = {key: when for key, when in readings.items() if when != worktree.READ_LATER}
    for key, sheet_id in targets.items():
        previous = _focus_record(doc, key)
        on_tab = f"{spreadsheet_id}:{sheet_id}"
        same_tab = previous.get("tab") == on_tab
        standing = {"state": focus_tabs.OURS, "sheet_id": sheet_id}
        try:
            tab = focus_tabs.by_key(key)
            if sorting is not None and sorting.applied:
                if readings is None:
                    raise _ReadingsUnread()
                view = tab.view(tree.all_open, local=local, readings=readings, dormant=sorting.dormant)
            elif tab.sorted:
                continue  # the switches changed under this fire: the tab is left exactly as it is
            else:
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
            digest = focus_tabs.content_hash(grid, **midnight)
            built = {
                **previous, **standing, "tab": on_tab, "hash": digest, "rows": len(view.shown),
                "total": view.total, "slipped": view.slipped, "partial": partial,
                "at": _iso(now), "error": None,
                **({"open": view.total, "your_move": view.your_move, "new_24h": view.new_24h,
                    "overdue": view.overdue} if counts else {}),
            }
            written = {**built, "written_at": _iso(now), "stale_noted": False}
            written_at = _parse_iso(previous.get("written_at")) if same_tab else None
            changed = not same_tab or digest != previous.get("hash")
            hourly = (
                written_at is None or previous.get("stale_noted")
                or (now - written_at).total_seconds() >= WORKTREE_REFRESH_SECONDS
                or (turned_on and tab.sorted)
            )
            if changed or hourly:
                # The whole rectangle either way: an hourly write that sent the
                # stamp alone would leave whatever she typed on the tab in place.
                plan.requests = focus_tabs.content_requests(
                    sheet_id, grid, stamp=focus_tabs.stamp_text(local, **midnight), **midnight)
                plan.record, plan.wrote = written, ("rows" if changed else "stamp")
            else:
                plan.record = built
        except Exception as exc:  # noqa: BLE001 — derived data: a defect here must not stop the mail
            if isinstance(exc, _ReadingsUnread):
                logger.warning(
                    "a12: the %s tab for user %s was not rebuilt: the Sorter's readings could not "
                    "be read on this build (logged above); it keeps what it shows and is tried "
                    "again on the next build", key, user_label(user_id),
                )
            else:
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
                        sheet_id, focus_tabs.stale_text(last_written.astimezone(zone), **midnight))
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
    gone: dict[str, dict] | None = None,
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
        if gone and plan.key in gone:
            # Its tab is not there to write to (``_write_views`` re-read the
            # markers): the record takes what the sheet says, so no later
            # build addresses a sheet id that is gone.
            records[plan.key] = {**plan.previous, **gone[plan.key], "at": _iso(now), "error": None}
            logger.info(
                "a12 focus: user=%s %s=%d slipped=%d shown=%d state=%s wrote=none",
                user_label(user_id), plan.key, plan.total, plan.slipped, plan.shown,
                gone[plan.key].get("state"),
            )
            continue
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


# --------------------------------------------------------------------------- #
# The work tabs (S4) — the tabs she confirmed in Agent Hub, made and filled
# --------------------------------------------------------------------------- #

def _work_covers(user_id: str) -> bool:
    """Does :data:`WORK_SWITCH` cover this user? Read on every call; a
    defect here is "no" — a gate on a derived extra never stops the mail."""
    try:
        return _switch_covers(WORK_SWITCH, user_id)
    except Exception:  # noqa: BLE001 — see above
        logger.exception("a12: %s could not be read; the work tabs are off for this fire", WORK_SWITCH)
        return False


def _work_safely(what: str, user_id: str, default, call, *args, **kwargs):
    """:func:`_focus_safely` for the work tabs: whatever a step of theirs
    raises (but a lost lease, which is the fire's to hear) is logged with
    its trace and answered with ``default``."""
    try:
        return call(*args, **kwargs)
    except LeaseLost:
        raise
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: %s failed with an internal error for user %s; the work tabs are left alone and "
            "this fire goes on", what, user_label(user_id),
        )
        return default


def _work_items(user_id: str, doc: dict) -> list["work_views.Item"]:
    """Her work tabs (``tabs.items``), or none when the switch does not cover
    her — in which case nothing else of the document is read."""
    return work_views.items_of(doc) if _work_covers(user_id) else []


def _work_on_sheet(record: dict, spreadsheet_id: str) -> bool:
    """Is this record about a tab of THIS spreadsheet? Sheet ids are per
    spreadsheet: a record kept from another sheet she set must never address
    a tab of this one."""
    sheet_id = record.get("sheet_id")
    return isinstance(sheet_id, int) and not isinstance(sheet_id, bool) \
        and record.get("tab") == f"{spreadsheet_id}:{sheet_id}"


def _work_renamed(item: "work_views.Item", record: dict) -> bool:
    """Her name for the tab in the panel is not the title the agent last
    wrote (``work_tabs[id].title``): she renamed it in the panel, so the tab
    the agent owns takes the new name. (A rename she makes in Sheets is
    adopted as her panel name, so it never reads as one here.)"""
    title = record.get("title")
    return isinstance(title, str) and bool(title) and not focus_tabs.same_title(item.title, title) \
        and record.get("state") in (work_views.OURS, work_views.FILLING, work_views.CLAIMED)


def _work_rename_held(item: "work_views.Item", record: dict, *, now: datetime) -> bool:
    """Is the panel's rename one that was just tried under this very name
    and not made (another tab has the name, or Sheets refused it)? Then a
    fire does not try it again — one read, one transaction and one save
    every fire, without end, on the shared Sheets quota — until her panel
    name changes or :data:`WORK_STEP_RETRY_SECONDS` pass; the hourly check
    tries every tab anyway. Kept on the record's own ``rename_tried`` /
    ``rename_at``, which a build carries over untouched."""
    tried = record.get("rename_tried")
    at = _parse_iso(record.get("rename_at"))
    return isinstance(tried, str) and bool(tried) and focus_tabs.same_title(item.title, tried) \
        and at is not None and abs((now - at).total_seconds()) < WORK_STEP_RETRY_SECONDS


def _work_kept_error(previous: dict):
    """The record's ``error`` a build carries over: set-up's word about the
    tab's NAME (a rename not made, a Sheets name the panel would refuse)
    stands until set-up says otherwise; anything else a landed build
    clears."""
    if previous.get("rename_tried") or previous.get("name_kept"):
        return previous.get("error")
    return None


def _work_needs_step(item: "work_views.Item", record: dict, *, spreadsheet_id: str, now: datetime) -> bool:
    """Does this tab need set-up on this fire, before the hourly check? She
    asked for it (``being_made`` — new, turned on again, or brought back),
    renamed it in the panel (unless that name was just refused:
    :func:`_work_rename_held`), or it is wanted and is not on this sheet
    (she set another one). A making that was refused, or a title she holds,
    waits :data:`WORK_STEP_RETRY_SECONDS` — the hourly check retries it
    anyway."""
    if _work_renamed(item, record) and not _work_rename_held(item, record, now=now):
        return True
    at = _parse_iso(record.get("at"))
    held = record.get("state") in (work_views.CLAIMED, work_views.FAILED) and at is not None \
        and abs((now - at).total_seconds()) < WORK_STEP_RETRY_SECONDS
    if item.state == work_views.BEING_MADE:
        return not held
    if item.state in work_views.LIVE:
        return not _work_on_sheet(record, spreadsheet_id) and not held
    return False


def _work_wanted_for(
    items: list["work_views.Item"], doc: dict, *, spreadsheet_id: str, now: datetime, every: bool,
) -> tuple[WorkWanted, ...]:
    """What set-up is asked about: every tab (the hourly check, which also
    adopts her renames and notices a deleted tab), or only those that need a
    step now (a fire's own step)."""
    out: list[WorkWanted] = []
    for item in items:
        record = work_views.record_of(doc, item.id)
        if every or _work_needs_step(item, record, spreadsheet_id=spreadsheet_id, now=now):
            recorded = record.get("title") if record.get("state") in (
                work_views.OURS, work_views.FILLING, work_views.OFF) and _work_on_sheet(record, spreadsheet_id) else ""
            out.append(WorkWanted(item.id, item.title, item.state, recorded=str(recorded or "")))
    return tuple(out)


def _work_record(item: "work_views.Item", previous: dict, *, now: datetime) -> dict:
    """A ``work_tabs`` record with every key of the shapes file, from the one
    stored. ``tab`` and ``hash`` are this module's own: which tab of which
    sheet was last filled, and what it says. ``title`` is the title the
    agent last wrote or saw on the sheet — what a rename is told apart by."""
    base = {
        "sheet_id": None, "title": item.title, "state": item.state or work_views.BEING_MADE,
        "rows": 0, "open": 0, "your_move": 0, "new_24h": 0, "overdue": 0, "at": _iso(now),
        "written_at": None, "error": None, "tab": None, "hash": None,
    }
    return {**base, **previous, "at": _iso(now)}


def _work_write_items(user_id: str, changes: dict, now: datetime) -> dict | None:
    """Her panel's ``tabs.items[]`` moved by ``changes`` (``{tab id:
    work_views.ItemChange}``) in ONE transaction on the stored document
    (``firestore_repo.change_inbox_connection``): only the named fields of
    the named items, never an ``off`` one, never her list's ``version`` or
    answers, and a state only while the item still holds the one this fire
    read. Returns the document after, ``None`` when the write failed —
    logged; the panel's word catches up at the next step or check."""
    try:
        return firestore_repo.change_inbox_connection(
            user_id, lambda stored: work_views.items_patch(stored, changes, now=now))
    except Exception:  # noqa: BLE001 — bookkeeping on a derived extra
        logger.exception("a12: the work tabs' entries could not be updated for user %s", user_label(user_id))
        return None


def _work_apply(
    user_id: str, doc: dict, results, items: list["work_views.Item"], *, spreadsheet_id: str, now: datetime,
) -> dict[str, dict]:
    """What set-up found or did about the work tabs, as the patch for
    ``work_tabs`` — and her panel's entries moved to match
    (:func:`_work_write_items`): ``sheet_id``, and the state with
    ``state_at`` (``filling`` once made, ``claimed``, ``failed``,
    ``deleted``).

    A tab made, made again, brought back or turned on again is ``filling``
    until a build lands in it (then ``ours``) and is written whole. A tab
    the agent owns keeps its state; a rename she made in Sheets becomes her
    name for it in the panel — and the record's ``title`` only once the
    panel's entry says so, or the next look would read her old name as a
    rename asked in the panel and put it back. A Sheets name the panel
    would refuse (S5's rules: :func:`work_views.sheet_name_problem`) is
    never copied: the panel keeps her name, the tab keeps hers, the record
    says why (``name_kept``). A panel rename that was not made is noted
    (``rename_tried``) so the next fires do not retry it. An ``off`` tab is
    written nowhere: not on her list, not in her sheet."""
    by_id = {item.id: item for item in items}
    patch: dict[str, dict] = {}
    changes: dict[str, work_views.ItemChange] = {}
    adopted: dict[str, tuple[str, str]] = {}
    for result in results:
        item = by_id.get(result.id)
        if item is None:
            continue
        previous = work_views.record_of(doc, item.id)
        record = _work_record(item, previous, now=now)
        off = item.state == work_views.OFF
        if result.state == work_views.OURS:
            on_tab = f"{spreadsheet_id}:{result.sheet_id}"
            moved = result.created or previous.get("tab") != on_tab
            record.update(sheet_id=result.sheet_id, tab=on_tab, error=result.error or None)
            if not off:
                record["title"] = result.title or item.title
            if moved:
                record.update(written_at=None, rows=0, open=0, your_move=0, new_24h=0, overdue=0, hash=None)
            fresh = moved or item.state not in (work_views.FILLING, work_views.OURS) \
                or previous.get("state") not in (work_views.FILLING, work_views.OURS)
            not_made = result.error in (WORK_RENAME_TAKEN, WORK_RENAME_FAILED)
            record.update(rename_tried=item.title if not_made else None,
                          rename_at=_iso(now) if not_made else None, name_kept=None)
            adopt = result.adopted and not off
            if adopt:
                problem = work_views.sheet_name_problem(result.title, item, items)
                if problem is not None:
                    adopt = False
                    record.update(title=str(previous.get("title") or item.title), name_kept=result.title,
                                  error=WORK_SHEET_NAME_KEPT.format(title=result.title, why=problem[1],
                                                                    name=item.title))
            if not off:
                if fresh:
                    record.update(state=work_views.FILLING, hash=None)
                if adopt:
                    adopted[item.id] = (str(previous.get("title") or item.title), result.title)
                changes[item.id] = work_views.ItemChange(
                    state=work_views.FILLING if fresh else None, expect=item.state, sheet_id=result.sheet_id,
                    name=result.title if adopt else None, expect_name=item.name,
                )
        elif result.state in (work_views.DELETED, work_views.CLAIMED, work_views.FAILED):
            record.update(
                state=result.state, sheet_id=None, tab=None, hash=None,
                error=WORK_CREATE_FAILED if result.state == work_views.FAILED else None,
                rename_tried=None, rename_at=None, name_kept=None,
            )
            if result.state != work_views.DELETED:
                record["title"] = item.title  # tried under this name: a new one is a reason to try again
            if not off:
                changes[item.id] = work_views.ItemChange(state=result.state, expect=item.state, sheet_id=None)
        else:
            continue  # off, or deleted, with nothing of it on the sheet: nothing to record
        patch[item.id] = record
    if changes:
        after = _work_write_items(user_id, changes, now)
        names = {entry.id: entry.name for entry in work_views.items_of(after or {})}
        for tab_id, (before, taken) in adopted.items():
            if names.get(tab_id) != taken:
                patch[tab_id]["title"] = before
    return patch


def _work_step(
    user_id: str, doc: dict, *, spreadsheet_id: str, sheets, lease: "_Lease", now: datetime,
) -> dict:
    """The fire's own work-tab step, after the mail is written and before the
    build: for a tab she asked for (or renamed) since the last check, ONE
    metadata read and whatever making or renaming it needs — so a tab she
    confirmed is made and filled by the next fire, not the next hourly
    check. Returns the document the rest of the fire builds from; the one it
    was given whenever there was nothing to do — every fire of a user the
    switch does not cover."""
    items = _work_items(user_id, doc)
    if not items:
        return doc
    wanted = _work_wanted_for(items, doc, spreadsheet_id=spreadsheet_id, now=now, every=False)
    if not wanted:
        return doc
    try:
        lease.cover(RETRIED_COVER_SECONDS)
        results = sheet_writer.work_step(spreadsheet_id, wanted=wanted, svc=sheets)
    except LeaseLost:
        logger.warning("a12: the work tabs of user %s were not made: the fire's lease was taken over",
                       user_label(user_id))
        return doc
    except SheetsUnavailable as exc:
        logger.warning("a12: the work tabs of user %s were not looked at (%s); tried again next fire",
                       user_label(user_id), _panel_reason(exc))
        return doc
    patch = _work_apply(user_id, doc, results, items, spreadsheet_id=spreadsheet_id, now=now)
    logger.info(
        "a12 work: user=%s step asked=%d made=%d renamed=%d claimed=%d failed=%d deleted=%d",
        user_label(user_id), len(wanted), sum(r.created for r in results), sum(r.renamed for r in results),
        *(sum(r.state == state for r in results) for state in (work_views.CLAIMED, work_views.FAILED, work_views.DELETED)),
    )
    if not patch:
        return doc
    fresh = firestore_repo.save_inbox_connection(user_id, {"work_tabs": patch}) or {}
    return {**doc, "work_tabs": fresh.get("work_tabs") or patch, "tabs": fresh.get("tabs", doc.get("tabs"))}


def _work_targets(user_id: str, doc: dict) -> dict[str, int]:
    """``{tab id: sheet id}`` of the work tabs a build of this fire writes:
    the switch covers her, the sheet's check is ``ok``, and the agent made
    the tab on THIS sheet — every one she keeps (``being_made`` / ``filling``
    / ``ours`` in the panel), and every one she turned off whose "Paused"
    stamp is still owed. Nothing else is ever built for or written."""
    sheet = doc.get("sheet") or {}
    if sheet.get("check") != CHECK_OK:
        return {}
    items = _work_items(user_id, doc)
    spreadsheet_id = str(sheet.get("id") or "")
    targets: dict[str, int] = {}
    for item in items:
        record = work_views.record_of(doc, item.id)
        if not _work_on_sheet(record, spreadsheet_id) or record.get("state") not in (work_views.FILLING, work_views.OURS):
            continue
        if item.state in work_views.LIVE or item.state == work_views.OFF:
            targets[item.id] = int(record["sheet_id"])
    return targets


def _work_wanted(user_id: str, doc: dict) -> dict[str, int]:
    """:func:`_work_targets` for the mail's own path: a defect is "none"."""
    return _work_safely("deciding which work tabs to write", user_id, {}, _work_targets, user_id, doc)


def _work_due(doc: dict, targets: dict[str, int], now: datetime) -> bool:
    """Is a work tab owed a build of its own: never filled, its "Paused"
    stamp owed, or last written (or last failed) an hour ago?"""
    off = {item.id for item in work_views.items_of(doc) if item.state == work_views.OFF}
    for tab_id in targets:
        if tab_id in off:
            return True
        record = work_views.record_of(doc, tab_id)
        last = _parse_iso(record.get("at") if record.get("error") else record.get("written_at"))
        if last is None or (now - last).total_seconds() >= WORKTREE_REFRESH_SECONDS:
            return True
    return False


def _work_store_routes(
    user_id: str, doc: dict, routes: dict | None, routed: dict[str, str | None], conversations, *,
    now: datetime,
) -> int:
    """The routing as the routes store's tab group — ``t`` the tab, ``tv``
    :data:`work_views.ROUTING_VERSION`, ``ts`` ``rule`` — for the
    conversations whose routing CHANGED; never one she routed herself
    (``ts`` ``user``; the store refuses it too), and never when the stored
    routes could not be read (what changed cannot be known then). One merge
    write. Returns how many entries were sent."""
    if routes is None:
        logger.warning("a12 work: user=%s routes not stored: the stored ones could not be read",
                       user_label(user_id))
        return 0
    processes = {process.thread_id: process for process in conversations}
    entries: dict[str, dict] = {}
    refused = 0
    for thread_id, tab in routed.items():
        stored = routes.get(thread_id) or {}
        if stored.get("ts") == firestore_repo.ROUTE_BY_USER:
            continue
        before = stored.get("t") if stored.get("ts") else None
        if tab == before and (tab is None or stored.get("tv") == work_views.ROUTING_VERSION):
            continue
        entry = {"t": tab, "tv": work_views.ROUTING_VERSION, "ts": work_views.ROUTED_BY_RULE,
                 "seen": _sorter_seen(processes[thread_id], stored, now)}
        if firestore_repo.inbox_route_problem(thread_id, entry):
            refused += 1
            continue
        entries[thread_id] = entry
    if entries:
        epoch = str((doc.get("gmail") or {}).get("connected_at") or "")
        firestore_repo.save_inbox_routes(user_id, entries, epoch=epoch, now=now)
    logger.info("a12 work: user=%s routes changed=%d refused=%d", user_label(user_id), len(entries), refused)
    return len(entries)


def _work_plan(
    user_id: str, tab_id: str, sheet_id: int, previous: dict, processes: list, *, by_words: bool, title: str,
    local: datetime, zone, reading: bool, partial: bool, spreadsheet_id: str, now: datetime,
    midnight: bool = False,
) -> "_FocusPlan":
    """One work tab's build: written whole when what it says changed, and
    hourly whatever it says; a part never replaces a whole. A defect costs
    this tab this build and — once — turns its stamp into "Not updated
    since …". ``midnight``: the sheet wears Midnight — the focus tabs'
    Midnight writer, and a hash salted so the first build after a restyle
    rewrites the tab."""
    look = {"midnight": True} if midnight else {}
    on_tab = f"{spreadsheet_id}:{sheet_id}"
    same_tab = previous.get("tab") == on_tab
    try:
        built_view = work_views.view(processes, local=local)
        plan = _FocusPlan(tab_id, sheet_id, previous, record={}, total=built_view.total,
                          shown=len(built_view.shown))
        if partial and same_tab and previous.get("hash") and not previous.get("partial"):
            plan.record = {**previous, "at": _iso(now), "error": _work_kept_error(previous)}
            return plan
        grid = work_views.content(built_view, local=local, reading=reading, by_words=by_words, tab=title)
        digest = focus_tabs.content_hash(grid, **look)
        built = {
            **previous, "sheet_id": sheet_id, "tab": on_tab, "hash": digest, "rows": len(built_view.shown),
            **built_view.counts(), "partial": partial, "at": _iso(now), "error": _work_kept_error(previous),
        }
        written_at = _parse_iso(previous.get("written_at")) if same_tab else None
        changed = not same_tab or digest != previous.get("hash")
        hourly = written_at is None or previous.get("stale_noted") \
            or (now - written_at).total_seconds() >= WORKTREE_REFRESH_SECONDS
        if changed or hourly:
            plan.requests = work_views.content_requests(sheet_id, grid, stamp=focus_tabs.stamp_text(local, **look),
                                                        **look)
            plan.record = {**built, "state": work_views.OURS, "written_at": _iso(now), "stale_noted": False}
            plan.wrote = "rows" if changed else "stamp"
        else:
            plan.record = built
        return plan
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception("a12: a work tab of user %s was not built: an internal error; this fire goes on",
                         user_label(user_id))
        plan = _FocusPlan(tab_id, sheet_id, previous, failed=FOCUS_INTERNAL_ERROR,
                          record={**previous, "at": _iso(now), "error": FOCUS_INTERNAL_ERROR})
        last_written = _parse_iso(previous.get("written_at")) if same_tab else None
        if last_written is not None and not previous.get("stale_noted"):
            try:
                plan.requests = focus_tabs.stamp_requests(
                    sheet_id, focus_tabs.stale_text(last_written.astimezone(zone), **look))
                plan.record, plan.wrote = {**plan.record, "stale_noted": True}, "notice"
            except Exception:  # noqa: BLE001 — the notice is a courtesy
                plan.requests, plan.wrote = [], "none"
        return plan


def _work_build(
    user_id: str, doc: dict, work: _Work, tree: "worktree.Worktree", targets: dict[str, int], *,
    sorting: "_Sorting | None", routes: dict | None, partial: bool, spreadsheet_id: str, now: datetime,
) -> list["_FocusPlan"]:
    """Each work tab in ``targets``, from the build's open conversations and
    the quiet ones S2 keeps on a focus tab: routed by code
    (``work_views.route``; a route she chose stands), the changed routes
    stored, each tab's rectangle built. A tab she turned off gets its one
    "Paused" stamp and nothing else. No model and no read."""
    items = {item.id: item for item in work_views.items_of(doc)}
    zone = _focus_zone(doc.get("sheet") or {})
    local = now.astimezone(zone)
    reading = partial or not (
        (doc.get("backfill") or {}).get("state") == BACKFILL_DONE or work.backfill_ended)
    plans: list[_FocusPlan] = []
    live = [tab_id for tab_id in targets if tab_id in items and items[tab_id].state in work_views.LIVE]
    for tab_id, sheet_id in targets.items():
        if tab_id in items and items[tab_id].state == work_views.OFF:
            previous = work_views.record_of(doc, tab_id)
            written = _parse_iso(previous.get("written_at"))
            plans.append(_FocusPlan(
                tab_id, sheet_id, previous, record={**previous, "state": work_views.OFF, "at": _iso(now), "error": None},
                requests=focus_tabs.stamp_requests(
                    sheet_id, work_views.paused_text(written.astimezone(zone) if written else None)),
                wrote="notice",
            ))
    if not live:
        return plans
    readings = sorting.readings if sorting is not None and sorting.applied and sorting.readings is not None else {}
    quiet = [
        process for process in tree.dormant
        if worktree.focus_place(process, local=local, when=readings.get(process.thread_id), dormant=True)
        in (worktree.FOCUS_ACT, worktree.FOCUS_LONG)
    ]
    conversations = [*tree.all_open, *quiet]
    rules = work_views.rules_for([items[tab_id] for tab_id in live])
    routed = work_views.route(conversations, rules, own_domain=profiler.own_domain_of(work.address))
    for thread_id, stored in (routes or {}).items():
        if thread_id in routed and (stored or {}).get("ts") == firestore_repo.ROUTE_BY_USER:
            routed[thread_id] = stored.get("t") if stored.get("t") in live else None
    _work_safely("storing the work tabs' routes", user_id, 0, _work_store_routes,
                 user_id, doc, routes, routed, conversations, now=now)
    members: dict[str, list] = {tab_id: [] for tab_id in live}
    for process in conversations:
        tab = routed.get(process.thread_id)
        if tab in members:
            members[tab].append(process)
    by_words = {rule.tab_id: rule.by_words for rule in rules}
    for tab_id in live:
        plans.append(_work_plan(
            user_id, tab_id, targets[tab_id], work_views.record_of(doc, tab_id), members[tab_id],
            by_words=by_words.get(tab_id, True), title=items[tab_id].title, local=local, zone=zone,
            reading=reading,
            partial=partial, spreadsheet_id=spreadsheet_id, now=now,
            **({"midnight": True} if _sheet_midnight(user_id, doc) else {}),
        ))
    return plans


def _work_unbuilt(work: _Work, doc: dict, targets: dict[str, int], reason: str) -> None:
    """A build that never reached the work tabs: their records say why, and
    what the tabs hold is left exactly as it is."""
    if work.work_tabs is None and targets:
        work.work_tabs = {
            tab_id: {**work_views.record_of(doc, tab_id), "error": reason} for tab_id in targets}


def _work_settle(
    user_id: str, work: _Work, plans: list["_FocusPlan"], *, doc: dict, now: datetime, failed: str = "",
    gone: dict[str, dict] | None = None,
) -> None:
    """The work tabs' records once it is known what landed — and one log
    line a tab, codes and counts only. Her panel's entry follows: a tab whose
    build landed is ``ours`` with its ``open`` / ``your_move`` (written when
    they changed); one found gone (she deleted it) is ``deleted``."""
    if not plans:
        return
    items = {item.id: item for item in work_views.items_of(doc)}
    records: dict[str, dict] = {}
    for plan in plans:
        item = items.get(plan.key)
        if gone and plan.key in gone:
            records[plan.key] = {**plan.previous, **gone[plan.key], "at": _iso(now), "error": None}
            state = gone[plan.key].get("state")
            if item is not None and item.state in work_views.LIVE and state != work_views.OURS:
                work.tab_items[plan.key] = work_views.ItemChange(state=state, expect=item.state, sheet_id=None)
            logger.info("a12 work: user=%s tab=%s open=%d shown=%d state=%s wrote=none",
                        user_label(user_id), plan.key, plan.total, plan.shown, state)
            continue
        landed = not (failed and plan.requests)
        if landed:
            records[plan.key] = plan.record
            record = plan.record
            if item is not None and item.state in work_views.LIVE and record.get("state") == work_views.OURS:
                counts = (_count(record.get("open")), _count(record.get("your_move")))
                promote = item.state in (work_views.BEING_MADE, work_views.FILLING)
                if promote or counts != (item.open, item.your_move):
                    work.tab_items[plan.key] = work_views.ItemChange(
                        state=work_views.OURS if promote else None, expect=item.state,
                        open=counts[0], your_move=counts[1])
        else:
            records[plan.key] = {**plan.previous, "at": _iso(now), "error": failed}
        record = records[plan.key]
        logger.info(
            "a12 work: user=%s tab=%s open=%d your_move=%d new_24h=%d overdue=%d shown=%d state=%s wrote=%s",
            user_label(user_id), plan.key, int(record.get("open") or 0), int(record.get("your_move") or 0),
            int(record.get("new_24h") or 0), int(record.get("overdue") or 0), plan.shown,
            record.get("state"), plan.wrote if landed else "none",
        )
    work.work_tabs = {**(work.work_tabs or {}), **records}


# --------------------------------------------------------------------------- #
# The Sorter stage (S2) — undated requests read as now / later / optional
# --------------------------------------------------------------------------- #

def _derived_cooling(doc: dict, now: datetime) -> datetime | None:
    """When this user's derived-calls cool-off ends, while it is running;
    ``None`` when there is none or it is over. Read with defaults: a
    document from before it has no ``derived_calls``."""
    record = doc.get("derived_calls")
    until = _parse_iso(record.get("cooloff_until")) if isinstance(record, dict) else None
    return until if until is not None and now < until else None


def _account_refused(result) -> bool:
    """Did a derived call end with the provider refusing the ACCOUNT? The
    modules say so with ``cooloff`` (``sorter.Sorted`` / ``Unavailable``,
    ``daily_plan.Unavailable``); the code is read as well, so a result
    without the flag is never taken for something milder."""
    if getattr(result, "cooloff", False):
        return True
    refused = sorter.UNAVAILABLE_ACCOUNT_REFUSED
    return getattr(result, "code", None) == refused or getattr(result, "reask_failed", None) == refused


def _start_derived_cooloff(user_id: str, work: _Work, now: datetime, *, by: str) -> None:
    """The provider refused the account on a DERIVED call (``by``: ``sorter``,
    ``plan`` or ``profile``): no further derived call for this user on this fire
    (``work.derived``) or for :data:`DERIVED_COOLOFF_SECONDS` after it. The
    global model breaker is not touched and ``work.model_refused`` is not
    set: other users' fires, and this user's mail, go on.

    Written at once, on its own, as well as with the fire's record: a fire
    that stops between here and its persist (a lost lease) must not leave the
    next one free to ask again. A failure of that write is logged; the
    fire's own persist carries the same record."""
    until = now + timedelta(seconds=DERIVED_COOLOFF_SECONDS)
    work.derived = {"cooloff_until": _iso(until), "since": _iso(now), "by": by}
    logger.warning(
        "a12 derived calls for user %s are cooling off for %d min (until %s): the provider refused "
        "the account on a %s call. Mail triage and the model breaker are not affected.",
        user_label(user_id), int(DERIVED_COOLOFF_SECONDS // 60), _iso(until), by,
    )
    try:
        firestore_repo.save_inbox_connection(user_id, {"derived_calls": work.derived})
    except Exception:  # noqa: BLE001 — bookkeeping; the fire's persist writes it again
        logger.exception(
            "a12: the derived-calls cool-off for user %s could not be recorded at once",
            user_label(user_id))


@dataclass
class _Sorting:
    """What the Sorter stage hands the focus tabs for one build."""

    #: ``INBOX_SORTER_APPLY`` covers the user: the tabs use ``readings``.
    applied: bool
    #: ``{thread id: "now" | "later" | "optional"}`` for the UNDATED
    #: conversations that hold a reading of the facts they have now
    #: (``sorter.effective_when``). A dated conversation is never in it.
    #: ``None`` when the stored readings could not be read on this build.
    readings: dict[str, str] | None
    #: The build's quiet plans (``Worktree.dormant``), for the tabs only.
    dormant: list = field(default_factory=list)


def _sorter_routes(user_id: str, doc: dict, now: datetime) -> dict | None:
    """Every stored route of THIS user, in one round trip (32 reads by id),
    for this connection's epoch — or ``None`` when they could not be read,
    which is logged here and is never the fire's failure."""
    try:
        epoch = str((doc.get("gmail") or {}).get("connected_at") or "")
        return firestore_repo.get_inbox_routes(user_id, epoch=epoch, now=now)
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: the Sorter's stored readings for user %s could not be read; this fire goes on",
            user_label(user_id),
        )
        return None


def _sortable(process: "worktree.Process", *, local: datetime) -> bool:
    """Is this a conversation a reading can say anything about?

    * something is still asked, and the next move is hers;
    * it has NO usable due date (``worktree.focus_due``): a dated
      conversation is decided by its date alone and is never sent to the
      Sorter or looked up in its readings;
    * ONE address is asking (``worktree.many_askers``): when several people
      have a request open in the thread, no single reading may speak for it —
      a participant's "optional survey" or "no rush on mine" would otherwise
      re-time someone else's request. It is placed by the rules;
    * its newest email is one triage READ (``Process.latest_unread``): a
      reading of the older request says nothing about an email nobody — no
      model included — has read. It shows as slice one shows it until
      triage reads that row, which changes the fingerprint and re-sorts it."""
    return bool(
        worktree.open_action(process) and process.status in worktree.YOUR_MOVE_STATUSES
        and worktree.focus_due(process, local=local) is None
        and not worktree.many_askers(process) and not process.latest_unread
    )


def _sorter_conversation(process: "worktree.Process", *, local: datetime) -> "sorter.Conversation":
    """One conversation as the Sorter is shown it, from facts the build
    already holds and nothing else — so the same rows always give the same
    fingerprint. The requester's own summary and name (the row that holds
    the open action) are kept apart from the newest row's, and WHO the
    requester is goes by address: the two rows' bare addresses, and whether
    the requester sent the thread's first row. The addresses are never sent
    to the model; they are in the fingerprint."""
    return sorter.Conversation.make(
        key=process.thread_id, title=process.title, next_action=worktree.open_action(process),
        latest_summary=process.latest_summary,
        your_move=process.status in worktree.YOUR_MOVE_STATUSES,
        waiting_days=worktree.days_waited(process, local=local), other_side=process.latest_from,
        kind=process.type_label, requester=process.focus_asked_by,
        request_summary=process.focus_ask_summary,
        requester_address=process.focus_asked_by_address, latest_address=process.latest_from_address,
        requester_started=process.focus_asker_started,
    )


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _sorter_attempts(stored: dict | None, conversation: "sorter.Conversation") -> int | None:
    """How many attempts are already charged to this conversation FOR THE
    FACTS IT HAS NOW: the stored ``n`` of a "not sorted yet" note with this
    fingerprint — 0 for one the quiet-share bound deferred. ``None`` when
    there is no such note; a note about older facts counts for nothing."""
    if not stored or stored.get("w") in sorter.WHENS or stored.get("h") != conversation.fingerprint:
        return None
    return _count(stored.get("n"))


def _sorter_reasks(stored: dict | None, conversation: "sorter.Conversation") -> int | None:
    """The same count for a conversation whose reading STANDS (its
    fingerprint is the conversation's own): the stored
    ``sorter.REASK_FIELD`` beside the reading — how many re-asks of it were
    charged, 0 for one that was only deferred. ``None`` when no reading
    stands, or none of its re-asks has ever been noted."""
    if sorter.effective_when(stored, conversation) is None:
        return None
    return _count((stored or {}).get(sorter.REASK_FIELD))


def _sorter_seen(process: "worktree.Process", stored: dict | None, now: datetime) -> str:
    """``seen`` for a route entry: when the conversation's newest message
    came — never later than this fire. With no readable time for it (a Date
    cell she reformatted) it is the fire's own time: the conversation is
    open now, and that keeps the entry for the store's window from the last
    time it was read. And never OLDER than the ``seen`` already stored: the
    store refuses a write it takes for an older view of the conversation,
    and a refused note would be asked again, uncharged, on every fire."""
    latest = process.latest_at
    seen = min(latest, now) if latest is not None else now
    prior = _parse_iso((stored or {}).get("seen"))
    if prior is not None and prior > seen:
        seen = prior
    return seen.astimezone(timezone.utc).isoformat(timespec="seconds")


def _sorter_numbers(
    tree: "worktree.Worktree", readings: dict[str, str], candidates: list[str], *, local: datetime,
) -> dict[str, int]:
    """What the readings would do to the tabs — counts only: ``act`` and
    ``long`` as the tabs would stand with them, ``optional`` and ``unsorted``
    among the open undated requests, and ``would_leave_act``: how many
    conversations slice one's Act tab holds that would not be on it."""
    before = {
        process.thread_id for process in tree.all_open
        if worktree.focus_of(process, local=local) == worktree.FOCUS_ACT
    }
    act: set[str] = set()
    long = 0
    for dormant, processes in ((False, tree.all_open), (True, tree.dormant)):
        for process in processes:
            place = worktree.focus_place(
                process, local=local, when=readings.get(process.thread_id), dormant=dormant)
            if place == worktree.FOCUS_ACT:
                act.add(process.thread_id)
            elif place == worktree.FOCUS_LONG:
                long += 1
    return {
        "act": len(act), "long": long,
        "optional": sum(1 for key in candidates if readings.get(key) == sorter.WHEN_OPTIONAL),
        "unsorted": sum(1 for key in candidates if key not in readings),
        "would_leave_act": len(before - act),
    }


def _sorter_pass(
    user_id: str, doc: dict, work: _Work, tree: "worktree.Worktree", *, mode: str,
    routes: dict | None, partial: bool, now: datetime, deadline: float,
) -> "_Sorting | None":
    """The Sorter stage of one build, contained: whatever is raised in it is
    logged with its trace and answered as "no readings this time" — the rows
    are already on the sheet and are still recorded, the Worktree is still
    written, and the focus tabs do what :func:`_focus_build` does without
    readings. ``None`` when ``INBOX_SORTER`` does not cover the user: then
    nothing here runs at all."""
    if mode == SORTER_OFF:
        return None
    applied = mode == SORTER_APPLIED
    try:
        return _sort_build(
            user_id, doc, work, tree, mode=mode, routes=routes, partial=partial, now=now,
            deadline=deadline,
        )
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception(
            "a12: the Sorter stage for user %s failed with an internal error; this fire goes on, "
            "the mail is recorded and the stage is tried again on the next build",
            user_label(user_id),
        )
        work.sorter = {"at": _iso(now), "mode": mode, "outcome": SORTER_ERROR}
        return _Sorting(applied=applied, readings=None)


def _sort_build(
    user_id: str, doc: dict, work: _Work, tree: "worktree.Worktree", *, mode: str,
    routes: dict | None, partial: bool, now: datetime, deadline: float,
) -> _Sorting:
    """Read, ask, store, and say what the readings come to.

    1. **Who.** The open conversations of THIS build that a reading can say
       anything about (:func:`_sortable`), each as a deterministic
       ``sorter.Conversation`` — and the quiet ones (closed for silence
       alone) that hold a stored entry, so the reading that keeps a plan on
       Long-term is found. Everything is this user's: the build is, and the
       routes were read by this user's id.
    2. **Ask** those ``sorter.needs_sort`` names — never a quiet one unless
       the reading it stands on is ``later`` — in the batches
       ``sorter.select_batches`` makes, the ones a previous fire left
       unsorted or deferred each alone, every call bounded by ``until``.
       Not while thread ids or her replies are still being found (whose move
       it is cannot be trusted then), and not while this user's derived
       calls are cooling off (:func:`_derived_cooling`).
    3. **Charge — only what the CONTENT caused.** An attempt is charged for
       an id the model left out, an answer that could not be read, and a
       request the provider refused for what is in it; never for a timeout,
       a 5xx or 429, a refused account, no time left, an open breaker or a
       cool-off — an outage must not use up a conversation's attempts.
       **A reading that stands is never displaced by a failure or a
       deferral:** its charge is the re-ask counter beside it
       (``sorter.REASK_FIELD``), written with the same reading; only a
       conversation with no standing reading gets a "not sorted yet" note
       (``n``). A deferral charges neither and marks the conversation to be
       asked alone. Either count stops the asking at
       ``sorter.MAX_SORT_ATTEMPTS`` for the same facts.
    4. **Stop.** A failure that is not about one batch ends the stage for
       this fire. A refused ACCOUNT also starts this user's derived-calls
       cool-off (:func:`_start_derived_cooloff`): no Sorter and no plan call
       until it is over. It never opens the global model breaker and never
       stops the cron — mail triage alone decides the account's state.
    5. **Store** every entry that passes ``firestore_repo.inbox_route_problem``
       in one merge; a bad one is dropped and counted by its code, because
       one bad entry would void the whole write.
    6. **Report** codes and counts: ``work.sorter`` and one log line.
       ``outcome`` is ``ok``; ``idle`` (nobody to ask); ``waiting`` /
       ``cooling_off`` (nobody asked, and why); ``partial:<code>`` when
       something was read before the stage stopped or a batch failed; and
       ``unavailable:<code>`` only when nothing was."""
    zone = _focus_zone(doc.get("sheet") or {})
    local = now.astimezone(zone)
    record: dict = {"at": _iso(now), "mode": mode, "outcome": SORTER_IDLE, **dict.fromkeys(_SORTER_COUNTS, 0)}
    applied = mode == SORTER_APPLIED

    def done(readings: dict[str, str] | None) -> _Sorting:
        work.sorter = record
        logger.info(
            "a12 sorter: user=%s mode=%s outcome=%s " + " ".join(f"{name}=%d" for name in _SORTER_COUNTS),
            user_label(user_id), mode, record["outcome"], *(record[name] for name in _SORTER_COUNTS),
        )
        return _Sorting(applied=applied, readings=readings, dormant=list(tree.dormant))

    if routes is None:
        record["outcome"] = f"unavailable:{SORTER_ROUTES_UNREAD}"
        return done(None)

    # 1. who
    processes: dict[str, "worktree.Process"] = {}
    conversations: dict[str, "sorter.Conversation"] = {}
    askable: set[str] = set()
    for process in tree.all_open:
        if not _sortable(process, local=local):
            continue
        conversation = _sorter_conversation(process, local=local)
        if getattr(conversation, "unreadable", False):
            continue  # the Sorter's own word for "nothing can be said yet" (decision H)
        processes[process.thread_id], conversations[process.thread_id] = process, conversation
        askable.add(process.thread_id)
    candidates = list(conversations)
    for process in tree.dormant:
        stored = routes.get(process.thread_id)
        if stored is None or process.thread_id in conversations or not _sortable(process, local=local) \
                or worktree.days_waited(process, local=local) > worktree.LATER_KEPT_SILENT_DAYS:
            continue
        conversation = _sorter_conversation(process, local=local)
        when = sorter.effective_when(stored, conversation)
        if when is None or getattr(conversation, "unreadable", False):
            continue
        processes[process.thread_id], conversations[process.thread_id] = process, conversation
        if when == sorter.WHEN_LATER:
            askable.add(process.thread_id)
    record["candidates"] = len(candidates)

    # 2. ask
    asks = [
        conversations[key] for key in conversations
        if key in askable and sorter.needs_sort(routes.get(key), conversations[key], now=now)
        # Belt and braces with ``needs_sort``: a standing reading is re-asked a bounded number of times.
        and (_sorter_reasks(routes.get(key), conversations[key]) or 0) < sorter.MAX_SORT_ATTEMPTS
    ]
    entries: dict[str, dict] = {}
    code = ""

    def seen_of(key: str) -> str:
        return _sorter_seen(processes[key], routes.get(key), now)

    def keep(key: str, reading: "sorter.Reading") -> None:
        entries[key] = {**reading.as_route(), "h": conversations[key].fingerprint, "seen": seen_of(key)}
        record["sorted"] += 1
        record["gated"] += reading.source == sorter.SOURCE_RULE

    def charge(key: str, *, attempt: bool) -> None:
        """No new reading for ``key``: note it, charging an attempt or not —
        beside the reading when one stands, as a "not sorted yet" note when
        none does."""
        stored, conversation = routes.get(key) or {}, conversations[key]
        if sorter.effective_when(stored, conversation) is not None:
            entries[key] = {
                **{name: stored[name] for name in ("w", "r", "wv", "ws", "at") if stored.get(name) is not None},
                sorter.REASK_FIELD: (_sorter_reasks(stored, conversation) or 0) + (1 if attempt else 0),
                "h": conversation.fingerprint, "seen": seen_of(key),
            }
        else:
            entries[key] = {
                "n": (_sorter_attempts(stored, conversation) or 0) + (1 if attempt else 0),
                "ws": sorter.SOURCE_MODEL, "h": conversation.fingerprint, "seen": seen_of(key),
            }

    if asks and partial:
        record["outcome"], record["waiting"], asks = SORTER_WAITING, len(asks), []
    elif asks and (work.derived is not None or _derived_cooling(doc, now) is not None):
        record["outcome"], record["waiting"], asks = SORTER_COOLING, len(asks), []
    if asks:
        alone = {
            conversation.key for conversation in asks
            if _sorter_attempts(routes.get(conversation.key), conversation) is not None
            or _sorter_reasks(routes.get(conversation.key), conversation) is not None
        }
        batches = sorter.select_batches(asks, alone=alone)
        record["asked"] = sum(len(batch) for batch in batches)
        record["waiting"] = len(asks) - record["asked"]
        until = min(deadline, time.monotonic() + SORTER_STAGE_SECONDS)
        for batch in batches:
            try:
                result = sorter.sort(batch, until=until, now=now)
            except Exception:  # noqa: BLE001 — what the earlier batches read is still stored
                logger.exception(
                    "a12: a Sorter call for user %s failed with an internal error; the stage stops "
                    "for this fire and what was read so far is stored", user_label(user_id),
                )
                code = code or SORTER_ERROR
                break
            if isinstance(result, sorter.Sorted):
                failure = result.reask_failed or ""
                record["calls"] += result.calls
                for key, reading in result.readings.items():
                    keep(key, reading)
                for key in result.unsorted:
                    # Left out by the model. Not charged when its one re-ask
                    # was never answered for a reason that is not the content's.
                    charge(key, attempt=not failure or failure in _SORTER_CONTENT)
                    record["left"] += 1
                for key in result.deferred:
                    charge(key, attempt=False)
                    record["deferred"] += 1
            else:
                failure = result.code
                for key, reading in result.forced.items():
                    keep(key, reading)
                if failure in _SORTER_CONTENT:
                    # An unreadable answer is the call and its one re-ask.
                    record["calls"] += 2 if failure == sorter.UNAVAILABLE_BAD_OUTPUT else 1
                    for key in result.asked:
                        charge(key, attempt=True)
                        record["left"] += 1
                elif failure not in _SORTER_NOT_ASKED:
                    record["calls"] += 1
            code = code or failure
            if _account_refused(result):
                # The provider refused the account on a derived call: this
                # user's derived calls cool off. Nobody's mail is paused.
                _start_derived_cooloff(user_id, work, now, by="sorter")
                break
            if failure and failure not in _SORTER_CONTENT:
                break
        if not code:
            record["outcome"] = SORTER_OK
        else:
            record["outcome"] = f"{'partial' if record['sorted'] else 'unavailable'}:{code}"

    # 5. store
    valid: dict[str, dict] = {}
    refused: Counter = Counter()
    for key, entry in entries.items():
        problem = firestore_repo.inbox_route_problem(key, entry)
        if problem:
            refused[problem] += 1
        else:
            valid[key] = entry
    if refused:
        record["dropped"] = sum(refused.values())
        logger.warning(
            "a12 sorter: user=%s dropped %d route entr(ies) the store would refuse: %s",
            user_label(user_id), record["dropped"],
            " ".join(f"{problem}={count}" for problem, count in sorted(refused.items())),
        )
    current = dict(routes)
    if valid:
        try:
            epoch = str((doc.get("gmail") or {}).get("connected_at") or "")
            record["stored"] = int(firestore_repo.save_inbox_routes(user_id, valid, epoch=epoch, now=now) or 0)
            current.update(valid)
        except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
            logger.exception(
                "a12: the Sorter's readings for user %s were not stored; the tabs use what was "
                "stored before and the conversations are asked again on the next build",
                user_label(user_id),
            )
            record["outcome"] = SORTER_ERROR

    # 6. what the readings come to — never for a dated conversation
    readings: dict[str, str] = {}
    for key, conversation in conversations.items():
        when = sorter.effective_when(current.get(key), conversation)
        if when:
            readings[key] = when
    try:
        record.update(_sorter_numbers(tree, readings, candidates, local=local))
    except Exception:  # noqa: BLE001 — a report: a defect in it costs the numbers, not the readings
        logger.exception(
            "a12: the Sorter's numbers for user %s could not be counted", user_label(user_id))
    return done(readings)


def _sorter_status(user_id: str, doc: dict) -> dict:
    """``sorter`` for the panel: the switches' state for the caller, and the
    last build's outcome as a code and counts — every key present for every
    caller. Nothing of a user the switch does not cover."""
    out: dict = {"state": SORTER_OFF, "at": None, "outcome": None, **dict.fromkeys(_SORTER_COUNTS, 0)}
    try:
        out["state"] = _sorter_mode(user_id)
        record = doc.get("sorter") if out["state"] != SORTER_OFF else None
        if isinstance(record, dict):
            out["at"] = record.get("at") or None
            out["outcome"] = str(record.get("outcome") or "") or None
            for name in _SORTER_COUNTS:
                out[name] = int(record.get(name) or 0)
    except Exception:  # noqa: BLE001 — the panel must render whatever a record holds
        logger.exception("a12: the Sorter's status could not be read for user %s", user_label(user_id))
    return out


# --------------------------------------------------------------------------- #
# The Profiler (S3) — in SHADOW: a proposal of work tabs, stored, shown to no one
# --------------------------------------------------------------------------- #

def _profile_covers(user_id: str) -> bool:
    """Does :data:`PROFILE_SWITCH` cover this user? Read from the environment
    on every call. A defect here is "no": the switch is a gate on a derived
    extra and must never be what stops the mail."""
    try:
        return _switch_covers(PROFILE_SWITCH, user_id)
    except Exception:  # noqa: BLE001 — see above
        logger.exception("a12: %s could not be read; the Profiler is off for this fire", PROFILE_SWITCH)
        return False


def _profile_seconds_left(deadline: float) -> float:
    """What is left of this user's share (``deadline`` is its end, on the
    monotonic clock)."""
    return deadline - time.monotonic()


def _profile_trace(what: str, user_id: str, exc: BaseException) -> None:
    """Log a defect in the Profiler's path: the exception's TYPE and where it
    was raised — never its words. A Profiler run handles subject lines, names
    and summaries from third-party mail by the hundred, and an exception's
    message is made of whatever was in hand (a key, a cell, a slice of text),
    so ``logger.exception`` could put mail text in the log. The frames are
    what a fix needs."""
    frames = "".join(traceback.format_tb(exc.__traceback__)).rstrip()
    logger.error(
        "a12: %s for user %s failed with an internal error (%s); nothing else is affected. "
        "Raised at:\n%s", what, user_label(user_id), type(exc).__name__, frames,
    )


def _profile_stored(doc: dict) -> dict:
    """``profile`` of a connection document, read with a default: a document
    from before the Profiler has none, and anything that is not a map is
    "none stored"."""
    record = doc.get("profile")
    return dict(record) if isinstance(record, dict) else {}


def _profile_day(now: datetime) -> str:
    """The day the runs are counted in: UTC's, so it is the same day for the
    fire that counts a run and the fire that reads the count."""
    return now.astimezone(timezone.utc).date().isoformat()


def _profile_runs(record: dict, now: datetime) -> int:
    """Runs already counted today (``profile.runs``); 0 for another day's
    count or one that cannot be read."""
    runs = record.get("runs")
    if not isinstance(runs, dict) or runs.get("day") != _profile_day(now):
        return 0
    return _count(runs.get("count")) or 0


def _profile_wanted(record: dict, now: datetime) -> bool:
    """Is a profile wanted for this record?

    * none stored yet (no ``state``), or one asked for (``requested``);
    * a stored ``not_enough`` older than
      :data:`PROFILE_NOT_ENOUGH_RETRY_SECONDS` — more mail has come in;
    * a failure (``unavailable``): at once when another fire could do better
      (``retry``), after :data:`PROFILE_NO_RETRY_WAIT_SECONDS` when it could
      not — a refused request, a defect of ours — so it fails once a day and
      loudly, not on every fire.

    A ``ready`` proposal stands until one is asked for. A state this code
    does not know (a later slice's) is left alone."""
    state = record.get("state")
    if not state or state == PROFILE_REQUESTED:
        return True
    at = _parse_iso(record.get("at"))
    age = None if at is None else (now - at).total_seconds()
    if state == profiler.STATE_NOT_ENOUGH:
        return age is None or age >= PROFILE_NOT_ENOUGH_RETRY_SECONDS
    if state == profiler.STATE_UNAVAILABLE:
        return record.get("retry") is True or age is None or age >= PROFILE_NO_RETRY_WAIT_SECONDS
    return state == profiler.STATE_READY and record.get("v") != profiler.PROFILE_VERSION  # made under older checks


def _profile_hold(doc: dict, now: datetime) -> str | None:
    """Why no Profiler run is due for a connection as ``doc`` stands — a code
    — or ``None`` when one is. The rules, in order:

    * ``reading``: the 90-day mail read is not done, or thread ids or her
      replies are still being found (:func:`_worktree_backfilling`) — which
      conversation a mail belongs to and whether she answered cannot be
      trusted yet, and both decide what a tab may be;
    * ``not_wanted``: :func:`_profile_wanted`;
    * ``cooling_off``: this user's derived calls are cooling off;
    * ``daily_cap``: :data:`PROFILE_RUNS_PER_DAY` runs already today.

    Pure: the document and the time, nothing else. Whether the fire has the
    time, and whether it built, are the pass's to know."""
    if (doc.get("backfill") or {}).get("state") != BACKFILL_DONE or _worktree_backfilling(doc):
        return PROFILE_HOLD_READING
    record = _profile_stored(doc)
    if not _profile_wanted(record, now):
        return PROFILE_HOLD_NOT_WANTED
    if _derived_cooling(doc, now) is not None:
        return PROFILE_HOLD_COOLING
    if _profile_runs(record, now) >= PROFILE_RUNS_PER_DAY:
        return PROFILE_HOLD_CAP
    return None


def _profile_force_needs(user_id: str) -> float:
    """How much of the share must be left for a build to be forced: the run's
    ninety seconds, the build's margin — and, where the Sorter runs for this
    user, the most its stage can take, because a build sets that stage off
    before the Profiler's turn comes. Without it a forced build on a
    middling share would be read, sorted, and leave no room for the run it
    was read for."""
    sorting = SORTER_STAGE_SECONDS if _sorter_mode(user_id) != SORTER_OFF else 0.0
    return PROFILE_MIN_LEFT_SECONDS + PROFILE_FORCE_MARGIN_SECONDS + sorting


def _profile_forces(user_id: str, doc: dict, work: _Work, *, now: datetime, deadline: float) -> bool:
    """Should this fire build — read the Inbox tab — on the Profiler's
    account? Only when a run is due by the record (:func:`_profile_hold`), a
    build can be made for this user at all (the Worktree is the agent's, or a
    focus tab is written for her), the share has room for the build AND the
    run (:func:`_profile_force_needs`) — and no build forced before is still
    waiting for its run (``profile.build_forced_at``).

    That last rule is the bound: **at most one read of the Inbox tab is ever
    added per run.** A forced build whose run could not be made after all
    (the build ate the share, Sheets failed) is recorded by the pass, and
    from then on the Profiler waits for a fire that builds for its own
    reasons — mail, or the hourly refresh — however many fires that takes.

    Asked between the rows' write and their record, so a defect here is a
    "no", never a failed fire."""
    if not work.profiling:
        return False
    try:
        if _profile_hold(doc, now) is not None or _profile_stored(doc).get("build_forced_at"):
            return False
        standing = str((doc.get("sheet") or {}).get("worktree") or "")
        if standing != WORKTREE_OURS and not (standing and _focus_wanted(user_id, doc)):
            return False
        if _profile_seconds_left(deadline) < _profile_force_needs(user_id):
            return False
    except Exception as exc:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        _profile_trace("deciding whether to build for the Profiler", user_id, exc)
        return False
    work.profile_forced = True
    return True


def _profile_record(previous: dict, result, now: datetime, *, forced: bool) -> dict:
    """What a run's result comes to under ``profile``: ``profiler.to_profile``
    (the same keys for every result, so a merge leaves nothing stale), plus
    the pipeline's two — today's ``runs`` and ``build_forced_at``.

    * **A failed run never erases a proposal.** ``Unavailable`` writes the
      state, its code and reason, and leaves ``items`` and ``dropped`` as they
      stand — as a standing Sorter reading outlives a failed re-ask. A verdict
      (ready, not enough, no clear groups) replaces them.
    * **What counts as a run:** one that asked the model or reached a
      verdict. A pass that could not ask at all (no time, no model, the
      breaker) is recorded with its code and counted as nothing — and leaves
      a forced build still waiting for its run.
    * ``asks`` (the day's "Suggest again" count, :func:`suggest_work_tabs`)
      is the panel's: never named here, so the merge never touches it."""
    record = profiler.to_profile(result, at=now)
    failed = isinstance(result, profiler.Unavailable)
    counted = not failed or bool(result.calls)
    if failed:
        record.pop("items", None)
        record.pop("dropped", None)
    record["runs"] = {"day": _profile_day(now), "count": _profile_runs(previous, now) + (1 if counted else 0)}
    if counted:
        record["build_forced_at"] = None
    else:
        record["build_forced_at"] = _iso(now) if forced else (previous.get("build_forced_at") or None)
    return record


def _profile_outcome(record: dict) -> str:
    """A record as one code for the log: ``ready``, ``not_enough:<reason
    code>`` or ``unavailable:<code>``."""
    state = str(record.get("state") or "")
    detail = record.get("code") if state == profiler.STATE_UNAVAILABLE else record.get("reason_code")
    return f"{state}:{detail}" if detail else state


def _profile_pass(
    user_id: str, doc: dict, work: _Work, *, progress: dict, now: datetime, deadline: float,
) -> None:
    """The Profiler's pass of one fire — after the views and the plan, before
    the persist — for a user ``INBOX_PROFILE`` covers. At most one run.

    **When.** All of: a run is due by the record as this fire leaves it
    (:func:`_profile_hold` on ``progress``); no derived-calls cool-off
    started on this very fire; this fire's build ran, so there is something
    to profile from (``work.profile_inputs`` — nothing is read here); and at
    least :data:`PROFILE_MIN_LEFT_SECONDS` of the user's share is left.

    **Time.** The input is built and every call must END before the share's
    end less :data:`PROFILE_PERSIST_RESERVE_SECONDS`, and within
    :data:`PROFILE_STAGE_SECONDS` of the pass's start; a call that cannot is
    not made (``profile.py``). So the pass can never run past this user's
    share, and never takes more than the stage whatever the share.

    **What it writes.** The result under ``profile`` (:func:`_profile_record`)
    — at once, on its own, and again with the fire's record: an answer that
    was paid for must be on the record even if the persist fails, or the next
    fire would buy it again. A refused account also starts this user's
    derived-calls cool-off, exactly as for the Sorter and the plan; the
    global model breaker is never touched. Nothing else is written anywhere:
    no sheet, no tab, no route.

    **Containment.** A defect in DECIDING is logged and writes nothing — it
    must never replace a proposal with an error. A defect in the run is
    logged and recorded as ``unavailable`` / :data:`PROFILE_INTERNAL_ERROR`,
    not worth retrying today, and counted as a run. Either way the fire goes
    on to record the mail. Logs carry codes and counts only."""
    if not work.profiling:
        return
    forced = work.profile_forced
    try:
        hold = _profile_hold(progress, now)
        if hold is None and work.derived is not None:
            hold = PROFILE_HOLD_COOLING
        if hold is None and work.profile_inputs is None:
            hold = PROFILE_HOLD_NO_BUILD
        if hold is None and _profile_seconds_left(deadline) < PROFILE_MIN_LEFT_SECONDS:
            hold = PROFILE_HOLD_NO_TIME
        previous = _profile_stored(doc)
    except Exception as exc:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        _profile_trace("deciding whether to run the Profiler", user_id, exc)
        return
    if hold is not None:
        if forced:
            # A read was added for a run that was not made: no other is
            # forced until a run has been made (:func:`_profile_forces`).
            work.profile = {"build_forced_at": _iso(now)}
            logger.info(
                "a12 profile: user=%s outcome=waiting:%s tabs=0 runs=%d forced=1",
                user_label(user_id), hold, _profile_runs(previous, now),
            )
        return

    started = time.monotonic()
    result = None
    try:
        until = min(deadline - PROFILE_PERSIST_RESERVE_SECONDS, started + PROFILE_STAGE_SECONDS)
        rows, thread_ids, markers, processes = work.profile_inputs
        data = profiler.build_input(
            rows, connected_address=work.address, thread_ids=thread_ids, sent_markers=markers,
            open_processes=processes, now=now,
        )
        result = profiler.propose(data, until=until, now=now)
        record = _profile_record(previous, result, now, forced=forced)
    except Exception as exc:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        _profile_trace("the Profiler pass", user_id, exc)
        # Made here, of constants: the defect may be in the very code that
        # makes a record. It names no ``items``, so a proposal stands.
        record = {
            "state": profiler.STATE_UNAVAILABLE, "at": _iso(now), "code": PROFILE_INTERNAL_ERROR,
            "reason_code": profiler.REASON_ERROR, "reason": PROFILE_INTERNAL_REASON, "retry": False,
            "seen": None, "build_forced_at": None,
            "runs": {"day": _profile_day(now), "count": _profile_runs(previous, now) + 1},
        }
    work.profile = record
    if result is not None and _account_refused(result):
        # Decision A: a refused account on the Profiler's call cools this
        # user's derived calls off. It never opens the model breaker and
        # never stops the cron for the users after this one.
        _start_derived_cooloff(user_id, work, now, by="profile")
    try:
        firestore_repo.save_inbox_connection(user_id, {"profile": record})
    except Exception as exc:  # noqa: BLE001 — bookkeeping; the fire's persist writes it again
        _profile_trace("recording the Profiler's result at once", user_id, exc)
    items = record.get("items")
    logger.info(
        "a12 profile: user=%s outcome=%s tabs=%d runs=%d forced=%d seconds=%.1f",
        user_label(user_id), _profile_outcome(record), len(items) if isinstance(items, list) else 0,
        record["runs"]["count"], int(forced), time.monotonic() - started,
    )


def _suggests_left(record: dict, now: datetime) -> int:
    """Fresh proposals she may still ask for today (``profile.asks``, counted
    per UTC day by :func:`suggest_work_tabs`)."""
    asks = record.get("asks")
    used = (_count(asks.get("count")) or 0) if isinstance(asks, dict) and asks.get("day") == _profile_day(now) else 0
    return max(0, work_tabs.SUGGESTS_PER_DAY - used)


#: The longest ``profile.reason`` the panel is told.
PROFILE_REASON_CHARS = 200


def _profile_status(user_id: str, doc: dict, *, now: datetime | None = None) -> dict:
    """``profile`` for the panel, as the S5 API contract fixes it
    (``s5-api-contract.md``): ``{state, reason_code, reason, seen, need, at,
    tabs, suggest_left}``, every key present for every caller, and nothing of
    a user the switch does not cover.

    ``state``: ``off`` (not on for the caller — also for a stored state this
    code does not know: say nothing) · ``waiting`` (nothing to show yet and
    her mail is still being read) · ``requested`` (a run is due; also after
    every connect, once the read is done) · ``ready`` · ``not_enough`` ·
    ``unavailable``. ``seen`` is ``{conversations, days, span_days}`` (the
    last null for a record from before it) and ``need`` the two minimums.
    ``reason`` is the stored sentence, only beside ``unavailable`` — always
    ours (``profile.py`` builds it of constants and a status code), cleaned
    and capped all the same. ``suggest_left``: "Suggest again" asks left
    today. ``tabs`` are the stored proposal reduced to ``key``, ``name``,
    ``about`` and ``conversations``, and only while it is ``ready``. The
    example subjects (third-party subject lines) and the routing signals stay
    in the store: examples are served by their own endpoint."""
    now = now or _utcnow()
    out: dict = {"state": PROFILE_OFF, "reason_code": None, "reason": None, "seen": None, "need": None,
                 "at": None, "tabs": [], "suggest_left": None}
    try:
        if not _profile_covers(user_id):
            return out
        record = _profile_stored(doc)
        state = str(record.get("state") or "")
        known = ("", PROFILE_REQUESTED, profiler.STATE_READY, profiler.STATE_NOT_ENOUGH, profiler.STATE_UNAVAILABLE)
        if state not in known:
            return out  # a later slice's state: this code says nothing about it
        out["need"] = {"conversations": profiler.MIN_CONVERSATIONS, "days": profiler.MIN_ACTIVE_DAYS}
        out["suggest_left"] = _suggests_left(record, now)
        if state == profiler.STATE_READY and record.get("v") != profiler.PROFILE_VERSION:
            # A proposal made by an older Profiler (before the 2026-12-08
            # hardening) is never shown: it is re-made on her next fire
            # (``_profile_wanted``), so the card says the agent is working on it.
            state = PROFILE_REQUESTED
        if state in ("", PROFILE_REQUESTED):
            reading = (doc.get("backfill") or {}).get("state") != BACKFILL_DONE or _worktree_backfilling(doc)
            out["state"] = PROFILE_WAITING if reading else PROFILE_REQUESTED
            return out
        out["state"] = state
        out["reason_code"] = str(record.get("reason_code") or "") or None
        if state == profiler.STATE_UNAVAILABLE and isinstance(record.get("reason"), str):
            out["reason"] = sorter._clean(record["reason"], PROFILE_REASON_CHARS) or None
        at = record.get("at")
        out["at"] = at if isinstance(at, str) and at else None
        seen, need = record.get("seen"), record.get("need")
        if isinstance(seen, dict):
            out["seen"] = {name: _count(seen.get(name)) or 0 for name in ("conversations", "days")}
            out["seen"]["span_days"] = _count(seen.get("span_days"))
        if isinstance(need, dict) and all(_count(need.get(name)) for name in ("conversations", "days")):
            out["need"] = {name: need[name] for name in ("conversations", "days")}
        items = record.get("items")
        if state == profiler.STATE_READY and isinstance(items, list):
            out["tabs"] = [
                {"key": str(item.get("key") or ""), "name": str(item.get("name") or ""),
                 "about": str(item.get("about") or ""), "conversations": _count(item.get("conversations")) or 0}
                for item in items if isinstance(item, dict) and item.get("key") and item.get("name")
            ]
    except Exception as exc:  # noqa: BLE001 — the panel must render whatever a record holds
        _profile_trace("reading the Profiler's status", user_id, exc)
    return out


# --------------------------------------------------------------------------- #
# The work tabs (S5) — her answer to the proposal, from the panel's "Work tabs"
# card. Behind INBOX_PROFILE. Every call reads and writes the caller's own
# document only, through one store transaction; none touches the sheet: a tab
# left ``being_made`` is the next slice's (S4) to make and fill.
# --------------------------------------------------------------------------- #

def _require_work_tabs(user_id: str) -> None:
    if not _profile_covers(user_id):
        raise work_tabs.WorkTabsOff()


def _fixed_titles(user_id: str, doc: dict) -> list[str]:
    """The fixed tabs that exist, or will, for her: the ones
    ``INBOX_FOCUS_TABS`` (and for "Long-term" the Sorter's switches) give her,
    less one she deleted and one whose title a tab of hers already holds."""
    keys = _focus_keys(user_id)
    return [
        tab.title for tab in focus_tabs.TABS
        if tab.key in keys and _focus_record(doc, tab.key).get("state") not in (focus_tabs.DELETED, focus_tabs.CLAIMED)
    ]


def _tabs_block(user_id: str, doc: dict | None) -> dict:
    doc = doc or {}
    return work_tabs.block(work_tabs.stored(doc), fixed=_fixed_titles(user_id, doc))


def _tabs_status(user_id: str, doc: dict) -> dict | None:
    """``tabs`` for the panel, or ``None`` — the key is then left out and the
    card is not drawn: for a caller ``INBOX_PROFILE`` does not cover, and on a
    defect while reading (an empty list would read as "no tabs yet" and
    invite her to make them again)."""
    try:
        if not _profile_covers(user_id):
            return None
        return _tabs_block(user_id, doc)
    except Exception as exc:  # noqa: BLE001 — the panel must render whatever a record holds
        _profile_trace("reading the work tabs' status", user_id, exc)
        return None


def _tabs_log(user_id: str, outcome: str, record: dict | None = None) -> None:
    """One line per change: codes and counts, never a name."""
    items = (record or {}).get("items") or []
    off = sum(1 for item in items if item.get("state") in (work_tabs.OFF, work_tabs.DELETED))
    logger.info(
        "a12 tabs: user=%s outcome=%s tabs=%d off=%d version=%s", user_label(user_id), outcome,
        len(items) - off, off, (record or {}).get("version", "-"),
    )


def save_work_tabs(
    user_id: str, items: list[dict], *, version: int | None, now: datetime | None = None,
) -> dict:
    """``PUT /api/inbox/tabs``: the whole list she wants, ``[{key, name,
    about, id}]`` — ``id`` for a tab she already has, ``key`` for a
    suggestion she kept, neither for a tab of her own. Applied by
    :func:`work_tabs.merged` inside one transaction on her document, against
    what is stored at commit time. Returns the tabs block.

    Refused, nothing written: ``ValueError`` (400) without a ``version``, for
    a suggestion or a tab named twice, or with no connection document;
    :class:`work_tabs.WorkTabsStale` (409); :class:`work_tabs.WorkTabsRejected`
    (422); :class:`work_tabs.WorkTabsOff` (404)."""
    _require_work_tabs(user_id)
    if version is None:
        raise ValueError(work_tabs.MSG_NO_VERSION)
    rows = work_tabs.asked_rows(items)
    when = now or _utcnow()

    def change(doc: dict | None) -> dict:
        if doc is None:
            raise ValueError(work_tabs.MSG_NOT_CONNECTED)
        return {"tabs": work_tabs.merged(
            work_tabs.stored(doc), rows, version=version, offered=work_tabs.proposal(_profile_stored(doc)),
            titles=work_tabs.sheet_titles(doc), now=when,
        )}

    doc = firestore_repo.change_inbox_connection(user_id, change)
    _tabs_log(user_id, "saved", work_tabs.stored(doc))
    return _tabs_block(user_id, doc)


def suggest_work_tabs(user_id: str, *, now: datetime | None = None) -> dict:
    """``POST /api/inbox/tabs/suggest``: ask the Profiler for a fresh
    proposal — ``profile.state = requested``, exactly as a connect asks, and
    run by the same rules (the read done, the time in a fire, at most
    :data:`PROFILE_RUNS_PER_DAY` runs). The proposal that stands stays until
    a new one is ready. At most :data:`work_tabs.SUGGESTS_PER_DAY` asks a UTC
    day, counted under ``profile.asks`` in the same transaction:
    :class:`work_tabs.SuggestLimit` (429) past it."""
    _require_work_tabs(user_id)
    when = now or _utcnow()
    day = _profile_day(when)

    def change(doc: dict | None) -> dict:
        if doc is None:
            raise ValueError(work_tabs.MSG_NOT_CONNECTED)
        record = _profile_stored(doc)
        left = _suggests_left(record, when)
        if left <= 0:
            raise work_tabs.SuggestLimit()
        used = work_tabs.SUGGESTS_PER_DAY - left
        return {"profile": {"state": PROFILE_REQUESTED, "build_forced_at": None,
                            "asks": {"day": day, "count": used + 1}}}

    firestore_repo.change_inbox_connection(user_id, change)
    _tabs_log(user_id, "suggest_asked")
    return {"profile": {"state": PROFILE_REQUESTED}}


def dismiss_work_tabs(user_id: str, *, now: datetime | None = None) -> dict:
    """``POST /api/inbox/tabs/dismiss``: "Not now". Records when, and nothing
    else — no tab changes, no reminder (decision D2). A later save clears it."""
    _require_work_tabs(user_id)
    when = now or _utcnow()

    def change(doc: dict | None) -> dict:
        if doc is None:
            raise ValueError(work_tabs.MSG_NOT_CONNECTED)
        return {"tabs": {"dismissed_at": _iso(when)}}

    doc = firestore_repo.change_inbox_connection(user_id, change)
    _tabs_log(user_id, "dismissed", work_tabs.stored(doc))
    return _tabs_block(user_id, doc)


def work_tab_examples(user_id: str, key: str) -> dict:
    """``GET /api/inbox/tabs/examples`` (its one parameter, ``key``, names a
    suggestion — no credential): up to three sample subjects of the caller's
    OWN suggestion ``key`` (:func:`work_tabs.examples`).
    :class:`work_tabs.ExamplesUnknown` (404) for a key her proposal does not
    hold. Third-party words: nothing here logs them, or anything at all."""
    _require_work_tabs(user_id)
    doc = firestore_repo.get_inbox_connection(user_id) or {}
    return {"key": key, "subjects": work_tabs.examples(_profile_stored(doc), key)}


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
    # The work tabs (S4) are made from the same build: {} — and nothing else
    # read — for every user ``INBOX_WORK_TABS`` does not cover.
    work_targets = _work_wanted(user_id, doc)
    own = standing == WORKTREE_OURS
    # Hers. Said on the record, and the tab is never written to.
    hers = {
        "state": WORKTREE_CLAIMED, "at": _iso(now), "rows": 0, "total": 0,
        "untagged": 0, "hash": None, "error": None,
    }
    if not own and not targets and not work_targets:
        return thread_backfill, sent_backfill, hers

    backfilling = _worktree_backfilling(doc)
    changed = bool(work.new_rows or work.updated_rows)
    built_at = _parse_iso(state.get("at"))
    stale = own and (built_at is None or (now - built_at).total_seconds() >= WORKTREE_REFRESH_SECONDS)
    remade = own and state.get("tab") != sheet.get("worktree_id")
    due = _focus_safely("deciding whether a focus tab is due", user_id, False, _focus_due, doc, targets, now)
    if work_targets and not due:
        due = _work_safely("deciding whether a work tab is due", user_id, False, _work_due, doc, work_targets, now)
    if not (backfilling or changed or stale or force or remade or work.backfill_ended or due):
        return thread_backfill, sent_backfill, (state if own else hers)

    try:
        return _build_worktree(
            user_id, doc, work, thread_backfill=thread_backfill,
            sent_backfill=sent_backfill, previous=state,
            spreadsheet_id=spreadsheet_id, sheets=sheets, now=now, deadline=deadline,
            lease=lease, own=own, targets=targets,
            **({"work_targets": work_targets} if work_targets else {}),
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
        if work_targets:
            _work_safely("recording why the work tabs were not built", user_id, None,
                         _work_unbuilt, work, doc, work_targets, reason)
        return thread_backfill, sent_backfill, ({**state, "error": reason} if own else hers)


def _build_worktree(
    user_id: str, doc: dict, work: _Work, *, thread_backfill: dict, sent_backfill: dict,
    previous: dict, spreadsheet_id: str, sheets, now: datetime, deadline: float,
    lease: _Lease, own: bool = True, targets: dict[str, int] | None = None,
    work_targets: dict[str, int] | None = None,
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
    the Worktree's body and the focus tabs together when both did.

    Between the build and that write, for a user ``INBOX_SORTER`` covers, the
    Sorter stage (:func:`_sorter_pass`): its stored readings are read here,
    once, beside the thread index; with the switch off not one line of it
    runs and the build is called exactly as it always was.

    ``work_targets`` (S4) are the work tabs this build writes: they need the
    stored routes and the quiet conversations too, so those are read and
    kept for them as for the Sorter. Empty — every build of a user
    ``INBOX_WORK_TABS`` does not cover — and this function is what it was."""
    tracked = _tracked(user_id, doc, lease)
    mode = _sorter_mode(user_id)
    work_targets = work_targets or {}
    routes = _sorter_routes(user_id, doc, now) if mode != SORTER_OFF or work_targets else None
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

    rows = raw_rows = sheet_writer.read_inbox(spreadsheet_id, svc=sheets)
    rows = _closer_stage(
        user_id, doc, work, rows, thread_ids=thread_ids, markers=markers,
        backfills={"thread_backfill": thread_backfill, "sent_backfill": sent_backfill},
        spreadsheet_id=spreadsheet_id, sheets=sheets, now=now, deadline=gmail_deadline,
    )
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
    today = now.astimezone(TEAM_TIMEZONE).date()
    tree = None
    if mode != SORTER_OFF or work_targets:
        # Quiet plans are kept aside for the focus tabs only where the Sorter
        # runs (and for the work tabs, which hold the ones the focus tabs
        # keep); the Worktree, the Dashboard and the plan never see them. A
        # defect in picking them out costs the quiet plans this build, never
        # the build: it is made again exactly as it is with the switch off.
        try:
            tree = worktree.build(messages, today=today, dormant=True)
        except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
            logger.exception(
                "a12: the quiet conversations of user %s could not be picked out: an internal "
                "error; this build goes on without them", user_label(user_id),
            )
    if tree is None:
        tree = worktree.build(messages, today=today)
    # A Worktree of hers was never read for the plan, which stands on the mail
    # alone: it is handed exactly what it would have read for itself.
    work.plan_inputs = (list(tree.all_open), rows, dict(thread_ids)) if own else ([], rows, {})
    if work.profiling:
        # By reference, no copy and no call: the Profiler reads what this
        # build read — whoever the Worktree tab belongs to, since no tab of
        # hers is read for it — and nothing after this line changes them.
        work.profile_inputs = (raw_rows, thread_ids, list(markers.values()), tree.all_open)
    # Built while rows were still waiting for their thread id, or her replies
    # to be found and dated.
    partial = _worktree_backfilling(
        {"thread_backfill": thread_backfill, "sent_backfill": sent_backfill}
    )
    # The Sorter: after the build, before anything of it is written. Its
    # calls must end before the views' write and the persist are due, so it
    # is given this pass's deadline less the write reserve — the same one the
    # Gmail walks above were held to.
    sorting = _sorter_pass(
        user_id, doc, work, tree, mode=mode, routes=routes, partial=partial, now=now,
        deadline=gmail_deadline,
    )
    # The fixed tabs' records carry the Dashboard's four counts where the
    # work tabs are on (S6 draws one table over every tab).
    counted = {"counts": True} if _work_covers(user_id) else {}
    plans = _focus_safely(
        "building the focus tabs", user_id, None, _focus_build,
        user_id, doc, work, tree, targets or {}, partial=partial,
        spreadsheet_id=spreadsheet_id, now=now, **({"sorting": sorting} if sorting is not None else {}),
        **counted,
    )
    if plans is None:
        plans = []
        _focus_safely("recording why the focus tabs were not built", user_id, None,
                      _focus_unbuilt, work, doc, targets or {}, FOCUS_INTERNAL_ERROR)
    work_plans: list[_FocusPlan] = []
    if work_targets:
        work_plans = _work_safely(
            "building the work tabs", user_id, None, _work_build, user_id, doc, work, tree, work_targets,
            sorting=sorting, routes=routes, partial=partial, spreadsheet_id=spreadsheet_id, now=now,
        )
        if work_plans is None:
            work_plans = []
            _work_safely("recording why the work tabs were not built", user_id, None,
                         _work_unbuilt, work, doc, work_targets, FOCUS_INTERNAL_ERROR)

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
    def rebuilt(kept: dict[str, int]) -> list[_FocusPlan] | None:
        # The focus tabs again, for fewer tabs than this build was planned
        # for (one of them turned out to be gone): what a tab says depends on
        # which tabs there are — "later" stays on Act with no Long-term.
        return _focus_safely(
            "rebuilding the focus tabs without a missing one", user_id, None, _focus_build,
            user_id, doc, work, tree, kept, partial=partial, spreadsheet_id=spreadsheet_id, now=now,
            **({"sorting": sorting} if sorting is not None else {}), **counted,
        )

    _write_views(
        user_id, doc, work, plans, values=values, previous_rows=int(previous.get("rows") or 0),
        spreadsheet_id=spreadsheet_id, sheets=sheets, lease=lease, now=now, rebuilt=rebuilt,
        **({"work_plans": work_plans} if work_plans else {}),
    )
    return thread_backfill, sent_backfill, result


def _write_views(
    user_id: str, doc: dict, work: _Work, plans: list["_FocusPlan"], *,
    values: list[list[str]] | None, previous_rows: int, spreadsheet_id: str, sheets,
    lease: _Lease, now: datetime, rebuilt=None, work_plans: list["_FocusPlan"] = (),
) -> None:
    """Send what a build changed: at most ONE Sheets write call — and, on the
    one fire a batch is refused because a tab of it has been deleted, one look
    at the sheet and one resend without that tab (``without_the_missing``;
    ``rebuilt`` plans the remaining focus tabs again for it).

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
    is raised, and handled as the Worktree's failure always was.

    ``work_plans`` (S4) are her work tabs' rectangles: in the same batch,
    under the same guards, settled the same way. None — every write of a
    user ``INBOX_WORK_TABS`` does not cover — and this is what it was."""
    def settle(failed: str = "") -> None:
        # Bookkeeping for a derived tab: a defect in it must not undo a write
        # that landed, nor stop the mail from being recorded.
        _focus_safely("recording the focus tabs' build", user_id, None,
                      _focus_settle, user_id, work, plans, now=now, failed=failed)
        if work_plans:
            _work_safely("recording the work tabs' build", user_id, None,
                         _work_settle, user_id, work, work_plans, doc=doc, now=now, failed=failed)

    def without_the_missing(refused: SheetsRefused) -> bool:
        """The batch was refused whole. Sheets refuses a batch that names a
        sheet id that is gone — she deleted one of the tabs since the last
        hourly check — and that must not cost the tabs that ARE there their
        update. So: re-read the markers (one read), and when a tab of the
        batch is indeed gone, send the rest once (one write, the Worktree's
        body in it). ``True`` when that was done and everything is settled.

        One extra Sheets call, and only on this fire: before, a refused
        batch was followed by the Worktree's own write; now by the read and
        the one resend. The missing tab's record takes what the markers say
        (``deleted``, ``claimed``, or another sheet id), so the next build
        does not address it again."""
        try:
            found = sheet_writer.views_standing(spreadsheet_id, svc=sheets)
        except SheetsUnavailable as exc:
            logger.warning(
                "a12: the view tabs of user %s could not be looked at after a refused batch (%s)",
                user_label(user_id), _panel_reason(exc))
            return False
        gone: dict[str, dict] = {}
        for plan in plans:
            if not plan.requests:
                continue
            state, sheet_id = found.focus.get(plan.key, (focus_tabs.FAILED, None))
            if state == focus_tabs.OURS and sheet_id == plan.sheet_id:
                continue
            if state == focus_tabs.OURS:  # the marker names another tab now: written on the next build
                gone[plan.key] = {"state": focus_tabs.OURS, "sheet_id": sheet_id, "hash": None, "tab": None}
            else:
                gone[plan.key] = {
                    "state": state if state in (focus_tabs.DELETED, focus_tabs.CLAIMED) else focus_tabs.FAILED,
                    "sheet_id": None,
                }
        # The same look for her work tabs: the one she deleted is said to be
        # deleted (never made again), and the others are written without it.
        gone_work: dict[str, dict] = {}
        for plan in work_plans:
            if not plan.requests:
                continue
            state, sheet_id = getattr(found, "work", {}).get(plan.key, (work_views.FAILED, None))
            if state == work_views.OURS and sheet_id == plan.sheet_id:
                continue
            if state == work_views.OURS:  # the marker names another tab now: written on the next build
                gone_work[plan.key] = {"state": work_views.OURS, "sheet_id": sheet_id, "hash": None,
                                       "tab": f"{spreadsheet_id}:{sheet_id}"}
            else:
                gone_work[plan.key] = {
                    "state": work_views.DELETED if state == work_views.DELETED else work_views.FAILED,
                    "sheet_id": None, "tab": None, "hash": None,
                }
        worktree_there = together and worktree_id in found.present
        if not gone and not gone_work and worktree_there == together:
            return False  # every tab of the batch is there: it was refused for another reason
        # What the tabs that ARE there say can depend on the one that is not
        # ("later" is on Act when there is no Long-term): plan them again.
        kept = {plan.key: plan.sheet_id for plan in plans if plan.key not in gone}
        fresh = rebuilt(kept) if rebuilt is not None and gone and kept else None
        live = fresh if fresh is not None else [plan for plan in plans if plan.key not in gone]
        live_work = [plan for plan in work_plans if plan.key not in gone_work]
        requests: list[dict] = []
        sheet_ids: set[int] = set()
        if worktree_there:
            requests += worktree_requests(worktree_id, values, previous_rows=previous_rows)
            sheet_ids.add(worktree_id)
        for plan in [*live, *live_work]:
            if plan.requests:
                requests += plan.requests
                sheet_ids.add(plan.sheet_id)
        try:
            sheet_writer.write_views(spreadsheet_id, requests, sheet_ids=sheet_ids, svc=sheets, hold=lease)
        except LeaseLost:
            settle(SKIPPED_LEASE_LOST)
            raise
        except SheetsUnavailable as exc:
            logger.warning(
                "a12: the view tabs of user %s were refused again without the missing tab (%s)",
                user_label(user_id), _panel_reason(exc))
            return False
        logger.warning(
            "a12: %d view tab(s) of user %s were gone from the sheet; the others were written "
            "without them in the same fire", len(gone) + len(gone_work) + (together and not worktree_there),
            user_label(user_id),
        )
        _focus_safely("recording the focus tabs' build", user_id, None, _focus_settle, user_id, work,
                      [*live, *(plan for plan in plans if plan.key in gone)], now=now, gone=gone)
        if work_plans:
            _work_safely("recording the work tabs' build", user_id, None, _work_settle, user_id, work,
                         list(work_plans), doc=doc, now=now, gone=gone_work)
        if worktree_there:
            work.worktree_rows = len(values)
        elif together:
            raise refused  # the Worktree's own tab is gone: handled as its failure always was
        else:
            worktree_alone()
        return True

    def worktree_alone() -> None:
        if values is None:
            return
        # The tab is replaced whole, so sending it twice says the same thing
        # twice — but it is still a write, and only the lease's holder makes one.
        lease.cover(RETRIED_COVER_SECONDS)
        own_id = (doc.get("sheet") or {}).get("worktree_id")
        if (doc.get("sheet") or {}).get("themed") and isinstance(own_id, int)                 and not isinstance(own_id, bool):
            # A values write resets each cell's number format, and Midnight's
            # Latest column shows its URL as "Open email" by format: on a
            # sheet that wears it, the body goes as cells, which keep theirs.
            body = worktree_requests(own_id, values, previous_rows=previous_rows)
            if body:
                sheet_writer.write_views(spreadsheet_id, body, sheet_ids={own_id}, svc=sheets)
            work.worktree_rows = len(values)
            return
        work.worktree_rows = sheet_writer.write_worktree(
            spreadsheet_id, values, previous_rows=previous_rows, svc=sheets
        )

    if not any(plan.requests for plan in [*plans, *work_plans]):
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
        for plan in [*plans, *work_plans]:
            if plan.requests:
                requests += plan.requests
                sheet_ids.add(plan.sheet_id)
        sheet_writer.write_views(spreadsheet_id, requests, sheet_ids=sheet_ids, svc=sheets, hold=lease)
    except LeaseLost:
        settle(SKIPPED_LEASE_LOST)
        raise
    except SheetsRefused as exc:
        reason = _panel_reason(exc)
        try:
            resent = without_the_missing(exc)
        except (LeaseLost, SheetsUnavailable):
            raise
        except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
            logger.exception(
                "a12: the view tabs for user %s could not be resent without the missing one: "
                "an internal error", user_label(user_id))
            resent = False
        if resent:
            return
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
    if work.derived is not None or _derived_cooling(doc, now) is not None:
        # The provider refused the account on a derived call of this user's
        # (the Sorter's on this fire, or either's within the last cool-off):
        # no derived call is made until it is over — a wait, not an attempt.
        logger.info(
            "a12 daily plan for user %s waits: derived calls are cooling off", user_label(user_id))
        return plan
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
            inputs = ([], _closer_rows(user_id, doc, sheet_writer.read_inbox(spreadsheet_id, svc=sheets)), {})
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
            if _account_refused(result):
                # Decision A: a refused account on the plan's call cools this
                # user's derived calls off. It never opens the model breaker
                # and never stops the cron for the users after this one.
                _start_derived_cooloff(user_id, work, local.astimezone(timezone.utc), by="plan")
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


# --------------------------------------------------------------------------- #
# The Closer stage (``closer.py``, behind INBOX_CLOSER)
# --------------------------------------------------------------------------- #

#: ``closer.last.outcome`` codes besides the Sorter's ``UNAVAILABLE_*`` ones.
CLOSER_ASKED = "asked"
CLOSER_NOTHING = "nothing_to_ask"
CLOSER_BACKFILLING = "backfilling"
CLOSER_COOLING = "cooling_off"
CLOSER_RECORD_FAILED = "record_failed"
CLOSER_ERROR = "internal_error"


def _closer_covers(user_id: str) -> bool:
    """Does :data:`CLOSER_SWITCH` cover this user? A defect is "no"."""
    try:
        return _switch_covers(CLOSER_SWITCH, user_id)
    except Exception:  # noqa: BLE001 — a gate on a derived extra: never what stops the mail
        logger.exception("a12: %s could not be read; the Closer is off for this fire", CLOSER_SWITCH)
        return False


def _closer_rows(user_id: str, doc: dict, rows: list[list[str]]) -> list[list[str]]:
    """``rows`` as the rules read them once the Closer's honoured closures are
    applied (``closer.overlay``), with no thread ids — for a read made outside
    the Worktree build. Unchanged when the switch does not cover the user, and
    on any defect."""
    if not _closer_covers(user_id):
        return rows
    try:
        cells = closer.her_cells(rows)
        closures = closer.reconcile(closer.stored(doc)["closures"], cells)
        return closer.overlay(rows, closures, {}, cells)
    except Exception:  # noqa: BLE001 — derived data
        logger.exception("a12: the Closer's closures for user %s could not be applied", user_label(user_id))
        return rows


def _closer_write_notes(record: dict, cells: dict, keys: list[str], *, spreadsheet_id: str, sheets) -> int:
    """Write the notes of the ``pending`` closures ``keys`` and settle them:
    on the sheet (written, or there already) → ``noted``; the row has a Status
    or a Note of hers, or is gone → ``undone``; Sheets failed → still
    ``pending``, tried again next fire. ``cells`` is updated for what landed,
    so this fire's overlay honours it. Returns how many became ``noted``."""
    closures = record["closures"]
    notes = {k: str(closures[k].get("note") or "") for k in keys if closures.get(k, {}).get("state") == closer.STATE_PENDING}
    notes = {k: v for k, v in notes.items() if v.startswith(closer.NOTE_PREFIX)}
    if not notes:
        return 0
    try:
        found = sheet_writer.write_closer_notes(spreadsheet_id, notes, prefix=closer.NOTE_PREFIX, svc=sheets)
    except (SheetsUnavailable, LayoutMismatch) as exc:
        logger.warning("a12 closer: %d note(s) not written (%s); retried next fire", len(notes), type(exc).__name__)
        return 0
    noted = 0
    for key, outcome in found.items():
        if outcome in (sheet_writer.NOTE_WRITTEN, sheet_writer.NOTE_ALREADY):
            closures[key] = {**closures[key], "state": closer.STATE_NOTED}
            cells[key] = ("", notes[key])
            noted += 1
        else:
            closures[key] = {**closures[key], "state": closer.STATE_UNDONE, "why_undone": outcome}
    return noted


def _closer_save(user_id: str, record: dict) -> bool:
    try:
        firestore_repo.save_inbox_connection(user_id, {"closer": closer.trim(record)})
        return True
    except Exception:  # noqa: BLE001 — bookkeeping; logged, and nothing is written to the sheet after it
        logger.exception("a12 closer: the record for user %s could not be saved", user_label(user_id))
        return False


def _closer_stage(
    user_id: str, doc: dict, work: _Work, rows: list[list[str]], *, thread_ids: dict[str, str],
    markers: dict[str, dict], backfills: dict, spreadsheet_id: str, sheets, now: datetime, deadline: float,
) -> list[list[str]]:
    """The Closer for one build, contained. Returns the Inbox rows as every
    rule after it reads them: the honoured closures applied in memory
    (``closer.overlay``) — so the Worktree, the focus tabs, the work tabs,
    the Dashboard and Today's plan all see a closed request as closed, and
    none of them changes a line. With the switch off, ``rows`` come back
    untouched and nothing else here runs.

    Order: her changes first (``closer.reconcile`` — a Status typed or the
    note edited away undoes a closure for good); then notes still owed from
    an earlier fire; then, unless the thread backfill is still running or her
    derived calls are cooling off, ONE call on the requests that some later
    email could speak to. A ``high`` verdict is recorded ``pending`` BEFORE
    its note is written, and honoured only once the note is on the sheet: a
    request is never closed where she cannot see why. Any failure leaves
    things as they were, and says so in ``closer.last``."""
    if not _closer_covers(user_id):
        return rows
    shown = rows
    try:
        record = closer.stored(doc)
        cells = closer.her_cells(rows)
        before = {k: v.get("state") for k, v in record["closures"].items()}
        record["closures"] = closer.reconcile(record["closures"], cells)
        owed = [k for k, v in record["closures"].items() if v.get("state") == closer.STATE_PENDING]
        _closer_write_notes(record, cells, owed, spreadsheet_id=spreadsheet_id, sheets=sheets)
        shown = closer.overlay(rows, record["closures"], thread_ids, cells)
        last = {"at": _iso(now), "outcome": CLOSER_NOTHING, "asked": 0, "closed": 0, "possible": 0, "calls": 0}
        if _worktree_backfilling(backfills):
            last["outcome"] = CLOSER_BACKFILLING
        elif work.derived or _derived_cooling(doc, now) is not None:
            last["outcome"] = CLOSER_COOLING
        else:
            messages = [m for m in (worktree.from_row(r, connected_address=work.address, thread_ids=thread_ids)
                                    for r in shown) if m is not None]
            messages += [m for m in (worktree.from_marker(e) for e in markers.values()) if m is not None]
            tree = worktree.build(messages, today=now.astimezone(TEAM_TIMEZONE).date())
            items = closer.select(tree.all_open, messages, cells=cells, closures=record["closures"],
                                  seen=record["seen"])
            if items:
                result = closer.judge(items, until=deadline, now=now)
                last.update(asked=len(items), calls=result.calls)
                if isinstance(result, closer.Unavailable):
                    last["outcome"] = result.code
                    if result.cooloff:
                        _start_derived_cooloff(user_id, work, now, by="closer")
                    elif result.calls:  # a call was made and failed: bounded re-asks
                        last["parked"] = len(closer.failed(record, items, retry=result.retry))
                else:
                    last["outcome"] = CLOSER_ASKED
                    fresh = _closer_judged(record, items, result, now)
                    last["possible"] = sum(1 for v in result.verdicts.values() if v.confidence != closer.CONF_HIGH)
                    if fresh:
                        record["last"] = last
                        if not _closer_save(user_id, record):  # never a note without its record
                            last["outcome"] = CLOSER_RECORD_FAILED
                            return shown
                        last["closed"] = _closer_write_notes(record, cells, fresh, spreadsheet_id=spreadsheet_id,
                                                             sheets=sheets)
                        shown = closer.overlay(rows, record["closures"], thread_ids, cells)
        changed = before != {k: v.get("state") for k, v in record["closures"].items()}
        if changed or last["calls"] or last["outcome"] != str(((doc.get("closer") or {}).get("last") or {}).get("outcome") or ""):
            record["last"] = last
            _closer_save(user_id, record)
        logger.info(
            "a12 closer for user %s: outcome=%s asked=%d closed=%d possible=%d honoured=%d",
            user_label(user_id), last["outcome"], last["asked"], last["closed"], last["possible"],
            sum(1 for v in record["closures"].values() if v.get("state") == closer.STATE_NOTED),
        )
        return shown
    except Exception:  # noqa: BLE001 — derived data: a defect here must not stop the mail
        logger.exception("a12: the Closer stage for user %s failed with an internal error; this build goes on",
                         user_label(user_id))
        return shown


def _closer_judged(record: dict, items: list, result, now: datetime) -> list[str]:
    """Fold one answered call into the record: each ``high`` verdict becomes a
    ``pending`` closure (keys returned); every other item asked is remembered
    by its fingerprint, so the same candidates are not asked about again."""
    by_key = {item.key: item for item in items}
    fresh = []
    for key in result.asked:
        verdict = result.verdicts.get(key)
        item = by_key[key]
        record.get("tries", {}).pop(key, None)
        if verdict is not None and verdict.confidence == closer.CONF_HIGH:
            record["closures"][key] = {
                "state": closer.STATE_PENDING, "t": item.thread_id, "by": verdict.by.message_id,
                "by_at": closer.minute(verdict.by.received_at), "at": _iso(now), "v": closer.CLOSER_VERSION,
                "note": closer.note_text(verdict.why, verdict.by.received_at, verdict.by.message_id),
            }
            fresh.append(key)
        else:
            record["seen"].pop(key, None)
            record["seen"][key] = item.fingerprint
    return fresh


# --------------------------------------------------------------------------- #
# Chat — "Ask about your mail" (P1: read-only, behind INBOX_CHAT)
# --------------------------------------------------------------------------- #
#
# The router's four chat routes call these and nothing else. Everything one
# request touches is the caller's own: her connection document (READ, never
# written — a fire's lease lives on it), her ``inbox_chat/{uid}`` record
# (``firestore_repo``'s chat section: replay, hold, cap, history), her sheet
# (one ``values.batchGet``) and, for a report, one ``asks`` row. The model is
# the chat core's (``chat.answer``), which reads the global model breaker and
# never opens it; the core also owns the input and output types and the
# citation link (``chat.citation_link``). No failure stores a turn or answers
# with canned text.

#: off / users:<12-char uid prefix>,… / on; off by default.
CHAT_SWITCH = "INBOX_CHAT"
CHAT_ON, CHAT_OFF_STATE = "on", "off"
#: Questions a day, and problem reports a day, per Asia/Kolkata day.
CHAT_DAILY_CAP = 30
CHAT_TICKET_CAP = 5
#: Questions a day that may reach her sheet, however they end (security
#: review F3, 2026-12-09). Each is one ``values.batchGet`` as the hub's
#: service account, whose read quota (60 a minute by default) every a12
#: user's fire and Marketing Research share; a failure after the read is not
#: charged to ``used``, so without this a sheet she keeps breaking was an
#: unmetered read loop. Twice the answer cap: honest failures never cost her
#: an answer.
CHAT_DAILY_READ_CAP = 60
#: After a read finds the Inbox header changed, questions read nothing for
#: this long: a fire (every 5 min) puts the agent's header back meanwhile.
CHAT_LAYOUT_COOLOFF_SECONDS = 300
#: After a read that failed (unshared, tab gone, timed out), the same for a
#: minute — what ``sheet_unreachable`` already tells her to wait.
CHAT_UNREACHABLE_COOLOFF_SECONDS = 60
CHAT_MAX_CHARS = 1000
CHAT_HISTORY_DEFAULT = 20
CHAT_HISTORY_MAX = 50
#: Wall clock one question may take, end to end; the panel waits 90 s.
CHAT_DEADLINE_SECONDS = 28.0
#: The sheet read is not RETRIED past this (``time.monotonic()`` from the
#: start); its one attempt is bounded by ``sheet_writer``'s 15 s socket
#: deadline, so the model keeps at least 28 - 15 - 2 seconds.
CHAT_SHEET_SECONDS = 18.0
#: Kept back after the model for the transaction that stores the turn.
CHAT_FINISH_RESERVE_SECONDS = 2.0
#: Turns of her history handed to the model (the core trims them again).
CHAT_HISTORY_TURNS = 3
CHAT_TICKET_TTL_DAYS = 180
CHAT_WHERE_CHARS = 80
CHAT_TITLE_CHARS = 120
CHAT_FROM_CHARS = 80
CHAT_TEXT_CHARS = 1200
CHAT_PAGE = "Inbox Triage chat"
CHAT_WHERE_PREFIX = "Inbox Triage chat: "
CHAT_ASK_SOURCE = "a12_chat"
CHAT_REF_PREFIX = "A12-"
CHAT_SOURCES = ("plan", "open", "inbox")

#: Refusal codes (api-contract.md, decisions.md §1). The router maps each to
#: its HTTP status; the message is the server's default, written for her.
CHAT_OFF = "off"
CHAT_NOT_CONNECTED = "not_connected"
CHAT_NO_SHEET = "no_sheet"
CHAT_SHEET_LAYOUT = "sheet_layout"
CHAT_BUSY = "busy"
CHAT_EMPTY = "empty"
CHAT_TOO_LONG = "too_long"
CHAT_DAILY_CAP_CODE = "daily_cap"
CHAT_READ_CAP_CODE = "read_cap"
CHAT_MODEL_PAUSED = "model_paused"
CHAT_SHEET_UNREACHABLE = "sheet_unreachable"
CHAT_MODEL_FAILED = "model_failed"
CHAT_OFFLINE = "offline"
CHAT_TICKET_CAP_CODE = "ticket_cap"
CHAT_TICKET_NOT_SAVED = "ticket_not_saved"

CHAT_MESSAGES: dict[str, str] = {
    CHAT_OFF: "Chat is not switched on for this account.",
    CHAT_NOT_CONNECTED: "Connect your Gmail first, then ask again.",
    CHAT_NO_SHEET: "Connect a sheet that passes the check first, then ask again.",
    CHAT_SHEET_LAYOUT: (
        "The Inbox tab's columns have changed, so the agent cannot read it safely. "
        "Run the sheet check, then ask again."
    ),
    CHAT_BUSY: "Your previous question is still being answered. Wait for it, then ask again.",
    CHAT_EMPTY: "Type something first.",
    CHAT_TOO_LONG: f"That is longer than {CHAT_MAX_CHARS} characters. Please shorten it.",
    CHAT_DAILY_CAP_CODE: "You have asked today's questions. You can ask again after midnight, India time.",
    CHAT_READ_CAP_CODE: (
        "The agent has looked at your sheet as many times as it can today. "
        "You can ask again after midnight, India time."
    ),
    CHAT_MODEL_PAUSED: "Answers are paused for a few minutes because the AI model is unavailable. Try again shortly.",
    CHAT_SHEET_UNREACHABLE: "The agent could not read your sheet just now. Try again in a minute.",
    CHAT_MODEL_FAILED: "The agent could not make an answer it can stand behind. Please try again.",
    CHAT_OFFLINE: "Answers are switched off on this deployment.",
    CHAT_TICKET_CAP_CODE: "You have sent today's reports. You can send more after midnight, India time.",
    CHAT_TICKET_NOT_SAVED: "The report could not be saved, so the team has not been told. Please try again.",
}
_CHAT_REPORT_BUSY = "Your previous report is still being sent. Wait for it, then try again."

#: The core's ``Unavailable`` codes that are not "the model failed".
_CHAT_UNAVAILABLE_CODES = {
    sorter.UNAVAILABLE_BREAKER_OPEN: CHAT_MODEL_PAUSED,
    sorter.UNAVAILABLE_BREAKER_UNKNOWN: CHAT_MODEL_PAUSED,
    sorter.UNAVAILABLE_NO_MODEL: CHAT_OFFLINE,
}
#: A message id as Gmail writes one. A Message ID cell she typed something
#: else into is not a mail, and a cited fact must open one.
_CHAT_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_CHAT_MARKER = re.compile(r"\[(\d{1,3})\]")
#: Control, bidi and zero-width characters: titles and senders are drawn as written.
_CHAT_INVISIBLE = re.compile(r"[\u0000-\u001f\u007f-\u009f​-‏‪-‮⁠-⁩﻿]")


class ChatRefused(Exception):
    """No answer for this request, and why: ``code`` (the router's status
    map), ``message`` for her, and ``extra`` keys added to the body
    (``resets_at`` on a cap). ``counted``: the request was charged against
    her day — a model call was made. ``usage``: what that call spent, for
    the trail. ``cause``: the core's code behind a ``model_failed``, for logs."""

    def __init__(self, code: str, message: str | None = None, *, counted: bool = False,
                 usage: dict | None = None, cause: str = "", **extra):
        super().__init__(code)
        self.code = code
        self.message = message or CHAT_MESSAGES[code]
        self.counted = counted
        self.usage = dict(usage or {})
        self.cause = cause
        self.extra = extra

    def body(self) -> dict:
        return {"code": self.code, "message": self.message, **self.extra}


@dataclass(frozen=True)
class ChatReply:
    """``POST /api/inbox/chat/messages``'s 200 body, and what the trail notes."""

    body: dict
    kind: str
    cites: int
    seconds: float
    usage: dict
    replayed: bool


@dataclass(frozen=True)
class ChatReported:
    """``POST /api/inbox/chat/reports``'s 200 body. ``filed``: this request
    wrote the ask (``False`` on a replay, or when an earlier attempt already had)."""

    body: dict
    ref: str
    filed: bool
    replayed: bool


def chat_state(user_id: str) -> str:
    """``on`` when :data:`CHAT_SWITCH` covers this user, else ``off``. A
    defect reading it is ``off``: fail closed."""
    try:
        return CHAT_ON if _switch_covers(CHAT_SWITCH, user_id) else CHAT_OFF_STATE
    except Exception:  # noqa: BLE001 — a gate: never what opens the chat
        logger.exception("a12: %s could not be read; chat is off", CHAT_SWITCH)
        return CHAT_OFF_STATE


def chat_status_block(user_id: str) -> dict:
    """``chat`` in the status payload: ``{state, cap}``."""
    return {"state": chat_state(user_id), "cap": CHAT_DAILY_CAP}


def _chat_require_on(user_id: str) -> None:
    if chat_state(user_id) != CHAT_ON:
        raise ChatRefused(CHAT_OFF)


def _chat_text(text: str) -> str:
    stripped = str(text or "").strip()
    if not stripped:
        raise ChatRefused(CHAT_EMPTY)
    if len(stripped) > CHAT_MAX_CHARS:
        raise ChatRefused(CHAT_TOO_LONG)
    return stripped


def _chat_moment(now: datetime) -> str:
    return now.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _chat_resets(now: datetime) -> str:
    return _chat_moment(firestore_repo.inbox_chat_resets_at(now))


def _chat_limits(used: int, now: datetime) -> dict:
    return {"used": int(used), "cap": CHAT_DAILY_CAP, "resets_at": _chat_resets(now)}


def _chat_wire_turn(turn: dict) -> dict:
    """A stored turn as the panel reads it: every key present."""
    return {
        "id": turn.get("id"), "client_id": turn.get("client_id"), "at": turn.get("at"),
        "kind": turn.get("kind") or firestore_repo.CHAT_QUESTION,
        "question": turn.get("question") or {"text": ""},
        "answer": turn.get("answer"),
        "ticket": turn.get("ticket"),
    }


def _chat_turn_id() -> str:
    return "c_" + uuid.uuid4().hex[:10]


def _chat_clean(value, limit: int) -> str:
    text = " ".join(_CHAT_INVISIBLE.sub(" ", str(value or "")).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def chat_history(user_id: str, *, limit: int = CHAT_HISTORY_DEFAULT, now: datetime | None = None) -> dict:
    """``GET /api/inbox/chat``: her newest ``limit`` turns, oldest first, the
    day's count and the reports left. One Firestore read. Not being connected
    is no refusal here: she can read what she asked before."""
    _chat_require_on(user_id)
    now = now or _utcnow()
    limit = max(1, min(int(limit), CHAT_HISTORY_MAX))
    doc = firestore_repo.inbox_chat_rolled(firestore_repo.get_inbox_chat(user_id), now)
    return {
        "state": CHAT_ON,
        "turns": [_chat_wire_turn(turn) for turn in doc["turns"][-limit:]],
        "limits": _chat_limits(doc["used"], now),
        "tickets_left": max(0, CHAT_TICKET_CAP - doc["tickets_today"]),
    }


def chat_clear(user_id: str, *, now: datetime | None = None) -> tuple[dict, int]:
    """``DELETE /api/inbox/chat``: every turn goes; the day's counts stay.
    ``(body, how many turns went)``."""
    _chat_require_on(user_id)
    now = now or _utcnow()
    doc, cleared = firestore_repo.clear_inbox_chat(user_id, now=now)
    return {"turns": [], "limits": _chat_limits(int(doc.get("used") or 0), now)}, cleared


def _chat_gates(doc: dict) -> None:
    """Gmail connected and a sheet whose last check is ``ok``, from her
    connection document as stored. The Inbox header itself is checked on the
    read (``sheet_layout``)."""
    if not (doc.get("gmail") or {}).get("connected"):
        raise ChatRefused(CHAT_NOT_CONNECTED)
    sheet = doc.get("sheet") or {}
    if not sheet.get("id") or sheet.get("check") != CHECK_OK:
        raise ChatRefused(CHAT_NO_SHEET)


def _chat_message_id(link: str) -> str:
    """The message id in a link of the shape code writes
    (``sheet_layout.MESSAGE_URL``), or ``""``."""
    prefix = MESSAGE_URL.split("{", 1)[0]
    link = str(link or "").strip()
    if not link.startswith(prefix):
        return ""
    found = link[len(prefix):]
    return found if _CHAT_MESSAGE_ID.match(found) else ""


#: ``=HYPERLINK("<url>", "<label>")`` as a cell's source (``,`` or a locale's
#: ``;``). Only the quoted first argument is taken; any formula of another
#: shape reads as no link.
_CHAT_HYPERLINK = re.compile(r'^=\s*HYPERLINK\(\s*"([^"]*)"\s*[,;]\s*"[^"]*"\s*\)$', re.IGNORECASE)


def _chat_link_url(cell: str) -> str:
    """The URL a Latest cell holds, as ``read_chat_window`` reads it (the
    source, not the words shown): the text itself — what the agent writes —
    or the target of a ``HYPERLINK`` formula. Its shape is checked after, by
    :func:`_chat_message_id`."""
    text = str(cell or "").strip()
    found = _CHAT_HYPERLINK.match(text)
    return found.group(1) if found else text


def _chat_open_fact(cells: list[str]):
    """One Worktree row (``WORKTREE_HEADERS`` order) as an ``OpenFact``, or
    ``None`` when its Latest cell is not a link the agent wrote."""
    cell = {name: (str(cells[i]).strip() if i < len(cells) else "") for i, name in enumerate(WORKTREE_HEADERS)}
    message_id = _chat_message_id(_chat_link_url(cell["Latest"]))
    if not message_id:
        return None
    try:
        due = date_type.fromisoformat(cell["Due"]) if cell["Due"] else None
    except ValueError:
        due = None
    try:
        mails = max(0, int(cell["Mails"] or 0))
    except ValueError:
        mails = 0
    return chat.OpenFact(
        title=cell["Process"], type=cell["Type"], status=cell["Status"], next_action=cell["Next action"],
        waiting=cell["Waiting since"], due=due, mails=mails, message_id=message_id,
    )


def _chat_plan_facts(doc: dict, today) -> list:
    """Today's plan rows (``plan.rows`` of the connection document's ``plan``),
    only when the plan is dated today and today's attempt made one; a row
    whose link is not one code wrote is left out.

    "Made one" is ``outcome`` — the field the Dashboard decides on
    (``dashboard.plan_due`` / ``notice_for``) and every plan record carries.
    It once read ``state``, which the owner's live record did not carry, so
    the chat never saw a plan (found on the owner's sheet, 2026-12-09). An
    attempt that failed keeps the last plan's ``date`` and ``rows``: its
    ``outcome`` is ``unavailable`` and they are not today's."""
    plan = doc.get("plan") or {}
    if not isinstance(plan, dict) or str(plan.get("date") or "") != today.isoformat():
        return []
    if plan.get("outcome") != dashboard.OUTCOME_OK:
        return []
    facts = []
    for raw in plan.get("rows") or []:
        row = dashboard.PlanRow.from_doc(raw) if isinstance(raw, dict) else None
        message_id = _chat_message_id(row.link) if row else ""
        if message_id:
            facts.append(chat.PlanFact(chip=row.chip, text=row.text, why=row.why, message_id=message_id))
    return facts


def _chat_newest_first(recent: list) -> bool:
    """Do the rows read run newest first (as the agent inserts them)? From
    the cells, not from the stored ordering state: she can sort her tab."""
    stamps = [fact.received_at for fact in recent if fact.received_at is not None]
    return all(a >= b for a, b in zip(stamps, stamps[1:]))


_CHAT_WORKTREE_STATES = {
    sheet_writer.CHAT_WORKTREE_READ: WORKTREE_OURS,
    sheet_writer.CHAT_WORKTREE_LAYOUT: "layout",
}


def _chat_inputs(doc: dict, window, *, now: datetime) -> "chat.ChatInputs":
    """What was read → the core's ``ChatInputs``. Pure. Thread ids are not
    read for the chat (that is a Firestore read per question): recent rows
    carry none."""
    sheet = doc.get("sheet") or {}
    today = now.astimezone(_sheet_zone(sheet)).date()
    address = str((doc.get("gmail") or {}).get("address") or "")
    recent = [
        fact for fact in (
            chat.recent_fact_from_row(cells, connected_address=address) for cells in window.inbox
        ) if fact is not None and _CHAT_MESSAGE_ID.match(fact.message_id)
    ]
    open_facts = [fact for fact in (_chat_open_fact(cells) for cells in window.worktree or []) if fact]
    state = _CHAT_WORKTREE_STATES.get(window.worktree_state) or str(sheet.get("worktree") or "none")
    stored_total = int((doc.get("worktree") or {}).get("total") or 0) if state == WORKTREE_OURS else 0
    days = [fact.received_at.date() for fact in recent if fact.received_at is not None]
    scope = chat.Scope(
        as_of=_parse_iso((doc.get("checkpoint") or {}).get("updated_at")),
        open_total=max(stored_total, len(open_facts)),
        open_shown=len(open_facts),
        window_from=min(days) if days else None,
        window_to=max(days) if days else None,
        rows=len(recent),
        ordered=_chat_newest_first(recent),
        reading_history=(doc.get("backfill") or {}).get("state") == BACKFILL_RUNNING,
        worktree_state=state,
    )
    return chat.ChatInputs(
        today=today, plan=_chat_plan_facts(doc, today), open=open_facts, recent=recent, scope=scope,
    )


def _chat_scope(scope) -> dict:
    """The answer's ``scope`` (decisions.md §5): what was really searched."""
    return {
        "as_of": _chat_moment(scope.as_of) if scope.as_of else None,
        "rows_searched": int(scope.rows),
        "rows_since": scope.window_from.isoformat() if scope.window_from else None,
        "open_seen": int(scope.open_shown) if scope.worktree_state == WORKTREE_OURS else 0,
        "open_total": int(scope.open_total),
        "backfill_running": bool(scope.reading_history),
    }


def _chat_known_ids(inputs) -> set[str]:
    return ({fact.message_id for fact in inputs.plan} | {fact.message_id for fact in inputs.open}
            | {fact.message_id for fact in inputs.recent})


def _chat_citations(result, inputs, address: str) -> list[dict] | None:
    """The answer's citations as the panel draws them, each link built here
    from the message id with ``authuser`` = her connected address — or
    ``None`` when they do not check out against what was read: numbered
    ``1..n`` in ``cites`` order, every id one of the facts read, every
    ``[n]`` in the text one of them, the text within its bound."""
    citations = list(getattr(result, "citations", ()) or ())
    known = _chat_known_ids(inputs)
    text = str(result.text or "")
    numbers = list(range(1, len(citations) + 1))
    if (
        [c.n for c in citations] != numbers
        or [c.message_id for c in citations] != list(result.cites or [])
        or any(c.message_id not in known for c in citations)
        or any(int(m) not in numbers for m in _CHAT_MARKER.findall(text))
        or not text.strip() or len(text) > CHAT_TEXT_CHARS
    ):
        return None
    out = []
    for c in citations:
        link = chat.citation_link(c.message_id, address or None)
        out.append({
            "n": c.n, "message_id": c.message_id, "url": link, "link": link,
            "title": _chat_clean(c.title, CHAT_TITLE_CHARS),
            "from": _chat_clean(c.sender, CHAT_FROM_CHARS),
            "date": c.date.isoformat() if c.date else None,
            "source": c.source if c.source in CHAT_SOURCES else "inbox",
        })
    return out


def _chat_ops_line(user_id: str, kind: str, *, facts: int = 0, cites: int = 0, usage: dict | None = None,
                   ctx_ms: int = 0, model_ms: int = 0, started: float) -> None:
    """The one log line per message. Codes and counts: never a word of hers
    or of her mail."""
    usage = usage or {}
    logger.info(
        "a12 chat: user=%s kind=%s facts=%d cites=%d calls=%d in_tok=%d out_tok=%d ctx_ms=%d model_ms=%d "
        "total_ms=%d",
        user_label(user_id), kind, facts, cites, int(usage.get("calls") or 0),
        int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), ctx_ms, model_ms,
        int((time.monotonic() - started) * 1000),
    )


def _chat_before_read(user_id: str, doc: dict, now: datetime) -> None:
    """The gates that refuse before her sheet is read: the model breaker
    (``model_paused``) and her sheet breaker (``sheet_unreachable``). Called
    with the hold taken; nothing past here is free."""
    try:
        breaker = firestore_repo.inbox_model_breaker_state(firestore_repo.get_inbox_model_breaker(), now)
    except Exception:  # noqa: BLE001 — no read of her sheet, and no call, on a guess
        logger.exception("a12 chat: the model breaker could not be read for user %s", user_label(user_id))
        raise ChatRefused(CHAT_MODEL_PAUSED) from None
    if breaker != firestore_repo.MODEL_BREAKER_CLOSED:
        raise ChatRefused(CHAT_MODEL_PAUSED)
    open_until = _breaker_open_until(doc)
    if open_until is not None and now < open_until:
        raise ChatRefused(CHAT_SHEET_UNREACHABLE)


#: A refusal that came from the read itself → how long questions read nothing after it.
_CHAT_COOLOFFS = {
    CHAT_SHEET_LAYOUT: CHAT_LAYOUT_COOLOFF_SECONDS,
    CHAT_SHEET_UNREACHABLE: CHAT_UNREACHABLE_COOLOFF_SECONDS,
}


def _chat_cooloff(code: str, now: datetime) -> dict | None:
    """The cool-off a read that ended in ``code`` leaves, ``None`` for any
    other ending (an answer, or the model's own failure)."""
    seconds = _CHAT_COOLOFFS.get(code)
    if not seconds:
        return None
    return {"code": code, "until": (now + timedelta(seconds=seconds)).isoformat()}


def _chat_answer_turn(user_id: str, doc: dict, question: str, client_id: str, history: list[dict], *,
                      now: datetime, started: float) -> tuple[dict, dict]:
    """Read, ask, check: ``(turn, usage)``, or :class:`ChatRefused`. Called
    with the hold taken and :func:`_chat_before_read` passed; it reads her
    sheet first thing, so every way out of it has spent a read."""
    sheet = doc.get("sheet") or {}
    address = str((doc.get("gmail") or {}).get("address") or "")
    read_from = time.monotonic()
    try:
        window = sheet_writer.read_chat_window(
            str(sheet["id"]), worktree=str(sheet.get("worktree") or "") == WORKTREE_OURS,
            deadline=started + CHAT_SHEET_SECONDS,
        )
    except LayoutMismatch:
        # Said once per read (a cool-off follows): the loop this used to be was silent.
        _chat_ops_line(user_id, "refused:sheet_layout", started=started)
        raise ChatRefused(CHAT_SHEET_LAYOUT) from None
    except SheetsUnavailable as exc:
        logger.warning("a12 chat: the sheet of user %s could not be read: %s", user_label(user_id), exc)
        raise ChatRefused(CHAT_SHEET_UNREACHABLE) from None
    inputs = _chat_inputs(doc, window, now=now)
    ctx_ms = int((time.monotonic() - read_from) * 1000)

    asked_at = time.monotonic()
    result = chat.answer(
        question, inputs, history[-CHAT_HISTORY_TURNS:],
        until=started + CHAT_DEADLINE_SECONDS - CHAT_FINISH_RESERVE_SECONDS,
    )
    model_ms = int((time.monotonic() - asked_at) * 1000)
    usage = dict(getattr(result, "usage", None) or {})
    facts = len(inputs.plan) + len(inputs.open) + len(inputs.recent)
    if isinstance(result, chat.Unavailable):
        calls = int(result.calls or 0)
        usage.setdefault("calls", calls)
        _chat_ops_line(user_id, f"unavailable:{result.code}", facts=facts, usage=usage, ctx_ms=ctx_ms,
                       model_ms=model_ms, started=started)
        code = _CHAT_UNAVAILABLE_CODES.get(result.code, CHAT_MODEL_FAILED)
        raise ChatRefused(code, counted=calls > 0, usage=usage, cause=result.code)
    citations = _chat_citations(result, inputs, address)
    if citations is None:
        # The core's own checks passed and ours did not: a defect, said loudly
        # once in the log, and to her as the honest "no answer".
        logger.error("a12 chat: an answer for user %s carried citations that do not match what was read; "
                     "not shown", user_label(user_id))
        _chat_ops_line(user_id, "unavailable:bad_citations", facts=facts, usage=usage, ctx_ms=ctx_ms,
                       model_ms=model_ms, started=started)
        raise ChatRefused(CHAT_MODEL_FAILED, counted=int(usage.get("calls") or 0) > 0, usage=usage,
                          cause="bad_citations")
    _chat_ops_line(user_id, str(result.kind), facts=facts, cites=len(citations), usage=usage, ctx_ms=ctx_ms,
                   model_ms=model_ms, started=started)
    turn = {
        "id": _chat_turn_id(), "client_id": client_id, "at": _chat_moment(now),
        "kind": firestore_repo.CHAT_QUESTION, "question": {"text": question},
        "answer": {
            "kind": str(result.kind), "text": str(result.text), "citations": citations,
            # Reserved for P2; P1 files a report through its own route.
            "proposals": [], "ticket": None, "scope": _chat_scope(inputs.scope),
        },
        "ticket": None,
    }
    return turn, usage


def _chat_release(user_id: str, client_id: str, *, counted: bool, now: datetime,
                  kind: str = firestore_repo.CHAT_QUESTION, read: bool = False,
                  cooloff: dict | None = None) -> None:
    """Finish a turn that stored nothing: release the hold, count it when a
    model call was made, count the read (and leave ``cooloff``) when it
    reached her sheet. A failure here is logged — the refusal already in
    hand is still the true answer, and the hold lapses on its own."""
    try:
        firestore_repo.finish_inbox_chat_turn(user_id, client_id=client_id, turn=None, counted=counted,
                                              now=now, kind=kind, read=read, cooloff=cooloff)
    except Exception:  # noqa: BLE001 — see the docstring
        logger.exception("a12 chat: the hold of user %s could not be released; it lapses on its own",
                         user_label(user_id))


def chat_send(user_id: str, text: str, client_id: str, *, now: datetime | None = None) -> ChatReply:
    """``POST /api/inbox/chat/messages``: one question, answered whole.

    In order: the switch; the text (``empty`` / ``too_long``); Gmail and the
    sheet (``not_connected`` / ``no_sheet``); one transaction that replays a
    stored turn for this ``client_id``, refuses a second question in flight
    (``busy``), one past the day's cap (``daily_cap``), one past the day's
    sheet reads (``read_cap``) or one inside the last read's cool-off (that
    read's ``sheet_layout`` / ``sheet_unreachable``, with ``retry_at``), or
    takes the hold; the model breaker (``model_paused``) and the sheet
    breaker (``sheet_unreachable``) before anything is read; the read; the
    answer. Every way out after the hold finishes it: a turn is stored only
    for an answer, the day's count goes up only when a model call was made,
    and the day's reads whenever the read was reached — an unexpected
    failure after it included."""
    _chat_require_on(user_id)
    started = time.monotonic()
    question = _chat_text(text)
    now = now or _utcnow()
    doc = firestore_repo.get_inbox_connection(user_id) or {}
    _chat_gates(doc)
    begun = firestore_repo.begin_inbox_chat_turn(
        user_id, client_id=client_id, now=now, cap=CHAT_DAILY_CAP, read_cap=CHAT_DAILY_READ_CAP)
    if begun.outcome == firestore_repo.CHAT_REPLAY:
        _chat_ops_line(user_id, "replay", started=started)
        return ChatReply(
            body={"turn": _chat_wire_turn(begun.turn or {}), "limits": _chat_limits(begun.used, now),
                  "replayed": True},
            kind="replay", cites=0, seconds=time.monotonic() - started, usage={}, replayed=True,
        )
    if begun.outcome == firestore_repo.CHAT_BUSY:
        raise ChatRefused(CHAT_BUSY)
    if begun.outcome == firestore_repo.CHAT_CAP:
        raise ChatRefused(CHAT_DAILY_CAP_CODE, resets_at=_chat_resets(now))
    if begun.outcome == firestore_repo.CHAT_READ_CAP:
        _chat_ops_line(user_id, "refused:read_cap", started=started)
        raise ChatRefused(CHAT_READ_CAP_CODE, resets_at=_chat_resets(now))
    if begun.outcome == firestore_repo.CHAT_COOLOFF:
        cooloff = begun.cooloff or {}
        code = cooloff.get("code") if cooloff.get("code") in _CHAT_COOLOFFS else CHAT_SHEET_UNREACHABLE
        raise ChatRefused(code, retry_at=_chat_moment(datetime.fromisoformat(cooloff["until"])))

    reached_read = False
    try:
        history = firestore_repo.inbox_chat_turns(firestore_repo.get_inbox_chat(user_id))
        _chat_before_read(user_id, doc, now)
        reached_read = True
        turn, usage = _chat_answer_turn(user_id, doc, question, client_id, history, now=now, started=started)
    except ChatRefused as refusal:
        _chat_release(user_id, client_id, counted=refusal.counted, now=now, read=reached_read,
                      cooloff=_chat_cooloff(refusal.code, now) if reached_read else None)
        raise
    except InboxOffline:
        _chat_release(user_id, client_id, counted=False, now=now, read=reached_read)
        raise ChatRefused(CHAT_OFFLINE) from None
    except Exception:
        _chat_release(user_id, client_id, counted=False, now=now, read=reached_read)
        raise
    used = begun.used + 1
    try:
        stored = firestore_repo.finish_inbox_chat_turn(
            user_id, client_id=client_id, turn=turn, counted=True, now=now, read=True)
        used = int(stored.get("used") or used) if stored else used
    except Exception:  # noqa: BLE001 — the answer is real and paid for: she gets it
        logger.exception("a12 chat: an answer for user %s was made but not stored; it is not in her history",
                         user_label(user_id))
    return ChatReply(
        body={"turn": _chat_wire_turn(turn), "limits": _chat_limits(used, now), "replayed": False},
        kind=turn["answer"]["kind"], cites=len(turn["answer"]["citations"]),
        seconds=time.monotonic() - started, usage=usage, replayed=False,
    )


def _chat_ask_id(user_id: str, client_id: str) -> str:
    """The ask a report files, named by what makes it unique — her and the
    message the panel made once — so a retry names the same ask."""
    return hashlib.sha256(f"{user_id}:chat-report:{client_id}".encode()).hexdigest()[:32]


def chat_ref(ask_id: str) -> str:
    """The reference she is shown: ``A12-`` and the ask id's first six characters."""
    return CHAT_REF_PREFIX + str(ask_id)[:6].upper()


def _chat_health(user_id: str, now: datetime) -> str:
    """One operational line for the team, from her connection document:
    codes, ages and switches only — never an address, a subject or a word
    of mail. A defect here is a line that says so, never a lost report."""
    try:
        doc = firestore_repo.get_inbox_connection(user_id) or {}
        sheet = doc.get("sheet") or {}
        last_poll = doc.get("last_poll") or {}
        read_at = _parse_iso(last_poll.get("at"))
        age = f"{max(0, int((now - read_at).total_seconds() // 60))}m ago" if read_at else "never"
        read_ok = {True: "ok", False: "failed"}.get(last_poll.get("ok"), "none")
        breaker = _breaker_open_until(doc)
        focus = ",".join(
            f"{tab.key}:{_focus_record(doc, tab.key).get('state') or 'none'}" for tab in focus_tabs.TABS)
        return "; ".join((
            f"gmail={'connected' if (doc.get('gmail') or {}).get('connected') else 'not connected'}",
            f"sheet={sheet.get('check') or 'none'}",
            f"last_read={read_ok} {age}",
            f"backfill={(doc.get('backfill') or {}).get('state') or 'none'}",
            f"worktree={sheet.get('worktree') or 'none'}",
            f"focus={focus}",
            f"sorter={_sorter_mode(user_id)}",
            f"closer={'on' if _switch_covers(CLOSER_SWITCH, user_id) else 'off'}",
            f"sheet_breaker={'open' if breaker is not None and now < breaker else 'closed'}",
        ))
    except Exception:  # noqa: BLE001 — see the docstring
        logger.exception("a12 chat: the health line for user %s could not be read", user_label(user_id))
        return "health: could not be read (logged)"


def chat_report(user_id: str, text: str, client_id: str, *, sender, now: datetime | None = None) -> ChatReported:
    """``POST /api/inbox/chat/reports``: her problem report to the team, as
    she wrote it. No model call — it works while answers are paused or her
    questions are used up.

    One transaction replays a report already stored for this ``client_id``,
    refuses a second report in flight (``busy``) or one past the day's
    :data:`CHAT_TICKET_CAP` (``ticket_cap``), or takes the report hold. The
    ask is written with ``create()`` under an id derived from (her,
    ``client_id``): a retry after a lost answer finds it filed and says so
    once — the WARNING line the alert policy matches is logged only by the
    request that wrote it. A failed write is ``ticket_not_saved`` and stores
    nothing. ``sender`` is called — once, only when the ask is written — for
    the ask's ``from``."""
    _chat_require_on(user_id)
    note = _chat_text(text)
    now = now or _utcnow()
    begun = firestore_repo.begin_inbox_chat_turn(
        user_id, client_id=client_id, now=now, cap=CHAT_TICKET_CAP, kind=firestore_repo.CHAT_REPORT)
    if begun.outcome == firestore_repo.CHAT_REPLAY:
        turn = _chat_wire_turn(begun.turn or {})
        return ChatReported(
            body={"turn": turn, "tickets_left": max(0, CHAT_TICKET_CAP - begun.tickets_today), "replayed": True},
            ref=str((turn.get("ticket") or {}).get("ref") or ""), filed=False, replayed=True,
        )
    if begun.outcome == firestore_repo.CHAT_BUSY:
        raise ChatRefused(CHAT_BUSY, _CHAT_REPORT_BUSY)
    if begun.outcome == firestore_repo.CHAT_CAP:
        raise ChatRefused(CHAT_TICKET_CAP_CODE, resets_at=_chat_resets(now))

    ask_id = _chat_ask_id(user_id, client_id)
    turn_id = _chat_turn_id()
    try:
        fields = {
            "where": CHAT_WHERE_PREFIX + _chat_clean(note, CHAT_WHERE_CHARS),
            "note": note,
            "health": _chat_health(user_id, now),
        }
        try:
            ask = firestore_repo.create_ask(
                kind="issue", fields=fields, sender=sender(), page=CHAT_PAGE, ask_id=ask_id,
                extra={"source": CHAT_ASK_SOURCE, "turn_id": turn_id, "client_id": client_id},
                expire_at=now + timedelta(days=CHAT_TICKET_TTL_DAYS),
            )
            filed = True
        except firestore_repo.AskExists as exc:
            ask, filed = exc.doc, False
    except Exception:  # noqa: BLE001 — the reason to the log, the fact to her
        logger.warning("a12 chat: a report from user %s was not saved", user_label(user_id), exc_info=True)
        _chat_release(user_id, client_id, counted=False, now=now, kind=firestore_repo.CHAT_REPORT)
        raise ChatRefused(CHAT_TICKET_NOT_SAVED) from None
    if filed:
        logger.warning("a12 chat ticket filed: ask=%s user=%s", ask_id, user_label(user_id))
    else:
        logger.info("a12 chat: report ask=%s of user %s was already filed; not announced again",
                    ask_id, user_label(user_id))
    turn = {
        "id": str(ask.get("turn_id") or turn_id), "client_id": client_id, "at": _chat_moment(now),
        "kind": firestore_repo.CHAT_REPORT, "question": {"text": note}, "answer": None,
        "ticket": {"ref": chat_ref(ask_id), "filed_at": str(ask.get("created_at") or _chat_moment(now))},
    }
    tickets = begun.tickets_today + 1
    try:
        stored = firestore_repo.finish_inbox_chat_turn(
            user_id, client_id=client_id, turn=turn, counted=True, now=now, kind=firestore_repo.CHAT_REPORT)
        tickets = int(stored.get("tickets_today") or tickets) if stored else tickets
    except Exception:  # noqa: BLE001 — it IS filed: the team has it; only her history missed it
        logger.exception("a12 chat: report ask=%s of user %s is filed but not in her history",
                         ask_id, user_label(user_id))
    return ChatReported(
        body={"turn": _chat_wire_turn(turn), "tickets_left": max(0, CHAT_TICKET_CAP - tickets),
              "replayed": False},
        ref=turn["ticket"]["ref"], filed=filed, replayed=False,
    )
