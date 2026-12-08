"""The focus tabs — "Act within 3 days" and "Long-term" — as cells and
requests. Pure: it builds ``batchUpdate`` requests and cell text;
``sheet_writer`` does the I/O and ``pipeline`` decides when. No model is
called anywhere here: who is on a tab is ``worktree.focus_place``, which is
handed the Sorter's stored readings as plain words when they are applied.

**What a tab answers:** "what do I deal with first, right now?" One row is one
open conversation that asks something of her. Nothing is edited here: her
Status and Notes live on Inbox, and this module never builds a request for the
Inbox tab.

**Whose tab it is** (:func:`standing`), the Dashboard's pattern: spreadsheet
developer metadata ``agentos.a12.focus.<key>`` holds the tab's sheet id, and a
tab with that id is the agent's whatever she renamed it to. A marker whose tab
is gone means she DELETED it — it is never made again. A tab of that title (in
any case) that no marker names is HERS: nothing is created and nothing is
written. Otherwise the agent creates its own.

**Created whole or not at all.** The tab, its look, its header, its colour
rules, its warning-only protection and its marker are ONE atomic batch
(:func:`creation_requests`), marker last, with the sheet id chosen up front.
Nothing in it is a formula with an argument separator — the colour rules are
built-in text conditions, and Midnight's stale band reads one letter with a
one-argument ``LEFT`` — so a sheet whose locale separates arguments with ";"
takes it like any other.

**Written RAW, the whole rectangle.** Every write replaces rows 1 to
:data:`LAST_ROW` in one ``updateCells`` addressed by sheet id
(:func:`content_requests`): the story line, the line that says how a row
leaves, the header, the conversations, the footer, and blanks under them — so
whatever a longer build or her own typing left is gone, and the write says the
same thing however often it is sent. A basic filter she set on the tab is
cleared in the same batch, because it would hide today's rows by yesterday's
row numbers. Every value is a ``stringValue``; the link is a text run to a
URL code built. The stamp in the last column of row 1 is not part of the
content hash: the tab is written when what it says changed, and at least
hourly whatever it says — the whole rectangle again, not the stamp alone.

**N tabs.** Everything here takes a :class:`Tab`. :data:`ACT` is slice S1's;
:data:`LONG` ("Long-term", S2) is the second entry of :data:`TABS`, with its
own rule, "When" words and sentences, its own marker and sheet id, and the
same layout, look, stamp, protection and write path. It is a tab only where
the Sorter's readings are applied (:attr:`Tab.sorted`).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable

from . import worktree
from .dashboard import DASHBOARD_TAB, _dimension, _format, _link_cell, _text_cell
from .sheet_layout import (
    DAY_NAMES, FOCUS_ACT_DROP_OFF, FOCUS_ACT_HOW, FOCUS_ACT_HOW_EMPTY, FOCUS_ACT_HOW_EMPTY_READING,
    FOCUS_LONG_HOW, FOCUS_LONG_HOW_EMPTY, FOCUS_LONG_MOVES, FOCUS_LONG_NO_DATE_NOTE,
    FOCUS_LONG_STORY_MANY, FOCUS_LONG_STORY_NONE, FOCUS_LONG_STORY_ONE, FOCUS_LONG_TAB,
    FOCUS_MONTHS_FROM_DAYS, FOCUS_READING_PREFIX, FOCUS_WEEKS_FROM_DAYS, FOCUS_WHEN_IN_MONTHS,
    FOCUS_WHEN_IN_WEEKS, FOCUS_WHEN_NO_DATE,
    FOCUS_ACT_HOW_READING, FOCUS_ACT_STORY_MANY, FOCUS_ACT_STORY_NONE, FOCUS_ACT_STORY_NONE_READING,
    FOCUS_ACT_STORY_ONE, FOCUS_ACT_TAB, FOCUS_CLAIMED_NOTE, FOCUS_COLUMN_WIDTHS, FOCUS_COLUMN_WRAPS,
    FOCUS_DELETED_NOTE, FOCUS_FAILED_NOTE, FOCUS_FAILED_SINCE, FOCUS_FIRST_ROW, FOCUS_GRID_ROWS,
    FOCUS_HEADER_ROW, FOCUS_HEADERS, FOCUS_HOW_ROW, FOCUS_HOW_ROW_PIXELS, FOCUS_IN_PREFIX,
    FOCUS_MARKER_PREFIX, FOCUS_MORE, FOCUS_NO_ACTION, FOCUS_OVERDUE_MANY, FOCUS_OVERDUE_ONE,
    FOCUS_OVERDUE_WORD, FOCUS_PENDING_HOW, FOCUS_PENDING_STORY, FOCUS_PROTECTION_NOTE,
    FOCUS_SHOWING_FIRST, FOCUS_STALE, FOCUS_STALE_PREFIX, FOCUS_STAMP, FOCUS_STORY_ROW,
    FOCUS_STORY_ROW_PIXELS, FOCUS_WHEN_CAME_TODAY, FOCUS_WHEN_IN, FOCUS_WHEN_OVERDUE_MANY,
    FOCUS_WHEN_OVERDUE_ONE, FOCUS_WHEN_TODAY, FOCUS_WHEN_TOMORROW, FOCUS_WHEN_WAITING_MANY,
    FOCUS_WHEN_WAITING_ONE, INBOX_TAB, MONTH_NAMES, UPCOMING_TAB, WORKTREE_TAB,
)
from . import sheet_style as style
from .sheet_layout import (
    FOCUS_MIDNIGHT_1_HEAD_PIXELS, FOCUS_MIDNIGHT_HEAD_PIXELS, FOCUS_MIDNIGHT_WIDTHS, FOCUS_MIDNIGHT_WRAPS,
    FOCUS_STALE_MIDNIGHT, FOCUS_STAMP_MIDNIGHT,
)
from .sheet_style import Classic, _cell_format, rgb

#: The classic look's values, which every request built with
#: ``midnight=False`` reads — exactly what develop sent.
BODY_TEXT, BRAND_BLUE, DEADLINE_SOON_TEXT, WHITE = (
    Classic.BODY_TEXT, Classic.BRAND_BLUE, Classic.DEADLINE_SOON_TEXT, Classic.WHITE)
DUE_LATER_FILL, DUE_LATER_TEXT, DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT = (
    Classic.DUE_LATER_FILL, Classic.DUE_LATER_TEXT, Classic.DUE_OVERDUE_FILL, Classic.DUE_OVERDUE_TEXT)
DUE_SOON_FILL, DUE_SOON_TEXT, HEADER_ROW_PIXELS = (
    Classic.DUE_SOON_FILL, Classic.DUE_SOON_TEXT, Classic.HEADER_ROW_PIXELS)
TYPE_NOTE_PT, TYPE_SECTION_PT = Classic.TYPE_NOTE_PT, Classic.TYPE_SECTION_PT
from .worktree import ACT_WITHIN_DAYS, FOCUS_MAX_ROWS, SLIPPED_AFTER_DAYS, Focus, Process

# --------------------------------------------------------------------------- #
# Standing — recorded per tab on the connection document (``focus.<key>``)
# --------------------------------------------------------------------------- #

#: The agent's: made by it, found by its marker. The only state written to.
OURS = "ours"
#: She has a tab of that title the agent did not make. Nothing created or written.
CLAIMED = "claimed"
#: The marker is there and its tab is not: she deleted it. Never made again.
DELETED = "deleted"
#: ``INBOX_FOCUS_TABS`` does not cover this user. Nothing created, written or deleted.
OFF = "off"
#: The creation batch was refused or unanswered, or set-up hit a defect of
#: ours; nothing was left behind and the next hourly check tries again.
FAILED = "failed"
#: Internal only: no tab of either kind and no marker, so set-up creates one.
ABSENT = "absent"

#: Every spreadsheet marker the agent writes begins with this.
AGENT_MARKER_PREFIX = "agentos.a12."
#: Titles no focus or work tab may take: the agent's four other tabs.
RESERVED_TITLES: tuple[str, ...] = (INBOX_TAB, UPCOMING_TAB, WORKTREE_TAB, DASHBOARD_TAB)

WIDTH = len(FOCUS_HEADERS)
_LINK = FOCUS_HEADERS.index("Link")
#: The last row a write touches: the three head rows, a full tab of
#: conversations, the blank row and the two footer lines a capped tab has.
LAST_ROW = FOCUS_HEADER_ROW + FOCUS_MAX_ROWS + 1 + 2
#: What a content write sets — and so clears where a cell gives nothing: the
#: value, the text runs, and the cell-level link (the Dashboard plan's set).
_CONTENT_FIELDS = "userEnteredValue,textFormatRuns,userEnteredFormat.textFormat.link"


#: Characters that take no room in a tab title and are not whitespace.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))


def same_title(a: str, b: str) -> bool:
    """Would she read these two tab titles as the same? Compared in any case
    (Sheets keeps titles unique that way) and with spaces normalised: leading
    and trailing ones dropped, a non-breaking or doubled space read as one
    space, a zero-width character as nothing. Sheets itself would let
    ``"Act within 3 days "`` sit beside ``"Act within 3 days"``; a tab of hers
    under such a title is still hers, and the agent adds no look-alike."""
    def norm(title: str) -> str:
        return " ".join(str(title).translate(_INVISIBLE).split()).casefold()

    return norm(a) == norm(b)


def is_reserved(title: str) -> bool:
    return any(same_title(title, name) for name in RESERVED_TITLES)


@dataclass(frozen=True)
class Tab:
    """One focus tab: its identity, its rule and its words. The layout, the
    look, the stamp and the protection are the same for every tab."""

    #: Stable id: the marker's suffix and the key under ``focus`` on the
    #: connection document. Never shown.
    key: str
    title: str
    #: The sheet id a new tab asks for — stepped over when a tab has it.
    preferred_sheet_id: int
    #: The tab's colour, or ``None``. Only the tab to open first has one.
    color: str | None
    #: Every open conversation of a build → what the tab holds.
    view: Callable[..., Focus]
    #: One conversation → the words in its "When" cell.
    when: Callable[[Process, datetime], str]
    #: ``(row 1, row 2)`` for a build; the bool is "still reading".
    head: Callable[[Focus, bool], tuple[str, str]]
    footer: Callable[[Focus], list[str]]
    #: The key of the tab this one is created immediately right of, when that
    #: tab is the agent's; ``None`` (and otherwise) right of the Dashboard.
    after: str | None = None
    #: The tab exists only where the Sorter's readings are applied
    #: (``pipeline``'s ``INBOX_SORTER_APPLY``): nowhere else is it created,
    #: written or reported as anything but off.
    sorted: bool = False

    def __post_init__(self) -> None:
        if is_reserved(self.title):
            raise ValueError(f"{self.title!r} is one of the agent's own tab names")

    @property
    def marker_key(self) -> str:
        return FOCUS_MARKER_PREFIX + self.key


def tab_color(tab: Tab, *, midnight: bool = False) -> str | None:
    """The colour ``tab`` is made with. Classic: its own (only the tab to
    open first has one). Midnight, tab colours as a system (S7 3.5): the tab
    to open first keeps blue, every other tab the agent writes is slate."""
    if midnight:
        return tab.color or style.AGENT_TAB_COLOR
    return tab.color


# --------------------------------------------------------------------------- #
# Words
# --------------------------------------------------------------------------- #

def _count(number: int) -> str:
    return f"{int(number):,}"


def due_text(due: date | None, today: date) -> str:
    """``Wed 9 Dec``; the year only when it is not this one. "" for no date."""
    if due is None:
        return ""
    words = f"{DAY_NAMES[due.weekday()]} {due.day} {MONTH_NAMES[due.month - 1]}"
    return words if due.year == today.year else f"{words} {due.year}"


def clock_text(local: datetime) -> str:
    """``Tue 8 Dec at 3:40 pm (GMT+5:30)`` — the zone as an offset, never an
    abbreviation: "PST" is what both Manila and Los Angeles would print."""
    minutes = int((local.utcoffset() or timedelta(0)).total_seconds() // 60)
    hours, odd = divmod(abs(minutes), 60)
    zone = f"GMT{'-' if minutes < 0 else '+'}{hours}" + (f":{odd:02d}" if odd else "")
    return (
        f"{DAY_NAMES[local.weekday()]} {local.day} {MONTH_NAMES[local.month - 1]} at "
        f"{local.hour % 12 or 12}:{local.minute:02d} {'am' if local.hour < 12 else 'pm'} ({zone})"
    )


def stamp_text(local: datetime, *, midnight: bool = False) -> str:
    """``midnight``: signed, as every Midnight tab is (S7 3.9)."""
    return (FOCUS_STAMP_MIDNIGHT if midnight else FOCUS_STAMP).format(when=clock_text(local))


def stale_text(last_written: datetime, *, midnight: bool = False) -> str:
    """What the stamp says when a build could not be made: the time of the
    last good write, which is how old the rows under it are. ``midnight``:
    S7's words, which also turn the band cream (:data:`STALE_BAND_FORMULA`)."""
    return (FOCUS_STALE_MIDNIGHT if midnight else FOCUS_STALE).format(when=clock_text(last_written))


def act_when(process: Process, local: datetime) -> str:
    """ "When" on "Act within 3 days". A dated row says how its date stands
    against the sheet's today; an undated one says how long it has waited.
    The date is the one the tab shows the row by (``worktree.tab_due``)."""
    due = worktree.tab_due(process, local=local)
    if due is not None:
        return dated_when(due, local.date())
    return waited_when(process, local)


def dated_when(due: date, today: date) -> str:
    """The Act tab's words for a due date against the sheet's today:
    "Overdue 3 days", "Today", "Tomorrow", "In 5 days"."""
    ahead = (due - today).days
    if ahead < -1:
        return FOCUS_WHEN_OVERDUE_MANY.format(days=-ahead)
    if ahead == -1:
        return FOCUS_WHEN_OVERDUE_ONE
    if ahead == 0:
        return FOCUS_WHEN_TODAY
    return FOCUS_WHEN_TOMORROW if ahead == 1 else FOCUS_WHEN_IN.format(days=ahead)


def waited_when(process: Process, local: datetime) -> str:
    """The Act tab's words for how long an undated request has waited."""
    waited = worktree.days_waited(process, local=local)
    if waited <= 0:
        return FOCUS_WHEN_CAME_TODAY
    return FOCUS_WHEN_WAITING_ONE if waited == 1 else FOCUS_WHEN_WAITING_MANY.format(days=waited)


def _act_head(view: Focus, reading: bool) -> tuple[str, str]:
    if view.total <= 0:
        if reading:
            return FOCUS_ACT_STORY_NONE_READING, FOCUS_ACT_HOW_EMPTY_READING
        return FOCUS_ACT_STORY_NONE.format(days=ACT_WITHIN_DAYS), FOCUS_ACT_HOW_EMPTY
    story = (
        FOCUS_ACT_STORY_ONE.format(days=ACT_WITHIN_DAYS) if view.total == 1
        else FOCUS_ACT_STORY_MANY.format(count=_count(view.total), days=ACT_WITHIN_DAYS)
    )
    if view.overdue == 1:
        story += FOCUS_OVERDUE_ONE
    elif view.overdue > 1:
        story += FOCUS_OVERDUE_MANY.format(overdue=_count(view.overdue))
    if view.total > len(view.shown):
        story += FOCUS_SHOWING_FIRST.format(cap=_count(FOCUS_MAX_ROWS))
    return story, (FOCUS_ACT_HOW_READING if reading else FOCUS_ACT_HOW)


def _act_footer(view: Focus) -> list[str]:
    lines = []
    if view.total > len(view.shown):
        lines.append(FOCUS_MORE.format(more=_count(view.total - len(view.shown))))
    lines.append(FOCUS_ACT_DROP_OFF.format(days=SLIPPED_AFTER_DAYS))
    return lines


def long_when(process: Process, local: datetime) -> str:
    """ "When" on "Long-term": how far off the date the rule went by is — in
    days, then whole weeks, then whole months of thirty days — or that there
    is none. Nothing here is overdue, today or tomorrow: such a row is on the
    Act tab."""
    due = worktree.tab_due(process, local=local)
    if due is None:
        return FOCUS_WHEN_NO_DATE
    ahead = (due - local.date()).days
    if ahead >= FOCUS_MONTHS_FROM_DAYS:
        return FOCUS_WHEN_IN_MONTHS.format(months=ahead // 30)
    if ahead >= FOCUS_WEEKS_FROM_DAYS:
        return FOCUS_WHEN_IN_WEEKS.format(weeks=ahead // 7)
    return FOCUS_WHEN_IN.format(days=ahead)


def _long_head(view: Focus, reading: bool) -> tuple[str, str]:
    moves = FOCUS_LONG_MOVES.format(act=FOCUS_ACT_TAB, days=ACT_WITHIN_DAYS)
    if view.total <= 0:
        how = FOCUS_LONG_HOW_EMPTY.format(days=ACT_WITHIN_DAYS)
        return FOCUS_LONG_STORY_NONE, (FOCUS_READING_PREFIX + how if reading else how)
    story = (
        FOCUS_LONG_STORY_ONE.format(days=ACT_WITHIN_DAYS) if view.total == 1
        else FOCUS_LONG_STORY_MANY.format(count=_count(view.total), days=ACT_WITHIN_DAYS)
    )
    if view.total > len(view.shown):
        story += FOCUS_SHOWING_FIRST.format(cap=_count(FOCUS_MAX_ROWS))
    if reading:
        return story, FOCUS_READING_PREFIX + moves
    return story, FOCUS_LONG_HOW.format(act=FOCUS_ACT_TAB, days=ACT_WITHIN_DAYS)


def _long_footer(view: Focus) -> list[str]:
    lines = []
    if view.total > len(view.shown):
        lines.append(FOCUS_MORE.format(more=_count(view.total - len(view.shown))))
    if view.undated:
        lines.append(FOCUS_LONG_NO_DATE_NOTE)
    return lines


ACT = Tab(
    key="act", title=FOCUS_ACT_TAB, preferred_sheet_id=712200, color=BRAND_BLUE,
    view=worktree.act_view, when=act_when, head=_act_head, footer=_act_footer,
)
#: "Long-term" (S2). No colour: blue marks the one tab to open first.
LONG = Tab(
    key="long", title=FOCUS_LONG_TAB, preferred_sheet_id=712300, color=None,
    view=worktree.long_view, when=long_when, head=_long_head, footer=_long_footer,
    after=ACT.key, sorted=True,
)
#: Every focus tab, in the order they sit beside the Dashboard.
TABS: tuple[Tab, ...] = (ACT, LONG)


def by_key(key: str) -> Tab | None:
    return next((tab for tab in TABS if tab.key == key), None)


def note_for(tab: Tab, state: str, *, error: str = "", written: str = "") -> str:
    """The panel's sentence for a tab that is not simply up to date; "" when
    there is nothing to say. ``written`` is :func:`clock_text` of the last
    good write."""
    if state == CLAIMED:
        return FOCUS_CLAIMED_NOTE.format(title=tab.title)
    if state == DELETED:
        return FOCUS_DELETED_NOTE.format(title=tab.title)
    if not error:
        return ""
    since = FOCUS_FAILED_SINCE.format(when=written) if written else ""
    return f"{FOCUS_FAILED_NOTE.format(title=tab.title)}{since} {error}".strip()


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #

def standing(meta: dict, tabs: dict[str, int], tab: Tab) -> tuple[str, int | None]:
    """``(OURS | DELETED | CLAIMED | ABSENT, sheet id)`` from a
    ``spreadsheets.get`` answer and its ``{title: sheet id}``.

    The marker decides first: a tab it names is the agent's whatever it is
    called now, and a marker whose tab is gone is a tab she deleted — which
    stays deleted even when a tab of the same title exists, because that one
    is hers. With no (readable) marker, a tab of this title in any case is
    hers; otherwise there is none and the agent makes its own."""
    present = set(tabs.values())
    marked = False
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") != tab.marker_key:
            continue
        try:
            sheet_id = int(str(entry.get("metadataValue") or ""))
        except ValueError:
            continue
        if sheet_id in present:
            return OURS, sheet_id
        marked = True
    if marked:
        return DELETED, None
    if any(same_title(title, tab.title) for title in tabs):
        return CLAIMED, None
    return ABSENT, None


_MARKED_ID = re.compile(r"(?:^|=)(\d+)(?=$|;)")


def marked_ids(meta: dict) -> set[int]:
    """Every sheet id an ``agentos.a12.*`` marker names, whether or not the
    tab still exists: the Worktree's, the Dashboard's, the ids its formulas
    were wired to, and every focus tab's — a deleted tab's marker keeps its
    id for good. A new tab given such an id would be read as the tab that
    marker is about."""
    ids: set[int] = set()
    for entry in (meta or {}).get("developerMetadata") or []:
        if str(entry.get("metadataKey") or "").startswith(AGENT_MARKER_PREFIX):
            ids.update(int(found) for found in _MARKED_ID.findall(str(entry.get("metadataValue") or "")))
    return ids


def free_sheet_id(tab: Tab, taken: set[int], meta: dict | None = None) -> int:
    """The sheet id a new tab asks for: its preferred one, stepped past every
    id a tab holds (``taken``) and every id a marker of the agent's still
    names (:func:`marked_ids`)."""
    blocked = set(taken) | marked_ids(meta or {})
    sheet_id = tab.preferred_sheet_id
    while sheet_id in blocked:
        sheet_id += 1
    return sheet_id


# --------------------------------------------------------------------------- #
# Content — the rectangle as text, its hash, and the requests that write it
# --------------------------------------------------------------------------- #

def _line(text: str) -> list[str]:
    return [text] + [""] * (WIDTH - 1)


def content(tab: Tab, view: Focus, *, local: datetime, reading: bool) -> list[list[str]]:
    """A build as rows of text, row 1 first, every row :data:`WIDTH` wide:
    the story line, how a row leaves, the header, one row a conversation,
    and — when there are any — a blank row and the footer. The Link column
    holds the URL here; :func:`content_requests` turns it into the linked
    words. The stamp is not content and is not in here.

    ``local`` is now in the spreadsheet's zone. ``reading`` says the list is
    not final: the 90-day read, or the walk that finds her replies, is still
    running."""
    story, how = tab.head(view, reading)
    grid = [_line(story), _line(how), list(FOCUS_HEADERS)]
    today = local.date()
    for process in view.shown:
        cells = {
            "When": tab.when(process, local),
            "Next action": worktree.open_action(process) or FOCUS_NO_ACTION,
            "Conversation": process.title,
            "From": process.counterpart,
            "Kind": process.type_label,
            "Due date": due_text(worktree.tab_due(process, local=local), today),
            "Link": process.latest_link,
        }
        grid.append([str(cells[name] or "") for name in FOCUS_HEADERS])
    footer = tab.footer(view) if view.shown else []
    if footer:
        grid.append(_line(""))
        grid += [_line(text) for text in footer]
    return grid


def pending(tab: Tab) -> list[list[str]]:  # noqa: ARG001 — the same for every tab today
    """What a tab says between its creation and its first build."""
    return [_line(FOCUS_PENDING_STORY), _line(FOCUS_PENDING_HOW), list(FOCUS_HEADERS)]


def content_hash(grid: list[list[str]], *, midnight: bool = False) -> str:
    """A fingerprint of the tab as it would be written, order included. The
    stamp is not in ``grid``, so the passing of time alone never changes it
    — but a "Tomorrow" that became "Today" at midnight does.

    ``midnight`` salts it with the look's version, so the first build after
    ``INBOX_THEME`` turns on rewrites the tab (its links and hairlines come
    with the content); without it the hash is exactly develop's."""
    digest = hashlib.sha256()
    if midnight:
        digest.update(style.THEME_VERSION.encode() + b"\x1d")
    for row in grid:
        digest.update("\x1f".join(row).encode("utf-8", "replace"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def _midnight_link_cell(url: str) -> dict:
    """"Open email" linked to ``url``, in Midnight's link colour and with no
    underline — :func:`dashboard._link_cell`'s cell otherwise."""
    if not url:
        return {}
    return {
        "userEnteredValue": {"stringValue": "Open email"},
        "textFormatRuns": [{"startIndex": 0, "format": {
            "link": {"uri": url}, "foregroundColor": rgb(style.LINK_TEXT), "underline": style.LINK_UNDERLINE,
        }}],
        "userEnteredFormat": {"textFormat": {"link": {"uri": url}}},
    }


def _bordered(cell: dict, borders: dict) -> dict:
    out = dict(cell)
    fmt = dict(out.get("userEnteredFormat") or {})
    fmt["borders"] = borders
    out["userEnteredFormat"] = fmt
    return out


def _hairline(cell: dict) -> dict:
    """``cell`` with the row's hairline under it (rule change 7: drawn by the
    content write, under conversation rows only)."""
    return _bordered(cell, {"bottom": style.rule_line()})


def _chip_gap(cell: dict) -> dict:
    """A "When" cell with white 3 px edges above and below, so one chip
    reads apart from the next (S7 3.3: the When column carries the gaps,
    the hairline starts at the column after it)."""
    return _bordered(cell, {"top": style.chip_gap(), "bottom": style.chip_gap()})


def content_requests(
    sheet_id: int, grid: list[list[str]], *, stamp: str, clear_filter: bool = True,
    last_row: int = LAST_ROW, midnight: bool = False,
) -> list[dict]:
    """The whole rectangle — rows 1 to ``last_row`` (:data:`LAST_ROW` for a
    focus tab; a work tab's is taller), every column — as ONE
    ``updateCells``: ``grid`` on top, blanks under it. Text only; a URL in
    the Link column of a conversation row becomes the words "Open email"
    linked by a text run, exactly as the Dashboard's plan rows are.

    Ahead of it, ``clearBasicFilter`` on this tab (``clear_filter``; not in
    the creation batch, whose tab has none): a filter hides ROW NUMBERS, so
    one she set on yesterday's rows would go on hiding the same numbers under
    today's — live conversations gone from a tab that exists to show them.
    The tab is the agent's and rewritten whole; a view of it is not kept.
    Sheets takes the request on a tab with no filter and does nothing."""
    if len(grid) > last_row or any(len(row) != WIDTH for row in grid):
        raise ValueError("a focus tab's content does not fit its rectangle")
    rows: list[dict] = []
    for index in range(last_row):
        line = grid[index] if index < len(grid) else [""] * WIDTH
        cells = [_text_cell(value) for value in line]
        conversation = index >= FOCUS_FIRST_ROW - 1 and bool(line[_LINK])
        if conversation:
            cells[_LINK] = (_midnight_link_cell if midnight else _link_cell)(line[_LINK])
        if midnight and conversation:
            cells = [_chip_gap(cells[0])] + [_hairline(cell) for cell in cells[1:]]
        rows.append({"values": cells})
    rows[FOCUS_STORY_ROW - 1]["values"][WIDTH - 1] = _text_cell(stamp)
    return [
        *([{"clearBasicFilter": {"sheetId": sheet_id}}] if clear_filter else []),
        {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
            "rows": rows,
            # Midnight also writes every cell's borders: on a conversation
            # row the chip gaps on "When" and the hairline under the rest,
            # none anywhere else — so a row that is no longer a conversation
            # loses its lines.
            "fields": _CONTENT_FIELDS + (",userEnteredFormat.borders" if midnight else ""),
        }},
    ]


def stamp_requests(sheet_id: int, stamp: str) -> list[dict]:
    """The stamp cell alone: what a build that FAILED is sent
    (:func:`stale_text`), because it has no rows to send. A build that
    succeeded always sends the whole rectangle — the hourly refresh too — so
    anything typed on the tab really is replaced at the next update."""
    return [{"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": FOCUS_STORY_ROW - 1, "columnIndex": WIDTH - 1},
        "rows": [{"values": [_text_cell(stamp)]}],
        "fields": "userEnteredValue",
    }}]


# --------------------------------------------------------------------------- #
# Creation, and the one repair
# --------------------------------------------------------------------------- #

def _text_rule(rng: dict, kind: str, text: str, fmt: dict, index: int) -> dict:
    """A built-in text condition: no formula, so no argument separator for a
    locale to refuse."""
    return {"addConditionalFormatRule": {"index": index, "rule": {
        "ranges": [rng],
        "booleanRule": {
            "condition": {"type": kind, "values": [{"userEnteredValue": text}]},
            "format": fmt,
        },
    }}}


def _rule_ranges(sheet_id: int) -> tuple[dict, dict]:
    when = {"sheetId": sheet_id, "startRowIndex": FOCUS_FIRST_ROW - 1,
            "startColumnIndex": 0, "endColumnIndex": 1}
    stamp = {"sheetId": sheet_id, "startRowIndex": FOCUS_STORY_ROW - 1, "endRowIndex": FOCUS_STORY_ROW,
             "startColumnIndex": WIDTH - 1, "endColumnIndex": WIDTH}
    return when, stamp


#: Midnight's stale band (S7 3.8): row 1 turns cream while the stamp says
#: the tab was not updated. A formula, because the band colours by another
#: cell than its own — and one with no argument separator, so a ";" locale
#: takes it exactly as a "," one does. Of everything the stamp cell may say
#: (signed stamp, stale, paused, empty) only the stale words begin with "N".
STALE_BAND_FORMULA = f'=LEFT(${chr(ord("A") + WIDTH - 1)}${FOCUS_STORY_ROW})="{FOCUS_STALE_PREFIX[0]}"'


def _midnight_rules(sheet_id: int) -> list[tuple[dict, str, str, dict]]:
    """Midnight's "When": the chip fills only for time urgency — red tint for
    a passed date, amber for today or tomorrow — and "In N days" plain ink
    over the column's muted base (rule change 6). The whole band turns cream
    with amber-brown bold words when the stamp says the tab was not updated
    (S7 4.5 P1, which replaces the stamp-only rule)."""
    when, _ = _rule_ranges(sheet_id)
    band = {"sheetId": sheet_id, "startRowIndex": FOCUS_STORY_ROW - 1, "endRowIndex": FOCUS_STORY_ROW,
            "startColumnIndex": 0, "endColumnIndex": WIDTH}
    soon = style.look(style.DUE_SOON_FILL, style.DUE_SOON_TEXT, bold=True)
    return [
        (when, "TEXT_STARTS_WITH", FOCUS_OVERDUE_WORD,
         style.look(style.DUE_OVERDUE_FILL, style.DUE_OVERDUE_TEXT, bold=True)),
        (dict(when), "TEXT_EQ", FOCUS_WHEN_TODAY, soon),
        (dict(when), "TEXT_EQ", FOCUS_WHEN_TOMORROW, dict(soon)),
        (dict(when), "TEXT_STARTS_WITH", FOCUS_IN_PREFIX, style.look(None, style.BODY_TEXT, bold=False)),
        (band, "CUSTOM_FORMULA", STALE_BAND_FORMULA,
         style.look(style.STALE_BAND_FILL, style.STALE_BAND_TEXT, bold=True)),
    ]


def rule_signature(rule: dict) -> tuple | None:
    """What makes a rule one of the agent's on a focus tab: its condition and
    the range it covers, as written — never its colours, which Sheets hands
    back in its own form. ``None`` for a rule with no single range."""
    ranges = (rule or {}).get("ranges") or []
    condition = ((rule or {}).get("booleanRule") or {}).get("condition") or {}
    values = condition.get("values") or []
    if len(ranges) != 1 or len(values) != 1:
        return None
    rng = ranges[0]
    return (
        condition.get("type"), str((values[0] or {}).get("userEnteredValue") or ""),
        int(rng.get("sheetId") or 0), int(rng.get("startRowIndex") or 0),
        int(rng.get("startColumnIndex") or 0), rng.get("endColumnIndex"),
    )


def agent_rule_signatures(sheet_id: int) -> set[tuple]:
    """Every rule the agent writes on a focus tab, in either look — and so
    every rule a released version wrote: released Midnight's stamp rule has
    the classic one's condition and range. The rules carry no formula with an
    argument separator, so ";" locales take them, and so cannot carry
    ``sheet_style.RULE_TAG``: they are told from hers by matching their
    condition and range exactly (``theme-C-midnight-spec``: "matched
    exactly")."""
    built = [r["addConditionalFormatRule"]["rule"] for r in rule_requests(sheet_id)]
    built += [r["addConditionalFormatRule"]["rule"] for r in rule_requests(sheet_id, midnight=True)]
    return {sig for sig in map(rule_signature, built) if sig is not None}


def rule_requests(sheet_id: int, *, midnight: bool = False, start: int = 0) -> list[dict]:
    """Colour on the "When" cell only, with Upcoming's meaning: red, a date
    has passed; amber, today or tomorrow; green, dated and not yet pressing;
    none, no date — however long an undated row has waited. And the stamp
    turns amber when it says the tab was not updated. ``midnight``: the
    Midnight set (:func:`_midnight_rules`), whose last rule turns the whole
    band cream instead."""
    if midnight:
        return [_text_rule(rng, kind, text, fmt, start + index)
                for index, (rng, kind, text, fmt) in enumerate(_midnight_rules(sheet_id))]
    when, stamp = _rule_ranges(sheet_id)
    soon = _cell_format(DUE_SOON_FILL, DUE_SOON_TEXT, bold=True)
    rules = [
        (when, "TEXT_STARTS_WITH", FOCUS_OVERDUE_WORD,
         _cell_format(DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT, bold=True)),
        (dict(when), "TEXT_EQ", FOCUS_WHEN_TODAY, soon),
        (dict(when), "TEXT_EQ", FOCUS_WHEN_TOMORROW, dict(soon)),
        (dict(when), "TEXT_STARTS_WITH", FOCUS_IN_PREFIX, _cell_format(DUE_LATER_FILL, DUE_LATER_TEXT)),
        (stamp, "TEXT_STARTS_WITH", FOCUS_STALE_PREFIX, _cell_format(None, DEADLINE_SOON_TEXT, bold=True)),
    ]
    return [_text_rule(rng, kind, text, fmt, start + index)
            for index, (rng, kind, text, fmt) in enumerate(rules)]


#: The columns S7 mutes on a page tab, beside "When": Kind (a work tab's
#: Status sits in its slot, and its rules colour the words that ask) and Due
#: date (S7 4.5 "Static").
_MUTED_COLUMNS = (4, 5)


def _band_requests(sheet_id: int, columns) -> list[dict]:
    """Row 1 as S7's dark band over ``columns`` (S7 3.1, 4.3): the header
    fill, white, vertically centred, overflowing; the story in A1 12 pt
    bold; the stamp in the last column 9 pt slate, right-aligned with 8 px
    on its right. A column not in ``columns`` is left exactly as it is."""
    sid, g = sheet_id, style.grid_range
    columns = sorted(set(columns))
    requests = [
        style.repeat(g(sid, row=FOCUS_STORY_ROW - 1, end_row=FOCUS_STORY_ROW, col=start, end_col=end),
                     fill=style.HEADER_FILL, color=style.HEADER_TEXT, bold=False, size=style.TYPE_NOTE_PT,
                     valign="MIDDLE", wrap="OVERFLOW_CELL", padding=style.HEADER_PADDING)
        for start, end in style.runs_of(columns)
    ]
    if 0 in columns:
        requests.append(style.repeat(g(sid, row=FOCUS_STORY_ROW - 1, end_row=FOCUS_STORY_ROW, col=0, end_col=1),
                                     size=style.TYPE_SECTION_PT, bold=True))
    if WIDTH - 1 in columns:
        requests.append(style.repeat(
            g(sid, row=FOCUS_STORY_ROW - 1, end_row=FOCUS_STORY_ROW, col=WIDTH - 1, end_col=WIDTH),
            color=style.STAMP_ON_BAND, halign="RIGHT", padding={**style.HEADER_PADDING, "right": 8}))
    return requests


def _midnight_body(sheet_id: int, *, rows: int = FOCUS_GRID_ROWS) -> list[dict]:
    """Everything of Midnight's cell formats on a page tab but row 1 and the
    heads: no gridlines; the how-to line quiet; ink body text with padding,
    the bold "what to do" column, "When", Kind and Due date muted, wrap on
    every text column and the link in link colour. ``rows``: a work tab's
    taller grid."""
    sid, last = sheet_id, rows
    g = style.grid_range
    requests = [
        style.hide_gridlines(sid),
        style.repeat(g(sid, row=FOCUS_HOW_ROW - 1, end_row=FOCUS_HOW_ROW, col=0, end_col=WIDTH),
                     size=style.TYPE_NOTE_PT, color=style.MUTED_TEXT, bold=False, valign="MIDDLE",
                     wrap="OVERFLOW_CELL", padding=style.HEADER_PADDING),
        style.repeat(g(sid, row=FOCUS_FIRST_ROW - 1, end_row=last, col=0, end_col=WIDTH),
                     color=style.BODY_TEXT, valign="TOP", padding=style.PADDING),
        style.repeat(g(sid, row=FOCUS_FIRST_ROW - 1, end_row=last, col=FOCUS_HEADERS.index("Next action"),
                       end_col=FOCUS_HEADERS.index("Next action") + 1), bold=True),
    ]
    requests += [
        style.repeat(g(sid, row=FOCUS_FIRST_ROW - 1, end_row=last, col=index, end_col=index + 1),
                     color=style.MUTED_TEXT)
        for index in (0, *_MUTED_COLUMNS)
    ]
    requests += [
        style.repeat(g(sid, row=FOCUS_FIRST_ROW - 1, end_row=last, col=index, end_col=index + 1), wrap=wrap)
        for index, wrap in enumerate(FOCUS_MIDNIGHT_WRAPS)
    ]
    requests.append(style.link_look(sid, _LINK, row=FOCUS_FIRST_ROW - 1, end_row=last, number=False))
    return requests


def _midnight_cells(sheet_id: int, *, rows: int = FOCUS_GRID_ROWS) -> list[dict]:
    """Midnight's cell formats on a page tab (no widths or heights), S7's
    page anatomy: the dark band on row 1 holding the story and the signed
    stamp, the quiet how-to line, the light column heads on row 3, then the
    body (:func:`_midnight_body`)."""
    return [
        *_band_requests(sheet_id, range(WIDTH)),
        style.table_head_look(sheet_id, row=FOCUS_HEADER_ROW - 1, width=WIDTH),
        *_midnight_body(sheet_id, rows=rows),
    ]


def look_requests(
    sheet_id: int, *, rows: int = FOCUS_GRID_ROWS, wraps: tuple[str, ...] = FOCUS_COLUMN_WRAPS,
    midnight: bool = False,
) -> list[dict]:
    """Widths, the three head rows' heights, and every cell's format. Applied
    once, in the creation batch; what she changes afterwards stays hers.
    ``rows`` and ``wraps`` are a work tab's own when it is one of those (in
    Midnight every family tab wraps the same: only the link clips)."""
    if midnight:
        requests = [style.width_request(sheet_id, index, width)
                    for index, width in enumerate(FOCUS_MIDNIGHT_WIDTHS)]
        requests += [style.height_request(sheet_id, row, row + 1, pixels)
                     for row, pixels in enumerate(FOCUS_MIDNIGHT_HEAD_PIXELS)]
        return requests + _midnight_cells(sheet_id, rows=rows)
    sid, last = sheet_id, rows
    requests = [
        _dimension(sid, "COLUMNS", index, index + 1, {"pixelSize": width})
        for index, width in enumerate(FOCUS_COLUMN_WIDTHS)
    ]
    requests += [
        _dimension(sid, "ROWS", row - 1, row, {"pixelSize": pixels})
        for row, pixels in ((FOCUS_STORY_ROW, FOCUS_STORY_ROW_PIXELS), (FOCUS_HOW_ROW, FOCUS_HOW_ROW_PIXELS),
                            (FOCUS_HEADER_ROW, HEADER_ROW_PIXELS))
    ]
    requests += [
        # Rows 1-2: quiet notes that overflow into their empty neighbours.
        _format(sid, 1, FOCUS_STORY_ROW, WIDTH, FOCUS_HOW_ROW, size=TYPE_NOTE_PT, color=BODY_TEXT,
                bold=False, valign="MIDDLE", wrap="OVERFLOW_CELL"),
        _format(sid, 1, FOCUS_STORY_ROW, size=TYPE_SECTION_PT, bold=True, color=BRAND_BLUE),
        _format(sid, WIDTH, FOCUS_STORY_ROW, halign="RIGHT"),
        # Row 3: the header band, exactly the other tabs' look.
        _format(sid, 1, FOCUS_HEADER_ROW, WIDTH, FOCUS_HEADER_ROW, fill=BRAND_BLUE, color=WHITE,
                bold=True, valign="MIDDLE", wrap="CLIP"),
        _format(sid, 1, FOCUS_FIRST_ROW, WIDTH, last, valign="TOP"),
        _format(sid, FOCUS_HEADERS.index("Next action") + 1, FOCUS_FIRST_ROW,
                FOCUS_HEADERS.index("Next action") + 1, last, bold=True),
    ]
    requests += [
        _format(sid, index + 1, FOCUS_FIRST_ROW, index + 1, last, wrap=wrap)
        for index, wrap in enumerate(wraps)
    ]
    return requests


def marker_requests(meta: dict, tab: Tab, sheet_id: int) -> list[dict]:
    """``[drop any marker of this tab's that is in ``meta``…, write this one]``
    — the first part goes at the head of the creation batch and the last
    request at its very end."""
    return marker_requests_for(meta, tab.marker_key, sheet_id)


def marker_requests_for(meta: dict, key: str, sheet_id: int) -> list[dict]:
    """:func:`marker_requests` by the marker's key — a work tab's too."""
    requests: list[dict] = [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") == key and entry.get("metadataId") is not None
    ]
    requests.append({"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": key, "metadataValue": str(sheet_id),
        "location": {"spreadsheet": True}, "visibility": "DOCUMENT",
    }}})
    return requests


def creation_requests(meta: dict, tab: Tab, *, sheet_id: int, index: int, midnight: bool = False) -> list[dict]:
    """The whole tab as ONE atomic batch: any unreadable marker of its own
    dropped, the tab added at ``index`` under the chosen id, its look, its
    first words and header, the colour rules, the edit warning, and — last —
    the marker. A refused batch leaves no tab behind: an orphan tab of this
    title with no marker would read as hers forever."""
    *stale, marker = marker_requests(meta, tab, sheet_id)
    properties: dict = {
        "sheetId": sheet_id, "title": tab.title, "index": index,
        "gridProperties": {
            "rowCount": FOCUS_GRID_ROWS, "columnCount": WIDTH, "frozenRowCount": FOCUS_HEADER_ROW,
        },
    }
    color = tab_color(tab, midnight=midnight)
    if color:
        properties["tabColorStyle"] = {"rgbColor": rgb(color)}
    return [
        *stale,
        {"addSheet": {"properties": properties}},
        *look_requests(sheet_id, midnight=midnight),
        *content_requests(sheet_id, pending(tab), stamp="", clear_filter=False, midnight=midnight),
        *rule_requests(sheet_id, midnight=midnight),
        {"addProtectedRange": {"protectedRange": {
            "range": {"sheetId": sheet_id}, "description": FOCUS_PROTECTION_NOTE, "warningOnly": True,
        }}},
        marker,
    ]


def grid_repair_requests(
    sheet_id: int, *, rows: int | None, columns: int | None, want_rows: int = FOCUS_GRID_ROWS,
) -> list[dict]:
    """Rows or columns she deleted from the agent's tab, added back at the
    end — a write to a cell outside the grid is refused whole. ``None`` (the
    read did not say) is not a size: nothing is guessed. ``want_rows`` is a
    work tab's taller grid when it is one."""
    requests: list[dict] = []
    if rows is not None and rows < want_rows:
        requests.append({"appendDimension": {
            "sheetId": sheet_id, "dimension": "ROWS", "length": want_rows - int(rows)}})
    if columns is not None and columns < WIDTH:
        requests.append({"appendDimension": {
            "sheetId": sheet_id, "dimension": "COLUMNS", "length": WIDTH - int(columns)}})
    return requests


# --------------------------------------------------------------------------- #
# The one-time Midnight restyle of a focus tab that exists (``INBOX_THEME``),
# and the one-time S7 upgrade of one on a sheet already in Midnight
# --------------------------------------------------------------------------- #

#: The head rows a restyle reads back (row 1 to the header), as A1 without
#: the tab: their stored fills, the widths of their columns, their heights.
RESTYLE_RANGE = f"A1:{chr(ord('A') + WIDTH - 1)}{FOCUS_HEADER_ROW}"


#: The head-row heights a released version set, which a restyle may swap:
#: the classic look's, and released Midnight's (``midnight/1``).
_RELEASED_HEAD_PIXELS: tuple[tuple[int, int, int], ...] = (
    (FOCUS_STORY_ROW_PIXELS, FOCUS_HOW_ROW_PIXELS, HEADER_ROW_PIXELS),
    FOCUS_MIDNIGHT_1_HEAD_PIXELS,
)


def restyle_requests(
    sheet: dict, sheet_id: int, *, rows: int = FOCUS_GRID_ROWS, color: str | None = None,
    signatures: set[tuple] | None = None, rules: Callable[[int], list[dict]] | None = None,
) -> list[dict]:
    """S7's Midnight page anatomy over a page tab of the agent's made in an
    earlier look — classic, or released Midnight with its dark header on
    row 3 — from ``sheet``: its entry in ``sheet_style.theme_live`` (every
    rule of the tab, its colour, and :data:`RESTYLE_RANGE`'s stored look).
    The tab is the agent's view, rewritten whole and warning-protected, so
    its body formats are simply set; what she may have changed is compared
    first, against values only the agent ever set:

    * a head row's height only while it holds a released value, a width
      only while it holds the classic one;
    * the band only on row-1 cells with no fill of hers (none, white, or
      the band already); row-1 type only on those cells;
    * the light heads only on header cells still classic blue or Midnight's
      dark header;
    * of the conditional rules only the agent's (``signatures``, default
      :func:`agent_rule_signatures`) are replaced, the new set (``rules``,
      given the index to start at; default the Midnight set) after hers;
    * the tab colour ``color`` only on a tab with none (S7 3.5).

    ``rows``: a work tab's taller grid (``work_views.restyle_requests``)."""
    formats, widths, heights = style.stored_grid(sheet)
    existing = (sheet or {}).get("conditionalFormats") or []
    signatures = agent_rule_signatures(sheet_id) if signatures is None else signatures
    ours = [i for i, rule in enumerate(existing) if rule_signature(rule) in signatures]
    requests: list[dict] = [
        {"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": i}} for i in sorted(ours, reverse=True)
    ]
    for row, after in enumerate(FOCUS_MIDNIGHT_HEAD_PIXELS):
        if heights.get(row) != after and heights.get(row) in {pixels[row] for pixels in _RELEASED_HEAD_PIXELS}:
            requests.append(style.height_request(sheet_id, row, row + 1, after))
    for index, (before, after) in enumerate(zip(FOCUS_COLUMN_WIDTHS, FOCUS_MIDNIGHT_WIDTHS)):
        if widths.get(index) == before:
            requests.append(style.width_request(sheet_id, index, after))
    requests += _midnight_body(sheet_id, rows=rows)
    band = [c for c in range(WIDTH) if style.is_unfilled(formats.get((FOCUS_STORY_ROW - 1, c)) or {})
            or style.has_fill(formats.get((FOCUS_STORY_ROW - 1, c)) or {}, style.HEADER_FILL)]
    requests += _band_requests(sheet_id, band)
    heads = [c for c in range(WIDTH) if any(
        style.has_fill(formats.get((FOCUS_HEADER_ROW - 1, c)) or {}, fill)
        for fill in (Classic.BRAND_BLUE, style.HEADER_FILL))]
    requests += [style.table_head_look(sheet_id, row=FOCUS_HEADER_ROW - 1, width=end, start=start)
                 for start, end in style.runs_of(heads)]
    start = len(existing) - len(ours)
    requests += rules(start) if rules is not None else rule_requests(sheet_id, midnight=True, start=start)
    if color and not ((sheet or {}).get("properties") or {}).get("tabColorStyle"):
        requests.append({"updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "tabColorStyle": {"rgbColor": rgb(color)}},
            "fields": "tabColorStyle",
        }})
    return requests
