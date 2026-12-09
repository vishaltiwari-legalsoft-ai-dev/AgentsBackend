"""Structural tenancy conformance for the whole route table.

Why this file exists
--------------------
The per-agent cross-tenant suites in this directory (``test_gd_cross_tenant``,
``test_mr_cross_tenant``, ``test_blog_writer_cross_tenant``,
``test_creative_agent_cross_tenant``) are excellent at what they do, and they
share one blind spot: **they are hand-enumerated**. A suite exists because
somebody sat down and wrote it for the agent they had just built. So the
question "is endpoint X scoped?" is only ever asked about endpoints somebody
thought to ask about.

That is how the SEO/GEO subsystem — 39 authenticated routes — came to have
*zero* tenancy tests. Not because a test failed, but because no test was ever
written, and **an absent test is silent**. The suite was green the whole time.
The same silence hid ``marketing_research_agent/snapshots.py``, which has no
``user_id`` in any of its functions while the MR router around it carefully
passes ``user["id"]`` everywhere else.

So this file does not try to *prove* tenancy — that is undecidable in general,
and the hand-written suites already do the real behavioural work. It does the
one thing they structurally cannot: it makes **omission loud**. Every route the
app serves must appear in :data:`ROUTE_LEDGER` with an explicit classification.
Add a route and forget to think about tenancy, and this file goes red before
review does.

The ledger is also documentation with teeth. ``WORKSPACE_SHARED`` is not a
euphemism for "insecure" — it is a checked-in, counted statement that these
routes serve the same rows to every signed-in caller, which is *correct* for a
single shared team workspace and *wrong* the moment a second client is added.
Today that count is :data:`WORKSPACE_SHARED_BASELINE` (its history is written
out beside it). When the workspace boundary lands, the number moves,
and :func:`test_workspace_shared_surface_has_not_grown_silently` makes anyone
who grows it say so on purpose.

Two dimensions, not one
-----------------------
Tenancy answers "whose rows does this serve?". It does not answer "who is
allowed in the room at all?", and that second question is the one that went
unasked for months. Four of the accounts holding a sign-in are outside
contractors brought in for the GEO panel; tenancy has nothing to say about
them, because ``POST /api/mr/ask`` serving the same company tracker to every
signed-in caller is a perfectly consistent WORKSPACE_SHARED route. It was still
the whole marketing tracker, two requests from a contractor's browser.

So every entry now carries a second label — :data:`EXTERNAL_OK` or
:data:`INTERNAL_ONLY` — and, exactly like the first, an entry without one is
red. The audience labels are not a second opinion: the EXTERNAL_OK set must
equal ``app.scopes.GEO_SCOPE_ROUTES``, the table the running service actually
enforces (:func:`test_the_external_surface_is_what_the_service_enforces`), and
every INTERNAL_ONLY route is driven with a real GEO-only token and must answer
403 (:func:`test_a_geo_only_caller_is_refused_on_every_internal_route`). The
predecessor of that test, ``tests/test_allowlist_live_routes.py``, checked five
admin routes — which is exactly why nobody noticed ``/api/mr/*``.
"""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import security
from app.config import settings
from app.main import app as fastapi_app
from app.route_inventory import iter_api_routes, iter_api_routes_with_mount_deps
from app.routers.tests.conftest import client
from app.scopes import (
    GEO_SCOPE_ROUTES, SCOPE_REFUSED, UNREACHABLE_BY_THE_WALL, deny_outside_geo,
)
from app.security import (
    create_token, get_current_user, require_admin, require_creator,
    require_geo_editor,
)

# --------------------------------------------------------------------------- #
# Classifications
# --------------------------------------------------------------------------- #

#: Reads/writes only the caller's own rows. The per-agent cross-tenant suites
#: are what actually prove these; the ledger only pins that they claim to be.
TENANT_SCOPED = "TENANT_SCOPED"

#: Deliberately serves the same rows to every signed-in caller. Correct for one
#: shared team workspace; a data leak the day a second tenant signs in. Every
#: entry here is a known item on the workspace-tenancy migration, not an
#: oversight.
WORKSPACE_SHARED = "WORKSPACE_SHARED"

#: Static or near-static reference data (brand kits, fonts, element libraries,
#: creative types). Shared on purpose and carries no per-user rows at all.
SHARED_CATALOG = "SHARED_CATALOG"

#: Behind ``require_admin`` / ``require_creator``. Global by design — these are
#: the panels that manage the deployment itself.
ADMIN_ONLY = "ADMIN_ONLY"
CREATOR_ONLY = "CREATOR_ONLY"

#: Behind ``require_geo_editor``: the GEO agent's registry-shaping routes, open
#: to a role that grants those and nothing else.
#:
#: This is the first PER-AGENT role in the service, and it needs its own label
#: for a specific reason. Eight of these nine routes were ``CREATOR_ONLY``. Dropping
#: them into ``WORKSPACE_SHARED`` — which is what happens by default, since
#: they still have an auth dependency and are no longer creator-gated — would
#: have moved :data:`WORKSPACE_SHARED_BASELINE` from 49 to 57 and read, in the
#: diff, as "eight more routes every signed-in caller can reach". They are the
#: opposite: eight routes that got NARROWER for everyone except six named
#: people. The ratchet exists to make permission growth loud, so the answer is
#: a classification that describes what actually happened, not the nearest
#: existing label with room in it.
GEO_EDITOR_ONLY = "GEO_EDITOR_ONLY"

#: No FastAPI *user* auth dependency, but guarded by
#: :func:`app.security.require_cron_caller`: the route's own shared key
#: (constant-time compare) or a Cloud Scheduler OIDC token bound to its URL.
#: The user-guard scan alone would call these unauthenticated, which is why
#: :func:`test_cron_routes_reject_a_missing_or_wrong_secret` asserts the
#: behaviour and :func:`test_every_cron_route_sits_behind_require_cron_caller_with_its_own_key`
#: the wiring, rather than trusting this label.
CRON_SECRET = "CRON_SECRET"

#: Genuinely public: health, the sign-in exchange, and OAuth callbacks that
#: must be reachable by the provider's redirect.
PUBLIC_BY_DESIGN = "PUBLIC_BY_DESIGN"

#: Classifications that mean "an authenticated caller reaches this".
_AUTHENTICATED = {
    TENANT_SCOPED,
    WORKSPACE_SHARED,
    SHARED_CATALOG,
    ADMIN_ONLY,
    CREATOR_ONLY,
    GEO_EDITOR_ONLY,
}

# --------------------------------------------------------------------------- #
# Audience — the second dimension
# --------------------------------------------------------------------------- #

#: Reachable by an account whose scope stops at the GEO workspace, i.e. by the
#: four outside contractors among the eight. Read it as a decision that this
#: route may be served to somebody who does not work here.
#:
#: Small on purpose — 32 of 176 — and every entry is either public, part of the
#: console shell that has to render before GEO is openable, or GEO itself. The
#: two that are none of those (``GET /api/library``, ``GET /api/seo-geo/overview``)
#: say so where they are listed in ``app/scopes.py``.
EXTERNAL_OK = "EXTERNAL_OK"

#: Staff only. A GEO-only principal gets 403 here, proven per route below
#: rather than asserted — the label is the claim, the test is the evidence.
INTERNAL_ONLY = "INTERNAL_ONLY"

_AUDIENCES = {EXTERNAL_OK, INTERNAL_ONLY}

# --------------------------------------------------------------------------- #
# The ledger
# --------------------------------------------------------------------------- #

#: Every ``(method, path)`` the app serves, what it does about tenancy, and who
#: is allowed to reach it at all.
#:
#: Keep it sorted by classification then path — that is how it was generated and
#: how a diff stays readable. A new route belongs in the group that describes
#: what it *actually does*, which usually means reading the handler, not the
#: route name.
ROUTE_LEDGER: dict[tuple[str, str], tuple[str, str]] = {
    # --- admin / creator panels ------------------------------------------- #
    ("GET", "/api/admin/analytics"): (ADMIN_ONLY, INTERNAL_ONLY),
    # The asks inbox (2026-10-09): what members typed into the feedback /
    # problem / agent-request forms, read and marked seen/done by admins only.
    ("GET", "/api/admin/asks"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("POST", "/api/admin/asks/{ask_id}/status"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("POST", "/api/admin/brands/refresh-packs"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/db/collections"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/db/collections/{name}"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("POST", "/api/admin/db/purge-telemetry"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/image-library"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/image-library/{run_id}/image"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/users"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("DELETE", "/api/gd/brands/{brand_id}"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("POST", "/api/ref-library/ingest"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("POST", "/api/ref-library/sync-drive"): (ADMIN_ONLY, INTERNAL_ONLY),
    # The team's record (2026-12-10): every user's ``runs`` rows for one agent,
    # ``cron`` included — a DELIBERATE cross-user read, behind
    # ``require_admin``. Rows are the same projected shape ``GET /api/runs``
    # returns (who, what, which agent, when); session ids, timezones and model
    # usage never leave the server. The caller's own record stays TENANT_SCOPED
    # at ``GET /api/runs`` below and has no team mode.
    ("GET", "/api/runs/team"): (ADMIN_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/agents"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("POST", "/api/admin/agents/{agent_id}"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("GET", "/api/admin/settings"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("POST", "/api/admin/settings"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("POST", "/api/admin/settings/test"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("GET", "/api/cron/jobs"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("POST", "/api/cron/provider-balance"): (CRON_SECRET, INTERNAL_ONLY),
    ("POST", "/api/news"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/brands"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("DELETE", "/api/seo-geo/brands/{brand_id}"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("PUT", "/api/seo-geo/competitors/{brand_id}"): (CREATOR_ONLY, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/oauth/disconnect/{brand_id}"): (CREATOR_ONLY, INTERNAL_ONLY),
    # --- the GEO agent's registry, open to the GEO editor role -------------- #
    # Was CREATOR_ONLY until 2026-09-04. Same handlers, same rows, narrower
    # role: ``require_geo_editor`` instead of ``require_creator``. Pinned by
    # name in GEO_EDITOR_ROUTES below.
    #
    # ``POST /api/geo/brands`` is the ninth and the only one that was not a
    # relabelling: it is a NEW route, and it writes the shared brand registry
    # (``state.load("brands")``, one global document — the same rows every
    # WORKSPACE_SHARED GEO read below serves). It is GEO_EDITOR_ONLY rather
    # than WORKSPACE_SHARED because it is gated: an ordinary signed-in caller
    # gets 403, so it does not grow the un-gated surface the baseline counts.
    # It sits alongside the Creator-only ``POST /api/seo-geo/brands``, which
    # keeps its own guard — this one creates, that one also overwrites.
    ("POST", "/api/geo/brands"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("PUT", "/api/geo/brands/{brand_id}/config"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("PUT", "/api/geo/brands/{brand_id}/personas"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("PUT", "/api/geo/brands/{brand_id}/prompts"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/prompts/bulk"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/prompts/custom"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/prompts/generate"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/rescan"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/strategy/generate"): (GEO_EDITOR_ONLY, EXTERNAL_OK),
    # --- scheduled jobs, guarded by a shared secret in the handler --------- #
    ("POST", "/api/geo/cron/poll"): (CRON_SECRET, INTERNAL_ONLY),
    ("POST", "/api/inbox/cron/poll"): (CRON_SECRET, INTERNAL_ONLY),
    ("POST", "/api/mr/cron/refresh"): (CRON_SECRET, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/cron/run"): (CRON_SECRET, INTERNAL_ONLY),
    # --- public by design -------------------------------------------------- #
    ("GET", "/"): (PUBLIC_BY_DESIGN, EXTERNAL_OK),
    ("POST", "/api/auth/google"): (PUBLIC_BY_DESIGN, EXTERNAL_OK),
    ("GET", "/api/health"): (PUBLIC_BY_DESIGN, EXTERNAL_OK),
    # ``GET /api/seo-geo/oauth/callback`` was here until 2026-10-14. Google now
    # returns to the console's ``/oauth/google`` page, which posts the code to
    # the authenticated ``POST /api/seo-geo/oauth/complete`` (counted below).
    # --- shared reference data --------------------------------------------- #
    ("GET", "/api/blog/brands"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/blog/brands/{brand_id}/inventory"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/blog/brands/{brand_id}/voice"): (SHARED_CATALOG, INTERNAL_ONLY),
    # PR Writer (a13), 2026-10-27: the brand list (the seo_geo registry plus
    # whether each brand has a card) and one brand's card. Team reference data
    # keyed on the seo_geo brand id — there is no third brand registry. The
    # card's WRITE is counted under WORKSPACE_SHARED below.
    ("GET", "/api/pr/brands"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/pr/brands/{brand_id}/card"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/brands"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/brands/{brand_id}"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/brands/{brand_id}/kit"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/creative/types"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/gd/config"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/gd/elements"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/gd/fonts/{font_name}"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/gd/ingested-brands"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/gd/prompts"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/library"): (SHARED_CATALOG, EXTERNAL_OK),
    ("GET", "/api/mr/config"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/mr/connectors"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/news"): (SHARED_CATALOG, EXTERNAL_OK),
    ("GET", "/api/ref-library"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/ref-library/asset/{record_id}"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/ref-library/retrieve"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/ref-library/types"): (SHARED_CATALOG, INTERNAL_ONLY),
    # --- scoped to the caller ---------------------------------------------- #
    # Filing an ask (2026-10-09) writes ONE new row whose ``from`` is the
    # caller's own token identity (``user_id`` and ``email`` never come from
    # the request) and reads nothing back; the rows are read only through the
    # ADMIN_ONLY inbox above. INTERNAL_ONLY by default — opening the forms to
    # a GEO-only account is a decision to type into ``app.scopes``, not a
    # label to pick here.
    ("POST", "/api/asks"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/blog/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/blog/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/blog/runs/{run_id}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/blog/runs/{run_id}/blocks/{block_id}/comment"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/blog/runs/{run_id}/draft"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/blog/runs/{run_id}/export"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/blog/runs/{run_id}/research/step"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/blog/runs/{run_id}/visuals"): (TENANT_SCOPED, INTERNAL_ONLY),
    # PR Writer (a13), 2026-10-27. PARTICIPANT-scoped: the caller's rows are
    # the runs whose ``participants`` list holds the caller's id (owner, the
    # card's reviewers at creation, fallback admins named by exact address,
    # people added by the owner or comms lead). Admins are NOT implicit
    # readers — ADMIN_EMAILS may hold @domain entries and drafts can be
    # embargoed — so an admin who is not a participant gets the same 404 as a
    # stranger. Proven in test_pr_writer_cross_tenant.py.
    ("GET", "/api/pr/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/pr/runs/{run_id}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/approve"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/blocks/{block_id}/revise"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/claims/{claim_id}/remove"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/claims/{claim_id}/verify"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/clarify"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/escalation/clear"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/escalation/close"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/escalation/keep-paused"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/escalation/notes"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/escalation/withdraw"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/pr/runs/{run_id}/export"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/participants"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/quotes/{quote_id}/approval"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/review"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/signoffs/{row_id}/ask-changes"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/signoffs/{row_id}/sign-off"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/pr/runs/{run_id}/steps/{step}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/pr/runs/{run_id}/versions/{version}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/creative/runs/{run_id}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/acknowledge"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/answers"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/creative/runs/{run_id}/artifact/{name}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/autonomous"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/creative/runs/{run_id}/decisions"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/generate"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/intent"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/override"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/pages/{index}/render"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/plan"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/plan/approve"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/creative/runs/{run_id}/plan/text"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/gd/runs/{run_id}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/approve"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/gd/runs/{run_id}/artifact/{rel:path}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/back"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/gd/runs/{run_id}/brand-logo"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/gd/runs/{run_id}/brand-logos"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/config"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/elements/upload"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/generate"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/plan"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/gd/runs/{run_id}/prompt"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/stage4"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/subject/upload"): (TENANT_SCOPED, INTERNAL_ONLY),
    # Direct-to-GCS uploads (2026-10-09): sign + finalize, both behind
    # ``_owned_run``; the ticket also binds the caller's id and the run id.
    ("POST", "/api/gd/runs/{run_id}/uploads"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/uploads/finalize"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/suggest"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/suggest-placement"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/text-preview"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/gd/runs/{run_id}/tweak"): (TENANT_SCOPED, INTERNAL_ONLY),
    # --- the Inbox Triage agent (a12), open to every signed-in user --------- #
    # Every one of these reads and writes ``inbox_triage/{caller's user id}``
    # and nothing else — the id comes from the token, never the request — so
    # the Gmail grant, the sheet reference and the disconnect all belong to
    # the caller. Plain ``get_current_user``; a GEO-only account is refused
    # by the scope wall, which the INTERNAL_ONLY sweep below proves per route.
    ("POST", "/api/inbox/disconnect"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/inbox/oauth/complete"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/inbox/oauth/start"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("PUT", "/api/inbox/sheet"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/inbox/sheet/check"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/inbox/status"): (TENANT_SCOPED, INTERNAL_ONLY),
    # The "Work tabs" card (v2 slice S5), behind INBOX_PROFILE. The same
    # document and the same rule: the id is the token's. A ``key`` or an
    # ``id`` in the body is looked up in the caller's OWN proposal and tabs
    # only, and one that is not there is a 409 — never a read of anyone
    # else's; ``examples`` answers 404 for a key not in her own proposal.
    ("PUT", "/api/inbox/tabs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/inbox/tabs/suggest"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/inbox/tabs/dismiss"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/inbox/tabs/examples"): (TENANT_SCOPED, INTERNAL_ONLY),
    # The chat (P1, 2026-12-09), behind INBOX_CHAT. No route takes a user id
    # or a turn id: each reads her own connection document and her own
    # ``inbox_chat/{caller's user id}``, and nothing else of anyone's.
    ("GET", "/api/inbox/chat"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/inbox/chat/messages"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("DELETE", "/api/inbox/chat"): (TENANT_SCOPED, INTERNAL_ONLY),
    # Writes one ``asks`` row whose ``from`` is the token identity — the same
    # rule as ``POST /api/asks`` — under an id derived from (caller, client id).
    ("POST", "/api/inbox/chat/reports"): (TENANT_SCOPED, INTERNAL_ONLY),
    # The MR routes that stay PRIVATE to the caller after the shared workspace
    # (2026-09-21): a report a person builds, their list of them, their schedule
    # runs and their targets. Every one is keyed on ``user["id"]`` — the run a
    # report is stamped with, ``_may_read_run``'s owner comparison, and
    # ``mr_config/targets__{user_id}`` — and every one answers 404, not 403, to a
    # run that is not the caller's (``GET /mr/runs/{id}`` serves the REPORT kinds
    # only, so the workbook-derived documents stamped with the workspace key are
    # not readable whole through it, not even by the account that key belongs to).
    # They read the WORKSPACE's dataset to build from (``_load_dataset(_ws(user))``)
    # but write nothing under its key, so a member's daily summary and their own
    # targets stay theirs.
    #
    # What is NOT private, stated so this comment stays true: the lead-quality
    # flags in the shared ``lead_analysis`` run are judged against the WORKSPACE
    # account's targets, and ``lead_analysis._evaluate`` prints three of those
    # thresholds — ``bad_lead_rate_red``, ``no_show_rate_red``,
    # ``canceled_rate_red`` — verbatim into the flag message text. That text is
    # frozen into the run and served to every member through
    # ``GET /mr/lead-analysis``, its PDF, ``GET /mr/overview`` and the campaign
    # reports. So those three numbers of the workspace account's are visible to
    # every member. ACCEPTED for now (they are company thresholds, not anyone's
    # private figures); dropping the numbers from the text is the owner's call.
    # A member's OWN targets never reach anyone else. Pinned behaviourally in
    # ``test_mr_cross_tenant.py`` ("the shared workspace" section): this comment
    # is the map, that file is the proof.
    ("POST", "/api/mr/reports/{kind}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/mr/runs"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/mr/runs/{run_id}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/mr/runs/{run_id}/pdf"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/mr/schedule/{period}"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("GET", "/api/mr/targets"): (TENANT_SCOPED, INTERNAL_ONLY),
    ("POST", "/api/mr/targets"): (TENANT_SCOPED, INTERNAL_ONLY),
    # The console's record. `firestore_repo.list_runs_for_user` filters on
    # `user_id` before it orders, and both the count and the fallback scan carry
    # the same filter, so there is no path through this route that reads a row
    # belonging to anyone else. The keyset list page (`list_runs_page`, agent
    # filtered in the query, 2026-12-10) is always handed the caller's id;
    # the cross-user form of it is `/api/runs/team`, ADMIN_ONLY above.
    ("GET", "/api/runs"): (TENANT_SCOPED, EXTERNAL_OK),
    ("GET", "/api/usage"): (TENANT_SCOPED, INTERNAL_ONLY),
    # --- shared across the whole workspace, with no boundary object -------- #
    # ``GET /api/usage/team`` (2026-10-08) is a DELIBERATE cross-user read and
    # is filed here rather than next to ``/api/usage`` because TENANT_SCOPED
    # would be a lie: a chart manager is shown their reportees' ``runs`` rows,
    # and an admin every person's monthly count. Neither is gated by a tenancy
    # filter. The gate is the org chart (``app.services.org_chart`` — the
    # caller's ``users`` document must resolve to exactly one chart manager,
    # by e-mail once an admin fills it in, by name until then) plus
    # ``is_admin`` for the humans block; a caller who is neither gets
    # ``team: null, humans: null``. It is not ADMIN_ONLY because every
    # signed-in user may call it (the dependency is ``get_current_user``),
    # and the ratchet below counts it on purpose — the name-based gate is the
    # weakest in the service until the chart carries e-mails.
    ("GET", "/api/usage/team"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # Blog Writer, moved out of SHARED_CATALOG on 2026-09-12. That label means
    # "static or near-static reference data … carries no per-user rows at all",
    # and these two are neither static nor reads: ``POST …/voice`` OVERWRITES
    # the brand's stored voice profile for everyone through a model call, and
    # ``POST …/inventory`` refetches the sitemap and up to 150 pages and
    # replaces the stored inventory. Billed, destructive, shared brand state,
    # filed under the one label that says a route cannot be any of those.
    #
    # Nothing about the routes changed — the label was the defect, same as the
    # MR workbook substrate a week earlier. What changes is that the ratchet
    # below now counts them.
    ("POST", "/api/blog/brands/{brand_id}/inventory"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/blog/brands/{brand_id}/voice"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # PR Writer (a13), 2026-10-27. The card write changes one team-shared
    # document every member's next draft reads; the role check (the card's
    # comms lead, or a workspace admin; creating a card is admin-only) is in
    # the handler. The member list serves internal members' names and e-mails
    # to every internal member, for the reviewer and "Add people" pickers
    # (owner decision 2026-10-27). GEO-only accounts are neither listed nor
    # able to call it.
    ("PUT", "/api/pr/brands/{brand_id}/card"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/pr/members"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # PR Writer (a13), 2026-10-28. Card suggestions read the brand's own public
    # web pages plus a Serper ``site:`` search and make one model call, then
    # hand back a suggestion the caller may pour into the card editor. It
    # writes nothing to ``brand_cards`` (only a per-brand lease doc), but it is
    # billed, brand-level and gated in the handler by the SAME rule as the card
    # PUT (the card's comms lead, or a workspace admin), so it sits beside it.
    ("POST", "/api/pr/brands/{brand_id}/card/suggest"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # ``GET /api/agents/health`` was entered here on 2026-09-02 for the hub's
    # per-agent rollup — but the endpoint itself never landed in any router
    # (the frontend's ``agentsHealth`` client is equally unconsumed). The entry
    # sat undetected because route discovery had gone vacuous under a newer
    # FastAPI (see ``app/route_inventory.py``); removed when the sweep saw the
    # service again. If the rollup ships, classify it here in the same commit.
    # Graphics Designer brands: ONE company-wide set by owner decision
    # (2026-09-25) — any signed-in member creates, edits and uploads; the doc
    # id is the brand slug and carries no user or workspace key on purpose.
    ("GET", "/api/gd/brands"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/gd/brands"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/gd/brands/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("PATCH", "/api/gd/brands/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/gd/brands/{brand_id}/assets"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/gd/brands/{brand_id}/references"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # Direct-to-GCS kit/reference uploads (2026-10-09): the same company-wide
    # write the multipart routes above already allow, behind the same
    # ``_editable_brand`` check (built-in packs: references only).
    ("POST", "/api/gd/brands/{brand_id}/uploads"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/gd/brands/{brand_id}/uploads/finalize"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("DELETE", "/api/gd/brands/{brand_id}/references/{ref_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # GEO: every doc id is ``…-{brand_id}``; no user or workspace key exists.
    ("GET", "/api/geo/brands"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/answers"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/comparison"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/config"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/history"): (WORKSPACE_SHARED, EXTERNAL_OK),
    # Page check: docs are ``optimizer-analysis-{brand_id}-{aid}`` and
    # ``optimizer-index-{brand_id}`` — brand-keyed like the rest of GEO, and
    # still no user or workspace key.
    ("POST", "/api/geo/brands/{brand_id}/page-check"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/page-checks"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/page-checks/{check_id}"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/page-checks/{check_id}/rescore"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/poll/status"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("POST", "/api/geo/brands/{brand_id}/poll/step"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/prompts"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/report"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/brands/{brand_id}/strategy"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("PUT", "/api/geo/brands/{brand_id}/strategy/actions/{action_id}"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/geo/config"): (WORKSPACE_SHARED, EXTERNAL_OK),
    # Issues: a read-only composition of the shared brand registry with each
    # brand's SEO run, GEO config, run log and plan — the same rows
    # ``/seo-geo/overview`` serves, for the same reason.
    # Admin only since 2026-10-08: the owner decided the Issues panel is part
    # of the admin's view of the whole workspace, not something a member or a
    # sub-manager sees — they use the specialists and, on Home, watch their
    # own team's usage (``GET /api/usage/team``). The route still reads the
    # same shared brand/GEO signals; only the door moved.
    ("GET", "/api/issues"): (ADMIN_ONLY, INTERNAL_ONLY),
    # MR workbook substrate — ``/ask``, ``/workbook``, ``/workbook/scan`` and
    # the sources registry behind them. All four were TENANT_SCOPED until
    # 2026-09-05 and none of them ever was: they read ONE deployment-wide
    # spreadsheet (``MR_SHEETS_SPREADSHEET_ID``) plus the workspace's connected
    # secondaries, through ``_workbook_bundle``, with no user id anywhere in
    # the path. The label was the defect, not the sharing — the sheets are read
    # through one shared service account rather than any caller's own Google
    # identity, and the nightly lead-analysis cron scans all of them.
    #
    # ``DELETE /mr/sources/{id}`` is listed here because it operates on the same
    # shared registry, but it is NOT open to every caller: since 2026-09-05
    # ``sources_registry.remove_source`` requires the caller and refuses (403)
    # unless they connected that sheet or hold an admin/creator role. Rows
    # connected before ``added_by`` existed have no recorded owner and are
    # admin-removable only. Pinned behaviourally in ``test_mr_cross_tenant.py``
    # ("the sheet-sources registry" section) — this comment is the map, that
    # file is the proof.
    ("POST", "/api/mr/ask"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # MR workbook-derived data — the shared workspace (2026-09-21). These thirteen
    # were TENANT_SCOPED until then and are now WORKSPACE_SHARED, on purpose:
    # ``dataset``, ``official_spend`` and ``lead_analysis`` runs and the board
    # report are stored and read under ONE key the server resolves
    # (``marketing_research_agent/workspace.py``: ``MR_WORKSPACE_ID``, else
    # ``MR_CRON_USER_ID``, else the caller). The key never comes from the request,
    # so no caller can name another one.
    #
    # It is an OPT-IN that fails closed: ON only when ``MR_WORKSPACE_SHARED`` is
    # explicitly ``1``/``true``/``yes``/``on``; unset, or any other value (a typo
    # included), is OFF and per-user exactly as before. Production already has
    # ``MR_CRON_USER_ID``, so merely deploying this changes nothing. Rollback is
    # unsetting the variable (or ``0``).
    #
    # Board reports (visibility locked "whole workspace" on 2026-09-05) are the
    # same: stamped with the workspace key, and every lookup — the run a route
    # loads by id, and the idempotency scan — compares against it, so a run
    # stamped with any other key is not found rather than forbidden.
    #
    # Three of these are NOT open to every caller while shared, because each
    # changes what the WHOLE team's dashboard shows: ``POST /mr/ingest`` and
    # ``POST /mr/ingest-pdf`` (an upload replaces that platform's figure for
    # everyone and is permanent) are admin/creator only, and so is the
    # ``gid``/``force`` half of ``POST /mr/ingest-sheet`` — a single-tab pull, and
    # a pull that skips the cooldown (which an admin still cannot fire more often
    # than the floor allows). A member's plain pull is unchanged. All 403 for a
    # member, and only while shared.
    #
    # ``DELETE /mr/datasets/{id}`` is listed here for the same reason
    # ``DELETE /mr/sources/{id}`` is: it operates on the shared listing but is NOT
    # open to every caller. A member may delete only a row whose ``created_by`` is
    # them; a pulled ``sheets:*`` tab and any row that predates attribution are
    # admin/creator only; a row outside the caller's workspace is a 404. Pinned
    # behaviourally in ``test_mr_cross_tenant.py`` ("the shared workspace"
    # section) — this comment is the map, that file is the proof.
    #
    # Deliberately still TENANT_SCOPED, above: ``POST /mr/reports/{kind}``,
    # ``/mr/runs*``, ``POST /mr/schedule/{period}`` and ``/mr/targets`` — a
    # person's own reports, run list, schedule and red lines.
    ("POST", "/api/mr/board-report"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/board-report/{run_id}/html"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/board-report/{run_id}/pdf"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # 2026-10-08: the vendor performance report. Reads the vendor sweep from
    # ``mr_snapshots`` (no tenant key - same exposure as the snapshot routes
    # below) and stamps its run with the WORKSPACE key, read back through
    # ``_may_read_run`` like a board run. Kill switch ``MR_VENDOR_REPORT``.
    ("GET", "/api/mr/vendor-report/periods"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/vendor-report"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/vendor-report/{run_id}/html"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/vendor-report/{run_id}/pdf"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # 2026-10-09: team report templates for the vendor report. The template is
    # the WORKSPACE's by owner decision (2026-10-08): any member may read a
    # sample, check HTML, preview, save or switch versions, so there is no admin
    # gate. Versions live in ``mr_runs`` under the workspace key; a version id
    # from another workspace is a 404. Previews and the placeholder examples
    # read the same vendor sweep the report does. Kill switch
    # ``MR_REPORT_TEMPLATES`` (and ``MR_VENDOR_REPORT``), default on.
    ("GET", "/api/mr/report-templates"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/report-templates"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/report-templates/extract"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/report-templates/check-html"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/report-templates/preview"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/report-templates/{version_id}/activate"): (WORKSPACE_SHARED,
                                                                  INTERNAL_ONLY),
    # A saved layout version's sections (or the built-in's), to arrange from by
    # hand. One doc read under the workspace key; another workspace's id is 404.
    ("GET", "/api/mr/report-templates/{version_id}/layout"): (WORKSPACE_SHARED,
                                                              INTERNAL_ONLY),
    # The documented starter file: generated from the placeholder vocabulary,
    # identical for every caller, no workspace data in it.
    ("GET", "/api/mr/report-templates/starter.html"): (SHARED_CATALOG, INTERNAL_ONLY),
    ("GET", "/api/mr/datasets"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("DELETE", "/api/mr/datasets/{dataset_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/ingest"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/ingest-pdf"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/ingest-sheet"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/lead-analysis"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/lead-analysis/pdf"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/overview"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/report-periods"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # MR snapshots: ``marketing_research_agent/snapshots.py`` has no ``user_id``
    # in any function — every row is keyed by vendor slug and date alone, while
    # the rest of the MR router scopes carefully. This is the inconsistency the
    # module docstring describes.
    ("GET", "/api/mr/snapshots"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/snapshots/capture"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/snapshots/deltas"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/snapshots/portfolio"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/snapshots/vendor/{slug}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/snapshots/vendor/{slug}/pdf"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/sources"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/sources"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("DELETE", "/api/mr/sources/{spreadsheet_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/trends"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/mr/workbook"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/mr/workbook/scan"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # SEO: ``state.save("brands", …)`` is a single global Firestore document,
    # and every other doc id is ``…-{brand_id}``.
    ("POST", "/api/seo-geo/ask/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/audit/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/audit/{brand_id}/run"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/brands/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/briefs/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/briefs/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/competitors/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/competitors/{brand_id}/profiles"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/competitors/{brand_id}/profiles/refresh"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/competitors/{brand_id}/track"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/draft-score/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # 2026-12-10: the brand's permanent rank + run history
    # (``seo_history/{brand_id}/…`` in the shared store). Same reach as
    # ``GET /competitors/{brand_id}`` and ``GET /brands/{brand_id}``, which
    # already serve the latest 12 days and the latest run to every member;
    # this serves the older days of the same series.
    ("GET", "/api/seo-geo/history/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/keywords/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/keywords/{brand_id}/run"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    # Search Console connect (2026-10-14, the a12 Inbox pattern). By the owner's
    # decision any signed-in member may connect a brand's Search Console, so
    # both are WORKSPACE_SHARED: one grant per brand, shared by the team.
    # ``start`` binds the consent ``state`` to the caller, the brand and the
    # purpose; ``complete`` refuses a state issued to anyone else and records
    # ``connected_by``. The sealed refresh token never leaves the server.
    ("POST", "/api/seo-geo/oauth/complete"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/oauth/start/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/overview"): (WORKSPACE_SHARED, EXTERNAL_OK),
    ("GET", "/api/seo-geo/pages/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/pages/{brand_id}/refresh"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/run/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/serp/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("GET", "/api/seo-geo/site-review/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/site-review/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/todos/{brand_id}/{todo_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
    ("POST", "/api/seo-geo/update-plan/{brand_id}"): (WORKSPACE_SHARED, INTERNAL_ONLY),
}

#: Size of the un-siloed surface at the time this file was written. This is a
#: *ratchet*, not a target: the workspace-tenancy migration should drive it
#: down, and nothing should drive it up without editing this number and saying
#: why in the commit.
#:
#: 47 → 48 on 2026-08-30: the four brand-blind ``/geo/optimizer/*`` routes were
#: replaced one-for-one by the four brand-scoped ``/geo/brands/{id}/page-check*``
#: routes (net zero), and ``GET /api/issues`` was added — a read over the same
#: shared brand registry every other GEO/SEO read already composes.
#:
#: 48 → 49 on 2026-09-02: ``GET /api/agents/health`` — the hub's per-agent
#: health rollup. Workspace-wide by design: it reads every caller's run rows
#: and names who used each agent, which is the panel's whole point for one
#: shared team and a per-caller filter the day a second tenant signs in.
#:
#: 49 → 55 on 2026-09-05: the MR workbook substrate. NOT six routes that got
#: wider — six routes that were always this wide and were labelled
#: TENANT_SCOPED anyway (``POST /mr/ask``, ``GET /mr/workbook``,
#: ``POST /mr/workbook/scan``, and the three ``/mr/sources`` routes). A
#: security review of a neighbouring route demonstrated the consequence in
#: production: one signed-in user enumerated another's connected sheet and
#: deleted it, token and all, and the suite stayed green because the ledger
#: said the routes were scoped and the MR cross-tenant suite never asked.
#:
#: The exposure is unchanged by this edit; what changed is that the number now
#: counts it. The registry stays shared on purpose (one shared service account
#: reads every sheet, one shared primary tracker feeds every caller, and the
#: nightly cron scans all of them), and the destructive path was closed
#: separately: ``DELETE /mr/sources/{id}`` now requires the caller and refuses
#: unless they connected the sheet or hold an admin/creator role.
#:
#: 55 → 57 on 2026-09-12: ``POST /api/blog/brands/{id}/voice`` and
#: ``POST /api/blog/brands/{id}/inventory``, moved out of SHARED_CATALOG. Same
#: story as the six above and the same non-event for the exposure: two routes
#: that were always workspace-wide, overwriting shared brand state through
#: billed model and crawl calls, wearing the label reserved for static
#: reference reads. The number now counts them.
#:
#: The MR pair audited alongside them — ``POST /mr/snapshots/capture`` and
#: ``POST /mr/workbook/scan`` — needed no move: they were already counted here
#: by the 2026-09-05 edit. Hence 57 and not 59.
#:
#: 57 → 70 on 2026-09-21: the shared MR workspace. Thirteen routes moved OUT of
#: TENANT_SCOPED, and this one is a real widening, unlike the two moves above —
#: so it is said plainly. On production only the cron account's copy of the
#: workbook-derived data was ever fresh, and every other account opened an empty
#: Overview, month picker and board-report builder. ``GET /mr/overview``,
#: ``/mr/trends``, ``/mr/report-periods``, ``/mr/lead-analysis`` (+ ``/pdf``),
#: ``/mr/datasets``, the three ``POST /mr/ingest*`` writes, the board report's
#: build and its two document routes, and ``DELETE /mr/datasets/{id}`` now serve
#: one deployment-wide copy to every signed-in member.
#:
#: What that does and does not change. The figures come from ONE workbook that
#: every member can already read in full through ``POST /mr/ask``,
#: ``GET /mr/workbook`` and ``GET /mr/config`` (all counted above), so the reach
#: is unchanged; what changes is freshness and convenience, not who can learn
#: what. The key is resolved by the server from its own configuration, never from
#: the request. No ``/api/mr`` route is in ``app.scopes.GEO_SCOPE_ROUTES``, so all
#: thirteen stay INTERNAL_ONLY and a GEO-only contractor is still refused on every
#: one (``test_a_geo_only_caller_is_refused_on_every_internal_route``). A person's
#: own reports, run list, schedule and targets did NOT move — they stay
#: TENANT_SCOPED above — and the routes that would let one member change what the
#: whole team sees are NOT open to every caller while shared: uploads, a forced
#: pull and a single-tab pull are admin/creator only, and ``DELETE
#: /mr/datasets/{id}`` lets a member delete only what they added.
#:
#: One thing is shared that is not a workbook figure, and is accepted: the shared
#: lead-analysis flag text prints the workspace account's ``bad_lead_rate_red``,
#: ``no_show_rate_red`` and ``canceled_rate_red`` targets, so those three
#: numbers are visible to every member (they are company thresholds).
#:
#: It ships OFF. Sharing turns on only when ``MR_WORKSPACE_SHARED`` is explicitly
#: ``1``/``true``/``yes``/``on``; production already has ``MR_CRON_USER_ID``, so
#: merely deploying changes nothing, and a typo in the switch fails closed.
#: Enabling it is one deliberate env change. Rollback is unsetting it (or ``0``)
#: — no redeploy of code, no data moved.
#:
#: 70 → 69 on 2026-09-22: the ``GET /api/agents/health`` entry removed — it was
#: ledgered on 2026-09-02 but the route never actually mounted (see the note at
#: its old place in the ledger), so the count described a service one route
#: larger than the one running.
#:
#: 69 → 76 on 2026-09-25: self-serve Graphics Designer brands. Seven routes
#: (``/api/gd/brands`` list/create/detail/patch, kit-asset and reference
#: uploads, reference delete) serve one company-wide brand set to every member
#: by the owner's decision; the picker ``GET /api/gd/brands`` moved here from
#: SHARED_CATALOG because it now lists rows members write. Archive is ADMIN_ONLY.
#:
#: 76 → 77 on 2026-10-08: ``GET /api/usage/team``. A chart manager reads their
#: reportees' ``runs`` rows and an admin every person's monthly count; the gate
#: is the org chart and ``is_admin`` inside the handler, not a tenancy filter,
#: so it is counted here where a cross-user read belongs. See its ledger entry.
# 77 -> 76 on 2026-10-08: GET /api/issues moved to ADMIN_ONLY (see its entry).
#: 76 -> 78 on 2026-10-09: ``POST /api/gd/brands/{brand_id}/uploads`` and
#: ``…/uploads/finalize`` — direct-to-GCS uploads for the same brand kit and
#: references the two multipart routes already write. No new reach: the same
#: company-wide brand set, the same ``_editable_brand`` gate, a second
#: transport for files over the relay's 4.5 MB limit.
#: 78 → 82 on 2026-10-08: the vendor performance report — periods, build, and
#: its HTML and PDF documents. A real widening of the counted surface, though not
#: of the reach: the figures are the vendor sweep every member can already read
#: through ``GET /mr/snapshots*`` (counted above), and the run is stamped with the
#: workspace key exactly like a board run. INTERNAL_ONLY, dark by default.
#: 82 → 88 on 2026-10-09: team report templates — the listing, save, activate,
#: sample reading, HTML check and preview routes. A real widening, said plainly:
#: by the owner's decision any member may change the template the whole team's
#: vendor report renders through, so these are WORKSPACE_SHARED with no admin
#: gate. Each version, and each day's sample-reading allowance, is keyed on the
#: workspace; a version id from another workspace answers 404. The figures they
#: preview are the vendor sweep already counted above. The starter download is
#: SHARED_CATALOG, not counted here. INTERNAL_ONLY, dark by default
#: (``MR_REPORT_TEMPLATES``).
#: 88 → 89 on 2026-10-09: ``GET /mr/report-templates/{version_id}/layout`` — one
#: saved layout version's sections, so "arrange by hand" can start from the active
#: template. Same reach as the listing above (any member, this workspace's
#: versions only; another workspace's id answers 404), split out so the listing
#: stays a bodiless read.
#: 89 → 90 on 2026-10-14: ``POST /api/seo-geo/oauth/complete``. Not a widening of
#: who can connect — ``oauth/start`` was already open to every member — but a
#: move of the step that stores the grant from a PUBLIC route (the Google
#: callback, gated only by a signed state) to an authenticated one whose state
#: must also match the caller. The public route is gone, so the anonymous
#: surface shrank by one as this count grew by one.
#: 90 → 92 on 2026-10-27: PR Writer (a13). ``PUT /api/pr/brands/{id}/card``
#: writes the one card per seo_geo brand that every member's next draft reads
#: (edit gated in the handler to the card's comms lead or an admin), and
#: ``GET /api/pr/members`` lists internal members' names and e-mails for the
#: reviewer pickers — a real, small widening of who sees colleagues' addresses,
#: accepted by the owner on 2026-10-27. Both INTERNAL_ONLY. Every run route is
#: participant-scoped and counted under TENANT_SCOPED, not here.
#: 92 → 93 on 2026-10-28: ``POST /api/pr/brands/{id}/card/suggest`` reads the
#: brand's own public web pages and makes one model call to suggest card
#: content. It writes nothing to the card (a per-brand lease doc only) and is
#: gated in the handler by the card PUT's rule (comms lead or admin), but it is
#: billed brand-level work reachable by every internal member who meets that
#: rule, so it is counted rather than hidden under SHARED_CATALOG.
#: 93 → 91 on 2026-12-01: the dead Canva surface deleted — ``GET
#: /api/canva/authorize`` and ``POST /api/canva/import`` (one module-global
#: ``_active_token`` shared by every caller), with its public callback. No
#: frontend called any of the three.
#: 91 → 92 on 2026-12-10: ``GET /api/seo-geo/history/{brand_id}`` — the SEO
#: brand's permanent rank-day and run history. Not a widening of reach: every
#: member already reads the latest 12 days and the latest run of the same
#: brand through ``GET /seo-geo/competitors/{id}`` and ``/brands/{id}``.
WORKSPACE_SHARED_BASELINE = 92

#: The GEO editor surface, BY NAME. Not a count — a count would let a future
#: route join the role while another left it and say nothing, and the thing
#: worth knowing about a per-agent role is exactly *which* routes it opens.
#:
#: :func:`test_the_geo_editor_surface_is_exactly_the_pinned_set` asserts this
#: equals the GEO_EDITOR_ONLY entries in the ledger, so adding a ninth route to
#: the role means editing this set in the same commit. That is the whole
#: intent: the role was introduced to be narrow, and "narrow" is a claim that
#: decays silently unless something holds it.
GEO_EDITOR_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        # 8 -> 9 on 2026-09-04: self-serve brand creation. Deliberate, and the
        # reason the role exists — adding a brand was the last thing in this
        # panel that still required a Creator.
        ("POST", "/api/geo/brands"),
        ("PUT", "/api/geo/brands/{brand_id}/config"),
        ("PUT", "/api/geo/brands/{brand_id}/personas"),
        ("PUT", "/api/geo/brands/{brand_id}/prompts"),
        ("POST", "/api/geo/brands/{brand_id}/prompts/bulk"),
        ("POST", "/api/geo/brands/{brand_id}/prompts/custom"),
        ("POST", "/api/geo/brands/{brand_id}/prompts/generate"),
        ("POST", "/api/geo/brands/{brand_id}/rescan"),
        ("POST", "/api/geo/brands/{brand_id}/strategy/generate"),
    }
)


# --------------------------------------------------------------------------- #
# Route discovery
# --------------------------------------------------------------------------- #

def _live_routes() -> set[tuple[str, str]]:
    """Every ``(method, path)`` the app actually serves.

    ``HEAD``/``OPTIONS`` are dropped: Starlette synthesises them and they carry
    no handler of their own, so classifying them would be noise.
    """
    out: set[tuple[str, str]] = set()
    for path, route in iter_api_routes(fastapi_app):
        for method in route.methods - {"HEAD", "OPTIONS"}:
            out.add((method, path))
    return out


_AUTH_GUARDS = {
    get_current_user: "user",
    require_admin: "admin",
    require_creator: "creator",
    # Without this entry a ``require_geo_editor`` route would walk out as
    # ``{"user"}`` — indistinguishable from an unguarded signed-in route — and
    # the GEO_EDITOR_ONLY label below would be an unchecked assertion about a
    # guard nothing could see.
    require_geo_editor: "geo_editor",
}


def _guards_of(route: APIRoute) -> set[str]:
    """Which auth dependencies this route resolves through.

    Walks the whole dependency tree rather than the top level: ``require_admin``
    and ``require_creator`` both depend on ``get_current_user``, and a router
    may attach a guard at include time rather than per endpoint.
    """
    found: set[str] = set()
    seen: set[int] = set()

    def walk(dep) -> None:
        if dep is None or id(dep) in seen:
            return
        seen.add(id(dep))
        if getattr(dep, "call", None) in _AUTH_GUARDS:
            found.add(_AUTH_GUARDS[dep.call])
        for sub in getattr(dep, "dependencies", []) or []:
            walk(sub)

    walk(route.dependant)
    return found


def _with_tenancy(*labels: str) -> list[tuple[str, str]]:
    """Ledger keys whose TENANCY label is one of ``labels``, sorted."""
    return sorted(mp for mp, (tenancy, _) in ROUTE_LEDGER.items() if tenancy in labels)


def _with_audience(label: str) -> list[tuple[str, str]]:
    """Ledger keys whose AUDIENCE label is ``label``, sorted."""
    return sorted(mp for mp, (_, audience) in ROUTE_LEDGER.items() if audience == label)


def _probe_url(path: str) -> str:
    """A concrete URL for a path template.

    Path parameters get a nonsense value on purpose: a route that refuses the
    caller before parsing them is behaving correctly, and one that 404s on the
    id *before* checking who is asking shows up here as a missing refusal.
    """
    url = path
    while "{" in url:
        head, _, rest = url.partition("{")
        _, _, tail = rest.partition("}")
        url = f"{head}conformance-probe{tail}"
    return url


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #

def test_every_route_is_classified() -> None:
    """A route the ledger does not mention fails here — the whole point.

    This is the test that would have caught SEO/GEO in June: not by proving the
    endpoints were unscoped, but by refusing to let 39 of them exist without
    anybody writing down what they do.
    """
    missing = sorted(_live_routes() - set(ROUTE_LEDGER))
    assert not missing, (
        "These routes are not in ROUTE_LEDGER. Read the handler, decide what it "
        "does about tenancy AND who may reach it, and add it to the right group "
        "in app/routers/tests/test_route_tenancy_conformance.py:\n  "
        + "\n  ".join(f"{m} {p}" for m, p in missing)
    )


def test_every_entry_carries_both_dimensions() -> None:
    """Unclassified is red in the audience dimension too, not just tenancy.

    Without this an entry could be written as a bare tenancy label — the shape
    every line in this file had until 2026-09-12 — and inherit no audience at
    all, which is the failure mode the second dimension exists to end. There is
    no default: a route is EXTERNAL_OK because somebody decided it should be.
    """
    bad = sorted(
        f"{m} {p}: {entry!r}"
        for (m, p), entry in ROUTE_LEDGER.items()
        if not (
            isinstance(entry, tuple)
            and len(entry) == 2
            and entry[0] in _AUTHENTICATED | {CRON_SECRET, PUBLIC_BY_DESIGN}
            and entry[1] in _AUDIENCES
        )
    )
    assert not bad, (
        "Every ledger entry is (tenancy, audience). These are not:\n  "
        + "\n  ".join(bad)
    )


def test_ledger_has_no_stale_entries() -> None:
    """A deleted route must leave the ledger, or the counts below start lying."""
    stale = sorted(set(ROUTE_LEDGER) - _live_routes())
    assert not stale, (
        "These ledger entries no longer match a live route — delete them:\n  "
        + "\n  ".join(f"{m} {p}" for m, p in stale)
    )


def test_classifications_match_the_real_dependency_graph() -> None:
    """The label must agree with the guard the route actually sits behind.

    Catches the reverse mistake from :func:`test_every_route_is_classified`: a
    route that *is* in the ledger, but whose guard was later loosened —
    ``require_creator`` swapped for ``get_current_user`` in a hurry — while the
    label kept saying CREATOR_ONLY.
    """
    wrong: list[str] = []
    for path, route in iter_api_routes(fastapi_app):
        guards = _guards_of(route)
        for method in route.methods - {"HEAD", "OPTIONS"}:
            entry = ROUTE_LEDGER.get((method, path))
            if entry is None:
                continue  # reported by test_every_route_is_classified
            label = entry[0]
            if label in (CRON_SECRET, PUBLIC_BY_DESIGN):
                expected_empty = True
            else:
                expected_empty = False
            if expected_empty and guards:
                wrong.append(f"{method} {path}: {label} but has guards {sorted(guards)}")
            elif not expected_empty and not guards:
                wrong.append(f"{method} {path}: {label} but has NO auth dependency")
            elif label == ADMIN_ONLY and "admin" not in guards:
                wrong.append(f"{method} {path}: ADMIN_ONLY but no require_admin")
            elif label == CREATOR_ONLY and "creator" not in guards:
                wrong.append(f"{method} {path}: CREATOR_ONLY but no require_creator")
            elif label == GEO_EDITOR_ONLY and "geo_editor" not in guards:
                wrong.append(
                    f"{method} {path}: GEO_EDITOR_ONLY but no require_geo_editor"
                )
            # The reverse, and the one that actually bites: a route wearing the
            # narrow guard while the ledger still calls it something broader is
            # a silent DOWNGRADE — the label promises Creator, the code accepts
            # any GEO editor. Caught in both directions or not at all.
            elif label != GEO_EDITOR_ONLY and "geo_editor" in guards:
                wrong.append(
                    f"{method} {path}: {label} but sits behind "
                    "require_geo_editor — classify it GEO_EDITOR_ONLY"
                )
    assert not wrong, "Ledger disagrees with the dependency graph:\n  " + "\n  ".join(wrong)


def test_workspace_shared_surface_has_not_grown_silently() -> None:
    """Ratchet on the un-siloed surface.

    Shrinking this is the migration's job and needs the baseline lowered in the
    same commit. Growing it is occasionally legitimate — and must be a sentence
    somebody wrote on purpose, not a diff nobody noticed.
    """
    actual = len(_with_tenancy(WORKSPACE_SHARED))
    assert actual <= WORKSPACE_SHARED_BASELINE, (
        f"WORKSPACE_SHARED grew from {WORKSPACE_SHARED_BASELINE} to {actual}. "
        "If that is deliberate, raise WORKSPACE_SHARED_BASELINE and say why."
    )
    assert actual == WORKSPACE_SHARED_BASELINE, (
        f"WORKSPACE_SHARED is down to {actual} from {WORKSPACE_SHARED_BASELINE} — "
        "nice. Lower WORKSPACE_SHARED_BASELINE to lock the win in."
    )


def test_the_geo_editor_surface_is_exactly_the_pinned_set() -> None:
    """The per-agent role opens these nine routes and no others.

    Two-sided, like the WORKSPACE_SHARED ratchet above and for the same reason:
    a role introduced as "narrow" stays narrow only while something refuses to
    let it widen quietly. Granting a tenth route to the GEO editors is a real
    permission change and has to be typed into GEO_EDITOR_ROUTES to ship, where
    it is one line in a diff a reviewer reads. That is exactly what the ninth
    (``POST /api/geo/brands``) did.

    The set is checked against the ledger AND against the live dependency
    graph, so it cannot be satisfied by relabelling alone: a route the ledger
    calls GEO_EDITOR_ONLY that does not actually resolve through
    ``require_geo_editor`` fails
    :func:`test_classifications_match_the_real_dependency_graph`, and a route
    that resolves through it without the label fails there too.
    """
    labelled = set(_with_tenancy(GEO_EDITOR_ONLY))
    assert labelled == set(GEO_EDITOR_ROUTES), (
        "The GEO editor surface changed. Added routes:\n  "
        + "\n  ".join(f"{m} {p}" for m, p in sorted(labelled - GEO_EDITOR_ROUTES))
        + "\nRemoved routes:\n  "
        + "\n  ".join(f"{m} {p}" for m, p in sorted(GEO_EDITOR_ROUTES - labelled))
        + "\nIf that is deliberate, edit GEO_EDITOR_ROUTES and say why in the commit."
    )

    live = {
        (method, path)
        for path, route in iter_api_routes(fastapi_app)
        if "geo_editor" in _guards_of(route)
        for method in route.methods - {"HEAD", "OPTIONS"}
    }
    assert live == set(GEO_EDITOR_ROUTES), (
        "routes actually behind require_geo_editor do not match the pinned set: "
        f"unexpected={sorted(live - GEO_EDITOR_ROUTES)} "
        f"missing={sorted(GEO_EDITOR_ROUTES - live)}"
    )


def test_the_geo_editor_role_did_not_widen_the_shared_surface() -> None:
    """The narrowing must not have leaked out as growth somewhere else.

    Reclassifying the eight routes as WORKSPACE_SHARED would have been the
    path of least resistance and would have moved the baseline 49 → 57 —
    "eight more routes every signed-in caller can reach", which is the precise
    thing the ratchet was built to catch and the precise opposite of what this
    change did. Asserting the two sets are disjoint states that in one line.
    """
    shared = set(_with_tenancy(WORKSPACE_SHARED))
    assert not (shared & GEO_EDITOR_ROUTES), sorted(shared & GEO_EDITOR_ROUTES)
    assert len(shared) == WORKSPACE_SHARED_BASELINE


@pytest.mark.parametrize(("method", "path"), _with_tenancy(*_AUTHENTICATED))
def test_authenticated_routes_refuse_an_anonymous_caller(
    method: str, path: str, unauthenticated
) -> None:
    """Every non-public route must answer 401/403 with no bearer token.

    Runs against the real ``get_current_user`` — ``unauthenticated`` drops the
    override — so this exercises the actual guard, not a stub. Path parameters
    are filled with a nonsense value on purpose: a route that rejects the caller
    before parsing them is behaving correctly, and one that 404s on the id
    *before* checking the token would show up here as a missing 401.
    """
    unauthenticated()
    url = _probe_url(path)
    resp = client.request(method, url)
    assert resp.status_code in (401, 403), (
        f"{method} {url} answered {resp.status_code} to an anonymous caller; "
        "expected 401 or 403."
    )


@pytest.mark.parametrize(("method", "path"), _with_tenancy(CRON_SECRET))
def test_cron_routes_reject_a_missing_or_wrong_secret(method: str, path: str) -> None:
    """The cron endpoints carry no AUTH dependency — assert the real guard.

    Labelling them CRON_SECRET is a claim about ``require_cron_caller``, which
    the dependency-graph scan does not count as a user guard. This is the test
    that makes the claim answerable: no header, and a wrong header, must both
    be refused. 503 counts as refusal — that is what the guard answers when
    nothing is configured at all, which is still "you did not get in".
    """
    for headers in ({}, {"x-cron-key": "not-the-key"}):
        resp = client.request(method, path, headers=headers)
        assert resp.status_code in (401, 403, 503), (
            f"{method} {path} answered {resp.status_code} with headers={headers}; "
            "a cron endpoint must refuse an unauthenticated caller."
        )


#: Each cron's OWN key. One leaked key buys one job, and rotating one never
#: breaks another — so two routes sharing a key is a defect, not a shortcut.
CRON_KEY_ENVS = {
    ("POST", "/api/cron/provider-balance"): "PROVIDER_BALANCE_CRON_KEY",
    ("POST", "/api/geo/cron/poll"): "GEO_CRON_KEY",
    ("POST", "/api/inbox/cron/poll"): "INBOX_CRON_KEY",
    ("POST", "/api/mr/cron/refresh"): "MR_CRON_KEY",
    ("POST", "/api/seo-geo/cron/run"): "SEO_CRON_KEY",
}


def _cron_key_envs_of(route: APIRoute) -> list[str]:
    """The ``require_cron_caller`` key env(s) anywhere in this route's dependency tree."""
    found: list[str] = []

    def walk(dep) -> None:
        env = getattr(getattr(dep, "call", None), "cron_key_env", None)
        if env:
            found.append(env)
        for sub in getattr(dep, "dependencies", []) or []:
            walk(sub)

    walk(route.dependant)
    return found


def test_every_cron_route_sits_behind_require_cron_caller_with_its_own_key() -> None:
    """The guard is a dependency now, so its presence is checkable, not assumed.

    Exactly the CRON_SECRET routes carry it, each once, each with its own key.
    A new cron added without the guard, or with a neighbour's key, is red here.
    """
    seen: dict[tuple[str, str], list[str]] = {}
    for path, route in iter_api_routes(fastapi_app):
        envs = _cron_key_envs_of(route)
        for method in route.methods - {"HEAD", "OPTIONS"}:
            if envs or (method, path) in CRON_KEY_ENVS:
                seen[(method, path)] = envs
    assert seen == {mp: [env] for mp, env in CRON_KEY_ENVS.items()}
    assert set(CRON_KEY_ENVS) == set(_with_tenancy(CRON_SECRET))


@pytest.mark.parametrize(("method", "path"), _with_tenancy(CRON_SECRET))
def test_a_cron_route_accepts_only_a_token_bound_to_its_own_url(
        method: str, path: str, monkeypatch) -> None:
    """With OIDC on, each route asks the verifier for ITS URL on each allowed
    origin — so a token minted for one cron cannot drive another — and a
    refused token is a 401 before the handler runs. The verifier is stubbed:
    google-auth's own checks are exercised in ``tests/test_cron_registry.py``.
    """
    for env in CRON_KEY_ENVS.values():
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("CRON_OIDC_AUDIENCES", "https://svc-a.example,https://svc-b.example")
    monkeypatch.setenv("CRON_OIDC_EMAILS", "cron-invoker@p.iam.gserviceaccount.com")
    asked: list[object] = []

    def refuse(token, request, audience=None, **kwargs):  # noqa: ARG001
        asked.append(audience)
        raise ValueError("Token has wrong audience")

    monkeypatch.setattr(security.google_id_token, "verify_oauth2_token", refuse)
    resp = client.request(method, path, headers={"Authorization": "Bearer minted-elsewhere"})
    assert resp.status_code == 401, resp.text
    assert asked == [[f"https://svc-a.example{path}", f"https://svc-b.example{path}"]]


# --------------------------------------------------------------------------- #
# The audience gate
#
# Everything above asks "whose rows?". Everything below asks "who is in the
# room?" — and answers it by driving the real app with real tokens rather than
# by reading the dependency graph, because the graph is what looked fine for
# two months while four contractors could read the company marketing tracker.
# --------------------------------------------------------------------------- #

#: A GEO-only principal, and the three shapes of account that must NOT be one.
#: ``geo-only@aivirtual.com`` is an outside-domain address on purpose: it is
#: the case the whole change exists for.
_GEO_ONLY = "geo-only@aivirtual.com"
_MEMBER = "colleague@legalsoft.com"
_ADMIN = "boss@legalsoft.com"
_CREATOR = "owner@legalsoft.com"

#: Tenancy labels whose own guard answers 403 to a non-role-holder, so a 403
#: there does not by itself prove the scope wall ran.
_ROLE_GATED = {ADMIN_ONLY, CREATOR_ONLY, GEO_EDITOR_ONLY}


@pytest.fixture()
def scoped_app(monkeypatch, tmp_path):
    """The real app, real ``get_current_user``, real tokens, no egress.

    No dependency override anywhere: exercising the actual guard chain is the
    entire point, and an override of ``get_current_user`` would take the scope
    wall's principal out with it. The directory's autouse fixture restores the
    overrides dict afterwards either way.
    """
    import httpx

    import google.auth
    from app.services import drive_source
    from marketing_research_agent.sources import sheets_source as ss

    def _blocked(*args, **kwargs):
        raise AssertionError("outbound network attempted from a test")

    for module, name in (
        (httpx, "get"), (httpx, "post"), (httpx, "request"), (httpx, "stream"),
        (google.auth, "default"),
        (ss, "_sheets_service"), (ss, "_default_fetcher"), (ss, "_default_xlsx_fetcher"),
        (drive_source, "build_drive_service"),
    ):
        monkeypatch.setattr(module, name, _blocked, raising=False)

    monkeypatch.setattr(settings, "jwt_secret", "scope-test-key-" + "0" * 32)
    monkeypatch.setattr(settings, "allowed_email_domains", "legalsoft.com")
    monkeypatch.setattr(settings, "allowed_emails", _GEO_ONLY)
    monkeypatch.setattr(settings, "geo_only_emails", _GEO_ONLY)
    # All eight real GEO-only accounts are ALSO GEO editors, so the probe is
    # one too — otherwise the nine registry routes would answer 403 for the
    # role rather than the scope and the journey sweep would prove nothing.
    monkeypatch.setattr(settings, "geo_editor_emails", _GEO_ONLY)
    monkeypatch.setattr(settings, "admin_emails", _ADMIN)
    monkeypatch.setattr(settings, "creator_emails", _CREATOR)
    monkeypatch.setenv("MR_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("SEO_LOCAL_DIR", str(tmp_path / "seo"))
    fastapi_app.dependency_overrides.pop(get_current_user, None)
    # ``raise_server_exceptions=False``: an offline handler may blow up on the
    # blocked datastore, and a 500 is a perfectly good "not 403".
    return TestClient(fastapi_app, raise_server_exceptions=False)


def _headers(email: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_token('u-probe', email)}"}


def _detail(resp) -> str:
    """The ``detail`` string, or "" for a body that is not our JSON error."""
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 — a PDF/blob body is not a failure here
        return ""
    return str(payload.get("detail", "")) if isinstance(payload, dict) else ""


def test_the_external_surface_is_what_the_service_enforces() -> None:
    """The ledger's EXTERNAL_OK set IS ``app.scopes.GEO_SCOPE_ROUTES``.

    Two statements of one fact, bound together so neither can move alone. The
    ledger is where a reviewer looks; the scopes table is what the running
    service consults. A route quietly added to the code table would otherwise
    widen the contractor-visible surface with nothing in the diff to read, and
    a route added to the ledger alone would be a promise the service does not
    keep. Either one fails here.
    """
    ledger_external = set(_with_audience(EXTERNAL_OK))
    assert ledger_external == set(GEO_SCOPE_ROUTES), (
        "Ledger EXTERNAL_OK and app/scopes.py GEO_SCOPE_ROUTES disagree.\n"
        f"  in the ledger only: {sorted(ledger_external - GEO_SCOPE_ROUTES)}\n"
        f"  in scopes.py only:  {sorted(GEO_SCOPE_ROUTES - ledger_external)}"
    )


def test_every_route_sits_behind_the_scope_wall() -> None:
    """The structural half: the wall is ON every router, not on some of them.

    This is the test that goes red when someone drops
    ``dependencies=[Depends(deny_outside_geo)]`` from a router — before any
    request is made and whatever the handlers do. Deliberately about the
    dependency graph rather than behaviour, because behaviour only reveals the
    gap on routes somebody remembered to probe, and "somebody remembered" is
    the failure mode this whole file exists to remove.

    ``GET /`` is the one exemption: it is declared on the ``FastAPI`` object
    itself, not through a router, so no include-time dependency can reach it.
    A SECOND app-level route fails here — which is the right outcome, because
    the next one will not be a static banner.
    """
    unwalled: set[tuple[str, str]] = set()
    for path, route, mount_deps in iter_api_routes_with_mount_deps(fastapi_app):
        # Where the include-time dependency lives is a FastAPI version detail:
        # flattened includes merged it into ``route.dependant``, wrapped ones
        # keep it on the include context (``mount_deps``). Either counts.
        calls: set = set(mount_deps)

        def walk(dep, sink=calls) -> None:
            if dep is None:
                return
            sink.add(getattr(dep, "call", None))
            for sub in getattr(dep, "dependencies", []) or []:
                walk(sub, sink)

        walk(route.dependant)
        if deny_outside_geo in calls:
            continue
        for method in route.methods - {"HEAD", "OPTIONS"}:
            unwalled.add((method, path))

    assert unwalled == set(UNREACHABLE_BY_THE_WALL), (
        "These routes do not resolve through deny_outside_geo, so a GEO-only "
        "account reaches them. Mount the router with "
        "dependencies=[Depends(deny_outside_geo)] in app/main.py:\n  "
        + "\n  ".join(f"{m} {p}" for m, p in sorted(unwalled - UNREACHABLE_BY_THE_WALL))
    )


@pytest.mark.parametrize(("method", "path"), _with_audience(INTERNAL_ONLY))
def test_a_geo_only_caller_is_refused_on_every_internal_route(
    method: str, path: str, scoped_app
) -> None:
    """The behavioural half, over the WHOLE ledger — not five admin routes.

    Its predecessor (``tests/test_allowlist_live_routes.py``) checked
    ``/api/admin/settings``, ``/api/admin/users``, ``/api/admin/analytics``,
    ``/api/admin/db/collections`` and ``/api/cron/jobs``. All five passed for
    two months while ``POST /api/mr/ask`` — not an admin route, so nobody
    thought to list it — served the whole marketing tracker to four outside
    contractors. The fix for a hand-enumerated test is not a longer
    hand-enumeration; it is to drive every row of the ledger.

    Where the route has no role guard of its own, the refusal must carry the
    scope wall's own message: a 403 from ``require_admin`` would satisfy a
    status-code assertion while proving nothing about the wall.
    """
    resp = scoped_app.request(method, _probe_url(path), headers=_headers(_GEO_ONLY))
    assert resp.status_code == 403, (
        f"{method} {path} answered {resp.status_code} to a GEO-only account; "
        "it is INTERNAL_ONLY and must be refused."
    )
    if ROUTE_LEDGER[(method, path)][0] not in _ROLE_GATED:
        assert _detail(resp) == SCOPE_REFUSED, (
            f"{method} {path} was refused by something other than the scope "
            f"wall ({_detail(resp)!r}); the wall is what must be doing this."
        )


@pytest.mark.parametrize(("method", "path"), _with_audience(EXTERNAL_OK))
def test_a_geo_only_caller_completes_the_whole_geo_journey(
    method: str, path: str, scoped_app
) -> None:
    """The other half, and the one that decides whether this shipped or broke.

    Sign in, land on the shell, open the GEO workspace, and do everything
    ``require_geo_editor`` permits — with no 403 anywhere. Only 403 is
    asserted: these handlers run for real against a blocked datastore and may
    answer 404, 422, 500 or 502 for their own honest reasons, none of which is
    "you are not allowed in here".
    """
    resp = scoped_app.request(method, _probe_url(path), headers=_headers(_GEO_ONLY))
    assert resp.status_code != 403, (
        f"{method} {path} answered 403 to a GEO-only account: {_detail(resp)!r}. "
        "It is part of the GEO journey and must stay open."
    )


def test_the_seo_overview_a_geo_only_account_reaches_carries_no_search_console_block(
    scoped_app,
) -> None:
    """``GET /api/seo-geo/overview`` is EXTERNAL_OK only because the console
    shell reads it; GEO uses none of its Search Console data. So the per-brand
    ``gsc`` block — who connected it, when, which property — is left out for a
    GEO-only principal, end to end through the real token and the scope wall,
    while a member still gets it."""
    geo = scoped_app.get("/api/seo-geo/overview", headers=_headers(_GEO_ONLY))
    assert geo.status_code == 200, geo.text
    assert geo.json()["brands"], "the overview must still list the brands"
    assert all("gsc" not in c and "gsc_connected" not in c for c in geo.json()["brands"])

    member = scoped_app.get("/api/seo-geo/overview", headers=_headers(_MEMBER))
    assert member.status_code == 200, member.text
    assert all("gsc" in c for c in member.json()["brands"])


@pytest.mark.parametrize("email", [_MEMBER, _ADMIN, _CREATOR])
@pytest.mark.parametrize(("method", "path"), sorted(ROUTE_LEDGER))
def test_the_scope_wall_refuses_nobody_who_is_not_geo_only(
    email: str, method: str, path: str, scoped_app
) -> None:
    """The negative, stated as the thing most likely to go wrong.

    A plain workspace member, an admin and a creator must reach exactly what
    they reached before this existed — across every route, not a sample. They
    still meet their own guards (a member gets 403 from ``require_admin``, as
    they always did), so the assertion is not on the status code but on the
    message: the scope wall must never be the thing that refused them.
    """
    resp = scoped_app.request(method, _probe_url(path), headers=_headers(email))
    assert _detail(resp) != SCOPE_REFUSED, (
        f"{method} {path} refused {email} with the GEO scope wall. No account "
        "outside GEO_ONLY_EMAILS may ever see this refusal."
    )
