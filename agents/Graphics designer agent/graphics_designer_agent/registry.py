"""Brand registry — the seam that turns the Graphics Designer into a multi-brand hub.

The pipeline, renderer and suggestion layer are a single SHARED ENGINE. Everything
that varies per brand — the colour palette, the brand-kit block, the Stage-1
gradient prompts, the Stage-2 element library, the font family, the default copy
and the suggestion content — lives in a per-brand ``BrandPack``. The engine asks
``get_pack(brand_id)`` for the active brand and never hard-codes one.

Phase A note: Legal Soft's data still physically lives in the shared modules
(``variants.py`` / ``tokens.py`` / ``suggestions.py`` / ``prompts/``) and the
per-stage packages (``stage1_gradient`` / ``stage2_element`` / ``stage3_text``)
— the legalsoft pack simply *references* it, so this seam changes no behaviour
and keeps the canonical prompts byte-identical. New brands ship their own
``brands/<id>/`` data module; relocating Legal Soft's content into
``brands/legalsoft/`` is a later, behaviour-neutral cleanup.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import suggestions as _s
from . import tokens as _t
from . import variants as _v
from .prompts import CANONICAL_SHA256, PROMPT_DIR
from .stage1_gradient import variants as _stage1
from .stage2_element import variants as _stage2
from .stage3_text import prompting as _stage3_prompting
from .stage3_text import style_options as _stage3

# The default brand when a run carries no ``brand_id`` (back-compat + Legal Soft).
DEFAULT_BRAND_ID = "legalsoft"


class UnknownBrand(KeyError):
    """``get_pack`` was asked for a brand id the registry does not hold.

    A ``KeyError`` so callers that already treat a missing key as "not found"
    keep working; a distinct class so the HTTP layer can answer 404 instead of
    500. Raised instead of the old silent Legal Soft fallback: a run started
    for a brand that does not exist must not quietly render as another brand.
    """

_AGENT_ROOT = Path(__file__).resolve().parents[1]

logger = logging.getLogger("graphics_designer.registry")


@dataclass(frozen=True)
class BrandPack:
    """Everything brand-specific the shared engine needs, for one brand."""

    id: str
    name: str
    prompts_dir: Path
    fonts_dir: Path
    canonical_sha256: dict

    # palette / kit
    locked_colors: dict
    brand_kit_block: str
    source_note_stage1: str
    text_colors: list

    # stage variant libraries
    stage1_variants: list
    stage2_variants: list
    stage2_blend_prompt: str
    stage2_categories: list

    # fonts
    font_family: str
    font_variants: list

    # default copy tokens (must match the bytes in this brand's prompt files)
    default_font: str
    default_headline: str
    default_highlight: str
    default_subtext_1: str
    default_subtext_2: str
    default_cta: str

    # The Firestore ``brands`` doc id this brand maps to, for pulling its logo at
    # Stage 4 (Issue 4). None until a brand's kit is ingested + mapped (Phase C);
    # the engine ``id`` above is a stable pack id, not the Firestore uuid.
    firestore_brand_id: str | None = None

    # Optional bundled brand logo, used at Stage 4 when the brand isn't (yet)
    # ingested into Firestore/GCS — e.g. local dev or an offline run. The
    # Firestore logo always takes precedence; this is a filesystem fallback so
    # Stage 4 still composites the real brand logo without a manual upload.
    logo_path: Path | None = None

    # Optional directory of on-brand logo VARIANTS (e.g. combined/favicon ×
    # gradient/neutral/solid). Stage 4 shows them as a pick-a-logo library so the
    # user chooses the variant they like instead of being forced onto one.
    logo_dir: Path | None = None

    # suggestion content (advisory copy, tuned per brand)
    onboarding_questions: list = field(default_factory=list)
    # Pre-generation discovery script (the "micro-conversation"). Defaults to the
    # generic set for templated brands; Legal Soft supplies its own flavoured copy.
    discovery_questions: list = field(default_factory=list)
    concept_rationale: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    ctas: list = field(default_factory=list)
    qa: dict = field(default_factory=dict)
    explore_reason: dict = field(default_factory=dict)
    explore_order: list = field(default_factory=list)
    curated_gradients: list = field(default_factory=list)
    curated_elements: list = field(default_factory=list)
    brand_gradient_hexes: set = field(default_factory=set)
    # Templated brands generate their prompts from the palette/domain instead of
    # shipping .txt files. When a filename is present here, it wins over disk.
    inline_prompts: dict | None = None

    # ── prompt access (inline generated, else per-brand prompts dir) ────────────
    def load_prompt(self, filename: str) -> str:
        if self.inline_prompts and filename in self.inline_prompts:
            return self.inline_prompts[filename]
        return (self.prompts_dir / filename).read_bytes().decode("utf-8")

    def prompt_hash(self, filename: str) -> str:
        if self.inline_prompts and filename in self.inline_prompts:
            return hashlib.sha256(self.inline_prompts[filename].encode("utf-8")).hexdigest()
        return hashlib.sha256((self.prompts_dir / filename).read_bytes()).hexdigest()

    def verify_integrity(self) -> list[str]:
        problems: list[str] = []
        for name, expected in self.canonical_sha256.items():
            path = self.prompts_dir / name
            if not path.exists():
                problems.append(f"missing prompt file: {name}")
                continue
            actual = self.prompt_hash(name)
            if actual != expected:
                problems.append(f"prompt modified: {name} ({actual[:12]}… != {expected[:12]}…)")
        return problems

    # ── variant lookups ───────────────────────────────────────────────────────
    def stage1_variant(self, variant_id: str) -> dict:
        return next(v for v in self.stage1_variants if v["id"] == variant_id.upper())

    def stage2_variant(self, variant_id: str) -> dict:
        return next(v for v in self.stage2_variants if v["id"] == variant_id.upper())

    # ── fonts ──────────────────────────────────────────────────────────────────
    def font_names(self) -> list[str]:
        return [v["name"] for v in self.font_variants]

    def font_file(self, name: str) -> str:
        table = {v["name"]: v["file"] for v in self.font_variants}
        return table.get(name, table[self.default_font])

    # ── factory config defaults (used by runs.create_run) ──────────────────────
    def default_stage3_styles(self) -> dict:
        sizes = _stage3.DEFAULT_TEXT_SIZE_PCT
        return {
            "headline": {"font": self.default_font, "color": "dark",
                         "size_pct": sizes["headline"],
                         "placement": _t.DEFAULT_TEXT_PLACEMENT, "offset_x": 0, "offset_y": 0},
            "highlight": {"font": self.default_font, "color": "gradient"},
            "cta": {"font": self.default_font, "size_pct": sizes["cta"],
                    "placement": _t.DEFAULT_CTA_PLACEMENT, "offset_x": 0, "offset_y": 0},
        }

    def default_subheadings(self) -> list:
        def line(text: str) -> dict:
            return {"text": text, "font": self.default_font, "color": "dark",
                    "size_pct": _stage3.DEFAULT_TEXT_SIZE_PCT["subheading"],
                    "placement": _t.DEFAULT_TEXT_PLACEMENT, "offset_x": 0, "offset_y": 0,
                    "approved": False}
        return [line(self.default_subtext_1), line(self.default_subtext_2)]


def _build_legalsoft() -> BrandPack:
    """Legal Soft pack — references the current in-repo data (Phase A, no moves)."""
    return BrandPack(
        id="legalsoft",
        name="Legal Soft",
        prompts_dir=PROMPT_DIR,
        fonts_dir=_AGENT_ROOT / "Causten Font Family",
        canonical_sha256=CANONICAL_SHA256,
        firestore_brand_id="9717e502d6774c57a458771d1bd7c281",
        logo_path=_AGENT_ROOT / "assets" / "brand-logos" / "legalsoft" / "combined-solid.png",
        logo_dir=_AGENT_ROOT / "assets" / "brand-logos" / "legalsoft",
        locked_colors=_v.LOCKED_COLORS,
        brand_kit_block=_v.BRAND_KIT_BLOCK,
        source_note_stage1=_stage1.SOURCE_NOTE_STAGE1,
        text_colors=_stage3.TEXT_COLORS,
        stage1_variants=_stage1.STAGE1_VARIANTS,
        stage2_variants=_stage2.STAGE2_VARIANTS,
        stage2_blend_prompt=_stage2.STAGE2_BLEND_PROMPT,
        stage2_categories=_stage2.STAGE2_CATEGORIES,
        font_family=_v.FONT_FAMILY,
        font_variants=_v.FONT_VARIANTS,
        default_font=_t.DEFAULT_FONT,
        default_headline=_stage3_prompting.DEFAULT_HEADLINE,
        default_highlight=_stage3_prompting.DEFAULT_HIGHLIGHT,
        default_subtext_1=_stage3_prompting.DEFAULT_SUBTEXT_1,
        default_subtext_2=_stage3_prompting.DEFAULT_SUBTEXT_2,
        default_cta=_stage3_prompting.DEFAULT_CTA,
        onboarding_questions=_s.ONBOARDING_QUESTIONS,
        discovery_questions=_s.DISCOVERY_QUESTIONS,
        concept_rationale=_s._CONCEPT_RATIONALE,
        hooks=_s._HOOKS,
        ctas=_s._CTAS,
        qa=_s._QA,
        explore_reason=_s._EXPLORE_REASON,
        explore_order=_s._EXPLORE_ORDER,
        curated_gradients=_s._CURATED_GRADIENTS,
        curated_elements=_s._CURATED_ELEMENTS,
        brand_gradient_hexes=_s._BRAND_GRADIENT_HEXES,
    )


# Registry of available brands. New brands register their pack here.
_PACKS: dict[str, BrandPack] = {}
# Guards the build-then-rebind below so a concurrent reader can never observe
# a partially-built registry — _PACKS is only ever reassigned wholesale, atop
# a LOCALLY-built dict, never mutated in place while other threads can see it.
_PACKS_LOCK = threading.Lock()

# App-level injection point (Stage 4): a callable returning templated-brand
# spec dicts (the templated_brands.SPECS contract), set by the app at startup.
# None means "no dynamic source" — keeps this package free of Firestore/app
# imports; the callable itself is the only seam.
_DYNAMIC_SOURCE: Callable[[], list[dict]] | None = None

# Second app-level seam: a callable returning the dynamic brand set's VERSION
# (an int the store bumps on every brand write). ``refresh()`` only clears the
# instance that served the request; Cloud Run runs several, so a brand created
# on one instance used to stay invisible on the others until they restarted.
# With a version source every instance compares one small number — at most
# once per ``VERSION_CHECK_SECONDS`` — and rebuilds when it moved.
_VERSION_SOURCE: Callable[[], int] | None = None
VERSION_CHECK_SECONDS = 10.0
_loaded_version: int | None = None      # version the current _PACKS was built from
_version_seen: int | None = None        # last value the source returned
_version_checked_at: float | None = None

# The dynamic packs the source last returned successfully. A source that RAISES
# means "could not read the brands" - not "there are none": the rebuild keeps
# these, leaves ``_loaded_version`` where it was, and retries after
# ``VERSION_CHECK_SECONDS``. Recording the version over an empty read used to
# make every member brand 404 on that instance until the next brand write.
_last_dynamic: dict[str, "BrandPack"] = {}
_dynamic_failed_at: float | None = None  # monotonic time of the last failed read


def register_dynamic_source(fn: Callable[[], list[dict]] | None) -> None:
    """App-level injection point: a callable returning templated-brand spec
    dicts (the templated_brands.SPECS contract). Keeps this package free of
    Firestore/app imports. Pass None to detach."""
    global _DYNAMIC_SOURCE, _last_dynamic
    _DYNAMIC_SOURCE = fn
    _last_dynamic = {}  # packs kept from a previous source are not this one's
    refresh()


def register_version_source(fn: Callable[[], int] | None) -> None:
    """App-level injection point: a callable returning the dynamic brand set's
    current version. Only consulted while dynamic brands are enabled. Pass
    None to detach."""
    global _VERSION_SOURCE
    _VERSION_SOURCE = fn
    refresh()


def refresh() -> None:
    """Drop the pack cache; next access rebuilds (call after enrichment runs).
    Lock-guarded so it can't interleave mid-build with `_registry()` and clobber
    (or be clobbered by) a build that's already in flight."""
    global _PACKS, _version_checked_at, _dynamic_failed_at
    with _PACKS_LOCK:
        _PACKS = {}
        _version_checked_at = None  # the next access re-reads the version too
        _dynamic_failed_at = None   # and retries a source that last failed


def _dynamic_enabled() -> bool:
    """Default on, matching production; ``GD_DYNAMIC_BRANDS=0`` (or
    ``false``/``off``) is the kill switch back to the static packs only."""
    return _DYNAMIC_SOURCE is not None and (
        os.getenv("GD_DYNAMIC_BRANDS", "1").strip().lower() not in ("0", "false", "off"))


def _observe_version(*, force: bool = False) -> int | None:
    """The dynamic brand set's version, read from the source at most once per
    ``VERSION_CHECK_SECONDS`` (``force`` bypasses the throttle — used at build
    time so the version recorded is the one the packs were really built from).

    ``None`` when there is nothing to compare (no source, or dynamic brands
    off). A failing source keeps the last value it returned and logs: a
    version read that cannot run must never take the registry down with it.
    """
    global _version_seen, _version_checked_at
    if _VERSION_SOURCE is None or not _dynamic_enabled():
        return None
    now = time.monotonic()
    if (not force and _version_checked_at is not None
            and (now - _version_checked_at) < VERSION_CHECK_SECONDS):
        return _version_seen
    try:
        seen: int | None = int(_VERSION_SOURCE())
    except Exception as exc:  # noqa: BLE001 - keep serving the packs we have
        logger.warning("brand version source failed; keeping the loaded packs: %s", exc)
        seen = _version_seen
    _version_checked_at = now
    _version_seen = seen
    return seen


def _stale() -> bool:
    """Whether the built registry predates the store's current version - or was
    built while the dynamic source could not be read and the retry window has
    passed (an outage must not pin an instance to a partial brand set)."""
    if _dynamic_failed_at is not None:
        return (time.monotonic() - _dynamic_failed_at) >= VERSION_CHECK_SECONDS
    seen = _observe_version()
    return seen is not None and seen != _loaded_version


def _registry() -> dict[str, BrandPack]:
    """Fast path: an already-built, non-empty `_PACKS` is read lock-free.
    Slow path (build or rebuild needed): acquire the lock, double-check under
    it (another thread may have just finished building), then assemble the
    WHOLE registry into a local dict — never touching the module-level
    `_PACKS` until it's complete — and rebind it in one atomic assignment.
    A concurrent reader therefore only ever sees either the old registry or
    the fully-built new one, never a partially-populated dict."""
    global _PACKS, _loaded_version, _last_dynamic, _dynamic_failed_at
    if _PACKS and not _stale():
        return _PACKS
    with _PACKS_LOCK:
        if _PACKS and not _stale():
            return _PACKS
        # Read the version BEFORE listing brands: a write that lands between
        # the two is then newer than the recorded version and triggers the
        # next rebuild instead of being missed for good.
        version_at_build = _observe_version(force=True)
        local: dict[str, BrandPack] = {DEFAULT_BRAND_ID: _build_legalsoft()}
        # Templated brands (Phase C). Lazy import avoids a cycle — templated_brands
        # imports BrandPack from this module.
        from . import library_variants, templated_brands

        for pack in templated_brands.build_all():
            local[pack.id] = pack

        # Dynamic brands (Stage 4, Firestore-backed). Flag-gated so the registry
        # is byte-identical to today when unset, and fault-isolated: one bad
        # spec is logged and skipped, never fatal to the whole registry. Static
        # packs always win on id collision (setdefault).
        source_read = True
        dynamic: dict[str, BrandPack] = {}
        if _dynamic_enabled():
            try:
                specs = list(_DYNAMIC_SOURCE())
            except Exception as exc:  # noqa: BLE001 - unreadable is not empty: keep what we had
                source_read = False
                dynamic = dict(_last_dynamic)
                logger.warning(
                    "GD brand source unreadable; serving the %d dynamic brand(s) from the "
                    "last good read and retrying in %.0fs: %s",
                    len(dynamic), VERSION_CHECK_SECONDS, exc)
            else:
                for spec in specs:
                    try:
                        pack = templated_brands.build_templated_pack(spec)
                    except Exception as exc:  # one bad brand must not kill the registry
                        logger.warning("dynamic brand %r skipped: %s", spec.get("id"), exc)
                        continue
                    dynamic.setdefault(pack.id, pack)
            for pid, pack in dynamic.items():
                local.setdefault(pid, pack)  # static packs win on collision

        # Design-library variants (distilled from each brand's real, human-made
        # creatives) are appended AFTER every pack is built — append-only and
        # fault-isolated, so a bad library entry can never lose a brand.
        for bid, pack in local.items():
            try:
                local[bid] = library_variants.extend_pack(pack)
            except Exception as exc:  # noqa: BLE001 - library extras are optional
                logger.warning("library variants skipped for %r: %s", bid, exc)

        _PACKS = local
        if source_read:
            _loaded_version = version_at_build
            _last_dynamic = dynamic
            _dynamic_failed_at = None
        else:
            # The version is NOT advanced: the next successful read still sees
            # whatever moved, instead of the outage being recorded as current.
            _dynamic_failed_at = time.monotonic()
        return _PACKS


def get_pack(brand_id: str | None = None) -> BrandPack:
    """The active brand pack.

    ``None``/empty resolves to Legal Soft (back-compat with runs created before
    brands existed). An id the registry does not hold raises
    :class:`UnknownBrand` — never a silent fallback, because a creative rendered
    in the wrong brand's colours is worse than an honest 404.
    """
    reg = _registry()
    if not brand_id:
        return reg[DEFAULT_BRAND_ID]
    try:
        return reg[brand_id]
    except KeyError:
        raise UnknownBrand(brand_id) from None


def list_packs() -> list[dict]:
    """Lightweight brand list for the UI selector (id + display name)."""
    return [{"id": p.id, "name": p.name} for p in _registry().values()]
