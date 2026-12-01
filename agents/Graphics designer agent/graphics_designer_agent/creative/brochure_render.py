# creative/brochure_render.py
"""Brochure render primitives — page sizes, colour maths, text measurement and
the shapes a brochure page is drawn from.

Pure Pillow: no BrandPack, no image provider, no I/O beyond reading its own
data file once at import (``render_spec.json`` — paper, output, cut-offs, the
type scale; see :data:`SPEC`). Callers pass resolved RGB colours, already-loaded
fonts and (optionally) a photo as bytes, so every helper is deterministic and
unit-testable offline. ``brochure_layout`` decides WHERE
things go; this module only measures and paints.

Pages are RASTER: each page is painted at ``PRINT_DPI`` and later embedded in
the PDF as one image. The text is not live vector type.
"""

from __future__ import annotations

import io
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

RGB = tuple[int, int, int]
Box = tuple[int, int, int, int]
Stops = Sequence[tuple[float, RGB]]
#: ``font_loader(size_px, role)`` — role is "heading" | "strong" | "body".
FontLoader = Callable[[int, Optional[str]], ImageFont.FreeTypeFont]

WHITE: RGB = (255, 255, 255)
BLACK: RGB = (0, 0, 0)


class SpecError(RuntimeError):
    """A renderer data file is missing something or contradicts itself. Raised
    when the module is imported — a bad spec never surfaces as a ``KeyError``
    half-way through painting a page."""


def parse_hex(value: object) -> Optional[RGB]:
    """``"#RRGGBB"`` / ``"#RGB"`` (or an ``(r, g, b)`` triple) → RGB, or
    ``None`` when ``value`` is not a colour."""
    if isinstance(value, (tuple, list)) and len(value) == 3:
        try:
            return (int(value[0]), int(value[1]), int(value[2]))
        except (TypeError, ValueError):
            return None
    v = str(value or "").strip().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if len(v) != 6:
        return None
    try:
        return (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    except ValueError:
        return None


def spec_table(section: dict) -> dict:
    """A spec section without its ``_about`` note."""
    return {key: value for key, value in section.items() if not str(key).startswith("_")}


#: The sections ``render_spec.json`` must have.
_SPEC_SECTIONS = ("output", "page_sizes", "default_page_size", "documents", "image_sources",
                  "photo_slots", "flyer", "fit", "thresholds", "style", "neutral_palette",
                  "type_scale", "logo")
_FONT_ROLES = ("heading", "strong", "body")


def validate_spec(spec: object, where: str = "render_spec.json") -> dict:
    """Check ``spec`` is complete and agrees with itself; return it.

    Everything that can be checked without the templates is checked here:
    required keys, types and ranges, and every cross-reference inside the file
    (a slot's source exists, a document's page size exists, a column rule names
    a kind of copy that has a type size, …). What only the code can answer —
    that every template and block the spec names exists — is checked by
    ``brochure_layout`` and ``document_builder`` when THEY are imported.
    A fault is a :class:`SpecError` naming the file, the path and what is wrong."""

    def fail(path: str, problem: str) -> None:
        raise SpecError(f"{where}: {path} {problem}")

    def section(parent: object, path: str, key: str) -> dict:
        value = need(parent, path, key)
        if not isinstance(value, dict):
            fail(f"{path}.{key}".lstrip("."), "must be an object")
        return value

    def need(parent: object, path: str, key: str) -> object:
        if not isinstance(parent, dict) or key not in parent:
            fail(f"{path}.{key}".lstrip("."), "is missing")
        return parent[key]

    def number(parent: object, path: str, key: str, *, lo: Optional[float] = None,
               hi: Optional[float] = None, whole: bool = False) -> float:
        value = need(parent, path, key)
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok and whole:
            ok = float(value).is_integer()
        if not ok or (lo is not None and value < lo) or (hi is not None and value > hi):
            bounds = "" if lo is None and hi is None else (
                f" between {lo} and {hi}" if lo is not None and hi is not None
                else f" of at least {lo}" if lo is not None else f" of at most {hi}")
            fail(f"{path}.{key}".lstrip("."), f"must be a {'whole ' if whole else ''}number{bounds} "
                                              f"(it is {value!r})")
        return float(value)

    def numbers(parent: object, path: str, key: str) -> list[float]:
        value = need(parent, path, key)
        if not isinstance(value, list) or not value or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in value):
            fail(f"{path}.{key}".lstrip("."), "must be a non-empty list of positive numbers")
        return [float(v) for v in value]

    def point(value: object, path: str) -> None:
        if not (isinstance(value, list) and len(value) == 2 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and 0.0 <= v <= 1.0
                for v in value)):
            fail(path, f"must be [x, y] with both between 0 and 1 (it is {value!r})")

    if not isinstance(spec, dict):
        raise SpecError(f"{where}: the file must hold one object")
    for key in _SPEC_SECTIONS:
        need(spec, "", key)

    out = section(spec, "", "output")
    number(out, "output", "print_dpi", lo=36, whole=True)
    number(out, "output", "pdf_jpeg_quality", lo=1, hi=100, whole=True)
    number(out, "output", "preview_jpeg_quality", lo=1, hi=100, whole=True)
    number(out, "output", "preview_max_width_px", lo=100, whole=True)

    sizes = spec_table(section(spec, "", "page_sizes"))
    if not sizes:
        fail("page_sizes", "names no page")
    for name, size in sizes.items():
        if not (isinstance(size, list) and len(size) == 2 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in size)):
            fail(f"page_sizes.{name}", f"must be [width, height] in points (it is {size!r})")
    if spec["default_page_size"] not in sizes:
        fail("default_page_size", f"names a page that page_sizes does not have "
                                  f"({spec['default_page_size']!r})")

    sources = spec_table(section(spec, "", "image_sources"))
    if not sources:
        fail("image_sources", "names no source")
    for name, source in sources.items():
        stages = source.get("stages") if isinstance(source, dict) else None
        if not isinstance(stages, list) or stages != list(range(1, len(stages) + 1)):
            fail(f"image_sources.{name}.stages", f"must run 1, 2, ... with no gap (it is {stages!r}): "
                                                 "a later stage is built on the earlier ones")

    for kind, doc in spec_table(section(spec, "", "documents")).items():
        path = f"documents.{kind}"
        if not isinstance(doc, dict):
            fail(path, "must be an object")
        if need(doc, path, "default_page_size") not in sizes:
            fail(f"{path}.default_page_size", f"names a page that page_sizes does not have "
                                              f"({doc['default_page_size']!r})")
        number(doc, path, "max_pages", lo=1, whole=True)
        number(doc, path, "image_calls", lo=0, whole=True)

    types = spec_table(section(spec, "", "type_scale"))
    if not types:
        fail("type_scale", "names no kind of copy")
    for kind, row in types.items():
        path = f"type_scale.{kind}"
        if not isinstance(row, dict):
            fail(path, "must be an object")
        if need(row, path, "role") not in _FONT_ROLES:
            fail(f"{path}.role", f"must be one of {', '.join(_FONT_ROLES)} (it is {row['role']!r})")
        low = number(row, path, "min_pt", lo=1)
        normal = number(row, path, "normal_pt", lo=1)
        high = number(row, path, "max_pt", lo=1)
        if not low <= normal <= high:
            fail(path, f"needs min_pt <= normal_pt <= max_pt (they are {low}, {normal}, {high})")
        number(row, path, "line_height", lo=1.0, hi=3.0)

    slots = spec_table(section(spec, "", "photo_slots"))
    seen_ids: dict[str, str] = {}
    for template, slot in slots.items():
        path = f"photo_slots.{template}"
        if slot is None:
            continue
        if not isinstance(slot, dict):
            fail(path, "must be an object, or null for a template with no image")
        for key in ("id", "kind"):
            if not isinstance(need(slot, path, key), str) or not slot[key]:
                fail(f"{path}.{key}", "must be a name")
        if need(slot, path, "source") not in sources:
            fail(f"{path}.source", f"names an image source that image_sources does not have "
                                   f"({slot['source']!r})")
        if slot["id"] in seen_ids:
            fail(f"{path}.id", f"repeats the id of photo_slots.{seen_ids[slot['id']]} ({slot['id']!r})")
        seen_ids[slot["id"]] = template
        point(need(slot, path, "focus"), f"{path}.focus")
        if "focus_beside" in slot:
            point(slot["focus_beside"], f"{path}.focus_beside")
        if slot.get("placement") is not None and not isinstance(slot["placement"], str):
            fail(f"{path}.placement", "must be a placement name or null")
        if "framing" in slot and not isinstance(slot["framing"], str):
            fail(f"{path}.framing", "must be text")
        if "max_zoom" in slot:
            number(slot, path, "max_zoom", lo=1.0, hi=4.0)
        for key in slot:
            if key.endswith("_share"):
                number(slot, path, key, lo=0.01, hi=1.0)
            elif key.endswith("_aspect"):
                number(slot, path, key, lo=0.1)

    variants = need(section(spec, "", "flyer"), "flyer", "variants")
    if not isinstance(variants, dict) or not variants:
        fail("flyer.variants", "must name at least one variant")
    for variant, order in variants.items():
        path = f"flyer.variants.{variant}"
        if not (isinstance(order, list) and order and all(isinstance(b, str) and b for b in order)):
            fail(path, "must be a list of block names")
        if len(set(order)) != len(order):
            fail(path, f"names a block twice ({order!r})")

    fit = section(spec, "", "fit")
    scales = numbers(fit, "fit", "scales")
    if scales != sorted(set(scales), reverse=True) or 1.0 not in scales:
        fail("fit.scales", "must be distinct, largest first, and include 1.0 (the normal size)")
    number(fit, "fit", "cover_max_scale", lo=min(scales))
    numbers(fit, "fit", "pull_quote_scales")
    for key in ("rooms", "talls"):
        steps = numbers(fit, "fit", key)
        if steps != sorted(set(steps)) or steps[0] != 1.0:
            fail(f"fit.{key}", "must start at 1.0 and rise")
    number(fit, "fit", "tall_fill", lo=0.01, hi=1.0)
    number(fit, "fit", "light_fill", lo=0.0, hi=1.0)
    number(fit, "fit", "prefer_first_from", lo=min(scales))
    number(fit, "fit", "steps_side_by_side_max", lo=1, whole=True)
    for rule, limits in spec_table(section(fit, "fit", "compact")).items():
        path = f"fit.compact.{rule}"
        if not isinstance(limits, dict) or not limits:
            fail(path, "must map kinds of copy to a number of lines")
        for kind in limits:
            if kind not in types:
                fail(f"{path}.{kind}", "names a kind of copy that type_scale does not have")
            number(limits, path, kind, lo=1, whole=True)

    cuts = section(spec, "", "thresholds")
    number(cuts, "thresholds", "min_contrast", lo=1.0, hi=21.0)
    number(cuts, "thresholds", "logo_visible_contrast", lo=1.0, hi=21.0)
    number(cuts, "thresholds", "button_visible_contrast", lo=1.0, hi=21.0)
    number(cuts, "thresholds", "page_tint_luminance", lo=0.0, hi=1.0)
    number(cuts, "thresholds", "light_stop_luminance", lo=0.0, hi=1.0)
    number(cuts, "thresholds", "subject_difference", lo=1, hi=255)
    number(cuts, "thresholds", "subject_min_share", lo=0.0, hi=1.0)
    number(cuts, "thresholds", "subject_full_share", lo=0.0, hi=1.0)
    number(cuts, "thresholds", "subject_full_width_share", lo=0.0, hi=1.0)

    logo = section(spec, "", "logo")
    number(logo, "logo", "wordmark_min_aspect", lo=1.0)
    number(logo, "logo", "max_variants", lo=1, whole=True)
    number(logo, "logo", "flat_background_luminance", lo=0.0, hi=1.0)
    number(logo, "logo", "flat_background_tolerance", lo=0, hi=255)
    number(logo, "logo", "flat_background_border_share", lo=0.5, hi=1.0)

    style = section(spec, "", "style")
    number(style, "style", "shadow_opacity", lo=0.0, hi=1.0)
    number(style, "style", "card_padding_pt", lo=1)
    if parse_hex(need(style, "style", "shadow_color")) is None:
        fail("style.shadow_color", f"is not a colour ({style['shadow_color']!r})")

    neutral = section(spec, "", "neutral_palette")
    ramp = need(neutral, "neutral_palette", "gradient")
    if not (isinstance(ramp, list) and len(ramp) >= 2 and all(parse_hex(c) is not None for c in ramp)):
        fail("neutral_palette.gradient", "must be at least two colours, light to deep")
    if parse_hex(need(neutral, "neutral_palette", "text")) is None:
        fail("neutral_palette.text", f"is not a colour ({neutral['text']!r})")
    return spec


def load_spec() -> dict:
    """The renderer's data — paper, output, image slots, the fit pass's steps
    and cut-offs, the type scale, the neutral palette — from
    ``render_spec.json`` beside this module, validated (:func:`validate_spec`).
    Tables and thresholds live there, not in the code that uses them."""
    path = Path(__file__).with_name("render_spec.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SpecError(f"{path.name}: cannot be read as JSON ({exc})") from exc
    return validate_spec(data, path.name)


#: Read and validated once at import; ``brochure_layout`` and
#: ``document_builder`` read it too.
SPEC: dict = load_spec()

#: WCAG AA for body text. Every text/background pair the layout produces meets it.
MIN_CONTRAST: float = float(SPEC["thresholds"]["min_contrast"])

#: The ink of the spec's neutral palette — what text is set in, and what stands
#: in for a colour value that cannot be read, when a kit gives none. Never a
#: brand's colour.
NEUTRAL_INK: RGB = parse_hex(SPEC["neutral_palette"]["text"])       # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# Page sizes
# --------------------------------------------------------------------------- #

#: Pixels per inch every page is painted at.
PRINT_DPI: int = int(SPEC["output"]["print_dpi"])

#: Trim sizes in PDF points (1/72 in). ``legacy`` is the 4:5 page this rail
#: always produced; it stays the default so a caller that passes nothing gets
#: the same page shape as before.
PAGE_SIZES: dict[str, tuple[float, float]] = {
    name: (float(size[0]), float(size[1])) for name, size in spec_table(SPEC["page_sizes"]).items()}
DEFAULT_PAGE_SIZE: str = SPEC["default_page_size"]


@dataclass(frozen=True)
class PageSpec:
    """One page size at one resolution. ``size`` is the raster in pixels."""

    name: str
    width_pt: float
    height_pt: float
    dpi: int = PRINT_DPI

    @property
    def scale(self) -> float:
        """Pixels per PDF point."""
        return self.dpi / 72.0

    @property
    def size(self) -> tuple[int, int]:
        return (int(round(self.width_pt * self.scale)), int(round(self.height_pt * self.scale)))


def page_spec(name: Optional[str] = None, *, dpi: int = PRINT_DPI) -> PageSpec:
    """The :class:`PageSpec` for a size name (``None`` → the legacy 4:5 page).
    An unknown name is a ``ValueError`` naming the sizes that exist."""
    if name is None or name == "":
        key = DEFAULT_PAGE_SIZE
    elif isinstance(name, str):
        key = name.strip().lower()
    else:
        key = None
    if key not in PAGE_SIZES:
        raise ValueError(
            f"Unknown brochure page size {name!r} — use one of: {', '.join(sorted(PAGE_SIZES))}.")
    w, h = PAGE_SIZES[key]
    return PageSpec(key, w, h, int(dpi))


# --------------------------------------------------------------------------- #
# Colour
# --------------------------------------------------------------------------- #

def hex_to_rgb(value: object, default: Optional[RGB] = None) -> RGB:
    """A colour value → RGB. A value that is not a colour becomes ``default``
    — by default the spec's neutral ink, never a colour of any brand."""
    rgb = parse_hex(value)
    if rgb is not None:
        return rgb
    return NEUTRAL_INK if default is None else default


def mix(a: RGB, b: RGB, t: float) -> RGB:
    """``a`` moved ``t`` of the way to ``b`` (sRGB, component-wise)."""
    t = max(0.0, min(1.0, t))
    return (round(a[0] + (b[0] - a[0]) * t),
            round(a[1] + (b[1] - a[1]) * t),
            round(a[2] + (b[2] - a[2]) * t))


def relative_luminance(rgb: RGB) -> float:
    """WCAG relative luminance. sRGB is NOT linear: mid grey (128) is ~0.22,
    not 0.5 — which is why "looks about half as bright" tells you nothing
    about contrast."""
    def _lin(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast_ratio(a: RGB, b: RGB) -> float:
    la, lb = relative_luminance(a), relative_luminance(b)
    hi, lo = (la, lb) if la >= lb else (lb, la)
    return (hi + 0.05) / (lo + 0.05)


def worst_contrast(fg: RGB, backgrounds: Sequence[RGB]) -> float:
    """The lowest contrast ``fg`` has against any of ``backgrounds``."""
    return min(contrast_ratio(fg, bg) for bg in backgrounds) if backgrounds else 21.0


def ensure_contrast(fg: RGB, backgrounds: Sequence[RGB], minimum: float = MIN_CONTRAST) -> RGB:
    """``fg`` if it already reads against every background, else ``fg`` pushed
    toward black or white — the smallest push that reaches ``minimum`` — so the
    hue survives where it can. If neither direction gets there (a background
    that spans dark and light) the better of pure black / pure white is
    returned; the caller checks :func:`worst_contrast` and adds a plate."""
    if worst_contrast(fg, backgrounds) >= minimum:
        return fg
    best: Optional[tuple[float, RGB]] = None
    for target in (BLACK, WHITE):
        for step in range(1, 21):
            t = step / 20.0
            cand = mix(fg, target, t)
            if worst_contrast(cand, backgrounds) >= minimum:
                if best is None or t < best[0]:
                    best = (t, cand)
                break
    if best is not None:
        return best[1]
    return max((BLACK, WHITE), key=lambda c: worst_contrast(c, backgrounds))


def readable_on(fill: RGB, *, prefer: RGB = WHITE, alternate: Optional[RGB] = None,
                minimum: float = MIN_CONTRAST) -> tuple[RGB, RGB]:
    """``(fill, text)`` for text on a solid fill: the fill untouched with
    whichever of ``prefer`` / ``alternate`` reads on it; only when neither does
    (a narrow band of mid-luminance fills) is the fill darkened until
    ``prefer`` reads."""
    for text in (prefer, NEUTRAL_INK if alternate is None else alternate):
        if contrast_ratio(text, fill) >= minimum:
            return fill, text
    for step in range(1, 21):
        cand = mix(fill, BLACK, step / 20.0)
        if contrast_ratio(prefer, cand) >= minimum:
            return cand, prefer
    return BLACK, WHITE


def gradient_color_at(stops: Stops, t: float) -> RGB:
    """Colour of a multi-stop gradient at ``t`` in [0, 1]."""
    t = max(0.0, min(1.0, t))
    prev_pos, prev_col = stops[0]
    if t <= prev_pos:
        return prev_col
    for pos, col in stops[1:]:
        if t <= pos:
            span = (pos - prev_pos) or 1.0
            return mix(prev_col, col, (t - prev_pos) / span)
        prev_pos, prev_col = pos, col
    return prev_col


# --------------------------------------------------------------------------- #
# Text measurement
# --------------------------------------------------------------------------- #

#: Characters a long token (a URL, an e-mail address) may be broken AFTER.
BREAK_AFTER = "/-_.@?&=:"


def normalise(text: object) -> str:
    """Collapse all whitespace runs to single spaces."""
    return " ".join(str(text or "").split())


def cap_height(font) -> int:
    """Height of a capital letter above the baseline, in pixels."""
    try:
        return max(1, -int(font.getbbox("H", anchor="ls")[1]))
    except Exception:  # noqa: BLE001 - bitmap fallback fonts have no anchors
        return max(1, int(getattr(font, "size", 10) * 0.7))


Measure = Callable[[str], float]


def _break_token(measure: Measure, text: str, start: int, end: int,
                 max_w: float) -> list[tuple[int, int]]:
    """Split one token that is wider than the line into pieces that fit,
    preferring to break after ``/ - _ . @`` and falling back to any character."""
    out: list[tuple[int, int]] = []
    s = start
    while s < end:
        # Longest prefix that fits (at least one character), by bisection.
        lo, hi = s + 1, end
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if measure(text[s:mid]) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        e = lo
        if e < end:
            for k in range(e, s + 1, -1):
                if text[k - 1] in BREAK_AFTER:
                    e = k
                    break
        out.append((s, e))
        s = e
    return out


def wrap_spans(font, text: object, max_w: float,
               measure: Optional[Measure] = None) -> tuple[str, list[tuple[int, int]]]:
    """Word-wrap ``text`` to ``max_w`` pixels.

    Returns the whitespace-normalised string and one ``(start, end)`` character
    span per line, so a caller can map a highlighted phrase onto the lines it
    lands on even when it wraps. A token wider than the line (a long URL) is
    broken rather than left to run off the edge.

    ``measure`` (text → width in pixels) lets a caller that wraps the same
    words many times supply a cached ``font.getlength``. Lines are built from
    per-word widths and each finished line is then measured whole, so no line
    is ever wider than ``max_w`` — kerning across a space included."""
    measure = measure or font.getlength
    norm = normalise(text)
    spans: list[tuple[int, int]] = []
    if not norm:
        return norm, spans
    max_w = max(1.0, float(max_w))
    space = measure(" ")
    cur: Optional[tuple[int, int]] = None
    cur_w = 0.0
    for m in re.finditer(r"\S+", norm):
        ws, we = m.start(), m.end()
        word_w = measure(norm[ws:we])
        if cur is not None:
            trial_w = cur_w + space + word_w
            # Near the limit the per-word sum is not trusted: measure the line.
            if trial_w <= max_w * 0.97 or (trial_w <= max_w * 1.03
                                           and measure(norm[cur[0]:we]) <= max_w):
                cur, cur_w = (cur[0], we), trial_w
                continue
            spans.append(cur)
            cur = None
        if word_w <= max_w:
            cur, cur_w = (ws, we), word_w
            continue
        pieces = _break_token(measure, norm, ws, we, max_w)
        spans.extend(pieces[:-1])
        cur = pieces[-1]
        cur_w = measure(norm[cur[0]:cur[1]])
    if cur:
        spans.append(cur)
    return norm, spans


def wrap_text(font, text: object, max_w: float) -> list[str]:
    norm, spans = wrap_spans(font, text, max_w)
    return [norm[s:e] for s, e in spans]


# --------------------------------------------------------------------------- #
# Painting
# --------------------------------------------------------------------------- #

def gradient_image(size: tuple[int, int], stops: Stops) -> Image.Image:
    """A vertical multi-stop gradient, top to bottom."""
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    column = Image.new("RGB", (1, h))
    px = column.load()
    for y in range(h):
        px[0, y] = gradient_color_at(stops, y / max(1, h - 1))
    return column.resize((w, h), Image.NEAREST)


def fill_gradient(canvas: Image.Image, box: Box, stops: Stops, *, radius: int = 0) -> None:
    """A vertical gradient in ``box``; ``radius`` rounds its corners."""
    x0, y0, x1, y1 = (int(v) for v in box)
    if x1 <= x0 or y1 <= y0:
        return
    img = gradient_image((x1 - x0, y1 - y0), stops)
    if radius > 0:
        canvas.paste(img, (x0, y0), _rounded_mask(x1 - x0, y1 - y0, radius))
    else:
        canvas.paste(img, (x0, y0))


def decode_image(data: object) -> Optional[Image.Image]:
    """Bytes (or an already-open image) → RGB image; ``None`` if undecodable."""
    if data is None:
        return None
    if isinstance(data, Image.Image):
        return data.convert("RGB")
    try:
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:  # noqa: BLE001 - an undecodable photo is "no photo"
        return None


def cover_crop(im: Image.Image, size: tuple[int, int],
               focus: tuple[float, float] = (0.5, 0.5)) -> Image.Image:
    """Scale-to-fill then crop (CSS ``object-fit: cover``). ``focus`` is the
    point of the image kept in view when one dimension has to be cut —
    ``(0.5, 0.5)`` is a centre crop, ``(0.5, 0.35)`` keeps the upper part."""
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    scale = max(w / im.width, h / im.height)
    im = im.resize((max(w, round(im.width * scale)), max(h, round(im.height * scale))),
                   Image.LANCZOS)
    fx, fy = (max(0.0, min(1.0, float(v))) for v in focus)
    x0 = int(round((im.width - w) * fx))
    y0 = int(round((im.height - h) * fy))
    return im.crop((x0, y0, x0 + w, y0 + h))


def subject_extent(foundation: object, image: object) -> Optional[tuple[float, float, float, float]]:
    """Where the SUBJECT of a pipeline image is, as ``(x0, y0, x1, y1)`` in
    0..1 of the frame: the part of the stage-2 ``image`` that differs from the
    stage-1 ``foundation`` it was composited on. The pipeline's stage 2 always
    keeps the foundation around its subject, so this is what tells a slot which
    part of the image is picture and which is only the brand background.

    ``None`` when it cannot be told: an image that is not the foundation's
    shape, no difference to speak of, or a difference over nearly the whole
    frame (the image is all picture — there is nothing to crop to)."""
    base, top = decode_image(foundation), decode_image(image)
    if base is None or top is None:
        return None
    if abs((base.width / base.height) / (top.width / top.height) - 1.0) > 0.03:
        return None
    cut = SPEC["thresholds"]
    w = 256
    h = max(8, round(w * top.height / top.width))

    def small(im: Image.Image) -> Image.Image:
        return im.resize((w, h), Image.BILINEAR).filter(ImageFilter.GaussianBlur(1.5))

    r, g, b = ImageChops.difference(small(base), small(top)).split()
    level = int(cut["subject_difference"])
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v > level else 0)
    mask = mask.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(5))     # drop specks
    box = mask.getbbox()
    if not box:
        return None
    if mask.histogram()[255] / float(w * h) < cut["subject_min_share"]:
        return None
    x0, y0, x1, y1 = box
    if (x1 - x0) * (y1 - y0) / float(w * h) >= cut["subject_full_share"]:
        return None
    return (x0 / w, y0 / h, x1 / w, y1 / h)


def crop_to_subject(im: Image.Image, size: tuple[int, int],
                    subject: Sequence[float], max_zoom: float = 1.0, headroom: int = 0,
                    ) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Scale-to-fill ``size``, then enlarge — by at most ``max_zoom`` — until
    the subject (``(x0, y0, x1, y1)`` in 0..1 of ``im``) fills the slot's
    height less ``headroom`` pixels (the room a faded edge needs, so the fade
    need not fall on the subject), and crop around the subject (a subject that
    stands on the image's bottom edge stays on the slot's bottom edge). Returns
    the crop and the subject's box inside it, in pixels."""
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    sx0, sy0, sx1, sy1 = (max(0.0, min(1.0, float(v))) for v in subject)
    fill = max(w / im.width, h / im.height)
    sub_h = max(1.0, (sy1 - sy0) * im.height * fill)
    zoom = min(max(1.0, float(max_zoom)), max(1.0, max(1, h - max(0, int(headroom))) / sub_h))
    scale = fill * zoom
    big = im.resize((max(w, round(im.width * scale)), max(h, round(im.height * scale))), Image.LANCZOS)
    left = int(round((sx0 + sx1) / 2.0 * big.width - w / 2.0))
    if sy1 >= 0.97:
        top = int(round(sy1 * big.height - h))
    else:
        top = int(round((sy0 + sy1) / 2.0 * big.height - h / 2.0))
    left = max(0, min(big.width - w, left))
    top = max(0, min(big.height - h, top))
    placed = (int(sx0 * big.width) - left, int(sy0 * big.height) - top,
              int(math.ceil(sx1 * big.width)) - left, int(math.ceil(sy1 * big.height)) - top)
    return big.crop((left, top, left + w, top + h)), placed


def paste_photo(canvas: Image.Image, box: Box, photo: Image.Image, *,
                fade_edge: Optional[str] = None, fade_px: int = 0, radius: int = 0,
                focus: tuple[float, float] = (0.5, 0.5),
                subject: Optional[Sequence[float]] = None, max_zoom: float = 1.0) -> None:
    """Paint ``photo`` into ``box``.

    Without ``subject`` it is cover-cropped around ``focus``. With ``subject``
    (where the picture is inside a pipeline image — see :func:`subject_extent`)
    it is cropped so the SUBJECT fills the slot (:func:`crop_to_subject`), not
    the brand foundation around it.

    ``fade_edge`` ("top" or "bottom") dissolves that edge into whatever is
    already on the canvas over ``fade_px`` pixels, so the image has no hard
    seam against the page — and that is the ONLY place it fades. With a
    ``subject`` nothing of the image is painted before the fade, and where the
    fade sits depends on what the subject is. A scene from edge to edge of the
    slot: the fade BEGINS where the scene begins (its own first rows come in
    softly) — foundation left between the faded edge and the scene would read
    as a wash of colour on the page. A subject narrower than the slot stands
    in front of the foundation, which is its backdrop on both sides anyway:
    the fade is laid over that backdrop and ENDS where the subject begins, so
    the subject itself is never faded. ``radius`` rounds the corners instead
    (an image set as a card)."""
    x0, y0, x1, y1 = (int(v) for v in box)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    placed = None
    fade_px = max(0, min(int(fade_px), h))
    if subject is not None:
        img, placed = crop_to_subject(photo, (w, h), subject, max_zoom,
                                      headroom=fade_px if fade_edge in ("top", "bottom") else 0)
    else:
        img = cover_crop(photo, (w, h), focus)
    if fade_edge not in ("top", "bottom") or fade_px == 0:
        if radius > 0:
            canvas.paste(img, (x0, y0), _rounded_mask(w, h, radius))
        else:
            canvas.paste(img, (x0, y0))
        return
    # Rows from the faded edge inward: transparent up to ``start``, then the ramp.
    start = 0
    if placed is not None:
        edge = placed[1] if fade_edge == "top" else h - placed[3]
        scene = (min(w, placed[2]) - max(0, placed[0])) >= SPEC["thresholds"]["subject_full_width_share"] * w
        start = max(0, min(h - fade_px, edge if scene else edge - fade_px))
    column = Image.new("L", (1, h), 255)
    px = column.load()
    for i in range(start + fade_px):
        # Smoothstep: no visible start or end to the ramp.
        t = max(0.0, (i - start) / max(1, fade_px - 1))
        a = int(round(255 * (t * t * (3 - 2 * t))))
        px[0, i if fade_edge == "top" else h - 1 - i] = a
    canvas.paste(img, (x0, y0), column.resize((w, h), Image.NEAREST))


def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    """An anti-aliased rounded-rectangle mask (drawn oversized, then reduced)."""
    ss = 4 if w * h <= 600_000 else 2
    big = Image.new("L", (w * ss, h * ss), 0)
    r = max(0, min(int(radius), min(w, h) // 2)) * ss
    ImageDraw.Draw(big).rounded_rectangle([0, 0, w * ss - 1, h * ss - 1], radius=r, fill=255)
    return big.resize((w, h), Image.LANCZOS)


#: The colour shadows are cast in (the spec's ``style.shadow_color``).
SHADOW_COLOR: RGB = parse_hex(SPEC["style"]["shadow_color"])        # type: ignore[assignment]


def draw_shadow(canvas: Image.Image, box: Box, radius: int, blur: int, drop: int,
                opacity: float, color: RGB = SHADOW_COLOR) -> None:
    """A soft drop shadow for a rounded rectangle at ``box``, blurred on a small
    local patch (never a full-page layer — at print resolution that would cost
    a page-sized blur per card). Its darkest point is ``opacity`` of ``color``."""
    x0, y0, x1, y1 = (int(v) for v in box)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    blur = max(1, int(blur))
    pad = blur * 3
    f = 4
    sw, sh = max(1, (w + 2 * pad) // f), max(1, (h + 2 * pad) // f)
    mask = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [pad // f, pad // f, (pad + w) // f, (pad + h) // f],
        radius=max(1, radius // f), fill=int(255 * max(0.0, min(1.0, opacity))))
    mask = mask.filter(ImageFilter.GaussianBlur(max(1.0, blur / f)))
    mask = mask.resize((w + 2 * pad, h + 2 * pad), Image.BILINEAR)
    px, py = x0 - pad, y0 - pad + int(drop)
    cx0, cy0 = max(0, px), max(0, py)
    cx1, cy1 = min(canvas.width, px + mask.width), min(canvas.height, py + mask.height)
    if cx1 <= cx0 or cy1 <= cy0:
        return
    canvas.paste(color, (cx0, cy0), mask.crop((cx0 - px, cy0 - py, cx1 - px, cy1 - py)))


def draw_panel(canvas: Image.Image, box: Box, *, fill: RGB, radius: int = 0,
               fill_to: Optional[RGB] = None, outline: Optional[RGB] = None,
               outline_w: int = 0, shadow: Optional[tuple[int, int, float]] = None) -> None:
    """A rounded rectangle — the card, pill, badge, panel and rule are all this.

    ``fill_to`` makes the fill a left-to-right gradient; ``shadow`` is
    ``(blur_px, drop_px, opacity)``."""
    x0, y0, x1, y1 = (int(v) for v in box)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    if shadow:
        draw_shadow(canvas, (x0, y0, x1, y1), radius, *shadow)

    def _fill(at: tuple[int, int], mask: Image.Image) -> None:
        if fill_to is not None and fill_to != fill:
            row = Image.new("RGB", (mask.width, 1))
            rp = row.load()
            for x in range(mask.width):
                rp[x, 0] = mix(fill, fill_to, x / max(1, mask.width - 1))
            canvas.paste(row.resize(mask.size, Image.NEAREST), at, mask)
        else:
            canvas.paste(fill, at, mask)

    mask = _rounded_mask(w, h, radius)
    ow = max(0, int(outline_w))
    if outline is not None and ow > 0 and w > 2 * ow and h > 2 * ow:
        canvas.paste(outline, (x0, y0), mask)
        _fill((x0 + ow, y0 + ow), _rounded_mask(w - 2 * ow, h - 2 * ow, max(0, radius - ow)))
    else:
        _fill((x0, y0), mask)


def draw_text_line(canvas: Image.Image, x: float, baseline: int, runs, font) -> None:
    """One line of text as coloured runs, sharing one baseline. Each run starts
    where the text before it ends *as measured together*, so kerning across a
    colour change is the same as in an unsplit line."""
    d = ImageDraw.Draw(canvas)
    before = ""
    for text, color in runs:
        if not text:
            continue
        d.text((x + font.getlength(before), baseline), text, font=font, fill=color, anchor="ls")
        before += text


def draw_icon(canvas: Image.Image, kind: str, box: Box, color: RGB) -> None:
    """A small line icon for a contact row: ``name`` (person), ``phone``,
    ``email``, ``website`` (globe), ``address`` (pin) — or ``check`` (a tick,
    for a list of benefits). Shapes only — an icon stands in for a label, so
    no word is ever invented for one."""
    x0, y0, x1, y1 = (int(v) for v in box)
    size = min(x1 - x0, y1 - y0)
    if size <= 0:
        return
    ss = 4
    S = size * ss
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    sw = max(2, round(S * 0.085))

    def P(*vals: float) -> list[float]:
        return [v * S for v in vals]

    if kind == "email":
        d.rounded_rectangle(P(0.06, 0.2, 0.94, 0.8), radius=S * 0.09, outline=255, width=sw)
        d.line(P(0.1, 0.27, 0.5, 0.57, 0.9, 0.27), fill=255, width=sw, joint="curve")
    elif kind == "phone":
        d.rounded_rectangle(P(0.27, 0.05, 0.73, 0.95), radius=S * 0.1, outline=255, width=sw)
        d.ellipse(P(0.44, 0.76, 0.56, 0.88), fill=255)
        d.line(P(0.42, 0.16, 0.58, 0.16), fill=255, width=max(2, sw // 2))
    elif kind == "website":
        d.ellipse(P(0.06, 0.06, 0.94, 0.94), outline=255, width=sw)
        d.ellipse(P(0.31, 0.06, 0.69, 0.94), outline=255, width=sw)
        d.line(P(0.08, 0.5, 0.92, 0.5), fill=255, width=sw)
    elif kind == "address":
        d.polygon(P(0.2, 0.47, 0.8, 0.47, 0.5, 0.97), fill=255)
        d.ellipse(P(0.17, 0.05, 0.83, 0.71), fill=255)
        d.ellipse(P(0.38, 0.26, 0.62, 0.5), fill=0)
    elif kind == "check":
        tw = max(2, round(S * 0.15))
        d.line(P(0.2, 0.54, 0.42, 0.75, 0.8, 0.28), fill=255, width=tw, joint="curve")
        for cx, cy in ((0.2, 0.54), (0.8, 0.28)):          # round the stroke's ends
            d.ellipse([cx * S - tw / 2, cy * S - tw / 2, cx * S + tw / 2, cy * S + tw / 2], fill=255)
    else:  # name → person
        d.ellipse(P(0.33, 0.06, 0.67, 0.4), fill=255)
        d.pieslice(P(0.12, 0.5, 0.88, 1.38), start=180, end=360, fill=255)
    m = m.resize((size, size), Image.LANCZOS)
    canvas.paste(color, (x0 + (x1 - x0 - size) // 2, y0 + (y1 - y0 - size) // 2), m)


# --------------------------------------------------------------------------- #
# Logo
# --------------------------------------------------------------------------- #

def key_flat_background(logo: Image.Image) -> Image.Image:
    """A logo bitmap saved on a flat near-white box → the same mark with that
    box made transparent, so it does not sit on a white rectangle when the
    page behind it is not white. Only the background CONNECTED to the border
    goes (white inside the mark stays), and only when the bitmap has no
    transparency of its own and its border really is one flat light colour
    (the spec's ``logo.flat_background_*``); anything else comes back as is."""
    im = logo.convert("RGBA")
    if im.split()[3].getextrema()[0] < 250:
        return im
    cfg = SPEC["logo"]
    tol = int(cfg["flat_background_tolerance"])
    rgb = im.convert("RGB")
    w, h = rgb.size
    border = []
    for edge in ((0, 0, w, 1), (0, h - 1, w, h), (0, 0, 1, h), (w - 1, 0, w, h)):
        raw = rgb.crop(edge).tobytes()
        border.extend(tuple(raw[i:i + 3]) for i in range(0, len(raw), 3))
    bg = tuple(sorted(px[i] for px in border)[len(border) // 2] for i in range(3))
    flat = sum(1 for px in border if max(abs(px[i] - bg[i]) for i in range(3)) <= tol)
    if flat / float(len(border)) < cfg["flat_background_border_share"] \
            or relative_luminance(bg) < cfg["flat_background_luminance"]:
        return im
    # The connected background, found on a small copy (a flood fill at full size is slow).
    k = min(1.0, 512.0 / max(w, h))
    small = rgb.resize((max(2, round(w * k)), max(2, round(h * k))), Image.BILINEAR)
    marker = (255, 0, 255) if max(abs(bg[i] - (255, 0, 255)[i]) for i in range(3)) > 60 else (0, 255, 0)
    sw, sh = small.size
    seeds = {(x, y) for x in range(0, sw, max(1, sw // 12)) for y in (0, sh - 1)} \
        | {(x, y) for y in range(0, sh, max(1, sh // 12)) for x in (0, sw - 1)}
    for seed in sorted(seeds):
        px = small.getpixel(seed)
        if px != marker and max(abs(px[i] - bg[i]) for i in range(3)) <= tol:
            ImageDraw.floodfill(small, seed, marker, thresh=tol * 3)
    mr, mg, mb = ImageChops.difference(small, Image.new("RGB", small.size, marker)).split()
    region = ImageChops.lighter(ImageChops.lighter(mr, mg), mb).point(lambda v: 255 if v == 0 else 0)
    region = region.filter(ImageFilter.MaxFilter(3)).resize((w, h), Image.BILINEAR)
    # Inside that region a pixel is as opaque as it is far from the background colour,
    # so the mark's anti-aliased edge stays soft; everywhere else it is untouched.
    r, g, b = ImageChops.difference(rgb, Image.new("RGB", (w, h), bg)).split()
    away = ImageChops.lighter(ImageChops.lighter(r, g), b)
    soft = max(1, tol * 3)
    keyed = away.point(lambda v: 0 if v <= tol else min(255, (v - tol) * 255 // soft))
    alpha = Image.composite(keyed, Image.new("L", (w, h), 255), region.point(lambda v: 255 if v > 127 else 0))
    out = im.copy()
    out.putalpha(alpha)
    return out


def load_logo(data: object) -> Optional[Image.Image]:
    """Logo bytes → RGBA image trimmed to its visible pixels (a wordmark saved
    on a big transparent square would otherwise render tiny), with a flat
    near-white box behind the mark made transparent
    (:func:`key_flat_background`). ``None`` when there is no logo or it cannot
    be decoded."""
    if data is None:
        return None
    try:
        im = data if isinstance(data, Image.Image) else Image.open(io.BytesIO(data))
        im = key_flat_background(im.convert("RGBA"))
    except Exception:  # noqa: BLE001 - an unreadable logo is "no logo"
        return None
    bbox = im.split()[3].getbbox()
    if not bbox:
        return None
    return im.crop(bbox)


def fit_size(size: tuple[int, int], max_w: int, max_h: int) -> tuple[int, int]:
    """Largest ``(w, h)`` with ``size``'s proportions inside ``max_w x max_h``."""
    w, h = size
    scale = min(max_w / max(1, w), max_h / max(1, h))
    return max(1, int(w * scale)), max(1, int(h * scale))


def logo_tone(logo: Image.Image) -> RGB:
    """Mean colour of the logo's visible pixels — to judge whether it will
    show against the surface it is about to be placed on."""
    small = logo.resize((48, max(1, round(48 * logo.height / logo.width))), Image.BILINEAR)
    visible = small.split()[3].point(lambda a: 255 if a > 96 else 0)
    if not visible.getbbox():
        return (128, 128, 128)
    mean = ImageStat.Stat(small.convert("RGB"), mask=visible).mean
    return (int(mean[0]), int(mean[1]), int(mean[2]))


def paste_logo(canvas: Image.Image, logo: Image.Image, box: Box) -> None:
    x0, y0, x1, y1 = (int(v) for v in box)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    img = logo.resize((w, h), Image.LANCZOS)
    alpha = img.split()[3]
    if alpha.getextrema()[0] >= 250:
        # A logo saved on its own solid tile: round the tile so it reads as a badge.
        alpha = _rounded_mask(w, h, max(2, min(w, h) // 7))
    canvas.paste(img.convert("RGB"), (x0, y0), alpha)


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #

def to_jpeg(image: Image.Image, *, quality: int = 88, max_w: Optional[int] = None) -> bytes:
    """JPEG bytes. Chroma is kept at full resolution (4:4:4) so coloured type
    on white keeps clean edges instead of fringing."""
    im = image.convert("RGB")
    if max_w and im.width > max_w:
        im = im.resize((max_w, round(max_w * im.height / im.width)), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=int(quality), subsampling=0, optimize=True)
    return out.getvalue()
