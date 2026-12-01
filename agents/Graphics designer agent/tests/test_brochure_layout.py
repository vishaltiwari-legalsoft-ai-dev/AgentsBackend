# tests/test_brochure_layout.py
"""Brochure layout engine — the page itself, asserted as geometry.

Everything here runs on the REAL brand fonts and palettes of the three
code-defined brands (the old suite measured text with Pillow's 10 px default
font, which is why overflow was never caught). Layout is pure measurement, so
the fit tests run at the true print resolution; only the pixel audits paint,
and those paint small.
"""
import copy
import functools
import inspect

import pytest
from PIL import Image

from graphics_designer_agent import registry
from graphics_designer_agent.creative import brochure_layout as bl
from graphics_designer_agent.creative import brochure_render as br
from graphics_designer_agent.creative import document_builder as db

BRANDS = ("legalsoft", "medvirtual", "remote_attorneys")
SIZES = ("letter", "a4", "legacy")

# --------------------------------------------------------------------------- #
# Stress plans (hand-written in the plan contract's shape; not model output)
# --------------------------------------------------------------------------- #

DENSE = {
    "type": "brochure", "source": "llm",
    "cover": {
        "title": "Experienced Virtual Professionals For Growing Practices Across The United States",
        "highlight": "Virtual Professionals",
        "subtitle": ("Pre-vetted, trained and managed remote staff who join your team in days — with "
                     "month-to-month terms, a dedicated success manager and no recruiting fees."),
        "bg": "bright modern office"},
    "pages": [
        {"template": "card_grid", "heading": "Six Roles You Can Fill This Month Without Adding Office Space",
         "highlight": "Fill This Month", "bg": "",
         "cards": [
             {"title": title, "initials": ini, "bullets": [
                 f"Answer every new inquiry within minutes, qualify it and book the consultation ({ini})",
                 f"Send reminders, collect documents and keep your calendar free of double bookings ({ini})",
                 f"Follow up on old leads every week so nothing your marketing paid for is wasted ({ini})"]}
             for title, ini in (("Client Intake & Scheduling Specialists", "CI"),
                                ("Billing, Collections & Bookkeeping", "BB"),
                                ("Case & Records Management", "CM"),
                                ("Document Preparation Support", "DP"),
                                ("Front-Desk & Reception Coverage", "FD"),
                                ("Marketing & Client Communications", "MC"))]},
        {"template": "steps", "heading": "How Onboarding Works, From First Call To First Completed Task",
         "highlight": "First Completed Task", "bg": "",
         "steps": [
             {"title": "Tell us what is slowing you down",
              "desc": "A twenty-minute call covers your workload, the software you use and the hours you need covered."},
             {"title": "Meet two or three matched candidates",
              "desc": "We shortlist from our vetted bench within three business days. You interview and choose."},
             {"title": "We handle contracts, equipment and security",
              "desc": "Confidentiality agreements, secure devices and compliance training are in place before day one."},
             {"title": "Guided first two weeks",
              "desc": "Your success manager sets up task lists, check-ins and a simple scorecard."},
             {"title": "Scale up, swap or pause any time",
              "desc": "Add hours or roles as you grow, replace a placement at no cost, stop with thirty days' notice."}]},
        {"template": "testimonial",
         "quote": ("Before we brought on our first virtual team member we were missing calls every single day "
                   "and intake was a mess. Within a month the phones were covered, the calendar was full and I "
                   "had my evenings back. A year later we have four people placed through this team, our "
                   "response time to new inquiries is under five minutes, and our clients tell us they have "
                   "never felt better looked after."),
         "author": "Jordan Ellis-Whitaker", "role": "Managing Partner, Ellis-Whitaker & Associates", "bg": ""},
        {"template": "cta_contact", "heading": "Book Your Free Twenty-Minute Staffing Consultation Today",
         "highlight": "Free Twenty-Minute",
         "body": "Tell us where your team is stretched and we will show you who could start within the week.",
         "bg": "skyline",
         "contact": {"name": "Alexandra Montgomery-Reyes, Director of Client Success",
                     "phone": "+1 (888) 555-0142 ext. 2207",
                     "email": "partnerships.newclients@virtualprofessionals-staffing.example",
                     "website": "https://www.virtualprofessionals-staffing.example/get-started/free-consultation?source=brochure",
                     "address": "2100 Avenue of the Stars, Suite 1450, Century City, Los Angeles, California 90067"}},
    ],
}

SPARSE = {
    "type": "brochure", "source": "manual",
    "cover": {"title": "Staffing, Solved", "highlight": "Solved", "subtitle": "", "bg": ""},
    "pages": [
        {"template": "card_grid", "heading": "What You Get", "highlight": "", "bg": "",
         "cards": [{"title": "Speed", "initials": "", "bullets": ["Start in days"]},
                   {"title": "Quality", "initials": "", "bullets": ["Vetted people"]},
                   {"title": "Flexibility", "initials": "", "bullets": ["Month to month"]}]},
        {"template": "steps", "heading": "Three Steps", "highlight": "Three", "bg": "",
         "steps": [{"title": "Call", "desc": "Tell us what you need."},
                   {"title": "Match", "desc": "Meet your candidates."},
                   {"title": "Start", "desc": "Delegate from day one."}]},
        {"template": "cta_contact", "heading": "Talk to us", "highlight": "", "body": "", "bg": "",
         "contact": {"website": "example.com"}},
    ],
}

ODD = {
    "type": "brochure", "source": "llm",
    "cover": {"title": "Remote Teams That Feel In-House", "highlight": "In-House",
              "subtitle": "One partner for hiring, onboarding and managing your remote staff.", "bg": ""},
    "pages": [
        {"template": "card_grid", "heading": "Five Ways We Help", "highlight": "We Help", "bg": "",
         "body": "Every engagement starts with a short discovery call and a written plan you approve.",
         "cards": [
             {"title": "Recruiting", "initials": "RE", "bullets": ["Sourcing, screening and reference checks handled"]},
             {"title": "Onboarding", "initials": "ON", "bullets": ["Equipment, security training and a first-week plan"]},
             {"title": "Supercalifragilisticexpialidocious-Administration", "initials": "ADMIN",
              "bullets": ["Read https://handbook.remote-team-operations.example/policies/timekeeping-and-attendance/2027-edition.pdf first"]},
             {"title": "Payroll & Compliance", "initials": "PC", "bullets": ["Contracts, payments and local rules managed"]},
             {"title": "Performance", "initials": "PF", "bullets": ["Monthly scorecards and a named success manager"]}]},
        {"template": "card_grid", "heading": "Seven Practice Areas We Staff", "highlight": "Seven", "bg": "",
         "cards": [{"title": t, "initials": i, "bullets": [b]} for t, i, b in (
             ("Personal Injury", "PI", "Records, demands and lien tracking"),
             ("Family Law", "FL", "Disclosures, scheduling and client updates"),
             ("Immigration", "IM", "Form preparation and evidence packets"),
             ("Estate Planning", "EP", "Drafting support and signing coordination"),
             ("Employment", "EM", "Intake screening and document review"),
             ("Real Estate", "RE", "Closing checklists and title follow-up"),
             ("Business Law", "BL", "Entity filings and contract management"))]},
        {"template": "steps", "heading": "Four Steps To Your New Hire", "highlight": "New Hire", "bg": "",
         "steps": [{"title": "Discovery call", "desc": "We learn your workload and tools."},
                   {"title": "Shortlist", "desc": "You meet matched candidates within three days."},
                   {"title": "Onboarding", "desc": "Security, equipment and training are handled."},
                   {"title": "Ongoing support", "desc": "A success manager checks in every month."}]},
        {"template": "feature", "heading": "What Is Included", "highlight": "Included", "bg": "",
         "body": "Every placement comes with the same service package, whatever the role.",
         "bullets": ["A dedicated success manager", "Replacement at no cost if the fit is not right",
                     "Secure equipment and password management", "Month-to-month terms"]},
        {"template": "cta_contact", "heading": "Ready when you are", "highlight": "", "bg": "",
         "body": "Book a call at https://remote-teams.example/book and we will send a written plan.",
         "contact": {}},
    ],
}

PLANS = {"dense": DENSE, "sparse": SPARSE, "odd": ODD}
MATRIX = [(p, b, s) for p in PLANS for b in BRANDS for s in SIZES]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

@functools.lru_cache(maxsize=None)
def _kit(brand: str):
    pack = registry.get_pack(brand)
    loader, _state = db._brochure_font_loader(pack)
    return pack, db._brand_palette(pack), loader, pack.logo_path.read_bytes()


def _lay(plan: dict, brand: str = "legalsoft", size: str = "letter", *, dpi: int = br.PRINT_DPI,
         logo: object = "brand") -> list[bl.PageLayout]:
    _pack, palette, loader, bundled = _kit(brand)
    return bl.layout_brochure(bl.compose_brochure(plan), spec=br.page_spec(size, dpi=dpi),
                              palette=palette, font_loader=loader,
                              logo=bundled if logo == "brand" else logo)


@functools.lru_cache(maxsize=None)
def _matrix(plan_name: str, brand: str, size: str) -> tuple:
    return tuple(_lay(PLANS[plan_name], brand, size))


def _inside(inner, outer) -> bool:
    return inner[0] >= outer[0] and inner[1] >= outer[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def _squash(text: str) -> str:
    return "".join(str(text).split())


def _shown(layouts) -> str:
    """Every character the pages show, whitespace removed (a long token broken
    across lines is still one run of characters)."""
    return "\n".join(_squash("".join(ln.text for ln in tb.lines)) for lay in layouts for tb in lay.texts)


def _plan_strings(plan: dict) -> list[str]:
    out: list[str] = []
    cover = plan.get("cover") or {}
    out += [cover.get("title", ""), cover.get("subtitle", "")]
    for page in plan.get("pages", []):
        out += [page.get(k, "") for k in ("heading", "body", "quote", "author", "role")]
        out += list(page.get("bullets") or [])
        for card in page.get("cards") or []:
            out += [card.get("title", ""), card.get("initials", ""), card.get("desc", "")]
            out += list(card.get("bullets") or [])
        for step in page.get("steps") or []:
            out += [step.get("title", ""), step.get("desc", "")]
        out += list((page.get("contact") or {}).values())
    return [s for s in out if s]


def _cards(layout) -> list:
    """The white card panels of a page (cards cast a shadow; pills and badges do not)."""
    return [op for op in layout.ops if op.kind == "panel" and op.args.get("shadow")
            and op.args.get("fill") == br.WHITE]


def _font_file(tb) -> str:
    return str(tb.font.path).replace("\\", "/").rsplit("/", 1)[-1]


# --------------------------------------------------------------------------- #
# B5 — nothing leaves its container (stress content × three brands × page sizes)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_no_text_or_shape_leaves_its_container(plan_name, brand, size):
    layouts = _matrix(plan_name, brand, size)
    assert layouts
    for n, lay in enumerate(layouts, 1):
        page = (0, 0, *lay.spec.size)
        assert _inside(lay.safe, page)
        for op in lay.ops:
            where = f"{plan_name}/{brand}/{size} page {n} {op.kind} {getattr(op.args.get('block'), 'slot', '')}"
            assert op.container is not None, where
            assert _inside(op.box, op.container), f"{where}: {op.box} leaves {op.container}"
            assert _inside(op.container, lay.safe), f"{where}: container {op.container} leaves the safe area"
        for tb in lay.texts:
            for line in tb.lines:      # no single line is wider than the box that holds its block
                assert line.x >= tb.box[0] - 1 and line.x + line.width <= tb.box[2] + 1


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_cards_never_overlap_each_other_or_the_footer(plan_name, brand, size):
    for lay in _matrix(plan_name, brand, size):
        cards = [op.box for op in _cards(lay)]
        for i, a in enumerate(cards):
            for b in cards[i + 1:]:
                assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (a, b)
        if lay.logo_box and lay.template not in ("cover", "cta_contact"):
            assert all(c[3] < lay.logo_box[1] for c in cards)


def test_a_long_url_or_word_is_broken_inside_its_card_not_spilled():
    lay = next(lay for lay in _matrix("odd", "medvirtual", "legacy")
               if any("Supercali" in tb.text for tb in lay.texts))
    url = next(tb for tb in lay.texts if "handbook.remote-team" in tb.text)
    word = next(tb for tb in lay.texts if "Supercali" in tb.text)
    assert len(url.lines) > 1 and len(word.lines) > 1          # broken…
    op_url = next(op for op in lay.ops if op.args.get("block") is url)
    op_word = next(op for op in lay.ops if op.args.get("block") is word)
    assert _inside(url.box, op_url.container) and _inside(word.box, op_word.container)   # …and contained
    assert _squash("".join(ln.text for ln in url.lines)) == _squash(url.text)          # …and complete


def test_a_pill_wraps_its_title_rather_than_outgrow_the_card():
    lay = next(lay for lay in _matrix("odd", "remote_attorneys", "legacy")
               if any("Supercali" in tb.text for tb in lay.texts))
    title = next(op for op in lay.ops if op.kind == "text" and "Supercali" in op.args["block"].text)
    pill = title.container
    card = next(c.box for c in _cards(lay) if _inside(pill, c.box))
    assert _inside(title.box, pill) and _inside(pill, card)


# --------------------------------------------------------------------------- #
# B8 / B9 / B19 — contrast, declared and painted
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_every_text_background_pair_meets_contrast(plan_name, brand, size):
    for lay in _matrix(plan_name, brand, size):
        for tb in lay.texts:
            assert tb.bg, tb.slot
            for line in tb.lines:
                for _text, color in line.runs:
                    for under in tb.bg:
                        assert br.contrast_ratio(color, under) >= br.MIN_CONTRAST, \
                            f"{brand} {tb.slot}: {color} on {under}"
            assert tb.contrast >= br.MIN_CONTRAST


def _photo(color) -> Image.Image:
    return Image.new("RGB", (64, 64), color)


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("plan_name", ["dense", "sparse"])
@pytest.mark.parametrize("photo", [(255, 255, 255), (0, 0, 0), None])
def test_contrast_holds_against_the_pixels_actually_painted(plan_name, brand, photo):
    """Paint each page WITHOUT its type and check every text colour against
    every pixel that will sit under it — for a pure white photo, a pure black
    photo and no photo at all. This is what "readable wherever the photo is
    bright" means: no text may depend on the photo."""
    for lay in _lay(PLANS[plan_name], brand, "letter", dpi=60):
        under = bl.render_layout(lay, photo=_photo(photo) if photo else None, draw_text=False)
        for tb in lay.texts:
            box = (max(0, tb.box[0]), max(0, tb.box[1]),
                   min(under.width, tb.box[2]), min(under.height, tb.box[3]))
            pixels = [c for _n, c in under.crop(box).getcolors(maxcolors=1 << 20)]
            for line in tb.lines:
                for _text, color in line.runs:
                    worst = min(br.contrast_ratio(color, px) for px in pixels)
                    assert worst >= br.MIN_CONTRAST - 0.05, \
                        f"{brand} {tb.slot}: {color} is {worst:.2f} against what is painted under it"


@pytest.mark.parametrize("brand", BRANDS)
def test_no_text_is_ever_placed_on_a_photo(brand):
    for lay in _matrix("dense", brand, "letter"):
        if lay.photo is None:
            continue
        s = lay.photo.box
        for tb in lay.texts:
            b = tb.box
            assert b[2] <= s[0] or b[0] >= s[2] or b[3] <= s[1] or b[1] >= s[3], \
                f"{tb.slot} overlaps the {lay.photo.kind} photo slot"


@pytest.mark.parametrize("brand", BRANDS)
def test_brand_cta_colour_and_gradient_are_used(brand):
    _pack, palette, _loader, _logo = _kit(brand)
    theme = bl.Theme.from_palette(palette)
    assert theme.cta == br.hex_to_rgb(palette["cta_from"]) and theme.cta_to == br.hex_to_rgb(palette["cta_to"])
    lay = _matrix("dense", brand, "letter")[1]
    pills = [op for op in lay.ops if op.kind == "panel" and op.args.get("fill") == theme.cta]
    assert len(pills) >= 6                                        # every card title sits on the CTA colour
    ramp = [c for _pos, c in _matrix("dense", brand, "letter")[0].photo.fallback]
    assert theme.tint in ramp and theme.mid in ramp and theme.brand in ramp   # the kit's own gradient


# --------------------------------------------------------------------------- #
# B6 — no approved content is dropped, and none is invented
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_every_plan_string_is_on_a_page(plan_name, brand, size):
    shown = _shown(_matrix(plan_name, brand, size))
    for text in _plan_strings(PLANS[plan_name]):
        assert _squash(text) in shown, f"dropped: {text!r}"


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_pages_show_only_what_the_plan_says(plan_name, brand, size):
    """No default heading, sentence, name or contact detail: every piece of
    text on a page is a plan string (step numerals aside)."""
    allowed = {_squash(s) for s in _plan_strings(PLANS[plan_name])}
    for lay in _matrix(plan_name, brand, size):
        for tb in lay.texts:
            if tb.slot.endswith(".number"):
                assert tb.text.isdigit()
                continue
            assert _squash(tb.text) in allowed, f"invented text on the page: {tb.text!r} ({tb.slot})"


def test_the_fourth_and_fifth_step_are_no_longer_dropped():
    lay = next(lay for lay in _matrix("dense", "legalsoft", "letter") if lay.template == "steps")
    numbers = sorted(int(tb.text) for tb in lay.texts if tb.slot.endswith(".number"))
    assert numbers == [1, 2, 3, 4, 5]
    assert sum(1 for tb in lay.texts if tb.kind == "step_title") == 5


def test_the_seventh_card_is_no_longer_dropped():
    pages = [lay for lay in _matrix("odd", "legalsoft", "letter")
             if lay.page.get("heading") == "Seven Practice Areas We Staff"]
    titles = [tb.text for lay in pages for tb in lay.texts if tb.kind == "card_title"]
    assert len(titles) == 7 and "Business Law" in titles


def test_too_many_cards_continue_on_another_page_with_nothing_lost():
    cards = [{"title": f"Role number {i}", "initials": "",
              "bullets": [f"First long responsibility of role {i} that needs a couple of lines to say",
                          f"Second long responsibility of role {i} that also runs to two full lines",
                          f"Third long responsibility of role {i}, the last one on this card"]}
             for i in range(1, 15)]
    plan = {"cover": {"title": "T"}, "pages": [{"template": "card_grid", "heading": "Roles", "cards": cards}]}
    layouts = _lay(plan, "medvirtual", "legacy")[1:]
    assert len(layouts) >= 2 and layouts[0].continued is False and all(l.continued for l in layouts[1:])
    titles = [tb.text for lay in layouts for tb in lay.texts if tb.kind == "card_title"]
    assert titles == [f"Role number {i}" for i in range(1, 15)]            # all 14, in order
    assert all(any(tb.kind == "heading" and tb.text == "Roles" for tb in lay.texts) for lay in layouts)
    counts = [sum(1 for tb in lay.texts if tb.kind == "card_title") for lay in layouts]
    assert max(counts) - min(counts) <= 1                                   # split evenly, no straggler page
    for lay in layouts:
        for op in lay.ops:
            assert _inside(op.box, op.container)


def test_a_highlight_survives_being_wrapped_across_lines():
    plan = {"cover": {"title": "Experienced Virtual Professionals For Growing Practices",
                      "highlight": "Virtual Professionals For Growing"}, "pages": []}
    title = _lay(plan, "legalsoft", "legacy")[0].texts[0]
    assert len(title.lines) >= 2
    base = title.lines[0].runs[0][1]
    highlighted = [(i, text) for i, ln in enumerate(title.lines) for text, color in ln.runs if color != base]
    assert len({i for i, _t in highlighted}) >= 2                          # on more than one line
    assert _squash("".join(t for _i, t in highlighted)) == _squash("Virtual Professionals For Growing")


def test_a_highlight_that_is_not_in_the_text_is_reported_not_silently_ignored():
    plan = {"cover": {"title": "Staffing, Solved", "highlight": "Sorted"}, "pages": []}
    lay = _lay(plan)[0]
    assert len({c for ln in lay.texts[0].lines for _t, c in ln.runs}) == 1
    assert any("highlight" in w and "cover.title" in w for w in lay.warnings)


# --------------------------------------------------------------------------- #
# B1 — nothing hardcoded; absent fields are omitted
# --------------------------------------------------------------------------- #

def test_the_hardcoded_closing_sentence_is_gone():
    for module in (bl, br):
        source = inspect.getsource(module)
        for phrase in ("streamline your firm", "virtual legal staff", "Contact us today",
                       "Get in touch", "Happy Client"):
            assert phrase not in source, f"{phrase!r} is still in {module.__name__}"


def test_a_closing_page_shows_its_heading_and_nothing_else_when_that_is_all_the_plan_has():
    plan = {"cover": {"title": "T"}, "pages": [
        {"template": "cta_contact", "heading": "Book a free staffing call", "body": "", "contact": {}}]}
    closing = _lay(plan, "medvirtual")[1]
    assert [tb.text for tb in closing.texts] == ["Book a free staffing call"]
    assert not closing.links
    assert not [op for op in closing.ops if op.kind == "icon"]


def test_the_closing_body_is_drawn_only_when_the_plan_has_one():
    base = {"template": "cta_contact", "heading": "Talk to us", "contact": {"phone": "(888) 555-0142"}}
    without = _lay({"cover": {"title": "T"}, "pages": [base]})[1]
    with_body = _lay({"cover": {"title": "T"}, "pages": [{**base, "body": "We reply within a day."}]})[1]
    assert not [tb for tb in without.texts if tb.kind == "cta_body"]
    assert [tb.text for tb in with_body.texts if tb.kind == "cta_body"] == ["We reply within a day."]


def test_contact_name_and_address_are_drawn_when_present_and_only_then():
    contact = {"name": "Priya Nair", "phone": "(415) 555-0199", "email": "priya@medvirtual.example",
               "website": "medvirtual.example/scribes", "address": "1 Main Street, Springfield"}
    full = _lay({"cover": {"title": "T"}, "pages": [{"template": "cta_contact", "contact": contact}]})[1]
    shown = {tb.slot.rsplit(".", 1)[-1]: tb.text for tb in full.texts}
    assert shown == contact
    assert [op.args["icon"] for op in full.ops if op.kind == "icon"] == list(bl.CONTACT_KEYS)
    only_site = _lay({"cover": {"title": "T"}, "pages": [
        {"template": "cta_contact", "contact": {"website": "medvirtual.example"}}]})[1]
    assert [tb.text for tb in only_site.texts] == ["medvirtual.example"]
    assert [op.args["icon"] for op in only_site.ops if op.kind == "icon"] == ["website"]


def test_a_testimonial_is_set_as_given_with_role_and_without_added_quote_marks():
    page = {"template": "testimonial", "quote": "They gave us our evenings back.",
            "author": "Jordan Ellis", "role": "Managing Partner"}
    lay = _lay({"cover": {"title": "T"}, "pages": [page]})[1]
    assert {tb.kind: tb.text for tb in lay.texts} == {
        "quote": "They gave us our evenings back.", "author": "Jordan Ellis", "role": "Managing Partner"}
    no_role = _lay({"cover": {"title": "T"}, "pages": [{k: v for k, v in page.items() if k != "role"}]})[1]
    assert "role" not in {tb.kind for tb in no_role.texts}


def test_a_card_without_initials_has_no_badge_and_a_card_without_title_has_no_pill():
    plan = {"cover": {"title": "T"}, "pages": [{"template": "card_grid", "heading": "H", "cards": [
        {"title": "Speed", "initials": "", "bullets": ["Start in days"]},
        {"title": "", "initials": "", "bullets": ["Only a bullet"]}]}]}
    lay = _lay(plan)[1]
    assert not [tb for tb in lay.texts if tb.kind == "badge"]
    assert [tb.text for tb in lay.texts if tb.kind == "card_title"] == ["Speed"]


@pytest.mark.parametrize("page,what", [
    ({"template": "card_grid", "heading": "Roles", "cards": []}, "card"),
    ({"template": "steps", "heading": "How", "steps": [{"title": "", "desc": ""}]}, "steps"),
    ({"template": "testimonial", "quote": "", "author": "Someone"}, "quote"),
    ({"template": "cta_contact", "heading": "", "body": "", "contact": {}}, "closing"),
    ({"template": "feature", "heading": "Only a heading"}, "no text under it"),
])
def test_a_page_with_nothing_to_show_is_an_error_not_a_blank_page(page, what):
    with pytest.raises(bl.BrochurePlanError) as exc:
        _lay({"cover": {"title": "T"}, "pages": [page]})
    assert "Page 2" in str(exc.value) and what in str(exc.value)


def test_a_cover_with_no_title_is_an_error():
    with pytest.raises(bl.BrochurePlanError, match="cover has no title"):
        _lay({"cover": {"title": "", "subtitle": ""}, "pages": []})


# --------------------------------------------------------------------------- #
# B13 / B17 — the plan's shape is validated up front; templates are not guessed
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("plan,needle", [
    ("not a plan", "must be an object"),
    ({"cover": "Title"}, "cover must be an object"),
    ({"cover": {"title": ["a", "b"]}}, "cover.title must be text"),
    ({"cover": {"title": "T"}, "pages": "one page"}, "pages must be a list"),
    ({"cover": {"title": "T"}, "pages": ["a page"]}, "pages[0] must be an object"),
    ({"cover": {"title": "T"}, "pages": [{"template": "hero"}]}, "template 'hero' that does not exist"),
    ({"cover": {"title": "T"}, "pages": [{"template": "card_grid", "cards": {"title": "x"}}]},
     "pages[0].cards must be a list"),
    ({"cover": {"title": "T"}, "pages": [{"template": "card_grid", "cards": ["Speed"]}]},
     "pages[0].cards[0] must be an object"),
    ({"cover": {"title": "T"}, "pages": [{"template": "card_grid", "cards": [{"title": "x", "bullets": "one, two"}]}]},
     "pages[0].cards[0].bullets must be a list of separate text items"),
    ({"cover": {"title": "T"}, "pages": [{"template": "feature", "bullets": "one"}]},
     "pages[0].bullets must be a list of separate text items"),
    ({"cover": {"title": "T"}, "pages": [{"template": "steps", "steps": [{"title": {"en": "x"}}]}]},
     "pages[0].steps[0].title must be text"),
    ({"cover": {"title": "T"}, "pages": [{"template": "cta_contact", "contact": "Call 555-0100"}]},
     "pages[0].contact must be an object"),
    ({"cover": {"title": "T"}, "pages": [{"template": "cta_contact", "contact": {"fax": "555"}}]},
     "'fax'"),
    ({"cover": {"title": "T"}, "pages": [{"template": "steps", "steps": [{"title": "a"}], "bullets": ["lost?"]}]},
     "'bullets'"),
    ({"cover": {"title": "T", "tagline": "x"}}, "'tagline'"),
])
def test_a_wrong_shape_is_a_clear_error_before_anything_is_drawn(plan, needle):
    with pytest.raises(bl.BrochurePlanError) as exc:
        bl.compose_brochure(plan)
    assert needle in str(exc.value)
    assert isinstance(exc.value, ValueError)        # the HTTP layer already answers 400 for these


def test_a_string_where_a_list_belongs_is_never_drawn_one_character_at_a_time():
    plan = {"cover": {"title": "T"}, "pages": [
        {"template": "card_grid", "heading": "H", "cards": [{"title": "Speed", "bullets": "Fast onboarding"}]}]}
    with pytest.raises(bl.BrochurePlanError, match="single piece of text"):
        _lay(plan)


def test_the_number_of_pages_is_capped():
    page = {"template": "feature", "heading": "H", "body": "Text."}
    bl.compose_brochure({"cover": {"title": "T"}, "pages": [page] * (bl.MAX_PAGES - 1)})
    with pytest.raises(bl.BrochurePlanError, match=f"most it can have is {bl.MAX_PAGES}"):
        bl.compose_brochure({"cover": {"title": "T"}, "pages": [page] * bl.MAX_PAGES})


def test_copy_that_would_need_more_than_the_page_cap_is_refused():
    bullet = "A long bullet that takes up its share of room and then some more, running to three lines"
    cards = [{"title": f"Card {i}", "bullets": [bullet] * 4} for i in range(40)]
    pages = [{"template": "card_grid", "heading": "Many", "cards": cards}] * 4
    with pytest.raises(bl.BrochurePlanError, match="most it can have") as exc:
        _lay({"cover": {"title": "T"}, "pages": pages}, "legalsoft", "legacy")
    assert not isinstance(exc.value, bl.BrochureFitError)     # too many pages, not one slot too long


@pytest.mark.parametrize("page", [
    {"heading": "Document Review", "bullets": ["Fast", "Accurate", "Secure"]},      # "review" used to mean testimonial
    {"heading": "Client Intake Services", "body": "What our clients say matters."},  # "client", "say"
    {"heading": "Call Handling", "body": "We answer every call and email."},         # "call", "email" used to mean contact
    {"heading": "Outreach", "body": "We reach your leads by phone."},
])
def test_a_template_is_never_guessed_from_the_wording(page):
    composed = bl.compose_brochure({"cover": {"title": "T"}, "pages": [page]})[1]
    assert composed["template"] == "feature"
    shown = _shown(_lay({"cover": {"title": "T"}, "pages": [page]})[1:])
    for text in [page["heading"], page.get("body", ""), *page.get("bullets", [])]:
        assert _squash(text) in shown                      # and its content is all still there


@pytest.mark.parametrize("page,template", [
    ({"heading": "How", "steps": [{"title": "a", "desc": "b"}]}, "steps"),
    ({"heading": "Roles", "cards": [{"title": "a", "bullets": ["b"]}]}, "card_grid"),
    ({"quote": "Great.", "author": "A"}, "testimonial"),
    ({"heading": "Talk", "contact": {"phone": "555 0100 200"}}, "cta_contact"),
    ({"heading": "About", "body": "Text."}, "feature"),
])
def test_a_page_without_a_template_gets_the_one_that_can_show_its_fields(page, template):
    assert bl.compose_brochure({"cover": {"title": "T"}, "pages": [page]})[1]["template"] == template


# --------------------------------------------------------------------------- #
# B4 — logo
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("brand", BRANDS)
def test_the_logo_is_on_the_cover_and_on_every_inner_page(brand):
    layouts = _matrix("dense", brand, "letter")
    for lay in layouts:
        assert lay.logo_box is not None
        assert [op for op in lay.ops if op.kind == "logo" and op.box == lay.logo_box]
    cover, inner = layouts[0], layouts[1]
    cover_h = cover.logo_box[3] - cover.logo_box[1]
    inner_h = inner.logo_box[3] - inner.logo_box[1]
    assert inner_h < cover_h                                  # a small one on inner pages
    assert inner.logo_box[1] > inner.spec.size[1] * 0.9       # in the footer


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_the_logo_never_collides_with_any_text(plan_name, brand, size):
    for lay in _matrix(plan_name, brand, size):
        box = lay.logo_box
        for tb in lay.texts:
            b = tb.box
            assert b[2] <= box[0] or b[0] >= box[2] or b[3] <= box[1] or b[1] >= box[3], \
                f"{tb.slot} overlaps the logo"


def test_the_logo_is_really_painted():
    cover_plan = {"cover": {"title": "Staffing, Solved"}, "pages": []}
    with_logo = _lay(cover_plan, "legalsoft", "letter", dpi=60)[0]
    without = _lay(cover_plan, "legalsoft", "letter", dpi=60, logo=None)[0]
    a, b = bl.render_layout(with_logo), bl.render_layout(without)
    assert a.crop(with_logo.logo_box).tobytes() != b.crop(with_logo.logo_box).tobytes()
    assert without.logo_box is None and not [op for op in without.ops if op.kind == "logo"]


@pytest.mark.parametrize("plan_name", list(PLANS))
def test_a_missing_logo_changes_nothing_else_on_the_page(plan_name):
    """Room for the logo is reserved either way, so the fit check (which never
    looks for a logo) and the real render always agree."""
    with_logo = _matrix(plan_name, "remote_attorneys", "a4")
    without = _lay(PLANS[plan_name], "remote_attorneys", "a4", logo=None)
    assert len(with_logo) == len(without)
    for a, b in zip(with_logo, without):
        assert [(tb.slot, tb.box, tb.size) for tb in a.texts] == [(tb.slot, tb.box, tb.size) for tb in b.texts]


def test_a_white_logo_gets_a_plate_so_it_cannot_vanish_on_a_light_page():
    white = Image.new("RGBA", (300, 80), (0, 0, 0, 0))
    for x in (10, 110, 210):                                  # a white mark with gaps, on transparency
        white.paste((255, 255, 255, 255), (x, 10, x + 70, 70))
    cover = _lay({"cover": {"title": "T"}, "pages": []}, logo=white)[0]
    logo_op = next(i for i, op in enumerate(cover.ops) if op.kind == "logo")
    assert logo_op > 0
    plate = cover.ops[logo_op - 1]
    assert plate.kind == "panel" and _inside(cover.logo_box, plate.box)
    assert br.contrast_ratio((255, 255, 255), plate.args["fill"]) >= 3
    # The brand's own (blue-on-transparent) logo needs none.
    plain = _matrix("sparse", "legalsoft", "letter")[0]
    assert plain.ops[0].kind == "logo"


def test_a_logo_saved_on_its_own_tile_is_not_given_a_second_plate():
    cover = _matrix("sparse", "remote_attorneys", "letter")[0]   # the bundled RA logo is an opaque tile
    logo_op = next(i for i, op in enumerate(cover.ops) if op.kind == "logo")
    assert logo_op == 0


# --------------------------------------------------------------------------- #
# B7 — type hierarchy
# --------------------------------------------------------------------------- #

_BODY_KINDS = {"card_body", "step_body", "quote", "role", "contact", "cta_body", "intro",
               "cover_subtitle", "feature_body"}
_HEAD_KINDS = {"cover_title", "heading", "card_title", "step_title", "author", "cta_heading",
               "contact_name", "badge"}


@pytest.mark.parametrize("brand,regular,bold", [
    ("legalsoft", "Causten-Regular.otf", "Causten-Bold.otf"),
    ("medvirtual", "BeVietnam-Regular.ttf", "BeVietnam-Bold.ttf"),
    ("remote_attorneys", "SFUIText-Regular.ttf", "BeVietnam-Bold.ttf"),
])
def test_body_copy_is_regular_and_headings_are_bold_in_the_brands_own_faces(brand, regular, bold):
    seen = set()
    for plan_name in PLANS:
        for lay in _matrix(plan_name, brand, "letter"):
            for tb in lay.texts:
                seen.add(tb.kind)
                if tb.kind in _BODY_KINDS:
                    assert (tb.font_role, _font_file(tb)) == ("body", regular), tb.slot
                else:
                    assert tb.kind in _HEAD_KINDS, tb.kind
                    assert (tb.font_role, _font_file(tb)) == ("heading", bold), tb.slot
    assert _BODY_KINDS <= seen and _HEAD_KINDS <= seen          # every role was exercised


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_line_spacing_comes_from_the_font_size_not_the_fonts_metrics(plan_name, brand, size):
    """Be Vietnam declares ascent + descent of ~1.5 em; the old spacing
    multiplied that by 1.45 and cards overflowed. Line height is now a fixed
    multiple of the size, the same in every typeface."""
    for lay in _matrix(plan_name, brand, size):
        for tb in lay.texts:
            factor = bl.TYPE[tb.kind][4]
            assert abs(tb.line_h - tb.size * factor) <= 1.0
            assert tb.line_h <= tb.size * 1.5 + 1
            baselines = [ln.baseline for ln in tb.lines]
            assert all(b2 - b1 >= tb.line_h for b1, b2 in zip(baselines, baselines[1:]))


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_type_never_goes_below_its_roles_minimum_size(plan_name, brand, size):
    for lay in _matrix(plan_name, brand, size):
        for tb in lay.texts:
            minimum_pt = bl.TYPE[tb.kind][2]
            assert tb.size / lay.spec.scale >= minimum_pt - 0.2, f"{tb.slot} set at {tb.size / lay.spec.scale:.1f} pt"
            assert tb.size >= tb.min_size


def test_the_heading_is_larger_than_the_body_it_sits_above():
    for brand in BRANDS:
        lay = _matrix("dense", brand, "letter")[1]
        heading = next(tb for tb in lay.texts if tb.kind == "heading")
        assert all(heading.size > tb.size * 1.6 for tb in lay.texts if tb.kind == "card_body")
        title = next(tb for tb in lay.texts if tb.kind == "card_title")
        assert title.size >= max(tb.size for tb in lay.texts if tb.kind == "card_body")


# --------------------------------------------------------------------------- #
# Layout rhythm
# --------------------------------------------------------------------------- #

def _largest_empty_band(lay) -> float:
    """Share of the page height taken by the tallest horizontal band with
    nothing in it (the footer line and logo do not count as content)."""
    height = lay.spec.size[1]
    spans = [(op.box[1], op.box[3]) for op in lay.ops
             if not (op.kind == "logo" or (op.kind == "panel" and op.box[3] - op.box[1] <= 6))]
    if lay.photo:
        spans.append((lay.photo.box[1], lay.photo.box[3]))
    spans.sort()
    gap, cursor = 0, 0
    for top, bottom in spans:
        gap = max(gap, top - cursor)
        cursor = max(cursor, bottom)
    return max(gap, height - cursor) / height


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_no_page_is_left_half_empty(plan_name, brand, size):
    for n, lay in enumerate(_matrix(plan_name, brand, size), 1):
        assert _largest_empty_band(lay) < 0.30, f"page {n} ({lay.template}) has a dead band"


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_content_sits_under_its_heading_with_one_consistent_gap(plan_name, brand, size):
    for lay in _matrix(plan_name, brand, size):
        if lay.template not in ("card_grid", "steps", "feature"):
            continue
        heads = [tb for tb in lay.texts if tb.kind in ("heading", "intro")]
        cards = _cards(lay)
        if not heads or not cards:
            continue
        gap_pt = (min(c.box[1] for c in cards) - max(tb.box[3] for tb in heads)) / lay.spec.scale
        assert 8 <= gap_pt <= 64, f"{lay.template}: {gap_pt:.0f} pt between heading and content"


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("count", [2, 3, 4, 5, 6, 7])
def test_a_card_grid_is_balanced_whatever_the_count(brand, count):
    cards = [{"title": f"Card {i}", "initials": "", "bullets": ["A short point", "Another short point"]}
             for i in range(count)]
    lay = _lay({"cover": {"title": "T"}, "pages": [{"template": "card_grid", "heading": "H", "cards": cards}]},
               brand)[1]
    boxes = sorted((op.box for op in _cards(lay)), key=lambda b: (b[1], b[0]))
    assert len(boxes) == count
    rows: dict[int, list] = {}
    for b in boxes:
        rows.setdefault(b[1], []).append(b)
    left = min(b[0] for b in boxes)
    right = max(b[2] for b in boxes)
    for row in rows.values():
        assert len({b[3] - b[1] for b in row}) == 1            # one height per row
        assert len({b[2] - b[0] for b in row}) == 1            # one width per row
        assert row[0][0] == left and abs(row[-1][2] - right) <= 2   # every row spans the full width: no orphan


_THREE_STEPS = {"cover": {"title": "T"}, "pages": [{
    "template": "steps", "heading": "Fully Staffed In Three Steps", "highlight": "Three Steps",
    "steps": [
        {"title": "Tell us what slows you down",
         "desc": "A short call covers your workload, your software and the hours you need."},
        {"title": "Meet matched candidates",
         "desc": "We shortlist from our vetted bench within three business days."},
        {"title": "Start delegating", "desc": "Your hire is onboarded, equipped and working inside a week."}]}]}


@pytest.mark.parametrize("brand", BRANDS)
def test_three_steps_stand_side_by_side_on_common_baselines(brand):
    lay = _lay(_THREE_STEPS, brand, "letter")[1]
    cards = _cards(lay)
    assert len(cards) == 3 and len({(c.box[1], c.box[3]) for c in cards}) == 1     # one row, one height
    titles = [tb for tb in lay.texts if tb.kind == "step_title"]
    descs = [tb for tb in lay.texts if tb.kind == "step_body"]
    assert len({tb.lines[0].baseline for tb in titles}) == 1
    assert len({tb.lines[0].baseline for tb in descs}) == 1
    badges = [tb for tb in lay.texts if tb.slot.endswith(".number")]
    assert len({tb.lines[0].baseline for tb in badges}) == 1
    assert _largest_empty_band(lay) < 0.30


@pytest.mark.parametrize("brand", BRANDS)
def test_three_one_line_steps_become_a_numbered_list_not_squat_columns_on_an_empty_page(brand):
    """Side by side, three one-line steps left the page more than half empty.
    The fuller arrangement is taken instead — cards are not stretched to fake it."""
    lay = _matrix("sparse", brand, "letter")[2]
    cards = sorted(op.box for op in _cards(lay))
    assert len(cards) == 3 and len({(c[0], c[2]) for c in cards}) == 1             # full-width rows
    assert len({c[3] - c[1] for c in cards}) == 1
    assert sorted(int(tb.text) for tb in lay.texts if tb.slot.endswith(".number")) == [1, 2, 3]


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("size", SIZES)
def test_card_content_starts_at_the_top_padding_and_spare_space_is_at_the_bottom(brand, size):
    """Every card of a grid starts its content at the same distance from its
    top edge — the same distance its sides have — whatever its row's height.
    The tallest card of a row is snug; a shorter one has its spare space below
    its content, never split above and below."""
    cards = [{"title": "Virtual Paralegals", "initials": "VP",
              "bullets": ["Draft pleadings, discovery responses and demand letters under supervision",
                          "Manage case files, deadlines and court e-filing in your software"]},
             {"title": "Virtual Receptionists", "initials": "VR", "bullets": ["Greet callers by name"]},
             {"title": "Billing", "initials": "BB", "bullets": ["Prepare invoices", "Chase receivables"]},
             {"title": "Intake", "initials": "LI", "bullets": ["Answer every inquiry within minutes"]}]
    lay = _lay({"cover": {"title": "T"}, "pages": [
        {"template": "card_grid", "heading": "Staffing Built Around Your Caseload", "cards": cards}]},
        brand, size)[1]
    tops, sides, bottoms = set(), set(), {}
    for card in _cards(lay):
        inside = [op for op in lay.ops if op.container == card.box and op is not card]
        assert inside
        tops.add(min(op.box[1] for op in inside) - card.box[1])
        sides.add(min(op.box[0] for op in inside) - card.box[0])
        bottoms.setdefault(card.box[1], []).append(card.box[3] - max(op.box[3] for op in inside))
    assert len(tops) == 1 and len(sides) == 1                      # one inner padding, every card
    (top,), (side,) = tops, sides
    assert abs(top - side) <= 1
    for row in bottoms.values():
        assert len(row) == 2
        assert abs(min(row) - top) <= lay.spec.scale * 3           # the tallest card of the row is snug
        assert max(row) > min(row)                                 # the shorter one keeps its spare below


@pytest.mark.parametrize("brand", BRANDS)
def test_uneven_step_titles_still_share_baselines(brand):
    """Side by side, a title that runs to two lines must not push its own
    description below its neighbours': every description starts on one line."""
    steps = [(0, {"title": "Call", "desc": "Short."}, 1),
             (1, {"title": "Meet the candidates we matched for you", "desc": "A longer description here."}, 2),
             (2, {"title": "Start", "desc": "Short."}, 3)]
    _pack, palette, loader, _logo = _kit(brand)
    ctx = bl._Ctx(br.page_spec("a4"), bl.Theme.from_palette(palette), loader, None)
    group = bl._steps_columns(ctx, "pages[0]", steps, 1.0, ctx.inner_body[2] - ctx.inner_body[0])
    titles = [tb for tb in group.texts() if tb.kind == "step_title"]
    descs = [tb for tb in group.texts() if tb.kind == "step_body"]
    assert max(len(tb.lines) for tb in titles) >= 2 and min(len(tb.lines) for tb in titles) == 1
    assert len({tb.lines[0].baseline for tb in titles}) == 1
    assert len({tb.lines[0].baseline for tb in descs}) == 1
    cards = [op.box for op in group.ops if op.kind == "panel" and op.args.get("shadow")]
    assert len(cards) == 3 and len({(c[1], c[3]) for c in cards}) == 1


def test_steps_too_long_for_a_narrow_column_become_a_numbered_list_instead():
    lay = next(lay for lay in _matrix("dense", "legalsoft", "letter") if lay.template == "steps")
    cards = sorted(op.box for op in _cards(lay))
    assert len(cards) == 5 and len({(c[0], c[2]) for c in cards}) == 1      # full-width rows, stacked
    for card in cards:                                                       # badge centred on its row's text
        badge = next(tb for tb in lay.texts if tb.slot.endswith(".number")
                     and card[1] <= tb.box[1] <= card[3])
        assert abs((badge.box[1] + badge.box[3]) / 2 - (card[1] + card[3]) / 2) <= lay.spec.scale * 3


def test_card_copy_starts_on_one_line_across_a_row_even_when_a_title_wraps():
    long_title = "A much longer card title that has to wrap inside its pill"
    cards = [{"title": "Short", "initials": "AB", "bullets": ["First point"]},
             {"title": long_title, "initials": "CD", "bullets": ["First point"]},
             {"title": long_title, "initials": "EF", "bullets": ["First point"]},
             {"title": "Short", "initials": "GH", "bullets": ["First point"]}]
    lay = _lay({"cover": {"title": "T"}, "pages": [{"template": "card_grid", "heading": "H", "cards": cards}]},
               "legalsoft", "legacy")[1]
    rows: dict[int, list] = {}
    for card in _cards(lay):
        rows.setdefault(card.box[1], []).append(card.box)
    assert sorted(len(r) for r in rows.values()) == [2, 2]        # a 2 x 2: cards side by side
    titles = [tb for tb in lay.texts if tb.kind == "card_title"]
    assert {len(tb.lines) for tb in titles} != {1}                # one title in each row really wraps
    for row in rows.values():
        top, bottom = row[0][1], row[0][3]
        firsts = [tb.lines[0].baseline for tb in lay.texts
                  if tb.kind == "card_body" and top <= tb.box[1] <= bottom]
        badges = [tb.lines[0].baseline for tb in lay.texts
                  if tb.kind == "badge" and top <= tb.box[1] <= bottom]
        assert len(firsts) == 2 and len(set(firsts)) == 1          # bullets start on one line
        assert len(badges) == 2 and len(set(badges)) == 1          # and so do the badges


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("size", SIZES)
def test_a_short_quotation_is_set_large_as_a_pull_quote(brand, size):
    page = {"template": "testimonial", "quote": "They gave us our evenings back.",
            "author": "Jordan Ellis", "role": "Managing Partner"}
    lay = _lay({"cover": {"title": "T"}, "pages": [page]}, brand, size)[1]
    quote = next(tb for tb in lay.texts if tb.kind == "quote")
    assert quote.size >= quote.normal_size * 1.4 and not lay.text_shrunk
    assert _largest_empty_band(lay) < 0.34          # one sentence still composes a page


def test_centred_display_text_is_balanced_with_no_one_word_last_line():
    title = _matrix("dense", "legalsoft", "letter")[0].texts[0]
    assert len(title.lines) >= 2
    assert len(title.lines[-1].text.split()) >= 2
    widths = [ln.width for ln in title.lines]
    assert min(widths) >= 0.5 * max(widths)


# --------------------------------------------------------------------------- #
# B10 — photo slots are an explicit property of each template
# --------------------------------------------------------------------------- #

def test_photo_slots_are_declared_per_template_in_the_spec_not_in_code():
    """Which templates show an image, under which id and what kind of image it
    is for, is data (render_spec.json → photo_slots). The module's tables are
    views of it, and every template has an entry — None meaning 'no image'."""
    declared = br.spec_table(br.SPEC["photo_slots"])
    assert set(declared) == {"cover", "flyer", *bl.TEMPLATES} == set(bl.PHOTO_SLOTS)
    assert bl.PHOTO_SLOTS == {t: (s["kind"] if s else None) for t, s in declared.items()}
    assert bl.PHOTO_SLOT_IDS == {t: s["id"] for t, s in declared.items() if s}
    assert bl.PHOTO_SLOT_SOURCES == {s["id"]: s["source"] for s in declared.values() if s}
    assert set(bl.PHOTO_SLOT_IDS) == {t for t, kind in bl.PHOTO_SLOTS.items() if kind}
    assert len(set(bl.PHOTO_SLOT_IDS.values())) == len(bl.PHOTO_SLOT_IDS)       # ids are unique
    assert set(bl.PHOTO_SLOT_SOURCES.values()) <= set(br.spec_table(br.SPEC["image_sources"]))


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_only_templates_with_a_slot_ask_for_a_photo(plan_name, brand, size):
    layouts = _matrix(plan_name, brand, size)
    for lay in layouts:
        assert (lay.photo is not None) == (bl.PHOTO_SLOTS[lay.template] is not None)
        if lay.photo:
            assert lay.photo.kind == bl.PHOTO_SLOTS[lay.template]
            assert lay.photo.id == bl.PHOTO_SLOT_IDS[lay.template]
            assert lay.photo.source == bl.PHOTO_SLOT_SOURCES[lay.photo.id]
            w, h = lay.photo.shape
            assert (w, h) == (lay.photo.box[2] - lay.photo.box[0], lay.photo.box[3] - lay.photo.box[1])
            assert w > h                                        # both brochure slots are landscape
    with_slot = sum(1 for lay in layouts if bl.PHOTO_SLOTS[lay.template])
    assert len(bl.photo_pages(layouts)) == with_slot < len(layouts)   # only the pages the spec gives a slot
    assert not hasattr(bl, "PHOTO_ASPECT_RATIOS")               # which ratio is generated is not the layout's business


def test_a_five_page_brochure_needs_two_images_not_five():
    layouts = _matrix("dense", "legalsoft", "letter")
    assert len(layouts) == 5
    assert bl.photo_pages(layouts) == [0, 4]


def test_the_photo_is_an_input_and_the_slot_shows_the_brand_ramp_without_one():
    cover = _lay({"cover": {"title": "Staffing, Solved"}, "pages": []}, "legalsoft", "letter", dpi=60)[0]
    slot = cover.photo.box
    probe = ((slot[0] + slot[2]) // 2, slot[3] - 1)
    theme = bl.Theme.from_palette(_kit("legalsoft")[1])
    assert bl.render_layout(cover).getpixel(probe) == theme.brand                   # no photo: brand ramp
    assert bl.render_layout(cover, photo=b"garbage").getpixel(probe) == theme.brand  # undecodable: same
    assert bl.render_layout(cover, photo=_photo((200, 30, 30))).getpixel(probe) == (200, 30, 30)


# --------------------------------------------------------------------------- #
# Fit check
# --------------------------------------------------------------------------- #

def _report(plan, brand="legalsoft", size="letter"):
    _pack, palette, loader, _logo = _kit(brand)
    return bl.fit_report(bl.compose_brochure(plan), spec=br.page_spec(size), palette=palette,
                         font_loader=loader)


def test_fit_report_says_fits_for_copy_at_its_normal_size():
    report = _report(SPARSE)
    assert report["ok"] is True and report["errors"] == []
    assert report["page_size"] == "letter" and report["dpi"] == 300
    assert [p["status"] for p in report["pages"]] == ["fits"] * 4
    assert [p["index"] for p in report["pages"]] == [1, 2, 3, 4]
    assert [p["plan_slot"] for p in report["pages"]] == ["cover", "pages[0]", "pages[1]", "pages[2]"]
    cover = report["pages"][0]["slots"]
    assert cover == [{"slot": "cover.title", "status": "fits", "chars": 16, "chars_over": 0,
                      "size_pt": cover[0]["size_pt"], "normal_pt": 40.0, "min_pt": 24.0}]
    assert cover[0]["size_pt"] >= 40.0


def test_fit_report_says_shrunk_per_slot_when_text_had_to_be_set_smaller():
    report = _report(DENSE, "medvirtual", "legacy")
    assert report["ok"] is True
    cover = report["pages"][0]
    assert cover["status"] == "shrunk"
    title = next(s for s in cover["slots"] if s["slot"] == "cover.title")
    assert title["status"] == "shrunk" and title["min_pt"] <= title["size_pt"] < title["normal_pt"]
    slots = {s["slot"] for p in report["pages"] for s in p["slots"]}
    assert {"pages[0].cards[5].bullets[2]", "pages[1].steps[4].desc", "pages[2].quote",
            "pages[3].contact.address"} <= slots
    assert not [s for s in slots if s.endswith(".number")]      # numerals are not copy


def test_fit_report_names_the_page_and_slot_that_cannot_fit_and_roughly_by_how_much():
    plan = copy.deepcopy(SPARSE)
    plan["pages"].insert(1, {"template": "testimonial", "quote": "Too long. " * 700, "author": "A. Client"})
    report = _report(plan)
    assert report["ok"] is False
    page = report["pages"][2]
    assert (page["index"], page["plan_slot"], page["status"]) == (3, "pages[1]", "overflow")
    quote = next(s for s in page["slots"] if s["slot"] == "pages[1].quote")
    assert quote["status"] == "overflow" and 300 < quote["chars_over"] <= quote["chars"]
    (error,) = report["errors"]
    assert error["page"] == 3 and error["slot"] == "pages[1].quote" and error["chars_over"] == quote["chars_over"]
    assert "Page 3" in error["message"] and "pages[1].quote" in error["message"] and "Shorten" in error["message"]
    assert [p["status"] for i, p in enumerate(report["pages"]) if i != 2] == ["fits"] * 4   # the rest still reported


def test_copy_that_cannot_fit_is_a_validation_error_naming_page_and_slot():
    plan = {"cover": {"title": "T"}, "pages": [
        {"template": "testimonial", "quote": "Too long. " * 700, "author": "A. Client"}]}
    with pytest.raises(bl.BrochureFitError) as exc:
        _lay(plan)
    err = exc.value
    assert isinstance(err, bl.BrochurePlanError) and isinstance(err, ValueError)
    assert (err.page_label, err.plan_slot, err.slot) == ("Page 2", "pages[0]", "pages[0].quote")
    assert err.chars_over > 300 and "Page 2" in str(err)


def test_a_cover_title_too_long_for_the_cover_is_refused_not_clipped():
    with pytest.raises(bl.BrochureFitError) as exc:
        _lay({"cover": {"title": "A very long cover title that keeps going " * 12}, "pages": []})
    assert exc.value.slot == "cover.title" and "The cover" in str(exc.value)


def test_fit_report_lists_an_unrenderable_page_instead_of_raising():
    plan = {"cover": {"title": "T"}, "pages": [{"template": "card_grid", "heading": "", "cards": []}]}
    report = _report(plan)
    assert report["ok"] is False
    assert report["pages"][1]["status"] == "invalid"
    assert "Page 2" in report["errors"][0]["message"]


@pytest.mark.parametrize("plan_name,brand,size", MATRIX)
def test_the_fit_check_agrees_with_what_is_then_laid_out(plan_name, brand, size):
    layouts = _matrix(plan_name, brand, size)
    report = _report(PLANS[plan_name], brand, size)
    assert report["ok"] is True and len(report["pages"]) == len(layouts)
    for row, lay in zip(report["pages"], layouts):
        assert row["status"] == ("shrunk" if lay.text_shrunk else "fits")
        assert row["title"] == lay.title and row["template"] == lay.template


def test_shrinking_is_tried_before_another_page_is_added():
    # Six dense cards fit one legacy page only by shrinking: they are shrunk, not split.
    lay = _matrix("dense", "medvirtual", "legacy")
    grid = [l for l in lay if l.template == "card_grid"]
    assert len(grid) == 1 and grid[0].text_shrunk and grid[0].scale < 1.0


# --------------------------------------------------------------------------- #
# Links
# --------------------------------------------------------------------------- #

def test_contact_details_carry_links_at_the_place_they_are_printed():
    closing = _matrix("dense", "legalsoft", "letter")[-1]
    by_uri = {uri: box for box, uri in closing.links}
    assert set(by_uri) == {
        "tel:+18885550142;ext=2207", "mailto:partnerships.newclients@virtualprofessionals-staffing.example",
        "https://www.virtualprofessionals-staffing.example/get-started/free-consultation?source=brochure"}
    for tb in closing.texts:
        if tb.link:
            box = by_uri[tb.link]
            assert box[1] == tb.box[1] and box[3] == tb.box[3] and box[2] == tb.box[2]   # around its own text
    assert not [tb for tb in closing.texts if tb.slot.endswith(("name", "address")) and tb.link]


@pytest.mark.parametrize("key,value,uri", [
    ("website", "legalsoft.example/staffing", "https://legalsoft.example/staffing"),
    ("website", "http://legalsoft.example", "http://legalsoft.example"),
    ("website", "our website", None),
    ("email", "hello@legalsoft.example", "mailto:hello@legalsoft.example"),
    ("email", "not an email", None),
    ("phone", "(888) 555-0142", "tel:8885550142"),
    ("phone", "+1 (888) 555-0142 ext. 2207", "tel:+18885550142;ext=2207"),
    ("phone", "888 555 0142 x12", "tel:8885550142;ext=12"),
    ("phone", "ext 12", None),
    ("phone", "1234", "tel:1234"),                     # no length rule: validity was decided upstream
    ("phone", "+44 20 7946 0958", "tel:+442079460958"),
    ("phone", "call us", None),
    ("name", "Priya Nair", None),
    ("address", "1 Main Street", None),
])
def test_contact_uri(key, value, uri):
    assert bl._contact_uri(key, value) == uri


def test_an_address_written_inside_running_copy_is_linked_where_it_is_printed():
    closing = _matrix("odd", "legalsoft", "letter")[-1]
    ((box, uri),) = closing.links
    assert uri == "https://remote-teams.example/book"
    body = next(tb for tb in closing.texts if tb.kind == "cta_body")
    assert _inside(box, (body.box[0] - 2, body.box[1] - 2, body.box[2] + 2, body.box[3] + 2))
    assert box[2] - box[0] < (body.box[2] - body.box[0])        # the address, not the whole sentence


def test_a_url_broken_across_lines_gets_one_link_box_per_line_all_to_the_same_address():
    lay = next(lay for lay in _matrix("odd", "legalsoft", "legacy")
               if any("handbook.remote-team" in tb.text for tb in lay.texts))
    hits = [(box, uri) for box, uri in lay.links if "handbook" in uri]
    assert len(hits) >= 2 and len({uri for _b, uri in hits}) == 1
    assert hits[0][1] == ("https://handbook.remote-team-operations.example/policies/"
                          "timekeeping-and-attendance/2027-edition.pdf")


# --------------------------------------------------------------------------- #
# Flyer — one page: event / service / promo
# --------------------------------------------------------------------------- #

F_EVENT = {
    "type": "flyer", "source": "llm", "variant": "event",
    "headline": "Free Webinar: Scale Your Firm With Virtual Legal Staff", "highlight": "Virtual Legal Staff",
    "subhead": "A 45-minute live session for managing partners on delegating intake, billing and case support.",
    "details": [{"label": "Date", "value": "Thursday, March 18, 2027"},
                {"label": "Time", "value": "11:00 AM Pacific"},
                {"label": "Where", "value": "Live on Zoom"},
                {"label": "Speaker", "value": "Dana Whitfield, COO"}],
    "bullets": ["How firms cut intake response time to under five minutes",
                "Which tasks to delegate first, and which to keep in-house",
                "What onboarding a virtual paralegal looks like in week one"],
    "price_line": "Free to attend — seats are limited",
    "cta": {"label": "Reserve Your Seat", "url": "legalsoft.example/webinar"},
    "contact": {"phone": "(424) 555-0147", "email": "events@legalsoft.example", "website": "www.legalsoft.example"},
    "bg": "a managing partner leading a video call",
}
F_SERVICE = {
    "type": "flyer", "source": "llm", "variant": "service",
    "headline": "Virtual Paralegals Who Work Inside Your Firm's Systems", "highlight": "Virtual Paralegals",
    "subhead": "Pre-vetted, trained on US practice, and managed for you.",
    "details": [{"label": "Onboarding", "value": "5 business days"}, {"label": "Terms", "value": "Month to month"},
                {"label": "Coverage", "value": "Your firm's hours"}],
    "bullets": ["Draft pleadings, discovery responses and demand letters",
                "Manage case files, deadlines and court e-filing",
                "Work in Clio, MyCase, Filevine or your own software",
                "Supervised by a dedicated success manager",
                "Replace a placement at no cost if the fit is not right"],
    "price_line": "Starting at $1,450 per month",
    "cta": {"label": "Book a Free Staffing Call", "url": "legalsoft.example/staffing"},
    "contact": {"name": "Maya Ortiz, Client Success", "phone": "(424) 555-0147",
                "email": "hello@legalsoft.example", "website": "www.legalsoft.example",
                "address": "2100 Avenue of the Stars, Los Angeles, CA 90067"},
    "bg": "a focused paralegal at a tidy desk",
}
F_PROMO = {
    "type": "flyer", "source": "manual", "variant": "promo",
    "headline": "Your First Month Is On Us", "highlight": "On Us",
    "subhead": "Add a virtual paralegal, intake specialist or billing assistant this spring.",
    "details": [{"label": "Offer ends", "value": "April 30, 2027"},
                {"label": "Eligible roles", "value": "Paralegal, intake, billing"}],
    "bullets": ["No recruiting fees and no long-term contract", "Matched candidates within three business days",
                "Cancel any time in the first 30 days"],
    "price_line": "First month free, then $1,450 per month",
    "cta": {"label": "", "url": "legalsoft.example/spring"},
    "contact": {"phone": "(424) 555-0147", "email": "hello@legalsoft.example"},
    "bg": "",
}
F_SPARSE = {"type": "flyer", "source": "manual", "variant": "service", "headline": "Staffing, Solved",
            "highlight": "Solved", "subhead": "", "details": [], "bullets": [], "price_line": "",
            "cta": {"label": "Talk to us", "url": ""}, "contact": {}, "bg": ""}
F_DENSE = {
    "type": "flyer", "source": "llm", "variant": "event",
    "headline": "Annual Client Summit: Building The Remote-First Practice Of The Next Decade",
    "highlight": "Remote-First Practice",
    "subhead": ("Two days of workshops, case studies and one-to-one planning sessions for partners, "
                "administrators and operations leads."),
    "details": [{"label": "Dates", "value": "October 14 to 15, 2027"},
                {"label": "Time", "value": "8:30 AM to 5:00 PM each day"},
                {"label": "Where", "value": "The Westin Bonaventure Hotel, 404 South Figueroa Street, Los Angeles"},
                {"label": "Keynote", "value": "Alexandra Montgomery-Reyes"},
                {"label": "Tracks", "value": "Operations, hiring, technology"},
                {"label": "Credits", "value": "Up to 9 hours of continuing education"}],
    "bullets": ["Hands-on workshops on delegating intake, billing and records work to a remote team",
                "Case studies from practices that doubled their caseload without adding office space",
                "A private planning session with a staffing specialist for every attendee",
                "Templates for onboarding checklists, scorecards and security policies",
                "Breakfast, lunch and an evening reception on both days"],
    "price_line": "Early registration $395 per person until August 31, then $495",
    "cta": {"label": "Register For The Summit",
            "url": "https://www.virtualprofessionals-staffing.example/events/annual-client-summit-2027?source=flyer"},
    "contact": {"name": "Alexandra Montgomery-Reyes, Director of Client Success",
                "phone": "+1 (888) 555-0142 ext. 2207",
                "email": "partnerships.newclients@virtualprofessionals-staffing.example",
                "website": "www.virtualprofessionals-staffing.example",
                "address": "2100 Avenue of the Stars, Suite 1450, Los Angeles, California 90067"},
    "bg": "a bright conference room",
}

FLYERS = {"event": F_EVENT, "service": F_SERVICE, "promo": F_PROMO, "sparse": F_SPARSE}
F_MATRIX = [(p, b, s) for p in FLYERS for b in BRANDS for s in SIZES]
_F_BODY = {"flyer_subhead", "flyer_bullet", "cta_url", "contact"}
_F_HEAD = {"flyer_headline", "detail_label", "detail_value", "price_lead", "price", "button", "contact_name"}


def _lay_flyer(plan: dict, brand: str = "legalsoft", size: str = "letter", *, dpi: int = br.PRINT_DPI,
               logo: object = "brand") -> bl.PageLayout:
    _pack, palette, loader, bundled = _kit(brand)
    (lay,) = bl.layout_brochure(bl.compose_flyer(plan), spec=br.page_spec(size, dpi=dpi), palette=palette,
                                font_loader=loader, logo=bundled if logo == "brand" else logo)
    return lay


@functools.lru_cache(maxsize=None)
def _flyer(name: str, brand: str, size: str) -> bl.PageLayout:
    return _lay_flyer(FLYERS[name], brand, size)


def _flyer_strings(plan: dict) -> list[str]:
    out = [plan["headline"], plan["subhead"], plan["price_line"], plan["cta"]["label"], plan["cta"]["url"]]
    out += [d[k] for d in plan["details"] for k in ("label", "value")]
    out += list(plan["bullets"]) + list(plan["contact"].values())
    return [s for s in out if s]


def _block(lay, prefix: str):
    """The text blocks whose plan slot starts with ``prefix``."""
    return [tb for tb in lay.texts if tb.slot.startswith(prefix)]


@pytest.mark.parametrize("name,brand,size", F_MATRIX)
def test_a_flyer_is_one_page_and_nothing_leaves_its_container(name, brand, size):
    lay = _flyer(name, brand, size)
    assert lay.template == "flyer" and lay.plan_index == 0 and lay.title == FLYERS[name]["headline"]
    for op in lay.ops:
        where = f"{name}/{brand}/{size} {op.kind} {getattr(op.args.get('block'), 'slot', '')}"
        assert op.container is not None, where
        assert _inside(op.box, op.container), f"{where}: {op.box} leaves {op.container}"
        assert _inside(op.container, lay.safe), where
    for tb in lay.texts:
        for line in tb.lines:
            assert line.x >= tb.box[0] - 1 and line.x + line.width <= tb.box[2] + 1
        assert tb.size >= tb.min_size and tb.size / lay.spec.scale >= bl.TYPE[tb.kind][2] - 0.2
        assert abs(tb.line_h - tb.size * bl.TYPE[tb.kind][4]) <= 1.0
    cards = [op.box for op in _cards(lay)]
    for i, a in enumerate(cards):
        for b in cards[i + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (a, b)
    assert _largest_empty_band(lay) < 0.30


@pytest.mark.parametrize("name,brand,size", F_MATRIX)
def test_a_flyer_shows_every_plan_string_and_not_one_word_more(name, brand, size):
    lay = _flyer(name, brand, size)
    shown = _shown([lay])
    wanted = _flyer_strings(FLYERS[name])
    for text in wanted:
        assert _squash(text) in shown, f"dropped: {text!r}"
    allowed = {_squash(s) for s in wanted}
    for tb in lay.texts:
        assert _squash(tb.text) in allowed, f"invented text on the flyer: {tb.text!r} ({tb.slot})"


@pytest.mark.parametrize("name,brand,size", F_MATRIX)
def test_every_flyer_text_meets_contrast_as_declared(name, brand, size):
    for tb in _flyer(name, brand, size).texts:
        assert tb.bg and tb.contrast >= br.MIN_CONTRAST
        for line in tb.lines:
            for _text, color in line.runs:
                assert all(br.contrast_ratio(color, under) >= br.MIN_CONTRAST for under in tb.bg), tb.slot


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("name", ["event", "promo", "sparse"])
@pytest.mark.parametrize("photo", [(255, 255, 255), (0, 0, 0), None])
def test_flyer_contrast_holds_against_the_pixels_actually_painted(name, brand, photo):
    """Includes the footer: its text must sit on the solid band, never on the
    ramp the page eases into it with."""
    lay = _lay_flyer(FLYERS[name], brand, "letter", dpi=60)
    under = bl.render_layout(lay, photo=_photo(photo) if photo else None, draw_text=False)
    for tb in lay.texts:
        box = (max(0, tb.box[0]), max(0, tb.box[1]), min(under.width, tb.box[2]), min(under.height, tb.box[3]))
        pixels = [c for _n, c in under.crop(box).getcolors(maxcolors=1 << 20)]
        for line in tb.lines:
            for _text, color in line.runs:
                worst = min(br.contrast_ratio(color, px) for px in pixels)
                assert worst >= br.MIN_CONTRAST - 0.05, f"{brand} {tb.slot}: {worst:.2f} on what is painted"


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("name,lead", [("event", "details"), ("service", "bullets"), ("promo", "price_line")])
def test_each_variant_leads_with_its_own_block(name, lead, brand, size):
    """Event: the details. Service: the benefits. Promo: the price line."""
    lay = _flyer(name, brand, size)
    title_bottom = max(tb.box[3] for tb in lay.texts if tb.slot in ("headline", "subhead"))
    tops = {key: min(tb.box[1] for tb in _block(lay, key))
            for key in ("details", "bullets", "price_line") if _block(lay, key)}
    assert min(tops, key=tops.get) == lead and tops[lead] > title_bottom
    assert bl.FLYER_ORDER[name][0] in (lead, "price")
    footer_top = min(tb.box[1] for tb in lay.texts if tb.slot.startswith(("contact.", "cta.")))
    assert all(top < footer_top for top in tops.values())           # contact + button close the page


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("size", SIZES)
def test_event_details_are_one_clear_block_each_label_with_its_value(brand, size):
    lay = _flyer("event", brand, size)
    containers = {op.container for op in lay.ops if op.kind == "text"
                  and op.args["block"].slot.startswith("details")}
    assert len(containers) == 1                                     # one card holds every detail
    (card,) = containers
    assert card in [c.box for c in _cards(lay)]
    for i, detail in enumerate(F_EVENT["details"]):
        label = next(tb for tb in lay.texts if tb.slot == f"details[{i}].label")
        value = next(tb for tb in lay.texts if tb.slot == f"details[{i}].value")
        assert (label.text, value.text) == (detail["label"], detail["value"])
        assert label.kind == "detail_label" and value.kind == "detail_value" and value.size > label.size
        assert label.box[1] <= value.box[1] and label.box[0] <= value.box[0]    # above, or left on its line
        assert value.box[1] - label.box[3] < value.line_h                       # and right next to it


@pytest.mark.parametrize("brand", BRANDS)
def test_the_call_to_action_is_a_button_with_its_address_printed_and_linked(brand):
    lay = _flyer("event", brand, "letter")
    label = next(op for op in lay.ops if op.kind == "text" and op.args["block"].slot == "cta.label")
    pill = next(op for op in lay.ops if op.kind == "panel" and op.box == label.container)
    block = label.args["block"]
    assert block.kind == "button" and block.text == "Reserve Your Seat"
    assert pill.args["radius"] >= (pill.box[3] - pill.box[1]) // 4              # a rounded button, not a line of text
    assert _inside(label.box, pill.box) and block.contrast >= br.MIN_CONTRAST
    surface = lay.background[-1][1]                                             # the band it sits on
    assert min(br.contrast_ratio(pill.args["fill"], surface),
               br.contrast_ratio(pill.args["fill_to"], surface)) >= 1.6          # and it can be seen there
    url = next(tb for tb in lay.texts if tb.slot == "cta.url")
    assert url.text == "legalsoft.example/webinar" and url.box[1] >= pill.box[3]  # printed under it
    links = {uri: box for box, uri in lay.links}
    assert set(links) == {"https://legalsoft.example/webinar", "tel:4245550147",
                          "mailto:events@legalsoft.example", "https://www.legalsoft.example"}
    hits = [box for box, uri in lay.links if uri == "https://legalsoft.example/webinar"]
    assert pill.box in hits and any(_inside(url.box, box) for box in hits)      # button and address both open it


def test_an_address_with_no_label_becomes_the_button_and_no_label_is_invented():
    lay = _flyer("promo", "legalsoft", "letter")
    (text,) = [op for op in lay.ops if op.kind == "text" and op.args["block"].slot.startswith("cta")]
    assert text.args["block"].slot == "cta.url" and text.args["block"].kind == "button"
    assert text.args["block"].text == "legalsoft.example/spring"
    assert (text.container, "https://legalsoft.example/spring") in lay.links


def test_absent_flyer_fields_are_omitted_not_filled_in():
    lay = _flyer("sparse", "medvirtual", "a4")
    assert [(tb.slot, tb.text) for tb in lay.texts] == [("headline", "Staffing, Solved"),
                                                         ("cta.label", "Talk to us")]
    assert not lay.links and not [op for op in lay.ops if op.kind == "icon"]
    assert len(_cards(lay)) == 1                                    # the image's frame is the only card
    bare = _lay_flyer({**F_SPARSE, "cta": {"label": "", "url": ""}})
    assert [tb.slot for tb in bare.texts] == ["headline"]
    assert bare.background == ((0.0, br.WHITE), (1.0, bl.Theme.from_palette(_kit("legalsoft")[1]).page_tint))


@pytest.mark.parametrize("brand,regular,bold", [
    ("legalsoft", "Causten-Regular.otf", "Causten-Bold.otf"),
    ("medvirtual", "BeVietnam-Regular.ttf", "BeVietnam-Bold.ttf"),
    ("remote_attorneys", "SFUIText-Regular.ttf", "BeVietnam-Bold.ttf"),
])
def test_flyer_body_copy_is_regular_and_headings_are_bold(brand, regular, bold):
    seen = set()
    for name in ("event", "service", "promo"):
        for tb in _flyer(name, brand, "letter").texts:
            seen.add(tb.kind)
            expected = ("body", regular) if tb.kind in _F_BODY else ("heading", bold)
            assert tb.kind in _F_BODY | _F_HEAD and (tb.font_role, _font_file(tb)) == expected, tb.slot
    assert seen == _F_BODY | _F_HEAD


@pytest.mark.parametrize("name,brand,size", F_MATRIX)
def test_the_flyer_logo_is_drawn_clear_of_the_text_and_changes_nothing_when_absent(name, brand, size):
    lay = _flyer(name, brand, size)
    box = lay.logo_box
    assert box is not None and [op for op in lay.ops if op.kind == "logo" and op.box == box]
    for tb in lay.texts:
        b = tb.box
        assert b[2] <= box[0] or b[0] >= box[2] or b[3] <= box[1] or b[1] >= box[3], tb.slot
    without = _lay_flyer(FLYERS[name], brand, size, logo=None)
    assert without.logo_box is None
    assert [(tb.slot, tb.box, tb.size) for tb in without.texts] == [(tb.slot, tb.box, tb.size) for tb in lay.texts]


@pytest.mark.parametrize("name,brand,size", F_MATRIX)
def test_the_flyer_image_is_a_framed_card_with_no_text_on_it(name, brand, size):
    lay = _flyer(name, brand, size)
    slot = lay.photo
    declared = br.SPEC["photo_slots"]["flyer"]
    assert (slot.id, slot.kind, slot.source, slot.placement) == (
        declared["id"], declared["kind"], declared["source"], declared["placement"])
    assert slot.over is True
    assert slot.radius > 0 and not slot.fade_edge
    frame = next(c.box for c in _cards(lay) if _inside(slot.box, c.box))
    assert 0 < slot.box[0] - frame[0] <= lay.spec.scale * 6          # a thin white frame all round
    for tb in lay.texts:
        b = tb.box
        assert b[2] <= frame[0] or b[0] >= frame[2] or b[3] <= frame[1] or b[1] >= frame[3], tb.slot
    w, h = slot.shape
    frame_h = frame[3] - frame[1]
    assert frame_h >= int(lay.spec.size[1] * declared["min_share"]), f"{w}x{h}: squeezed to a strip"
    alone = len(_cards(lay)) == 1
    assert frame_h <= int(lay.spec.size[1] * declared["max_share_alone" if alone else "max_share"]) \
        or slot.box[2] - slot.box[0] < lay.spec.size[0] * 0.6          # (beside a card it is as tall as the card)


def test_the_flyer_image_is_painted_over_its_frame_and_the_ramp_shows_without_one():
    lay = _lay_flyer(F_PROMO, "legalsoft", "letter", dpi=60)
    x, y = (lay.photo.box[0] + lay.photo.box[2]) // 2, (lay.photo.box[1] + lay.photo.box[3]) // 2
    assert bl.render_layout(lay, photo=_photo((200, 30, 30))).getpixel((x, y)) == (200, 30, 30)
    plain = bl.render_layout(lay).getpixel((x, y))
    assert plain != (200, 30, 30) and plain != br.WHITE                 # the brand ramp, inside the frame
    corner = (lay.photo.box[0], lay.photo.box[1])
    assert bl.render_layout(lay, photo=_photo((200, 30, 30))).getpixel(corner) != (200, 30, 30)   # rounded


@pytest.mark.parametrize("brand", BRANDS)
def test_a_crowded_flyer_stands_the_image_beside_its_copy_instead_of_squeezing_it(brand):
    crowded = _flyer("service", brand, "letter")           # five benefits, details, price, five contact rows
    page_w = crowded.spec.size[0]
    slot = crowded.photo
    assert slot.box[2] - slot.box[0] < page_w * 0.5        # beside a card, not across the page
    frame = next(c.box for c in _cards(crowded) if _inside(slot.box, c.box))
    partner = next(c.box for c in _cards(crowded) if c.box[1] == frame[1] and c.box != frame)
    assert partner[3] == frame[3] and partner[2] < frame[0]             # same row, same height, copy first
    first = min((tb for tb in crowded.texts if tb.slot.startswith("bullets")), key=lambda tb: tb.box[1])
    assert _inside(first.box, partner)                                  # the copy it stands beside is the lead
    assert not crowded.text_shrunk or crowded.scale >= 0.9              # and the type kept its size
    roomy = _flyer("sparse", brand, "letter")
    assert roomy.photo.box[2] - roomy.photo.box[0] > page_w * 0.8       # with room, a full-width image


@pytest.mark.parametrize("brand", BRANDS)
def test_a_dense_flyer_shrinks_within_limits_and_past_them_is_a_named_error(brand):
    shrunk = _lay_flyer(F_DENSE, brand, "a4")
    assert shrunk.text_shrunk and 0.6 <= shrunk.scale < 1.0
    assert _squash(F_DENSE["cta"]["url"]) in _shown([shrunk])           # still nothing dropped
    with pytest.raises(bl.BrochureFitError) as exc:
        _lay_flyer(F_DENSE, brand, "letter")
    err = exc.value
    assert isinstance(err, bl.BrochurePlanError) and isinstance(err, ValueError)
    assert err.page_index == 0 and err.page_label == "The flyer" and err.chars_over > 0
    assert err.slot_key in {"headline", "subhead", "price_line", "cta.label", "cta.url"} | {
        f"details[{i}].{k}" for i in range(6) for k in ("label", "value")} | {
        f"bullets[{i}]" for i in range(5)} | {f"contact.{k}" for k in bl.CONTACT_KEYS}
    assert "The flyer" in str(err) and "Shorten" in str(err)


def test_a_flyer_with_no_headline_is_an_error_naming_the_field():
    with pytest.raises(bl.BrochurePlanError, match="no headline") as exc:
        _lay_flyer({**F_EVENT, "headline": ""})
    assert (exc.value.page_index, exc.value.slot_key) == (0, "headline")


def test_the_fit_report_speaks_for_a_flyer_too():
    _pack, palette, loader, _logo = _kit("medvirtual")

    def report(plan, size):
        return bl.fit_report(bl.compose_flyer(plan), spec=br.page_spec(size), palette=palette, font_loader=loader)

    ok = report(F_EVENT, "letter")
    assert ok["ok"] is True and ok["errors"] == [] and len(ok["pages"]) == 1
    (page,) = ok["pages"]
    assert (page["index"], page["plan_index"], page["template"], page["status"]) == (1, 0, "flyer", "fits")
    assert {s["slot"] for s in page["slots"]} == {
        "headline", "subhead", "price_line", "cta.label", "cta.url", "contact.phone", "contact.email",
        "contact.website", *(f"details[{i}].{k}" for i in range(4) for k in ("label", "value")),
        *(f"bullets[{i}]" for i in range(3))}
    assert report(F_DENSE, "a4")["pages"][0]["status"] == "shrunk"
    bad = report(F_DENSE, "letter")
    assert bad["ok"] is False and bad["pages"][0]["status"] == "overflow"
    (error,) = bad["errors"]
    assert error["page"] == 1 and error["chars_over"] > 0 and "The flyer" in error["message"]
    assert _lay_flyer(F_EVENT, "medvirtual", "letter").text_shrunk is False      # and it agrees with the layout


# --------------------------------------------------------------------------- #
# The tables and cut-offs are data
# --------------------------------------------------------------------------- #

def test_the_layouts_tables_and_cut_offs_come_from_the_spec():
    spec = br.SPEC
    assert bl.TYPE == {kind: (row["role"], row["normal_pt"], row["min_pt"], row["max_pt"], row["line_height"])
                       for kind, row in br.spec_table(spec["type_scale"]).items()}
    fit = spec["fit"]
    assert bl._SCALES == tuple(fit["scales"]) and bl._ROOMS == tuple(fit["rooms"])
    assert bl._TALLS == tuple(fit["talls"]) and bl._TALL_FILL == fit["tall_fill"]
    assert bl._LIGHT_FILL == fit["light_fill"] and bl._PREFER_FIRST_FROM == fit["prefer_first_from"]
    assert bl._COVER_SCALES == tuple(s for s in fit["scales"] if s <= fit["cover_max_scale"])
    assert bl._PULL_QUOTE_SCALES == tuple(fit["pull_quote_scales"]) + tuple(fit["scales"])
    assert bl._COMPACT == fit["compact"]
    assert bl._STEPS_SIDE_BY_SIDE_MAX == fit["steps_side_by_side_max"]
    assert bl.MAX_PAGES == spec["documents"]["brochure"]["max_pages"]
    assert bl.FLYER_VARIANTS == tuple(spec["flyer"]["variants"])
    assert bl.FLYER_ORDER == {v: tuple(order) for v, order in spec["flyer"]["variants"].items()}
    assert bl._CARD_PAD == spec["style"]["card_padding_pt"]
    assert bl._SHADOW_OPACITY == spec["style"]["shadow_opacity"]


@pytest.mark.parametrize("brand", BRANDS)
def test_a_slots_place_on_the_page_follows_the_spec(brand):
    """Where the cover's image starts, how tall the closing band is and how
    each fades are the spec's shares, not numbers in the templates."""
    cover, *_inner, closing = _matrix("dense", brand, "letter")
    height = cover.spec.size[1]
    declared = br.SPEC["photo_slots"]
    top = int(height * declared["cover"]["top_share"])
    assert cover.photo.box[1] == top and cover.photo.fade_edge == declared["cover"]["fade_edge"]
    assert cover.photo.fade_px == int((height - top) * declared["cover"]["fade_share"])
    assert (cover.photo.placement, list(cover.photo.focus)) == (
        declared["cover"]["placement"], declared["cover"]["focus"])
    band = int(height * declared["cta_contact"]["height_share"])
    assert closing.photo.box[3] == band and closing.photo.fade_px == int(band * declared["cta_contact"]["fade_share"])
    assert (closing.photo.placement, list(closing.photo.focus)) == (
        declared["cta_contact"]["placement"], declared["cta_contact"]["focus"])


def test_how_many_steps_stand_side_by_side_is_the_specs_choice_not_a_cap_on_steps():
    """One more step than the side-by-side maximum is not refused and not
    dropped: every step is drawn, as a numbered list."""
    most = br.SPEC["fit"]["steps_side_by_side_max"]
    known = _THREE_STEPS["pages"][0]["steps"]          # steps short enough to stand in columns

    def page(count):
        plan = {"cover": {"title": "T"}, "pages": [{"template": "steps", "heading": "How It Works",
                                                    "steps": [dict(known[i % len(known)]) for i in range(count)]}]}
        lay = _lay(plan)[1]
        cards = sorted(op.box for op in _cards(lay))
        numbers = sorted(int(tb.text) for tb in lay.texts if tb.slot.endswith(".number"))
        return cards, numbers

    cards, numbers = page(most)
    assert numbers == list(range(1, most + 1)) and len({c[1] for c in cards}) == 1          # one row of columns
    cards, numbers = page(most + 1)
    assert numbers == list(range(1, most + 2)) and len({c[1] for c in cards}) == most + 1   # a list, all drawn


def test_a_palette_with_no_colours_is_the_specs_neutral_one_never_a_brands():
    neutral = br.SPEC["neutral_palette"]
    theme = bl.Theme.from_palette({})
    assert theme.brand == br.hex_to_rgb(neutral["gradient"][-1])
    assert theme.ink == br.hex_to_rgb(neutral["text"]) == br.NEUTRAL_INK
    assert theme.brand[0] == theme.brand[1] or abs(theme.brand[0] - theme.brand[2]) < 40      # a grey
    assert bl.Theme.from_palette(None) == theme
    lay = bl.layout_brochure(bl.compose_brochure({"cover": {"title": "Staffing, Solved"}, "pages": []}),
                             spec=br.page_spec("letter"), palette=None, font_loader=_kit("legalsoft")[2])[0]
    assert all(tb.contrast >= br.MIN_CONTRAST for tb in lay.texts)          # and it still reads


def test_every_kind_of_copy_the_templates_set_is_declared_and_has_a_type_size():
    assert bl._KINDS_DRAWN == _BODY_KINDS | _HEAD_KINDS | _F_BODY | _F_HEAD
    assert bl._KINDS_DRAWN <= set(bl.TYPE)


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s["photo_slots"].pop("steps"), "photo_slots.steps is missing"),
    (lambda s: s["photo_slots"].update(poster=None), "photo_slots.poster names a template that does not exist"),
    (lambda s: s["photo_slots"].update(cover=None), "photo_slots.cover is null, but this template always draws"),
    (lambda s: s["photo_slots"]["cover"].pop("top_share"), "photo_slots.cover.top_share is missing"),
    (lambda s: s["photo_slots"].update(card_grid=dict(s["photo_slots"]["cover"], id="cards")),
     "photo_slots.card_grid states an image slot, but this template draws none"),
    (lambda s: s["flyer"]["variants"].update(event=["details", "photo", "map"]),
     "flyer.variants.event names a block that does not exist ('map'"),
    (lambda s: s["flyer"]["variants"].update(promo=["price", "bullets"]),
     "flyer.variants.promo must place the image ('photo') exactly once"),
    (lambda s: s["type_scale"].pop("card_body"), "type_scale.card_body is missing"),
    (lambda s: s["fit"]["compact"].pop("step_columns"), "fit.compact.step_columns is missing"),
])
def test_a_spec_that_disagrees_with_the_templates_fails_when_the_module_loads(mutate, needle):
    """``check_spec`` runs at import (the shipped spec passes it); a spec that
    names a template, block or kind the code does not have is a clear error
    there — never a KeyError while a page is being painted."""
    bl.check_spec(br.SPEC)
    broken = copy.deepcopy(br.SPEC)
    mutate(broken)
    with pytest.raises(br.SpecError) as exc:
        bl.check_spec(broken)
    assert needle in str(exc.value) and str(exc.value).startswith("render_spec.json: ")
