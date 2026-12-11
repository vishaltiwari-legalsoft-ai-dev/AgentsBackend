"""Inbox Triage (a12) API — connect one Gmail inbox, point it at a sheet, let
the scheduler do the rest.

Mounted under ``/api/inbox``. Auth: every panel route is any signed-in user
(``get_current_user``) acting on their own ``inbox_triage/{user id}`` — a12 is
open to everyone with platform access. A GEO-only account is refused on all
of them by the scope wall (``deny_outside_geo``, attached at include time).
The cron endpoint sits behind ``require_cron_caller`` like the other crons:
``INBOX_CRON_KEY`` or a Cloud Scheduler OIDC token bound to its URL. Every write answers with the same status shape as the GET, so the
panel never composes two responses.

Error contract: 503 when this deployment is not configured for the feature
(OAuth client, token key, offline) — a sentence, never a stack; 400 for a
bad state or an unparseable sheet reference; 502 when Google or the model
refused; 409 when the stored grant is no longer honoured. No route ever
returns a token, and no body carries mail content — except ``tabs/examples``,
which serves the caller's OWN stored sample subjects and logs none, and the
``chat`` routes (behind ``INBOX_CHAT``), which answer her own questions from
her own sheet, ``no-store``, and log none of it. The
"Work tabs" routes (S5) answer the contract's own shapes for their refusals
(``s5-api-contract.md``): 404 when ``INBOX_PROFILE`` does not cover the
caller, 422 ``{errors}``, 409 ``{code: stale}``, 429 ``{code: limit}``.
The cron's own status contract is on :func:`cron_poll`.
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from typing import Iterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.routers.admin import _ask_sender
from app.routers.auth import is_allowed_email
from app.security import get_current_user, is_geo_only, require_cron_caller
from app.services import firestore_repo
from app.services.run_tracking import CHANGE, CRON, JOB, OUTPUT, Activity, ActivityTrail, silent
from inbox_triage_agent import InboxOffline, gmail_oauth, pipeline, user_label, work_tabs
from inbox_triage_agent.gmail_client import GmailUnavailable
from inbox_triage_agent.gmail_oauth import (
    BadState, ExchangeFailed, OAuthNotConfigured, RevokedGrant, TokenKeyMissing,
    TokenRefreshFailed,
)
from inbox_triage_agent.sheet_writer import SheetsUnavailable

router = APIRouter()
logger = logging.getLogger("agentos.inbox")

INBOX_AGENT_ID = "a12"
INBOX_AGENT_NAME = "Inbox Triage"

#: Every unit of Inbox Triage work lands here — see THE RULE in run_tracking.py.
trail = ActivityTrail(agent_id=INBOX_AGENT_ID, agent_name=INBOX_AGENT_NAME, category="ops")

#: Wall clock ONE CRON FIRE may spend in total. Cloud Scheduler's attempt
#: deadline is 300s; staying under it keeps a slow fire from being counted
#: as a failed one and re-fired on top of itself.
CRON_BUDGET_DEFAULT_SECONDS = 270.0
#: The least WORK time a reached user's fire is given, on top of the reserves
#: (``pipeline.RESERVE_PLAN_SECONDS``) every share covers first. With many
#: backlogged users this caps how many one fire reaches; the rotation in
#: :func:`_round_robin` is what makes sure the ones it did not reach go first
#: on a later fire. Until 2026-12-01 the floor was a 60s share with the 65s of
#: reserves taken out of it inside the fire — a share with no work time in it.
FAIR_WORK_FLOOR_SECONDS = 30.0
#: Wall clock the disconnect of users who lost access may take, before any
#: polling. Each is a Google revoke call; they must not eat the poll.
PURGE_BUDGET_SECONDS = 30.0


class OAuthCompleteIn(BaseModel):
    code: str
    state: str


class SheetIn(BaseModel):
    ref: str


class WorkTabIn(BaseModel):
    """One row of the list she wants. ``id``: a tab she already has (so a
    rename keeps it). ``key``: a suggestion of her proposal she kept. Neither:
    a tab of her own. ``name`` and ``about`` are checked by the server's own
    rules (``work_tabs``: 30 / 1,000 characters after cleaning, with the
    sentence that says what to fix); the limit here is only a guard far above
    those, so a huge body is refused before it is processed character by
    character (security review S5). ``about``'s is ten times its rule, as
    ``ChatTextIn``'s is: a pasted description whose spacing and line breaks
    collapse under 1,000 is hers to keep, and any paste a person makes over
    it gets the rule's own sentence, not this guard's schema error."""

    id: Optional[str] = Field(default=None, max_length=64)
    key: Optional[str] = Field(default=None, max_length=64)
    name: Optional[str] = Field(default=None, max_length=2000)
    about: Optional[str] = Field(default=None, max_length=10 * work_tabs.ABOUT_MAX_CHARS)


class WorkTabsIn(BaseModel):
    items: Optional[list[WorkTabIn]] = Field(default=None, max_length=work_tabs.MAX_REQUEST_ITEMS)
    #: ``tabs.version`` as she opened the list; required.
    version: Optional[int] = None


#: The work tabs' refusals that are a JSON body of the contract's own shape,
#: not a ``detail`` sentence.
_TABS_ANSWERS = (work_tabs.WorkTabsRejected, work_tabs.WorkTabsStale, work_tabs.SuggestLimit)


def _tabs_answer(exc: Exception) -> JSONResponse:
    if isinstance(exc, work_tabs.WorkTabsRejected):
        return JSONResponse(status_code=422, content={"errors": exc.errors})
    if isinstance(exc, work_tabs.WorkTabsStale):
        return JSONResponse(status_code=409, content={"code": "stale", "message": work_tabs.MSG_STALE})
    return JSONResponse(status_code=429, content={"code": "limit", "message": work_tabs.MSG_LIMIT})


@contextmanager
def _mapped_errors() -> Iterator[None]:
    """The agent's exceptions → the honest HTTP status, with the agent's own
    sentence as the detail. Anything not listed is a 500 the catch-all logs."""
    try:
        yield
    except (work_tabs.WorkTabsOff, work_tabs.ExamplesUnknown) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InboxOffline as exc:
        raise HTTPException(status_code=503, detail="Inbox Triage is switched off on this deployment.") from exc
    except (OAuthNotConfigured, TokenKeyMissing) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (BadState, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RevokedGrant as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ExchangeFailed, GmailUnavailable, SheetsUnavailable, TokenRefreshFailed) as exc:
        logger.warning("a12 upstream failure: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _status(user: dict) -> dict:
    return pipeline.status_payload(str(user["id"]))


# ------------------------------- the panel --------------------------------

@router.get("/inbox/status")
def status(user: dict = Depends(get_current_user)) -> dict:
    """One read for the whole panel: the caller's own document, ``enabled``
    always true (see :func:`pipeline.status_payload`)."""
    with _mapped_errors():
        return _status(user)


@router.post("/inbox/oauth/start")
@silent("issues a consent URL only; the connection is recorded when oauth/complete lands")
def oauth_start(user: dict = Depends(get_current_user)) -> dict:
    """The Google consent URL for THIS caller. 503 with a sentence when the
    OAuth client or the token key is missing — checked here, so nobody is
    sent to Google for a connection the server could not store."""
    with _mapped_errors():
        gmail_oauth.require_token_key()
        url, _state = gmail_oauth.auth_url(str(user["id"]), login_hint=str(user["email"]))
    return {"url": url}


@router.post("/inbox/oauth/complete")
def oauth_complete(
    body: OAuthCompleteIn,
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("gmail_connected", "Gmail inbox connected", unit=CHANGE),
) -> dict:
    """The frontend posts Google's ``{code, state}`` here with the caller's
    bearer; the state must have been issued to this same caller."""
    with _mapped_errors():
        pipeline.connect(
            str(user["id"]), code=body.code, state=body.state, email=str(user["email"])
        )
        payload = _status(user)
    act.note("Gmail inbox connected")  # the address is personal data; not in the trail
    return payload


@router.put("/inbox/sheet")
def set_sheet(
    body: SheetIn,
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("sheet_set", "Inbox sheet set", unit=CHANGE),
) -> dict:
    with _mapped_errors():
        doc = pipeline.set_sheet(str(user["id"]), body.ref, email=str(user["email"]))
        payload = _status(user)
    sheet = doc.get("sheet") or {}
    act.note(f"Inbox sheet set — check: {sheet.get('check')}")
    return payload


@router.post("/inbox/sheet/check")
def check_sheet(
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("sheet_checked", "Inbox sheet re-checked", unit=CHANGE),
) -> dict:
    with _mapped_errors():
        doc = pipeline.recheck_sheet(str(user["id"]), email=str(user["email"]))
        payload = _status(user)
    sheet = doc.get("sheet") or {}
    act.note(f"Inbox sheet re-checked — {sheet.get('check')}")
    return payload


@router.post("/inbox/disconnect")
def disconnect(
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("gmail_disconnected", "Gmail inbox disconnected", unit=CHANGE),
) -> dict:
    """Revokes the grant at Google, then deletes the token and tracking.
    ``google_revoked`` (top level, beside the status shape) says whether
    Google confirmed the revoke, so the panel can tell the truth when it
    did not."""
    with _mapped_errors():
        result = pipeline.disconnect(str(user["id"]))
        payload = _status(user)
    act.note(
        "Gmail inbox disconnected — token and tracking deleted, sheet kept; "
        + ("Google permission revoked" if result.google_revoked else "Google revoke NOT confirmed")
    )
    return {**payload, "google_revoked": result.google_revoked}


# ------------------------- the "Work tabs" card (S5) -------------------------
# Contract: s5-api-contract.md. Behind INBOX_PROFILE (404 for anyone it does
# not cover). The caller's own document only; nothing is made in the sheet.
# Refusals that are the contract's JSON shapes (422 errors, 409 stale, 429
# limit) record nothing on the trail; neither does a 400/404 (raised).

@router.put("/inbox/tabs", response_model=None)
def put_tabs(
    body: WorkTabsIn,
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("work_tabs_saved", "Work tabs saved", unit=CHANGE),
) -> dict | JSONResponse:
    """The whole list she wants. Answers ``{"tabs": …}`` (the status block)."""
    if body.items is None:
        raise HTTPException(status_code=400, detail="The list of tabs is missing, so nothing was saved.")
    try:
        with _mapped_errors():
            tabs = pipeline.save_work_tabs(
                str(user["id"]), [item.model_dump() for item in body.items], version=body.version,
            )
    except _TABS_ANSWERS as exc:
        act.skip("refused: nothing was saved")
        return _tabs_answer(exc)
    kept = sum(1 for item in tabs["items"] if item["state"] not in (work_tabs.OFF, work_tabs.DELETED))
    # Counts only: tab names are hers, and may be words from her mail.
    act.note(f"Work tabs saved — {kept} kept, {len(tabs['items']) - kept} off")
    return {"tabs": tabs}


@router.post("/inbox/tabs/suggest", status_code=202, response_model=None)
def suggest_tabs(
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("work_tabs_suggest", "Fresh tab suggestions asked for", unit=CHANGE),
) -> dict | JSONResponse:
    """"Suggest again" / "Try again": the Profiler is asked for a fresh
    proposal at its next chance. 202; 429 past three a day."""
    try:
        with _mapped_errors():
            return pipeline.suggest_work_tabs(str(user["id"]))
    except _TABS_ANSWERS as exc:
        act.skip("refused: today's asks are used up")
        return _tabs_answer(exc)


@router.post("/inbox/tabs/dismiss")
def dismiss_tabs(
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("work_tabs_dismissed", "Work tabs: not now", unit=CHANGE),
) -> dict:
    """"Not now". Answers ``{"tabs": …}`` with ``dismissed_at``."""
    with _mapped_errors():
        tabs = pipeline.dismiss_work_tabs(str(user["id"]))
    return {"tabs": tabs}


@router.get("/inbox/tabs/examples")
def tab_examples(
    response: Response,
    key: str = Query(..., min_length=1, max_length=64),
    user: dict = Depends(get_current_user),
) -> dict:
    """Up to three sample subjects of one of HER suggestions, cut to 60
    characters. Third parties' words: never logged here, never cached."""
    with _mapped_errors():
        body = pipeline.work_tab_examples(str(user["id"]), key)
    response.headers["Cache-Control"] = "no-store"
    return body


# ------------------------------ chat (P1) ---------------------------------
# Contract: a12-chat api-contract.md as amended by decisions.md (reports are
# their own route; no proposals route in P1). Behind INBOX_CHAT: 403 {code:
# "off"} for anyone it does not cover. The caller's own record only — no
# route takes a user id. Every answer, refusals included, is a JSON body
# with ``Cache-Control: no-store``: they carry her words and her mail's.
# Refusals record nothing on the trail; a ``model_failed`` records a failed
# ``chat_answer``, because a model call was paid for.

#: A refusal code → its HTTP status.
_CHAT_STATUS: dict[str, int] = {
    pipeline.CHAT_OFF: 403,
    pipeline.CHAT_NOT_CONNECTED: 409, pipeline.CHAT_NO_SHEET: 409, pipeline.CHAT_SHEET_LAYOUT: 409,
    pipeline.CHAT_BUSY: 409,
    pipeline.CHAT_EMPTY: 422, pipeline.CHAT_TOO_LONG: 422,
    pipeline.CHAT_DAILY_CAP_CODE: 429, pipeline.CHAT_READ_CAP_CODE: 429, pipeline.CHAT_TICKET_CAP_CODE: 429,
    pipeline.CHAT_TICKET_NOT_SAVED: 502,
    pipeline.CHAT_MODEL_PAUSED: 503, pipeline.CHAT_SHEET_UNREACHABLE: 503, pipeline.CHAT_MODEL_FAILED: 503,
    pipeline.CHAT_OFFLINE: 503,
}
_NO_STORE = {"Cache-Control": "no-store"}
_CHAT_INTERNAL = "Something went wrong on our side (logged). Please try again."


class ChatTextIn(BaseModel):
    """A question or a report. ``text``: the 1..1000-character rule is the
    server's own (422 ``empty`` / ``too_long`` with a sentence); the limit
    here only refuses a huge body before it is processed. ``client_id``:
    made once by the panel per typed message, re-sent on a retry."""

    text: str = Field(..., max_length=10_000)
    client_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


def _chat_json(status_code: int, body: dict) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=body, headers=_NO_STORE)


def _chat_refusal(exc: pipeline.ChatRefused) -> JSONResponse:
    return _chat_json(_CHAT_STATUS.get(exc.code, 500), exc.body())


def _chat_internal(what: str, user: dict) -> JSONResponse:
    logger.exception("a12 chat: %s failed for user %s with an internal error", what, user_label(str(user["id"])))
    return _chat_json(500, {"code": "internal", "message": _CHAT_INTERNAL})


@router.get("/inbox/chat", response_model=None)
def chat_history(
    limit: int = Query(pipeline.CHAT_HISTORY_DEFAULT, ge=1, le=pipeline.CHAT_HISTORY_MAX),
    user: dict = Depends(get_current_user),
) -> JSONResponse:
    """Her turns, oldest first, with the day's count. One Firestore read."""
    try:
        body = pipeline.chat_history(str(user["id"]), limit=limit)
    except pipeline.ChatRefused as exc:
        return _chat_refusal(exc)
    except Exception:  # noqa: BLE001 — logged with its trace; the body says nothing of it
        return _chat_internal("reading the chat history", user)
    return _chat_json(200, body)


@router.post("/inbox/chat/messages", response_model=None)
def chat_message(
    body: ChatTextIn,
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("chat_answer", "Inbox chat question answered", unit=OUTPUT),
) -> JSONResponse:
    """One question, answered whole (never streamed), in at most 28 s."""
    try:
        reply = pipeline.chat_send(str(user["id"]), body.text, body.client_id)
    except pipeline.ChatRefused as exc:
        if exc.code == pipeline.CHAT_MODEL_FAILED:
            act.note(f"Inbox chat: no answer ({exc.cause or 'model'})", status="failed", usage=exc.usage)
        else:
            act.skip(f"refused: {exc.code}")
        return _chat_refusal(exc)
    except Exception:  # noqa: BLE001 — see chat_history
        act.skip("internal error: logged")
        return _chat_internal("answering a chat question", user)
    if reply.replayed:
        act.skip("replay: the stored turn, nothing asked")
    else:
        # The kind and counts: her words and the answer's are never in the trail.
        act.note(f"Inbox chat answer: {reply.kind}, {reply.cites} citation(s), {reply.seconds:.1f}s",
                 usage=reply.usage)
    return _chat_json(200, reply.body)


@router.post("/inbox/chat/reports", response_model=None)
def chat_report(
    body: ChatTextIn,
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("chat_ticket", "Problem reported from Inbox chat", unit=CHANGE),
) -> JSONResponse:
    """Her problem report, to the admins' Asks inbox, as she wrote it. No
    model call. Writes one ``asks`` row whose ``from`` is the token identity
    — the rule of ``POST /api/asks``."""
    try:
        filed = pipeline.chat_report(
            str(user["id"]), body.text, body.client_id, sender=lambda: _ask_sender(user))
    except pipeline.ChatRefused as exc:
        act.skip(f"refused: {exc.code}")
        return _chat_refusal(exc)
    except Exception:  # noqa: BLE001 — see chat_history
        act.skip("internal error: logged")
        return _chat_internal("filing a chat report", user)
    if filed.replayed:
        act.skip("replay: already filed and stored")
    else:
        act.note(f"Problem reported to the team from Inbox chat: {filed.ref}")
    return _chat_json(200, filed.body)


@router.delete("/inbox/chat", response_model=None)
def chat_clear(
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("chat_cleared", "Inbox chat history cleared", unit=CHANGE),
) -> JSONResponse:
    """Clears her turns; the day's count is kept, filed reports stay with the team."""
    try:
        body, cleared = pipeline.chat_clear(str(user["id"]))
    except pipeline.ChatRefused as exc:
        act.skip(f"refused: {exc.code}")
        return _chat_refusal(exc)
    except Exception:  # noqa: BLE001 — see chat_history
        act.skip("internal error: logged")
        return _chat_internal("clearing the chat history", user)
    if cleared:
        act.note(f"Inbox chat history cleared: {cleared} turn(s)")
    else:
        act.skip("nothing to clear")
    return _chat_json(200, body)


# --------------------------------- cron -----------------------------------

def _cron_budget_seconds() -> float:
    raw = os.environ.get("INBOX_CRON_BUDGET_SECONDS", "")
    try:
        return max(10.0, min(float(raw), 840.0)) if raw else CRON_BUDGET_DEFAULT_SECONDS
    except ValueError:
        logger.warning("INBOX_CRON_BUDGET_SECONDS=%r is not a number — using default", raw)
        return CRON_BUDGET_DEFAULT_SECONDS


#: The cron's clock — a module name so a test can drive the budget split
#: without patching ``time`` for the whole process.
_monotonic = time.monotonic

#: One handle for logs and the envelope, shared with the pipeline.
_label = user_label


def _has_access(email: str) -> bool:
    """Whether the account behind a connection could still reach a12 today —
    the cron's mirror of what a request has to pass, built from the SAME two
    rules rather than a third copy: ``auth.is_allowed_email`` (what sign-in
    admits, and what ``get_current_user`` re-applies on every request) and
    ``security.is_geo_only`` (what ``deny_outside_geo`` refuses on every a12
    route)."""
    return is_allowed_email(email) and not is_geo_only(email)


def _breaker_opened_this_fire() -> dict:
    """The model breaker a fire in this sweep just opened, for the envelope.
    A failed read must not turn the 503 into a 500: the open state is known."""
    try:
        return pipeline.model_breaker_view(firestore_repo.get_inbox_model_breaker())
    except Exception:  # noqa: BLE001 — the status code already says it
        logger.exception("a12 cron could not re-read the model breaker it opened")
        return {**pipeline.model_breaker_view(None), "open": True}


def _rotation_offset(count: int, now: float | None = None) -> int:
    """Which connected user goes first this fire. Advances by one every poll
    interval, so over ``count`` fires every user leads once — no user is
    always last behind the same heavy backfill. Stateless on purpose: a
    persisted cursor would be one more write per fire to keep a rotation."""
    if not count:
        return 0
    return int((time.time() if now is None else now) // pipeline.POLL_INTERVAL_SECONDS) % count


def _round_robin(items: list) -> list:
    offset = _rotation_offset(len(items))
    return items[offset:] + items[:offset]


#: How many log labels the revoked-connections line carries at most.
REVOKED_REPORT_LABELS = 10
#: The hour (since the epoch) this process last made the report in.
_revoked_reported_hour: int | None = None


def _revoked_report_due(now: float | None = None) -> bool:
    """Is this the first poll slot of the hour? Stateless, like
    :func:`_rotation_offset`: twelve five-minute polls an hour, and the report
    rides on the first — so it costs one query an hour, not one a poll, and
    no document is kept just to remember when it last ran."""
    seconds = time.time() if now is None else now
    slots = max(1, 3600 // pipeline.POLL_INTERVAL_SECONDS)
    return int(seconds // pipeline.POLL_INTERVAL_SECONDS) % slots == 0


def _report_revoked() -> None:
    """Say, at WARNING and at most once an hour, how many connections have
    had their Gmail grant revoked for over a day (``pipeline.revoked_connections``).

    Such a user is on no list this cron polls — it reads the CONNECTED ones —
    so every poll answers 200 while their sheet goes stale; on 2026-12-08 the
    largest inbox had been in that state for eight days. The line is what an
    alert reads: counts and log labels, never an address.

    Never fails the poll: a report that cannot be made is logged and the
    poll goes on. A second poll landing in the same slot of the same process
    (a Scheduler retry) does not say it twice."""
    global _revoked_reported_hour
    try:
        if not _revoked_report_due():
            return
        hour = int(time.time() // 3600)
        if _revoked_reported_hour == hour:
            return
        _revoked_reported_hour = hour
        count, oldest_hours, labels = pipeline.revoked_connections()
        if count:
            logger.warning(
                "a12 revoked connections: n=%d oldest_hours=%d users=%s",
                count, oldest_hours, ",".join(labels[:REVOKED_REPORT_LABELS]),
            )
    except Exception:  # noqa: BLE001 — an ops line must never cost a poll
        logger.exception("a12 cron could not count the revoked connections")


@router.post("/inbox/cron/poll", dependencies=[Depends(require_cron_caller("INBOX_CRON_KEY"))])
def cron_poll(
    response: Response,
    act: Activity = trail.records("cron_poll", "Scheduled inbox poll", unit=JOB, actor=CRON),
) -> dict:
    """Every five minutes: one fire per connected user who still has access.

    Who: every connection with Gmail connected, each resolved to its user
    record for the CURRENT address (the ownership and mailbox checks run
    against it). A connection whose user was deleted, is no longer admitted
    at sign-in, or is confined to GEO is disconnected — revoked and cleared,
    as a disconnect — and never polled.

    The model first: :func:`pipeline.model_gate` reads the global model
    breaker once. Open (the provider refused the a12 account on an earlier
    fire) → no user is fired, every checkpoint stays put, and at most one
    probe call is made per cool-off. A fire that is refused mid-sweep opens
    it, and the users after it are not fired either.

    Fairness: the budget is split, not first-come. Every share first covers
    the reserves a fire keeps back (``pipeline.RESERVE_PLAN_SECONDS``) and
    then an equal part of the work time left after every remaining user's
    reserves (at least ``FAIR_WORK_FLOOR_SECONDS``), so a huge backfill cannot
    take the whole fire and no share is all reserve; what an idle user leaves
    is re-split among the rest; and the starting user rotates every fire, so
    the ones a crowded fire could not reach lead later ones. A user left with
    less than ``pipeline.MIN_FIRE_SECONDS`` — or whose fire finds its share
    cannot cover its own reserves — is ``deferred``: not ok, recorded on their
    panel, never reported as a success.

    Status is honest, because Cloud Scheduler only reads the code:

    * 200 — every fire that ran was ok (skips, e.g. an open Sheets breaker or
      a held lease, are neither failures nor work).
    * 207 — some fires failed or were deferred, and at least one worked.
    * 502 — fires ran and none worked, at least one failed.
    * 503 — the model breaker is open (``status: model_unavailable``); or
      every fire was deferred for want of budget (``status: deferred``); or
      who-is-connected / the breaker could not be read at all.

    An idle fire — nothing connected, nothing new, the previous fire still
    holding the lease, or every inbox paused by a breaker that is already
    open — records no trail row: 288 fires a day must not become 288 rows.
    """
    budget = _cron_budget_seconds()
    deadline = _monotonic() + budget

    # Who, in two reads (the connections, then every user record in one
    # batch). A failure here fails the fire closed: neither polling nor
    # disconnecting on a guess about who still has access.
    eligible: list[tuple[str, str]] = []
    lost: list[str] = []
    try:
        connected = sorted(set(firestore_repo.list_connected_inbox_user_ids()))
        accounts = firestore_repo.get_users_by_ids(connected)
        for user_id in connected:
            email = str((accounts.get(user_id) or {}).get("email") or "").strip().lower()
            if email and _has_access(email):
                eligible.append((user_id, email))
            else:
                lost.append(user_id)
    except Exception as exc:  # noqa: BLE001 — reported as a failed fire, not a crash
        logger.exception("a12 cron could not resolve connected users")
        raise HTTPException(
            status_code=503,
            detail="Inbox Triage could not read who is connected; nothing was polled.",
        ) from exc

    # Who is NOT on that list and should be: grants revoked over a day ago.
    # Once an hour, one bounded query, and never a reason for this poll to fail.
    _report_revoked()

    # Lost access: revoke and clear their grant, the same as a disconnect, so
    # regaining access never silently resumes polling. First, on its own small
    # budget, so it can neither be starved by the poll nor starve it. A
    # failure here must not fail the poll; the next fire finds them again.
    disconnected = 0
    if lost:
        try:
            disconnected = pipeline.purge_without_access(
                lost, deadline=min(deadline, _monotonic() + PURGE_BUDGET_SECONDS)
            )
        except Exception:  # noqa: BLE001 — retried on the next fire; logged loudly
            logger.exception("a12 cron could not disconnect users who lost access")

    order = _round_robin(eligible)
    try:
        # Nobody to poll is nobody to probe for: no read, no model call.
        gate = pipeline.model_gate() if order else pipeline.ModelGate(open=False)
    except Exception as exc:  # noqa: BLE001 — reported as a failed fire, not a crash
        logger.exception("a12 cron could not read the model breaker")
        raise HTTPException(
            status_code=503,
            detail="Inbox Triage could not read the model breaker; nothing was polled.",
        ) from exc

    users: list[dict] = []
    unreached = 0
    model_open = gate.open
    for index, (user_id, email) in enumerate(order):
        if model_open:
            # The provider refuses the account: no fire, no lease, nothing of
            # Gmail or Sheets asked. Mail waits behind a held checkpoint.
            users.append({"user": _label(user_id), **pipeline.FireReport(
                user_id=user_id, skipped=pipeline.SKIPPED_MODEL_BREAKER).as_dict()})
            continue
        remaining = deadline - _monotonic()
        if remaining < pipeline.MIN_FIRE_SECONDS:
            unreached = len(order) - index
            reason = (
                "This poll was postponed: the scheduled run had no time left for this inbox. "
                "It goes earlier on a later run. Mail is delayed, not lost."
            )
            for later_id, _later_email in order[index:]:
                deferral = pipeline.defer(later_id, reason=reason)
                users.append({"user": _label(later_id), **deferral.as_dict()})
            break
        left = len(order) - index
        # Every user still to go keeps its reserves; the work time that is
        # left after them is what gets split.
        work = max(FAIR_WORK_FLOOR_SECONDS, (remaining - left * pipeline.RESERVE_PLAN_SECONDS) / left)
        try:
            report = pipeline.fire(
                user_id, email=email,
                budget_seconds=min(pipeline.RESERVE_PLAN_SECONDS + work, remaining,
                                   pipeline.FIRE_BUDGET_SECONDS),
            )
        except Exception as exc:  # noqa: BLE001 — one user must not kill the sweep
            logger.exception("a12 cron fire failed for user %s", _label(user_id))
            users.append({"user": _label(user_id), "ok": False, "error": str(exc), "skipped": None})
            continue
        users.append({"user": _label(user_id), **report.as_dict()})
        if report.model_refused:
            model_open = True  # the users after this one wait for the probe

    deferred = sum(1 for u in users if u.get("deferred"))
    failed = sum(1 for u in users if not u.get("ok", True) and not u.get("deferred"))
    skipped = sum(1 for u in users if u.get("skipped"))
    worked = len(users) - failed - deferred - skipped
    out: dict = {
        "status": "ok", "ok": worked, "failed": failed, "deferred": deferred, "skipped": skipped,
        "unreached": unreached, "no_access": len(lost), "disconnected": disconnected,
        "budget_seconds": budget, "users": users,
    }
    if model_open:
        out["status"] = "model_unavailable"
        out["model_breaker"] = gate.view if gate.open else _breaker_opened_this_fire()
        response.status_code = 503
        logger.error(
            "a12 cron poll: the model breaker is open (status=%s); no inbox was summarised",
            out["model_breaker"].get("status"),
        )
    elif failed and not worked:
        out["status"] = "failed"
        response.status_code = 502
        logger.error("a12 cron poll FAILED: %d user(s) failed and none worked", failed)
    elif deferred and not worked:
        out["status"] = "deferred"
        response.status_code = 503
        logger.error("a12 cron poll did no work: all %d user(s) deferred for want of budget", deferred)
    elif failed or deferred:
        out["status"] = "partial"
        response.status_code = 207
        logger.warning(
            "a12 cron poll degraded: %d failed, %d deferred of %d", failed, deferred, len(users)
        )
    if unreached:
        logger.warning("a12 cron ran out of budget before %d user(s); they lead a later fire", unreached)

    rows = sum(int(u.get("new_rows") or 0) for u in users)
    retried = sum(int(u.get("retried_rows") or 0) for u in users)
    read = sum(int(u.get("messages_read") or 0) for u in users)
    if not failed and not deferred and not rows and not retried and not read and not disconnected:
        reasons = {u.get("skipped") for u in users if u.get("skipped")}
        paused = sum(1 for u in users if u.get("skipped") == pipeline.SKIPPED_SHEET_UNREACHABLE)
        if reasons == {"previous fire still running"}:
            act.skip("previous fire still running")
        elif pipeline.SKIPPED_MODEL_BREAKER in reasons:
            # Already open before this fire: the refusal that opened it was
            # recorded then. The 503 is what pages; a row per fire is noise.
            act.skip("model unavailable: polling paused for every inbox")
        elif paused:
            # An open Sheets breaker: not a failure (those were reported when
            # the breaker opened), so no 207 and no trail row — but not "idle".
            act.skip(f"sheet unreachable: polling paused for {paused} connection(s)")
        else:
            act.skip("idle fire: nothing connected or no new mail")
    else:
        act.note(
            f"Scheduled inbox poll — {rows} rows added, {retried} re-checked, "
            f"{read} messages read, {failed} failed, {deferred} deferred, "
            f"{disconnected} disconnected for lost access",
            status=out["status"],
        )
    return out
