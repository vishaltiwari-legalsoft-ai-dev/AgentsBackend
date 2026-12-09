"""The record — every run this caller filed, across every agent.

Until now the ``runs`` collection had exactly one reader: the admin Database
panel, which browses it raw and only for admins. Every agent could *write* the
trail and nobody could *read* it back, so the console's own record of what its
specialists had made did not exist as a product surface.

This router is that surface, and it is deliberately small: one read, scoped to
the caller, newest first, with the filtering the panel needs done here rather
than by shipping the whole collection to a browser.

Two things it will not do:

* **It will not invent a cost.** ``runs`` rows carry who, what, which agent and
  when — not tokens and not dollars, because the trail was never asked to
  record them. So the record shows what it has. A per-run spend column would
  have to be fabricated from an account-level 30-day total, and a made-up figure
  in a ledger is worse than an absent one.
* **It will not report a count it did not read.** A Firestore that cannot be
  reached returns ``None`` from the repo and 503 from here, rather than an empty
  list that reads to the user as "you have never run anything".

Two reads, two jobs (2026-12-10):

* **The overview** — the caller's newest :data:`SCAN_LIMIT` rows — feeds the
  facets, the week block and the live counts, exactly as before.
* **The list** comes from a keyset page that filters by agent IN THE QUERY and
  resumes from a cursor (``firestore_repo.list_runs_page``). It used to be the
  overview filtered in process, so an agent the caller last used before their
  newest 500 rows had no rows at all.

``GET /runs/team`` is the same list over every user's rows — teammates and the
scheduler (``cron``) alike — for admins only. A non-admin is refused; their
own record is unchanged.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from app.security import get_current_user, require_admin
from app.services import firestore_repo
from app.services.run_tracking import CRON_USER

logger = logging.getLogger("agentos.runs")

router = APIRouter()

#: How many of the caller's newest rows the overview examines. The panel counts
#: inside this window, and says so when the window is full — a figure derived
#: from a partial read is labelled as one. It is also the most rows one list
#: page will examine before handing back a cursor.
SCAN_LIMIT = 500

#: When a page also filters by state, brand or text (in process — none of those
#: can be an index), it asks Firestore for at least this many rows per round
#: trip, so a rare match does not cost one round trip per handful of rows.
_FILTERED_FETCH = 100

#: The stable codes a failed read answers with, beside the human ``detail``.
UNREADABLE = "runs_unreadable"
INDEX_MISSING = "runs_index_missing"
BAD_CURSOR = "runs_bad_cursor"

_UNREADABLE_MESSAGE = "The record could not be read just now. Nothing is lost — try again shortly."
_INDEX_MESSAGE = ("This view of the record is still being set up — a database index "
                  "is not ready yet. Nothing is lost; try again in a few minutes.")
_BAD_CURSOR_MESSAGE = "That page of the record is no longer valid — reload the list."


def _refuse(status: int, code: str, message: str) -> JSONResponse:
    """``{"detail": message, "code": code}``: the console's error reader shows
    ``detail`` as it does for every route, and a screen that needs to tell a
    building index from an outage reads ``code`` instead of matching prose."""
    return JSONResponse(status_code=status, content={"detail": message, "code": code})

#: The four states the console renders. Everything the trail actually writes
#: maps onto one of them; the raw word travels alongside so an opened row can
#: show exactly what the backend stored.
_STATE_BY_STATUS: dict[str, str] = {
    "failed": "failed",
    "error": "failed",
    "in_progress": "running",
    "running": "running",
    "queued": "queued",
    "pending": "queued",
    "completed": "done",
    "done": "done",
    "ok": "done",
}


def _state_of(row: dict[str, Any]) -> tuple[str, str]:
    """(state, the raw status word) for one row.

    An append-only trail row is written *after* the unit of work happened, so a
    row with no recognised status is finished by construction — that is what the
    row's existence means. A staged run says otherwise explicitly.
    """
    raw = str(row.get("run_status") or row.get("status") or "").strip().lower()
    return _STATE_BY_STATUS.get(raw, "done"), raw


def _iso_to_dt(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _took_seconds(row: dict[str, Any]) -> Optional[int]:
    """How long the run took, when both ends are on the row.

    Only meaningful for a staged run, which is updated in place as it moves. An
    append-only row is stamped once, so both timestamps are the same instant and
    this correctly returns ``None`` rather than a duration of zero.
    """
    start, end = _iso_to_dt(row.get("created_at")), _iso_to_dt(row.get("updated_at"))
    if not start or not end:
        return None
    seconds = int((end - start).total_seconds())
    return seconds if seconds > 0 else None


def _image_of(row: dict[str, Any]) -> Optional[str]:
    """The picture the run made, if it made one.

    The Graphics Designer appends one asset per kept stage attempt; the last is
    the finished creative, which is what the row should lead with.
    """
    assets = row.get("assets")
    if not isinstance(assets, list):
        return None
    for asset in reversed(assets):
        if isinstance(asset, dict) and asset.get("url"):
            return str(asset["url"])
    return None


def _title_of(row: dict[str, Any]) -> str:
    """What the row is called, in the reader's words rather than the trail's.

    ``task`` is the human one-liner a handler wrote. ``run_summary`` is the
    staged shape's equivalent. Falling back to the action slug is better than an
    empty row, and better than inventing a sentence.
    """
    for key in ("task", "run_summary", "creative_summary"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    action = str(row.get("action") or "").strip()
    return action or "Untitled run"


def _shape(row: dict[str, Any]) -> dict[str, Any]:
    state, raw = _state_of(row)
    created = str(row.get("created_at") or "")
    return {
        "id": str(row.get("id") or row.get("run_id") or ""),
        "run_id": str(row.get("run_id") or row.get("id") or ""),
        "agent_id": str(row.get("agent_id") or ""),
        "agent_name": str(row.get("agent_name") or ""),
        "brand": row.get("brand") or None,
        "brand_id": row.get("brand_id") or None,
        "action": str(row.get("action") or ""),
        "title": _title_of(row),
        "state": state,
        "status_raw": raw,
        "created_at": created,
        "updated_at": str(row.get("updated_at") or created),
        "day": str(row.get("day") or row.get("date") or created[:10]),
        "took_seconds": _took_seconds(row),
        "image": _image_of(row),
        # who filed it — on the team view, the teammate; for a scheduled run,
        # the scheduler's own identity
        "user": str(row.get("user") or ""),
        # derived from the row's owner, so the team view can say "scheduled"
        # without exposing the internal user id
        "scheduled": str(row.get("user_id") or "") == CRON_USER["id"],
    }


def _matches(run: dict[str, Any], agent: str, state: str, brand: str, q: str,
             *, with_user: bool = False) -> bool:
    if agent != "all" and run["agent_id"] != agent:
        return False
    if state != "all" and run["state"] != state:
        return False
    if brand != "all" and (run["brand"] or "") != brand:
        return False
    if q:
        hay = f"{run['title']} {run['agent_name']} {run['brand'] or ''} {run['action']}"
        if with_user:  # the team view: "who ran it" is searchable too
            hay = f"{hay} {run['user']}"
        if q not in hay.lower():
            return False
    return True


def _cursor_of(run: dict[str, Any]) -> str:
    # ``id`` is the Firestore doc id: both repo reads overwrite the stored
    # field with ``doc.id``, which is what the keyset cursor resumes on
    return firestore_repo.encode_runs_cursor(run["created_at"], run["id"])


def _page(
    *,
    user_id: str | None,
    agent_id: str | None,
    limit: int,
    after: tuple[str, str] | None,
    keep: Callable[[dict[str, Any]], bool],
    filtered: bool,
) -> dict[str, Any] | None:
    """One page of shaped runs, filling ``limit`` from as many keyset reads as
    it takes, up to :data:`SCAN_LIMIT` rows examined.

    The agent (and, for the caller's own record, the user) is filtered by the
    query; state, brand and text cannot be indexes, so they are applied here to
    the rows the query returned. ``next_cursor`` resumes after the last row
    EXAMINED, so a page that stopped at the scan ceiling short of ``limit`` is
    still continuable rather than claiming the record ended. ``None`` = the
    read failed; :class:`firestore_repo.RunsIndexMissing` propagates.
    """
    shown: list[dict[str, Any]] = []
    scanned = 0
    position = after
    more = True
    while more and len(shown) < limit and scanned < SCAN_LIMIT:
        wanted = limit - len(shown)
        size = min(SCAN_LIMIT - scanned, max(wanted, _FILTERED_FETCH) if filtered else wanted)
        got = firestore_repo.list_runs_page(
            user_id=user_id, agent_id=agent_id, size=size, after=position,
        )
        if got is None:
            return None
        rows, more = got
        for i, row in enumerate(rows):
            scanned += 1
            position = (str(row.get("created_at") or ""), str(row.get("id") or ""))
            run = _shape(row)
            if keep(run):
                shown.append(run)
                if len(shown) == limit:
                    more = more or i < len(rows) - 1
                    break
        if not rows:
            more = False
    return {
        "runs": shown,
        "next_cursor": (firestore_repo.encode_runs_cursor(*position)
                        if more and position else None),
        "page_scanned": scanned,
    }


def _read_page(cursor: Optional[str], **kwargs: Any) -> dict[str, Any] | JSONResponse:
    """:func:`_page` with every failure turned into the honest refusal."""
    try:
        after = firestore_repo.decode_runs_cursor(cursor) if cursor else None
    except ValueError:
        return _refuse(422, BAD_CURSOR, _BAD_CURSOR_MESSAGE)
    try:
        page = _page(after=after, **kwargs)
    except firestore_repo.RunsIndexMissing as exc:
        # logged with the console link by the repo; the client gets the code
        logger.warning("runs: answering 503 %s — %s", INDEX_MISSING, exc.needed)
        return _refuse(503, INDEX_MISSING, _INDEX_MESSAGE)
    if page is None:
        return _refuse(503, UNREADABLE, _UNREADABLE_MESSAGE)
    return page


@router.get("/runs")
def list_runs(
    limit: int = Query(default=120, ge=1, le=SCAN_LIMIT),
    agent: str = Query(default="all", max_length=64),
    state: str = Query(default="all"),
    brand: str = Query(default="all"),
    q: str = Query(default="", max_length=200),
    cursor: Optional[str] = Query(default=None, max_length=800),
    user: dict = Depends(get_current_user),
) -> Any:
    """This caller's record, newest first, with the facets the panel needs.

    ``total`` is every run they have ever filed — read as a server-side count,
    not as the length of this page. ``window_complete`` says whether the facets
    and the week block describe everything or only the newest ``SCAN_LIMIT``
    rows, so the panel can qualify a figure it cannot fully stand behind.

    ``agent`` filters in the Firestore query, never over the overview window.
    ``next_cursor`` continues the list; a request that passes ``cursor`` is a
    CONTINUATION page — rows and the next cursor only, no overview re-read.
    """
    uid = str(user.get("id") or "")
    term = q.strip().lower()
    if cursor:
        page = _read_page(
            cursor, user_id=uid, agent_id=None if agent == "all" else agent,
            limit=limit, keep=lambda run: _matches(run, "all", state, brand, term),
            filtered=bool(term) or state != "all" or brand != "all",
        )
        if isinstance(page, JSONResponse):
            return page
        return page | {"continuation": True}

    rows = firestore_repo.list_runs_for_user(uid, limit=SCAN_LIMIT)
    if rows is None:
        return _refuse(503, UNREADABLE, _UNREADABLE_MESSAGE)

    runs = [_shape(r) for r in rows]
    scanned = len(runs)
    window_complete = scanned < SCAN_LIMIT

    by_agent: Counter[str] = Counter()
    agent_names: dict[str, str] = {}
    by_brand: Counter[str] = Counter()
    by_state: Counter[str] = Counter()
    for r in runs:
        if r["agent_id"]:
            by_agent[r["agent_id"]] += 1
            agent_names.setdefault(r["agent_id"], r["agent_name"])
        if r["brand"]:
            by_brand[str(r["brand"])] += 1
        by_state[r["state"]] += 1

    # One seven-day window, used by every figure that says "this week". Two
    # windows on one page is how a headline ends up disagreeing with the list
    # beneath it.
    week_from = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    week: Counter[str] = Counter()
    week_by_agent: Counter[str] = Counter()
    for r in runs:
        if r["created_at"] >= week_from:
            week[r["state"]] += 1
            if r["agent_id"]:
                week_by_agent[r["agent_id"]] += 1

    if agent == "all":
        # No agent named: the overview already holds the newest rows in the
        # same order a page would read them, so the first page is cut from it
        # for free — the three panels that load this with ``limit=1..200`` pay
        # no second read. ``next_cursor`` resumes after the last row shown when
        # the cut left matches behind, or after the last row EXAMINED when the
        # window was full and more of the record lies beyond it.
        matched = [r for r in runs if _matches(r, "all", state, brand, term)]
        shown = matched[:limit]
        if len(matched) > limit:
            next_cursor: Optional[str] = _cursor_of(shown[-1])
        elif not window_complete and runs:
            next_cursor = _cursor_of(runs[-1])
        else:
            next_cursor = None
        page_scanned = scanned
    else:
        # An agent named: the list is a query for that agent's rows — never
        # the overview filtered after the fact, which held ~2 days of a busy
        # record and nothing of an agent used before it.
        page = _read_page(
            None, user_id=uid, agent_id=agent, limit=limit,
            keep=lambda run: _matches(run, "all", state, brand, term),
            filtered=bool(term) or state != "all" or brand != "all",
        )
        if isinstance(page, JSONResponse):
            return page
        shown, next_cursor, page_scanned = page["runs"], page["next_cursor"], page["page_scanned"]

    # When the window did not fill, it holds every run this caller has, so the
    # length of it *is* the total. Asking Firestore to count what we have just
    # finished reading is a second round-trip for a number already in hand, and
    # this endpoint is on the critical path of three panels.
    total = scanned if window_complete else firestore_repo.count_runs_for_user(uid)

    return {
        "runs": shown,
        "next_cursor": next_cursor,
        "page_scanned": page_scanned,
        "continuation": False,
        "total": total,
        "scanned": scanned,
        "scan_limit": SCAN_LIMIT,
        "window_complete": window_complete,
        "facets": {
            "agents": [
                {"id": aid, "name": agent_names.get(aid, aid), "count": c}
                for aid, c in by_agent.most_common()
            ],
            "brands": [{"name": b, "count": c} for b, c in by_brand.most_common()],
            "states": dict(by_state),
        },
        "week": {
            "from": week_from,
            "done": week.get("done", 0),
            "running": week.get("running", 0),
            "queued": week.get("queued", 0),
            "failed": week.get("failed", 0),
            "total": sum(week.values()),
            # Who the caller actually leaned on, over the same seven days every
            # other figure on the page uses.
            "by_agent": [
                {"id": aid, "name": agent_names.get(aid, aid), "count": c}
                for aid, c in week_by_agent.most_common()
            ],
        },
        "live": {
            "running": by_state.get("running", 0),
            "queued": by_state.get("queued", 0),
        },
    }


@router.get("/runs/team")
def list_team_runs(
    limit: int = Query(default=120, ge=1, le=SCAN_LIMIT),
    agent: str = Query(default="all", max_length=64),
    state: str = Query(default="all"),
    brand: str = Query(default="all"),
    q: str = Query(default="", max_length=200),
    cursor: Optional[str] = Query(default=None, max_length=800),
    admin: dict = Depends(require_admin),
) -> Any:
    """Every user's runs for one agent (or all agents), newest first — admins only.

    November's GEO checks came from four team accounts and the scheduler; the
    owner's own record held none of them, so his Runs page showed nothing.
    This is the record across the team: each row names who filed it
    (``user``) and whether the scheduler did (``scheduled``), and carries
    exactly the fields the caller's own list carries — nothing a row stores
    beyond that (session ids, timezones, model usage) leaves the server.

    ``require_admin`` is the gate (admins and creators); everyone else is
    refused with 403 and keeps their own record at ``GET /runs`` unchanged.
    Same cursor contract as a continuation page there; ``q`` also searches
    who ran it.
    """
    term = q.strip().lower()
    page = _read_page(
        cursor, user_id=None, agent_id=None if agent == "all" else agent,
        limit=limit,
        keep=lambda run: _matches(run, "all", state, brand, term, with_user=True),
        filtered=bool(term) or state != "all" or brand != "all",
    )
    if isinstance(page, JSONResponse):
        return page
    return page | {"scope": "team", "agent": agent}
