"""Cron Manager — the scheduled jobs, read-only — and the provider spend guard.

``GET /cron/jobs``: the curated registry (``app/services/cron_registry.py``) merged
with live Cloud Scheduler state, so a Creator can see in one table what fires,
when, why, and whether the last attempt worked — and, more importantly, see a
registered job that no longer exists in the scheduler (``origin:
"registry_only"`` while ``scheduler_ok`` is true — the dead cron that cost the
SEO sweep eleven silent days) or a live job nobody wrote down
(``origin: "live_only"``).

When Cloud Scheduler itself cannot be read, the answer is still 200 — but
``scheduler_ok: false``, a plain-sentence ``scheduler_error``, and every job
rendered as an expectation-only row for the frontend to mark "Unconfirmed".
That is the honest-partial design: the curated expectations are real knowledge
worth showing, and the envelope says exactly which claim is not being made. A
5xx is reserved for genuine server faults.

Creator-only: this is a panel about the deployment itself, the same audience
as Settings → Secrets. Read-only on purpose in v1 — pausing/resuming a
production job is a deliberate act that belongs in the console until there is
a design for doing it safely from here.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.security import require_creator
from app.services import cron_registry, provider_balance
from app.services.run_tracking import silent

logger = logging.getLogger("agentos.cron")

router = APIRouter()

#: Ceiling on the reason echoed to the panel — one plain sentence, not a dump.
_ERROR_DETAIL_MAX_CHARS = 160


def _outage_sentence(exc: Exception) -> str:
    """One plain sentence for the panel; the full story goes to the log.

    The exception text is flattened to a single line and truncated — a
    requests error can carry a URL and a nested cause chain, and the panel
    needs "what happened", not a trace.
    """
    reason = " ".join(str(exc).split())[:_ERROR_DETAIL_MAX_CHARS] or "unknown error"
    return (
        f"Cloud Scheduler could not be read ({reason}); showing each "
        "registered job's expected schedule instead."
    )


@router.get("/cron/jobs")
def list_cron_jobs(_creator: dict = Depends(require_creator)) -> dict:
    """Every scheduled job: registered, live, or worryingly only one of the two.

    The scheduler fetch is cached in-process for 60 seconds (see
    ``cron_registry.live_jobs_cached``), so page loads share one API call.
    """
    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        jobs = cron_registry.merged_jobs()
    except cron_registry.SchedulerUnavailable as exc:
        logger.error("cron manager could not read Cloud Scheduler: %s", exc)
        return {
            "generated_at": generated_at,
            "scheduler_ok": False,
            "scheduler_error": _outage_sentence(exc),
            "jobs": cron_registry.registry_only_jobs(),
        }
    return {
        "generated_at": generated_at,
        "scheduler_ok": True,
        "scheduler_error": None,
        "jobs": jobs,
    }

#: The env var holding this cron's own shared secret. Its own key, like every
#: other cron here, so a leaked GEO or inbox key cannot drive it and rotating
#: one never breaks the other.
PROVIDER_BALANCE_CRON_KEY_ENV = "PROVIDER_BALANCE_CRON_KEY"


@router.post("/cron/provider-balance")
@silent(
    "a platform health probe, not agent work: its record is the structured "
    "provider_balance log line the alert policy reads, and a trail row per "
    "probe would count as a usage session on the Home dashboard"
)
def provider_balance_check(request: Request, response: Response) -> dict:
    """Daily spend guard: OpenRouter balance and runway, Gemini and Serper reach.

    Writes ONE ``provider_balance provider=… level=…`` log line per provider
    (see ``app.services.provider_balance``) — the alert is a log-based metric
    on those lines, not this status code. The status says whether the guard
    could SEE: 200 when every reading succeeded (whatever the level), 502 when
    the OpenRouter balance could not be read (``level=unknown``) — a guard
    that is blind must not look healthy to the scheduler either.
    """
    expected = os.environ.get(PROVIDER_BALANCE_CRON_KEY_ENV, "")
    if not expected:
        raise HTTPException(status_code=503, detail=f"{PROVIDER_BALANCE_CRON_KEY_ENV} not configured")
    if not hmac.compare_digest(request.headers.get("x-cron-key", ""), expected):
        raise HTTPException(status_code=403, detail="Bad cron key")
    report = provider_balance.check()
    if report["providers"]["openrouter"]["level"] == provider_balance.LEVEL_UNKNOWN:
        response.status_code = 502
    return report
