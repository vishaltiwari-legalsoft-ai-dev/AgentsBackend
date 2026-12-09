"""How the sheet looks: brand-blue headers, banded rows, readable widths, and
colour that says what each row is. Pure — it builds ``batchUpdate`` requests
from what a ``spreadsheets.get`` returned; ``sheet_writer`` does the I/O.

Applied ONCE, not on every hourly re-check: a spreadsheet-level developer
metadata entry (:data:`FORMAT_MARKER_KEY` = :data:`FORMAT_VERSION`) records
that the look was applied, and while it says so nothing here is sent again —
so a colour, width or rule she changes later stays hers. The marker is
written as the LAST request of the same atomic batch as the formatting, so it
exists exactly when the formatting does. Bumping :data:`FORMAT_VERSION`
re-applies the look once on every sheet.

Re-applying never duplicates and never touches hers:

* every conditional rule the agent writes is a custom formula carrying
  :data:`RULE_TAG` (``N("agentos-a12")=0`` is always true, so it changes no
  result). Sheets rewrites a rule's cell references when columns move, but
  not a string literal, so the tag identifies the agent's rules even after
  she inserts columns. Only tagged rules are deleted before re-adding; hers
  are left in place, and keep precedence over the agent's.
* the agent's banding has a fixed id (:data:`INBOX_BANDING_ID`); only that
  id is ever deleted. If she banded the Inbox tab herself, the agent adds
  none — Sheets refuses overlapping banding, and hers wins.

**Two looks, one switch.** The classic look (:class:`Classic`) is what every
sheet had before 2026-12-08 and what a user ``INBOX_THEME`` does not cover is
still sent, byte for byte. Midnight (the module's own constants) is the
approved theme: a new sheet of a covered user is made in it, and an existing
one is restyled ONCE (:func:`theme_requests`, marker :data:`THEME_MARKER_KEY`)
by compare-and-swap, so nothing she changed is overwritten.
"""

from __future__ import annotations

from .sheet_layout import (
    CATEGORY_LABELS, COL_ACTION, COL_CATEGORY, COL_DEADLINE, COL_STATUS, DUE_OVERDUE, DUE_UPCOMING,
    HEADERS, NO_ACTION, STATUS_DONE, STATUS_IN_PROGRESS, UPCOMING_HEADERS, WORKTREE_HEADERS,
    column_letter,
)
from .triage import NEEDS_REVIEW
from .worktree import (
    STATUS_CHASING, STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_THEM, STATUS_WAITING_ON_US,
)

FORMAT_MARKER_KEY = "agentos.a12.format"
#: Bumped to 2 when the Worktree tab arrived: the look is applied once per
#: version, so every sheet set up before it gets one more pass and then stops
#: again. Re-applying deletes only the agent's own tagged rules and banding.
FORMAT_VERSION = "2"
#: Always-true term in every agent rule's formula — see the module docstring.
RULE_TAG = 'N("agentos-a12")=0'
_TAG_TEXT = "agentos-a12"
#: The agent's banding on Inbox. Ids are per spreadsheet; this one is the
#: agent's by convention and is the only banding it ever deletes.
INBOX_BANDING_ID = 712012

#: Fields the formatting pass reads (one ``spreadsheets.get``).
FORMAT_READ_FIELDS = (
    "developerMetadata(metadataId,metadataKey,metadataValue),"
    "sheets(properties(sheetId,title),conditionalFormats,bandedRanges(bandedRangeId))"
)

# --------------------------------------------------------------------------- #
# The classic look — what every sheet wore before Midnight (develop 043f7d3),
# value for value. Every request built with ``midnight=False`` reads ONLY
# these, so a user ``INBOX_THEME`` does not cover is sent exactly what she was
# sent before; an existing v1 Dashboard (``dashboard.py``), which is never
# restyled, reads them too. The restyle of an existing
# sheet also reads them: a header fill or a width is swapped only while it
# still holds the classic value (compare-and-swap).
# --------------------------------------------------------------------------- #

class Classic:
    BRAND_BLUE = "#1746A2"
    WHITE = "#FFFFFF"
    BAND_TINT = "#F3F6FC"
    #: ``category label -> (fill, text)``; a fill of ``None`` colours the text only.
    CATEGORY_STYLE: dict[str, tuple[str | None, str]] = {
        CATEGORY_LABELS["action_required"]: ("#F9D6D5", "#7A1A16"),
        CATEGORY_LABELS["reply_needed"]: ("#FDE3C7", "#7A3B00"),
        CATEGORY_LABELS["meeting"]: ("#D7E5FB", "#0E3677"),
        CATEGORY_LABELS["finance"]: ("#D4F0DC", "#18562E"),
        CATEGORY_LABELS["notification"]: ("#E7E1F4", "#46366B"),
        CATEGORY_LABELS["fyi"]: ("#ECEDEF", "#33373D"),
        CATEGORY_LABELS["newsletter_promo"]: (None, "#8A8F98"),
        CATEGORY_LABELS[NEEDS_REVIEW]: ("#FFE69A", "#5E4500"),
    }
    DONE_FILL, DONE_TEXT = "#E2F2E5", "#7D8580"
    IN_PROGRESS_FILL, IN_PROGRESS_TEXT = "#FFF3BF", "#574400"
    DEADLINE_SOON_TEXT = "#B8420A"
    DEADLINE_OVERDUE_TEXT = "#A3161A"
    DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT = "#C0282D", "#FFFFFF"
    DUE_SOON_FILL, DUE_SOON_TEXT = "#FFD6A5", "#6E3500"
    DUE_LATER_FILL, DUE_LATER_TEXT = "#D4F0DC", "#18562E"
    CHASE_FILL, CHASE_TEXT = "#F9D6D5", "#7A1A16"
    WAITING_ON_US_FILL, WAITING_ON_US_TEXT = "#FFF3BF", "#574400"
    WAITING_ON_THEM_FILL, WAITING_ON_THEM_TEXT = "#D4F0DC", "#18562E"
    FYI_FILL, BODY_TEXT = "#ECEDEF", "#33373D"
    NEWSLETTER_GREY = "#8A8F98"
    TYPE_BODY_PT, TYPE_NOTE_PT, TYPE_SECTION_PT, TYPE_TITLE_PT, TYPE_NUMBER_PT = 10, 9, 11, 12, 16
    HEADER_ROW_PIXELS = 34
    #: Width in pixels by column name, every tab. Message ID is hidden: no width.
    COLUMN_WIDTHS: dict[str, int] = {
        "Date": 130, "Received": 130, "From": 200, "Subject": 260, "Category": 140,
        "Summary": 380, "Action": 300, "Deadline": 110, "Link": 90, "Status": 110,
        "Notes": 220, "Due": 100,
        # Worktree
        "Process": 300, "Type": 140, "Next action": 300, "Waiting since": 120,
        "Mails": 70, "Latest": 90,
    }
    WRAPPED = ("Summary", "Action", "Process", "Next action")
    CLIPPED = ("Link", "Latest")


# --------------------------------------------------------------------------- #
# Midnight (theme C, approved 2026-12-08: ``theme-C-midnight-spec.md``) — the
# look of every tab the agent creates or restyles for a user ``INBOX_THEME``
# covers. Fills only for time urgency; category is typography, not hue; red
# only for a date that has passed. Every text pair is pinned at 4.5:1 or more
# in the tests. Each constant is its own value: no role is derived from
# another's (the classic look made body text out of the FYI pair).
# --------------------------------------------------------------------------- #

WHITE = "#FFFFFF"
#: The header band and the Dashboard title band. ``BRAND_BLUE`` no longer
#: plays this role; it keeps the numbers, the Act tab's colour and the links.
HEADER_FILL = "#0F1A30"
HEADER_TEXT = "#FFFFFF"
BODY_TEXT = "#1A2233"
#: Notes, stamps, table heads, noise categories, undated "When", "No action —
#: FYI", Waiting on them.
MUTED_TEXT = "#586174"
#: A Done row's text, and a Worktree row that asks nothing. No fill.
DONE_TEXT = "#687184"
DONE_FILL: str | None = None
#: The one hairline under each row.
ROW_RULE = "#E4E8EF"
#: Table heads on the Dashboard and the stale headline. No banding anywhere.
BAND_TINT = "#F2F5FA"
BRAND_BLUE = "#1746A2"
LINK_TEXT = "#1746A2"
LINK_UNDERLINE = False
#: Bold accent text: the two asking categories, In progress, Waiting on us.
ACCENT_TEXT = "#143C8C"
DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT = "#FDE8E8", "#A31515"
DEADLINE_OVERDUE_TEXT = "#B42318"
DUE_SOON_FILL, DUE_SOON_TEXT = "#FFF0C7", "#7A4900"
DEADLINE_SOON_TEXT = "#8A5200"
CHASE_FILL: str | None = None
CHASE_TEXT = "#8A5200"
DUE_LATER_FILL: str | None = None
DUE_LATER_TEXT = "#1A2233"
IN_PROGRESS_FILL, IN_PROGRESS_TEXT = "#DFE8FA", "#143C8C"
WAITING_ON_US_FILL, WAITING_ON_US_TEXT = "#DFE8FA", "#143C8C"
WAITING_ON_THEM_FILL: str | None = None
WAITING_ON_THEM_TEXT = "#586174"
#: Neutral chips ("Check first").
FYI_FILL = "#F2F5FA"
NEUTRAL_TEXT = "#586174"
#: ``category label -> (fill, text, bold)``. "Other" has no rule.
CATEGORY_STYLE: dict[str, tuple[str | None, str, bool]] = {
    CATEGORY_LABELS["action_required"]: (None, "#143C8C", True),
    CATEGORY_LABELS["reply_needed"]: (None, "#143C8C", True),
    CATEGORY_LABELS["meeting"]: (None, "#1A2233", False),
    CATEGORY_LABELS["finance"]: (None, "#1A2233", False),
    CATEGORY_LABELS["notification"]: (None, "#586174", False),
    CATEGORY_LABELS["fyi"]: (None, "#586174", False),
    CATEGORY_LABELS["newsletter_promo"]: (None, "#586174", False),
    CATEGORY_LABELS[NEEDS_REVIEW]: (None, "#8A5200", True),
}
#: The Dashboard's daily chart: this period, and a previous one.
CHART_SERIES = "#1746A2"
CHART_PREVIOUS = "#B9C5DB"
#: S7 page anatomy (``ux-s7-beautiful`` 3.1, 3.5, 3.8): the signed stamp on
#: the dark band, the colour of a tab the agent writes (not the one to open
#: first), and the band of a tab whose last build failed. The values exist
#: in the system already (chart "previous period", the attention chip).
STAMP_ON_BAND = "#B9C5DB"
AGENT_TAB_COLOR = "#B9C5DB"
STALE_BAND_FILL, STALE_BAND_TEXT = "#FFF0C7", "#7A4900"
#: Type sizes in points: notes/stamps/table heads, body and column headers,
#: story line and section titles, the Dashboard title, an at-a-glance number.
TYPE_BODY_PT, TYPE_NOTE_PT, TYPE_SECTION_PT, TYPE_TITLE_PT, TYPE_NUMBER_PT = 10, 9, 12, 14, 18
HEADER_ROW_PIXELS = 36
#: Cell padding in pixels: body cells, and the header row (vertically centred).
PADDING = {"top": 6, "right": 6, "bottom": 6, "left": 8}
HEADER_PADDING = {"top": 0, "right": 6, "bottom": 0, "left": 8}
#: Widths in pixels by tab, each list tab at most 1,290 so a 1366-wide laptop
#: shows it without scrolling sideways. Message ID is hidden: no width.
INBOX_WIDTHS: dict[str, int] = {
    "Date": 86, "From": 128, "Subject": 160, "Category": 116, "Summary": 240, "Action": 180,
    "Deadline": 84, "Link": 84, "Status": 92, "Notes": 120,
}
UPCOMING_WIDTHS: dict[str, int] = {
    "Due": 96, "Deadline": 84, "Action": 236, "From": 136, "Subject": 176, "Summary": 300,
    "Received": 86, "Status": 92, "Link": 84,
}
WORKTREE_WIDTHS: dict[str, int] = {
    "Process": 320, "Type": 128, "Status": 128, "Next action": 376, "Waiting since": 104,
    "Due": 90, "Mails": 60, "Latest": 84,
}
#: The only columns that clip: links, and the hidden id.
MIDNIGHT_CLIPPED = ("Link", "Latest", "Message ID")
#: A link column shows the words "Open email" over the URL it holds (the
#: text section of the number format). Nothing may read these cells as
#: formatted values: ``sheet_writer.read_inbox`` reads Inbox A:K formatted but
#: takes the id from Message ID, never the link; ``read_chat_window`` reads
#: the Worktree's Latest with ``FORMULA`` (it once read it formatted and got
#: the words); the Dashboard's formulas read the value.
LINK_NUMBER_FORMAT = {"type": "TEXT", "pattern": '0;0;0;"Open email"'}

#: Records, once per sheet, that an existing sheet was given the Midnight look
#: (:func:`theme_requests`), or that a new one was made in it. Written last in
#: the same atomic batch. ``FORMAT_VERSION`` is NOT bumped for it: a bump
#: would re-run the classic pass over every sheet and reset what she changed.
#: The value says the look's revision: ``midnight/1`` is approved Midnight;
#: ``midnight/2`` adds S7's page anatomy (the dark band on row 1 of Act,
#: Long-term and every work tab). A sheet at an older revision is still
#: Midnight (:func:`is_themed`); its page tabs are brought up once
#: (``sheet_writer._pages_once``) and the marker rewritten, last.
THEME_MARKER_KEY = "agentos.a12.theme"
THEME_PREFIX = "midnight/"
THEME_REVISION = 2
THEME_VERSION = f"{THEME_PREFIX}{THEME_REVISION}"

# The names the classic builders below (and older imports) read.
CLASSIC_COLUMN_WIDTHS = Classic.COLUMN_WIDTHS
COLUMN_WIDTHS = Classic.COLUMN_WIDTHS
WRAPPED = Classic.WRAPPED
CLIPPED = Classic.CLIPPED


def rgb(hex_colour: str) -> dict:
    h = hex_colour.lstrip("#")
    return {k: int(h[i:i + 2], 16) / 255 for k, i in (("red", 0), ("green", 2), ("blue", 4))}


def _cell_format(fill: str | None, text: str | None, *, bold: bool = False,
                 strike: bool = False) -> dict:
    fmt: dict = {}
    if fill:
        fmt["backgroundColor"] = rgb(fill)
    text_format: dict = {}
    if text:
        text_format["foregroundColor"] = rgb(text)
    if bold:
        text_format["bold"] = True
    if strike:
        text_format["strikethrough"] = True
    if text_format:
        fmt["textFormat"] = text_format
    return fmt


def tagged(condition: str) -> str:
    """A custom-formula rule body, tagged as the agent's."""
    return f"=AND({condition}, {RULE_TAG})"


def is_agent_rule(rule: dict) -> bool:
    condition = ((rule or {}).get("booleanRule") or {}).get("condition") or {}
    return any(
        _TAG_TEXT in str((v or {}).get("userEnteredValue") or "").lower()
        for v in condition.get("values") or []
    )


def marker_value(meta: dict) -> str | None:
    """The formatting marker's value in a ``spreadsheets.get`` result, or
    ``None`` when the sheet has never been formatted by the agent."""
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") == FORMAT_MARKER_KEY:
            return str(entry.get("metadataValue") or "")
    return None


def is_formatted(meta: dict) -> bool:
    return marker_value(meta) == FORMAT_VERSION


# --------------------------------------------------------------------------- #
# Requests
# --------------------------------------------------------------------------- #

def _rows_from_2(sheet_id: int, col: int | None = None, *, width: int | None = None) -> dict:
    """Whole column(s) from row 2 down, open-ended so future rows are covered.
    ``col`` is 1-based (one column); ``width`` covers columns 1..width."""
    rng = {"sheetId": sheet_id, "startRowIndex": 1}
    if col is not None:
        rng.update(startColumnIndex=col - 1, endColumnIndex=col)
    else:
        rng.update(startColumnIndex=0, endColumnIndex=width)
    return rng


def _rule(rng: dict, condition: str, fmt: dict, index: int) -> dict:
    return {
        "addConditionalFormatRule": {
            "index": index,
            "rule": {
                "ranges": [rng],
                "booleanRule": {
                    "condition": {"type": "CUSTOM_FORMULA",
                                  "values": [{"userEnteredValue": tagged(condition)}]},
                    "format": fmt,
                },
            },
        }
    }


def _classic_inbox_rules(sheet_id: int) -> list[tuple[dict, str, dict]]:
    """``(range, condition, format)`` in precedence order: a Done row first
    (it wins over every other colour in that row), then Status, Deadline,
    and Category. Column letters come from the ``COL_*`` constants."""
    status = f"${column_letter(COL_STATUS)}2"
    deadline = f"${column_letter(COL_DEADLINE)}2"
    category = f"${column_letter(COL_CATEGORY)}2"
    today = 'TEXT(TODAY(), "yyyy-mm-dd")'
    in_two_days = 'TEXT(TODAY()+2, "yyyy-mm-dd")'
    open_deadline = f'{deadline}<>"", {status}<>"{STATUS_DONE}"'
    rules: list[tuple[dict, str, dict]] = [
        (_rows_from_2(sheet_id, width=len(HEADERS)), f'{status}="{STATUS_DONE}"',
         _cell_format(Classic.DONE_FILL, Classic.DONE_TEXT, strike=True)),
        (_rows_from_2(sheet_id, COL_STATUS), f'{status}="{STATUS_IN_PROGRESS}"',
         _cell_format(Classic.IN_PROGRESS_FILL, Classic.IN_PROGRESS_TEXT, bold=True)),
        # Deadline cells are ISO text, so text comparison is date comparison.
        (_rows_from_2(sheet_id, COL_DEADLINE), f"{open_deadline}, {deadline}<{today}",
         _cell_format(None, Classic.DEADLINE_OVERDUE_TEXT, bold=True)),
        (_rows_from_2(sheet_id, COL_DEADLINE),
         f"{open_deadline}, {deadline}>={today}, {deadline}<={in_two_days}",
         _cell_format(None, Classic.DEADLINE_SOON_TEXT, bold=True)),
    ]
    for label, (fill, text) in Classic.CATEGORY_STYLE.items():
        rules.append((_rows_from_2(sheet_id, COL_CATEGORY), f'{category}="{label}"',
                      _cell_format(fill, text, bold=label != CATEGORY_LABELS["newsletter_promo"])))
    return rules


def _classic_upcoming_rules(sheet_id: int) -> list[tuple[dict, str, dict]]:
    due_col = UPCOMING_HEADERS.index("Due") + 1
    due = f"${column_letter(due_col)}2"
    deadline = f"${column_letter(UPCOMING_HEADERS.index('Deadline') + 1)}2"
    tomorrow = 'TEXT(TODAY()+1, "yyyy-mm-dd")'
    cell = _rows_from_2(sheet_id, due_col)
    return [
        (cell, f'{due}="{DUE_OVERDUE}"', _cell_format(Classic.DUE_OVERDUE_FILL, Classic.DUE_OVERDUE_TEXT, bold=True)),
        (dict(cell), f'{due}="{DUE_UPCOMING}", {deadline}<={tomorrow}',
         _cell_format(Classic.DUE_SOON_FILL, Classic.DUE_SOON_TEXT, bold=True)),
        (dict(cell), f'{due}="{DUE_UPCOMING}"', _cell_format(Classic.DUE_LATER_FILL, Classic.DUE_LATER_TEXT)),
    ]


def _classic_worktree_rules(sheet_id: int) -> list[tuple[dict, str, dict]]:
    """Both alarms red across the whole row — ``Chasing`` and
    ``Overdue reply`` are the same urgency pointed in opposite directions —
    then waiting-on-us amber, waiting-on-them green, and the Due cell exactly
    as Inbox colours a deadline. The alarm rule is first and covers the whole
    row, so it wins over the Status colour beneath it: the same precedence
    Inbox gives a Done row."""
    status = f"${column_letter(WORKTREE_HEADERS.index('Status') + 1)}2"
    due = f"${column_letter(WORKTREE_HEADERS.index('Due') + 1)}2"
    today = 'TEXT(TODAY(), "yyyy-mm-dd")'
    in_two_days = 'TEXT(TODAY()+2, "yyyy-mm-dd")'
    status_cell = _rows_from_2(sheet_id, WORKTREE_HEADERS.index("Status") + 1)
    due_cell = _rows_from_2(sheet_id, WORKTREE_HEADERS.index("Due") + 1)
    return [
        (_rows_from_2(sheet_id, width=len(WORKTREE_HEADERS)),
         f'OR({status}="{STATUS_CHASING}", {status}="{STATUS_OVERDUE_REPLY}")',
         _cell_format(Classic.CHASE_FILL, Classic.CHASE_TEXT, bold=True)),
        (status_cell, f'{status}="{STATUS_WAITING_ON_US}"',
         _cell_format(Classic.WAITING_ON_US_FILL, Classic.WAITING_ON_US_TEXT, bold=True)),
        (dict(status_cell), f'{status}="{STATUS_WAITING_ON_THEM}"',
         _cell_format(Classic.WAITING_ON_THEM_FILL, Classic.WAITING_ON_THEM_TEXT)),
        # Due cells are ISO text, so text comparison is date comparison.
        (due_cell, f'{due}<>"", {due}<{today}',
         _cell_format(None, Classic.DEADLINE_OVERDUE_TEXT, bold=True)),
        (dict(due_cell), f'{due}<>"", {due}>={today}, {due}<={in_two_days}',
         _cell_format(None, Classic.DEADLINE_SOON_TEXT, bold=True)),
    ]


def _header_requests(sheet_id: int, width: int) -> list[dict]:
    return [
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                          "startColumnIndex": 0, "endColumnIndex": width},
                "cell": {"userEnteredFormat": {
                    "backgroundColor": rgb(Classic.BRAND_BLUE),
                    "textFormat": {"foregroundColor": rgb(Classic.WHITE), "bold": True},
                    "verticalAlignment": "MIDDLE",
                    "wrapStrategy": "CLIP",
                }},
                "fields": "userEnteredFormat(backgroundColor,textFormat,verticalAlignment,wrapStrategy)",
            }
        },
        {
            "updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
                "properties": {"pixelSize": Classic.HEADER_ROW_PIXELS},
                "fields": "pixelSize",
            }
        },
        {
            "updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }
        },
    ]


def _body_requests(sheet_id: int, headers: tuple[str, ...]) -> list[dict]:
    """Widths, top alignment, wrap/clip — by column NAME, so a header list
    change moves them with it. Only width and alignment fields are written;
    her fonts and colours in the body are left alone."""
    requests: list[dict] = []
    for index, name in enumerate(headers):
        width = Classic.COLUMN_WIDTHS.get(name)
        if width:  # Message ID has none: it stays hidden
            requests.append({
                "updateDimensionProperties": {
                    "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                              "startIndex": index, "endIndex": index + 1},
                    "properties": {"pixelSize": width},
                    "fields": "pixelSize",
                }
            })
    requests.append({
        "repeatCell": {
            "range": _rows_from_2(sheet_id, width=len(headers)),
            "cell": {"userEnteredFormat": {"verticalAlignment": "TOP"}},
            "fields": "userEnteredFormat.verticalAlignment",
        }
    })
    for names, strategy in ((Classic.WRAPPED, "WRAP"), (Classic.CLIPPED, "CLIP")):
        for name in names:
            if name in headers:
                requests.append({
                    "repeatCell": {
                        "range": _rows_from_2(sheet_id, headers.index(name) + 1),
                        "cell": {"userEnteredFormat": {"wrapStrategy": strategy}},
                        "fields": "userEnteredFormat.wrapStrategy",
                    }
                })
    return requests


def _sheet(meta: dict, sheet_id: int) -> dict:
    for sheet in (meta or {}).get("sheets") or []:
        if int(((sheet.get("properties") or {}).get("sheetId")) or 0) == sheet_id:
            return sheet
    return {}


def format_requests(
    meta: dict, *, inbox_sheet_id: int, upcoming_sheet_id: int,
    worktree_sheet_id: int | None = None, midnight: bool = False,
    fresh: frozenset = frozenset(),
) -> list[dict]:
    """The whole look as one ordered request list, built against ``meta``
    (a :data:`FORMAT_READ_FIELDS` read): the agent's own previous rules,
    banding and marker are removed first, then everything is added, and the
    marker is last.

    ``worktree_sheet_id`` is ``None`` when the sheet has a Worktree tab the
    agent did not create — hers. Nothing here then touches it: no header
    fill, no widths, no rules.

    ``midnight`` (``INBOX_THEME`` covers the user) builds the Midnight look
    instead (:func:`_format_requests_midnight`); without it the requests are
    the classic ones, byte for byte. ``fresh`` is the sheet ids of the tabs
    set-up created on this pass: only they get Midnight's body text colour,
    hairlines and hidden gridlines."""
    if midnight:
        return _format_requests_midnight(
            meta, inbox_sheet_id=inbox_sheet_id, upcoming_sheet_id=upcoming_sheet_id,
            worktree_sheet_id=worktree_sheet_id, fresh=frozenset(fresh),
        )
    requests: list[dict] = []
    her_rule_counts: dict[int, int] = {}
    styled = [inbox_sheet_id, upcoming_sheet_id]
    if worktree_sheet_id is not None:
        styled.append(worktree_sheet_id)
    for sheet_id in styled:
        rules = _sheet(meta, sheet_id).get("conditionalFormats") or []
        ours = [i for i, rule in enumerate(rules) if is_agent_rule(rule)]
        her_rule_counts[sheet_id] = len(rules) - len(ours)
        # Highest index first, so each deletion leaves the next index valid.
        requests += [
            {"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": i}}
            for i in sorted(ours, reverse=True)
        ]

    inbox_bands = [
        b.get("bandedRangeId") for b in _sheet(meta, inbox_sheet_id).get("bandedRanges") or []
    ]
    if INBOX_BANDING_ID in inbox_bands:
        requests.append({"deleteBanding": {"bandedRangeId": INBOX_BANDING_ID}})
    her_banding = any(b != INBOX_BANDING_ID for b in inbox_bands)

    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") == FORMAT_MARKER_KEY and entry.get("metadataId") is not None:
            requests.append({"deleteDeveloperMetadata": {"dataFilter": {
                "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}})

    requests += _header_requests(inbox_sheet_id, len(HEADERS))
    requests += _header_requests(upcoming_sheet_id, len(UPCOMING_HEADERS))
    requests += _body_requests(inbox_sheet_id, HEADERS)
    requests += _body_requests(upcoming_sheet_id, UPCOMING_HEADERS)
    if worktree_sheet_id is not None:
        requests += _header_requests(worktree_sheet_id, len(WORKTREE_HEADERS))
        requests += _body_requests(worktree_sheet_id, WORKTREE_HEADERS)
    if not her_banding:
        requests.append({
            "addBanding": {"bandedRange": {
                "bandedRangeId": INBOX_BANDING_ID,
                "range": _rows_from_2(inbox_sheet_id, width=len(HEADERS)),
                "rowProperties": {"firstBandColor": rgb(Classic.WHITE), "secondBandColor": rgb(Classic.BAND_TINT)},
            }}
        })
    # After hers: her own rules keep precedence over the agent's.
    by_tab = [(inbox_sheet_id, inbox_rules(inbox_sheet_id)),
              (upcoming_sheet_id, upcoming_rules(upcoming_sheet_id))]
    if worktree_sheet_id is not None:
        by_tab.append((worktree_sheet_id, worktree_rules(worktree_sheet_id)))
    for sheet_id, rules in by_tab:
        start = her_rule_counts[sheet_id]
        requests += [_rule(rng, cond, fmt, start + i) for i, (rng, cond, fmt) in enumerate(rules)]

    requests.append({
        "createDeveloperMetadata": {"developerMetadata": {
            "metadataKey": FORMAT_MARKER_KEY,
            "metadataValue": FORMAT_VERSION,
            "location": {"spreadsheet": True},
            "visibility": "DOCUMENT",
        }}
    })
    return requests


# --------------------------------------------------------------------------- #
# Midnight — the requests
# --------------------------------------------------------------------------- #

def repeat(
    rng: dict, *, fill: str | None = None, color: str | None = None, bold: bool | None = None,
    size: int | None = None, underline: bool | None = None, strike: bool | None = None,
    halign: str | None = None, valign: str | None = None, wrap: str | None = None,
    padding: dict | None = None, number: dict | None = None,
) -> dict:
    """One ``repeatCell`` over ``rng`` writing only the fields named: every
    other part of each cell's format is left as it is."""
    fmt: dict = {}
    text: dict = {}
    fields: list[str] = []
    if fill:
        fmt["backgroundColor"] = rgb(fill)
        fields.append("backgroundColor")
    if color:
        text["foregroundColor"] = rgb(color)
        fields.append("textFormat.foregroundColor")
    if bold is not None:
        text["bold"] = bold
        fields.append("textFormat.bold")
    if size:
        text["fontSize"] = size
        fields.append("textFormat.fontSize")
    if underline is not None:
        text["underline"] = underline
        fields.append("textFormat.underline")
    if strike is not None:
        text["strikethrough"] = strike
        fields.append("textFormat.strikethrough")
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
    if padding:
        fmt["padding"] = dict(padding)
        fields.append("padding")
    if number:
        fmt["numberFormat"] = dict(number)
        fields.append("numberFormat")
    return {"repeatCell": {
        "range": rng, "cell": {"userEnteredFormat": fmt},
        "fields": ",".join(f"userEnteredFormat.{name}" for name in fields),
    }}


def grid_range(sheet_id: int, *, row: int = 0, end_row: int | None = None, col: int = 0,
               end_col: int | None = None) -> dict:
    """0-based, end exclusive; ``None`` ends are open (every row / column)."""
    rng = {"sheetId": sheet_id, "startRowIndex": row, "startColumnIndex": col}
    if end_row is not None:
        rng["endRowIndex"] = end_row
    if end_col is not None:
        rng["endColumnIndex"] = end_col
    return rng


def width_request(sheet_id: int, index: int, pixels: int) -> dict:
    return {"updateDimensionProperties": {
        "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": index, "endIndex": index + 1},
        "properties": {"pixelSize": pixels}, "fields": "pixelSize",
    }}


def height_request(sheet_id: int, start: int, end: int, pixels: int) -> dict:
    """0-based rows ``[start, end)``."""
    return {"updateDimensionProperties": {
        "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": start, "endIndex": end},
        "properties": {"pixelSize": pixels}, "fields": "pixelSize",
    }}


def hide_gridlines(sheet_id: int) -> dict:
    return {"updateSheetProperties": {
        "properties": {"sheetId": sheet_id, "gridProperties": {"hideGridlines": True}},
        "fields": "gridProperties.hideGridlines",
    }}


def rule_line() -> dict:
    """The hairline under a row, as a border."""
    return {"style": "SOLID", "colorStyle": {"rgbColor": rgb(ROW_RULE)}}


def hairlines(rng: dict) -> dict:
    """A hairline under every row of ``rng``."""
    return {"updateBorders": {"range": rng, "bottom": rule_line(), "innerHorizontal": rule_line()}}


def look(fill: str | None, text: str | None, *, bold: bool | None = None,
         strike: bool | None = None) -> dict:
    """A conditional format's ``format``."""
    fmt: dict = {}
    text_format: dict = {}
    if fill:
        fmt["backgroundColor"] = rgb(fill)
    if text:
        text_format["foregroundColor"] = rgb(text)
    if bold is not None:
        text_format["bold"] = bold
    if strike is not None:
        text_format["strikethrough"] = strike
    if text_format:
        fmt["textFormat"] = text_format
    return fmt


_TODAY = 'TEXT(TODAY(), "yyyy-mm-dd")'
_IN_TWO_DAYS = 'TEXT(TODAY()+2, "yyyy-mm-dd")'
_TOMORROW = 'TEXT(TODAY()+1, "yyyy-mm-dd")'


def _midnight_inbox_rules(sheet_id: int) -> list[tuple[dict, str, dict]]:
    """A Done row first, as text colour only; In progress; the deadline by
    date; "No action — FYI" muted; then each category as typography, on rows
    that are not Done."""
    status = f"${column_letter(COL_STATUS)}2"
    deadline = f"${column_letter(COL_DEADLINE)}2"
    category = f"${column_letter(COL_CATEGORY)}2"
    action = f"${column_letter(COL_ACTION)}2"
    open_deadline = f'{deadline}<>"", {status}<>"{STATUS_DONE}"'
    rules: list[tuple[dict, str, dict]] = [
        (_rows_from_2(sheet_id, width=len(HEADERS)), f'{status}="{STATUS_DONE}"',
         look(None, DONE_TEXT, bold=False)),
        (_rows_from_2(sheet_id, COL_STATUS), f'{status}="{STATUS_IN_PROGRESS}"',
         look(None, ACCENT_TEXT, bold=True)),
        (_rows_from_2(sheet_id, COL_DEADLINE), f"{open_deadline}, {deadline}<{_TODAY}",
         look(None, DEADLINE_OVERDUE_TEXT, bold=True)),
        (_rows_from_2(sheet_id, COL_DEADLINE),
         f"{open_deadline}, {deadline}>={_TODAY}, {deadline}<={_IN_TWO_DAYS}",
         look(None, DEADLINE_SOON_TEXT, bold=True)),
        (_rows_from_2(sheet_id, COL_ACTION), f'{action}="{NO_ACTION}"', look(None, MUTED_TEXT)),
    ]
    for label, (fill, text, bold) in CATEGORY_STYLE.items():
        rules.append((_rows_from_2(sheet_id, COL_CATEGORY),
                      f'{category}="{label}", {status}<>"{STATUS_DONE}"', look(fill, text, bold=bold)))
    return rules


def _midnight_upcoming_rules(sheet_id: int) -> list[tuple[dict, str, dict]]:
    due_col = UPCOMING_HEADERS.index("Due") + 1
    status_col = UPCOMING_HEADERS.index("Status") + 1
    due = f"${column_letter(due_col)}2"
    deadline = f"${column_letter(UPCOMING_HEADERS.index('Deadline') + 1)}2"
    status = f"${column_letter(status_col)}2"
    cell = _rows_from_2(sheet_id, due_col)
    return [
        (cell, f'{due}="{DUE_OVERDUE}"', look(DUE_OVERDUE_FILL, DUE_OVERDUE_TEXT, bold=True)),
        (dict(cell), f'{due}="{DUE_UPCOMING}", {deadline}<={_TOMORROW}',
         look(DUE_SOON_FILL, DUE_SOON_TEXT, bold=True)),
        (_rows_from_2(sheet_id, status_col), f'{status}="{STATUS_IN_PROGRESS}"',
         look(None, ACCENT_TEXT, bold=True)),
    ]


def _midnight_worktree_rules(sheet_id: int) -> list[tuple[dict, str, dict]]:
    """A row that asks nothing is faded whole; the alarm is amber bold text
    on the Status cell only, and only where the row asks something; then
    whose move it is, and the Due cell by date. No whole-row fill."""
    col = {name: column_letter(WORKTREE_HEADERS.index(name) + 1) for name in WORKTREE_HEADERS}
    process, status, nxt, due = (f"${col[n]}2" for n in ("Process", "Status", "Next action", "Due"))
    asks = f'OR({nxt}<>"", {due}<>"")'
    alarm = f'OR({status}="{STATUS_CHASING}", {status}="{STATUS_OVERDUE_REPLY}")'
    status_cell = _rows_from_2(sheet_id, WORKTREE_HEADERS.index("Status") + 1)
    due_cell = _rows_from_2(sheet_id, WORKTREE_HEADERS.index("Due") + 1)
    return [
        (_rows_from_2(sheet_id, width=len(WORKTREE_HEADERS)), f'{process}<>"", NOT({asks})',
         look(None, DONE_TEXT, bold=False)),
        (status_cell, f"{alarm}, {asks}", look(None, CHASE_TEXT, bold=True)),
        (dict(status_cell), f'{status}="{STATUS_WAITING_ON_US}"', look(None, WAITING_ON_US_TEXT, bold=True)),
        (dict(status_cell), f'{status}="{STATUS_WAITING_ON_THEM}"',
         look(None, WAITING_ON_THEM_TEXT, bold=False)),
        (due_cell, f'{due}<>"", {due}<{_TODAY}', look(None, DEADLINE_OVERDUE_TEXT, bold=True)),
        (dict(due_cell), f'{due}<>"", {due}>={_TODAY}, {due}<={_IN_TWO_DAYS}',
         look(None, DEADLINE_SOON_TEXT, bold=True)),
    ]


def inbox_rules(sheet_id: int, *, midnight: bool = False) -> list[tuple[dict, str, dict]]:
    return _midnight_inbox_rules(sheet_id) if midnight else _classic_inbox_rules(sheet_id)


def upcoming_rules(sheet_id: int, *, midnight: bool = False) -> list[tuple[dict, str, dict]]:
    return _midnight_upcoming_rules(sheet_id) if midnight else _classic_upcoming_rules(sheet_id)


def worktree_rules(sheet_id: int, *, midnight: bool = False) -> list[tuple[dict, str, dict]]:
    return _midnight_worktree_rules(sheet_id) if midnight else _classic_worktree_rules(sheet_id)


#: Per tab: its headers, its Midnight widths, the column that holds a link,
#: and the columns an EXISTING tab of that kind is given wrap on. On Inbox
#: that is the agent's text columns only — never her Status or Notes, which
#: get padding and nothing else.
_INBOX_AGENT_TEXT = ("Date", "From", "Subject", "Category", "Summary", "Action", "Deadline")


def _tab_spec(kind: str) -> tuple[tuple[str, ...], dict[str, int], str]:
    return {
        "inbox": (HEADERS, INBOX_WIDTHS, "Link"),
        "upcoming": (UPCOMING_HEADERS, UPCOMING_WIDTHS, "Link"),
        "worktree": (WORKTREE_HEADERS, WORKTREE_WIDTHS, "Latest"),
    }[kind]


def _wrapped(kind: str, headers: tuple[str, ...], *, fresh: bool) -> tuple[str, ...]:
    if kind == "inbox" and not fresh:
        return _INBOX_AGENT_TEXT
    return tuple(name for name in headers if name not in MIDNIGHT_CLIPPED)


def header_look(sheet_id: int, *, row: int, width: int, start: int = 0) -> dict:
    """The header band's cell look over columns ``[start, width)`` of ``row``."""
    return repeat(
        grid_range(sheet_id, row=row, end_row=row + 1, col=start, end_col=width),
        fill=HEADER_FILL, color=HEADER_TEXT, bold=True, size=TYPE_BODY_PT, valign="MIDDLE",
        wrap="WRAP", padding=HEADER_PADDING,
    )


def table_head_look(sheet_id: int, *, row: int, width: int, start: int = 0) -> dict:
    """A page tab's light column heads (S7 3.1) over columns ``[start,
    width)`` of ``row``: the band tint, 10 pt bold ink, centred, clipped."""
    return repeat(
        grid_range(sheet_id, row=row, end_row=row + 1, col=start, end_col=width),
        fill=BAND_TINT, color=BODY_TEXT, bold=True, size=TYPE_BODY_PT, valign="MIDDLE",
        wrap="CLIP", padding=HEADER_PADDING,
    )


def chip_gap() -> dict:
    """The 3 px white border that keeps one "When" chip off the next."""
    return {"style": "SOLID_THICK", "colorStyle": {"rgbColor": rgb(WHITE)}}


def link_look(sheet_id: int, col: int, *, row: int = 1, end_row: int | None = None,
              number: bool = True) -> dict:
    """A link column from ``row`` down: link colour, no underline, clipped,
    and — for a column holding URLs — the words "Open email"."""
    return repeat(
        grid_range(sheet_id, row=row, end_row=end_row, col=col, end_col=col + 1),
        color=LINK_TEXT, underline=LINK_UNDERLINE, wrap="CLIP",
        number=LINK_NUMBER_FORMAT if number else None,
    )


def _midnight_tab_look(sheet_id: int, kind: str, *, fresh: bool) -> list[dict]:
    headers, widths, link = _tab_spec(kind)
    width = len(headers)
    requests: list[dict] = [
        header_look(sheet_id, row=0, width=width),
        height_request(sheet_id, 0, 1, HEADER_ROW_PIXELS),
        {"updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
            "fields": "gridProperties.frozenRowCount",
        }},
    ]
    body = _rows_from_2(sheet_id, width=width)
    if fresh:
        requests += [
            hide_gridlines(sheet_id),
            repeat(body, color=BODY_TEXT, valign="TOP", padding=PADDING),
            hairlines(dict(body)),
        ]
    else:
        requests.append(repeat(body, valign="TOP", padding=PADDING))
    requests += [
        width_request(sheet_id, headers.index(name), pixels)
        for name, pixels in widths.items() if name in headers
    ]
    for name in _wrapped(kind, headers, fresh=fresh):
        requests.append(repeat(_rows_from_2(sheet_id, headers.index(name) + 1), wrap="WRAP"))
    for name in MIDNIGHT_CLIPPED:
        if name in headers and name != link:
            requests.append(repeat(_rows_from_2(sheet_id, headers.index(name) + 1), wrap="CLIP"))
    requests.append(link_look(sheet_id, headers.index(link)))
    return requests


def _drop_markers(meta: dict, keys: tuple[str, ...]) -> list[dict]:
    return [
        {"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": entry["metadataId"]}}}}
        for entry in (meta or {}).get("developerMetadata") or []
        if entry.get("metadataKey") in keys and entry.get("metadataId") is not None
    ]


def _marker(key: str, value: str) -> dict:
    return {"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": key, "metadataValue": value,
        "location": {"spreadsheet": True}, "visibility": "DOCUMENT",
    }}}


def theme_revision(meta: dict) -> int:
    """The Midnight revision this sheet's marker records (``midnight/N`` ->
    N), the highest when there are several; 0 for none, or for a value that
    is not one of ours."""
    found = 0
    for entry in (meta or {}).get("developerMetadata") or []:
        value = str(entry.get("metadataValue") or "")
        if entry.get("metadataKey") != THEME_MARKER_KEY or not value.startswith(THEME_PREFIX):
            continue
        number = value[len(THEME_PREFIX):]
        if number.isdigit() and int(number) > 0:
            found = max(found, int(number))
    return found


def is_themed(meta: dict) -> bool:
    """Has this sheet the Midnight look, made or restyled by the agent, at
    any revision?"""
    return theme_revision(meta) > 0


def pages_behind(meta: dict) -> bool:
    """Midnight, at a revision before this one: its page tabs want S7's
    anatomy (``sheet_writer._pages_once``)."""
    return 0 < theme_revision(meta) < THEME_REVISION


def _agent_rule_deletions(meta: dict, sheet_ids: list[int]) -> tuple[list[dict], dict[int, int]]:
    """Delete the agent's tagged rules on each tab, highest index first; and
    how many of hers each tab keeps, so the new rules go in after them."""
    requests: list[dict] = []
    hers: dict[int, int] = {}
    for sheet_id in sheet_ids:
        rules = _sheet(meta, sheet_id).get("conditionalFormats") or []
        ours = [i for i, rule in enumerate(rules) if is_agent_rule(rule)]
        hers[sheet_id] = len(rules) - len(ours)
        requests += [
            {"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": i}}
            for i in sorted(ours, reverse=True)
        ]
    return requests, hers


def _midnight_rules_for(kind: str, sheet_id: int) -> list[tuple[dict, str, dict]]:
    return {"inbox": _midnight_inbox_rules, "upcoming": _midnight_upcoming_rules,
            "worktree": _midnight_worktree_rules}[kind](sheet_id)


def _format_requests_midnight(
    meta: dict, *, inbox_sheet_id: int, upcoming_sheet_id: int, worktree_sheet_id: int | None,
    fresh: frozenset,
) -> list[dict]:
    """:func:`format_requests` in Midnight: the agent's own rules, banding and
    markers removed, the look and the rules added (hers keep precedence), and
    both markers last — the format marker, then the theme marker, so a sheet
    formatted here is never restyled again by :func:`theme_requests`. No
    banding is added: Midnight has none."""
    tabs = [("inbox", inbox_sheet_id), ("upcoming", upcoming_sheet_id)]
    if worktree_sheet_id is not None:
        tabs.append(("worktree", worktree_sheet_id))
    requests, hers = _agent_rule_deletions(meta, [sheet_id for _, sheet_id in tabs])
    inbox_bands = [b.get("bandedRangeId") for b in _sheet(meta, inbox_sheet_id).get("bandedRanges") or []]
    if INBOX_BANDING_ID in inbox_bands:
        requests.append({"deleteBanding": {"bandedRangeId": INBOX_BANDING_ID}})
    requests += _drop_markers(meta, (FORMAT_MARKER_KEY, THEME_MARKER_KEY))
    for kind, sheet_id in tabs:
        requests += _midnight_tab_look(sheet_id, kind, fresh=sheet_id in fresh)
    for kind, sheet_id in tabs:
        requests += [
            _rule(rng, cond, fmt, hers[sheet_id] + i)
            for i, (rng, cond, fmt) in enumerate(_midnight_rules_for(kind, sheet_id))
        ]
    requests.append(_marker(FORMAT_MARKER_KEY, FORMAT_VERSION))
    requests.append(_marker(THEME_MARKER_KEY, theme_value_after_format(meta)))
    return requests


def theme_value_after_format(meta: dict) -> str:
    """The theme marker a Midnight format pass writes: this revision on a
    sheet that has none, and otherwise the revision it already has. The
    format pass does not touch the page tabs: on a sheet at an older
    revision their S7 upgrade (``sheet_writer._pages_once``) is still owed,
    and the marker must go on saying so; one at a newer revision (a rolled
    back release) keeps it, so nothing is redone when it rolls forward."""
    revision = theme_revision(meta)
    return f"{THEME_PREFIX}{revision}" if revision > 0 else THEME_VERSION


# --------------------------------------------------------------------------- #
# The one-time restyle of an EXISTING sheet (``INBOX_THEME``)
# --------------------------------------------------------------------------- #

#: The restyle's first read, with NO ranges: every tab's rules and banding.
#: A get that names ranges is told only of the rules and banding that
#: intersect them (throwaway sheet, 2026-12-08) — the agent's body rules start
#: at row 2 and would be missed by a read of the head rows.
THEME_RULES_FIELDS = (
    "developerMetadata(metadataId,metadataKey,metadataValue),"
    "sheets(properties(sheetId,title,tabColorStyle),conditionalFormats,bandedRanges(bandedRangeId))"
)
#: The second, naming the head rows it compares: their stored fills, the
#: widths of their columns, the heights of their rows.
THEME_HEADS_FIELDS = (
    "sheets(properties(sheetId),data(startRow,startColumn,rowData(values(userEnteredFormat("
    "backgroundColor,backgroundColorStyle))),rowMetadata(pixelSize),columnMetadata(pixelSize)))"
)


def theme_live(rules: dict, heads: dict) -> dict:
    """The two reads as one: each tab's rules and banding from the first,
    its head-row ``data`` from the second, the markers from the first."""
    data = {
        int((sheet.get("properties") or {}).get("sheetId") or -1): sheet.get("data") or []
        for sheet in (heads or {}).get("sheets") or []
    }
    sheets = []
    for sheet in (rules or {}).get("sheets") or []:
        sheet_id = int((sheet.get("properties") or {}).get("sheetId") or -1)
        sheets.append({**sheet, **({"data": data[sheet_id]} if data.get(sheet_id) else {})})
    return {"developerMetadata": (rules or {}).get("developerMetadata") or [], "sheets": sheets}


def stored_grid(sheet: dict) -> tuple[dict, dict, dict]:
    """``({(row, col): userEnteredFormat}, {col: width}, {row: height})`` from
    the ``data`` a ranged ``spreadsheets.get`` answered for one tab."""
    formats: dict[tuple[int, int], dict] = {}
    widths: dict[int, int] = {}
    heights: dict[int, int] = {}
    for block in (sheet or {}).get("data") or []:
        r0, c0 = int(block.get("startRow") or 0), int(block.get("startColumn") or 0)
        for dr, row in enumerate(block.get("rowData") or []):
            for dc, cell in enumerate((row or {}).get("values") or []):
                formats[(r0 + dr, c0 + dc)] = (cell or {}).get("userEnteredFormat") or {}
        for dr, meta in enumerate(block.get("rowMetadata") or []):
            if (meta or {}).get("pixelSize") is not None:
                heights[r0 + dr] = int(meta["pixelSize"])
        for dc, meta in enumerate(block.get("columnMetadata") or []):
            if (meta or {}).get("pixelSize") is not None:
                widths[c0 + dc] = int(meta["pixelSize"])
    return formats, widths, heights


def has_fill(fmt: dict, hex_colour: str) -> bool:
    """Is a stored cell format's fill exactly ``hex_colour``? Read as Sheets
    stores it (0-1 floats, in ``backgroundColor`` or its style twin), to the
    nearest of 256 steps. No fill at all is not a match."""
    stored = (fmt or {}).get("backgroundColor") or ((fmt or {}).get("backgroundColorStyle") or {}).get("rgbColor")
    if not stored:
        return False
    want = rgb(hex_colour)
    return all(round(float(stored.get(k) or 0) * 255) == round(want[k] * 255) for k in ("red", "green", "blue"))


def is_unfilled(fmt: dict) -> bool:
    """Has a stored cell format no fill of anyone's: none at all, or white
    (Sheets may hand white back for a cell whose other formats were set)?
    Any other fill — black, which Sheets sends as ``{}``, or a theme colour
    — is someone's."""
    fmt = fmt or {}
    if "backgroundColor" not in fmt and "backgroundColorStyle" not in fmt:
        return True
    return has_fill(fmt, WHITE)


def runs_of(columns: list[int]) -> list[tuple[int, int]]:
    """Sorted column indexes as ``[start, end)`` runs."""
    runs: list[list[int]] = []
    for col in sorted(columns):
        if runs and col == runs[-1][1]:
            runs[-1][1] = col + 1
        else:
            runs.append([col, col + 1])
    return [(a, b) for a, b in runs]


def swapped_header(sheet_id: int, formats: dict, *, row: int, width: int) -> list[dict]:
    """The header band, only on the cells whose stored fill is still the
    classic blue: a header cell she coloured is hers."""
    blue = [c for c in range(width) if has_fill(formats.get((row, c)) or {}, Classic.BRAND_BLUE)]
    return [header_look(sheet_id, row=row, width=b, start=a) for a, b in runs_of(blue)]


def theme_requests(
    live: dict, *, inbox_sheet_id: int, upcoming_sheet_id: int, worktree_sheet_id: int | None,
) -> list[dict]:
    """The Midnight look over an EXISTING Inbox, Upcoming and — only when the
    agent's marker names it — Worktree, built against ``live``
    (:func:`theme_live` of the two reads: every rule and banding, and row 1
    of each tab's stored look). Compare-and-swap
    wherever she may have changed something:

    * the agent's tagged rules only are deleted, and the new set goes in
      after hers, so hers keep precedence;
    * the agent's own banding (:data:`INBOX_BANDING_ID`) only is deleted;
    * the header band is restyled only on cells still filled classic blue,
      and its row height only while it is the classic 34 px;
    * a width only while it still equals the classic one;
    * padding on every body cell (the Sheets UI cannot set padding, so no
      choice of hers is overwritten);
    * the link column's "Open email" format and colour; wrap on the agent's
      text columns (Inbox) or every text column (the agent's own views).

    Never touched: the Inbox body's text colour, her fills, fonts, rules,
    banding and row heights, her Status and Notes beyond padding, and the
    gridlines of an existing Inbox. The marker is NOT in here: the caller
    adds the focus tabs and then :func:`theme_marker_requests`, last."""
    tabs = [("inbox", inbox_sheet_id), ("upcoming", upcoming_sheet_id)]
    if worktree_sheet_id is not None:
        tabs.append(("worktree", worktree_sheet_id))
    requests, hers = _agent_rule_deletions(live, [sheet_id for _, sheet_id in tabs])
    bands = [b.get("bandedRangeId") for b in _sheet(live, inbox_sheet_id).get("bandedRanges") or []]
    if INBOX_BANDING_ID in bands:
        requests.append({"deleteBanding": {"bandedRangeId": INBOX_BANDING_ID}})
    for kind, sheet_id in tabs:
        headers, widths, link = _tab_spec(kind)
        formats, stored_widths, heights = stored_grid(_sheet(live, sheet_id))
        requests += swapped_header(sheet_id, formats, row=0, width=len(headers))
        if heights.get(0) == Classic.HEADER_ROW_PIXELS:
            requests.append(height_request(sheet_id, 0, 1, HEADER_ROW_PIXELS))
        requests.append(repeat(_rows_from_2(sheet_id, width=len(headers)), padding=PADDING))
        for name, pixels in widths.items():
            index = headers.index(name)
            if stored_widths.get(index) == Classic.COLUMN_WIDTHS.get(name):
                requests.append(width_request(sheet_id, index, pixels))
        for name in _wrapped(kind, headers, fresh=False):
            requests.append(repeat(_rows_from_2(sheet_id, headers.index(name) + 1), wrap="WRAP"))
        requests.append(link_look(sheet_id, headers.index(link)))
    for kind, sheet_id in tabs:
        requests += [
            _rule(rng, cond, fmt, hers[sheet_id] + i)
            for i, (rng, cond, fmt) in enumerate(_midnight_rules_for(kind, sheet_id))
        ]
    return requests


def theme_marker_requests(meta: dict) -> list[dict]:
    """Any theme marker of another version dropped, this one written — the
    LAST requests of the restyle's batch, so the marker exists exactly when
    the look does."""
    return [*_drop_markers(meta, (THEME_MARKER_KEY,)), _marker(THEME_MARKER_KEY, THEME_VERSION)]
