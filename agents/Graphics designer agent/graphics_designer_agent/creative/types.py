"""Creative-Agent taxonomy: the 4-step model, routing, and the autonomous warning.

This sits one layer above ``reference_library.CREATIVE_TYPES`` (the format/routing
source of truth). It adds the things the *agent* needs that the library does not:
the four pipeline steps, the per-type planning hint, and the mandatory warning the
UI must show — and the user must acknowledge — before autonomous mode takes over.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from .. import reference_library as rl

# The four steps every Creative-Agent run moves through (spec "Autonomous Mode").
# In manual mode the user drives each; in autonomous mode the agent runs them all,
# logging a decision at each step.
STEPS: list[dict[str, str]] = [
    {"key": "intent", "label": "User intent gathering",
     "detail": "Understand the goal, audience, and message for this creative."},
    {"key": "strategy", "label": "Creative strategy & concept",
     "detail": "Decide the angle, tone, and the structure of the piece."},
    {"key": "layout", "label": "Layout, design & element placement",
     "detail": "Plan frames/slides/sections, copy, and visual hierarchy."},
    {"key": "output", "label": "Asset selection & final output",
     "detail": "Render the finished PDF / PPTX / image set, grounded in brand precedent."},
]

STEP_KEYS = [s["key"] for s in STEPS]


def step_index(key: str) -> int:
    return STEP_KEYS.index(key) if key in STEP_KEYS else -1


# Verbatim from the spec — shown on autonomous activation; the user must
# acknowledge it before the agent proceeds.
AUTONOMOUS_WARNING = (
    "Autonomous Mode is now active. The agent will handle your entire creative "
    "end-to-end based on AI recommendations. You can review and override at any "
    "point, but all decisions — including layout, copy, colors, and assets — will "
    "be made by the agent until you manually take control."
)

# Per-type guidance the planner leans on. Frame/section counts are *defaults* the
# agent may adjust for the brief.
PLAN_HINTS: dict[str, dict[str, Any]] = {
    "carousel": {"unit": "frame", "default_count": 5, "min": 3, "max": 8,
                 "roles": ["hook", "body", "cta"]},
    "presentation": {"unit": "slide", "default_count": 6, "min": 3, "max": 15,
                     "roles": ["title", "content", "closing"]},
    "blog": {"unit": "image", "default_count": 3, "min": 1, "max": 6,
             "roles": ["cover", "inline"]},
}


def _document_hint(kind: str, unit: str, roles: list[str]) -> dict[str, Any]:
    """A brochure / flyer's page counts come from ``document_rules`` (the
    ``shapes`` section of ``document_spec.json``), never from a literal here."""
    from . import document_rules

    lo, hi = document_rules.shape_limits(kind)["content_pages"]
    return {"unit": unit, "default_count": document_rules.default_content_pages(kind),
            "min": lo, "max": hi, "roles": roles}


PLAN_HINTS["brochure"] = _document_hint("brochure", "section", ["cover", "content", "contact"])
PLAN_HINTS["flyer"] = _document_hint("flyer", "page", ["flyer"])     # one page

#: The types that are made as a paper document from the brochure/flyer contract.
#: (Their paper sizes and limits: ``document_rules.paper_rules`` / ``shape_limits``.)
DOCUMENT_TYPES: tuple[str, ...] = ("brochure", "flyer")


# =========================================================================== #
# THE PLAN CONTRACT — brochure + flyer
#
# The single written definition of what the planner hands the renderer (and,
# later, the frontend). Every name below is a wire name. Rules that apply to
# every plan:
#
# * ``source``: ``"llm"`` = the agent wrote words on these pages (after the
#   no-invention and verbatim checks); ``"manual"`` = no agent-written words —
#   either the empty skeleton (``use_llm=False``) or ``copy_mode="exact_only"``
#   placement of the user's own words. Carousel / presentation / blog plans
#   built without the model say ``"template"`` (legacy fixed copy) — they are
#   outside this contract.
# * Supplied facts never round-trip through the model. Contact, event details,
#   price line, CTA label/url and a supplied testimonial are placed into the
#   plan by CODE, byte for byte (the model only writes a ``{{token}}`` where one
#   belongs, e.g. ``{{event.date}}``; code fills any slot it left out).
# * ``needs`` lists facts the piece would use but the user has not given, as
#   :class:`Need` ``{key, label}`` — ``key`` is a facts path from ``NEED_KEYS``
#   the UI turns into the right input. Never filled in with invented values.
# * ``unplaced_copy`` lists parts of the user's own copy (``final_copy`` parts and
#   spans quoted in the brief) the plan could not carry verbatim after one
#   repair — the UI shows them so the user can paste them where they belong.
# * ASK, DON'T INVENT. Before any copy is written the planner checks the user's
#   material against ``creative/document_spec.json`` (what each piece / flyer
#   kind needs). If an essential is missing it returns :class:`NeedsInput`
#   (``status: "needs_input"``) — questions, no copy. Answers come back as
#   ``{key: text}`` (see :class:`Question`). After the spec's round cap
#   (``limits.max_question_rounds``), or with ``proceed_with_gaps=True``, it
#   plans with what exists: missing parts go in ``left_out``, pages shrink,
#   nothing is filled in. If not even a minimal piece is possible:
#   :class:`NotEnoughMaterial` (``status: "not_enough_material"``).
# * Every agent-written content line restates the user's material (or the
#   brand's own stored facts, ``known_from_brand``); a line that cannot be
#   traced, repeats another line, or invents a step is repaired once, then
#   dropped and listed in ``dropped_copy`` — never kept.
# * ``required_copy`` (quoted brief text, "must appear" lines, compliance lines,
#   a stated core message, words the user approved) is checked verbatim on
#   EVERY plan; a line the model leaves out is placed by code
#   (``placed_by_code``), never dropped. Store it once on the run and pass it
#   back as ``plan(required_copy=…)``; answering only facts questions should
#   use ``planner.apply_facts`` (no model call, no copy rewritten).
# =========================================================================== #

PlanStatus = Literal["ready", "needs_input", "not_enough_material"]

PlanSource = Literal["llm", "manual"]


class Contact(TypedDict, total=False):
    name: str
    phone: str
    email: str
    website: str
    address: str


class Testimonial(TypedDict, total=False):
    quote: str        # required when a testimonial is supplied
    author: str       # required when a testimonial is supplied
    role: str


class EventFacts(TypedDict, total=False):
    date: str
    time: str
    venue: str
    speaker: str


class CTA(TypedDict, total=False):
    label: str        # the button text
    url: str


class Facts(TypedDict, total=False):
    """Everything the user supplied that must never be invented. All optional.
    Each string here that belongs on the page must appear in the plan exactly."""
    contact: Contact
    testimonial: Testimonial
    final_copy: list[str]   # the user's own copy; split into parts on blank lines
    copy_mode: Literal["assist", "exact_only"]
    # "assist" (default): the agent may write around the user's words.
    # "exact_only": the plan contains ONLY the user's words — the model just
    #   decides which page/field each part goes in; source becomes "manual".
    event: EventFacts
    price_line: str
    cta: CTA


class Need(TypedDict):
    key: str      # a facts path from NEED_KEYS, or an answer key from the spec
    label: str    # short human wording, e.g. "Contact phone"


class Choice(TypedDict):
    value: str
    label: str


class Question(TypedDict, total=False):
    """One thing the planner needs from the user. Text comes from the spec.
    The answer goes back as ``{key: text}``. ``key`` is either a facts path
    (``event.date``, ``cta.url``, ``contact.phone``, ``price_line``…; merged
    into ``Facts`` and placed by code) or an answer key from the spec's
    ``answer_keys`` (shipped: ``message``, ``points``, ``steps``, ``audience``,
    ``offer``, ``terms``, ``page_count``, ``flyer_kind``)."""
    key: str                      # required
    question: str                 # required — plain words, answerable in a line or a list
    why: str                      # required
    example: str                  # required — an example, never used as copy
    label: str                    # short field label, e.g. "Points to list"
    kind: Literal["line", "list", "choice"]
    choices: list[Choice]         # for kind == "choice"


class NeedsInput(TypedDict, total=False):
    """Returned INSTEAD of a plan when an essential is missing. No copy."""
    status: Literal["needs_input"]
    type: str
    creative_type: str
    questions: list[Question]     # most important first; at most limits.max_questions
    understood: list[str]         # the material the planner did find (user's words)
    count: int                    # pages it would plan
    variant: str                  # flyer: the kind, when known
    round: int                    # this question round (1, 2…); store it on the run
    required_copy: list[str]      # lines that must appear verbatim — store once, pass to every plan
    known_from_brand: list[str]   # material taken from the brand's own stored facts


class NotEnoughMaterial(NeedsInput, total=False):
    """Even "make it with what I gave" cannot make a minimal piece. API code:
    ``not_enough_material``. Carries the one question that would unblock it."""
    reason: str                   # one line for the user


# --- brochure -------------------------------------------------------------- #

BrochureTemplate = Literal["card_grid", "steps", "testimonial", "cta_contact"]


class BrochureCover(TypedDict):
    title: str
    highlight: str    # a phrase copied exactly from ``title``, or ""
    subtitle: str     # code appends any event detail / price line the copy left no room for
    bg: str           # short photographic scene — no text, no logos


class Card(TypedDict):
    title: str
    bullets: list[str]   # 0-4 strings (a bare string is rejected, never split)
    initials: str        # <= 3 chars for the avatar circle


class Step(TypedDict):
    title: str
    desc: str


class CardGridPage(TypedDict):
    template: Literal["card_grid"]
    heading: str
    highlight: str
    bg: str
    cards: list[Card]    # 1-6


class StepsPage(TypedDict):
    template: Literal["steps"]
    heading: str
    highlight: str
    bg: str
    steps: list[Step]    # 1-3


class TestimonialPage(TypedDict):
    """Exists ONLY when ``Facts.testimonial`` was supplied; quote/author/role
    are stamped from it by code."""
    template: Literal["testimonial"]
    quote: str
    author: str
    role: str
    bg: str


class CtaContactPage(TypedDict):
    """The closing page — always exactly one, always last."""
    template: Literal["cta_contact"]
    heading: str         # Facts.cta.label when supplied (placed by code)
    highlight: str
    body: str            # 1-2 sentences written for THIS brand and brief; code may append
                         # Facts.cta.url. Never a canned sentence ("" when there is none).
    bg: str
    contact: Contact     # stamped from Facts.contact + the brand kit website; may be {}


BrochurePage = CardGridPage | StepsPage | TestimonialPage | CtaContactPage


class BrochurePlan(TypedDict):
    status: Literal["ready"]
    type: Literal["brochure"]
    source: PlanSource
    left_out: list[Need]          # what "make it with what I gave" left out (not filled)
    dropped_copy: list[str]       # agent lines dropped: untraceable, repeated, or not the user's steps
    round: int                    # question rounds that preceded this plan
    required_copy: list[str]      # lines that must appear verbatim (checked on every plan)
    placed_by_code: list[str]     # required lines the model left out, placed verbatim by code
    known_from_brand: list[str]   # material taken from the brand's own stored facts
    needs: list[Need]
    unplaced_copy: list[str]   # user copy the plan could not carry verbatim
    cover: BrochureCover
    pages: list[BrochurePage]   # exactly ``count`` content pages (2-8); the cover is extra
    # bookkeeping the pipeline already reads
    creative_type: str
    count: int
    grounded: bool
    rationale: str
    decisions: list[dict]


# --- flyer (one page) ------------------------------------------------------ #

FlyerVariant = Literal["event", "service", "promo"]


class FlyerDetail(TypedDict):
    label: str        # "Date", "Time", "Where", "Speaker", "Price"…
    value: str


class FlyerPlan(TypedDict):
    status: Literal["ready"]
    type: Literal["flyer"]
    source: PlanSource
    left_out: list[Need]
    dropped_copy: list[str]
    round: int
    required_copy: list[str]
    placed_by_code: list[str]
    known_from_brand: list[str]
    needs: list[Need]
    unplaced_copy: list[str]   # user copy the plan could not carry verbatim
    variant: FlyerVariant
    headline: str
    highlight: str    # a phrase copied exactly from ``headline``, or ""
    subhead: str
    details: list[FlyerDetail]   # 0-6; Facts.event entries first, placed by code
    bullets: list[str]           # 0-5
    price_line: str              # stamped from Facts.price_line, else ""
    cta: CTA                     # label from Facts.cta or the model; url only from Facts.cta
    contact: Contact             # stamped from Facts.contact + the brand kit website
    bg: str
    creative_type: str
    count: int                   # always 1
    grounded: bool
    rationale: str
    decisions: list[dict]


BROCHURE_TEMPLATES: tuple[str, ...] = ("card_grid", "steps", "testimonial", "cta_contact")
FLYER_VARIANTS: tuple[str, ...] = ("event", "service", "promo")
CONTACT_KEYS: tuple[str, ...] = ("name", "phone", "email", "website", "address")
EVENT_KEYS: tuple[str, ...] = ("date", "time", "venue", "speaker")
# Every key a Need may carry (one input per key in the UI).
NEED_KEYS: tuple[str, ...] = (
    tuple(f"contact.{k}" for k in CONTACT_KEYS)
    + tuple(f"event.{k}" for k in EVENT_KEYS)
    + ("testimonial", "price_line", "cta.label", "cta.url", "final_copy")
)


def creative_agent_types() -> list[dict[str, Any]]:
    """The types this agent owns (everything that routes here), UI-ready. A
    brochure / flyer row also says which paper sizes it is offered at and the
    default (``document_rules.paper_rules``)."""
    from . import document_rules

    out: list[dict[str, Any]] = []
    for key, spec in rl.CREATIVE_TYPES.items():
        if spec.get("routes_to") != "creative_agent":
            continue
        hint = PLAN_HINTS.get(key, {})
        row = {
            "key": key,
            "label": spec.get("label", key),
            "aspect_ratio": spec.get("aspect_ratio"),
            "orientation": spec.get("orientation"),
            "multi_frame": spec.get("multi_frame", False),
            "output_format": spec.get("output_format", "image"),
            "notes": spec.get("notes", ""),
            "unit": hint.get("unit", "frame"),
            "default_count": hint.get("default_count", 1),
            "min_count": hint.get("min", 1),
            "max_count": hint.get("max", 12),
        }
        if key in DOCUMENT_TYPES:
            paper = document_rules.paper_rules(key)
            row["paper_sizes"] = list(paper["offered"])
            row["default_paper_size"] = paper["default"]
        out.append(row)
    return out


def is_creative_agent_type(creative_type: str) -> bool:
    return rl.routes_to_creative_agent(creative_type)


def require_known(creative_type: str) -> None:
    if not rl.is_known_type(creative_type):
        raise ValueError(f"Unknown creative type: {creative_type}")
    if not rl.routes_to_creative_agent(creative_type):
        raise ValueError(
            f"'{creative_type}' is a standard social post — use the Graphics "
            f"Studio editor, not the Creative Agent."
        )
