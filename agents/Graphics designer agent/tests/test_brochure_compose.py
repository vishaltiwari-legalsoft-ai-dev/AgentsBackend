# tests/test_brochure_compose.py
"""compose_brochure: a plan becomes pages in render order — nothing guessed."""
from graphics_designer_agent.creative import brochure_layout as bl


def test_new_pages_shape_is_passed_through_with_cover_first():
    plan = {"cover": {"title": "Legal Soft", "subtitle": "Brochure"},
            "pages": [{"template": "card_grid", "heading": "Roles",
                       "cards": [{"title": "Intake", "bullets": ["call"]}]}]}
    pages = bl.compose_brochure(plan)
    assert pages[0]["template"] == "cover"
    assert pages[0]["heading"] == "Legal Soft"
    assert pages[1]["template"] == "card_grid"
    assert pages[1]["cards"] == [{"title": "Intake", "initials": "", "desc": "", "bullets": ["call"]}]
    # Each page knows where it came from in the plan — what errors and the fit check name.
    assert [(pg["_slot"], pg["_label"], pg["_index"]) for pg in pages] == [
        ("cover", "The cover", 0), ("pages[0]", "Page 2", 1)]


def test_plan_bookkeeping_and_a_null_field_are_not_page_content():
    plan = {"type": "brochure", "source": "llm", "needs": [{"key": "contact.phone", "label": "Phone"}],
            "unplaced_copy": ["x"], "creative_type": "brochure", "count": 2, "grounded": False,
            "rationale": "r", "decisions": [], "text_mode": "text",
            "cover": {"title": "T", "highlight": None, "subtitle": "", "bg": "scene"},
            "pages": [{"template": "cta_contact", "heading": "Talk", "highlight": "", "body": "",
                       "bg": "", "contact": {"phone": "555 0100 200", "email": ""}}]}
    cover, closing = bl.compose_brochure(plan)
    assert cover["highlight"] == "" and cover["bg"] == "scene"
    assert closing["contact"] == {"phone": "555 0100 200"}        # an empty detail is simply absent


def test_legacy_sections_become_pages_without_any_invented_heading():
    plan = {"cover": {"title": "X", "subtitle": "Y"},
            "sections": [{"heading": "Our Roles",
                          "bullets": ["Intake", "Paralegal", "Case Manager"]},
                         {"heading": "Why us", "body": "Because we are great."}],
            "contact": {"line": "Call us 555"}}
    pages = bl.compose_brochure(plan)
    assert [pg["template"] for pg in pages] == ["cover", "feature", "feature", "cta_contact"]
    assert pages[1]["bullets"] == ["Intake", "Paralegal", "Case Manager"]   # not re-cut into titled cards
    closing = pages[-1]
    assert closing["body"] == "Call us 555" and closing["heading"] == "" and closing["contact"] == {}


def test_wording_never_picks_the_template():
    # "Contact us … email" used to make this a contact page, and "clients say" a testimonial.
    assert bl._default_template({"heading": "Contact us", "body": "email a@b.com"}) == "feature"
    assert bl._default_template({"heading": "What clients say", "body": "They review us well."}) == "feature"


def test_the_fields_a_page_carries_pick_its_template():
    assert bl._default_template({"heading": "What clients say", "quote": "Great"}) == "testimonial"
    assert bl._default_template({"contact": {"email": "a@b.com"}}) == "cta_contact"
    assert bl._default_template({"steps": [{"title": "a"}]}) == "steps"
    assert bl._default_template({"cards": [{"title": "a"}]}) == "card_grid"


# --------------------------------------------------------------------------- #
# Errors carry where they are; the flyer plan
# --------------------------------------------------------------------------- #

import pytest  # noqa: E402


@pytest.mark.parametrize("plan,index,key", [
    ({"cover": {"title": ["a"]}}, 0, "cover.title"),
    ({"cover": {"title": "T", "tagline": "x"}}, 0, "cover.tagline"),
    ({"cover": {"title": "T"}, "pages": ["a page"]}, 1, "pages[0]"),
    ({"cover": {"title": "T"}, "pages": [{}, {"template": "card_grid", "cards": [{"bullets": "a, b"}]}]},
     2, "pages[1].cards[0].bullets"),
    ({"cover": {"title": "T"}, "pages": [{"template": "hero"}]}, 1, "pages[0].template"),
    ({"cover": {"title": "T"}, "pages": [{"template": "cta_contact", "contact": {"fax": "1"}}]},
     1, "pages[0].contact.fax"),
    ({"cover": {"title": "T"}, "pages": "one"}, None, "pages"),
])
def test_a_shape_error_says_which_plan_page_and_field(plan, index, key):
    with pytest.raises(bl.BrochurePlanError) as exc:
        bl.compose_brochure(plan)
    assert (exc.value.page_index, exc.value.slot_key, exc.value.chars_over) == (index, key, 0)


FLYER = {"type": "flyer", "source": "llm", "needs": [], "unplaced_copy": [], "variant": "event",
         "headline": "Open House", "highlight": "House", "subhead": "Come and see.",
         "details": [{"label": "Date", "value": "May 8"}, {"label": "", "value": ""}],
         "bullets": ["Live demo"], "price_line": "", "cta": {"label": "RSVP", "url": ""},
         "contact": {"phone": "555 0100 200", "email": ""}, "bg": "a clinic front desk",
         "creative_type": "flyer", "count": 1, "grounded": False, "rationale": "", "decisions": []}


def test_a_flyer_plan_becomes_one_page_with_only_what_it_carries():
    (page,) = bl.compose_flyer(FLYER)
    assert (page["template"], page["variant"], page["_index"], page["_label"]) == (
        "flyer", "event", 0, "The flyer")
    assert page["heading"] == "Open House" and page["bg"] == "a clinic front desk"
    assert [(d["label"], d["value"]) for d in page["details"]] == [("Date", "May 8")]   # the empty row is absent
    assert page["contact"] == {"phone": "555 0100 200"} and page["cta"] == {"label": "RSVP", "url": ""}
    assert page["price_line"] == ""


@pytest.mark.parametrize("change,needle,key", [
    ({"variant": "poster"}, "variant must be one of event, service, promo", "variant"),
    ({"variant": ""}, "names no variant", "variant"),
    ({"details": "Date: May 8"}, "details must be a list", "details"),
    ({"details": [{"label": "Date", "value": "May 8", "icon": "calendar"}]}, "'icon'", "details[0].icon"),
    ({"bullets": "a, b"}, "list of separate text items", "bullets"),
    ({"cta": "RSVP"}, "cta must be an object", "cta"),
    ({"cta": {"label": "RSVP", "colour": "red"}}, "'colour'", "cta.colour"),
    ({"contact": {"fax": "1"}}, "'fax'", "contact.fax"),
    ({"headline": {"en": "x"}}, "headline must be text", "headline"),
])
def test_a_wrong_flyer_shape_is_a_clear_error_on_page_zero(change, needle, key):
    with pytest.raises(bl.BrochurePlanError) as exc:
        bl.compose_flyer({**FLYER, **change})
    assert needle in str(exc.value)
    assert (exc.value.page_index, exc.value.slot_key) == (0, key)
    assert isinstance(exc.value, ValueError)


def test_a_flyer_variant_is_never_guessed_from_the_wording():
    plan = {k: v for k, v in FLYER.items() if k != "variant"}
    plan["headline"] = "Sale: 20% off this event"
    with pytest.raises(bl.BrochurePlanError, match="names no variant"):
        bl.compose_flyer(plan)
    with pytest.raises(bl.BrochurePlanError, match="must be an object"):
        bl.compose_flyer("a flyer")
