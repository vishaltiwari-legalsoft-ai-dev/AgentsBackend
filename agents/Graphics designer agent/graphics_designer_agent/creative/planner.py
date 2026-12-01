"""Planning rail — turn a brief + the user's facts into a *reviewable* plan.

The plan is returned for human review *before* generation begins. Its shape is
the contract in ``creative/types.py`` (``BrochurePlan`` / ``FlyerPlan``).

Honesty rules (the law: no fake success, the user's inputs are hard requirements):
- The model writes the plan or the planner raises :class:`PlanError` with a
  plain sentence for the user. There is no silent placeholder fallback.
- Brochure / flyer: contact details, testimonials and the price line are stamped
  by code from the user's ``facts`` (and the brand kit website), never written
  by the model. Text the user quoted in the brief or supplied as final copy must
  appear verbatim; numbers, emails and web addresses not found in the user's
  inputs are rejected. One repair round, then a loud failure.
- ``use_llm=False`` yields an empty ``source: "manual"`` skeleton for brochure /
  flyer (never invented copy); carousel / presentation / blog keep their legacy
  fixed template, labelled ``source: "template"``.
- Each plan carries a ``rationale`` and ``decisions`` for the run's audit log.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from string import Template
from typing import Any, Optional

from .types import (BROCHURE_TEMPLATES, CONTACT_KEYS, EVENT_KEYS, FLYER_VARIANTS,
                    NEED_KEYS, PLAN_HINTS)

logger = logging.getLogger("graphics_designer.creative.planner")

_STOP = {
    "the", "a", "an", "and", "or", "of", "for", "to", "with", "in", "on", "at",
    "our", "your", "we", "us", "is", "are", "be", "this", "that", "from", "make",
    "create", "design", "want", "need", "about", "into", "new",
}


def _keywords(brief: str, limit: int = 6) -> list[str]:
    words = re.split(r"[^a-z0-9]+", (brief or "").lower())
    out: list[str] = []
    for w in words:
        if len(w) > 2 and w not in _STOP and w not in out:
            out.append(w)
        if len(out) >= limit:
            break
    return out


def _topic(brief: str, brand_name: str) -> str:
    kws = _keywords(brief, 4)
    if kws:
        return " ".join(kws).title()
    return f"{brand_name} Update"


def _clamp_count(creative_type: str, count: Optional[int]) -> int:
    if creative_type in ("brochure", "flyer"):        # page counts: document_rules
        from . import document_rules

        lo, hi = document_rules.shape_limits(creative_type)["content_pages"]  # after the cover
        if count is None:
            return document_rules.default_content_pages(creative_type)
        return max(lo, min(hi, int(count)))
    hint = PLAN_HINTS.get(creative_type, {})
    default = int(hint.get("default_count", 3))
    if count is None:
        return default
    lo, hi = int(hint.get("min", 1)), int(hint.get("max", 12))
    return max(lo, min(hi, int(count)))


# --------------------------------------------------------------------------- #
# Deterministic fallback plans (always available — no model required)
# --------------------------------------------------------------------------- #

# A rotation of on-brand professional subjects so every carousel slide gets a
# DISTINCT foreground (the brand foundation/palette is shared by Stage 1, which is
# what keeps the set cohesive — "shared style, different subjects"). Kept generic
# enough for any business brand; the LLM path proposes brand-specific subjects.
_SUBJECT_ROTATION = [
    "a confident professional wearing a headset, working at a modern desk, looking at the camera",
    "two colleagues collaborating over a laptop in a bright, modern office",
    "a focused professional reviewing documents at a clean desk",
    "a close-up handshake between two business professionals",
    "a smiling team member on a video call in a tidy workspace",
    "an executive presenting to a small team in a bright meeting room",
    "a professional working thoughtfully on a laptop near a window",
    "a friendly receptionist greeting a client at a modern front desk",
]


def _highlight(headline: str) -> str:
    """The key phrase to accent within a headline (designer hierarchy).

    Prefers a number/percentage (the strongest visual hook), else the last word —
    must be a substring of the headline so the text renderer can colour it."""
    m = re.search(r"\d+\s*%|\$?\d[\d,]*\+?", headline or "")
    if m:
        return m.group(0).strip()
    words = (headline or "").split()
    return words[-1] if words else ""


def _carousel_plan(brief: str, brand_name: str, count: int) -> dict[str, Any]:
    topic = _topic(brief, brand_name)
    kws = _keywords(brief, count) or ["benefit"]
    frames: list[dict[str, Any]] = []
    for i in range(count):
        if i == 0:
            role, headline, body = "hook", topic, f"Why {brand_name} — swipe to see."
        elif i == count - 1:
            role, headline, body = "cta", "Get started", f"Talk to {brand_name} today."
        else:
            kw = kws[(i - 1) % len(kws)].title()
            role, headline, body = "body", kw, f"How {brand_name} delivers {kw.lower()}."
        frames.append({
            "index": i + 1, "role": role, "headline": headline, "body": body,
            "highlight": _highlight(headline),
            # Distinct foreground per slide → a real carousel, not one photo ×N.
            "subject": _SUBJECT_ROTATION[i % len(_SUBJECT_ROTATION)],
            "visual": "brand gradient, single focal subject, generous negative space for text",
        })
    return {"frames": frames}


def _presentation_plan(brief: str, brand_name: str, count: int) -> dict[str, Any]:
    topic = _topic(brief, brand_name)
    kws = _keywords(brief, count) or ["overview", "approach", "results"]
    slides: list[dict[str, Any]] = []
    for i in range(count):
        if i == 0:
            slides.append({"index": 1, "title": topic,
                           "bullets": [f"Presented by {brand_name}"],
                           "notes": f"Title slide for {topic}."})
        elif i == count - 1:
            slides.append({"index": i + 1, "title": "Next steps",
                           "bullets": ["Summary of the proposal", f"Contact {brand_name}", "Q&A"],
                           "notes": "Closing slide — restate the ask."})
        else:
            kw = kws[(i - 1) % len(kws)].title()
            slides.append({"index": i + 1, "title": kw,
                           "bullets": [f"Key point on {kw.lower()}", "Supporting detail",
                                       "Proof / example"],
                           "notes": f"Speak to {kw.lower()} for ~1 minute."})
    return {"slides": slides}


def _blog_plan(brief: str, brand_name: str, count: int) -> dict[str, Any]:
    topic = _topic(brief, brand_name)
    kws = _keywords(brief, max(1, count - 1)) or ["insight"]
    inline = [{
        "caption": kws[i % len(kws)].title(),
        "visual": f"supporting visual illustrating {kws[i % len(kws)]}",
    } for i in range(max(0, count - 1))]
    return {
        "cover": {"title": topic, "subtitle": f"{brand_name} blog",
                  "visual": "wide hero with the article title leading"},
        "inline": inline,
    }


# --------------------------------------------------------------------------- #
# Honest failure — never a placeholder plan dressed as AI output
# --------------------------------------------------------------------------- #

class PlanError(ValueError):
    """The planner could not produce an honest plan. ``str(exc)`` is one plain
    sentence safe to show the user: what failed, that nothing was generated and
    that nothing was spent on images. ``cause`` is a short machine code for logs
    (``no_key`` | ``out_of_credit`` | ``rate_limited`` | ``timeout`` |
    ``upstream`` | ``unavailable`` | ``invalid_output``)."""

    def __init__(self, message: str, *, cause: str = "error") -> None:
        super().__init__(message)
        self.user_message = message
        self.cause = cause


_NOUN = {"brochure": "brochure", "flyer": "flyer", "carousel": "carousel",
         "presentation": "presentation", "blog": "blog visuals"}
_NOTHING_SPENT = "Nothing was generated and no money was spent on images."
_TOO_LONG = ("{label} is too long ({n} characters; the limit is {cap}). Please shorten it "
             "and try again. " + _NOTHING_SPENT)

#: Every failure sentence the planner can show, in one place:
#: reason → (``PlanError.cause`` code for logs, what failed — completes
#: "The <type> plan could not be written because …").
_FAILURES: dict[str, tuple[str, str]] = {
    "unavailable": ("unavailable", "the AI text service is not available on this server"),
    "no_key": ("no_key", "no AI text model is configured (no API key)"),
    "bad_key": ("no_key", "the AI service rejected the API key"),
    "out_of_credit": ("out_of_credit", "the AI service account is out of credit"),
    "rate_limited": ("rate_limited", "the AI service is rate-limiting requests right now — "
                                     "please try again in a minute"),
    "timeout": ("timeout", "the AI service did not answer in time"),
    "outage": ("upstream", "the AI service is having an outage"),
    "upstream": ("upstream", "the AI service returned an error"),
    "structure": ("invalid_output", "the AI's answer did not have the required structure"),
    "invented": ("invalid_output", "the AI kept adding details you did not supply ({shown})"),
    "unplaced_fact": ("invalid_output", "a detail you supplied could not be placed on the page"),
}


def _fail(creative_type: str, reason: str, **detail: str) -> PlanError:
    cause, why = _FAILURES[reason]
    noun = _NOUN.get(creative_type, creative_type)
    return PlanError(f"The {noun} plan could not be written because {why.format(**detail)}. "
                     f"{_NOTHING_SPENT}", cause=cause)


# --------------------------------------------------------------------------- #
# The model call — explicit output budget, JSON mode, typed failure
# --------------------------------------------------------------------------- #

def _max_tokens(creative_type: str, n: int, spec: Optional[dict] = None) -> int:
    """Output-token ceiling for one plan call (the spec's ``budgets``)."""
    b = (spec or load_spec())["budgets"]
    if creative_type == "brochure":
        return b["plan_base_tokens"] + b["plan_per_page_tokens"] * n
    if creative_type == "flyer":
        return b["flyer_tokens"]
    return b["legacy_tokens"]


def _caps(kind: str) -> dict[str, tuple[int, int]]:
    """(min, max) per list and the content-page range for a brochure / flyer —
    read only from ``document_rules.shape_limits`` (the shared list sizes the
    planner, slot editor and API all use). Validators, prompts and repair
    messages all go through here."""
    from . import document_rules

    return document_rules.shape_limits(kind)


def _get_llm(**kwargs: Any):
    """Seam for tests. Lazy import: the package still imports without the app."""
    from app.services.openrouter import get_llm

    return get_llm(**kwargs)


def _status_of(exc: BaseException) -> Optional[int]:
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _classify(creative_type: str, exc: BaseException) -> PlanError:
    status = _status_of(exc)
    name = type(exc).__name__.lower()
    if status == 402:
        return _fail(creative_type, "out_of_credit")
    if status in (401, 403):
        return _fail(creative_type, "bad_key")
    if status == 429:
        return _fail(creative_type, "rate_limited")
    if "timeout" in name:
        return _fail(creative_type, "timeout")
    if status is not None and status >= 500:
        return _fail(creative_type, "outage")
    return _fail(creative_type, "upstream")


def _text_of(msg: Any) -> str:
    content = getattr(msg, "content", msg)
    if isinstance(content, list):
        content = " ".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content or "")


def _invoke(creative_type: str, prompt: str, max_tokens: int, *, step: str = "plan",
            spec: Optional[dict] = None) -> str:
    """One model call. Every failure becomes a :class:`PlanError` (the provider's
    own error text goes to the log, never to the user). ``step`` is ``"plan"``
    (main model slot) or ``"extract"`` (fast slot); its temperature is the spec's."""
    temperature = (spec or load_spec())["temperatures"][step]
    try:
        llm = _get_llm(temperature=temperature, fast=step == "extract", agent_id="a1",
                       max_tokens=max_tokens)
    except ImportError as exc:
        logger.warning("planner: AI text service not importable: %s", exc)
        raise _fail(creative_type, "unavailable") from exc
    except Exception as exc:  # noqa: BLE001 - runtime_config.require raises on a blank key
        logger.warning("planner: no AI text model (%s)", type(exc).__name__)
        raise _fail(creative_type, "no_key") from exc

    # Ask for a JSON object where the provider path supports it; a provider that
    # rejects the parameter outright (400) gets one plain retry.
    bound = None
    try:
        bound = llm.bind(response_format={"type": "json_object"})
    except Exception:  # noqa: BLE001 - a client without .bind just runs plain
        bound = None
    try:
        try:
            return _text_of((bound or llm).invoke(prompt))
        except Exception as exc:  # noqa: BLE001
            if bound is not None and _status_of(exc) == 400:
                logger.info("planner: JSON mode refused (400); retrying without it")
                return _text_of(llm.invoke(prompt))
            raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("planner: model call failed: %s: %s", type(exc).__name__,
                       str(exc)[:300])
        raise _classify(creative_type, exc) from exc


def _parse_json(text: str) -> Optional[dict]:
    """Strict: the answer must be one JSON object (code fences tolerated).
    Linear time on any reply: the fence is removed with plain string
    operations — no pattern that could backtrack over a long whitespace run."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t[3:]
        if t[:4].lower() == "json":
            t = t[4:]
        t = t.strip()
        if t.endswith("```"):
            t = t[:-3].rstrip()
    try:
        data = json.loads(t)
    except ValueError:
        start, end = t.find("{"), t.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(t[start:end + 1])
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- #
# Inputs: facts, intake answers, the user's copy
# --------------------------------------------------------------------------- #

def _s(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _split_parts(value: Any) -> list[str]:
    """``final_copy`` → parts, split on blank lines (a list's items are split too)."""
    items = [value] if isinstance(value, str) else (
        [x for x in value if isinstance(x, str)] if isinstance(value, list) else [])
    parts: list[str] = []
    for item in items:
        parts += [p.strip() for p in re.split(r"\n[ \t\r]{0,64}\n", item) if p.strip()]
    return parts


#: Which intake cap applies to which facts path — the caps themselves are the
#: API's settings (``app.config.Settings``), read through ``runtime_config``.
_CAP_SETTING = {"contact.website": "gd_fact_link_max_chars", "cta.url": "gd_fact_link_max_chars",
                "testimonial.quote": "gd_fact_quote_max_chars"}
_DEFAULT_CAP_SETTING = "gd_fact_line_max_chars"


class FactTooLong(PlanError):
    """A supplied fact is longer than the intake allows. Refused before any
    text processing; ``str(exc)`` is a plain sentence for the user."""


def _fact_cap(path: str) -> Optional[int]:
    try:
        from app.services import runtime_config

        return int(runtime_config.get(_CAP_SETTING.get(path, _DEFAULT_CAP_SETTING)))
    except Exception:  # noqa: BLE001 - standalone package use: the API caps intake
        return None


def _check_fact_lengths(facts: dict) -> None:
    """Raise :class:`FactTooLong` for the first fact over its intake cap."""
    for group, value in facts.items():
        items = value.items() if isinstance(value, dict) else [("", value)]
        for field, text in items:
            if not isinstance(text, str):
                continue
            path = f"{group}.{field}" if field else group
            cap = _fact_cap(path)
            if cap is not None and len(text) > cap:
                labels = load_spec()["fact_labels"]
                label = labels.get(path) or labels.get(group) or path
                raise FactTooLong(_TOO_LONG.format(label=label, n=len(text), cap=cap),
                                  cause="input_too_long")


def clean_facts(facts: Optional[dict]) -> dict:
    """Normalise the user's ``facts`` to the :class:`types.Facts` shape: unknown
    keys and non-string values dropped, ``final_copy`` split into parts on blank
    lines, ``copy_mode`` defaulted to ``"assist"``, a testimonial kept only when
    it has both a quote and an author."""
    facts = facts if isinstance(facts, dict) else {}
    out: dict[str, Any] = {}
    contact = {k: _s(v) for k, v in (facts.get("contact") or {}).items()
               if k in CONTACT_KEYS and _s(v)} if isinstance(facts.get("contact"), dict) else {}
    if contact:
        out["contact"] = contact
    t = facts.get("testimonial") if isinstance(facts.get("testimonial"), dict) else {}
    if _s(t.get("quote")) and _s(t.get("author")):
        out["testimonial"] = {"quote": _s(t["quote"]), "author": _s(t["author"]),
                              "role": _s(t.get("role"))}
    parts = _split_parts(facts.get("final_copy"))
    if parts:
        out["final_copy"] = parts
    out["copy_mode"] = "exact_only" if facts.get("copy_mode") == "exact_only" else "assist"
    ev = facts.get("event") if isinstance(facts.get("event"), dict) else {}
    ev = {k: _s(ev.get(k)) for k in EVENT_KEYS if _s(ev.get(k))}
    if ev:
        out["event"] = ev
    if _s(facts.get("price_line")):
        out["price_line"] = _s(facts["price_line"])
    cta = facts.get("cta") if isinstance(facts.get("cta"), dict) else {}
    cta = {k: _s(cta.get(k)) for k in ("label", "url") if _s(cta.get(k))}
    if cta:
        out["cta"] = cta
    _check_fact_lengths({k: v for k, v in out.items() if k not in ("final_copy", "copy_mode")})
    return out


def _answers_block(answers: Optional[dict], none: str = "") -> str:
    if not isinstance(answers, dict) or not answers:
        return none
    lines = []
    for k, v in list(answers.items())[:20]:
        if isinstance(v, (list, tuple)):
            v = ", ".join(str(x) for x in v)
        if isinstance(v, (str, int, float)) and str(v).strip():
            lines.append(f"- {k}: {str(v).strip()[:300]}")
    return "\n".join(lines) or none


# Spans the user put in quotes in the brief are their copy: "…", “…” or '…'
# (a single quote only counts when it opens after a space/colon/bracket, so
# apostrophes in "firm's" never start a span).
_QUOTED = re.compile(
    r"\"([^\"\n]{3,200})\"|“([^”\n]{3,200})”|(?:^|(?<=[\s(:]))'([^'\n]{3,200})'(?=[\s.,;:!?)]|$)")


def _norm(text: str) -> str:
    t = (text or "").replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    t = t.replace("–", "-").replace("—", "-").replace(" ", " ")
    return re.sub(r"\s+", " ", t).strip()


def _dedup(items: list[str]) -> list[str]:
    out: list[str] = []
    for r in items:
        r = r.strip()
        if r and _norm(r) not in {_norm(x) for x in out}:
            out.append(r)
    return out


def copy_requirements(brief: str, facts: dict) -> list[str]:
    """The user's own words the plan should carry verbatim: spans quoted in the
    brief plus every ``final_copy`` part. A part the model fails to place (after
    one repair) is returned in ``unplaced_copy`` instead of failing the plan."""
    quoted = [next(g for g in m.groups() if g) for m in _QUOTED.finditer(brief or "")]
    return _dedup(quoted + list(facts.get("final_copy", [])))


# Short hard facts. The model never types their values: it writes a {{token}}
# where one belongs and CODE puts the value in, byte for byte.
def fact_tokens(facts: dict) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for k, v in (facts.get("contact") or {}).items():
        tokens[f"contact.{k}"] = v
    for k, v in (facts.get("event") or {}).items():
        tokens[f"event.{k}"] = v
    for k, v in (facts.get("cta") or {}).items():
        tokens[f"cta.{k}"] = v
    if facts.get("price_line"):
        tokens["price_line"] = facts["price_line"]
    return tokens


_TOKEN = re.compile(r"\{\{[ \t]{0,4}([a-z_]{1,32}(?:\.[a-z_]{1,32})?)[ \t]{0,4}\}\}")

# Keys whose strings are not reader-facing copy.
_NON_COPY = {"bg", "template", "initials", "type", "source", "needs", "variant",
             "creative_type", "rationale", "decisions", "grounded", "count", "text_mode",
             "unplaced_copy"}
# Values code stamps from facts — exempt from the exact-only "user's words" test.
_STAMPED = {"contact", "price_line"}


def _copy_strings(node: Any, key: str = "") -> list[str]:
    if key in _NON_COPY:
        return []
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in _copy_strings(v, k)]
    if isinstance(node, list):
        return [s for v in node for s in _copy_strings(v, key)]
    return []


def missing_verbatim(plan: dict, requirements: list[str]) -> list[str]:
    strings = [_norm(s) for s in _copy_strings(plan)]
    return [r for r in requirements if not any(_norm(r) in s for s in strings)]


def _walk_copy(node: Any, fn, key: str = "") -> Any:
    """Rebuild ``node`` with ``fn(key, text)`` applied to every copy string."""
    if key in _NON_COPY:
        return node
    if isinstance(node, str):
        return fn(key, node)
    if isinstance(node, dict):
        return {k: _walk_copy(v, fn, k) for k, v in node.items()}
    if isinstance(node, list):
        return [_walk_copy(v, fn, key) for v in node]
    return node


def _substitute_tokens(body: dict, tokens: dict[str, str], errors: list[str],
                       spec: Optional[dict] = None) -> dict:
    def sub(_key: str, text: str) -> str:
        def one(m: re.Match) -> str:
            name = m.group(1)
            if name not in tokens:
                errors.append(_repair_error(spec or load_spec(), "unknown_token", name))
                return ""
            return tokens[name]
        return _TOKEN.sub(one, text)
    return _walk_copy(body, sub)


# All three are linear-time on any input: every repetition is bounded and a
# match may only START where a run of its characters begins (the lookbehinds),
# so a 100k-character run is scanned once, not once per position.
_NUM = re.compile(r"(?<![\d.,:/])\d{1,20}(?:[.,:/]\d{1,20}){0,8}")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
_DOMAIN = re.compile(r"(?<![\w.-])(?:https?://)?(?:www\.)?[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){0,8}"
                     r"\.[a-z]{2,24}(?:/[^\s,;)]{0,200})?",
                     re.IGNORECASE)


def invented_facts(plan: dict, sources: str) -> list[str]:
    """Numbers, emails and web addresses in the copy that appear nowhere in what
    the user supplied (brief, facts, intake answers, brand name/website)."""
    src = _norm(sources).lower()
    bad: list[str] = []
    for s in _copy_strings(plan):
        for e in _EMAIL.findall(s):
            if e.lower() not in src:
                bad.append(e)
        no_email = _EMAIL.sub(" ", s)
        for d in _DOMAIN.findall(no_email):
            core = re.sub(r"^(?:https?://)?(?:www\.)?", "", d.lower()).rstrip("/.")
            if core and core not in src:
                bad.append(d)
        for n in _NUM.findall(no_email):
            if n.lower() not in src:
                bad.append(n)
    return _dedup(bad)


def _sources(brief: str, facts: dict, answers: Optional[dict], brand_name: str,
             brand_website: str) -> str:
    return " \n ".join([brief or "", json.dumps(facts, ensure_ascii=False),
                        _answers_block(answers), brand_name or "", brand_website or ""])


def _stamped_contact(facts: dict, brand_website: str) -> dict:
    contact = dict(facts.get("contact") or {})
    if not contact.get("website") and brand_website:
        contact["website"] = brand_website
    return contact


# --------------------------------------------------------------------------- #
# needs — what the piece would use but the user has not given ({key, label})
# --------------------------------------------------------------------------- #

def _supplied(key: str, facts: dict, contact: dict) -> bool:
    if key.startswith("contact."):
        return bool(contact.get(key.split(".", 1)[1]))
    if key == "testimonial":
        return bool(facts.get("testimonial"))
    if key == "final_copy":
        return bool(facts.get("final_copy"))
    if key == "price_line":
        return bool(facts.get("price_line"))
    group, _, field = key.partition(".")
    return bool((facts.get(group) or {}).get(field))


def _need(key: str, label: str) -> dict:
    return {"key": key, "label": label}


def _fact_need(key: str) -> dict:
    return _need(key, load_spec()["fact_labels"].get(key, key))


def _contact_needs(contact: dict) -> list[dict]:
    if contact:
        return []
    return [_fact_need(k) for k in ("contact.phone", "contact.email", "contact.website")]


def _needs_field(data: dict, errors: list[str]) -> list[dict]:
    """The model's ``needs``: a list of ``{key, label}``; entries with an unknown
    key are dropped (the UI could not ask for them)."""
    allowed = need_keys(load_spec())
    v = data.get("needs", [])
    if not isinstance(v, list):
        errors.append("needs must be a list of {key, label} objects")
        return []
    out = []
    for item in v:
        if (isinstance(item, dict) and item.get("key") in allowed
                and isinstance(item.get("label"), str) and item["label"].strip()):
            out.append(_need(item["key"], item["label"].strip()[:80]))
    return out


def _merge_needs(code: list[dict], model: list[dict], facts: dict, contact: dict) -> list[dict]:
    out: list[dict] = []
    for n in code + model:
        if n["key"] not in {x["key"] for x in out} and not _supplied(n["key"], facts, contact):
            out.append(n)
    return out[:8]


# --------------------------------------------------------------------------- #
# Strict validation (types, counts, templates) — errors feed the repair prompt
# --------------------------------------------------------------------------- #

def _str_field(obj: dict, key: str, path: str, errors: list[str], *, required: bool) -> str:
    v = obj.get(key, "")
    if v is None:
        v = ""
    if not isinstance(v, str):
        errors.append(f"{path}.{key} must be a string")
        return ""
    v = v.strip()
    if required and not v:
        errors.append(f"{path}.{key} must not be empty")
    return v


def _str_list(obj: dict, key: str, path: str, errors: list[str], *, lo: int, hi: int) -> list[str]:
    v = obj.get(key, [])
    if isinstance(v, str):
        errors.append(f"{path}.{key} must be a list of strings, not a single string")
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        errors.append(f"{path}.{key} must be a list of non-empty strings")
        return []
    if not lo <= len(v) <= hi:
        errors.append(f"{path}.{key} must have {lo}-{hi} items (has {len(v)})")
    return [x.strip() for x in v[:hi]]


def _initials(title: str) -> str:
    return "".join(w[0] for w in title.split()[:2]).upper()


def validate_brochure(data: dict, *, n: int, facts: dict, brand_website: str) -> tuple[dict, list[str]]:
    """``(clean plan body, errors)`` — structure and types only. Anything outside
    the contract is dropped; contact and testimonial are stamped from ``facts``."""
    errors: list[str] = []
    caps = _caps("brochure")
    cover_in = data.get("cover")
    if not isinstance(cover_in, dict):
        errors.append("cover must be an object")
        cover_in = {}
    cover = {"title": _str_field(cover_in, "title", "cover", errors, required=True),
             "highlight": _str_field(cover_in, "highlight", "cover", errors, required=False),
             "subtitle": _str_field(cover_in, "subtitle", "cover", errors, required=False),
             "bg": _str_field(cover_in, "bg", "cover", errors, required=False)}

    pages_in = data.get("pages")
    if not isinstance(pages_in, list):
        errors.append("pages must be a list")
        pages_in = []
    if len(pages_in) != n:
        errors.append(f"pages must have exactly {n} entries (has {len(pages_in)})")
    testimonial = facts.get("testimonial")
    contact = _stamped_contact(facts, brand_website)
    pages: list[dict] = []
    for i, pg in enumerate(pages_in[:caps["content_pages"][1]]):
        path = f"pages[{i}]"
        if not isinstance(pg, dict):
            errors.append(f"{path} must be an object")
            continue
        tpl = pg.get("template")
        if tpl not in BROCHURE_TEMPLATES:
            errors.append(f"{path}.template must be one of {', '.join(BROCHURE_TEMPLATES)}")
            continue
        bg = _str_field(pg, "bg", path, errors, required=False)
        if tpl == "testimonial":
            if not testimonial:
                errors.append(f"{path}: no testimonial was supplied, so there must be no "
                              "testimonial page — use another template and add "
                              '{"key":"testimonial","label":"Client testimonial"} to needs')
                continue
            pages.append({"template": "testimonial", "quote": testimonial["quote"],
                          "author": testimonial["author"], "role": testimonial.get("role", ""),
                          "bg": bg})
            continue
        out = {"template": tpl,
               "heading": _str_field(pg, "heading", path, errors, required=True),
               "highlight": _str_field(pg, "highlight", path, errors, required=False),
               "bg": bg}
        if tpl == "card_grid":
            cards_in = pg.get("cards")
            lo_c, hi_c = caps["cards"]
            if not isinstance(cards_in, list) or not lo_c <= len(cards_in) <= hi_c:
                errors.append(f"{path}.cards must be a list of {lo_c}-{hi_c} cards")
                cards_in = cards_in if isinstance(cards_in, list) else []
            cards = []
            for j, c in enumerate(cards_in[:hi_c]):
                cpath = f"{path}.cards[{j}]"
                if not isinstance(c, dict):
                    errors.append(f"{cpath} must be an object")
                    continue
                ctitle = _str_field(c, "title", cpath, errors, required=True)
                ini = _str_field(c, "initials", cpath, errors,
                                 required=False)[:load_spec()["limits"]["max_initials"]]
                cards.append({"title": ctitle,
                              "bullets": _str_list(c, "bullets", cpath, errors,
                                                   lo=caps["card_bullets"][0],
                                                   hi=caps["card_bullets"][1]),
                              "initials": ini or _initials(ctitle)})
            out["cards"] = cards
        elif tpl == "steps":
            steps_in = pg.get("steps")
            lo_s, hi_s = caps["steps"]
            if not isinstance(steps_in, list) or not lo_s <= len(steps_in) <= hi_s:
                errors.append(f"{path}.steps must be a list of {lo_s}-{hi_s} steps")
                steps_in = steps_in if isinstance(steps_in, list) else []
            steps = []
            for j, st in enumerate(steps_in[:hi_s]):
                spath = f"{path}.steps[{j}]"
                if not isinstance(st, dict):
                    errors.append(f"{spath} must be an object")
                    continue
                steps.append({"title": _str_field(st, "title", spath, errors, required=True),
                              "desc": _str_field(st, "desc", spath, errors, required=False)})
            out["steps"] = steps
        else:  # cta_contact
            out["body"] = _str_field(pg, "body", path, errors, required=False)
            out["contact"] = dict(contact)
        pages.append(out)

    templates = [p["template"] for p in pages]
    if templates.count("cta_contact") != 1 or (templates and templates[-1] != "cta_contact"):
        errors.append("there must be exactly one cta_contact page and it must be the last page")
    if templates.count("testimonial") > 1:
        errors.append("at most one testimonial page")
    if testimonial and "testimonial" not in templates:
        errors.append("a testimonial was supplied — include exactly one testimonial page")
    needs = _merge_needs(_contact_needs(contact), _needs_field(data, errors), facts, contact)
    return {"cover": cover, "pages": pages, "needs": needs}, errors


def validate_flyer(data: dict, *, facts: dict, brand_website: str,
                   flyer_kind: Optional[str] = None) -> tuple[dict, list[str]]:
    """``(clean flyer body, errors)``. Event details, price line, CTA and contact
    are placed by code from ``facts``; the model's own versions are dropped.
    ``flyer_kind`` (the kind the user chose) is the variant, whatever the
    model answered — the user's choice is not the model's to override."""
    errors: list[str] = []
    spec, caps = load_spec(), _caps("flyer")
    ev_labels, aliases = spec["event_detail_labels"], set(spec["event_detail_aliases"])
    max_details = caps["flyer_details"][1]
    variant = flyer_kind if flyer_kind in FLYER_VARIANTS else data.get("variant")
    if variant not in FLYER_VARIANTS:
        errors.append(f"variant must be one of {', '.join(FLYER_VARIANTS)}")
        variant = "service"
    details_in = data.get("details", [])
    if not isinstance(details_in, list) or len(details_in) > max_details:
        errors.append(f"details must be a list of at most {max_details} {{label, value}} objects")
        details_in = details_in if isinstance(details_in, list) else []
    event = facts.get("event") or {}
    details = [{"label": ev_labels[k], "value": v} for k, v in event.items()]
    for j, d in enumerate(details_in[:max_details]):
        if not isinstance(d, dict):
            errors.append(f"details[{j}] must be an object")
            continue
        label = _str_field(d, "label", f"details[{j}]", errors, required=True)
        value = _str_field(d, "value", f"details[{j}]", errors, required=True)
        if event and label.lower() in aliases:
            continue  # the event facts above are the user's, byte for byte
        details.append({"label": label, "value": value})
    cta_in = data.get("cta") if isinstance(data.get("cta"), dict) else {}
    fcta = facts.get("cta") or {}
    contact = _stamped_contact(facts, brand_website)
    bullets = data.get("bullets")
    body = {
        "variant": variant,
        "headline": _str_field(data, "headline", "flyer", errors, required=True),
        "highlight": _str_field(data, "highlight", "flyer", errors, required=False),
        "subhead": _str_field(data, "subhead", "flyer", errors, required=False),
        "details": details[:max_details],
        "bullets": [] if bullets in (None, []) else _str_list(
            data, "bullets", "flyer", errors, lo=caps["flyer_bullets"][0],
            hi=caps["flyer_bullets"][1]),
        "price_line": facts.get("price_line", ""),
        "cta": {"label": fcta.get("label")
                or _str_field(cta_in, "label", "cta", errors, required=False),
                "url": fcta.get("url", "")},
        "contact": contact,
        "bg": _str_field(data, "bg", "flyer", errors, required=False),
    }
    code_needs = _contact_needs(contact)
    if variant == "event":
        code_needs += [_fact_need("event.date"), _fact_need("event.time")]
    body["needs"] = _merge_needs(code_needs, _needs_field(data, errors), facts, contact)
    return body, errors


# --------------------------------------------------------------------------- #
# Code-placed facts: default slots when the model left no {{token}} for one
# --------------------------------------------------------------------------- #

def _append(text: str, extra: str, sep: str = " · ") -> str:
    return f"{text}{sep}{extra}" if text else extra


def _place_brochure_facts(body: dict, facts: dict) -> None:
    """Every short hard fact ends up on the page: the cover subtitle carries any
    event detail / price line the model left no room for; the closing page takes
    the CTA label as its heading and the CTA url at the end of its body."""
    strings = [_norm(s) for s in _copy_strings(body)]

    def present(v: str) -> bool:
        return any(_norm(v) in s for s in strings)

    cover = body["cover"]
    for v in list((facts.get("event") or {}).values()) + (
            [facts["price_line"]] if facts.get("price_line") else []):
        if not present(v):
            cover["subtitle"] = _append(cover["subtitle"], v)
    cta = facts.get("cta") or {}
    closing = next((p for p in body["pages"] if p["template"] == "cta_contact"), None)
    if closing is not None:
        if cta.get("label") and not present(cta["label"]):
            closing["heading"] = cta["label"]
        if cta.get("url") and not present(cta["url"]):
            closing["body"] = _append(closing.get("body", ""), cta["url"], " ")


def _fix_highlights(body: dict) -> None:
    """A highlight must be a phrase copied from its own line, else ""."""
    def fix(node: dict, field: str) -> None:
        if node.get("highlight") and node["highlight"] not in node.get(field, ""):
            node["highlight"] = ""
    if "cover" in body:
        fix(body["cover"], "title")
        for p in body["pages"]:
            if "heading" in p:
                fix(p, "heading")
    else:
        fix(body, "headline")


def _hard_facts(creative_type: str, facts: dict, contact: dict) -> list[str]:
    vals = list(fact_tokens(facts).values()) + list(contact.values())
    t = facts.get("testimonial")
    if t:
        vals += [t["quote"], t["author"]]
    return _dedup(vals)


# --------------------------------------------------------------------------- #
# exact_only — every text slot must be the user's own words
# --------------------------------------------------------------------------- #

def _users_words_only(text: str, pool: list[str], hard: list[str]) -> bool:
    """True when ``text`` is made only of the user's words: code-placed fact
    values are taken out first (they may be appended to a slot), and every
    remaining " · "-separated piece must be copied from a supplied part."""
    rest = text
    for v in hard:
        rest = rest.replace(v, " · ")
    pieces = [p for p in (_norm(x) for x in rest.split("·")) if p]
    return all(any(piece in p for p in pool) for piece in pieces)


def _exact_violations(body: dict, allowed: list[str], hard: list[str]) -> list[str]:
    pool = [_norm(a) for a in allowed]
    bad: list[str] = []

    def check(key: str, text: str) -> str:
        if key not in _STAMPED and text.strip() and not _users_words_only(text, pool, hard):
            bad.append(text)
        return text
    _walk_copy(body, check)
    return bad


def _blank_violations(body: dict, allowed: list[str], hard: list[str]) -> dict:
    """Clear every slot holding words the user did not supply, keeping any
    code-placed fact values that were in it."""
    pool = [_norm(a) for a in allowed]

    def blank(key: str, text: str) -> str:
        if key in _STAMPED or not text.strip() or _users_words_only(text, pool, hard):
            return text
        return " · ".join(v for v in hard if v in text)
    return _walk_copy(body, blank)


# --------------------------------------------------------------------------- #
# The document spec — what each piece needs, how to ask, prompts, messages
# --------------------------------------------------------------------------- #
#
# All of it is DATA in ``creative/document_spec.json``. An override of the same
# shape (any subset) may be set in runtime config as ``gd_document_spec`` (a JSON
# string). Merge rule: objects merge key by key; lists and plain values in the
# override REPLACE the file's value whole. The merged result must pass
# :func:`validate_spec`; a failing override is refused with an error log naming
# every problem and the shipped file is used. The shipped file itself must pass
# — a broken file is a bug and fails loudly at load.

_SPEC_FILE = Path(__file__).with_name("document_spec.json")

#: The grounding threshold may not go below this. Below one half, a line could be
#: mostly words the user never said and still pass — the no-invention rule would
#: be off in all but name. This is a safety bound, deliberately not in the spec.
GROUNDING_THRESHOLD_FLOOR = 0.5

_ROLES = ("page_count", "flyer_kind")
_SPLITS = ("line", "list")
_QUESTION_KINDS = ("line", "list", "choice")
_PROMPT_KEYS = ("extract", "extract_variant_line", "brochure", "brochure_templates",
                "testimonial_supplied", "testimonial_absent", "flyer", "flyer_kind_fixed",
                "rules", "token_example", "copy_assist", "copy_exact", "facts_token_line",
                "facts_testimonial_line", "none", "repair")
_REPAIR_KEYS = ("not_json", "invented", "unsupported", "unsupported_heading",
                "missing_verbatim", "exact_only", "unknown_token", "duplicate",
                "duplicate_heading", "step_not_user", "step_order", "unused_material")
_MESSAGE_KEYS = ("rationale_exact", "rationale_manual", "rationale_template", "rationale_llm",
                 "rationale_grounded", "rationale_ungrounded", "decision_strategy",
                 "not_enough_material", "manual_need")
_PIECES = ("brochure",) + tuple(f"flyer.{v}" for v in FLYER_VARIANTS)
_FALLBACK_KEYS = ("card_grid", "steps", "cta_contact", "cta_label")


def _deep_merge(base: Any, over: Any) -> Any:
    """Objects merge key by key; anything else in ``over`` replaces ``base``."""
    if isinstance(base, dict) and isinstance(over, dict):
        return {**base, **{k: _deep_merge(base.get(k), v) for k, v in over.items()}}
    return over


def _is_int(v: Any, lo: int = 1) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= lo


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _str_list_ok(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, str) and x.strip() for x in v)


def _template_ok(text: Any, allowed: Optional[set] = None) -> Optional[str]:
    """``None`` when ``text`` is a valid ``${name}`` template (names ⊆ ``allowed``)."""
    if not isinstance(text, str):
        return "is not text"
    try:
        names = {m.group("named") or m.group("braced")
                 for m in Template.pattern.finditer(text) if not m.group("escaped")}
    except Exception:  # noqa: BLE001
        return "is not a valid template"
    if any(m.group("invalid") is not None for m in Template.pattern.finditer(text)):
        return "has a stray '$'"
    names.discard(None)
    if allowed is not None and not names <= allowed:
        return f"uses unknown placeholders {sorted(names - allowed)}"
    return None


def validate_spec(spec: Any) -> list[str]:
    """Every problem with a document spec, as plain sentences (``[]`` = valid).
    Pure — no I/O — so an admin save path can refuse a bad override up front."""
    errs: list[str] = []
    if not isinstance(spec, dict):
        return ["the spec must be a JSON object"]

    def section(name: str, kind: type = dict) -> Any:
        val = spec.get(name)
        if not isinstance(val, kind):
            errs.append(f"'{name}' must be {'an object' if kind is dict else 'a list'}")
            return kind()
        return val

    limits = section("limits")
    for k in ("max_questions", "max_question_rounds", "max_repair_errors", "max_initials"):
        if not _is_int(limits.get(k)):
            errs.append(f"limits.{k} must be a whole number of at least 1")
    budgets = section("budgets")
    for k in ("extract_tokens", "plan_base_tokens", "plan_per_page_tokens", "flyer_tokens",
              "legacy_tokens", "repair_echo_chars"):
        if not _is_int(budgets.get(k)):
            errs.append(f"budgets.{k} must be a whole number of at least 1")
    temps = section("temperatures")
    for k in ("extract", "plan"):
        if not (_is_num(temps.get(k)) and 0 <= temps[k] <= 2):
            errs.append(f"temperatures.{k} must be a number from 0 to 2")

    g = section("grounding")
    t = g.get("threshold")
    if not (_is_num(t) and GROUNDING_THRESHOLD_FLOOR <= t <= 1):
        errs.append(f"grounding.threshold must be a number from {GROUNDING_THRESHOLD_FLOOR} to 1 "
                    f"(lower would let invented lines pass)")
    for k, lo in (("min_word_length", 1), ("stem_length", 3), ("min_snippet_length", 1)):
        if not _is_int(g.get(k), lo):
            errs.append(f"grounding.{k} must be a whole number of at least {lo}")
    if not _str_list_ok(g.get("ignore_words")):
        errs.append("grounding.ignore_words must be a list of words")
    dup = g.get("duplicate_similarity")
    if not (_is_num(dup) and GROUNDING_THRESHOLD_FLOOR <= dup <= 1):
        errs.append(f"grounding.duplicate_similarity must be a number from "
                    f"{GROUNDING_THRESHOLD_FLOOR} to 1")

    st = section("structural")
    for k in ("headings", "cta_labels"):
        if not _str_list_ok(st.get(k)):
            errs.append(f"structural.{k} must be a non-empty list of text")
    fb = st.get("fallbacks") if isinstance(st.get("fallbacks"), dict) else {}
    for k in _FALLBACK_KEYS:
        if not (isinstance(fb.get(k), str) and fb[k].strip()):
            errs.append(f"structural.fallbacks.{k} must be text")

    kinds = section("material_kinds")
    if not kinds or not all(isinstance(v, str) for v in kinds.values()):
        errs.append("material_kinds must map each kind to a description")
    bm = section("brand_material")
    for k, fields in bm.items():
        if k.startswith("_"):
            continue
        if k not in kinds or not (isinstance(fields, list) and all(isinstance(x, str) for x in fields)):
            errs.append(f"brand_material.{k} must map a material kind to a list of field names")
    cov = spec.get("coverage_kinds")
    if not (isinstance(cov, list) and all(k in kinds for k in cov)):
        errs.append("coverage_kinds must list material kinds")
    rc = section("required_copy")
    if not (isinstance(rc.get("description"), str) and rc["description"].strip()):
        errs.append("required_copy.description must be text")
    for p in section("promotable_facts", list):
        if p not in _FACT_PATHS:
            errs.append(f"promotable_facts: '{p}' is not a facts path")
    labels = section("fact_labels")
    for p in _FACT_PATHS:
        if not isinstance(labels.get(p), str):
            errs.append(f"fact_labels.{p} is missing")
    ev_labels = section("event_detail_labels")
    for k in EVENT_KEYS:
        if not isinstance(ev_labels.get(k), str):
            errs.append(f"event_detail_labels.{k} is missing")
    if not _str_list_ok(spec.get("event_detail_aliases")):
        errs.append("event_detail_aliases must be a non-empty list of text")

    answers = section("answer_keys")
    roles = []
    for key, rule in answers.items():
        if not isinstance(rule, dict):
            errs.append(f"answer_keys.{key} must be an object")
            continue
        if "role" in rule:
            if rule["role"] not in _ROLES:
                errs.append(f"answer_keys.{key}.role must be one of {', '.join(_ROLES)}")
            roles.append(rule["role"])
            if "overflow_to" in rule and rule["overflow_to"] not in answers:
                errs.append(f"answer_keys.{key}.overflow_to names an unknown answer key")
        elif rule.get("material") not in kinds:
            errs.append(f"answer_keys.{key}.material must be one of the material kinds")
        elif rule.get("split") not in _SPLITS:
            errs.append(f"answer_keys.{key}.split must be one of {', '.join(_SPLITS)}")
    for role in _ROLES:
        if roles.count(role) != 1:
            errs.append(f"answer_keys must have exactly one key with role '{role}'")
    keys_ok = set(NEED_KEYS) | set(answers)

    def question_ok(q: Any, where: str) -> None:
        if not isinstance(q, dict):
            errs.append(f"{where} must be an object")
            return
        for k in ("key", "question", "why", "example", "label"):
            if not (isinstance(q.get(k), str) and q[k].strip()):
                errs.append(f"{where}.{k} must be text")
        if q.get("kind") not in _QUESTION_KINDS:
            errs.append(f"{where}.kind must be one of {', '.join(_QUESTION_KINDS)}")
        if q.get("kind") == "choice":
            ch = q.get("choices")
            if not (isinstance(ch, list) and ch and all(isinstance(c, dict) and
                                                        isinstance(c.get("value"), str) for c in ch)):
                errs.append(f"{where}.choices must list {{value, label}} options")

    fkq = spec.get("flyer_kind_question")
    question_ok(fkq, "flyer_kind_question")
    if isinstance(fkq, dict) and isinstance(fkq.get("choices"), list):
        if {c.get("value") for c in fkq["choices"] if isinstance(c, dict)} - set(FLYER_VARIANTS):
            errs.append("flyer_kind_question.choices may only offer the flyer kinds")
    pcq = spec.get("page_count_question")
    question_ok(pcq, "page_count_question")
    for k in ("question", "example"):
        why = _template_ok((pcq or {}).get(k), {"requested", "supported"})
        if why:
            errs.append(f"page_count_question.{k} {why}")

    pieces = section("pieces")
    for name in _PIECES:
        piece = pieces.get(name)
        if not isinstance(piece, dict) or not isinstance(piece.get("requirements"), list):
            errs.append(f"pieces.{name}.requirements must be a list")
            continue
        req_keys = []
        for i, req in enumerate(piece["requirements"]):
            where = f"pieces.{name}.requirements[{i}]"
            question_ok(req, where)
            if not isinstance(req, dict):
                continue
            req_keys.append(req.get("key"))
            if req.get("key") not in keys_ok:
                errs.append(f"{where}.key '{req.get('key')}' is neither a facts path nor an answer key")
            mat = req.get("material")
            for m in ([mat] if isinstance(mat, str) else mat or []):
                if m not in kinds:
                    errs.append(f"{where}.material '{m}' is not a material kind")
            for f in req.get("facts", []):
                if f not in _FACT_PATHS and f != "brand:website":
                    errs.append(f"{where}.facts '{f}' is not a facts path")
            if not mat and not req.get("facts") and not req.get("model_judged"):
                errs.append(f"{where} must be met by material, facts or model_judged")
            for k in ("min_items", "minimal_min_items"):
                if k in req and not _is_int(req[k]):
                    errs.append(f"{where}.{k} must be a whole number of at least 1")
        for src, per_page in (piece.get("capacity") or {}).items():
            kind, _, ref = src.partition(":")
            if not ((kind == "material" and ref in kinds) or (kind == "facts" and ref)):
                errs.append(f"pieces.{name}.capacity '{src}' must be material:<kind> or facts:<name>")
            if not _is_int(per_page):
                errs.append(f"pieces.{name}.capacity '{src}' must be a whole number of at least 1")
        cap_req = piece.get("capacity_requirement")
        if cap_req is not None and cap_req not in req_keys:
            errs.append(f"pieces.{name}.capacity_requirement names no requirement of this piece")

    msgs = section("messages")
    for k in _MESSAGE_KEYS:
        why = _template_ok(msgs.get(k))
        if why:
            errs.append(f"messages.{k} {why}")
    prompts = section("prompts")
    for k in _PROMPT_KEYS:
        why = _template_ok(prompts.get(k))
        if why:
            errs.append(f"prompts.{k} {why}")
    rep = prompts.get("repair_errors") if isinstance(prompts.get("repair_errors"), dict) else {}
    for k in _REPAIR_KEYS:
        why = _template_ok(rep.get(k), {"value"})
        if why:
            errs.append(f"prompts.repair_errors.{k} {why}")
    shapes = prompts.get("output_shapes") if isinstance(prompts.get("output_shapes"), dict) else {}
    for k in ("slot", "need", "brochure", "flyer"):
        if not isinstance(shapes.get(k), dict):
            errs.append(f"prompts.output_shapes.{k} must be an object")
    return errs


#: Sections read elsewhere that a runtime override must not touch (list sizes
#: are owned by ``document_rules`` and validated at its import).
_NOT_OVERRIDABLE = ("shapes", "version")

_SPEC_LOCK = threading.Lock()
_SPEC_CACHE: dict[str, Any] = {}     # {"base": spec, "override_raw": str, "merged": spec}


def _spec_override_raw() -> str:
    """The ``gd_document_spec`` override text from runtime config, or ``""``."""
    try:
        from app.services import runtime_config

        raw = runtime_config.get("gd_document_spec")
    except Exception:  # noqa: BLE001 - no app / no config → the file alone
        return ""
    if isinstance(raw, dict):
        return json.dumps(raw, sort_keys=True)
    return raw if isinstance(raw, str) else ""


def _base_spec() -> dict:
    if "base" not in _SPEC_CACHE:
        base = json.loads(_SPEC_FILE.read_text(encoding="utf-8"))
        problems = validate_spec(base)
        if problems:  # a shipped spec that does not validate is a bug, not a fallback
            raise RuntimeError("creative/document_spec.json is invalid: " + "; ".join(problems))
        _SPEC_CACHE["base"] = base
    return _SPEC_CACHE["base"]


def load_spec() -> dict:
    """The effective spec, cached; re-merged only when the override text changes.
    A refused override is logged at ERROR with every problem, every time it
    changes — never silently."""
    raw = _spec_override_raw()
    with _SPEC_LOCK:
        base = _base_spec()
        if _SPEC_CACHE.get("override_raw") == raw and "merged" in _SPEC_CACHE:
            return _SPEC_CACHE["merged"]
        merged = base
        if raw:
            try:
                over = json.loads(raw)
                problems = (["the override must be a JSON object"] if not isinstance(over, dict)
                            else [f"'{k}' cannot be overridden at runtime" for k in over
                                  if k in _NOT_OVERRIDABLE]
                            + validate_spec(_deep_merge(base, over)))
            except ValueError as exc:
                problems = [f"the override is not valid JSON ({exc.msg})"]
            if problems:
                logger.error("gd_document_spec override REFUSED — using the shipped spec. "
                             "Problems: %s", "; ".join(problems))
            else:
                merged = _deep_merge(base, over)
        _SPEC_CACHE.update(override_raw=raw, merged=merged)
        return merged


def _render(template: str, **values: Any) -> str:
    """Fill a spec ``${name}`` template (missing names raise: a bug, not copy)."""
    return Template(template).substitute(**{k: ("" if v is None else v) for k, v in values.items()})


def event_detail_labels() -> dict[str, str]:
    """Flyer detail labels for the event facts (``date`` → "Date"…), from the spec."""
    return dict(load_spec()["event_detail_labels"])


def event_detail_aliases() -> set[str]:
    """Detail labels that mean an event fact (a model detail with one is dropped)."""
    return set(load_spec()["event_detail_aliases"])


def _piece_key(creative_type: str, variant: Optional[str]) -> str:
    return creative_type if creative_type != "flyer" else f"flyer.{variant}"


def need_keys(spec: dict) -> set[str]:
    """Keys a ``Need`` / ``Question`` may carry: contract facts paths + answer keys."""
    return set(NEED_KEYS) | set(spec["answer_keys"])


# --------------------------------------------------------------------------- #
# Answers to the planner's questions
# --------------------------------------------------------------------------- #
#
# The user answers ``NeedsInput.questions`` with a dict ``{key: text}``. A key is
# either a facts path (``event.date``, ``cta.url``, ``contact.phone``, …) —
# merged into ``facts`` and placed by code like any fact — or an answer key from
# the spec (``answer_keys``) whose text becomes grounded material directly.

_FACT_PATHS = {f"contact.{k}" for k in CONTACT_KEYS} | {f"event.{k}" for k in EVENT_KEYS} | {
    "cta.label", "cta.url", "price_line"}


def _answer_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "\n".join(str(v) for v in value if str(v).strip())
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def split_answers(answers: Optional[dict], spec: Optional[dict] = None) -> tuple[dict, dict]:
    """``(facts_patch, answer_texts)`` from the user's answers. ``facts_patch`` is
    nested like ``types.Facts``; ``answer_texts`` holds the spec's answer keys.
    Any other key (intake answers) is left alone."""
    keys = (spec or load_spec())["answer_keys"]
    patch: dict[str, Any] = {}
    texts: dict[str, str] = {}
    for key, value in (answers or {}).items():
        text = _answer_text(value)
        if not text:
            continue
        if key in _FACT_PATHS:
            group, _, field = key.partition(".")
            if field:
                patch.setdefault(group, {})[field] = text
            else:
                patch[group] = text
        elif key in keys:
            texts[key] = text
    _check_fact_lengths(patch)
    return patch, texts


def apply_facts_patch(facts: Optional[dict], patch: dict) -> dict:
    """``facts`` with ``patch`` merged in (an answer overrides an older value)."""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (facts or {}).items()}
    for key, value in patch.items():
        out[key] = {**(out.get(key) or {}), **value} if isinstance(value, dict) else value
    return out


def _lines(text: str) -> list[str]:
    out = []
    for ln in re.split(r"[\n;]+", text or ""):
        ln = re.sub(r"^\s*(?:[-*•·]|\d+[.)])\s*", "", ln).strip()
        if ln:
            out.append(ln)
    return out


def _role_answer(spec: dict, texts: dict, role: str) -> str:
    key = next((k for k, v in spec["answer_keys"].items() if v.get("role") == role), None)
    return texts.get(key, "") if key else ""


def _requested_count(count: Optional[int], spec: dict, texts: dict
                     ) -> tuple[Optional[int], Optional[str]]:
    """A page-count answer wins; a non-numeric one is more points."""
    pc = _role_answer(spec, texts, "page_count")
    m = re.search(r"\d+", pc)
    if m:
        return int(m.group(0)), None
    return count, (pc or None)


def _flyer_kind_from(spec: dict, text: str) -> Optional[str]:
    """Match an answer against the spec's flyer-kind choices (value or label)."""
    t = _norm(text).lower()
    for choice in spec["flyer_kind_question"].get("choices", []):
        if t in (_norm(choice["value"]).lower(), _norm(choice.get("label", "")).lower()) or \
                _norm(choice["value"]).lower() in t:
            return choice["value"] if choice["value"] in FLYER_VARIANTS else None
    return None


# --------------------------------------------------------------------------- #
# Grounding — every agent-written content line must come from the user
# --------------------------------------------------------------------------- #

def _content_words(text: str, gspec: dict) -> list[str]:
    ignore = set(gspec["ignore_words"])
    words = re.findall(r"[a-z0-9]+(?:'[a-z]+)?", (text or "").lower())
    return [w for w in words if len(w) >= gspec["min_word_length"] and w not in ignore]


def overlap(text: str, source: str, gspec: dict) -> float:
    """Share of ``text``'s content words found in ``source`` (1.0 when none);
    the matching rule is the spec's ``grounding`` section."""
    words = _content_words(text, gspec)
    if not words:
        return 1.0
    k = gspec["stem_length"]
    pool = set(re.findall(r"[a-z0-9]+", source.lower()))
    stems = {w[:k] for w in pool if len(w) >= k}
    return sum(w in pool or (len(w) >= k and w[:k] in stems) for w in words) / len(words)


class _Grounding:
    """What a slot may draw on: the validated material (by id), the raw inputs
    (brief, answers, facts, brand facts) and the spec's neutral headings."""

    def __init__(self, inputs: str, material: list[dict], copy_reqs: list[str],
                 brand_name: str, exact: bool, spec: dict) -> None:
        self.inputs = _norm(inputs).lower()
        self.by_id = {m["id"]: m["text"] for m in material}
        self.kind = {m["id"]: m["kind"] for m in material}
        self.order = {m["id"]: i for i, m in enumerate(material)}
        self.material = material
        self.used: set[str] = set()
        self.brand = brand_name or ""
        self.exact = exact
        self.g = spec["grounding"]
        st = spec["structural"]
        self.neutral = {_norm(h).lower() for h in st["headings"] + st["cta_labels"]}
        self.fallbacks = st["fallbacks"]

    def first(self, kinds: tuple[str, ...]) -> str:
        return next((m["text"] for m in self.material if m["kind"] in kinds), "")

    def note(self, sources: Any) -> None:
        """Record the material ids a KEPT line cites (for the coverage check)."""
        for s in sources if isinstance(sources, list) else []:
            if isinstance(s, str) and s in self.by_id:
                self.used.add(s)

    def unused(self, body: dict, kinds: set[str]) -> list[dict]:
        """The user's own material of ``kinds`` that no kept line restates —
        neither cited by id nor present word for word."""
        strings = [_norm(x).lower() for x in _copy_strings(body)]
        return [m for m in self.material
                if m.get("origin", "user") == "user" and m["kind"] in kinds
                and m["id"] not in self.used
                and not any(_norm(m["text"]).lower() in x for x in strings)]

    def supported(self, text: str, sources: Any) -> bool:
        if self.exact or not (text or "").strip():
            return True
        plain = _norm(_TOKEN.sub(" ", text)).lower().strip(" .,:;!-")
        if not plain or plain in self.inputs:
            return True
        if not _content_words(plain, self.g):
            return False   # nothing to trace — junk like "a-a-a" is not "fully supported"
        cited: list[str] = []
        for s in sources if isinstance(sources, list) else []:
            if not isinstance(s, str):
                continue
            if s in self.by_id:
                cited.append(self.by_id[s])
            elif len(_norm(s)) >= self.g["min_snippet_length"] and _norm(s).lower() in self.inputs:
                cited.append(s)
        if not cited:
            return False
        return overlap(plain, " ".join(cited) + " " + self.brand, self.g) >= self.g["threshold"]

    def heading_ok(self, text: str, sources: Any) -> bool:
        """A heading / CTA label carries no claim: it is one of the spec's neutral
        headings, or it is grounded like any content line."""
        plain = _norm(_TOKEN.sub(" ", text or "")).lower().strip(" .,:;!-?")
        return plain in self.neutral or self.supported(text, sources)

    def step_position(self, sources: Any) -> Optional[int]:
        """Earliest position of a cited STEP material item (the user's own
        process), or ``None`` when the step cites none."""
        ids = [s for s in sources if isinstance(s, str)] if isinstance(sources, list) else []
        pos = [self.order[s] for s in ids if self.kind.get(s) == "steps"]
        return min(pos) if pos else None


class _Seen:
    """Detects a line (or heading) that repeats one already in the document:
    the same text, or — for lines with two or more content words — content
    words overlapping at least the spec's ``duplicate_similarity`` (Jaccard)."""

    def __init__(self, gspec: dict) -> None:
        self.g = gspec
        self.texts: set[str] = set()
        self.word_sets: list[set[str]] = []

    def repeat(self, text: Any, *, heading: bool = False) -> bool:
        if not isinstance(text, str) or not text.strip():
            return False
        words = set(_content_words(text, self.g))
        key = " ".join(sorted(words)) if heading else _norm(text).lower()
        hit = key in self.texts
        if not hit and not heading and len(words) >= 2:
            limit = self.g["duplicate_similarity"]
            hit = any(len(words & w) / len(words | w) >= limit for w in self.word_sets)
        self.texts.add(key)
        if words and not heading:
            self.word_sets.append(words)
        return hit


def _inputs_text(brief: str, facts: dict, answers: Optional[dict], brand_name: str,
                 brand_website: str) -> str:
    vals: list[str] = [brief or ""]
    for v in (answers or {}).values():
        vals.append(_answer_text(v))
    vals += list(facts.get("final_copy", []))
    for k, v in facts.items():
        if isinstance(v, dict):
            vals += [str(x) for x in v.values()]
        elif isinstance(v, str) and k != "copy_mode":
            vals.append(v)
    vals += [brand_name or "", brand_website or ""]
    return "\n".join(x for x in vals if x)


# --------------------------------------------------------------------------- #
# Step A — extraction: what did the user actually say, and is it enough?
# --------------------------------------------------------------------------- #
#
# One small model call reads the inputs against the spec: it lists the material
# the user stated (each item with the exact snippet it came from) and judges
# each requirement of the piece as met / not met, citing snippets. Code then
# ENFORCES: an item survives only if its snippet is really in the inputs and the
# item restates it; a requirement backed by material is met by item count, one
# backed by facts by those facts, and only a requirement with neither may rest
# on the model's judgement — and then only with a snippet that exists.

def _requirements(spec: dict, piece: str) -> list[dict]:
    return list((spec["pieces"].get(piece) or {}).get("requirements", []))


def _extract_prompt(creative_type: str, inputs: str, brand_name: str, spec: dict,
                    piece: Optional[str]) -> str:
    p = spec["prompts"]
    reqs = _requirements(spec, piece) if piece else []
    shape = {
        "variant": "...", **{k: [{"text": "...", "source": "<exact words from the inputs>"}]
                             for k in spec["material_kinds"]},
        "facts": {f: {"text": "...", "source": "..."} for f in spec["promotable_facts"]},
        "requirements": [{"key": "...", "met": True, "sources": ["<exact words>"]}],
        "must_include": [{"text": "<exact words from the inputs>", "source": "<same>"}],
    }
    return _render(
        p["extract"], creative_type=creative_type, brand_name=brand_name, inputs=inputs,
        required=spec["required_copy"]["description"],
        kinds="\n".join(f"- {k}: {d}" for k, d in spec["material_kinds"].items()),
        facts=", ".join(spec["promotable_facts"]),
        variant_line=(_render(p["extract_variant_line"],
                              variants=", ".join(f'"{v}"' for v in FLYER_VARIANTS))
                      if creative_type == "flyer" else ""),
        requirements="\n".join(f"- {r['key']}: {r['description']}" for r in reqs) or p["none"],
        shape=json.dumps(shape, ensure_ascii=False))


def _item(obj: Any) -> Optional[tuple[str, str]]:
    if isinstance(obj, dict) and isinstance(obj.get("text"), str) and obj["text"].strip():
        return obj["text"].strip(), obj.get("source") if isinstance(obj.get("source"), str) else ""
    return None


def _snippet_ok(source: str, inputs_norm: str, gspec: dict) -> bool:
    src = _norm(source).lower()
    return len(src) >= gspec["min_snippet_length"] and src in inputs_norm


def _verbatim(text: str, inputs_norm: str) -> bool:
    return len(_norm(text)) >= 2 and _norm(text).lower() in inputs_norm


def extract_material(creative_type: str, *, inputs: str, brand_name: str, facts: dict,
                     texts: dict, spec: dict, variant: Optional[str],
                     brand_facts: Optional[dict] = None) -> dict:
    """``{"material", "facts_patch", "variant", "judged", "required"}`` — see the
    section note. Material items carry ``origin``: ``"user"`` (the brief, answers)
    or ``"brand"`` (the brand's own stored facts — known, not invented).
    ``required``: text the user said must appear (and compliance lines, the
    stated core message), each verbatim from the inputs."""
    g = spec["grounding"]
    inputs_norm = _norm(inputs).lower()
    material: list[dict] = []

    def add(kind: str, text: str, origin: str = "user") -> None:
        if _norm(text).lower() not in {_norm(m["text"]).lower() for m in material}:
            material.append({"id": f"M{len(material) + 1}", "kind": kind, "text": text,
                             "origin": origin})

    for key, rule in spec["answer_keys"].items():        # answers are the user's words
        if rule.get("material") and texts.get(key):
            parts = _lines(texts[key]) if rule.get("split") == "list" else [texts[key]]
            for part in parts:
                add(rule["material"], part)

    piece = _piece_key(creative_type, variant) if (creative_type != "flyer" or variant) else None
    prompt = _extract_prompt(creative_type, inputs, brand_name, spec, piece)
    budget = spec["budgets"]["extract_tokens"]
    raw = _invoke(creative_type, prompt, budget, step="extract", spec=spec)
    data = _parse_json(raw)
    if data is None:
        raw = _invoke(creative_type, _repair_prompt(
            prompt, raw, [spec["prompts"]["repair_errors"]["not_json"]], spec), budget,
            step="extract", spec=spec)
        data = _parse_json(raw)
        if data is None:
            raise _fail(creative_type, "structure")

    for kind in spec["material_kinds"]:
        val = data.get(kind)
        for obj in (val if isinstance(val, list) else [val]):
            it = _item(obj)
            if it and _snippet_ok(it[1], inputs_norm, g) and overlap(it[0], it[1], g) >= g["threshold"]:
                add(kind, it[0])
    for kind, values in (brand_facts or {}).items():     # the brand's own facts, marked
        if kind in spec["material_kinds"]:
            for text in values:
                add(kind, text, origin="brand")

    required = []
    for obj in data.get("must_include") or []:
        it = _item(obj)
        if it and len(_norm(it[0])) >= g["min_snippet_length"] and _verbatim(it[0], inputs_norm):
            required.append(it[0])

    patch: dict[str, Any] = {}
    stated = data.get("facts") if isinstance(data.get("facts"), dict) else {}
    for path in spec["promotable_facts"]:
        it = _item(stated.get(path))
        group, _, field = path.partition(".")
        current = (facts.get(group) or {}).get(field) if field else facts.get(group)
        if it and _verbatim(it[0], inputs_norm) and not current:
            if field:
                patch.setdefault(group, {})[field] = it[0]
            else:
                patch[group] = it[0]

    judged = {}
    for r in data.get("requirements") or []:
        if isinstance(r, dict) and r.get("met") is True and isinstance(r.get("key"), str):
            srcs = [s for s in r.get("sources") or [] if isinstance(s, str)
                    and _snippet_ok(s, inputs_norm, g)]
            if srcs:
                judged[r["key"]] = srcs
    guessed = data.get("variant") if data.get("variant") in FLYER_VARIANTS else None
    return {"material": material, "facts_patch": patch, "variant": guessed, "judged": judged,
            "required": _dedup(required)}


# --------------------------------------------------------------------------- #
# Step B — sufficiency, enforced from the spec
# --------------------------------------------------------------------------- #

def _fact_present(path: str, facts: dict, brand_website: str) -> bool:
    if path == "brand:website":
        return bool(brand_website)
    group, _, field = path.partition(".")
    value = facts.get(group)
    return bool((value or {}).get(field) if field else value)


def _material_count(material: list[dict], kinds: Any) -> int:
    kinds = {kinds} if isinstance(kinds, str) else set(kinds or [])
    return sum(1 for m in material if m["kind"] in kinds)


def _capacity(piece_spec: dict, material: list[dict], facts: dict) -> int:
    """Content pages the material can fill: Σ count // per-page, from the spec."""
    total = 0
    for source, per_page in (piece_spec.get("capacity") or {}).items():
        kind, _, name = source.partition(":")
        count = (_material_count(material, name) if kind == "material"
                 else int(bool(facts.get(name))) if kind == "facts" else 0)
        total += count // max(1, int(per_page))
    return total


def assess(creative_type: str, *, spec: dict, material: list[dict], facts: dict,
           brand_website: str, judged: dict, requested: Optional[int],
           variant: Optional[str]) -> dict:
    """``{"missing": [requirement dicts, spec order], "fatal": [...], "count",
    "page_question": dict | None}`` — every rule here comes from the spec."""
    out: dict[str, Any] = {"missing": [], "fatal": [], "count": 1, "page_question": None}
    if creative_type == "flyer" and variant not in FLYER_VARIANTS:
        q = dict(spec["flyer_kind_question"])
        out["missing"] = out["fatal"] = [q]
        return out
    piece = _piece_key(creative_type, variant)
    for req in _requirements(spec, piece):
        n_items = _material_count(material, req.get("material")) if req.get("material") else 0
        by_facts = any(_fact_present(p, facts, brand_website) for p in req.get("facts", []))
        by_count = bool(req.get("material")) and n_items >= int(req.get("min_items", 1))
        by_model = not req.get("material") and req["key"] in judged
        if not (by_facts or by_count or by_model):
            out["missing"].append(req)
            floor = int(req.get("minimal_min_items", req.get("min_items", 1)))
            if req.get("minimal") and not by_facts and not (req.get("material") and n_items >= floor):
                out["fatal"].append(req)
    if creative_type == "brochure":
        from . import document_rules

        lo, hi = _caps("brochure")["content_pages"]
        supported = max(lo, min(hi, _capacity(spec["pieces"][piece], material, facts) + 1))
        out["supported_count"] = supported
        if requested is None:
            out["count"] = min(supported, document_rules.default_content_pages("brochure"))
        else:
            out["count"] = max(lo, min(hi, requested))
            short = {r["key"] for r in out["missing"]}
            cap_req = spec["pieces"][piece].get("capacity_requirement")
            if out["count"] > supported and cap_req not in short:
                fill = {"requested": out["count"], "supported": supported}
                out["page_question"] = {k: (_render(v, **fill) if isinstance(v, str) else v)
                                        for k, v in spec["page_count_question"].items()}
    return out


def _question_row(req: dict) -> dict:
    """A spec requirement → a ``types.Question`` row."""
    row = {k: req[k] for k in ("key", "question", "why", "example") if k in req}
    for k in ("label", "kind", "choices"):
        if k in req:
            row[k] = req[k]
    return row


def _needs_input(creative_type: str, questions: list[dict], material: list[dict],
                 count: int, variant: Optional[str], spec: dict) -> dict:
    return {
        "status": "needs_input",
        "type": creative_type,
        "creative_type": creative_type,
        "questions": [_question_row(q) for q in questions][:spec["limits"]["max_questions"]],
        "understood": [m["text"] for m in material],
        "count": count,
        **({"variant": variant} if creative_type == "flyer" and variant else {}),
    }


def _gap_needs(reqs: list[dict]) -> list[dict]:
    return [_need(r["key"], r.get("label", r["key"])) for r in reqs]


# --------------------------------------------------------------------------- #
# Step C — ground the model's slots; drop what is not supported
# --------------------------------------------------------------------------- #

def _slot(value: Any) -> tuple[Any, list]:
    """A model slot → ``(text, sources)``. ``{"text","sources"}`` or a bare string
    (no sources); anything else is returned untouched for validation to reject."""
    if isinstance(value, dict) and "text" in value:
        src = value.get("sources")
        return value.get("text"), (src if isinstance(src, list) else [])
    if value is None:
        return "", []
    return value, []


def _ground_brochure(data: dict, g: _Grounding, *, drop: bool) -> tuple[dict, dict]:
    """Flatten ``{"text","sources"}`` slots to strings and check every slot.
    Returns ``(data, issues)`` — ``issues`` lists, by kind: ``unsupported``
    content lines, unsupported ``headings``, ``duplicates`` (a line that repeats
    one earlier in the document), ``duplicate_headings``, ``steps`` that are not
    the user's own process, and ``step_order`` (pages whose steps are not in the
    user's order). With ``drop``: unsupported / repeated / invented-step lines
    are removed (a card or step whose title goes takes its bullets; an emptied
    page goes too), the cover title falls back to the user's message, an
    unsupported heading becomes the spec's neutral fallback, and steps are put
    back in the user's order."""
    d = json.loads(json.dumps(data))
    issues: dict[str, list[str]] = {k: [] for k in (
        "unsupported", "headings", "duplicates", "duplicate_headings", "steps", "step_order")}
    seen, seen_heads = _Seen(g.g), _Seen(g.g)
    g.used = set()

    def keep(text: Any, sources: list) -> bool:
        """True when the line may stay (records why not)."""
        if not isinstance(text, str):
            return True
        if not g.supported(text, sources):
            issues["unsupported"].append(text)
            return False
        if seen.repeat(text):
            issues["duplicates"].append(text)
            return False
        g.note(sources)
        return True

    cover = d.get("cover")
    if isinstance(cover, dict):
        for key in ("title", "subtitle"):
            text, src = _slot(cover.get(key))
            cover[key] = text
            if not keep(text, src) and drop:
                cover[key] = g.first(("message",)) if key == "title" else ""
    pages = d.get("pages")
    if not isinstance(pages, list):
        return d, issues
    for pg in pages:
        if not isinstance(pg, dict):
            continue
        head, hsrc = _slot(pg.get("heading"))
        pg["heading"] = head
        if isinstance(head, str) and head.strip():
            if not g.heading_ok(head, hsrc):
                issues["headings"].append(head)
                if drop:
                    pg["heading"] = g.fallbacks.get(pg.get("template"), g.fallbacks["card_grid"])
            elif seen_heads.repeat(head, heading=True):
                issues["duplicate_headings"].append(head)
        if isinstance(pg.get("cards"), list):
            cards = []
            for c in pg["cards"]:
                if not isinstance(c, dict):
                    cards.append(c)
                    continue
                title, src = _slot(c.get("title"))
                c["title"] = title
                if not keep(title, src) and drop:
                    continue
                if isinstance(c.get("bullets"), list):
                    kept = []
                    for b in c["bullets"]:
                        text, bsrc = _slot(b)
                        if keep(text, bsrc) or not drop:
                            kept.append(text)
                    c["bullets"] = kept
                cards.append(c)
            pg["cards"] = cards
        if isinstance(pg.get("steps"), list):
            steps: list[tuple[Optional[int], Any]] = []
            for st in pg["steps"]:
                if not isinstance(st, dict):
                    steps.append((None, st))
                    continue
                title, src = _slot(st.get("title"))
                desc, dsrc = _slot(st.get("desc"))
                st["title"], st["desc"] = title, desc
                if not keep(title, src) and drop:
                    continue
                pos = None if g.exact else g.step_position(src)
                if pos is None and not g.exact:
                    issues["steps"].append(title if isinstance(title, str) else "")
                    if drop:
                        continue
                if not keep(desc, dsrc) and drop:
                    st["desc"] = ""
                steps.append((pos, st))
            ordered = [p for p, _ in steps if p is not None]
            if ordered != sorted(ordered):
                issues["step_order"].append(pg.get("heading") or "")
                if drop:   # restore the user's order (stable; uncited steps last)
                    steps.sort(key=lambda t: (t[0] is None, t[0] if t[0] is not None else 0))
            pg["steps"] = [s for _, s in steps]
        if "body" in pg:
            text, src = _slot(pg.get("body"))
            pg["body"] = text
            if not keep(text, src) and drop:
                pg["body"] = ""
    if drop:
        d["pages"] = [pg for pg in pages if not (
            isinstance(pg, dict) and ((pg.get("template") == "card_grid" and not pg.get("cards"))
                                      or (pg.get("template") == "steps" and not pg.get("steps"))))]
    return d, issues


def _ground_flyer(data: dict, g: _Grounding, *, drop: bool) -> tuple[dict, dict]:
    d = json.loads(json.dumps(data))
    issues: dict[str, list[str]] = {k: [] for k in (
        "unsupported", "headings", "duplicates", "duplicate_headings", "steps", "step_order")}
    seen = _Seen(g.g)
    g.used = set()

    def keep(text: Any, sources: list) -> bool:
        if not isinstance(text, str):
            return True
        if not g.supported(text, sources):
            issues["unsupported"].append(text)
            return False
        if seen.repeat(text):
            issues["duplicates"].append(text)
            return False
        g.note(sources)
        return True

    for key in ("headline", "subhead"):
        text, src = _slot(d.get(key))
        d[key] = text
        if not keep(text, src) and drop:
            d[key] = g.first(("message", "offer")) if key == "headline" else ""
    if isinstance(d.get("bullets"), list):
        kept = []
        for b in d["bullets"]:
            text, src = _slot(b)
            if keep(text, src) or not drop:
                kept.append(text)
        d["bullets"] = kept
    if isinstance(d.get("details"), list):
        kept = []
        for det in d["details"]:
            if isinstance(det, dict):
                text, src = _slot(det.get("value"))
                det["value"] = text
                det["label"] = _slot(det.get("label"))[0]
                if not keep(text, src) and drop:
                    continue
            kept.append(det)
        d["details"] = kept
    if isinstance(d.get("cta"), dict):
        label, lsrc = _slot(d["cta"].get("label"))
        d["cta"]["label"] = label
        if isinstance(label, str) and label.strip() and not g.heading_ok(label, lsrc):
            issues["headings"].append(label)
            if drop:
                d["cta"]["label"] = g.fallbacks["cta_label"]
    return d, issues


# --------------------------------------------------------------------------- #
# Prompts (brochure + flyer) — text lives in the spec's ``prompts`` section
# --------------------------------------------------------------------------- #

def _shape(spec: dict, name: str) -> str:
    """An output shape from the spec, with ``$slot`` / ``$need`` expanded."""
    shapes = spec["prompts"]["output_shapes"]

    def sub(node: Any) -> Any:
        if node == "$slot":
            return shapes["slot"]
        if node == "$need":
            return shapes["need"]
        if isinstance(node, dict):
            return {k: sub(v) for k, v in node.items()}
        if isinstance(node, list):
            return [sub(v) for v in node]
        return node
    return json.dumps(sub(shapes[name]), ensure_ascii=False)


def _facts_block(spec: dict, tokens: dict[str, str], facts: dict) -> str:
    """Which facts exist — names only. The values never pass through the model."""
    p, labels = spec["prompts"], spec["fact_labels"]
    lines = [_render(p["facts_token_line"], key=k, label=labels.get(k, k).lower())
             for k in tokens]
    if facts.get("testimonial"):
        lines.append(p["facts_testimonial_line"])
    return "\n".join(lines) or p["none"]


def _material_block(spec: dict, material: list[dict]) -> str:
    return "\n".join(f"- {m['id']} ({m['kind']}, {m.get('origin', 'user')}): "
                     f"{json.dumps(m['text'], ensure_ascii=False)}"
                     for m in material) or spec["prompts"]["none"]


def _rules(spec: dict, keys: list[str]) -> str:
    p, st = spec["prompts"], spec["structural"]
    return _render(p["rules"], headings=", ".join(json.dumps(h) for h in st["headings"]),
                   cta_labels=", ".join(json.dumps(h) for h in st["cta_labels"]),
                   token_example=p["token_example"], need_keys=", ".join(keys))


def _copy_block(spec: dict, copy_reqs: list[str], exact_only: bool) -> str:
    p = spec["prompts"]
    listed = "\n".join(f"- {json.dumps(r, ensure_ascii=False)}" for r in copy_reqs) or p["none"]
    return _render(p["copy_exact" if exact_only else "copy_assist"], listed=listed)


def _common(spec: dict, *, brief: str, brand_name: str, grounding: str, facts: dict,
            tokens: dict[str, str], answers: Optional[dict], copy_reqs: list[str],
            material: list[dict], keys: list[str]) -> dict:
    none = spec["prompts"]["none"]
    return dict(brand_name=brand_name, material=_material_block(spec, material),
                brief=brief or none, answers=_answers_block(answers, none),
                facts=_facts_block(spec, tokens, facts),
                copy_block=_copy_block(spec, copy_reqs, facts.get("copy_mode") == "exact_only"),
                rules=_rules(spec, keys), grounding=grounding)


def _brochure_prompt(*, spec: dict, n: int, **kw: Any) -> str:
    p, caps = spec["prompts"], _caps("brochure")
    templates = _render(p["brochure_templates"],
                        cards_min=caps["cards"][0], cards_max=caps["cards"][1],
                        bullets_min=caps["card_bullets"][0], bullets_max=caps["card_bullets"][1],
                        steps_min=caps["steps"][0], steps_max=caps["steps"][1])
    testimonial = p["testimonial_supplied" if kw["facts"].get("testimonial")
                    else "testimonial_absent"]
    return _render(p["brochure"], n=n, templates=templates, testimonial_rule=testimonial,
                   shape=_shape(spec, "brochure"), **_common(spec, **kw))


def _flyer_prompt(*, spec: dict, flyer_kind: Optional[str] = None, **kw: Any) -> str:
    p, caps = spec["prompts"], _caps("flyer")
    kind_line = (_render(p["flyer_kind_fixed"], kind=flyer_kind)
                 if flyer_kind in FLYER_VARIANTS else "")
    return _render(p["flyer"], variants=", ".join(json.dumps(v) for v in FLYER_VARIANTS),
                   kind_line=kind_line, details_max=caps["flyer_details"][1],
                   bullets_max=caps["flyer_bullets"][1], shape=_shape(spec, "flyer"),
                   **_common(spec, **kw))


def _repair_prompt(prompt: str, previous: str, errors: list[str],
                   spec: Optional[dict] = None) -> str:
    spec = spec or load_spec()
    return _render(spec["prompts"]["repair"], prompt=prompt,
                   previous=previous[:spec["budgets"]["repair_echo_chars"]],
                   errors="\n- ".join(errors[:spec["limits"]["max_repair_errors"]]))


def _repair_error(spec: dict, key: str, value: Any) -> str:
    shown = value if key == "unknown_token" else json.dumps(value, ensure_ascii=False)
    return _render(spec["prompts"]["repair_errors"][key], value=shown)


def _drop_empty_bullets(body: dict) -> None:
    for p in body.get("pages", []):
        for c in p.get("cards", []) or []:
            c["bullets"] = [b for b in c.get("bullets", []) if b]
    if "bullets" in body:
        body["bullets"] = [b for b in body["bullets"] if b]


def _place_required(body: dict, creative_type: str, items: list[str]) -> list[str]:
    """Put each required line the model would not place onto the page, byte for
    byte: a brochure's closing body, a flyer's subhead. Returns what was placed."""
    if creative_type == "brochure":
        closing = next((p for p in body.get("pages", []) if p.get("template") == "cta_contact"),
                       None)
        if closing is None:
            return []
        for text in items:
            closing["body"] = _append(closing.get("body", ""), text, " ")
    else:
        for text in items:
            body["subhead"] = _append(body.get("subhead", ""), text, " ")
    return list(items)


def _case_headings(body: dict) -> None:
    """A heading never prints all lower-case (a CTA label or answer typed that
    way, placed into a heading slot): its first letter is capitalised."""
    def fix(node: dict, key: str) -> None:
        text = node.get(key)
        if isinstance(text, str) and text and text == text.lower() and text[0].isalpha():
            node[key] = text[0].upper() + text[1:]
    if "cover" in body:
        fix(body["cover"], "title")
        for p in body.get("pages", []):
            fix(p, "heading")
    else:
        fix(body, "headline")
        if isinstance(body.get("cta"), dict):
            fix(body["cta"], "label")


def _missing_ci(body: dict, items: list[str]) -> list[str]:
    """Items not on the page, ignoring letter case (a heading may capitalise)."""
    strings = [_norm(s).lower() for s in _copy_strings(body)]
    return [r for r in items if not any(_norm(r).lower() in s for s in strings)]


def _checked_plan(creative_type: str, *, n: int, prompt: str, facts: dict, brand_website: str,
                  copy_reqs: list[str], required: list[str], sources: str,
                  grounding_ctx: _Grounding, spec: dict,
                  flyer_kind: Optional[str] = None) -> dict:
    """Call → ground every slot → validate → place facts by code → check (no
    invention, no repeated line, the user's steps in the user's order, required
    lines, the user's words, exact-only). One repair round. Then:
    structure / invented facts / a hard fact missing → loud ``PlanError``;
    unsupported, repeated or invented-step lines → DROPPED (listed in
    ``dropped_copy``, never kept); unsupported headings → the spec's neutral
    fallback; steps → back in the user's order; a REQUIRED line the model still
    left out → placed by code (``placed_by_code``), never dropped; other user
    copy → ``unplaced_copy``; exact-only slots not from the user's words → blanked."""
    max_tokens = _max_tokens(creative_type, n, spec)
    tokens = fact_tokens(facts)
    contact = _stamped_contact(facts, brand_website)
    hard = _hard_facts(creative_type, facts, contact)
    exact = facts.get("copy_mode") == "exact_only"
    wanted = _dedup(required + copy_reqs)
    allowed = wanted + hard
    dropped: list[str] = []
    n_pages = n
    raw = _invoke(creative_type, prompt, max_tokens, spec=spec)
    for attempt in (1, 2):
        final = attempt == 2
        data = _parse_json(raw)
        missing: list[str] = []
        invented: list[str] = []
        violations: list[str] = []
        unused: list[dict] = []
        issues: dict[str, list[str]] = {}
        body: dict = {}
        if data is None:
            structural = [spec["prompts"]["repair_errors"]["not_json"]]
        else:
            structural = []
            if creative_type == "brochure":
                pages_in = data.get("pages")
                trimmed: list[str] = []
                if isinstance(pages_in, list) and len(pages_in) != n:
                    if not final:
                        structural.append(
                            f"pages must have exactly {n} entries (has {len(pages_in)})")
                    elif len(pages_in) > n:
                        # Still too many after the repair: keep the first content
                        # pages and the closing page — never pad, never fail for it.
                        closing = [p for p in pages_in
                                   if isinstance(p, dict) and p.get("template") == "cta_contact"]
                        content = [p for p in pages_in if p not in closing]
                        if closing:
                            data["pages"] = content[:n - 1] + closing[-1:]
                            trimmed = [str(_slot(p.get("heading"))[0] or "")
                                       for p in content[n - 1:] if isinstance(p, dict)]
                data, issues = _ground_brochure(data, grounding_ctx, drop=final)
                issues["trimmed"] = trimmed
                n_pages = len(data.get("pages") or []) if final else n
                body, more = validate_brochure(data, n=n_pages, facts=facts,
                                               brand_website=brand_website)
                structural += [e for e in more if not e.startswith("pages must have exactly")]
            else:
                data, issues = _ground_flyer(data, grounding_ctx, drop=final)
                body, structural = validate_flyer(data, facts=facts, brand_website=brand_website,
                                                  flyer_kind=flyer_kind)
            body = _substitute_tokens(body, tokens, structural, spec)
            if creative_type == "brochure" and not structural:
                _place_brochure_facts(body, facts)
            _fix_highlights(body)
            missing = missing_verbatim(body, wanted)
            invented = invented_facts(body, sources)
            unused = grounding_ctx.unused(body, set(spec["coverage_kinds"]))
            if exact:
                violations = _exact_violations(body, allowed, hard)
        errors = (structural
                  + [_repair_error(spec, "invented", x) for x in invented]
                  + [_repair_error(spec, "unsupported", u) for u in issues.get("unsupported", [])]
                  + [_repair_error(spec, "unsupported_heading", h) for h in issues.get("headings", [])]
                  + [_repair_error(spec, "duplicate", x) for x in issues.get("duplicates", [])]
                  + [_repair_error(spec, "duplicate_heading", x)
                     for x in issues.get("duplicate_headings", [])]
                  + [_repair_error(spec, "step_not_user", x) for x in issues.get("steps", [])]
                  + [_repair_error(spec, "step_order", x) for x in issues.get("step_order", [])]
                  + [_repair_error(spec, "missing_verbatim", m) for m in missing]
                  + [_repair_error(spec, "exact_only", v) for v in violations])
        if errors:   # a repair is happening anyway: also ask for the user's unused points
            errors += [_repair_error(spec, "unused_material", f"{m['id']}: {m['text']}")
                       for m in unused]
        if final:
            dropped = (issues.get("unsupported", []) + issues.get("headings", [])
                       + issues.get("duplicates", []) + issues.get("steps", [])
                       + [h for h in issues.get("trimmed", []) if h])
        if not errors or (final and not (structural or invented)):
            break
        logger.info("planner %s attempt %d rejected: %s", creative_type, attempt, errors[:10])
        if final:
            if structural:
                raise _fail(creative_type, "structure")
            raise _fail(creative_type, "invented",
                        shown=", ".join(f"'{x}'" for x in invented[:3]))
        raw = _invoke(creative_type, _repair_prompt(prompt, raw, errors, spec), max_tokens,
                      spec=spec)

    if exact:
        body = _blank_violations(body, allowed, hard)
        _drop_empty_bullets(body)
    placed = _place_required(body, creative_type, missing_verbatim(body, required))
    _case_headings(body)
    if _missing_ci(body, hard) or missing_verbatim(body, required):
        raise _fail(creative_type, "unplaced_fact")   # code places these; a gap is a bug
    # The user's own points the plan still leaves out are handed back, never lost.
    body["unplaced_copy"] = _dedup(missing_verbatim(body, copy_reqs)
                                   + [m["text"] for m in unused])
    body["dropped_copy"] = dropped
    body["placed_by_code"] = placed
    body["_pages"] = n_pages
    return body


# --------------------------------------------------------------------------- #
# Manual skeletons — empty slots, never invented copy
# --------------------------------------------------------------------------- #

def _manual_need() -> dict:
    return _need("final_copy", load_spec()["messages"]["manual_need"])


def _manual_brochure(n: int, facts: dict, brand_website: str) -> dict:
    contact = _stamped_contact(facts, brand_website)
    content: list[dict] = [{"template": "card_grid", "heading": "", "highlight": "", "bg": "",
                            "cards": []} for _ in range(n - 1)]
    t = facts.get("testimonial")
    if t and content:
        content[-1] = {"template": "testimonial", "quote": t["quote"], "author": t["author"],
                       "role": t.get("role", ""), "bg": ""}
    cta = facts.get("cta") or {}
    pages = content + [{"template": "cta_contact", "heading": cta.get("label", ""),
                        "highlight": "", "body": cta.get("url", ""), "bg": "",
                        "contact": contact}]
    body = {"cover": {"title": "", "highlight": "", "subtitle": "", "bg": ""}, "pages": pages}
    ev = list((facts.get("event") or {}).values())
    if facts.get("price_line"):
        ev.append(facts["price_line"])
    body["cover"]["subtitle"] = " · ".join(ev)
    body["needs"] = _merge_needs([_manual_need()] + _contact_needs(contact), [], {}, contact)
    body["unplaced_copy"] = copy_requirements("", facts)
    return body


def _manual_flyer(facts: dict, brand_website: str, flyer_kind: Optional[str] = None) -> dict:
    contact = _stamped_contact(facts, brand_website)
    fcta = facts.get("cta") or {}
    event = facts.get("event") or {}
    variant = flyer_kind if flyer_kind in FLYER_VARIANTS else ("event" if event else "service")
    event_needs = [n for n in (_fact_need("event.date"), _fact_need("event.time"))
                   if variant == "event" and not _supplied(n["key"], facts, contact)]
    return {"variant": variant, "headline": "",
            "highlight": "", "subhead": "",
            "details": [{"label": load_spec()["event_detail_labels"][k], "value": v}
                        for k, v in event.items()],
            "bullets": [], "price_line": facts.get("price_line", ""),
            "cta": {"label": fcta.get("label", ""), "url": fcta.get("url", "")},
            "contact": contact, "bg": "",
            "needs": _merge_needs([_manual_need()] + _contact_needs(contact) + event_needs,
                                  [], {}, contact),
            "unplaced_copy": copy_requirements("", facts)}


# --------------------------------------------------------------------------- #
# Legacy types (carousel / presentation / blog): original prompt, typed failure
# --------------------------------------------------------------------------- #

_LEGACY_SHAPES = {
    "carousel": '{"frames":[{"index":1,"role":"hook|body|cta","headline":"...","highlight":"<key phrase that appears verbatim in headline>","body":"...","subject":"<a DISTINCT on-brand foreground subject for THIS slide, different from every other slide, with generous negative space on one side for text>","visual":"..."}]}',
    "presentation": '{"slides":[{"index":1,"title":"...","bullets":["..."],"notes":"..."}]}',
    "blog": '{"cover":{"title":"...","subtitle":"...","visual":"..."},"inline":[{"caption":"...","visual":"..."}]}',
}
_LEGACY_KEY = {"carousel": "frames", "presentation": "slides", "blog": "cover"}


def _legacy_prompt(creative_type: str, brief: str, brand_name: str, count: int,
                   grounding: str) -> str:
    hint = PLAN_HINTS.get(creative_type, {})
    carousel_note = (
        "Every slide must have its OWN distinct foreground subject (different scene "
        "per slide) — never reuse one image across slides. All slides share the brand "
        "palette/gradient/logo for cohesion. For each headline, set 'highlight' to the "
        "single most important phrase (it must appear verbatim in the headline).\n\n"
        if creative_type == "carousel" else ""
    )
    return (
        f"You are a senior creative director planning a {creative_type} for the brand "
        f"{brand_name}. Brief: {brief or '(none given)'}.\n\n"
        f"Plan {count} {hint.get('unit', 'unit')}(s). Decide content flow and visual "
        f"hierarchy. Stay strictly on-brand.\n\n"
        f"{carousel_note}"
        f"Brand precedent to take reference from (match its style/layout):\n{grounding}\n\n"
        f"Return STRICT JSON matching exactly this shape: {_LEGACY_SHAPES[creative_type]}. No prose."
    )


def _legacy_errors(creative_type: str, data: Optional[dict]) -> list[str]:
    if data is None:
        return ["the answer was not a single JSON object"]
    key = _LEGACY_KEY[creative_type]
    val = data.get(key)
    if creative_type == "blog":
        return [] if isinstance(val, dict) and isinstance(data.get("inline", []), list) else \
            ["cover must be an object and inline a list"]
    if not isinstance(val, list) or not val or not all(isinstance(x, dict) for x in val):
        return [f"{key} must be a non-empty list of objects"]
    if creative_type == "presentation":
        for i, sl in enumerate(val):
            b = sl.get("bullets", [])
            if not isinstance(b, list) or not all(isinstance(x, str) for x in b):
                return [f"slides[{i}].bullets must be a list of strings"]
    return []


def _legacy_llm_plan(creative_type: str, brief: str, brand_name: str, count: int,
                     grounding: str) -> dict:
    prompt = _legacy_prompt(creative_type, brief, brand_name, count, grounding)
    raw = _invoke(creative_type, prompt, _max_tokens(creative_type, count))
    data = _parse_json(raw)
    errors = _legacy_errors(creative_type, data)
    if errors:
        raw = _invoke(creative_type, _repair_prompt(prompt, raw, errors),
                      _max_tokens(creative_type, count))
        data = _parse_json(raw)
        if _legacy_errors(creative_type, data):
            raise _fail(creative_type, "structure")
    return data  # type: ignore[return-value]


_TEMPLATE_BUILDERS = {
    "carousel": _carousel_plan,
    "presentation": _presentation_plan,
    "blog": _blog_plan,
}


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #

def _document_plan(creative_type: str, brief: str, *, brand_name: str, grounding: str,
                   count: Optional[int], facts: dict, answers: Optional[dict], website: str,
                   kind: Optional[str], proceed_with_gaps: bool, question_round: int,
                   brand_facts: Optional[dict], required_copy: list[str]) -> dict:
    """Brochure / flyer with the model: extract + judge against the spec → ask if
    short → plan with grounded copy. Returns a plan body (with private
    ``_facts``) or a ``needs_input`` / ``not_enough_material`` outcome. Every
    outcome carries ``required_copy`` — the lines that must appear — so the run
    can store them once and pass them to every later plan."""
    spec = load_spec()
    patch, texts = split_answers(answers, spec)
    facts = clean_facts(apply_facts_patch(facts, patch))
    requested, extra_points = _requested_count(count, spec, texts)
    if extra_points:   # a non-numeric page-count answer goes where the spec says
        list_key = next((v.get("overflow_to") for v in spec["answer_keys"].values()
                         if v.get("role") == "page_count"), None)
        if list_key:
            texts[list_key] = "\n".join(x for x in (texts.get(list_key), extra_points) if x)
    if creative_type == "flyer" and not kind:
        kind = _flyer_kind_from(spec, _role_answer(spec, texts, "flyer_kind"))

    inputs = _inputs_text(brief, facts, answers, brand_name, website)
    brand = _clean_brand_facts(brand_facts, spec)
    found = extract_material(creative_type, inputs=inputs, brand_name=brand_name, facts=facts,
                             texts=texts, spec=spec, variant=kind, brand_facts=brand)
    material = found["material"]
    facts = clean_facts(apply_facts_patch(facts, found["facts_patch"]))
    required = _dedup(list(required_copy) + found["required"] + copy_requirements(brief, {}))
    variant = (kind or found["variant"]) if creative_type == "flyer" else None
    verdict = assess(creative_type, spec=spec, material=material, facts=facts,
                     brand_website=website, judged=found["judged"], requested=requested,
                     variant=variant)
    known = {"required_copy": required,
             "known_from_brand": [m["text"] for m in material if m["origin"] == "brand"]}
    # After the spec's round cap the planner stops asking and plans with what
    # exists — gaps are left out, never filled.
    rounds_done = question_round >= int(spec["limits"]["max_question_rounds"])
    asks = verdict["missing"] + ([verdict["page_question"]] if verdict["page_question"] else [])
    if asks and not (proceed_with_gaps or rounds_done):
        out = _needs_input(creative_type, asks, material, verdict["count"], variant, spec)
        out.update(round=question_round + 1, **known)
        return out
    if verdict["fatal"]:
        req = verdict["fatal"][0]
        out = _needs_input(creative_type, [req], material, verdict["count"], variant, spec)
        out.update(status="not_enough_material", round=question_round, **known,
                   reason=_render(spec["messages"]["not_enough_material"],
                                  creative_type=creative_type,
                                  label=req.get("label", req["key"]).lower()))
        return out
    n = min(verdict["count"], verdict.get("supported_count", verdict["count"]))  # never pad
    left_out = _gap_needs(asks)

    copy_reqs = copy_requirements("", facts)            # final-copy parts (soft)
    keys = sorted(need_keys(spec))
    kw = dict(brief=brief, brand_name=brand_name, grounding=grounding, facts=facts,
              tokens=fact_tokens(facts), answers=answers, copy_reqs=_dedup(required + copy_reqs),
              material=material, keys=keys)
    prompt = (_brochure_prompt(spec=spec, n=n, **kw) if creative_type == "brochure"
              else _flyer_prompt(spec=spec, flyer_kind=variant, **kw))
    brand_text = "\n".join(t for values in brand.values() for t in values)
    g = _Grounding(inputs + "\n" + brand_text, material, copy_reqs, brand_name,
                   exact=facts.get("copy_mode") == "exact_only", spec=spec)
    body = _checked_plan(creative_type, n=n, prompt=prompt, facts=facts,
                         brand_website=website, copy_reqs=copy_reqs, required=required,
                         sources=_sources(brief, facts, answers, brand_name, website)
                         + "\n" + brand_text,
                         grounding_ctx=g, spec=spec, flyer_kind=variant)
    if body.pop("_pages", n) < n:
        pcq = spec["page_count_question"]
        gap = _need(pcq["key"], pcq.get("label", pcq["key"]))
        left_out = left_out + ([gap] if gap not in left_out else [])
    body["left_out"] = left_out
    body["needs"] = [x for x in body.get("needs", []) if x["key"] not in {g_["key"] for g_ in left_out}]
    body.update(round=question_round, **known)
    body["_facts"] = facts
    return body


def _clean_brand_facts(brand_facts: Optional[dict], spec: dict) -> dict[str, list[str]]:
    """``{material kind: [text]}`` from the caller's brand facts (non-empty text,
    known kinds only)."""
    out: dict[str, list[str]] = {}
    for kind, values in (brand_facts or {}).items():
        if kind not in spec["material_kinds"]:
            continue
        values = [values] if isinstance(values, str) else values
        texts = [v.strip() for v in values or [] if isinstance(v, str) and v.strip()]
        if texts:
            out[kind] = _dedup(texts)
    return out


def brand_facts_from_pack(pack: Any, spec: Optional[dict] = None) -> dict[str, list[str]]:
    """The brand's own known facts as material, read from a ``BrandPack`` (or a
    brand-kit dict) through the spec's ``brand_material`` map (material kind →
    the pack/kit fields that hold it). Text the brand team stored — never
    invented — so the planner asks only for what this brand is genuinely missing."""
    spec = spec or load_spec()
    out: dict[str, list[str]] = {}
    for kind, fields in spec["brand_material"].items():
        if kind.startswith("_"):
            continue
        for name in fields:
            value = pack.get(name) if isinstance(pack, dict) else getattr(pack, name, None)
            values = value if isinstance(value, (list, tuple)) else [value]
            for v in values:
                if isinstance(v, str) and v.strip():
                    out.setdefault(kind, []).append(v.strip())
    return _clean_brand_facts(out, spec)


def apply_facts(plan: dict, facts: Optional[dict], brand_website: Optional[str] = None) -> dict:
    """Patch newly supplied facts (contact, event, price line, CTA, testimonial)
    into an EXISTING plan without a model call and without touching any other
    copy — what answering contact / CTA questions should do. Required lines and
    the user's earlier words stay exactly as they were."""
    p = json.loads(json.dumps(plan))
    f = clean_facts(facts)
    contact = _stamped_contact(f, _s(brand_website))
    if p.get("type") == "brochure" or "pages" in p:
        t = f.get("testimonial")
        for pg in p.get("pages", []):
            if pg.get("template") == "cta_contact":
                pg["contact"] = dict(contact)
            elif pg.get("template") == "testimonial" and t:
                pg.update(quote=t["quote"], author=t["author"], role=t.get("role", ""))
        _place_brochure_facts(p, f)
    else:
        spec = load_spec()
        labels = spec["event_detail_labels"]
        aliases = {a.lower() for a in spec["event_detail_aliases"]} | {
            v.lower() for v in labels.values()}
        event = f.get("event") or {}
        details = [d for d in p.get("details", []) if str(d.get("label", "")).lower() not in aliases]
        p["details"] = [{"label": labels[k], "value": v} for k, v in event.items()] + details
        p["price_line"] = f.get("price_line", p.get("price_line", ""))
        fcta = f.get("cta") or {}
        p["cta"] = {"label": fcta.get("label") or (p.get("cta") or {}).get("label", ""),
                    "url": fcta.get("url", (p.get("cta") or {}).get("url", ""))}
        p["contact"] = contact
    _case_headings(p)
    p["needs"] = [x for x in p.get("needs", []) if not _supplied(x["key"], f, contact)
                  and not (contact and x["key"].startswith("contact."))]   # as _contact_needs
    p["left_out"] = [x for x in p.get("left_out", []) if not _supplied(x["key"], f, contact)]
    return p


def plan(
    creative_type: str,
    brief: str,
    *,
    brand_name: str,
    grounding: str = "",
    count: Optional[int] = None,
    use_llm: bool = True,
    facts: Optional[dict] = None,
    answers: Optional[dict] = None,
    brand_website: Optional[str] = None,
    flyer_kind: Optional[str] = None,
    proceed_with_gaps: bool = False,
    question_round: int = 0,
    brand_facts: Optional[dict] = None,
    required_copy: Optional[list[str]] = None,
    keep_copy: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Build a reviewable plan for one creative (contract: ``types.BrochurePlan``
    / ``types.FlyerPlan`` / ``types.NeedsInput``).

    Brochure / flyer with the model (``use_llm=True``) run three steps:
    1. extract what the user actually stated (each item tied to its snippet);
    2. if an essential is missing (message, enough points for the pages, a call
       to action; per flyer kind: event what/when/where/how to join, service
       points, promo offer/terms) return ``status: "needs_input"`` with at most
       five plain questions — no copy is written. ``answers`` (``{key: text}``)
       carry the replies on the next call. After ``MAX_QUESTION_ROUNDS`` rounds,
       or with ``proceed_with_gaps``, it plans with what exists: missing parts are
       left out (``left_out``), pages shrink, nothing is filled in. If not even
       a minimal piece is possible: ``status: "not_enough_material"``;
    3. plan with grounded copy — every content line cites the material it
       restates; an unsupported line is repaired once, then dropped
       (``dropped_copy``), never kept.

    ``flyer_kind`` (one of ``types.FLYER_VARIANTS``) is the kind the user chose.
    ``brand_facts`` (``{material kind: [text]}``, see :func:`brand_facts_from_pack`)
    is what the brand already knows — used as material marked ``origin: "brand"``.
    ``required_copy`` (stored from an earlier outcome) and ``keep_copy`` (words
    the user already approved on the pages) must appear verbatim on every plan.
    Any model failure raises :class:`PlanError`. ``use_llm=False``: brochure /
    flyer get an empty ``source: "manual"`` skeleton; carousel / presentation /
    blog keep their legacy template (``source: "template"``).
    """
    if creative_type not in PLAN_HINTS:
        raise ValueError(f"No planner for creative type: {creative_type}")
    f = clean_facts(facts)
    website = _s(brand_website)
    kind = flyer_kind if creative_type == "flyer" and flyer_kind in FLYER_VARIANTS else None

    exact_only = False
    status = "ready"
    if creative_type in ("brochure", "flyer") and use_llm:
        body = _document_plan(creative_type, brief, brand_name=brand_name, grounding=grounding,
                              count=count, facts=f, answers=answers, website=website,
                              kind=kind, proceed_with_gaps=proceed_with_gaps,
                              question_round=question_round, brand_facts=brand_facts,
                              required_copy=_dedup(list(required_copy or [])
                                                   + list(keep_copy or [])))
        if body.get("status") in ("needs_input", "not_enough_material"):
            return body
        f = body.pop("_facts")
        n = len(body["pages"]) if creative_type == "brochure" else 1
        # "llm" = the agent wrote words on these pages; exact-only placement
        # carries only the user's words, so it is "manual".
        exact_only = f.get("copy_mode") == "exact_only"
        source = "manual" if exact_only else "llm"
    elif creative_type in ("brochure", "flyer"):
        n = _clamp_count(creative_type, count)
        body = _manual_brochure(n, f, website) if creative_type == "brochure" \
            else _manual_flyer(f, website, kind)
        body.setdefault("left_out", [])
        body.setdefault("dropped_copy", [])
        carried = _dedup(list(required_copy or []) + list(keep_copy or []))
        body["placed_by_code"] = _place_required(body, creative_type, carried)
        body["required_copy"] = carried
        source = "manual"
    else:
        n = _clamp_count(creative_type, count)
        if use_llm:
            body = _legacy_llm_plan(creative_type, brief, brand_name, n, grounding)
            source = "llm"
        else:
            body = _TEMPLATE_BUILDERS[creative_type](brief, brand_name, n)
            source = "template"
        body.setdefault("needs", [])

    unit = PLAN_HINTS[creative_type].get("unit", "frame")
    grounded = bool(grounding and "No on-brand reference" not in grounding)
    msgs = load_spec()["messages"]
    fill = dict(n=n, unit=unit, creative_type=creative_type)
    if exact_only:
        rationale = _render(msgs["rationale_exact"], **fill)
    elif source in ("manual", "template"):
        rationale = _render(msgs[f"rationale_{source}"], **fill)
    else:
        rationale = _render(msgs["rationale_llm"], brief=brief, **fill, grounded=msgs[
            "rationale_grounded" if grounded else "rationale_ungrounded"])
    decisions = [
        {"step": "strategy", "source": "agent", "decision": f"{n} {unit}(s)",
         "rationale": _render(msgs["decision_strategy"], **fill)},
        {"step": "layout", "source": "agent", "decision": f"Plan via {source}",
         "rationale": rationale},
    ]
    return {
        "status": status,
        "creative_type": creative_type,
        "type": creative_type,
        "count": n,
        "source": source,
        "grounded": grounded,
        "rationale": rationale,
        "decisions": decisions,
        **body,
    }
