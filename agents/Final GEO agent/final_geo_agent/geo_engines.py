"""GEO agent — AI answer-engine adapters.

Each adapter asks one engine one prompt and returns an :class:`EngineAnswer`
with the answer text and the engine's OWN citation metadata — Perplexity
``search_results``, Gemini ``groundingMetadata``, OpenAI ``url_citation``
annotations on the native APIs; OpenRouter passes the provider's own search
citations through as ``url_citation`` annotations when the provider's native
search is used (Gemini pins it — see ``_NATIVE_SEARCH_ENGINES``).

Two kinds of engine live behind one interface, :class:`EngineSpec`:

* **chat** engines (Perplexity, Gemini, ChatGPT) are sampled — the same prompt
  asked several times, each over a primary route with the other as fallback
  (native key first, except the engines in :data:`OPENROUTER_FIRST`);
* **serp** engines (Google AI Overview, Google AI Mode) are snapshots of the
  live Google surface, one call per prompt, billed per call, and both served
  by DataForSEO — the one search provider. There is no vendor selection left
  to make: SerpAPI was removed on 2026-09-04 because it has no AI Mode
  endpoint at all, so ``ai_mode`` could only ever read a permanent zero next
  to four working engines. The engine id is what the product measures; the
  vendor is how it was fetched, disclosed on ``via``.

Adapters never raise — any HTTP/parse failure comes back as
``EngineAnswer(error=...)`` so one bad engine degrades instead of killing a
poll sweep. Keys resolve through ``runtime_config`` (Settings → Secrets
override, else env); a missing key just makes the engine unavailable.
"""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Callable

import httpx

from app.services import runtime_config
from app.services.openrouter import log_provider_error

from seo_geo_agent.sources import domain_of

# One place to change engine targets. Answer text AND citations are capped in
# to_dict so a day of poll docs stays under Firestore's 1 MB doc limit — an
# uncapped Gemini citation list (500-char redirect URLs) blew a prod day-doc
# past the limit on 2026-08-10.
ANSWER_TEXT_CAP = 4000
CITATIONS_CAP = 10
CITATION_URL_CAP = 400
CITATION_TITLE_CAP = 120
FALLBACK_ERROR_CAP = 300
REQUEST_TIMEOUT = 45
PERPLEXITY_MODEL = "sonar"
GEMINI_MODEL = "gemini-flash-latest"  # alias survives model turnover; pinned 2.5 404s for new keys
OPENAI_MODEL = "gpt-4o-mini"

# engine id -> the model its NATIVE api runs (what a "native" chip promises)
NATIVE_ENGINE_MODELS: dict[str, str] = {
    "perplexity": PERPLEXITY_MODEL,
    "gemini": GEMINI_MODEL,
    "chatgpt": OPENAI_MODEL,
}

# engine id -> runtime_config/settings field holding its key. Chat engines
# only: the SERP engines are keyed per vendor (``serp_vendor``), not per engine.
ENGINE_KEY_FIELDS: dict[str, str] = {
    "perplexity": "perplexity_api_key",
    "gemini": "gemini_api_key",
    "chatgpt": "openai_api_key",
}

# OpenRouter fallback: the platform's shared key polls mainstream models when
# an engine has no native key (or its native quota runs dry). Perplexity via
# OpenRouter hits the same Sonar backend (same surface); gemini/chatgpt get
# OpenRouter's web plugin — a search-grounded index, not the consumer app.
# The ``via`` field on every answer discloses which surface was measured.
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_ENGINE_MODELS: dict[str, str] = {
    "perplexity": "perplexity/sonar",
    # The newest STABLE Gemini Flash. Google lists two stable Flash ids (3.8,
    # 3.6) and marks 2.5 Flash deprecated, re-routed to 3.5 Flash-Lite after
    # 2026-12-01 — so the 2.5 pin this replaced would have quietly started
    # measuring a smaller model. The native ``gemini-flash-latest`` alias
    # tracks the same line.
    "gemini": "google/gemini-3.8-flash",
    "chatgpt": "openai/gpt-5-mini",
}
_NEEDS_WEB_PLUGIN = {"gemini", "chatgpt"}  # sonar searches on its own
# Engines whose web search must be the provider's OWN grounding. For Gemini
# that is Google Search grounding — the thing this engine measures. OpenRouter
# already defaults Google models to native search but switches to Exa when
# something (a domain filter) makes native unavailable; pinning "native" means
# that can never silently swap the index being measured.
_NATIVE_SEARCH_ENGINES = {"gemini"}
# Gemini is polled through OpenRouter FIRST, native key as fallback.
#
# The native Gemini key has answered 402 Payment Required to every call since
# 2026-11-03 (1 success in 1,162 logged calls), and GEO model spend runs
# through OpenRouter under the owner's $500/month ceiling. OpenRouter serves
# the same model line with Google Search grounding passed through
# (``_NATIVE_SEARCH_ENGINES``), so the measurement is equivalent; asking the
# dead key first only added a failed call and ~9s to every Gemini task. The
# native adapter stays as the fallback, so restored Google billing makes it
# useful again without a code change.
OPENROUTER_FIRST: frozenset[str] = frozenset({"gemini"})
# A cap on the answer, not on the measurement: stored text is cut to
# ANSWER_TEXT_CAP (~1k tokens) anyway. Without it OpenRouter reserves the
# model's whole output window (65,536 tokens) against the balance, so a low
# balance turned calls into "402 — you requested up to 65536 tokens, but can
# only afford 2229" before the credits were actually gone. Generous because a
# reasoning model spends part of it thinking.
OPENROUTER_MAX_TOKENS = 8192

# The SERP engines: the only ones here measuring the real consumer Google
# surface. SERP content is a snapshot with low variance and every call is
# billed, so they run once per prompt under the joint monthly guard in
# geo_poll. "No AI Overview shown" is a completed observation, never an error.
AIO_ENGINE = "aio"
AI_MODE_ENGINE = "ai_mode"
DATAFORSEO_URL = "https://api.dataforseo.com/v3"
DATAFORSEO_LOCATION_CODE = 2840  # United States
DATAFORSEO_LANGUAGE_CODE = "en"
# Which prompts a billed SERP call is spent on. Brand-intent prompts ("is Legal
# Soft good for personal injury firms") are the weakest use of one: the buyer
# already has the name. Discovery happens on category and problem questions.
SERP_INTENTS: tuple[str, ...] = ("category", "problem")
# Sample size for a chat engine — the caller's default, which the poll request
# may override; a SERP engine is pinned to its own spec.
CHAT_RUNS_PER_PROMPT = 3
SERP_RUNS_PER_PROMPT = 1


@dataclass
class EngineAnswer:
    engine: str
    model: str = ""
    text: str = ""
    citations: list[dict] = field(default_factory=list)  # {url, domain, title}
    latency_ms: int = 0
    error: str | None = None
    via: str = ""  # "native" | "openrouter" | "dataforseo" — the measurement surface
    # The primary route's failure when this answer came from the fallback
    # route. The answer is a real measurement on the surface ``via`` names;
    # this is the evidence that the primary is down. It used to be discarded,
    # which is how a dead Gemini key went unseen for four weeks.
    fallback_error: str | None = None
    no_aio: bool = False   # Google showed no AI answer for this query (not an error)
    # Billed SERP calls this answer cost, banked into the monthly SERP counter
    # by geo_poll. One DataForSEO live request = one credit today; the field
    # stays because the counter is the guard on a prepaid pool, and a future
    # two-step fetch (a deferred overview re-requested) would cost two.
    credits: int = 1

    def to_dict(self) -> dict:
        return {
            "engine": self.engine,
            "model": self.model,
            "text": self.text[:ANSWER_TEXT_CAP],
            "citations": [
                {
                    "url": (c.get("url") or "")[:CITATION_URL_CAP],
                    "domain": c.get("domain", ""),
                    "title": (c.get("title") or "")[:CITATION_TITLE_CAP],
                }
                for c in self.citations[:CITATIONS_CAP]
            ],
            "latency_ms": self.latency_ms,
            "error": self.error,
            "via": self.via,
            "no_aio": self.no_aio,
            "fallback_error": (self.fallback_error or "")[:FALLBACK_ERROR_CAP] or None,
        }


@dataclass(frozen=True)
class EngineSpec:
    """One engine as the poll planner and the status panel see it.

    ``poll`` and ``status`` are the whole behavioural surface: the planner
    never asks *which* engine it is holding, only what the spec says about
    it. ``intents`` of ``None`` means every prompt; ``runs_per_prompt`` is the
    sample size a SERP engine is pinned to and the default a chat engine
    offers the caller.
    """

    id: str
    label: str
    kind: str                             # "chat" | "serp"
    runs_per_prompt: int
    intents: tuple[str, ...] | None
    poll: Callable[[str], EngineAnswer]
    status: Callable[[], dict]           # {"connected", "mode", "model", "means"}


def engine_key(engine: str) -> str:
    field_name = ENGINE_KEY_FIELDS.get(engine, "")
    return runtime_config.get(field_name) if field_name else ""


def openrouter_key() -> str:
    return runtime_config.get("openrouter_api_key")


def dataforseo_creds() -> tuple[str, str]:
    """``(login, password)`` for DataForSEO, or ``("", "")`` when either half
    is missing — a login without a password is not half a credential.

    Both halves resolve through ``runtime_config`` like every other provider
    key in this module: a Settings → Secrets override in ``app_config/global``
    wins, otherwise the environment (``DATAFORSEO_LOGIN`` /
    ``DATAFORSEO_PASSWORD``, real ``Settings`` fields). The pair is Basic-auth
    material — base64 of ``login:password`` — assembled only inside
    :func:`poll_dataforseo` and never logged or returned to a client.
    """
    login = runtime_config.get("dataforseo_login")
    password = runtime_config.get("dataforseo_password")
    return (login, password) if login and password else ("", "")


# what each mode actually measures — shown verbatim in the UI so a chip can
# never imply "we asked the real product" when we asked a proxy of it
MODE_MEANING: dict[str, str] = {
    "native": "the engine's own official API",
    "proxy": "measured with a similar model through OpenRouter — tracks the official engine closely; add the engine's own key for exact readings",
    "dataforseo": "Google's live SERP via DataForSEO — the real consumer surface",
    "off": "no key configured — nothing is measured",
}


# What a proxy chip means for an engine whose OpenRouter route keeps the
# provider's own search grounding: not "a similar model", the same model line
# on the same index. A meaning, not a mode — the modes stay the four above.
GROUNDED_PROXY_MEANING = (
    "the same Gemini model line through OpenRouter, grounded on Google Search "
    "like the official API"
)


def _citation(url: str, title: str = "") -> dict:
    return {"url": url, "domain": domain_of(url), "title": title}


def _grounded_citation(url: str, title: str = "") -> dict:
    """A citation that may be a Google grounding redirect. The redirect's own
    host would credit every source to ``vertexaisearch.cloud.google.com``;
    Google puts the real domain in the title, so a title that looks like a
    domain wins. Shared by the native and the OpenRouter Gemini paths."""
    cit = _citation(url, title)
    if title and "." in title and " " not in title:
        cit["domain"] = title.lower().removeprefix("www.")
    return cit


def poll_perplexity(prompt: str, key: str) -> EngineAnswer:
    started = time.monotonic()
    answer = EngineAnswer(engine="perplexity", model=PERPLEXITY_MODEL)
    try:
        resp = httpx.post(
            "https://api.perplexity.ai/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": PERPLEXITY_MODEL,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=REQUEST_TIMEOUT,
        )
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            answer.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return answer
        data = resp.json()
        answer.text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        # Newer responses carry search_results [{title,url,date}]; older ones a
        # bare citations list of URLs. Accept both.
        for item in data.get("search_results") or []:
            if item.get("url"):
                answer.citations.append(_citation(item["url"], item.get("title", "")))
        if not answer.citations:
            for url in data.get("citations") or []:
                if isinstance(url, str) and url:
                    answer.citations.append(_citation(url))
    except Exception as exc:  # noqa: BLE001 — adapters must degrade, never raise
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        answer.error = f"{type(exc).__name__}: {exc}"
    return answer


def poll_gemini(prompt: str, key: str) -> EngineAnswer:
    started = time.monotonic()
    answer = EngineAnswer(engine="gemini", model=GEMINI_MODEL)
    try:
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "tools": [{"google_search": {}}],
            },
            timeout=REQUEST_TIMEOUT,
        )
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            answer.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return answer
        data = resp.json()
        candidate = (data.get("candidates") or [{}])[0]
        parts = candidate.get("content", {}).get("parts") or []
        answer.text = "\n".join(p.get("text", "") for p in parts if p.get("text"))
        # groundingChunks[].web = {uri (redirect URL), title (usually the real
        # domain)}. The uri is a vertexaisearch redirect, so when the title
        # looks like a domain we trust it for the domain field instead.
        grounding = candidate.get("groundingMetadata") or {}
        for chunk in grounding.get("groundingChunks") or []:
            web = chunk.get("web") or {}
            uri, title = web.get("uri", ""), web.get("title", "")
            if not uri:
                continue
            answer.citations.append(_grounded_citation(uri, title))
    except Exception as exc:  # noqa: BLE001
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        answer.error = f"{type(exc).__name__}: {exc}"
    return answer


def poll_openai(prompt: str, key: str) -> EngineAnswer:
    started = time.monotonic()
    answer = EngineAnswer(engine="chatgpt", model=OPENAI_MODEL)
    try:
        resp = httpx.post(
            "https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": OPENAI_MODEL,
                "input": prompt,
                "tools": [{"type": "web_search"}],
            },
            timeout=REQUEST_TIMEOUT,
        )
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            answer.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return answer
        data = resp.json()
        texts: list[str] = []
        for item in data.get("output") or []:
            for content in item.get("content") or []:
                if content.get("text"):
                    texts.append(content["text"])
                for note in content.get("annotations") or []:
                    if note.get("type") == "url_citation" and note.get("url"):
                        answer.citations.append(
                            _citation(note["url"], note.get("title", ""))
                        )
        answer.text = "\n".join(texts)
    except Exception as exc:  # noqa: BLE001
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        answer.error = f"{type(exc).__name__}: {exc}"
    return answer


# DataForSEO: engine id -> (endpoint under /serp/google, task body). Both
# endpoints answer in the same envelope, with the AI answer as one item in
# ``result[0].items``.
_DATAFORSEO_MODELS: dict[str, str] = {
    AIO_ENGINE: "google-ai-overview",
    AI_MODE_ENGINE: "google-ai-mode",
}

# Which item carries the AI answer. DataForSEO documents "ai_overview" for
# BOTH endpoints — the AI Mode result reuses the AI Overview element shape —
# but AI Mode is the newest surface on a vendor that ships shape changes, and
# their own writing also names an ``ai_mode_message`` item. So every plausible
# spelling is accepted: matching the wrong name does not raise, it silently
# records "Google showed no AI answer" forever, which is exactly the failure
# mode that let ai_mode read zero for two months.
_DATAFORSEO_ANSWER_TYPES: frozenset[str] = frozenset(
    {"ai_overview", "ai_mode", "ai_mode_message", "ai_mode_answer"}
)


def _dataforseo_task(engine: str, prompt: str) -> tuple[str, dict]:
    task = {
        "keyword": prompt,
        "location_code": DATAFORSEO_LOCATION_CODE,
        "language_code": DATAFORSEO_LANGUAGE_CODE,
    }
    if engine == AI_MODE_ENGINE:
        return f"{DATAFORSEO_URL}/serp/google/ai_mode/live/advanced", task
    return f"{DATAFORSEO_URL}/serp/google/organic/live/advanced", task | {"device": "desktop"}


def _dataforseo_reference(ref: dict) -> dict | None:
    """A DataForSEO reference → citation. The vendor's ``domain`` is trusted
    over one parsed from the URL, because the URL may be a redirect."""
    url = ref.get("url") or ref.get("link") or (
        f"https://{ref['domain']}" if ref.get("domain") else ""
    )
    if not url:
        return None
    cit = _citation(url, ref.get("title", ""))
    if ref.get("domain"):
        cit["domain"] = str(ref["domain"]).lower().removeprefix("www.")
    return cit


def _dataforseo_answer_item(items: list) -> dict | None:
    """The AI answer item in a result's ``items``, whatever it is called."""
    return next(
        (
            item
            for item in items or []
            if isinstance(item, dict)
            and str(item.get("type") or "") in _DATAFORSEO_ANSWER_TYPES
        ),
        None,
    )


def _dataforseo_text(block: dict) -> str:
    """The answer text of one AI item.

    ``markdown`` on the item is the whole answer and is what we want. When it
    is missing, the nested elements' own ``markdown``/``text`` are joined
    instead — on a surface this new, an unexpected shape must degrade into a
    partial reading, not into "Google said nothing", which is a measurement.
    """
    markdown = str(block.get("markdown") or "").strip()
    if markdown:
        return markdown
    lines: list[str] = []
    for element in block.get("items") or []:
        if not isinstance(element, dict):
            continue
        text = str(element.get("markdown") or element.get("text") or "").strip()
        text = text or _dataforseo_text(element)   # expanded elements nest deeper
        if text:
            lines.append(text)
    return "\n\n".join(lines).strip()


def _dataforseo_citations(block: dict) -> list[dict]:
    """Citations for one AI item: its own ``references`` plus any the nested
    elements carry (AI Mode attributes sources per section), de-duplicated on
    URL so a source quoted three times is still one citation."""
    out: list[dict] = []
    seen: set[str] = set()

    def walk(node: dict) -> None:
        for ref in node.get("references") or []:
            if not isinstance(ref, dict):
                continue
            cit = _dataforseo_reference(ref)
            if cit and cit["url"] not in seen:
                seen.add(cit["url"])
                out.append(cit)
        for element in node.get("items") or []:
            if isinstance(element, dict):
                walk(element)

    walk(block)
    return out


def poll_dataforseo(engine: str, prompt: str, login: str, password: str) -> EngineAnswer:
    """One live Google snapshot via DataForSEO — AI Overview off the organic
    SERP, or the AI Mode answer off its own endpoint.

    Three outcomes, kept apart on purpose:

    * an **answer** — text, and the sources Google credited;
    * **no AI answer** (``no_aio``) — we reached the surface and Google put no
      AI block on it. Google also defers overviews (the item is present with
      ``asynchronous_ai_overview: true`` and nothing in it); the slot was empty
      when we looked, so that reads the same way. A completed observation,
      never an error, never an empty answer with zero citations;
    * an **error** — HTTP failure, a DataForSEO status code, or a task that
      reported success and carried no result at all. Nothing was measured, and
      it must never be banked as a zero.
    """
    url, task = _dataforseo_task(engine, prompt)
    started = time.monotonic()
    answer = EngineAnswer(engine=engine, model=_DATAFORSEO_MODELS[engine], via="dataforseo")
    try:
        token = base64.b64encode(f"{login}:{password}".encode()).decode()
        resp = httpx.post(
            url,
            headers={"Authorization": f"Basic {token}"},
            json=[task],
            timeout=REQUEST_TIMEOUT,
        )
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            answer.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return answer
        data = resp.json() or {}
        if data.get("status_code") != 20000:
            answer.error = f"DataForSEO {data.get('status_code')}: {data.get('status_message', '')}"
            return answer
        job = (data.get("tasks") or [{}])[0] or {}
        if job.get("status_code") != 20000:
            answer.error = f"DataForSEO {job.get('status_code')}: {job.get('status_message', '')}"
            return answer
        rows = job.get("result") or []
        if not rows or not isinstance(rows[0], dict):
            # Success status, no observation. A failed call — collapsing it
            # into no_aio would bank a missing measurement as a real zero.
            answer.error = "DataForSEO returned no result for the task"
            return answer
        block = _dataforseo_answer_item(rows[0].get("items") or [])
        if block is None:
            answer.no_aio = True    # we saw the surface; Google put no AI answer on it
            return answer
        text = _dataforseo_text(block)
        if not text:
            answer.no_aio = True    # deferred or empty: the slot was empty when we looked
            return answer
        answer.text = text
        answer.citations = _dataforseo_citations(block)
    except Exception as exc:  # noqa: BLE001 — adapters must degrade, never raise
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        answer.error = f"{type(exc).__name__}: {exc}"
    return answer


def _json_body(resp):
    """The parsed error body, or None — only read to tell a moderation 403
    from a refused account."""
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return None


def poll_openrouter(engine: str, prompt: str, key: str) -> EngineAnswer:
    """One engine-equivalent answer via OpenRouter — mainstream model + web
    search where the model has none of its own. Citations come back as
    url_citation annotations (and Sonar's citations list), passed through."""
    model = OPENROUTER_ENGINE_MODELS[engine]
    started = time.monotonic()
    answer = EngineAnswer(engine=engine, model=model, via="openrouter")
    body: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": OPENROUTER_MAX_TOKENS,
    }
    if engine in _NEEDS_WEB_PLUGIN:
        plugin: dict = {"id": "web"}
        if engine in _NATIVE_SEARCH_ENGINES:
            plugin["engine"] = "native"
        body["plugins"] = [plugin]
    try:
        resp = httpx.post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {key}"},
            json=body,
            timeout=REQUEST_TIMEOUT,
        )
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            # the shared credit/auth signal (app.services.openrouter)
            log_provider_error(resp.status_code, agent="a10", surface=f"geo_engine:{engine}",
                               body=_json_body(resp))
            answer.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return answer
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        answer.text = message.get("content", "") or ""
        if not answer.text.strip():
            # A 200 with no answer is a truncated or refused call (reasoning
            # used up max_tokens, a content filter), not "the engine said
            # nothing about us". Banked as an answer it would read as a zero.
            answer.error = (
                f"empty answer from {model} "
                f"(finish_reason={choice.get('finish_reason') or 'unknown'})"
            )
            return answer
        cite_of = _grounded_citation if engine in _NATIVE_SEARCH_ENGINES else _citation
        for note in message.get("annotations") or []:
            cite = note.get("url_citation") or {}
            url = cite.get("url") or (note.get("url") if note.get("type") == "url_citation" else "")
            if url:
                answer.citations.append(cite_of(url, cite.get("title", note.get("title", ""))))
        if not answer.citations:
            for url in data.get("citations") or []:  # Sonar passthrough
                if isinstance(url, str) and url:
                    answer.citations.append(_citation(url))
    except Exception as exc:  # noqa: BLE001 — adapters must degrade, never raise
        answer.latency_ms = int((time.monotonic() - started) * 1000)
        answer.error = f"{type(exc).__name__}: {exc}"
    return answer


NATIVE_POLLERS: dict[str, Callable[[str, str], EngineAnswer]] = {
    "perplexity": poll_perplexity,
    "gemini": poll_gemini,
    "chatgpt": poll_openai,
}


# ------------------------------------------------------------- the specs ----

def _routes(engine: str) -> tuple[str, str]:
    """The order an engine's two routes are tried in."""
    if engine in OPENROUTER_FIRST:
        return ("openrouter", "native")
    return ("native", "openrouter")


def _poll_chat(engine: str, prompt: str) -> EngineAnswer:
    """Primary route, then the other one when the primary has no key OR fails
    (quota, outage, 402). Missing everything → EngineAnswer(error=...), never
    a raise.

    A fallback answer carries the primary's failure on ``fallback_error`` so
    the run log can count it. When every route fails, the error names each
    route with its own reason ("openrouter: HTTP 402 …; native: HTTP 402 …"),
    never only the last one tried.
    """
    keys = {"native": engine_key(engine), "openrouter": openrouter_key()}
    failures: list[str] = []
    last: EngineAnswer | None = None
    for route in _routes(engine):
        key = keys[route]
        if not key:
            continue
        if route == "native":
            answer = NATIVE_POLLERS[engine](prompt, key)
            answer.via = "native"
        else:
            answer = poll_openrouter(engine, prompt, key)
        if not answer.error:
            if failures:
                answer.fallback_error = "; ".join(failures)
            return answer
        failures.append(f"{route}: {answer.error}")
        last = answer
    if last is None:
        return EngineAnswer(engine=engine, error="no API key configured")
    if len(failures) > 1:
        last.error = "; ".join(failures)
    return last


def _chat_status(engine: str) -> dict:
    """The surface the engine's PRIMARY route measures — the one a healthy
    poll answers on. A native key no longer makes Gemini read "native": it is
    polled through OpenRouter first (:data:`OPENROUTER_FIRST`), and the chip
    must name the surface the numbers actually come from."""
    native, proxied = bool(engine_key(engine)), bool(openrouter_key())
    if proxied and engine in OPENROUTER_FIRST:
        mode, model = "proxy", OPENROUTER_ENGINE_MODELS[engine]
    elif native:
        mode, model = "native", NATIVE_ENGINE_MODELS[engine]
    elif proxied:
        mode, model = "proxy", OPENROUTER_ENGINE_MODELS[engine]
    else:
        mode, model = "off", ""
    grounded = mode == "proxy" and engine in _NATIVE_SEARCH_ENGINES
    return {
        "connected": mode != "off",
        "mode": mode,
        "model": model,
        "means": GROUNDED_PROXY_MEANING if grounded else MODE_MEANING[mode],
    }


def serp_vendor(engine: str) -> str:
    """Which vendor fetches the SERP engines right now: ``"dataforseo"`` |
    ``"off"``. DataForSEO is the only search provider and serves both AI
    Overview and AI Mode, so there is nothing left to select between — the
    argument stays because the spec seam passes one, and because a future
    second vendor would be per-engine again."""
    return "dataforseo" if dataforseo_creds() != ("", "") else "off"


def _poll_serp(engine: str, prompt: str) -> EngineAnswer:
    login, password = dataforseo_creds()
    if not (login and password):
        # Loud and honest: no credential means nothing was measured. Not an
        # empty answer, and explicitly not ``no_aio`` — that would file a
        # missing key as "Google showed no AI answer" and average it into the
        # brand's score.
        return EngineAnswer(
            engine=engine,
            error=(
                "DataForSEO credentials are not configured — set "
                "DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD"
            ),
        )
    return poll_dataforseo(engine, prompt, login, password)


def _serp_status(engine: str) -> dict:
    vendor = serp_vendor(engine)
    return {
        "connected": vendor != "off",
        "mode": vendor,
        "model": _DATAFORSEO_MODELS[engine] if vendor != "off" else "",
        "means": MODE_MEANING[vendor],
    }


def _chat_spec(engine: str, label: str) -> EngineSpec:
    return EngineSpec(
        id=engine, label=label, kind="chat", runs_per_prompt=CHAT_RUNS_PER_PROMPT,
        intents=None, poll=partial(_poll_chat, engine), status=partial(_chat_status, engine),
    )


def _serp_spec(engine: str, label: str) -> EngineSpec:
    return EngineSpec(
        id=engine, label=label, kind="serp", runs_per_prompt=SERP_RUNS_PER_PROMPT,
        intents=SERP_INTENTS, poll=partial(_poll_serp, engine), status=partial(_serp_status, engine),
    )


# Order is the order the panel lists engines in and the order the poll planner
# interleaves them.
ENGINE_SPECS: dict[str, EngineSpec] = {
    spec.id: spec
    for spec in (
        _chat_spec("perplexity", "Perplexity"),
        _chat_spec("gemini", "Gemini"),
        _chat_spec("chatgpt", "ChatGPT"),
        _serp_spec(AIO_ENGINE, "Google AI Overview"),
        _serp_spec(AI_MODE_ENGINE, "Google AI Mode"),
    )
}

# every engine whose poll docs exist on disk — readers must scan THIS, not
# ENGINE_KEY_FIELDS (the SERP engines have no chat key field; forgetting aio
# made stored AIO answers invisible to the whole product on 2026-08-11)
ALL_ENGINES: tuple[str, ...] = tuple(ENGINE_SPECS)
SERP_ENGINES: tuple[str, ...] = tuple(e for e, s in ENGINE_SPECS.items() if s.kind == "serp")
ENGINE_LABELS: dict[str, str] = {e: s.label for e, s in ENGINE_SPECS.items()}


def engine_status() -> dict[str, dict]:
    """Per-engine truth for the UI: connected AND *how*.

    ``available_engines`` collapses native and proxy into one boolean, which
    let a green "Perplexity" chip stand for an OpenRouter-routed stand-in.
    This returns the mode and the exact model, so the panel can say which
    surface a number was actually measured on.
    """
    return {engine: spec.status() for engine, spec in ENGINE_SPECS.items()}


def engine_shapes() -> dict[str, dict]:
    """What each engine IS, for a reader that has to explain its numbers.

    ``engine_status`` says whether an engine is reachable; this says how it is
    asked, which is what makes two engines' answer counts differ:

    * ``kind`` — ``"chat"`` is sampled, ``"serp"`` is a billed snapshot;
    * ``runs_per_prompt`` — the sample size (3) or the pinned snapshot (1);
    * ``intents`` — the prompt intents this engine is spent on, ``None`` for
      every prompt. The billed engines skip the brand-intent questions, which
      already name the brand.

    Published because the console was otherwise mirroring
    ``SERP_ENGINES = ["aio", "ai_mode"]`` and ``CHAT_RUNS_PER_PROMPT = 3`` as
    frontend constants to write that explanation. A copy of a fact is a copy
    that starts lying the day the fact changes here — the same failure as the
    "four AI engines" line that was wrong for months. ``ENGINE_SPECS`` is the
    one definition; this is a read of it, not a second one.
    """
    return {
        engine: {
            "label": spec.label,
            "kind": spec.kind,
            "runs_per_prompt": spec.runs_per_prompt,
            "intents": list(spec.intents) if spec.intents is not None else None,
        }
        for engine, spec in ENGINE_SPECS.items()
    }


def available_engines() -> dict[str, bool]:
    """Which engines can answer right now: native key, OpenRouter fallback,
    or a SERP vendor. A chat fallback cannot fake a SERP."""
    return {engine: status["connected"] for engine, status in engine_status().items()}


def poll_engine(engine: str, prompt: str) -> EngineAnswer:
    """Poll one engine once, through its spec. Unknown id →
    EngineAnswer(error=...), never a raise."""
    spec = ENGINE_SPECS.get(engine)
    if spec is None:
        return EngineAnswer(engine=engine, error=f"unknown engine: {engine}")
    return spec.poll(prompt)
