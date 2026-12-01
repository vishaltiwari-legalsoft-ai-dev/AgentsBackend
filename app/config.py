"""Typed application configuration loaded from environment variables.

Service credentials are optional at boot so the server can start while they are
being filled in; each service raises a clear error when first used without its
required configuration (see `require`).
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache

from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict

# Project owners — always granted the top-tier Creator role (Super Admin + the
# ability to manage secrets/integrations from the UI), regardless of any env
# config. These are the people who built and own the panel/project.
CREATOR_EMAILS_DEFAULT: frozenset[str] = frozenset(
    {
        "vishal.tiwari@legalsoft.com",
        "vishaltiwari230996@gmail.com",
    }
)


def email_in(email: str, entries: set[str]) -> bool:
    """Whether an address matches a role/scope list.

    An entry is either a full address (``ana@x.com``) or a whole domain written
    with a leading ``@`` (``@aivirtual.com``), which matches every mailbox at
    exactly that domain — subdomains are NOT implied. Case-insensitive.
    """
    address = email.strip().lower()
    if not address or "@" not in address:
        return False
    return address in entries or "@" + address.rpartition("@")[2] in entries


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Server
    # Defaults to production so an unset APP_ENV fails *secure*: the catch-all
    # handler in app.main only echoes raw exception text (file paths, Firestore
    # doc ids, provider error bodies) when this is explicitly "development".
    # Local dev opts in via APP_ENV=development in .env.
    app_env: str = "production"
    port: int = 8080
    # Comma-separated list of allowed browser origins (the Vercel frontend).
    cors_origins: str = "http://localhost:3000,http://localhost:3001,http://localhost:8000"

    # Auth
    jwt_secret: str = ""
    jwt_expires_minutes: int = 60 * 24 * 7
    # Google OAuth (Identity Services). The Web Client ID is used both in the
    # frontend button and as the audience when verifying ID tokens here.
    google_client_id: str = ""
    # Comma-separated emails granted Super Admin (analytics + user directory).
    # Entries are full addresses or ``@domain`` for every mailbox at a domain
    # (see ``email_in``). ``@aivirtual.com`` is the shipped default by owner
    # decision (2026-09-24): every mailbox there is an admin. Both Cloud Run
    # services set ADMIN_EMAILS as an env var, and an env value REPLACES this
    # default rather than merging with it — so the list that matters live is
    # the service's, and it has to carry ``@aivirtual.com`` itself.
    admin_emails: str = "@aivirtual.com"
    # Comma-separated emails granted the Creator role (Super Admin + secrets /
    # integration management). The CREATOR_EMAILS_DEFAULT owners are always
    # Creators even when this is empty.
    creator_emails: str = ""
    # Comma-separated emails granted the GEO editor role: the eight
    # registry-shaping GEO routes (prompts, personas, brand config, rescan,
    # strategy generation) and nothing else.
    #
    # This is the first per-agent role in the service, and it exists because
    # the alternative was worse. Six people need to administer the GEO agent;
    # the only elevated role was Creator, which also unlocks Settings →
    # Secrets, the admin database viewer, model config and every other agent.
    # Granting eight people that to let them edit prompt universes would have
    # been a far larger permission change than this one.
    #
    # Creators are GEO editors implicitly (see ``security.is_geo_editor``), so
    # they are not repeated here. Emptying this leaves GEO editing exactly
    # where it was before the role existed: Creator-only.
    #
    # Since 2026-09-25 (owner decision) every mailbox at an allowed domain is
    # an editor by default — current and future, with no per-user entry to
    # forget. The domain rules are what deliver that. The three editors who
    # used to be named one address at a time (miguel, yans.suarez, franceska)
    # now ride their domain rules too: on 2026-09-28 the owner admitted their
    # companies wholesale as Legal Soft internal brands (see
    # ``allowed_email_domains``), so per-person entries here would only be a
    # second copy of the same grant.
    geo_editor_emails: str = (
        "@legalsoft.com,"
        "@aivirtual.com,"
        "@usimmigration.ai,"
        "@medvirtual.ai,"
        "@aianswering.ai"
    )

    # Comma-separated emails whose reach is LIMITED to the GEO workspace: the
    # GEO panel, the shell that has to render before it, and nothing else. Same
    # parsing as every list above; see ``app.scopes`` for the route table it
    # gates and ``security.is_geo_only`` for who it applies to.
    #
    # This is a SCOPE, not a role, and it is the opposite direction of travel
    # from ``geo_editor_emails`` directly above: that one ADDS nine routes to
    # an account, this one REMOVES every route outside one workspace. The two
    # mean different things — an address here with no GEO editor role gets a
    # read-only GEO panel and nothing else; an address in both gets the
    # editable panel and nothing else. Keeping them separate is what lets
    # either move alone.
    #
    # The shipped default is EMPTY and must stay empty: scoping is strictly
    # opt-in, per exact address, via the GEO_ONLY_EMAILS env var on the
    # service. Owner decision 2026-09-25, after a production screenshot showed
    # an aivirtual.com mailbox landing on a "GEO ONLY" console: every mailbox
    # at an allowed domain — current and future — gets the whole hub by
    # default, and nobody falls into this scope because a code default
    # happened to name them. A non-empty default here is the defect, not a
    # convenience. To scope somebody, set the env var with their address.
    #
    # Entries are exact addresses ONLY. ``@domain`` entries are ignored (see
    # ``geo_only_email_set``) and logged at startup, because the domains
    # ``allowed_email_domains`` admits wholesale are the companies this
    # service exists for, and a single domain rule here would scope an entire
    # company to one panel.
    #
    # Creators and admins are never GEO-only regardless of what is listed here
    # (see ``security.is_geo_only``), so an owner cannot lock themselves out of
    # their own panel with a typo.
    geo_only_emails: str = ""

    # --- Sign-in allowlist -------------------------------------------------
    # Cloud Run runs --allow-unauthenticated, so /api/auth/google is the ONLY
    # thing standing between the public internet and every endpoint (and the
    # platform's LLM billing). A verified Google account may sign in only when
    # its domain is listed here or its full address is in `allowed_emails`.
    # Comma-separated; subdomains are NOT implied (list them explicitly).
    #
    # aivirtual.com was admitted as a whole domain on 2026-09-24 by owner
    # decision: every mailbox there gets the full Agent Hub, provisioned and
    # de-provisioned by that company, not here.
    #
    # aianswering.ai, medvirtual.ai and usimmigration.ai were admitted the
    # same way on 2026-09-28 (owner decision, with CEO sign-off): they are
    # Legal Soft internal brands adopting the platform, and every mailbox at
    # each of them — current and future — gets exactly what a legalsoft.com
    # mailbox gets: sign-in, the whole hub, every agent at full capacity, and
    # the GEO editor role via the domain rules in ``geo_editor_emails``.
    # Nothing about the GEO-only scope changed: it still names nobody by
    # default and remains opt-in per exact address (``geo_only_emails``).
    #
    # The production and staging services carry this same value as a plain
    # ALLOWED_EMAIL_DOMAINS env var, which overrides this default — change
    # both or neither.
    allowed_email_domains: str = (
        "legalsoft.com,aivirtual.com,aianswering.ai,medvirtual.ai,usimmigration.ai"
    )
    # Comma-separated individual addresses allowed regardless of domain — the
    # exception list for contractors/clients. Fillable via env, no code change.
    #
    # Every entry below is now REDUNDANT with a domain rule above: all four
    # domains sign in wholesale since 2026-09-28. They are kept on purpose,
    # the way lynie.t was kept when aivirtual.com was admitted, so no named
    # editor's access hinges on a domain rule staying — pruning a domain from
    # the list above must never silently off-board the people this platform
    # was opened up for.
    allowed_emails: str = (
        "lynie.t@aivirtual.com,"
        "miguel@usimmigration.ai,"
        "yans.suarez@medvirtual.ai,"
        "franceska@aianswering.ai"
    )

    # --- Inbox Triage (a12) ------------------------------------------------
    # The OAuth client for Gmail consent, and for the SEO agent's Search
    # Console connect, which reuses it. A separate setting from the sign-in
    # client above, but in the deployed environments it holds that same Web
    # client (project helpful-charmer-498509-v5, External consent screen).
    inbox_google_client_id: str = ""
    inbox_google_client_secret: str = ""
    # Fernet key that seals the stored Gmail refresh token. Generate it with
    # ``python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"``.
    # Empty = connecting is refused with 503; a token is never stored in the clear.
    inbox_token_key: str = ""

    # OpenRouter (agent LLM + image generation)
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # Reasoning model — the agent's "brain" for piecing everything together:
    # brand persona compilation, creative-type decision, and master-prompt
    # synthesis. A top-tier model is important for faithfully preserving brand
    # detail and making good art-direction calls.
    openrouter_model: str = "anthropic/claude-opus-4.6"
    # Fast slot: the model behind every ``fast=True`` call (PR Writer intake,
    # screen and fact-check, Inbox Triage, GEO and SEO JSON, GD suggestions).
    # Claude Sonnet 5.5 since 2026-10-28: Sonnet 4.5, the previous default,
    # retires on the Claude API on 2026-11-30 and 5.5 is Anthropic's named
    # replacement. It reasons on every call (OpenRouter: reasoning mandatory)
    # and does not take ``temperature``. Env: OPENROUTER_FAST_MODEL; an admin
    # override in Firestore app_config/global (per agent or global) outranks it.
    openrouter_fast_model: str = "anthropic/claude-sonnet-5.5"
    # Reasoning effort sent with fast-slot calls to a model that thinks by
    # default (Claude 5 family; see openrouter.fast_reasoning_body). Empty
    # sends none. Env: OPENROUTER_FAST_REASONING_EFFORT.
    openrouter_fast_reasoning_effort: str = "low"
    # Image-output model: GD Stage 2 (subject blend), the Stage-4 AI compositor
    # and the Creative Agent rail (carousel Stage 2, brochure backgrounds, blog
    # images). GPT Image 2.5 Sunburst (OpenAI, precision tier), chosen on a live
    # comparison 2026-10-08: exact AR at every preset (4:5 included, rendered
    # natively via an explicit WxH), kept the Stage-1 background on 4/4 ratios
    # where Gemini 3 Pro Image mirrored it (4:5) or added a room (16:9), ~$0.09
    # vs $0.14 and ~42 s vs ~27 s per 2K image. Served by OpenRouter's Images
    # API (app.services.openrouter routes it). Known trade-off: it seats the
    # subject higher than openai/gpt-5.4-image-2 does, so the default left text
    # column overlapped the face on 3/4 ratios; gpt-5.4-image-2 kept clear but
    # costs ~4x ($0.36) and takes ~2.5x as long (~100 s). Env: OPENROUTER_IMAGE_MODEL.
    openrouter_image_model: str = "openai/gpt-image-2.5-sunburst"
    # GD Stage 1 (brand gradient) only. Kept on Gemini 3 Pro Image: on the same
    # comparison its gradients hit the brand stops within CIEDE2000 1.4-2.2,
    # where GPT Image 2.5 drifted 3.4-4.6 (royal-blue end rendered ~#013CAB
    # against #1746A2) on all four ratios. Env: GD_GRADIENT_IMAGE_MODEL.
    gd_gradient_image_model: str = "google/gemini-3-pro-image"
    # Optional alternative/background model toggle.
    openrouter_image_model_hero: str = "black-forest-labs/flux.2-max"
    # Vision-capable model used for OCR / reading uploaded images.
    openrouter_vision_model: str = "openai/gpt-4o-mini"
    # Stage-3 polish fan-out (Graphics Designer Text Optimizer). A PREMIUM
    # image-EDIT model by default: collision fixes and text fidelity are decided
    # here. Also drives the Step-5 final tweak. Kept on Gemini 3 Pro Image after
    # the 2026-10-08 live E2E: on the same composites the QA preservation gate
    # passed 3/6 Gemini polishes but 1/12 GPT Image 2.5 Sunburst ones (text
    # altered), so a GPT polish ships the deterministic fallback almost every
    # time while still being billed. Env var: GD_POLISH_IMAGE_MODEL.
    gd_polish_image_model: str = "google/gemini-3-pro-image"
    # Auto-mode planner (Graphics Designer): plans gradient/element/text/logo
    # from the user's brief. Routed through OpenRouter like every model here.
    gd_planner_model: str = "openai/gpt-5.6-sol"
    # Creative Agent (brochure / flyer) — operational settings, defined once
    # here. ENV-ONLY (env var = the name upper-cased, e.g. GD_FLYER): changing
    # one is a redeploy, not a console switch — a non-secret runtime override
    # list comes with the template system. Each is typed and parsed ONCE, here,
    # at startup: a bad value (GD_FLYER=maybe, a zero or negative cap) stops the
    # service with the field's name. Readers use the typed value directly.
    # Offer and accept the one-page flyer. OFF until the flyer is redesigned
    # (its output was judged not usable).
    gd_flyer: bool = False
    # Paper sizes offered (comma-separated) and the one used when the user
    # picks none — narrowed to what the renderer can make, and checked at
    # startup, by creative/document_rules.py (paper_rules / check_settings).
    gd_paper_sizes: str = "letter,a4"
    gd_default_paper_size: str = "letter"
    # A generation whose heartbeat is older than this is presumed dead and a
    # new press may reclaim the run (seconds). Cloud Run's request cap: the
    # first heartbeat only lands after the image work (one image call can take
    # minutes), so anything shorter lets a second press double-bill a build
    # that is still running.
    gd_generation_stale_seconds: PositiveInt = 900
    # Caps on what a user may supply (characters). These strings are printed
    # into PDFs (some as link targets) and sit next to model prompts.
    gd_fact_line_max_chars: PositiveInt = 300    # every one-line fact (contact, event, CTA label, price)
    gd_fact_link_max_chars: PositiveInt = 500    # website and call-to-action link
    gd_fact_quote_max_chars: PositiveInt = 600   # a testimonial quote
    gd_copy_max_parts: PositiveInt = 40          # the user's own copy: parts …
    gd_copy_part_max_chars: PositiveInt = 4000   # … characters per part …
    gd_copy_max_chars: PositiveInt = 12000       # … and in all
    gd_slot_max_chars: PositiveInt = 2000        # one edited text slot
    gd_answer_max_chars: PositiveInt = 2000      # one answer to the planner's questions
    gd_answers_max: PositiveInt = 20             # answers in one reply
    gd_brief_max_chars: PositiveInt = 8000       # the brief (sent in full in every planner prompt)
    # The brochure / flyer document spec (questions, limits, answer keys) as a
    # JSON override deep-merged over the spec file; "" = the file as shipped.
    # The one creative setting that IS overridable at runtime (Firestore
    # app_config/global, via runtime_config.OVERRIDE_FIELDS).
    gd_document_spec: str = ""
    # Sent as HTTP-Referer/X-Title to OpenRouter for attribution (optional).
    app_public_url: str = "http://localhost:3000"
    app_title: str = "AgentOS"

    # GEO agent (a10) — direct engine keys for AI-answer polling. These bypass
    # OpenRouter on purpose: citation metadata (Perplexity search_results,
    # Gemini groundingMetadata, OpenAI url_citation) only comes from the
    # providers' own APIs. All three are optional; each engine simply reports
    # itself unavailable until its key exists (env or Settings → Secrets).
    perplexity_api_key: str = ""
    gemini_api_key: str = ""
    openai_api_key: str = ""

    # GEO agent (a10) — DataForSEO, the agent's only search provider: it serves
    # both Google AI Overview and Google AI Mode (SerpAPI, removed 2026-09-04,
    # had no AI Mode endpoint). One Basic-auth credential in two halves; the
    # base64 of "login:password" is assembled at call time in geo_engines and
    # never stored. Either half missing leaves both Google engines honestly off.
    dataforseo_login: str = ""
    dataforseo_password: str = ""

    # Google Cloud
    gcp_project_id: str = ""
    google_application_credentials: str = ""
    gcs_bucket_name: str = ""
    # Firestore database id. Use "(default)" for the default database, or set
    # the name of a custom database (e.g. "lsbrandkit").
    firestore_database: str = "(default)"

    # Canva Connect
    canva_client_id: str = ""
    canva_client_secret: str = ""
    canva_redirect_uri: str = "http://localhost:8080/api/canva/callback"

    # Ingestion source (the ONLY brand-asset directory the app reads).
    brand_kits_dir: str = ""

    # Brand Reference Library — the Google Drive folder (shared with the service
    # account) the team drops on-brand reference creatives into. Synced into the
    # library via POST /api/ref-library/sync-drive. Defaults to the Legal Soft
    # "Context Files" folder; override with GD_DRIVE_FOLDER_ID.
    gd_drive_folder_id: str = "1-Uc5z2Rx5TlA3lRFBxDHDIpslVl3r_pG"
    # Brand all Drive-synced references are filed under (one-brand folder today).
    gd_drive_brand_name: str = "Legal Soft"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def admin_email_set(self) -> set[str]:
        return {e.strip().lower() for e in self.admin_emails.split(",") if e.strip()}

    @property
    def creator_email_set(self) -> set[str]:
        env = {e.strip().lower() for e in self.creator_emails.split(",") if e.strip()}
        return set(CREATOR_EMAILS_DEFAULT) | env

    @property
    def geo_editor_email_set(self) -> set[str]:
        """Addresses granted the GEO editor role by config.

        Parsed exactly like ``admin_email_set``. The Creator implication is NOT
        folded in here — it belongs in ``security.is_geo_editor``, beside the
        same implication for ``is_admin``, so there is one place that decides
        who holds the role and one place to read when asking why.
        """
        return {e.strip().lower() for e in self.geo_editor_emails.split(",") if e.strip()}

    def _geo_only_entries(self) -> set[str]:
        return {e.strip().lower() for e in self.geo_only_emails.split(",") if e.strip()}

    @property
    def geo_only_email_set(self) -> set[str]:
        """Exact addresses scoped to the GEO workspace by config.

        Parsed like ``geo_editor_email_set`` with one deliberate difference:
        ``@domain`` entries are DROPPED, never honoured. The scope takes reach
        away, and the only domains anyone would write here are the ones the
        sign-in door admits wholesale — so a domain entry would scope a whole
        company to one panel in a single typo. They surface through
        ``geo_only_ignored_entries`` and a startup warning instead.

        The Creator/admin exemption is NOT folded in here — that belongs in
        ``security.is_geo_only``, beside the same kind of implication for the
        other roles, so one place decides and one place explains.
        """
        return {e for e in self._geo_only_entries() if not e.startswith("@")}

    @property
    def geo_only_ignored_entries(self) -> set[str]:
        """The ``@domain`` entries in GEO_ONLY_EMAILS that are not honoured."""
        return {e for e in self._geo_only_entries() if e.startswith("@")}

    @property
    def allowed_email_domain_set(self) -> set[str]:
        """Domains permitted to sign in. Empty set = nobody (fail closed)."""
        return {
            d.strip().lower().lstrip("@")
            for d in self.allowed_email_domains.split(",")
            if d.strip()
        }

    @property
    def allowed_email_set(self) -> set[str]:
        """Individual addresses permitted to sign in regardless of domain."""
        return {e.strip().lower() for e in self.allowed_emails.split(",") if e.strip()}

    def require(self, field: str) -> str:
        """Return a config value, raising a descriptive error if it is empty."""
        value = getattr(self, field, "")
        if not value:
            raise RuntimeError(
                f'Missing required configuration "{field}". Set it in your .env '
                f"(see credentials.md for how to obtain it)."
            )
        return str(value)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

# Loud, once, at import: a domain in GEO_ONLY_EMAILS is a configuration
# mistake that would otherwise be silently inert — say so where the deploy
# logs are read, not only in a test.
if settings.geo_only_ignored_entries:
    logging.getLogger(__name__).warning(
        "GEO_ONLY_EMAILS: %s ignored — the GEO-only scope is per exact address, "
        "never per domain",
        ", ".join(sorted(settings.geo_only_ignored_entries)),
    )

# Google's client libraries read GOOGLE_APPLICATION_CREDENTIALS from the OS
# environment (not from .env), so export the configured path for local dev. On
# Cloud Run the attached service account is used instead, so this is left unset.
if settings.google_application_credentials and not os.environ.get(
    "GOOGLE_APPLICATION_CREDENTIALS"
):
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = os.path.abspath(
        settings.google_application_credentials
    )
