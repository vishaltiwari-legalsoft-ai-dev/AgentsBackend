"""The routes, driven through the real application: who may reach what, the
one status shape every write answers with, the 503 sentences when the
deployment is not configured, the cron key, the idle-fire silence, and the
ledger entries that make the routes exist."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import app  # noqa: F401 — registers the agent roots on sys.path
from app.config import settings
from app.main import app as fastapi_app
from app.routers import inbox
from app.security import get_current_user
from app.services import firestore_repo, run_tracking
from inbox_triage_agent import InboxOffline, gmail_oauth, pipeline, sheet_writer
from inbox_triage_agent.pipeline import FireReport
from inbox_triage_agent.sheet_writer import SheetCheck

from .test_pipeline import SID, STORE_SEAMS, FakeStore, _connected_doc

client = TestClient(fastapi_app, raise_server_exceptions=False)

OWNER = {"id": "user-aaaa", "email": "her@legalsoft.com",
         "session_id": "s", "timezone": "Asia/Kolkata"}
#: Any other signed-in member of the platform — no role, no list.
COLLEAGUE = {"id": "user-bbbb", "email": "him@legalsoft.com",
             "session_id": "s", "timezone": "UTC"}
STATUS_KEYS = {
    "enabled", "service_account_email", "gmail", "sheet", "backfill", "last_poll",
    "next_poll_at", "sheet_breaker", "model_breaker", "deferred", "focus", "sorter", "profile",
    "chat", "rows_24h", "needs_review", "generated_at",
}


@pytest.fixture(autouse=True)
def _isolated_overrides():
    saved = dict(fastapi_app.dependency_overrides)
    yield
    fastapi_app.dependency_overrides.clear()
    fastapi_app.dependency_overrides.update(saved)


@pytest.fixture(autouse=True)
def _no_revoked_report(monkeypatch):
    """The hourly revoked-connections line is due by the wall clock (the
    first poll of each hour). Off here unless a test turns it on, so no test
    depends on the minute it runs at."""
    monkeypatch.setattr(inbox, "_revoked_report_due", lambda now=None: False)
    monkeypatch.setattr(inbox, "_revoked_reported_hour", None)


@pytest.fixture()
def as_user():
    def _install(user: dict) -> None:
        caller = dict(user)
        fastapi_app.dependency_overrides[get_current_user] = lambda: dict(caller)
    return _install


@pytest.fixture()
def store(monkeypatch) -> FakeStore:
    fake = FakeStore()
    for name in STORE_SEAMS:
        monkeypatch.setattr(firestore_repo, name, getattr(fake, name))
    monkeypatch.setattr(sheet_writer, "service_account_email", lambda: "hub@project.iam.gserviceaccount.com")
    from marketing_research_agent import sources_registry

    monkeypatch.setattr(sources_registry, "find_source", lambda sid: None)
    return fake


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setattr(settings, "inbox_google_client_id", "cid", raising=False)
    monkeypatch.setattr(settings, "inbox_google_client_secret", "sec", raising=False)
    monkeypatch.setattr(settings, "inbox_token_key", Fernet.generate_key().decode(), raising=False)


@pytest.fixture()
def trail(monkeypatch) -> list[dict]:
    """What the activity trail would have written."""
    rows: list[dict] = []
    monkeypatch.setattr(run_tracking, "record_activity", lambda user, **kw: rows.append(kw))
    return rows


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

def test_status_for_any_signed_in_user_is_enabled_and_reads_only_their_document(as_user, store, monkeypatch):
    as_user(COLLEAGUE)
    store.connections[OWNER["id"]] = _connected_doc()
    read: list[str] = []
    real_get = store.get_inbox_connection
    monkeypatch.setattr(firestore_repo, "get_inbox_connection", lambda uid: read.append(uid) or real_get(uid))
    resp = client.get("/api/inbox/status")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == STATUS_KEYS
    assert body["enabled"] is True
    assert body["service_account_email"] == "hub@project.iam.gserviceaccount.com"
    assert body["gmail"]["connected"] is False and body["next_poll_at"] is None
    assert read == [COLLEAGUE["id"]], "the caller's own document and no other"


def test_status_for_the_owner_reads_her_document_only(as_user, store):
    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    store.connections["user-zzzz"] = {**_connected_doc(), "gmail": {"connected": True, "address": "x@y"}}
    body = client.get("/api/inbox/status").json()
    assert body["enabled"] is True and body["gmail"]["address"] == "her@firm.com"
    assert body["service_account_email"] == "hub@project.iam.gserviceaccount.com"
    assert body["sheet"]["id"] == SID and body["backfill"]["state"] == "running"
    assert "sealed" not in resp_text(body)


def resp_text(body) -> str:
    import json

    return json.dumps(body)


def test_status_carries_why_the_sheet_is_not_sorted_to_the_panel_and_nothing_when_it_is(as_user, store):
    """Pinned 2026-09-30. A sheet that cannot be sorted still gets its mail,
    so the reason cannot travel as a failed poll: it has a field of its own,
    and an older document without it reads as no note."""
    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    sheet = client.get("/api/inbox/status").json()["sheet"]
    assert (sheet["ordering"], sheet["ordering_note"]) == ("already", None)

    note = ("The Inbox tab has not been put in newest-first order yet: it has merged cells at "
            "K3:K4, and Google Sheets cannot sort rows that are merged together. Unmerge them "
            "(Format > Merge cells > Unmerge). New mail is still added at the top. The agent "
            "tries the sort again every hour.")
    store.connections[OWNER["id"]]["sheet"].update(ordering="blocked", ordering_note=note)
    store.connections[OWNER["id"]]["last_poll"] = {
        "at": "2026-09-30T04:00:00+00:00", "ok": True, "messages_read": 2, "error": None}
    body = client.get("/api/inbox/status").json()
    assert (body["sheet"]["ordering"], body["sheet"]["ordering_note"]) == ("blocked", note)
    assert body["sheet"]["check"] == "ok" and body["last_poll"]["ok"] is True
    assert set(body) == STATUS_KEYS and SID not in note


def test_status_carries_a_filtered_sheet_as_information_with_the_same_shape(as_user, store):
    """Pinned 2026-10-19. ``ordering`` gains the value ``filtered`` for a
    sheet she keeps a basic filter on; the note is neutral. The payload's
    keys do not change — the console reads the new value with a default —
    and ``ordering_at``, the pipeline's own bookkeeping, does not travel."""
    from inbox_triage_agent.sheet_layout import FILTERED_NOTE

    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    store.connections[OWNER["id"]]["sheet"].update(
        ordering="filtered", ordering_note=FILTERED_NOTE, ordering_at="2026-10-19T04:00:00+00:00",
    )
    store.connections[OWNER["id"]]["last_poll"] = {
        "at": "2026-10-19T04:05:00+00:00", "ok": True, "messages_read": 3, "error": None}

    body = client.get("/api/inbox/status").json()

    assert (body["sheet"]["ordering"], body["sheet"]["ordering_note"]) == ("filtered", FILTERED_NOTE)
    assert body["sheet"]["check"] == "ok" and body["last_poll"]["ok"] is True
    assert set(body) == STATUS_KEYS
    assert set(body["sheet"]) == {"id", "url", "title", "check", "checked_at", "ordering", "ordering_note"}
    assert "ordering_at" not in resp_text(body) and SID not in FILTERED_NOTE
    for banned in ("every hour", "Remove filter", "not been put", "tries"):
        assert banned not in FILTERED_NOTE


def test_status_needs_a_signed_in_caller():
    assert client.get("/api/inbox/status").status_code == 401


# --------------------------------------------------------------------------- #
# Who may use it: everyone with platform access, except GEO-only accounts
# --------------------------------------------------------------------------- #

A12_PANEL_ROUTES = [
    ("GET", "/api/inbox/status"),
    ("POST", "/api/inbox/oauth/start"),
    ("POST", "/api/inbox/oauth/complete"),
    ("PUT", "/api/inbox/sheet"),
    ("POST", "/api/inbox/sheet/check"),
    ("POST", "/api/inbox/disconnect"),
]
#: Slice S5's "Work tabs" card, behind INBOX_PROFILE.
A12_TABS_ROUTES = [
    ("PUT", "/api/inbox/tabs"),
    ("POST", "/api/inbox/tabs/suggest"),
    ("POST", "/api/inbox/tabs/dismiss"),
    ("GET", "/api/inbox/tabs/examples"),
]


@pytest.fixture()
def real_auth(monkeypatch):
    """The real ``get_current_user`` and scope wall, driven by real tokens.
    One member domain, one GEO-only outside contractor."""
    fastapi_app.dependency_overrides.pop(get_current_user, None)
    monkeypatch.setattr(settings, "jwt_secret", "a12-access-test-" + "0" * 32)
    monkeypatch.setattr(settings, "allowed_email_domains", "legalsoft.com")
    monkeypatch.setattr(settings, "allowed_emails", "contractor@aivirtual.com")
    monkeypatch.setattr(settings, "geo_only_emails", "contractor@aivirtual.com")
    monkeypatch.setattr(settings, "creator_emails", "owner@legalsoft.com")
    monkeypatch.setattr(settings, "admin_emails", "")


def _bearer(user_id: str, email: str) -> dict[str, str]:
    from app.security import create_token

    return {"Authorization": f"Bearer {create_token(user_id, email)}"}


@pytest.mark.parametrize("method, path", A12_PANEL_ROUTES)
def test_every_panel_route_is_open_to_any_signed_in_member(real_auth, store, configured, method, path, monkeypatch):
    """No role, no list, not a Creator: a plain member reaches every route.
    Whatever each answers (a 400 for an empty body is fine), it is never the
    403 of a role gate or of the scope wall."""
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: SheetCheck("ok", "Mine"))
    resp = client.request(method, path, headers=_bearer("user-plain", "plain.member@legalsoft.com"),
                          json={"code": "c", "state": "s", "ref": SID})
    assert resp.status_code != 403, (method, path, resp.text)
    assert resp.status_code in (200, 400), (method, path, resp.status_code, resp.text)


@pytest.mark.parametrize("method, path", A12_PANEL_ROUTES)
def test_a_geo_only_account_is_refused_by_the_scope_wall_on_every_panel_route(
    real_auth, store, method, path, monkeypatch
):
    from app.scopes import SCOPE_REFUSED

    monkeypatch.setattr(firestore_repo, "get_inbox_connection",
                        lambda uid: pytest.fail("a GEO-only account must not reach the store"))
    resp = client.request(method, path, headers=_bearer("user-geo", "contractor@aivirtual.com"),
                          json={"code": "c", "state": "s", "ref": SID})
    assert resp.status_code == 403 and resp.json()["detail"] == SCOPE_REFUSED


def test_an_account_the_sign_in_rule_no_longer_admits_is_401_on_the_next_request(real_auth, store, monkeypatch):
    headers = _bearer("user-live", "colleague@legalsoft.com")
    assert client.get("/api/inbox/status", headers=headers).json()["enabled"] is True
    monkeypatch.setattr(settings, "allowed_email_domains", "")
    assert client.get("/api/inbox/status", headers=headers).status_code == 401
    assert client.post("/api/inbox/disconnect", headers=headers).status_code == 401


# --------------------------------------------------------------------------- #
# oauth
# --------------------------------------------------------------------------- #

def test_oauth_start_answers_503_with_a_sentence_until_the_deployment_is_configured(as_user, monkeypatch, trail):
    as_user(OWNER)
    monkeypatch.setattr(settings, "inbox_google_client_id", "", raising=False)
    monkeypatch.setattr(settings, "inbox_google_client_secret", "", raising=False)
    monkeypatch.setattr(settings, "inbox_token_key", Fernet.generate_key().decode(), raising=False)
    resp = client.post("/api/inbox/oauth/start")
    assert resp.status_code == 503 and "INBOX_GOOGLE_CLIENT_ID" in resp.json()["detail"]
    monkeypatch.setattr(settings, "inbox_google_client_id", "cid", raising=False)
    monkeypatch.setattr(settings, "inbox_google_client_secret", "sec", raising=False)
    monkeypatch.setattr(settings, "inbox_token_key", "", raising=False)
    resp = client.post("/api/inbox/oauth/start")
    assert resp.status_code == 503 and "INBOX_TOKEN_KEY" in resp.json()["detail"]
    assert "\n" not in resp.json()["detail"]
    assert trail == [], "start records nothing — it is declared silent"


def test_oauth_start_returns_the_consent_url_bound_to_the_caller(as_user, configured):
    as_user(OWNER)
    resp = client.post("/api/inbox/oauth/start")
    assert resp.status_code == 200, resp.text
    url = resp.json()["url"]
    assert url.startswith(gmail_oauth.AUTH_ENDPOINT) and "gmail.readonly" in url
    state = url.rsplit("state=", 1)[1]
    gmail_oauth.read_state(state, user_id=OWNER["id"])


def test_oauth_complete_refuses_a_bad_state_and_records_nothing(as_user, configured, trail, store):
    as_user(OWNER)
    resp = client.post("/api/inbox/oauth/complete", json={"code": "c", "state": "junk"})
    assert resp.status_code == 400 and "start again" in resp.json()["detail"]
    assert trail == [] and store.connections == {}


def test_oauth_complete_answers_the_status_shape_and_records_a_change(as_user, configured, trail, store, monkeypatch):
    as_user(OWNER)

    def fake_connect(user_id, *, code, state, email):
        store.connections[user_id] = _connected_doc()
        return store.connections[user_id]
    monkeypatch.setattr(pipeline, "connect", fake_connect)
    resp = client.post("/api/inbox/oauth/complete", json={"code": "c", "state": "s"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == STATUS_KEYS and body["gmail"]["connected"] is True
    assert "sealed" not in resp_text(body)
    assert [row["action"] for row in trail] == ["gmail_connected"]
    assert trail[0]["usage_action"] is None, "a connection is a change, not output"
    assert "her@firm.com" not in trail[0]["task"]


def test_offline_deployments_answer_503_not_500(as_user, configured, monkeypatch):
    as_user(OWNER)
    monkeypatch.setattr(gmail_oauth, "make_state", lambda uid: "s")
    monkeypatch.setattr(gmail_oauth, "read_state", lambda state, *, user_id: None)
    resp = client.post("/api/inbox/oauth/complete", json={"code": "c", "state": "s"})
    assert resp.status_code == 503 and "switched off" in resp.json()["detail"]


# --------------------------------------------------------------------------- #
# sheet
# --------------------------------------------------------------------------- #

def test_put_sheet_validates_the_reference_then_checks_and_stores(as_user, store, trail, monkeypatch):
    as_user(OWNER)
    resp = client.put("/api/inbox/sheet", json={"ref": "nonsense"})
    assert resp.status_code == 400 and "Google Sheet" in resp.json()["detail"]
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: SheetCheck("not_shared", ""))
    resp = client.put("/api/inbox/sheet", json={"ref": f"https://docs.google.com/spreadsheets/d/{SID}/edit"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == STATUS_KEYS
    assert body["sheet"] == {**body["sheet"], "id": SID, "check": "not_shared"}
    assert [row["action"] for row in trail] == ["sheet_set"]
    assert "not_shared" in trail[0]["task"]


def test_sheet_check_reruns_the_check_and_answers_400_without_a_sheet(as_user, store, monkeypatch):
    as_user(OWNER)
    resp = client.post("/api/inbox/sheet/check")
    assert resp.status_code == 400 and "No sheet" in resp.json()["detail"]
    store.connections[OWNER["id"]] = {"sheet": {"id": SID, "check": "not_shared"}}
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: SheetCheck("ok", "Her inbox"))
    body = client.post("/api/inbox/sheet/check").json()
    assert body["sheet"]["check"] == "ok" and body["sheet"]["title"] == "Her inbox"


def test_a_sheets_outage_is_502_with_the_reason(as_user, store, monkeypatch):
    as_user(OWNER)
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: (_ for _ in ()).throw(
        sheet_writer.SheetsUnavailable("Sheets metadata failed after 3 attempts: timed out")))
    resp = client.put("/api/inbox/sheet", json={"ref": SID})
    assert resp.status_code == 502 and "after 3 attempts" in resp.json()["detail"]


def test_disconnect_keeps_the_sheet_and_answers_the_status_shape(as_user, store, trail):
    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    body = client.post("/api/inbox/disconnect").json()
    assert set(body) == STATUS_KEYS | {"google_revoked"}
    assert body["google_revoked"] is False, "offline, so Google never confirmed a revoke"
    assert body["gmail"]["connected"] is False and body["sheet"]["id"] == SID
    assert "refresh_token_enc" not in store.connections[OWNER["id"]]
    assert [row["action"] for row in trail] == ["gmail_disconnected"]


# --------------------------------------------------------------------------- #
# cron
# --------------------------------------------------------------------------- #

def test_cron_refuses_without_a_key_then_with_the_wrong_key(monkeypatch, trail):
    monkeypatch.delenv("INBOX_CRON_KEY", raising=False)
    assert client.post("/api/inbox/cron/poll").status_code == 503
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    assert client.post("/api/inbox/cron/poll", headers={"x-cron-key": "wrong"}).status_code == 403
    assert trail == []


def _member(store: FakeStore, user: dict) -> None:
    """A connected user with a live user record on the member domain."""
    store.users[user["email"]] = {"id": user["id"], "email": user["email"]}
    store.connections[user["id"]] = _connected_doc()


@pytest.fixture()
def members_domain(monkeypatch):
    monkeypatch.setattr(settings, "allowed_email_domains", "legalsoft.com")
    monkeypatch.setattr(settings, "geo_only_emails", "")


def test_an_idle_fire_records_no_trail_row(monkeypatch, store, trail, members_domain):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(user_id=uid))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok" and body["ok"] == 1 and body["users"][0]["new_rows"] == 0
    assert trail == [], "288 idle fires a day must not be 288 rows"


def test_a_fire_with_rows_records_one_job_and_names_nobody(monkeypatch, store, trail, members_domain):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(
        user_id=uid, new_rows=3, messages_read=3, backfill_state="running"))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    body = resp.json()
    assert resp.status_code == 200 and body["no_access"] == 0 and body["disconnected"] == 0
    assert len(body["users"]) == 1 and "user-aaaa" not in resp_text(body) and "@" not in resp_text(body)
    assert [row["action"] for row in trail] == ["cron_poll"]
    assert trail[0]["usage_action"] == "session" and "3 rows added" in trail[0]["task"]


def test_a_fire_holding_the_lease_is_skipped_and_said_so(monkeypatch, store, trail, members_domain):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(
        user_id=uid, skipped="previous fire still running"))
    body = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"}).json()
    assert body["skipped"] == 1 and body["users"][0]["skipped"] == "previous fire still running"
    assert trail == []


def test_every_user_failing_is_502_and_some_is_207(monkeypatch, store, trail, members_domain):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, {"id": "ua", "email": "a@legalsoft.com"})
    _member(store, {"id": "ub", "email": "b@legalsoft.com"})
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(
        user_id=uid, ok=False, error="Gmail profile was refused: HTTP 403"))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 502 and resp.json()["status"] == "failed"
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(
        user_id=uid, ok=(uid == "ua"), new_rows=1 if uid == "ua" else 0, error=None if uid == "ua" else "boom"))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 207 and resp.json()["status"] == "partial"
    assert trail[-1]["status"] == "partial"


def test_the_cron_budget_is_bounded(monkeypatch):
    from app.routers import inbox

    monkeypatch.delenv("INBOX_CRON_BUDGET_SECONDS", raising=False)
    assert inbox._cron_budget_seconds() == 270.0
    monkeypatch.setenv("INBOX_CRON_BUDGET_SECONDS", "5000")
    assert inbox._cron_budget_seconds() == 840.0
    monkeypatch.setenv("INBOX_CRON_BUDGET_SECONDS", "nonsense")
    assert inbox._cron_budget_seconds() == 270.0


# --------------------------------------------------------------------------- #
# The ledger and the registry
# --------------------------------------------------------------------------- #

def test_the_ledger_and_the_cron_registry_know_these_routes():
    from app.routers.tests import test_route_tenancy_conformance as ledger
    from app.services.cron_registry import CRON_REGISTRY

    for method, path in A12_PANEL_ROUTES + A12_TABS_ROUTES:
        assert ledger.ROUTE_LEDGER[(method, path)] == (ledger.TENANT_SCOPED, ledger.INTERNAL_ONLY)
    assert ledger.ROUTE_LEDGER[("POST", "/api/inbox/cron/poll")] == (ledger.CRON_SECRET, ledger.INTERNAL_ONLY)
    entry = next(e for e in CRON_REGISTRY if e["id"] == "inbox-poll-5min")
    assert entry["agent_id"] == "a12" and entry["endpoint"] == "POST /api/inbox/cron/poll"
    assert entry["expected"] == {"cron": "*/5 * * * *", "timezone": "Asia/Kolkata"}


def test_next_poll_is_five_minutes_after_the_last(as_user, store):
    as_user(OWNER)
    at = datetime(2026, 9, 18, 3, 0, tzinfo=timezone.utc)
    store.connections[OWNER["id"]] = {**_connected_doc(), "last_poll": {"at": at.isoformat(), "ok": True, "messages_read": 0, "error": None}}
    body = client.get("/api/inbox/status").json()
    assert body["next_poll_at"] == (at + timedelta(minutes=5)).isoformat()


# --------------------------------------------------------------------------- #
# Pinned 2026-09-18 (tester pass): the token never leaves on any route, the
# cron envelope and trail carry no mail facts from a REAL fire, one owner's
# writes never touch another's document, and the role is re-derived from the
# live list on every request rather than trusted from the token.
# --------------------------------------------------------------------------- #

import copy  # noqa: E402

from .test_pipeline import _message, grant, mailbox, model, sheet  # noqa: E402,F401 — shared fakes

PLAIN_REFRESH = "1//0gPLAINREFRESHTOKEN-never-returned"


def _sealed_doc(key: str) -> dict:
    from cryptography.fernet import Fernet as _F

    doc = _connected_doc()
    doc["refresh_token_enc"] = _F(key.encode()).encrypt(PLAIN_REFRESH.encode()).decode()
    return doc


def _assert_no_token(text: str, sealed: str) -> None:
    assert "refresh_token" not in text
    assert sealed not in text and PLAIN_REFRESH not in text


def test_no_route_ever_answers_with_the_token_sealed_or_plain(as_user, store, configured, monkeypatch, trail):
    as_user(OWNER)
    doc = _sealed_doc(settings.inbox_token_key)
    sealed = doc["refresh_token_enc"]
    store.connections[OWNER["id"]] = copy.deepcopy(doc)

    def fake_connect(user_id, *, code, state, email):
        store.connections[user_id] = copy.deepcopy(doc)
        return store.connections[user_id]
    monkeypatch.setattr(pipeline, "connect", fake_connect)
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: SheetCheck("ok", "Her inbox"))

    bodies = [
        client.get("/api/inbox/status"),
        client.post("/api/inbox/oauth/start"),
        client.post("/api/inbox/oauth/complete", json={"code": "c", "state": "s"}),
        client.put("/api/inbox/sheet", json={"ref": SID}),
        client.post("/api/inbox/sheet/check"),
    ]
    for resp in bodies:
        assert resp.status_code == 200, (resp.request.url, resp.text)
        _assert_no_token(resp.text, sealed)
    # The token is still stored after all of that, so the checks above were
    # made against a document that really held it.
    assert store.connections[OWNER["id"]]["refresh_token_enc"] == sealed
    resp = client.post("/api/inbox/disconnect")
    assert resp.status_code == 200
    _assert_no_token(resp.text, sealed)
    for row in trail:
        _assert_no_token(str(row), sealed)


def test_a_real_fire_through_the_cron_leaves_no_address_subject_or_summary_in_envelope_or_trail(
    monkeypatch, store, trail, mailbox, sheet, model, grant, members_domain
):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    mailbox.messages = {
        "m1": _message("m1", subject="Priya Rathore offer letter", body="Offer for Priya."),
        "m2": _message("m2", subject="GARBLE Kapoor escalation", body="Kapoor is unhappy."),
    }
    mailbox.history_added = ["m1", "m2"]

    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["users"][0]["new_rows"] == 2 and len(sheet.inserted) == 2, "the fire really ran"
    carried = resp.text + " ".join(str(row) for row in trail)
    for secret in ("her@firm.com", "her@legalsoft.com", "gm@rathorelegal.in", "@",
                   "Priya", "Rathore", "Kapoor", "two paralegals", OWNER["id"]):
        assert secret not in carried, f"{secret!r} reached the cron envelope or the trail"
    assert [row["action"] for row in trail] == ["cron_poll"]


def test_the_cron_key_is_the_only_credential_the_poll_accepts(as_user, monkeypatch, trail):
    as_user(OWNER)  # a signed-in owner is not a scheduler
    monkeypatch.delenv("INBOX_CRON_KEY", raising=False)
    assert client.post("/api/inbox/cron/poll").status_code == 503
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    assert client.post("/api/inbox/cron/poll").status_code == 403
    assert client.post("/api/inbox/cron/poll", headers={"x-cron-key": ""}).status_code == 403
    assert client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key "}).status_code == 403
    assert trail == []


def test_one_owners_writes_never_touch_another_owners_document(as_user, store, monkeypatch):
    other = {**OWNER, "id": "user-cccc", "email": "second@legalsoft.com"}
    store.connections[other["id"]] = _connected_doc()
    store.messages[f"{other['id']}__x"] = {"user_id": other["id"], "message_id": "x", "status": "ok"}
    theirs = copy.deepcopy(store.connections[other["id"]])
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: SheetCheck("ok", "Mine"))

    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    assert client.put("/api/inbox/sheet", json={"ref": "1zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"}).status_code == 200
    assert client.post("/api/inbox/sheet/check").status_code == 200
    body = client.post("/api/inbox/disconnect").json()

    assert body["sheet"]["id"] == "1zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
    assert store.connections[other["id"]] == theirs
    assert f"{other['id']}__x" in store.messages
    as_user(other)
    assert client.get("/api/inbox/status").json()["sheet"]["id"] == SID


# --------------------------------------------------------------------------- #
# Pinned 2026-09-18 (review fixes): the caller's verified address reaches the
# checks, disconnect reports the revoke, de-listed users are disconnected by
# the cron, and odd input is a refusal rather than a 500.
# --------------------------------------------------------------------------- #

def test_sheet_routes_check_ownership_against_the_callers_signed_in_address(as_user, store, monkeypatch):
    as_user(OWNER)
    seen: list[str] = []
    monkeypatch.setattr(sheet_writer, "check",
                        lambda sid, *, caller_email, reorder=False, hold=None, ordering_known="":
                        seen.append(caller_email) or SheetCheck("not_yours", ""))
    body = client.put("/api/inbox/sheet", json={"ref": SID}).json()
    assert body["sheet"]["check"] == "not_yours" and body["sheet"]["title"] is None
    assert client.post("/api/inbox/sheet/check").json()["sheet"]["check"] == "not_yours"
    assert seen == [OWNER["email"], OWNER["email"]]


def test_an_mr_sheet_is_answered_mr_source(as_user, store, monkeypatch):
    from marketing_research_agent import sources_registry

    as_user(OWNER)
    monkeypatch.setattr(sources_registry, "find_source", lambda sid: {"id": sid})
    monkeypatch.setattr(sheet_writer, "check", lambda sid, **kw: pytest.fail("Google must not be asked"))
    body = client.put("/api/inbox/sheet", json={"ref": SID}).json()
    assert body["sheet"]["check"] == "mr_source"


def test_oauth_routes_carry_the_callers_address(as_user, configured, store, monkeypatch):
    as_user(OWNER)
    url = client.post("/api/inbox/oauth/start").json()["url"]
    assert "login_hint=her%40legalsoft.com" in url
    got: dict = {}

    def fake_connect(user_id, *, code, state, email):
        got["email"] = email
        store.connections[user_id] = _connected_doc()
        return store.connections[user_id]
    monkeypatch.setattr(pipeline, "connect", fake_connect)
    assert client.post("/api/inbox/oauth/complete", json={"code": "c", "state": "s"}).status_code == 200
    assert got == {"email": OWNER["email"]}


def test_a_mailbox_mismatch_is_a_502_sentence(as_user, configured, store, monkeypatch):
    from inbox_triage_agent.gmail_oauth import ExchangeFailed

    as_user(OWNER)
    monkeypatch.setattr(pipeline, "connect", lambda user_id, **kw: (_ for _ in ()).throw(
        ExchangeFailed("That Google account is not the one you are signed in with.")))
    resp = client.post("/api/inbox/oauth/complete", json={"code": "c", "state": "s"})
    assert resp.status_code == 502 and "signed in with" in resp.json()["detail"]
    assert store.connections == {}


def test_disconnect_says_true_when_google_confirmed_the_revoke(as_user, store, trail, monkeypatch):
    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    monkeypatch.setattr(gmail_oauth, "open_", lambda sealed: "plain")
    monkeypatch.setattr(gmail_oauth, "revoke", lambda token: token == "plain")
    body = client.post("/api/inbox/disconnect").json()
    assert body["google_revoked"] is True and body["gmail"]["connected"] is False
    assert "Google permission revoked" in trail[0]["task"]


def test_the_cron_polls_members_with_their_current_address_and_disconnects_everyone_else(
    monkeypatch, store, trail, members_domain
):
    """Deleted, no longer admitted at sign-in, and GEO-only are all "lost
    access": revoked, cleared, never polled. A member is polled with the
    address on their user record TODAY, not whatever was there at connect."""
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    monkeypatch.setattr(settings, "allowed_emails", "contractor@aivirtual.com")
    monkeypatch.setattr(settings, "geo_only_emails", "contractor@aivirtual.com")
    # Same as ``real_auth``: the shipped ADMIN_EMAILS default is "@aivirtual.com"
    # and admins are never GEO-only, so the scope only bites with it blanked.
    monkeypatch.setattr(settings, "admin_emails", "")
    _member(store, OWNER)
    store.users[OWNER["email"]]["email"] = "her.new@legalsoft.com"   # renamed since connecting
    store.connections["user-deleted"] = _connected_doc()              # no user record at all
    _member(store, {"id": "user-left", "email": "left@elsewhere.com"})  # domain no longer admitted
    _member(store, {"id": "user-geo", "email": "contractor@aivirtual.com"})  # confined to GEO
    revoked: list[str] = []
    monkeypatch.setattr(gmail_oauth, "open_", lambda sealed: "plain-" + sealed)
    monkeypatch.setattr(gmail_oauth, "revoke", lambda token: revoked.append(token) or True)
    fired: list[tuple[str, str]] = []
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: fired.append((uid, email)) or FireReport(user_id=uid))

    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})

    body = resp.json()
    assert resp.status_code == 200, resp.text
    assert fired == [(OWNER["id"], "her.new@legalsoft.com")]
    assert body["no_access"] == 3 and body["disconnected"] == 3
    for gone in ("user-deleted", "user-left", "user-geo"):
        assert "refresh_token_enc" not in store.connections[gone]
        assert "gmail" not in store.connections[gone]
    assert store.connections[OWNER["id"]]["refresh_token_enc"] == "sealed"
    assert revoked == ["plain-sealed"] * 3
    for secret in ("user-deleted", "user-left", "user-geo", "@"):
        assert secret not in resp.text
    assert [row["action"] for row in trail] == ["cron_poll"], "a disconnect is not an idle fire"


def test_the_cron_fails_closed_when_it_cannot_read_who_is_connected(monkeypatch, store, trail, members_domain):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    monkeypatch.setattr(firestore_repo, "get_users_by_ids",
                        lambda ids: (_ for _ in ()).throw(RuntimeError("firestore unavailable")))
    monkeypatch.setattr(pipeline, "fire", lambda *a, **k: pytest.fail("must not poll on a guess"))
    monkeypatch.setattr(pipeline, "purge_without_access", lambda *a, **k: pytest.fail("must not disconnect on a guess"))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 503 and "nothing was polled" in resp.json()["detail"]
    assert "firestore" not in resp.text
    assert store.connections[OWNER["id"]]["refresh_token_enc"] == "sealed"


# --------------------------------------------------------------------------- #
# Fairness: many users share one fire's budget
# --------------------------------------------------------------------------- #

def _fair_setup(monkeypatch, store, ids: list[str], *, heavy: set[str], offset: int):
    """Connected members ``ids``; a heavy user's fake fire burns its whole
    budget (a 90-day backfill always has more), a light one returns at once.
    The cron clock is a fake one only these fires advance."""
    from app.routers import inbox

    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    for uid in ids:
        _member(store, {"id": uid, "email": f"{uid}@legalsoft.com"})
    clock = {"t": 10_000.0}
    monkeypatch.setattr(inbox, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(inbox, "_rotation_offset", lambda count, now=None: offset % count)
    budgets: dict[str, float] = {}

    def fake_fire(uid, *, email, budget_seconds):
        budgets[uid] = budget_seconds
        if uid in heavy:
            clock["t"] += budget_seconds
        else:
            clock["t"] += 1.0
        return FireReport(user_id=uid, messages_read=1)
    monkeypatch.setattr(pipeline, "fire", fake_fire)
    return budgets


def test_a_huge_backfill_cannot_take_the_whole_fire_from_the_users_after_it(monkeypatch, store, trail, members_domain):
    ids = ["u1-heavy", "u2", "u3"]
    budgets = _fair_setup(monkeypatch, store, ids, heavy={"u1-heavy"}, offset=0)
    body = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"}).json()
    assert list(budgets) == ids and body["unreached"] == 0, "everyone after the heavy user was reached"
    reserve = pipeline.RESERVE_PLAN_SECONDS
    # 270s less three users' reserves leaves 75s of work, 25s each — under
    # the floor, so each share is the reserves plus the 30s floor: never the
    # whole 240s, and never a share that is all reserve.
    assert budgets["u1-heavy"] == pytest.approx(reserve + inbox.FAIR_WORK_FLOOR_SECONDS)
    assert budgets["u2"] == pytest.approx(reserve + inbox.FAIR_WORK_FLOOR_SECONDS)
    # What the heavy user and the idle one left is the last user's.
    assert budgets["u3"] == pytest.approx(270.0 - budgets["u1-heavy"] - 1.0)
    assert body["status"] == "ok" and body["deferred"] == 0


def test_when_a_fire_cannot_reach_everyone_the_rotation_makes_the_rest_go_first_next(
    monkeypatch, store, trail, members_domain
):
    ids = [f"u{n:02d}" for n in range(10)]
    floor = pipeline.RESERVE_PLAN_SECONDS + inbox.FAIR_WORK_FLOOR_SECONDS
    budgets = _fair_setup(monkeypatch, store, ids, heavy=set(ids), offset=0)
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    body = resp.json()
    first = list(budgets)
    # 95 + 95 + the 80s left: three reached, each with real work time in its
    # share. Before 2026-12-01 five were "reached" with 54-60s shares and the
    # 65s of reserves taken out of them — work time zero, reported ok.
    assert first == ids[:3] and body["unreached"] == 7
    assert all(b <= floor for b in budgets.values()), "the floor share, never the whole fire"
    assert all(b - pipeline.RESERVE_PLAN_SECONDS >= pipeline.MIN_WORK_SECONDS for b in budgets.values())
    # The seven it could not reach are deferred — not ok, on their panels.
    assert body["deferred"] == 7 and resp.status_code == 207 and body["status"] == "partial"
    assert store.connections["u09"]["deferred"]["count"] == 1

    seen = set(first)
    for offset in (3, 6, 9):
        later = _fair_setup(monkeypatch, store, [], heavy=set(ids), offset=offset)
        client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
        assert list(later)[0] == ids[offset], "the rotation leads with the next user"
        seen |= set(later)
    assert seen == set(ids), "four fires reach all ten"


def test_the_rotation_advances_one_user_per_poll_interval():
    from app.routers import inbox

    t = 1_800_000_000.0
    step = pipeline.POLL_INTERVAL_SECONDS
    offsets = [inbox._rotation_offset(7, now=t + k * step) for k in range(7)]
    assert sorted(offsets) == list(range(7)), "every user leads once in seven fires"
    assert all((b - a) % 7 == 1 for a, b in zip(offsets, offsets[1:]))
    assert inbox._rotation_offset(0) == 0


def test_a_non_ascii_cron_key_is_403_not_500(monkeypatch, trail):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "clé-ü".encode("utf-8")})
    assert resp.status_code == 403
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": b"\xe9\xff"})
    assert resp.status_code == 403
    assert trail == []


def test_a_non_ascii_state_is_400_not_500(as_user, configured, store, trail):
    as_user(OWNER)
    state = gmail_oauth.make_state(OWNER["id"])
    head, _, signature = state.rpartition(".")
    resp = client.post("/api/inbox/oauth/complete", json={"code": "c", "state": f"{head}.é{signature[1:]}"})
    assert resp.status_code == 400 and "not valid" in resp.json()["detail"]
    assert trail == [] and store.connections == {}


# --------------------------------------------------------------------------- #
# Pinned 2026-10-19: a connection skipped by its open Sheets breaker does not
# degrade the fire (no 207, no trail row) — the fresh failures that opened it
# did, and a fresh failure still does.
# --------------------------------------------------------------------------- #

OTHER_SID = "1zyxwvutsrqponmlkjihgfedcba9876543210"


def test_a_connection_paused_by_its_breaker_is_skipped_not_207_while_a_fresh_failure_still_is(
    monkeypatch, store, trail, mailbox, sheet, model, grant, members_domain
):
    from inbox_triage_agent.sheet_writer import SheetsUnreachable

    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    _member(store, {"id": "ub", "email": "b@legalsoft.com"})
    now = datetime.now(timezone.utc)
    store.connections["ub"]["sheet_breaker"] = {
        "failures": 3, "open_until": (now + timedelta(minutes=15)).isoformat(),
        "opened_at": (now - timedelta(minutes=5)).isoformat(),
    }
    mailbox.messages = {"m1": _message("m1")}
    mailbox.history_added = ["m1"]

    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok" and body["failed"] == 0 and body["skipped"] == 1 and body["ok"] == 1
    by_user = {u["user"]: u for u in body["users"]}
    paused = by_user[pipeline.user_label("ub")]
    assert paused["skipped"] == "sheet_unreachable" and paused["ok"] is True and paused["error"] is None
    assert by_user[pipeline.user_label(OWNER["id"])]["new_rows"] == 1, "the other connection's fire ran"
    assert "ub" not in resp.text and "@" not in resp.text

    # The same connection with its breaker closed and its sheet unreachable:
    # a fresh failure, and the fire is honestly degraded.
    store.connections["ub"]["sheet_breaker"] = {"failures": 0, "open_until": None, "opened_at": None}
    store.connections["ub"]["sheet"]["id"] = OTHER_SID
    real_id_rows = sheet.id_rows

    def unreachable_for_ub(spreadsheet_id, *, svc=None):
        if spreadsheet_id == OTHER_SID:
            raise SheetsUnreachable("Sheets id column read failed after 3 attempts (timed out)")
        return real_id_rows(spreadsheet_id, svc=svc)
    monkeypatch.setattr(sheet_writer, "id_rows", unreachable_for_ub)

    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 207 and resp.json()["status"] == "partial"
    assert resp.json()["failed"] == 1 and store.connections["ub"]["sheet_breaker"]["failures"] == 1


def test_a_fire_where_the_only_connection_is_paused_records_no_trail_row(
    monkeypatch, store, trail, members_domain
):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(
        user_id=uid, skipped=pipeline.SKIPPED_SHEET_UNREACHABLE))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 200 and resp.json()["skipped"] == 1 and resp.json()["failed"] == 0
    assert trail == []


# --------------------------------------------------------------------------- #
# Pinned 2026-12-01: the model outage answered 207, never 5xx, for six days —
# the trickle path wrote blank rows and called them ok, and the first users in
# the rotation got a share smaller than the reserves, did nothing and called
# it ok too. A refusal of the account now opens one breaker for every user and
# the cron answers 503 (the PAGE policy's >=500); a user with no usable time
# is deferred, which is not ok; nothing worked + something failed is 5xx.
# --------------------------------------------------------------------------- #

from inbox_triage_agent import summarise  # noqa: E402

from .test_pipeline import ScriptedLLM, _provider_error  # noqa: E402

UB = {"id": "ub", "email": "b@legalsoft.com"}


def test_one_refusal_opens_the_breaker_for_every_user_and_the_cron_answers_503(
    monkeypatch, store, trail, mailbox, sheet, grant, members_domain, as_user
):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, OWNER)
    _member(store, UB)
    monkeypatch.setattr(inbox, "_rotation_offset", lambda count, now=None: 0)  # "ub" first
    llm = ScriptedLLM()
    llm.error = _provider_error(402)
    monkeypatch.setattr(summarise, "build_llm", lambda: llm)
    mailbox.messages = {"m1": _message("m1")}
    mailbox.history_added = ["m1"]

    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["status"] == "model_unavailable" and body["failed"] == 1 and body["skipped"] == 1
    assert body["ok"] == 0 and body["deferred"] == 0
    by_user = {u["user"]: u for u in body["users"]}
    refused, after = by_user[pipeline.user_label("ub")], by_user[pipeline.user_label(OWNER["id"])]
    assert refused["model_refused"] is True and refused["ok"] is False
    assert after["skipped"] == pipeline.SKIPPED_MODEL_BREAKER, "the user after it is not fired"
    assert llm.invocations == 1 and mailbox.fetched == ["m1"], "one call, on the first message"
    assert body["model_breaker"]["open"] is True and body["model_breaker"]["status"] == 402
    assert store.messages == {} and sheet.inserted == []
    for uid in ("ub", OWNER["id"]):
        assert store.connections[uid]["checkpoint"]["history_id"] == "800"
    assert trail[-1]["status"] == "model_unavailable", "the fire that opened it is recorded"
    assert "ub" not in resp.text and "@" not in resp.text

    # Every user's panel shows it.
    as_user(OWNER)
    shown = client.get("/api/inbox/status").json()["model_breaker"]
    assert shown["open"] is True and "out of credits" in shown["reason"]

    # The next fire: still 503, nothing asked of the model, Gmail or a lease,
    # and no trail row — the 503 is what pages, a row per fire is noise.
    rows, leases = len(trail), list(store.lease_attempts)
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 503 and resp.json()["skipped"] == 2
    assert llm.invocations == 1 and mailbox.fetched == ["m1"] and store.lease_attempts == leases
    assert len(trail) == rows

    # The cool-off ends and the account is topped up: one probe, closed,
    # and the same fire polls everyone.
    store.model_breaker["open_until"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    llm.error = None
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok" and store.model_breaker["open"] is False
    assert len(store.probe_claims) == 1
    assert all(store.connections[uid]["last_poll"]["ok"] for uid in ("ub", OWNER["id"]))


def test_every_user_deferred_for_want_of_budget_is_503_never_a_success(
    monkeypatch, store, trail, members_domain
):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    monkeypatch.setenv("INBOX_CRON_BUDGET_SECONDS", "10")  # under pipeline.MIN_FIRE_SECONDS
    _member(store, OWNER)
    _member(store, UB)
    fired: list[str] = []
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: fired.append(uid))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["status"] == "deferred" and body["deferred"] == 2 and body["ok"] == 0
    assert body["unreached"] == 2 and fired == []
    assert all(u["ok"] is False and u["deferred"] and u["error"] is None for u in body["users"])
    assert store.connections[OWNER["id"]]["deferred"]["count"] == 1, "on her panel"
    assert trail[-1]["status"] == "deferred"


def test_a_user_whose_share_cannot_cover_its_reserves_is_deferred_and_degrades_the_fire(
    monkeypatch, store, trail, members_domain
):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, {"id": "ua", "email": "a@legalsoft.com"})
    _member(store, UB)

    def fire(uid, *, email, budget_seconds):
        if uid == "ub":
            return FireReport(user_id=uid, ok=False, deferred="This poll was postponed: …")
        return FireReport(user_id=uid, new_rows=1, messages_read=1)
    monkeypatch.setattr(pipeline, "fire", fire)
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 207 and resp.json()["status"] == "partial"
    assert resp.json()["deferred"] == 1 and resp.json()["failed"] == 0 and resp.json()["ok"] == 1

    del store.connections["ua"]
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 503 and resp.json()["status"] == "deferred", "deferred alone is not ok"


def test_nothing_worked_and_something_failed_is_5xx_even_beside_a_paused_connection(
    monkeypatch, store, trail, members_domain
):
    """A connection skipped by its Sheets breaker is neither a failure nor
    work: beside it, one failure and nothing else is a total failure."""
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    _member(store, {"id": "ua", "email": "a@legalsoft.com"})
    _member(store, UB)

    def fire(uid, *, email, budget_seconds):
        if uid == "ua":
            return FireReport(user_id=uid, skipped=pipeline.SKIPPED_SHEET_UNREACHABLE)
        return FireReport(user_id=uid, ok=False, error="Gmail profile was refused: HTTP 403")
    monkeypatch.setattr(pipeline, "fire", fire)
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 502 and resp.json()["status"] == "failed"


def test_nobody_connected_reads_no_breaker_and_probes_nothing(monkeypatch, store, trail, members_domain):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    store.model_breaker = {"open": True, "open_until": "2000-01-01T00:00:00+00:00", "since": "x",
                           "reason": "r", "status": 402}
    monkeypatch.setattr(summarise, "build_llm", lambda: pytest.fail("no probe without users"))
    resp = client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})
    assert resp.status_code == 200 and store.probe_claims == [] and trail == []



# --------------------------------------------------------------------------- #
# Pinned 2026-12-01: the tester's integration walk, ported. The REAL cron,
# pipeline, ``build_llm`` -> ``get_llm`` -> ``ChatOpenAI`` -> openai SDK, with
# OpenRouter faked at the transport (``httpx2.HTTPTransport.handle_request``,
# under the SDK's own retry and error mapping). Gmail and Sheets are per-user
# fakes; the store is test_pipeline's FakeStore. Walk: outage (402) -> the
# breaker opens -> fires skipped -> the probe re-arms -> top-up -> the probe
# closes (a concurrent gate during it neither probes nor closes) -> the
# backlog drains, every message exactly once, checkpoints held then advanced.
# --------------------------------------------------------------------------- #

import json as _json  # noqa: E402
import logging as _logging  # noqa: E402

import httpx2  # noqa: E402

from inbox_triage_agent import gmail_client  # noqa: E402

from .test_pipeline import ID, NOW, FakeMailbox, FakeSheet, _reply  # noqa: E402

WALK_KEY = "sk-or-integration-fake-0001"
WALK_CRON = {"x-cron-key": "test-only-key"}
WALK_USERS = {"ua": "a@legalsoft.com", "ub": "b@legalsoft.com"}
PROBE_SUBJECT = "Routine reachability check"


class HistoryMailbox(FakeMailbox):
    """Gmail history that honours the checkpoint: only ids added AFTER the
    history id asked for come back, so a checkpoint wrongly advanced during
    the outage would lose mail — which is what the walk must catch."""

    def __init__(self):
        super().__init__()
        self.log: list[tuple[int, str]] = []
        self.history_id = "800"

    def arrive(self, *ids: str) -> None:
        for mid in ids:
            self.messages[mid] = _message(mid)
            hid = int(self.history_id) + 1
            self.log.append((hid, mid))
            self.history_id = str(hid)

    def history_since(self, svc, history_id):
        self.events.append("history")
        return [m for h, m in self.log if h > int(history_id)], self.history_id


class FakeOpenRouter:
    """The chat-completions endpoint. ``mode`` decides each answer."""

    def __init__(self):
        self.mode = "402"
        self.calls: list[str] = []  # "probe" | the message's subject
        self.auth_ok: list[bool] = []
        self.max_tokens: list = []
        self.during_probe = None  # run while a probe is in flight
        self.per_subject: dict[str, tuple[int, dict]] = {}

    def __call__(self, transport, request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "openrouter.ai":
            raise AssertionError(f"unexpected network call to {request.url.host}")
        payload = _json.loads(request.content)
        user = payload["messages"][-1]["content"]
        is_probe = f"Subject: {PROBE_SUBJECT}" in user
        self.calls.append("probe" if is_probe else user.split("Subject: ", 1)[-1].split("\n", 1)[0])
        self.auth_ok.append(request.headers.get("authorization") == f"Bearer {WALK_KEY}")
        self.max_tokens.append(payload.get("max_tokens"))
        if is_probe and self.during_probe is not None:
            hook, self.during_probe = self.during_probe, None
            hook()
        for subject, (status, body) in self.per_subject.items():
            if not is_probe and f"Subject: {subject}" in user:
                return httpx2.Response(status, json=body, request=request)
        if self.mode == "402":
            return httpx2.Response(402, request=request, json={"error": {
                "code": 402,
                "message": "Insufficient credits. Add more using https://openrouter.ai/settings/credits",
            }})
        return httpx2.Response(200, request=request, json={
            "id": "gen-1", "object": "chat.completion", "created": 0, "model": payload["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": _reply()}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })


class _WalkClock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


@pytest.fixture()
def world(monkeypatch):
    store = FakeStore()
    for name in STORE_SEAMS:
        monkeypatch.setattr(firestore_repo, name, getattr(store, name))
    monkeypatch.setattr(firestore_repo, "get_app_config", lambda: {})
    monkeypatch.setattr(run_tracking, "record_activity", lambda user, **kw: None)
    monkeypatch.setattr(settings, "allowed_email_domains", "legalsoft.com")
    monkeypatch.setattr(settings, "geo_only_emails", "")
    monkeypatch.setattr(settings, "openrouter_api_key", WALK_KEY, raising=False)
    monkeypatch.delenv("INBOX_OFFLINE", raising=False)
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    monkeypatch.delenv("INBOX_MODEL_BREAKER_COOLOFF_SECONDS", raising=False)

    clock = _WalkClock()
    monkeypatch.setattr(pipeline, "_utcnow", clock)
    monkeypatch.setattr(inbox, "_rotation_offset", lambda count, now=None: (
        int(clock.t.timestamp() // pipeline.POLL_INTERVAL_SECONDS) % count if count else 0))

    boxes = {uid: HistoryMailbox() for uid in WALK_USERS}
    sheets = {f"sheet-{uid}": FakeSheet() for uid in WALK_USERS}
    for uid, email in WALK_USERS.items():
        store.users[email] = {"id": uid, "email": email}
        doc = _connected_doc()
        doc["refresh_token_enc"] = f"sealed-{uid}"
        doc["sheet"]["id"] = f"sheet-{uid}"
        doc["sheet"]["checked_for"] = email
        doc["gmail"]["address"] = email
        store.connections[uid] = doc
        sheets[f"sheet-{uid}"].check_result = SheetCheck("ok", "Her inbox", "", "ours", "already")

    monkeypatch.setattr(gmail_oauth, "open_", lambda sealed: sealed.replace("sealed-", ""))
    monkeypatch.setattr(gmail_oauth, "credentials", lambda plain, access_token=None: plain)
    monkeypatch.setattr(gmail_oauth, "refresh", lambda creds: None)
    monkeypatch.setattr(gmail_client, "service", lambda creds: creds)  # the service is the user id
    for name in ("profile", "history_since", "list_inbox", "list_inbox_pairs",
                 "list_mail_pairs", "list_sent_pairs", "stamp", "fetch"):
        monkeypatch.setattr(gmail_client, name,
                            lambda svc, *a, _n=name, **k: getattr(boxes[svc], _n)(svc, *a, **k))
    monkeypatch.setattr(sheet_writer, "service", lambda: "sheets-service")
    monkeypatch.setattr(sheet_writer, "service_account_email", lambda: "hub@x.iam.gserviceaccount.com")
    for name in ("check", "id_rows", "blank_action_ids", "write_rows", "read_inbox", "write_worktree"):
        monkeypatch.setattr(sheet_writer, name,
                            lambda sid, *a, _n=name, **k: getattr(sheets[sid], _n)(sid, *a, **k))
    from marketing_research_agent import sources_registry

    monkeypatch.setattr(sources_registry, "find_source", lambda sid: None)

    router = FakeOpenRouter()
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request",
                        lambda transport, request: router(transport, request))
    return store, boxes, sheets, router, clock


def _walk_ids(sheet: FakeSheet) -> list[str]:
    return [row[ID] for row in sheet.inserted]


def _walk_cron():
    resp = client.post("/api/inbox/cron/poll", headers=WALK_CRON)
    return resp.status_code, resp.json()


def test_outage_breaker_probe_recovery_and_the_backlog_drains_exactly_once(world, caplog):
    store, boxes, sheets, router, clock = world
    boxes["ua"].arrive("a1", "a2")
    boxes["ub"].arrive("b1")
    caplog.set_level(_logging.INFO)

    # 1. Outage: the first fired user is refused on its FIRST message; nothing lands.
    status, body = _walk_cron()
    assert status == 503 and body["status"] == "model_unavailable", body
    assert router.calls == ["Paralegal search"] and all(router.auth_ok), "one call, no SDK retry"
    assert router.max_tokens == [1000], "an explicit max_tokens on the wire"
    assert body["failed"] == 1 and body["skipped"] == 1 and body["ok"] == 0
    assert store.messages == {} and all(s.inserted == [] for s in sheets.values())
    assert {u: store.connections[u]["checkpoint"]["history_id"] for u in WALK_USERS} == {"ua": "800", "ub": "800"}
    assert store.model_breaker["open"] is True and store.model_breaker["status"] == 402
    since = store.model_breaker["since"]
    for u in WALK_USERS:
        err = (store.connections[u].get("last_poll") or {}).get("error") or ""
        assert "openrouter.ai/settings" not in err, "no provider URL on the panel"
    assert "openrouter.ai/settings" not in caplog.text and WALK_KEY not in caplog.text

    # 2. Cooling off: mail keeps arriving; no model call, no lease, still 503.
    leases = list(store.lease_attempts)
    for minutes, new in ((5, "a3"), (10, None)):
        clock.t = NOW + timedelta(minutes=minutes)
        if new:
            boxes["ua"].arrive(new)
        status, body = _walk_cron()
        assert status == 503 and body["skipped"] == 2, body
    assert len(router.calls) == 1 and store.lease_attempts == leases

    # 3. Cool-off over, account still dead: exactly one probe, re-armed, episode kept.
    clock.t = NOW + timedelta(minutes=15)
    status, body = _walk_cron()
    assert status == 503 and router.calls[1:] == ["probe"], router.calls
    assert store.model_breaker["since"] == since
    assert store.model_breaker["open_until"] == (clock.t + timedelta(seconds=900)).isoformat()
    for minutes in (20, 25):
        clock.t = NOW + timedelta(minutes=minutes)
        assert _walk_cron()[0] == 503
    assert router.calls.count("probe") == 1

    # 4. Topped up. While the probe is in flight a SECOND cron fire reads the
    #    gate: it must neither probe nor close (the claim is already taken).
    router.mode = "ok"
    clock.t = NOW + timedelta(minutes=30)
    concurrent: list = []
    router.during_probe = lambda: concurrent.append(pipeline.model_gate(clock.t))
    status, body = _walk_cron()
    assert concurrent and concurrent[0].open is True and concurrent[0].probed is False
    assert router.calls.count("probe") == 2, "one probe per cool-off, even with two fires"
    assert status == 200 and body["status"] == "ok", body
    assert store.model_breaker["open"] is False

    # 5. The backlog drained in that same fire: every message exactly once.
    assert sorted(_walk_ids(sheets["sheet-ua"])) == ["a1", "a2", "a3"]
    assert _walk_ids(sheets["sheet-ub"]) == ["b1"]
    assert store.connections["ua"]["checkpoint"]["history_id"] == boxes["ua"].history_id
    assert store.connections["ub"]["checkpoint"]["history_id"] == boxes["ub"].history_id
    for key, doc in store.messages.items():
        assert doc["attempts"] == 1 and doc.get("retry_due") is not True, (key, doc)

    # 6. Next fires: nothing new -> no call, no duplicate; new mail -> once.
    calls = len(router.calls)
    clock.t = NOW + timedelta(minutes=35)
    status, body = _walk_cron()
    assert status == 200 and len(router.calls) == calls
    clock.t = NOW + timedelta(minutes=40)
    boxes["ua"].arrive("a4")
    assert _walk_cron()[0] == 200
    assert sorted(_walk_ids(sheets["sheet-ua"])) == ["a1", "a2", "a3", "a4"]
    assert _walk_ids(sheets["sheet-ub"]) == ["b1"]
    alerts = [r for r in caplog.records
              if r.getMessage() == "provider_error provider=openrouter status=402 agent=a12 surface=llm"]
    assert len(alerts) == 2, "the first refusal and the failed probe, once each, nothing per user"


def test_a_moderation_403_through_the_real_sdk_is_one_row_not_an_outage(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["FLAGGED"] = (403, {"error": {
        "code": 403, "message": "Your chosen model requires moderation and your input was flagged",
        "metadata": {"reasons": ["harassment"], "flagged_input": "...", "provider_name": "x"}}})
    boxes["ua"].messages["f1"] = _message("f1", subject="FLAGGED")
    boxes["ua"].log.append((801, "f1"))
    boxes["ua"].arrive("a1")
    status, body = _walk_cron()
    assert status == 200, body
    assert store.model_breaker is None, "one flagged email must not pause every inbox"
    assert sorted(_walk_ids(sheets["sheet-ua"])) == ["a1", "f1"]
    assert store.messages["ua__f1"]["status"] == "needs_review"


def test_an_account_403_through_the_real_sdk_opens_the_breaker(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["Paralegal"] = (403, {"error": {"code": 403, "message": "Key limit exceeded (total limit)"}})
    boxes["ua"].arrive("a1")
    status, body = _walk_cron()
    assert status == 503 and store.model_breaker["status"] == 403
    assert store.messages == {} and _walk_ids(sheets["sheet-ua"]) == []


def test_a_repeating_400_through_the_real_sdk_exhausts_instead_of_being_asked_forever(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = (400, {"error": {"code": 400, "message": "Provider returned error: invalid_prompt"}})
    boxes["ua"].messages["p1"] = _message("p1", subject="POISON")
    boxes["ua"].log.append((801, "p1"))
    boxes["ua"].history_id = "801"
    _walk_cron()
    for k in range(1, 8):
        clock.t = NOW + timedelta(minutes=5 * k)
        _walk_cron()
    doc = store.messages["ua__p1"]
    assert (doc["attempts"], doc["retry_due"]) == (4, False), doc
    assert router.calls.count("POISON") == 4, "asked once and three later tries, then never again"
    assert store.model_breaker is None


def test_three_rows_a_policy_keeps_rejecting_never_keep_new_mail_off_the_sheet(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = (400, {"error": {"code": 400, "message": "Provider returned error: invalid_prompt"}})
    for i in (1, 2, 3):
        boxes["ua"].messages[f"p{i}"] = _message(f"p{i}", subject="POISON")
    sheets["sheet-ua"].rows = {"p1": 2, "p2": 3, "p3": 4}
    for i in (1, 2, 3):
        store.messages[f"ua__p{i}"] = {"user_id": "ua", "message_id": f"p{i}", "status": "needs_review",
                                       "attempts": 0, "retry_due": True, "sheet_row": i + 1}
    boxes["ua"].arrive("a1")
    status, body = _walk_cron()
    assert status == 200, body
    assert "a1" in _walk_ids(sheets["sheet-ua"]), store.connections["ua"]["last_poll"]


def test_a_refusal_in_the_backfill_after_new_mail_was_summarised_writes_nothing_then_drains_once(world):
    """Mid-batch: new mail a1 is summarised, then the backfill's first message
    is refused. Nothing may land (no half-written sheet), the checkpoint holds,
    and after recovery a1 and the backfill land once."""
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["DEAD"] = (402, {"error": {"code": 402, "message": "Insufficient credits"}})
    boxes["ua"].arrive("a1")
    boxes["ua"].messages["bf1"] = _message("bf1", subject="DEAD")
    boxes["ua"].listing = ["bf1"]
    status, body = _walk_cron()
    assert status == 503, body
    assert router.calls[:2] == ["Paralegal search", "DEAD"], router.calls
    assert _walk_ids(sheets["sheet-ua"]) == [] and store.messages == {}
    assert store.connections["ua"]["checkpoint"]["history_id"] == "800"
    assert (store.connections["ua"].get("backfill") or {}).get("cursor") in (None, "")

    router.per_subject.clear()
    clock.t = NOW + timedelta(minutes=15)
    status, body = _walk_cron()
    assert status == 200, body
    assert sorted(_walk_ids(sheets["sheet-ua"])) == ["a1", "bf1"]
    clock.t = NOW + timedelta(minutes=20)
    _walk_cron()
    assert sorted(_walk_ids(sheets["sheet-ua"])) == ["a1", "bf1"], "no duplicate on the next fire"


def test_a_gate_that_loses_the_probe_claim_never_probes(world, monkeypatch):
    """Two cron fires both read ``probe_due``; the store's transaction lets one
    claim. The LOSER must not call the model — pinned because ignoring the
    claim's answer survived the suite (only the store rule was pinned)."""
    store, boxes, sheets, router, clock = world
    store.open_inbox_model_breaker(now=NOW, until=NOW + timedelta(seconds=900), reason="r", status=402)
    clock.t = NOW + timedelta(seconds=901)
    assert firestore_repo.inbox_model_breaker_state(store.model_breaker, clock.t) == "probe_due"
    real_claim = store.claim_inbox_model_probe

    def lose_the_race(*, now, until):
        real_claim(now=now, until=until)  # the other fire's claim lands first ...
        return False  # ... so this one is told it lost
    monkeypatch.setattr(firestore_repo, "claim_inbox_model_probe", lose_the_race)
    router.mode = "ok"
    gate = pipeline.model_gate(clock.t)
    assert gate.open is True and gate.probed is False
    assert router.calls == [], "the loser of the claim made a model call"



# --------------------------------------------------------------------------- #
# Pinned 2026-12-01 (tester, ported): the account dying again right after a
# good probe (402) burns no row; poison emails (a non-moderation 403 every
# time, while the account answers everything else) never loop the breaker —
# one, two in one inbox, one in each of two, or one id shared by two users.
# --------------------------------------------------------------------------- #

POISON_403 = (403, {"error": {"code": 403, "message": "Forbidden for this request"}})


def _poison(box, mid):
    box.messages[mid] = _message(mid, subject="POISON")
    hid = int(box.history_id) + 1
    box.log.append((hid, mid))
    box.history_id = str(hid)


def _walk_fires(store, sheets, clock, cycles, start=0):
    trace = []
    for k in range(start, start + cycles):
        clock.t = NOW + timedelta(minutes=5 * k)
        status, _body = _walk_cron()
        trace.append((5 * k, status, bool((store.model_breaker or {}).get("open")),
                      {s: sorted(_walk_ids(sh)) for s, sh in sheets.items()}))
    return trace


def test_an_account_that_dies_again_right_after_a_good_probe_burns_no_rows(world):
    store, boxes, sheets, router, clock = world
    store.open_inbox_model_breaker(now=NOW, until=NOW + timedelta(seconds=900), reason="r", status=402)
    router.mode = "ok"  # the probe gets an answer ...
    router.per_subject["Paralegal"] = (402, {"error": {"code": 402, "message": "Insufficient credits"}})
    boxes["ua"].arrive("m1", "m2", "m3", "m4", "m5")
    report = []
    for minutes in (15, 20, 25, 30, 35):
        clock.t = NOW + timedelta(minutes=minutes)
        status, _body = _walk_cron()
        docs = {k.split("__")[1]: (d["status"], d["attempts"], d.get("retry_due"))
                for k, d in store.messages.items()}
        report.append((minutes, status, bool((store.model_breaker or {}).get("open")),
                       len(_walk_ids(sheets["sheet-ua"])), docs))
    assert not [r for r in report if r[3] or r[4]], "\n".join(map(str, report))
    assert store.connections["ua"]["checkpoint"]["history_id"] == "800"


def test_a_lone_poison_email_among_healthy_mail_lands_once_and_does_not_stall(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = POISON_403
    boxes["ua"].arrive("h1")
    _poison(boxes["ua"], "p1")
    boxes["ua"].arrive("h2")
    trace = _walk_fires(store, sheets, clock, 12)  # one hour
    assert sorted(_walk_ids(sheets["sheet-ua"])) == ["h1", "h2", "p1"], trace
    assert store.messages["ua__p1"]["status"] == "needs_review", trace
    assert store.connections["ua"]["checkpoint"]["history_id"] == boxes["ua"].history_id, trace
    assert trace[-1][1] == 200 and not trace[-1][2], trace


def test_one_inbox_with_two_poison_emails_does_not_loop_the_breaker_for_everyone(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = POISON_403
    _poison(boxes["ua"], "p1")
    _poison(boxes["ua"], "p2")
    boxes["ua"].arrive("h1")
    boxes["ub"].arrive("b1")
    trace = _walk_fires(store, sheets, clock, 24)  # two hours
    statuses = [t[1] for t in trace]
    assert {"p1", "p2", "h1"} <= set(_walk_ids(sheets["sheet-ua"])), trace
    assert _walk_ids(sheets["sheet-ub"]) == ["b1"] and trace[-1][1] == 200, trace
    assert statuses.count(503) <= 3, f"one pause, not a loop: {statuses}"


def test_two_inboxes_each_holding_a_different_poison_email_do_not_loop(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = POISON_403
    _poison(boxes["ua"], "pa")
    _poison(boxes["ub"], "pb")
    boxes["ua"].arrive("ha")
    boxes["ub"].arrive("hb")
    trace = _walk_fires(store, sheets, clock, 24)
    statuses = [t[1] for t in trace]
    assert "pa" in _walk_ids(sheets["sheet-ua"]) and "pb" in _walk_ids(sheets["sheet-ub"]), trace
    assert trace[-1][1] == 200 and statuses.count(503) <= 3, f"one pause, not a loop: {statuses}"


def test_a_poison_id_in_one_inbox_is_not_poison_in_another_with_the_same_id(world):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = POISON_403
    _poison(boxes["ua"], "x1")  # ua's x1 is poison
    boxes["ub"].arrive("x1")  # ub's x1 (the same Gmail id) is healthy
    trace = _walk_fires(store, sheets, clock, 12)
    assert _walk_ids(sheets["sheet-ub"]) == ["x1"] and store.messages["ub__x1"]["status"] == "ok", trace
    assert _walk_ids(sheets["sheet-ua"]) == ["x1"], trace
    assert store.messages["ua__x1"]["status"] == "needs_review", trace


def test_a_poison_inbox_that_is_deferred_for_a_while_loses_and_doubles_nothing(world, monkeypatch):
    store, boxes, sheets, router, clock = world
    router.mode = "ok"
    router.per_subject["POISON"] = POISON_403
    _poison(boxes["ua"], "p1")
    boxes["ua"].arrive("h1")
    _walk_fires(store, sheets, clock, 4)  # the breaker opens on p1, the probe closes it
    monkeypatch.setenv("INBOX_CRON_BUDGET_SECONDS", "10")  # everyone deferred for two fires
    _walk_fires(store, sheets, clock, 2, start=4)
    monkeypatch.delenv("INBOX_CRON_BUDGET_SECONDS")
    trace = _walk_fires(store, sheets, clock, 8, start=6)
    ids = _walk_ids(sheets["sheet-ua"])
    assert sorted(ids) == ["h1", "p1"] and len(ids) == len(set(ids)), trace


# --------------------------------------------------------------------------- #
# The cron says, once an hour, when a connection has sat revoked for a day
# --------------------------------------------------------------------------- #

def _revoked_doc(hours: float) -> dict:
    """What ``pipeline._mark_revoked`` leaves: no token, the address kept."""
    doc = _connected_doc()
    doc.pop("refresh_token_enc")
    doc["gmail"].update(connected=False, revoked_at=(
        datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat())
    return doc


def _poll(monkeypatch):
    monkeypatch.setenv("INBOX_CRON_KEY", "test-only-key")
    monkeypatch.setattr(pipeline, "fire", lambda uid, *, email, budget_seconds: FireReport(user_id=uid))
    return client.post("/api/inbox/cron/poll", headers={"x-cron-key": "test-only-key"})


def test_the_first_poll_of_the_hour_names_connections_revoked_for_over_a_day_by_label_only(
    monkeypatch, store, trail, members_domain, caplog,
):
    from inbox_triage_agent import user_label

    _member(store, OWNER)
    store.connections["user-week"] = _revoked_doc(8 * 24 + 0.5)
    store.connections["user-day"] = _revoked_doc(30.5)
    store.connections["user-fresh"] = _revoked_doc(3)
    monkeypatch.setattr(inbox, "_revoked_report_due", lambda now=None: True)
    with caplog.at_level("WARNING", logger="agentos.inbox"):
        resp = _poll(monkeypatch)
        again = _poll(monkeypatch)

    assert resp.status_code == again.status_code == 200 and resp.json()["ok"] == 1,         "a revoked connection is not a failed poll: the line is what the alert reads"
    lines = [r.getMessage() for r in caplog.records if "revoked connections" in r.getMessage()]
    assert lines == [
        f"a12 revoked connections: n=2 oldest_hours=192 users={user_label('user-week')},{user_label('user-day')}"
    ], "once an hour, however many polls land in it"
    assert all(r.levelname == "WARNING" for r in caplog.records if "revoked connections" in r.getMessage())
    assert "@" not in lines[0] and "user-week" not in lines[0], "labels only"
    assert store.events.count("revoked") == 1, "one bounded query, not one a poll"
    assert trail == [], "and an idle fire is still silent on the trail"


def test_no_line_when_nothing_has_been_revoked_that_long_and_no_query_outside_the_hourly_slot(
    monkeypatch, store, trail, members_domain, caplog,
):
    _member(store, OWNER)
    store.connections["user-fresh"] = _revoked_doc(3)
    with caplog.at_level("WARNING", logger="agentos.inbox"):
        assert _poll(monkeypatch).status_code == 200
        assert "revoked" not in store.events, "not due: the query is not made"
        monkeypatch.setattr(inbox, "_revoked_report_due", lambda now=None: True)
        assert _poll(monkeypatch).status_code == 200
    assert store.events.count("revoked") == 1
    assert not [r for r in caplog.records if "revoked connections" in r.getMessage()]


def test_a_revoked_report_that_cannot_be_made_never_fails_the_poll(monkeypatch, store, trail, members_domain, caplog):
    _member(store, OWNER)
    monkeypatch.setattr(inbox, "_revoked_report_due", lambda now=None: True)

    def down(limit=200):
        raise RuntimeError("firestore unavailable")

    monkeypatch.setattr(firestore_repo, "list_revoked_inbox_connections", down)
    with caplog.at_level("ERROR", logger="agentos.inbox"):
        resp = _poll(monkeypatch)
    assert resp.status_code == 200 and resp.json()["ok"] == 1
    assert [r for r in caplog.records if r.exc_info], "said, with its trace"


def test_the_revoked_report_is_due_on_the_first_poll_slot_of_each_hour(monkeypatch):
    monkeypatch.undo()  # the real rule, not this module's default-off
    hour = 1_800_000_000 - 1_800_000_000 % 3600
    assert inbox._revoked_report_due(hour) and inbox._revoked_report_due(hour + 299)
    assert not any(inbox._revoked_report_due(hour + 300 * slot) for slot in range(1, 12))
    assert inbox._revoked_report_due(hour + 3600)


# --------------------------------------------------------------------------- #
# Slice S5: the "Work tabs" card (s5-api-contract.md). INBOX_PROFILE gates it;
# every route acts on the caller's own document and no other; nothing is made
# in the sheet; the server repeats every name rule with the spec's own words.
# --------------------------------------------------------------------------- #

import logging  # noqa: E402

from inbox_triage_agent import profile as profiler  # noqa: E402

TAB_NOW = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)
CONTRACT_RESERVED = ["Inbox", "Upcoming", "Worktree", "Dashboard", "Act within 3 days", "Long-term"]
STALE = {"code": "stale", "message": "This list was changed somewhere else since you opened it, so nothing was saved."}


def _kinds(*names: str) -> list[dict]:
    """A ready proposal's items, as the Profiler stores them."""
    return [{"key": profiler._tab_key(name), "name": name, "about": f"About {name.lower()}", "conversations": 9,
             "sample_subjects": [f"{name} subject {n}" for n in range(3)], "evidence": "signal", "signals": []}
            for name in names]


def _tabs_request(method: str, path: str, **kwargs):
    """Each tabs route with the smallest body it takes."""
    if method == "PUT":
        kwargs.setdefault("json", {"version": 0, "items": []})
    if method == "GET":
        kwargs.setdefault("params", {"key": "0123456789"})
    return client.request(method, path, **kwargs)


@pytest.fixture()
def tabs_on(monkeypatch, store, as_user):
    """INBOX_PROFILE on, the owner signed in, her 90-day read done and a ready
    proposal stored; no route may touch the sheet."""
    monkeypatch.setenv("INBOX_PROFILE", "on")
    monkeypatch.setattr(pipeline, "_utcnow", lambda: TAB_NOW)
    for name in ("check", "write_rows", "write_worktree", "write_plan", "write_views", "read_inbox",
                 "views_standing", "service"):
        monkeypatch.setattr(sheet_writer, name, lambda *a, _n=name, **k: pytest.fail(f"sheet_writer.{_n} from a tabs route"))
    as_user(OWNER)
    doc = _connected_doc()
    doc["backfill"]["state"] = "done"
    doc["profile"] = {"state": "ready", "v": profiler.PROFILE_VERSION, "at": TAB_NOW.isoformat(), "items": _kinds("Interview scheduling", "Client billing")}
    store.connections[OWNER["id"]] = doc
    return store


def test_put_tabs_saves_her_list_answers_the_tabs_block_and_records_one_change_with_counts_only(tabs_on, trail):
    key = tabs_on.connections[OWNER["id"]]["profile"]["items"][0]["key"]
    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [
        {"key": key, "name": "Interviews", "about": None},
        {"key": None, "name": "Board prep", "about": "Papers for the board"},
    ]})
    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == {"tabs"}
    tabs = resp.json()["tabs"]
    assert [(i["name"], i["source"], i["key"], i["state"], i["gid"]) for i in tabs["items"]] == [
        ("Interviews", "suggested", key, "being_made", None), ("Board prep", "own", None, "being_made", None)]
    assert (tabs["answered_at"], tabs["dismissed_at"], tabs["version"], tabs["max_tabs"], tabs["reserved"]) == (
        TAB_NOW.isoformat(), None, 1, 7, CONTRACT_RESERVED)
    assert [row["action"] for row in trail] == ["work_tabs_saved"] and trail[0]["usage_action"] is None
    assert "Interviews" not in trail[0]["task"] and "Board" not in trail[0]["task"], "counts only: names stay hers"

    status = client.get("/api/inbox/status").json()
    assert set(status) == STATUS_KEYS | {"tabs"} and status["tabs"] == tabs


NAME_RULES = [
    ("", "too_short", "Give this tab a name."),
    (" \n\t ", "too_short", "Give this tab a name."),
    (None, "too_short", "Give this tab a name."),
    ("A", "too_short", "Use at least 2 characters."),
    ("x" * 31, "too_long", "Keep the name to 30 characters. This one has 31."),
    *[(f"Bad{ch}name", "bad_character", "A tab name can't use \\ / ? * [ ] or a colon.") for ch in "\\/?*[]:"],
    *[(f"{ch}Hiring", "leading_symbol", "Start the name with a letter or a number.") for ch in "=+-@'"],
    *[(f"  {name.upper()} ", "reserved", f"“{name.upper()}” is one of the agent's own tabs. Choose another name.")
      for name in CONTRACT_RESERVED],
]


@pytest.mark.parametrize("name,code,message", NAME_RULES)
def test_every_name_rule_is_the_servers_too_with_the_specs_own_words(tabs_on, trail, name, code, message):
    before = copy.deepcopy(tabs_on.connections[OWNER["id"]])
    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [{"key": None, "name": "Fine name"},
                                                                       {"key": None, "name": name}]})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"errors": [{"index": 1, "field": "name", "code": code, "message": message}]}
    assert tabs_on.connections[OWNER["id"]] == before and trail == [], "nothing saved, nothing recorded"


def test_duplicates_titles_in_her_sheet_long_descriptions_and_an_eighth_tab_are_refused_together(tabs_on, trail):
    tabs_on.connections[OWNER["id"]]["sheet"]["tab_titles"] = [{"title": "Clients", "id": 42}]
    items = [{"name": "Hiring"}, {"name": " hiring  "}, {"name": "CLIENTS"},
             {"name": "Board prep", "about": "x" * 1001}] + [{"name": f"Kind {n}"} for n in range(5)]
    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": items})
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"] == [
        {"index": 1, "field": "name", "code": "duplicate",
         "message": "Two tabs can't share a name. “hiring” is already in this list."},
        {"index": 2, "field": "name", "code": "used_in_sheet",
         "message": "Your sheet already has a tab named “CLIENTS”. Choose another name, or rename that tab in your sheet."},
        {"index": 3, "field": "about", "code": "too_long",
         "message": "Keep the description to 1,000 characters. This one has 1,001."},
        {"index": 7, "field": "items", "code": "too_many",
         "message": "7 work tabs is the most the agent keeps. Untick one to add another."},
    ]
    assert trail == [] and "tabs" not in tabs_on.connections[OWNER["id"]]
    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [{"name": f"Kind {n}"} for n in range(7)]})
    assert resp.status_code == 200 and len(resp.json()["tabs"]["items"]) == 7, "seven is the most, and allowed"


def _long_about() -> str:
    """A description of exactly 1,000 characters, as she might write one."""
    about = ("Vendor contracts and renewals " * 40)[:999] + "."
    assert len(about) == 1000 and "  " not in about and about == about.strip()
    return about


def test_her_description_may_be_1000_characters_counted_after_cleaning_and_never_cut(tabs_on, trail):
    """2026-12-11 (owner, for the CEO): she describes in detail what belongs
    in each tab. 1,000 characters, counted after the existing cleaning (line
    breaks and runs of spaces read as one space, zero-width characters gone)
    and stored and answered whole; 1,001 is the rule's own 422, and so is a
    paste far past it — her sentence, never a schema error."""
    about = _long_about()
    pasted = "\n " + "\n\n".join(about.split(" ")).replace("Vendor", "Ven​dor", 3) + " \t"
    assert len(pasted) > 1000
    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [{"name": "Board prep", "about": pasted}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["tabs"]["items"][0]["about"] == about, "cleaned as before, and every character kept"
    assert tabs_on.connections[OWNER["id"]]["tabs"]["items"][0]["about"] == about
    assert client.get("/api/inbox/status").json()["tabs"]["items"][0]["about"] == about

    before = copy.deepcopy(tabs_on.connections[OWNER["id"]])
    for text, n in ((about + "!", "1,001"), ("y" * 4000, "4,000")):
        resp = client.put("/api/inbox/tabs", json={"version": 1, "items": [{"name": "Board prep", "about": text}]})
        assert resp.status_code == 422, resp.text
        assert resp.json() == {"errors": [{"index": 0, "field": "about", "code": "too_long",
                                           "message": f"Keep the description to 1,000 characters. This one has {n}."}]}
    assert tabs_on.connections[OWNER["id"]] == before and [row["action"] for row in trail] == ["work_tabs_saved"]


_READ_DONE = {"thread_backfill": {"state": "done", "unresolved": 0},
              "sent_backfill": {"state": "done", "unstamped": 0, "walk": pipeline.SENT_WALK_VERSION}}

#: (her stored Profiler record — "ready" is the fixture's own proposal —,
#: her 90-day read, the profile state the panel is told). Together they
#: cover every state the panel can show beside the card.
EVERY_PROFILE_STATE = [
    pytest.param(None, "running", "waiting", id="none-while-reading"),
    pytest.param({"state": "requested"}, "running", "waiting", id="requested-while-reading"),  # the CEO, 12-11
    pytest.param({"state": "requested"}, "done", "requested", id="requested"),
    pytest.param(None, "done", "requested", id="none-read-done"),
    pytest.param("ready", "running", "ready", id="ready-while-reading"),
    pytest.param({"state": "not_enough", "at": TAB_NOW.isoformat(),
                  "seen": {"conversations": 12, "days": 5}}, "done", "not_enough", id="not_enough"),
    pytest.param({"state": "unavailable", "at": TAB_NOW.isoformat(), "reason_code": "model_failed",
                  "reason": "The model could not be reached."}, "running", "unavailable", id="unavailable"),
]


@pytest.mark.parametrize("stored,read,shown", EVERY_PROFILE_STATE)
def test_she_can_add_and_edit_her_own_tabs_in_every_profile_state_even_while_her_mail_is_still_read(
        tabs_on, trail, stored, read, shown):
    """2026-12-11: the CEO reconnected Gmail; her 90-day read runs and the
    Profiler has suggested nothing. Her own tabs are hers to add and edit
    anyway: the card is in the status in every profile state, and a save
    and an edit go through — refused only for the switch, a missing
    connection or a moved list (their own tests). A save never moves the
    Profiler's record, and nothing touches the sheet (the fixture)."""
    doc = tabs_on.connections[OWNER["id"]]
    doc["backfill"]["state"] = read
    if read == "done":
        doc.update(copy.deepcopy(_READ_DONE))
    if stored is None:
        doc.pop("profile")
    elif stored != "ready":
        doc["profile"] = copy.deepcopy(stored)
    profile_before = copy.deepcopy(doc.get("profile"))
    status = client.get("/api/inbox/status").json()
    assert status["profile"]["state"] == shown
    assert (status["tabs"]["items"], status["tabs"]["version"]) == ([], 0), "the card is drawn, with a list to edit"

    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [{"name": "Board prep", "about": _long_about()}]})
    assert resp.status_code == 200, resp.text
    made = resp.json()["tabs"]["items"][0]
    assert (made["name"], made["about"], made["source"], made["state"]) == ("Board prep", _long_about(), "own", "being_made")

    resp = client.put("/api/inbox/tabs", json={"version": 1, "items": [
        {"id": made["id"], "name": "Board papers", "about": "Papers and minutes for the board"}, {"name": "Hiring"}]})
    assert resp.status_code == 200, resp.text
    tabs = resp.json()["tabs"]
    assert [(item["id"] == made["id"], item["name"], item["about"]) for item in tabs["items"]] == [
        (True, "Board papers", "Papers and minutes for the board"), (False, "Hiring", "")]
    assert tabs["version"] == 2
    assert doc.get("profile") == profile_before, "her tabs never move the Profiler's record"
    assert client.get("/api/inbox/status").json()["profile"]["state"] == shown
    assert [row["action"] for row in trail] == ["work_tabs_saved"] * 2


def test_a_moved_list_or_a_key_or_id_that_is_not_hers_is_409_and_nothing_changes_anywhere(tabs_on, trail):
    other = COLLEAGUE["id"]
    tabs_on.connections[other] = {**_connected_doc(), "profile": {"state": "ready", "v": profiler.PROFILE_VERSION, "items": _kinds("Payroll runs")},
                                  "tabs": {"items": [{"id": "t_0000ffff", "name": "Payroll", "source": "own",
                                                      "key": None, "state": "ours"}], "version": 1}}
    mine, theirs = copy.deepcopy(tabs_on.connections[OWNER["id"]]), copy.deepcopy(tabs_on.connections[other])
    their_key = theirs["profile"]["items"][0]["key"]
    for body in ({"version": 3, "items": []},
                 {"version": 0, "items": [{"key": their_key, "name": "Payroll runs"}]},
                 {"version": 0, "items": [{"id": "t_0000ffff", "name": "Payroll"}]}):
        resp = client.put("/api/inbox/tabs", json=body)
        assert resp.status_code == 409, resp.text
        assert resp.json() == STALE
    resp = client.get("/api/inbox/tabs/examples", params={"key": their_key})
    assert resp.status_code == 404 and "Payroll" not in resp.text
    assert tabs_on.connections[OWNER["id"]] == mine and tabs_on.connections[other] == theirs and trail == []


def test_a_put_without_its_version_or_its_items_is_400_with_a_sentence(tabs_on, trail):
    for body in ({"items": []}, {"version": 0}, {"version": 0, "items": [{"name": "A b", "key": "k"}, {"name": "C d", "key": "k"}]}):
        resp = client.put("/api/inbox/tabs", json=body)
        assert resp.status_code == 400, (body, resp.text)
        assert isinstance(resp.json()["detail"], str) and "\n" not in resp.json()["detail"]
    assert "tabs" not in tabs_on.connections[OWNER["id"]] and trail == []


def test_suggest_answers_202_three_times_a_day_then_429_and_records_each_ask(tabs_on, trail, monkeypatch):
    for _ in range(3):
        resp = client.post("/api/inbox/tabs/suggest")
        assert resp.status_code == 202 and resp.json() == {"profile": {"state": "requested"}}
    stored = tabs_on.connections[OWNER["id"]]["profile"]
    assert (stored["state"], stored["asks"]) == ("requested", {"day": "2026-09-18", "count": 3})
    assert client.get("/api/inbox/status").json()["profile"]["suggest_left"] == 0
    resp = client.post("/api/inbox/tabs/suggest")
    assert resp.status_code == 429
    assert resp.json() == {"code": "limit", "message": "Asked 3 times today. You can ask again tomorrow."}
    assert [row["action"] for row in trail] == ["work_tabs_suggest"] * 3, "a refused ask is not recorded"
    monkeypatch.setattr(pipeline, "_utcnow", lambda: TAB_NOW + timedelta(days=1))
    assert client.post("/api/inbox/tabs/suggest").status_code == 202


def test_dismiss_answers_the_tabs_block_saying_when_and_records_it(tabs_on, trail):
    resp = client.post("/api/inbox/tabs/dismiss")
    assert resp.status_code == 200 and set(resp.json()) == {"tabs"}
    assert resp.json()["tabs"]["dismissed_at"] == TAB_NOW.isoformat() and resp.json()["tabs"]["items"] == []
    assert [row["action"] for row in trail] == ["work_tabs_dismissed"]


def test_examples_serve_her_own_subjects_only_uncached_unlogged_and_unrecorded(tabs_on, trail, caplog):
    item = tabs_on.connections[OWNER["id"]]["profile"]["items"][0]
    item["sample_subjects"] = ["Zanzibar interview with Priya Rathore on Friday about the senior paralegal role",
                               "Slot moved", "Third", "Fourth is never sent"]
    with caplog.at_level(logging.DEBUG):
        resp = client.get("/api/inbox/tabs/examples", params={"key": item["key"]})
        missing = client.get("/api/inbox/tabs/examples", params={"key": "0123456789"})
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["key"] == item["key"] and len(body["subjects"]) == 3
    assert all(len(subject) <= 60 for subject in body["subjects"]) and body["subjects"][0].endswith("…")
    assert missing.status_code == 404
    for secret in ("Zanzibar", "Priya", "Rathore", "Slot moved", "Third"):
        assert secret not in caplog.text, f"{secret!r} reached a log"
    assert trail == [], "a read records nothing"


def test_a_name_description_or_key_far_past_any_rule_is_refused_before_it_is_read(tabs_on, trail):
    for item in ({"name": "x" * 2001}, {"name": "Fine name", "about": "y" * 10_001},
                 {"key": "k" * 65, "name": "Fine name"}, {"id": "t" * 65, "name": "Fine name"}):
        resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [item]})
        assert resp.status_code == 422, (item, resp.text)
    assert "tabs" not in tabs_on.connections[OWNER["id"]] and trail == []


def test_a_proposal_from_an_older_profiler_can_be_neither_saved_from_nor_shown(tabs_on, trail):
    stored = tabs_on.connections[OWNER["id"]]["profile"]
    stored["v"] = profiler.PROFILE_VERSION - 1
    key = stored["items"][0]["key"]
    resp = client.put("/api/inbox/tabs", json={"version": 0, "items": [{"key": key, "name": "Interviews"}]})
    assert resp.status_code == 409 and resp.json() == STALE
    assert client.get("/api/inbox/tabs/examples", params={"key": key}).status_code == 404
    assert "tabs" not in tabs_on.connections[OWNER["id"]] and trail == []


def test_examples_hold_a_subject_stored_before_the_display_rules_to_them(tabs_on, trail):
    item = tabs_on.connections[OWNER["id"]]["profile"]["items"][0]
    item["sample_subjects"] = ['=HYPERLINK("http://x.example")', "Reset your password at https://x.example/r",
                               "Interview moved to Friday"]
    resp = client.get("/api/inbox/tabs/examples", params={"key": item["key"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["subjects"] == ["Interview moved to Friday"]


def test_with_inbox_profile_off_every_tabs_route_is_404_and_the_status_carries_no_tabs(tabs_on, trail, monkeypatch):
    monkeypatch.delenv("INBOX_PROFILE")
    before = copy.deepcopy(tabs_on.connections)
    for method, path in A12_TABS_ROUTES:
        resp = _tabs_request(method, path)
        assert resp.status_code == 404, (method, path, resp.text)
        assert resp.json() == {"detail": "Work tabs are not switched on for this account."}, \
            "the feature's own 404, not a missing route"
    status = client.get("/api/inbox/status").json()
    assert set(status) == STATUS_KEYS and status["profile"]["state"] == "off"
    assert tabs_on.connections == before and trail == []


def test_the_tabs_routes_need_her_connection_and_make_no_document(tabs_on, trail):
    tabs_on.connections.clear()
    for method, path in A12_TABS_ROUTES:
        resp = _tabs_request(method, path)
        if method == "GET":
            assert resp.json() == {"detail": "There are no examples for that suggestion."}
        else:
            assert resp.status_code == 400 and "Connect Gmail" in resp.json()["detail"], (method, resp.text)
    assert tabs_on.connections == {} and trail == []


def test_every_tabs_route_reads_and_writes_the_callers_document_and_no_other(tabs_on, monkeypatch):
    other = {**_connected_doc(), "profile": {"state": "ready", "v": profiler.PROFILE_VERSION, "items": _kinds("Payroll runs")},
             "tabs": {"items": [{"id": "t_0000ffff", "name": "Payroll", "source": "own", "key": None, "state": "ours"}],
                      "version": 1}}
    tabs_on.connections[COLLEAGUE["id"]] = copy.deepcopy(other)
    asked: list[str] = []
    for name in ("get_inbox_connection", "change_inbox_connection", "save_inbox_connection"):
        real = getattr(tabs_on, name)
        monkeypatch.setattr(firestore_repo, name,
                            lambda uid, *a, _real=real, **k: asked.append(uid) or _real(uid, *a, **k))
    key = tabs_on.connections[OWNER["id"]]["profile"]["items"][0]["key"]
    assert client.put("/api/inbox/tabs", json={"version": 0, "items": [{"key": key, "name": "Hiring"}]}).status_code == 200
    assert client.post("/api/inbox/tabs/suggest").status_code == 202
    assert client.post("/api/inbox/tabs/dismiss").status_code == 200
    assert client.get("/api/inbox/tabs/examples", params={"key": key}).status_code == 200
    assert set(asked) == {OWNER["id"]}
    assert tabs_on.connections[COLLEAGUE["id"]] == other


@pytest.mark.parametrize("method, path", A12_TABS_ROUTES)
def test_every_tabs_route_is_open_to_any_signed_in_member(real_auth, store, method, path, monkeypatch):
    monkeypatch.setenv("INBOX_PROFILE", "on")
    store.connections["user-plain"] = _connected_doc()
    resp = _tabs_request(method, path, headers=_bearer("user-plain", "plain.member@legalsoft.com"))
    assert resp.status_code != 403, (method, path, resp.text)
    assert resp.status_code in (200, 202, 404), (method, path, resp.status_code, resp.text)


@pytest.mark.parametrize("method, path", A12_TABS_ROUTES)
def test_a_geo_only_account_is_refused_by_the_scope_wall_on_every_tabs_route(real_auth, store, method, path, monkeypatch):
    from app.scopes import SCOPE_REFUSED

    monkeypatch.setenv("INBOX_PROFILE", "on")
    for name in ("get_inbox_connection", "change_inbox_connection"):
        monkeypatch.setattr(firestore_repo, name, lambda *a, **k: pytest.fail("a GEO-only account must not reach the store"))
    resp = _tabs_request(method, path, headers=_bearer("user-geo", "contractor@aivirtual.com"))
    assert resp.status_code == 403 and resp.json()["detail"] == SCOPE_REFUSED


# --------------------------------------------------------------------------- #
# Chat P1 (2026-12-09): the four chat routes and ``status.chat``. INBOX_CHAT
# gates them (403 {code: off}); every answer, refusals and 500s included, is
# ``no-store``; the caller's own record only; the trail notes kinds and
# counts, never words; refusals record nothing.
# --------------------------------------------------------------------------- #

from inbox_triage_agent import chat  # noqa: E402

from .test_pipeline import (  # noqa: E402
    CHAT_Q, FakeChatCore, _chat_row, _worktree_row,
)

CHAT_NOW = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)
A12_CHAT_ROUTES = [
    ("GET", "/api/inbox/chat"),
    ("POST", "/api/inbox/chat/messages"),
    ("POST", "/api/inbox/chat/reports"),
    ("DELETE", "/api/inbox/chat"),
]
REPORT_TEXT = "Upcoming mein done cheezein dikh rahi hain"


def _chat_request(method: str, path: str, *, text: str = CHAT_Q, client_id: str = "cid-0000-aaaa", **kwargs):
    if method == "POST":
        kwargs.setdefault("json", {"text": text, "client_id": client_id})
    return client.request(method, path, **kwargs)


@pytest.fixture()
def chat_on(monkeypatch, store, sheet, as_user):
    """INBOX_CHAT on, the owner signed in and connected, two Inbox rows and
    one Worktree row on her sheet, the model scripted."""
    monkeypatch.setenv("INBOX_CHAT", "on")
    monkeypatch.setattr(pipeline, "_utcnow", lambda: CHAT_NOW)
    core = FakeChatCore()
    monkeypatch.setattr(chat, "answer", core.answer)
    monkeypatch.setattr(firestore_repo, "get_user_by_email", lambda email: {"name": "Her"}, raising=False)
    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    _chat_row(sheet, "18c2aaaa0001", at="2026-09-18 10:05", subject="NDA to sign")
    _chat_row(sheet, "18c2aaaa0002", at="2026-09-16 09:00", subject="Invoice 42")
    sheet.worktree = [_worktree_row("18c2aaaa0001")]
    store.core = core
    return store


def test_chat_status_block_follows_the_switch(as_user, store, monkeypatch):
    as_user(OWNER)
    store.connections[OWNER["id"]] = _connected_doc()
    assert client.get("/api/inbox/status").json()["chat"] == {"state": "off", "cap": 30}
    monkeypatch.setenv("INBOX_CHAT", "on")
    body = client.get("/api/inbox/status").json()
    assert set(body) == STATUS_KEYS and body["chat"] == {"state": "on", "cap": 30}


def test_with_inbox_chat_off_every_chat_route_is_403_off_no_store_and_records_nothing(chat_on, trail, monkeypatch):
    monkeypatch.delenv("INBOX_CHAT")
    for method, path in A12_CHAT_ROUTES:
        resp = _chat_request(method, path)
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json() == {"code": "off", "message": "Chat is not switched on for this account."}
        assert resp.headers["cache-control"] == "no-store"
    assert chat_on.chats == {} and chat_on.asks == {} and trail == []


def test_chat_message_answers_200_no_store_with_the_turn_and_limits_and_one_trail_row_of_counts(chat_on, trail):
    resp = _chat_request("POST", "/api/inbox/chat/messages")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert set(body) == {"turn", "limits", "replayed"} and body["replayed"] is False
    assert body["limits"] == {"used": 1, "cap": 30, "resets_at": "2026-09-18T18:30:00+00:00"}
    answer = body["turn"]["answer"]
    assert set(answer) == {"kind", "text", "citations", "proposals", "ticket", "scope"}
    assert set(answer["citations"][0]) == {"n", "message_id", "url", "link", "title", "from", "date", "source"}
    assert set(answer["scope"]) == {"as_of", "rows_searched", "rows_since", "open_seen", "open_total",
                                    "backfill_running"}
    [row] = trail
    assert (row["action"], row["status"]) == ("chat_answer", "completed")
    assert row["task"].startswith("Inbox chat answer: answer, 1 citation(s), ")
    assert row["usage"] == {"input_tokens": 900, "output_tokens": 60, "calls": 1}
    for word in (CHAT_Q, "NDA", "Rathore", "her@firm.com"):
        assert word not in str(row)

    again = _chat_request("POST", "/api/inbox/chat/messages")
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["turn"] == body["turn"] and len(trail) == 1, "a replay records nothing"
    assert len(chat_on.core.asked) == 1


@pytest.mark.parametrize("arrange, status, code", [
    (lambda s, sh: s.connections[OWNER["id"]].update(gmail={"connected": False}), 409, "not_connected"),
    (lambda s, sh: s.connections[OWNER["id"]]["sheet"].update(check="not_shared"), 409, "no_sheet"),
    (lambda s, sh: setattr(sh, "chat_error", sheet_writer.LayoutMismatch("x")), 409, "sheet_layout"),
    (lambda s, sh: s.chats.update({OWNER["id"]: {"day": "2026-09-18", "turns": [], "in_flight": {
        "client_id": "other-0001", "until": (CHAT_NOW + timedelta(seconds=20)).isoformat()}}}), 409, "busy"),
    (lambda s, sh: s.chats.update({OWNER["id"]: {"day": "2026-09-18", "turns": [], "used": 30}}), 429, "daily_cap"),
    (lambda s, sh: s.chats.update({OWNER["id"]: {"day": "2026-09-18", "turns": [], "used": 3,
                                                 "reads_today": pipeline.CHAT_DAILY_READ_CAP}}), 429, "read_cap"),
    (lambda s, sh: setattr(s, "model_breaker", {"open": True,
                                                "open_until": (CHAT_NOW + timedelta(minutes=9)).isoformat()}),
     503, "model_paused"),
    (lambda s, sh: setattr(sh, "chat_error", sheet_writer.SheetsUnreachable("timed out")), 503, "sheet_unreachable"),
    (lambda s, sh: setattr(sh, "chat_error", InboxOffline("offline")), 503, "offline"),
])
def test_chat_message_refusals_answer_their_code_no_store_and_record_nothing(chat_on, sheet, trail, arrange, status, code):
    arrange(chat_on, sheet)
    resp = _chat_request("POST", "/api/inbox/chat/messages")
    assert resp.status_code == status, resp.text
    assert resp.json()["code"] == code and resp.json()["message"] == pipeline.CHAT_MESSAGES[code]
    assert resp.headers["cache-control"] == "no-store"
    if code in ("daily_cap", "read_cap"):
        assert resp.json()["resets_at"] == "2026-09-18T18:30:00+00:00"
    assert trail == [] and chat_on.core.asked == []
    assert not (chat_on.chats.get(OWNER["id"]) or {}).get("turns")


def test_chat_after_a_broken_header_the_next_question_is_409_sheet_layout_with_retry_at_and_reads_nothing(
    chat_on, sheet, trail, monkeypatch
):
    """F3: the read that found the header changed leaves a cool-off; inside
    it a question is refused with the same contract code before any read."""
    sheet.chat_error = sheet_writer.LayoutMismatch("row 1 overwritten")
    first = _chat_request("POST", "/api/inbox/chat/messages", client_id="cid-0000-0001")
    assert first.status_code == 409 and first.json()["code"] == "sheet_layout" and "retry_at" not in first.json()
    monkeypatch.setattr(pipeline, "_utcnow", lambda: CHAT_NOW + timedelta(minutes=2))
    again = _chat_request("POST", "/api/inbox/chat/messages", client_id="cid-0000-0002")
    assert again.status_code == 409 and again.headers["cache-control"] == "no-store"
    assert again.json() == {"code": "sheet_layout", "message": pipeline.CHAT_MESSAGES["sheet_layout"],
                            "retry_at": "2026-09-18T09:05:00+00:00"}
    assert len(sheet.chat_reads) == 1 and chat_on.core.asked == []
    assert trail == [], "refusals record nothing on the trail"


@pytest.mark.parametrize("text, code", [("   ", "empty"), ("x" * 1001, "too_long")])
def test_chat_text_rules_are_422_with_the_contract_codes(chat_on, trail, text, code):
    for path in ("/api/inbox/chat/messages", "/api/inbox/chat/reports"):
        resp = _chat_request("POST", path, text=text)
        assert resp.status_code == 422 and resp.json()["code"] == code, resp.text
        assert resp.headers["cache-control"] == "no-store"
    assert trail == []


def test_chat_model_failed_is_503_counted_stores_no_turn_and_records_a_failed_answer(chat_on, trail):
    chat_on.core.result = chat.Unavailable("ungrounded", False, 2, "x",
                                           usage={"input_tokens": 1800, "output_tokens": 90, "calls": 2})
    resp = _chat_request("POST", "/api/inbox/chat/messages")
    assert resp.status_code == 503 and resp.json() == {"code": "model_failed", "message": pipeline.CHAT_MESSAGES["model_failed"]}
    assert resp.headers["cache-control"] == "no-store"
    stored = chat_on.chats[OWNER["id"]]
    assert stored["used"] == 1 and stored["turns"] == []
    [row] = trail
    assert (row["action"], row["status"], row["task"]) == ("chat_answer", "failed", "Inbox chat: no answer (ungrounded)")
    assert row["usage"]["calls"] == 2


def test_chat_an_internal_error_is_a_500_with_a_code_no_store_and_no_trail(chat_on, trail, monkeypatch, caplog):
    def broken(*a, **k):
        raise KeyError("a defect")
    monkeypatch.setattr(pipeline, "_chat_inputs", broken)
    with caplog.at_level(logging.ERROR):
        resp = _chat_request("POST", "/api/inbox/chat/messages")
    assert resp.status_code == 500 and resp.json()["code"] == "internal"
    assert resp.headers["cache-control"] == "no-store" and "a defect" not in resp.text
    assert trail == [] and chat_on.chats[OWNER["id"]]["in_flight"] is None, "the hold is released"
    assert any("answering a chat question failed" in r.getMessage() for r in caplog.records)


def test_chat_a_malformed_client_id_is_fastapis_own_422(chat_on, trail):
    resp = client.post("/api/inbox/chat/messages", json={"text": "hi", "client_id": "a b"})
    assert resp.status_code == 422 and "detail" in resp.json() and trail == []


def test_chat_report_files_one_ask_from_the_token_identity_and_records_its_reference_only(chat_on, trail, caplog):
    with caplog.at_level(logging.WARNING):
        resp = _chat_request("POST", "/api/inbox/chat/reports", text=REPORT_TEXT, client_id="cid-rep-0001")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert set(body) == {"turn", "tickets_left", "replayed"} and body["tickets_left"] == 4
    turn = body["turn"]
    assert turn["kind"] == "report" and turn["answer"] is None and turn["question"] == {"text": REPORT_TEXT}
    assert set(turn["ticket"]) == {"ref", "filed_at"} and turn["ticket"]["ref"].startswith("A12-")
    [ask] = chat_on.asks.values()
    assert ask["from"] == {"user_id": OWNER["id"], "email": OWNER["email"], "name": "Her"}
    assert ask["fields"]["note"] == REPORT_TEXT and ask["kind"] == "issue"
    [row] = trail
    assert (row["action"], row["task"]) == ("chat_ticket", f"Problem reported to the team from Inbox chat: {turn['ticket']['ref']}")
    assert REPORT_TEXT not in str(row)
    assert sum("a12 chat ticket filed: ask=" in r.getMessage() for r in caplog.records) == 1

    again = _chat_request("POST", "/api/inbox/chat/reports", text=REPORT_TEXT, client_id="cid-rep-0001")
    assert again.json()["replayed"] is True and len(chat_on.asks) == 1 and len(trail) == 1


def test_chat_report_not_saved_is_502_and_the_sixth_of_the_day_is_429(chat_on, trail):
    chat_on.ask_error = RuntimeError("deadline exceeded")
    resp = _chat_request("POST", "/api/inbox/chat/reports", text=REPORT_TEXT, client_id="cid-rep-0001")
    assert resp.status_code == 502 and resp.json()["code"] == "ticket_not_saved"
    assert resp.headers["cache-control"] == "no-store" and trail == []
    chat_on.ask_error = None
    for n in range(5):
        assert _chat_request("POST", "/api/inbox/chat/reports", text=f"p{n}", client_id=f"cid-rep-000{n}").status_code == 200
    resp = _chat_request("POST", "/api/inbox/chat/reports", text="p6", client_id="cid-rep-0006")
    assert resp.status_code == 429 and resp.json()["code"] == "ticket_cap" and "resets_at" in resp.json()
    assert len(trail) == 5


def test_chat_history_and_clear_are_hers_alone(chat_on, trail, as_user):
    _chat_request("POST", "/api/inbox/chat/messages")
    trail.clear()
    got = client.get("/api/inbox/chat")
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    body = got.json()
    assert set(body) == {"state", "turns", "limits", "tickets_left"} and len(body["turns"]) == 1

    as_user(COLLEAGUE)
    theirs = client.get("/api/inbox/chat").json()
    assert theirs["turns"] == [] and theirs["limits"]["used"] == 0
    cleared = client.delete("/api/inbox/chat")
    assert cleared.status_code == 200 and cleared.json()["turns"] == [] and trail == [], "nothing of hers to clear"
    assert len(chat_on.chats[OWNER["id"]]["turns"]) == 1, "her history untouched by his clear"

    as_user(OWNER)
    mine = client.delete("/api/inbox/chat")
    assert mine.status_code == 200 and mine.headers["cache-control"] == "no-store"
    assert mine.json() == {"turns": [], "limits": {"used": 1, "cap": 30, "resets_at": "2026-09-18T18:30:00+00:00"}}
    [row] = trail
    assert (row["action"], row["task"]) == ("chat_cleared", "Inbox chat history cleared: 1 turn(s)")
    assert client.get("/api/inbox/chat?limit=51").status_code == 422


def test_chat_disconnect_deletes_her_chat_history(chat_on, monkeypatch):
    _chat_request("POST", "/api/inbox/chat/messages")
    assert OWNER["id"] in chat_on.chats
    monkeypatch.setattr(gmail_oauth, "open_", lambda sealed: "plain")
    monkeypatch.setattr(gmail_oauth, "revoke", lambda plain: True)
    assert client.post("/api/inbox/disconnect").status_code == 200
    assert OWNER["id"] not in chat_on.chats


@pytest.mark.parametrize("method, path", A12_CHAT_ROUTES)
def test_every_chat_route_is_open_to_any_signed_in_member(real_auth, store, method, path, monkeypatch):
    monkeypatch.setenv("INBOX_CHAT", "on")
    resp = _chat_request(method, path, headers=_bearer("user-plain", "plain.member@legalsoft.com"))
    assert resp.status_code != 403, (method, path, resp.text)


@pytest.mark.parametrize("method, path", A12_CHAT_ROUTES)
def test_a_geo_only_account_is_refused_by_the_scope_wall_on_every_chat_route(real_auth, store, method, path, monkeypatch):
    from app.scopes import SCOPE_REFUSED

    monkeypatch.setenv("INBOX_CHAT", "on")
    for name in ("get_inbox_connection", "get_inbox_chat", "begin_inbox_chat_turn", "clear_inbox_chat", "create_ask"):
        monkeypatch.setattr(firestore_repo, name, lambda *a, **k: pytest.fail("a GEO-only account must not reach the store"))
    resp = _chat_request(method, path, headers=_bearer("user-geo", "contractor@aivirtual.com"))
    assert resp.status_code == 403 and resp.json()["detail"] == SCOPE_REFUSED


def test_the_ledger_knows_the_chat_routes():
    from app.routers.tests import test_route_tenancy_conformance as ledger

    for method, path in A12_CHAT_ROUTES:
        assert ledger.ROUTE_LEDGER[(method, path)] == (ledger.TENANT_SCOPED, ledger.INTERNAL_ONLY)
