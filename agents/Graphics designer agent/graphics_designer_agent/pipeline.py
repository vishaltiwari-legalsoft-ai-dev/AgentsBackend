"""Pipeline state machine (spec §4) — generate / approve / back, with mandatory
image chaining (§2.5) and the deterministic Stage-4 composite (§5.4).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import uuid
from dataclasses import asdict
from io import BytesIO

from . import registry
from .providers import GD_AGENT_ID as _GD_AGENT_ID
from .providers import ImageProvider, get_provider
from .runs import (
    STATE_FOR_STAGE_CONFIG,
    STATE_FOR_STAGE_REVIEW,
    create_run,
    now_iso,
    read_artifact,
    save_artifact,
    save_run,
)
from .stage1_gradient import substitute_stage1
from .stage2_element import place_subject, substitute_stage2
from .stage3_text import layout as gd_layout
from .stage3_text import render, text_optimizer, text_overlay
from .stage3_text.style_options import DEFAULT_TEXT_SIZE_PCT
from .stage4_logo.compositor import composite_logo, logo_placement
from .tokens import (
    ASPECT_RATIOS,
    DEFAULT_AR,
    DEFAULT_CTA_PLACEMENT,
    DEFAULT_FONT,
    DEFAULT_TEXT_PLACEMENT,
)

# Resolution requested from the image model per stage (OpenRouter image_config
# image_size). Two profiles, selected by GD_IMAGE_QUALITY:
#
#   "social" (DEFAULT) — tuned for social delivery (~1080px feeds): a 1K gradient
#     base + 2K photo. 2K (2048px) is already ~2x what the feed shows and keeps the
#     Pro image model fast. Stage 3 never calls the model (deterministic overlay);
#     Stage 4's size only applies on the AI-compositor path.
#   "max" — print/large-format grade: 2K base + 4K downstream. Noticeably slower.
#
# Explicitly setting a size matters regardless of profile: the model defaults to
# 1K when image_size is unset, which is the real cause of "soft" output.
_IMAGE_QUALITY = (os.environ.get("GD_IMAGE_QUALITY") or "social").strip().lower()
STAGE_IMAGE_SIZE = (
    {1: "2K", 2: "4K", 3: "4K", 4: "4K"}
    if _IMAGE_QUALITY == "max"
    else {1: "1K", 2: "2K", 3: "2K", 4: "2K"}
)

# References (e.g. the Stage-1 gradient chained into Stage 2) only need to convey
# composition + colour, not pixel detail — so we downscale them before upload.
# This trims request size + the model's ingest time without affecting the fresh
# output the model generates.
REFERENCE_MAX_SIDE = 1024

# Upper bound on the deterministic render width (px). The Stage-2 photo can come
# back at the model's full 4K; we keep that resolution through the Stage-3 text
# overlay and the Stage-4 logo composite instead of crushing it to the 1080-px AR
# preset (the old behaviour, which downsized a 4K base — and any high-res logo —
# back to ~1080 before compositing). Bounded so a pathologically large source
# can't blow up memory.
MAX_RENDER_WIDTH = 4096

# This pipeline IS the Graphic Designer agent ("a1" in the agent catalog). The id
# lets the provider resolve this agent's per-agent image-model override set by the
# creator in the Agent Configuration panel, falling back to the global default.
# Re-exported from providers so the whole package shares one definition.
GD_AGENT_ID = _GD_AGENT_ID

# The studio editor produces vertical social posts, so its reference precedent is
# drawn from the social-story bucket of the Brand Reference Library.
STUDIO_CREATIVE_TYPE = "social_story"

logger = logging.getLogger("graphics_designer.pipeline")


def _model_stamp(provider) -> dict:
    """``{"model": id}`` for an attempt a real image model produced — the model
    actually called (the provider never swaps models), so a run records which
    model made each image. Empty for the mock / when unresolved."""
    model = getattr(provider, "model", None)
    return {"model": model} if isinstance(model, str) and model else {}


def _optimizer_enabled() -> bool:
    """Stage-3 Text Optimizer master switch (spec 2026-07-14). Default ON;
    ``GD_TEXT_OPTIMIZER=0`` restores the deterministic-only Stage 3 exactly."""
    return (os.environ.get("GD_TEXT_OPTIMIZER") or "1").strip() != "0"


def stage3_config_hash(run: dict) -> str:
    """Fingerprint of everything that shapes the Stage-3 composite. Stamped on
    styled attempts so approve can reject a stale render instead of silently
    approving a polish of an arrangement the user has since changed."""
    cfg = run.get("config") or {}
    subset = {k: cfg.get(k) for k in (
        "tokens", "element_styles", "subheadings", "layout",
        "shapes", "elements", "font", "polish_notes", "aspect_ratio",
    )}
    return _sha(json.dumps(subset, sort_keys=True, ensure_ascii=False, default=str))


def _reference_grounding(run: dict) -> str:
    """On-brand reference precedent for this run, as a prompt-ready block.

    Looks up the run's brand + the studio creative type in the Brand Reference
    Library (Drive-synced precedent) and returns a grounding block to append to
    the Stage-2 scene prompt. Fully best-effort: any failure — library not
    importable, empty index, no GCS — returns ``""`` and never breaks generation.
    """
    try:
        from . import reference_library as rl

        records = _brand_reference_records(run.get("brand_id"), rl)
        if not records:
            return ""
        cfg = run.get("config") or {}
        tk = cfg.get("tokens") or {}
        brief = " ".join(
            str(tk.get(k, "")) for k in ("headline", "highlight", "subtext1", "subtext2", "cta")
        ).strip()
        hits = rl.retrieve_for_generation(
            records,
            brand_id=run.get("brand_id"),
            creative_type=STUDIO_CREATIVE_TYPE,
            brief=brief,
            k=3,
            style_k=2,
            # Browser uploads (either ``kind``, any ``creative_type``) ground
            # the brand: they are what a member chose for it, not a Drive
            # folder whose name happened to match the studio type.
            include_sources=("upload",),
        )
        if not hits:
            return ""
        return rl.summarize_for_prompt(hits)
    except Exception:  # noqa: BLE001 - grounding is additive; never fail generation
        return ""


def _brand_reference_records(brand_id: str | None, rl) -> list[dict]:
    """Every reference the run's brand may ground on: the browser-uploaded
    references (Firestore, via ``firestore_repo.references_for_brand``) merged
    ahead of the Drive-synced JSON index. The JSON index alone is what this
    used to read, so a brand whose references were only ever uploaded from the
    UI got no grounding at all.

    The Firestore half is additive and best-effort: if the app layer is not
    importable (standalone package) or the read fails, the legacy records
    still serve — never fewer references than before this existed.
    """
    legacy = rl.load_index(rl.default_base_dir())
    if not brand_id:
        return legacy
    try:
        from app.services.firestore_repo import references_for_brand

        merged = references_for_brand(brand_id, legacy_records=legacy)
    except Exception as exc:  # noqa: BLE001 - legacy grounding must survive a Firestore miss
        logger.warning("uploaded references unavailable for %r; using the JSON index: %s",
                       brand_id, exc)
        return legacy
    for rec in merged:
        # Uploaded docs carry width/height, not the ingest-time derived fields
        # the prompt block prints; fill those in so the block reads cleanly.
        if not rec.get("aspect_ratio") and rec.get("width") and rec.get("height"):
            rec["aspect_ratio"] = rl.aspect_ratio_str(int(rec["width"]), int(rec["height"]))
        if not rec.get("summary"):
            rec["summary"] = rec.get("note") or f"uploaded {rec.get('kind') or 'reference'}"
    return merged


class PipelineError(Exception):
    """Raised for invalid pipeline transitions (mapped to HTTP 409/400)."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _stage_ar(run: dict) -> str:
    """The AR token the user selected for this run (validated against presets)."""
    ar = run["config"]["aspect_ratio"]
    return ar if ar in ASPECT_RATIOS else DEFAULT_AR


def _resolve_overlay_spec(run: dict) -> dict:
    """Build the deterministic Stage-3 renderer spec from the run config.

    Resolves the headline (+ inline highlight), the dynamic sub-heading list and
    the CTA into the shape ``text_overlay.render_overlay`` expects. Tolerant of
    older runs that still carry the legacy ``subtext1``/``subtext2`` tokens."""
    cfg = run["config"]
    pack = registry.get_pack(run.get("brand_id"))
    tk = cfg.get("tokens") or {}
    styles = cfg.get("element_styles") or {}
    base_font = cfg.get("font") or pack.default_font
    sizes = DEFAULT_TEXT_SIZE_PCT

    def off(s: dict) -> tuple[int, int]:
        return (int(s.get("offset_x", 0) or 0), int(s.get("offset_y", 0) or 0))

    hs = styles.get("headline") or {}
    his = styles.get("highlight") or {}
    cs = styles.get("cta") or {}

    headline = {
        "text": tk.get("headline", ""), "highlight": tk.get("highlight", ""),
        "font": hs.get("font") or base_font,
        "size_pct": float(hs.get("size_pct", sizes["headline"])),
        "color": hs.get("color", "dark"),
        "highlight_color": his.get("color", "gradient"),
        "align": hs.get("align"),
        "placement": hs.get("placement", DEFAULT_TEXT_PLACEMENT),
        "offset": off(hs),
    }

    raw_subs = cfg.get("subheadings")
    if raw_subs is None:  # legacy run — fall back to the old two subtext tokens
        raw_subs = [{"text": tk.get("subtext1", "")}, {"text": tk.get("subtext2", "")}]
    subheadings = [
        {
            "text": s["text"], "font": s.get("font") or base_font,
            "size_pct": float(s.get("size_pct", sizes["subheading"])),
            "color": s.get("color", "dark"),
            "align": s.get("align"),
            "placement": s.get("placement", DEFAULT_TEXT_PLACEMENT),
            "offset": off(s),
        }
        for s in raw_subs if (s.get("text") or "").strip()
    ]

    cta = {
        "text": tk.get("cta", ""), "font": cs.get("font") or base_font,
        "size_pct": float(cs.get("size_pct", sizes["cta"])),
        "placement": cs.get("placement", DEFAULT_CTA_PLACEMENT),
        "offset": off(cs),
    }
    return {"headline": headline, "subheadings": subheadings, "cta": cta}


def _stage_dims(run: dict, stage: int) -> tuple[int, int]:
    # Every stage now honours the user's selected aspect ratio — including Stage 1,
    # which previously hard-locked to 16:9 (§6.2).
    ar = ASPECT_RATIOS.get(run["config"]["aspect_ratio"], ASPECT_RATIOS[DEFAULT_AR])
    return (ar["w"], ar["h"])


def _approved_png(run: dict, stage: int) -> bytes | None:
    appr = run["stages"][str(stage)]["approved"]
    if not appr:
        return None
    return read_artifact(run["id"], appr["artifact"])


def reference_for(run: dict, stage: int) -> list[tuple[bytes, str]] | None:
    """The approved upstream image that MUST be chained into this stage."""
    if stage <= 1:
        return None
    png = _approved_png(run, stage - 1)
    return [(png, "image/png")] if png is not None else None


def _shrink_reference(refs: list[tuple[bytes, str]] | None,
                      max_side: int = REFERENCE_MAX_SIDE) -> list[tuple[bytes, str]] | None:
    """Downscale reference images so the longest side is ``max_side`` px.

    The reference only guides composition/colour, so a smaller copy gives the
    same result with a smaller payload + faster model ingest. Best-effort: any
    failure falls back to the original bytes."""
    if not refs:
        return refs
    from PIL import Image

    out: list[tuple[bytes, str]] = []
    for data, mime in refs:
        try:
            img = Image.open(BytesIO(data))
            longest = max(img.size)
            if longest > max_side:
                scale = max_side / longest
                img = img.resize(
                    (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                    Image.LANCZOS,
                )
                buf = BytesIO()
                img.save(buf, format="PNG")
                out.append((buf.getvalue(), "image/png"))
            else:
                out.append((data, mime))
        except Exception:  # noqa: BLE001 - never let a reference tweak break generation
            out.append((data, mime))
    return out


def _prompt_references(run: dict) -> tuple[list[tuple[bytes, str]] | None, list[str]]:
    """User-attached prompt images (config ``prompt_image_refs``, written by the
    ``role=prompt`` upload) as extra reference images for Stage-1/2 generation.
    Unreadable refs are skipped with an attempt warning — an attached image must
    never fail a generation."""
    from .runs import read_artifact

    out: list[tuple[bytes, str]] = []
    warnings: list[str] = []
    for ref in (run.get("config") or {}).get("prompt_image_refs") or []:
        try:
            out.append((read_artifact(run["id"], ref), "image/png"))
        except Exception:  # noqa: BLE001 - missing/foreign ref → skip, never fail
            warnings.append(f"Attached image {ref} could not be read — skipped.")
    return (_shrink_reference(out) if out else None), warnings


# Subject placement "auto" used to add nothing, so the default left text column
# and the curated "lower portion" framing collided whenever the image model
# seated the person mid-frame (the 2026-10-08 E2E put the headline across her
# face on 3 of 4 ratios). Auto now reserves the copy's side in the Stage-2
# prompt — appended, the subject's own wording kept — while an explicit 9-cell
# pick still goes through ``place_subject`` unchanged.
_TEXT_SIDE_CLAUSES = {
    "left": ("Keep the LEFT side of the frame (roughly the left 45%) completely free of "
             "the subject and of any props - the headline is set there. Seat the subject "
             "on the right side."),
    "right": ("Keep the RIGHT side of the frame (roughly the right 45%) completely free of "
              "the subject and of any props - the headline is set there. Seat the subject "
              "on the left side."),
    "top": ("Keep the TOP 40% of the frame completely free of the subject and of any "
            "props - the headline is set there. Seat the subject low in the frame."),
    "bottom": ("Keep the BOTTOM 35% of the frame completely free of the subject and of "
               "any props - the copy is set there. Seat the subject high in the frame."),
}


def _text_side(cfg: dict) -> str:
    """Where the headline will sit: its pinned x when the user placed it, else
    its placement token (default left)."""
    pinned = (cfg.get("layout") or {}).get("headline")
    if isinstance(pinned, dict) and "x" in pinned:
        return "left" if float(pinned["x"]) < 0.5 else "right"
    return ((cfg.get("element_styles") or {}).get("headline") or {}).get(
        "placement", DEFAULT_TEXT_PLACEMENT)


def _placed_subject(subject: str, cfg: dict) -> str:
    """The Stage-2 subject text with its placement instruction."""
    chosen = (cfg.get("element_placement") or "auto").strip().lower()
    if chosen != "auto":
        return place_subject(subject, chosen)
    clause = _TEXT_SIDE_CLAUSES.get(_text_side(cfg))
    return f"{subject.rstrip()} {clause}" if clause else subject


def build_prompt(run: dict, stage: int, variant: str, *, remix: bool = False) -> dict:
    """Return the exact final prompt + audit diff for a stage (no generation)."""
    cfg = run["config"]
    pack = registry.get_pack(run.get("brand_id"))
    ar = cfg["aspect_ratio"]
    diffs: list = []
    warnings: list[str] = []
    negative: str | None = None
    remix_meta: dict | None = None

    if stage == 1:
        if variant.upper() == "AI":
            # Temporary AI gradient — its prompt lives on the run config only (never
            # in prompts/ or CANONICAL_SHA256). It still flows through the same AR
            # substitution as the canonical variants.
            custom = cfg.get("custom_gradient") or {}
            template = custom.get("prompt")
            if not template:
                raise PipelineError("Generate an AI gradient first.")
        else:
            template = pack.load_prompt(pack.stage1_variant(variant)["prompt_file"])
            if remix:
                from .remix import remix_prompt

                rr = remix_prompt(run, 1, template, pack=pack)
                template, remix_meta = rr.text, rr.meta
        sub = substitute_stage1(template, ar)
        text, diffs, warnings = sub.text, sub.diffs, list(sub.warnings)
    elif stage == 2:
        if variant.upper() == "AI":
            # Temporary AI element — its subject lives on the run config only (never
            # added to STAGE2_VARIANTS). It blends through the same shared prompt.
            custom = cfg.get("custom_element") or {}
            subject = custom.get("subject")
            if not subject:
                raise PipelineError("Generate an AI element first.")
        else:
            subject = pack.stage2_variant(variant)["subject"]
            if remix:
                from .remix import remix_prompt

                rr = remix_prompt(run, 2, subject, pack=pack)
                subject, remix_meta = rr.text, rr.meta
        # Prompt-steered placement: when the user picks one of the 9 cells we
        # append an explicit override clause; "auto"/absent is a strict no-op.
        subject = _placed_subject(subject, cfg)
        sub = substitute_stage2(
            pack.load_prompt(pack.stage2_blend_prompt), variant, ar, subject=subject
        )
        text, diffs, warnings = sub.text, sub.diffs, list(sub.warnings)
        # Ground the scene on real, on-brand reference precedent (Drive-synced
        # Brand Reference Library) when any is indexed for this brand/type.
        grounding = _reference_grounding(run)
        if grounding:
            text = f"{text}\n\n{grounding}"
    elif stage == 3:
        # Stage 3 is rendered deterministically (text_overlay), not by the model,
        # so the "prompt" shown in the audit panel is a readable layout summary.
        text = text_overlay.overlay_spec_summary(_resolve_overlay_spec(run))
    elif stage == 4:
        text = pack.load_prompt("stage4_logo_composite.txt")
    else:
        raise PipelineError(f"invalid stage {stage}")

    if stage in (1, 2):
        n = len(cfg.get("prompt_image_refs") or [])
        if n:
            noun = "IMAGE" if n == 1 else "IMAGES"
            if stage == 2:
                # Authoritative override: the planner/remix can produce a scene
                # description that writes the subject out (e.g. "no human
                # presence") — the attached subject must win that conflict.
                text = (
                    f"{text}\n\nUSER-ATTACHED {noun} — HIGHEST PRIORITY, OVERRIDES EVERYTHING "
                    f"ABOVE: the final {n} attached reference {noun.lower()} (after the "
                    "background) show the REAL subject. The composition MUST feature this "
                    "subject prominently, adapted per the brief — pose, camera angle, wardrobe, "
                    "lighting and setting may change; face and likeness may not. If the SUBJECT "
                    "description above conflicts — for example it describes an empty or vacant "
                    "scene, or says no human presence — IGNORE that conflict: the attached "
                    "subject appears anyway. Never output the scene without it."
                )
            else:
                text = (
                    f"{text}\n\nUSER-ATTACHED {noun}: the user attached {n} reference "
                    f"{noun.lower()} to this brief. Use them as the visual source — manipulate, "
                    "restyle or incorporate them exactly as the brief directs. Do not invent "
                    "replacement imagery for subjects the user already provided."
                )
        # A brief that mentions a logo/text must never make the image model PAINT
        # one — AI-painted wordmarks come out garbled, and the pipeline composites
        # the real logo (Stage 4) and real text (Stage 3) deterministically.
        if n or (cfg.get("creative_brief") or {}).get("goal"):
            text = (
                f"{text}\n\nNEVER PAINT TEXT OR LOGOS: do not render any logo, wordmark, "
                "brand name, watermark, button, caption or headline text into the image — "
                "even if the brief asks for one. All text, the CTA button and the real "
                "brand logo are composited in later steps of this pipeline."
            )

    return {
        "text": text,
        "diffs": [asdict(d) for d in diffs],
        "warnings": warnings,
        "negative_prompt": negative,
        "remix": remix_meta,
    }


def _hires_canvas(base_png: bytes, canvas_w: int, canvas_h: int) -> tuple[int, int, float]:
    """Target render size that preserves the approved image's resolution.

    Keeps the locked aspect ratio (``canvas_w``×``canvas_h`` shape) but scales the
    pixel dimensions up to the source image's native width — so a 4K Stage-2 photo
    (and the logo composited later) keep full resolution instead of being forced
    back to the 1080-px preset. Never downsizes below the preset and is bounded by
    ``MAX_RENDER_WIDTH``. Returns ``(w, h, px_scale)``."""
    from PIL import Image

    try:
        native_w, _native_h = Image.open(BytesIO(base_png)).size
    except Exception:  # noqa: BLE001 - unreadable base → fall back to the preset
        return canvas_w, canvas_h, 1.0
    scale = max(1.0, min(native_w / canvas_w, MAX_RENDER_WIDTH / canvas_w))
    return round(canvas_w * scale), round(canvas_h * scale), scale


# The logo is chosen at Stage 4, after the copy is set, so Stage 3 reserves the
# box it will most likely take: the run's logo position/size/margin with the
# brand's REAL logo (its aspect and its inked area — a square or tall mark needs
# a taller corner than a wordmark). Only when no logo can be found at all is a
# typical wide wordmark (h = 0.45 w, 25% wide) assumed. Stage 4 re-checks the
# real logo box against the real ink either way.
_RESERVE_LOGO_W, _RESERVE_LOGO_H = 1000, 450
# Corners the logo may move to so the copy keeps a readable size — only while
# the run still has the factory logo placement (the user never picked a spot).
_LOGO_ALTERNATIVES = ("top-right", "top-left", "bottom-left", "bottom-right")


def _reserve_logo_png(run: dict) -> tuple[bytes | None, str]:
    """The logo Stage 4 will most likely composite, mirroring its resolution
    order: the logo this run already used, then the brand's logo (Firestore),
    then the bundled brand logo. ``(None, "none")`` when there is none."""
    rel = (run.get("logo") or {}).get("artifact")
    if rel:
        try:
            return read_artifact(run["id"], rel), "run_logo"
        except Exception:  # noqa: BLE001 - a missing artifact falls through
            logger.warning("reserve: run logo %s unreadable", rel, exc_info=True)
    png = brand_logo_png(run.get("brand_id"))
    if png:
        return png, "brand_logo"
    try:
        p = getattr(registry.get_pack(run.get("brand_id")), "logo_path", None)
        if p and p.exists():
            raw = p.read_bytes()
            try:
                from app.services import imaging

                return imaging.to_png_logo(raw, file_name=p.name, mime="image/png") or raw, "bundled_logo"
            except ImportError:
                return raw, "bundled_logo"
    except Exception:  # noqa: BLE001 - no logo is a supported state
        logger.warning("reserve: bundled logo unreadable", exc_info=True)
    return None, "none"


def _logo_geometry(logo_png: bytes | None) -> tuple[int, int, tuple[float, float, float, float]]:
    """``(w, h, ink)`` of a logo: pixel size plus its inked (alpha > 40) part as
    fractions of it. A logo on a transparent canvas keeps its canvas size for
    placement (the compositor scales the whole file) but only its ink can
    collide. Unknown logo → the wide-wordmark assumption, fully inked."""
    if not logo_png:
        return _RESERVE_LOGO_W, _RESERVE_LOGO_H, (0.0, 0.0, 1.0, 1.0)
    from PIL import Image

    try:
        im = Image.open(BytesIO(logo_png))
        w, h = im.size
        box = None
        if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
            alpha = im.convert("RGBA").getchannel("A")
            box = alpha.point(lambda a: 255 if a > 40 else 0).getbbox()
        if not box:
            box = (0, 0, w, h)
        return w, h, (box[0] / w, box[1] / h, box[2] / w, box[3] / h)
    except Exception:  # noqa: BLE001 - unreadable logo → the default assumption
        return _RESERVE_LOGO_W, _RESERVE_LOGO_H, (0.0, 0.0, 1.0, 1.0)


def _logo_ink_box(box: dict, ink: tuple[float, float, float, float]) -> dict:
    """The inked part of a compositor placement box (same ``x,y,w,h`` shape)."""
    x0 = box["x"] + ink[0] * box["w"]
    y0 = box["y"] + ink[1] * box["h"]
    return {"x": x0, "y": y0, "w": (ink[2] - ink[0]) * box["w"], "h": (ink[3] - ink[1]) * box["h"]}


def _logo_reserve(run: dict, canvas_w: int, canvas_h: int, *, position: str | None = None,
                  logo_png: bytes | None = None) -> tuple[float, float, float, float]:
    """The inked box (fractions of the frame) the Stage-4 logo will take."""
    from .stage4_logo.compositor import DEFAULT_LOGO_POSITION, WIDTH_RATIO_WIDE

    lay = run["config"].get("logo_layout") or {}
    lw, lh, ink = _logo_geometry(logo_png)
    size_pct = lay.get("size_pct") or (None if logo_png else WIDTH_RATIO_WIDE * 100)
    box = _logo_ink_box(logo_placement(
        canvas_w, canvas_h, lw, lh,
        position=position or lay.get("position") or DEFAULT_LOGO_POSITION,
        size_pct=size_pct, margin_pct=lay.get("margin_pct"),
        offset_x=int(lay.get("offset_x", 0) or 0), offset_y=int(lay.get("offset_y", 0) or 0)), ink)
    return (box["x"] / canvas_w, box["y"] / canvas_h,
            (box["x"] + box["w"]) / canvas_w, (box["y"] + box["h"]) / canvas_h)


def _logo_is_factory_placed(run: dict) -> bool:
    from .stage4_logo.compositor import DEFAULT_LOGO_POSITION

    lay = run["config"].get("logo_layout") or {}
    return ((lay.get("position") or DEFAULT_LOGO_POSITION) == DEFAULT_LOGO_POSITION
            and not int(lay.get("offset_x", 0) or 0) and not int(lay.get("offset_y", 0) or 0))


def _guard_copy(run: dict, layers: list[dict], base: bytes, canvas_w: int, canvas_h: int,
                pack, logo_png: bytes | None, logo_source: str,
                logo_layout: dict | None = None) -> dict | None:
    """The subject guard on ``layers`` (mutated in place when the copy moves),
    keeping the copy off the Stage-2 subject and off the box ``logo_png`` will
    take. Persists nothing. Returns the ``placement_guard`` record or None;
    raises :class:`PipelineError` when no clean arrangement exists."""
    from .stage3_text import subject_guard

    view = run if logo_layout is None else {
        **run, "config": {**run["config"], "logo_layout": logo_layout}}
    reserve = _logo_reserve(view, canvas_w, canvas_h, logo_png=logo_png)
    requested = (view["config"].get("logo_layout") or {}).get("position") or "top-left"
    alternatives = ([(pos, _logo_reserve(view, canvas_w, canvas_h, position=pos, logo_png=logo_png))
                     for pos in _LOGO_ALTERNATIVES if pos != requested]
                    if _logo_is_factory_placed(view) else None)
    try:
        _layers, record = subject_guard.enforce(
            layers, _approved_png(run, 1), base, canvas_w, canvas_h, pack,
            reserve=[reserve], alternatives=alternatives)
    except subject_guard.SubjectGuardError as exc:
        raise PipelineError(str(exc)) from exc
    if record:
        lw, lh, _ink = _logo_geometry(logo_png)
        record["logo_reserve"] = {"source": logo_source,
                                  "aspect": round(lw / lh, 2) if lh else None}
    return record


def _enforce_subject_clearance(run: dict, layers: list[dict], base: bytes,
                               canvas_w: int, canvas_h: int, pack) -> dict | None:
    """Run the Stage-3 subject guard on ``layers`` (mutated in place when the
    copy has to move) and persist any move into the run config, so the editor
    shows where the text really is and the config hash matches the render.
    ``canvas_w`` x ``canvas_h`` must be the size the creative is RENDERED at:
    text wraps per resolution, so a stack planned at another size can come out
    with a ragged left edge. Returns the ``placement_guard`` record, or None
    when nothing moved."""
    logo_png, logo_source = _reserve_logo_png(run)
    record = _guard_copy(run, layers, base, canvas_w, canvas_h, pack, logo_png, logo_source)
    if not record:
        return None
    cfg = run["config"]
    if record.get("logo_position"):
        cfg["logo_layout"] = {**(cfg.get("logo_layout") or {}), "position": record["logo_position"]}
    lay = cfg.setdefault("layout", {})
    styles = cfg.setdefault("element_styles", {})
    # Layer ids number the NON-EMPTY sub-headings; map back to config indices.
    sub_idx = [i for i, s in enumerate(cfg.get("subheadings") or [])
               if (s.get("text") or "").strip()]
    by_id = {l["id"]: l for l in layers}
    for lid in record["moved"]:
        layer = by_id[lid]
        lay[lid] = {"x": layer["x"], "y": layer["y"], "w": layer["w"], "anchor": "mc"}
        size = {"size_pct": layer["size_pct"], "offset_x": 0, "offset_y": 0}
        if lid in ("headline", "cta"):
            styles[lid] = {**(styles.get(lid) or {}), **size}
        elif lid.startswith("subheading-") and int(lid.rsplit("-", 1)[1]) < len(sub_idx):
            i = sub_idx[int(lid.rsplit("-", 1)[1])]
            cfg["subheadings"][i] = {**cfg["subheadings"][i], **size}
    return record


def _generate_stage3(run: dict, provider: ImageProvider | None = None) -> dict:
    """Stage 3 = the Text Optimizer agent (spec 2026-07-14).

    Always starts from the deterministic Pillow composite (auto fonts resolved
    from the brand pool first). With the optimizer enabled AND a real image
    provider, the composite is fanned out to the three style recipes
    (polish + QA gate + honest fallback) and all three attempts are stored,
    sharing a ``set_id``; the returned attempt is ``brand_strict`` (auto-pilot's
    pick). Flag off / mock provider → today's single deterministic attempt."""
    base = _approved_png(run, 2)
    if base is None:
        raise PipelineError("Stage 3 requires the approved Stage 2 image.")
    pack = registry.get_pack(run.get("brand_id"))

    use_optimizer = _optimizer_enabled()
    if use_optimizer:
        # The polish pass gets its own (premium) model seam; an explicitly
        # passed provider still wins so tests and callers stay in control.
        from .providers import get_polish_provider

        provider = provider or get_polish_provider(agent_id=GD_AGENT_ID)
        if provider.name == "mock":
            use_optimizer = False

    # Auto fonts: the vision density judgment is fetched only when it can matter
    # (optimizer on + something actually set to auto). Never mutates the config.
    judgment = None
    if use_optimizer and text_optimizer.resolve_fonts(run, pack):
        from .stage3_text import placement_brain

        cfg = run.get("config") or {}
        judgment = placement_brain.decide(
            base,
            headline=(cfg.get("tokens") or {}).get("headline", ""),
            subheading_count=len(cfg.get("subheadings") or []),
            cta=(cfg.get("tokens") or {}).get("cta", ""),
            element_placement=cfg.get("element_placement"),
        )
    view, chosen_fonts = text_optimizer.resolved_fonts_view(run, pack, judgment)

    layers = gd_layout.resolve_layers(view)
    canvas_w, canvas_h = _stage_dims(run, 3)
    w, h, px_scale = _hires_canvas(base, canvas_w, canvas_h)
    # Subject guard (both paths): copy must never sit on the Stage-2 subject.
    # A colliding arrangement is re-flowed into clean space and the move is
    # persisted + recorded; when no clean space exists this is an honest error.
    # Planned at the RENDER size so the shipped stack's left edges line up.
    placement_guard = _enforce_subject_clearance(run, layers, base, w, h, pack)
    # Legibility guard (optimizer path only, so flag-off stays byte-identical):
    # a brand-gradient highlight whose light stop vanishes on a light background
    # is rendered with the gradient's dark stop instead — recorded honestly.
    highlight_guard = (
        text_optimizer.ensure_highlight_contrast(layers, base, pack) if use_optimizer else None
    )
    # Ink guard (same path): default token inks that vanish on this base — e.g.
    # dark ink over a dark user photo — flip to the legible token, recorded honestly.
    contrast_guard = (
        text_optimizer.ensure_text_contrast(layers, base) if use_optimizer else []
    )
    png = render.render_layers(
        base, layers, w, h, px_scale=px_scale, pack=pack,
        image_loader=lambda ref: read_artifact(run["id"], ref),
    )
    summary = text_overlay.overlay_spec_summary(_resolve_overlay_spec(view))
    st = run["stages"]["3"]
    cfg_hash = stage3_config_hash(run)

    if not use_optimizer:
        attempt_no = len(st["attempts"]) + 1
        rel = save_artifact(run["id"], 3, "T", attempt_no, png)
        attempt = {
            "attempt": attempt_no,
            "variant": "T",
            "artifact": rel,
            "prompt": summary,
            "prompt_hash": _sha(summary),
            "diffs": [],
            "warnings": [],
            "provider": "deterministic",
            **({"placement_guard": placement_guard} if placement_guard else {}),
            "created_at": now_iso(),
            **({"fonts": chosen_fonts} if chosen_fonts else {}),
        }
        st["attempts"].append(attempt)
        st["variant"] = "T"
        run["state"] = STATE_FOR_STAGE_REVIEW[3]
        save_run(run)
        return attempt

    from .stage3_text import text_geometry

    results = text_optimizer.optimize(
        composite_png=png, layers=layers, provider=provider,
        notes=(run["config"].get("polish_notes") or ""),
        width=w, height=h, aspect_ratio=_stage_ar(run),
        image_size=STAGE_IMAGE_SIZE[3],
        lines=text_geometry.spec_lines(layers, w, h, pack=pack, px_scale=px_scale),
        base_png=base,
    )
    set_id = uuid.uuid4().hex[:8]
    stored: list[dict] = []
    for res in results:
        attempt_no = len(st["attempts"]) + 1
        rel = save_artifact(run["id"], 3, "T", attempt_no, res["png"])
        attempt = {
            "attempt": attempt_no,
            "variant": "T",
            "artifact": rel,
            "prompt": res["prompt"],
            "prompt_hash": _sha(res["prompt"]),
            "diffs": [],
            "warnings": [],
            "provider": provider.name if res["ai"] else "deterministic",
            **(_model_stamp(provider) if res["ai"] else {}),
            **({"highlight_guard": highlight_guard} if highlight_guard else {}),
            **({"contrast_guard": contrast_guard} if contrast_guard else {}),
            **({"placement_guard": placement_guard} if placement_guard else {}),
            "created_at": now_iso(),
            "style": res["style"],
            "style_label": res["label"],
            "ai": res["ai"],
            "fallback_reason": res["fallback_reason"],
            "qa": res["qa"],
            "geometry": res.get("geometry", "not_run"),
            "set_id": set_id,
            "config_hash": cfg_hash,
            "fonts": chosen_fonts,
        }
        st["attempts"].append(attempt)
        stored.append(attempt)
    st["variant"] = "T"
    run["state"] = STATE_FOR_STAGE_REVIEW[3]
    save_run(run)
    # Auto-pilot pick: never a QA-skipped/failed style while a QA-passed sibling
    # exists (order within each group keeps brand_strict first).
    passed = [a for a in stored if a.get("qa") == "passed"]
    return (passed or stored)[0]


# Width (px) of the live Stage-3 preview. Small enough to render in well under
# ~100ms, while keeping geometry identical to the full output: placement zones,
# margins and font sizes are all percentages of the width, so they are
# resolution-independent — only the pixel nudges need px_scale.
PREVIEW_MAX_WIDTH = 760


def render_stage3_preview(run: dict, *, tokens: dict | None = None,
                          subheading_texts: list[str] | None = None,
                          max_w: int = PREVIEW_MAX_WIDTH) -> bytes:
    """Render the Stage-3 text overlay for the live editor preview.

    Uses the SAME deterministic renderer as ``_generate_stage3`` (so the preview
    is pixel-faithful to what Generate will produce — same fonts, placement
    zones, wrapping and CTA pill) but at a small size and WITHOUT saving an
    attempt. The not-yet-approved headline/CTA text and sub-heading drafts are
    merged in via ``tokens`` / ``subheading_texts`` so the preview reflects the
    user's live edits, not just the last saved state.
    """
    base = _approved_png(run, 2)
    if base is None:
        raise PipelineError("Stage 3 preview requires the approved Stage 2 image.")

    # Layer the live (unsaved) text over the persisted config, then resolve the
    # exact spec the renderer consumes.
    cfg = dict(run["config"])
    if tokens:
        merged = dict(cfg.get("tokens") or {})
        merged.update({k: v for k, v in tokens.items() if v is not None})
        cfg["tokens"] = merged
    if subheading_texts is not None:
        subs = [dict(s) for s in (cfg.get("subheadings") or [])]
        for i, txt in enumerate(subheading_texts):
            if i < len(subs):
                subs[i] = {**subs[i], "text": txt}
        cfg["subheadings"] = subs
    view = {**run, "config": cfg}
    # Auto fonts render as their concrete brand weights in the live preview too
    # (deterministic role defaults — no vision call in the hot preview path).
    view, _fonts = text_optimizer.resolved_fonts_view(
        view, registry.get_pack(run.get("brand_id")))

    layers = gd_layout.resolve_layers(view)
    canvas_w, canvas_h = _stage_dims(view, 3)
    pw = max(1, min(max_w, canvas_w))
    ph = max(1, round(canvas_h * pw / canvas_w))
    px_scale = pw / canvas_w  # the user's pixel nudges are calibrated to canvas_w
    return render.render_layers(
        base, layers, pw, ph, px_scale=px_scale, pack=registry.get_pack(run.get("brand_id")),
        image_loader=lambda ref: read_artifact(run["id"], ref),
    )


def generate(run: dict, stage: int, variant: str | None = None,
             provider: ImageProvider | None = None,
             extra_references: list[tuple[bytes, str]] | None = None) -> dict:
    """Generate an attempt for stage 1–3; chains the approved upstream image.

    ``extra_references`` are additional reference images (e.g. the real on-brand
    creatives retrieved from the Brand Reference Library) shown to the image model
    ALONGSIDE the chained upstream image, so Stage 1/2 are grounded VISUALLY on
    precedent — not just by a text description. Bytes are never persisted on the
    run (it is JSON-serialised), so they are passed per call.
    """
    if stage == 4:
        raise PipelineError("Use generate_stage4 for the logo stage.")
    if stage == 3:
        # The Text Optimizer stage — deterministic composite, then (flag + real
        # provider permitting) the 3-style polish fan-out.
        return _generate_stage3(run, provider=provider)
    if stage == 2 and (variant or "").strip().upper() == "UPLOAD":
        # Composite mode: the user's uploaded subject is pasted onto the
        # approved Stage-1 image deterministically — no image model. Only
        # reachable via variant "UPLOAD"; every other variant keeps the
        # byte-identical AI-generation path.
        return _generate_stage2_composite(run)
    if stage == 1 and (variant or "").strip().upper() == "UPLOAD":
        # The user's uploaded photo IS the background — deterministic cover-fit,
        # no image model. Only reachable via variant "UPLOAD"; every other
        # variant keeps the byte-identical AI-generation path.
        return _generate_stage1_background(run)
    provider = provider or get_provider(agent_id=GD_AGENT_ID, stage=stage)
    key = str(stage)

    if stage in (1, 2):
        variant = (variant or run["stages"][key]["variant"] or "A").upper()
    else:
        variant = "T"  # canonical text overlay — single template

    refs = reference_for(run, stage)
    if stage > 1 and not refs:
        raise PipelineError(f"Stage {stage} requires the approved Stage {stage - 1} image.")
    refs = _shrink_reference(refs)  # smaller upload + faster ingest (Stage 2 base)
    prompt_warnings: list[str] = []
    if stage in (1, 2):
        prompt_refs, prompt_warnings = _prompt_references(run)
        if prompt_refs:
            # Upstream base first (it sets composition), then the user's images.
            refs = (refs or []) + prompt_refs
    if extra_references:
        # Chained upstream first (it sets composition), then on-brand precedent.
        refs = (refs or []) + (_shrink_reference(extra_references) or [])

    remix_on = (
        bool((run.get("config") or {}).get("remix_enabled"))
        and stage in (1, 2)
        and variant not in ("AI", "UPLOAD")
    )
    built = build_prompt(run, stage, variant, remix=remix_on)
    if built["negative_prompt"] and not provider.supports_negative:
        built["warnings"].append(
            "Provider has no negative-prompt support — Prompt B negative was skipped."
        )
    if prompt_warnings:
        built["warnings"].extend(prompt_warnings)

    w, h = _stage_dims(run, stage)
    attempt_no = len(run["stages"][key]["attempts"]) + 1
    label = f"STAGE {stage} · {variant} · #{attempt_no}" if provider.name == "mock" else ""
    png, _mime = provider.generate(
        built["text"],
        reference_images=refs,
        width=w, height=h,
        negative_prompt=built["negative_prompt"] if provider.supports_negative else None,
        label=label,
        aspect_ratio=_stage_ar(run),
        image_size=STAGE_IMAGE_SIZE[stage],
    )
    rel = save_artifact(run["id"], stage, variant, attempt_no, png)
    attempt = {
        "attempt": attempt_no,
        "variant": variant,
        "artifact": rel,
        "prompt": built["text"],
        "prompt_hash": _sha(built["text"]),
        "diffs": built["diffs"],
        "warnings": built["warnings"],
        "provider": provider.name,
        **_model_stamp(provider),
        "created_at": now_iso(),
        **({"remix": built["remix"]} if built.get("remix") else {}),
    }
    st = run["stages"][key]
    st["attempts"].append(attempt)
    st["variant"] = variant
    run["state"] = STATE_FOR_STAGE_REVIEW[stage]
    save_run(run)
    return attempt


def _generate_stage2_composite(run: dict) -> dict:
    """Stage-2 attempt from the user's uploaded subject (variant ``UPLOAD``).

    Deterministic: approved Stage-1 image + ``config.subject_asset_ref`` are
    composited with Pillow, honoring the ``element_placement`` grid. No image
    model is involved, so the result is instant and free.
    """
    from .runs import read_artifact
    from .stage2_element.composite import paste_subject

    base = _approved_png(run, 1)
    if base is None:
        raise PipelineError("Stage 2 requires the approved Stage 1 image.")
    ref = (run.get("config") or {}).get("subject_asset_ref")
    if not ref:
        raise PipelineError(
            "Variant UPLOAD needs an uploaded subject — POST /subject/upload first."
        )
    try:
        subject = read_artifact(run["id"], ref)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc

    png = paste_subject(base, subject, run["config"].get("element_placement"))
    key = "2"
    attempt_no = len(run["stages"][key]["attempts"]) + 1
    rel = save_artifact(run["id"], 2, "UPLOAD", attempt_no, png)
    attempt = {
        "attempt": attempt_no,
        "variant": "UPLOAD",
        "artifact": rel,
        "prompt": "(deterministic composite of the uploaded subject — no image model)",
        "prompt_hash": _sha(f"upload-composite:{ref}"),
        "diffs": [],
        "warnings": [],
        "provider": "upload-composite",
        "method": "deterministic",
        "created_at": now_iso(),
    }
    st = run["stages"][key]
    st["attempts"].append(attempt)
    st["variant"] = "UPLOAD"
    run["state"] = STATE_FOR_STAGE_REVIEW[2]
    save_run(run)
    return attempt


def _generate_stage1_background(run: dict) -> dict:
    """Stage-1 attempt from the user's uploaded photo (variant ``UPLOAD``).

    Deterministic: ``config.background_asset_ref`` is cover-fitted to the run's
    aspect ratio with Pillow — instant and free, no image model."""
    from .stage1_gradient.background import cover_fit

    ref = (run.get("config") or {}).get("background_asset_ref")
    if not ref:
        raise PipelineError(
            "Variant UPLOAD needs an uploaded photo — POST /subject/upload?role=background first."
        )
    try:
        src = read_artifact(run["id"], ref)
    except ValueError as exc:
        raise PipelineError(str(exc)) from exc
    w, h = _stage_dims(run, 1)
    png = cover_fit(src, w, h, max_width=MAX_RENDER_WIDTH)
    attempt_no = len(run["stages"]["1"]["attempts"]) + 1
    rel = save_artifact(run["id"], 1, "UPLOAD", attempt_no, png)
    attempt = {
        "attempt": attempt_no,
        "variant": "UPLOAD",
        "artifact": rel,
        "prompt": "(deterministic cover-fit of the uploaded photo — no image model)",
        "prompt_hash": _sha(f"upload-background:{ref}"),
        "diffs": [],
        "warnings": [],
        "provider": "upload-background",
        "method": "deterministic",
        "created_at": now_iso(),
    }
    st = run["stages"]["1"]
    st["attempts"].append(attempt)
    st["variant"] = "UPLOAD"
    run["state"] = STATE_FOR_STAGE_REVIEW[1]
    save_run(run)
    return attempt


def _clear_logo_layout(run: dict, base: bytes, logo_png: bytes,
                       layout: dict) -> tuple[dict, dict | None]:
    """Keep the logo off the Stage-3 copy and the subject: the requested
    position when clear, else the first clear corner (persisted to the run's
    ``logo_layout`` and recorded). No clear position is an honest error."""
    from PIL import Image

    from .stage3_text import subject_guard
    from .stage4_logo.compositor import DEFAULT_LOGO_POSITION, logo_placement

    pack = registry.get_pack(run.get("brand_id"))
    canvas_w, canvas_h = _stage_dims(run, 3)
    s1, s2 = _approved_png(run, 1), _approved_png(run, 2)
    # The copy's ink at the size Stage 3 rendered it (text wraps per resolution).
    ink_w, ink_h, ink_scale = (_hires_canvas(s2, canvas_w, canvas_h) if s2 is not None
                               else (canvas_w, canvas_h, 1.0))
    view, _fonts = text_optimizer.resolved_fonts_view(run, pack)
    ink = subject_guard.text_ink_mask(gd_layout.resolve_layers(view), ink_w, ink_h, pack,
                                      px_scale=ink_scale)
    subject = subject_guard.subject_mask(s1, s2) if s1 is not None and s2 is not None else None
    base_w, base_h = Image.open(BytesIO(base)).size
    logo_w, logo_h, logo_ink = _logo_geometry(logo_png)

    def place(position: str) -> dict:
        # Only the logo's ink can collide — a mark on a transparent square
        # canvas must not be refused for its empty padding.
        return _logo_ink_box(logo_placement(
            base_w, base_h, logo_w, logo_h, position=position,
            size_pct=layout.get("size_pct"), margin_pct=layout.get("margin_pct"),
            offset_x=int(layout.get("offset_x", 0) or 0),
            offset_y=int(layout.get("offset_y", 0) or 0)), logo_ink)

    requested = layout.get("position") or DEFAULT_LOGO_POSITION
    try:
        position, record = subject_guard.logo_clear_position(
            requested=requested, place=place, base_w=base_w, base_h=base_h,
            ink=ink, subject=subject)
    except subject_guard.SubjectGuardError as exc:
        raise PipelineError(str(exc)) from exc
    if record is None:
        return layout, None
    layout = {**layout, "position": position}
    run["config"]["logo_layout"] = {**(run["config"].get("logo_layout") or {}), "position": position}
    return layout, record


def generate_stage4(run: dict, logo_png: bytes, *, use_ai: bool | None = None,
                    provider: ImageProvider | None = None) -> dict:
    """Composite the logo onto the approved Stage-3 image."""
    base = _approved_png(run, 3)
    if base is None:
        raise PipelineError("Stage 4 requires the approved Stage 3 image.")
    use_ai = run["config"]["use_ai_compositor"] if use_ai is None else use_ai
    attempt_no = len(run["stages"]["4"]["attempts"]) + 1

    layout = run["config"].get("logo_layout") or {}
    logo_rel = save_artifact(run["id"], 4, "logo", attempt_no, logo_png)
    if use_ai:
        provider = provider or get_provider(agent_id=GD_AGENT_ID)
        text = registry.get_pack(run.get("brand_id")).load_prompt("stage4_logo_composite.txt")
        hint = _logo_placement_hint(layout)
        if hint:
            text = f"{text}\n\nLOGO PLACEMENT (follow precisely):\n{hint}"
        w, h = _stage_dims(run, 4)
        png, _ = provider.generate(
            text,
            reference_images=[(base, "image/png"), (logo_png, "image/png")],
            width=w, height=h,
            label=f"STAGE 4 · final · #{attempt_no}",
            aspect_ratio=_stage_ar(run),
            image_size=STAGE_IMAGE_SIZE[4],
        )
        method = "ai"
        model_stamp = _model_stamp(provider)
    else:
        layout, logo_guard = _clear_logo_layout(run, base, logo_png, layout)
        png = composite_logo(base, logo_png, layout)
        method = "deterministic"
        model_stamp = {"logo_guard": logo_guard} if logo_guard else {}

    rel = save_artifact(run["id"], 4, "final", attempt_no, png)
    attempt = {
        "attempt": attempt_no,
        "variant": "final",
        "artifact": rel,
        "logo_artifact": logo_rel,
        "method": method,
        **model_stamp,
        "created_at": now_iso(),
    }
    st = run["stages"]["4"]
    st["attempts"].append(attempt)
    st["variant"] = "final"
    run["logo"] = {"artifact": logo_rel}
    run["state"] = STATE_FOR_STAGE_REVIEW[4]
    save_run(run)
    return attempt


def generate_tweak(run: dict, instruction: str,
                   provider: ImageProvider | None = None) -> dict:
    """Step 5 (spec 2026-07-15): guardrailed retouch of the APPROVED final.

    Only valid on a DONE run. The base is the currently approved Stage-4
    artifact, so accepted tweaks compound. A passing tweak is appended as a
    Stage-4 attempt (``variant: "tweak"``) and the state STAYS ``DONE`` — the
    user approves it ("Keep it") to make it the final; a rejected tweak stores
    nothing and raises with the guardrail violations."""
    from . import final_tweak
    from .providers import get_polish_provider

    instruction = (instruction or "").strip()
    if not instruction:
        raise PipelineError("Describe the change you want first.")
    if run.get("state") != "DONE" or not run["stages"]["4"]["approved"]:
        raise PipelineError("Finish and approve the creative before tweaking it.")
    base = _approved_png(run, 4)
    if base is None:
        raise PipelineError("The approved final image could not be read.")
    provider = provider or get_polish_provider(agent_id=GD_AGENT_ID)
    if provider.name == "mock":
        raise PipelineError(
            "The image model is offline — a tweak can't be produced honestly right now.")

    w, h = _stage_dims(run, 4)
    result = final_tweak.apply_tweak(
        final_png=base, instruction=instruction, provider=provider,
        width=w, height=h, aspect_ratio=_stage_ar(run),
        image_size=STAGE_IMAGE_SIZE[4],
    )
    if not result["ok"]:
        raise PipelineError(
            "The tweak violated a guardrail and was rejected: "
            + "; ".join(result["violations"]))

    st = run["stages"]["4"]
    attempt_no = len(st["attempts"]) + 1
    rel = save_artifact(run["id"], 4, "tweak", attempt_no, result["png"])
    attempt = {
        "attempt": attempt_no,
        "variant": "tweak",
        "artifact": rel,
        "method": "ai",
        "tweak_instruction": instruction,
        "qa": result["qa"],
        "prompt": result["prompt"],
        "prompt_hash": _sha(result["prompt"]),
        "provider": provider.name,
        **_model_stamp(provider),
        "created_at": now_iso(),
    }
    st["attempts"].append(attempt)
    save_run(run)
    return attempt


def approve(run: dict, stage: int, attempt_no: int | None = None) -> dict:
    st = run["stages"][str(stage)]
    if not st["attempts"]:
        raise PipelineError("Nothing to approve for this stage.")
    if attempt_no is None:
        attempt_no = st["attempts"][-1]["attempt"]
    chosen = next((a for a in st["attempts"] if a["attempt"] == attempt_no), None)
    if not chosen:
        raise PipelineError(f"Attempt {attempt_no} not found.")
    if stage == 3 and chosen.get("style") and chosen.get("config_hash") \
            and chosen["config_hash"] != stage3_config_hash(run):
        raise PipelineError(
            "The arrangement changed after this style was rendered — Generate again, "
            "then approve the fresh result.")
    st["approved"] = {
        "attempt": chosen["attempt"],
        "variant": chosen["variant"],
        "artifact": chosen["artifact"],
    }
    run["state"] = STATE_FOR_STAGE_CONFIG[stage + 1] if stage < 4 else "DONE"
    save_run(run)
    return run


def go_back(run: dict, target_stage: int) -> dict:
    """Return to a stage; invalidates all downstream approvals (spec §4)."""
    for n in range(target_stage + 1, 5):
        run["stages"][str(n)]["approved"] = None
    st = run["stages"][str(target_stage)]
    run["state"] = (
        STATE_FOR_STAGE_REVIEW[target_stage] if st["attempts"] else STATE_FOR_STAGE_CONFIG[target_stage]
    )
    save_run(run)
    return run


def _logo_placement_hint(layout: dict) -> str:
    """A short natural-language placement instruction for the AI compositor path."""
    if not layout:
        return ""
    pos = (layout.get("position") or "top-left").replace("-", " ")
    size = layout.get("size_pct")
    size_txt = f"about {round(size)}% of the image width" if size else "about 20% of the image width"
    bits = [
        f"Place the logo in the {pos} of the image, sized {size_txt}, with a comfortable edge margin.",
        "Preserve the logo's exact colours, shapes and proportions — do not redraw or restyle it.",
    ]
    return " ".join(bits)


# --------------------------------------------------------------------------- #
# Backbone as a reusable engine for multi-frame / document creative types.
#
# A carousel, blog, brochure or deck is NOT a separate generation system — it is
# the SAME four steps, run to establish one shared on-brand "system" (Stage 1
# foundation + Stage 2 subject), then Stage 3 (text) + Stage 4 (logo) applied per
# frame/page/slide. This keeps the anti-hallucination backbone intact and reuses
# it for every creative type, and is cost-efficient: the image model is called
# only for the shared base (2 calls), not once per frame.
# --------------------------------------------------------------------------- #

# A print page — or a photo slot on one — is NOT a studio preset, and this
# module keeps no table of pages: the one place a page's size is stated is the
# document renderer's spec (creative/render_spec.json → page_sizes). A caller
# passes the shape it needs as "W:H"; the backbone generates at the nearest
# ratio its stages accept (the presets — every stage's prompt, canvas and
# provider call is keyed on them) and the caller fits the result to its slot.

def backbone_aspect_ratio(shape: str | None) -> str:
    """The aspect ratio Stage 1 / Stage 2 will actually generate for ``shape``.

    ``shape`` is a studio preset (``"4:5"`` — returned as is) or any ``"W:H"``:
    a print page's size (``"612:792"``) or a photo slot's own pixel shape
    (``"2550:1782"``). Anything that is not a preset is mapped to the NEAREST
    preset by shape — a landscape slot gets a landscape image instead of the
    silent 4:5 default this used to fall back to. Only a value that is not a
    shape at all falls back to the default."""
    token = str(shape or "").strip().lower()
    if token in ASPECT_RATIOS:
        return token
    try:
        w, h = (float(part) for part in token.split(":"))
        if w <= 0 or h <= 0:
            raise ValueError(token)
    except ValueError:
        return DEFAULT_AR
    want = math.log(w / h)
    return min(ASPECT_RATIOS,
               key=lambda ar: abs(math.log(ASPECT_RATIOS[ar]["w"] / ASPECT_RATIOS[ar]["h"]) - want))


def establish_base(
    brand_id: str | None,
    aspect_ratio: str = "1:1",
    *,
    reference_images: list[tuple[bytes, str]] | None = None,
    stage1_variant: str | None = None,
    stage2_variant: str | None = None,
    subject: str | None = None,
    provider: ImageProvider | None = None,
    user_id: str = "creative-agent",
    stage1_only: bool = False,
    subject_placement: str | None = None,
    foundation: dict | None = None,
) -> dict:
    """Run the backbone's Stage 1 (foundation) + Stage 2 (subject) once to create
    the shared visual system a multi-frame creative is built on.

    Returns the run with an approved Stage-2 base. ``reference_images`` (the real
    on-brand creatives) are shown to the image model so the base looks like prior
    work, not a generic gradient.

    Pass ``subject`` (free text) to override the Stage-2 foreground with a custom
    scene — this is how a carousel gets a DISTINCT image per slide while every base
    still shares the same brand Stage-1 foundation/palette. It rides the existing
    custom-element ("AI" variant) path, so no new prompt machinery is needed.

    ``aspect_ratio`` may be a studio preset or any ``"W:H"`` (a print page, a photo slot)
    — see :func:`backbone_aspect_ratio` for what is generated; the caller fits
    the image to its exact slot.

    ``stage1_only=True`` stops after the approved Stage-1 foundation (one image
    call): the brand background with no subject, read back with
    :func:`approved_foundation_png`. The run is left ready for Stage 2.

    ``foundation`` is such a run: pass it back to run Stage 2 on it WITHOUT
    generating Stage 1 again (one image call). That is how a document gets one
    shared foundation and, where it needs one, a photo on it — and how a
    failed Stage 2 leaves the foundation it was built on usable.

    ``subject_placement`` is one of the studio's nine placement cells
    (``"bottom-center"`` …) for the Stage-2 subject; ``None`` keeps the
    studio's automatic placement.

    ``user_id`` is the owner the run is recorded under. A caller that has a
    real owner must pass it; the default only names the legacy callers that
    do not yet.
    """
    pack = registry.get_pack(brand_id)
    # ``provider`` stays None unless a caller pins one: generate() then resolves
    # each stage's own model (Stage 1 = the gradient model, Stage 2 = the image
    # model), exactly as the studio does.
    if foundation is not None:
        run = foundation
        if run.get("brand_id") != pack.id:
            raise PipelineError("The foundation run belongs to a different brand.")
        if _approved_png(run, 1) is None:
            raise PipelineError("The foundation run has no approved Stage 1 image.")
    else:
        run = create_run(user_id, brand_id)
        run["config"]["aspect_ratio"] = backbone_aspect_ratio(aspect_ratio)
        v1 = stage1_variant or (pack.stage1_variants[0]["id"] if pack.stage1_variants else "A")
        generate(run, 1, variant=v1, provider=provider, extra_references=reference_images)
        approve(run, 1)
    if stage1_only:
        return run
    if subject_placement:
        run["config"]["element_placement"] = subject_placement
    if subject and subject.strip():
        run["config"]["custom_element"] = {"subject": subject.strip()}
        v2 = "AI"
    else:
        v2 = stage2_variant or (pack.stage2_variants[0]["id"] if pack.stage2_variants else "A")
    generate(run, 2, variant=v2, provider=provider, extra_references=reference_images)
    approve(run, 2)
    return run


def approved_base_png(run: dict) -> bytes | None:
    """The run's approved Stage-2 base image (the subject on the brand foundation),
    or None. Public accessor so the creative layer can analyse the base — e.g. the
    layout brain inspecting where the subject landed — before the text overlay."""
    return _approved_png(run, 2)


def approved_foundation_png(run: dict) -> bytes | None:
    """The run's approved Stage-1 foundation (the brand background, no subject),
    or None — what a ``stage1_only`` base produces."""
    return _approved_png(run, 1)


def approved_attempt(run: dict, stage: int) -> dict | None:
    """The attempt record behind a stage's approved image — which attempt it
    was, and the provider and model that made it — or None when the stage has
    no approval. For callers that record where an image came from."""
    st = run["stages"][str(stage)]
    approved = st.get("approved")
    if not approved:
        return None
    return next((a for a in st["attempts"] if a["attempt"] == approved["attempt"]), None)


def render_frame_on_base(
    run: dict,
    *,
    headline: str = "",
    highlight: str = "",
    subheadings: list[str] | None = None,
    cta: str = "",
    logo_png: bytes | None = None,
    logo_layout: dict | None = None,
    layout: dict | None = None,
    report: dict | None = None,
) -> bytes:
    """Apply Stage 3 (deterministic text) + Stage 4 (logo composite) for ONE frame
    onto the run's approved Stage-2 base, and return the finished PNG.

    The same guarantees as the studio: the copy is kept off the Stage-2 subject
    and off the logo's box (re-flowed by ``subject_guard`` when it collides),
    and the logo lands in a corner clear of the copy and the subject. What
    moved is written into ``report`` (``placement_guard`` / ``logo_guard``)
    when the caller passes a dict; no clean arrangement raises
    :class:`PipelineError` with the reason — never a frame with text on a face.

    Pure render — it does NOT append attempts or mutate the run's saved state — so
    it is called once per frame of a carousel/blog/deck without disturbing the
    shared base. Uses the exact same renderer (``text_overlay``) and compositor
    (``composite_logo``) as the interactive Stage 3 / Stage 4.

    ``layout`` (optional) overrides where the text sits for THIS frame —
    ``{"placement": "left|right|top|bottom", "color": "dark|white"}`` — so a
    per-slide layout brain can steer the headline + body into the negative space
    away from the subject. The brand font and highlight gradient are untouched.
    """
    base = _approved_png(run, 2)
    if base is None:
        raise PipelineError("Frame render requires an approved Stage 2 base.")

    cfg = dict(run["config"])
    merged_tokens = dict(cfg.get("tokens") or {})
    merged_tokens.update({"headline": headline, "highlight": highlight, "cta": cta})
    cfg["tokens"] = merged_tokens
    # Per-frame placement/colour from the layout brain (headline + sub-headings).
    sub_overrides: dict = {}
    if layout:
        placement = layout.get("placement")
        color = layout.get("color")
        es = {k: dict(v) for k, v in (cfg.get("element_styles") or {}).items()}
        head = dict(es.get("headline") or {})
        if placement:
            head["placement"] = placement
            sub_overrides["placement"] = placement
        if color:
            head["color"] = color
            sub_overrides["color"] = color
        es["headline"] = head
        cfg["element_styles"] = es
    if subheadings is not None:
        base_style = (cfg.get("subheadings") or [{}])[0]
        cfg["subheadings"] = [
            {**base_style, **sub_overrides, "text": t}
            for t in subheadings if (t or "").strip()
        ]
    view = {**run, "config": cfg}

    layers = gd_layout.resolve_layers(view)
    canvas_w, canvas_h = _stage_dims(view, 3)
    w, h, px_scale = _hires_canvas(base, canvas_w, canvas_h)
    pack = registry.get_pack(run.get("brand_id"))
    lay = dict(logo_layout if logo_layout is not None else (run["config"].get("logo_layout") or {}))
    guard = _guard_copy(run, layers, base, w, h, pack, logo_png,
                        "frame_logo" if logo_png else "none", logo_layout=lay)
    if guard and guard.get("logo_position"):
        lay["position"] = guard["logo_position"]
    # Legibility where the copy really ended up: the layout brain picked the ink
    # for the zone it chose, and the guard may have moved the copy since.
    highlight_guard = text_optimizer.ensure_highlight_contrast(layers, base, pack)
    contrast_guard = text_optimizer.ensure_text_contrast(layers, base)
    png = render.render_layers(base, layers, w, h, px_scale=px_scale, pack=pack)
    logo_guard = None
    if logo_png:
        lay, logo_guard = _clear_frame_logo(run, png, logo_png, lay, layers, w, h,
                                            px_scale, pack)
        png = composite_logo(png, logo_png, lay)
    if report is not None:
        if guard:
            report["placement_guard"] = guard
        if logo_guard:
            report["logo_guard"] = logo_guard
        if highlight_guard:
            report["highlight_guard"] = highlight_guard
        if contrast_guard:
            report["contrast_guard"] = contrast_guard
    return png


def _clear_frame_logo(run: dict, frame_png: bytes, logo_png: bytes, layout: dict,
                      layers: list[dict], w: int, h: int, px_scale: float,
                      pack) -> tuple[dict, dict | None]:
    """The Stage-4 logo check for a frame rendered outside the studio: the
    requested corner when clear of the copy and the subject, else the first
    clear one. No clear corner is an honest :class:`PipelineError`."""
    from PIL import Image

    from .stage3_text import subject_guard
    from .stage4_logo.compositor import DEFAULT_LOGO_POSITION

    ink = subject_guard.text_ink_mask(layers, w, h, pack, px_scale=px_scale)
    s1, s2 = _approved_png(run, 1), _approved_png(run, 2)
    subject = subject_guard.subject_mask(s1, s2) if s1 is not None and s2 is not None else None
    base_w, base_h = Image.open(BytesIO(frame_png)).size
    logo_w, logo_h, logo_ink = _logo_geometry(logo_png)

    def place(position: str) -> dict:
        return _logo_ink_box(logo_placement(
            base_w, base_h, logo_w, logo_h, position=position,
            size_pct=layout.get("size_pct"), margin_pct=layout.get("margin_pct"),
            offset_x=int(layout.get("offset_x", 0) or 0),
            offset_y=int(layout.get("offset_y", 0) or 0)), logo_ink)

    try:
        position, record = subject_guard.logo_clear_position(
            requested=layout.get("position") or DEFAULT_LOGO_POSITION, place=place,
            base_w=base_w, base_h=base_h, ink=ink, subject=subject)
    except subject_guard.SubjectGuardError as exc:
        raise PipelineError(str(exc)) from exc
    return ({**layout, "position": position} if record else layout), record


def brand_logo_png(brand_id: str | None) -> bytes | None:
    """Best-effort fetch of a brand's real logo as PNG bytes for Stage 4.

    Pulls the brand's ingested logo from Firestore/GCS and rasterises it. Returns
    ``None`` on any failure (brand has no logo, backend app/GCS not available,
    offline tests) so the caller cleanly runs Stages 1–3 without a logo.
    """
    pack = registry.get_pack(brand_id)
    fid = getattr(pack, "firestore_brand_id", None)
    if not fid:
        return None
    try:
        from app.services import imaging, storage
        from app.services.gd_brand_source import brand_logo_record

        rec = brand_logo_record(fid)
        if not rec:
            return None
        data = storage.download_bytes(rec["file_url"])
        return imaging.to_png_logo(data, rec.get("file_name", ""), rec.get("file_type", ""))
    except Exception:  # noqa: BLE001 - logo is optional; never block generation
        return None


def stage4_logo_preview(run: dict, logo_w: int, logo_h: int) -> dict:
    """Bounding box the deterministic compositor will use (for the UI preview)."""
    w, h = _stage_dims(run, 4)
    layout = run["config"].get("logo_layout") or {}
    return logo_placement(
        w, h, logo_w, logo_h,
        position=layout.get("position", "top-left"),
        size_pct=layout.get("size_pct"),
        margin_pct=layout.get("margin_pct"),
        offset_x=int(layout.get("offset_x", 0) or 0),
        offset_y=int(layout.get("offset_y", 0) or 0),
    )
