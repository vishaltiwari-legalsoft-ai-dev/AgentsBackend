"""One message in, one :class:`Verdict` or :class:`Rejected` out, through the
hub's OpenRouter seam as agent ``a12``.

The contract — prompt, hygiene, validation — is :mod:`triage`; this module
only moves text to the model and back. A reply that fails validation is asked
for once more with the reason attached (the reasons name the check, never the
content), and a second failure is the :class:`Rejected` the caller writes as
``needs_review``. A call that raises is different from a reply that is wrong,
and the HTTP status says how:

* **401 / 402 / 403** — the provider refused the *account*: the key is wrong,
  the credits are gone, or the key's own limit is spent. Every later call gets
  the same answer, for every user. :class:`ModelRefused` is raised on the
  first message it happens to, before any row exists; the pipeline abandons
  the fire, holds the checkpoint, and opens the global model breaker
  (``pipeline.model_gate``). Born 2026-12-01: OpenRouter answered 402 for six
  days and each message became a blank ``needs_review`` row whose retries
  burned against the same dead account. 401 and 402 are always the account.
  The one exception is the pipeline's to make, for a non-moderation 403 only:
  within one cool-off of a probe that got an answer (the probe is as large
  as a real call), or for a message refused alone before, it is that
  message's — a charged ``needs_review`` row — so a poison email cannot loop
  the breaker for every inbox.
* **403 from moderation** — one message the provider's filter flagged. That
  is about the content, not the account: a :class:`Rejected`, like a reply
  the model got wrong, so one email cannot pause every inbox.
* **any other 4xx** (400, 404, 413, 422, …) — the provider answered about
  THIS request: a :class:`Rejected`, charged as an attempt like a reply the
  model got wrong, so a message an upstream policy keeps rejecting exhausts
  its three tries instead of being re-asked forever (tester, 2026-12-01). It
  is an answer, so it does not count toward the pipeline's trip either.
* **transient** (a timeout, a connection error, 408, 429, 5xx) —
  :class:`ModelCallFailed` with ``transient=True``: the pipeline counts
  consecutive ones and retries the message on a later fire without charging
  it an attempt. Any other exception (no status, not a network failure) is
  ``transient=False``: it still counts toward the trip, and it is charged.

The key is the platform's one shared OpenRouter key, resolved by ``get_llm``
exactly as for every agent (the admin override, then the environment) — an
owner decision of 2026-12-01: no a12 key of its own, no limits.

Logging: message id, token counts when the provider reports them, the
rejection reason, and for a failed call one ``key=value`` line with the status
code and its class. The platform's alert line for an account refusal,
``provider_error provider=openrouter status=<code> agent=a12 surface=llm``, is
written by the callback ``get_llm`` attaches to every model it builds — once
per refusal; this module adds no second copy. Never the subject, sender,
body, reply, or a key.
"""

from __future__ import annotations

import logging

import openai
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.services.openrouter import get_llm, is_moderation_refusal

from . import AGENT_ID, refuse_if_offline, triage
from .gmail_client import Message
from .triage import Rejected, Verdict

logger = logging.getLogger("agentos.inbox.summarise")

#: Per-call deadline. A valid reply is ~70 tokens; ``get_llm``'s 120s default
#: is sized for a long reasoning turn, and two of those would eat a fire.
OPENROUTER_TIMEOUT_SECONDS = 45

#: Statuses that refuse the account rather than the call — see the module note.
REFUSAL_STATUSES = frozenset({401, 402, 403})
_REFUSAL_WORDS = {
    401: "OpenRouter rejected the API key",
    402: "the OpenRouter account is out of credits",
    403: "OpenRouter refused the key (it is disabled or limited, or the model is not allowed)",
}

RE_ASK = (
    "That reply was not accepted: {reason} Return exactly the JSON object "
    "described in the instructions, and nothing else."
)
FLAGGED_REASON = "The provider's moderation refused this message."

#: The probe's email: harmless filler cut by :func:`triage.clean_body` to the
#: largest body a real call can carry, under the real system prompt. With the
#: same model object — the same ``max_tokens`` — the probe asks for at least
#: as much as any real call, so a balance that cannot pay for real calls
#: cannot pass it (OpenRouter's low-balance 402 is about the size of the
#: request: "requested up to N tokens, can only afford M"). No mail, no user
#: data. Added after the 2026-12-01 review: a tiny "OK?" probe passed while
#: real calls were still refused, and the breaker looped open and shut.
_PROBE_FILLER = "This is a routine check that the inbox summariser can be reached. "


class ModelUnavailable(RuntimeError):
    """No model can be built: no key, or the agent is offline. Systemic."""


class ModelRefused(ModelUnavailable):
    """The provider refused the account (401/402/403, not moderation).
    Systemic, for every user: raised on the first call, never retried here."""

    def __init__(self, message: str, *, status: int):
        super().__init__(message)
        self.status = status


class ModelCallFailed(RuntimeError):
    """One call raised without an answer about the message. ``transient`` (a
    timeout, a connection error, 408, 429, 5xx) is retried later for free;
    anything else is charged as an attempt."""

    def __init__(self, message: str, *, transient: bool = True):
        super().__init__(message)
        self.transient = transient


class _RefusedRequest(RuntimeError):
    """A 4xx that is neither the account's nor moderation: about this request."""

    def __init__(self, status: int):
        super().__init__(f"The provider refused this message (HTTP {status}).")
        self.status = status


class _Flagged(RuntimeError):
    """A 403 from the provider's moderation: this message, not the account."""


def build_llm():
    """The model for one fire, built once and reused for every message."""
    return build_fast_llm(
        what="The triage model", timeout=OPENROUTER_TIMEOUT_SECONDS, max_tokens=triage.MAX_TOKENS,
    )


def build_fast_llm(*, what: str, timeout: float, max_tokens: int, max_retries: int | None = None,
                   model: str | None = None):
    """a12's model slot — the fast slot resolved for ``agent_id="a12"``, so an
    Agent Config override (per agent, then global, in Firestore
    ``app_config/global``) beats the code default — with a caller's own
    deadline and an explicit ``max_tokens``. Every a12 model call is built
    here: the triage (:func:`build_llm`) and the daily plan
    (``daily_plan.build_llm``). Raises :class:`InboxOffline` under
    ``INBOX_OFFLINE=1`` and :class:`ModelUnavailable` with no key.

    ``max_retries`` ``None`` keeps ``get_llm``'s client retries (2) — the
    triage's behaviour, unchanged. A caller with its own attempt schedule
    passes ``0``: the OpenAI client otherwise sleeps out a provider's
    Retry-After before each of its retries, which can outlast a cron fire.

    ``model`` pins an explicit OpenRouter model id instead of the slot (the
    Profiler's eval names its candidates this way); ``None`` — every caller
    today — resolves the slot as above, with ``get_llm`` called exactly as
    before."""
    refuse_if_offline(what)
    pinned = {"model": model} if model else {}
    try:
        llm = get_llm(
            temperature=triage.TEMPERATURE,
            fast=True,
            agent_id=AGENT_ID,
            timeout=timeout,
            max_tokens=max_tokens,
            **pinned,
        )
    except RuntimeError as exc:  # runtime_config.require: the key is missing
        raise ModelUnavailable(str(exc)) from exc
    llm = _with_explicit_max_tokens(llm, max_tokens)
    return llm if max_retries is None else _with_max_retries(llm, max_retries)


def _with_max_retries(llm, max_retries: int):
    """``get_llm`` builds the OpenAI clients with ``max_retries=2`` and takes
    no override, so the clients it built are re-derived with the OpenAI SDK's
    own ``with_options`` (same HTTP client, same key, same base URL) and the
    model's field is set to match. Anything without clients (a test double)
    is returned as it came."""
    for root, resource in (("root_client", "client"), ("root_async_client", "async_client")):
        client = getattr(llm, root, None)
        if client is not None:
            client = client.with_options(max_retries=max_retries)
            setattr(llm, root, client)
            setattr(llm, resource, client.chat.completions)
    if hasattr(llm, "max_retries"):
        llm.max_retries = max_retries
    return llm


def _with_explicit_max_tokens(llm, max_tokens: int = triage.MAX_TOKENS):
    """``ChatOpenAI`` sends the cap as ``max_completion_tokens`` only. a12 also
    sends ``max_tokens`` (the parameter OpenRouter documents), so the provider
    reserves credit for a reply of the caller's size rather than the model's
    maximum — the reservation behind the low-balance 402. The reasoning effort
    already in ``extra_body`` is kept. Anything without ``extra_body`` (a test
    double) is returned as it came."""
    if hasattr(llm, "extra_body"):
        llm.extra_body = {**(llm.extra_body or {}), "max_tokens": max_tokens}
    return llm


def summarise(message: Message, *, llm=None) -> Verdict | Rejected:
    model = llm if llm is not None else build_llm()
    nonce = triage.make_nonce()
    system, user = triage.build_prompt(
        from_header=message.from_,
        to_header=message.to,
        date_header=message.date_header,
        subject=message.subject,
        body=triage.clean_body(message.body_text),
        nonce=nonce,
    )
    email_date = triage.email_date_ist(message.date_header, fallback=message.received_at.date())
    # Gmail's own time for the message: a deadline that had already passed on
    # that day is dropped from the reading — the ``Date:`` header is the
    # sender's to write (``triage.validate``).
    received_date = message.received_at.date()
    conversation = [SystemMessage(content=system), HumanMessage(content=user)]

    try:
        reply = _ask(model, conversation, message.id, attempt=1)
    except _Flagged:
        return Rejected(FLAGGED_REASON)
    except _RefusedRequest as exc:
        return Rejected(str(exc))
    verdict = triage.validate(reply, email_date=email_date, received_date=received_date)
    if isinstance(verdict, Verdict):
        return verdict
    logger.info("a12 %s: reply rejected (%s); asking once more", message.id, verdict.reason)

    conversation = conversation + [
        AIMessage(content=reply),
        HumanMessage(content=RE_ASK.format(reason=verdict.reason)),
    ]
    try:
        reply = _ask(model, conversation, message.id, attempt=2)
    except _Flagged:
        return Rejected(FLAGGED_REASON)
    except _RefusedRequest as exc:
        return Rejected(str(exc))
    verdict = triage.validate(reply, email_date=email_date, received_date=received_date)
    if isinstance(verdict, Rejected):
        logger.info("a12 %s: reply rejected twice (%s); needs review", message.id, verdict.reason)
    return verdict


def probe_conversation() -> list:
    """The probe's messages: the real system prompt and a filler email as long
    as the longest body a real call can send (see :data:`_PROBE_FILLER`)."""
    body = triage.clean_body(_PROBE_FILLER * (triage.BODY_MAX_CHARS // len(_PROBE_FILLER) + 2))
    system, user = triage.build_prompt(
        from_header="Inbox Triage <noreply@example.invalid>",
        to_header="noreply@example.invalid",
        date_header="Tue, 01 Dec 2026 09:00:00 +0530",
        subject="Routine reachability check",
        body=body,
        nonce=triage.make_nonce(),
    )
    return [SystemMessage(content=system), HumanMessage(content=user)]


def probe(llm) -> None:
    """One call, as large as a real one, that proves the account works again.
    Raises exactly what a message's call would: :class:`ModelRefused` while
    it is still refused, :class:`ModelCallFailed` for anything inconclusive.
    Any answer passes — the reply is not validated."""
    try:
        _ask(llm, probe_conversation(), "probe", attempt=1)
    except (_Flagged, _RefusedRequest) as exc:  # never read a refusal as a pass
        raise ModelCallFailed(f"The probe was refused: {exc}") from exc


def status_of(exc: BaseException) -> int | None:
    """The provider's HTTP status on a failed call, or ``None`` (a timeout, a
    connection error, anything that never got an answer). The OpenAI SDK under
    ``ChatOpenAI`` puts it on ``status_code``; ``response.status_code`` is the
    same number on any error shape that carries a response."""
    for candidate in (
        getattr(exc, "status_code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
    ):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    return None


#: Statuses a later attempt may well not get: back-pressure and the provider's
#: own trouble. Every other status is an answer about the request itself.
_TRANSIENT_STATUSES = frozenset({408, 429})


def _transient(exc: BaseException, status: int | None) -> bool:
    if status is not None:
        return status in _TRANSIENT_STATUSES or status >= 500
    # No answer at all: the SDK's connection/timeout errors (which wrap the
    # transport's), or a bare socket one.
    return isinstance(exc, (openai.APIConnectionError, TimeoutError, ConnectionError))


def _flagged_by_moderation(exc: BaseException) -> bool:
    """OpenRouter's moderation 403, read from the parsed error body by the
    platform's own rule — the one its ``provider_error`` line uses, so what
    a12 treats as one message's is exactly what never pages."""
    return is_moderation_refusal(getattr(exc, "body", None))


#: The same call and the same failure rules, for the other a12 module that
#: talks to the model (``daily_plan``): one classification of 401/402/403,
#: moderation, other 4xx and transient failures, not two that can drift.
Flagged = _Flagged
RefusedRequest = _RefusedRequest
REFUSAL_WORDS = _REFUSAL_WORDS


def call_model(model, conversation: list, label: str, *, attempt: int = 1) -> str:
    """One model call through :func:`_ask`. ``label`` stands where a message id
    stands in the log line (never content). Raises :class:`ModelRefused`,
    :class:`Flagged`, :class:`RefusedRequest` or :class:`ModelCallFailed`
    exactly as a triage call would."""
    return _ask(model, conversation, label, attempt=attempt)


def _ask(model, conversation: list, message_id: str, *, attempt: int) -> str:
    try:
        response = model.invoke(conversation)
    except Exception as exc:  # noqa: BLE001 — every failure shape is sorted below
        status = status_of(exc)
        flagged = status == 403 and _flagged_by_moderation(exc)
        refused = status in REFUSAL_STATUSES and not flagged
        transient = _transient(exc, status)
        about_request = status is not None and not refused and not flagged and not transient
        outcome = (
            "account_refused" if refused else "flagged" if flagged
            else "request_refused" if about_request else "call_failed" if transient
            else "call_failed_charged"
        )
        logger.warning(
            "a12 model call failed: message=%s attempt=%d status=%s status_class=%s "
            "error=%s outcome=%s",
            message_id, attempt, status if status is not None else "none",
            f"{status // 100}xx" if status is not None else "none",
            type(exc).__name__, outcome,
        )
        if flagged:
            raise _Flagged(FLAGGED_REASON) from exc
        if refused:
            raise ModelRefused(
                f"OpenRouter refused the triage model call: {_REFUSAL_WORDS[status]} "
                f"(HTTP {status}).",
                status=status,
            ) from exc
        if about_request:
            raise _RefusedRequest(status) from exc
        detail = f"HTTP {status}" if status is not None else type(exc).__name__
        raise ModelCallFailed(f"The model call failed ({detail}).", transient=transient) from exc
    usage = getattr(response, "usage_metadata", None) or {}
    if usage:
        logger.info(
            "a12 %s: attempt %d, %s in / %s out tokens",
            message_id, attempt, usage.get("input_tokens"), usage.get("output_tokens"),
        )
    content = getattr(response, "content", response)
    if isinstance(content, list):  # some providers answer in parts
        content = " ".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content
        )
    return str(content)
