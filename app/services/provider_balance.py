"""Provider spend guard: daily usage and reachability of the paid providers.

Why this exists
---------------
The OpenRouter balance ran out on 2026-11-24 and stayed out for six days. Every
agent that calls a model got HTTP 402 — about 2,100 failed calls a day — and
nothing alerted, because each caller degraded quietly on its own.

There is ONE OpenRouter key, with no credit limit and no management key (an
owner decision), so the account balance is not visible to this service. The
page-worthy "credit is gone" signal is therefore the 402 itself: every
OpenRouter caller writes a ``provider_error provider=openrouter status=402``
line (``app.services.openrouter.log_provider_error``). This daily probe is the
context around it — usage and spend rate, Gemini and Serper reachability — in
ONE structured log line per provider.

What is read
------------
* ``GET /api/v1/key`` with the platform's OpenRouter API key — resolved
  EXACTLY as the model-calling code resolves it (``runtime_config``: the
  ``app_config/global`` override first, then the environment), because prod
  has held two different OpenRouter keys at once and a guard that reads the
  other one reports a balance nobody is spending. The line names which layer
  supplied it (``key_source=app_config|env``), never the value. It gives the
  key's spend today, this week (UTC, from Monday) and this month, and
  ``limit_remaining`` — ``None`` on an uncapped key, which is how this key is
  run.

With no visible balance the reading is ``level=unknown balance_visible=false``
and the endpoint still answers 200: not seeing the balance is the configured
state, not an outage, and it must not page. Should the key ever carry a
limit, ``limit_remaining`` becomes the balance and the runway thresholds
apply: days left is ``remaining / daily spend``, the daily spend being the
higher of this week's and this month's average (each over at least one day).

Gemini and Serper get a cheap reachability check alongside: Gemini is GEO's
native fallback route (dead on 402 since 2026-11-03), Serper is the SEO
agent's search provider.

Laws kept
---------
No key value ever reaches a log line, a response or an error string: errors
are reduced to the HTTP status and a short reason class. Every HTTP call has
an explicit timeout. Nothing here spends model credit except the Gemini check,
which asks for ONE output token.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import httpx

from app.services import runtime_config
from app.services.openrouter import log_provider_error

logger = logging.getLogger("agentos.provider_balance")

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
SERPER_ACCOUNT_URL = "https://google.serper.dev/account"

REQUEST_TIMEOUT = 15.0

#: The runway thresholds the alert is built on. Seven days is a week of
#: notice to top up; two days is "today, or the agents stop".
WARN_DAYS = 7.0
CRITICAL_DAYS = 2.0
#: A balance this low is critical whatever the spend rate says. Once calls
#: start failing on 402 the measured spend drops toward zero and the runway
#: computed from it would read as long; the balance itself does not lie.
CRITICAL_BALANCE_USD = 1.0
#: Serper sells prepaid credits, one per query. Below this the SEO sweep has
#: a few days left at its current cadence.
SERPER_WARN_CREDITS = 500

LEVEL_OK, LEVEL_WARN, LEVEL_CRITICAL, LEVEL_UNKNOWN = "ok", "warn", "critical", "unknown"
#: A reading reported for the record that never drives the overall level.
LEVEL_INFO = "info"
#: ``unknown`` ranks below ``warn``: an invisible balance is the configured
#: state and must never outrank a real warning in the overall level.
_SEVERITY = {LEVEL_OK: 0, LEVEL_UNKNOWN: 1, LEVEL_WARN: 2, LEVEL_CRITICAL: 3}


def _get_json(url: str, headers: dict[str, str]) -> tuple[int, dict | None, str]:
    """``(status, json body or None, reason)``. Never raises; ``status`` 0 is a
    transport failure. ``reason`` is the exception class, never its text —
    an httpx error can echo the request, and the request carries a key."""
    try:
        resp = httpx.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 — a probe reports, it never raises
        return 0, None, type(exc).__name__
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = None
    return resp.status_code, body if isinstance(body, dict) else None, ""


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def daily_spend(key_data: dict, now: dt.datetime) -> float | None:
    """Average USD spent per day: the higher of this week's and this month's
    average, each over at least one elapsed day. ``None`` when OpenRouter gave
    neither figure."""
    day_fraction = (now.hour * 3600 + now.minute * 60 + now.second) / 86400
    rates = []
    weekly = _num(key_data.get("usage_weekly"))
    if weekly is not None:
        rates.append(weekly / max(now.weekday() + day_fraction, 1.0))
    monthly = _num(key_data.get("usage_monthly"))
    if monthly is not None:
        rates.append(monthly / max(now.day - 1 + day_fraction, 1.0))
    return max(rates) if rates else None


def level_for(remaining: float | None, days_left: float | None) -> str:
    if remaining is None:
        return LEVEL_UNKNOWN
    if remaining <= CRITICAL_BALANCE_USD or (days_left is not None and days_left <= CRITICAL_DAYS):
        return LEVEL_CRITICAL
    if days_left is not None and days_left <= WARN_DAYS:
        return LEVEL_WARN
    return LEVEL_OK


#: ``runtime_config`` layer name → the word the log line uses for it.
_KEY_SOURCES = {"global": "app_config", "env": "env"}


def openrouter_key() -> tuple[str, str]:
    """``(key, key_source)`` — the key every OpenRouter caller in this service
    uses, through the same resolver (``runtime_config``), and the layer that
    supplied it. Works unchanged once the Firestore override is cleared: the
    environment layer then answers."""
    key, layer = runtime_config.resolve_for_agent(None, "openrouter_api_key")
    return key, _KEY_SOURCES.get(layer or "", "none")


def _usd(value: Any) -> float | None:
    number = _num(value)
    return round(number, 4) if number is not None else None


def openrouter_balance(now: dt.datetime | None = None) -> dict:
    """The OpenRouter reading: usage, spend rate, and — only when the key
    carries a credit limit — balance, runway and a level from them."""
    now = now or dt.datetime.now(dt.timezone.utc)
    key, key_source = openrouter_key()
    out: dict[str, Any] = {
        "provider": "openrouter", "key_source": key_source, "balance_visible": False,
        "remaining_usd": None, "usage_daily_usd": None, "usage_weekly_usd": None,
        "usage_monthly_usd": None, "daily_spend_usd": None, "days_left": None,
        "level": LEVEL_UNKNOWN, "reason": "",
    }
    if not key:
        out.update(level=LEVEL_CRITICAL,
                   reason="no OpenRouter key in app_config/global or OPENROUTER_API_KEY")
        return out

    status, body, why = _get_json(OPENROUTER_KEY_URL, {"Authorization": f"Bearer {key}"})
    log_provider_error(status, agent="platform", surface="provider_balance")
    if status in (401, 403):
        out.update(level=LEVEL_CRITICAL, reason=f"OpenRouter rejected the API key (HTTP {status})")
        return out
    key_data = (body or {}).get("data") if status == 200 else None
    if not isinstance(key_data, dict):
        out["reason"] = f"OpenRouter /key unreadable (HTTP {status}{' ' + why if why else ''})"
        return out

    spend = daily_spend(key_data, now)
    out.update(
        usage_daily_usd=_usd(key_data.get("usage_daily")),
        usage_weekly_usd=_usd(key_data.get("usage_weekly")),
        usage_monthly_usd=_usd(key_data.get("usage_monthly")),
        daily_spend_usd=round(spend, 4) if spend is not None else None,
    )
    remaining = _num(key_data.get("limit_remaining"))
    if remaining is None:
        out["reason"] = "balance not visible: the key has no credit limit"
        return out

    days_left = remaining / spend if spend and spend > 0 else None
    out.update(
        balance_visible=True, remaining_usd=round(remaining, 2),
        days_left=round(days_left, 1) if days_left is not None else None,
        level=level_for(remaining, days_left),
    )
    return out


def gemini_reachability() -> dict:
    """Does the native Gemini key still get answers? One output token.

    Informational only (``level=info``, logged at INFO, never part of the
    overall level): GEO polls Gemini through OpenRouter, the native key is
    only a fallback, and the owner decided (2026-12-01) not to restore Google
    billing — so a 402 here is a known, accepted state, not a morning email.
    ``gemini_native`` and ``http`` still say exactly what Google answered."""
    out: dict[str, Any] = {"provider": "gemini", "gemini_native": "not_configured",
                           "http": None, "level": LEVEL_INFO, "reason": ""}
    key = runtime_config.get("gemini_api_key")
    if not key:
        out["reason"] = "not configured"
        return out
    from final_geo_agent.geo_engines import GEMINI_MODEL  # the model GEO's native route asks

    try:
        resp = httpx.post(
            GEMINI_URL.format(model=GEMINI_MODEL),
            headers={"x-goog-api-key": key},
            json={"contents": [{"parts": [{"text": "ping"}]}],
                  "generationConfig": {"maxOutputTokens": 1}},
            timeout=REQUEST_TIMEOUT,
        )
        out["http"] = resp.status_code
    except Exception as exc:  # noqa: BLE001
        out.update(gemini_native="unreachable", reason=f"unreachable ({type(exc).__name__})")
        return out
    if resp.status_code == 200:
        out["gemini_native"] = "ok"
    elif resp.status_code == 402:
        out.update(gemini_native="billing_disabled",
                   reason="HTTP 402 (Google answered Payment Required)")
    else:
        out.update(gemini_native="refused", reason=f"HTTP {resp.status_code} (refused)")
    return out


def serper_reachability() -> dict:
    """Serper's account endpoint: free, and carries the credit balance."""
    out: dict[str, Any] = {"provider": "serper", "http": None, "credits": None,
                           "level": LEVEL_OK, "reason": ""}
    try:
        from seo_geo_agent.sources import _serper_key
        key = _serper_key()
    except Exception:  # noqa: BLE001 — an unreadable config is "not configured"
        key = ""
    if not key:
        out["reason"] = "not configured"
        return out
    status, body, why = _get_json(SERPER_ACCOUNT_URL, {"X-API-KEY": key})
    out["http"] = status
    if status != 200:
        out.update(level=LEVEL_CRITICAL if status in (401, 402, 403) else LEVEL_WARN,
                   reason=f"HTTP {status}{' ' + why if why else ''}")
        return out
    balance = _num((body or {}).get("balance"))
    out["credits"] = int(balance) if balance is not None else None
    if balance is not None and balance <= 0:
        out.update(level=LEVEL_CRITICAL, reason="no credits left")
    elif balance is not None and balance < SERPER_WARN_CREDITS:
        out.update(level=LEVEL_WARN, reason=f"fewer than {SERPER_WARN_CREDITS} credits left")
    return out


def _fmt(value: Any) -> str:
    if value is None:
        return "na"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value).replace(" ", "_")


def log_line(reading: dict) -> str:
    """The ONE structured line per provider the log-based metric matches.
    ``key=value`` pairs, no spaces inside a value, no key material ever."""
    fields = ["provider", "key_source", "balance_visible", "remaining_usd",
              "usage_daily_usd", "usage_weekly_usd", "usage_monthly_usd",
              "daily_spend_usd", "days_left", "gemini_native", "credits", "http", "level"]
    parts = [f"{f}={_fmt(reading.get(f))}" for f in fields if f in reading]
    if reading.get("reason"):
        parts.append(f'reason="{reading["reason"]}"')
    return "provider_balance " + " ".join(parts)


def check(now: dt.datetime | None = None) -> dict:
    """Read every provider, log one line each, return the readings and the
    worst level among the ones that drive it (OpenRouter and Serper — an
    ``info`` reading is reported, never ranked)."""
    readings = [openrouter_balance(now), gemini_reachability(), serper_reachability()]
    for reading in readings:
        level = reading["level"]
        # ``unknown`` logs at INFO: an invisible balance is the configured
        # state, and the page-worthy signal is the provider_error line.
        log = (logger.error if level == LEVEL_CRITICAL
               else logger.warning if level == LEVEL_WARN else logger.info)
        log("%s", log_line(reading))
    worst = max((r["level"] for r in readings if r["level"] != LEVEL_INFO),
                key=_SEVERITY.__getitem__)
    return {"level": worst, "providers": {r["provider"]: r for r in readings}}
