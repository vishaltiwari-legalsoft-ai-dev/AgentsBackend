"""The work tabs (v2, S4) in her sheet — one tab per kind of work she
confirmed in Agent Hub ("Make these tabs"), named by her, each kept filled
with the open conversations of that kind. Pure: it reads her choice, routes
conversations, and builds cell text and ``batchUpdate`` requests;
``sheet_writer`` does the I/O and ``pipeline`` decides when. No model is
called anywhere here. (The panel's side — her list, its name rules, its
status block — is S5's ``work_tabs``; this module is the sheet's side.)

**What she chose** is the connection document's ``tabs.items[]`` (written by
the panel, S5): an ``id``, her ``name``, an ``about``, whether it was a
suggestion she kept (``key`` set, with its verified ``signals`` copied onto
the item) or a tab of her own (``key`` null), and a ``state``. The panel
writes ``being_made`` and ``off``; this slice writes every other state, with
``state_at``, ``sheet_id``, ``open`` and ``your_move`` (:func:`items_patch`)
— and never anything on an ``off`` item.

**Routing** (:func:`best_tab`, the one rule): each open conversation goes to
at most one work tab, by code, from facts the build already holds.

* A suggested tab is matched by the VERIFIED signals on its item: a keyword
  against the conversation's subjects (``profile.keyword_matches``, whole
  words, the same matcher the Profiler measured the signal with), a domain
  against the registrable domain of the other side's address
  (``profile.sender_domain``). Never looked up in the stored proposal, so a
  later proposal cannot take a tab's signals away. One with no readable
  signal is matched as a tab of her own, by its name and about.
* A tab of her own is matched by the content words of its name and about
  (:func:`own_words`: lower-cased, stop words and generic words out, at
  least :data:`OWN_WORD_MIN_CHARS` letters) as WHOLE words of a subject — a
  plural ending is allowed, nothing else (:func:`own_word_pattern`), so
  "plan" never takes "planet".
* A tab's score is the sum of the precisions of the signals that matched;
  a word of her own counts :data:`OWN_WORD_PRECISION`. Best score wins;
  a tie goes to the higher single precision, then to the tab she listed
  first. Nothing matched: no work tab.

**Whose tab it is** is the focus tabs' pattern exactly: spreadsheet
developer metadata ``agentos.a12.work.<tab id>`` holds the tab's sheet id,
and a tab with that id is the agent's whatever it is called now. A marker
whose tab is gone: she deleted it. A tab of that title no marker names:
hers (``claimed``). Created whole in one atomic batch, marker last, under
an id clear of every id any ``agentos.a12.*`` marker names.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from datetime import datetime

from . import focus_tabs, sheet_style, work_tabs, worktree
from .focus_tabs import WIDTH, _line, dated_when, due_text, same_title, waited_when
from .profile import (
    GENERIC_KEYWORDS, SIGNAL_DOMAIN, SIGNAL_KEYWORD,
    keyword_matches, sender_domain,
)
from .sheet_layout import (
    CATEGORY_LABELS, STATUS_NOTHING_ASKED, FOCUS_ACT_TAB, FOCUS_FIRST_ROW, FOCUS_HEADER_ROW, FOCUS_LONG_TAB, FOCUS_MORE, FOCUS_NO_ACTION,
    FOCUS_PENDING_HOW, FOCUS_PENDING_STORY, FOCUS_PROTECTION_NOTE,
    FOCUS_READING_PREFIX, FOCUS_SHOWING_FIRST, WORK_ACTION_FYI, WORK_CHASE_HINT,
    WORK_COLUMN_WRAPS, WORK_GRID_ROWS, WORK_HEADERS, WORK_HOW, WORK_HOW_EMPTY, WORK_MARKER_PREFIX,
    WORK_NOTHING_FOR_YOU, WORK_PAUSED, WORK_PAUSED_NEVER, WORK_PICKED_OWN, WORK_PICKED_SUGGESTED,
    WORK_STATUS_YOUR_MOVE, WORK_STORY_EMPTY, WORK_STORY_MANY, WORK_STORY_MANY_NONE, WORK_STORY_MANY_ONE,
    WORK_STORY_NONE_READING, WORK_STORY_ONE_NEEDS, WORK_STORY_ONE_NOT, WORK_WHEN_FYI, WORK_WHEN_SENT_MANY,
    WORK_WHEN_SENT_ONE, WORK_WHEN_SENT_TODAY,
)
from .triage import NEEDS_REVIEW
from .worktree import (
    STATUS_CHASING, STATUS_OVERDUE_REPLY, STATUS_WAITING_ON_THEM, STATUS_WAITING_ON_US,
    YOUR_MOVE_STATUSES, Process,
)

# --------------------------------------------------------------------------- #
# States — the shapes file's enum, shared by ``tabs.items[].state`` and
# ``work_tabs[id].state``
# --------------------------------------------------------------------------- #

#: She confirmed it (or turned it on again, or asked for it back) and the
#: agent has not made it yet. The panel's word; the next fire makes it.
BEING_MADE = "being_made"
#: Made, and not yet filled by a build that landed.
FILLING = "filling"
#: Made and filled: the agent keeps it current.
OURS = focus_tabs.OURS
#: She turned it off in the panel: nothing is written after one "Paused"
#: stamp, and nothing is deleted.
OFF = focus_tabs.OFF
#: She deleted it in Sheets. Never made again — unless the panel sends
#: :data:`BEING_MADE` again ("Bring it back").
DELETED = focus_tabs.DELETED
#: A tab of that title is hers (or is one of the agent's own names): the
#: agent did not make one.
CLAIMED = focus_tabs.CLAIMED
#: Making it was refused or unanswered; the next hourly check tries again.
FAILED = focus_tabs.FAILED
#: Internal only: no tab, no marker, no clash — set-up makes one.
ABSENT = focus_tabs.ABSENT
STATES: tuple[str, ...] = (BEING_MADE, FILLING, OURS, OFF, DELETED, CLAIMED, FAILED)
#: The states in which a tab is wanted on the sheet and kept filled.
LIVE = frozenset({BEING_MADE, FILLING, OURS})
#: The states in which the agent may make the tab (again) when it finds none.
MAKEABLE = frozenset({BEING_MADE, FILLING, OURS, CLAIMED, FAILED})

SOURCE_SUGGESTED, SOURCE_OWN = "suggested", "own"

#: A tab id as the panel makes them (``t_<10 hex>``), read loosely: it goes
#: into a marker key, a map key on the connection document and a route's
#: ``t``, so nothing but these characters is accepted.
TAB_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
#: Sheets' own limit on a tab title.
TITLE_MAX_CHARS = 100
#: The most conversations a work tab lists. The true count is said on the
#: tab, stored, and shown on the Dashboard either way.
WORK_MAX_ROWS = 200
#: The last row a write touches: three head rows, a full tab of
#: conversations, the blank row and the two footer lines.
LAST_ROW = FOCUS_HEADER_ROW + WORK_MAX_ROWS + 1 + 2
#: The sheet id a new work tab asks for — stepped over when taken.
PREFERRED_SHEET_ID = 712500
#: Titles a work tab may never take: the agent's six own tabs. One of them
#: asked for is ``claimed`` — the panel refuses them too.
FIXED_TITLES: tuple[str, ...] = (*focus_tabs.RESERVED_TITLES, FOCUS_ACT_TAB, FOCUS_LONG_TAB)

# --------------------------------------------------------------------------- #
# Routing constants
# --------------------------------------------------------------------------- #

#: ``tv`` on every route this rule writes. Bump it with any change to the
#: rule below so a stored route can be told from one of another rule.
ROUTING_VERSION = "rules-1"
#: ``ts`` on every route this rule writes (``firestore_repo.ROUTE_BY_RULE``,
#: pinned by a test). A route she chose (``user``) is never written over.
ROUTED_BY_RULE = "rule"
#: The shortest word of a tab's name or about that is matched.
OWN_WORD_MIN_CHARS = 4
#: What one word of her own tab weighs against a measured signal's
#: precision: a word she chose, with nothing measured behind it, counts as
#: an even chance — so one strong measured signal (0.9) beats one word, and
#: two of her words (1.0) beat it.
OWN_WORD_PRECISION = 0.5
#: Words that say nothing about a kind of work, beside the Profiler's own
#: generic list (``profile.GENERIC_KEYWORDS``).
STOP_WORDS: frozenset[str] = frozenset(
    """about above after again against also because been before being below between both
    could does doing down during each from further have having here into itself just more
    most must only other ours over same should some such than that their theirs them then
    there these they this those through very what when where which while whom will with
    would your yours mine kind kinds sort sorts stuff thing things""".split()
)
_WORDS = re.compile(r"[^\W\d_]+")


# --------------------------------------------------------------------------- #
# What she chose
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Item:
    """One entry of ``tabs.items[]``, read with defaults. ``order`` is its
    place in her list: the tie-break, and the order tabs are made in."""

    id: str
    name: str
    about: str
    source: str
    key: str | None
    state: str
    order: int
    #: A kept suggestion's verified signals, as S5 copied them onto the item.
    signals: tuple = ()
    #: The counts this slice last wrote on the item (``None``: none yet).
    open: int | None = None
    your_move: int | None = None

    @property
    def title(self) -> str:
        """The tab title her name makes: spaces normalised, Sheets' limit."""
        return " ".join(self.name.split())[:TITLE_MAX_CHARS]


def items_of(doc: dict) -> list[Item]:
    """``tabs.items`` of a connection document, every field read with a
    default. An entry with no usable id or name, or one whose id came
    before, is left out — it can name no tab."""
    tabs = (doc or {}).get("tabs")
    raw = tabs.get("items") if isinstance(tabs, dict) else None
    out: list[Item] = []
    seen: set[str] = set()
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        tab_id, name = entry.get("id"), entry.get("name")
        if not isinstance(tab_id, str) or not TAB_ID.fullmatch(tab_id) or tab_id in seen:
            continue
        if not isinstance(name, str) or not " ".join(name.split()):
            continue
        seen.add(tab_id)
        key = entry.get("key")
        about = entry.get("about")
        signals = entry.get("signals")
        out.append(Item(
            id=tab_id, name=name, about=about if isinstance(about, str) else "",
            source=str(entry.get("source") or (SOURCE_SUGGESTED if key else SOURCE_OWN)),
            key=key if isinstance(key, str) and key else None,
            state=str(entry.get("state") or ""), order=len(out),
            signals=tuple(s for s in signals if isinstance(s, dict)) if isinstance(signals, list) else (),
            open=_stored_count(entry.get("open")), your_move=_stored_count(entry.get("your_move")),
        ))
    return out


def _stored_count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


#: :attr:`ItemChange.sheet_id` left as it is.
KEEP = object()


@dataclass(frozen=True)
class ItemChange:
    """What this slice writes on one ``tabs.items[]`` entry, by id
    (:func:`items_patch`). Every field is optional."""

    #: The new state, written with ``state_at`` — only while the item still
    #: holds ``expect``, the state the caller read: the panel may have
    #: turned it off, or asked for it again, since.
    state: str | None = None
    expect: str | None = None
    #: The sheet id the tab has now (``None``: it has none), or :data:`KEEP`.
    sheet_id: object = KEEP
    #: The counts S5's card shows, written while the tab is the agent's.
    open: int | None = None
    your_move: int | None = None
    #: A rename she made in Sheets, adopted as her name for the tab — only
    #: while the item still carries ``expect_name`` (no rename in the panel
    #: since).
    name: str | None = None
    expect_name: str | None = None


def items_patch(doc: dict | None, changes: dict[str, ItemChange], *, now: datetime) -> dict | None:
    """The ``{"tabs": {"items": [...]}}`` patch that applies ``changes`` to
    ``tabs.items`` as STORED (``doc``, read inside the transaction S5's
    ``firestore_repo.change_inbox_connection`` runs), or ``None`` when
    nothing changes. Pure: the transaction re-runs it on contention.

    Only the named fields of the named items move; every other entry, every
    other field (her name, her about, the signals) and every other key of
    ``tabs`` (``version``, ``answered_at``, ``dismissed_at``) is kept exactly
    as stored — a merge replaces the list whole and nothing else. An item
    that is ``off`` now is never written."""
    tabs = (doc or {}).get("tabs") if isinstance(doc, dict) else None
    items = tabs.get("items") if isinstance(tabs, dict) else None
    if not isinstance(items, list) or not changes:
        return None
    out: list = []
    changed = False
    for entry in items:
        change = changes.get(entry.get("id")) if isinstance(entry, dict) else None
        if change is None or entry.get("state") == OFF:
            out.append(entry)
            continue
        new = dict(entry)
        if change.state and entry.get("state") == change.expect and change.state != entry.get("state"):
            new.update(state=change.state, state_at=now.isoformat())
        if change.sheet_id is not KEEP:
            new["sheet_id"] = change.sheet_id
        if new.get("state") in (FILLING, OURS):
            if change.open is not None:
                new["open"] = int(change.open)
            if change.your_move is not None:
                new["your_move"] = int(change.your_move)
        if change.name and entry.get("name") == change.expect_name:
            new["name"] = change.name
        changed = changed or new != entry
        out.append(new)
    return {"tabs": {"items": out}} if changed else None


def record_of(doc: dict, tab_id: str) -> dict:
    """``work_tabs.<tab id>`` of a connection document, read with a default."""
    records = (doc or {}).get("work_tabs")
    record = records.get(tab_id) if isinstance(records, dict) else None
    return dict(record) if isinstance(record, dict) else {}


def marker_key(tab_id: str) -> str:
    return WORK_MARKER_PREFIX + tab_id


# --------------------------------------------------------------------------- #
# Routing — the one rule
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Rule:
    """How one work tab picks its conversations. ``keywords`` and ``domains``
    are ``(value, precision)`` — a suggested tab's verified signals;
    ``words`` are a tab of her own's content words."""

    tab_id: str
    order: int
    keywords: tuple[tuple[str, float], ...] = ()
    domains: tuple[tuple[str, float], ...] = ()
    words: tuple[str, ...] = ()

    @property
    def by_words(self) -> bool:
        return bool(self.words)


def own_words(*texts: str) -> tuple[str, ...]:
    """The content words of a tab's name and about: lower-cased, at least
    :data:`OWN_WORD_MIN_CHARS` letters, neither a stop word nor one of the
    Profiler's generic words. Order kept, no repeats."""
    words: list[str] = []
    for text in texts:
        for word in _WORDS.findall(str(text or "").casefold()):
            if len(word) >= OWN_WORD_MIN_CHARS and word not in STOP_WORDS \
                    and word not in GENERIC_KEYWORDS and word not in words:
                words.append(word)
    return tuple(words)


def _singular(word: str) -> str:
    """``agencies`` → ``agency``, ``boxes`` → ``box``, ``plans`` → ``plan``;
    ``class`` and short words as they are."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("es") and word[:-2].endswith(("s", "x", "z", "ch", "sh")):
        return word[:-2]
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def own_forms(word: str) -> frozenset[str]:
    """The spellings a word of her own is matched in: its singular, ``-s``,
    ``-es``, and ``-ies`` for a ``-y`` word."""
    stem = _singular(word)
    forms = {stem, stem + "s", stem + "es"}
    if stem.endswith("y") and len(stem) > 3:
        forms.add(stem[:-1] + "ies")
    return frozenset(forms)


def _whole_words(forms) -> re.Pattern:
    body = "|".join(sorted((re.escape(form) for form in forms), key=lambda f: (-len(f), f)))
    return re.compile(rf"(?<!\w)(?:{body})(?!\w)", re.IGNORECASE)


@functools.lru_cache(maxsize=1024)
def own_word_pattern(word: str) -> re.Pattern:
    """A word of her own as a WHOLE word, any case, singular or plural and
    nothing else: ``invoice`` takes "Invoices" and never "invoiced";
    ``agency`` takes "agencies" and ``agencies`` takes "agency"; ``plan``
    never takes "planet". THE definition of a match: :class:`OwnMatcher`,
    which routing uses, gives the same answer for every word and subject."""
    return _whole_words(own_forms(word))


@dataclass(frozen=True)
class OwnMatcher:
    """A tab of her own's words, compiled once, telling which of them a
    subject carries — the same answer as asking :func:`own_word_pattern` of
    each word, at a cost that does not grow with how many words she wrote.

    Why it exists: routing asks every open conversation about every word of
    every tab. With 1,000-character descriptions (seven tabs, up to ~1,400
    distinct words) one pattern per word was ~8x slower on real prose, and
    past :func:`own_word_pattern`'s 1,024 cached patterns every search
    recompiled — 155 s for 2,000 conversations, measured 2026-12-11.

    How: a whole-word match is always one whole run of word characters, so
    each subject is split into those runs once. A plain-ASCII run is looked
    up (``by_form``) among the plain-ASCII spellings — for ASCII, "any case"
    is exactly ``str.lower``. Any other run, and the words whose spellings
    are not plain ASCII (``odd``: Unicode's case rules may match them), are
    asked of the words' own patterns (``patterns``), as
    :func:`own_word_pattern` has it — and only for a run that is some
    spelling at all (``any_word``)."""

    words: tuple[str, ...]
    #: Every spelling of every word, as one whole-word any-case pattern.
    any_word: re.Pattern
    #: A plain-ASCII spelling, lower-cased → the words it is a spelling of.
    by_form: dict
    #: The words with a spelling that is not plain ASCII, by index.
    odd: tuple[int, ...]
    patterns: tuple[re.Pattern, ...]

    def matched(self, subjects: tuple[str, ...]) -> frozenset[str]:
        """The words any of ``subjects`` carries, as whole words."""
        found: set[int] = set()
        for subject in subjects:
            for token in _WORD_RUN.findall(subject):
                if token.isascii():
                    found.update(self.by_form.get(token.lower(), ()))
                    rest = self.odd
                else:
                    rest = range(len(self.words))
                if rest and self.any_word.fullmatch(token):
                    found.update(index for index in rest
                                 if index not in found and self.patterns[index].fullmatch(token))
        return frozenset(self.words[index] for index in found)


#: A run of word characters: what a whole-word match can only ever be.
_WORD_RUN = re.compile(r"\w+")


@functools.lru_cache(maxsize=64)
def own_matcher(words: tuple[str, ...]) -> OwnMatcher:
    """The :class:`OwnMatcher` of one tab's words (:attr:`Rule.words`),
    made once per word list — a routing pass asks for at most
    :data:`work_tabs.MAX_TABS`."""
    forms = [own_forms(word) for word in words]
    by_form: dict[str, tuple[int, ...]] = {}
    odd: list[int] = []
    for index, spellings in enumerate(forms):
        if all(form.isascii() for form in spellings):
            for form in spellings:
                by_form[form.lower()] = (*by_form.get(form.lower(), ()), index)
        else:
            odd.append(index)
    return OwnMatcher(
        words=words, any_word=_whole_words({form for spellings in forms for form in spellings}),
        by_form=by_form, odd=tuple(odd), patterns=tuple(_whole_words(spellings) for spellings in forms),
    )


def _precision(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0.0 <= float(value) <= 1.0 else None


def rule_for(item: Item) -> Rule | None:
    """The rule of one tab. A kept suggestion is matched by the verified
    signals on its item; one with no signal that can be read — and every tab
    of her own — by the content words of its name and about. ``None`` when
    nothing can be matched at all (a name and about made only of short or
    generic words)."""
    keywords: list[tuple[str, float]] = []
    domains: list[tuple[str, float]] = []
    for signal in item.signals if item.key else ():
        value, precision = signal.get("value"), _precision(signal.get("precision"))
        if not isinstance(value, str) or not value.strip() or precision is None:
            continue
        if signal.get("kind") == SIGNAL_KEYWORD:
            keywords.append((value.strip().casefold(), precision))
        elif signal.get("kind") == SIGNAL_DOMAIN:
            domains.append((value.strip().casefold(), precision))
    if keywords or domains:
        return Rule(item.id, item.order, keywords=tuple(keywords), domains=tuple(domains))
    words = own_words(item.name, item.about)
    return Rule(item.id, item.order, words=words) if words else None


def rules_for(items: list[Item]) -> list[Rule]:
    """One rule per tab in ``items`` that can match anything, in her order."""
    return [rule for rule in (rule_for(item) for item in items) if rule is not None]


def score(rule: Rule, subjects: tuple[str, ...], domain: str) -> tuple[int, float, float]:
    """``(signals matched, sum of their precisions, the highest one)`` of one
    conversation against one tab. Every word of a tab of her own counts, a
    1,000-character description's too: none is dropped or capped."""
    weights: list[float] = []
    if rule.by_words:
        weights += [OWN_WORD_PRECISION] * len(own_matcher(rule.words).matched(subjects))
    for value, precision in rule.keywords:
        if any(keyword_matches(value, subject) for subject in subjects):
            weights.append(precision)
    for value, precision in rule.domains:
        if domain and domain == value:
            weights.append(precision)
    return len(weights), sum(weights), max(weights, default=0.0)


def best_tab(subjects: tuple[str, ...], domain: str, rules: list[Rule]) -> str | None:
    """THE routing rule: the id of the one work tab this conversation goes
    to, or ``None``. A tab is a candidate when at least one of its signals
    (or words) matched; the highest sum of precisions wins, a tie goes to the
    higher single precision and then to the tab listed first. Pure."""
    best: tuple[tuple[float, float, int], str] | None = None
    for rule in rules:
        matched, total, top = score(rule, subjects, domain)
        if not matched:
            continue
        key = (round(total, 6), round(top, 6), -rule.order)
        if best is None or key > best[0]:
            best = (key, rule.tab_id)
    return best[1] if best is not None else None


def domain_of(process: Process, *, own_domain: str) -> str:
    """The other side's registrable domain, as the Profiler measured its
    domain signals: ``personal`` / ``internal`` / "" never equal a signal."""
    return sender_domain(process.counterpart_address, own_domain=own_domain)


def route(processes, rules: list[Rule], *, own_domain: str) -> dict[str, str | None]:
    """``{thread id: tab id | None}`` for every conversation given."""
    if not rules:
        return {process.thread_id: None for process in processes}
    return {
        process.thread_id: best_tab(
            tuple(process.subjects) or (process.title,), domain_of(process, own_domain=own_domain), rules)
        for process in processes
    }


# --------------------------------------------------------------------------- #
# What a tab shows
# --------------------------------------------------------------------------- #

def needs_review(process: Process) -> bool:
    """Is it of the kind the agent could not read ("Needs review")? Such a
    row asks her to open it, whatever else it says."""
    return process.type_label == CATEGORY_LABELS[NEEDS_REVIEW]


def asks(process: Process, due) -> bool:
    """Does the row ask her something — an open action, a usable due date
    (``due``, :func:`worktree.focus_due`), or "Needs review"? (S7 5.3 item 2.)"""
    return bool(worktree.open_action(process)) or due is not None or needs_review(process)


def hers(process: Process) -> bool:
    """Is it her move AND does it ask her something undated? The "Waiting N
    days" rows."""
    return process.status in YOUR_MOVE_STATUSES and asks(process, None)


def nothing_asked(process: Process, due) -> bool:
    """Would it be her move, yet it asks her nothing? Shown as "Nothing
    asked": muted, at the bottom, and not one that needs her."""
    return process.status in YOUR_MOVE_STATUSES and not asks(process, due)


def theirs(process: Process) -> bool:
    """Does it wait on THEM — her message was the last (Waiting on them,
    Chasing)? Such a row asks nothing of her, whatever an older row asked."""
    return process.status in (STATUS_WAITING_ON_THEM, STATUS_CHASING)


def sent_when(process: Process, local: datetime) -> str:
    """ "Sent today" / "Sent 1 day ago" / "Sent N days ago": whole days, on
    the sheet's calendar, since the thread's last message — hers, on a row
    that waits on them."""
    days = worktree.days_waited(process, local=local)
    if days <= 0:
        return WORK_WHEN_SENT_TODAY
    return WORK_WHEN_SENT_ONE if days == 1 else WORK_WHEN_SENT_MANY.format(days=days)


def when_text(process: Process, local: datetime) -> str:
    """ "When": waiting on them, how long since she wrote; otherwise a
    usable due date in the Act tab's words; undated and hers, how long it
    has waited; else "FYI"."""
    if theirs(process):
        return sent_when(process, local)
    due = worktree.focus_due(process, local=local)
    if due is not None:
        return dated_when(due, local.date())
    return waited_when(process, local) if hers(process) else WORK_WHEN_FYI


def action_text(process: Process, due) -> str:
    """ "Next action": on a row that waits on them, what that means for her
    (S7 5.5) — never an older row's ask, never Act's "Open the email";
    otherwise the open action, Act's line for a row that asks without one
    (dated, or "Needs review"), or "Nothing is asked of you."."""
    if theirs(process):
        return WORK_CHASE_HINT if process.status == STATUS_CHASING else WORK_NOTHING_FOR_YOU
    action = worktree.open_action(process)
    if action:
        return action
    return FOCUS_NO_ACTION if due is not None or needs_review(process) else WORK_ACTION_FYI


def status_text(process: Process, due) -> str:
    """ "Status": "Nothing asked" on a row that would be her move but asks
    her nothing (:func:`nothing_asked`); else "Your move" for the
    Worktree's "Waiting on us"; "Overdue reply", "Chasing" and "Waiting on
    them" as the Worktree says them."""
    if nothing_asked(process, due):
        return STATUS_NOTHING_ASKED
    return WORK_STATUS_YOUR_MOVE if process.status == STATUS_WAITING_ON_US else process.status


#: "Next action" sentences that ask nothing of her: written as one run that
#: is not bold, under the column's bold (S7 5.5).
QUIET_ACTIONS: frozenset[str] = frozenset({WORK_NOTHING_FOR_YOU, WORK_CHASE_HINT, WORK_ACTION_FYI})
#: Their run's colour on a Midnight sheet (S7 3.4, 5.5): what asks nothing
#: of her is quiet; the chase hint, which may, is plain ink. A classic
#: sheet's run leaves the colour to the cell.
QUIET_COLOURS: dict[str, str] = {
    WORK_NOTHING_FOR_YOU: sheet_style.MUTED_TEXT,
    WORK_ACTION_FYI: sheet_style.MUTED_TEXT,
    WORK_CHASE_HINT: sheet_style.BODY_TEXT,
}


def _longest_wait_first(process: Process) -> tuple:
    if process.latest_at is None:
        return (1, 0.0, process.title.lower(), process.thread_id)
    return (0, process.latest_at.timestamp(), process.title.lower(), process.thread_id)


def order_key(process: Process, due) -> tuple:
    """Her move first: dated rows by date (overdue leads), then undated ones
    longest wait first. Then their move: "Chasing" before "Waiting on
    them", each longest wait first, whatever date they carry. Then the rest
    — "Nothing asked" among them — newest first. The same tie-breakers as
    every other tab, so the same facts are the same rows."""
    if theirs(process):
        return (2 if process.status == STATUS_CHASING else 3, 0, *_longest_wait_first(process))
    if process.status in YOUR_MOVE_STATUSES and asks(process, due):
        if due is not None:
            return (0, due.toordinal(), 0, 0.0, process.title.lower(), process.thread_id)
        return (1, 0, *_longest_wait_first(process))
    return (4, due.toordinal() if due is not None else 0, *process.recency_key())


@dataclass(frozen=True)
class WorkView:
    """One work tab's build. ``shown`` fits :data:`WORK_MAX_ROWS`, in order;
    the counts are of every conversation routed to it (the shapes file's
    definitions)."""

    shown: list[Process]
    total: int
    overdue: int = 0
    your_move: int = 0
    new_24h: int = 0

    def counts(self) -> dict[str, int]:
        return {"open": self.total, "your_move": self.your_move, "new_24h": self.new_24h,
                "overdue": self.overdue}


def view(processes: list[Process], *, local: datetime) -> WorkView:
    """The conversations routed to one tab, as it shows them."""
    today = local.date()
    dated = [(process, worktree.focus_due(process, local=local)) for process in processes]
    ordered = sorted(dated, key=lambda pair: order_key(*pair))
    return WorkView(
        shown=[process for process, _due in ordered[:WORK_MAX_ROWS]], total=len(ordered),
        overdue=sum(1 for _process, due in dated if due is not None and due < today),
        # "Need you": her move AND it asks her something. A "Nothing asked"
        # row is not counted (the story, the panel's count, the record).
        your_move=sum(1 for process, due in dated if process.status in YOUR_MOVE_STATUSES and asks(process, due)),
        new_24h=sum(1 for process, _due in dated if worktree.new_lately(process, local=local)),
    )


def _count(number: int) -> str:
    return f"{int(number):,}"


def head(built: WorkView, reading: bool, tab: str) -> tuple[str, str]:
    """Rows 1 and 2 (S7 5.5): how many are open in ``tab`` and how many need
    her (``your_move``), then what the tab holds and how a row leaves."""
    if built.total <= 0:
        if reading:
            return WORK_STORY_NONE_READING, FOCUS_READING_PREFIX + WORK_HOW_EMPTY.format(tab=tab)
        return WORK_STORY_EMPTY.format(tab=tab), WORK_HOW_EMPTY.format(tab=tab)
    if built.total == 1:
        story = (WORK_STORY_ONE_NEEDS if built.your_move else WORK_STORY_ONE_NOT).format(tab=tab)
    elif built.your_move <= 0:
        story = WORK_STORY_MANY_NONE.format(open=_count(built.total), tab=tab)
    elif built.your_move == 1:
        story = WORK_STORY_MANY_ONE.format(open=_count(built.total), tab=tab)
    else:
        story = WORK_STORY_MANY.format(open=_count(built.total), tab=tab, need=_count(built.your_move))
    if built.total > len(built.shown):
        story += FOCUS_SHOWING_FIRST.format(cap=_count(WORK_MAX_ROWS))
    how = WORK_HOW.format(tab=tab)
    return story, (FOCUS_READING_PREFIX + how if reading else how)


def content(
    built: WorkView, *, local: datetime, reading: bool, by_words: bool, tab: str,
) -> list[list[str]]:
    """A build as rows of text, row 1 first, :data:`WIDTH` wide: the story,
    how a row leaves, the header, a row a conversation, and — when there are
    any — a blank row, the over-cap line and how rows are picked. The Link
    column holds the URL; :func:`content_requests` links it. ``by_words``:
    the tab picks by its name's words, not by measured signals. ``tab`` is
    her name for it."""
    story, how = head(built, reading, tab)
    grid = [_line(story), _line(how), list(WORK_HEADERS)]
    today = local.date()
    for process in built.shown:
        due = worktree.focus_due(process, local=local)
        cells = {
            "When": when_text(process, local),
            "Next action": action_text(process, due),
            "Conversation": process.title,
            "From": process.counterpart,
            "Status": status_text(process, due),
            "Due date": due_text(due, today),
            "Link": process.latest_link,
        }
        grid.append([str(cells[name] or "") for name in WORK_HEADERS])
    if built.shown:
        footer = []
        if built.total > len(built.shown):
            footer.append(FOCUS_MORE.format(more=_count(built.total - len(built.shown))))
        footer.append(WORK_PICKED_OWN if by_words else WORK_PICKED_SUGGESTED)
        grid += [_line(""), *(_line(text) for text in footer)]
    return grid


def pending() -> list[list[str]]:
    """What a tab says between its creation and its first build."""
    return [_line(FOCUS_PENDING_STORY), _line(FOCUS_PENDING_HOW), list(WORK_HEADERS)]


def content_requests(
    sheet_id: int, grid: list[list[str]], *, stamp: str, clear_filter: bool = True,
    midnight: bool = False,
) -> list[dict]:
    """The whole rectangle, rows 1 to :data:`LAST_ROW` — the focus tabs'
    writer, a taller rectangle: her filter cleared first, text only, the
    link a text run — and each :data:`QUIET_ACTIONS` sentence one run that
    is not bold, so only what she has to do is bold in "Next action".
    ``midnight``: the focus tabs' Midnight writer (link colour, a hairline
    under each conversation row), and each quiet sentence's run in its S7
    colour (:data:`QUIET_COLOURS`)."""
    requests = focus_tabs.content_requests(
        sheet_id, grid, stamp=stamp, clear_filter=clear_filter, last_row=LAST_ROW,
        **({"midnight": True} if midnight else {}))
    column = WORK_HEADERS.index("Next action")
    for request in requests:
        for row in (request.get("updateCells") or {}).get("rows", [])[FOCUS_FIRST_ROW - 1:]:
            cell = row["values"][column]
            text = (cell.get("userEnteredValue") or {}).get("stringValue")
            if text in QUIET_ACTIONS:
                run = {"bold": False}
                if midnight:
                    run["foregroundColor"] = sheet_style.rgb(QUIET_COLOURS[text])
                cell["textFormatRuns"] = [{"startIndex": 0, "format": run}]
    return requests


def paused_text(last_written: datetime | None) -> str:
    """The one stamp a tab she turned off gets. ``last_written`` is the last
    good write in the sheet's zone, or ``None`` when it was never filled."""
    if last_written is None:
        return WORK_PAUSED_NEVER
    return WORK_PAUSED.format(when=focus_tabs.clock_text(last_written))


# --------------------------------------------------------------------------- #
# Identity, creation, rename
# --------------------------------------------------------------------------- #

def sheet_name_problem(title: str, item: Item, items: list[Item]) -> tuple[str, str] | None:
    """Would the panel refuse ``title`` — the name she gave ``item``'s tab in
    Sheets — as her name for it? S5's own per-row rules
    (``work_tabs._name_rule``, the very function the panel's PUT runs),
    then the agent's own tab names, then another of her tabs (on or off) by
    that name, in S5's codes and words. ``None``: it may become her name in
    the panel."""
    problem = work_tabs._name_rule(title)
    if problem is None and any(same_title(title, fixed) for fixed in FIXED_TITLES):
        problem = work_tabs.RESERVED_NAME, work_tabs.MSG_RESERVED.format(name=title)
    if problem is None and any(other.id != item.id and same_title(title, other.name) for other in items):
        problem = work_tabs.DUPLICATE, work_tabs.MSG_DUPLICATE.format(name=title)
    return problem


def taken_title(title: str, tabs: dict[str, int], *, besides: int | None = None) -> bool:
    """Would ``title`` clash with a tab on the sheet (other than ``besides``),
    or with one of the agent's own fixed names?"""
    if any(same_title(title, name) for name in FIXED_TITLES):
        return True
    return any(same_title(title, name) for name, sheet_id in tabs.items() if sheet_id != besides)


def standing(meta: dict, tabs: dict[str, int], tab_id: str, title: str) -> tuple[str, int | None, str]:
    """``(OURS | DELETED | CLAIMED | ABSENT, sheet id, its title now)`` from a
    ``spreadsheets.get`` answer and its ``{title: sheet id}`` — the marker
    first, exactly as :func:`focus_tabs.standing`; then a clash with any tab
    of that title (or one of the agent's own names) is ``claimed``."""
    present = {sheet_id: name for name, sheet_id in tabs.items()}
    marked = False
    for entry in (meta or {}).get("developerMetadata") or []:
        if entry.get("metadataKey") != marker_key(tab_id):
            continue
        try:
            sheet_id = int(str(entry.get("metadataValue") or ""))
        except ValueError:
            continue
        if sheet_id in present:
            return OURS, sheet_id, present[sheet_id]
        marked = True
    if marked:
        return DELETED, None, ""
    if taken_title(title, tabs):
        return CLAIMED, None, ""
    return ABSENT, None, ""


def marked(meta: dict, tabs: dict[str, int]) -> dict[str, tuple[str, int | None]]:
    """``{tab id: (OURS | DELETED, sheet id)}`` for every work tab marker on
    the sheet — what one look at the sheet says about all of them."""
    present = set(tabs.values())
    out: dict[str, tuple[str, int | None]] = {}
    for entry in (meta or {}).get("developerMetadata") or []:
        key = str(entry.get("metadataKey") or "")
        if not key.startswith(WORK_MARKER_PREFIX):
            continue
        try:
            sheet_id = int(str(entry.get("metadataValue") or ""))
        except ValueError:
            continue
        tab_id = key[len(WORK_MARKER_PREFIX):]
        if sheet_id in present:
            out[tab_id] = (OURS, sheet_id)
        else:
            out.setdefault(tab_id, (DELETED, None))
    return out


def free_sheet_id(taken: set[int], meta: dict | None = None) -> int:
    """:data:`PREFERRED_SHEET_ID`, stepped past every id a tab holds and every
    id an ``agentos.a12.*`` marker still names (``focus_tabs.marked_ids``) —
    a deleted tab's marker keeps its id, and a new tab under it would be read
    as that one."""
    blocked = set(taken) | focus_tabs.marked_ids(meta or {})
    sheet_id = PREFERRED_SHEET_ID
    while sheet_id in blocked:
        sheet_id += 1
    return sheet_id


def creation_requests(
    meta: dict, tab_id: str, title: str, *, sheet_id: int, index: int, midnight: bool = False,
) -> list[dict]:
    """The whole tab as ONE atomic batch, the focus tabs' recipe: any stale
    marker of its own dropped (a tab she deleted and asked back), the tab
    added at ``index`` under the chosen id, its look, its first words and
    header, the colour rules on "When", the edit warning, and — last — the
    marker. Classic: no tab colour, blue marks only the tab to open first.
    ``midnight``: the Act tab's Midnight look (S7's page anatomy, no
    gridlines, chip gaps and hairlines, the approved widths, wraps and
    tints), the Status words' typography, and the slate tab colour of every
    tab the agent writes (S7 3.5)."""
    *stale, marker = focus_tabs.marker_requests_for(meta, marker_key(tab_id), sheet_id)
    if midnight:
        return [
            *stale,
            {"addSheet": {"properties": {
                "sheetId": sheet_id, "title": title, "index": index,
                "gridProperties": {
                    "rowCount": WORK_GRID_ROWS, "columnCount": WIDTH, "frozenRowCount": FOCUS_HEADER_ROW,
                    "hideGridlines": True,
                },
                "tabColorStyle": {"rgbColor": sheet_style.rgb(sheet_style.AGENT_TAB_COLOR)},
            }}},
            *focus_tabs.look_requests(sheet_id, rows=WORK_GRID_ROWS, wraps=WORK_COLUMN_WRAPS, midnight=True),
            *content_requests(sheet_id, pending(), stamp="", clear_filter=False, midnight=True),
            *rule_requests(sheet_id),
            {"addProtectedRange": {"protectedRange": {
                "range": {"sheetId": sheet_id}, "description": FOCUS_PROTECTION_NOTE, "warningOnly": True,
            }}},
            marker,
        ]
    return [
        *stale,
        {"addSheet": {"properties": {
            "sheetId": sheet_id, "title": title, "index": index,
            "gridProperties": {
                "rowCount": WORK_GRID_ROWS, "columnCount": WIDTH, "frozenRowCount": FOCUS_HEADER_ROW,
            },
        }}},
        *focus_tabs.look_requests(sheet_id, rows=WORK_GRID_ROWS, wraps=WORK_COLUMN_WRAPS),
        *content_requests(sheet_id, pending(), stamp="", clear_filter=False),
        *focus_tabs.rule_requests(sheet_id),
        {"addProtectedRange": {"protectedRange": {
            "range": {"sheetId": sheet_id}, "description": FOCUS_PROTECTION_NOTE, "warningOnly": True,
        }}},
        marker,
    ]


#: Midnight's Status typography on a work tab, the Worktree's words with the
#: shared system's meaning: your move accent bold; a wait gone on too long
#: amber bold; theirs, and a row that asks nothing, muted. Text only, no fill.
_STATUS_LOOKS: tuple[tuple[str, str, bool], ...] = (
    (WORK_STATUS_YOUR_MOVE, sheet_style.WAITING_ON_US_TEXT, True),
    (STATUS_OVERDUE_REPLY, sheet_style.CHASE_TEXT, True),
    (STATUS_CHASING, sheet_style.CHASE_TEXT, True),
    (STATUS_WAITING_ON_THEM, sheet_style.WAITING_ON_THEM_TEXT, False),
    (STATUS_NOTHING_ASKED, sheet_style.MUTED_TEXT, False),
)
_STATUS_COL = WORK_HEADERS.index("Status")


def rule_requests(sheet_id: int, *, start: int = 0) -> list[dict]:
    """A Midnight work tab's conditional rules: the Act tab's ("When" tints,
    the stale stamp), then the Status words'. Built-in text conditions, so
    a ";" locale takes them."""
    requests = focus_tabs.rule_requests(sheet_id, midnight=True, start=start)
    status = {"sheetId": sheet_id, "startRowIndex": focus_tabs.FOCUS_FIRST_ROW - 1,
              "startColumnIndex": _STATUS_COL, "endColumnIndex": _STATUS_COL + 1}
    requests += [
        focus_tabs._text_rule(dict(status), "TEXT_EQ", word, sheet_style.look(None, color, bold=bold),
                              start + len(requests) + offset)
        for offset, (word, color, bold) in enumerate(_STATUS_LOOKS)
    ]
    return requests


def restyle_requests(sheet: dict, sheet_id: int) -> list[dict]:
    """S7's Midnight over a work tab made in an earlier look — classic
    (``INBOX_THEME``), or released Midnight (the S7 upgrade): the focus
    tabs' restyle exactly (compare-and-swap widths, head heights, band,
    heads and tab colour), over the work tab's taller grid. Of the rules,
    the agent's — the focus tabs' and the Status words' — are matched
    exactly and replaced by this tab's set (:func:`rule_requests`), hers
    kept first."""
    signatures = focus_tabs.agent_rule_signatures(sheet_id) | {
        sig for sig in (focus_tabs.rule_signature(r["addConditionalFormatRule"]["rule"])
                        for r in rule_requests(sheet_id)) if sig is not None
    }
    return focus_tabs.restyle_requests(
        sheet, sheet_id, rows=WORK_GRID_ROWS, color=sheet_style.AGENT_TAB_COLOR, signatures=signatures,
        rules=lambda start: rule_requests(sheet_id, start=start))


def rename_requests(sheet_id: int, title: str) -> list[dict]:
    """Her new name for a tab the agent owns, addressed by sheet id."""
    return [{"updateSheetProperties": {
        "properties": {"sheetId": sheet_id, "title": title}, "fields": "title",
    }}]


def grid_repair_requests(sheet_id: int, *, rows: int | None, columns: int | None) -> list[dict]:
    """Rows or columns she deleted from a work tab, added back."""
    return focus_tabs.grid_repair_requests(sheet_id, rows=rows, columns=columns, want_rows=WORK_GRID_ROWS)
