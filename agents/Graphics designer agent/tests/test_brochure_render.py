# tests/test_brochure_render.py
"""Brochure render primitives: page sizes, colour maths, text wrapping, shapes."""
import io
from pathlib import Path

import pytest
from PIL import Image, ImageFont

from graphics_designer_agent.creative import brochure_render as br

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_CAUSTEN = _AGENT_ROOT / "Causten Font Family"
_BEVIETNAM = _AGENT_ROOT / "graphics_designer_agent" / "brands" / "medvirtual" / "fonts"


def _font(size=40, path=_CAUSTEN / "Causten-Regular.otf"):
    return ImageFont.truetype(str(path), size=size)


def _canvas(w=400, h=400, color=(255, 255, 255)):
    return Image.new("RGB", (w, h), color)


# --------------------------------------------------------------------------- #
# Page sizes — B11
# --------------------------------------------------------------------------- #

def test_page_sizes_are_letter_a4_and_the_legacy_page_at_print_resolution():
    assert br.PRINT_DPI == 300
    letter, a4, legacy = br.page_spec("letter"), br.page_spec("a4"), br.page_spec("legacy")
    assert (letter.width_pt, letter.height_pt) == (612.0, 792.0)       # 8.5 x 11 in
    assert letter.size == (2550, 3300)
    assert a4.size == (2480, 3508)                                     # 210 x 297 mm
    assert round(a4.width_pt / 72 * 25.4) == 210 and round(a4.height_pt / 72 * 25.4) == 297
    assert legacy.size == (2479, 3099)
    assert abs(legacy.size[0] / legacy.size[1] - 4 / 5) < 0.001        # still 4:5
    for spec in (letter, a4, legacy):
        assert spec.dpi == 300
        assert abs(spec.size[0] / (spec.width_pt / 72) - 300) < 0.1    # really 300 px per inch


def test_no_page_size_means_the_legacy_page_so_existing_callers_see_no_change():
    assert br.page_spec() == br.page_spec("legacy") == br.page_spec(None)
    assert br.page_spec(" Letter ").name == "letter"


def test_unknown_page_size_is_an_error_that_names_the_sizes():
    with pytest.raises(ValueError) as exc:
        br.page_spec("tabloid")
    assert "a4" in str(exc.value) and "letter" in str(exc.value)


# --------------------------------------------------------------------------- #
# Colour — B8
# --------------------------------------------------------------------------- #

def test_relative_luminance_is_not_linear_in_srgb():
    # Mid grey is ~0.22, not 0.5: the mistake that makes "half as bright" pass for readable.
    assert abs(br.relative_luminance((128, 128, 128)) - 0.2158) < 0.001
    assert br.relative_luminance((0, 0, 0)) == 0
    assert abs(br.relative_luminance((255, 255, 255)) - 1.0) < 1e-9


def test_contrast_ratio_matches_the_known_reference_values():
    assert round(br.contrast_ratio((255, 255, 255), (0, 0, 0)), 1) == 21.0
    # #767676 on white is the textbook 4.54:1 boundary colour.
    assert round(br.contrast_ratio((0x76, 0x76, 0x76), (255, 255, 255)), 2) == 4.54
    # The three brand accents that used to carry text on white — all fail 4.5.
    for accent in ("#85AEFD", "#19B1E3", "#FF9132"):
        assert br.contrast_ratio(br.hex_to_rgb(accent), (255, 255, 255)) < 3.0


@pytest.mark.parametrize("fg", ["#85AEFD", "#19B1E3", "#FF9132", "#1746A2", "#0F0F0F"])
@pytest.mark.parametrize("bg", [(255, 255, 255), (222, 231, 246), (23, 70, 162), (30, 30, 30)])
def test_ensure_contrast_always_returns_a_readable_colour(fg, bg):
    out = br.ensure_contrast(br.hex_to_rgb(fg), [bg])
    assert br.contrast_ratio(out, bg) >= br.MIN_CONTRAST


def test_ensure_contrast_leaves_a_colour_that_already_reads_alone():
    deep = br.hex_to_rgb("#1746A2")
    assert br.ensure_contrast(deep, [(255, 255, 255)]) == deep


def test_readable_on_picks_the_text_colour_by_contrast_not_by_habit():
    ink = (15, 15, 15)
    orange = br.hex_to_rgb("#FF8A3D")
    fill, text = br.readable_on(orange, alternate=ink)
    assert fill == orange and text == ink                 # white on orange is 2.3:1
    deep = br.hex_to_rgb("#1746A2")
    assert br.readable_on(deep, alternate=ink) == (deep, (255, 255, 255))
    # A fill in the narrow band where neither white nor ink reaches 4.5 is darkened.
    awkward = (118, 118, 118)
    fill, text = br.readable_on(awkward, alternate=(60, 60, 60))
    assert br.contrast_ratio(text, fill) >= br.MIN_CONTRAST


def test_gradient_color_at_interpolates_between_stops():
    stops = ((0.0, (0, 0, 0)), (0.5, (100, 100, 100)), (1.0, (200, 0, 0)))
    assert br.gradient_color_at(stops, 0) == (0, 0, 0)
    assert br.gradient_color_at(stops, 0.25) == (50, 50, 50)
    assert br.gradient_color_at(stops, 1) == (200, 0, 0)


# --------------------------------------------------------------------------- #
# Text wrapping — B5 / B6
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("path", [_CAUSTEN / "Causten-Regular.otf", _CAUSTEN / "Causten-Bold.otf",
                                  _BEVIETNAM / "BeVietnam-Regular.ttf",
                                  _BEVIETNAM / "BeVietnam-Bold.ttf"])
def test_wrap_never_produces_a_line_wider_than_the_measure(path):
    font = _font(28, path)
    text = ("Read the handbook at https://handbook.remote-team-operations.example/policies/"
            "timekeeping-and-attendance/2027-edition.pdf before day one, then e-mail "
            "partnerships.newclients@virtualprofessionals-staffing.example "
            "Supercalifragilisticexpialidocious-Administration")
    for max_w in (140, 260, 520):
        lines = br.wrap_text(font, text, max_w)
        assert lines and all(font.getlength(ln) <= max_w for ln in lines)
        # Breaking a long token loses no character.
        assert "".join(lines).replace(" ", "") == text.replace(" ", "")


def test_a_long_url_breaks_after_a_separator_when_it_can():
    font = _font(28)
    lines = br.wrap_text(font, "https://www.example.com/get-started/free-consultation?source=brochure", 330)
    assert len(lines) > 1
    assert all(ln[-1] in "/-_.@?&=:" for ln in lines[:-1])


def test_wrap_spans_map_every_line_back_to_the_text():
    font = _font(30)
    norm, spans = br.wrap_spans(font, "  Staffing   Built Around\nYour Caseload ", 200)
    assert norm == "Staffing Built Around Your Caseload"
    assert [norm[a:b] for a, b in spans] == br.wrap_text(font, norm, 200)
    assert spans[0][0] == 0 and spans[-1][1] == len(norm)


def test_cap_height_is_measured_from_the_typeface():
    for path in (_CAUSTEN / "Causten-Bold.otf", _BEVIETNAM / "BeVietnam-Bold.ttf"):
        cap = br.cap_height(_font(100, path))
        assert 60 <= cap <= 80      # ~0.7 em in both families, whatever their line metrics


# --------------------------------------------------------------------------- #
# Painting
# --------------------------------------------------------------------------- #

def test_gradient_image_runs_top_to_bottom():
    img = br.gradient_image((40, 100), ((0.0, (255, 255, 255)), (1.0, (0, 0, 200))))
    assert img.size == (40, 100)
    assert img.getpixel((20, 0)) == (255, 255, 255)
    assert img.getpixel((20, 99)) == (0, 0, 200)


def test_draw_panel_fills_inside_rounds_the_corners_and_can_cast_a_shadow():
    c = _canvas()
    br.draw_panel(c, (60, 60, 340, 240), fill=(10, 80, 200), radius=40, shadow=(12, 6, 0.3))
    assert c.getpixel((200, 150)) == (10, 80, 200)       # inside
    assert c.getpixel((62, 62)) != (10, 80, 200)         # the corner is cut away
    below = c.getpixel((200, 250))
    assert below != (255, 255, 255) and below != (10, 80, 200)   # shadow, not fill
    assert c.getpixel((5, 5)) == (255, 255, 255)         # far away: untouched


def test_draw_panel_gradient_fill_runs_left_to_right():
    c = _canvas()
    br.draw_panel(c, (50, 50, 350, 150), fill=(255, 138, 61), fill_to=(242, 106, 26), radius=0)
    left, right = c.getpixel((55, 100)), c.getpixel((345, 100))
    assert left != right and left[1] > right[1]


def test_paste_photo_fills_its_box_and_fades_the_chosen_edge():
    c = _canvas(200, 300)
    photo = Image.new("RGB", (800, 100), (200, 30, 30))      # very wide: must be cover-cropped
    br.paste_photo(c, (0, 100, 200, 300), photo, fade_edge="top", fade_px=80)
    assert c.getpixel((100, 100)) == (255, 255, 255)         # fully dissolved at the edge
    assert c.getpixel((100, 299)) == (200, 30, 30)           # full photo away from it
    mid = c.getpixel((100, 140))
    assert (200, 30, 30) != mid != (255, 255, 255)           # in between: a blend
    assert c.getpixel((100, 50)) == (255, 255, 255)          # nothing outside the box


def test_decode_image_returns_none_for_bytes_that_are_not_an_image():
    assert br.decode_image(b"not-a-png") is None
    assert br.decode_image(None) is None
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, format="PNG")
    assert br.decode_image(buf.getvalue()).size == (8, 8)


def test_draw_text_line_keeps_runs_on_one_baseline():
    c = _canvas(600, 120)
    font = _font(40, _CAUSTEN / "Causten-Bold.otf")
    br.draw_text_line(c, 20, 80, [("Fully ", (0, 0, 0)), ("Staffed", (23, 70, 162))], font)
    ink = [(x, y) for x in range(600) for y in range(120) if c.getpixel((x, y)) != (255, 255, 255)]
    assert ink
    assert max(y for _x, y in ink) <= 80 + 14                # descenders only, just under the baseline
    assert any(c.getpixel(p) == (23, 70, 162) for p in ink)  # the second run took its own colour


@pytest.mark.parametrize("kind", ["name", "phone", "email", "website", "address"])
def test_every_contact_icon_draws_inside_its_box(kind):
    c = _canvas(100, 100)
    br.draw_icon(c, kind, (30, 30, 70, 70), (10, 10, 10))
    ink = [(x, y) for x in range(100) for y in range(100) if c.getpixel((x, y)) != (255, 255, 255)]
    assert ink
    assert all(30 <= x < 70 and 30 <= y < 70 for x, y in ink)


# --------------------------------------------------------------------------- #
# Logo
# --------------------------------------------------------------------------- #

def _logo_bytes(size=(400, 400), ink=(120, 150, 300, 250), color=(23, 71, 164, 255)):
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    im.paste(color, ink)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_load_logo_trims_the_transparent_margin():
    logo = br.load_logo(_logo_bytes())
    assert logo.size == (180, 100)       # the visible mark, not the 400 px square it was saved on


def test_load_logo_is_none_for_no_logo_garbage_or_a_fully_transparent_file():
    assert br.load_logo(None) is None
    assert br.load_logo(b"garbage") is None
    assert br.load_logo(_logo_bytes(color=(0, 0, 0, 0))) is None


def test_logo_tone_is_the_colour_of_the_visible_pixels():
    assert br.logo_tone(br.load_logo(_logo_bytes())) == (23, 71, 164)
    assert br.logo_tone(br.load_logo(_logo_bytes(color=(255, 255, 255, 255)))) == (255, 255, 255)


def test_fit_size_keeps_proportions_inside_the_box():
    assert br.fit_size((2000, 1000), 190, 46) == (92, 46)
    assert br.fit_size((1000, 100), 190, 46) == (190, 19)


def test_paste_logo_paints_only_inside_its_box():
    c = _canvas(300, 200)
    br.paste_logo(c, br.load_logo(_logo_bytes()), (100, 60, 190, 110))
    assert c.getpixel((145, 85)) == (23, 71, 164)
    assert c.getpixel((50, 85)) == (255, 255, 255) and c.getpixel((145, 150)) == (255, 255, 255)


def test_to_jpeg_can_cap_the_width_for_previews():
    img = Image.new("RGB", (2550, 3300), (240, 244, 252))
    full = Image.open(io.BytesIO(br.to_jpeg(img)))
    small = Image.open(io.BytesIO(br.to_jpeg(img, max_w=1240)))
    assert full.format == "JPEG" and full.size == (2550, 3300)
    assert small.size == (1240, 1605)


# --------------------------------------------------------------------------- #
# An image set as a card; the tick
# --------------------------------------------------------------------------- #

def test_cover_crop_keeps_the_part_of_the_image_the_focus_names():
    tall = Image.new("RGB", (10, 30), (0, 0, 0))
    tall.paste((255, 0, 0), (0, 0, 10, 10))            # red top third
    tall.paste((0, 0, 255), (0, 20, 10, 30))           # blue bottom third
    assert br.cover_crop(tall, (10, 10), (0.5, 0.0)).getpixel((5, 5)) == (255, 0, 0)
    assert br.cover_crop(tall, (10, 10), (0.5, 1.0)).getpixel((5, 5)) == (0, 0, 255)
    assert br.cover_crop(tall, (10, 10)).getpixel((5, 5)) == (0, 0, 0)          # centre by default
    assert br.cover_crop(tall, (20, 20), (9.0, -3.0)).size == (20, 20)          # a wild focus is clamped


def test_a_photo_or_its_fallback_ramp_can_have_rounded_corners():
    photo = Image.new("RGB", (40, 40), (200, 30, 30))
    canvas = Image.new("RGB", (100, 100), (255, 255, 255))
    br.paste_photo(canvas, (10, 10, 90, 90), photo, radius=20)
    assert canvas.getpixel((50, 50)) == (200, 30, 30) and canvas.getpixel((11, 11)) == (255, 255, 255)
    assert canvas.getpixel((5, 50)) == (255, 255, 255)                           # nothing outside the box
    ramp = Image.new("RGB", (100, 100), (255, 255, 255))
    br.fill_gradient(ramp, (10, 10, 90, 90), ((0.0, (0, 0, 200)), (1.0, (0, 0, 200))), radius=20)
    assert ramp.getpixel((50, 50)) == (0, 0, 200) and ramp.getpixel((11, 11)) == (255, 255, 255)
    square = Image.new("RGB", (100, 100), (255, 255, 255))
    br.fill_gradient(square, (10, 10, 90, 90), ((0.0, (0, 0, 200)), (1.0, (0, 0, 200))))
    assert square.getpixel((11, 11)) == (0, 0, 200)                              # square unless asked


def test_the_tick_icon_draws_inside_its_box():
    canvas = Image.new("RGB", (60, 60), (255, 255, 255))
    br.draw_icon(canvas, "check", (10, 10, 50, 50), (0, 90, 40))
    inked = [(x, y) for x in range(60) for y in range(60) if canvas.getpixel((x, y)) != (255, 255, 255)]
    assert inked and all(10 <= x < 50 and 10 <= y < 50 for x, y in inked)


# --------------------------------------------------------------------------- #
# The spec file: complete, and consistent with itself
# --------------------------------------------------------------------------- #

def test_the_modules_constants_are_read_from_the_spec_file():
    import json
    import pathlib

    on_disk = json.loads(pathlib.Path(br.__file__).with_name("render_spec.json").read_text(encoding="utf-8"))
    assert br.SPEC == on_disk == br.load_spec()
    assert br.PRINT_DPI == on_disk["output"]["print_dpi"]
    assert br.MIN_CONTRAST == on_disk["thresholds"]["min_contrast"]
    assert br.PAGE_SIZES == {k: tuple(v) for k, v in br.spec_table(on_disk["page_sizes"]).items()}
    assert br.DEFAULT_PAGE_SIZE == on_disk["default_page_size"]
    assert br.spec_table({"_about": "x", "a": 1}) == {"a": 1}


def test_the_render_spec_is_consistent_with_itself():
    spec = br.SPEC
    sources = br.spec_table(spec["image_sources"])
    for name, source in sources.items():
        stages = source["stages"]
        assert stages == list(range(1, len(stages) + 1)), f"{name}: stages run 1, 2, … in order"
    slots = [s for s in br.spec_table(spec["photo_slots"]).values() if s]
    assert len({s["id"] for s in slots}) == len(slots)
    for slot in slots:
        assert slot["source"] in sources, slot["id"]
        assert all(0.0 <= v <= 1.0 for v in slot["focus"]), slot["id"]
    declared = br.spec_table(spec["photo_slots"])
    for kind, doc in br.spec_table(spec["documents"]).items():
        assert doc["default_page_size"] in br.PAGE_SIZES and doc["max_pages"] >= 1, kind
        assert doc["image_calls"] >= 1, kind      # (that it covers its own slots is checked on a real build)
    assert spec["default_page_size"] in br.PAGE_SIZES and all(w > 0 and h > 0 for w, h in br.PAGE_SIZES.values())
    assert br.MIN_CONTRAST >= 4.5                                  # never below WCAG AA for body text
    for kind, row in br.spec_table(spec["type_scale"]).items():
        assert row["role"] in ("heading", "strong", "body"), kind
        assert 0 < row["min_pt"] <= row["normal_pt"] <= row["max_pt"], kind
        assert 1.0 <= row["line_height"] <= 1.6, kind
    fit = spec["fit"]
    assert fit["scales"] == sorted(fit["scales"], reverse=True) and 1.0 in fit["scales"]
    assert fit["rooms"][0] == 1.0 == fit["talls"][0]
    assert 0 < fit["light_fill"] < 1 and 0 < fit["tall_fill"] <= 1
    flyer = declared["flyer"]
    assert 0 < flyer["min_share"] <= flyer["preferred_share"] <= flyer["max_share"] <= flyer["max_share_alone"] < 1
    for variant, order in spec["flyer"]["variants"].items():
        assert order.count("photo") == 1 and set(order) <= {"photo", "details", "bullets", "price"}, variant


# --------------------------------------------------------------------------- #
# The spec is validated when it is loaded
# --------------------------------------------------------------------------- #

import copy  # noqa: E402


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s.pop("documents"), "documents is missing"),
    (lambda s: s.pop("neutral_palette"), "neutral_palette is missing"),
    (lambda s: s["output"].update(print_dpi="300"), "output.print_dpi must be a whole number"),
    (lambda s: s["output"].update(pdf_jpeg_quality=140), "output.pdf_jpeg_quality must be a whole number between 1 and 100"),
    (lambda s: s["page_sizes"].update(letter=[612]), "page_sizes.letter must be [width, height]"),
    (lambda s: s.update(default_page_size="tabloid"), "default_page_size names a page that page_sizes does not have"),
    (lambda s: s["documents"]["flyer"].update(default_page_size="b5"), "documents.flyer.default_page_size names a page"),
    (lambda s: s["documents"]["brochure"].pop("image_calls"), "documents.brochure.image_calls is missing"),
    (lambda s: s["image_sources"]["photo"].update(stages=[2]), "image_sources.photo.stages must run 1, 2, ..."),
    (lambda s: s["image_sources"]["photo"].update(stages=[1, 3]), "image_sources.photo.stages must run 1, 2, ..."),
    (lambda s: s["photo_slots"]["cover"].update(max_zoom=0.5), "photo_slots.cover.max_zoom must be a number"),
    (lambda s: s.pop("logo"), "logo is missing"),
    (lambda s: s["logo"].update(wordmark_min_aspect="wide"), "logo.wordmark_min_aspect must be a number"),
    (lambda s: s["thresholds"].pop("subject_difference"), "thresholds.subject_difference is missing"),
    (lambda s: s["photo_slots"]["cover"].update(source="painting"), "photo_slots.cover.source names an image source"),
    (lambda s: s["photo_slots"]["flyer"].update(id="cover"), "photo_slots.flyer.id repeats the id of photo_slots.cover"),
    (lambda s: s["photo_slots"]["cover"].update(focus=[0.5, 1.4]), "photo_slots.cover.focus must be [x, y]"),
    (lambda s: s["photo_slots"]["cta_contact"].update(height_share=1.5), "photo_slots.cta_contact.height_share must be a number"),
    (lambda s: s["flyer"]["variants"].update(event=["photo", "photo"]), "flyer.variants.event names a block twice"),
    (lambda s: s["fit"].update(scales=[0.9, 1.0, 1.1]), "fit.scales must be distinct, largest first"),
    (lambda s: s["fit"].update(scales=[1.2, 1.1]), "fit.scales must be distinct, largest first, and include 1.0"),
    (lambda s: s["fit"].update(rooms=[1.2, 1.4]), "fit.rooms must start at 1.0 and rise"),
    (lambda s: s["fit"].pop("steps_side_by_side_max"), "fit.steps_side_by_side_max is missing"),
    (lambda s: s["fit"]["compact"]["card_columns"].update(card_footer=1), "fit.compact.card_columns.card_footer names a kind"),
    (lambda s: s["thresholds"].update(min_contrast=0.5), "thresholds.min_contrast must be a number between 1.0 and 21.0"),
    (lambda s: s["style"].update(shadow_color="navy"), "style.shadow_color is not a colour"),
    (lambda s: s["neutral_palette"].update(gradient=["#FFFFFF"]), "neutral_palette.gradient must be at least two colours"),
    (lambda s: s["type_scale"]["heading"].update(min_pt=99), "type_scale.heading needs min_pt <= normal_pt <= max_pt"),
    (lambda s: s["type_scale"]["quote"].update(role="italic"), "type_scale.quote.role must be one of heading, strong, body"),
    (lambda s: s["type_scale"]["badge"].pop("line_height"), "type_scale.badge.line_height is missing"),
])
def test_a_bad_spec_is_a_clear_error_at_load_not_a_keyerror_at_render(mutate, needle):
    assert br.validate_spec(copy.deepcopy(br.SPEC)) == br.SPEC            # the shipped spec is valid
    broken = copy.deepcopy(br.SPEC)
    mutate(broken)
    with pytest.raises(br.SpecError) as exc:
        br.validate_spec(broken)
    message = str(exc.value)
    assert needle in message and message.startswith("render_spec.json: ")
    message.encode("ascii")                                 # readable in any console it is printed to


def test_the_spec_file_is_validated_as_it_is_loaded(monkeypatch, tmp_path):
    bad = tmp_path / "render_spec.json"
    bad.write_text("{ not json", encoding="utf-8")
    monkeypatch.setattr(br, "__file__", str(tmp_path / "brochure_render.py"))
    with pytest.raises(br.SpecError, match="cannot be read as JSON"):
        br.load_spec()
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(br.SpecError, match="render_spec.json: output is missing"):
        br.load_spec()
    with pytest.raises(br.SpecError, match="must hold one object"):
        br.validate_spec(["not", "a", "spec"])


def test_a_value_that_is_not_a_colour_becomes_the_neutral_ink_never_a_brand_colour():
    neutral = br.parse_hex(br.SPEC["neutral_palette"]["text"])
    assert br.NEUTRAL_INK == neutral
    assert br.hex_to_rgb("not a colour") == neutral == br.hex_to_rgb(None) == br.hex_to_rgb("#12")
    assert br.hex_to_rgb("not a colour", (1, 2, 3)) == (1, 2, 3)
    assert br.hex_to_rgb("#1a2b3c") == (26, 43, 60) == br.hex_to_rgb((26, 43, 60))
    assert br.parse_hex("#abc") == (170, 187, 204) and br.parse_hex("navy") is None
    assert br.readable_on((250, 250, 250), prefer=(255, 255, 255)) == ((250, 250, 250), neutral)
    assert br.SHADOW_COLOR == br.parse_hex(br.SPEC["style"]["shadow_color"])


# --------------------------------------------------------------------------- #
# Showcase 2026-12-01 — where the picture is in a pipeline image; a logo's white box
# --------------------------------------------------------------------------- #

def _pair(size=(320, 180), scene=(0, 120, 320, 180), foundation=(240, 130, 20), colour=(20, 60, 30)):
    base = Image.new("RGB", size, foundation)
    top = base.copy()
    if scene:
        top.paste(colour, scene)
    return base, top


def test_subject_extent_finds_the_picture_inside_a_stage_2_image():
    base, top = _pair()
    x0, y0, x1, y1 = br.subject_extent(base, top)
    assert x0 <= 0.02 and x1 >= 0.98 and y1 >= 0.98 and abs(y0 - 120 / 180) < 0.04
    left = _pair(scene=(0, 40, 120, 180))
    x0, y0, x1, y1 = br.subject_extent(*left)
    assert x0 <= 0.02 and abs(x1 - 120 / 320) < 0.04 and abs(y0 - 40 / 180) < 0.04
    assert br.subject_extent(base, base) is None                               # no subject at all
    assert br.subject_extent(*_pair(scene=(0, 0, 320, 180))) is None           # all picture: nothing to crop to
    assert br.subject_extent(*_pair(scene=(100, 100, 104, 104))) is None       # a speck is noise
    assert br.subject_extent(Image.new("RGB", (100, 100)), top) is None        # not the same frame
    assert br.subject_extent(b"junk", top) is None and br.subject_extent(base, None) is None
    faint = _pair(colour=(246, 136, 26))
    assert br.subject_extent(*faint) is None                                   # below the spec's difference


def test_a_slot_is_filled_with_the_subject_and_fades_only_where_it_begins():
    base, top = _pair(size=(640, 360), scene=(0, 240, 640, 360))
    subject = br.subject_extent(base, top)
    page = (250, 250, 250)

    def column(**kw):
        canvas = Image.new("RGB", (200, 200), page)
        br.paste_photo(canvas, (0, 0, 200, 200), top, fade_edge="top", fade_px=40, **kw)
        return [canvas.getpixel((100, y)) for y in range(200)]

    plain = column()                                    # as before: the foundation floods the slot
    assert sum(1 for px in plain if px == (240, 130, 20)) > 60
    kept = column(subject=subject, max_zoom=1.5)
    assert not [px for px in kept if px[0] > 200 and px[2] < 90]    # not one row of foundation, even faint
    assert kept[0] == page and kept[20] == page         # above the subject: the page, untouched
    covered = [i for i, px in enumerate(kept) if px != page]
    scene = [i for i, px in enumerate(kept) if px == (20, 60, 30)]
    assert covered[-1] == scene[-1] == 199 and len(covered) >= 95   # enlarged (1.5x of 67 rows), on the bottom edge
    ramp = [i for i in covered if i not in scene]
    assert ramp and max(ramp) - min(ramp) <= 45 and max(ramp) < scene[0] + 3    # one fade: the subject's first rows
    # No fade edge (an image set as a card): the subject is centred in the crop, no rows dropped.
    canvas = Image.new("RGB", (200, 100), page)
    br.paste_photo(canvas, (0, 0, 200, 100), top, subject=subject, max_zoom=1.0)
    assert canvas.getpixel((100, 99)) == (20, 60, 30) and page not in {canvas.getpixel((100, y)) for y in range(100)}
    crop, placed = br.crop_to_subject(top, (200, 200), (0.4, 0.2, 0.6, 0.6), max_zoom=3.0)
    assert crop.size == (200, 200) and 0 <= placed[0] < placed[2] <= 200       # a small subject: zoom is bounded


def test_a_logo_saved_on_a_white_box_loses_the_box_and_keeps_its_own_white():
    tile = Image.new("RGBA", (300, 160), (253, 252, 250, 255))                 # a near-white tile
    tile.paste((200, 90, 10, 255), (60, 40, 240, 120))                         # the mark
    tile.paste((255, 255, 255, 255), (120, 60, 180, 100))                      # white INSIDE the mark
    keyed = br.key_flat_background(tile)
    assert keyed.getpixel((5, 5))[3] == 0 and keyed.getpixel((295, 155))[3] == 0     # the box is gone
    assert keyed.getpixel((80, 50)) == (200, 90, 10, 255)                      # the mark is untouched
    assert keyed.getpixel((150, 80))[3] == 255                                 # enclosed white stays
    logo = br.load_logo(tile)
    assert logo.size[0] <= 184 and logo.size[1] <= 84                          # and it is trimmed to the mark
    # Left alone: a logo that already has transparency, a coloured tile, a busy (not flat) border.
    clear = Image.new("RGBA", (100, 60), (0, 0, 0, 0))
    clear.paste((10, 20, 200, 255), (20, 10, 80, 50))
    assert br.key_flat_background(clear).tobytes() == clear.tobytes()
    badge = Image.new("RGBA", (100, 60), (20, 60, 160, 255))
    assert br.key_flat_background(badge).split()[3].getextrema() == (255, 255)
    busy = Image.new("RGBA", (100, 60), (255, 255, 255, 255))
    busy.paste((0, 0, 0, 255), (0, 0, 50, 60))
    assert br.key_flat_background(busy).split()[3].getextrema() == (255, 255)
    # On a tinted page the keyed logo no longer paints white around the mark.
    canvas = Image.new("RGB", (400, 200), (252, 235, 211))
    br.paste_logo(canvas, logo, (100, 60, 100 + logo.width, 60 + logo.height))
    assert canvas.getpixel((98, 58)) == (252, 235, 211) and (255, 255, 255) != canvas.getpixel((101, 61))


def test_a_subject_in_front_of_its_backdrop_is_not_faded_itself():
    """A person on the brand backdrop: the backdrop is beside the subject
    anyway, so the fade is laid over the backdrop above the subject and ends
    where the subject begins — the top of a head is never the part that fades."""
    base = Image.new("RGB", (640, 360), (240, 130, 20))
    top = base.copy()
    top.paste((20, 60, 30), (240, 150, 400, 360))               # a figure, a quarter of the width
    subject = br.subject_extent(base, top)
    page = (250, 250, 250)
    canvas = Image.new("RGB", (200, 200), page)
    br.paste_photo(canvas, (0, 0, 200, 200), top, fade_edge="top", fade_px=40, subject=subject, max_zoom=1.0)
    column = [canvas.getpixel((100, y)) for y in range(200)]
    first = next(i for i, px in enumerate(column) if px == (20, 60, 30))
    assert column[first - 1] != page and column[first + 1] == (20, 60, 30)     # opaque from its first row
    faded = [i for i, px in enumerate(column[:first]) if px not in (page, (240, 130, 20))]
    assert faded and faded[-1] == first - 1 or column[first - 1] == (240, 130, 20)   # the fade is over the backdrop
    assert column[0] == page                                                     # and nothing is painted before it
