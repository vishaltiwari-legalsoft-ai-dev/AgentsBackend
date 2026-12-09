"""The Dashboard tab and today's plan as requests and cells — pure, no
Sheets. What is pinned here is what the sheet will hold: the creation batch
(one, atomic, markers last, no ``sheet_style.FORMAT_VERSION`` bump), formulas
that reference whole columns through the layout's constants, whose tab is
whose, the hourly repair, and the plan written RAW in chip order with the
notice the sheet shows — never the provider's own words."""

from __future__ import annotations

import importlib
import re
from datetime import datetime

import pytest

import app  # noqa: F401 — registers the agent roots on sys.path
from inbox_triage_agent import daily_plan, dashboard, sheet_layout, sheet_style
from inbox_triage_agent.daily_plan import Candidates, Fact, Suggestion
from inbox_triage_agent.sheet_layout import (
    COL_CATEGORY, COL_DATE, COL_DEADLINE, COL_FROM, COL_MESSAGE_ID, COL_NOTES, COL_STATUS,
    WORKTREE_HEADERS, column_letter, message_link,
)
from inbox_triage_agent.triage import TEAM_TIMEZONE
from inbox_triage_agent.worktree import STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_US, Process, values

SID = 712100
INBOX, UPCOMING, WORKTREE = 11, 22, 33


def _batch(meta: dict | None = None, **kw) -> list[dict]:
    return dashboard.creation_requests(
        meta or {}, sheet_id=SID, inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE, **kw,
    )


def _of(requests: list[dict], kind: str) -> list[dict]:
    return [r[kind] for r in requests if kind in r]


def _formulas(worktree_id: int | None = WORKTREE) -> dict:
    return {
        cell: want.value
        for cell, want in dashboard.formula_cells(
            inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=worktree_id,
        ).items() if want.kind == dashboard.FORMULA
    }


# --------------------------------------------------------------------------- #
# Creation — one batch, the whole tab, markers last
# --------------------------------------------------------------------------- #

def test_the_tab_is_added_leftmost_under_the_chosen_id_with_the_specs_grid():
    add = _of(_batch(), "addSheet")
    assert len(add) == 1
    props = add[0]["properties"]
    assert props["sheetId"] == SID and props["title"] == "Dashboard" and props["index"] == 0
    assert props["gridProperties"] == {
        "rowCount": 70, "columnCount": 17, "frozenRowCount": 1, "hideGridlines": True,
    }


def test_both_markers_close_the_batch_and_the_inbox_look_is_not_re_versioned():
    requests = _batch()
    tail = [r["createDeveloperMetadata"]["developerMetadata"] for r in requests[-2:]]
    assert [(m["metadataKey"], m["metadataValue"]) for m in tail] == [
        (dashboard.MARKER_KEY, str(SID)), (dashboard.FORMAT_KEY, dashboard.FORMAT_VERSION),
    ], "markers last: they exist exactly when the tab does"
    assert all(m["location"] == {"spreadsheet": True} for m in tail)
    created = {m["developerMetadata"]["metadataKey"] for m in _of(requests, "createDeveloperMetadata")}
    assert sheet_style.FORMAT_MARKER_KEY not in created
    assert sheet_style.FORMAT_VERSION == "2", "a bump would re-run the Inbox look on every sheet"


def test_stale_markers_are_dropped_before_the_tab_is_made():
    meta = {"developerMetadata": [
        {"metadataId": 5, "metadataKey": dashboard.MARKER_KEY, "metadataValue": "999"},
        {"metadataId": 6, "metadataKey": dashboard.FORMAT_KEY, "metadataValue": "1"},
        {"metadataId": 7, "metadataKey": sheet_style.FORMAT_MARKER_KEY, "metadataValue": "2"},
    ]}
    requests = _batch(meta)
    dropped = [r["deleteDeveloperMetadata"]["dataFilter"]["developerMetadataLookup"]["metadataId"]
               for r in requests if "deleteDeveloperMetadata" in r]
    assert dropped == [5, 6], "only the Dashboard's own markers; the Inbox look's stays"
    assert list(requests[2]) == ["addSheet"], "dropped first, then the tab"


def test_the_calculation_columns_are_hidden_and_the_whole_tab_carries_a_warning_only():
    requests = _batch()
    hidden = [d for d in _of(requests, "updateDimensionProperties") if "hiddenByUser" in d["properties"]]
    assert len(hidden) == 1
    rng = hidden[0]["range"]
    assert (rng["dimension"], rng["startIndex"], rng["endIndex"]) == ("COLUMNS", 6, 17), "G..Q"
    (protected,) = _of(requests, "addProtectedRange")
    assert protected["protectedRange"] == {
        "protectedRangeId": dashboard.PROTECTED_RANGE_ID, "range": {"sheetId": SID},
        "description": "Kept up to date by the Inbox Triage agent. Anything typed here may be replaced.",
        "warningOnly": True,
    }


def test_the_two_charts_have_their_ids_hidden_sources_and_anchors():
    charts = [c["chart"] for c in _of(_batch(), "addChart")]
    assert [c["chartId"] for c in charts] == [dashboard.CHART_DAILY_ID, dashboard.CHART_KINDS_ID]
    daily, kinds = (c["spec"] for c in charts)
    assert daily["hiddenDimensionStrategy"] == kinds["hiddenDimensionStrategy"] == "SHOW_ALL"
    assert "title" not in daily and "title" not in kinds

    def source(part) -> tuple:
        rng = part["sourceRange"]["sources"][0]
        return (rng["startColumnIndex"], rng["endColumnIndex"], rng["startRowIndex"], rng["endRowIndex"])

    basic = daily["basicChart"]
    assert (basic["chartType"], basic["legendPosition"], basic["headerCount"]) == ("COLUMN", "NO_LEGEND", 1)
    assert source(basic["domains"][0]["domain"]) == (11, 12, 0, 31), "L1:L31"
    assert [source(s["series"]) for s in basic["series"]] == [(12, 13, 0, 31)], "M1:M31"
    assert basic["series"][0]["colorStyle"]["rgbColor"] == sheet_style.rgb(sheet_style.BRAND_BLUE)
    basic = kinds["basicChart"]
    assert (basic["chartType"], basic["legendPosition"]) == ("BAR", "TOP_LEGEND")
    assert source(basic["domains"][0]["domain"]) == (14, 15, 0, 9), "O1:O9"
    assert [source(s["series"]) for s in basic["series"]] == [(15, 16, 0, 9), (16, 17, 0, 9)]
    assert [s["colorStyle"]["rgbColor"] for s in basic["series"]] == [
        sheet_style.rgb(sheet_style.BRAND_BLUE), sheet_style.rgb("#8A8F98")]
    assert all(s["dataLabel"] == {"type": "DATA", "placement": "OUTSIDE_END"} for s in basic["series"])
    anchors = [c["position"]["overlayPosition"] for c in charts]
    assert [(a["anchorCell"]["rowIndex"], a["anchorCell"]["columnIndex"]) for a in anchors] == [(26, 1), (41, 1)]
    assert [(a["widthPixels"], a["heightPixels"]) for a in anchors] == [(940, 260), (940, 300)]


def test_a_fixed_object_id_something_else_holds_is_left_to_sheets_to_choose():
    requests = _batch(taken_charts={dashboard.CHART_DAILY_ID}, taken_protected={dashboard.PROTECTED_RANGE_ID})
    charts = [c["chart"] for c in _of(requests, "addChart")]
    assert "chartId" not in charts[0] and charts[1]["chartId"] == dashboard.CHART_KINDS_ID
    assert "protectedRangeId" not in _of(requests, "addProtectedRange")[0]["protectedRange"]


def test_one_merge_only_and_the_widths_and_plan_rows_as_specified():
    requests = _batch()
    merges = _of(requests, "mergeCells")
    assert len(merges) == 1 and merges[0]["mergeType"] == "MERGE_ALL"
    rng = merges[0]["range"]
    assert (rng["startColumnIndex"], rng["endColumnIndex"], rng["startRowIndex"]) == (1, 5, 2), "B3:E3"
    widths = [d["properties"]["pixelSize"] for d in _of(requests, "updateDimensionProperties")
              if d["range"]["dimension"] == "COLUMNS" and "pixelSize" in d["properties"]]
    assert widths == [16, 110, 420, 300, 110, 16]
    heights = {}
    for d in _of(requests, "updateDimensionProperties"):
        if d["range"]["dimension"] == "ROWS":
            for row in range(d["range"]["startIndex"] + 1, d["range"]["endIndex"] + 1):
                heights[row] = d["properties"]["pixelSize"]
    assert heights[1] == sheet_style.Classic.HEADER_ROW_PIXELS and heights[3] == 44
    assert all(heights[r] == dashboard.COLLAPSED_ROW_PIXELS for r in range(4, 9)), "no plan yet"
    assert heights[12] == heights[15] == 36 and heights[60] == 24


def test_every_conditional_rule_is_tagged_and_the_stale_plan_greys_its_own_chips():
    rules = [r["addConditionalFormatRule"] for r in dashboard.rule_requests(SID)]
    assert [r["index"] for r in rules] == list(range(len(rules)))
    assert all(sheet_style.is_agent_rule(r["rule"]) for r in rules)
    conditions = [r["rule"]["booleanRule"]["condition"]["values"][0]["userEnteredValue"] for r in rules]
    assert conditions[0] == conditions[1] == (
        '=AND($G$3<>"", $G$3<TEXT(TODAY(),"yyyy-mm-dd"), N("agentos-a12")=0)')
    assert rules[1]["rule"]["booleanRule"]["format"]["textFormat"] == {
        "foregroundColor": sheet_style.rgb(sheet_style.Classic.DONE_TEXT), "bold": False}
    chips = conditions[2:2 + len(dashboard.CHIP_ORDER)]
    assert chips == [f'=AND($B4="{chip}", N("agentos-a12")=0)' for chip in dashboard.CHIP_ORDER]
    assert conditions[-1] == '=AND($K19="Overdue reply", N("agentos-a12")=0)'


# --------------------------------------------------------------------------- #
# Formulas — whole columns, from the layout's constants
# --------------------------------------------------------------------------- #

_REF = re.compile(r"\b(Inbox|Worktree)!([A-Z]+)(\d*)(?::([A-Z]+)(\d*))?")


def test_every_reference_into_inbox_or_worktree_is_a_whole_column():
    seen: dict[str, set[str]] = {"Inbox": set(), "Worktree": set()}
    for formula in _formulas().values():
        for tab, first, row1, last, row2 in _REF.findall(formula):
            assert not row1 and not row2, f"a row-numbered reference drifts: {tab}!{first}{row1}"
            assert last == first, f"one whole column per reference: {tab}!{first}:{last}"
            seen[tab].add(first)
    assert seen["Inbox"] == {
        column_letter(c)
        for c in (COL_DATE, COL_FROM, COL_CATEGORY, COL_DEADLINE, COL_MESSAGE_ID, COL_STATUS, COL_NOTES)
    }
    assert seen["Worktree"] == {
        column_letter(WORKTREE_HEADERS.index(n) + 1)
        for n in ("Process", "Status", "Next action", "Waiting since", "Due", "Latest")
    }


def test_only_conversations_that_ask_something_of_her_are_counted_or_listed():
    """The Worktree calls an FYI nobody answered an Overdue reply. The
    Dashboard counts and lists a row only when its Next action or its Due cell
    holds something — the two cells ``worktree.values`` leaves empty for that
    FYI."""
    def col(name: str) -> str:
        letter = column_letter(WORKTREE_HEADERS.index(name) + 1)
        return f"Worktree!{letter}:{letter}"

    asks = f'(({col("Next action")}<>"")+({col("Due")}<>"")>0)'
    overdue, waiting = (f'({col("Status")}="{s}")' for s in (STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_US))
    formulas = _formulas()
    assert formulas[(7, 9)] == f"=IFERROR(SUMPRODUCT({overdue}*{asks}),0)"
    assert formulas[(2, 12)] == f'=IFERROR(SUMPRODUCT(({waiting}+{overdue})*{asks}),"")'
    assert f"ROW({col('Process')})>1,({waiting}+{overdue})*{asks})" in formulas[(7, 19)], "the list"
    assert "COUNTIF" not in formulas[(7, 9)] + formulas[(2, 12)] + formulas[(7, 19)], "never by status alone"
    assert dashboard.static_cells()[(3, 12)].value == (
        "Waiting on you: only conversations that ask something of you"), "why it is fewer than the tab's rows"

    def cells(**kw) -> dict:
        process = Process(thread_id="t", title="New printer", type_label="FYI", status=STATUS_OVERDUE_REPLY,
                          waiting_days=9, mails=1, latest_link="", **{"next_action": "", "due": None, **kw})
        return dict(zip(WORKTREE_HEADERS, values(process)))

    assert (cells()["Next action"], cells()["Due"]) == ("", ""), "an FYI: neither, so never counted"
    assert cells(next_action="Reply.")["Next action"] and cells(due=datetime(2026, 12, 4).date())["Due"]


#: B13, D13, B14, D14 as every Dashboard held them until 2026-12-09: open
#: deadlines by Status alone, so a row the Closer had marked "Looks done"
#: was still counted overdue or due soon.
_PRE_LOOKS_DONE = {
    (2, 13): '=IFERROR(LET(dl,Inbox!G:G,st,Inbox!J:J,k,ARRAYFORMULA(IF(ISNUMBER(dl),TEXT(dl,"yyyy-mm-dd"),'
             'dl&"")),SUMPRODUCT((ROW(dl)>1)*(k<>"")*(st<>"Done")*(k<TEXT(TODAY(),"yyyy-mm-dd")))),"")',
    (4, 13): '=IFERROR(IF($G$8=0,"Fills in as emails arrive",IF(N($B$13)=0,"Nothing is past its deadline",'
             'LET(dl,Inbox!G:G,st,Inbox!J:J,k,ARRAYFORMULA(IF(ISNUMBER(dl),TEXT(dl,"yyyy-mm-dd"),dl&"")),'
             'o,INDEX(SORT(FILTER(k,ROW(dl)>1,k<>"",st<>"Done",k<TEXT(TODAY(),"yyyy-mm-dd"))),1),'
             '"Not marked Done; the oldest was due "&TEXT(DATE(LEFT(o,4),MID(o,6,2),RIGHT(o,2)),"d mmm")))),'
             '"Can\'t read the Inbox tab. The agent repairs this within the hour.")',
    (2, 14): '=IFERROR(LET(dl,Inbox!G:G,st,Inbox!J:J,k,ARRAYFORMULA(IF(ISNUMBER(dl),TEXT(dl,"yyyy-mm-dd"),'
             'dl&"")),SUMPRODUCT((ROW(dl)>1)*(k<>"")*(st<>"Done")*(k>=TEXT(TODAY(),"yyyy-mm-dd"))'
             '*(k<=TEXT(TODAY()+6,"yyyy-mm-dd")))),"")',
    (4, 14): '=IFERROR(IF($G$8=0,"Fills in as emails arrive",IF(N($B$14)=0,"No deadlines in the next 7 days",'
             'LET(dl,Inbox!G:G,st,Inbox!J:J,k,ARRAYFORMULA(IF(ISNUMBER(dl),TEXT(dl,"yyyy-mm-dd"),dl&"")),'
             's,SUMPRODUCT((ROW(dl)>1)*(k<>"")*(st<>"Done")*(k>=TEXT(TODAY(),"yyyy-mm-dd"))'
             '*(k<=TEXT(TODAY()+1,"yyyy-mm-dd"))),IF(s=0,"None due today or tomorrow",'
             's&" due today or tomorrow")))),"Can\'t read the Inbox tab. The agent repairs this within the hour.")',
}


def test_no_deadline_is_counted_or_listed_open_once_the_closer_has_marked_it_looks_done():
    """Every Dashboard term that reads open deadlines off Status carries the
    Looks-done term beside it — Upcoming's own rule, so "Overdue deadlines"
    and "Deadlines in the next 7 days" count the rows their link opens. The
    term is ``sheet_layout.looks_done`` over the LET's names, and the LET
    binds those names to her Status and Notes columns; what the term means
    row by row is pinned against ``closer.ours`` in the layout's tests."""
    term = sheet_layout.looks_done("st", "nt")
    assert dashboard._LOOKS_DONE == term
    status, notes = (f"Inbox!{column_letter(c)}:{column_letter(c)}" for c in (COL_STATUS, COL_NOTES))
    formulas = _formulas()
    deadline_cells = {(2, 13), (4, 13), (2, 14), (4, 14)}
    for cell in deadline_cells:
        f = formulas[cell]
        assert f"st,{status},nt,{notes}," in f, f"{dashboard.a1(cell)} binds Status and Notes"
        assert f.count('st<>"Done"') == f.count(f"{term}=0") >= 1, f"{dashboard.a1(cell)}: {f}"
    assert f'st<>"Done",{term}=0,k<' in formulas[(4, 13)], "the oldest overdue one is looked for among open rows"
    reads_status = {cell for cell, f in formulas.items() if 'st<>"Done"' in f or status in f}
    assert reads_status == deadline_cells, "nothing else on the tab decides open from Inbox Status"


def test_an_existing_dashboard_with_the_status_only_counts_is_repaired_on_the_next_hourly_check():
    """How the owner's sheet gets the change: no version marker — the hourly
    repair compares every formula with what the sheet stores and rewrites
    the ones that differ. The four old deadline formulas, and only they, are
    entered again with the Looks-done term."""
    wanted = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE)
    grid = _grid_of(wanted)
    for (col, row), old in _PRE_LOOKS_DONE.items():
        assert not wanted[(col, row)].matches(old), dashboard.a1((col, row))
        grid[row - 1][col - 1] = old
    requests = dashboard.repair_requests(SID, wanted, grid)
    written = {(r["updateCells"]["start"]["columnIndex"] + 1, r["updateCells"]["start"]["rowIndex"] + 1):
               r["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]["formulaValue"] for r in requests}
    assert set(written) == set(_PRE_LOOKS_DONE)
    assert all(written[cell] == wanted[cell].value and "Looks done" in written[cell] for cell in written)
    assert dashboard.repair_requests(SID, wanted, _grid_of(wanted)) == [], "and then the sheet is quiet"


def test_a_new_dashboard_is_made_with_the_looks_done_counts():
    """A brand-new sheet (the CEO's) gets the Dashboard in one creation batch
    built from the same ``formula_cells``."""
    entered = {
        (r["start"]["columnIndex"] + 1, r["start"]["rowIndex"] + 1):
            r["rows"][0]["values"][0].get("userEnteredValue", {}).get("formulaValue")
        for r in _of(_batch(), "updateCells") if r.get("start") and len(r.get("rows") or []) == 1
        and len(r["rows"][0].get("values") or []) == 1
    }
    wanted = _formulas()
    for cell in _PRE_LOOKS_DONE:
        assert entered.get(cell) == wanted[cell], dashboard.a1(cell)
        assert f"{dashboard._LOOKS_DONE}=0" in entered[cell]


def test_a_column_that_moves_in_the_layout_moves_every_formula_with_it(monkeypatch):
    """Built from the constants, not typed: move Deadline and the Worktree's
    Status, rebuild, and no formula still points at the old letters."""
    before = _formulas()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sheet_layout, "COL_DEADLINE", 26)  # Z
            patch.setattr(sheet_layout, "WORKTREE_HEADERS", tuple(reversed(WORKTREE_HEADERS)))
            importlib.reload(dashboard)
            moved = _formulas()
    finally:
        importlib.reload(dashboard)
    old_deadline = f"Inbox!{column_letter(COL_DEADLINE)}:"
    assert any(old_deadline in f for f in before.values())
    assert not any(old_deadline in f for f in moved.values())
    assert any("Inbox!Z:Z" in f for f in moved.values())
    old_status = f"Worktree!{column_letter(WORKTREE_HEADERS.index('Status') + 1)}:"
    assert any(old_status in f for f in before.values())
    new_status = column_letter(len(WORKTREE_HEADERS) - WORKTREE_HEADERS.index("Status"))
    assert any(f"Worktree!{new_status}:{new_status}" in f for f in moved.values())


def test_the_links_open_the_tabs_by_their_ids_and_the_headline_never_says_india():
    cells = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE)
    assert cells[(5, 12)].value == '=HYPERLINK("#gid=33","Open Worktree")'
    assert cells[(5, 13)].value == cells[(5, 14)].value == '=HYPERLINK("#gid=22","Open Upcoming")'
    assert cells[(5, 15)].value == '=HYPERLINK("#gid=11","Open Inbox")'
    words = " ".join(str(w.value) for w in [*cells.values(), *dashboard.static_cells().values()])
    words += " ".join(v for k, v in vars(dashboard).items() if k.startswith("NOTICE_") and isinstance(v, str))
    assert "India" not in words, "the plan follows the sheet's own zone (decisions #4)"
    assert dashboard.FOOTNOTE_TEXT == (
        "The agent writes this plan each morning at about 8:00. Everything below updates on its own.")


def test_a_worktree_of_hers_is_never_read_and_the_cells_that_would_say_why():
    cells = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=None)
    assert not any("Worktree!" in str(w.value) for w in cells.values() if w.kind == dashboard.FORMULA)
    assert cells[(4, 12)] == dashboard.Want(dashboard.TEXT, "Unavailable: your sheet has its own Worktree tab")
    assert cells[(3, 19)] == dashboard.Want(dashboard.TEXT, "Unavailable: your sheet has its own Worktree tab")
    assert cells[(7, 9)] == dashboard.Want(dashboard.NUMBER, 0)
    assert all(cells[c].kind == dashboard.BLANK for c in ((2, 12), (5, 12), (2, 24), (7, 19)))


def test_a_month_with_no_mail_is_decided_before_the_query_can_group_the_error_into_a_row():
    """On the throwaway sheet the spec's form showed "1 | No emails … | #N/A"
    for an empty 30-day window: QUERY grouped FILTER's #N/A into a row and
    the IFERROR under ARRAYFORMULA patched it cell by cell."""
    senders = _formulas()[(7, 60)]
    guard = senders.index("IF(ISERROR(ROWS(from)),")
    assert guard < senders.index("QUERY("), "the empty window never reaches QUERY"
    fallback = '{"",IF($G$8=0,"Fills in as emails arrive","No emails in the last 30 days"),""}'
    assert senders.count(fallback) == 2, "the same three cells for no mail and for a read error"


def test_the_per_day_and_per_kind_counts_are_native_countifs_not_a_map_over_every_row():
    """The SUMPRODUCT forms cost every read of a 21k-row sheet ~3.6s of
    recalculation on the throwaway sheet; the COUNTIF forms gave the same
    numbers for nothing (decisions #5, measured 2026-12-02)."""
    formulas = _formulas()
    for cell in ((13, 2), (16, 2), (17, 2)):
        assert "COUNTIF" in formulas[cell] and "SUMPRODUCT(--" not in formulas[cell]
        assert "(k>=s)" not in formulas[cell]
    assert 'TEXT(TODAY()-SEQUENCE(7,1,7),"yyyy-mm-dd")' in formulas[(17, 2)], "the 7 days before"


# --------------------------------------------------------------------------- #
# Whose tab it is
# --------------------------------------------------------------------------- #

def _meta(*markers: str) -> dict:
    return {"developerMetadata": [
        {"metadataId": i, "metadataKey": dashboard.MARKER_KEY, "metadataValue": value}
        for i, value in enumerate(markers, start=1)
    ]}


def test_the_marker_beats_the_title_and_a_bare_title_is_hers():
    assert dashboard.standing(_meta("50"), {"Inbox": 1, "Board": 50}) == (dashboard.OURS, 50)
    assert dashboard.standing(_meta("50"), {"Dashboard": 50}) == (dashboard.OURS, 50)
    assert dashboard.standing({}, {"Inbox": 1, "Dashboard": 7}) == (dashboard.CLAIMED, None)
    assert dashboard.standing(_meta("50"), {"Dashboard": 7}) == (dashboard.CLAIMED, None), \
        "ours was deleted and she made her own: hers"
    assert dashboard.standing(_meta("50", "junk"), {"Inbox": 1}) == (dashboard.ABSENT, None)


def test_a_new_tab_steps_over_an_id_a_tab_already_has():
    assert dashboard.free_sheet_id({"Inbox": 1}) == dashboard.PREFERRED_SHEET_ID
    assert dashboard.free_sheet_id({"Inbox": dashboard.PREFERRED_SHEET_ID}) == dashboard.PREFERRED_SHEET_ID + 1
    assert dashboard.quote_tab("Her 'board'") == "'Her ''board'''"


# --------------------------------------------------------------------------- #
# The hourly repair
# --------------------------------------------------------------------------- #

def _grid_of(cells: dict) -> list[list]:
    grid: list[list] = [[] for _ in range(dashboard.ROW_COUNT)]
    for (col, row), want in cells.items():
        line = grid[row - 1]
        while len(line) < col:
            line.append("")
        line[col - 1] = want.value if want.kind != dashboard.BLANK else ""
    return grid


def test_nothing_is_rewritten_when_every_formula_is_as_wanted_whatever_sheets_did_to_its_spacing():
    wanted = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE)
    grid = _grid_of(wanted)
    grid[7][6] = grid[7][6].replace(",", ", ").lower()  # G8 re-spaced and re-cased by Sheets
    assert dashboard.repair_requests(SID, wanted, grid) == []


def test_a_ref_error_left_by_a_deleted_tab_is_rewritten_and_nothing_else():
    wanted = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE)
    grid = _grid_of(wanted)
    grid[7][6] = "=IFERROR(MAX(0,COUNTA(#REF!)-1),0)"  # G8 after Inbox was deleted
    grid[11][4] = '=HYPERLINK("#gid=1","Open Worktree")'  # E12: the old tab id
    requests = dashboard.repair_requests(SID, wanted, grid)
    assert [(r["updateCells"]["start"]["rowIndex"], r["updateCells"]["start"]["columnIndex"])
            for r in requests] == [(7, 6), (11, 4)]
    assert requests[0]["updateCells"]["rows"][0]["values"][0] == {
        "userEnteredValue": {"formulaValue": wanted[(7, 8)].value}}


def test_a_worktree_that_became_hers_turns_its_formulas_into_the_static_words():
    ours = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE)
    hers = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=None)
    requests = dashboard.repair_requests(SID, hers, _grid_of(ours))
    written = {(r["updateCells"]["start"]["columnIndex"] + 1, r["updateCells"]["start"]["rowIndex"] + 1):
               r["updateCells"]["rows"][0]["values"][0] for r in requests}
    assert written[(4, 12)] == {"userEnteredValue": {"stringValue": dashboard.WORKTREE_IS_HERS}}
    assert written[(7, 9)] == {"userEnteredValue": {"numberValue": 0}}
    assert written[(2, 12)] == {} and written[(7, 19)] == {}, "cleared"
    assert dashboard.repair_requests(SID, hers, _grid_of(hers)) == []


def test_the_look_is_re_applied_without_duplicating_her_rules_or_the_charts():
    her_rule = {"booleanRule": {"condition": {"values": [{"userEnteredValue": "=A1>0"}]}}}
    agent_rule = {"booleanRule": {"condition": {"values": [{"userEnteredValue": sheet_style.tagged("A1")}]}}}
    live = {"sheets": [{"properties": {"sheetId": SID}, "conditionalFormats": [her_rule, agent_rule, agent_rule],
                        "charts": [{"chartId": 1}]}]}
    meta = {"developerMetadata": [{"metadataId": 9, "metadataKey": dashboard.FORMAT_KEY, "metadataValue": "0"}]}
    requests = dashboard.restyle_requests(meta, live, sheet_id=SID)
    assert [r["deleteConditionalFormatRule"]["index"] for r in requests if "deleteConditionalFormatRule" in r] == [2, 1]
    assert [r["addConditionalFormatRule"]["index"] for r in requests if "addConditionalFormatRule" in r][0] == 1
    assert not _of(requests, "addChart"), "the tab has its charts"
    assert not _of(requests, "addSheet") and not _of(requests, "updateCells"), "no content, no new tab"
    marker = requests[-1]["createDeveloperMetadata"]["developerMetadata"]
    assert (marker["metadataKey"], marker["metadataValue"]) == (dashboard.FORMAT_KEY, dashboard.FORMAT_VERSION)


# --------------------------------------------------------------------------- #
# Today's plan as cells
# --------------------------------------------------------------------------- #

def _fact(fid: str, kind: str, *, status: str = "", due: int | None = None) -> Fact:
    return Fact(id=fid, type=kind, link_message_id=fid.split(":")[1], status=status,
                payload={"id": fid, "type": kind, "due_in_days": due})


def _suggestion(text: str, kind: str, *cites: str) -> Suggestion:
    return Suggestion(text=text, kind=kind, why=f"why {text}", cites=tuple(cites),
                      links=tuple(message_link(c.split(":")[1]) for c in cites))


CANDIDATES = Candidates(today=datetime(2026, 12, 2).date(), facts=(
    _fact("thread:t1", daily_plan.FACT_THREAD, status=STATUS_OVERDUE_REPLY),
    _fact("thread:t2", daily_plan.FACT_THREAD, status=STATUS_WAITING_ON_US),
    _fact("mail:m1", daily_plan.FACT_DEADLINE, due=-2),
    _fact("mail:m2", daily_plan.FACT_DEADLINE, due=1),
    _fact("sender:s1", daily_plan.FACT_SENDER),
))


def test_chips_are_decided_by_code_and_rows_go_most_urgent_first_keeping_the_models_order_within():
    suggestions = [
        _suggestion("Unsubscribe from the digest.", "tidy", "sender:s1"),
        _suggestion("Answer Priya.", "reply", "thread:t2"),
        _suggestion("Answer Rahul, five days late.", "reply", "thread:t1"),
        _suggestion("Chase the vendor.", "follow_up", "thread:t2"),
        _suggestion("Send the NDA before tomorrow.", "deadline", "mail:m2"),
        _suggestion("File the overdue return.", "deadline", "mail:m1"),
    ]
    rows = dashboard.plan_rows(suggestions, CANDIDATES)
    assert [(r.chip, r.text) for r in rows] == [
        ("Overdue", "File the overdue return."),
        ("Due soon", "Send the NDA before tomorrow."),
        ("Overdue reply", "Answer Rahul, five days late."),
        ("Reply", "Answer Priya."),
        ("Chasing", "Chase the vendor."),
    ], "tidy-up falls off the end of five rows; the model's order is kept within a chip"
    assert rows[0].link == message_link("m1")


def test_the_headline_counts_the_rows_and_tidy_only_is_not_urgent():
    row = dashboard.PlanRow("Reply", "Answer Priya.", "why", "")
    tidy = dashboard.PlanRow("Tidy up", "Unsubscribe.", "why", "")
    assert dashboard.headline_for([row]) == "1 thing for today."
    assert dashboard.headline_for([row, tidy]) == "2 things for today, most urgent first."
    assert dashboard.headline_for([tidy]) == "Nothing urgent today. 1 idea to make your inbox quieter."
    assert dashboard.headline_for([tidy, tidy]) == "Nothing urgent today. 2 ideas to make your inbox quieter."


def _cells(requests: list[dict]) -> dict:
    out = {}
    for request in requests:
        body = request.get("updateCells")
        if not body:
            continue
        start = body["start"]
        for dr, line in enumerate(body["rows"]):
            for dc, value in enumerate(line["values"]):
                out[(start["columnIndex"] + dc + 1, start["rowIndex"] + dr + 1)] = value
    return out


def test_the_plan_is_written_raw_with_the_link_as_a_text_run_and_rows_sized_to_their_text():
    hostile = dashboard.PlanRow("Reply", '=IMPORTXML("http://x","//a")', "=1+1", message_link("m1"))
    long = dashboard.PlanRow("Due soon", "x" * 121, "why", message_link("m2"))
    requests = dashboard.plan_requests(
        SID, date_iso="2026-12-02", state="ok", headline="2 things for today, most urgent first.",
        notice="", rows=[hostile, long],
    )
    cells = _cells(requests)
    for value in cells.values():
        assert set(value.get("userEnteredValue") or {}) <= {"stringValue"}, "RAW: never a formula"
    assert cells[(7, 3)]["userEnteredValue"]["stringValue"] == "2026-12-02"
    assert cells[(7, 4)]["userEnteredValue"]["stringValue"] == "Wed 2 Dec"
    assert cells[(7, 6)] == {} and cells[(7, 7)]["userEnteredValue"]["stringValue"] == "ok"
    assert cells[(3, 4)]["userEnteredValue"]["stringValue"] == '=IMPORTXML("http://x","//a")'
    assert cells[(5, 4)] == {
        "userEnteredValue": {"stringValue": "Open email"},
        "textFormatRuns": [{"startIndex": 0, "format": {
            "link": {"uri": message_link("m1")}, "foregroundColor": sheet_style.rgb(sheet_style.BRAND_BLUE),
            "underline": True}}],
        # Sheets keeps a whole-cell run as the cell's own link (throwaway sheet, 2026-12-02)
        "userEnteredFormat": {"textFormat": {"link": {"uri": message_link("m1")}}},
    }
    assert all(cells[(c, r)] == {} for r in (6, 7, 8) for c in (2, 3, 4, 5)), "unused rows cleared"
    rows_body = next(r["updateCells"] for r in requests if r["updateCells"]["start"]["rowIndex"] == 3
                     if "updateCells" in r)
    assert rows_body["fields"] == "userEnteredValue,textFormatRuns,userEnteredFormat.textFormat.link", \
        "a cleared row loses its link too — the run and the cell-level link Sheets turns it into"
    heights = {d["updateDimensionProperties"]["range"]["startIndex"] + 1: d["updateDimensionProperties"]["properties"]["pixelSize"]
               for d in requests if "updateDimensionProperties" in d}
    assert heights == {4: 44, 5: 60, 6: 2, 7: 2, 8: 2}


def test_the_notice_alone_touches_only_g6():
    (request,) = dashboard.notice_requests(SID, "Today's plan isn't ready.")
    assert request["updateCells"]["start"] == {"sheetId": SID, "rowIndex": 5, "columnIndex": 6}
    assert request["updateCells"]["rows"] == [{"values": [{"userEnteredValue": {"stringValue": "Today's plan isn't ready."}}]}]


def test_a_stored_row_is_shown_again_only_with_a_known_chip_and_a_link_code_built():
    assert dashboard.PlanRow.from_doc({"chip": "Reply", "text": "t", "why": "w", "link": "javascript:x"}).link == ""
    assert dashboard.PlanRow.from_doc({"chip": "Boss says", "text": "t"}) is None
    assert dashboard.PlanRow.from_doc({"chip": "Reply", "link": message_link("m9")}).link == message_link("m9")


def test_the_layout_has_a_row_for_every_suggestion_the_plan_may_return():
    assert daily_plan.MAX_SUGGESTIONS <= dashboard.PLAN_ROWS


# --------------------------------------------------------------------------- #
# When — and what G6 says meanwhile
# --------------------------------------------------------------------------- #

def _at(hour: int, minute: int = 5, day: int = 2) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TEAM_TIMEZONE)


def _tried(hour: int, *, code: str = "timeout", retry: bool = True, attempts: int = 1, day: int = 2) -> dict:
    return {"day": f"2026-12-0{day}", "outcome": "unavailable", "code": code, "retry": retry,
            "attempts": attempts, "attempt_hour": hour}


def test_the_plan_is_due_once_a_day_from_eight_and_retried_only_on_the_hour_after_a_retry_failure():
    assert not dashboard.plan_due({}, _at(7, 59))
    assert dashboard.plan_due({}, _at(8, 0))
    assert not dashboard.plan_due({"day": "2026-12-02", "outcome": "ok"}, _at(9))
    assert not dashboard.plan_due({"day": "2026-12-02", "outcome": "empty"}, _at(9))
    assert not dashboard.plan_due(_tried(8), _at(8, 30)), "never twice inside one hour"
    assert dashboard.plan_due(_tried(8), _at(9, 0))
    assert dashboard.plan_due(_tried(9, attempts=2), _at(10, 0))
    assert not dashboard.plan_due(_tried(10, attempts=3), _at(10, 50)), "three a day"
    assert not dashboard.plan_due(_tried(8, code="refused", retry=False), _at(9)), "not worth a retry"
    assert not dashboard.plan_due({}, _at(11, 0)), "the window closes at 11:00"
    assert dashboard.plan_due(_tried(10, attempts=3, day=1), _at(8, day=2)), "a new day starts over"


def test_the_sheet_shows_its_own_words_for_every_reason_and_never_the_providers():
    def notice(plan, hour=9):
        return dashboard.notice_for(plan, _at(hour), ready=True)

    assert notice(_tried(8)) == (
        "Today's plan isn't ready: the AI service is not available right now. "
        "The agent tries again at about 9:00.")
    assert notice(_tried(9, attempts=2), hour=9).endswith("tries again at about 10:00.")
    assert notice(_tried(10, attempts=3), hour=10) == (
        "Today's plan could not be written: the AI service was not available this morning. "
        "The next one is due tomorrow at about 8:00.")
    assert notice(_tried(8, code="refused", retry=False)) == (
        "Today's plan could not be written: the AI service declined the request. "
        "The next one is due tomorrow at about 8:00.")
    assert "could not be read" in notice(_tried(8, code="bad_output", retry=False))
    assert "tied to your emails" in notice(_tried(8, code="ungrounded", retry=False))
    for unknown in ("missed_alarm", "a_code_added_next_month"):
        assert notice(_tried(8, code=unknown, retry=False)) == (
            "Today's plan could not be written. The next one is due tomorrow at about 8:00.")
    assert notice({"day": "2026-12-02", "outcome": "ok"}) == ""
    assert "OpenRouter" not in " ".join(
        notice(_tried(8, code=c, retry=r)) for c, r in (("account_refused", True), ("no_model", True)))


def test_before_the_first_plan_and_while_the_mail_is_read_the_notice_says_when():
    assert dashboard.notice_for({}, _at(9), ready=False) == dashboard.NOTICE_BACKFILL
    assert dashboard.notice_for({}, _at(7), ready=True) == "Your first plan arrives today at about 8:00."
    assert dashboard.notice_for({}, _at(9), ready=True) == ""
    assert dashboard.notice_for({}, _at(14), ready=True) == "Your first plan arrives tomorrow at about 8:00."
    assert dashboard.notice_for({"date": "2026-12-01"}, _at(14), ready=True) == "", \
        "not her first: the headline already says the plan is yesterday's"
    assert dashboard.notice_for({}, _at(9), ready=True, connected=False) == (
        "Gmail is disconnected, so no new plan is being written. Reconnect it in AgentOS to resume.")


@pytest.mark.parametrize("raw,on", [
    ("", True), ("1", True), ("on", True), ("0", False), ("false", False), ("OFF", False), (" no ", False),
])
def test_the_kill_switches_default_on_and_read_the_usual_off_words(monkeypatch, raw, on):
    monkeypatch.setenv("INBOX_DASHBOARD", raw)
    monkeypatch.setenv("INBOX_DAILY_PLAN", raw)
    assert dashboard.dashboard_enabled() is on and dashboard.daily_plan_enabled() is on


# --------------------------------------------------------------------------- #
# Adversarial pass, 2026-12-02 — defects reproduced live on the throwaway sheet
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("title", ["dashboard", "DASHBOARD", "DashBoard"])
def test_a_tab_named_dashboard_in_any_case_is_hers_because_sheets_titles_ignore_case(title):
    """DEFECT: Sheets refused addSheet "dashboard"/"DASHBOARD" beside an
    existing "Dashboard" (throwaway sheet, 2026-12-02) — titles are unique
    regardless of case. An exact-case match calls her tab ``absent``, and the
    creation batch that follows can never succeed."""
    assert dashboard.standing({}, {"Inbox": 1, "Upcoming": 2, title: 5}) == (dashboard.CLAIMED, None)


def test_the_senders_address_is_the_last_angle_group_not_one_inside_the_display_name():
    r"""DEFECT (live, throwaway sheet 2026-12-02): a From cell of
    ``"A <b> C" <a@z.test>`` showed Address "b" in "Who emails you most" and
    its "See their emails" link searched ``from:b``. The name half of the
    same formula strips only the TRAILING ``<...>`` (``\s*$``); the address
    half takes the FIRST one. Checked here with the formula's own pattern."""
    senders = _formulas()[(7, 60)]
    pattern = re.search(r'REGEXEXTRACT\(from,"([^"]+)"\)', senders).group(1)
    found = re.search(pattern, '"A <b> C" <a@z.test>')
    assert found and found.group(1) == "a@z.test", f"pattern {pattern!r} reads {found and found.group(1)!r}"


def test_restyling_a_dashboard_leaves_the_rows_of_the_plan_it_is_showing_alone():
    """LATENT DEFECT: ``restyle_requests`` re-sends ``look_requests``, which
    sets rows 4-8 to 2px ("plan rows start collapsed") — right for a new tab,
    wrong for one already showing today's plan. On the first bump of
    ``dashboard.FORMAT_VERSION`` every Dashboard's plan rows go to 2px, and
    the plan block is rewritten only by a new plan or a re-made tab, so the
    plan stays unreadable until the next morning."""
    live = {"sheets": [{"properties": {"sheetId": SID}, "conditionalFormats": [], "charts": [{"chartId": 1}]}]}
    requests = dashboard.restyle_requests({}, live, sheet_id=SID)
    plan_rows = set(range(dashboard.PLAN_FIRST_ROW - 1, dashboard.PLAN_LAST_ROW))  # 0-based
    squashed = [
        r["updateDimensionProperties"] for r in requests
        if "updateDimensionProperties" in r
        and r["updateDimensionProperties"]["range"]["dimension"] == "ROWS"
        and plan_rows & set(range(r["updateDimensionProperties"]["range"]["startIndex"],
                                  r["updateDimensionProperties"]["range"]["endIndex"]))
    ]
    assert not squashed, f"a restyle resizes the plan's rows: {squashed}"


# --------------------------------------------------------------------------- #
# Fixes after the adversarial pass
# --------------------------------------------------------------------------- #

def _wired_meta(value: str) -> dict:
    return {"developerMetadata": [{"metadataId": 3, "metadataKey": dashboard.WIRED_KEY, "metadataValue": value}]}


def test_the_ids_the_formulas_were_entered_against_decide_what_is_entered_again():
    ids = {"inbox_id": INBOX, "upcoming_id": UPCOMING, "worktree_id": WORKTREE}
    record = dashboard.wired_value(**ids)
    assert record == "inbox=11;upcoming=22;worktree=33"
    assert dashboard.rewired_tabs(_wired_meta(record), **ids) == set()
    assert dashboard.rewired_tabs({}, **ids) == {"Inbox", "Upcoming", "Worktree"}, "no record: all"
    assert dashboard.rewired_tabs(_wired_meta(record), **{**ids, "inbox_id": 99}) == {"Inbox"}
    assert dashboard.rewired_tabs(_wired_meta(record), made={"Worktree"}, **ids) == {"Worktree"}, \
        "made on this pass, even under an id that happens to match"
    assert dashboard.rewired_tabs(_wired_meta("inbox=11;upcoming=22;worktree=-"), **ids) == {"Worktree"}, \
        "hers became the agent's"
    creation = _batch()
    created = [r["createDeveloperMetadata"]["developerMetadata"] for r in creation if "createDeveloperMetadata" in r]
    assert {"metadataKey": dashboard.WIRED_KEY, "metadataValue": record} in [
        {k: m[k] for k in ("metadataKey", "metadataValue")} for m in created]


def test_rewiring_a_tab_re_enters_every_formula_that_reads_it_even_when_its_text_is_right():
    wanted = dashboard.formula_cells(inbox_id=INBOX, upcoming_id=UPCOMING, worktree_id=WORKTREE)
    grid = _grid_of(wanted)
    rewired = {(r["updateCells"]["start"]["columnIndex"] + 1, r["updateCells"]["start"]["rowIndex"] + 1)
               for r in dashboard.repair_requests(SID, wanted, grid, rewire={"Worktree"})}
    assert rewired == {c for c, w in wanted.items() if dashboard.reads_tab(w, "Worktree")}
    assert (2, 12) in rewired and (7, 19) in rewired and (7, 9) in rewired, "B12, the spill, G9"


@pytest.mark.parametrize("locale,comma", [
    ("en_US", True), ("en_GB", True), ("hi_IN", True), ("ja_JP", True), ("es_MX", True), ("", True), (None, True),
    ("de_DE", False), ("fr_FR", False), ("pt_BR", False), ("es_ES", False), ("xx_YY", False),
])
def test_only_comma_separator_locales_get_a_dashboard(locale, comma):
    assert dashboard.comma_locale(locale) is comma


def test_a_formula_shown_with_another_locales_separators_is_the_same_formula():
    want = dashboard.Want(dashboard.FORMULA, '=IFERROR(REGEXEXTRACT(A1,"\\d+;x"),{"",B1,""})')
    assert want.matches('=IFERROR(REGEXEXTRACT(A1;"\\d+;x");{""\\B1\\""})'), "; and \\ outside strings"
    assert not want.matches('=IFERROR(REGEXEXTRACT(A1;"\\d+,x");{""\\B1\\""})'), "inside a string it counts"
    assert dashboard.commas('=IF(A1;"a;b";C1)') == '=IF(A1,"a;b",C1)'


def test_a_plan_two_or_more_days_old_says_no_new_plan_and_not_yesterdays_notice():
    headline = _formulas()[dashboard.HEADLINE]
    two_days = headline.index('IF($G$3<TEXT(TODAY()-1,"yyyy-mm-dd"),"No new plan since "&$G$4&')
    assert two_days < headline.index('"This plan is from "'), "decided before the notice is read"
    assert ': the agent could not write one. The Inbox Triage panel shows why."' in headline
    assert headline.index("$G$3>=TEXT(TODAY()") < two_days, "today's plan is unchanged"


def test_a_full_worktree_tab_is_described_without_claiming_anything_was_cut():
    """D10: with exactly 200 conversations nothing is cut, and "of the 200 most
    urgent" said something was. The sheet cannot tell 200 from 250, so the
    words have to be true of both."""
    note = _formulas()[(4, 12)]
    assert 'IF(COUNTIF(Worktree!A:A,"?*")-1>=200," (the Worktree tab lists 200 at most)","")' in note
    assert "most urgent" not in note


def test_a_display_name_loses_its_wrapping_quotes_and_its_escaped_quotes_keep_their_quote():
    senders = _formulas()[(7, 60)]
    assert 'REGEXREPLACE(TRIM(REGEXREPLACE(from,"\\s*<[^<>]*>\\s*$","")),"^""(.*)""$","$1")' in senders
    assert ',"\\""",CHAR(34))' in senders, 'the two characters \\" become one "'
    # The name's regular expressions, read the way Python reads them, on the
    # header the throwaway sheet showed wrongly:
    name = re.sub(dashboard.ADDRESS_AT_END_ALL, "", '"A \\"B\\" C" <a@z.test>').strip()
    name = re.sub(dashboard.WRAPPING_QUOTES, r"\1", name).replace('\\"', '"')
    assert name == 'A "B" C'


def test_a_caution_suggestion_is_check_first_after_every_action_and_never_urgent():
    caution = Suggestion(text=daily_plan.CAUTION_TEXT, kind="reply", why="asks for a payment",
                         cites=("thread:t1",), links=(message_link("t1"),), caution=True)
    rows = dashboard.plan_rows([
        _suggestion("Unsubscribe from the digest.", "tidy", "sender:s1"),
        caution,
        _suggestion("Chase the vendor.", "follow_up", "thread:t2"),
    ], CANDIDATES)
    assert [r.chip for r in rows] == ["Chasing", "Check first", "Tidy up"]
    assert rows[1].caution is True and rows[1].text == daily_plan.CAUTION_TEXT
    assert dashboard.CHIP_STYLE["Check first"] == ("#ECEDEF", "#33373D", False), "the neutral FYI pair"
    check = dashboard.PlanRow("Check first", daily_plan.CAUTION_TEXT, "why", "", caution=True)
    tidy = dashboard.PlanRow("Tidy up", "Unsubscribe.", "why", "")
    reply = dashboard.PlanRow("Reply", "Answer Priya.", "why", "")
    assert dashboard.headline_for([check]) == "Nothing urgent today. 1 email to check before acting on it."
    assert dashboard.headline_for([check, tidy]) == (
        "Nothing urgent today. 1 email to check before acting on it; 1 idea to make your inbox quieter.")
    assert dashboard.headline_for([reply, check]) == "1 thing for today.", "not counted as a thing to do"
    assert dashboard.PlanRow.from_doc(check.as_doc()) == check, "kept in the record, chip and all"
    assert dashboard.PlanRow.from_doc({"chip": "Reply", "text": "t", "caution": True}).chip == "Check first"
