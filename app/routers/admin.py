import logging
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from app.config import settings
from app.security import get_current_user, require_admin, require_creator
from app.services import (
    agent_config,
    firestore_repo,
    model_catalog,
    org_chart,
    runtime_config,
    storage,
)
from app.services.openrouter import log_provider_error
from graphics_designer_agent import registry

router = APIRouter()
logger = logging.getLogger("agentos.admin")

# Sensitive runtime fields an admin may manage from the UI (mirrors
# runtime_config.OVERRIDE_FIELDS). The API key is handled specially (masked).
_MODEL_FIELDS = (
    "openrouter_model",
    "openrouter_fast_model",
    "openrouter_image_model",
    "openrouter_vision_model",
)

# Secret API keys manageable from the UI. Value = the prefix a valid key must
# start with ("" = provider has no stable prefix, accept any non-empty value).
_SECRET_FIELDS: dict[str, str] = {
    "openrouter_api_key": "sk-",
    "perplexity_api_key": "pplx-",
    "openai_api_key": "sk-",
    "gemini_api_key": "",
}

def _mask(secret: str) -> str:
    """Show only enough of a secret to recognise it — never the full value."""
    if not secret:
        return ""
    if len(secret) <= 10:
        return "••••"
    return f"{secret[:6]}…{secret[-4:]}"


def _settings_payload() -> dict:
    """Current effective settings with secrets masked (never returned raw)."""
    overrides = firestore_repo.get_app_config(use_cache=False)
    key = runtime_config.get("openrouter_api_key")
    key_source = (
        "override" if overrides.get("openrouter_api_key")
        else "env" if settings.openrouter_api_key else "unset"
    )
    return {
        "openrouter": {
            "api_key_set": bool(key),
            "api_key_hint": _mask(key),
            "api_key_source": key_source,
            "model": runtime_config.get("openrouter_model"),
            "fast_model": runtime_config.get("openrouter_fast_model"),
            "image_model": runtime_config.get("openrouter_image_model"),
            "vision_model": runtime_config.get("openrouter_vision_model"),
        },
        # Per-field provenance so the UI can show "from env" vs "set here".
        "sources": {
            f: ("override" if overrides.get(f) else "env") for f in _MODEL_FIELDS
        },
        # GEO engine keys (and any future secrets) — masked, with provenance.
        "keys": {
            f: {
                "set": bool(runtime_config.get(f)),
                "hint": _mask(runtime_config.get(f)),
                "source": (
                    "override" if overrides.get(f)
                    else "env" if getattr(settings, f, "") else "unset"
                ),
            }
            for f in _SECRET_FIELDS
        },
        # Curated model choices so the UI offers dropdowns instead of free text.
        "catalog": agent_config.MODEL_CATALOG,
    }


class AdminSettingsBody(BaseModel):
    # None = leave untouched; "" = clear the override (fall back to env).
    openrouter_api_key: str | None = None
    openrouter_model: str | None = None
    openrouter_fast_model: str | None = None
    openrouter_image_model: str | None = None
    openrouter_vision_model: str | None = None
    perplexity_api_key: str | None = None
    gemini_api_key: str | None = None
    openai_api_key: str | None = None


@router.get("/admin/settings")
def get_admin_settings(_creator: dict = Depends(require_creator)) -> dict:
    """Creator only: current secrets/integration settings (API key masked)."""
    return _settings_payload()


@router.post("/admin/settings")
def update_admin_settings(
    body: AdminSettingsBody, _creator: dict = Depends(require_creator)
) -> dict:
    """Super Admin: save the OpenRouter key and model ids to Firestore.

    Only provided fields are written. An empty string clears that override so the
    value reverts to the environment default. The raw key is never logged.
    """
    patch: dict[str, str] = {}
    for field in (*_SECRET_FIELDS, *_MODEL_FIELDS):
        value = getattr(body, field)
        if value is None:
            continue
        patch[field] = value.strip()

    for field, prefix in _SECRET_FIELDS.items():
        value = patch.get(field)
        if value and prefix and not value.startswith(prefix):
            label = field.replace("_", " ")
            raise HTTPException(400, f"A {label} should start with '{prefix}'.")

    if patch:
        firestore_repo.set_app_config(patch)
        logger.info(
            "Creator %s updated settings: %s",
            _creator.get("email"),
            sorted(patch.keys()),  # keys only — never the secret values
        )
    return _settings_payload()


@router.post("/admin/settings/test")
def test_openrouter_key(_creator: dict = Depends(require_creator)) -> dict:
    """Super Admin: verify the effective OpenRouter key against OpenRouter's
    free ``/key`` endpoint (no token cost), so you can confirm it works."""
    key = runtime_config.get("openrouter_api_key")
    if not key:
        raise HTTPException(400, "No OpenRouter key is set.")
    try:
        resp = httpx.get(
            f"{settings.openrouter_base_url}/key",
            headers={"Authorization": f"Bearer {key}"},
            timeout=20,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not reach OpenRouter: {exc}") from exc
    log_provider_error(resp.status_code, agent="admin", surface="key_test")
    if resp.status_code == 200:
        data = resp.json().get("data", {})
        return {
            "ok": True,
            "label": data.get("label"),
            "usage": data.get("usage"),
            "limit": data.get("limit"),
            "is_free_tier": data.get("is_free_tier"),
        }
    raise HTTPException(400, f"OpenRouter rejected the key (HTTP {resp.status_code}).")


# --------------------------------------------------------------------------- #
# Agent configuration (creator-only): per-agent model overrides.
# --------------------------------------------------------------------------- #

def _agents_payload() -> dict:
    """Every live agent with the model fields it actually consumes: its saved
    overrides and the resolved (effective) model per field, plus the curated
    catalog the UI offers as dropdowns."""
    overrides = firestore_repo.get_app_config(use_cache=False)
    agents_cfg = overrides.get("agents") or {}

    agents = []
    for agent in agent_config.AGENTS:
        agent_id = str(agent["id"])
        fields = agent_config.AGENT_FIELDS[agent_id]
        saved = agents_cfg.get(agent_id) or {}
        agents.append(
            {
                **agent,
                # The value explicitly chosen for this agent ("" / missing = inherit global).
                "overrides": {f: saved.get(f, "") for f in fields},
                # What this agent will actually use right now (agent → global → env).
                "effective": {
                    f: runtime_config.get_for_agent(agent_id, f) for f in fields
                },
            }
        )

    return {
        "agents": agents,
        "fields": list(runtime_config.AGENT_OVERRIDE_FIELDS),
        # Live premium OpenRouter catalog, tier-classified; curated fallback offline.
        "catalog": model_catalog.get_catalog(),
        "tier_labels": model_catalog.TIER_LABELS,
        # The platform-wide fallback shown as the "inherit" option per field.
        "global_defaults": {
            f: runtime_config.get(f) for f in runtime_config.AGENT_OVERRIDE_FIELDS
        },
    }


class AgentConfigBody(BaseModel):
    # None = leave untouched; "" = clear the override (fall back to global).
    # Must cover every AGENT_OVERRIDE_FIELDS entry — the save loop reads each.
    openrouter_model: str | None = None
    openrouter_fast_model: str | None = None
    openrouter_image_model: str | None = None
    openrouter_vision_model: str | None = None
    gd_planner_model: str | None = None
    gd_polish_image_model: str | None = None
    gd_gradient_image_model: str | None = None


@router.get("/admin/agents")
def get_agent_config(_creator: dict = Depends(require_creator)) -> dict:
    """Creator only: per-agent model configuration + the model catalog."""
    return _agents_payload()


@router.post("/admin/agents/{agent_id}")
def update_agent_config(
    agent_id: str,
    body: AgentConfigBody,
    _creator: dict = Depends(require_creator),
) -> dict:
    """Creator only: save per-agent model overrides for ``agent_id``.

    Only provided fields are written; an empty string clears that override so the
    agent reverts to the global default. A chosen model must exist in the curated
    catalog for that field — this prevents typos that silently break generation.
    """
    if agent_id not in agent_config.AGENT_IDS:
        raise HTTPException(404, f"Unknown agent '{agent_id}'.")
    agent_fields = agent_config.AGENT_FIELDS[agent_id]

    patch: dict[str, str] = {}
    for field in runtime_config.AGENT_OVERRIDE_FIELDS:
        value = getattr(body, field)
        if value is None:
            continue
        value = value.strip()
        if value:
            # A model may only be set on a field this agent actually consumes —
            # anything else would be a dead switch. Clearing ("") is always
            # allowed so stale overrides can be removed.
            if field not in agent_fields:
                raise HTTPException(
                    400, f"Agent '{agent_id}' does not use {field}."
                )
            if value not in model_catalog.allowed_ids(field):
                raise HTTPException(400, f"'{value}' is not an allowed {field}.")
        patch[field] = value

    if patch:
        firestore_repo.set_agent_config(agent_id, patch)
        logger.info(
            "Creator %s updated agent %s config: %s",
            _creator.get("email"),
            agent_id,
            sorted(patch.keys()),
        )
    return _agents_payload()


# --------------------------------------------------------------------------- #
# News banner: a single announcement the creator writes; every signed-in user
# sees it scroll across the top bar. Stored on the global app-config doc.
# --------------------------------------------------------------------------- #

class NewsBody(BaseModel):
    text: str = ""


def _news_payload() -> dict:
    cfg = firestore_repo.get_app_config(use_cache=False)
    news = cfg.get("news_banner") or {}
    if isinstance(news, str):  # tolerate a legacy plain-string value
        news = {"text": news}
    return {"text": news.get("text", ""), "updated_at": news.get("updated_at", "")}


@router.get("/news")
def get_news(_user: dict = Depends(get_current_user)) -> dict:
    """Any signed-in user: the current announcement banner (set by the creator)."""
    return _news_payload()


@router.post("/news")
def update_news(body: NewsBody, _creator: dict = Depends(require_creator)) -> dict:
    """Creator only: set (or clear, with empty text) the announcement banner."""
    text = body.text.strip()
    firestore_repo.set_app_config(
        {"news_banner": {"text": text, "updated_at": firestore_repo._now()}}
    )
    logger.info("Creator %s updated news banner (%d chars)", _creator.get("email"), len(text))
    return _news_payload()


# --------------------------------------------------------------------------- #
# Usage dashboard (Home): per-agent activity + a daily creatives/sessions graph.
# Per-user by default; the creator may request scope=all (everyone aggregated).
# --------------------------------------------------------------------------- #

def _display_name_from_email(email: str) -> str:
    """Fallback display name for the leaderboard when no profile name exists:
    turn ``vishal.tiwari@…`` into ``Vishal Tiwari``."""
    local = (email or "").split("@")[0]
    parts = [p for p in local.replace(".", " ").replace("_", " ").split() if p]
    return " ".join(p.capitalize() for p in parts) or (email or "Unknown")


def _usage_payload(user_id: str | None, days: int) -> dict:
    days = max(1, min(days, 365))
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    events = firestore_repo.list_usage_events(user_id, start.isoformat())
    if events is None:
        # The read failed (Firestore unreachable, or the composite index this
        # query needs does not exist). Rendering that as an all-zero dashboard
        # tells the user they did nothing this week, which is a lie — say so.
        raise HTTPException(
            502, "Could not read your activity from the database. "
                 "The figures below would be wrong, so nothing is shown.")

    agent_sessions: Counter[str] = Counter()   # per-agent tile count
    agent_creatives: Counter[str] = Counter()  # assets produced per agent
    day_sessions: Counter[str] = Counter()
    day_creatives: Counter[str] = Counter()
    user_sessions: Counter[str] = Counter()    # per-user leaderboard: runs
    user_creatives: Counter[str] = Counter()   # per-user leaderboard: assets
    user_agents: defaultdict[str, set] = defaultdict(set)  # distinct agents/user
    user_email: dict[str, str] = {}
    for ev in events:
        agent_id = ev.get("agent_id") or ev.get("category") or "unknown"
        day = ev.get("day") or str(ev.get("created_at", ""))[:10]
        count = int(ev.get("count", 1) or 1)
        uid = str(ev.get("user_id") or "unknown")
        user_email.setdefault(uid, ev.get("email") or "")
        user_agents[uid].add(agent_id)
        if ev.get("action") == "session":
            agent_sessions[agent_id] += 1
            day_sessions[day] += 1
            user_sessions[uid] += 1
        else:  # "generate" (or legacy events without an action)
            agent_creatives[agent_id] += count
            day_creatives[day] += count
            user_creatives[uid] += count

    per_agent = [
        {
            "agent_id": str(agent["id"]),
            "name": agent["name"],
            "role": agent.get("role", ""),
            "category": agent.get("category", "design"),
            "live": bool(agent.get("live")),
            "sessions": int(agent_sessions.get(str(agent["id"]), 0)),
            "creatives": int(agent_creatives.get(str(agent["id"]), 0)),
        }
        for agent in agent_config.AGENTS
    ]

    # Per-user leaderboard. Real profile names/pictures are only worth the extra
    # Firestore read on the creator's all-users view; the per-user view is a
    # single row, so fall back to an email-derived name there.
    directory: dict[str, dict] = {}
    if user_id is None:
        directory = {str(u["id"]): u for u in firestore_repo.list_users()}

    per_user = []
    for uid in user_agents:
        profile = directory.get(uid, {})
        email = profile.get("email") or user_email.get(uid, "")
        per_user.append(
            {
                "user_id": uid,
                "email": email,
                "name": profile.get("name") or _display_name_from_email(email),
                "picture": profile.get("picture", ""),
                "sessions": int(user_sessions.get(uid, 0)),
                "creatives": int(user_creatives.get(uid, 0)),
                "agents_used": len(user_agents.get(uid, set())),
            }
        )
    per_user.sort(
        key=lambda u: (u["sessions"], u["creatives"], u["agents_used"]), reverse=True
    )

    # Continuous day-by-day series so idle days render as zero on the chart.
    daily = []
    for i in range(days):
        d = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        daily.append(
            {
                "day": d,
                "creatives": int(day_creatives.get(d, 0)),
                "sessions": int(day_sessions.get(d, 0)),
            }
        )

    return {
        "days": days,
        "scope": "all" if user_id is None else "me",
        "per_agent": per_agent,
        "per_user": per_user,
        "daily": daily,
        "totals": {
            "sessions": int(sum(agent_sessions.values())),
            "creatives": int(sum(agent_creatives.values())),
            "active_days": sum(1 for d in daily if d["creatives"] or d["sessions"]),
        },
    }


@router.get("/usage")
def get_usage(
    days: int = 30, scope: str = "me", user: dict = Depends(get_current_user)
) -> dict:
    """Home dashboard data. Default = the caller's own activity; ``scope=all``
    (creator only) aggregates every user's activity together."""
    if scope == "all":
        if not user.get("is_creator"):
            raise HTTPException(403, "The all-users view is available to the creator only.")
        return _usage_payload(None, days)
    return _usage_payload(str(user["id"]), days)


# --------------------------------------------------------------------------- #
# Team usage (Home): a chart manager's reportees today / this week / this month,
# and — for admins — how much of each month's agent work was done by people.
# --------------------------------------------------------------------------- #

#: Worker threads for the per-user Firestore reads. Each read is one short
#: query; the pool exists so an admin's N users × M months of counts, or a
#: manager's six reportees, do not serialise into a multi-second page load.
_TEAM_READ_WORKERS = 8

_COULD_NOT_READ = (
    "Could not read {what} from the database. "
    "The figures would be wrong, so nothing is shown rather than a wrong figure."
)


def _viewer_tz(user: dict) -> ZoneInfo:
    """The caller's zone from the token, UTC when it is missing or unknown."""
    try:
        return ZoneInfo(str(user.get("timezone") or "UTC"))
    except Exception:  # noqa: BLE001 — an unknown zone name is not worth a 500
        return ZoneInfo("UTC")


def _utc_year_month(local_midnight: datetime) -> str:
    return local_midnight.astimezone(timezone.utc).strftime("%Y-%m")


def _month_back(year_month: str, n: int) -> str:
    y, m = int(year_month[:4]), int(year_month[5:7])
    idx = y * 12 + (m - 1) - n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def _is_human(user_id: str, email: str) -> bool:
    """A row or account that is a person, not the scheduler. Mirrors
    ``run_tracking.CRON_USER`` (``id="cron"``, ``email="cron@scheduler"``)."""
    return user_id not in ("", "cron") and not email.lower().endswith("@scheduler")


def _aggregate_reportee(
    rows: list[dict], *, tz: ZoneInfo, today: date, week_from: date, month: str
) -> dict:
    """Bucket one reportee's projected rows into today / week / month, by the
    viewer's clock. ``created_at`` (UTC ISO) is converted; a row without a
    parseable one falls back to the UTC ``day`` it was stamped with."""
    counts = {"today": 0, "week": 0, "month": 0}
    by_agent: Counter[str] = Counter()
    last_run_at: str | None = None
    for row in rows:
        created = str(row.get("created_at") or "")
        local_day: date | None
        try:
            local_day = datetime.fromisoformat(created).astimezone(tz).date()
        except ValueError:
            try:
                local_day = date.fromisoformat(str(row.get("day") or ""))
            except ValueError:
                local_day = None
        if local_day is None:
            continue
        if local_day.strftime("%Y-%m") == month:
            counts["month"] += 1
            by_agent[str(row.get("agent_id") or "unknown")] += 1
        if week_from <= local_day <= today:
            counts["week"] += 1
        if local_day == today:
            counts["today"] += 1
        if created and (last_run_at is None or created > last_run_at):
            last_run_at = created
    return {**counts, "by_agent": dict(by_agent), "last_run_at": last_run_at}


def _team_payload(manager: org_chart.Manager, users: list[dict], viewer: dict) -> dict:
    tz = _viewer_tz(viewer)
    now_local = datetime.now(timezone.utc).astimezone(tz)
    today = now_local.date()
    week_from = today - timedelta(days=6)
    month = today.strftime("%Y-%m")
    # The rows' ``year_month`` is stamped in UTC at write time, so the months
    # to read are the UTC months the viewer's window touches: the start of
    # their calendar month, the start of their 7-day window, and now.
    month_start = datetime(today.year, today.month, 1, tzinfo=tz)
    week_start = datetime(week_from.year, week_from.month, week_from.day, tzinfo=tz)
    year_months = list(dict.fromkeys(
        [_utc_year_month(month_start), _utc_year_month(week_start),
         now_local.astimezone(timezone.utc).strftime("%Y-%m")]
    ))

    reportees = org_chart.resolve_reportees(users, manager)

    def read(entry: dict) -> list[dict] | None:
        if not entry["user_id"]:
            return []
        return firestore_repo.list_runs_for_user_months(entry["user_id"], year_months)

    with ThreadPoolExecutor(max_workers=_TEAM_READ_WORKERS) as pool:
        results = list(pool.map(read, reportees))

    out = []
    totals = {"today": 0, "week": 0, "month": 0}
    for entry, rows in zip(reportees, results):
        profile = entry.pop("user") or {}
        row = {**entry, "last_login": profile.get("last_login") or None}
        if rows is None:
            # The read failed. No numbers at all — a zero here would read as
            # "did nothing", which is the one thing we do not know.
            out.append({**row, "read_ok": False, "today": None, "week": None,
                        "month": None, "by_agent": {}, "last_run_at": None})
            continue
        agg = _aggregate_reportee(rows, tz=tz, today=today, week_from=week_from, month=month)
        for k in totals:
            totals[k] += agg[k]
        out.append({**row, **agg, "read_ok": True})

    return {
        "manager": {"name": manager.person.name, "title": manager.person.title},
        "today": today.isoformat(),
        "week_from": week_from.isoformat(),
        "month": month,
        "reportees": out,
        "totals": totals,
    }


#: How many calendar days the admin's daily trend carries.
_DAILY_DAYS = 60


def _humans_payload(users: list[dict], viewer: dict, months: int) -> dict:
    """Per month, agent work done by signed-in people — the scheduler's rows
    (``run_tracking.CRON_USER``) are never counted. Months are the ``runs``
    rows' own calendar month (stamped in UTC at write time), newest first."""
    tz = _viewer_tz(viewer)
    current = datetime.now(timezone.utc).astimezone(tz).strftime("%Y-%m")
    year_months = [_month_back(current, i) for i in range(months)]
    humans = [
        u for u in users
        if _is_human(str(u.get("id") or ""), str(u.get("email") or ""))
    ]
    ids = [str(u["id"]) for u in humans]

    # One projected read per person (every row they filed, a few bytes each),
    # rolled up by month and by day — see ``firestore_repo.run_rollup_for_user``.
    with ThreadPoolExecutor(max_workers=_TEAM_READ_WORKERS) as pool:
        rollups = list(pool.map(lambda uid: firestore_repo.run_rollup_for_user(uid, tz), ids))
    if any(r is None for r in rollups):
        raise HTTPException(502, _COULD_NOT_READ.format(what="the team's monthly activity"))

    # month -> user -> {agent -> runs}; a user with no rows in a month is absent.
    per_month: dict[str, dict[str, dict[str, int]]] = {ym: {} for ym in year_months}
    runs_by_day: Counter[str] = Counter()
    people_by_day: defaultdict[str, set[str]] = defaultdict(set)
    for uid, rollup in zip(ids, rollups):
        by_month = (rollup or {}).get("by_month") or {}
        for ym in year_months:
            agents = dict(by_month.get(ym, {}))
            if sum(agents.values()):
                per_month[ym][uid] = agents
        for day, n in ((rollup or {}).get("by_day") or {}).items():
            if n:
                runs_by_day[day] += int(n)
                people_by_day[day].add(uid)

    # Every one of the last _DAILY_DAYS calendar days in the viewer's zone,
    # oldest first, zeros included, today (a partial day) last.
    today = datetime.now(timezone.utc).astimezone(tz).date()
    daily = []
    for back in range(_DAILY_DAYS - 1, -1, -1):
        day = (today - timedelta(days=back)).isoformat()
        daily.append({"day": day, "runs": int(runs_by_day.get(day, 0)),
                      "people": len(people_by_day.get(day, ()))})
    by_id = {str(u["id"]): u for u in humans}
    out = []
    for ym in year_months:
        by_user = [
            {
                "user_id": uid,
                "email": by_id[uid].get("email", ""),
                "name": by_id[uid].get("name") or _display_name_from_email(by_id[uid].get("email", "")),
                "runs": sum(agents.values()),
                # Which specialists this person asked for, this month —
                # the owner's question, answered per person.
                "by_agent": dict(sorted(agents.items(), key=lambda kv: (-kv[1], kv[0]))),
            }
            for uid, agents in per_month[ym].items()
        ]
        by_user.sort(key=lambda r: (-r["runs"], r["email"]))
        out.append({
            "year_month": ym,
            "runs": sum(r["runs"] for r in by_user),
            "users": len(by_user),
            "by_user": by_user,
        })
    return {
        "months": out,
        "daily": daily,
        "excluded": "Scheduled runs (the cron user) are not counted.",
    }


@router.get("/usage/team")
def get_team_usage(months: int = 3, user: dict = Depends(get_current_user)) -> dict:
    """Home panel: a chart manager's reportees, and for admins the humans-only
    monthly totals. Anyone signed in may call it; a caller who is neither gets
    ``team: null, humans: null`` and the frontend shows nothing.

    The reportee read is a deliberate cross-user read: it is gated by the org
    chart in ``app.services.org_chart`` (the caller must resolve to exactly one
    chart manager), not by a tenancy filter. See the ROUTE_LEDGER entry.
    """
    months = max(1, min(int(months), 12))
    is_admin = bool(user.get("is_admin"))
    email = str(user.get("email") or "")
    try:
        profile = firestore_repo.get_user_by_email(email)
    except Exception:  # noqa: BLE001 — the read failed; say so, do not guess
        logger.warning("team usage: could not read the caller's profile", exc_info=True)
        raise HTTPException(502, _COULD_NOT_READ.format(what="your profile"))
    manager = org_chart.manager_for_user(
        profile or {"id": user.get("id"), "email": email, "name": ""}
    )

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "viewer": {
            "manager": manager is not None,
            "admin": is_admin,
            "matched_as": manager.person.name if manager else None,
        },
        "team": None,
        "humans": None,
    }
    if manager is None and not is_admin:
        return payload

    try:
        users = firestore_repo.list_users()
    except Exception:  # noqa: BLE001
        logger.warning("team usage: could not read the user directory", exc_info=True)
        raise HTTPException(502, _COULD_NOT_READ.format(what="the user directory"))

    if manager is not None:
        payload["team"] = _team_payload(manager, users, user)
    if is_admin:
        payload["humans"] = _humans_payload(users, user, months)
    return payload


# --------------------------------------------------------------------------- #
# Asks: the console's "Submit feedback", "Report a problem" and "Request a new
# agent" forms. Any signed-in user files one; it lands in the admins' inbox on
# the console (this backend sends no e-mail — the inbox is the delivery), and
# an admin marks it seen or done. Not an agent's work, so it carries no
# activity trail: the row in ``asks`` is the record.
# --------------------------------------------------------------------------- #

_ASK_FIELD_CAP = 4000
_ASK_PAGE_CAP = 200

#: Per kind: the text a form must carry, and the text it may carry. Anything
#: else in the body is dropped rather than stored.
_ASK_REQUIRED: dict[str, tuple[str, ...]] = {
    "feedback": ("note",),
    "issue": ("note",),
    "agent": ("name", "job"),
}
_ASK_OPTIONAL: dict[str, tuple[str, ...]] = {
    "feedback": (),
    "issue": ("where",),
    "agent": ("gets", "cadence"),
}
_ASK_MISSING: dict[str, str] = {
    "note": "Please write a note first.",
    "name": "Please give the agent a name.",
    "job": "Please say what the agent should do.",
}

_COULD_NOT_WRITE = (
    "Could not save {what} to the database. "
    "Nothing was filed, so please try again in a moment."
)


class AskBody(BaseModel):
    kind: str
    note: str | None = None
    where: str | None = None
    name: str | None = None
    job: str | None = None
    gets: str | None = None
    cadence: str | None = None
    page: str | None = None


class AskStatusBody(BaseModel):
    status: str


def _ask_text(value: str | None, cap: int = _ASK_FIELD_CAP) -> str:
    return (value or "").strip()[:cap]


def _ask_fields(body: AskBody) -> dict[str, str]:
    """The trimmed, capped text this ask carries — only the keys its kind
    knows, only the ones with something in them. 422 names the first missing
    required field in plain words."""
    if body.kind not in firestore_repo.ASK_KINDS:
        raise HTTPException(
            422, "kind must be one of " + ", ".join(firestore_repo.ASK_KINDS) + ".")
    fields: dict[str, str] = {}
    for key in _ASK_REQUIRED[body.kind]:
        text = _ask_text(getattr(body, key))
        if not text:
            raise HTTPException(422, _ASK_MISSING[key])
        fields[key] = text
    for key in _ASK_OPTIONAL[body.kind]:
        text = _ask_text(getattr(body, key))
        if text:
            fields[key] = text
    return fields


def _ask_sender(user: dict) -> dict[str, str]:
    """Who filed it: id and e-mail from the token, display name from their
    ``users`` document when one exists. The name is a courtesy for the inbox;
    a profile that cannot be read leaves it blank (and a warning in the log)
    rather than stopping the ask."""
    email = str(user.get("email") or "")
    name = ""
    try:
        profile = firestore_repo.get_user_by_email(email) if email else None
    except Exception:  # noqa: BLE001 — the ask still files; the inbox has the e-mail
        logger.warning("asks: could not read the sender's profile", exc_info=True)
        profile = None
    if profile:
        name = str(profile.get("name") or "")
    return {"user_id": str(user.get("id") or ""), "email": email, "name": name}


@router.post("/asks", status_code=201)
def create_ask(body: AskBody, user: dict = Depends(get_current_user)) -> dict:
    """Any signed-in user: file feedback, a problem report or an agent request.
    Answers 201 only once the row is in the database; a failed write is a 502,
    never a quiet "thanks"."""
    fields = _ask_fields(body)
    sender = _ask_sender(user)
    page = _ask_text(body.page, _ASK_PAGE_CAP)
    try:
        ask = firestore_repo.create_ask(
            kind=body.kind, fields=fields, sender=sender, page=page)
    except Exception:  # noqa: BLE001 — the reason goes to the log, the fact to the caller
        logger.warning("asks: could not file a %s ask from %s",
                       body.kind, sender["email"], exc_info=True)
        raise HTTPException(502, _COULD_NOT_WRITE.format(what="your " + body.kind))
    # Never the page itself: it is the caller's own text, and a log line is
    # what alert policies match — a "page" of "a12 chat ticket filed: ask=…"
    # once mailed the team a ticket that did not exist (security review F2,
    # 2026-12-09). The row holds it; Admin -> Asks shows it.
    logger.info("asks: %s filed %s ask %s (page_chars=%d)", sender["email"], body.kind,
                ask["id"], len(page))
    return {"id": ask["id"], "created_at": ask["created_at"]}


@router.get("/admin/asks")
def list_asks(
    status: str = "all", limit: int = 200, _admin: dict = Depends(require_admin)
) -> dict:
    """Super Admin: the inbox, newest first. ``new`` is always the count of
    unseen asks whatever the filter, so the badge is right on every view."""
    if status not in ("all", "new"):
        raise HTTPException(422, "status must be 'all' or 'new'.")
    limit = max(1, min(int(limit), 500))
    rows = firestore_repo.list_asks(None if status == "all" else "new", limit=limit)
    if rows is None:
        raise HTTPException(502, _COULD_NOT_READ.format(what="the inbox"))
    new = firestore_repo.count_asks("new")
    if new is None:
        raise HTTPException(502, _COULD_NOT_READ.format(what="the inbox"))
    return {"asks": rows, "total": len(rows), "new": new}


@router.post("/admin/asks/{ask_id}/status")
def set_ask_status(
    ask_id: str, body: AskStatusBody, _admin: dict = Depends(require_admin)
) -> dict:
    """Super Admin: mark one ask new / seen / done. Answers the updated ask."""
    if body.status not in firestore_repo.ASK_STATUSES:
        raise HTTPException(
            422, "status must be one of " + ", ".join(firestore_repo.ASK_STATUSES) + ".")
    try:
        ask = firestore_repo.set_ask_status(ask_id, body.status)
    except Exception:  # noqa: BLE001
        logger.warning("asks: could not update %s", ask_id, exc_info=True)
        raise HTTPException(502, _COULD_NOT_WRITE.format(what="the ask's status"))
    if ask is None:
        raise HTTPException(404, "No such ask.")
    logger.info("asks: %s marked %s as %s", _admin.get("email"), ask_id, body.status)
    return ask


@router.get("/admin/users")
def list_users(_admin: dict = Depends(require_admin)) -> dict:
    """Super Admin: directory of everyone registered on the chatbot."""
    users = firestore_repo.list_users()
    safe = [
        {
            "id": u["id"],
            "email": u.get("email", ""),
            "name": u.get("name", ""),
            "picture": u.get("picture", ""),
            "provider": u.get("provider", "google"),
            "created_at": u.get("created_at", ""),
            "last_login": u.get("last_login", ""),
        }
        for u in users
    ]
    return {"users": safe, "total": len(safe)}


# --------------------------------------------------------------------------- #
# Database viewer (Super Admin): read-only inspection of the Firestore
# collections, rendered as tables in the admin UI. Built so the team can *see*
# that data is genuinely flowing into the database — visual proof — without
# needing direct access to the GCP console.
# --------------------------------------------------------------------------- #

# Field names whose values must never be shown in full, wherever they appear
# (top-level or nested). Secrets are masked to a recognisable hint instead —
# same treatment /admin/settings gives them, so this route can't be used as a
# way around the Creator-only Secrets panel.
#
# Derived, not hand-listed: every runtime override field is sensitive EXCEPT the
# per-agent model ids (AGENT_OVERRIDE_FIELDS), which are just model names and
# are useful to see. A hand-written list is exactly how the GEO engine keys
# ended up readable here after runtime_config grew them, so adding a key to
# OVERRIDE_FIELDS now masks it automatically.
_SENSITIVE_FIELDS = {
    *(
        f
        for f in runtime_config.OVERRIDE_FIELDS
        if f not in runtime_config.AGENT_OVERRIDE_FIELDS
    ),
    # Secrets that reach Firestore without going through runtime_config.
    "api_key",
    "google_sub",
    "jwt_secret",
}

# Catch-all for secrets written by agent code straight into a document (e.g.
# app_config/global.seo_serper_api_key, .dataforseo_password, Canva OAuth tokens),
# which no central list knows about.
_SENSITIVE_SUFFIXES = (
    "_api_key",
    "_secret",
    "_token",
    "_password",
    "_credential",
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_FIELDS or lowered.endswith(_SENSITIVE_SUFFIXES)

# Long text/blobs are truncated per cell so a single huge field (e.g. a base64
# string) can't bloat the table; the truncation is signalled in the value.
_MAX_CELL_CHARS = 2000

# Columns surfaced first (when present) so the most useful fields lead the table;
# everything else follows alphabetically.
_PREFERRED_COLUMNS = (
    "id", "email", "name", "user", "action", "task", "agent_name", "status",
    "run_status", "run_summary", "stage",
    "brand", "brand_name", "title", "file_name", "file_type", "agent_id",
    "category", "request_count", "user_id", "session_id", "brand_id", "ip",
    "started_at", "last_seen_at", "created_at", "updated_at", "last_login",
    "day", "year_month", "artifact",
)


def _sanitize(value, *, key: str = ""):
    """Make a Firestore value JSON-safe, redact secrets, and cap blob sizes."""
    if value and isinstance(value, str) and _is_sensitive_key(key):
        return _mask(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _sanitize(v, key=k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        # ``key=key`` carries the field name INTO the list, exactly as the dict
        # branch above carries it into each value. Without it a secret stored as
        # a list — a rotated ``api_keys: [...]``, a ``tokens`` array — came back
        # to the admin table in full, because ``_is_sensitive_key("")`` is False
        # and the masking test never ran on the elements.
        return [_sanitize(v, key=key) for v in value]
    if isinstance(value, str) and len(value) > _MAX_CELL_CHARS:
        return f"{value[:_MAX_CELL_CHARS]}… (+{len(value) - _MAX_CELL_CHARS} chars)"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)  # bytes, GeoPoint, DocumentReference, etc.


def _ordered_columns(rows: list[dict]) -> list[str]:
    """Union of all field names across rows: preferred fields first, then the
    rest alphabetically — so the table layout is stable run to run."""
    keys: set[str] = set()
    for row in rows:
        keys.update(row.keys())
    preferred = [c for c in _PREFERRED_COLUMNS if c in keys]
    rest = sorted(k for k in keys if k not in _PREFERRED_COLUMNS)
    return preferred + rest


def _firestore_console_url(collection: str | None = None) -> str:
    """Deep link into the Firebase console for our database / one collection."""
    db = settings.firestore_database or "(default)"
    db_segment = "-default-" if db == "(default)" else db
    base = (
        f"https://console.firebase.google.com/project/{settings.gcp_project_id}"
        f"/firestore/databases/{db_segment}/data"
    )
    return f"{base}/~2F{collection}" if collection else base


@router.get("/admin/db/collections")
def list_db_collections(_admin: dict = Depends(require_admin)) -> dict:
    """Super Admin: the inspectable collections with their live document counts.

    ``count`` is ``null`` for any collection whose count couldn't be read; if
    *every* count is null we report ``connected: false`` so the UI can say
    "couldn't reach the database" instead of implying everything is empty.
    Every entry carries a ``console_url`` deep link into the Firebase console
    so the same collection can be inspected at the source.
    """
    collections = [
        {**c, "count": firestore_repo.count_collection(c["name"]),
         "console_url": _firestore_console_url(c["name"])}
        for c in firestore_repo.VIEWABLE_COLLECTIONS
    ]
    # Per-agent run tables (agent_runs__<id>): every catalogued agent gets its
    # table listed (0 rows until it logs), plus any table discovered in the
    # database whose agent has since left the catalog.
    known = {f"agent_runs__{aid}" for aid in agent_config.AGENT_LABELS}
    # ``None`` = the listing could not be read. Every count in this payload is
    # then ``None`` too and ``connected`` below reports false, so the panel
    # already says "couldn't reach the database" rather than "no tables".
    discovered = firestore_repo.list_agent_run_collections()
    if discovered is None:
        logger.warning("DB viewer: agent-run collection discovery failed; "
                       "listing only the catalogued agents")
        discovered = []
    for cname in sorted(known | set(discovered)):
        agent_id = cname[len("agent_runs__"):]
        collections.append({
            "name": cname,
            "label": f"Runs — {agent_config.AGENT_LABELS.get(agent_id, agent_id)}",
            "description": f"Who used agent '{agent_id}' and what task they ran (its own table).",
            "count": firestore_repo.count_collection(cname),
            "console_url": _firestore_console_url(cname),
        })
    connected = any(c["count"] is not None for c in collections)
    return {
        "collections": collections,
        "connected": connected,
        "database": settings.firestore_database,
        "project": settings.gcp_project_id,
        "console_url": _firestore_console_url(),
    }


@router.get("/admin/db/collections/{name}")
def get_db_collection(
    name: str, limit: int = 50, _admin: dict = Depends(require_admin)
) -> dict:
    """Super Admin: up to ``limit`` documents from one collection, sanitised and
    shaped into columns/rows the UI renders as a table (secrets masked)."""
    if not firestore_repo.is_viewable_collection(name):
        raise HTTPException(404, f"Collection '{name}' is not available to view.")
    limit = max(1, min(limit, 500))
    try:
        raw = firestore_repo.list_collection_documents(name, limit=limit)
    except Exception as exc:  # surface the real reason instead of a blank 500
        logger.warning("DB viewer could not read '%s': %s", name, exc)
        raise HTTPException(
            502, f"Could not read '{name}' from the database: {exc}"
        ) from exc
    rows = [{k: _sanitize(v, key=k) for k, v in doc.items()} for doc in raw]
    meta = next(
        (c for c in firestore_repo.VIEWABLE_COLLECTIONS if c["name"] == name), {}
    )
    return {
        "name": name,
        "label": meta.get("label", name),
        "description": meta.get("description", ""),
        "count": firestore_repo.count_collection(name),
        "returned": len(rows),
        "limit": limit,
        "columns": _ordered_columns(rows),
        "rows": rows,
    }


class PurgeTelemetryBody(BaseModel):
    # Must equal "DELETE" — a deliberate guard against an accidental click.
    confirm: str = ""


@router.post("/admin/db/purge-telemetry")
def purge_telemetry(
    body: PurgeTelemetryBody, _admin: dict = Depends(require_admin)
) -> dict:
    """Super Admin: delete the superseded telemetry collections (creative_events,
    sessions, requests, conversations), replaced by the runs tables. Operational
    data (users, app_config, brands, creatives, gd_runs) is never touched.

    Guarded by ``confirm == "DELETE"``. Note: ``creative_events`` backs the Home
    and admin analytics dashboards — they reset to empty and refill from new
    activity after a purge.
    """
    if body.confirm != "DELETE":
        raise HTTPException(400, "Type DELETE to confirm. Nothing was deleted.")
    deleted = firestore_repo.purge_telemetry()
    logger.warning("Admin %s purged telemetry collections: %s", _admin.get("email"), deleted)
    return {"deleted": deleted, "kept": "users, app_config, brands, creatives, gd_runs, reference_creatives"}


@router.get("/admin/analytics")
def analytics(_admin: dict = Depends(require_admin)) -> dict:
    """Super Admin: month-on-month creative-request volume + breakdowns."""
    events = firestore_repo.list_creative_events()

    by_month: Counter[str] = Counter()
    by_brand: Counter[str] = Counter()
    by_category: Counter[str] = Counter()
    month_brand: dict[str, Counter[str]] = defaultdict(Counter)

    for ev in events:
        month = ev.get("year_month", "unknown")
        brand = ev.get("brand") or "Unbranded"
        category = ev.get("category") or "other"
        by_month[month] += 1
        by_brand[brand] += 1
        by_category[category] += 1
        month_brand[month][brand] += 1

    months = sorted(by_month.keys())
    return {
        "total_requests": len(events),
        "monthly": [
            {
                "month": m,
                "count": by_month[m],
                "by_brand": dict(month_brand[m]),
            }
            for m in months
        ],
        "by_brand": dict(by_brand.most_common()),
        "by_category": dict(by_category.most_common()),
    }


# --------------------------------------------------------------------------- #
# Image Library (Super Admin): the gallery of every COMPLETED Graphics Designer
# run's final creative. Entries are written at Stage-4 approval (see
# ``_archive_final_image`` in the GD router); images live in GCS under
# ``generated/gallery/`` and are served here as fresh signed URLs, with a
# byte-proxy fallback for local-fs artifacts (dev) or when signing fails.
# --------------------------------------------------------------------------- #

def _gallery_view_url(item: dict) -> str:
    """Browser-facing URL for one gallery entry: a fresh signed GCS URL when
    possible, else this router's authenticated byte-proxy."""
    gs_uri = item.get("image_gs_uri")
    if gs_uri and storage.is_configured():
        try:
            return storage.signed_url_for_gs_uri(gs_uri)
        except Exception:  # noqa: BLE001 - fall back to the proxy
            logger.exception("Image library: failed to sign %s", gs_uri)
    return f"/api/admin/image-library/{item.get('run_id')}/image"


@router.get("/admin/image-library")
def image_library(limit: int = 200, _admin: dict = Depends(require_admin)) -> dict:
    """Super Admin: every completed GD run's final image, newest first."""
    limit = max(1, min(limit, 500))
    entries = firestore_repo.list_gallery_images(limit=limit)
    if entries is None:
        raise HTTPException(
            502, "Could not read the image library from the database.")
    items = []
    for item in entries:
        items.append({
            "run_id": item.get("run_id") or item.get("id"),
            "user_id": item.get("user_id", ""),
            "user_email": item.get("user_email", ""),
            "brand": item.get("brand"),
            "brand_id": item.get("brand_id"),
            "summary": item.get("summary", ""),
            "headline": item.get("headline", ""),
            "aspect_ratio": item.get("aspect_ratio"),
            "completed_at": item.get("completed_at", ""),
            "view_url": _gallery_view_url(item),
        })
    return {"items": items, "total": len(items)}


@router.get("/admin/image-library/{run_id}/image")
def image_library_image(run_id: str, _admin: dict = Depends(require_admin)):
    """Super Admin: the final image bytes for one gallery entry.

    Fallback path when a signed URL isn't available — reads the archived GCS
    copy, or the run's own artifact store (local fs in dev).
    """
    item = firestore_repo.get_gallery_image(run_id)
    if not item:
        raise HTTPException(404, "Gallery entry not found")
    gs_uri = item.get("image_gs_uri")
    try:
        if gs_uri:
            data = storage.download_bytes(gs_uri)
        else:
            from graphics_designer_agent.runs import read_artifact

            data = read_artifact(run_id, item.get("artifact") or "")
    except Exception as exc:  # noqa: BLE001 - surface a clean 404, log the cause
        logger.warning("Image library: could not read image for run %s: %s", run_id, exc)
        raise HTTPException(404, "Image not found") from exc
    return Response(content=data, media_type="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})


# --------------------------------------------------------------------------- #
# Graphics Designer: brand-pack refresh (Super Admin). Drops the GD registry's
# pack cache so a brand kit enriched in Firestore by the ingestion CLI (or any
# other registry change) is picked up by the running app without a redeploy.
# --------------------------------------------------------------------------- #

@router.post("/admin/brands/refresh-packs")
def refresh_brand_packs(_admin: dict = Depends(require_admin)) -> dict:
    """Super Admin: rebuild the GD brand-pack cache and return the live list."""
    registry.refresh()
    return {"packs": registry.list_packs()}
