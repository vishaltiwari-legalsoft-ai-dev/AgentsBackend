# tests/test_brochure_build.py
"""The brochure builder: plan → PDF, with its provenance, per-page results and
the facts of the file itself (page size, resolution, metadata, links, text layer).

Plans here are written by hand in the plan contract's shape — these tests do
not depend on the planner. No image model is ever called: the image pipeline's
provider is a local fake, and a provider asked for directly from the creative
rail fails the test.
"""
import io
import json

import pytest
from PIL import Image
from pypdf import PdfReader

from graphics_designer_agent import pipeline as gd_pipeline
from graphics_designer_agent import registry, tokens
from graphics_designer_agent import runs as gd_runs
from graphics_designer_agent.creative import brochure_layout as bl
from graphics_designer_agent.creative import brochure_render as br
from graphics_designer_agent.creative import document_builder as db

BRANDS = ("legalsoft", "medvirtual", "remote_attorneys")

PLAN = {
    "type": "brochure", "source": "llm", "needs": [], "unplaced_copy": [],
    "cover": {"title": "Your Firm, Fully Staffed", "highlight": "Fully Staffed",
              "subtitle": "Vetted virtual legal staff for US law firms.", "bg": "bright law office"},
    "pages": [
        {"template": "card_grid", "heading": "Staffing Built Around Your Caseload",
         "highlight": "Your Caseload", "bg": "legal desk",
         "cards": [{"title": "Virtual Paralegals", "initials": "VP",
                    "bullets": ["Draft pleadings and discovery responses", "Manage case files and deadlines"]},
                   {"title": "Legal Intake Specialists", "initials": "LI",
                    "bullets": ["Answer every new-client inquiry", "Book consultations into your calendar"]},
                   {"title": "Billing & Bookkeeping", "initials": "BB",
                    "bullets": ["Prepare invoices and chase receivables", "Reconcile trust accounts monthly"]},
                   {"title": "Virtual Receptionists", "initials": "VR",
                    "bullets": ["Greet callers by your firm's name", "Take detailed messages"]}]},
        {"template": "steps", "heading": "Fully Staffed in Three Steps", "highlight": "Three Steps", "bg": "",
         "steps": [{"title": "Book a call", "desc": "Tell us your workload."},
                   {"title": "Meet candidates", "desc": "Interview vetted staff."},
                   {"title": "Start delegating", "desc": "Your hire starts in days."}]},
        {"template": "testimonial", "quote": "They gave us our evenings back.",
         "author": "Jordan Ellis", "role": "Managing Partner", "bg": ""},
        {"template": "cta_contact", "heading": "Book a free staffing call", "highlight": "free staffing call",
         "body": "Tell us where your team is stretched.", "bg": "skyline at dusk",
         "contact": {"name": "Dana Whitfield", "phone": "(888) 555-0142", "email": "hello@legalsoft.example",
                     "website": "legalsoft.example/staffing", "address": "1 Main Street, Springfield"}},
    ],
}


class _Provider:
    """A real-looking (non-mock) image provider that records what it is asked.
    Stage 1 answers in one colour and Stage 2 in another, so a test can tell
    which image a page shows."""

    name = "openrouter"
    supports_negative = False
    model = "test/image-model"
    COLOURS = {1: (40, 90, 200), 2: (200, 60, 40)}

    def __init__(self, fail_on=()):
        self.calls: list[dict] = []
        self._fail_on = set(fail_on)

    def generate(self, prompt, **kw):
        stage = 2 if kw.get("reference_images") else 1
        self.calls.append({"prompt": prompt, "stage": stage, **kw})
        if len(self.calls) in self._fail_on:
            raise RuntimeError("image model failed (502): upstream")
        buf = io.BytesIO()
        Image.new("RGB", (160, 90), self.COLOURS[stage]).save(buf, format="PNG")
        return buf.getvalue(), "image/png"


# Call-count expectations are DATA (render_spec.json): which pipeline stages a
# photo slot's source needs, and the most image calls a document may make.
SPEC = br.SPEC
_SLOT_BY_ID = {slot["id"]: slot for slot in br.spec_table(SPEC["photo_slots"]).values() if slot}


def _stages(*slot_ids) -> list[int]:
    """The pipeline stages a build must run for these photo slots, per the spec."""
    return sorted({stage for sid in slot_ids
                   for stage in SPEC["image_sources"][_SLOT_BY_ID[sid]["source"]]["stages"]})


def _calls(*slot_ids) -> int:
    return len(_stages(*slot_ids))


def _image_slots(*slot_ids) -> list[str]:
    """Of these slots, the ones that are images at all (a source with no
    pipeline stage is drawn by the renderer from the kit's colours)."""
    return [sid for sid in slot_ids if _stages(sid)]


def _source(slot_id) -> str:
    return _SLOT_BY_ID[slot_id]["source"]


def _owner(pack) -> dict:
    return {"user_id": "user-1", "brand_id": getattr(pack, "id", None)}


def _build(plan, pack, kind="brochure", **kw):
    """Build through the real engine as a signed-in owner would."""
    kw.setdefault("owner", _owner(pack))
    return db._designed_document(kind, plan, pack, **kw)


def _direct_provider(*_a, **_k):
    raise AssertionError("a creative builder asked for an image provider directly")


@pytest.fixture(autouse=True)
def _no_study(monkeypatch):
    """The brand-reference vision pass is not under test here and must never
    reach for local reference files or a model."""
    monkeypatch.setattr(db, "_study_brand_brochures", lambda brand_id: "")


@pytest.fixture
def provider(monkeypatch):
    """The image pipeline's provider is the fake; nothing may ask for a
    provider from the creative rail itself."""
    fake = _Provider()
    monkeypatch.setattr(gd_pipeline, "get_provider", lambda *a, **k: fake)
    monkeypatch.setattr(db.providers, "get_provider", _direct_provider)
    return fake


@pytest.fixture
def fast(monkeypatch):
    """Paint small. Layout is resolution-independent; only the tests that
    assert the file's real resolution leave this off."""
    real = db._document_page_spec
    monkeypatch.setattr(db, "_document_page_spec",
                        lambda kind, plan, size: br.page_spec(real(kind, plan, size).name, dpi=72))


def _pack(brand="legalsoft"):
    return registry.get_pack(brand)


def _doc(art) -> PdfReader:
    return PdfReader(io.BytesIO(art[1]))


def _squash(text):
    return "".join(str(text).split())


def _text_runs(page) -> list[tuple[float, float, str]]:
    """Every piece of text in a PDF page's (invisible) text layer, as
    ``(x, baseline_y, text)`` in PDF points — y measured from the page bottom."""
    runs: list[tuple[float, float, str]] = []

    def visit(text, _cm, tm, _font, _size):
        if text.strip():
            runs.append((float(tm[4]), float(tm[5]), text.strip()))
    page.extract_text(visitor_text=visit)
    return runs


def _layouts(plan, brand="legalsoft", size="letter", dpi=72):
    """The layout the builder paints, recomputed (same inputs → same layout)."""
    pack = _pack(brand)
    loader, _state = db._brochure_font_loader(pack)
    return bl.layout_brochure(bl.compose_brochure(plan), spec=br.page_spec(size, dpi=dpi),
                              palette=db._brand_palette(pack), font_loader=loader,
                              logo=[db._brochure_logo(pack), *db._brochure_logo_variants(pack)])


def _plan_strings(plan):
    out = [plan["cover"].get("title", ""), plan["cover"].get("subtitle", "")]
    for page in plan["pages"]:
        out += [page.get(k, "") for k in ("heading", "body", "quote", "author", "role")]
        for card in page.get("cards") or []:
            out += [card.get("title", ""), card.get("initials", "")] + list(card.get("bullets") or [])
        for step in page.get("steps") or []:
            out += [step.get("title", ""), step.get("desc", "")]
        out += list((page.get("contact") or {}).values())
    return [s for s in out if s]


# --------------------------------------------------------------------------- #
# The artifact
# --------------------------------------------------------------------------- #

def test_build_brochure_returns_one_pdf_artifact(provider, fast):
    arts = db.build_brochure_pdf(PLAN, _pack(), owner=_owner(_pack()))
    assert len(arts) == 1
    name, data, mime = arts[0]
    assert name == "your-firm-fully-staffed.pdf" and mime == "application/pdf" and data[:5] == b"%PDF-"
    assert len(_doc(arts[0]).pages) == 5


def test_build_dispatches_brochures_and_passes_the_page_size(provider, fast):
    seen = []
    art = db.build("brochure", PLAN, _pack(), on_artifact=seen.append, page_size="a4",
                   owner=_owner(_pack()))[0]
    assert seen == [art] and db.artifact_provenance(art)["page_size"] == "a4"
    for extra in ({"page_size": "a4"}, {"photos": {}}, {"on_page": print}, {"photo_sources": {}}):
        with pytest.raises(ValueError, match="applies to a brochure or flyer"):
            db.build("blog", {"cover": {}, "inline": []}, _pack(), **extra)


def test_build_brochure_does_not_fall_back_to_text_on_error(monkeypatch):
    monkeypatch.setattr(db, "_designed_document",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        db.build_brochure_pdf(PLAN, _pack())
    assert not hasattr(db, "_text_brochure_pdf")


# --------------------------------------------------------------------------- #
# B11 — page size and resolution, measured on the file
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("size,points,pixels", [
    ("letter", (612.0, 792.0), (2550, 3300)),
    ("a4", (595.276, 841.89), (2480, 3508)),
    (None, (595.0, 743.75), (2479, 3099)),          # nothing asked for → the legacy 4:5 page
])
def test_the_pdf_page_is_the_size_asked_for_at_300_dpi(provider, size, points, pixels):
    plan = {**PLAN, "pages": [PLAN["pages"][0], PLAN["pages"][-1]]}
    art, _previews = _build(plan, _pack(), page_size=size)
    doc = _doc(art)
    assert len(doc.pages) == 3
    for page in doc.pages:
        width_pt, height_pt = float(page.mediabox.width), float(page.mediabox.height)
        assert abs(width_pt - points[0]) < 0.05 and abs(height_pt - points[1]) < 0.05
        (image,) = [x.get_object() for x in page["/Resources"]["/XObject"].values()]   # one image: the page
        assert (image["/Width"], image["/Height"]) == pixels
        assert abs(image["/Width"] / (width_pt / 72) - 300) < 0.2                      # 300 px per inch
        filters = image["/Filter"] if isinstance(image["/Filter"], list) else [image["/Filter"]]
        assert filters == ["/DCTDecode"] and image["/ColorSpace"] == "/DeviceRGB"    # a JPEG, stored as is
    prov = db.artifact_provenance(art)
    assert prov["dpi"] == 300 and prov["page_size"] == (size or "legacy") and prov["page_count"] == 3
    assert len(art[1]) < 4_500_000                # three print-resolution pages stay a few MB


def test_the_page_size_can_ride_on_the_plan_and_the_argument_wins(provider, fast):
    art, _ = _build({**PLAN, "page_size": "letter"}, _pack())
    assert db.artifact_provenance(art)["page_size"] == "letter"
    art, _ = _build({**PLAN, "page_size": "letter"}, _pack(), page_size="a4")
    assert db.artifact_provenance(art)["page_size"] == "a4"


def test_an_unknown_page_size_is_refused_before_any_image_is_requested(provider):
    with pytest.raises(ValueError, match="Unknown brochure page size"):
        db.build_brochure_pdf(PLAN, _pack(), page_size="tabloid")
    assert provider.calls == []


# --------------------------------------------------------------------------- #
# B12 — metadata, links, text layer
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("brand", BRANDS)
def test_pdf_metadata_comes_from_the_plan_and_the_brand(provider, fast, brand):
    art, _ = _build(PLAN, _pack(brand), page_size="letter")
    meta = _doc(art).metadata
    assert meta.title == "Your Firm, Fully Staffed"
    assert meta.author == _pack(brand).name and meta.creator == _pack(brand).name
    assert meta.subject == "Vetted virtual legal staff for US law firms."
    assert "untitled" not in meta.title and "anonymous" not in (meta.author + meta.creator)


def test_contact_details_are_clickable_where_they_are_printed(provider, fast):
    art, _ = _build(PLAN, _pack(), page_size="letter")
    doc = _doc(art)
    closing, layout = doc.pages[-1], _layouts(PLAN)[-1]
    height = float(closing.mediabox.height)
    links = {a.get_object()["/A"]["/URI"]: [float(v) for v in a.get_object()["/Rect"]]
             for a in closing["/Annots"]}
    assert set(links) == {"tel:8885550142", "mailto:hello@legalsoft.example",
                          "https://legalsoft.example/staffing"}
    printed = {tb.link: tb.box for tb in layout.texts if tb.link}        # the fixture paints at 72 dpi:
    assert set(printed) == set(links)                                    # layout pixels are PDF points
    for uri, (x0, y0, x1, y1) in links.items():
        bx0, by0, bx1, by1 = printed[uri]
        top, bottom = height - y1, height - y0                           # PDF y runs up; the layout's runs down
        assert x0 <= bx0 + 0.5 and abs(x1 - bx1) <= 0.5, f"the link for {uri} is not over its text"
        assert abs(top - by0) <= 0.5 and abs(bottom - by1) <= 0.5
        assert 0 <= y0 < y1 <= height
    assert all("/Annots" not in page for page in doc.pages[:-1])


@pytest.mark.parametrize("brand", BRANDS)
def test_the_text_layer_holds_exactly_what_the_pages_show(provider, fast, brand):
    art, _ = _build(PLAN, _pack(brand), page_size="letter")
    runs = [text for page in _doc(art).pages for _x, _y, text in _text_runs(page)]
    squashed = _squash("".join(runs))
    wanted = [_squash(s) for s in _plan_strings(PLAN)]
    for s in wanted:
        assert s in squashed, f"missing from the text layer: {s!r}"
    for run in runs:                                    # …and nothing the plan does not say
        chunk = _squash(run)
        assert chunk.isdigit() or any(chunk in s for s in wanted), \
            f"the text layer carries words the page does not show: {run!r}"
    assert "streamline" not in " ".join(runs) and "Contact us today" not in " ".join(runs)


def test_the_text_layer_sits_under_the_words_it_mirrors(provider, fast):
    """Each hidden line starts at its printed line's own x and baseline — not
    in a block dumped in the corner — and is stretched to its printed width."""
    art, _ = _build(PLAN, _pack(), page_size="letter")
    doc = _doc(art)
    checked = 0
    for page, layout in zip(doc.pages, _layouts(PLAN)):
        height = float(page.mediabox.height)
        runs = _text_runs(page)
        lines = [(line, block) for block in layout.texts for line in block.lines]
        assert len(runs) == len(lines)                           # one hidden line per printed line
        for line, _block in lines:
            hits = [(x, y) for x, y, text in runs if text == line.text.strip()]
            assert hits, f"{line.text!r} is not in the text layer"
            # 72 dpi → layout pixels are PDF points.
            assert any(abs(x - line.x) <= 0.6 and abs((height - y) - line.baseline) <= 0.6 for x, y in hits), \
                f"{line.text!r} is not where it is printed"
            checked += 1
        assert b" Tz" in page.get_contents().get_data()           # widths matched by horizontal scaling
    assert checked >= 40


def test_text_the_builtin_pdf_font_cannot_encode_is_left_out_not_written_as_garbage(provider, fast):
    plan = {"source": "llm", "cover": {"title": "नमस्ते दुनिया", "subtitle": "Plain subtitle"}, "pages": []}
    art, _ = _build(plan, _pack(), page_size="letter")
    runs = [text for _x, _y, text in _text_runs(_doc(art).pages[0])]
    assert runs == ["Plain subtitle"]                       # no substitute glyphs for the Hindi line


# --------------------------------------------------------------------------- #
# B9 / B10 — images: only where a photo is visible, and only after validation
# --------------------------------------------------------------------------- #

def test_a_five_page_brochure_makes_two_image_calls_through_the_backbone(provider, fast):
    """One base per document: Stage 1 (the brand foundation) + Stage 2 (the
    cover's photo on it). It was five direct provider calls, one per page."""
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert prov["page_count"] == 5
    assert [c["stage"] for c in provider.calls] == _stages("cover", "closing")   # exactly these, in order
    assert prov["photo_calls"] == _calls("cover", "closing") == SPEC["documents"]["brochure"]["image_calls"]
    scene = provider.calls[1]["prompt"]
    assert "bright law office" in scene and "no text" in scene        # the cover's own scene, guarded
    prompts = " | ".join(c["prompt"] for c in provider.calls)
    assert "legal desk" not in prompts and "skyline at dusk" not in prompts   # no photo for other pages
    assert {c["aspect_ratio"] for c in provider.calls} <= set(tokens.ASPECT_RATIOS)
    assert all(c["width"] > c["height"] for c in provider.calls)      # the landscape preset: the slot's shape
    cover, closing = prov["pages"][0], prov["pages"][4]
    assert cover["photo_slot"] == "cover"
    assert closing["photo_slot"] == ("closing" if _stages("closing") else None)
    assert cover["image"] == {"kind": _source("cover"), "gd_run_id": cover["image"]["gd_run_id"],
                              "stage": _stages("cover")[-1], "attempt": 1, "model": "test/image-model",
                              "provider": "openrouter"}
    if _stages("closing"):
        assert closing["image"] == {**cover["image"], "kind": _source("closing"),
                                    "stage": _stages("closing")[-1]}
    else:       # the closing band is drawn from the kit's own colours: no image, and nothing to flag
        assert closing["image"] is None and closing["flags"] == []
        assert "closing" not in db.artifact_photos(art)
    assert [p["photo_slot"] for p in prov["pages"][1:4]] == [None] * 3
    assert [p["image"] for p in prov["pages"][1:4]] == [None] * 3
    assert prov["photos"] == {p["photo_slot"]: p["image"] for p in prov["pages"] if p["photo_slot"]}
    assert set(prov["photos"]) == set(_image_slots("cover", "closing"))


def test_the_plans_scene_always_reaches_the_image_prompt(provider, fast):
    """The pipeline's placement step drops sentences that talk about position.
    The plan's scene is handed over as one clause so it can never be the one
    that goes — and the no-text guard goes with it."""
    plan = {**PLAN, "cover": {**PLAN["cover"], "bg": "A paralegal at a desk. Centered in the frame; warm light"}}
    _build(plan, _pack())
    prompt = provider.calls[1]["prompt"]
    assert "A paralegal at a desk, Centered in the frame, warm light" in prompt
    assert "no text, no words, no logos, no watermarks" in prompt
    assert db._photo_subject("", "any style") is None and db._photo_subject(None) is None
    assert db._photo_subject("a desk", "Soft. Blue.").endswith("house style: Soft, Blue")


def test_the_backbone_run_belongs_to_the_real_owner_not_a_placeholder(provider, fast):
    art, _ = _build(PLAN, _pack("medvirtual"), owner={"user_id": "user-77", "brand_id": "medvirtual"})
    run = gd_runs.get_run(db.artifact_pages(art)[0]["image"]["gd_run_id"])
    assert (run["user_id"], run["brand_id"]) == ("user-77", "medvirtual")
    assert run["config"]["element_placement"] == SPEC["photo_slots"]["cover"]["placement"]


def test_a_build_that_must_generate_an_image_with_no_owner_is_a_loud_error(provider, fast):
    """A forgotten owner is the caller's bug: it raises before any image call
    — never a quiet stand-in — and not as a ValueError (that is a user's 400)."""
    for owner in (None, {}, {"user_id": ""}, {"user_id": "   "}, {"brand_id": "legalsoft"}, "user-1"):
        with pytest.raises(db.OwnerRequired, match="no owner") as exc:
            db._designed_document("brochure", PLAN, _pack(), page_size="letter", owner=owner)
        assert not isinstance(exc.value, ValueError) and exc.value.image_calls == 0
        for sid in ("cover", "closing"):                # it names the images it needed, and only those
            assert (repr(sid) in str(exc.value)) == bool(_stages(sid))
    assert provider.calls == []
    # A plan that cannot be rendered is still the user's error first.
    with pytest.raises(bl.BrochurePlanError):
        db._designed_document("brochure", {**PLAN, "cover": {"title": ""}}, _pack())


def test_an_owner_of_another_brand_is_refused(provider, fast):
    with pytest.raises(ValueError, match="owner.brand_id"):
        _build(PLAN, _pack(), owner={"user_id": "user-1", "brand_id": "medvirtual"})
    assert provider.calls == []


def test_a_cover_only_brochure_still_needs_the_foundation_under_its_photo(provider, fast):
    art, _ = _build({"source": "llm", "cover": {"title": "Only a cover"}, "pages": []}, _pack())
    assert [c["stage"] for c in provider.calls] == _stages("cover")
    assert _pack().stage2_variants[0]["subject"][:40] in provider.calls[-1]["prompt"]   # the brand's own subject
    assert db.artifact_provenance(art)["photo_calls"] == _calls("cover")


# --------------------------------------------------------------------------- #
# Photo reuse — edit the words without paying for the images again
# --------------------------------------------------------------------------- #

def test_a_rebuild_with_its_photos_supplied_makes_no_image_call(provider, fast):
    first, first_previews = _build(PLAN, _pack(), page_size="letter")
    photos, sources = db.artifact_photos(first), db.artifact_photo_sources(first)
    assert set(photos) == set(_image_slots("cover", "closing")) == set(sources)
    assert all(Image.open(io.BytesIO(data)).format == "PNG" for data in photos.values())
    provider.calls.clear()
    edited = {**PLAN, "cover": {**PLAN["cover"], "subtitle": "Edited words."}}
    # No owner either: nothing is generated, so no run needs one.
    again, previews = db._designed_document("brochure", edited, _pack(), page_size="letter",
                                            photos=photos, photo_sources=sources)
    assert provider.calls == []                                       # zero image calls
    prov = db.artifact_provenance(again)
    assert prov["photo_calls"] == 0 and prov["photos_ai"] is True and prov["ai"] is True
    for n, page in enumerate(prov["pages"]):
        before = db.artifact_pages(first)[n]["image"]
        if page["photo_slot"] in photos:
            assert page["image"] == {**before, "reused": True} and page["flags"] == []
        else:
            assert page["image"] == before
    assert previews[4][1] == first_previews[4][1]                     # the closing page is pixel-identical
    assert previews[0][1] != first_previews[0][1]                     # the cover shows the edited words
    assert db.artifact_photos(again) == photos                        # and can be passed on again


def test_only_the_missing_slot_is_generated(provider, fast):
    first, _ = _build(PLAN, _pack())
    photos = db.artifact_photos(first)
    for sid in photos:                                  # leave one image out: exactly its stages run
        provider.calls.clear()
        rest = {k: v for k, v in photos.items() if k != sid}
        art, _ = _build(PLAN, _pack(), photos={**rest, "flyer": b"ignored: no such slot here"})
        assert [c["stage"] for c in provider.calls] == _stages(sid)
        assert db.artifact_provenance(art)["photo_calls"] == _calls(sid)
    provider.calls.clear()
    _build(PLAN, _pack(), photos=photos)
    assert provider.calls == []


def test_a_photo_kept_for_a_slot_that_is_now_drawn_is_ignored_on_a_rebuild(provider, fast):
    """A run generated before a slot stopped being an image still holds that
    slot's photo. Passed back on a re-render it is ignored: no call is made for
    it, no page reports it, it is not stored again, and the pages are the same
    picture as without it."""
    drawn = [sid for sid in ("cover", "closing") if not _stages(sid)]
    if not drawn:
        pytest.skip("every photo slot of this spec is an image")
    first, plain = _build(PLAN, _pack())
    kept = db.artifact_photos(first)
    stale = next(iter(kept.values()))
    provider.calls.clear()
    art, previews = _build(PLAN, _pack(), photos={**kept, **{sid: stale for sid in drawn}})
    assert provider.calls == []
    assert set(db.artifact_photos(art)) == set(kept)
    assert not {row["photo_slot"] for row in db.artifact_pages(art)} & set(drawn)
    assert [p[1] for p in previews] == [p[1] for p in plain]


def test_a_supplied_photo_with_no_record_is_shown_but_not_credited_to_the_model(provider, fast):
    first, _ = _build(PLAN, _pack())
    provider.calls.clear()
    art, _ = _build(PLAN, _pack(), photos=db.artifact_photos(first))
    prov = db.artifact_provenance(art)
    assert provider.calls == []
    assert prov["pages"][0]["image"]["kind"] == "supplied" and prov["pages"][0]["flags"] == []
    assert prov["photos_ai"] is False and prov["ai"] is False and "supplied" in prov["fallback_reason"]


def test_a_supplied_photo_that_is_not_an_image_is_refused(provider, fast):
    with pytest.raises(ValueError, match=r"photos\['cover'\] is not an image"):
        _build(PLAN, _pack(), photos={"cover": b"not a picture"})
    assert provider.calls == []


def test_a_failed_build_says_what_it_had_already_spent_on_images(monkeypatch, provider, fast):
    with pytest.raises(bl.BrochurePlanError) as refused:
        _build({**PLAN, "cover": {"title": ""}}, _pack())
    assert refused.value.image_calls == 0 and provider.calls == []      # refused before any image

    def broken(*a, **k):
        raise RuntimeError("the PDF writer fell over")
    monkeypatch.setattr(db, "_assemble_brochure_pdf", broken)
    with pytest.raises(RuntimeError, match="fell over") as late:
        _build(PLAN, _pack())
    assert late.value.image_calls == _calls("cover", "closing") == len(provider.calls)   # already paid for


def test_a_document_never_makes_more_image_calls_than_its_spec_allows(monkeypatch, provider, fast):
    """The budget is data (``documents.<kind>.image_calls``); a build that would
    need more is refused before it makes a single call."""
    allowed = SPEC["documents"]["brochure"]["image_calls"]
    assert allowed >= _calls("cover", "closing")                       # the shipped spec is self-consistent
    monkeypatch.setitem(db._DOCUMENTS["brochure"], "image_calls", _calls("cover", "closing") - 1)
    with pytest.raises(RuntimeError, match="render_spec.json allows it") as exc:
        _build(PLAN, _pack())
    assert provider.calls == [] and exc.value.image_calls == 0
    # ... and a slot whose source the spec does not define is a clear error, not a guess.
    monkeypatch.setitem(db._DOCUMENTS["brochure"], "image_calls", allowed)
    monkeypatch.delitem(db._IMAGE_SOURCES, _source("closing"))
    with pytest.raises(RuntimeError, match="names no image source"):
        _build(PLAN, _pack())
    assert provider.calls == []


def test_the_builders_numbers_are_the_specs_not_literals_in_code():
    out = SPEC["output"]
    assert (db._PDF_JPEG_QUALITY, db._PREVIEW_MAX_W, db._PREVIEW_JPEG_QUALITY) == (
        out["pdf_jpeg_quality"], out["preview_max_width_px"], out["preview_jpeg_quality"])
    for kind, entry in br.spec_table(SPEC["documents"]).items():
        assert db._DOCUMENTS[kind]["default_page_size"] == entry["default_page_size"]
        assert db._DOCUMENTS[kind]["image_calls"] == entry["image_calls"]
    assert db._IMAGE_SOURCES == br.spec_table(SPEC["image_sources"])


# --------------------------------------------------------------------------- #
# What a build will spend, before it is built
# --------------------------------------------------------------------------- #

def test_planned_image_calls_is_exactly_what_the_build_then_spends(provider, fast):
    cover_only = {"source": "llm", "cover": {"title": "Only a cover"}, "pages": []}
    no_closing = {**PLAN, "pages": PLAN["pages"][:3]}
    for kind, plan in (("brochure", PLAN), ("brochure", cover_only), ("brochure", no_closing), ("flyer", FLYER)):
        provider.calls.clear()
        planned = db.planned_image_calls(kind, plan)
        art, _ = _build(plan, _pack(), kind=kind)
        assert planned == len(provider.calls) == db.artifact_provenance(art)["photo_calls"], kind
        assert planned <= SPEC["documents"][kind]["image_calls"]
    # ... and it is the count the spec's slots and sources give, not a number of its own.
    assert db.planned_image_calls("brochure", PLAN) == _calls("cover", "closing")
    assert db.planned_image_calls("flyer", FLYER, page_size="a4") == _calls("flyer")


def test_the_image_plan_follows_the_spec_when_the_spec_changes(monkeypatch, provider, fast):
    """Take the scene stage away from the cover's source and the plan, the
    count and the build all change together — nothing is fixed at 'two'."""
    one_stage = {**db._IMAGE_SOURCES, _source("cover"): {"stages": [1]}}
    monkeypatch.setattr(db, "_IMAGE_SOURCES", one_stage)
    assert db.planned_image_calls("brochure", PLAN) == 1
    art, _ = _build(PLAN, _pack())
    assert [c["stage"] for c in provider.calls] == [1]
    prov = db.artifact_provenance(art)
    assert prov["photo_calls"] == 1 and prov["pages"][0]["image"]["stage"] == 1      # the cover shows stage 1
    assert db._stage_plan([]) == [] and db._stage_plan(db._IMAGE_SOURCES) == [1]


def test_planned_image_calls_is_pure_and_refuses_what_a_build_would_refuse(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the image plan must not touch images, fonts, the logo or storage")
    for name in ("_brochure_logo", "_brochure_font_loader", "_brand_palette", "_document_images",
                 "_study_brand_brochures"):
        monkeypatch.setattr(db, name, forbidden)
    monkeypatch.setattr(db.providers, "get_provider", forbidden)
    monkeypatch.setattr(gd_pipeline, "establish_base", forbidden)
    assert db.planned_image_calls("brochure", PLAN) == _calls("cover", "closing")      # no pack is even passed
    with pytest.raises(ValueError, match="No image plan for creative type"):
        db.planned_image_calls("carousel", {})
    with pytest.raises(ValueError, match="Unknown brochure page size"):
        db.planned_image_calls("brochure", PLAN, page_size="b5")
    with pytest.raises(bl.BrochurePlanError, match="cover must be an object"):
        db.planned_image_calls("brochure", {"cover": "nope"})


# --------------------------------------------------------------------------- #
# A kit with no colours is drawn in neutral greys and says so
# --------------------------------------------------------------------------- #

class _NoColours:
    """A brand pack whose kit gives no gradient (fonts and logo borrowed)."""

    def __init__(self, locked_colors):
        real = _pack("medvirtual")
        self.id, self.name = real.id, real.name
        self.fonts_dir, self.font_variants, self.default_font = real.fonts_dir, real.font_variants, real.default_font
        self.logo_path, self.locked_colors = real.logo_path, locked_colors


@pytest.mark.parametrize("locked", [{}, {"gradient": []}, {"gradient": ["not-a-colour", ""]}, {"gradient": "blue"}])
def test_a_kit_with_no_gradient_gets_the_neutral_palette_and_every_page_is_flagged(provider, fast, locked):
    neutral = SPEC["neutral_palette"]
    palette = db._brand_palette(_NoColours(locked))
    assert palette["neutral"] is True and palette["gradient"] == neutral["gradient"]
    assert palette["deep"] == neutral["gradient"][-1] and palette["text"] == neutral["text"]
    art, _ = _build(PLAN, _NoColours(locked))
    prov = db.artifact_provenance(art)
    assert prov["brand_colours"] is False
    for page in prov["pages"]:
        (flag,) = page["flags"]
        assert flag["code"] == "no_brand_gradient" and "neutral greys" in flag["message"]
    assert any("neutral greys" in w for w in prov["warnings"])
    # A kit WITH colours is untouched, and one colour is still the kit's own colour.
    own = db._brand_palette(_pack("medvirtual"))
    assert own["neutral"] is False and own["gradient"] == list(_pack("medvirtual").locked_colors["gradient"])
    one = db._brand_palette(_NoColours({"gradient": ["#137A9A"]}))
    assert one["neutral"] is False and one["deep"] == "#137A9A" and one["light"] == neutral["gradient"][0]
    real, _ = _build(PLAN, _pack("medvirtual"))
    assert db.artifact_provenance(real)["brand_colours"] is True
    assert all(p["flags"] == [] for p in db.artifact_provenance(real)["pages"])


def test_no_brands_colour_is_a_default_anywhere_in_the_renderer():
    """The fallback palette is the spec's, and it is grey. (LegalSoft's blue
    used to be what a kit with no gradient was drawn in.)"""
    import inspect

    brand_colours = {c.upper() for name in BRANDS
                     for c in _pack(name).locked_colors.get("gradient", [])} - {"#FFFFFF"}
    for module in (db, bl, br):
        source = inspect.getsource(module).upper()
        assert not [c for c in brand_colours if c in source], module.__name__
    spec_text = json.dumps(SPEC).upper()
    assert not [c for c in brand_colours if c in spec_text]
    for colour in SPEC["neutral_palette"]["gradient"]:
        r, g, b = br.parse_hex(colour)
        assert max(r, g, b) - min(r, g, b) <= 40, f"{colour} is not a grey"
    assert db._hex_to_rgb("not a colour") == br.NEUTRAL_INK


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s["documents"].pop("flyer"), "documents.flyer is missing"),
    (lambda s: s["documents"].update(poster=dict(s["documents"]["flyer"])),
     "documents.poster names a document this builder cannot build"),
    (lambda s: s["image_sources"].update(render={"stages": [1, 2, 3]}),
     "image_sources.render.stages asks for stage 3; the image pipeline has stages 1, 2"),
])
def test_a_spec_the_builder_cannot_honour_fails_when_the_module_loads(mutate, needle):
    import copy

    db.check_spec(SPEC)
    broken = copy.deepcopy(SPEC)
    mutate(broken)
    with pytest.raises(br.SpecError) as exc:
        db.check_spec(broken)
    assert needle in str(exc.value)


# --------------------------------------------------------------------------- #
# Showcase 2026-12-01 — the photo slot, the logo's white box, the icon-only logo
# --------------------------------------------------------------------------- #

class _Scene:
    """A provider that answers like the real pipeline: stage 1 is a plain brand
    foundation, stage 2 is THAT foundation with a scene on the bottom third."""

    name, supports_negative, model = "openrouter", False, "test/image-model"
    FOUNDATION, SCENE = (240, 130, 20), (20, 60, 30)

    def __init__(self):
        self.calls = []

    def generate(self, prompt, *, reference_images=None, width=1080, height=1080, **kw):
        self.calls.append(prompt)
        image = Image.new("RGB", (width, height), self.FOUNDATION)
        if reference_images:
            image.paste(self.SCENE, (0, height * 2 // 3, width, height))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue(), "image/png"


def test_the_cover_shows_the_scene_and_never_a_wash_of_the_foundation_above_it(monkeypatch, fast):
    """Stage 2 is the scene composited ON the brand foundation, so its image
    still contains the foundation. The slot is filled with the scene; the
    foundation above it is not painted at all, and the only fade is the one
    that meets the text area."""
    fake = _Scene()
    monkeypatch.setattr(gd_pipeline, "get_provider", lambda *a, **k: fake)
    art, previews = _build(PLAN, _pack("remote_attorneys"), page_size="letter")
    record = db.artifact_pages(art)[0]["image"]
    x0, y0, x1, y1 = record["subject_box"]
    assert x0 <= 0.02 and x1 >= 0.98 and y1 >= 0.98 and 0.6 <= y0 <= 0.72      # the bottom third, found
    cover = Image.open(io.BytesIO(previews[0][1])).convert("RGB")
    layout = _layouts(PLAN, "remote_attorneys", "letter", dpi=72)[0]
    k = cover.width / layout.spec.size[0]
    left, top, right, bottom = (round(v * k) for v in layout.photo.box)

    def is_foundation(px):
        return px[0] > 200 and px[2] < 90 and px[1] > 90                       # the stub's orange

    column = [cover.getpixel(((left + right) // 2, y)) for y in range(top, bottom)]
    assert not [px for px in column if is_foundation(px)], "the brand foundation washes over the cover"
    scene_rows = [i for i, px in enumerate(column) if max(abs(px[c] - _Scene.SCENE[c]) for c in range(3)) < 30]
    assert len(scene_rows) >= 0.25 * len(column)                               # the scene was enlarged to fill
    assert scene_rows[-1] == len(column) - 1                                   # and stands on the bottom edge
    assert scene_rows[0] > 0.25 * len(column)                                  # above it: the page, clean
    page_px = column[2]
    assert min(page_px) > 215                                                  # (the page's own light surface)
    # The framing is asked for in words too (data: the slot's 'framing'), with no placement
    # sentence that reserves empty background.
    prompt = fake.calls[1]
    assert "fills the frame" in prompt and "open negative space" not in prompt
    assert "completely free of the subject" not in prompt
    # A rebuild from the stored image treats it the same way: the record carries the box.
    again, again_previews = db._designed_document(
        "brochure", PLAN, _pack("remote_attorneys"), page_size="letter",
        photos=db.artifact_photos(art), photo_sources=db.artifact_photo_sources(art))
    assert again_previews[0][1] == previews[0][1]


def test_the_closing_band_is_the_kits_own_ramp_not_a_cropped_foundation(monkeypatch, fast):
    """The stage-1 foundation is a backdrop for a subject; cropped into a band
    it read as a blob. The band is drawn from the kit's colours instead — the
    same for every brand, and it costs no image."""
    fake = _Scene()
    monkeypatch.setattr(gd_pipeline, "get_provider", lambda *a, **k: fake)
    art, previews = _build(PLAN, _pack("remote_attorneys"), page_size="letter")
    closing = db.artifact_pages(art)[-1]
    # Not an image: nothing to store, pass back or pay for — the page reports no photo slot.
    assert closing["photo_slot"] is None and closing["image"] is None
    assert closing["flags"] == [] and set(db.artifact_photos(art)) == {"cover"}
    assert SPEC["image_sources"][_source("closing")]["stages"] == []
    page = Image.open(io.BytesIO(previews[-1][1])).convert("RGB")
    theme = bl.Theme.from_palette(db._brand_palette(_pack("remote_attorneys")))
    top_row = [page.getpixel((x, 2)) for x in range(10, page.width - 10, 40)]
    assert all(max(abs(px[c] - theme.brand[c]) for c in range(3)) < 24 for px in top_row)   # the kit's deep colour
    assert max(max(px[c] for px in top_row) - min(px[c] for px in top_row) for c in range(3)) <= 12   # across: flat
    assert db.planned_image_calls("brochure", {**PLAN, "pages": PLAN["pages"][-1:]}) == _calls("cover")


def test_a_kit_with_a_wordmark_never_shows_the_icon_alone(provider, fast):
    """MedVirtual's chosen logo is its icon; the kit also ships wordmarks. The
    cover and the footer carry the name."""
    pack = _pack("medvirtual")
    chosen = br.load_logo(db._brochure_logo(pack))
    assert chosen.width / chosen.height < SPEC["logo"]["wordmark_min_aspect"]  # the icon
    variants = db._brochure_logo_variants(pack)
    assert variants and pack.logo_path.read_bytes() not in variants
    loader, _state = db._brochure_font_loader(pack)
    layouts = bl.layout_brochure(bl.compose_brochure(PLAN), spec=br.page_spec("letter", dpi=72),
                                 palette=db._brand_palette(pack), font_loader=loader,
                                 logo=[db._brochure_logo(pack), *variants])
    for lay in layouts:
        x0, y0, x1, y1 = lay.logo_box
        assert (x1 - x0) / (y1 - y0) >= SPEC["logo"]["wordmark_min_aspect"], lay.template
        mark = next(op.args["image"] for op in lay.ops if op.kind == "logo")
        tone = br.logo_tone(mark)
        assert br.worst_contrast(tone, (br.WHITE,)) >= SPEC["thresholds"]["logo_visible_contrast"]
    # ... and that is what the build paints: the cover differs from an icon-only render.
    full, (cover_full, *_r) = _build(PLAN, pack, page_size="letter")
    icon, (cover_icon, *_r) = _build(PLAN, pack, page_size="letter", logo_png=db._brochure_logo(pack))
    assert cover_full[1] != cover_icon[1]
    # A kit with only an icon still gets its icon (no logo is invented).
    only = bl.layout_brochure(bl.compose_brochure(PLAN), spec=br.page_spec("letter", dpi=72),
                              palette=db._brand_palette(pack), font_loader=loader,
                              logo=db._brochure_logo(pack))[0]
    lx0, ly0, lx1, ly1 = only.logo_box
    assert (lx1 - lx0) / (ly1 - ly0) < SPEC["logo"]["wordmark_min_aspect"]


def test_the_logo_never_sits_on_a_white_box(provider, fast):
    """Remote Attorneys' chosen logo is saved on an opaque white tile. No
    variant is painted with a white rectangle behind it on a tinted page."""
    pack = _pack("remote_attorneys")
    raw = Image.open(io.BytesIO(db._brochure_logo(pack))).convert("RGBA")
    assert raw.split()[3].getextrema() == (255, 255)                           # the white box, as shipped
    art, previews = _build(PLAN, pack, page_size="letter")
    inner = Image.open(io.BytesIO(previews[1][1])).convert("RGB")
    layout = _layouts(PLAN, "remote_attorneys", "letter", dpi=72)[1]
    k = inner.width / layout.spec.size[0]
    x0, y0, x1, y1 = (round(v * k) for v in layout.logo_box)
    around = [inner.getpixel((x, y)) for x in (x0 + 1, x1 - 2) for y in (y0 + 1, y1 - 2)]
    assert not [px for px in around if min(px) >= 250], "a white box is painted behind the logo"


def test_on_page_is_called_after_each_page(provider, fast):
    seen = []
    db.build("brochure", PLAN, _pack(), owner=_owner(_pack()), on_page=lambda done, total: seen.append((done, total)))
    assert seen == [(1, 5), (2, 5), (3, 5), (4, 5), (5, 5)]

    def broken(done, total):
        raise RuntimeError("progress bar fell over")
    assert db.build("brochure", PLAN, _pack(), owner=_owner(_pack()), on_page=broken)   # never sinks the build


def test_nothing_on_the_document_path_asks_an_image_provider_directly():
    """The four-step pipeline is the only image engine. Every ``.generate(``
    call on a provider under ``creative/`` is listed here by function; the
    brochure and flyer path has none. ``build_blog_images`` is the one
    remaining direct caller — a different rail, not moved in this pass."""
    import ast
    import pathlib

    callers = set()
    for path in pathlib.Path(db.__file__).parent.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "generate"):
                    callers.add(fn.name)
    assert callers <= {"build_blog_images", "_image"}, callers
    assert not hasattr(db, "_render_brochure_photos") and not hasattr(db, "_bg_prompt")


@pytest.mark.parametrize("plan,error", [
    ({**PLAN, "pages": [{"template": "card_grid", "heading": "H", "cards": [{"title": "x", "bullets": "a, b"}]}]},
     "list of separate text items"),
    ({**PLAN, "pages": [{"template": "hero", "heading": "H"}]}, "does not exist"),
    ({**PLAN, "pages": [{"template": "card_grid", "heading": "Roles", "cards": []}]}, "no card text"),
    ({**PLAN, "cover": {"title": ""}}, "cover has no title"),
    ({**PLAN, "pages": [{"template": "testimonial", "quote": "Too long. " * 700, "author": "A"}]},
     "too long to fit"),
])
def test_a_plan_that_cannot_be_rendered_fails_before_any_image_is_requested(monkeypatch, provider, fast,
                                                                             plan, error):
    studied = []
    monkeypatch.setattr(db, "_study_brand_brochures", lambda brand_id: studied.append(brand_id) or "")
    with pytest.raises(bl.BrochurePlanError, match=error) as exc:
        db.build_brochure_pdf(plan, _pack())
    assert isinstance(exc.value, ValueError)
    assert provider.calls == [] and studied == []          # not one model call was spent


def test_a_failed_photo_does_not_sink_the_document_and_is_said_so(monkeypatch, fast):
    fake = _Provider(fail_on={2})                             # Stage 2 fails; Stage 1 had succeeded
    monkeypatch.setattr(gd_pipeline, "get_provider", lambda *a, **k: fake)
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert prov["ai"] is False and prov["photos_ai"] is False
    assert prov["photo_calls"] == _calls("cover", "closing")
    assert "Image generation failed" in prov["fallback_reason"] and "502" not in prov["fallback_reason"]
    flagged = [p["index"] for p in prov["pages"] if any(f["code"] == "stand_in_image" for f in p["flags"])]
    assert flagged == [1]                                     # the cover; its reason is on the page
    assert prov["pages"][0]["image"] == {"kind": "stand_in", "reason": prov["pages"][0]["flags"][0]["message"]}
    if _stages("closing"):      # (were the closing band an image, the foundation it paid for is still used)
        assert prov["pages"][4]["image"]["kind"] == _source("closing")
    assert set(db.artifact_photos(art)) == set(_image_slots("closing"))
    assert len(_doc(art).pages) == 5


def test_a_failed_foundation_leaves_every_slot_on_the_brand_background(monkeypatch, fast):
    fake = _Provider(fail_on={1})
    monkeypatch.setattr(gd_pipeline, "get_provider", lambda *a, **k: fake)
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert len(fake.calls) == 1 and prov["photo_calls"] == 1          # no Stage 2 without a Stage 1
    codes = {p["index"]: [f["code"] for f in p["flags"]] for p in prov["pages"]}
    assert codes == {1: ["stand_in_image"], 2: [], 3: [], 4: [],
                     5: ["stand_in_image"] if _stages("closing") else []}


def test_without_an_image_provider_the_photo_pages_show_the_brand_background(monkeypatch, fast):
    def unavailable(*a, **k):
        raise db.providers.ImageProviderUnavailable("no image-model API key configured")
    monkeypatch.setattr(gd_pipeline, "get_provider", unavailable)
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert prov["ai"] is False and prov["photo_calls"] == 0
    assert "No image model is available (no image-model API key configured)" in prov["fallback_reason"]
    codes = {p["index"]: [f["code"] for f in p["flags"]] for p in prov["pages"]}
    assert codes == {1: ["stand_in_image"], 2: [], 3: [], 4: [],
                     5: ["stand_in_image"] if _stages("closing") else []}
    assert len(_doc(art).pages) == 5


def test_mock_provider_output_is_never_badged_ai(fast):
    # tests/conftest.py selects GD_IMAGE_PROVIDER=mock: a placeholder, whatever else succeeded.
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert prov["ai"] is False and "mock" in prov["fallback_reason"]
    assert [f["code"] for f in prov["pages"][0]["flags"]] == ["stand_in_image"]
    assert prov["pages"][0]["image"]["provider"] == "mock" and prov["pages"][0]["image"]["stand_in"] is True
    assert prov["photo_calls"] == _calls("cover", "closing")   # it went through the same stages


# --------------------------------------------------------------------------- #
# Provenance — whose words, whose pictures
# --------------------------------------------------------------------------- #

def test_ai_written_copy_with_every_photo_generated_is_marked_ai(provider, fast):
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert prov["ai"] is True and prov["fallback_reason"] is None
    assert prov["copy_source"] == "llm" and prov["photos_ai"] is True
    assert prov["logo"] is True and prov["logo_reason"] is None
    assert prov["warnings"] == []
    name, data, mime = art          # still the plain 3-tuple every caller unpacks
    assert mime == "application/pdf"


@pytest.mark.parametrize("source,copy_source,phrase", [
    ("manual", "manual", "written by the user"),
    ("deterministic", "template", "built-in template"),
    (None, "unknown", "does not say who wrote"),
    ("something-else", "unknown", "does not say who wrote"),
])
def test_a_pdf_is_never_called_ai_made_when_its_words_were_not(provider, fast, source, copy_source, phrase):
    plan = {k: v for k, v in PLAN.items() if k != "source"}
    if source is not None:
        plan["source"] = source
    art, _ = _build(plan, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert prov["ai"] is False and prov["copy_source"] == copy_source
    assert phrase in prov["fallback_reason"]
    assert prov["photos_ai"] is True            # the photos were generated; the flag says which part was not


def test_provenance_is_plain_data_the_run_manifest_can_store(provider, fast):
    import json

    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert json.loads(json.dumps(prov)) == prov
    assert set(prov) >= {"ai", "fallback_reason", "copy_source", "photos_ai", "photo_calls", "logo",
                         "logo_reason", "page_size", "dpi", "page_count", "pages", "warnings"}
    assert all("preview" not in page for page in prov["pages"])     # bytes stay off the manifest


# --------------------------------------------------------------------------- #
# Per-page results: index, title, preview, flags
# --------------------------------------------------------------------------- #

def test_every_page_comes_back_with_its_index_title_preview_and_flags(provider, fast):
    art, previews = _build(PLAN, _pack(), page_size="letter")
    pages = db.artifact_pages(art)
    assert [p["index"] for p in pages] == [1, 2, 3, 4, 5]
    assert [p["plan_index"] for p in pages] == [0, 1, 2, 3, 4]
    assert [p["template"] for p in pages] == ["cover", "card_grid", "steps", "testimonial", "cta_contact"]
    assert [p["title"] for p in pages] == ["Your Firm, Fully Staffed", "Staffing Built Around Your Caseload",
                                           "Fully Staffed in Three Steps", "", "Book a free staffing call"]
    assert all(p["flags"] == [] and p["continued"] is False for p in pages)
    assert [p["photo_slot"] for p in pages] == ["cover", None, None, None,
                                                "closing" if _stages("closing") else None]
    assert db.artifact_previews(art) == previews == [p["preview"] for p in pages]
    for n, (name, data, mime) in enumerate(previews, 1):
        assert name == f"page-{n:02d}.jpg" and mime == "image/jpeg"
        assert Image.open(io.BytesIO(data)).format == "JPEG"
    assert db.artifact_pages(("x.png", b"", "image/png")) == [] == db.artifact_previews(("x", b"", "y"))


def test_previews_are_screen_sized_copies_of_the_print_pages(provider):
    plan = {"source": "llm", "cover": PLAN["cover"], "pages": []}
    art, (preview,) = _build(plan, _pack(), page_size="letter")
    image = Image.open(io.BytesIO(preview[1]))
    assert image.size == (1240, 1605)                        # the 2550 x 3300 page, reduced
    assert len(preview[1]) < 600_000


def test_a_page_whose_text_had_to_shrink_is_flagged(provider):
    # (true print resolution: whether text must shrink is decided in real pixels)
    long_title = "Experienced Virtual Professionals For Growing Practices Across The United States Of America"
    long_subtitle = ("Pre-vetted, trained and managed remote staff who join your team in days — with "
                     "month-to-month terms, a dedicated success manager and no recruiting fees.")
    plan = {**PLAN, "cover": {**PLAN["cover"], "title": long_title, "highlight": "",
                              "subtitle": long_subtitle},
            "pages": [PLAN["pages"][-1]]}
    art, _ = _build(plan, _pack("medvirtual"), page_size="legacy")
    cover, closing = db.artifact_pages(art)
    (flag,) = cover["flags"]
    assert flag["code"] == "text_shrunk" and "smaller" in flag["message"]
    assert closing["flags"] == []
    report = db.check_brochure_fit(plan, _pack("medvirtual"), page_size="legacy")
    assert [p["status"] for p in report["pages"]] == ["shrunk", "fits"]      # the check said so first


def test_content_that_continues_is_reported_as_extra_pages_of_the_same_plan_page(provider, fast):
    cards = [{"title": f"Role {i}", "initials": "",
              "bullets": [f"A long responsibility of role {i} that needs a couple of lines to say"] * 3}
             for i in range(14)]
    plan = {"source": "llm", "cover": {"title": "T"},
            "pages": [{"template": "card_grid", "heading": "Roles", "cards": cards}]}
    art, _ = _build(plan, _pack(), page_size="legacy")
    pages = db.artifact_pages(art)
    assert len(pages) >= 3
    assert [p["plan_index"] for p in pages[1:]] == [1] * (len(pages) - 1)
    assert [p["continued"] for p in pages[1:]] == [False] + [True] * (len(pages) - 2)
    assert all(p["title"] == "Roles" for p in pages[1:])


# --------------------------------------------------------------------------- #
# B4 — logo
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("brand", BRANDS)
def test_the_brand_logo_is_painted_on_the_cover(provider, fast, brand):
    pack = _pack(brand)
    with_logo, (cover_a, *_rest) = _build(PLAN, pack, page_size="letter")
    without, (cover_b, *_rest) = _build(PLAN, pack, page_size="letter", logo_png=None)
    assert db.artifact_provenance(with_logo)["logo"] is True
    assert cover_a[1] != cover_b[1]
    a = Image.open(io.BytesIO(cover_a[1])).convert("RGB")
    b = Image.open(io.BytesIO(cover_b[1])).convert("RGB")
    top = (0, 0, a.width, a.height // 5)                      # where the cover carries its logo
    assert a.crop(top).tobytes() != b.crop(top).tobytes()


def test_a_missing_logo_is_rendered_without_and_flagged_not_hidden(monkeypatch, provider, fast):
    monkeypatch.setattr(db, "_brochure_logo", lambda pack: None)
    art, _ = _build(PLAN, _pack(), page_size="letter")
    prov = db.artifact_provenance(art)
    assert len(_doc(art).pages) == 5                          # it did not fail
    assert prov["logo"] is False and "no logo" in prov["logo_reason"]
    for page in prov["pages"]:
        (flag,) = page["flags"]
        assert flag["code"] == "no_logo" and "no logo" in flag["message"]
    assert prov["ai"] is True                                 # a missing logo is not a provenance matter


def test_the_logo_comes_from_the_same_source_as_the_carousel_then_the_bundled_file(monkeypatch):
    from graphics_designer_agent import pipeline

    pack = _pack("medvirtual")
    monkeypatch.setattr(pipeline, "brand_logo_png", lambda brand_id: b"LOGO-ON-FILE:" + brand_id.encode())
    assert db._brochure_logo(pack) == b"LOGO-ON-FILE:medvirtual"
    monkeypatch.setattr(pipeline, "brand_logo_png", lambda brand_id: None)
    assert db._brochure_logo(pack) == pack.logo_path.read_bytes()

    def boom(brand_id):
        raise RuntimeError("firestore down")
    monkeypatch.setattr(pipeline, "brand_logo_png", boom)
    assert db._brochure_logo(pack) == pack.logo_path.read_bytes()      # a lookup failure never blocks

    class _NoLogo:
        id, logo_path = "legalsoft", None
    monkeypatch.setattr(pipeline, "brand_logo_png", lambda brand_id: None)
    assert db._brochure_logo(_NoLogo()) is None


# --------------------------------------------------------------------------- #
# B7 — the brand's own faces, by role
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("brand,heading,body", [
    ("legalsoft", "Causten-Bold.otf", "Causten-Regular.otf"),
    ("medvirtual", "BeVietnam-Bold.ttf", "BeVietnam-Regular.ttf"),
    ("remote_attorneys", "BeVietnam-Bold.ttf", "SFUIText-Regular.ttf"),
])
def test_each_brand_gets_bold_headings_and_regular_body_from_its_own_kit(brand, heading, body):
    files = {role: path.replace("\\", "/").rsplit("/", 1)[-1]
             for role, path in db._brochure_font_files(_pack(brand)).items()}
    assert files["heading"] == heading and files["body"] == body


def test_font_weight_is_read_from_the_face_name_when_the_kit_gives_no_number():
    assert db._variant_weight({"name": "Inter ExtraLight"}) == 200
    assert db._variant_weight({"name": "Inter SemiBold"}) == 600
    assert db._variant_weight({"name": "Inter Bold"}) == 700
    assert db._variant_weight({"name": "Inter"}) == 400
    assert db._variant_weight({"name": "Inter Bold", "weight": 650}) == 650
    assert not db._variant_upright({"name": "Inter Bold Italic"})
    assert not db._variant_upright({"name": "Inter Bold", "style": "oblique"})


def test_a_brand_with_one_face_uses_it_for_everything(tmp_path):
    (tmp_path / "Solo-Bold.ttf").write_bytes(b"x")

    class _OneFace:
        fonts_dir = tmp_path
        font_variants = [{"name": "Solo Bold", "file": "Solo-Bold.ttf"}]
    files = db._brochure_font_files(_OneFace())
    assert set(files.values()) == {str(tmp_path / "Solo-Bold.ttf")}


def test_a_brand_with_no_font_file_falls_back_at_the_requested_size_and_says_so(provider, fast):
    class _NoFonts:
        id, name, fonts_dir, font_variants, default_font, logo_path = "x", "X", None, [], "", None
        locked_colors = {"gradient": ["#FFFFFF", "#DDE6F7", "#9DB7E8", "#1746A2"], "text": "#0F0F0F"}
    load, state = db._brochure_font_loader(_NoFonts())
    font = load(48, "heading")
    assert font.size == 48 and state["fallback"] is True      # never Pillow's 10 px default
    art, _ = _build(PLAN, _NoFonts(), page_size="letter", logo_png=None)
    assert any("default typeface" in w for w in db.artifact_provenance(art)["warnings"])


# --------------------------------------------------------------------------- #
# The fit check the API calls before generating
# --------------------------------------------------------------------------- #

def test_check_brochure_fit_is_pure_no_image_call_no_logo_lookup(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the fit check must not touch images, the logo or storage")
    monkeypatch.setattr(db.providers, "get_provider", forbidden)
    monkeypatch.setattr(gd_pipeline, "get_provider", forbidden)
    monkeypatch.setattr(gd_pipeline, "establish_base", forbidden)
    monkeypatch.setattr(db, "_brochure_logo", forbidden)
    monkeypatch.setattr(db, "_study_brand_brochures", forbidden)
    monkeypatch.setattr(db, "_document_images", forbidden)
    report = db.check_brochure_fit(PLAN, _pack(), page_size="letter")
    assert report["ok"] is True and report["page_size"] == "letter" and len(report["pages"]) == 5
    assert {s["status"] for p in report["pages"] for s in p["slots"]} <= {"fits", "shrunk"}
    assert report == db.check_fit("brochure", PLAN, _pack(), page_size="letter")   # the old name is an alias
    flyer = db.check_fit("flyer", FLYER, _pack())
    assert flyer["ok"] is True and flyer["page_size"] == "letter" and len(flyer["pages"]) == 1
    with pytest.raises(ValueError, match="No fit check for creative type"):
        db.check_fit("carousel", {}, _pack())


@pytest.mark.parametrize("brand", BRANDS)
@pytest.mark.parametrize("size", ["letter", "a4", "legacy"])
def test_the_fit_check_predicts_the_flags_of_the_real_build(provider, fast, brand, size):
    long_title = "Experienced Virtual Professionals For Growing Practices Across The United States"
    plan = {**PLAN, "cover": {**PLAN["cover"], "title": long_title, "highlight": ""}}
    report = db.check_brochure_fit(plan, _pack(brand), page_size=size)
    # (the fixture paints small, so compare against a layout at the same true resolution)
    pack = _pack(brand)
    loader, _state = db._brochure_font_loader(pack)
    layouts = bl.layout_brochure(bl.compose_brochure(plan), spec=br.page_spec(size),
                                 palette=db._brand_palette(pack), font_loader=loader,
                                 logo=db._brochure_logo(pack))
    assert [p["status"] == "shrunk" for p in report["pages"]] == [lay.text_shrunk for lay in layouts]


def test_the_fit_check_reports_overflow_and_the_build_refuses_the_same_plan(provider, fast):
    plan = {**PLAN, "pages": [*PLAN["pages"][:3],
                              {"template": "testimonial", "quote": "Too long. " * 700, "author": "A"},
                              PLAN["pages"][-1]]}
    report = db.check_brochure_fit(plan, _pack(), page_size="a4")
    assert report["ok"] is False
    (error,) = report["errors"]
    assert error["page"] == 5 and error["slot"] == "pages[3].quote" and error["chars_over"] > 300
    with pytest.raises(bl.BrochureFitError) as exc:
        db.build_brochure_pdf(plan, _pack(), page_size="a4", owner=_owner(_pack()))
    assert str(exc.value) == error["message"] and "Page 5" in error["message"]
    # What the API maps onto its inputs: the plan page, the field, and how far over.
    assert (exc.value.page_index, exc.value.slot_key) == (4, "pages[3].quote")
    assert exc.value.chars_over == error["chars_over"]
    assert provider.calls == []


# --------------------------------------------------------------------------- #
# Flyer — one page, the same engine
# --------------------------------------------------------------------------- #

FLYER = {
    "type": "flyer", "source": "llm", "needs": [], "unplaced_copy": [], "variant": "event",
    "headline": "Free Webinar: Scale Your Firm With Virtual Legal Staff",
    "highlight": "Virtual Legal Staff",
    "subhead": "A 45-minute live session for managing partners.",
    "details": [{"label": "Date", "value": "Thursday, March 18, 2027"},
                {"label": "Time", "value": "11:00 AM Pacific"},
                {"label": "Where", "value": "Live on Zoom"}],
    "bullets": ["How firms cut intake response time", "Which tasks to delegate first"],
    "price_line": "Free to attend",
    "cta": {"label": "Reserve Your Seat", "url": "legalsoft.example/webinar"},
    "contact": {"phone": "(424) 555-0147", "email": "events@legalsoft.example"},
    "bg": "a managing partner on a video call",
    "creative_type": "flyer", "count": 1, "grounded": False, "rationale": "", "decisions": [],
}


@pytest.mark.parametrize("variant", ["event", "service", "promo"])
def test_build_dispatches_a_flyer_as_a_one_page_pdf_with_two_image_calls(provider, variant):
    plan = {**FLYER, "variant": variant}
    (art,) = db.build("flyer", plan, _pack(), owner=_owner(_pack()))
    name, data, mime = art
    assert name == "free-webinar-scale-your-firm-with-virtual-legal-staff.pdf" and mime == "application/pdf"
    doc = _doc(art)
    assert len(doc.pages) == 1
    box = doc.pages[0].mediabox
    assert (round(float(box.width)), round(float(box.height))) == (612, 792)     # Letter by default
    (image,) = doc.pages[0].images
    assert Image.open(io.BytesIO(image.data)).size == (2550, 3300)               # 300 DPI
    assert [c["stage"] for c in provider.calls] == _stages("flyer")               # the same for every variant
    assert "a managing partner on a video call" in provider.calls[1]["prompt"]
    prov = db.artifact_provenance(art)
    assert prov["document"] == "flyer" and prov["ai"] is True
    assert prov["photo_calls"] == _calls("flyer") <= SPEC["documents"]["flyer"]["image_calls"]
    (page,) = db.artifact_pages(art)
    assert (page["index"], page["plan_index"], page["template"], page["photo_slot"]) == (1, 0, "flyer", "flyer")
    assert page["title"] == FLYER["headline"] and page["flags"] == []
    assert page["image"]["kind"] == _source("flyer") and page["image"]["stage"] == _stages("flyer")[-1]
    assert doc.metadata.title == FLYER["headline"] and doc.metadata.author == _pack().name
    uris = {a.get_object()["/A"]["/URI"] for a in doc.pages[0].get("/Annots", [])}
    assert uris == {"https://legalsoft.example/webinar", "tel:4245550147", "mailto:events@legalsoft.example"}
    shown = _squash(" ".join(text for _x, _y, text in _text_runs(doc.pages[0])))
    for text in (FLYER["headline"], FLYER["subhead"], "Thursday, March 18, 2027", "Reserve Your Seat",
                 "legalsoft.example/webinar", "Free to attend", "Which tasks to delegate first"):
        assert _squash(text) in shown


def test_a_flyer_rebuild_with_its_photo_supplied_makes_no_image_call(provider, fast):
    first, _ = _build(FLYER, _pack(), kind="flyer")
    photos = db.artifact_photos(first)
    assert set(photos) == {"flyer"}
    provider.calls.clear()
    (again,) = db.build("flyer", {**FLYER, "price_line": "Free — seats are limited"}, _pack(),
                        photos=photos, photo_sources=db.artifact_photo_sources(first))
    assert provider.calls == [] and db.artifact_provenance(again)["photo_calls"] == 0
    assert db.artifact_pages(again)[0]["image"]["reused"] is True


def test_a_flyer_takes_the_page_size_asked_for(provider, fast):
    for size, points in (("a4", (595, 842)), ("legacy", (595, 744))):
        art, _ = _build(FLYER, _pack("medvirtual"), kind="flyer", page_size=size)
        box = _doc(art).pages[0].mediabox
        assert (round(float(box.width)), round(float(box.height))) == points
        assert db.artifact_provenance(art)["page_size"] == size


@pytest.mark.parametrize("plan,needle,slot", [
    ({**FLYER, "headline": ""}, "no headline", "headline"),
    ({**FLYER, "variant": "poster"}, "variant must be one of", "variant"),
    ({**FLYER, "bullets": "one, two"}, "list of separate text items", "bullets"),
    ({**FLYER, "subhead": "Too long. " * 900}, "too long to fit", "subhead"),
])
def test_a_flyer_that_cannot_be_rendered_fails_before_any_image_is_requested(provider, fast, plan,
                                                                              needle, slot):
    with pytest.raises(bl.BrochurePlanError, match=needle) as exc:
        db.build("flyer", plan, _pack(), owner=_owner(_pack()))
    assert (exc.value.page_index, exc.value.slot_key) == (0, slot)
    assert provider.calls == []


def test_a_flyer_with_an_image_to_generate_and_no_owner_is_a_loud_error(provider, fast):
    with pytest.raises(db.OwnerRequired, match="'flyer'"):
        db.build("flyer", FLYER, _pack())
    assert provider.calls == []


def test_a_carousels_runs_are_recorded_under_the_owner_when_one_is_given(monkeypatch):
    seen = []
    real = gd_pipeline.establish_base

    def spy(*a, **k):
        seen.append(k.get("user_id"))
        return real(*a, **k)
    monkeypatch.setattr(gd_pipeline, "establish_base", spy)
    monkeypatch.setattr(gd_pipeline, "brand_logo_png", lambda brand_id: None)
    plan = {"creative_type": "carousel", "rationale": "", "text_mode": "images_only",
            "frames": [{"index": 1, "role": "hook", "headline": "Hi"}]}
    db.build("carousel", plan, _pack(), owner={"user_id": "user-9", "brand_id": "legalsoft"})
    db.build("carousel", plan, _pack())                 # a caller with no owner yet: the legacy default
    assert seen == ["user-9", None]


def test_the_fit_check_rejects_a_wrong_shape_and_an_unknown_size():
    with pytest.raises(bl.BrochurePlanError):
        db.check_brochure_fit({"cover": "nope"}, _pack())
    with pytest.raises(ValueError, match="Unknown brochure page size"):
        db.check_brochure_fit(PLAN, _pack(), page_size="b5")


# --------------------------------------------------------------------------- #
# The claims this module makes about itself
# --------------------------------------------------------------------------- #

def test_the_builder_no_longer_claims_live_text_or_print_grade_output():
    doc = db.__doc__ + (db.build_brochure_pdf.__doc__ or "")
    assert "RASTER" in doc and "not vector type" in doc
    assert "print-grade" not in doc and "selectable text, print" not in doc


def test_the_type_listing_says_what_is_really_made():
    from graphics_designer_agent import reference_library as rl

    from graphics_designer_agent.creative import document_rules

    # The row is derived from the document rules: the sizes offered and the
    # default the API really uses, measured on the renderer's own page.
    rules = document_rules.paper_rules("brochure")
    spec = rl.type_spec("brochure")
    assert spec["page_sizes"] == rules["offered"] and set(spec["page_sizes"]) <= set(br.PAGE_SIZES)
    assert spec["default_page_size"] == rules["default"]
    assert spec["target_dims"] == br.page_spec(rules["default"]).size
    assert spec["aspect_ratio"] == rl.aspect_ratio_str(*br.page_spec(rules["default"]).size)
    assert "raster" in spec["notes"] and "Multi-column" not in spec["notes"]
