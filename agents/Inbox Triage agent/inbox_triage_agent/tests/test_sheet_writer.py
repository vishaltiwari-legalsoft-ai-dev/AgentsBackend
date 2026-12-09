"""The sheet writes against a fake Sheets service that keeps a real grid —
cells, inserted columns and rows, moved and sorted rows, hidden columns,
dropdowns — and records every request. So "sorts once and never again",
"never deletes, never writes outside A:I", "set-up is idempotent" and "a
legacy sheet migrates in place with nothing lost" are asserted on the cells,
not described.

Where the fake has to behave as Sheets does, it behaves as the throwaway
sheet DID on 2026-09-29/30: ``sortRange`` leaves a hidden row where it is and
puts every text cell above every number; it refuses a range holding a
vertical merge, as ``moveDimension`` refuses a row that is part of one; a
metadata ID that exists cannot be created again, and that refusal takes the
whole batch with it; an insert past the end of the grid is refused."""

from __future__ import annotations

import copy
import json
import logging
import re
from datetime import datetime
from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError

import app  # noqa: F401 — registers the agent roots on sys.path
from inbox_triage_agent import (
    InboxOffline, dashboard, focus_tabs, sheet_layout, sheet_style, sheet_writer,
)
from inbox_triage_agent.sheet_layout import (
    AGENT_COLUMNS, CATEGORY_LABELS, COL_ACTION, COL_MESSAGE_ID, COL_STATUS, HEADERS,
    LEGACY_AGENT_COLUMNS, STATUS_OPTIONS, UPCOMING_FORMULA, UPCOMING_HEADERS, WORKTREE_HEADERS,
)
from inbox_triage_agent.sheet_writer import LayoutMismatch, SheetsUnavailable

SID = "1abcdefghijklmnopqrstuvwxyz0123456789"
CALLER = "her@legalsoft.com"
#: What the first live sheet's Upcoming!A2 had drifted to by 2026-09-19.
DRIFTED_FORMULA = (
    '=IFERROR(SORT(FILTER(Inbox!A85:J, Inbox!F85:F<>"", Inbox!I85:I<>"Done"), 6, TRUE), '
    '"No open deadlines")'
)
#: What the coordinator hand-wrote into both live sheets on 2026-09-19 as a
#: stop-gap (whole columns, legacy letters). Also not ours: rewritten.
HOTFIX_FORMULA = (
    '=IFERROR(SORT(FILTER(Inbox!A:J, ROW(Inbox!A:A)>1, Inbox!F:F<>"", Inbox!I:I<>"Done"), 6, TRUE), '
    '"No open deadlines")'
)
#: Upcoming!A2 on every sheet until 2026-12-09: Status only, so a row the
#: Closer had marked "Looks done" stayed listed as open. Rewritten.
PRE_LOOKS_DONE_FORMULA = (
    '=ARRAYFORMULA(IFERROR(SORT(FILTER(HSTACK(IF(Inbox!G:G<TEXT(TODAY(), "yyyy-mm-dd"), "Overdue", '
    '"Upcoming"), CHOOSECOLS(Inbox!A:K, 7, 6, 2, 3, 5, 1, 10, 8)), ROW(Inbox!A:A)>1, Inbox!G:G<>"", '
    'Inbox!J:J<>"Done"), 1, FALSE, 2, TRUE), "No open deadlines"))'
)
LEGACY_HEADERS = list(LEGACY_AGENT_COLUMNS) + ["Status", "Notes"]


@pytest.fixture(autouse=True)
def _no_real_sleeping(monkeypatch):
    import time

    monkeypatch.setattr(time, "sleep", lambda _s: None)


def _http_error(status: int, message: str = "") -> HttpError:
    """``message`` is Google's sentence, in the body Google sends it in."""
    body = json.dumps({"error": {"code": status, "message": message}}).encode() if message else b"body"
    return HttpError(SimpleNamespace(status=status, reason=f"status {status}"), body)


class RealDate(str):
    """A Date cell that holds a REAL date: a number to Sheets, shown however
    she has the column formatted. ``RealDate("2026-09-10 10:00")`` looks
    exactly like the agent's own text; ``shown="9/10/2026 10:00:00"`` is the
    same date displayed the way the throwaway sheet displayed it."""

    serial: float

    def __new__(cls, when: str, shown: str | None = None):
        cell = super().__new__(cls, when if shown is None else shown)
        moment = datetime.strptime(when, "%Y-%m-%d %H:%M")
        cell.serial = (moment - datetime(1899, 12, 30)).total_seconds() / 86400
        return cell

    def __deepcopy__(self, memo):
        return self

    def __copy__(self):
        return self


class LinkCell(str):
    """A link cell as Midnight stores it: the URL as TEXT, shown as the words
    "Open email" by the column's number format (``sheet_style.LINK_NUMBER_FORMAT``).
    A ``FORMATTED_VALUE`` read answers the words; ``FORMULA`` and
    ``UNFORMATTED_VALUE`` answer the URL — as on the owner's sheet, where the
    formatted chat read lost every Worktree row (2026-12-09)."""

    url: str

    def __new__(cls, url: str):
        cell = super().__new__(cls, "Open email")
        cell.url = url
        return cell

    def __deepcopy__(self, memo):
        return self

    def __copy__(self):
        return self


class _Req:
    def __init__(self, result=None, error: Exception | None = None):
        self._result, self._error = result, error

    def execute(self):
        if self._error:
            raise self._error
        return self._result


_A1 = re.compile(r"^(?:(?P<tab>[^!]+)!)?(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?$")


def _col(letters: str) -> int:
    """A → 0."""
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


class _Refused(Exception):
    """What Sheets would answer 400 to; the fake rolls the batch back. The
    text is Google's own, as the throwaway sheet answered it."""


def _a1_of(merge: dict) -> str:
    return sheet_layout.a1_range(merge)


#: What Sheets answers a write that reaches outside the tab's grid - its own
#: words, as the throwaway sheet answered them on 2026-12-08 (HTTP 400).
OUTSIDE_THE_GRID = "Invalid requests[0].updateCells: Attempting to write column: 5, beyond the last requested column of: 4"


class FakeSheets:
    """A spreadsheet as a grid per tab (row 0 is sheet row 1), with the
    Inbox tab's hidden columns and dropdown columns tracked by index — an
    inserted column shifts all three, exactly as Sheets does. ``fail`` maps
    a request name to the HttpError it answers.

    Also the look: conditional rules and banding per tab id, spreadsheet
    developer metadata, and every other formatting request recorded. A
    ``batchUpdate`` is atomic, as in Sheets: a request Sheets would refuse
    (a banding over one that exists, a rule index out of range) rolls the
    whole batch back and answers 400."""

    def __init__(self, *, tabs: dict[str, int] | None = None, title: str = "Her inbox"):
        self.title = title
        self.tabs: dict[str, int] = dict(tabs or {})
        self.grid: dict[str, list[list[str]]] = {t: [] for t in self.tabs}
        self.hidden: set[int] = set()
        self.dropdowns: dict[int, list[str]] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, Exception] = {}
        self._next_sheet_id = 100
        self.rules: dict[int, list[dict]] = {}
        self.bandings: dict[int, list[int]] = {}
        self.metadata: list[dict] = []
        self.styled: list[dict] = []  # repeatCell / widths / heights / freezes
        self._next_meta_id = 1
        #: tab id -> the 0-based row its banding begins on
        self.band_start: dict[int, int] = {}
        #: a developer-metadata key Sheets will refuse to create (a test's)
        self.refuse_metadata_key: str | None = None
        #: Inbox's merged ranges, as ``GridRange`` (0-based, end exclusive)
        self.merges: list[dict] = []
        #: 0-based Inbox rows she has hidden, and rows her filter is hiding
        self.hidden_rows: set[int] = set()
        self.filtered_rows: set[int] = set()
        #: Inbox's grid height when a test cares; ``None`` is Sheets' 1000
        self.grid_rows: int | None = None
        #: row ranges a row write gave the plain look back to
        self.plain_rows: list[dict] = []
        #: The spreadsheet's own time zone, as ``properties.timeZone``
        self.time_zone: str | None = None
        #: The spreadsheet's locale, as ``properties.locale`` (``None``: not sent)
        self.locale: str | None = None
        #: tab id -> chart ids on it; the protected range ids; tabs' indexes
        self.charts: dict[int, list[int]] = {}
        self.protected: dict[int, list[int]] = {}
        self.index: dict[int, int] = {}
        #: ``(tab, row, col)`` -> the text runs a cell carries (links)
        self.runs: dict[tuple[str, int, int], list] = {}
        #: hidden columns of tabs other than Inbox, by tab id
        self.hidden_by_tab: dict[int, set[int]] = {}
        self._next_object_id = 9_000_000
        #: tab id -> [rows, columns] for a tab created with a stated grid (the
        #: focus tabs); a write outside it is refused, as Sheets refuses it
        self.grids: dict[int, list[int]] = {}
        #: tab id -> the tab colour it was created with
        self.tab_colors: dict[int, dict] = {}
        #: tab id -> the basic filter on it (hers), as ``setBasicFilter`` set it
        self.filters: dict[int, dict] = {}
        #: (tab id, column) -> width; (tab id, row) -> height; (tab id, row,
        #: col) -> stored fill — what the restyle reads back to compare
        self.widths: dict[tuple[int, int], int] = {}
        self.heights: dict[tuple[int, int], int] = {}
        self.fills: dict[tuple[int, int, int], dict] = {}
        #: tab id -> the data validation rule set on another tab than Inbox
        self.validations: dict[int, dict] = {}

    # -- grid helpers ---------------------------------------------------- #
    def rows(self, tab: str) -> list[list[str]]:
        return self.grid.setdefault(tab, [])

    def cell(self, tab: str, row: int, col: int) -> str:
        grid = self.rows(tab)
        return grid[row][col] if row < len(grid) and col < len(grid[row]) else ""

    def put(self, tab: str, row: int, col: int, value: str) -> None:
        grid = self.rows(tab)
        while len(grid) <= row:
            grid.append([])
        while len(grid[row]) <= col:
            grid[row].append("")
        grid[row][col] = value

    def row(self, tab: str, row: int, width: int) -> list[str]:
        return [self.cell(tab, row, c) for c in range(width)]

    def title_of(self, sheet_id: int) -> str:
        return next(title for title, tab_id in self.tabs.items() if tab_id == sheet_id)

    def delete_tab(self, title: str) -> None:
        """She deleted a tab: it goes with everything on it."""
        sheet_id = self.tabs.pop(title)
        self.grid.pop(title, None)
        self.charts.pop(sheet_id, None)
        self.protected.pop(sheet_id, None)
        self.rules.pop(sheet_id, None)
        self.grids.pop(sheet_id, None)
        self.runs = {k: v for k, v in self.runs.items() if k[0] != title}

    def rename_tab(self, old: str, new: str) -> None:
        self.tabs[new] = self.tabs.pop(old)
        self.grid[new] = self.grid.pop(old, [])
        self.runs = {((new if k[0] == old else k[0]), k[1], k[2]): v for k, v in self.runs.items()}

    def _read(self, a1: str, render: str = "FORMATTED_VALUE", date_render: str = "SERIAL_NUMBER") -> dict:
        m = _A1.match(a1)
        tab = m["tab"]
        if tab and tab.startswith("'") and tab.endswith("'"):
            tab = tab[1:-1].replace("''", "'")
        c1, c2 = _col(m["c1"]), _col(m["c2"] or m["c1"])
        grid = self.rows(tab)
        r1 = int(m["r1"]) - 1 if m["r1"] else 0
        r2 = int(m["r2"]) - 1 if m["r2"] else (r1 if m["c2"] is None and m["r1"] else len(grid) - 1)

        def stored(cell):
            # What is shown is text; what is STORED is a number for a real date
            # (unless the read asks for dates as shown) and the URL for a link.
            if render != "FORMATTED_VALUE" and isinstance(cell, RealDate) and date_render != "FORMATTED_STRING":
                return cell.serial
            if render != "FORMATTED_VALUE" and isinstance(cell, LinkCell):
                return cell.url
            return str(cell)

        values = []
        for r in range(r1, r2 + 1):
            cells = [stored(self.cell(tab, r, c)) for c in range(c1, c2 + 1)]
            while cells and cells[-1] == "":
                cells.pop()
            values.append(cells)
        while values and not values[-1]:
            values.pop()
        return {"range": a1, "values": values} if values else {"range": a1}

    def _write(self, a1: str, values: list[list[str]]) -> None:
        m = _A1.match(a1)
        tab, c1, r1 = m["tab"], _col(m["c1"]), int(m["r1"]) - 1
        for dr, row in enumerate(values):
            for dc, value in enumerate(row):
                self.put(tab, r1 + dr, c1 + dc, value)

    # -- the client surface ---------------------------------------------- #
    def spreadsheets(self):
        return SimpleNamespace(get=self._get, batchUpdate=self._batch_update, values=self._values)

    def _values(self):
        return SimpleNamespace(
            get=self._values_get, batchGet=self._values_batch_get,
            batchUpdate=self._values_batch_update, update=self._values_update,
            batchGetByDataFilter=self._values_by_filter,
        )

    def _values_by_filter(self, **kw):
        def answer():
            out = []
            for f in kw["body"]["dataFilters"]:
                g = f["gridRange"]
                if g["sheetId"] not in self.tabs.values():
                    raise AssertionError("no such sheet")
                tab = self.title_of(g["sheetId"])
                values = [[self.cell(tab, r, c) for c in range(g["startColumnIndex"], g["endColumnIndex"])]
                          for r in range(g["startRowIndex"], g["endRowIndex"])]
                out.append({"valueRange": {"values": [[v for v in row if v != ""] for row in values]}})
            return {"valueRanges": out}
        return self._answer("values.batchGetByDataFilter", kw, answer)

    def _answer(self, name: str, kw: dict, result_fn):
        self.calls.append((name, kw))
        if name in self.fail:
            return _Req(error=self.fail[name])
        return _Req(result_fn())

    def inbox_grid_rows(self) -> int:
        return self.grid_rows if self.grid_rows is not None else max(1000, len(self.rows("Inbox")))

    def _get(self, **kw):
        asked_ranges = [_A1.match(a1) for a1 in kw.get("ranges") or [] if "!" in a1]

        def touches(title: str, rng: dict) -> bool:
            """As Sheets answered on 2026-12-08: a get that names ranges is
            told only of the rules and banding that intersect one of them."""
            for m in asked_ranges:
                tab = m["tab"][1:-1].replace("''", "'") if m["tab"].startswith("'") else m["tab"]
                if tab != title:
                    continue
                r1, r2 = int(m["r1"] or 1) - 1, int(m["r2"] or m["r1"] or 10 ** 6)
                c1, c2 = _col(m["c1"]), _col(m["c2"] or m["c1"]) + 1
                if rng.get("startRowIndex", 0) < r2 and rng.get("endRowIndex", 10 ** 6) > r1                         and rng.get("startColumnIndex", 0) < c2 and rng.get("endColumnIndex", 10 ** 6) > c1:
                    return True
            return False

        def sheet(title: str, sheet_id: int) -> dict:
            rules = copy.deepcopy(self.rules.get(sheet_id, []))
            bands = list(self.bandings.get(sheet_id, []))
            if kw.get("ranges"):
                rules = [r for r in rules if any(touches(title, rng) for rng in r.get("ranges") or [])]
                bands = [b for b in bands if touches(title, {"startRowIndex": self.band_start.get(sheet_id, 1)})]
            out = {
                "properties": {"title": title, "sheetId": sheet_id},
                "conditionalFormats": rules,
                "bandedRanges": [{"bandedRangeId": b} for b in bands],
            }
            if self.charts.get(sheet_id):
                out["charts"] = [{"chartId": c} for c in self.charts[sheet_id]]
            if self.protected.get(sheet_id):
                out["protectedRanges"] = [{"protectedRangeId": p} for p in self.protected[sheet_id]]
            if sheet_id in self.index:
                out["properties"]["index"] = self.index[sheet_id]
            if sheet_id in self.tab_colors and "tabColorStyle" in str(kw.get("fields") or ""):
                out["properties"]["tabColorStyle"] = copy.deepcopy(self.tab_colors[sheet_id])
            if sheet_id in self.grids:
                rows, columns = self.grids[sheet_id]
                out["properties"]["gridProperties"] = {"rowCount": rows, "columnCount": columns}
            if "rowData" in str(kw.get("fields") or ""):
                # The restyle's read: stored fills of the head cells asked
                # for, their columns' widths and their rows' heights.
                blocks = []
                for a1 in kw.get("ranges") or []:
                    m = _A1.match(a1)
                    tab = m["tab"]
                    if tab.startswith("'") and tab.endswith("'"):
                        tab = tab[1:-1].replace("''", "'")
                    if tab != title:
                        continue
                    c1, c2 = _col(m["c1"]), _col(m["c2"] or m["c1"])
                    r1, r2 = int(m["r1"]) - 1, int(m["r2"] or m["r1"]) - 1
                    blocks.append({
                        **({"startRow": r1} if r1 else {}), **({"startColumn": c1} if c1 else {}),
                        "rowData": [{"values": [
                            {"userEnteredFormat": {"backgroundColor": self.fills[(sheet_id, r, c)]}}
                            if (sheet_id, r, c) in self.fills else {}
                            for c in range(c1, c2 + 1)]} for r in range(r1, r2 + 1)],
                        "rowMetadata": [{"pixelSize": self.heights.get((sheet_id, r), 21)} for r in range(r1, r2 + 1)],
                        "columnMetadata": [{"pixelSize": self.widths.get((sheet_id, c), 100)} for c in range(c1, c2 + 1)],
                    })
                if blocks:
                    out["data"] = blocks
                return out
            if title != "Inbox":
                return out
            height = self.inbox_grid_rows()
            out["properties"]["gridProperties"] = {"rowCount": height}
            # As the throwaway sheet answered: a get that names a range is
            # told only of the merges that touch it.
            asked = [_A1.match(a1) for a1 in kw.get("ranges") or [] if "!" in a1]
            merges = [
                merge for merge in self.merges
                if not asked or any(
                    _col(m["c1"]) < merge["endColumnIndex"]
                    and _col(m["c2"] or m["c1"]) >= merge["startColumnIndex"]
                    for m in asked
                )
            ]
            if merges:
                out["merges"] = copy.deepcopy(merges)
            if kw.get("ranges"):
                out["data"] = [{"rowMetadata": [
                    {**({"hiddenByUser": True} if r in self.hidden_rows else {}),
                     **({"hiddenByFilter": True} if r in self.filtered_rows else {})}
                    for r in range(height)
                ]}]
            return out

        return self._answer("get", kw, lambda: {
            "properties": {"title": self.title, **({"timeZone": self.time_zone} if self.time_zone else {}),
                           **({"locale": self.locale} if self.locale else {})},
            "sheets": [sheet(t, i) for t, i in self.tabs.items()],
            "developerMetadata": copy.deepcopy(self.metadata),
        })

    def agent_rules(self, tab: str) -> list[dict]:
        return [r for r in self.rules.get(self.tabs[tab], []) if sheet_style.is_agent_rule(r)]

    def _batch_update(self, **kw):
        requests = kw["body"]["requests"]

        def creates(key: str) -> bool:
            return any(
                ((r.get("createDeveloperMetadata") or {}).get("developerMetadata") or {})
                .get("metadataKey") == key
                for r in requests
            )

        def moves_rows(request) -> bool:
            if "moveDimension" in request:
                return True
            if "insertDimension" in request:
                return request["insertDimension"]["range"]["dimension"] == "ROWS"
            return "updateCells" in request and request["updateCells"]["start"]["rowIndex"] > 0

        inbox_id = self.tabs.get("Inbox")

        def off_inbox(request) -> bool:
            for key in ("updateCells", "updateDimensionProperties"):
                body = request.get(key) or {}
                where = body.get("start") or body.get("range") or {}
                if body and where.get("sheetId") not in (None, inbox_id):
                    return True
            return False

        def in_plan(request) -> bool:
            """The cells and rows only today's plan writes: G3:G7 and B4:E8."""
            if "updateCells" in request:
                start = request["updateCells"]["start"]
                return (start["columnIndex"] == dashboard.PLAN_DATE[0] - 1 and 2 <= start["rowIndex"] <= 6) or (
                    start["columnIndex"] == 1 and start["rowIndex"] == dashboard.PLAN_FIRST_ROW - 1)
            rng = (request.get("updateDimensionProperties") or {}).get("range") or {}
            return rng.get("dimension") == "ROWS" and rng.get("startIndex", -1) >= dashboard.PLAN_FIRST_ROW - 1 \
                and rng.get("endIndex", 99) <= dashboard.PLAN_LAST_ROW

        focus_ids = {
            int(m["metadataValue"]) for m in self.metadata
            if m["metadataKey"].startswith((sheet_layout.FOCUS_MARKER_PREFIX, sheet_layout.WORK_MARKER_PREFIX))
            and str(m["metadataValue"]).isdigit()
        }

        def on_focus(request) -> bool:
            body = next(iter(request.values()))
            where = body.get("start") or body.get("range") or body
            return isinstance(where, dict) and where.get("sheetId") in focus_ids

        if creates(sheet_style.THEME_MARKER_KEY) and not creates(sheet_style.FORMAT_MARKER_KEY):
            name = "batchUpdate:theme"
        elif any(creates(tab.marker_key) for tab in focus_tabs.TABS):
            name = "batchUpdate:focus"
        elif any(str(((r.get("createDeveloperMetadata") or {}).get("developerMetadata") or {}).get("metadataKey", ""))
                 .startswith(sheet_layout.WORK_MARKER_PREFIX) for r in requests):
            name = "batchUpdate:work"
        elif any((r.get("updateSheetProperties") or {}).get("fields") == "title" for r in requests):
            name = "batchUpdate:rename"
        elif any("appendDimension" in r for r in requests):
            name = "batchUpdate:focus-grid"
        elif any(on_focus(r) for r in requests):
            name = "batchUpdate:views"
        elif creates(dashboard.MARKER_KEY) or creates(dashboard.FORMAT_KEY):
            name = "batchUpdate:dashboard"
        elif any("addSheet" in r for r in requests):
            name = "batchUpdate:addSheet"
        elif creates(sheet_style.FORMAT_MARKER_KEY):
            # The layout batch writes a marker too — the Worktree tab's — so
            # it is the FORMAT marker that names the formatting batch.
            name = "batchUpdate:format"
        elif any("sortRange" in r for r in requests):
            name = "batchUpdate:order"
        elif any(off_inbox(r) for r in requests):
            name = "batchUpdate:plan" if all(in_plan(r) for r in requests) else "batchUpdate:repair"
        elif any(moves_rows(r) for r in requests):
            name = "batchUpdate:rows"
        elif creates(sheet_layout.ORDER_MARKER_KEY):
            name = "batchUpdate:marker"
        else:
            name = "batchUpdate:layout"

        def refuse(why: str):
            raise _Refused(why)

        def apply_style(request) -> bool:
            if "addConditionalFormatRule" in request:
                add = request["addConditionalFormatRule"]
                sheet_id = add["rule"]["ranges"][0]["sheetId"]
                rules = self.rules.setdefault(sheet_id, [])
                if not 0 <= add["index"] <= len(rules):
                    refuse("rule index out of range")
                rules.insert(add["index"], copy.deepcopy(add["rule"]))
            elif "deleteConditionalFormatRule" in request:
                d = request["deleteConditionalFormatRule"]
                rules = self.rules.setdefault(d["sheetId"], [])
                if not 0 <= d["index"] < len(rules):
                    refuse("no rule at that index")
                rules.pop(d["index"])
            elif "addBanding" in request:
                band = request["addBanding"]["bandedRange"]
                sheet_id = band["range"]["sheetId"]
                if self.bandings.get(sheet_id):
                    refuse("banding overlaps an existing banding")
                if any(band["bandedRangeId"] in b for b in self.bandings.values()):
                    refuse("banding id exists")
                self.bandings[sheet_id] = [band["bandedRangeId"]]
                self.band_start[sheet_id] = band["range"]["startRowIndex"]
            elif "deleteBanding" in request:
                wanted = request["deleteBanding"]["bandedRangeId"]
                if not any(wanted in b for b in self.bandings.values()):
                    refuse("no such banding")
                for sheet_id, ids in self.bandings.items():
                    if wanted in ids:
                        self.band_start.pop(sheet_id, None)
                self.bandings = {k: [x for x in v if x != wanted] for k, v in self.bandings.items()}
            elif "createDeveloperMetadata" in request:
                entry = dict(request["createDeveloperMetadata"]["developerMetadata"])
                if entry["metadataKey"] == self.refuse_metadata_key:
                    refuse("metadata refused")
                if entry.get("metadataId") is None:
                    entry["metadataId"] = self._next_meta_id
                    self._next_meta_id += 1
                elif any(m["metadataId"] == entry["metadataId"] for m in self.metadata):
                    refuse(
                        f"Invalid requests[0].createDeveloperMetadata: Cannot add developer "
                        f"metadata with ID [{entry['metadataId']}] because developer metadata "
                        "with that ID already exists."
                    )
                self.metadata.append(entry)
            elif "deleteDeveloperMetadata" in request:
                wanted = request["deleteDeveloperMetadata"]["dataFilter"]["developerMetadataLookup"]["metadataId"]
                self.metadata = [m for m in self.metadata if m["metadataId"] != wanted]
            elif (request.get("updateSheetProperties") or {}).get("fields") == "tabColorStyle":
                props = request["updateSheetProperties"]["properties"]
                if props["sheetId"] not in self.tabs.values():
                    refuse(f"Invalid requests[0].updateSheetProperties: No grid with id: {props['sheetId']}")
                self.tab_colors[props["sheetId"]] = copy.deepcopy(props["tabColorStyle"])
                self.styled.append(request)
            elif "repeatCell" in request and name == "batchUpdate:rows":
                self.plain_rows.append(request["repeatCell"]["range"])
            elif "repeatCell" in request and "backgroundColor" in (
                request["repeatCell"]["cell"].get("userEnteredFormat") or {}
            ) and request["repeatCell"]["range"].get("endRowIndex") is not None \
                    and request["repeatCell"]["range"].get("endColumnIndex") is not None:
                rng = request["repeatCell"]["range"]
                fill = request["repeatCell"]["cell"]["userEnteredFormat"]["backgroundColor"]
                for r in range(rng.get("startRowIndex", 0), rng["endRowIndex"]):
                    for c in range(rng.get("startColumnIndex", 0), rng["endColumnIndex"]):
                        self.fills[(rng["sheetId"], r, c)] = fill
                self.styled.append(request)
            elif "repeatCell" in request or (
                "updateDimensionProperties" in request
                and "hiddenByUser" not in request["updateDimensionProperties"]["fields"]
            ) or ("updateSheetProperties" in request and name == "batchUpdate:format"):
                body = request.get("updateDimensionProperties") or {}
                if "pixelSize" in (body.get("properties") or {}):
                    rng = body["range"]
                    store = self.widths if rng["dimension"] == "COLUMNS" else self.heights
                    for i in range(rng["startIndex"], rng["endIndex"]):
                        store[(rng["sheetId"], i)] = body["properties"]["pixelSize"]
                self.styled.append(request)
            else:
                return False
            return True

        def apply():
            replies = []
            for request in requests:
                if (request.get("updateSheetProperties") or {}).get("fields") == "title":
                    # As Sheets: a title another tab holds (in any case) is refused.
                    props = request["updateSheetProperties"]["properties"]
                    if props["sheetId"] not in self.tabs.values():
                        refuse(f"Invalid requests[0].updateSheetProperties: No grid with id: {props['sheetId']}")
                    old = self.title_of(props["sheetId"])
                    if any(t.lower() == props["title"].lower() and t != old for t in self.tabs):
                        refuse(f'A sheet with the name "{props["title"]}" already exists. Please enter another name.')
                    self.rename_tab(old, props["title"])
                    replies.append({})
                    continue
                if apply_style(request):
                    replies.append({})
                    continue
                if "addSheet" in request:
                    props = request["addSheet"]["properties"]
                    title = props["title"]
                    # Case-insensitive, as Sheets is: on the throwaway sheet
                    # (2026-12-02) addSheet "dashboard" and "DASHBOARD" were
                    # both refused while a tab "Dashboard" existed.
                    if title.lower() in {t.lower() for t in self.tabs}:
                        refuse(f'A sheet with the name "{title}" already exists. Please enter another name.')
                    if props.get("sheetId") is not None:
                        if props["sheetId"] in self.tabs.values():
                            refuse(f"Invalid requests[0].addSheet: Sheet with id {props['sheetId']} already exists.")
                        new_id = int(props["sheetId"])
                    else:
                        self._next_sheet_id += 1
                        new_id = self._next_sheet_id
                    self.tabs[title] = new_id
                    if "index" in props:
                        self.index[new_id] = props["index"]
                    grid = props.get("gridProperties") or {}
                    if grid.get("rowCount") and grid.get("columnCount"):
                        self.grids[new_id] = [grid["rowCount"], grid["columnCount"]]
                    if props.get("tabColorStyle"):
                        self.tab_colors[new_id] = props["tabColorStyle"]
                    self.rows(title)
                    replies.append({"addSheet": {"properties": {"title": title, "sheetId": new_id}}})
                    continue
                if "addChart" in request:
                    chart = request["addChart"]["chart"]
                    on = chart["position"]["overlayPosition"]["anchorCell"]["sheetId"]
                    if on not in self.tabs.values():
                        refuse(f"No grid with id: {on}")
                    chart_id = chart.get("chartId")
                    if chart_id is None:
                        self._next_object_id += 1
                        chart_id = self._next_object_id
                    elif any(chart_id in ids for ids in self.charts.values()):
                        refuse(f"Invalid requests[0].addChart: Chart ID {chart_id} already exists.")
                    self.charts.setdefault(on, []).append(chart_id)
                    replies.append({})
                    continue
                if "addProtectedRange" in request:
                    protected = request["addProtectedRange"]["protectedRange"]
                    on = protected["range"]["sheetId"]
                    pid = protected.get("protectedRangeId")
                    if pid is None:
                        self._next_object_id += 1
                        pid = self._next_object_id
                    elif any(pid in ids for ids in self.protected.values()):
                        refuse(f"Invalid requests[0].addProtectedRange: Protected range ID {pid} already exists.")
                    self.protected.setdefault(on, []).append(pid)
                    replies.append({})
                    continue
                if "deleteSheet" in request:
                    gone = request["deleteSheet"]["sheetId"]
                    if gone not in self.tabs.values():
                        refuse(f"No grid with id: {gone}")
                    self.delete_tab(self.title_of(gone))
                    replies.append({})
                    continue
                if "updateSheetProperties" in request and "title" in request["updateSheetProperties"]["fields"]:
                    props = request["updateSheetProperties"]["properties"]
                    if props["title"].lower() in {t.lower() for t in self.tabs}:
                        refuse(f'A sheet with the name "{props["title"]}" already exists.')
                    self.rename_tab(self.title_of(props["sheetId"]), props["title"])
                    replies.append({})
                    continue
                if "updateChartSpec" in request:
                    if not any(request["updateChartSpec"]["chartId"] in ids for ids in self.charts.values()):
                        refuse("No chart with that id")
                    replies.append({})
                    continue
                if "setDataValidation" in request and request["setDataValidation"]["range"]["sheetId"] != inbox_id:
                    self.validations[request["setDataValidation"]["range"]["sheetId"]] = request["setDataValidation"]["rule"]
                    replies.append({})
                    continue
                if "setBasicFilter" in request:
                    wanted = request["setBasicFilter"]["filter"]
                    self.filters[wanted["range"]["sheetId"]] = copy.deepcopy(wanted)
                    replies.append({})
                    continue
                if "clearBasicFilter" in request:
                    # As the throwaway sheet answered on 2026-12-08: taken on a
                    # tab with no filter, and nothing happens; refused for a
                    # sheet id that does not exist.
                    cleared = request["clearBasicFilter"]["sheetId"]
                    if cleared not in self.tabs.values():
                        refuse(f"Invalid requests[0].clearBasicFilter: No grid with id: {cleared}")
                    self.filters.pop(cleared, None)
                    replies.append({})
                    continue
                if "appendDimension" in request:
                    grow = request["appendDimension"]
                    if grow["sheetId"] not in self.grids:
                        refuse(f"Invalid requests[0].appendDimension: No grid with id: {grow['sheetId']}")
                    self.grids[grow["sheetId"]][0 if grow["dimension"] == "ROWS" else 1] += grow["length"]
                    replies.append({})
                    continue
                if "insertDimension" in request and (
                    request["insertDimension"]["range"]["dimension"] == "ROWS"
                ):
                    rng = request["insertDimension"]["range"]
                    at, n = rng["startIndex"], rng["endIndex"] - rng["startIndex"]
                    height = self.inbox_grid_rows()
                    if at > height:
                        refuse(f"Invalid requests[0].insertDimension: range.startIndex is larger "
                               f"than current grid size ({height})")
                    if at == height and not request["insertDimension"].get("inheritFromBefore"):
                        refuse(f"Invalid requests[0].insertDimension: range.startIndex must be "
                               f"less than the grid size ({height}) if inheritFromBefore is false.")
                    grid = self.rows("Inbox")
                    while len(grid) < at:
                        grid.append([])
                    grid[at:at] = [[] for _ in range(n)]
                    if self.grid_rows is not None:
                        self.grid_rows += n
                    # A merge the insert falls INSIDE grows; one at or below
                    # it moves down whole. Hidden rows move with their rows.
                    for merge in self.merges:
                        if merge["startRowIndex"] >= at:
                            merge["startRowIndex"] += n
                            merge["endRowIndex"] += n
                        elif merge["endRowIndex"] > at:
                            merge["endRowIndex"] += n
                    self.hidden_rows = {r + n if r >= at else r for r in self.hidden_rows}
                    self.filtered_rows = {r + n if r >= at else r for r in self.filtered_rows}
                    # As the throwaway sheet did it: a range that BEGINS at
                    # (or below) the insert is pushed down; one the insert
                    # falls inside of simply grows.
                    start = self.band_start.get(rng["sheetId"])
                    if start is not None and at <= start:
                        self.band_start[rng["sheetId"]] = start + n
                elif "insertDimension" in request:
                    rng = request["insertDimension"]["range"]
                    at, n = rng["startIndex"], rng["endIndex"] - rng["startIndex"]
                    for row in self.rows("Inbox"):
                        if len(row) > at:
                            row[at:at] = [""] * n
                    self.hidden = {c + n if c >= at else c for c in self.hidden}
                    self.dropdowns = {c + n if c >= at else c: v for c, v in self.dropdowns.items()}
                elif "moveDimension" in request:
                    source = request["moveDimension"]["source"]
                    a, b = source["startIndex"], source["endIndex"]
                    to = request["moveDimension"]["destinationIndex"]
                    for merge in self.merges:
                        tall = merge["endRowIndex"] - merge["startRowIndex"] > 1
                        if tall and merge["startRowIndex"] < b and merge["endRowIndex"] > a:
                            refuse("Invalid requests[0].moveDimension: Sorry, it is not possible "
                                   "to move a row to a position that crosses a merged cell. "
                                   "Please unmerge and try again.")
                    grid = self.rows("Inbox")
                    while len(grid) < max(b, to):
                        grid.append([])
                    moved = grid[a:b]
                    del grid[a:b]
                    to = to - (b - a) if to > a else to  # named before the rows left
                    grid[to:to] = moved
                elif "sortRange" in request:
                    sort = request["sortRange"]
                    assert "startColumnIndex" not in sort["range"], "whole rows or nothing"
                    first = sort["range"].get("startRowIndex", 0)
                    if first >= self.inbox_grid_rows():
                        refuse(f"Invalid requests[0].sortRange: range.startRowIndex is larger "
                               f"than current grid size ({self.inbox_grid_rows()})")
                    for merge in self.merges:
                        if merge["endRowIndex"] - merge["startRowIndex"] > 1 and (
                            merge["endRowIndex"] > first
                        ):
                            refuse("Invalid requests[0].sortRange: You can't sort a range "
                                   "containing vertical merges. There is a vertical merge at "
                                   + _a1_of(merge))
                    grid = self.rows("Inbox")
                    # A row that is not shown — hidden by her, or by her
                    # filter — stays where it is; the rest are sorted into
                    # the places that are left.
                    unseen = self.hidden_rows | self.filtered_rows
                    places = [i for i in range(first, len(grid)) if i not in unseen]
                    body = [grid[i] for i in places]

                    def at_col(row, col):
                        return row[col] if col < len(row) else ""

                    # Least significant key first; a stable sort keeps the
                    # rest. Descending, every text cell is above every
                    # number (a real date is a number); ascending, below.
                    # Blank cells sort last in either direction.
                    for spec in reversed(sort["sortSpecs"]):
                        col = spec["dimensionIndex"]
                        down = spec["sortOrder"] == "DESCENDING"
                        numbers = [r for r in body if isinstance(at_col(r, col), RealDate)]
                        text = [r for r in body if at_col(r, col) != ""
                                and not isinstance(at_col(r, col), RealDate)]
                        blank = [r for r in body if at_col(r, col) == ""]
                        numbers.sort(key=lambda r: at_col(r, col).serial, reverse=down)
                        text.sort(key=lambda r: at_col(r, col), reverse=down)
                        body = (text + numbers if down else numbers + text) + blank
                    for i, row in zip(places, body):
                        grid[i] = row
                elif "updateCells" in request:
                    start = request["updateCells"]["start"]
                    on = start.get("sheetId", inbox_id)
                    if on not in self.tabs.values():
                        refuse(f"Invalid requests[0].updateCells: No grid with id: {on}")
                    tab = self.title_of(on)
                    fields = request["updateCells"].get("fields") or ""
                    if on in self.grids:
                        rows = request["updateCells"]["rows"]
                        last_row = start["rowIndex"] + len(rows)
                        last_col = start["columnIndex"] + max((len(r["values"]) for r in rows), default=0)
                        if last_row > self.grids[on][0] or last_col > self.grids[on][1]:
                            refuse(OUTSIDE_THE_GRID)
                    for dr, row in enumerate(request["updateCells"]["rows"]):
                        for dc, value in enumerate(row["values"]):
                            entered = value.get("userEnteredValue") or {}
                            if tab == "Inbox":
                                assert set(entered) <= {"stringValue"}, "text only, never a formula"
                            assert len(entered) <= 1
                            stored = next(iter(entered.values()), "")
                            at = (tab, start["rowIndex"] + dr, start["columnIndex"] + dc)
                            self.put(*at, stored)
                            if "textFormatRuns" in fields:
                                if value.get("textFormatRuns"):
                                    self.runs[at] = copy.deepcopy(value["textFormatRuns"])
                                else:
                                    self.runs.pop(at, None)
                elif "updateDimensionProperties" in request:
                    rng = request["updateDimensionProperties"]["range"]
                    if rng["sheetId"] == inbox_id:
                        self.hidden.update(range(rng["startIndex"], rng["endIndex"]))
                    else:
                        self.hidden_by_tab.setdefault(rng["sheetId"], set()).update(
                            range(rng["startIndex"], rng["endIndex"]))
                elif "setDataValidation" in request:
                    rng = request["setDataValidation"]["range"]
                    values = request["setDataValidation"]["rule"]["condition"]["values"]
                    self.dropdowns[rng["startColumnIndex"]] = [v["userEnteredValue"] for v in values]
                replies.append({})
            return {"replies": replies}

        self.calls.append((name, kw))
        if name in self.fail:
            return _Req(error=self.fail[name])
        snapshot = copy.deepcopy((self.grid, self.tabs, self.hidden, self.dropdowns, self.rules,
                                  self.bandings, self.metadata, self.styled, self.band_start,
                                  self.merges, self.hidden_rows, self.filtered_rows,
                                  self.grid_rows, self.plain_rows, self.charts, self.protected,
                                  self.index, self.runs, self.hidden_by_tab, self.grids,
                                  self.tab_colors, self.filters, self.widths, self.heights, self.fills,
                                  self.validations))
        try:
            return _Req(apply())
        except _Refused as refused:
            (self.grid, self.tabs, self.hidden, self.dropdowns, self.rules,
             self.bandings, self.metadata, self.styled, self.band_start,
             self.merges, self.hidden_rows, self.filtered_rows,
             self.grid_rows, self.plain_rows, self.charts, self.protected,
             self.index, self.runs, self.hidden_by_tab, self.grids, self.tab_colors,
             self.filters, self.widths, self.heights, self.fills, self.validations) = snapshot
            return _Req(error=_http_error(400, str(refused)))

    def _values_get(self, **kw):
        render = kw.get("valueRenderOption", "FORMATTED_VALUE")
        return self._answer("values.get", kw, lambda: self._read(kw["range"], render))

    def _values_batch_get(self, **kw):
        render = kw.get("valueRenderOption", "FORMATTED_VALUE")
        # Only when asked for: a test may stand in its own two-argument ``_read``.
        dates = {"date_render": kw["dateTimeRenderOption"]} if "dateTimeRenderOption" in kw else {}
        return self._answer("values.batchGet", kw, lambda: {
            "valueRanges": [self._read(a1, render, **dates) for a1 in kw["ranges"]],
        })

    def _values_batch_update(self, **kw):
        def apply():
            for item in kw["body"]["data"]:
                self._write(item["range"], item["values"])
            return {}

        return self._answer("values.batchUpdate", kw, apply)

    def _values_update(self, **kw):
        def apply():
            self._write(kw["range"], kw["body"]["values"])
            return {}

        return self._answer("values.update", kw, apply)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def legacy_sheet(n_rows: int = 83) -> FakeSheets:
    """The first live sheet as it stood on 2026-09-19: the first release's
    header, ``n_rows`` rows (a few with a deadline, some with her Status and
    Notes), Message ID hidden in H, her dropdown on I, and Upcoming's view
    drifted to row 85."""
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.grid["Inbox"] = [list(LEGACY_HEADERS)]
    for i in range(n_rows):
        sheets.grid["Inbox"].append([
            f"2026-09-{1 + i % 18:02d} 10:00", f"sender{i}@x.com", f"Subject {i}", "other",
            f"Summary {i}.", "2026-09-23" if i % 20 == 0 else "",
            f"https://mail.google.com/mail/u/0/#inbox/m{i}", f"m{i}",
            "Done" if i % 7 == 0 else "", f"her note {i}" if i % 5 == 0 else "",
        ])
    sheets.hidden = {7}
    sheets.dropdowns = {8: list(STATUS_OPTIONS)}
    sheets.grid["Upcoming"] = [list(LEGACY_HEADERS), [DRIFTED_FORMULA]]
    return sheets


def current_sheet() -> FakeSheets:
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheet_writer.setup(SID, svc=sheets)
    sheets.calls.clear()
    return sheets


def forget_the_look(sheets: FakeSheets, *, version: str | None = None) -> None:
    """Drop the FORMAT marker (or age it), and only it. The Worktree marker
    is a different key recording a different fact — wiping it would say the
    Worktree tab is hers, which is a different test."""
    kept = []
    for entry in sheets.metadata:
        if entry["metadataKey"] != sheet_style.FORMAT_MARKER_KEY:
            kept.append(entry)
        elif version is not None:
            kept.append({**entry, "metadataValue": version})
    sheets.metadata = kept


def format_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == sheet_style.FORMAT_MARKER_KEY]


class FakeDrive:
    """``files().get`` answering owners and permissions. ``meta`` is what
    Drive returns; ``error`` makes it refuse instead."""

    def __init__(self, meta: dict | None = None, error: Exception | None = None):
        self.meta = meta if meta is not None else {
            "owners": [{"emailAddress": CALLER}],
            "permissions": [{"type": "user", "role": "owner", "emailAddress": CALLER}],
        }
        self.error = error
        self.calls: list[dict] = []

    def files(self):
        return SimpleNamespace(get=self._get)

    def _get(self, **kw):
        self.calls.append(kw)
        return _Req(error=self.error) if self.error else _Req(self.meta)


def _check(sheets, drive=None, email=CALLER):
    return sheet_writer.check(SID, caller_email=email, svc=sheets, drive=drive or FakeDrive())


def _layout_requests(sheets) -> list[dict]:
    return next(c[1] for c in sheets.calls if c[0] == "batchUpdate:layout")["body"]["requests"]


# --------------------------------------------------------------------------- #
# check
# --------------------------------------------------------------------------- #

def test_check_maps_404_and_403_on_the_read_to_the_panels_words():
    sheets = FakeSheets()
    sheets.fail["get"] = _http_error(404)
    assert _check(sheets) == sheet_writer.SheetCheck("not_found", "")
    sheets.fail["get"] = _http_error(403)
    assert _check(sheets) == sheet_writer.SheetCheck("not_shared", "")


def test_check_maps_a_refused_write_to_not_editable_and_hides_the_title():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.fail["batchUpdate:layout"] = _http_error(403)
    assert _check(sheets) == sheet_writer.SheetCheck("not_editable", "")


def test_check_ok_also_sets_the_sheet_up():
    sheets = FakeSheets()
    assert _check(sheets) == sheet_writer.SheetCheck("ok", "Her inbox")
    assert set(sheets.tabs) == {"Inbox", "Upcoming", "Worktree", dashboard.DASHBOARD_TAB}
    assert sheets.row("Inbox", 0, len(HEADERS)) == list(HEADERS)
    assert sheets.row("Upcoming", 0, len(UPCOMING_HEADERS)) == list(UPCOMING_HEADERS)
    assert sheets.row("Worktree", 0, len(WORKTREE_HEADERS)) == list(WORKTREE_HEADERS)
    assert sheets.cell("Upcoming", 1, 0) == UPCOMING_FORMULA


def test_any_other_refusal_is_unavailable_with_the_status_not_a_raw_error():
    sheets = FakeSheets()
    sheets.fail["get"] = _http_error(400)
    with pytest.raises(SheetsUnavailable, match="HTTP 400"):
        _check(sheets)
    sheets = FakeSheets()
    sheets.fail["get"] = _http_error(503)
    with pytest.raises(SheetsUnavailable, match="after 3 attempts"):
        _check(sheets)


# --------------------------------------------------------------------------- #
# setup
# --------------------------------------------------------------------------- #

def test_setup_on_a_fresh_sheet_creates_tabs_headers_layout_and_the_formula():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets)
    assert sheets.names() == [
        "get", "batchUpdate:addSheet", "values.batchGet", "batchUpdate:layout",
        "values.batchUpdate", "values.update", "get", "batchUpdate:format",
        "get", "batchUpdate:dashboard",
    ], "the look is its own batch after the headers it styles exist; the Dashboard is made last, whole"
    read = next(c[1] for c in sheets.calls if c[0] == "values.batchGet")
    assert read["valueRenderOption"] == "FORMULA", "A2 must be compared as a formula"
    requests = _layout_requests(sheets)
    assert [name for r in requests for name in r] == [
        "updateSheetProperties", "updateDimensionProperties", "setDataValidation",
        "createDeveloperMetadata",
    ], "the new Worktree tab is claimed in the same batch that proves we can write"
    claim = requests[-1]["createDeveloperMetadata"]["developerMetadata"]
    assert claim["metadataKey"] == sheet_layout.WORKTREE_MARKER_KEY
    assert claim["metadataValue"] == str(sheets.tabs["Worktree"])
    assert requests[0]["updateSheetProperties"]["properties"]["gridProperties"] == {"frozenRowCount": 1}
    hidden = requests[1]["updateDimensionProperties"]["range"]
    assert (hidden["startIndex"], hidden["endIndex"]) == (COL_MESSAGE_ID - 1, COL_MESSAGE_ID) == (8, 9)  # I
    validation = requests[2]["setDataValidation"]
    assert (validation["range"]["startColumnIndex"], validation["range"]["endColumnIndex"]) == (9, 10)  # J
    assert [v["userEnteredValue"] for v in validation["rule"]["condition"]["values"]] == list(STATUS_OPTIONS)
    formula = next(c[1] for c in sheets.calls if c[0] == "values.update")
    assert formula["valueInputOption"] == "USER_ENTERED" and formula["range"] == "Upcoming!A2"
    assert sheets.row("Inbox", 0, 11) == list(HEADERS)
    assert sheets.hidden == {8} and set(sheets.dropdowns) == {9}


def test_setup_twice_changes_nothing_the_second_time():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets)
    before = {tab: [list(r) for r in rows] for tab, rows in sheets.grid.items()}
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    # No tab creation, no header write, no formula write: the layout write is
    # the one repeated write, and it is the write that proves editability.
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"]
    assert [name for r in _layout_requests(sheets) for name in r] == [
        "updateSheetProperties", "updateDimensionProperties", "setDataValidation",
    ], "no column is inserted into a current sheet"
    assert sheets.grid == before


def test_setup_repairs_a_current_sheets_edited_header_cells_and_leaves_hers_alone():
    sheets = current_sheet()
    sheets.grid["Inbox"][0] = ["Date", "Sender", "Subject", "Category", "Summary", "Action",
                               "Deadline", "Link", "Msg", "State", "My notes"]
    sheet_writer.setup(SID, svc=sheets)
    write = next(c[1] for c in sheets.calls if c[0] == "values.batchUpdate")
    assert [d["range"] for d in write["body"]["data"]] == ["Inbox!A1:I1"]
    assert write["body"]["valueInputOption"] == "RAW"
    assert sheets.row("Inbox", 0, 11) == list(AGENT_COLUMNS) + ["State", "My notes"]
    assert "insertDimension" not in str(sheets.calls)


@pytest.mark.parametrize("stored", [DRIFTED_FORMULA, HOTFIX_FORMULA, PRE_LOOKS_DONE_FORMULA, "", "=1+1"])
def test_any_upcoming_formula_but_the_current_one_is_rewritten(stored):
    sheets = current_sheet()
    sheets.put("Upcoming", 1, 0, stored)
    sheet_writer.setup(SID, svc=sheets)
    assert sheets.cell("Upcoming", 1, 0) == UPCOMING_FORMULA
    assert "values.update" in sheets.names()


def test_a_current_upcoming_formula_is_left_alone():
    sheets = current_sheet()

    # Sheets may hand a stored formula back re-spaced; that is not drift.
    sheets.calls.clear()
    sheets.put("Upcoming", 1, 0, UPCOMING_FORMULA.replace(", ", ","))
    sheet_writer.setup(SID, svc=sheets)
    assert "values.update" not in sheets.names()


def test_the_upcoming_view_references_no_numbered_inbox_row():
    """The drift fix, pinned where it matters: nothing in the view names an
    Inbox row, so inserting rows cannot move it."""
    assert not re.search(r"Inbox![A-Z]+\d", UPCOMING_FORMULA)
    assert "ROW(Inbox!A:A)>1" in UPCOMING_FORMULA


# --------------------------------------------------------------------------- #
# Migration of the first release's layout — in place, nothing lost
# --------------------------------------------------------------------------- #

def test_a_legacy_sheet_is_migrated_in_place_with_every_cell_kept():
    sheets = legacy_sheet()
    sheets.put("Upcoming", 1, 0, HOTFIX_FORMULA)  # the live sheets as they stand now
    before = [list(r) for r in sheets.grid["Inbox"]]
    assert _check(sheets).status == "ok"

    requests = _layout_requests(sheets)
    kinds = [name for r in requests for name in r]
    assert kinds[:2] == ["insertDimension", "updateCells"], "migration first, then the layout"
    insert = requests[0]["insertDimension"]["range"]
    assert (insert["dimension"], insert["startIndex"], insert["endIndex"]) == ("COLUMNS", 5, 6)
    batches = [c[0] for c in sheets.calls if c[0].startswith("batchUpdate")]
    assert batches == [
        "batchUpdate:addSheet", "batchUpdate:layout", "batchUpdate:format", "batchUpdate:dashboard",
    ], "the migration is one atomic batch; the look follows it, separately; then the Dashboard"
    assert sheets.metadata and len(sheets.agent_rules("Inbox")) == len(sheet_style.inbox_rules(1))

    grid = sheets.grid["Inbox"]
    assert len(grid) == len(before) == 84, "no row added or lost"
    assert sheets.row("Inbox", 0, 11) == list(HEADERS)
    for r in range(1, 84):
        old = before[r] + [""] * (10 - len(before[r]))
        new = sheets.row("Inbox", r, 11)
        assert new[:5] == old[:5]          # Date .. Summary
        assert new[5] == ""                 # Action, empty until re-triaged
        assert new[6:9] == old[5:8]         # Deadline, Link, Message ID
        assert new[9:11] == old[8:10]       # her Status and Notes, intact
    assert sheets.hidden == {COL_MESSAGE_ID - 1}, "the hidden column moved with the id; nothing else hidden"
    assert set(sheets.dropdowns) == {COL_STATUS - 1}, "her dropdown moved with Status"

    width = max(len(LEGACY_HEADERS), len(UPCOMING_HEADERS))
    upcoming = sheets.row("Upcoming", 0, width)
    assert upcoming == list(UPCOMING_HEADERS) + [""] * (width - len(UPCOMING_HEADERS)),         "the old header's extra cells are blanked"
    assert sheets.cell("Upcoming", 1, 0) == UPCOMING_FORMULA


def test_after_migration_the_id_map_and_the_action_backlog_read_the_moved_columns():
    sheets = legacy_sheet()
    _check(sheets)
    ids = sheet_writer.id_rows(SID, svc=sheets)
    assert ids == {f"m{i}": i + 2 for i in range(83)}
    assert sheet_writer.blank_action_ids(SID, svc=sheets) == [f"m{i}" for i in range(83)]


def test_a_legacy_header_she_renamed_is_still_migrated_not_written_over():
    sheets = legacy_sheet(3)
    sheets.grid["Inbox"][0] = ["Date", "Sender", "Subject", "Category", "Summary",
                               "Deadline", "Link", "Msg", "State", "My notes"]
    _check(sheets)
    assert sheets.row("Inbox", 0, 11) == list(AGENT_COLUMNS) + ["State", "My notes"]
    assert sheets.row("Inbox", 1, 11)[6:9] == ["2026-09-23", "https://mail.google.com/mail/u/0/#inbox/m0", "m0"]


def test_migration_runs_once():
    sheets = legacy_sheet(5)
    _check(sheets)
    sheets.calls.clear()
    _check(sheets)
    assert "insertDimension" not in str(sheets.calls)
    assert sheets.row("Inbox", 0, 11) == list(HEADERS)


# --------------------------------------------------------------------------- #
# rows
# --------------------------------------------------------------------------- #

def test_id_rows_skips_the_header_and_blanks_and_keeps_the_first_occurrence():
    sheets = current_sheet()
    for r, mid in enumerate(["m1", "", "", "m2", "m1"], start=1):
        if mid:
            sheets.put("Inbox", r, COL_MESSAGE_ID - 1, mid)
    sheets.put("Inbox", 2, 0, "her own row, no id")
    assert sheet_writer.id_rows(SID, svc=sheets) == {"m1": 2, "m2": 5}
    _, kw = sheets.calls[-1]
    assert kw["ranges"] == ["Inbox!A1:Z1", "Inbox!I:I"]


def test_id_rows_refuses_a_sheet_not_in_the_current_layout_and_writes_nothing():
    sheets = legacy_sheet(3)
    with pytest.raises(LayoutMismatch):
        sheet_writer.id_rows(SID, svc=sheets)
    assert sheets.names() == ["values.batchGet"]
    assert isinstance(LayoutMismatch("x"), SheetsUnavailable), "the fire's handler catches it"


def test_blank_action_ids_skips_filled_actions_needs_review_and_rows_without_a_category():
    sheets = current_sheet()
    rows = [
        ("a", "Other", ""),                                     # legacy row → wanted
        ("b", "Action required", "Reply to Priya."),            # already has an action
        ("c", CATEGORY_LABELS["needs_review"], ""),             # the retry path's
        ("d", "needs_review", ""),                              # the old marker, also the retry path's
        ("e", "", ""),                                          # no category: not an agent row
        ("f", "role_to_fill", ""),                              # legacy category → wanted
    ]
    for r, (mid, category, action) in enumerate(rows, start=1):
        sheets.put("Inbox", r, COL_MESSAGE_ID - 1, mid)
        sheets.put("Inbox", r, 3, category)
        sheets.put("Inbox", r, COL_ACTION - 1, action)
    assert sheet_writer.blank_action_ids(SID, svc=sheets) == ["a", "f"]


def test_the_writer_refuses_to_build_offline_and_reports_no_identity():
    with pytest.raises(InboxOffline):
        sheet_writer.service()
    assert sheet_writer.service_account_email() == ""


# --------------------------------------------------------------------------- #
# Pinned 2026-09-18 (tester pass)
# --------------------------------------------------------------------------- #

def test_check_maps_a_refused_tab_creation_to_not_editable():
    sheets = FakeSheets()  # no tabs yet, so the first write is the addSheet
    sheets.fail["batchUpdate:addSheet"] = _http_error(403)
    assert _check(sheets) == sheet_writer.SheetCheck("not_editable", "")
    assert "batchUpdate:layout" not in sheets.names()


def test_a_non_403_refusal_during_set_up_is_unavailable_with_the_status():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.fail["values.batchGet"] = _http_error(404)
    with pytest.raises(SheetsUnavailable, match="HTTP 404"):
        _check(sheets)


def test_check_on_an_already_set_up_sheet_writes_nothing_but_the_layout_and_the_header_repair():
    sheets = current_sheet()
    assert _check(sheets).status == "ok"
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"]

    sheets.calls.clear()
    sheets.grid["Inbox"][0] = ["Date", "From", "Subject", "Category", "Summary", "Action",
                               "Deadline", "Link", "Msg", "State", "My notes"]
    assert _check(sheets).status == "ok"
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout", "values.batchUpdate"]
    write = sheets.calls[-1][1]["body"]["data"]
    assert [d["range"] for d in write] == ["Inbox!A1:I1"], "her J and K headers are never written"
    assert sheets.row("Inbox", 0, 11)[9:] == ["State", "My notes"]


def test_the_check_reports_every_tab_title_from_the_read_it_already_makes():
    """S5's ``used_in_sheet`` rule reads the titles the hourly check records.
    They come from the metadata read set-up makes anyway: no call is added,
    and an answer that is not ``ok`` reports none."""
    sheets = current_sheet()
    sheets.tabs["Clients"] = 77
    sheets.grid["Clients"] = []
    result = _check(sheets)
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"], "not one call more"
    assert dict(result.tab_titles) == sheets.tabs and ("Clients", 77) in result.tab_titles
    assert result == sheet_writer.SheetCheck("ok", "Her inbox"), "a report on the pass, not part of the answer"

    fresh = FakeSheets()
    made = _check(fresh)
    assert {"Inbox", "Upcoming", "Worktree"} <= {title for title, _ in made.tab_titles}, "tabs set-up made count too"
    refused = FakeSheets()
    refused.fail["get"] = _http_error(403)
    assert _check(refused).tab_titles == ()


def test_a_refused_row_call_is_sheets_unavailable_not_a_raw_http_error():
    """The fire catches ``SheetsUnavailable`` and records it on ``last_poll``;
    it does not catch ``HttpError``. She un-shares the sheet, or renames the
    Inbox tab, between two hourly checks: the next fire's id read is refused,
    and that refusal has to reach the panel as a sentence -- not escape the
    fire as a raw client error that leaves ``last_poll`` saying all is well."""
    escaped = []
    for call, run in (
        ("values.batchGet", lambda s: sheet_writer.id_rows(SID, svc=s)),
        ("values.batchGet", lambda s: sheet_writer.blank_action_ids(SID, svc=s)),
        ("get", lambda s: sheet_writer.write_rows(SID, [["x"] * 9], svc=s)),
        ("values.batchGet", lambda s: sheet_writer.write_rows(SID, [["x"] * 9], svc=s)),
        ("batchUpdate:rows", lambda s: sheet_writer.write_rows(SID, [["x"] * 9], svc=s)),
        ("batchUpdate:order", lambda s: sheet_writer.setup(SID, svc=s, reorder=True)),
    ):
        sheets = current_sheet()
        sheets.fail[call] = _http_error(403)
        try:
            run(sheets)
        except SheetsUnavailable:
            continue
        except HttpError:
            escaped.append(call)
    assert escaped == [], f"a 403 escaped as a raw HttpError from: {escaped}"


# --------------------------------------------------------------------------- #
# Pinned 2026-09-18 (review fixes): the sheet must be the caller's, proved by
# Drive before the first write; refusals never carry the sheet's id.
# --------------------------------------------------------------------------- #

def test_a_sheet_drive_does_not_show_as_the_callers_is_not_yours_with_zero_writes_and_no_title():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    drive = FakeDrive({
        "owners": [{"emailAddress": "someone.else@legalsoft.com"}],
        "permissions": [
            {"type": "user", "role": "owner", "emailAddress": "someone.else@legalsoft.com"},
            {"type": "user", "role": "reader", "emailAddress": CALLER},
            {"type": "anyone", "role": "writer"},
            {"type": "domain", "role": "writer", "domain": "legalsoft.com"},
        ],
    })
    assert _check(sheets, drive) == sheet_writer.SheetCheck("not_yours", "")
    assert sheets.names() == ["get"], "the metadata read only — nothing written"
    assert drive.calls == [{
        "fileId": SID,
        "fields": "owners(emailAddress),permissions(emailAddress,role,type)",
        "supportsAllDrives": True,
    }]


def test_a_legacy_sheet_that_is_not_the_callers_is_not_migrated():
    sheets = legacy_sheet(3)
    before = [list(r) for r in sheets.grid["Inbox"]]
    drive = FakeDrive({"owners": [{"emailAddress": "someone.else@legalsoft.com"}], "permissions": []})
    assert _check(sheets, drive).status == "not_yours"
    assert sheets.grid["Inbox"] == before and sheets.names() == ["get"]


@pytest.mark.parametrize("meta", [
    {"owners": [{"emailAddress": "Her@LegalSoft.com"}], "permissions": []},
    {"owners": [], "permissions": [{"type": "user", "role": "writer", "emailAddress": "HER@legalsoft.com"}]},
    {"owners": [], "permissions": [{"type": "user", "role": "owner", "emailAddress": CALLER}]},
])
def test_an_owner_or_user_editor_matched_case_insensitively_is_ok(meta):
    sheets = FakeSheets()
    assert _check(sheets, FakeDrive(meta)) == sheet_writer.SheetCheck("ok", "Her inbox")


@pytest.mark.parametrize("meta", [
    {"owners": [{"emailAddress": CALLER}]},                   # no permission list at all
    {"owners": [{"emailAddress": CALLER}], "permissions": None},
    {},
])
def test_an_unreadable_permission_list_fails_closed(meta):
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    assert _check(sheets, FakeDrive(meta)).status == "not_yours"
    assert sheets.names() == ["get"]


def test_no_caller_address_is_not_yours_without_asking_drive():
    sheets = FakeSheets()
    drive = FakeDrive()
    assert _check(sheets, drive, email="").status == "not_yours"
    assert drive.calls == [] and sheets.names() == ["get"]


def test_drive_404_is_not_yours_and_drive_403_is_a_loud_failure_both_with_zero_writes():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    assert _check(sheets, FakeDrive(error=_http_error(404))).status == "not_yours"
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    with pytest.raises(SheetsUnavailable, match="Drive permission lookup was refused: HTTP 403"):
        _check(sheets, FakeDrive(error=_http_error(403)))
    assert sheets.names() == ["get"]


def test_not_found_and_not_shared_do_not_reach_drive():
    for status, word in ((404, "not_found"), (403, "not_shared")):
        sheets = FakeSheets()
        sheets.fail["get"] = _http_error(status)
        drive = FakeDrive()
        assert _check(sheets, drive).status == word and drive.calls == []


def test_refusals_and_exhausted_retries_never_carry_the_spreadsheet_id():
    uri = f"https://sheets.googleapis.com/v4/spreadsheets/{SID}/values:batchGet?ranges=Inbox%21I%3AI"
    for status in (403, 503):
        sheets = FakeSheets()
        sheets.fail["values.batchGet"] = HttpError(SimpleNamespace(status=status, reason="r"), b"body", uri=uri)
        with pytest.raises(SheetsUnavailable) as caught:
            sheet_writer.id_rows(SID, svc=sheets)
        text = str(caught.value)
        assert SID not in text and "googleapis" not in text, text
        assert f"HTTP {status}" in text


def test_the_drive_client_refuses_to_build_offline():
    with pytest.raises(InboxOffline):
        sheet_writer.drive_service()


# --------------------------------------------------------------------------- #
# The look (sheet_style): applied once, never duplicated, never hers
# --------------------------------------------------------------------------- #

def _format_batch(sheets) -> list[dict]:
    return next(c[1] for c in sheets.calls if c[0] == "batchUpdate:format")["body"]["requests"]


def _her_rule(sheet_id: int = 1) -> dict:
    return {"ranges": [{"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": 10,
                        "endColumnIndex": 11}],
            "booleanRule": {"condition": {"type": "TEXT_CONTAINS",
                                          "values": [{"userEnteredValue": "urgent"}]},
                            "format": {"textFormat": {"italic": True}}}}


def _luminance(hex_colour: str) -> float:
    def channel(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    c = sheet_style.rgb(hex_colour)
    return 0.2126 * channel(c["red"]) + 0.7152 * channel(c["green"]) + 0.0722 * channel(c["blue"])


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_a_new_sheet_is_formatted_once_with_the_marker_last_in_the_same_batch():
    """A brand-new sheet is made in Midnight whatever INBOX_THEME says (owner,
    2026-12-08): both markers last, so the look exists exactly when they do."""
    sheets = FakeSheets()
    result = _check(sheets)
    assert result == sheet_writer.SheetCheck("ok", "Her inbox")
    assert result.formatting == sheet_writer.FORMAT_APPLIED and result.themed
    requests = _format_batch(sheets)
    markers = [r["createDeveloperMetadata"]["developerMetadata"] for r in requests[-2:]]
    assert [(m["metadataKey"], m["metadataValue"]) for m in markers] == [
        (sheet_style.FORMAT_MARKER_KEY, sheet_style.FORMAT_VERSION),
        (sheet_style.THEME_MARKER_KEY, sheet_style.THEME_VERSION)]
    assert all(m["location"] == {"spreadsheet": True} for m in markers)
    inbox, upcoming = sheets.tabs["Inbox"], sheets.tabs["Upcoming"]
    assert len(sheets.agent_rules("Inbox")) == len(sheet_style.inbox_rules(inbox, midnight=True))
    assert len(sheets.agent_rules("Upcoming")) == len(sheet_style.upcoming_rules(upcoming, midnight=True))
    assert not sheets.bandings.get(inbox), "Midnight has no banding"
    assert sheets.hidden == {COL_MESSAGE_ID - 1}, "widths never un-hide the Message ID column"


def test_every_hourly_recheck_after_that_sends_no_formatting_at_all():
    sheets = current_sheet()
    rules_before = copy.deepcopy(sheets.rules)
    for _ in range(3):
        assert _check(sheets).formatting == sheet_writer.FORMAT_ALREADY
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"] * 3
    assert sheets.rules == rules_before and len(format_markers(sheets)) == 1


def test_her_later_formatting_survives_the_hourly_recheck():
    sheets = current_sheet()
    inbox = sheets.tabs["Inbox"]
    sheets.rules[inbox] = [_her_rule(inbox)]  # she replaced the colours with her own rule
    sheets.bandings = {}
    _check(sheets)
    assert sheets.rules[inbox] == [_her_rule(inbox)] and sheets.bandings == {}


def test_a_sheet_set_up_before_the_look_existed_is_formatted_once_keeping_her_rules_on_top():
    """The two live sheets: current layout, no marker, her own rule."""
    sheets = current_sheet()
    inbox = sheets.tabs["Inbox"]
    forget_the_look(sheets)
    sheets.rules, sheets.bandings = {inbox: [_her_rule(inbox)]}, {}
    sheets.calls.clear()
    assert _check(sheets).formatting == sheet_writer.FORMAT_APPLIED
    assert sheets.names()[-2:] == ["get", "batchUpdate:format"]
    rules = sheets.rules[inbox]
    assert rules[0] == _her_rule(inbox), "hers keeps precedence"
    assert len(rules) == 1 + len(sheet_style.inbox_rules(inbox))
    sheets.calls.clear()
    assert _check(sheets).formatting == sheet_writer.FORMAT_ALREADY
    assert "batchUpdate:format" not in sheets.names()


@pytest.mark.parametrize("marker", ["missing", "older version"])
def test_re_applying_replaces_only_the_agents_own_rules_banding_and_marker(marker):
    sheets = current_sheet()
    inbox, upcoming = sheets.tabs["Inbox"], sheets.tabs["Upcoming"]
    sheets.rules[inbox].insert(3, _her_rule(inbox))  # hers, between the agent's
    sheets.rules[upcoming].append(_her_rule(upcoming))
    forget_the_look(sheets, version=None if marker == "missing" else "0")
    assert sheet_writer.setup(SID, svc=sheets).formatting == sheet_writer.FORMAT_APPLIED
    assert len(sheets.agent_rules("Inbox")) == len(sheet_style.inbox_rules(inbox)), "not duplicated"
    assert len(sheets.agent_rules("Upcoming")) == len(sheet_style.upcoming_rules(upcoming))
    assert sheets.rules[inbox][0] == _her_rule(inbox) and sheets.rules[upcoming][0] == _her_rule(upcoming)
    assert sum(r == _her_rule(inbox) for r in sheets.rules[inbox]) == 1
    assert sheets.bandings[inbox] == [sheet_style.INBOX_BANDING_ID]
    assert [(m["metadataKey"], m["metadataValue"]) for m in format_markers(sheets)] == [
        (sheet_style.FORMAT_MARKER_KEY, sheet_style.FORMAT_VERSION)]


def test_her_own_banding_on_inbox_is_kept_and_the_agent_adds_none():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.bandings = {1: [555]}
    assert _check(sheets).formatting == sheet_writer.FORMAT_APPLIED
    assert sheets.bandings == {1: [555]}
    assert not any("addBanding" in r for r in _format_batch(sheets))


def test_a_refused_formatting_pass_is_recorded_logged_without_the_id_and_rows_still_flow(caplog):
    sheets = FakeSheets()
    sheets.fail["batchUpdate:format"] = HttpError(
        SimpleNamespace(status=400, reason="bad"), b"body",
        uri=f"https://sheets.googleapis.com/v4/spreadsheets/{SID}:batchUpdate")
    with caplog.at_level(logging.WARNING, logger="agentos.inbox.sheets"):
        result = _check(sheets)
    assert result.status == "ok" and result.formatting == sheet_writer.FORMAT_FAILED
    text = caplog.text
    assert "formatting was not applied" in text and "HTTP 400" in text
    assert SID not in text and "googleapis" not in text
    assert format_markers(sheets) == [] and not any(
        sheets.rules.get(sheets.tabs[tab]) for tab in ("Inbox", "Upcoming", "Worktree")
    ), "no marker: the next check retries"
    assert sheet_writer.id_rows(SID, svc=sheets) == {}
    assert sheet_writer.write_rows(
        SID, [["2026-09-17 10:05", "f", "s", "c", "sum", "act", "", "l", "m1"]], svc=sheets
    ).new_rows == [2]

    del sheets.fail["batchUpdate:format"]
    assert _check(sheets).formatting == sheet_writer.FORMAT_APPLIED


def test_a_failed_format_read_is_also_not_fatal():
    sheets = current_sheet()
    forget_the_look(sheets)
    real_get = sheets._get
    calls = {"n": 0}

    def get(**kw):
        calls["n"] += 1
        return _Req(error=_http_error(500)) if calls["n"] == 2 else real_get(**kw)

    sheets._get = get
    assert _check(sheets).formatting == sheet_writer.FORMAT_FAILED
    assert "batchUpdate:format" not in sheets.names()


def test_an_atomic_refusal_mid_batch_leaves_no_half_look():
    sheets = current_sheet()
    inbox = sheets.tabs["Inbox"]
    forget_the_look(sheets)
    sheets.bandings = {inbox: [999]}  # hers — but the format read below does not show it
    real_get = sheets._get

    def stale_get(**kw):
        meta = real_get(**kw).execute()
        for sheet in meta["sheets"]:
            sheet["bandedRanges"] = []
        return _Req(meta)

    sheets._get = stale_get
    rules_before = copy.deepcopy(sheets.rules)
    assert sheet_writer.setup(SID, svc=sheets).formatting == sheet_writer.FORMAT_FAILED
    assert sheets.rules == rules_before and format_markers(sheets) == []


def test_a_migrated_sheet_is_formatted_in_the_batch_after_the_migration():
    sheets = legacy_sheet(4)
    assert _check(sheets).formatting == sheet_writer.FORMAT_APPLIED
    names = sheets.names()
    assert names.index("batchUpdate:layout") < names.index("batchUpdate:format")
    assert sheets.hidden == {COL_MESSAGE_ID - 1} and set(sheets.dropdowns) == {COL_STATUS - 1}


def test_the_rules_are_tagged_derived_from_column_names_and_cover_every_future_row():
    from inbox_triage_agent.sheet_layout import COL_CATEGORY, COL_DEADLINE, DUE_OVERDUE, column_letter

    rules = sheet_style.inbox_rules(7)
    for rng, condition, _fmt in rules:
        assert rng["sheetId"] == 7 and rng["startRowIndex"] == 1 and "endRowIndex" not in rng
        assert sheet_style.is_agent_rule({"booleanRule": {"condition": {
            "values": [{"userEnteredValue": sheet_style.tagged(condition)}]}}})
    done_range, done_cond, done_fmt = rules[0]
    assert (done_range["startColumnIndex"], done_range["endColumnIndex"]) == (0, len(HEADERS)), \
        "Done colours the whole row"
    assert done_cond == f'${column_letter(COL_STATUS)}2="Done"'
    assert done_fmt["textFormat"]["strikethrough"] is True
    deadline_rules = [r for r in rules if r[0].get("startColumnIndex") == COL_DEADLINE - 1]
    assert len(deadline_rules) == 2 and all('<>"Done"' in c for _, c, _ in deadline_rules)
    assert any("TODAY()+2" in c for _, c, _ in deadline_rules)
    category_rules = [r for r in rules if r[0].get("startColumnIndex") == COL_CATEGORY - 1]
    styled = {c.split('"')[1] for _, c, _ in category_rules}
    assert styled == set(CATEGORY_LABELS.values()) - {CATEGORY_LABELS["other"]}
    upcoming = sheet_style.upcoming_rules(8)
    assert upcoming[0][1] == f'$A2="{DUE_OVERDUE}"'
    assert all(r[0]["startColumnIndex"] == UPCOMING_HEADERS.index("Due") for r in upcoming)
    assert "$B2<=" in upcoming[1][1] and UPCOMING_HEADERS[1] == "Deadline"
    # Her own custom formula, without the tag, is never taken for the agent's.
    assert not sheet_style.is_agent_rule({"booleanRule": {"condition": {
        "type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": '=$D2="Meeting"'}]}}})
    assert not sheet_style.is_agent_rule(_her_rule())


def test_every_coloured_pair_of_the_classic_look_is_readable():
    """The look a user INBOX_THEME does not cover still gets, unchanged."""
    c = sheet_style.Classic
    pairs = [(c.BRAND_BLUE, c.WHITE), (c.IN_PROGRESS_FILL, c.IN_PROGRESS_TEXT),
             (c.WHITE, c.DEADLINE_SOON_TEXT), (c.BAND_TINT, c.DEADLINE_SOON_TEXT),
             (c.BAND_TINT, c.DEADLINE_OVERDUE_TEXT), (c.DUE_OVERDUE_FILL, c.DUE_OVERDUE_TEXT),
             (c.DUE_SOON_FILL, c.DUE_SOON_TEXT), (c.DUE_LATER_FILL, c.DUE_LATER_TEXT)]
    pairs += [(fill, text) for fill, text in c.CATEGORY_STYLE.values() if fill]
    weak = [(f, t, round(_contrast(f, t), 2)) for f, t in pairs if _contrast(f, t) < 4.5]
    assert weak == []
    # The deliberately faded ones (newsletter text, a Done row) still clear 3:1.
    faded = c.CATEGORY_STYLE[CATEGORY_LABELS["newsletter_promo"]][1]
    assert _contrast(c.WHITE, faded) >= 3 and _contrast(c.BAND_TINT, faded) >= 3
    assert _contrast(c.DONE_FILL, c.DONE_TEXT) >= 3


def test_every_text_pair_of_midnight_is_at_least_4_5_to_1_with_the_lowest_pinned():
    """theme-C-midnight-spec: all text pairs >= 4.5:1. The lowest is the
    faded Done text on white, 4.90 — what ``themes.py check()`` prints for
    the approved values (the spec's prose says 4.82; no pair of the table
    comes to that)."""
    s = sheet_style
    pairs = {
        "body on white": (s.BODY_TEXT, s.WHITE), "body on surface": (s.BODY_TEXT, s.BAND_TINT),
        "muted on white": (s.MUTED_TEXT, s.WHITE), "muted on surface": (s.MUTED_TEXT, s.BAND_TINT),
        "done on white": (s.DONE_TEXT, s.WHITE), "header": (s.HEADER_TEXT, s.HEADER_FILL),
        "accent on white": (s.ACCENT_TEXT, s.WHITE), "link on white": (s.LINK_TEXT, s.WHITE),
        "number on white": (s.BRAND_BLUE, s.WHITE),
        "overdue chip": (s.DUE_OVERDUE_TEXT, s.DUE_OVERDUE_FILL),
        "overdue on white": (s.DEADLINE_OVERDUE_TEXT, s.WHITE),
        "soon chip": (s.DUE_SOON_TEXT, s.DUE_SOON_FILL), "soon on white": (s.DEADLINE_SOON_TEXT, s.WHITE),
        "chase on white": (s.CHASE_TEXT, s.WHITE), "reply chip": (s.IN_PROGRESS_TEXT, s.IN_PROGRESS_FILL),
        "neutral chip": (s.NEUTRAL_TEXT, s.FYI_FILL), "later": (s.DUE_LATER_TEXT, s.WHITE),
        "waiting on them": (s.WAITING_ON_THEM_TEXT, s.WHITE),
    }
    pairs.update({f"category {label}": (text, fill or s.WHITE) for label, (fill, text, _b) in s.CATEGORY_STYLE.items()})
    ratios = {name: round(_contrast(fg, bg), 2) for name, (fg, bg) in pairs.items()}
    assert [name for name, ratio in ratios.items() if ratio < 4.5] == []
    assert min(ratios.values()) == 4.9 and ratios["done on white"] == 4.9


def test_midnight_splits_brand_blues_roles_and_breaks_the_derived_aliases():
    s = sheet_style
    assert (s.HEADER_FILL, s.HEADER_TEXT, s.BODY_TEXT, s.MUTED_TEXT, s.DONE_TEXT, s.ROW_RULE, s.BAND_TINT) == (
        "#0F1A30", "#FFFFFF", "#1A2233", "#586174", "#687184", "#E4E8EF", "#F2F5FA")
    assert s.BRAND_BLUE == s.LINK_TEXT == "#1746A2" and s.HEADER_FILL != s.BRAND_BLUE
    assert (s.DUE_OVERDUE_FILL, s.DUE_OVERDUE_TEXT, s.DEADLINE_OVERDUE_TEXT) == ("#FDE8E8", "#A31515", "#B42318")
    assert (s.DUE_SOON_FILL, s.DUE_SOON_TEXT, s.DEADLINE_SOON_TEXT, s.CHASE_TEXT) == (
        "#FFF0C7", "#7A4900", "#8A5200", "#8A5200")
    assert s.DONE_FILL is None and s.DUE_LATER_FILL is None and s.CHASE_FILL is None
    assert (s.IN_PROGRESS_FILL, s.IN_PROGRESS_TEXT, s.FYI_FILL) == ("#DFE8FA", "#143C8C", "#F2F5FA")
    assert (s.CHART_SERIES, s.CHART_PREVIOUS) == ("#1746A2", "#B9C5DB")
    assert (s.TYPE_SECTION_PT, s.TYPE_TITLE_PT, s.TYPE_NUMBER_PT, s.HEADER_ROW_PIXELS) == (12, 14, 18, 36)
    # The classic pairs are not where Midnight's roles come from any more.
    assert s.BODY_TEXT != s.Classic.CATEGORY_STYLE[CATEGORY_LABELS["fyi"]][1]
    assert not hasattr(s, "NEWSLETTER_GREY")
    for widths in (s.INBOX_WIDTHS, s.UPCOMING_WIDTHS, s.WORKTREE_WIDTHS):
        assert sum(widths.values()) <= 1290


def test_widths_are_by_column_name_and_the_header_is_brand_blue_on_both_tabs():
    requests = sheet_style.format_requests({}, inbox_sheet_id=1, upcoming_sheet_id=2)
    widths = {
        (r["updateDimensionProperties"]["range"]["sheetId"],
         r["updateDimensionProperties"]["range"]["startIndex"]):
            r["updateDimensionProperties"]["properties"]["pixelSize"]
        for r in requests
        if "updateDimensionProperties" in r
        and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"
    }
    assert widths[(1, HEADERS.index("Summary"))] == 380
    assert widths[(1, HEADERS.index("Notes"))] == 220
    assert (1, COL_MESSAGE_ID - 1) not in widths
    assert widths[(2, UPCOMING_HEADERS.index("Due"))] == 100
    headers = [r["repeatCell"] for r in requests
               if "repeatCell" in r and r["repeatCell"]["range"].get("endRowIndex") == 1]
    assert {h["range"]["sheetId"]: h["range"]["endColumnIndex"] for h in headers} == {
        1: len(HEADERS), 2: len(UPCOMING_HEADERS)}
    for h in headers:
        fmt = h["cell"]["userEnteredFormat"]
        assert fmt["backgroundColor"] == sheet_style.rgb("#1746A2")
        assert fmt["textFormat"] == {"foregroundColor": sheet_style.rgb("#FFFFFF"), "bold": True}
        assert fmt["verticalAlignment"] == "MIDDLE"
    wrapped = {r["repeatCell"]["range"]["startColumnIndex"] for r in requests
               if "repeatCell" in r and r["repeatCell"]["range"]["sheetId"] == 1
               and r["repeatCell"]["cell"]["userEnteredFormat"].get("wrapStrategy") == "WRAP"}
    assert wrapped == {HEADERS.index("Summary"), COL_ACTION - 1}


# --------------------------------------------------------------------------- #
# Worktree — the third tab: whose it is, what is read, what is written
# --------------------------------------------------------------------------- #

def _worktree_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == sheet_layout.WORKTREE_MARKER_KEY]


def test_a_new_worktree_tab_is_created_claimed_by_its_marker_and_headed():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    done = sheet_writer.setup(SID, svc=sheets)
    assert done.worktree == sheet_writer.WORKTREE_OURS
    assert done.worktree_sheet_id == sheets.tabs["Worktree"]
    assert sheets.row("Worktree", 0, len(WORKTREE_HEADERS)) == list(WORKTREE_HEADERS)
    assert [(m["metadataKey"], m["metadataValue"]) for m in _worktree_markers(sheets)] == [
        (sheet_layout.WORKTREE_MARKER_KEY, str(sheets.tabs["Worktree"]))]


def test_an_existing_sheet_gains_the_tab_without_its_inbox_or_upcoming_moving():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheet_writer.setup(SID, svc=sheets)
    # Wind it back to the sheet as it stands today: two tabs, no Worktree.
    del sheets.tabs["Worktree"], sheets.grid["Worktree"]
    sheets.metadata = [
        m for m in sheets.metadata if m["metadataKey"] != sheet_layout.WORKTREE_MARKER_KEY
    ]
    inbox_before = [list(r) for r in sheets.grid["Inbox"]]
    upcoming_before = [list(r) for r in sheets.grid["Upcoming"]]

    assert sheet_writer.setup(SID, svc=sheets).worktree == sheet_writer.WORKTREE_OURS

    assert sheets.grid["Inbox"] == inbox_before and sheets.grid["Upcoming"] == upcoming_before
    assert sheets.row("Worktree", 0, len(WORKTREE_HEADERS)) == list(WORKTREE_HEADERS)


def test_a_worktree_tab_the_agent_did_not_create_is_hers_and_is_left_exactly_as_it_is():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Worktree": 9})
    sheets.grid["Worktree"] = [["Her plan"], ["call the landlord"]]
    before = [list(r) for r in sheets.grid["Worktree"]]

    done = sheet_writer.setup(SID, svc=sheets)

    assert done.worktree == sheet_writer.WORKTREE_CLAIMED and done.worktree_sheet_id is None
    assert sheets.grid["Worktree"] == before, "not a cell of hers is written"
    assert _worktree_markers(sheets) == [], "the agent never claims a tab it did not make"
    assert 9 not in sheets.rules, "and never styles one"


def test_a_tab_the_agent_made_is_recognised_again_by_the_id_in_its_marker():
    sheets = current_sheet()
    assert sheet_writer.setup(SID, svc=sheets).worktree == sheet_writer.WORKTREE_OURS
    # She renamed it and made her own in its place: the id no longer matches.
    sheets.tabs["Worktree notes"] = sheets.tabs.pop("Worktree")
    sheets.grid["Worktree notes"] = sheets.grid.pop("Worktree")
    sheets.tabs["Worktree"] = 77
    sheets.grid["Worktree"] = [["hers"]]
    assert sheet_writer.setup(SID, svc=sheets).worktree == sheet_writer.WORKTREE_CLAIMED
    assert sheets.grid["Worktree"] == [["hers"]]


def test_a_renamed_agent_tab_is_made_again_and_the_stale_marker_is_replaced():
    sheets = current_sheet()
    sheets.tabs["Old worktree"] = sheets.tabs.pop("Worktree")
    sheets.grid["Old worktree"] = sheets.grid.pop("Worktree")

    done = sheet_writer.setup(SID, svc=sheets)

    assert done.worktree == sheet_writer.WORKTREE_OURS
    assert [m["metadataValue"] for m in _worktree_markers(sheets)] == [str(sheets.tabs["Worktree"])]
    assert len(_worktree_markers(sheets)) == 1, "exactly one claim, on the tab that exists"


def test_read_inbox_returns_her_columns_too_and_skips_the_header():
    sheets = current_sheet()
    sheets.put("Inbox", 1, 0, "2026-09-17 10:05")
    sheets.put("Inbox", 1, COL_MESSAGE_ID - 1, "m1")
    sheets.put("Inbox", 1, COL_STATUS - 1, "In progress")
    sheets.put("Inbox", 1, COL_STATUS, "her note")

    rows = sheet_writer.read_inbox(SID, svc=sheets)

    assert len(rows) == 1
    assert rows[0][COL_MESSAGE_ID - 1] == "m1"
    assert rows[0][COL_STATUS - 1:COL_STATUS + 1] == ["In progress", "her note"], \
        "the Worktree needs her Status; it only ever reads it"
    read = next(c[1] for c in sheets.calls if c[0] == "values.batchGet")
    assert read["ranges"][1] == "Inbox!A:K"


def test_read_inbox_refuses_a_layout_that_is_not_the_current_one():
    sheets = current_sheet()
    sheets.grid["Inbox"][0] = list(LEGACY_HEADERS)
    with pytest.raises(LayoutMismatch):
        sheet_writer.read_inbox(SID, svc=sheets)


def test_write_worktree_replaces_the_body_and_blanks_what_a_longer_build_left():
    sheets = current_sheet()
    three = [[f"P{i}", "Type", "Waiting on us", "do it", "1 day", "", "1", "link"] for i in range(3)]
    assert sheet_writer.write_worktree(SID, three, previous_rows=0, svc=sheets) == 3
    assert [sheets.cell("Worktree", r, 0) for r in (1, 2, 3)] == ["P0", "P1", "P2"]

    assert sheet_writer.write_worktree(SID, three[:1], previous_rows=3, svc=sheets) == 1
    assert [sheets.cell("Worktree", r, 0) for r in (1, 2, 3)] == ["P0", "", ""], \
        "a shorter build leaves no stale process behind it"
    assert sheets.row("Worktree", 0, len(WORKTREE_HEADERS)) == list(WORKTREE_HEADERS), \
        "the header row is never in the rectangle"


def test_write_worktree_writes_raw_inside_its_own_rectangle_and_nothing_else():
    sheets = current_sheet()
    sheet_writer.write_worktree(SID, [["a"] * len(WORKTREE_HEADERS)] * 2, svc=sheets)
    call = next(c[1] for c in sheets.calls if c[0] == "values.update")
    assert call["range"] == "Worktree!A2:H3" and call["valueInputOption"] == "RAW"
    assert len(sheets.calls) == 1, "one call, not a clear and an update"


def test_write_worktree_with_nothing_to_say_and_nothing_to_clear_does_not_call_sheets():
    sheets = current_sheet()
    assert sheet_writer.write_worktree(SID, [], previous_rows=0, svc=sheets) == 0
    assert sheets.calls == []


def test_the_worktree_rules_colour_a_chase_row_whole_and_the_status_cell_otherwise():
    from inbox_triage_agent.worktree import (
        STATUS_CHASING, STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_THEM, STATUS_WAITING_ON_US,
    )

    rules = sheet_style.worktree_rules(9)
    for rng, condition, _fmt in rules:
        assert rng["sheetId"] == 9 and rng["startRowIndex"] == 1 and "endRowIndex" not in rng
        assert sheet_style.is_agent_rule({"booleanRule": {"condition": {
            "values": [{"userEnteredValue": sheet_style.tagged(condition)}]}}})
    chase_range, chase_condition, chase_format = rules[0]
    assert (chase_range["startColumnIndex"], chase_range["endColumnIndex"]) == (
        0, len(WORKTREE_HEADERS)), "a chase is the one whole-row alarm on this tab"
    assert chase_condition == (
        f'OR($C2="{STATUS_CHASING}", $C2="{STATUS_OVERDUE_REPLY}")'
    ), "both alarms wear the same red, whichever side owes the reply"
    assert chase_format["backgroundColor"] == sheet_style.rgb(sheet_style.Classic.CHASE_FILL)
    assert [c for _, c, _ in rules[1:3]] == [
        f'$C2="{STATUS_WAITING_ON_US}"', f'$C2="{STATUS_WAITING_ON_THEM}"']
    due_rules = [r for r in rules if r[0].get("startColumnIndex") == WORKTREE_HEADERS.index("Due")]
    assert len(due_rules) == 2 and any("TODAY()+2" in c for _, c, _ in due_rules)


def test_the_look_covers_the_worktree_tab_only_when_it_is_the_agents():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    _check(sheets)
    worktree_id = sheets.tabs["Worktree"]
    assert len(sheets.agent_rules("Worktree")) == len(sheet_style.worktree_rules(worktree_id))
    widths = [
        r["updateDimensionProperties"] for r in sheets.styled
        if "updateDimensionProperties" in r
        and r["updateDimensionProperties"]["range"]["sheetId"] == worktree_id
        and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"
    ]
    assert len(widths) == len(WORKTREE_HEADERS), "every Worktree column gets a width"

    hers = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Worktree": 9})
    _check(hers)
    assert 9 not in hers.rules and not any(
        r.get("updateDimensionProperties", {}).get("range", {}).get("sheetId") == 9
        for r in hers.styled
    ), "hers is not styled at all"


# --------------------------------------------------------------------------- #
# Newest first — where a new row goes (2026-09-29)
#
# Both live sheets held their rows in two runs: the backfill newest-first from
# row 2, and every message since appended oldest-first underneath, so today's
# mail sat thousands of rows down. New rows are now INSERTED where their date
# puts them, and what the fake does to a range that begins on row 2 is what
# the throwaway sheet did when it was tried.
# --------------------------------------------------------------------------- #

def _row(mid: str, when: str, *, status: str = "", notes: str = "", mine: str | None = None) -> list[str]:
    """A whole Inbox row: the agent's nine cells, her Status and Notes, and —
    when ``mine`` is given — a cell in column M, which is no column of the
    layout's at all."""
    cells = [when, f"{mid}@x.com", f"Subject {mid}", "Other", f"Summary {mid}.", "Do it.", "",
             f"https://mail.google.com/mail/u/0/#inbox/{mid}", mid, status, notes]
    return cells + (["", mine] if mine is not None else [])


def _agent(mid: str, when: str) -> list[str]:
    return _row(mid, when)[: len(AGENT_COLUMNS)]


def _fill(sheets: FakeSheets, rows: list[list[str]]) -> FakeSheets:
    for r, cells in enumerate(rows, start=1):
        for c, value in enumerate(cells):
            sheets.put("Inbox", r, c, value)
    return sheets


def _body(sheets: FakeSheets) -> list[list[str]]:
    """Every row under the header that holds anything, as whole rows."""
    rows = [sheets.row("Inbox", r, 13) for r in range(1, len(sheets.rows("Inbox")))]
    return [row for row in rows if any(row)]


def _ids(sheets: FakeSheets) -> list[str]:
    return [row[COL_MESSAGE_ID - 1] for row in _body(sheets)]


def newest_first_sheet() -> FakeSheets:
    return _fill(current_sheet(), [
        _row("c", "2026-09-20 09:00", status="In progress", notes="note c", mine="mine c"),
        _row("b", "2026-09-18 09:00", notes="note b"),
        _row("a", "2026-09-16 09:00", status="Done", mine="mine a"),
    ])


def split_sheet() -> FakeSheets:
    """A live sheet as it was found: eight backfill rows newest-first, then
    five appended since, oldest first — her Status, her Notes and a column of
    her own on some of each."""
    backfill = [
        _row(f"b{i}", f"2026-09-{18 - i:02d} 09:00", status="Done" if i % 3 == 0 else "",
             notes=f"note b{i}" if i % 2 else "", mine=f"mine b{i}" if i % 4 == 0 else None)
        for i in range(8)
    ]
    since = [
        _row(f"n{i}", f"2026-09-{19 + i:02d} 08:00", status="In progress" if i == 1 else "",
             notes=f"note n{i}", mine=f"mine n{i}")
        for i in range(5)
    ]
    return _fill(current_sheet(), backfill + since)


def _row_batches(sheets: FakeSheets) -> list[list[dict]]:
    """What each row write did to the rows. Its stamp — the metadata requests
    at the head of the batch — has tests of its own."""
    return [
        [r for r in kw["body"]["requests"]
         if "createDeveloperMetadata" not in r and "deleteDeveloperMetadata" not in r]
        for name, kw in sheets.calls if name == "batchUpdate:rows"
    ]


def test_a_new_message_lands_in_the_first_data_row_and_every_older_row_moves_down_whole():
    sheets = newest_first_sheet()
    before = _body(sheets)

    written = sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=sheets)

    assert written.new_rows == [2] and written.updated == {} and written.missing == []
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:rows"], \
        "where things are is read once, and everything is written once"
    read = next(kw for name, kw in sheets.calls if name == "values.batchGet")
    assert read["ranges"] == ["Inbox!A1:Z1", "Inbox!A:A", "Inbox!I:I"]
    assert read["valueRenderOption"] == "UNFORMATTED_VALUE", "as stored, not as she has it shown"
    body = _body(sheets)
    assert body[0] == _agent("d", "2026-09-29 10:15") + [""] * 4, \
        "the agent's nine cells, and nothing in any column of hers"
    assert body[1:] == before, "every older row is one row lower, with every cell it had"
    assert sheets.row("Inbox", 0, 11) == list(HEADERS), "the header row never moves"
    assert sheet_writer.id_rows(SID, svc=sheets) == {"d": 2, "c": 3, "b": 4, "a": 5}


def test_two_messages_in_one_write_keep_newest_first_order():
    sheets = newest_first_sheet()
    older, newer = _agent("d", "2026-09-29 10:15"), _agent("e", "2026-09-29 10:40")

    written = sheet_writer.write_rows(SID, [older, newer], svc=sheets)

    assert _ids(sheets) == ["e", "d", "c", "b", "a"]
    assert written.new_rows == [3, 2], "each row's number, in the order the rows were handed over"
    assert len(_row_batches(sheets)) == 1


def test_an_older_message_goes_where_its_date_puts_it_and_the_oldest_to_the_bottom():
    """The backfill walks back in time, and a reconnect finds mail that came
    in while the inbox was disconnected: neither belongs on top."""
    sheets = newest_first_sheet()
    rows = [
        _agent("old", "2026-06-30 12:00"),      # older than everything: the bottom
        _agent("gap", "2026-09-19 12:00"),      # between c and b
        _agent("new", "2026-09-29 12:00"),      # newer than everything: the top
        _agent("gap2", "2026-09-19 18:00"),     # the same gap, and newer than "gap"
    ]

    written = sheet_writer.write_rows(SID, rows, svc=sheets)

    assert _ids(sheets) == ["new", "c", "gap2", "gap", "b", "a", "old"]
    assert written.new_rows == [8, 5, 2, 4]
    assert [row[9:] for row in _body(sheets) if row[8] in ("c", "b", "a")] == [
        ["In progress", "note c", "", "mine c"], ["", "note b", "", ""], ["Done", "", "", "mine a"],
    ], "her cells went with their rows"
    dates = [row[0] for row in _body(sheets)]
    assert dates == sorted(dates, reverse=True)


def test_a_message_from_the_same_minute_as_the_top_row_still_goes_above_it():
    sheets = newest_first_sheet()
    sheet_writer.write_rows(SID, [_agent("d", "2026-09-20 09:00")], svc=sheets)
    assert _ids(sheets)[:2] == ["d", "c"]


def test_the_first_row_of_an_empty_sheet_is_row_two():
    sheets = current_sheet()
    written = sheet_writer.write_rows(
        SID, [_agent("a", "2026-09-16 09:00"), _agent("b", "2026-09-18 09:00")], svc=sheets)
    assert _ids(sheets) == ["b", "a"] and written.new_rows == [3, 2]


def test_rows_she_typed_herself_are_passed_over_never_written_over():
    sheets = newest_first_sheet()
    sheets.grid["Inbox"].insert(1, ["call the landlord"])  # her own line, on top, no date, no id
    sheets.put("Inbox", 7, 10, "a note of hers far below the last message")

    sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15"), _agent("old", "2026-06-30 12:00")], svc=sheets)

    grid = sheets.grid["Inbox"]
    assert grid[1] == ["call the landlord"], "a row that is not a message is not a place to insert"
    assert [row[COL_MESSAGE_ID - 1] for row in _body(sheets)[1:]] == ["d", "c", "b", "a", "old", ""]
    assert sheets.cell("Inbox", 9, 10) == "a note of hers far below the last message"


def test_the_banding_still_begins_on_the_first_data_row_after_rows_go_in_on_top():
    """Tried on the throwaway sheet: an insert AT row 2 pushes a range that
    begins on row 2 down with it, so the new rows sat above the banding,
    unbanded. The rows are inserted below the first row instead, inside the
    range, and that row is moved beneath them."""
    sheets = newest_first_sheet()
    inbox = sheets.tabs["Inbox"]
    assert sheets.band_start[inbox] == 1

    sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15"), _agent("e", "2026-09-29 10:40")], svc=sheets)

    assert sheets.band_start[inbox] == 1, "the banding did not drift"
    requests = _row_batches(sheets)[0]
    assert [name for r in requests for name in r] == ["insertDimension", "moveDimension", "updateCells"]
    insert, move, cells = requests
    assert insert["insertDimension"]["range"] == {
        "sheetId": inbox, "dimension": "ROWS", "startIndex": 2, "endIndex": 4}
    assert insert["insertDimension"]["inheritFromBefore"] is True, "a data row's look, never the header's"
    assert move["moveDimension"] == {
        "source": {"sheetId": inbox, "dimension": "ROWS", "startIndex": 1, "endIndex": 2},
        "destinationIndex": 4,
    }
    assert cells["updateCells"]["start"] == {"sheetId": inbox, "rowIndex": 1, "columnIndex": 0}
    assert _ids(sheets) == ["e", "d", "c", "b", "a"]


def test_cells_are_written_as_text_never_evaluated_and_an_empty_cell_is_left_blank():
    sheets = newest_first_sheet()
    row = _agent("d", "2026-09-29 10:15")
    row[2] = '=HYPERLINK("https://evil.example","Invoice")'

    sheet_writer.write_rows(SID, [row], svc=sheets)

    cells = _row_batches(sheets)[0][-1]["updateCells"]
    assert cells["fields"] == "userEnteredValue"
    values = cells["rows"][0]["values"]
    assert len(values) == len(AGENT_COLUMNS), "A..I and nothing to the right of it"
    assert values[2] == {"userEnteredValue": {"stringValue": row[2]}}, \
        "a string value is stored as typed; only a formulaValue is ever evaluated"
    assert values[6] == {}, "no Deadline is no value, not an empty string"
    assert all(set(v) <= {"userEnteredValue"} and "formulaValue" not in str(v) for v in values)


def test_a_rewrite_finds_its_row_by_id_at_the_moment_it_writes_not_by_an_earlier_number():
    sheets = newest_first_sheet()
    assert sheet_writer.id_rows(SID, svc=sheets)["a"] == 4
    # Between the fire's first read and its write she sorted the tab.
    grid = sheets.grid["Inbox"]
    grid[1], grid[3] = grid[3], grid[1]
    before = _body(sheets)
    again = _agent("a", "2026-09-16 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [], {"a": again, "gone": _agent("gone", "2026-09-01 09:00")}, svc=sheets)

    assert written.updated == {"a": 2} and written.missing == ["gone"]
    body = _body(sheets)
    assert body[0][:9] == again and body[0][9:] == ["Done", "", "", "mine a"], \
        "the agent's cells rewritten, hers on that row untouched"
    assert body[1:] == before[1:], "no other row was written to"


def test_a_rewrite_and_new_rows_in_one_fire_are_one_batch_and_each_reaches_its_own_row():
    """The reason the rewrite is addressed by id: a row inserted on top moves
    every row beneath it, so a number read before the insert names the row
    above the one that was meant."""
    sheets = newest_first_sheet()
    again = _agent("b", "2026-09-18 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15")], {"b": again}, svc=sheets)

    assert len(_row_batches(sheets)) == 1
    assert written.new_rows == [2] and written.updated == {"b": 4}
    body = {row[8]: row for row in _body(sheets)}
    assert body["b"][4] == "Now readable." and body["b"][10] == "note b"
    assert body["c"][4] == "Summary c." and body["a"][4] == "Summary a."


def test_a_refused_write_changes_nothing_at_all():
    sheets = newest_first_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    sheets.fail["batchUpdate:rows"] = _http_error(400)
    again = _agent("b", "2026-09-18 09:00")
    with pytest.raises(SheetsUnavailable, match="row write was refused: HTTP 400"):
        sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], {"b": again}, svc=sheets)
    assert sheets.grid["Inbox"] == before, "one batch: all of it or none of it"
    assert sheets.names() == [
        "get", "values.batchGet", "batchUpdate:rows",  # planned and sent, once
        "get", "values.batchGet",                       # the sheet asked what happened
    ], "a batch Sheets refused is not sent a second time"


def test_a_message_already_on_the_sheet_is_not_written_a_second_time():
    sheets = newest_first_sheet()
    written = sheet_writer.write_rows(
        SID, [_agent("b", "2026-09-18 09:00"), _agent("d", "2026-09-29 10:15")], svc=sheets)
    assert _ids(sheets) == ["d", "c", "b", "a"]
    assert written.new_rows == [4, 2], "the row it already has, and the new one"


def test_nothing_to_write_asks_sheets_nothing_and_a_foreign_layout_is_refused_unwritten():
    sheets = newest_first_sheet()
    assert sheet_writer.write_rows(SID, [], {}, svc=sheets) == sheet_writer.Written()
    assert sheets.calls == []
    legacy = legacy_sheet(3)
    before = copy.deepcopy(legacy.grid["Inbox"])
    with pytest.raises(LayoutMismatch):
        sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=legacy)
    assert legacy.grid["Inbox"] == before and "batchUpdate:rows" not in legacy.names()


def test_inserting_rows_cannot_move_the_upcoming_view():
    """Upcoming reads whole columns of Inbox, so no insert and no sort can
    shift what it points at; set-up finds nothing to repair afterwards."""
    sheets = newest_first_sheet()
    sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=sheets)
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets, reorder=True)
    assert sheets.cell("Upcoming", 1, 0) == UPCOMING_FORMULA and "values.update" not in sheets.names()


# --------------------------------------------------------------------------- #
# The one-time reorder — existing sheets brought into the same order, once
# --------------------------------------------------------------------------- #

def _order_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == sheet_layout.ORDER_MARKER_KEY]


def _check_as_a_poll(sheets: FakeSheets):
    return sheet_writer.check(
        SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), reorder=True)


def _sorts(sheets: FakeSheets) -> list[list[dict]]:
    return [kw["body"]["requests"] for name, kw in sheets.calls if name == "batchUpdate:order"]


def test_the_reorder_is_a_stamped_sort_then_a_read_back_and_only_then_the_marker():
    sheets = split_sheet()

    _check_as_a_poll(sheets)

    shape_read = [kw for name, kw in sheets.calls if name == "get" and kw.get("ranges")]
    assert [kw["ranges"] for kw in shape_read] == [["Inbox"]],         "the whole tab: asked about one column, Sheets leaves out the merges beside it"
    assert "rowData" not in shape_read[0]["fields"], "and not a cell of it"
    order = [name for name in sheets.names() if name not in ("values.batchGet", "batchUpdate:layout")]
    assert order == [
        "get",                 # is it the caller's sheet, is it marked already
        "get", "values.get",   # what the tab is made of, then its dates
        "batchUpdate:order",   # the sort
        "values.get",          # the dates again: IS it newest first now?
        "get", "batchUpdate:marker",
    ]
    (sort,) = _sorts(sheets)
    assert [name for r in sort for name in r] == ["createDeveloperMetadata", "sortRange"]
    stamp = sort[0]["createDeveloperMetadata"]["developerMetadata"]
    assert stamp["metadataKey"] == sheet_layout.ROWS_STAMP_KEY, "stamped like every batch that moves rows"
    assert not any(
        r.get("createDeveloperMetadata", {}).get("developerMetadata", {}).get("metadataKey")
        == sheet_layout.ORDER_MARKER_KEY for r in sort
    ), "the sort does not carry the claim that it worked"
    reads = [kw for name, kw in sheets.calls if name == "values.get"]
    assert all(kw["range"] == "Inbox!A:A" and kw["valueRenderOption"] == "UNFORMATTED_VALUE"
               for kw in reads), "the Date column and nothing else, as stored"


def test_the_reorder_makes_a_split_sheet_newest_first_and_keeps_every_cell_of_a_row_together():
    sheets = split_sheet()
    before = {row[8]: row for row in _body(sheets)}
    assert _ids(sheets)[:2] == ["b0", "b1"] and _ids(sheets)[-1] == "n4", "today's mail is last"

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_APPLIED
    body = _body(sheets)
    assert [row[8] for row in body] == [
        "n4", "n3", "n2", "n1", "n0", "b0", "b1", "b2", "b3", "b4", "b5", "b6", "b7"]
    dates = [row[0] for row in body]
    assert dates == sorted(dates, reverse=True) and len(set(dates)) == len(dates)
    assert {row[8]: row for row in body} == before, \
        "every row is the row it was: her Status, her Notes and her own column M included"
    assert body[3][9:] == ["In progress", "note n1", "", "mine n1"]
    assert sheets.row("Inbox", 0, 11) == list(HEADERS), "the header is not in the sort"
    assert sheets.names().count("batchUpdate:order") == 1
    assert [m["metadataValue"] for m in _order_markers(sheets)] == [sheet_layout.ORDER_VERSION]


def test_the_reorder_runs_once_and_a_sort_of_her_own_afterwards_is_hers():
    sheets = split_sheet()
    _check_as_a_poll(sheets)
    # She sorts the tab her own way (oldest first).
    grid = sheets.grid["Inbox"]
    grid[1:] = sorted((row for row in grid[1:] if any(row)), key=lambda row: row[0])
    hers = copy.deepcopy(grid)
    sheets.calls.clear()

    for _ in range(3):
        assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_ALREADY

    assert "batchUpdate:order" not in sheets.names() and sheets.grid["Inbox"] == hers
    assert len(_order_markers(sheets)) == 1


def test_a_check_that_is_not_a_poll_never_moves_a_row():
    """Setting or re-checking the sheet from the panel can land in the middle
    of a fire. Only the fire, which holds the lease, may move rows."""
    sheets = split_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    result = _check(sheets)
    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_PENDING
    assert sheets.grid["Inbox"] == before and _order_markers(sheets) == []
    assert "batchUpdate:order" not in sheets.names()


def test_a_poll_for_someone_who_does_not_own_the_sheet_never_sorts_it():
    """Tried on the throwaway sheet with the real Drive lookup: ownership is
    settled before set-up, and the sort is the last step of set-up — so a
    poll allowed to reorder still moves nothing on a sheet that is not the
    caller's, and leaves no marker claiming it did."""
    sheets = split_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    drive = FakeDrive({"owners": [{"emailAddress": "someone.else@legalsoft.com"}], "permissions": []})

    result = sheet_writer.check(SID, caller_email=CALLER, svc=sheets, drive=drive, reorder=True)

    assert (result.status, result.title, result.ordering) == (sheet_writer.CHECK_NOT_YOURS, "", "")
    assert sheets.names() == ["get"], "the metadata read, and not one write"
    assert sheets.grid["Inbox"] == before and _order_markers(sheets) == []
    assert len(drive.calls) == 1


def test_a_new_sheet_is_marked_newest_first_with_nothing_to_move():
    sheets = FakeSheets()
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED
    assert len(_order_markers(sheets)) == 1 and _body(sheets) == []


def test_a_sort_google_refuses_is_recorded_in_its_own_words_and_the_next_attempt_does_it():
    """Whatever Sheets refuses the sort for, the check is still ``ok``: the
    sheet is writable and mail goes on landing. What she is told keeps
    Google's own sentence, cell reference and all, and never the sheet id."""
    sheets = split_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    sheets.fail["batchUpdate:order"] = HttpError(
        SimpleNamespace(status=400, reason="bad"),
        json.dumps({"error": {"code": 400, "message": (
            "Invalid requests[1].sortRange: You can't sort a range containing something new. "
            f"There is one at K3:K4 of {SID}")}}).encode(),
        uri=f"https://sheets.googleapis.com/v4/spreadsheets/{SID}:batchUpdate")

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_BLOCKED
    note = result.ordering_note
    assert "Google Sheets refused the sort: You can't sort a range containing something new. " \
           "There is one at K3:K4 of (id)." in note
    assert "New mail is still added at the top" in note and "every hour" in note
    assert SID not in note and "googleapis" not in note and "requests[" not in note
    assert sheets.grid["Inbox"] == before, "the sheet is exactly as it was"
    assert _order_markers(sheets) == [], "and it is NOT marked done"
    assert len(_sorts(sheets)) == 1, "a sort Sheets refused is not sent again"

    # Whatever was in the way gone, the next attempt starts again and finishes.
    del sheets.fail["batchUpdate:order"]
    again = _check_as_a_poll(sheets)
    assert (again.ordering, again.ordering_note) == (sheet_writer.ORDER_APPLIED, "")
    dates = [row[0] for row in _body(sheets)]
    assert dates == sorted(dates, reverse=True) and len(_order_markers(sheets)) == 1


def test_a_sort_refused_part_way_through_its_batch_leaves_no_half_sorted_sheet():
    """The batch is atomic in Sheets: a request it refuses takes the rest
    back with it. Here the stamp is what it refuses."""
    sheets = split_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    sheets.refuse_metadata_key = sheet_layout.ROWS_STAMP_KEY

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_BLOCKED
    assert sheets.grid["Inbox"] == before and _order_markers(sheets) == []
    sheets.refuse_metadata_key = None
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED


def test_a_tab_in_order_whose_marker_could_not_be_written_says_so_and_is_marked_next_time():
    sheets = split_sheet()
    sheets.refuse_metadata_key = sheet_layout.ORDER_MARKER_KEY

    result = _check_as_a_poll(sheets)

    dates = [row[0] for row in _body(sheets)]
    assert dates == sorted(dates, reverse=True), "the sort itself landed"
    assert result.ordering == sheet_writer.ORDER_BLOCKED and _order_markers(sheets) == []
    assert result.ordering_note.startswith("The Inbox tab is in newest-first order, but")

    sheets.refuse_metadata_key = None
    sheets.calls.clear()
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED
    assert _sorts(sheets) == [], "found in order: marked, and nothing moved a second time"
    assert len(_order_markers(sheets)) == 1


def test_a_reorder_whose_reply_was_lost_is_found_on_the_sheet_and_not_reported_as_failed():
    """The batch applied and the connection died before the answer arrived.
    What is true is on the sheet, so the sheet is asked — and the sort is
    not sent a second time."""
    sheets = split_sheet()
    real_batch = sheets._batch_update

    def applied_but_unanswered(**kw):
        request = real_batch(**kw)
        if any("sortRange" in r for r in kw["body"]["requests"]):
            request.execute()
            return _Req(error=TimeoutError("The write operation timed out"))
        return request

    sheets._batch_update = applied_but_unanswered

    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED

    dates = [row[0] for row in _body(sheets)]
    assert dates == sorted(dates, reverse=True) and len(dates) == 13, "no row lost or doubled"
    assert _order_markers(sheets), "marked, so no later poll sorts again"
    assert len(_sorts(sheets)) == 1, "sent once"
    sheets._batch_update = real_batch
    sheets.calls.clear()
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_ALREADY
    assert "batchUpdate:order" not in sheets.names()


def test_after_the_reorder_new_mail_lands_on_top_of_a_sheet_that_is_one_order():
    sheets = split_sheet()
    _check_as_a_poll(sheets)
    sheet_writer.write_rows(SID, [_agent("today", "2026-09-29 10:15")], svc=sheets)
    ids = _ids(sheets)
    assert ids[0] == "today" and ids[1:6] == ["n4", "n3", "n2", "n1", "n0"] and ids[-1] == "b7"


# --------------------------------------------------------------------------- #
# Pinned 2026-09-30: what the independent verification of the newest-first
# change found, each seen on the throwaway sheet. A row batch whose reply is
# lost was sent again, put the new message on the sheet twice and wrote one
# message over another's row; the one-time sort was marked done on sheets it
# had left out of order; a sheet Sheets would not sort stopped all mail; and a
# Date column not shown as the agent's text sent new mail to the bottom.
# --------------------------------------------------------------------------- #

class _SentAgainOnRetry:
    """What a googleapiclient request is: every ``execute()`` sends it. The
    first answer is lost on the way back (the batch HAS been applied)."""

    def __init__(self, send):
        self._send, self.sent = send, 0

    def execute(self):
        self.sent += 1
        result = self._send()
        if self.sent == 1:
            raise TimeoutError("The read operation timed out")
        return result


def _lose_the_reply(sheets: FakeSheets, *, of: str = "insertDimension") -> list[_SentAgainOnRetry]:
    real_batch = sheets._batch_update
    requests_sent: list[_SentAgainOnRetry] = []

    def batch(**kw):
        if any(of in r for r in kw["body"]["requests"]):
            request = _SentAgainOnRetry(lambda: real_batch(**kw).execute())
            requests_sent.append(request)
            return request
        return real_batch(**kw)

    sheets._batch_update = batch
    return requests_sent


def _her_cells_are_on_their_own_messages(sheets: FakeSheets, before: dict) -> None:
    for row in _body(sheets):
        if row[8] in before:
            assert row[9:] == before[row[8]][9:], (
                f"her cells {row[9:]} now sit on message {row[8]!r}, "
                f"whose own were {before[row[8]][9:]}"
            )


def test_a_row_write_whose_reply_was_lost_does_not_double_rows_or_write_over_another_message():
    sheets = newest_first_sheet()  # c, b, a - her Status/Notes/own column on them
    before = {row[8]: row for row in _body(sheets)}
    requests_sent = _lose_the_reply(sheets)
    again = _agent("b", "2026-09-18 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15")], {"b": again}, svc=sheets)

    assert len(requests_sent) == 1 and requests_sent[0].sent == 1, "one batch, sent once"
    body = _body(sheets)
    ids = [row[8] for row in body]
    assert ids.count("d") == 1, f"the new message is on the sheet {ids.count('d')} times: {ids}"
    assert ids == ["d", "c", "b", "a"], f"a message was written over: {ids}"
    _her_cells_are_on_their_own_messages(sheets, before)
    assert {row[8]: row for row in body}["b"][4] == "Now readable."
    assert written == sheet_writer.Written(new_rows=[2], updated={"b": 4}, missing=[]), \
        "and the fire is told where its rows are, read off the sheet"
    assert sheets.names() == [
        "get", "values.batchGet", "batchUpdate:rows",  # applied; the answer never came
        "get", "values.batchGet",                       # so the sheet was asked
    ]


def test_a_row_write_that_got_no_answer_and_did_not_land_is_planned_again_from_the_sheet():
    """No answer and nothing on the sheet: the write is not re-sent as it
    stood, it is planned again - here she has added a line of her own on top
    in between, and every row number in the first plan is off by one."""
    sheets = newest_first_sheet()
    before = {row[8]: row for row in _body(sheets)}
    real_batch = sheets._batch_update
    sent: list[list[dict]] = []

    def batch(**kw):
        if not any("insertDimension" in r for r in kw["body"]["requests"]):
            return real_batch(**kw)
        sent.append(copy.deepcopy(kw["body"]["requests"]))
        if len(sent) == 1:
            sheets.grid["Inbox"].insert(1, ["her own line, typed meanwhile"])
            return _Req(error=TimeoutError("The read operation timed out"))
        return real_batch(**kw)

    sheets._batch_update = batch
    again = _agent("b", "2026-09-18 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15")], {"b": again}, svc=sheets)

    assert len(sent) == 2 and sent[0] != sent[1], "planned again, not repeated"
    rows = sheets.grid["Inbox"]
    assert rows[1] == ["her own line, typed meanwhile"]
    assert _ids(sheets) == ["", "d", "c", "b", "a"]
    _her_cells_are_on_their_own_messages(sheets, before)
    assert written.new_rows == [3] and written.updated == {"b": 5}
    stamps = [r[0]["createDeveloperMetadata"]["developerMetadata"] for r in sent]
    assert stamps[0]["metadataId"] == stamps[1]["metadataId"], \
        "the same stamp both times: if the first had landed after all, Sheets refuses the second"
    assert stamps[0]["metadataValue"].split("@")[2] == stamps[1]["metadataValue"].split("@")[2]


def test_a_row_write_that_lands_late_makes_sheets_refuse_the_one_sent_after_it():
    """The worst order: no answer, the sheet does not show the batch, it is
    planned and sent again - and only then does the first one land. Both ask
    for the same stamp, so exactly one is applied."""
    sheets = newest_first_sheet()
    before = {row[8]: row for row in _body(sheets)}
    real_batch = sheets._batch_update
    sent: list[dict] = []

    def batch(**kw):
        if not any("insertDimension" in r for r in kw["body"]["requests"]):
            return real_batch(**kw)
        sent.append(copy.deepcopy(kw))
        if len(sent) == 1:
            return _Req(error=TimeoutError("The read operation timed out"))
        if len(sent) == 2:
            real_batch(**sent[0]).execute()  # the first arrives at last, ahead of the second
        return real_batch(**kw)

    sheets._batch_update = batch
    again = _agent("b", "2026-09-18 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15")], {"b": again}, svc=sheets)

    assert len(sent) == 2, "the refused second send is not followed by a third"
    assert _ids(sheets) == ["d", "c", "b", "a"]
    _her_cells_are_on_their_own_messages(sheets, before)
    assert written == sheet_writer.Written(new_rows=[2], updated={"b": 4}, missing=[])


def test_two_writes_planned_from_one_reading_of_the_tab_cannot_both_land():
    """Seen live (R2): another fire's write landed between this one's
    position read and its batch, and this one's rewrite went to the row
    above the one it meant. The stamp makes Sheets refuse the batch planned
    on the old reading; it is planned again on the new one."""
    sheets = newest_first_sheet()
    before = {row[8]: row for row in _body(sheets)}
    real_batch = sheets._batch_update
    overlapped: list[bool] = []

    def batch(**kw):
        if any("insertDimension" in r for r in kw["body"]["requests"]) and not overlapped:
            overlapped.append(True)
            sheet_writer.write_rows(SID, [_agent("theirs", "2026-09-29 09:00")], svc=sheets)
        return real_batch(**kw)

    sheets._batch_update = batch
    again = _agent("b", "2026-09-18 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [_agent("mine", "2026-09-29 10:15")], {"b": again}, svc=sheets)

    assert _ids(sheets) == ["mine", "theirs", "c", "b", "a"]
    _her_cells_are_on_their_own_messages(sheets, before)
    rows = {row[8]: row for row in _body(sheets)}
    assert rows["b"][4] == "Now readable." and rows["c"][4] == "Summary c."
    assert written.new_rows == [2] and written.updated == {"b": 5}
    assert sheets.names().count("batchUpdate:rows") == 3, "theirs, mine refused, mine again"


def test_a_write_of_rewrites_alone_is_as_safe_to_repeat_as_one_with_new_rows():
    sheets = newest_first_sheet()
    before = {row[8]: row for row in _body(sheets)}
    requests_sent = _lose_the_reply(sheets, of="updateCells")
    again = _agent("b", "2026-09-18 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(SID, [], {"b": again}, svc=sheets)

    assert requests_sent[0].sent == 1 and written.updated == {"b": 3}
    assert _ids(sheets) == ["c", "b", "a"]
    _her_cells_are_on_their_own_messages(sheets, before)


def test_a_row_write_that_never_gets_an_answer_and_never_lands_fails_loudly_in_the_end():
    sheets = newest_first_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    sheets.fail["batchUpdate:rows"] = TimeoutError("The read operation timed out")

    with pytest.raises(SheetsUnavailable, match="got no answer in 3 attempts") as caught:
        sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=sheets)

    assert SID not in str(caught.value)
    assert sheets.grid["Inbox"] == before
    assert sheets.names().count("batchUpdate:rows") == sheet_writer.WRITE_ATTEMPTS
    assert sheets.names()[-2:] == ["get", "values.batchGet"], "the sheet has the last word"


class _Lease:
    """The fire's lease as the writer sees it, recording when it was asked."""

    def __init__(self, sheets: FakeSheets, *, lost_at: int | None = None):
        self.sheets, self.lost_at, self.asked = sheets, lost_at, []

    def _ask(self, what: str) -> None:
        self.asked.append((what, len(self.sheets.calls)))
        if self.lost_at is not None and len(self.asked) >= self.lost_at:
            raise RuntimeError("the lease is another fire's now")

    def prove(self) -> None:
        self._ask("prove")

    def cover(self, seconds: float) -> None:
        self._ask(f"cover {seconds:g}")


def test_the_lease_is_proved_before_the_positions_are_read_and_must_outlast_the_send():
    sheets = newest_first_sheet()
    lease = _Lease(sheets)

    sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=sheets, hold=lease)

    assert lease.asked == [("prove", 0), ("cover 45", 2)], \
        "proved with the store before anything is read; nothing but the plan between read and send"
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:rows"]
    assert sheet_writer.SEND_COVER_SECONDS > sheet_writer.SHEETS_TIMEOUT_SECONDS


@pytest.mark.parametrize("lost_at", [1, 2])
def test_a_write_whose_lease_is_gone_sends_nothing(lost_at):
    sheets = newest_first_sheet()
    before = copy.deepcopy(sheets.grid["Inbox"])
    lease = _Lease(sheets, lost_at=lost_at)

    with pytest.raises(RuntimeError, match="another fire's"):
        sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=sheets, hold=lease)

    assert sheets.grid["Inbox"] == before
    assert not any(name.startswith("batchUpdate") for name in sheets.names())


def test_the_lease_is_proved_again_before_a_write_is_planned_a_second_time():
    sheets = newest_first_sheet()
    _lose_the_reply(sheets)
    lease = _Lease(sheets)

    sheet_writer.write_rows(SID, [_agent("d", "2026-09-29 10:15")], svc=sheets, hold=lease)

    assert [what for what, _ in lease.asked] == ["prove", "cover 45", "prove"]


def test_the_sort_is_under_the_lease_too():
    sheets = split_sheet()
    lease = _Lease(sheets)
    sheet_writer.check(SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), reorder=True,
                       hold=lease)
    assert [what for what, _ in lease.asked] == ["prove", "cover 45"]
    proved_at, covered_at = (at for _what, at in lease.asked)
    names = sheets.names()
    assert names[proved_at:covered_at] == ["get", "values.get"], "proved, then the tab is read"
    assert names[covered_at] == "batchUpdate:order"

    lost = _Lease(split := split_sheet(), lost_at=1)
    before = copy.deepcopy(split.grid["Inbox"])
    with pytest.raises(RuntimeError, match="another fire's"):
        sheet_writer.check(SID, caller_email=CALLER, svc=split, drive=FakeDrive(), reorder=True,
                           hold=lost)
    assert split.grid["Inbox"] == before and _sorts(split) == [] and _order_markers(split) == []


# -- the one-time sort, against Sheets as it really sorts ---------------------- #

def _split_of_ten() -> FakeSheets:
    rows = [_row(f"b{i}", f"2026-09-{18 - i:02d} 09:00", notes=f"note b{i}") for i in range(6)]
    rows += [_row(f"n{i}", f"2026-09-{19 + i:02d} 08:00", notes=f"note n{i}") for i in range(4)]
    return _fill(current_sheet(), rows)


def _marked(sheets: FakeSheets) -> bool:
    return sheet_layout.is_newest_first({"developerMetadata": sheets.metadata})


def _dates_top_to_bottom(sheets: FakeSheets) -> list[str]:
    return [str(row[0]) for row in _body(sheets)]


def test_a_sheet_with_rows_she_has_hidden_is_never_marked_newest_first_while_it_is_not():
    """Seen live (S1a, S6b): hidden rows stay where they are, the rest are
    sorted around them, and the marker was written all the same - so the
    wrong order was permanent."""
    sheets = _split_of_ten()
    sheets.hidden_rows = {3, 4}  # rows 4-5: Hide rows
    before = copy.deepcopy(sheets.grid["Inbox"])

    result = _check_as_a_poll(sheets)

    dates = _dates_top_to_bottom(sheets)
    assert not _marked(sheets) or dates == sorted(dates, reverse=True), (
        f"marked newest-first, but top to bottom the sheet reads {dates}"
    )
    assert not _marked(sheets) and result.ordering == sheet_writer.ORDER_BLOCKED
    assert sheets.grid["Inbox"] == before and _sorts(sheets) == [], \
        "a sort that cannot come out right is not sent: nothing moved"
    assert "rows 4-5 are hidden" in result.ordering_note and "Unhide" in result.ordering_note

    sheets.hidden_rows = set()  # she unhides them
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED
    dates = _dates_top_to_bottom(sheets)
    assert _marked(sheets) and dates == sorted(dates, reverse=True)


def test_a_sheet_whose_filter_is_hiding_rows_is_filtered_not_blocked_and_nothing_moves():
    """The first live sheet, as the census found it on 2026-09-30: a basic
    filter hiding 343 of its 642 rows. Until 2026-10-19 that was ``blocked``
    with "Remove filter" and an hourly retry. The filter is how she works,
    so it is a state of its own: ``filtered``, a neutral note, no sort sent,
    no marker written (the tab is NOT in order and the marker must not say
    it is), and the sheet exactly as she left it."""
    sheets = _split_of_ten()
    sheets.filtered_rows = {2, 5, 7}
    before = copy.deepcopy(sheets.grid["Inbox"])

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_FILTERED
    assert result.ordering_note == sheet_layout.FILTERED_NOTE
    assert not _marked(sheets) and sheets.grid["Inbox"] == before and _sorts(sheets) == []
    assert "batchUpdate:rows" not in sheets.names() and "batchUpdate:marker" not in sheets.names()
    for banned in ("Remove filter", "every hour", "not been put", "hiding"):
        assert banned not in result.ordering_note, banned
    assert "Filter active on the Inbox tab" in result.ordering_note
    assert "new mail is added at the top" in result.ordering_note




def test_a_filtered_tab_with_a_vertical_merge_is_still_blocked_on_the_merge():
    """A merge is refused by Sheets outright — for the sort and for moving a
    row through it — so it is said first, exactly as before the filter became
    a state of its own: ``blocked``, the merge note, the hourly retry."""
    sheets = _split_of_ten()
    sheets.filtered_rows = {2, 5, 7}
    sheets.merges = [dict(MERGE_K3_K4)]
    before = copy.deepcopy(sheets.grid["Inbox"])

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_BLOCKED
    assert "merged cells at K3:K4" in result.ordering_note and "every hour" in result.ordering_note
    assert "Filter active" not in result.ordering_note
    assert not _marked(sheets) and sheets.grid["Inbox"] == before and _sorts(sheets) == []


def test_hidden_rows_or_a_mixed_date_column_under_her_filter_do_not_make_it_blocked():
    """Both only matter to a sort, and a filtered tab is not sorted."""
    hidden = _split_of_ten()
    hidden.filtered_rows = {2}
    hidden.hidden_rows = {3, 4}
    result = _check_as_a_poll(hidden)
    assert (result.ordering, result.ordering_note) == (
        sheet_writer.ORDER_FILTERED, sheet_layout.FILTERED_NOTE)
    assert not _marked(hidden) and _sorts(hidden) == []

    mixed = _split_of_ten()
    mixed.filtered_rows = {5}
    grid = mixed.rows("Inbox")
    for r in (2, 8):
        grid[r][0] = RealDate(grid[r][0])
    result = _check_as_a_poll(mixed)
    assert (result.ordering, result.ordering_note) == (
        sheet_writer.ORDER_FILTERED, sheet_layout.FILTERED_NOTE)
    assert not _marked(mixed) and _sorts(mixed) == []


def test_a_filtered_tab_that_is_already_newest_first_is_marked_and_nothing_is_sent_to_sort_it():
    """Her filter on a tab that is in order already: there is nothing to
    move, so the marker is written and the answer is ``applied`` like any
    other in-order tab — the filter changes nothing here."""
    sheets = newest_first_sheet()
    sheets.filtered_rows = {2}
    before = copy.deepcopy(sheets.grid["Inbox"])

    result = _check_as_a_poll(sheets)

    assert (result.ordering, result.ordering_note) == (sheet_writer.ORDER_APPLIED, "")
    assert _marked(sheets) and _sorts(sheets) == [] and sheets.grid["Inbox"] == before


def test_a_check_told_the_tab_is_filtered_reads_nothing_about_its_rows_and_still_proves_the_sheet():
    """The hourly ownership check on a filtered sheet. The pipeline hands
    the writer the answer it already has (``ordering_known``); the writer
    answers it again without the whole-tab row-metadata read or the Date
    column read, and the layout batch — the proof the hub can still edit
    the sheet — goes as on every check."""
    sheets = _split_of_ten()
    sheets.filtered_rows = {2, 5, 7}
    first = _check_as_a_poll(sheets)
    assert first.ordering == sheet_writer.ORDER_FILTERED
    assert any("ranges" in kw for name, kw in sheets.calls if name == "get"), \
        "the first look reads the tab's row metadata"
    assert "values.get" in sheets.names(), "and its Date column"
    sheets.calls.clear()

    again = sheet_writer.check(
        SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), reorder=True,
        ordering_known=sheet_writer.ORDER_FILTERED,
    )

    assert again.status == "ok"
    assert (again.ordering, again.ordering_note) == (
        sheet_writer.ORDER_FILTERED, sheet_layout.FILTERED_NOTE)
    assert all("ranges" not in kw for name, kw in sheets.calls if name == "get"), \
        "no row-layout read of the whole tab"
    assert "values.get" not in sheets.names(), "no Date column read"
    assert "batchUpdate:layout" in sheets.names(), "the check still proved it can edit the sheet"
    assert _sorts(sheets) == [] and not _marked(sheets)


def test_a_known_filtered_answer_yields_to_the_marker_and_to_a_check_that_is_not_a_poll():
    """The marker on the sheet is the stronger fact: a tab recorded as
    newest first is ``already``, whatever the pipeline thought it knew. And
    a panel check (no ``reorder``) handed the answer still returns it: the
    answer moves no rows, so there is nothing a non-poll may not do."""
    sheets = newest_first_sheet()
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED
    result = sheet_writer.check(
        SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), reorder=True,
        ordering_known=sheet_writer.ORDER_FILTERED,
    )
    assert (result.ordering, result.ordering_note) == (sheet_writer.ORDER_ALREADY, "")

    filtered = _split_of_ten()
    filtered.filtered_rows = {2}
    result = _check(filtered)  # a panel check: not a poll
    assert result.ordering == sheet_writer.ORDER_PENDING, "a panel check never looks at the rows"
    result = sheet_writer.check(
        SID, caller_email=CALLER, svc=filtered, drive=FakeDrive(),
        ordering_known=sheet_writer.ORDER_FILTERED,
    )
    assert (result.ordering, result.ordering_note) == (
        sheet_writer.ORDER_FILTERED, sheet_layout.FILTERED_NOTE)
    assert "values.get" not in filtered.names()


#: Request kinds that would clear, replace, shrink or sort around a basic
#: filter on the Inbox tab, or move cells positionally. None may be sent by
#: a row write; the audit of 2026-10-19 found none in the module, and this
#: keeps it so.
FILTER_TOUCHING = frozenset({
    "sortRange", "setBasicFilter", "clearBasicFilter", "addFilterView", "updateFilterView",
    "deleteFilterView", "duplicateFilterView", "deleteDimension", "deleteRange", "cutPaste",
    "copyPaste", "appendCells", "appendDimension", "autoFill", "randomizeRange",
    "updateSheetProperties", "deleteSheet",
})


def test_mail_landing_on_a_filtered_sheet_sends_nothing_that_touches_the_filter_and_writes_no_hidden_row_by_position():
    """The write path on the manager's sheet: every request is an insert or
    a move INSIDE the filter's range, or ``updateCells`` addressed by the row
    the Message ID was read on — never a range over the header, never a
    sort, never anything that resets a filter. A row her filter hides is
    found by its id and rewritten on its own row; the row she can see above
    it is not written over. Her filter's hidden row moves down with the
    insert, as Sheets moves it."""
    sheets = newest_first_sheet()  # c (row 2), b (row 3), a (row 4)
    sheets.filtered_rows = {2}  # row 3 — b — hidden by her filter
    before = {row[COL_MESSAGE_ID - 1]: list(row) for row in _body(sheets)}
    rewrite = _agent("b", "2026-09-18 09:00")
    rewrite[4] = "Summary b, re-read."

    written = sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15")], updates={"b": rewrite}, svc=sheets
    )

    assert written.new_rows == [2] and written.updated == {"b": 4} and written.missing == []
    batches = _row_batches(sheets)
    assert len(batches) == 1
    kinds = [next(iter(request)) for request in batches[0]]
    assert set(kinds) <= {"insertDimension", "moveDimension", "updateCells"}, kinds
    assert not set(kinds) & FILTER_TOUCHING
    for request in batches[0]:
        if "updateCells" in request:
            assert "start" in request["updateCells"] and "range" not in request["updateCells"], \
                "cells are addressed by their row, never by a range that could reset the header"
            assert request["updateCells"]["start"]["rowIndex"] >= 1, "never the header row"
            assert request["updateCells"]["fields"] == "userEnteredValue"
        if "insertDimension" in request:
            rng = request["insertDimension"]["range"]
            assert rng["dimension"] == "ROWS" and rng["startIndex"] >= 1
    every_request = [r for name, kw in sheets.calls if name.startswith("batchUpdate")
                     for r in kw["body"]["requests"]]
    assert not {next(iter(r)) for r in every_request} & FILTER_TOUCHING

    body = _body(sheets)
    assert [row[COL_MESSAGE_ID - 1] for row in body] == ["d", "c", "b", "a"]
    assert body[1] == before["c"], "the visible row above the hidden one was not written over"
    assert body[2][4] == "Summary b, re-read." and body[2][9:] == before["b"][9:], \
        "the hidden row was rewritten on its own row, her Status and Notes untouched"
    assert body[3] == before["a"]
    assert sheets.filtered_rows == {3}, "her filter's hidden row moved down with the insert"
    assert sheets.row("Inbox", 0, 11) == list(HEADERS), "the header row — the filter's row — never moves"


def test_set_up_on_a_filtered_sheet_sends_nothing_that_touches_the_filter():
    """Set-up, migration and the formatting pass together, on a legacy
    sheet she has a filter on: the one structural request — the Action
    column insert — is INSIDE the filter's columns and extends it; nothing
    sorts, clears or replaces the filter. ``updateSheetProperties`` is the
    one exception to the banned set: it writes ``frozenRowCount`` only."""
    sheets = legacy_sheet()
    sheets.filtered_rows = {5, 9, 12}

    result = sheet_writer.check(SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), reorder=True)

    assert result.status == "ok"
    every_request = [r for name, kw in sheets.calls if name.startswith("batchUpdate")
                     for r in kw["body"]["requests"]]
    kinds = {next(iter(r)) for r in every_request}
    assert not kinds & (FILTER_TOUCHING - {"updateSheetProperties"}), kinds & FILTER_TOUCHING
    for r in every_request:
        if "updateSheetProperties" in r:
            assert r["updateSheetProperties"]["fields"] == "gridProperties.frozenRowCount"
        if "updateCells" in r and r["updateCells"]["start"]["rowIndex"] == 0:
            assert r["updateCells"]["fields"] == "userEnteredValue", \
                "the header rewrite sets values only — a filter is a sheet property, not a cell"
    header_writes = [kw["body"]["data"] for name, kw in sheets.calls if name == "values.batchUpdate"]
    for data in header_writes:
        for item in data:
            assert re.fullmatch(r"[A-Za-z]+!A1:[A-Z]+1", item["range"]), \
                f"a header write is row 1 and nothing below it: {item['range']}"
    assert "values.clear" not in sheets.names() and "values.batchClear" not in sheets.names()

def test_a_date_column_of_text_and_real_dates_is_never_marked_newest_first_while_it_is_not():
    """Seen live (S5c, S5d): every text date first, then every real date -
    so the newest message can end up under the oldest."""
    sheets = _split_of_ten()
    grid = sheets.rows("Inbox")
    for r in (2, 5, 8, 10):  # she re-typed these Date cells; n3, the newest, is one of them
        grid[r][0] = RealDate(grid[r][0])
    before = copy.deepcopy(sheets.grid["Inbox"])

    result = _check_as_a_poll(sheets)

    dates = _dates_top_to_bottom(sheets)
    assert not _marked(sheets) or dates == sorted(dates, reverse=True), (
        f"marked newest-first, but top to bottom the sheet reads {dates}"
    )
    assert not _marked(sheets) and result.ordering == sheet_writer.ORDER_BLOCKED
    assert sheets.grid["Inbox"] == before and _sorts(sheets) == []
    assert "4 cells are real dates: A3, A6, A9 and more" in result.ordering_note


def test_a_date_column_of_real_dates_throughout_is_sorted_and_marked():
    """Seen live (S5a, S5b): numbers sort as numbers."""
    sheets = _split_of_ten()
    for row in sheets.rows("Inbox")[1:]:
        row[0] = RealDate(row[0], shown=f"9/{int(row[0][8:10])}/2026 {row[0][11:]}:00")
    before = {row[8]: row for row in _body(sheets)}

    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED

    assert _ids(sheets) == ["n3", "n2", "n1", "n0", "b0", "b1", "b2", "b3", "b4", "b5"]
    assert {row[8]: row for row in _body(sheets)} == before and _marked(sheets)


def test_a_sort_that_leaves_the_tab_out_of_order_is_never_marked_whatever_the_reason():
    """The reasons above are the ones that were found. The rule does not
    depend on the list being complete: the marker follows the read-back."""
    sheets = _split_of_ten()
    real_batch = sheets._batch_update

    def a_sort_that_goes_wrong(**kw):
        request = real_batch(**kw)
        if any("sortRange" in r for r in kw["body"]["requests"]):
            grid = sheets.grid["Inbox"]
            grid[1], grid[2] = grid[2], grid[1]
        return request

    sheets._batch_update = a_sort_that_goes_wrong

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_BLOCKED
    assert not _marked(sheets)
    assert "row 3 is still newer than the row above it" in result.ordering_note
    assert "could not be confirmed" in result.ordering_note


def test_a_tab_already_newest_first_is_marked_and_nothing_is_moved():
    sheets = newest_first_sheet()
    sheets.merges = [dict(MERGE_K3_K4)]   # which would stop a sort, were one needed
    sheets.hidden_rows = {2}
    before = copy.deepcopy(sheets.grid["Inbox"])

    result = _check_as_a_poll(sheets)

    assert (result.ordering, result.ordering_note) == (sheet_writer.ORDER_APPLIED, "")
    assert sheets.grid["Inbox"] == before and _sorts(sheets) == [] and _marked(sheets)


# -- a sheet that cannot be sorted still gets its mail --------------------------- #

MERGE_K3_K4 = {"sheetId": 1, "startRowIndex": 2, "endRowIndex": 4,
               "startColumnIndex": 10, "endColumnIndex": 11}


def test_a_sheet_with_merged_rows_is_not_sorted_says_where_and_still_takes_its_mail():
    """Seen live (S3b, B4): Sheets answers "You can't sort a range containing
    vertical merges. There is a vertical merge at K3:K4", and every fire
    failed on it. The merge is read off the sheet first, so the sort is not
    even asked for."""
    sheets = split_sheet()
    sheets.merges = [dict(MERGE_K3_K4)]
    before = {row[8]: row for row in _body(sheets)}
    order = _ids(sheets)

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.title == "Her inbox"
    assert result.ordering == sheet_writer.ORDER_BLOCKED and not _marked(sheets)
    assert result.ordering_note == (
        "The Inbox tab has not been put in newest-first order yet: it has merged cells at "
        "K3:K4, and Google Sheets cannot sort rows that are merged together. Unmerge them "
        "(Format > Merge cells > Unmerge). New mail is still added at the top. The agent "
        "tries the sort again every hour."
    )
    assert _sorts(sheets) == [] and _ids(sheets) == order, "left in the order it was in"

    written = sheet_writer.write_rows(SID, [_agent("today", "2026-09-29 10:15")], svc=sheets)

    assert written.new_rows == [2] and _ids(sheets) == ["today", *order]
    assert {row[8]: row for row in _body(sheets) if row[8] != "today"} == before
    assert sheets.merges == [{**MERGE_K3_K4, "startRowIndex": 3, "endRowIndex": 5}], \
        "her merge moved down with its rows"

    sheets.merges = []  # she unmerges
    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED
    assert _ids(sheets)[0] == "today" and _marked(sheets)


def test_a_vertical_merge_the_agent_did_not_see_coming_is_still_not_the_end_of_the_mail():
    """The merge appears between the reading of the tab and the sort: Sheets
    refuses, in the words it used on the throwaway sheet."""
    sheets = split_sheet()
    order = _ids(sheets)
    real_batch = sheets._batch_update

    def merged_meanwhile(**kw):
        if any("sortRange" in r for r in kw["body"]["requests"]):
            sheets.merges = [dict(MERGE_K3_K4)]
        return real_batch(**kw)

    sheets._batch_update = merged_meanwhile

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_BLOCKED
    assert "Google Sheets refused the sort: You can't sort a range containing vertical merges. " \
           "There is a vertical merge at K3:K4." in result.ordering_note
    assert _ids(sheets) == order and not _marked(sheets)
    sheet_writer.write_rows(SID, [_agent("today", "2026-09-29 10:15")], svc=sheets)
    assert _ids(sheets) == ["today", *order]


def test_a_sort_that_gets_no_answer_and_did_not_land_is_not_the_end_of_the_mail_either():
    sheets = split_sheet()
    order = _ids(sheets)
    sheets.fail["batchUpdate:order"] = TimeoutError("The read operation timed out")

    result = _check_as_a_poll(sheets)

    assert result.status == "ok" and result.ordering == sheet_writer.ORDER_BLOCKED
    assert "did not answer" in result.ordering_note and not _marked(sheets)
    assert len(_sorts(sheets)) == 1, "sent once; an unanswered sort is never sent again blind"
    sheet_writer.write_rows(SID, [_agent("today", "2026-09-29 10:15")], svc=sheets)
    assert _ids(sheets) == ["today", *order]


def test_new_mail_goes_on_top_of_a_first_row_that_is_merged_with_the_row_below_it():
    """Seen live (W3a): K2:K3 merged, and the write was refused whole -
    "not possible to move a row to a position that crosses a merged cell"."""
    sheets = newest_first_sheet()
    sheets.merges = [{"sheetId": 1, "startRowIndex": 1, "endRowIndex": 3,
                      "startColumnIndex": 10, "endColumnIndex": 11}]
    before = {row[8]: row for row in _body(sheets)}
    again = _agent("a", "2026-09-16 09:00")
    again[4] = "Now readable."

    written = sheet_writer.write_rows(
        SID, [_agent("d", "2026-09-29 10:15"), _agent("gap", "2026-09-19 10:00"),
              _agent("e", "2026-09-29 10:40")], {"a": again}, svc=sheets)

    assert _ids(sheets) == ["e", "d", "c", "gap", "b", "a"]
    assert written.new_rows == [3, 5, 2] and written.updated == {"a": 7}
    _her_cells_are_on_their_own_messages(sheets, before)
    assert sheets.merges[0]["startRowIndex"] == 3 and sheets.merges[0]["endRowIndex"] == 6, \
        "her merge is two rows lower, and took in the row that went between its two"
    assert not any("moveDimension" in r for r in _row_batches(sheets)[0])


def test_a_sheet_whose_grid_ends_at_the_header_is_marked_in_order_and_takes_its_first_mail():
    """Seen live (W8c): an empty sheet whose empty rows she deleted. The
    sort was refused - "range.startIndex is larger than current grid size
    (1)" - and so was the write."""
    sheets = current_sheet()
    sheets.grid_rows = 1

    result = _check_as_a_poll(sheets)

    assert (result.ordering, result.ordering_note) == (sheet_writer.ORDER_APPLIED, "")
    assert _sorts(sheets) == [] and _marked(sheets), "nothing to sort is in order"

    written = sheet_writer.write_rows(
        SID, [_agent("a", "2026-09-16 09:00"), _agent("b", "2026-09-18 09:00")], svc=sheets)

    assert _ids(sheets) == ["b", "a"] and written.new_rows == [3, 2]
    assert sheets.grid_rows == 3
    assert sheets.plain_rows == [{"sheetId": 1, "startRowIndex": 1, "endRowIndex": 3}], \
        "the header's look, which an insert after row 1 takes, is given back"

    sheet_writer.write_rows(SID, [_agent("c", "2026-09-20 09:00")], svc=sheets)
    assert _ids(sheets) == ["c", "b", "a"] and len(sheets.plain_rows) == 1, "and then as usual"


# -- a Date column that is not shown as the agent wrote it ----------------------- #

def _shown_as_us_dates(sheets: FakeSheets) -> FakeSheets:
    for row in sheets.rows("Inbox")[1:]:
        day, clock = int(row[0][8:10]), row[0][11:]
        row[0] = RealDate(row[0], shown=f"9/{day}/2026 {clock}:00")
    return sheets


def test_new_mail_is_the_first_data_row_when_the_date_column_is_shown_in_another_format():
    """Seen live (W4b): the cells are real dates shown as m/d/yyyy h:mm:ss.
    Read as shown, every one was 'passed over', so new mail went under the
    last row - the very thing the change exists to stop."""
    sheets = _shown_as_us_dates(newest_first_sheet())
    assert [row[0] for row in _body(sheets)] == [
        "9/20/2026 09:00:00", "9/18/2026 09:00:00", "9/16/2026 09:00:00"]
    before = {row[8]: row for row in _body(sheets)}

    written = sheet_writer.write_rows(
        SID, [_agent("old", "2026-06-30 12:00"), _agent("gap", "2026-09-19 12:00"),
              _agent("new", "2026-09-29 12:00")], svc=sheets)

    assert written.new_rows[2] == 2, f"today's mail was put on row {written.new_rows[2]}"
    assert _ids(sheets) == ["new", "c", "gap", "b", "a", "old"]
    _her_cells_are_on_their_own_messages(sheets, before)
    assert {row[8]: row[0] for row in _body(sheets)}["c"] == "9/20/2026 09:00:00", \
        "her cells are read, never rewritten"


def test_the_check_the_sort_and_the_placement_agree_on_a_column_of_real_dates():
    sheets = _shown_as_us_dates(split_sheet())

    assert _check_as_a_poll(sheets).ordering == sheet_writer.ORDER_APPLIED
    order = _ids(sheets)
    assert order[:5] == ["n4", "n3", "n2", "n1", "n0"] and order[-1] == "b7"

    sheet_writer.write_rows(
        SID, [_agent("today", "2026-09-29 10:15"), _agent("gap", "2026-09-18 12:00")], svc=sheets)
    assert _ids(sheets) == ["today", "n4", "n3", "n2", "n1", "n0", "gap", *order[5:]]
    # The agent's own text among her real dates: placed by the same rule, and
    # by that rule the tab is in order.
    column = sheet_writer._date_column(SID, sheets)
    assert sheet_layout.first_out_of_order(column) is None
    assert {type(cell).__name__ for cell in column[1:]} == {"str", "float"}


def test_a_message_id_she_turned_into_a_number_is_still_found_and_not_written_twice():
    sheets = newest_first_sheet()
    real_read = sheets._read

    def read(a1, render="FORMATTED_VALUE"):
        out = real_read(a1, render)
        if a1 == "Inbox!I:I" and render == "UNFORMATTED_VALUE":
            out["values"][2] = [1992837465001234.0]
        return out

    sheets._read = read
    sheets.put("Inbox", 2, 8, "1992837465001234")

    written = sheet_writer.write_rows(
        SID, [_agent("1992837465001234", "2026-09-18 09:00")], svc=sheets)

    assert written.new_rows == [3] and len(_body(sheets)) == 3


# --------------------------------------------------------------------------- #
# Pinned 2026-10-19: the shared retry under a fire's deadline. Without one
# (every caller outside a fire, Marketing Research included) it is what it
# was: three attempts, 1s + 3s. Inside ``within_deadline`` it never starts an
# attempt that could not finish — the 30s socket deadline plus the wait —
# before the fire's share of the cron budget ends.
# --------------------------------------------------------------------------- #

class _Failing:
    def __init__(self, error: Exception):
        self.error, self.executes = error, 0

    def execute(self):
        self.executes += 1
        raise self.error


@pytest.fixture()
def retry_clock(monkeypatch):
    from app.services import google_http

    clock = {"t": 1000.0}
    monkeypatch.setattr(google_http.time, "monotonic", lambda: clock["t"])
    return clock


def test_without_a_fire_deadline_the_retry_is_what_it_was(retry_clock):
    assert sheet_writer.current_deadline() is None
    req = _Failing(TimeoutError("timed out"))
    with pytest.raises(sheet_writer.SheetsUnreachable, match=re.escape("failed after 3 attempts (timed out)")) as caught:
        sheet_writer._run(req, what="id column read")
    assert req.executes == 3 and isinstance(caught.value, SheetsUnavailable)
    assert "stopped" not in str(caught.value)


def test_a_fire_deadline_stops_the_retry_before_an_attempt_that_cannot_finish(retry_clock):
    # 20s left: a 1s wait plus a 30s socket deadline does not fit — one
    # attempt, the same class the fire already maps, and an honest count.
    req = _Failing(TimeoutError("timed out"))
    with sheet_writer.within_deadline(retry_clock["t"] + 20.0):
        with pytest.raises(sheet_writer.SheetsUnreachable) as caught:
            sheet_writer._run(req, what="id column read")
    assert req.executes == 1
    assert str(caught.value) == "Sheets id column read failed after 1 attempt (timed out; stopped before the fire's deadline)"
    assert isinstance(caught.value, SheetsUnavailable)
    # 100s left: every attempt fits, exactly as without a deadline.
    req = _Failing(_http_error(503))
    with sheet_writer.within_deadline(retry_clock["t"] + 100.0):
        with pytest.raises(sheet_writer.SheetsUnreachable, match=re.escape("failed after 3 attempts (HTTP 503)")):
            sheet_writer._run(req, what="layout")
    assert req.executes == 3
    assert sheet_writer.current_deadline() is None, "the scope ends with the block"


def test_a_refusal_under_a_deadline_is_still_a_refusal_and_never_unreachable(retry_clock):
    req = _Failing(_http_error(403))
    with sheet_writer.within_deadline(retry_clock["t"] + 5.0):
        with pytest.raises(sheet_writer.SheetsRefused) as caught:
            sheet_writer._run(req, what="id column read")
    assert req.executes == 1 and caught.value.status == 403
    assert not isinstance(caught.value, sheet_writer.SheetsUnreachable)


def test_the_drive_check_is_bounded_by_the_same_deadline_with_its_own_socket_timeout(retry_clock):
    req = _Failing(TimeoutError("timed out"))
    with sheet_writer.within_deadline(retry_clock["t"] + sheet_writer.DRIVE_TIMEOUT_SECONDS + 0.5):
        with pytest.raises(sheet_writer.SheetsUnreachable, match=re.escape("Drive permissions failed after 1 attempt")):
            sheet_writer._run(req, what="permissions", service="Drive")
    assert req.executes == 1


# --------------------------------------------------------------------------- #
# The Dashboard tab — made whole, found by its marker, repaired hourly
# --------------------------------------------------------------------------- #

def _dashboard_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == dashboard.MARKER_KEY]


def _board_cell(sheets: FakeSheets, cell: tuple[int, int], tab: str = dashboard.DASHBOARD_TAB):
    col, row = cell
    return sheets.cell(tab, row - 1, col - 1)


def test_a_fresh_sheet_gets_the_whole_dashboard_in_one_atomic_batch_leftmost_and_marked():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets)

    assert (done.dashboard, done.dashboard_sheet_id, done.dashboard_created) == (
        dashboard.OURS, dashboard.PREFERRED_SHEET_ID, True)
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    assert board == dashboard.PREFERRED_SHEET_ID and sheets.index[board] == 0, "leftmost"
    assert sheets.names().count("batchUpdate:dashboard") == 1, "one batch, the tab with everything on it"
    assert [m["metadataValue"] for m in _dashboard_markers(sheets)] == [str(board)]
    assert [m["metadataValue"] for m in sheets.metadata if m["metadataKey"] == dashboard.FORMAT_KEY] == ["1"]
    assert [m["metadataValue"] for m in format_markers(sheets)] == [sheet_style.FORMAT_VERSION] == ["2"], \
        "the Inbox look is not re-versioned for the Dashboard"
    assert sheets.charts[board] == [dashboard.CHART_DAILY_ID, dashboard.CHART_KINDS_ID]
    assert sheets.protected[board] == [dashboard.PROTECTED_RANGE_ID]
    assert sheets.hidden_by_tab[board] == set(range(6, 17)), "G..Q hidden"
    assert sheets.hidden == {COL_MESSAGE_ID - 1}, "Inbox's own hidden column untouched"
    wanted = dashboard.formula_cells(
        inbox_id=sheets.tabs["Inbox"], upcoming_id=sheets.tabs["Upcoming"],
        worktree_id=sheets.tabs["Worktree"],
    )
    for cell, want in wanted.items():
        assert want.matches(_board_cell(sheets, cell)), cell
    assert _board_cell(sheets, dashboard.TITLE) == "What needs you today"


def test_an_hourly_check_on_a_healthy_dashboard_reads_it_in_the_header_read_and_writes_nothing():
    sheets = current_sheet()
    done = sheet_writer.setup(SID, svc=sheets)
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"], \
        "no call of the Dashboard's own: its formulas ride in the header read"
    read = next(kw for name, kw in sheets.calls if name == "values.batchGet")
    assert read["ranges"][-1] == "'Dashboard'!A1:Q70" and read["valueRenderOption"] == "FORMULA"
    assert (done.dashboard, done.dashboard_created) == (dashboard.OURS, False)


def test_a_tab_she_named_dashboard_is_hers_and_is_never_read_or_written():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Dashboard": 3})
    sheets.put("Dashboard", 0, 0, "her own numbers")
    before = copy.deepcopy(sheets.grid["Dashboard"])
    check = _check(sheets)
    assert check.status == "ok" and check.dashboard == dashboard.CLAIMED and check.dashboard_sheet_id is None
    assert sheets.grid["Dashboard"] == before and not _dashboard_markers(sheets)
    assert "batchUpdate:dashboard" not in sheets.names() and "batchUpdate:repair" not in sheets.names()
    read = next(kw for name, kw in sheets.calls if name == "values.batchGet")
    assert not any("Dashboard" in r for r in read["ranges"]), "not even read"
    assert sheets.rules.get(3) is None and not sheets.charts.get(3)


def test_the_marker_beats_the_title_a_renamed_dashboard_is_still_ours_and_only_its_broken_cell_is_rewritten():
    sheets = current_sheet()
    sheets.rename_tab(dashboard.DASHBOARD_TAB, "Her name for it")
    board = sheets.tabs["Her name for it"]
    sheets.put("Her name for it", 7, 6, "=IFERROR(MAX(0,COUNTA(#REF!)-1),0)")  # G8
    sheets.calls.clear()

    done = sheet_writer.setup(SID, svc=sheets)

    assert (done.dashboard, done.dashboard_sheet_id, done.dashboard_created) == (dashboard.OURS, board, False)
    assert dashboard.DASHBOARD_TAB not in sheets.tabs, "no second tab, and the name she gave it stays"
    read = next(kw for name, kw in sheets.calls if name == "values.batchGet")
    assert read["ranges"][-1] == "'Her name for it'!A1:Q70"
    (repair,) = [kw for name, kw in sheets.calls if name == "batchUpdate:repair"]
    (request,) = repair["body"]["requests"]
    assert request["updateCells"]["start"] == {"sheetId": board, "rowIndex": 7, "columnIndex": 6}
    assert _board_cell(sheets, dashboard.EMAILS_ON_SHEET, "Her name for it") == \
        "=IFERROR(MAX(0,COUNTA(Inbox!I:I)-1),0)"


def test_a_deleted_dashboard_is_made_again_on_the_next_check_with_one_fresh_marker():
    sheets = current_sheet()
    sheets.delete_tab(dashboard.DASHBOARD_TAB)
    done = sheet_writer.setup(SID, svc=sheets)
    assert done.dashboard == dashboard.OURS and done.dashboard_created is True
    assert dashboard.DASHBOARD_TAB in sheets.tabs
    assert [m["metadataValue"] for m in _dashboard_markers(sheets)] == [str(done.dashboard_sheet_id)], \
        "the stale marker is replaced, not joined"
    assert len(sheets.charts[done.dashboard_sheet_id]) == 2


def test_an_inbox_under_a_new_id_has_every_formula_that_reads_it_entered_again_and_the_ids_recorded():
    """The tab came back under another id (made again by an earlier check, or
    by her): its #gid= link is rewritten because its text differs, and every
    formula that reads Inbox is entered again although its text does not —
    a formula keeps its text when its tab is deleted but stays bound to the
    dead one (throwaway sheet, 2026-12-02). Then the record of which ids the
    formulas were entered against says 4242, and the next check is quiet."""
    sheets = current_sheet()
    sheets.tabs["Inbox"] = 4242
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert _board_cell(sheets, (5, 15)) == '=HYPERLINK("#gid=4242","Open Inbox")'
    wanted = dashboard.formula_cells(inbox_id=4242, upcoming_id=sheets.tabs["Upcoming"],
                                     worktree_id=sheets.tabs["Worktree"])
    reads_inbox = {cell for cell, want in wanted.items() if dashboard.reads_tab(want, "Inbox")}
    assert _repaired_cells(sheets) == reads_inbox | {(5, 15)}, "Inbox's readers and its link, no others"
    (wired,) = [m for m in sheets.metadata if m["metadataKey"] == dashboard.WIRED_KEY]
    assert wired["metadataValue"] == (
        f"inbox=4242;upcoming={sheets.tabs['Upcoming']};worktree={sheets.tabs['Worktree']}")
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert "batchUpdate:repair" not in sheets.names()


def test_a_worktree_of_hers_leaves_the_dashboard_reading_nothing_of_it():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Worktree": 3})
    sheets.put("Worktree", 1, 2, "Overdue reply")
    done = sheet_writer.setup(SID, svc=sheets)
    assert done.worktree == sheet_writer.WORKTREE_CLAIMED and done.dashboard == dashboard.OURS
    grid = sheets.grid[dashboard.DASHBOARD_TAB]
    assert not any("Worktree!" in str(cell) for row in grid for cell in row)
    assert _board_cell(sheets, (4, 12)) == "Unavailable: your sheet has its own Worktree tab"


def test_with_the_dashboard_switched_off_nothing_new_is_made_or_repaired_and_nothing_is_removed(monkeypatch):
    monkeypatch.setenv("INBOX_DASHBOARD", "0")
    fresh = FakeSheets()
    assert sheet_writer.setup(SID, svc=fresh).dashboard == dashboard.OFF
    assert dashboard.DASHBOARD_TAB not in fresh.tabs and "batchUpdate:dashboard" not in fresh.names()

    monkeypatch.delenv("INBOX_DASHBOARD")
    sheets = current_sheet()
    sheets.put(dashboard.DASHBOARD_TAB, 7, 6, "=BROKEN()")
    monkeypatch.setenv("INBOX_DASHBOARD", "off")
    done = sheet_writer.setup(SID, svc=sheets)
    assert (done.dashboard, done.dashboard_sheet_id) == (dashboard.OURS, sheets.tabs[dashboard.DASHBOARD_TAB]), \
        "an existing tab of the agent's is still reported, so a plan can still reach it"
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"], "not read, not repaired"
    assert _board_cell(sheets, dashboard.EMAILS_ON_SHEET) == "=BROKEN()"


def test_a_refused_creation_leaves_no_tab_and_no_marker_and_rows_still_flow():
    sheets = FakeSheets()
    sheets.fail["batchUpdate:dashboard"] = _http_error(400, "Invalid requests[150].addChart: bad")
    check = _check(sheets)
    assert check.status == "ok" and check.dashboard == dashboard.FAILED
    assert dashboard.DASHBOARD_TAB not in sheets.tabs and not _dashboard_markers(sheets)
    assert sheet_writer.write_rows(
        SID, [["2026-09-17 10:05", "f", "s", "c", "sum", "act", "", "l", "m1"]], svc=sheets
    ).new_rows == [2]
    del sheets.fail["batchUpdate:dashboard"]
    assert _check(sheets).dashboard_created is True, "the next check makes it"


def test_an_atomic_refusal_inside_the_creation_batch_rolls_the_whole_tab_back():
    """A chart id taken by an object the id read did not see: Sheets refuses
    the batch, and none of it — not the tab, not a marker — is left."""
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.charts = {2: [dashboard.CHART_DAILY_ID]}
    real_get = sheets._get

    def blind_get(**kw):  # the id read misses the chart her Upcoming tab holds
        if kw.get("fields") == sheet_writer._DASHBOARD_IDS_FIELDS:
            sheets.calls.append(("get", kw))
            return _Req({"sheets": []})
        return real_get(**kw)

    sheets._get = blind_get
    assert sheet_writer.setup(SID, svc=sheets).dashboard == dashboard.FAILED
    assert dashboard.DASHBOARD_TAB not in sheets.tabs and not _dashboard_markers(sheets)
    assert sheets.charts == {2: [dashboard.CHART_DAILY_ID]}


def test_a_chart_id_she_already_uses_does_not_block_creation():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.charts = {2: [dashboard.CHART_DAILY_ID]}
    sheets.protected = {1: [dashboard.PROTECTED_RANGE_ID]}
    done = sheet_writer.setup(SID, svc=sheets)
    assert done.dashboard_created is True
    daily, kinds = sheets.charts[done.dashboard_sheet_id]
    assert daily != dashboard.CHART_DAILY_ID and kinds == dashboard.CHART_KINDS_ID
    assert sheets.protected[done.dashboard_sheet_id] != [dashboard.PROTECTED_RANGE_ID]


def test_a_creation_whose_reply_was_lost_is_found_by_its_marker_and_not_sent_again():
    sheets = FakeSheets()
    real = sheets._batch_update

    def applied_but_unanswered(**kw):
        req = real(**kw)
        if sheets.calls[-1][0] != "batchUpdate:dashboard":
            return req
        req.execute()
        return _Req(error=TimeoutError("timed out"))

    sheets._batch_update = applied_but_unanswered
    done = sheet_writer.setup(SID, svc=sheets)
    assert done.dashboard == dashboard.OURS and done.dashboard_created is True
    assert sheets.names().count("batchUpdate:dashboard") == 1, "sent once"


def test_a_dashboard_whose_look_is_of_another_version_is_restyled_once_without_new_charts():
    sheets = current_sheet()
    for entry in sheets.metadata:
        if entry["metadataKey"] == dashboard.FORMAT_KEY:
            entry["metadataValue"] = "0"
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    rules_before = len(sheets.rules[board])
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert sheets.names().count("batchUpdate:dashboard") == 1
    assert len(sheets.rules[board]) == rules_before, "replaced, not doubled"
    assert len(sheets.charts[board]) == 2
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert "batchUpdate:dashboard" not in sheets.names(), "once per version"


def test_the_spreadsheets_own_time_zone_is_reported_by_the_check():
    sheets = FakeSheets()
    sheets.time_zone = "America/New_York"
    assert _check(sheets).time_zone == "America/New_York"
    assert _check(FakeSheets()).time_zone == ""


def test_the_plan_is_one_text_only_batch_on_the_dashboard_and_waits_on_the_lease():
    sheets = current_sheet()
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    lease = _Lease(sheets)
    row = dashboard.PlanRow("Reply", "=HYPERLINK(\"http://evil\",\"x\")", "overdue reply, 5 days",
                            sheet_layout.message_link("m1"))
    requests = dashboard.plan_requests(board, date_iso="2026-12-02", state="ok",
                                       headline="1 thing for today.", notice="", rows=[row])
    sheet_writer.write_plan(SID, requests, svc=sheets, hold=lease)

    assert sheets.names() == ["batchUpdate:plan"]
    assert lease.asked == [(f"cover {sheet_writer.RETRIED_COVER_SECONDS:g}", 0)], "before the send"
    assert _board_cell(sheets, (3, 4)) == "=HYPERLINK(\"http://evil\",\"x\")", "stored as text, never run"
    assert _board_cell(sheets, (5, 4)) == "Open email"
    assert sheets.runs[(dashboard.DASHBOARD_TAB, 3, 4)][0]["format"]["link"]["uri"] == \
        sheet_layout.message_link("m1")
    assert _board_cell(sheets, dashboard.PLAN_DATE) == "2026-12-02"


def test_the_plan_writer_refuses_a_formula_before_anything_is_sent():
    sheets = current_sheet()
    bad = [{"updateCells": {"start": {"sheetId": 1, "rowIndex": 3, "columnIndex": 1},
                            "rows": [{"values": [{"userEnteredValue": {"formulaValue": "=1"}}]}],
                            "fields": "userEnteredValue"}}]
    with pytest.raises(ValueError, match="text only"):
        sheet_writer.write_plan(SID, bad, svc=sheets)
    assert sheets.calls == []


def test_a_plan_aimed_at_a_deleted_dashboard_is_refused_and_lands_nowhere_else():
    sheets = current_sheet()
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    sheets.delete_tab(dashboard.DASHBOARD_TAB)
    sheets.tabs["Dashboard"] = 7  # she made her own in its place
    sheets.grid["Dashboard"] = [["hers"]]
    with pytest.raises(sheet_writer.SheetsRefused):
        sheet_writer.write_plan(SID, dashboard.notice_requests(board, "x"), svc=sheets)
    assert sheets.grid["Dashboard"] == [["hers"]]


# --------------------------------------------------------------------------- #
# Adversarial pass, 2026-12-02 — defects reproduced live on the throwaway sheet
# --------------------------------------------------------------------------- #

def _repaired_cells(sheets: FakeSheets) -> set[tuple[int, int]]:
    """``(column, row)`` of every Dashboard cell the hourly repair rewrote."""
    out: set[tuple[int, int]] = set()
    for name, kw in sheets.calls:
        if name != "batchUpdate:repair":
            continue
        for request in kw["body"]["requests"]:
            start = (request.get("updateCells") or {}).get("start")
            if start:
                out.add((start["columnIndex"] + 1, start["rowIndex"] + 1))
    return out


def _formulas_reading(tab: str, *, inbox_id: int, upcoming_id: int, worktree_id: int) -> set[tuple[int, int]]:
    wanted = dashboard.formula_cells(inbox_id=inbox_id, upcoming_id=upcoming_id, worktree_id=worktree_id)
    return {cell for cell, want in wanted.items() if want.kind == dashboard.FORMULA and f"{tab}!" in str(want.value)}


def test_every_formula_reading_a_deleted_inbox_is_re_entered_when_set_up_makes_the_tab_again():
    """DEFECT (live, throwaway sheet 2026-12-02). When a tab a formula reads is
    deleted, Sheets does NOT turn the formula's text into ``#REF!``: a FORMULA
    read still answers ``=IFERROR(MAX(0,COUNTA(Inbox!I:I)-1),0)``, but the
    cell stays bound to the dead tab — a new tab of the same name is not
    picked up, only re-entering the formula re-binds it. The hourly repair
    compares TEXT, so after set-up re-made Inbox it rewrote only the #gid=
    link (E15) and left G8/B13/B14/D13/D14/M2/P2/Q2/G60 dead: with 22 rows on
    the restored Inbox the tab read G8=0, "Fills in as emails arrive" and
    "0 emails in the last 7 days" through every later hourly check, until a
    same-text rewrite of the cells brought back G8=22, B13=1, B15=7.

    (``test_a_deleted_and_remade_inbox_tab_is_relinked_by_the_hourly_repair``
    asserts exactly this defect — one rewritten request — and has to change
    with the fix.)"""
    sheets = current_sheet()
    sheets.delete_tab("Inbox")  # she deleted it; this set-up makes it again under a new id
    sheet_writer.setup(SID, svc=sheets)
    reads_inbox = _formulas_reading(
        "Inbox", inbox_id=sheets.tabs["Inbox"], upcoming_id=sheets.tabs["Upcoming"],
        worktree_id=sheets.tabs["Worktree"],
    )
    assert reads_inbox, "the Dashboard reads Inbox"
    still_dead = sorted(reads_inbox - _repaired_cells(sheets))
    assert not still_dead, (
        f"left bound to the deleted Inbox (same text, dead reference): "
        f"{[dashboard.a1(c) for c in still_dead]}"
    )


def test_every_formula_reading_a_deleted_worktree_is_re_entered_when_set_up_makes_the_tab_again():
    """DEFECT (live, throwaway sheet 2026-12-02), the Worktree side of the one
    above — and the worse one, because it reads as an all-clear: with B12
    bound to the dead Worktree, B12 is blank, G9 is 0, and D12 and the
    waiting table say "No one is waiting on a reply from you" while the
    re-made Worktree (refilled within the hour) lists threads waiting on her.
    Live, after set-up re-made the Worktree, only E12 and B24 (the #gid=
    links) were rewritten."""
    sheets = current_sheet()
    sheets.delete_tab("Worktree")
    sheet_writer.setup(SID, svc=sheets)
    reads_worktree = _formulas_reading(
        "Worktree", inbox_id=sheets.tabs["Inbox"], upcoming_id=sheets.tabs["Upcoming"],
        worktree_id=sheets.tabs["Worktree"],
    )
    assert reads_worktree, "the Dashboard reads Worktree"
    still_dead = sorted(reads_worktree - _repaired_cells(sheets))
    assert not still_dead, (
        f"left bound to the deleted Worktree (same text, dead reference): "
        f"{[dashboard.a1(c) for c in still_dead]}"
    )


@pytest.mark.parametrize("hers", ["dashboard", "DASHBOARD"])
def test_a_tab_she_named_dashboard_in_another_case_is_hers_and_no_creation_is_tried(hers):
    """DEFECT (live, throwaway sheet 2026-12-02): Sheets keeps tab titles unique
    case-insensitively — addSheet "dashboard" and "DASHBOARD" were refused
    while "Dashboard" existed. ``dashboard.standing`` matches the title
    exactly, so a tab of hers called "dashboard" reads as no tab at all: every
    hourly check sends the whole creation batch, Sheets refuses it, the
    connection records ``failed`` (no panel sentence), and that repeats for as
    long as her tab exists. It is her tab under the spec's own rule and should
    be ``claimed``, with nothing sent."""
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, hers: 3})
    check = _check(sheets)
    assert check.status == "ok"
    assert check.dashboard == dashboard.CLAIMED, f"got {check.dashboard!r}: a creation was tried and refused"
    assert "batchUpdate:dashboard" not in sheets.names(), "no creation batch for a sheet that cannot take one"


def test_an_hourly_check_on_a_semicolon_locale_sheet_never_rewrites_working_formulas_into_errors():
    """DEFECT (live, throwaway sheet 2026-12-02). Under a locale whose argument
    separator is ';' (de_DE), a FORMULA read answers the Dashboard's working
    formulas with semicolons — G8 read back as
    ``=IFERROR(MAX(0;COUNTA(Inbox!I:I)-1);0)``. The repair compares that with
    its comma text, finds every formula "different", and re-enters them with
    commas, which de_DE cannot parse: the next read showed ``#ERROR!`` in G8,
    B12:B14 and D12:D14. The stored text then matches, so no later check
    repairs it — not even after the locale went back to en_US (still
    ``#ERROR!`` until the cells were re-entered by hand). A Dashboard that
    worked is destroyed by the hourly check. (Creation on such a sheet is
    refused outright: requests[169].addConditionalFormatRule "Invalid
    ConditionValue" for the comma CUSTOM_FORMULA — so it fails every hour.)
    The same rewrite turned Upcoming!A2 into ``#ERROR!`` (pre-existing)."""
    sheets = current_sheet()
    sheets.locale = "de_DE"
    board = dashboard.DASHBOARD_TAB
    read_back = {  # exactly as the throwaway sheet answered under de_DE
        dashboard.EMAILS_ON_SHEET: "=IFERROR(MAX(0;COUNTA(Inbox!I:I)-1);0)",
        (2, 15): '=IFERROR(SUM(M25:M31);"")',
    }
    for (col, row), text in read_back.items():
        sheets.put(board, row - 1, col - 1, text)
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    rewritten = sorted(dashboard.a1(c) for c in _repaired_cells(sheets) & set(read_back))
    assert not rewritten, f"working de_DE formulas re-entered with commas (they become #ERROR!): {rewritten}"


# --------------------------------------------------------------------------- #
# Fixes after the adversarial pass
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("hers", ["worktree", "WORKTREE"])
def test_a_tab_she_named_worktree_in_another_case_is_hers_and_her_mail_still_flows(hers):
    """Before: no exact "Worktree" → set-up asked for one → Sheets refused it
    beside her "worktree" → the whole check raised and no mail was written."""
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, hers: 3})
    sheets.put(hers, 0, 0, "her own list")
    check = _check(sheets)
    assert check.status == "ok" and check.worktree == sheet_writer.WORKTREE_CLAIMED
    assert "Worktree" not in sheets.tabs and sheets.grid[hers] == [["her own list"]]
    assert sheet_writer.write_rows(
        SID, [["2026-09-17 10:05", "f", "s", "c", "sum", "act", "", "l", "m1"]], svc=sheets
    ).new_rows == [2]


def test_a_new_sheet_in_a_semicolon_locale_gets_no_dashboard_and_says_why():
    sheets = FakeSheets()
    sheets.locale = "de_DE"
    check = _check(sheets)
    assert check.status == "ok" and check.dashboard == dashboard.UNSUPPORTED_LOCALE
    assert dashboard.DASHBOARD_TAB not in sheets.tabs and "batchUpdate:dashboard" not in sheets.names()
    sheets.locale = "en_GB"
    assert _check(sheets).dashboard_created is True, "a comma locale gets it on the next check"


def test_the_upcoming_view_is_entered_again_when_its_inbox_was_made_again():
    sheets = current_sheet()
    sheets.delete_tab("Inbox")
    sheet_writer.setup(SID, svc=sheets)
    formula = [kw for name, kw in sheets.calls if name == "values.update" and kw["range"] == "Upcoming!A2"]
    assert len(formula) == 1, "same text, but bound to the deleted Inbox until entered again"
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert "values.update" not in sheets.names()


def test_the_upcoming_view_shown_with_semicolons_is_not_rewritten():
    sheets = current_sheet()
    sheets.put("Upcoming", 1, 0, dashboard.commas(UPCOMING_FORMULA).replace(", ", "; ").replace(",", ";"))
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert "values.update" not in sheets.names()


def test_an_older_upcoming_view_shown_with_semicolons_keeps_working_and_is_not_re_entered():
    """A view Sheets hands back with ";" was parsed under a ";" locale and
    works there; entering the comma text over it turns it into ``#ERROR!``
    for good (throwaway sheet, 2026-12-02). When the wanted formula changes
    (the Looks-done condition, 2026-12-09) such a view is left as it is —
    still listing deadlines, without the new condition — while the same
    older view with commas is rewritten (above), and one whose Inbox was
    made again (bound to the dead tab, broken already) is entered too."""
    shown = PRE_LOOKS_DONE_FORMULA.replace(", ", "; ").replace(",", ";")
    assert dashboard.commas(shown) != shown and not sheet_layout.same_formula(dashboard.commas(shown))
    sheets = current_sheet()
    sheets.locale = "de_DE"
    sheets.put("Upcoming", 1, 0, shown)
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert "values.update" not in sheets.names() and sheets.cell("Upcoming", 1, 0) == shown

    sheets.put("Upcoming", 1, 0, shown)
    sheets.delete_tab("Inbox")
    sheet_writer.setup(SID, svc=sheets)
    assert sheets.cell("Upcoming", 1, 0) == UPCOMING_FORMULA, "re-entered: the old one reads a dead tab"


def test_the_disconnect_notice_is_sent_on_a_client_with_a_short_socket_deadline(monkeypatch):
    sheets = current_sheet()
    built = []
    monkeypatch.setattr(sheet_writer, "service", lambda timeout=sheet_writer.SHEETS_TIMEOUT_SECONDS: (
        built.append(timeout), sheets)[1])
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    sheet_writer.write_plan(SID, dashboard.notice_requests(board, "x"), timeout=5.0)
    assert built == [5.0]
    sheet_writer.write_plan(SID, dashboard.notice_requests(board, "y"))
    assert built == [5.0, sheet_writer.SHEETS_TIMEOUT_SECONDS]


def test_the_upcoming_view_is_entered_again_when_inbox_is_under_another_id_than_the_one_recorded():
    """Made again by a check that then failed, or by her: this pass did not
    make it, so the recorded id is what tells."""
    sheets = current_sheet()
    sheets.tabs["Inbox"] = 4242
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert [kw["range"] for name, kw in sheets.calls if name == "values.update"] == ["Upcoming!A2"]
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets)
    assert "values.update" not in sheets.names(), "once"


# --------------------------------------------------------------------------- #
# A defect of ours in the Dashboard never fails the check: rows still land
# --------------------------------------------------------------------------- #

def _defect(*args, **kwargs):
    raise KeyError("a field the Dashboard did not expect")


def _rows_still_land(sheets: FakeSheets) -> None:
    assert sheet_writer.write_rows(
        SID, [["2026-09-17 10:05", "f", "s", "c", "sum", "act", "", "l", "m1"]], svc=sheets
    ).new_rows == [2]


@pytest.mark.parametrize("broken", [
    "standing", "comma_locale", "wired_ids", "formula_cells", "free_sheet_id", "creation_requests",
])
def test_an_unexpected_error_while_making_the_dashboard_is_a_failed_dashboard_not_a_failed_check(
    broken, monkeypatch, caplog,
):
    sheets = FakeSheets()
    with monkeypatch.context() as patch, caplog.at_level(logging.ERROR):
        patch.setattr(dashboard, broken, _defect)
        check = _check(sheets)
    assert check.status == "ok" and check.worktree == sheet_writer.WORKTREE_OURS
    assert (check.dashboard, check.dashboard_sheet_id, check.dashboard_created) == (dashboard.FAILED, None, False)
    assert dashboard.DASHBOARD_TAB not in sheets.tabs and not _dashboard_markers(sheets)
    assert sheets.cell("Upcoming", 1, 0) == UPCOMING_FORMULA, "the rest of set-up is whole"
    assert [r for r in caplog.records if r.exc_info], "logged with its trace"
    _rows_still_land(sheets)
    assert _check(sheets).dashboard_created is True, "the next check makes it"


@pytest.mark.parametrize("broken", [
    "comma_locale", "wired_ids", "quote_tab", "formula_cells", "rewired_tabs", "repair_requests", "is_styled",
])
def test_an_unexpected_error_while_repairing_the_dashboard_leaves_it_ours_and_the_check_ok(
    broken, monkeypatch, caplog,
):
    sheets = current_sheet()
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    col, row = dashboard.EMAILS_ON_SHEET
    sheets.put(dashboard.DASHBOARD_TAB, row - 1, col - 1, "=BROKEN()")
    with monkeypatch.context() as patch, caplog.at_level(logging.ERROR):
        patch.setattr(dashboard, broken, _defect)
        check = _check(sheets)
    assert check.status == "ok"
    assert (check.dashboard, check.dashboard_sheet_id, check.dashboard_created) == (dashboard.OURS, board, False), \
        "as for a repair Sheets refused: the plan is still written to it"
    assert _board_cell(sheets, dashboard.EMAILS_ON_SHEET) == "=BROKEN()"
    assert [r for r in caplog.records if r.exc_info], "logged with its trace"
    _rows_still_land(sheets)
    _check(sheets)
    assert _board_cell(sheets, dashboard.EMAILS_ON_SHEET) != "=BROKEN()", "the next check repairs it"


def test_a_dashboard_range_sheets_will_not_read_is_dropped_from_the_shared_read_not_the_check():
    """The Dashboard's cells ride in the read of the Inbox's own header, and
    Sheets refuses the whole read for one range it cannot parse."""
    sheets = current_sheet()
    board = sheets.tabs[dashboard.DASHBOARD_TAB]
    real = sheets._values_batch_get

    def refuses_the_dashboard(**kw):
        if any("Dashboard" in a1 for a1 in kw["ranges"]):
            sheets.calls.append(("values.batchGet", kw))
            return _Req(error=_http_error(400, "Unable to parse range: 'Dashboard'!A1:Q70"))
        return real(**kw)

    sheets._values_batch_get = refuses_the_dashboard
    check = _check(sheets)
    assert check.status == "ok" and (check.dashboard, check.dashboard_sheet_id) == (dashboard.OURS, board)
    assert sheets.names() == ["get", "values.batchGet", "values.batchGet", "batchUpdate:layout"], \
        "read again without it, and nothing is repaired from cells that were not read"
    _rows_still_land(sheets)


def test_what_belongs_to_the_inbox_still_fails_the_check(monkeypatch):
    sheets = current_sheet()
    sheets.fail["values.batchGet"] = _http_error(400, "Unable to parse range: Inbox!A1:Z1")
    with pytest.raises(sheet_writer.SheetsRefused):
        _check(sheets)
    sheets.fail["values.batchGet"] = _http_error(403)
    assert _check(sheets).status == "not_editable"
    del sheets.fail["values.batchGet"]
    monkeypatch.setattr(sheet_writer, "_layout_requests", _defect)
    with pytest.raises(KeyError):
        _check(sheets)


# --------------------------------------------------------------------------- #
# The focus tabs (v2, S1) — made whole once, found by their marker, written
# together with the Worktree in one batch, and never anywhere near Inbox
# --------------------------------------------------------------------------- #

ACT = focus_tabs.ACT
WANTED = (ACT.key,)


def _focus_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == ACT.marker_key]


def _focus(done) -> sheet_writer.FocusResult:
    (result,) = done.focus
    return result


def _inbox_shape(sheets: FakeSheets) -> tuple:
    """Everything of the Inbox tab a new tab must leave exactly as it was."""
    inbox = sheets.tabs["Inbox"]
    return copy.deepcopy((
        sheets.grid["Inbox"], inbox, sheets.hidden, sheets.dropdowns, sheets.rules.get(inbox),
        sheets.bandings.get(inbox), sheets.merges, sheets.hidden_rows, sheets.filtered_rows,
        sheets.protected.get(inbox), sheets.charts.get(inbox),
    ))


def test_unless_asked_for_set_up_makes_no_focus_tab_and_says_nothing_of_one():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets)
    assert done.focus == () and ACT.title not in sheets.tabs and not _focus_markers(sheets)
    assert "batchUpdate:focus" not in sheets.names()
    assert _check(current_sheet()).focus == ()


def test_a_focus_tab_is_made_once_in_one_batch_right_of_the_dashboard_and_marked():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)

    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.OURS, 712200, created=True)
    tab = sheets.tabs["Act within 3 days"]
    assert tab == ACT.preferred_sheet_id == 712200
    assert sheets.names().count("batchUpdate:focus") == 1, "one batch, the tab with everything on it"
    assert sheets.index[tab] == sheets.index[sheets.tabs[dashboard.DASHBOARD_TAB]] + 1 == 1
    assert sheets.grids[tab] == [110, 7] and sheets.tab_colors[tab] == {"rgbColor": sheet_style.rgb("#1746A2")}
    assert [m["metadataValue"] for m in _focus_markers(sheets)] == ["712200"]
    assert len(sheets.protected[tab]) == 1
    assert sheets.row("Act within 3 days", 2, 7) == list(sheet_layout.FOCUS_HEADERS)
    assert sheets.cell("Act within 3 days", 0, 0) == "Getting your list ready."
    assert len(sheets.rules[tab]) == 5 and not any(sheet_style.is_agent_rule(r) for r in sheets.rules[tab])
    assert [m["metadataValue"] for m in format_markers(sheets)] == [sheet_style.FORMAT_VERSION] == ["2"], \
        "the Inbox look is not re-versioned for it"


def test_adding_the_tab_to_a_live_sheet_leaves_the_inbox_tab_exactly_as_it_was():
    sheets = _fill(current_sheet(), [_row("a", "2026-09-29 10:00", status="Done", notes="hers")])
    sheets.merges = [{"sheetId": 1, "startRowIndex": 5, "endRowIndex": 6, "startColumnIndex": 10, "endColumnIndex": 12}]
    sheets.filtered_rows = {1}
    before = _inbox_shape(sheets)
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done).created is True
    (kw,) = [kw for name, kw in sheets.calls if name == "batchUpdate:focus"]
    inbox = sheets.tabs["Inbox"]
    assert f"'sheetId': {inbox}" not in repr(kw["body"]["requests"]), "no request names the Inbox tab"
    assert _inbox_shape(sheets) == before
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout", "batchUpdate:focus"], \
        "no read of its own: the tab is decided on the metadata set-up already read"


def test_a_second_check_finds_the_tab_by_its_marker_and_costs_no_call():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.calls.clear()
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.OURS, 712200, created=False)
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"], "exactly a check without it"
    assert len(_focus_markers(sheets)) == 1 and list(sheets.tabs).count("Act within 3 days") == 1


def test_a_renamed_focus_tab_is_followed_and_no_second_one_is_made():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.rename_tab("Act within 3 days", "Do now")
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.OURS, 712200, created=False)
    assert "Act within 3 days" not in sheets.tabs and sheets.tabs["Do now"] == 712200


def test_a_focus_tab_she_deleted_is_never_made_again():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.delete_tab("Act within 3 days")
    sheets.calls.clear()
    for _ in range(2):
        done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
        assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.DELETED, None, created=False)
    assert "Act within 3 days" not in sheets.tabs and "batchUpdate:focus" not in sheets.names()
    assert [m["metadataValue"] for m in _focus_markers(sheets)] == ["712200"], "the marker is what remembers"


@pytest.mark.parametrize("hers", [
    "Act within 3 days", "ACT WITHIN 3 DAYS", "Act within 3 days ", "Act\u00a0within 3  days",
])
def test_a_tab_of_hers_with_the_same_title_is_claimed_and_nothing_is_created_or_written(hers):
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, hers: 9})
    sheets.put(hers, 0, 0, "her own list")
    before = copy.deepcopy(sheets.grid[hers])
    check = sheet_writer.check(SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), focus=WANTED)
    assert check.status == "ok" and check.focus == (sheet_writer.FocusResult("act", focus_tabs.CLAIMED),)
    assert sheets.grid[hers] == before and not _focus_markers(sheets)
    assert "batchUpdate:focus" not in sheets.names() and "batchUpdate:views" not in sheets.names()
    assert not sheets.rules.get(9) and not sheets.protected.get(9)


def test_without_a_dashboard_of_the_agents_the_tab_goes_leftmost():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Dashboard": 3})  # hers
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert done.dashboard == dashboard.CLAIMED and _focus(done).created is True
    assert sheets.index[sheets.tabs["Act within 3 days"]] == 0


def test_the_tab_sits_right_of_a_dashboard_she_moved():
    sheets = current_sheet()
    sheets.index[sheets.tabs[dashboard.DASHBOARD_TAB]] = 3
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert sheets.index[sheets.tabs["Act within 3 days"]] == 4


def test_a_sheet_id_another_tab_holds_is_stepped_over():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Her tab": 712200})
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done).sheet_id == 712201 == sheets.tabs["Act within 3 days"]
    assert [m["metadataValue"] for m in _focus_markers(sheets)] == ["712201"]


def test_a_refused_focus_creation_leaves_no_tab_and_no_marker_and_the_check_is_still_ok():
    sheets = FakeSheets()
    sheets.fail["batchUpdate:focus"] = _http_error(400, "Invalid requests[9].addConditionalFormatRule: bad")
    check = sheet_writer.check(SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), focus=WANTED)
    assert check.status == "ok" and check.focus == (sheet_writer.FocusResult("act", focus_tabs.FAILED),)
    assert "Act within 3 days" not in sheets.tabs and not _focus_markers(sheets)
    _rows_still_land(sheets)
    del sheets.fail["batchUpdate:focus"]
    assert _focus(sheet_writer.setup(SID, svc=sheets, focus=WANTED)).created is True, "the next check makes it"


def test_a_focus_creation_whose_reply_was_lost_is_found_by_its_marker_and_not_sent_again():
    sheets = FakeSheets()
    real = sheets._batch_update

    def applied_but_unanswered(**kw):
        req = real(**kw)
        if sheets.calls[-1][0] != "batchUpdate:focus":
            return req
        req.execute()
        return _Req(error=TimeoutError("timed out"))

    sheets._batch_update = applied_but_unanswered
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.OURS, 712200, created=True)
    assert sheets.names().count("batchUpdate:focus") == 1, "sent once"


def test_a_focus_creation_that_got_no_answer_and_did_not_land_is_failed_and_tried_next_check():
    sheets = FakeSheets()
    sheets.fail["batchUpdate:focus"] = TimeoutError("timed out")
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.FAILED)
    assert sheets.names().count("batchUpdate:focus") == 1, "never sent a second time on a guess"
    del sheets.fail["batchUpdate:focus"]
    assert _focus(sheet_writer.setup(SID, svc=sheets, focus=WANTED)).created is True


@pytest.mark.parametrize("broken", ["standing", "free_sheet_id", "creation_requests"])
def test_a_defect_of_ours_in_the_focus_step_costs_the_tab_and_never_the_check(broken, monkeypatch, caplog):
    sheets = FakeSheets()
    with monkeypatch.context() as patch, caplog.at_level(logging.ERROR):
        patch.setattr(focus_tabs, broken, _defect)
        check = sheet_writer.check(SID, caller_email=CALLER, svc=sheets, drive=FakeDrive(), focus=WANTED)
    assert check.status == "ok" and check.worktree == sheet_writer.WORKTREE_OURS
    assert check.dashboard == dashboard.OURS, "the Dashboard, made before it, is whole"
    assert check.focus == (sheet_writer.FocusResult("act", focus_tabs.FAILED),)
    assert "Act within 3 days" not in sheets.tabs and not _focus_markers(sheets)
    assert [r for r in caplog.records if r.exc_info], "logged with its trace"
    _rows_still_land(sheets)
    assert _focus(sheet_writer.setup(SID, svc=sheets, focus=WANTED)).created is True, "the next check makes it"


def test_a_key_set_up_does_not_know_is_ignored_not_fatal():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets, focus=("act", "no-such-tab"))
    assert [r.key for r in done.focus] == ["act"]


def test_a_grid_she_shrank_is_grown_back_at_the_hourly_check_and_a_whole_one_costs_nothing():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.grids[712200] = [40, 5]
    sheets.calls.clear()
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done).state == focus_tabs.OURS and sheets.grids[712200] == [110, 7]
    assert sheets.names().count("batchUpdate:focus-grid") == 1
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert "batchUpdate:focus-grid" not in sheets.names()

    sheets.grids[712200] = [40, 7]
    sheets.fail["batchUpdate:focus-grid"] = _http_error(400, "no")
    assert _focus(sheet_writer.setup(SID, svc=sheets, focus=WANTED)).state == focus_tabs.OURS, \
        "a refused repair is tried again next hour; the tab is still the agent's"


def _a_view(sheets: FakeSheets, *, stamp="Updated Tue 8 Dec at 3:40 pm (GMT+5:30)") -> list[dict]:
    grid = [
        ["1 conversation to act on within 3 days.", "", "", "", "", "", ""],
        [sheet_layout.FOCUS_ACT_HOW, "", "", "", "", "", ""],
        list(sheet_layout.FOCUS_HEADERS),
        ["Today", "=HYPERLINK(\"http://evil\",\"x\")", "Lease", "Riya Shah", "Reply needed", "Tue 8 Dec",
         sheet_layout.message_link("m1")],
    ]
    return focus_tabs.content_requests(712200, grid, stamp=stamp)


def test_the_views_are_one_text_only_batch_with_the_worktree_and_wait_on_the_lease():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    worktree_id = sheets.tabs["Worktree"]
    inbox_before = _inbox_shape(sheets)
    sheets.calls.clear()
    lease = _Lease(sheets)
    body = [["Lease", "Reply needed", "Waiting on us", "Reply", "today", "", "1", "link"]]
    requests = sheet_layout.worktree_requests(worktree_id, body, previous_rows=3) + _a_view(sheets)

    sheet_writer.write_views(SID, requests, sheet_ids={worktree_id, 712200}, svc=sheets, hold=lease)

    assert sheets.names() == ["batchUpdate:views"], "one call for both tabs, and not a read"
    assert lease.asked == [(f"cover {sheet_writer.RETRIED_COVER_SECONDS:g}", 0)], "before the send"
    assert sheets.row("Worktree", 1, 8) == body[0] and sheets.row("Worktree", 3, 8) == [""] * 8
    tab = "Act within 3 days"
    assert sheets.cell(tab, 3, 1) == "=HYPERLINK(\"http://evil\",\"x\")", "stored as text, never run"
    assert sheets.cell(tab, 3, 6) == "Open email"
    assert sheets.runs[(tab, 3, 6)][0]["format"]["link"]["uri"] == sheet_layout.message_link("m1")
    assert sheets.cell(tab, 0, 6) == "Updated Tue 8 Dec at 3:40 pm (GMT+5:30)"
    assert _inbox_shape(sheets) == inbox_before


@pytest.mark.parametrize("bad,why", [
    ([{"updateCells": {"start": {"sheetId": 712200, "rowIndex": 3, "columnIndex": 1},
                       "rows": [{"values": [{"userEnteredValue": {"formulaValue": "=1"}}]}],
                       "fields": "userEnteredValue"}}], "text only"),
    ([{"updateCells": {"start": {"sheetId": 1, "rowIndex": 3, "columnIndex": 1},
                       "rows": [{"values": [{"userEnteredValue": {"stringValue": "x"}}]}],
                       "fields": "userEnteredValue"}}], "only the agent's own view tabs"),
    ([{"updateCells": {"start": {"rowIndex": 3, "columnIndex": 1},
                       "rows": [{"values": [{"userEnteredValue": {"stringValue": "x"}}]}],
                       "fields": "userEnteredValue"}}], "only the agent's own view tabs"),
    ([{"deleteSheet": {"sheetId": 712200}}], "only cell text"),
    ([{"updateCells": {"range": {"sheetId": 712200}, "fields": "*"}}], "only cell text"),
])
def test_the_view_writer_refuses_anything_but_text_on_its_own_tabs_before_anything_is_sent(bad, why):
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.calls.clear()
    with pytest.raises(ValueError, match=why):
        sheet_writer.write_views(SID, bad, sheet_ids={712200}, svc=sheets)
    assert sheets.calls == []


def test_a_view_aimed_at_a_deleted_tab_is_refused_whole_and_lands_nowhere():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    worktree_id = sheets.tabs["Worktree"]
    sheets.put("Worktree", 1, 0, "what was there")
    sheets.delete_tab("Act within 3 days")
    sheets.tabs["Act within 3 days"] = 7  # she made her own in its place
    sheets.grid["Act within 3 days"] = [["hers"]]
    requests = sheet_layout.worktree_requests(worktree_id, [["new"] * 8]) + _a_view(sheets)
    with pytest.raises(sheet_writer.SheetsRefused):
        sheet_writer.write_views(SID, requests, sheet_ids={worktree_id, 712200}, svc=sheets)
    assert sheets.grid["Act within 3 days"] == [["hers"]]
    assert sheets.cell("Worktree", 1, 0) == "what was there", "atomic: the Worktree part did not land either"


def test_nothing_to_write_is_not_a_call():
    sheets = FakeSheets()
    sheet_writer.write_views(SID, [], sheet_ids=set(), svc=sheets)
    assert sheets.calls == []


# --------------------------------------------------------------------------- #
# Fix pass, 2026-12-08 — her filter on the agent's tab, the creation race, ids
# --------------------------------------------------------------------------- #

def test_a_content_write_clears_a_filter_she_set_on_the_agents_tab_and_never_one_on_inbox():
    """Defect 8. A basic filter hides row numbers: left in place, it would hide
    today's conversations by yesterday's rows."""
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    inbox = sheets.tabs["Inbox"]
    hers = {"range": {"sheetId": inbox, "startRowIndex": 0}}
    sheets.filters = {712200: {"range": {"sheetId": 712200, "startRowIndex": 2}}, inbox: copy.deepcopy(hers)}
    sheets.calls.clear()

    sheet_writer.write_views(SID, _a_view(sheets), sheet_ids={712200}, svc=sheets)

    assert sheets.names() == ["batchUpdate:views"], "the same one call"
    assert 712200 not in sheets.filters and sheets.filters[inbox] == hers
    assert sheets.cell("Act within 3 days", 3, 0) == "Today"

    sheet_writer.write_views(SID, _a_view(sheets), sheet_ids={712200}, svc=sheets)
    assert sheets.cell("Act within 3 days", 3, 0) == "Today", "harmless on a tab that has no filter"


@pytest.mark.parametrize("bad", [
    {"clearBasicFilter": {"sheetId": 1}},                                  # Inbox
    {"clearBasicFilter": {}},                                              # no id: Sheets reads the first tab
    {"clearBasicFilter": {"sheetId": 712200, "extra": True}},
    {"clearBasicFilter": {"sheetId": True}},
    {"clearBasicFilter": {"sheetId": 712200}, "deleteSheet": {"sheetId": 712200}},
    {"setBasicFilter": {"filter": {"range": {"sheetId": 712200}}}},
])
def test_the_view_writer_lets_through_exactly_one_filter_request_and_only_on_its_own_tabs(bad):
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.calls.clear()
    with pytest.raises(ValueError):
        sheet_writer.write_views(SID, [bad, *_a_view(sheets)], sheet_ids={712200}, svc=sheets)
    assert sheets.calls == []
    sheet_writer._views_only([{"clearBasicFilter": {"sheetId": 712200}}], {712200})


def test_a_creation_that_lost_the_race_to_another_set_up_pass_reads_the_marker_back_and_is_ours():
    """Defect 11. Two passes read the sheet before either made the tab; Sheets
    refuses the second batch whole. The tab exists and its marker names it."""
    sheets = FakeSheets()
    real = sheets._batch_update
    raced = []

    def the_other_pass_lands_first(**kw):
        created = any(
            ((r.get("createDeveloperMetadata") or {}).get("developerMetadata") or {}).get("metadataKey")
            == ACT.marker_key for r in kw["body"]["requests"])
        if created and not raced:
            raced.append(True)
            real(**copy.deepcopy(kw)).execute()  # the winner: the very same batch, a moment earlier
        return real(**kw)

    sheets._batch_update = the_other_pass_lands_first
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)

    assert raced and sheets.names().count("batchUpdate:focus") == 2, "ours was sent once, after the winner's"
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.OURS, 712200, created=False), \
        "not failed: and not 'created' either — the winner reports that, once"
    assert list(sheets.tabs).count("Act within 3 days") == 1 and len(_focus_markers(sheets)) == 1


def test_a_creation_sheets_refuses_for_any_other_reason_is_still_failed():
    sheets = FakeSheets()
    sheets.fail["batchUpdate:focus"] = _http_error(400, "Invalid requests[3].repeatCell: bad")
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.FAILED)
    assert sheets.names().count("batchUpdate:focus") == 1, "sent once"
    assert sheets.names()[-2:] == ["batchUpdate:focus", "get"], \
        "then the sheet was asked what is on it, and nothing was sent again"


def test_a_new_focus_tab_never_takes_an_id_a_marker_of_the_agents_still_names():
    """Defect 13."""
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})
    sheets.metadata.append({"metadataId": 900, "metadataKey": "agentos.a12.focus.later",
                            "metadataValue": "712200"})  # a tab she deleted; its marker stays
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert _focus(done) == sheet_writer.FocusResult("act", focus_tabs.OURS, 712201, created=True)
    assert [m["metadataValue"] for m in _focus_markers(sheets)] == ["712201"]


# --------------------------------------------------------------------------- #
# The focus tabs (v2, S2) — "Long-term": the second tab of the same registry,
# made by the same step, right of "Act within 3 days"
# --------------------------------------------------------------------------- #

LONG = focus_tabs.LONG
BOTH = (ACT.key, LONG.key)


def _long_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == LONG.marker_key]


def test_long_term_is_made_whole_right_of_act_under_its_own_id_and_marker():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    assert done.focus == (
        sheet_writer.FocusResult("act", focus_tabs.OURS, 712200, created=True),
        sheet_writer.FocusResult("long", focus_tabs.OURS, 712300, created=True),
    )
    act, long = sheets.tabs["Act within 3 days"], sheets.tabs["Long-term"]
    assert (act, long) == (712200, 712300)
    assert sheets.names().count("batchUpdate:focus") == 2, "one atomic batch a tab"
    assert sheets.index[long] == sheets.index[act] + 1 == sheets.index[sheets.tabs[dashboard.DASHBOARD_TAB]] + 2
    assert sheets.grids[long] == [110, 7]
    assert sheets.tab_colors[long] == {"rgbColor": sheet_style.rgb(sheet_style.AGENT_TAB_COLOR)}, \
        "a new sheet is Midnight: slate, a tab the agent writes (S7 3.5)"
    assert sheets.tab_colors[act] == {"rgbColor": sheet_style.rgb(sheet_style.BRAND_BLUE)}, "blue: open first"
    assert [m["metadataValue"] for m in _long_markers(sheets)] == ["712300"]
    assert [m["metadataValue"] for m in _focus_markers(sheets)] == ["712200"]
    assert len(sheets.protected[long]) == 1 and len(sheets.rules[long]) == 5
    assert sheets.row("Long-term", 2, 7) == list(sheet_layout.FOCUS_HEADERS)
    assert sheets.cell("Long-term", 0, 0) == "Getting your list ready."

    sheets.calls.clear()
    again = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    assert [(r.key, r.state, r.sheet_id, r.created) for r in again.focus] == [
        ("act", "ours", 712200, False), ("long", "ours", 712300, False)]
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"], "found by their markers: no call"


def test_long_term_is_asked_for_by_name_and_act_alone_makes_no_long_term():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert "Long-term" not in sheets.tabs and not _long_markers(sheets)
    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    assert [(r.key, r.created) for r in done.focus] == [("act", False), ("long", True)]


def test_long_term_goes_right_of_an_act_tab_she_moved_and_where_act_would_go_when_act_is_not_the_agents():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.index[sheets.tabs["Act within 3 days"]] = 5      # she dragged it
    sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    assert sheets.index[sheets.tabs["Long-term"]] == 6

    hers = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, "Act within 3 days": 9})
    done = sheet_writer.setup(SID, svc=hers, focus=BOTH)
    assert [(r.key, r.state) for r in done.focus] == [("act", "claimed"), ("long", "ours")]
    assert hers.index[hers.tabs["Long-term"]] == hers.index[hers.tabs[dashboard.DASHBOARD_TAB]] + 1

    gone = FakeSheets()
    sheet_writer.setup(SID, svc=gone, focus=WANTED)
    gone.delete_tab("Act within 3 days")
    done = sheet_writer.setup(SID, svc=gone, focus=BOTH)
    assert [(r.key, r.state) for r in done.focus] == [("act", "deleted"), ("long", "ours")]
    assert gone.index[gone.tabs["Long-term"]] == gone.index[gone.tabs[dashboard.DASHBOARD_TAB]] + 1


def test_long_term_renamed_is_followed_deleted_is_never_made_again_and_hers_is_left_alone():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    sheets.rename_tab("Long-term", "Plans")
    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    assert done.focus[1] == sheet_writer.FocusResult("long", focus_tabs.OURS, 712300)
    assert "Long-term" not in sheets.tabs and sheets.tabs["Plans"] == 712300

    sheets.delete_tab("Plans")
    sheets.calls.clear()
    for _ in range(2):
        done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
        assert done.focus[1] == sheet_writer.FocusResult("long", focus_tabs.DELETED)
        assert done.focus[0].state == focus_tabs.OURS, "Act is untouched by what happened to its neighbour"
    assert "Long-term" not in sheets.tabs and "batchUpdate:focus" not in sheets.names()
    assert [m["metadataValue"] for m in _long_markers(sheets)] == ["712300"], "the marker is what remembers"

    for title in ("Long-term", "LONG-TERM", " long-term "):
        claimed = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2, title: 9})
        claimed.put(title, 0, 0, "her own plans")
        before = copy.deepcopy(claimed.grid[title])
        done = sheet_writer.setup(SID, svc=claimed, focus=BOTH)
        assert [(r.key, r.state, r.sheet_id) for r in done.focus] == [("act", "ours", 712200), ("long", "claimed", None)]
        assert claimed.grid[title] == before and not _long_markers(claimed)
        assert not claimed.rules.get(9) and not claimed.protected.get(9)


def test_a_long_term_that_cannot_be_made_never_costs_act_and_takes_no_id_a_marker_names():
    sheets = FakeSheets()
    real = sheets._batch_update

    def refuse_long_term(**kw):
        if any(((r.get("addSheet") or {}).get("properties") or {}).get("title") == "Long-term"
               for r in kw["body"]["requests"]):
            sheets.calls.append(("batchUpdate:focus", kw))
            return _Req(error=_http_error(400, "Invalid requests[1].addSheet: bad"))
        return real(**kw)

    sheets._batch_update = refuse_long_term
    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    sheets._batch_update = real
    assert [(r.key, r.state) for r in done.focus] == [("act", "ours"), ("long", "failed")]
    assert "Act within 3 days" in sheets.tabs and "Long-term" not in sheets.tabs and not _long_markers(sheets)

    # A deleted tab's marker keeps its id for good: the new tab steps past it and past Act's.
    sheets.metadata.append({"metadataId": 901, "metadataKey": "agentos.a12.focus.gone", "metadataValue": "712300"})
    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    assert done.focus[1] == sheet_writer.FocusResult("long", focus_tabs.OURS, 712301, created=True)
    assert [m["metadataValue"] for m in _long_markers(sheets)] == ["712301"]


def test_both_focus_tabs_and_the_worktree_are_written_in_one_batch_and_inbox_is_in_no_request():
    sheets = current_sheet()
    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH)
    ids = {r.key: r.sheet_id for r in done.focus}
    before = _inbox_shape(sheets)
    grid = focus_tabs.pending(LONG)
    requests = (
        focus_tabs.content_requests(ids["act"], grid, stamp="Updated one")
        + focus_tabs.content_requests(ids["long"], grid, stamp="Updated one")
    )
    sheets.calls.clear()
    sheet_writer.write_views(SID, requests, sheet_ids=set(ids.values()), svc=sheets)
    assert sheets.names() == ["batchUpdate:views"], "one Sheets call for both tabs"
    assert _inbox_shape(sheets) == before
    with pytest.raises(ValueError, match="only the agent's own view tabs"):
        sheet_writer.write_views(SID, requests, sheet_ids={ids["act"]}, svc=sheets)


# =========================================================================== #
# S6 — Midnight (new sheets always; INBOX_THEME restyles an existing one)
# =========================================================================== #

def _theme_markers(sheets: FakeSheets) -> list[dict]:
    return [m for m in sheets.metadata if m["metadataKey"] == sheet_style.THEME_MARKER_KEY]


def _batch_of(sheets: FakeSheets, name: str) -> list[dict]:
    return [c[1]["body"]["requests"] for c in sheets.calls if c[0] == name][-1]


def test_switch_off_an_existing_classic_sheet_keeps_exactly_the_classic_look():
    sheets = FakeSheets(tabs={"Inbox": 1, "Upcoming": 2})  # an existing sheet, not a new one
    assert not sheet_writer.setup(SID, svc=sheets).themed
    assert "batchUpdate:theme" not in sheets.names() and _theme_markers(sheets) == []
    fmt = _batch_of(sheets, "batchUpdate:format")
    header = next(r["repeatCell"] for r in fmt if "repeatCell" in r and r["repeatCell"]["range"].get("endRowIndex") == 1)
    assert header["cell"]["userEnteredFormat"]["backgroundColor"] == sheet_style.rgb(sheet_style.Classic.BRAND_BLUE)
    assert "values.batchGetByDataFilter" not in sheets.names()


@pytest.mark.parametrize("theme", [False, True], ids=["switch off", "switch on"])
def test_a_new_sheet_is_made_in_midnight_whatever_the_switch_with_both_markers_last(theme):
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets, **({"theme": True} if theme else {}))
    assert done.themed and done.theme == (sheet_writer.THEME_ALREADY if theme else "")
    fmt = _batch_of(sheets, "batchUpdate:format")
    keys = [r["createDeveloperMetadata"]["developerMetadata"]["metadataKey"] for r in fmt[-2:]]
    assert keys == [sheet_style.FORMAT_MARKER_KEY, sheet_style.THEME_MARKER_KEY]
    inbox = sheets.tabs["Inbox"]
    assert sheets.fills[(inbox, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    assert sheets.widths[(inbox, HEADERS.index("Summary"))] == 240
    assert not sheets.bandings.get(inbox), "Midnight has no banding"
    assert any(r == sheet_style.hide_gridlines(inbox) for r in fmt), "a new Inbox has no gridlines"
    assert any("updateBorders" in r and r["updateBorders"]["range"]["sheetId"] == inbox for r in fmt)
    link = HEADERS.index("Link")
    assert any("repeatCell" in r and r["repeatCell"]["range"].get("startColumnIndex") == link
               and r["repeatCell"]["cell"]["userEnteredFormat"].get("numberFormat") == sheet_style.LINK_NUMBER_FORMAT
               for r in fmt)
    assert len(sheets.agent_rules("Inbox")) == len(sheet_style.inbox_rules(inbox, midnight=True))
    sheets.calls.clear()
    sheet_writer.setup(SID, svc=sheets, **({"theme": True} if theme else {}))
    assert "batchUpdate:theme" not in sheets.names() and "batchUpdate:format" not in sheets.names()


def test_the_midnight_rules_are_the_specs_rule_changes():
    inbox = sheet_style.inbox_rules(1, midnight=True)
    done_rng, done_cond, done_fmt = inbox[0]
    assert done_cond == '$J2="Done"' and "strikethrough" not in done_fmt["textFormat"]
    assert "backgroundColor" not in done_fmt, "Done is text colour only"
    assert ('$F2="No action — FYI"', sheet_style.look(None, sheet_style.MUTED_TEXT)) in [(c, f) for _, c, f in inbox]
    categories = [c for _, c, _ in inbox if c.startswith("$D2=")]
    assert categories and all(c.endswith('$J2<>"Done"') for c in categories)
    work = sheet_style.worktree_rules(3, midnight=True)
    faded, alarm = work[0], work[1]
    assert faded[1] == '$A2<>"", NOT(OR($D2<>"", $F2<>""))'
    assert (alarm[0]["startColumnIndex"], alarm[0]["endColumnIndex"]) == (2, 3), "the Status cell only"
    assert "backgroundColor" not in alarm[2] and alarm[2]["textFormat"]["bold"] is True
    assert alarm[2]["textFormat"]["foregroundColor"] == sheet_style.rgb(sheet_style.CHASE_TEXT), "amber, not red"
    up = sheet_style.upcoming_rules(2, midnight=True)
    assert len(up) == 3 and not any(c == '$A2="Upcoming"' for _, c, _ in up), "the green 'later' fill is gone"


def _her_width_and_header(sheets: FakeSheets) -> None:
    inbox = sheets.tabs["Inbox"]
    sheets.widths[(inbox, HEADERS.index("Summary"))] = 333           # she widened Summary
    sheets.fills[(inbox, 0, HEADERS.index("Subject"))] = sheet_style.rgb("#FF0000")  # her red C1


def test_the_restyle_of_an_existing_sheet_is_compare_and_swap_and_happens_once():
    sheets = current_sheet()
    inbox, upcoming = sheets.tabs["Inbox"], sheets.tabs["Upcoming"]
    sheets.rules[inbox].insert(2, _her_rule(inbox))                    # hers, between the agent's
    sheets.rules[inbox].insert(0, _her_rule(inbox))
    _her_width_and_header(sheets)
    sheets.calls.clear()
    assert sheet_writer.setup(SID, svc=sheets, theme=True).theme == sheet_writer.THEME_APPLIED
    batch = _batch_of(sheets, "batchUpdate:theme")
    assert "createDeveloperMetadata" in batch[-1], "the marker last, in the same batch"
    widths = {(r["updateDimensionProperties"]["range"]["sheetId"], r["updateDimensionProperties"]["range"]["startIndex"]):
              r["updateDimensionProperties"]["properties"]["pixelSize"] for r in batch
              if "updateDimensionProperties" in r and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"}
    assert (inbox, HEADERS.index("Summary")) not in widths, "her width is kept"
    assert sheets.widths[(inbox, HEADERS.index("Summary"))] == 333
    assert widths[(inbox, HEADERS.index("Date"))] == 86 and widths[(upcoming, 0)] == 96
    assert sheets.fills[(inbox, 0, HEADERS.index("Subject"))] == sheet_style.rgb("#FF0000"), "her header cell"
    assert sheets.fills[(inbox, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    rules = sheets.rules[inbox]
    assert rules[0] == _her_rule(inbox) and rules[1] == _her_rule(inbox), "hers keep precedence"
    assert len(rules) == 2 + len(sheet_style.inbox_rules(inbox, midnight=True)), "agent's replaced, once"
    assert sheets.bandings.get(inbox) == [], "the agent's banding is gone"
    padding = [r for r in batch if "repeatCell" in r and r["repeatCell"]["fields"] == "userEnteredFormat.padding"]
    assert {p["repeatCell"]["range"]["sheetId"] for p in padding} >= {inbox, upcoming}
    status, notes = HEADERS.index("Status"), HEADERS.index("Notes")
    touched = [r["repeatCell"] for r in batch if "repeatCell" in r
               and r["repeatCell"]["range"]["sheetId"] == inbox and r["repeatCell"]["range"].get("startRowIndex") == 1
               and r["repeatCell"]["range"].get("startColumnIndex") in (status, notes)]
    assert touched == [], "her Status and Notes get padding only (the whole-row padding request)"
    assert not any("foregroundColor" in json.dumps(r) for r in batch if "repeatCell" in r
                   and r["repeatCell"]["range"]["sheetId"] == inbox and r["repeatCell"]["range"].get("endColumnIndex") == len(HEADERS)
                   and r["repeatCell"]["range"].get("startRowIndex") == 1), "never her body text colour"
    sheets.calls.clear()
    assert sheet_writer.setup(SID, svc=sheets, theme=True).theme == sheet_writer.THEME_ALREADY
    assert "batchUpdate:theme" not in sheets.names() and len(_theme_markers(sheets)) == 1
    assert len(sheets.rules[inbox]) == 2 + len(sheet_style.inbox_rules(inbox, midnight=True))


def test_a_refused_restyle_costs_the_restyle_only_and_is_tried_again():
    sheets = current_sheet()
    sheets.fail["batchUpdate:theme"] = _http_error(400, "nope")
    rules_before = copy.deepcopy(sheets.rules)
    result = sheet_writer.setup(SID, svc=sheets, theme=True)
    assert result.theme == sheet_writer.THEME_FAILED and _theme_markers(sheets) == []
    assert sheets.rules == rules_before
    del sheets.fail["batchUpdate:theme"]
    assert sheet_writer.setup(SID, svc=sheets, theme=True).theme == sheet_writer.THEME_APPLIED


def test_an_existing_focus_tab_is_restyled_matching_the_agents_rules_exactly_and_keeping_hers():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=("act",))
    act = sheets.tabs[focus_tabs.ACT.title]
    hers = {"ranges": [{"sheetId": act, "startRowIndex": 3, "startColumnIndex": 2, "endColumnIndex": 3}],
            "booleanRule": {"condition": {"type": "TEXT_CONTAINS", "values": [{"userEnteredValue": "Priya"}]},
                            "format": {"textFormat": {"italic": True}}}}
    sheets.rules[act].insert(0, hers)
    sheets.widths[(act, 1)] = 400                       # she widened "Next action"
    sheet_writer.setup(SID, svc=sheets, focus=("act",), theme=True)
    rules = sheets.rules[act]
    assert rules[0] == hers and len(rules) == 1 + 5, "the 5 classic rules swapped for the 5 Midnight ones"
    formats = [r["booleanRule"]["format"] for r in rules[1:]]
    assert formats[0]["backgroundColor"] == sheet_style.rgb(sheet_style.DUE_OVERDUE_FILL)
    assert sheets.widths[(act, 1)] == 400 and sheets.widths[(act, 0)] == 128
    assert sheets.fills[(act, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT), "S7: light heads on row 3"
    assert sheets.fills[(act, 0, 0)] == sheets.fills[(act, 0, 6)] == sheet_style.rgb(sheet_style.HEADER_FILL), \
        "and the dark band on row 1"
    assert (sheets.heights[(act, 0)], sheets.heights[(act, 1)], sheets.heights[(act, 2)]) == (36, 24, 28)
    assert sheets.tab_colors[act] == {"rgbColor": sheet_style.rgb(sheet_style.BRAND_BLUE)}, "kept: the same blue"


def test_a_focus_tab_made_for_a_themed_user_is_midnight_from_the_start():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=("act",), theme=True)
    act = sheets.tabs[focus_tabs.ACT.title]
    assert sheets.widths[(act, 0)] == 128 and sheets.fills[(act, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)
    assert sheets.fills[(act, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    creation = _batch_of(sheets, "batchUpdate:focus")
    content = next(r["updateCells"] for r in creation if "updateCells" in r)
    assert content["fields"].endswith("userEnteredFormat.borders")


def test_every_tab_made_on_a_new_sheet_is_midnight_and_later_tabs_follow_the_sheet():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=("act",))
    act, board = sheets.tabs[focus_tabs.ACT.title], sheets.tabs["Dashboard"]
    assert sheets.fills[(act, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)
    assert sheets.fills[(act, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    assert sheets.fills[(board, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL), "the v1 Dashboard too"
    assert [m["metadataValue"] for m in _theme_markers(sheets)] == [sheet_style.THEME_VERSION] == ["midnight/2"]
    # A tab made later on that sheet (Long-term, when its switch turns on) is Midnight as well.
    later = sheet_writer.setup(SID, svc=sheets, focus=("act", "long"))
    long = sheets.tabs[focus_tabs.LONG.title]
    assert later.themed and sheets.widths[(long, 0)] == 128
    # And on an existing classic sheet a new tab is classic: it matches its sheet.
    classic = current_sheet()
    sheet_writer.setup(SID, svc=classic, focus=("act",))
    assert classic.widths[(classic.tabs[focus_tabs.ACT.title], 0)] == 125


def test_the_v1_dashboard_made_in_midnight_has_its_rule_changes():
    requests = dashboard.creation_requests({}, sheet_id=712100, inbox_id=1, upcoming_id=2, worktree_id=3,
                                           midnight=True)
    rules = [r["addConditionalFormatRule"]["rule"] for r in requests if "addConditionalFormatRule" in r]
    amber = sheet_style.rgb(sheet_style.DEADLINE_SOON_TEXT)
    assert rules[-1]["booleanRule"]["format"]["textFormat"]["foregroundColor"] == amber, "waits are amber"
    assert rules[-2]["booleanRule"]["format"]["textFormat"]["foregroundColor"] == amber
    assert rules[-3]["booleanRule"]["format"]["textFormat"]["foregroundColor"] == sheet_style.rgb(
        sheet_style.DEADLINE_OVERDUE_TEXT), "red only for a passed date"
    assert any("updateBorders" in r for r in requests), "the white gap between chips"
    wraps = {r["repeatCell"]["cell"]["userEnteredFormat"].get("wrapStrategy") for r in requests if "repeatCell" in r}
    assert "CLIP" not in wraps, "no hidden text"


def test_the_v1_dashboard_in_midnight_draws_the_renders_hairlines_and_top_aligns_its_lists():
    """Seen live against the approved render: one hairline under each
    at-a-glance, waiting and sender row; the list rows top-aligned with the
    body padding (a wrapped next action left 'today' floating mid-row); the
    evidence and glance notes muted. Classic sends none of it."""
    sid = 712100
    looks = dashboard.look_requests(sid, midnight=True)
    hair = sheet_style.rule_line()
    lined = {
        (b["range"]["startRowIndex"] + 1, b["range"]["endRowIndex"])
        for b in (r["updateBorders"] for r in looks if "updateBorders" in r)
        if b.get("innerHorizontal") == hair and b.get("bottom") == hair
    }
    waiting = (dashboard.WAITING_FIRST_ROW, dashboard.WAITING_FIRST_ROW + dashboard.WAITING_ROWS - 1)
    senders = (dashboard.SENDERS_FIRST_ROW, dashboard.SENDERS_FIRST_ROW + dashboard.SENDER_ROWS - 1)
    assert lined == {(dashboard.GLANCE_ROWS[0], dashboard.GLANCE_ROWS[-1]), waiting, senders}
    top = [r["repeatCell"] for r in looks if "repeatCell" in r
           and r["repeatCell"]["cell"]["userEnteredFormat"].get("verticalAlignment") == "TOP"]
    assert {(c["range"]["startRowIndex"] + 1, c["range"]["endRowIndex"]) for c in top} == {waiting, senders}
    assert all(c["cell"]["userEnteredFormat"]["padding"] == sheet_style.PADDING for c in top)
    muted = sheet_style.rgb(sheet_style.MUTED_TEXT)
    notes = [r["repeatCell"] for r in looks if "repeatCell" in r
             and r["repeatCell"]["range"]["startColumnIndex"] == dashboard._NOTE - 1
             and r["repeatCell"]["cell"]["userEnteredFormat"].get("textFormat", {}).get("foregroundColor") == muted]
    assert {c["range"]["startRowIndex"] + 1 for c in notes} == {dashboard.PLAN_FIRST_ROW, dashboard.GLANCE_ROWS[0]}
    made = dashboard.creation_requests({}, sheet_id=sid, inbox_id=1, upcoming_id=2, worktree_id=3, midnight=True)
    added = {r["addChart"]["chart"]["chartId"]: r["addChart"]["chart"]["spec"] for r in made if "addChart" in r}
    recoloured = {r["updateChartSpec"]["chartId"]: r["updateChartSpec"]["spec"] for r in made if "updateChartSpec" in r}
    assert recoloured == added, "colours sent with addChart are dropped; the same spec again keeps them"
    assert max(i for i, r in enumerate(made) if "addChart" in r) < min(
        i for i, r in enumerate(made) if "updateChartSpec" in r)
    taken = dashboard.creation_requests({}, sheet_id=sid, inbox_id=1, upcoming_id=2, worktree_id=3, midnight=True,
                                        taken_charts={dashboard.CHART_KINDS_ID})
    assert [r["updateChartSpec"]["chartId"] for r in taken if "updateChartSpec" in r] == [dashboard.CHART_DAILY_ID]
    assert not any("updateChartSpec" in r for r in dashboard.creation_requests(
        {}, sheet_id=sid, inbox_id=1, upcoming_id=2, worktree_id=3))
    classic = dashboard.look_requests(sid)
    assert not any("updateBorders" in r for r in classic)
    assert not any(r.get("repeatCell", {}).get("cell", {}).get("userEnteredFormat", {}).get("verticalAlignment") == "TOP"
                   for r in classic)



# --------------------------------------------------------------------------- #
# S7 page anatomy on a sheet already in released Midnight (``midnight/1``)
# --------------------------------------------------------------------------- #

def _as_released_midnight(sheets: FakeSheets) -> None:
    """Turn a sheet made by this code into what released Midnight
    (``midnight/1``, e02cc60) left on its page tabs: no band on row 1, the
    dark header on row 3 at 36 px, the stamp-only stale rule where the band
    rule is, no colour on any page tab but Act — and the marker at
    revision 1."""
    for marker in _theme_markers(sheets):
        marker["metadataValue"] = "midnight/1"
    act = sheets.tabs.get(focus_tabs.ACT.title)
    pages = [int(m["metadataValue"]) for m in sheets.metadata
             if m["metadataKey"].startswith((sheet_layout.FOCUS_MARKER_PREFIX, sheet_layout.WORK_MARKER_PREFIX))
             and int(m["metadataValue"]) in sheets.tabs.values()]
    for sid in pages:
        for col in range(7):
            sheets.fills.pop((sid, 0, col), None)
            sheets.fills[(sid, 2, col)] = sheet_style.rgb(sheet_style.HEADER_FILL)
        sheets.heights[(sid, 2)] = 36
        stamp = copy.deepcopy(focus_tabs.rule_requests(sid)[4]["addConditionalFormatRule"]["rule"])
        stamp["booleanRule"]["format"] = sheet_style.look(None, sheet_style.DEADLINE_SOON_TEXT, bold=True)
        rules = sheets.rules[sid]
        (band,) = [i for i, r in enumerate(rules) if r["booleanRule"]["condition"]["type"] == "CUSTOM_FORMULA"]
        rules[band] = stamp
        if sid != act:
            sheets.tab_colors.pop(sid, None)


def test_the_theme_marker_says_the_revision_and_a_format_pass_never_moves_it():
    """``midnight/1`` is released Midnight; ``midnight/2`` adds S7's page
    anatomy. Both are Midnight; only an older one owes the page upgrade. A
    format pass (a Worktree made again) does not touch the page tabs, so it
    writes back the revision the sheet has."""
    def meta(value):
        return {"developerMetadata": [{"metadataId": 7, "metadataKey": sheet_style.THEME_MARKER_KEY,
                                       "metadataValue": value}]}

    assert sheet_style.THEME_VERSION == "midnight/2"
    cases = {"midnight/1": (1, True, True), "midnight/2": (2, True, False), "midnight/3": (3, True, False),
             "midnight/x": (0, False, False), "classic": (0, False, False)}
    for value, (revision, themed, behind) in cases.items():
        assert (sheet_style.theme_revision(meta(value)), sheet_style.is_themed(meta(value)),
                sheet_style.pages_behind(meta(value))) == (revision, themed, behind), value
    assert (sheet_style.theme_revision({}), sheet_style.is_themed({}), sheet_style.pages_behind({})) == (0, False, False)
    assert sheet_style.theme_value_after_format(meta("midnight/1")) == "midnight/1", "the page upgrade still owed"
    assert sheet_style.theme_value_after_format(meta("midnight/3")) == "midnight/3", "a newer revision is kept"
    assert sheet_style.theme_value_after_format({}) == sheet_style.THEME_VERSION


def test_a_sheet_in_released_midnight_has_its_page_tabs_brought_to_s7_once_keeping_what_is_hers():
    """S7 3.1, 3.5 and 10.6: on a sheet released Midnight made, every page
    tab of the agent's (Act, Long-term, her work tabs) gets the dark band on
    row 1, the light heads on row 3, S7's heights and rules and the slate
    tab colour — compare-and-swap, so her header cell, her row-1 cell, her
    row height, her rule and her tab colour stay — in ONE batch with the
    marker last, and Inbox, Upcoming and Worktree are not touched."""
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=BOTH, work=(_want("t_a", "Hiring"),))
    act, long, wid = sheets.tabs[focus_tabs.ACT.title], sheets.tabs[focus_tabs.LONG.title], sheets.tabs["Hiring"]
    _as_released_midnight(sheets)
    sheets.fills[(act, 2, 4)] = sheet_style.rgb("#FF0000")              # she coloured the Kind head
    sheets.fills[(long, 0, 3)] = sheet_style.rgb("#00FF00")             # and a cell of Long-term's row 1
    sheets.heights[(act, 0)] = 50                                       # she made Act's row 1 taller
    sheets.rules[wid].insert(0, _her_rule(wid))
    sheets.tab_colors[long] = {"rgbColor": sheet_style.rgb("#FF00FF")}  # her colour on Long-term
    untouched = {name: sheets.tabs[name] for name in ("Inbox", "Upcoming", "Worktree")}
    rules_before = {sid: copy.deepcopy(sheets.rules.get(sid)) for sid in untouched.values()}
    sheets.calls.clear()

    done = sheet_writer.setup(SID, svc=sheets, focus=BOTH, work=(_want("t_a", "Hiring", "ours", recorded="Hiring"),))

    assert done.pages == sheet_writer.THEME_APPLIED and done.themed and done.theme == ""
    assert sheets.names().count("batchUpdate:theme") == 1, "one atomic batch"
    batch = _batch_of(sheets, "batchUpdate:theme")
    assert "createDeveloperMetadata" in batch[-1], "the marker last, in the same batch"
    assert [m["metadataValue"] for m in _theme_markers(sheets)] == ["midnight/2"]
    for sid in (act, long, wid):
        assert (sheets.heights[(sid, 1)], sheets.heights[(sid, 2)]) == (24, 28)
        assert sheets.fills[(sid, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)
        assert sheets.fills[(sid, 0, 0)] == sheets.fills[(sid, 0, 6)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    assert (sheets.heights[(act, 0)], sheets.heights[(long, 0)]) == (50, 36), "her height is hers"
    assert sheets.fills[(act, 2, 4)] == sheet_style.rgb("#FF0000"), "her head cell"
    assert sheets.fills[(long, 0, 3)] == sheet_style.rgb("#00FF00"), "her row-1 cell"
    assert not [r for r in batch if "repeatCell" in r and r["repeatCell"]["range"]["sheetId"] == long
                and r["repeatCell"]["range"].get("startRowIndex") == 0
                and r["repeatCell"]["range"].get("startColumnIndex", 0) <= 3 < r["repeatCell"]["range"].get("endColumnIndex", 99)], \
        "no type set on it either"
    for sid in (act, long):
        assert sheets.rules[sid] == [r["addConditionalFormatRule"]["rule"]
                                     for r in focus_tabs.rule_requests(sid, midnight=True)]
    assert sheets.rules[wid] == [_her_rule(wid)] + [r["addConditionalFormatRule"]["rule"]
                                                    for r in work_views.rule_requests(wid, start=1)], \
        "hers first; the agent's — the Status words' too — replaced, never doubled"
    assert sheets.tab_colors[act] == {"rgbColor": sheet_style.rgb(sheet_style.BRAND_BLUE)}
    assert sheets.tab_colors[long] == {"rgbColor": sheet_style.rgb("#FF00FF")}, "her colour"
    assert sheets.tab_colors[wid] == {"rgbColor": sheet_style.rgb(sheet_style.AGENT_TAB_COLOR)}
    for name, sid in untouched.items():
        assert f"'sheetId': {sid}," not in repr(batch) and f"'sheetId': {sid}}}" not in repr(batch), name
        assert sheets.rules.get(sid) == rules_before[sid], name

    sheets.calls.clear()
    again = sheet_writer.setup(SID, svc=sheets, focus=BOTH, work=(_want("t_a", "Hiring", "ours", recorded="Hiring"),))
    assert again.pages == "" and "batchUpdate:theme" not in sheets.names(), "once"


def test_a_released_midnight_sheet_with_no_page_tab_only_moves_its_marker():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets)
    _as_released_midnight(sheets)
    sheets.calls.clear()
    assert sheet_writer.setup(SID, svc=sheets).pages == sheet_writer.THEME_APPLIED
    batch = _batch_of(sheets, "batchUpdate:theme")
    assert [next(iter(r)) for r in batch] == ["deleteDeveloperMetadata", "createDeveloperMetadata"]
    assert sheets.names().count("get") == 2, "the set-up read and the rules read; no head read for no tab"
    assert [m["metadataValue"] for m in _theme_markers(sheets)] == ["midnight/2"]


def test_a_refused_page_tab_upgrade_costs_only_itself_and_is_tried_again():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=("act",))
    act = sheets.tabs[focus_tabs.ACT.title]
    _as_released_midnight(sheets)
    sheets.fail["batchUpdate:theme"] = _http_error(400, "nope")
    rules_before = copy.deepcopy(sheets.rules)
    done = sheet_writer.setup(SID, svc=sheets, focus=("act",))
    assert done.pages == sheet_writer.THEME_FAILED and done.focus[0].state == focus_tabs.OURS
    assert [m["metadataValue"] for m in _theme_markers(sheets)] == ["midnight/1"]
    assert sheets.rules == rules_before and sheets.fills[(act, 2, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    del sheets.fail["batchUpdate:theme"]
    assert sheet_writer.setup(SID, svc=sheets, focus=("act",)).pages == sheet_writer.THEME_APPLIED
    assert sheets.fills[(act, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)


def test_a_worktree_made_again_on_a_released_midnight_sheet_still_leaves_the_page_upgrade_to_run():
    """The format pass that dresses a Worktree made again writes the theme
    marker too; it writes back revision 1, and the page upgrade of the same
    check still runs — never a marker that says S7 over tabs without it."""
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=("act",))
    act = sheets.tabs[focus_tabs.ACT.title]
    _as_released_midnight(sheets)
    sheets.delete_tab("Worktree")
    sheets.calls.clear()
    done = sheet_writer.setup(SID, svc=sheets, focus=("act",))
    fmt = _batch_of(sheets, "batchUpdate:format")
    assert fmt[-1]["createDeveloperMetadata"]["developerMetadata"]["metadataValue"] == "midnight/1"
    assert done.pages == sheet_writer.THEME_APPLIED
    assert [m["metadataValue"] for m in _theme_markers(sheets)] == ["midnight/2"]
    assert sheets.fills[(act, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)


# --------------------------------------------------------------------------- #
# The work tabs (v2, S4) — made in her order right of the fixed tabs, found by
# their marker, renamed both ways, never made again once she deletes them
# --------------------------------------------------------------------------- #

from inbox_triage_agent import work_views  # noqa: E402

WorkResult = sheet_writer.WorkResult


def _want(tab_id, title, state="being_made", recorded=""):
    return sheet_writer.WorkWanted(tab_id, title, state, recorded=recorded)


def _work_markers(sheets: FakeSheets) -> dict[str, str]:
    prefix = sheet_layout.WORK_MARKER_PREFIX
    return {m["metadataKey"][len(prefix):]: m["metadataValue"] for m in sheets.metadata
            if m["metadataKey"].startswith(prefix)}


def _step(sheets, *wanted):
    return sheet_writer.work_step(SID, wanted=tuple(wanted), svc=sheets)


def test_unless_asked_set_up_makes_no_work_tab_and_says_nothing_of_one():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    assert done.work == () and not _work_markers(sheets) and "batchUpdate:work" not in sheets.names()
    assert _check(current_sheet()).work == ()


def test_work_tabs_are_made_in_her_order_right_of_the_fixed_tabs_each_whole_in_one_batch():
    sheets = FakeSheets()
    done = sheet_writer.setup(SID, svc=sheets, focus=WANTED,
                              work=(_want("t_a", "Hiring"), _want("t_b", "Client billing")))
    assert done.work == (WorkResult("t_a", "ours", 712500, title="Hiring", created=True),
                         WorkResult("t_b", "ours", 712501, title="Client billing", created=True))
    assert sheets.names().count("batchUpdate:work") == 2, "one atomic batch a tab"
    act = sheets.tabs["Act within 3 days"]
    assert sheets.index[712500] == sheets.index[act] + 1 and sheets.index[712501] == sheets.index[712500] + 1, \
        "right of the fixed tabs, in her order"
    assert _work_markers(sheets) == {"t_a": "712500", "t_b": "712501"}
    assert sheets.grids[712500] == [sheet_layout.WORK_GRID_ROWS, 7]
    assert sheets.tab_colors[712500] == {"rgbColor": sheet_style.rgb(sheet_style.AGENT_TAB_COLOR)}, \
        "a new sheet is Midnight: slate (S7 3.5)"
    assert sheets.row("Hiring", 2, 7) == list(sheet_layout.WORK_HEADERS)
    assert sheets.cell("Hiring", 0, 0) == "Getting your list ready."
    # a new sheet: Midnight, so the Act rules and then the Status words' rules
    assert len(sheets.protected[712500]) == 1 and len(sheets.rules[712500]) == len(work_views.rule_requests(712500))
    inbox = sheets.tabs["Inbox"]
    for name, kw in sheets.calls:
        if name == "batchUpdate:work":
            assert f"'sheetId': {inbox}," not in repr(kw["body"]["requests"]), "no request names the Inbox tab"
            assert next(iter(kw["body"]["requests"][-1])) == "createDeveloperMetadata", "the marker last"

    # The next check finds both by their markers and costs no call at all.
    sheets.calls.clear()
    again = sheet_writer.setup(SID, svc=sheets, focus=WANTED, work=(
        _want("t_a", "Hiring", "filling", recorded="Hiring"),
        _want("t_b", "Client billing", "ours", recorded="Client billing")))
    assert again.work == (WorkResult("t_a", "ours", 712500, title="Hiring"),
                          WorkResult("t_b", "ours", 712501, title="Client billing"))
    assert sheets.names() == ["get", "values.batchGet", "batchUpdate:layout"], "exactly a check without them"


def test_a_fires_own_step_is_one_read_then_only_what_is_wanted():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, focus=WANTED)
    sheets.calls.clear()
    assert _step(sheets, _want("t_a", "Hiring")) == (WorkResult("t_a", "ours", 712500, title="Hiring", created=True),)
    assert sheets.names() == ["get", "batchUpdate:work"], "one read, one creation batch"
    assert sheets.index[712500] == sheets.index[sheets.tabs["Act within 3 days"]] + 1
    sheets.calls.clear()
    assert _step(sheets, _want("t_a", "Hiring", "filling", recorded="Hiring"))[0].created is False
    assert sheets.names() == ["get"]


def test_a_name_changed_in_the_panel_renames_her_tab_and_a_name_changed_in_sheets_is_adopted_never_fought():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, work=(_want("t_a", "Hiring"),))
    sheets.calls.clear()
    (done,) = _step(sheets, _want("t_a", "Recruiting", "ours", recorded="Hiring"))
    assert (done.state, done.sheet_id, done.title, done.renamed, done.adopted) == ("ours", 712500, "Recruiting", True, False)
    assert sheets.tabs.get("Recruiting") == 712500 and "Hiring" not in sheets.tabs
    assert sheets.names() == ["get", "batchUpdate:rename"]

    sheets.rename_tab("Recruiting", "Recruiting 2027")   # she renames it in Sheets
    sheets.calls.clear()
    (done,) = _step(sheets, _want("t_a", "Recruiting", "ours", recorded="Recruiting"))
    assert (done.title, done.renamed, done.adopted) == ("Recruiting 2027", False, True)
    assert sheets.names() == ["get"], "her name stands: nothing is sent"

    sheets.tabs["Payroll"] = 5
    (done,) = _step(sheets, _want("t_a", "payroll", "ours", recorded="Recruiting 2027"))
    assert (done.title, done.renamed, done.error) == ("Recruiting 2027", False, sheet_writer.WORK_RENAME_TAKEN), \
        "a panel name a tab of hers holds is said, and nothing is changed"
    (done,) = _step(sheets, _want("t_a", "Act within 3 days", "ours", recorded="Recruiting 2027"))
    assert done.error == sheet_writer.WORK_RENAME_TAKEN, "nor one of the agent's own names"
    (done,) = _step(sheets, _want("t_a", "Payroll 2", "off", recorded="Recruiting 2027"))
    assert (done.title, done.renamed) == ("Recruiting 2027", False), "an off tab is not renamed"


def test_a_work_tab_she_deleted_is_never_made_again_unless_she_asks_for_it_back():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, work=(_want("t_a", "Hiring"),))
    sheets.delete_tab("Hiring")
    sheets.calls.clear()
    assert _step(sheets, _want("t_a", "Hiring", "ours", recorded="Hiring")) == (WorkResult("t_a", "deleted"),)
    assert _step(sheets, _want("t_a", "Hiring", "deleted")) == (WorkResult("t_a", "deleted"),)
    assert _step(sheets, _want("t_a", "Hiring", "off")) == (WorkResult("t_a", "deleted"),)
    assert "batchUpdate:work" not in sheets.names() and "Hiring" not in sheets.tabs
    (back,) = _step(sheets, _want("t_a", "Hiring", "being_made"))   # "Bring it back"
    assert (back.state, back.sheet_id, back.created) == ("ours", 712501, True), \
        "a new id, clear of the one the old marker still names"
    assert _work_markers(sheets) == {"t_a": "712501"}, "the stale marker replaced in the same batch"


def test_a_title_she_already_holds_is_claimed_and_nothing_is_made():
    sheets = FakeSheets(tabs={"Inbox": 0, "hiring": 7})
    done = sheet_writer.setup(SID, svc=sheets, work=(
        _want("t_a", "Hiring"), _want("t_b", "Long-term"), _want("t_c", "Vendors"), _want("t_d", "vendors"),
        _want("t_e", "Leases", "off")))
    assert [(r.id, r.state) for r in done.work] == [
        ("t_a", "claimed"), ("t_b", "claimed"), ("t_c", "ours"), ("t_d", "claimed"), ("t_e", "off")]
    assert sheets.names().count("batchUpdate:work") == 1 and sheets.tabs["hiring"] == 7
    assert "Leases" not in sheets.tabs, "an off tab is never made"


def test_a_refused_creation_leaves_nothing_behind_and_a_lost_reply_is_settled_by_the_marker():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets)
    sheets.fail["batchUpdate:work"] = _http_error(400, "refused")
    assert _step(sheets, _want("t_a", "Hiring")) == (WorkResult("t_a", "failed"),)
    assert "Hiring" not in sheets.tabs and not _work_markers(sheets)
    del sheets.fail["batchUpdate:work"]
    sent = _lose_the_reply(sheets, of="addSheet")
    (made,) = _step(sheets, _want("t_a", "Hiring"))
    assert (made.state, made.sheet_id) == ("ours", 712500) and len(sent) == 1, "sent once, read back, never again"


def test_one_look_at_the_sheet_says_which_work_tabs_are_there():
    sheets = FakeSheets()
    sheet_writer.setup(SID, svc=sheets, work=(_want("t_a", "Hiring"), _want("t_b", "Client billing")))
    sheets.delete_tab("Client billing")
    found = sheet_writer.views_standing(SID, svc=sheets)
    assert found.work == {"t_a": ("ours", 712500), "t_b": ("deleted", None)}


# --------------------------------------------------------------------------- #
# The work tabs in Midnight (S6 on S4) — made in it on a Midnight sheet,
# whichever step makes them; restyled with an existing sheet; the Status
# words keep the system's meaning ("Your move" accent, a long wait amber,
# theirs quiet)
# --------------------------------------------------------------------------- #

def _made(sheets: FakeSheets) -> dict:
    """The addSheet of the last creation batch a work tab was made in."""
    return next(r["addSheet"]["properties"] for r in _batch_of(sheets, "batchUpdate:work") if "addSheet" in r)


def _status_looks(sheets: FakeSheets, sheet_id: int) -> dict[str, dict]:
    column = sheet_layout.WORK_HEADERS.index("Status")
    return {
        rule["booleanRule"]["condition"]["values"][0]["userEnteredValue"]: rule["booleanRule"]["format"]["textFormat"]
        for rule in sheets.rules.get(sheet_id, [])
        if rule["booleanRule"]["condition"]["type"] == "TEXT_EQ"
        and rule["ranges"][0].get("startColumnIndex") == column
    }


def _status_words_are_midnights(sheets: FakeSheets, sheet_id: int) -> None:
    looks = _status_looks(sheets, sheet_id)
    assert set(looks) == {"Your move", "Overdue reply", "Chasing", "Waiting on them", "Nothing asked"}, \
        "the words the tab writes — never the Worktree's 'Waiting on us'"
    assert looks["Your move"] == {"foregroundColor": sheet_style.rgb(sheet_style.WAITING_ON_US_TEXT), "bold": True}
    assert looks["Chasing"] == looks["Overdue reply"] == {
        "foregroundColor": sheet_style.rgb(sheet_style.CHASE_TEXT), "bold": True}, "amber, never red"
    assert looks["Waiting on them"] == {"foregroundColor": sheet_style.rgb(sheet_style.MUTED_TEXT), "bold": False}
    assert looks["Nothing asked"] == looks["Waiting on them"], "a row that asks nothing is quiet, never amber"


def test_on_a_midnight_sheet_a_work_tab_is_made_in_midnight_whichever_step_makes_it():
    sheets = FakeSheets()                                             # a new sheet: Midnight
    sheet_writer.setup(SID, svc=sheets, focus=WANTED, work=(_want("t_a", "Hiring"),))
    wid = sheets.tabs["Hiring"]
    assert _made(sheets)["gridProperties"]["hideGridlines"] is True
    assert sheets.widths[(wid, 0)] == sheet_layout.FOCUS_MIDNIGHT_WIDTHS[0]
    assert sheets.fills[(wid, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)
    assert sheets.fills[(wid, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    assert _made(sheets)["tabColorStyle"] == {"rgbColor": sheet_style.rgb(sheet_style.AGENT_TAB_COLOR)}
    creation = _batch_of(sheets, "batchUpdate:work")
    body = [r["repeatCell"]["range"] for r in creation if "repeatCell" in r]
    assert max(rng.get("endRowIndex", 0) for rng in body) == sheet_layout.WORK_GRID_ROWS, "the work tab's own rows"
    content = next(r["updateCells"] for r in creation if "updateCells" in r)
    assert content["fields"].endswith("userEnteredFormat.borders")
    assert len(sheets.rules[wid]) == len(work_views.rule_requests(wid))
    _status_words_are_midnights(sheets, wid)
    assert next(iter(creation[-1])) == "createDeveloperMetadata", "the marker still last"

    # The fire's own step — the fire after "Make these tabs" — reads the
    # sheet's look off the same one read: Midnight too.
    sheets.calls.clear()
    (made,) = _step(sheets, _want("t_b", "Client billing"))
    assert made.created and sheets.names() == ["get", "batchUpdate:work"], "no read of its own for the look"
    assert _made(sheets)["gridProperties"]["hideGridlines"] is True
    _status_words_are_midnights(sheets, made.sheet_id)


def test_on_a_classic_sheet_a_work_tab_is_classic_like_its_sheet():
    sheets = current_sheet()
    sheet_writer.setup(SID, svc=sheets, work=(_want("t_a", "Hiring"),))
    wid = sheets.tabs["Hiring"]
    assert "hideGridlines" not in _made(sheets)["gridProperties"]
    assert sheets.widths[(wid, 0)] == sheet_layout.FOCUS_COLUMN_WIDTHS[0]
    assert len(sheets.rules[wid]) == len(focus_tabs.rule_requests(wid)) and not _status_looks(sheets, wid)
    sheets.calls.clear()
    (made,) = _step(sheets, _want("t_b", "Client billing"))
    assert "hideGridlines" not in _made(sheets)["gridProperties"] and not _status_looks(sheets, made.sheet_id)


def test_the_restyle_dresses_her_classic_work_tabs_once_keeping_hers_and_skips_one_made_on_that_pass():
    sheets = current_sheet()
    sheet_writer.setup(SID, svc=sheets, work=(_want("t_a", "Hiring"),))
    wid = sheets.tabs["Hiring"]
    sheets.rules[wid].insert(0, _her_rule(wid))
    sheets.widths[(wid, 1)] = 400                                     # she widened "Next action"
    sheets.calls.clear()
    wanted = (_want("t_a", "Hiring", "ours", recorded="Hiring"), _want("t_b", "Vendors"))
    done = sheet_writer.setup(SID, svc=sheets, theme=True, work=wanted)
    assert done.theme == sheet_writer.THEME_APPLIED
    batch = _batch_of(sheets, "batchUpdate:theme")
    assert sheet_style.hide_gridlines(wid) in batch
    rules = sheets.rules[wid]
    assert rules[0] == _her_rule(wid), "hers keep precedence"
    assert len(rules) == 1 + len(work_views.rule_requests(wid)), "the agent's swapped for Midnight's, once"
    _status_words_are_midnights(sheets, wid)
    assert sheets.widths[(wid, 1)] == 400 and sheets.widths[(wid, 0)] == sheet_layout.FOCUS_MIDNIGHT_WIDTHS[0]
    assert sheets.fills[(wid, 2, 0)] == sheet_style.rgb(sheet_style.BAND_TINT)
    assert sheets.fills[(wid, 0, 0)] == sheet_style.rgb(sheet_style.HEADER_FILL)
    assert sheets.tab_colors[wid] == {"rgbColor": sheet_style.rgb(sheet_style.AGENT_TAB_COLOR)}, \
        "a classic work tab had no colour: it takes the slate"
    new = sheets.tabs["Vendors"]
    assert f"'sheetId': {new}" not in repr(batch), "made in Midnight on this pass: not restyled again"
    assert len(sheets.rules[new]) == len(work_views.rule_requests(new))

    sheets.calls.clear()
    again = sheet_writer.setup(SID, svc=sheets, theme=True, work=(
        _want("t_a", "Hiring", "ours", recorded="Hiring"), _want("t_b", "Vendors", "ours", recorded="Vendors")))
    assert again.theme == sheet_writer.THEME_ALREADY and "batchUpdate:theme" not in sheets.names()
    assert len(sheets.rules[wid]) == 1 + len(work_views.rule_requests(wid))


def test_a_work_tab_she_deleted_is_not_in_the_restyle():
    sheets = current_sheet()
    sheet_writer.setup(SID, svc=sheets, work=(_want("t_a", "Hiring"), _want("t_b", "Vendors")))
    gone = sheets.tabs["Vendors"]
    sheets.delete_tab("Vendors")
    sheets.calls.clear()
    assert sheet_writer.setup(SID, svc=sheets, theme=True).theme == sheet_writer.THEME_APPLIED
    batch = _batch_of(sheets, "batchUpdate:theme")
    assert f"'sheetId': {gone}" not in repr(batch) and sheet_style.hide_gridlines(sheets.tabs["Hiring"]) in batch


# --------------------------------------------------------------------------- #
# The Closer's notes — the one write into her columns, and never over hers
# --------------------------------------------------------------------------- #


def test_closer_notes_land_only_in_blank_rows_and_never_over_hers():
    sheets = current_sheet()
    for row, (mid, status, note) in enumerate(
        [("blank", "", ""), ("status", "In progress", ""), ("noted", "", "call Asha first"),
         ("again", "", "Looks done — earlier write")], start=1,
    ):
        sheets.put("Inbox", row, COL_MESSAGE_ID - 1, mid)
        sheets.put("Inbox", row, COL_STATUS - 1, status)
        sheets.put("Inbox", row, COL_STATUS, note)
    notes = {m: "Looks done — approval granted. =HYPERLINK(1)" for m in ("blank", "status", "noted", "again", "gone")}

    found = sheet_writer.write_closer_notes(SID, notes, prefix="Looks done", svc=sheets)

    assert found == {"blank": sheet_writer.NOTE_WRITTEN, "status": sheet_writer.NOTE_HERS,
                     "noted": sheet_writer.NOTE_HERS, "again": sheet_writer.NOTE_ALREADY,
                     "gone": sheet_writer.NOTE_GONE}
    assert sheets.cell("Inbox", 1, COL_STATUS) == notes["blank"]
    assert sheets.cell("Inbox", 1, COL_STATUS - 1) == "", "her Status is never written"
    assert sheets.cell("Inbox", 2, COL_STATUS) == "" and sheets.cell("Inbox", 3, COL_STATUS) == "call Asha first"
    write = next(c[1] for c in sheets.calls if c[0] == "values.batchUpdate")
    assert write["body"]["valueInputOption"] == "RAW", "the note carries a model's words"
    assert [d["range"] for d in write["body"]["data"]] == ["Inbox!K2"]


def test_closer_notes_write_nothing_when_nothing_is_blank_and_refuse_a_foreign_layout():
    sheets = current_sheet()
    sheets.put("Inbox", 1, COL_MESSAGE_ID - 1, "m1")
    sheets.put("Inbox", 1, COL_STATUS - 1, "Done")
    assert sheet_writer.write_closer_notes(SID, {"m1": "Looks done — x"}, prefix="Looks done", svc=sheets) \
        == {"m1": sheet_writer.NOTE_HERS}
    assert not [c for c in sheets.calls if c[0] == "values.batchUpdate"]
    sheets.grid["Inbox"][0] = list(LEGACY_HEADERS)
    with pytest.raises(LayoutMismatch):
        sheet_writer.write_closer_notes(SID, {"m1": "Looks done — x"}, prefix="Looks done", svc=sheets)


# --------------------------------------------------------------------------- #
# Chat P1 (2026-12-09): ``read_chat_window`` — one batchGet, never a misread
# --------------------------------------------------------------------------- #

def _chat_sheet() -> FakeSheets:
    sheets = current_sheet()
    sheets.put("Inbox", 1, 0, "2026-09-17 10:05")
    sheets.put("Inbox", 1, COL_MESSAGE_ID - 1, "18c2aaaa0001")
    sheets.put("Inbox", 1, COL_STATUS - 1, "Done")
    sheets.put("Inbox", 1, COL_STATUS, "her note")
    sheet_writer.write_worktree(SID, [["NDA", "Request", "Overdue reply", "Reply", "2 days", "", "3", "link"]],
                                svc=sheets)
    sheets.calls.clear()
    return sheets


def test_read_chat_window_is_one_batch_get_of_the_two_headers_and_the_newest_rows():
    sheets = _chat_sheet()
    window = sheet_writer.read_chat_window(SID, worktree=True, deadline=None, svc=sheets)
    assert sheets.names() == ["values.batchGet"], "one call, whatever the size of the inbox"
    read = sheets.calls[0][1]
    assert read["ranges"] == ["Inbox!A1:Z1", "Inbox!A2:K401", "Worktree!A1:Z1", "Worktree!A2:H201"]
    assert window.worktree_state == sheet_writer.CHAT_WORKTREE_READ
    assert window.inbox[0][COL_MESSAGE_ID - 1] == "18c2aaaa0001"
    assert window.inbox[0][COL_STATUS - 1:COL_STATUS + 1] == ["Done", "her note"], "her columns too"
    assert window.worktree == [["NDA", "Request", "Overdue reply", "Reply", "2 days", "", "3", "link"]]


def test_read_chat_window_reads_the_worktree_link_as_stored_and_inbox_dates_as_shown():
    """Found on the owner's sheet (2026-12-09): Midnight shows the Worktree's
    Latest URL as "Open email" by number format, and the read asked for
    formatted values, so every row read "Open email" and no open conversation
    reached the chat. Still ONE batchGet: ``FORMULA`` answers the URL as
    stored, and ``FORMATTED_STRING`` keeps a real date the text the Inbox row
    parse reads instead of a serial number."""
    sheets = _chat_sheet()
    url = sheet_layout.message_link("18c2aaaa0001")
    sheets.put("Worktree", 1, 7, LinkCell(url))
    sheets.put("Inbox", 1, 0, RealDate("2026-09-17 10:05"))
    assert sheets._read("Worktree!H2")["values"] == [["Open email"]], "what the formatted read answered"
    assert sheets._read("Inbox!A2", "FORMULA")["values"][0][0] == RealDate("2026-09-17 10:05").serial

    window = sheet_writer.read_chat_window(SID, worktree=True, svc=sheets)
    assert sheets.names() == ["values.batchGet"], "still one read of the shared quota"
    read = sheets.calls[0][1]
    assert (read["valueRenderOption"], read["dateTimeRenderOption"]) == ("FORMULA", "FORMATTED_STRING")
    assert window.worktree[0][7] == url
    assert window.inbox[0][0] == "2026-09-17 10:05" and window.inbox[0][COL_MESSAGE_ID - 1] == "18c2aaaa0001"


def test_read_chat_window_does_not_ask_for_a_worktree_that_is_not_the_agents():
    sheets = _chat_sheet()
    window = sheet_writer.read_chat_window(SID, worktree=False, svc=sheets)
    assert sheets.calls[0][1]["ranges"] == ["Inbox!A1:Z1", "Inbox!A2:K401"]
    assert window.worktree is None and window.worktree_state == sheet_writer.CHAT_WORKTREE_NOT_OURS
    assert len(window.inbox) == 1


def test_read_chat_window_refuses_an_inbox_whose_header_is_not_the_current_one():
    sheets = _chat_sheet()
    sheets.grid["Inbox"][0] = list(LEGACY_HEADERS)
    with pytest.raises(LayoutMismatch):
        sheet_writer.read_chat_window(SID, worktree=True, svc=sheets)


def test_read_chat_window_leaves_out_a_worktree_whose_header_changed_and_keeps_the_inbox(caplog):
    sheets = _chat_sheet()
    sheets.put("Worktree", 0, 1, "Kind")
    with caplog.at_level(logging.WARNING):
        window = sheet_writer.read_chat_window(SID, worktree=True, svc=sheets)
    assert window.worktree is None and window.worktree_state == sheet_writer.CHAT_WORKTREE_LAYOUT
    assert len(window.inbox) == 1
    assert any("Worktree tab's header row is not the agent's" in r.getMessage() for r in caplog.records)


def test_read_chat_window_an_answer_short_of_a_range_or_a_refusal_is_unavailable(monkeypatch):
    sheets = _chat_sheet()
    real = sheets._values_batch_get
    monkeypatch.setattr(sheets, "_values_batch_get", lambda **kw: real(**{**kw, "ranges": kw["ranges"][:2]}))
    with pytest.raises(SheetsUnavailable, match="answered 2 of 4 ranges"):
        sheet_writer.read_chat_window(SID, worktree=True, svc=sheets)
    monkeypatch.undo()
    sheets.fail["values.batchGet"] = _http_error(403)
    with pytest.raises(sheet_writer.SheetsRefused):
        sheet_writer.read_chat_window(SID, worktree=True, svc=sheets)
