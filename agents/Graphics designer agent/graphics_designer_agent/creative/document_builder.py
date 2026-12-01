"""Structured layout engine — render a reviewed plan into real, branded assets.

This is the "match or exceed the reference" engine. Unlike the social pipeline
(flat images from the image model), brochures and decks are laid out from a
structured plan in the brand's real palette + fonts:

- ``build_brochure_pdf``     — Pillow pages assembled with reportlab. Each page is
                               a RASTER image painted at 300 DPI on Letter, A4 or
                               the legacy 4:5 page — not vector type. The PDF adds
                               metadata, link annotations and an invisible text
                               layer aligned with the printed words. No bleed, no
                               crop marks, RGB.
- ``build_flyer_pdf``        — a one-page flyer (event / service / promo) from the
                               same engine, with the same rules.
- ``build_presentation_pptx``— python-pptx (real, editable slides + speaker notes).
- ``build_carousel_frames``  — Pillow PNGs, one per frame, one consistent system.
- ``build_blog_images``      — Pillow cover + in-article PNGs.

Heavy export deps are imported lazily so the package still imports without them;
``engine_status()`` reports which engines are actually available on this host.
Each builder resolves the brand identity from a ``BrandPack`` (palette + fonts +
name), so output is on-brand for whichever brand the run selected.
"""

from __future__ import annotations

import io
import logging
import re
import zipfile
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw, ImageFont

from . import brochure_layout, brochure_render
from .. import providers

logger = logging.getLogger("graphics_designer.creative.document_builder")

# An artifact is (filename, bytes, mime-type).
Artifact = tuple[str, bytes, str]
# Optional per-artifact callback — invoked the moment each artifact is ready so the
# caller can persist it + advance a progress bar while a multi-file build streams in.
OnArtifact = Optional[Callable[[Artifact], None]]


# --------------------------------------------------------------------------- #
# Provenance — which artifacts the image model really made (no fake success)
# --------------------------------------------------------------------------- #
#
# Every builder that asks the image model for a picture says, per artifact,
# whether it got one: ``{"ai": True, "fallback_reason": None}`` when every image
# in the artifact came from the model, ``{"ai": False, "fallback_reason": "..."}``
# when any of it is a locally drawn stand-in (a brand-gradient frame). The run
# manifest copies the pair onto the artifact the UI already receives, so a
# stand-in is never presented as AI output. Artifacts that never involve the
# image model (the PPTX deck) carry no provenance at all.
#
# A brochure or flyer PDF says more, because it also carries WORDS: ``ai`` is
# true only when the copy came from the model (``plan["source"] == "llm"``) AND
# every image did. Its provenance adds ``document``, ``copy_source``,
# ``photos_ai``, ``photo_calls`` (image calls this build made), ``photos`` (per
# photo-slot id, where the image came from), ``logo`` / ``logo_reason``,
# ``page_size``, ``dpi``, ``page_count``, ``pages`` (per page: index, plan
# index, title, photo slot, image record, flags) and ``warnings`` — see
# ``_designed_document``.

_MOCK_REASON = ("The offline mock image provider is configured (GD_IMAGE_PROVIDER=mock), "
                "so this is a placeholder image, not an AI generation.")


class _ProvenancedArtifact(tuple):
    """An :data:`Artifact` 3-tuple that also carries its provenance. Unpacks,
    compares and zips exactly like the plain tuple every caller already uses."""

    provenance: dict

    def __new__(cls, art: Artifact, provenance: dict):
        name, data, mime = art
        obj = super().__new__(cls, (name, data, mime))
        obj.provenance = dict(provenance)
        return obj


def _from_model(art: Artifact) -> Artifact:
    return _ProvenancedArtifact(art, {"ai": True, "fallback_reason": None})


def _stand_in(art: Artifact, reason: str) -> Artifact:
    return _ProvenancedArtifact(art, {"ai": False, "fallback_reason": reason})


def artifact_provenance(art: Artifact) -> Optional[dict]:
    """``{"ai": bool, "fallback_reason": str | None}`` for an artifact built from
    image-model output, or ``None`` for one that never involved the model."""
    prov = getattr(art, "provenance", None)
    return dict(prov) if prov else None


def _provider_reason(provider: Any) -> Optional[str]:
    """Why output from ``provider`` is not an AI generation, or None if it is."""
    return _MOCK_REASON if getattr(provider, "name", "") == "mock" else None


def _emit(on_artifact: OnArtifact, artifacts: list[Artifact]) -> list[Artifact]:
    """Fire ``on_artifact`` for each item (used by single-shot builders that don't
    stream). Best-effort — a failing callback never breaks the build."""
    if on_artifact:
        for art in artifacts:
            try:
                on_artifact(art)
            except Exception:  # noqa: BLE001
                logger.warning("on_artifact callback failed", exc_info=True)
    return artifacts


# --------------------------------------------------------------------------- #
# Brand identity resolution (defensive — works for any BrandPack shape)
# --------------------------------------------------------------------------- #

def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    """A colour value → RGB; one that cannot be read becomes the spec's
    neutral ink (never a colour of some brand)."""
    return brochure_render.hex_to_rgb(value)


def _brand_palette(pack: Any) -> dict[str, Any]:
    """The pack's own colours, by job. A kit with no gradient of its own is
    drawn in the spec's NEUTRAL palette (``render_spec.json`` →
    ``neutral_palette``: greys) and the result says so (``"neutral": True``,
    which a brochure or flyer turns into a ``no_brand_gradient`` flag on every
    page) — it is never quietly drawn in another brand's colours."""
    lc = getattr(pack, "locked_colors", {}) or {}
    neutral = brochure_render.SPEC["neutral_palette"]
    own = lc.get("gradient")
    grad = [c for c in (own if isinstance(own, (list, tuple)) else [])
            if brochure_render.parse_hex(c) is not None]
    is_neutral = not grad
    if is_neutral:
        grad = list(neutral["gradient"])
    elif len(grad) < 2:
        grad = [neutral["gradient"][0], grad[0]]      # the kit's one colour, from the neutral light end
    cta = lc.get("cta") if isinstance(lc.get("cta"), dict) else {}
    deep = grad[-1]
    return {
        "gradient": grad,
        "light": grad[0],
        "deep": deep,
        "accent": lc.get("accent", deep),
        "text": lc.get("text") or neutral["text"],
        "cta_from": cta.get("from", lc.get("accent", deep)),
        "cta_to": cta.get("to", deep),
        "neutral": is_neutral,
    }


def _font_path(pack: Any, name: Optional[str] = None) -> Optional[str]:
    """Absolute path to a brand font file, or None if it can't be resolved."""
    try:
        fonts_dir = getattr(pack, "fonts_dir", None)
        if not fonts_dir:
            return None
        fname = pack.font_file(name or getattr(pack, "default_font", ""))
        path = fonts_dir / fname
        return str(path) if path.exists() else None
    except Exception:  # noqa: BLE001
        return None


def _load_font(pack: Any, size: int, name: Optional[str] = None) -> ImageFont.FreeTypeFont:
    path = _font_path(pack, name)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:  # noqa: BLE001
            pass
    try:
        return ImageFont.truetype("arial.ttf", size=size)
    except Exception:  # noqa: BLE001
        return ImageFont.load_default()


# --------------------------------------------------------------------------- #
# Pillow helpers (carousel + blog raster output)
# --------------------------------------------------------------------------- #

def _vertical_gradient(size: tuple[int, int], top: tuple[int, int, int],
                       bottom: tuple[int, int, int]) -> Image.Image:
    w, h = size
    base = Image.new("RGB", size, top)
    draw = ImageDraw.Draw(base)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(top[0] + (bottom[0] - top[0]) * t)
        g = int(top[1] + (bottom[1] - top[1]) * t)
        b = int(top[2] + (bottom[2] - top[2]) * t)
        draw.line([(0, y), (w, y)], fill=(r, g, b))
    return base


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont,
          max_w: int) -> list[str]:
    words = (text or "").split()
    lines: list[str] = []
    cur = ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _draw_block(draw: ImageDraw.ImageDraw, x: int, y: int, lines: list[str],
                font: ImageFont.FreeTypeFont, fill: tuple[int, int, int],
                line_gap: float = 1.25, center_w: Optional[int] = None) -> int:
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * line_gap)
    for ln in lines:
        lx = x
        if center_w is not None:
            lx = x + (center_w - int(draw.textlength(ln, font=font))) // 2
        draw.text((lx, y), ln, font=font, fill=fill)
        y += lh
    return y


def _render_text_frame(
    pack: Any, size: tuple[int, int], *, headline: str, body: str = "",
    role: str = "body", footer: str = "", cta: str = "",
) -> bytes:
    """One branded raster frame: gradient bg, headline, body, optional CTA pill."""
    pal = _brand_palette(pack)
    w, h = size
    light = _hex_to_rgb(pal["light"])
    deep = _hex_to_rgb(pal["deep"])
    # Hook/cover lead light→deep; quieter frames stay light for legible body copy.
    top, bottom = (light, deep) if role in ("hook", "cover", "cta") else (
        (255, 255, 255), light)
    img = _vertical_gradient(size, top, bottom)
    draw = ImageDraw.Draw(img)
    on_dark = role in ("hook", "cover", "cta")
    ink = (255, 255, 255) if on_dark else _hex_to_rgb(pal["text"])

    margin = int(w * 0.09)
    max_w = w - 2 * margin
    head_font = _load_font(pack, int(h * 0.085), getattr(pack, "default_font", None))
    body_font = _load_font(pack, int(h * 0.038), getattr(pack, "default_font", None))

    head_lines = _wrap(draw, headline, head_font, max_w)
    body_lines = _wrap(draw, body, body_font, max_w) if body else []
    asc, desc = head_font.getmetrics()
    head_h = int((asc + desc) * 1.18) * len(head_lines)
    basc, bdesc = body_font.getmetrics()
    body_h = int((basc + bdesc) * 1.3) * len(body_lines)
    total = head_h + (int(h * 0.03) + body_h if body_lines else 0)
    y = max(margin, (h - total) // 2)

    y = _draw_block(draw, margin, y, head_lines, head_font, ink, 1.18)
    if body_lines:
        y += int(h * 0.03)
        body_ink = (235, 240, 250) if on_dark else _hex_to_rgb(pal["deep"])
        y = _draw_block(draw, margin, y, body_lines, body_font, body_ink, 1.3)

    if cta:
        _draw_cta_pill(draw, img, pack, cta, w, h)

    if footer:
        f_font = _load_font(pack, int(h * 0.026))
        draw.text((margin, h - int(h * 0.06)), footer, font=f_font,
                  fill=(255, 255, 255) if on_dark else _hex_to_rgb(pal["deep"]))

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _draw_cta_pill(draw: ImageDraw.ImageDraw, img: Image.Image, pack: Any,
                   text: str, w: int, h: int) -> None:
    pal = _brand_palette(pack)
    font = _load_font(pack, int(h * 0.04), getattr(pack, "default_font", None))
    tw = int(draw.textlength(text, font=font))
    pad_x, pad_y = int(w * 0.05), int(h * 0.022)
    pill_w, pill_h = tw + 2 * pad_x, font.getmetrics()[0] + font.getmetrics()[1] + 2 * pad_y
    x0 = (w - pill_w) // 2
    y0 = int(h * 0.74)
    draw.rounded_rectangle([x0, y0, x0 + pill_w, y0 + pill_h], radius=pill_h // 2,
                           fill=_hex_to_rgb(pal["cta_from"]))
    draw.text((x0 + pad_x, y0 + pad_y), text, font=font, fill=(255, 255, 255))


# --------------------------------------------------------------------------- #
# Carousel + blog (Pillow) — always available
# --------------------------------------------------------------------------- #

# A safety ceiling on per-slide generations so a runaway count can't trigger a
# huge number of image-model calls. Normal carousels are 3–7 slides.
_MAX_GENERATED_FRAMES = 10
# Slides are independent, so generate them concurrently instead of back-to-back —
# wall-clock becomes ~one slide's latency instead of the sum of all of them. Capped
# to stay friendly to the image provider's rate limits.
_CAROUSEL_CONCURRENCY = 5


def _carousel_text_fallback(pack: Any, fr: dict, idx: int,
                            images_only: bool = False) -> Artifact:
    """Local Pillow gradient frame — used when a slide's image generation fails so
    the user still gets a downloadable, on-brand frame instead of nothing. In
    ``images_only`` mode the frame carries no copy (just the brand gradient), to
    match the "images with logo only" choice."""
    from .. import reference_library as rl
    w, h = rl.type_spec("carousel").get("target_dims", (1080, 1080))
    role = fr.get("role", "body")
    if images_only:
        png = _render_text_frame(pack, (w, h), headline="", body="", role="cover")
    else:
        png = _render_text_frame(
            pack, (w, h), headline=fr.get("headline", ""), body=fr.get("body", ""),
            role=role, footer=f"{getattr(pack, 'name', 'Brand')} · {idx}",
            cta=fr.get("headline", "") if role == "cta" else "",
        )
    return (f"frame-{idx:02d}.png", png, "image/png")


class _NoCleanLayout(Exception):
    """A slide whose copy or logo the subject guard could not place clear of the
    subject (the reason is the guard's own, user-facing)."""


def _guarded(render: Callable[[], bytes]) -> bytes:
    from .. import pipeline

    try:
        return render()
    except pipeline.PipelineError as exc:
        raise _NoCleanLayout(str(exc)) from exc


def build_carousel_frames(plan: dict[str, Any], pack: Any,
                          on_artifact: OnArtifact = None, *,
                          owner: Optional[dict] = None) -> list[Artifact]:
    """Render a TRUE carousel: a DISTINCT on-brand image per slide, not one photo ×N.

    Each slide runs the backbone's Stage 1 (brand foundation) + Stage 2 with its own
    ``subject`` from the plan, so the foregrounds differ while the shared brand
    palette/gradient/logo keep the set cohesive ("shared style, different subjects").
    Stage 3 (text, with the key phrase highlighted) + Stage 4 (logo) are then applied
    per slide via the same renderer the interactive editor uses, so text stays crisp,
    correct, and in the brand font.

    Slides are generated CONCURRENTLY (each is independent) so a 5-slide carousel
    takes roughly one slide's wall-clock, not five. A slide whose image generation
    fails individually falls back to a local gradient text-frame, so one bad slide
    never sinks the whole set.

    ``owner`` (``{"user_id", "brand_id"}``) is who each slide's pipeline run is
    recorded under; a caller that has not been given one yet still gets the
    pipeline's legacy placeholder owner.
    """
    import concurrent.futures

    from .. import pipeline, reference_library as rl
    from . import layout_brain

    frames = (plan.get("frames", []) or [])[:_MAX_GENERATED_FRAMES]
    brief = plan.get("rationale", "") or ""
    brand_id = getattr(pack, "id", None)
    owner_user = _owner_user(owner)
    if owner_user:
        _check_owner_brand(owner, pack)
    run_owner = {"user_id": owner_user} if owner_user else {}
    # "images_only" → each slide is the on-brand AI image with ONLY the brand logo
    # composited; no headline/body/CTA copy is drawn. "text" (default) overlays the
    # per-slide copy via the deterministic Stage-3 renderer.
    images_only = plan.get("text_mode") == "images_only"

    def _all_stand_ins(reason: str) -> list[Artifact]:
        return _emit(on_artifact, [
            _stand_in(_carousel_text_fallback(pack, fr, fr.get("index", i + 1), images_only),
                      reason)
            for i, fr in enumerate(frames)])

    try:
        refs = rl.reference_images_for(brand_id, "carousel", brief=brief, k=2)
        logo = pipeline.brand_logo_png(brand_id)
    except Exception as exc:  # noqa: BLE001 - setup failed → all-text fallback
        logger.warning("carousel setup failed (%s); using text-frame fallback", exc)
        return _all_stand_ins(
            "Carousel setup failed before any slide image could be generated, so this "
            "frame is a locally drawn brand-gradient stand-in, not an AI image.")
    # Checked once up front: no image model at all is one honest reason,
    # stated once, not N identical slide failures. Only checked - the provider
    # is NOT pinned into establish_base, which resolves each stage's own model
    # (Stage 1 = the gradient model, Stage 2 = the image model).
    try:
        provider = providers.get_provider(agent_id=providers.GD_AGENT_ID)
    except Exception as exc:  # noqa: BLE001 - ImageProviderUnavailable, or worse
        why = getattr(exc, "fallback_reason", None) or "the image provider could not be resolved"
        logger.warning("carousel: no image model (%s); text-frame fallback", why)
        return _all_stand_ins(
            f"No image model is available ({why}), so this frame is a "
            "locally drawn brand-gradient stand-in, not an AI image.")
    model_reason = _provider_reason(provider)

    def _slide(idx: int, png: bytes, guard: dict | None = None) -> Artifact:
        art = (f"frame-{idx:02d}.png", png, "image/png")
        out = _stand_in(art, model_reason) if model_reason else _from_model(art)
        if guard:  # what the subject/logo guard moved on this slide, on the record
            out.provenance.update(guard)
        return out

    def _render_slide(ordinal: int, fr: dict) -> tuple[int, Artifact]:
        idx = fr.get("index", ordinal + 1)
        role = fr.get("role", "body")
        try:
            run = pipeline.establish_base(
                brand_id, "1:1", reference_images=refs,
                subject=fr.get("subject") or None, **run_owner,
            )
            guard: dict = {}
            if images_only:
                # No copy — composite just the logo onto the approved base image.
                # ``subheadings=[]`` clears the run's default sub-text so nothing but
                # the logo is drawn (headline/cta are already empty here).
                png = _guarded(lambda: pipeline.render_frame_on_base(
                    run, logo_png=logo, subheadings=[], report=guard))
                return idx, _slide(idx, png, guard)
            # Layout brain: look at THIS slide's image and place the text in the
            # clean negative space away from the subject (font + gradient stay locked).
            # Carousel text is pinned to a left/right side column (``sides_only``) so a
            # multi-line headline + body can never overflow downward into the subject's
            # face/body — the failure mode of a full-width top/bottom band.
            base_png = pipeline.approved_base_png(run)
            layout = (
                layout_brain.decide_placement(
                    base_png,
                    headline=fr.get("headline", ""),
                    body=fr.get("body", ""),
                    has_cta=(role == "cta"),
                    sides_only=True,
                )
                if base_png else None
            )
            png = _guarded(lambda: pipeline.render_frame_on_base(
                run,
                headline=fr.get("headline", ""),
                highlight=fr.get("highlight", ""),
                # Only the plan's own copy: a slide without body copy gets none
                # (None kept the run's default brand sub-texts on the slide).
                subheadings=[fr.get("body", "")] if fr.get("body") else [],
                cta=fr.get("headline", "") if role == "cta" else "",
                logo_png=logo,
                layout=layout,
                report=guard,
            ))
            return idx, _slide(idx, png, guard)
        except _NoCleanLayout as exc:
            # The subject guard found no clean spot for this slide's copy or logo:
            # say so instead of shipping text on the subject.
            logger.warning("slide %s: no clean layout (%s); text-frame fallback", idx, exc)
            return idx, _stand_in(
                _carousel_text_fallback(pack, fr, idx, images_only),
                f"This slide's AI image left no clean space for its copy ({exc}), so it is "
                "a locally drawn brand-gradient stand-in, not an AI image.")
        except Exception as exc:  # noqa: BLE001 - one slide failing ≠ whole set
            logger.warning("slide %s generation failed (%s); text-frame fallback", idx, exc)
            return idx, _stand_in(
                _carousel_text_fallback(pack, fr, idx, images_only),
                "Image generation failed for this slide, so it is a locally drawn "
                "brand-gradient stand-in, not an AI image.")

    workers = max(1, min(_CAROUSEL_CONCURRENCY, len(frames)))
    results: list[tuple[int, Artifact]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(_render_slide, i, fr) for i, fr in enumerate(frames)]
        for fut in concurrent.futures.as_completed(futures):
            idx, art = fut.result()
            results.append((idx, art))
            if on_artifact:  # emit each slide the moment it finishes (live progress)
                try:
                    on_artifact(art)
                except Exception:  # noqa: BLE001 - progress is best-effort
                    logger.warning("on_artifact callback failed for slide %s", idx, exc_info=True)
    # Frames complete out of order; sort by real frame index for the returned set.
    results.sort(key=lambda t: t[0])
    return [art for _idx, art in results]


def build_blog_images(plan: dict[str, Any], pack: Any,
                      on_artifact: OnArtifact = None) -> list[Artifact]:
    """Real, photorealistic blog imagery — one AI-generated image per visual in
    the plan (cover + in-article), straight from the plan's rich ``visual``
    prompts. A blog hero/section image is just a clean editorial photo: NO brand
    gradient, NO baked-in text — exactly what a good single prompt produces.

    Falls back to a branded gradient frame PER image only if generation is
    unavailable (no provider / API error), so the user always gets a downloadable
    asset instead of nothing.
    """
    from .. import providers, reference_library as rl

    spec = rl.type_spec("blog")
    w, h = spec.get("target_dims", (1600, 900))
    ar = spec.get("aspect_ratio", "16:9")
    no_provider_reason = ""
    try:
        provider = providers.get_provider(agent_id="a1")  # the GD agent's image model
    except Exception as exc:  # noqa: BLE001 - no provider configured → all fallback
        logger.warning("blog: no image provider (%s); using gradient frames", exc)
        provider = None
        no_provider_reason = (getattr(exc, "fallback_reason", None)
                              or "the image provider could not be resolved")

    def _image(name: str, prompt: str, fb_head: str, fb_body: str, role: str) -> Artifact:
        """A real generated image for ``prompt``; a branded gradient frame if that
        isn't possible (so one failure never sinks the set) — marked as the
        stand-in it is."""
        if provider is None:
            reason = (f"No image model is available ({no_provider_reason}), so this is a "
                      "locally drawn brand-gradient stand-in, not an AI image.")
        elif not (prompt or "").strip():
            reason = ("The plan gave this image no visual prompt, so it is a locally drawn "
                      "brand-gradient stand-in, not an AI image.")
        else:
            try:
                png, _mime = provider.generate(
                    prompt, width=w, height=h, aspect_ratio=ar, image_size="2K",
                )
                art = (name, png, "image/png")
                model_reason = _provider_reason(provider)
                return _stand_in(art, model_reason) if model_reason else _from_model(art)
            except Exception as exc:  # noqa: BLE001 - one image failing ≠ whole set
                logger.warning("blog image generation failed (%s); gradient fallback", exc)
                reason = ("Image generation failed for this image, so it is a locally drawn "
                          "brand-gradient stand-in, not an AI image.")
        png = _render_text_frame(pack, (w, h), headline=fb_head, body=fb_body,
                                 role=role, footer=getattr(pack, "name", ""))
        return _stand_in((name, png, "image/png"), reason)

    out: list[Artifact] = []
    cover = plan.get("cover", {})
    out.append(_image("cover.png", cover.get("visual", ""), cover.get("title", "Blog"),
                      cover.get("subtitle", ""), "cover"))
    for i, inl in enumerate(plan.get("inline", []), 1):
        out.append(_image(f"inline-{i:02d}.png", inl.get("visual", ""),
                          inl.get("caption", f"Figure {i}"), inl.get("visual", ""), "body"))
    return _emit(on_artifact, out)


# --------------------------------------------------------------------------- #
# Brochure (reportlab) + Presentation (python-pptx) — lazy / optional engines
# --------------------------------------------------------------------------- #

def _reportlab_available() -> bool:
    try:
        import reportlab  # noqa: F401
        return True
    except Exception:
        return False


def _pptx_available() -> bool:
    try:
        import pptx  # noqa: F401
        return True
    except Exception:
        return False


def engine_status() -> dict[str, bool]:
    """Which output engines are installed on this host."""
    return {
        "carousel": True,   # Pillow
        "blog": True,       # Pillow
        "brochure": _reportlab_available(),
        "flyer": _reportlab_available(),
        "presentation": _pptx_available(),
    }


# --- document images: the four-step backbone -------------------------------- #
#
# A brochure's or flyer's images come from the SAME pipeline as every studio
# creative — ``pipeline.establish_base`` — never from an image provider called
# here. One base per document: Stage 1 (the brand foundation) once, then
# Stage 2 (the scene) on that foundation when a slot is for a photo. So a
# brochure costs two image calls whatever its length, and a rebuild that is
# handed the images it already has (``photos=``) costs none.

def _study_brand_brochures(brand_id: Optional[str]) -> str:
    """Vision pass over the brand's REAL brochures (the Drive-synced references).

    Returns a tight 'house style' summary — how the subject blends into the
    background, how the brand gradient flows, where photos sit vs text — used to
    steer the new on-brand page generation. ``""`` when no key/refs/vision."""
    try:
        from app.services.openrouter import analyze_images
        from .. import reference_library as rl
    except Exception:
        return ""
    try:
        refs = rl.reference_images_for(brand_id, "brochure", k=3)
    except Exception:  # noqa: BLE001
        refs = []
    if not refs:
        return ""
    prompt = (
        "You are a brand art director. Study these existing brand brochures and "
        "describe, in 2-3 tight sentences, the visual SYSTEM to reuse on new pages: "
        "how the subject/photo blends into the background, how the brand gradient "
        "flows, and where photos sit versus text. Be concrete and brief."
    )
    try:
        notes = analyze_images(prompt, refs[:3], agent_id="a1")
        return " ".join((notes or "").split())[:500]
    except Exception:  # noqa: BLE001 - study is additive; never block generation
        logger.warning("brochure design-study failed; generating without it", exc_info=True)
        return ""


# Guard clauses appended to every scene — an image must never carry its own
# copy or branding; the engine draws those on top. (Where the subject sits is
# the slot's placement, passed to the pipeline separately.)
_BG_GUARD = "editorial photography, natural light, no text, no words, no logos, no watermarks"


def _one_clause(text: Any) -> str:
    """``text`` as a single clause: the pipeline's placement step drops whole
    sentences that talk about position, and a plan's scene must never be the
    sentence that goes — so the subject is handed over as one."""
    return re.sub(r"\s*[.;]+\s*", ", ", str(text or "").strip()).strip(" ,")


def _photo_subject(scene: Any, style_note: str = "", framing: str = "") -> Optional[str]:
    """The Stage-2 subject for a document's photo: the plan's own scene, how it
    should fill the frame (the slot's ``framing`` text from the spec), the
    guard clauses, and the house-style note when there is one. ``None`` when
    the plan names no scene — the backbone then uses the brand's own subject."""
    scene = _one_clause(scene)
    if not scene:
        return None
    parts = [scene, "hero-grade, high production value", _BG_GUARD]
    if framing:
        parts.append(_one_clause(framing))
    if style_note:
        parts.append(f"house style: {_one_clause(style_note)}")
    return ", ".join(parts)


class OwnerRequired(RuntimeError):
    """A brochure or flyer build has an image to generate but was not told who
    owns the run. A programming error in the CALLER — never the user's mistake
    and never a reason to ship a page without its image — so it is loud: not a
    ``ValueError`` (which the HTTP layer answers 400 with), and raised before
    any image call."""


_FAILED_REASON = ("Image generation failed, so the brand background is shown in place of a "
                  "generated image.")
_SUPPLIED_REASON = ("An image on this page was supplied to the build without a record of where "
                    "it came from, so it is not credited to the image model.")


def _owner_user(owner: Any) -> Optional[str]:
    """The owning user's id from ``owner={"user_id", "brand_id"}``, or ``None``."""
    uid = owner.get("user_id") if isinstance(owner, dict) else None
    return uid.strip() if isinstance(uid, str) and uid.strip() else None


def _check_owner_brand(owner: dict, pack: Any) -> None:
    """The owner's brand must be the brand being rendered — an image run is
    never recorded under one brand while it paints another's document."""
    claimed = owner.get("brand_id")
    if claimed in (None, ""):
        return
    if claimed not in (getattr(pack, "id", None), getattr(pack, "firestore_brand_id", None)):
        raise ValueError("owner.brand_id is not the brand this document is being rendered for.")


def _image_record(run: dict, stage: int, kind: str) -> dict:
    """Where a backbone image came from: the run, the stage's approved attempt
    and the model that made it. Output of the offline mock provider is marked
    as the stand-in it is."""
    from .. import pipeline

    attempt = pipeline.approved_attempt(run, stage) or {}
    record = {"kind": kind, "gd_run_id": run.get("id"), "stage": stage,
              "attempt": attempt.get("attempt"), "model": attempt.get("model"),
              "provider": attempt.get("provider")}
    if attempt.get("provider") == "mock":
        record.update(stand_in=True, reason=_MOCK_REASON)
    return record


def _photo_slots(layouts: list) -> dict[str, tuple[Any, dict]]:
    """``{slot id: (slot, the plan page it is on)}`` for a laid-out document —
    pages that share an id share one image, so the first page with it speaks."""
    slots: dict[str, tuple[Any, dict]] = {}
    for layout in layouts:
        if layout.photo is not None:
            slots.setdefault(layout.photo.id, (layout.photo, layout.page))
    return slots


# What each pipeline stage IS, is code: how it is run on the backbone and which
# accessor reads its image back. WHICH stages a photo slot needs is data —
# ``render_spec.json`` → ``image_sources.<source>.stages`` — and everything
# about image calls below (the plan, the count, the budget check, what a
# failed stage costs, which image a slot shows) is derived from that.

def _run_foundation(pipeline: Any, run: Optional[dict], want: dict) -> dict:
    """Stage 1: the brand foundation, on a new run owned by the caller."""
    return pipeline.establish_base(want["brand_id"], want["shape"], user_id=want["user_id"],
                                   stage1_only=True)


def _run_scene(pipeline: Any, run: Optional[dict], want: dict) -> dict:
    """Stage 2: the plan's scene (or the brand's own subject) on that foundation."""
    scene = want["scene"]
    style_note = _study_brand_brochures(want["brand_id"]) if str(scene or "").strip() else ""
    pipeline.establish_base(want["brand_id"], want["shape"], user_id=want["user_id"],
                            foundation=run,
                            subject=_photo_subject(scene, style_note, want["framing"]),
                            subject_placement=want["placement"])
    return run


_STAGE_STEPS: dict[int, tuple[Callable[[Any, Optional[dict], dict], dict], str]] = {
    1: (_run_foundation, "approved_foundation_png"),
    2: (_run_scene, "approved_base_png"),
}


def _source_stages(source: str) -> list[int]:
    """The pipeline stages that produce an image source, in order (the spec's
    ``image_sources``). A slot shows the image of the LAST of them."""
    try:
        return sorted(int(stage) for stage in _IMAGE_SOURCES[source]["stages"])
    except KeyError:
        raise RuntimeError(f"render_spec.json names no image source {source!r}.") from None


def _stage_plan(sources: Any) -> list[int]:
    """The stages ONE base must run to serve these image sources: the union of
    what each needs, in order. Its length is the number of image calls."""
    return sorted({stage for source in sources for stage in _source_stages(source)})


def planned_image_calls(kind: str, plan: dict[str, Any], *,
                        page_size: Optional[str] = None) -> int:
    """How many image-model calls building this plan will make when every one
    of its image slots has to be generated — exactly what
    :func:`build` then spends (a rebuild that is handed some of its images in
    ``photos`` spends less; one handed all of them spends none).

    Pure: it reads the plan and the spec — no brand, no fonts, no image call,
    no storage. The count is the number of distinct pipeline stages the plan's
    image slots need (which templates have a slot, what each slot is for and
    which stages that takes are all ``render_spec.json``).

    Raises ``ValueError`` for a kind that is not a document or an unknown page
    size, and ``brochure_layout.BrochurePlanError`` for a plan of the wrong
    shape. A plan whose copy cannot be fitted is refused by the build before
    any image call (see :func:`check_fit`); this count is for one that fits."""
    if kind not in _DOCUMENTS:
        raise ValueError(f"No image plan for creative type: {kind}")
    _document_page_spec(kind, plan, page_size)
    templates = {page["template"] for page in _DOCUMENTS[kind]["compose"](plan)}
    sources = {brochure_layout.PHOTO_SLOT_SOURCES[brochure_layout.PHOTO_SLOT_IDS[template]]
               for template in templates if brochure_layout.PHOTO_SLOTS.get(template)}
    return len(_stage_plan(sources))


def _document_images(layouts: list, pack: Any, *, owner: Any = None,
                     photos: Optional[dict] = None, photo_sources: Optional[dict] = None,
                     budget: Optional[int] = None,
                     ) -> tuple[dict[str, bytes], dict[str, dict], int]:
    """The image for every photo slot of a laid-out document.

    Returns ``(image bytes by slot id, where each came from by slot id, image
    calls made)``. A slot the caller supplies in ``photos`` is used as given
    and nothing is generated for it. For the rest ONE backbone base is
    established, running the stages their sources need (:func:`_stage_plan` —
    data, not a fixed two calls). A slot with no image for an HONEST reason
    (no image model configured, a stage that failed) is absent from the first
    dict and its record says why — the page then shows the brand background,
    flagged; one failure never sinks the document, and every stage that
    succeeded before it is still used.

    A slot left to generate with no ``owner`` is :class:`OwnerRequired`, raised
    before any image call: a forgotten owner is the caller's bug, not a reason
    for a stand-in.

    ``budget`` is the most image calls this build may make (the spec's
    ``documents.<kind>.image_calls``): a build that would need more is a
    ``RuntimeError`` before it makes any."""
    slots = _photo_slots(layouts)
    images: dict[str, bytes] = {}
    records: dict[str, dict] = {}
    for sid in slots:
        data = (photos or {}).get(sid)
        if data is None:
            continue
        if brochure_render.decode_image(data) is None:
            raise ValueError(f"photos[{sid!r}] is not an image this builder can read.")
        images[sid] = bytes(data)
        source = (photo_sources or {}).get(sid)
        records[sid] = {**(dict(source) if isinstance(source, dict) and source.get("kind")
                           else {"kind": "supplied", "reason": _SUPPLIED_REASON}),
                        "reused": True}
    # A slot whose source takes no pipeline stage is not an image at all: the
    # renderer paints it from the kit's own colours. Nothing to supply, generate,
    # store or pass back — it has no record, and its page reports no photo slot.
    drawn = [sid for sid in slots if not _source_stages(slots[sid][0].source)]
    for sid in drawn:
        images.pop(sid, None)
        records.pop(sid, None)
    missing = [sid for sid in slots if sid not in images and sid not in drawn]
    if not missing:
        return images, records, 0

    stages = {sid: _source_stages(slots[sid][0].source) for sid in missing}
    plan = _stage_plan(slots[sid][0].source for sid in missing)
    if budget is not None and len(plan) > int(budget):
        raise RuntimeError(f"This document's image slots need {len(plan)} image calls; "
                           f"render_spec.json allows it {budget}.")
    user_id = _owner_user(owner)
    if user_id is None:
        raise OwnerRequired(
            f"This build must generate the image for {', '.join(repr(sid) for sid in missing)} but "
            "was given no owner. Pass owner={'user_id': ..., 'brand_id': ...}, or supply those "
            "images in photos=.")
    _check_owner_brand(owner, pack)

    from .. import pipeline

    # The base is shaped for the slot that needs the most of it (the scene, when there is one).
    lead_slot, lead_page = slots[max(missing, key=lambda sid: len(stages[sid]))]
    want = {"brand_id": getattr(pack, "id", None), "user_id": user_id,
            "shape": "%d:%d" % lead_slot.shape,     # generated at the nearest ratio the backbone accepts
            "scene": lead_page.get("bg"), "placement": lead_slot.placement,
            "framing": lead_slot.framing}
    run: Optional[dict] = None
    calls = 0
    failed_at: Optional[int] = None         # the first stage that did not produce an image
    reason = _FAILED_REASON
    for stage in plan:
        runner, _reader = _STAGE_STEPS[stage]
        try:
            run = runner(pipeline, run, want)
            calls += 1
        except providers.ImageProviderUnavailable as exc:
            # No model to call at all: nothing was spent on this stage.
            logger.warning("document images: no image model (%s); brand background instead",
                           exc.fallback_reason)
            reason = (f"No image model is available ({exc.fallback_reason}), so the brand "
                      "background is shown in place of a generated image.")
            failed_at = stage
            break
        except Exception:  # noqa: BLE001 - the document is still built, honestly flagged
            calls += 1                      # the call was made (and may have been billed)
            logger.warning("document images: stage %s failed; brand background in the slots "
                           "that needed it", stage, exc_info=True)
            failed_at = stage
            break
    for sid in missing:
        shown = stages[sid][-1]             # a slot shows the image of its source's last stage
        data = None
        if run is not None and (failed_at is None or shown < failed_at):
            data = getattr(pipeline, _STAGE_STEPS[shown][1])(run)
        if data:
            images[sid] = data
            records[sid] = _image_record(run, shown, slots[sid][0].source)
            if shown > 1:
                # A later stage is composited ON the foundation and still contains it. Where
                # the picture is inside the image is recorded, so the slot is filled with the
                # subject — and a rebuild from the stored image treats it the same way.
                extent = brochure_render.subject_extent(
                    getattr(pipeline, _STAGE_STEPS[1][1])(run), data)
                if extent:
                    records[sid]["subject_box"] = [round(v, 4) for v in extent]
        else:
            records[sid] = {"kind": "stand_in", "reason": reason}
    return images, records, calls


# --- brand type + logo for a brochure --------------------------------------- #

# Weight words in a face name, most specific first ("extralight" before "light").
_WEIGHT_WORDS = (
    ("hairline", 100), ("thin", 100), ("extralight", 200), ("ultralight", 200),
    ("semibold", 600), ("demibold", 600), ("extrabold", 800), ("ultrabold", 800),
    ("light", 300), ("regular", 400), ("book", 400), ("medium", 500),
    ("black", 900), ("heavy", 900), ("bold", 700),
)
# The weight each type role asks the brand for.
_FONT_ROLE_WEIGHT = {"heading": 700, "strong": 600, "body": 400}


def _variant_weight(variant: dict) -> int:
    weight = variant.get("weight")
    if isinstance(weight, (int, float)) and not isinstance(weight, bool) and 1 <= weight <= 1000:
        return int(weight)
    name = "".join(ch for ch in str(variant.get("name") or variant.get("file") or "").lower()
                   if ch.isalpha())
    return next((w for word, w in _WEIGHT_WORDS if word in name), 400)


def _variant_upright(variant: dict) -> bool:
    text = f"{variant.get('style', '')} {variant.get('name', '')}".lower()
    return "italic" not in text and "oblique" not in text


def _brochure_font_files(pack: Any) -> dict[str, Optional[str]]:
    """The brand's own font file for each type role — the upright face nearest
    the role's weight: bold for headings, REGULAR for body copy wherever the
    brand has one (a brand that ships a single face uses it for both).
    ``None`` when the brand has no font file on disk at all."""
    fonts_dir = getattr(pack, "fonts_dir", None)
    faces: list[tuple[int, str]] = []
    for variant in (getattr(pack, "font_variants", None) or []):
        try:
            path = fonts_dir / variant["file"]
            if _variant_upright(variant) and path.exists():
                faces.append((_variant_weight(variant), str(path)))
        except Exception:  # noqa: BLE001 - one bad entry must not lose the family
            continue
    out: dict[str, Optional[str]] = {}
    for role, target in _FONT_ROLE_WEIGHT.items():
        if faces:
            # Nearest weight; on a tie the body leans lighter, headings heavier.
            out[role] = min(faces, key=lambda f: (abs(f[0] - target),
                                                  f[0] if role == "body" else -f[0]))[1]
        else:
            out[role] = _font_path(pack)
    return out


def _brochure_font_loader(pack: Any) -> tuple[Callable[[int, Optional[str]], Any], dict]:
    """``(font_loader, state)`` for the brochure layout. ``state["fallback"]``
    turns true if any role had to fall back to a non-brand typeface — the
    fallback is loaded AT THE REQUESTED SIZE (never Pillow's 10 px default)."""
    files = _brochure_font_files(pack)
    state = {"fallback": False}

    def load(size: int, role: Optional[str] = None):
        path = files.get(role or "body") or files.get("body")
        if path:
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:  # noqa: BLE001
                logger.warning("brochure: brand font %s could not be opened", path, exc_info=True)
        state["fallback"] = True
        try:
            return ImageFont.truetype("arial.ttf", size=size)
        except Exception:  # noqa: BLE001
            return ImageFont.load_default(size=size)

    return load, state


def _brochure_logo(pack: Any) -> Optional[bytes]:
    """The brand's logo for a brochure, or ``None`` when it has none.

    Same source the carousel builder uses — ``pipeline.brand_logo_png``, the
    logo on file for the brand — then the logo bundled with the brand pack (the
    documented offline fallback of ``BrandPack.logo_path``)."""
    png: Optional[bytes] = None
    try:
        from .. import pipeline

        png = pipeline.brand_logo_png(getattr(pack, "id", None))
    except Exception:  # noqa: BLE001 - a logo lookup must never block the document
        logger.warning("brochure: brand logo lookup failed", exc_info=True)
    if png:
        return png
    try:
        path = getattr(pack, "logo_path", None)
        if path is not None and path.is_file():
            return path.read_bytes()
    except Exception:  # noqa: BLE001
        logger.warning("brochure: bundled brand logo unreadable", exc_info=True)
    return None


def _brochure_logo_variants(pack: Any) -> list[bytes]:
    """The other variants of the brand mark the kit ships (wordmark, stacked,
    icon, light and dark versions) — the files of ``pack.logo_dir``, in name
    order, at most the spec's ``logo.max_variants``. The layout picks, per
    place, the one that suits it; the kit's own chosen logo
    (:func:`_brochure_logo`) stays first in line. ``[]`` when the kit has none."""
    folder = getattr(pack, "logo_dir", None)
    out: list[bytes] = []
    try:
        if folder is None or not folder.is_dir():
            return out
        chosen = getattr(pack, "logo_path", None)
        for path in sorted(folder.iterdir()):
            if len(out) >= int(brochure_render.SPEC["logo"]["max_variants"]):
                break
            if path.suffix.lower() in (".png", ".webp", ".jpg", ".jpeg") and path != chosen \
                    and path.is_file():
                out.append(path.read_bytes())
    except Exception:  # noqa: BLE001 - variants are a nicety; the chosen logo still stands
        logger.warning("brochure: brand logo variants unreadable", exc_info=True)
    return out


# --- brochure + flyer build -------------------------------------------------- #

# Page rasters are painted at ``brochure_render.PRINT_DPI`` and embedded as JPEG
# (lossless PNG pages made tens-of-MB PDFs). Quality 88 with full-resolution
# chroma keeps coloured type clean at 0.3–0.9 MB a page as measured (a
# five-page brochure is 3.4–3.9 MB).
# (The numbers are data: ``render_spec.json`` → ``output``.)
_OUTPUT: dict = brochure_render.SPEC["output"]
_PDF_JPEG_QUALITY: int = int(_OUTPUT["pdf_jpeg_quality"])
# Per-page preview images returned beside the PDF (screen-sized, not print).
_PREVIEW_MAX_W: int = int(_OUTPUT["preview_max_width_px"])
_PREVIEW_JPEG_QUALITY: int = int(_OUTPUT["preview_jpeg_quality"])

# Per-page flags the UI shows on a page. code → plain message.
_FLAG_MESSAGES = {
    "text_shrunk": "The text on this page was set smaller than its normal size so it would "
                   "fit. Shorten the copy for larger type.",
    "no_logo": "The brand kit has no logo, so this page has none.",
    "stand_in_image": "The image for this page was not generated; the brand background is "
                      "shown in its place.",
    "no_brand_gradient": "The brand kit has no gradient colours, so this page is drawn in neutral "
                         "greys instead of brand colours.",
}

_AUTO = object()   # "resolve the brand's logo yourself"

# The documents this engine lays out as pages: how a plan becomes pages (code),
# and — from ``render_spec.json`` → ``documents`` — the page size used when
# neither the caller nor the plan names one and the most image-model calls one
# build may make.
_COMPOSERS: dict[str, Callable[[Any], list]] = {
    "brochure": brochure_layout.compose_brochure,
    "flyer": brochure_layout.compose_flyer,
}
_DOCUMENTS: dict[str, dict[str, Any]] = {
    kind: {"compose": _COMPOSERS[kind], **entry}
    for kind, entry in brochure_render.spec_table(brochure_render.SPEC["documents"]).items()
    if kind in _COMPOSERS}
# What a photo slot can be for → the pipeline stages that produce it.
_IMAGE_SOURCES: dict[str, dict] = brochure_render.spec_table(brochure_render.SPEC["image_sources"])


def check_spec(spec: dict, where: str = "render_spec.json") -> None:
    """The half of the spec's validation only the builder can do: every
    document kind it builds is in the spec (and the spec names none it cannot
    build), and every stage an image source asks for is one it can run. Run at
    import, so a disagreement is a ``brochure_render.SpecError`` then — not a
    ``KeyError`` in the middle of a build."""
    documents = brochure_render.spec_table(spec["documents"])
    for kind in sorted(set(_COMPOSERS) - set(documents)):
        raise brochure_render.SpecError(f"{where}: documents.{kind} is missing")
    for kind in sorted(set(documents) - set(_COMPOSERS)):
        raise brochure_render.SpecError(
            f"{where}: documents.{kind} names a document this builder cannot build "
            f"(it builds: {', '.join(sorted(_COMPOSERS))})")
    for name, source in brochure_render.spec_table(spec["image_sources"]).items():
        for stage in source["stages"]:
            if stage not in _STAGE_STEPS:
                raise brochure_render.SpecError(
                    f"{where}: image_sources.{name}.stages asks for stage {stage}; the image "
                    f"pipeline has stages {', '.join(str(s) for s in sorted(_STAGE_STEPS))}")


check_spec(brochure_render.SPEC)

# Optional per-page callback — ``on_page(done, total)`` after each page is painted.
OnPage = Optional[Callable[[int, int], None]]


def _flag(code: str, message: Optional[str] = None) -> dict:
    return {"code": code, "message": message or _FLAG_MESSAGES[code]}


def _copy_source(plan: Any) -> str:
    """Who wrote the words, from ``plan["source"]``: ``llm`` | ``manual`` |
    ``template`` (the old canned fallback) | ``unknown``."""
    source = str((plan or {}).get("source") or "").strip().lower() if isinstance(plan, dict) else ""
    if source in ("llm", "agent+llm"):
        return "llm"
    if source == "manual":
        return "manual"
    if source in ("deterministic", "template"):
        return "template"
    return "unknown"


_COPY_REASONS = {
    "manual": "The words in this {doc} were written by the user, not by a model.",
    "template": "The words in this {doc} came from a built-in template, not from a model.",
    "unknown": "The plan does not say who wrote the words in this {doc}, so they are not "
               "credited to a model.",
}


def _document_page_spec(kind: str, plan: Any,
                        page_size: Optional[str]) -> "brochure_render.PageSpec":
    """Page size: the caller's ``page_size``, else ``plan["page_size"]``, else
    the document's default (the legacy 4:5 page for a brochure, Letter for a
    flyer). Unknown names are a ``ValueError``."""
    chosen = page_size if page_size is not None else (
        plan.get("page_size") if isinstance(plan, dict) else None)
    if chosen in (None, ""):
        chosen = _DOCUMENTS[kind]["default_page_size"]
    return brochure_render.page_spec(chosen)


def check_fit(kind: str, plan: dict[str, Any], pack: Any, *,
              page_size: Optional[str] = None) -> dict:
    """Will this plan's copy fit this brand's type on this paper?

    ``kind`` is ``"brochure"`` or ``"flyer"``. Pure measurement — no image
    call, no Firestore, no storage — so it can run before generation and after
    every copy edit. Returns ``brochure_layout.fit_report``: per rendered page
    and per piece of copy, ``fits`` at the normal size, fits only ``shrunk``,
    or ``overflow`` (cannot fit at the minimum size, with roughly how many
    characters over), plus ``ok`` and user-facing ``errors`` naming each page
    and slot.

    Raises ``brochure_layout.BrochurePlanError`` (a ``ValueError`` carrying
    ``page_index``, ``slot_key`` and ``chars_over``) when the plan's shape or
    types are wrong, and ``ValueError`` for an unknown kind or page size."""
    if kind not in _DOCUMENTS:
        raise ValueError(f"No fit check for creative type: {kind}")
    pages = _DOCUMENTS[kind]["compose"](plan)
    spec = _document_page_spec(kind, plan, page_size)
    font_loader, _state = _brochure_font_loader(pack)
    return brochure_layout.fit_report(pages, spec=spec, palette=_brand_palette(pack),
                                      font_loader=font_loader)


def check_brochure_fit(plan: dict[str, Any], pack: Any, *,
                       page_size: Optional[str] = None) -> dict:
    """:func:`check_fit` for a brochure (the name this had before flyers)."""
    return check_fit("brochure", plan, pack, page_size=page_size)


def _require_reportlab(what: str) -> None:
    if not _reportlab_available():
        raise RuntimeError(
            f"{what} (PDF) generation needs reportlab — add it to requirements "
            "and `pip install reportlab`."
        )


def build_brochure_pdf(plan: dict[str, Any], pack: Any,
                       on_artifact: OnArtifact = None, *,
                       page_size: Optional[str] = None,
                       photos: Optional[dict[str, bytes]] = None,
                       owner: Optional[dict] = None,
                       on_page: OnPage = None,
                       photo_sources: Optional[dict[str, dict]] = None) -> list[Artifact]:
    """A designed brochure as one PDF.

    ``page_size`` is ``"letter"``, ``"a4"`` or ``"legacy"`` (the 4:5 page this
    rail always made — the default when neither the caller nor
    ``plan["page_size"]`` names one). Pages are RASTER, painted at
    ``brochure_render.PRINT_DPI``; the PDF carries title/author metadata, link
    annotations over the contact details and an invisible text layer aligned
    with the words it mirrors. It is not vector type.

    The plan is validated and fully laid out BEFORE any image is requested, so
    a plan that cannot be rendered (wrong shape, copy that cannot fit) raises
    ``brochure_layout.BrochurePlanError`` without spending an image call.

    Images come from the four-step pipeline, one base per document — see
    :func:`build` for ``owner``, ``photos``, ``photo_sources`` and ``on_page``.

    The returned artifact also carries, for the API layer to expose:
    ``artifact_pages(art)`` — per page: index, plan index, title, photo slot,
    where its image came from, flags and a preview image —,
    ``artifact_previews(art)`` — just the preview images — and
    ``artifact_photos(art)`` — the images it used, to pass back as ``photos``."""
    _require_reportlab("Brochure")
    artifact, _previews = _designed_document(
        "brochure", plan, pack, page_size=page_size, photos=photos, owner=owner,
        on_page=on_page, photo_sources=photo_sources)
    return _emit(on_artifact, [artifact])


def build_flyer_pdf(plan: dict[str, Any], pack: Any,
                    on_artifact: OnArtifact = None, *,
                    page_size: Optional[str] = None,
                    photos: Optional[dict[str, bytes]] = None,
                    owner: Optional[dict] = None,
                    on_page: OnPage = None,
                    photo_sources: Optional[dict[str, dict]] = None) -> list[Artifact]:
    """A one-page flyer as a PDF — the same engine, rules and guarantees as
    :func:`build_brochure_pdf` (validated and laid out before any image call;
    nothing invented, clipped or dropped; contrast, logo, links, flags).

    The plan is the flat flyer shape (``variant`` event | service | promo,
    ``headline``, ``highlight``, ``subhead``, ``details``, ``bullets``,
    ``price_line``, ``cta``, ``contact``, ``bg``). ``page_size`` is
    ``"letter"`` (the default), ``"a4"`` or ``"legacy"``. Its one image is the
    photo slot ``"flyer"``."""
    _require_reportlab("Flyer")
    artifact, _previews = _designed_document(
        "flyer", plan, pack, page_size=page_size, photos=photos, owner=owner,
        on_page=on_page, photo_sources=photo_sources)
    return _emit(on_artifact, [artifact])


def _designed_document(kind: str, plan: dict[str, Any], pack: Any, **options: Any
                       ) -> tuple[Artifact, list[Artifact]]:
    """Validate → lay out → (only then) resolve images → paint → assemble.
    Returns the PDF artifact and its per-page preview images.

    A build that fails says what it had already spent: the exception carries
    ``image_calls`` (0 for a plan refused before any image was requested)."""
    spent = {"image_calls": 0}
    try:
        return _design_document(kind, plan, pack, spent, **options)
    except Exception as exc:
        if getattr(exc, "image_calls", None) is None:
            exc.image_calls = spent["image_calls"]      # type: ignore[attr-defined]
        raise


def _design_document(kind: str, plan: dict[str, Any], pack: Any, spent: dict, *,
                     page_size: Optional[str] = None, logo_png: Any = _AUTO,
                     photos: Optional[dict[str, bytes]] = None,
                     owner: Optional[dict] = None, on_page: OnPage = None,
                     photo_sources: Optional[dict[str, dict]] = None,
                     ) -> tuple[Artifact, list[Artifact]]:
    pages = _DOCUMENTS[kind]["compose"](plan)
    spec = _document_page_spec(kind, plan, page_size)
    font_loader, font_state = _brochure_font_loader(pack)
    if logo_png is _AUTO:
        chosen = _brochure_logo(pack)
        logo: Any = [chosen, *_brochure_logo_variants(pack)] if chosen else None
    else:
        logo = logo_png
    palette = _brand_palette(pack)
    layouts = brochure_layout.layout_brochure(
        pages, spec=spec, palette=palette, font_loader=font_loader, logo=logo)
    has_logo = any(lay.logo_box is not None for lay in layouts)

    # Everything above is pure. From here on images may be requested.
    images, records, image_calls = _document_images(
        layouts, pack, owner=owner, photos=photos, photo_sources=photo_sources,
        budget=_DOCUMENTS[kind].get("image_calls"))
    spent["image_calls"] = image_calls
    decoded = {sid: brochure_render.decode_image(data) for sid, data in images.items()}

    brand_name = getattr(pack, "name", "") or ""
    assembled: list[tuple[bytes, Any]] = []
    page_records: list[dict] = []
    previews: list[Artifact] = []
    for i, layout in enumerate(layouts):
        slot = layout.photo
        photo = decoded.get(slot.id) if slot is not None else None
        record = dict(records[slot.id]) if slot is not None and slot.id in records else None
        image = brochure_layout.render_layout(
            layout, photo=photo, subject=(record or {}).get("subject_box"))
        assembled.append((brochure_render.to_jpeg(image, quality=_PDF_JPEG_QUALITY), layout))
        preview: Artifact = (
            f"page-{i + 1:02d}.jpg",
            brochure_render.to_jpeg(image, quality=_PREVIEW_JPEG_QUALITY, max_w=_PREVIEW_MAX_W),
            "image/jpeg")
        previews.append(preview)
        flags: list[dict] = []
        if layout.text_shrunk:
            flags.append(_flag("text_shrunk"))
        if not has_logo:
            flags.append(_flag("no_logo"))
        if palette["neutral"]:
            flags.append(_flag("no_brand_gradient"))
        if record is not None and (record.get("stand_in") or record["kind"] == "stand_in"):
            flags.append(_flag("stand_in_image", record.get("reason")))
        page_records.append({
            "index": i + 1, "plan_index": layout.plan_index, "template": layout.template,
            "title": layout.title, "continued": layout.continued,
            "photo_slot": slot.id if record is not None else None, "image": record,
            "flags": flags, "preview": preview})
        if on_page:
            try:
                on_page(i + 1, len(layouts))
            except Exception:  # noqa: BLE001 - progress is best-effort
                logger.warning("on_page callback failed", exc_info=True)

    title = brochure_render.normalise(pages[0].get("heading"))
    pdf = _assemble_brochure_pdf(
        assembled, spec, title=title or brand_name, author=brand_name,
        subject=brochure_render.normalise(pages[0].get("subtitle") or pages[0].get("subhead")))
    art: Artifact = (_slug(title or kind) + ".pdf", pdf, "application/pdf")

    # Provenance. ``ai`` is true only when the words AND every image came from
    # a model — a PDF is never called AI-made on the strength of its images.
    copy_source = _copy_source(plan)
    reasons: list[str] = []
    if copy_source != "llm":
        reasons.append(_COPY_REASONS[copy_source].format(doc=kind))
    image_reasons: list[str] = []
    for record in records.values():
        made = record["kind"] in _IMAGE_SOURCES and not record.get("stand_in")
        why = None if made else (record.get("reason") or _SUPPLIED_REASON)
        if why and why not in image_reasons:
            image_reasons.append(why)
    reasons.extend(image_reasons)
    warnings = [w for layout in layouts for w in layout.warnings]
    if font_state["fallback"]:
        warnings.append("A brand font could not be loaded, so a default typeface was used.")
    if palette["neutral"]:
        warnings.append(_FLAG_MESSAGES["no_brand_gradient"])
    out = _ProvenancedArtifact(art, {
        "ai": not reasons,
        "fallback_reason": " ".join(reasons) or None,
        "document": kind,
        "copy_source": copy_source,
        "photos_ai": not image_reasons,
        "photo_calls": image_calls,
        "photos": {sid: dict(record) for sid, record in records.items()},
        "logo": has_logo,
        "logo_reason": None if has_logo else _FLAG_MESSAGES["no_logo"],
        "brand_colours": not palette["neutral"],
        "page_size": spec.name,
        "dpi": spec.dpi,
        "page_count": len(layouts),
        "pages": [{k: v for k, v in rec.items() if k != "preview"} for rec in page_records],
        "warnings": warnings,
    })
    out.pages = page_records
    out.photos = dict(images)
    return out, previews


def artifact_pages(art: Artifact) -> list[dict]:
    """Per-page results of a built brochure or flyer: ``index`` (1-based),
    ``plan_index`` (0 = the cover, or the flyer; 1..n = the plan's ``pages`` in
    order — a continuation page carries the index of the page it continues),
    ``template``, ``title``, ``continued``, ``photo_slot`` (the id of the
    page's IMAGE slot — ``"cover"`` | ``"flyer"`` … — or ``None``: a page with
    no slot, or one whose band the renderer draws from the kit's colours, has
    no image to store or pass back), ``image`` (where that image came from: ``{"kind": "photo" |
    "brand_background", "gd_run_id", "stage", "attempt", "model", "provider"}``,
    or ``{"kind": "stand_in", "reason"}``; ``None`` without a slot), ``flags``
    (``[{"code", "message"}]`` with codes ``text_shrunk`` | ``no_logo`` |
    ``stand_in_image`` | ``no_brand_gradient``) and ``preview`` (a ``(name, bytes, "image/jpeg")``
    artifact). ``[]`` for anything else."""
    return list(getattr(art, "pages", None) or [])


def artifact_previews(art: Artifact) -> list[Artifact]:
    """The per-page preview images of a built brochure or flyer, in page order."""
    return [rec["preview"] for rec in artifact_pages(art)]


def artifact_photos(art: Artifact) -> dict[str, bytes]:
    """The images a built brochure or flyer used, by photo-slot id (``"cover"``,
    ``"closing"``, ``"flyer"``) — store them and pass them back as ``photos=``
    to rebuild (after a copy edit, say) without a single image call. A slot
    that shows the brand background because nothing was generated is absent.
    ``{}`` for anything else."""
    return dict(getattr(art, "photos", None) or {})


def artifact_photo_sources(art: Artifact) -> dict[str, dict]:
    """Where each of :func:`artifact_photos`' images came from, by slot id —
    pass it back as ``photo_sources=`` beside ``photos=`` so a rebuild keeps
    saying which run and model made its images."""
    return {rec["photo_slot"]: dict(rec["image"]) for rec in artifact_pages(art)
            if rec.get("photo_slot") and rec.get("image")
            and rec["photo_slot"] in (getattr(art, "photos", None) or {})}


def _winansi(text: str) -> bool:
    """Whether the PDF's built-in Helvetica can carry ``text`` (cp1252)."""
    try:
        text.encode("cp1252")
        return True
    except UnicodeEncodeError:
        return False


def _assemble_brochure_pdf(pages: list[tuple[bytes, Any]], spec: Any, *, title: str,
                           author: str, subject: str = "") -> bytes:
    """One full-page JPEG per page, plus what makes the PDF usable on screen:

    * document metadata (title, author) from the plan and the brand;
    * a link annotation over every contact detail that can be opened (URL,
      e-mail, phone), at the place it is printed;
    * an INVISIBLE text layer (render mode 3), each line at its own baseline
      and stretched to its own printed width, so selecting or searching lands
      on the words it mirrors. Only text the page shows goes in; a line the
      built-in font cannot encode is left out rather than written as garbage.
    """
    from reportlab import rl_config
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas

    page_w, page_h = spec.width_pt, spec.height_pt
    k = 1.0 / spec.scale        # pixels → points
    buf = io.BytesIO()
    # reportlab wraps every stream in ASCII85 by default — a 25% larger file for
    # nothing (the page JPEGs are the file). Write binary streams instead. The
    # switch is process-wide; a PDF another thread writes meanwhile is valid
    # either way, only its encoding differs.
    a85_before = rl_config.useA85
    rl_config.useA85 = 0
    try:
        c = canvas.Canvas(buf, pagesize=(page_w, page_h))
        c.setTitle(title or author or "Brochure")
        if author:
            c.setAuthor(author)
            c.setCreator(author)
        if subject:
            c.setSubject(subject)
        for jpeg, layout in pages:
            c.drawImage(ImageReader(io.BytesIO(jpeg)), 0, 0, width=page_w, height=page_h,
                        preserveAspectRatio=False)
            for block in layout.texts:
                size_pt = block.size * k
                for line in block.lines:
                    text = line.text
                    if not text.strip() or not _winansi(text):
                        continue
                    natural = stringWidth(text, "Helvetica", size_pt)
                    if natural <= 0:
                        continue
                    t = c.beginText(line.x * k, page_h - line.baseline * k)
                    t.setTextRenderMode(3)  # invisible — the visible type is in the image
                    t.setFont("Helvetica", size_pt)
                    t.setHorizScale(100.0 * (line.width * k) / natural)
                    t.textOut(text)
                    c.drawText(t)
            for (x0, y0, x1, y1), uri in layout.links:
                c.linkURL(uri, (x0 * k, page_h - y1 * k, x1 * k, page_h - y0 * k),
                          relative=0, thickness=0)
            c.showPage()
        c.save()
    finally:
        rl_config.useA85 = a85_before
    return buf.getvalue()


def build_presentation_pptx(plan: dict[str, Any], pack: Any,
                            on_artifact: OnArtifact = None) -> list[Artifact]:
    try:
        from pptx import Presentation
        from pptx.dml.color import RGBColor
        from pptx.util import Inches, Pt
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "Presentation (PPTX) generation needs python-pptx — add it to "
            "requirements and `pip install python-pptx`."
        ) from exc

    pal = _brand_palette(pack)
    deep = RGBColor(*_hex_to_rgb(pal["deep"]))
    accent = RGBColor(*_hex_to_rgb(pal["accent"]))
    ink = RGBColor(*_hex_to_rgb(pal["text"]))
    font_name = getattr(pack, "font_family", None) or "Calibri"

    prs = Presentation()
    prs.slide_width = Inches(13.333)   # 16:9
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    def _band(slide) -> None:
        from pptx.enum.shapes import MSO_SHAPE
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, prs.slide_width, Inches(0.35))
        bar.fill.solid()
        bar.fill.fore_color.rgb = accent
        bar.line.fill.background()

    slides = plan.get("slides", [])
    for i, sl in enumerate(slides):
        slide = prs.slides.add_slide(blank)
        is_title = i == 0
        _band(slide)
        # Title
        tb = slide.shapes.add_textbox(Inches(0.8), Inches(0.9 if is_title else 0.7),
                                      Inches(11.7), Inches(2.0 if is_title else 1.2))
        tf = tb.text_frame
        tf.word_wrap = True
        tf.text = sl.get("title", "")
        p = tf.paragraphs[0]
        p.font.size = Pt(40 if is_title else 30)
        p.font.bold = True
        p.font.name = font_name
        p.font.color.rgb = deep
        # Bullets
        bullets = sl.get("bullets") or []
        if bullets:
            bb = slide.shapes.add_textbox(Inches(0.9), Inches(3.0 if is_title else 2.2),
                                          Inches(11.5), Inches(4.0))
            btf = bb.text_frame
            btf.word_wrap = True
            for j, b in enumerate(bullets):
                para = btf.paragraphs[0] if j == 0 else btf.add_paragraph()
                para.text = f"•  {b}"
                para.font.size = Pt(20 if is_title else 18)
                para.font.name = font_name
                para.font.color.rgb = ink if not is_title else accent
                para.space_after = Pt(10)
        notes = sl.get("notes")
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    buf = io.BytesIO()
    prs.save(buf)
    title = slides[0].get("title", "presentation") if slides else "presentation"
    return _emit(on_artifact, [(_slug(title) + ".pptx",
                                buf.getvalue(),
                                "application/vnd.openxmlformats-officedocument.presentationml.presentation")])


# --------------------------------------------------------------------------- #
# Dispatch + packaging
# --------------------------------------------------------------------------- #

_BUILDERS = {
    "carousel": build_carousel_frames,
    "blog": build_blog_images,
    "brochure": build_brochure_pdf,
    "flyer": build_flyer_pdf,
    "presentation": build_presentation_pptx,
}


def build(creative_type: str, plan: dict[str, Any], pack: Any,
          on_artifact: OnArtifact = None, *,
          page_size: Optional[str] = None,
          photos: Optional[dict[str, bytes]] = None,
          owner: Optional[dict] = None,
          on_page: OnPage = None,
          photo_sources: Optional[dict[str, dict]] = None) -> list[Artifact]:
    """Render a reviewed plan into one or more downloadable artifacts.

    ``on_artifact`` (optional) is called for each artifact the moment it is ready,
    so the caller can persist + show it while the rest of the set is still rendering.

    ``owner`` is ``{"user_id": ..., "brand_id": ...}`` — who the image-pipeline
    runs behind this build are recorded under. A brochure or flyer that has an
    image to generate (a photo slot not supplied in ``photos``) and no owner
    raises :class:`OwnerRequired` before any image call — a forgotten owner is
    a programming error, never a silent stand-in. An ``owner["brand_id"]``
    that is not ``pack``'s brand is a ``ValueError``.

    The rest apply to a brochure or flyer only (a ``ValueError`` otherwise):

    * ``page_size`` — ``"letter"`` | ``"a4"`` | ``"legacy"``.
    * ``photos`` — images by photo-slot id (``"cover"``, ``"closing"``,
      ``"flyer"``). A slot present here is NOT generated; with every slot
      supplied the build makes no image call at all. Take them from
      ``artifact_photos(art)`` of an earlier build.
    * ``photo_sources`` — where those images came from, by slot id
      (``artifact_photo_sources(art)`` of that earlier build), so the rebuilt
      pages keep their run / model record. Without it a supplied image is
      recorded as ``{"kind": "supplied"}`` and not credited to the model.
    * ``on_page`` — ``on_page(done, total)`` after each page is painted.
    """
    builder = _BUILDERS.get(creative_type)
    if not builder:
        raise ValueError(f"No document builder for creative type: {creative_type}")
    if creative_type in _DOCUMENTS:
        return builder(plan, pack, on_artifact=on_artifact, page_size=page_size, photos=photos,
                       owner=owner, on_page=on_page, photo_sources=photo_sources)
    for name, value in (("page_size", page_size), ("photos", photos), ("on_page", on_page),
                        ("photo_sources", photo_sources)):
        if value is not None:
            raise ValueError(f"{name} applies to a brochure or flyer, not to a {creative_type}.")
    if creative_type == "carousel":
        return builder(plan, pack, on_artifact=on_artifact, owner=owner)
    return builder(plan, pack, on_artifact=on_artifact)


def _slug(text: str) -> str:
    import re
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "creative"


def zip_artifacts(artifacts: list[Artifact], archive_name: str = "creative") -> Artifact:
    """Bundle multiple artifacts (e.g. carousel frames) into one .zip artifact."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data, _mime in artifacts:
            zf.writestr(name, data)
    bundle = (f"{_slug(archive_name)}.zip", buf.getvalue(), "application/zip")
    # The bundle is only as AI-made as its least AI-made member.
    provs = [artifact_provenance(a) for a in artifacts]
    if not any(provs):
        return bundle
    stand_ins = [a[0] for a, p in zip(artifacts, provs) if p and not p["ai"]]
    if stand_ins:
        return _stand_in(bundle, f"{len(stand_ins)} of {len(artifacts)} files in this bundle "
                                 f"are stand-ins, not AI images: {', '.join(stand_ins)}.")
    return _from_model(bundle)
