"""GEO agent (a10) API — AI answer-engine visibility for a2's brands.

Mounted under ``/api``. Conventions follow the a2 SEO router: any signed-in
user can read and poll; registry-shaping mutations (prompts, personas, config)
need the GEO editor role (``require_geo_editor`` — Creators included);
``CredentialMissing`` surfaces as 503 with the real message (never fabricated
data); unknown brand → 404; bad state → 409/422.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field, field_validator

from app.security import get_current_user, require_cron_caller, require_geo_editor
from app.services.run_tracking import CHANGE, CRON, JOB, Activity, ActivityTrail
from final_geo_agent import (
    geo_compare, geo_engines, geo_history, geo_poll, geo_prompts, geo_runlog,
    geo_strategy, geo_window, opt_pipeline, page_check,
)
from seo_geo_agent import insights
from seo_geo_agent.sources import CredentialMissing

router = APIRouter()
logger = logging.getLogger("agentos.geo")

GEO_AGENT_ID = "a10"
GEO_AGENT_NAME = "GEO"


#: Every unit of GEO work lands here — see THE RULE in run_tracking.py.
trail = ActivityTrail(agent_id=GEO_AGENT_ID, agent_name=GEO_AGENT_NAME, category="seo")


def _for(act: Activity, brand: dict) -> None:
    """Stamp the brand this unit of work was about onto its trail row."""
    act.note(brand=brand.get("name"), brand_id=brand.get("id"))


# Least wall clock worth handing a brand. Below this a step cannot finish even
# one batch, so the brand is better left due than charged for a partial batch.
MIN_BRAND_SECONDS = 20.0

#: Sweep entries the history payload carries — enough to read a quarter of
#: two-day sweeps against the chart without a second request.
HISTORY_RUNS = 30

#: ``?days=`` on the workspace reads: ``all`` (the default — every stored
#: answer from the brand's first check to today) or a whole number of days,
#: clamped to ``1..geo_window.MAX_DAYS``. Anything else is a 422 at the edge:
#: a typo must not silently open the heaviest read the agent makes, nor
#: silently narrow the screen to a week.
_SPAN_PATTERN = r"^(all|[0-9]{1,4})$"
SpanParam = Annotated[str, Query(
    pattern=_SPAN_PATTERN,
    description="'all' (default) or a number of days (clamped to 1..365).",
)]


def _cron_budget_seconds() -> float:
    """Wall clock ONE CRON FIRE may spend in total, across every due brand.

    Env-tunable because the ceiling is a deploy fact — it must stay under the
    service's request timeout — not a code one.
    """
    raw = os.environ.get("GEO_CRON_BUDGET_SECONDS", "")
    try:
        return max(10.0, min(float(raw), 1800.0)) if raw else geo_poll.DEFAULT_CRON_BUDGET_SECONDS
    except ValueError:
        logger.warning("GEO_CRON_BUDGET_SECONDS=%r is not a number — using default", raw)
        return geo_poll.DEFAULT_CRON_BUDGET_SECONDS


def _enabled_brands() -> list[dict]:
    """The brands this agent will act on. Written once — the filter used to be
    re-typed at three call sites, which is three chances to forget it and start
    polling a brand somebody switched off."""
    return [b for b in insights.list_brands() if b.get("enabled", True)]


def _brand_or_404(brand_id: str) -> dict:
    for brand in _enabled_brands():
        if brand["id"] == brand_id:
            return brand
    raise HTTPException(status_code=404, detail="Unknown brand")


def reader_brand(brand_id: str, user: dict = Depends(get_current_user)) -> dict:
    """The brand named in the path, for any signed-in caller.

    A dependency rather than a call in the handler body so the four endpoints
    that wanted only the 404 stop asking for a value they then threw away.

    Auth is a SUB-dependency on purpose: it therefore resolves first no matter
    where ``brand`` sits in the handler signature, so an unauthenticated request
    still gets 401 and never learns from a 404 which brand ids exist.
    """
    return _brand_or_404(brand_id)


def geo_editor_brand(brand_id: str, _editor: dict = Depends(require_geo_editor)) -> dict:
    """The brand named in the path, for a GEO editor. Same ordering guarantee:
    403 before 404.

    This used to be ``creator_brand``. The eight routes behind it shape the GEO
    registry — prompt universes, personas, brand config, rescans, strategy —
    and Creator was the only elevated role in the service, so administering
    this one agent meant handing out Settings → Secrets, the admin database
    viewer, model config and every other agent along with it. The narrower role
    grants the eight routes and nothing else; Creators still pass, because
    ``is_geo_editor`` includes them.
    """
    return _brand_or_404(brand_id)


def geo_editor_registry_brand(
    brand_id: str, _editor: dict = Depends(require_geo_editor)
) -> dict:
    """The brand named in the path, found in the registry whether or not it is
    switched on. Same guard, same 403-before-404 ordering as
    :func:`geo_editor_brand`.

    Exists for exactly one reason: ``PUT config`` is where a brand is switched
    OFF, so it has to be reachable for the brand that is currently off, or the
    removal would be one-way and "reversible" would be a claim nothing backs.
    Every other route keeps the enabled-only resolver — a switched-off brand is
    invisible to reads, polls and the scheduler, which is the whole point.
    """
    for brand in insights.list_brands():
        if brand["id"] == brand_id:
            return brand
    raise HTTPException(status_code=404, detail="Unknown brand")


class PromptItem(BaseModel):
    id: str
    text: str = Field(min_length=1, max_length=400)
    intent: str = "category"
    stage: str = "consideration"
    enabled: bool = True
    source: str = "ai"          # "ai" | "custom" — custom survives regeneration
    # None = "this client does not know about personas": the key is dropped
    # from the record and the store keeps whatever persona the prompt already
    # carries. An editor built before personas existed must not be able to
    # untag the whole universe by round-tripping it.
    persona: str | None = Field(default=None, max_length=geo_prompts.PERSONA_KEY_MAX)


#: What a hand-written question costs to measure, as a choice the author has to
#: make rather than a default they never see.
#:
#: ``geo_engines.SERP_INTENTS`` decides which prompts a BILLED Google SERP call
#: (AI Overview + AI Mode) is spent on; ``"category"`` is in it, ``"brand"`` is
#: not. Both endpoints below used to default ``intent`` to ``"category"``, so
#: every question the team typed — including "is Legal Soft any good", where
#: the buyer already has the name and a SERP call buys nothing — was billed
#: paid search on top of the free chat engines.
#:
#: The values are the store's own (``geo_prompts.INTENTS``), so nothing
#: downstream needs to learn a new vocabulary and existing rows stay readable.
#: The third stored intent, ``"problem"``, is still written by the AI generator
#: and still round-trips through ``PromptItem``; it is simply not one of the
#: two choices a human is asked to make here.
PromptIntent = Literal["category", "brand"]


class CustomPromptIn(BaseModel):
    text: str = Field(min_length=5, max_length=400)
    # Required, no default: the caller must say which of the two this is.
    intent: PromptIntent = Field(
        description=(
            "'category' — the question does NOT name the brand (discovery; "
            "measured on the paid Google SERP engines as well as chat). "
            "'brand' — the question already names the brand (chat engines only, "
            "no billed search call)."
        ),
    )
    stage: str = "consideration"


class BulkPromptsIn(BaseModel):
    # the raw paste, one prompt per line; the store parses, validates and
    # reports per line, so the bound here is only a body-size ceiling
    text: str = Field(min_length=1, max_length=20_000)
    persona: str = Field(default="", max_length=geo_prompts.PERSONA_KEY_MAX)
    # Required, and it applies to EVERY line in the paste — which is why it
    # matters more here than on the single-prompt endpoint: a 60-line paste
    # silently defaulted to "category" was 60 billed SERP calls per sweep.
    intent: PromptIntent = Field(
        description=(
            "Applied to every line in this paste. 'category' — the questions do "
            "NOT name the brand (measured on the paid Google SERP engines too). "
            "'brand' — they already name the brand (chat engines only)."
        ),
    )
    stage: str = "consideration"


class PromptsIn(BaseModel):
    prompts: list[PromptItem]


class PersonaIn(BaseModel):
    # Bounds are loose on purpose: the store normalises (whitespace collapse,
    # key slugging) before it validates, and its ``ValueError`` — the message
    # the panel shows verbatim — is the one that should reach the caller.
    key: str | None = Field(default=None, max_length=80)
    label: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)


class PersonasIn(BaseModel):
    personas: list[PersonaIn] = Field(max_length=geo_prompts.MAX_PERSONAS)


class CompetitorIn(BaseModel):
    key: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    domain: str | None = Field(default=None, max_length=200)
    aliases: list[Annotated[str, Field(max_length=80)]] | None = Field(default=None, max_length=12)


class ConfigIn(BaseModel):
    # None = leave untouched (same convention as admin settings). The
    # competitor list is replaced whole, so removing a rival is a PUT of the
    # list without it.
    aliases: dict[str, list[str]] | None = None
    competitors: list[CompetitorIn] | None = Field(default=None, max_length=25)
    #: The two SPEND CEILINGS, and the only fields on this model a GEO editor
    #: may not set — see :data:`CAP_FIELDS` and the check in
    #: :func:`put_geo_brand_config`. Everything else here is the panel's own
    #: configuration; these two are the budget the panel is configured inside,
    #: and a ceiling the constrained role can raise to 20,000 is not a ceiling.
    #: ``None`` (leave untouched) is the only value a non-Creator may send.
    daily_cap: int | None = Field(default=None, ge=10, le=20000)
    # spend ceiling for the per-call SERP engines (AI Overview + AI Mode),
    # joint across both, per calendar month
    aio_monthly_cap: int | None = Field(default=None, ge=1, le=20000)
    # scheduled polling: how many days between sweeps, and whether the cron
    # may run this brand at all
    poll_interval_days: int | None = Field(default=None, ge=1, le=30)
    auto_poll: bool | None = None
    #: The brand's registry ``enabled`` flag — NOT part of the GEO config
    #: document, and the only field here that writes the shared brand registry.
    #:
    #: It rides on this route because it is the same decision, made by the same
    #: role, in the same panel: "this brand is one we watch". ``false`` is the
    #: self-serve remove — the brand leaves GEO, SEO, Blog Writer and Issues at
    #: once (they all filter on ``enabled``) and every stored measurement,
    #: prompt universe and Search Console grant stays exactly where it is.
    #: ``true`` puts it back. The destructive delete stays
    #: ``DELETE /api/seo-geo/brands/{id}``, Creator-only, for the reasons in
    #: ``insights.delete_brand``.
    enabled: bool | None = None


#: The ``ConfigIn`` fields only a Creator may set: the GEO agent's two spend
#: ceilings. Named once here so the guard and the error message cannot drift
#: apart, and so adding a third budget field is one line.
CAP_FIELDS = ("daily_cap", "aio_monthly_cap")


class RescanIn(BaseModel):
    # Bounds taken from the window module rather than re-typed: the schema and
    # the clamp inside ``rescan_mentions`` were two independent statements of
    # the same rule, which is one drift away from a 422 the panel cannot explain.
    #
    # ``"all"`` rescans the whole history, the span the workspace now shows by
    # default — a rival added today would otherwise be scored on the newest
    # month and missing from every older answer on the same screen. It reads
    # only documents that exist and rewrites only the ones whose scoring moved.
    days: int | Literal["all"] = Field(default=geo_window.DEFAULT_DAYS)

    @field_validator("days")
    @classmethod
    def _bounded(cls, value: int | str) -> int | str:
        if isinstance(value, int) and not (geo_window.MIN_DAYS <= value <= geo_window.MAX_DAYS):
            raise ValueError(
                f"days must be 'all' or {geo_window.MIN_DAYS}..{geo_window.MAX_DAYS}"
            )
        return value


class PollIn(BaseModel):
    engines: list[str] | None = None
    runs: int = Field(default=geo_poll.DEFAULT_RUNS, ge=1, le=5)
    batch_size: int = Field(default=geo_poll.DEFAULT_BATCH, ge=1, le=50)
    #: One id for one console poll LOOP, so every step of the same "Check now"
    #: holds the brand from start to finish and a second person gets the same
    #: honest refusal each time they try, rather than the two of them trading
    #: the brand between batches.
    #:
    #: Deliberately unconstrained: ``geo_poll.loop_run_id`` cleans it and falls
    #: back to per-step leasing when there is nothing usable left. A ``Field``
    #: constraint here would 422 a poll loop over a cosmetic detail of a value
    #: whose only job is to be different from everybody else's.
    poll_token: str | None = None


@router.get("/geo/config")
def geo_config(user: dict = Depends(get_current_user)) -> dict:
    return {
        "engines": geo_engines.available_engines(),
        # per-engine mode + model: a chip must never read "Perplexity" when the
        # answer actually came from an OpenRouter stand-in
        "engine_status": geo_engines.engine_status(),
        "engine_labels": geo_engines.ENGINE_LABELS,
        # How each engine is ASKED — kind, sample size, and which prompt intents
        # it is spent on. Published because the console was mirroring
        # ``SERP_ENGINES`` and ``CHAT_RUNS_PER_PROMPT`` as its own constants to
        # explain why the engines return different answer counts, and a mirrored
        # fact starts lying the day the real one changes.
        "engine_specs": geo_engines.engine_shapes(),
        "default_runs": geo_poll.DEFAULT_RUNS,
        "default_daily_cap": geo_poll.DEFAULT_DAILY_CAP,
        "default_aio_monthly_cap": geo_poll.AIO_MONTHLY_CAP,
    }


class BrandIn(BaseModel):
    """A brand somebody typed into the panel: a name and the site's address."""

    name: str = Field(min_length=1, max_length=80)
    #: Accepts a bare domain or a pasted URL — ``insights.normalize_domain``
    #: reduces both to the host, which is the brand's identity in Search
    #: Console, in citation matching and in the GEO alias set.
    url: str = Field(min_length=3, max_length=300)


@router.get("/geo/brands")
def geo_brands(user: dict = Depends(get_current_user)) -> dict:
    brands = []
    for brand in _enabled_brands():
        universe = geo_prompts.load_universe(brand["id"])
        cfg = None
        try:
            cfg = geo_poll.ensure_config(brand)
        except Exception:  # noqa: BLE001 — status listing must never 500
            logger.exception("geo: config load failed for %s", brand["id"])
        brands.append(
            {
                "id": brand["id"],
                "name": brand.get("name", brand["id"]),
                "domain": brand.get("domain", ""),
                "prompts": len(universe.get("prompts", [])) if universe else 0,
                # Exact, and read from the counter on the config document this
                # loop already loaded. It used to be len() of the whole 7-day
                # corpus: 28 day-doc fetches per brand, each up to 900 KB, to
                # produce one integer per brand.
                "recent_answers": geo_poll.recent_answer_count(brand, cfg),
                "calls_used_today": geo_poll.used_today(cfg) if cfg else 0,
                "competitors": len((cfg or {}).get("competitors") or []),
                # The scheduled-check switch, per brand, off the config document
                # already in hand — so the panel can render a row's toggle
                # without a second request per brand. ``poll/status`` still
                # serves the full picture for one open brand; this is the three
                # facts a list row needs.
                "auto_poll": bool((cfg or {}).get("auto_poll", True)),
                "poll_interval_days": geo_poll.interval_days(cfg or {}),
                "next_due_at": geo_poll.next_due_at(cfg or {}),
                # When the engines last answered for this brand, off the same
                # config document — so a row can say "last checked 4 Nov"
                # rather than show an empty week as if nothing were stored.
                # ``None`` = never checked (or the config could not be read).
                "last_checked_at": geo_poll.last_checked_at(cfg) if cfg else None,
                # A check that ran to the END. Older than ``last_checked_at``
                # when later checks were cut short by the cron's wall clock.
                "last_completed_at": (cfg or {}).get("last_poll_completed_at"),
            }
        )
    return {"brands": brands}


@router.post("/geo/brands", status_code=201)
def create_geo_brand(
    body: BrandIn,
    _editor: dict = Depends(require_geo_editor),
    act: Activity = trail.records("brand_created", "Added a brand", unit=CHANGE),
) -> dict:
    """Add a brand to the shared registry, self-serve, without a Creator.

    Deliberately does the minimum and nothing else:

    * **No questions.** The prompt universe starts empty and stays empty until
      the team writes their own. Nothing here calls ``generate_universe`` — an
      auto-generated universe is a paid model call the creator did not ask for,
      followed by a measurement of questions nobody chose.
    * **The scheduled check starts OFF**, at a 7-day interval for when it is
      switched on (``PUT config`` with ``auto_poll: true``). A brand nobody has
      switched on costs nothing: ``cron_poll`` reads its config, ``poll_due``
      answers "auto-poll is off for this brand", and it is reported under
      ``skipped`` without a single engine call.
    * **``answer_counts_at`` is stamped at creation**, which is what keeps the
      first listing after this cheap — see ``geo_poll.init_config``.

    The registry entry lands first and the config second, both transactionally.
    That order is the safe one: a registry entry whose config write failed is
    just a brand ``ensure_config`` will seed on first read (the pre-existing
    path, with its own defaults), whereas a config with no registry entry would
    be a document no route can ever reach.
    """
    try:
        brand = {
            "id": insights.slugify_brand_id(body.name),
            "name": body.name.strip(),
            "domain": insights.normalize_domain(body.url),
            "seeds": [],
            "enabled": True,
        }
        brand["gsc_property"] = f"sc-domain:{brand['domain']}"
        created = insights.create_brand(brand)
    except ValueError as exc:
        # 422 for "that is not a brand", 409 for "that brand is already here" —
        # the panel words them differently and the second is not a bad request.
        status = 409 if "already exists" in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc

    _for(act, created)
    cfg: dict | None = None
    warning: str | None = None
    try:
        cfg = geo_poll.init_config(
            created,
            auto_poll=False,
            poll_interval_days=geo_poll.SELF_SERVE_POLL_INTERVAL_DAYS,
        )
    except Exception:  # noqa: BLE001 — the brand exists; seeding is recoverable
        # Not re-raised: the registry entry has already landed, so a 500 here
        # would tell the caller the brand does not exist and their retry would
        # answer 409. ``ensure_config`` seeds this brand on its next read, with
        # the older defaults.
        logger.exception("geo: could not seed the config for new brand %s", created["id"])
        warning = ("The brand was created, but its GEO settings could not be "
                   "saved. Open the brand and set the scheduled check before "
                   "relying on it.")

    act.note(f"Brand added — {created['name']} ({created['domain']}); "
             + ("no questions yet, scheduled check off" if cfg else "GEO settings NOT saved"))
    return {
        "brand": created,
        "prompts": 0,
        # Read back off the document that was actually written. ``None`` when
        # the seed failed — reporting the schedule we INTENDED would be a lie
        # about a brand whose stored schedule is now whatever
        # ``ensure_config`` writes next (auto-poll on, every 2 days).
        "auto_poll": cfg.get("auto_poll") if cfg else None,
        "poll_interval_days": cfg.get("poll_interval_days") if cfg else None,
        "warning": warning,
        # Said out loud rather than left to the panel to infer: the two things
        # this brand still needs before it measures anything.
        "next_steps": [
            "Write the questions this brand should be measured on",
            "Switch the scheduled check on when you want it watched",
        ],
    }


@router.get("/geo/brands/{brand_id}/prompts")
def get_prompts(brand: dict = Depends(reader_brand)) -> dict:
    brand_id = brand["id"]
    return geo_prompts.load_universe(brand_id) or {
        "brand_id": brand_id, "prompts": [], "personas": [],
    }


@router.post("/geo/brands/{brand_id}/prompts/generate")
def generate_prompts(
    brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("prompts_generate", "Generated a prompt universe"),
) -> dict:
    _for(act, brand)
    try:
        universe = geo_prompts.generate_universe(brand)
    except CredentialMissing as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    act.note(f"Generated prompt universe — {len(universe.get('prompts', []))} prompts")
    return universe


@router.post("/geo/brands/{brand_id}/prompts/custom")
def add_custom_prompt(
    body: CustomPromptIn,
    brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("prompt_custom_add", "Added a custom prompt"),
) -> dict:
    _for(act, brand)
    try:
        universe = geo_prompts.add_custom_prompt(
            brand["id"], body.text, body.intent, body.stage
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    act.note(f"Custom prompt added: {body.text[:60]}")
    return universe


@router.post("/geo/brands/{brand_id}/prompts/bulk")
def add_prompts_bulk(
    body: BulkPromptsIn,
    brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("prompts_bulk_add", "Pasted prompts into the universe"),
) -> dict:
    """A pasted list, one prompt per line. Partial acceptance is the normal
    outcome and answers 200: the per-line ``skipped`` reasons ARE the response,
    not an error — a paste of 60 lines with 3 duplicates must land 57."""
    _for(act, brand)
    try:
        result = geo_prompts.add_prompts(
            brand["id"], body.text,
            persona=body.persona, intent=body.intent, stage=body.stage,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    added, skipped = len(result["added"]), len(result["skipped"])
    act.note(f"Pasted prompts — {added} added, {skipped} skipped", count=added)
    return result


@router.put("/geo/brands/{brand_id}/prompts")
def put_prompts(
    body: PromptsIn, brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("prompts_saved", "Edited the prompt universe", unit=CHANGE),
) -> dict:
    # An empty list clears the universe, and is accepted — the team asked for
    # it. It used to 422, which meant the only way to empty a universe was to
    # delete prompts one at a time, and a 422 on a request that says exactly
    # what it wants is the API arguing with its user.
    #
    # This does NOT make an empty universe a working state, and nothing here
    # papers over it: ``geo_poll.poll_step`` raises on an empty universe and
    # the poll route answers 409 "No enabled prompts — generate the prompt
    # universe first". Clearing is allowed; checking a cleared brand still
    # fails, loudly, at the point where the answer would otherwise be a
    # measurement of nothing reported as a score.
    _for(act, brand)
    try:
        universe = geo_prompts.save_universe(
            brand["id"],
            # exclude_none drops only ``persona`` — every other field has a
            # non-None default — which is the "keep the stored tag" signal
            [p.model_dump(exclude_none=True) for p in body.prompts],
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    act.note(
        "Prompt universe cleared — 0 prompts; checks on this brand will fail "
        "until it is repopulated"
        if not body.prompts
        else f"Prompt universe saved — {len(body.prompts)} prompts"
    )
    return universe


@router.put("/geo/brands/{brand_id}/personas")
def put_personas(
    body: PersonasIn, brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("personas_saved", "Edited the prompt personas", unit=CHANGE),
) -> dict:
    """Replace the persona list; an empty list clears it. Prompts tagged with a
    persona that disappears here are untagged in the same write."""
    _for(act, brand)
    try:
        universe = geo_prompts.set_personas(
            brand["id"], [p.model_dump(exclude_none=True) for p in body.personas],
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    labels = ", ".join(p["label"] for p in universe.get("personas") or []) or "none"
    act.note(f"Personas saved — {labels}", count=len(body.personas))
    return universe


@router.get("/geo/brands/{brand_id}/config")
def get_geo_brand_config(brand: dict = Depends(reader_brand)) -> dict:
    return geo_poll.ensure_config(brand)


@router.put("/geo/brands/{brand_id}/config")
def put_geo_brand_config(
    body: ConfigIn, brand: dict = Depends(geo_editor_registry_brand),
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("config_saved", "Edited the GEO brand config", unit=CHANGE),
) -> dict:
    # The spend ceilings are not the constrained role's to move. ``daily_cap``
    # and ``aio_monthly_cap`` are what stops a GEO editor's checks from running
    # up an unbounded bill on the shared OpenRouter/DataForSEO accounts, and
    # both accepted anything up to 20,000 from the very people they constrain —
    # a budget whose holder can raise it is a suggestion. The fleet ceiling is
    # the Creator's decision; everything else on this route stays the editor's.
    #
    # Rejected rather than silently dropped: a panel that reports "saved" for a
    # number the server discarded is the shape of lie this codebase keeps
    # finding, and there is no honest way to save half a request the caller
    # believes is one change.
    if not user.get("is_creator"):
        sent = [f for f in CAP_FIELDS if getattr(body, f) is not None]
        if sent:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Only a Creator can change the spend ceiling "
                    f"({', '.join(sent)}). Everything else on this screen is "
                    "yours to edit — resend without it."
                ),
            )
    # Seed the defaults first. ``save_config`` patches whatever document it
    # finds, so a config first written by this endpoint (tracking a competitor
    # before anything has read the config) would exist WITHOUT the brand's own
    # aliases — and a poll against it would then find the brand in none of its
    # own answers.
    current = geo_poll.ensure_config(brand)
    # exclude_none serves both levels: an omitted top-level field is left
    # untouched, and a competitor without a domain is stored without one rather
    # than with ``"domain": null`` for the alias derivation to trip over
    patch = body.model_dump(exclude_none=True)
    _for(act, brand)
    # ``enabled`` belongs to the brand REGISTRY, not to this config document, so
    # it is lifted out before the patch goes anywhere near ``save_config``.
    # Written first: if the registry write fails the caller gets an honest error
    # and nothing changed, whereas a config saved against a brand that was never
    # switched off is a panel showing a state the data does not have.
    enabled = patch.pop("enabled", None)
    if enabled is not None and bool(enabled) != bool(brand.get("enabled", True)):
        try:
            brand = insights.set_brand_enabled(brand["id"], bool(enabled))
        except KeyError as exc:  # deleted between the resolver and here
            raise HTTPException(status_code=404, detail="Unknown brand") from exc
        act.note(
            f"Brand switched {'on' if enabled else 'off'} — {brand.get('name')}"
            + ("" if enabled else "; it leaves GEO, SEO, Blog Writer and Issues, "
                                 "and every stored measurement is kept")
        )
    # No config fields left after the pop = an enabled-only request; writing the
    # config document anyway would be a transaction that changes nothing but
    # ``updated_at``.
    saved = geo_poll.save_config(brand["id"], patch) if patch else current
    if patch:
        act.note(f"GEO config saved — {', '.join(sorted(patch))}")
    # ``enabled`` lives on the registry record, so it is echoed here rather than
    # read back off the config document, which does not carry it.
    return saved | {"enabled": bool(brand.get("enabled", True))}


@router.post("/geo/brands/{brand_id}/poll/step")
def poll_step(
    body: PollIn,
    brand: dict = Depends(reader_brand),
    user: dict = Depends(get_current_user),
    act: Activity = trail.records("poll_step", "AI answer poll"),
) -> dict:
    _for(act, brand)
    try:
        result = geo_poll.poll_step(
            brand, engines=body.engines, runs=body.runs, batch_size=body.batch_size,
            # Who to name if this step collides with a check already running —
            # another console in this workspace, or the 02:00 cron. "A check is
            # already running" is only actionable if it says who.
            holder=str(user.get("email") or "another console"),
            # ALWAYS a named loop. The client token is the good case — one
            # id per "Check now", so the check is one check across its steps.
            # Falling back to the session and then the account keeps a client
            # that sends nothing working, and keeps the once-a-day gate
            # enforceable, which needs a loop it can recognise across steps.
            #
            # Scoped to the signed-in account, because the token is a plain
            # string the client picks: unscoped, two people who both send "1"
            # would share one lease and both drive the same sweep.
            lease_run_id=geo_poll.loop_run_id(
                str(user.get("id") or ""),
                body.poll_token or user.get("session_id") or user.get("id"),
            ),
        )
    except CredentialMissing as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    engines = ", ".join(body.engines) if body.engines else "all engines"
    # 200 on a refusal, not an error: the request was valid and the honest
    # answer is "not now". ``stop_code`` says which refusal, ``unlocks_at`` when
    # it clears, so the console words each one properly and stops rather than
    # looping against something that will keep refusing it.
    if result.get("stop_code") == geo_poll.STOP_LEASE_HELD:
        act.note(f"AI answer poll refused — a check by {result['lease_held_by']} "
                 f"is already running for this brand")
    elif result.get("stop_code") == geo_poll.STOP_CHECKED_TODAY:
        act.note("AI answer poll refused — this brand has already been checked "
                 f"today; next check unlocks at {result['unlocks_at']}")
    else:
        act.note(f"AI answer poll ({engines}, batch {body.batch_size})")
    return result


@router.get("/geo/brands/{brand_id}/poll/status")
def poll_status(brand: dict = Depends(reader_brand)) -> dict:
    """Where today's sweep stands and when the next one is due — what the panel
    shows instead of making someone sit through a progress bar."""
    try:
        return geo_poll.poll_status(brand)
    except CredentialMissing as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/geo/brands/{brand_id}/report")
def report(
    days: SpanParam = geo_window.ALL, brand: dict = Depends(reader_brand),
) -> dict:
    """Every figure the workspace shows for one brand, over one span.

    The span defaults to the brand's WHOLE history (``days=all``): it used to
    be the last 30 days, so a brand last checked on 4 Nov opened in December on
    an empty screen with a month of answers on disk. Every aggregate below —
    the blended and per-engine rates, the question rollup, the source gap,
    ``n_sweeps`` — is computed over exactly the answers the span read, and
    ``coverage`` says which days those were.
    """
    window = geo_window.open_window(brand, days)
    cfg = window.cfg
    # copy: the window computes its report once and hands the same dict to
    # everyone who asks, so a caller that adds keys must not add them in place
    result = dict(window.report)
    result |= {
        "brand_id": window.brand_id,
        # the MEASURED span in calendar days — clamped for a bounded window,
        # first check to today for ``all`` — never the number the query
        # string asked for
        "days": window.days,
        "coverage": window.coverage(),
        # "last checked 4 Nov": the newest of the config's stamps and the
        # newest answer this window actually read
        "last_checked_at": geo_poll.last_checked_at(cfg, window.newest_answer_at),
        # Checks the brand ran inside that window. The per-engine ``n_expected``
        # is what ONE check owes, so this is what scales it: 0 means no checks
        # in this period — say that, never divide by it.
        "n_sweeps": window.n_sweeps,
        # so an engine whose last measurement fell outside the window can say
        # when it was measured instead of disappearing from the panel
        "engine_last_seen": cfg.get("engine_last_seen") or {},
        # ... and, on the same surface, WHY it stopped. This is the cold-open
        # read: a spent search budget was only ever reported by ``poll/step``,
        # so the "AI Overview paused" notice lived exactly as long as one
        # browser tab driving one check. A brand whose credit ran out three
        # weeks ago opened as a normal-looking stale number, which is the
        # failure this pair of facts exists to prevent.
        **geo_poll.search_credit_state(cfg),
        "competitor_names": {
            geo_compare.entity_key(c): c.get("name", "")
            for c in cfg.get("competitors") or []
        },
    }
    return result


@router.get("/geo/brands/{brand_id}/answers")
def answers(
    prompt_id: str | None = None,
    engine: str | None = None,
    days: SpanParam = geo_window.ALL,
    brand: dict = Depends(reader_brand),
) -> dict:
    """The stored answers behind the report, newest first: at most 200 rows,
    with ``total`` counting every match in the span. Same span vocabulary and
    default as ``/report``, so the two can be read side by side."""
    # the raw list needs no config, so this window never reads one
    window = geo_window.open_window(brand, days)
    rows = list(window.answers)
    if prompt_id:
        rows = [a for a in rows if a.get("prompt_id") == prompt_id]
    if engine:
        rows = [a for a in rows if a.get("engine") == engine]
    rows.sort(key=lambda a: a.get("at", ""), reverse=True)
    return {
        "answers": rows[:200],
        "total": len(rows),
        "days": window.days,
        "coverage": window.coverage(),
    }


@router.get("/geo/brands/{brand_id}/comparison")
def comparison(
    days: SpanParam = geo_window.ALL, brand: dict = Depends(reader_brand),
) -> dict:
    """Head-to-head: every tracked rival scored on the same answers we are.

    Asked for in the 18 Aug review — "which companies are cited for the same
    answers as us". Same window, same denominators as ``/report`` — and the
    same default span, the whole history — so a number here and a number there
    can be read side by side without a footnote.
    """
    window = geo_window.open_window(brand, days)
    return geo_compare.build(
        window.answers, window.cfg, brand, aliases=window.aliases,
    ) | {"days": window.days, "coverage": window.coverage()}


@router.post("/geo/brands/{brand_id}/rescan")
def rescan(
    body: RescanIn,
    brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("rescan_mentions", "Rescanned stored answers", unit=CHANGE),
) -> dict:
    """Re-read stored answers with the current competitor list.

    A rival added today is invisible until the next sweep, because mentions are
    detected when an answer is stored. The answer text is already on disk, so
    this finds their name in it now — zero engine calls, no new spend. Creator
    only, because it rewrites stored measurements.
    """
    _for(act, brand)
    result = geo_poll.rescan_mentions(brand, days=body.days)
    act.note(f"Rescanned {result['answers_scanned']} stored answers "
             f"({result['answers_updated']} updated) over {result['days']} days")
    return result


@router.get("/geo/brands/{brand_id}/history")
def history(
    days: SpanParam = geo_window.ALL,
    weeks: int = geo_history.DEFAULT_ROLLUP_WEEKS,
    brand: dict = Depends(reader_brand),
) -> dict:
    """The GEO score over time — one point per check.

    Points are banked when a check stops, so this is mostly a read of stored
    history, not a re-derivation of a rolling window. A brand that was already
    polling before the history document existed gets ONE reconstruction from
    its remaining day-docs; the stamp on the document stops that from running
    again on every panel load.

    A day that holds answers but never banked a point — a check cut short
    before it stopped, or one too thin to earn a point — is drawn from its own
    answers as ``source: "unfinished"``, always ``partial``
    (``geo_history.unfinished_points``). Without it a brand could hold a month
    of answers and show an empty chart.

    ``days`` defaults to ``all``: the whole series. ``weekly`` is the same
    series bucketed by ISO week (derived here, never stored; its last ``weeks``
    weeks) and ``runs`` is the sweep log behind the points — what stopped a
    sweep and which engines it reached — so a point that looks wrong can be
    read against the run that produced it.
    """
    brand_id = brand["id"]
    # the SERIES window (how far back the chart is drawn), not the answer
    # window below it — different quantity, different owner, different bounds
    span = None if days == geo_window.ALL else geo_history.clamp_series_days(days)
    weeks = max(1, min(weeks, 52))
    # Built but not fetched: the backfill branch is the only one that reads
    # answers, so a brand whose points are already banked pays nothing here.
    window = geo_window.open_window(brand, geo_history.BACKFILL_DAYS)
    cfg = window.cfg

    if geo_history.needs_backfill(brand_id):
        points = geo_history.backfill(
            brand_id, window.by_day, window.entities, window.own_domain,
        )
    else:
        points = geo_history.load_points(brand_id)

    cutoff = None if span is None else (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=span)
    ).strftime("%Y%m%d")
    banked = [p for p in points if cutoff is None or (p.get("date") or "") >= cutoff]
    unfinished = geo_history.unfinished_points(
        brand_id, {p["date"] for p in points if p.get("date")},
        window.entities, window.own_domain, since=cutoff,
    )
    # One series, oldest first: the trend and the weekly bars are computed over
    # exactly the points served — banked and unfinished alike — never over a
    # subset the chart does not show.
    windowed = sorted(banked + unfinished, key=lambda p: p.get("date") or "")
    first = windowed[0]["date"] if windowed else None
    return {
        "brand_id": brand_id,
        # calendar days the series covers: the clamped request, or for ``all``
        # its first point to today (0 when there is nothing to draw)
        "days": span if span is not None else (
            len(geo_window.days_between(first)) if first else 0
        ),
        "span": "all" if span is None else "days",
        "points": windowed,
        "n_unfinished": len(unfinished),
        "trend": geo_history.trend(windowed),
        "weekly": geo_history.weekly_rollup(windowed, weeks=weeks),
        "runs": geo_runlog.recent_runs(brand_id, HISTORY_RUNS),
        "component_labels": geo_history.COMPONENT_LABELS,
        "min_point_answers": geo_history.MIN_POINT_ANSWERS,
        "names": geo_compare.entity_names(cfg, brand),
        # how far back the one-time reconstruction of BANKED points reached;
        # days older than this that hold answers now arrive as unfinished points
        "backfill_days": geo_history.BACKFILL_DAYS,
    }


# ------------------------------- Page check (Content Optimizer) -------------------------------


class PageCheckIn(BaseModel):
    # exactly one of url / draft; the check itself refuses both and neither
    url: str = Field(default="", max_length=2000)
    draft: str = Field(default="", max_length=200_000)
    keyword: str = Field(default="", max_length=200)
    locale: str = Field(default="en-US", max_length=10)


class PageRescoreIn(BaseModel):
    draft: str = Field(min_length=1, max_length=200_000)


#: Analysis ids are ``<keyword-slug>-<8 hex>`` and become part of a document
#: id, so the path segment is held to the characters the generator emits.
CheckId = Annotated[str, Path(min_length=3, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]


def _page_check_http(exc: Exception) -> HTTPException:
    """The page-check exception → status mapping, in the one order that is
    correct: ``KeyError`` (unknown vertical, 422) is a subclass of
    ``LookupError`` (no such analysis under this brand, 404), so it has to be
    tested first or every bad vertical would read as a missing analysis."""
    if isinstance(exc, CredentialMissing):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, KeyError):
        return HTTPException(status_code=422, detail=f"Unknown vertical: {exc}")
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


@router.post("/geo/brands/{brand_id}/page-check")
def page_check_run(
    body: PageCheckIn,
    brand: dict = Depends(reader_brand),
    act: Activity = trail.records("page_check", "Checked a page against the SERP winners"),
) -> dict:
    """One page (URL) or one draft against today's winners for its target
    query, plus a cannibalization read against the brand's own pages. Costs
    one Serper call + ~20 page fetches + embeddings; the snapshot is pinned
    under the brand so a re-score never re-spends."""
    _for(act, brand)
    try:
        doc = page_check.check(
            brand, url=body.url, draft=body.draft,
            keyword=body.keyword, locale=body.locale,
        )
    except (CredentialMissing, LookupError, ValueError) as exc:
        raise _page_check_http(exc) from exc
    block = doc.get("page_check") or {}
    verdict = (block.get("verdict") or {}).get("label", "")
    subject = block.get("source_url") or "draft"
    act.note(f"Page check — {subject}: {verdict or 'no verdict'} "
             f"for '{block.get('target_query', '')}'", run_id=doc["meta"]["analysis_id"])
    return doc


@router.get("/geo/brands/{brand_id}/page-checks")
def page_checks(brand: dict = Depends(reader_brand)) -> dict:
    return {"analyses": opt_pipeline.list_analyses(brand["id"])}


@router.get("/geo/brands/{brand_id}/page-checks/{check_id}")
def page_check_get(check_id: CheckId, brand: dict = Depends(reader_brand)) -> dict:
    try:
        return opt_pipeline.get_analysis(brand["id"], check_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/geo/brands/{brand_id}/page-checks/{check_id}/rescore")
def page_check_rescore(
    check_id: CheckId, body: PageRescoreIn,
    brand: dict = Depends(reader_brand),
    act: Activity = trail.records("page_check_rescore", "Re-scored a draft against a pinned page check"),
) -> dict:
    """Re-score an edited draft against the PINNED snapshot — deterministic,
    no new SERP call. Refresh = run the check again explicitly."""
    _for(act, brand)
    try:
        report = opt_pipeline.rescore(brand["id"], check_id, body.draft)
    except (CredentialMissing, LookupError, ValueError) as exc:
        raise _page_check_http(exc) from exc
    act.note(f"Re-scored draft vs {check_id} — {report.get('total')}", run_id=check_id)
    return report


# ------------------------------- Action Plan (strategy) -------------------------------


class ActionUpdateIn(BaseModel):
    # The tuple is the enum — ``Literal[("a", "b")]`` is ``Literal["a", "b"]`` —
    # so the allowed statuses are stated once, in the store.
    status: Literal[geo_strategy.ACTION_STATUSES] | None = None  # type: ignore[valid-type]
    # free text — a name, an email, "the agency"; "" clears
    assignee: str | None = Field(default=None, max_length=geo_strategy.ASSIGNEE_MAX)


@router.post("/geo/brands/{brand_id}/strategy/generate")
def strategy_generate(
    brand: dict = Depends(geo_editor_brand),
    act: Activity = trail.records("strategy_generate", "Generated an Action Plan"),
) -> dict:
    """Full-model GEO strategy grounded in this week's measured numbers; the
    plan stores its baseline so the panel can show baseline → current later."""
    _for(act, brand)
    try:
        doc = geo_strategy.generate_strategy(brand)
    except CredentialMissing as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    act.note("Action Plan generated from measured baseline")
    return doc


@router.get("/geo/brands/{brand_id}/strategy")
def strategy_get(brand: dict = Depends(reader_brand)) -> dict:
    brand_id = brand["id"]
    return geo_strategy.load_strategy(brand_id) or {"brand_id": brand_id, "current": None}


@router.put("/geo/brands/{brand_id}/strategy/actions/{action_id}")
def strategy_action_update(
    action_id: str, body: ActionUpdateIn,
    brand: dict = Depends(reader_brand),
    act: Activity = trail.records("strategy_action", "Updated an Action Plan item", unit=CHANGE),
) -> dict:
    """Move an action and/or hand it to someone. Either field alone is a valid
    request; neither is a 422 from the store, not a silent no-op write."""
    _for(act, brand)
    try:
        doc = geo_strategy.update_action(
            brand["id"], action_id, status=body.status, assignee=body.assignee,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    changes = []
    if body.status is not None:
        changes.append(f"→ {body.status}")
    if body.assignee is not None:
        changes.append(f"assigned to {body.assignee.strip() or 'nobody'}")
    act.note(f"Action {action_id} {', '.join(changes)}")
    return doc


# ------------------------------- cron -------------------------------

def _engine_failures(results: dict[str, dict]) -> str:
    """One log-line clause naming every brand's failing engines and why."""
    parts = []
    for brand_id, r in sorted(results.items()):
        if r.get("error"):
            parts.append(f"{brand_id}: {str(r['error'])[:200]}")
        for engine, why in sorted((r.get("degraded_engines") or {}).items()):
            parts.append(f"{brand_id}/{engine}: {why}")
    return "; ".join(parts) or "no engine detail"


@router.post("/geo/cron/poll", dependencies=[Depends(require_cron_caller("GEO_CRON_KEY"))])
def cron_poll(response: Response,
              act: Activity = trail.records("cron_poll", "Scheduled AI answer poll",
                                            unit=JOB, actor=CRON)) -> dict:
    """Scheduled, unattended polling — the path that replaces a half-hour of
    someone holding a browser tab open.

    Fires DAILY; this decides per brand whether a sweep is actually due, from
    ``poll_interval_days`` (default 2) counted off the last *completed* sweep.
    A day-of-month cron step would double-fire across month boundaries and
    would silently skip a brand whose previous sweep never finished.

    The budget is for the WHOLE request, not per brand: Cloud Run kills a
    request at its configured timeout, so a per-brand slice multiplied by an
    unknown number of brands is a config that breaks the day someone adds one.
    Brands are swept stalest-first (never-polled before never-completed before
    oldest-completed) and each takes what is left, so the brand with the oldest
    data always gets the time. A sweep that does not finish leaves its tasks
    pending and stays due, so the next fire resumes where this one stopped --
    nothing is re-billed -- and brands that the clock never reached are
    reported by name rather than silently skipped.

    Status is honest, because Cloud Scheduler only reads the code: 200 every
    due brand swept healthy, 207 some failed OR some sweep was degraded (an
    engine failing most of its calls, answering mostly through its fallback,
    or stopping the sweep), 502 every swept brand failed or measured nothing.
    A sweep that ran is not a sweep that measured: until 2026-12 a brand whose
    Gemini calls all failed still counted as ok here, and the cron answered
    200 for four weeks while that engine's data was missing.
    """
    budget = _cron_budget_seconds()
    deadline = time.monotonic() + budget
    results: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    not_configured: dict[str, str] = {}
    unreached: list[str] = []

    due: list[tuple[float, dict]] = []
    for brand in _enabled_brands():
        try:
            cfg = geo_poll.ensure_config(brand)
        except Exception as exc:  # noqa: BLE001 — unreadable config is not a sweep failure
            skipped[brand["id"]] = f"config unreadable: {exc}"
            continue
        is_due, reason = geo_poll.poll_due(cfg)
        if not is_due:
            skipped[brand["id"]] = reason
            continue
        due.append((geo_poll.staleness_rank(cfg), brand))

    # stalest first, so a tight budget starves the freshest brand, never the one
    # whose data is already oldest
    due.sort(key=lambda pair: pair[0], reverse=True)

    for _, brand in due:
        remaining = deadline - time.monotonic()
        if remaining < MIN_BRAND_SECONDS:
            unreached.append(brand["id"])
            continue
        try:
            results[brand["id"]] = geo_poll.poll_until_done(brand, budget_seconds=remaining)
        except (CredentialMissing, geo_poll.NoPromptsConfigured) as exc:
            # no engine key, or no enabled prompts, is a configuration fact,
            # not a sweep failure — it must not put the scheduler into a retry
            # loop, nor page anyone daily for a self-serve brand nobody has set
            # up. Named in ``not_configured`` and on the brand's run log.
            skipped[brand["id"]] = f"not configured: {exc}"
            not_configured[brand["id"]] = str(exc)
        except geo_poll.SerpBudgetSpent as exc:
            # the monthly SERP guard did its job; nothing failed
            skipped[brand["id"]] = f"budget: {exc}"
        except Exception as exc:  # noqa: BLE001 — one bad brand must not kill the sweep
            logger.exception("geo cron poll failed for %s", brand["id"])
            results[brand["id"]] = {"ok": False, "error": str(exc)}

    # A brand "failed" when its sweep raised OR measured nothing at all; it is
    # "degraded" when it measured, but an engine did not (geo_poll.engine_health).
    failed_ids = [b for b, r in results.items()
                  if not r.get("ok", True) or r.get("status") == geo_poll.RUN_FAILED]
    degraded = {b: r.get("degraded_engines") or {} for b, r in results.items()
                if r.get("status") == geo_poll.RUN_DEGRADED}
    failed = len(failed_ids)
    ok = len(results) - failed
    out: dict = {
        "brands": results, "skipped": skipped, "not_configured": not_configured,
        "unreached": unreached,
        "ok": ok, "failed": failed, "degraded": sorted(degraded),
        "budget_seconds": budget, "status": "ok",
    }
    if unreached:
        logger.warning(
            "GEO cron ran out of budget before %d brand(s): %s — they stay due for the next fire",
            len(unreached), ", ".join(unreached),
        )
    if results and ok == 0:
        out["status"] = "failed"
        response.status_code = 502
        logger.error("GEO cron poll FAILED: all %d brands errored or measured nothing — %s",
                     failed, _engine_failures(results))
    elif failed:
        out["status"] = "partial"
        response.status_code = 207
        logger.warning("GEO cron poll degraded: %d/%d brands failed — %s",
                       failed, len(results), _engine_failures(results))
    elif degraded:
        out["status"] = "degraded"
        response.status_code = 207
        logger.warning("GEO cron poll degraded: engines failing for %d/%d brands — %s",
                       len(degraded), len(results), _engine_failures(results))

    swept = ", ".join(f"{b}: {r.get('done')}/{r.get('total')}" for b, r in results.items())
    act.note(f"Scheduled AI answer poll — {len(results)} swept, {len(skipped)} not due, "
             f"{len(unreached)} out of time" + (f" ({swept})" if swept else ""),
             status=out["status"])
    return out
