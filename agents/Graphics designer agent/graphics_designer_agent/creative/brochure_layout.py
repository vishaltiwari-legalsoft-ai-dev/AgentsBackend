# creative/brochure_layout.py
"""Brochure and flyer layout engine — validate a plan, fit its copy onto pages,
and describe every page as a list of positioned draw operations.

Three steps, all pure (no I/O, no image provider, no brand registry):

1. :func:`compose_brochure` / :func:`compose_flyer` — check the plan's shape
   and types and return the pages in render order (a brochure's cover first; a
   flyer is one page). A wrong shape is a :class:`BrochurePlanError` that says
   what to change and where (``page_index``, ``slot_key``). Nothing is guessed:
   a page uses its explicit ``template``, or the one template that can show the
   fields it carries.
2. :func:`layout_brochure` — measure the real wrapped text in the brand's real
   fonts and place it. Cards are sized to their content; a page that is too
   full shrinks its type (never below each role's minimum size), then continues
   on another page; copy that still cannot fit is a :class:`BrochureFitError`
   naming the page and the text. Nothing is clipped, spilled or dropped, and
   all of this happens before any image is requested.
3. :func:`render_layout` — paint one laid-out page. An image, where the
   template has a slot for one, is an INPUT (bytes); this module never fetches
   one and does not know where it comes from. A slot only says what it is for
   (:data:`PHOTO_SLOT_SOURCES`) and under which id it is kept.

The renderer never writes copy. A field the plan leaves empty is left off the
page; there are no default headings, sentences, names or contact details here.

Every colour that carries text is chosen by computed contrast (>= 4.5 against
what is under it). Text never sits directly on an image: the cover, the closing
page and the flyer give the image its own slot and set type on a solid surface
beside it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

from PIL import Image

from . import brochure_render as br

RGB = br.RGB
Box = br.Box
WHITE = br.WHITE

#: Hard ceiling on rendered pages (cover + content + continuation pages).
MAX_PAGES: int = int(br.SPEC["documents"]["brochure"]["max_pages"])

#: The page templates a plan may name (the cover comes from ``plan["cover"]``).
TEMPLATES: tuple[str, ...] = ("card_grid", "steps", "testimonial", "cta_contact", "feature")

#: Per template, its image slot as the spec states it — or ``None``: the
#: template has NO photo slot and no image is ever requested for such a page.
#: (``render_spec.json`` → ``photo_slots``; the three tables below are views of it.)
_SLOT_SPEC: dict[str, Optional[dict]] = br.spec_table(br.SPEC["photo_slots"])

#: Which templates show an image, and in what kind of slot. This is the one
#: place a builder looks to know how many images a document needs (see
#: :func:`photo_pages`).
PHOTO_SLOTS: dict[str, Optional[str]] = {t: (s["kind"] if s else None) for t, s in _SLOT_SPEC.items()}

#: The id a template's photo slot is stored and passed back under. Every page
#: of one document that shares an id shows the same image.
PHOTO_SLOT_IDS: dict[str, str] = {t: s["id"] for t, s in _SLOT_SPEC.items() if s}

#: What each slot shows — a key of the spec's ``image_sources`` (a scene with a
#: subject, the brand's own foundation, …). The layout only states which one a
#: slot is for; where the image comes from is the builder's business.
PHOTO_SLOT_SOURCES: dict[str, str] = {s["id"]: s["source"] for s in _SLOT_SPEC.values() if s}

CONTACT_KEYS: tuple[str, ...] = ("name", "phone", "email", "website", "address")

_PAGE_FIELDS: dict[str, frozenset[str]] = {
    "card_grid": frozenset({"heading", "highlight", "body", "cards"}),
    "steps": frozenset({"heading", "highlight", "body", "steps"}),
    "testimonial": frozenset({"heading", "highlight", "quote", "author", "role"}),
    "cta_contact": frozenset({"heading", "highlight", "body", "contact"}),
    "feature": frozenset({"heading", "highlight", "body", "bullets"}),
}
_COVER_FIELDS = frozenset({"title", "highlight", "subtitle", "bg"})
_CARD_FIELDS = frozenset({"title", "bullets", "initials", "desc"})
_STEP_FIELDS = frozenset({"title", "desc"})
#: Page keys that are not copy: the template name and the photo prompt.
_META_KEYS = frozenset({"template", "bg", "index", "id", "notes"})

#: Type scale. kind → (font role, normal pt, minimum pt, maximum pt, line height
#: as a multiple of the font size). Sizes are physical points on the printed
#: page; the minimum is the floor the fit pass never goes below.
TYPE: dict[str, tuple[str, float, float, float, float]] = {
    kind: (row["role"], float(row["normal_pt"]), float(row["min_pt"]), float(row["max_pt"]),
           float(row["line_height"]))
    for kind, row in br.spec_table(br.SPEC["type_scale"]).items()}

_FIT: dict = br.SPEC["fit"]
_CUT: dict = br.SPEC["thresholds"]
_LOGO: dict = br.SPEC["logo"]

#: How dark a card's drop shadow gets at its darkest (share of the shadow colour).
_SHADOW_OPACITY: float = float(br.SPEC["style"]["shadow_opacity"])

#: Fit scales tried, largest first. 1.0 is the normal size; above it a sparse
#: page is set a little larger, below it a full page is set smaller.
_SCALES: tuple[float, ...] = tuple(float(s) for s in _FIT["scales"])
#: The cover's display type is already large at its normal size.
_COVER_SCALES: tuple[float, ...] = tuple(s for s in _SCALES if s <= _FIT["cover_max_scale"])
#: A lone quotation may be set well above its normal size (a pull quote).
_PULL_QUOTE_SCALES: tuple[float, ...] = tuple(float(s) for s in _FIT["pull_quote_scales"]) + _SCALES


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class BrochurePlanError(ValueError):
    """The plan (brochure or flyer) cannot be rendered as written. The message
    is safe to show the user and says what to change. A ``ValueError``, so the
    HTTP layer already answers 400 with it.

    ``page_index`` is the plan index of the page at fault (0 = the cover, or
    the flyer; 1..n = the plan's ``pages`` in order) or ``None`` when the fault
    is not on one page; ``slot_key`` is the plan path of the field at fault
    (``"pages[1].cards[0].bullets"``, ``"cover.title"``, ``"details[2].value"``)
    or ``""``; ``chars_over`` is 0 except on a :class:`BrochureFitError`."""

    def __init__(self, message: str, *, page_index: Optional[int] = None,
                 slot_key: str = "", chars_over: int = 0) -> None:
        super().__init__(message)
        self.page_index = page_index
        self.slot_key = slot_key
        self.chars_over = chars_over


class BrochureFitError(BrochurePlanError):
    """Some copy cannot fit its page even at the minimum type size.
    ``slot_key`` names that copy and ``chars_over`` is roughly how many
    characters too long it is."""

    def __init__(self, message: str, *, page: dict, slot: str, chars_over: int,
                 blocks: Sequence["TextBlock"] = ()) -> None:
        super().__init__(message, page_index=int(page.get("_index", 0)), slot_key=slot,
                         chars_over=chars_over)
        self.page_label: str = page.get("_label", "")
        self.plan_slot: str = page.get("_slot", "")
        self.plan_index: int = page.get("_index", 0)
        self.template: str = page.get("template", "")
        self.slot = slot
        self.blocks = list(blocks)


_PAGE_PATH = re.compile(r"^(?:pages|sections)\[(\d+)\]")


def _shape_error(message: str, where: str = "", *, flyer: bool = False) -> BrochurePlanError:
    """A wrong-shape error that also carries where it is: the plan path as
    ``slot_key`` and the page it belongs to as ``page_index``."""
    path = where.split(" ", 1)[0]
    index: Optional[int] = None
    if flyer:
        index = 0
    elif path.startswith("cover"):
        index = 0
    else:
        hit = _PAGE_PATH.match(path)
        if hit:
            index = int(hit.group(1)) + 1
    return BrochurePlanError(message, page_index=index, slot_key=path)


# --------------------------------------------------------------------------- #
# Step 1 — plan validation and composition
# --------------------------------------------------------------------------- #

def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a single piece of text"
    if isinstance(value, (list, tuple)):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, (str, list, tuple, dict)) and len(value) == 0) \
        or (isinstance(value, str) and not value.strip())


def _text(value: Any, where: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise _shape_error(f"{where} must be text, but the plan has {_kind(value)} there.", where)


def _text_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raise _shape_error(
            f"{where} must be a list of separate text items, but the plan has a single piece "
            f"of text there. Put each item in the list on its own.", where)
    if not isinstance(value, (list, tuple)):
        raise _shape_error(f"{where} must be a list of text items, but the plan has "
                           f"{_kind(value)} there.", where)
    return [_text(item, f"{where}[{i}]") for i, item in enumerate(value)]


def _object_list(value: Any, where: str) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise _shape_error(f"{where} must be a list, but the plan has {_kind(value)} there.", where)
    for i, item in enumerate(value):
        if not isinstance(item, dict):
            raise _shape_error(f"{where}[{i}] must be an object with named fields, but the "
                               f"plan has {_kind(item)} there.", f"{where}[{i}]")
    return list(value)


def _reject_unknown(obj: dict, allowed: frozenset[str], where: str, *, what: str = "page") -> None:
    """A field this renderer cannot show is an error, never a silent drop."""
    for key, value in obj.items():
        if key in allowed or (isinstance(key, str) and key.startswith("_")) or _is_empty(value):
            continue
        path = where.split(" ", 1)[0]
        raise _shape_error(
            f"{where} has a field {key!r} that this {what} cannot show. Fields it can show: "
            f"{', '.join(sorted(allowed - _META_KEYS))}.", f"{path}.{key}" if path else str(key))


def _contact(value: Any, where: str) -> dict:
    """A contact object → its non-empty known fields, in :data:`CONTACT_KEYS` order."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise _shape_error(
            f"{where} must be an object with any of {', '.join(CONTACT_KEYS)}, but "
            f"the plan has {_kind(value)} there.", where)
    _reject_unknown(value, frozenset(CONTACT_KEYS), where)
    return {k: _text(value.get(k), f"{where}.{k}") for k in CONTACT_KEYS
            if not _is_empty(value.get(k))}


def _default_template(page: dict) -> str:
    """The template for a page that names none: the one that can show the
    fields the page carries (never a guess from its wording)."""
    if not _is_empty(page.get("steps")):
        return "steps"
    if not _is_empty(page.get("cards")):
        return "card_grid"
    if not _is_empty(page.get("quote")) or not _is_empty(page.get("author")):
        return "testimonial"
    if not _is_empty(page.get("contact")):
        return "cta_contact"
    return "feature"


def _compose_page(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise _shape_error(f"{where} must be an object with named fields, but the plan has "
                           f"{_kind(raw)} there.", where)
    template = raw.get("template")
    if _is_empty(template):
        template = _default_template(raw)
    elif template not in TEMPLATES:
        raise _shape_error(
            f"{where} asks for a template {template!r} that does not exist. "
            f"Use one of: {', '.join(TEMPLATES)}.", f"{where}.template")
    fields = _PAGE_FIELDS[template]
    _reject_unknown(raw, fields | _META_KEYS, f"{where} ({template})")
    page: dict[str, Any] = {"template": template, "bg": _text(raw.get("bg"), f"{where}.bg")}
    for key in ("heading", "highlight", "body", "quote", "author", "role"):
        if key in fields:
            page[key] = _text(raw.get(key), f"{where}.{key}")
    if "bullets" in fields:
        page["bullets"] = _text_list(raw.get("bullets"), f"{where}.bullets")
    if "cards" in fields:
        cards = []
        for i, card in enumerate(_object_list(raw.get("cards"), f"{where}.cards")):
            cw = f"{where}.cards[{i}]"
            _reject_unknown(card, _CARD_FIELDS, cw)
            cards.append({"title": _text(card.get("title"), f"{cw}.title"),
                          "initials": _text(card.get("initials"), f"{cw}.initials"),
                          "desc": _text(card.get("desc"), f"{cw}.desc"),
                          "bullets": _text_list(card.get("bullets"), f"{cw}.bullets")})
        page["cards"] = cards
    if "steps" in fields:
        steps = []
        for i, step in enumerate(_object_list(raw.get("steps"), f"{where}.steps")):
            sw = f"{where}.steps[{i}]"
            _reject_unknown(step, _STEP_FIELDS, sw)
            steps.append({"title": _text(step.get("title"), f"{sw}.title"),
                          "desc": _text(step.get("desc"), f"{sw}.desc")})
        page["steps"] = steps
    if "contact" in fields:
        page["contact"] = _contact(raw.get("contact"), f"{where}.contact")
    return page


def compose_brochure(plan: Any) -> list[dict]:
    """Validate a brochure plan and return its pages in render order (cover
    first). Accepts the ``pages`` shape, or the legacy ``sections`` shape.

    Raises :class:`BrochurePlanError` for a wrong shape or type — a list where
    text belongs, a single string where a list belongs, an unknown template, a
    field the page cannot show, or more pages than :data:`MAX_PAGES`."""
    if not isinstance(plan, dict):
        raise BrochurePlanError(f"The brochure plan must be an object, not {_kind(plan)}.")
    cover = plan.get("cover")
    if cover is None:
        cover = {}
    if not isinstance(cover, dict):
        raise _shape_error(f"cover must be an object with a title, but the plan has "
                           f"{_kind(cover)} there.", "cover")
    _reject_unknown(cover, _COVER_FIELDS, "cover")
    pages: list[dict] = [{
        "template": "cover",
        "heading": _text(cover.get("title"), "cover.title"),
        "highlight": _text(cover.get("highlight"), "cover.highlight"),
        "subtitle": _text(cover.get("subtitle"), "cover.subtitle"),
        "bg": _text(cover.get("bg"), "cover.bg"),
        "_slot": "cover", "_label": "The cover", "_index": 0,
    }]

    key = "pages"
    raw_pages = plan.get("pages")
    if raw_pages is None and plan.get("sections") is not None:
        key, raw_pages = "sections", plan.get("sections")
    if raw_pages is None:
        raw_pages = []
    if not isinstance(raw_pages, (list, tuple)):
        raise BrochurePlanError(f"{key} must be a list of pages, but the plan has "
                                f"{_kind(raw_pages)} there.", slot_key=key)
    if len(raw_pages) + 1 > MAX_PAGES:
        raise BrochurePlanError(
            f"This brochure has {len(raw_pages) + 1} pages; the most it can have is {MAX_PAGES}. "
            f"Remove a page.", slot_key=key)
    for i, raw in enumerate(raw_pages):
        page = _compose_page(raw, f"{key}[{i}]")
        page.update({"_slot": f"{key}[{i}]", "_label": f"Page {i + 2}", "_index": i + 1})
        pages.append(page)

    if key == "sections":
        # Legacy plans carried one free-text contact line at plan level.
        legacy = plan.get("contact")
        line = _text(legacy.get("line"), "contact.line") if isinstance(legacy, dict) else ""
        if line:
            n = len(pages)
            pages.append({"template": "cta_contact", "bg": "", "heading": "", "highlight": "",
                          "body": line, "contact": {},
                          "_slot": "contact.line", "_label": f"Page {n + 1}", "_index": n})
    return pages


#: The flyer variants a plan may name, and what each one leads with.
FLYER_VARIANTS: tuple[str, ...] = tuple(br.SPEC["flyer"]["variants"])
_DETAIL_FIELDS = frozenset({"label", "value"})
_CTA_FIELDS = frozenset({"label", "url"})


def compose_flyer(plan: Any) -> list[dict]:
    """Validate a flyer plan and return its one page.

    The plan is flat: ``variant`` (event | service | promo), ``headline``,
    ``highlight``, ``subhead``, ``details`` (``[{label, value}]``), ``bullets``,
    ``price_line``, ``cta`` (``{label, url}``), ``contact`` and ``bg``. Its
    bookkeeping keys (``type``, ``source``, ``needs``, …) are not this
    renderer's and are left alone.

    Raises :class:`BrochurePlanError` (``page_index`` 0) for a wrong shape or
    type, or a variant that does not exist. A missing variant is never guessed
    from the wording."""
    if not isinstance(plan, dict):
        raise BrochurePlanError(f"The flyer plan must be an object, not {_kind(plan)}.",
                                page_index=0)
    try:
        variant = plan.get("variant")
        if variant not in FLYER_VARIANTS:
            raise _shape_error(
                f"variant must be one of {', '.join(FLYER_VARIANTS)}, but the plan has "
                f"{variant!r} there." if not _is_empty(variant) else
                f"The flyer plan names no variant. Use one of: {', '.join(FLYER_VARIANTS)}.",
                "variant")
        details = []
        for i, item in enumerate(_object_list(plan.get("details"), "details")):
            dw = f"details[{i}]"
            _reject_unknown(item, _DETAIL_FIELDS, dw, what="detail")
            row = {"label": _text(item.get("label"), f"{dw}.label"),
                   "value": _text(item.get("value"), f"{dw}.value"), "_i": i}
            if row["label"] or row["value"]:
                details.append(row)
        cta = plan.get("cta")
        if cta is None:
            cta = {}
        if not isinstance(cta, dict):
            raise _shape_error(f"cta must be an object with a label and a url, but the plan has "
                               f"{_kind(cta)} there.", "cta")
        _reject_unknown(cta, _CTA_FIELDS, "cta", what="button")
        page = {
            "template": "flyer", "variant": variant,
            "heading": _text(plan.get("headline"), "headline"),
            "highlight": _text(plan.get("highlight"), "highlight"),
            "subhead": _text(plan.get("subhead"), "subhead"),
            "details": details,
            "bullets": _text_list(plan.get("bullets"), "bullets"),
            "price_line": _text(plan.get("price_line"), "price_line"),
            "cta": {"label": _text(cta.get("label"), "cta.label"),
                    "url": _text(cta.get("url"), "cta.url")},
            "contact": _contact(plan.get("contact"), "contact"),
            "bg": _text(plan.get("bg"), "bg"),
            "_slot": "flyer", "_label": "The flyer", "_index": 0,
        }
    except BrochurePlanError as exc:
        exc.page_index = 0          # a flyer is one page: every fault is on it
        raise
    return [page]


# --------------------------------------------------------------------------- #
# Theme
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Theme:
    """The brand colours a brochure uses, by job."""

    ink: RGB        # body text
    brand: RGB      # the deep brand colour: highlights, badges, the contact panel
    mid: RGB        # mid brand tone (gradient ramps)
    tint: RGB       # light brand tone (page tint, gradient ramps)
    accent: RGB     # bullets and small marks
    cta: RGB        # the brand's call-to-action colour: pills and accent rules
    cta_to: RGB     # ... its gradient end

    @classmethod
    def from_palette(cls, palette: Optional[dict]) -> "Theme":
        """From a palette dict (``document_builder._brand_palette``): ``deep``,
        ``accent``, ``text``, ``gradient`` (hexes, light → deep), ``cta_from``,
        ``cta_to``. Missing entries are derived from the ones present; with
        no deep colour at all the spec's NEUTRAL palette stands in (greys —
        never a colour of some brand)."""
        p = palette or {}
        brand = br.hex_to_rgb(p.get("deep"), br.hex_to_rgb(br.SPEC["neutral_palette"]["gradient"][-1]))
        grad = [br.hex_to_rgb(c) for c in (p.get("gradient") or [])]
        tint = br.hex_to_rgb(p["tint"]) if p.get("tint") else (
            grad[1] if len(grad) >= 3 else br.mix(WHITE, brand, 0.28))
        mid = br.hex_to_rgb(p["mid"]) if p.get("mid") else (
            grad[-2] if len(grad) >= 3 else br.mix(WHITE, brand, 0.55))
        if br.relative_luminance(tint) < _CUT["light_stop_luminance"]:   # a "light" stop that is not light
            tint = br.mix(tint, WHITE, 0.6)
        accent = br.hex_to_rgb(p["accent"]) if p.get("accent") else brand
        cta = br.hex_to_rgb(p["cta_from"]) if p.get("cta_from") else accent
        cta_to = br.hex_to_rgb(p["cta_to"]) if p.get("cta_to") else cta
        return cls(ink=br.hex_to_rgb(p.get("text")), brand=brand, mid=mid,
                   tint=tint, accent=accent, cta=cta, cta_to=cta_to)

    @property
    def page_tint(self) -> RGB:
        """The soft tint a page's background settles to at the bottom: the
        brand's light tone, eased toward white until it is quiet (so a
        saturated kit colour never floods the page)."""
        best = WHITE
        for step in range(1, 13):
            cand = br.mix(WHITE, self.tint, step / 20.0)
            if br.relative_luminance(cand) < _CUT["page_tint_luminance"]:
                break
            best = cand
        return best

    @property
    def rule(self) -> RGB:
        return br.mix(self.page_tint, self.brand, 0.24)

    @property
    def muted(self) -> RGB:
        return br.mix(self.ink, WHITE, 0.30)

    @property
    def card_outline(self) -> RGB:
        return br.mix(WHITE, self.brand, 0.13)


# --------------------------------------------------------------------------- #
# Layout objects
# --------------------------------------------------------------------------- #

@dataclass
class TextLine:
    x: float
    baseline: int
    width: float
    runs: list[tuple[str, RGB]]

    @property
    def text(self) -> str:
        return "".join(t for t, _ in self.runs)


@dataclass
class TextBlock:
    """One piece of plan copy as placed on a page."""

    slot: str            # where it came from in the plan, e.g. "pages[1].cards[0].bullets[1]"
    kind: str            # its role in the type scale ("heading", "card_body", …)
    text: str            # the plan's string, whitespace-normalised
    font: Any
    font_role: str
    size: int            # px, as set
    normal_size: int     # px at the normal (unshrunk) size
    min_size: int        # px floor
    line_h: int
    lines: list[TextLine]
    box: Box             # everything the glyphs touch
    bg: tuple[RGB, ...]  # the colours under it
    contrast: float      # lowest contrast of any run against any of ``bg``
    link: Optional[str] = None

    @property
    def shrunk(self) -> bool:
        return self.size < self.normal_size


@dataclass
class Op:
    """One draw operation. ``kind`` is ``panel`` | ``text`` | ``icon`` | ``logo``.
    ``container`` is the box this must stay inside (a card, a pill, or the
    page's safe area) — what the geometry tests assert."""

    kind: str
    box: Box
    args: dict
    container: Optional[Box] = None


@dataclass
class PhotoSlot:
    """Where a page shows an image, and what kind of image it is for. The image
    itself is an input to :func:`render_layout`; nothing here says where it
    comes from."""

    id: str                        # "cover" | "closing" | "flyer" — the key the image is kept under
    kind: str                      # "hero" (cover) | "band" (closing page) | "card" (flyer)
    box: Box
    source: str                    # "photo" (a scene) | "brand_background" (no subject)
    fallback: tuple[tuple[float, RGB], ...]   # brand ramp painted when there is no image
    fade_edge: str = ""            # the edge that dissolves into the page ("" = none)
    fade_px: int = 0
    radius: int = 0                # rounded corners (a photo set as a card)
    over: bool = False             # painted over the page's shapes (it sits in a frame)
    focus: tuple[float, float] = (0.5, 0.5)   # the point kept in view when cropped to the slot
    placement: Optional[str] = None           # where a subject should sit in the frame
    framing: str = ""                         # how the subject should fill the frame (asked of the image)
    max_zoom: float = 1.0                     # how far the image may be enlarged to fill the slot with its subject

    @property
    def shape(self) -> tuple[int, int]:
        """The slot's size in pixels (what the image is fitted to)."""
        return (self.box[2] - self.box[0], self.box[3] - self.box[1])


@dataclass
class PageLayout:
    template: str
    spec: br.PageSpec
    page: dict                     # the composed plan page this renders (or continues)
    background: tuple[tuple[float, RGB], ...]
    safe: Box
    ops: list[Op] = field(default_factory=list)
    links: list[tuple[Box, str]] = field(default_factory=list)
    photo: Optional[PhotoSlot] = None
    logo_box: Optional[Box] = None
    scale: float = 1.0             # fit scale used (1.0 = normal size)
    fill: float = 0.0              # share of the available height the content takes
    continued: bool = False        # a continuation of the previous page's content
    warnings: list[str] = field(default_factory=list)

    @property
    def texts(self) -> list[TextBlock]:
        return [op.args["block"] for op in self.ops if op.kind == "text"]

    @property
    def title(self) -> str:
        return br.normalise(self.page.get("heading") or "")

    @property
    def plan_index(self) -> int:
        return int(self.page.get("_index", 0))

    @property
    def text_shrunk(self) -> bool:
        return any(tb.shrunk for tb in self.texts)


def photo_pages(layouts: Sequence[PageLayout]) -> list[int]:
    """Indexes of the pages that have a photo slot — i.e. how many images this
    document needs, and for which pages."""
    return [i for i, lay in enumerate(layouts) if lay.photo is not None]


def _shift(box: Box, dx: int, dy: int) -> Box:
    return (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)


@dataclass
class _Group:
    """Ops laid out from a local origin; moved into place as a unit."""

    width: int = 0
    height: int = 0
    ops: list[Op] = field(default_factory=list)
    links: list[tuple[Box, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    split_words: int = 0           # text blocks in which a plain word had to be cut mid-word

    def texts(self) -> list[TextBlock]:
        return [op.args["block"] for op in self.ops if op.kind == "text"]

    def translate(self, dx: int, dy: int) -> None:
        if not dx and not dy:
            return
        for op in self.ops:
            op.box = _shift(op.box, dx, dy)
            if op.container is not None:
                op.container = _shift(op.container, dx, dy)
            if op.kind == "text":
                tb: TextBlock = op.args["block"]
                tb.box = op.box
                for ln in tb.lines:
                    ln.x += dx
                    ln.baseline += dy
        self.links = [(_shift(b, dx, dy), uri) for b, uri in self.links]

    def add(self, other: "_Group", dx: int = 0, dy: int = 0) -> None:
        other.translate(dx, dy)
        self.ops.extend(other.ops)
        self.links.extend(other.links)
        self.warnings.extend(other.warnings)
        self.split_words += other.split_words


@dataclass
class _Row:
    text: str
    gap: int                          # extra space above (paragraph break)
    hl: Optional[tuple[int, int]]     # highlighted character range within ``text``
    joined: bool = False              # continues the previous row's token (a broken URL)
    width: float = 0.0                # measured once, when the text is wrapped
    ink: tuple = (0, 0, 0, 0)         # glyph extents relative to (line start, baseline)


@dataclass
class _Measured:
    slot: str
    kind: str
    text: str
    font: Any
    font_role: str
    size: int
    normal_size: int
    min_size: int
    line_h: int
    rows: list[_Row]
    width: float
    height: int
    highlight_missing: bool = False

    @property
    def split_word(self) -> bool:
        """Whether a plain word was cut mid-word to fit (a break after a
        separator in a URL or a hyphenated word does not count)."""
        return any(row.joined and prev.text[-1:] not in br.BREAK_AFTER
                   for prev, row in zip(self.rows, self.rows[1:]))


# --------------------------------------------------------------------------- #
# Layout context
# --------------------------------------------------------------------------- #

class _Ctx:
    """Everything a template needs: the page, the theme, fonts and units."""

    def __init__(self, spec: br.PageSpec, theme: Theme, font_loader: br.FontLoader,
                 logo: Optional[Image.Image]) -> None:
        self.spec, self.theme = spec, theme
        #: Every variant of the brand mark the kit offers, the kit's own choice
        #: first. ``logo`` is that first one (``None``: the brand has no logo).
        self.logos: list[Image.Image] = [im for im in (
            logo if isinstance(logo, (list, tuple)) else [logo]) if im is not None]
        self.logo: Optional[Image.Image] = self.logos[0] if self.logos else None
        self._tones: dict[int, RGB] = {}
        self.W, self.H = spec.size
        #: Layout was drawn for a US-Letter-wide page; other widths scale with it.
        self.unit = spec.width_pt / 612.0
        self._loader = font_loader
        self._fonts: dict[tuple[str, int], Any] = {}
        self.wrap_cache: dict[tuple, tuple] = {}
        self._lengths: dict[tuple[int, str], float] = {}
        #: Spacing multiplier the fit pass raises on a page with room to spare.
        self.room = 1.0
        #: Height multiplier for side-by-side cards on a page that is still light.
        self.tall = 1.0
        self.inner_bg = ((0.0, WHITE), (1.0, theme.page_tint))
        #: The colours text set directly on an inner page can have under it:
        #: the page gradient's two ends, and its darkest end under the edge of
        #: a card's shadow.
        self.on_page = (WHITE, theme.page_tint,
                        br.mix(theme.page_tint, br.SHADOW_COLOR, _SHADOW_OPACITY))
        m = self.pt(22)
        self.safe: Box = (m, m, self.W - m, self.H - m)
        mx, top = self.pt(46), self.pt(50)
        self.foot_h = self.pt(17)
        self.foot_y = self.H - self.pt(30) - self.foot_h
        #: Where an inner page's heading + content may go. The footer band is
        #: reserved whether or not there is a logo, so a page's fit never
        #: depends on the logo.
        self.inner_body: Box = (mx, top, self.W - mx, self.foot_y - self.pt(22))

    def pt(self, value: float) -> int:
        """Page points (scaled with the page width) → pixels."""
        return int(round(value * self.unit * self.spec.scale))

    def sz(self, value: float, s: float) -> int:
        """The size of a drawn element (badge, pill padding, corner radius):
        follows the fit scale, within limits."""
        return self.pt(value * max(0.72, min(1.25, s)))

    def sp(self, value: float, s: float) -> int:
        """A SPACE — padding, a gap, a gutter. Follows the fit scale and, on a
        page with room to spare, the roominess the fit pass settled on: a light
        page is given air inside and between its cards instead of being left
        with a blank band."""
        return self.pt(value * max(0.72, min(1.25, s)) * self.room)

    def spx(self, value: float, s: float) -> int:
        """A HORIZONTAL space (side padding, a column gutter). It follows the
        fit scale but never the roominess: width is what the text needs, and
        opening a page up must never be the reason a line wraps."""
        return self.pt(value * max(0.72, min(1.25, s)))

    def font(self, role: str, size: int) -> Any:
        key = (role, size)
        font = self._fonts.get(key)
        if font is None:
            font = self._fonts[key] = self._loader(size, role)
        return font

    def measurer(self, font: Any) -> Callable[[str], float]:
        """``font.getlength`` with a cache. The fit pass measures the same words
        at the same size again and again, and a kerned text face can take half
        a millisecond per call."""
        lengths, fid, getlength = self._lengths, id(font), font.getlength

        def measure(text: str) -> float:
            key = (fid, text)
            width = lengths.get(key)
            if width is None:
                width = lengths[key] = getlength(text)
            return width
        return measure

    def size_px(self, kind: str, s: float) -> int:
        _role, base, lo, hi, _lh = TYPE[kind]
        pt = min(max(base * self.unit * s, lo), max(lo, hi * self.unit))
        return max(4, int(round(pt * self.spec.scale)))

    def type(self, kind: str, s: float) -> tuple[Any, int, int]:
        role, _base, _lo, _hi, lh = TYPE[kind]
        size = self.size_px(kind, s)
        return self.font(role, size), size, max(size + 1, int(round(size * lh)))

    def shadow(self) -> tuple[int, int, float]:
        return (max(2, self.pt(9)), max(1, self.pt(3)), _SHADOW_OPACITY)

    def cta_surface(self) -> tuple[RGB, RGB, RGB]:
        """``(fill, fill_to, text)`` for a pill in the brand's CTA colours: the
        kit's gradient when one text colour reads on both ends of it, else the
        solid CTA colour — the text colour is whichever passes contrast."""
        fill, to = self.theme.cta, self.theme.cta_to
        for text in (WHITE, self.theme.ink):
            if br.worst_contrast(text, (fill, to)) >= br.MIN_CONTRAST:
                return fill, to, text
        solid, text = br.readable_on(fill, prefer=WHITE, alternate=self.theme.ink)
        return solid, solid, text

    def _tone(self, logo: Image.Image) -> RGB:
        tone = self._tones.get(id(logo))
        if tone is None:
            tone = self._tones[id(logo)] = br.logo_tone(logo)
        return tone

    def logo_for(self, max_w: int, max_h: int, under: Sequence[RGB]) -> Image.Image:
        """The variant of the brand mark for a space ``max_w`` x ``max_h`` on
        ``under``: one that can be seen there; where the space is wide enough
        for it, one that carries the brand's NAME (a wordmark or full logo —
        an icon alone never stands for the brand when the kit has more); a
        clean mark rather than one saved on its own coloured tile; and, of
        those, the one that fills the space best. The kit's own first choice
        wins a tie."""
        assert self.logos
        visible_from = _CUT["logo_visible_contrast"]
        named_from = _LOGO["wordmark_min_aspect"]
        wants_name = max_w / float(max(1, max_h)) >= named_from

        def rank(item: tuple[int, Image.Image]) -> tuple:
            index, logo = item
            own_tile = logo.split()[3].getextrema()[0] >= 250
            visible = own_tile or br.worst_contrast(self._tone(logo), under) >= visible_from
            named = wants_name and logo.width / float(max(1, logo.height)) >= named_from
            w, h = br.fit_size(logo.size, max_w, max_h)
            # (A mark on its own coloured tile is a badge: a clean mark is preferred.)
            return (visible, named, not own_tile, w * h, -index)

        return max(enumerate(self.logos), key=rank)[1]

    def place_logo(self, lay: PageLayout, box: Box, under: Sequence[RGB],
                   logo: Optional[Image.Image] = None) -> None:
        """The logo at ``box``. A logo that would vanish against what is under
        it (a white mark on a light page) gets a brand-coloured plate."""
        logo = logo if logo is not None else self.logo
        assert logo is not None
        tone = self._tone(logo)
        # A logo saved on its own solid tile already brings its background.
        own_tile = logo.split()[3].getextrema()[0] >= 250
        visible = _CUT["logo_visible_contrast"]
        if not own_tile and br.worst_contrast(tone, under) < visible:
            pad = max(2, (box[3] - box[1]) // 3)
            fill = self.theme.brand if br.contrast_ratio(tone, self.theme.brand) >= visible \
                else self.theme.ink
            lay.ops.append(Op("panel", (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad),
                              {"fill": fill, "radius": pad}, self.safe))
        lay.ops.append(Op("logo", box, {"image": logo}, self.safe))
        lay.logo_box = box


# --------------------------------------------------------------------------- #
# Text: measure, then place
# --------------------------------------------------------------------------- #

#: Text set centred as a block: its lines are evened out (no one-word last line).
_BALANCED = frozenset({"cover_title", "cover_subtitle", "heading", "intro", "cta_heading",
                       "cta_body", "flyer_headline", "flyer_subhead", "price_lead"})


def _wrap_refined(font, para: str, max_w: float, balance: bool,
                  measure: Callable[[str], float]) -> tuple[str, list[tuple[int, int]]]:
    """Wrap a paragraph, then tidy the rag without adding a line.

    Centred display text is *balanced*: re-wrapped at the narrowest width that
    keeps the same number of lines, so "…Across The United / States" becomes
    two even lines. Other text only loses a one-word last line where a slightly
    narrower measure can pull a second word down."""
    norm, spans = br.wrap_spans(font, para, max_w, measure)
    n = len(spans)
    if n < 2:
        return norm, spans
    if balance:
        lo, hi, best = max_w * 0.45, float(max_w), spans
        for _ in range(7):
            mid = (lo + hi) / 2.0
            trial = br.wrap_spans(font, para, mid, measure)[1]
            if len(trial) <= n:
                hi, best = mid, trial
            else:
                lo = mid
        return norm, best
    if " " not in norm[spans[-1][0]:spans[-1][1]]:
        for factor in (0.96, 0.92, 0.88, 0.84):
            trial = br.wrap_spans(font, para, max_w * factor, measure)[1]
            if len(trial) == n and " " in norm[trial[-1][0]:trial[-1][1]]:
                return norm, trial
    return norm, spans


def _measure(ctx: _Ctx, kind: str, text: str, s: float, max_w: float, slot: str,
             highlight: Optional[str] = None) -> _Measured:
    """Wrap ``text`` to ``max_w`` at fit scale ``s``. Line breaks in the copy
    are kept as paragraph breaks; a highlighted phrase is mapped onto every
    line it lands on, so it survives wrapping."""
    font, size, line_h = ctx.type(kind, s)
    wanted = br.normalise(highlight)
    # The fit pass asks for the same text at the same size and width many
    # times (every scale × every roominess); wrap it once.
    key = (kind, text, size, int(max_w), wanted)
    cached = ctx.wrap_cache.get(key)
    if cached is None:
        rows: list[_Row] = []
        found = False
        para_gap = int(round(line_h * 0.45))
        measure = ctx.measurer(font)
        paragraphs = [p for p in str(text or "").splitlines() if p.strip()]
        for pi, para in enumerate(paragraphs):
            norm, spans = _wrap_refined(font, para, max_w, kind in _BALANCED, measure)
            hs = he = -1
            if wanted:
                at = norm.find(wanted)
                if at < 0:
                    at = norm.lower().find(wanted.lower())
                if at >= 0:
                    hs, he, found = at, at + len(wanted), True
            for li, (a, b) in enumerate(spans):
                hl = None
                if hs >= 0:
                    o0, o1 = max(a, hs), min(b, he)
                    if o1 > o0:
                        hl = (o0 - a, o1 - a)
                line = norm[a:b]
                try:
                    ink = tuple(font.getbbox(line, anchor="ls"))
                except Exception:  # noqa: BLE001 - bitmap fallback fonts have no anchors
                    ink = (0, -size, measure(line), 0)
                rows.append(_Row(line, para_gap if (li == 0 and pi > 0) else 0, hl,
                                 joined=li > 0 and a == spans[li - 1][1],
                                 width=measure(line), ink=ink))
        width = max((r.width for r in rows), default=0.0)
        cached = ctx.wrap_cache[key] = (tuple(rows), width, found)
    rows, width, found = list(cached[0]), cached[1], cached[2]
    return _Measured(
        slot=slot, kind=kind, text=br.normalise(text), font=font, font_role=TYPE[kind][0],
        size=size, normal_size=ctx.size_px(kind, 1.0), min_size=ctx.size_px(kind, 0.0),
        line_h=line_h, rows=rows, width=width,
        height=sum(line_h + r.gap for r in rows),
        highlight_missing=bool(wanted) and not found)


def _place(group: _Group, m: _Measured, x: int, y: int, *, color: RGB, bg: Sequence[RGB],
           hl_color: Optional[RGB] = None, width: Optional[int] = None, align: str = "left",
           container: Optional[Box] = None, link: Optional[str] = None) -> TextBlock:
    """Place measured text with its top-left at ``(x, y)`` and add it to
    ``group``. The colours are corrected to read on ``bg``; if no colour can
    (a surface that runs from dark to light), the text gets a white plate."""
    bgs = tuple(bg)
    fg = br.ensure_contrast(color, bgs)
    plate = br.worst_contrast(fg, bgs) < br.MIN_CONTRAST
    if plate:
        bgs = (WHITE,)
        fg = br.ensure_contrast(color, bgs)
    hl = br.ensure_contrast(hl_color, bgs) if hl_color is not None else fg

    cap = br.cap_height(m.font)
    lines: list[TextLine] = []
    placed: list[tuple[_Row, float, int]] = []     # (row, x, top) — for link boxes
    top = y
    x0 = y0 = float("inf")
    x1 = y1 = float("-inf")
    for row in m.rows:
        top += row.gap
        w = row.width
        lx = float(x)
        if width is not None and align == "center":
            lx = x + (width - w) / 2.0
        elif width is not None and align == "right":
            lx = x + (width - w)
        # Centre the capitals in the line box: the same optical position in
        # every typeface, whatever ascent/descent its file declares.
        baseline = top + (m.line_h + cap) // 2
        if row.hl:
            a, b = row.hl
            runs = [(row.text[:a], fg), (row.text[a:b], hl), (row.text[b:], fg)]
            runs = [(t, c) for t, c in runs if t]
        else:
            runs = [(row.text, fg)]
        ib = row.ink
        x0, x1 = min(x0, lx + min(0, ib[0])), max(x1, lx + max(w, ib[2]))
        y0, y1 = min(y0, top, baseline + ib[1]), max(y1, top + m.line_h, baseline + ib[3])
        lines.append(TextLine(lx, baseline, w, runs))
        placed.append((row, lx, top))
        top += m.line_h
    if not lines:
        x0, y0, x1, y1 = x, y, x, y
    box: Box = (int(math.floor(x0)), int(math.floor(y0)), int(math.ceil(x1)), int(math.ceil(y1)))
    if plate:
        pad = max(2, int(m.size * 0.4))
        group.ops.append(Op("panel", (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad),
                            {"fill": WHITE, "radius": pad}, container))
    colors = {c for ln in lines for _t, c in ln.runs} or {fg}
    block = TextBlock(
        slot=m.slot, kind=m.kind, text=m.text, font=m.font, font_role=m.font_role, size=m.size,
        normal_size=m.normal_size, min_size=m.min_size, line_h=m.line_h, lines=lines, box=box,
        bg=bgs, contrast=min(br.worst_contrast(c, bgs) for c in colors), link=link)
    group.ops.append(Op("text", box, {"block": block}, container))
    if link is None:
        group.links.extend(_links_in(m, placed))
    if m.split_word:
        group.split_words += 1
    if m.highlight_missing:
        group.warnings.append(
            f'{m.slot}: the highlight phrase does not appear in the text, so nothing is highlighted.')
    return block


_TLDS = ("com|org|net|io|co|us|ai|app|dev|edu|gov|law|legal|health|info|biz|me|uk|ca|au|in|"
         "example")
_LINK_RE = re.compile(
    r"(?P<email>[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)"
    r"|(?P<url>(?:https?://|www\.)[^\s<>\"']+)"
    r"|(?P<bare>(?<![A-Za-z0-9@.\-])[A-Za-z0-9][A-Za-z0-9\-]*(?:\.[A-Za-z0-9\-]+)*"
    rf"\.(?:{_TLDS})(?![A-Za-z0-9\-])(?:/[^\s<>\"']*)?)")


def _links_in(m: _Measured, placed: Sequence[tuple[_Row, float, int]]) -> list[tuple[Box, str]]:
    """Link boxes for every web address or e-mail address written inside a
    piece of running copy, at the position it is printed — one box per line
    when the address was broken across lines."""
    text = ""
    where: list[Optional[tuple[int, int]]] = []       # per character: (row index, column)
    for i, (row, _x, _top) in enumerate(placed):
        if i and not row.joined:
            text += " "
            where.append(None)
        text += row.text
        where.extend((i, c) for c in range(len(row.text)))
    out: list[tuple[Box, str]] = []
    for match in _LINK_RE.finditer(text):
        a, b = match.span()
        while b > a and text[b - 1] in ".,;:!?)]}'\"":
            b -= 1
        raw = text[a:b].replace(" ", "")
        if match.group("email"):
            uri = f"mailto:{raw}"
        elif raw.lower().startswith(("http://", "https://")):
            uri = raw
        else:
            uri = f"https://{raw}"
        per_row: dict[int, list[int]] = {}
        for pos in where[a:b]:
            if pos is not None:
                per_row.setdefault(pos[0], []).append(pos[1])
        for ri, cols in per_row.items():
            row, lx, top = placed[ri]
            left = lx + m.font.getlength(row.text[:min(cols)])
            right = lx + m.font.getlength(row.text[:max(cols) + 1])
            out.append(((int(left), int(top), int(math.ceil(right)), int(top + m.line_h)), uri))
    return out


def _excerpt(text: str, limit: int = 46) -> str:
    text = br.normalise(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _fit_error(page: dict, group: _Group, avail_h: int) -> BrochureFitError:
    """The error for copy that does not fit at the minimum size: names the
    page, the biggest piece of text on it, and roughly how much to cut."""
    blocks = group.texts()
    over = max(1, group.height - avail_h)
    pool = [b for b in blocks if b.kind != "badge"] or blocks
    if not pool:
        return BrochureFitError(f'{page.get("_label", "A page")} cannot fit on the page.',
                                page=page, slot=page.get("_slot", ""), chars_over=0, blocks=blocks)
    tb = max(pool, key=lambda b: (b.box[3] - b.box[1]) * max(1, b.box[2] - b.box[0]))
    per_line = max(1, round(len(tb.text) / max(1, len(tb.lines))))
    chars_over = max(1, min(len(tb.text), math.ceil(over / max(1, tb.line_h)) * per_line))
    return BrochureFitError(
        f'{page.get("_label", "A page")}: “{_excerpt(tb.text)}” ({tb.slot}) is too long to fit, '
        f'even at the smallest readable size. Shorten it by about {chars_over} characters.',
        page=page, slot=tb.slot, chars_over=chars_over, blocks=blocks)


#: Roominess steps tried once the type is as large as it will go.
_ROOMS: tuple[float, ...] = tuple(float(r) for r in _FIT["rooms"])
#: Then, for the ONE card that may be more generous than its words — a pull
#: quote, centred in its card — how much taller it may be made, and the share
#: of the page's height that stretching stops at. Cards that hold a badge,
#: a title and bullets are never stretched: their content starts at the top
#: padding and they are as tall as their row's tallest card needs.
_TALLS: tuple[float, ...] = tuple(float(t) for t in _FIT["talls"])
_TALL_FILL: float = float(_FIT["tall_fill"])
#: Inner padding of a card, in points at the normal size — the same on every
#: side and for every kind of card.
_CARD_PAD: float = float(br.SPEC["style"]["card_padding_pt"])
#: Below this share of the available height an arrangement leaves its page
#: light, and the alternative arrangements are tried as well.
_LIGHT_FILL: float = float(_FIT["light_fill"])
#: The preferred arrangement is kept when it fits at this scale or larger.
_PREFER_FIRST_FROM: float = float(_FIT["prefer_first_from"])
#: The most lines a piece of copy may take for its block to be set in narrow columns.
_COMPACT: dict[str, dict[str, int]] = _FIT["compact"]
#: The most steps that may stand side by side as columns. A choice about column
#: width — NOT a limit on how many steps a page may have (more become a list).
_STEPS_SIDE_BY_SIDE_MAX: int = int(_FIT["steps_side_by_side_max"])


def _fit_best(ctx: "_Ctx", builders: Sequence[Callable[[float], _Group]], avail_h: int,
              scales: Sequence[float] = _SCALES,
              prefer_first_from: float = _PREFER_FIRST_FROM) -> Optional[tuple[float, _Group]]:
    """Fit one of ``builders`` (alternative arrangements of the same content,
    the preferred one first) into ``avail_h``.

    Each arrangement is set at the largest type scale in ``scales`` at which it
    fits. If that is the normal size or larger and height is still spare, the
    page is composed rather than left with a blank band: first its spacing is
    opened up (:data:`_ROOMS`), then side-by-side cards are made taller
    (:data:`_TALLS`, up to :data:`_TALL_FILL` of the page).

    The preferred arrangement is used when it fits at ``prefer_first_from`` or
    larger AND composes the page (takes at least :data:`_LIGHT_FILL` of the
    height); otherwise the one with the largest type wins, then the fuller one
    — so three one-line steps become a numbered list of rows rather than three
    squat columns on a half-empty page."""
    found: list[tuple[float, float, int, _Group]] = []       # (scale, fill, -order, group)
    try:
        for n, build in enumerate(builders):
            ctx.room = ctx.tall = 1.0
            group = None
            scale = 0.0
            for s in scales:
                trial = build(s)
                # Type is never set LARGER than normal at the price of cutting
                # a word in two; at the normal size and below a cut is allowed
                # (a word longer than its column has to break somewhere).
                if trial.height <= avail_h and not (s > 1.0 and trial.split_words):
                    group, scale = trial, s
                    break
            if group is None:
                continue
            if scale >= 1.0:
                for room in _ROOMS[1:]:
                    ctx.room = room
                    roomier = build(scale)
                    if roomier.height > avail_h:
                        ctx.room = _ROOMS[_ROOMS.index(room) - 1]
                        break
                    group = roomier
                for tall in _TALLS[1:]:
                    ctx.tall = tall
                    taller = build(scale)
                    if taller.height > avail_h * _TALL_FILL or taller.height == group.height:
                        break
                    group = taller
            fill = group.height / max(1, avail_h)
            found.append((scale, fill, -n, group))
            if n == 0 and scale >= prefer_first_from and fill >= _LIGHT_FILL:
                break
        if not found:
            return None
        scale, _fill, _n, group = max(found, key=lambda c: c[:3])
        return scale, group
    finally:
        ctx.room = ctx.tall = 1.0


# --------------------------------------------------------------------------- #
# Building blocks
# --------------------------------------------------------------------------- #

def _contain(group: _Group, panel: Op) -> None:
    """Everything in a card-like group lives inside its panel."""
    for op in group.ops:
        if op is not panel and op.container is None:
            op.container = panel.box


def _set_height(group: _Group, panel: Op, height: int) -> None:
    """Stretch a card to its row's height (content stays top-aligned)."""
    old = panel.box
    new = (old[0], old[1], old[2], old[1] + height)
    for op in group.ops:
        if op.container == old:
            op.container = new
    panel.box = new
    group.height = height


def _stretch(group: _Group, panel: Op, height: int) -> None:
    """Make a card taller than its content and centre the content in it."""
    old = panel.box
    extra = height - (old[3] - old[1])
    if extra <= 0:
        return
    dy = extra // 2
    new = (old[0], old[1], old[2], old[1] + height)
    for op in group.ops:
        if op is panel:
            continue
        op.box = _shift(op.box, 0, dy)
        if op.container == old:
            op.container = new
        elif op.container is not None:
            op.container = _shift(op.container, 0, dy)
        if op.kind == "text":
            block: TextBlock = op.args["block"]
            block.box = op.box
            for line in block.lines:
                line.baseline += dy
    group.links = [(_shift(box, 0, dy), uri) for box, uri in group.links]
    panel.box = new
    group.height = height


def _card_panel(ctx: _Ctx, s: float, width: int) -> Op:
    return Op("panel", (0, 0, width, 0),
              {"fill": WHITE, "radius": ctx.sz(13, s), "outline": ctx.theme.card_outline,
               "outline_w": max(1, ctx.pt(0.6)), "shadow": ctx.shadow()})


def _heading(ctx: _Ctx, page: dict, s: float, width: int, *, intro: bool = True) -> _Group:
    """A page's heading (two-tone, centred) and its optional intro sentence."""
    g = _Group(width=width)
    slot = page["_slot"]
    y = 0
    if page.get("heading"):
        m = _measure(ctx, "heading", page["heading"], s, width, f"{slot}.heading",
                     page.get("highlight"))
        _place(g, m, 0, 0, width=width, align="center", color=ctx.theme.ink,
               hl_color=ctx.theme.brand, bg=ctx.on_page)
        y = m.height
    if intro and page.get("body"):
        if y:
            y += ctx.sp(9, s)
        bw = int(width * 0.88)
        m = _measure(ctx, "intro", page["body"], s, bw, f"{slot}.body")
        _place(g, m, (width - bw) // 2, y, width=bw, align="center", color=ctx.theme.ink,
               bg=ctx.on_page)
        y += m.height
    g.height = y
    return g


def _stack(ctx: _Ctx, s: float, head: _Group, body: _Group) -> _Group:
    """Heading over content, one consistent gap between them."""
    g = _Group(width=max(head.width, body.width))
    g.add(head)
    y = head.height + (ctx.sp(22, s) if head.height else 0)
    g.add(body, 0, y)
    g.height = y + body.height
    return g


def _bullets(ctx: _Ctx, g: _Group, items: Sequence[str], kind: str, s: float, x: int, y: int,
             width: int, *, slot: str, color: RGB, bg: Sequence[RGB]) -> int:
    """Accent dot + wrapped text per non-empty item. Returns the bottom y."""
    _font, size, line_h = ctx.type(kind, s)
    indent = int(round(size * 1.15))
    r = max(2, int(round(size * 0.17)))
    gap = ctx.sp(5, s)
    first = True
    for j, item in enumerate(items):
        if not item:
            continue
        if not first:
            y += gap
        first = False
        m = _measure(ctx, kind, item, s, width - indent, f"{slot}[{j}]")
        cy = y + line_h // 2
        g.ops.append(Op("panel", (x + r // 2, cy - r, x + r // 2 + 2 * r, cy + r),
                        {"fill": ctx.theme.accent, "radius": r}))
        _place(g, m, x + indent, y, color=color, bg=bg)
        y += m.height
    return y


def _card_has_content(card: dict) -> bool:
    return bool(card.get("title") or card.get("desc") or any(card.get("bullets") or []))


def _card(ctx: _Ctx, card: dict, slot: str, s: float, cw: int,
          head_h: int = 0) -> tuple[_Group, Op, int]:
    """One card, as tall as its content: an initials badge (when the plan gives
    initials), the title in a pill that wraps rather than outgrow the card, an
    optional sentence, and bullets.

    ``head_h`` is the header height to use when it is taller than this card's
    own (the row's tallest), so the copy under the headers starts on one line
    across a row. Returns ``(group, panel, natural header height)``."""
    th = ctx.theme
    g = _Group(width=cw)
    panel = _card_panel(ctx, s, cw)
    g.ops.append(panel)
    # One inner padding on every side of every card, whatever room the page
    # has: opening a page up widens the gaps BETWEEN things, never the margin
    # a card's content starts from.
    pad = padx = ctx.spx(_CARD_PAD, s)
    inner = cw - 2 * padx
    y = pad
    gap = ctx.sz(9, s)

    bm = tm = None
    badge_w = badge_h = pill_w = pill_h = 0
    ppx, ppy = ctx.sz(10, s), ctx.sz(5, s)
    if card.get("initials"):
        bm = _measure(ctx, "badge", card["initials"], s, inner * 0.42, f"{slot}.initials")
        d = max(ctx.sz(30, s), int(round(bm.size * 2.3)))
        badge_w = max(d, int(math.ceil(bm.width + bm.size * 1.1)))
        badge_h = max(d, bm.height + int(bm.size * 0.9))
    if card.get("title"):
        avail = inner - 2 * ppx - ((badge_w + gap) if bm else 0)
        tm = _measure(ctx, "card_title", card["title"], s, avail, f"{slot}.title")
        pill_w = int(math.ceil(tm.width)) + 2 * ppx
        pill_h = tm.height + 2 * ppy
    # The header starts AT the top padding in every card: the badge and the
    # FIRST line of the title share a centre line, and a title that wraps
    # grows downward from there. (Centring a one-line header on a neighbour's
    # two-line one pushed it down from the padding its card should start at.)
    pill_line = (tm.line_h + 2 * ppy) if tm else 0
    first = max(badge_h, pill_line)
    by = y + (first - badge_h) // 2
    py = y + (first - pill_line) // 2
    own_head = max((by - y) + badge_h, (py - y) + pill_h)
    head_h = max(head_h, own_head)
    if bm:
        bbox = (padx, by, padx + badge_w, by + badge_h)
        fill, text = br.readable_on(th.brand, alternate=th.ink)
        g.ops.append(Op("panel", bbox, {"fill": fill, "radius": badge_h // 2}))
        _place(g, bm, padx, by + (badge_h - bm.height) // 2, width=badge_w, align="center",
               color=text, bg=(fill,), container=bbox)
    if tm:
        px = padx + ((badge_w + gap) if bm else 0)
        pbox = (px, py, px + pill_w, py + pill_h)
        fill, fill_to, text = ctx.cta_surface()
        g.ops.append(Op("panel", pbox, {"fill": fill, "fill_to": fill_to,
                                        "radius": min(pill_h // 2, ctx.sz(14, s))}))
        _place(g, tm, px + ppx, py + ppy, color=text, bg=(fill, fill_to), container=pbox)
    if head_h:
        y += head_h
    # The gap under the header opens up on a roomy page, but never past the
    # card's own padding: the header belongs to the copy under it.
    under_head = min(ctx.sp(11, s), pad)
    if card.get("desc"):
        if y > pad:
            y += under_head
        dm = _measure(ctx, "card_body", card["desc"], s, inner, f"{slot}.desc")
        _place(g, dm, padx, y, color=th.ink, bg=(WHITE,))
        y += dm.height
    if any(card.get("bullets") or []):
        if y > pad:
            y += under_head
        y = _bullets(ctx, g, card["bullets"], "card_body", s, padx, y, inner,
                     slot=f"{slot}.bullets", color=th.ink, bg=(WHITE,))
    _set_height(g, panel, y + pad)
    _contain(g, panel)
    return g, panel, own_head


def _grid(ctx: _Ctx, slot: str, cards: Sequence[tuple[int, dict]], s: float, width: int,
          cols: int) -> _Group:
    """Cards in rows of ``cols``; every card in a row is as tall as the tallest
    (content top-aligned, so a shorter card's spare space is at its bottom);
    a short last row shares the full width, so there is never an orphan."""
    gut, gutx = ctx.sp(14, s), ctx.spx(14, s)
    g = _Group(width=width)
    y = 0
    for r0 in range(0, len(cards), cols):
        row = cards[r0:r0 + cols]
        n = len(row)
        cw = (width - gutx * (n - 1)) // n
        built = [_card(ctx, card, f"{slot}.cards[{idx}]", s, cw) for idx, card in row]
        heads = [h for _g, _p, h in built]
        if len(set(heads)) > 1:   # one header line for the whole row
            built = [_card(ctx, card, f"{slot}.cards[{idx}]", s, cw, max(heads))
                     for idx, card in row]
        row_h = max(cg.height for cg, _p, _h in built)
        for ci, (cg, panel, _h) in enumerate(built):
            _set_height(cg, panel, row_h)
            g.add(cg, ci * (cw + gutx), y)
        y += row_h + gut
    g.height = max(0, y - gut)
    return g


def _compact(group: _Group, limits: dict[str, int]) -> bool:
    """Whether every text block of the listed kinds stays within its line
    limit — i.e. the copy is short enough for the columns it was set in."""
    return all(len(tb.lines) <= limits[tb.kind] for tb in group.texts() if tb.kind in limits)


def _arrangements(ctx: _Ctx, slot: str, cards: Sequence[tuple[int, dict]],
                  width: int) -> tuple[int, ...]:
    """Column counts to try for these cards, preferred first.

    Up to three cards are full-width rows (a portrait page has the height for
    them, and a card's copy reads best on a full measure); four are a 2 x 2;
    five or more are two columns — or three, when every card is short enough
    for a narrow column (at the normal size: a title on one line, a bullet in
    two). The other count is the fallback if the preferred one cannot fit."""
    n = len(cards)
    if n <= 1:
        return (1,)
    if n <= 3:
        return (1, n)
    if n == 4:
        return (2,)
    ctx.room = ctx.tall = 1.0
    short = _compact(_grid(ctx, slot, cards, 1.0, width, 3), _COMPACT["card_columns"])
    return (3, 2) if short else (2, 3)


def _number_badge(ctx: _Ctx, g: _Group, number: int, s: float, x: int, y: int, d: int,
                  slot: str) -> None:
    fill, text = br.readable_on(ctx.theme.brand, alternate=ctx.theme.ink)
    box = (x, y, x + d, y + d)
    g.ops.append(Op("panel", box, {"fill": fill, "radius": d // 2}))
    m = _measure(ctx, "badge", str(number), s, d, f"{slot}.number")
    _place(g, m, x, y + (d - m.height) // 2, width=d, align="center", color=text, bg=(fill,),
           container=box)


def _steps_columns(ctx: _Ctx, slot: str, steps: Sequence[tuple[int, dict, int]], s: float,
                   width: int) -> _Group:
    """Up to three steps side by side. Every card is the same height, every
    title starts on one line and every description on another — a common
    baseline across the row however long each title runs."""
    th = ctx.theme
    n = len(steps)
    gut = ctx.spx(14, s)
    cw = (width - gut * (n - 1)) // n
    pad = padx = ctx.spx(_CARD_PAD, s)       # the same inner padding as every other card
    d = ctx.sz(38, s)
    inner = cw - 2 * padx
    tms = [_measure(ctx, "step_title", st["title"], s, inner, f"{slot}.steps[{i}].title")
           if st.get("title") else None for i, st, _n in steps]
    dms = [_measure(ctx, "step_body", st["desc"], s, inner, f"{slot}.steps[{i}].desc")
           if st.get("desc") else None for i, st, _n in steps]
    title_h = max((m.height for m in tms if m), default=0)
    desc_h = max((m.height for m in dms if m), default=0)
    y_title = pad + d + ctx.sp(14, s)
    y_desc = y_title + title_h + (ctx.sp(7, s) if title_h and desc_h else 0)
    card_h = y_desc + desc_h + pad
    g = _Group(width=width, height=card_h)
    for ci, (i, _st, number) in enumerate(steps):
        cg = _Group(width=cw)
        panel = _card_panel(ctx, s, cw)
        cg.ops.append(panel)
        _number_badge(ctx, cg, number, s, padx, pad, d, f"{slot}.steps[{i}]")
        if tms[ci]:
            _place(cg, tms[ci], padx, y_title, color=th.ink, bg=(WHITE,))
        if dms[ci]:
            _place(cg, dms[ci], padx, y_desc, color=th.ink, bg=(WHITE,))
        _set_height(cg, panel, card_h)
        _contain(cg, panel)
        g.add(cg, ci * (cw + gut), 0)
    return g


def _steps_list(ctx: _Ctx, slot: str, steps: Sequence[tuple[int, dict, int]], s: float,
                width: int) -> _Group:
    """Any number of steps as a numbered list of full-width rows."""
    th = ctx.theme
    pad, padx = ctx.spx(_CARD_PAD, s), ctx.spx(_CARD_PAD + 2, s)
    d = ctx.sz(36, s)
    tx = padx + d + ctx.sz(16, s)
    tw = width - tx - padx
    gut = ctx.sp(10, s)
    g = _Group(width=width)
    y = 0
    for i, st, number in steps:
        cg = _Group(width=width)
        panel = _card_panel(ctx, s, width)
        cg.ops.append(panel)
        tm = _measure(ctx, "step_title", st["title"], s, tw, f"{slot}.steps[{i}].title") \
            if st.get("title") else None
        dm = _measure(ctx, "step_body", st["desc"], s, tw, f"{slot}.steps[{i}].desc") \
            if st.get("desc") else None
        text_h = (tm.height if tm else 0) + (dm.height if dm else 0) \
            + (ctx.sp(4, s) if tm and dm else 0)
        body_h = max(d, text_h)
        ty = pad + (body_h - text_h) // 2
        _number_badge(ctx, cg, number, s, padx, pad + (body_h - d) // 2, d, f"{slot}.steps[{i}]")
        if tm:
            _place(cg, tm, tx, ty, color=th.ink, bg=(WHITE,))
            ty += tm.height + (ctx.sp(4, s) if dm else 0)
        if dm:
            _place(cg, dm, tx, ty, color=th.ink, bg=(WHITE,))
        _set_height(cg, panel, body_h + 2 * pad)
        _contain(cg, panel)
        g.add(cg, 0, y)
        y += cg.height + gut
    g.height = max(0, y - gut)
    return g


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #

def _new_layout(ctx: _Ctx, page: dict, background, *, continued: bool = False) -> PageLayout:
    return PageLayout(template=page["template"], spec=ctx.spec, page=page,
                      background=tuple(background), safe=ctx.safe, continued=continued)


def _inner_layout(ctx: _Ctx, page: dict, *, continued: bool = False) -> PageLayout:
    """An inner page: soft brand-tinted background and a footer line carrying a
    small logo (when the brand has one)."""
    lay = _new_layout(ctx, page, ctx.inner_bg, continued=continued)
    mx = ctx.inner_body[0]
    rule_x = mx
    if ctx.logo is not None:
        mark = ctx.logo_for(ctx.pt(96), ctx.foot_h, (ctx.theme.page_tint,))
        lw, lh = br.fit_size(mark.size, ctx.pt(96), ctx.foot_h)
        ly = ctx.foot_y + (ctx.foot_h - lh) // 2
        ctx.place_logo(lay, (mx, ly, mx + lw, ly + lh), (ctx.theme.page_tint,), mark)
        rule_x = mx + lw + ctx.pt(12)
    ry = ctx.foot_y + ctx.foot_h // 2
    lay.ops.append(Op("panel", (rule_x, ry, ctx.W - mx, ry + max(1, ctx.pt(0.75))),
                      {"fill": ctx.theme.rule, "radius": 0}, ctx.safe))
    return lay


def _commit(ctx: _Ctx, lay: PageLayout, group: _Group, x: int, y: int, avail_h: int,
            s: float, *, above: float = 0.46) -> None:
    """Move a fitted group onto its page. Heading and content travel together;
    whatever height is still spare is shared above and below (``above`` is the
    share that goes above) so a light page reads as composed, never as a page
    that stopped half-way."""
    spare = max(0, avail_h - group.height)
    group.translate(x, y + int(spare * above))
    for op in group.ops:
        if op.container is None:
            op.container = lay.safe
    lay.ops.extend(group.ops)
    lay.links.extend(group.links)
    lay.warnings.extend(group.warnings)
    lay.scale = s
    lay.fill = group.height / max(1, avail_h)


def _rebalance(chunks, items, fit):
    """Even out a multi-page split (7 cards → 4 + 3, not 6 + 1) when the even
    split also fits."""
    pages, n = len(chunks), len(items)
    if pages < 2:
        return chunks
    base, extra = divmod(n, pages)
    out, i = [], 0
    for p in range(pages):
        size = base + (1 if p < extra else 0)
        subset = items[i:i + size]
        found = fit(subset, i == 0)
        if not found:
            return chunks
        out.append((subset, found))
        i += size
    return out


def _paged(ctx: _Ctx, page: dict, items: Sequence[Any],
           make_builders: Callable[[Sequence[Any], bool, int], list],
           scales: Sequence[float] = _SCALES) -> list[PageLayout]:
    """Fit ``items`` on one inner page; if they cannot fit even at the minimum
    size, continue on further pages (the heading repeats, nothing is dropped).
    One item too big for a whole page is a :class:`BrochureFitError`."""
    x0, y0, x1, y1 = ctx.inner_body
    width, avail = x1 - x0, y1 - y0

    def fit(subset, first):
        return _fit_best(ctx, make_builders(subset, first, width), avail, scales)

    whole = fit(items, True)
    if whole:
        chunks = [(items, whole)]
    else:
        chunks, i = [], 0
        while i < len(items):
            k, found = len(items) - i, None
            while k >= 1:
                found = fit(items[i:i + k], i == 0)
                if found:
                    break
                k -= 1
            if not found:
                alone = make_builders(items[i:i + 1], i == 0, width)[-1](_SCALES[-1])
                raise _fit_error(page, alone, avail)
            chunks.append((items[i:i + k], found))
            i += k
        chunks = _rebalance(chunks, items, fit)
    layouts = []
    for n, (_subset, (s, group)) in enumerate(chunks):
        lay = _inner_layout(ctx, page, continued=n > 0)
        _commit(ctx, lay, group, x0, y0, avail, s)
        layouts.append(lay)
    return layouts


def _nothing(page: dict, what: str) -> BrochurePlanError:
    return BrochurePlanError(
        f'{page.get("_label", "A page")} is {what} — add the missing text or remove the page.')


def _t_card_grid(page: dict, ctx: _Ctx) -> list[PageLayout]:
    cards = [(i, c) for i, c in enumerate(page.get("cards") or []) if _card_has_content(c)]
    if not cards:
        raise _nothing(page, "a card page with no card text on it")
    slot = page["_slot"]

    def make(subset, first, width):
        return [lambda s, cols=cols: _stack(ctx, s, _heading(ctx, page, s, width, intro=first),
                                            _grid(ctx, slot, subset, s, width, cols))
                for cols in _arrangements(ctx, slot, subset, width)]

    return _paged(ctx, page, cards, make)


def _t_steps(page: dict, ctx: _Ctx) -> list[PageLayout]:
    raw = [(i, st) for i, st in enumerate(page.get("steps") or [])
           if st.get("title") or st.get("desc")]
    if not raw:
        raise _nothing(page, "a steps page with no steps on it")
    steps = [(i, st, n + 1) for n, (i, st) in enumerate(raw)]
    slot = page["_slot"]

    def make(subset, first, width):
        def as_list(s: float) -> _Group:
            return _stack(ctx, s, _heading(ctx, page, s, width, intro=first),
                          _steps_list(ctx, slot, subset, s, width))

        def as_columns(s: float) -> _Group:
            return _stack(ctx, s, _heading(ctx, page, s, width, intro=first),
                          _steps_columns(ctx, slot, subset, s, width))

        # A few steps stand side by side when they are short enough to read in
        # a narrow column (how many, and how short, is the spec's
        # ``fit.steps_side_by_side_max`` and ``fit.compact.step_columns``).
        # Longer steps — and any number beyond that — read better, and fill a
        # portrait page better, as a numbered list. However many there are,
        # every one is drawn.
        if len(steps) > _STEPS_SIDE_BY_SIDE_MAX or len(subset) != len(steps):
            return [as_list]
        ctx.room = ctx.tall = 1.0
        short = _compact(_steps_columns(ctx, slot, subset, 1.0, width), _COMPACT["step_columns"])
        return [as_columns, as_list] if short else [as_list, as_columns]

    return _paged(ctx, page, steps, make)


def _t_testimonial(page: dict, ctx: _Ctx) -> list[PageLayout]:
    if not page.get("quote"):
        raise _nothing(page, "a testimonial page with no quote on it")
    th = ctx.theme
    slot = page["_slot"]

    def make(_subset, _first, width):
        def build(s: float) -> _Group:
            card = _Group(width=width)
            panel = _card_panel(ctx, s, width)
            card.ops.append(panel)
            pad, padx = ctx.sp(30, s), ctx.spx(30, s)
            bar_w = max(2, ctx.sz(4, s))
            tx = padx + bar_w + ctx.sz(16, s)
            tw = width - tx - padx
            qm = _measure(ctx, "quote", page["quote"], s, tw, f"{slot}.quote")
            y = pad
            # A rule in the brand's CTA colour marks the quotation; the words
            # are set exactly as given (no quotation marks are added).
            card.ops.append(Op("panel", (padx, y + qm.line_h // 6, padx + bar_w,
                                         y + qm.height - qm.line_h // 6),
                               {"fill": th.cta, "radius": bar_w // 2}))
            _place(card, qm, tx, y, color=th.ink, bg=(WHITE,))
            y += qm.height
            if page.get("author"):
                y += ctx.sp(18, s)
                am = _measure(ctx, "author", page["author"], s, tw, f"{slot}.author")
                _place(card, am, tx, y, color=th.brand, bg=(WHITE,))
                y += am.height
            if page.get("role"):
                y += ctx.sp(3, s) if page.get("author") else ctx.sp(18, s)
                rm = _measure(ctx, "role", page["role"], s, tw, f"{slot}.role")
                _place(card, rm, tx, y, color=th.muted, bg=(WHITE,))
                y += rm.height
            _set_height(card, panel, y + pad)
            _contain(card, panel)
            # A pull quote may stand in a card more generous than its words.
            _stretch(card, panel, int(card.height * ctx.tall))
            return _stack(ctx, s, _heading(ctx, page, s, width, intro=False), card)
        return [build]

    # A short quotation is set large, as a pull quote; a long one shrinks.
    return _paged(ctx, page, [page["quote"]], make, scales=_PULL_QUOTE_SCALES)


def _t_feature(page: dict, ctx: _Ctx) -> list[PageLayout]:
    th = ctx.theme
    slot = page["_slot"]
    items: list[tuple[str, int, str]] = [("body", i, p) for i, p in
                                         enumerate(str(page.get("body") or "").splitlines())
                                         if p.strip()]
    items += [("bullet", j, b) for j, b in enumerate(page.get("bullets") or []) if b]
    if not items:
        raise _nothing(page, "a page with a heading but no text under it" if page.get("heading")
                       else "an empty page")

    def make(subset, _first, width):
        def build(s: float) -> _Group:
            card = _Group(width=width)
            panel = _card_panel(ctx, s, width)
            card.ops.append(panel)
            pad, padx = ctx.sp(24, s), ctx.spx(26, s)
            inner = width - 2 * padx
            y = pad
            prev = None
            for kind, idx, text in subset:
                if prev is not None:
                    y += ctx.sp(6 if (kind == prev == "bullet") else 11, s)
                if kind == "body":
                    m = _measure(ctx, "feature_body", text, s, inner, f"{slot}.body")
                    _place(card, m, padx, y, color=th.ink, bg=(WHITE,))
                    y += m.height
                else:
                    holder: list[str] = [""] * idx + [text]
                    y = _bullets(ctx, card, holder, "feature_body", s, padx, y, inner,
                                 slot=f"{slot}.bullets", color=th.ink, bg=(WHITE,))
                prev = kind
            _set_height(card, panel, y + pad)
            _contain(card, panel)
            return _stack(ctx, s, _heading(ctx, page, s, width, intro=False), card)
        return [build]

    return _paged(ctx, page, items, make)


def _photo_slot(template: str, box: Box, fallback, *, fade_px: int = 0,
                focus: Optional[Sequence[float]] = None, **more: Any) -> PhotoSlot:
    """The photo slot of ``template`` at ``box``. Its id, kind, what it is for,
    where a subject should sit, the edge that fades and the crop focus all come
    from the spec's ``photo_slots`` entry — never from the page's wording."""
    spec = _SLOT_SPEC[template]
    fx, fy = focus if focus is not None else spec.get("focus") or (0.5, 0.5)
    return PhotoSlot(id=spec["id"], kind=spec["kind"], box=box, source=spec["source"],
                     fallback=tuple(fallback), fade_edge=spec.get("fade_edge") or "",
                     fade_px=fade_px, focus=(float(fx), float(fy)),
                     placement=spec.get("placement"), framing=str(spec.get("framing") or ""),
                     max_zoom=float(spec.get("max_zoom") or 1.0), **more)


def _contact_uri(key: str, value: str) -> Optional[str]:
    """The link a contact value opens, or ``None`` when it is not linkable."""
    v = value.strip()
    if key == "email":
        return f"mailto:{v}" if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v) else None
    if key == "phone":
        ext = re.search(r"(?i)\b(?:ext\.?|extension|x)\s*(\d+)\s*$", v)
        number = v[:ext.start()] if ext else v
        # Whether this is a real phone number was the facts validator's call,
        # not layout's: no length or country rule here. Anything with a digit
        # in it is dialled as written (digits and a leading +).
        digits = re.sub(r"[^\d+]", "", number)
        if not re.search(r"\d", digits):
            return None
        return f"tel:{digits}" + (f";ext={ext.group(1)}" if ext else "")
    if key == "website":
        if " " in v or "." not in v:
            return None
        return v if re.match(r"^https?://", v, re.I) else f"https://{v}"
    return None


def _t_cover(page: dict, ctx: _Ctx) -> list[PageLayout]:
    """The cover: logo, title and subtitle set on the page's own light surface;
    the photo has the lower half to itself and dissolves upward into the page.
    No text is ever placed on the photo, so no photo can make it unreadable."""
    if not (page.get("heading") or page.get("subtitle")):
        raise BrochurePlanError("The cover has no title or subtitle — add a title.")
    th = ctx.theme
    soft = br.mix(WHITE, th.page_tint, 0.7)
    slot_spec = _SLOT_SPEC["cover"]
    slot_top = int(ctx.H * slot_spec["top_share"])
    lay = _new_layout(ctx, page, ((0.0, WHITE), (slot_top / ctx.H, soft), (1.0, soft)))
    lay.photo = _photo_slot(
        "cover", (0, slot_top, ctx.W, ctx.H),
        ((0.0, soft), (0.34, th.tint), (0.7, th.mid), (1.0, th.brand)),
        # (The top of the slot dissolves into the page, so the spec seats the subject low.)
        fade_px=int((ctx.H - slot_top) * slot_spec["fade_share"]))
    mx = ctx.pt(52)
    width = ctx.W - 2 * mx
    logo_top, logo_h = ctx.pt(38), ctx.pt(46)     # reserved with or without a logo
    if ctx.logo is not None:
        mark = ctx.logo_for(ctx.pt(190), logo_h, (WHITE, soft))
        lw, lh = br.fit_size(mark.size, ctx.pt(190), logo_h)
        lx, ly = (ctx.W - lw) // 2, logo_top + (logo_h - lh) // 2
        ctx.place_logo(lay, (lx, ly, lx + lw, ly + lh), (WHITE, soft), mark)
    zone_top = logo_top + logo_h + ctx.pt(18)
    zone_bottom = slot_top - ctx.pt(2)            # type stays clear of the photo's fade
    avail = zone_bottom - zone_top

    def build(s: float) -> _Group:
        g = _Group(width=width)
        y = 0
        if page.get("heading"):
            m = _measure(ctx, "cover_title", page["heading"], s, width, "cover.title",
                         page.get("highlight"))
            _place(g, m, 0, 0, width=width, align="center", color=th.ink, hl_color=th.brand,
                   bg=(WHITE, soft))
            y = m.height + ctx.sp(14, s)
            rw, rh = ctx.sz(54, s), max(2, ctx.sz(4, s))
            g.ops.append(Op("panel", ((width - rw) // 2, y, (width + rw) // 2, y + rh),
                            {"fill": th.cta, "fill_to": th.cta_to, "radius": rh // 2}))
            y += rh
        if page.get("subtitle"):
            if y:
                y += ctx.sp(15, s)
            sw = int(width * 0.86)
            m = _measure(ctx, "cover_subtitle", page["subtitle"], s, sw, "cover.subtitle")
            _place(g, m, (width - sw) // 2, y, width=sw, align="center", color=th.ink,
                   bg=(WHITE, soft))
            y += m.height
        g.height = y
        return g

    fitted = _fit_best(ctx, [build], avail, _COVER_SCALES)
    if not fitted:
        raise _fit_error(page, build(_SCALES[-1]), avail)
    s, group = fitted
    _commit(ctx, lay, group, mx, zone_top, avail, s, above=0.5)
    return [lay]


def _t_cta_contact(page: dict, ctx: _Ctx) -> list[PageLayout]:
    """The closing page: a photo band across the top (its own slot), then the
    heading, an optional sentence, and the contact details on a solid brand
    panel — each with an icon rather than an invented label."""
    th = ctx.theme
    slot = page["_slot"]
    contact = page.get("contact") or {}
    rows = [(k, contact[k]) for k in CONTACT_KEYS if contact.get(k)]
    if not (page.get("heading") or page.get("body") or rows):
        raise _nothing(page, "a closing page with nothing on it")
    lay = _new_layout(ctx, page, ctx.inner_bg)
    slot_spec = _SLOT_SPEC["cta_contact"]
    band_h = int(ctx.H * slot_spec["height_share"])
    at_band = br.gradient_color_at(ctx.inner_bg, band_h / ctx.H)
    lay.photo = _photo_slot(
        "cta_contact", (0, 0, ctx.W, band_h),
        ((0.0, th.brand), (0.42, th.mid), (0.78, th.tint), (1.0, at_band)),
        fade_px=int(band_h * slot_spec["fade_share"]))
    mx = ctx.pt(52)
    width = ctx.W - 2 * mx
    logo_top, logo_h = band_h + ctx.pt(8), ctx.pt(38)   # reserved with or without a logo
    if ctx.logo is not None:
        mark = ctx.logo_for(ctx.pt(170), logo_h, ctx.on_page)
        lw, lh = br.fit_size(mark.size, ctx.pt(170), logo_h)
        lx, ly = (ctx.W - lw) // 2, logo_top + (logo_h - lh) // 2
        ctx.place_logo(lay, (lx, ly, lx + lw, ly + lh), ctx.on_page, mark)
    zone_top = logo_top + logo_h + ctx.pt(16)
    avail = ctx.H - ctx.pt(44) - zone_top

    def build(s: float) -> _Group:
        g = _Group(width=width)
        y = 0
        if page.get("heading"):
            hw = int(width * 0.94)
            m = _measure(ctx, "cta_heading", page["heading"], s, hw, f"{slot}.heading",
                         page.get("highlight"))
            _place(g, m, (width - hw) // 2, 0, width=hw, align="center", color=th.ink,
                   hl_color=th.brand, bg=ctx.on_page)
            y = m.height
        if page.get("body"):
            if y:
                y += ctx.sp(12, s)
            bw = int(width * 0.8)
            m = _measure(ctx, "cta_body", page["body"], s, bw, f"{slot}.body")
            _place(g, m, (width - bw) // 2, y, width=bw, align="center", color=th.ink,
                   bg=ctx.on_page)
            y += m.height
        if rows:
            if y:
                y += ctx.sp(24, s)
            pad_x, pad_y = ctx.spx(30, s), ctx.sp(22, s)
            _f, size, _lh = ctx.type("contact", s)
            icon = int(round(size * 1.15))
            igap = ctx.sz(11, s)
            row_gap = ctx.sp(11, s)
            max_text = width - 2 * pad_x - icon - igap
            measured = [(k, _measure(ctx, "contact_name" if k == "name" else "contact", v, s,
                                     max_text, f"{slot}.contact.{k}")) for k, v in rows]
            inner_w = int(math.ceil(max(m.width for _k, m in measured))) + icon + igap
            panel_w = min(width, max(int(width * 0.6), inner_w + 2 * pad_x))
            panel_h = 2 * pad_y + sum(m.height for _k, m in measured) \
                + row_gap * (len(measured) - 1)
            px = (width - panel_w) // 2
            fill, text = br.readable_on(th.brand, alternate=th.ink)
            pbox = (px, y, px + panel_w, y + panel_h)
            g.ops.append(Op("panel", pbox, {"fill": fill, "radius": ctx.sz(16, s),
                                            "shadow": ctx.shadow()}))
            rx = px + (panel_w - inner_w) // 2
            ry = y + pad_y
            for k, m in measured:
                ibox = (rx, ry + (m.line_h - icon) // 2, rx + icon, ry + (m.line_h - icon) // 2 + icon)
                g.ops.append(Op("icon", ibox, {"icon": k, "color": text}, pbox))
                uri = _contact_uri(k, contact[k])
                tb = _place(g, m, rx + icon + igap, ry, color=text, bg=(fill,), container=pbox,
                            link=uri)
                if uri:
                    g.links.append(((rx, tb.box[1], tb.box[2], tb.box[3]), uri))
                ry += m.height + row_gap
            y += panel_h
        g.height = y
        return g

    fitted = _fit_best(ctx, [build], avail)
    if not fitted:
        raise _fit_error(page, build(_SCALES[-1]), avail)
    s, group = fitted
    _commit(ctx, lay, group, mx, zone_top, avail, s, above=0.42)
    return [lay]


# --------------------------------------------------------------------------- #
# Flyer — one page
# --------------------------------------------------------------------------- #

#: What each variant leads with, then the order of everything else between
#: the headline and the footer (``render_spec.json`` → ``flyer.variants``).
#: ``photo`` is the image card. A block whose plan field is empty is simply
#: not there.
FLYER_ORDER: dict[str, tuple[str, ...]] = {
    variant: tuple(order) for variant, order in br.SPEC["flyer"]["variants"].items()}
#: The blocks a flyer page can set between its headline and its footer.
_FLYER_BLOCKS: frozenset[str] = frozenset({"photo", "details", "bullets", "price"})


def _flyer_title(ctx: _Ctx, page: dict, s: float, width: int) -> _Group:
    """Headline (two-tone, centred) and the optional subhead under it."""
    th = ctx.theme
    g = _Group(width=width)
    m = _measure(ctx, "flyer_headline", page["heading"], s, width, "headline",
                 page.get("highlight"))
    _place(g, m, 0, 0, width=width, align="center", color=th.ink, hl_color=th.brand,
           bg=ctx.on_page)
    y = m.height
    if page.get("subhead"):
        y += ctx.sp(9, s)
        sw = int(width * 0.88)
        sm = _measure(ctx, "flyer_subhead", page["subhead"], s, sw, "subhead")
        _place(g, sm, (width - sw) // 2, y, width=sw, align="center", color=th.ink,
               bg=ctx.on_page)
        y += sm.height
    g.height = y
    return g


def _flyer_details(ctx: _Ctx, page: dict, s: float, width: int, cols: int,
                   stacked: bool = False) -> _Group:
    """The details block (date / time / where …) as one white card.

    Side by side (``cols`` > 1) each detail is its label over its value, with
    a hairline between columns. As a single column it is a list — labels in
    one column, values in the next, on a shared baseline — or, in a narrow
    card (``stacked``), each label over its value with a hairline between."""
    th = ctx.theme
    rows = page["details"]
    g = _Group(width=width)
    panel = _card_panel(ctx, s, width)
    g.ops.append(panel)
    pad = padx = ctx.spx(_CARD_PAD, s)
    inner = width - 2 * padx
    hair = max(1, ctx.pt(0.75))
    rule = br.mix(WHITE, th.brand, 0.2)

    def label(d: dict, w: float) -> Optional[_Measured]:
        return _measure(ctx, "detail_label", d["label"], s, w,
                        f'details[{d["_i"]}].label') if d["label"] else None

    def value(d: dict, w: float) -> Optional[_Measured]:
        return _measure(ctx, "detail_value", d["value"], s, w,
                        f'details[{d["_i"]}].value') if d["value"] else None

    y = pad
    if cols <= 1 and stacked:
        for n, d in enumerate(rows):
            if n:
                y += ctx.sp(7, s)
                g.ops.append(Op("panel", (padx, y, width - padx, y + hair),
                                {"fill": rule, "radius": 0}))
                y += hair + ctx.sp(7, s)
            lm, vm = label(d, inner), value(d, inner)
            if lm:
                _place(g, lm, padx, y, color=th.brand, bg=(WHITE,))
                y += lm.height + (ctx.sz(1, s) if vm else 0)
            if vm:
                _place(g, vm, padx, y, color=th.ink, bg=(WHITE,))
                y += vm.height
    elif cols <= 1:
        lms = [label(d, inner * 0.36) for d in rows]
        label_w = int(math.ceil(max((m.width for m in lms if m), default=0)))
        gap_x = ctx.spx(16, s) if label_w else 0
        vw = inner - label_w - gap_x
        for n, (d, lm) in enumerate(zip(rows, lms)):
            if n:
                y += ctx.sp(8, s)
                g.ops.append(Op("panel", (padx, y, width - padx, y + hair),
                                {"fill": rule, "radius": 0}))
                y += hair + ctx.sp(8, s)
            vm = value(d, vw)
            # The label sits on the baseline of the value's first line.
            drop = 0
            if lm and vm:
                drop = max(0, (vm.line_h + br.cap_height(vm.font)) // 2
                           - (lm.line_h + br.cap_height(lm.font)) // 2)
            if lm:
                _place(g, lm, padx, y + drop, color=th.brand, bg=(WHITE,))
            if vm:
                _place(g, vm, padx + label_w + gap_x, y, color=th.ink, bg=(WHITE,))
            y += max((lm.height + drop) if lm else 0, vm.height if vm else 0)
    else:
        gutx = ctx.spx(22, s)
        cw = (inner - gutx * (cols - 1)) // cols
        for r0 in range(0, len(rows), cols):
            row = rows[r0:r0 + cols]
            if r0:
                y += ctx.sp(13, s)
            lms = [label(d, cw) for d in row]
            vms = [value(d, cw) for d in row]
            lab_h = max((m.height for m in lms if m), default=0)
            val_h = max((m.height for m in vms if m), default=0)
            between = ctx.sz(2, s) if lab_h and val_h else 0
            for ci, (lm, vm) in enumerate(zip(lms, vms)):
                x = padx + ci * (cw + gutx)
                if ci:
                    hx = x - gutx // 2
                    g.ops.append(Op("panel", (hx, y, hx + hair, y + lab_h + between + val_h),
                                    {"fill": rule, "radius": 0}))
                if lm:
                    _place(g, lm, x, y, color=th.brand, bg=(WHITE,))
                if vm:
                    _place(g, vm, x, y + lab_h + between, color=th.ink, bg=(WHITE,))
            y += lab_h + between + val_h
    _set_height(g, panel, y + pad)
    _contain(g, panel)
    return g


def _flyer_bullets(ctx: _Ctx, page: dict, s: float, width: int, cols: int) -> _Group:
    """The benefits as one white card: a tick badge and the text, per bullet."""
    th = ctx.theme
    items = [(j, b) for j, b in enumerate(page["bullets"]) if b]
    g = _Group(width=width)
    panel = _card_panel(ctx, s, width)
    g.ops.append(panel)
    pad = padx = ctx.spx(_CARD_PAD, s)
    inner = width - 2 * padx
    gutx = ctx.spx(20, s)
    cw = (inner - gutx * (cols - 1)) // cols
    _font, size, line_h = ctx.type("flyer_bullet", s)
    d = min(line_h, max(ctx.sz(14, s), int(round(size * 1.2))))
    tx = d + ctx.sz(8, s)
    fill, mark = br.readable_on(th.brand, alternate=th.ink)
    inset = max(1, int(round(d * 0.2)))
    y = pad
    for r0 in range(0, len(items), cols):
        row = items[r0:r0 + cols]
        if r0:
            y += ctx.sp(8, s)
        ms = [_measure(ctx, "flyer_bullet", text, s, cw - tx, f"bullets[{j}]") for j, text in row]
        for ci, m in enumerate(ms):
            x = padx + ci * (cw + gutx)
            by = y + (line_h - d) // 2          # the badge is centred on the first line
            g.ops.append(Op("panel", (x, by, x + d, by + d), {"fill": fill, "radius": d // 2}))
            g.ops.append(Op("icon", (x + inset, by + inset, x + d - inset, by + d - inset),
                            {"icon": "check", "color": mark}))
            _place(g, m, x + tx, y, color=th.ink, bg=(WHITE,))
        y += max(m.height for m in ms)
    _set_height(g, panel, y + pad)
    _contain(g, panel)
    return g


def _flyer_price(ctx: _Ctx, page: dict, s: float, width: int, lead: bool) -> _Group:
    """The price line in the brand's CTA colours: a full-width banner when the
    flyer leads with it, else a pill sized to its words."""
    g = _Group(width=width)
    fill, fill_to, text = ctx.cta_surface()
    if lead:
        kind, ppx, ppy = "price_lead", ctx.spx(24, s), ctx.sp(15, s)
    else:
        kind, ppx, ppy = "price", ctx.sz(18, s), ctx.sz(8, s)
    m = _measure(ctx, kind, page["price_line"], s, width - 2 * ppx, "price_line")
    w = width if lead else min(width, int(math.ceil(m.width)) + 2 * ppx)
    h = m.height + 2 * ppy
    x = (width - w) // 2
    box = (x, 0, x + w, h)
    g.ops.append(Op("panel", box, {"fill": fill, "fill_to": fill_to,
                                   "radius": min(h // 2, ctx.sz(18, s)),
                                   "shadow": ctx.shadow() if lead else None}))
    _place(g, m, x + ppx, ppy, width=w - 2 * ppx, align="center", color=text,
           bg=(fill, fill_to), container=box)
    g.height = h
    return g


def _flyer_footer(ctx: _Ctx, page: dict, s: float, width: int, surface: RGB,
                  ink: RGB) -> _Group:
    """What the flyer ends on, set on the solid brand band: the contact details
    (an icon each, never an invented label) and the call to action as a button
    — its address printed under it, because paper cannot be clicked. With an
    address but no label, the address itself is the button."""
    slot_contact = page.get("contact") or {}
    rows = [(k, slot_contact[k]) for k in CONTACT_KEYS if slot_contact.get(k)]
    cta = page.get("cta") or {}
    label, url = cta.get("label", ""), cta.get("url", "")
    g = _Group(width=width)
    if not rows and not (label or url):
        return g
    two = bool(rows) and bool(label or url)
    gutter = ctx.spx(26, s) if two else 0

    # The button and its address: as wide as they need, up to a share of the band.
    action = _Group()
    if label or url:
        room = int(width * 0.46) if two else width
        uri = _contact_uri("website", url) if url else None
        fill, fill_to, text = ctx.cta_surface()
        if min(br.contrast_ratio(fill, surface),
               br.contrast_ratio(fill_to, surface)) < _CUT["button_visible_contrast"]:
            # The CTA colour would vanish on the brand band: invert it.
            fill = fill_to = ink
            text = br.ensure_contrast(surface, (ink,))
        ppx, ppy = ctx.sz(20, s), ctx.sz(10, s)
        words, slot = (label, "cta.label") if label else (url, "cta.url")
        bm = _measure(ctx, "button", words, s, room - 2 * ppx, slot)
        pw, ph = int(math.ceil(bm.width)) + 2 * ppx, bm.height + 2 * ppy
        um = _measure(ctx, "cta_url", url, s, room, "cta.url") if (label and url) else None
        action.width = max(pw, int(math.ceil(um.width)) if um else 0)
        px = (action.width - pw) // 2
        pbox = (px, 0, px + pw, ph)
        action.ops.append(Op("panel", pbox, {"fill": fill, "fill_to": fill_to,
                                             "radius": min(ph // 2, ctx.sz(20, s))}))
        _place(action, bm, px + ppx, ppy, width=pw - 2 * ppx, align="center", color=text,
               bg=(fill, fill_to), container=pbox, link=uri)
        if uri:
            action.links.append((pbox, uri))
        y = ph
        if um:
            y += ctx.sp(7, s)
            tb = _place(action, um, 0, y, width=action.width, align="center", color=ink,
                        bg=(surface,), link=uri)
            if uri:
                action.links.append((tb.box, uri))
            y += um.height
        action.height = y

    # Contact rows take the width the button leaves.
    left_w = width - gutter - action.width if two else width
    contact = _Group(width=left_w)
    if rows:
        _f, size, _lh = ctx.type("contact", s)
        icon = int(round(size * 1.15))
        igap = ctx.sz(10, s)
        row_gap = ctx.sp(8, s)
        measured = [(k, _measure(ctx, "contact_name" if k == "name" else "contact", v, s,
                                 left_w - icon - igap, f"contact.{k}")) for k, v in rows]
        y = 0
        for n, (k, m) in enumerate(measured):
            if n:
                y += row_gap
            top = y + (m.line_h - icon) // 2
            contact.ops.append(Op("icon", (0, top, icon, top + icon), {"icon": k, "color": ink}))
            uri = _contact_uri(k, slot_contact[k])
            tb = _place(contact, m, icon + igap, y, color=ink, bg=(surface,), link=uri)
            if uri:
                contact.links.append(((0, tb.box[1], tb.box[2], tb.box[3]), uri))
            y += m.height
        contact.height = y
        contact.width = max(op.box[2] for op in contact.ops)

    height = max(contact.height, action.height)
    if two:
        g.add(contact, 0, (height - contact.height) // 2)
        g.add(action, width - action.width, (height - action.height) // 2)
    elif rows:
        g.add(contact, (width - contact.width) // 2, 0)
    else:
        g.add(action, (width - action.width) // 2, 0)
    g.height = height
    return g


def _detail_cols(ctx: _Ctx, page: dict, width: int) -> int:
    """How many details stand side by side: as many as keep every label on one
    line and every value within two (at the normal size) and leave no orphan;
    otherwise they are set as a list."""
    n = len(page["details"])
    options = {1: (1,), 2: (2,), 3: (3,), 4: (2,), 5: (3, 2), 6: (3, 2)}.get(n, (3, 2))
    for cols in options:
        if cols == 1:
            break
        trial = _flyer_details(ctx, page, 1.0, width, cols)
        if not trial.split_words and _compact(trial, _COMPACT["detail_columns"]):
            return cols
    return 1


def _bullet_cols(ctx: _Ctx, page: dict, width: int) -> int:
    """Four or more short benefits are set in two columns; anything else in one."""
    n = sum(1 for b in page["bullets"] if b)
    if n < 4:
        return 1
    trial = _flyer_bullets(ctx, page, 1.0, width, 2)
    return 2 if not trial.split_words and _compact(trial, _COMPACT["bullet_columns"]) else 1


@dataclass
class _FlyerFit:
    """One arrangement of a flyer's blocks at one type scale."""

    scale: float
    title: _Group
    rows: list[tuple[str, Optional[_Group]]]    # ("photo", None) | ("pair", card) | (name, group)
    footer: Optional[_Group]
    gap: int
    foot_h: int
    left: int                # height the copy leaves over (the stacked image card takes it)
    pair_h: int              # height of the image-beside-a-card row (0 when stacked)
    cells: tuple[int, int, int]                 # card width, gutter, image width of that row
    split_words: int


def _t_flyer(page: dict, ctx: _Ctx) -> list[PageLayout]:
    """A one-page flyer: logo and headline on the page's light surface, then
    what the variant leads with, the image card and the rest, and a solid brand
    band at the foot carrying the contact details and the button.

    Two arrangements. STACKED, the image is a full-width card that takes the
    height the copy leaves it. When that would squeeze it to a strip, the image
    instead stands BESIDE the first card of copy, as tall as that card — the
    copy keeps its size and the image keeps a shape worth looking at. Only when
    neither fits is the type set smaller (never below each role's minimum);
    past that the flyer is a :class:`BrochureFitError`."""
    if not page.get("heading"):
        raise BrochurePlanError("The flyer has no headline — add a headline.",
                                page_index=0, slot_key="headline")
    th = ctx.theme
    surface, ink = br.readable_on(th.brand, alternate=th.ink)       # the footer band
    mx = ctx.pt(46)
    width = ctx.W - 2 * mx
    logo_top, logo_h = ctx.pt(30), ctx.pt(40)                       # reserved with or without a logo
    zone_top = logo_top + logo_h + ctx.pt(16)
    present = {"photo": True, "details": bool(page["details"]),
               "bullets": any(page["bullets"]), "price": bool(page["price_line"])}
    names = [n for n in FLYER_ORDER[page["variant"]] if present[n]]
    lead = names[0]
    partner = next((n for n in names if n in ("details", "bullets")), None)
    dcols = _detail_cols(ctx, page, width) if present["details"] else 1
    bcols = _bullet_cols(ctx, page, width) if present["bullets"] else 1
    # The image card's height as a share of the page: the least it may be, what
    # it must have before type is set larger than normal, and the most.
    slot_spec = _SLOT_SPEC["flyer"]
    lo, pref, hi = (int(ctx.H * slot_spec[k]) for k in ("min_share", "preferred_share", "max_share"))
    if len(names) == 1:
        hi = int(ctx.H * slot_spec["max_share_alone"])   # nothing but the image: let it carry the page
    cta = page.get("cta") or {}
    has_footer = bool(page.get("contact")) or bool(cta.get("label") or cta.get("url"))
    ramp = ctx.pt(60) if has_footer else 0

    def block(name: str, s: float, w: int, narrow: bool) -> _Group:
        if name == "details":
            return _flyer_details(ctx, page, s, w, 1 if narrow else dcols, stacked=narrow)
        if name == "bullets":
            return _flyer_bullets(ctx, page, s, w, 1 if narrow else bcols)
        return _flyer_price(ctx, page, s, w, lead == "price")

    def build(s: float, split: bool) -> _FlyerFit:
        title = _flyer_title(ctx, page, s, width)
        footer = _flyer_footer(ctx, page, s, width, surface, ink) if has_footer else None
        gap = ctx.sp(15, s)
        foot_h = (ctx.sp(20, s) + footer.height + ctx.pt(32)) if footer else ctx.pt(36)
        avail = (ctx.H - foot_h - ramp) - zone_top
        gutx = ctx.spx(14, s)
        card_w = int((width - gutx) * slot_spec["beside_card_width_share"])
        photo_w = width - gutx - card_w
        rows: list[tuple[str, Optional[_Group]]] = []
        pair_h = 0
        for name in names:
            if name == "photo":
                if not split:
                    rows.append(("photo", None))
            elif split and name == partner:
                card = block(name, s, card_w, True)
                pair_h = max(card.height, int(photo_w / slot_spec["beside_min_aspect"]))
                rows.append(("pair", card))
            else:
                rows.append((name, block(name, s, width, False)))
        parts = [title, *(g for _n, g in rows if g is not None), *([footer] if footer else [])]
        fixed = title.height + gap * len(rows) + pair_h + sum(
            g.height for n, g in rows if g is not None and n != "pair")
        return _FlyerFit(s, title, rows, footer, gap, foot_h, avail - fixed, pair_h,
                         (card_w, gutx, photo_w), sum(p.split_words for p in parts))

    def first_fit(split: bool) -> Optional[_FlyerFit]:
        for s in _SCALES:
            fit = build(s, split)
            # Stacked, type is set larger than normal only while the image
            # keeps its preferred height. No word is ever cut to enlarge type.
            need = 0 if split else (pref if s > 1.0 else lo)
            if fit.left >= need and not (s > 1.0 and fit.split_words):
                return fit
        return None

    chosen, split = first_fit(False), False
    roomy = chosen is not None and chosen.scale >= 1.0 and min(chosen.left, hi) >= pref
    if partner and not roomy:
        paired = first_fit(True)
        if paired is not None and (chosen is None or paired.scale >= chosen.scale):
            chosen, split = paired, True
    if chosen is None:
        worst = build(_SCALES[-1], bool(partner))
        everything = _Group()
        for part in [worst.title, *(g for _n, g in worst.rows if g is not None),
                     *([worst.footer] if worst.footer else [])]:
            everything.ops.extend(part.ops)
        everything.height = (0 if partner else lo) - worst.left     # how far over the page it runs
        raise _fit_error(page, everything, 0)
    s, gap, foot_h, rows = chosen.scale, chosen.gap, chosen.foot_h, chosen.rows

    photo_h = 0 if split else min(chosen.left, hi)
    spare = chosen.left - photo_h
    extra = min(spare // (len(rows) + 1), int(gap * 1.6))           # open the gaps a little…
    top_off = int((spare - extra * len(rows)) * 0.42)               # …and settle the rest
    foot_top = ctx.H - foot_h

    if chosen.footer:
        # The page eases into the band: no hard line, and nothing is ever set
        # in the ramp itself.
        ramp_top = foot_top - ramp
        background = ((0.0, WHITE), (ramp_top / ctx.H, th.page_tint)) + tuple(
            ((ramp_top + ramp * t) / ctx.H, br.mix(th.page_tint, surface, t * t * (3 - 2 * t)))
            for t in (0.2, 0.4, 0.6, 0.8)) + ((foot_top / ctx.H, surface), (1.0, surface))
    else:
        background = ctx.inner_bg
    lay = _new_layout(ctx, page, background)
    if ctx.logo is not None:
        mark = ctx.logo_for(ctx.pt(180), logo_h, (WHITE, th.page_tint))
        lw, lh = br.fit_size(mark.size, ctx.pt(180), logo_h)
        lx, ly = (ctx.W - lw) // 2, logo_top + (logo_h - lh) // 2
        ctx.place_logo(lay, (lx, ly, lx + lw, ly + lh), (WHITE, th.page_tint), mark)

    def put(group: _Group, x: int, y: int) -> None:
        group.translate(x, y)
        for op in group.ops:
            if op.container is None:
                op.container = lay.safe
        lay.ops.extend(group.ops)
        lay.links.extend(group.links)
        lay.warnings.extend(group.warnings)

    def image_card(box: Box, focus: Optional[Sequence[float]] = None) -> None:
        radius = ctx.sz(14, s)
        border = max(2, ctx.pt(4))
        lay.ops.append(Op("panel", box, {"fill": WHITE, "radius": radius,
                                         "shadow": ctx.shadow()}, lay.safe))
        lay.photo = _photo_slot(
            "flyer", (box[0] + border, box[1] + border, box[2] - border, box[3] - border),
            ((0.0, th.tint), (0.55, th.mid), (1.0, th.brand)),
            radius=max(0, radius - border), over=True, focus=focus)

    y = zone_top + top_off
    put(chosen.title, mx, y)
    y += chosen.title.height
    for name, group in rows:
        y += gap + extra
        if name == "photo":
            image_card((mx, y, mx + width, y + photo_h))
            y += photo_h
        elif name == "pair":
            card_w, gutx, _photo_w = chosen.cells
            _set_height(group, group.ops[0], chosen.pair_h)     # copy stays top-aligned
            put(group, mx, y)
            image_card((mx + card_w + gutx, y, mx + width, y + chosen.pair_h),
                       slot_spec["focus_beside"])
            y += chosen.pair_h
        else:
            put(group, mx, y)
            y += group.height
    if chosen.footer:
        put(chosen.footer, mx, foot_top + ctx.sp(20, s))
    lay.scale = s
    lay.fill = (y - zone_top) / max(1, (foot_top - ramp) - zone_top)
    return [lay]


_TEMPLATES: dict[str, Callable[[dict, _Ctx], list[PageLayout]]] = {
    "cover": _t_cover,
    "card_grid": _t_card_grid,
    "steps": _t_steps,
    "testimonial": _t_testimonial,
    "cta_contact": _t_cta_contact,
    "feature": _t_feature,
    "flyer": _t_flyer,
}


#: Every kind of copy the templates set — each needs a row in the spec's type scale.
_KINDS_DRAWN: frozenset[str] = frozenset({
    "cover_title", "cover_subtitle", "heading", "intro", "card_title", "card_body", "badge",
    "step_title", "step_body", "quote", "author", "role", "cta_heading", "cta_body",
    "contact_name", "contact", "feature_body",
    "flyer_headline", "flyer_subhead", "detail_label", "detail_value", "flyer_bullet",
    "price_lead", "price", "button", "cta_url"})
#: The geometry each template's own image slot must state in the spec.
_SLOT_KEYS: dict[str, tuple[str, ...]] = {
    "cover": ("top_share", "fade_share"),
    "cta_contact": ("height_share", "fade_share"),
    "flyer": ("min_share", "preferred_share", "max_share", "max_share_alone",
              "beside_min_aspect", "beside_card_width_share", "focus_beside"),
}
#: The column rules the fit pass reads from ``fit.compact``.
_COMPACT_RULES: tuple[str, ...] = ("card_columns", "step_columns", "detail_columns", "bullet_columns")


def check_spec(spec: dict, where: str = "render_spec.json") -> None:
    """The half of the spec's validation only the templates can do: every
    template has an image-slot entry (and no entry names a template that does
    not exist), a template that draws an image states its geometry, every
    flyer variant orders blocks that exist — with the image exactly once —
    every kind of copy a template sets has a type size, and every column rule
    is there. Run when this module is imported, so a spec that disagrees with
    the code fails with a :class:`brochure_render.SpecError`, not at render."""
    def fail(path: str, problem: str) -> None:
        raise br.SpecError(f"{where}: {path} {problem}")

    slots = br.spec_table(spec["photo_slots"])
    for template in sorted(set(_TEMPLATES) - set(slots)):
        fail(f"photo_slots.{template}", "is missing: state the template's image slot, or null for none")
    for template in sorted(set(slots) - set(_TEMPLATES)):
        fail(f"photo_slots.{template}", f"names a template that does not exist (templates: "
                                        f"{', '.join(sorted(_TEMPLATES))})")
    for template, keys in _SLOT_KEYS.items():
        slot = slots[template]
        if slot is None:
            fail(f"photo_slots.{template}", "is null, but this template always draws an image slot")
        for key in keys:
            if key not in slot:
                fail(f"photo_slots.{template}.{key}", "is missing")
    for template, slot in slots.items():
        if slot is not None and template not in _SLOT_KEYS:
            fail(f"photo_slots.{template}", "states an image slot, but this template draws none")
    for variant, order in spec["flyer"]["variants"].items():
        for block in order:
            if block not in _FLYER_BLOCKS:
                fail(f"flyer.variants.{variant}", f"names a block that does not exist ({block!r}; "
                                                  f"blocks: {', '.join(sorted(_FLYER_BLOCKS))})")
        if list(order).count("photo") != 1:
            fail(f"flyer.variants.{variant}", "must place the image ('photo') exactly once")
    kinds = br.spec_table(spec["type_scale"])
    for kind in sorted(_KINDS_DRAWN - set(kinds)):
        fail(f"type_scale.{kind}", "is missing: the templates set copy of this kind")
    for rule in _COMPACT_RULES:
        if rule not in spec["fit"]["compact"]:
            fail(f"fit.compact.{rule}", "is missing")


check_spec(br.SPEC)


def _too_many(count: int) -> BrochurePlanError:
    return BrochurePlanError(
        f"This brochure's copy needs {count} pages; the most it can have is {MAX_PAGES}. "
        f"Shorten the copy or remove a page.")


# --------------------------------------------------------------------------- #
# Step 2 — public layout + fit check
# --------------------------------------------------------------------------- #

def layout_brochure(pages: Sequence[dict], *, spec: br.PageSpec, palette: Optional[dict],
                    font_loader: br.FontLoader, logo: object = None) -> list[PageLayout]:
    """Lay out composed ``pages`` — a brochure's (:func:`compose_brochure`) or a
    flyer's one (:func:`compose_flyer`) — on ``spec``.

    ``font_loader(size_px, role)`` returns the brand's font for a role
    ("heading" | "strong" | "body"). ``logo`` is the brand logo (bytes or an
    image), a list of its variants (the kit's own choice first — each place a
    logo goes then gets the variant that suits it, see ``_Ctx.logo_for``) or
    ``None``; it is drawn where the layout reserves room for it and never
    changes where anything else goes.

    Returns one :class:`PageLayout` per rendered page — more than ``pages``
    when content continued onto further pages. Raises
    :class:`BrochurePlanError` (a page with nothing to show, too many pages) or
    :class:`BrochureFitError` (copy that cannot fit at the minimum size)."""
    variants = logo if isinstance(logo, (list, tuple)) else [logo]
    ctx = _Ctx(spec, Theme.from_palette(palette), font_loader,
               [im for im in (br.load_logo(item) for item in variants) if im is not None])
    layouts: list[PageLayout] = []
    for page in pages:
        layouts.extend(_TEMPLATES[page["template"]](page, ctx))
        if len(layouts) > MAX_PAGES:
            raise _too_many(len(layouts))
    return layouts


def _slot_rows(spec: br.PageSpec, blocks: Sequence[TextBlock], *, overflow_slot: str = "",
               chars_over: int = 0) -> list[dict]:
    """Per-slot fit facts from placed text (several blocks of one slot merge)."""
    by_slot: dict[str, dict] = {}
    for tb in blocks:
        if tb.slot.endswith(".number"):       # step numerals are not plan copy
            continue
        status = "overflow" if tb.slot == overflow_slot else ("shrunk" if tb.shrunk else "fits")
        row = by_slot.get(tb.slot)
        if row is None:
            by_slot[tb.slot] = {
                "slot": tb.slot, "status": status, "chars": len(tb.text),
                "chars_over": chars_over if status == "overflow" else 0,
                "size_pt": round(tb.size / spec.scale, 1),
                "normal_pt": round(TYPE[tb.kind][1] * spec.width_pt / 612.0, 1),
                "min_pt": round(TYPE[tb.kind][2], 1),
            }
        else:
            row["chars"] += len(tb.text)
            if status == "overflow" or (status == "shrunk" and row["status"] == "fits"):
                row["status"] = status
    return list(by_slot.values())


def fit_report(pages: Sequence[dict], *, spec: br.PageSpec, palette: Optional[dict],
               font_loader: br.FontLoader) -> dict:
    """Does the copy fit? Pure: measures text, requests nothing.

    For every rendered page, and every piece of plan copy on it, says whether
    it ``fits`` at the normal size, fits only ``shrunk``, or is an ``overflow``
    that cannot fit even at the minimum size (with roughly how many characters
    over). ``ok`` is ``False`` when anything cannot be rendered; ``errors``
    then names each page and slot with a message for the user.

    The result does not depend on the logo or on any photo."""
    ctx = _Ctx(spec, Theme.from_palette(palette), font_loader, None)
    out: list[dict] = []
    errors: list[dict] = []

    def _entry(page: dict, status: str, slots: list[dict], *, scale: Optional[float] = None,
               continued: bool = False) -> dict:
        return {"index": len(out) + 1, "plan_index": page.get("_index", 0),
                "plan_slot": page.get("_slot", ""), "template": page.get("template", ""),
                "title": br.normalise(page.get("heading") or ""), "status": status,
                "scale": scale, "continued": continued, "slots": slots}

    for page in pages:
        try:
            laid = _TEMPLATES[page["template"]](page, ctx)
        except BrochureFitError as exc:
            out.append(_entry(page, "overflow", _slot_rows(
                spec, exc.blocks, overflow_slot=exc.slot, chars_over=exc.chars_over)))
            errors.append({"page": len(out), "plan_slot": exc.plan_slot, "slot": exc.slot,
                           "chars_over": exc.chars_over, "message": str(exc)})
            continue
        except BrochurePlanError as exc:
            out.append(_entry(page, "invalid", []))
            errors.append({"page": len(out), "plan_slot": page.get("_slot", ""), "slot": "",
                           "chars_over": 0, "message": str(exc)})
            continue
        for lay in laid:
            slots = _slot_rows(spec, lay.texts)
            status = "shrunk" if any(r["status"] == "shrunk" for r in slots) else "fits"
            out.append(_entry(page, status, slots, scale=lay.scale, continued=lay.continued))
    if len(out) > MAX_PAGES:
        errors.append({"page": len(out), "plan_slot": "", "slot": "", "chars_over": 0,
                       "message": str(_too_many(len(out)))})
    return {"ok": not errors, "page_size": spec.name, "dpi": spec.dpi,
            "size_pt": [spec.width_pt, spec.height_pt], "pages": out, "errors": errors}


# --------------------------------------------------------------------------- #
# Step 3 — paint
# --------------------------------------------------------------------------- #

def render_layout(layout: PageLayout, *, photo: object = None,
                  subject: Optional[Sequence[float]] = None,
                  draw_text: bool = True) -> Image.Image:
    """Paint one page. ``photo`` (bytes or an image) fills the page's photo
    slot when it has one; without it — or if it cannot be decoded — the slot
    shows the brand ramp. ``subject`` says where the picture is inside a
    pipeline image (``brochure_render.subject_extent``): the slot is then
    filled with the subject, and no foundation is left as a wash between it
    and the page. ``draw_text=False`` paints everything except the type (what
    is *under* the text — used to audit contrast)."""
    canvas = br.gradient_image(layout.spec.size, layout.background)
    slot = layout.photo

    def paint_image() -> None:
        img = br.decode_image(photo)
        if img is not None:
            br.paste_photo(canvas, slot.box, img, fade_edge=slot.fade_edge, fade_px=slot.fade_px,
                           radius=slot.radius, focus=slot.focus, subject=subject,
                           max_zoom=slot.max_zoom)
        else:
            br.fill_gradient(canvas, slot.box, slot.fallback, radius=slot.radius)

    if slot is not None and not slot.over:
        paint_image()
    # Every shadow first, then every surface: a card's shadow may fall on the
    # page, never across the face of the card beside it.
    for op in layout.ops:
        if op.kind == "panel" and op.args.get("shadow"):
            br.draw_shadow(canvas, op.box, op.args.get("radius", 0), *op.args["shadow"])
    for op in layout.ops:
        if op.kind == "panel":
            br.draw_panel(canvas, op.box, **{k: v for k, v in op.args.items() if k != "shadow"})
        elif op.kind == "icon":
            br.draw_icon(canvas, op.args["icon"], op.box, op.args["color"])
        elif op.kind == "logo":
            br.paste_logo(canvas, op.args["image"], op.box)
        elif op.kind == "text" and draw_text:
            block: TextBlock = op.args["block"]
            for line in block.lines:
                br.draw_text_line(canvas, line.x, line.baseline, line.runs, block.font)
    if slot is not None and slot.over:
        paint_image()          # an image in a frame goes on top of its frame
    return canvas
