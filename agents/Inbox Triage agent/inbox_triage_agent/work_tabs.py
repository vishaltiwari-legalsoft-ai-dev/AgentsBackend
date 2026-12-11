"""The work tabs she confirms in the panel (v2 slice S5): the name rules the
panel shows, the ``tabs`` sub-object of the connection document, and the
status block the "Work tabs" card reads. Pure: ``pipeline`` reads and writes
the document through ``firestore_repo``; the router maps the exceptions to
statuses. Contract: ``s5-api-contract.md``; words: ``ux-tabs-screen.md``
section 4.

**What is stored** under ``tabs`` on ``inbox_triage/{user_id}``::

    {items: [{id, name, about, source, key, state, created_at, state_at,
              signals?, evidence?,        # a kept suggestion's, copied at confirmation
              sheet_id?}],                # S4's, once it has made the tab
     answered_at, dismissed_at, reconnected_at, version}

* ``id`` — ``t_`` and 8 hex digits, made here, never changed, never reused.
* ``state_at`` — when ``state`` last changed (a save sets it whenever it
  changes one; S4 must too): how long a tab has been ``being_made``.
* ``source`` — ``suggested`` (she kept one of the Profiler's, ``key`` is its
  key) or ``own`` (``key`` null).
* ``state`` — ``being_made`` (the panel asked for it; S4 has not made it
  yet), ``filling`` / ``ours`` (S4's), ``deleted`` (she deleted it in her
  sheet), ``claimed`` (a tab of hers already holds the title), ``failed``
  (S4 could not make it; it tries again), ``off`` (she left it out of her
  list: the agent stops filling it and it stays in her sheet). A tab is
  never removed from the list because she left it out.
* ``signals`` / ``evidence`` — a kept suggestion's verified routing signals,
  copied from the proposal when she confirms it, so a later proposal that
  no longer holds that kind cannot leave her tab with nothing to route by.
* ``version`` — her list's version, raised by every save and by nothing
  else (S4's state changes do not move it). A save names the version it was
  made on; one made on an older list is refused (409).

**Nothing here touches the sheet.** A tab left ``being_made`` is S4's to make.
"""

from __future__ import annotations

import secrets
import unicodedata
from datetime import datetime

from . import focus_tabs
from .profile import (
    NAME_FORBIDDEN, NAME_LEADS, NAME_MAX_CHARS, NAME_MIN_CHARS, PROFILE_VERSION, clean_for_display,
)
from .sorter import _clean

#: The most work tabs she keeps on at once (the card's ``max_tabs``).
MAX_TABS = 7
#: The longest description she may write for a tab, counted after
#: :func:`clean` (120 until 2026-12-11; raised so she can say in detail what
#: belongs in each tab). Hers only: the Profiler's own about line keeps its
#: shorter cap (``profile.SUGGESTED_ABOUT_MAX_CHARS``). Every word of it is
#: a routing word of a tab of her own (``work_views.own_words``, all of
#: them); it is shown in the panel and written nowhere in her sheet.
ABOUT_MAX_CHARS = 1000
#: The most rows a single PUT may carry before it is refused as malformed.
MAX_REQUEST_ITEMS = 50
#: The most tabs the record keeps, off ones included. Past it, the oldest
#: tabs she turned off (or deleted) are dropped from the record — never one
#: she keeps, and never anything in her sheet.
MAX_STORED_ITEMS = 30
#: Fresh proposals she may ask for in one (UTC) day.
SUGGESTS_PER_DAY = 3
#: Example subjects one answer carries at most, and their length.
EXAMPLES_MAX = 3
EXAMPLE_CHARS = 60
#: Titles no work tab may take: the agent's four tabs and the fixed tabs, from
#: the registry that owns them — a new fixed tab is reserved by being added.
RESERVED: tuple[str, ...] = (*focus_tabs.RESERVED_TITLES, *(tab.title for tab in focus_tabs.TABS))

BEING_MADE, FILLING, OURS = "being_made", "filling", "ours"
DELETED, CLAIMED, FAILED, OFF = "deleted", "claimed", "failed", "off"
STATES: tuple[str, ...] = (BEING_MADE, FILLING, OURS, DELETED, CLAIMED, FAILED, OFF)
#: States in which the tab is the agent's in her sheet, so it has a link.
LIVE: tuple[str, ...] = (FILLING, OURS)
#: States a tab she sends again leaves for ``being_made``.
RETRIED: tuple[str, ...] = (OFF, DELETED, FAILED)
SUGGESTED, OWN = "suggested", "own"

# -- the 422 codes (contract) and the spec's words (section 4) ---------------- #
TOO_SHORT, TOO_LONG, BAD_CHARACTER, LEADING_SYMBOL = "too_short", "too_long", "bad_character", "leading_symbol"
DUPLICATE, RESERVED_NAME, USED_IN_SHEET, TOO_MANY = "duplicate", "reserved", "used_in_sheet", "too_many"
FIELD_NAME, FIELD_ABOUT, FIELD_ITEMS = "name", "about", "items"

MSG_EMPTY = "Give this tab a name."
MSG_SHORT = f"Use at least {NAME_MIN_CHARS} characters."
MSG_LONG = f"Keep the name to {NAME_MAX_CHARS} characters. This one has {{n}}."
MSG_CHARS = "A tab name can't use \\ / ? * [ ] or a colon."
MSG_LEADING = "Start the name with a letter or a number."
MSG_DUPLICATE = "Two tabs can't share a name. “{name}” is already in this list."
MSG_RESERVED = "“{name}” is one of the agent's own tabs. Choose another name."
MSG_IN_SHEET = ("Your sheet already has a tab named “{name}”. Choose another name, "
                "or rename that tab in your sheet.")
MSG_ABOUT_LONG = f"Keep the description to {ABOUT_MAX_CHARS:,} characters. This one has {{n:,}}."
MSG_TOO_MANY = f"{MAX_TABS} work tabs is the most the agent keeps. Untick one to add another."
MSG_STALE = "This list was changed somewhere else since you opened it, so nothing was saved."
MSG_LIMIT = f"Asked {SUGGESTS_PER_DAY} times today. You can ask again tomorrow."
MSG_OFF = "Work tabs are not switched on for this account."
MSG_NO_EXAMPLES = "There are no examples for that suggestion."
MSG_NOT_CONNECTED = "Connect Gmail first: work tabs belong to a connected inbox."
MSG_NO_VERSION = "The list's version is missing, so nothing was saved. Reload the page and try again."
MSG_REPEATED = "Each suggestion and each tab can be in the list once, so nothing was saved."


class WorkTabsOff(Exception):
    """``INBOX_PROFILE`` does not cover the caller: the card does not exist."""

    def __init__(self) -> None:
        super().__init__(MSG_OFF)


class WorkTabsRejected(Exception):
    """One or more rows break a name rule; ``errors`` is the 422 list."""

    def __init__(self, errors: list[dict]) -> None:
        super().__init__(f"{len(errors)} work tab name error(s)")
        self.errors = errors


class WorkTabsStale(Exception):
    """Made on a list that has moved since — or naming a key or an id that
    is not in her own proposal or list. Nothing was saved."""

    def __init__(self) -> None:
        super().__init__(MSG_STALE)


class SuggestLimit(Exception):
    """She already asked :data:`SUGGESTS_PER_DAY` times today."""

    def __init__(self) -> None:
        super().__init__(MSG_LIMIT)


class ExamplesUnknown(Exception):
    """No suggestion with that key in her own proposal."""

    def __init__(self) -> None:
        super().__init__(MSG_NO_EXAMPLES)


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #

def clean(value) -> str:
    """What a name or a description is checked and stored as: format
    characters (zero-width ones, bidirectional controls) removed, line
    breaks, tabs and every other control character read as a space, runs of
    spaces collapsed, both ends trimmed. Nothing else is changed."""
    text = "".join(
        "" if unicodedata.category(ch) == "Cf" else (ch if ch.isprintable() else " ")
        for ch in str(value or "")
    )
    return " ".join(text.split())


def _name_rule(name: str) -> tuple[str, str] | None:
    """``(code, message)`` for the first per-row rule ``name`` breaks, in the
    spec's order; ``None`` when it breaks none of them. The rules that look
    at other names (duplicate, reserved, in the sheet) are the caller's."""
    if not name:
        return TOO_SHORT, MSG_EMPTY
    if len(name) < NAME_MIN_CHARS:
        return TOO_SHORT, MSG_SHORT
    if len(name) > NAME_MAX_CHARS:
        return TOO_LONG, MSG_LONG.format(n=len(name))
    if any(ch in NAME_FORBIDDEN for ch in name):
        return BAD_CHARACTER, MSG_CHARS
    if name[0] in NAME_LEADS:
        return LEADING_SYMBOL, MSG_LEADING
    return None


def _moment(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# --------------------------------------------------------------------------- #
# The record, read with defaults
# --------------------------------------------------------------------------- #

def stored(doc: dict | None) -> dict:
    """``tabs`` of a connection document as ``{items, answered_at,
    dismissed_at, reconnected_at, version}``, every key present. A document
    from before S5 has none; an item that is not a map with an id and a name
    is not one (no write of ours makes such a thing)."""
    raw = (doc or {}).get("tabs") if isinstance(doc, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    items = raw.get("items") if isinstance(raw.get("items"), list) else []
    return {
        "items": [
            dict(item) for item in items
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
            and isinstance(item.get("name"), str) and item["name"]
        ],
        "answered_at": _moment(raw.get("answered_at")),
        "dismissed_at": _moment(raw.get("dismissed_at")),
        "reconnected_at": _moment(raw.get("reconnected_at")),
        "version": _count(raw.get("version")) or 0,
    }


def proposal(profile: dict | None) -> dict[str, dict]:
    """Her stored proposal's items by key (``profile.items``, whatever its
    state: a failed re-run keeps the proposal that stood) — and none at all
    when the proposal was made by an older Profiler (``v`` is not
    :data:`profile.PROFILE_VERSION`): the status hides those, so a save or an
    examples request cannot use them either (security review S5)."""
    if not isinstance(profile, dict) or profile.get("v") != PROFILE_VERSION:
        return {}
    items = profile.get("items")
    return {
        item["key"]: item for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]
    }


def sheet_titles(doc: dict | None) -> list[tuple[str, int | None]]:
    """``(title, sheet id)`` of every tab the last ``ok`` sheet check saw
    (``sheet.tab_titles``); empty before the first such check."""
    sheet = (doc or {}).get("sheet") if isinstance(doc, dict) else None
    entries = (sheet or {}).get("tab_titles") if isinstance(sheet, dict) else None
    out: list[tuple[str, int | None]] = []
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("title"), str):
            sheet_id = entry.get("id")
            out.append((entry["title"], sheet_id if isinstance(sheet_id, int) and not isinstance(sheet_id, bool) else None))
    return out


# --------------------------------------------------------------------------- #
# A save
# --------------------------------------------------------------------------- #

def asked_rows(items: list[dict]) -> list[dict]:
    """The PUT's rows, cleaned: ``{name, about, key, id}`` each, ``about``
    ``None`` when not given. A suggestion or a tab named twice is a malformed
    request (``ValueError``): no screen sends one."""
    rows: list[dict] = []
    keys: set[str] = set()
    ids: set[str] = set()
    for item in items:
        key = item.get("key") or None
        tab_id = item.get("id") or None
        if (key is not None and key in keys) or (tab_id is not None and tab_id in ids):
            raise ValueError(MSG_REPEATED)
        keys.update([key] if key else [])
        ids.update([tab_id] if tab_id else [])
        about = item.get("about")
        rows.append({"name": clean(item.get("name")), "about": None if about is None else clean(about),
                     "key": key, "id": tab_id})
    return rows


def _new_id(taken: set[str]) -> str:
    while True:
        tab_id = f"t_{secrets.token_hex(4)}"
        if tab_id not in taken:
            return tab_id


def _matches(rows: list[dict], items: list[dict]) -> list[int | None]:
    """Which stored tab each row is: by its ``id``; else by its ``key``; else
    by its name (case and spacing ignored). Each stored tab is one row's."""
    by_id = {item["id"]: index for index, item in enumerate(items)}
    found: list[int | None] = [by_id.get(row["id"]) if row["id"] else None for row in rows]
    taken = {index for index in found if index is not None}

    def first(test) -> int | None:
        return next((index for index, item in enumerate(items) if index not in taken and test(item)), None)

    for passes in ("key", "name"):
        for position, row in enumerate(rows):
            if found[position] is not None:
                continue
            if passes == "key":
                index = first(lambda item: item.get("key") == row["key"]) if row["key"] else None
            else:
                index = first(lambda item: focus_tabs.same_title(item["name"], row["name"])) if row["name"] else None
            if index is not None:
                found[position] = index
                taken.add(index)
    return found


def _errors(rows: list[dict], items: list[dict], found: list[int | None],
            titles: list[tuple[str, int | None]]) -> list[dict]:
    """Every rule of the spec's section 4 the rows break, as the 422 list:
    at most one name error and one description error per row, then one
    ``too_many`` at the first row past :data:`MAX_TABS`."""
    errors: list[dict] = []
    for position, row in enumerate(rows):
        name = row["name"]
        problem = _name_rule(name)
        if problem is None and any(focus_tabs.same_title(name, other["name"]) for other in rows[:position]):
            problem = DUPLICATE, MSG_DUPLICATE.format(name=name)
        if problem is None and any(focus_tabs.same_title(name, title) for title in RESERVED):
            problem = RESERVED_NAME, MSG_RESERVED.format(name=name)
        if problem is None:
            index = found[position]
            own = items[index].get("sheet_id") if index is not None else None
            if any(focus_tabs.same_title(name, title) and (own is None or sheet_id != own)
                   for title, sheet_id in titles):
                problem = USED_IN_SHEET, MSG_IN_SHEET.format(name=name)
        if problem is not None:
            errors.append({"index": position, "field": FIELD_NAME, "code": problem[0], "message": problem[1]})
        if row["about"] is not None and len(row["about"]) > ABOUT_MAX_CHARS:
            errors.append({"index": position, "field": FIELD_ABOUT, "code": TOO_LONG,
                           "message": MSG_ABOUT_LONG.format(n=len(row["about"]))})
    if len(rows) > MAX_TABS:
        errors.append({"index": MAX_TABS, "field": FIELD_ITEMS, "code": TOO_MANY, "message": MSG_TOO_MANY})
    return errors


def _kept(suggestion: dict) -> dict:
    """What a kept suggestion brings to her tab: its verified signals."""
    out: dict = {}
    signals = suggestion.get("signals")
    if isinstance(signals, list):
        out["signals"] = [dict(signal) for signal in signals if isinstance(signal, dict)]
    if isinstance(suggestion.get("evidence"), str):
        out["evidence"] = suggestion["evidence"]
    return out


def merged(
    record: dict, rows: list[dict], *, version: int, offered: dict[str, dict],
    titles: list[tuple[str, int | None]], now: datetime,
) -> dict:
    """Her list after a save, as the ``tabs`` patch to write — or the
    refusal. ``record`` is :func:`stored`, ``rows`` :func:`asked_rows`,
    ``offered`` :func:`proposal`, ``titles`` :func:`sheet_titles`.

    Refused, nothing written: :class:`WorkTabsStale` when ``version`` is not
    the stored one, or a row names an ``id`` not in her list or a ``key``
    neither in her proposal nor on one of her tabs; then
    :class:`WorkTabsRejected` with every rule broken.

    Otherwise, in her order: each row is the stored tab it matches
    (:func:`_matches`) under its new name — same id, same sheet tab, same
    state, except that a tab she had turned off, deleted in her sheet, or
    that S4 could not make, goes back to ``being_made``, and so does a
    claimed one she renamed — or a new tab, ``being_made``. Then every tab
    she left out, ``off`` (a deleted one stays ``deleted``: it is not in her
    sheet). Her answer is recorded (``answered_at``, even for a list that did
    not change), a "Not now" is cleared, and ``version`` moves on."""
    if version != record["version"]:
        raise WorkTabsStale()
    items = record["items"]
    ids = {item["id"] for item in items}
    keys = {item.get("key") for item in items if item.get("key")}
    for row in rows:
        if (row["id"] and row["id"] not in ids) or (row["key"] and row["key"] not in offered and row["key"] not in keys):
            raise WorkTabsStale()
    found = _matches(rows, items)
    errors = _errors(rows, items, found, titles)
    if errors:
        raise WorkTabsRejected(errors)

    at = now.isoformat()
    out: list[dict] = []
    for row, index in zip(rows, found):
        suggestion = offered.get(row["key"]) if row["key"] else None
        if index is None:
            tab = {
                "id": _new_id(ids), "name": row["name"],
                "about": row["about"] if row["about"] is not None else clean((suggestion or {}).get("about")),
                "source": SUGGESTED if row["key"] else OWN, "key": row["key"], "state": BEING_MADE,
                "created_at": at, "state_at": at,
                **(_kept(suggestion) if suggestion else {}),
            }
            ids.add(tab["id"])
        else:
            tab = dict(items[index])
            renamed = not focus_tabs.same_title(tab["name"], row["name"])
            tab["name"] = row["name"]
            if row["about"] is not None:
                tab["about"] = row["about"]
            elif not tab.get("about") and suggestion:
                tab["about"] = clean(suggestion.get("about"))
            if row["key"]:
                tab.update(key=row["key"], source=SUGGESTED, **(_kept(suggestion) if suggestion else {}))
            state = tab.get("state")
            if state in RETRIED or state not in STATES or (state == CLAIMED and renamed):
                tab.update(state=BEING_MADE, state_at=at)
        out.append(tab)
    kept = {index for index in found if index is not None}
    for index, item in enumerate(items):
        if index not in kept:
            state = DELETED if item.get("state") == DELETED else OFF
            out.append(item if item.get("state") == state else {**item, "state": state, "state_at": at})
    return {"items": _bounded(out), "answered_at": at, "dismissed_at": None, "version": record["version"] + 1}


def _bounded(items: list[dict]) -> list[dict]:
    """At most :data:`MAX_STORED_ITEMS`: the oldest tabs that are off or
    deleted are dropped first. Never one she keeps."""
    spare = sorted(
        (index for index, item in enumerate(items) if item.get("state") in (OFF, DELETED)),
        key=lambda index: (str(items[index].get("created_at") or ""), index),
    )
    drop = set(spare[:max(0, len(items) - MAX_STORED_ITEMS)])
    return [item for index, item in enumerate(items) if index not in drop]


# --------------------------------------------------------------------------- #
# What the panel is told
# --------------------------------------------------------------------------- #

def block(record: dict, *, fixed: list[str]) -> dict:
    """The status ``tabs`` block (and the PUT's and the dismiss's answer):
    every tab whose state this code knows, in her order, as ``{id, name,
    about, source, key, state, open, your_move, gid, created_at, state_at}`` — ``gid``
    the tab's sheet id while it is the agent's in her sheet, ``open`` /
    ``your_move`` S4's counts (null until it keeps them). Never a signal, a
    sample subject or a title from her sheet. ``fixed``: the fixed tabs that
    exist, or will, for her."""
    items = []
    for item in record["items"]:
        state = item.get("state")
        if state not in STATES:
            continue
        source = item.get("source")
        sheet_id = item.get("sheet_id")
        items.append({
            "id": item["id"], "name": item["name"], "about": str(item.get("about") or ""),
            "source": source if source in (SUGGESTED, OWN) else (SUGGESTED if item.get("key") else OWN),
            "key": item.get("key") if isinstance(item.get("key"), str) and item.get("key") else None,
            "state": state, "open": _count(item.get("open")), "your_move": _count(item.get("your_move")),
            "gid": sheet_id if state in LIVE and _count(sheet_id) is not None else None,
            "created_at": _moment(item.get("created_at")), "state_at": _moment(item.get("state_at")),
        })
    return {
        "items": items, "answered_at": record["answered_at"], "dismissed_at": record["dismissed_at"],
        "reconnected_at": record["reconnected_at"], "max_tabs": MAX_TABS, "reserved": list(RESERVED),
        "fixed": list(fixed), "version": record["version"],
    }


def examples(profile: dict | None, key: str) -> list[str]:
    """At most :data:`EXAMPLES_MAX` of the stored sample subjects of HER
    suggestion ``key``, each cleaned again (format and control characters,
    whitespace) and cut to :data:`EXAMPLE_CHARS`. Third-party words: the
    caller never logs them."""
    suggestion = proposal(profile).get(key)
    if suggestion is None:
        raise ExamplesUnknown()
    subjects = suggestion.get("sample_subjects")
    # Held to the display rules on read as well (``clean_for_display``: no
    # formula lead, no HTML tag, nothing with a link, address, long digit run
    # or credential word), so a subject stored before a rule existed is too.
    out = [_clean(clean_for_display(subject), EXAMPLE_CHARS)
           for subject in (subjects if isinstance(subjects, list) else []) if isinstance(subject, str)]
    return [subject for subject in out if subject][:EXAMPLES_MAX]
