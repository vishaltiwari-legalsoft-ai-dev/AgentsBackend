"""The Dashboard tab and "Today's plan" on it, as cells and requests. Pure:
it builds ``batchUpdate`` requests and cell values; ``sheet_writer`` does
the I/O and ``pipeline`` decides when.

**What the tab answers:** "what do I deal with first this morning, and is
anything slipping?" The plan sits at the top (rows 3-9) as the plain-language
story; the numbers under it are the evidence; the charts and top senders are
below the fold. Every heavy formula lives in the hidden columns G-Q and the
visible cells only reference them.

**Whose tab it is** (:func:`standing`), in this order: a spreadsheet-level
developer-metadata entry :data:`MARKER_KEY` holds the tab's sheet id, and a
tab with that id is the agent's whatever she renamed it to; otherwise a tab
titled :data:`DASHBOARD_TAB` is HERS and nothing is written to it; otherwise
the agent creates its own. This is the reverse of the Worktree's title-first
rule on purpose: with title-first, renaming the tab would make the agent add
a second one.

**Created whole or not at all.** The tab, its look, its formulas, its
charts, its edit warning and both markers are ONE atomic batch
(:func:`creation_requests`), with the sheet id chosen up front so later
requests in the batch can name it. A refused batch leaves no tab behind — an
orphan tab titled Dashboard with no marker would read as hers forever.

**What is repaired, and what is not.** The formulas (:func:`formula_cells`)
are compared on every hourly check with what the sheet stores and any that
differ are rewritten (:func:`repair_requests`), which refreshes the
``#gid=`` links. Text is not enough after a tab is deleted: Sheets keeps a
formula's text but leaves it bound to the dead tab, so every formula that
reads a tab made again — or now under an id other than the one recorded in
:data:`WIRED_KEY` — is entered again whatever its text. A sheet whose
locale separates arguments with ";" gets neither creation nor repair
(:func:`comma_locale`), and a formula Sheets merely shows with ";" is never
"repaired" (:func:`commas`). The look is applied once per :data:`FORMAT_VERSION` of its
own (``FORMAT_KEY``), never with ``sheet_style.FORMAT_VERSION``: bumping that
one would re-run the Inbox look and reset widths she changed. Styling, charts
and the static words are never repaired.

**Formulas name columns through constants.** Every reference into Inbox or
Worktree is built from ``sheet_layout`` (``COL_*``, ``WORKTREE_HEADERS``) and
is a whole column (``Inbox!G:G``): a row-numbered one drifts when the agent
inserts rows, as Upcoming's once did (``A85``). The Dashboard's own cells are
named once below (``PLAN_DATE``, ``GLANCE_ROWS`` …).

**Today's plan is written RAW.** Every cell the model's words reach — the
chip, the suggestion, the why — is a ``stringValue``; the link is a
``textFormatRuns`` link to a URL code built (``sheet_layout.message_link``),
never a ``HYPERLINK`` formula. The hidden cells G3-G7 carry the plan's date,
headline, notice and state, and the headline formula in B3 tells a stale plan
from today's by itself, so a dead agent still shows as stale.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime

from . import daily_plan
from .sheet_layout import (
    CATEGORY_LABELS, COL_CATEGORY, COL_DATE, COL_DEADLINE, COL_FROM, COL_MESSAGE_ID, COL_NOTES,
    COL_STATUS, INBOX_TAB, MESSAGE_URL, STATUS_DONE, UPCOMING_TAB, WORKTREE_HEADERS, WORKTREE_TAB,
    column_letter, looks_done, same_formula,
)
from . import sheet_style as _midnight
from .sheet_style import Classic, is_agent_rule, rgb, tagged

from .worktree import (
    CHASE_SILENCE_DAYS, MAX_PROCESSES, STATUS_CHASING, STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_US,
    WAITING_TODAY,
)

#: The v1 Dashboard's classic look, value for value: an existing v1 tab is
#: never restyled to Midnight (the planned Dashboard v2 replaces it), and a tab
#: made on a classic sheet must be sent exactly what develop sent.
BAND_TINT, BODY_TEXT, BRAND_BLUE, WHITE = (
    Classic.BAND_TINT, Classic.BODY_TEXT, Classic.BRAND_BLUE, Classic.WHITE)
CHASE_FILL, CHASE_TEXT, DEADLINE_OVERDUE_TEXT, DONE_TEXT = (
    Classic.CHASE_FILL, Classic.CHASE_TEXT, Classic.DEADLINE_OVERDUE_TEXT, Classic.DONE_TEXT)
DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT, DUE_SOON_FILL, DUE_SOON_TEXT = (
    Classic.DUE_OVERDUE_FILL, Classic.DUE_OVERDUE_TEXT, Classic.DUE_SOON_FILL, Classic.DUE_SOON_TEXT)
FYI_FILL, NEWSLETTER_GREY, WAITING_ON_US_FILL, WAITING_ON_US_TEXT = (
    Classic.FYI_FILL, Classic.NEWSLETTER_GREY, Classic.WAITING_ON_US_FILL, Classic.WAITING_ON_US_TEXT)
HEADER_ROW_PIXELS = Classic.HEADER_ROW_PIXELS
TYPE_BODY_PT, TYPE_NOTE_PT, TYPE_NUMBER_PT, TYPE_SECTION_PT, TYPE_TITLE_PT = (
    Classic.TYPE_BODY_PT, Classic.TYPE_NOTE_PT, Classic.TYPE_NUMBER_PT, Classic.TYPE_SECTION_PT,
    Classic.TYPE_TITLE_PT)

# --------------------------------------------------------------------------- #
# Kill switches — off means nothing NEW is done; nothing that exists is removed
# --------------------------------------------------------------------------- #

_OFF_WORDS = frozenset({"0", "false", "off", "no"})


def _switch(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() not in _OFF_WORDS


def dashboard_enabled() -> bool:
    """``INBOX_DASHBOARD`` (default on): create and repair the Dashboard tab."""
    return _switch("INBOX_DASHBOARD")


def daily_plan_enabled() -> bool:
    """``INBOX_DAILY_PLAN`` (default on): generate today's plan and write it."""
    return _switch("INBOX_DAILY_PLAN")


# --------------------------------------------------------------------------- #
# Identity — which tab is the agent's
# --------------------------------------------------------------------------- #

DASHBOARD_TAB = "Dashboard"
#: Holds the agent's Dashboard tab's sheet id. Spreadsheet-level, like the
#: Worktree's marker.
MARKER_KEY = "agentos.a12.dashboard"
#: Records that the look was applied, at :data:`FORMAT_VERSION`. Its own key:
#: ``sheet_style.FORMAT_VERSION`` is never bumped for the Dashboard.
FORMAT_KEY = "agentos.a12.dashboard_format"
FORMAT_VERSION = "1"
#: The sheet id a new Dashboard asks for — stepped over when a tab has it.
PREFERRED_SHEET_ID = 712100
#: Fixed object ids, so the agent's charts and edit warning can be told from
#: hers. Used only while no other object holds them; otherwise Sheets picks.
CHART_DAILY_ID = 712101
CHART_KINDS_ID = 712102
PROTECTED_RANGE_ID = 712103

#: Standing of the Dashboard tab, as recorded on the connection document.
#: ``ours`` — the agent's (made by it, found by its marker). ``claimed`` — she
#: has a tab of that name; nothing is created or written. ``failed`` — the
#: creation batch was refused or unanswered; nothing was left behind and the
#: next hourly check tries again. ``off`` — ``INBOX_DASHBOARD`` is off and
#: there is no tab of the agent's.
OURS = "ours"
CLAIMED = "claimed"
FAILED = "failed"
OFF = "off"
#: The sheet's locale separates formula arguments with ";" (de_DE and the
#: like). Every formula here is written with commas; Sheets refuses the
#: creation batch there, and re-entering a working formula with commas turns
#: it into ``#ERROR!``. So nothing is created or repaired (throwaway sheet,
#: 2026-12-02).
UNSUPPORTED_LOCALE = "unsupported_locale"
#: Internal only: no tab of either kind yet, so set-up creates one.
ABSENT = "absent"

#: The panel's sentence for ``claimed``.
CLAIMED_NOTE = (
    "Your sheet already has a tab named Dashboard, so the agent did not add its own. "
    "Rename yours and the agent adds its Dashboard within the hour."
)
#: The panel's sentence for ``unsupported_locale``.
UNSUPPORTED_LOCALE_NOTE = (
    "Your sheet's language and region use \";\" between formula values, which the Dashboard "
    "does not support yet, so the agent did not add or change it. Your Inbox, Upcoming and "
    "Worktree tabs are not affected."
)


def same_title(a: str, b: str) -> bool:
    """Sheets keeps tab titles unique whatever their case: ``dashboard`` and
    ``Dashboard`` cannot both exist (addSheet refused it on the throwaway
    sheet, 2026-12-02), so a title is compared the same way."""
    return str(a).casefold() == str(b).casefold()


def standing(meta: dict, tabs: dict[str, int]) -> tuple[str, int | None]:
    """``(OURS | CLAIMED | ABSENT, sheet id)`` from a ``spreadsheets.get``
    answer and its ``{title: sheet id}``. The marker wins over the title:
    a tab the marker names is the agent's whatever it is called now. A tab
    titled Dashboard in any case and not named by the marker is hers — the
    agent could not add its own beside it anyway."""
    present = set(tabs.values())
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") != MARKER_KEY:
            continue
        try:
            sheet_id = int(str(entry.get("metadataValue") or ""))
        except ValueError:
            continue
        if sheet_id in present:
            return OURS, sheet_id
    if any(same_title(title, DASHBOARD_TAB) for title in tabs):
        return CLAIMED, None
    return ABSENT, None


#: Locales whose formulas separate arguments with ",": every one here was set
#: on the throwaway sheet and a formula read back (2026-12-02). By language,
#: plus the one country that differs from its language. A locale not listed
#: is treated as ";" and gets no Dashboard: the safe side of not knowing.
_COMMA_LANGUAGES = frozenset({
    "en", "hi", "ja", "zh", "ko", "th", "iw", "bn", "gu", "kn", "ml", "mr", "pa", "ta", "te",
    "fil", "cy",
})
_COMMA_LOCALES = frozenset({"es_MX"})


def comma_locale(locale: str | None) -> bool:
    """Do formulas on a sheet of this locale take "," between arguments?
    ``None`` or "" — the read did not say — is the Sheets default, en_US."""
    code = str(locale or "").strip().replace("-", "_")
    if not code:
        return True
    return code in _COMMA_LOCALES or code.split("_", 1)[0].lower() in _COMMA_LANGUAGES


def is_styled(meta: dict) -> bool:
    return any(
        entry.get("metadataKey") == FORMAT_KEY
        and str(entry.get("metadataValue") or "") == FORMAT_VERSION
        for entry in (meta or {}).get("developerMetadata") or []
    )


def free_sheet_id(tabs: dict[str, int]) -> int:
    taken = set(tabs.values())
    sheet_id = PREFERRED_SHEET_ID
    while sheet_id in taken:
        sheet_id += 1
    return sheet_id


def title_of(tabs: dict[str, int], sheet_id: int) -> str:
    for title, tab_id in tabs.items():
        if tab_id == sheet_id:
            return title
    return DASHBOARD_TAB


def quote_tab(title: str) -> str:
    """A tab title as an A1 prefix — quoted, so a title she gave it with a
    space or an apostrophe still reads."""
    return "'" + str(title).replace("'", "''") + "'"


# --------------------------------------------------------------------------- #
# Which tabs the formulas were entered against
# --------------------------------------------------------------------------- #

#: Records the sheet ids of the tabs the Dashboard's formulas were last
#: entered against: ``inbox=<id>;upcoming=<id>;worktree=<id or ->``.
#:
#: Why it exists (throwaway sheet, 2026-12-02): when a tab a formula reads is
#: deleted, Sheets does NOT rewrite the formula's text — a FORMULA read still
#: answers ``…COUNTA(Inbox!I:I)…`` — but the cell stays bound to the dead
#: tab, and a new tab of the same name is not picked up until the formula is
#: entered again. Comparing text cannot see that; comparing these ids can.
WIRED_KEY = "agentos.a12.dashboard_wired"
_WIRED_TABS = (("inbox", INBOX_TAB), ("upcoming", UPCOMING_TAB), ("worktree", WORKTREE_TAB))


def wired_value(*, inbox_id: int, upcoming_id: int, worktree_id: int | None) -> str:
    ids = {"inbox": inbox_id, "upcoming": upcoming_id, "worktree": worktree_id}
    return ";".join(f"{name}={'-' if ids[name] is None else int(ids[name])}" for name, _ in _WIRED_TABS)


def wired_ids(meta: dict) -> dict[str, str] | None:
    """``{tab title: recorded id as text}``, or ``None`` when no record is on
    the sheet (or it cannot be read) — every formula is then entered again."""
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") != WIRED_KEY:
            continue
        pairs = dict(
            part.split("=", 1) for part in str(entry.get("metadataValue") or "").split(";") if "=" in part
        )
        if all(name in pairs for name, _ in _WIRED_TABS):
            return {title: pairs[name] for name, title in _WIRED_TABS}
    return None


def rewired_tabs(
    meta: dict, *, inbox_id: int, upcoming_id: int, worktree_id: int | None, made: set[str] = frozenset(),
) -> set[str]:
    """The tabs whose formulas must be entered again even where their text is
    right: every tab set-up made on this pass, every tab whose id is not the
    one recorded, and all of them when there is no record."""
    recorded = wired_ids(meta)
    if recorded is None:
        return {title for _, title in _WIRED_TABS}
    now = {INBOX_TAB: inbox_id, UPCOMING_TAB: upcoming_id, WORKTREE_TAB: worktree_id}
    stale = {title for title, sheet_id in now.items()
             if recorded.get(title) != ("-" if sheet_id is None else str(int(sheet_id)))}
    return stale | {title for title in made if title in now}


def reads_tab(want: "Want", tab: str) -> bool:
    return want.kind == FORMULA and f"{tab}!" in str(want.value)


def wired_marker_requests(meta: dict, *, inbox_id: int, upcoming_id: int, worktree_id: int | None) -> list[dict]:
    """Replace the record of which tabs the formulas were entered against."""
    requests: list[dict] = [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") == WIRED_KEY and entry.get("metadataId") is not None
    ]
    requests.append({"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": WIRED_KEY,
        "metadataValue": wired_value(inbox_id=inbox_id, upcoming_id=upcoming_id, worktree_id=worktree_id),
        "location": {"spreadsheet": True}, "visibility": "DOCUMENT",
    }}})
    return requests


# --------------------------------------------------------------------------- #
# Geometry — every cell of the tab is named here once
# --------------------------------------------------------------------------- #

#: 1-based columns. A and F are gutters; B..E are what she reads; G..Q are
#: hidden and hold every heavy formula.
_NUM, _TEXT, _NOTE, _LINK = 2, 3, 4, 5
_CALC = 7  # G
_DAY, _DAY_COUNT = 12, 13  # L, M
_KIND, _KIND_NOW, _KIND_BEFORE = 15, 16, 17  # O, P, Q
LAST_COLUMN = _KIND_BEFORE  # Q
ROW_COUNT = 70
#: Every cell the hourly check reads back, as A1 without the tab.
REPAIR_RANGE = f"A1:{column_letter(LAST_COLUMN)}{ROW_COUNT}"

TITLE = (_NUM, 1)
HEADLINE = (_NUM, 3)
#: Plan rows: 4 .. 3 + PLAN_ROWS. Fixed by the layout; ``daily_plan``
#: returns at most this many (pinned in the tests).
PLAN_FIRST_ROW = 4
PLAN_ROWS = 5
PLAN_LAST_ROW = PLAN_FIRST_ROW + PLAN_ROWS - 1
FOOTNOTE = (_NUM, 9)
#: The plan's hidden cells, written by the agent with the plan.
PLAN_DATE = (_CALC, 3)
PLAN_DATE_SHOWN = (_CALC, 4)
PLAN_HEADLINE = (_CALC, 5)
PLAN_NOTICE = (_CALC, 6)
PLAN_STATE = (_CALC, 7)
#: Two helper counts the visible cells and the conditional formats read.
EMAILS_ON_SHEET = (_CALC, 8)
OVERDUE_REPLIES = (_CALC, 9)

GLANCE_TITLE_ROW = 11
#: Waiting on you, overdue deadlines, deadlines in the next 7 days, emails in
#: the last 7 days.
GLANCE_ROWS = (12, 13, 14, 15)
_WAITING_ROW, _OVERDUE_ROW, _SOON_ROW, _VOLUME_ROW = GLANCE_ROWS
WAITING_TITLE_ROW, WAITING_HEAD_ROW, WAITING_FIRST_ROW = 17, 18, 19
WAITING_ROWS = 5
WAITING_ALL = (_NUM, 24)
DAILY_TITLE_ROW, DAILY_CHART_ROW = 26, 27
KINDS_TITLE_ROW, KINDS_CHART_ROW = 41, 42
SENDERS_TITLE_ROW, SENDERS_HEAD_ROW, SENDERS_FIRST_ROW = 58, 59, 60
SENDER_ROWS = 8
FOOTER = (_NUM, 69)
#: Hidden chart data: one row a day for :data:`DAYS` days under a header in
#: row 1, and one row a kind under a header.
DAYS = 30
GLANCE_DAYS = 7
_DAY_FIRST_ROW = 2
_DAY_LAST_ROW = _DAY_FIRST_ROW + DAYS - 1  # 31
#: The order the kinds chart lists them, as triage keys.
KIND_ORDER: tuple[str, ...] = (
    "action_required", "reply_needed", "meeting", "finance", "fyi", "notification",
    "newsletter_promo", "other",
)
_KIND_LAST_ROW = 1 + len(KIND_ORDER)  # 9

#: Widths in pixels, columns A..F. Hidden G..Q need none.
COLUMN_WIDTHS: tuple[int, ...] = (16, 110, 420, 300, 110, 16)
CHART_WIDTH = sum(COLUMN_WIDTHS[_NUM - 1:_LINK])  # B..E: 940
#: Row heights in pixels; a row not named is Sheets' default. Plan rows are
#: set by the plan writer (:func:`plan_requests`) and start collapsed.
ROW_HEIGHTS: dict[int, int] = {
    1: HEADER_ROW_PIXELS, 2: 8, 3: 44, 9: 21, 24: 24, 69: 21,
    **{r: 16 for r in (10, 16, 25, 40, 57, 68)},
    **{r: 28 for r in (11, 17, 26, 41, 58)},
    **{r: 36 for r in GLANCE_ROWS},
    **{r: 24 for r in (18, 59)},
    **{r: 28 for r in range(19, 24)},
    **{r: 21 for r in [*range(27, 40), *range(42, 57)]},
    **{r: 24 for r in range(60, 68)},
}
PLAN_ROW_PIXELS = 44
PLAN_TALL_ROW_PIXELS = 60
COLLAPSED_ROW_PIXELS = 2
#: A suggestion longer than this gets the taller row.
TALL_TEXT_CHARS = 120
CHART_DAILY_HEIGHT = 260
CHART_KINDS_HEIGHT = 300


def a1(cell: tuple[int, int], *, fixed: bool = False) -> str:
    col, row = cell
    letter = column_letter(col)
    return f"${letter}${row}" if fixed else f"{letter}{row}"


# --------------------------------------------------------------------------- #
# Words — written once, as text
# --------------------------------------------------------------------------- #

TITLE_TEXT = "What needs you today"
FOOTNOTE_TEXT = (
    "The agent writes this plan each morning at about 8:00. Everything below updates on its own."
)
FOOTER_TEXT = (
    "The agent keeps this tab up to date, so anything typed here may be replaced. "
    "Keep your notes on the Inbox tab."
)
PROTECTION_NOTE = "Kept up to date by the Inbox Triage agent. Anything typed here may be replaced."
FIRST_RUN = "Your first plan will appear here once the agent has read your recent mail."
WRITTEN_DAILY = "Today's plan is written at about 8:00."
NO_NEW_PLAN_TAIL = ": the agent could not write one. The Inbox Triage panel shows why."
FILLS_IN = "Fills in as emails arrive"
CANT_READ_INBOX = "Can't read the Inbox tab. The agent repairs this within the hour."
CANT_READ_WORKTREE = "Can't read the Worktree tab. The agent repairs this within the hour."
WORKTREE_IS_HERS = "Unavailable: your sheet has its own Worktree tab"
GMAIL_SEARCH_FROM = "https://mail.google.com/mail/u/0/#search/from%3A"
#: Regular expressions inside the senders formula (RE2, as Sheets runs them).
#: The address is the bracketed group at the very end of a From cell.
ADDRESS_AT_END = r"<([^<>]+)>\s*$"
ADDRESS_AT_END_ALL = r"\s*<[^<>]*>\s*$"
WRAPPING_QUOTES = r'^"(.*)"$'
PLAN_OK = "ok"
PLAN_EMPTY = "empty"

_STATIC_TEXT: dict[tuple[int, int], str] = {
    TITLE: TITLE_TEXT,
    FOOTNOTE: FOOTNOTE_TEXT,
    (_NUM, GLANCE_TITLE_ROW): "At a glance",
    (_TEXT, _WAITING_ROW): "Waiting on you: only conversations that ask something of you",
    (_TEXT, _OVERDUE_ROW): "Overdue deadlines",
    (_TEXT, _SOON_ROW): f"Deadlines in the next {GLANCE_DAYS} days",
    (_TEXT, _VOLUME_ROW): f"Emails in the last {GLANCE_DAYS} days",
    (_NUM, WAITING_TITLE_ROW): "Waiting longest for your reply",
    (_NUM, WAITING_HEAD_ROW): "Waiting",
    (_TEXT, WAITING_HEAD_ROW): "Conversation",
    (_NOTE, WAITING_HEAD_ROW): "Next action",
    (_NUM, DAILY_TITLE_ROW): f"Emails per day, last {DAYS} days",
    (_NUM, KINDS_TITLE_ROW): (
        f"Kinds of email: last {GLANCE_DAYS} days and the {GLANCE_DAYS} days before"
    ),
    (_NUM, SENDERS_TITLE_ROW): f"Who emails you most, last {DAYS} days",
    (_NUM, SENDERS_HEAD_ROW): "Emails",
    (_TEXT, SENDERS_HEAD_ROW): "Sender",
    (_NOTE, SENDERS_HEAD_ROW): "Address",
    FOOTER: FOOTER_TEXT,
    (_DAY, 1): "Day",
    (_DAY_COUNT, 1): "Emails",
    (_KIND, 1): "Kind",
    (_KIND_NOW, 1): f"Last {GLANCE_DAYS} days",
    (_KIND_BEFORE, 1): f"{GLANCE_DAYS} days before",
    **{(_KIND, 2 + i): CATEGORY_LABELS[key] for i, key in enumerate(KIND_ORDER)},
}


# --------------------------------------------------------------------------- #
# Cell contents — what each cell should hold
# --------------------------------------------------------------------------- #

FORMULA, TEXT, NUMBER, BLANK = "formula", "text", "number", "blank"


def commas(formula: str) -> str:
    """A formula with every argument separator a ";"-locale would show — ";"
    between arguments, "\\" between the columns of an array — read as the
    "," these formulas are written with. Text inside string literals is left
    alone (``"\\d+"`` keeps its backslash). Used so a formula Sheets merely
    displays with another separator is never "repaired" into an error."""
    out: list[str] = []
    quoted = False
    for ch in str(formula or ""):
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch in ";\\":
            ch = ","
        out.append(ch)
    return "".join(out)


@dataclass(frozen=True)
class Want:
    """What one cell should hold: a formula, a text, a number, or nothing."""

    kind: str
    value: object = None

    def entered(self) -> dict:
        """The cell as ``updateCells`` writes it; ``{}`` clears it."""
        if self.kind == FORMULA:
            return {"userEnteredValue": {"formulaValue": str(self.value)}}
        if self.kind == TEXT and str(self.value or "") != "":
            return {"userEnteredValue": {"stringValue": str(self.value)}}
        if self.kind == NUMBER:
            return {"userEnteredValue": {"numberValue": self.value}}
        return {}

    def matches(self, stored) -> bool:
        """Does a cell read back with ``valueRenderOption=FORMULA`` hold this?
        Sheets may re-space a formula it stores, so whitespace and case do not
        count (``sheet_layout.same_formula``), and neither does the argument
        separator a locale displays (:func:`commas`)."""
        if self.kind == FORMULA:
            return isinstance(stored, str) and same_formula(commas(stored), str(self.value))
        if self.kind == NUMBER:
            try:
                return float(stored) == float(self.value)
            except (TypeError, ValueError):
                return False
        if self.kind == TEXT and str(self.value or "") != "":
            return str(stored if stored is not None else "").strip() == str(self.value)
        return stored in (None, "")


def _f(text: str) -> Want:
    return Want(FORMULA, text)


def _q(text: str) -> str:
    """A string literal inside a formula."""
    return '"' + str(text).replace('"', '""') + '"'


def _whole(tab: str, col: int) -> str:
    letter = column_letter(col)
    return f"{tab}!{letter}:{letter}"


def _worktree(name: str) -> str:
    return _whole(WORKTREE_TAB, WORKTREE_HEADERS.index(name) + 1)


_IN_DATE = _whole(INBOX_TAB, COL_DATE)
_IN_FROM = _whole(INBOX_TAB, COL_FROM)
_IN_CATEGORY = _whole(INBOX_TAB, COL_CATEGORY)
_IN_DEADLINE = _whole(INBOX_TAB, COL_DEADLINE)
_IN_ID = _whole(INBOX_TAB, COL_MESSAGE_ID)
_IN_STATUS = _whole(INBOX_TAB, COL_STATUS)
_IN_NOTES = _whole(INBOX_TAB, COL_NOTES)
_WT_PROCESS = _worktree("Process")
_WT_STATUS = _worktree("Status")
_WT_NEXT = _worktree("Next action")
_WT_WAITING = _worktree("Waiting since")
_WT_DUE = _worktree("Due")
_WT_LATEST = _worktree("Latest")
_ISO = '"yyyy-mm-dd"'


def _day(offset: int = 0) -> str:
    """Today plus ``offset`` days, in the sheet's own zone."""
    return "TODAY()" if offset == 0 else f"TODAY(){offset:+d}"


def _iso_day(offset: int = 0) -> str:
    """Today (plus ``offset`` days) as ISO text — the form Deadline cells are
    written in, so text comparison is date comparison."""
    return f"TEXT({_day(offset)},{_ISO})"


#: A Date cell as its ISO day: the agent's text (``2026-12-02 09:00``) cut to
#: ten characters, or a real date she typed formatted as one.
_DATE_KEY = f"IF(ISNUMBER(a),TEXT(a,{_ISO}),LEFT(a,10))"
#: The same for a Deadline cell, which is ISO text unless she typed a date.
_DEADLINE_KEY = f'ARRAYFORMULA(IF(ISNUMBER(dl),TEXT(dl,{_ISO}),dl&""))'
_DEADLINES = f"LET(dl,{_IN_DEADLINE},st,{_IN_STATUS},nt,{_IN_NOTES},k,{_DEADLINE_KEY},"
#: A row the Closer marked "Looks done" and she left so (``sheet_layout.looks_done``).
#: Written inline where it is used, not bound as a ``LET`` name: a binding is
#: not array-evaluated on its own (``k`` needs its ARRAYFORMULA for that),
#: while SUMPRODUCT and FILTER array-evaluate the terms written into them.
_LOOKS_DONE = looks_done("st", "nt")
#: An open deadline: a data row, a deadline, not marked Done, not marked
#: "Looks done" by the Closer — Upcoming's own rule, so the count matches the
#: rows the link opens.
_OPEN_DEADLINE = f'(ROW(dl)>1)*(k<>"")*(st<>{_q(STATUS_DONE)})*({_LOOKS_DONE}=0)'


#: A Worktree row that asks something of her — ``worktree.Process.asks`` read
#: off the tab: an open next action or an open due date (``worktree.values``
#: leaves the cell empty when there is none).
#: The Worktree calls an FYI nobody answered an "Overdue reply" too; without
#: one of these it is not waiting on her, and is neither counted nor listed.
_ASKS_HER = f'(({_WT_NEXT}<>"")+({_WT_DUE}<>"")>0)'
_IS_OVERDUE_REPLY = f"({_WT_STATUS}={_q(STATUS_OVERDUE_REPLY)})"
_WAITS_ON_HER = f"(({_WT_STATUS}={_q(STATUS_WAITING_ON_US)})+{_IS_OVERDUE_REPLY})*{_ASKS_HER}"


def _hyperlink(gid: int, words: str) -> Want:
    return _f(f"=HYPERLINK({_q(f'#gid={int(gid)}')},{_q(words)})")


def formula_cells(
    *, inbox_id: int, upcoming_id: int, worktree_id: int | None,
) -> dict[tuple[int, int], Want]:
    """Every cell the hourly check keeps right, by ``(column, row)``.

    ``worktree_id`` is ``None`` when the Worktree tab is HERS: nothing then
    reads it — the cells that would are blank or say why, and the repair
    keeps them that way."""
    g3, g4, g5, g6, g7 = (a1(c, fixed=True) for c in (
        PLAN_DATE, PLAN_DATE_SHOWN, PLAN_HEADLINE, PLAN_NOTICE, PLAN_STATE))
    g8, g9 = a1(EMAILS_ON_SHEET, fixed=True), a1(OVERDUE_REPLIES, fixed=True)
    b12, b13, b14 = (a1((_NUM, row), fixed=True) for row in (_WAITING_ROW, _OVERDUE_ROW, _SOON_ROW))
    today = _iso_day()
    fills = _q(FILLS_IN)
    cells: dict[tuple[int, int], Want] = {}

    cells[EMAILS_ON_SHEET] = _f(f"=IFERROR(MAX(0,COUNTA({_IN_ID})-1),0)")
    # Today's plan; yesterday's, with the notice (G6) saying why there is no
    # newer one; and a plan two or more days old, which says only that no
    # plan has been written since: by then the notice describes a morning
    # long gone (a model breaker open for days writes nothing at all), and the
    # panel is where the reason lives.
    cells[HEADLINE] = _f(
        f'=IF({g3}="",IF({g6}<>"",{g6},{_q(FIRST_RUN)}),'
        f"IF({g3}>={today},{g5}&IF(AND({g7}={_q(PLAN_EMPTY)},N({b13})>0),"
        f'" "&{b13}&IF({b13}=1," older deadline is"," older deadlines are")'
        f'&" still open on the Upcoming tab.",""),'
        f'IF({g3}<{_iso_day(-1)},"No new plan since "&{g4}&{_q(NO_NEW_PLAN_TAIL)},'
        f'IF({g7}={_q(PLAN_EMPTY)},"The last plan, from "&{g4}&", had nothing for you. ",'
        f'"This plan is from "&{g4}&". ")&IF({g6}<>"",{g6},{_q(WRITTEN_DAILY)}))))'
    )

    # Overdue deadlines, and the oldest of them.
    cells[(_NUM, _OVERDUE_ROW)] = _f(
        f'=IFERROR({_DEADLINES}SUMPRODUCT({_OPEN_DEADLINE}*(k<{today}))),"")'
    )
    cells[(_NOTE, _OVERDUE_ROW)] = _f(
        f"=IFERROR(IF({g8}=0,{fills},IF(N({b13})=0,\"Nothing is past its deadline\","
        f'{_DEADLINES}o,INDEX(SORT(FILTER(k,ROW(dl)>1,k<>"",st<>{_q(STATUS_DONE)},{_LOOKS_DONE}=0,'
        f'k<{today})),1),'
        f'"Not marked Done; the oldest was due "'
        f'&TEXT(DATE(LEFT(o,4),MID(o,6,2),RIGHT(o,2)),"d mmm")))),{_q(CANT_READ_INBOX)})'
    )
    # Deadlines in the next GLANCE_DAYS days, and how many are today or tomorrow.
    soon = f"(k>={today})*(k<={_iso_day(GLANCE_DAYS - 1)})"
    cells[(_NUM, _SOON_ROW)] = _f(
        f'=IFERROR({_DEADLINES}SUMPRODUCT({_OPEN_DEADLINE}*{soon})),"")'
    )
    cells[(_NOTE, _SOON_ROW)] = _f(
        f"=IFERROR(IF({g8}=0,{fills},IF(N({b14})=0,"
        f'"No deadlines in the next {GLANCE_DAYS} days",'
        f"{_DEADLINES}s,SUMPRODUCT({_OPEN_DEADLINE}*(k>={today})*(k<={_iso_day(1)})),"
        f'IF(s=0,"None due today or tomorrow",s&" due today or tomorrow")))),'
        f"{_q(CANT_READ_INBOX)})"
    )
    # Emails in the last GLANCE_DAYS days, from the per-day counts.
    last = (a1((_DAY_COUNT, _DAY_LAST_ROW - GLANCE_DAYS + 1)), a1((_DAY_COUNT, _DAY_LAST_ROW)))
    before = (
        a1((_DAY_COUNT, _DAY_LAST_ROW - 2 * GLANCE_DAYS + 1)),
        a1((_DAY_COUNT, _DAY_LAST_ROW - GLANCE_DAYS)),
    )
    cells[(_NUM, _VOLUME_ROW)] = _f(f'=IFERROR(SUM({last[0]}:{last[1]}),"")')
    cells[(_NOTE, _VOLUME_ROW)] = _f(
        f'=IF({g8}=0,{fills},SUM({before[0]}:{before[1]})&" in the {GLANCE_DAYS} days before")'
    )
    cells[(_LINK, _OVERDUE_ROW)] = _hyperlink(upcoming_id, "Open Upcoming")
    cells[(_LINK, _SOON_ROW)] = _hyperlink(upcoming_id, "Open Upcoming")
    cells[(_LINK, _VOLUME_ROW)] = _hyperlink(inbox_id, "Open Inbox")

    # Waiting longest for your reply: a 5-column spill in G:K (waiting,
    # conversation, next action, link, status), read by B:E.
    first, spill = WAITING_FIRST_ROW, (_CALC, WAITING_FIRST_ROW)
    if worktree_id is None:
        cells[OVERDUE_REPLIES] = Want(NUMBER, 0)
        cells[(_NUM, _WAITING_ROW)] = Want(BLANK)
        cells[(_NOTE, _WAITING_ROW)] = Want(TEXT, WORKTREE_IS_HERS)
        cells[(_LINK, _WAITING_ROW)] = Want(BLANK)
        cells[WAITING_ALL] = Want(BLANK)
        cells[spill] = Want(BLANK)
    else:
        cells[OVERDUE_REPLIES] = _f(f"=IFERROR(SUMPRODUCT({_IS_OVERDUE_REPLY}*{_ASKS_HER}),0)")
        cells[(_NUM, _WAITING_ROW)] = _f(f'=IFERROR(SUMPRODUCT({_WAITS_ON_HER}),"")')
        # A full Worktree tab says what it is, not that something was cut:
        # with exactly MAX_PROCESSES conversations nothing was, with more the
        # rest are missing, and the sheet cannot tell the two apart — so the
        # words are true of both ("of the 200 most urgent" was not). Data rows
        # only (the header is not one), counted as cells with text in them.
        # "No one is waiting" is true of a full tab too, here and in the list
        # below: ``worktree.select`` gives rows to what asks something and
        # waits on her before anything else that is not among the newest.
        cells[(_NOTE, _WAITING_ROW)] = _f(
            f"=IFERROR(IF({g8}=0,{fills},IF(N({b12})=0,\"No one is waiting on a reply from you\","
            f'IF({g9}=0,"None overdue",{g9}&" overdue: no reply for {CHASE_SILENCE_DAYS} days or more"))'
            f'&IF(COUNTIF({_WT_PROCESS},"?*")-1>={MAX_PROCESSES},'
            f'" (the Worktree tab lists {MAX_PROCESSES} at most)","")),'
            f"{_q(CANT_READ_WORKTREE)})"
        )
        cells[(_LINK, _WAITING_ROW)] = _hyperlink(worktree_id, "Open Worktree")
        cells[WAITING_ALL] = _hyperlink(worktree_id, "See everything on the Worktree tab")
        days_waiting = (
            f"IF({_WT_WAITING}={_q(WAITING_TODAY)},0,"
            f'IFERROR(VALUE(REGEXEXTRACT({_WT_WAITING}&"","\\d+")),0))'
        )
        cells[spill] = _f(
            "=ARRAYFORMULA(IFERROR(ARRAY_CONSTRAIN(CHOOSECOLS(SORT(FILTER("
            f"{{{_WT_WAITING},{_WT_PROCESS},{_WT_NEXT},{_WT_LATEST},{_WT_STATUS},{days_waiting}}},"
            f"ROW({_WT_PROCESS})>1,{_WAITS_ON_HER}),"
            f"6,FALSE,2,TRUE),1,2,3,4,5),{WAITING_ROWS},5),"
            f'{{"",IF({g8}=0,{fills},"No one is waiting on a reply from you"),"","",""}}))'
        )
    for row in range(first, first + WAITING_ROWS):
        g, h, i, j = (a1((_CALC + n, row)) for n in range(4))
        cells[(_NUM, row)] = _f(f'=IF({g}="","",{g})')
        cells[(_TEXT, row)] = _f(f'=IF({h}="","",{h})')
        cells[(_NOTE, row)] = _f(f'=IF({i}="","",{i})')
        cells[(_LINK, row)] = _f(f'=IF({j}="","",HYPERLINK({j},"Open email"))')
    if worktree_id is None:
        cells[(_TEXT, first)] = Want(TEXT, WORKTREE_IS_HERS)

    # Who emails you most: a 3-column spill in G:I (count, name, address).
    # A window with no mail is decided BEFORE the QUERY: FILTER's #N/A would
    # otherwise be grouped by QUERY into a row of its own ("1 | … | #N/A",
    # seen on the throwaway sheet 2026-12-02), which the IFERROR under
    # ARRAYFORMULA only patches cell by cell.
    no_senders = f'{{"",IF({g8}=0,{fills},"No emails in the last {DAYS} days"),""}}'
    # The address is the LAST <...> and only at the end — the same reading as
    # ``worktree.email_address`` — so a display name with a <…> in it
    # (``"A <b> C" <a@z.test>``) is not taken for the address. The name drops
    # that trailing address, its wrapping quotes, and the backslash of an
    # escaped quote inside them (``"A \"B\" C"`` → ``A "B" C``).
    cells[(_CALC, SENDERS_FIRST_ROW)] = _f(
        f"=ARRAYFORMULA(IFERROR(LET(a,{_IN_DATE},f,{_IN_FROM},k,{_DATE_KEY},"
        f'from,FILTER(f,ROW(f)>1,f<>"",k>={_iso_day(-(DAYS - 1))},k<={today}),'
        f"IF(ISERROR(ROWS(from)),{no_senders},LET("
        f"addr,LOWER(TRIM(IFERROR(REGEXEXTRACT(from,{_q(ADDRESS_AT_END)}),from))),"
        f"name,TRIM(SUBSTITUTE(REGEXREPLACE(TRIM(REGEXREPLACE(from,{_q(ADDRESS_AT_END_ALL)},\"\")),"
        f'{_q(WRAPPING_QUOTES)},"$1"),{_q(chr(92) + chr(34))},CHAR(34))),'
        'g,QUERY({addr,name},"select Col1, count(Col1) group by Col1 '
        f"order by count(Col1) desc, Col1 asc limit {SENDER_ROWS} label count(Col1) ''\",0),"
        "ga,INDEX(g,0,1),"
        'HSTACK(INDEX(g,0,2),MAP(ga,LAMBDA(x,LET(nm,XLOOKUP(x,addr,name,""),IF(nm="",x,nm)))),ga)))),'
        f"{no_senders}))"
    )
    for row in range(SENDERS_FIRST_ROW, SENDERS_FIRST_ROW + SENDER_ROWS):
        g, h, i = (a1((_CALC + n, row)) for n in range(3))
        cells[(_NUM, row)] = _f(f'=IF({g}="","",{g})')
        cells[(_TEXT, row)] = _f(f'=IF({h}="","",{h})')
        cells[(_NOTE, row)] = _f(f'=IF({i}="","",{i})')
        cells[(_LINK, row)] = _f(
            f'=IF({i}="","",HYPERLINK({_q(GMAIL_SEARCH_FROM)}&ENCODEURL({i}),"See their emails"))'
        )

    # Chart data: one row a day for DAYS days, and per kind two periods.
    # Native COUNTIF(S), not MAP over SUMPRODUCT: on the 21k-row throwaway
    # sheet (2026-12-02) the SUMPRODUCT forms made every read of the
    # spreadsheet wait ~3.6s for the Dashboard to recalculate and slowed
    # a12's own row-position read by ~70%; these give the same numbers with
    # no measurable cost. Two terms each: the agent's text dates by prefix
    # (``2026-12-02*``) and a real date she typed by range.
    days = f"{a1((_DAY, _DAY_FIRST_ROW))}:{a1((_DAY, _DAY_LAST_ROW))}"
    kinds = f"{a1((_KIND, 2))}:{a1((_KIND, _KIND_LAST_ROW))}"
    cells[(_DAY, _DAY_FIRST_ROW)] = _f(f"=ARRAYFORMULA(TODAY()-{DAYS}+SEQUENCE({DAYS}))")
    cells[(_DAY_COUNT, _DAY_FIRST_ROW)] = _f(
        f'=ARRAYFORMULA(IFERROR(COUNTIF({_IN_DATE},TEXT({days},{_ISO})&"*")'
        f'+COUNTIFS({_IN_DATE},">="&{days},{_IN_DATE},"<"&({days}+1)),SEQUENCE({DAYS},1,0,0)))'
    )

    def per_kind(ago: int) -> Want:
        """The GLANCE_DAYS days that end ``ago`` days before today."""
        oldest, after = _day(-(ago + GLANCE_DAYS - 1)), _day(-(ago - 1))
        return _f(
            f"=ARRAYFORMULA(IFERROR(MAP({kinds},LAMBDA(x,"
            f"SUMPRODUCT(COUNTIFS({_IN_CATEGORY},x,{_IN_DATE},"
            f'TEXT(TODAY()-SEQUENCE({GLANCE_DAYS},1,{ago}),{_ISO})&"*"))'
            f'+COUNTIFS({_IN_CATEGORY},x,{_IN_DATE},">="&({oldest}),{_IN_DATE},"<"&({after})))),'
            f"SEQUENCE({len(KIND_ORDER)},1,0,0)))"
        )

    cells[(_KIND_NOW, 2)] = per_kind(0)
    cells[(_KIND_BEFORE, 2)] = per_kind(GLANCE_DAYS)
    return cells


def static_cells() -> dict[tuple[int, int], Want]:
    """The words written once at creation and never repaired."""
    return {cell: Want(TEXT, text) for cell, text in _STATIC_TEXT.items()}


# --------------------------------------------------------------------------- #
# Requests — creation, the once-per-version look, the hourly repair
# --------------------------------------------------------------------------- #

def _grid(sheet_id: int, c1: int, r1: int, c2: int | None = None, r2: int | None = None) -> dict:
    """1-based, inclusive ``(c1, r1)..(c2, r2)`` → a 0-based ``GridRange``."""
    return {
        "sheetId": sheet_id,
        "startRowIndex": r1 - 1, "endRowIndex": (r2 if r2 is not None else r1),
        "startColumnIndex": c1 - 1, "endColumnIndex": (c2 if c2 is not None else c1),
    }


def _cell_request(sheet_id: int, cell: tuple[int, int], want: Want) -> dict:
    col, row = cell
    return {"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": col - 1},
        "rows": [{"values": [want.entered()]}],
        "fields": "userEnteredValue",
    }}


def _cells_requests(sheet_id: int, cells: dict[tuple[int, int], Want]) -> list[dict]:
    return [
        _cell_request(sheet_id, cell, cells[cell])
        for cell in sorted(cells, key=lambda c: (c[1], c[0]))
    ]


def _format(
    sheet_id: int, c1: int, r1: int, c2: int | None = None, r2: int | None = None, *,
    fill: str | None = None, color: str | None = None, size: int | None = None,
    bold: bool | None = None, underline: bool | None = None, halign: str | None = None,
    valign: str | None = None, wrap: str | None = None, number: tuple[str, str] | None = None,
) -> dict:
    """One ``repeatCell`` writing only the fields named — every other part
    of the cell's format is left as it is."""
    fmt: dict = {}
    fields: list[str] = []
    text: dict = {}
    if fill:
        fmt["backgroundColor"] = rgb(fill)
        fields.append("backgroundColor")
    if color:
        text["foregroundColor"] = rgb(color)
        fields.append("textFormat.foregroundColor")
    if size:
        text["fontSize"] = size
        fields.append("textFormat.fontSize")
    if bold is not None:
        text["bold"] = bold
        fields.append("textFormat.bold")
    if underline is not None:
        text["underline"] = underline
        fields.append("textFormat.underline")
    if text:
        fmt["textFormat"] = text
    if halign:
        fmt["horizontalAlignment"] = halign
        fields.append("horizontalAlignment")
    if valign:
        fmt["verticalAlignment"] = valign
        fields.append("verticalAlignment")
    if wrap:
        fmt["wrapStrategy"] = wrap
        fields.append("wrapStrategy")
    if number:
        fmt["numberFormat"] = {"type": number[0], "pattern": number[1]}
        fields.append("numberFormat")
    return {"repeatCell": {
        "range": _grid(sheet_id, c1, r1, c2, r2),
        "cell": {"userEnteredFormat": fmt},
        "fields": ",".join(f"userEnteredFormat.{name}" for name in fields),
    }}


def _dimension(sheet_id: int, dimension: str, start: int, end: int, properties: dict) -> dict:
    """0-based ``[start, end)`` rows or columns."""
    return {"updateDimensionProperties": {
        "range": {"sheetId": sheet_id, "dimension": dimension, "startIndex": start, "endIndex": end},
        "properties": properties,
        "fields": ",".join(properties),
    }}


def _row_height_requests(sheet_id: int, heights: dict[int, int]) -> list[dict]:
    """Runs of rows of one height, one request each."""
    requests: list[dict] = []
    run_start = run_height = None
    previous = None
    for row in sorted(heights):
        height = heights[row]
        if run_start is not None and row == previous + 1 and height == run_height:
            previous = row
            continue
        if run_start is not None:
            requests.append(_dimension(sheet_id, "ROWS", run_start - 1, previous, {"pixelSize": run_height}))
        run_start, run_height, previous = row, height, row
    if run_start is not None:
        requests.append(_dimension(sheet_id, "ROWS", run_start - 1, previous, {"pixelSize": run_height}))
    return requests


_LINK_LOOK = {"color": BRAND_BLUE, "underline": True}
_SECTION_LOOK = {"color": BRAND_BLUE, "size": TYPE_SECTION_PT, "bold": True}
_TABLE_HEAD_LOOK = {"fill": BAND_TINT, "size": TYPE_NOTE_PT, "bold": True}

#: The v1 tab's look, by role. ``classic`` is exactly what develop sent;
#: ``midnight`` is what a v1 tab MADE on a Midnight sheet wears (new, or
#: restyled by ``INBOX_THEME``; an existing v1 tab is not restyled). Midnight's
#: rule changes for this tab: waiting days and "N overdue: no reply" amber,
#: not red; the plan chips amber/blue/neutral with a white gap between them;
#: the waiting and sender rows wrap and fit their text instead of clipping.
_V1_LOOKS: dict[str, dict] = {
    "classic": {
        "band": BRAND_BLUE, "band_text": WHITE, "body": BODY_TEXT, "title_pt": TYPE_TITLE_PT,
        "headline_pt": TYPE_SECTION_PT, "number_pt": TYPE_NUMBER_PT, "number": BRAND_BLUE,
        "link": _LINK_LOOK, "section": _SECTION_LOOK, "table_head": _TABLE_HEAD_LOOK,
        "stale_head": (BAND_TINT, BODY_TEXT), "stale_plan": (WHITE, DONE_TEXT),
        "chips": None, "waiting_alarm": DEADLINE_OVERDUE_TEXT, "series": (BRAND_BLUE, NEWSLETTER_GREY),
        "row_wrap": "CLIP", "title_px": HEADER_ROW_PIXELS, "fit_rows": False,
    },
    "midnight": {
        "band": _midnight.HEADER_FILL, "band_text": _midnight.HEADER_TEXT, "body": _midnight.BODY_TEXT,
        "title_pt": _midnight.TYPE_TITLE_PT, "headline_pt": _midnight.TYPE_SECTION_PT,
        "number_pt": _midnight.TYPE_NUMBER_PT, "number": _midnight.BRAND_BLUE,
        "link": {"color": _midnight.LINK_TEXT, "underline": _midnight.LINK_UNDERLINE},
        "section": {"color": _midnight.BODY_TEXT, "size": _midnight.TYPE_SECTION_PT, "bold": True},
        "table_head": {"fill": _midnight.BAND_TINT, "size": TYPE_NOTE_PT, "bold": True,
                       "color": _midnight.MUTED_TEXT},
        "stale_head": (_midnight.BAND_TINT, _midnight.BODY_TEXT), "stale_plan": (WHITE, _midnight.DONE_TEXT),
        "chips": "midnight", "waiting_alarm": _midnight.DEADLINE_SOON_TEXT,
        "series": (_midnight.CHART_SERIES, _midnight.CHART_PREVIOUS),
        "row_wrap": "WRAP", "title_px": 40, "fit_rows": True,
    },
}


def _v1_look(midnight: bool) -> dict:
    return _V1_LOOKS["midnight" if midnight else "classic"]


def look_requests(sheet_id: int, *, new_tab: bool = True, midnight: bool = False) -> list[dict]:
    """Widths, heights, hidden columns, the one merge, and every cell's
    format — what :data:`FORMAT_VERSION` records. On a new tab the plan rows
    start collapsed; on a tab being restyled (``new_tab=False``) their
    heights are the plan writer's and are not touched — a restyle must not
    squash the plan it is showing."""
    sid, last = sheet_id, LAST_COLUMN
    look = _v1_look(midnight)
    requests: list[dict] = [
        _dimension(sid, "COLUMNS", i, i + 1, {"pixelSize": width})
        for i, width in enumerate(COLUMN_WIDTHS)
    ]
    requests.append(_dimension(sid, "COLUMNS", _CALC - 1, last, {"hiddenByUser": True}))
    plan_rows = {r: COLLAPSED_ROW_PIXELS for r in range(PLAN_FIRST_ROW, PLAN_LAST_ROW + 1)}
    heights = {**ROW_HEIGHTS, 1: look["title_px"]}
    if look["fit_rows"]:
        # Rows whose text wraps are left to fit it: a fixed height would cut it.
        fitted = [*range(WAITING_FIRST_ROW, WAITING_FIRST_ROW + WAITING_ROWS),
                  *range(SENDERS_FIRST_ROW, SENDERS_FIRST_ROW + SENDER_ROWS)]
        heights = {row: px for row, px in heights.items() if row not in fitted}
    requests += _row_height_requests(sid, {**heights, **(plan_rows if new_tab else {})})
    requests.append({"mergeCells": {
        "range": _grid(sid, _NUM, HEADLINE[1], _LINK, HEADLINE[1]), "mergeType": "MERGE_ALL",
    }})
    sections = (GLANCE_TITLE_ROW, WAITING_TITLE_ROW, DAILY_TITLE_ROW, KINDS_TITLE_ROW, SENDERS_TITLE_ROW)
    glance_first, glance_last = GLANCE_ROWS[0], GLANCE_ROWS[-1]
    waiting_last = WAITING_FIRST_ROW + WAITING_ROWS - 1
    senders_last = SENDERS_FIRST_ROW + SENDER_ROWS - 1
    link, section, head = look["link"], look["section"], look["table_head"]
    requests += [
        _format(sid, 1, 1, last, ROW_COUNT, valign="MIDDLE", size=TYPE_BODY_PT, color=look["body"]),
        _format(sid, 1, 1, _LINK + 1, 1, fill=look["band"]),
        _format(sid, *TITLE, color=look["band_text"], bold=True, size=look["title_pt"]),
        _format(sid, _NUM, HEADLINE[1], _LINK, HEADLINE[1], size=look["headline_pt"], bold=True,
                wrap="WRAP"),
        _format(sid, _NUM, PLAN_FIRST_ROW, _NUM, PLAN_LAST_ROW, bold=True, halign="CENTER"),
        _format(sid, _TEXT, PLAN_FIRST_ROW, _TEXT, PLAN_LAST_ROW, bold=True, wrap="WRAP"),
        _format(sid, _NOTE, PLAN_FIRST_ROW, _NOTE, PLAN_LAST_ROW, wrap="WRAP"),
        _format(sid, _LINK, PLAN_FIRST_ROW, _LINK, PLAN_LAST_ROW, **link),
        _format(sid, *FOOTNOTE, size=TYPE_NOTE_PT),
        *[_format(sid, _NUM, row, **section) for row in sections],
        _format(sid, _TEXT, glance_first, _TEXT, glance_last, bold=True),
        _format(sid, _NUM, glance_first, _NUM, glance_last, size=look["number_pt"], bold=True,
                color=look["number"], halign="RIGHT", number=("NUMBER", "0")),
        _format(sid, _NOTE, glance_first, _NOTE, glance_last, wrap="WRAP"),
        _format(sid, _LINK, glance_first, _LINK, glance_last, **link),
        _format(sid, *WAITING_ALL, size=TYPE_NOTE_PT, **link),
        _format(sid, _NUM, WAITING_HEAD_ROW, _LINK, WAITING_HEAD_ROW, **head),
        _format(sid, _NUM, SENDERS_HEAD_ROW, _LINK, SENDERS_HEAD_ROW, **head),
        _format(sid, _TEXT, WAITING_FIRST_ROW, _TEXT, waiting_last, bold=True, wrap=look["row_wrap"]),
        _format(sid, _NOTE, WAITING_FIRST_ROW, _NOTE, waiting_last, wrap=look["row_wrap"]),
        _format(sid, _LINK, WAITING_FIRST_ROW, _LINK, waiting_last, **link),
        _format(sid, _NUM, SENDERS_FIRST_ROW, _NUM, senders_last, bold=True, color=look["number"],
                halign="RIGHT", number=("NUMBER", "0")),
        _format(sid, _TEXT, SENDERS_FIRST_ROW, _NOTE, senders_last, wrap=look["row_wrap"]),
        _format(sid, _LINK, SENDERS_FIRST_ROW, _LINK, senders_last, **link),
        _format(sid, *FOOTER, size=TYPE_NOTE_PT),
        _format(sid, _DAY, _DAY_FIRST_ROW, _DAY, _DAY_LAST_ROW, number=("DATE", "d mmm")),
    ]
    if midnight:
        requests += _midnight_extras(sid)
    return requests


def _midnight_extras(sid: int) -> list[dict]:
    """What Midnight adds to the v1 tab beyond value swaps, as the approved
    render draws it: a white 3 px gap above and below each plan chip (rule
    change 5); a hairline under every at-a-glance, waiting and sender row
    (and over the first glance row); list rows top-aligned with the body
    padding, so a wrapped next action does not float its neighbours to the
    middle; evidence and glance notes muted; the glance number kept off the
    label."""
    gap = {"style": "SOLID_THICK", "colorStyle": {"rgbColor": rgb(WHITE)}}
    hair = _midnight.rule_line()
    glance_first, glance_last = GLANCE_ROWS[0], GLANCE_ROWS[-1]
    waiting_last = WAITING_FIRST_ROW + WAITING_ROWS - 1
    senders_last = SENDERS_FIRST_ROW + SENDER_ROWS - 1
    padded = {"padding": dict(_midnight.PADDING)}
    out = [
        {"updateBorders": {"range": _grid(sid, _NUM, PLAN_FIRST_ROW, _NUM, PLAN_LAST_ROW),
                           "top": gap, "bottom": gap, "innerHorizontal": gap}},
        {"updateBorders": {"range": _grid(sid, _NUM, glance_first, _LINK, glance_last),
                           "top": hair, "bottom": hair, "innerHorizontal": hair}},
        _format(sid, _NOTE, PLAN_FIRST_ROW, _NOTE, PLAN_LAST_ROW, color=_midnight.MUTED_TEXT),
        _format(sid, _NOTE, glance_first, _NOTE, glance_last, color=_midnight.MUTED_TEXT),
        {"repeatCell": {
            "range": _grid(sid, _NUM, glance_first, _NUM, glance_last),
            "cell": {"userEnteredFormat": {"padding": {"top": 0, "right": 14, "bottom": 0, "left": 0}}},
            "fields": "userEnteredFormat.padding"}},
    ]
    for first, last in ((WAITING_FIRST_ROW, waiting_last), (SENDERS_FIRST_ROW, senders_last)):
        out += [
            {"updateBorders": {"range": _grid(sid, _NUM, first, _LINK, last),
                               "bottom": hair, "innerHorizontal": hair}},
            {"repeatCell": {
                "range": _grid(sid, _NUM, first, _LINK, last),
                "cell": {"userEnteredFormat": {"verticalAlignment": "TOP", **padded}},
                "fields": "userEnteredFormat.verticalAlignment,userEnteredFormat.padding"}},
        ]
    return out


def _boolean_rule(sheet_id: int, cells: tuple[int, int, int, int], condition: str, fmt: dict,
                  index: int) -> dict:
    return {"addConditionalFormatRule": {"index": index, "rule": {
        "ranges": [_grid(sheet_id, *cells)],
        "booleanRule": {
            "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": tagged(condition)}]},
            "format": fmt,
        },
    }}}


def _look(fill: str | None, text: str, *, bold: bool) -> dict:
    out: dict = {"textFormat": {"foregroundColor": rgb(text), "bold": bold}}
    if fill:
        out["backgroundColor"] = rgb(fill)
    return out


#: Chip words, most urgent first — also the order plan rows are shown in —
#: with the colours they borrow from the tabs the same alarm lives on.
CHIP_OVERDUE = "Overdue"
CHIP_DUE_SOON = "Due soon"
CHIP_OVERDUE_REPLY = "Overdue reply"
CHIP_REPLY = "Reply"
CHIP_CHASING = "Chasing"
#: A suggestion ``daily_plan`` marked ``caution`` (security F1): its text is
#: already code's "Check that this request is genuine before acting on it."
#: Neutral colours, after every action and before tidy-ups, and never counted
#: as something urgent.
CHIP_CAUTION = "Check first"
CHIP_TIDY = "Tidy up"
CHIP_ORDER: tuple[str, ...] = (
    CHIP_OVERDUE, CHIP_DUE_SOON, CHIP_OVERDUE_REPLY, CHIP_REPLY, CHIP_CHASING, CHIP_CAUTION,
    CHIP_TIDY,
)
#: The same chips in Midnight: fills only for time urgency — red tint for a
#: passed date, amber for due soon and for the two waits, the accent tint
#: for a reply, neutral for the rest.
MIDNIGHT_CHIP_STYLE: dict[str, tuple[str, str, bool]] = {
    CHIP_OVERDUE: (_midnight.DUE_OVERDUE_FILL, _midnight.DUE_OVERDUE_TEXT, True),
    CHIP_DUE_SOON: (_midnight.DUE_SOON_FILL, _midnight.DUE_SOON_TEXT, True),
    CHIP_OVERDUE_REPLY: (_midnight.DUE_SOON_FILL, _midnight.DUE_SOON_TEXT, True),
    CHIP_CHASING: (_midnight.DUE_SOON_FILL, _midnight.DUE_SOON_TEXT, True),
    CHIP_REPLY: (_midnight.IN_PROGRESS_FILL, _midnight.IN_PROGRESS_TEXT, True),
    CHIP_CAUTION: (_midnight.FYI_FILL, _midnight.NEUTRAL_TEXT, False),
    CHIP_TIDY: (_midnight.FYI_FILL, _midnight.NEUTRAL_TEXT, False),
}
#: Chips that are not something to act on today.
NOT_URGENT = frozenset({CHIP_CAUTION, CHIP_TIDY})
CHIP_STYLE: dict[str, tuple[str, str, bool]] = {
    CHIP_OVERDUE: (DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT, True),
    CHIP_DUE_SOON: (DUE_SOON_FILL, DUE_SOON_TEXT, True),
    CHIP_OVERDUE_REPLY: (CHASE_FILL, CHASE_TEXT, True),
    CHIP_CHASING: (CHASE_FILL, CHASE_TEXT, True),
    CHIP_REPLY: (WAITING_ON_US_FILL, WAITING_ON_US_TEXT, True),
    CHIP_CAUTION: (FYI_FILL, BODY_TEXT, False),
    CHIP_TIDY: (FYI_FILL, BODY_TEXT, False),
}


def rule_requests(sheet_id: int, *, start: int = 0, midnight: bool = False) -> list[dict]:
    """The conditional formats, in precedence order: a stale plan first (it
    greys its own chips), then the chips, then the three alarm counts. Red
    text only ever marks a real alarm. They point at G9 and K, never at
    another tab: a conditional format cannot reference one."""
    g3 = a1(PLAN_DATE, fixed=True)
    stale = f'{g3}<>"", {g3}<{_iso_day()}'
    first_chip = f"${column_letter(_NUM)}{PLAN_FIRST_ROW}"  # $B4: relative row, so each row its own
    status_col = column_letter(_CALC + 4)  # K: the waiting spill's status
    look = _v1_look(midnight)
    alarm = _look(None, DEADLINE_OVERDUE_TEXT if not midnight else _midnight.DEADLINE_OVERDUE_TEXT, bold=True)
    waiting = _look(None, look["waiting_alarm"], bold=True)
    chips = MIDNIGHT_CHIP_STYLE if midnight else CHIP_STYLE
    spec: list[tuple[tuple[int, int, int, int], str, dict]] = [
        ((_NUM, HEADLINE[1], _LINK, HEADLINE[1]), stale, _look(*look["stale_head"], bold=True)),
        ((_NUM, PLAN_FIRST_ROW, _LINK, PLAN_LAST_ROW), stale, _look(*look["stale_plan"], bold=False)),
    ]
    for chip in CHIP_ORDER:
        fill, text, bold = chips[chip]
        spec.append(((_NUM, PLAN_FIRST_ROW, _NUM, PLAN_LAST_ROW), f"{first_chip}={_q(chip)}",
                     _look(fill, text, bold=bold)))
    spec += [
        ((_NUM, _OVERDUE_ROW, _NUM, _OVERDUE_ROW), f"N({a1((_NUM, _OVERDUE_ROW), fixed=True)})>0", alarm),
        ((_NOTE, _WAITING_ROW, _NOTE, _WAITING_ROW), f"{a1(OVERDUE_REPLIES, fixed=True)}>0", waiting),
        ((_NUM, WAITING_FIRST_ROW, _NUM, WAITING_FIRST_ROW + WAITING_ROWS - 1),
         f"${status_col}{WAITING_FIRST_ROW}={_q(STATUS_OVERDUE_REPLY)}", waiting),
    ]
    return [_boolean_rule(sheet_id, cells, cond, fmt, start + i) for i, (cells, cond, fmt) in enumerate(spec)]


def _source(sheet_id: int, col: int, last_row: int) -> dict:
    return {"sourceRange": {"sources": [_grid(sheet_id, col, 1, col, last_row)]}}


def _chart(
    sheet_id: int, chart_id: int | None, *, chart_type: str, legend: str, domain: int,
    series: list[tuple[int, str]], last_row: int, anchor_row: int, height: int, axis: str,
    labels: bool,
) -> dict:
    chart: dict = {
        "spec": {
            # The source columns are hidden: without SHOW_ALL the chart is empty.
            "hiddenDimensionStrategy": "SHOW_ALL",
            "basicChart": {
                "chartType": chart_type,
                "legendPosition": legend,
                "headerCount": 1,
                "domains": [{"domain": _source(sheet_id, domain, last_row)}],
                "series": [
                    {
                        "series": _source(sheet_id, col, last_row),
                        "targetAxis": axis,
                        "colorStyle": {"rgbColor": rgb(colour)},
                        **({"dataLabel": {"type": "DATA", "placement": "OUTSIDE_END"}} if labels else {}),
                    }
                    for col, colour in series
                ],
            },
        },
        "position": {"overlayPosition": {
            "anchorCell": {"sheetId": sheet_id, "rowIndex": anchor_row - 1, "columnIndex": _NUM - 1},
            "offsetXPixels": 0, "offsetYPixels": 0,
            "widthPixels": CHART_WIDTH, "heightPixels": height,
        }},
    }
    if chart_id is not None:
        chart["chartId"] = chart_id
    return {"addChart": {"chart": chart}}


def chart_requests(
    sheet_id: int, *, daily_id: int | None, kinds_id: int | None, midnight: bool = False,
) -> list[dict]:
    """Emails per day (columns, no legend) and kinds of email over two
    periods (bars, legend on top, values at the bar ends). No titles: the
    sheet row above each chart is its title."""
    now, before = _v1_look(midnight)["series"]
    added = [
        _chart(sheet_id, daily_id, chart_type="COLUMN", legend="NO_LEGEND", domain=_DAY,
               series=[(_DAY_COUNT, now)], last_row=_DAY_LAST_ROW,
               anchor_row=DAILY_CHART_ROW, height=CHART_DAILY_HEIGHT, axis="LEFT_AXIS",
               labels=False),
        _chart(sheet_id, kinds_id, chart_type="BAR", legend="TOP_LEGEND", domain=_KIND,
               series=[(_KIND_NOW, now), (_KIND_BEFORE, before)],
               last_row=_KIND_LAST_ROW, anchor_row=KINDS_CHART_ROW, height=CHART_KINDS_HEIGHT,
               axis="BOTTOM_AXIS", labels=True),
    ]
    if not midnight:
        return added
    # Sheets drops series colours sent with addChart (read back live: none
    # stored) and keeps them from an updateChartSpec in the same batch. A
    # chart whose id Sheets chooses cannot be addressed in it, and keeps the
    # default colours.
    return added + [
        {"updateChartSpec": {"chartId": chart_id, "spec": request["addChart"]["chart"]["spec"]}}
        for chart_id, request in ((daily_id, added[0]), (kinds_id, added[1])) if chart_id is not None
    ]


def _marker_requests(meta: dict, sheet_id: int | None, *, keys: tuple[str, ...]) -> list[dict]:
    """Drop every entry under ``keys``; then, with a sheet id, write the
    ownership marker (when asked for) and the format marker afresh."""
    requests: list[dict] = [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") in keys and entry.get("metadataId") is not None
    ]
    values = {MARKER_KEY: str(sheet_id), FORMAT_KEY: FORMAT_VERSION}
    for key in keys:
        requests.append({"createDeveloperMetadata": {"developerMetadata": {
            "metadataKey": key, "metadataValue": values[key],
            "location": {"spreadsheet": True}, "visibility": "DOCUMENT",
        }}})
    return requests


def _free(wanted: int, taken: set[int]) -> int | None:
    return None if wanted in taken else wanted


def creation_requests(
    meta: dict, *, sheet_id: int, inbox_id: int, upcoming_id: int, worktree_id: int | None,
    taken_charts: set[int] = frozenset(), taken_protected: set[int] = frozenset(),
    midnight: bool = False,
) -> list[dict]:
    """The whole tab as ONE atomic batch: any stale marker dropped, the tab
    added leftmost under the chosen id, its look, its words and formulas, the
    conditional formats, both charts, the edit warning, and — last — both
    markers. A fixed object id another object already holds is left to
    Sheets to choose, so a chart she moved elsewhere cannot block creation."""
    requests: list[dict] = [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") in (MARKER_KEY, FORMAT_KEY, WIRED_KEY)
        and entry.get("metadataId") is not None
    ]
    requests.append({"addSheet": {"properties": {
        "sheetId": sheet_id, "title": DASHBOARD_TAB, "index": 0,
        "gridProperties": {
            "rowCount": ROW_COUNT, "columnCount": LAST_COLUMN,
            "frozenRowCount": 1, "hideGridlines": True,
        },
    }}})
    requests += look_requests(sheet_id, **({"midnight": True} if midnight else {}))
    requests += _cells_requests(sheet_id, {
        **static_cells(),
        **formula_cells(inbox_id=inbox_id, upcoming_id=upcoming_id, worktree_id=worktree_id),
    })
    requests += rule_requests(sheet_id, **({"midnight": True} if midnight else {}))
    requests += chart_requests(
        sheet_id, daily_id=_free(CHART_DAILY_ID, set(taken_charts)),
        kinds_id=_free(CHART_KINDS_ID, set(taken_charts)), **({"midnight": True} if midnight else {}),
    )
    protected: dict = {"range": {"sheetId": sheet_id}, "description": PROTECTION_NOTE, "warningOnly": True}
    if _free(PROTECTED_RANGE_ID, set(taken_protected)) is not None:
        protected["protectedRangeId"] = PROTECTED_RANGE_ID
    requests.append({"addProtectedRange": {"protectedRange": protected}})
    requests += wired_marker_requests({}, inbox_id=inbox_id, upcoming_id=upcoming_id, worktree_id=worktree_id)
    requests += _marker_requests({}, sheet_id, keys=(MARKER_KEY, FORMAT_KEY))
    return requests


def restyle_requests(meta: dict, live: dict, *, sheet_id: int) -> list[dict]:
    """The look once more, for a Dashboard of the agent's whose format
    marker is missing or of another version. ``live`` is a get of every
    tab's conditional formats and charts. The agent's tagged rules on this
    tab are replaced (hers keep precedence), a chart is added only when the
    tab has none, and the format marker is written last. Nothing here
    touches the cells' contents, the tab's name or its position."""
    sheet = next(
        (s for s in (live or {}).get("sheets") or []
         if int((s.get("properties") or {}).get("sheetId") or -1) == sheet_id), {},
    )
    rules = sheet.get("conditionalFormats") or []
    ours = [i for i, rule in enumerate(rules) if is_agent_rule(rule)]
    requests: list[dict] = [
        {"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": i}} for i in sorted(ours, reverse=True)
    ]
    requests.append({"unmergeCells": {"range": _grid(sheet_id, _NUM, HEADLINE[1], _LINK, HEADLINE[1])}})
    requests += look_requests(sheet_id, new_tab=False)
    requests += rule_requests(sheet_id, start=len(rules) - len(ours))
    if not sheet.get("charts"):
        taken = {
            int(chart.get("chartId")) for s in (live or {}).get("sheets") or []
            for chart in s.get("charts") or [] if chart.get("chartId") is not None
        }
        requests += chart_requests(
            sheet_id, daily_id=_free(CHART_DAILY_ID, taken), kinds_id=_free(CHART_KINDS_ID, taken),
        )
    requests += _marker_requests(meta, sheet_id, keys=(FORMAT_KEY,))
    return requests


def repair_requests(
    sheet_id: int, wanted: dict[tuple[int, int], Want], grid: list[list], *,
    rewire: set[str] = frozenset(),
) -> list[dict]:
    """The cells whose stored content is not what :func:`formula_cells`
    wants, rewritten one by one — and every formula that reads a tab in
    ``rewire`` (:func:`rewired_tabs`), whatever its text: a formula bound to
    a deleted tab reads back exactly as it was written. ``grid`` is
    :data:`REPAIR_RANGE` read with ``valueRenderOption=FORMULA`` (row 1
    first, ragged as Sheets answers)."""
    out: list[dict] = []
    for cell in sorted(wanted, key=lambda c: (c[1], c[0])):
        col, row = cell
        line = grid[row - 1] if row - 1 < len(grid) else []
        stored = line[col - 1] if col - 1 < len(line) else ""
        want = wanted[cell]
        if not want.matches(stored) or any(reads_tab(want, tab) for tab in rewire):
            out.append(_cell_request(sheet_id, cell, want))
    return out


# --------------------------------------------------------------------------- #
# Today's plan — rows, headline, notice, and the cells they go in
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class PlanRow:
    """One plan row as written: the chip (code's word), the suggestion and
    its evidence (the model's, already neutralised by ``daily_plan``) and the
    link (built by code)."""

    chip: str
    text: str
    why: str
    link: str
    #: ``daily_plan`` marked it (security F1): the text is code's caution
    #: sentence and the chip is :data:`CHIP_CAUTION`. Kept in the record so a
    #: re-made tab shows the same chip.
    caution: bool = False

    def as_doc(self) -> dict:
        return {"chip": self.chip, "text": self.text, "why": self.why, "link": self.link,
                "caution": self.caution}

    @classmethod
    def from_doc(cls, doc: dict) -> "PlanRow | None":
        doc = doc or {}
        caution = bool(doc.get("caution"))
        chip = CHIP_CAUTION if caution else str(doc.get("chip") or "")
        if chip not in CHIP_ORDER:
            return None
        link = str(doc.get("link") or "")
        # Defence in depth: only a link of the shape code builds is written.
        if not link.startswith(MESSAGE_URL.split("{", 1)[0]):
            link = ""
        return cls(chip=chip, text=str(doc.get("text") or ""), why=str(doc.get("why") or ""),
                   link=link, caution=caution)


def chip_for(suggestion, by_id: dict) -> str | None:
    """The chip, decided by code from the kind and the facts it cites — and
    "Check first" for a suggestion ``daily_plan`` marked as one to verify,
    whatever its kind."""
    if getattr(suggestion, "caution", False):
        return CHIP_CAUTION
    facts = [by_id[c] for c in suggestion.cites if c in by_id]
    if suggestion.kind == "deadline":
        overdue = any(
            isinstance(f.payload.get("due_in_days"), int) and f.payload["due_in_days"] < 0 for f in facts
        )
        return CHIP_OVERDUE if overdue else CHIP_DUE_SOON
    if suggestion.kind == "reply":
        late = any(f.type == daily_plan.FACT_THREAD and f.status == STATUS_OVERDUE_REPLY for f in facts)
        return CHIP_OVERDUE_REPLY if late else CHIP_REPLY
    if suggestion.kind == "follow_up":
        return CHIP_CHASING
    if suggestion.kind == "tidy":
        return CHIP_TIDY
    return None


def plan_rows(suggestions, candidates) -> list[PlanRow]:
    """The suggestions as rows, in chip order (most urgent first) and, within
    one chip, in the model's order — so "most urgent first" is true by
    construction, not by the model's say-so."""
    by_id = candidates.by_id
    rows: list[tuple[int, int, PlanRow]] = []
    for position, suggestion in enumerate(suggestions):
        chip = chip_for(suggestion, by_id)
        if chip is None:
            continue
        rows.append((CHIP_ORDER.index(chip), position, PlanRow(
            chip=chip, text=suggestion.text, why=suggestion.why, link=suggestion.link,
            caution=chip == CHIP_CAUTION,
        )))
    return [row for _rank, _pos, row in sorted(rows, key=lambda item: (item[0], item[1]))][:PLAN_ROWS]


def _plural(count: int, one: str, many: str) -> str:
    return f"1 {one}" if count == 1 else f"{count} {many}"


def headline_for(rows: list[PlanRow]) -> str:
    """The plan in one sentence. A "Check first" row is never counted as
    something urgent: with nothing else to act on, the headline says so."""
    countable = [row for row in rows if row.chip != CHIP_CAUTION]
    checks = len(rows) - len(countable)
    if any(row.chip not in NOT_URGENT for row in countable):
        count = len(countable)
        return "1 thing for today." if count == 1 else f"{count} things for today, most urgent first."
    parts = []
    if checks:
        parts.append(f"{_plural(checks, 'email', 'emails')} to check before acting on "
                     f"{'it' if checks == 1 else 'them'}")
    if countable:
        parts.append(f"{_plural(len(countable), 'idea', 'ideas')} to make your inbox quieter")
    return "Nothing urgent today." + (" " + "; ".join(parts) + "." if parts else "")


def shown_date(iso: str) -> str:
    """``2026-12-02`` → ``Wed 2 Dec``; ``""`` for no date."""
    try:
        day = date.fromisoformat(str(iso or ""))
    except ValueError:
        return ""
    return f"{day:%a} {day.day} {day:%b}"


def _text_cell(value: str) -> dict:
    return {"userEnteredValue": {"stringValue": value}} if value else {}


def _link_cell(url: str) -> dict:
    """"Open email" linked to ``url`` by a text run. Sheets stores a run
    that covers the whole text as the cell's own ``textFormat.link`` (seen on
    the throwaway sheet, 2026-12-02), so the same link is set there too — and
    :data:`_PLAN_FIELDS` clears it on every cell that has none, or a row
    emptied by the next plan would keep the old link."""
    if not url:
        return {}
    return {
        "userEnteredValue": {"stringValue": "Open email"},
        "textFormatRuns": [{"startIndex": 0, "format": {
            "link": {"uri": url}, "foregroundColor": rgb(BRAND_BLUE), "underline": True,
        }}],
        "userEnteredFormat": {"textFormat": {"link": {"uri": url}}},
    }


#: What a plan row write sets — and so clears where a cell gives nothing:
#: the value, the text runs, and the cell-level link (no other format).
_PLAN_FIELDS = "userEnteredValue,textFormatRuns,userEnteredFormat.textFormat.link"


def plan_requests(
    sheet_id: int, *, date_iso: str, state: str, headline: str, notice: str, rows: list[PlanRow],
) -> list[dict]:
    """Everything the plan puts on the tab: G3-G7, rows 4-8 and their
    heights. Every value is a ``stringValue``; the link is a text run. A row
    with nothing in it is cleared — values and runs — and collapsed."""
    hidden = [date_iso, shown_date(date_iso), headline, notice, state]
    col, top = PLAN_DATE
    requests: list[dict] = [{"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": top - 1, "columnIndex": col - 1},
        "rows": [{"values": [_text_cell(value)]} for value in hidden],
        "fields": "userEnteredValue",
    }}]
    shown = list(rows)[:PLAN_ROWS]
    lines = []
    heights: dict[int, int] = {}
    for index in range(PLAN_ROWS):
        row = shown[index] if index < len(shown) else None
        number = PLAN_FIRST_ROW + index
        if row is None:
            lines.append({"values": [{}, {}, {}, {}]})
            heights[number] = COLLAPSED_ROW_PIXELS
            continue
        lines.append({"values": [
            _text_cell(row.chip), _text_cell(row.text), _text_cell(row.why), _link_cell(row.link),
        ]})
        heights[number] = PLAN_TALL_ROW_PIXELS if len(row.text) > TALL_TEXT_CHARS else PLAN_ROW_PIXELS
    requests.append({"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": PLAN_FIRST_ROW - 1, "columnIndex": _NUM - 1},
        "rows": lines,
        "fields": _PLAN_FIELDS,
    }})
    requests += [
        _dimension(sheet_id, "ROWS", row - 1, row, {"pixelSize": height})
        for row, height in sorted(heights.items())
    ]
    return requests


def notice_requests(sheet_id: int, notice: str) -> list[dict]:
    """G6 alone — what an unavailable plan writes: the last plan stays."""
    col, row = PLAN_NOTICE
    return [{"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": col - 1},
        "rows": [{"values": [_text_cell(notice)]}],
        "fields": "userEnteredValue",
    }}]


# --------------------------------------------------------------------------- #
# When the plan is written, and what G6 says meanwhile — in the sheet's zone
# --------------------------------------------------------------------------- #

#: The first sheet-local hour a day's plan is attempted. Attempt n (1-based)
#: is the first fire at or after hour ``PLAN_FIRST_HOUR + n - 1`` — and only
#: after a ``retry=True`` failure — so the window closes at
#: ``PLAN_FIRST_HOUR + MAX_ATTEMPTS_PER_DAY`` (11:00).
PLAN_FIRST_HOUR = 8
PLAN_LAST_HOUR = PLAN_FIRST_HOUR + daily_plan.MAX_ATTEMPTS_PER_DAY  # exclusive

OUTCOME_OK, OUTCOME_EMPTY, OUTCOME_UNAVAILABLE = "ok", "empty", "unavailable"

NOTICE_BACKFILL = (
    "The agent is still reading your recent mail, so the numbers below are filling in. "
    "Your first plan follows."
)
NOTICE_FIRST_TODAY = f"Your first plan arrives today at about {PLAN_FIRST_HOUR}:00."
NOTICE_FIRST_TOMORROW = f"Your first plan arrives tomorrow at about {PLAN_FIRST_HOUR}:00."
NOTICE_RETRY = (
    "Today's plan isn't ready: the AI service is not available right now. "
    "The agent tries again at about {hour}:00."
)
_NEXT_DAY = f"The next one is due tomorrow at about {PLAN_FIRST_HOUR}:00."
NOTICE_GAVE_UP = (
    f"Today's plan could not be written: the AI service was not available this morning. {_NEXT_DAY}"
)
NOTICE_NOT_WRITTEN = "Today's plan could not be written: {why}. " + _NEXT_DAY
#: Any code that is not worth another try today and has no words of its own
#: (a code ``daily_plan`` adds later needs no change here).
NOTICE_NOT_WRITTEN_GENERIC = f"Today's plan could not be written. {_NEXT_DAY}"
NOTICE_DISCONNECTED = (
    "Gmail is disconnected, so no new plan is being written. Reconnect it in AgentOS to resume."
)
#: The sheet's words for the non-retry codes that have their own. The
#: module's ``Unavailable.reason`` names the provider and goes to the panel
#: only; the sheet never shows it.
_NOT_WRITTEN_WHY = {
    daily_plan.UNAVAILABLE_REFUSED: "the AI service declined the request",
    daily_plan.UNAVAILABLE_BAD_OUTPUT: "the AI's answer could not be read",
    daily_plan.UNAVAILABLE_UNGROUNDED: "none of the AI's suggestions could be tied to your emails",
}


def _today(plan: dict, local: datetime) -> dict:
    """The plan's record of today's attempts, or ``{}`` on a new day."""
    return plan if str(plan.get("day") or "") == local.date().isoformat() else {}


def plan_due(plan: dict, local: datetime) -> bool:
    """Is a model call due on this fire? Only between :data:`PLAN_FIRST_HOUR`
    and :data:`PLAN_LAST_HOUR` sheet-local; once a day; again only after a
    ``retry=True`` failure, at most ``daily_plan.MAX_ATTEMPTS_PER_DAY`` times
    a day, and never twice inside one hour."""
    if not PLAN_FIRST_HOUR <= local.hour < PLAN_LAST_HOUR:
        return False
    today = _today(plan or {}, local)
    if not today:
        return True
    if today.get("outcome") in (OUTCOME_OK, OUTCOME_EMPTY) or not today.get("retry"):
        return False
    if int(today.get("attempts") or 0) >= daily_plan.MAX_ATTEMPTS_PER_DAY:
        return False
    return local.hour > int(today.get("attempt_hour") or 0)


def unavailable_notice(*, code: str, retry: bool, attempts: int, attempt_hour: int) -> str:
    if retry:
        next_hour = attempt_hour + 1
        if attempts < daily_plan.MAX_ATTEMPTS_PER_DAY and next_hour < PLAN_LAST_HOUR:
            return NOTICE_RETRY.format(hour=next_hour)
        return NOTICE_GAVE_UP
    why = _NOT_WRITTEN_WHY.get(code)
    return NOTICE_NOT_WRITTEN.format(why=why) if why else NOTICE_NOT_WRITTEN_GENERIC


def notice_for(plan: dict, local: datetime, *, ready: bool, connected: bool = True) -> str:
    """What G6 should say now. ``""`` once today's plan exists (the headline
    formula says the rest), and whenever there is nothing to explain."""
    plan = plan or {}
    if not connected:
        return NOTICE_DISCONNECTED
    today = _today(plan, local)
    if today.get("outcome") in (OUTCOME_OK, OUTCOME_EMPTY):
        return ""
    if not ready:
        return NOTICE_BACKFILL
    if today.get("outcome") == OUTCOME_UNAVAILABLE:
        return unavailable_notice(
            code=str(today.get("code") or ""), retry=bool(today.get("retry")),
            attempts=int(today.get("attempts") or 0), attempt_hour=int(today.get("attempt_hour") or 0),
        )
    if not plan.get("date"):
        if local.hour < PLAN_FIRST_HOUR:
            return NOTICE_FIRST_TODAY
        if local.hour >= PLAN_LAST_HOUR:
            return NOTICE_FIRST_TOMORROW
    return ""


def shown_plan_requests(sheet_id: int, plan: dict, *, notice: str) -> list[dict]:
    """The whole plan block from the connection document's ``plan`` — how a
    re-created tab gets its plan straight back, with no model call."""
    plan = plan or {}
    rows = [row for row in (PlanRow.from_doc(r) for r in plan.get("rows") or []) if row is not None]
    return plan_requests(
        sheet_id, date_iso=str(plan.get("date") or ""), state=str(plan.get("state") or ""),
        headline=str(plan.get("headline") or ""), notice=notice, rows=rows,
    )
