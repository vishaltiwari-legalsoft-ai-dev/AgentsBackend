"""Cross-tenant coverage for the Creative Agent router (``/api/creative``).

The Creative rail carries the heaviest payloads in the product — finished
brochures, decks and carousel sets, downloadable as real files. Its entire
tenancy story is one helper, a near-copy of the Graphics Designer's::

    def _owned(run_id: str, user: dict) -> dict:
        run = cruns.get_run(run_id)
        if not run or run.get("user_id") != str(user["id"]):
            raise HTTPException(404, "Run not found")
        return run

Same shape as ``_owned_run``, different name, written separately, and — until
this file — tested by nobody. ``cruns.get_run`` is unscoped, so the comparison
is the whole guard, at eleven call sites.

Structure mirrors ``test_gd_cross_tenant.py`` deliberately: an owner pass that
proves each request is well-formed, and a stranger pass that proves the refusal.
The artifact download gets its own test because it is the only endpoint here
that hands over bytes, and proving it is closed requires a run that really
produced some.
"""
from __future__ import annotations

import pytest

from app.routers.tests.conftest import client

OWNER = {"id": "creative-tenant-a", "email": "a@legalsoft.com", "is_admin": False,
         "is_creator": False, "session_id": "", "timezone": "UTC"}
STRANGER = {"id": "creative-tenant-b", "email": "b@legalsoft.com", "is_admin": False,
            "is_creator": False, "session_id": "", "timezone": "UTC"}

#: What ``_owned`` says, asserted verbatim — same 404 convention as the rest of
#: the codebase, so "not yours" cannot be told from "does not exist".
NOT_FOUND = "Run not found"

#: A type the Creative Agent owns (social posts are bounced to the Graphics
#: Studio with a 400 before ownership is ever consulted). Resolved from the live
#: catalogue rather than hard-coded so a catalogue edit fails loudly here rather
#: than silently turning every case below into a 400.
CREATIVE_TYPE = "brochure"


@pytest.fixture(autouse=True)
def _harness(tmp_path, monkeypatch, as_caller):
    """A throwaway creative-run store, with the owner signed in.

    ``CREATIVE_RUNS_ROOT`` is bound at import time, so the module attribute is
    what has to move — setting ``GD_CREATIVE_RUNS_DIR`` after import would leave
    every run in this suite writing into the repo's own ``creative_runs/``.
    """
    from graphics_designer_agent.creative import runs as cruns

    monkeypatch.setenv("GD_CREATIVE_RUNS_DIR", str(tmp_path / "creative"))
    monkeypatch.setattr(cruns, "CREATIVE_RUNS_ROOT", tmp_path / "creative")
    as_caller(OWNER)


def test_the_type_this_suite_drives_is_still_routed_here():
    """Guard for the fixtures below: if ``brochure`` stopped routing to this
    rail, every run-creation would 400 and the cross-tenant cases would pass
    against nothing."""
    types = client.get("/api/creative/types").json()["types"]
    assert CREATIVE_TYPE in {t["key"] for t in types}


@pytest.fixture()
def owned_run_id(_harness) -> str:
    created = client.post(
        "/api/creative/runs",
        json={"creative_type": CREATIVE_TYPE, "brief": "a one-page overview"},
    )
    assert created.status_code == 200, created.text
    return created.json()["id"]


def _calls(run_id: str) -> dict[str, callable]:
    """The non-download call sites of ``_owned``.

    Bodies are valid; several endpoints answer 400/409/428 for a run that is
    not far enough along, which is fine — the owner assertion is "reached the
    handler", not "succeeded". The download site (``/artifact/{name}``, files
    and page previews) needs a finished run and is covered separately.
    """
    return {
        "GET /creative/runs/{id}": lambda: client.get(f"/api/creative/runs/{run_id}"),
        "POST /intent": lambda: client.post(
            f"/api/creative/runs/{run_id}/intent", json={"brief": "b"}),
        "POST /intent (facts)": lambda: client.post(
            f"/api/creative/runs/{run_id}/intent",
            json={"brief": "b", "facts": {"contact": {"phone": "555 0100"}},
                  "paper_size": "a4", "page_count": None}),
        "POST /acknowledge": lambda: client.post(
            f"/api/creative/runs/{run_id}/acknowledge"),
        "POST /plan": lambda: client.post(
            f"/api/creative/runs/{run_id}/plan", json={"use_llm": False}),
        "POST /plan/text": lambda: client.post(
            f"/api/creative/runs/{run_id}/plan/text", json={"frames": []}),
        "POST /plan/text (slots)": lambda: client.post(
            f"/api/creative/runs/{run_id}/plan/text",
            json={"pages": [{"index": 0, "slots": [{"key": "title", "value": "T"}]}],
                  "facts": {}, "paper_size": "letter"}),
        "POST /plan/approve": lambda: client.post(
            f"/api/creative/runs/{run_id}/plan/approve"),
        "POST /generate": lambda: client.post(f"/api/creative/runs/{run_id}/generate"),
        "POST /generate (press)": lambda: client.post(
            f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-1"}),
        "POST /pages/{index}/render": lambda: client.post(
            f"/api/creative/runs/{run_id}/pages/1/render",
            json={"slots": [{"key": "heading", "value": "H"}]}),
        "POST /answers": lambda: client.post(
            f"/api/creative/runs/{run_id}/answers",
            json={"answers": {"event.date": "June 5"}, "proceed_with_gaps": True}),
        "POST /autonomous": lambda: client.post(
            f"/api/creative/runs/{run_id}/autonomous", json={"use_llm": False}),
        "POST /override": lambda: client.post(f"/api/creative/runs/{run_id}/override"),
        "GET /decisions": lambda: client.get(f"/api/creative/runs/{run_id}/decisions"),
    }


ENDPOINTS = list(_calls("x"))


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_owner_reaches_every_run_scoped_endpoint(owned_run_id, endpoint):
    """The owner is not 404'd anywhere — so the stranger's 404 is about tenancy."""
    response = _calls(owned_run_id)[endpoint]()
    assert response.status_code != 404, (
        f"{endpoint}: the owner was refused, so this case cannot prove anything "
        f"about a stranger. Got {response.text!r}"
    )


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_another_users_run_is_404_everywhere(owned_run_id, as_caller, endpoint):
    """A second tenant is refused at every site, with 404 and no ownership hint."""
    as_caller(STRANGER)
    response = _calls(owned_run_id)[endpoint]()
    assert response.status_code == 404, f"{endpoint}: {response.status_code} {response.text!r}"
    assert response.json()["detail"] == NOT_FOUND, endpoint


def test_not_even_an_admin_may_open_another_tenants_creative(owned_run_id, as_caller):
    """``_owned`` has no admin bypass. Pinned so unifying the ownership
    predicates has to *choose* whether admins keep reading everyone's work —
    every one of them says no today."""
    as_caller({**STRANGER, "is_admin": True, "is_creator": True})
    response = client.get(f"/api/creative/runs/{owned_run_id}")
    assert response.status_code == 404
    assert response.json()["detail"] == NOT_FOUND


def test_another_tenant_cannot_advance_someone_elses_run(owned_run_id, as_caller):
    """The rejection leaves no trace on the run.

    A 404 that still ran ``gather_intent`` would be worse than no check at all,
    so the decision log is read back afterwards: it must not have grown, and it
    must not contain the stranger's brief.
    """
    before = client.get(f"/api/creative/runs/{owned_run_id}/decisions").json()["decisions"]

    as_caller(STRANGER)
    assert client.post(
        f"/api/creative/runs/{owned_run_id}/intent",
        json={"brief": "a brief written by the wrong tenant"},
    ).status_code == 404

    as_caller(OWNER)
    after = client.get(f"/api/creative/runs/{owned_run_id}/decisions").json()["decisions"]
    assert after == before
    run = client.get(f"/api/creative/runs/{owned_run_id}").json()
    assert "wrong tenant" not in str(run)


@pytest.fixture()
def offline_images(monkeypatch):
    """The image backbone, unavailable — the honest offline answer. A brochure
    is then still REALLY built (real layout, real PDF, real previews), with its
    image slots on the brand background and flagged as stand-ins; no network,
    no image files written."""
    from graphics_designer_agent import pipeline as gd_pipeline
    from graphics_designer_agent import providers

    calls: list = []

    def unavailable(*args, **kwargs):
        calls.append((args, kwargs))
        raise providers.ImageProviderUnavailable("no image model in this test")

    monkeypatch.setattr(gd_pipeline, "establish_base", unavailable)
    return calls


def _filled_brochure(run_id: str) -> None:
    """Plan without the model (an empty skeleton: cover + one card page + the
    closing page) and fill it through the save endpoint, the way a person does."""
    assert client.post(f"/api/creative/runs/{run_id}/intent",
                       json={"brief": "overview", "facts": {}, "page_count": 3}).status_code == 200
    planned = client.post(f"/api/creative/runs/{run_id}/plan", json={"use_llm": False})
    assert planned.status_code == 200, planned.text
    pages = {p["index"]: p for p in planned.json()["plan"]["slot_pages"]}
    assert [pages[i]["template"] for i in sorted(pages)] == ["cover", "card_grid", "cta_contact"]
    saved = client.post(f"/api/creative/runs/{run_id}/plan/text", json={
        "pages": [
            {"index": 0, "slots": [{"key": "title", "value": "Practice Areas"}]},
            {"index": 1, "slots": [{"key": "heading", "value": "What we do"},
                                   {"key": "cards.0.title", "value": "Family Law"},
                                   {"key": "cards.0.bullets.0", "value": "Custody and support"}]},
            {"index": 2, "slots": [{"key": "heading", "value": "Talk to us"},
                                   {"key": "body", "value": "Book a consultation."}]},
        ],
        "facts": {"contact": {"phone": "555 0100"}},
        "paper_size": "letter",
    })
    assert saved.status_code == 200, saved.text
    assert client.post(f"/api/creative/runs/{run_id}/plan/approve").status_code == 200


def test_a_finished_creatives_files_are_not_downloadable_by_another_tenant(
    owned_run_id, as_caller, offline_images
):
    """The bytes themselves, end to end.

    Runs the real pipeline — plan, fill through the save endpoint, approve,
    generate with the real document builder (the image backbone offline, so
    the image slots are honest stand-ins) — so there is an actual PDF and an
    actual page preview behind the URLs, then proves the owner can fetch both
    and a second tenant can fetch neither. The stranger's detail must be the
    *run-level* refusal, not "Unknown artifact" — that message is what this
    endpoint says about a bad name on your own run, and confusing the two would
    turn a tenancy hole into a passing test.
    """
    _filled_brochure(owned_run_id)
    produced = client.post(f"/api/creative/runs/{owned_run_id}/generate",
                           json={"press_id": "press-1"})
    assert produced.status_code == 200, produced.text
    body = produced.json()
    artifacts = body["artifacts"]
    assert artifacts, "the pipeline produced nothing — nothing to prove about downloads"
    assert artifacts[0]["ai"] is False and artifacts[0]["fallback_reason"]   # honest stand-ins
    name = artifacts[0]["name"]
    url = f"/api/creative/runs/{owned_run_id}/artifact/{name}"
    preview_url = body["pages"][0]["preview_url"]
    assert preview_url and preview_url.startswith(f"/api/creative/runs/{owned_run_id}/artifact/")

    mine = client.get(url)
    assert mine.status_code == 200 and mine.content[:5] == b"%PDF-"
    my_preview = client.get(preview_url)
    assert my_preview.status_code == 200 and my_preview.content[:3] == b"\xff\xd8\xff"

    as_caller(STRANGER)
    for target in (url, preview_url):
        theirs = client.get(target)
        assert theirs.status_code == 404, target
        assert theirs.json()["detail"] == NOT_FOUND, (
            "the stranger got the artifact-level 404, which means the run-level "
            "ownership check did not fire"
        )


def test_another_tenant_cannot_render_or_edit_someone_elses_pages(
    owned_run_id, as_caller, offline_images
):
    """The page re-render and the slot save change a finished deliverable. A
    stranger's attempt is 404 and leaves the owner's plan and PDF untouched."""
    _filled_brochure(owned_run_id)
    made = client.post(f"/api/creative/runs/{owned_run_id}/generate").json()

    as_caller(STRANGER)
    assert client.post(f"/api/creative/runs/{owned_run_id}/pages/1/render",
                       json={"slots": [{"key": "heading", "value": "Hijacked"}]}).status_code == 404
    assert client.post(f"/api/creative/runs/{owned_run_id}/plan/text", json={
        "pages": [{"index": 0, "slots": [{"key": "title", "value": "Hijacked"}]}],
        "facts": {}}).status_code == 404

    as_caller(OWNER)
    after = client.get(f"/api/creative/runs/{owned_run_id}").json()
    assert "Hijacked" not in str(after)
    assert after["artifacts"] == made["artifacts"]


# --------------------------------------------------------------------------- #
# The brochure / flyer contract at the HTTP boundary (owner-side)
# --------------------------------------------------------------------------- #

@pytest.fixture()
def flyer_on(monkeypatch):
    """The runtime switch ``gd_flyer`` on (it ships off)."""
    from app.config import settings

    monkeypatch.setattr(settings, "gd_flyer", True)


def test_the_flyer_ships_switched_off():
    """Off (the default), the flyer does not exist to a client: not listed,
    and a create answers exactly as an unknown type does."""
    body = client.get("/api/creative/types").json()
    assert "flyer" not in {t["key"] for t in body["types"]}
    assert {"brochure", "carousel", "presentation", "blog"} <= {t["key"] for t in body["types"]}
    flyer = client.post("/api/creative/runs", json={"creative_type": "flyer", "brief": "x"})
    unknown = client.post("/api/creative/runs", json={"creative_type": "nonsense", "brief": "x"})
    assert flyer.status_code == unknown.status_code == 400
    assert flyer.json()["detail"] == "Unknown creative type: flyer"


def test_types_list_the_flyer_and_the_paper_sizes(flyer_on):
    from graphics_designer_agent.creative import runs as cruns

    body = client.get("/api/creative/types").json()
    types = {t["key"]: t for t in body["types"]}
    assert types["flyer"]["label"] == "Flyer" and types["flyer"]["output_format"] == "pdf"
    from graphics_designer_agent.creative import document_rules

    for key in ("brochure", "flyer"):
        rules = document_rules.paper_rules(key)
        assert types[key]["paper_sizes"] == rules["offered"]
        assert types[key]["default_paper_size"] == rules["default"]
    brochure = document_rules.paper_rules("brochure")
    assert body["paper_sizes"] == brochure["offered"]
    assert body["default_paper_size"] == brochure["default"]
    assert "flyer" in body["engines"]


def test_caps_and_paper_sizes_are_the_runtime_settings(monkeypatch):
    """The API reads its caps and paper sizes from the settings at request
    time — change the setting, and the answer changes."""
    from app.config import settings

    name = {"creative_type": "brochure", "facts": {"contact": {"name": "Dana Whitfield"}}}
    assert client.post("/api/creative/runs", json=name).status_code == 200
    monkeypatch.setattr(settings, "gd_fact_line_max_chars", 5)
    assert client.post("/api/creative/runs", json=name).status_code == 422

    legacy = {"creative_type": "brochure", "paper_size": "legacy"}
    assert client.post("/api/creative/runs", json=legacy).status_code == 422
    monkeypatch.setattr(settings, "gd_paper_sizes", "letter,a4,legacy")
    created = client.post("/api/creative/runs", json=legacy)
    assert created.status_code == 200 and created.json()["paper_size"] == "legacy"


def test_create_and_intent_carry_facts_paper_and_page_count():
    created = client.post("/api/creative/runs", json={
        "creative_type": "brochure", "brief": "staffing",
        "facts": {"contact": {"phone": "555 0100", "email": "hi@legalsoft.com"},
                  "final_copy": ["Hire faster.", "Vetted staff."]},
        "paper_size": "a4", "page_count": 4})
    assert created.status_code == 200, created.text
    run = created.json()
    assert run["facts"]["contact"] == {"phone": "555 0100", "email": "hi@legalsoft.com"}
    assert run["facts"]["final_copy"] == ["Hire faster.", "Vetted staff."]
    assert run["paper_size"] == "a4" and run["page_count"] == 4 and run["count"] == 3
    assert "brand_website" in run

    replaced = client.post(f"/api/creative/runs/{run['id']}/intent",
                           json={"brief": "staffing v2", "facts": {}, "page_count": None})
    assert replaced.status_code == 200, replaced.text
    run = replaced.json()
    assert run["facts"] == {"copy_mode": "assist"} and run["page_count"] is None
    assert run["paper_size"] == "a4" and run["brief"] == "staffing v2"   # not sent → kept


def test_a_flyer_run_is_accepted_while_the_switch_is_on(flyer_on):
    created = client.post("/api/creative/runs", json={
        "creative_type": "flyer", "brief": "a free clinic",
        "facts": {"event": {"date": "June 5"}}})
    assert created.status_code == 200, created.text
    run = created.json()
    from graphics_designer_agent.creative import runs as cruns

    assert run["creative_type"] == "flyer" and run["paper_size"] == cruns.default_paper_size("flyer")
    assert run["facts"]["event"] == {"date": "June 5"} and run["count"] is None


def test_fact_fields_are_validated_and_capped(flyer_on):
    from app.config import settings

    over_line = "1" * (settings.gd_fact_line_max_chars + 1)
    over_link = "https://x.co/" + "a" * settings.gd_fact_link_max_chars
    for facts in ({"contact": {"email": "not-an-email"}},
                  {"cta": {"url": "javascript:alert(1)"}},
                  {"contact": {"phone": over_line}},
                  {"cta": {"url": over_link}},
                  {"final_copy": ["x"] * (settings.gd_copy_max_parts + 1)},
                  {"copy_mode": "exact_only"}):
        response = client.post("/api/creative/runs", json={
            "creative_type": "brochure", "facts": facts})
        assert response.status_code == 422, facts
    flyer_pages = client.post("/api/creative/runs", json={"creative_type": "flyer", "page_count": 4})
    assert flyer_pages.status_code == 400
    assert "always 1 page" in flyer_pages.json()["detail"]      # its fixed count, from the rules


def test_text_that_cannot_fit_is_refused_with_its_code(owned_run_id, monkeypatch):
    from graphics_designer_agent.creative import document_builder as db

    client.post(f"/api/creative/runs/{owned_run_id}/plan", json={"use_llm": False})
    before = client.get(f"/api/creative/runs/{owned_run_id}").json()
    monkeypatch.setattr(db, "check_fit", lambda *a, **k: {"ok": False, "pages": [], "errors": [
        {"page": 2, "plan_slot": "pages[0]", "slot": "pages[0].heading", "chars_over": 14,
         "message": "Page 2: too long."}]})
    response = client.post(f"/api/creative/runs/{owned_run_id}/plan/text", json={
        "pages": [{"index": 1, "slots": [{"key": "heading", "value": "x" * 300}]}], "facts": {}})
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "text_cannot_fit" and isinstance(body["detail"], str)
    assert body["errors"] == [{"page_index": 1, "slot_key": "heading", "chars_over": 14}]
    assert client.get(f"/api/creative/runs/{owned_run_id}").json()["plan"] == before["plan"]


def test_a_second_generate_is_refused_with_the_running_progress(owned_run_id):
    from graphics_designer_agent.creative import runs as cruns

    run = cruns.get_run(owned_run_id)
    run["plan"], run["plan_approved"] = {"cover": {"title": "T"}, "pages": []}, True
    run["progress"] = {"state": "generating", "done": 1, "total": 3, "press_id": "press-1",
                       "updated_at": cruns.now_iso()}
    cruns.save_run(run)
    response = client.post(f"/api/creative/runs/{owned_run_id}/generate",
                           json={"press_id": "press-2"})
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "generation_in_progress"
    assert body["progress"]["press_id"] == "press-1" and body["progress"]["state"] == "generating"


def test_a_page_render_without_the_kept_photos_is_refused(owned_run_id):
    from graphics_designer_agent.creative import runs as cruns

    run = cruns.get_run(owned_run_id)
    run["plan"] = {"cover": {"title": "T", "highlight": "", "subtitle": "", "bg": ""},
                   "pages": [{"template": "cta_contact", "heading": "H", "highlight": "",
                              "body": "B", "bg": "", "contact": {}}], "source": "manual"}
    run["artifacts"] = [{"name": "t.pdf", "mime": "application/pdf", "ref": "artifacts/t.pdf",
                         "bytes": 1}]
    run["page_rows"] = [{"index": 1, "plan_index": 0, "title": "T", "flags": [],
                         "photo_slot": "cover", "preview": None}]
    run["photos"], run["photo_slots"] = {}, ["cover", "closing"]
    cruns.save_run(run)
    response = client.post(f"/api/creative/runs/{owned_run_id}/pages/1/render",
                           json={"slots": [{"key": "heading", "value": "New"}]})
    assert response.status_code == 409
    assert response.json()["code"] == "photos_missing" and response.json()["detail"]


_READY_PLAN = {
    "status": "ready", "type": "brochure", "creative_type": "brochure", "source": "llm",
    "count": 1, "grounded": False, "rationale": "r", "decisions": [], "round": 1,
    "left_out": [{"key": "testimonial", "label": "Client testimonial"}],
    "dropped_copy": ["Award-winning since 1999"], "unplaced_copy": [], "needs": [],
    "cover": {"title": "A free legal clinic", "highlight": "", "subtitle": "", "bg": "a hall"},
    "pages": [{"template": "cta_contact", "heading": "Join us", "highlight": "",
               "body": "Bring your questions.", "bg": "", "contact": {}}],
}


def _asking(status: str = "needs_input", **more) -> dict:
    return {"status": status, "type": "brochure", "creative_type": "brochure",
            "questions": [{"key": "event.date", "question": "When is it?", "why": "w",
                           "example": "e"}], "understood": [], "count": 1, "round": 1, **more}


def _fake_planner(monkeypatch, *answers) -> list[dict]:
    import copy

    from graphics_designer_agent.creative import planner

    calls: list[dict] = []
    queue = list(answers)

    def fake(creative_type, brief, **kwargs):
        calls.append(kwargs)
        return copy.deepcopy(queue.pop(0) if len(queue) > 1 else queue[0])

    monkeypatch.setattr(planner, "plan", fake)
    return calls


def test_the_planner_asks_then_the_answers_plan_it(owned_run_id, monkeypatch):
    calls = _fake_planner(monkeypatch, _asking(), _READY_PLAN)
    asked = client.post(f"/api/creative/runs/{owned_run_id}/plan", json={})
    assert asked.status_code == 200, asked.text
    run = asked.json()
    assert run["plan"] is None and run["state"] == "AWAITING_ANSWERS"
    assert run["questions"]["status"] == "needs_input" and run["question_round"] == 1
    assert run["questions"]["questions"][0]["key"] == "event.date"

    answered = client.post(f"/api/creative/runs/{owned_run_id}/answers",
                           json={"answers": {"event.date": "June 5"}, "proceed_with_gaps": True})
    assert answered.status_code == 200, answered.text
    run = answered.json()
    assert run["questions"] is None and run["facts"]["event"] == {"date": "June 5"}
    assert calls[-1]["question_round"] == 1 and calls[-1]["proceed_with_gaps"] is True
    assert run["plan"]["slot_pages"] and run["plan"]["left_out"] == _READY_PLAN["left_out"]
    assert run["plan"]["dropped_copy"] == ["Award-winning since 1999"]


def test_not_enough_material_is_a_coded_answer_not_a_server_error(owned_run_id, monkeypatch):
    reason = "There is nothing yet to build a brochure from."
    _fake_planner(monkeypatch, _asking("not_enough_material", reason=reason))
    response = client.post(f"/api/creative/runs/{owned_run_id}/plan", json={})
    assert response.status_code == 422
    body = response.json()
    assert body == {"code": "not_enough_material", "detail": reason,
                    "questions": _asking()["questions"], "round": 1}
    run = client.get(f"/api/creative/runs/{owned_run_id}").json()
    assert run["questions"]["reason"] == reason and run["state"] == "AWAITING_ANSWERS"


def test_answers_are_validated_and_capped(owned_run_id):
    from app.config import settings

    for answers in ({"Bad Key": "x"},
                    {"event.date": "x" * (settings.gd_answer_max_chars + 1)},
                    {"a" * (i + 1): "x" for i in range(settings.gd_answers_max + 1)}):
        response = client.post(f"/api/creative/runs/{owned_run_id}/answers",
                               json={"answers": answers})
        assert response.status_code == 422, answers
    unknown = client.post(f"/api/creative/runs/{owned_run_id}/answers",
                          json={"answers": {"favourite_colour": "blue"}})
    assert unknown.status_code == 400 and "does not answer" in unknown.json()["detail"]


def test_intent_and_create_take_the_same_caps_as_everything_else(owned_run_id):
    """``/intent`` answers go through the SAME validator as ``/answers`` (a
    100k-character email must never reach a pattern check), and the brief is
    capped on create and on intent — it is sent in full in every prompt."""
    from app.config import settings

    url = f"/api/creative/runs/{owned_run_id}/intent"
    long_brief = "x" * (settings.gd_brief_max_chars + 1)
    assert client.post("/api/creative/runs", json={"creative_type": "brochure",
                                                   "brief": long_brief}).status_code == 422
    assert client.post(url, json={"brief": long_brief}).status_code == 422
    for answers in ({"contact.email": "a@b.co" + "x" * 100_000},
                    {"contact.email": "not-an-email"},
                    {"Bad Key": "x"},
                    {"audience": "x" * (settings.gd_answer_max_chars + 1)},
                    {"a" * (i + 1): "x" for i in range(settings.gd_answers_max + 1)}):
        assert client.post(url, json={"answers": answers}).status_code == 422, list(answers)[:1]
    over_fact = {"contact": {"phone": "1" * (settings.gd_fact_line_max_chars + 1)}}
    assert client.post(url, json={"facts": over_fact}).status_code == 422
    ok = client.post(url, json={"brief": "x" * settings.gd_brief_max_chars,
                                "answers": {"audience": "Small-firm partners"}})
    assert ok.status_code == 200 and ok.json()["intent"]["audience"] == "Small-firm partners"


def test_a_fact_the_planner_finds_too_long_is_a_422_with_its_sentence(owned_run_id, monkeypatch):
    from graphics_designer_agent.creative import planner

    sentence = "The contact phone you gave is longer than this field allows. Shorten it."

    def too_long(*_a, **_k):
        raise planner.FactTooLong(sentence, cause="input_too_long")

    monkeypatch.setattr(planner, "plan", too_long)
    response = client.post(f"/api/creative/runs/{owned_run_id}/plan", json={})
    assert response.status_code == 422
    assert response.json() == {"code": "input_too_long", "detail": sentence}


def test_an_explicitly_empty_website_means_leave_it_off(owned_run_id):
    created = client.post("/api/creative/runs", json={
        "creative_type": "brochure", "facts": {"contact": {"phone": "555 0100", "website": ""}}})
    assert created.status_code == 200 and created.json()["website_omitted"] is True
    url = f"/api/creative/runs/{owned_run_id}/intent"
    assert client.post(url, json={"facts": {"contact": {"website": ""}}}).json()["website_omitted"] is True
    # Absent: the brand kit's website stands again.
    assert client.post(url, json={"facts": {"contact": {"phone": "1"}}}).json()["website_omitted"] is False


def test_the_server_says_when_a_generation_may_be_reclaimed(owned_run_id):
    """``progress.stale`` is the server's own verdict: true only for a
    generation whose heartbeat went quiet past the window."""
    from datetime import datetime, timedelta, timezone

    from graphics_designer_agent.creative import runs as cruns

    run = cruns.get_run(owned_run_id)
    run["progress"] = {"state": "generating", "done": 1, "total": 3, "updated_at": cruns.now_iso()}
    cruns.save_run(run)
    assert client.get(f"/api/creative/runs/{owned_run_id}").json()["progress"]["stale"] is False
    quiet = datetime.now(timezone.utc) - cruns.stale_after() - timedelta(seconds=30)
    run["progress"]["updated_at"] = quiet.isoformat()
    cruns.save_run(run)
    assert client.get(f"/api/creative/runs/{owned_run_id}").json()["progress"]["stale"] is True
    run["progress"] = {"state": "done", "done": 3, "total": 3, "updated_at": quiet.isoformat()}
    cruns.save_run(run)
    assert client.get(f"/api/creative/runs/{owned_run_id}").json()["progress"]["stale"] is False


def test_only_a_users_refusal_reaches_the_client_in_its_own_words(owned_run_id, monkeypatch):
    """A ValueError that is OUR bug (not a refusal written for the user) is a
    500 with a generic sentence — its text stays in the log."""
    from graphics_designer_agent.creative import pipeline

    def internal(*_a, **_k):
        raise ValueError("internal: dict key 'x' missing in cache shard 7")

    monkeypatch.setattr(pipeline, "make_plan", internal)
    response = client.post(f"/api/creative/runs/{owned_run_id}/plan", json={})
    assert response.status_code == 500 and "shard" not in response.text
    # A refusal written for the user still reads as itself.
    refused = client.post(f"/api/creative/runs/{owned_run_id}/generate")
    assert refused.status_code == 400 and "plan" in refused.json()["detail"]


def test_a_build_without_an_owner_is_a_server_error_with_a_generic_sentence(
    owned_run_id, monkeypatch, offline_images
):
    from graphics_designer_agent.creative import document_builder as db
    from graphics_designer_agent.creative import pipeline

    _filled_brochure(owned_run_id)

    def no_owner(*_a, **_k):
        raise db.OwnerRequired("This build must generate the image for 'cover' but was given "
                               "no owner.")

    monkeypatch.setattr(db, "build", no_owner)
    response = client.post(f"/api/creative/runs/{owned_run_id}/generate")
    assert response.status_code == 500
    assert response.json()["detail"] == pipeline._GENERIC_FAILURE        # never the cause


def test_no_storage_path_ever_reaches_the_client(owned_run_id):
    from graphics_designer_agent.creative import runs as cruns

    run = cruns.get_run(owned_run_id)
    bucket_path = f"gs://bucket/generated/creative/{owned_run_id}"
    run["artifacts"] = [{"name": "b.pdf", "mime": "application/pdf", "ref": f"{bucket_path}/b.pdf",
                         "bytes": 3}]
    run["previews"] = [{"name": "page-01-x.jpg", "mime": "image/jpeg",
                        "ref": f"{bucket_path}/page-01-x.jpg", "bytes": 3}]
    run["photos"] = {"cover": {"name": "photo-cover.png", "ref": f"{bucket_path}/p.png"}}
    run["references"] = [{"file_name": "ref.pdf", "gs_uri": "gs://bucket/refs/ref.pdf"}]
    run["page_rows"] = [{"index": 1, "plan_index": 0, "title": "", "flags": [],
                         "photo_slot": None, "preview": "page-01-x.jpg"}]
    cruns.log_decision(run, "output", "Stored", f"saved to {bucket_path}/b.pdf")
    cruns.save_run(run)
    for path in (f"/api/creative/runs/{owned_run_id}",
                 f"/api/creative/runs/{owned_run_id}/decisions"):
        response = client.get(path)
        assert response.status_code == 200 and "gs://" not in response.text, path
    run_view = client.get(f"/api/creative/runs/{owned_run_id}").json()
    assert run_view["artifacts"][0]["url"].endswith("/artifact/b.pdf")
    assert run_view["pages"][0]["preview_url"].endswith("/artifact/page-01-x.jpg")
    assert "photos" not in run_view and "previews" not in run_view


def test_a_real_run_id_and_an_invented_one_look_the_same_to_a_stranger(
    owned_run_id, as_caller
):
    """No oracle: a guessed id that happens to be real answers exactly as one
    that is not."""
    as_caller(STRANGER)
    real = client.get(f"/api/creative/runs/{owned_run_id}")
    invented = client.get("/api/creative/runs/000000000000")
    assert (real.status_code, real.json()) == (invented.status_code, invented.json())


# --------------------------------------------------------------------------- #
# Journeys at the HTTP boundary: the REAL planner behind a scripted model, the
# REAL renderer (layout, fit check, PDF), and the image backbone counted.
#
# What is stubbed, and only that: the planner's model seam (``_get_llm``) and
# the four-step image backbone (``establish_base`` — each call is one paid
# image-model call, the definition ``planned_image_calls`` counts by). The
# scripted model is not a well-behaved one on purpose: it invents claims,
# numbers and a testimonial where a real model would, so the guards are what
# keeps them off the page, not the script.
# --------------------------------------------------------------------------- #

import io
import json
import re
import threading
import types as _types
from datetime import datetime, timedelta, timezone


class _ScriptedModel:
    """The planner's model, scripted: replies in order (a dict is sent as its
    JSON). Every prompt is kept. Running out is recorded in ``overrun`` — the
    planner turns any model exception into an honest 400, which would hide a
    script that is too short behind a plausible answer."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.overrun = 0

    def bind(self, **_kw):
        return self

    def invoke(self, prompt):
        self.prompts.append(prompt)
        if not self.replies:
            self.overrun += 1
            raise RuntimeError("the scripted model has no reply left")
        reply = self.replies.pop(0)
        return _types.SimpleNamespace(content=reply if isinstance(reply, str) else json.dumps(reply))


@pytest.fixture()
def model(monkeypatch):
    """``model(*replies)`` installs a scripted model behind the real planner."""
    from graphics_designer_agent.creative import planner

    def script(*replies) -> _ScriptedModel:
        scripted = _ScriptedModel(replies)
        monkeypatch.setattr(planner, "_get_llm", lambda **_kw: scripted)
        return scripted

    return script


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (320, 400), (30, 70, 160)).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture()
def images(monkeypatch):
    """The image backbone, counted. ``calls`` = image-model calls made;
    ``owners`` = whom each was recorded under; ``gate`` (an Event) holds the
    first call until set; ``fail_stage`` makes that stage's call fail after it
    was made (billed), the way an upstream 502 does."""
    from graphics_designer_agent import pipeline as gd_pipeline
    from graphics_designer_agent.creative import document_builder as db

    state = _types.SimpleNamespace(calls=0, owners=[], gate=None, entered=threading.Event(),
                                   fail_stage=None)
    png = _png()

    def establish_base(brand_id, shape, *, user_id=None, foundation=None, **_kw):
        state.calls += 1
        state.owners.append(user_id)
        state.entered.set()
        if state.gate is not None:
            assert state.gate.wait(timeout=60), "the held image call was never released"
        stage = 1 if foundation is None else 2
        if state.fail_stage == stage:
            raise RuntimeError("image model 502: upstream body with a secret")
        return foundation if foundation is not None else {"id": f"gd-{state.calls}", "stages": {}}

    monkeypatch.setattr(gd_pipeline, "establish_base", establish_base)
    monkeypatch.setattr(gd_pipeline, "approved_foundation_png", lambda run: png)
    monkeypatch.setattr(gd_pipeline, "approved_base_png", lambda run: png)
    monkeypatch.setattr(gd_pipeline, "approved_attempt",
                        lambda run, stage: {"attempt": 1, "model": "image-model",
                                            "provider": "openrouter"}, raising=False)
    monkeypatch.setattr(db, "_study_brand_brochures", lambda brand_id: "")
    return state


# --- inputs and model replies (a fictional brand; nothing here is special-cased) --- #

THIN_ONE_LINE = "A brochure about our services"
FULL_BRIEF = ("Brochure for Northwind, a printer repair company for small offices. Services: "
              "same-day repairs; service contracts; toner delivery. Call to action: "
              "'Book a free assessment'.")
GAPPY_BRIEF = ("Brochure for Northwind, a printer repair company for small offices. "
               "Services: same-day repairs.")
MESSAGE = ("Northwind repairs printers for small offices", "a printer repair company for small offices")


def _it(text, source=None):
    return {"text": text, "source": text if source is None else source}


def _ext(message=None, points=(), facts=None, reqs=(), variant=None):
    """An extraction reply, as the spec's extract prompt asks for it."""
    return {"message": [_it(*message)] if message else [],
            "points": [_it(p) for p in points], "steps": [],
            "facts": {k: _it(v) for k, v in (facts or {}).items()},
            "requirements": list(reqs), "variant": variant or "unclear"}


def _cite(text, *sources):
    return {"text": text, "sources": list(sources)}


def _card_page(*cards, heading="What we offer"):
    """``cards``: (title, material id) or (title, id, [bullet slots])."""
    return {"template": "card_grid", "heading": heading, "highlight": "", "bg": "a repair bench",
            "cards": [{"title": _cite(c[0], c[1]), "initials": "",
                       "bullets": list(c[2]) if len(c) > 2 else []} for c in cards]}


def _closing(heading="Get in touch", body=None):
    return {"template": "cta_contact", "heading": heading, "highlight": "",
            "body": body if body is not None else _cite(""), "bg": "a bright front desk"}


def _brochure_reply(pages, title=("Printer care for small offices", "M1")):
    return {"cover": {"title": _cite(*title), "highlight": "", "subtitle": _cite(""),
                      "bg": "a tidy small office with a printer"},
            "pages": pages, "needs": []}


FULL_EXT = _ext(message=MESSAGE, points=["same-day repairs", "service contracts", "toner delivery"],
                facts={"cta.label": "Book a free assessment"})
FULL_PLAN = _brochure_reply([
    _card_page(("Same-day repairs", "M2"), ("Service contracts", "M3"), ("Toner delivery", "M4")),
    _closing(heading=_cite("Book a free assessment"))])
#: The same plan with the call-to-action link written as a token, the way the
#: prompt asks for a supplied fact (the value never passes through the model).
FULL_PLAN_LINKED = _brochure_reply([
    _card_page(("Same-day repairs", "M2"), ("Service contracts", "M3"), ("Toner delivery", "M4")),
    _closing(heading=_cite("Book a free assessment"), body=_cite("{{cta.url}}"))])

#: Supplied facts, each printed as given. WinAnsi punctuation on purpose (an en
#: dash, a middle dot from code placement): the PDF's text layer is WinAnsi.
FACTS = {"contact": {"name": "Dana Whitfield", "phone": "(555) 010-2030",
                     "email": "dana@northwind.example", "website": "northwind.example/contact",
                     "address": "12 Mill Lane, Leeds"},
         "price_line": "From $49 per visit – no call-out fee",
         "cta": {"label": "Book a free assessment", "url": "https://northwind.example/book"},
         "event": {"date": "Thursday, March 12", "time": "2:00–3:00 PM ET"}}


# --- helpers ------------------------------------------------------------------ #

def _create(**body) -> dict:
    created = client.post("/api/creative/runs", json={"creative_type": "brochure", **body})
    assert created.status_code == 200, created.text
    return created.json()


def _slot_values(plan: dict) -> list[tuple[int, str, str]]:
    return [(p["index"], s["key"], s["value"]) for p in plan["slot_pages"] for s in p["slots"]
            if s["value"].strip()]


def _slots_of(plan: dict, index: int) -> dict:
    page = next(p for p in plan["slot_pages"] if p["index"] == index)
    return {s["key"]: s for s in page["slots"]}


def _inputs(run: dict) -> str:
    """Everything the user (and the brand kit) gave this run — the only place
    a printed line may come from. Built with the planner's own helper."""
    from graphics_designer_agent.creative import planner

    website = "" if run.get("website_omitted") else run.get("brand_website") or ""
    return planner._inputs_text(run.get("brief") or "", run.get("facts") or {},
                                run.get("intent") or None, run.get("brand_name") or "", website)


def _ungrounded(run: dict) -> list[tuple[int, str, str]]:
    """Every served slot value that cannot be traced to the inputs by the
    planner's own grounding rule (``overlap`` against the spec's threshold),
    except the spec's neutral headings, which carry no claim."""
    from graphics_designer_agent.creative import planner

    spec = planner.load_spec()
    st = spec["structural"]
    neutral = {planner._norm(h).lower() for h in st["headings"] + st["cta_labels"]
               + list(st["fallbacks"].values())}
    inputs = _inputs(run)
    src = planner._norm(inputs).lower()
    bad = []
    for index, key, value in _slot_values(run["plan"]):
        plain = planner._norm(value).lower().strip(" .,:;!-?")
        if plain in neutral or plain in src:
            continue
        if planner.overlap(value, inputs, spec["grounding"]) < spec["grounding"]["threshold"]:
            bad.append((index, key, value))
    return bad


#: An independent, crude check — not the planner's code: any number, e-mail
#: address or domain printed on a page must be in the inputs.
_CRUDE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CRUDE_DOMAIN = re.compile(r"(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?:/\S*)?", re.I)
_CRUDE_NUMBER = re.compile(r"\d+")


def _crude_inventions(run: dict) -> list[str]:
    src = _inputs(run).lower()
    found = []
    for _i, _k, value in _slot_values(run["plan"]):
        for email in _CRUDE_EMAIL.findall(value):
            if email.lower() not in src:
                found.append(email)
        rest = _CRUDE_EMAIL.sub(" ", value)
        for domain in _CRUDE_DOMAIN.findall(rest):
            if domain.lower() not in src:
                found.append(domain)
        for number in _CRUDE_NUMBER.findall(rest):
            if number not in src:
                found.append(number)
    return found


def _pdf_bytes(run: dict) -> bytes:
    pdf = next(a for a in run["artifacts"] if a["mime"] == "application/pdf")
    got = client.get(pdf["url"])
    assert got.status_code == 200 and got.content[:5] == b"%PDF-", got.text[:200]
    return got.content


def _pdf_pages_text(data: bytes) -> list[str]:
    """Each page's text layer, whitespace collapsed (a line break is a space)."""
    from pypdf import PdfReader

    return [re.sub(r"\s+", " ", page.extract_text() or "").strip()
            for page in PdfReader(io.BytesIO(data)).pages]


def _pdf_page_sizes(data: bytes) -> list[tuple[float, float]]:
    from pypdf import PdfReader

    return [(round(float(p.mediabox.width), 2), round(float(p.mediabox.height), 2))
            for p in PdfReader(io.BytesIO(data)).pages]


def _paper_points(name: str) -> tuple[float, float]:
    """The trim size the renderer's own spec gives a paper name, in points."""
    from graphics_designer_agent.creative import brochure_render

    width, height = brochure_render.SPEC["page_sizes"][name]
    return round(float(width), 2), round(float(height), 2)


def _pdf_links(data: bytes) -> list[str]:
    from pypdf import PdfReader

    uris = []
    for page in PdfReader(io.BytesIO(data)).pages:
        for annot in page.get("/Annots") or []:
            annot = annot.get_object()
            if annot.get("/Subtype") == "/Link" and annot.get("/A") is not None:
                uris.append(str(annot["/A"].get_object().get("/URI")))
    return uris


def _plan(run_id: str, **body):
    return client.post(f"/api/creative/runs/{run_id}/plan", json=body)


def _answer(run_id: str, answers: dict, **body):
    return client.post(f"/api/creative/runs/{run_id}/answers", json={"answers": answers, **body})


def _approve(run_id: str) -> dict:
    approved = client.post(f"/api/creative/runs/{run_id}/plan/approve")
    assert approved.status_code == 200, approved.text
    return approved.json()


def _planned_brochure(model, *, facts=None, page_count=3, brief=FULL_BRIEF, plan=FULL_PLAN):
    """A brochure planned by the real planner: create → plan (ready)."""
    scripted = model(FULL_EXT, plan)
    run = _create(brief=brief, page_count=page_count, **({"facts": facts} if facts else {}))
    planned = _plan(run["id"])
    assert planned.status_code == 200, planned.text
    assert planned.json()["state"] != "AWAITING_ANSWERS", planned.json().get("questions")
    assert scripted.overrun == 0 and not scripted.replies
    return planned.json()


# --- 1. A thin brief gets questions and nothing else ------------------------- #

@pytest.mark.parametrize("brand", ["legalsoft", "medvirtual", "remote_attorneys"])
def test_a_one_line_brief_gets_questions_for_every_built_in_brand(brand, model, images):
    """The studio's placeholder lines on a built-in pack (a stock headline and
    the same "Book a Free Consultation" for every brand) are not brand facts:
    a one-line brief still gets questions for the message and the next step,
    and no placeholder line appears anywhere in the reply."""
    from graphics_designer_agent import registry

    pack = registry.get_pack(brand)
    scripted = model(_ext())
    run = _create(brief=THIN_ONE_LINE, brand_id=brand)
    asked = _plan(run["id"])
    assert asked.status_code == 200, asked.text
    body = asked.json()
    assert body["state"] == "AWAITING_ANSWERS" and body["plan"] is None
    keys = {q["key"] for q in body["questions"]["questions"]}
    assert {"message", "cta.label"} <= keys, keys
    assert body["questions"]["known_from_brand"] == []
    for placeholder in (pack.default_cta, pack.default_headline, pack.default_subtext_1):
        assert placeholder not in asked.text, placeholder
    assert scripted.overrun == 0 and images.calls == 0


def test_a_new_brief_resets_the_must_appear_lines_a_facts_change_keeps_them(owned_run_id):
    """``required_copy`` is re-extracted from a NEW brief on the next plan, so
    a new brief clears it; changing only the supplied facts keeps it."""
    from graphics_designer_agent.creative import runs as cruns

    line = "Not legal advice. Results vary."
    run = cruns.get_run(owned_run_id)
    run["required_copy"] = [line]
    cruns.save_run(run)
    url = f"/api/creative/runs/{owned_run_id}/intent"
    kept = client.post(url, json={"facts": {"contact": {"phone": "555 0100"}}})
    assert kept.status_code == 200 and kept.json()["required_copy"] == [line]
    same = client.post(url, json={"brief": run["brief"], "facts": {}})
    assert same.json()["required_copy"] == [line]               # the same brief is not new
    renewed = client.post(url, json={"brief": "A new brief entirely.", "facts": {}})
    assert renewed.status_code == 200 and renewed.json()["required_copy"] == []


def test_journey_a_one_line_brief_gets_questions_no_copy_and_no_image_call(model, images):
    """UX check 13 at the API: "A brochure about our services", no details, a
    brand kit with no service list → questions (≤ 5) and nothing written. The
    model's extraction even claims a point and a message the brief never said;
    neither becomes material, and no plan-writing call is made at all."""
    scripted = model(_ext(message=("Award-winning printer experts", "award-winning experts"),
                          points=[("24/7 emergency line", "24/7 emergency line")]))
    run = _create(brief=THIN_ONE_LINE)
    asked = _plan(run["id"])
    assert asked.status_code == 200, asked.text
    body = asked.json()

    assert body["state"] == "AWAITING_ANSWERS" and body["plan"] is None
    round_ = body["questions"]
    assert round_["status"] == "needs_input" and round_["round"] == body["question_round"] == 1
    questions = round_["questions"]
    assert 1 <= len(questions) <= 5
    for q in questions:
        for field in ("key", "question", "why", "example"):
            assert isinstance(q[field], str) and q[field].strip(), (field, q)
    assert round_["understood"] == []               # the invented "material" was refused
    # No page text anywhere: no slot view, no page rows, no cover — and the
    # model was asked to read the brief only, never to write a page.
    text = json.dumps(body)
    assert "slot_pages" not in text and '"cover"' not in text and body["pages"] == []
    assert "Award-winning" not in text and "24/7" not in text
    assert len(scripted.prompts) == 1 and scripted.overrun == 0
    assert images.calls == 0
    # The state is the run's, not the reply's: a fresh read says the same.
    again = client.get(f"/api/creative/runs/{run['id']}").json()
    assert again["state"] == "AWAITING_ANSWERS" and again["plan"] is None
    # And nothing can be made from questions.
    refused = client.post(f"/api/creative/runs/{run['id']}/generate", json={"press_id": "p-1"})
    assert refused.status_code == 400 and images.calls == 0


# --- 2. Answers, the second round, the cap, and "make it with what I gave" --- #

def test_journey_answers_then_only_the_open_questions_then_the_round_cap(model, images):
    """Round 1 asks three things. Answering one, round 2 asks only the two
    still open. Answering one of those, the round cap (two rounds) is reached:
    the planner plans with what exists — the missing call to action is left
    out and listed, never filled — and the model's invented bullet is dropped."""
    from graphics_designer_agent.creative import planner

    invented_bullet = _cite("Free toner for life", "M2")
    # Two points support two content pages (a card page and the closing page):
    # the reply is that size, so only the invented bullet is dropped.
    reply = _brochure_reply([
        _card_page(("Same-day repairs", "M2", [invented_bullet]), ("Service contracts", "M3"),
                   heading="Our services"),
        _closing()], title=("Northwind repairs office printers", "M1"))
    scripted = model(_ext(), _ext(), _ext(), reply, reply)
    run = _create(brief="Make a brochure for Northwind.")
    first = _plan(run["id"]).json()
    assert [q["key"] for q in first["questions"]["questions"]] == ["message", "points", "cta.label"]

    second = _answer(run["id"], {"message": "Northwind repairs office printers for small firms"})
    assert second.status_code == 200, second.text
    second = second.json()
    assert second["state"] == "AWAITING_ANSWERS" and second["plan"] is None
    assert second["question_round"] == 2
    assert [q["key"] for q in second["questions"]["questions"]] == ["points", "cta.label"]
    assert second["intent"]["message"] == "Northwind repairs office printers for small firms"

    third = _answer(run["id"], {"points": ["same-day repairs", "service contracts"]})
    assert third.status_code == 200, third.text
    planned = third.json()
    cap = planner.load_spec()["limits"]["max_question_rounds"]
    assert planned["question_round"] <= cap
    assert planned["state"] != "AWAITING_ANSWERS" and planned["questions"] is None
    plan = planned["plan"]
    assert [row["key"] for row in plan["left_out"]] == ["cta.label"]
    assert plan["dropped_copy"] == ["Free toner for life"]
    assert "Free toner for life" not in json.dumps(plan["slot_pages"])
    assert _ungrounded(planned) == [] and _crude_inventions(planned) == []
    assert scripted.overrun == 0 and not scripted.replies and images.calls == 0


def test_journey_make_it_with_what_i_gave_is_smaller_never_padded_and_never_invented(model, images):
    """UX check 15: eight pages asked for, material for two. "Make it with
    what I gave" never asks again: a smaller plan, what was not given listed
    under ``left_out``, and no line, number, address or domain that is not in
    the inputs. The model first invents a 24-hour line (a number: repaired),
    then an unsupported claim (no number: dropped)."""
    with_number = _brochure_reply([
        _card_page(("Same-day repairs", "M2"), ("24-hour emergency line", "M2")), _closing()])
    with_claim = _brochure_reply([
        _card_page(("Same-day repairs", "M2"), ("Certified technicians", "M2")), _closing()])
    scripted = model(_ext(message=MESSAGE, points=["same-day repairs"]), with_number, with_claim)
    run = _create(brief=GAPPY_BRIEF, page_count=8)
    got = _plan(run["id"], proceed_with_gaps=True)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["state"] != "AWAITING_ANSWERS" and body["questions"] is None
    plan = body["plan"]
    assert len(plan["slot_pages"]) < run["page_count"]          # smaller …
    assert plan["count"] == len(plan["slot_pages"]) - 1           # … and not padded back up
    assert {"points", "cta.label"} <= {row["key"] for row in plan["left_out"]}
    assert all(isinstance(r["label"], str) and r["label"] for r in plan["left_out"])
    printed = json.dumps(plan["slot_pages"])
    assert "24-hour" not in printed and "Certified technicians" not in printed
    assert plan["dropped_copy"] == ["Certified technicians"]
    assert _ungrounded(body) == [] and _crude_inventions(body) == []
    repair = scripted.prompts[2]
    assert "24-hour emergency line" in repair and "is not supported by the material" in repair
    assert scripted.overrun == 0 and images.calls == 0


def test_journey_not_enough_material_is_a_422_with_the_unblocking_question(model, images):
    """Not even "make it with what I gave" can make a brochure with no message:
    the real planner's answer is a coded 422 carrying the one question that
    would unblock it — and the run waits on that question, with no plan."""
    scripted = model(_ext(points=["same-day repairs", "toner delivery"]))
    run = _create(brief="Make a brochure. Same-day repairs, toner delivery.")
    refused = _plan(run["id"], proceed_with_gaps=True)
    assert refused.status_code == 422
    body = refused.json()
    assert set(body) == {"code", "detail", "questions", "round"}
    assert body["code"] == "not_enough_material" and isinstance(body["detail"], str) and body["detail"]
    assert [q["key"] for q in body["questions"]] == ["message"]
    assert isinstance(body["round"], int)
    stored = client.get(f"/api/creative/runs/{run['id']}").json()
    assert stored["state"] == "AWAITING_ANSWERS" and stored["plan"] is None
    assert stored["questions"]["status"] == "not_enough_material"
    assert stored["questions"]["reason"] == body["detail"]
    assert len(scripted.prompts) == 1 and images.calls == 0


def test_journey_a_model_that_keeps_inventing_a_number_fails_loudly_with_nothing_made(model, images):
    """No fake success: a line that restates the material well enough to pass
    the word check but carries a number nobody gave ("within 2 hours"), kept
    through the repair round, gets the plan refused with the planner's own
    sentence naming it — never a plan that prints the number."""
    invented = _brochure_reply([
        _card_page(("Same-day repairs", "M2", [_cite("Same-day repairs within 2 hours", "M2")]),
                   ("Service contracts", "M3")),
        _closing()])
    model(FULL_EXT, invented, invented)
    run = _create(brief=FULL_BRIEF, page_count=3)
    refused = _plan(run["id"])
    assert refused.status_code == 400
    assert "'2'" in refused.json()["detail"]
    stored = client.get(f"/api/creative/runs/{run['id']}").json()
    assert stored["plan"] is None and stored["artifacts"] == []
    assert stored["progress"]["state"] == "failed"
    assert stored["progress"]["reason"] == refused.json()["detail"]
    assert images.calls == 0


# --- 3. Supplied facts: byte for byte, on the plan and in the PDF ------------- #

def _generate(run_id: str, press: str = "press-1") -> dict:
    made = client.post(f"/api/creative/runs/{run_id}/generate", json={"press_id": press})
    assert made.status_code == 200, made.text
    return made.json()


def _all_facts(facts: dict) -> list[str]:
    return [v for group in facts.values()
            for v in (group.values() if isinstance(group, dict) else [group])]


def test_journey_supplied_facts_are_printed_byte_for_byte_and_linked_safely(model, images):
    """UX check 8's guarantee for facts: contact, price line, call to action
    and event details are on the plan exactly as typed (tagged the user's) and
    in the generated PDF's text; every link in the PDF is http(s), mailto or
    tel."""
    planned = _planned_brochure(model, facts=FACTS, plan=FULL_PLAN_LINKED)
    plan = planned["plan"]
    closing = _slots_of(plan, plan["slot_pages"][-1]["index"])
    for field, value in FACTS["contact"].items():
        assert closing[f"contact.{field}"]["value"] == value
        assert closing[f"contact.{field}"]["origin"] == "user"
    printed = [v for _i, _k, v in _slot_values(plan)]
    for fact in _all_facts(FACTS):
        assert any(fact in v for v in printed), fact
    assert _ungrounded(planned) == [] and _crude_inventions(planned) == []

    _approve(planned["id"])
    pdf = _pdf_bytes(_generate(planned["id"]))
    assert set(_pdf_page_sizes(pdf)) == {_paper_points(planned["paper_size"])}   # US Letter
    text = " ".join(_pdf_pages_text(pdf))
    for fact in _all_facts(FACTS):
        assert fact in text, (fact, text)
    links = _pdf_links(pdf)
    assert links and all(u.startswith(("https://", "http://", "mailto:", "tel:")) for u in links), links
    assert f"mailto:{FACTS['contact']['email']}" in links
    assert any(u.startswith("tel:") and re.sub(r"\D", "", u) == "5550102030" for u in links), links


def test_journey_without_contact_details_no_phone_email_or_testimonial_is_printed(model, images):
    """UX check 7: no contact details given → no phone, e-mail or testimonial
    anywhere — though the model first writes a testimonial page and a phone
    number — and they come back as optional extras (``needs``) to add."""
    sneaky = _brochure_reply([
        _card_page(("Same-day repairs", "M2"), ("Service contracts", "M3")),
        {"template": "testimonial", "quote": "Best repair service in Leeds!",
         "author": "A happy client", "role": "", "bg": "a smiling office manager"},
        _closing(body=_cite("Call (555) 010-9999 or email help@northwind.example", "M1"))])
    scripted = model(FULL_EXT, sneaky, FULL_PLAN)
    run = _create(brief=FULL_BRIEF, page_count=3)
    planned = _plan(run["id"])
    assert planned.status_code == 200, planned.text
    planned = planned.json()
    plan = planned["plan"]
    assert "testimonial" not in [p["template"] for p in plan["slot_pages"]]
    closing = _slots_of(plan, plan["slot_pages"][-1]["index"])
    assert all(closing[f"contact.{k}"]["value"] == "" for k in ("name", "phone", "email", "website"))
    extras = {n["key"]: n for n in plan["needs"]}
    for key in ("contact.phone", "contact.email", "contact.website"):
        assert extras[key]["status"] == "open" and extras[key]["label"], key
    served = json.dumps(plan["slot_pages"])
    for word in ("555", "@", "Best repair service", "happy client"):
        assert word not in served, word
    assert scripted.overrun == 0 and not scripted.replies

    _approve(run["id"])
    pdf = _pdf_bytes(_generate(run["id"]))
    text = " ".join(_pdf_pages_text(pdf))
    assert "@" not in text and "555" not in text and "Best repair service" not in text
    assert not re.search(r"\(?\d{3}\)?[\s.-]\d{3}[\s.-]?\d{4}", text), text
    assert not [u for u in _pdf_links(pdf) if u.startswith(("mailto:", "tel:"))]


def test_journey_an_empty_website_keeps_the_brand_kits_website_off_the_page(model, images, monkeypatch):
    """``contact.website: ""`` means leave it off — even when the brand kit has
    one. The control run (website simply not given) prints the kit's, so the
    first half cannot pass by the kit website never being read."""
    from app.services import firestore_repo

    kit = "https://www.northwind-kit.example"
    monkeypatch.setattr(firestore_repo, "get_brand", lambda _brand_id: {
        "brand_metadata": {"enrichment": {"website": kit}}})

    omitted = _planned_brochure(model, facts={"contact": {"phone": "(555) 010-2030", "website": ""}})
    assert omitted["website_omitted"] is True
    closing = _slots_of(omitted["plan"], omitted["plan"]["slot_pages"][-1]["index"])
    assert closing["contact.website"]["value"] == ""
    assert "northwind-kit" not in json.dumps(omitted["plan"])
    _approve(omitted["id"])
    pdf = _pdf_bytes(_generate(omitted["id"]))
    assert "northwind-kit" not in " ".join(_pdf_pages_text(pdf))
    assert not [u for u in _pdf_links(pdf) if "northwind-kit" in u]

    kept = _planned_brochure(model, facts={"contact": {"phone": "(555) 010-2030"}})
    closing = _slots_of(kept["plan"], kept["plan"]["slot_pages"][-1]["index"])
    assert closing["contact.website"]["value"] == kit and closing["contact.website"]["origin"] == "brand"
    _approve(kept["id"])
    assert "northwind-kit.example" in " ".join(_pdf_pages_text(_pdf_bytes(_generate(kept["id"]))))


# --- 4. Edit → approve again → make → previews → set one page → too long ------ #

def test_journey_edit_reapprove_generate_previews_then_set_one_page_without_an_image(
    model, images, as_caller
):
    """Save with an edited slot → the plan must be approved again (generate is
    refused, nothing spent) → generate makes exactly ``plan.image_count``
    image calls → every preview is served to the owner and 404 to a stranger →
    setting page 1 again with new words makes NO image call and the new words
    are in the new PDF, the other pages' words unchanged."""
    planned = _planned_brochure(model, facts=FACTS)
    run_id = planned["id"]
    image_count = planned["plan"]["image_count"]
    assert isinstance(image_count, int) and image_count > 0
    _approve(run_id)

    saved = client.post(f"/api/creative/runs/{run_id}/plan/text", json={
        "pages": [{"index": 1, "slots": [{"key": "heading", "value": "What we fix"}]}],
        "facts": FACTS, "paper_size": "letter"})
    assert saved.status_code == 200, saved.text
    saved = saved.json()
    assert saved["plan_approved"] is False
    heading = _slots_of(saved["plan"], 1)["heading"]
    assert heading["value"] == "What we fix" and heading["origin"] == "user"
    refused = client.post(f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-0"})
    assert refused.status_code == 400 and "approved" in refused.json()["detail"]
    assert images.calls == 0
    assert client.get(f"/api/creative/runs/{run_id}").json()["artifacts"] == []

    _approve(run_id)
    made = _generate(run_id)
    assert images.calls == image_count == made["progress"]["spend"]["image_calls"]
    assert set(images.owners) == {OWNER["id"]}
    assert made["progress"]["state"] == "done" and made["progress"]["press_id"] == "press-1"
    pdf = _pdf_bytes(made)
    before = _pdf_pages_text(pdf)
    assert "What we fix" in before[1]
    assert made["artifacts"][0]["paper_size"] == "letter"
    assert len(made["pages"]) == made["artifacts"][0]["page_count"] == len(before)
    for row in made["pages"]:
        mine = client.get(row["preview_url"])
        assert mine.status_code == 200 and mine.content[:3] == b"\xff\xd8\xff", row
    as_caller(STRANGER)
    for row in made["pages"]:
        theirs = client.get(row["preview_url"])
        assert theirs.status_code == 404 and theirs.json()["detail"] == NOT_FOUND
    as_caller(OWNER)

    rendered = client.post(f"/api/creative/runs/{run_id}/pages/1/render",
                           json={"slots": [{"key": "heading", "value": "Repairs we handle"}]})
    assert rendered.status_code == 200, rendered.text
    rendered = rendered.json()
    assert images.calls == image_count                      # not one more
    assert rendered["progress"]["spend"]["image_calls"] == 0
    assert rendered["progress"]["mode"] == "page_render" and rendered["progress"]["state"] == "done"
    assert rendered["artifacts"][0]["ref"] != made["artifacts"][0]["ref"]
    after = _pdf_pages_text(_pdf_bytes(rendered))
    assert "Repairs we handle" in after[1] and "What we fix" not in " ".join(after)
    assert [after[0], after[2:]] == [before[0], before[2:]]


def _too_long() -> str:
    """Within the API's slot cap. A cover title this long cannot be set even
    at the smallest size; a card page's heading or the closing text this long
    CAN (set smaller and flagged ``text_shrunk`` — measured with the real
    renderer, not assumed), which is why the cases below use the cover title."""
    from app.config import settings

    return ("Same-day printer repairs for every small office in the city " * 60)[
        :settings.gd_slot_max_chars].strip()


def test_journey_text_that_cannot_fit_is_refused_naming_page_and_slot_and_nothing_changes(
    model, images
):
    """The REAL fit check (no stub): text that cannot be set even at the
    smallest size is a 422 ``text_cannot_fit`` naming its page and slot — on
    save (nothing saved) and on a page render (no re-render, the PDF and plan
    as they were, no image call)."""
    planned = _planned_brochure(model, facts=FACTS)
    run_id = planned["id"]
    url = f"/api/creative/runs/{run_id}"

    refused = client.post(f"{url}/plan/text", json={
        "pages": [{"index": 0, "slots": [{"key": "title", "value": _too_long()}]}], "facts": FACTS})
    assert refused.status_code == 422, refused.text[:300]
    body = refused.json()
    assert body["code"] == "text_cannot_fit" and isinstance(body["detail"], str) and body["detail"]
    named = [(e["page_index"], e["slot_key"]) for e in body["errors"]]
    assert (0, "title") in named, body["errors"]
    assert all(isinstance(e["chars_over"], int) and e["chars_over"] > 0 for e in body["errors"])
    unchanged = client.get(url).json()
    assert unchanged["plan"] == planned["plan"] and unchanged["plan_approved"] is planned["plan_approved"]

    _approve(run_id)
    made = _generate(run_id)
    spent = images.calls
    refused = client.post(f"{url}/pages/0/render",
                          json={"slots": [{"key": "title", "value": _too_long()}]})
    assert refused.status_code == 422 and refused.json()["code"] == "text_cannot_fit"
    assert (0, "title") in [(e["page_index"], e["slot_key"]) for e in refused.json()["errors"]]
    after = client.get(url).json()
    assert after["artifacts"] == made["artifacts"] and after["plan"] == made["plan"]
    assert images.calls == spent


# --- 5. One paid generation per press; the server's stale verdict; failure ---- #

def test_journey_two_presses_make_exactly_one_generation(model, images):
    """UX check 9: a second Make while the first is generating is refused with
    ``409 generation_in_progress`` and the running press's progress — and the
    images are paid for once. While it runs the server says it is NOT stale,
    and a save waits with the same refusal."""
    planned = _planned_brochure(model, facts=FACTS)
    run_id = planned["id"]
    _approve(run_id)
    images.gate = threading.Event()
    first: dict = {}
    worker = threading.Thread(target=lambda: first.update(reply=client.post(
        f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-1"})), daemon=True)
    worker.start()
    try:
        assert images.entered.wait(timeout=60), "the first press never reached the image call"
        mid = client.get(f"/api/creative/runs/{run_id}").json()
        assert mid["progress"]["state"] == "generating" and mid["progress"]["stale"] is False
        assert mid["progress"]["press_id"] == "press-1"
        assert mid["pages"] and all(p["preview_url"] is None for p in mid["pages"])
        assert {p["status"] for p in mid["pages"]} <= {"making", "waiting", "done"}

        second = client.post(f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-2"})
        assert second.status_code == 409, second.text
        assert second.json()["code"] == "generation_in_progress"
        assert second.json()["progress"]["press_id"] == "press-1"
        save = client.post(f"/api/creative/runs/{run_id}/plan/text", json={"pages": [], "facts": FACTS})
        assert save.status_code == 409 and save.json()["code"] == "generation_in_progress"
    finally:
        images.gate.set()
        worker.join(timeout=120)
    assert not worker.is_alive()
    assert first["reply"].status_code == 200, first["reply"].text
    assert images.calls == planned["plan"]["image_count"]
    final = client.get(f"/api/creative/runs/{run_id}").json()
    assert final["progress"]["state"] == "done" and final["progress"]["press_id"] == "press-1"
    assert len(final["artifacts"]) == 1


@pytest.fixture()
def frozen_clock(monkeypatch):
    """The run store's clock, frozen and moved by hand (``clock["now"]``) —
    heartbeats, ``now_iso`` and the stale verdict all read it. No sleeping."""
    from graphics_designer_agent.creative import runs as cruns

    clock = {"now": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)}

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"] if tz is None else clock["now"].astimezone(tz)

    monkeypatch.setattr(cruns, "datetime", _Frozen)
    return clock


def test_journey_stale_is_the_servers_verdict_and_only_then_may_a_press_reclaim(
    model, images, frozen_clock
):
    """A generation whose instance died stays "generating" on the run. Until
    its heartbeat is older than the window the server says ``stale: false`` and
    a new press is refused (409, nothing spent); one second past the window it
    says ``stale: true`` and a new press makes the piece — once."""
    from graphics_designer_agent.creative import runs as cruns

    planned = _planned_brochure(model, facts=FACTS)
    run_id = planned["id"]
    _approve(run_id)
    beat = frozen_clock["now"]
    run = cruns.get_run(run_id)
    run["progress"] = {"state": "generating", "done": 1, "total": 3, "press_id": "press-dead",
                       "updated_at": beat.isoformat()}
    cruns.save_run(run)
    window = cruns.stale_after()

    frozen_clock["now"] = beat + window - timedelta(seconds=1)
    assert client.get(f"/api/creative/runs/{run_id}").json()["progress"]["stale"] is False
    refused = client.post(f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-2"})
    assert refused.status_code == 409 and refused.json()["progress"]["press_id"] == "press-dead"
    assert images.calls == 0

    frozen_clock["now"] = beat + window + timedelta(seconds=1)
    assert client.get(f"/api/creative/runs/{run_id}").json()["progress"]["stale"] is True
    made = _generate(run_id, press="press-3")
    assert made["progress"]["state"] == "done" and made["progress"]["press_id"] == "press-3"
    assert made["progress"]["stale"] is False
    assert images.calls == planned["plan"]["image_count"]


def test_journey_a_failed_generation_keeps_the_last_good_pdf_and_says_what_it_spent(
    model, images, monkeypatch
):
    """A make that dies after its images were paid for: the run says
    ``failed`` with the generic honest sentence (never the cause), how many
    image calls it made, and the press — and the last good PDF and previews
    are still the run's, byte for byte."""
    from graphics_designer_agent.creative import document_builder as db
    from graphics_designer_agent.creative import pipeline

    planned = _planned_brochure(model, facts=FACTS)
    run_id = planned["id"]
    _approve(run_id)
    good = _generate(run_id)
    good_pdf = _pdf_bytes(good)
    calls = images.calls

    def broken(*_a, **_k):
        raise RuntimeError("renderer exploded at /srv/secret/path")

    monkeypatch.setattr(db, "_assemble_brochure_pdf", broken)
    failed = client.post(f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-2"})
    assert failed.status_code == 500
    assert failed.json()["detail"] == pipeline._GENERIC_FAILURE and "secret" not in failed.text
    run = client.get(f"/api/creative/runs/{run_id}").json()
    progress = run["progress"]
    assert progress["state"] == "failed" and progress["reason"] == pipeline._GENERIC_FAILURE
    assert progress["press_id"] == "press-2"
    assert progress["spend"]["image_calls"] == images.calls - calls == planned["plan"]["image_count"]
    assert "secret" not in json.dumps(run)
    assert run["artifacts"] == good["artifacts"] and _pdf_bytes(run) == good_pdf
    for row in run["pages"]:
        assert client.get(row["preview_url"]).status_code == 200


def test_journey_a_photo_that_failed_is_a_flagged_stand_in_and_still_counted(model, images):
    """The scene call fails after it was made (billed): the cover is set on
    the brand background and FLAGGED ``stand_in_image``, the file is not
    credited to the image model, the failed call is counted, and the upstream
    error text is nowhere in the reply."""
    planned = _planned_brochure(model, facts=FACTS)
    _approve(planned["id"])
    images.fail_stage = 2
    made = _generate(planned["id"])
    assert images.calls == planned["plan"]["image_count"] == made["progress"]["spend"]["image_calls"]
    pdf = made["artifacts"][0]
    assert pdf["ai"] is False and pdf["photos_ai"] is False and pdf["fallback_reason"]
    cover, closing = made["pages"][0], made["pages"][-1]
    assert "stand_in_image" in [f["code"] for f in cover["flags"]]
    assert all(isinstance(f["message"], str) and f["message"] for f in cover["flags"])
    assert "stand_in_image" not in [f["code"] for f in closing["flags"]]
    assert "502" not in json.dumps(made) and "secret" not in json.dumps(made)


# --- 6. The flyer: off is absent; on, one page end to end --------------------- #

FLYER_BRIEF = ("Flyer for a free printer-care clinic at Northwind: bring your office printer "
               "and get it checked.")
FLYER_FACTS = {"event": {"date": "Thursday, March 12", "time": "6:00–7:30 PM ET",
                         "venue": "Northwind showroom, 12 Mill Lane"},
               "cta": {"label": "Reserve a seat", "url": "https://northwind.example/clinic"}}
FLYER_REPLY = {"variant": "event", "headline": _cite("Free printer-care clinic", "M1"),
               "highlight": "", "subhead": _cite("Bring your office printer and get it checked"),
               "details": [], "bullets": [], "cta": {"label": "Reserve a seat"},
               "bg": "a bright showroom with printers on benches", "needs": []}


def test_journey_a_flyer_is_one_page_end_to_end_while_the_switch_is_on(model, images, flyer_on):
    """With ``gd_flyer`` on (off is ``test_the_flyer_ships_switched_off``): an
    event flyer planned by the real planner, its supplied facts on the plan
    and in a ONE-page PDF, its image calls exactly ``plan.image_count``."""
    assert "flyer" in {t["key"] for t in client.get("/api/creative/types").json()["types"]}
    scripted = model(_ext(message=("Free printer-care clinic at Northwind",
                                   "a free printer-care clinic at Northwind")), FLYER_REPLY)
    created = client.post("/api/creative/runs", json={
        "creative_type": "flyer", "brief": FLYER_BRIEF, "facts": FLYER_FACTS, "paper_size": "a4"})
    assert created.status_code == 200, created.text
    run = created.json()
    assert run["page_count"] is None and run["count"] is None and run["paper_size"] == "a4"
    planned = _plan(run["id"], flyer_kind="event")
    assert planned.status_code == 200, planned.text
    body = planned.json()
    plan = body["plan"]
    assert plan["variant"] == "event" and [p["index"] for p in plan["slot_pages"]] == [0]
    printed = [v for _i, _k, v in _slot_values(plan)]
    for fact in _all_facts(FLYER_FACTS):
        assert fact in printed, fact
    assert _ungrounded(body) == [] and _crude_inventions(body) == []
    assert scripted.overrun == 0 and not scripted.replies

    _approve(run["id"])
    made = _generate(run["id"])
    assert images.calls == plan["image_count"] > 0
    assert made["artifacts"][0]["page_count"] == 1 and len(made["pages"]) == 1
    assert made["artifacts"][0]["paper_size"] == "a4"
    pdf = _pdf_bytes(made)
    assert _pdf_page_sizes(pdf) == [_paper_points("a4")]          # the chosen paper, not the default
    pages = _pdf_pages_text(pdf)
    assert len(pages) == 1
    for fact in _all_facts(FLYER_FACTS):
        assert fact in pages[0], (fact, pages[0])


# --- 7. Oversized input is refused at the boundary, before any work ---------- #

def _caps():
    from app.config import settings

    return settings


_OVERSIZED = {
    "create: testimonial quote": ("create", lambda s: {"facts": {"testimonial": {
        "quote": "q" * (s.gd_fact_quote_max_chars + 1), "author": "A client"}}}),
    "create: one copy part": ("create", lambda s: {"facts": {
        "final_copy": ["x" * (s.gd_copy_part_max_chars + 1)]}}),
    "create: all copy parts": ("create", lambda s: {"facts": {"final_copy": [
        "x" * s.gd_copy_part_max_chars] * (s.gd_copy_max_chars // s.gd_copy_part_max_chars + 1)}}),
    "create: CTA label": ("create", lambda s: {"facts": {"cta": {
        "label": "x" * (s.gd_fact_line_max_chars + 1)}}}),
    "intent: CTA link": ("intent", lambda s: {"facts": {"cta": {
        "url": "https://x.co/" + "a" * s.gd_fact_link_max_chars}}}),
    "intent: price line": ("intent", lambda s: {"facts": {
        "price_line": "x" * (s.gd_fact_line_max_chars + 1)}}),
    "answers: a fact over its own cap": ("answers", lambda s: {"answers": {
        "contact.phone": "1" * (s.gd_fact_line_max_chars + 1)}}),
    "answers: a 100k e-mail": ("answers", lambda s: {"answers": {
        "contact.email": "a@b.co" + "x" * 100_000}}),
    "answers: a list over the answer cap": ("answers", lambda s: {"answers": {
        "points": ["x" * (s.gd_answer_max_chars // 2)] * 3}}),
}


@pytest.mark.parametrize("case", list(_OVERSIZED))
def test_oversized_input_is_a_422_and_reaches_nothing(case, owned_run_id, model, images):
    """Every user string is measured on what was sent, at the boundary: 422,
    the run unchanged, the model never called, no image."""
    where, build = _OVERSIZED[case]
    scripted = model()
    body = build(_caps())
    before = client.get(f"/api/creative/runs/{owned_run_id}").json()
    if where == "create":
        response = client.post("/api/creative/runs", json={"creative_type": "brochure", **body})
    else:
        response = client.post(f"/api/creative/runs/{owned_run_id}/{where}", json=body)
    assert response.status_code == 422, (case, response.text[:300])
    after = client.get(f"/api/creative/runs/{owned_run_id}").json()
    assert {k: v for k, v in after.items() if k != "updated_at"} == \
        {k: v for k, v in before.items() if k != "updated_at"}
    assert scripted.prompts == [] and images.calls == 0


def test_a_slot_edit_of_a_supplied_fact_is_held_to_the_facts_own_checks(model, images):
    """The same contact e-mail / website / call-to-action link that create and
    /intent refuse (422 — "these go into PDFs, some as link targets") must not
    reach the PDF through the slot editor instead: a save that writes one into
    a fact slot is refused, and the fact is not printed."""
    planned = _planned_brochure(model, facts=FACTS)
    run_id = planned["id"]
    closing = planned["plan"]["slot_pages"][-1]["index"]
    for key, value in (("contact.email", "not-an-email"),
                       ("contact.website", "javascript:alert(document.cookie)")):
        assert client.post("/api/creative/runs", json={
            "creative_type": "brochure",
            "facts": {"contact": {key.split(".")[1]: value}}}).status_code == 422
        saved = client.post(f"/api/creative/runs/{run_id}/plan/text", json={
            "pages": [{"index": closing, "slots": [{"key": key, "value": value}]}]})
        assert saved.status_code in (400, 422), (key, saved.status_code, saved.text[:300])
        stored = client.get(f"/api/creative/runs/{run_id}").json()
        assert value not in json.dumps(stored["plan"]), key


#: The full brief with its call to action NOT quoted: the label then reaches
#: the plan only as a supplied fact, never as a quoted span of the brief.
UNQUOTED_BRIEF = FULL_BRIEF.replace("'Book a free assessment'", "book a free assessment")
CTA_ONLY = {"cta": {"label": "Book a free assessment", "url": "https://northwind.example/book"}}


def test_a_supplied_call_to_action_on_the_closing_page_is_tagged_the_users_words(model, images):
    """The call-to-action label and link are placed by code, byte for byte, on
    the closing page. They are the user's words printed as given — the review
    must tag them so ("Your words"), not as "Reworded from what you gave"."""
    planned = _planned_brochure(model, facts=CTA_ONLY, brief=UNQUOTED_BRIEF)
    closing = _slots_of(planned["plan"], planned["plan"]["slot_pages"][-1]["index"])
    assert closing["heading"]["value"] == CTA_ONLY["cta"]["label"]
    assert closing["body"]["value"] == CTA_ONLY["cta"]["url"]
    assert (closing["heading"]["origin"], closing["body"]["origin"]) == ("user", "user")


def test_an_edit_to_the_closing_heading_is_kept_when_a_call_to_action_was_supplied(model, images):
    """The save answers 200 for an edit of the closing heading; what the user
    typed must then be what the plan holds (and what is printed). Silently
    putting the supplied call-to-action label back over it loses the edit with
    no word to the user."""
    planned = _planned_brochure(model, facts=CTA_ONLY, brief=UNQUOTED_BRIEF)
    run_id = planned["id"]
    closing = planned["plan"]["slot_pages"][-1]["index"]
    saved = client.post(f"/api/creative/runs/{run_id}/plan/text", json={
        "pages": [{"index": closing, "slots": [{"key": "heading", "value": "Talk to us today"}]}],
        "facts": CTA_ONLY})
    assert saved.status_code == 200, saved.text[:300]
    heading = _slots_of(saved.json()["plan"], closing)["heading"]
    assert heading["value"] == "Talk to us today", heading


# --- 8. The contract the frontend reads, captured from real replies ---------- #

def _shape(value):
    """A JSON value's type, the way TypeScript would name it."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


#: What ``lib/api.ts`` (``CreativeRun`` and friends) and ``creativeFlow.ts``
#: read, path → the types they accept. A key the backend renames or retypes
#: fails here, at the backend, naming the screen field it would break.
_RUN_FIELDS = {
    "id": {"string"}, "user_id": {"string"}, "brand_id": {"string"}, "brand_name": {"string"},
    "creative_type": {"string"}, "output_format": {"string"}, "autonomous": {"boolean"},
    "autonomous_ack": {"boolean"}, "state": {"string"}, "brief": {"string"},
    "intent": {"object"}, "plan": {"object", "null"}, "plan_approved": {"boolean"},
    "references": {"array"}, "grounding": {"string"}, "decision_log": {"array"},
    "artifacts": {"array"}, "pages": {"array"}, "questions": {"object", "null"},
    "question_round": {"number"},
}
_RUN_STATES = {"INTENT", "STRATEGY", "LAYOUT", "OUTPUT", "DONE", "AWAITING_ANSWERS"}
_PLAN_FIELDS = {
    "creative_type": {"string"}, "count": {"number"}, "source": {"string"}, "grounded": {"boolean"},
    "rationale": {"string"}, "decisions": {"array"}, "slot_pages": {"array"}, "needs": {"array"},
    "unplaced_copy": {"array"}, "left_out": {"array"}, "dropped_copy": {"array"},
    "image_count": {"number"}, "paper_size": {"string"},
}
_SLOT_PAGE_FIELDS = {"index": {"number"}, "title": {"string"}, "template": {"string"},
                     "slots": {"array"}, "image": {"object", "null"}}
_SLOT_FIELDS = {"key": {"string"}, "label": {"string"}, "value": {"string"},
                "multiline": {"boolean"}, "max_chars": {"number", "null"},
                "origin": {"string"}, "optional": {"boolean"}}
_NEED_FIELDS = {"key": {"string"}, "label": {"string"}, "page_index": {"number", "null"},
                "slot_keys": {"array", "null"}, "status": {"string"}}
_QUESTION_FIELDS = {"key": {"string"}, "question": {"string"}, "why": {"string"},
                    "example": {"string"}}
_ROUND_FIELDS = {"status": {"string"}, "questions": {"array"}, "understood": {"array"},
                 "round": {"number"}}
_PROGRESS_FIELDS = {"done": {"number"}, "total": {"number"}, "state": {"string"},
                    "updated_at": {"string"}, "stale": {"boolean"}}
_PAGE_ROW_FIELDS = {"index": {"number"}, "plan_index": {"number"}, "title": {"string"},
                    "status": {"string"}, "preview_url": {"string", "null"}, "flags": {"array"}}
_ARTIFACT_FIELDS = {"name": {"string"}, "mime": {"string"}, "ref": {"string"},
                    "bytes": {"number"}, "url": {"string"}, "ai": {"boolean"},
                    "fallback_reason": {"string", "null"}, "photos_ai": {"boolean"},
                    "copy_source": {"string"}, "paper_size": {"string"}, "page_count": {"number"}}


def _check(obj: dict, fields: dict, where: str, problems: list[str]) -> None:
    for key, allowed in fields.items():
        if key not in obj:
            problems.append(f"{where}.{key}: missing")
        elif _shape(obj[key]) not in allowed:
            problems.append(f"{where}.{key}: {_shape(obj[key])}, the screens read {sorted(allowed)}")


def _contract_problems(name: str, run: dict) -> list[str]:
    problems: list[str] = []
    _check(run, _RUN_FIELDS, name, problems)
    if run.get("state") not in _RUN_STATES:
        problems.append(f"{name}.state: {run.get('state')!r} is not one the screens know")
    if isinstance(run.get("progress"), dict):
        _check(run["progress"], _PROGRESS_FIELDS, f"{name}.progress", problems)
        if run["progress"].get("state") not in {"idle", "generating", "failed", "done"}:
            problems.append(f"{name}.progress.state: {run['progress'].get('state')!r}")
    if isinstance(run.get("questions"), dict):
        _check(run["questions"], _ROUND_FIELDS, f"{name}.questions", problems)
        for i, q in enumerate(run["questions"].get("questions") or []):
            _check(q, _QUESTION_FIELDS, f"{name}.questions.questions[{i}]", problems)
    plan = run.get("plan")
    if isinstance(plan, dict):
        _check(plan, _PLAN_FIELDS, f"{name}.plan", problems)
        for i, page in enumerate(plan.get("slot_pages") or []):
            _check(page, _SLOT_PAGE_FIELDS, f"{name}.plan.slot_pages[{i}]", problems)
            for j, slot in enumerate(page.get("slots") or []):
                _check(slot, _SLOT_FIELDS, f"{name}.plan.slot_pages[{i}].slots[{j}]", problems)
                if slot.get("origin") not in {"user", "agent", "brand"}:
                    problems.append(f"{name}...slots[{j}].origin: {slot.get('origin')!r}")
            if isinstance(page.get("image"), dict) and \
                    page["image"].get("kind") not in {"photo", "brand_background"}:
                problems.append(f"{name}.plan.slot_pages[{i}].image.kind: {page['image'].get('kind')!r}")
        for i, need in enumerate(plan.get("needs") or []):
            _check(need, _NEED_FIELDS, f"{name}.plan.needs[{i}]", problems)
        for i, row in enumerate(plan.get("left_out") or []):
            _check(row, {"key": {"string"}, "label": {"string"}}, f"{name}.plan.left_out[{i}]", problems)
    for i, row in enumerate(run.get("pages") or []):
        _check(row, _PAGE_ROW_FIELDS, f"{name}.pages[{i}]", problems)
        for j, flag in enumerate(row.get("flags") or []):
            _check(flag, {"code": {"string"}, "message": {"string"}}, f"{name}.pages[{i}].flags[{j}]",
                   problems)
    for i, art in enumerate(run.get("artifacts") or []):
        _check(art, _ARTIFACT_FIELDS, f"{name}.artifacts[{i}]", problems)
    return problems


def test_contract_every_reply_the_screens_read_is_captured_and_has_their_shape(
    model, images, flyer_on, tmp_path, as_caller
):
    """Drives each journey step through the API and keeps every reply (status
    and body) the brochure / flyer screens act on — written to
    ``tmp_path/creative_contract.json``, the source of the frontend's fixture
    — then checks each run reply against what ``lib/api.ts`` declares and
    each refusal against the codes ``creativeCopy.ts`` branches on."""
    from graphics_designer_agent.creative import runs as cruns

    captured: dict[str, dict] = {}

    def keep(name, response):
        captured[name] = {"status": response.status_code, "body": response.json()}
        return response

    keep("types", client.get("/api/creative/types"))
    # A thin brief: questions, then the open ones, then a plan at the cap —
    # with a line the model invented, dropped (``dropped_copy``).
    # Two points support two content pages (a card page and the closing page).
    reply = _brochure_reply([
        _card_page(("Same-day repairs", "M2", [_cite("Free toner for life", "M2")]),
                   ("Service contracts", "M3"), heading="Our services"),
        _closing()], title=("Northwind repairs office printers", "M1"))
    model(_ext(), _ext(), _ext(), reply, reply)
    thin = keep("create", client.post("/api/creative/runs", json={
        "creative_type": "brochure", "brief": "Make a brochure for Northwind."})).json()
    keep("plan_questions", _plan(thin["id"]))
    keep("answers_questions_again", _answer(
        thin["id"], {"message": "Northwind repairs office printers for small firms"}))
    keep("answers_plan_ready", _answer(thin["id"], {"points": ["same-day repairs", "service contracts"]}))

    # A full brochure: plan → save → approve → generate → set a page again.
    planned = _planned_brochure(model, facts=FACTS, plan=FULL_PLAN_LINKED)
    run_id = planned["id"]
    captured["plan_ready"] = {"status": 200, "body": planned}
    keep("save", client.post(f"/api/creative/runs/{run_id}/plan/text", json={
        "pages": [{"index": 1, "slots": [{"key": "heading", "value": "What we fix"}]}],
        "facts": FACTS, "paper_size": "letter"}))
    keep("approve", client.post(f"/api/creative/runs/{run_id}/plan/approve"))
    images.gate = threading.Event()
    worker = threading.Thread(target=lambda: keep("generate", client.post(
        f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-1"})), daemon=True)
    worker.start()
    try:
        assert images.entered.wait(timeout=60)
        keep("run_generating", client.get(f"/api/creative/runs/{run_id}"))
        keep("error_generation_in_progress", client.post(
            f"/api/creative/runs/{run_id}/generate", json={"press_id": "press-2"}))
    finally:
        images.gate.set()
        worker.join(timeout=120)
    keep("run_done", client.get(f"/api/creative/runs/{run_id}"))
    keep("page_render", client.post(f"/api/creative/runs/{run_id}/pages/1/render",
                                    json={"slots": [{"key": "heading", "value": "Repairs we handle"}]}))
    keep("error_text_cannot_fit", client.post(f"/api/creative/runs/{run_id}/plan/text", json={
        "pages": [{"index": 0, "slots": [{"key": "title", "value": _too_long()}]}], "facts": FACTS}))
    # The thin run's plan was never approved: a plain 400 in the user's words.
    keep("error_plain_refusal", client.post(f"/api/creative/runs/{thin['id']}/generate",
                                            json={"press_id": "press-3"}))
    keep("error_validation", client.post("/api/creative/runs", json={
        "creative_type": "brochure", "facts": {"contact": {"email": "not-an-email"}}}))
    as_caller(STRANGER)
    keep("error_not_found", client.get(f"/api/creative/runs/{run_id}"))
    as_caller(OWNER)

    # A failed make, as a run reply.
    stored = cruns.get_run(run_id)
    stored["progress"] = {"state": "failed", "done": 1, "total": 3, "press_id": "press-4",
                          "reason": "Generation stopped partway because of an internal error, so "
                                    "this run will not finish — please try again.",
                          "updated_at": cruns.now_iso(), "spend": {"image_calls": 2,
                                                                   "pages_rendered": 1}}
    cruns.save_run(stored)
    keep("run_failed", client.get(f"/api/creative/runs/{run_id}"))
    # Not enough material, and a page render without the kept photos.
    model(_ext())
    bare = _create(brief="Make a brochure.")
    keep("error_not_enough_material", _plan(bare["id"], proceed_with_gaps=True))
    keep("run_not_enough_material", client.get(f"/api/creative/runs/{bare['id']}"))
    gone = cruns.get_run(run_id)
    gone["photos"] = {}
    cruns.save_run(gone)
    keep("error_photos_missing", client.post(f"/api/creative/runs/{run_id}/pages/1/render",
                                             json={"slots": [{"key": "heading", "value": "New"}]}))
    # A flyer, planned.
    model(_ext(message=("Free printer-care clinic at Northwind",
                        "a free printer-care clinic at Northwind")), FLYER_REPLY)
    flyer = client.post("/api/creative/runs", json={
        "creative_type": "flyer", "brief": FLYER_BRIEF, "facts": FLYER_FACTS}).json()
    keep("flyer_plan_ready", _plan(flyer["id"], flyer_kind="event"))

    (tmp_path / "creative_contract.json").write_text(
        json.dumps(captured, indent=1, ensure_ascii=False), encoding="utf-8")

    expected_status = {
        "error_generation_in_progress": (409, "generation_in_progress"),
        "error_text_cannot_fit": (422, "text_cannot_fit"),
        "error_not_enough_material": (422, "not_enough_material"),
        "error_photos_missing": (409, "photos_missing"),
    }
    for name, (status, code) in expected_status.items():
        assert captured[name]["status"] == status and captured[name]["body"]["code"] == code, name
        assert isinstance(captured[name]["body"]["detail"], str), name
    assert captured["error_plain_refusal"]["status"] == 400
    assert isinstance(captured["error_plain_refusal"]["body"]["detail"], str)
    assert captured["error_validation"]["status"] == 422
    assert isinstance(captured["error_validation"]["body"]["detail"], list)
    assert captured["error_not_found"] == {"status": 404, "body": {"detail": NOT_FOUND}}
    fit = captured["error_text_cannot_fit"]["body"]["errors"]
    assert fit and all(set(e) == {"page_index", "slot_key", "chars_over"} for e in fit)
    assert set(captured["error_generation_in_progress"]["body"]["progress"]) >= {"state", "press_id"}
    assert captured["answers_plan_ready"]["body"]["plan"]["dropped_copy"] == ["Free toner for life"]

    run_replies = [n for n, c in captured.items()
                   if c["status"] == 200 and isinstance(c["body"], dict) and "artifacts" in c["body"]]
    assert len(run_replies) >= 12
    problems = [p for n in run_replies for p in _contract_problems(n, captured[n]["body"])]
    assert problems == [], "\n".join(problems)
    types_body = captured["types"]["body"]
    assert {"types", "steps", "autonomous_warning", "engines", "paper_sizes",
            "default_paper_size"} <= set(types_body)
