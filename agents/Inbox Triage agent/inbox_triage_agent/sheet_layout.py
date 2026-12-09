"""The sheet as a contract: which columns are the agent's, which are hers,
and the one formula that keeps deadlines visible. Pure; no Sheets I/O.

She reorders and edits the "Inbox" tab freely. So the agent never deletes,
never writes outside its own columns, and finds a row again by the hidden
Message ID column — the hub's own records are the checkpoint, the sheet's id
column is the reconciliation key. That is also why a reconnect after a
disconnect updates rows instead of duplicating them.

**Newest first.** A new row is INSERTED, whole, directly above the first row
that is as old as it or older (:func:`place`), so the newest mail is the
first data row and an older message found later still lands where its date
puts it. Inserting never overwrites a cell: every existing row, hers
included, moves down intact. The agent sorts the tab exactly ONCE per sheet
(:func:`sort_requests`) — whole rows, every column — to bring a sheet
written before this rule into the same order, and records that it did
(:func:`order_marker_requests`) only after reading the tab back and finding
it newest first (:func:`first_out_of_order`). A tab the sort cannot put right
(:func:`sort_blocker`) is left exactly as it is, and says why. A tab she
keeps a basic filter on is not a tab with something wrong: the sort is simply
not run, because Sheets sorts AROUND the rows a filter hides and a rewrite
would move her hidden rows out from under the filter she set
(:func:`filtered_note`). New mail is inserted at the top as on every sheet.

**One reading of a date.** Placement, the newest-first check and the decision
to sort all read a Date cell through :func:`date_key`, on the value Sheets
STORES — the agent's text, or the number behind a real date — never on how
the column happens to be displayed.

**One writer at a time, proved on the sheet.** Every batch that moves rows
carries a stamp (:func:`rows_stamp`): a developer-metadata entry whose id is
the next in a sequence. Sheets refuses to create an id that exists, and a
batch is atomic, so of two batches planned from the same reading of the tab
exactly one is applied — whether the second is another fire's or this one's
own, sent again after a reply was lost.

"Upcoming" is a formula view over "Inbox": nearest deadline first, blanks
excluded, rows she has marked Done hidden, overdue ones marked and listed
after the open ones, only the columns needed to act. Nothing the agent writes can
disturb her ordering, and nothing she reorders can break the view.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .triage import NEEDS_REVIEW

INBOX_TAB = "Inbox"
UPCOMING_TAB = "Upcoming"

#: Agent-owned columns, in sheet order (A..I). ``Message ID`` is hidden.
#: Read left to right they answer: when, who, about what, what kind, what it
#: says, what I have to do, by when.
AGENT_COLUMNS: tuple[str, ...] = (
    "Date",
    "From",
    "Subject",
    "Category",
    "Summary",
    "Action",
    "Deadline",
    "Link",
    "Message ID",
)
#: Hers, after the agent's (J, K). Written once as headers; never touched again.
USER_COLUMNS: tuple[str, ...] = ("Status", "Notes")
HEADERS: tuple[str, ...] = AGENT_COLUMNS + USER_COLUMNS

#: The agent's columns as the first release wrote them (A..H), before Action.
#: A sheet whose row 1 starts with exactly these is migrated in place by
#: inserting :data:`MIGRATION_INSERTS` — see ``sheet_writer.setup``.
LEGACY_AGENT_COLUMNS: tuple[str, ...] = (
    "Date", "From", "Subject", "Category", "Summary", "Deadline", "Link", "Message ID",
)
#: ``(0-based column index, header)`` inserted into a legacy sheet, left to
#: right. Inserting a whole column shifts every cell to its right — her Status
#: and Notes, the hidden id, their formatting — intact.
MIGRATION_INSERTS: tuple[tuple[int, str], ...] = ((AGENT_COLUMNS.index("Action"), "Action"),)

STATUS_OPTIONS: tuple[str, ...] = ("New", "In progress", "Done", "Ignore")
STATUS_DONE = "Done"
STATUS_IN_PROGRESS = "In progress"
#: Every note the Closer (``closer.py``) writes into a Notes cell starts with
#: this: ``Looks done — <why> (<date>). Email: <link>. ...``. Defined here,
#: not in ``closer``, because the sheet's own formulas must read the same
#: words (:func:`looks_done`) and ``closer`` already imports this module.
LOOKS_DONE_PREFIX = "Looks done"


def column_letter(col: int) -> str:
    """1-based column number → A1 letter (A..Z is all this sheet needs)."""
    if not 1 <= col <= 26:
        raise ValueError(f"column {col} is outside A..Z")
    return chr(ord("A") + col - 1)


#: 1-based sheet indexes, by name — nothing below hard-codes a letter.
COL_DATE = AGENT_COLUMNS.index("Date") + 1  # A
COL_FROM = AGENT_COLUMNS.index("From") + 1  # B
COL_SUBJECT = AGENT_COLUMNS.index("Subject") + 1  # C
COL_CATEGORY = AGENT_COLUMNS.index("Category") + 1  # D
COL_SUMMARY = AGENT_COLUMNS.index("Summary") + 1  # E
COL_ACTION = AGENT_COLUMNS.index("Action") + 1  # F
COL_DEADLINE = AGENT_COLUMNS.index("Deadline") + 1  # G
COL_LINK = AGENT_COLUMNS.index("Link") + 1  # H
COL_MESSAGE_ID = AGENT_COLUMNS.index("Message ID") + 1  # I
COL_STATUS = len(AGENT_COLUMNS) + USER_COLUMNS.index("Status") + 1  # J
COL_NOTES = len(AGENT_COLUMNS) + USER_COLUMNS.index("Notes") + 1  # K
LAST_COL = column_letter(len(HEADERS))  # K
LAST_AGENT_COL = column_letter(len(AGENT_COLUMNS))  # I

#: The Message ID column, whole, for the id → row map.
MESSAGE_ID_RANGE = f"{INBOX_TAB}!{column_letter(COL_MESSAGE_ID)}:{column_letter(COL_MESSAGE_ID)}"
#: The Date column, whole — read together with the ids when rows are placed.
DATE_RANGE = f"{INBOX_TAB}!{column_letter(COL_DATE)}:{column_letter(COL_DATE)}"
#: Every column of Inbox, whole — the agent's cells AND hers. Read only by
#: the Worktree pass, which needs her Status to know what is already done.
INBOX_ROWS_RANGE = f"{INBOX_TAB}!A:{LAST_COL}"
#: Row 1 of Inbox, wide enough to see a legacy or current header and hers.
INBOX_HEADER_RANGE = f"{INBOX_TAB}!A1:Z1"

#: Upcoming shows what someone needs to act, nearest deadline first: a
#: computed "Due" column, then these Inbox columns in the order CHOOSECOLS
#: picks them.
UPCOMING_COLUMNS: tuple[tuple[str, int], ...] = (
    ("Deadline", COL_DEADLINE),
    ("Action", COL_ACTION),
    ("From", COL_FROM),
    ("Subject", COL_SUBJECT),
    ("Summary", COL_SUMMARY),
    ("Received", COL_DATE),
    ("Status", COL_STATUS),
    ("Link", COL_LINK),
)
#: Values of the leading "Due" column. Chosen so that sorting it descending
#: puts every still-open deadline above every overdue one.
DUE_UPCOMING = "Upcoming"
DUE_OVERDUE = "Overdue"
UPCOMING_HEADERS: tuple[str, ...] = ("Due",) + tuple(name for name, _ in UPCOMING_COLUMNS)


WORKTREE_TAB = "Worktree"
#: The Worktree tab's columns, in sheet order (A..H). Read left to right they
#: answer: what is this, what kind, whose move, what do I do, how long has it
#: been sitting, by when, how much mail, and where is the last one. All eight
#: are the agent's: the tab is a view it rewrites, so there is deliberately no
#: column of hers here — a note would be attached to a row whose position
#: changes with the next build. Notes belong on the Inbox row, which the agent
#: never reorders and never rewrites.
WORKTREE_HEADERS: tuple[str, ...] = (
    "Process", "Type", "Status", "Next action", "Waiting since", "Due", "Mails", "Latest",
)
WORKTREE_LAST_COL = column_letter(len(WORKTREE_HEADERS))  # H
#: Written from row 2 down, always the full rectangle — see
#: ``sheet_writer.write_worktree``.
WORKTREE_ROWS_RANGE = f"{WORKTREE_TAB}!A2:{WORKTREE_LAST_COL}{{last}}"
WORKTREE_HEADER_RANGE = f"{WORKTREE_TAB}!A1:Z1"
#: Records that the agent created the Worktree tab, and which tab that was.
#: A tab named Worktree with no marker is hers and is never written to.
WORKTREE_MARKER_KEY = "agentos.a12.worktree"


# --------------------------------------------------------------------------- #
# The focus tabs (v2) — every label, width and sentence they show. The rules
# are ``worktree.focus_of``; the requests are ``focus_tabs``. A sentence with
# ``{days}`` / ``{cap}`` is filled from the rule's own constants there, so the
# words can never say a number the rule does not use.
# --------------------------------------------------------------------------- #

#: The owner's name for the first focus tab. Its "3" is ``worktree.ACT_WITHIN_DAYS``
#: (pinned by a test): the tab is found by its marker, never by this title.
FOCUS_ACT_TAB = "Act within 3 days"
#: Spreadsheet developer metadata ``<prefix><tab key>`` holds that tab's sheet
#: id — the Dashboard's ownership pattern. A tab the marker names is the
#: agent's whatever she calls it; a marker whose tab is gone means she deleted
#: it, and it is never made again.
FOCUS_MARKER_PREFIX = "agentos.a12.focus."
#: Read left to right: when, what to do, about what, who, what kind, the real
#: date, and the email. All seven are the agent's; her notes belong on Inbox.
FOCUS_HEADERS: tuple[str, ...] = (
    "When", "Next action", "Conversation", "From", "Kind", "Due date", "Link",
)
#: Pixels, in :data:`FOCUS_HEADERS` order: 1,190 in all, so a 1366-wide
#: window shows the tab without scrolling sideways.
FOCUS_COLUMN_WIDTHS: tuple[int, ...] = (125, 340, 250, 150, 125, 110, 90)
#: ``wrapStrategy`` of each column from the first conversation row down.
#: "When" overflows because the footer lines live in that column.
FOCUS_COLUMN_WRAPS: tuple[str, ...] = (
    "OVERFLOW_CELL", "WRAP", "WRAP", "CLIP", "CLIP", "CLIP", "CLIP",
)
#: The same in the Midnight look (``INBOX_THEME``): 1,290 in all; every text
#: column wraps, only the link clips, and "When" still overflows.
FOCUS_MIDNIGHT_WIDTHS: tuple[int, ...] = (128, 358, 290, 170, 132, 128, 84)
FOCUS_MIDNIGHT_WRAPS: tuple[str, ...] = (
    "OVERFLOW_CELL", "WRAP", "WRAP", "WRAP", "WRAP", "WRAP", "CLIP",
)
#: Midnight's three head rows, in pixels (S7 page anatomy, ``ux-s7-beautiful``
#: 3.3): the dark band holding the story and the stamp, how a row leaves,
#: the light column heads.
FOCUS_MIDNIGHT_HEAD_PIXELS: tuple[int, int, int] = (36, 24, 28)
#: The same as released Midnight (``midnight/1``) set them, with its dark
#: header at row 3: what a restyle may still find and swap.
FOCUS_MIDNIGHT_1_HEAD_PIXELS: tuple[int, int, int] = (36, 24, 36)
#: Row 1: the story sentence (A) and the stamp (last column). Row 2: how a
#: row leaves. Row 3: the header. All three frozen; conversations from row 4.
FOCUS_STORY_ROW, FOCUS_HOW_ROW, FOCUS_HEADER_ROW, FOCUS_FIRST_ROW = 1, 2, 3, 4
FOCUS_STORY_ROW_PIXELS, FOCUS_HOW_ROW_PIXELS = 28, 21
#: The grid a focus tab is created with: three head rows, the cap's worth of
#: conversations, a blank row and two footer lines fit in it with room over.
FOCUS_GRID_ROWS = 110

#: "When", dated: {days} is the whole days between the due date and today.
FOCUS_OVERDUE_WORD = "Overdue"
FOCUS_WHEN_OVERDUE_ONE = f"{FOCUS_OVERDUE_WORD} 1 day"
FOCUS_WHEN_OVERDUE_MANY = FOCUS_OVERDUE_WORD + " {days} days"
FOCUS_WHEN_TODAY = "Today"
FOCUS_WHEN_TOMORROW = "Tomorrow"
FOCUS_IN_PREFIX = "In "
FOCUS_WHEN_IN = FOCUS_IN_PREFIX + "{days} days"
#: "When", undated: {days} is how long the conversation has waited on her.
FOCUS_WHEN_CAME_TODAY = "Came in today"
FOCUS_WHEN_WAITING_ONE = "Waiting 1 day"
FOCUS_WHEN_WAITING_MANY = "Waiting {days} days"
#: Code's words for a row that asks through its date only. Never model text.
FOCUS_NO_ACTION = "Open the email to see what is needed."
#: The "Due date" cell and the stamp name days and months in English, fixed
#: here so no process locale can change what is written.
DAY_NAMES: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTH_NAMES: tuple[str, ...] = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

#: Row 1 of "Act within 3 days". {count} and {overdue} carry thousands
#: separators; {days} is ``ACT_WITHIN_DAYS`` and {cap} ``FOCUS_MAX_ROWS``.
FOCUS_ACT_STORY_ONE = "1 conversation to act on within {days} days."
FOCUS_ACT_STORY_MANY = "{count} conversations to act on within {days} days."
FOCUS_OVERDUE_ONE = " 1 is overdue."
FOCUS_OVERDUE_MANY = " {overdue} are overdue."
FOCUS_SHOWING_FIRST = " Showing the first {cap}."
FOCUS_ACT_STORY_NONE = "Nothing to act on in the next {days} days."
FOCUS_ACT_STORY_NONE_READING = "Nothing to act on yet."
#: Row 2 of "Act within 3 days". "Reading" is the 90-day read (or the walk
#: that finds her replies) still running: the list is not final yet. The
#: words follow the rule exactly: a row with a due date stays until she marks
#: it Done or Ignore — a reply does not clear it — and only an undated row
#: leaves when she replies.
FOCUS_ACT_HOW = (
    "To clear a row, set its Status to Done or Ignore on the Inbox tab. Rows with no due date "
    "also clear when you reply. The agent rewrites this tab, so keep your notes on Inbox."
)
FOCUS_ACT_HOW_READING = (
    "Still reading your last 90 days, so more will appear. To clear a row, set its Status to "
    "Done or Ignore on the Inbox tab. Rows with no due date also clear when you reply."
)
FOCUS_ACT_HOW_EMPTY = "New requests appear here within a few minutes of the email arriving."
FOCUS_ACT_HOW_EMPTY_READING = (
    "Still reading your last 90 days. Requests appear here as the agent finds them."
)
#: Rows 1 and 2 of a tab that exists and has not had a build written yet.
FOCUS_PENDING_STORY = "Getting your list ready."
FOCUS_PENDING_HOW = "This fills in within a few minutes. Nothing for you to do."
#: The footer, in column A under one blank row. {more} is what the cap cut;
#: {days} is ``SLIPPED_AFTER_DAYS``. No pointer to the Worktree tab: it holds
#: 200 conversations by its own order, so a row cut here may not be on it.
FOCUS_MORE = "{more} more are not shown. They move up as you clear the rows above."
FOCUS_ACT_DROP_OFF = (
    "Rows older than {days} days drop off this list. The emails stay on your Inbox tab."
)
#: The stamp in the last column of row 1. {when} is ``focus_tabs.clock_text``.
FOCUS_STAMP = "Updated {when}"
FOCUS_STALE_PREFIX = "Not updated"
FOCUS_STALE = FOCUS_STALE_PREFIX + " since {when}. The agent is retrying."
#: The same on a Midnight sheet, signed (S7 3.9 and 5.4). The stale one
#: alone begins with "N": the band's rule reads that first letter.
FOCUS_STAMP_MIDNIGHT = "Updated by Inbox Triage on {when}"
FOCUS_STALE_MIDNIGHT = FOCUS_STALE_PREFIX + " since {when}. Inbox Triage is retrying."
#: The warning-only protection's description (Data > Protect sheets and ranges).
FOCUS_PROTECTION_NOTE = (
    "Kept up to date by the Inbox Triage agent. Anything typed here is replaced at the next "
    "update. Set Status and keep Notes on the Inbox tab."
)
#: The panel's sentences. {title} is the tab's own.
FOCUS_CLAIMED_NOTE = (
    'Your sheet already has a tab named "{title}", so the agent did not add its own. '
    "Rename yours and the agent adds its tab within the hour."
)
FOCUS_DELETED_NOTE = 'You deleted the "{title}" tab, so the agent stopped updating it.'
FOCUS_FAILED_NOTE = 'The agent could not update your "{title}" tab.'
FOCUS_FAILED_SINCE = " It shows what was true on {when}."

#: The second focus tab (S2): what is asked of her and is not for the next
#: three days — a due date further out, or no date and read as "later".
FOCUS_LONG_TAB = "Long-term"
#: "When" on it. A due date 4 to 13 days out uses :data:`FOCUS_WHEN_IN`; from
#: {week_days} days it is whole weeks, from {month_days} whole months of 30.
#: All begin with :data:`FOCUS_IN_PREFIX`, so the one green rule colours them.
FOCUS_WEEKS_FROM_DAYS, FOCUS_MONTHS_FROM_DAYS = 14, 60
FOCUS_WHEN_IN_WEEKS = FOCUS_IN_PREFIX + "{weeks} weeks"
FOCUS_WHEN_IN_MONTHS = FOCUS_IN_PREFIX + "{months} months"
#: No date, and the Sorter read the request as "later". Never coloured.
FOCUS_WHEN_NO_DATE = "No date"
#: Row 1. {count} carries thousands separators; {days} is ``ACT_WITHIN_DAYS``.
FOCUS_LONG_STORY_ONE = "1 conversation to plan for. It is not due in the next {days} days."
FOCUS_LONG_STORY_MANY = "{count} conversations to plan for. None is due in the next {days} days."
FOCUS_LONG_STORY_NONE = "Nothing further out right now."
#: Row 2. {act} is :data:`FOCUS_ACT_TAB`. As on the Act tab the words follow
#: the rule exactly: a dated row leaves when she marks it, and only a row with
#: no date also leaves when she replies.
FOCUS_LONG_MOVES = 'A row moves to "{act}" on its own when its date is {days} days away.'
FOCUS_LONG_HOW = (
    FOCUS_LONG_MOVES + " To clear one, set its Status to Done or Ignore on the Inbox tab. "
    "Rows with no date also clear when you reply."
)
FOCUS_LONG_HOW_EMPTY = "Requests with a date more than {days} days away appear here on their own."
FOCUS_READING_PREFIX = "Still reading your last 90 days, so more will appear. "
#: The footer line under a tab that shows a "No date" row.
FOCUS_LONG_NO_DATE_NOTE = (
    '"No date" means the email named no deadline and read as "when you can". '
    "The agent can be wrong, so check anything that matters."
)


# --------------------------------------------------------------------------- #
# The work tabs (v2, S4) — one per tab she confirmed in Agent Hub, named by
# her. The same layout family as "Act within 3 days": story line and stamp,
# how a row leaves, the header, the conversations. Rules and requests are
# ``work_tabs``; the look is ``sheet_style``'s, never a colour of its own.
# --------------------------------------------------------------------------- #

#: Spreadsheet developer metadata ``<prefix><tab id>`` holds that work tab's
#: sheet id; the tab id is the one Agent Hub gave it (``tabs.items[].id``).
WORK_MARKER_PREFIX = "agentos.a12.work."
#: Read left to right: when, what to do, about what, who, whose move, the
#: real date, and the email. All seven are the agent's; her notes belong on
#: Inbox. "Status" is the Worktree's own word for whose move it is.
WORK_HEADERS: tuple[str, ...] = (
    "When", "Next action", "Conversation", "From", "Status", "Due date", "Link",
)
#: Pixels, in :data:`WORK_HEADERS` order — the Act tab's widths.
WORK_COLUMN_WIDTHS: tuple[int, ...] = FOCUS_COLUMN_WIDTHS
#: ``wrapStrategy`` of each column from the first conversation row down:
#: every column wraps but the link ("Open email") — and "When", whose words
#: are at most "Sent 120 days ago" (125 px at 10 pt in the 128 px column: it
#: never needs a second line, and a cell with a filled neighbour is clipped,
#: not spilled) and which carries the footer lines, which must read across
#: the empty row they sit on.
WORK_COLUMN_WRAPS: tuple[str, ...] = (
    "OVERFLOW_CELL", "WRAP", "WRAP", "WRAP", "WRAP", "WRAP", "CLIP",
)
#: The grid a work tab is created with: three head rows, the cap's worth of
#: conversations (``work_tabs.WORK_MAX_ROWS``), a blank row and two footer
#: lines fit in it with room over.
WORK_GRID_ROWS = 212
#: "When" on a row that waits on THEM (Waiting on them, Chasing): the whole
#: days since her last message, which is the thread's last (S7 3.7). Never
#: "Waiting N days" on such a row — she is not the one waiting. Rows that
#: are her move use the Act tab's words; a row that asks nobody, "FYI".
WORK_WHEN_SENT_TODAY = "Sent today"
WORK_WHEN_SENT_ONE = "Sent 1 day ago"
WORK_WHEN_SENT_MANY = "Sent {days} days ago"
WORK_WHEN_FYI = "FYI"
#: "Next action" on rows that ask nothing of her (S7 5.5). Code's words,
#: never model text, and never Act's bold "Open the email to see what is
#: needed.": each is written as one text run that is NOT bold.
WORK_NOTHING_FOR_YOU = "Nothing for you until they reply."
WORK_CHASE_HINT = "No reply yet. Chase them if you still need an answer."
WORK_ACTION_FYI = "Nothing is asked of you."
#: "Status" for a row that is her move: the Worktree's "Waiting on us" says
#: the same thing in the words of a shared inbox. "Overdue reply",
#: "Chasing" and "Waiting on them" stay as the Worktree says them.
WORK_STATUS_YOUR_MOVE = "Your move"
#: "Status" for a row that would be her move but asks her nothing — no open
#: action, no usable due date, not "Needs review" (S7 5.3 item 2). Shown on
#: work tabs only for now; the Worktree keeps its words until its own slice.
STATUS_NOTHING_ASKED = "Nothing asked"
#: Row 1 (S7 5.5). {tab} is the tab's name, {open} and {need} carry
#: thousands separators; {need} is the tab's ``your_move``.
WORK_STORY_MANY = "{open} open conversations in {tab}. {need} need you."
WORK_STORY_MANY_ONE = "{open} open conversations in {tab}. 1 needs you."
WORK_STORY_MANY_NONE = "{open} open conversations in {tab}. None needs you right now."
WORK_STORY_ONE_NEEDS = "1 open conversation in {tab}. It needs you."
WORK_STORY_ONE_NOT = "1 open conversation in {tab}. It does not need you right now."
WORK_STORY_EMPTY = "No open conversations in {tab} right now."
WORK_STORY_NONE_READING = "None found yet."
#: Row 2: what the tab holds and how a row leaves.
WORK_HOW = (
    "Every open conversation the agent filed under {tab}, with the ones that need you first. "
    "To clear a row, reply, or set its Status to Done or Ignore on the Inbox tab."
)
WORK_HOW_EMPTY = "Conversations the agent files under {tab} appear here within a few minutes."
#: The footer's last line: how rows are picked, by the kind of tab.
WORK_PICKED_SUGGESTED = (
    "Rows are picked by the subjects and senders the agent found for this kind of work. "
    "It can be wrong, so check anything that matters."
)
WORK_PICKED_OWN = (
    "Rows are picked by the words of this tab's name and description in email subjects. "
    "It can be wrong, so check anything that matters."
)
#: The stamp of a tab she turned off in Agent Hub: written once, then the
#: tab is left exactly as it is. {when} is ``focus_tabs.clock_text`` of the
#: last good write.
WORK_PAUSED = "Paused: not updated since {when}. Turn it back on in Inbox Triage in Agent Hub."
WORK_PAUSED_NEVER = "Paused. Turn it back on in Inbox Triage in Agent Hub."
#: The record's reason when she renamed a work tab in Sheets to a name the
#: panel would refuse (S5's name rules): the panel keeps her name for it, the
#: tab keeps hers. {why} is S5's sentence for the rule it breaks.
WORK_SHEET_NAME_KEPT = (
    "You renamed this tab “{title}” in your sheet. {why} Agent Hub keeps the name “{name}”."
)


def _whole(col: int) -> str:
    letter = column_letter(col)
    return f"{INBOX_TAB}!{letter}:{letter}"


def looks_done(status: str, notes: str) -> str:
    """A formula term that is 1 on a row the Closer closed and she has left
    as it wrote it, 0 on every other row — ``closer.ours`` read by Sheets:
    Status blank AND Notes starting with :data:`LOOKS_DONE_PREFIX`. ``status``
    and ``notes`` are references (``Inbox!J:J``) or ``LET`` names.

    * Her undo holds: a Status she types (any value) or a Note she edits away
      makes it 0, exactly as ``closer.reconcile`` reads her cells.
    * Case counts (``EXACT``), as ``str.startswith`` does: Sheets' ``=`` and
      ``<>`` ignore case, so "looks done, thanks" of her own would otherwise
      hide a row the agent's tabs show open.
    * A Notes cell holding an error (a note typed as ``- called them`` or
      ``+91 …`` is parsed as a formula) reads as "" — never an error that
      would take down the whole view or count around it.

    Use it as ``…=0`` for "still open"."""
    prefix = LOOKS_DONE_PREFIX.replace('"', '""')
    return f'(({status}="")*EXACT(IFERROR(LEFT({notes},{len(LOOKS_DONE_PREFIX)}),""),"{prefix}"))'


#: One formula in Upcoming!A2. Whole-column references only: a row-numbered
#: one (``Inbox!A2:J``) is shifted by Sheets every time the agent's append
#: inserts rows, and drifted to ``A85`` on the first live sheet. The header
#: row is dropped by ``ROW()>1`` instead. FILTER keeps rows with a deadline
#: that are not Done and that the Closer has not marked "Looks done"
#: (:func:`looks_done`): the agent's own tabs already read such a row as Done
#: (``closer.overlay``), and this view must not list it as open beside them.
#:
#: Overdue deadlines are kept, not hidden — an unfinished obligation that has
#: passed is still hers to close or mark Done — but they no longer sit on top:
#: the leading "Due" column says Overdue or Upcoming (today counts as
#: Upcoming), and SORT puts every Upcoming row first, each block by Deadline
#: ascending. Deadline cells are ISO text written RAW, so comparing them with
#: TODAY() formatted as ISO text is a date comparison.
UPCOMING_FORMULA = (
    f"=ARRAYFORMULA(IFERROR(SORT(FILTER(HSTACK("
    f'IF({_whole(COL_DEADLINE)}<TEXT(TODAY(), "yyyy-mm-dd"), "{DUE_OVERDUE}", "{DUE_UPCOMING}"), '
    f"CHOOSECOLS({INBOX_TAB}!A:{LAST_COL}, {', '.join(str(c) for _, c in UPCOMING_COLUMNS)})), "
    f"ROW({_whole(COL_DATE)})>1, "
    f'{_whole(COL_DEADLINE)}<>"", '
    f'{_whole(COL_STATUS)}<>"{STATUS_DONE}", '
    f"{looks_done(_whole(COL_STATUS), _whole(COL_NOTES))}=0), 1, FALSE, 2, TRUE), "
    f'"No open deadlines"))'
)


def same_formula(stored: str, wanted: str = UPCOMING_FORMULA) -> bool:
    """Is the formula Sheets hands back the one we wrote? Sheets may re-space
    a formula it stores, so whitespace and letter case do not count."""

    def norm(text: str) -> str:
        return "".join(str(text or "").split()).upper()

    return norm(stored) == norm(wanted)


HEADER_EMPTY = "empty"
HEADER_CURRENT = "current"
HEADER_LEGACY = "legacy"
HEADER_REPAIR = "repair"


def header_state(head: list[str]) -> str:
    """What row 1 of Inbox says about the rows beneath it.

    ``legacy`` is decided on the columns the first release put where Action
    now sits (F..H held Deadline, Link, Message ID). Two of those three still
    in place means the data rows are in the legacy layout, even if she renamed
    a header cell — so the rows get a column inserted, not a header written
    over them. ``repair`` is a current-layout sheet whose agent header cells
    were edited: only the header row is rewritten."""
    cells = [str(c).strip() for c in head]
    if not any(cells):
        return HEADER_EMPTY
    if cells[: len(AGENT_COLUMNS)] == list(AGENT_COLUMNS):
        return HEADER_CURRENT
    first_new = MIGRATION_INSERTS[0][0]
    legacy_tail = LEGACY_AGENT_COLUMNS[first_new:]
    seen_tail = cells[first_new: first_new + len(legacy_tail)]
    matches = sum(1 for a, b in zip(seen_tail, legacy_tail) if a == b)
    if matches >= 2 and (len(cells) <= first_new or cells[first_new] != "Action"):
        return HEADER_LEGACY
    return HEADER_REPAIR


# --------------------------------------------------------------------------- #
# Newest first — where a new row goes, and the one-time sort
# --------------------------------------------------------------------------- #

#: Records that the Inbox tab was brought into newest-first order, once.
#: Spreadsheet-level developer metadata, like the formatting marker: it
#: travels with the sheet, so a sheet connected a second time is not sorted a
#: second time.
ORDER_MARKER_KEY = "agentos.a12.order"
ORDER_VERSION = "newest-first/1"

#: How :func:`agent_values` writes the Date cell. ISO text, so comparing two
#: cells as text is comparing them as dates.
_DATE_CELL = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
_DATE_FORMAT = "%Y-%m-%d %H:%M"
#: Day zero of the number Sheets stores for a real date.
_SERIAL_EPOCH = datetime(1899, 12, 30)
#: Serial numbers read as dates: 1954-10-03 to 2173-10-13. A number outside
#: that is a number she typed, not a date.
_SERIAL_RANGE = (20000.0, 100000.0)


def date_key(cell) -> datetime | None:
    """When a Date cell says its message arrived, or ``None`` when it does
    not say.

    Read from the value Sheets STORES (``UNFORMATTED_VALUE``), so the answer
    does not depend on how she has the column displayed: the agent's own
    text (``2026-09-12 09:00``) is parsed, and a real date — a cell she
    re-typed, or a column she converted — arrives as the number of days
    since 1899-12-30 and is read as that. Anything else (blank, a line she
    typed, a date typed as other text) has no key: it is neither older nor
    newer than anything."""
    if isinstance(cell, bool):
        return None
    if isinstance(cell, (int, float)):
        if not _SERIAL_RANGE[0] <= cell <= _SERIAL_RANGE[1]:
            return None
        return _SERIAL_EPOCH + timedelta(seconds=round(float(cell) * 86400))
    text = str(cell or "").strip()
    if not _DATE_CELL.match(text):
        return None
    try:
        return datetime.strptime(text, _DATE_FORMAT)
    except ValueError:  # 2026-02-31 09:00 has the shape and is no date
        return None


def is_date_cell(cell) -> bool:
    return date_key(cell) is not None


def is_real_date(cell) -> bool:
    """A date held as a number, not as the agent's text."""
    return not isinstance(cell, str) and date_key(cell) is not None


def first_out_of_order(dates: list) -> int | None:
    """The 1-based sheet row of the first dated row that is NEWER than the
    dated row above it; ``None`` when the column is newest first. ``dates``
    is the Date column as read, header included. Rows with no date are not
    part of the order and are passed over."""
    above: datetime | None = None
    for index in range(1, len(dates)):
        key = date_key(dates[index])
        if key is None:
            continue
        if above is not None and key > above:
            return index + 1
        above = key
    return None


def is_newest_first(meta: dict) -> bool:
    """Does a ``spreadsheets.get`` result carry the order marker at this
    version?"""
    return any(
        entry.get("metadataKey") == ORDER_MARKER_KEY
        and str(entry.get("metadataValue") or "") == ORDER_VERSION
        for entry in (meta or {}).get("developerMetadata") or []
    )


def sort_requests(inbox_sheet_id: int) -> list[dict]:
    """The one-time correction: sort every row below the header by Date,
    newest first.

    The range names no columns, so it is the whole width of the tab: a row
    moves with every cell in it — her Status and Notes, and any column she
    added to the right of them. Nothing is rewritten; cells are only moved.
    Message ID breaks a tie inside one minute (Gmail's ids grow with time and
    are all the same length), which costs nothing when there is no tie.

    No marker here. Sheets sorts around rows it is not showing and puts every
    text cell above every number, so that the sort was APPLIED does not mean
    the tab is in order: the marker is written only once the tab has been
    read back and found newest first."""
    return [{
        "sortRange": {
            "range": {"sheetId": inbox_sheet_id, "startRowIndex": 1},
            "sortSpecs": [
                {"dimensionIndex": COL_DATE - 1, "sortOrder": "DESCENDING"},
                {"dimensionIndex": COL_MESSAGE_ID - 1, "sortOrder": "DESCENDING"},
            ],
        }
    }]


def order_marker_requests(meta: dict) -> list[dict]:
    """Record that the tab is newest first: any marker of another version
    dropped, this version's written. Sent only after the order was read off
    the sheet."""
    requests: list[dict] = [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") == ORDER_MARKER_KEY and entry.get("metadataId") is not None
    ]
    requests.append({"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": ORDER_MARKER_KEY,
        "metadataValue": ORDER_VERSION,
        "location": {"spreadsheet": True},
        "visibility": "DOCUMENT",
    }}})
    return requests


# --------------------------------------------------------------------------- #
# What the one-time sort cannot put right, in words she can act on
# --------------------------------------------------------------------------- #

_NOTE_HEAD = "The Inbox tab has not been put in newest-first order yet: "
#: How every note ends: what is still happening, and when the sort is tried
#: again. ``{retry}`` is filled by the writer, which owns the interval.
_NOTE_TAIL = (
    " New mail is still added at the top. The agent tries the sort again {retry}."
)


def a1_range(grid_range: dict) -> str:
    """A ``GridRange`` as she would read it in the sheet (``K3:K4``)."""
    first_col = int(grid_range.get("startColumnIndex") or 0)
    last_col = grid_range.get("endColumnIndex")
    first_row = int(grid_range.get("startRowIndex") or 0)
    last_row = grid_range.get("endRowIndex")
    left = f"{column_letter(first_col + 1)}{first_row + 1}"
    right = (
        f"{column_letter(int(last_col)) if last_col else ''}{int(last_row) if last_row else ''}"
    )
    return left if left == right or not right else f"{left}:{right}"


def _row_spans(rows: list[int]) -> str:
    """1-based rows as she would say them: ``4-5, 9``. At most four spans."""
    spans: list[list[int]] = []
    for row in sorted(rows):
        if spans and row == spans[-1][1] + 1:
            spans[-1][1] = row
        else:
            spans.append([row, row])
    words = [str(a) if a == b else f"{a}-{b}" for a, b in spans[:4]]
    return ", ".join(words) + (" and more" if len(spans) > 4 else "")


def vertical_merges(merges: list[dict] | None, *, from_row: int = 1) -> list[dict]:
    """The merges that span more than one row and reach below ``from_row``
    (0-based) — the ones Sheets refuses to sort or to move a row through."""
    return [
        merge for merge in merges or []
        if int(merge.get("endRowIndex") or 0) - int(merge.get("startRowIndex") or 0) > 1
        and int(merge.get("endRowIndex") or 0) > from_row
    ]


def sort_blocker(
    dates: list, *, merges: list[dict] | None, hidden_by_user: list[int],
) -> str | None:
    """Why ``sortRange`` would not leave this tab newest first — the first
    reason that applies, as the middle of a sentence — or ``None`` when it
    would. Each was seen on a real sheet: Sheets refuses a range holding a
    vertical merge; it sorts AROUND rows she has hidden, leaving them where
    they were; and sorted descending it puts every text cell above every
    number, so a column of both comes out as two runs.

    Rows a FILTER hides are not a blocker and are not asked about here: a
    filter is how she works, and the writer answers it with
    :func:`filtered_note` instead of a sort (``sheet_writer._put_in_order``).

    ``hidden_by_user`` are 1-based sheet rows. The words name what to change
    and where."""
    vertical = vertical_merges(merges)
    if vertical:
        where = ", ".join(a1_range(merge) for merge in vertical[:4])
        more = " and more" if len(vertical) > 4 else ""
        return (
            f"it has merged cells at {where}{more}, and Google Sheets cannot sort rows that "
            "are merged together. Unmerge them (Format > Merge cells > Unmerge)."
        )
    if hidden_by_user:
        return (
            f"rows {_row_spans(hidden_by_user)} are hidden, and Google Sheets sorts around "
            "hidden rows. Unhide them (select the rows on either side, right-click > Unhide "
            "rows)."
        )
    text = [i + 1 for i in range(1, len(dates)) if isinstance(dates[i], str) and is_date_cell(dates[i])]
    real = [i + 1 for i in range(1, len(dates)) if is_real_date(dates[i])]
    if text and real:
        fewer = real if len(real) <= len(text) else text
        kind = "real dates" if fewer is real else "text"
        cells = ", ".join(f"A{row}" for row in fewer[:3]) + (" and more" if len(fewer) > 3 else "")
        return (
            "the Date column holds both dates written as text and real dates "
            f"({len(fewer)} cell{'s are' if len(fewer) != 1 else ' is'} {kind}: {cells}), and "
            "Google Sheets sorts the two apart. Make column A all one kind (select the "
            "column, Format > Number > Plain text, then re-type those cells)."
        )
    return None


def order_note(reason: str, *, retry: str) -> str:
    """What the panel shows while the tab is not in order: what is in the
    way, what to do about it, and what is still happening meanwhile."""
    return _NOTE_HEAD + reason.rstrip() + _NOTE_TAIL.format(retry=retry)


#: What the panel shows for a tab she keeps a basic filter on. Not a
#: warning and not a request: the filter stays, mail lands at the top, and
#: the one-time sort is not run — Sheets would sort around the rows the
#: filter hides, and a rewrite of every row would move her hidden rows out
#: from under the filter she set. No retry words: nothing is being retried.
FILTERED_NOTE = (
    "Filter active on the Inbox tab — new mail is added at the top; the sheet is not "
    "re-sorted so your filter and hidden rows stay exactly as you set them."
)


def filtered_note() -> str:
    """The sentence for the panel while the Inbox tab carries her filter."""
    return FILTERED_NOTE


def unrecorded_note(why: str, *, retry: str) -> str:
    """The tab IS newest first, and the marker that says so could not be
    written — so the agent has to look again."""
    return (
        "The Inbox tab is in newest-first order, but Google Sheets did not let the agent "
        f"record that ({why}), so it will look again. New mail is still added at the top. "
        f"The agent tries again {retry}."
    )


# --------------------------------------------------------------------------- #
# The stamp every row-moving batch carries
# --------------------------------------------------------------------------- #

#: One entry per batch that moved rows. Its metadata ID is
#: :data:`ROWS_STAMP_BASE` plus a sequence number; its value is
#: ``sequence@epoch seconds@token``.
ROWS_STAMP_KEY = "agentos.a12.rows"
ROWS_STAMP_BASE = 1_620_000_000
#: Stamps older than this are dropped by the next batch. It bounds how late a
#: batch sent earlier could still arrive and be refused by its own stamp; a
#: request Google has held for an hour does not exist.
ROWS_STAMP_KEEP_SECONDS = 3600


def _stamps(meta: dict) -> list[tuple[int, int, str, int]]:
    """``(sequence, epoch, token, metadata id)`` of every stamp, oldest first."""
    out: list[tuple[int, int, str, int]] = []
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") != ROWS_STAMP_KEY or entry.get("metadataId") is None:
            continue
        parts = str(entry.get("metadataValue") or "").split("@")
        try:
            sequence, epoch = int(parts[0]), int(parts[1])
        except (IndexError, ValueError):
            sequence, epoch = int(entry["metadataId"]) - ROWS_STAMP_BASE, 0
        out.append((sequence, epoch, parts[2] if len(parts) > 2 else "", int(entry["metadataId"])))
    return sorted(out)


def rows_sequence(meta: dict) -> int:
    """How many row-moving batches the sheet says it has taken; 0 for none."""
    stamps = _stamps(meta)
    return stamps[-1][0] if stamps else 0


def rows_stamped_by(meta: dict, token: str) -> bool:
    """Is a batch carrying ``token`` on the sheet?"""
    return bool(token) and any(stamp[2] == token for stamp in _stamps(meta))


def rows_stamp(meta: dict, *, token: str, now_epoch: int) -> list[dict]:
    """The requests that stamp a batch planned from ``meta``: FIRST in the
    batch, create the next stamp in the sequence; then drop the stamps that
    have aged out.

    The ID is a function of what was read, so two batches planned from the
    same reading ask for the same ID and Sheets applies one of them. An ID
    some other metadata already holds is stepped over — by both, equally."""
    taken = {
        int(entry["metadataId"]) for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataId") is not None
    }
    sequence = rows_sequence(meta) + 1
    while ROWS_STAMP_BASE + sequence in taken:
        sequence += 1
    requests: list[dict] = [{"createDeveloperMetadata": {"developerMetadata": {
        "metadataId": ROWS_STAMP_BASE + sequence,
        "metadataKey": ROWS_STAMP_KEY,
        "metadataValue": f"{sequence}@{int(now_epoch)}@{token}",
        "location": {"spreadsheet": True},
        "visibility": "DOCUMENT",
    }}}]
    stamps = _stamps(meta)
    requests += [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": metadata_id}}}}
        for _sequence, epoch, _token, metadata_id in stamps[:-1]  # the latest always stays
        if now_epoch - epoch > ROWS_STAMP_KEEP_SECONDS
    ]
    return requests


@dataclass(frozen=True)
class Block:
    """New rows that go in at one place. ``at`` is the 0-based row index, in
    the sheet AS READ, that the first of them takes; ``rows`` are positions
    in the list of new rows handed to :func:`place`, newest first."""

    at: int
    rows: tuple[int, ...]


def place(dates: list, new_dates: list[str], *, end: int) -> list[Block]:
    """Where each new row goes: directly above the first existing row that is
    as old as it or older, and below the last row when none is.

    ``dates`` is the Date column as STORED, header included (index 0 is row
    1) — text for the agent's own cells, a number for a real date, both read
    by :func:`date_key`. ``end`` is the index just past the last row that
    holds anything. A cell that says no date — blank, or a row she typed
    herself — is neither older nor newer than anything and is simply passed
    over.

    On a newest-first sheet that is the top for new mail, the bottom for the
    backfill, and the right place in between for mail that arrived while the
    inbox was disconnected. Blocks come back top to bottom."""
    wanted_keys = [date_key(value) or datetime.max for value in new_dates]
    order = sorted(range(len(new_dates)), key=lambda i: wanted_keys[i], reverse=True)
    keys = [date_key(cell) for cell in dates]
    blocks: list[tuple[int, list[int]]] = []
    pointer = 1
    for index in order:
        wanted = wanted_keys[index]
        # The new rows are taken newest first, so the place for one is never
        # above the place for the one before it: one pass down the column.
        while pointer < end and not (
            pointer < len(keys) and keys[pointer] is not None and keys[pointer] <= wanted
        ):
            pointer += 1
        if blocks and blocks[-1][0] == pointer:
            blocks[-1][1].append(index)
        else:
            blocks.append((pointer, [index]))
    return [Block(at=at, rows=tuple(rows)) for at, rows in blocks]


def landed(blocks: list[Block], count: int) -> list[int]:
    """The 1-based sheet row each new row ends up on, in the order the new
    rows were given — every block above one pushes it down."""
    out = [0] * count
    above = 0
    for block in blocks:  # top to bottom
        for offset, index in enumerate(block.rows):
            out[index] = block.at + above + offset + 1
        above += len(block.rows)
    return out


def pushed(row_index: int, blocks: list[Block]) -> int:
    """Where an EXISTING row (0-based index as read) is after the blocks went
    in: a block inserted at or above it moves it down by the block's size."""
    return row_index + sum(len(block.rows) for block in blocks if block.at <= row_index)


def _cells(values: list[str]) -> dict:
    """One row for ``updateCells``. ``stringValue`` is stored as typed and
    never evaluated — a subject line that starts with ``=`` stays text, which
    is what ``RAW`` means on the values API. An empty cell is sent as no
    value at all, so it is blank rather than an empty string."""
    return {"values": [
        {"userEnteredValue": {"stringValue": str(v)}} if str(v) != "" else {} for v in values
    ]}


def update_requests(inbox_sheet_id: int, row_values: dict[int, list[str]]) -> list[dict]:
    """The agent's cells of rows that already exist, by 0-based row index as
    read. Columns A..I and nothing to their right."""
    return [
        {"updateCells": {
            "start": {"sheetId": inbox_sheet_id, "rowIndex": row_index, "columnIndex": 0},
            "rows": [_cells(values)],
            "fields": "userEnteredValue",
        }}
        for row_index, values in sorted(row_values.items())
    ]


def worktree_requests(
    worktree_sheet_id: int, rows: list[list[str]], *, previous_rows: int = 0
) -> list[dict]:
    """The Worktree tab's body as ONE ``updateCells`` addressed by sheet id,
    so it can ride in the same ``batchUpdate`` as the focus tabs. It says
    exactly what ``sheet_writer.write_worktree`` says through the values API:
    row 2 down, the full width, every cell text that is never evaluated, and
    the rows a longer previous build left blanked in the same rectangle.
    Nothing when there is nothing to write and nothing to clear."""
    width = len(WORKTREE_HEADERS)
    height = max(len(rows), int(previous_rows or 0))
    if height <= 0:
        return []
    padded = [list(row) + [""] * (width - len(row)) for row in rows]
    padded += [[""] * width for _ in range(height - len(rows))]
    return [{"updateCells": {
        "start": {"sheetId": worktree_sheet_id, "rowIndex": 1, "columnIndex": 0},
        "rows": [_cells(row) for row in padded],
        "fields": "userEnteredValue",
    }}]


def insert_requests(
    inbox_sheet_id: int, blocks: list[Block], rows: list[list[str]], *,
    grid_rows: int | None = None, merges: list[dict] | None = None,
) -> list[dict]:
    """The blocks as structural requests, BOTTOM block first, so every index
    is the one that was read: an insert lower down never moves a row above it.

    A block that becomes the first data rows is not inserted AT row 2. The
    tab's banding, like any range that begins on row 2, is pushed down by an
    insert at its own first row and would start below the new rows, leaving
    them unbanded. So the new rows are inserted just BELOW the current first
    row — inside every such range, which therefore grows to take them — and
    that one row is then moved, whole, to beneath them.

    Two sheets cannot take that, and mail must reach them all the same
    (``grid_rows`` and ``merges`` are the tab's, read with the positions):

    - **Row 2 is merged with the row below it.** Sheets will not move a row
      out of a merge. The block is inserted AT row 2, above the merge, which
      moves down whole with every row under it.
    - **The grid ends at the header** — she deleted every empty row. There is
      no row 2 to insert below; the block is added after row 1, which is the
      one place Sheets allows, and its cells are given back the plain look
      that an insert after the header would otherwise take from it."""
    requests: list[dict] = []
    top_is_merged = any(
        int(merge.get("startRowIndex") or 0) <= 1 for merge in vertical_merges(merges)
    )
    for block in sorted(blocks, key=lambda b: b.at, reverse=True):
        count = len(block.rows)
        at = max(block.at, 1)
        if at == 1 and grid_rows is not None and grid_rows < 2:
            requests.append({"insertDimension": {
                "range": {"sheetId": inbox_sheet_id, "dimension": "ROWS",
                          "startIndex": 1, "endIndex": 1 + count},
                "inheritFromBefore": True,  # the only kind Sheets takes at the grid's end
            }})
            requests.append({"repeatCell": {
                "range": {"sheetId": inbox_sheet_id, "startRowIndex": 1, "endRowIndex": 1 + count},
                "cell": {"userEnteredFormat": {}},
                "fields": "userEnteredFormat",
            }})
        elif at == 1 and top_is_merged:
            requests.append({"insertDimension": {
                "range": {"sheetId": inbox_sheet_id, "dimension": "ROWS",
                          "startIndex": 1, "endIndex": 1 + count},
                "inheritFromBefore": False,  # a data row's look, never the header's
            }})
        elif at == 1:
            requests.append({"insertDimension": {
                "range": {"sheetId": inbox_sheet_id, "dimension": "ROWS",
                          "startIndex": 2, "endIndex": 2 + count},
                "inheritFromBefore": True,
            }})
            requests.append({"moveDimension": {
                "source": {"sheetId": inbox_sheet_id, "dimension": "ROWS",
                           "startIndex": 1, "endIndex": 2},
                "destinationIndex": 2 + count,
            }})
        else:
            requests.append({"insertDimension": {
                "range": {"sheetId": inbox_sheet_id, "dimension": "ROWS",
                          "startIndex": at, "endIndex": at + count},
                "inheritFromBefore": True,
            }})
        requests.append({"updateCells": {
            "start": {"sheetId": inbox_sheet_id, "rowIndex": at, "columnIndex": 0},
            "rows": [_cells(rows[index]) for index in block.rows],
            "fields": "userEnteredValue",
        }})
    return requests


MESSAGE_URL = "https://mail.google.com/mail/u/0/#inbox/{message_id}"

#: What the reader sees in the Category column. The model answers with the
#: key; the sheet shows the words.
CATEGORY_LABELS: dict[str, str] = {
    "meeting": "Meeting",
    "finance": "Finance / billing",
    "newsletter_promo": "Newsletter / promo",
    "notification": "Automated alert",
    "action_required": "Action required",
    "reply_needed": "Reply needed",
    "fyi": "FYI / update",
    "other": "Other",
    NEEDS_REVIEW: "Needs review",
}
#: Label → key, for reading a Category cell back. Built from the same map, so
#: the two can never drift; an unrecognised label is the caller's to handle.
CATEGORY_KEYS: dict[str, str] = {label: key for key, label in CATEGORY_LABELS.items()}
#: Stamped by code in the Action column when the model said the email asks
#: nothing of the reader — never model text.
NO_ACTION = "No action — FYI"


@dataclass(frozen=True)
class RowFacts:
    """What one message contributes to its row. ``category`` is one of the
    contract's categories or ``needs_review``; ``summary`` and ``action`` are
    empty then. ``action`` is ``None`` when the email asks nothing.

    ``thread_id`` is Gmail's, and is the only field here that no column
    carries: the Inbox layout is unchanged by the Worktree, so the thread id
    lives on the message's tracking document instead."""

    message_id: str
    received_at: datetime
    sender: str
    subject: str
    category: str
    summary: str
    deadline: date | None
    action: str | None = None
    thread_id: str = ""


def message_link(message_id: str) -> str:
    return MESSAGE_URL.format(message_id=message_id)


def agent_values(facts: RowFacts) -> list[str]:
    """The agent's cells, as strings, in :data:`AGENT_COLUMNS` order. Dates
    are ISO so the sheet sorts them as text and as dates alike. A
    ``needs_review`` row carries the facts with Summary and Action blank."""
    action = "" if facts.category == NEEDS_REVIEW else (facts.action or NO_ACTION)
    values = {
        "Date": facts.received_at.strftime("%Y-%m-%d %H:%M"),
        "From": facts.sender,
        "Subject": facts.subject or "(no subject)",
        "Category": CATEGORY_LABELS.get(facts.category, facts.category),
        "Summary": facts.summary,
        "Action": action,
        "Deadline": facts.deadline.isoformat() if facts.deadline else "",
        "Link": message_link(facts.message_id),
        "Message ID": facts.message_id,
    }
    return [values[name] for name in AGENT_COLUMNS]


_SHEET_URL = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")
_SHEET_ID = re.compile(r"^[a-zA-Z0-9-_]{20,}$")


def parse_sheet_ref(ref: str) -> str | None:
    """The spreadsheet id from a pasted URL or a bare id; ``None`` if neither.
    A Google Sheet id is a long URL-safe token; anything shorter is a typo
    or a Doc/folder id pasted by mistake."""
    text = (ref or "").strip()
    match = _SHEET_URL.search(text)
    if match:
        return match.group(1)
    if _SHEET_ID.match(text):
        return text
    return None


def sheet_url(spreadsheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
