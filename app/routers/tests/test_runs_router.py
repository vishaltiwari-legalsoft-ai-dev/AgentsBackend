"""The record: what `GET /api/runs` may show, and what it must refuse to guess.

Three properties are worth a test here, and they are the three that a panel
rendering somebody's own work history gets wrong in ways nobody notices:

1. **The scope is the caller.** The route hands the caller's id to the repo and
   shows exactly what comes back. A row belonging to someone else has no path
   to the response, and the test proves it by giving the repo a mixed
   collection and asserting on the filter argument rather than on the shape.

2. **A read that failed is not an empty record.** `list_runs_for_user` answers
   `None` when Firestore could not be read. Rendering that as `[]` tells the
   reader they have never run anything — the exact failure the repo's `None`
   contract exists to prevent — so the route answers 503 instead.

3. **A status the trail never wrote is not invented.** The four states the
   console draws are a mapping over what `run_tracking` actually stores. An
   append-only row is written after its work happened, so an unrecognised
   status on one is `done`; a staged run that says `in_progress` is `running`
   whatever else is on the row.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import app  # noqa: F401 - side effect: registers agent roots on sys.path
import pytest

from app.routers import runs as runs_router
from app.routers.tests.conftest import client
from app.services import firestore_repo

OWNER = {"id": "owner-1", "email": "owner@legalsoft.com", "session_id": "", "timezone": "UTC"}
STRANGER = {"id": "stranger-2", "email": "stranger@legalsoft.com", "session_id": "", "timezone": "UTC"}


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _row(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "r1",
        "run_id": "r1",
        "user_id": "owner-1",
        "user": "owner@legalsoft.com",
        "agent_id": "a1",
        "agent_name": "Graphic Designer",
        "action": "generate",
        "task": "Cyber incident response — square social",
        "brand": "Legal Soft Academy",
        "brand_id": "legalsoft",
        "status": "completed",
        "created_at": _iso(1),
        "updated_at": _iso(1),
        "day": _iso(1)[:10],
    }
    base.update(over)
    return base


@pytest.fixture()
def store(monkeypatch):
    """A stand-in for the repo reads, recording what each was asked for.

    ``list_runs_page`` is served the way the real query is: equality filters on
    ``user_id`` / ``agent_id`` (``None`` = no filter), newest first by
    ``(created_at, id)``, strictly after the cursor. ``pages`` records every
    call so a test can assert the agent went INTO the query. ``page_error``
    makes the next page read raise (an exception) or fail (``"none"``).
    """
    state: dict[str, Any] = {"rows": [], "asked": [], "total": 0, "pages": [], "page_error": None}

    def _list(user_id: str, limit: int = 200):
        state["asked"].append(user_id)
        rows = state["rows"]
        return None if rows is None else [r for r in rows if r.get("user_id") == user_id][:limit]

    def _page(*, user_id, agent_id, size, after=None):
        state["pages"].append({"user_id": user_id, "agent_id": agent_id, "size": size, "after": after})
        err = state["page_error"]
        if err == "none":
            return None
        if err is not None:
            raise err
        rows = [r for r in state["rows"] or []
                if (user_id is None or r.get("user_id") == user_id)
                and (agent_id is None or r.get("agent_id") == agent_id)]
        rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        if after:
            rows = [r for r in rows if (r["created_at"], r["id"]) < tuple(after)]
        return [dict(r) for r in rows[:size]], len(rows) > size

    monkeypatch.setattr(firestore_repo, "list_runs_for_user", _list)
    monkeypatch.setattr(firestore_repo, "list_runs_page", _page)
    monkeypatch.setattr(firestore_repo, "count_runs_for_user", lambda uid: state["total"])
    return state


# --------------------------------------------------------------------------- #
# 1. the scope is the caller
# --------------------------------------------------------------------------- #

def test_the_record_is_read_for_the_caller_and_nobody_else(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(), _row(id="r2", run_id="r2", user_id="stranger-2", task="Not yours")]

    body = client.get("/api/runs").json()

    assert store["asked"] == ["owner-1"]
    assert [r["id"] for r in body["runs"]] == ["r1"]
    assert "Not yours" not in str(body)


def test_a_second_caller_sees_their_own_record(as_caller, store) -> None:
    store["rows"] = [_row(), _row(id="r2", run_id="r2", user_id="stranger-2", task="Theirs")]

    as_caller(STRANGER)
    body = client.get("/api/runs").json()

    assert [r["title"] for r in body["runs"]] == ["Theirs"]


def test_signing_out_closes_the_record(unauthenticated) -> None:
    unauthenticated()
    assert client.get("/api/runs").status_code in (401, 403)


# --------------------------------------------------------------------------- #
# 2. a read that failed is not an empty record
# --------------------------------------------------------------------------- #

def test_an_unreadable_store_says_so_rather_than_showing_an_empty_record(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = None

    res = client.get("/api/runs")

    assert res.status_code == 503
    assert "could not be read" in res.json()["detail"]


def test_a_caller_with_no_runs_gets_an_empty_record_not_an_error(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = []

    res = client.get("/api/runs")

    assert res.status_code == 200
    assert res.json()["runs"] == []
    assert res.json()["window_complete"] is True


def test_a_total_that_could_not_be_counted_is_null_not_zero(as_caller, store, monkeypatch) -> None:
    """`0` beside "Runs" is a claim. `null` is the truth when the count failed.

    Only a full window asks Firestore to count — a window that did not fill
    already holds every row — so the count path is reached with one.
    """
    as_caller(OWNER)
    store["rows"] = [_row(id=f"r{i}", run_id=f"r{i}") for i in range(runs_router.SCAN_LIMIT)]
    monkeypatch.setattr(firestore_repo, "count_runs_for_user", lambda uid: None)

    assert client.get("/api/runs").json()["total"] is None


# --------------------------------------------------------------------------- #
# 3. states, durations and titles come off the row or not at all
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("completed", "done"),
        ("failed", "failed"),
        ("in_progress", "running"),
        ("queued", "queued"),
        ("", "done"),
        ("something-nobody-writes", "done"),
    ],
)
def test_every_stored_status_maps_onto_a_state_the_console_can_draw(
    as_caller, store, stored: str, expected: str
) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(status=stored)]

    run = client.get("/api/runs").json()["runs"][0]

    assert run["state"] == expected
    assert run["status_raw"] == stored


def test_a_staged_runs_own_status_wins_over_the_event_status(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(status="completed", run_status="in_progress")]

    assert client.get("/api/runs").json()["runs"][0]["state"] == "running"


def test_a_run_stamped_once_reports_no_duration_rather_than_zero(as_caller, store) -> None:
    """An append-only row has one timestamp written twice. `0s` would read as
    an instant run; `None` is what actually happened — nobody timed it."""
    stamp = _iso(1)
    as_caller(OWNER)
    store["rows"] = [_row(created_at=stamp, updated_at=stamp)]

    assert client.get("/api/runs").json()["runs"][0]["took_seconds"] is None


def test_a_staged_run_reports_the_time_between_its_two_stamps(as_caller, store) -> None:
    as_caller(OWNER)
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    store["rows"] = [_row(created_at=start.isoformat(), updated_at=(start + timedelta(seconds=184)).isoformat())]

    assert client.get("/api/runs").json()["runs"][0]["took_seconds"] == 184


def test_the_row_leads_with_the_picture_the_run_made(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(assets=[
        {"stage": 1, "url": "/api/gd/runs/r1/artifact?path=s1.png"},
        {"stage": 4, "url": "/api/gd/runs/r1/artifact?path=final.png"},
    ])]

    assert client.get("/api/runs").json()["runs"][0]["image"].endswith("final.png")


def test_a_run_that_made_no_picture_has_none_rather_than_a_placeholder(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(agent_id="a6", assets=[])]

    assert client.get("/api/runs").json()["runs"][0]["image"] is None


def test_a_row_with_no_written_task_falls_back_to_its_action_not_to_blank(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(task="", run_summary="", action="report:monthly_summary")]

    assert client.get("/api/runs").json()["runs"][0]["title"] == "report:monthly_summary"


# --------------------------------------------------------------------------- #
# filtering and facets
# --------------------------------------------------------------------------- #

def test_the_facets_count_the_window_and_the_filter_narrows_it(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [
        _row(id="r1", run_id="r1", agent_id="a1", agent_name="Graphic Designer", brand="A"),
        _row(id="r2", run_id="r2", agent_id="a6", agent_name="Marketing Research", brand="B"),
        _row(id="r3", run_id="r3", agent_id="a6", agent_name="Marketing Research", brand="B",
             status="failed"),
    ]

    body = client.get("/api/runs").json()
    assert {a["id"]: a["count"] for a in body["facets"]["agents"]} == {"a6": 2, "a1": 1}
    assert body["facets"]["states"] == {"done": 2, "failed": 1}

    narrowed = client.get("/api/runs?agent=a6&state=failed").json()
    assert [r["id"] for r in narrowed["runs"]] == ["r3"]


def test_the_free_text_filter_reads_the_title_the_brand_and_the_agent(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [
        _row(id="r1", run_id="r1", task="Cyber incident response"),
        _row(id="r2", run_id="r2", task="Family law landing page"),
    ]

    assert [r["id"] for r in client.get("/api/runs?q=cyber").json()["runs"]] == ["r1"]
    assert [r["id"] for r in client.get("/api/runs?q=Legal Soft").json()["runs"]] == ["r1", "r2"]


def test_the_week_block_counts_only_the_last_seven_days(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [
        _row(id="r1", run_id="r1", created_at=_iso(2)),
        _row(id="r2", run_id="r2", created_at=_iso(30)),
    ]

    assert client.get("/api/runs").json()["week"]["done"] == 1


def test_a_full_window_says_its_figures_are_partial(as_caller, store) -> None:
    """The facets and the week block describe what was read. When the read hit
    its cap they describe part of the record, and the panel has to be able to
    say so instead of presenting a partial count as a total."""
    as_caller(OWNER)
    store["rows"] = [_row(id=f"r{i}", run_id=f"r{i}") for i in range(runs_router.SCAN_LIMIT)]

    body = client.get("/api/runs").json()

    assert body["scanned"] == runs_router.SCAN_LIMIT
    assert body["window_complete"] is False


def test_the_week_block_names_who_the_caller_leaned_on(as_caller, store) -> None:
    """The "this week" figures and the per-specialist bars under them are counted
    from one window, so a headline cannot disagree with the list beneath it."""
    as_caller(OWNER)
    store["rows"] = [
        _row(id="r1", run_id="r1", agent_id="a6", agent_name="Marketing Research", created_at=_iso(1)),
        _row(id="r2", run_id="r2", agent_id="a6", agent_name="Marketing Research", created_at=_iso(3)),
        _row(id="r3", run_id="r3", agent_id="a1", agent_name="Graphic Designer", created_at=_iso(2)),
        _row(id="r4", run_id="r4", agent_id="a1", agent_name="Graphic Designer", created_at=_iso(20)),
    ]

    week = client.get("/api/runs").json()["week"]

    assert week["total"] == 3
    assert [(x["id"], x["count"]) for x in week["by_agent"]] == [("a6", 2), ("a1", 1)]


def test_a_complete_window_does_not_pay_for_a_second_count(as_caller, store, monkeypatch) -> None:
    """The window holds every run the caller has, so its length is the total.
    Counting it again is a Firestore round-trip for a number already in hand,
    on an endpoint three panels wait for."""
    counted: list[str] = []
    monkeypatch.setattr(
        firestore_repo, "count_runs_for_user",
        lambda uid: counted.append(uid) or 999,  # type: ignore[func-returns-value]
    )
    as_caller(OWNER)
    store["rows"] = [_row(id=f"r{i}", run_id=f"r{i}") for i in range(3)]

    body = client.get("/api/runs").json()

    assert body["total"] == 3
    assert counted == [], "nothing to count — the window already held everything"


def test_a_full_window_still_asks_for_the_real_total(as_caller, store, monkeypatch) -> None:
    monkeypatch.setattr(firestore_repo, "count_runs_for_user", lambda uid: 4242)
    as_caller(OWNER)
    store["rows"] = [_row(id=f"r{i}", run_id=f"r{i}") for i in range(runs_router.SCAN_LIMIT)]

    body = client.get("/api/runs").json()

    assert body["window_complete"] is False
    assert body["total"] == 4242


# --------------------------------------------------------------------------- #
# the agent filter is the query's, and the list pages (2026-12-10)
# --------------------------------------------------------------------------- #
# Cron files ~220 rows a day; a 500-row window held ~2 days. Filtering THAT by
# agent hid every run of an agent used before it. The list now comes from a
# keyset page that asks Firestore for the agent's rows and resumes from a cursor.

ADMIN = {"id": "admin-9", "email": "boss@legalsoft.com", "is_admin": True,
         "is_creator": False, "session_id": "", "timezone": "UTC"}


def _crowd(n: int, *, user_id: str = "owner-1", agent_id: str = "a12", start_days: float = 0.0) -> list[dict]:
    """``n`` rows of one agent, newest first, a minute apart."""
    return [_row(id=f"{agent_id}-{user_id}-{i:04d}", run_id=f"{agent_id}-{i}", user_id=user_id,
                 agent_id=agent_id, created_at=_iso(start_days + i / 1440))
            for i in range(n)]


def test_an_agent_filter_is_asked_of_firestore_not_of_the_window(as_caller, store) -> None:
    """A GEO run older than the newest 500 rows used to be invisible under
    `?agent=a10`; it is the query's answer now."""
    as_caller(OWNER)
    old_geo = _row(id="geo-old", run_id="geo-old", agent_id="a10", agent_name="GEO",
                   task="Checked AI answers", created_at=_iso(40))
    store["rows"] = _crowd(runs_router.SCAN_LIMIT) + [old_geo]

    body = client.get("/api/runs?agent=a10").json()

    assert [r["id"] for r in body["runs"]] == ["geo-old"]
    assert store["pages"][0]["user_id"] == "owner-1"
    assert store["pages"][0]["agent_id"] == "a10"
    # the facets still describe the overview window, as the panel expects
    assert body["window_complete"] is False and body["continuation"] is False


def test_the_list_pages_with_a_cursor_and_ends_honestly(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = _crowd(7, agent_id="a10")

    first = client.get("/api/runs?agent=a10&limit=3").json()
    second = client.get(f"/api/runs?agent=a10&limit=3&cursor={first['next_cursor']}").json()
    third = client.get(f"/api/runs?agent=a10&limit=3&cursor={second['next_cursor']}").json()

    ids = [r["id"] for page in (first, second, third) for r in page["runs"]]
    assert ids == [r["id"] for r in store["rows"]], "every row once, newest first"
    assert second["continuation"] is True and "facets" not in second
    assert third["next_cursor"] is None, "the record ended, and the page says so"


def test_a_continuation_page_never_rereads_the_overview(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = _crowd(4, agent_id="a10")
    first = client.get("/api/runs?agent=a10&limit=2").json()
    store["asked"].clear()

    client.get(f"/api/runs?agent=a10&limit=2&cursor={first['next_cursor']}")

    assert store["asked"] == [], "a 'load more' must not pay for the 500-row overview again"


def test_with_no_agent_the_first_page_is_cut_from_the_overview_for_free(as_caller, store) -> None:
    """Home, Agents and the rail load this with limit=1..200 and no agent; they
    must not pay for a second read."""
    as_caller(OWNER)
    store["rows"] = _crowd(5)

    body = client.get("/api/runs?limit=2").json()

    assert store["pages"] == []
    assert len(body["runs"]) == 2 and body["next_cursor"]
    rest = client.get(f"/api/runs?limit=10&cursor={body['next_cursor']}").json()
    assert [r["id"] for r in rest["runs"]] == [r["id"] for r in store["rows"][2:]]
    assert store["pages"][0]["agent_id"] is None and store["pages"][0]["user_id"] == "owner-1"


def test_a_full_overview_hands_back_a_cursor_past_its_last_row(as_caller, store) -> None:
    """Nothing in the window matched, but the window was full: more of the
    record lies beyond it, so the list must not claim it ended."""
    as_caller(OWNER)
    old_fail = _row(id="zz-old", run_id="zz-old", status="failed", created_at=_iso(30))
    store["rows"] = _crowd(runs_router.SCAN_LIMIT) + [old_fail]

    first = client.get("/api/runs?state=failed").json()
    assert first["runs"] == [] and first["next_cursor"]
    more = client.get(f"/api/runs?state=failed&cursor={first['next_cursor']}").json()
    assert [r["id"] for r in more["runs"]] == ["zz-old"]


def test_in_process_filters_fill_the_page_across_reads(as_caller, store) -> None:
    as_caller(OWNER)
    rows = _crowd(300, agent_id="a10")
    for i in (5, 150, 290):
        rows[i]["status"] = "failed"
    store["rows"] = rows

    body = client.get("/api/runs?agent=a10&state=failed&limit=3").json()

    assert [r["id"] for r in body["runs"]] == [rows[i]["id"] for i in (5, 150, 290)]
    assert len(store["pages"]) > 1, "one read was not enough, so it kept reading"


def test_a_page_stops_at_the_scan_ceiling_and_says_more_may_exist(as_caller, store) -> None:
    as_caller(OWNER)
    rows = _crowd(runs_router.SCAN_LIMIT + 50, agent_id="a10")
    rows[-1]["status"] = "failed"
    store["rows"] = rows

    body = client.get("/api/runs?agent=a10&state=failed&limit=5").json()

    assert body["runs"] == [] and body["page_scanned"] == runs_router.SCAN_LIMIT
    assert body["next_cursor"], "stopped reading, not reached the end"


def test_a_missing_index_is_an_honest_503_with_a_code(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = _crowd(2, agent_id="a10")
    store["page_error"] = firestore_repo.RunsIndexMissing("runs (user_id ASC, agent_id ASC, created_at DESC)")

    res = client.get("/api/runs?agent=a10")

    assert res.status_code == 503
    assert res.json()["code"] == runs_router.INDEX_MISSING
    assert "index" in res.json()["detail"]
    assert "created_at" not in res.json()["detail"], "the index spec is for the log, not the client"


def test_an_unreadable_page_is_a_503_not_an_empty_list(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = _crowd(2, agent_id="a10")
    store["page_error"] = "none"

    res = client.get("/api/runs?agent=a10")

    assert res.status_code == 503 and res.json()["code"] == runs_router.UNREADABLE


def test_a_forged_cursor_is_refused_not_guessed_at(as_caller, store) -> None:
    as_caller(OWNER)
    res = client.get("/api/runs?cursor=not-a-cursor")
    assert res.status_code == 422 and res.json()["code"] == runs_router.BAD_CURSOR


# --------------------------------------------------------------------------- #
# the team view — admins only
# --------------------------------------------------------------------------- #

def test_an_admin_sees_every_users_runs_for_the_agent_with_who_ran_each(as_caller, as_admin, store) -> None:
    """November's GEO checks came from four team accounts and the scheduler;
    the owner's own record held none of them."""
    as_admin(ADMIN)
    store["rows"] = [
        _row(id="g1", run_id="g1", user_id="cron", user="cron@scheduler", agent_id="a10",
             created_at=_iso(1)),
        _row(id="g2", run_id="g2", user_id="u-nino", user="nino@legalsoft.com", agent_id="a10",
             created_at=_iso(2)),
        _row(id="m1", run_id="m1", user_id="cron", user="cron@scheduler", agent_id="a6",
             created_at=_iso(0.5)),
    ]

    body = client.get("/api/runs/team?agent=a10").json()

    assert [(r["id"], r["user"], r["scheduled"]) for r in body["runs"]] == [
        ("g1", "cron@scheduler", True), ("g2", "nino@legalsoft.com", False)]
    assert store["pages"][0] == {"user_id": None, "agent_id": "a10", "size": 120, "after": None}
    assert body["scope"] == "team"


def test_a_team_row_carries_nothing_the_callers_own_list_does_not(as_admin, store) -> None:
    as_admin(ADMIN)
    store["rows"] = [_row(id="t1", run_id="t1", user_id="u-x", agent_id="a12",
                          session_id="sess-secret", timezone="Asia/Kolkata",
                          usage={"tokens": 1234})]

    team_row = client.get("/api/runs/team?agent=a12").json()["runs"][0]

    assert set(team_row) == set(runs_router._shape(store["rows"][0]))
    assert "sess-secret" not in str(team_row) and "1234" not in str(team_row)
    assert "user_id" not in team_row


def test_a_non_admin_is_refused_the_team_view(as_caller, store) -> None:
    as_caller(OWNER)
    store["rows"] = [_row(id="x", run_id="x", user_id="stranger-2", agent_id="a10")]

    res = client.get("/api/runs/team?agent=a10")

    assert res.status_code == 403
    assert store["pages"] == [], "refused before anything was read"


def test_a_non_admin_keeps_exactly_their_own_record(as_caller, store) -> None:
    """There is no team mode on the caller's own route: any extra parameter is
    ignored and the page read is always handed their id."""
    as_caller(OWNER)
    store["rows"] = [_row(id="mine", run_id="mine", agent_id="a10"),
                     _row(id="theirs", run_id="theirs", user_id="stranger-2", agent_id="a10")]

    body = client.get("/api/runs?agent=a10&scope=team&user_id=stranger-2").json()

    assert [r["id"] for r in body["runs"]] == ["mine"]
    assert all(p["user_id"] == "owner-1" for p in store["pages"])


def test_the_team_view_searches_who_ran_it(as_admin, store) -> None:
    as_admin(ADMIN)
    store["rows"] = [_row(id="a", run_id="a", user="nino@legalsoft.com", agent_id="a10", created_at=_iso(1)),
                     _row(id="b", run_id="b", user="cron@scheduler", user_id="cron", agent_id="a10",
                          created_at=_iso(2))]

    body = client.get("/api/runs/team?agent=a10&q=nino").json()

    assert [r["id"] for r in body["runs"]] == ["a"]


def test_the_team_view_with_every_agent_has_no_agent_filter(as_admin, store) -> None:
    as_admin(ADMIN)
    store["rows"] = [_row(id="a", run_id="a", agent_id="a10"), _row(id="b", run_id="b", agent_id="a6",
                                                                    user_id="cron", created_at=_iso(2))]

    body = client.get("/api/runs/team").json()

    assert {r["id"] for r in body["runs"]} == {"a", "b"}
    assert store["pages"][0]["agent_id"] is None and store["pages"][0]["user_id"] is None


def test_the_team_view_answers_a_missing_index_honestly(as_admin, store) -> None:
    as_admin(ADMIN)
    store["page_error"] = firestore_repo.RunsIndexMissing("runs (agent_id ASC, created_at DESC)")

    res = client.get("/api/runs/team?agent=a10")

    assert res.status_code == 503 and res.json()["code"] == runs_router.INDEX_MISSING
