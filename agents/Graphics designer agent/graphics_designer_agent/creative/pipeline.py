"""Creative-Agent orchestration — manual step-by-step *or* fully autonomous.

The four steps (``types.STEPS``):
  1. intent    — gather the goal/audience/message.
  2. strategy  — retrieve brand precedent and set the angle.
  3. layout    — produce the *reviewable* plan (frames/slides/sections).
  4. output    — render the finished PDF / PPTX / image set.

Manual mode pauses for the user between steps (the plan is reviewable before
generation). Autonomous mode runs all four end-to-end — but only after the user
has acknowledged the mandatory warning — logging every decision. A one-click
``take_manual_control`` flips any run back to human control at the current step.

Agent behaviour rules (spec): always retrieve existing brand precedent before
generating; never generate a plan from scratch when precedent exists; log every
decision; keep human override one click away.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from . import plan_slots
from . import runs as cruns
from .brochure_layout import BrochureFitError, BrochurePlanError
from .planner import PlanError
from .types import DOCUMENT_TYPES
from .. import reference_library as rl
from .. import registry


def _reference_base_dir() -> Path:
    override = os.environ.get("GD_REFERENCE_DIR")
    if override:
        return Path(override)
    # creative/pipeline.py → … → repo root (Data/_reference_mock lives there).
    repo_root = Path(__file__).resolve().parents[5]
    return repo_root / "Data" / "_reference_mock"


def _pack(run: dict):
    return registry.get_pack(run.get("brand_id"))


def brand_website(run: dict) -> str:
    """The brand kit's website as the run may use it: ``""`` once the user
    explicitly left the website off (``run["website_omitted"]``) — only an
    ABSENT website falls back to the kit's."""
    return "" if run.get("website_omitted") else str(run.get("brand_website") or "")


def note_website_choice(run: dict, *, omit: Optional[bool] = None,
                        slots: Optional[list[dict]] = None) -> None:
    """Record whether the user left the website off: ``omit`` from the facts
    the client sent (``True`` = ``contact.website`` sent as ``""``; ``False``
    = sent with a value, or absent — then the kit's website stands; ``None``
    = no facts sent, no change). A ``contact.website`` slot edit decides the
    same way and wins."""
    for slot in slots or []:
        if isinstance(slot, dict) and slot.get("key") == "contact.website":
            omit = not str(slot.get("value") or "").strip()
    if omit is not None:
        run["website_omitted"] = bool(omit)


def _brand_facts(run: dict) -> dict[str, list[str]]:
    """What the brand already knows, as planner material: the brand pack's
    stored fields merged with the brand kit's (``run["brand_kit_facts"]``,
    read when the run was created) — both through
    ``planner.brand_facts_from_pack``, whose spec map (``brand_material``)
    names only fields that hold real brand information, never the studio's
    placeholder copy."""
    from . import planner as pl

    facts = pl.brand_facts_from_pack(_pack(run))
    for kind, items in (run.get("brand_kit_facts") or {}).items():
        merged = facts.setdefault(kind, [])
        merged += [x for x in items if isinstance(x, str) and x.strip() and x not in merged]
    return {k: v for k, v in facts.items() if v}


def _document_inputs(run: dict) -> dict:
    """The planner inputs only a brochure / flyer takes: the brand's known
    facts and the lines that must appear (from earlier outcomes)."""
    if run.get("creative_type") not in DOCUMENT_TYPES:
        return {}
    return {"brand_facts": _brand_facts(run) or None,
            "required_copy": list(run.get("required_copy") or []) or None}


def _owner(run: dict) -> dict:
    """Who the image-pipeline runs behind a build belong to: the run's owner
    (``run["user_id"]`` — the caller, once the router's ownership check passed)
    and its brand."""
    return {"user_id": str(run.get("user_id") or ""), "brand_id": run.get("brand_id")}


logger = logging.getLogger("graphics_designer.creative.pipeline")


class AutonomyError(RuntimeError):
    """Raised when autonomous mode is asked to proceed without acknowledgement."""


class ArtifactStoreUnavailable(RuntimeError):
    """A produced file could not be saved to the run store (GCS in cloud mode).

    The message is safe to show the user; the storage detail is in the log.
    A run that silently lost a file must never be reported as finished."""


class Refusal(ValueError):
    """A request refused for a reason the user can act on — nothing was
    started. ``str(exc)`` is a sentence written for the user. The API passes
    only these (:data:`USER_REFUSALS`) through to the client; any other error
    is answered with the generic sentence."""


class GenerationInProgress(RuntimeError):
    """Another generation (or page render) holds this run and its heartbeat is
    fresh. Nothing was started; ``progress`` is that generation's (HTTP 409)."""

    MESSAGE = ("This piece is already being made. Wait for it to finish — nothing new "
               "was started and nothing extra was spent.")

    def __init__(self, progress: Optional[dict]) -> None:
        super().__init__(self.MESSAGE)
        self.progress = dict(progress or {})


class TextCannotFit(ValueError):
    """Some copy cannot fit its page even at the smallest readable size.
    Nothing was saved and no image was requested (HTTP 422). ``errors`` rows:
    ``{page_index, slot_key, chars_over, message}`` (plan index, slot path)."""

    MESSAGE = ("Some text is too long to fit on its page, even at the smallest readable "
               "size. Shorten the marked text and try again — nothing was changed.")

    def __init__(self, errors: list[dict]) -> None:
        super().__init__(self.MESSAGE)
        self.errors = errors


class NotEnoughMaterial(Exception):
    """The planner could not make even a minimal piece from what the user gave
    (``status: "not_enough_material"``). Not a failure of ours: the run holds
    the result in ``run["questions"]`` (its ``reason`` and the one question that
    would unblock it). ``str(exc)`` is the planner's sentence for the user."""

    def __init__(self, result: dict) -> None:
        self.result = dict(result or {})
        super().__init__(str(self.result.get("reason") or
                             "There is not enough to make this piece yet — answer the question "
                             "below and plan again."))


class PhotosMissing(RuntimeError):
    """A page re-render needs the photos the last generation used, and the run
    does not have them (made before they were kept, or a photo was never
    generated). Never answered by generating new ones (HTTP 409)."""

    MESSAGE = ("This page cannot be set again without generating a new image: an image from "
               "the last time this piece was made was not kept, or was never made. Make the "
               "whole piece again to edit single pages — that generates new images.")

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


#: What a run says when generation died for a reason that is not ours to word
#: for the user (a builder crash, a provider error, a store fault). The cause
#: goes to the log; upstream error text never goes into the run.
_GENERIC_FAILURE = ("Generation stopped partway because of an internal error, so this "
                    "run will not finish — please try again.")

#: The errors whose own sentence the client may see (HTTP 400): the pipeline's
#: refusals, the planner's (``PlanError``), the layout's (``BrochurePlanError``,
#: incl. fit errors) and the slot editor's. Any other ValueError is OUR bug.
USER_REFUSALS = (Refusal, PlanError, BrochurePlanError, plan_slots.SlotEditError)

# These carry a sentence written for the user; anything else is worded here.
_HONEST = (ArtifactStoreUnavailable, AutonomyError, TextCannotFit, PhotosMissing,
           GenerationInProgress, NotEnoughMaterial) + USER_REFUSALS


def failure_reason(exc: BaseException) -> str:
    """The one sentence a client may see about ``exc``: its own message when it
    was written for the user, else the generic sentence (the cause is logged)."""
    return str(exc) if isinstance(exc, _HONEST) else _GENERIC_FAILURE


def _record_failure(run: dict, exc: BaseException) -> None:
    """Mark a run that stopped mid-generation as ``progress.state: "failed"``
    with a safe one-sentence ``progress.reason``, a heartbeat ``updated_at``,
    the press it belonged to, what had been spent (``progress.spend`` when the
    build reported it) and a decision-log entry.

    Without it any exception other than a store fault left the run on
    "generating" for good, and a client watching the run past the relay's
    300 s cut waited out its whole cap for an honest answer. A failure to
    persist this is logged and swallowed: the caller re-raises ``exc``, which
    must never be masked by the bookkeeping."""
    reason = failure_reason(exc)
    step = run_step_key(run)
    logger.error("creative run %s failed during %s: %s", run.get("id"), step,
                 type(exc).__name__, exc_info=exc)
    prev = run.get("progress") or {}
    this_attempt = prev.get("state") == "generating"
    run["progress"] = {
        "done": prev.get("done", 0) if this_attempt else 0,
        "total": prev.get("total", 0) if this_attempt else 0,
        "state": "failed",
        "reason": reason,
        "updated_at": cruns.now_iso(),
    }
    if this_attempt:
        for key in ("press_id", "mode"):
            if prev.get(key):
                run["progress"][key] = prev[key]
    spend = getattr(exc, "creative_spend", None)
    if isinstance(spend, dict):
        run["progress"]["spend"] = spend
    run.pop("pending_pages", None)
    try:
        cruns.log_decision(run, step, "Generation failed", reason)
        cruns.save_run(run)
    except Exception:  # noqa: BLE001 - the original error is the report
        logger.exception("creative run %s: could not record the failure", run.get("id"))


# --------------------------------------------------------------------------- #
# Step 2 — retrieve brand precedent (the grounding the agent must use)
# --------------------------------------------------------------------------- #

def retrieve_grounding(run: dict, *, k: int = 3) -> dict:
    """Pull on-brand precedent for this job and stash it on the run.

    Always runs before planning so the agent is grounded in real, prior work
    rather than generating from scratch (spec: "Always reference existing brand
    PDFs before generating anything new").
    """
    records = rl.load_index(_reference_base_dir())
    hits = rl.retrieve(
        records, creative_type=run["creative_type"], brief=run.get("brief", ""),
        brand_id=run.get("brand_id"), k=k,
    )
    run["references"] = [{k2: v for k2, v in r.items() if k2 != "abs_path"} for r in hits]
    run["grounding"] = rl.summarize_for_prompt(hits)
    if hits:
        names = ", ".join(h.get("file_name", "?") for h in hits)
        cruns.log_decision(run, "strategy", f"Referenced {len(hits)} prior creative(s)",
                           f"Grounded the plan on existing brand precedent: {names}.")
    else:
        cruns.log_decision(run, "strategy", "No prior references found",
                           "No indexed precedent for this brand+type; used brand defaults. "
                           "Ingest real brand PDFs to strengthen future grounding.")
    return run


# --------------------------------------------------------------------------- #
# Step 1 — intent
# --------------------------------------------------------------------------- #

def gather_intent(run: dict, *, brief: Optional[str] = None,
                  answers: Optional[dict] = None, source: str = "user") -> dict:
    if brief is not None:
        run["brief"] = brief
    if answers:
        run.setdefault("intent", {}).update(answers)
    cruns.log_decision(run, "intent", "Captured intent",
                       f"Brief: {run.get('brief') or '(none)'}.", source=source)
    cruns.advance_to(run, "strategy")
    cruns.save_run(run)
    return run


# --------------------------------------------------------------------------- #
# Step 3 — plan (reviewable)
# --------------------------------------------------------------------------- #

def make_plan(run: dict, *, count: Optional[int] = None, use_llm: bool = True,
              facts: Optional[dict] = None, flyer_kind: Optional[str] = None,
              proceed_with_gaps: bool = False) -> dict:
    """Step 3. A planner failure (``PlanError``) is recorded on the run as
    ``progress.state: "failed"`` with the planner's own user-facing sentence,
    then re-raised — nothing is generated and no image is paid for. A plan that
    then succeeds puts the run back to ``progress.state: "idle"``.

    ``facts`` (``types.Facts``) defaults to ``run["facts"]``; ``count``
    defaults to ``run["count"]`` (a brochure's content pages; ``None`` = the
    agent decides); the intake answers and answers to the planner's questions
    (``run["intent"]``), the brand kit website (``run["brand_website"]``) and
    the question round so far (``run["question_round"]``) are passed to the
    planner as well. ``flyer_kind`` is the flyer kind the user chose (the
    plan's variant); ``proceed_with_gaps`` = "make it with what I gave".

    When the planner asks instead of planning (``status`` ``needs_input`` /
    ``not_enough_material``) its answer is kept as ``run["questions"]`` — never
    as the plan — and the run waits (``state: "AWAITING_ANSWERS"``);
    ``not_enough_material`` then raises :class:`NotEnoughMaterial`."""
    try:
        return _make_plan(run, count=count, use_llm=use_llm, facts=facts,
                          flyer_kind=flyer_kind, proceed_with_gaps=proceed_with_gaps)
    except PlanError as exc:
        _record_failure(run, exc)
        raise


#: Answer keys that fill a supplied testimonial (``facts.testimonial``).
_TESTIMONIAL_PATHS = frozenset({"testimonial.quote", "testimonial.author", "testimonial.role"})

#: The run's state while the planner waits for the user's answers.
AWAITING_ANSWERS = "AWAITING_ANSWERS"
_ASKING = ("needs_input", "not_enough_material")


def _make_plan(run: dict, *, count: Optional[int], use_llm: bool,
               facts: Optional[dict], flyer_kind: Optional[str] = None,
               proceed_with_gaps: bool = False) -> dict:
    from .planner import plan as build_plan

    if generation_running(run):
        raise GenerationInProgress(run.get("progress"))
    if not run.get("grounding"):
        retrieve_grounding(run)
    p = build_plan(
        run["creative_type"], run.get("brief", ""),
        brand_name=run.get("brand_name", _pack(run).name),
        grounding=run.get("grounding", ""),
        count=count if count is not None else run.get("count"), use_llm=use_llm,
        facts=facts if facts is not None else run.get("facts"),
        answers=run.get("intent") or None,
        brand_website=brand_website(run),
        flyer_kind=flyer_kind,
        proceed_with_gaps=proceed_with_gaps,
        question_round=int(run.get("question_round") or 0),
        **_document_inputs(run),
    )
    if run["creative_type"] in DOCUMENT_TYPES and isinstance(p.get("required_copy"), list):
        # Every outcome (plan or questions) says which lines must appear; kept
        # on the run and passed back on every later call, so no re-plan loses one.
        run["required_copy"] = [x for x in p["required_copy"] if isinstance(x, str)]
    # Nothing has been made from THIS plan (or question round): a failure (or,
    # for a brochure / flyer, a finished piece) left by an earlier attempt is
    # not its state. The last PDF stays downloadable in ``artifacts``.
    state = (run.get("progress") or {}).get("state")
    if state == "failed" or (state == "done" and run["creative_type"] in DOCUMENT_TYPES):
        run["progress"] = {"done": 0, "total": 0, "state": "idle", "updated_at": cruns.now_iso()}
    if run["creative_type"] in DOCUMENT_TYPES:
        run["user_words"] = []          # every word on a new plan is the planner's
        run["page_rows"] = []           # previews of the old words are not this plan's pages
    if p.get("status") in _ASKING:
        # The planner asked instead of writing: what it asks is the run's open
        # question round, and the plan made for the earlier brief is gone (it
        # no longer matches what the user said).
        run["questions"] = p
        run["question_round"] = int(p.get("round") or 0)
        run["plan"] = None
        run["plan_approved"] = False
        run["state"] = AWAITING_ANSWERS
        asked = [q.get("question", "") for q in p.get("questions") or [] if isinstance(q, dict)]
        cruns.log_decision(run, "layout",
                           "Not enough to plan" if p["status"] == "not_enough_material"
                           else f"Asked {len(asked)} question(s) before planning",
                           str(p.get("reason") or "") or " · ".join(asked)[:500] or
                           "The agent needs a few answers before it can plan this piece.")
        cruns.save_run(run)
        if p["status"] == "not_enough_material":
            raise NotEnoughMaterial(p)
        return run
    # Carry the run's text mode on the plan so the document builder knows whether to
    # overlay per-slide copy or render images with the logo only.
    p["text_mode"] = run.get("text_mode", "text")
    run["plan"] = p
    run["plan_approved"] = False
    run["questions"] = None
    if p.get("round") is not None:
        run["question_round"] = int(p.get("round") or 0)
    cruns.log_decisions(run, p.get("decisions", []))
    cruns.advance_to(run, "layout")
    cruns.save_run(run)
    return run


def answer_questions(run: dict, answers: dict, *, proceed_with_gaps: bool = False) -> dict:
    """The user's answers to the planner's questions, then plan again.

    Each key is a facts path (``event.date``, ``contact.phone``…) — merged into
    ``run["facts"]`` and placed by code like any fact — or an answer key from
    the document spec, merged into ``run["intent"]`` as grounded material.

    Works on a run waiting for answers AND on a planned run: after "make it
    with what I gave", the plan's ``left_out`` (and open ``needs``) are what
    the user may now supply. A key is accepted when it is one of the spec's
    question keys or one of those the run is asking for (open questions,
    ``left_out``, ``needs``); anything else is refused — it answers nothing.
    A ``final_copy`` answer becomes the user's own copy (``facts.final_copy``,
    split into parts on blank lines); any other answer the facts cannot hold
    joins the intake answers as material. The re-plan carries the round so
    far and ``proceed_with_gaps``."""
    from . import planner as pl

    if run.get("creative_type") not in DOCUMENT_TYPES:
        raise Refusal("Only a brochure or a flyer asks questions before planning.")
    if generation_running(run):
        raise GenerationInProgress(run.get("progress"))
    spec = pl.load_spec()
    asking = [q for q in ((run.get("questions") or {}).get("questions") or [])]
    plan = run.get("plan") if isinstance(run.get("plan"), dict) else {}
    asking += list(plan.get("left_out") or []) + list(plan.get("needs") or [])
    allowed = pl.need_keys(spec) | {str(q.get("key")) for q in asking if isinstance(q, dict)}
    if "testimonial" in allowed:
        allowed |= _TESTIMONIAL_PATHS
    unknown = sorted(set(answers or {}) - allowed)
    if unknown:
        raise Refusal(f"{unknown[0]!r} does not answer any of the agent's questions.")
    patch, texts = pl.split_answers(answers, spec)
    facts = pl.apply_facts_patch(run.get("facts"), patch)
    testimonial = {k.split(".", 1)[1]: v.strip() for k, v in (answers or {}).items()
                   if k in _TESTIMONIAL_PATHS and isinstance(v, str) and v.strip()}
    if testimonial:
        facts["testimonial"] = {**(facts.get("testimonial") or {}), **testimonial}
    fact_paths = pl._FACT_PATHS | _TESTIMONIAL_PATHS
    rest: dict[str, str] = {}
    for key, value in (answers or {}).items():
        text = "\n".join(value) if isinstance(value, list) else str(value or "")
        if not text.strip() or key in texts or key in fact_paths:
            continue
        if key == "final_copy":
            facts["final_copy"] = list(facts.get("final_copy") or []) + [text]
        else:
            rest[key] = text
    run["facts"] = pl.clean_facts(facts)
    run["intent"] = {**(run.get("intent") or {}), **texts, **rest}
    given = sum(1 for v in (answers or {}).values() if str(v).strip())
    if plan_is_ready(run.get("plan")) and set(answers or {}) <= fact_paths:
        # Only facts (contact, event, price, CTA, testimonial) on an existing
        # plan: placed into it by code — no model call, no copy rewritten.
        run["plan"] = pl.apply_facts(run["plan"], run["facts"], brand_website(run))
        run["plan_approved"] = False
        cruns.log_decision(run, "intent", "Added the details you gave",
                           f"User supplied {given} detail(s); placed on the plan as given — "
                           "nothing else was rewritten.", source="user")
        cruns.save_run(run)
        return run
    cruns.log_decision(run, "intent", "Answered the agent's questions",
                       f"User answered {given} question(s)"
                       + (" and asked to go ahead with what is there." if proceed_with_gaps
                          else "."), source="user")
    return make_plan(run, proceed_with_gaps=proceed_with_gaps)


def update_plan_text(run: dict, frames: list[dict], *, source: str = "user") -> dict:
    """Merge user-edited per-slide copy (``[{index, headline, body}]``) into the
    carousel plan before generation, so the finished slides carry the EXACT text the
    user typed. The accent ``highlight`` is re-derived from each edited headline so
    the renderer still colours a sensible key phrase. Only valid for carousels with a
    frame-based plan; a no-op otherwise."""
    from .planner import _highlight

    plan = run.get("plan") or {}
    existing = {f.get("index"): f for f in plan.get("frames", []) or []}
    if not existing:
        raise Refusal("There is no carousel plan to edit yet — plan first.")
    for edit in frames or []:
        fr = existing.get(edit.get("index"))
        if not fr:
            continue
        if "headline" in edit:
            fr["headline"] = (edit.get("headline") or "").strip()
            fr["highlight"] = _highlight(fr["headline"])
        if "body" in edit:
            fr["body"] = (edit.get("body") or "").strip()
    run["plan"] = plan
    cruns.log_decision(run, "layout", "Edited slide copy",
                       "User set the exact headline/sub-text for the carousel slides.",
                       source=source)
    cruns.save_run(run)
    return run


def approve_plan(run: dict, *, source: str = "user") -> dict:
    if not run.get("plan"):
        raise Refusal("There is no plan to approve yet — plan first.")
    run["plan_approved"] = True
    cruns.log_decision(run, "layout", "Plan approved",
                       "Plan reviewed and approved; proceeding to generation.", source=source)
    cruns.advance_to(run, "output")
    cruns.save_run(run)
    return run


# --------------------------------------------------------------------------- #
# Step 4 — produce final artifacts
# --------------------------------------------------------------------------- #

def _expected_artifact_count(ctype: str, plan: dict) -> int:
    """How many primary artifacts the build will yield (the zip is extra) — drives
    the progress bar's denominator."""
    if ctype == "carousel":
        return len(plan.get("frames") or []) or 1
    if ctype == "blog":
        return len(plan.get("inline") or []) + 1  # cover + inline images
    return 1  # brochure / presentation → one file


#: Said when the planner answered with questions (``status`` "needs_input" /
#: "not_enough_material") rather than a plan: nothing can be edited or made yet.
_NOT_READY = ("There is no finished plan yet — the agent needs your answers to its questions "
              "before it can plan this piece. Answer them and plan again.")


def plan_is_ready(plan: Any) -> bool:
    """A plan (not a question round). Plans from before the question round
    carry no ``status`` and are plans."""
    return isinstance(plan, dict) and plan.get("status", "ready") == "ready"


def _require_ready(run: dict, *, require_approval: bool) -> None:
    """Preconditions, checked before anything starts: a refusal here is the
    request's own 400, not a failed generation, so it leaves the run as it was."""
    if not run.get("plan"):
        raise Refusal("Nothing to generate — create and approve a plan first.")
    if not plan_is_ready(run["plan"]):
        raise Refusal(_NOT_READY)
    if require_approval and not run.get("plan_approved"):
        raise Refusal("Plan must be approved before generation (or run autonomously).")


def produce(run: dict, *, require_approval: bool = True, press_id: Optional[str] = None) -> dict:
    """Step 4. Any failure once generation has started is recorded on the run
    (``progress.state: "failed"``, see ``_record_failure``) and re-raised.
    A brochure / flyer goes through :func:`generate_document`."""
    _require_ready(run, require_approval=require_approval)
    if run.get("creative_type") in DOCUMENT_TYPES:
        return _generate_document(run, press_id=press_id, record=True)
    try:
        return _produce(run)
    except Exception as exc:
        _record_failure(run, exc)
        raise


def _produce(run: dict) -> dict:
    if run.get("creative_type") in DOCUMENT_TYPES:
        # The autonomous caller records a failure itself, once.
        return _generate_document(run, press_id=None, record=False)

    from . import document_builder as db

    pack = _pack(run)
    ctype = run["creative_type"]
    plan = run["plan"]

    # Publish progress up front so the UI can poll "done/total" while we generate.
    total = _expected_artifact_count(ctype, plan)
    run["artifacts"] = []
    run["progress"] = {"done": 0, "total": total, "state": "generating"}
    cruns.save_run(run)

    # Persist + count each artifact the moment it finishes. Carousel slides arrive
    # concurrently, so guard the shared run with a lock.
    lock = threading.Lock()

    def _on_artifact(art: tuple[str, bytes, str]) -> None:
        name, data, mime = art
        with lock:
            cruns.append_artifact(run, run["id"], name, data, mime,
                                  provenance=db.artifact_provenance(art))
            run["progress"]["done"] = len(run["artifacts"])
            cruns.save_run(run)

    # The image-pipeline runs behind a carousel are recorded under the run's
    # owner — the caller (the router has checked the run is theirs) — never
    # under a shared placeholder identity.
    artifacts = db.build(ctype, plan, pack, on_artifact=_on_artifact, owner=_owner(run))
    # The streaming save above is best-effort inside the builders (a failing
    # callback is logged, never fatal mid-build), so a file whose save failed
    # would otherwise just be missing from a run marked DONE. Retry each one
    # once here, where a second failure fails the request honestly.
    to_store = [a for a in artifacts
                if a[0] not in {m["name"] for m in run.get("artifacts", [])}]
    # Multi-file outputs (carousel frames, blog images) also get a single zip so the
    # user can download the whole set in one click — appended after the primaries.
    if len(artifacts) > 1:
        to_store.append(db.zip_artifacts(artifacts, f"{pack.name}-{ctype}"))
    for art in to_store:
        name, data, mime = art
        try:
            with lock:
                cruns.append_artifact(run, run["id"], name, data, mime,
                                      provenance=db.artifact_provenance(art))
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            logger.exception("creative run %s: could not store artifact %s", run["id"], name)
            raise ArtifactStoreUnavailable(
                "The creative was generated but its files could not be saved — "
                "file storage is unavailable. Please try again.") from exc

    out_fmt = run.get("output_format", "image")
    cruns.log_decision(run, "output", f"Generated {total} artifact(s)",
                       f"Rendered the {ctype} as {out_fmt} via the structured layout engine, "
                       f"on-brand for {pack.name}.")
    # No fake success: a stand-in the image model did not make is said so in
    # the audit trail too, not only on the artifact. Only an IMAGE is called a
    # stand-in image (a zip or a document is not an image).
    for art in artifacts:
        prov = db.artifact_provenance(art)
        if prov and not prov["ai"] and str(art[2]).startswith("image/"):
            cruns.log_decision(run, "output", f"{art[0]} is a stand-in, not an AI image",
                               prov["fallback_reason"])
    run["state"] = "DONE"
    run["progress"] = {"done": total, "total": total, "state": "done"}
    cruns.save_run(run)
    return run


# --------------------------------------------------------------------------- #
# Brochure / flyer — the document path
#
# One request does the whole job (Cloud Run allows 900 s; nothing runs after
# the response). In order: the fit check (pure — a refusal here costs nothing),
# a transactional claim (one generation per run; a stale heartbeat may be
# reclaimed), the build, then every file stored under a generation-unique name
# and swapped onto the run only when all of them landed — a failed attempt
# leaves the last good PDF, previews and photos exactly as they were.
# --------------------------------------------------------------------------- #

def generation_running(run: dict) -> bool:
    """A generation or page render holds this run right now (fresh heartbeat)."""
    return cruns.generation_in_flight(run.get("progress"))


def _paper(run: dict) -> str:
    return run.get("paper_size") or cruns.default_paper_size(run["creative_type"])


def _slot_key(path: Any) -> str:
    """A renderer slot path (``pages[1].cards[0].bullets[2]``, ``cover.title``)
    as a slot-view key within its page (``cards.0.bullets.2``, ``title``)."""
    p = re.sub(r"^(?:cover|flyer|pages\[\d+\]|sections\[\d+\])\.?", "", str(path or ""))
    return re.sub(r"\[(\d+)\]", r".\1", p)


def _plan_index(plan_slot: Any) -> Optional[int]:
    s = str(plan_slot or "")
    if s in ("cover", "flyer"):
        return 0
    m = re.match(r"^(?:pages|sections)\[(\d+)\]", s)
    return int(m.group(1)) + 1 if m else None


def _fit_row(src: Any, *, page_index: Any = None) -> dict:
    """One ``{page_index, slot_key, chars_over, message}`` row from a fit error
    (exception or report row), whichever names the renderer used."""
    get = (lambda k: src.get(k)) if isinstance(src, dict) else (lambda k: getattr(src, k, None))
    idx = get("page_index")
    if idx is None:
        idx = page_index if page_index is not None else get("plan_index")
    if idx is None:
        idx = _plan_index(get("plan_slot"))
    key = get("slot_key")
    if key is None:
        key = _slot_key(get("slot"))
    over = get("chars_over")
    message = get("message") if isinstance(src, dict) else str(src)
    return {"page_index": int(idx) if isinstance(idx, int) else None, "slot_key": str(key or ""),
            "chars_over": int(over) if isinstance(over, (int, float)) else 0,
            "message": str(message or "")}


def _fit_problems(report: Any) -> tuple[list[dict], list[str]]:
    """``(overflow rows, other problems' sentences)`` from a fit report."""
    if not isinstance(report, dict):
        return [], []
    pages = report.get("pages") or []
    overflow: list[dict] = []
    invalid: list[str] = []
    for err in report.get("errors") or []:
        if not isinstance(err, dict):
            continue
        page = None
        n = err.get("page")
        if isinstance(n, int) and 1 <= n <= len(pages) and isinstance(pages[n - 1], dict):
            page = pages[n - 1]
        status = (page or {}).get("status")
        if (err.get("chars_over") or 0) > 0 or status == "overflow":
            overflow.append(_fit_row(err, page_index=(page or {}).get("plan_index")))
        else:
            invalid.append(str(err.get("message") or ""))
    if not overflow:   # a slot marked overflow with no error row still refuses
        for page in pages:
            if not isinstance(page, dict):
                continue
            for slot in page.get("slots") or []:
                if isinstance(slot, dict) and slot.get("status") == "overflow":
                    overflow.append(_fit_row(slot, page_index=page.get("plan_index")))
    return overflow, [m for m in invalid if m]


def check_document_fit(run: dict, plan: Optional[dict] = None, *,
                       paper_size: Optional[str] = None, complete: bool = True) -> dict:
    """Will this plan's words fit this brand's type on this paper? Pure — no
    image call, no storage. Raises :class:`TextCannotFit` when any text cannot
    fit even at the smallest size. With ``complete`` (generation), a plan the
    renderer cannot make yet — an empty page, no cover title — raises
    ``BrochurePlanError`` with the renderer's own sentence; without it (a save
    of partly filled pages) that is allowed. Returns the fit report."""
    from . import document_builder as db

    plan = plan if plan is not None else run.get("plan") or {}
    try:
        report = db.check_fit(run["creative_type"], plan, _pack(run),
                              page_size=paper_size or _paper(run))
    except BrochureFitError as exc:
        raise TextCannotFit([_fit_row(exc)]) from exc
    except BrochurePlanError:
        if complete:
            raise
        return {}
    overflow, invalid = _fit_problems(report)
    if overflow:
        raise TextCannotFit(overflow)
    if invalid and complete:
        raise BrochurePlanError(invalid[0])
    return report if isinstance(report, dict) else {}


def _pending_rows(report: dict) -> list[dict]:
    rows = []
    for i, page in enumerate(report.get("pages") or []):
        if isinstance(page, dict):
            rows.append({"index": page.get("index", i + 1), "plan_index": page.get("plan_index", 0),
                         "title": str(page.get("title") or "")})
    return rows


def _claim(run: dict, *, press_id: Optional[str], report: dict, mode: str) -> None:
    """Take the run for one generation, transactionally, and refresh ``run``
    in place with what the store holds. :class:`GenerationInProgress` when
    another holds it with a fresh heartbeat."""
    pending = _pending_rows(report)
    now = cruns.now_iso()
    progress = {"state": "generating", "done": 0, "total": len(pending) or 1, "mode": mode,
                "started_at": now, "updated_at": now}
    if press_id:
        progress["press_id"] = press_id
    claimed, doc = cruns.claim_generation(run["id"], user_id=str(run.get("user_id") or ""),
                                          progress=progress)
    if not claimed:
        if doc is None:
            raise Refusal("This run no longer exists.")
        raise GenerationInProgress(doc.get("progress"))
    run.clear()
    run.update(doc)
    run["pending_pages"] = pending
    cruns.save_run(run)


_DOC_PROVENANCE_KEYS = ("ai", "fallback_reason", "copy_source", "photos_ai", "photo_calls",
                        "logo", "logo_reason", "dpi", "page_count", "warnings")


def _doc_provenance(prov: Optional[dict], run: dict) -> dict:
    """What a brochure/flyer artifact carries for the client: provenance (who
    wrote the words, whether every photo is the model's) and the paper size
    and page count the file was made at."""
    prov = prov or {}
    out = {k: prov[k] for k in _DOC_PROVENANCE_KEYS if k in prov}
    out.setdefault("ai", False)
    out.setdefault("fallback_reason", None if out["ai"] else
                   "The builder did not say how this file was made, so it is not credited to a model.")
    out["copy_source"] = prov.get("copy_source") or "unknown"
    out["paper_size"] = prov.get("page_size") or prov.get("paper_size") or _paper(run)
    return out


def _image_bytes(item: Any) -> bytes:
    """A preview as bytes, whether the builder handed bytes or an artifact."""
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
        return bytes(item[1])
    raise TypeError("unexpected preview type from the document builder")


def _photo_file(slot: str, data: bytes) -> tuple[str, str]:
    safe = re.sub(r"[^a-z0-9_-]+", "_", str(slot).lower())[:40] or "photo"
    if data[:3] == b"\xff\xd8\xff":
        return f"photo-{safe}.jpg", "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return f"photo-{safe}.webp", "image/webp"
    return f"photo-{safe}.png", "image/png"


def _stored_photos(run: dict) -> dict[str, bytes]:
    """The photos the last generation used, read back for a page re-render.
    :class:`PhotosMissing` when the run does not hold every photo the piece
    needs — never answered by generating new ones."""
    metas = run.get("photos") or {}
    needed = set(run.get("photo_slots") or [])
    if needed:
        if not needed <= set(metas):
            raise PhotosMissing()
    elif len(metas) < plan_slots.image_count(run["creative_type"], run.get("plan") or {}):
        raise PhotosMissing()
    out: dict[str, bytes] = {}
    for slot, meta in metas.items():
        try:
            out[slot] = cruns.read_artifact(run["id"], meta["ref"])
        except (FileNotFoundError, KeyError) as exc:
            raise PhotosMissing() from exc
        except Exception as exc:  # noqa: BLE001 - "gone" vs "store down" are different answers
            if type(exc).__name__ == "NotFound":
                raise PhotosMissing() from exc
            logger.exception("creative run %s: could not read a stored photo", run.get("id"))
            raise ArtifactStoreUnavailable(
                "The photos for this piece could not be read — file storage is unavailable. "
                "Please try again.") from exc
    return out


def _build_and_swap(run: dict, *, photos: Optional[dict[str, bytes]]) -> dict:
    """Build the document, store every file of this attempt, then swap them
    onto the run. ``photos`` given = reuse them with the record of where they
    came from (``run["photo_sources"]``) — a page re-render, no image call;
    ``None`` = the build generates them. On failure the exception carries
    ``creative_spend`` (what the attempt is known to have used) and the run's
    previous files are untouched."""
    from . import document_builder as db

    ctype = run["creative_type"]
    pack = _pack(run)
    lock = threading.Lock()

    def on_page(done: int, total: int) -> None:
        with lock:
            prog = run.setdefault("progress", {})
            prog["done"] = int(done)
            if total:
                prog["total"] = int(total)
            prog["updated_at"] = cruns.now_iso()
            try:
                cruns.save_run(run)
            except Exception:  # noqa: BLE001 - a missed heartbeat is not a failed build
                logger.warning("creative run %s: heartbeat not saved", run.get("id"), exc_info=True)

    try:
        built = db.build(ctype, run["plan"], pack, page_size=_paper(run), photos=photos,
                         owner=_owner(run), on_page=on_page,
                         photo_sources=dict(run.get("photo_sources") or {}) if photos else None)
    except Exception as exc:
        exc.creative_spend = {"image_calls": getattr(exc, "image_calls", None),  # type: ignore[attr-defined]
                              "pages_rendered": int((run.get("progress") or {}).get("done") or 0)}
        raise
    arts = list(built or [])
    if not arts:
        raise RuntimeError("the document builder returned no file")
    pdf = next((a for a in arts if str(a[2]) == "application/pdf"), arts[0])
    name, data, mime = pdf[0], pdf[1], pdf[2]
    prov = db.artifact_provenance(pdf) or {}
    rows = db.artifact_pages(pdf)
    previews = [_image_bytes(p) for p in db.artifact_previews(pdf)]
    used_photos = db.artifact_photos(pdf) if photos is None else None
    used_sources = db.artifact_photo_sources(pdf) if photos is None else None
    image_calls = prov.get("photo_calls") if photos is None else 0
    if photos is not None and prov.get("photo_calls"):
        logger.error("creative run %s: a page re-render reported %s photo call(s)",
                     run.get("id"), prov.get("photo_calls"))

    generation = uuid.uuid4().hex[:8]
    stored: list[dict] = []
    try:
        pdf_meta = cruns.store_generation_file(run["id"], generation, name, data, mime,
                                               provenance=_doc_provenance(prov, run))
        stored.append(pdf_meta)
        preview_metas = []
        for i, jpeg in enumerate(previews):
            meta = cruns.store_generation_file(run["id"], generation,
                                               f"page-{i + 1:02d}-{generation}.jpg", jpeg,
                                               "image/jpeg")
            stored.append(meta)
            preview_metas.append(meta)
        photo_metas = dict(run.get("photos") or {})
        if used_photos is not None:
            photo_metas = {}
            for slot, raw in (used_photos or {}).items():
                fname, pmime = _photo_file(slot, raw)
                meta = cruns.store_generation_file(run["id"], generation, fname, raw, pmime)
                stored.append(meta)
                photo_metas[str(slot)] = meta
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        for meta in stored:
            cruns.delete_artifact(run["id"], meta["ref"])
        logger.exception("creative run %s: could not store the generated files", run["id"])
        err = ArtifactStoreUnavailable(
            "The piece was made but its files could not be saved — file storage is "
            "unavailable. Your last saved version is unchanged. Please try again.")
        err.creative_spend = {"image_calls": image_calls,  # type: ignore[attr-defined]
                              "pages_rendered": len(previews)}
        raise err from exc

    page_rows = []
    for i, row in enumerate(rows):
        row = row if isinstance(row, dict) else {}
        page_rows.append({
            "index": int(row.get("index") or i + 1),
            "plan_index": int(row.get("plan_index") or 0),
            "title": str(row.get("title") or ""),
            "flags": [{"code": str(f.get("code") or ""), "message": str(f.get("message") or "")}
                      for f in (row.get("flags") or []) if isinstance(f, dict)],
            "photo_slot": row.get("photo_slot") or None,
            "preview": preview_metas[i]["name"] if i < len(preview_metas) else None,
        })
    expected_photos = sorted({r["photo_slot"] for r in page_rows if r["photo_slot"]})

    superseded = [a.get("ref") for a in run.get("artifacts") or []] + \
                 [p.get("ref") for p in run.get("previews") or []]
    if used_photos is not None:
        superseded += [m.get("ref") for m in (run.get("photos") or {}).values()]
    prev = run.get("progress") or {}
    n = len(page_rows) or int(prev.get("total") or 1)
    pdf_meta["page_count"] = pdf_meta.get("page_count") or n
    swapped = ("artifacts", "previews", "page_rows", "photos", "photo_sources", "photo_slots",
               "state", "decision_log")
    before = {k: (list(run[k]) if isinstance(run.get(k), list) else run.get(k))
              for k in swapped if k in run}
    run["artifacts"] = [pdf_meta]
    run["previews"] = preview_metas
    run["page_rows"] = page_rows
    run["photos"] = photo_metas
    if used_sources is not None:
        # Where each kept image came from (run, stage, model) — passed back on a
        # rebuild so reused images stay credited exactly as they were made.
        run["photo_sources"] = {str(k): dict(v) for k, v in used_sources.items()
                                if isinstance(v, dict)}
    if used_photos is not None or expected_photos:
        run["photo_slots"] = expected_photos or sorted(photo_metas)
    run.pop("pending_pages", None)
    run["state"] = "DONE"
    run["progress"] = {"done": n, "total": n, "state": "done", "updated_at": cruns.now_iso(),
                       "mode": prev.get("mode") or "generate",
                       "spend": {"image_calls": image_calls, "pages_rendered": n}}
    if prev.get("press_id"):
        run["progress"]["press_id"] = prev["press_id"]

    noun = "flyer" if ctype == "flyer" else "brochure"
    if photos is None:
        cruns.log_decision(run, "output", f"Made the {noun}",
                           f"Rendered {n} page(s) on {_paper(run).upper()} for "
                           f"{getattr(pack, 'name', '')}; {image_calls if image_calls is not None else 'an unreported number of'} "
                           f"image(s) generated.")
    if pdf_meta.get("photos_ai") is False:
        # About the PHOTOS only: words the user wrote are not a "stand-in".
        cruns.log_decision(run, "output", f"Some photos in {name} are stand-ins, not AI images",
                           str(pdf_meta.get("fallback_reason") or ""))
    try:
        cruns.save_run(run)
    except Exception as exc:  # noqa: BLE001 - the run must keep pointing at the last good files
        for key in swapped:
            if key in before:
                run[key] = before[key]
            else:
                run.pop(key, None)
        run["progress"] = prev
        for meta in stored:
            cruns.delete_artifact(run["id"], meta["ref"])
        logger.exception("creative run %s: could not record the new files", run["id"])
        err = ArtifactStoreUnavailable(
            "The piece was made but could not be saved to this run — storage is unavailable. "
            "Your last saved version is unchanged. Please try again.")
        err.creative_spend = {"image_calls": image_calls,  # type: ignore[attr-defined]
                              "pages_rendered": len(previews)}
        raise err from exc
    keep = {m["ref"] for m in stored}
    for ref in superseded:
        if ref and ref not in keep:
            cruns.delete_artifact(run["id"], ref)
    return run


def _generate_document(run: dict, *, press_id: Optional[str], record: bool) -> dict:
    """Fit check → claim → build → swap. ``record`` = this call records its own
    failure (the autonomous caller records instead)."""
    if generation_running(run):
        raise GenerationInProgress(run.get("progress"))
    report = check_document_fit(run)        # 422 / 400 before anything is spent
    _claim(run, press_id=press_id, report=report, mode="generate")
    try:
        return _build_and_swap(run, photos=None)
    except Exception as exc:
        if record:
            _record_failure(run, exc)
        raise


def generate_document(run: dict, *, press_id: Optional[str] = None,
                      require_approval: bool = True) -> dict:
    """Make a brochure / flyer (see the section note). Refusals before anything
    starts — not approved, words that do not fit, an unfilled skeleton, another
    generation in flight — leave the run as it was."""
    _require_ready(run, require_approval=require_approval)
    return _generate_document(run, press_id=press_id, record=True)


def save_document_plan(run: dict, *, pages: list[dict], facts: Optional[dict],
                       paper_size: Optional[str] = None, source: str = "user",
                       omit_website: Optional[bool] = None) -> dict:
    """Save slot edits (changed slots only), the full facts and the paper
    size. The facts are placed again by code and the fit is checked; text that
    cannot fit raises :class:`TextCannotFit` and nothing is saved. An empty
    page is allowed here (generation refuses it later, with the renderer's
    sentence). The edited plan needs approving again."""
    if generation_running(run):
        raise GenerationInProgress(run.get("progress"))
    ctype = run["creative_type"]
    if not run.get("plan"):
        raise Refusal(f"There is no {ctype} plan to edit yet — plan first.")
    if not plan_is_ready(run["plan"]):
        raise Refusal(_NOT_READY)
    note_website_choice(run, omit=omit_website,
                        slots=[s for p in pages or [] for s in p.get("slots") or []])
    new_plan, new_facts, typed = plan_slots.apply_slot_edits(
        ctype, run["plan"], run.get("facts"), pages, new_facts=facts,
        brand_website=brand_website(run))
    paper = paper_size or _paper(run)
    check_document_fit(run, new_plan, paper_size=paper, complete=False)
    run["plan"] = new_plan
    run["facts"] = new_facts
    run["paper_size"] = paper
    run["user_words"] = _merge_words(run.get("user_words"), typed)
    run["plan_approved"] = False
    edited = sum(len(p.get("slots") or []) for p in pages or [])
    cruns.log_decision(run, "layout", "Edited the copy",
                       f"User saved {edited} text edit(s) on {len(pages or [])} page(s); "
                       f"supplied details and paper size ({paper.upper()}) saved with them.",
                       source=source)
    cruns.save_run(run)
    return run


def _merge_words(existing: Any, typed: list[str]) -> list[str]:
    """``run["user_words"]``: fingerprints (``plan_slots.word_key``) of every
    value the user typed into a slot — what makes that slot read "user"."""
    words = [w for w in (existing or []) if isinstance(w, str)]
    for key in (plan_slots.word_key(t) for t in typed):
        if key not in words:
            words.append(key)
    return words[-plan_slots.USER_WORDS_KEPT:]


def render_document_page(run: dict, index: int, slots: list[dict]) -> dict:
    """Apply one page's edits, check the fit, and rebuild the whole document
    with the photos the last generation used — no image call. The edit is kept
    only when the rebuild succeeds (the plan always matches the last good PDF).
    :class:`PhotosMissing` (409) when the run does not hold those photos."""
    ctype = run["creative_type"]
    if ctype not in DOCUMENT_TYPES:
        raise Refusal("Only a brochure or a flyer can have a single page set again.")
    if not run.get("plan"):
        raise Refusal(f"There is no {ctype} plan yet — plan first.")
    if not plan_is_ready(run["plan"]):
        raise Refusal(_NOT_READY)
    if not run.get("artifacts") or not run.get("page_rows"):
        raise Refusal(f"Make the {ctype} first — there is no made page to set again yet.")
    if generation_running(run):
        raise GenerationInProgress(run.get("progress"))
    omitted_before = run.get("website_omitted")
    note_website_choice(run, slots=slots)
    omitted = run.get("website_omitted")
    new_plan, new_facts, typed = plan_slots.apply_slot_edits(
        ctype, run["plan"], run.get("facts"), [{"index": index, "slots": slots}],
        brand_website=brand_website(run))
    report = check_document_fit(run, new_plan)          # 422 / 400 — nothing touched
    photos = _stored_photos(run)                        # 409 before anything starts
    _claim(run, press_id=None, report=report, mode="page_render")
    before = (run.get("plan"), run.get("facts"), run.get("user_words"), omitted_before)
    run["website_omitted"] = omitted
    run["plan"] = new_plan
    run["facts"] = new_facts
    run["user_words"] = _merge_words(run.get("user_words"), typed)
    try:
        _build_and_swap(run, photos=photos)
    except Exception as exc:
        run["plan"], run["facts"], run["user_words"], run["website_omitted"] = before
        _record_failure(run, exc)
        raise
    cruns.log_decision(run, "output", f"Set page {index} again",
                       f"User edited {len(slots or [])} text slot(s); the {ctype} was rebuilt "
                       "with the photos already made — no new image was generated.",
                       source="user")
    cruns.save_run(run)
    return run


# --- the client's view of a brochure / flyer run ----------------------------- #

def client_plan(run: dict) -> Optional[dict]:
    """The plan as served: for a brochure / flyer the stored template-shaped
    plan plus the slot view (``slot_pages``, ``needs`` rows with page/slots/
    status, ``unplaced_copy``, ``paper_size``, ``image_count``, ``variant``)."""
    plan = run.get("plan")
    if not isinstance(plan, dict) or run.get("creative_type") not in DOCUMENT_TYPES:
        return plan
    if not plan_is_ready(plan):
        return plan          # a question round is served as the planner wrote it
    view = plan_slots.slot_view(
        run["creative_type"], plan, facts=run.get("facts"), brief=run.get("brief") or "",
        brand_website=brand_website(run), paper_size=_paper(run),
        user_words=run.get("user_words"), answers=run.get("intent"))
    return {**plan, **view}


def client_pages(run: dict, url_for: Callable[[str], str]) -> list[dict]:
    """``run.pages`` rows ``{index, plan_index, title, status, preview_url,
    flags}``: while a generation runs, the pages it is making (done / making /
    waiting); otherwise the last made pages with their preview URLs."""
    progress = run.get("progress") or {}
    if progress.get("state") == "generating" and run.get("pending_pages"):
        done = int(progress.get("done") or 0)
        return [{"index": r.get("index"), "plan_index": r.get("plan_index"),
                 "title": r.get("title") or "",
                 "status": "done" if i < done else ("making" if i == done else "waiting"),
                 "preview_url": None, "flags": []}
                for i, r in enumerate(run["pending_pages"])]
    return [{"index": r.get("index"), "plan_index": r.get("plan_index"),
             "title": r.get("title") or "", "status": "done",
             "preview_url": url_for(r["preview"]) if r.get("preview") else None,
             "flags": list(r.get("flags") or [])}
            for r in run.get("page_rows") or []]


# --------------------------------------------------------------------------- #
# Autonomous mode + override
# --------------------------------------------------------------------------- #

def acknowledge(run: dict) -> dict:
    """Record the user's acknowledgement of the autonomous-mode warning."""
    run["autonomous_ack"] = True
    cruns.log_decision(run, "intent", "Autonomous mode acknowledged",
                       "User acknowledged the autonomous-mode warning.", source="user")
    cruns.save_run(run)
    return run


def run_autonomous(run: dict, *, count: Optional[int] = None, use_llm: bool = True) -> dict:
    """Drive all four steps end-to-end. Requires acknowledgement first (spec)."""
    if not run.get("autonomous"):
        run["autonomous"] = True
    if not run.get("autonomous_ack"):
        raise AutonomyError(
            "Autonomous mode requires the user to acknowledge the warning first."
        )
    cruns.log_decision(run, "intent", "Autonomous run started",
                       "Agent is taking end-to-end control across all four steps "
                       "based on AI recommendations.")
    # From here the run is under way: whichever step fails, the run says so
    # (once — Step 4 uses the unrecorded ``_produce`` for that reason).
    try:
        # Step 1 → 2
        cruns.advance_to(run, "strategy")
        retrieve_grounding(run)
        # Step 3 (plan) — auto-approved in autonomous mode, but ONLY a plan the
        # model wrote: a manual skeleton or a fixed template is never approved
        # on the user's behalf.
        make_plan(run, count=count, use_llm=use_llm)
        if run.get("state") == AWAITING_ANSWERS:
            raise AutonomyError(
                "The agent needs your answers to a few questions before it can plan this "
                "piece, so autonomous mode stopped there. Nothing was generated.")
        if (run.get("plan") or {}).get("source") != "llm":
            raise AutonomyError(
                "Autonomous mode only goes ahead with a plan written by the AI. This plan "
                "was not, so it was not approved and nothing was generated.")
        approve_plan(run, source="agent")
        # Step 4
        _require_ready(run, require_approval=False)
        _produce(run)
    except PlanError:
        raise  # make_plan already recorded the planner's own reason, once
    except GenerationInProgress:
        raise  # another generation holds the run — its progress is not ours to overwrite
    except NotEnoughMaterial:
        raise  # an answer for the user (kept in run["questions"]), not a failure
    except Exception as exc:
        _record_failure(run, exc)
        raise
    return run


def take_manual_control(run: dict) -> dict:
    """One-click human override: stop autonomy, keep the run at its current step."""
    run["autonomous"] = False
    cruns.log_decision(run, run_step_key(run), "Manual control taken",
                       "User took manual control; the agent will no longer act "
                       "autonomously and awaits the user's direction.", source="user")
    cruns.save_run(run)
    return run


def run_step_key(run: dict) -> str:
    state = run.get("state", "INTENT")
    for key, st in cruns.STATE_FOR_STEP.items():
        if st == state:
            return key
    return "output"
