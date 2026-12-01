# tests/test_brochure_planner.py
"""Brochure / flyer planner against a stubbed LLM (no network, no spend):
ask instead of invent, grounded copy, facts placed by code, the user's words
kept verbatim, exact page count, typed validation, honest failure.

Every plan call makes two model calls: the extraction (what did the user say,
is it enough — judged against ``document_spec.json``) and the plan itself."""
import json

import pytest

from graphics_designer_agent.creative import pipeline, planner
from graphics_designer_agent.creative import runs as cruns
from graphics_designer_agent.creative import types as ctypes


# --------------------------------------------------------------------------- #
# Stub LLM
# --------------------------------------------------------------------------- #

class _Msg:
    def __init__(self, content):
        self.content = content


class _FakeLLM:
    """Replies in order; an Exception reply is raised. Records every prompt,
    the get_llm kwargs of every call and what was bound (JSON mode)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.prompts = []
        self.bound = {}

    def bind(self, **kw):
        self.bound.update(kw)
        return self

    def invoke(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return _Msg(reply if isinstance(reply, str) else json.dumps(reply))


@pytest.fixture
def llm(monkeypatch):
    """``llm(*replies)`` installs a fake model and returns a getter for it."""
    def install(*replies):
        fake = _FakeLLM(replies)

        def factory(**kwargs):
            fake.calls.append(kwargs)
            return fake
        monkeypatch.setattr(planner, "_get_llm", factory)
        return lambda: fake
    return install


class _HTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"Error code: {status} - upstream secret body")
        self.status_code = status


# --------------------------------------------------------------------------- #
# Inputs and model replies (a fictional brand; nothing here is special-cased)
# --------------------------------------------------------------------------- #

BRAND = "Northwind"
EXTRA = ["on-site setup", "printer leasing", "ink recycling", "remote diagnostics",
         "parts replacement", "staff training"]
BRIEF = ("Brochure for Northwind, a printer repair company for small offices. Services: "
         "same-day repairs; service contracts; toner delivery; " + "; ".join(EXTRA) + ". "
         "Call to action: 'Book a free assessment'.")


def _it(text, source=None):
    return {"text": text, "source": source if source is not None else text}


def _ext(message=None, points=(), steps=(), facts=None, reqs=(), variant=None, **kinds):
    """An extraction reply. ``message``/``points`` are (text, source) or text."""
    def item(x):
        return _it(*x) if isinstance(x, tuple) else _it(x)
    out = {"message": [item(message)] if message else [], "points": [item(p) for p in points],
           "steps": [item(s) for s in steps],
           "facts": {k: _it(v) for k, v in (facts or {}).items()},
           "requirements": list(reqs), "variant": variant or "unclear"}
    for k, v in kinds.items():
        out[k] = [item(x) for x in v]
    return out


# Material ids follow extraction order: message M1, points M2.. (no answers given).
FULL = _ext(message=("Northwind repairs printers for small offices",
                     "a printer repair company for small offices"),
            points=["same-day repairs", "service contracts", "toner delivery"] + EXTRA,
            facts={"cta.label": "Book a free assessment"})


def _s(text, *sources):
    return {"text": text, "sources": list(sources)}


def _cards(*titles, bullets=None):
    titles = titles or ("same-day repairs",)
    return {"template": "card_grid", "heading": titles[0], "highlight": "", "bg": "workshop",
            "cards": [{"title": _s(t, f"M{i + 2}"), "initials": "",
                       "bullets": bullets if bullets is not None else []}
                      for i, t in enumerate(titles)]}


def _steps():
    return {"template": "steps", "heading": "How it works", "highlight": "", "bg": "desk",
            "steps": [{"title": _s("service contracts", "M3"), "desc": _s("", )}]}


def _cta(body=None, heading="Get in touch"):
    return {"template": "cta_contact", "heading": heading, "highlight": "",
            "body": body if body is not None else _s("Book a free assessment", "M1"), "bg": "office"}


def _brochure(pages, title=None, subtitle=None, needs=None):
    return {"cover": {"title": title or _s("Printer care for small offices", "M1"),
                      "highlight": "", "subtitle": subtitle or _s("", ), "bg": "office"},
            "pages": pages, "needs": needs or []}


def _plan(**kw):
    kw.setdefault("brand_name", BRAND)
    kw.setdefault("count", 2)
    return planner.plan("brochure", kw.pop("brief", BRIEF), **kw)


def _keys(rows):
    return [r["key"] for r in rows]


def _copy(p):
    return json.dumps({k: p[k] for k in ("cover", "pages") if k in p})


# --------------------------------------------------------------------------- #
# Ask, don't invent
# --------------------------------------------------------------------------- #

def test_a_thin_brief_gets_questions_and_no_copy(llm):
    get = llm(_ext())
    out = _plan(brief="Make a brochure for Northwind.")
    assert out["status"] == "needs_input" and out["round"] == 1
    assert _keys(out["questions"]) == ["message", "points", "cta.label"]
    assert "cover" not in out and "pages" not in out
    for q in out["questions"]:
        assert q["question"] and q["why"] and q["example"] and q["label"] and q["kind"]
    assert len(get().prompts) == 1                     # no plan call, no copy written
    assert get().calls[0]["fast"] is True              # extraction runs on the fast slot


def test_a_brief_with_real_points_gets_a_plan(llm):
    get = llm(FULL, _brochure([_cards("same-day repairs", "service contracts"), _cta()]))
    p = _plan()
    assert p["status"] == "ready" and p["source"] == "llm" and p["round"] == 0
    assert [c["title"] for c in p["pages"][0]["cards"]] == ["same-day repairs", "service contracts"]
    assert "Book a free assessment" in json.dumps(p["pages"][-1])  # the user's CTA, verbatim
    assert p["dropped_copy"] == [] and p["left_out"] == []
    assert "M2" in get().prompts[1] and "same-day repairs" in get().prompts[1]


def test_answers_are_merged_and_the_check_runs_again(llm):
    llm(_ext(), _brochure([_cards("same-day repairs", "service contracts"), _cta()]))
    answers = {"message": "Northwind repairs printers for small offices",
               "points": "same-day repairs\nservice contracts\ntoner delivery",
               "cta.label": "Book a free assessment"}
    p = _plan(brief="Make a brochure for Northwind.", answers=answers, question_round=1)
    assert p["status"] == "ready" and p["round"] == 1
    assert "Book a free assessment" in json.dumps(p["pages"][-1])


def test_the_specs_own_question_examples_never_become_material_or_copy(llm):
    """The spec's question examples ("e.g. …" on the questions screen) are
    about a printer firm — the same fictional brand most tests here use, so a
    leak of example text into a plan would pass those tests unseen. With a
    brief that shares nothing with the examples, a model that offers the
    example points as material, then writes them as cards, gets neither
    through: the planner asks for the real points instead."""
    spec = planner.load_spec()
    reqs = spec["pieces"]["brochure"]["requirements"]
    example_lines = [ln.strip() for r in reqs for ln in r["example"].splitlines() if ln.strip()]
    brief = ("Brochure for Crumb & Co, a neighbourhood bakery. We make wedding cakes. "
             "Next step: 'Order a tasting box'.")
    assert not any(planner._norm(x).lower() in planner._norm(brief).lower() for x in example_lines)
    leak = _ext(message=("Crumb & Co is a neighbourhood bakery", "a neighbourhood bakery"),
                points=[(x, x) for x in example_lines] + ["wedding cakes"],
                facts={"cta.label": "Order a tasting box"})
    get = llm(leak)
    out = planner.plan("brochure", brief, brand_name="Crumb & Co", count=2)
    assert out["status"] == "needs_input" and _keys(out["questions"]) == ["points"]
    assert not set(example_lines) & set(out["understood"])
    assert len(get().prompts) == 1                       # no copy was written


def test_question_rows_carry_choice_metadata_for_flyer_kind(llm):
    llm(_ext())
    out = planner.plan("flyer", "A flyer for Northwind.", brand_name=BRAND)
    [q] = out["questions"]
    assert q["key"] == "flyer_kind" and q["kind"] == "choice"
    assert [c["value"] for c in q["choices"]] == ["event", "service", "promo"]


def test_an_extracted_point_whose_source_is_not_in_the_inputs_is_not_material(llm):
    made_up = _ext(message=("Northwind repairs printers for small offices",
                            "a printer repair company for small offices"),
                   points=[("24/7 emergency line", "24/7 emergency line"), "same-day repairs"],
                   facts={"cta.label": "Book a free assessment"})
    llm(made_up)
    out = _plan()
    assert out["status"] == "needs_input" and _keys(out["questions"]) == ["points"]
    assert "24/7 emergency line" not in out["understood"]


# --------------------------------------------------------------------------- #
# Grounded copy — repaired or dropped, never kept
# --------------------------------------------------------------------------- #

def test_an_unsupported_bullet_is_repaired(llm):
    bad = _brochure([_cards("same-day repairs", bullets=[_s("Draft contracts for clients", "M2")]),
                     _cta()])
    good = _brochure([_cards("same-day repairs"), _cta()])
    get = llm(FULL, bad, good)
    p = _plan()
    assert "Draft contracts" not in _copy(p) and p["dropped_copy"] == []
    assert "is not supported by the material" in get().prompts[2]


def test_an_unsupported_bullet_that_survives_the_repair_is_dropped(llm):
    bad = _brochure([_cards("same-day repairs", bullets=[_s("Draft contracts for clients", "M2"),
                                                         "toner delivery"]), _cta()])
    llm(FULL, bad, bad)
    p = _plan()
    assert p["pages"][0]["cards"][0]["bullets"] == ["toner delivery"]
    assert p["dropped_copy"] == ["Draft contracts for clients"]


def test_a_card_with_an_unsupported_title_goes_and_an_empty_page_shrinks_the_plan(llm):
    bad = _brochure([{"template": "card_grid", "heading": "Extras", "highlight": "", "bg": "x",
                      "cards": [{"title": _s("Free laptop with every contract"), "bullets": []}]},
                     _cards("same-day repairs"), _cta()])
    llm(FULL, bad, bad)
    p = _plan(count=3)
    assert len(p["pages"]) == 2 and p["count"] == 2
    assert "Free laptop" not in _copy(p) and "page_count" in _keys(p["left_out"])


def test_numbers_not_in_the_inputs_never_appear(llm):
    invented = _brochure([_cards("same-day repairs",
                                 bullets=[_s("Save 40% on same-day repairs", "M2")]), _cta()])
    llm(FULL, invented, invented)
    with pytest.raises(planner.PlanError) as caught:
        _plan()
    assert "details you did not supply" in str(caught.value) and "'40'" in str(caught.value)


def test_overlap_threshold_comes_from_the_spec(monkeypatch):
    g = planner.load_spec()["grounding"]
    assert planner.overlap("same-day printer repairs", "printer repair, same day", g) == 1.0
    assert planner.overlap("legal document drafting", "printer repair", g) == 0.0


# --------------------------------------------------------------------------- #
# Make it with what I gave
# --------------------------------------------------------------------------- #

THIN = _ext(message=("Northwind repairs printers for small offices",
                     "a printer repair company for small offices"),
            points=["same-day repairs"])
THIN_BRIEF = ("Brochure for Northwind, a printer repair company for small offices. "
              "Services: same-day repairs.")


def test_proceed_with_gaps_makes_a_smaller_piece_and_lists_what_was_left_out(llm):
    get = llm(THIN, _brochure([_cards("same-day repairs"), _cta(body=_s(""))]))
    p = _plan(brief=THIN_BRIEF, count=4, proceed_with_gaps=True)
    assert p["status"] == "ready" and len(p["pages"]) == 2      # shrank, never padded
    assert "exactly 2 content pages" in get().prompts[1]
    assert {"points", "cta.label"} <= set(_keys(p["left_out"]))
    assert not set(_keys(p["needs"])) & set(_keys(p["left_out"]))


def test_after_the_round_cap_it_plans_with_what_exists(llm):
    llm(THIN, _brochure([_cards("same-day repairs"), _cta(body=_s(""))]))
    p = _plan(brief=THIN_BRIEF, question_round=2)
    assert p["status"] == "ready" and "points" in _keys(p["left_out"])


def test_no_message_at_all_is_not_enough_material(llm):
    llm(_ext(points=["same-day repairs", "toner delivery"]))
    out = _plan(proceed_with_gaps=True)
    assert out["status"] == "not_enough_material" and out["reason"]
    assert _keys(out["questions"]) == ["message"]


def test_more_pages_than_material_asks_instead_of_padding(llm):
    llm(FULL)
    out = _plan(count=6)
    [q] = out["questions"]
    assert q["key"] == "page_count" and "6 pages" in q["question"] and "4" in q["question"]


def test_a_page_count_answer_is_honoured(llm):
    get = llm(FULL, _brochure([_cards("same-day repairs"), _cards("service contracts"),
                               _cards("toner delivery"), _cta()]))
    p = _plan(count=6, answers={"page_count": "4"}, question_round=1)
    assert len(p["pages"]) == 4 and "exactly 4 content pages" in get().prompts[1]


# --------------------------------------------------------------------------- #
# Flyer kinds — essentials from the spec
# --------------------------------------------------------------------------- #

def test_event_flyer_asks_for_when_where_and_how_to_join(llm):
    llm(_ext(message=("Open house at Northwind", "Open house at Northwind")))
    out = planner.plan("flyer", "Open house at Northwind.", brand_name=BRAND, flyer_kind="event")
    assert _keys(out["questions"]) == ["event.date", "event.time", "event.venue", "cta.url"]


def test_event_venue_can_rest_on_the_models_judgement_with_a_real_snippet(llm):
    brief = "Open house at Northwind, online, Saturday, March 6, 2027 at 10:00 AM."
    ext = _ext(message=("Open house at Northwind", "Open house at Northwind"),
               facts={"event.date": "Saturday, March 6, 2027", "event.time": "10:00 AM"},
               reqs=[{"key": "event.venue", "met": True, "sources": ["online"]},
                     {"key": "cta.url", "met": True, "sources": ["not in the brief"]}])
    llm(ext)
    out = planner.plan("flyer", brief, brand_name=BRAND, flyer_kind="event")
    assert _keys(out["questions"]) == ["cta.url"]          # unsupported judgement ignored


def test_service_flyer_needs_its_stated_points(llm):
    llm(_ext(message=("same-day printer repair", "same-day printer repair"),
             points=["all major brands"]))
    out = planner.plan("flyer", "Flyer: same-day printer repair, all major brands.",
                       brand_name=BRAND, flyer_kind="service")
    assert _keys(out["questions"]) == ["points"]


def test_promo_flyer_needs_offer_and_terms(llm):
    llm(_ext(), _ext())
    out = planner.plan("flyer", "A promotion flyer.", brand_name=BRAND, flyer_kind="promo")
    assert _keys(out["questions"]) == ["offer", "terms"]
    out = planner.plan("flyer", "A promotion flyer.", brand_name=BRAND, flyer_kind="promo",
                       facts={"price_line": "20% off your first visit"})
    assert _keys(out["questions"]) == ["terms"]


@pytest.fixture
def override(monkeypatch):
    """Set the ``gd_document_spec`` runtime override through the REAL path:
    runtime_config.get → its override store (Firestore stubbed here)."""
    from app.services import runtime_config

    def set_(value):
        monkeypatch.setattr(runtime_config, "_overrides", lambda: {"gd_document_spec": value})
    return set_


def test_question_count_is_capped_by_a_runtime_override(llm, override):
    override(json.dumps({"limits": {"max_questions": 2}}))
    llm(_ext())
    out = planner.plan("flyer", "A flyer.", brand_name=BRAND, flyer_kind="event")
    assert len(out["questions"]) == 2
    assert planner.load_spec()["limits"]["max_questions"] == 2


def test_never_more_than_five_questions_with_the_shipped_spec(llm):
    llm(_ext())
    out = planner.plan("flyer", "A flyer.", brand_name=BRAND, flyer_kind="event")
    assert 1 <= len(out["questions"]) <= 5


@pytest.mark.parametrize("bad,problem", [
    ({"grounding": {"threshold": 0.05}}, "grounding.threshold"),        # would switch grounding off
    ({"grounding": {"threshold": "high"}}, "grounding.threshold"),
    ({"limits": {"max_questions": 0}}, "limits.max_questions"),
    ({"limits": {"max_question_rounds": 1.5}}, "limits.max_question_rounds"),
    ({"temperatures": {"extract": 5}}, "temperatures.extract"),
    ({"pieces": {"brochure": {"requirements": [{"key": "favourite_colour", "description": "x",
                                                "material": "nope", "label": "x", "kind": "line",
                                                "question": "q", "why": "w", "example": "e"}]}}},
     "favourite_colour"),
    ({"answer_keys": {"page_count": {"role": "other"}}}, "answer_keys"),
    ({"prompts": {"repair": "fix ${nothing_known} please $"}}, "prompts.repair"),
])
def test_a_bad_override_is_refused_loudly_and_the_file_is_used(override, caplog, bad, problem):
    shipped = json.loads(planner._SPEC_FILE.read_text(encoding="utf-8"))
    override(json.dumps(bad))
    with caplog.at_level("ERROR", logger="graphics_designer.creative.planner"):
        spec = planner.load_spec()
    assert spec["grounding"]["threshold"] == shipped["grounding"]["threshold"]
    assert spec["limits"] == shipped["limits"]
    assert any("REFUSED" in r.message and problem in r.message for r in caplog.records)


def test_an_override_that_is_not_json_is_refused_loudly(override, caplog):
    override("{not json")
    with caplog.at_level("ERROR", logger="graphics_designer.creative.planner"):
        planner.load_spec()
    assert any("not valid JSON" in r.message for r in caplog.records)


def test_validate_spec_is_pure_and_accepts_the_shipped_file():
    shipped = json.loads(planner._SPEC_FILE.read_text(encoding="utf-8"))
    assert planner.validate_spec(shipped) == []
    assert planner.validate_spec([]) == ["the spec must be a JSON object"]
    broken = dict(shipped, grounding=dict(shipped["grounding"], threshold=0.2))
    assert any("threshold" in e for e in planner.validate_spec(broken))


def test_lists_in_an_override_replace_whole(override):
    override(json.dumps({"structural": {"headings": ["Overview"]}}))
    spec = planner.load_spec()
    assert spec["structural"]["headings"] == ["Overview"]
    assert spec["structural"]["cta_labels"]            # sibling keys of the object still merge


def test_the_spec_is_cached_until_the_override_changes(override, monkeypatch):
    reads = []
    real = planner._SPEC_FILE.__class__.read_text
    monkeypatch.setattr(planner._SPEC_FILE.__class__, "read_text",
                        lambda self, *a, **k: reads.append(1) or real(self, *a, **k))
    planner._SPEC_CACHE.clear()
    planner.load_spec(); planner.load_spec()
    override(json.dumps({"limits": {"max_questions": 3}}))
    assert planner.load_spec()["limits"]["max_questions"] == 3
    assert len(reads) == 1


# --------------------------------------------------------------------------- #
# Headings and CTA labels carry no claims
# --------------------------------------------------------------------------- #

def test_an_unsupported_heading_is_repaired(llm):
    bad = _cards("same-day repairs") | {"heading": "Award-winning service"}
    get = llm(FULL, _brochure([bad, _cta()]), _brochure([_cards("same-day repairs"), _cta()]))
    p = _plan()
    assert "Award-winning" not in _copy(p)
    assert "makes a claim the user did not make" in get().prompts[2]


def test_an_unsupported_heading_that_survives_falls_back_to_a_neutral_one(llm):
    bad = _cards("same-day repairs") | {"heading": "Award-winning service"}
    llm(FULL, _brochure([bad, _cta()]), _brochure([bad, _cta()]))
    p = _plan()
    fallback = planner.load_spec()["structural"]["fallbacks"]["card_grid"]
    assert p["pages"][0]["heading"] == fallback and "Award-winning service" in p["dropped_copy"]


def test_a_heading_restating_the_material_is_allowed(llm):
    page = _cards("same-day repairs") | {"heading": _s("Printer repair for small offices", "M1")}
    llm(FULL, _brochure([page, _cta()]))
    assert _plan()["pages"][0]["heading"] == "Printer repair for small offices"


def test_a_flyer_cta_label_claim_falls_back(llm):
    brief = "Flyer: same-day printer repair. Points: all major brands; no call-out fee."
    ext = _ext(message=("same-day printer repair", "same-day printer repair"),
               points=["all major brands", "no call-out fee"])
    reply = {"variant": "service", "headline": _s("Same-day printer repair", "M1"),
             "highlight": "", "subhead": _s(""), "details": [],
             "bullets": [_s("all major brands", "M2")], "cta": {"label": "Get 50% off now"},
             "bg": "x", "needs": []}
    reply2 = dict(reply, cta={"label": "Best repairs in town"})
    llm(ext, reply, reply2)
    p = planner.plan("flyer", brief, brand_name=BRAND, flyer_kind="service")
    assert p["cta"]["label"] == planner.load_spec()["structural"]["fallbacks"]["cta_label"]


def test_extraction_runs_cold_and_planning_warmer_from_the_spec(llm):
    get = llm(FULL, _brochure([_cards("same-day repairs"), _cta()]))
    _plan()
    temps = planner.load_spec()["temperatures"]
    assert [c["temperature"] for c in get().calls] == [temps["extract"], temps["plan"]]
    assert temps["extract"] < temps["plan"]


def test_flyer_plan_places_facts_and_grounds_bullets(llm):
    brief = "Flyer: same-day printer repair. Points: all major brands; no call-out fee."
    ext = _ext(message=("same-day printer repair", "same-day printer repair"),
               points=["all major brands", "no call-out fee"])
    reply = {"variant": "service", "headline": _s("Same-day printer repair", "M1"),
             "highlight": "", "subhead": _s(""), "details": [],
             "bullets": [_s("all major brands", "M2"), _s("Free coffee while you wait", "M2")],
             "cta": {"label": "Call us"}, "bg": "workshop", "needs": []}
    good = dict(reply, bullets=[_s("all major brands", "M2"), _s("no call-out fee", "M3")])
    get = llm(ext, reply, good)
    p = planner.plan("flyer", brief, brand_name=BRAND, flyer_kind="service",
                     facts={"cta": {"url": "example.com/repair"}})
    assert p["type"] == "flyer" and p["variant"] == "service" and p["count"] == 1
    assert p["bullets"] == ["all major brands", "no call-out fee"]
    assert p["cta"] == {"label": "Call us", "url": "example.com/repair"}
    assert get().calls[1]["max_tokens"] == planner._max_tokens("flyer", 1)


# --------------------------------------------------------------------------- #
# Facts placed by code, the user's words, exact-only
# --------------------------------------------------------------------------- #

def test_fact_values_are_never_sent_to_the_planning_call(llm):
    facts = {"contact": {"phone": "(555) 010-2030", "email": "hi@example.com"},
             "price_line": "From $49 per visit"}
    get = llm(FULL, _brochure([_cards("same-day repairs", bullets=[_s("{{price_line}}")]),
                               _cta()]))
    p = _plan(facts=facts)
    assert "(555) 010-2030" not in get().prompts[1] and "$49" not in get().prompts[1]
    assert "{{price_line}}" in get().prompts[1]
    assert p["pages"][0]["cards"][0]["bullets"] == ["From $49 per visit"]
    assert p["pages"][-1]["contact"] == {"phone": "(555) 010-2030", "email": "hi@example.com"}


def test_code_places_facts_the_model_left_no_room_for(llm):
    facts = {"price_line": "From $49 per visit", "cta": {"url": "example.com/book"}}
    llm(FULL, _brochure([_cards("same-day repairs"), _cta()]))
    p = _plan(facts=facts)
    assert p["cover"]["subtitle"] == "From $49 per visit"
    assert p["pages"][-1]["body"].endswith(" example.com/book")


def test_a_hard_fact_code_failed_to_place_is_a_loud_failure(llm, monkeypatch):
    monkeypatch.setattr(planner, "_place_brochure_facts", lambda body, facts: None)  # a bug
    page = _brochure([_cards("same-day repairs"), _cta()])
    llm(FULL, page, page)
    with pytest.raises(planner.PlanError) as caught:
        _plan(facts={"price_line": "From $49 per visit"})
    assert "could not be placed on the page" in str(caught.value)


def test_quoted_brief_copy_must_appear_verbatim_with_one_repair(llm):
    brief = BRIEF + " Headline: 'Printers that just work'."
    first = _brochure([_cards("same-day repairs"), _cta()])
    second = _brochure([_cards("same-day repairs"), _cta()], title=_s("Printers that just work"))
    get = llm(FULL, first, second)
    p = _plan(brief=brief)
    assert p["cover"]["title"] == "Printers that just work"
    assert '"Printers that just work"' in get().prompts[2]


def test_copy_the_model_will_not_place_comes_back_as_unplaced(llm):
    facts = {"final_copy": "We fix it the same day.\n\nNo fix, no fee."}
    page = _brochure([_cards("same-day repairs", bullets=["We fix it the same day."]), _cta()])
    llm(FULL, page, page)
    p = _plan(facts=facts)
    assert p["unplaced_copy"][0] == "No fix, no fee."


def test_exact_only_places_the_users_words_and_is_manual(llm):
    facts = {"copy_mode": "exact_only",
             "final_copy": "Printers that just work\n\nsame-day repairs\n\nBook a free assessment"}
    page = _cards("same-day repairs") | {"heading": "same-day repairs"}
    closing = _cta(body=_s("Book a free assessment"), heading="Book a free assessment")
    get = llm(FULL, _brochure([page, closing], title=_s("Printers that just work")))
    p = _plan(facts=facts)
    assert p["source"] == "manual" and "EXACT-ONLY MODE" in get().prompts[1]


def test_typographic_variants_count_as_verbatim():
    plan = {"cover": {"title": "10:00–1:00, “Open”"}}
    assert planner.missing_verbatim(plan, ['10:00-1:00, "Open"']) == []


def test_answers_split_into_facts_and_answer_keys():
    patch, texts = planner.split_answers({"event.date": "March 6", "points": "a\nb",
                                          "goal": "awareness", "cta.url": "example.com"})
    assert patch == {"event": {"date": "March 6"}, "cta": {"url": "example.com"}}
    assert texts == {"points": "a\nb"}
    assert planner.apply_facts_patch({"event": {"time": "10"}}, patch)["event"] == {
        "time": "10", "date": "March 6"}


# --------------------------------------------------------------------------- #
# Count, structure, budget, JSON mode
# --------------------------------------------------------------------------- #

def test_a_wrong_page_count_from_the_model_is_repaired(llm):
    wrong = _brochure([_cards("same-day repairs"), _cards("service contracts"),
                       _cards("toner delivery"), _cta()])
    right = _brochure([_cards("same-day repairs"), _cards("service contracts"), _cta()])
    get = llm(FULL, wrong, right)
    p = _plan(count=3)
    assert len(p["pages"]) == 3 and "pages must have exactly 3 entries (has 4)" in get().prompts[2]


def test_a_string_where_a_list_belongs_is_rejected_never_split(llm):
    bad = _brochure([_cards("same-day repairs", bullets="same-day repairs"), _cta()])
    get = llm(FULL, bad, bad)
    with pytest.raises(planner.PlanError) as caught:
        _plan()
    assert "required structure" in str(caught.value)
    assert "must be a list of strings, not a single string" in get().prompts[2]


def test_max_tokens_is_explicit_and_json_mode_is_requested(llm):
    get = llm(FULL, _brochure([_cards("same-day repairs"), _cards("service contracts"),
                               _cards("toner delivery"), _cta()]))
    _plan(count=4)
    extract, plan_call = get().calls
    assert extract["max_tokens"] < plan_call["max_tokens"] == planner._max_tokens("brochure", 4)
    assert plan_call["fast"] is False and plan_call["agent_id"] == "a1"
    assert get().bound == {"response_format": {"type": "json_object"}}


# --------------------------------------------------------------------------- #
# Honest failure — the planner and the pipeline
# --------------------------------------------------------------------------- #

def test_no_key_raises_a_plain_sentence(monkeypatch):
    def no_key(**_kw):
        raise RuntimeError('Missing required configuration "openrouter_api_key".')
    monkeypatch.setattr(planner, "_get_llm", no_key)
    with pytest.raises(planner.PlanError) as caught:
        _plan()
    assert caught.value.cause == "no_key"
    assert "Nothing was generated and no money was spent on images." in str(caught.value)


@pytest.mark.parametrize("status,cause,words", [
    (402, "out_of_credit", "out of credit"), (429, "rate_limited", "rate-limiting"),
    (503, "upstream", "outage")])
def test_provider_errors_are_named_without_leaking_upstream_text(llm, status, cause, words):
    llm(_HTTPError(status))
    with pytest.raises(planner.PlanError) as caught:
        _plan()
    assert caught.value.cause == cause and words in str(caught.value)
    assert "secret" not in str(caught.value)


def test_unparseable_extraction_twice_fails_loudly(llm):
    llm("not json", "still not json")
    with pytest.raises(planner.PlanError) as caught:
        _plan()
    assert caught.value.cause == "invalid_output"


def test_carousel_model_failure_also_raises_instead_of_a_template(llm):
    llm(_HTTPError(402))
    with pytest.raises(planner.PlanError):
        planner.plan("carousel", "a launch", brand_name=BRAND, count=3)


def test_pipeline_records_a_planner_failure_honestly_with_no_artifact(llm, monkeypatch, tmp_path):
    monkeypatch.setattr(cruns, "CREATIVE_RUNS_ROOT", tmp_path / "creative_runs")
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    llm(_HTTPError(402))
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="services")
    with pytest.raises(planner.PlanError) as caught:
        pipeline.make_plan(run, count=2)
    stored = cruns.get_run(run["id"])
    assert stored["progress"]["state"] == "failed"
    assert stored["progress"]["reason"] == str(caught.value)
    assert stored["artifacts"] == [] and not stored.get("plan")


def test_autonomous_never_approves_a_manual_plan(monkeypatch, tmp_path):
    monkeypatch.setattr(cruns, "CREATIVE_RUNS_ROOT", tmp_path / "creative_runs")
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="x", autonomous=True)
    pipeline.acknowledge(run)
    with pytest.raises(pipeline.AutonomyError):
        pipeline.run_autonomous(run, use_llm=False)
    stored = cruns.get_run(run["id"])
    assert stored["plan_approved"] is False and stored["artifacts"] == []


# --------------------------------------------------------------------------- #
# Manual skeletons and the contract
# --------------------------------------------------------------------------- #

def test_manual_brochure_is_an_empty_skeleton():
    facts = {"contact": {"phone": "(555) 010-2030"}, "testimonial": {"quote": "Q", "author": "A"}}
    p = planner.plan("brochure", "x", brand_name=BRAND, count=3, use_llm=False, facts=facts)
    assert p["source"] == "manual" and p["status"] == "ready" and len(p["pages"]) == 3
    copy = [s for s in planner._copy_strings({"cover": p["cover"], "pages": p["pages"]}) if s]
    assert sorted(copy) == sorted(["(555) 010-2030", "Q", "A"])


def test_manual_flyer_carries_only_supplied_facts():
    p = planner.plan("flyer", "x", brand_name=BRAND, use_llm=False,
                     facts={"event": {"date": "March 6"}, "price_line": "Free"})
    assert p["source"] == "manual" and p["headline"] == "" and p["bullets"] == []
    assert [d["value"] for d in p["details"]] == ["March 6"] and p["price_line"] == "Free"


def test_spec_questions_use_only_keys_the_contract_knows():
    spec = planner.load_spec()
    keys = planner.need_keys(spec)
    for piece in spec["pieces"].values():
        for req in piece["requirements"]:
            assert req["key"] in keys and req["kind"] in ("line", "list", "choice")
    assert set(ctypes.NEED_KEYS) <= keys


def test_compose_brochure_carries_bg_to_pages():
    from graphics_designer_agent.creative import brochure_layout
    plan = {"cover": {"title": "T", "subtitle": "S", "bg": "cover scene"},
            "pages": [{"template": "steps", "heading": "H", "steps": [], "bg": "steps scene"}]}
    pages = brochure_layout.compose_brochure(plan)
    assert pages[0]["bg"] == "cover scene" and pages[1]["bg"] == "steps scene"


# --------------------------------------------------------------------------- #
# Defence in depth: long inputs
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("attack", [
    "a" * 100_000,                       # one long word run (was quadratic in the email regex)
    "a-" * 50_000,                       # a word boundary at every letter (domain regex)
    "1." * 50_000,                       # an endless dotted number
    "x@" * 50_000,                       # @ everywhere
    "{{ " * 33_000,                      # unclosed tokens
    "\n " * 50_000,                      # blank-line splitting
], ids=["word-run", "hyphen-run", "dotted-number", "at-signs", "open-tokens", "blank-lines"])
def test_a_100k_adversarial_string_is_processed_in_well_under_a_second(attack):
    import time
    started = time.perf_counter()
    planner.invented_facts({"cover": {"title": attack}}, "sources")
    planner._substitute_tokens({"cover": {"title": attack}}, {}, [])
    planner.missing_verbatim({"cover": {"title": attack}}, ["needle"])
    planner._split_parts(attack)
    assert time.perf_counter() - started < 1.0


_ATTACKS = {
    "word-run": "a" * 100_000, "hyphen-run": "a-" * 50_000, "dotted-number": "1." * 50_000,
    "at-signs": "x@" * 50_000, "open-tokens": "{{ " * 33_000, "blank-lines": "\n " * 50_000,
    "quotes": '"' * 100_000, "spaces-then-word": " " * 100_000 + "x",
    "domains": "a.co " * 20_000,
}


@pytest.mark.parametrize("attack", list(_ATTACKS))
def test_a_100k_line_from_the_model_runs_every_planner_check_in_well_under_a_second(llm, attack):
    """The model's output is untrusted input too. A 100k-character line in a
    plan reply goes through the WHOLE planner — grounding, the repair round,
    the invented-facts check, verbatim checks, validation — in well under a
    second. A line that carries content words the user never said is never
    printed (dropped, or the plan refused loudly). (A line with NO content
    words — ``a-a-a-…`` — passes the grounding rule by design: it makes no
    claim. Whether junk like that should reach the review is a separate
    question; it is not this test's.)"""
    import time

    text = _ATTACKS[attack]
    bad = _brochure([_cards("same-day repairs", bullets=[_s(text, "M2")]), _cta()])
    llm(FULL, bad, bad)
    started = time.perf_counter()
    try:
        printed = _copy(_plan())
    except planner.PlanError as refused:
        printed = ""
        assert refused.cause in ("invalid_output", "structure"), refused.cause
    assert time.perf_counter() - started < 1.0
    if planner._content_words(text, planner.load_spec()["grounding"]):
        assert text.strip() not in printed


#: Run in a child process: a regex that backtracks catastrophically holds the
#: GIL, so an in-process timer could never stop it — the whole suite would hang.
_PARSE_PROBE = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from graphics_designer_agent.creative import planner
reply = sys.stdin.read()
started = time.perf_counter()
planner._parse_json(reply)
print(time.perf_counter() - started)
"""


@pytest.mark.parametrize("reply", [
    "```" + " " * 100_000 + "x",                     # an opened fence, then a run of whitespace
    "```json" + "\n" * 100_000 + "{",
    "```\n{" + " " * 100_000 + "}",
], ids=["fence-spaces", "fence-newlines", "fence-inner-spaces"])
def test_parsing_a_100k_model_reply_finishes_in_well_under_a_second(reply):
    """``_parse_json`` reads every model reply first (extraction, plan, repair).
    A degenerate reply — a code fence followed by a long whitespace run, which
    a model can emit until ``max_tokens`` — must be refused or read in well
    under a second, never backtracked on for minutes."""
    import subprocess
    import sys
    from pathlib import Path

    agent_root = str(Path(planner.__file__).resolve().parents[2])
    try:
        done = subprocess.run([sys.executable, "-c", _PARSE_PROBE, agent_root], input=reply,
                              capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("planner._parse_json was still running after 20 s on a 100k-character reply")
    assert done.returncode == 0, done.stderr[-2000:]
    assert float(done.stdout.strip().splitlines()[-1]) < 1.0


def test_detection_still_works_with_the_bounded_patterns():
    found = planner.invented_facts(
        {"cover": {"title": "Save 40% — call 555-0100, mail hi@example.com or see example.org/x"}},
        "nothing here")
    assert {"40", "555", "0100", "hi@example.com", "example.org/x"} <= set(found)


def test_a_promoted_fact_over_the_intake_cap_is_refused():
    from app.services import runtime_config
    cap = int(runtime_config.get("gd_fact_line_max_chars"))
    with pytest.raises(planner.FactTooLong) as caught:
        planner.clean_facts({"cta": {"label": "x" * (cap + 1)}})
    assert caught.value.cause == "input_too_long" and str(cap) in str(caught.value)
    with pytest.raises(planner.FactTooLong):
        planner.split_answers({"event.date": "y" * (cap + 1)})
    link_cap = int(runtime_config.get("gd_fact_link_max_chars"))
    assert planner.clean_facts({"cta": {"url": "e.com/" + "z" * (link_cap - 7)}})["cta"]["url"]


def test_count_means_content_pages_after_the_cover_clamped_by_document_rules():
    from graphics_designer_agent.creative import document_rules
    lo, hi = document_rules.shape_limits("brochure")["content_pages"]
    assert len(planner.plan("brochure", "x", brand_name=BRAND, count=3, use_llm=False)["pages"]) == 3
    assert planner.plan("brochure", "x", brand_name=BRAND, count=99, use_llm=False)["count"] == hi
    assert planner.plan("brochure", "x", brand_name=BRAND, count=0, use_llm=False)["count"] == lo


def test_a_line_with_no_content_words_is_not_supported_and_is_dropped(llm):
    junk = "a-a-a-a-a-a"
    page = _brochure([_cards("same-day repairs", bullets=[_s(junk, "M2"), "toner delivery"]),
                      _cta()])
    llm(FULL, page, page)
    p = _plan()
    assert junk not in _copy(p) and junk in p["dropped_copy"]
    assert p["pages"][0]["cards"][0]["bullets"] == ["toner delivery"]


# --------------------------------------------------------------------------- #
# Hard requirements survive every plan; no padding; brand knowledge
# --------------------------------------------------------------------------- #

LINE = "our technicians are certified by the manufacturer only for laser printers"
REQ_BRIEF = BRIEF + " Important: " + LINE + ", and this line must appear."


def _with_required(ext, *items):
    return dict(ext, must_include=[_it(x) for x in items])


def test_a_required_line_the_model_leaves_out_is_placed_by_code_never_dropped(llm):
    page = _brochure([_cards("same-day repairs"), _cta()])
    get = llm(_with_required(FULL, LINE), page, page)
    p = _plan(brief=REQ_BRIEF)
    assert LINE in p["pages"][-1]["body"] and p["placed_by_code"] == [LINE]
    assert LINE in p["required_copy"]
    assert "character for character" in get().prompts[2]


def test_a_replan_after_answers_keeps_the_required_line(llm):
    first = llm(_with_required(FULL, LINE), _brochure([_cards("same-day repairs"), _cta()]),
                _brochure([_cards("same-day repairs"), _cta()]))
    stored = _plan(brief=REQ_BRIEF)["required_copy"]
    # round 2: the extraction no longer reports it — the stored list still binds
    page = _brochure([_cards("same-day repairs"), _cta()])
    llm(FULL, page, page)
    p = _plan(brief=REQ_BRIEF, required_copy=stored,
              answers={"contact.phone": "(555) 010-2030"}, question_round=1)
    assert LINE in json.dumps(p["pages"]) and p["pages"][-1]["contact"]["phone"] == "(555) 010-2030"
    assert first is not None


def test_answering_contact_questions_patches_the_plan_without_rewriting_copy(llm):
    llm(FULL, _brochure([_cards("same-day repairs", "service contracts"), _cta()]))
    before = _plan()
    after = planner.apply_facts(before, {"contact": {"phone": "(555) 010-2030"},
                                         "cta": {"label": "Book a free assessment"}})
    assert after["pages"][-1]["contact"] == {"phone": "(555) 010-2030"}
    assert after["pages"][0] == before["pages"][0] and after["cover"] == before["cover"]
    assert not any(n["key"].startswith("contact.") for n in after["needs"])


def test_no_line_appears_twice_in_a_document(llm):
    repeated = _brochure([_cards("same-day repairs", bullets=[_s("service contracts", "M3")]),
                          _cards("service contracts"), _cta()])
    get = llm(FULL, repeated, repeated)
    p = _plan(count=3)
    lines = [x.lower() for pg in p["pages"] for c in pg.get("cards", [])
             for x in [c["title"], *c["bullets"]]]
    assert len(lines) == len(set(lines))
    assert "service contracts" in p["dropped_copy"]
    assert "repeats a line or idea" in get().prompts[2]


def test_steps_only_restate_the_users_process_in_the_users_order(llm):
    brief = BRIEF + " How it works: send us your printer list; we visit and assess; you get a fixed quote."
    ext = dict(FULL, steps=[_it("send us your printer list"), _it("we visit and assess"),
                            _it("you get a fixed quote")])
    # material ids: M1 message, M2..M10 points, M11..M13 steps
    steps = {"template": "steps", "heading": "How it works", "highlight": "", "bg": "desk",
             "steps": [{"title": _s("you get a fixed quote", "M13"), "desc": _s("")},
                       {"title": _s("send us your printer list", "M11"), "desc": _s("")},
                       {"title": _s("Book a free assessment first", "M2"), "desc": _s("")}]}
    page = _brochure([steps, _cta()])
    llm(ext, page, page)
    p = _plan(brief=brief)
    assert [s["title"] for s in p["pages"][0]["steps"]] == ["send us your printer list",
                                                             "you get a fixed quote"]
    assert "Book a free assessment first" in p["dropped_copy"]


def test_page_count_comes_from_the_material_not_the_default(llm):
    five = _ext(message=("Northwind repairs printers for small offices",
                         "a printer repair company for small offices"),
                points=["same-day repairs", "service contracts", "toner delivery",
                        "on-site setup", "printer leasing"],
                facts={"cta.label": "Book a free assessment"})
    get = llm(five, _brochure([_cards("same-day repairs", "service contracts", "toner delivery",
                                      "on-site setup", "printer leasing"), _cta()]))
    p = _plan(count=None)
    assert len(p["pages"]) == 2 and "exactly 2 content pages" in get().prompts[1]


def test_brand_known_facts_are_not_asked_again(llm):
    brand = {"message": ["Printer care for small offices"], "cta": ["Book a free assessment"]}
    llm(_ext())
    out = _plan(brief="Make a brochure for Northwind.", brand_facts=brand)
    assert _keys(out["questions"]) == ["points"]
    assert out["known_from_brand"] == ["Printer care for small offices", "Book a free assessment"]
    assert "Printer care for small offices" in out["understood"]


def test_brand_facts_are_read_from_a_pack_through_the_spec():
    from graphics_designer_agent import registry
    pack = registry.get_pack("medvirtual")
    facts = planner.brand_facts_from_pack(pack)
    # The studio's placeholder lines on a pack are not brand facts (spec map).
    assert pack.default_cta not in json.dumps(facts) and pack.default_headline not in json.dumps(facts)
    assert planner.brand_facts_from_pack({"services": ["Billing", " "], "tagline": "T"}) == {
        "message": ["T"], "points": ["Billing"]}


def test_a_heading_from_a_lowercase_cta_answer_is_capitalised(llm):
    brief = BRIEF.replace(" Call to action: 'Book a free assessment'.", "")
    ext = dict(FULL, facts={})
    llm(ext, _brochure([_cards("same-day repairs"), _cta(body=_s(""), heading="Get in touch")]))
    p = _plan(brief=brief, answers={"cta.label": "book a free assessment"}, question_round=1)
    assert p["pages"][-1]["heading"] == "Book a free assessment"


def test_the_users_points_the_plan_leaves_out_are_handed_back_not_lost(llm):
    page = _brochure([_cards("same-day repairs", "service contracts"), _cta(body=_s(""))])
    bad = _brochure([_cards("same-day repairs", bullets=[_s("Free coffee", "M2")]),
                     _cta(body=_s(""))])
    get = llm(FULL, bad, page)
    p = _plan()
    assert set(EXTRA + ["toner delivery"]) <= set(p["unplaced_copy"])
    assert "is not on any page" in get().prompts[2]
