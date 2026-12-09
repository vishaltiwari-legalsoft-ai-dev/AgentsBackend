"""Per-brand SEO insights + to-do list where every item has an estimated traffic gain.

The estimate model is deliberately simple and honest: a public CTR-by-position
curve applied to the query's own impressions. Every number the dashboard shows
is labelled an estimate; the goal is ranking the work, not forecasting revenue.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, timedelta
from urllib.parse import urlparse

from . import audit, competitors, gsc_oauth, pages as pages_mod, site_brain, state, topics
from .sources import (
    CredentialMissing,
    QueryStat,
    SearchUnavailable,
    ga_discover_property,
    ga_fetch_overview,
    ga_fetch_pages,
    gsc_fetch,
    model_unavailable,
    plain_note,
)

# Aggregate organic CTR by position (rounded from public CTR studies). Position
# 11+ uses the flat tail — precision there doesn't change any ranking decision.
CTR_BY_POS = {1: 0.28, 2: 0.15, 3: 0.11, 4: 0.08, 5: 0.069, 6: 0.052, 7: 0.041, 8: 0.032, 9: 0.027, 10: 0.023}
TAIL_CTR = 0.015

MIN_IMPRESSIONS = 100          # ignore queries too small to move the needle
DECAY_DROP = 0.30              # a page is "decaying" when clicks fall 30%+
MAX_TODOS = 25                 # dashboard shows work, not a data dump

DEFAULT_BRANDS = [
    {
        "id": "legalsoft",
        "name": "Legal Soft",
        "domain": "legalsoft.com",
        "gsc_property": "sc-domain:legalsoft.com",
        "seeds": ["legal virtual assistant", "law firm answering service"],
        "enabled": True,
    }
]


def ctr_at(position: float) -> float:
    return CTR_BY_POS.get(max(1, round(position)), TAIL_CTR)


# ------------------------------- brand registry -------------------------------
#
# ONE Firestore document, ``seo_geo/brands``, holding the whole list — read by
# a2, a9 (Blog Writer), a10 (GEO) and the Issues rail. It is not per-tenant, and
# the tenancy ledger records that at
# ``app/routers/tests/test_route_tenancy_conformance.py``.
#
# Every write goes through ``state.mutate``. It used to be load-then-save, which
# on a shared list is a lost update: two people adding a brand at the same time
# both read the same list, both append their own, and the second save overwrites
# the first — one brand gone, nothing anywhere saying so. Harmless while a
# Creator added a brand every few months; not harmless now that any GEO editor
# can add one and twelve go in during a single sitting.

#: The registry document id. Written down once so a reader and a writer cannot
#: drift onto two different documents.
BRANDS_DOC = "brands"


def _brands_of(doc: dict | None) -> list[dict]:
    """The brand list a registry document holds, defaulting the empty case.

    An absent or empty document reads as :data:`DEFAULT_BRANDS` — the behaviour
    ``list_brands`` has always had, kept in one place because it now has to hold
    identically INSIDE a transaction: a first-ever write must build on the same
    list every reader has been seeing, not on an empty one.
    """
    return doc["brands"] if doc and doc.get("brands") else [dict(b) for b in DEFAULT_BRANDS]


def _sorted(brands: list[dict]) -> list[dict]:
    return sorted(brands, key=lambda b: str(b.get("name") or b.get("id") or "").lower())


def list_brands() -> list[dict]:
    return _brands_of(state.load(BRANDS_DOC))


def upsert_brand(brand: dict) -> list[dict]:
    """Create or replace one brand record. Last writer wins on THIS brand only —
    concurrent edits to other brands in the list are no longer lost."""

    def change(doc: dict) -> tuple[dict, list[dict]]:
        brands = _sorted([b for b in _brands_of(doc) if b["id"] != brand["id"]] + [brand])
        return {"brands": brands}, brands

    return state.mutate(BRANDS_DOC, change)


def create_brand(brand: dict) -> dict:
    """Add a brand that does not exist yet; raise ``ValueError`` if it does.

    Separate from :func:`upsert_brand` because self-serve creation must never
    silently overwrite a brand somebody else already set up — same slug, same
    ``geo-config-*`` documents and ``seo_gsc_grants/{id}`` Search Console grant
    underneath it, a year of measurement now attached to a different name. The
    existence check runs INSIDE the transaction, so two people typing the same
    brand name at once end with one brand and one honest 409, not with a coin
    toss.
    """

    def change(doc: dict) -> tuple[dict, dict]:
        brands = _brands_of(doc)
        if any(b["id"] == brand["id"] for b in brands):
            raise ValueError(f"A brand with the id '{brand['id']}' already exists")
        return {"brands": _sorted(brands + [brand])}, dict(brand)

    return state.mutate(BRANDS_DOC, change)


def set_brand_enabled(brand_id: str, enabled: bool) -> dict:
    """Flip one brand's ``enabled`` flag; raise ``KeyError`` if it is not there.

    This is what a self-serve "remove" does. ``enabled`` is already the filter
    every consumer applies (``geo._enabled_brands``, ``blog_writer._brand``,
    ``issues``), so switching it off takes the brand out of GEO, SEO, Blog Writer
    and Issues in one write — and switching it back on restores it, with every
    stored measurement, prompt universe and Search Console grant untouched.
    """

    def change(doc: dict) -> tuple[dict, dict]:
        brands = _brands_of(doc)
        if not any(b["id"] == brand_id for b in brands):
            raise KeyError(brand_id)
        out = [dict(b, enabled=enabled) if b["id"] == brand_id else b for b in brands]
        return {"brands": out}, next(b for b in out if b["id"] == brand_id)

    return state.mutate(BRANDS_DOC, change)


def delete_brand(brand_id: str) -> list[dict]:
    """HARD delete: the brand's Search Console grant, its registry entry, and
    its SEO run + to-dos.

    The grant (``seo_gsc_grants/{brand_id}``, a sealed live refresh token) goes
    FIRST: if that write fails the brand is still listed and the delete can be
    retried, so a token is never left behind a brand nothing can reach any more.
    Like a disconnect it is not revoked at Google — see ``gsc_oauth``.

    Every other ``…-{brand_id}`` document (GEO measurements, prompt universes,
    the site crawl and review) stays behind. That is why this is Creator-only
    and why the self-serve path is :func:`set_brand_enabled` instead.
    """

    def change(doc: dict) -> tuple[dict, list[dict]]:
        brands = [b for b in _brands_of(doc) if b["id"] != brand_id]
        return {"brands": brands}, brands

    gsc_oauth.disconnect(brand_id)
    brands = state.mutate(BRANDS_DOC, change)
    state.delete(f"run-{brand_id}")
    state.delete(f"todos-{brand_id}")
    return brands


# ---------------------------- brand record shaping ----------------------------
#
# Both the Creator upsert (``POST /api/seo-geo/brands``) and the GEO editor's
# self-serve create (``POST /api/geo/brands``) turn typed text into the same
# record, so the rules live here rather than in whichever router was written
# first. Two copies of "what is a valid brand id" is two answers to it.

def slugify_brand_id(value: str) -> str:
    """The brand id derived from a name. Raises ``ValueError`` when nothing is
    left — a brand of punctuation has no id and must not get an empty one, which
    would collide with every other brand of punctuation."""
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    if not slug:
        raise ValueError("Brand needs a name")
    return slug


def normalize_domain(value: str) -> str:
    """The bare host from anything a human types: a domain, or a full URL.

    ``https://www.Acme.com/pricing?x=1`` and ``acme.com`` must land on the same
    string, because that string is the brand's identity in Search Console
    (``sc-domain:{domain}``), in citation matching and in the GEO alias set. The
    path is dropped rather than kept: a domain with a ``/`` in it silently broke
    every one of those.
    """
    raw = (value or "").strip()
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", raw, flags=re.I)  # scheme
    host = host.split("/")[0].split("?")[0].split("#")[0]          # path/query
    host = host.rsplit("@", 1)[-1].split(":")[0]                   # userinfo, port
    host = host.strip().lower().removeprefix("www.").rstrip(".")
    if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError("Enter the site domain, e.g. brand.com")
    return host


# ------------------------------- to-do building -------------------------------

def todo_id(brand_id: str, kind: str, page: str, query: str) -> str:
    """Stable across runs so a to-do keeps its assigned/done status after a refresh."""
    return hashlib.sha1(f"{brand_id}|{kind}|{page}|{query}".encode()).hexdigest()[:12]


def _todo(brand_id: str, kind: str, row: QueryStat, action: str, why: str, gain: float) -> dict:
    return {
        "id": todo_id(brand_id, kind, row.page, row.query),
        "kind": kind,
        "page": row.page,
        "query": row.query,
        "action": action,
        "why": why,
        "est_monthly_clicks": max(1, round(gain)),
        "position": round(row.position, 1),
        "impressions": row.impressions,
        "status": "todo",
    }


def build_todos(brand_id: str, rows: list[QueryStat], prev_rows: list[QueryStat],
                *, cap: int | None = MAX_TODOS) -> list[dict]:
    """Search-data to-dos, biggest estimated gain first, at most ``cap``.

    ``cap=None`` returns every one: :func:`run_brand` makes the single cut in
    ``site_brain.merge_todos`` so whatever does not fit is counted in
    ``todos_not_shown`` rather than trimmed here without a trace."""
    todos: list[dict] = []
    for r in rows:
        if r.impressions < MIN_IMPRESSIONS:
            continue
        # Striking distance: page 1-2 but below the fold — content refresh moves it.
        if 4 <= r.position <= 15:
            target = max(3, round(r.position) - 3)
            gain = r.impressions * (ctr_at(target) - ctr_at(r.position))
            if gain >= 5:
                todos.append(_todo(
                    brand_id, "striking", r,
                    f"Refresh the content and add internal links for '{r.query}'",
                    f"Ranks #{round(r.position)} with {r.impressions:,} monthly impressions — "
                    f"moving to #{target} is a realistic content fix",
                    gain,
                ))
        # CTR gap: ranks well but the title/meta isn't earning the clicks it should.
        elif r.position <= 6 and r.ctr < 0.5 * ctr_at(r.position):
            gain = r.impressions * (0.8 * ctr_at(r.position) - r.ctr)
            if gain >= 5:
                todos.append(_todo(
                    brand_id, "ctr_gap", r,
                    f"Rewrite the title and meta description targeting '{r.query}'",
                    f"Ranks #{round(r.position)} but gets {r.ctr:.1%} CTR vs ~{ctr_at(r.position):.0%} "
                    "expected at that spot — the snippet isn't selling the click",
                    gain,
                ))

    # Decaying pages: clicks dropped vs the prior period — refresh recovers most of it.
    prev_by_page: dict[str, int] = {}
    for r in prev_rows:
        prev_by_page[r.page] = prev_by_page.get(r.page, 0) + r.clicks
    now_by_page: dict[str, int] = {}
    for r in rows:
        now_by_page[r.page] = now_by_page.get(r.page, 0) + r.clicks
    for page, prev_clicks in prev_by_page.items():
        now_clicks = now_by_page.get(page, 0)
        if prev_clicks >= 30 and now_clicks < prev_clicks * (1 - DECAY_DROP):
            top = max((r for r in rows if r.page == page), key=lambda r: r.impressions, default=None)
            row = top or QueryStat(query="(overall)", page=page, clicks=now_clicks,
                                   impressions=prev_clicks, ctr=0.0, position=0.0)
            todos.append(_todo(
                brand_id, "decay", row,
                "Update this page — refresh facts, date, and re-promote internally",
                f"Clicks fell from {prev_clicks} to {now_clicks} in 28 days; "
                "refreshed pages typically recover most of the loss",
                0.7 * (prev_clicks - now_clicks),
            ))

    todos.sort(key=lambda t: t["est_monthly_clicks"], reverse=True)
    return todos if cap is None else todos[:cap]


#: Words in a "This week" strip label — a pointer to the Fix list, not a copy of it.
LABEL_WORDS = 8
_LABEL_FRAMES = {
    "unranked": "New page: “{q}”",
    "striking": "Refresh: “{q}”",
    "rank_drop": "Recover: “{q}”",
    "ctr_gap": "Snippet: “{q}”",
}


def short_label(text: str, words: int = LABEL_WORDS) -> str:
    """``text`` cut to ``words`` words (an ellipsis says it was cut)."""
    parts = str(text or "").split()
    return " ".join(parts) if len(parts) <= words else " ".join(parts[:words]).rstrip(",;:—-") + "…"


def todo_label(todo: dict) -> str:
    """A to-do in at most :data:`LABEL_WORDS` words — what the strip shows
    next to "See Fix list #n"."""
    kind, query = todo.get("kind"), str(todo.get("query") or "").strip()
    if kind in _LABEL_FRAMES and query:
        frame = _LABEL_FRAMES[kind]
        room = LABEL_WORDS - (len(frame.split()) - 1)
        q = query.split()
        quoted = " ".join(q) if len(q) <= room else " ".join(q[:room]) + "…"
        return frame.format(q=quoted)
    if kind == "decay":
        return short_label(f"Refresh {urlparse(todo.get('page') or '').path or todo.get('page') or 'the page'}")
    if kind == "site":
        pages = todo.get("pages") or []
        category = str(todo.get("category") or "site").replace("-", " ")
        if todo.get("origin") == site_brain.PAGE_ADVICE:
            return short_label(f"{category.capitalize()} on {len(pages)} pages")
        path = urlparse(todo.get("page") or "").path or ""
        return short_label(f"{category.capitalize()} fix{f': {path}' if path else ''}")
    return short_label(todo.get("action") or "")


def _summary(rows: list[QueryStat], prev_rows: list[QueryStat], todos: list[dict]) -> dict:
    clicks = sum(r.clicks for r in rows)
    impressions = sum(r.impressions for r in rows)
    prev_clicks = sum(r.clicks for r in prev_rows)
    weighted_pos = (
        sum(r.position * r.impressions for r in rows) / impressions if impressions else 0.0
    )
    return {
        "mode": "search-console",
        "clicks_28d": clicks,
        "clicks_prev_28d": prev_clicks,
        "impressions_28d": impressions,
        "avg_position": round(weighted_pos, 1),
        "est_potential_clicks": sum(t["est_monthly_clicks"] or 0 for t in todos),
    }


# ---------------- rank-tracking mode (no Search Console access) ----------------

def _rank_todo(brand_id: str, kind: str, kw: str, position, action: str, why: str, priority: int) -> dict:
    return {
        "id": todo_id(brand_id, kind, "", kw),
        "kind": kind,
        "page": "",
        "query": kw,
        "action": action,
        "why": why,
        "est_monthly_clicks": None,  # honest: no impression data without Search Console
        "position": position or 0,
        "impressions": None,
        "status": "todo",
        "_priority": priority,
    }


def build_rank_todos(brand_id: str, ranks_doc: dict, *, cap: int | None = MAX_TODOS) -> list[dict]:
    """Fix list from live rank snapshots: drops first, then near-page-1, then gaps.

    A keyword that had a top-10 place at the previous check and has none now
    is a drop too — the biggest one — not a gap that was always there.

    At most ``cap``; ``cap=None`` returns every one, as :func:`build_todos`."""
    snaps = ranks_doc.get("snapshots", [])
    if not snaps:
        return []
    latest = snaps[-1]["ranks"]
    prev = snaps[-2]["ranks"] if len(snaps) > 1 else {}
    todos: list[dict] = []
    for kw, entry in latest.items():
        pos = entry.get("position")
        before = (prev.get(kw) or {}).get("position")
        owners = ", ".join(entry.get("top", [])[:3])
        if before and pos and pos - before >= 2:
            todos.append(_rank_todo(
                brand_id, "rank_drop", kw, pos,
                f"Investigate the ranking drop for '{kw}'",
                f"Fell #{before} → #{pos} since the last check — likely a competitor update or stale content",
                priority=0,
            ))
        if before and pos is None:
            todos.append(_rank_todo(
                brand_id, "rank_drop", kw, None,
                f"Investigate the ranking drop for '{kw}'",
                f"Dropped out of Google's top 10 for '{kw}' (was #{before})"
                + (f" — currently owned by {owners}" if owners else ""),
                priority=0,
            ))
        elif pos is None:
            todos.append(_rank_todo(
                brand_id, "unranked", kw, None,
                f"Create or strengthen a page targeting '{kw}'",
                f"Not in the top 10 — currently owned by {owners}",
                priority=2,
            ))
        elif 4 <= pos <= 15:
            todos.append(_rank_todo(
                brand_id, "striking", kw, pos,
                f"Refresh the page targeting '{kw}'",
                f"Ranks #{pos} — a content refresh can realistically reach #{max(3, pos - 3)}",
                priority=1,
            ))
    todos.sort(key=lambda t: (t["_priority"], t["position"] or 99))
    for t in todos:
        del t["_priority"]
    return todos if cap is None else todos[:cap]


def _rank_summary(ranks_doc: dict) -> dict:
    """The run summary of the latest snapshot against the one before it.

    ``fell_off``: keywords with a top-10 place at the previous check and none
    now — counted apart from ``moved_down``, which compares two positions.
    ``ranks_from``: the date of the snapshot these figures come from;
    ``rank_check_failed`` is set by :func:`_rank_section` when this run's own
    check failed and the figures are the last good check's."""
    snaps = ranks_doc.get("snapshots", [])
    latest = snaps[-1]["ranks"] if snaps else {}
    prev = snaps[-2]["ranks"] if len(snaps) > 1 else {}
    ranked = [e.get("position") for e in latest.values() if e.get("position")]
    moved_up = moved_down = fell_off = 0
    for kw, entry in latest.items():
        before = (prev.get(kw) or {}).get("position")
        now = entry.get("position")
        if before and now:
            moved_up += now < before
            moved_down += now > before
        elif before:
            fell_off += 1
    return {
        "mode": "rank-tracking",
        **competitors.rank_counts(latest),
        "moved_up": moved_up,
        "moved_down": moved_down,
        "fell_off": fell_off,
        "clicks_28d": 0, "clicks_prev_28d": 0, "impressions_28d": 0,
        "avg_position": round(sum(ranked) / len(ranked), 1) if ranked else 0,
        # 0, not None: the live dashboard formats this number unguarded
        # (``n(s.est_potential_clicks)``), and None would crash its render.
        "est_potential_clicks": 0,
        "rank_check_failed": False,
        "ranks_from": snaps[-1].get("at") if snaps else None,
    }


#: The note of a rank check that could not reach Google results. It starts with
#: "Rank tracking" — the console keys its notice on that, and the Issues rail
#: files it under rank tracking — and it is a fixed point of ``plain_note``,
#: which every read of a stored run re-applies. ``{why}``:
#: ``SearchUnavailable.why``.
RANK_CHECK_FAILED_NOTE = ("Rank tracking: Google results couldn't be reached on this check ({why}), "
                          "so rankings weren't updated.")


def _rank_section(brand: dict, degraded: list[str]) -> tuple[list[dict], dict, list[str]]:
    """``(to-dos, summary, bullets)`` from live rank snapshots (no Search Console).

    A check that fails — Serper out of credits, rate-limited, down, or no key —
    takes no snapshot and never zeroes what the last good one measured: the
    summary and to-dos are rebuilt from the stored snapshots, marked
    ``rank_check_failed`` with ``ranks_from`` = that snapshot's date, and the
    note in ``degraded`` says the rankings weren't updated. With no snapshot to
    fall back on, the summary is the empty one, still marked failed."""
    failure = None
    try:
        ranks_doc = competitors.rank_snapshot(brand)
    except CredentialMissing as exc:
        failure = (RANK_CHECK_FAILED_NOTE.format(why=exc.why) if isinstance(exc, SearchUnavailable)
                   else plain_note(f"Rank tracking: {exc}"))
        degraded.append(failure)
        ranks_doc = state.load(f"ranks-{brand['id']}") or {}
    if ranks_doc.get("snapshots"):
        todos = build_rank_todos(brand["id"], ranks_doc, cap=None)
        summary = _rank_summary(ranks_doc)
        bullets = _rank_bullets(summary, todos)
    else:
        todos, bullets = [], []
        summary = {**_summary([], [], []), "ranks_from": None}
    if failure:
        summary["rank_check_failed"] = True
        if bullets:
            bullets.insert(0, f"Rankings weren't updated on this check — the figures below are from "
                              f"the last good check, on {summary['ranks_from']}.")
    return todos, summary, bullets


def checked_ranks(run: dict) -> bool:
    """Whether ``run`` was a rank-tracking run: it took this sweep's rank
    snapshot, or tried and failed (``rank_check_failed``). A Search Console run
    takes none, so the sweep takes that brand's one snapshot itself."""
    summary = run.get("summary") or {}
    return summary.get("mode") == "rank-tracking" or bool(summary.get("rank_check_failed"))


def _rank_bullets(summary: dict, todos: list[dict]) -> list[str]:
    bullets = [
        f"{summary['top10']} of {summary['tracked']} tracked keywords are on page 1 "
        f"({summary['top3']} in the top 3)."
    ]
    if summary["moved_down"]:
        bullets.append(f"{summary['moved_down']} keyword(s) dropped since the last check — drops lead the fix list.")
    if summary.get("fell_off"):
        bullets.append(f"{summary['fell_off']} keyword(s) fell out of the top 10 since the last check — "
                       "each is on the fix list as a drop.")
    if summary["moved_up"]:
        bullets.append(f"{summary['moved_up']} keyword(s) moved up — whatever changed there is working.")
    if summary["unranked"]:
        bullets.append(f"{summary['unranked']} keyword(s) have no page in the top 10 — those are content gaps.")
    return bullets


def _insight_bullets(summary: dict, todos: list[dict]) -> list[str]:
    bullets = []
    delta = summary["clicks_28d"] - summary["clicks_prev_28d"]
    trend = "up" if delta >= 0 else "down"
    bullets.append(
        f"Organic clicks are {trend} {abs(delta):,} vs the prior 28 days "
        f"({summary['clicks_prev_28d']:,} → {summary['clicks_28d']:,})."
    )
    striking = [t for t in todos if t["kind"] == "striking"]
    if striking:
        bullets.append(
            f"{len(striking)} page(s) sit just below the top results — the to-do list "
            f"estimates +{sum(t['est_monthly_clicks'] for t in striking):,} clicks/month if fixed."
        )
    decays = [t for t in todos if t["kind"] == "decay"]
    if decays:
        bullets.append(f"{len(decays)} page(s) are losing traffic and need a refresh.")
    if summary["est_potential_clicks"]:
        bullets.append(
            f"Full to-do list is worth an estimated +{summary['est_potential_clicks']:,} clicks/month."
        )
    return bullets


# ---------------------------------- runs ----------------------------------

def _ga_section(brand: dict, end: date) -> dict:
    """Live GA4 overview for one brand; discovers + pins the property on first use.

    ``ga_discover_property`` falls back to "the only property the service account
    can see" when nothing matches the domain. That is a good convenience for the
    first brand in a workspace and a silent misattribution for the second: with
    one GA property shared and two brands, brand B inherits brand A's traffic and
    ``upsert_brand`` then *pins* it, so the numbers never self-correct.

    That is exactly what happened to ``berry-virtual``, whose panel reported
    ``legal-soft``'s 25,595 sessions under the name "Legal Soft". So a discovered
    property that another brand has already pinned is refused here rather than
    claimed. Degrading is honest and recoverable — the run continues, the note
    lands in ``degraded``, and whoever owns the brand pins the right
    ``ga4_property``. Reporting another brand's traffic as yours is neither.

    The check lives at the caller, not in ``ga_discover_property``, because only
    this layer knows the brand registry — the adapter stays a pure Google API
    wrapper, and its single-property fallback keeps working for the first brand.
    """
    prop = brand.get("ga4_property")
    name = brand.get("ga4_property_name", "")
    if not prop:
        found = ga_discover_property(brand["domain"])
        prop, name = found["property"], found["name"]
        taken_by = next(
            (
                other
                for other in list_brands()
                if other.get("id") != brand.get("id")
                and other.get("ga4_property") == prop
            ),
            None,
        )
        if taken_by:
            raise CredentialMissing(
                f"GA property {name or prop!r} is already pinned to "
                f"{taken_by.get('name') or taken_by.get('id')} — refusing to report "
                f"its traffic as {brand.get('name') or brand.get('id')}. Set this "
                f"brand's ga4_property explicitly if it really shares that property."
            )
        upsert_brand({**brand, "ga4_property": prop, "ga4_property_name": name})
    data = ga_fetch_overview(
        prop,
        end - timedelta(days=28), end,
        end - timedelta(days=56), end - timedelta(days=29),
    )
    return {"property": prop, "property_name": name, **data}


def _ga_bullet(ga: dict) -> str | None:
    now_s = ga["totals"]["sessions"]
    prev_s = ga["prev_totals"]["sessions"]
    if not prev_s:
        return None
    trend = "up" if now_s >= prev_s else "down"
    return (
        f"Website sessions are {trend} {abs(now_s - prev_s):,} vs the prior 28 days "
        f"({prev_s:,} → {now_s:,}) — Google Analytics."
    )


def _competitor_topic_pool(brand_id: str) -> list[str]:
    """Flatten hot_topics + recent-post topics across a brand's competitor profiles
    (Task 5's `competitor-profiles-{id}` doc) into blog-topic-lab candidates.
    None-safe: no profiles yet is a normal, non-fatal state, not a degraded run."""
    doc = competitors.latest_profiles(brand_id) or {}
    pool: list[str] = []
    for profile in doc.get("profiles") or []:
        pool.extend(t for t in (profile.get("hot_topics") or []) if t)
        pool.extend(
            post.get("topic") for post in (profile.get("recent_posts") or []) if post.get("topic")
        )
    return pool


#: A run's health. ``degraded`` is narrower than "has notes": a brand without
#: Search Console always carries a note and is a normal, complete run. Only a
#: failure that removed part of the run's output degrades it.
RUN_OK, RUN_DEGRADED = "ok", "degraded"
RUN_REASON_MODEL_UNAVAILABLE = "ai_model_unavailable"


def run_brand(brand: dict, trigger: str, today: date | None = None) -> dict:
    """Pull data, build insights + to-dos + blog topics for one brand, persist."""
    end = today or date.today()
    degraded: list[str] = []
    rows: list[QueryStat] = []
    prev_rows: list[QueryStat] = []
    # A brand's own OAuth grant wins; the shared service account is the fallback,
    # and the only path when the stored grant is for a different site (a slug
    # recreated for another domain, or a domain edited after the connect).
    conn, foreign = gsc_oauth.usable_grant(brand)
    if foreign:
        degraded.append(foreign)
    svc = None
    try:
        svc = gsc_oauth.service(brand["id"]) if conn else None
        prop = conn["property"] if conn else (brand.get("gsc_property") or f"sc-domain:{brand['domain']}")
        rows = gsc_fetch(prop, end - timedelta(days=28), end, service=svc)
        prev_rows = gsc_fetch(prop, end - timedelta(days=56), end - timedelta(days=29), service=svc)
    except CredentialMissing as exc:
        # A grant Google no longer honours says so plainly, not in Google's words.
        revoked = svc is not None and gsc_oauth.grant_revoked(exc, brand_id=brand["id"])
        degraded.append(gsc_oauth.REVOKED_NOTE if revoked else plain_note(f"Search Console: {exc}"))

    # Every to-do is built uncapped; merge_todos below makes the one cut to
    # MAX_TODOS and counts it. The summary and bullets keep their top-MAX_TODOS
    # basis, so the numbers they show do not move with this.
    if rows:
        todos = build_todos(brand["id"], rows, prev_rows, cap=None)
        summary = _summary(rows, prev_rows, todos[:MAX_TODOS])
        bullets = _insight_bullets(summary, todos[:MAX_TODOS])
    else:
        # No Search Console access: run on live rank snapshots instead (Serper).
        # This is the sweep's one rank snapshot for the brand (``checked_ranks``).
        todos, summary, bullets = _rank_section(brand, degraded)

    # Live website analytics (GA4) ride along; the run never fails on them.
    ga = None
    try:
        ga = _ga_section(brand, end)
    except CredentialMissing as exc:
        degraded.append(plain_note(f"Google Analytics: {exc}"))
    if ga:
        bullet = _ga_bullet(ga)
        if bullet:
            bullets.append(bullet)

    # Site-review findings, as Fix-list items. Read before the page pass: page
    # advice that a site to-do already covers is folded into it there.
    site = site_brain.site_todos(brand["id"])

    # Page-level intelligence rides along too — never fatal to the run.
    corpus = {}
    try:
        corpus = state.load(f"corpus-{brand['id']}") or {}
        if corpus.get("pages"):
            ga_pages = []
            if ga:
                ga_pages = ga_fetch_pages(
                    ga["property"], end - timedelta(days=28), end)
            # Forward whatever GA/GSC degradation this run already hit — a zeroed
            # metric in the pages doc must carry the reason, not read as real data.
            # ("Search Console" without the colon also carries the grant notes.)
            page_notes = [n for n in degraded if n.startswith(("Search Console", "Google Analytics:"))]
            page_doc = pages_mod.build_page_intel(
                brand, corpus["pages"], ga_pages, rows, data_notes=page_notes,
                site_todos=site, audit_report=audit.latest_audit(brand["id"]))
            site = site_brain.fold_page_advice(brand["id"], site, page_doc.get("fix_items"))
    except CredentialMissing as exc:
        degraded.append(plain_note(f"Page analytics: {exc}"))

    # Site-review findings ride along in the fix list: reserved slots, and the cut
    # is counted — ``todos_not_shown`` is every search-data or site to-do this
    # run built that is not in ``todos``. The search-data share of that cut is
    # kept apart, so a site review folded in later (``fold_site_review``) can
    # recount without the to-dos it never saw.
    search_built = len(todos)
    todos, todos_not_shown = site_brain.merge_todos(todos, site, MAX_TODOS)
    search_todos_not_shown = search_built - sum(1 for t in todos if t.get("kind") != "site")

    # One review read grounds both the seeds and the blog plan's gap/coverage check.
    # A keyword already on the Fix list is that page's job, not a new post's.
    review = site_brain.latest_review(brand["id"])
    topic_list, topic_notes = topics.build_topics(
        site_brain.effective_seeds(brand, review=review), rows, prev_rows,
        corpus_pages=corpus.get("pages"),
        competitor_topics=_competitor_topic_pool(brand["id"]),
        site_review=review,
        fix_queries=topics.fix_query_index(todos),
        competitor_domains=_competitor_domains(brand),
    )
    degraded.extend(plain_note(n) for n in topic_notes)

    # A run whose model calls failed still saves its data-driven parts, but it
    # is not an ok run: the ideas and plain-language summaries are missing.
    # During the OpenRouter outage (11-24 → 11-30) 72 such notes were written
    # on runs that read as healthy everywhere a status was shown.
    reasons = [RUN_REASON_MODEL_UNAVAILABLE] if model_unavailable(degraded) else []

    run = {
        "brand_id": brand["id"],
        "at": end.isoformat(),
        "trigger": trigger,
        "status": RUN_DEGRADED if reasons else RUN_OK,
        "degraded_reasons": reasons,
        "degraded": degraded,
        "summary": summary,
        "insights": bullets,
        "todos": _labelled(todos),
        "topics": topic_list,
        "ga": ga,
        "todos_not_shown": todos_not_shown,
        "search_todos_not_shown": search_todos_not_shown,
        # Search Console rows this run actually read (current 28 days). The
        # honest "is Search Console behind this brand" signal: ``summary.mode``
        # says "search-console" even when Search Console AND rank tracking
        # both failed, because the empty summary defaults to that mode.
        "gsc_rows": len(rows),
    }
    history = competitors.history_enabled()
    if history:
        from app.services import firestore_repo

        # The live doc carries the id of its history record, so a reader can
        # tell whether the latest run is already in the history.
        run["run_id"] = firestore_repo.new_seo_run_id()
    state.save(f"run-{brand['id']}", run)
    if history:
        # Every run is kept (cron and manual); a failed write raises — the run
        # above is saved, but a run that silently left no history is the
        # defect this record exists to end.
        firestore_repo.record_seo_run(brand["id"], run)
    return run


def run_history(brand_id: str, start: str, end: str,
                limit: int | None = None) -> tuple[list[dict], bool]:
    """``(runs, truncated)``: the brand's runs with ``start <= day <= end``,
    newest first, each projected to the list fields (summary, insights, status,
    counts — not the to-dos and topics themselves). ``truncated``: the window
    held more than the list returns.

    Read from the permanent history; the live ``run-{brand}`` doc is added when
    it is in the window and not in the history yet (a run from before the
    history existed, or every run in offline mode)."""
    from app.services import firestore_repo

    cap = min(limit or firestore_repo.SEO_RUN_LIST_LIMIT, firestore_repo.SEO_RUN_LIST_LIMIT)
    runs: list[dict] = []
    if competitors.history_enabled():
        # one more than the cap, to know whether the window held more
        runs = firestore_repo.list_seo_runs(brand_id, start, end, limit=cap + 1)
    latest = state.load(f"run-{brand_id}")
    day = (latest or {}).get("at")
    if isinstance(day, str) and start <= day <= end:
        in_history = (any(r.get("run_id") == latest["run_id"] for r in runs) if latest.get("run_id")
                      else any(r.get("day") == day for r in runs))
        if not in_history:
            runs.append({
                **{k: latest.get(k) for k in firestore_repo.SEO_RUN_LIST_FIELDS},
                "brand_id": brand_id, "day": day, "source": "latest",
                "todo_count": len(latest.get("todos") or []),
            })
    runs.sort(key=lambda r: (str(r.get("day") or ""), str(r.get("recorded_at") or "")), reverse=True)
    out = [_run_list_entry(r) for r in runs[:cap]]
    return out, len(runs) > cap


def _run_list_entry(row: dict) -> dict:
    """One run as the history list serves it — every field read with a default,
    since records from before a field existed (or a backfilled one) lack it.

    A run stored before ``status`` existed gets the status ``run_brand`` would
    have given it, from its own notes: the 11-29 runs ran during the model
    outage, and defaulting them to "ok" is the mislabel ``status`` was added
    to end."""
    notes = [n for n in row.get("degraded") or [] if isinstance(n, str)]
    reasons = row.get("degraded_reasons")
    if reasons is None:
        reasons = [RUN_REASON_MODEL_UNAVAILABLE] if model_unavailable(notes) else []
    status = row.get("status") or (RUN_DEGRADED if reasons else RUN_OK)
    return {
        "run_id": row.get("run_id"),
        "day": row.get("day"),
        "recorded_at": row.get("recorded_at"),
        "source": row.get("source") or "live",
        "trigger": row.get("trigger"),
        "status": status,
        "degraded_reasons": list(reasons),
        "degraded": [plain_note(n, log=False) for n in notes],
        "summary": row.get("summary") or {},
        "insights": list(row.get("insights") or []),
        "todo_count": int(row.get("todo_count") or 0),
        "todos_not_shown": int(row.get("todos_not_shown") or 0),
        "gsc_rows": row.get("gsc_rows"),
    }


def _competitor_domains(brand: dict) -> list[str]:
    """Domains that rank against this brand: the tracked list plus the ones
    rank snapshots keep seeing — whose brand names are not blog topics."""
    ranks = state.load(f"ranks-{brand['id']}") or {}
    out: list[str] = []
    for d in list(brand.get("competitors") or []) + list(ranks.get("suggested_competitors") or []):
        if isinstance(d, str) and d.strip() and d not in out:
            out.append(d.strip().lower())
    return out


def refold_page_advice(brand_id: str, page_doc: dict, site: list[dict]) -> None:
    """Bring the stored run's Fix list in line with a page pass rebuilt on its
    own (``POST /pages/{id}/refresh``): the page rows just dropped advice as
    "on the Fix list", so the Fix list must say it. Site to-dos get the
    folded ``pages``; page-advice items are replaced. Nothing else moves."""
    run = state.load(f"run-{brand_id}")
    if not run:
        return
    folded = {t["id"]: t for t in site_brain.fold_page_advice(brand_id, site, page_doc.get("fix_items"))}
    todos = [t for t in run.get("todos") or [] if t.get("origin") != site_brain.PAGE_ADVICE]
    todos = [dict(t, pages=folded[t["id"]].get("pages", [])) if t.get("id") in folded else t
             for t in todos]
    shown = {t.get("id") for t in todos}
    todos += [t for t in folded.values() if t.get("origin") == site_brain.PAGE_ADVICE and t["id"] not in shown]
    run["todos"] = _labelled(todos)
    state.save(f"run-{brand_id}", run)


def _labelled(todos: list[dict]) -> list[dict]:
    """Every to-do with its ``label`` (:func:`todo_label`): at most eight plain
    words, what the dashboard's "This week" rows show next to "See Fix list #n"."""
    for todo in todos:
        todo["label"] = todo_label(todo)
    return todos


def fold_site_review(brand_id: str) -> tuple[bool, int]:
    """Bring the stored run's Fix list in line with a site review run on its own
    (``POST /site-review/{id}``) — now, not at the next run.

    The run's search-data to-dos stay as they are, in their order. Its site
    to-dos (review findings, folded page advice) are rebuilt the way
    :func:`run_brand` builds them: :func:`site_brain.site_todos` from the new
    review (stable ids, statuses carried over), the stored page pass's advice
    folded in, one :func:`site_brain.merge_todos` cut at :data:`MAX_TODOS`, and
    ``todos_not_shown`` recounted. Blog-plan topics that point at a Fix-list
    position are re-pointed (:func:`_repoint_fix_list`).

    Returns ``(updated, findings shown)`` — ``(False, 0)`` when no run is stored
    yet: there is no Fix list until the first run, which then reads the review."""
    run = state.load(f"run-{brand_id}")
    if not run:
        return False, 0
    stored = run.get("todos") or []
    search = [t for t in stored if t.get("kind") != "site"]
    hidden = run.get("search_todos_not_shown")
    if hidden is None:
        # A run stored before the search-data share of the cut was recorded.
        # merge_todos gives site to-dos more than their reserved slots only
        # when the search-data list ran out, so then none of it was cut; else
        # the whole count was search-data — exact, except with exactly
        # SITE_TODO_SLOTS site items shown, where it is the upper bound.
        site_shown = len(stored) - len(search)
        hidden = 0 if site_shown > site_brain.SITE_TODO_SLOTS else int(run.get("todos_not_shown") or 0)
    page_doc = state.load(f"pages-{brand_id}") or {}
    site = site_brain.fold_page_advice(brand_id, site_brain.site_todos(brand_id), page_doc.get("fix_items"))
    todos, not_shown = site_brain.merge_todos(search, site, MAX_TODOS)
    kept_search = sum(1 for t in todos if t.get("kind") != "site")
    run["todos"] = _labelled(todos)
    run["search_todos_not_shown"] = hidden + len(search) - kept_search
    run["todos_not_shown"] = not_shown + hidden
    _repoint_fix_list(run.get("topics") or [], todos)
    state.save(f"run-{brand_id}", run)
    return True, sum(1 for t in todos if t.get("kind") == "site" and t.get("origin") != site_brain.PAGE_ADVICE)


def _repoint_fix_list(topic_list: list[dict], todos: list[dict]) -> None:
    """Blog-plan topics that say "Also on your Fix list as #n" after the Fix
    list changed under them: the new position, or — when the keyword's to-do
    no longer made the cut — no pointer at all, never one at a different item."""
    index = topics.fix_query_index(todos)
    for topic in topic_list:
        old = topic.get("also_in_fix") if isinstance(topic, dict) else None
        if not old:
            continue
        new = index.get(frozenset(topics._tokens(str(topic.get("keyword") or ""))))
        if new == old:
            continue
        old_line = topics.FIX_LIST_WHY.format(n=old)
        why = str(topic.get("why") or "")
        topic["also_in_fix"] = new
        topic["why"] = (why.replace(old_line, topics.FIX_LIST_WHY.format(n=new)) if new
                        else why.replace(f" · {old_line}", "").replace(old_line, ""))


def latest_run(brand_id: str) -> dict | None:
    run = state.load(f"run-{brand_id}")
    if not run:
        return None
    # Overlay saved statuses so a data refresh never wipes assigned/done marks.
    overlay = (state.load(f"todos-{brand_id}") or {}).get("status", {})
    for todo in run.get("todos", []):
        if todo["id"] in overlay:
            todo["status"] = overlay[todo["id"]]
        if not todo.get("label"):   # a run stored before labels were
            todo["label"] = todo_label(todo)
    # A run stored before notes were made plain still carries raw exception text.
    run["degraded"] = [plain_note(n, log=False) for n in run.get("degraded") or [] if isinstance(n, str)]
    return run


def set_todo_status(brand_id: str, item_id: str, status: str) -> None:
    doc = state.load(f"todos-{brand_id}") or {"status": {}}
    doc.setdefault("status", {})[item_id] = status
    state.save(f"todos-{brand_id}", doc)
