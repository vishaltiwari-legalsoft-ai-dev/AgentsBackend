"""The mail log turned into a list of open work. Pure rules; no I/O, no model.

A **process is one Gmail thread**. Phase 1 derives everything from facts the
agent already has — the thread id it now stores per message, the row the
triage already wrote, and her own Status cell — with plain rules that can be
read off this module and argued with. Nothing here calls a model, and nothing
here guesses: a fact that is missing produces an empty cell, never a filler.

The rules, in one place:

* **Title** — the thread's earliest subject with ``Re:``/``Fwd:``/``RE[2]:``
  and friends stripped. Earliest, because that is the subject Gmail itself
  shows for the thread, so the name here matches what she sees there.
* **Type** — the most demanding category present in the thread, ranked by
  :data:`TYPE_PRIORITY`. A thread that starts as an update and turns into a
  request is an *Action required* thread; ``needs_review`` ranks last because
  it is an absence of information, not a kind of work.
* **Status** — decided by who sent the LAST message. Her own connected
  address means the ball is with the other side (``Waiting on them``);
  anyone else's means it is with her (``Waiting on us``). Either side can go
  quiet, and silence of :data:`CHASE_SILENCE_DAYS` days or more says so in
  the same column: ``Chasing`` when they owe her the reply, and
  ``Overdue reply`` when she owes them one and has marked nothing in the
  thread Done or Ignore. Four words, one column, both of them alarms.
* **Next action** — the Action text of the most recent message that has one
  and that she has not marked Done or Ignore. The code-stamped "no action"
  wording is not an action.
* **Waiting since** — whole days between the last message and today, in
  :data:`triage.TEAM_TIMEZONE`, written as plain language.
* **Due** — the earliest deadline in the thread that is still open (its row
  is not Done or Ignore). Overdue ones are kept: an obligation that has
  passed is still hers to close.
* **Mails** / **Latest** — how many of the thread's messages the agent knows
  about, and a link to the most recent one that is on the sheet (a sent
  marker has no row and no subject, so there is nothing of it to open).

**Sent mail is markers, not rows.** The agent reads the ids, thread ids and
timestamps of what she sent — never a subject, a recipient or a body — so
that "who sent the last message" is a fact. A marker
(:func:`from_marker`) is a :class:`ThreadMessage` with ``on_sheet`` false and
nothing in it but a time: it decides the Status, the Waiting-since and the
Mails count, and contributes nothing to the Title, Type, Next action or Due.
A marker whose timestamp has not been read yet is not a message at all — it
is dropped, so a half-ingested thread reads exactly as it did before rather
than wrongly.

**What fits on the tab.** It holds :data:`MAX_PROCESSES` rows. When there
are more open processes than that, the :data:`RECENT_RESERVED` threads with
the most recent mail are always on it. The remaining rows go first to the
threads that ask something (:attr:`Process.asks`), those where she owes the
next move before those where the other side does, and then to the rest, each
most urgent first, alarms leading (:func:`select`). Without the reserve,
an inbox with more old alarms than the tab has rows could never show a thread
that began today; without the asks going first, FYIs that only went quiet
would push a week-old request off the tab, and the Dashboard, which counts
this tab, would say no one is waiting. The order of the rows on the tab is the
same either way.

What never becomes a process: a thread whose every message is a newsletter,
promotion or automated alert (:data:`NOISE_CATEGORIES`) — one alert inside a
real conversation does not hide it, but a thread made only of them is not
work; and a thread with no row on the sheet at all, which is mail she sent
into a conversation the agent never ingested and can therefore neither name
nor describe. What stops being one: a thread whose every row she has marked
Done or Ignore, and a thread silent for :data:`CLOSED_AFTER_SILENT_DAYS`
days.

Phase 2 (a model merging several threads into one process, a "where it
stands" line, a suggested next step) replaces :func:`group` and
:func:`describe` and nothing else: every rule below reads a
:class:`ThreadMessage` and writes a :class:`Process`, so a model that emits
the same :class:`Process` fits without touching the sheet, the store or the
pipeline.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from .sheet_layout import (
    CATEGORY_KEYS, CATEGORY_LABELS, COL_CATEGORY, COL_DATE, COL_DEADLINE, COL_FROM,
    COL_MESSAGE_ID, COL_STATUS, COL_ACTION, COL_SUBJECT, COL_SUMMARY, NO_ACTION, STATUS_DONE,
    WORKTREE_HEADERS, message_link,
)
from .triage import NEEDS_REVIEW, TEAM_TIMEZONE

#: Silence this long is something to act on, whichever side owes the reply.
CHASE_SILENCE_DAYS = 3
#: A thread nobody has touched for this long is over, whatever its rows say.
#: 30 days: longer than any follow-up cadence either live inbox shows, and
#: short enough that the tab stays a work list rather than an archive.
CLOSED_AFTER_SILENT_DAYS = 30
#: Her Status values that close a row. ``Done`` is the layout's; ``Ignore``
#: is the fourth dropdown option and means the same thing here.
CLOSED_ROW_STATUSES = frozenset({STATUS_DONE.lower(), "ignore"})
#: Categories that are never work on their own.
NOISE_CATEGORIES = frozenset({"newsletter_promo", "notification"})
#: Most demanding first. The thread's Type is the first of these it contains.
TYPE_PRIORITY: tuple[str, ...] = (
    "action_required", "reply_needed", "finance", "meeting",
    "fyi", "other", "notification", "newsletter_promo", NEEDS_REVIEW,
)

STATUS_WAITING_ON_US = "Waiting on us"
STATUS_WAITING_ON_THEM = "Waiting on them"
#: They owe us a reply and have been quiet: go after them.
STATUS_CHASING = "Chasing"
#: WE owe them a reply and have been quiet, and she has marked nothing in the
#: thread Done or Ignore — so this is not a thing she decided to let go, it is
#: a thing she has not got to. It is the same alarm as a chase, pointed the
#: other way, and it is the one the live inboxes will actually raise.
STATUS_OVERDUE_REPLY = "Overdue reply"
#: Both alarms. These sort above everything and share the red row.
CHASE_STATUSES = frozenset({STATUS_CHASING, STATUS_OVERDUE_REPLY})
#: "Your move": the last message is not hers, so the next one is.
YOUR_MOVE_STATUSES = frozenset({STATUS_WAITING_ON_US, STATUS_OVERDUE_REPLY})
#: What "Waiting since" says for a thread whose last message came today; any
#: other wait is a number of days. The Dashboard sorts on the cell, so it
#: reads this word from here rather than keeping a copy.
WAITING_TODAY = "today"

#: The most rows the tab is ever given. The true count of open processes is
#: recorded on the connection document either way, never guessed at.
MAX_PROCESSES = 200
#: Of those rows, how many are kept for the threads with the most recent mail
#: when not everything fits. A quarter: the tab is still mostly what is most
#: urgent, and fifty is more new conversations than either live inbox starts
#: in a day.
RECENT_RESERVED = 50

#: The focus tabs (v2). "Act within 3 days" takes a due date from today
#: through this many days ahead.
ACT_WITHIN_DAYS = 3
#: How long a request stays on that tab once it is late: a due date that
#: passed this many days ago or less, or an undated request that has waited
#: on her this long or less. Past it the conversation has "slipped": it leaves
#: the tab, stays on the Worktree, and is only counted (owner decision D1).
SLIPPED_AFTER_DAYS = 14
#: The most conversations a focus tab lists. The true count is recorded and
#: said on the tab either way.
FOCUS_MAX_ROWS = 100
#: Of those rows, how many are held for UNDATED requests that wait on her,
#: when that many qualify. Dated rows lead the tab, and an inbox with a
#: hundred passed dates would otherwise show nothing that came in this week.
FOCUS_UNDATED_RESERVED = 30
#: How long an UNDATED request the Sorter read as "later" stays on
#: "Long-term" after its conversation went quiet, in days since its last
#: message. Longer than :data:`CLOSED_AFTER_SILENT_DAYS` on purpose — a plan
#: is not over because nobody wrote for a month — and exactly as long as the
#: store keeps the reading (``firestore_repo.INBOX_ROUTES_KEEP_DAYS``, pinned
#: by a test): a row cannot outlive the reading that put it there.
LATER_KEPT_SILENT_DAYS = 90
#: The Sorter's two quieter readings, as the focus rules are handed them
#: (``sorter.WHEN_LATER`` / ``WHEN_OPTIONAL``, pinned by a test). This module
#: imports nothing of the Sorter: a reading reaches it as a plain word the
#: caller has already checked against the facts it was made on.
READ_NOW = "now"
READ_LATER = "later"
READ_OPTIONAL = "optional"
#: The most distinct subjects of one conversation a work tab's words are
#: matched against (:attr:`Process.subjects`). A thread renamed twenty times
#: is rare; the cap keeps a 300-message thread's cost bounded.
ROUTING_SUBJECTS_MAX = 20
#: "New in 24 hours" on the Dashboard (S6): the newest email she did not
#: send arrived this many hours ago or less (:func:`new_lately`).
NEW_WITHIN_HOURS = 24
#: The most of a ``From`` header that is ever parsed. The patterns that take
#: addresses and links out of a display name are quadratic in its length, and
#: a header is third-party text of any size (a 20,000-character one took
#: seconds, for every thread, on every build). A display name is tens of
#: characters and an address at most 254: what is parsed is the header's
#: first :data:`FROM_HEADER_HEAD_CHARS` characters — the name — and its last
#: :data:`FROM_HEADER_TAIL_CHARS` — where the real, bracketed address is.
FROM_HEADER_MAX_CHARS = 1000
FROM_HEADER_TAIL_CHARS = 320
FROM_HEADER_HEAD_CHARS = FROM_HEADER_MAX_CHARS - FROM_HEADER_TAIL_CHARS

#: ``Re:``, ``Fwd:``, ``FW:``, ``RE[2]:``, ``Antwort:``, ``Re :`` … repeated.
_REPLY_PREFIX = re.compile(
    r"^\s*(?:re|aw|antwort|fwd?|vs|sv|rif|res|odp|encaminhada)\s*(?:\[\d+\])?\s*:\s*",
    re.IGNORECASE,
)
#: The address of a ``From``/``To`` header is the bracketed group at its very
#: END. Not the first one: a display name may carry a ``<…>`` of its own —
#: ``"Boss <her@firm.com>" <attacker@x.test>`` — and reading the first would
#: make ``sent_by`` take a stranger's mail for hers (security F3, 2026-12-02).
_ANGLE_ADDRESS = re.compile(r"<([^<>]+)>\s*$")


def strip_reply_prefixes(subject: str) -> str:
    """``"Re: Fwd: RE[2]: Lease"`` → ``"Lease"``. Whitespace collapsed."""
    text = " ".join(str(subject or "").split())
    while True:
        stripped = _REPLY_PREFIX.sub("", text, count=1)
        if stripped == text:
            return text.strip()
        text = stripped


def _capped(header: str) -> str:
    """A ``From`` header no longer than :data:`FROM_HEADER_MAX_CHARS`: whole
    when it is that short (every real one is), else its head and its tail
    with one space between — the name is at the start and the bracketed
    address at the very end, and nothing in the middle of such a header is
    either."""
    text = str(header or "")
    if len(text) <= FROM_HEADER_MAX_CHARS:
        return text
    return text[:FROM_HEADER_HEAD_CHARS] + " " + text[-FROM_HEADER_TAIL_CHARS:]


def email_address(header: str) -> str:
    """The bare address out of a ``From``/``To`` header, lowercased: the
    bracketed group at the end of it (:data:`_ANGLE_ADDRESS`). A header with
    no closing bracketed group is taken whole, because that is what a bare
    address looks like. ``""`` when there is nothing to read."""
    text = _capped(header).strip()
    match = _ANGLE_ADDRESS.search(text)
    if match:
        text = match.group(1)
    text = text.strip().strip("<>").strip()
    return text.lower() if "@" in text else ""


#: One run of characters with no space, bracket or quote in it.
_ATOM = r"[^\s<>()\[\]{}\"',;“”‘’]+"
#: Whatever brackets or quotes hug an address or a link inside a display name.
_OPENERS, _CLOSERS = r"[(\[<{\"'“‘]*", r"[)\]>}\"'”’]*"
_ADDRESS_LIKE = re.compile(_OPENERS + _ATOM + "@" + _ATOM + _CLOSERS)
_URL_LIKE = re.compile(_OPENERS + r"(?:[a-z][a-z0-9+.-]*://|www\.)" + _ATOM + _CLOSERS, re.IGNORECASE)
_A_BARE_ADDRESS = re.compile(_ATOM + "@" + _ATOM)
_NAME_EDGES = " \t,;:|-–—\"'“”‘’"
_NAME_WRAPPERS = (("(", ")"), ("[", "]"), ("{", "}"), ("<", ">"))


def _tidy_name(name: str) -> str:
    """What is left of a display name once addresses and links are out of
    it: stray separators and quotes off the ends, a pair of brackets that
    wraps the whole of it off, and a bracket left without its partner out."""
    name = " ".join(name.split())
    while True:
        before = name
        name = name.strip(_NAME_EDGES)
        for opener, closer in _NAME_WRAPPERS:
            if name.count(opener) != name.count(closer):
                name = name.replace(opener, " ").replace(closer, " ")
            elif len(name) >= 2 and name.startswith(opener) and name.endswith(closer) \
                    and name.count(opener) == 1:
                name = name[1:-1]
            name = name.replace(opener + closer, " ")
        name = " ".join(name.split())
        if name == before:
            return name


def display_name(header: str) -> str:
    """Who a ``From`` header says wrote, as a name — never an address and
    never a link, whatever shape the header has.

    The display name is everything before the bracketed address at the
    header's end (:data:`_ANGLE_ADDRESS`), with every address-like and
    link-like token taken out of it, the brackets or quotes around such a
    token with it: ``Riya Shah (riya@acme.example)``, ``"Riya Shah
    [riya@…]"``, ``riya@… (Riya Shah)`` and ``"Riya Shah <riya@…>" <relay@…>``
    all read ``Riya Shah``.

    When nothing is left — a bare address, or an address repeated as its own
    name — it is the mailbox part before the ``@`` of the header's REAL
    address (the bracketed one at the end; ``billing``), which is all the
    header says about who it is. Never the mailbox of an address quoted
    inside the display name: that is whatever the sender chose to type.
    ``""`` only for a header that names nobody.

    Only :func:`_capped` of the header is parsed, so the cost is bounded
    whatever a sender puts in it."""
    text = " ".join(_capped(header).split())
    real = _ANGLE_ADDRESS.search(text)
    name = text[: real.start()] if real else text
    name = _tidy_name(_ADDRESS_LIKE.sub(" ", _URL_LIKE.sub(" ", name)))
    if name:
        return name
    address = real.group(1).strip() if real else ""
    if not real:
        bare = _A_BARE_ADDRESS.search(text)
        address = bare.group(0) if bare else ""
    return address.split("@", 1)[0].strip("<>").lower() if "@" in address else ""


def sent_by(sender_header: str, connected_address: str) -> bool:
    """Did the connected mailbox itself send this? Address comparison only —
    a display name is not identity."""
    wanted = email_address(connected_address) or str(connected_address or "").strip().lower()
    address = email_address(sender_header)
    return bool(wanted) and bool(address) and address == wanted


@dataclass(frozen=True)
class ThreadMessage:
    """One tracked message, as the rules need it. ``user_status`` is her own
    Status cell, verbatim; ``category`` is a triage key (or ``""`` for a row
    that was never triaged).

    ``on_sheet`` is false for a **sent marker**: mail she sent, known only by
    its id, thread and time. It carries no subject, no category, no action and
    no deadline — not because they were dropped, but because they were never
    read."""

    message_id: str
    thread_id: str
    received_at: datetime | None
    subject: str
    category: str
    action: str | None
    deadline: date | None
    from_me: bool
    user_status: str = ""
    on_sheet: bool = True
    #: The row's From cell, verbatim. "" for a sent marker, which has none.
    sender: str = ""
    #: The row's Summary cell, verbatim — the triage's one-line account of the
    #: email. On no Worktree cell; the Sorter reads it. "" for a sent marker.
    summary: str = ""

    @property
    def closed(self) -> bool:
        return str(self.user_status or "").strip().lower() in CLOSED_ROW_STATUSES

    @property
    def open_action(self) -> str:
        text = str(self.action or "").strip()
        if not text or text == NO_ACTION or self.closed:
            return ""
        return text


@dataclass(frozen=True)
class Process:
    """One row of the Worktree tab, before it is turned into cells."""

    thread_id: str
    title: str
    type_label: str
    status: str
    next_action: str
    waiting_days: int
    due: date | None
    mails: int
    latest_link: str
    #: When the thread's last message arrived (or was sent). ``None`` when its
    #: Date cell could not be read. Decides nothing on the row itself — only
    #: which processes are kept when there are too many (:func:`select`).
    latest_at: datetime | None = None
    #: The other side, by name: who sent the latest message on the sheet that
    #: she did not (:func:`display_name`). "" when nobody else wrote. On no
    #: Worktree cell — the focus tabs' From column.
    counterpart: str = ""
    #: For the focus tabs only, and on no Worktree cell: what the conversation
    #: still asks once a row she marked Done or Ignore is taken to close every
    #: OLDER row of its thread with it (:func:`_still_asked`). The Worktree's
    #: own ``next_action`` and ``due`` keep their rule — a thread is done only
    #: when every row is. ``None`` on a process built by hand: the focus rules
    #: then read ``next_action`` and ``due`` (:func:`open_action`,
    #: :func:`open_deadlines`).
    focus_action: str | None = None
    #: Every deadline of those rows that is still open, earliest first.
    focus_deadlines: tuple[date, ...] | None = None
    #: When the email that ``focus_action`` is from arrived. ``None`` when
    #: nothing is asked, or on a process built by hand — where nothing is
    #: assumed about it.
    focus_asked_at: datetime | None = None
    #: For the Sorter only, and on no cell of any tab: who sent the email
    #: that ``focus_action`` is from (:func:`display_name`) and that email's
    #: Summary — the REQUESTER's words — kept apart from the newest row's
    #: sender and Summary, which may be anybody's ("No rush from our side"
    #: from a CC must not re-time someone else's request). All "" when the
    #: sheet says nothing, and on a process built by hand.
    focus_asked_by: str = ""
    focus_ask_summary: str = ""
    latest_from: str = ""
    latest_summary: str = ""
    #: The same two rows' bare ADDRESSES (:func:`email_address`): who the
    #: requester is, is decided by address — a display name is whatever the
    #: sender typed. "" when the row's From carries none.
    focus_asked_by_address: str = ""
    latest_from_address: str = ""
    #: Did the requester (by address) send the thread's FIRST row on the
    #: sheet? Only then is the conversation's title the requester's words.
    focus_asker_started: bool = False
    #: The newest row is one triage could not read (``needs_review``, or no
    #: Summary): nobody — no model included — knows what the newest email
    #: asks, so no reading of the older request may speak for it.
    latest_unread: bool = False
    #: The distinct sender addresses of every row that still asks something
    #: (an open action or an open deadline, after the last row she marked),
    #: sorted; "" stands for a row whose From carries no address. More than
    #: one: several people are asking, and no single reading or date may
    #: speak for the conversation (:func:`focus_place`). ``None`` on a
    #: process built by hand, where nothing is assumed.
    focus_askers: tuple[str, ...] | None = None
    #: Some row that still asks carries an action and NO deadline of its own.
    focus_undated_ask: bool = False
    #: For the work tabs (S4) only, and on no cell: the conversation's
    #: distinct subjects, reply prefixes off, oldest first, at most
    #: :data:`ROUTING_SUBJECTS_MAX` — what a work tab's words are matched
    #: against. ``()`` on a process built by hand.
    subjects: tuple[str, ...] = ()
    #: The bare address of the newest row on the sheet that she did not send
    #: (:func:`email_address`) — the other side, whose domain a work tab's
    #: signal is compared with. "" when nobody else wrote.
    counterpart_address: str = ""
    #: When the newest email she did NOT send arrived — the Dashboard's "new
    #: in 24 hours". ``None`` when nobody else wrote or its time is unknown.
    inbound_at: datetime | None = None

    @property
    def chasing(self) -> bool:
        """Is this one of the two alarms — someone owes a reply and the
        thread has gone quiet? Which side owes it is in :attr:`status`."""
        return self.status in CHASE_STATUSES

    @property
    def asks(self) -> bool:
        """Does it ask something of her: an open next action or an open due
        date? An FYI nobody answered is an ``Overdue reply`` by its status and
        still asks nothing. The Dashboard reads the same rule off the tab's
        two cells (``dashboard._ASKS_HER``)."""
        return bool(self.next_action) or self.due is not None

    @property
    def waiting_since(self) -> str:
        if self.waiting_days <= 0:
            return WAITING_TODAY
        return "1 day" if self.waiting_days == 1 else f"{self.waiting_days} days"

    def sort_key(self) -> tuple:
        """Both alarms first — whoever owes the reply — then anything with a
        due date (earliest first, so overdue leads), then the rest
        longest-waiting first. The title breaks every tie, so two builds of
        the same facts produce byte-identical rows, which is what lets the
        pipeline skip a rewrite."""
        bucket = 0 if self.chasing else (1 if self.due is not None else 2)
        due_key = self.due.toordinal() if self.due is not None else 0
        return (bucket, due_key, -self.waiting_days, self.title.lower(), self.thread_id)

    def recency_key(self) -> tuple:
        """Most recent mail first; a thread whose time could not be read is
        last. The same tie-breakers as :meth:`sort_key`, for the same reason:
        the same facts must always choose the same rows."""
        if self.latest_at is None:
            return (1, 0.0, self.title.lower(), self.thread_id)
        return (0, -self.latest_at.timestamp(), self.title.lower(), self.thread_id)


def group(messages: list[ThreadMessage]) -> dict[str, list[ThreadMessage]]:
    """Messages by thread id, each thread oldest first. A message with no
    thread id belongs to no process yet (its id has not been backfilled) and
    is dropped here — the caller counts those separately."""
    threads: dict[str, list[ThreadMessage]] = {}
    for message in messages:
        thread_id = str(message.thread_id or "").strip()
        if thread_id:
            threads.setdefault(thread_id, []).append(message)
    for thread in threads.values():
        thread.sort(key=_chronological)
    return threads


def _chronological(message: ThreadMessage) -> tuple:
    """Oldest first. A message whose Date cell could not be read sorts before
    every dated one rather than pretending to be now."""
    received = message.received_at
    return (1, received.timestamp(), message.message_id) if received else (0, 0.0, message.message_id)


def rows_of(thread: list[ThreadMessage]) -> list[ThreadMessage]:
    """The thread's messages that have a row on the sheet — everything the
    triage actually read. The rest are sent markers."""
    return [m for m in thread if m.on_sheet]


def is_noise(thread: list[ThreadMessage]) -> bool:
    """Every row of it is a newsletter, a promotion or an automated alert,
    and she never wrote into it. Answering something makes it a
    conversation, whatever its rows were classified as."""
    rows = rows_of(thread)
    if not rows:
        return False  # judged by :func:`has_row` instead
    return all(m.category in NOISE_CATEGORIES for m in rows) and not any(
        m.from_me for m in thread
    )


def has_row(thread: list[ThreadMessage]) -> bool:
    """Is any of this on the sheet? A thread of nothing but sent markers is
    mail she sent into a conversation the agent never ingested: it has no
    subject to name it and no triage to describe it, so it is not a process."""
    return any(m.on_sheet for m in thread)


def is_closed(thread: list[ThreadMessage], *, today: date) -> bool:
    """Her bookkeeping lives on rows, so "all done" is judged on rows; going
    quiet is judged on the whole thread, her own replies included."""
    if not thread:
        return True
    rows = rows_of(thread)
    if rows and all(m.closed for m in rows):
        return True
    return _waiting_days(thread[-1], today=today) >= CLOSED_AFTER_SILENT_DAYS


def _waiting_days(last: ThreadMessage, *, today: date) -> int:
    if last.received_at is None:
        return 0
    return max(0, (today - last.received_at.date()).days)


def _title(thread: list[ThreadMessage]) -> str:
    for message in thread:  # oldest first — Gmail names a thread the same way
        title = strip_reply_prefixes(message.subject)
        if title:
            return title
    for message in reversed(thread):
        title = strip_reply_prefixes(message.subject)
        if title:
            return title
    return "(no subject)"


def _type_label(thread: list[ThreadMessage]) -> str:
    present = {m.category for m in thread if m.category}
    for category in TYPE_PRIORITY:
        if category in present:
            return CATEGORY_LABELS.get(category, category)
    return ""


def _status(last: ThreadMessage, thread: list[ThreadMessage], *, waiting_days: int) -> str:
    """Who owes the next move, and whether the wait has become an alarm.

    Pinned, in full: the LAST message decides the side. Sent by the connected
    mailbox → they owe us, and ``CHASE_SILENCE_DAYS`` of silence makes it a
    ``Chasing``. Sent by anyone else → we owe them, and the same silence makes
    it an ``Overdue reply`` — unless she has marked some row of the thread
    Done or Ignore, which means she has dealt with it and does not need
    telling twice."""
    quiet = waiting_days >= CHASE_SILENCE_DAYS
    if last.from_me:
        return STATUS_CHASING if quiet else STATUS_WAITING_ON_THEM
    if quiet and not any(m.closed for m in rows_of(thread)):
        return STATUS_OVERDUE_REPLY
    return STATUS_WAITING_ON_US


def _next_action(thread: list[ThreadMessage]) -> str:
    for message in reversed(thread):  # newest first
        action = message.open_action
        if action:
            return action
    return ""


def _due(thread: list[ThreadMessage]) -> date | None:
    open_deadlines = [m.deadline for m in thread if m.deadline and not m.closed]
    return min(open_deadlines) if open_deadlines else None


def _latest_link(thread: list[ThreadMessage]) -> str:
    """The newest message of the thread that is on the sheet. Gmail opens the
    whole conversation from any message in it, and a sent marker has no row
    and no link of its own, so this always resolves to something she can
    open."""
    for message in reversed(rows_of(thread)):
        return message_link(message.message_id)
    return ""


def _counterpart(thread: list[ThreadMessage]) -> str:
    for message in reversed(rows_of(thread)):  # newest first
        if not message.from_me and str(message.sender or "").strip():
            return display_name(message.sender)
    return ""


def _inbound(thread: list[ThreadMessage]) -> ThreadMessage | None:
    """The newest row on the sheet that she did not send, or ``None``."""
    for message in reversed(rows_of(thread)):  # newest first
        if not message.from_me:
            return message
    return None


def _subjects(thread: list[ThreadMessage]) -> tuple[str, ...]:
    """The conversation's distinct subjects (case ignored), reply prefixes
    off, oldest first, at most :data:`ROUTING_SUBJECTS_MAX`."""
    seen: set[str] = set()
    out: list[str] = []
    for message in rows_of(thread):
        subject = strip_reply_prefixes(message.subject)
        if subject and subject.casefold() not in seen:
            seen.add(subject.casefold())
            out.append(subject)
            if len(out) == ROUTING_SUBJECTS_MAX:
                break
    return tuple(out)


def _still_asked(thread: list[ThreadMessage]) -> list[ThreadMessage]:
    """The messages of a thread that came AFTER the newest row she marked
    Done or Ignore. For the focus tabs, marking a row closes every older row
    of its conversation with it: the row she ticks is the latest email, and
    she means "this is dealt with", not "this one email is". Mail that came
    after it is open again."""
    last_closed = max(
        (index for index, message in enumerate(thread) if message.on_sheet and message.closed),
        default=-1,
    )
    return thread[last_closed + 1:]


def _asking(messages: list[ThreadMessage]) -> ThreadMessage | None:
    """The newest of ``messages`` that carries an open action — the email a
    focus tab's "Next action" is read from."""
    for message in reversed(messages):  # newest first
        if message.open_action:
            return message
    return None


def describe(thread_id: str, thread: list[ThreadMessage], *, today: date) -> Process:
    """One thread's :class:`Process`. The caller has already decided the
    thread has a row and is neither noise nor closed."""
    last = thread[-1]
    waiting_days = _waiting_days(last, today=today)
    asked = _still_asked(thread)
    asking = _asking(asked)
    rows = rows_of(thread)
    newest = rows[-1] if rows else None
    asking_rows = [m for m in asked if m.on_sheet and not m.closed and (m.open_action or m.deadline)]
    asker = email_address(asking.sender) if asking is not None else ""
    inbound = _inbound(thread)
    return Process(
        thread_id=thread_id,
        title=_title(thread),
        type_label=_type_label(thread),
        status=_status(last, thread, waiting_days=waiting_days),
        next_action=_next_action(thread),
        waiting_days=waiting_days,
        due=_due(thread),
        mails=len(thread),
        latest_link=_latest_link(thread),
        latest_at=last.received_at,
        counterpart=_counterpart(thread),
        focus_action=asking.open_action if asking is not None else "",
        focus_deadlines=tuple(sorted({m.deadline for m in asked if m.deadline and not m.closed})),
        focus_asked_at=asking.received_at if asking is not None else None,
        focus_asked_by=display_name(asking.sender) if asking is not None else "",
        focus_ask_summary=str(asking.summary or "").strip() if asking is not None else "",
        latest_from=display_name(newest.sender) if newest is not None else "",
        latest_summary=str(newest.summary or "").strip() if newest is not None else "",
        focus_asked_by_address=asker,
        latest_from_address=email_address(newest.sender) if newest is not None else "",
        focus_asker_started=bool(asker) and bool(rows) and email_address(rows[0].sender) == asker,
        latest_unread=newest is not None and (
            newest.category == NEEDS_REVIEW or not str(newest.summary or "").strip()),
        focus_askers=tuple(sorted({email_address(m.sender) for m in asking_rows})),
        focus_undated_ask=any(m.open_action and not m.deadline for m in asking_rows),
        subjects=_subjects(thread),
        counterpart_address=email_address(inbound.sender) if inbound is not None else "",
        inbound_at=inbound.received_at if inbound is not None else None,
    )


@dataclass(frozen=True)
class Worktree:
    """What one build produced. ``total`` is every open process;
    ``processes`` is the ones that fit :data:`MAX_PROCESSES`
    (:func:`select`), in the tab's order."""

    processes: list[Process]
    total: int
    #: Tracked messages with no thread id yet — the backfill has not reached
    #: them, so they are in no process. Reported, never silently dropped.
    untagged: int = 0
    #: Sent markers that made it into a process, i.e. how much of the Status
    #: column is standing on read facts rather than on the absence of them.
    sent_used: int = 0
    #: Every open process, the ones the tab has no row for included. Today's
    #: plan picks from these: with more asks than rows, the tab keeps the
    #: longest-waiting ones and the plan wants the fresh ones.
    all_open: list[Process] = field(default_factory=list)
    #: For the focus tabs ONLY, and only when the build was asked for them
    #: (``build(..., dormant=True)``): conversations closed for nothing but
    #: silence that still ask something and may still be a plan
    #: (:func:`_still_a_plan`). In no count above, on no Worktree row, and
    #: never handed to the Dashboard or to Today's plan.
    dormant: list[Process] = field(default_factory=list)


def select(processes: list[Process]) -> list[Process]:
    """The processes that get the tab's rows, in the tab's order.

    Everything, when everything fits. Otherwise the
    :data:`RECENT_RESERVED` threads with the most recent mail, then the most
    urgent of the rest until the tab is full: those that ask something and
    wait on her, then the others that ask something, then those that do not —
    and all of them together sorted the way the tab is always sorted, so a
    row is where she expects it whichever rule kept it."""
    ranked = sorted(processes, key=Process.sort_key)
    if len(ranked) <= MAX_PROCESSES:
        return ranked
    recent = sorted(ranked, key=Process.recency_key)[:RECENT_RESERVED]
    kept = {process.thread_id for process in recent}
    urgent = [process for process in ranked if process.thread_id not in kept]
    hers = (STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_US)
    urgent.sort(key=lambda p: (not p.asks, p.asks and p.status not in hers))  # stable: the tab's order in each
    return sorted(
        [*recent, *urgent[: MAX_PROCESSES - len(recent)]], key=Process.sort_key
    )


def _still_a_plan(thread: list[ThreadMessage], *, today: date) -> bool:
    """Is this conversation — closed by :func:`is_closed` — closed for
    nothing but silence, and still something the focus tabs may hold: an open
    due date that has not slipped, or an open request whose last message is
    within :data:`LATER_KEPT_SILENT_DAYS`? Deliberately a day wider than the
    rules on both counts: ``today`` here is the team's, the rules count on
    the spreadsheet's own calendar (:func:`focus_place`), and they decide."""
    rows = rows_of(thread)
    if not thread or (rows and all(m.closed for m in rows)):
        return False
    asked = _still_asked(thread)
    if any(
        m.deadline and not m.closed and (m.deadline - today).days >= -(SLIPPED_AFTER_DAYS + 1)
        for m in asked
    ):
        return True
    return _asking(asked) is not None and \
        _waiting_days(thread[-1], today=today) <= LATER_KEPT_SILENT_DAYS + 1


def build(messages: list[ThreadMessage], *, today: date, dormant: bool = False) -> Worktree:
    """Every open process, most in need of chasing first.

    ``dormant`` also keeps aside (:attr:`Worktree.dormant`) the conversations
    that silence alone closed and that may still be a plan — for the focus
    tabs, which must not lose a request due in two months to the 30-day
    close. It changes nothing else the build returns."""
    untagged = len({m.message_id for m in messages if not str(m.thread_id or "").strip()})
    processes: list[Process] = []
    quiet: list[Process] = []
    sent_used = 0
    for thread_id, thread in group(messages).items():
        if not has_row(thread) or is_noise(thread):
            continue
        if is_closed(thread, today=today):
            if dormant and _still_a_plan(thread, today=today):
                quiet.append(describe(thread_id, thread, today=today))
            continue
        processes.append(describe(thread_id, thread, today=today))
        sent_used += sum(1 for m in thread if not m.on_sheet)
    return Worktree(
        processes=select(processes), total=len(processes),
        untagged=untagged, sent_used=sent_used, all_open=processes, dormant=quiet,
    )


# --------------------------------------------------------------------------- #
# The focus tabs — which open conversations need her now. Rules only.
# --------------------------------------------------------------------------- #

#: Where :func:`focus_place` puts a conversation. :func:`focus_of`, the Act
#: tab's own question, never answers ``long``.
FOCUS_ACT = "act"
FOCUS_LONG = "long"
FOCUS_SLIPPED = "slipped"
FOCUS_NONE = ""


def days_waited(process: Process, *, local: datetime) -> int:
    """Whole days since the conversation's last message, counted on the
    calendar ``local`` is in — the spreadsheet's own. The Worktree's
    ``waiting_days`` counts the same wait on the team's calendar and is left
    exactly as it is; for a sheet in another zone the two can differ by a
    day. A last message whose time could not be read has waited 0 days, as
    on the Worktree."""
    if process.latest_at is None:
        return 0
    return max(0, (local.date() - process.latest_at.astimezone(local.tzinfo).date()).days)


def open_action(process: Process) -> str:
    """What the conversation still asks her to do, for the focus tabs: the
    newest open action among the rows that came after the last one she marked
    Done or Ignore (:attr:`Process.focus_action`)."""
    return process.next_action if process.focus_action is None else process.focus_action


def open_deadlines(process: Process) -> tuple[date, ...]:
    """Every deadline of the conversation that is still open, for the focus
    tabs, earliest first (:attr:`Process.focus_deadlines`)."""
    if process.focus_deadlines is not None:
        return process.focus_deadlines
    return (process.due,) if process.due is not None else ()


def focus_due(process: Process, *, local: datetime) -> date | None:
    """The due date the focus tabs go by: the earliest open deadline that has
    NOT slipped (passed :data:`SLIPPED_AFTER_DAYS` days ago or less, or still
    ahead). A long conversation with a deadline nobody closed three weeks ago
    and another for tomorrow is about tomorrow's. ``None`` when it has no
    open deadline, or every one of them has slipped."""
    today = local.date()
    live = [due for due in open_deadlines(process) if (due - today).days >= -SLIPPED_AFTER_DAYS]
    return min(live) if live else None


def asked_lately(process: Process, *, local: datetime) -> bool:
    """Did an email that still asks something of her arrive in this
    conversation within the last :data:`SLIPPED_AFTER_DAYS` days of the
    sheet's calendar, with the next move hers? What brings a conversation
    whose dates have all slipped back onto the tab (:func:`focus_of`)."""
    asked_at = process.focus_asked_at
    if asked_at is None or not open_action(process) or process.status not in YOUR_MOVE_STATUSES:
        return False
    return (local.date() - asked_at.astimezone(local.tzinfo).date()).days <= SLIPPED_AFTER_DAYS


def focus_of(process: Process, *, local: datetime) -> str:
    """Where one open conversation stands for the focus tabs. The whole rule,
    in one place:

    It must still ask something of her — an open action or an open deadline
    among the rows that came after the last one she marked Done or Ignore
    (:func:`open_action`, :func:`open_deadlines`). An FYI nobody answered is
    on no focus tab, and neither is a conversation whose latest email she has
    marked. Then, **with an open due date**, the date alone decides, whoever
    owes the next move — a reply does not clear a dated row; marking it does.
    The date is the earliest open one that has not slipped (:func:`focus_due`):

    * (a) today through :data:`ACT_WITHIN_DAYS` days ahead → ``act``;
    * (b) passed :data:`SLIPPED_AFTER_DAYS` days ago or less → ``act``;
    * every open due date passed longer ago than that → ``slipped`` — unless
      an email that still asks something arrived in the conversation within
      the last :data:`SLIPPED_AFTER_DAYS` days and the next move is hers
      (:func:`asked_lately`): then it is back on the tab as an UNDATED row,
      with that email's action and no due date. Dates nobody closed must not
      hide a request that came this week;
    * further ahead → neither (slice S2's "Long-term").

    **Without one**, it is hers only when the next move is
    (:data:`YOUR_MOVE_STATUSES`); a conversation the other side owes the next
    move on (``Waiting on them`` / ``Chasing``) is on neither tab (decision
    D4). Then:

    * (c) waited :data:`SLIPPED_AFTER_DAYS` days or less → ``act``.
    * waited longer → ``slipped``.

    This is the rule with no reading of the Sorter's, and it is the Act tab's
    question only: :func:`focus_place` is the whole rule — the reading of an
    undated request, and "Long-term" for a date further ahead.

    ``local`` is now in the SPREADSHEET's own zone: a due date is "today"
    when the sheet's ``TODAY()`` says it is, and the wait is counted on the
    same calendar (:func:`days_waited`), so the words on the tab never
    contradict why a row is on it. Whose move it is stays the build's
    (:attr:`Process.status`)."""
    place = focus_place(process, local=local)
    return FOCUS_NONE if place == FOCUS_LONG else place


def focus_place(
    process: Process, *, local: datetime, when: str | None = None, dormant: bool = False,
) -> str:
    """:func:`focus_of`, with slice S2's two additions: "Long-term", and the
    Sorter's reading of a request that has no usable date. One rule for both
    tabs, so a conversation is never on both and the words on each can be
    read off it.

    **With a usable due date** (:func:`focus_due` — the earliest open one
    that has not slipped) the date alone decides, exactly as before, and
    ``when`` is not looked at: through :data:`ACT_WITHIN_DAYS` days ahead, or
    passed :data:`SLIPPED_AFTER_DAYS` days ago or less → ``act``; further
    ahead → ``long``. A reading never moves a dated conversation.

    **Without one** — no open date, or every one of them slipped — ``when``
    is what the Sorter (or she) read the request as, already checked by the
    caller against the facts it was made on (``sorter.effective_when``);
    ``None`` is "not sorted", and so is any word but the two below:

    * :data:`READ_LATER`, the next move hers, something still asked, and the
      conversation quiet for :data:`LATER_KEPT_SILENT_DAYS` days or less →
      ``long``, however long it has waited: a plan does not slip;
    * :data:`READ_LATER` otherwise, or :data:`READ_OPTIONAL`, where
      :func:`focus_of` says ``act`` or ``slipped`` → on neither tab, and not
      counted as slipped;
    * anything else → exactly :func:`focus_of`'s answer. Not sorted yet
      counts as ``act`` when it is her move.

    ``dormant`` is a conversation the Worktree closed for silence alone
    (:attr:`Worktree.dormant`). It is held to the same dated rule — so a
    request due in two months stays, moves to ``act`` when its date is near,
    and leaves once that date has slipped. Undated, it is kept only by a
    ``later`` reading (``long``); one that HOLDS a reading which is no longer
    ``later`` — it was re-read as :data:`READ_NOW` — is ``slipped``, and so
    counted: a request she was shown as a plan never drops off every tab
    unseen. With no reading at all it is closed, as it always was.

    **Several askers** (:func:`many_askers`: more than one address has a
    request still open in the conversation): no one reading and no one
    person's date may speak for it. ``when`` is not looked at, and the
    conversation is placed by the MOST URGENT of its asks
    (:func:`_place_of_many`): a far-off date one participant named does not
    take another's undated request off Act."""
    deadlines = open_deadlines(process)
    if not (deadlines or open_action(process)):
        return FOCUS_NONE
    due = focus_due(process, local=local) if deadlines else None
    if many_askers(process):
        return _place_of_many(process, due, bool(deadlines), local=local, dormant=dormant)
    if due is not None:
        return FOCUS_ACT if (due - local.date()).days <= ACT_WITHIN_DAYS else FOCUS_LONG
    hers = process.status in YOUR_MOVE_STATUSES
    kept = hers and bool(open_action(process)) \
        and days_waited(process, local=local) <= LATER_KEPT_SILENT_DAYS
    if when == READ_LATER and kept:
        return FOCUS_LONG
    if dormant:
        return FOCUS_SLIPPED if when == READ_NOW and kept else FOCUS_NONE
    place = _undated_place(process, bool(deadlines), local=local)
    return FOCUS_NONE if when in (READ_LATER, READ_OPTIONAL) and place else place


def _undated_place(process: Process, dated_once: bool, *, local: datetime) -> str:
    """Slice one's answer for a conversation with no usable date. Every date
    it had has slipped (``dated_once``): back on Act only for an ask that
    came lately (:func:`asked_lately`). Never dated: hers to move and waited
    :data:`SLIPPED_AFTER_DAYS` days or less → Act; longer → slipped; the
    other side's move → neither tab."""
    if dated_once:
        return FOCUS_ACT if asked_lately(process, local=local) else FOCUS_SLIPPED
    if process.status not in YOUR_MOVE_STATUSES:
        return FOCUS_NONE
    return FOCUS_ACT if days_waited(process, local=local) <= SLIPPED_AFTER_DAYS else FOCUS_SLIPPED


def many_askers(process: Process) -> bool:
    """Do more than one address have a request still open in this
    conversation (:attr:`Process.focus_askers`)? A participant who adds an
    ask of their own to someone else's thread — "separately, here is an
    optional survey", "no rush on mine" — must not become the voice of the
    whole conversation: such a thread is never sent to the Sorter, no stored
    reading is applied to it, and :func:`focus_place` goes by the most urgent
    of its asks."""
    return process.focus_askers is not None and len(process.focus_askers) > 1


#: Most urgent first.
_URGENCY = (FOCUS_ACT, FOCUS_LONG, FOCUS_SLIPPED)


def _undated_ask_place(process: Process, *, local: datetime) -> str:
    """Where the conversation's UNDATED ask puts it, by slice one's rule (c):
    hers to move and waited :data:`SLIPPED_AFTER_DAYS` days or less → Act;
    longer → slipped; the other side's move → nowhere."""
    if not process.focus_undated_ask or process.status not in YOUR_MOVE_STATUSES:
        return FOCUS_NONE
    return FOCUS_ACT if days_waited(process, local=local) <= SLIPPED_AFTER_DAYS else FOCUS_SLIPPED


def _place_of_many(
    process: Process, due: date | None, dated_once: bool, *, local: datetime, dormant: bool,
) -> str:
    """A conversation several people are asking in: the most urgent of what
    its asks come to by the rules alone. Its earliest usable date — whoever
    named it — gives ``act`` or ``long``; an ask with no date of its own
    gives what slice one's undated rule gives; with no usable date at all it
    is slice one's undated answer. A quiet (``dormant``) one is held by a
    date only."""
    places = []
    if due is not None:
        places.append(FOCUS_ACT if (due - local.date()).days <= ACT_WITHIN_DAYS else FOCUS_LONG)
    if not dormant:
        places.append(
            _undated_ask_place(process, local=local) if due is not None
            else _undated_place(process, dated_once, local=local))
    return next((place for place in _URGENCY if place in places), FOCUS_NONE)


def tab_due(process: Process, *, local: datetime) -> date | None:
    """The date a focus tab SHOWS and sorts a conversation by:
    :func:`focus_due`, except for the one case where the conversation is not
    on its tab because of that date — several people are asking, the earliest
    date is further out than Act reaches, and someone's undated ask has put
    it on Act all the same. That row is an undated one ("Waiting 2 days", no
    due date), like every other row that is there for an undated ask."""
    due = focus_due(process, local=local)
    if due is None or not many_askers(process) or (due - local.date()).days <= ACT_WITHIN_DAYS:
        return due
    return None if _undated_ask_place(process, local=local) == FOCUS_ACT else due


def _act_order(process: Process, due: date | None) -> tuple:
    """Dated first, earliest date first — so the most overdue leads and the
    soonest due follows — then the undated, newest mail first. ``due`` is the
    date the tab goes by (:func:`focus_due`). The same tie-breakers as the
    Worktree's, for the same reason: the same facts must produce
    byte-identical rows."""
    if due is not None:
        return (0, due.toordinal(), 0, 0.0, process.title.lower(), process.thread_id)
    return (1, 0, *process.recency_key())


@dataclass(frozen=True)
class Focus:
    """One focus tab's build. ``shown`` is what fits :data:`FOCUS_MAX_ROWS`,
    in the tab's order; the counts are of everything that qualifies."""

    shown: list[Process]
    total: int
    #: Of ``total``, how many have a due date that has passed.
    overdue: int = 0
    #: Conversations that would be here had they not slipped. Counted only.
    slipped: int = 0
    #: Of ``shown``, how many have no date ("Long-term" explains them).
    undated: int = 0
    #: Of ``total``, how many are hers to move (:data:`YOUR_MOVE_STATUSES`)
    #: and how many had an email from someone else in the last
    #: :data:`NEW_WITHIN_HOURS` (:func:`new_lately`) — the Dashboard's counts.
    your_move: int = 0
    new_24h: int = 0


def new_lately(process: Process, *, local: datetime) -> bool:
    """Did the newest email she did not send arrive within the last
    :data:`NEW_WITHIN_HOURS` of ``local`` (now, on the sheet's clock)? An
    email whose time is unknown is not new."""
    arrived = process.inbound_at
    if arrived is None:
        return False
    return (local - arrived).total_seconds() <= NEW_WITHIN_HOURS * 3600


def _placed(
    processes: list[Process], *, local: datetime, readings: dict[str, str] | None,
    dormant: list[Process] | tuple[Process, ...],
) -> list[tuple[str, Process]]:
    """``(place, conversation)`` for every open conversation and, after them,
    every quiet plan (:func:`focus_place`). ``readings`` is
    ``{thread id: word}``; a conversation not in it is not sorted."""
    readings = readings or {}
    placed = [
        (focus_place(process, local=local, when=readings.get(process.thread_id)), process)
        for process in processes
    ]
    placed += [
        (focus_place(process, local=local, when=readings.get(process.thread_id), dormant=True), process)
        for process in dormant
    ]
    return placed


def act_view(
    processes: list[Process], *, local: datetime, readings: dict[str, str] | None = None,
    dormant: list[Process] | tuple[Process, ...] = (),
) -> Focus:
    """ "Act within 3 days", from every open conversation of a build
    (``Worktree.all_open`` — not just the rows the Worktree tab has room for).
    ``local`` is now in the spreadsheet's own zone (:func:`focus_of`).

    ``readings`` and ``dormant`` are slice S2's (:func:`focus_place`): with
    neither, this is the tab slice S1 shipped, row for row."""
    today = local.date()
    places = _placed(processes, local=local, readings=readings, dormant=dormant)
    acting = sorted(
        ((process, tab_due(process, local=local)) for place, process in places if place == FOCUS_ACT),
        key=lambda pair: _act_order(*pair),
    )
    dated = [process for process, due in acting if due is not None]
    undated = [process for process, due in acting if due is None]
    # The order is the tab's own — dated first — but when not everything fits,
    # the dated rows may not take the rows held for undated requests.
    held = min(FOCUS_UNDATED_RESERVED, len(undated))
    dated_shown = dated[: FOCUS_MAX_ROWS - held]
    return Focus(
        shown=dated_shown + undated[: FOCUS_MAX_ROWS - len(dated_shown)], total=len(acting),
        overdue=sum(1 for _process, due in acting if due is not None and due < today),
        slipped=sum(1 for place, _p in places if place == FOCUS_SLIPPED),
        your_move=sum(1 for process, _due in acting if process.status in YOUR_MOVE_STATUSES),
        new_24h=sum(1 for process, _due in acting if new_lately(process, local=local)),
    )


def long_view(
    processes: list[Process], *, local: datetime, readings: dict[str, str] | None = None,
    dormant: list[Process] | tuple[Process, ...] = (),
) -> Focus:
    """ "Long-term": what is asked of her and is not for the next
    :data:`ACT_WITHIN_DAYS` days — a due date further out, or no date and
    read as "later" (:func:`focus_place`). Dated rows first, soonest first;
    then the ones with no date, newest mail first; the same cap as Act, and
    the same tie-breakers, so the same facts are the same rows."""
    planned = sorted(
        ((process, tab_due(process, local=local))
         for place, process in _placed(processes, local=local, readings=readings, dormant=dormant)
         if place == FOCUS_LONG),
        key=lambda pair: _act_order(*pair),
    )
    shown = planned[:FOCUS_MAX_ROWS]
    today = local.date()
    return Focus(
        shown=[process for process, _due in shown], total=len(planned),
        undated=sum(1 for _process, due in shown if due is None),
        overdue=sum(1 for _process, due in planned if due is not None and due < today),
        your_move=sum(1 for process, _due in planned if process.status in YOUR_MOVE_STATUSES),
        new_24h=sum(1 for process, _due in planned if new_lately(process, local=local)),
    )


# --------------------------------------------------------------------------- #
# Reading the Inbox tab back, and writing the Worktree tab's cells
# --------------------------------------------------------------------------- #

#: How ``sheet_layout.agent_values`` writes the Date cell.
DATE_CELL_FORMAT = "%Y-%m-%d %H:%M"
#: 0-based positions of the cells a process is derived from, by name, so a
#: column that moves moves them with it.
_CELL = {
    name: col - 1 for name, col in (
        ("date", COL_DATE), ("sender", COL_FROM), ("subject", COL_SUBJECT),
        ("category", COL_CATEGORY), ("summary", COL_SUMMARY), ("action", COL_ACTION),
        ("deadline", COL_DEADLINE), ("message_id", COL_MESSAGE_ID), ("user_status", COL_STATUS),
    )
}


def _cell(cells: list[str], name: str) -> str:
    index = _CELL[name]
    return str(cells[index]).strip() if index < len(cells) else ""


def _received_at(cell: str) -> datetime | None:
    try:
        return datetime.strptime(cell, DATE_CELL_FORMAT).replace(tzinfo=TEAM_TIMEZONE)
    except ValueError:
        return None


def _deadline(cell: str) -> date | None:
    try:
        return date.fromisoformat(cell)
    except ValueError:
        return None


def from_row(
    cells: list[str], *, connected_address: str, thread_ids: dict[str, str]
) -> ThreadMessage | None:
    """One Inbox row → a :class:`ThreadMessage`, or ``None`` when the row
    carries no message id (a blank row, or one she typed herself).

    The Inbox tab is the live record: she may correct a Deadline or an Action
    by hand, and the Worktree follows her. The one fact no column holds is the
    thread id, which comes from ``thread_ids`` — the message's tracking
    document. A cell that cannot be read (a Date she reformatted, a Category
    she renamed) reads as missing, never as a guess."""
    message_id = _cell(cells, "message_id")
    if not message_id:
        return None
    label = _cell(cells, "category")
    action = _cell(cells, "action")
    return ThreadMessage(
        message_id=message_id,
        thread_id=str(thread_ids.get(message_id) or ""),
        received_at=_received_at(_cell(cells, "date")),
        subject=_cell(cells, "subject"),
        category=CATEGORY_KEYS.get(label, "other" if label else ""),
        action=action or None,
        deadline=_deadline(_cell(cells, "deadline")),
        from_me=sent_by(_cell(cells, "sender"), connected_address),
        user_status=_cell(cells, "user_status"),
        sender=_cell(cells, "sender"),
        summary=_cell(cells, "summary"),
    )


#: Marks a tracking document as a sent marker rather than a sheet row. A
#: document written before sent mail was read has no ``kind`` at all, and is
#: a row — the field is only ever added, never back-filled onto old ones.
KIND_SENT = "sent"


def is_sent_marker(doc: dict) -> bool:
    return str((doc or {}).get("kind") or "") == KIND_SENT


def from_marker(doc: dict) -> ThreadMessage | None:
    """A sent marker's tracking document → a :class:`ThreadMessage` that is
    nothing but a time and a side.

    ``None`` when the marker has no timestamp yet: the listing found it but
    the stamp read has not reached it. Dropping it is deliberate — a marker
    with no time cannot be compared against anything, and a message that
    sorts as "oldest" would silently answer "who sent the last one?" wrongly.
    The thread then reads exactly as it did before the marker existed, and
    flips the moment the stamp lands."""
    message_id = str((doc or {}).get("message_id") or "")
    thread_id = str((doc or {}).get("thread_id") or "")
    received_at = _stamp(doc.get("received_at"))
    if not message_id or not thread_id or received_at is None:
        return None
    return ThreadMessage(
        message_id=message_id, thread_id=thread_id, received_at=received_at,
        subject="", category="", action=None, deadline=None,
        from_me=True, user_status="", on_sheet=False,
    )


def _stamp(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=TEAM_TIMEZONE)


def values(process: Process) -> list[str]:
    """One process as cells, in :data:`sheet_layout.WORKTREE_HEADERS` order.
    Everything is a string written RAW: a Process title is a subject line,
    which is third-party text, and ``USER_ENTERED`` would evaluate one that
    begins with ``=``."""
    cells = {
        "Process": process.title,
        "Type": process.type_label,
        "Status": process.status,
        "Next action": process.next_action,
        "Waiting since": process.waiting_since,
        "Due": process.due.isoformat() if process.due else "",
        "Mails": str(process.mails),
        "Latest": process.latest_link,
    }
    return [cells[name] for name in WORKTREE_HEADERS]
