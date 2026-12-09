"""The Sheets writes, with the hub's own identity (ADC on the spreadsheets
scope). She shares her sheet with the service account as an editor; the hub
never holds her Google identity for Sheets.

What this module never does on the Inbox tab: delete, or write outside the
agent's columns A:I (the header row is the one exception, written once and
repaired only in A:I). Her Status and Notes columns are hers —
:func:`read_inbox` reads them, nothing writes them. Rows are found again
through the hidden Message ID column — the reconciliation key — never by
remembered row numbers, because she reorders freely: :func:`write_rows` reads
where every row is immediately before it writes, and writes in one batch.

New rows are INSERTED, newest first (``sheet_layout.place``), never written
over anything. And the tab is sorted exactly once per sheet
(:func:`_order_once`), whole rows with every column of hers, to bring a sheet
from before that rule into the same order; a marker on the sheet records it
— written only after the tab was read back and found in order — and after
that her row order is hers again. A tab the sort cannot put right is left as
it is, with the reason recorded for the panel, and mail goes on landing. A
tab she keeps a basic filter on is not sorted at all and is not a defect:
the state is ``filtered``, the note is neutral, and nothing is retried
(:func:`_put_in_order`). No request this module sends on the Inbox tab
touches a filter: rows are inserted and moved inside its range, cells are
addressed by the row their Message ID is on, and the one request that would
move rows around a filter — ``sortRange`` — is the one that is not sent.

A batch that moves rows is sent ONCE (:func:`_send_once`), never retried as
it stands: the same insert applied twice writes over another message's row.
When the answer does not arrive, the sheet is asked whether the batch is on
it (its stamp, ``sheet_layout.rows_stamp``), and the write is planned again
from what the sheet then holds. The stamp also makes Sheets itself refuse
the second of two batches planned from one reading of the tab.

Upcoming and Worktree are different in kind: they are the agent's own views,
with no cell of hers in them, so their headers are rewritten whole and
Worktree's body is replaced on every build. A tab named Worktree that the
agent did not create is hers, is detected by the absence of its marker, and
is never written to at all.

The Dashboard (``dashboard.py``) is the agent's fourth tab and its own
view: made whole in one atomic batch, found again by its marker whatever she
calls it, never written when a tab of that name is hers, and its formulas
read in the same header read set-up already makes — so a healthy Dashboard
costs the hourly check no call — and rewritten only where they differ.
Today's plan reaches it through :func:`write_plan`, text only, addressed by
sheet id.

The focus tabs (``focus_tabs.py`` — "Act within 3 days", "Long-term") are the agent's
too, and only made when set-up is asked for them: each made whole in one
atomic batch, found again by its marker, never recreated once she deletes it,
never written when a tab of that title is hers (:func:`_focus_once`). Their
content reaches them through :func:`write_views` — text only, addressed by
sheet id, and in the SAME batch as the Worktree's body when both changed, so
a build costs one write call. That function refuses, before anything is sent,
any request that is not cell text on a tab it was told is the agent's own
view: nothing it sends can reach the Inbox tab.

One structural write exists: a sheet still in the first release's layout
(no Action column) gets the column INSERTED in place, with its header, in
one atomic ``batchUpdate`` — every existing cell, hers included, shifts
right intact. Nothing is ever written to a sheet whose row 1 does not
match the current layout: :func:`id_rows` and :func:`write_rows` check it
and raise :class:`LayoutMismatch` instead.

Before the first write to any sheet — and again on every re-check — the hub
proves the sheet is the CALLER's: Drive metadata, read as the service
account, must list the caller's signed-in address as an owner or as a
``writer``/``owner`` user permission (:func:`caller_may_edit`). The service
account can edit every sheet anyone ever shared with it, and sheet ids are
not secrets, so "the hub can edit it" proves nothing about who asked.

Values are written ``RAW``. ``USER_ENTERED`` would evaluate a subject line
that starts with ``=`` as a formula, and subject lines are third-party text.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Protocol

from app.services.google_http import (
    _RETRY_ATTEMPTS, _RETRY_BACKOFF_SECONDS, _is_transient, cached_credentials,
    current_deadline, execute_with_retry, refresh_if_stale, timed_http,
    within_deadline,  # noqa: F401 — re-exported: pipeline.fire enters it
)

from . import dashboard, focus_tabs, offline, refuse_if_offline, sheet_style, work_views
from .sheet_layout import (
    AGENT_COLUMNS, CATEGORY_LABELS, COL_ACTION, COL_CATEGORY, COL_DATE, COL_MESSAGE_ID, COL_NOTES,
    COL_STATUS, DATE_RANGE, FOCUS_MARKER_PREFIX, HEADER_CURRENT, HEADER_EMPTY, HEADER_LEGACY, HEADERS,
    INBOX_HEADER_RANGE, INBOX_ROWS_RANGE, INBOX_TAB, LAST_AGENT_COL, LAST_COL, MESSAGE_ID_RANGE,
    MIGRATION_INSERTS, ORDER_VERSION, STATUS_OPTIONS, UPCOMING_FORMULA, UPCOMING_HEADERS,
    UPCOMING_TAB, WORKTREE_HEADER_RANGE, WORKTREE_HEADERS, WORKTREE_MARKER_KEY,
    WORKTREE_ROWS_RANGE, WORKTREE_TAB, column_letter, first_out_of_order, header_state,
    filtered_note, insert_requests, is_newest_first, landed, order_marker_requests, order_note,
    place, pushed, rows_sequence, rows_stamp, rows_stamped_by, same_formula, sort_blocker,
    sort_requests, unrecorded_note, update_requests, vertical_merges,
)
from .triage import NEEDS_REVIEW

logger = logging.getLogger("agentos.inbox.sheets")

#: Socket deadline for each Sheets call — see ``app.services.google_http``.
SHEETS_TIMEOUT_SECONDS = 30
WRITE_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
#: Read-only Drive METADATA — owners and permissions, never file content.
DRIVE_METADATA_SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"
#: Socket deadline for the one Drive metadata call per check.
DRIVE_TIMEOUT_SECONDS = 30

CHECK_OK = "ok"
CHECK_NOT_FOUND = "not_found"
CHECK_NOT_SHARED = "not_shared"
CHECK_NOT_EDITABLE = "not_editable"
#: The hub can reach the sheet, but Drive does not show the caller as its
#: owner or an editor (or the permissions could not be read). Nothing written.
CHECK_NOT_YOURS = "not_yours"
#: The sheet is Marketing Research's tracker or one of its connected sources.
#: Decided in ``pipeline`` (it owns the cross-agent read); nothing written.
CHECK_MR_SOURCE = "mr_source"
#: Roles that let a person edit a Drive file.
_EDIT_ROLES = frozenset({"writer", "owner"})

class SheetsUnavailable(RuntimeError):
    """A Sheets call could not be completed, or was refused for a reason that
    is not one of the panel's check words. The message never carries the
    spreadsheet id or a request URL — it reaches ``last_poll`` and the cron
    envelope."""


class LayoutMismatch(SheetsUnavailable):
    """Row 1 of Inbox is not the current layout, so a positional write could
    land in the wrong columns. Nothing is written; the fire re-runs set-up
    (which migrates a legacy sheet) and reads again."""


class SheetsRefused(SheetsUnavailable):
    """Google answered a Sheets or Drive call with a non-transient HTTP
    status. ``status`` lets :func:`check` map 403/404 to the panel's words;
    everyone else can treat it as the :class:`SheetsUnavailable` it is.

    ``detail`` is Google's own sentence for the refusal ("There is a vertical
    merge at K3:K4"), with nothing in it that names the sheet. It is not part
    of ``str()``: only a caller that means to show it reads it."""

    def __init__(self, message: str, *, status: int | None, detail: str = ""):
        super().__init__(message)
        self.status = status
        self.detail = detail


class SheetsUnsure(SheetsUnavailable):
    """A batch was sent and no answer came back — a timeout, a reset, a 5xx.
    It may have been applied. Never an instruction to send it again: the
    sheet is asked first."""


class SheetsUnreachable(SheetsUnavailable):
    """Google Sheets (or Drive, for the check) could not be reached at all:
    every attempt the shared retry made timed out or came back 5xx/429. Not a
    refusal and not a layout problem — those say something about the sheet;
    this says something about the path to Google. The fire's circuit breaker
    (``pipeline``) counts exactly this class, and nothing else."""


# The fire's absolute deadline (a ``time.monotonic()`` value) for every Sheets
# and Drive call is ``within_deadline`` / ``current_deadline``, imported above
# from ``app.services.google_http`` (moved there 2026-12-01 so the Gmail reads
# honour the same one) and re-exported here under the names the pipeline and
# the tests have always used. ``None`` outside a fire: the shared retry
# behaves as it always has.


class Hold(Protocol):
    """The fire's lease, as the writer needs it. Both raise — the fire's own
    exception, which is not a :class:`SheetsUnavailable` — when the lease is
    no longer this fire's; nothing is sent after that."""

    def prove(self) -> None:
        """Ask the store: is the lease still this fire's? Extend it."""

    def cover(self, seconds: float) -> None:
        """Make sure the lease lasts ``seconds`` more, extending it if not."""


#: What set-up did about the sheet's look (see ``sheet_style``). Recorded on
#: the connection doc, so a refused formatting pass is on the record, not
#: only in a log line.
FORMAT_APPLIED = "applied"
FORMAT_ALREADY = "already"
FORMAT_FAILED = "failed"
#: The one-time Midnight restyle of an existing sheet (:func:`_theme_once`).
THEME_APPLIED = "applied"
THEME_ALREADY = "already"
THEME_FAILED = "failed"

#: What set-up did about the Inbox tab's row order (see :func:`_order_once`).
#: ``applied``: found newest first on this pass, sorted if it had to be, and
#: marked. ``already``: the marker says it was done before. ``pending``: not
#: done yet, and this pass was not asked to — only a poll, which holds the
#: connection's lease, may move rows. ``blocked``: a poll tried and the tab
#: could not be put in order; the note says why, the tab is as it was, mail
#: still lands, and the sort is tried again after :data:`ORDER_RETRY_SECONDS`.
#: ``filtered``: she keeps a basic filter on the tab. Not a defect and not
#: retried: the sort is not run (Sheets sorts around the rows a filter hides,
#: and a rewrite would move her hidden rows out from under the filter), mail
#: lands at the top, the note is neutral, and the pipeline looks again at
#: most daily (``pipeline.FILTER_RECHECK_SECONDS``) or when she re-checks.
ORDER_APPLIED = "applied"
ORDER_ALREADY = "already"
ORDER_PENDING = "pending"
ORDER_BLOCKED = "blocked"
ORDER_FILTERED = "filtered"
#: The answers that mean the sheet is in newest-first order.
ORDER_SETTLED = frozenset({ORDER_APPLIED, ORDER_ALREADY})
#: How long after a blocked attempt the next one is made. An hour: the same
#: beat as the sheet re-check the fire already makes, so a blocked sheet costs
#: two reads an hour and nothing on the fires in between.
ORDER_RETRY_SECONDS = 3600
_ORDER_RETRY_WORDS = "every hour"

#: Times one write is planned and sent before the fire gives up on it. A
#: second or third pass happens only after an answer that did not arrive or
#: a batch Sheets refused because another had landed first.
WRITE_ATTEMPTS = 3
#: Waits between those passes.
WRITE_BACKOFF_SECONDS = (1.0, 3.0)
#: What the lease must still have left when a row batch is sent: the socket
#: deadline of the call, and room for the answer to be acted on.
SEND_COVER_SECONDS = SHEETS_TIMEOUT_SECONDS + 15.0
#: The same for a write that goes through the shared retry (:func:`_run`):
#: every attempt's deadline, and the waits between them.
RETRIED_COVER_SECONDS = (
    _RETRY_ATTEMPTS * SHEETS_TIMEOUT_SECONDS + sum(_RETRY_BACKOFF_SECONDS) + 15.0
)

#: The Worktree tab is the agent's: it created it and may rewrite it.
WORKTREE_OURS = "ours"
#: The sheet already had a tab called Worktree that the agent did not create.
#: It is hers. Nothing is ever written to it, nothing is styled on it, and the
#: connection document records this so the panel can say why the tab is empty.
WORKTREE_CLAIMED = "claimed"


@dataclass(frozen=True)
class FocusResult:
    """What set-up found or did about one focus tab. ``state`` is one of
    ``focus_tabs.OURS / CLAIMED / DELETED / FAILED``; the sheet id is given
    only with ``ours``."""

    key: str
    state: str
    sheet_id: int | None = None
    #: The tab was made on this pass, so it holds no build yet.
    created: bool = False


@dataclass(frozen=True)
class WorkWanted:
    """One work tab set-up is asked about (``work_views.Item``, reduced to
    what set-up needs). ``title`` is her name for it in the panel; ``state``
    is the panel entry's as the caller read it; ``recorded`` is the title the
    agent last wrote or saw on the sheet (``work_tabs[id].title``), "" when
    it holds none — a tab whose title differs from it was renamed by HER, in
    Sheets."""

    id: str
    title: str
    state: str
    recorded: str = ""


@dataclass(frozen=True)
class WorkResult:
    """What set-up found or did about one work tab. ``state`` is one of
    ``work_views.OURS / DELETED / CLAIMED / FAILED`` — or the panel entry's
    own state, untouched, for a tab set-up was not to make (off, deleted).
    ``title`` is the tab's title on the sheet now (ours only): after a
    rename from the panel, her new name; after she renamed it in Sheets,
    hers (``adopted``)."""

    id: str
    state: str
    sheet_id: int | None = None
    title: str = ""
    created: bool = False
    renamed: bool = False
    adopted: bool = False
    #: A sentence for the panel when a rename could not be made; "" otherwise.
    error: str = ""


#: Why a rename she asked for was not made: another tab has that title.
WORK_RENAME_TAKEN = (
    "Your sheet already has a tab with that name, so the agent kept the old one. "
    "Choose another name in Agent Hub."
)
#: Why a rename she asked for was not made: Sheets refused it or did not answer.
WORK_RENAME_FAILED = "The agent could not rename this tab in your sheet; it tries again later."


@dataclass(frozen=True)
class Setup:
    """What one set-up pass did beyond proving the sheet is writable."""

    formatting: str
    worktree: str
    #: The Worktree tab's sheet id when it is the agent's; ``None`` when hers.
    worktree_sheet_id: int | None = None
    #: One of the ORDER_* values.
    ordering: str = ORDER_PENDING
    #: The sentence for the panel: why the tab is not in order (``blocked``)
    #: or that her filter is being left alone (``filtered``); "" otherwise.
    ordering_note: str = ""
    #: One of ``dashboard.OURS / CLAIMED / FAILED / OFF``; "" when not looked at.
    dashboard: str = ""
    #: The Dashboard tab's sheet id when it is the agent's; ``None`` otherwise.
    dashboard_sheet_id: int | None = None
    #: The tab was (re-)created on this pass, so it holds no plan yet.
    dashboard_created: bool = False
    #: One entry per work tab set-up was asked about; empty when it was not.
    work: tuple[WorkResult, ...] = ()
    #: The spreadsheet's own time zone (``properties.timeZone``), as Google
    #: names it; "" when the read did not carry one.
    time_zone: str = ""
    #: One entry per focus tab set-up was asked for; empty when it was not.
    focus: tuple[FocusResult, ...] = ()
    #: ``(title, sheet id)`` of every tab, from the metadata read set-up makes
    #: anyway, plus the tabs it created itself before the Dashboard. For the
    #: work tabs' "a tab with that title is already in your sheet" rule.
    tab_titles: tuple[tuple[str, int], ...] = ()
    #: The Midnight restyle of an existing sheet (``INBOX_THEME``): one of the
    #: THEME_* values; "" when it was not asked for.
    theme: str = ""
    #: The sheet wears Midnight (new, already themed, or restyled on this
    #: pass): the focus tabs' content is written in it.
    themed: bool = False
    #: The S7 upgrade of the page tabs of a sheet in Midnight at an older
    #: revision (:func:`_pages_once`): one of the THEME_* values; "" when the
    #: sheet did not need it.
    pages: str = ""


@dataclass(frozen=True)
class DashboardResult:
    """What set-up did about the Dashboard tab."""

    state: str
    sheet_id: int | None = None
    created: bool = False


@dataclass(frozen=True)
class SheetCheck:
    status: str  # one of the CHECK_* values
    title: str
    #: One of the FORMAT_* values when set-up ran; "" otherwise. Not part of
    #: equality: it is a report on the pass, not on the sheet's standing.
    formatting: str = field(default="", compare=False)
    #: ``ours`` / ``claimed`` when set-up ran; "" otherwise. Same reason.
    worktree: str = field(default="", compare=False)
    #: One of the ORDER_* values when set-up ran; "" otherwise. Same reason.
    ordering: str = field(default="", compare=False)
    #: The sentence for the panel when ``ordering`` is ``blocked`` or
    #: ``filtered``; "" otherwise.
    ordering_note: str = field(default="", compare=False)
    #: The Dashboard's standing, its sheet id, whether this pass made it, and
    #: the spreadsheet's time zone — set-up's report, like ``worktree``.
    dashboard: str = field(default="", compare=False)
    dashboard_sheet_id: int | None = field(default=None, compare=False)
    dashboard_created: bool = field(default=False, compare=False)
    time_zone: str = field(default="", compare=False)
    #: The work tabs set-up was asked about, one :class:`WorkResult` each.
    work: tuple[WorkResult, ...] = field(default=(), compare=False)
    #: The Worktree tab's sheet id when it is the agent's. The pipeline
    #: remembers which tab it last filled by it: a tab made again is empty
    #: however unchanged its content is.
    worktree_sheet_id: int | None = field(default=None, compare=False)
    #: The focus tabs set-up was asked for, one :class:`FocusResult` each.
    focus: tuple[FocusResult, ...] = field(default=(), compare=False)
    #: ``(title, sheet id)`` of every tab (:attr:`Setup.tab_titles`); empty
    #: for every answer that is not ``ok``, which has no standing to say.
    tab_titles: tuple[tuple[str, int], ...] = field(default=(), compare=False)
    #: The Midnight restyle's answer (asked only for a user ``INBOX_THEME``
    #: covers) and whether the sheet wears Midnight — set-up's report.
    theme: str = field(default="", compare=False)
    themed: bool = field(default=False, compare=False)


def service(timeout: float = SHEETS_TIMEOUT_SECONDS):
    """The Sheets client. ``timeout`` is its socket deadline per call; only a
    best-effort write that must never hold anything up passes a shorter one."""
    refuse_if_offline("Google Sheets")
    from googleapiclient.discovery import build

    creds = cached_credentials([WRITE_SCOPE])
    return build("sheets", "v4", http=timed_http(creds, timeout), cache_discovery=False)


def service_account_email() -> str:
    """The identity she must share the sheet with, read off the credentials
    — the key file's ``client_email`` locally, the attached identity on Cloud
    Run (which reports itself only after a refresh). Never hardcoded. An
    empty string means it could not be resolved, and the log says why."""
    if offline():
        return ""
    try:
        creds = cached_credentials([WRITE_SCOPE])
        email = str(getattr(creds, "service_account_email", "") or "")
        if not email or email == "default":
            refresh_if_stale(creds)
            email = str(getattr(creds, "service_account_email", "") or "")
    except Exception as exc:  # noqa: BLE001 — reported, not raised: status must render
        logger.error("a12: could not resolve the hub's service-account identity: %s", exc)
        return ""
    return "" if email == "default" else email


def _status_of(exc: BaseException) -> int | None:
    return getattr(getattr(exc, "resp", None), "status", None)


def drive_service():
    """Drive v3 on the metadata-only scope, for :func:`caller_may_edit`."""
    refuse_if_offline("Google Drive")
    from googleapiclient.discovery import build

    creds = cached_credentials([DRIVE_METADATA_SCOPE])
    return build(
        "drive", "v3", http=timed_http(creds, DRIVE_TIMEOUT_SECONDS), cache_discovery=False
    )


def _cause_of(exc: BaseException | None) -> str:
    """A cause that names no resource: an HTTP status or an exception class.
    ``str(HttpError)`` embeds the request URL, which carries the spreadsheet
    id — that must not reach the panel or the scheduler's logs."""
    status = _status_of(exc) if exc is not None else None
    if status is not None:
        return f"HTTP {status}"
    if isinstance(exc, TimeoutError):
        return "timed out"
    return type(exc).__name__ if exc is not None else "unknown"


#: Anything long enough to be a spreadsheet id. Google's refusals do not
#: carry one, and this makes sure of it.
_ID_LIKE = re.compile(r"[A-Za-z0-9_-]{25,}")
_REQUEST_PATH = re.compile(r"^Invalid requests\[\d+\]\.\w+: ")


def _detail_of(exc: BaseException) -> str:
    """Google's sentence for a refusal, out of the response body — never
    ``str(HttpError)``, which embeds the request URL."""
    try:
        body = json.loads(bytes(getattr(exc, "content", b"") or b"").decode("utf-8", "replace"))
        message = str((body.get("error") or {}).get("message") or "")
    except (ValueError, AttributeError, TypeError):
        return ""
    message = _REQUEST_PATH.sub("", " ".join(message.split()))
    return _ID_LIKE.sub("(id)", message)[:300]


def _refused(exc: BaseException, *, what: str, service: str) -> SheetsRefused:
    status = _status_of(exc)
    return SheetsRefused(
        f"{service} {what} was refused: HTTP {status}", status=status, detail=_detail_of(exc)
    )


def _run(request, *, what: str, service: str = "Sheets", attempt_seconds: float | None = None):
    """``execute`` with the shared retry, and every failure mapped to this
    module's exceptions — callers never see a raw ``HttpError`` (the same
    contract as ``gmail_client._run``), and no message names the sheet.

    For reads, and for writes that say the same thing however often they are
    sent. A batch that moves rows goes through :func:`_send_once`.
    ``attempt_seconds`` is the socket deadline of the client the request was
    built on, when it is not the service's usual one — the retry then plans
    around the real figure."""
    from googleapiclient.errors import HttpError

    if attempt_seconds is None:
        attempt_seconds = DRIVE_TIMEOUT_SECONDS if service == "Drive" else SHEETS_TIMEOUT_SECONDS
    try:
        return execute_with_retry(
            request, what=f"{service} {what}", unavailable=SheetsUnreachable,
            deadline=current_deadline(), attempt_seconds=attempt_seconds,
        )
    except HttpError as exc:
        raise _refused(exc, what=what, service=service) from exc
    except SheetsUnreachable as exc:
        attempts = int(getattr(exc, "attempts", _RETRY_ATTEMPTS))
        noun = "attempt" if attempts == 1 else "attempts"
        tail = "; stopped before the fire's deadline" if getattr(exc, "deadline_hit", False) else ""
        raise SheetsUnreachable(
            f"{service} {what} failed after {attempts} {noun} ({_cause_of(exc.__cause__)}{tail})"
        ) from exc.__cause__


def _send_once(request, *, what: str, service: str = "Sheets"):
    """``execute`` exactly once. A refusal is :class:`SheetsRefused` — Sheets
    applied none of the batch. No answer is :class:`SheetsUnsure` — it may
    have applied all of it — and the caller asks the sheet which."""
    from googleapiclient.errors import HttpError

    try:
        return request.execute()
    except Exception as exc:  # noqa: BLE001 — sorted into the two kinds below
        if _is_transient(exc):
            raise SheetsUnsure(
                f"{service} {what} got no answer ({_cause_of(exc)}); it may have been applied"
            ) from exc
        if isinstance(exc, HttpError):
            raise _refused(exc, what=what, service=service) from exc
        raise


# --------------------------------------------------------------------------- #
# Check and set up
# --------------------------------------------------------------------------- #

def check(
    spreadsheet_id: str, *, caller_email: str, svc=None, drive=None, reorder: bool = False,
    hold: Hold | None = None, ordering_known: str = "", focus: tuple[str, ...] = (),
    work: tuple[WorkWanted, ...] = (),
    theme: bool = False,
) -> SheetCheck:
    """Is this the caller's sheet, and can the hub see and edit it?

    In order, and nothing is written until the third step:

    1. The metadata read answers ``not_found`` and ``not_shared``.
    2. Drive answers ``not_yours`` unless it shows ``caller_email`` as an
       owner or editor (:func:`caller_may_edit`, fail-closed).
    3. The set-up writes answer ``not_editable``.

    Anything else the API refuses is :class:`SheetsUnavailable` with the
    status. ``ok`` means the sheet is also set up, since the same writes
    prove both. The title is returned only with ``ok``: for any other answer
    the caller has not shown the sheet is theirs, so its name is not theirs
    to read either.

    ``reorder`` lets set-up run the one-time newest-first sort. Only a poll
    passes it: a poll holds the connection's lease — ``hold``, proved before
    the rows are moved — so no other write of the agent's can be half-way
    through the rows while they move. A sort that could not be done is not a
    failed check: the answer is still ``ok``, with ``ordering`` ``blocked``
    and the reason in ``ordering_note``.

    ``ordering_known`` is what the caller's record already says about the
    tab's order and does not want re-examined this pass — today only
    :data:`ORDER_FILTERED`. With it, set-up reads nothing about the rows and
    answers that state again; the pipeline owns how long a filtered answer
    stands before it is looked at afresh.

    ``focus`` names the focus tabs (``focus_tabs.Tab.key``) the caller's
    switch allows for this user. Empty — the default — and set-up neither
    looks for one nor makes one. ``work`` is the same for her work tabs
    (:func:`_work_once`).

    ``theme`` (``INBOX_THEME``) restyles an existing classic sheet in
    Midnight, once. A NEW sheet is made in Midnight whatever it says. Off by
    default: then an existing sheet's set-up is exactly what it always was."""
    svc = svc or service()
    try:
        meta = _metadata(spreadsheet_id, svc)
    except SheetsRefused as exc:
        if exc.status == 404:
            return SheetCheck(CHECK_NOT_FOUND, "")
        if exc.status == 403:
            return SheetCheck(CHECK_NOT_SHARED, "")
        raise
    if not caller_may_edit(spreadsheet_id, caller_email, drive=drive):
        return SheetCheck(CHECK_NOT_YOURS, "")
    title = str((meta.get("properties") or {}).get("title") or "")
    try:
        done = setup(
            spreadsheet_id, svc=svc, meta=meta, reorder=reorder, hold=hold,
            ordering_known=ordering_known, focus=focus, **({"work": work} if work else {}),
            **({"theme": True} if theme else {}),
        )
    except SheetsRefused as exc:
        if exc.status == 403:
            return SheetCheck(CHECK_NOT_EDITABLE, "")
        raise
    return SheetCheck(
        CHECK_OK, title, done.formatting, done.worktree, done.ordering, done.ordering_note,
        dashboard=done.dashboard, dashboard_sheet_id=done.dashboard_sheet_id, work=done.work,
        dashboard_created=done.dashboard_created, time_zone=done.time_zone,
        worktree_sheet_id=done.worktree_sheet_id, focus=done.focus, tab_titles=done.tab_titles,
        theme=done.theme, themed=done.themed or done.theme in (THEME_APPLIED, THEME_ALREADY),
    )


def caller_may_edit(spreadsheet_id: str, caller_email: str, *, drive=None) -> bool:
    """Does Drive show ``caller_email`` as an owner of the file, or as a
    ``user`` permission with role ``writer``/``owner``? Case-insensitive.

    Fail-closed on missing information: no caller address, a permissions
    list Drive did not return (a shared-drive file, or a sharing setting
    that hides it from editors), or Drive answering 404 (the service account
    cannot see the file through Drive) are all ``False``. A 403 or an outage
    is not an answer about ownership, so it is raised as
    :class:`SheetsUnavailable` — the check fails loudly and writes nothing."""
    wanted = str(caller_email or "").strip().lower()
    if not wanted:
        return False
    drive = drive or drive_service()
    try:
        meta = _run(
            drive.files().get(
                fileId=spreadsheet_id,
                fields="owners(emailAddress),permissions(emailAddress,role,type)",
                supportsAllDrives=True,
            ),
            what="permission lookup",
            service="Drive",
        )
    except SheetsRefused as exc:
        if exc.status == 404:
            return False
        raise
    permissions = meta.get("permissions")
    if not isinstance(permissions, list):
        logger.warning("a12: Drive returned no permission list for a sheet check; refusing")
        return False
    owners = {
        str(o.get("emailAddress") or "").strip().lower()
        for o in meta.get("owners") or [] if isinstance(o, dict)
    }
    if wanted in owners:
        return True
    return any(
        isinstance(p, dict)
        and p.get("type") == "user"
        and p.get("role") in _EDIT_ROLES
        and str(p.get("emailAddress") or "").strip().lower() == wanted
        for p in permissions
    )


def _metadata(spreadsheet_id: str, svc) -> dict:
    return _run(
        svc.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            # developerMetadata carries the "formatted" marker: reading it
            # here keeps the hourly re-check at the calls it already made.
            # The time zone is the sheet's own: "morning" for the daily plan
            # is when it is morning where TODAY() is evaluated.
            # The locale decides whether the Dashboard's comma formulas can
            # be entered at all (``dashboard.comma_locale``).
            fields="properties.title,properties.timeZone,properties.locale,sheets.properties,"
                   "developerMetadata(metadataId,metadataKey,metadataValue)",
        ),
        what="metadata",
    )


@dataclass(frozen=True)
class ViewsStanding:
    """What one look at the sheet says about the agent's view tabs."""

    #: Every sheet id the spreadsheet has now.
    present: frozenset
    #: ``{focus tab key: (focus_tabs.OURS | DELETED | CLAIMED | ABSENT, sheet id)}``.
    focus: dict
    #: ``{work tab id: (work_views.OURS | DELETED, sheet id)}`` for every work
    #: tab marker on the sheet; a tab id with no marker is not in it.
    work: dict = field(default_factory=dict)


def views_standing(spreadsheet_id: str, *, svc=None) -> ViewsStanding:
    """Which of the agent's view tabs are on the sheet NOW: one read — the
    metadata set-up itself reads — and nothing written. For the one moment a
    view batch was refused whole (``pipeline._write_views``): a batch that
    names a sheet id she has deleted since the last hourly check is refused
    for every tab in it, and the caller sends it again without that one."""
    svc = svc or service()
    meta = _metadata(spreadsheet_id, svc)
    tabs = {
        str(s["properties"]["title"]): int(s["properties"]["sheetId"])
        for s in meta.get("sheets") or [] if s.get("properties")
    }
    return ViewsStanding(
        present=frozenset(tabs.values()),
        focus={tab.key: focus_tabs.standing(meta, tabs, tab) for tab in focus_tabs.TABS},
        work=work_views.marked(meta, tabs),
    )


def worktree_standing(meta: dict, tabs: dict[str, int]) -> tuple[str, int | None]:
    """``(WORKTREE_* state, sheet id)`` for the Worktree tab, decided before
    anything is created.

    No tab yet → it will be the agent's. A tab whose id the agent's marker
    names → still the agent's. A tab called Worktree that no marker names →
    HERS: she made it, or renamed something onto that name, and the agent
    neither writes nor styles it. The marker carries the sheet id rather than
    a bare "yes" for exactly that reason.

    Titles are unique whatever their case, so a tab called "worktree" or
    "WORKTREE" is looked at too — and is hers, marker or not: Sheets would
    refuse a "Worktree" beside it (until 2026-12-02 that refusal failed the
    whole check and stopped her mail), and the agent addresses its tab by
    the exact title."""
    title = next((t for t in tabs if dashboard.same_title(t, WORKTREE_TAB)), None)
    if title is None:
        return WORKTREE_OURS, None
    if title != WORKTREE_TAB:
        return WORKTREE_CLAIMED, None
    sheet_id = tabs[title]
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") == WORKTREE_MARKER_KEY:
            if str(entry.get("metadataValue") or "") == str(sheet_id):
                return WORKTREE_OURS, int(sheet_id)
    return WORKTREE_CLAIMED, None


def _worktree_marker_requests(meta: dict, sheet_id: int) -> list[dict]:
    """Claim a freshly created Worktree tab: drop any stale marker (she
    renamed or deleted the old tab), then record this one's id."""
    requests: list[dict] = [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") == WORKTREE_MARKER_KEY and entry.get("metadataId") is not None
    ]
    requests.append({"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": WORKTREE_MARKER_KEY,
        "metadataValue": str(sheet_id),
        "location": {"spreadsheet": True},
        "visibility": "DOCUMENT",
    }}})
    return requests


def setup(
    spreadsheet_id: str, *, svc=None, meta: dict | None = None, reorder: bool = False,
    hold: Hold | None = None, ordering_known: str = "", focus: tuple[str, ...] = (),
    work: tuple[WorkWanted, ...] = (),
    theme: bool = False,
) -> Setup:
    """Idempotent: the three tabs exist, row 1 carries the headers, row 1 is
    frozen, the Message ID column is hidden, Status has its dropdown, and
    Upcoming!A2 holds the current formula view — rewritten whenever what is
    stored differs, so a drifted view repairs itself on the next check. A
    legacy Inbox (no Action column) is migrated in place first. Re-running
    changes nothing that is already right; the layout write always happens
    and is what proves the hub can edit the sheet.

    The third tab is Worktree, added to an existing sheet without touching
    Inbox or Upcoming — unless the sheet already had a tab of that name that
    the agent did not create, which is hers (:func:`worktree_standing`): it is
    left exactly as it is, the state comes back as
    :data:`WORKTREE_CLAIMED`, and the connection document records it.

    Last, the look (:mod:`sheet_style`) — once: on a new, just-migrated or
    just-given-a-Worktree sheet, or one the marker says was never formatted at
    this version. A refused formatting pass never raises.

    After the Dashboard, the focus tabs named in ``focus``
    (:func:`_focus_once`) — none by default. Like the Dashboard they are a
    derived extra: nothing about them can fail the check.

    Very last, the row order (:func:`_order_once`) — once per sheet, and only
    when ``reorder`` is passed. A sort that could not be done never raises
    and never stops the mail: the tab is left in the order it was in, and
    the answer is ``blocked`` with the reason, which the connection document
    keeps for the panel.

    Raises :class:`SheetsRefused` with the status so :func:`check` can map
    a 403 to ``not_editable``. Only :func:`check` calls this, after the
    ownership proof."""
    svc = svc or service()
    meta = meta or _metadata(spreadsheet_id, svc)
    tabs = {
        str(s["properties"]["title"]): int(s["properties"]["sheetId"])
        for s in meta.get("sheets") or []
        if s.get("properties")
    }
    worktree_state, worktree_sheet_id = worktree_standing(meta, tabs)
    # The Dashboard is a derived extra: a defect of ours in it — here, in the
    # shared read or in ``_dashboard_once`` — costs the Dashboard this pass,
    # never the check, which would stop her mail. ``board`` is its answer, set
    # as soon as it is given up.
    board: DashboardResult | None = None
    dashboard_state, dashboard_id = dashboard.ABSENT, None
    dashboard_on = locale_ok = False
    wired = dashboard_range = None
    try:
        # Decided on the tabs as read, before anything is created: the marker
        # names the agent's tab whatever it is called now (``dashboard.standing``).
        dashboard_state, dashboard_id = dashboard.standing(meta, tabs)
        dashboard_on = dashboard.dashboard_enabled()
        # A ";"-locale sheet gets no Dashboard work at all: the comma formulas
        # cannot be entered there, and "repairing" working ones breaks them.
        locale_ok = dashboard.comma_locale((meta.get("properties") or {}).get("locale"))
        wired = dashboard.wired_ids(meta)
        if dashboard_on and locale_ok and dashboard_state == dashboard.OURS:
            title = dashboard.title_of(tabs, int(dashboard_id))
            dashboard_range = f"{dashboard.quote_tab(title)}!{dashboard.REPAIR_RANGE}"
    except Exception:  # noqa: BLE001 — see above
        board = _dashboard_defect(dashboard_state, dashboard_id)
    wanted = [INBOX_TAB, UPCOMING_TAB]
    if worktree_state == WORKTREE_OURS:
        wanted.append(WORKTREE_TAB)
    missing = [tab for tab in wanted if tab not in tabs]
    if missing:
        created = _run(
            svc.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": tab}}} for tab in missing]},
            ),
            what="tab creation",
        )
        for reply in created.get("replies") or []:
            props = (reply.get("addSheet") or {}).get("properties") or {}
            if props.get("title"):
                tabs[str(props["title"])] = int(props.get("sheetId") or 0)

    inbox_sheet_id = tabs[INBOX_TAB]
    worktree_created = worktree_state == WORKTREE_OURS and WORKTREE_TAB in missing
    if worktree_state == WORKTREE_OURS:
        worktree_sheet_id = tabs[WORKTREE_TAB]
    if worktree_state == WORKTREE_CLAIMED:
        logger.warning(
            "a12: this sheet already has a Worktree tab the agent did not create; "
            "it is left untouched and no worktree is written"
        )
    # Read first: the layout indexes below are for the CURRENT columns, so a
    # legacy sheet must be migrated in the same batch, ahead of them. The
    # Dashboard's cells ride in the same read (as formulas, like Upcoming!A2),
    # so the hourly formula repair costs no call of its own.
    asked = [
        INBOX_HEADER_RANGE, f"{UPCOMING_TAB}!A1:Z1", f"{UPCOMING_TAB}!A2",
        *([WORKTREE_HEADER_RANGE] if worktree_state == WORKTREE_OURS else []),
    ]

    def read_heads(ranges: list[str]) -> dict:
        return _run(
            svc.spreadsheets().values().batchGet(
                spreadsheetId=spreadsheet_id, ranges=ranges,
                valueRenderOption="FORMULA",  # A2 is compared as a formula, not its result
            ),
            what="header read",
        )

    dashboard_at = len(asked) if dashboard_range else None
    try:
        read = read_heads([*asked, dashboard_range] if dashboard_range else asked)
    except SheetsRefused as exc:
        if dashboard_range is None or exc.status != 400:
            raise
        # Sheets refuses the whole read for one range it cannot parse. Without
        # the Dashboard's, a refusal that remains is the other tabs' own.
        read = read_heads(asked)
        logger.warning(
            "a12: the Dashboard's cells could not be read (%s); it is not repaired on this "
            "check, and rows are still written", exc,
        )
        board, dashboard_at = DashboardResult(dashboard.OURS, dashboard_id), None
    ranges = read.get("valueRanges") or [{}, {}, {}]
    inbox_head = _first_row(ranges[0] if len(ranges) > 0 else {})
    upcoming_head = _first_row(ranges[1] if len(ranges) > 1 else {})
    upcoming_a2 = _first_row(ranges[2] if len(ranges) > 2 else {})
    worktree_head = _first_row(ranges[3] if worktree_state == WORKTREE_OURS and len(ranges) > 3 else {})
    dashboard_grid = (
        (ranges[dashboard_at] if len(ranges) > dashboard_at else {}).get("values") or []
        if dashboard_at is not None else []
    )

    state = header_state(inbox_head)
    requests: list[dict] = []
    if state == HEADER_LEGACY:
        requests += _migration_requests(inbox_sheet_id)
        logger.warning(
            "a12: migrating a legacy Inbox layout in place (inserting %s)",
            ", ".join(name for _, name in MIGRATION_INSERTS),
        )
    requests += _layout_requests(inbox_sheet_id)
    if worktree_created:
        requests += _worktree_marker_requests(meta, int(worktree_sheet_id or 0))
    _run(
        svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
        what="layout",
    )

    header_writes: list[dict] = []
    if state == HEADER_EMPTY:
        header_writes.append({"range": f"{INBOX_TAB}!A1:{LAST_COL}1", "values": [list(HEADERS)]})
    elif state not in (HEADER_CURRENT, HEADER_LEGACY):
        # Repair the agent's own header cells only; hers (J, K) are never touched.
        header_writes.append(
            {"range": f"{INBOX_TAB}!A1:{LAST_AGENT_COL}1", "values": [list(AGENT_COLUMNS)]}
        )
    if [c.strip() for c in upcoming_head] != list(UPCOMING_HEADERS):
        # Upcoming is the agent's view, not hers: its header is rewritten
        # whole, and cells left over from a wider old header are blanked.
        width = max(len(upcoming_head), len(UPCOMING_HEADERS))
        row = list(UPCOMING_HEADERS) + [""] * (width - len(UPCOMING_HEADERS))
        header_writes.append(
            {"range": f"{UPCOMING_TAB}!A1:{column_letter(width)}1", "values": [row]}
        )
    if worktree_state == WORKTREE_OURS and [c.strip() for c in worktree_head] != list(
        WORKTREE_HEADERS
    ):
        # Worktree, like Upcoming, is the agent's view: header rewritten whole.
        width = max(len(worktree_head), len(WORKTREE_HEADERS))
        row = list(WORKTREE_HEADERS) + [""] * (width - len(WORKTREE_HEADERS))
        header_writes.append(
            {"range": f"{WORKTREE_TAB}!A1:{column_letter(width)}1", "values": [row]}
        )
    if header_writes:
        _run(
            svc.spreadsheets().values().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"valueInputOption": "RAW", "data": header_writes},
            ),
            what="header write",
        )
    inbox_moved = INBOX_TAB in missing or (
        wired is not None and wired[INBOX_TAB] != str(inbox_sheet_id)
    )
    stored_view = str(upcoming_a2[0] if upcoming_a2 else "")
    as_commas = dashboard.commas(stored_view)
    # A view Sheets hands back with ";" between its arguments was parsed under
    # a ";" locale and works there; a comma formula entered over it is
    # #ERROR! from then on (throwaway sheet, 2026-12-02). So an OLDER view
    # shown that way is left as it is — it keeps working, without what a
    # newer view adds — unless its Inbox was made again (broken already).
    shown_with_semicolons = as_commas != stored_view
    if inbox_moved or (not same_formula(as_commas) and not shown_with_semicolons):
        # Empty, drifted (Sheets shifts row-numbered references when rows are
        # inserted), an older view, or hand-edited: the view is rewritten.
        # So is a view whose Inbox was made again — on this pass, or under
        # another id than the one the Dashboard recorded: a formula keeps its
        # text when the tab it reads is deleted, but stays bound to the dead
        # tab until it is entered again. A formula that differs only by the
        # separator a ";"-locale displays is the current one, and is left:
        # re-entering it with commas there would break it.
        _run(
            svc.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=f"{UPCOMING_TAB}!A2",
                valueInputOption="USER_ENTERED",  # a formula, so it must be entered as one
                body={"values": [[UPCOMING_FORMULA]]},
            ),
            what="formula write",
        )
    # Midnight for every tab made on a NEW sheet (its Inbox made on this
    # pass), whatever ``INBOX_THEME`` says — and for every tab made later on a
    # sheet that is already Midnight. The switch itself governs only the
    # restyle of an existing classic sheet (:func:`_theme_once`); an existing
    # sheet it does not cover is formatted exactly as before.
    midnight = theme or INBOX_TAB in missing or sheet_style.is_themed(meta)
    formatting = _format_once(
        spreadsheet_id, svc, meta, inbox_sheet_id=inbox_sheet_id,
        upcoming_sheet_id=tabs[UPCOMING_TAB], worktree_sheet_id=worktree_sheet_id,
        restyle=state == HEADER_LEGACY or worktree_created,
        **({"midnight": True, "fresh": frozenset(tabs[t] for t in missing)} if midnight else {}),
    )
    if board is None:
        try:
            board = _dashboard_once(
                spreadsheet_id, svc, meta, tabs=tabs, worktree_sheet_id=worktree_sheet_id,
                state=dashboard_state, sheet_id=dashboard_id, grid=dashboard_grid,
                enabled=dashboard_on, locale_ok=locale_ok, made=set(missing),
                **({"midnight": True} if midnight else {}),
            )
        except Exception:  # noqa: BLE001 — a derived extra: never the check
            board = _dashboard_defect(dashboard_state, dashboard_id)
    focused = _focus_once(
        spreadsheet_id, svc, meta, tabs=tabs, keys=focus, board=board,
        **({"midnight": True} if midnight else {}),
    ) if focus else ()
    worked: tuple[WorkResult, ...] = ()
    if work:
        # After the focus tabs, so a work tab is made to the right of them;
        # like them, never fatal and never a read of its own.
        taken = set(tabs.values()) | {int(r.sheet_id) for r in focused if r.sheet_id is not None} \
            | ({int(board.sheet_id)} if board.sheet_id is not None else set())
        worked = _work_once(
            spreadsheet_id, svc, meta, tabs=tabs, wanted=work, taken=taken, board=board,
            focus_made=sum(1 for r in focused if r.created),
            **({"midnight": True} if midnight else {}),
        )
    themed = ""
    if theme:
        # After the focus and work tabs: one made on this pass is already
        # Midnight. A sheet the format pass just did is Midnight too (it wrote
        # the theme marker), and one whose format pass failed waits for the
        # next check.
        themed = THEME_ALREADY if formatting != FORMAT_ALREADY else _theme_safely(
            spreadsheet_id, svc, meta, tabs=tabs, inbox_sheet_id=inbox_sheet_id,
            upcoming_sheet_id=tabs[UPCOMING_TAB], worktree_sheet_id=worktree_sheet_id,
            made={f.key for f in focused if f.created},
            made_work={int(w.sheet_id) for w in worked if w.created and w.sheet_id is not None},
        )
    pages = ""
    if sheet_style.pages_behind(meta):
        # Midnight already, at an older revision: its page tabs take S7's
        # anatomy, once. After the focus and work tabs, so one made on this
        # pass (born in S7) is left out.
        pages = _pages_safely(
            spreadsheet_id, svc, meta, tabs=tabs,
            made={f.key for f in focused if f.created},
            made_work={int(w.sheet_id) for w in worked if w.created and w.sheet_id is not None},
        )
    ordering, ordering_note = _order_once(
        spreadsheet_id, svc, meta, inbox_sheet_id=inbox_sheet_id, reorder=reorder, hold=hold,
        ordering_known=ordering_known,
    )
    return Setup(
        formatting=formatting, worktree=worktree_state, worktree_sheet_id=worktree_sheet_id,
        ordering=ordering, ordering_note=ordering_note, work=worked,
        dashboard=board.state, dashboard_sheet_id=board.sheet_id, dashboard_created=board.created,
        time_zone=str((meta.get("properties") or {}).get("timeZone") or ""),
        focus=focused, theme=themed, pages=pages,
        themed=midnight and (formatting != FORMAT_FAILED or sheet_style.is_themed(meta)),
        tab_titles=tuple(tabs.items()),
    )


def _focus_once(
    spreadsheet_id: str, svc, meta: dict, *, tabs: dict[str, int], keys: tuple[str, ...],
    board: DashboardResult, midnight: bool = False,
) -> tuple[FocusResult, ...]:
    """Every focus tab in ``keys``: found, made, or left alone — never fatal,
    and never a read of its own. One :class:`FocusResult` per tab asked for.

    * the agent's (its marker names a tab that exists): nothing to do but
      give back rows or columns she deleted from it, which the metadata
      set-up already read shows (:func:`focus_tabs.grid_repair_requests`).
      No call at all on a tab that is whole.
    * she deleted it (the marker is there, the tab is not): ``deleted``.
      Nothing is created — now or ever.
    * hers (a tab of that title no marker names): ``claimed``. Nothing is
      created, read or written.
    * none yet: ONE atomic batch makes the whole tab, marker last
      (:func:`focus_tabs.creation_requests`), right of the agent's Dashboard,
      or leftmost when it has none — or, for a tab that names another
      (``Tab.after``: "Long-term" sits right of "Act within 3 days"), right of
      that one when it is the agent's, wherever she has put it. Sent once: an
      answer that does not arrive is settled by reading the marker back,
      never by sending again. One batch a tab, so a tab that cannot be made
      never costs the one beside it.

    A refusal, an outage, or a defect of ours costs that tab this pass
    (``failed``) and is logged — a defect with its trace; rows are still
    written and the next hourly check tries again."""
    taken = set(tabs.values()) | ({int(board.sheet_id)} if board.sheet_id is not None else set())
    results: list[FocusResult] = []
    #: tab key -> where a tab made on THIS pass was put (it is not in ``meta``).
    made_at: dict[str, int] = {}
    for tab in focus_tabs.TABS:
        if tab.key not in keys:
            continue
        try:
            index = _focus_index(meta, board, tab, results, made_at)
            result = _focus_tab_once(
                spreadsheet_id, svc, meta, tab, tabs=tabs, taken=taken, board=board, index=index,
                **({"midnight": True} if midnight else {}))
            if result.created:
                made_at[tab.key] = index
        except Exception:  # noqa: BLE001 — a derived extra: never the check
            logger.exception(
                "a12: the %s step of set-up failed with an internal error; rows are still "
                "written and it is tried again on the next check", tab.key,
            )
            result = FocusResult(tab.key, focus_tabs.FAILED)
        if result.sheet_id is not None:
            taken.add(int(result.sheet_id))
        results.append(result)
    return tuple(results)


def _focus_index(
    meta: dict, board: DashboardResult, tab: "focus_tabs.Tab", results: list[FocusResult],
    made_at: dict[str, int],
) -> int:
    """Where a new focus tab goes: immediately right of the tab it names
    (``Tab.after``) when THIS pass found or made that one as the agent's —
    wherever she has dragged it — and otherwise where a focus tab always
    went, right of the Dashboard."""
    anchor = next(
        (r for r in results if r.key == tab.after and r.state == focus_tabs.OURS and r.sheet_id is not None),
        None,
    ) if tab.after else None
    if anchor is not None:
        if anchor.key in made_at:
            return made_at[anchor.key] + 1
        for sheet in (meta or {}).get("sheets") or []:
            properties = sheet.get("properties") or {}
            if properties.get("sheetId") is not None and int(properties["sheetId"]) == int(anchor.sheet_id):
                return int(properties.get("index") or 0) + 1
    return _index_right_of_dashboard(meta, board)


def _index_right_of_dashboard(meta: dict, board: DashboardResult) -> int:
    """Where a new focus tab goes: immediately right of the agent's Dashboard
    wherever she has put it, and leftmost when the agent has none. A
    Dashboard made on this pass is leftmost (``dashboard.creation_requests``)
    and is not in ``meta`` yet."""
    if board.state != dashboard.OURS or board.sheet_id is None:
        return 0
    for sheet in (meta or {}).get("sheets") or []:
        properties = sheet.get("properties") or {}
        if properties.get("sheetId") is not None and int(properties["sheetId"]) == int(board.sheet_id):
            return int(properties.get("index") or 0) + 1
    return 1


def _focus_tab_once(
    spreadsheet_id: str, svc, meta: dict, tab: "focus_tabs.Tab", *, tabs: dict[str, int],
    taken: set[int], board: DashboardResult, index: int | None = None, midnight: bool = False,
) -> FocusResult:
    state, sheet_id = focus_tabs.standing(meta, tabs, tab)
    if state == focus_tabs.CLAIMED:
        logger.warning(
            "a12: this sheet already has a tab with the %s tab's title that the agent did not "
            "create; it is left untouched and nothing is written to it", tab.key,
        )
        return FocusResult(tab.key, focus_tabs.CLAIMED)
    if state == focus_tabs.DELETED:
        logger.info("a12: the %s tab was deleted from this sheet; it is not made again", tab.key)
        return FocusResult(tab.key, focus_tabs.DELETED)
    if state == focus_tabs.OURS:
        grid = next(
            ((s.get("properties") or {}).get("gridProperties") or {} for s in meta.get("sheets") or []
             if (s.get("properties") or {}).get("sheetId") == sheet_id), {},
        )
        repair = focus_tabs.grid_repair_requests(
            int(sheet_id), rows=grid.get("rowCount"), columns=grid.get("columnCount"),
        )
        if repair:
            try:
                _run(
                    svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": repair}),
                    what="focus tab grid repair",
                )
                logger.info("a12: the %s tab was given back the rows or columns it had lost", tab.key)
            except SheetsUnavailable as exc:
                logger.warning(
                    "a12: the %s tab's grid was not repaired (%s); it is retried on the next check",
                    tab.key, exc,
                )
        return FocusResult(tab.key, focus_tabs.OURS, int(sheet_id))

    # Past every id a tab holds and every id a marker of the agent's still
    # names: a deleted tab's marker keeps its id, and a new tab under that id
    # would be taken for the deleted one.
    new_id = focus_tabs.free_sheet_id(tab, taken, meta)
    requests = focus_tabs.creation_requests(
        meta, tab, sheet_id=new_id,
        index=_index_right_of_dashboard(meta, board) if index is None else index,
        **({"midnight": True} if midnight else {}),
    )
    _raw_only(requests, what="a focus tab")

    def on_the_sheet() -> tuple[str, int | None]:
        after = _metadata(spreadsheet_id, svc)
        after_tabs = {
            str(s["properties"]["title"]): int(s["properties"]["sheetId"])
            for s in after.get("sheets") or [] if s.get("properties")
        }
        return focus_tabs.standing(after, after_tabs, tab)

    try:
        try:
            _send_once(
                svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
                what="focus tab creation",
            )
        except SheetsUnsure:
            if on_the_sheet() != (focus_tabs.OURS, new_id):
                raise
            logger.warning("a12: the %s tab creation's reply was lost, but the sheet shows it made", tab.key)
        except SheetsRefused:
            # Atomic: nothing of THIS batch landed. But two set-up passes can
            # read the sheet before either makes the tab — a poll's hourly
            # check and "Check sheet" on the panel — and Sheets then refuses
            # the second batch whole (the id and the title are taken). The tab
            # exists and its marker names it: that is not a failure, and the
            # loser must not report one over the winner's ``ours``. Settled
            # the way a lost reply is: by reading the marker back.
            state, made_id = on_the_sheet()
            if state != focus_tabs.OURS:
                raise
            logger.info("a12: the %s tab was made by another set-up pass; it is the agent's", tab.key)
            return FocusResult(tab.key, focus_tabs.OURS, int(made_id))
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: the %s tab was not created (%s); nothing was left behind, rows are still "
            "written and it is tried again on the next check", tab.key, exc,
        )
        return FocusResult(tab.key, focus_tabs.FAILED)
    logger.info("a12: %s tab created", tab.key)
    return FocusResult(tab.key, focus_tabs.OURS, new_id, created=True)


# --------------------------------------------------------------------------- #
# The work tabs (v2, S4): made, renamed, found again — never fatal
# --------------------------------------------------------------------------- #

def work_step(spreadsheet_id: str, *, wanted: tuple[WorkWanted, ...], svc=None) -> tuple[WorkResult, ...]:
    """The work tabs alone, on a fire whose hourly check did not run: ONE
    metadata read (the read set-up itself makes), then whatever creation or
    rename ``wanted`` needs (:func:`_work_once`). For the fire that follows
    her "Make these tabs" — she is not made to wait for the hourly check.

    A tab made here wears its sheet's look: Midnight when the sheet carries
    the theme marker (read off the same answer), classic otherwise — and a
    classic one on a sheet whose restyle is still to come is restyled with
    it at that check."""
    svc = svc or service()
    meta = _metadata(spreadsheet_id, svc)
    tabs = {
        str(s["properties"]["title"]): int(s["properties"]["sheetId"])
        for s in meta.get("sheets") or [] if s.get("properties")
    }
    try:
        state, sheet_id = dashboard.standing(meta, tabs)
    except Exception:  # noqa: BLE001 — only where a new tab goes depends on it
        state, sheet_id = dashboard.ABSENT, None
    board = DashboardResult(state, sheet_id if state == dashboard.OURS else None)
    return _work_once(spreadsheet_id, svc, meta, tabs=tabs, wanted=wanted, taken=set(tabs.values()), board=board,
                      **({"midnight": True} if sheet_style.is_themed(meta) else {}))


def _work_anchor(meta: dict, tabs: dict[str, int], board: DashboardResult, *, focus_made: int) -> int:
    """Where the next new work tab goes: right of the rightmost of the
    agent's focus and work tabs (by their markers) wherever she has put
    them — or right of the Dashboard when it has none — and past the focus
    tabs set-up made on this pass, which went in at or before that place."""
    present = set(tabs.values())
    ours = {
        int(found) for entry in (meta or {}).get("developerMetadata") or []
        if str(entry.get("metadataKey") or "").startswith((FOCUS_MARKER_PREFIX, work_views.WORK_MARKER_PREFIX))
        for found in [str(entry.get("metadataValue") or "")] if found.isdigit() and int(found) in present
    }
    indexes = [
        int((s.get("properties") or {}).get("index") or 0) for s in (meta or {}).get("sheets") or []
        if (s.get("properties") or {}).get("sheetId") is not None and int(s["properties"]["sheetId"]) in ours
    ]
    base = max(indexes) + 1 if indexes else _index_right_of_dashboard(meta, board)
    return base + int(focus_made)


def _work_once(
    spreadsheet_id: str, svc, meta: dict, *, tabs: dict[str, int], wanted: tuple[WorkWanted, ...],
    taken: set[int], board: DashboardResult, focus_made: int = 0, midnight: bool = False,
) -> tuple[WorkResult, ...]:
    """Every work tab in ``wanted``, in her order: found, made, renamed, or
    left alone. One :class:`WorkResult` each; never fatal — a refusal, an
    outage or a defect of ours costs that tab this pass (``failed``), and
    rows are still written.

    * the agent's (its marker names a tab that exists): her panel rename is
      applied when she made one — unless another tab has that title, which
      is said and nothing is changed; otherwise its title now is reported,
      so a rename she made in Sheets is adopted, never fought. Rows or
      columns she deleted are given back.
    * she deleted it (marker, no tab): ``deleted``, never made again —
      unless the panel says ``being_made`` again: she asked for it back.
    * a tab of that title no marker names, or one of the agent's own names:
      ``claimed``. Nothing is created.
    * none: ONE atomic batch makes it whole, marker last, under an id clear
      of every id an ``agentos.a12.*`` marker names, right of the agent's
      focus and work tabs. Sent once; a lost answer or a refusal is settled
      by reading the marker back, never by sending again."""
    tabs = dict(tabs)
    anchor = _work_anchor(meta, tabs, board, focus_made=focus_made)
    results: list[WorkResult] = []
    for want in wanted:
        try:
            result = _work_tab_once(spreadsheet_id, svc, meta, want, tabs=tabs, taken=taken, index=anchor,
                                    **({"midnight": True} if midnight else {}))
        except Exception:  # noqa: BLE001 — a derived extra: never the check, never the mail
            logger.exception(
                "a12: a work tab step failed with an internal error; rows are still written and it "
                "is tried again on the next check")
            result = WorkResult(want.id, work_views.FAILED)
        if result.created and result.sheet_id is not None:
            taken.add(int(result.sheet_id))
            tabs[result.title] = int(result.sheet_id)
            anchor += 1
        results.append(result)
    return tuple(results)


def _work_tab_once(
    spreadsheet_id: str, svc, meta: dict, want: WorkWanted, *, tabs: dict[str, int], taken: set[int],
    index: int, midnight: bool = False,
) -> WorkResult:
    state, sheet_id, current = work_views.standing(meta, tabs, want.id, want.title)
    if state == work_views.OURS:
        title, renamed, error = current, False, ""
        # Hers first: a title that is not the one the agent last wrote is a
        # rename she made in Sheets — adopted, never fought. Only a tab whose
        # title is still the agent's takes the name she gave it in the panel.
        adopted = bool(want.recorded) and current != want.recorded
        if adopted:
            pass
        elif want.state != work_views.OFF and not focus_tabs.same_title(current, want.title):
            if work_views.taken_title(want.title, tabs, besides=sheet_id):
                error = WORK_RENAME_TAKEN
            else:
                try:
                    _run(svc.spreadsheets().batchUpdate(
                        spreadsheetId=spreadsheet_id,
                        body={"requests": work_views.rename_requests(int(sheet_id), want.title)},
                    ), what="work tab rename")
                    title, renamed = want.title, True
                    tabs.pop(current, None)
                    tabs[title] = int(sheet_id)
                except SheetsUnavailable as exc:
                    logger.warning("a12: a work tab was not renamed (%s); it is tried again later", exc)
                    error = WORK_RENAME_FAILED
        grid = next(
            ((s.get("properties") or {}).get("gridProperties") or {} for s in meta.get("sheets") or []
             if (s.get("properties") or {}).get("sheetId") == sheet_id), {},
        )
        repair = work_views.grid_repair_requests(
            int(sheet_id), rows=grid.get("rowCount"), columns=grid.get("columnCount"))
        if repair and want.state != work_views.OFF:
            try:
                _run(svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": repair}),
                     what="work tab grid repair")
            except SheetsUnavailable as exc:
                logger.warning("a12: a work tab's grid was not repaired (%s); it is retried later", exc)
        return WorkResult(want.id, work_views.OURS, int(sheet_id), title=title, renamed=renamed,
                          adopted=adopted, error=error)
    if state == work_views.DELETED and want.state != work_views.BEING_MADE:
        return WorkResult(want.id, work_views.DELETED)
    if state == work_views.CLAIMED:
        logger.warning("a12: a work tab's title is taken by a tab the agent did not make; nothing is created")
        return WorkResult(want.id, work_views.CLAIMED)
    if want.state not in work_views.MAKEABLE:
        # Off, or deleted, and nothing of it on the sheet: nothing to make.
        return WorkResult(want.id, want.state)

    new_id = work_views.free_sheet_id(taken, meta)
    requests = work_views.creation_requests(meta, want.id, want.title, sheet_id=new_id, index=index,
                                            **({"midnight": True} if midnight else {}))
    _raw_only(requests, what="a work tab")

    def on_the_sheet() -> tuple[str, int | None]:
        after = _metadata(spreadsheet_id, svc)
        after_tabs = {
            str(s["properties"]["title"]): int(s["properties"]["sheetId"])
            for s in after.get("sheets") or [] if s.get("properties")
        }
        found, made_id, _title = work_views.standing(after, after_tabs, want.id, want.title)
        return found, made_id

    try:
        try:
            _send_once(
                svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
                what="work tab creation",
            )
        except SheetsUnsure:
            if on_the_sheet() != (work_views.OURS, new_id):
                raise
            logger.warning("a12: a work tab creation's reply was lost, but the sheet shows it made")
        except SheetsRefused:
            found, made_id = on_the_sheet()
            if found != work_views.OURS:
                raise
            logger.info("a12: a work tab was made by another set-up pass; it is the agent's")
            return WorkResult(want.id, work_views.OURS, int(made_id), title=want.title)
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: a work tab was not created (%s); nothing was left behind, rows are still written "
            "and it is tried again on the next check", exc,
        )
        return WorkResult(want.id, work_views.FAILED)
    logger.info("a12: a work tab was created")
    return WorkResult(want.id, work_views.OURS, new_id, title=want.title, created=True)


#: Read only when a Dashboard of the agent's must have its look applied again
#: (its format marker is missing or of another version): every tab's rules
#: and charts, so the agent's rules can be replaced and a missing chart added.
_DASHBOARD_LOOK_FIELDS = "sheets(properties(sheetId),conditionalFormats,charts(chartId))"
#: Read only when a Dashboard is about to be created: the object ids already
#: taken, so a fixed chart or protected-range id another object holds is left
#: to Sheets to choose rather than refusing the whole batch.
_DASHBOARD_IDS_FIELDS = "sheets(charts(chartId),protectedRanges(protectedRangeId))"


def _dashboard_defect(state: str, sheet_id: int | None) -> DashboardResult:
    """The Dashboard given up on this pass for an unexpected error, logged
    with its trace (called from the handler). Answered as a refusal is: a tab
    known to be the agent's is still ``ours`` — the plan is still written to
    it — and hers is still hers; otherwise ``failed``. The next check tries
    again."""
    logger.exception(
        "a12: the Dashboard step of set-up failed with an internal error; rows are still "
        "written and it is tried again on the next check"
    )
    if state in (dashboard.OURS, dashboard.CLAIMED):
        return DashboardResult(state, sheet_id)
    return DashboardResult(dashboard.FAILED)


def _dashboard_once(
    spreadsheet_id: str, svc, meta: dict, *, tabs: dict[str, int], worktree_sheet_id: int | None,
    state: str, sheet_id: int | None, grid: list, enabled: bool, locale_ok: bool = True,
    made: set[str] = frozenset(), midnight: bool = False,
) -> DashboardResult:
    """Create the Dashboard tab, or keep the agent's one right — never fatal.

    * hers (``claimed``): nothing is created, read or written.
    * ``INBOX_DASHBOARD`` off: nothing new — an existing tab of the agent's is
      still reported as ``ours`` (the plan may still be written to it), and
      nothing is created where there is none (``off``).
    * a sheet whose locale separates arguments with ";": nothing is created,
      read or repaired (``unsupported_locale``) — the comma formulas cannot be
      entered there, and re-entering working ones turns them into ``#ERROR!``.
    * the agent's: every formula :func:`dashboard.formula_cells` names is
      compared with what was read (``grid``) and only the ones that differ are
      rewritten — except that every formula reading a tab made on this pass,
      or whose id is not the one the formulas were entered against
      (:data:`dashboard.WIRED_KEY`), is entered again whatever its text: a
      formula keeps its text when the tab it reads is deleted, but stays
      bound to the dead tab. The look is applied again only when its own
      marker says a different version. No call at all when everything is
      right.
    * none yet: ONE atomic batch makes the whole tab, markers last
      (:func:`dashboard.creation_requests`). Sent once: an answer that does not
      arrive is settled by reading the markers back, never by sending again.

    A refusal or an outage is logged and reported (``failed`` for a creation
    that did not happen); rows are still written and the next hourly check
    tries again. Anything else that is raised is a defect of ours, and
    :func:`setup` contains it (:func:`_dashboard_defect`)."""
    if state == dashboard.CLAIMED:
        logger.warning(
            "a12: this sheet already has a Dashboard tab the agent did not create; "
            "it is left untouched and no plan is written to it"
        )
        return DashboardResult(dashboard.CLAIMED)
    if not enabled:
        if state == dashboard.OURS:
            return DashboardResult(dashboard.OURS, sheet_id)
        return DashboardResult(dashboard.OFF)
    if not locale_ok:
        logger.warning(
            "a12: this sheet's locale separates formula values with ';'; the Dashboard is "
            "neither created nor repaired on it"
        )
        return DashboardResult(dashboard.UNSUPPORTED_LOCALE, sheet_id if state == dashboard.OURS else None)
    ids = {"inbox_id": tabs[INBOX_TAB], "upcoming_id": tabs[UPCOMING_TAB], "worktree_id": worktree_sheet_id}
    wanted = dashboard.formula_cells(**ids)
    if state == dashboard.OURS:
        try:
            rewire = dashboard.rewired_tabs(meta, made=made, **ids)
            requests = dashboard.repair_requests(int(sheet_id), wanted, grid, rewire=rewire)
            repaired = len(requests)
            if rewire:
                requests += dashboard.wired_marker_requests(meta, **ids)
            if not dashboard.is_styled(meta):
                live = _run(
                    svc.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=_DASHBOARD_LOOK_FIELDS),
                    what="dashboard look read",
                )
                requests += dashboard.restyle_requests(meta, live, sheet_id=int(sheet_id))
            if requests:
                _run(
                    svc.spreadsheets().batchUpdate(
                        spreadsheetId=spreadsheet_id, body={"requests": requests}
                    ),
                    what="dashboard repair",
                )
                logger.info(
                    "a12: Dashboard kept right (%d formula cell(s) rewritten; re-entered for %s)",
                    repaired, ", ".join(sorted(rewire)) or "no re-made tab",
                )
        except SheetsUnavailable as exc:
            logger.warning(
                "a12: the Dashboard's formulas were not repaired (%s); rows are still written and "
                "the repair is retried on the next check", exc,
            )
        return DashboardResult(dashboard.OURS, sheet_id)

    new_id = dashboard.free_sheet_id(tabs)
    try:
        taken = _run(
            svc.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=_DASHBOARD_IDS_FIELDS),
            what="dashboard id read",
        )
        sheets = taken.get("sheets") or []
        requests = dashboard.creation_requests(
            meta, sheet_id=new_id, **ids, **({"midnight": True} if midnight else {}),
            taken_charts={int(c["chartId"]) for s in sheets for c in s.get("charts") or []
                          if c.get("chartId") is not None},
            taken_protected={int(p["protectedRangeId"]) for s in sheets
                             for p in s.get("protectedRanges") or []
                             if p.get("protectedRangeId") is not None},
        )
        try:
            _send_once(
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=spreadsheet_id, body={"requests": requests}
                ),
                what="dashboard creation",
            )
        except SheetsUnsure:
            after = _metadata(spreadsheet_id, svc)
            after_tabs = {
                str(s["properties"]["title"]): int(s["properties"]["sheetId"])
                for s in after.get("sheets") or [] if s.get("properties")
            }
            if dashboard.standing(after, after_tabs) != (dashboard.OURS, new_id):
                raise
            logger.warning("a12: the Dashboard creation's reply was lost, but the sheet shows it made")
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: the Dashboard tab was not created (%s); nothing was left behind, rows are still "
            "written and it is tried again on the next check", exc,
        )
        return DashboardResult(dashboard.FAILED)
    logger.info("a12: Dashboard tab created")
    return DashboardResult(dashboard.OURS, new_id, created=True)


# --------------------------------------------------------------------------- #
# Midnight on a sheet that exists (``INBOX_THEME``) — once
# --------------------------------------------------------------------------- #

def _theme_safely(spreadsheet_id: str, svc, meta: dict, **kwargs) -> str:
    """:func:`_theme_once`, contained: a defect of ours costs the restyle
    this pass — logged with its trace — never the check, never the mail."""
    try:
        return _theme_once(spreadsheet_id, svc, meta, **kwargs)
    except Exception:  # noqa: BLE001 — a derived extra: never the check
        logger.exception(
            "a12: the Midnight restyle failed with an internal error; rows are still written and it "
            "is tried again on the next check"
        )
        return THEME_FAILED


def _theme_once(
    spreadsheet_id: str, svc, meta: dict, *, tabs: dict[str, int], inbox_sheet_id: int,
    upcoming_sheet_id: int, worktree_sheet_id: int | None, made: set[str] = frozenset(),
    made_work: set[int] = frozenset(),
) -> str:
    """The Midnight look over an existing sheet, ONCE: nothing at all while
    the theme marker is on the sheet. Otherwise two reads — every tab's
    rules and banding, then the head rows of Inbox, Upcoming, the agent's
    Worktree and each focus and work tab of the agent's (stored fills,
    widths, heights) — and ONE atomic batch: ``sheet_style.theme_requests``,
    ``focus_tabs.restyle_requests`` / ``work_views.restyle_requests`` for each
    focus and work tab not made on this pass, and the marker last. Every
    change there is compare-and-swap (see those two), so what she changed
    stays hers. A refusal costs the restyle this pass and nothing else: it
    is logged, the answer is :data:`THEME_FAILED`, and the next hourly check
    tries again. Nothing here is read from or written to her rows."""
    if sheet_style.is_themed(meta):
        return THEME_ALREADY
    ranges = [
        f"{INBOX_TAB}!A1:{LAST_COL}1",
        f"{UPCOMING_TAB}!A1:{column_letter(len(UPCOMING_HEADERS))}1",
    ]
    if worktree_sheet_id is not None:
        ranges.append(f"{WORKTREE_TAB}!A1:{column_letter(len(WORKTREE_HEADERS))}1")
    focus_ids, work_ids, page_ranges = _page_tabs(meta, tabs, made=made, made_work=made_work)
    ranges += page_ranges
    try:
        # Two reads: a get naming ranges hears only of the rules and banding
        # that touch them, and the agent's rules start at row 2.
        rules = _run(
            svc.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=sheet_style.THEME_RULES_FIELDS),
            what="theme read",
        )
        heads = _run(
            svc.spreadsheets().get(
                spreadsheetId=spreadsheet_id, ranges=ranges, fields=sheet_style.THEME_HEADS_FIELDS,
            ),
            what="theme read",
        )
        live = sheet_style.theme_live(rules, heads)
        requests = sheet_style.theme_requests(
            live, inbox_sheet_id=inbox_sheet_id, upcoming_sheet_id=upcoming_sheet_id,
            worktree_sheet_id=worktree_sheet_id,
        )
        requests += _page_restyles(live, focus_ids, work_ids)
        requests += sheet_style.theme_marker_requests(live)
        _run(
            svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
            what="theme restyle",
        )
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: the Midnight restyle was not applied (%s); rows are still written and it is "
            "retried on the next check", exc,
        )
        return THEME_FAILED
    logger.info("a12: Midnight restyle applied (%d focus tab(s), %d work tab(s))", len(focus_ids), len(work_ids))
    return THEME_APPLIED


def _page_tabs(
    meta: dict, tabs: dict[str, int], *, made: set[str], made_work: set[int],
) -> tuple[dict[str, int], list[int], list[str]]:
    """The page tabs a restyle covers: every focus tab and work tab of the
    agent's (by its marker) not made on this pass — one made now is already
    in the current look. ``(focus key -> sheet id, work sheet ids, the A1
    ranges of their head rows to read)``."""
    ranges: list[str] = []
    focus_ids: dict[str, int] = {}
    for tab in focus_tabs.TABS:
        state, sheet_id = focus_tabs.standing(meta, tabs, tab)
        if state == focus_tabs.OURS and tab.key not in made and sheet_id is not None:
            focus_ids[tab.key] = int(sheet_id)
            title = dashboard.title_of(tabs, int(sheet_id))
            ranges.append(f"{dashboard.quote_tab(title)}!{focus_tabs.RESTYLE_RANGE}")
    # Her work tabs are the same family: restyled exactly like a focus tab.
    work_ids = sorted(
        int(sheet_id) for state, sheet_id in work_views.marked(meta, tabs).values()
        if state == work_views.OURS and sheet_id is not None and int(sheet_id) not in made_work
    )
    for sheet_id in work_ids:
        ranges.append(f"{dashboard.quote_tab(dashboard.title_of(tabs, sheet_id))}!{focus_tabs.RESTYLE_RANGE}")
    return focus_ids, work_ids, ranges


def _page_restyles(live: dict, focus_ids: dict[str, int], work_ids: list[int]) -> list[dict]:
    """Each page tab's restyle against ``live`` (``sheet_style.theme_live``),
    in the current look: ``focus_tabs.restyle_requests`` with the tab's own
    colour, ``work_views.restyle_requests``. A tab the read did not see is
    skipped."""
    sheets = {int((s.get("properties") or {}).get("sheetId") or -1): s for s in live.get("sheets") or []}
    requests: list[dict] = []
    for key, sheet_id in focus_ids.items():
        if sheet_id in sheets:
            requests += focus_tabs.restyle_requests(
                sheets[sheet_id], sheet_id, color=focus_tabs.tab_color(focus_tabs.by_key(key), midnight=True))
    for sheet_id in work_ids:
        if sheet_id in sheets:
            requests += work_views.restyle_requests(sheets[sheet_id], sheet_id)
    return requests


def _pages_safely(spreadsheet_id: str, svc, meta: dict, **kwargs) -> str:
    """:func:`_pages_once`, contained: a defect of ours costs the upgrade
    this pass — logged with its trace — never the check, never the mail."""
    try:
        return _pages_once(spreadsheet_id, svc, meta, **kwargs)
    except Exception:  # noqa: BLE001 — a derived extra: never the check
        logger.exception(
            "a12: the page-tab upgrade failed with an internal error; rows are still written and it "
            "is tried again on the next check"
        )
        return THEME_FAILED


def _pages_once(
    spreadsheet_id: str, svc, meta: dict, *, tabs: dict[str, int], made: set[str] = frozenset(),
    made_work: set[int] = frozenset(),
) -> str:
    """S7's page anatomy over the page tabs of a sheet ALREADY in Midnight at
    an earlier revision (released ``midnight/1``: the dark header on row 3),
    ONCE: nothing while the theme marker is at this revision. Not gated by
    ``INBOX_THEME``: the sheet wears Midnight already, and a page tab made on
    it from now on is born in S7, so every page tab of the sheet is brought
    to the same top edge. Inbox, Upcoming and Worktree are not touched.

    Two reads (every tab's rules and colour; the page tabs' head rows) and
    ONE atomic batch: :func:`_page_restyles` — every change compare-and-swap,
    so what she changed stays hers — and the theme marker rewritten, last.
    A refusal costs the upgrade this pass and nothing else (logged,
    :data:`THEME_FAILED`); the next hourly check tries again."""
    if not sheet_style.pages_behind(meta):
        return THEME_ALREADY
    focus_ids, work_ids, ranges = _page_tabs(meta, tabs, made=made, made_work=made_work)
    try:
        rules = _run(
            svc.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=sheet_style.THEME_RULES_FIELDS),
            what="page-tab read",
        )
        heads = _run(
            svc.spreadsheets().get(
                spreadsheetId=spreadsheet_id, ranges=ranges, fields=sheet_style.THEME_HEADS_FIELDS,
            ),
            what="page-tab read",
        ) if ranges else {}
        live = sheet_style.theme_live(rules, heads)
        if not sheet_style.pages_behind(live):
            return THEME_ALREADY  # another pass got there between the two reads
        requests = _page_restyles(live, focus_ids, work_ids) + sheet_style.theme_marker_requests(live)
        _run(
            svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
            what="page-tab upgrade",
        )
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: the page-tab upgrade was not applied (%s); rows are still written and it is "
            "retried on the next check", exc,
        )
        return THEME_FAILED
    logger.info("a12: page tabs upgraded to %s (%d focus tab(s), %d work tab(s))",
                sheet_style.THEME_VERSION, len(focus_ids), len(work_ids))
    return THEME_APPLIED


@dataclass(frozen=True)
class _Shape:
    """What the Inbox tab is made of, as far as moving its rows goes."""

    #: The ``spreadsheets.get`` answer the stamp is planned from.
    meta: dict
    grid_rows: int | None
    merges: list[dict]
    #: 1-based sheet rows, header excluded.
    hidden_by_filter: list[int]
    hidden_by_user: list[int]


_SHAPE_FIELDS = (
    "developerMetadata(metadataId,metadataKey,metadataValue),"
    "sheets(properties(sheetId,title,gridProperties.rowCount),merges"
)


def _inbox_of(meta: dict) -> dict:
    for sheet in meta.get("sheets") or []:
        if str((sheet.get("properties") or {}).get("title") or "") == INBOX_TAB:
            return sheet
    raise SheetsUnavailable("The Inbox tab is missing from the sheet; nothing was written.")


def _shape(spreadsheet_id: str, svc, *, hidden_rows: bool) -> _Shape:
    """One ``spreadsheets.get``. With ``hidden_rows`` it also asks which rows
    are hidden — row metadata, and no cell of any row.

    The range is the WHOLE tab, never a column of it: Sheets answers a get
    that names a range with only the merges that touch the range, and the
    merge that stops a sort is as likely to be in her Notes as anywhere
    (seen on the throwaway sheet: asked about ``A:A``, it did not mention
    ``K3:K4``)."""
    if hidden_rows:
        request = svc.spreadsheets().get(
            spreadsheetId=spreadsheet_id, ranges=[INBOX_TAB],
            fields=_SHAPE_FIELDS + ",data(rowMetadata(hiddenByUser,hiddenByFilter)))",
        )
    else:
        request = svc.spreadsheets().get(spreadsheetId=spreadsheet_id, fields=_SHAPE_FIELDS + ")")
    meta = _run(request, what="row layout read")
    inbox = _inbox_of(meta)
    rows = ((inbox.get("data") or [{}])[0].get("rowMetadata") or []) if hidden_rows else []
    grid = ((inbox.get("properties") or {}).get("gridProperties") or {}).get("rowCount")
    return _Shape(
        meta=meta,
        grid_rows=int(grid) if grid is not None else None,
        merges=list(inbox.get("merges") or []),
        hidden_by_filter=[i + 1 for i, row in enumerate(rows) if i and row.get("hiddenByFilter")],
        hidden_by_user=[
            i + 1 for i, row in enumerate(rows)
            if i and row.get("hiddenByUser") and not row.get("hiddenByFilter")
        ],
    )


def _stored(value_range: dict) -> list:
    """One column as STORED: text stays text, a real date stays the number
    Sheets keeps for it."""
    out: list = []
    for row in value_range.get("values") or []:
        cell = row[0] if row else ""
        out.append(cell.strip() if isinstance(cell, str) else cell)
    return out


def _date_column(spreadsheet_id: str, svc) -> list:
    data = _run(
        svc.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=DATE_RANGE,
            valueRenderOption="UNFORMATTED_VALUE",
        ),
        what="date column read",
    )
    return _stored(data)


def _order_once(
    spreadsheet_id: str, svc, meta: dict, *, inbox_sheet_id: int, reorder: bool,
    hold: Hold | None = None, ordering_known: str = "",
) -> tuple[str, str]:
    """Bring the Inbox tab into newest-first order, once per sheet. Returns
    ``(ORDER_* value, note for the panel)``.

    Sheets written before new rows were inserted newest-first hold them in
    two runs: the backfill newest-first from the top, and every message since
    appended oldest-first underneath. One ``sortRange`` over every row below
    the header — no columns named, so a row moves with every cell in it —
    makes that one order, and the marker means it never runs again. After
    that her row order is hers.

    The marker says the tab IS in order, so it is written only when the tab
    has been read and found so: before the sort if there was nothing to move,
    after it otherwise. Where the sort would not give that order — merged
    rows, hidden rows, a Date column of text and real dates both — it is not
    sent at all and nothing moves.

    Never raises for a sheet that cannot be sorted, and neither does a fire
    stop for one: the answer is ``blocked`` with the reason, and new mail is
    written to the top of the tab as it stands.

    A tab she keeps a basic filter on is ``filtered``: no sort, a neutral
    note, and — when the caller says it already knows (``ordering_known``) —
    not a single read of the rows, so an hourly check costs the sheet
    nothing for its order."""
    if is_newest_first(meta):
        return ORDER_ALREADY, ""
    if ordering_known == ORDER_FILTERED:
        return ORDER_FILTERED, filtered_note()
    if not reorder:
        return ORDER_PENDING, ""
    try:
        ordering, note = _put_in_order(
            spreadsheet_id, svc, inbox_sheet_id=inbox_sheet_id, hold=hold
        )
    except SheetsRefused as exc:
        ordering, note = ORDER_BLOCKED, _not_sorted("Google Sheets refused the sort" + (
            f": {exc.detail.rstrip('.')}." if exc.detail else f" (HTTP {exc.status})."
        ))
    except SheetsUnavailable as exc:
        ordering, note = ORDER_BLOCKED, _not_sorted(
            f"Google Sheets did not answer ({_cause_of(exc.__cause__)})."
        )
    if ordering == ORDER_APPLIED:
        logger.info("a12: Inbox rows are newest first (%s)", ORDER_VERSION)
    elif ordering == ORDER_FILTERED:
        logger.info("a12: the Inbox tab carries her filter; the one-time sort is not run")
    else:
        logger.warning("a12: the Inbox tab is not marked newest first. %s", note)
    return ordering, note


def _not_sorted(reason: str) -> str:
    return order_note(reason, retry=_ORDER_RETRY_WORDS)


def _put_in_order(
    spreadsheet_id: str, svc, *, inbox_sheet_id: int, hold: Hold | None
) -> tuple[str, str]:
    """``(applied, "")`` when the tab is newest first and marked;
    ``(blocked, note)`` when it could not be; ``(filtered, note)`` when she
    keeps a filter on it and the sort is therefore not run.

    Order of the decision: a vertical merge first — Sheets refuses to sort
    through one and to move a row out of one, so it is a fact about the
    sheet worth saying whatever else is true, exactly as before. Then her
    filter: the sort would go around the rows it hides and leave the tab in
    an order the marker could not honestly record, and the alternative — an
    in-memory sort written back over every row — would move her hidden rows
    out from under the filter's criteria and leave cell notes, comments and
    per-cell formatting on the rows they were on. So nothing moves, and
    hidden rows or a Date column of two kinds, which only matter to a sort,
    are not held against a tab that is not being sorted."""
    if hold is not None:
        hold.prove()
    shape = _shape(spreadsheet_id, svc, hidden_rows=True)
    dates = _date_column(spreadsheet_id, svc)
    if first_out_of_order(dates) is not None:
        blocker = sort_blocker(dates, merges=shape.merges, hidden_by_user=shape.hidden_by_user)
        if blocker and vertical_merges(shape.merges):
            return ORDER_BLOCKED, _not_sorted(blocker)
        if shape.hidden_by_filter:
            return ORDER_FILTERED, filtered_note()
        if blocker:
            return ORDER_BLOCKED, _not_sorted(blocker)
        token = uuid.uuid4().hex
        requests = rows_stamp(shape.meta, token=token, now_epoch=int(time.time()))
        requests += sort_requests(inbox_sheet_id)
        if hold is not None:
            hold.cover(SEND_COVER_SECONDS)
        try:
            _send_once(
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=spreadsheet_id, body={"requests": requests}
                ),
                what="row reorder",
            )
        except SheetsUnsure:
            if not rows_stamped_by(_metadata(spreadsheet_id, svc), token):
                return ORDER_BLOCKED, _not_sorted(
                    "Google Sheets did not answer when asked to sort it."
                )
            logger.warning("a12: the row reorder's reply was lost, but the sheet shows it applied")
        except SheetsRefused:
            if rows_sequence(_metadata(spreadsheet_id, svc)) != rows_sequence(shape.meta):
                return ORDER_BLOCKED, _not_sorted(
                    "another write to the sheet landed while it was being sorted."
                )
            raise
        wrong = first_out_of_order(_date_column(spreadsheet_id, svc))
        if wrong is not None:
            return ORDER_BLOCKED, _not_sorted(
                f"the agent sorted it, but row {wrong} is still newer than the row above it, "
                "so the order could not be confirmed."
            )
    try:
        _mark_in_order(spreadsheet_id, svc)
    except SheetsRefused as exc:
        return ORDER_BLOCKED, unrecorded_note(
            exc.detail.rstrip(".") or f"HTTP {exc.status}", retry=_ORDER_RETRY_WORDS
        )
    except SheetsUnavailable as exc:
        return ORDER_BLOCKED, unrecorded_note(_cause_of(exc.__cause__), retry=_ORDER_RETRY_WORDS)
    return ORDER_APPLIED, ""


def _mark_in_order(spreadsheet_id: str, svc) -> None:
    """Write the order marker. Sent once: when no answer comes the sheet is
    asked, so the marker is never written twice."""
    meta = _metadata(spreadsheet_id, svc)
    try:
        _send_once(
            svc.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": order_marker_requests(meta)}
            ),
            what="order marker",
        )
    except SheetsUnsure:
        if not is_newest_first(_metadata(spreadsheet_id, svc)):
            raise


def _format_once(
    spreadsheet_id: str, svc, meta: dict, *, inbox_sheet_id: int, upcoming_sheet_id: int,
    worktree_sheet_id: int | None, restyle: bool, midnight: bool = False,
    fresh: frozenset = frozenset(),
) -> str:
    """Apply the look unless the marker says it is already there at this
    version. ``restyle`` forces a pass on a sheet that just gained a column
    or a tab, whatever the marker says.

    Its own batch, after the layout batch and the header/formula writes, for
    two reasons: the layout batch carries the migration and is the proof of
    editability, and a formatting request Google refuses must neither roll
    the migration back nor turn into ``not_editable``; and the header cells
    must exist before they are styled. The batch itself is atomic with the
    marker as its last request, so a refusal leaves no half-look and no
    marker — the next hourly check tries again. A refusal is logged (with
    no sheet id: ``_run``'s messages never carry one) and returned as
    :data:`FORMAT_FAILED`; rows are still written."""
    if sheet_style.is_formatted(meta) and not restyle:
        return FORMAT_ALREADY
    try:
        live = _run(
            svc.spreadsheets().get(
                spreadsheetId=spreadsheet_id, fields=sheet_style.FORMAT_READ_FIELDS
            ),
            what="format read",
        )
        requests = sheet_style.format_requests(
            live, inbox_sheet_id=inbox_sheet_id, upcoming_sheet_id=upcoming_sheet_id,
            worktree_sheet_id=worktree_sheet_id,
            **({"midnight": True, "fresh": fresh} if midnight else {}),
        )
        _run(
            svc.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ),
            what="formatting",
        )
    except SheetsUnavailable as exc:
        logger.warning(
            "a12: the sheet's formatting was not applied (%s); rows are still written and "
            "formatting is retried on the next check", exc,
        )
        return FORMAT_FAILED
    logger.info("a12: sheet formatting applied (version %s)", sheet_style.FORMAT_VERSION)
    return FORMAT_APPLIED


def _migration_requests(inbox_sheet_id: int) -> list[dict]:
    """Legacy → current, as structural requests applied in order at the head
    of the layout batch: each new column inserted at its index (existing
    cells, formatting, the hidden id column and her Status dropdown all shift
    right with it), then row 1 rewritten to the current agent header. One
    ``batchUpdate`` is atomic — the sheet is never left half-migrated."""
    requests: list[dict] = [
        {
            "insertDimension": {
                "range": {
                    "sheetId": inbox_sheet_id,
                    "dimension": "COLUMNS",
                    "startIndex": index,
                    "endIndex": index + 1,
                },
                "inheritFromBefore": True,
            }
        }
        for index, _name in MIGRATION_INSERTS
    ]
    requests.append({
        "updateCells": {
            "start": {"sheetId": inbox_sheet_id, "rowIndex": 0, "columnIndex": 0},
            "rows": [{"values": [
                {"userEnteredValue": {"stringValue": name}} for name in AGENT_COLUMNS
            ]}],
            "fields": "userEnteredValue",
        }
    })
    return requests


def _layout_requests(inbox_sheet_id: int) -> list[dict]:
    return [
        {
            "updateSheetProperties": {
                "properties": {"sheetId": inbox_sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }
        },
        {
            "updateDimensionProperties": {
                "range": {
                    "sheetId": inbox_sheet_id,
                    "dimension": "COLUMNS",
                    "startIndex": COL_MESSAGE_ID - 1,
                    "endIndex": COL_MESSAGE_ID,
                },
                "properties": {"hiddenByUser": True},
                "fields": "hiddenByUser",
            }
        },
        {
            "setDataValidation": {
                "range": {
                    "sheetId": inbox_sheet_id,
                    "startRowIndex": 1,
                    "startColumnIndex": COL_STATUS - 1,
                    "endColumnIndex": COL_STATUS,
                },
                "rule": {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [{"userEnteredValue": option} for option in STATUS_OPTIONS],
                    },
                    "showCustomUi": True,
                    "strict": False,
                },
            }
        },
    ]


def _first_row(value_range: dict) -> list[str]:
    values = value_range.get("values") or []
    return [str(cell) for cell in values[0]] if values else []


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #

def id_rows(spreadsheet_id: str, *, svc=None) -> dict[str, int]:
    """``{message_id: 1-based row}`` from the hidden column, read once per
    fire together with row 1. The first occurrence wins if she ever
    duplicated a row by hand.

    Row 1 must be the current agent header: every write is by column
    position, and a legacy or edited header means the id column is not
    where the layout looks. That is :class:`LayoutMismatch`, raised before
    anything is written — never an empty map that would write every message
    a second time.

    The row numbers are for deciding what is already on the sheet. They are
    not addresses: :func:`write_rows` reads its own, at the moment it writes."""
    svc = svc or service()
    data = _run(
        svc.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[INBOX_HEADER_RANGE, MESSAGE_ID_RANGE],
        ),
        what="id column read",
    )
    ranges = data.get("valueRanges") or []
    _require_current_header(_first_row(ranges[0] if ranges else {}))
    out: dict[str, int] = {}
    ids = (ranges[1] if len(ranges) > 1 else {}).get("values") or []
    for row_number, row in enumerate(ids, start=1):
        if row_number == 1:
            continue  # the header
        value = str(row[0]).strip() if row else ""
        if value and value not in out:
            out[value] = row_number
    return out


def _require_current_header(head: list[str]) -> None:
    if header_state(head) != HEADER_CURRENT:
        raise LayoutMismatch(
            "The Inbox tab's header row does not match the agent's columns; nothing was written."
        )


def read_inbox(spreadsheet_id: str, *, svc=None) -> list[list[str]]:
    """Every Inbox row from 2 down, as raw cells, HER columns included.

    The one read in this module that looks at Status and Notes, and it is
    read-only: the Worktree needs to know what she has already marked Done or
    Ignore, and no rule can know that from the agent's own columns. Row 1 is
    dropped, and rows come back ragged exactly as Sheets returns them —
    :func:`worktree.from_row` reads by column index and treats a short row as
    blank cells.

    Called only by the Worktree pass, and only when that pass has decided a
    rebuild is warranted; the write path reads two narrow columns instead."""
    svc = svc or service()
    data = _run(
        svc.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id, ranges=[INBOX_HEADER_RANGE, INBOX_ROWS_RANGE],
        ),
        what="inbox read",
    )
    ranges = data.get("valueRanges") or []
    _require_current_header(_first_row(ranges[0] if ranges else {}))
    rows = (ranges[1] if len(ranges) > 1 else {}).get("values") or []
    return [[str(cell) for cell in row] for row in rows[1:]]


# ---- the chat's one read (chat P1) -----------------------------------------

#: The newest Inbox rows one question reads (rows are inserted newest first)
#: and the Worktree rows (the tab holds at most ``worktree.MAX_PROCESSES``).
CHAT_INBOX_ROWS = 400
CHAT_WORKTREE_ROWS = 200
#: The chat read's socket deadline: the whole answer has 28 s.
CHAT_READ_TIMEOUT_SECONDS = 15
CHAT_INBOX_RANGE = f"{INBOX_TAB}!A2:{LAST_COL}{CHAT_INBOX_ROWS + 1}"
CHAT_WORKTREE_RANGE = f"{WORKTREE_TAB}!A2:{column_letter(len(WORKTREE_HEADERS))}{CHAT_WORKTREE_ROWS + 1}"
#: ``ChatWindow.worktree_state``: the Worktree was read; it is not the
#: agent's tab (hers, or none) so it was not asked for; or its row 1 is not
#: the agent's header, so its rows were not used.
CHAT_WORKTREE_READ = "read"
CHAT_WORKTREE_NOT_OURS = "not_ours"
CHAT_WORKTREE_LAYOUT = "layout"


@dataclass(frozen=True)
class ChatWindow:
    """What one chat question reads off her sheet. ``inbox``: the newest
    :data:`CHAT_INBOX_ROWS` Inbox rows, top down, raw cells with her Status
    and Notes, ragged as Sheets returns them. ``worktree``: the Worktree's
    rows, or ``None`` when they were not read or not usable (the state says
    which)."""

    inbox: list[list[str]]
    worktree: list[list[str]] | None
    worktree_state: str


def read_chat_window(
    spreadsheet_id: str, *, worktree: bool, deadline: float | None = None, svc=None,
) -> ChatWindow:
    """ONE ``values.batchGet``, read-only, as the hub's service account:
    ``Inbox!A1:Z1`` (the header), ``Inbox!A2:K401``, and — only when
    ``worktree`` (the tab is the agent's) — ``Worktree!A1:Z1`` and
    ``Worktree!A2:H201``. The same cost for a 300-row inbox and a 33k-row one.

    Never a misread: an Inbox row 1 that is not the agent's current header is
    :class:`LayoutMismatch` (the columns may not be where the layout looks);
    a Worktree row 1 that is not the Worktree header leaves the Worktree out
    (``worktree_state = layout``, logged) and the Inbox rows are still used;
    an answer that does not carry every range asked for is
    :class:`SheetsUnavailable`. ``deadline`` (a ``time.monotonic()`` value)
    bounds the retry: no attempt starts that could not end before it.

    Cells as STORED, dates as SHOWN. Midnight shows the Worktree's Latest URL
    as "Open email" by its number format (``sheet_style.LINK_NUMBER_FORMAT``),
    so a formatted read answers the words and every open conversation was
    lost (found on the owner's sheet, 2026-12-09). ``FORMULA`` answers the
    text the agent wrote — and a formula as its source, never its result —
    while ``FORMATTED_STRING`` keeps a real date in the Inbox the text the
    row parse reads (a serial number would drop the row). Every other cell
    the agent writes is text, the same under either option."""
    ranges = [INBOX_HEADER_RANGE, CHAT_INBOX_RANGE]
    if worktree:
        ranges += [WORKTREE_HEADER_RANGE, CHAT_WORKTREE_RANGE]
    svc = svc or service(timeout=CHAT_READ_TIMEOUT_SECONDS)
    with within_deadline(deadline):
        data = _run(
            svc.spreadsheets().values().batchGet(
                spreadsheetId=spreadsheet_id, ranges=ranges,
                valueRenderOption="FORMULA", dateTimeRenderOption="FORMATTED_STRING",
            ),
            what="chat read", attempt_seconds=CHAT_READ_TIMEOUT_SECONDS,
        )
    found = data.get("valueRanges") or []
    if len(found) != len(ranges):
        raise SheetsUnavailable(f"Sheets chat read answered {len(found)} of {len(ranges)} ranges")
    _require_current_header(_first_row(found[0]))
    inbox = [[str(cell) for cell in row] for row in (found[1].get("values") or [])]
    if not worktree:
        return ChatWindow(inbox=inbox, worktree=None, worktree_state=CHAT_WORKTREE_NOT_OURS)
    head = [str(cell).strip() for cell in _first_row(found[2])]
    if head[: len(WORKTREE_HEADERS)] != list(WORKTREE_HEADERS):
        logger.warning("a12 chat: the Worktree tab's header row is not the agent's; its rows were not used")
        return ChatWindow(inbox=inbox, worktree=None, worktree_state=CHAT_WORKTREE_LAYOUT)
    rows = [[str(cell) for cell in row] for row in (found[3].get("values") or [])]
    return ChatWindow(inbox=inbox, worktree=rows, worktree_state=CHAT_WORKTREE_READ)


def write_worktree(
    spreadsheet_id: str, rows: list[list[str]], *, previous_rows: int = 0, svc=None
) -> int:
    """Rewrite the Worktree tab's body in ONE ``values.update``.

    The tab is derived data with no cell of hers in it, so it is replaced
    rather than reconciled. Rows left over from a longer previous build are
    blanked in the same rectangle — ``previous_rows`` is what the connection
    document remembers writing — so no stale process is left below the new
    list and no second ``values.clear`` call is needed. Nothing outside
    ``Worktree!A2:H`` is ever touched, and the values are RAW because a
    Process title is a subject line.

    Returns the number of real rows written."""
    width = len(WORKTREE_HEADERS)
    height = max(len(rows), int(previous_rows or 0))
    if height <= 0:
        return 0
    padded = [list(row) + [""] * (width - len(row)) for row in rows]
    padded += [[""] * width for _ in range(height - len(rows))]
    svc = svc or service()
    _run(
        svc.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=WORKTREE_ROWS_RANGE.format(last=height + 1),
            valueInputOption="RAW",
            body={"values": padded},
        ),
        what="worktree write",
    )
    return len(rows)


def _raw_only(requests: list[dict], *, what: str = "the plan") -> None:
    """The plan's cells carry the model's words, and a view's carry subject
    lines and sender names, so nothing in them may be entered as anything but
    text: every ``updateCells`` value must be a ``stringValue`` (or nothing).
    A request that is not is a programming error, raised before anything is
    sent."""
    for request in requests:
        for row in (request.get("updateCells") or {}).get("rows") or []:
            for value in row.get("values") or []:
                entered = set(value.get("userEnteredValue") or {})
                if entered - {"stringValue"}:
                    raise ValueError(f"{what} writes text only; a non-text cell value was refused")


def _views_only(requests: list[dict], sheet_ids: set[int]) -> None:
    """A view write is cell text on the agent's own view tabs and nothing
    else: every request must be an ``updateCells`` that starts at a cell of a
    sheet in ``sheet_ids``. No other kind of request, no ``range`` form (which
    clears what it does not name), and no request without a sheet id — which
    Sheets would read as the first tab. Raised before anything is sent.

    One exception, and exactly it: ``{"clearBasicFilter": {"sheetId": id}}``
    for an id in ``sheet_ids`` — the filter she may have set on a tab the
    agent is about to rewrite whole (``focus_tabs.content_requests``). Any
    other shape of that request, or any other sheet, is refused like the
    rest; a filter on the Inbox tab can never be reached from here."""
    for request in requests:
        if set(request) == {"clearBasicFilter"}:
            cleared = request["clearBasicFilter"]
            own = isinstance(cleared, dict) and set(cleared) == {"sheetId"} and (
                type(cleared["sheetId"]) is int and cleared["sheetId"] in sheet_ids
            )
            if own:
                continue
            raise ValueError(
                "a view write reaches only the agent's own view tabs; a request for another "
                "tab was refused"
            )
        update = request.get("updateCells")
        if len(request) != 1 or not isinstance(update, dict) or "range" in update:
            raise ValueError("a view write is only cell text; another kind of request was refused")
        if (update.get("start") or {}).get("sheetId") not in sheet_ids:
            raise ValueError(
                "a view write reaches only the agent's own view tabs; a request for another "
                "tab was refused"
            )


def write_views(
    spreadsheet_id: str, requests: list[dict], *, sheet_ids: set[int], svc=None,
    hold: Hold | None = None,
) -> None:
    """The agent's view tabs — the Worktree's body and every focus tab that
    changed — as ONE ``batchUpdate``: at most one write call for a build,
    whatever number of tabs it touches, and atomic, so they never disagree.

    ``sheet_ids`` are the tabs this write is for, each one the agent's own
    by its marker. Before anything is sent the requests are checked against
    them (:func:`_views_only`) and for text (:func:`_raw_only`): cells are
    addressed by sheet id, never by title, so a tab she renamed is still
    found, a tab she made in its place is never written to (an id that is
    gone refuses the whole batch), and the Inbox tab cannot be reached at
    all. Every rectangle is replaced whole, so the batch says the same thing
    however often it is sent and goes through the shared retry — and only
    the lease's holder sends it: ``hold`` is made to outlast every retry
    first."""
    if not requests:
        return
    _views_only(requests, {int(sheet_id) for sheet_id in sheet_ids})
    _raw_only(requests, what="a view")
    svc = svc or service()
    if hold is not None:
        hold.cover(RETRIED_COVER_SECONDS)
    _run(
        svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
        what="views write",
    )


def write_plan(
    spreadsheet_id: str, requests: list[dict], *, svc=None, hold: Hold | None = None,
    timeout: float | None = None,
) -> None:
    """Today's plan on the Dashboard tab, as ONE ``batchUpdate`` of the
    requests ``dashboard.plan_requests`` / ``notice_requests`` build.

    Every value is a ``stringValue`` and the link is a text run
    (:func:`_raw_only` refuses anything else). The cells are addressed by the
    Dashboard's sheet id, never by its title, so a tab she renamed is still
    found and a tab she made in its place is never written to (an id that is
    gone is a refusal). The batch says the same thing however often it is
    sent, so it goes through the shared retry — and only the lease's holder
    sends it: ``hold`` is made to outlast every retry first.

    ``timeout`` (with no ``svc``) builds the client with that socket deadline
    instead of :data:`SHEETS_TIMEOUT_SECONDS` — for the one best-effort
    notice a disconnect writes, which must not hold the disconnect up."""
    if not requests:
        return
    _raw_only(requests)
    svc = svc or (service(timeout) if timeout is not None else service())
    if hold is not None:
        hold.cover(RETRIED_COVER_SECONDS)
    _run(
        svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}),
        what="plan write",
    )


_UNREAD_LABELS = frozenset({NEEDS_REVIEW, CATEGORY_LABELS[NEEDS_REVIEW]})


def blank_action_ids(spreadsheet_id: str, *, svc=None) -> list[str]:
    """Message ids whose row has a Category but an empty Action — rows
    written before the Action column existed — in sheet order. Rows still
    marked needs review belong to the retry path. Read only while the
    one-time re-triage of old rows is running."""
    svc = svc or service()
    columns = (COL_MESSAGE_ID, COL_ACTION, COL_CATEGORY)
    data = _run(
        svc.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[f"{INBOX_TAB}!{column_letter(c)}:{column_letter(c)}" for c in columns],
        ),
        what="action column read",
    )
    ranges = data.get("valueRanges") or []

    def column(i: int) -> list[str]:
        values = (ranges[i] if i < len(ranges) else {}).get("values") or []
        return [str(r[0]).strip() if r else "" for r in values]

    ids, actions, categories = column(0), column(1), column(2)
    out: list[str] = []
    for index in range(1, len(ids)):  # index 0 is the header row
        message_id = ids[index]
        action = actions[index] if index < len(actions) else ""
        category = categories[index] if index < len(categories) else ""
        if message_id and not action and category and category not in _UNREAD_LABELS:
            if message_id not in out:
                out.append(message_id)
    return out


@dataclass(frozen=True)
class Written:
    """Where one fire's rows are after :func:`write_rows`."""

    #: 1-based row of each new row, in the order the rows were given.
    new_rows: list[int] = field(default_factory=list)
    #: ``message id -> 1-based row`` for every update that found its row.
    updated: dict[str, int] = field(default_factory=dict)
    #: Ids whose row is no longer on the sheet — she deleted it while the fire
    #: was working. Nothing was written for them.
    missing: list[str] = field(default_factory=list)


def _column(value_range: dict) -> list[str]:
    return [_text(row[0]) if row else "" for row in value_range.get("values") or []]


def _text(cell) -> str:
    """A stored cell as the text it would be typed as: a whole number she
    turned a Message ID into reads as its digits, not as ``1.9e+15``."""
    if isinstance(cell, float) and cell.is_integer():
        return str(int(cell))
    return str(cell).strip()


def _id_of(row: list[str]) -> str:
    return str(row[COL_MESSAGE_ID - 1]).strip() if len(row) >= COL_MESSAGE_ID else ""


@dataclass(frozen=True)
class _Rows:
    """Where everything is, read immediately before a write."""

    shape: _Shape
    inbox_sheet_id: int
    #: The Date column as stored, header included.
    dates: list
    #: ``message id -> 0-based row index``, first occurrence.
    where: dict[str, int]
    #: The index just past the last row that holds a date or an id.
    end: int


def _read_rows(spreadsheet_id: str, svc) -> _Rows:
    """The tab's shape and stamp FIRST, then the positions: a batch of the
    agent's that lands after the first read moves the stamp on, and Sheets
    then refuses the batch planned from the second."""
    shape = _shape(spreadsheet_id, svc, hidden_rows=False)
    inbox = _inbox_of(shape.meta)
    data = _run(
        svc.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[INBOX_HEADER_RANGE, DATE_RANGE, MESSAGE_ID_RANGE],
            # As stored, not as displayed: a Date she shows as 9/10/2026 is
            # still the date it is.
            valueRenderOption="UNFORMATTED_VALUE",
        ),
        what="row position read",
    )
    ranges = data.get("valueRanges") or []
    _require_current_header(_first_row(ranges[0] if ranges else {}))
    dates = _stored(ranges[1] if len(ranges) > 1 else {})
    ids = _column(ranges[2] if len(ranges) > 2 else {})
    where: dict[str, int] = {}
    for index, message_id in enumerate(ids):
        if index and message_id and message_id not in where:
            where[message_id] = index
    return _Rows(
        shape=shape, inbox_sheet_id=int((inbox.get("properties") or {}).get("sheetId") or 0),
        dates=dates, where=where, end=max(len(dates), len(ids), 1),
    )


def _as_found(rows: _Rows, new_rows: list[list[str]], updates: dict[str, list[str]]) -> Written:
    """Where this write's rows are on a sheet that already holds them."""
    return Written(
        new_rows=[rows.where.get(_id_of(row), -1) + 1 for row in new_rows],
        updated={mid: rows.where[mid] + 1 for mid in updates if mid in rows.where},
        missing=[mid for mid in updates if mid not in rows.where],
    )


def write_rows(
    spreadsheet_id: str, new_rows: list[list[str]],
    updates: dict[str, list[str]] | None = None, *, svc=None, hold: Hold | None = None,
) -> Written:
    """Everything one fire writes to Inbox, as ONE atomic ``batchUpdate``.

    ``new_rows`` are the agent's cells of messages not yet on the sheet;
    ``updates`` is ``{message id: the agent's cells}`` for rows that are.
    ``hold`` is the fire's lease: proved with the store before the positions
    are read, and required to outlast the send.

    Nothing here trusts a row number from earlier in the fire. The Date and
    Message ID columns are read now, immediately before the write — nothing
    but the planning stands between that read and the send — and from that
    read alone: every update is addressed to the row its id is on at this
    moment, and every new row is given its place newest-first
    (``sheet_layout.place``). New rows are inserted, so no existing cell is
    ever written over and a row of hers only ever moves down, whole. Only
    columns A:I are written, as text that is never evaluated.

    One batch means all of it lands or none of it does, and the batch is
    sent ONCE. It is addressed by row index, so the same batch applied twice
    would put a message on another message's row; it is therefore never sent
    again as it stands. When no answer comes back, the sheet is read again:
    a batch that did land is recognised by its stamp and reported where its
    rows are, and one that did not is planned afresh from what the sheet
    holds now. The stamp's ID is taken from the reading the batch was
    planned on, so if the first send lands late after all — or another
    fire's batch got in first — Sheets refuses the second, whole.

    Safe to repeat: a new row whose id is on the sheet already is not
    written a second time; it is reported on the row it already has."""
    updates = dict(updates or {})
    if not new_rows and not updates:
        return Written()
    svc = svc or service()
    token = uuid.uuid4().hex
    sent_before: int | None = None  # the sequence an unanswered or refused send was planned on
    refusal: SheetsRefused | None = None
    for attempt in range(WRITE_ATTEMPTS):
        if attempt:
            time.sleep(WRITE_BACKOFF_SECONDS[min(attempt, len(WRITE_BACKOFF_SECONDS)) - 1])
        if hold is not None:
            hold.prove()
        rows = _read_rows(spreadsheet_id, svc)
        if rows_stamped_by(rows.shape.meta, token):
            logger.warning("a12: a row write's reply was lost, but the sheet shows it applied")
            return _as_found(rows, new_rows, updates)
        if refusal is not None and rows_sequence(rows.shape.meta) == sent_before:
            raise refusal  # nothing else was written: the sheet refused the batch itself

        fresh = [pos for pos, row in enumerate(new_rows) if _id_of(row) not in rows.where]
        blocks = place(rows.dates, [str(new_rows[p][COL_DATE - 1]) for p in fresh], end=rows.end)
        found = {mid: rows.where[mid] for mid in updates if mid in rows.where}
        rows_of_new = [0] * len(new_rows)
        for position, row in zip(fresh, landed(blocks, len(fresh))):
            rows_of_new[position] = row
        for position, row in enumerate(new_rows):
            if not rows_of_new[position]:
                rows_of_new[position] = pushed(rows.where[_id_of(row)], blocks) + 1
        written = Written(
            new_rows=rows_of_new,
            updated={mid: pushed(index, blocks) + 1 for mid, index in found.items()},
            missing=[mid for mid in updates if mid not in rows.where],
        )
        requests = update_requests(
            rows.inbox_sheet_id, {index: updates[mid] for mid, index in found.items()}
        ) + insert_requests(
            rows.inbox_sheet_id, blocks, [new_rows[p] for p in fresh],
            grid_rows=rows.shape.grid_rows, merges=rows.shape.merges,
        )
        if not requests:
            return written
        requests = rows_stamp(rows.shape.meta, token=token, now_epoch=int(time.time())) + requests
        if hold is not None:
            hold.cover(SEND_COVER_SECONDS)
        sent_before, refusal = rows_sequence(rows.shape.meta), None
        try:
            _send_once(
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=spreadsheet_id, body={"requests": requests}
                ),
                what="row write",
            )
        except SheetsUnsure as exc:
            logger.warning("a12: %s; reading the sheet before anything is sent again", exc)
            continue
        except SheetsRefused as exc:
            # Atomic: none of it was applied. Whether it was the stamp that
            # was refused — a batch landed since the read — is on the sheet.
            refusal = exc
            continue
        return written

    if hold is not None:
        hold.prove()
    rows = _read_rows(spreadsheet_id, svc)
    if rows_stamped_by(rows.shape.meta, token):
        logger.warning("a12: a row write's reply was lost, but the sheet shows it applied")
        return _as_found(rows, new_rows, updates)
    if refusal is not None:
        raise refusal
    raise SheetsUnreachable(
        f"Sheets row write got no answer in {WRITE_ATTEMPTS} attempts and the sheet does not "
        "show it; nothing was written."
    )


# --------------------------------------------------------------------------- #
# The Closer's notes (``closer.py``)
# --------------------------------------------------------------------------- #

#: What :func:`write_closer_notes` found for one message.
NOTE_WRITTEN = "written"
NOTE_ALREADY = "already"
NOTE_HERS = "hers"
NOTE_GONE = "gone"


def write_closer_notes(
    spreadsheet_id: str, notes: dict[str, str], *, prefix: str, svc=None,
) -> dict[str, str]:
    """Put each ``{message id: text}`` into the Notes cell of that message's
    Inbox row — ONLY where its Status and its Notes are both blank. The one
    write into her columns the agent makes, and it never writes over anything:
    a row with a Status or a Note of hers is ``hers`` and is left alone; a
    Note that already starts with ``prefix`` (an earlier write that landed
    before its record did) is ``already``; a message with no row is ``gone``.

    Rows are found by reading the hidden id column, Status and Notes in ONE
    read just before the ONE write (RAW: the text carries a model's words),
    so a row she moved is found where it is now."""
    if not notes:
        return {}
    svc = svc or service()
    status_col, notes_col = column_letter(COL_STATUS), column_letter(COL_NOTES)
    data = _run(
        svc.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[INBOX_HEADER_RANGE, MESSAGE_ID_RANGE, f"{INBOX_TAB}!{status_col}:{notes_col}"],
        ),
        what="closer notes read",
    )
    ranges = data.get("valueRanges") or []
    _require_current_header(_first_row(ranges[0] if ranges else {}))
    ids = (ranges[1] if len(ranges) > 1 else {}).get("values") or []
    hers = (ranges[2] if len(ranges) > 2 else {}).get("values") or []
    out = {message_id: NOTE_GONE for message_id in notes}
    writes: list[dict] = []
    for row_number, row in enumerate(ids, start=1):
        message_id = str(row[0]).strip() if row and row_number > 1 else ""
        if message_id not in notes or out[message_id] != NOTE_GONE:
            continue
        cells = hers[row_number - 1] if row_number - 1 < len(hers) else []
        status = str(cells[0]).strip() if len(cells) > 0 else ""
        note = str(cells[1]).strip() if len(cells) > 1 else ""
        if not status and note.startswith(prefix):
            out[message_id] = NOTE_ALREADY
        elif status or note:
            out[message_id] = NOTE_HERS
        else:
            out[message_id] = NOTE_WRITTEN
            writes.append({"range": f"{INBOX_TAB}!{notes_col}{row_number}", "values": [[notes[message_id]]]})
    if writes:
        _run(
            svc.spreadsheets().values().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"valueInputOption": "RAW", "data": writes},
            ),
            what="closer notes write",
        )
    return out
