"""Creative Agent API — the dedicated rail for brochures, flyers, decks, carousels, blogs.

Standard social posts stay on the 4-stage Graphics Studio editor (``/api/gd``).
Everything else routes here (``/api/creative``): the agent plans the piece,
grounds it in the brand's prior creatives, and renders a real PDF / PPTX / image
set — manually step-by-step, or fully autonomously after the user acknowledges
the mandatory warning. Every decision is logged for audit; human override is one
call away.

Endpoints (all under ``/api/creative``):
- ``GET  /creative/types``                 routed types + 4 steps + warning + engines + paper sizes
- ``POST /creative/runs``                  create a run (type + brief + facts/paper/pages)
- ``GET  /creative/runs/{id}``             fetch a run (artifact URLs; brochure/flyer slot view + pages)
- ``POST /creative/runs/{id}/intent``      capture brief/answers (step 1); replaces facts/paper/pages
- ``POST /creative/runs/{id}/acknowledge`` ack the autonomous-mode warning
- ``POST /creative/runs/{id}/plan``        build the reviewable plan (step 3), or the planner's questions
- ``POST /creative/runs/{id}/answers``     answer the planner's questions, then plan again
- ``POST /creative/runs/{id}/plan/text``   save copy edits (carousel frames, or brochure/flyer slots)
- ``POST /creative/runs/{id}/plan/approve``approve the plan
- ``POST /creative/runs/{id}/generate``    render final artifacts (step 4)
- ``POST /creative/runs/{id}/pages/{index}/render`` set one brochure/flyer page again (no image call)
- ``POST /creative/runs/{id}/autonomous``  run all four steps end-to-end
- ``POST /creative/runs/{id}/override``    take manual control (one click)
- ``GET  /creative/runs/{id}/decisions``   the decision log
- ``GET  /creative/runs/{id}/artifact/{name}`` download one produced artifact or page preview

Refusals a client acts on carry a stable ``code`` beside the sentence in
``detail``: ``422 text_cannot_fit`` (with ``errors``), ``409
generation_in_progress`` (with the running ``progress``) and ``409
photos_missing``. No storage path (``gs://``) is ever part of a response.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Path
from fastapi.responses import JSONResponse, Response, StreamingResponse
from google.api_core.exceptions import NotFound
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, field_validator,
                      model_validator)

from app.security import get_current_user
from app.config import settings
from app.services import firestore_repo
from app.services.run_tracking import CHANGE, JOB, Activity, ActivityTrail, silent

# On sys.path via app.__init__ (agent root registered there).
from graphics_designer_agent import reference_library as rl
from graphics_designer_agent import registry
from graphics_designer_agent.creative import document_builder as db
from graphics_designer_agent.creative import pipeline
from graphics_designer_agent.creative import planner as cplanner
from graphics_designer_agent.creative import runs as cruns
from graphics_designer_agent.creative import types as ctypes
from graphics_designer_agent.creative import document_rules
from graphics_designer_agent.creative import plan_slots
from graphics_designer_agent.creative.plan_slots import MAX_SLOTS_PER_PAGE

router = APIRouter()
logger = logging.getLogger("agentos.creative")

# The paper settings must leave every document kind a valid offer — checked
# here, at startup, so a bad GD_PAPER_SIZES / GD_DEFAULT_PAPER_SIZE stops the
# service with the reason instead of failing its first brochure request.
document_rules.check_settings()

# The Creative rail is the Graphics Designer's document arm — same agent (a1)
# in the catalog, so its activity lands in the same per-agent run table.
CREATIVE_AGENT_ID = "a1"
CREATIVE_AGENT_NAME = "Graphics Designer"


#: Every unit of Creative Agent work lands here — see THE RULE in run_tracking.py.
#: Recorded: the run (JOB), each generation (OUTPUT), a saved copy edit and a
#: page re-render (CHANGE — the deliverable changed, no new creative and no
#: image spent). Intent, planning, approval and manual override stay outside:
#: the run is the unit of work, not each click inside it.
trail = ActivityTrail(agent_id=CREATIVE_AGENT_ID, agent_name=CREATIVE_AGENT_NAME,
                      category="design")


# --------------------------------------------------------------------------- #
# Serialization helpers
# --------------------------------------------------------------------------- #

#: Run fields that are server bookkeeping (storage refs of photos/previews, the
#: rows they are served from, the user's typed words) — never sent as they are.
_INTERNAL_KEYS = frozenset({"photos", "photo_sources", "previews", "page_rows", "brand_kit_facts",
                            "pending_pages", "user_words", "photo_slots"})
_GS_URI = re.compile(r"gs://[^\s\"'<>]*")


def _artifact_url(run_id: str, name: str) -> str:
    return f"/api/creative/runs/{run_id}/artifact/{name}"


def _scrub(value: Any) -> Any:
    """Deep copy with every ``gs://`` path replaced — a storage location is
    never part of a client response, whatever field it hid in."""
    if isinstance(value, str):
        return _GS_URI.sub("[stored file]", value) if "gs://" in value else value
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _client_artifact(run_id: str, meta: dict) -> dict:
    out = {k: v for k, v in meta.items() if k != "ref"}
    out["url"] = _artifact_url(run_id, meta["name"])
    # An opaque version token in place of the storage ref: it changes when the
    # file does, and says nothing about where it is stored.
    out["ref"] = hashlib.sha256(str(meta.get("ref") or "").encode()).hexdigest()[:16]
    return out


def _to_client(run: dict) -> dict:
    out = {k: v for k, v in run.items() if k not in _INTERNAL_KEYS}
    out["artifacts"] = [_client_artifact(run["id"], a) for a in run.get("artifacts", [])]
    out["references"] = [{k: v for k, v in r.items() if k not in ("gs_uri", "abs_path")}
                         for r in run.get("references") or [] if isinstance(r, dict)]
    if run.get("creative_type") in ctypes.DOCUMENT_TYPES:
        out["plan"] = pipeline.client_plan(run)
        out["pages"] = pipeline.client_pages(run, lambda name: _artifact_url(run["id"], name))
        progress = run.get("progress")
        if isinstance(progress, dict):
            # Server-computed: a generation whose heartbeat went quiet past the
            # window may be reclaimed by a new press. Offer "make it again"
            # on THIS, never on the client's own clock.
            out["progress"] = {**progress, "stale": progress.get("state") == "generating"
                               and not cruns.generation_in_flight(progress)}
    return _scrub(out)


def _owned(run_id: str, user: dict) -> dict:
    run = cruns.get_run(run_id)
    if not run or run.get("user_id") != str(user["id"]):
        raise HTTPException(404, "Run not found")
    return run


def _flyer_enabled() -> bool:
    """The setting ``gd_flyer`` (env ``GD_FLYER``, default off; parsed once at
    startup): the flyer is listed and accepted only while it is on. Off, it
    does not exist as far as a client can tell — not listed, and a create
    answers exactly as an unknown type."""
    return bool(settings.gd_flyer)


def _offered(creative_type: str) -> bool:
    """A type this deployment accepts on the Creative rail right now."""
    return rl.is_known_type(creative_type) and (creative_type != "flyer" or _flyer_enabled())


def _refusal(act: Optional[Activity], status: int, code: str, detail: str,
             **extra: Any) -> JSONResponse:
    """A refusal the client acts on: ``{code, detail, ...}``. A refusal is not
    a unit of work, so a recorded route's row is skipped."""
    if act is not None:
        act.skip(f"refused: {code}")
    return JSONResponse(status_code=status, content=_scrub({"code": code, "detail": detail, **extra}))


#: What a client hears about a fault of ours outside a generation (the cause is
#: logged, never sent).
_SERVER_FAULT = "Something went wrong on our side, so this did not finish — please try again."


def _document_error(exc: Exception, act: Optional[Activity] = None, *,
                    generating: bool = False) -> JSONResponse:
    """THE mapping from an error to an answer. Returns the coded refusals
    (409 / 422); raises the plain ones: 400 with the user's own sentence ONLY
    for ``pipeline.USER_REFUSALS``; 503 for a store outage; 500 with a generic
    sentence for everything else (``generating``: the generation sentence the
    run itself records)."""
    if isinstance(exc, pipeline.GenerationInProgress):
        return _refusal(act, 409, "generation_in_progress", str(exc), progress=exc.progress)
    if isinstance(exc, pipeline.TextCannotFit):
        return _refusal(act, 422, "text_cannot_fit", str(exc), errors=[
            {k: e.get(k) for k in ("page_index", "slot_key", "chars_over")} for e in exc.errors])
    if isinstance(exc, pipeline.PhotosMissing):
        return _refusal(act, 409, "photos_missing", str(exc))
    if isinstance(exc, pipeline.NotEnoughMaterial):
        # Not a failure: the planner's own sentence, and the one question that
        # would unblock it (also kept on the run as ``questions``).
        return _refusal(act, 422, "not_enough_material", str(exc),
                        questions=list(exc.result.get("questions") or []),
                        round=exc.result.get("round"))
    if isinstance(exc, cplanner.FactTooLong):
        # A supplied fact over its cap, refused by the planner before any text
        # work — the same 422 the request caps answer, with its own sentence.
        return _refusal(act, 422, "input_too_long", str(exc))
    if isinstance(exc, pipeline.USER_REFUSALS):   # the user's to act on: their sentence
        raise HTTPException(400, str(exc)) from exc
    if isinstance(exc, pipeline.ArtifactStoreUnavailable):
        raise HTTPException(503, str(exc)) from exc
    logger.exception("creative: unexpected failure")
    # Every error with a sentence of its own was answered above; what is left
    # is ours, and only its generic sentence goes out.
    detail = pipeline.failure_reason(exc) if generating else _SERVER_FAULT
    raise HTTPException(_server_status(exc), detail) from exc


def _server_status(exc: BaseException) -> int:
    """503 for a store that is down; 500 for everything that is OUR bug — a
    build called without an owner (``document_builder.OwnerRequired``) or any
    other crash. Either way the client gets the generic sentence, never the
    cause (that goes to the log)."""
    if isinstance(exc, pipeline.ArtifactStoreUnavailable):
        return 503
    return 500


def _refuse_bad_fact_edits(run: dict, pages: list[dict],
                           act: Optional[Activity]) -> Optional[JSONResponse]:
    """A slot that shows a supplied fact (contact, testimonial, call to
    action, event detail, price line) writes the FACT — so an edit to one is
    held to that fact's own rule (:func:`_check_fact_value`, the same one
    create / intent / answers apply) before anything is saved. Clearing a
    fact is allowed. 422 ``invalid_fact`` naming each slot, else ``None``."""
    plan = run.get("plan")
    if not isinstance(plan, dict) or not pipeline.plan_is_ready(plan):
        return None                       # no plan to edit: the pipeline refuses it
    errors = []
    for edit in plan_slots.fact_edits(run["creative_type"], plan, run.get("facts"), pages):
        if not edit["value"]:
            continue
        try:
            _check_fact_value(edit["fact"], edit["value"])
        except ValueError as exc:
            errors.append({"page_index": edit["page_index"], "slot_key": edit["slot_key"],
                           "message": f"{edit['slot_key']}: {exc}"})
    if not errors:
        return None
    return _refusal(act, 422, "invalid_fact", "; ".join(e["message"] for e in errors[:3]) + ".",
                    errors=errors)


def _engine_ready(creative_type: str) -> None:
    """503 before anything starts when this host cannot make the file type."""
    engines = _engines()
    if engines.get(creative_type) is False:
        fmt = rl.output_format_for(creative_type).upper()
        raise HTTPException(503, f"This server cannot make {fmt} files right now — its "
                                 f"{fmt} engine is not installed. Nothing was generated.")


def _engines() -> dict:
    engines = dict(db.engine_status())
    # A flyer is made by the same PDF engine as the brochure.
    engines.setdefault("flyer", engines.get("brochure", False))
    return engines


def _brand_kit(brand_id: Optional[str]) -> dict:
    """The brand kit's ``brand_metadata`` for ``brand_id`` (the doc keyed by
    the pack id, else the doc the pack points at — the same read the brand
    picker makes). Best-effort: a missing kit or an unreadable store gives
    ``{}`` — the planner then asks for what it needs; nothing is invented."""
    try:
        pack = registry.get_pack(brand_id)
    except registry.UnknownBrand:
        return {}
    try:
        doc = firestore_repo.get_brand(pack.id)
        fid = getattr(pack, "firestore_brand_id", None)
        if doc is None and fid and fid != pack.id:
            doc = firestore_repo.get_brand(fid)
    except Exception:  # noqa: BLE001 - optional data; the reason goes to the log
        logger.warning("creative: brand kit unreadable for %s", brand_id, exc_info=True)
        return {}
    meta = (doc or {}).get("brand_metadata")
    return meta if isinstance(meta, dict) else {}


def _kit_website(kit: dict) -> str:
    """The kit's website (``enrichment.website``), stamped into the contact."""
    website = (kit.get("enrichment") or {}).get("website")
    return website.strip()[:_cap("gd_fact_link_max_chars")] if isinstance(website, str) else ""


# --------------------------------------------------------------------------- #
# Request bodies — every string the user supplies is validated and capped here:
# these go into PDFs (some as link targets) and next to model prompts.
# --------------------------------------------------------------------------- #

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_BAD_SCHEMES = ("javascript:", "data:", "vbscript:", "file:")


def _line(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return re.sub(r"\s+", " ", _CONTROL.sub("", value.replace("\n", " "))).strip()


def _block(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return _CONTROL.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()


def _web_address(value: Optional[str]) -> Optional[str]:
    value = _line(value)
    if not value:
        return value
    low = value.lower()
    if low.startswith(_BAD_SCHEMES) or ("://" in low and not low.startswith(("http://", "https://"))):
        raise ValueError("a web address must start with http://, https:// or a domain name")
    return value


def _email_address(value: Optional[str]) -> Optional[str]:
    value = _line(value)
    if value and not _EMAIL.match(value):
        raise ValueError("the contact email is not an email address")
    return value


def _cap(setting: str) -> int:
    """A length cap (characters / items) — defined once in
    ``app.config.Settings`` (``gd_*_max_*``, env-only, parsed and checked at
    startup), read here at request time, never written as literals here."""
    return int(getattr(settings, setting))


def _capped(setting: str, clean=_line):
    """An optional user string: refused (422) beyond the ``setting`` cap, then
    cleaned with ``clean``."""
    def check(value: Optional[str]) -> Optional[str]:
        if value is not None and len(value) > _cap(setting):
            raise ValueError(f"must be at most {_cap(setting)} characters")
        return clean(value)
    return Annotated[Optional[str], AfterValidator(check)]


def _paper_size(value: Optional[str]) -> Optional[str]:
    """A paper size some document kind is offered at, or None. Whether THIS
    kind is offered it is checked by :func:`_check_document_inputs`."""
    if value is None:
        return None
    size = value.strip().lower()
    offered = {s for k in ctypes.DOCUMENT_TYPES for s in document_rules.paper_rules(k)["offered"]}
    if size not in offered:
        raise ValueError(f"the paper size must be one of {', '.join(sorted(offered))}")
    return size


PaperSize = Annotated[Optional[str], AfterValidator(_paper_size)]


def _check_document_inputs(creative_type: str, *, paper_size: Optional[str],
                           page_count: Optional[int]) -> None:
    """Per kind, from ``document_rules``: the paper size must be one this kind
    is offered at (422); a kind with a fixed page count (a flyer) takes no page
    count (400), any other kind only one within its range (422)."""
    if creative_type not in ctypes.DOCUMENT_TYPES:
        return
    if paper_size is not None:
        offered = document_rules.paper_rules(creative_type)["offered"]
        if paper_size not in offered:
            raise HTTPException(422, f"A {creative_type} is offered on {', '.join(offered)} only.")
    if page_count is None:
        return
    lo, hi = document_rules.page_count_range(creative_type)
    if lo == hi:
        raise HTTPException(400, f"A {creative_type} is always {lo} page{'s' if lo != 1 else ''} "
                                 "— leave the page count out.")
    if not lo <= page_count <= hi:
        raise HTTPException(422, f"A {creative_type} has {lo} to {hi} pages, cover included.")
#: THE per-fact rules — ``facts path → (cap setting, clean/check)`` — read by
#: ``FactsIn`` (create / intent / save), by facts-path answers and by slot
#: edits to fact-backed slots (:func:`_check_fact_value`). A path not listed is
#: a one-line fact (``gd_fact_line_max_chars``, cleaned to one line).
_FACT_RULES: dict[str, tuple[str, Any]] = {
    "contact.email": ("gd_fact_line_max_chars", _email_address),
    "contact.website": ("gd_fact_link_max_chars", _web_address),
    "cta.url": ("gd_fact_link_max_chars", _web_address),
    "testimonial.quote": ("gd_fact_quote_max_chars", _block),
}
_LINE_RULE = ("gd_fact_line_max_chars", _line)


def _fact_rule(path: str) -> tuple[str, Any]:
    return _FACT_RULES.get(path, _LINE_RULE)


def _fact_field(path: str):
    """A ``FactsIn`` field type for ``path``, from :data:`_FACT_RULES`."""
    return _capped(*_fact_rule(path))


def _check_fact_value(path: str, text: str) -> str:
    """Hold one value for the fact at ``path`` to that fact's cap and check —
    the same rule ``FactsIn`` applies. ValueError (a sentence) when it fails."""
    setting, check = _fact_rule(path)
    if len(text) > _cap(setting):
        raise ValueError(f"must be at most {_cap(setting)} characters")
    return check(text)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ContactIn(_Strict):
    name: _fact_field("contact.name") = None
    phone: _fact_field("contact.phone") = None
    email: _fact_field("contact.email") = None
    website: _fact_field("contact.website") = None
    address: _fact_field("contact.address") = None


class TestimonialIn(_Strict):
    quote: _fact_field("testimonial.quote") = None
    author: _fact_field("testimonial.author") = None
    role: _fact_field("testimonial.role") = None


class EventIn(_Strict):
    date: _fact_field("event.date") = None
    time: _fact_field("event.time") = None
    venue: _fact_field("event.venue") = None
    speaker: _fact_field("event.speaker") = None


class CtaIn(_Strict):
    label: _fact_field("cta.label") = None
    url: _fact_field("cta.url") = None


class FactsIn(_Strict):
    """``types.Facts`` at the boundary. ``final_copy`` is the user's own copy,
    already split into parts on blank lines; ``copy_mode`` only with it."""

    contact: Optional[ContactIn] = None
    testimonial: Optional[TestimonialIn] = None
    final_copy: Optional[list[str]] = None
    copy_mode: Optional[Literal["assist", "exact_only"]] = None
    event: Optional[EventIn] = None
    price_line: _fact_field("price_line") = None
    cta: Optional[CtaIn] = None

    @field_validator("final_copy")
    @classmethod
    def _copy(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        if len(v) > _cap("gd_copy_max_parts"):
            raise ValueError(f"your copy may have at most {_cap('gd_copy_max_parts')} parts")
        # Measured on what was sent, before any cleaning or pattern work.
        if any(len(p) > _cap("gd_copy_part_max_chars") for p in v):
            raise ValueError("each part of your copy must be at most "
                             f"{_cap('gd_copy_part_max_chars')} characters")
        if sum(len(p) for p in v) > _cap("gd_copy_max_chars"):
            raise ValueError(f"your copy must be at most {_cap('gd_copy_max_chars')} characters in all")
        parts = [_block(p) or "" for p in v]
        return [p for p in parts if p]

    @model_validator(mode="after")
    def _exact_needs_copy(self) -> "FactsIn":
        if self.copy_mode == "exact_only" and not self.final_copy:
            raise ValueError("'use only my words' needs your own copy — paste it, or let the "
                             "agent write around it")
        return self

    def to_facts(self) -> dict:
        return cplanner.clean_facts(self.model_dump(exclude_none=True))

    def omits_website(self) -> bool:
        """``contact.website`` sent as ``""`` — "leave it off". Absent means
        the brand kit's website stands."""
        contact = self.contact
        return bool(contact is not None and "website" in contact.model_fields_set
                    and not (contact.website or "").strip())


#: An answer key: a facts path (``event.date``) or a spec answer key (``audience``).
_ANSWER_KEY = re.compile(r"^[a-z_]+(?:\.[a-z_]+)?$")
_ANSWER_KEY_CHARS = 64
def _validate_answers(value: Optional[dict]) -> Optional[dict]:
    """THE validator for a user's answers — ``/intent``'s ``answers`` and
    ``/answers`` both go through it. At most ``gd_answers_max`` keys; each key
    a question key; each answer (all its lines together) at most
    ``gd_answer_max_chars``, measured BEFORE any cleaning or pattern work;
    a facts-path answer also within that fact's own cap and shape."""
    if value is None:
        return None
    if len(value) > _cap("gd_answers_max"):
        raise ValueError(f"at most {_cap('gd_answers_max')} answers in one reply")
    out: dict[str, str | list[str]] = {}
    for key, raw in value.items():
        if len(key) > _ANSWER_KEY_CHARS or not _ANSWER_KEY.match(key):
            raise ValueError(f"{key[:40]!r} is not a question key")
        items = raw if isinstance(raw, list) else [raw]
        if sum(len(x) for x in items) + len(items) > _cap("gd_answer_max_chars"):
            raise ValueError(f"each answer must be at most {_cap('gd_answer_max_chars')} characters")
        cleaned = [_block(x) or "" for x in items]
        if key in cplanner._FACT_PATHS:          # the planner's own list of facts paths
            try:
                _check_fact_value(key, " ".join(cleaned))
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc
        out[key] = cleaned if isinstance(raw, list) else cleaned[0]
    return out


Answers = Annotated[dict[str, str | list[str]], AfterValidator(_validate_answers)]


def _brief(value: Optional[str]) -> Optional[str]:
    """A brief is capped (``gd_brief_max_chars``): it goes into every planner
    prompt in full."""
    if value is not None and len(value) > _cap("gd_brief_max_chars"):
        raise ValueError(f"the brief must be at most {_cap('gd_brief_max_chars')} characters")
    return value


Brief = Annotated[str, AfterValidator(_brief)]

#: A brochure's printed pages, cover included (the planner's content pages + 1).
_PAGES_MIN = min(document_rules.page_count_range(k)[0] for k in ctypes.DOCUMENT_TYPES)
_PAGES_MAX = max(document_rules.page_count_range(k)[1] for k in ctypes.DOCUMENT_TYPES)
#: The most pages any document kind can have (the renderer's capability).
MAX_PAGES = max(document_rules.capability(k)["max_pages"] for k in ctypes.DOCUMENT_TYPES)

#: A slot key is a path within one page: ``title``, ``cards.0.bullets.1``.
_SLOT_KEY = r"^[a-z_]+(?:\.[a-z0-9_]+){0,4}$"


def _slot_value(value: str) -> str:
    if len(value) > _cap("gd_slot_max_chars"):
        raise ValueError(f"a text slot must be at most {_cap('gd_slot_max_chars')} characters")
    return value


class SlotEditIn(_Strict):
    key: str = Field(max_length=80, pattern=_SLOT_KEY)
    value: Annotated[str, AfterValidator(_slot_value)] = ""


class PageEditIn(_Strict):
    index: int = Field(ge=0, le=MAX_PAGES)
    slots: list[SlotEditIn] = Field(default_factory=list, max_length=MAX_SLOTS_PER_PAGE)


# --------------------------------------------------------------------------- #
# Metadata
# --------------------------------------------------------------------------- #

@router.get("/creative/types")
def list_types(_user: dict = Depends(get_current_user)) -> dict:
    """The types the Creative Agent owns, the 4-step model, the mandatory
    autonomous warning, which output engines this host can run, and the paper
    sizes a brochure / flyer is made at."""
    return {
        "types": [t for t in ctypes.creative_agent_types() if _offered(t["key"])],
        "steps": ctypes.STEPS,
        "autonomous_warning": ctypes.AUTONOMOUS_WARNING,
        "engines": _engines(),
        # The brochure's offer (each brochure / flyer row carries its own).
        "paper_sizes": document_rules.paper_rules("brochure")["offered"],
        "default_paper_size": document_rules.paper_rules("brochure")["default"],
    }


# --------------------------------------------------------------------------- #
# Run lifecycle
# --------------------------------------------------------------------------- #

class CreateBody(BaseModel):
    creative_type: str
    brand_id: Optional[str] = None
    brief: Brief = ""
    autonomous: bool = False
    # Carousel only: "text" (per-slide copy on the images) or "images_only" (the
    # on-brand images with just the brand logo, no copy).
    text_mode: str = "text"
    # Brochure / flyer only.
    facts: Optional[FactsIn] = None
    paper_size: PaperSize = None
    #: Brochure: printed pages, cover included. Absent / null = the agent decides.
    page_count: Optional[int] = Field(None, ge=_PAGES_MIN, le=_PAGES_MAX)


@router.post("/creative/runs")
def create(body: CreateBody, user: dict = Depends(get_current_user),
           act: Activity = trail.records("creative_run", "Started a creative run",
                                         unit=JOB)) -> dict:
    if not _offered(body.creative_type):
        raise HTTPException(400, f"Unknown creative type: {body.creative_type}")
    if not rl.routes_to_creative_agent(body.creative_type):
        raise HTTPException(
            400,
            f"'{body.creative_type}' is a standard social post — use the Graphics "
            f"Studio editor, not the Creative Agent.",
        )
    _check_document_inputs(body.creative_type, paper_size=body.paper_size,
                           page_count=body.page_count)
    document = body.creative_type in ctypes.DOCUMENT_TYPES
    kit = _brand_kit(body.brand_id) if document else {}
    try:
        run = cruns.create_run(
            str(user["id"]), body.creative_type,
            brand_id=body.brand_id, brief=body.brief, autonomous=body.autonomous,
            text_mode=body.text_mode,
            facts=body.facts.to_facts() if document and body.facts else None,
            paper_size=body.paper_size if document else None,
            page_count=body.page_count if document else None,
            brand_website=_kit_website(kit) if document else None,
        )
    except registry.UnknownBrand as exc:
        raise HTTPException(404, "brand_not_found") from exc
    if document:
        # What the brand kit already knows (its services, audience, tagline…),
        # kept as planner material — the agent asks only for what is missing.
        run["brand_kit_facts"] = cplanner.brand_facts_from_pack(kit)
        if body.facts is not None and body.facts.omits_website():
            pipeline.note_website_choice(run, omit=True)
        cruns.save_run(run)
    act.note(f"{body.creative_type} — “{body.brief[:160]}”" if body.brief else body.creative_type,
             brand_id=run.get("brand_id"), run_id=run.get("id"))
    return _to_client(run)


@router.get("/creative/runs/{run_id}")
def get(run_id: str, user: dict = Depends(get_current_user)) -> dict:
    return _to_client(_owned(run_id, user))


class IntentBody(BaseModel):
    brief: Optional[Brief] = None
    #: Intake answers — the same type, caps and checks as ``/answers``.
    answers: Optional[Answers] = None
    # Brochure / flyer: each one sent REPLACES what the run holds — ``facts``
    # (even ``{}``) and ``page_count`` (null = the agent decides). Absent = kept.
    facts: Optional[FactsIn] = None
    paper_size: PaperSize = None
    page_count: Optional[int] = Field(None, ge=_PAGES_MIN, le=_PAGES_MAX)


@router.post("/creative/runs/{run_id}/intent")
@silent("gathers the brief inside an open run — the run is the recorded unit")
def intent(run_id: str, body: IntentBody, user: dict = Depends(get_current_user)) -> Any:
    run = _owned(run_id, user)
    if run.get("creative_type") in ctypes.DOCUMENT_TYPES:
        if pipeline.generation_running(run):
            return _document_error(pipeline.GenerationInProgress(run.get("progress")))
        _check_document_inputs(run["creative_type"], paper_size=body.paper_size,
                               page_count=body.page_count)
        sent = body.model_fields_set
        cruns.set_document_inputs(
            run,
            facts=(body.facts.to_facts() if body.facts else {}) if "facts" in sent
            else run.get("facts") or {},
            paper_size=body.paper_size if "paper_size" in sent else run.get("paper_size"),
            page_count=body.page_count if "page_count" in sent else run.get("page_count"),
        )
        if "facts" in sent:
            pipeline.note_website_choice(run, omit=bool(body.facts and body.facts.omits_website()))
        # A new brief starts the planner's questions afresh, and its "must
        # appear" lines are re-extracted from the new brief on the next plan.
        # A facts-only change keeps them.
        run["questions"], run["question_round"] = None, 0
        if body.brief is not None and body.brief != run.get("brief"):
            run["required_copy"] = []
    return _to_client(pipeline.gather_intent(run, brief=body.brief, answers=body.answers))


@router.post("/creative/runs/{run_id}/acknowledge")
@silent("records the autonomy warning inside an open run — no spend, no output")
def acknowledge(run_id: str, user: dict = Depends(get_current_user)) -> dict:
    run = _owned(run_id, user)
    return _to_client(pipeline.acknowledge(run))


class PlanBody(BaseModel):
    count: Optional[int] = None
    use_llm: bool = True
    #: Flyer only: the kind the user chose (one of ``types.FLYER_VARIANTS``) —
    #: the plan's variant, not the model's guess.
    flyer_kind: Optional[str] = None
    #: "Make it with what I gave": plan without asking, leaving gaps out.
    proceed_with_gaps: bool = False

    @field_validator("flyer_kind")
    @classmethod
    def _kind(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ctypes.FLYER_VARIANTS:
            raise ValueError(f"flyer_kind must be one of {', '.join(ctypes.FLYER_VARIANTS)}")
        return v


@router.post("/creative/runs/{run_id}/plan")
@silent("in-run planning the user re-runs freely while iterating; the run row "
        "and the generate that follows are the recorded units")
def plan(run_id: str, body: PlanBody = Body(default=PlanBody()),
         user: dict = Depends(get_current_user)) -> Any:
    run = _owned(run_id, user)
    try:
        return _to_client(pipeline.make_plan(
            run, count=body.count, use_llm=body.use_llm,
            flyer_kind=body.flyer_kind if run.get("creative_type") == "flyer" else None,
            proceed_with_gaps=body.proceed_with_gaps))
    except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
        return _document_error(exc)


class AnswersBody(BaseModel):
    """The user's answers to the planner's questions: ``{key: text}`` (a list
    for a list question), keyed by each question's ``key``."""

    answers: Answers = Field(default_factory=dict)
    #: "Make it with what I gave": plan now, leaving what is still missing out.
    proceed_with_gaps: bool = False


@router.post("/creative/runs/{run_id}/answers")
def answers(run_id: str, body: AnswersBody, user: dict = Depends(get_current_user),
            act: Activity = trail.records("creative_answers",
                                          "Answered the planner's questions",
                                          unit=CHANGE)) -> Any:
    """Answer the planner's questions (``run.questions``), then plan again.
    Returns the whole run: a plan, or the next questions."""
    run = _owned(run_id, user)
    try:
        result = pipeline.answer_questions(run, body.answers,
                                           proceed_with_gaps=body.proceed_with_gaps)
    except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
        return _document_error(exc, act)
    outcome = "a plan" if result.get("plan") else "more questions"
    act.note(f"Answered {len(body.answers)} planner question(s) — got {outcome}",
             brand_id=result.get("brand_id"), run_id=result.get("id"))
    return _to_client(result)


class PlanTextBody(BaseModel):
    # Carousel: per-slide copy edits [{ "index": 1, "headline": "...", "body": "..." }]
    frames: list[dict] = Field(default_factory=list, max_length=ctypes.PLAN_HINTS["carousel"]["max"])
    # Brochure / flyer: changed slots only, the full facts every time, the paper size.
    pages: Optional[list[PageEditIn]] = Field(None, max_length=MAX_PAGES)
    facts: Optional[FactsIn] = None
    paper_size: PaperSize = None


@router.post("/creative/runs/{run_id}/plan/text")
def plan_text(run_id: str, body: PlanTextBody, user: dict = Depends(get_current_user),
              act: Activity = trail.records("creative_copy_saved", "Saved creative copy edits",
                                            unit=CHANGE)) -> Any:
    """Save the user's exact copy before generation: per-slide headline/sub-text
    for a carousel; for a brochure / flyer the changed slots, the full facts and
    the paper size (text that cannot fit is refused, nothing saved)."""
    run = _owned(run_id, user)
    if run.get("creative_type") in ctypes.DOCUMENT_TYPES:
        _check_document_inputs(run["creative_type"], paper_size=body.paper_size, page_count=None)
        pages = [p.model_dump() for p in body.pages or []]
        refused = _refuse_bad_fact_edits(run, pages, act)
        if refused is not None:
            return refused
        try:
            result = pipeline.save_document_plan(
                run, pages=pages,
                facts=body.facts.to_facts() if body.facts is not None else None,
                paper_size=body.paper_size,
                omit_website=body.facts.omits_website() if body.facts is not None else None)
        except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
            return _document_error(exc, act)
        edited = sum(len(p.slots) for p in body.pages or [])
        act.note(f"Saved {edited} copy edit(s) on a {run['creative_type']}",
                 brand_id=result.get("brand_id"), run_id=result.get("id"))
        return _to_client(result)
    try:
        result = pipeline.update_plan_text(run, body.frames)
    except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
        return _document_error(exc, act)
    act.note(f"Saved slide copy on a {run.get('creative_type')}",
             brand_id=result.get("brand_id"), run_id=result.get("id"))
    return _to_client(result)


@router.post("/creative/runs/{run_id}/plan/approve")
@silent("a gate inside an open run, not a unit of work on its own")
def approve(run_id: str, user: dict = Depends(get_current_user)) -> dict:
    run = _owned(run_id, user)
    try:
        return _to_client(pipeline.approve_plan(run))
    except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
        return _document_error(exc)


class GenerateBody(BaseModel):
    #: Names the press that asked, echoed as ``progress.press_id``.
    press_id: Optional[str] = Field(None, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")


def _generation_note(result: dict) -> tuple[str, dict]:
    spend = (result.get("progress") or {}).get("spend") or {}
    pages = len(result.get("page_rows") or [])
    return (f"Made a {result.get('creative_type', '')} — {pages} page(s)",
            {"calls": spend.get("image_calls") or 0, "cost_usd": None})


@router.post("/creative/runs/{run_id}/generate")
def generate(run_id: str, body: GenerateBody = Body(default=GenerateBody()),
             user: dict = Depends(get_current_user),
             act: Activity = trail.records("creative_generate",
                                           "Rendered a creative")) -> Any:
    run = _owned(run_id, user)
    ctype = run.get("creative_type", "")
    _engine_ready(ctype)
    if ctype in ctypes.DOCUMENT_TYPES:
        try:
            result = pipeline.generate_document(run, press_id=body.press_id)
        except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
            return _document_error(exc, act, generating=True)
        summary, usage = _generation_note(result)
        act.note(summary, brand_id=result.get("brand_id"), run_id=result.get("id"), usage=usage)
        return _to_client(result)
    try:
        result = pipeline.produce(run)
    except Exception as exc:  # noqa: BLE001 - a store fault or a builder crash: never its text
        return _document_error(exc, act, generating=True)
    act.note(f"Rendered {result.get('creative_type', '')} — "
             f"{len(result.get('artifacts', []))} artifacts",
             brand_id=result.get("brand_id"), run_id=result.get("id"))
    return _to_client(result)


class PageRenderBody(BaseModel):
    slots: list[SlotEditIn] = Field(default_factory=list, max_length=MAX_SLOTS_PER_PAGE)


@router.post("/creative/runs/{run_id}/pages/{index}/render")
def render_page(run_id: str, body: PageRenderBody,
                index: int = Path(ge=0, le=MAX_PAGES),
                user: dict = Depends(get_current_user),
                act: Activity = trail.records("creative_page_render", "Set a page again",
                                              unit=CHANGE)) -> Any:
    """Apply one page's edits and rebuild the brochure / flyer with the photos
    it was made with — no image is generated. ``index`` is the plan index
    (0 = the cover / the flyer)."""
    run = _owned(run_id, user)
    _engine_ready(run.get("creative_type", ""))
    slots = [s.model_dump() for s in body.slots]
    refused = _refuse_bad_fact_edits(run, [{"index": index, "slots": slots}], act)
    if refused is not None:
        return refused
    try:
        result = pipeline.render_document_page(run, index, slots)
    except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
        return _document_error(exc, act, generating=True)
    act.note(f"Set page {index} of a {result.get('creative_type', '')} again (no new image)",
             brand_id=result.get("brand_id"), run_id=result.get("id"))
    return _to_client(result)


class AutoBody(BaseModel):
    count: Optional[int] = None
    use_llm: bool = True


@router.post("/creative/runs/{run_id}/autonomous")
def autonomous(run_id: str, body: AutoBody = Body(default=AutoBody()),
               user: dict = Depends(get_current_user),
               act: Activity = trail.records("creative_autonomous",
                                             "Autonomous creative run")) -> Any:
    run = _owned(run_id, user)
    _engine_ready(run.get("creative_type", ""))
    try:
        result = pipeline.run_autonomous(run, count=body.count, use_llm=body.use_llm)
    except pipeline.AutonomyError as exc:
        # Acknowledgement required first — 428 Precondition Required.
        raise HTTPException(428, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - each kind answered in _document_error
        return _document_error(exc, act, generating=True)
    act.note(f"Autonomous {result.get('creative_type', '')} run — "
             f"{len(result.get('artifacts', []))} artifacts",
             brand_id=result.get("brand_id"), run_id=result.get("id"))
    return _to_client(result)


@router.post("/creative/runs/{run_id}/override")
@silent("hands control of an open run back to the user — nothing produced")
def override(run_id: str, user: dict = Depends(get_current_user)) -> dict:
    run = _owned(run_id, user)
    return _to_client(pipeline.take_manual_control(run))


@router.get("/creative/runs/{run_id}/decisions")
def decisions(run_id: str, user: dict = Depends(get_current_user)) -> dict:
    run = _owned(run_id, user)
    return {"decisions": _scrub(run.get("decision_log", []))}


@router.get("/creative/runs/{run_id}/artifact/{name}")
def artifact(run_id: str, name: str, user: dict = Depends(get_current_user)) -> Response:
    """One produced file (``run.artifacts``) or page preview (``run.pages[].
    preview_url``) by name. Previews are served inline (an image on the page);
    finished files as downloads."""
    run = _owned(run_id, user)
    meta = next((a for a in run.get("artifacts", []) if a["name"] == name), None)
    preview = False
    if meta is None:
        meta = next((p for p in run.get("previews") or [] if p.get("name") == name), None)
        preview = meta is not None
    if not meta:
        raise HTTPException(404, "Unknown artifact")
    try:
        data = cruns.read_artifact(run_id, meta["ref"])
    except (FileNotFoundError, NotFound, ValueError) as exc:
        logger.warning("creative artifact missing: run=%s name=%s", run_id, name)
        raise HTTPException(404, "Artifact unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - storage fault: say so, keep the detail in logs
        # In cloud mode this is a GCS read; its error text (bucket, object
        # path) belongs in the log, not in the response.
        logger.exception("creative artifact read failed: run=%s name=%s", run_id, name)
        raise HTTPException(503, "artifact_storage_unavailable") from exc
    # Stream rather than buffer: Cloud Run caps a buffered response at 32 MiB,
    # which a large brochure/carousel can exceed — the download then fails
    # client-side with "Failed to fetch". A StreamingResponse with NO
    # Content-Length uses chunked transfer encoding, which Cloud Run does not cap.
    disposition = "inline" if preview else "attachment"
    return StreamingResponse(
        io.BytesIO(data),
        media_type=meta.get("mime", "application/octet-stream"),
        headers={"Content-Disposition": f'{disposition}; filename="{name}"'},
    )
