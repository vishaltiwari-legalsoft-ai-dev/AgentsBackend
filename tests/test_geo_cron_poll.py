"""The GEO cron: the endpoint that replaced a half-hour browser loop.

Scheduled polling is unattended, so every way it can silently do nothing has
to be a tested behaviour rather than something a human notices weeks later in
a report that stopped moving. Offline: no engine is ever called.
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app as fastapi_app
from app.routers import geo as geo_router
from app.routers.geo import MIN_BRAND_SECONDS
from final_geo_agent import geo_engines, geo_poll
from seo_geo_agent import insights
from seo_geo_agent.sources import CredentialMissing

CRON_KEY = "test-geo-cron-key"
BRANDS = [
    {"id": "legalsoft", "name": "Legal Soft", "domain": "legalsoft.com", "enabled": True},
    {"id": "paused", "name": "Paused Co", "domain": "paused.com", "enabled": False},
]


@pytest.fixture()
def client():
    return TestClient(fastapi_app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setenv("SEO_OFFLINE", "1")
    monkeypatch.setenv("SEO_LOCAL_DIR", str(tmp_path))
    monkeypatch.setenv("GEO_CRON_KEY", CRON_KEY)
    monkeypatch.delenv("GEO_CRON_BUDGET_SECONDS", raising=False)
    monkeypatch.setattr(insights, "list_brands", lambda: list(BRANDS))
    # the sweep itself is proven in the agent's own tests; here we care about
    # who gets swept, and what the scheduler is told. The trail is stubbed at
    # its writer (routers reach it through the shared ActivityTrail now, so
    # there is no per-router seam left to patch) — what the cron records is
    # asserted in tests/test_agent_run_logging.py instead.
    monkeypatch.setattr("app.services.run_tracking.record_activity",
                        lambda *a, **k: None)


def _sweeps(monkeypatch, calls: list) -> None:
    def fake(brand, **kwargs):
        calls.append((brand["id"], kwargs.get("budget_seconds")))
        return {"brand_id": brand["id"], "steps": 3, "done": 9, "total": 9,
                "completed": True, "stopped_because": "completed"}

    monkeypatch.setattr(geo_poll, "poll_until_done", fake)


# ------------------------------------------------------------------ auth ----

def test_cron_rejects_a_missing_or_wrong_key(client):
    assert client.post("/api/geo/cron/poll").status_code == 403
    assert client.post("/api/geo/cron/poll", headers={"x-cron-key": "nope"}).status_code == 403


def test_cron_refuses_to_run_when_no_key_is_configured(client, monkeypatch):
    # an unset key must fail closed, not authenticate everybody
    monkeypatch.delenv("GEO_CRON_KEY", raising=False)
    assert client.post("/api/geo/cron/poll", headers={"x-cron-key": ""}).status_code == 503


# --------------------------------------------------------------- sweeping ----

def test_cron_sweeps_due_brands_and_skips_disabled_ones(client, monkeypatch):
    calls: list = []
    _sweeps(monkeypatch, calls)
    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 200
    assert [c[0] for c in calls] == ["legalsoft"]      # the disabled brand never runs
    assert res.json()["ok"] == 1


def test_cron_skips_a_brand_that_is_not_due_yet(client, monkeypatch):
    calls: list = []
    _sweeps(monkeypatch, calls)
    cfg = {"last_poll_completed_at": "2999-01-01T00:00:00+00:00", "poll_interval_days": 2}
    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: cfg)

    body = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY}).json()

    assert calls == []                                  # nothing polled, nothing billed
    assert "legalsoft" in body["skipped"]
    assert body["ok"] == 0 and body["failed"] == 0
    assert body["status"] == "ok"                       # not due is not a failure


def test_a_brand_with_the_scheduled_check_switched_off_costs_nothing(client, monkeypatch):
    """The whole point of the per-brand switch: an un-watched brand is free.

    Runs the REAL ``ensure_config``/``poll_due`` rather than a stub, because the
    claim being made is about the scheduler's own decision, not about a fixture.
    A brand created self-serve starts exactly like this (``init_config`` with
    ``auto_poll=False``), so this is the state twelve new brands sit in until
    somebody switches them on: one config read each, no sweep, no engine call,
    and a skip reason a human debugging "why did it not run" can read.
    """
    calls: list = []
    _sweeps(monkeypatch, calls)
    engine_calls: list = []
    monkeypatch.setattr(geo_engines, "poll_engine",
                        lambda *a, **k: engine_calls.append(a) or None)
    geo_poll.init_config(BRANDS[0], auto_poll=False,
                         poll_interval_days=geo_poll.SELF_SERVE_POLL_INTERVAL_DAYS)

    body = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY}).json()

    assert calls == [], "a switched-off brand was swept"
    assert engine_calls == [], "a switched-off brand reached a paid engine"
    assert body["skipped"]["legalsoft"] == "auto-poll is off for this brand"
    assert body["ok"] == 0 and body["failed"] == 0
    assert body["status"] == "ok"          # off is not a failure


def test_switching_the_scheduled_check_back_on_makes_the_brand_due(client, monkeypatch):
    """...and off is not one-way. A brand that has never completed a sweep is
    due the moment it is switched on, rather than waiting out an interval it
    was never measured against."""
    calls: list = []
    _sweeps(monkeypatch, calls)
    geo_poll.init_config(BRANDS[0], auto_poll=False, poll_interval_days=7)
    geo_poll.save_config(BRANDS[0]["id"], {"auto_poll": True})

    body = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY}).json()

    assert [c[0] for c in calls] == ["legalsoft"]
    assert body["ok"] == 1


def test_a_brand_without_engine_keys_is_skipped_not_failed(client, monkeypatch):
    def boom(brand, **kwargs):
        raise CredentialMissing("No engine keys configured")

    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setattr(geo_poll, "poll_until_done", boom)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    # 200, deliberately: a missing key is a config fact. A 5xx here would put
    # Cloud Scheduler into a retry loop that can never succeed.
    assert res.status_code == 200
    assert "not configured" in res.json()["skipped"]["legalsoft"]


# ------------------------------------------------------- honest status ----

def test_every_brand_failing_reports_502_to_the_scheduler(client, monkeypatch):
    def boom(brand, **kwargs):
        raise RuntimeError("firestore unreachable")

    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setattr(geo_poll, "poll_until_done", boom)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 502
    assert res.json()["status"] == "failed"


def _swept(monkeypatch, status: str, degraded_engines: dict | None = None) -> None:
    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setattr(geo_poll, "poll_until_done", lambda brand, **k: {
        "brand_id": brand["id"], "steps": 3, "done": 6, "total": 9,
        "completed": False, "stopped_because": "gemini has failed every call",
        "status": status, "degraded_engines": degraded_engines or {},
    })


def test_a_sweep_with_a_dead_engine_is_degraded_not_ok(client, monkeypatch, caplog):
    """The four-week blind spot: Gemini failed every call and the cron said 200."""
    _swept(monkeypatch, geo_poll.RUN_DEGRADED,
           {"gemini": "6 of 6 calls failed — openrouter: HTTP 402 Insufficient credits"})

    with caplog.at_level("WARNING", logger="agentos.geo"):
        res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 207
    body = res.json()
    assert body["status"] == "degraded" and body["degraded"] == ["legalsoft"]
    assert body["brands"]["legalsoft"]["degraded_engines"]["gemini"].startswith("6 of 6")
    # the log line an alert can match names the brand, the engine and the reason
    assert any("legalsoft/gemini" in r.getMessage() and "HTTP 402" in r.getMessage()
               for r in caplog.records)


def test_a_sweep_that_measured_nothing_counts_as_failed(client, monkeypatch):
    _swept(monkeypatch, geo_poll.RUN_FAILED, {"perplexity": "all failed"})

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 502
    assert (res.json()["status"], res.json()["ok"], res.json()["failed"]) == ("failed", 0, 1)


def test_a_brand_with_no_prompts_is_not_configured_not_failed(client, monkeypatch):
    """A self-serve brand nobody has set up must not 502 the cron every day."""
    def no_prompts(brand, **kwargs):
        raise geo_poll.NoPromptsConfigured("No enabled prompts — generate the prompt universe first")

    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setattr(geo_poll, "poll_until_done", no_prompts)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 200
    body = res.json()
    assert (body["status"], body["failed"], body["degraded"]) == ("ok", 0, [])
    assert body["not_configured"]["legalsoft"].startswith("No enabled prompts")
    assert body["skipped"]["legalsoft"].startswith("not configured:")


def test_an_unconfigured_brand_does_not_hide_a_real_failure(client, monkeypatch, three_brands):
    def sweep(brand, **kwargs):
        if brand["id"] == "stale":
            raise geo_poll.NoPromptsConfigured("No enabled prompts")
        return {"brand_id": brand["id"], "steps": 1, "done": 0, "total": 9,
                "completed": False, "stopped_because": "x",
                "status": geo_poll.RUN_FAILED, "degraded_engines": {"perplexity": "all failed"}}

    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setattr(geo_poll, "poll_until_done", sweep)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 502
    assert set(res.json()["not_configured"]) == {"stale"}


def test_a_spent_serp_budget_is_skipped_with_its_reason_not_failed(client, monkeypatch):
    def spent(brand, **kwargs):
        raise geo_poll.SerpBudgetSpent("SERP monthly call budget is spent — resumes next month")

    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setattr(geo_poll, "poll_until_done", spent)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 200
    assert (res.json()["status"], res.json()["failed"]) == ("ok", 0)
    assert "SERP monthly call budget is spent" in res.json()["skipped"]["legalsoft"]


def test_a_healthy_sweep_still_answers_200(client, monkeypatch):
    _swept(monkeypatch, geo_poll.RUN_OK)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 200
    assert (res.json()["status"], res.json()["degraded"]) == ("ok", [])


def test_budget_is_env_tunable_and_clamped(client, monkeypatch):
    calls: list = []
    _sweeps(monkeypatch, calls)
    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setenv("GEO_CRON_BUDGET_SECONDS", "99999")

    client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    # clamped, never an unbounded request. The brand gets what is LEFT of the
    # fire's budget, so this is "at most the ceiling", not "exactly" it. The
    # route computes it as (now + budget) - now, which can round a hair above
    # the budget when the clock has not ticked in between; hence the tolerance.
    assert 1700.0 < calls[0][1] <= 1800.0 + 1e-6


def test_a_junk_budget_falls_back_to_the_default(client, monkeypatch):
    calls: list = []
    _sweeps(monkeypatch, calls)
    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: {})
    monkeypatch.setenv("GEO_CRON_BUDGET_SECONDS", "soon")

    client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    default = geo_poll.DEFAULT_CRON_BUDGET_SECONDS
    assert default - 10 < calls[0][1] <= default + 1e-6


# --------------------------------------------------- one request, one budget
# Cloud Run kills a request at its timeout. A per-brand slice multiplied by an
# unknown brand count is a config that breaks when someone adds a brand, so the
# budget covers the whole fire and the stalest brand gets the time.

THREE = [
    {"id": "fresh", "name": "Fresh", "domain": "a.com", "enabled": True},
    {"id": "stale", "name": "Stale", "domain": "b.com", "enabled": True},
    {"id": "never", "name": "Never", "domain": "c.com", "enabled": True},
]

CFGS = {
    "fresh": {"last_poll_completed_at": "2026-08-17T00:00:00+00:00", "poll_interval_days": 1},
    "stale": {"last_poll_completed_at": "2026-08-01T00:00:00+00:00", "poll_interval_days": 1},
    "never": {},
}


@pytest.fixture()
def three_brands(monkeypatch):
    monkeypatch.setattr(insights, "list_brands", lambda: list(THREE))
    monkeypatch.setattr(geo_poll, "ensure_config", lambda brand: CFGS[brand["id"]])


def test_brands_are_swept_stalest_first(client, monkeypatch, three_brands):
    order: list[str] = []
    monkeypatch.setattr(geo_poll, "poll_until_done", lambda brand, **k: (
        order.append(brand["id"]) or {"brand_id": brand["id"], "done": 9, "total": 9, "completed": True}))

    client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    # never-polled outranks everything; between two polled brands the older one wins
    assert order == ["never", "stale", "fresh"]


class _Clock:
    """A stand-in for the router's ``time`` module whose ``monotonic()`` moves
    only when a test says so. The budget loop reads the clock once per brand;
    on a coarse OS timer (CPython 3.12 on Windows ticks every ~16 ms) every
    read inside one request returns the same value, so a test that relies on
    wall-clock passing between brands asserts the timer, not the loop."""

    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds

    def __getattr__(self, name):          # anything else the router wants: the real module
        return getattr(time, name)


@pytest.fixture()
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(geo_router, "time", fake)
    return fake


def test_each_brand_gets_what_is_left_not_a_fixed_slice(client, monkeypatch, three_brands, clock):
    budgets: list[float] = []

    def slow(brand, **kwargs):
        budgets.append(kwargs["budget_seconds"])
        clock.advance(10.0)                # each sweep costs 10 s of the shared budget
        return {"brand_id": brand["id"], "done": 9, "total": 9, "completed": True}

    monkeypatch.setattr(geo_poll, "poll_until_done", slow)
    monkeypatch.setenv("GEO_CRON_BUDGET_SECONDS", "300")

    client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    # three brands must not be promised 300 s each — that is 900 s inside a request
    # the platform kills at its timeout. Each one is handed exactly what the
    # previous sweeps left of the ONE budget.
    assert budgets == [300.0, 290.0, 280.0]


def test_brands_the_clock_never_reached_are_named_not_silently_skipped(
    client, monkeypatch, three_brands, clock
):
    # budget leaves room for exactly one brand: the floor is MIN_BRAND_SECONDS,
    # and the first brand burns just enough of the clock to drop below it
    monkeypatch.setenv("GEO_CRON_BUDGET_SECONDS", str(MIN_BRAND_SECONDS + 0.05))

    def burn_the_clock(brand, **kwargs):
        clock.advance(0.1)
        return {"brand_id": brand["id"], "done": 1, "total": 9, "completed": False}

    monkeypatch.setattr(geo_poll, "poll_until_done", burn_the_clock)

    body = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY}).json()

    # the stalest brand got the time; the other two are named, and stay due, so
    # a response listing only successes can never read as "everything is fine"
    assert list(body["brands"]) == ["never"]
    assert sorted(body["unreached"]) == ["fresh", "stale"]


def test_a_brand_with_unreadable_config_is_skipped_not_failed(client, monkeypatch):
    monkeypatch.setattr(insights, "list_brands", lambda: [THREE[0]])

    def boom(brand):
        raise RuntimeError("firestore unreachable")

    monkeypatch.setattr(geo_poll, "ensure_config", boom)

    res = client.post("/api/geo/cron/poll", headers={"x-cron-key": CRON_KEY})

    assert res.status_code == 200
    assert "config unreadable" in res.json()["skipped"]["fresh"]
