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
  burned against the same dead account.
* **403 from moderation** — one message the provider's filter flagged. That
  is about the content, not the account: a :class:`Rejected`, like a reply
  the model got wrong, so one email cannot pause every inbox.
* **anything else** (429, 5xx, a timeout) — :class:`ModelCallFailed`, per
  message; the pipeline counts consecutive ones and retries the message on a
  later fire without charging it an attempt.

The key is the platform's one shared OpenRouter key, resolved by ``get_llm``
exactly as for every agent (the admin override, then the environment) — an
owner decision of 2026-12-01: no a12 key of its own, no limits.

Logging: message id, token counts when the provider reports them, the
rejection reason, and for a failed call one ``key=value`` line with the status
code and its class. An account refusal also logs the platform's alert line,
exactly ``provider_error provider=openrouter status=<code> agent=a12`` (see
:data:`PROVIDER_ERROR_LINE`), which a PAGE alert keys off across every agent.
Never the subject, sender, body, reply, or a key.
"""

from __future__ import annotations

import logging

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.services.openrouter import get_llm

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
#: The platform-wide alert line for a provider refusing the account. Its text
#: is a contract with the log-based PAGE alert: change it only with the alert.
PROVIDER_ERROR_LINE = "provider_error provider=openrouter status=%d agent=%s"

RE_ASK = (
    "That reply was not accepted: {reason} Return exactly the JSON object "
    "described in the instructions, and nothing else."
)
FLAGGED_REASON = "The provider's moderation refused this message."

#: The probe the model breaker sends once per cool-off. No mail, no user data:
#: any answer at all proves the key and the model are usable again.
_PROBE = [SystemMessage(content="Reply with the single word OK."), HumanMessage(content="OK?")]


class ModelUnavailable(RuntimeError):
    """No model can be built: no key, or the agent is offline. Systemic."""


class ModelRefused(ModelUnavailable):
    """The provider refused the account (401/402/403, not moderation).
    Systemic, for every user: raised on the first call, never retried here."""

    def __init__(self, message: str, *, status: int):
        super().__init__(message)
        self.status = status


class ModelCallFailed(RuntimeError):
    """One call raised (timeout, 429, 5xx). Per message, retried later."""


class _Flagged(RuntimeError):
    """A 403 from the provider's moderation: this message, not the account."""


def build_llm():
    """The model for one fire, built once and reused for every message."""
    refuse_if_offline("The triage model")
    try:
        return get_llm(
            temperature=triage.TEMPERATURE,
            fast=True,
            agent_id=AGENT_ID,
            timeout=OPENROUTER_TIMEOUT_SECONDS,
            max_tokens=triage.MAX_TOKENS,
        )
    except RuntimeError as exc:  # runtime_config.require: the key is missing
        raise ModelUnavailable(str(exc)) from exc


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
    conversation = [SystemMessage(content=system), HumanMessage(content=user)]

    try:
        reply = _ask(model, conversation, message.id, attempt=1)
    except _Flagged:
        return Rejected(FLAGGED_REASON)
    verdict = triage.validate(reply, email_date=email_date)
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
    verdict = triage.validate(reply, email_date=email_date)
    if isinstance(verdict, Rejected):
        logger.info("a12 %s: reply rejected twice (%s); needs review", message.id, verdict.reason)
    return verdict


def probe(llm) -> None:
    """One tiny call that proves the account works again. Raises exactly what
    a message's call would: :class:`ModelRefused` while it is still refused,
    :class:`ModelCallFailed` for anything inconclusive."""
    try:
        _ask(llm, list(_PROBE), "probe", attempt=1)
    except _Flagged as exc:  # cannot happen for "OK?"; never read it as a pass
        raise ModelCallFailed("The probe was refused by moderation.") from exc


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


def _flagged_by_moderation(exc: BaseException) -> bool:
    """OpenRouter's moderation 403 carries ``metadata.reasons`` /
    ``metadata.flagged_input`` and says "flagged"; a key or credit 403 does
    not. Read from the parsed error body only — never logged."""
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return False
    inner = body.get("error") if isinstance(body.get("error"), dict) else body
    metadata = inner.get("metadata")
    if isinstance(metadata, dict) and (metadata.get("reasons") or metadata.get("flagged_input")):
        return True
    words = str(inner.get("message") or "").lower()
    return "flagged" in words or "moderation" in words


def _ask(model, conversation: list, message_id: str, *, attempt: int) -> str:
    try:
        response = model.invoke(conversation)
    except Exception as exc:  # noqa: BLE001 — every failure shape is sorted below
        status = status_of(exc)
        flagged = status == 403 and _flagged_by_moderation(exc)
        refused = status in REFUSAL_STATUSES and not flagged
        logger.warning(
            "a12 model call failed: message=%s attempt=%d status=%s status_class=%s "
            "error=%s outcome=%s",
            message_id, attempt, status if status is not None else "none",
            f"{status // 100}xx" if status is not None else "none",
            type(exc).__name__,
            "account_refused" if refused else "flagged" if flagged else "call_failed",
        )
        if flagged:
            raise _Flagged(FLAGGED_REASON) from exc
        if refused:
            logger.error(PROVIDER_ERROR_LINE, status, AGENT_ID)
            raise ModelRefused(
                f"OpenRouter refused the triage model call: {_REFUSAL_WORDS[status]} "
                f"(HTTP {status}).",
                status=status,
            ) from exc
        detail = f"HTTP {status}" if status is not None else type(exc).__name__
        raise ModelCallFailed(f"The model call failed ({detail}).") from exc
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
