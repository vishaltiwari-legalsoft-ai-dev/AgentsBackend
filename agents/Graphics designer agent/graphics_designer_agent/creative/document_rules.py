"""THE document rules for a brochure / flyer — one source, validated at import.

Two kinds of rule, two shipped files, one reader:

* **Shape** — list sizes and page counts of a plan (how many cards, points,
  steps, flyer details / points, content pages). From the ``shapes`` section
  of ``document_spec.json``. The planner validates against these, the slot
  editor offers spare slots within them, the API bounds page counts by them.
* **Paper** — what the renderer can make: the page sizes, each kind's own
  default size, the most pages and the image-call budget of one build. From
  ``render_spec.json`` (``page_sizes`` / ``documents``), the renderer's own
  validated spec (``brochure_render.SPEC``). What is OFFERED is that
  capability narrowed by the deployment's settings (``gd_paper_sizes`` /
  ``gd_default_paper_size``, env-only, see ``app.config.Settings``).

Both files are checked when this module is imported: a malformed ``shapes``
section, a kind missing from either file, or page counts the renderer cannot
make (``content_pages.max + cover_pages > max_pages``) raise
:class:`DocumentRulesError` at import — the service does not start on a bad
shipped spec. The settings are checked by :func:`check_settings` (the API
router calls it at import, so a bad env value stops startup too) and on every
:func:`paper_rules` call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import brochure_render

DOCUMENT_KINDS: tuple[str, ...] = ("brochure", "flyer")
LIST_KEYS: tuple[str, ...] = ("cards", "card_bullets", "steps", "flyer_details", "flyer_bullets")

_SPEC_FILE = Path(__file__).with_name("document_spec.json")


class DocumentRulesError(RuntimeError):
    """A shipped spec, or the deployment's settings, break the document
    rules. Raised at import / startup — a configuration error, never a
    user's."""


# --------------------------------------------------------------------------- #
# Load + validate (import time)
# --------------------------------------------------------------------------- #

def _range(value: Any, where: str) -> tuple[int, int]:
    ok = (isinstance(value, list) and len(value) == 2
          and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
          and 0 <= value[0] <= value[1])
    if not ok:
        raise DocumentRulesError(f"{where} must be [min, max] whole numbers with 0 <= min <= max, "
                                 f"not {value!r}.")
    return int(value[0]), int(value[1])


def _whole(value: Any, where: str, *, lo: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < lo:
        raise DocumentRulesError(f"{where} must be a whole number >= {lo}, not {value!r}.")
    return int(value)


def _load_shapes(spec: dict) -> tuple[dict[str, dict], dict[str, tuple[int, int]]]:
    shapes = spec.get("shapes")
    if not isinstance(shapes, dict):
        raise DocumentRulesError("document_spec.json has no 'shapes' section.")
    docs, lists = shapes.get("documents"), shapes.get("lists")
    if not isinstance(docs, dict) or not isinstance(lists, dict):
        raise DocumentRulesError("document_spec.json 'shapes' needs 'documents' and 'lists'.")
    out_lists = {k: _range(lists.get(k), f"shapes.lists.{k}") for k in LIST_KEYS}
    out_docs: dict[str, dict] = {}
    for kind in DOCUMENT_KINDS:
        d = docs.get(kind)
        if not isinstance(d, dict):
            raise DocumentRulesError(f"document_spec.json 'shapes.documents' has no {kind!r}.")
        pages = _range(d.get("content_pages"), f"shapes.documents.{kind}.content_pages")
        default = _whole(d.get("default_content_pages"),
                         f"shapes.documents.{kind}.default_content_pages", lo=1)
        if not pages[0] <= default <= pages[1]:
            raise DocumentRulesError(f"shapes.documents.{kind}.default_content_pages ({default}) "
                                     f"is outside content_pages {list(pages)}.")
        cover = _whole(d.get("cover_pages"), f"shapes.documents.{kind}.cover_pages")
        if pages[0] < 1:
            raise DocumentRulesError(f"shapes.documents.{kind}.content_pages must allow a page.")
        out_docs[kind] = {"content_pages": pages, "default_content_pages": default,
                          "cover_pages": cover}
    return out_docs, out_lists


def _load_capability(render: dict, docs: dict[str, dict]) -> dict[str, dict]:
    sizes = render.get("page_sizes")
    documents = render.get("documents")
    if not isinstance(sizes, dict) or not isinstance(documents, dict):
        raise DocumentRulesError("render_spec.json needs 'page_sizes' and 'documents'.")
    known = [s for s in sizes if not s.startswith("_")]
    out: dict[str, dict] = {}
    for kind in DOCUMENT_KINDS:
        d = documents.get(kind)
        if not isinstance(d, dict):
            raise DocumentRulesError(f"render_spec.json 'documents' has no {kind!r}.")
        default = d.get("default_page_size")
        if default not in known:
            raise DocumentRulesError(f"render_spec.json documents.{kind}.default_page_size "
                                     f"{default!r} is not one of its page_sizes.")
        max_pages = _whole(d.get("max_pages"), f"render_spec documents.{kind}.max_pages", lo=1)
        calls = _whole(d.get("image_calls"), f"render_spec documents.{kind}.image_calls")
        need = docs[kind]["content_pages"][1] + docs[kind]["cover_pages"]
        if need > max_pages:
            raise DocumentRulesError(
                f"A {kind} may have {docs[kind]['content_pages'][1]} content page(s) plus "
                f"{docs[kind]['cover_pages']} cover page(s) ({need}) by document_spec.json, but the "
                f"renderer makes at most {max_pages} (render_spec.json) — make them agree.")
        out[kind] = {"sizes": known, "default": default, "max_pages": max_pages,
                     "image_calls": calls}
    return out


_DOCS, _LISTS = _load_shapes(json.loads(_SPEC_FILE.read_text(encoding="utf-8")))
_CAPABILITY = _load_capability(brochure_render.SPEC, _DOCS)


def _kind(kind: str) -> str:
    if kind not in DOCUMENT_KINDS:
        raise ValueError(f"No document rules for {kind!r} (only {', '.join(DOCUMENT_KINDS)}).")
    return kind


# --------------------------------------------------------------------------- #
# Shape
# --------------------------------------------------------------------------- #

def shape_limits(kind: str) -> dict[str, tuple[int, int]]:
    """``{cards, card_bullets, steps, flyer_details, flyer_bullets,
    content_pages}`` → ``(min, max)`` for a ``kind`` ("brochure" | "flyer").
    ``content_pages`` counts the pages after the cover (a flyer's one page)."""
    return {**_LISTS, "content_pages": _DOCS[_kind(kind)]["content_pages"]}


def default_content_pages(kind: str) -> int:
    """The content pages planned when the user names no page count."""
    return int(_DOCS[_kind(kind)]["default_content_pages"])


def cover_pages(kind: str) -> int:
    """Pages printed before the content (a brochure's cover: 1; a flyer: 0)."""
    return int(_DOCS[_kind(kind)]["cover_pages"])


def page_count_range(kind: str) -> tuple[int, int]:
    """Printed pages a user may ask for, cover included. ``(n, n)`` = fixed."""
    lo, hi = _DOCS[_kind(kind)]["content_pages"]
    return lo + cover_pages(kind), hi + cover_pages(kind)


# --------------------------------------------------------------------------- #
# Paper (renderer capability narrowed by the deployment's settings)
# --------------------------------------------------------------------------- #

def _settings():
    from app.config import settings  # lazy: the package imports without the app

    return settings


def capability(kind: str) -> dict:
    """What the renderer can make for ``kind`` — settings ignored: ``sizes``,
    its own ``default`` size, ``max_pages``, ``image_calls`` (the most image
    calls one build may make)."""
    c = _CAPABILITY[_kind(kind)]
    return {"sizes": list(c["sizes"]), "default": c["default"], "max_pages": c["max_pages"],
            "image_calls": c["image_calls"]}


def paper_rules(kind: str) -> dict:
    """``{"offered": [...], "default": str, "max_pages": int, "image_calls": int}``.

    ``offered`` = the ``gd_paper_sizes`` setting ∩ the renderer's page sizes
    (in the setting's order). ``default`` = ``gd_default_paper_size`` when it
    is offered, else the renderer's own default for ``kind`` when THAT is
    offered — always one of ``offered``. Every caller (API, run store,
    ``/types``, reference library, the build) takes the size from here, so
    they cannot disagree. :class:`DocumentRulesError` when the settings leave
    nothing valid."""
    cap = _CAPABILITY[_kind(kind)]
    s = _settings()
    wanted = [x.strip().lower() for x in str(s.gd_paper_sizes).split(",") if x.strip()]
    offered = list(dict.fromkeys(x for x in wanted if x in cap["sizes"]))
    if not offered:
        raise DocumentRulesError(
            f"gd_paper_sizes {s.gd_paper_sizes!r} names no page size the renderer can make "
            f"({', '.join(cap['sizes'])}).")
    chosen = str(s.gd_default_paper_size or "").strip().lower()
    if chosen not in offered:
        chosen = cap["default"]
    if chosen not in offered:
        raise DocumentRulesError(
            f"No default paper size for a {kind}: gd_default_paper_size "
            f"{s.gd_default_paper_size!r} and the renderer's default {cap['default']!r} are both "
            f"outside gd_paper_sizes {offered}.")
    return {"offered": offered, "default": chosen, "max_pages": cap["max_pages"],
            "image_calls": cap["image_calls"]}


def check_settings() -> None:
    """Raise :class:`DocumentRulesError` now if the deployment's paper
    settings leave any document kind without a valid offer — called at the
    API's import so a bad env value stops startup, not the first request."""
    for kind in DOCUMENT_KINDS:
        paper_rules(kind)
