"""The editable SLOT VIEW of a brochure / flyer plan, and the way back.

Pure: no I/O, no model, no renderer. The planner's template-shaped plan
(``types.BrochurePlan`` / ``types.FlyerPlan``) stays the one stored truth that
the renderer reads; this module only

* **serves** it as pages of text slots the UI can edit (:func:`slot_view`), and
* **applies** the UI's slot edits back onto it (:func:`apply_slot_edits`),
  re-running the code placement of the user's facts afterwards so a supplied
  phone number, event date or testimonial is still printed exactly as given.

A slot key is a stable path *within its page* — ``heading``, ``cards.0.title``,
``cards.0.bullets.1``, ``contact.phone`` — and a page's ``index`` is its plan
index: 0 = the cover, 1..n = the content pages (a flyer is one page, 0).

Lists carry one empty "spare" slot past their last item (a card, a bullet, a
step, a flyer detail), so a user can add an item without a second mechanism;
an emptied item is pruned on save. A slot that shows a supplied fact (contact,
testimonial, flyer event details / price line / call to action) writes the edit
into ``facts`` instead of the plan, so the fact and the page cannot disagree.
"""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any, Optional

from . import document_rules
from . import planner as pl
from .types import CONTACT_KEYS, EVENT_KEYS

_TEMPLATE_TITLES = {"cover": "Cover", "card_grid": "Cards", "steps": "Steps",
                    "testimonial": "Testimonial", "cta_contact": "Closing page",
                    "feature": "Feature", "flyer": "Flyer"}

_CONTACT_MAX = {"name": 60, "phone": 30, "email": 80, "website": 80, "address": 120}

# List sizes of the plan contract — ``document_rules.shape_limits`` (the
# ``shapes`` section of ``document_spec.json``), the same bounds the planner
# validates; a spare slot never grows a list past them.
_LISTS = document_rules.shape_limits("brochure")      # the list sizes are per list, not per kind
_MAX_CARDS, _MAX_BULLETS = _LISTS["cards"][1], _LISTS["card_bullets"][1]
_MAX_STEPS = _LISTS["steps"][1]
_MAX_DETAILS, _MAX_FLYER_BULLETS = _LISTS["flyer_details"][1], _LISTS["flyer_bullets"][1]

#: The most slots one page offers (a card page: heading, highlight, intro, and
#: per card a title, a text and its points) — the API's bound on one page edit.
MAX_SLOTS_PER_PAGE = 3 + _MAX_CARDS * (2 + _MAX_BULLETS)
#: How many typed-value fingerprints a run keeps (oldest dropped first).
USER_WORDS_KEPT = 400

#: Where a need would land: ``{need key: (brochure target, flyer target)}`` with
#: a target of ``(page selector, slot keys)``. ``closing`` = the cta_contact page.
_NEED_TARGETS: dict[str, tuple[Optional[tuple[str, list[str]]], Optional[tuple[str, list[str]]]]] = {
    **{f"contact.{k}": (("closing", [f"contact.{k}"]), ("flyer", [f"contact.{k}"]))
       for k in CONTACT_KEYS},
    **{f"event.{k}": (("cover", ["subtitle"]), ("flyer", [])) for k in EVENT_KEYS},
    "price_line": (("cover", ["subtitle"]), ("flyer", ["price_line"])),
    "cta.label": (("closing", ["heading"]), ("flyer", ["cta.label"])),
    "cta.url": (("closing", ["body"]), ("flyer", ["cta.url"])),
    "testimonial": (("testimonial", ["quote", "author", "role"]), None),
    "final_copy": (None, None),
}


class SlotEditError(ValueError):
    """A save named a page or slot the plan does not offer. The message is a
    sentence safe to show the user (the HTTP layer answers 400 with it)."""


# --------------------------------------------------------------------------- #
# Pages in print order
# --------------------------------------------------------------------------- #

def document_pages(ctype: str, plan: dict) -> list[tuple[int, str, dict]]:
    """``[(plan index, template, page dict)]`` in print order, cover first."""
    if ctype == "flyer":
        return [(0, "flyer", plan)]
    pages: list[tuple[int, str, dict]] = [(0, "cover", plan.get("cover") or {})]
    for i, page in enumerate(plan.get("pages") or []):
        if isinstance(page, dict):
            pages.append((i + 1, str(page.get("template") or ""), page))
    return pages


def _slot_source(template: str) -> Optional[str]:
    """What the page's image slot shows — ``"photo"`` (a generated scene) or
    ``"brand_background"`` (the brand's generated foundation) — or ``None``
    when the template has no image slot. Read from the renderer's tables."""
    from .brochure_layout import PHOTO_SLOT_IDS, PHOTO_SLOT_SOURCES

    slot_id = PHOTO_SLOT_IDS.get(template)
    return PHOTO_SLOT_SOURCES.get(slot_id) if slot_id else None


def image_count(ctype: str, plan: dict) -> int:
    """How many image-model calls a fresh generation of this plan makes (the
    paid calls) — the builder's own count (``planned_image_calls``), never a
    second copy of its rule here."""
    from . import document_builder

    return int(document_builder.planned_image_calls(ctype, plan))


# --------------------------------------------------------------------------- #
# Slot specs per template
# --------------------------------------------------------------------------- #

def _s(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _spec(key: str, label: str, value: Any, *, max_chars: int, multiline: bool = False,
          optional: bool = False, fact: Optional[str] = None) -> dict:
    return {"key": key, "label": label, "value": _s(value), "multiline": multiline,
            "max_chars": max_chars, "optional": optional, "fact": fact}


def _heading_specs(page: dict, *, heading_label: str = "Heading") -> list[dict]:
    out = [_spec("heading", heading_label, page.get("heading"), max_chars=60),
           _spec("highlight", "Highlighted words (copied from the heading)",
                 page.get("highlight"), max_chars=40, optional=True)]
    if "body" in page and page.get("template") in ("card_grid", "steps", "feature"):
        out.append(_spec("body", "Intro text", page.get("body"), max_chars=240,
                         multiline=True, optional=True))
    return out


def _list_of(page: dict, key: str) -> list:
    value = page.get(key)
    return value if isinstance(value, list) else []


def _card_specs(page: dict) -> list[dict]:
    cards = [c for c in _list_of(page, "cards") if isinstance(c, dict)]
    out: list[dict] = []
    for j in range(min(len(cards) + 1, _MAX_CARDS)):
        card = cards[j] if j < len(cards) else {}
        spare = j == len(cards)
        out.append(_spec(f"cards.{j}.title", f"Card {j + 1} title", card.get("title"),
                         max_chars=40, optional=spare))
        if card.get("desc"):
            out.append(_spec(f"cards.{j}.desc", f"Card {j + 1} text", card.get("desc"),
                             max_chars=160, multiline=True, optional=True))
        bullets = [b for b in _list_of(card, "bullets") if isinstance(b, str)]
        for k in range(min(len(bullets) + 1, _MAX_BULLETS)):
            out.append(_spec(f"cards.{j}.bullets.{k}", f"Card {j + 1} · point {k + 1}",
                             bullets[k] if k < len(bullets) else "", max_chars=90,
                             optional=spare or k >= len(bullets) or k > 0))
    return out


def _step_specs(page: dict) -> list[dict]:
    steps = [s for s in _list_of(page, "steps") if isinstance(s, dict)]
    out: list[dict] = []
    for j in range(min(len(steps) + 1, _MAX_STEPS)):
        step = steps[j] if j < len(steps) else {}
        spare = j == len(steps)
        out.append(_spec(f"steps.{j}.title", f"Step {j + 1} title", step.get("title"),
                         max_chars=40, optional=spare))
        out.append(_spec(f"steps.{j}.desc", f"Step {j + 1} text", step.get("desc"),
                         max_chars=160, multiline=True, optional=True))
    return out


def _bullet_specs(page: dict, *, cap: int, label: str = "Point") -> list[dict]:
    bullets = [b for b in _list_of(page, "bullets") if isinstance(b, str)]
    return [_spec(f"bullets.{k}", f"{label} {k + 1}", bullets[k] if k < len(bullets) else "",
                  max_chars=90, optional=True)
            for k in range(min(len(bullets) + 1, cap))]


def _fact_label(path: str) -> str:
    """How a supplied fact is named to the user — the spec's ``fact_labels``
    (the same words the planner's needs use), never a second copy here."""
    return str(pl.load_spec()["fact_labels"].get(path, path))


def _contact_specs(page: dict) -> list[dict]:
    contact = page.get("contact") if isinstance(page.get("contact"), dict) else {}
    return [_spec(f"contact.{k}", _fact_label(f"contact.{k}"), contact.get(k),
                  max_chars=_CONTACT_MAX[k], optional=True, fact=f"contact.{k}")
            for k in CONTACT_KEYS]


def _event_rows(plan: dict, facts: dict) -> dict[int, str]:
    """``{details index: event key}`` for the flyer details code placed from
    ``facts.event`` (they come first, in ``EVENT_KEYS`` order, labelled by
    ``planner.event_detail_labels()``)."""
    event_keys = [k for k in EVENT_KEYS if (facts.get("event") or {}).get(k)]
    details = _list_of(plan, "details")
    labels = pl.event_detail_labels()
    rows: dict[int, str] = {}
    for j, key in enumerate(event_keys):
        if j < len(details) and isinstance(details[j], dict) \
                and details[j].get("label") == labels[key]:
            rows[j] = key
    return rows


def _flyer_specs(plan: dict, facts: dict) -> list[dict]:
    out = [_spec("headline", "Headline", plan.get("headline"), max_chars=60),
           _spec("highlight", "Highlighted words (copied from the headline)",
                 plan.get("highlight"), max_chars=40, optional=True),
           _spec("subhead", "Subhead", plan.get("subhead"), max_chars=160, multiline=True,
                 optional=True)]
    details = [d for d in _list_of(plan, "details") if isinstance(d, dict)]
    events = _event_rows(plan, facts)
    for j in range(min(len(details) + 1, _MAX_DETAILS)):
        row = details[j] if j < len(details) else {}
        if j in events:
            out.append(_spec(f"details.{j}.value", _s(row.get("label")) or "Detail", row.get("value"),
                             max_chars=60, optional=True, fact=f"event.{events[j]}"))
            continue
        out.append(_spec(f"details.{j}.label", f"Detail {j + 1} label", row.get("label"),
                         max_chars=20, optional=True))
        out.append(_spec(f"details.{j}.value", f"Detail {j + 1}", row.get("value"),
                         max_chars=60, optional=True))
    out += _bullet_specs(plan, cap=_MAX_FLYER_BULLETS)
    cta = plan.get("cta") if isinstance(plan.get("cta"), dict) else {}
    out += [_spec("price_line", _fact_label("price_line"), plan.get("price_line"), max_chars=80,
                  optional=True, fact="price_line"),
            _spec("cta.label", _fact_label("cta.label"), cta.get("label"), max_chars=40,
                  optional=True, fact="cta.label"),
            _spec("cta.url", _fact_label("cta.url"), cta.get("url"), max_chars=200,
                  optional=True, fact="cta.url")]
    return out + _contact_specs(plan)


def page_specs(ctype: str, plan: dict, index: int, template: str, page: dict,
               facts: dict) -> list[dict]:
    """Every slot one page offers, with its ``fact`` path when it shows a
    supplied fact (else ``None``)."""
    if ctype == "flyer":
        return _flyer_specs(plan, facts)
    if template == "cover":
        return [_spec("title", "Title", page.get("title"), max_chars=60),
                _spec("highlight", "Highlighted words (copied from the title)",
                      page.get("highlight"), max_chars=40, optional=True),
                _spec("subtitle", "Subtitle", page.get("subtitle"), max_chars=160,
                      multiline=True, optional=True)]
    if template == "card_grid":
        return _heading_specs(page) + _card_specs(page)
    if template == "steps":
        return _heading_specs(page) + _step_specs(page)
    if template == "testimonial":
        has_t = bool(facts.get("testimonial"))
        return [_spec("quote", "Quote", page.get("quote"), max_chars=300, multiline=True,
                      fact="testimonial.quote" if has_t else None),
                _spec("author", "Who said it", page.get("author"), max_chars=60,
                      fact="testimonial.author" if has_t else None),
                _spec("role", "Their role", page.get("role"), max_chars=80, optional=True,
                      fact="testimonial.role" if has_t else None)]
    if template == "cta_contact":
        # The supplied call-to-action label is placed by code as the closing
        # heading: while it is there, the slot IS that fact (an edit updates it
        # and so survives re-placement), as the flyer's call-to-action slot is.
        label = _s((facts.get("cta") or {}).get("label"))
        on_heading = bool(label) and pl._norm(_s(page.get("heading"))) == pl._norm(label)
        return [_spec("heading", "Closing heading", page.get("heading"), max_chars=60,
                      fact="cta.label" if on_heading else None),
                _spec("highlight", "Highlighted words (copied from the heading)",
                      page.get("highlight"), max_chars=40, optional=True),
                _spec("body", "Closing text", page.get("body"), max_chars=240, multiline=True)
                ] + _contact_specs(page)
    if template == "feature":
        return _heading_specs(page) + _bullet_specs(page, cap=_MAX_BULLETS)
    return []


# --------------------------------------------------------------------------- #
# Whose words — origin "user" | "brand" | "agent"
#   user  — a value placed from the user's facts, a line that is the user's own
#           words verbatim (their copy, a span quoted in the brief, an answer to
#           the planner's questions), or anything the user typed into a slot;
#   brand — the contact website taken from the brand kit;
#   agent — everything else on a plan the model wrote (``source: "llm"``).
# --------------------------------------------------------------------------- #

def word_key(text: str) -> str:
    """A short fingerprint of a value the user typed (normalised). The run
    keeps these, not the words, so remembering whose words a slot holds costs
    a few bytes per edit whatever the copy's length."""
    return hashlib.sha256(pl._norm(text).encode("utf-8")).hexdigest()[:16]


def _users_pool(facts: dict, brief: str, answers: Optional[dict]) -> list[str]:
    """The user's own words, normalised: their copy parts, spans quoted in the
    brief, and every answer they gave (each line of a list answer)."""
    texts = list(pl.copy_requirements(brief or "", facts))
    for value in (answers or {}).values():
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            texts += [ln for ln in str(item).splitlines() if isinstance(item, (str, int, float))]
    return [pl._norm(x) for x in texts if str(x).strip()]


def _fact_value(facts: dict, contact: dict, path: str) -> str:
    group, _, field = path.partition(".")
    if group == "contact":
        return _s(contact.get(field))
    if not field:
        return _s(facts.get(group))
    node = facts.get(group)
    return _s(node.get(field)) if isinstance(node, dict) else ""


def _origin(spec: dict, *, source: str, user_words: set[str], pool: list[str],
            hard: list[str], facts: dict, contact: dict, brand_website: str) -> str:
    value = spec["value"]
    if not value.strip():
        return "user" if source == "manual" else "agent"
    norm = pl._norm(value)
    supplied_site = _s((facts.get("contact") or {}).get("website"))
    if (spec["fact"] == "contact.website" and not supplied_site and brand_website
            and norm == pl._norm(brand_website)):
        return "brand"         # stamped from the brand kit, not typed by the user
    if source == "manual":
        return "user"          # no word on a manual plan was written by the agent
    if spec["fact"] and norm == pl._norm(_fact_value(facts, contact, spec["fact"])):
        return "user"          # the supplied fact, as given
    if hard and _only_supplied(value, hard):
        return "user"          # nothing but supplied facts, placed by code (CTA, event, price)
    if word_key(value) in user_words:
        return "user"
    if pool and pl._users_words_only(value, pool, hard):
        return "user"
    return "agent" if source == "llm" else "user"


def _only_supplied(value: str, hard: list[str]) -> bool:
    """True when ``value`` is made of supplied fact values alone (with only
    separators between them) — e.g. a closing body that is the CTA link, a
    cover subtitle that is the event date and price line."""
    rest = value
    for fact in sorted((h for h in hard if h), key=len, reverse=True):
        rest = rest.replace(fact, " ")
    return rest != value and not re.sub(r"[\s·,;:|/–—-]+", "", rest)


# --------------------------------------------------------------------------- #
# The view
# --------------------------------------------------------------------------- #

def _page_title(template: str, page: dict, ctype: str) -> str:
    text = _s(page.get("headline") if ctype == "flyer" else
              page.get("title") if template == "cover" else page.get("heading")).strip()
    return text or _TEMPLATE_TITLES.get(template, template.replace("_", " ").title())


def _page_image(ctype: str, template: str, page: dict) -> dict:
    """``photo`` (a generated scene, described by the page's ``bg``) or
    ``brand_background`` (the brand's own background — the closing band and
    every page without an image slot)."""
    if _slot_source(template) == "photo":
        return {"kind": "photo", "scene": _s(page.get("bg")).strip()}
    return {"kind": "brand_background", "scene": None}


def content_body(ctype: str, plan: dict) -> dict:
    """The reader-facing part of a plan (what copy checks walk)."""
    if ctype == "flyer":
        keys = ("headline", "highlight", "subhead", "details", "bullets", "price_line",
                "cta", "contact")
        return {k: plan.get(k) for k in keys if k in plan}
    return {"cover": plan.get("cover") or {}, "pages": plan.get("pages") or []}


def _need_rows(ctype: str, plan: dict, facts: dict, brand_website: str) -> list[dict]:
    pages = document_pages(ctype, plan)
    closing = next((i for i, t, _p in pages if t == "cta_contact"), None)
    testimonial = next((i for i, t, _p in pages if t == "testimonial"), None)
    selectors = {"cover": 0, "flyer": 0, "closing": closing, "testimonial": testimonial}
    contact = pl._stamped_contact(facts, brand_website)
    rows = []
    for need in plan.get("needs") or []:
        if not isinstance(need, dict) or not need.get("key"):
            continue
        key = str(need["key"])
        targets = _NEED_TARGETS.get(key, (None, None))
        target = targets[1] if ctype == "flyer" else targets[0]
        page_index = selectors.get(target[0]) if target else None
        rows.append({
            "key": key, "label": str(need.get("label") or key),
            "page_index": page_index,
            "slot_keys": list(target[1]) if target and page_index is not None else [],
            "status": "filled" if pl._supplied(key, facts, contact) else "open",
        })
    return rows


def slot_view(ctype: str, plan: dict, *, facts: Optional[dict] = None, brief: str = "",
              brand_website: str = "", paper_size: Optional[str] = None,
              user_words: Optional[list[str]] = None,
              answers: Optional[dict] = None) -> dict:
    """The fields the API adds to a brochure/flyer plan for the client:
    ``slot_pages`` (one entry per plan page in print order, each slot with its
    ``origin`` — see above), ``needs`` rows with ``page_index`` /
    ``slot_keys`` / ``status``, ``unplaced_copy`` recomputed against the
    current words, ``left_out`` and ``dropped_copy`` (as the planner gave
    them), ``paper_size`` and ``image_count`` (plus ``variant`` for a flyer).
    ``answers`` are the user's intake answers and answers to the planner's
    questions. The stored plan is not changed."""
    f = pl.clean_facts(facts)
    source = str(plan.get("source") or "")
    words = {w for w in (user_words or []) if isinstance(w, str)}
    pool = _users_pool(f, brief, answers)
    contact = pl._stamped_contact(f, brand_website)
    hard = pl._hard_facts(ctype, f, contact)
    slot_pages = []
    for index, template, page in document_pages(ctype, plan):
        slots = []
        for spec in page_specs(ctype, plan, index, template, page, f):
            origin = _origin(spec, source=source, user_words=words, pool=pool, hard=hard,
                             facts=f, contact=contact, brand_website=brand_website)
            slots.append({k: v for k, v in spec.items() if k != "fact"} | {"origin": origin})
        slot_pages.append({"index": index, "title": _page_title(template, page, ctype),
                           "template": template, "slots": slots,
                           "image": _page_image(ctype, template, page)})
    body = content_body(ctype, plan)
    wanted = pl._dedup([x for x in (plan.get("unplaced_copy") or []) if isinstance(x, str)]
                       + list(f.get("final_copy", [])))
    view = {
        "slot_pages": slot_pages,
        "needs": _need_rows(ctype, plan, f, brand_website),
        "unplaced_copy": pl.missing_verbatim(body, wanted),
        "left_out": [n for n in plan.get("left_out") or [] if isinstance(n, dict)],
        "dropped_copy": [x for x in plan.get("dropped_copy") or [] if isinstance(x, str)],
        "paper_size": paper_size,
        "image_count": image_count(ctype, plan),
    }
    if ctype == "flyer":
        view["variant"] = plan.get("variant")
    return view


# --------------------------------------------------------------------------- #
# The way back — slot edits onto the plan
# --------------------------------------------------------------------------- #

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_text(value: Any, *, multiline: bool) -> str:
    """A slot value as stored: control characters removed, single-line slots
    kept on one line, outer whitespace trimmed."""
    text = _CONTROL.sub("", value if isinstance(value, str) else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not multiline:
        text = re.sub(r"\s*\n\s*", " ", text)
    return text.strip()


def _set_fact(facts: dict, path: str, value: str) -> None:
    group, _, field = path.partition(".")
    if not field:
        facts[group] = value
        return
    node = facts.get(group) if isinstance(facts.get(group), dict) else {}
    node = dict(node)
    node[field] = value
    facts[group] = node


def _new_item(list_key: str) -> Any:
    return {"cards": {"title": "", "bullets": [], "initials": ""},
            "steps": {"title": "", "desc": ""},
            "details": {"label": "", "value": ""}}.get(list_key, "")


def _set_path(page: dict, key: str, value: str) -> None:
    """Write ``value`` at a slot path, appending a list item when the index is
    the list's length (the spare slot)."""
    parts = key.split(".")
    node: Any = page
    for depth, part in enumerate(parts):
        last = depth == len(parts) - 1
        if isinstance(node, list):
            i = int(part)
            if i == len(node):
                node.append("" if last else _new_item(parts[depth - 1]))
            if last:
                node[i] = value
                return
            node = node[i]
            continue
        if last:
            node[part] = value
            return
        nxt = parts[depth + 1]
        if part not in node or not isinstance(node[part], (dict, list)):
            node[part] = [] if nxt.isdigit() else {}
        node = node[part]


def _prune(ctype: str, plan: dict) -> None:
    """Drop the items an edit emptied: blank bullets, cards with neither a
    title nor a point, steps with neither title nor text, flyer details with no
    value."""
    for _i, _t, page in document_pages(ctype, plan):
        if isinstance(page.get("cards"), list):
            cards = []
            for card in page["cards"]:
                if not isinstance(card, dict):
                    continue
                card["bullets"] = [b for b in _list_of(card, "bullets") if isinstance(b, str) and b.strip()]
                if _s(card.get("title")).strip() or card["bullets"] or _s(card.get("desc")).strip():
                    cards.append(card)
            page["cards"] = cards
        if isinstance(page.get("steps"), list):
            page["steps"] = [s for s in page["steps"] if isinstance(s, dict)
                             and (_s(s.get("title")).strip() or _s(s.get("desc")).strip())]
        if isinstance(page.get("bullets"), list):
            page["bullets"] = [b for b in page["bullets"] if isinstance(b, str) and b.strip()]
        if ctype == "flyer" and isinstance(page.get("details"), list):
            page["details"] = [d for d in page["details"] if isinstance(d, dict)
                               and _s(d.get("value")).strip()]


def _refresh_initials(before: dict, after: dict, ctype: str) -> None:
    """A card whose title changed (or that has none) gets initials from its
    title. Initials are not a slot the user edits, so a badge that still spelt
    the old title would be a mistake nobody could fix."""
    old_pages = {i: p for i, _t, p in document_pages(ctype, before)}
    for i, _t, page in document_pages(ctype, after):
        old_cards = _list_of(old_pages.get(i, {}), "cards")
        for j, card in enumerate(_list_of(page, "cards")):
            if not isinstance(card, dict):
                continue
            old = old_cards[j] if j < len(old_cards) and isinstance(old_cards[j], dict) else {}
            title = _s(card.get("title"))
            if title != _s(old.get("title")) or not _s(card.get("initials")):
                card["initials"] = pl._initials(title)[:3]


def place_facts(ctype: str, plan: dict, facts: dict, brand_website: str, *,
                old_facts: Optional[dict] = None) -> None:
    """Re-run the code placement of the user's facts on an edited plan, the
    same rules the planner applies: contact (+ the brand kit website) on the
    closing page / flyer, a supplied testimonial on its page, event details and
    the price line on the cover subtitle when the copy left them out, the CTA
    label as the closing heading and its link at the end of the closing text;
    for a flyer the event rows first, then the price line and CTA.

    ``old_facts`` are the facts the plan was last placed from — they say which
    flyer details rows (and which CTA label) are code-placed, so a row or
    label the model wrote is kept and a stale fact is not."""
    old = pl.clean_facts(old_facts if old_facts is not None else facts)
    contact = pl._stamped_contact(facts, brand_website)
    if ctype == "flyer":
        event = facts.get("event") or {}
        placed = _event_rows(plan, old)
        keep = [d for j, d in enumerate(_list_of(plan, "details"))
                if isinstance(d, dict) and j not in placed
                and not (event and _s(d.get("label")).lower() in pl.event_detail_aliases())]
        labels = pl.event_detail_labels()
        rows = [{"label": labels[k], "value": v} for k, v in event.items()]
        plan["details"] = (rows + keep)[:_MAX_DETAILS]
        plan["price_line"] = facts.get("price_line", "")
        fcta = facts.get("cta") or {}
        prev = plan.get("cta") if isinstance(plan.get("cta"), dict) else {}
        model_label = "" if (old.get("cta") or {}).get("label") else _s(prev.get("label"))
        plan["cta"] = {"label": fcta.get("label") or model_label, "url": fcta.get("url", "")}
        plan["contact"] = contact
        return
    t = facts.get("testimonial")
    cover = plan.get("cover") if isinstance(plan.get("cover"), dict) else {}
    cover.setdefault("subtitle", "")
    plan["cover"] = cover
    for page in plan.get("pages") or []:
        if not isinstance(page, dict):
            continue
        if page.get("template") == "cta_contact":
            page["contact"] = dict(contact)
            page.setdefault("heading", "")
            page.setdefault("body", "")
        elif page.get("template") == "testimonial" and t:
            page.update({"quote": t["quote"], "author": t["author"], "role": t.get("role", "")})
    pl._place_brochure_facts(content_body(ctype, plan), facts)


def _fix_highlights(ctype: str, plan: dict) -> None:
    pl._fix_highlights(content_body(ctype, plan) if ctype == "brochure" else plan)


def fact_edits(ctype: str, plan: dict, facts: Optional[dict], edits: list[dict]) -> list[dict]:
    """The edits that write a supplied FACT (a contact detail, a testimonial,
    the call to action, an event detail, the price line): ``[{page_index,
    slot_key, fact, value}]``, value cleaned as it will be stored. The API
    holds each to that fact's own checks before anything is saved."""
    f = pl.clean_facts(facts)
    offered = {index: {s["key"]: s for s in page_specs(ctype, plan, index, template, page, f)}
               for index, template, page in document_pages(ctype, plan)}
    out: list[dict] = []
    for edit in edits or []:
        specs = offered.get(edit.get("index")) or {}
        for slot in edit.get("slots") or []:
            spec = specs.get(slot.get("key"))
            if spec and spec["fact"]:
                out.append({"page_index": edit.get("index"), "slot_key": spec["key"],
                            "fact": spec["fact"],
                            "value": clean_text(slot.get("value"), multiline=spec["multiline"])})
    return out


def apply_slot_edits(ctype: str, plan: dict, facts: Optional[dict], edits: list[dict], *,
                     new_facts: Optional[dict] = None,
                     brand_website: str = "") -> tuple[dict, dict, list[str]]:
    """Apply ``edits`` (``[{"index", "slots": [{"key", "value"}]}]``, changed
    slots only) to a COPY of ``plan``. Returns ``(plan, facts, typed)`` —
    ``typed`` is every non-empty value the user wrote into a plan slot (so
    their origin reads "user" from now on).

    ``facts`` are the run's facts the client's view was built from;
    ``new_facts`` (the client sends the full set with every save) replace them
    before the edits land. A key must be one the slot view offers for that page
    (spare slots included), else :class:`SlotEditError`. A slot that shows a
    supplied fact updates the facts; the facts are then placed again by code."""
    before = plan
    plan = copy.deepcopy(plan)
    old_f = pl.clean_facts(facts)
    offered = {index: {s["key"]: s for s in page_specs(ctype, before, index, template, page, old_f)}
               for index, template, page in document_pages(ctype, before)}
    live = {index: page for index, _t, page in document_pages(ctype, plan)}
    f = pl.clean_facts(new_facts) if new_facts is not None else dict(old_f)
    typed: list[str] = []
    for edit in edits or []:
        index = edit.get("index")
        if index not in offered:
            raise SlotEditError(f"This {ctype} has no page {index}.")
        for slot in edit.get("slots") or []:
            key = slot.get("key")
            spec = offered[index].get(key)
            if spec is None:
                raise SlotEditError(f"Page {index} of this {ctype} has no text slot named "
                                    f"{str(key)[:60]!r}.")
            value = clean_text(slot.get("value"), multiline=spec["multiline"])
            if spec["fact"]:
                _set_fact(f, spec["fact"], value)
                if spec["fact"].startswith("testimonial.") or key == "heading":
                    # A fact shown in a page's own text field: the page shows
                    # exactly what was typed (and the fact, placed again by
                    # code, agrees with it).
                    _set_path(live[index], key, value)
            else:
                _set_path(live[index], key, value)
            if value:
                typed.append(value)
    f = pl.clean_facts(f)
    _refresh_initials(before, plan, ctype)   # indices still line up with ``before``
    _prune(ctype, plan)
    place_facts(ctype, plan, f, brand_website, old_facts=old_f)
    _fix_highlights(ctype, plan)
    return plan, f, typed
