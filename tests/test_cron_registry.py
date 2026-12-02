"""Cron Manager v1 — the registry, the merge, the cache, the guard, and the
honest-partial outage envelope. Fully offline: the Cloud Scheduler REST call is
stubbed at the session/fetch seam, so no test resolves credentials or opens a
socket (the repo-root conftest guards hold untouched).
"""
from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import app  # noqa: F401 - side effect: registers agent roots on sys.path
import httpx as _httpx
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from google.auth import crypt as google_crypt
from google.auth import jwt as google_jwt

from app import security
from app.main import app as fastapi_app
from app.route_inventory import iter_api_routes
from app.security import get_current_user
from app.services import cron_registry, provider_balance, runtime_config
from app.services.agent_config import AGENT_LABELS

client = TestClient(fastapi_app)

CREATOR = {
    "id": "u-creator", "email": "boss@legalsoft.com",
    "is_admin": True, "is_creator": True,
}
COLLEAGUE = {
    "id": "u-colleague", "email": "colleague@legalsoft.com",
    "is_admin": False, "is_creator": False,
}

#: Every key a job row carries; either side's absence is nulls, never a
#: missing key — the frontend must not have to guess the shape.
ROW_KEYS = {
    "id", "name", "agent_id", "agent_label", "endpoint", "purpose", "why_time",
    "schedule", "state", "last_attempt", "next_time", "origin",
}
ENVELOPE_KEYS = {"generated_at", "scheduler_ok", "scheduler_error", "jobs"}


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def _fresh_cache():
    """Every test starts and ends with a cold scheduler cache — the module
    holds process state, and a warm entry from one test must not decide what
    the next one 'fetched'."""
    cron_registry.invalidate_cache()
    yield
    cron_registry.invalidate_cache()


@pytest.fixture(autouse=True)
def _isolated_overrides():
    """Restore ``dependency_overrides`` around every test (same discipline as
    ``app/routers/tests/conftest.py`` — this module lives outside that
    directory, so it carries its own copy)."""
    saved = dict(fastapi_app.dependency_overrides)
    yield
    fastapi_app.dependency_overrides.clear()
    fastapi_app.dependency_overrides.update(saved)


@pytest.fixture()
def as_user(_isolated_overrides) -> Callable[[dict[str, Any]], None]:
    def _install(user: dict[str, Any]) -> None:
        caller = dict(user)
        fastapi_app.dependency_overrides[get_current_user] = lambda: dict(caller)
    return _install


def _raw_job(name: str, **over: Any) -> dict[str, Any]:
    """One Cloud Scheduler REST job resource, as the API returns it."""
    job: dict[str, Any] = {
        "name": (
            f"projects/{cron_registry.SCHEDULER_PROJECT}/locations/"
            f"{cron_registry.SCHEDULER_LOCATION}/jobs/{name}"
        ),
        "schedule": "*/15 * * * *",
        "timeZone": "Asia/Kolkata",
        "state": "ENABLED",
        "status": {},
        "lastAttemptTime": "2026-09-01T21:00:00.123456Z",
        "scheduleTime": "2026-09-01T21:15:00Z",
    }
    job.update(over)
    return job


def _shaped(name: str, **over: Any) -> dict[str, Any]:
    """One entry of ``fetch_live_jobs``'s output, for stubbing the fetch seam."""
    row: dict[str, Any] = {
        "id": name,
        "schedule": {"cron": "*/15 * * * *", "timezone": "Asia/Kolkata"},
        "state": "ENABLED",
        "last_attempt": {"time": "2026-09-01T21:00:00.123456Z", "ok": True},
        "next_time": "2026-09-01T21:15:00Z",
    }
    row.update(over)
    return row


def _all_registered_live() -> dict[str, dict[str, Any]]:
    return {e["id"]: _shaped(e["id"]) for e in cron_registry.CRON_REGISTRY}


class _FakeResp:
    def __init__(self, payload: dict[str, Any], status: int = 200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code} from Cloud Scheduler")

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    """Stands in for the AuthorizedSession — records every request and asserts
    the deadline is stated on each one."""

    def __init__(self, pages: list[_FakeResp]):
        self._pages, self.calls = list(pages), 0

    def get(self, url: str, params: Any = None, timeout: Any = None) -> _FakeResp:
        assert url == cron_registry.SCHEDULER_JOBS_URL
        assert timeout == cron_registry.SCHEDULER_TIMEOUT_SECONDS, (
            "the scheduler call must state its deadline"
        )
        self.calls += 1
        if not self._pages:
            raise AssertionError("fetched more pages than the fake provided")
        return self._pages.pop(0)


@pytest.fixture()
def stub_session(monkeypatch) -> Callable[[list[_FakeResp]], _FakeSession]:
    def _install(pages: list[_FakeResp]) -> _FakeSession:
        session = _FakeSession(pages)
        monkeypatch.setattr(cron_registry, "_session", lambda: session)
        return session
    return _install


# --------------------------------------------------------------------------- #
# Registry conformance
# --------------------------------------------------------------------------- #

def test_every_registry_entry_is_fully_described():
    seen_ids: set[str] = set()
    for entry in cron_registry.CRON_REGISTRY:
        for field in ("id", "agent_id", "name", "endpoint", "purpose", "why_time"):
            assert str(entry.get(field) or "").strip(), (
                f"registry entry {entry.get('id')!r} has an empty {field!r}"
            )
        expected = entry.get("expected") or {}
        assert str(expected.get("cron") or "").strip(), (
            f"registry entry {entry['id']!r} has no expected cron"
        )
        assert str(expected.get("timezone") or "").strip(), (
            f"registry entry {entry['id']!r} has no expected timezone"
        )
        assert entry["id"] not in seen_ids, f"duplicate registry id {entry['id']!r}"
        seen_ids.add(entry["id"])


def test_every_registry_endpoint_is_a_real_route():
    """A registry whose endpoint drifts from the route table is documentation
    lying about the system — the exact failure this panel exists to catch.
    ``endpoint`` carries the method too, so both halves are checked."""
    served = {
        (method, path)
        for path, route in iter_api_routes(fastapi_app)
        for method in route.methods - {"HEAD", "OPTIONS"}
    }
    for entry in cron_registry.CRON_REGISTRY:
        method, _, path = entry["endpoint"].partition(" ")
        assert (method, path) in served, (
            f"registry entry {entry['id']!r} points at {entry['endpoint']!r}, "
            "which is not a route this app serves"
        )


def test_agent_labels_come_from_the_shared_label_dict():
    """The frontend joins rows to agents by label — it must be the same label
    the run tables already use, not a synonym typed here."""
    for entry in cron_registry.CRON_REGISTRY:
        assert entry["agent_id"] in AGENT_LABELS
    rows = {r["id"]: r for r in cron_registry.merge_jobs(_all_registered_live())}
    for entry in cron_registry.CRON_REGISTRY:
        assert rows[entry["id"]]["agent_label"] == AGENT_LABELS[entry["agent_id"]]


# --------------------------------------------------------------------------- #
# Live fetch: field extraction + ok/failed derivation
# --------------------------------------------------------------------------- #

def test_fetch_extracts_the_panel_fields(stub_session):
    stub_session([_FakeResp({"jobs": [_raw_job("geo-poll-daily", schedule="0 2 * * *")]})])
    live = cron_registry.fetch_live_jobs()
    assert set(live) == {"geo-poll-daily"}
    assert live["geo-poll-daily"] == {
        "id": "geo-poll-daily",
        "schedule": {"cron": "0 2 * * *", "timezone": "Asia/Kolkata"},
        "state": "ENABLED",
        "last_attempt": {"time": "2026-09-01T21:00:00.123456Z", "ok": True},
        "next_time": "2026-09-01T21:15:00Z",
    }


def test_an_empty_status_means_the_last_attempt_succeeded(stub_session):
    # Cloud Scheduler serialises an OK google.rpc.Status as {} — or omits it.
    absent = _raw_job("b")
    del absent["status"]
    stub_session([_FakeResp({"jobs": [_raw_job("a", status={}), absent]})])
    live = cron_registry.fetch_live_jobs()
    assert live["a"]["last_attempt"]["ok"] is True
    assert live["b"]["last_attempt"]["ok"] is True


def test_a_failed_status_code_reads_as_a_failed_attempt(stub_session):
    stub_session([_FakeResp({"jobs": [
        _raw_job("mr-refresh-3min", status={"code": 7, "message": "PERMISSION_DENIED"}),
    ]})])
    row = cron_registry.fetch_live_jobs()["mr-refresh-3min"]
    assert row["last_attempt"] == {"time": "2026-09-01T21:00:00.123456Z", "ok": False}


def test_a_job_that_never_fired_reports_no_verdict(stub_session):
    """No lastAttemptTime → last_attempt null, not ok:true. 'Has never run'
    and 'ran fine' must not be the same green."""
    raw = _raw_job("seo-sweep-daily")
    del raw["lastAttemptTime"]
    stub_session([_FakeResp({"jobs": [raw]})])
    assert cron_registry.fetch_live_jobs()["seo-sweep-daily"]["last_attempt"] is None


def test_scheduler_states_map_onto_the_two_the_panel_knows(stub_session):
    stub_session([_FakeResp({"jobs": [
        _raw_job("a", state="ENABLED"),
        _raw_job("b", state="PAUSED"),
        _raw_job("c", state="DISABLED"),          # knocked out ≙ not firing
        _raw_job("d", state="STATE_UNSPECIFIED"),  # no claim, not a guess
    ]})])
    live = cron_registry.fetch_live_jobs()
    assert live["a"]["state"] == "ENABLED"
    assert live["b"]["state"] == "PAUSED"
    assert live["c"]["state"] == "PAUSED"
    assert live["d"]["state"] is None


def test_fetch_follows_the_page_token_to_the_end(stub_session):
    session = stub_session([
        _FakeResp({"jobs": [_raw_job("one")], "nextPageToken": "tok"}),
        _FakeResp({"jobs": [_raw_job("two")]}),
    ])
    live = cron_registry.fetch_live_jobs()
    assert set(live) == {"one", "two"}
    assert session.calls == 2


def test_fetch_refuses_an_endless_pager(stub_session):
    pages = [
        _FakeResp({"jobs": [_raw_job(f"j{i}")], "nextPageToken": "tok"})
        for i in range(cron_registry.MAX_LIST_PAGES + 3)
    ]
    session = stub_session(pages)
    with pytest.raises(cron_registry.SchedulerUnavailable, match="partial"):
        cron_registry.fetch_live_jobs()
    assert session.calls == cron_registry.MAX_LIST_PAGES


def test_fetch_wraps_a_transport_failure_honestly(monkeypatch):
    class _Broken:
        def get(self, *a, **kw):
            raise ConnectionError("connection reset by peer")

    monkeypatch.setattr(cron_registry, "_session", lambda: _Broken())
    with pytest.raises(cron_registry.SchedulerUnavailable, match="connection reset"):
        cron_registry.fetch_live_jobs()


def test_fetch_wraps_an_http_error_honestly(stub_session):
    stub_session([_FakeResp({}, status=403)])
    with pytest.raises(cron_registry.SchedulerUnavailable, match="HTTP 403"):
        cron_registry.fetch_live_jobs()


# --------------------------------------------------------------------------- #
# Merge
# --------------------------------------------------------------------------- #

def test_merge_pairs_registry_with_live_state():
    rows = cron_registry.merge_jobs(_all_registered_live())
    assert len(rows) == len(cron_registry.CRON_REGISTRY)
    by_id = {r["id"]: r for r in rows}
    geo = by_id["geo-poll-daily"]
    assert geo["origin"] == "live_registered"
    assert geo["name"] == "AI answer poll"
    assert geo["agent_id"] == "a10"
    assert geo["agent_label"] == AGENT_LABELS["a10"]
    assert geo["endpoint"] == "POST /api/geo/cron/poll"
    assert geo["purpose"] and geo["why_time"]
    # Live side comes from the scheduler, not from the registry expectation.
    assert geo["schedule"] == {"cron": "*/15 * * * *", "timezone": "Asia/Kolkata"}
    assert geo["state"] == "ENABLED"
    assert geo["last_attempt"]["ok"] is True
    assert geo["next_time"] == "2026-09-01T21:15:00Z"


def test_merge_renders_a_dead_cron_as_registry_only():
    """The worst failure mode: registered, believed running, gone from the
    scheduler. The row stays — expected schedule shown, live claims null."""
    live = _all_registered_live()
    del live["seo-sweep-daily"]
    rows = {r["id"]: r for r in cron_registry.merge_jobs(live)}
    dead = rows["seo-sweep-daily"]
    assert dead["origin"] == "registry_only"
    assert dead["agent_id"] == "a2" and dead["purpose"]
    # The expectation is curated knowledge and is shown as the schedule…
    assert dead["schedule"] == {"cron": "30 3 * * *", "timezone": "Asia/Kolkata"}
    # …while everything only the scheduler could know stays null.
    assert dead["state"] is None
    assert dead["last_attempt"] is None
    assert dead["next_time"] is None
    # The other rows are untouched.
    assert rows["geo-poll-daily"]["origin"] == "live_registered"


def test_merge_renders_an_unwritten_job_as_live_only():
    live = _all_registered_live()
    live["mystery-nightly"] = _shaped(
        "mystery-nightly", schedule={"cron": "0 4 * * *", "timezone": "Etc/UTC"}
    )
    rows = {r["id"]: r for r in cron_registry.merge_jobs(live)}
    stray = rows["mystery-nightly"]
    assert stray["origin"] == "live_only"
    assert stray["schedule"] == {"cron": "0 4 * * *", "timezone": "Etc/UTC"}
    for field in ("name", "agent_id", "agent_label", "endpoint", "purpose", "why_time"):
        assert stray[field] is None, field


def test_every_merged_row_carries_the_full_contract():
    """Nulls where a side is absent — never a missing key."""
    live = _all_registered_live()
    del live["mr-refresh-3min"]                           # a registry_only row
    live["mystery-nightly"] = _shaped("mystery-nightly")  # a live_only row
    for row in cron_registry.merge_jobs(live):
        assert set(row) == ROW_KEYS, row["id"]


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #

def test_the_scheduler_fetch_is_cached_for_a_minute(monkeypatch):
    calls = {"n": 0}

    def counting_fetch():
        calls["n"] += 1
        return _all_registered_live()

    monkeypatch.setattr(cron_registry, "fetch_live_jobs", counting_fetch)
    cron_registry.merged_jobs()
    cron_registry.merged_jobs()
    cron_registry.merged_jobs()
    assert calls["n"] == 1, "three reads inside the TTL must cost one fetch"


def test_the_cache_expires_after_the_ttl(monkeypatch):
    calls = {"n": 0}
    clock = {"t": 1000.0}
    monkeypatch.setattr(cron_registry, "_now", lambda: clock["t"])

    def counting_fetch():
        calls["n"] += 1
        return _all_registered_live()

    monkeypatch.setattr(cron_registry, "fetch_live_jobs", counting_fetch)
    cron_registry.merged_jobs()
    clock["t"] += cron_registry.CACHE_TTL_SECONDS - 1
    cron_registry.merged_jobs()
    assert calls["n"] == 1
    clock["t"] += 2  # now past the TTL
    cron_registry.merged_jobs()
    assert calls["n"] == 2


def test_a_failed_fetch_is_not_cached(monkeypatch):
    """An outage must not be remembered for 60s — the next request retries."""
    calls = {"n": 0}

    def flaky_fetch():
        calls["n"] += 1
        if calls["n"] == 1:
            raise cron_registry.SchedulerUnavailable("transient")
        return _all_registered_live()

    monkeypatch.setattr(cron_registry, "fetch_live_jobs", flaky_fetch)
    with pytest.raises(cron_registry.SchedulerUnavailable):
        cron_registry.merged_jobs()
    rows = cron_registry.merged_jobs()
    assert calls["n"] == 2
    assert all(r["origin"] == "live_registered" for r in rows)


# --------------------------------------------------------------------------- #
# The route: guard, envelope, honest-partial outage
# --------------------------------------------------------------------------- #

def test_a_creator_gets_the_merged_table(monkeypatch, as_user):
    as_user(CREATOR)
    monkeypatch.setattr(cron_registry, "fetch_live_jobs", _all_registered_live)
    resp = client.get("/api/cron/jobs")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == ENVELOPE_KEYS
    assert body["scheduler_ok"] is True
    assert body["scheduler_error"] is None
    datetime.fromisoformat(body["generated_at"])  # parseable, tz-aware ISO
    jobs = body["jobs"]
    assert {j["id"] for j in jobs} == {e["id"] for e in cron_registry.CRON_REGISTRY}
    for job in jobs:
        assert set(job) == ROW_KEYS
        assert job["origin"] == "live_registered"


def test_page_loads_share_one_scheduler_fetch(monkeypatch, as_user):
    as_user(CREATOR)
    calls = {"n": 0}

    def counting_fetch():
        calls["n"] += 1
        return _all_registered_live()

    monkeypatch.setattr(cron_registry, "fetch_live_jobs", counting_fetch)
    for _ in range(4):
        assert client.get("/api/cron/jobs").status_code == 200
    assert calls["n"] == 1


def test_a_signed_in_non_creator_is_refused(monkeypatch, as_user):
    as_user(COLLEAGUE)
    monkeypatch.setattr(
        cron_registry, "fetch_live_jobs",
        lambda: pytest.fail("the guard must run before any scheduler fetch"),
    )
    resp = client.get("/api/cron/jobs")
    assert resp.status_code == 403, resp.text


def test_an_anonymous_caller_is_refused(monkeypatch):
    monkeypatch.setattr(
        cron_registry, "fetch_live_jobs",
        lambda: pytest.fail("the guard must run before any scheduler fetch"),
    )
    resp = client.get("/api/cron/jobs")
    assert resp.status_code == 401, resp.text


def test_an_outage_is_a_labelled_partial_not_a_disguise(monkeypatch, as_user):
    """Scheduler down → 200, scheduler_ok false, one plain sentence, and every
    row explicitly registry_only with the *expected* schedule — the frontend
    renders these as Unconfirmed. No live claim (state, attempts, next fire)
    survives into the rows."""
    as_user(CREATOR)

    def broken_fetch():
        raise cron_registry.SchedulerUnavailable("HTTP 503 from Cloud Scheduler")

    monkeypatch.setattr(cron_registry, "fetch_live_jobs", broken_fetch)
    resp = client.get("/api/cron/jobs")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["scheduler_ok"] is False
    error = body["scheduler_error"]
    assert "Cloud Scheduler" in error and "HTTP 503" in error
    assert "\n" not in error and "Traceback" not in error
    jobs = {j["id"]: j for j in body["jobs"]}
    assert set(jobs) == {e["id"] for e in cron_registry.CRON_REGISTRY}
    for entry in cron_registry.CRON_REGISTRY:
        row = jobs[entry["id"]]
        assert row["origin"] == "registry_only"
        assert row["schedule"] == entry["expected"]
        assert row["state"] is None
        assert row["last_attempt"] is None
        assert row["next_time"] is None
        assert set(row) == ROW_KEYS


def test_the_outage_sentence_is_bounded(monkeypatch, as_user):
    """A pathological exception (multi-line, huge) still yields one short
    sentence — the log gets the whole thing, the panel does not."""
    as_user(CREATOR)
    noisy = "boom\nTraceback (most recent call last):\n  " + "x" * 5000

    def broken_fetch():
        raise cron_registry.SchedulerUnavailable(noisy)

    monkeypatch.setattr(cron_registry, "fetch_live_jobs", broken_fetch)
    error = client.get("/api/cron/jobs").json()["scheduler_error"]
    assert "\n" not in error
    assert len(error) < 300


# --------------------------------------------------------------------------- #
# The provider spend guard — POST /api/cron/provider-balance
#
# One uncapped OpenRouter key, no management key: the balance is not visible,
# and that configured state must not page (the 402 lines do). Fully offline:
# httpx is stubbed at the provider_balance seam and nothing here can reach
# OpenRouter, Google or Serper.
# --------------------------------------------------------------------------- #

BALANCE_CRON_KEY = "test-provider-balance-cron-key"
FAKE_OR_KEY = "sk-or-test-not-a-real-key"
ENV_OR_KEY = "sk-or-env-test-not-a-real-key"
# A Wednesday, 12:00 UTC on the 16th: 2.5 days into the week, 15.5 into the month.
NOON_WED = _dt.datetime(2026, 12, 16, 12, 0, tzinfo=_dt.timezone.utc)
KEY_USAGE = {"limit": None, "limit_remaining": None,
             "usage_daily": 4.0, "usage_weekly": 10.0, "usage_monthly": 29.0}


class _Resp:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("no body")
        return self._body


@pytest.fixture()
def providers(monkeypatch):
    """Stub every provider endpoint; tests edit ``routes`` to script answers.
    Records each request (url, headers) so key handling can be asserted."""
    routes: dict[str, Any] = {
        provider_balance.OPENROUTER_KEY_URL: _Resp(200, {"data": dict(KEY_USAGE)}),
        provider_balance.SERPER_ACCOUNT_URL: _Resp(200, {"balance": 2500, "rateLimit": 50}),
        "generativelanguage": _Resp(200, {"candidates": []}),
    }
    seen: list[tuple[str, dict]] = []

    def answer(url, headers=None, **kwargs):
        seen.append((url, dict(headers or {})))
        hit = next((r for key, r in routes.items() if key in url), None)
        if isinstance(hit, Exception):
            raise hit
        return hit or _Resp(404)

    monkeypatch.setattr(provider_balance.httpx, "get", answer)
    monkeypatch.setattr(provider_balance.httpx, "post", answer)
    # The REAL resolver runs; only its two data layers are faked — the
    # app_config/global override (Firestore) and the environment (settings).
    keys = {"openrouter_api_key": FAKE_OR_KEY, "gemini_api_key": "gem-test-key"}
    monkeypatch.setattr(runtime_config, "_overrides", lambda: dict(keys))
    monkeypatch.setattr(runtime_config.settings, "openrouter_api_key", ENV_OR_KEY)
    from seo_geo_agent import sources
    monkeypatch.setattr(sources, "_serper_key", lambda: "serper-test-key")
    monkeypatch.setenv("PROVIDER_BALANCE_CRON_KEY", BALANCE_CRON_KEY)
    return routes, seen, keys


def test_daily_spend_is_the_higher_of_the_weekly_and_monthly_average():
    rate = provider_balance.daily_spend(
        {"usage_weekly": 10.0, "usage_monthly": 29.0}, NOON_WED)
    assert rate == pytest.approx(max(10.0 / 2.5, 29.0 / 15.5))


def test_a_quiet_monday_morning_cannot_shrink_the_rate_below_a_day():
    monday = _dt.datetime(2026, 12, 14, 0, 30, tzinfo=_dt.timezone.utc)
    assert provider_balance.daily_spend({"usage_weekly": 3.0}, monday) == pytest.approx(3.0)


@pytest.mark.parametrize(("remaining", "days", "level"), [
    (60.0, 15.0, "ok"),
    (30.0, 7.0, "warn"),
    (10.0, 2.0, "critical"),
    (0.5, None, "critical"),
    (None, None, "unknown"),
])
def test_level_thresholds(remaining, days, level):
    assert provider_balance.level_for(remaining, days) == level


def test_an_uncapped_key_reports_usage_with_the_balance_honestly_invisible(providers):
    reading = provider_balance.openrouter_balance(NOON_WED)
    assert (reading["level"], reading["balance_visible"], reading["remaining_usd"]) == (
        "unknown", False, None)
    assert (reading["usage_daily_usd"], reading["usage_weekly_usd"],
            reading["usage_monthly_usd"]) == (4.0, 10.0, 29.0)
    assert reading["daily_spend_usd"] == pytest.approx(4.0)
    line = provider_balance.log_line(reading)
    assert "level=unknown" in line and "balance_visible=false" in line
    assert "key_source=app_config" in line and "usage_monthly_usd=29.00" in line


def test_only_the_key_endpoint_is_read_no_account_balance_call(providers):
    _routes, seen, _keys = providers
    provider_balance.openrouter_balance(NOON_WED)
    assert [u for u, _h in seen if "openrouter" in u] == [provider_balance.OPENROUTER_KEY_URL]
    assert not hasattr(provider_balance, "MANAGEMENT_KEY_ENV")


def test_a_key_that_does_carry_a_limit_gets_a_runway(providers):
    routes, _seen, _keys = providers
    routes[provider_balance.OPENROUTER_KEY_URL] = _Resp(200, {"data": {
        **KEY_USAGE, "limit": 50.0, "limit_remaining": 12.0}})
    reading = provider_balance.openrouter_balance(NOON_WED)
    assert (reading["balance_visible"], reading["remaining_usd"]) == (True, 12.0)
    assert reading["level"] == "warn"            # 12 / 4 a day = 3 days


def test_the_balance_is_read_on_the_key_the_model_calls_spend_from(providers):
    """Prod held two OpenRouter keys: the app_config override (what every
    model call resolves) and a different env key."""
    _routes, seen, _keys = providers
    reading = provider_balance.openrouter_balance(NOON_WED)
    assert dict(seen)[provider_balance.OPENROUTER_KEY_URL]["Authorization"] == f"Bearer {FAKE_OR_KEY}"
    assert reading["key_source"] == "app_config"


def test_with_the_override_cleared_the_env_key_is_read(providers):
    _routes, seen, keys = providers
    del keys["openrouter_api_key"]
    reading = provider_balance.openrouter_balance(NOON_WED)
    assert dict(seen)[provider_balance.OPENROUTER_KEY_URL]["Authorization"] == f"Bearer {ENV_OR_KEY}"
    assert reading["key_source"] == "env"


def test_no_key_anywhere_is_critical_and_says_which_layer(providers, monkeypatch):
    _routes, _seen, keys = providers
    del keys["openrouter_api_key"]
    monkeypatch.setattr(runtime_config.settings, "openrouter_api_key", "")
    reading = provider_balance.openrouter_balance(NOON_WED)
    assert (reading["level"], reading["key_source"]) == ("critical", "none")


def test_a_rejected_api_key_is_critical_and_writes_the_provider_error_line(providers, caplog):
    routes, _seen, _keys = providers
    routes[provider_balance.OPENROUTER_KEY_URL] = _Resp(401, {"error": {}})
    with caplog.at_level("ERROR", logger="agentos.openrouter"):
        reading = provider_balance.openrouter_balance(NOON_WED)
    assert reading["level"] == "critical"
    assert "provider_error provider=openrouter status=401 agent=platform surface=provider_balance" in [
        r.getMessage() for r in caplog.records]


def test_a_dead_native_gemini_key_is_reported_honestly_but_never_raises_the_level(
        providers, caplog):
    """Owner decision 2026-12-01: Google billing stays off, Gemini runs through
    OpenRouter, native is only a fallback. A 402 there must not turn the
    morning run into a WARN email — but the response still says what Google
    answered."""
    routes, _seen, _keys = providers
    routes["generativelanguage"] = _Resp(402, {"error": {"status": "PAYMENT_REQUIRED"}})
    with caplog.at_level("INFO", logger="agentos.provider_balance"):
        report = provider_balance.check(NOON_WED)
    gemini = report["providers"]["gemini"]
    assert (gemini["gemini_native"], gemini["http"], gemini["level"]) == (
        "billing_disabled", 402, "info")
    assert report["level"] == "unknown"           # OpenRouter's state, not Gemini's
    line = next(r for r in caplog.records if "provider=gemini" in r.getMessage())
    assert line.levelname == "INFO"
    assert "gemini_native=billing_disabled" in line.getMessage()
    assert "level=warn" not in line.getMessage()


def test_serper_still_drives_the_level(providers):
    routes, _seen, _keys = providers
    routes["generativelanguage"] = _Resp(402, None)
    routes[provider_balance.SERPER_ACCOUNT_URL] = _Resp(200, {"balance": 100})
    assert provider_balance.check(NOON_WED)["level"] == "warn"


def test_the_gemini_probe_asks_for_one_token_with_the_key_in_the_header(providers):
    _routes, seen, keys = providers
    provider_balance.gemini_reachability()
    url, headers = next((u, h) for u, h in seen if "generativelanguage" in u)
    assert headers["x-goog-api-key"] == keys["gemini_api_key"]
    assert keys["gemini_api_key"] not in url


def test_serper_credits_are_reported_and_an_empty_account_is_critical(providers):
    routes, _seen, _keys = providers
    assert provider_balance.serper_reachability()["credits"] == 2500
    routes[provider_balance.SERPER_ACCOUNT_URL] = _Resp(200, {"balance": 0})
    assert provider_balance.serper_reachability()["level"] == "critical"
    routes[provider_balance.SERPER_ACCOUNT_URL] = _Resp(403, None)
    assert provider_balance.serper_reachability()["level"] == "critical"


def test_a_transport_failure_never_puts_request_detail_in_the_reason(providers):
    routes, _seen, _keys = providers
    routes[provider_balance.OPENROUTER_KEY_URL] = _httpx.ConnectError(
        f"failed for Bearer {FAKE_OR_KEY}")
    reading = provider_balance.openrouter_balance(NOON_WED)
    assert reading["level"] == "unknown"
    assert "ConnectError" in reading["reason"] and FAKE_OR_KEY not in reading["reason"]


def test_an_invisible_balance_never_logs_above_info(providers, caplog):
    with caplog.at_level("INFO", logger="agentos.provider_balance"):
        report = provider_balance.check(NOON_WED)
    records = [r for r in caplog.records if r.name == "agentos.provider_balance"]
    assert len(records) == 3
    assert all(r.getMessage().startswith("provider_balance provider=") for r in records)
    openrouter = next(r for r in records if "provider=openrouter" in r.getMessage())
    assert openrouter.levelname == "INFO" and openrouter.getMessage().endswith(
        'reason="balance not visible: the key has no credit limit"')
    for secret in (FAKE_OR_KEY, ENV_OR_KEY, "gem-test-key", "serper-test-key"):
        assert all(secret not in r.getMessage() for r in records)
    assert report["level"] == "unknown"          # nothing worse than the configured state


def test_a_real_warning_outranks_an_invisible_balance(providers):
    routes, _seen, _keys = providers
    routes[provider_balance.SERPER_ACCOUNT_URL] = _Resp(200, {"balance": 100})
    assert provider_balance.check(NOON_WED)["level"] == "warn"


def test_the_cron_endpoint_is_guarded_by_its_own_key(providers):
    assert client.post("/api/cron/provider-balance").status_code == 403
    assert client.post("/api/cron/provider-balance",
                       headers={"x-cron-key": "geo-key-does-not-work"}).status_code == 403


def test_the_cron_endpoint_fails_closed_without_a_configured_key(providers, monkeypatch):
    monkeypatch.delenv("PROVIDER_BALANCE_CRON_KEY")
    assert client.post("/api/cron/provider-balance",
                       headers={"x-cron-key": ""}).status_code == 503


def test_the_cron_endpoint_answers_200_with_the_balance_invisible(providers):
    resp = client.post("/api/cron/provider-balance",
                       headers={"x-cron-key": BALANCE_CRON_KEY})
    assert resp.status_code == 200, resp.text
    openrouter = resp.json()["providers"]["openrouter"]
    assert (openrouter["level"], openrouter["balance_visible"], openrouter["key_source"]) == (
        "unknown", False, "app_config")
    assert resp.json()["providers"]["serper"]["credits"] == 2500
    for secret in (FAKE_OR_KEY, ENV_OR_KEY):
        assert secret not in resp.text


# --------------------------------------------------------------------------- #
# Who may run a cron — its own key, or a Cloud Scheduler OIDC token
#
# Driven through POST /api/cron/provider-balance (its providers are stubbed
# above), but the guard under test is ``app.security.require_cron_caller``,
# the one all five crons sit behind. Tokens are signed here with a throwaway
# RSA key and Google's certificate endpoint is answered by a fake session, so
# the REAL ``verify_oauth2_token`` checks signature, expiry, issuer and
# audience — and nothing leaves the machine.
# --------------------------------------------------------------------------- #

ORIGIN = "https://agentsbackend-test-uc.a.run.app"
SECOND_ORIGIN = "https://agentsbackend-0000.us-central1.run.app"
BALANCE_PATH = "/api/cron/provider-balance"
SCHEDULER_SA = "cron-invoker@test-project.iam.gserviceaccount.com"
TEST_KID = "test-kid-1"


def _throwaway_key() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private_pem, public_pem


@pytest.fixture(scope="module")
def signing_key() -> tuple[str, str]:
    """The key "Google" signs with: its public half is what the fake cert endpoint serves."""
    return _throwaway_key()


@pytest.fixture(scope="module")
def foreign_key() -> tuple[str, str]:
    """Anyone else's key — signs under the right kid, verifies against nothing."""
    return _throwaway_key()


class _CertSession(requests.Session):
    """Google's certificate endpoint, answered from memory. Counts fetches;
    ``error`` set makes the next fetch fail the way a network fault does."""

    def __init__(self, certs: dict[str, str]) -> None:
        super().__init__()
        self.certs = certs
        self.fetches = 0
        self.error: Exception | None = None

    def request(self, method, url, **kwargs):  # noqa: ARG002
        self.fetches += 1
        if self.error is not None:
            raise self.error
        resp = requests.Response()
        resp.status_code = 200
        resp._content = json.dumps(self.certs).encode()
        resp.headers["Cache-Control"] = "public, max-age=19000, must-revalidate, no-transform"
        resp.url = url
        return resp


@pytest.fixture()
def oidc(monkeypatch, signing_key):
    """OIDC configured for both service URLs; returns ``mint(**claims)``.

    The email allowlist is written in upper case on purpose: an address is
    not case-sensitive, and the env var is typed by a person.
    """
    private_pem, public_pem = signing_key
    session = _CertSession({TEST_KID: public_pem})
    monkeypatch.setattr(security, "_CRON_CERT_REQUEST",
                        security._CachingCertRequest(session=session))
    monkeypatch.setenv("CRON_OIDC_AUDIENCES", f"{ORIGIN}, {SECOND_ORIGIN}/")
    monkeypatch.setenv("CRON_OIDC_EMAILS", f"someone@else.example,{SCHEDULER_SA.upper()}")
    signer = google_crypt.RSASigner.from_string(private_pem, key_id=TEST_KID)

    def mint(**overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": "https://accounts.google.com", "aud": ORIGIN + BALANCE_PATH,
            "email": SCHEDULER_SA, "email_verified": True, "sub": "1234567890",
            "iat": now, "exp": now + 3600,
        }
        claims.update(overrides)
        return google_jwt.encode(signer, {k: v for k, v in claims.items() if v is not None}).decode()

    mint.session = session  # type: ignore[attr-defined]
    return mint


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_a_scheduler_token_for_this_url_runs_the_cron(providers, oidc):
    assert client.post(BALANCE_PATH, headers=_bearer(oidc())).status_code == 200
    # Either URL Cloud Run answers on, as long as the path is this endpoint's.
    resp = client.post(BALANCE_PATH, headers=_bearer(oidc(aud=SECOND_ORIGIN + BALANCE_PATH)))
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("aud", [
    ORIGIN,                                   # the bare origin: not bound to this endpoint
    ORIGIN + "/api/inbox/cron/poll",          # minted for another cron
    "https://attacker.example" + BALANCE_PATH,
    "123-abc.apps.googleusercontent.com",     # a sign-in token's audience
])
def test_a_token_for_any_other_audience_is_401(providers, oidc, aud):
    resp = client.post(BALANCE_PATH, headers=_bearer(oidc(aud=aud)))
    assert resp.status_code == 401, (aud, resp.text)


def test_a_token_from_an_unlisted_account_is_403(providers, oidc):
    resp = client.post(BALANCE_PATH, headers=_bearer(
        oidc(email="intruder@test-project.iam.gserviceaccount.com")))
    assert resp.status_code == 403


@pytest.mark.parametrize("verified", [False, "false", None])
def test_an_unverified_email_is_403(providers, oidc, verified):
    resp = client.post(BALANCE_PATH, headers=_bearer(oidc(email_verified=verified)))
    assert resp.status_code == 403


def test_an_expired_token_is_401(providers, oidc):
    now = int(time.time())
    resp = client.post(BALANCE_PATH, headers=_bearer(oidc(iat=now - 7200, exp=now - 3600)))
    assert resp.status_code == 401


def test_a_forged_or_foreign_token_is_401_never_500(providers, oidc, foreign_key):
    header, _payload, signature = oidc().split(".")
    now = int(time.time())
    foreign = google_jwt.encode(
        google_crypt.RSASigner.from_string(foreign_key[0], key_id=TEST_KID),
        {"iss": "https://accounts.google.com", "aud": ORIGIN + BALANCE_PATH,
         "email": SCHEDULER_SA, "email_verified": True, "iat": now, "exp": now + 600}).decode()
    for token in (
        f"{header}.{oidc(aud=ORIGIN + '/elsewhere').split('.')[1]}.{signature}",  # payload swapped
        foreign,                                                          # right kid, wrong key
        oidc(iss="https://attacker.example"),                             # not Google's issuer
        "not-a-jwt",
    ):
        resp = client.post(BALANCE_PATH, headers=_bearer(token))
        assert resp.status_code == 401, (token[:20], resp.status_code, resp.text)


def test_the_key_still_works_beside_oidc_and_its_refusal_is_unchanged(providers, oidc):
    assert client.post(BALANCE_PATH, headers={"x-cron-key": BALANCE_CRON_KEY}).status_code == 200
    assert client.post(BALANCE_PATH).status_code == 403
    assert client.post(BALANCE_PATH, headers={"x-cron-key": "wrong"}).status_code == 403
    # Either credential is enough: a good key is not undone by a bad bearer.
    resp = client.post(BALANCE_PATH, headers={"x-cron-key": BALANCE_CRON_KEY,
                                              **_bearer("not-a-jwt")})
    assert resp.status_code == 200


def test_a_stray_bearer_changes_nothing_on_a_key_only_deployment(providers, monkeypatch):
    """OIDC unset (the conftest guard would 500 any certificate fetch): the
    bearer is never looked at, and the key path answers exactly as before."""
    monkeypatch.delenv("CRON_OIDC_AUDIENCES", raising=False)
    monkeypatch.delenv("CRON_OIDC_EMAILS", raising=False)
    junk = _bearer("eyJhbGciOiJSUzI1NiJ9.e30.c2ln")
    assert client.post(BALANCE_PATH, headers=junk).status_code == 403
    assert client.post(BALANCE_PATH, headers={**junk, "x-cron-key": BALANCE_CRON_KEY}).status_code == 200


def test_a_non_ascii_key_is_a_403_not_a_500(providers):
    resp = client.post(BALANCE_PATH, headers={"x-cron-key": "caf\xe9".encode("latin-1")})
    assert resp.status_code == 403


def test_with_nothing_configured_the_cron_is_inert_503_even_for_a_good_token(
        providers, oidc, monkeypatch):
    token = oidc()
    monkeypatch.delenv("PROVIDER_BALANCE_CRON_KEY")
    monkeypatch.delenv("CRON_OIDC_AUDIENCES")
    assert client.post(BALANCE_PATH, headers=_bearer(token)).status_code == 503
    # Half an OIDC configuration is no configuration: still inert, still 503.
    assert client.post(BALANCE_PATH, headers={**_bearer(token), "x-cron-key": "x"}).status_code == 503
    monkeypatch.delenv("CRON_OIDC_EMAILS")
    assert client.post(BALANCE_PATH).status_code == 503


def test_an_audience_entry_with_a_path_is_ignored_not_widened(providers, oidc, monkeypatch):
    """``CRON_OIDC_AUDIENCES`` holds origins. An entry carrying a path is
    dropped (and logged), never treated as a prefix that admits more."""
    monkeypatch.setenv("CRON_OIDC_AUDIENCES", f"{ORIGIN}/api")
    monkeypatch.delenv("PROVIDER_BALANCE_CRON_KEY")
    assert client.post(BALANCE_PATH, headers=_bearer(oidc())).status_code == 503


def test_oidc_alone_admits_a_token_and_asks_for_one_otherwise(providers, oidc, monkeypatch):
    monkeypatch.delenv("PROVIDER_BALANCE_CRON_KEY")
    assert client.post(BALANCE_PATH, headers=_bearer(oidc())).status_code == 200
    assert client.post(BALANCE_PATH).status_code == 401
    assert client.post(BALANCE_PATH, headers={"x-cron-key": "anything"}).status_code == 401


def test_googles_certificates_are_fetched_once_not_per_request(providers, oidc):
    for _ in range(3):
        assert client.post(BALANCE_PATH, headers=_bearer(oidc())).status_code == 200
    # A forged bearer rides the same cache: anonymous callers buy no round trips.
    assert client.post(BALANCE_PATH, headers=_bearer("not-a-jwt")).status_code == 401
    assert oidc.session.fetches == 1


def test_a_certificate_outage_is_503_not_a_bad_credential(providers, oidc):
    oidc.session.error = requests.ConnectionError("googleapis unreachable")
    resp = client.post(BALANCE_PATH, headers=_bearer(oidc()))
    assert resp.status_code == 503
    oidc.session.error = None  # and nothing failed was cached
    assert client.post(BALANCE_PATH, headers=_bearer(oidc())).status_code == 200


def test_no_token_reaches_the_log_or_the_response(providers, oidc, caplog):
    now = int(time.time())
    tokens = [oidc() + ".extra",                       # google-auth echoes this one in its message
              oidc(iat=now - 7200, exp=now - 3600),
              oidc(aud=ORIGIN),
              oidc(email="intruder@test-project.iam.gserviceaccount.com")]
    with caplog.at_level(logging.DEBUG):
        bodies = [client.post(BALANCE_PATH, headers=_bearer(t)).text for t in tokens]
    logged = caplog.text
    assert "Wrong number of segments" in logged and "expired" in logged.lower()
    for token, body in zip(tokens, bodies):
        for piece in token.split("."):
            if len(piece) >= 8:
                assert piece not in logged, "a token segment reached the log"
                assert piece not in body, "a token segment reached the response"


@pytest.mark.parametrize(("cache_control", "seconds"), [
    ("public, max-age=19000, must-revalidate", 19000),
    ("max-age=0", 60),            # floored: never a fetch per request
    ("max-age=9999999", 86400),   # capped: a rotated-out key is not trusted for days
    ("no-cache", 300),            # no lifetime stated: the short default
])
def test_the_certificate_lifetime_is_googles_within_bounds(cache_control, seconds):
    assert security._cert_cache_seconds({"Cache-Control": cache_control}) == seconds


# --------------------------------------------------------------------------- #
# The script that writes the jobs — scripts/scheduler_job.py
#
# Since 2026-12-01 every live job sends ONLY an OIDC token: no X-Cron-Key
# header, audience = the job's own URI. The script that creates them must
# write that same shape, or re-running it puts the shared key back on the
# wire. Cloud Scheduler's REST API is a fake session: no credential is
# resolved and nothing leaves the machine.
# --------------------------------------------------------------------------- #

SCHEDULER_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scheduler_job.py"
JOB_NAME = "provider-balance-daily"
JOB_URI = ORIGIN + BALANCE_PATH
LIVE_HEADERS = {"Content-Type": "application/json", "User-Agent": "Google-Cloud-Scheduler"}


@pytest.fixture(scope="module")
def sj():
    """The script as a module. Loading it puts ``scripts/`` on ``sys.path`` (to
    find ``repair_invoker_flag``); that is undone so no other test sees it."""
    saved = list(sys.path)
    spec = importlib.util.spec_from_file_location("scheduler_job_under_test", SCHEDULER_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved
    return module


def _http(status: int, body: Any = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps({} if body is None else body).encode()
    return resp


class _SchedulerApi:
    """Cloud Scheduler's jobs API, answered from memory. A GET returns ``live``
    (None: 404); writes answer ``answer``. Records ``(method, url, json)`` and
    asserts every call states its deadline."""

    def __init__(self, live: dict[str, Any] | None) -> None:
        self.live = live
        self.calls: list[tuple[str, str, Any]] = []
        self.answer = _http(200, {"state": "ENABLED", "scheduleTime": "2026-12-03T03:30:00Z"})

    def _record(self, method: str, url: str, body: Any, timeout: Any) -> requests.Response:
        assert timeout, f"{method} {url} states no deadline"
        self.calls.append((method, url, body))
        if method == "GET":
            return _http(200, self.live) if self.live is not None else _http(404)
        return self.answer

    def get(self, url, timeout=None):
        return self._record("GET", url, None, timeout)

    def post(self, url, json=None, timeout=None):  # noqa: A002 - requests' own name
        return self._record("POST", url, json, timeout)

    def patch(self, url, json=None, timeout=None):  # noqa: A002
        return self._record("PATCH", url, json, timeout)

    def delete(self, url, timeout=None):
        return self._record("DELETE", url, None, timeout)


@pytest.fixture()
def scheduler(monkeypatch, sj) -> Callable[..., _SchedulerApi]:
    def _install(live: dict[str, Any] | None = None) -> _SchedulerApi:
        api = _SchedulerApi(live)
        monkeypatch.setattr(sj, "_session", lambda: api)
        return api
    return _install


def _legacy_live_job(**target: Any) -> dict[str, Any]:
    """A job as it was before 2026-12-01: the shared key in a header, no token."""
    return {
        "name": f"projects/p/locations/r/jobs/{JOB_NAME}", "state": "ENABLED",
        "httpTarget": {"uri": JOB_URI, "httpMethod": "POST",
                       "headers": {**LIVE_HEADERS, "X-Cron-Key": "old-shared-key-not-real"},
                       **target},
    }


def test_the_job_body_carries_an_oidc_token_for_its_own_url_and_no_key(sj):
    body = sj.job_body(JOB_NAME, JOB_URI, SCHEDULER_SA, description="d",
                       schedule="0 9 * * *", tz="Asia/Kolkata", deadline="300s")
    target = body["httpTarget"]
    assert target["oidcToken"] == {"serviceAccountEmail": SCHEDULER_SA, "audience": JOB_URI}
    assert target["oidcToken"]["audience"] == target["uri"]
    assert target["headers"] == LIVE_HEADERS
    assert "x-cron-key" not in {name.lower() for name in target["headers"]}
    assert sj.DEFAULT_SERVICE_ACCOUNT == f"cron-invoker@{sj.PROJECT}.iam.gserviceaccount.com"


def test_a_job_the_script_writes_is_admitted_by_the_cron_guard_without_a_key(sj, providers, oidc):
    """End to end against the real guard: the token Scheduler would mint for
    this job body, sent with exactly the job's headers, runs the cron."""
    target = sj.job_body(JOB_NAME, JOB_URI, SCHEDULER_SA, description="d",
                         schedule="0 9 * * *", tz="Asia/Kolkata", deadline="300s")["httpTarget"]
    token = oidc(aud=target["oidcToken"]["audience"],
                 email=target["oidcToken"]["serviceAccountEmail"])
    resp = client.post(BALANCE_PATH, headers={**target["headers"], **_bearer(token)})
    assert resp.status_code == 200, resp.text
    # And the job's headers alone, without the token, are refused: no key rides along.
    assert client.post(BALANCE_PATH, headers=target["headers"]).status_code == 403


def test_create_dry_runs_by_default_and_posts_the_oidc_body_on_apply(sj, scheduler):
    api = scheduler()
    sj.main([JOB_NAME, "--url", JOB_URI])
    assert [call[0] for call in api.calls] == ["GET"], "a dry run wrote something"

    sj.main([JOB_NAME, "--url", JOB_URI, "--apply"])
    method, url, body = api.calls[-1]
    assert (method, url) == ("POST", sj.JOBS)
    assert body["httpTarget"]["oidcToken"] == {
        "serviceAccountEmail": sj.DEFAULT_SERVICE_ACCOUNT, "audience": JOB_URI}
    assert body["httpTarget"]["headers"] == LIVE_HEADERS


def test_patch_auth_replaces_only_headers_and_token_and_drops_the_key(sj, scheduler, capsys):
    api = scheduler(_legacy_live_job())
    sj.main([JOB_NAME, "--patch-auth", "--apply"])
    method, url, body = api.calls[-1]
    assert method == "PATCH"
    assert url == f"{sj.JOBS}/{JOB_NAME}?updateMask=httpTarget.headers,httpTarget.oidcToken"
    assert body == {"httpTarget": {
        "headers": LIVE_HEADERS,
        "oidcToken": {"serviceAccountEmail": sj.DEFAULT_SERVICE_ACCOUNT, "audience": JOB_URI},
    }}
    assert "old-shared-key-not-real" not in capsys.readouterr().out

    # A job already in that shape is left alone: read, compared, not written.
    api = scheduler(_legacy_live_job(**body["httpTarget"]))
    sj.main([JOB_NAME, "--patch-auth", "--apply"])
    assert [call[0] for call in api.calls] == ["GET"]

    # The credential patch never moves a job to another target.
    api = scheduler(_legacy_live_job())
    with pytest.raises(SystemExit):
        sj.main([JOB_NAME, "--patch-auth", "--url", ORIGIN + "/api/inbox/cron/poll", "--apply"])
    assert [call[0] for call in api.calls] == ["GET"]


def test_the_legacy_key_is_opt_in_and_never_printed(sj, scheduler, monkeypatch, capsys):
    secret = "staging-cron-key-not-a-real-value-0123"
    monkeypatch.setenv("SCHEDULER_TEST_CRON_KEY", secret)
    api = scheduler()
    # An error that echoes the request back must not echo the key with it.
    api.answer = _http(400, {"error": {"message": f"bad header value {secret}"}})
    sj.main([JOB_NAME, "--url", JOB_URI, "--legacy-cron-key-env", "SCHEDULER_TEST_CRON_KEY",
             "--apply"])
    target = api.calls[-1][2]["httpTarget"]
    assert target["headers"] == {**LIVE_HEADERS, "X-Cron-Key": secret}
    assert target["oidcToken"]["audience"] == JOB_URI, "the token rides along beside the key"
    out = capsys.readouterr().out
    assert secret not in out
    assert f"<SCHEDULER_TEST_CRON_KEY, {len(secret)} chars>" in out

    # Named but unset: a loud stop before any call, never a job with an empty key.
    monkeypatch.delenv("SCHEDULER_TEST_CRON_KEY")
    api = scheduler()
    with pytest.raises(SystemExit):
        sj.main([JOB_NAME, "--url", JOB_URI, "--legacy-cron-key-env", "SCHEDULER_TEST_CRON_KEY"])
    assert api.calls == []


@pytest.mark.parametrize("url", [
    "http://agentsbackend-test-uc.a.run.app" + BALANCE_PATH,  # the backend's origins are https
    JOB_URI + "?force=1",       # aud would carry the query; the guard matches origin + path
    JOB_URI + "#frag",
])
def test_a_target_the_guard_could_never_match_is_refused_before_any_call(sj, scheduler, url):
    api = scheduler()
    with pytest.raises(SystemExit):
        sj.main([JOB_NAME, "--url", url, "--apply"])
    assert api.calls == []
